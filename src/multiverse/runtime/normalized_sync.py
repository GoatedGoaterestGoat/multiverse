"""Background normalized-transcript catch-up lane for the plugin host.

Runs outside every status/report path in its own supervisor thread with one low-priority
worker process for the whole universe tree. Polls agents on POLL_SECONDS (never touching
`projection_wake`'s FIFO), syncs only when an agent is not in a turn and its native session
or status_changed_at/stopped_at changed (so periodic recovery_snapshot rewrites stay idle),
caches harnesses without normalize_incremental so no worker starts for them, keeps escalated
slice budgets that succeeded, rechecks fresh turn ends once after SETTLE_SECONDS, backs off
on failures with deduplicated logging, and exits the worker as soon as nothing is left to do.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time
from typing import Any

from .. import universe as universes
from ..harnesses.types import SessionHandle
from ..plugins import events, loader
from ..plugins.agent_files import AgentGone
from ..universe import agents, records
from . import native, normalized_store, transcripts

POLL_SECONDS = 2.0
SLICE_SECONDS = 2.0
COLD_SLICE_SECONDS = 60.0
SLICE_TIMEOUT_MAX = 60.0
KILL_GRACE_SECONDS = 3.0
SLICE_MAX_ROWS = 1024
SETTLE_SECONDS = 6.0
BUSY_RETRY_SECONDS = 5.0
BUSY_BACKOFF_AFTER = 3
BUSY_RETRY_MAX = 300.0
ERROR_BACKOFF_MIN = 30.0
ERROR_BACKOFF_MAX = 3600.0
_SELECT_TICK = 0.025


def _end_worker(process: subprocess.Popen | None) -> None:
    if process is None:
        return
    try:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=1.0)
    except ProcessLookupError:
        process.wait()
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        process.wait()
    finally:
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _default_slice_seconds(directory: Path) -> float:
    """Use a cold budget before an agent has a stored normalized index, and SLICE_SECONDS after."""
    try:
        if not (directory / normalized_store.STORE_DIR / 'conversations.json').exists():
            return max(SLICE_SECONDS, COLD_SLICE_SECONDS)
    except OSError:
        pass
    return SLICE_SECONDS


def _reply_timeout(slice_seconds: float | None = None) -> float:
    budget = SLICE_SECONDS if slice_seconds is None else slice_seconds
    return budget + KILL_GRACE_SECONDS


def _stamp_mtime(stamp: Any) -> float | None:
    """Return runtime.json's mtime (wall seconds) from `agents.runtime_status_stamp`, or None."""
    if isinstance(stamp, tuple) and stamp and isinstance(stamp[0], tuple) and len(stamp[0]) >= 4:
        mtime_ns = stamp[0][3]
        if isinstance(mtime_ns, (int, float)):
            return float(mtime_ns) / 1e9
    return None


def _parse_iso_wall(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _run_slice_on_worker(
    root: Path,
    process: subprocess.Popen | None,
    scope: Path,
    directory: Path,
    stopping,
    *,
    slice_seconds: float | None = None,
) -> tuple[subprocess.Popen | None, str, str]:
    """Send one (scope, agent_name[, slice_seconds]) slice to the worker and return (process, code, detail)."""
    if stopping.is_set():
        _end_worker(process)
        return None, 's', ''
    budget = SLICE_SECONDS if slice_seconds is None else slice_seconds
    worker_exited = False
    try:
        if process is None or process.poll() is not None:
            _end_worker(process)
            command = loader.module_command('multiverse.plugins.host', '--normalized-sync', str(root))
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        request = json.dumps([str(scope), directory.name, budget]).encode('utf-8') + b'\n'
        process.stdin.write(request)
        process.stdin.flush()
        deadline = time.monotonic() + _reply_timeout(budget)
        buf = b''
        fd = process.stdout.fileno()
        while not stopping.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ready, _, _ = select.select([fd], [], [], min(_SELECT_TICK, remaining))
            if not ready:
                continue
            chunk = os.read(fd, 256)
            if not chunk:
                worker_exited = True
                break
            buf += chunk
            nl = buf.find(b'\n')
            if nl >= 0:
                line = buf[:nl].decode('ascii', errors='replace')
                if line in ('d', 'm', 'b', 'u'):
                    return process, line, ''
                if line.startswith('e:'):
                    return process, 'e', line[2:] or 'Error'
                return process, 'e', 'ProtocolError'
    except OSError as error:
        _end_worker(process)
        return None, 'e', type(error).__name__
    _end_worker(process)
    if stopping.is_set():
        return None, 's', ''
    if worker_exited:
        return None, 'e', 'WorkerExited'
    return None, 'e', 'TimeoutError'


def run_loop(root: Path, stopping, log) -> None:
    """Supervisor thread: poll on POLL_SECONDS, sync idle changed agents round-robin, exit worker when idle."""
    root = Path(root).resolve()
    stat_cache: dict[Path, tuple[Any, Any]] = {}  # dir -> (stat_stamp, info_or_None)
    done_keys: dict[Path, Any] = {}  # dir -> last completed sync_key
    recheck_at: dict[Path, tuple[float, Any]] = {}  # dir -> (due_mono, sync_key) for one post-turn settle pass
    rechecked_keys: dict[Path, Any] = {}  # dir -> sync_key that already scheduled its one settle recheck
    backoff: dict[Path, tuple[float, float, str | None, Any]] = {}  # dir -> (next_try, delay, logged_kind, sync_key)
    busy_streak: dict[Path, int] = {}  # dir -> consecutive 'b' replies
    logged_kinds: dict[Path, str] = {}  # dir -> failure already logged; a new turn retries but doesn't log it again
    slice_budgets: dict[Path, float] = {}  # dir -> working slice budget (retained once escalated)
    unsupported_harnesses: set[tuple[Path, str]] = set()  # (scope, harness_name) with no normalize_incremental
    scan_errors: dict[str, str] = {}  # target -> last logged scan error class
    queue: deque[tuple[Path, Path, Any, str, float | None]] = deque()
    queued: set[Path] = set()
    worker: subprocess.Popen | None = None
    next_scan = 0.0

    def _log_scan_error(target: str, error: Exception) -> None:
        kind = type(error).__name__
        if scan_errors.get(target) != kind:
            scan_errors[target] = kind
            try:
                log(root, f'normalized sync scan for {target} failed ({kind})')
            except Exception:
                pass

    def _clear_scan_error(target: str) -> None:
        scan_errors.pop(target, None)

    def _keep_working_budget(directory: Path, budget: float, started_mono: float) -> None:
        if directory not in slice_budgets:
            elapsed = time.monotonic() - started_mono
            slice_budgets[directory] = (
                SLICE_SECONDS if elapsed < SLICE_SECONDS
                else min(SLICE_TIMEOUT_MAX, max(SLICE_SECONDS * 2.0, elapsed * 2.0))
            )
        else:
            slice_budgets[directory] = budget

    try:
        while not stopping.is_set():
            now_mono = time.monotonic()
            if now_mono >= next_scan:
                next_scan = now_mono + POLL_SECONDS
                seen_dirs: set[Path] = set()
                tree_ok = True
                try:
                    scopes = tuple(universes.tree(root))
                    _clear_scan_error(str(root))
                except Exception as error:
                    _log_scan_error(str(root), error)
                    scopes = ()
                    tree_ok = False

                for scope in scopes:
                    if stopping.is_set():
                        return
                    try:
                        record_paths = tuple(agents.record_paths(scope))
                        _clear_scan_error(str(scope))
                    except Exception as error:
                        _log_scan_error(str(scope), error)
                        tree_ok = False
                        continue
                    for record in record_paths:
                        if stopping.is_set():
                            return
                        directory = record.parent
                        try:
                            if directory.is_symlink():
                                continue
                            stat_stamp = agents.runtime_status_stamp(directory)
                            if stat_stamp is None:
                                _clear_scan_error(directory.name)
                                continue
                            cached = stat_cache.get(directory)
                            if cached is not None and cached[0] == stat_stamp:
                                info = cached[1]
                            else:
                                props = records.properties(directory / 'properties.json')
                                facts = records.runtime(directory / 'runtime.json')
                                harness_name = props.get('harness')
                                native_id = props.get('native_session_id')
                                if not (isinstance(harness_name, str) and harness_name
                                        and isinstance(native_id, str) and native_id):
                                    info = None
                                else:
                                    state = facts.get('state')
                                    status = facts.get('status')
                                    in_turn = (
                                        state == 'running'
                                        and (facts.get('in_turn') is True or status == 'working')
                                    )
                                    status_changed_at = facts.get('status_changed_at')
                                    stopped_at = facts.get('stopped_at')
                                    sync_key = (harness_name, native_id, status_changed_at, stopped_at, state, status)
                                    event_wall = (
                                        _parse_iso_wall(stopped_at)
                                        or _parse_iso_wall(status_changed_at)
                                        or _stamp_mtime(stat_stamp)
                                    )
                                    info = (sync_key, harness_name, in_turn, event_wall)
                                stat_cache[directory] = (stat_stamp, info)
                            _clear_scan_error(directory.name)
                        except Exception as error:
                            _log_scan_error(directory.name, error)
                            continue
                        seen_dirs.add(directory)
                        if directory in queued or info is None:
                            continue
                        sync_key, harness_name, in_turn, event_wall = info
                        if (scope, harness_name) in unsupported_harnesses:
                            continue
                        if in_turn:
                            continue
                        if sync_key == done_keys.get(directory):
                            continue
                        recheck = recheck_at.get(directory)
                        if recheck is not None:
                            due, recheck_key = recheck
                            if sync_key == recheck_key and now_mono < due:
                                continue
                            recheck_at.pop(directory, None)
                        wait_info = backoff.get(directory)
                        if wait_info is not None:
                            if wait_info[3] != sync_key:
                                # A finished turn or conversation switch clears busy/error backoff immediately.
                                backoff.pop(directory, None)
                                busy_streak.pop(directory, None)
                            elif now_mono < wait_info[0]:
                                continue
                        queue.append((scope, directory, sync_key, harness_name, event_wall))
                        queued.add(directory)

                # Prune vanished agents only after a clean full-tree scan.
                if tree_ok:
                    for cache in (stat_cache, done_keys, recheck_at, rechecked_keys, backoff, busy_streak, logged_kinds,
                                  slice_budgets):
                        for stale in set(cache) - seen_dirs:
                            cache.pop(stale, None)

            if not queue:
                if worker is not None:
                    _end_worker(worker)
                    worker = None
                sleep_for = min(POLL_SECONDS, max(0.0, next_scan - time.monotonic()))
                if sleep_for > 0:
                    stopping.wait(sleep_for)
                continue

            scope, directory, sync_key, harness_name, event_wall = queue.popleft()
            queued.discard(directory)
            if stopping.is_set():
                return
            slice_started_wall = time.time()
            slice_started_mono = time.monotonic()
            budget = slice_budgets.get(directory)
            if budget is None:
                budget = _default_slice_seconds(directory)
            try:
                worker, code, detail = _run_slice_on_worker(
                    root, worker, scope, directory, stopping, slice_seconds=budget,
                )
            except Exception as error:
                _end_worker(worker)
                worker, code, detail = None, 'e', type(error).__name__
            if code == 's':
                return
            if code == 'u':
                # Harness has no normalize_incremental: remember so no worker starts for it again.
                unsupported_harnesses.add((scope, harness_name))
                done_keys[directory] = sync_key
                backoff.pop(directory, None)
                busy_streak.pop(directory, None)
                logged_kinds.pop(directory, None)
                recheck_at.pop(directory, None)
                rechecked_keys.pop(directory, None)
            elif code == 'd':
                _keep_working_budget(directory, budget, slice_started_mono)
                backoff.pop(directory, None)
                busy_streak.pop(directory, None)
                logged_kinds.pop(directory, None)
                age = (slice_started_wall - event_wall) if event_wall is not None else SETTLE_SECONDS
                if age >= SETTLE_SECONDS or rechecked_keys.get(directory) == sync_key:
                    done_keys[directory] = sync_key
                    recheck_at.pop(directory, None)
                else:
                    # Turn ended recently: recheck once after SETTLE_SECONDS so post-turn-end
                    # TurnsStored rows (which do not touch runtime.json) are caught.
                    rechecked_keys[directory] = sync_key
                    settle_wait = min(SETTLE_SECONDS, max(0.0, SETTLE_SECONDS - max(0.0, age)))
                    recheck_at[directory] = (time.monotonic() + settle_wait, sync_key)
            elif code == 'm':
                # Made progress with more batches left: keep working budget and rotate to back of queue.
                _keep_working_budget(directory, budget, slice_started_mono)
                backoff.pop(directory, None)
                busy_streak.pop(directory, None)
                logged_kinds.pop(directory, None)
                recheck_at.pop(directory, None)
                if directory not in queued:
                    queue.append((scope, directory, sync_key, harness_name, event_wall))
                    queued.add(directory)
            elif code == 'b':
                # Short lock contention retries quickly; repeated 'b' replies back off exponentially up to BUSY_RETRY_MAX.
                prev = backoff.get(directory)
                same_key = prev is not None and prev[3] == sync_key
                streak = (busy_streak.get(directory, 0) if same_key else 0) + 1
                busy_streak[directory] = streak
                if streak <= BUSY_BACKOFF_AFTER:
                    busy_wait = BUSY_RETRY_SECONDS
                else:
                    shift = min(streak - BUSY_BACKOFF_AFTER, 10)
                    busy_wait = min(BUSY_RETRY_SECONDS * (2.0 ** shift), BUSY_RETRY_MAX)
                backoff[directory] = (
                    time.monotonic() + busy_wait,
                    prev[1] if same_key else ERROR_BACKOFF_MIN,
                    prev[2] if same_key else None,
                    sync_key,
                )
            else:
                busy_streak.pop(directory, None)
                kind = detail or 'Error'
                if kind == 'TimeoutError':
                    slice_budgets[directory] = min(max(budget * 2.0, SLICE_SECONDS * 2.0), SLICE_TIMEOUT_MAX)
                prev = backoff.get(directory)
                if prev is not None and prev[2] == kind and prev[3] == sync_key:
                    delay = min(prev[1] * 2.0, ERROR_BACKOFF_MAX)
                else:
                    delay = ERROR_BACKOFF_MIN
                if logged_kinds.get(directory) != kind:
                    logged_kinds[directory] = kind
                    try:
                        log(root, f'normalized sync for {directory.name} failed ({kind})')
                    except Exception:
                        pass
                backoff[directory] = (time.monotonic() + delay, delay, kind, sync_key)
    finally:
        _end_worker(worker)


def _sync_agent_once(scope: Path, directory: Path, *, slice_seconds: float | None = None) -> str:
    """Run one bounded slice for `directory`. Returns 'd', 'm', 'b', 'u', or 'e:<ClassName>'."""
    from .. import harnesses
    from ..universe import sessions

    try:
        props = records.properties(directory / 'properties.json')
        facts = records.runtime(directory / 'runtime.json')
    except (OSError, ValueError) as error:
        return f'e:{type(error).__name__}'
    native_id = props.get('native_session_id')
    harness_name = props.get('harness')
    if not native_id or not harness_name:
        return 'd'
    try:
        adapter = harnesses.load(scope, harness_name)
    except Exception as error:
        return f'e:{type(error).__name__}'
    if native.adapter_hook(adapter, 'normalize_incremental') is None:
        return 'u'

    budget = _default_slice_seconds(directory) if slice_seconds is None else slice_seconds
    session = SessionHandle.from_records(props, facts, directory)
    deadline_reader = normalized_store._DeadlineReader(time.monotonic() + budget)
    current_code = 'd'
    try:
        _, changed, has_more = normalized_store.sync_session_slice(
            scope,
            directory,
            adapter,
            session,
            reader=deadline_reader,
            blocking=False,
            max_rows=SLICE_MAX_ROWS,
            max_batches=1,
        )
    except BlockingIOError:
        return 'b'
    except transcripts._ReadDeadline:
        return 'e:TimeoutError'
    except transcripts.Unavailable as error:
        if error.native_absent is True:
            # A stopped agent writes no new file. Starting it again changes the sync key, and it's tried then.
            current_code = 'b' if error.retry and facts.get('state') != 'stopped' else 'd'
            changed = has_more = False
        elif error.retry:
            return 'b'
        elif error.state in ('unavailable', 'unsupported'):
            return 'd'
        else:
            return f'e:{type(error).__name__}'
    except (AgentGone, FileNotFoundError):
        return 'd'
    except Exception as error:
        return f'e:{type(error).__name__}'

    if has_more and changed:
        return 'm'

    # If the agent recently switched sessions (including right after /clear before the new session
    # has a native file yet), make one best-effort slice for the immediately preceding native session
    # of the same harness so its last rows do not wait for a read.
    try:
        lineage = sessions.journal(directory)
    except (OSError, ValueError, KeyError):
        lineage = ()
    if lineage:
        last = lineage[-1]
        prev_nid = last.get('from') if isinstance(last, dict) else None
        prev_home = last.get('home') if isinstance(last, dict) else None
        prev_harness = last.get('harness') if isinstance(last, dict) else None
        if (isinstance(prev_nid, str) and prev_nid and prev_nid != native_id
                and prev_harness == harness_name and isinstance(prev_home, str) and prev_home):
            prev_session = SessionHandle(
                agent_id=session.agent_id,
                harness=prev_harness,
                native_id=prev_nid,
                home=prev_home,
                workspace=session.workspace,
                launch_id=session.launch_id,
            )
            try:
                _, prev_changed, prev_more = normalized_store.sync_session_slice(
                    scope,
                    directory,
                    adapter,
                    prev_session,
                    reader=deadline_reader,
                    blocking=False,
                    max_rows=SLICE_MAX_ROWS,
                    max_batches=1,
                )
                if prev_more and prev_changed:
                    return 'm'
            except BlockingIOError:
                return 'b'
            except Exception:
                pass
    return current_code


def run_worker(root: str | Path) -> int:
    """Low-priority worker process invoked by `python -m multiverse.plugins.host --normalized-sync ROOT`."""
    try:
        os.nice(10)
    except OSError:
        pass
    root_path = Path(root).resolve()
    # Keep adapter stdout away from the private reply channel.
    with os.fdopen(os.dup(sys.stdout.fileno()), 'wb', buffering=0) as reply:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        while line := sys.stdin.buffer.readline(16384):
            slice_seconds: float | None = None
            try:
                parsed = json.loads(line)
                if not isinstance(parsed, list) or len(parsed) not in (2, 3):
                    reply.write(b'e:ProtocolError\n')
                    continue
                scope_name, name = parsed[0], parsed[1]
                if len(parsed) == 3 and isinstance(parsed[2], (int, float)) and not isinstance(parsed[2], bool):
                    val = float(parsed[2])
                    if math.isfinite(val) and val > 0:
                        slice_seconds = min(val, SLICE_TIMEOUT_MAX)
                alarm_seconds = max(1, int(math.ceil(_reply_timeout(slice_seconds))))
                signal.alarm(alarm_seconds)
                scope = Path(scope_name).resolve()
                ancestor = scope
                while ancestor != root_path and (ancestor := universes.parent(ancestor)) is not None:
                    pass
                if ancestor != root_path or not isinstance(name, str) or not name or Path(name).name != name or name in ('.', '..'):
                    return 2
                directory = scope / 'state' / 'agents' / name
                if directory.is_symlink() or events.root_of(directory) != scope:
                    code = 'd'
                else:
                    code = _sync_agent_once(scope, directory, slice_seconds=slice_seconds)
                reply.write((code + '\n').encode('ascii'))
            except Exception as error:
                reply.write(f'e:{type(error).__name__}\n'.encode('ascii'))
            finally:
                signal.alarm(0)
    return 0


def _top_universe(root: Path) -> Path:
    top = Path(root).resolve()
    while (parent := universes.parent(top)) is not None:
        top = Path(parent).resolve()
    return top


def launch_sessions(agent_dir: Path | str, launch_id: str) -> tuple[SessionHandle, ...]:
    """Capture the exact native sessions owned by `launch_id` (switched-away + final active if unreplaced).

    Called by the runner before releasing the launch lock / finishing attachment cleanup, so a
    replacement launch cannot be mistaken for this launch's session. Never touches locks or
    normalizes anything.
    """
    from ..universe import sessions

    if not isinstance(launch_id, str) or not launch_id:
        return ()
    directory = Path(agent_dir)
    try:
        props = records.properties(directory / 'properties.json')
    except (OSError, ValueError):
        return ()
    try:
        facts = records.runtime(directory / 'runtime.json')
    except (OSError, ValueError):
        facts = {}

    agent_id = props.get('id') or directory.name
    workspace = props.get('workspace')
    found: list[SessionHandle] = []
    seen: set[tuple[str, str, str | None]] = set()

    def _add(handle: SessionHandle | None) -> None:
        if handle is None or not handle.native_id or not handle.harness:
            return
        key = (handle.harness, handle.native_id, handle.home)
        if key not in seen:
            seen.add(key)
            found.append(handle)

    try:
        lineage = sessions.journal(directory)
    except (OSError, ValueError, KeyError):
        lineage = ()
    for row in lineage:
        if not isinstance(row, dict) or row.get('launch') != launch_id:
            continue
        harness_name = row.get('harness')
        if not isinstance(harness_name, str) or not harness_name:
            continue
        from_nid = row.get('from')
        if isinstance(from_nid, str) and from_nid:
            _add(SessionHandle(
                agent_id=agent_id,
                harness=harness_name,
                native_id=from_nid,
                home=row.get('home') if isinstance(row.get('home'), str) else None,
                workspace=workspace,
                launch_id=launch_id,
            ))
        to_nid = row.get('to')
        if isinstance(to_nid, str) and to_nid:
            next_home = sessions._next_home(row)
            _add(SessionHandle(
                agent_id=agent_id,
                harness=harness_name,
                native_id=to_nid,
                home=next_home if isinstance(next_home, str) else None,
                workspace=workspace,
                launch_id=launch_id,
            ))

    # Only include the current published session if THIS launch still owns runtime.json.
    if facts.get('launch_id') == launch_id and props.get('native_session_id') and props.get('harness'):
        _add(SessionHandle.from_records(props, facts, directory))

    return tuple(found)


def catch_up_launch_if_no_host(
    root: Path | str,
    agent_dir: Path | str,
    sessions_to_sync: tuple[SessionHandle, ...] | list[SessionHandle],
    *,
    timeout: float = 5.0,
) -> bool:
    """Option A fallback: when no plugin host is running, catch up a launch's exact sessions at exit outside locks.

    Runs bounded, resumable batches (each committed batch stays on disk if the time budget ends, so
    a later attempt or read continues from there). Never blocks on a held store lock and never raises.
    """
    if not sessions_to_sync:
        return False
    try:
        from .. import harnesses
        from ..plugins import host

        root_path = Path(root)
        if host.running(_top_universe(root_path)):
            return False
        directory = Path(agent_dir)
        deadline = time.monotonic() + timeout
        changed_any = False
        adapters: dict[str, Any] = {}
        for session in sessions_to_sync:
            if time.monotonic() >= deadline:
                break
            if not session.native_id or not session.harness:
                continue
            try:
                adapter = adapters.get(session.harness)
                if adapter is None:
                    adapter = harnesses.load(root_path, session.harness)
                    adapters[session.harness] = adapter
                if native.adapter_hook(adapter, 'normalize_incremental') is None:
                    continue
                deadline_reader = normalized_store._DeadlineReader(deadline)
                _, changed = normalized_store.sync_session(
                    root_path,
                    directory,
                    adapter,
                    session,
                    reader=deadline_reader,
                    blocking=False,
                    max_rows=normalized_store._READ_SYNC_BATCH_ROWS,
                )
                changed_any = changed_any or changed
            except Exception:
                continue
        return changed_any
    except Exception:
        return False


def catch_up_if_no_host(
    root: Path | str,
    agent_dir: Path | str,
    *,
    session: SessionHandle | None = None,
    timeout: float = 5.0,
) -> bool:
    """Option A fallback for one session (or current agent session when `session` is omitted)."""
    try:
        directory = Path(agent_dir)
        if session is None:
            props = records.properties(directory / 'properties.json')
            facts = records.runtime(directory / 'runtime.json')
            if not props.get('native_session_id') or not props.get('harness'):
                return False
            session = SessionHandle.from_records(props, facts, directory)
        return catch_up_launch_if_no_host(root, directory, (session,), timeout=timeout)
    except Exception:
        return False
