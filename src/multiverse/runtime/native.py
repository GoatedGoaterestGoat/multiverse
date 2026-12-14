"""Shared native controls. Core executes adapter specifications and owns receipts.

Durable message storage never depends on these best-effort operations.
"""
from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import datetime
import json
from pathlib import Path
import stat
import socket
import os
import subprocess
import time
import re
from contextlib import contextmanager
import fcntl
import inspect
from uuid import uuid4

from .. import harnesses
from ..errors import WakeNeedsInbox
from ..plugins.access import Denied
from . import effects, launch_files
from ..harnesses.types import (NativeResult, CommandResult, CommandSpec, SessionHandle, Message, NativeEndpoint,
                               BridgeUnavailable, NativeServiceHandle, ServiceIdentity, AttachmentSpec,
                               FollowUpSteerOutcome, ShellCallbackResult)
from ..harnesses.types import ObservedBinding, RestartRequired, normalize_session_id
from ..store import exists_replaced, lock, now, read, retry_missing, write
from ..terminal.tmux import owned, observe, observation_key
from ..terminal.recovery import Unreachable
from ..universe import agents, records
from ..universe.mailbox import cancel_delivery_messages, end_startup_messages, failed_copy_read, failed_inbox_status, inbox, inbox_fallback, message_record, update_message


def environment(command):
    return {k: v for k, v in os.environ.items() if not k.startswith('MV2_') and k not in command.unset_env}


def execute(command: CommandSpec, workspace, timeout=10):
    env = {**environment(command), **{k: v for k, v in command.environment.items() if not k.startswith('MV2_')}}
    # Never use a shell: message text and native IDs remain literal argv values.
    return subprocess.run(command.argv, cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                          text=True, capture_output=True, timeout=timeout)


def start_shared_service(specification, workspace, log_path, unset_env, observe_versions=None):
    """Ask the native owner to start/reuse its daemon. Never stop or restart it."""
    effects.require('spawn', 'native service')
    try:
        return _start_shared_service(specification, workspace, log_path, unset_env, observe_versions)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        raise BridgeUnavailable(str(error)) from error


def _start_shared_service(specification, workspace, log_path, unset_env, observe_versions):
    if specification.lifetime != 'external':
        raise ValueError('Shared native services must remain externally owned')
    command = CommandSpec(specification.argv, unset_env)
    env = {**environment(command), **specification.environment}
    # Shared services outlive worktrees and temporary universes. Their adapter
    # can select a persistent cwd without moving the agent's native terminal.
    service_cwd = specification.cwd or workspace
    argv = command.argv
    if specification.cwd and '/' in argv[0] and not Path(argv[0]).is_absolute():
        argv = (str((Path(workspace) / argv[0]).resolve()), *argv[1:])
    result = subprocess.run(argv, cwd=service_cwd, env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=30)
    log_path.write_text(result.stdout + result.stderr)
    if result.returncode:
        raise RuntimeError(f'Shared native service startup failed: {result.stderr.strip()}; see {log_path}')
    info = json.loads(result.stdout)
    address = info[specification.socket_field]
    if not isinstance(address, str) or not Path(address).is_absolute() or not stat.S_ISSOCK(Path(address).stat().st_mode):
        raise ValueError('Shared native service did not return an absolute Unix socket')
    versions = [info.get(key) for key in specification.version_fields]
    if any(not isinstance(v, str) or not v for v in versions):
        raise ValueError('Native service returned invalid CLI/daemon version metadata')
    if observe_versions:
        observe_versions({'cli': versions[0], 'daemon': versions[1]})
    if specification.require_matching_versions and versions[0] != versions[1]:
        raise RuntimeError('Native CLI/daemon version mismatch; update or restart explicitly when sessions are safe')
    if specification.required_cli_flags:
        # Read-only CLI help detects old/partial installations without starting
        # another daemon or constructing a speculative native conversation.
        help_result = subprocess.run([argv[0], '--help'], cwd=service_cwd, env=env,
                                     stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        help_text = help_result.stdout + help_result.stderr
        missing = [flag for flag in specification.required_cli_flags
                   if not re.search(r'(?<!\S)' + re.escape(flag) + r'(?=[\s=<]|$)', help_text)]
        if help_result.returncode or missing:
            raise ValueError('Native CLI does not advertise required bridge flags: ' + ', '.join(missing or specification.required_cli_flags))
    return NativeEndpoint('unix-websocket', address)


def service_handle(specification, endpoint):
    """Persist explicit provider scope without inferring it from a relay."""
    if specification.lifetime != 'external':
        raise ValueError('Shared native services must remain externally owned')
    identity = specification.identity
    if identity is None:
        return None  # Compatibility: old service specs do not authorize recovery.
    if (not isinstance(identity, ServiceIdentity) or not identity.provider or not identity.scope
            or any(not isinstance(k, str) or not k or not isinstance(v, str) or not v
                   for k, v in identity.scope.items())):
        raise ValueError('Native service requires an exact provider and storage/account scope')
    return NativeServiceHandle(identity, endpoint)


def recovery_unavailable(session):
    attachment, service = session.attachment, session.service
    if (attachment is None or attachment.recovery != 'idle-existing-service'
            or attachment.work_owner != 'service' or attachment.readiness != 'binding'):
        return 'This adapter has not declared safe native attachment recovery'
    if (service is None or service.lifetime != 'external' or not service.identity.provider
            or not service.identity.scope or session.endpoint != service.endpoint or not session.native_id):
        return 'No exact externally owned native service and session binding for recovery'
    return None


def validate_recovery_command(command, session):
    reason = recovery_unavailable(session)
    if reason:
        raise ValueError(reason)
    if (command.shared_service is None or command.attachment != session.attachment
            or service_handle(command.shared_service, session.service.endpoint) != session.service
            or command.rpc_proxy is None or not command.rpc_proxy.binds_session
            or command.rpc_proxy.upstream_path not in ('', session.service.endpoint.address)):
        raise ValueError('Automatic recovery requires the same service scope and validated attachment; plain fallback is disabled')


def attachment_ready(adapter, session):
    effects.require('attachment_ready', session.agent_id)
    if session.attachment:
        if session.attachment.readiness == 'binding':
            return bool(session.native_id and (session.native_relay or {}).get('state') == 'ready')
        if session.attachment.readiness == 'process':
            return True
        if session.attachment.readiness == 'legacy-binding':
            return bool(session.native_id and session.state == 'running')
        return False
    describe = getattr(adapter, 'attachment_ready', None)
    if describe is not None:
        return describe(session)
    # Compatibility for independent providers implementing the original protocol.
    return (not session.endpoint or bool(session.native_id and
            effects.call(adapter, 'capabilities', session)['send_steer'].state == 'supported'))


def legacy_attachment(shared_service=False):
    """Compatibility for pre-contract relays; never declares safe recovery."""
    return AttachmentSpec(work_owner='unknown', readiness='legacy-binding', observe_status=bool(shared_service))


def launch_attachment(command):
    if command.attachment is None and command.rpc_proxy is not None:
        return legacy_attachment(command.shared_service)
    return command.attachment


def execute_rpc(spec, workspace, timeout=10):
    from .rpc import execute as run
    return run(spec, timeout)


class NativeExecutor:
    def __init__(self, workspace, properties=None, facts=None, *, directory=None):
        self.workspace, self.properties, self.facts = workspace, properties, facts
        self.directory = directory
        self.stopping = False

    def run_once(self, adapter, session, prepare, *, timeout=600):
        """Snapshot an exact generation before an isolated ask; no pane or daemon access."""
        from . import runs, run_environment
        from ..harnesses.types import RunFailure
        from ..universe import storage
        if not session.session_file or self.properties is None or self.facts is None:
            raise RunFailure('unavailable', 'No recorded agent is available for the private question')
        directory = Path(session.session_file).parent
        root = directory.parents[2]
        scope = runs.capture_scope(root, agent_directory=directory)
        fields = ('id', 'harness', 'workspace', 'native_session_id', 'native_session_home',
                  'native_storage_environment', 'native_service_identity', 'native_environment')
        expected = {key: self.properties.get(key) for key in fields}

        def unchanged():
            runs.check_scope(scope)
            from .navigation import Switching, require_settled
            try:
                properties = read(directory / 'properties.json')
                effective, _ = agents.sessions.effective(directory, properties)
                facts = agents.runtime(directory)
                require_settled(facts)
            except Switching as error:
                raise RunFailure('unavailable', str(error), code='not_settled') from None
            except (OSError, ValueError):
                raise RunFailure('unavailable', 'The selected agent generation cannot be read') from None
            if ({key: effective.get(key) for key in fields} != expected
                    or facts.get('launch_id') != session.launch_id
                    or facts.get('session_generation', 0) != self.facts.get('session_generation', 0)
                    or effective.get('native_session_id') != session.native_id
                    or effective.get('native_session_home') != session.home):
                raise RunFailure('unavailable', 'The selected agent generation changed before the private question')
            try:
                observed = _observed(adapter, session)
            except ValueError:
                raise RunFailure('unavailable', 'The native conversation identity cannot be verified') from None
            if observed is not None and normalize_session_id(observed.native_id) != session.native_id:
                raise RunFailure('unavailable', 'The native conversation changed before the private question')

        unchanged()
        keys = tuple(getattr(adapter, 'storage_env', ()) or ())
        recorded = storage.recorded_environment(directory, self.properties, adapter.family, keys)
        selected = (run_environment.replayable(adapter.family, recorded, keys, self.workspace)
                    if recorded is not None and keys and all(key in recorded for key in keys) else None)
        if selected is None:
            raise RunFailure('unavailable', 'The agent has no proven recorded harness storage; resume it once')
        environment = run_environment.launch(adapter)
        environment.update(selected)
        if adapter.session_home(environment) != session.home:
            raise RunFailure('unavailable', 'The recorded storage no longer names the selected conversation home')
        request = prepare()
        unchanged()
        return runs.run_once(adapter, request, root=root, plugin='core-ask', environment=environment,
                             agent_directory=directory, scope=scope, timeout=timeout, before_start=unchanged)

    def check_session(self):
        if self.properties is None or self.facts is None:
            raise ValueError('No running session selected')
        if not self.stopping:
            from .navigation import require_settled
            require_settled(self.facts)
        if self.facts.get('native_refusal') and not self.stopping:
            raise ValueError(self.facts['native_refusal']['message'])
        if self.facts.get('binding_conflict') and not self.stopping:
            raise ValueError(self.facts['binding_conflict'])
        if self.stopping and observe(self.properties, self.facts)['live'] == 'dormant':
            return  # Adapter validates exact native identity; no pane control.
        owned(self.properties, self.facts, states=('alive', 'ending', 'stopped') if self.stopping else ('alive',))

    def command(self, specification, timeout=10):
        self.check_session()
        return execute(specification, self.workspace, timeout)

    def rpc(self, specification, timeout=10):
        self.check_session()
        return execute_rpc(specification, self.workspace, timeout)

    def request(self, session, payload, timeout=10):
        self.check_session()
        if not session.endpoint or session.endpoint.transport != 'unix-json':
            return NativeResult('unavailable', 'No local extension socket')
        request = {**payload, 'launch_id': session.launch_id, 'native_id': session.native_id}
        wire = (json.dumps(request, ensure_ascii=False) + '\n').encode()
        if len(wire) > 1024 * 1024:
            return NativeResult('error', 'Native request exceeds 1 MiB')
        deadline = time.monotonic() + timeout
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(timeout)
            try:
                connection.connect(session.endpoint.address)
            except OSError as error:
                return NativeResult('error', f'Extension connection failed before submission: {error}')
            connection.sendall(wire)
            data = b''
            while b'\n' not in data:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Extension request deadline exceeded; acceptance unknown')
                connection.settimeout(remaining)
                part = connection.recv(65536)
                if not part:
                    raise RuntimeError('Extension disconnected; acceptance unknown')
                data += part
                if len(data) > 1024 * 1024:
                    raise ValueError('Extension response exceeds 1 MiB')
            value = json.loads(data.split(b'\n', 1)[0])
            if (value.get('launch_id') != session.launch_id or value.get('native_id') != session.native_id
                    or value.get('message_id') != payload.get('message_id')):
                raise ValueError('Extension receipt identity mismatch; acceptance unknown')
            if value.get('state') not in ('ok', 'native_queued', 'unavailable', 'error', 'unknown'):
                raise ValueError('Invalid extension receipt state')
            return NativeResult(value['state'], value.get('reason', ''), value.get('value'))

    def write_lines(self, session, lines, timeout=10):
        """Submit JSON lines to a local inbox that sends no reply."""
        self.check_session()
        if not session.endpoint or session.endpoint.transport != 'unix-lines':
            return NativeResult('unavailable', 'No local inbox socket')
        wire = ''.join(line + '\n' for line in lines).encode()
        if len(wire) > 1024 * 1024:
            return NativeResult('error', 'Native request exceeds 1 MiB')
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(timeout)
            try:
                connection.connect(session.endpoint.address)
            except OSError as error:
                return NativeResult('error', f'Inbox connection failed before submission: {error}')
            connection.sendall(wire)
            connection.shutdown(socket.SHUT_WR)
            # The inbox closes its side once it has read every line.
            while connection.recv(65536):
                pass
        return NativeResult('ok', 'Written to the inbox')

    def write_prompt_answer(self, session, answer):
        from .prompts import write_answer
        return write_answer(self, session, answer)

    def command_proof(self, session, *, command, args):
        """Reserve an attribution ID under the caller's launch lock before a native rename."""
        from ..plugins import agent_files
        effects.require('rename_session', session.agent_id)
        self.check_session()
        if (self.directory is None or self.stopping or not session.native_id or not session.launch_id
                or command != 'rename' or args != self.properties.get('name')
                or session != SessionHandle.from_records(self.properties, self.facts, self.directory)):
            raise ValueError('No matching live session rename was admitted by core')
        identity = str(uuid4())
        result = CommandResult(id=identity, command=command, args=args, state='unknown',
                               reason='The native rename outcome is unconfirmed')
        agent_files.write_json(self.directory / 'slash' / (identity + '.json'), {
            'schema': 1, 'id': identity, 'agent': self.directory.name, 'command': command, 'args': args,
            'requested_at': now(), 'changes_settings': False, 'session': asdict(session), 'result': asdict(result),
        })
        return identity


def _plugin_as_user(sender):
    """Whether a saved sender may carry a plugin's as_user mark: a valid plugin's own, with no agent, mv2 or
    agent-session mark of any kind."""
    from ..plugins import manifest
    plugin = sender.get('plugin')
    return (isinstance(plugin, str) and bool(manifest.NAME.fullmatch(plugin))
            and sender.get('name') == f'plugin {plugin}'
            and not any(sender.get(key) for key in ('agent_id', 'core', 'agent_process', 'labelled')))


def _person(sender):
    """Whether a saved sender is the person's own mv2 send: named the user, as send saves it, with no agent,
    plugin, mv2 or agent-session mark. A missing or nameless sender isn't proof of the person."""
    return (isinstance(sender, dict) and sender.get('name') == 'user'
            and not any(sender.get(key) for key in ('agent_id', 'plugin', 'core', 'agent_process', 'labelled')))


def framed_text(root, message, *, at=None, listing=False):
    """The recipient's text: who sent the message, then the message as written.

    mv2's own note about a focus's held messages reaches the agent as its one line, with no sender line;
    `listing` (mv2 inbox) still names mv2 as its sender."""
    sender = message.get('from') or {}
    if not listing and message.get('focus_note') and sender.get('core') is True:
        return message['text']
    # The person's own words reach the agent bare, as if typed, with no header or age (the user, 2026-11-20): a
    # person's mv2 send, and a plugin's as_user send relaying what the person wrote, whose record still names the
    # plugin. The inbox listing keeps its header, naming the user for both.
    person = _person(sender)
    as_user = message.get('as_user') is True and _plugin_as_user(sender)
    if (person or as_user) and not listing:
        return message['text']
    name = 'user' if as_user else sender.get('name') or 'user'
    scope = sender.get('universe')
    if sender.get('agent_id') and scope:
        try:
            name = records.properties(Path(scope) / 'state' / 'agents' / sender['agent_id'] / 'properties.json')['name']
        except (OSError, ValueError, KeyError):
            pass
    origin = ''
    if scope and Path(scope).resolve() != Path(root).resolve():
        try:
            origin = f' (in universe {records.properties(Path(scope) / "universe.json")["name"]})'
        except (OSError, ValueError, KeyError):
            origin = f' (in universe {scope})'
    # A steer or follow-up that a focus held as inbox-only says so; it never reaches a harness.
    held = (f' ({message["intended"]}, held while you were focused)'
            if message.get('intended') in ('steer', 'follow-up') else '')
    age = _message_age(message.get('at'), at=at)
    return f'Message from {name}{origin}{held}{" (" + age + ")" if age else ""}:\n{message["text"]}'


def _message_age(sent_at, *, at=None):
    """Only aware, trustworthy elapsed time can qualify a sender header."""
    try:
        sent = datetime.fromisoformat(sent_at)
        current = at if at is not None else datetime.fromisoformat(now())
        if sent.tzinfo is None or current.tzinfo is None:
            return ''
        seconds = (current - sent).total_seconds()
    except (TypeError, ValueError, AttributeError, OverflowError):
        return ''
    if seconds <= 600:
        return ''
    if seconds < 3600:
        amount, unit = int(seconds // 60), 'min'
    elif seconds < 86400:
        amount, unit = int(seconds // 3600), 'hour'
    else:
        amount, unit = int(seconds // 86400), 'day'
    return f'sent {amount} {unit}{"s" if amount != 1 and unit != "min" else ""} ago'


LAUNCH_LOCK_BUSY = "The agent's launch lock is busy. Retry shortly."


@contextmanager
def _snapshot_lock(directory):
    # UI measurements must never wait behind a long native operation. A read
    # whose binding needs repair is unavailable until it can be reconciled.
    with (directory / '.launch.lock').open('a') as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(LAUNCH_LOCK_BUSY) from None
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def adapter_hook(adapter, name):
    """Optional contracts must be declared, not synthesized by __getattr__."""
    try:
        inspect.getattr_static(adapter, name)
    except AttributeError:
        return None
    hook = getattr(adapter, name)
    return hook if callable(hook) else None


def _observed(adapter, session):
    observer = adapter_hook(adapter, 'observed_binding')
    observed = observer(session) if observer else None
    if observed is not None:
        if (not isinstance(observed, ObservedBinding) or not isinstance(observed.evidence, str)
                or not observed.evidence or len(observed.evidence) > 128):
            raise ValueError('Invalid native session observation')
        normalize_session_id(observed.native_id)
        home = agents.sessions.canonical_home(observed.home)
        if session.home is not None and home != session.home:
            raise ValueError('Observed native storage differs from this launch')
    return observed


def session_snapshot(root, directory, properties, facts, *, adapter=None, launch_locked=False, observed_missing=()):
    """Follow session lineage and completed command receipts before exposing the saved settings."""
    from .navigation import require_settled
    require_settled(facts)
    if launch_locked:
        observed_missing = ()  # A diagnostic absence cannot survive an authority recheck.
    properties, facts = _session_snapshot(root, directory, properties, facts, adapter=adapter,
                                          launch_locked=launch_locked, observed_missing=observed_missing)
    pending = directory / 'slash' / 'pending.json'
    if pending in observed_missing or not exists_replaced(pending):
        return properties, facts
    if not launch_locked:
        with _snapshot_lock(directory):
            return session_snapshot(root, directory, properties, facts, adapter=adapter, launch_locked=True)
    from . import slash
    return slash.reconcile(root, directory, properties, facts, adapter=adapter), facts


def _session_snapshot(root, directory, properties, facts, *, adapter=None, launch_locked=False, observed_missing=()):
    """Reconcile adapter evidence before using a native ID. No native probes.

    A provider owns the evidence checks. Core owns launch fencing, the CAS,
    storage scope, ownership and the durable transition.
    """
    effects.require('observed_binding', properties.get('id', 'agent'))
    if launch_locked:
        observed_missing = ()
    if not properties.get('harness') or not properties.get('workspace'):
        # Legacy/minimal records have no observation contract. Resume supplies
        # its normal workspace fallback before opting into this path.
        return properties, facts
    adapter = adapter or harnesses.load(root, properties['harness'])
    journal = directory / 'sessions.jsonl'
    if adapter_hook(adapter, 'observed_binding') is None:
        if journal in observed_missing:
            return properties, facts
        try:
            journal.stat()  # Append-only: absence needs no replacement retry; other errors remain errors.
        except FileNotFoundError:
            return properties, facts
    session = SessionHandle.from_records(properties, facts, directory)
    observed = _observed(adapter, session)
    effective, _ = agents.sessions.effective(directory, properties, observed_missing=observed_missing)
    changed = observed is not None and normalize_session_id(observed.native_id) != session.native_id
    if effective == properties and not changed and not (observed and facts.get('binding_conflict')):
        return properties, facts
    if not launch_locked:
        with _snapshot_lock(directory):
            return session_snapshot(root, directory, properties, facts, adapter=adapter, launch_locked=True)
    current_facts = agents.runtime(directory)
    from .navigation import require_settled
    require_settled(current_facts)
    if current_facts.get('launch_id') != facts.get('launch_id'):
        raise ValueError('Launch changed while reading native session identity; retry')
    current = agents.session_properties(root, directory, launch_locked=True)
    observed = _observed(adapter, SessionHandle.from_records(current, current_facts, directory))
    if observed is not None:
        target = normalize_session_id(observed.native_id)
        if target != current.get('native_session_id'):
            current = agents._rebind_session(root, directory, current.get('native_session_id'), target, 'detected',
                                            current_facts.get('launch_id'), home=observed.home)
        elif current_facts.get('binding_conflict'):
            agents.update_runtime(directory, current_facts['launch_id'], binding_conflict=None)
    return current, agents.runtime(directory)


def missing_socket_problem(root, properties, facts):
    """Name a vanished endpoint only after readiness, with its original child proven live."""
    from .process import process_snapshot, start_matches
    try:
        relay = facts.get('native_relay') or {}
        was_ready = (facts.get('startup_delivery') == 'ready' or relay.get('state') == 'ready'
                     or relay.get('state') == 'lost' and facts.get('state') == 'running'
                     and (facts.get('attachment') or {}).get('readiness') in ('binding', 'legacy-binding'))
        if not was_ready:
            return None  # A starting bridge may not have created its socket yet.
        launch = normalize_session_id(facts.get('launch_id'))
        directory = root / 'state' / 'agents' / properties['id']
        request = read(directory / 'launches' / launch / 'request.json')
        env = request.get('env') or {}
        expected = {'MV2_UNIVERSE': str(root), 'MV2_AGENT_ID': properties['id'],
                    'MV2_AGENT_DIR': str(directory), 'MV2_LAUNCH_ID': launch}
        if any(env.get(key) != value for key, value in expected.items()):
            return None
        proxy, endpoint = request.get('rpc_proxy') or {}, request.get('control_endpoint') or {}
        # The proxy is launch-local; Codex's control_endpoint names the shared
        # daemon and must never be mistaken for a lost frontend socket.
        address = proxy.get('socket_path') or (endpoint.get('address')
                  if endpoint.get('transport') in ('unix-lines', 'unix-websocket') else None)
        if not isinstance(address, str) or not Path(address).is_absolute() or env.get('MV2_CONTROL_SOCKET') != address:
            return None
        try:
            Path(address).stat()
            return None
        except FileNotFoundError:
            pass
        pid = facts.get('pid')
        observed = process_snapshot(pid)
        if (observed is None or observed[1].startswith(('Z', 'X'))
                or not start_matches(facts.get('pid_started'), pid, observed=observed[0])):
            return None
        name = properties.get('name') or properties['id']
        return (f'Native socket {address} is missing while process PID {pid} is still running. '
                f'Stop this launch with mv2 kill {name}, then mv2 resume {name} to recreate its socket. '
                'Saved messages are not resent automatically')
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def connection_problem(root, properties, facts, *, directory=None, restart_only=False):
    """A provider diagnostic cannot erase a valid listing row."""
    try:
        if not restart_only:
            if problem := missing_socket_problem(root, properties, facts):
                return problem
        elif facts.get('state') != 'running' or facts.get('ending_at'):
            return None
        adapter = harnesses.load(root, properties['harness'])
        hook = adapter_hook(adapter, 'connection_problem')
        if hook is None:
            return None
        directory = directory if directory is not None else root / 'state' / 'agents' / properties['id']
        session = SessionHandle.from_records(properties, facts, directory)
        result = effects.call(adapter, 'connection_problem', session)
        if isinstance(result, RestartRequired):
            if (session.state == 'running' and session.launch_id and not facts.get('ending_at')
                    and isinstance(result.reason, str) and result.reason.strip()
                    and (not restart_only or observe(properties, facts)['live'] == 'alive')):
                return result
            return None
        return result if not restart_only and isinstance(result, str) and result else None
    except Exception:
        return None


def context(root, reference, *, reconcile=False):
    directory = agents.directory(root, reference)
    properties = read(directory / 'properties.json')
    facts = agents.runtime(directory)
    adapter = harnesses.load(root, properties['harness'])
    if reconcile:
        properties, facts = session_snapshot(root, directory, properties, facts, adapter=adapter, launch_locked=True)
    return (directory, adapter,
            SessionHandle.from_records(properties, facts, directory),
            NativeExecutor(properties['workspace'], properties, facts, directory=directory))


def stop(root, reference):
    effects.require('stop', reference)
    directory, adapter, session, executor = context(root, reference)
    executor.stopping = True
    live = observe(executor.properties, executor.facts)['live']
    if live in ('stopped', 'dormant'):
        session = replace(session, state=live)
    result = effects.call(adapter, 'stop', session, executor)
    cancelled = cancel_delivery_messages(directory, (result.value or {}).get('cancelled_message_ids', []))
    if result.state != 'ok':
        raise RuntimeError(f'Native stop incomplete: {result.reason}')
    startup = end_startup_messages(directory, session.launch_id, 'Agent stopped before startup delivery')
    return replace(result, value={**(result.value or {}), **cancelled, **startup})


def capabilities(root, reference, run_probe=False):
    effects.require('capabilities', reference)
    directory = agents.directory(root, reference)
    with lock(directory / '.launch.lock'):
        _, adapter, session, executor = context(root, reference, reconcile=True)
    result = effects.call(adapter, 'capabilities', session, executor if run_probe else None)
    # The same runtime snapshot the session came from, never a newer launch's.
    result.update(_plugin_capabilities(adapter, session, executor.facts, result))
    return {name: asdict(value) for name, value in result.items()}


def _plugin_info(adapter, session, facts):
    from ..plugins import harness as plugin_harness
    return plugin_harness, plugin_harness.session_info(session, getattr(adapter, 'family', ''), facts)


def _plugin_capabilities(adapter, session, facts, taken):
    """Capabilities plugins on in the agent's universe add; core's names always win. Never raises."""
    from ..harnesses.types import Capability
    try:
        plugin_harness, info = _plugin_info(adapter, session, facts)
        return {name: Capability(state, reason or '', mechanism)
                for name, (state, reason, mechanism) in plugin_harness.capabilities(info, set(taken)).items()}
    except Exception:
        return {}


def _usage_observation(session, facts, value):
    """Only the captured launch's current conversation can supply turn observations."""
    empty = dict.fromkeys(('model', 'effort', 'observed_at'))
    if not session.native_id or value.get('native_session_id') != session.native_id:
        return empty
    try:
        observed = datetime.fromisoformat(value['observed_at'])
        started = datetime.fromisoformat(facts['started_at'])
        if observed.utcoffset() is None or started.utcoffset() is None or observed < started:
            return empty
    except (KeyError, TypeError, ValueError, OverflowError):
        return empty

    def text(name):
        found = value.get(name)
        return found if isinstance(found, str) and found.strip() and not any(c in found for c in ('\0', '\n', '\r')) else None

    return {'model': text('model'), 'effort': text('effort'), 'observed_at': value['observed_at']}


def _adjusted_usage(adapter, session, facts, result):
    """Filter turn observations for this launch; plugins may adjust only the other usage fields."""
    if result.get('state') != 'ok' or not isinstance(result.get('value'), dict):
        return result
    observation = _usage_observation(session, facts, result['value'])
    value = {**result['value'], **observation}
    try:
        plugin_harness, info = _plugin_info(adapter, session, facts)
        adjusted = plugin_harness.adjust_usage(info, dict(value))
        value = {**adjusted, **observation}
    except Exception:
        pass  # A plugin failure leaves the filtered measurement usable.
    # Identity and observation are one measured fact, not an adjuster's replacement metadata.
    if 'native_session_id' in result['value']:
        value['native_session_id'] = result['value']['native_session_id']
    else:
        value.pop('native_session_id', None)
    return {**result, 'value': value}


def usage_snapshot(root, properties, facts, *, reconciled=False):
    """Nonblocking snapshot; listing can reuse its own already reconciled records."""
    effects.require('get_usage', properties.get('id', 'agent'))
    try:
        adapter = harnesses.load(root, properties['harness'])
        directory = root / 'state' / 'agents' / properties['id']
        if not reconciled:
            properties, facts = session_snapshot(root, directory, properties, facts, adapter=adapter)
        if facts.get('binding_conflict'):
            return NativeResult('unavailable', facts['binding_conflict']).to_dict()
        session = SessionHandle.from_records(properties, facts, directory)
        result = effects.call(adapter, 'get_usage', session).to_dict()
    except Denied:
        raise
    except Exception as error:
        return NativeResult('error', str(error)).to_dict()
    return _adjusted_usage(adapter, session, facts, result)


def operation(root, reference, name, question=''):
    result = _operation(root, reference, name, question)
    return _ask_coded(result) if name == 'ask' else result


def _ask_coded(result):
    """An ask's result with its refusal code, the same for every harness: the adapter's own when it is one of
    ASK_CODES, else timeout for a question that may still be answered and failed for the rest; none for an answer."""
    from ..harnesses.types import ASK_CODES
    state, code = result.get('state'), result.get('code')
    if state == 'ok':
        code = None
    elif code not in ASK_CODES:
        code = 'timeout' if state in ('unknown', 'pending', 'native_queued') else 'failed'
    return {**result, 'code': code}


def _operation(root, reference, name, question=''):
    from .navigation import Switching, require_settled

    if name in ('ask', 'get_usage'):
        effects.require(name, reference)
    directory = agents.directory(root, reference)
    try:
        if name == 'ask' and not question.strip():
            raise ValueError('A side question is required')
        if name == 'ask':
            require_settled(agents.runtime(directory))
            _, adapter, session, executor = context(root, directory.name, reconcile=False)
            if getattr(adapter, 'ask_snapshot_only', False) is True:
                if executor.facts.get('binding_conflict'):
                    return NativeResult('unavailable', executor.facts['binding_conflict']).to_dict()
                # Private-copy providers validate their captured generation in
                # run_once. Asking must never repair the source agent's records.
                return effects.call(adapter, 'ask', session, question, executor).to_dict()
        with lock(directory / '.launch.lock'):
            _, adapter, session, executor = context(root, directory.name, reconcile=True)
            if executor.facts.get('binding_conflict'):
                return NativeResult('unavailable', executor.facts['binding_conflict']).to_dict()
            if name == 'get_usage':
                result = effects.call(adapter, 'get_usage', session, executor).to_dict()
                facts = executor.facts  # the launch the measurement belongs to
            elif name != 'ask':
                return NativeResult('unavailable', f'Unknown operation: {name}').to_dict()
        if name == 'get_usage':
            # Plugins adjust it outside the launch lock, so they never hold sends or stop.
            return _adjusted_usage(adapter, session, facts, result)
        # An answer can take a while: wait outside the launch lock so sends and
        # stop are not held. The question still targets this exact session.
        return effects.call(adapter, 'ask', session, question, executor).to_dict()
    except Denied:
        raise
    except Exception as error:
        if name == 'ask' and isinstance(error, Switching):
            return NativeResult('unavailable', str(error), code='not_settled').to_dict()
        return NativeResult('error', str(error)).to_dict()


def control(root, reference, operation_name):
    """Compatibility for the old native-status tool; new callers use named operations."""
    if operation_name == 'usage':
        return operation(root, reference, 'get_usage')
    if operation_name in ('status', 'activity'):
        return NativeResult('unavailable', 'Native status is not implemented; use list for core launch state').to_dict()
    return NativeResult('unavailable', 'Use a named operation; no native side effect attempted').to_dict()


def flush_startup(root, directory, launch_id, error=None):
    effects.require('send', directory.name)
    # Same lock order as send. Setting ready and taking the batch is atomic with
    # new sends; hold send.lock through submission to preserve batch ordering.
    with lock(directory / '.send.lock'):
        with lock(directory / '.launch.lock'):
            facts = agents.runtime(directory)
            if facts.get('launch_id') != launch_id:
                error = 'Launch changed before delivery; use deliver AGENT --retry'
            elif facts.get('ending_at'):
                error = 'Launch stopped before delivery'
            if error:
                end_startup_messages(directory, launch_id, error)
                if facts.get('launch_id') == launch_id:
                    agents.update_runtime(directory, launch_id, startup_delivery='failed', delivery_error=error)
                return
            agents.update_runtime(directory, launch_id, startup_delivery='ready')
            batch = [message['id'] for message in inbox(directory, all_messages=True, limit=None)['messages']
                     if message['tracking'].get('deferred_launch_id') == launch_id
                     and message['tracking']['submission_state'] == 'pending']
        for message_id in batch:
            deliver(root, directory.name, message_id)
    # Optional, so outside the send and launch locks, after the startup batch.
    from .lifecycle import note_ready
    note_ready(root, directory, launch_id)


def _session_changes(directory, properties, target):
    """The owned lineage from a message's target to the current conversation.

    An arbitrary matching ID is insufficient: the journal must still agree with
    this agent's current harness, canonical home and authoritative pointer.
    """
    effective, rows = agents.sessions.effective(directory, properties)
    if (effective != properties or not properties.get('native_session_home')
            or not rows or rows[-1]['to'] != properties.get('native_session_id')):
        return None
    # Returning to an earlier owned conversation can repeat an ID. Use its
    # latest departure, not an earlier lap through the lineage.
    starts = [index for index, row in enumerate(rows) if row['from'] == target]
    changes = rows[starts[-1]:] if starts else None
    # Missing-conversation recovery retires a lineage rather than moving its
    # input to an unrelated fresh conversation.
    return changes if changes and not any(row.get('kind') == 'fresh-start' for row in changes) else None


def _retired_session(directory, properties, target):
    """Whether a validated fresh start ended the message target’s conversation lineage."""
    effective, rows = agents.sessions.effective(directory, properties)
    if effective != properties:
        return False
    departures = [index for index, row in enumerate(rows) if row['from'] == target]
    return bool(departures and any(row.get('kind') == 'fresh-start' for row in rows[departures[-1]:]))


def retarget_message(directory, properties, message, tracking):
    """Caller holds launch.lock. Move only definitely unaccepted agent input."""
    target = tracking.get('target_session') or message.get('target_session')
    current = properties.get('native_session_id')
    if not target or target == current:
        return tracking
    changes = _session_changes(directory, properties, target)
    if not changes:
        raise ValueError('Message targets a different native session outside this agent\'s lineage; refusing delivery')
    if tracking.get('submission_state', 'pending') not in ('pending', 'failed'):
        raise ValueError('Message may already have been submitted; refusing to move it to another conversation')
    change = {'from': target, 'to': current, 'at': now(),
              'transitions': [{key: row[key] for key in ('id', 'reason')} for row in changes]}
    tracking = {**tracking, 'target_session': current,
                'session_changes': [*tracking.get('session_changes', []), change]}
    update_message(directory, message['id'], target_session=current, session_changes=tracking['session_changes'])
    return tracking


def _launch_only_delivery(adapter, session, delivery):
    """A declared missing delivery path, distinct from a broken connection."""
    # Connected sessions do not need an extra capability/process observation.
    if session.endpoint and session.native_id:
        return None
    capabilities = getattr(adapter, 'capabilities', None)
    if capabilities is None:
        return None
    capability = effects.call(adapter, 'capabilities', session).get('send_follow_up' if delivery == 'follow-up' else 'send_steer')
    return capability if capability and capability.mechanism == 'launch-only' else None


def _can_wake(adapter, session):
    capability = effects.call(adapter, 'capabilities', session).get('wake')
    return capability is not None and capability.state == 'supported'


def wake_unavailable(root, directory, properties, facts):
    """Observe whether the current harness can restart a stopped agent with input."""
    try:
        adapter = harnesses.load(root, properties['harness'])
        return not _can_wake(adapter, SessionHandle.from_records(properties, facts, directory))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return False  # An unreadable capability is not proof that wake is unsupported.


def launch_only_receipt(adapter, session, message, tracking, live):
    """Classify final refusal without writes, inference, or native operations."""
    state = tracking.get('submission_state', 'pending')
    if receipt_failure(tracking):
        return None  # It was accepted; changing bridge policy cannot erase its receipt.
    if state != 'failed' and not (state == 'pending' and not tracking.get('attempts')):
        return None  # Never reclassify accepted or uncertain input.
    previous = (tracking.get('attempts') or [{}])[-1]
    value = previous.get('value')
    if (tracking.get('delivery_method') == 'resume_prompt' or tracking.get('wake_launch_id')
            or isinstance(value, dict) and value.get('wake_refused') is True):
        return None
    capability = _launch_only_delivery(adapter, session, message.get('delivery'))
    if capability is None or live not in ('alive', 'stopped', 'dormant'):
        return None
    if live in ('stopped', 'dormant') and _can_wake(adapter, session):
        return None
    return {'state': 'unavailable', 'ok': False, 'reason': capability.reason,
            'value': {'launch_only': True, 'final': True}}


def launch_only_filter(root, directory, properties, facts, live):
    """Lazy read-only classifier for counting old failures in an observed row."""
    loaded = []
    def final(message, tracking):
        if not loaded:
            try:
                loaded.append((harnesses.load(root, properties['harness']),
                               SessionHandle.from_records(properties, facts, directory)))
            except (OSError, ValueError, TypeError, KeyError):
                loaded.append(None)
        if loaded[0] is None:
            return False
        adapter, session = loaded[0]
        try:
            return launch_only_receipt(adapter, session, message, tracking, live) is not None
        except (OSError, ValueError, TypeError, KeyError):
            return False
    return final


def finalize_launch_only(root, directory, message_id):
    """Persist a final refusal under delivery locks; never invoke send or RPC.

    A reset ledger leaves old messages pending without evidence. When this
    harness has no delivery path, keep them as final manual-reading history.
    Accepted/uncertain input and supported failed wakes keep their prior rules.
    """
    with lock(directory / '.launch.lock'), lock(directory / '.delivery.lock'):
        message, tracking = message_record(directory, message_id)
        if tracking.get('dismissed_at') or _manual_fallback(directory, message, tracking):
            return _dismissed_receipt(message_id)
        if failed_copy_read(tracking):
            return inbox_read_receipt(message_id)
        if receipt_failure(tracking):
            return None  # A later native receipt can still settle this exact attempt.
        state = tracking.get('submission_state', 'pending')
        previous = (tracking.get('attempts') or [{}])[-1]
        value = previous.get('value')
        if ((state != 'failed' and not (state == 'pending' and not tracking.get('attempts')))
                or tracking.get('delivery_method') == 'resume_prompt' or tracking.get('wake_launch_id')
                or isinstance(value, dict) and value.get('wake_refused') is True):
            return None
        _, adapter, session, executor = context(root, directory.name, reconcile=False)
        receipt = launch_only_receipt(adapter, session, message, tracking,
                                      observe(executor.properties, executor.facts)['live'])
        if receipt is None:
            return None
        if failed_inbox_status(directory, message, tracking) == 'waiting':
            return {**receipt, 'value': {'read_inbox': True}}
        update_message(directory, message_id, submission_state='launch-only', final_reason='launch-only',
                       last_receipt=receipt)
        return receipt



def reopen_launch_only(root, directory, message_id):
    """An explicit retry may reconsider a definite policy refusal, never acceptance.

    The caller holds send.lock. Capability lookup uses the current launch under
    its lock; normal delivery rechecks generation and session before submitting.
    """
    effects.require('send', directory.name)
    with lock(directory / '.launch.lock'), lock(directory / '.delivery.lock'):
        message, tracking = message_record(directory, message_id)
        if tracking.get('dismissed_at') or _manual_fallback(directory, message, tracking):
            return False
        if tracking.get('submission_state') != 'launch-only':
            return True  # A concurrent result still goes through normal no-resend checks.
        previous = tracking.get('last_receipt') or (tracking.get('attempts') or [{}])[-1]
        value = previous.get('value')
        if not isinstance(value, dict) or value.get('launch_only') is not True or value.get('final') is not True:
            return False
        _, adapter, session, executor = context(root, directory.name, reconcile=False)
        capabilities = getattr(adapter, 'capabilities', None)
        if capabilities is None:
            return False
        capability = effects.call(adapter, 'capabilities', session, executor).get(
            'send_follow_up' if message.get('delivery') == 'follow-up' else 'send_steer')
        if capability is None or capability.state != 'supported':
            return False
        # Keep the original refusal in attempts. A read alone never creates this
        # reassessment, and a crash here leaves a definite failure, safe to retry.
        receipt = {**previous, 'value': {**value, 'final': False}, 'reconsidered_at': now()}
        update_message(directory, message_id, submission_state='failed', final_reason=None, last_receipt=receipt)
        return True


def _manual_fallback(directory, message, tracking):
    """Finalize an old runner's definite tagged failure on this mutation path, never from a peek."""
    if not inbox_fallback(message, tracking):
        return False
    if not tracking.get('dismissed_at'):
        update_message(directory, message['id'])
    return True


def _dismissed_receipt(message_id):
    return {'state': 'unavailable', 'ok': True, 'message_id': message_id, 'reused': True,
            'reason': 'This message was dismissed; it stays in history and will not be retried',
            'value': {'dismissed': True, 'final': True}}


def inbox_read_receipt(message_id, *, retry=False):
    reason = 'Message already read in the inbox'
    if retry:
        reason += ', not resent'
    return {'state': 'read', 'ok': True, 'message_id': message_id, 'reused': True,
            'reason': reason}


def _final_lineage_receipt(message_id):
    return {'state': 'unavailable', 'ok': False, 'message_id': message_id, 'reused': True,
            'reason': 'This saved message cannot be retried: its conversation is outside the recorded lineage',
            'value': {'outside_lineage': True, 'final': True}}


def _retryable_receipt(receipt):
    value = receipt.get('value')
    return receipt.get('state') == 'error' and isinstance(value, dict) and value.get('definite_failure') is True


def receipt_failure(tracking):
    """Only a failure discovered after acceptance needs a new receipt check before retry."""
    if tracking.get('delivery_method') == 'resume_prompt':
        return False  # A later wake has its own prompt evidence, not the older native receipt.
    _, latest = _receipt_attempt(tracking)
    receipt = latest.get('delivery_receipt') or tracking.get('last_receipt') or {}
    return (tracking.get('submission_state') == 'failed' and _retryable_receipt(receipt)
            and receipt['value'].get('delivery_rejected') is True)


def _receipt_attempt(tracking):
    """Pre-submission diagnostic attempts do not replace the last native submission's identity."""
    attempts = tracking.get('attempts') or []
    for index in range(len(attempts) - 1, -1, -1):
        attempt = attempts[index]
        # Older adapters used the logical message ID on the wire. Their real
        # submission still carries these markers; a pre-submission diagnostic does not.
        legacy = (attempt.get('mode') in ('steer', 'follow-up')
                  and all(isinstance(attempt.get(key), str) and attempt[key]
                          for key in ('message_id', 'native_session_id', 'launch_id')))
        if 'native_message_id' in attempt or legacy:
            return index, attempt
    return len(attempts) - 1, attempts[-1] if attempts else {}


def _receipt_id(message, attempt):
    value = attempt.get('native_message_id')
    return normalize_session_id(value) if value is not None else message['id']


def _check_delivery_receipt(directory, adapter, session, executor, message, tracking):
    receipt = _receipt_evidence(directory, adapter, session, executor, message, tracking)
    target = tracking.get('target_session') or message.get('target_session')
    value = receipt.get('value') if isinstance(receipt.get('value'), dict) else {}
    if target and target != session.native_id and not value.get('outside_lineage'):
        receipt = {**receipt, 'value': {**value, 'native_session_id': target, 'historical_conversation': True}}
    return receipt


def _receipt_evidence(directory, adapter, session, executor, message, tracking):
    """Reconcile receipt evidence under the caller's launch and delivery locks, never submit.

    Opted-in adapters get a private UUID for each actual submission. Earlier
    receipts can update their own attempt, but never the current attempt's state.
    """
    message_id = message['id']
    target = tracking.get('target_session') or message.get('target_session')
    receipt_session = session
    if target and target != session.native_id:
        if not _session_changes(directory, executor.properties, target):
            return {'state': 'unknown', 'ok': False, 'message_id': message_id,
                    'reason': "Message targets a conversation outside this agent's recorded lineage; delivery cannot be checked",
                    'value': {'outside_lineage': True,
                              'retired_by_fresh_start': _retired_session(directory, executor.properties, target)}}
        from .navigation import queue_for
        receipt_session = replace(session, native_id=target, queue_state=queue_for(executor.facts, target))
    if tracking.get('submission_state') == 'failed' and not receipt_failure(tracking):
        return {**(tracking.get('last_receipt') or tracking['attempts'][-1]), 'ok': False}
    saved = tracking.get('native_receipt')
    if isinstance(saved, dict) and saved.get('transcript_confirmed') is True:
        return {'state': 'native_queued', 'ok': True, 'message_id': message_id, 'reused': True,
                'reason': 'Delivery already confirmed', 'value': saved}
    attempts = list(tracking.get('attempts') or [])
    latest_index, latest = _receipt_attempt(tracking)
    try:
        # Late success is recorded on its old attempt without confirming a retry.
        # Only attempt-scoped IDs in this same conversation are revisited here.
        changed = False
        for index, attempt in enumerate(attempts[:latest_index]):
            old = attempt.get('delivery_receipt') or {}
            old_value = old.get('value') if isinstance(old, dict) else None
            if (not attempt.get('native_message_id') or attempt.get('native_session_id') != receipt_session.native_id
                    or isinstance(old_value, dict) and old_value.get('transcript_confirmed') is True):
                continue
            try:
                evidence = effects.call(adapter, 'get_delivery', receipt_session, _receipt_id(message, attempt), executor)
            except Denied:
                raise
            except Exception:
                continue  # A historical read problem cannot change the current attempt.
            if (evidence.state == 'native_queued' and isinstance(evidence.value, dict)
                    and evidence.value.get('transcript_confirmed') is True):
                attempts[index] = {**attempt, 'delivery_receipt': evidence.to_dict()}
                changed = True
        if changed:
            update_message(directory, message_id, attempts=attempts)
        result = effects.call(adapter, 'get_delivery', receipt_session, _receipt_id(message, latest), executor)
        confirmed = isinstance(result.value, dict) and result.value.get('transcript_confirmed') is True
        failure = _retryable_receipt(result.to_dict())
        if not confirmed and not failure:
            from . import delivery_evidence
            result = delivery_evidence.check(directory, adapter, session, executor, message, tracking) or result
        receipt = {**result.to_dict(), 'message_id': message_id,
                   'ok': result.state not in ('error', 'unknown', 'unavailable')}
        if isinstance(result.value, dict) and result.value.get('lost_when_stopped') is True:
            receipt.update(state='cancelled', ok=False)
            update_message(directory, message_id, submission_state='cancelled', final_reason='lost',
                           last_receipt=receipt, native_receipt=result.value, cancelled_at=now())
            return receipt
        changes = {}
        if _retryable_receipt(receipt):
            receipt['value']['delivery_rejected'] = True
            changes = {'submission_state': 'failed', 'native_receipt': receipt['value'],
                       'last_receipt': receipt, 'transcript_confirmed_at': None}
        elif result.state == 'native_queued':
            changes = {'submission_state': 'accepted', 'native_receipt': result.value, 'last_receipt': receipt}
            if (result.value or {}).get('transcript_confirmed') is True:
                changes['transcript_confirmed_at'] = now()
        if changes:
            if latest.get('native_message_id'):
                attempts[latest_index] = {**latest, 'delivery_receipt': receipt}
                changes['attempts'] = attempts
            update_message(directory, message_id, **changes)
        return receipt
    except Denied:
        raise
    except Exception as error:
        return {**NativeResult('error', f'Receipt check failed: {error}',
                              {'repair_terminal': True} if isinstance(error, Unreachable) else None).to_dict(), 'ok': False}


def submit_input(directory, adapter, session, message, executor, *, restart_id=None):
    """Submit one durably reserved input under the caller's launch and delivery locks.

    A new input may claim one FIFO restart. Receipt checks never call this helper.
    The caller owns audit persistence, uncertainty and the once-only decision.
    """
    if not session.native_id:
        return NativeResult('unavailable', 'No exact native session ID bound; retry after binding')
    if restart_id is not None and adapter_hook(adapter, 'continue_queued') is not None:
        from .queue_continuation import claim_restart
        session = claim_restart(directory, session, restart_id)
    return effects.call(adapter, 'send', session, message, executor)


def deliver(root, reference, message_id, retry=False, check=False, *, new_message=False):
    effects.require('get_delivery' if check else 'send', reference)
    directory = agents.directory(root, reference)
    # Recipient submission is serialized with generation changes. Inbox operations
    # take their own shorter lock, separate from read-position changes.
    with lock(directory / '.launch.lock'), lock(directory / '.delivery.lock'):
        message, tracking = message_record(directory, message_id)
        if tracking.get('dismissed_at') or _manual_fallback(directory, message, tracking):
            return _dismissed_receipt(message_id)
        if (retry or check) and failed_copy_read(tracking):
            return inbox_read_receipt(message_id, retry=retry and not check)
        if tracking.get('uncheckable_reported_at'):
            return _final_lineage_receipt(message_id)
        if (check and tracking.get('delivery_method') == 'resume_prompt'
                and tracking.get('submission_state') in ('submitting', 'unknown', 'accepted')):
            from . import wake
            return wake.check(root, directory, message, tracking)
        from . import navigation
        if check and navigation.pending(agents.runtime(directory)):
            reason = 'Receipt check is deferred until the conversation switch resolves'
            return {'state': 'unknown', 'ok': False, 'message_id': message_id,
                    'reason': reason + '; try deliver --check again. Prior acceptance is unchanged',
                    'value': {'evidence_problem': reason, 'check_deferred': True}}
        if not check:
            from . import agent_policy
            if tracking.get('submission_state', 'pending') in ('pending', 'failed'):
                with agent_policy.message_admission(root, directory, message.get('from')) as reason:
                    if reason:
                        return agent_policy.refuse_saved(directory, message, tracking, reason)
            deferred = navigation.defer(directory, message, tracking, agents.runtime(directory),
                                        retry=retry, new_message=new_message)
            if deferred is not None:
                return deferred
        try:
            _, adapter, session, executor = context(root, directory.name, reconcile=True)
        except Denied:
            raise
        except Exception as error:
            receipt = {'state': 'error', 'ok': False, 'message_id': message_id,
                       'reason': f'Cannot load recipient adapter: {error}', 'at': now(),
                       'value': {**({'check_error': True} if check else {}),
                                 **({'repair_terminal': True} if isinstance(error, Unreachable) else {}),
                                 **({'repair_journal': str(error.file)} if isinstance(error, agents.sessions.JournalError) else {})}}
            if tracking.get('submission_state', 'pending') in ('pending', 'failed'):
                update_message(directory, message_id, submission_state='failed',
                               attempts=[*tracking.get('attempts', []), receipt])
            return receipt
        if tracking.get('submission_state') == 'cancelled':
            return {**tracking['last_receipt'], 'state': 'cancelled', 'message_id': message_id, 'reused': True, 'ok': False}
        if tracking.get('submission_state') == 'launch-only':
            receipt = tracking.get('last_receipt') or (tracking.get('attempts') or [{}])[-1]
            return {**receipt, 'message_id': message_id, 'reused': True, 'ok': False}
        deferred = tracking.get('deferred_launch_id')
        if deferred and tracking.get('submission_state') == 'pending':
            if (deferred != session.launch_id or observe(executor.properties, executor.facts)['live'] != 'alive'
                    or executor.facts.get('startup_delivery') == 'failed'):
                reason = executor.facts.get('reason') if deferred == session.launch_id else None
                end_startup_messages(directory, deferred, (reason or 'Launch ended before delivery') + '; use deliver AGENT --retry')
                _, tracking = message_record(directory, message_id)
                if tracking.get('dismissed_at') or _manual_fallback(directory, message, tracking):
                    return _dismissed_receipt(message_id)
            elif check:
                return {'state': 'pending', 'ok': True, 'reason': 'Saved for native delivery once this launch is ready'}
        if check:
            return _check_delivery_receipt(directory, adapter, session, executor, message, tracking)
        if retry and receipt_failure(tracking):
            receipt = _check_delivery_receipt(directory, adapter, session, executor, message, tracking)
            if not _retryable_receipt(receipt):
                return receipt
            _, tracking = message_record(directory, message_id)
            if tracking.get('dismissed_at') or _manual_fallback(directory, message, tracking):
                return _dismissed_receipt(message_id)
        selected_mode = message.get('delivery', 'inbox-only')
        if selected_mode not in ('steer', 'follow-up'):
            raise ValueError('Native delivery requires steer or follow-up')
        previous = tracking.get('attempts', [])
        state = tracking.get('submission_state', 'pending')
        if state in ('accepted', 'unknown', 'submitting') or (state == 'failed' and not retry):
            receipt = previous[-1] if previous else {'state': 'unknown', 'reason': 'No submission receipt recorded; no resend'}
            if state == 'accepted':
                receipt = {**receipt, 'state': 'ok' if tracking.get('delivery_method') == 'resume_prompt' else 'native_queued',
                           'reason': 'Submission already recorded; no resend',
                           'value': tracking.get('native_receipt')}
            if state == 'submitting':
                receipt = {**receipt, 'state': 'unknown', 'reason': 'Previous submission was interrupted; acceptance unknown'}
                update_message(directory, message_id, submission_state='unknown')
            return {**receipt, 'reused': True, 'ok': receipt['state'] not in ('error', 'unavailable', 'unknown')}
        keep_inbox = retry and failed_inbox_status(directory, message, tracking) == 'waiting'
        if keep_inbox:
            if launch_only := _launch_only_delivery(adapter, session, selected_mode):
                return {'state': 'unavailable', 'ok': False, 'reason': launch_only.reason,
                        'value': {'read_inbox': True}}
        if executor.facts.get('native_refusal'):
            receipt = {'state': 'error', 'ok': False, 'reason': executor.facts['native_refusal']['message']}
            update_message(directory, message_id, submission_state='failed', attempts=[*previous, receipt])
            return receipt
        tracking = retarget_message(directory, executor.properties, message, tracking)
        target = tracking.get('target_session') or message.get('target_session')
        relay_lost = (session.native_relay or {}).get('state') == 'lost'
        if not relay_lost and executor.facts.get('startup_delivery') == 'waiting' and observe(executor.properties, executor.facts)['live'] == 'alive':
            update_message(directory, message_id, submission_state='pending', deferred_launch_id=session.launch_id,
                           delivery_method='native', target_session=target or session.native_id,
                           restart_on_delivery=bool(new_message and not retry))
            return {'state': 'pending', 'ok': True, 'reason': 'Saved for native delivery once this launch is ready'}
        try:
            executor.check_session()
        except Denied:
            raise
        except Exception as error:
            result = {'state': 'error', 'reason': f'Pre-submission session check failed: {error}', 'ok': False, 'message_id': message_id,
                      'value': {'repair_terminal': True} if isinstance(error, Unreachable) else None}
            update_message(directory, message_id, submission_state='failed', attempts=[*previous, result])
            return result
        launch_only = _launch_only_delivery(adapter, session, selected_mode)
        if launch_only is not None:
            receipt = {'state': 'unavailable', 'ok': False, 'reason': launch_only.reason,
                       'value': {'launch_only': True, 'final': True}}
            update_message(directory, message_id, submission_state='launch-only', final_reason='launch-only',
                           attempts=[*previous, receipt])
            return receipt
        expected_turn = None
        steer_probe_timed_out = False
        if (selected_mode == 'follow-up' and session.status == 'working'
                and adapter_hook(adapter, 'follow_up_steer') is not None):
            try:
                target_turn = effects.call(adapter, 'follow_up_steer', session, executor)
                steer_probe_timed_out = target_turn is FollowUpSteerOutcome.TIMED_OUT
                if isinstance(target_turn, str) and target_turn:
                    expected_turn = target_turn
                    selected_mode = 'steer'
            except Denied:
                raise
            except (OSError, ValueError, TypeError, RuntimeError):
                pass  # Unavailable evidence leaves the requested follow-up path in place.
        attempt = {'state': 'unknown', 'reason': 'Submission in progress', 'message_id': message_id,
                   'native_session_id': session.native_id, 'mode': selected_mode, 'agent_id': session.agent_id,
                   'launch_id': session.launch_id, 'at': now()}
        if expected_turn is not None:
            attempt['expected_turn_id'] = expected_turn
        native_message_id = (str(uuid4()) if inspect.getattr_static(adapter, 'delivery_attempt_ids', False) is True
                             else message['id'])
        if native_message_id != message['id']:
            attempt['native_message_id'] = native_message_id
        framed = framed_text(root, message)
        delivery_context = {'launch_id': session.launch_id, 'native_id': session.native_id,
                            'home': session.home, 'workspace': session.workspace, 'text': framed, 'since': attempt['at'],
                            **({'native_message_id': native_message_id} if 'native_message_id' in attempt else {})}
        if 'native_message_id' in attempt:
            attempt['delivery_context'] = delivery_context
        # Persist BEFORE the native call: a crash cannot turn uncertain submission
        # into pending and silently replay it on restart.
        with agent_policy.message_admission(root, directory, message.get('from')) as reason:
            if reason:
                return agent_policy.refuse_saved(directory, message, tracking, reason)
            update_message(directory, message_id, submission_state='submitting', target_session=target or session.native_id,
                           delivery_method='native', attempts=[*previous, attempt], restart_on_delivery=False,
                           last_receipt=None, native_receipt=None, transcript_confirmed_at=None,
                           final_reason=None, delivery_context=delivery_context)
        try:
            restart = message_id if not retry and (new_message or tracking.get('restart_on_delivery') is True) else None
            result = submit_input(directory, adapter, session,
                                  Message(native_message_id, message['text'], message.get('from', {}),
                                          delivery=selected_mode, framed=framed, sent_at=message.get('at'),
                                          expected_turn_id=expected_turn),
                                  executor, restart_id=restart)
        except Denied:
            raise
        except Exception as error:
            result = NativeResult('unknown', f'{error}; acceptance unknown; no automatic resend')
        if result.state in ('unavailable', 'error', 'unknown'):
            if problem := missing_socket_problem(root, executor.properties, executor.facts):
                result = replace(result, reason=f'{result.reason}; {problem}' if result.reason else problem)
        receipt = {**attempt, **result.to_dict(), 'ok': result.state not in ('unavailable', 'error', 'unknown')}
        if (steer_probe_timed_out and result.state == 'native_queued' and isinstance(result.value, dict)
                and result.value.get('queued_behind_turn') is True):
            receipt['notices'] = ['mv2 could not verify the running turn. The follow-up may wait for it to end.']
        state = {'native_queued': 'accepted', 'ok': 'accepted', 'pending': 'pending',
                 'unavailable': 'failed', 'error': 'failed', 'unknown': 'unknown'}[result.state]
        launch_only = state == 'failed' and isinstance(result.value, dict) and result.value.get('launch_only') is True
        if launch_only and keep_inbox:
            receipt['value'] = {**result.value, 'final': False, 'read_inbox': True}
        final = launch_only and not keep_inbox and result.value.get('final') is not False
        if final:
            state = 'launch-only'
            receipt['value'] = {**result.value, 'final': True}
        update_message(directory, message_id, submission_state=state, attempts=[*previous, receipt],
                       native_receipt=receipt.get('value'), **({'final_reason': 'launch-only'} if final else {}))
        return receipt


def send_or_wake(root, reference, message_id, retry=False, *, new_message=False):
    """Caller holds .send.lock. Release .launch.lock before start takes it."""
    effects.require('send', reference)
    # Waking a stopped agent launches it, and launching uses this module: the one
    # import that has to wait until the call.
    from . import agent_policy, lifecycle, missing_runtime
    directory = agents.directory(root, reference)
    with lock(directory / '.launch.lock'):
        message, tracking = message_record(directory, message_id)
        if tracking.get('dismissed_at') or _manual_fallback(directory, message, tracking):
            return _dismissed_receipt(message_id)
        if retry and failed_copy_read(tracking):
            return inbox_read_receipt(message_id, retry=True)
        if tracking.get('uncheckable_reported_at'):
            return _final_lineage_receipt(message_id)
        if tracking.get('submission_state', 'pending') in ('pending', 'failed'):
            with agent_policy.message_admission(root, directory, message.get('from')) as reason:
                if reason:
                    return agent_policy.refuse_saved(directory, message, tracking, reason)
        facts = agents.runtime(directory)
        from .navigation import defer
        deferred = defer(directory, message, tracking, facts, retry=retry, new_message=new_message)
        if deferred is not None:
            return deferred
        properties = records.properties(directory / 'properties.json')
        observation = None
        damage = missing_runtime.damage(directory, facts)
        if damage is None:
            observation = observe(properties, facts)
            if damage := missing_runtime.mismatch(directory, facts, observation):
                return _wake_failure(directory, message_id, damage)
        if damage:
            if (tracking.get('submission_state', 'pending') not in ('pending', 'failed')
                    or tracking.get('submission_state') == 'failed' and not retry):
                return _wake_failure(directory, message_id, damage)
            try:
                missing_runtime.require_stopped(directory, properties, facts=facts)
            except (OSError, ValueError, RuntimeError) as error:
                return _wake_failure(directory, message_id, error)
            adapter = harnesses.load(root, properties['harness'])
            session = SessionHandle.from_records(properties, {}, directory)
            executor = None
            live = 'dormant'  # Independent discovery, never the damaged record, proved this.
        else:
            observed_key = observation_key(properties, facts)
            _, adapter, session, executor = context(root, reference, reconcile=True)
            if damage := missing_runtime.damage(directory, executor.facts):
                return _wake_failure(directory, message_id, damage)
            if observation_key(executor.properties, executor.facts) != observed_key:
                observation = observe(executor.properties, executor.facts)
            if damage := missing_runtime.mismatch(directory, executor.facts, observation):
                return _wake_failure(directory, message_id, damage)
            live = (observation or observe(executor.properties, executor.facts))['live']
        state = tracking.get('submission_state', 'pending')
        eligible = state == 'pending' or (retry and state == 'failed')
        wake = eligible and live in ('stopped', 'dormant') and message.get('delivery') in ('steer', 'follow-up')
        if wake and receipt_failure(tracking):
            with lock(directory / '.delivery.lock'):
                message, tracking = message_record(directory, message_id)
                if tracking.get('dismissed_at') or _manual_fallback(directory, message, tracking):
                    return _dismissed_receipt(message_id)
                if not receipt_failure(tracking):
                    return {'state': 'unknown', 'ok': False, 'message_id': message_id,
                            'reason': 'Delivery changed while preparing its retry; check it again'}
                if executor is None:
                    return {'state': 'unknown', 'ok': False, 'message_id': message_id,
                            'reason': 'Cannot recheck the previous delivery attempt until the agent records are repaired'}
                receipt = _check_delivery_receipt(directory, adapter, session, executor, message, tracking)
                if not _retryable_receipt(receipt):
                    return receipt
                _, tracking = message_record(directory, message_id)
                if tracking.get('dismissed_at') or _manual_fallback(directory, message, tracking):
                    return _dismissed_receipt(message_id)
        if wake and not _can_wake(adapter, session):
            launch_only = _launch_only_delivery(adapter, session, message['delivery']) is not None
            receipt = {'state': 'unavailable', 'ok': False, 'reason': 'This harness cannot wake with an interactive resume prompt',
                       'value': {'launch_only': launch_only, 'final': launch_only, 'wake_refused': True}}
            if retry and failed_inbox_status(directory, message, tracking) == 'waiting':
                return {**receipt, 'value': {'read_inbox': True}}
            update_message(directory, message_id, submission_state='launch-only' if launch_only else 'failed',
                           attempts=[*tracking.get('attempts', []), receipt],
                           **({'final_reason': 'launch-only'} if launch_only else {}))
            return receipt
    if not wake:
        return deliver(root, reference, message_id, retry=retry, new_message=new_message)
    try:
        previous_socket = (executor.facts.get('tmux') or {}).get('socket') if executor else None
        paused = (session.queue_state or {}).get('state') in ('paused', 'interrupting')
        queued_wake = ((paused and session.attachment is not None
                        and session.attachment.readiness in ('binding', 'legacy-binding')
                        and adapter_hook(adapter, 'continue_queued') is not None)
                       or receipt_failure(tracking) and inspect.getattr_static(adapter, 'delivery_attempt_ids', False) is True)
        options = {'_queue_wake': True, '_restart_queue': bool(new_message and not retry)} if queued_wake else {}
        launched = lifecycle.start(root, resume=reference, resume_message_id=message_id,
                                   socket_path=previous_socket, **options)
        _, tracking = message_record(directory, message_id)
        if tracking.get('submission_state') in ('accepted', 'failed', 'unknown'):
            receipt = tracking['attempts'][-1]
        else:
            receipt = {'state': 'pending', 'ok': True, 'reason':
                       'Resuming the bridge before queued message delivery' if queued_wake else
                       'Resuming with this message as the interactive starting prompt',
                       'value': {'launch_id': launched['runtime']['launch_id'], 'transcript_confirmed': None}}
        return {**receipt, 'notices': launched['notices']} if launched.get('notices') else receipt
    except lifecycle.WakeMessageRead:
        return inbox_read_receipt(message_id, retry=retry)
    except Denied:
        raise
    except Exception as error:
        return _wake_failure(directory, message_id, error)


def _wake_failure(directory, message_id, error):
    _, tracking = message_record(directory, message_id)
    receipt = {'state': 'error', 'ok': False, 'reason': f'Could not wake agent: {error}',
               'value': {'wake_refused': True, **({'read_inbox': True} if isinstance(error, WakeNeedsInbox) else {}),
                         **({'repair_terminal': True} if isinstance(error, Unreachable) else {}),
                         **({'repair_runtime': str(error.file)}
                   if isinstance(error, records.RecordError) and error.file.name == 'runtime.json' else {})}}
    # If startup was registered, uncertainty belongs to the runner. Never
    # turn a possibly submitted command-line prompt into a retryable failure.
    if tracking.get('submission_state', 'pending') in ('pending', 'failed'):
        update_message(directory, message_id, submission_state='failed', attempts=[*tracking.get('attempts', []), receipt])
    return receipt


def _same_path(left, right) -> bool:
    if not isinstance(left, str) or not left or '\0' in left:
        return False
    try:
        return Path(left).resolve() == Path(right).resolve()
    except (OSError, ValueError):
        return False


def _shell_callback_allowed(root, directory, canonical_launch, properties, facts, request, env):
    """Return the validated cleanup_files allowlist if this callback is authorized, else None."""
    if (not isinstance(properties, dict) or not isinstance(facts, dict) or not isinstance(request, dict)
            or facts.get('launch_id') != canonical_launch
            or facts.get('state') not in ('starting', 'running')
            or facts.get('ending_at')
            or facts.get('cleanup_retired')
            or (facts.get('native_mode') or {}).get('mode') != 'bridge'
            or request.get('shell_callback') is not True
            or env.get('MV2_SHELL_CALLBACK') != '1'):
        return None
    agent_id = properties.get('id')
    req_env = request.get('env') if isinstance(request.get('env'), dict) else {}
    if (not isinstance(agent_id, str) or not agent_id
            or req_env.get('MV2_AGENT_ID') != agent_id
            or env.get('MV2_AGENT_ID') != agent_id
            or req_env.get('MV2_LAUNCH_ID') != canonical_launch
            or env.get('MV2_LAUNCH_ID') != canonical_launch
            or not _same_path(req_env.get('MV2_UNIVERSE'), root)
            or not _same_path(env.get('MV2_UNIVERSE'), root)):
        return None
    if 'MV2_AGENT_DIR' in req_env and not _same_path(req_env.get('MV2_AGENT_DIR'), directory):
        return None
    if 'MV2_AGENT_DIR' in env and not _same_path(env.get('MV2_AGENT_DIR'), directory):
        return None
    raw_allowed = request.get('cleanup_files')
    if raw_allowed is None:
        return ()
    if isinstance(raw_allowed, (str, bytes)) or not isinstance(raw_allowed, (list, tuple)):
        return None
    allowed = tuple(raw_allowed)
    launch_files.validate_paths(allowed)
    return allowed


def shell_callback(root, directory, launch_id, environment=None) -> bool:
    """Run an adapter's optional in-session tool-shell callback under core launch and runtime fences."""
    env = os.environ if environment is None else environment
    if not launch_id or env.get('MV2_SHELL_CALLBACK') != '1':
        return False
    try:
        canonical_launch = normalize_session_id(launch_id)
    except ValueError:
        return False
    root, directory = Path(root), Path(directory)
    launch_dir = directory / 'launches' / canonical_launch
    try:
        properties = retry_missing(lambda: read(directory / 'properties.json'))
        facts = retry_missing(lambda: read(directory / 'runtime.json'))
        request = launch_files.read_request(directory, canonical_launch)
        allowed_files = _shell_callback_allowed(root, directory, canonical_launch, properties, facts, request, env)
    except (OSError, ValueError):
        return False
    if allowed_files is None:
        return False
    adapter = harnesses.load(root, properties['harness'])
    hook = adapter_hook(adapter, 'shell_callback')
    if hook is None:
        return False
    session = SessionHandle.from_records(properties, facts, directory)
    result = effects.call(adapter, 'shell_callback', session, dict(env))
    if result is None:
        return False
    if not isinstance(result, ShellCallbackResult):
        raise ValueError('shell_callback must return a ShellCallbackResult or None')
    target_id = normalize_session_id(result.native_id) if result.native_id is not None else None
    bridge_name = None
    if result.bridge is not None:
        from ..tools.runtime_update import bridge_id
        bridge_name = bridge_id(result.bridge)
    if result.launch_files:
        if not isinstance(result.launch_files, Mapping):
            raise ValueError('shell_callback launch_files must map relative paths to text content')
        allowed_set = set(allowed_files)
        for key, value in result.launch_files.items():
            if not isinstance(value, str):
                raise ValueError(f'shell_callback launch file content must be text: {key!r}')
            try:
                value.encode('utf-8')
            except UnicodeEncodeError as error:
                raise ValueError(f'shell_callback launch file content must be valid UTF-8 text: {key!r}') from error
            launch_files.validate_path(key)
            if key not in allowed_set:
                raise ValueError(f'shell_callback launch file is not declared in cleanup_files: {key!r}')
        launch_files.validate_paths(result.launch_files.keys())
    # Same lock order as session_properties and _rebind_session: launch -> runtime -> namespace -> properties.
    with lock(directory / '.launch.lock', create_parent=False), lock(directory / '.runtime.lock', create_parent=False):
        try:
            current_props = retry_missing(lambda: read(directory / 'properties.json'))
            current_facts = agents.runtime(directory)
            current_request = launch_files.read_request(directory, canonical_launch)
            current_allowed = _shell_callback_allowed(
                root, directory, canonical_launch, current_props, current_facts, current_request, env,
            )
        except (OSError, ValueError):
            return False
        if current_allowed is None:
            return False
        if result.launch_files and not set(result.launch_files).issubset(set(current_allowed)):
            return False
        if target_id is not None:
            effective_props, _ = agents.sessions.effective(directory, current_props)
            current_id = effective_props.get('native_session_id')
            if current_id is None or (current_id == target_id and current_props.get('native_session_id') != target_id):
                current_props = agents._bind_session_locked(root, directory, target_id, canonical_launch)
            elif current_id != target_id:
                # A tool shell must never silently rebind an already bound agent to another conversation.
                return False
            if current_props.get('native_session_id') != target_id:
                return False
        if result.launch_files:
            launch_files.write_files(launch_dir, result.launch_files, allowed=current_allowed, agent_dir=directory)
        if bridge_name is not None and (
            current_facts.get('native_bridge') != bridge_name
            or current_facts.get('startup_prompt') is not None
        ):
            current_facts['native_bridge'] = bridge_name
            current_facts['startup_prompt'] = None
            current_facts['observed_at'] = now()
            write(directory / 'runtime.json', current_facts)
    from .lifecycle import note_ready
    note_ready(root, directory, canonical_launch)
    return True


def try_shell_callback(root, directory, launch_id, environment=None) -> bool:
    """Run a best-effort adapter callback from a tool shell."""
    env = os.environ if environment is None else environment
    if not launch_id or env.get('MV2_SHELL_CALLBACK') != '1':
        return False
    try:
        return shell_callback(root, directory, launch_id, env)
    except Exception:
        return False
