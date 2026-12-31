"""An agent's process lifecycle: launch (spawn, resume, wake), readiness, listing and kill."""
from dataclasses import asdict, replace
from datetime import datetime, timezone
from contextlib import contextmanager, suppress
from functools import cache
import inspect
import json
import math
import os
from pathlib import Path
import shutil
import signal
import socket
import sys
import time
import tempfile
from shlex import quote

from .. import display, harnesses, source, universe
from ..errors import WakeNeedsInbox
from ..harnesses import launch_config
from ..harnesses.types import LaunchBootstrap, LaunchCheck, LaunchContext, SessionHandle, NativeResult, BridgeUnavailable, LaunchRefused, ModelCheck, RestartRequired
from ..store import exists_replaced, retry_missing, existing_lock, fast_test_timings, lock, missing_records, now, read, uid, write
from ..terminal.tmux import ChildInspectionTimeout, Tmux, observe, observation_key, owned, status_setup
from ..universe import agents, blocked, catalog, focus, mailbox, records, storage as storage_records
from ..universe.agents import check_available_name, directory, runtime, update_runtime
from ..universe.mailbox import message_record, update_message
from . import effects, launch_files, native, paths, attachments, agent_identity, registration, missing_runtime, storage_adoption
from . import launch_size, private_files, required_plugins
from . import model_choices as model_policy

TEARDOWN_TIMEOUT = 10
STOP_REGISTRATION_TIMEOUT = 2
# Seconds a stopped native process has to exit after SIGTERM before it gets SIGKILL. Claude takes about a second, more
# on a loaded machine, and SIGKILL mid-shutdown can cut off its last transcript write. The wait polls, so a process
# that exits sooner is not kept waiting.
STOP_GRACE = 10
PRE_CHILD_STOP_GRACE = 1
KILL_GRACE = 5  # and after SIGKILL


def model_choices(root, harness):
    return model_policy.for_launch(root, harness)



def _model_properties(agent_dir):
    properties = records.properties(agent_dir / 'properties.json')
    for key in ('id', 'name', 'harness'):
        if not isinstance(properties.get(key), str) or not properties[key].strip():
            raise records.RecordError(agent_dir / 'properties.json',
                                      f'{key} is missing or empty; repair {agent_dir / "properties.json"} before changing its model')
    return properties


def set_model(root, reference, *, model=None, effort=None):
    """Save the next resume's choice, under the same access and launch serialization as resume.

    None keeps a field and an empty string clears it. No native context, reconciliation, command preparation or
    terminal operation runs here. A pending native settings command must settle before another choice is saved.
    """
    effects.require('resume', reference)
    if model is None and effort is None:
        raise ValueError('Give --model or --effort to change the saved choice')
    if model is not None and (not isinstance(model, str) or '\0' in model):
        raise ValueError('Model must be a model ID or alias without NUL')
    if effort is not None and (not isinstance(effort, str) or any(c.isspace() or ord(c) < 32 for c in effort)):
        raise ValueError('Effort must be one level name, or default to clear it')
    agent_identity.calling_paths(acting='change the saved model or effort')  # Same caller validation as resume.
    root = universe.resolve(root)
    agent_dir = directory(root, reference)
    original = _model_properties(agent_dir)
    with lock(agent_dir / '.launch.lock', create_parent=False):
        facts = records.runtime(agent_dir / 'runtime.json')
        from . import slash
        slash.require_settled(agent_dir, original, facts, saved_only=True)
        with lock(agent_dir / '.properties.lock', create_parent=False):
            properties = _model_properties(agent_dir)
            if any(properties.get(key) != original.get(key) for key in ('id', 'universe_id')):
                raise ValueError('Agent identity changed before saving its model; try again')
            adapter = harnesses.load(root, properties['harness'])
            operator = model_policy.restricted(adapter) and model_policy.operator_choice(root)
            chosen, level, notices = model_policy.saved_choice(root, adapter, properties, model=model, effort=effort,
                                                               operator=operator)
            before_edit = properties.get('model_before_edit')
            if (facts.get('launch_id') and facts.get('state') not in ('stopped', 'dormant')
                    and (not isinstance(before_edit, dict) or before_edit.get('launch_id') != facts['launch_id'])):
                # Preserve the running cell's prior fallback, independently of its next-resume choice. A later
                # resume has a new launch ID and cannot borrow this snapshot.
                properties['model_before_edit'] = {'launch_id': facts['launch_id'],
                    'model': properties.get('model') or adapter.default_model, 'effort': properties.get('effort')}
            properties.update(model=chosen, effort=level, updated_at=now())
            write(agent_dir / 'properties.json', properties)
        if facts.get('launch_id') and facts.get('state') not in ('stopped', 'dormant'):
            notices.append('A running session keeps its current model and effort until you stop and resume it.')
    return {'ok': True, 'id': properties['id'], 'name': properties['name'], 'harness': properties['harness'],
            'model': chosen, 'effort': level, 'notices': notices}


def damaged_row(scope, error, properties=None):
    """The row of an agent whose record cannot be used: always well formed, never raising.

    `error` is the RecordError; `properties` is the agent's properties when only its runtime.json is damaged,
    so its name, harness and reported phase still show. `damaged` says which file and why.
    """
    known = properties if properties is not None else (error.data if isinstance(error.data, dict) else {})
    text = lambda key: known[key] if isinstance(known.get(key), str) else ""
    agent_dir = error.file.parent if error.file.suffix in ('.json', '.jsonl') else error.file
    try:
        shown = str(error.file.relative_to(scope))
    except ValueError:
        shown = str(error.file)
    label = error.file.name if error.file.suffix in ('.json', '.jsonl') else shown
    reason, summary = error.reason, f"damaged: {label}: {error.reason}"
    recover = {'recover': 'kill'} if getattr(error, 'recover', None) == 'kill' else {}
    try:
        if error.file.name == 'properties.json' and agents.properties_missing(agent_dir):
            recover = {'recover': 'remove'}
            reason = (f'{error.reason}; mv2 remove {agent_dir.name} checks the surviving process evidence '
                      'before moving this leftover folder to the trash')
            summary = f'damaged: {label}: {reason}'
            if agents.orphaned(agent_dir):
                shown = str(Path(shown).parent)
                reason = summary = (f'leftover folder with no agent records; '
                                    f'mv2 remove {agent_dir.name} moves it to the trash')
    except OSError:
        pass  # Unreadable authority is not an orphan-removal hint.
    policy = {key: properties[key] for key in ('retired', 'successor', 'renamed_from')
              if properties is not None and key in properties}
    return {"id": agent_dir.name, "name": text("name") or agent_dir.name, "harness": text("harness"), "universe": str(scope),
            "live": "unknown", "status": "unknown", "phase": text("phase") or "unknown",
            "status_changed_at": None, "active_now": False,
            "summary": summary, "damaged": {"file": shown, "reason": reason, **recover}, **policy}


def text_defaults(row):
    """A reported field that is present but null shows as empty text, so every reader can format it."""
    for key in records.TEXT_FIELDS:
        if key in row and row[key] is None:
            row[key] = ""
    return row


def _listing_observation(properties, facts, snapshots, refreshed):
    terminal = facts.get('tmux') or {}
    cached = terminal.get('socket') in snapshots
    observation = observe(properties, facts, snapshots)
    socket = terminal.get('socket')
    if (cached and observation['live'] == 'dormant' and facts.get('state') in ('starting', 'running')
            and socket not in refreshed):
        # Another row may have captured the server before this pane was tagged. Refresh once per server, not
        # once per absent pane; the whole listing is an observation, and the next listing starts fresh.
        refreshed.add(socket)
        snapshots.pop(socket, None)
        observation = observe(properties, facts, snapshots)
    if facts.get('preparing') is True and facts.get('state') == 'starting':
        if observation['live'] == 'dormant':
            observation = {'live': 'unknown', 'reason': 'Launch is being prepared'}
        elif observation['live'] == 'unknown' and terminal:
            facts = {**facts, 'preparing': False}  # An unreadable server remains a diagnostic.
    return facts, observation


def _listing_runtime(directory, facts, *, prepare=False):
    """A newer launch sidecar cannot condemn an older runtime snapshot.

    Registration can overtake the minimal record, then the launch request
    can overtake the full record that still lacks a terminal. Allow one
    recheck per boundary, keeping the same launch and validating each read.
    """
    max_rechecks = 2 if prepare and agents.preparing(facts) else 1
    for attempt in range(max_rechecks + 1):
        try:
            checked = agents.preparation_snapshot(directory, facts) if prepare else facts
            if error := missing_runtime.damage(directory, checked):
                raise error
            return checked
        except records.RecordError:
            if attempt == max_rechecks:
                raise
            current = records.runtime(directory / 'runtime.json')
            if (not facts.get('launch_id') or current.get('launch_id') != facts['launch_id']
                    or current == facts):
                raise
            facts = current


# Fields supplied by row_usage, omitted together when a listing skips usage.
USAGE_FIELDS = ('usage', 'tokens', 'usage_detail', 'observed_model_name')

# Built-in fields accepted by JSON projections. Full rows also preserve any
# additional legacy properties; projecting never changes the stored record.
ROW_FIELDS = frozenset((
    'id', 'universe_id', 'name', 'harness', 'model', 'model_name', 'effort', 'model_before_edit', 'slash_settings', 'task', 'phase', 'summary', 'blocked_on',
    'workspace', 'created_at', 'updated_at', 'reported_at', 'native_session_id', 'native_session_home',
    'native_session_homes', 'native_session_provider', 'native_session_transition',
    'native_storage_environment', 'native_environment', 'native_service_identity',
    'agent_identity', 'agent_environment', 'native_fresh_pending',
    'retired', 'successor', 'succeeds', 'renamed_from',
    'universe', 'live', 'status', 'status_changed_at', 'active_now', 'reason', 'launch_error', 'connection_error', 'identity_error',
    'recovery_note', 'delivery_problem', 'restart_required', 'focus', 'runtime', 'damaged',
    *USAGE_FIELDS, 'default_model', 'default_model_name',
))


def _status_changed_at(facts):
    try:
        at = datetime.fromisoformat(facts.get('status_changed_at'))
        return at.astimezone(timezone.utc).isoformat() if at.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def row_usage(row, *, model_names=None):
    """Measure an already reconciled row, without rebinding or writing core records.

    The caller must discard a result if the displayed row's universe, agent,
    launch, native ID or storage changed while the reader ran. A damaged or
    identity-error row never becomes a valid measurement through this helper.
    """
    if row.get('damaged'):
        return {}
    measured = (NativeResult('error', row['identity_error']).to_dict() if 'identity_error' in row else
                native.usage_snapshot(Path(row['universe']), row, row['runtime'], reconciled=True))
    value = measured.get('value') if measured.get('state') == 'ok' else None
    observed = value.get('model') if isinstance(value, dict) else None
    name = model_policy.model_name(Path(row['universe']), row, observed, {} if model_names is None else model_names)
    return {'usage': measured, 'tokens': display.usage_total(measured),
            'usage_detail': display.usage_details(measured), 'observed_model_name': name}


def observation_paths(directories):
    """Optional metadata a listing and its doctor checks can observe in one batch."""
    names = ('focus.json', 'inbox-state.json', 'native-delivery.json', 'inbox.cursor', 'inbox-read.json',
             'sessions.jsonl', 'slash/pending.json')
    return (directory / name for directory in directories for name in names)


def listing(root, recursive=False, only=None, *, usage=True, observed_missing=None):
    """Every agent's row, or just the already resolved folder named by `only`; damage stays local to each row."""
    return [row for _, row in listing_records(root, recursive, only, usage=usage, observed_missing=observed_missing)]


def listing_records(root, recursive=False, only=None, *, usage=True, observed_missing=None):
    """Physical folder and diagnostic row pairs; `only` is an already resolved folder name.

    One agent's damaged records never stop the others: that agent's row says which file is unusable and why
    (see damaged_row). With usage=False, omit usage fields without reading native transcripts."""
    from . import agent_policy

    if only is not None and (not isinstance(only, str) or only in ("", ".", "..") or "/" in only
                             or "\\" in only or os.sep in only or (os.altsep and os.altsep in only)):
        raise ValueError(f"Not an agent ID: {only!r}")
    rows, snapshots, dependencies, model_names, refreshed = [], {}, {}, {}, set()
    scopes = []
    for scope in universe.tree(root) if recursive else [root]:
        agents_dir = scope / "state" / "agents"
        paths = [agents_dir / only / "properties.json"] if only is not None else agents.record_paths(scope)
        scopes.append((scope, paths))
    if observed_missing is None:
        observed_missing = missing_records(observation_paths(path.parent for _, paths in scopes for path in paths), observed=True)
    for scope, paths in scopes:
        for path in paths:
            if only is not None and not path.parent.is_dir():
                continue
            try:
                properties = records.properties(path)
                records.require_agent_id(path, properties)
            except records.RecordError as error:
                rows.append((path.parent, damaged_row(scope, error)))
                continue
            try:
                facts = records.runtime(path.parent / "runtime.json")
                facts = _listing_runtime(path.parent, facts, prepare=True)
            except records.RecordError as error:
                rows.append((path.parent, damaged_row(scope, error, properties)))
                continue
            try:
                facts, observation = _listing_observation(properties, facts, snapshots, refreshed)
                if error := missing_runtime.mismatch(path.parent, facts, observation):
                    raise error
                observed_key = observation_key(properties, facts)
                preparing_launch = facts.get('launch_id') if facts.get('preparing') is True else None
                identity_problem = None
                try:
                    properties, facts = native.session_snapshot(scope, path.parent, properties, facts,
                                                                 observed_missing=observed_missing)
                except Exception as error:
                    identity_problem = str(error)
                    facts = records.runtime(path.parent / "runtime.json")
                records.require_agent_id(path, properties)
                facts = _listing_runtime(path.parent, facts)
                if preparing_launch and facts.get('launch_id') == preparing_launch and facts.get('state') == 'starting':
                    facts = {**facts, 'preparing': True}  # Reconciliation may reread the same launch without this display hint.
                if observation_key(properties, facts) != observed_key:
                    facts, observation = _listing_observation(properties, facts, snapshots, refreshed)
                if error := missing_runtime.mismatch(path.parent, facts, observation):
                    raise error
                identity_fields = {'identity_error': identity_problem} if identity_problem is not None else {}
                usage_fields = row_usage({**properties, **identity_fields, 'universe': str(scope), 'runtime': facts},
                                         model_names=model_names) if usage else {}
                before_edit = properties.get('model_before_edit')
                model_fields = ({'model_before_edit': {**before_edit, 'model_name': model_policy.model_name(
                    scope, properties, before_edit.get('model'), model_names)}} if isinstance(before_edit, dict) else {})
                relay = facts.get('native_relay') or {}
                relay_problem = relay.get('reason') if relay.get('state') == 'lost' else None
                status = (('disconnected' if relay.get('state') == 'lost' else facts.get('status', 'unknown'))
                          if observation['live'] == 'alive' else '-')
                if relay_problem and observation['live'] == 'alive':
                    relay_problem = native.missing_socket_problem(scope, properties, facts) or relay_problem
                recovery = facts.get('auto_recovery') or {}
                launch_error = (None if facts.get('exit_code') in (-15, 143) else
                                facts.get('reason') or (facts.get('error') if facts.get('state') == 'failed' else None))
                paused = display.paused_queue_state({**observation, 'runtime': facts,
                                                     'native_session_id': properties.get('native_session_id')})
                paused_ids = None
                if paused and 'paused_message_ids' in paused:
                    saved_ids = paused['paused_message_ids']
                    paused_ids = (frozenset(saved_ids) if isinstance(saved_ids, list)
                                  and all(isinstance(value, str) and value for value in saved_ids) else frozenset())
                try:
                    delivery_problem, paused_count = mailbox.delivery_indicators(path.parent, properties['name'],
                        is_final=native.launch_only_filter(scope, path.parent, properties, facts, observation['live']),
                        wake_unavailable=lambda: observation['live'] in ('stopped', 'dormant')
                            and native.wake_unavailable(scope, path.parent, properties, facts),
                        observed_missing=observed_missing,
                        retirement_advice=lambda sender, previous: agent_policy.retirement_delivery_advice(
                            scope, properties, sender, previous),
                        paused_native_id=properties.get('native_session_id') if paused else None,
                        paused_launch_id=paused.get('launch_id') if paused else None,
                        paused_message_ids=paused_ids)
                except (OSError, ValueError, TypeError, KeyError):
                    delivery_problem, paused_count = None, 0  # Doctor reports ledger damage separately.
                connection = ((facts.get('native_refusal') or {}).get('message') or relay_problem
                    or facts.get('binding_conflict') or identity_problem
                    or (native.connection_problem(scope, properties, facts, directory=path.parent)
                        if observation['live'] == 'alive' else None))
                restart = (display.restart_required_line(properties['name'], connection.reason)
                           if isinstance(connection, RestartRequired) else None)
                rows.append((path.parent, text_defaults({**properties, **identity_fields, **usage_fields, **model_fields, "universe": str(scope), **observation,
                             "reason": launch_error or observation.get('reason', ''), "launch_error": launch_error,
                             "status": status, "active_now": status == 'working',
                             "status_changed_at": _status_changed_at(facts),
                             "connection_error": None if restart else connection,
                             "restart_required": restart,
                             "recovery_note": recovery.get('reason') if recovery.get('state') == 'reconnected' else None,
                             "delivery_problem": delivery_problem,
                             **({'paused_queue_count': paused_count} if paused_count else {}),
                             "focus": focus.current(path.parent, observed_missing=observed_missing), "runtime": facts,
                             "model_name": model_policy.recorded_name(scope, properties, model_names),
                             **model_policy.default_fields(scope, properties, model_names),
                             "blocked_on": blocked.display(scope, properties, dependencies)})))
            except records.RecordError as error:
                rows.append((path.parent, damaged_row(scope, error, properties)))
            except Exception as error:  # content no reader expected: this agent's row says so, the others still list
                rows.append((path.parent, damaged_row(scope, records.RecordError(path.parent, f"unexpected content: {type(error).__name__}: {error}"),
                                        properties)))
    return agent_policy.project_rows(rows, only=only)


def plugins_record(root, command):
    """runtime.json `plugins` for a command: what the adapter's plugin plan recorded, or, for an adapter
    that applies no plugins, the status-line items of the plugins on here. Always a JSON object of that
    shape; anything else (or any failure) is the empty record. Never fails a launch."""
    try:
        if command.plugins is not None:
            record = command.plugins
        else:
            from ..plugins import harness as plugin_harness
            record = plugin_harness.status_items(root)
        record = json.loads(json.dumps(record))
        if (not isinstance(record, dict) or not isinstance(record.get("plugins"), dict)
                or not isinstance(record.get("status_items"), list)):
            raise ValueError("not a plugins record")
        return record
    except Exception:
        return {"plugins": {}, "status_items": []}


def plain_fallback(command, error):
    if command.fallback is None:
        if command.fallback_refusal:
            raise LaunchRefused(command.fallback_refusal) from error
        raise error
    return replace(command.fallback,
                   native_mode={**(command.fallback.native_mode or {}), 'fallback_reason': str(error)})


def _wake_socket(root, previous, run_root, socket_path):
    """Keep a recorded address, or return None when a proven-gone default may move."""
    from ..terminal import recovery
    backend = Tmux(socket_path)
    if recovery.observe(backend, facts=previous) is not None:
        return socket_path  # Answering or recovered: keep this server.
    # A stopped main-era target has no server proof once its runner exits.
    # A live peer's record may still recover that same server.
    backend.ensure(root)
    if recovery.observe(backend, facts=previous) is not None:
        return socket_path
    recovery.require_exited(recovery.address(backend), previous)
    selected = Path(socket_path).resolve()
    legacy = selected.name == 'multiverse-v2' and selected.parent.name == f'tmux-{os.getuid()}'
    saved_root = previous.get('run_directory')
    previous_default = paths.recorded_directory(saved_root) / 'tmux.sock' if saved_root is not None else None
    if legacy or selected == (run_root / 'tmux.sock').resolve() or (
            previous_default is not None and selected == previous_default.resolve()):
        return None
    if not selected.parent.is_dir():
        raise recovery.Unreachable(f'The recorded tmux socket folder {selected.parent} is gone; '
                                   'resume this agent with MV2_TMUX_SOCKET set to choose a server')
    return socket_path  # Preserve a deliberately isolated custom address.


def _wake_fallback(root):
    """Use ordinary resume placement, without crossing an agent sender's universe tree."""
    from ..terminal import recovery
    def top(path):
        path = Path(path).resolve()
        while parent := universe.parent(path):
            path = parent
        return path
    try:
        caller = agent_identity.sender_actor(acting='select a wake terminal')
        if caller is not None and top(caller.root) != top(root):
            raise ValueError('the sender and recipient are in different universe trees')
        return agent_identity.calling_paths(require_recorded_run=True)
    except (OSError, ValueError, RuntimeError) as error:
        raise recovery.Unreachable(f'Cannot select a wake terminal: {error}. '
                                   'Resume this agent as an operator with MV2_TMUX_SOCKET set to choose a server') from None


def _effort_problem(reason, properties, requested):
    if requested is None and properties.get('effort') is not None:
        reason += (f"; effort {properties['effort']!r} came from the agent's record. "
                   f"Use mv2 resume {properties['name']} --effort default to clear it")
    return ValueError(reason)


def start(root, name=None, task=None, harness="codex", model=None, resume=None, socket_path=None,
          wait=False, wait_timeout=60, resume_prompt=None, resume_message_id=None, _recovery=None,
          _queue_wake=False, _restart_queue=False, start_fresh=False, effort=None, screen=False,
          ask_weaker_limits=False, weaker_limits_confirmation=None, successor=False):
    """`screen`: without `wait`, wait briefly (SCREEN_WAIT_SECONDS) to say what the launch's screen shows, for an
    adapter that reads it; `mv2 spawn` and `mv2 resume` ask for it."""
    effects.require('resume' if resume else 'spawn', resume or name or harness)
    from . import agent_policy
    if successor and resume:
        raise ValueError('Only a new spawn can be a successor.')
    handoff = agent_policy.handoff_actor(root) if successor else None
    wait = wait or handoff is not None
    requested_model = model
    if start_fresh and (not resume or _recovery or resume_message_id is not None or resume_prompt is not None):
        raise ValueError('--start-fresh requires an explicit resume without a wake prompt')
    if not math.isfinite(wait_timeout) or wait_timeout <= 0:
        raise ValueError('wait timeout must be a finite positive number of seconds')
    if effort is not None and (not isinstance(effort, str) or not effort or any(c.isspace() or ord(c) < 32 for c in effort)):
        raise ValueError('Effort must be one nonempty level name')
    if (resume_prompt is not None or resume_message_id is not None) and not resume:
        raise ValueError('A resume prompt requires an exact saved agent')
    if _recovery and (not resume or resume_prompt is not None or resume_message_id is not None):
        raise ValueError('Automatic recovery requires an exact resume without a prompt')
    recorded_wake_socket = resume_message_id is not None and socket_path is not None
    calling_socket, run_root = ((_wake_fallback(root) if resume_message_id is not None else agent_identity.calling_paths())
                                if socket_path is None and not _recovery else (None, None))
    socket_path = (_recovery['terminal']['socket'] if _recovery else
                   socket_path if socket_path is not None else calling_socket)
    storage_socket = socket_path  # Only an explicit caller selection contributes storage evidence.
    agent_dir, properties, harness, model = _record(root, name, task, harness, model, resume)
    if run_root is None:
        # An explicit terminal resumes this target, rather than placing a new
        # child of the caller (notably when another agent wakes it).
        saved_root = runtime(agent_dir).get('run_directory') if resume else None
        run_root = paths.recorded_directory(saved_root) if saved_root is not None else paths.run_directory()
    socket_path = socket_path or str(run_root / 'tmux.sock')
    planned_launch = uid()
    if handoff:
        properties['handoff_from'] = {'id': handoff.identity, 'launch': planned_launch}
    service_dir = paths.native_socket(planned_launch, directory=run_root).parent
    paths.socket_path(socket_path, variable=('MV2_RUN_DIR' if Path(socket_path).is_relative_to(run_root)
                                            else 'MV2_TMUX_SOCKET'))
    universe.slug(harness)
    harness_dir = root / "harnesses" / harness
    try:
        from ..plugins import harness as plugin_harness
        plugin_harness.check_switches(root)  # before anything of a launch is loaded or prepared, for every harness
        plugin_harness.check_startup(root)  # a plugin whose startup text every agent takes, for every harness too
        adapter = harnesses.load(root, harness)
    except LaunchRefused as error:
        if not resume and task:
            raise _task_refusal(root, task, str(error)) from None
        raise
    if (effort not in (None, 'default') or effort is None and properties.get('effort') is not None) \
            and getattr(adapter, 'supports_launch_effort', False) is not True:
        raise _effort_problem(f'Harness {harness} does not support --effort for an individual launch', properties, effort)
    model = model or adapter.default_model
    mode = "resume" if resume else "spawn"
    session_mode = adapter.session_mode
    if not resume and session_mode == "assigned":
        properties["native_session_id"] = properties["id"]
    if not shutil.which("tmux"):
        raise ValueError("tmux is required to spawn agents")
    # A universe can contain agents assigned to different worktrees. Resume in
    # the agent's recorded workspace even if the universe default has changed.
    workdir = Path(properties["workspace"]).resolve() if resume and properties.get("workspace") else universe.workspace(root)
    if not workdir.is_dir():
        raise ValueError(f"Workspace does not exist: {workdir}")
    properties["workspace"] = str(workdir)
    if resume:
        previous = runtime(agent_dir)
        if previous and missing_runtime.damage(agent_dir, previous) is None:
            observation = observe(properties, previous)
            if error := missing_runtime.mismatch(agent_dir, previous, observation):
                raise error
            if observation['live'] in ('stopped', 'dormant'):
                attachments.wait(agent_dir, previous.get('launch_id'), TEARDOWN_TIMEOUT)
    proposed_launch = planned_launch if not resume else None
    if not resume:
        launch_lock = lambda path: _publish_record(root, agent_dir, properties, proposed_launch)
    elif _recovery:
        launch_lock = existing_lock
    else:
        launch_lock = lambda path: lock(path, create_parent=False)
    with agent_policy.handoff_attempt(root, agent_dir, planned_launch, enabled=successor), \
            plugin_harness.loaded_for_launch(root, getattr(adapter, 'family', None)), \
            launch_lock(agent_dir / ".launch.lock"):
        missing_notices = []
        previous_observation = None
        if resume:
            # _record's snapshot predates this lock; a /clear report may have
            # rebound the conversation while we waited for it.
            properties = agents.session_properties(root, agent_dir, launch_locked=True)
            properties.setdefault('workspace', str(workdir))
            previous = runtime(agent_dir)
            if error := missing_runtime.damage(agent_dir, previous):
                if _recovery:
                    raise error  # Automatic recovery cannot replace lost authority.
                missing_notices = missing_runtime.require_stopped(agent_dir, properties, socket_path, facts=previous)
                if runtime(agent_dir) != previous:
                    raise records.RecordError(agent_dir / 'runtime.json',
                                              'changed during terminal discovery; retry with the current record')
                previous = {}  # Discard damaged authority only after independent absence proof.
            else:
                previous_observation = observe(properties, previous)
                if error := missing_runtime.mismatch(agent_dir, previous, previous_observation):
                    raise error
                observed_key = observation_key(properties, previous)
                from .navigation import pending, Switching
                if pending(previous):
                    if _recovery or resume_message_id is not None or previous_observation['live'] not in ('stopped', 'dormant'):
                        raise Switching('Conversation switch is unresolved; close this terminal, then run mv2 resume '
                                        + properties['name'] + ' to restore its recorded conversation')
                    # Explicit resume after attachment exit restores only the
                    # journal's durable selection, never a speculative native reply.
                else:
                    properties, previous = native.session_snapshot(root, agent_dir, properties, previous,
                                                                    adapter=adapter, launch_locked=True)
                if error := missing_runtime.damage(agent_dir, previous):
                    raise error
                if observation_key(properties, previous) != observed_key:
                    previous_observation = observe(properties, previous)
                if error := missing_runtime.mismatch(agent_dir, previous, previous_observation):
                    raise error
            workdir = Path(properties['workspace']).resolve()
            if not workdir.is_dir():
                raise ValueError(f'Workspace does not exist: {workdir}')
            # A timed-out or no-wait settings command may have completed since
            # the first record read. Explicit resume options still win.
            from . import slash
            properties = slash.reconcile(root, agent_dir, properties, previous, adapter=adapter)
            slash.require_settled(agent_dir, properties, previous, model=requested_model, effort=effort)
            model = requested_model or properties.get('model') or adapter.default_model
        else:
            previous = runtime(agent_dir)
        if not resume and agents.preparing(previous) and previous['launch_id'] == proposed_launch:
            previous = {}  # This call published the minimal record while holding this lock.
        else:
            prepared = agents.interrupted_preparation(previous, agent_dir)
            if prepared is not previous:
                previous_observation = None
            previous = prepared
        if _recovery:
            _check_recovery(previous, properties, _recovery)
        if previous:
            live = (previous_observation or observe(properties, previous))['live']
            if live == 'alive' and previous.get('state') == 'failed':
                raise ValueError('The previous launch failed and is still finishing. Retry shortly. '
                                 f'If it does not finish, run mv2 kill {quote(properties["name"])}.')
            if live not in ('stopped', 'dormant'):
                raise ValueError("Agent is running or its liveness is unknown; refusing a duplicate launch")
        if previous and (closing := attachments.problem(agent_dir, previous)):
            raise RuntimeError(closing + '; retry after terminal cleanup finishes')
        if recorded_wake_socket and _wake_socket(root, previous, run_root, socket_path) is None:
            # A gone default falls back exactly like an explicit resume. Select
            # both paths before preparing the adapter's control endpoint/env.
            storage_socket, run_root = _wake_fallback(root)
            socket_path = storage_socket or str(run_root / 'tmux.sock')
            service_dir = paths.native_socket(planned_launch, directory=run_root).parent
            paths.socket_path(socket_path, variable=('MV2_RUN_DIR' if Path(socket_path).is_relative_to(run_root)
                                                    else 'MV2_TMUX_SOCKET'))
        if resume_message_id is not None:
            resume_prompt, tracking = _wake_prompt(root, agent_dir, properties, resume_message_id)
            if _queue_wake:
                resume_prompt = None
        effort_notices = []
        effort_record = {'name': properties['name'], 'effort': properties.get('effort')}
        if effort == 'default':
            if properties.get('effort') is not None:
                effort_notices.append(f"Cleared recorded effort {properties['effort']!r}; using the harness default.")
            properties['effort'] = None
        elif effort is not None:
            properties['effort'] = effort
        session = SessionHandle.from_records(properties, previous or {}, agent_dir) if resume else None
        launch_id = planned_launch
        launch = agent_dir / "launches" / launch_id
        @cache
        def render_bootstrap(omitted=frozenset(), include_plugins=True):
            text = catalog.bootstrap(root, properties, omit_plugins=omitted, include_plugins=include_plugins)
            if adapter.bootstrap:
                text += "\n" + adapter.bootstrap.strip() + "\n"
            return text

        # Adapters that choose plugins per mode render their own bootstrap after
        # planning. Keep the existing early bootstrap for adapters using the recipe as-is.
        bootstrap = render_bootstrap(include_plugins=getattr(adapter, 'plans_bootstrap', False) is not True)
        @cache
        def bootstrap_parts():
            from ..plugins import bootstrap_fragments

            try:
                lines = bootstrap_fragments(root)
            except Exception:
                lines = ()
            base = catalog.bootstrap(root, properties, include_plugins=False)
            tail = "\n" + adapter.bootstrap.strip() + "\n" if adapter.bootstrap else ''
            return LaunchBootstrap(base, lines, tail)

        values = _values(properties, bootstrap, agent_dir, harness, harness_dir, launch, workdir, model, service_dir)
        if resume:
            values['task'] = resume_prompt or ''
        cli_path = _cli_path()
        # This launch's own identity, known before the adapter is asked, so a command prepared only once (plain)
        # can name it, e.g. in a plugin's MCP server. It always wins over ambient or saved values, and the
        # parent's MV2 identity never reaches the child. The tmux socket is added once the pane is owned.
        target = {"MV2_UNIVERSE": str(root), "MV2_AGENT_ID": properties["id"], "MV2_AGENT_DIR": str(agent_dir),
                  "MV2_LAUNCH_ID": launch_id, "MV2_CONTROL_SOCKET": values["control_socket"], "MV2_RUN_DIR": str(run_root), "MV2_CLI": cli_path,
                  "MV2_PYTHON": sys.executable, "MV2_SOURCE": source(),
                  "PATH": str(Path(cli_path).parent) + os.pathsep + os.environ.get('PATH', '')}
        policy_hook = native.adapter_hook(adapter, 'agent_identity_policy')
        policy_spec = policy_hook() if policy_hook else None
        agent_environment = agent_identity.environment(target, policy_spec, properties.get('agent_environment'))
        saved = properties.get("native_environment", {}) if resume else {}
        ambient = {key: value for key, value in os.environ.items() if not key.startswith("MV2_")}
        environment = {**ambient, **saved, **target}
        storage_notices = []
        retired_id = properties.get('native_session_id')
        fresh = start_fresh or agents.sessions.pending_fresh(agent_dir, properties)
        if start_fresh:
            storage_notices.append(storage_adoption.prove_missing(adapter, properties, previous, agent_dir,
                                                                  ambient, _storage_terminals(previous, agent_dir, storage_socket, adapter.storage_env)))
            # Preparation is still read-only. The old binding is retired only
            # once the replacement command is valid and ready to be published.
            for key in agents.sessions.FRESH_FIELDS:
                properties.pop(key, None)
            properties['native_session_id'] = uid() if session_mode == 'assigned' else None
            saved = {}
            environment = {**ambient, **target}
        if fresh:
            mode, session = 'spawn', None
            values['session_id'] = properties.get('native_session_id') or ''
        storage = _storage_environment(adapter, properties, environment, ambient, resume and not start_fresh, agent_dir, previous,
                                       storage_notices, socket_path=storage_socket)
        storage_keys = tuple(key for key in storage if key != 'HOME')
        environment = {key: value for key, value in environment.items() if key not in storage}
        environment.update({key: value for key, value in storage.items() if value is not None})
        operation = ('queue-wake' if _queue_wake else 'wake' if resume_message_id is not None or resume_prompt is not None
                     else mode)
        plain_environment = {**{key: value for key, value in ambient.items() if key not in storage},
                             **{key: value for key, value in storage.items() if value is not None}, **target}
        check_environment = launch_config.validation_environment(
            adapter, plain_environment, storage if resume and not start_fresh else None)
        check = LaunchCheck(operation=operation, mode=mode, definition=harness_dir / 'harness.json',
                            workspace=workdir, environment=check_environment,
                            has_task=bool(values['task'] or resume_message_id), session=session,
                            model=model, effort=properties.get('effort'), values=values, storage_keys=storage_keys)
        context = LaunchContext(mode, values, model, environment, resume_prompt=resume_prompt,
                                agent_environment=agent_environment, storage_keys=storage_keys,
                                effort=properties.get('effort'), check=check, bootstrap_for=render_bootstrap,
                                bootstrap_parts=bootstrap_parts, plain_environment=plain_environment,
                                plugin_answers={})
        home_hook = native.adapter_hook(adapter, 'session_home')
        home = home_hook(context.environment) if home_hook else None
        if home is not None:
            home = agents.sessions.canonical_home(home)
            if properties.get('native_session_home') not in (None, home):
                raise _storage_difference(properties['native_session_home'], home)
            properties['native_session_home'] = home
            if session is not None:
                session = replace(session, home=home)
        family = getattr(adapter, 'family', '')
        provider = family if isinstance(family, str) and family else harness
        if properties.get('native_session_provider') not in (None, provider):
            raise ValueError('Native provider differs from the saved conversation')
        properties['native_session_provider'] = provider
        # A harness setting for its storage applies at spawn, and so to a fresh start; a resume keeps the
        # recorded value, and says so.
        from_settings = getattr(adapter, 'environment', None) if getattr(adapter, 'settings_storage', False) else None
        from_settings = from_settings if isinstance(from_settings, dict) else {}
        ignored_settings = [f'Kept its recorded {key} {"unset" if storage.get(key) is None else json.dumps(storage[key])}; '
                            f'ignored its harness setting {key}={json.dumps(value)}.'
                            for key, value in from_settings.items()
                            if resume and not start_fresh and key in storage and not _same_directory(storage[key], value)]
        notices = display.notice_lines(missing_notices, ignored_settings, effort_notices, [item.notice for item in storage_notices],
                    _resume_notices(adapter, session, ambient, context.environment, storage,
                                    fresh_start=not any(item.fresh_start for item in storage_notices)) if resume and session else [])
        explicit_model = requested_model or (properties.get('model') if resume else None)
        explicit_effort = effort if effort is not None else effort_record['effort']
        model_changed = (resume and requested_model is not None
                         and not model_policy.same_model(adapter, properties.get('model') or adapter.default_model,
                                                         requested_model, check_environment))
        operator = (model_policy.restricted(adapter) and bool(requested_model or effort not in (None, 'default'))
                    and model_policy.operator_choice(root))
        choices = {'allow_model': bool(requested_model and operator or not requested_model and resume and explicit_model),
                   'allow_effort': bool(effort not in (None, 'default') and operator
                                        or effort is None and resume and explicit_effort and not model_changed)}
        if choices['allow_model'] and explicit_effort is None:
            choices['allow_effort'] = True  # Any explicit native effort here comes from the harness arguments.
        choose_options = True
        resolved_model = None
        while True:
            try:
                check = replace(check, session=session, model=context.model, effort=context.effort, values=context.values)
                if choose_options:
                    check = select_launch_options(adapter, check, explicit_model=explicit_model, explicit_effort=explicit_effort)
                    model = check.model
                    if check.effort != context.effort:
                        properties['effort'] = check.effort
                    context = replace(context, model=model, effort=check.effort, values=check.values)
                    choose_options = False
                if check.effort is not None and not model:
                    raise LaunchRefused(str(_effort_problem(
                        'Give --model with --effort when this launch has no recorded model', effort_record, effort)))
                context = replace(context, check=check)
                validate_launch_inputs(adapter, check)
                command = required_plugins.select(root, _prepare_command(adapter, session, context), family=family)
            except WakeNeedsInbox:
                raise
            except LaunchRefused as error:
                if resume and isinstance(error, required_plugins.Refused) and previous.get('launch_id'):
                    update_runtime(agent_dir, previous['launch_id'],
                                   required_plugin_refusal={'at': now(), 'reason': str(error)})
                if resume or not values['task']:
                    raise ValueError(str(error)) from None
                raise _task_refusal(root, values['task'], str(error)) from None
            # An adapter may resolve a saved path through a changed symlink. Compare
            # its effective selection with recorded strings, never re-resolve history.
            selected_storage = dict(storage)
            for selected in (command.environment, command.shared_service.environment if command.shared_service else {}):
                selected_storage.update({key: selected[key] for key in storage
                                         if key in selected and not (resume and not start_fresh and key in from_settings)})
            if resume and not start_fresh:
                recorded_storage = {**storage, **saved, **(properties.get('native_service_identity') or {}).get('scope', {}),
                                    **(properties.get('native_storage_environment') or {})}
                for key, value in selected_storage.items():
                    if key not in getattr(adapter, 'storage_env', ()):
                        continue  # Other harnesses' settings are inherited by future children, not this conversation.
                    recorded = recorded_storage.get(key)
                    if recorded not in (None, '') and recorded != value:
                        raise _storage_difference(recorded, value, variable=key)
            command = _storage_command(command, selected_storage)
            if context.effort is not None:
                if getattr(adapter, 'supports_launch_effort', False) is not True:
                    raise _effort_problem(f'Harness {harness} does not support --effort for an individual launch', effort_record, effort)
                if native.adapter_hook(adapter, 'check_model') is None:
                    raise _effort_problem(f'Harness {harness} cannot validate the model and effort for this launch', effort_record, effort)
            # Unrestricted launches without effort keep the native harness's model acceptance policy.
            if model_policy.restricted(adapter) or context.effort is not None:
                check_environment = {**environment, **dict.fromkeys(command.unset_env, None), **command.environment}
                checked = model_policy.check(root, adapter, model, effort=context.effort, environment=check_environment,
                                             use_default=effort != 'default', **choices)
                if checked.ok is not True:
                    if properties.get('effort') is not None:
                        reason = checked.reason or 'The harness refused this model and effort'
                        if model_changed and effort is None and (operator or not model_policy.restricted(adapter)):
                            # Dropping an inherited effort must not drop an equivalent choice from the definition.
                            without_saved = select_launch_options(adapter, replace(check, effort=None),
                                                                  explicit_model=explicit_model, explicit_effort=None)
                            if without_saved.effort is not None:
                                raise ValueError(f'{check.definition}: {reason}')
                            default = (model_policy.check(root, adapter, model, environment=check_environment, **choices)
                                       if without_saved.model == model else None)
                            if isinstance(default, ModelCheck) and default.ok is True:
                                notices.append(f"Dropped recorded effort {properties['effort']!r}. {reason.rstrip('.')}. "
                                               'The launch will use its default effort.')
                                properties['effort'] = None
                                context = replace(context, effort=None)
                                continue  # Reprepare once without the inherited flag; nothing has launched or been saved.
                        if not model_policy.restricted(adapter):
                            raise _effort_problem(reason, effort_record, effort)
                    raise ValueError(checked.reason or 'The harness refused this model')
                if model_policy.restricted(adapter) and (checked.model != model or checked.effort != context.effort):
                    if resolved_model is not None:
                        raise ValueError('The launch environment changed model resolution during preparation; try again')
                    resolved_model = model = checked.model
                    context = replace(context, model=model, effort=checked.effort, values={**context.values, 'model': model})
                    continue  # Prepare the exact canonical choice, including its configured effort.
            model_policy.require_command(root, adapter, model, context.effort, environment, command, **choices)
            storage = selected_storage
            break
        @cache
        def weaker_limits_policy():
            if (ask_weaker_limits and resume_prompt is None and resume_message_id is None
                    and not _recovery and not agent_identity.runs_in_agent(root=root)):
                target = [str(root), properties['id'] if resume else name, harness, str(workdir), mode, start_fresh]
                return {'ask': True, 'target': target, 'confirmation': weaker_limits_confirmation}
            return None

        if command.weakened_limits:
            required_plugins.launch_limits(root, command, weaker_limits_policy())
        properties['native_storage_environment'] = storage
        if command.shared_service and command.shared_service.identity:
            identity = asdict(command.shared_service.identity)
            if resume and not start_fresh and properties.get('native_service_identity') not in (None, identity):
                raise ValueError('Native service storage/account scope differs from the saved session; '
                                 'resume with the original native storage settings or spawn a new agent')
            properties['native_service_identity'] = identity
        if _recovery:
            native.validate_recovery_command(command, session)
            command = replace(command, fallback=None)
        _validate_launch_files(command)
        # Only identity and the selected storage are shared between modes.
        env = {**{key: value for key, value in storage.items() if value is not None}, **target}
        env["HOME"] = context.environment.get("HOME") or str(Path.home())
        if not (command.shared_service or command.private_flag or native.adapter_hook(adapter, 'finalize_launch_argv')):
            launch_size.require_fits(command.argv, _command_environment(command, env))
        executable = command.argv[0]
        # The runner uses the pane's cwd and this launch's PATH, including mv2's bin directory.
        if launch_config.launch_executable(executable, workspace=workdir, environment=target) is None:
            raise ValueError(f'Harness executable not found: {executable}')
        task_trust = bool(values['task']) and native.adapter_hook(adapter, 'workspace_trust') is not None
        if task_trust:
            problem = task_trust_problem(adapter, workdir, {**command.environment, **context.environment})
            if problem:
                if resume_message_id is not None:
                    raise ValueError(problem)
                raise _task_refusal(root, values['task'], problem, can_use_task_file=not resume)
        # Preparation can refuse without changing runtime storage or tmux.
        # Recovery still precedes any terminal creation or native service start.
        Tmux.require_launch_version()
        paths.prepare(run_root)
        Tmux(socket_path).ensure(root)
        if previous.get('runner_listen_file'):
            from . import listen_proof
            listen_proof.remove_retired(agent_dir, previous)
        if previous and not _recovery and observe(properties, previous)['live'] == 'stopped':
            # Resume creates a fresh pane; remove only the old owned wrapper.
            old_backend, old_pane = owned(properties, previous, states=('stopped',))
            old_backend.run('kill-pane', '-t', old_pane)
        launch_files.ensure_launch_dir(agent_dir, launch_id)
        (launch / "bootstrap.md").write_text(bootstrap)
        (launch / "task.md").write_text(values['task'])
        staged_files = {}
        staged_cleanup = list(command.cleanup_files or ())
        try:
            if command.launch_files:
                _write_launch_files(launch, command.launch_files, agent_dir=agent_dir)
                staged_files = dict(command.launch_files)
            # Persist adapter-selected service storage separately for subsequent resumes.
            if command.shared_service:
                properties['native_environment'] = dict(command.shared_service.environment)
            properties.update(model=model, updated_at=now())
            if start_fresh:
                properties, retirement = agents.sessions.retire(root, agent_dir, retired_id, properties, launch_id,
                                                                previous_launch=previous.get('launch_id'))
                agents._session_event(agent_dir, retirement)
            elif resume:
                with agents.sessions.namespace(root), lock(agent_dir / '.properties.lock'):
                    current = read(agent_dir / 'properties.json')
                    current.update({key: properties[key] for key in ('model', 'effort', 'workspace', 'native_environment',
                                   'native_storage_environment', 'native_service_identity', 'native_session_home', 'native_session_provider', 'updated_at')
                                    if key in properties})
                    properties = current
                    write(agent_dir / "properties.json", properties)
            else:
                # Publish a name atomically across spawns, before starting any
                # native service or terminal. Resume keeps its existing record.
                with agents.sessions.namespace(root), lock(root / "state" / ".agents.lock"):
                    if read(root / 'universe.json')['id'] != properties['universe_id']:
                        raise ValueError('Universe changed before the agent could be published')
                    check_available_name(root, name, locked=True, exclude=agent_dir)
                    if properties.get('native_session_id'):
                        agents.sessions.claim(root, agent_dir, properties, properties['native_session_id'])
                    write(agent_dir / "properties.json", properties)
                _event(agent_dir, "agent.created", None, {"harness": harness, "model": model}, properties)
            if resume and not _recovery and resume_message_id is None:
                # Settle unsent input before replacing the old runtime, so an
                # interrupted resume cannot lose the fence that accounts for it.
                from .navigation import end_waiting
                reason = ('Conversation switch ended before delivery; run mv2 deliver '
                          + properties['name'] + ' --retry')
                waiting = end_waiting(agent_dir, reason)
                if waiting:
                    notices.append(f'{waiting} saved {"message was" if waiting == 1 else "messages were"} not submitted. {reason}.')
                if resume_prompt is None:
                    if _settle_unstarted_wake(agent_dir, properties['id'], previous):
                        notices.append(f"The previous wake message was left unread in {properties['name']}'s inbox.")
                    settled = mailbox.end_startup_messages(agent_dir, previous.get('launch_id'),
                                                          'Previous launch ended before startup delivery')
                    if failed := settled['failed_startup_messages']:
                        name = properties['name']
                        notice = (f'{failed} saved {"message was" if failed == 1 else "messages were"} '
                                  'not submitted before the previous launch ended.')
                        if waiting := settled.get('startup_messages_in_inbox'):
                            notice += f" {waiting} {'was' if waiting == 1 else 'were'} left unread in {name}'s inbox."
                        if not start_fresh and (retryable := settled['retryable_startup_messages']):
                            notice += (f' {retryable} {"is" if retryable == 1 else "are"} eligible for retry. '
                                       f'When messaging is available, run mv2 deliver {quote(name)} --retry '
                                       'while the messages are unread.')
                        notices.append(notice)
            with lock(agent_dir / '.runtime.lock', create_parent=False):
                latest = agents.runtime(agent_dir)
                initial = {**previous, **{key: latest.get(key) for key in _ORDERED_RUNTIME_FIELDS}}
                runtime_record = _initial_runtime(launch_id, command, adapter, session, initial,
                                                  resume and not fresh, _recovery)
                write(agent_dir / "runtime.json", {**runtime_record, 'run_directory': str(run_root)})
            if fresh:
                # The replacement launch has now been published. If retirement
                # crashed earlier, its next resume used spawn preparation above.
                with lock(agent_dir / '.properties.lock'):
                    properties = read(agent_dir / 'properties.json')
                    properties['native_fresh_pending'] = False
                    write(agent_dir / 'properties.json', properties)
        except Exception:
            to_clean = tuple(dict.fromkeys((*staged_cleanup, *command.cleanup_files)))
            if to_clean:
                launch_files.unlink_files(launch, to_clean, agent_dir=agent_dir)
            raise
        backend = Tmux(socket_path)
        terminal = None
        progress = None
        service_directory_created = False
        try:
            progress = registration.Progress(launch)
            progress.mark('preparing terminal status')
            prepared_status = status_setup(root, properties, launch_id, family)
            shared_endpoint = None
            if command.shared_service:
                progress.mark('preparing native service')
                if _recovery:
                    shared_endpoint = session.service.endpoint
                else:
                    try:
                        shared_endpoint = native.start_shared_service(command.shared_service, workdir,
                            launch / 'native-service.log', command.unset_env,
                            observe_versions=lambda versions: update_runtime(agent_dir, launch_id, native_versions=versions))
                    except BridgeUnavailable as error:
                        command = plain_fallback(command, error)
            if command.control_endpoint:
                try:
                    paths.prepare(service_dir.parent)
                    service_dir.mkdir(mode=0o700)
                    service_directory_created = True
                except OSError as error:
                    command = plain_fallback(command, BridgeUnavailable(f'Native relay directory unavailable: {error}'))
                    shared_endpoint = None
            runner = Path(__file__).with_name("runner.py")
            runner_argv = [sys.executable, str(runner), str(launch)]
            if fast_test_timings():
                runner_argv.append('--fast-test-timings')
            progress.mark('creating terminal')
            if _recovery:
                backend = Tmux(_recovery['terminal']['socket'])
                terminal = backend.respawn(properties, previous, workdir, runner_argv)
            else:
                terminal = backend.create(f'mv2-{properties["id"][:8]}-{launch_id[:8]}', workdir, runner_argv)
            backend = Tmux(terminal["socket"], identity=terminal.get("server_identity"))
            progress.mark('tagging terminal')
            backend.tag(terminal["pane"], properties, launch_id)
            progress.mark('configuring terminal status')
            backend.configure_status(terminal, root, properties, launch_id, family, prepared=prepared_status)
            update_runtime(agent_dir, launch_id, tmux=terminal)
            # Use the server that actually owns this pane, including when tmux
            # resolved a default socket. The runner scrubs inherited MV2 identity.
            env["MV2_TMUX_SOCKET"] = terminal["socket"]
            executor = None
            if command.shared_service:
                progress.mark('preparing native attachment')
                executor = native.NativeExecutor(workdir, properties, runtime(agent_dir))
            service_env = command.shared_service.environment if command.shared_service else {}
            context = replace(context, environment={**service_env, **env}, plain_environment=env,
                              endpoint=shared_endpoint, executor=executor)
            if command.shared_service:
                try:
                    command = _storage_command(_prepare_command(adapter, session, context), storage)
                    command = required_plugins.select(root, command, family=family)
                    if _recovery:
                        native.validate_recovery_command(command, session)
                        command = replace(command, fallback=None)
                except BridgeUnavailable as error:
                    command = plain_fallback(command, error)
                if not command.shared_service:
                    shared_endpoint = None
                    if service_directory_created:
                        shutil.rmtree(service_dir)
                        service_directory_created = False
            if native.adapter_hook(adapter, 'finalize_launch_argv') is not None:
                command = _finalize_launch_argv(adapter, command, tmux_socket=terminal["socket"])
            command = required_plugins.select(root, command, family=family)
            limits_policy = (weaker_limits_policy() if command.weakened_limits
                             or (command.fallback and command.fallback.weakened_limits) else None)
            weaker_limits = required_plugins.launch_limits(root, command, limits_policy)
            _validate_launch_files(command)
            model_notices = model_policy.require_command(root, adapter, model, context.effort,
                                                         {**environment, **context.environment}, command, **choices)
            notices.extend(model_notices)
            final_files = dict(command.launch_files or {})
            final_cleanup = tuple(command.cleanup_files or ())
            obsolete_files = [path for path in dict.fromkeys((*staged_cleanup, *staged_files))
                              if path not in final_files]
            if obsolete_files:
                unlink_errors = launch_files.unlink_files(launch, obsolete_files, agent_dir=agent_dir)
                if unlink_errors:
                    raise RuntimeError('Failed to clean discarded launch files: ' + '; '.join(unlink_errors))
                obsolete_set = set(obsolete_files)
                staged_cleanup = [path for path in staged_cleanup if path not in obsolete_set]
                for path in obsolete_files:
                    staged_files.pop(path, None)
            to_write = {path: content for path, content in final_files.items() if staged_files.get(path) != content}
            if final_cleanup:
                staged_cleanup = list(dict.fromkeys((*staged_cleanup, *final_cleanup)))
            if to_write:
                _write_launch_files(launch, to_write, agent_dir=agent_dir)
                staged_files.update(to_write)
            if tuple(staged_cleanup) != tuple(command.cleanup_files or ()):
                command = replace(command, cleanup_files=tuple(staged_cleanup))
            service = native.service_handle(command.shared_service, shared_endpoint) if command.shared_service else None
            if service and asdict(service.identity) != properties.get('native_service_identity'):
                raise ValueError('Native service scope changed during launch preparation')
            if command.rpc_proxy and shared_endpoint and command.rpc_proxy.upstream_path != shared_endpoint.address:
                raise ValueError('Native relay targets a different service endpoint')
            command = replace(command, attachment=native.launch_attachment(command))
            previous_agent_identity = properties.get('agent_identity')
            previous_agent_environment = properties.get('agent_environment')
            if command.agent_identity is not None:
                if command.agent_identity != policy_spec or agent_environment.get('MV2_IDENTITY_MODE') != policy_spec.mode:
                    raise ValueError('Adapter changed its agent identity policy during launch preparation')
                policy = agent_identity.record(command.agent_identity, properties, service)
                with lock(agent_dir / '.properties.lock'):
                    properties = read(agent_dir / 'properties.json')
                    properties['agent_identity'] = policy
                    properties['agent_environment'] = dict(agent_environment)
                    write(agent_dir / 'properties.json', properties)
            if command.fallback is not None:
                # The runner may still switch to the fallback; it records this, never the discarded plan.
                command = replace(command, fallback=replace(command.fallback, plugins=plugins_record(root, command.fallback)))
            if command.attachment and command.attachment.readiness == 'binding':
                if not command.rpc_proxy or not command.rpc_proxy.binds_session:
                    raise ValueError('Attachment requires an adapter protocol that validates binding')
            mouse = bool(command.mouse or (command.attachment and command.attachment.mouse))
            progress.mark('recording final launch')
            if mouse:
                # Apply the final resolved policy before releasing the runner.
                backend.run('set-option', '-t', terminal['session'], 'mouse', 'on')
            private_files.remove(run_root, family, previous.get('launch_id') if previous else None)  # core saw it end
            argv, private = private_files.keep(run_root, launch_id, family, command) if command.private_flag else (command.argv, None)
            command = replace(command, argv=argv)
            argv = list(command.argv)
            # The pane may inherit extra environment entries. The runner checks its effective environment.
            launch_size.require_fits(argv, _command_environment(command, env))
            selected_notices = display.notice_lines(notices, command.notices)
            endpoint = asdict(shared_endpoint or command.control_endpoint) if shared_endpoint or command.control_endpoint else None
            if _queue_wake:
                bound_queue = command.attachment and command.attachment.readiness in ('binding', 'legacy-binding')
                scoped_queue = (getattr(adapter, 'delivery_attempt_ids', False) is True
                                and (command.native_mode or {}).get('mode') == 'bridge')
                if not endpoint or not (bound_queue or scoped_queue):
                    raise ValueError('Queued wake delivery requires its native bridge')
            update_runtime(agent_dir, launch_id, control_endpoint=endpoint,
                           native_mode=command.native_mode, plugins=plugins_record(root, command),
                           native_service=asdict(service) if service else None,
                           attachment=asdict(command.attachment) if command.attachment else None,
                           launch_notices=selected_notices,
                           **({'weakened_limits': weaker_limits} if weaker_limits else {}),
                           startup_delivery='waiting' if endpoint else None)
            launch_files.write_request(agent_dir, launch_id, {**_request(
                                           argv, env, command, endpoint, None if _queue_wake else resume_message_id,
                                           family=family),
                                           'started_at': runtime_record['started_at'],
                                           **({'weaker_limits_policy': limits_policy} if limits_policy else {}),
                                           **({'private_file': private} if private else {}),
                                           **({'successor_launch': True} if handoff else {}),
                                           'task_launch': not resume and bool(values['task'].strip()),
                                           **({'task_trust': True} if task_trust else {}),
                                           'expected_native_id': properties.get('native_session_id') if resume and not fresh else None,
                                           'notices': selected_notices, 'resume_notices': notices,
                                           'previous_agent_identity': previous_agent_identity,
                                           'previous_agent_environment': previous_agent_environment,
                                           'agent_environment': dict(agent_environment) if command.agent_identity else None,
                                           'observe_refusal': native.adapter_hook(adapter, 'launch_refusal') is not None
                                                              or native.adapter_hook(adapter, 'launch_prompt') is not None})
            if resume_message_id is not None and _queue_wake:
                update_message(agent_dir, resume_message_id, submission_state='pending',
                               delivery_method='native', deferred_launch_id=launch_id,
                               restart_on_delivery=bool(_restart_queue),
                               target_session=properties.get('native_session_id'))
            elif resume_message_id is not None:
                # The runner cannot start until ready exists. Persist uncertainty
                # first so a crash can never silently replay this command-line input.
                update_message(agent_dir, resume_message_id, submission_state='submitting',
                               delivery_method='resume_prompt', wake_launch_id=launch_id,
                               wake_prompt_context=None,
                               target_session=properties.get('native_session_id'),
                               attempts=[*tracking.get('attempts', []), {'state': 'unknown',
                                   'reason': 'Resume registered; awaiting native process startup',
                                   'launch_id': launch_id, 'at': now()}])
            if handoff:
                agent_policy.reserve_handoff(root, handoff, properties, launch_id)
            # Before the runner is released, so ready and exited never come before launched.
            _launched(root, agent_dir, launch_id, command, "wake" if resume_message_id is not None else mode, properties)
            progress.release()
        except Exception as error:
            if progress is not None:
                progress.fail()
            private_files.remove(run_root, family, launch_id)  # nothing if there's no file
            to_clean = tuple(dict.fromkeys((*staged_cleanup, *command.cleanup_files)))
            if to_clean:
                launch_files.unlink_files(launch, to_clean, agent_dir=agent_dir)
            if resume_message_id is not None and not (launch / 'ready').exists():
                mailbox.finish_wake(agent_dir, launch_id, resume_message_id, False,
                            f'Resume failed before native process startup: {error}')
            if service_directory_created:
                shutil.rmtree(service_dir)
            if terminal:
                try:
                    if not _recovery:
                        backend.run("kill-session", "-t", terminal["session"])
                except Exception:
                    pass
            update_runtime(agent_dir, launch_id, state="failed", error=str(error))
            if _recovery:
                agents.record_recovery(agent_dir, launch_id, 'failed', 'Automatic reconnect failed: ' + str(error))
            recovery = (f"Resume this agent by its full UUID: {properties['id']}"
                        if resume
                        else "The native session has not started; retry spawn with a unique name")
            problem = str(error).rstrip()
            if not problem.endswith(('.', '!', '?')):
                problem += '.'
            raise RuntimeError(f"Agent {properties['name']!r} ({properties['id']}) launch failed: {problem} "
                               f"Failed record preserved. {recovery}.") from error
    if wait:
        with agent_policy.handoff_attempt(root, agent_dir, launch_id, enabled=successor):
            result = wait_ready(root, agent_dir, launch_id, adapter, wait_timeout, wait_for_notices=True)
        if handoff:
            result = agent_policy.handoff_result(root, agent_dir, launch_id, handoff, result)
    elif screen and resume and command.rpc_proxy and command.rpc_proxy.post_bind_notice:
        result = screen_wait(root, agent_dir, launch_id, POST_BIND_NOTICE_WAIT_SECONDS, wait_for_post_bind=True)
    elif screen and native.adapter_hook(adapter, 'launch_prompt') is not None:
        result = screen_wait(root, agent_dir, launch_id)
    else:
        result = launch_result(root, agent_dir)
    facts = result.get('runtime', {})
    notices = display.notice_lines(result.get('notices'), facts.get('launch_notices'),
                                   display.launch_fallback(facts.get('native_mode')))
    if resume_message_id is not None and model_notices:
        # Keep model advice in Inspect. A wake's sender did not select the model.
        notices = [note for note in notices if note not in model_notices]
        result.pop('notices', None)
    return {**result, 'notices': notices} if notices else result


def select_launch_options(adapter, check, *, explicit_model, explicit_effort):
    """Apply an adapter's read-only model and effort selection before checking or rendering the launch."""
    if native.adapter_hook(adapter, 'select_launch_options') is None:
        return check
    selected = effects.call(adapter, 'select_launch_options', check,
                            explicit_model=explicit_model, explicit_effort=explicit_effort)
    if not isinstance(selected, tuple) or len(selected) != 2:
        raise LaunchRefused(f'{check.definition}: The adapter must select a model and an effort')
    model, effort = selected
    if model is not None and (not isinstance(model, str) or not model.strip() or '\0' in model):
        raise LaunchRefused(f'{check.definition}: The adapter selected an invalid model name')
    if effort is not None:
        if not model_policy.valid_effort(effort):
            raise LaunchRefused(f'{check.definition}: The adapter selected an invalid effort level')
        if getattr(adapter, 'supports_launch_effort', False) is not True:
            raise LaunchRefused(f'{check.definition}: This adapter does not support --effort for an individual launch')
        if model is None:
            raise LaunchRefused(f'{check.definition}: Give --model with --effort when this launch has no recorded model')
    return replace(check, model=model, effort=effort, values={**check.values, 'model': model or ''})


def validate_launch_inputs(adapter, check):
    """The same read-only check for launch preparation and doctor."""
    try:
        launch_config.validate_environment(adapter)
    except LaunchRefused as error:
        raise LaunchRefused(f'{check.definition}: {error}') from None
    if native.adapter_hook(adapter, 'validate_launch') is not None:
        effects.call(adapter, 'validate_launch', check)


def _prepare_command(adapter, session, context):
    if context.mode == 'resume':
        command = effects.call(adapter, 'resume', session, context)
    else:
        command = effects.call(adapter, 'spawn', context)
    if command.private_flag is not None and (command.fallback is not None or command.startup_retry is not None):
        raise LaunchRefused('The harness adapter uses private_flag with a fallback or startup retry. Use a standalone command.')
    fallback = command.fallback
    while fallback is not None:
        if fallback.private_flag is not None:
            raise LaunchRefused('The harness adapter uses private_flag on a fallback. Use a standalone command.')
        fallback = fallback.fallback
    return launch_config.select_command(adapter, command, queue_wake=context.check.operation == 'queue-wake')


def _finalize_launch_argv(adapter, command, *, tmux_socket):
    """Put the owned socket into the prepared argv of each possible startup."""
    def finalize(candidate):
        argv = effects.call(adapter, 'finalize_launch_argv', candidate, tmux_socket=tmux_socket)
        if (not isinstance(argv, tuple) or not argv or argv[0] != candidate.argv[0]
                or any(not isinstance(value, str) or '\0' in value for value in argv)):
            raise ValueError('The adapter must return launch arguments for the prepared executable')
        return argv

    argv = finalize(command)
    retry = command.startup_retry
    if retry is not None:
        retry = replace(retry, argv=finalize(replace(command, argv=retry.argv)))
    fallback = (_finalize_launch_argv(adapter, command.fallback, tmux_socket=tmux_socket)
                if command.fallback is not None else None)
    return replace(command, argv=argv, startup_retry=retry, fallback=fallback)


def task_trust_problem(adapter, workspace, environment):
    """Return launch guidance unless the adapter positively attests to workspace trust."""
    from ..plugins.access import Denied

    verdict = 'unknown'
    if native.adapter_hook(adapter, 'workspace_trust') is not None:
        try:
            verdict = effects.call(adapter, 'workspace_trust', str(workspace), environment=dict(environment))
        except Denied:
            raise
        except Exception:
            pass  # A failing trust read cannot permit a task-bearing launch.
    if type(verdict) is str and verdict == 'trusted':
        return None
    folder = quote(str(workspace))
    problem = (f'Workspace trust has not been approved for {folder}' if type(verdict) is str and verdict == 'untrusted'
               else f'Cannot verify workspace trust for {folder}')
    family = getattr(adapter, 'family', '')
    harness = display.HARNESS_NAMES.get(family)
    program = f'the {harness} CLI' if harness else getattr(adapter, 'name', None) or 'the native harness'
    return f'{problem}. Open {program} in that folder without a task and approve workspace trust.'


def _save_refused_task(root, prompt):
    """Save a refused task without retaining the agent-name reservation."""
    descriptor, filename = tempfile.mkstemp(prefix='startup-task-', suffix='.md', dir=root / 'state')
    path = Path(filename)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            stream.write(prompt)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _task_refusal(root, prompt, problem, *, can_use_task_file=True):
    """Attach the saved task path and retry steps to a preparation refusal."""
    problem = problem.rstrip()
    if not problem.endswith(('.', '!', '?')):
        problem += '.'
    advice = f'{problem} Then rerun the same command.'
    try:
        task_path = _save_refused_task(root, prompt)
    except (OSError, UnicodeError) as error:
        return ValueError(f'{advice} Could not save a retry file: {error}')
    retry = ' Use --task-file with that path if you need to restore the original input.' if can_use_task_file else ''
    return ValueError(f'{advice} Saved input: {quote(str(task_path))}.{retry}'
                      ' You can delete this copy once the task starts.')


def _resume_notices(adapter, session, caller_environment, effective_environment, storage=None, *, fresh_start=True):
    """Optional presentation only; never changes the storage or launch decision."""
    hook = native.adapter_hook(adapter, 'resume_notice')
    notices = []
    try:
        options = ({'fresh_start': False}
                   if not fresh_start and hook and 'fresh_start' in inspect.signature(hook).parameters else {})
        notice = hook(session, dict(caller_environment), dict(effective_environment), **options) if hook else None
    except Exception:
        notice = None
    notice = display.clean(notice).strip() if isinstance(notice, str) else ''
    if notice:
        notices.append(notice)
    for key, value in (storage or {}).items():
        requested = caller_environment.get(key)
        if key in getattr(adapter, 'storage_env', ()) or requested is None or requested == value:
            continue
        kept = 'unset' if value is None else json.dumps(value)
        notices.append(f'Kept its recorded {key} {kept}; ignored {key}={json.dumps(requested)}.')
    return notices



# Steps of start() that need nothing from its launch lock.

@contextmanager
def _publish_record(root, agent_dir, properties, launch_id):
    """Publish a complete identity folder atomically, retaining its launch lock.

    Preparation can take seconds. No peer may mistake its not-yet-written
    properties for a missing record, or reserve the same name concurrently.
    """
    with tempfile.TemporaryDirectory(prefix='.agent-create-', dir=root / 'state') as temporary:
        staging = Path(temporary)
        published = dict(properties)
        with lock(staging / '.launch.lock'):
            with agents.sessions.namespace(root), lock(root / 'state' / '.agents.lock'):
                check_available_name(root, properties['name'], locked=True)
                if agent_dir.exists():
                    raise ValueError(f'Agent directory already exists: {agent_dir}')
                write(staging / 'properties.json', properties)
                write(staging / 'runtime.json', {'launch_id': launch_id, 'state': 'starting',
                      'status': 'unknown', 'started_at': now(), 'preparing': True})
                agent_dir.parent.mkdir(parents=True, exist_ok=True)
                staging.rename(agent_dir)
            try:
                yield
            except BaseException as error:
                try:
                    if agent_dir.is_dir():
                        facts = runtime(agent_dir)
                        minimal = agents.preparing(facts) and facts.get('launch_id') == launch_id
                        unstarted = minimal and all(
                            path.name == launch_id and all(item.name in agents.PREPARATION_FILES
                                                          for item in path.iterdir())
                            for path in missing_runtime.launches(agent_dir))
                        if unstarted:
                            # This is our new reservation, before a runner/service
                            # could start. Rename under the publication namespace;
                            # the staging context disposes of only this attempt.
                            with agents.sessions.namespace(root), lock(root / 'state' / '.agents.lock'), \
                                    lock(agent_dir / '.properties.lock', create_parent=False):
                                if (runtime(agent_dir) == facts
                                        and read(agent_dir / 'properties.json') == published):
                                    agent_dir.rename(staging)
                        if agent_dir.is_dir() and (not exists_replaced(agent_dir / 'runtime.json') or minimal):
                            write(agent_dir / 'runtime.json', {'launch_id': launch_id, 'state': 'failed',
                                  'status': 'unknown', 'error': str(error) or 'Launch preparation interrupted',
                                  'reason': str(error) or 'Launch preparation interrupted', 'stopped_at': now()})
                except (OSError, ValueError):
                    pass  # Keep the original failure; doctor can name damaged state.
                raise

def _record(root, name, task, harness, model, resume):
    """The saved agent to resume, or a new record not yet written: (directory, properties, harness, model)."""
    if resume:
        agent_dir = directory(root, resume)
        properties = read(agent_dir / "properties.json")
        return agent_dir, properties, properties["harness"], model or properties.get("model")
    universe.slug(name)
    check_available_name(root, name)
    properties = {"id": uid(), "universe_id": read(root / "universe.json")["id"],
                  "name": name, "task": task or "", "summary": "", "phase": "starting",
                  "harness": harness, "model": model, "created_at": now(), "updated_at": now()}
    return root / "state" / "agents" / properties["id"], properties, harness, model


def _check_recovery(previous, properties, recovery):
    if (previous.get('launch_id') != recovery['launch_id']
            or (previous.get('auto_recovery') or {}).get('state') != 'restarting'
            or previous.get('tmux') != recovery['terminal']
            or properties.get('native_session_id') != recovery['native_id']
            or previous.get('native_service') != recovery['service']):
        raise ValueError('Automatic recovery cancelled or superseded')


class WakeMessageRead(ValueError):
    """The saved prompt was read in the inbox while a wake was being prepared."""


def _settle_unstarted_wake(agent_dir, agent_id, facts):
    """Return proven unsent wake input to the inbox before replacing the ended launch."""
    if facts.get('child_start_claimed') is not False or facts.get('pid') is not None:
        return False
    request = storage_records.launch_request(agent_dir, facts)
    message_id, environment = request.get('resume_message_id'), request.get('env')
    launch_id = facts.get('launch_id')
    if (not isinstance(message_id, str) or not isinstance(environment, dict)
            or environment.get('MV2_AGENT_ID') != agent_id or environment.get('MV2_LAUNCH_ID') != launch_id):
        return False
    with suppress(ValueError):  # A damaged request or inbox cannot prove which input was saved.
        _, tracking = mailbox.message_record(agent_dir, message_id)
        if tracking.get('delivery_method') == 'resume_prompt':
            return mailbox.finish_wake(agent_dir, launch_id, message_id, False,
                                       'Previous launch ended before the wake prompt could be submitted')
    return False


def _wake_prompt(root, agent_dir, properties, message_id):
    """The waking message as the resumed session's starting prompt, and its delivery tracking."""
    message, tracking = message_record(agent_dir, message_id)
    if mailbox.failed_copy_read(tracking):
        raise WakeMessageRead('Message already read in the inbox, not resent')
    if message.get('delivery') not in ('steer', 'follow-up') or tracking.get('submission_state', 'pending') not in ('pending', 'failed'):
        raise ValueError('Wake message is ineligible or may already have been submitted; refusing replay')
    from .agent_policy import message_admission
    with message_admission(root, agent_dir, message.get('from')) as reason:
        if reason:
            raise ValueError(reason)
    tracking = native.retarget_message(agent_dir, properties, message, tracking)
    return native.framed_text(root, message), tracking


def _validate_launch_files(command):
    if command.launch_files:
        if not hasattr(command.launch_files, 'items'):
            raise ValueError('Launch files must map relative paths to text content')
        for relative, content in command.launch_files.items():
            if not isinstance(content, str):
                raise ValueError(f'Launch file content must be text: {relative!r}')
            try:
                content.encode('utf-8')
            except UnicodeEncodeError as error:
                raise ValueError(f'Launch file content must be valid UTF-8 text: {relative!r}') from error
        launch_files.validate_paths(command.launch_files.keys())
    if command.cleanup_files:
        if isinstance(command.cleanup_files, (str, bytes)) or not isinstance(command.cleanup_files, (tuple, list)):
            raise ValueError('cleanup_files must be a sequence of relative paths')
        launch_files.validate_paths(command.cleanup_files)
    if command.fallback is not None:
        _validate_launch_files(command.fallback)
        if command.rpc_proxy is not None and command.fallback.launch_files:
            primary_files = command.launch_files or {}
            for relative, content in command.fallback.launch_files.items():
                if relative not in primary_files or primary_files[relative] != content:
                    raise ValueError(
                        f'Runner fallback launch file {relative!r} must match a primary launch_files entry'
                    )


_write_launch_files = launch_files.write_files


def _values(properties, bootstrap, agent_dir, harness, harness_dir, launch, workdir, model, service_dir):
    """The placeholders a harness definition's argv can use."""
    return {"name": properties["name"], "agent_id": properties["id"],
            "session_id": properties.get("native_session_id") or "",
            "bootstrap": bootstrap, "bootstrap_json": json.dumps(bootstrap, ensure_ascii=False),
            "task": properties["task"], "agent_dir": str(agent_dir), "harness_dir": str(harness_dir),
            "launch_dir": str(launch),
            "session_file": str(agent_dir / "session.jsonl"), "bootstrap_file": str(launch / "bootstrap.md"),
            "task_file": str(launch / "task.md"), "workspace": str(workdir), "model": model or "",
            "adapter_dir": str(harnesses.PACKAGES / harness), "control_socket": str(service_dir / 'rpc.sock')}


def _cli_path():
    """The mv2 executable agents call: this checkout's, the one running, or the one on PATH."""
    cli = Path(__file__).resolve().parents[3] / "bin" / "mv2"
    invoked = Path(sys.argv[0]).resolve()
    cli_path = str(cli) if cli.exists() else str(invoked) if invoked.name == "mv2" and invoked.is_file() else shutil.which("mv2")
    if not cli_path:
        raise ValueError("Cannot locate mv2 CLI")
    return cli_path


_ORDERED_RUNTIME_FIELDS = ('journal_status', 'journal_status_spill', 'ordered_session_transition',
                           'ordered_binding_check', 'ordered_binding_fence')


def _initial_runtime(launch_id, command, adapter, session, previous, resume, recovery):
    runtime_record = {"launch_id": launch_id, "state": "starting", "host": socket.gethostname(),
                      "started_at": now(), "native_mode": command.native_mode, "child_start_claimed": False}
    for key in _ORDERED_RUNTIME_FIELDS:
        if previous.get(key) is not None:
            runtime_record[key] = previous[key]
    if resume and previous.get('automatic_restarts'):
        runtime_record['automatic_restarts'] = previous['automatic_restarts'][-5:]
    queue = previous.get('queue_state')
    if resume and isinstance(queue, dict) and session and queue.get('native_session_id') == session.native_id:
        runtime_record['queue_state'] = dict(queue)
    if resume and isinstance(previous.get('queue_history'), dict):
        runtime_record['queue_history'] = dict(previous['queue_history'])
    if recovery:
        event = {'at': now(), 'from_launch_id': previous['launch_id'], 'launch_id': launch_id,
                 'reason': 'Native relay disconnected while the exact thread was idle'}
        runtime_record.update(automatic_restarts=[*previous.get('automatic_restarts', [])[-4:], event],
                              auto_recovery={**(previous.get('auto_recovery') or {}),
                                             'state': 'resuming', 'previous_launch_id': previous['launch_id'],
                                             'reason': 'Automatically resuming the idle native thread'})
    if resume and getattr(adapter, 'retained_usage', None):
        measured = adapter.retained_usage(session, previous)
        if measured is not None:
            # Keep the exact thread's sample and original timestamp until
            # this launch reports again, without treating it as fresh usage.
            runtime_record['last_usage'] = measured
    return runtime_record


def _storage_difference(recorded, selected, *, variable=None):
    label = f' ({variable})' if variable else ''
    return ValueError(f'Native session storage differs from the saved conversation{label}: '
                      f'saved {recorded!r}; requested {selected!r}. '
                      'Restore the original storage at its saved path (undo a rename or symlink change), '
                      'or spawn a new agent for the requested storage')


def _storage_terminals(previous, directory, socket_path=None, keys=()):
    """Storage discovery may inspect a recorded or explicitly selected server, never guess the default.

    Retained requests identify inherited storage; an explicit request value or
    absence takes precedence. A caller-selected server has caller origin.
    """
    recorded = storage_adoption.inherited_terminals(directory, previous, keys)
    backends = [('recorded terminal server', Tmux(saved), overrides) for saved, overrides in recorded]
    if socket_path and not any(saved == socket_path for saved, _ in recorded):
        backends.append(('caller-selected terminal server', Tmux(socket_path), {}))
    return backends


def launch_storage_keys(adapter):
    """The adapter's own and declared storage variables it can carry into a launch."""
    return tuple(dict.fromkeys([*getattr(adapter, 'storage_env', ()),
                               *(key for cls in harnesses.BUILTINS.values() for key in getattr(cls, 'storage_env', ()))]))


def _storage_environment(adapter, properties, environment, ambient, resume, directory, previous, notices, *, socket_path=None):
    """Replay storage values and explicit absence before the adapter computes home."""
    own_keys = getattr(adapter, 'storage_env', ())
    keys = launch_storage_keys(adapter)
    saved = properties.get('native_storage_environment') if resume else None
    if saved is not None and (not isinstance(saved, dict) or any(
            value is not None and (not isinstance(value, str) or '\0' in value) for value in saved.values())):
        raise ValueError('Invalid native_storage_environment in properties.json; restore the launch storage values')
    request = storage_records.launch_request(directory, previous) if resume else {}
    historical = storage_records.request_environment(request, keys)
    scope = (properties.get('native_service_identity') or {}).get('scope', {}) if resume else {}
    for key in own_keys:
        if scope and key not in scope and ambient.get(key):
            raise ValueError(f'Cannot add {key}={ambient[key]!r} to this saved native storage scope; '
                             f'unset {key} to resume, or spawn a new agent for that storage')
    if not resume:
        return {key: environment.get(key) for key in keys}
    family = getattr(adapter, 'family', None)
    proof = {**historical, **properties.get('native_environment', {}), **scope}
    unproven_alias = (family == 'codex' and saved is not None and not properties.get('native_session_home')
        and any(isinstance(saved.get(key), str) and saved[key] and os.path.isabs(saved[key])
                and proof.get(key) in (None, saved[key])
                and os.path.realpath(saved[key]) != saved[key] for key in own_keys))
    if saved is not None and not unproven_alias:
        # A hand-restored alternate spelling may be normalized only against an
        # independent saved canonical path, never by resolving history anew.
        normalized = dict(saved)
        if own_keys and properties.get('native_session_home'):
            proof[own_keys[0]] = properties['native_session_home']
        # Claude's literal variable selects login/settings as well as history;
        # its separately recorded canonical session home guards later alias changes.
        for key in own_keys if family != 'claude' else ():
            value, canonical = saved.get(key), proof.get(key)
            if isinstance(value, str) and value and isinstance(canonical, str) and canonical and value != canonical:
                if os.path.realpath(value) == canonical:
                    normalized[key] = canonical
        properties['native_storage_environment'] = normalized
        return storage_records.snapshot_environment(properties, request, keys)
    candidate_recorded = saved
    if family == 'codex' and saved is None and properties.get('native_session_id'):
        adopted = storage_records.legacy_codex_environment(properties, request)
        if adopted is not None and all(not value or os.path.realpath(value) == value for value in adopted.values()):
            return {**historical, **adopted}
        candidate_recorded = adopted
    if family in ('claude', 'codex') and properties.get('native_session_id'):
        adoption = storage_adoption.discover(adapter, properties, previous, directory, ambient,
                                            _storage_terminals(previous, directory, socket_path, own_keys), recorded=candidate_recorded)
        adopted = dict(adoption.environment)
        if own_keys and adopted.get(own_keys[0]):
            # An explicit storage root does not depend on the candidate user's
            # HOME. Only adoption of its default storage must pin that HOME.
            adopted.pop('HOME', None)
        if family == 'codex':
            # The finder proved this first home's conversation. Save its canonical
            # scope now; later resumes compare these strings without re-resolving history.
            adopted = {key: os.path.realpath(value) if key in own_keys and value else value
                       for key, value in adopted.items()}
            properties['native_storage_environment'] = {**historical, **(saved or {}), **adopted}
            if isinstance(properties.get('native_environment'), dict):
                properties['native_environment'] = {**properties['native_environment'],
                    **{key: adopted[key] for key in own_keys if key in properties['native_environment'] and key in adopted}}
            if isinstance(properties.get('native_service_identity'), dict):
                identity = properties['native_service_identity']
                properties['native_service_identity'] = {**identity, 'scope': {
                    key: adopted.get(key, value) for key, value in identity.get('scope', {}).items()}}
        if adopted.get('HOME'):
            environment['HOME'] = adopted['HOME']
        notices.append(adoption)
        return {**{key: value for key, value in {**historical, **(saved or {})}.items() if key not in own_keys},
                **{key: adopted[key] for key in own_keys if key in adopted},
                **({'HOME': adopted['HOME']} if adopted.get('HOME') else {})}
    return {**historical, **{key: environment.get(key) for key in own_keys}}


def _same_directory(recorded, value):
    """Whether a recorded storage path and a setting reach one directory, so keeping one ignores nothing."""
    if recorded == value:
        return True
    if not (isinstance(recorded, str) and isinstance(value, str) and os.path.isabs(recorded) and os.path.isabs(value)):
        return False
    try:
        return os.path.realpath(recorded) == os.path.realpath(value)
    except (OSError, ValueError):
        return False


def _storage_command(command, storage):
    """The runner must not inherit a different home from its tmux server."""
    environment = {key: value for key, value in command.environment.items() if key not in storage}
    environment.update({key: value for key, value in storage.items() if value is not None})
    unset = tuple(key for key in command.unset_env if key not in storage)
    unset += tuple(key for key, value in storage.items() if value is None)
    return replace(command, environment=environment, unset_env=unset,
                   fallback=_storage_command(command.fallback, storage) if command.fallback else None)


def _command_environment(command, common):
    """One mode's own environment under core's identity and storage."""
    service = command.shared_service.environment if command.shared_service else {}
    return {**command.environment, **service, **common}


def _serialize_fallback(fallback, common):
    """Serialize a fallback CommandSpec for request.json without raw launch_files payload bytes."""
    if fallback is None:
        return None
    data = asdict(replace(fallback, plugin_proof_problems=dict(fallback.plugin_proof_problems),
                          fallback=None))
    data.pop('launch_files', None)
    for key in ('proved_plugins', 'plugin_proof_problems', 'fallback_refusal', 'startup_failure', 'weakened_limits'):
        if not data[key]:
            data.pop(key)
    data['launch_file_names'] = list((fallback.launch_files or {}).keys())
    data['env'] = _command_environment(fallback, common)
    if fallback.fallback is not None:
        data['fallback'] = _serialize_fallback(fallback.fallback, common)
    return data


def _request(argv, env, command, endpoint, resume_message_id, *, family=None):
    """What the pane runner reads before it starts the native process."""
    from ..plugins.loader import safe_mode
    return {"argv": argv, "env": _command_environment(command, env), "unset_env": list(command.unset_env),
            "control_endpoint": endpoint,
            "shared_service": bool(command.shared_service),
            "attachment": asdict(command.attachment) if command.attachment else None,
            "mouse": bool(command.mouse or (command.attachment and command.attachment.mouse)),
            "native_mode": command.native_mode,
            **({'plugins_off': True} if safe_mode() else {}),
            **({'harness_family': family} if family is not None else {}),
            "fallback": _serialize_fallback(command.fallback, env),
            **({'proved_plugins': list(command.proved_plugins)} if command.proved_plugins else {}),
            **({'plugin_proof_problems': dict(command.plugin_proof_problems)} if command.plugin_proof_problems else {}),
            **({'fallback_refusal': command.fallback_refusal} if command.fallback_refusal else {}),
            **({'startup_failure': dict(command.startup_failure)} if command.startup_failure else {}),
            **({'weakened_limits': [asdict(item) for item in command.weakened_limits]} if command.weakened_limits else {}),
            "startup_retry": asdict(command.startup_retry) if command.startup_retry else None,
            "resume_message_id": resume_message_id,
            "cleanup_files": list(command.cleanup_files),
            "shell_callback": bool(command.shell_callback),
            "runner_listen": bool(command.runner_listen),
            "rpc_proxy": asdict(command.rpc_proxy) if command.rpc_proxy else None}


def launch_result(root, agent_dir):
    properties, facts = retry_missing(lambda: read(agent_dir / 'properties.json')), runtime(agent_dir)
    plugins = facts.get('plugins')
    problems = plugins.get('problems') if isinstance(plugins, dict) else None
    notices = display.notice_lines(facts.get('launch_notices'), problems,
                                   display.weakened_limit_lines(facts.get('weakened_limits')))
    return {**properties, 'universe': str(root), 'runtime': facts,
            'session': asdict(SessionHandle.from_records(properties, facts, agent_dir)),
            **({'notices': notices} if notices else {})}


def _event(agent_dir, kind, launch=None, data=None, properties=None):
    """Record an event for plugins that subscribe to it; best effort, never raises."""
    try:
        if kind in ('agent.launched', 'agent.exited', 'agent.killed'):
            from . import prompt_events
            if prompt_events.publish_ordered(agent_dir, kind, launch, data,
                                             close_scope={'previous': kind == 'agent.launched'}):
                return
        from ..plugins import events
        events.for_agent(agent_dir, kind, launch, data, properties)
    except Exception:
        pass


def _launched(root, agent_dir, launch_id, command, mode, properties):
    """agent.launched: how it launched and which plugins it loaded. Never fails the launch."""
    try:
        loaded = plugins_record(root, command)["plugins"]
        _event(agent_dir, "agent.launched", launch_id, {
            "mode": mode, "native_mode": (command.native_mode or {}).get("mode"),
            "plugins": sorted(name for name, entry in loaded.items()
                              if isinstance(entry, dict) and entry.get("state") == "loaded")}, properties)
    except Exception:
        pass


def launch_ready(adapter, properties, facts, agent_dir, request, live, *, include_delivery=True):
    """Whether a launch is ready: no launch error, no lost relay and no startup prompt on its screen, running with
    its process in a live pane,
    past its startup check, attached as its adapter requires (the bridge registered, the binding validated)
    and, with `include_delivery`, its startup messages delivered. wait_ready and the agent.ready event use
    this one predicate; wait_ready checks the first two itself first, to say why."""
    if ((facts.get('native_startup_observation') or {}).get('state') == 'pending'
            or facts.get('reason') or (facts.get('native_relay') or {}).get('state') == 'lost'):
        return False
    if facts.get('startup_prompt') and not facts.get('native_bridge'):
        return False  # its screen waits for the person: the session hasn't started, whatever else is ready
    running = (facts.get('state') == 'running' and bool(facts.get('pid')) and live == 'alive'
               and facts.get('startup_checked', True))
    if not running:
        return False
    session = SessionHandle.from_records(properties, facts, agent_dir)
    if ('attachment' not in facts and 'attachment' not in request
            and request.get('rpc_proxy') and session.endpoint):
        session = replace(session, attachment=native.legacy_attachment(request.get('shared_service')))
    ready = native.attachment_ready(adapter, session)
    return ready and (not include_delivery or facts.get('startup_delivery') not in ('waiting', 'failed'))


def note_ready(root, agent_dir, launch_id):
    """Commit ready handoffs and publish an optional event for this exact launch."""
    try:
        from ..plugins import events
        from . import agent_policy
        launch = agent_dir / 'launches' / launch_id
        marker = launch / 'ready-event'
        properties, facts = retry_missing(lambda: read(agent_dir / 'properties.json')), runtime(agent_dir)
        if facts.get('launch_id') != launch_id:
            return
        event = False
        with suppress(Exception):
            event = not marker.exists() and events.admits(root, 'agent.ready')
        if not (event or properties.get('handoff_from') or properties.get('policy_notes')):
            return
        adapter = harnesses.load(root, properties['harness'])
        live = observe(properties, facts)['live']
        if not launch_ready(adapter, properties, facts, agent_dir, retry_missing(lambda: read(launch / 'request.json')), live):
            return
        if properties.get('handoff_from'):
            with suppress(OSError, ValueError, RuntimeError):
                agent_policy.finish_handoff(root, agent_dir, launch_id, ready=True, blocking=False)
        if event:
            _record_ready(agent_dir, launch_id, properties)
        agent_policy.deliver_notes(root, agent_dir, launch_id)
    except Exception:
        pass


def _record_ready(agent_dir, launch_id, properties):
    """The caller already checked readiness and subscriber interest. No native query."""
    try:
        marker = agent_dir / 'launches' / launch_id / 'ready-event'
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        _event(agent_dir, 'agent.ready', launch_id, {}, properties)
    except (OSError, ValueError):
        pass


SCREEN_WAIT_SECONDS = 10
POST_BIND_NOTICE_WAIT_SECONDS = 5


def _naming_pending(result):
    return {**result, 'notices': [*result.get('notices', []),
        'Native session naming is still pending. Check mv2 inspect for the result.']}


def _ended(facts, live):
    """Why this launch record can no longer start, or None: a launch error, a native refusal, a lost relay, a state
    other than starting or running, or a pane that is gone. A startup prompt counts only where this is None."""
    if facts.get('reason') or (facts.get('native_refusal') or {}).get('message'):
        return facts.get('reason') or facts['native_refusal']['message']
    if (facts.get('native_relay') or {}).get('state') == 'lost':
        return facts['native_relay'].get('reason') or 'The native relay was lost'
    if facts.get('state') not in ('starting', 'running') or live in ('ending', 'stopped', 'dormant'):
        return facts.get('error') or f"Launch ended before it started ({facts.get('state') if live == 'alive' else live})"
    return None


def screen_wait(root, agent_dir, launch_id, timeout=SCREEN_WAIT_SECONDS, *, wait_for_post_bind=False):
    """A launch's result once its screen shows the harness started or a prompt the person must answer first, or its
    plugin has reported, within `timeout` seconds. An adapter with a post-bind notice can use this budget to
    collect the notice before printing the launch result. Readiness stays `--wait`'s.

    Each pass checks the pane read-only (never tmux recovery) within the time left, at most CHECK_SECONDS a check: a
    pane gone or dead ends it as a launch that didn't start, and a prompt counts only from a record read after a check
    found the pane alive. Polling stops CHECK_SECONDS early, to leave the last check some time."""
    end = time.monotonic() + timeout
    polling = end - min(CHECK_SECONDS, timeout)
    while True:
        result = _current(root, agent_dir, launch_id)
        error = _ended(result['runtime'], 'alive')
        if error:
            return {**result, 'ok': False, 'ready': False, 'error': error}
        left = end - time.monotonic()
        live = _observe_within(result, result['runtime'], min(left, CHECK_SECONDS)) if left > 0 else 'unknown'
        result = _current(root, agent_dir, launch_id)  # one record: a report can land while the pane is checked
        facts = result['runtime']
        error = _ended(facts, live)
        if error:
            return {**result, 'ok': False, 'ready': False, 'error': error}
        if facts.get('startup_prompt') and not facts.get('native_bridge') and live == 'alive':
            return {**result, 'startup_prompt': facts['startup_prompt']}
        started = facts.get('startup_screen') == 'started' or facts.get('native_bridge')
        if wait_for_post_bind and (facts.get('native_mode') or {}).get('mode') != 'plain':
            relay = facts.get('native_relay') or {}
            bound = relay.get('state') == 'ready'
            if bound and relay.get('post_bind_pending') is not True:
                return result
            if time.monotonic() >= polling:
                return _naming_pending(result) if bound else result
        elif wait_for_post_bind or started or time.monotonic() >= polling:
            return result
        time.sleep(min(.1, max(0, polling - time.monotonic())))


CHECK_SECONDS = .5


def _current(root, agent_dir, launch_id):
    """The launch's whole result, runtime and session from one read; ValueError when another launch replaced it."""
    result = launch_result(root, agent_dir)
    if result['runtime'].get('launch_id') != launch_id:
        raise ValueError('Launch changed while waiting; refusing to follow a replacement')
    return result


def _observe_within(result, facts, seconds):
    """The pane's liveness from a read-only check (no tmux recovery), or 'unknown' when it doesn't answer within
    `seconds`. A check left running when the wait moves on is one tmux query that changes nothing."""
    socket = (facts.get('tmux') or {}).get('socket')
    if not socket:
        return observe(result, facts)['live']  # no pane recorded: decided from the record alone
    snapshot = _read_only_snapshot(socket, facts, seconds)
    return 'unknown' if snapshot is None else observe(result, facts, {socket: snapshot})['live']


_snapshots = {}  # socket -> (thread, answer, scope) of the newest read-only check
_snapshots_lock = __import__('threading').Lock()


def _read_only_snapshot(socket, facts, seconds):
    """One read-only check of a tmux server at a time, within `seconds`: a later pass waits on one still running
    rather than start another, so an unanswering server holds at most one query, however many passes the wait makes.
    Its answer counts only for the launch and pane it was asked for: one running for another (an earlier launch on the
    same server, asked before this pane existed) is waited on and never used, and this launch then asks for itself."""
    import threading
    scope = (facts.get('launch_id'), (facts.get('tmux') or {}).get('pane'))
    end = time.monotonic() + max(0, seconds)
    while True:
        with _snapshots_lock:
            running = _snapshots.get(socket)
            if running is None or not running[0].is_alive():
                answer = {}

                def check():
                    try:
                        answer['snapshot'] = Tmux(socket).snapshot(facts=facts, read_only=True)
                    except Exception:
                        pass  # an unanswered check proves nothing
                running = (threading.Thread(target=check, name='screen-wait-liveness', daemon=True), answer, scope)
                _snapshots[socket] = running
                running[0].start()
        running[0].join(max(0, end - time.monotonic()))
        if running[2] == scope:
            return running[1].get('snapshot')
        if running[0].is_alive() or time.monotonic() >= end:
            return None  # another launch's check still holds the server: unknown here


def wait_ready(root, agent_dir, launch_id, adapter, timeout, *, include_delivery=True, settle_on_timeout=True,
               stop_at_prompt=True, wait_for_notices=False):
    """Observe one launch without holding the lock needed by native binding."""
    request = retry_missing(lambda: read(agent_dir / 'launches' / launch_id / 'request.json'))
    deadline = time.monotonic() + timeout
    exit_deadline = None
    screen_deadline = None
    screen_expired = False
    caller_unverified = False
    while True:
        result = launch_result(root, agent_dir)
        facts = result['runtime']
        if facts.get('launch_id') != launch_id:
            raise ValueError('Launch changed while waiting; refusing to follow a replacement')
        if facts.get('reason'):
            return {**result, 'ok': False, 'ready': False, 'error': facts['reason']}
        if (facts.get('native_relay') or {}).get('state') == 'lost':
            return {**result, 'ok': False, 'ready': False, 'error': facts['native_relay']['reason']}
        if (facts.get('native_startup_observation') or {}).get('state') == 'pending':
            from . import refusal
            if screen_deadline is None:
                screen_deadline = refusal.startup_deadline(facts)
            if not screen_expired and time.monotonic() >= screen_deadline and not facts.get('startup_prompt'):
                # A prompt on screen keeps the observer watching; the start that ends it settles startup.
                screen_expired = True
                refusal.settle_startup(agent_dir, launch_id, 'unverified')
                continue  # Re-read refusal/generation/state after atomic settlement.
        live = observe(result, facts)['live']
        if (stop_at_prompt and facts.get('startup_prompt') and live == 'alive'
                and facts.get('state') in ('starting', 'running')):
            # It started and waits for the person: not ready (even a launch with nothing more to wait for), not failed.
            # The prompt as it is now: a report can retire it while liveness is checked.
            fresh = launch_result(root, agent_dir)  # one record, runtime and session
            current = fresh['runtime']
            if (current.get('launch_id') == launch_id and current.get('startup_prompt') and not current.get('native_bridge')
                    and _ended(current, live) is None):
                return {**fresh, 'ok': True, 'ready': False, 'startup_prompt': current['startup_prompt']}
            continue  # re-read from the top: its failure checks see what ended it
        # A caller deadline changes only this answer. The runner keeps its own
        # observation/retry window, and a re-read catches a refusal or retry claim.
        unverified = (caller_unverified and (facts.get('native_startup_observation') or {}).get('state') == 'pending'
                      and (facts.get('attachment') or {}).get('readiness') == 'process')
        ready_facts = {**facts, 'native_startup_observation': None} if unverified else facts
        if launch_ready(adapter, result, ready_facts, agent_dir, request, live, include_delivery=include_delivery):
            if wait_for_notices and (facts.get('native_relay') or {}).get('post_bind_pending') is True:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(.05, remaining))
                    continue
                result = _naming_pending(result)
            if screen_expired and launch_ready(adapter, result, facts, agent_dir, request, live):
                try:
                    from ..plugins import events
                    if events.admits(root, 'agent.ready'):
                        _record_ready(agent_dir, launch_id, result)
                except Exception:
                    pass  # Optional events never hold up readiness.
            if unverified or (facts.get('native_startup_observation') or {}).get('state') == 'unverified':
                result = {**result, 'notices': [*result.get('notices', []),
                    'Startup could not be confirmed from the native screen; continuing with process readiness.']}
            return {**result, 'ok': True, 'ready': True}
        error = None
        if facts.get('state') == 'failed' or live in ('ending', 'stopped', 'dormant'):
            error = facts.get('error') or f'Launch ended before becoming ready ({live})'
        elif facts.get('state') == 'starting' and facts.get('error'):
            error = facts['error']
        elif include_delivery and facts.get('startup_delivery') == 'failed':
            error = facts.get('delivery_error') or 'Startup delivery failed; inspect the launch and saved messages'
        if error:
            if facts.get('state') in ('starting', 'running') and live in ('stopped', 'dormant'):
                # observe() can finish after the runner writes its exit record,
                # leaving this iteration with stale runtime facts. Allow its
                # diagnostic to settle, but never wait indefinitely for a dead
                # runner or exceed the caller's readiness deadline.
                if exit_deadline is None:
                    exit_deadline = min(deadline, time.monotonic() + .5)
                remaining = exit_deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(.05, remaining))
                    continue
            return {**result, 'ok': False, 'ready': False, 'error': error}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if (settle_on_timeout and not caller_unverified and not screen_expired
                    and (facts.get('native_startup_observation') or {}).get('state') == 'pending'
                    and (facts.get('attachment') or {}).get('readiness') == 'process'
                    and launch_ready(adapter, result, {**facts, 'native_startup_observation': None},
                                     agent_dir, request, live, include_delivery=include_delivery)):
                caller_unverified = True
                continue  # Re-read without settling the runner's observation.
            return {**result, 'ok': False, 'ready': False, 'timed_out': True,
                    'error': f'Timed out after {timeout:g}s waiting for launch readiness; '
                             'the launch was not stopped. Inspect its runtime or terminal before retrying.'}
        time.sleep(min(.05, remaining))


def terminal_action(root, reference, action):
    if action in ('stop', 'kill'):
        return kill(root, reference)
    agent_dir = directory(root, reference)
    facts = runtime(agent_dir)
    if action == 'inspect' and facts.get('reason'):
        return facts['reason']
    backend, pane = owned(read(agent_dir / "properties.json"), facts,
                          states=('alive', 'stopped') if action == 'inspect' else ('alive',))
    if action == "inspect":
        return backend.run("capture-pane", "-p", "-S", "-100", "-t", pane)
    return backend, pane


@contextmanager
def _stop_target(agent_dir, reference, initial, initial_observation):
    """Wait without the launch lock, then yield the same owned launch under it."""
    waiting_for = deadline = None
    while True:
        with lock(agent_dir / '.launch.lock'):
            previous = runtime(agent_dir)
            if waiting_for is not None and previous.get('launch_id') != waiting_for:
                raise ValueError('Outdated launch; refusing to kill a replacement')
            facts = agents.interrupted_preparation(previous, agent_dir)
            if facts is not previous and facts.get('state') != 'failed':
                raise records.RecordError(agent_dir / 'runtime.json',
                    f'preparation record has native startup evidence; repair or remove this damaged runtime record, '
                    f'then run mv2 kill {reference} to discover its tagged terminal')
            if facts is not previous:
                update_runtime(agent_dir, facts['launch_id'], state='failed', preparing=False,
                               error=facts['error'], reason=facts['reason'])
                facts = runtime(agent_dir)
            if not facts:
                raise records.RecordError(agent_dir / 'runtime.json',
                    'disappeared during stop; retry to discover the tagged terminal')
            properties = read(agent_dir / 'properties.json')
            observation = initial_observation if waiting_for is None and facts == initial else None
            if error := missing_runtime.damage(agent_dir, facts):
                raise error  # Changed after the outer recovery check; retry with these facts.
            observation = observation or observe(properties, facts)
            if error := missing_runtime.mismatch(agent_dir, facts, observation):
                raise error  # Recovery must recheck positive identity under its own lock.
            live = observation['live']
            backend, pane = (None, None) if live == 'dormant' else owned(
                properties, facts, states=('alive', 'ending', 'stopped'))
            if live not in ('alive', 'ending') or facts.get('pid') is not None or facts.get('child_start_claimed') is False:
                yield facts, properties, live, backend, pane
                return
            if deadline is None:
                waiting_for = facts['launch_id']
                deadline = time.monotonic() + STOP_REGISTRATION_TIMEOUT
            elif time.monotonic() >= deadline:
                raise ValueError('Native process has not registered yet. Retry the stop after startup.')
        while (remaining := deadline - time.monotonic()) > 0:
            latest = runtime(agent_dir)
            if latest.get('launch_id') != waiting_for or latest.get('pid') is not None or 'exit_code' in latest:
                break
            time.sleep(min(.05, remaining))


def kill(root, reference, *, attachment_only=False):
    """End native work, await its process exit, then remove the owned wrapper."""
    effects.require('stop', reference)
    agent_dir = directory(root, reference, allow_damaged=True)
    if agents.properties_missing(agent_dir):
        return missing_runtime.kill(root, agent_dir, attachment_only=attachment_only)
    records.properties(agent_dir / 'properties.json')
    initial, malformed = missing_runtime.recovery_snapshot(agent_dir)
    initial_observation = None
    damaged = malformed is not None or missing_runtime.damage(agent_dir, initial)
    if not damaged and exists_replaced(agent_dir / 'runtime.json'):
        initial_observation = observe(records.properties(agent_dir / 'properties.json'), initial)
        damaged = missing_runtime.mismatch(agent_dir, initial, initial_observation)
    if not exists_replaced(agent_dir / 'runtime.json') or damaged:
        recovered = missing_runtime.kill(root, agent_dir, attachment_only=attachment_only)
        if recovered is not None:
            return recovered
        initial_observation = None  # Recovery found it healthy; the earlier pane snapshot is stale.
    with _stop_target(agent_dir, reference, initial, initial_observation) as (facts, properties, live, backend, pane):
        launch_id = facts['launch_id']
        before_child = facts.get('pid') is None and facts.get('child_start_claimed') is False
        if (facts.get('auto_recovery') or {}).get('state') in ('checking', 'restarting', 'resuming'):
            update_runtime(agent_dir, launch_id, auto_recovery={**facts['auto_recovery'],
                           'state': 'cancelled', 'reason': 'Automatic reconnect cancelled by explicit stop'})
        # Older launches may have inherited remain-on-exit=off.
        if backend is not None:
            backend.run('set-option', '-p', '-t', pane, 'remain-on-exit', 'on')
        stop_at = now()
        previous_status = None

        def begin_stop(current):
            nonlocal previous_status
            previous_status = current.get('status')
            changes = {'state': 'ending', 'ending_at': stop_at}
            # Keep the observed wait until the exit is proven. Cancellation
            # can fail, and a live prompt must still be available in that case.
            if current.get('status') != 'waiting':
                changes['status'] = 'unknown'
            return changes

        agents.mutate_runtime(agent_dir, launch_id, begin_stop)
        try:
            if attachment_only:
                attachment = facts.get('attachment')
                service_owned = isinstance(attachment, dict) and attachment.get('work_owner') == 'service'
                reason = ('Only this terminal attachment was closed; conversation work was not cancelled'
                          if service_owned else
                          'Terminal process closed; this also ends work owned by that process. '
                          'No separate native cancellation was requested')
                cancellation = NativeResult('ok', reason)
            else:
                cancellation = native.stop(root, reference)
            if attachment_only:
                startup = mailbox.end_startup_messages(agent_dir, launch_id,
                    'Terminal attachment closed before delivery; saved for explicit retry')
                cancellation = replace(cancellation, value=startup)
        except Exception as error:
            if live not in ('stopped', 'dormant') and not before_child:
                def cancel_stop(current):
                    if current.get('state') != 'ending':
                        return None  # The runner may already have recorded its exit.
                    changes = {'state': facts.get('state', 'running'), 'ending_at': facts.get('ending_at'),
                               'error': f'Native cancellation failed; remaining terminal retained: {error}'}
                    deferred = current.get('deferred_stop_status')
                    if deferred in ('working', 'idle'):
                        changes['status'] = deferred
                    return changes

                agents.mutate_runtime(agent_dir, launch_id, cancel_stop)
                raise
            # A dead child has no terminal connection to preserve. Removing its
            # owned wrapper must not depend on an unreachable shared service.
            startup = mailbox.end_startup_messages(agent_dir, launch_id, 'Agent stopped before startup delivery')
            cancellation = NativeResult('unknown',
                f'Native cancellation unconfirmed: {error}. Retry stop when the native service is reachable.',
                startup)
        update_runtime(agent_dir, launch_id, native_cancellation=cancellation.to_dict() if cancellation else None)

    # The runner's relay can be binding under .launch.lock during startup or
    # shutdown. Never hold that lock while waiting for the child/runner to exit.
    def current():
        latest = runtime(agent_dir)
        if latest.get('launch_id') != launch_id:
            raise ValueError('Outdated launch; refusing to kill a replacement')
        return latest

    def signal_child(signum):
        target = {'runner': True} if before_child else {}
        try:
            backend.signal_child(properties, current(), signum, **target)
        except ChildInspectionTimeout:
            # Retry the whole ownership check, including the launch and pane.
            backend.signal_child(properties, current(), signum, **target)

    unknown_exit = ('Native exit not confirmed: process state unknown; terminal retained. '
                    f"Run mv2 kill {properties.get('name') or agent_dir.name} again")

    def wait_for_exit(timeout):
        deadline = time.monotonic() + timeout
        while True:
            latest = current()
            live = observe(properties, latest)['live']
            if live in ('stopped', 'dormant'):
                return
            if time.monotonic() >= deadline:
                if live == 'unknown':
                    raise RuntimeError(unknown_exit)
                raise TimeoutError('Native process has not exited; terminal retained')
            time.sleep(.05)

    try:
        if observe(properties, current())['live'] in ('alive', 'ending'):
            signal_child(signal.SIGTERM)
            try:
                wait_for_exit(PRE_CHILD_STOP_GRACE if before_child else STOP_GRACE)
            except TimeoutError:
                signal_child(signal.SIGKILL)
                wait_for_exit(KILL_GRACE)
        attachments.wait(agent_dir, launch_id, TEARDOWN_TIMEOUT)
        with lock(agent_dir / '.launch.lock'):
            latest = current()
            if closing := attachments.problem(agent_dir, latest):
                raise RuntimeError(closing)
            live = observe(properties, latest)['live']
            if live == 'stopped':
                backend, pane = owned(properties, latest, states=('stopped',))
                update_runtime(agent_dir, launch_id, state='stopped', status='unknown', stopped_at=now())
                backend.run('kill-pane', '-t', pane)
            elif live != 'dormant':
                raise RuntimeError(unknown_exit if live == 'unknown' else
                                   f'Native exit not confirmed ({live}); terminal retained')
            request = storage_records.launch_request(agent_dir, latest)
            held, environment = request.get('private_file'), request.get('env')
            if (isinstance(held, dict) and isinstance(held.get('family'), str) and held.get('file') is not None
                    and isinstance(environment, dict) and environment.get('MV2_AGENT_ID') == agent_dir.name
                    and environment.get('MV2_LAUNCH_ID') == launch_id):
                with suppress(ValueError):
                    run_root = paths.recorded_directory(latest.get('run_directory'))
                    if environment.get('MV2_RUN_DIR') == str(run_root):
                        private_files.remove(run_root, held['family'], launch_id, file_identity=held['file'])
            if before_child:
                wake_id = request.get('resume_message_id')
                if isinstance(wake_id, str):
                    mailbox.finish_wake(agent_dir, launch_id, wake_id, False, 'Agent stopped before native startup')
            update_runtime(agent_dir, launch_id, state='dormant', status='unknown', dormant_at=now(),
                           error=cancellation.reason if cancellation and cancellation.state != 'ok' else None,
                           native_cancellation=cancellation.to_dict() if cancellation else None)
        _event(agent_dir, "agent.killed", launch_id,
               {"native_cancellation": cancellation.state if cancellation else "ok"}, properties)
        # Receipt IDs remain internal; callers need counts and the native result.
        details = (cancellation.value or {}) if cancellation else {}
        return {'id': agent_dir.name, 'state': 'dormant', 'native_cancellation': {
            'state': cancellation.state if cancellation else 'ok',
            'reason': cancellation.reason if cancellation else '',
            **{key: value for key, value in details.items() if key != 'cancelled_message_ids'}}}
    except ChildInspectionTimeout as error:
        name = quote(properties.get('name') or agent_dir.name)
        retry = f'mv2 stop {name}' + (' --attachment-only' if attachment_only else '')
        problem = f'{error}. Run {retry} again to finish stopping the agent'

        def record_incomplete_stop(latest):
            if latest.get('state') != 'ending' or latest.get('ending_at') != stop_at or 'exit_code' in latest:
                return None  # The runner finished or a newer stop took over.
            changes = {'error': f'Kill incomplete: {problem}'}
            if before_child:
                return changes  # Startup input was settled. Keep the Popen fence.
            state = facts.get('state', 'running')
            if state == 'ending':
                # A retry may start from an earlier incomplete stop.
                state = 'starting' if latest.get('pid') is None or latest.get('startup_checked') is False else 'running'
            changes.update(state=state, ending_at=None)
            if latest.get('deferred_stop_status') in ('idle', 'working'):
                changes['status'] = latest['deferred_stop_status']
            elif latest.get('status') == 'unknown' and previous_status is not None:
                changes['status'] = previous_status
            return changes

        with lock(agent_dir / '.launch.lock'):
            current()
            agents.mutate_runtime(agent_dir, launch_id, record_incomplete_stop)
        raise RuntimeError(problem) from None
    except Exception as error:
        latest = runtime(agent_dir)
        if latest.get('launch_id') == launch_id and latest.get('ending_at') == stop_at:
            update_runtime(agent_dir, launch_id, error=f'Kill incomplete: {error}')
        raise
