"""One terminal child per launch; no central supervisor or model loop."""
import asyncio
from contextlib import nullcontext, suppress
import errno
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import threading

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from multiverse.universe.agents import update_runtime, mutate_runtime, bind_session, runtime, stage_before_boundary
from multiverse.store import exists_replaced, fast_test_timings, lock, now, read, retry_missing, write
from multiverse.runtime.listen_proof import pid_namespace
from multiverse.runtime import launch_size
from multiverse.runtime.process import process_started


STARTUP_SECONDS = 2
OUTPUT_LINES = 40
OUTPUT_BYTES = 8192


def _startup_seconds():
    return .2 if fast_test_timings() else STARTUP_SECONDS


def _read_record(path):
    """Read this runner's replace-published identity, runtime or launch request."""
    return retry_missing(lambda: read(path))


def bounded_output(text):
    """Keep a small, printable terminal tail, including partial Unicode safely."""
    text = ''.join(character for character in text if character.isprintable() or character in '\n\t')
    text = '\n'.join(text.rstrip().splitlines()[-OUTPUT_LINES:])
    return text.encode('utf-8')[-OUTPUT_BYTES:].decode('utf-8', errors='ignore')


def _finish_relay_events(agent_dir, launch_id, proxy, *, stopping=lambda: False):
    """Keep admitted edges before marking their exact launch terminal."""
    if proxy is not None:
        while stage_before_boundary(agent_dir, proxy.stage_boundary_events) is False:
            if stopping():
                print('Multiverse stopped with native relay metadata that could not be saved', file=sys.stderr)
                return
            if not agent_dir.is_dir() or runtime(agent_dir).get('launch_id') != launch_id:
                return
            time.sleep(.05)


def launch_diagnostic(agent_dir, launch_id, reason):
    """Snapshot only this launch's owned pane; never redirect the child's TTY."""
    from multiverse.terminal.tmux import owned
    facts = runtime(agent_dir)
    if facts.get('launch_id') != launch_id:
        return {}
    output, unavailable = '', None
    try:
        backend, pane = owned(_read_record(agent_dir / 'properties.json'), facts, states=('alive', 'ending', 'stopped'))
        output = bounded_output(backend.run('capture-pane', '-p', '-S', f'-{OUTPUT_LINES}', '-t', pane))
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
        unavailable = bounded_output(str(error))
    reason = bounded_output(reason)
    if output:
        reason += '\nLast terminal output:\n' + output
    else:
        reason += '\nTerminal output unavailable' + (': ' + unavailable if unavailable else ' (pane was empty)')
    relative = Path('launches') / launch_id / 'output-tail.txt'
    try:
        (agent_dir / relative).parent.mkdir(parents=True, exist_ok=True)
        (agent_dir / relative).write_text(output, encoding='utf-8')
    except OSError as error:
        return {'reason': reason + '\nCould not save terminal output: ' + bounded_output(str(error))}
    return {'reason': reason, 'output_tail_file': str(relative)}


def cleanup_wrapper(launch):
    """Run outside the pane so removing it cannot interrupt its own cleanup."""
    from multiverse.terminal.tmux import owned, observe
    agent_dir = launch.parent.parent
    if not exists_replaced(agent_dir / 'properties.json'):
        return
    with lock(agent_dir / '.launch.lock'):
        facts = runtime(agent_dir)
        if facts.get('launch_id') != launch.name or 'exit_code' not in facts or facts.get('ending_at'):
            return  # A replacement or an explicit kill owns its own teardown.
        try:
            properties = _read_record(agent_dir / 'properties.json')
            try:
                backend, pane = owned(properties, facts, states=('stopped',))
            except ValueError:
                if observe(properties, facts)['live'] != 'dormant':
                    raise
            else:
                # Detach before removing the pane: tmux would otherwise move
                # its clients into another agent's remaining session.
                clients = backend.run('list-clients', '-t', pane, '-F', '#{client_name}\t#{pane_id}')
                for client in clients.splitlines():
                    name, _, viewed_pane = client.partition('\t')
                    if name and viewed_pane == pane:
                        try:
                            backend.run('detach-client', '-t', name)
                        except RuntimeError:
                            # A client can detach itself between observation and
                            # the command. Only a still-attached client blocks removal.
                            remaining = backend.run('list-clients', '-t', pane, '-F', '#{client_name}\t#{pane_id}')
                            if client in remaining.splitlines():
                                raise
                backend.run('kill-pane', '-t', pane)
            update_runtime(agent_dir, launch.name, state='dormant', status='unknown', dormant_at=now(),
                           wrapper_cleanup={'state': 'done'})
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
            update_runtime(agent_dir, launch.name,
                           error=f'Automatic wrapper cleanup failed: {error}; use kill AGENT to retry',
                           wrapper_cleanup={'state': 'failed', 'reason': str(error)})


def schedule_wrapper_cleanup(launch):
    agent_dir = launch.parent.parent
    try:
        with lock(agent_dir / '.launch.lock'):
            facts = runtime(agent_dir)
            if facts.get('launch_id') != launch.name or facts.get('ending_at'):
                return
            update_runtime(agent_dir, launch.name, wrapper_cleanup={'state': 'pending'})
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--cleanup-wrapper', str(launch)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    except (OSError, ValueError) as error:
        if runtime(agent_dir).get('launch_id') == launch.name:
            update_runtime(agent_dir, launch.name,
                           error=f'Automatic wrapper cleanup failed: {error}; use kill AGENT to retry',
                           wrapper_cleanup={'state': 'failed', 'reason': str(error)})


class UsagePublisher:
    """Publish adapter observations only into their exact running launch."""
    def __init__(self, agent_dir, launch_id):
        self.agent_dir, self.launch_id = agent_dir, launch_id

    def __call__(self, usage):
        try:
            def changes(facts):
                from multiverse.runtime.navigation import pending
                properties = _read_record(self.agent_dir / 'properties.json')
                if (facts.get('state') != 'running' or pending(facts)
                        or not usage.get('native_session_id')
                        or properties.get('native_session_id') != usage['native_session_id']):
                    return None
                previous = facts.get('usage')
                previous = previous if isinstance(previous, dict) else {}
                if usage != {key: value for key, value in previous.items() if key != 'reported_at'}:
                    return {'usage': {**usage, 'reported_at': now()}}
            mutate_runtime(self.agent_dir, self.launch_id, changes)
        except (OSError, ValueError, TypeError):
            pass  # A stale launch or unavailable runtime cannot affect native work.


class RelayPublisher:
    """Keep fatal transport loss separate from optional launch diagnostics."""
    def __init__(self, agent_dir, launch_id):
        self.agent_dir, self.launch_id = agent_dir, launch_id

    def post_bind(self, settled, notice):
        from multiverse.display import notice_lines

        def changes(facts):
            relay = facts.get('native_relay') or {}
            if (facts.get('state') != 'running' or facts.get('ending_at')
                    or facts.get('native_refusal') or relay.get('state') != 'ready'):
                return None
            relay = {key: value for key, value in relay.items() if key != 'post_bind_pending'}
            if settled:
                relay['post_bind_done'] = True
            result = {'native_relay': relay}
            if notice is not None:
                result['error'] = 'Native launch relay: ' + notice
                result['launch_notices'] = notice_lines(facts.get('launch_notices'), [notice])
            return result

        mutate_runtime(self.agent_dir, self.launch_id, changes)

    def __call__(self, detail):
        try:
            bound = _read_record(self.agent_dir / 'properties.json').get('native_session_id')
        except FileNotFoundError:
            return  # Removed agents have no transport state to publish.
        recovery = ('Kill then resume the agent; native work may still be running.' if bound else
                    'Kill this unbound launch and spawn again.')
        reason = 'Native relay lost. ' + recovery
        def changes(facts):
            if facts.get('state') not in ('starting', 'running'):
                return None
            # Legacy records may not yet have an independent native status.
            # Save it before transport loss makes the display unknown.
            result = {'status': 'unknown', 'native_relay': {
                'state': 'lost', 'reason': reason, 'detail': detail, 'at': now()}}
            previous = facts.get('native_relay')
            if isinstance(previous, dict) and (previous.get('state') == 'ready' or previous.get('bound') is True):
                result['native_relay']['bound'] = True  # This launch passed its initial binding before loss.
            known = facts.get('native_status_value', facts.get('status'))
            if known in ('working', 'waiting', 'idle'):
                result['native_status_value'] = known
            return result
        try:
            if mutate_runtime(self.agent_dir, self.launch_id, changes) is None:
                return
        except (FileNotFoundError, ValueError):
            return  # A replaced launch cannot publish transport loss.
        from multiverse.runtime.recovery import schedule
        schedule(self.agent_dir, self.launch_id)


class StatusWatcher:
    """Core-owned observer, bounded by one terminal launch and exact binding."""
    def __init__(self, agent_dir, launch_id, root, *, before_status_event=None):
        self.agent_dir, self.launch_id, self.root = agent_dir, launch_id, root
        self.before_status_event = before_status_event
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, name='native-status', daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stopped.set()
        self.thread.join(5)
        if self.thread.is_alive():
            raise TimeoutError('Native status connection is still closing')

    def _run(self):
        try:
            asyncio.run(self._observe())
        except Exception:
            # Optional observations must not take down the interactive terminal.
            # _observe's finally publishes unknown with its exact binding.
            # An unscoped fallback here could overwrite a newer conversation.
            pass

    def _publish(self, status, native_id=None, generation=None):
        if status not in ('working', 'waiting', 'idle', 'unknown'):
            status = 'unknown'
        try:
            def changes_for(facts):
                from multiverse.runtime.navigation import pending
                if (pending(facts) or native_id is not None and (
                        _read_record(self.agent_dir / 'properties.json').get('native_session_id') != native_id
                        or facts.get('session_generation', 0) != generation)):
                    return None
                if facts.get('state') != 'running':
                    return None
                known = facts.get('native_status_value', facts.get('status'))
                changes = {}
                if known in ('working', 'waiting', 'idle'):
                    changes['native_status_value'] = known
                if status != 'unknown':
                    changes['native_status_value'] = status
                    if known != status:
                        changes.update(recovery_snapshot=None,
                                       native_status_version=facts.get('native_status_version', 0) + 1)
                # An optional observer never restores the primary connection.
                lost = (facts.get('native_relay') or {}).get('state') == 'lost'
                changes['status'] = 'unknown' if lost else status
                return changes if any(facts.get(key) != value for key, value in changes.items()) else None
            mutate_runtime(self.agent_dir, self.launch_id, changes_for, status_observed=True,
                           before_status_event=self.before_status_event)
        except (OSError, ValueError):
            pass  # A new launch or a removed agent can never inherit this stream.

    async def _observe(self):
        from multiverse import harnesses
        from multiverse.runtime import rpc
        from multiverse.harnesses.types import SessionHandle
        properties = _read_record(self.agent_dir / 'properties.json')
        adapter = harnesses.load(self.root, properties['harness'])
        describe = getattr(adapter, 'status_watch', None)
        if describe is None:
            return
        task = None
        native_id = None
        generation = None
        try:
            while not self.stopped.is_set():
                facts = _read_record(self.agent_dir / 'runtime.json')
                properties = _read_record(self.agent_dir / 'properties.json')
                if facts.get('launch_id') != self.launch_id or facts.get('state') not in ('starting', 'running'):
                    return
                if facts.get('state') == 'starting':
                    await asyncio.sleep(.1)
                    continue
                changed = (properties.get('native_session_id'), facts.get('session_generation', 0)) != (native_id, generation)
                if task is not None and changed:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    task = None
                elif task is not None and task.done():
                    return
                if task is None and properties.get('native_session_id'):
                    from multiverse.runtime.navigation import pending
                    if pending(facts):
                        await asyncio.sleep(.1)
                        continue
                    session = SessionHandle.from_records(properties, facts, self.agent_dir)
                    specification = describe(session)
                    if specification is None:
                        return
                    native_id, generation = session.native_id, facts.get('session_generation', 0)
                    from multiverse.runtime.attachments import connection_logger
                    # Bind each callback to this observation, including a final
                    # unknown from the old stream after the pointer has moved.
                    publish = lambda status, identity=native_id, epoch=generation: self._publish(status, identity, epoch)
                    task = asyncio.create_task(rpc.watch(*specification, publish,
                                              record_connection=connection_logger(self.agent_dir / 'launches' / self.launch_id)))
                await asyncio.sleep(1)
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._publish('unknown', native_id, generation)


class StartupDelivery:
    """Deliver this launch's durable startup queue once its bridge is ready."""
    def __init__(self, agent_dir, launch_id, root, prompt_protocol=None):
        self.agent_dir, self.launch_id, self.root = agent_dir, launch_id, root
        self.prompt_protocol = prompt_protocol
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, name='startup-delivery', daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stopped.set()
        self.thread.join(5)
        if self.thread.is_alive():
            raise TimeoutError('Startup delivery is still closing')

    def _run(self):
        from multiverse.runtime import lifecycle
        from multiverse import harnesses
        from multiverse.runtime import native
        error = 'Launch ended before startup delivery; use deliver AGENT --retry'
        try:
            adapter = harnesses.load(self.root, _read_record(self.agent_dir / 'properties.json')['harness'])
            while not self.stopped.is_set():
                result = lifecycle.wait_ready(self.root, self.agent_dir, self.launch_id, adapter, .5,
                                              include_delivery=False, settle_on_timeout=False, stop_at_prompt=False)
                if result['ready']:
                    if self.prompt_protocol is not None:
                        if self.prompt_protocol.prompt_error:
                            error = 'Interactive starting prompt failed: ' + self.prompt_protocol.prompt_error
                            break
                        if not self.prompt_protocol.prompt_submitted:
                            self.stopped.wait(.05)
                            continue
                    error = None
                    break
                if not result.get('timed_out') and not result.get('startup_prompt'):  # a prompt: keep waiting
                    error = result['error'] + '; startup messages remain saved for deliver AGENT --retry'
                    break
        except Exception as failure:
            error = f'Startup delivery failed: {failure}; messages remain saved for deliver AGENT --check'
        try:
            facts = runtime(self.agent_dir)
            if error and facts.get('launch_id') == self.launch_id and facts.get('reason'):
                error = facts['reason'] + '\nStartup messages remain saved for deliver AGENT --retry'
            native.flush_startup(self.root, self.agent_dir, self.launch_id, error)
        except Exception as failure:
            try:
                update_runtime(self.agent_dir, self.launch_id, startup_delivery='failed', delivery_error=str(failure))
            except (OSError, ValueError):
                pass


class RefusalMonitor:
    """Observe only this owned pane's current visible native startup screen."""
    def __init__(self, agent_dir, launch_id, root, adapter, executable):
        self.agent_dir, self.launch_id, self.root = agent_dir, launch_id, root
        self.describe, self.executable = getattr(adapter, 'launch_refusal', None), executable
        self.supports = getattr(adapter, 'supports_launch_refusal', None)
        self.started = getattr(adapter, 'launch_started', None)
        # A prompt the person answers before the session starts: recorded while it shows, never a failure.
        self.prompt = getattr(adapter, 'launch_prompt', None)
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, name='native-launch-refusal', daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stopped.set()
        self.thread.join(5)
        if self.thread.is_alive():
            raise TimeoutError('Native refusal observation is still closing')

    def _settled(self, state, *, deadline=None):
        from multiverse.runtime.refusal import settle_startup
        try:
            if settle_startup(self.agent_dir, self.launch_id, state, deadline=deadline):
                from multiverse.runtime.lifecycle import note_ready
                note_ready(self.root, self.agent_dir, self.launch_id)
        except (OSError, ValueError):
            pass  # Never recreate a removed launch or follow a replacement.

    def _run(self):
        from multiverse.plugins.harness import version_of
        from multiverse.runtime import native, refusal
        from multiverse.terminal.tmux import owned
        facts = runtime(self.agent_dir)
        deadline = refusal.startup_deadline(facts)
        if (facts.get('launch_id') != self.launch_id or facts.get('ending_at')
                or facts.get('state') not in ('starting', 'running')
                or (facts.get('native_relay') or {}).get('state') == 'lost'):
            return
        versions = facts.get('native_versions')
        version = (versions.get('cli') if isinstance(versions, dict) else None) or version_of(self.executable)
        if self.supports is not None and not self.supports(version):
            self._settled('unsupported')
            return  # No known native layout: do no pane observation or launch locking.
        shown = None  # the startup prompt recorded now
        bridged = False
        # A prompt on screen keeps the watch past the window: it may be answered much later, and then the session starts.
        while not self.stopped.is_set() and (time.monotonic() < deadline or shown is not None):
            try:
                # Never wait behind a long send/stop. The snapshot is exact and
                # contains no scrollback, command transcript or inferred status.
                with native._snapshot_lock(self.agent_dir):
                    facts = runtime(self.agent_dir)
                    if (facts.get('launch_id') != self.launch_id or facts.get('ending_at')
                            or facts.get('state') not in ('starting', 'running') or facts.get('native_refusal')
                            or (facts.get('native_relay') or {}).get('state') == 'lost'):
                        return
                    if ((facts.get('attachment') or {}).get('readiness') in ('binding', 'legacy-binding')
                            and facts.get('state') == 'running'
                            and (facts.get('native_relay') or {}).get('state') == 'ready'):
                        return  # Structured binding succeeded; later navigation is not a launch refusal.
                    if callable(self.prompt) and facts.get('native_bridge'):
                        bridged = True  # its plugin reported: the session started, whatever the pane still shows
                        break
                    properties = _read_record(self.agent_dir / 'properties.json')
                    backend, pane = owned(properties, facts)
                    text = backend.run('capture-pane', '-p', '-t', pane)[-32768:]
                    cursor = backend.run('display-message', '-p', '-t', pane, '#{cursor_flag}\t#{cursor_x}\t#{cursor_y}\t#{pane_width}').split('\t')
                    # Recheck tags after both observations as well as before.
                    owned(properties, facts)
                if time.monotonic() >= deadline and shown is None:
                    break  # A slow pane query cannot extend startup classification.
                x = y = width = None
                if len(cursor) in (3, 4):
                    try:
                        x, y = int(cursor[1]), int(cursor[2])
                    except ValueError:
                        pass  # Unknown position cannot identify a successful composer.
                if len(cursor) == 4:
                    try:
                        width = int(cursor[3])
                        if width <= 0:
                            width = None
                    except ValueError:
                        pass
                snapshot = {'cli_version': version, 'text': text,
                            'cursor_visible': {'0': False, '1': True}.get(cursor[0]) if len(cursor) in (3, 4) else None,
                            'cursor_x': x, 'cursor_y': y, 'width': width, 'native_id': properties.get('native_session_id')}
                evidence = self.describe(snapshot) if callable(self.describe) else None
                if evidence is not None:
                    refusal.record(self.agent_dir, self.launch_id, evidence, observation_deadline=deadline)
                    return
                if callable(self.started) and self.started(snapshot) is True:
                    late = shown is not None and time.monotonic() >= deadline
                    if callable(self.prompt):
                        refusal.note_started(self.agent_dir, self.launch_id)
                    # A prompt held the watch open past the window: the start that ends it still settles startup.
                    self._settled('started', deadline=None if late else deadline)
                    return  # Settles startup observation only; no binding or permission authority.
                if callable(self.prompt):
                    try:
                        asked = refusal.startup_prompt(self.prompt(snapshot))
                    except ValueError:
                        asked = None  # an answer that isn't one names nothing
                    if asked != shown:
                        if not refusal.note_prompt(self.agent_dir, self.launch_id, asked):
                            return  # the launch ended or was refused
                        shown = asked
            except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError):
                pass  # Unavailable or unknown evidence cannot identify a refusal.
            self.stopped.wait(1 if time.monotonic() >= deadline else min(.25, max(0, deadline - time.monotonic())))
        if bridged:
            late = shown is not None and time.monotonic() >= deadline
            refusal.note_started(self.agent_dir, self.launch_id)
            self._settled('started', deadline=None if late else deadline)
            return
        if not self.stopped.is_set():
            self._settled('unverified')


def launch_environment(request):
    env = {key: value for key, value in os.environ.items() if not key.startswith('MV2_')}
    for key in request.get('unset_env', []):
        env.pop(key, None)
    env.update(request['env'])
    if not isinstance(env.get('MV2_AGENT_ID'), str):
        env.pop('MV2_AGENT_ID', None)  # Missing identity stays absent from the exec environment.
    env.pop('MV2_FIRST_TASK', None)
    if request.get('task_launch') is True or request.get('resume_message_id'):
        env['MV2_FIRST_TASK'] = '1'
    env.pop('MV2_SHELL_CALLBACK', None)
    if request.get('shell_callback') is True:
        env['MV2_SHELL_CALLBACK'] = '1'
    cli_prefix = str(Path(env['MV2_CLI']).parent) + os.pathsep
    if not env.get('PATH', '').startswith(cli_prefix):
        env['PATH'] = cli_prefix + env.get('PATH', '')
    return env


def startup_output(text, prelude):
    """Remove only this runner's actually printed leading notices, once."""
    text = bounded_output(text)
    expected = ''.join(character for line in prelude for character in line if not character.isspace())
    if not expected:
        return text
    position = 0
    for character in expected:
        while position < len(text) and text[position].isspace():
            position += 1
        if position == len(text) or text[position] != character:
            return text  # Cleared, truncated or different prelude: do not guess.
        position += 1
    if position < len(text) and not text[position].isspace():
        return text  # Printed notices ended with a newline, not a native word continuation.
    return text[position:].lstrip()


class StartupInputRefused(ValueError):
    """The adapter proved that the exited child did not take startup input."""


class PolicyWakeRefused(StartupInputRefused):
    """Retirement blocked the wake before its starting prompt could reach the child."""


def retry_startup(launch, request, adapter, process, elapsed, spawn, *, native_id, prelude=()):
    """Diagnose an exit or select one proved retry while the child still owns this launch."""
    from multiverse.display import notice_lines
    from multiverse.runtime import launch_files, required_plugins
    from multiverse.runtime.native import adapter_hook
    from multiverse.terminal.tmux import owned
    candidate = request.get('startup_retry')
    data = request.get('startup_failure')
    if data is None and isinstance(candidate, dict):
        data = candidate.get('data')  # An earlier Pi request described a replacement.
    diagnosing = isinstance(data, dict)
    code = process.poll()
    if ((not diagnosing and not isinstance(candidate, dict)) or type(code) is not int or code == 0
            or elapsed < 0 or request.get('rpc_proxy') or request.get('shared_service')):
        return None
    hook = adapter_hook(adapter, 'startup_failure' if diagnosing else 'startup_retryable')
    endpoint = request.get('control_endpoint')
    if hook is None or endpoint is not None and (
            not diagnosing or not isinstance(endpoint, dict) or endpoint.get('transport') != 'unix-json'
            or not isinstance(endpoint.get('address'), str) or not endpoint['address']):
        return None
    def valid_argv(argv):
        return isinstance(argv, (list, tuple)) and bool(argv) and all(isinstance(arg, str) for arg in argv) and bool(argv[0])
    if not diagnosing and (not valid_argv(candidate.get('argv')) or not all(candidate['argv'])):
        return None
    directory = launch.parent.parent
    def eligible(facts):
        from multiverse.runtime.refusal import STARTUP_WINDOW_SECONDS
        observed = (facts.get('native_startup_observation') or {}).get('state')
        pending = observed == 'pending'
        return (facts.get('launch_id') == launch.name and facts.get('pid') == process.pid
                and facts.get('state') in ('starting', 'running') and not facts.get('ending_at')
                and (not facts.get('startup_checked') or pending)
                and observed in (None, 'pending', 'unsupported')
                and elapsed <= (STARTUP_WINDOW_SECONDS if pending else _startup_seconds())
                and not facts.get('startup_retry') and not facts.get('native_refusal')
                and facts.get('startup_delivery') != 'ready'
                and (diagnosing or facts.get('startup_delivery') != 'waiting')
                and (not diagnosing or not facts.get('native_bridge'))
                and (not endpoint or not os.path.lexists(endpoint['address']))
                and (facts.get('native_relay') or {}).get('state') != 'ready')
    with lock(directory / '.launch.lock', create_parent=False):
        facts = runtime(directory)
        if (not eligible(facts)
                or (launch / 'ready-event').exists() or _read_record(launch / 'request.json') != request):
            return None
        try:
            properties = _read_record(directory / 'properties.json')
            if properties.get('native_session_id') != native_id:
                return None  # A newly bound conversation is already native startup evidence.
            backend, pane = owned(properties, facts, states=('alive', 'stopped'))
            if diagnosing:
                raw = backend.run('capture-pane', '-p', '-J', '-S', f'-{OUTPUT_LINES}', '-t', pane)
                if len(raw.rstrip().splitlines()) >= OUTPUT_LINES or len(raw.encode()) >= OUTPUT_BYTES:
                    return None  # A truncated diagnostic cannot account for every failure.
            else:
                raw = backend.run('capture-pane', '-p', '-S', f'-{OUTPUT_LINES}', '-t', pane)
            text = startup_output(raw, prelude)
            evidence = {'text': text, 'exit_code': code, 'argv': request['argv'], 'elapsed': elapsed,
                        'agent_dir': str(directory)}
            if diagnosing:
                reason = hook(evidence, data)
            else:
                argv = candidate.get('argv')
                if hook(evidence) is not True or not valid_argv(argv):
                    return None
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
            return None  # Unknown output/ownership never authorizes another process.
        if diagnosing:
            if isinstance(reason, str) and reason.strip():
                raise StartupInputRefused(reason)
            return None
        notices = notice_lines(request.get('resume_notices'), candidate.get('notices'))
        selected = {**request, 'argv': list(argv), 'startup_retry': None, 'notices': notices}
        required_plugins.check_retry(directory.parents[2], request)
        selected.pop('proved_plugins', None)
        selected.pop('plugin_proof_problems', None)
        # Serialize with the screen/caller deadline. Once claimed, readiness
        # cannot describe the old child during the gap before its replacement.
        def claim(current):
            if not eligible(current):
                return None
            return dict(startup_checked=False, pid=None, launch_notices=notices,
                        startup_retry={'exit_code': code, 'at': now()})
        if mutate_runtime(directory, launch.name, claim) is None:
            return None
        # Durable selection precedes Popen. No binding or input has been accepted.
        launch_files.write_request(directory, launch.name, selected)
        for notice in notices:
            print(notice, flush=True)
        child = spawn(selected)
        return selected, child


def wait_startup_candidate(directory, launch_id, process, child_at, *, check_stop=lambda: None,
                           bridge_ready=False):
    """Keep an unstarted candidate eligible. A registered local bridge ends the retry window."""
    from multiverse.runtime.refusal import STARTUP_WINDOW_SECONDS
    while True:
        check_stop()
        elapsed = time.monotonic() - child_at
        facts = runtime(directory)
        if facts.get('launch_id') != launch_id or facts.get('ending_at'):
            return False
        if bridge_ready and facts.get('native_bridge'):
            return process.poll() is None
        if elapsed >= _startup_seconds():
            pending = (facts.get('native_startup_observation') or {}).get('state') == 'pending'
            if not pending or facts.get('native_refusal') or elapsed >= STARTUP_WINDOW_SECONDS:
                return process.poll() is None
            if not facts.get('startup_checked'):
                update_runtime(directory, launch_id, startup_checked=True)
        try:
            process.wait(timeout=.1)
            check_stop()
            return False
        except subprocess.TimeoutExpired:
            pass



def _wake_evidence_inputs(launch, environment, message_id):
    """This exact launch's wake prompt, session and storage as its harness checks them; None for another launch."""
    from multiverse import harnesses
    from multiverse.harnesses.types import SessionHandle
    from multiverse.runtime.native import adapter_hook
    from multiverse.runtime.wake import prompt_context
    from multiverse.universe.mailbox import message_record
    directory = launch.parent.parent
    properties, facts = _read_record(directory / 'properties.json'), runtime(directory)
    if facts.get('launch_id') != launch.name:
        return None
    adapter = harnesses.load(Path(environment['MV2_UNIVERSE']), properties['harness'])
    message, tracking = message_record(directory, message_id)
    target = tracking.get('target_session') or message.get('target_session')
    if target and properties.get('native_session_id') != target:
        raise ValueError('The wake conversation changed before startup evidence was recorded')
    session = SessionHandle.from_records(properties, facts, directory)
    prompt, since = (launch / 'task.md').read_text(), facts.get('started_at')
    return (adapter_hook(adapter, 'startup_prompt_evidence'), session, prompt, since,
            prompt_context(adapter, session, prompt, since, environment))


def started_wake_snapshot(launch, environment, message_id):
    """A started wake's exact prompt evidence, kept so --check can settle it later.

    None (no hook, another launch, a changed conversation) keeps the old rule: an
    accepted wake is left out of --check.
    """
    if not message_id:
        return None
    try:
        inputs = _wake_evidence_inputs(launch, environment, message_id)
    except Exception:
        return None
    return inputs[4] if inputs is not None and inputs[0] is not None else None


def finish_failed_wake(launch, request, environment, process, reason, *, unconsumed=False):
    """A failed startup is retryable only with exact harness negative evidence."""
    message_id = request.get('resume_message_id')
    if not message_id:
        return
    from multiverse.universe.mailbox import finish_wake
    evidence = None
    snapshot = None
    if process is None or unconsumed:
        evidence = False  # No child started, or the adapter proved it could not have taken input.
    elif process.poll() is not None:
        try:
            inputs = _wake_evidence_inputs(launch, environment, message_id)
            if inputs is not None:
                hook, session, prompt, since, snapshot = inputs
                if hook is not None:
                    evidence = hook(session, prompt, since, dict(environment))
        except Exception:
            evidence = None  # Missing or unreadable evidence can never authorize replay.
    if evidence is False and process is not None:
        reason += '\nThe harness recorded no consumption of this startup prompt; saved for explicit retry'
    finish_wake(launch.parent.parent, launch.name, message_id, False, reason,
                uncertain=evidence is not False, prompt_context=snapshot)


def main():
    launch = Path(sys.argv[1])
    agent_dir = launch.parent.parent
    process = None
    child_started = None
    service_dir = None
    watcher = None
    proxy = None
    startup = None
    recovery_monitor = None
    refusal_monitor = None
    binding_requests = None
    listen_proof = None
    startup_checked = False
    startup_input_refused = False
    exited = False  # agent.exited recorded: once per launch, whichever way the runner ends
    remove_wrapper = False
    request = {}
    held = None  # the launch's private file, locked until this runner ends
    env = {}
    diagnostic = {}
    roles = {}
    printed_prelude = ()
    from multiverse.runtime import attachments, private_files, refusal, registration, required_plugins
    runner_started = process_started(os.getpid())
    attachments.begin(launch, runner_started)

    stop_signal = None
    def stop(signum, _frame):
        nonlocal stop_signal
        # An asynchronous exception can strand subprocess's waitpid lock
        # between acquire() and its try/finally, deadlocking our own cleanup.
        # Repeated signals also must not interrupt that cleanup.
        if stop_signal is None:
            stop_signal = signum

    def check_stop():
        if stop_signal is not None:
            raise SystemExit(128 + stop_signal)

    def wait_child(timeout):
        try:
            return process.wait(timeout=timeout)
        finally:
            check_stop()  # subprocess has released its locks before we exit.

    previous_handlers = {signum: signal.signal(signum, stop) for signum in (signal.SIGHUP, signal.SIGTERM)}
    # The native CLI decides whether Ctrl+C interrupts a turn or exits. A caught
    # handler resets to the default on exec, unlike inheriting SIG_IGN.
    previous_handlers[signal.SIGINT] = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        registration.wait_for_release(launch, check_stop=check_stop)
        check_stop()
        request = _read_record(launch / "request.json")
        env = launch_environment(request)
        if request.get('rpc_proxy') or (request.get('control_endpoint') and not request.get('shared_service')):
            endpoint = Path(request['rpc_proxy']['socket_path'] if request.get('rpc_proxy') else request['control_endpoint']['address'])
            from multiverse.runtime.paths import launch_socket
            if endpoint != launch_socket(launch.name, request.get('env') or {}):
                raise ValueError('Native control socket does not belong to this launch')
            service_dir = endpoint.parent
        # A bridge resume already has a saved ID, but it must validate the new
        # native reply (including requested grants) before accepting more input.
        attachment = request.get('attachment') or {}
        if 'attachment' not in request and request.get('rpc_proxy'):
            # Old saved requests keep binding readiness but gain no recovery.
            from dataclasses import asdict
            from multiverse.runtime.native import legacy_attachment
            attachment = asdict(legacy_attachment(request.get('shared_service')))
        runner_record = dict(state='starting' if attachment.get('readiness') in ('binding', 'legacy-binding') else 'running',
                             status='unknown', runner_pid=os.getpid(), runner_started=runner_started,
                             startup_checked=False, attachment=attachment or None,
                             runner_listen=request.get('runner_listen') is True,
                             runner_pid_namespace=pid_namespace() if request.get('runner_listen') is True else None)
        # Read the stop fence under the same runtime lock that publishes runner state.
        if mutate_runtime(agent_dir, launch.name, lambda facts: None if facts.get('ending_at') else runner_record,
                          create_parent=True) is None:
            raise SystemExit(0)
        if request.get('rpc_proxy'):
            from multiverse import harnesses
            from multiverse.runtime import rpc
            properties = _read_record(agent_dir / 'properties.json')
            adapter = harnesses.load(Path(env['MV2_UNIVERSE']), properties['harness'])
            protocol = adapter.launch_proxy(request['rpc_proxy']['settings'])
            has_post_bind = callable(getattr(protocol, 'after_bind', None))

            def bound(native_id):
                if runtime(agent_dir).get('native_refusal'):
                    raise ValueError(runtime(agent_dir)['native_refusal']['message'])
                if not request['rpc_proxy'].get('binds_session') and attachment.get('readiness') != 'legacy-binding':
                    raise ValueError('Relay did not declare validated session binding')
                bind_session(Path(env['MV2_UNIVERSE']), agent_dir.name, native_id, launch.name)
                relay = {'state': 'ready'}
                if has_post_bind:
                    relay['post_bind_pending'] = True
                update_runtime(agent_dir, launch.name, state='running', native_relay=relay)
                from multiverse.runtime.recovery import reconnected
                reconnected(agent_dir, launch.name)
            from multiverse.runtime.queue_continuation import record_primary_event
            from multiverse.runtime.navigation import handler as navigation_handler
            from multiverse.runtime.delivery_observations import DeliveryPublisher
            from multiverse.runtime import prompt_events
            delivery_publisher = None
            agent_id = env.get('MV2_AGENT_ID')
            if getattr(adapter, 'family', None) == 'codex' and isinstance(agent_id, str) and agent_id:
                delivery_publisher = DeliveryPublisher(agent_dir, launch.name, properties['harness'],
                                                       agent_id=agent_id)
            apply_navigation = navigation_handler(Path(env['MV2_UNIVERSE']), agent_dir, launch.name)

            def navigate(action, event):
                if action == 'commit' and proxy is not None:
                    if stage_before_boundary(agent_dir, proxy.stage_boundary_events) is False:
                        raise OSError('Could not keep the pending native events before the conversation switch')
                return apply_navigation(action, event)

            relay_publisher = RelayPublisher(agent_dir, launch.name)
            proxy = rpc.LaunchProxy(request['rpc_proxy'], protocol,
                bound,
                lambda error: update_runtime(agent_dir, launch.name, error='Native launch relay: ' + error),
                UsagePublisher(agent_dir, launch.name), relay_publisher,
                record_refusal=lambda evidence: refusal.record(agent_dir, launch.name, evidence),
                record_connection=attachments.connection_logger(launch, started=runner_started),
                record_post_bind=relay_publisher.post_bind if has_post_bind else None,
                record_primary_event=lambda event: record_primary_event(agent_dir, launch.name, event),
                navigation=navigate,
                relay_context={'agent_directory': str(agent_dir), 'launch_id': launch.name,
                               'wake_prompt': bool(request.get('resume_message_id')),
                               'task_launch': request.get('task_launch') is True},
                record_delivery_observation=delivery_publisher,
                record_delivery_error=delivery_publisher.diagnostic if delivery_publisher else None,
                record_prompt_transitions=lambda native_id, generation, edges: prompt_events.stage(
                    agent_dir, launch.name, native_id, edges, generation=generation),
                record_turn_transitions=lambda native_id, generation, edges: prompt_events.stage_turns(
                    Path(env['MV2_UNIVERSE']), agent_dir, launch.name, native_id, edges, generation=generation,
                    task_launch=request.get('task_launch') is True),
                publish_prompt_events=lambda: prompt_events.publish(agent_dir))
            roles['relay'] = attachments.Role(launch, 'relay', started=runner_started)
            try:
                proxy.start()
            except Exception as error:
                fallback = request.get('fallback')
                if getattr(proxy.protocol, 'bound', False):
                    raise
                if fallback is None:
                    if request.get('fallback_refusal'):
                        from multiverse.errors import LaunchRefused
                        raise LaunchRefused(request['fallback_refusal']) from error
                    raise
                proxy.close()
                roles['relay'].close()
                proxy = None
                from multiverse.display import launch_fallback, notice_lines
                selection = {**(fallback.get('native_mode') or {}), 'fallback_reason': f'Native launch relay unavailable: {error}'}
                notices = notice_lines(request.get('resume_notices', request.get('notices')),
                                       fallback.get('notices'))
                old_cleanup = tuple(request.get('cleanup_files') or ())
                fallback_cleanup = tuple(fallback.get('cleanup_files') or ())
                fallback_retained = set(fallback.get('launch_file_names') or ())
                kept_cleanup = [path for path in old_cleanup if path in fallback_retained]
                removed_cleanup = [path for path in old_cleanup
                                   if path not in fallback_cleanup and path not in fallback_retained]
                next_cleanup = list(dict.fromkeys((*fallback_cleanup, *kept_cleanup)))
                next_env = fallback.get('env')
                if next_env is None:
                    # A released request from older mv2 lacks a fully prepared
                    # fallback environment. Keep its legacy interpretation.
                    next_env = {**fallback.get('environment', {}), **request['env']}
                initial_mouse = bool(request.get('mouse') or attachment.get('mouse'))
                selected_mouse = bool(fallback.get('mouse') or (fallback.get('attachment') or {}).get('mouse'))
                next_request = {**request, 'argv': fallback['argv'], 'unset_env': fallback['unset_env'],
                                'env': next_env,
                                'control_endpoint': None, 'shared_service': False, 'rpc_proxy': None,
                                'native_mode': selection, 'fallback': None, 'attachment': fallback.get('attachment'),
                                'mouse': selected_mouse,
                                'cleanup_files': next_cleanup,
                                'shell_callback': bool(fallback.get('shell_callback')),
                                'runner_listen': bool(fallback.get('runner_listen')),
                                'notices': notices, 'startup_retry': fallback.get('startup_retry'),
                                'startup_failure': fallback.get('startup_failure')}
                next_request.pop('fallback_refusal', None)
                for key in ('proved_plugins', 'plugin_proof_problems', 'weakened_limits'):
                    next_request.pop(key, None)
                    if fallback.get(key):
                        next_request[key] = fallback[key]
                # A sender may have queued input while relay startup was still
                # pending. Plain mode cannot deliver it; retain a retryable failure
                # atomically with disabling the startup queue for future senders.
                with lock(agent_dir / '.launch.lock'):
                    facts = runtime(agent_dir)
                    if facts.get('launch_id') != launch.name or facts.get('ending_at'):
                        raise ValueError('Launch changed or ended before terminal fallback')
                    weaker_limits = required_plugins.check_request(agent_dir.parents[2], next_request)
                    from multiverse.terminal.tmux import owned
                    backend, pane = owned(properties, facts)
                    if selected_mouse != initial_mouse:
                        if selected_mouse:
                            backend.run('set-option', '-t', pane, 'mouse', 'on')
                        else:
                            # Restore inherited behavior after our launch override.
                            backend.run('set-option', '-u', '-t', pane, 'mouse')
                    from multiverse.runtime import launch_files
                    with lock(agent_dir / '.runtime.lock', create_parent=False):
                        if removed_cleanup:
                            unlink_errors = launch_files.unlink_files(launch, removed_cleanup, agent_dir=agent_dir)
                            if unlink_errors:
                                raise RuntimeError(
                                    'Failed to clean primary launch files before fallback: ' + '; '.join(unlink_errors)
                                )
                        launch_files.write_request(agent_dir, launch.name, next_request)
                    request = next_request
                    env = launch_environment(request)
                    update_runtime(agent_dir, launch.name, state='running', control_endpoint=None,
                                   startup_delivery=None, native_mode=selection, native_relay=None,
                                   native_bridge=None, error=None,
                                   native_service=None, attachment=fallback.get('attachment'),
                                   runner_listen=next_request['runner_listen'],
                                   runner_pid_namespace=pid_namespace() if next_request['runner_listen'] else None,
                                   launch_notices=notices,
                                   weakened_limits=weaker_limits or None,
                                   # Recorded by lifecycle for the fallback; no plugin code runs here.
                                   plugins=fallback.get('plugins') or {'plugins': {}, 'status_items': []})
                    with lock(agent_dir / '.properties.lock'):
                        current_properties = _read_record(agent_dir / 'properties.json')
                        if request.get('previous_agent_identity') is None:
                            current_properties.pop('agent_identity', None)
                        else:
                            current_properties['agent_identity'] = request['previous_agent_identity']
                        if request.get('previous_agent_environment') is None:
                            current_properties.pop('agent_environment', None)
                        else:
                            current_properties['agent_environment'] = request['previous_agent_environment']
                        write(agent_dir / 'properties.json', current_properties)
                    from multiverse.universe.mailbox import end_startup_messages
                    end_startup_messages(agent_dir, launch.name,
                        'Launch selected plain mode before delivery; message saved. '
                        'Use deliver AGENT --retry after a bridge resume or when the agent is stopped.')
                if service_dir:
                    shutil.rmtree(service_dir, ignore_errors=True)
                    service_dir = None
                attachment = fallback.get('attachment') or {}
                shown = notice_lines(notices, launch_fallback(selection))
                for notice in shown:
                    print(notice, flush=True)
                printed_prelude = tuple(shown)
        # Load before publishing pending observation: a configuration error must
        # fail startup, not leave an observer that was never started pending.
        adapter = None
        if request.get('observe_refusal') or request.get('startup_retry') or request.get('startup_failure'):
            from multiverse import harnesses
            adapter = harnesses.load(Path(env['MV2_UNIVERSE']), _read_record(agent_dir / 'properties.json')['harness'])
        # The native UI owns this terminal; only its launch and interactive attach inherit stdin.
        if request.get('observe_refusal') and attachment.get('readiness') == 'process':
            update_runtime(agent_dir, launch.name, native_startup_observation={'state': 'pending'})
        def spawn(selected):
            nonlocal process, child_started, env, held
            check_stop()
            env = launch_environment(selected)
            launch_size.require_fits(selected['argv'], env)
            if selected.get('task_trust') is True:
                from shlex import quote
                from multiverse import harnesses
                from multiverse.runtime.lifecycle import task_trust_problem
                properties = _read_record(agent_dir / 'properties.json')
                task_adapter = harnesses.load(Path(env['MV2_UNIVERSE']), properties['harness'])
                problem = task_trust_problem(task_adapter, Path.cwd(), env)
                if problem:
                    retry = (f' Run mv2 deliver {quote(properties["name"])} --retry to send the saved message.'
                             if selected.get('resume_message_id') else
                             f' The task is saved in {quote(str(launch / "task.md"))}.')
                    raise RuntimeError(problem + retry)
                check_stop()
            weaker_limits = required_plugins.check_request(agent_dir.parents[2], selected)
            if selected.get('weakened_limits') and weaker_limits != (runtime(agent_dir).get('weakened_limits') or []):
                update_runtime(agent_dir, launch.name, weakened_limits=weaker_limits or None)
            check_stop()
            if selected.get('private_file'):
                held = private_files.check(selected['private_file'], env['MV2_RUN_DIR'], launch.name, selected['argv'])
            # A retry already holds the launch lock and has claimed its first child.
            with lock(agent_dir / '.launch.lock', create_parent=False) if process is None else nullcontext():
                current = runtime(agent_dir)
                if (current.get('launch_id') != launch.name or current.get('ending_at')
                        or process is None and current.get('child_start_claimed') is True):
                    raise SystemExit(0)
                admission = nullcontext()
                if wake := selected.get('resume_message_id'):
                    from multiverse.runtime.agent_policy import message_admission
                    from multiverse.universe.mailbox import message_record
                    message, _ = message_record(agent_dir, wake)
                    admission = message_admission(Path(env['MV2_UNIVERSE']), agent_dir, message.get('from'))
                with admission as reason:
                    if reason:
                        raise PolicyWakeRefused(reason)
                    if process is None and current.get('child_start_claimed') is False:
                        update_runtime(agent_dir, launch.name, child_start_claimed=True)
            check_stop()
            try:
                process = subprocess.Popen(selected['argv'], env=env, stdin=None)
            except OSError as error:
                if error.errno == errno.E2BIG:
                    raise launch_size.refusal(launch_size.limits()[1], 'combined command-line and environment') from None
                raise
            child_started = process_started(process.pid)
            try:
                attachments.record_child(launch, process.pid, child_started)
            except (OSError, ValueError):
                pass  # Extra recovery evidence must not prevent primary PID registration.
            update_runtime(agent_dir, launch.name, pid=process.pid, pid_started=child_started)
            check_stop()
            return process
        # The plan is settled: clear what it doesn't declare before the program can write its own.
        facts = runtime(agent_dir)
        if facts.get('launch_id') == launch.name:
            from multiverse.plugins import agent_files
            agent_files.remove_stale_items(agent_dir, facts.get('plugins'))
        child_at = time.monotonic()
        initial_native_id = _read_record(agent_dir / 'properties.json').get('native_session_id')
        spawn(request)
        if request.get('runner_listen') is True:
            from multiverse.runtime.listen_proof import RunnerProof

            def listen_processes():
                child = process
                started = child_started
                facts = runtime(agent_dir)
                if (stop_signal is None and facts.get('launch_id') == launch.name
                        and facts.get('state') in ('starting', 'running') and not facts.get('ending_at')
                        and facts.get('runner_pid') == os.getpid() and facts.get('runner_started') == runner_started
                        and facts.get('pid') == child.pid and facts.get('pid_started') == started
                        and child.poll() is None and process is child):
                    return facts
                return None

            try:
                listen_proof = RunnerProof(agent_dir, launch.name, listen_processes)
                listen_proof.start()
                update_runtime(agent_dir, launch.name, runner_listen_file=listen_proof.identity)
                roles['listen proof'] = attachments.Role(launch, 'listen proof', started=runner_started)
            except (OSError, ValueError, KeyError):
                if listen_proof is not None:
                    listen_proof.close()
                    listen_proof = None
        if initial_native_id is None and not request.get('control_endpoint') and not request.get('rpc_proxy'):
            from multiverse.runtime.binding_requests import BindingRequests
            binding_requests = BindingRequests(Path(env['MV2_UNIVERSE']), launch,
                lambda facts: process is not None and process.poll() is None and facts.get('pid') == process.pid)
            roles['session binding'] = attachments.Role(launch, 'session binding', started=runner_started)
            binding_requests.start()
        if request.get('observe_refusal'):
            refusal_monitor = RefusalMonitor(agent_dir, launch.name, Path(env['MV2_UNIVERSE']), adapter, request['argv'][0])
            roles['refusal observer'] = attachments.Role(launch, 'refusal observer', started=runner_started)
            refusal_monitor.start()
        survived_startup = False
        candidate = request.get('startup_retry')
        if candidate or request.get('startup_failure'):
            local_failure = request.get('startup_failure') or (isinstance(candidate, dict) and candidate.get('data'))
            bridge_ready = bool(local_failure and request.get('control_endpoint'))
            survived_startup = wait_startup_candidate(agent_dir, launch.name, process, child_at,
                                                      check_stop=check_stop, bridge_ready=bridge_ready)
            if not survived_startup:
                selected = retry_startup(launch, request, adapter, process, time.monotonic() - child_at, spawn,
                                         native_id=initial_native_id, prelude=printed_prelude)
                if selected is not None:
                    request, process = selected
        check_stop()
        from multiverse.universe.mailbox import finish_wake
        if request.get('control_endpoint'):
            startup = StartupDelivery(agent_dir, launch.name, Path(env['MV2_UNIVERSE']),
                                      proxy.protocol if proxy is not None and request.get('resume_message_id') else None)
            roles['startup delivery'] = attachments.Role(launch, 'startup delivery', started=runner_started)
            startup.start()
        if attachment.get('observe_status'):
            watcher = StatusWatcher(agent_dir, launch.name, Path(env['MV2_UNIVERSE']),
                                    before_status_event=proxy.stage_status_events if proxy else None)
            roles['status observer'] = attachments.Role(launch, 'status observer', started=runner_started)
            watcher.start()
        if attachment.get('recovery') == 'idle-existing-service':
            from multiverse.runtime.recovery import RecoveryMonitor
            recovery_monitor = RecoveryMonitor(agent_dir, launch.name, Path(env['MV2_UNIVERSE']))
            roles['recovery monitor'] = attachments.Role(launch, 'recovery monitor', started=runner_started)
            recovery_monitor.start()
        startup_seconds = _startup_seconds()
        try:
            if survived_startup:
                raise subprocess.TimeoutExpired(request['argv'], startup_seconds)
            code = wait_child(startup_seconds)
        except subprocess.TimeoutExpired:
            startup_checked = True
            native_refusal = runtime(agent_dir).get('native_refusal')
            snapshot = None if native_refusal else started_wake_snapshot(launch, env, request.get('resume_message_id'))
            finish_wake(agent_dir, launch.name, request.get('resume_message_id'), not native_refusal,
                        native_refusal['message'] if native_refusal else '', uncertain=bool(native_refusal),
                        prompt_context=snapshot)
            update_runtime(agent_dir, launch.name, startup_checked=True)
            from multiverse.runtime.lifecycle import note_ready
            note_ready(Path(env['MV2_UNIVERSE']), agent_dir, launch.name)
            # A hangup may reach a helper thread. Python runs its handler only
            # on this thread, so an unlimited waitpid can strand the runner and
            # its child after tmux exits. Return to Python at bounded intervals.
            while True:
                try:
                    code = wait_child(1)
                    break
                except subprocess.TimeoutExpired:
                    pass
        ending = runtime(agent_dir).get('ending_at')
        remove_wrapper = not ending and (startup_checked or code in (-signal.SIGINT, 130))
        diagnostic = {}
        if not ending and code not in (-signal.SIGTERM, 143) and (code != 0 or not startup_checked):
            reason = f'Native process exited with code {code}' + (' during startup.' if not startup_checked else '.')
            diagnostic = launch_diagnostic(agent_dir, launch.name, reason)
        if not startup_checked:
            finish_failed_wake(launch, request, env, process,
                               diagnostic.get('reason') or 'Runner ended before launch readiness')
        _finish_relay_events(agent_dir, launch.name, proxy, stopping=lambda: stop_signal is not None)
        update_runtime(agent_dir, launch.name,
                       state="stopped" if code in (0, -signal.SIGTERM, 143) or ending else "failed",
                       exit_code=code, status="unknown", stopped_at=now(), **diagnostic)
        # Once, here, where the process's end is known; later cleanup writes record nothing.
        from multiverse.runtime.lifecycle import _event
        exited = True
        _event(agent_dir, 'agent.exited', launch.name, {
            'state': "stopped" if code in (0, -signal.SIGTERM, 143) or ending else "failed", 'exit_code': code,
            'reason': diagnostic.get('reason')})
        if watcher is not None:
            watcher.close()
            roles['status observer'].close()
            watcher = None
        return code
    except PolicyWakeRefused as error:
        from multiverse.display import notice_lines
        from multiverse.runtime.lifecycle import _event

        reason = str(error)
        diagnostic = {'reason': reason}  # The wake receipt keeps the refusal without a launch failure.
        startup_input_refused = True
        _finish_relay_events(agent_dir, launch.name, proxy, stopping=lambda: stop_signal is not None)
        mutate_runtime(agent_dir, launch.name, lambda facts: {
            'state': 'stopped', 'status': 'unknown', 'exit_code': 0, 'stopped_at': now(), 'error': reason,
            'launch_notices': notice_lines(facts.get('launch_notices'), [reason]),
        })
        _event(agent_dir, 'agent.exited', launch.name, {'state': 'stopped', 'exit_code': 0, 'reason': reason})
        remove_wrapper = True
        return 0
    except Exception as error:
        startup_input_refused = isinstance(error, StartupInputRefused)
        reason = f'Multiverse launch failed: {error}'
        try:
            diagnostic = launch_diagnostic(agent_dir, launch.name, reason)
        finally:
            print(reason, file=sys.stderr)
        _finish_relay_events(agent_dir, launch.name, proxy, stopping=lambda: stop_signal is not None)
        update_runtime(agent_dir, launch.name, state="failed", status="unknown", error=str(error), **diagnostic)
        if not exited:  # failed before the process ended, or before it could start: still its one exit
            from multiverse.runtime.lifecycle import _event
            _event(agent_dir, 'agent.exited', launch.name, {
                'state': 'failed', 'exit_code': None, 'reason': f'Multiverse launch failed: {error}'})
        return 1
    finally:
        cleanup_errors = []
        def close_role(name, instance):
            if instance is None:
                return
            try:
                instance.close()
                roles[name].close()
            except Exception as error:
                cleanup_errors.append(f'{name}: {error}')
        close_role('listen proof', listen_proof)
        if startup is not None:
            close_role('startup delivery', startup)
        elif request.get('control_endpoint'):
            try:
                from multiverse.runtime.native import flush_startup
                flush_startup(Path(request['env']['MV2_UNIVERSE']), agent_dir, launch.name,
                              diagnostic.get('reason') or 'Runner ended before bridge readiness; use deliver AGENT --retry')
            except Exception as error:
                cleanup_errors.append('startup bookkeeping: ' + str(error))
        close_role('session binding', binding_requests)
        close_role('refusal observer', refusal_monitor)
        close_role('relay', proxy)
        close_role('status observer', watcher)
        close_role('recovery monitor', recovery_monitor)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if request.get('resume_message_id') and not startup_checked:
            try:
                finish_failed_wake(launch, request, env, process,
                    diagnostic.get('reason') or 'Runner ended before launch readiness',
                    unconsumed=startup_input_refused)
            except Exception as error:
                cleanup_errors.append('startup bookkeeping: ' + str(error))
        cleanup_paths = request.get('cleanup_files') or ()
        if cleanup_paths or request.get('shell_callback'):
            from multiverse.runtime import launch_files
            try:
                if (agent_dir / 'runtime.json').exists():
                    with lock(agent_dir / '.runtime.lock', create_parent=False):
                        facts = runtime(agent_dir)
                        if facts.get('launch_id') == launch.name:
                            facts['cleanup_retired'] = True
                            write(agent_dir / 'runtime.json', facts)
                        if cleanup_paths:
                            errors = launch_files.unlink_files(launch, cleanup_paths, agent_dir=agent_dir)
                            cleanup_errors.extend(f'launch file cleanup: {item}' for item in errors)
                elif cleanup_paths:
                    errors = launch_files.unlink_files(launch, cleanup_paths, agent_dir=agent_dir)
                    cleanup_errors.extend(f'launch file cleanup: {item}' for item in errors)
            except Exception as error:
                cleanup_errors.append(f'launch file cleanup: {error}')
        # Option A: capture exact sessions owned by THIS launch (final + switched-away via
        # rebind_session/_rebind_session/native/navigation) while still holding the launch lock
        # and before attachment cleanup, then catch up outside all locks when no host runs.
        universe_env = (request.get('env') or {}).get('MV2_UNIVERSE')
        launch_norm_sessions = ()
        if universe_env:
            try:
                from multiverse.runtime import normalized_sync
                launch_norm_sessions = normalized_sync.launch_sessions(agent_dir, launch.name)
            except Exception:
                launch_norm_sessions = ()
        if held:
            held.close()  # its lock, so that removing the file can take its own
        with suppress(KeyError, TypeError):  # a launch without a private file
            private_files.remove(request['env']['MV2_RUN_DIR'], request['private_file']['family'], launch.name)
        # Shared services deliberately outlive terminal clients and monitors.
        if service_dir:
            shutil.rmtree(service_dir, ignore_errors=True)
        attachments.finish(launch, cleanup_errors)
        if request.get('successor_launch') is True:
            from multiverse.runtime.agent_policy import finish_handoff
            with suppress(OSError, ValueError, RuntimeError):
                finish_handoff(Path(request['env']['MV2_UNIVERSE']), agent_dir, launch.name,
                               ready=False, blocking=False)
        if remove_wrapper:
            schedule_wrapper_cleanup(launch)
        if universe_env and launch_norm_sessions:
            try:
                from multiverse.runtime import normalized_sync
                normalized_sync.catch_up_launch_if_no_host(
                    Path(universe_env), agent_dir, launch_norm_sessions,
                )
            except Exception:
                pass
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
        check_stop()


if __name__ == "__main__":
    if sys.argv[1:2] == ['--cleanup-wrapper']:
        cleanup_wrapper(Path(sys.argv[2]))
    else:
        # An existing tmux server may have inherited a different choice.
        if sys.argv[2:] == ['--fast-test-timings']:
            os.environ['MV2_TEST_TIMINGS'] = 'fast'
        else:
            os.environ.pop('MV2_TEST_TIMINGS', None)
        sys.exit(main())
