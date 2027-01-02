"""Focused tests for the plugin host's background normalized-transcript sync lane."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from multiverse import normalized_transcript as nt
from multiverse import universe as universes
from multiverse.harnesses.types import (
    NormalizeIncrementalRequest,
    NormalizeIncrementalResult,
    NormalizedRowRecord,
    NormalizedTurnMeta,
)
from multiverse.plugins import host, loader
from multiverse.runtime import normalization, normalized_store, normalized_sync
from multiverse.store import write as write_json
from multiverse.universe import agents


def _make_agent(root: Path, name: str, native_id: str, storage: Path, *, harness: str = 'claude') -> Path:
    agent_dir = root / 'state' / 'agents' / str(uuid4())
    agent_dir.mkdir(parents=True, exist_ok=True)
    storage.mkdir(parents=True, exist_ok=True)
    write_json(agent_dir / 'properties.json', {
        'id': agent_dir.name,
        'name': name,
        'harness': harness,
        'workspace': str(root),
        'native_session_id': native_id,
        'native_session_home': str(storage),
    })
    write_json(agent_dir / 'runtime.json', {
        'launch_id': 'launch-1',
        'state': 'running',
        'status': 'idle',
    })
    return agent_dir


class _FakeStopClock:
    """Deterministic monotonic clock + stop event so backoff tests never depend on wall-clock scheduling."""

    def __init__(self, start: float = 100.0, max_waits: int = 200, max_reads: int = 5000):
        self.now = start
        self.waits = 0
        self.reads = 0
        self.max_waits = max_waits
        self.max_reads = max_reads
        self._stopped = False

    def monotonic(self) -> float:
        self.reads += 1
        if self.reads > self.max_reads:
            raise AssertionError(f'run_loop spun without advancing fake clock ({self.max_reads} reads)')
        return self.now

    def is_set(self) -> bool:
        return self._stopped

    def set(self) -> None:
        self._stopped = True

    def wait(self, timeout: float | None = None) -> bool:
        if self._stopped:
            return True
        self.waits += 1
        if self.waits > self.max_waits:
            raise AssertionError(f'run_loop exceeded fake clock budget ({self.max_waits} waits)')
        if timeout is not None and timeout > 0:
            self.now += timeout
        return False


class NormalizedSyncHostLaneTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name).resolve()
        self.home = self.work / 'home'
        self.home.mkdir()
        self._env = patch.dict(os.environ, {'HOME': str(self.home), 'MV2_HOME': str(self.home / '.multiverse')})
        self._env.start()
        self.root = self.work / '.multiverse'
        (self.root / 'state' / 'agents').mkdir(parents=True)
        write_json(self.root / 'universe.json', {'schema': 1, 'id': str(uuid4()), 'name': 'test'})

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_inbox_read_yields_if_the_agent_was_removed_after_selection(self):
        """A removed agent should leave the sync queue without a delivery error."""
        directory = _make_agent(self.root, 'removed', str(uuid4()), self.work / 'store')

        class Adapter:
            name = 'claude'
            family = 'claude'

            def normalize_incremental(self, request, *, reader=None):
                raise AssertionError('The removed agent cannot be read')

        def load_then_remove(*args):
            directory.rename(self.work / 'removed')
            return Adapter()

        with patch('multiverse.harnesses.load', side_effect=load_then_remove):
            self.assertEqual(normalized_sync._sync_agent_once(self.root, directory), 'd')
        self.assertFalse(directory.exists())

    def test_supervise_starts_and_joins_normalized_sync_lane_on_stop(self):
        """host.supervise must start normalized_sync.run_loop and join it before returning on stop."""
        started = threading.Event()
        exited = threading.Event()

        def fake_loop(root, stopping, log):
            started.set()
            stopping.wait(5.0)
            # Finish slightly after stop so a missing join() in supervise() is caught reliably.
            time.sleep(0.15)
            exited.set()

        stop = threading.Event()
        with patch.object(normalized_sync, 'run_loop', side_effect=fake_loop), \
             patch.object(host, 'SUPERVISE_SECONDS', 0.02):
            sup = threading.Thread(
                target=host.supervise,
                args=(self.root,),
                kwargs={'exit_when_idle': False, 'stopping': stop},
                daemon=True,
            )
            sup.start()
            try:
                self.assertTrue(started.wait(2.0), 'supervise did not start normalized_sync.run_loop')
            finally:
                stop.set()
                sup.join(timeout=3.0)
        self.assertFalse(sup.is_alive())
        self.assertTrue(exited.is_set(), 'supervise returned before joining normalized_sync.run_loop')

    def test_hanging_worker_delays_no_turn_projection_caught_up_or_stop(self):
        """A hung normalized sync slice must not delay turn projection's first pass (projected.json) or host shutdown."""
        _make_agent(self.root, 'hung', str(uuid4()), self.work / 'store')
        started_event = threading.Event()
        release_event = threading.Event()

        def fake_slice(root, process, scope, directory, stopping, *, slice_seconds=None):
            started_event.set()
            while not stopping.is_set() and not release_event.is_set():
                stopping.wait(0.01)
            return None, 's' if stopping.is_set() else 'd', ''

        stopping = threading.Event()
        proj_thread = threading.Thread(
            target=host._project_agent_events,
            args=(self.root, stopping, '2026-01-01T00:00:00Z'),
            daemon=True,
        )
        sync_thread = threading.Thread(
            target=normalized_sync.run_loop,
            args=(self.root, stopping, lambda *_: None),
            daemon=True,
        )
        with patch.object(normalized_sync, 'POLL_SECONDS', 0.02), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=fake_slice):
            proj_thread.start()
            sync_thread.start()
            try:
                self.assertTrue(started_event.wait(2.0), 'sync lane did not pick up the agent')
                projected = host.host_directory(self.root) / host.PROJECTED
                deadline = time.monotonic() + 2.0
                while not projected.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(projected.exists(), 'projected.json was delayed by the hung sync worker')
            finally:
                stop_started = time.monotonic()
                stopping.set()
                proj_thread.join(timeout=5.0)
                sync_thread.join(timeout=5.0)
                stopped_before_release = not proj_thread.is_alive() and not sync_thread.is_alive()
                release_event.set()
        self.assertTrue(stopped_before_release, 'threads waited for the hung worker instead of exiting on stopping')
        self.assertFalse(proj_thread.is_alive())
        self.assertFalse(sync_thread.is_alive())
        self.assertLess(time.monotonic() - stop_started, 5.0)

    def test_two_agents_round_robin_backoff_doubles_and_scan_cadence_bounded(self):
        """Multi-slice agents rotate round-robin without rescanning between slices, and repeated failures double backoff while logging once."""
        a1 = _make_agent(self.root, 'a1', str(uuid4()), self.work / 'store1')
        a2 = _make_agent(self.root, 'a2', str(uuid4()), self.work / 'store2')
        bad = _make_agent(self.root, 'bad', str(uuid4()), self.work / 'store3')

        order: list[str] = []
        counts: dict[Path, int] = {a1: 0, a2: 0, bad: 0}
        bad_times: list[float] = []
        logs: list[str] = []
        scan_calls = [0]
        first_pass_scans = [0]
        real_tree = universes.tree
        clock = _FakeStopClock()

        def count_tree(root):
            scan_calls[0] += 1
            return real_tree(root)

        def fake_slice(root, process, scope, directory, stopping, *, slice_seconds=None):
            order.append(directory.name)
            counts[directory] += 1
            if directory == bad:
                bad_times.append(clock.monotonic())
                if counts[bad] >= 4 and counts[a1] >= 2 and counts[a2] >= 2:
                    clock.set()
                return None, 'e', 'BrokenNativeFormat'
            if counts[directory] < 2:
                return None, 'm', ''
            if first_pass_scans[0] == 0 and counts[a1] >= 2 and counts[a2] >= 2:
                first_pass_scans[0] = scan_calls[0]
            if counts[bad] >= 4 and counts[a1] >= 2 and counts[a2] >= 2:
                clock.set()
            return None, 'd', ''

        with patch.object(normalized_sync.time, 'monotonic', side_effect=clock.monotonic), \
             patch.object(normalized_sync, 'POLL_SECONDS', 0.25), \
             patch.object(normalized_sync, 'SETTLE_SECONDS', 0.0), \
             patch.object(normalized_sync, 'ERROR_BACKOFF_MIN', 1.0), \
             patch.object(normalized_sync, 'ERROR_BACKOFF_MAX', 3.0), \
             patch.object(universes, 'tree', side_effect=count_tree), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=fake_slice):
            normalized_sync.run_loop(self.root, clock, lambda _r, msg: logs.append(msg))

        # Round-robin: neither a1 nor a2 ran twice in a row before the other got its first slice.
        a_only = [name for name in order if name in (a1.name, a2.name)]
        self.assertEqual(len(a_only), 4)
        self.assertNotEqual(a_only[0], a_only[1])
        # Failing agent logged once and its retry intervals double (1.0 -> 2.0) then cap at ERROR_BACKOFF_MAX (3.0).
        self.assertEqual(len(logs), 1)
        self.assertIn(bad.name, logs[0])
        self.assertIn('BrokenNativeFormat', logs[0])
        gaps = [bad_times[i] - bad_times[i - 1] for i in range(1, len(bad_times))]
        self.assertEqual(gaps, [1.0, 2.0, 3.0], f'unexpected error backoff intervals: {gaps}')
        # First pass drained all five initial slices on ONE tree scan (never rescanning before every slice).
        self.assertEqual(first_pass_scans[0], 1)

    def test_real_worker_process_reused_exits_when_idle_and_hung_or_exited_worker_handled(self):
        """Real --normalized-sync worker answers 'd' twice in one process, exits when idle, and hung/crashed/garbled stand-ins are bounded."""
        write_json(self.root / 'harnesses' / 'pi' / 'harness.json', {
            'schema': 2, 'adapter': 'pi', 'description': 'Pi harness without normalizer',
        })
        agent_dir = _make_agent(self.root, 'no-norm', str(uuid4()), self.work / 'store-real', harness='pi')
        stopping = threading.Event()

        # Real --normalized-sync command answers 'u' (unsupported) twice in the same worker PID.
        proc1, code1, detail1 = normalized_sync._run_slice_on_worker(
            self.root, None, self.root, agent_dir, stopping, slice_seconds=2.0)
        try:
            self.assertEqual((code1, detail1), ('u', ''))
            self.assertIsNotNone(proc1)
            self.assertIsNone(proc1.poll())
            pid1 = proc1.pid
            proc2, code2, detail2 = normalized_sync._run_slice_on_worker(
                self.root, proc1, self.root, agent_dir, stopping, slice_seconds=2.0)
            self.assertEqual((code2, detail2), ('u', ''))
            self.assertIs(proc2, proc1)
            self.assertEqual(proc2.pid, pid1)
        finally:
            normalized_sync._end_worker(proc1)
        self.assertIsNotNone(proc1.poll())

        # run_loop remembers unsupported harness ('u'), ends the worker when idle, and starts NO worker for a second pi agent.
        agent_dir2 = _make_agent(self.root, 'no-norm-2', str(uuid4()), self.work / 'store-real-2', harness='pi')
        spawned_procs: list = []
        run_calls: list[Path] = []
        real_run = normalized_sync._run_slice_on_worker
        idle_seen = threading.Event()
        real_end = normalized_sync._end_worker

        def track_run(*args, **kwargs):
            run_calls.append(args[3])
            proc, code, detail = real_run(*args, **kwargs)
            if proc is not None:
                spawned_procs.append(proc)
            return proc, code, detail

        def track_end(proc):
            real_end(proc)
            if proc is not None and spawned_procs:
                idle_seen.set()

        stop_idle = threading.Event()
        with patch.object(normalized_sync, 'POLL_SECONDS', 0.05), \
             patch.object(normalized_sync, 'SETTLE_SECONDS', 0.0), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=track_run), \
             patch.object(normalized_sync, '_end_worker', side_effect=track_end):
            t_idle = threading.Thread(
                target=normalized_sync.run_loop, args=(self.root, stop_idle, lambda *_: None), daemon=True)
            t_idle.start()
            try:
                self.assertTrue(idle_seen.wait(5.0), 'real worker was not terminated when idle')
                self.assertIsNotNone(spawned_procs[0].poll())
                # New turn end on either pi agent must NOT start another worker.
                write_json(agent_dir2 / 'runtime.json', {
                    'launch_id': 'launch-1', 'state': 'running', 'status': 'idle',
                    'status_changed_at': '2026-12-13T12:00:00Z',
                })
                time.sleep(0.15)
            finally:
                stop_idle.set()
                t_idle.join(timeout=2.0)
        # First pi agent triggered the probe ('u'); after the worker closed, the second pi agent's new turn started 0 workers.
        self.assertLessEqual(len(run_calls), 2)
        self.assertEqual(len({p.pid for p in spawned_procs}), 1)

        # Stand-in ignoring SIGTERM signals readiness after installing SIG_IGN so deadlines and
        # stop timers are armed only once SIGTERM is guaranteed ignored (no startup race under load).
        import subprocess
        ready_file = self.work / 'hung-sigign-ready'
        hung_cmd = [
            sys.executable, '-c',
            f'import pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
            f'pathlib.Path({str(ready_file)!r}).write_text("ok"); time.sleep(60)',
        ]
        orig_popen = subprocess.Popen
        orig_kill = subprocess.Popen.kill
        kill_calls: list[int] = []

        def spy_kill(proc_self):
            kill_calls.append(proc_self.pid)
            return orig_kill(proc_self)

        def make_ready_popen(on_ready=None):
            def _popen(*args, **kwargs):
                proc = orig_popen(*args, **kwargs)
                wait_until = time.monotonic() + 10.0
                while not ready_file.exists() and proc.poll() is None and time.monotonic() < wait_until:
                    time.sleep(0.01)
                self.assertTrue(ready_file.exists(), 'hung stand-in did not install SIG_IGN in time')
                if on_ready is not None:
                    on_ready()
                return proc
            return _popen

        ready_file.unlink(missing_ok=True)
        with patch.object(loader, 'module_command', return_value=hung_cmd), \
             patch.object(normalized_sync.subprocess, 'Popen', make_ready_popen()), \
             patch.object(orig_popen, 'kill', spy_kill), \
             patch.object(normalized_sync, 'SLICE_SECONDS', 0.1), \
             patch.object(normalized_sync, 'KILL_GRACE_SECONDS', 0.1):
            t0 = time.monotonic()
            proc_h, code_h, detail_h = normalized_sync._run_slice_on_worker(
                self.root, None, self.root, agent_dir, threading.Event())
            elapsed_h = time.monotonic() - t0
            self.assertIsNone(proc_h)
            self.assertEqual((code_h, detail_h), ('e', 'TimeoutError'))
            self.assertEqual(len(kill_calls), 1, 'hung worker ignoring SIGTERM was not escalated to SIGKILL')
            self.assertLess(elapsed_h, 10.0)

        kill_calls.clear()
        ready_file.unlink(missing_ok=True)
        stop_hung = threading.Event()
        with patch.object(loader, 'module_command', return_value=hung_cmd), \
             patch.object(normalized_sync.subprocess, 'Popen',
                          make_ready_popen(lambda: threading.Timer(0.1, stop_hung.set).start())), \
             patch.object(orig_popen, 'kill', spy_kill), \
             patch.object(normalized_sync, 'SLICE_SECONDS', 30.0), \
             patch.object(normalized_sync, 'KILL_GRACE_SECONDS', 0.1):
            t0 = time.monotonic()
            proc_s, code_s, detail_s = normalized_sync._run_slice_on_worker(
                self.root, None, self.root, agent_dir, stop_hung)
            self.assertIsNone(proc_s)
            self.assertEqual((code_s, detail_s), ('s', ''))
            self.assertEqual(len(kill_calls), 1, 'stopped worker ignoring SIGTERM was not escalated to SIGKILL')
            self.assertLess(time.monotonic() - t0, 10.0)

        # Stand-in exiting on its own reports WorkerExited; garbled reply reports ProtocolError.
        gone_cmd = [sys.executable, '-c', 'raise SystemExit(2)']
        with patch.object(loader, 'module_command', return_value=gone_cmd):
            self.assertEqual(
                normalized_sync._run_slice_on_worker(self.root, None, self.root, agent_dir, threading.Event()),
                (None, 'e', 'WorkerExited'),
            )
        garbled_cmd = [sys.executable, '-c', 'import sys; sys.stdin.readline(); sys.stdout.write("nonsense\\n"); sys.stdout.flush()']
        with patch.object(loader, 'module_command', return_value=garbled_cmd):
            proc_g, code_g, detail_g = normalized_sync._run_slice_on_worker(
                self.root, None, self.root, agent_dir, threading.Event())
            normalized_sync._end_worker(proc_g)
            self.assertEqual((code_g, detail_g), ('e', 'ProtocolError'))

    def test_scan_errors_settle_recheck_cold_budget_and_unreadable_records(self):
        """Scan and slice errors never kill the lane, due retries never spin without sleeping, fresh turn ends trigger a settle recheck, cold first sync gets a longer budget, and damaged records back off as errors."""
        a_bad_perm = _make_agent(self.root, 'perm', str(uuid4()), self.work / 's1')
        a_ok = _make_agent(self.root, 'ok', str(uuid4()), self.work / 's2')
        real_stamp = agents.runtime_status_stamp
        real_tree = universes.tree
        logs: list[str] = []
        slices_by_agent: dict[Path, list[float | None]] = {a_bad_perm: [], a_ok: []}
        rechecked = threading.Event()
        tree_fail_once = [True]

        def flaky_tree(root):
            if tree_fail_once[0]:
                tree_fail_once[0] = False
                raise PermissionError(13, 'Tree unreadable')
            return real_tree(root)

        def flaky_stamp(directory):
            if directory == a_bad_perm:
                raise PermissionError(13, 'Permission denied')
            return real_stamp(directory)

        def record_slice(root, process, scope, directory, stopping, *, slice_seconds=None):
            slices_by_agent[directory].append(slice_seconds)
            if len(slices_by_agent[a_ok]) >= 2:
                rechecked.set()
            return None, 'd', ''

        stopping = threading.Event()
        with patch.object(normalized_sync, 'POLL_SECONDS', 0.03), \
             patch.object(normalized_sync, 'SETTLE_SECONDS', 0.12), \
             patch.object(normalized_sync, 'COLD_SLICE_SECONDS', 60.0), \
             patch.object(universes, 'tree', side_effect=flaky_tree), \
             patch.object(agents, 'runtime_status_stamp', side_effect=flaky_stamp), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=record_slice):
            t = threading.Thread(
                target=normalized_sync.run_loop,
                args=(self.root, stopping, lambda _r, msg: logs.append(msg)),
                daemon=True,
            )
            t.start()
            try:
                self.assertTrue(rechecked.wait(2.5), f'ok agent did not get settle recheck: {slices_by_agent}')
                self.assertTrue(t.is_alive())
            finally:
                stopping.set()
                t.join(timeout=2.0)

        # Both universes.tree and per-agent PermissionError logged once, lane stayed alive,
        # and ok agent got cold 60s budget then warm 2s settle recheck.
        self.assertEqual(len(logs), 2)
        self.assertTrue(all('PermissionError' in m for m in logs))
        self.assertEqual(slices_by_agent[a_ok][0], 60.0)
        self.assertEqual(slices_by_agent[a_ok][1], normalized_sync.SLICE_SECONDS)

        # Unexpected exception from _run_slice_on_worker is treated as an 'e' reply (never kills the lane),
        # and a due retry whose runtime.json vanishes never spins without sleeping on POLL_SECONDS.
        a_spin = _make_agent(self.root, 'spin', str(uuid4()), self.work / 's-spin')
        spin_logs: list[str] = []
        spin_scans = [0]
        first_err_logged = threading.Event()

        def count_spin_tree(root):
            spin_scans[0] += 1
            return real_tree(root)

        def boom_slice(root, process, scope, directory, stopping, *, slice_seconds=None):
            if directory == a_spin:
                # Delete runtime.json so the due backoff entry can no longer be queued.
                try:
                    (a_spin / 'runtime.json').unlink()
                except FileNotFoundError:
                    pass
                raise ValueError('unexpected slice crash')
            return None, 'd', ''

        def spin_log(_r, msg):
            spin_logs.append(msg)
            first_err_logged.set()

        stop_spin = threading.Event()
        with patch.object(normalized_sync, 'POLL_SECONDS', 0.05), \
             patch.object(normalized_sync, 'SETTLE_SECONDS', 0.0), \
             patch.object(normalized_sync, 'ERROR_BACKOFF_MIN', 0.01), \
             patch.object(universes, 'tree', side_effect=count_spin_tree), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=boom_slice):
            t_spin = threading.Thread(
                target=normalized_sync.run_loop, args=(self.root, stop_spin, spin_log), daemon=True)
            t_spin.start()
            try:
                self.assertTrue(first_err_logged.wait(2.0), 'unexpected _run_slice_on_worker error was not logged')
                self.assertTrue(t_spin.is_alive(), 'unexpected _run_slice_on_worker error killed run_loop')
                scans_at_err = spin_scans[0]
                time.sleep(0.25)
                scans_after = spin_scans[0] - scans_at_err
            finally:
                stop_spin.set()
                t_spin.join(timeout=2.0)
        # Over 0.25 s at POLL_SECONDS=0.05, a non-spinning loop scans ~5 times, never thousands.
        self.assertLessEqual(scans_after, 12, f'run_loop busy-spun with due vanished agent: {scans_after} scans in 0.25 s')
        self.assertTrue(any('ValueError' in m for m in spin_logs))

        # An agent that has only the legacy v1 normalized/ folder still gets the cold first-slice budget.
        a_old_only = _make_agent(self.root, 'old-only', str(uuid4()), self.work / 's3-old')
        (a_old_only / 'normalized').mkdir(parents=True, exist_ok=True)
        write_json(a_old_only / 'normalized' / 'conversations.json', {'schema': 1, 'sessions': {}, 'conversations': {}})
        self.assertEqual(
            normalized_sync._default_slice_seconds(a_old_only),
            max(normalized_sync.SLICE_SECONDS, normalized_sync.COLD_SLICE_SECONDS),
        )

        # Warm timeout escalates slice_seconds on the next attempt AND keeps the working escalated
        # budget on subsequent turn ends (never dropping back to 2 s and failing every turn).
        a_esc = _make_agent(self.root, 'esc', str(uuid4()), self.work / 's3')
        (a_esc / normalized_store.STORE_DIR).mkdir(parents=True, exist_ok=True)
        write_json(
            a_esc / normalized_store.STORE_DIR / 'conversations.json',
            {'schema': normalized_store.STORE_SCHEMA, 'sessions': {}, 'conversations': {}},
        )
        esc_budgets: list[float | None] = []
        esc_logs: list[str] = []
        esc_done = threading.Event()

        def esc_slice(root, process, scope, directory, stopping, *, slice_seconds=None):
            if directory == a_esc:
                esc_budgets.append(slice_seconds)
                if len(esc_budgets) == 1:
                    return None, 'e', 'TimeoutError'
                if len(esc_budgets) == 2:
                    # Simulate a new turn end via status_changed_at change.
                    write_json(a_esc / 'runtime.json', {
                        'launch_id': 'launch-1', 'state': 'running', 'status': 'idle',
                        'status_changed_at': '2026-12-13T12:05:00Z',
                    })
                    return None, 'd', ''
                esc_done.set()
            return None, 'd', ''

        stop_esc = threading.Event()
        with patch.object(normalized_sync, 'POLL_SECONDS', 0.02), \
             patch.object(normalized_sync, 'SETTLE_SECONDS', 0.0), \
             patch.object(normalized_sync, 'ERROR_BACKOFF_MIN', 0.03), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=esc_slice):
            t_esc = threading.Thread(
                target=normalized_sync.run_loop, args=(self.root, stop_esc, lambda _r, m: esc_logs.append(m)), daemon=True)
            t_esc.start()
            try:
                self.assertTrue(esc_done.wait(2.0), f'escalation did not complete: {esc_budgets}')
            finally:
                stop_esc.set()
                t_esc.join(timeout=2.0)
        self.assertEqual(esc_budgets[0], normalized_sync.SLICE_SECONDS)
        self.assertGreater(esc_budgets[1], esc_budgets[0])
        self.assertEqual(esc_budgets[2], esc_budgets[1])
        self.assertEqual(len(esc_logs), 1)

        # Idle runtime.json rewrites (recovery_snapshot / observed_at) and active turns (in_turn/working)
        # do NOT trigger syncs until status_changed_at or native_session_id actually changes.
        a_idle = _make_agent(self.root, 'idle-codex', str(uuid4()), self.work / 's-idle')
        write_json(a_idle / 'runtime.json', {
            'launch_id': 'launch-1', 'state': 'running', 'status': 'idle',
            'status_changed_at': '2026-12-13T10:00:00Z', 'observed_at': '2026-12-13T10:00:01Z',
        })
        idle_calls = [0]
        first_idle_done = threading.Event()
        turn_ended_done = threading.Event()

        def idle_slice(root, process, scope, directory, stopping, *, slice_seconds=None):
            if directory == a_idle:
                idle_calls[0] += 1
                if idle_calls[0] == 1:
                    first_idle_done.set()
                elif idle_calls[0] >= 2:
                    turn_ended_done.set()
            return None, 'd', ''

        stop_idle2 = threading.Event()
        with patch.object(normalized_sync, 'POLL_SECONDS', 0.02), \
             patch.object(normalized_sync, 'SETTLE_SECONDS', 0.0), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=idle_slice):
            t_i = threading.Thread(
                target=normalized_sync.run_loop, args=(self.root, stop_idle2, lambda *_: None), daemon=True)
            t_i.start()
            try:
                self.assertTrue(first_idle_done.wait(2.0))
                # Rewrite runtime.json repeatedly with recovery_snapshot / observed_at only -> 0 extra slices.
                for k in range(3):
                    write_json(a_idle / 'runtime.json', {
                        'launch_id': 'launch-1', 'state': 'running', 'status': 'idle',
                        'status_changed_at': '2026-12-13T10:00:00Z',
                        'observed_at': f'2026-12-13T10:00:0{k + 2}Z',
                        'recovery_snapshot': {'n': k},
                    })
                    time.sleep(0.04)
                # Entering a turn (status='working', in_turn=True) -> still 0 extra slices while in turn.
                write_json(a_idle / 'runtime.json', {
                    'launch_id': 'launch-1', 'state': 'running', 'status': 'working', 'in_turn': True,
                    'status_changed_at': '2026-12-13T10:01:00Z',
                })
                time.sleep(0.08)
                self.assertEqual(idle_calls[0], 1, f'idle rewrites or in-turn state triggered unwanted sync: {idle_calls[0]}')
                # Turn finishes (idle + new status_changed_at) -> triggers exactly 1 new slice.
                write_json(a_idle / 'runtime.json', {
                    'launch_id': 'launch-1', 'state': 'running', 'status': 'idle',
                    'status_changed_at': '2026-12-13T10:02:00Z',
                })
                self.assertTrue(turn_ended_done.wait(2.0), 'turn end did not trigger sync')
                # Idle /clear changes native_session_id WITHOUT changing status_changed_at -> still triggers sync.
                clear_done = threading.Event()
                prev_calls = idle_calls[0]
                props_idle = json.loads((a_idle / 'properties.json').read_text(encoding='utf-8'))
                write_json(a_idle / 'properties.json', {**props_idle, 'native_session_id': str(uuid4())})
                deadline_clr = time.monotonic() + 2.0
                while idle_calls[0] == prev_calls and time.monotonic() < deadline_clr:
                    time.sleep(0.01)
                self.assertGreater(idle_calls[0], prev_calls, 'idle /clear native_session_id change did not trigger sync')
            finally:
                stop_idle2.set()
                t_i.join(timeout=2.0)

        # Damaged properties.json / runtime.json returns 'e:<ClassName>' so it backs off and logs once.
        (a_ok / 'properties.json').write_text('{corrupt', encoding='utf-8')
        damaged_reply = normalized_sync._sync_agent_once(self.root, a_ok)
        self.assertTrue(damaged_reply.startswith('e:'), f'expected error reply for damaged record, got {damaged_reply!r}')

    def test_worker_killed_mid_slice_resumes_and_previous_session_gets_slice(self):
        """A worker killed between batch 1 and batch 2 resumes without lost or doubled entries, and the previous session in sessions.jsonl gets its slice."""
        nid_prev = str(uuid4())
        nid = str(uuid4())
        storage = self.work / 'store-res'
        agent_dir = _make_agent(self.root, 'resumer', nid_prev, storage)
        agents.rebind_session(self.root, agent_dir.name, nid_prev, nid, 'clear', 'launch-1', home=str(storage))

        class _TwoBatchAdapter:
            name = 'claude'
            family = 'claude'
            storage_env = ('CLAUDE_CONFIG_DIR',)

            def __init__(self):
                self.seen_nids: list[str] = []

            def normalize_incremental(self, request: NormalizeIncrementalRequest, *, reader=None):
                self.seen_nids.append(request.session.native_id)
                if request.session.native_id == nid_prev:
                    if request.state:
                        return NormalizeIncrementalResult(state=request.state)
                    return NormalizeIncrementalResult(
                        turns=(NormalizedTurnMeta(id='tp', kind='prompt', source='person'),),
                        rows=(NormalizedRowRecord(
                            native_row='rp', turn_id='tp',
                            entries=(nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='prev'),)), role='user', ref='rp'),),
                        ),),
                        state={'p': 1},
                        has_more=False,
                    )
                cursor = (request.state or {}).get('step', 0)
                if cursor == 0:
                    return NormalizeIncrementalResult(
                        turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                        rows=(
                            NormalizedRowRecord(
                                native_row='r1', turn_id='t1',
                                entries=(nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='first'),)), role='user', ref='r1'),),
                            ),
                        ),
                        state={'step': 1},
                        has_more=True,
                    )
                if cursor == 1:
                    return NormalizeIncrementalResult(
                        turns=(NormalizedTurnMeta(id='t2', kind='prompt', source='person'),),
                        rows=(
                            NormalizedRowRecord(
                                native_row='r2', turn_id='t2',
                                entries=(nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='second'),)), role='user', ref='r2'),),
                            ),
                        ),
                        state={'step': 2},
                        has_more=False,
                    )
                return NormalizeIncrementalResult(state={'step': 2}, has_more=False)

        adapter = _TwoBatchAdapter()
        with patch('multiverse.harnesses.load', return_value=adapter):
            code1 = normalized_sync._sync_agent_once(self.root, agent_dir)
            self.assertEqual(code1, 'm')

            reg = json.loads((agent_dir / normalized_store.STORE_DIR / 'conversations.json').read_text())
            conv_id = reg['sessions'][f'claude:{nid}']
            with open(agent_dir / normalized_store.STORE_DIR / conv_id / 'log.jsonl', 'ab') as fh:
                fh.write(b'{"op":"entry","truncated_by_kill":')

            # Slice 2 finishes current session AND runs the best-effort slice on the previous session nid_prev.
            code2 = normalized_sync._sync_agent_once(self.root, agent_dir)
            self.assertEqual(code2, 'd')
            self.assertIn(nid_prev, adapter.seen_nids)

            page = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in page.transcript.turns], ['t1', 't2'])
            self.assertEqual([e.ref for t in page.transcript.turns for e in t.entries], ['r1', 'r2'])

    def test_option_a_runner_end_catch_up_covers_all_switches_resumes_and_skips_replaced(self):
        """Without a host, callbacks/native/navigation switches do zero sync (keeping callbacks free and runner memory lean); launch_sessions captures every switched-away and final session owned by that launch for bounded resumable catch-up at shutdown, never touching a replacement launch."""
        from multiverse.harnesses.types import ObservedBinding
        from multiverse.runtime import native, navigation
        from multiverse.store import read as read_json

        nid1, nid2, nid3, nid4, nid5 = (str(uuid4()) for _ in range(5))
        storage = self.work / 'store-opt-a'
        agent_dir = _make_agent(self.root, 'opt-a', nid1, storage)
        (agent_dir / '.launch.lock').touch()

        class _CountingAdapter:
            name = 'claude'
            family = 'claude'
            storage_env = ('CLAUDE_CONFIG_DIR',)

            def __init__(self):
                self.synced_nids: list[str] = []
                self.observed_target: str | None = None
                self.multi_batch_nid: str | None = None
                self.expire_step1 = False

            def observed_binding(self, session):
                if self.observed_target is not None:
                    return ObservedBinding(native_id=self.observed_target, home=str(storage), evidence='test-switch')
                return None

            def normalize_incremental(self, request: NormalizeIncrementalRequest, *, reader=None):
                nid = request.session.native_id
                self.synced_nids.append(nid)
                if nid == self.multi_batch_nid:
                    step = (request.state or {}).get('step', 0)
                    if step == 0:
                        return NormalizeIncrementalResult(
                            turns=(NormalizedTurnMeta(id='tb1', kind='prompt', source='person'),),
                            rows=(NormalizedRowRecord(
                                native_row='b1', turn_id='tb1',
                                entries=(nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='part1'),)), role='user', ref='b1'),),
                            ),),
                            state={'step': 1},
                            has_more=True,
                        )
                    if step == 1:
                        if self.expire_step1:
                            self.expire_step1 = False
                            raise normalized_sync.transcripts._ReadDeadline('bounded end timeout')
                        return NormalizeIncrementalResult(
                            turns=(NormalizedTurnMeta(id='tb2', kind='prompt', source='person'),),
                            rows=(NormalizedRowRecord(
                                native_row='b2', turn_id='tb2',
                                entries=(nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='part2'),)), role='user', ref='b2'),),
                            ),),
                            state={'step': 2},
                            has_more=False,
                        )
                    return NormalizeIncrementalResult(state=request.state)
                if request.state:
                    return NormalizeIncrementalResult(state=request.state)
                return NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(
                        native_row=f'{nid}:1', turn_id='t1',
                        entries=(nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='hi'),)), role='user', ref='r1'),),
                    ),),
                    state={'done': True},
                )

        adapter = _CountingAdapter()
        with patch('multiverse.harnesses.load', return_value=adapter), \
             patch.object(host, 'running', return_value=False):
            # 1. Detected switch (runtime/native.py), Codex navigation (runtime/navigation.py), and
            #    callback /clear (agents.rebind_session) all do ZERO sync under locks or callbacks.
            adapter.observed_target = nid2
            native.session_snapshot(
                self.root, agent_dir,
                read_json(agent_dir / 'properties.json'),
                read_json(agent_dir / 'runtime.json'),
                adapter=adapter,
            )
            adapter.observed_target = None

            rt_nav = read_json(agent_dir / 'runtime.json')
            write_json(agent_dir / 'runtime.json', {
                **rt_nav,
                'navigation': {
                    'id': 'nav-1', 'state': 'admitted', 'previous': nid2, 'target': nid3,
                    'reason': 'resume', 'home': str(storage.resolve()),
                },
            })
            navigation.commit(self.root, agent_dir, 'launch-1', {
                'token': 'nav-1', 'target': nid3, 'home': str(storage.resolve()),
            })

            agents.rebind_session(self.root, agent_dir.name, nid3, nid4, 'clear', 'launch-1', home=str(storage))
            self.assertEqual(adapter.synced_nids, [])

            # 2. At launch end, launch_sessions captures ALL four sessions (nid1..nid4), and
            #    catch_up_launch_if_no_host catches them up outside locks; a mid-sync timeout keeps
            #    committed batch 1 on disk so the next read resumes at batch 2 cleanly.
            adapter.multi_batch_nid = nid4
            adapter.expire_step1 = True
            l1_sessions = normalized_sync.launch_sessions(agent_dir, 'launch-1')
            self.assertEqual([s.native_id for s in l1_sessions], [nid1, nid2, nid3, nid4])
            normalized_sync.catch_up_launch_if_no_host(self.root, agent_dir, l1_sessions, timeout=5.0)
            self.assertEqual(adapter.synced_nids[:4], [nid1, nid2, nid3, nid4])
            reg = read_json(agent_dir / normalized_store.STORE_DIR / 'conversations.json')
            for nid in (nid1, nid2, nid3, nid4):
                self.assertIn(f'claude:{nid}', reg['sessions'])
            page = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in page.transcript.turns], ['tb1', 'tb2'])

            # 3. Replacement launch ('launch-2', nid5): launch-1's launch_sessions NEVER includes nid5,
            #    and catch_up_launch_if_no_host skips immediately when a plugin host is running.
            write_json(agent_dir / 'runtime.json', {'launch_id': 'launch-2', 'state': 'running', 'status': 'idle'})
            agents._rebind_session(self.root, agent_dir, nid4, nid5, 'resume', 'launch-2', home=str(storage))
            l1_after_replace = normalized_sync.launch_sessions(agent_dir, 'launch-1')
            self.assertNotIn(nid5, [s.native_id for s in l1_after_replace])
            self.assertEqual(normalized_sync.launch_sessions(agent_dir, 'launch-0'), ())
            before_count = len(adapter.synced_nids)
            with patch.object(host, 'running', return_value=True):
                self.assertFalse(normalized_sync.catch_up_launch_if_no_host(self.root, agent_dir, l1_after_replace))
                self.assertEqual(len(adapter.synced_nids), before_count)

            # 4. Verify runner.py's launch-end cleanup wires launch_sessions + catch_up_launch_if_no_host.
            from multiverse.runtime import attachments, registration, runner
            launch_dir = agent_dir / 'launches' / 'launch-end-wire'
            launch_dir.mkdir(parents=True, exist_ok=True)
            write_json(agent_dir / 'runtime.json', {
                'launch_id': launch_dir.name, 'state': 'starting', 'status': 'unknown',
            })
            write_json(launch_dir / 'request.json', {
                'schema': 1, 'argv': [sys.executable, '-c', 'import sys; sys.exit(0)'],
                'cwd': str(self.work), 'env': {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_DIR': str(agent_dir)},
            })
            wired_calls: list[tuple[Path, Path, tuple]] = []
            with patch.object(sys, 'argv', ['runner', str(launch_dir)]), \
                 patch.object(registration, 'wait_for_release', lambda *a, **kw: None), \
                 patch.object(normalized_sync, 'catch_up_launch_if_no_host',
                              side_effect=lambda r, d, s, **kw: wired_calls.append((r, d, s)) or True), \
                 patch.object(attachments, 'begin', lambda *a, **kw: None), \
                 patch.object(attachments, 'finish', lambda *a, **kw: None):
                runner.main()
            self.assertEqual(len(wired_calls), 1)
            self.assertEqual(wired_calls[0][1], agent_dir)
            self.assertEqual([s.native_id for s in wired_calls[0][2]], [nid5])

    def test_sync_once_treats_nonretryable_unavailable_as_done_and_backs_off_repeated_busy(self):
        """Unavailable sources finish, unreadable Codex rollouts fail without retry, and repeated busy replies back off."""
        import sqlite3
        from multiverse import harnesses
        from multiverse.runtime import normalization, transcripts

        class _StubAdapter:
            name = 'codex'

            def normalize_incremental(self, request, *, reader=None):
                raise AssertionError('patched')

        agent_dir = _make_agent(self.root, 'forked', str(uuid4()), self.work / 's-fork')
        adapter = _StubAdapter()
        with patch.object(harnesses, 'load', return_value=adapter):
            for err, expected in (
                (transcripts.Unavailable('forked rollout', state='unavailable'), 'd'),
                (transcripts.Unavailable('unsupported format', state='unsupported'), 'd'),
                (transcripts.Unavailable('busy', state='unavailable', retry=True), 'b'),
                (transcripts.Unavailable('corrupt', state='error'), 'e:Unavailable'),
            ):
                with patch.object(normalized_store, 'sync_session_slice', side_effect=err):
                    self.assertEqual(normalized_sync._sync_agent_once(self.root, agent_dir), expected)

        # Real Codex adapter on a rewound rollout whose ancestor is missing (view state='error', retry=False):
        # _sync_agent_once must return 'e:Unavailable' and read_normalized must raise retry=False with Codex's reason.
        write_json(self.root / 'harnesses' / 'codex' / 'harness.json', {'schema': 2, 'adapter': 'codex'})
        codex_home = self.work / 'codex-bad-home'
        codex_home.mkdir()
        codex_nid = str(uuid4())
        rollout_dir = codex_home / 'sessions' / '2026' / '12' / '13'
        rollout_dir.mkdir(parents=True)
        rollout_path = rollout_dir / f'rollout-2026-12-13T10-00-00-{codex_nid}.jsonl'
        header = {
            'timestamp': '2026-12-13T10:00:00Z',
            'type': 'session_meta',
            'payload': {
                'id': codex_nid,
                'cwd': str(self.work),
                'timestamp': '2026-12-13T10:00:00Z',
                'history_base': {'thread_id': str(uuid4()), 'end_ordinal_exclusive': 4, 'end_byte_offset': 100},
            },
        }
        rollout_path.write_text(json.dumps(header) + '\n', encoding='utf-8')
        conn = sqlite3.connect(codex_home / 'state_5.sqlite')
        try:
            conn.execute('CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, archived INTEGER DEFAULT 0)')
            conn.execute('INSERT INTO threads (id, rollout_path, archived) VALUES (?, ?, 0)', (codex_nid, str(rollout_path)))
            conn.commit()
        finally:
            conn.close()
        bad_dir = _make_agent(self.root, 'codex-bad', codex_nid, codex_home, harness='codex')
        self.assertEqual(normalized_sync._sync_agent_once(self.root, bad_dir), 'e:Unavailable')
        with self.assertRaises(transcripts.Unavailable) as bad_err:
            normalization.read_normalized(self.root, bad_dir)
        self.assertEqual((bad_err.exception.state, bad_err.exception.retry), ('error', False))
        self.assertTrue(str(bad_err.exception))

        # Repeated 'b' replies back off exponentially after BUSY_BACKOFF_AFTER tries in a row (capped at BUSY_RETRY_MAX).
        busy_dir = _make_agent(self.root, 'busy-loop', str(uuid4()), self.work / 's-busy')
        busy_times: list[float] = []
        busy_clock = _FakeStopClock()

        def busy_slice(root, process, scope, directory, stopping, *, slice_seconds=None):
            if directory == busy_dir:
                busy_times.append(busy_clock.monotonic())
                if len(busy_times) >= 7:
                    busy_clock.set()
                    return None, 'd', ''
                return None, 'b', ''
            return None, 'd', ''

        with patch.object(normalized_sync.time, 'monotonic', side_effect=busy_clock.monotonic), \
             patch.object(normalized_sync, 'POLL_SECONDS', 0.125), \
             patch.object(normalized_sync, 'SETTLE_SECONDS', 0.0), \
             patch.object(normalized_sync, 'BUSY_RETRY_SECONDS', 0.25), \
             patch.object(normalized_sync, 'BUSY_BACKOFF_AFTER', 3), \
             patch.object(normalized_sync, 'BUSY_RETRY_MAX', 1.0), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=busy_slice):
            normalized_sync.run_loop(self.root, busy_clock, lambda *a: None)
        gaps = [busy_times[i] - busy_times[i - 1] for i in range(1, len(busy_times))]
        # First 3 retries wait 0.25 s; 4th doubles to 0.5 s; 5th doubles to 1.0 s; 6th caps at BUSY_RETRY_MAX (1.0 s).
        self.assertEqual(gaps, [0.25, 0.25, 0.25, 0.5, 1.0, 1.0], f'unexpected busy backoff intervals: {gaps}')

        # Over 1,100 consecutive 'b' replies must never raise OverflowError and kill run_loop.
        over_dir = _make_agent(self.root, 'busy-overflow', str(uuid4()), self.work / 's-over')
        over_count = [0]
        over_done = threading.Event()

        def over_slice(root, process, scope, directory, stopping, *, slice_seconds=None):
            if directory == over_dir:
                over_count[0] += 1
                if over_count[0] >= 1100:
                    over_done.set()
                    return None, 'd', ''
                return None, 'b', ''
            return None, 'd', ''

        stop_over = threading.Event()
        with patch.object(normalized_sync, 'POLL_SECONDS', 1e-6), \
             patch.object(normalized_sync, 'SETTLE_SECONDS', 0.0), \
             patch.object(normalized_sync, 'BUSY_RETRY_SECONDS', 1e-6), \
             patch.object(normalized_sync, 'BUSY_RETRY_MAX', 1e-6), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=over_slice):
            t_over = threading.Thread(
                target=normalized_sync.run_loop, args=(self.root, stop_over, lambda *a: None), daemon=True)
            t_over.start()
            try:
                self.assertTrue(over_done.wait(5.0), f'run_loop stopped before 1100 busy replies: {over_count[0]}')
                self.assertTrue(t_over.is_alive())
            finally:
                stop_over.set()
                t_over.join(timeout=2.0)

    def test_turn_end_resets_busy_and_error_backoff(self):
        """A changed sync_key (finished turn or new session) clears busy and error backoff instead of waiting up to 5 minutes."""
        for fail_code, fail_detail in (('b', ''), ('e', 'Unavailable')):
            ag = _make_agent(self.root, f'reset-{fail_code}', str(uuid4()), self.work / f's-reset-{fail_code}')
            write_json(ag / 'runtime.json', {
                'launch_id': 'launch-1', 'state': 'running', 'status': 'idle',
                'status_changed_at': '2026-12-13T10:00:00Z',
            })
            seen = [0]
            backed_off = threading.Event()
            woke_after_turn = threading.Event()

            def reset_slice(root, process, scope, directory, stopping, *, slice_seconds=None):
                if directory == ag:
                    seen[0] += 1
                    if seen[0] == 1:
                        backed_off.set()
                        return None, fail_code, fail_detail
                    woke_after_turn.set()
                    return None, 'd', ''
                return None, 'd', ''

            stop_ev = threading.Event()
            with patch.object(normalized_sync, 'POLL_SECONDS', 0.01), \
                 patch.object(normalized_sync, 'SETTLE_SECONDS', 0.0), \
                 patch.object(normalized_sync, 'BUSY_RETRY_SECONDS', 30.0), \
                 patch.object(normalized_sync, 'BUSY_BACKOFF_AFTER', 0), \
                 patch.object(normalized_sync, 'BUSY_RETRY_MAX', 60.0), \
                 patch.object(normalized_sync, 'ERROR_BACKOFF_MIN', 60.0), \
                 patch.object(normalized_sync, '_run_slice_on_worker', side_effect=reset_slice):
                t = threading.Thread(
                    target=normalized_sync.run_loop, args=(self.root, stop_ev, lambda *_: None), daemon=True)
                t.start()
                try:
                    self.assertTrue(backed_off.wait(2.0), f'{fail_code}: never reached backoff')
                    time.sleep(0.04)
                    self.assertEqual(seen[0], 1, f'{fail_code}: retried during 60 s backoff on same sync_key')
                    # Turn ends (new status_changed_at): must wake immediately, not wait out the 60 s backoff.
                    write_json(ag / 'runtime.json', {
                        'launch_id': 'launch-1', 'state': 'running', 'status': 'idle',
                        'status_changed_at': '2026-12-13T10:05:00Z',
                    })
                    self.assertTrue(woke_after_turn.wait(1.0), f'{fail_code}: finished turn waited on old backoff')
                finally:
                    stop_ev.set()
                    t.join(timeout=2.0)

        # Repeated failures across several status_changed_at values retry once per turn but log only once until a success clears it.
        ag_log = _make_agent(self.root, 'log-once', str(uuid4()), self.work / 's-log-once')
        write_json(ag_log / 'runtime.json', {
            'launch_id': 'launch-1', 'state': 'running', 'status': 'idle',
            'status_changed_at': '2026-12-13T11:00:00Z',
        })
        log_lines: list[str] = []
        tries = [0]
        reply_mode = ['e']
        hit = threading.Event()

        def log_once_slice(root, process, scope, directory, stopping, *, slice_seconds=None):
            if directory == ag_log:
                tries[0] += 1
                hit.set()
                if reply_mode[0] == 'e':
                    return None, 'e', 'Unavailable'
                return None, 'd', ''
            return None, 'd', ''

        stop_log = threading.Event()
        with patch.object(normalized_sync, 'POLL_SECONDS', 0.01), \
             patch.object(normalized_sync, 'SETTLE_SECONDS', 0.0), \
             patch.object(normalized_sync, 'ERROR_BACKOFF_MIN', 60.0), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=log_once_slice):
            t_log = threading.Thread(
                target=normalized_sync.run_loop, args=(self.root, stop_log, lambda _r, m: log_lines.append(m)), daemon=True)
            t_log.start()
            try:
                self.assertTrue(hit.wait(2.0))
                for k in range(1, 4):
                    hit.clear()
                    write_json(ag_log / 'runtime.json', {
                        'launch_id': 'launch-1', 'state': 'running', 'status': 'idle',
                        'status_changed_at': f'2026-12-13T11:0{k}:00Z',
                    })
                    self.assertTrue(hit.wait(1.0), f'turn {k} did not retry')
                self.assertEqual(tries[0], 4)
                self.assertEqual(len(log_lines), 1)
                # A success clears logged_kinds, so a later recurrence of the same error logs once again.
                reply_mode[0] = 'd'
                hit.clear()
                write_json(ag_log / 'runtime.json', {
                    'launch_id': 'launch-1', 'state': 'running', 'status': 'idle',
                    'status_changed_at': '2026-12-13T11:05:00Z',
                })
                self.assertTrue(hit.wait(1.0))
                time.sleep(0.03)
                reply_mode[0] = 'e'
                hit.clear()
                write_json(ag_log / 'runtime.json', {
                    'launch_id': 'launch-1', 'state': 'running', 'status': 'idle',
                    'status_changed_at': '2026-12-13T11:06:00Z',
                })
                self.assertTrue(hit.wait(1.0))
                time.sleep(0.03)
                self.assertEqual(len(log_lines), 2)
            finally:
                stop_log.set()
                t_log.join(timeout=2.0)

    def test_clear_with_absent_new_file_finishes_previous_session_and_keeps_backoff(self):
        """After /clear before the new session has a native file, the lane must finish syncing the previous session through its last row without disturbing exponential busy backoff for the missing current file."""
        from multiverse import harnesses
        from multiverse.harnesses.types import (
            NormalizedRowRecord, NormalizedTurnMeta, NormalizeIncrementalResult,
            SessionHandle, TranscriptUnavailable as AdapterUnavailable,
        )
        from multiverse import normalized_transcript as nt
        from multiverse.runtime import transcripts
        from multiverse.universe import sessions

        prev_nid = str(uuid4())
        new_nid = str(uuid4())
        storage = self.work / 'clear-store'
        storage.mkdir(parents=True, exist_ok=True)
        ag = _make_agent(self.root, 'cleared', prev_nid, storage, harness='claude')
        # Switch from prev_nid -> new_nid via real session lineage (simulating /clear).
        sessions.transition(self.root, ag, prev_nid, new_nid, 'clear', 'launch-1', str(storage))

        # Fake incremental adapter: new_nid has no file yet; prev_nid has two batches of rows left.
        class _ClearAdapter:
            name = 'claude'
            family = 'claude'
            storage_env = ()
            settings: dict = {}
            spec: dict = {}

            def __init__(self):
                self.current_retry = True
                self.prev_batches = [
                    NormalizeIncrementalResult(
                        turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                        rows=(NormalizedRowRecord(
                            native_row='r1', turn_id='t1',
                            entries=(nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='first'),)), role='user', ref='r1'),),
                        ),),
                        state={'step': 1},
                        has_more=True,
                    ),
                    NormalizeIncrementalResult(
                        rows=(NormalizedRowRecord(
                            native_row='r2', turn_id='t1',
                            entries=(nt.Entry(body=nt.Text(parts=(nt.TextPart(text='last'),)), role='assistant', ref='r2'),),
                        ),),
                        state={'step': 2},
                        has_more=False,
                    ),
                ]

            def normalize_incremental(self, request, *, reader=None):
                if request.session.native_id == new_nid:
                    raise AdapterUnavailable('new session file absent', state='unavailable',
                                             retry=self.current_retry, native_absent=True)
                if request.session.native_id == prev_nid:
                    if self.prev_batches:
                        return self.prev_batches.pop(0)
                    return NormalizeIncrementalResult(state=request.state, has_more=False)
                return NormalizeIncrementalResult(state=request.state)

        adapter = _ClearAdapter()
        clock = _FakeStopClock()
        call_times: list[float] = []
        call_codes: list[str] = []

        def run_in_process(root, process, scope, directory, stopping, *, slice_seconds=None):
            code = normalized_sync._sync_agent_once(scope, directory, slice_seconds=slice_seconds)
            if directory == ag:
                call_times.append(clock.monotonic())
                call_codes.append(code)
                if len(call_codes) >= 7:
                    clock.set()
            return None, code, ''

        with patch.object(harnesses, 'load', return_value=adapter), \
             patch.object(normalized_sync.time, 'monotonic', side_effect=clock.monotonic), \
             patch.object(normalized_sync, 'POLL_SECONDS', 0.125), \
             patch.object(normalized_sync, 'SETTLE_SECONDS', 0.0), \
             patch.object(normalized_sync, 'BUSY_RETRY_SECONDS', 0.25), \
             patch.object(normalized_sync, 'BUSY_BACKOFF_AFTER', 3), \
             patch.object(normalized_sync, 'BUSY_RETRY_MAX', 1.0), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=run_in_process):
            normalized_sync.run_loop(self.root, clock, lambda *_: None)

        # Slice 0 stores prev batch 1 ('m', immediate re-queue at gap 0.0); slice 1 stores prev batch 2 ('b');
        # slices 2..6 see prev caught up and keep exact busy backoff for the missing new file.
        self.assertEqual(call_codes, ['m', 'b', 'b', 'b', 'b', 'b', 'b'])
        gaps = [call_times[i] - call_times[i - 1] for i in range(1, len(call_times))]
        self.assertEqual(gaps, [0.0, 0.25, 0.25, 0.25, 0.5, 1.0])
        self.assertEqual(adapter.prev_batches, [])
        # Verify prev_nid was stored through its last row r2 while new_nid still has no file.
        prev_gen = transcripts._generation(SessionHandle(
            agent_id=ag.name, harness='claude', native_id=prev_nid,
            home=str(storage), workspace=str(self.work),
        ))
        with patch.object(harnesses, 'load', return_value=adapter):
            stored_prev = normalization.read_normalized(self.root, ag, generation=prev_gen)
        self.assertEqual([e.ref for t in stored_prev.transcript.turns for e in t.entries], ['r1', 'r2'])

        # Stopped agent whose adapter still reports retry=True, native_absent=True (like Claude)
        # must finish prev_nid, settle to 'd', and NOT be retried by run_loop until the sync key changes.
        write_json(ag / 'runtime.json', {
            'launch_id': 'launch-1', 'state': 'stopped', 'status': 'stopped',
            'stopped_at': '2026-12-13T12:00:00Z',
        })
        adapter.current_retry = True
        adapter.prev_batches.append(NormalizeIncrementalResult(
            rows=(NormalizedRowRecord(
                native_row='r3', turn_id='t1',
                entries=(nt.Entry(body=nt.Text(parts=(nt.TextPart(text='tail'),)), role='assistant', ref='r3'),),
            ),),
            state={'step': 3},
            has_more=False,
        ))
        stop_clock = _FakeStopClock()
        stopped_calls: list[str] = []

        def run_stopped(root, process, scope, directory, stopping, *, slice_seconds=None):
            code = normalized_sync._sync_agent_once(scope, directory, slice_seconds=slice_seconds)
            if directory == ag:
                stopped_calls.append(code)
            return None, code, ''

        orig_wait = stop_clock.wait
        polls = [0]

        def stop_after_polls(timeout=None):
            polls[0] += 1
            if polls[0] == 4:
                # Starting the agent changes the sync key and triggers a new try.
                write_json(ag / 'runtime.json', {
                    'launch_id': 'launch-2', 'state': 'running', 'status': 'idle',
                    'status_changed_at': '2026-12-13T12:05:00Z',
                })
            elif polls[0] >= 6:
                stop_clock.set()
            return orig_wait(timeout)

        with patch.object(harnesses, 'load', return_value=adapter), \
             patch.object(normalized_sync.time, 'monotonic', side_effect=stop_clock.monotonic), \
             patch.object(stop_clock, 'wait', side_effect=stop_after_polls), \
             patch.object(normalized_sync, 'POLL_SECONDS', 0.25), \
             patch.object(normalized_sync, 'SETTLE_SECONDS', 0.0), \
             patch.object(normalized_sync, '_run_slice_on_worker', side_effect=run_stopped):
            normalized_sync.run_loop(self.root, stop_clock, lambda *_: None)
        # First poll finishes r3 and settles ('d'), polls 2-3 do not retry, restart triggers one new try ('b').
        self.assertEqual(stopped_calls, ['d', 'b'])
        self.assertEqual(adapter.prev_batches, [])


if __name__ == '__main__':
    unittest.main()
