"""The plugin host: where plugins' event handlers and services run, outside every other mv2 process.

    python -m multiverse.plugins.host ROOT                      the supervisor (one per top-level universe tree)
    python -m multiverse.plugins.host --worker ROOT NAME        one plugin's worker
    python -m multiverse.plugins.host --normalized-sync ROOT    the tree's normalized-transcript sync worker

The supervisor loads no plugin code. It runs while some plugin that is on
somewhere in the tree extends `events` or `service`, keeps one worker process
per such plugin, and restarts a worker that exits at most 3 times in 5 minutes,
then leaves it stopped with the reason. It also runs a separate normalized-sync
lane (`runtime/normalized_sync.py`) with one low-priority worker process for the
tree that exits when idle and never holds up turn events, `caught_up`, or stops.
It prunes the tree's journals hourly and exits once no plugin needs it.

A worker loads its plugin once, starts its services in threads, and tails the
journal of every universe in the tree where the plugin is on, calling the
handlers that match each event. Stopped (SIGTERM), it starts no new handler
call and has 10 s to stop; drained (SIGUSR1, for a restart), it starts none
either and waits, with no deadline, for every handler call still running
(those past their limit too), then for its services. When the plugin is turned on or off in a
universe, its services stop and start again with the new set of universes. Its cursor per universe is
state/plugins/NAME/events.cursor, so after a restart a handler sees events at
least once; a worker that starts with no cursor begins at the journal's end.

`mv2 plugins host start|stop|status` runs the supervisor in a tmux session
mv2 owns. Its state is state/plugins/host/ of the top-level universe:
host.lock (held while it runs), status.json and host.log. status.json also
records the code the supervisor runs, so `mv2 update` (through `mv2 plugins
migrate --apply`, which updaters old and new run with the new code) asks a
host still running the code from before to restart (restart.json): it drains
its workers, then runs itself again with the new code, in the same pane.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import select
import signal
import subprocess
import sys
import threading
import time

from .. import universe as universes
from ..runtime import process as processes
from ..store import now, write, lock, retry_missing, is_file_replaced
from . import api, events, loader, projection_wake, trust

HEARTBEAT_SECONDS = 15.0  # a supervisor whose status is older than this is not running
RESTARTS = 3
RESTART_WINDOW = 300
SUPERVISE_SECONDS = 2.0
WORKER_POLL_SECONDS = 0.5
TURN_PROJECTION_POLL_SECONDS = 0.125
TURN_PROJECTION_WORKERS = 2
PRUNE_SECONDS = 3600
HANDLER_SECONDS = 60.0
STOP_SECONDS = 10.0  # a stopped worker has this long before its process group is ended (a restart waits, unbounded)
SERVICES_STOP_SECONDS = 5.0  # a stopped worker waits this long for its services (a draining one waits until done)
RESTART = "restart.json"  # state/plugins/host/: a request for the supervisor to drain and run the new code
RESTART_WAIT = 20.0  # seconds refresh() waits to see the host back before it says the restart is under way
# What this host's code publishes from agents' staged queues, recorded in status.json. Raise it when work that newer
# code stages needs a host with that code: ask_older_host() asks a host recording less (or none: an mv2 from before)
# to restart. 2: the rows Claude reports stored (TurnsStored); a host from before reads them as invalid and holds
# the agent's queue behind them until it restarts (CTG-7). 3: it records in PROJECTED once its projection has
# published what agents staged before it started, which a service's caught_up waits for (1.22). A bump also
# restarts every running host that records less, once, at the next stored report, with its plugins' services.
HOST_PROTOCOL = 3
PROJECTED = "projected.json"  # {pid, started_at}: the supervisor run whose first projection pass is done
TIMEOUTS_PER_EVENT = 3  # a handler out of time on one event this many times is given up on for that event
READ_LIMIT = 500  # events one journal read returns
PAGES_PER_POLL = 4  # reads one poll may make, so handlers ahead of a stuck one keep going
ABANDONED_PER_WORKER = 2  # calls left running past their deadline before the worker restarts itself
HUNG_EXIT = 75  # a worker's exit code when it restarts itself for calls that never returned
RELOAD_EXIT = 76  # a worker's exit code when what it should run changed: started again at once, never counted
HUNG_RESTARTS = 3  # such restarts within HUNG_WINDOW (one run can take longer than RESTART_WINDOW): then stopped
HUNG_WINDOW = 24 * 3600
HANDLERS = "handlers.json"  # state/plugins/NAME/, next to the cursor: what each handler finished, in that journal
DELIVERY = "delivery.json"  # state/plugins/NAME/: recent give-ups, which mv2 plugins and doctor show
GIVE_UPS_SHOWN = 24 * 3600  # seconds a give-up stays in mv2 plugins and doctor
NEEDS = frozenset({"events", "service"})


def host_directory(root):
    return Path(root) / "state" / "plugins" / "host"


def code():
    """{source, signature} of the mv2 this process runs: its import root, and a fingerprint (path, size,
    modification time) of its package's files, its checkout's plugins and uv.lock. A host records it as it starts:
    after an update its workers would import new modules into a process that has the old ones (PR #32 review)."""
    from .. import source
    digest, repository = hashlib.sha256(), Path(source()).parent
    # The checkout's plugins/ the way the loader finds it, from the source itself: the same in every process.
    checkout = repository / "plugins" if (repository / "src" / "multiverse" / "plugins").is_dir() else None
    for top in (Path(source()) / "multiverse", checkout, repository / "uv.lock"):
        if top is None:
            continue
        for directory, names, files in ([(str(top.parent), [], [top.name])] if top.is_file() else os.walk(top)):
            names[:] = sorted(name for name in names if name not in ("__pycache__", ".git", "node_modules"))
            for file in sorted(files):
                if file.endswith((".pyc", ".pyo")):
                    continue
                path = os.path.join(directory, file)
                try:
                    info = os.stat(path)
                except OSError:
                    continue
                digest.update(f"{os.path.relpath(path, top.parent)}\0{info.st_size}\0{info.st_mtime_ns}\n".encode())
    return {"source": source(), "signature": digest.hexdigest()}


STATUS_TEXT = ("state", "started_at", "updated_at", "socket", "session", "pane")


def _recorded(root):
    """(what status.json records, keeping only fields of the right type; why the file cannot be used, or None).

    Never raises: a missing file records nothing, and an unreadable one, one that is not JSON (empty, cut short)
    or not a JSON object leaves the status unknown, with the reason. The host rewrites it when it starts."""
    path = host_directory(root) / "status.json"
    try:
        value = json.loads(retry_missing(path.read_text, observed=True))
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as error:
        detail = "it is not JSON (empty or cut short)" if isinstance(error, json.JSONDecodeError) else str(error)
        return {}, f"state/plugins/host/status.json cannot be used: {detail}, so the host's status is unknown"
    if not isinstance(value, dict):
        return {}, (f"state/plugins/host/status.json cannot be used: it holds {json.dumps(value)[:40]}, not an "
                    "object, so the host's status is unknown")
    recorded = {key: value[key] for key in STATUS_TEXT if isinstance(value.get(key), str)}
    if "server_identity" in value:
        recorded["server_identity"] = value["server_identity"]  # Tmux validates before any pane command.
    if _is_pid(value.get("pid")):
        recorded["pid"] = value["pid"]
    if processes.valid_start(value.get("pid_started")):
        recorded["pid_started"] = value["pid_started"]
    if value.get("restarting") is True:
        recorded["restarting"] = True
    running_code = value.get("code")
    if isinstance(running_code, dict) and all(isinstance(running_code.get(key), str) for key in ("source", "signature")):
        recorded["code"] = {key: running_code[key] for key in ("source", "signature")}
    if type(value.get("protocol")) is int:
        recorded["protocol"] = value["protocol"]
    if isinstance(value.get("workers"), dict):
        recorded["workers"] = {name: {"pid": info["pid"] if _is_pid(info.get("pid")) else None,
                                      "state": info["state"] if isinstance(info.get("state"), str) else "unknown",
                                      "restarts": info["restarts"] if _is_count(info.get("restarts")) else 0}
                               for name, info in value["workers"].items() if isinstance(info, dict)}
    if isinstance(value.get("stopped"), dict):
        recorded["stopped"] = {name: why for name, why in value["stopped"].items() if isinstance(why, str)}
    return recorded, None


def _is_pid(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def needed(root):
    """{plugin name: [universes where it is on]} of plugins in the tree that need the host. Reads manifests only."""
    result = {}
    for scope in universes.tree(Path(root)):
        for found in loader.entries(scope):
            if found.usable and NEEDS & found.manifest.extends:
                result.setdefault(found.name, []).append(scope)
    return result


def _log(root, text, wait=0.0):
    try:
        loader.append_log(host_directory(root) / "host.log", f"{now()} {text}", blocking=False, wait=wait)
    except OSError:
        pass


STOPPING_LOG_WAIT = 0.2  # seconds a worker's last line waits for host.log: its siblings stop, and log, at once


def _stopping(root, name):
    """A worker's last line when its supervisor is gone. Every worker notices at the same poll and logs at once, so
    this one waits briefly for the others' writes rather than being skipped as other host lines are."""
    _log(root, f"{name}: supervisor gone; stopping", wait=STOPPING_LOG_WAIT)


def _held(root):
    """An open, locked host.lock, or None when another host holds it."""
    path = host_directory(root) / "host.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def running(root):
    """Whether a supervisor runs for this tree: its process is alive and its heartbeat (status.json, written every
    SUPERVISE_SECONDS) is recent. It never takes the host lock, so a status check can never make a supervisor
    that is just starting find the lock taken and give up."""
    recorded, _ = _recorded(root)
    pid = recorded.get("pid")
    if recorded.get("state") != "running" or pid is None:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # alive, someone else's: the beat below decides
    except OSError:
        return False
    return _age(recorded.get("updated_at", ""), unknown=float("inf")) <= HEARTBEAT_SECONDS


class _FirstPass:
    """When this supervisor's projection has published what agents staged before it started: a complete scan finds
    none of the agents its first complete scan found with work with work again (agents with work only after that
    aren't waited for). Only a full scan tells: an agent's staged turns are published one prefix per job, so between
    two jobs it has work but isn't pending. And only a complete one: a scan that couldn't list a universe or
    schedule an agent's work can't tell what was staged, so it neither sets what is waited for nor records; such a
    universe or agent holds the pass back until a scan reads it. Recorded once, in PROJECTED, for this supervisor
    run; a write that fails is tried again after the next scan."""

    def __init__(self, root, started):
        self.root, self.started, self.waiting, self.done = root, started, None, False

    def scanned(self, pending, complete=True):
        if self.done or not complete:
            return
        if self.waiting is None:
            self.waiting = set(pending)
        if self.waiting & set(pending):
            return
        try:
            write(host_directory(self.root) / PROJECTED, {"pid": os.getpid(), "started_at": self.started, "at": now()})
            self.done = True
        except (OSError, ValueError):
            pass


def _projected(root, supervisor):
    """Whether this worker's supervisor has published what agents staged before it started: PROJECTED names its
    run. A supervisor from before records a lower protocol and never says: then the journal alone decides, as does
    a worker with no supervisor."""
    if supervisor is None:
        return True
    recorded, _ = _recorded(root)
    protocol = recorded.get("protocol")
    if recorded.get("pid") == supervisor and (type(protocol) is not int or protocol < 3):
        return True
    try:
        value = json.loads(trust.read_regular(host_directory(root) / PROJECTED, raw=True))
    except (OSError, ValueError):
        return False
    return (isinstance(value, dict) and value.get("pid") == supervisor
            and value.get("started_at") == recorded.get("started_at") is not None)


class _CaughtUp:
    """Sets a service run's caught_up (1.22) once this plugin's handlers have handled (finished, raised or been given
    up on: its cursor moved past) every event recorded before the run started, in each of its universes: those the
    host publishes from what agents staged included. Its target in a universe is the journal's end once the
    supervisor's first projection pass is done and nothing spilled waits to be merged. A plugin with no handlers
    is caught up at once."""

    def __init__(self, loaded, name, root, supervisor, signal):
        self.loaded, self.name, self.root, self.supervisor, self.signal = loaded, name, root, supervisor, signal
        self.targets, self.done = {}, set()
        if not loaded.registrations.handlers:
            signal.set()

    def check(self, scopes):
        if self.signal.is_set() or not _projected(self.root, self.supervisor):
            return
        for scope in map(Path, scopes):
            key = str(scope)
            if key in self.done:
                continue
            if not is_file_replaced(scope / "universe.json"):
                self.done.add(key)  # removed or moved: nothing of it to wait for
                continue
            journal = events.journal_id(scope)
            target = self.targets.get(key)
            if target is None or target[0] != journal:
                if events.spilled(scope):
                    continue  # its spilled events take their seq when merged: the end isn't known yet
                target = self.targets[key] = (journal, events.last_sequence(scope))
            if _read_cursor(scope, self.name, journal) >= target[1]:
                self.done.add(key)
        if all(str(Path(scope)) in self.done for scope in scopes):
            self.signal.set()


def _project_agent_events(root, stopping, started=None):
    """Service durable turn work separately from plugin handlers and the host heartbeat."""
    from ..runtime import prompt_events
    from ..universe import agents

    first = _FirstPass(root, started) if started is not None else None
    with projection_wake.receiver(root) as receiver:
        workers = ThreadPoolExecutor(max_workers=TURN_PROJECTION_WORKERS, thread_name_prefix="turn projection")
        cold = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cold turn projection")
        indexed = _IndexedProjectionPool(root, stopping)
        pending = {}
        idle = {}
        try:
            while not stopping.is_set():
                try:
                    previous_idle, idle = idle, {}
                    for directory, (scope, keys, work) in tuple(pending.items()):
                        if not work.done():
                            continue
                        del pending[directory]
                        try:
                            needs_cold = work.result()
                        except Exception as error:
                            _log(root, f"turn projection worker for {directory.name} failed ({type(error).__name__})")
                            needs_cold = False
                        if needs_cold:
                            job = cold.submit(_run_turn_projection, root, scope, directory, keys, stopping)
                            pending[directory] = (scope, keys, job)
                            job.add_done_callback(lambda _: projection_wake.wake(root))
                    complete = True  # every universe listed, every agent's work scheduled: the first pass needs it
                    for scope in universes.tree(root):
                        try:
                            records = tuple(agents.record_paths(scope))
                        except Exception as error:
                            complete = False
                            _log(root, f"could not list turn projection records in {scope} ({type(error).__name__})")
                            continue
                        for record in records:
                            if stopping.is_set():
                                return
                            directory = record.parent
                            if directory in pending or directory.is_symlink():
                                continue
                            try:
                                stamp = prompt_events.outbox_stamp(directory)
                                runtime_stamp = agents.runtime_status_stamp(directory)
                                if stamp is None and runtime_stamp is None:
                                    continue
                                scanned = stamp, runtime_stamp
                                if scanned == previous_idle.get(directory):
                                    idle[directory] = scanned
                                    continue
                                runtime_clear = runtime_stamp is None or agents.recover_status_events(directory, maximum=8)
                                stamp = prompt_events.outbox_stamp(directory)
                                if stamp is None:
                                    if runtime_clear:
                                        idle[directory] = scanned
                                    continue
                                prompt_events.publish(directory, recovery_stop=stopping)
                                empty, keys = prompt_events.turn_work(directory, stamp)
                                if empty and runtime_clear:
                                    idle[directory] = scanned
                                if keys:
                                    work = workers.submit(indexed.project, scope, directory)
                                    pending[directory] = (scope, keys, work)
                                    work.add_done_callback(lambda _: projection_wake.wake(root))
                            except Exception as error:
                                complete = False  # its work, if any, waits: so does the first pass
                                _log(root, f"could not schedule turn projection for {directory.name} "
                                           f"({type(error).__name__})")
                    if first is not None:
                        first.scanned(pending, complete)
                except Exception as error:
                    _log(root, f"turn projection scan failed ({type(error).__name__})")
                projection_wake.wait(receiver, stopping, TURN_PROJECTION_POLL_SECONDS)
        finally:
            workers.shutdown(wait=True, cancel_futures=True)
            cold.shutdown(wait=True, cancel_futures=True)
            indexed.close()


class _IndexedProjectionPool:
    """Reuse a bounded number of processes. They never run a full transcript read."""

    def __init__(self, root, stopping):
        self.root = root
        self.stopping = stopping
        self.idle = SimpleQueue()

    def project(self, scope, directory):
        if self.stopping.is_set():
            return False
        try:
            process = self.idle.get_nowait()
        except Empty:
            process = None
        try:
            if process is None:
                command = loader.module_command("multiverse.plugins.host", "--indexed-turn-worker", self.root)
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL)
            request = json.dumps([str(scope), directory.name]).encode() + b"\n"
            process.stdin.write(request)
            process.stdin.flush()
            deadline = time.monotonic() + _projection_timeout()
            while not self.stopping.is_set() and time.monotonic() < deadline:
                if select.select([process.stdout], [], [], 0.025)[0]:
                    response = os.read(process.stdout.fileno(), 1)
                    if response in (b"d", b"c"):
                        self.idle.put(process)
                        process = None
                        return response == b"c"
                    break
        except OSError:
            pass
        finally:
            if process is not None:
                _end_projection_process(process)
        if self.stopping.is_set():
            return False
        _log(self.root, f"indexed turn projection for {directory.name} failed; trying isolated read")
        return True

    def close(self):
        while not self.idle.empty():
            _end_projection_process(self.idle.get_nowait())


def _projection_timeout():
    from ..runtime import prompt_events

    return prompt_events._TURN_PROJECTION_SECONDS + 3


def _end_projection_process(process):
    try:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=1)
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
                stream.close()


def _run_turn_projection(root, scope, directory, keys, stopping):
    """Each background process owns one projection. Its cache exits with it."""
    from ..runtime import prompt_events

    if stopping.is_set():
        return
    command = loader.module_command("multiverse.plugins.host", "--turn-projection", scope, directory.name)
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
    except OSError as error:
        if not stopping.is_set():
            _log(root, f"could not start turn projection for {directory.name} ({type(error).__name__})")
            prompt_events.abandon_turn_projection(directory, keys)
        return
    deadline = time.monotonic() + _projection_timeout()
    try:
        while process.poll() is None and not stopping.wait(0.025):
            if time.monotonic() >= deadline:
                break
    finally:
        _end_projection_process(process)
        if process.returncode and not stopping.is_set():
            _log(root, f"turn projection for {directory.name} exited with status {process.returncode}")
            prompt_events.abandon_turn_projection(directory, keys)


def supervise(root, *, exit_when_idle=True, stopping=None):
    """Run the supervisor until stopped (SIGTERM, or `stopping` when given) or no plugin needs it."""
    root = Path(root).resolve()
    held = _held(root)
    if held is None:
        print("The plugin host is already running for this universe.", file=sys.stderr)
        return 0
    if stopping is None:
        stopping = threading.Event()
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, lambda *_: stopping.set())
    workers, restarts, stopped, hung = {}, {}, {}, {}
    started, pruned, running_code, restart = now(), 0.0, code(), False
    # This process's start: what proves a pid in status.json is still this supervisor (an exec keeps it).
    as_started = processes.process_started(os.getpid())
    _log(root, f"host started (pid {os.getpid()})")
    beating = threading.Event()
    beat = threading.Thread(target=_beat, args=(root, beating), name="host heartbeat", daemon=True)
    beat.start()
    projection_stopping = threading.Event()
    projection = threading.Thread(target=_project_agent_events, args=(root, projection_stopping, started),
                                  name="turn event projection", daemon=True)
    projection.start()
    from ..runtime import normalized_sync
    norm_sync = threading.Thread(target=normalized_sync.run_loop, args=(root, projection_stopping, _log),
                                 name="normalized transcript sync", daemon=True)
    norm_sync.start()
    try:
        while not stopping.is_set():
            if _restart_requested(root, started):
                # mv2 update: drain every worker, with no deadline, then run the new code (main() does). A stop
                # (SIGTERM) during the drain stops instead.
                _log(root, "restarting with the new code: draining the workers")
                _write_status(root, started, workers, restarts, stopped, code=running_code, restarting=True,
                              pid_started=as_started)
                projection_stopping.set()
                projection_wake.wake(root)
                projection.join()
                norm_sync.join()
                if _drain_workers(list(workers.values()), stopping):
                    workers.clear()
                    restart = True
                break
            try:
                wanted = needed(root)
            except Exception as error:  # a broken tree must not end the host; try again
                _log(root, f"could not read the plugins here: {type(error).__name__}: {error}")
                wanted = {name: [] for name in workers}
            for name in list(workers):
                if name not in wanted:
                    _stop_worker(workers.pop(name))
                    _log(root, f"{name}: stopped (no longer on)")
            for name in list(stopped):
                if name not in wanted:
                    del stopped[name]  # turning it off and on again gives it a fresh start
                    hung.pop(name, None)
            for name in wanted:
                process = workers.get(name)
                if process is not None and not _exited(process):
                    continue
                if process is not None:
                    _reap(process)  # with whatever its stuck calls left running in its process group
                    if not _may_restart(root, name, process.returncode, restarts, hung, stopped):
                        del workers[name]
                        continue
                if name in stopped:
                    continue
                workers[name] = _start_worker(root, name)
            _write_status(root, started, workers, restarts, stopped, code=running_code, pid_started=as_started)
            if time.monotonic() - pruned >= PRUNE_SECONDS:
                pruned = time.monotonic()
                for scope in universes.tree(root):
                    if events.segments(scope):
                        events.prune(scope)
                trust.prune_cache()  # trusted copies nothing trusts or used for weeks
            if exit_when_idle and not wanted:
                _log(root, "host stopped: no plugin here needs it")
                break
            stopping.wait(SUPERVISE_SECONDS)
    finally:
        # All at once, each finishing its call in flight; the heartbeat goes on meanwhile, so the host still counts
        # as running and nothing starts a second one beside it.
        projection_stopping.set()
        projection_wake.wake(root)
        _stop_workers(list(workers.values()))
        projection.join()
        norm_sync.join()
        beating.set()
        beat.join(5)  # no status write left half way when the new code takes over the process
        if not restart:
            _write_status(root, started, {}, restarts, stopped, state="stopped", code=running_code,
                          pid_started=as_started)
        held.close()
    return "restart" if restart else 0


def _start_worker(root, name):
    """A plugin's worker, in a process group of its own: what its calls start (a hung subprocess.run) goes with
    it when it ends. It starts with SIGUSR1 (a drain) blocked, so one sent before it is ready waits until work()
    has its handler, instead of ending it (the signal's default)."""
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
    try:
        return subprocess.Popen(loader.module_command("multiverse.plugins.host", "--worker", "--supervisor",
                                                      os.getpid(), root, name),
                                stdin=subprocess.DEVNULL, start_new_session=True)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, blocked)


def _exited(process):
    """Whether a worker has ended, without reaping it: until it is reaped its pid, and so its process group's id,
    cannot be another process's, so _reap can kill what it left in that group."""
    if process.returncode is not None:
        return True
    waitid = getattr(os, "waitid", None)  # macOS has it from Python 3.13 only
    if waitid is None:
        return _exit_seen(process)
    try:
        return waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return process.poll() is not None


_exit_lock = threading.Lock()


def _exit_seen(process):
    """Without os.waitid: whether a kqueue has seen the worker exit, which does not reap it either."""
    with _exit_lock:
        if getattr(process, "_mv2_ended", False):
            return True
        queue = getattr(process, "_mv2_exits", None)
        if queue is None:
            if not hasattr(select, "kqueue"):
                return process.poll() is not None  # reaps it: _reap then cannot end what it left behind
            queue = select.kqueue()
            try:
                queue.control([select.kevent(process.pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD,
                                             select.KQ_NOTE_EXIT)], 0, 0)
            except ProcessLookupError:  # it has ended already; unreaped, its pid is still its own
                queue.close()
                process._mv2_ended = True
                return True
            process._mv2_exits = queue
        if not queue.control(None, 1, 0):
            return False
        queue.close()
        process._mv2_ended = True
        return True


def _reap(process):
    """Kill what is left in an ended (or ending) worker's process group, then reap the worker."""
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    process.wait()
    queue = getattr(process, "_mv2_exits", None)
    if queue is not None:
        queue.close()


def _restart_requested(root, started):
    """Whether restart.json asks this supervisor (its pid and start) to restart. The request is removed either way:
    one for an earlier supervisor (left by a host that ended, or already acted on) never restarts a later one."""
    path = host_directory(root) / RESTART
    try:
        request = json.loads(retry_missing(path.read_text))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        request = None
    path.unlink(missing_ok=True)
    if isinstance(request, dict) and request.get("pid") == os.getpid() and request.get("for") == started:
        return True
    _log(root, "ignored a restart request for another host")
    return False


def _drain_workers(processes, stopping):
    """Ask workers to drain (SIGUSR1), only those this supervisor started and has not reaped (so no pid is another
    process's): each starts no new handler call and exits once every call of its still running and its services
    are done. Waited for with no deadline, so nothing they do is ended; True once all exited. A stop (`stopping`)
    while they drain returns False at once: the caller then stops them, with a stop's bounds."""
    for process in processes:
        if not _exited(process):
            try:
                process.send_signal(signal.SIGUSR1)
            except OSError:
                pass
    while any(not _exited(process) for process in processes):
        if stopping.is_set():
            return False
        time.sleep(0.05)
    for process in processes:
        _reap(process)
    return True


def _stop_workers(processes):
    """Ask workers to stop (SIGTERM), give them STOP_SECONDS together, then end each one's process group and reap
    it: a stop may end work in flight, a restart (_drain_workers) never does."""
    for process in processes:
        if not _exited(process):
            process.terminate()
    deadline = time.monotonic() + STOP_SECONDS
    while any(not _exited(process) for process in processes) and time.monotonic() < deadline:
        time.sleep(0.05)
    for process in processes:
        _reap(process)


def _stop_worker(process):
    _stop_workers([process])


def _may_restart(root, name, code, restarts, hung, stopped):
    """Whether a worker that exited with `code` is started again; when not, `stopped[name]` says why.

    An ordinary exit is restarted RESTARTS times in RESTART_WINDOW. A worker that restarted itself for handler
    calls that never returned (HUNG_EXIT) is counted over HUNG_WINDOW, a day: one such run can take longer than
    the restart window, and a plugin that keeps hanging must still end up stopped, and shown so; hangs weeks
    apart never add up to a stop."""
    _log(root, f"{name}: worker exited with {code}")
    if code == RELOAD_EXIT:
        return True  # its plugin changed (approved, or edited where it runs as it is): the new version, at once
    if code == HUNG_EXIT:
        hung[name] = [moment for moment in hung.get(name, []) if time.monotonic() - moment < HUNG_WINDOW]
        hung[name].append(time.monotonic())
        if len(hung[name]) > HUNG_RESTARTS:
            stopped[name] = (f"its handlers kept hanging: its worker restarted {HUNG_RESTARTS} times for handler "
                             "calls that never returned; left stopped (fix the plugin, then turn it off and on, or "
                             "restart the host)")
            _log(root, f"{name}: {stopped[name]}")
            return False
        return True
    recent = [moment for moment in restarts.get(name, []) if time.monotonic() - moment < RESTART_WINDOW]
    if len(recent) >= RESTARTS:
        stopped[name] = f"its worker exited {len(recent) + 1} times in 5 minutes; left stopped"
        _log(root, f"{name}: {stopped[name]}")
        return False
    restarts[name] = [*recent, time.monotonic()]
    return True


def _status_lock(root):
    """One writer of status.json at a time, across processes: the supervisor's loop, its heartbeat, start()."""
    return lock(host_directory(root) / ".status.lock")


def _write_status(root, started, workers, restarts, stopped, state="running", code=None, restarting=False,
                  pid_started=None):
    try:
        path = host_directory(root) / "status.json"
        with _status_lock(root):
            previous, _ = _recorded(root)
            kept = ("socket", "session", "pane", "server_identity") + (("code", "protocol") if code is None else ())
            write(path, {**{key: previous[key] for key in kept if key in previous},
                         **({"code": code, "protocol": HOST_PROTOCOL} if code is not None else {}),
                         "state": state, "pid": os.getpid(), "started_at": started, "updated_at": now(),
                         "workers": {name: {"pid": process.pid,
                                            "state": "exited" if _exited(process) else "running",
                                            "restarts": len(restarts.get(name, []))}
                                     for name, process in workers.items()},
                         "stopped": stopped, **({"restarting": True} if restarting else {}),
                         **({"pid_started": pid_started} if pid_started else {})})
    except (OSError, ValueError):
        pass


def _beat(root, stopping):
    """Keep this supervisor's status fresh every HEARTBEAT_SECONDS / 3, whatever its loop is doing (stopping
    workers, a slow scan, the hourly prune): status.json says it runs as long as this process does."""
    path = host_directory(root) / "status.json"
    while not stopping.wait(HEARTBEAT_SECONDS / 3):
        try:
            with _status_lock(root):
                recorded = json.loads(retry_missing(path.read_text))
                if (isinstance(recorded, dict) and recorded.get("state") == "running"
                        and recorded.get("pid") == os.getpid()):
                    write(path, {**recorded, "updated_at": now()})
        except (OSError, ValueError):
            continue


def left_stopped(root):
    """{plugin: why} of the plugins the host of the tree `root` is in left stopped (status.json); never raises."""
    top = Path(root)
    try:
        while universes.parent(top) is not None:
            top = universes.parent(top)
    except (OSError, ValueError, AttributeError):
        return {}
    return _recorded(top)[0].get("stopped", {})


def status(root):
    """{running, state, pid, workers, stopped, ...} of this tree's host."""
    root = Path(root)
    recorded, problem = _recorded(root)
    alive = running(root)
    return {**recorded, "running": alive, "state": "running" if alive else "stopped",
            "needed": sorted(needed(root)), **({"problem": problem} if problem else {})}


def start(root):
    """Start the supervisor in a tmux session mv2 owns, unless one runs already. ValueError, with nothing started,
    when its tmux socket is one a launch refuses too: a relative path, or one too long."""
    from ..runtime import paths
    from ..terminal.tmux import Tmux
    root = Path(root).resolve()
    if running(root):
        return {**status(root), "started": False}
    chosen = os.environ.get("MV2_TMUX_SOCKET")
    paths.socket_path(chosen or paths.run_directory() / "tmux.sock",
                      variable="MV2_TMUX_SOCKET" if chosen else "MV2_RUN_DIR")
    meta = json.loads((root / "universe.json").read_text())
    backend = Tmux(chosen)
    try:
        terminal = backend.create(f"mv2-plugins-{meta['id'][:8]}", root,
                                  loader.module_command("multiverse.plugins.host", root))
    except Exception as error:
        if "duplicate session" not in str(error):
            raise
        # Another start (a second dashboard) made the session first: wait for its supervisor instead.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not running(root):
            time.sleep(0.2)
        return {**status(root), "started": False}
    path = host_directory(root) / "status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    where = {"socket": terminal["socket"], "session": terminal["session"], "pane": terminal["pane"],
             "server_identity": terminal.get("server_identity")}
    with _status_lock(root):
        recorded, _ = _recorded(root)
        if recorded.get("state") == "running" and recorded.get("pid") and running(root):
            write(path, {**recorded, **where})  # the supervisor was quicker: only say where it runs
        else:
            write(path, {"state": "starting", **where, "updated_at": now()})
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not running(root):
        time.sleep(0.2)
    return {**status(root), "started": True}


def _proven(recorded):
    """Whether status.json's pid is still the supervisor it names. A host from this fix on proves it by its process
    start (pid_started); one from before, by its tmux pane, on the server it was created on, alive and running that
    pid, both read in one answer (a dead pane kept by remain-on-exit still shows its old pid). A pid alone proves
    nothing: the host may have ended and the pid gone to another process, which is never signalled."""
    pid = recorded.get("pid")
    if not pid:
        return False
    if "pid_started" in recorded:
        return processes.start_matches(recorded["pid_started"], pid)
    socket, pane, identity = recorded.get("socket"), recorded.get("pane"), recorded.get("server_identity")
    if not (socket and pane and identity is not None):
        return False
    from ..terminal.tmux import Tmux
    try:
        shown = Tmux(socket, identity=identity).run("display-message", "-p", "-t", pane, "#{pane_dead} #{pane_pid}")
    except Exception:
        return False
    return str(shown).split() == ["0", str(pid)]


def stop(root):
    """Stop the supervisor and workers (each has STOP_SECONDS, so work in flight may be ended) and wait for the
    supervisor to exit; remove its tmux session only with a saved server identity. A pid that cannot be proven to
    be the supervisor (_proven) is not signalled: the result says so (refused)."""
    from ..terminal.tmux import Tmux
    root = Path(root).resolve()
    recorded = status(root)
    if recorded["running"] and recorded.get("pid"):
        if not _proven(recorded):  # just before the signal; unknown proof is a refusal
            return {**recorded, "exited": False, "refused": f"pid {recorded['pid']} could not be proven to be the "
                    "plugin host (it may have ended, its pid now another process's), so nothing was signalled; if no "
                    "host runs, remove state/plugins/host/status.json, and if one does, end its tmux session"}
        try:
            os.kill(recorded["pid"], signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + STOP_SECONDS + 15
        while time.monotonic() < deadline and (running(root) or _alive(recorded["pid"])):
            time.sleep(0.1)
        if _alive(recorded["pid"]):
            return {**status(root), "exited": False}  # still running: its session stays with it
    if recorded.get("session") and recorded.get("socket") and recorded.get("server_identity") is not None:
        try:
            backend = Tmux(recorded["socket"], identity=recorded["server_identity"])
            backend.run("kill-session", "-t", recorded["session"])
        except Exception:
            pass  # already gone
    return {**status(root), "exited": True}  # `running` says whether a host runs now


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # someone else's process: alive
    return True


def _restart_outcome(top, before):
    """What became of a restart asked of the host whose start was `before`, watched for RESTART_WAIT: restarted
    (a new start runs, done draining, on the code on disk now), restarting (it still drains), or failed."""
    deadline = time.monotonic() + RESTART_WAIT
    while True:
        recorded, alive = _recorded(top)[0], running(top)
        if alive and recorded.get("started_at") != before and not recorded.get("restarting"):
            if recorded.get("code") == code():
                return {"state": "restarted", "universe": str(top)}
            return {"state": "failed", "universe": str(top), "reason": "it restarted, but on other code than this mv2"}
        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    if not alive:
        return {"state": "failed", "universe": str(top), "reason": "it stopped while restarting: run mv2 plugins "
                "host start"}
    if recorded.get("restarting"):
        return {"state": "restarting", "universe": str(top),
                "reason": "restarts with the new code once the work it has in flight finishes"}
    return {"state": "failed", "universe": str(top), "reason": "it did not take the restart request: run mv2 "
            "plugins host stop, then mv2 plugins host start"}


def older(root):
    """Whether the host of the tree `root` is in runs and would be restarted by refresh(): it runs this mv2's code
    from before (another fingerprint), or records no code (an mv2 from before this check). False for a host of
    another mv2, or none running."""
    top = Path(root)
    while universes.parent(top) is not None:
        top = universes.parent(top)
    if not running(top):
        return False
    running_code, current = _recorded(top)[0].get("code"), code()
    return running_code is None or (running_code["source"] == current["source"] and running_code != current)


def ask_older_host(root):
    """Ask the host of the tree `root` is in to restart when it runs this mv2's code from before work this code
    stages for it: it records a lower HOST_PROTOCOL, or none (an mv2 from before). Otherwise the agent's queue waits
    behind work it can't publish until someone restarts it (CTG-7), as when an upgrade didn't go through mv2 update.

    For an agent's report path, after its locks: one bounded read of status.json (never following a link or
    waiting on it), at most one write of restart.json, the request refresh() writes, which the supervisor checks
    every SUPERVISE_SECONDS; no process check, no fingerprint, no wait. A host of another mv2, one that records no
    code (it doesn't read requests; mv2 update stops and starts it), one whose heartbeat is old, one restarting and
    one already asked are left alone. Never raises; True when it asked."""
    from .. import source
    try:
        top = Path(root)
        while (parent := universes.parent(top)) is not None:
            top = parent
        directory = host_directory(top)
        value = json.loads(trust.read_regular(directory / "status.json", raw=True))
        recorded_code = value.get("code") if isinstance(value, dict) else None
        if (not isinstance(recorded_code, dict) or recorded_code.get("source") != source()
                or value.get("state") != "running" or value.get("restarting") is True
                or not _is_pid(value.get("pid")) or not isinstance(value.get("started_at"), str)
                or _age(value.get("updated_at", ""), unknown=float("inf")) > HEARTBEAT_SECONDS):
            return False
        protocol = value.get("protocol")
        if type(protocol) is int and protocol >= HOST_PROTOCOL:
            return False
        request = directory / RESTART
        if os.path.lexists(request):
            return False
        write(request, {"for": value["started_at"], "pid": value["pid"], "protocol": HOST_PROTOCOL,
                        "requested_at": now()})
        _log(top, f"asked the host to restart: work staged for it needs protocol {HOST_PROTOCOL}, it has "
                  f"{protocol if type(protocol) is int else 1}")
        return True
    except Exception:
        return False


def refresh(root, *, force=False):
    """Restart the host of the tree `root` is in when it runs other code than this process: after mv2 update it
    would keep the old code while its workers import new modules as they go, and fail (PR #32 review). With
    `force` (mv2 plugins host restart), a host already on this code restarts too.

    A host that records its code is asked to restart (restart.json, naming that supervisor): its workers start no
    new handler call, and it waits, with no deadline, for every call of theirs still running, those past their limit
    too, then for their services' requests, and runs the new code in the same pane; refresh waits RESTART_WAIT to
    see it back, then says it is restarting (a call that never returns keeps it so, until a person stops it). A host that records no code
    was started by an mv2 from before this check and knows no such request: by the user's decision it is stopped
    (its own old stop, which can end work in flight) and started again. A host of another mv2 (another checkout or
    install, by its recorded source) is left alone, and so is everything in safe mode, where a host started now
    would find no plugin. Never raises: {state: not_running, current, other, skipped, restarted, restarting or
    failed, universe, reason when it says why}."""
    top = Path(root)
    try:
        while universes.parent(top) is not None:
            top = universes.parent(top)
        top = top.resolve()
        if loader.safe_mode():
            return {"state": "skipped", "universe": str(top), "reason": "plugins are off here (MV2_PLUGINS=off)"}
        if not running(top):  # a status file and a heartbeat: no plugin scan
            return {"state": "not_running", "universe": str(top)}
        running_code, current = _recorded(top)[0].get("code"), code()
        if running_code == current and not force:
            return {"state": "current", "universe": str(top)}
        if running_code is not None and running_code["source"] != current["source"]:
            return {"state": "other", "universe": str(top), "reason": f"it runs the mv2 in {running_code['source']}"}
        if running_code is not None:
            recorded = _recorded(top)[0]
            before = recorded.get("started_at")
            if not recorded.get("restarting"):  # a drain under way already restarts it: no second request
                write(host_directory(top) / RESTART, {"for": before, "pid": recorded.get("pid"), "code": current,
                                                      "requested_at": now()})
            return _restart_outcome(top, before)
        _log(top, "restarting: the host was started by an older mv2")
        stopped = stop(top)
        if stopped.get("refused"):
            return {"state": "failed", "universe": str(top), "reason": stopped["refused"]}
        if stopped["running"] or not stopped.get("exited", True):
            return {"state": "failed", "universe": str(top), "reason": "it did not stop, so it still runs the old "
                    "code: run mv2 plugins host stop, then mv2 plugins host start"}
        if not start(top)["running"]:
            return {"state": "failed", "universe": str(top), "reason": "it stopped but did not start again: run "
                    "mv2 plugins host start"}
        return {"state": "restarted", "universe": str(top)}
    except Exception as error:  # an update never fails over its plugin host
        return {"state": "failed", "universe": str(top), "reason": f"{type(error).__name__}: {error}"}


def _cursor_path(scope, name):
    return Path(scope) / "state" / "plugins" / name / "events.cursor"


def _cursor_journal_path(scope, name):
    """Which journal the cursor belongs to: a file of its own, so the cursor keeps the plain number every mv2 reads
    (a plugin host started before an update runs the old code, which takes anything else for "no cursor")."""
    return _cursor_path(scope, name).with_name("events.cursor.journal")


def _read_cursor(scope, name, journal=None):
    """The last sequence handled here, or, the first time, the journal's end: a new worker does not replay history.

    A cursor belonging to another journal (this one started again since: its state was removed) means its start,
    whatever the number says. One whose journal is not known (written by an older mv2) is taken for one that
    started again when it is past the journal's newest event."""
    path = _cursor_path(scope, name)
    journal = events.journal_id(scope) if journal is None else journal
    try:
        parts = retry_missing(path.read_text).split()
        sequence = int(parts[0])
    except (OSError, ValueError, IndexError):
        found = events.segments(scope)
        last = events._last_sequence(found[-1][1]) if found else 0
        _write_cursor(scope, name, last, journal)
        return last
    try:
        stored = retry_missing(_cursor_journal_path(scope, name).read_text).strip() or None
    except OSError:
        stored = parts[1] if len(parts) > 1 else None  # the one release that kept it in the cursor itself
    if stored is not None and journal is not None and stored != journal:
        return 0
    following = events._counter(events.directory(scope))
    if stored is None and following is not None and sequence >= following:
        return 0
    return sequence


def _write_cursor(scope, name, sequence, journal=None):
    if not is_file_replaced(Path(scope) / "universe.json"):
        return  # removed or moved meanwhile: a cursor must never bring its directories back
    path = _cursor_path(scope, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The number first, then the journal it belongs to. Interrupted between the two, a new journal's number is
    # paired with the old journal, which reads as "this journal started again": its events come again from its
    # start (at least once). The other order would pair an old, higher number with the new journal and skip them.
    temporary = path.with_name(".events.cursor.tmp")
    temporary.write_text(f"{sequence}\n")
    temporary.replace(path)
    mark = _cursor_journal_path(scope, name)
    if journal and (_cursor_journals.get(str(path)) != journal or not is_file_replaced(mark)):
        temporary = mark.with_name(".events.cursor.journal.tmp")
        temporary.write_text(f"{journal}\n")
        temporary.replace(mark)
        _cursor_journals[str(path)] = journal


_cursor_journals = {}  # cursor path -> the journal last written beside it by this process


def _age(text, unknown=0.0):
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return max(0.0, (datetime.now(timezone.utc) - moment).total_seconds())
    except (AttributeError, TypeError, ValueError):
        return unknown


def work(root, name, supervisor=None):
    """One plugin's worker: its services, and its handlers over the journals where it is on.

    `supervisor` is the pid of the supervisor that started it (an older supervisor gives none: then it is this
    process's parent now). If the supervisor dies without stopping its workers (kill -9, the OOM killer, a crash),
    this process is reparented and its parent changes: then it stops too, even when that happened before it got
    here. A parent can change only to init or a subreaper, so another process reusing the supervisor's pid cannot
    fool the check."""
    if supervisor is None:
        supervisor = os.getppid()
    root = Path(root).resolve()
    if os.getppid() != supervisor:
        _stopping(root, name)
        return 0
    loader.process = "host"
    # Before loading: a drain (SIGUSR1) that comes while the plugin loads must not end the process (its default).
    stopping, draining = threading.Event(), threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, lambda *_: (draining.clear(), stopping.set()))  # a stop, a drain's too: bounded
    signal.signal(signal.SIGUSR1, lambda *_: (draining.set(), stopping.set()))  # a restart: wait for everything
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGUSR1})  # blocked since it started: one waiting comes now
    scopes = needed(root).get(name, [])
    if not scopes:
        return 0
    try:
        observed = _observe(scopes[0], name, files=True)  # before the loader chooses: what a change is told from
        entry = loader.entry(scopes[0], name)
        loaded = loader.load(entry)
    except (OSError, ValueError) as error:
        _log(root, f"{name}: {error}")
        return 1
    current_check = _still_running(entry, loaded, scopes[0], observed)
    if current_check() == "changed":  # approved or edited while it loaded: start on that version instead
        _log(root, f"{name}: its plugin changed as it loaded; its worker starts again on the new version")
        return RELOAD_EXIT
    mv = api.Plugin(loaded)
    if stopping.is_set():
        return 0  # stopped or drained while it loaded: nothing started yet
    failed = threading.Event()
    services = _Services(loaded, mv, root, name, failed, supervisor)
    services.start(scopes)
    refreshed, hung_calls, orphaned, reload = 0.0, False, False, False
    try:
        while not stopping.is_set() and not failed.is_set():
            if os.getppid() != supervisor:
                _stopping(root, name)
                orphaned = True
                break
            if time.monotonic() - refreshed > 5:
                refreshed = time.monotonic()
                wanted = needed(root).get(name, [])
                if not wanted:
                    break
                if current_check(full=True) == "changed":
                    reload = True  # with its files walked too, off the page path; or no event to tell
                    break
                if wanted != scopes:
                    # Turned on or off in a universe: its services start again with the new set.
                    scopes = wanted
                    services.stop()
                    services.start(scopes)
            if loaded.registrations.handlers:
                for scope in scopes:
                    if stopping.is_set():
                        break
                    if _deliver(loaded, mv, scope, name, stopping, current_check) == "changed":
                        reload = True
                        break
                if reload:
                    break
                services.check_caught_up(scopes)
                _abandoned[:] = [item for item in _abandoned if loader.still_running(*item)]
                if len(_abandoned) >= ABANDONED_PER_WORKER:
                    # Calls that never returned hold threads: a fresh worker has none (the supervisor starts it
                    # again, at most RESTARTS times in RESTART_WINDOW). Their events are given up on already.
                    _log(root, f"{name}: {len(_abandoned)} handler calls never returned; restarting its worker")
                    hung_calls = True
                    failed.set()
                    break
            stopping.wait(WORKER_POLL_SECONDS)
    finally:
        stopping.set()
        _finish_calls(loaded, draining, supervisor)
        services.stop(wait=None if draining.is_set() else SERVICES_STOP_SECONDS, supervisor=supervisor)
        if not orphaned and os.getppid() != supervisor:  # gone while it drained or stopped, after the loop
            _stopping(root, name)
            orphaned = True
        if orphaned and os.getpgrp() == os.getpid():
            # Nobody is left to end this worker's process group (the supervisor does that): end it here, with what
            # its stuck calls started (a hung subprocess.run), this worker last.
            os.killpg(os.getpgrp(), signal.SIGKILL)
    if reload:
        _log(root, f"{name}: its plugin changed; its worker starts again on the new version")
    return HUNG_EXIT if hung_calls else RELOAD_EXIT if reload else 1 if failed.is_set() else 0


def _finish_calls(loaded, draining, supervisor):
    """While draining, wait for every guarded call of the plugin still running, those whose caller timed out too: a
    timeout never stops a call's thread, and a restart ends nothing. The services keep working meanwhile. A stop
    (which clears `draining`) or the supervisor's end stops the wait."""
    while draining.is_set() and loader.running_calls(loaded) and os.getppid() == supervisor:
        time.sleep(0.05)


class _Services:
    """One plugin's services in its worker: started for a set of universes, stopped, started again."""

    def __init__(self, loaded, mv, root, name, failed, supervisor=None):
        self.loaded, self.mv, self.root, self.name, self.failed = loaded, mv, root, name, failed
        self.supervisor, self.caught = supervisor, None
        self.stopping, self.threads = None, []

    def start(self, scopes):
        if not self.loaded.registrations.services:
            return
        self.stopping, self.threads = threading.Event(), []
        caught_up = threading.Event()  # one per run of the services: a start after their universes changed waits again
        self.caught = _CaughtUp(self.loaded, self.name, self.root, self.supervisor, caught_up)
        _log(self.root, f"{self.name}: services start for {', '.join(str(scope) for scope in scopes)}")
        for start_service, _ in self.loaded.registrations.services:
            context = api.ServiceContext([self.mv.universe(scope) for scope in scopes], self.stopping,
                                         lambda text, scope=scopes[0]: self.mv.log(text, scope), caught_up)

            def run(start_service=start_service, context=context):
                try:
                    start_service(context)
                except Exception as error:
                    loader.record(self.loaded, "service", error, self.root)
                    self.failed.set()
            thread = threading.Thread(target=run, name=f"{self.name} service", daemon=True)
            thread.start()
            self.threads.append(thread)

    def stop(self, wait=SERVICES_STOP_SECONDS, supervisor=None):
        """Stop the services: their stop() runs to its end (in this thread), then each start() has `wait` seconds
        to return, or all the time it needs when `wait` is None (a drain), unless the worker's supervisor is gone
        meanwhile: then nobody waits for this worker any more, and it stops waiting too."""
        if self.stopping is None:
            return
        self.stopping.set()
        for _, stop_service in self.loaded.registrations.services:
            if stop_service is not None:
                loader.guard(self.loaded, "service stop", stop_service, root=self.root)
        deadline = None if wait is None else time.monotonic() + wait
        for thread in self.threads:
            while thread.is_alive() and (deadline is None or time.monotonic() < deadline):
                if supervisor is not None and os.getppid() != supervisor:
                    break
                thread.join(0.5 if deadline is None else max(0.0, min(0.5, deadline - time.monotonic())))
        self.stopping, self.threads, self.caught = None, [], None

    def check_caught_up(self, scopes):
        """After a delivery pass: tell the services once their handlers have caught up (_CaughtUp)."""
        if self.caught is not None:
            try:
                self.caught.check(scopes)
            except Exception as error:  # a read that failed: tried again next pass, never the worker's end
                _log(self.root, f"{self.name}: could not tell whether its handlers caught up ({type(error).__name__})")


def _running_from_copy(loaded):
    """The fingerprint of the trusted copy `loaded` runs from (its folder is named by it), or None."""
    try:
        cache = (trust.user_directory() / trust.CACHE).resolve()
        running = Path(loaded.manifest.directory).resolve()
        if running.is_relative_to(cache):
            value = "sha256:" + running.relative_to(cache).parts[0]
            return value if trust.valid_fingerprint(value) else None
    except (OSError, RuntimeError, ValueError, IndexError):
        pass
    return None


def _pin_of(pins, folder):
    """("none", None) when nothing pins `folder` (a removal, proved), ("pinned", fingerprint), or ("damaged", None)
    for an entry there that isn't a pin as trust writes it."""
    if folder not in pins:
        return "none", None
    pin = pins[folder]
    if not isinstance(pin, dict) or not trust.valid_fingerprint(pin.get("fingerprint")):
        return "damaged", None
    return "pinned", pin["fingerprint"]


def _observe(scope, name, files=False, skip=None):
    """What could decide which copy of plugin `name` runs in `scope`, read with bounded, non-blocking reads only (no
    trust check, hash or lock): each copy discovery finds, in precedence order, that is a copy of `name` or whose
    plugin.json can't be read (it could be one), as (source, folder, its manifest: ("ok", event types) or
    ("unreadable",), its pin as _pin_of, and, with `files`, for a pinned one other than `skip` its files' stat
    signature, which an edit or its undoing moves: a walk of its tree, so only ever off the page path). None when the
    pins or the plugin folders can't be read."""
    from . import manifest as manifests
    pins = trust.pins_now()
    if pins is None:
        return None
    try:
        candidates = loader._source_directories(scope)
    except (OSError, RuntimeError):
        return None
    seen = []
    for source, directory in candidates:
        try:
            folder = str(Path(directory).resolve())
        except (OSError, RuntimeError):
            return None
        try:
            found = manifests.load_bytes(directory, trust.read_regular(Path(directory) / manifests.FILE, raw=True))
        except FileNotFoundError:
            continue  # no plugin there
        except (OSError, ValueError):
            seen.append((source, folder, ("unreadable",), _pin_of(pins, folder), None))
            continue
        if found.name != name:
            continue
        pin = _pin_of(pins, folder)
        stamp = None
        if files and pin[0] != "none" and folder != skip:
            try:
                stamp = trust.signature(folder)
            except OSError:
                stamp = "unreadable"
        seen.append((source, folder, ("ok", tuple(sorted(found.events))), pin, stamp))
    return seen


def _still_running(entry, loaded, scope, observed):
    """A check whether what `loaded` runs is still what should run in `scope`: "unchanged", "changed" or "unknown"
    (can't be told now: nothing is concluded, nothing consumed), from _observe alone: bounded before each page (pins
    and manifests), with `full` (the worker's 5-second refresh) also the file signatures of the other pinned copies,
    so a passed-over copy restored to its approved files is noticed there, never by a walk before a page. Which copy
    runs is never judged here: `observed` was taken just before the loader chose, and any difference since among
    what could decide it is a change, so the next worker's loader chooses again (and observes again, so nothing
    restarts for ever). Its own copy is bound to what loaded: for a trusted copy, the fingerprint it is; for a
    plugin that runs as it is, the event types of the very manifest it loaded with (so an unapproved edit of a
    trusted copy restarts nothing). Its own copy gone is a change; its plugin.json unreadable, or its pin damaged,
    is unknown."""
    selected = str(Path(entry.directory).resolve()) if getattr(entry, "directory", None) is not None else None
    copy, kinds = _running_from_copy(loaded), tuple(sorted(loaded.manifest.events))

    def others(observation, full):
        return [item if full else item[:4] for item in observation if item[1] != selected]

    def check(full=False):
        now = _observe(scope, loaded.name, files=full, skip=selected)
        if now is None or selected is None:
            return "unknown"  # first: what can't be read decides nothing
        own = next((item for item in now if item[1] == selected), None)
        if own is None:
            return "changed"  # its folder holds no copy of it any more
        if own[2][0] != "ok" or own[3][0] == "damaged":
            return "unknown"
        if observed is None or others(now, full) != others(observed, full):
            return "changed"  # what else decides which copy runs moved since it was chosen: chosen again
        if copy is not None:
            state, value = own[3]
            return "unchanged" if state == "pinned" and value == copy else "changed"
        return "unchanged" if own[2][1] == kinds else "changed"
    return check


def _deliver(loaded, mv, scope, name, stopping=None, current=None):
    """Deliver what is new in `scope`'s journal, at least once to each handler.

    Each handler goes through the events in order on its own: one still
    running, or out of time, holds only itself, and its siblings go on, past
    one read's worth of events too. A handler that finished an event never gets
    it again while a sibling catches up. A call counts one try each time it runs
    out of time and again for each HANDLER_SECONDS it keeps running after that;
    after TIMEOUTS_PER_EVENT tries the handler is given up on for that event
    ("gave up" is recorded where mv2 plugins and doctor show it) and its next
    events run in calls of their own. The cursor on disk moves past an event
    once every matching handler finished with it, failed (recorded) or was given
    up on. A universe that was removed or moved is left alone. Once `stopping` is set, no other call starts, not
    even another handler's of the same event: the one in flight finishes and is kept, the rest wait in the journal
    for the next worker. With `current` (_still_running), a page read once the plugin changed is not dispatched:
    "changed" is returned, so the worker stops and its new version gets those events (what a change admits is
    journaled after it, so it is never read before a check that sees the change); while that can't be told,
    "unknown" is returned and nothing is consumed, to be tried again."""
    scope = Path(scope)
    if not is_file_replaced(scope / "universe.json"):
        return
    journal, place = events.journal_id(scope), (loaded.name, str(scope))
    after = _read_cursor(scope, name, journal)
    universe = mv.universe(scope)
    if place not in _journals:
        _restore_progress(loaded, scope, name, journal)  # a fresh worker: what its handlers finished before
    elif _journals[place] not in (None, journal):
        # The journal started again (its state was removed): nothing in it was seen. Told by its id, never by
        # what one read returns, which a sibling far ahead of a stuck handler is always past.
        for table in (_finished, _timeouts):
            for key in [key for key in table if key[:2] == place]:
                del table[key]
    _journals[place] = journal
    held, complete, page_after = set(), True, after  # held: handlers that have not finished an earlier event
    handlers = range(len(loaded.registrations.handlers))
    events.merge(scope)  # events spilled while the journal was busy, should no writer have come since
    for page in range(PAGES_PER_POLL):
        found, gap = events.read(scope, page_after, limit=READ_LIMIT)
        if (found or gap is not None) and events.journal_id(scope) != journal:
            # A new/replaced journal appeared after the cursor and progress reads. Never dispatch that
            # batch under the earlier generation; keep earlier pages' progress and try again next poll.
            break
        state = current() if current is not None and (found or gap is not None) else "unchanged"
        if state != "unchanged":
            _save_progress(loaded, scope, name, journal)
            return state  # changed: not this version's to skip, the next worker runs the new one from here
        if page == 0 and gap is not None:
            found = [{"type": "events.gap", "seq": gap["to"], "at": now(), "data": gap}, *found]
        if not found:
            break
        for event in found:
            if not _dispatch(loaded, universe, event, scope, held, journal, stopping):
                complete = False
            elif complete:
                _write_cursor(scope, name, event["seq"], journal)
        free = [index for index in handlers if index not in held]
        if not free:
            break  # every handler waits on an earlier event: nothing more to do this poll
        # The next read starts where the least advanced handler that is not held is: a stuck handler holds the
        # cursor on disk, never its siblings, however far ahead of it they are.
        page_after = max(found[-1]["seq"],
                         min(_finished.get((loaded.name, str(scope), index), -1) for index in free))
        if len(found) < READ_LIMIT and page_after <= found[-1]["seq"]:
            break
    _save_progress(loaded, scope, name, journal)


def _handler_id(index, pattern, handler):
    """How a handler is known in handlers.json, across worker restarts: its place, pattern and function."""
    return f"{index} {pattern} {getattr(handler, '__qualname__', type(handler).__name__)}"


def _restore_progress(loaded, scope, name, journal):
    """What each handler finished in this journal, from handlers.json, into _finished. A different journal, a
    handler no longer there, or an unreadable file restores nothing: those events come again (at least once)."""
    if journal is None:
        return
    try:
        recorded = json.loads(retry_missing((Path(scope) / "state" / "plugins" / name / HANDLERS).read_text))
    except (OSError, ValueError):
        return
    if not isinstance(recorded, dict) or recorded.get("journal") != journal:
        return
    finished = recorded.get("finished") if isinstance(recorded.get("finished"), dict) else {}
    for index, (pattern, handler) in enumerate(loaded.registrations.handlers):
        seq = finished.get(_handler_id(index, pattern, handler))
        if isinstance(seq, int) and not isinstance(seq, bool):
            key = (loaded.name, str(scope), index)
            _finished[key] = max(_finished.get(key, -1), seq)
    _saved[(loaded.name, str(scope))] = (journal, finished)


def _save_progress(loaded, scope, name, journal):
    """Keep what each handler finished next to the cursor, when it changed, so a fresh worker (after a restart)
    never gives a handler an event it finished. Never recreates a removed universe; never raises."""
    if journal is None or not is_file_replaced(Path(scope) / "universe.json"):
        return
    finished = {_handler_id(index, pattern, handler): _finished[(loaded.name, str(scope), index)]
                for index, (pattern, handler) in enumerate(loaded.registrations.handlers)
                if (loaded.name, str(scope), index) in _finished}
    place = (loaded.name, str(scope))
    if _saved.get(place) == (journal, finished):
        return
    try:
        write(Path(scope) / "state" / "plugins" / name / HANDLERS, {"journal": journal, "finished": finished})
        _saved[place] = (journal, finished)
    except (OSError, ValueError):
        pass


# Per (plugin, universe, handler): the last seq it finished; (seq, tries, first try's start) for the event it is
# on; and the generation of its guard key, raised when a call is left running so the next one can start.
_finished, _timeouts, _generations = {}, {}, {}
_journals = {}  # (plugin, universe) -> the id of the journal its handlers' progress above belongs to
_saved = {}  # (plugin, universe) -> (journal, finished) last written to handlers.json
_abandoned = []  # (Loaded, guard key) of calls given up on while still running, in this process


def _dispatch(loaded, universe, event, scope, held=None, journal=None, stopping=None):
    """Run each matching handler that has not finished `event`; False while one of them has not finished it.

    A handler in `held` (still on an earlier event) is not called: each handler sees the events in order. Once
    `stopping` is set, no handler is called: the next worker gives the rest of them this event."""
    held = set() if held is None else held
    kind, seq, finished = event.get("type", ""), event.get("seq", 0), True
    for index, (pattern, handler) in enumerate(loaded.registrations.handlers):
        key = (loaded.name, str(scope), index)
        if kind != "events.gap" and not fnmatch.fnmatchcase(kind, pattern):
            # Not one of its types (a gap goes to every handler: each may have missed events of its own):
            # passed, unless it is held on an earlier event, so the next read starts past it for it too.
            if index not in held and _finished.get(key, -1) < seq:
                _finished[key] = seq
            continue
        if _finished.get(key, -1) >= seq:
            continue  # it finished this one while a sibling held the cursor
        if index in held or (stopping is not None and stopping.is_set()):
            finished = False
            continue
        value = api.Event(kind, seq, event.get("at", ""), universe, event.get("agent"), event.get("launch"),
                          event.get("data") or {}, _age(event.get("at", "")))
        label = getattr(handler, "__name__", f"handler {index + 1}")
        what = f"event {kind} ({label})"
        started = time.monotonic()
        guard_key = f"handler {index} in {scope} #{_generations.get(key, 0)}"
        # late: a call that ran out of time but has finished since answers for this event of this journal (never
        # another journal's event of the same number), so it isn't called again.
        outcome = loader.guarded(loaded, what, handler, value, root=scope, timeout=HANDLER_SECONDS, key=guard_key,
                                 late=(journal, seq))
        if outcome.state in ("timeout", "busy"):
            on, tries, first = _timeouts.get(key, (seq, 0, started))
            if on != seq:
                tries, first = 0, started
            if outcome.state == "timeout":
                tries += 1
            # A call still running counts one more try for every HANDLER_SECONDS since its first started.
            tries = max(tries, int((time.monotonic() - first) / HANDLER_SECONDS)) if on == seq else tries
            _timeouts[key] = (seq, tries, first)
            if tries < TIMEOUTS_PER_EVENT:
                held.add(index)
                finished = False
                continue
            why = f"it ran past its {HANDLER_SECONDS:g} s limit {tries} times"
            loader.record(loaded, what, TimeoutError(f"gave up on seq {seq} after {tries} timeouts"), scope)
            _gave_up(scope, loaded.name, seq, kind, label, why)
            # Its call is still running in its thread (a timed-out one too): the next event gets a call of its own.
            _generations[key] = _generations.get(key, 0) + 1
            _abandoned.append((loaded, guard_key))
        _finished[key] = seq
        _timeouts.pop(key, None)
    return finished


def _gave_up(scope, name, seq, kind, handler, why):
    """Keep a give-up where mv2 plugins, doctor and the Plugins screen read it (gave_up()); never raises."""
    path = Path(scope) / "state" / "plugins" / name / DELIVERY
    try:
        with lock(path.with_name(".delivery.lock")):
            try:
                recorded = json.loads(retry_missing(path.read_text))
            except (OSError, ValueError):
                recorded = {}
            entries = [item for item in recorded.get("gave_up", []) if isinstance(item, dict)][-19:]
            entries.append({"seq": seq, "type": kind, "handler": handler, "why": why, "at": now()})
            write(path, {"gave_up": entries})
    except (OSError, ValueError):
        pass


def gave_up(scope, name):
    """Sentences for the give-ups of plugin NAME in `scope` within the last GIVE_UPS_SHOWN seconds."""
    try:
        recorded = json.loads(retry_missing((Path(scope) / "state" / "plugins" / name / DELIVERY).read_text))
    except (OSError, ValueError):
        return []
    found = []
    for item in recorded.get("gave_up", []) if isinstance(recorded, dict) else []:
        if isinstance(item, dict) and _age(str(item.get("at", ""))) <= GIVE_UPS_SHOWN:
            found.append(f"{name}: gave up on event {item.get('seq')} ({item.get('type')}) in its handler "
                         f"{item.get('handler')} at {item.get('at')}: {item.get('why')}")
    return found


def _indexed_turn_worker(root):
    from ..runtime import prompt_events, transcripts

    root = Path(root).resolve()
    # Keep adapter stdout away from the private single-byte response channel.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0) as reply:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        while line := sys.stdin.buffer.readline(16384):
            signal.alarm(prompt_events._TURN_PROJECTION_SECONDS + 1)
            try:
                scope_name, name = json.loads(line)
                scope = Path(scope_name).resolve()
                ancestor = scope
                while ancestor != root and (ancestor := universes.parent(ancestor)) is not None:
                    pass
                if ancestor != root or not name or Path(name).name != name or name in (".", ".."):
                    return 2
                directory = scope / "state" / "agents" / name
                response = b"d"
                if not directory.is_symlink() and events.root_of(directory) == scope:
                    try:
                        prompt_events.publish(directory, resolve_turns=True, indexed_only=True)
                    except transcripts.TurnIndexRequired:
                        response = b"c"
                reply.write(response)
            finally:
                signal.alarm(0)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m multiverse.plugins.host", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--worker", action="store_true", help="run one plugin's worker")
    parser.add_argument("--turn-projection", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--indexed-turn-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--normalized-sync", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--supervisor", type=int, help=argparse.SUPPRESS)
    parser.add_argument("root")
    parser.add_argument("name", nargs="?")
    args = parser.parse_args(argv)
    if args.normalized_sync:
        from ..runtime import normalized_sync
        return normalized_sync.run_worker(args.root)
    if args.indexed_turn_worker:
        return _indexed_turn_worker(args.root)
    if args.turn_projection:
        from ..runtime import prompt_events

        if not args.name or Path(args.name).name != args.name or args.name in (".", ".."):
            parser.error("--turn-projection needs an agent directory name")
        signal.alarm(prompt_events._TURN_PROJECTION_SECONDS + 1)
        try:
            root = Path(args.root).resolve()
            directory = root / "state" / "agents" / args.name
            if not directory.is_symlink() and events.root_of(directory) == root:
                prompt_events.publish(directory, resolve_turns=True)
        finally:
            signal.alarm(0)
        return 0
    if args.worker:
        if not args.name:
            parser.error("--worker needs the plugin's name")
        return work(args.root, args.name, args.supervisor)
    if supervise(args.root) == "restart":
        # Drained for mv2 update: the same process, pane and pid run the new code from disk.
        sys.stdout.flush()
        command = loader.module_command("multiverse.plugins.host", Path(args.root).resolve())
        os.execv(command[0], command)
    return 0


if __name__ == "__main__":
    sys.exit(main())
