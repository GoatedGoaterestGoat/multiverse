from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from native_processes import PrivateDaemonGroups, PrivateProcessGroup


class PrivateProcessGroupTest(unittest.TestCase):
    def test_private_group_close_signals_only_proven_members(self):
        """PrivateProcessGroup.close signals only proven live members of a separate group; fragile because every agent
        runs as the same user, so a wrong killpg takes down the test runner or another agent (4a756dc)."""
        with self.subTest("the caller's own group"):
            with patch('native_processes.os.killpg', side_effect=AssertionError('must not signal')):
                with self.assertRaisesRegex(AssertionError, 'separate process group'):
                    PrivateProcessGroup(os.getpid())
        with self.subTest('a failed process observation'):
            process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                       stdin=subprocess.DEVNULL, start_new_session=True)
            group = PrivateProcessGroup(process.pid)
            try:
                with patch('native_processes.subprocess.check_output',
                           side_effect=subprocess.CalledProcessError(1, ['ps'])), \
                        patch('native_processes.os.killpg') as signal_group:
                    with self.assertRaises(subprocess.CalledProcessError):
                        group.close()
                    signal_group.assert_not_called()
                    self.assertFalse(group.closed)
            finally:
                group.close(reap=process.poll)
                process.wait(timeout=5)
        for observation in ('one timeout', 'persistent timeout', 'timeout after signal', 'late inventory'):
            with self.subTest(observation=observation):
                process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                           stdin=subprocess.DEVNULL, start_new_session=True)
                group = PrivateProcessGroup(process.pid)
                query = subprocess.check_output
                clock, queries = [0.0], []
                def observe(*args, **kwargs):
                    queries.append(kwargs['timeout'])
                    if observation == 'persistent timeout':
                        self.assertLessEqual(len(queries), 6, 'Observation retry deadline was reset')
                    if (observation == 'persistent timeout'
                            or observation == 'timeout after signal' and len(queries) > 1
                            or observation == 'one timeout' and len(queries) == 1):
                        clock[0] += kwargs['timeout']
                        raise subprocess.TimeoutExpired(args[0], kwargs['timeout'])
                    output = query(*args, **kwargs)
                    clock[0] += 31 if observation == 'late inventory' else 4 if observation == 'timeout after signal' else .01
                    return output
                try:
                    with patch('native_processes.subprocess.check_output', side_effect=observe), \
                            patch('native_processes.time', SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep)), \
                            patch('native_processes.os.killpg',
                                  wraps=None if observation == 'timeout after signal' else os.killpg) as signal_group:
                        if observation != 'one timeout':
                            with self.assertRaises(subprocess.TimeoutExpired):
                                group.close(reap=process.poll)
                            if observation in ('persistent timeout', 'late inventory'):
                                signal_group.assert_not_called()
                            else:
                                signal_group.assert_called_once_with(group.pgid, signal.SIGTERM)
                            self.assertFalse(group.closed, 'Unknown is not an empty group')
                            if observation == 'late inventory':
                                self.assertEqual(queries, [5])
                            else:
                                self.assertLessEqual(clock[0], 30)
                        else:
                            group.close(reap=process.poll)
                            self.assertTrue(group.closed)
                            self.assertTrue(signal_group.called)
                            self.assertTrue(all(call.args[0] == group.pgid
                                                for call in signal_group.call_args_list))
                        if observation != 'late inventory':
                            self.assertGreater(len(queries), 1)
                        if observation in ('persistent timeout', 'timeout after signal'):
                            self.assertLessEqual(len(queries), 8)
                        self.assertTrue(all(0 < value <= 5 for value in queries))
                finally:
                    group.close(reap=process.poll)
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=5)
        with self.subTest('a group of zombies only'):
            if not hasattr(os, 'fork'):
                self.skipTest('POSIX process states required')
            with tempfile.TemporaryDirectory(prefix='mv2-native-zombie-') as directory:
                ready, release = Path(directory) / 'ready', Path(directory) / 'release'
                supervisor = subprocess.Popen([sys.executable, '-c',
                    'import os,pathlib,sys,time\n'
                    'child=os.fork()\n'
                    'if child == 0:\n'
                    ' os.setsid()\n'
                    ' ready=pathlib.Path(sys.argv[1])\n'
                    ' pending=ready.with_suffix(".pending")\n'
                    ' pending.write_text(str(os.getpid()))\n'
                    ' pending.replace(ready)\n'
                    ' while not pathlib.Path(sys.argv[2]).exists(): time.sleep(.01)\n'
                    ' os._exit(0)\n'
                    'sys.stdin.read()\n'
                    'os.waitpid(child,0)\n', str(ready), str(release)],
                    stdin=subprocess.PIPE, start_new_session=True)
                try:
                    deadline = time.monotonic() + 5
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertTrue(ready.exists(), 'Private child did not start')
                    child = int(ready.read_text())
                    group = PrivateProcessGroup(child)
                    release.touch()
                    while time.monotonic() < deadline:
                        state = subprocess.check_output(['ps', '-p', str(child), '-o', 'stat='],
                            stdin=subprocess.DEVNULL, text=True, timeout=2).strip()
                        if state.startswith('Z'):
                            break
                        time.sleep(.01)
                    else:
                        self.fail('Private child did not become a zombie')
                    with patch('native_processes.os.killpg', side_effect=AssertionError('must not signal a zombie')):
                        group.close(timeout=.1)
                    self.assertEqual(group._members(), [])
                finally:
                    release.touch()
                    supervisor.stdin.close()
                    supervisor.wait(timeout=5)  # Its own parent reaps it, independent of PID 1.

    def test_killed_group_can_drain_after_the_term_grace(self):
        """A late post-KILL exit can otherwise fail cleanup while reporting an empty group."""
        pgid = 1234
        with patch('native_processes.os.getpgid', return_value=pgid), \
                patch('native_processes.os.getpgrp', return_value=pgid + 1), patch('native_processes.track'):
            group = PrivateProcessGroup(pgid)

        clock = [0.0]
        samples = iter(([pgid], [pgid], [pgid], [pgid], []))
        def members(*, deadline):
            self.assertEqual(deadline, 30)
            clock[0] += .11
            return next(samples)

        with patch.object(group, '_members', side_effect=members), \
                patch('native_processes.time', SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None)), \
                patch('native_processes.os.killpg') as signal_group:
            group.close(timeout=.1)

        self.assertTrue(group.closed)
        self.assertEqual([call.args for call in signal_group.call_args_list],
                         [(pgid, signal.SIGTERM), (pgid, signal.SIGKILL)])

    def test_stopped_server_leaves_writer_until_its_private_group_is_drained(self):
        """A TERM-ignoring orphaned helper is killed before its temp home is removed, and an unrelated group is
        untouched; a break goes unnoticed because leaked helpers show only as stray processes writing into deleted homes
        (54e068f, 5e70f8a)."""
        with tempfile.TemporaryDirectory(prefix='mv2-native-group-') as directory:
            ready = Path(directory) / 'writer-ready'
            helper = (
                'import pathlib, signal, sys, time\n'
                'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                'path = pathlib.Path(sys.argv[1])\n'
                'while True:\n'
                ' path.write_text("still writing")\n'
                ' time.sleep(.01)\n')
            leader = subprocess.Popen([sys.executable, '-c',
                'import subprocess, sys\n'
                'subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]])\n'
                'sys.stdin.read()\n', helper, str(ready)],
                stdin=subprocess.PIPE, start_new_session=True)
            group = PrivateProcessGroup(leader.pid)
            unrelated = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                         start_new_session=True)
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue(ready.exists(), 'Private writer did not start')
                leader.stdin.close()
                leader.wait(timeout=5)  # Equivalent to a successful native daemon stop.
                self.assertTrue(group._members(), 'The orphaned writer must still be alive')
                group.close(timeout=.1)  # The helper ignores TERM, requiring bounded KILL.
                self.assertEqual(group._members(), [])
                self.assertIsNone(unrelated.poll(), 'Another private server must be untouched')
                with patch('native_processes.os.killpg', side_effect=AssertionError('closed group reused')):
                    group.close()
                # Temporary home removal now happens only after all writers exit.
            finally:
                group.close(reap=leader.poll)
                leader.wait(timeout=5)
                if leader.stdin and not leader.stdin.closed:
                    leader.stdin.close()
                unrelated.kill()
                unrelated.wait(timeout=5)

    def test_a_started_daemon_is_tracked_once_even_when_the_start_fails(self):
        """A daemon started by a failing or concurrent start is still tracked exactly once; fragile because the failure
        path is the one that leaks, and nothing fails visibly."""
        with self.subTest('a start whose validation fails'):
            from multiverse.runtime import native
            with tempfile.TemporaryDirectory(prefix='mv2-native-start-') as directory:
                log = Path(directory) / 'native-service.log'
                process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                           stdin=subprocess.DEVNULL, start_new_session=True)
                groups = PrivateDaemonGroups()
                def invalid_endpoint(specification, workspace, log_path, unset_env, observe_versions=None):
                    Path(log_path).write_text(json.dumps({'pid': process.pid}) + '\nNative warning')
                    raise RuntimeError('native endpoint validation failed')
                try:
                    with patch.object(native, 'start_shared_service', invalid_endpoint):
                        with groups.observe_starts():
                            with self.assertRaisesRegex(RuntimeError, 'endpoint validation failed'):
                                native.start_shared_service(None, None, log, ())
                    self.assertEqual(list(groups.groups), [process.pid])
                    self.assertIsNone(process.poll(), 'Observation must not stop the server early')
                    groups.remember({'pid': process.pid})  # Concurrent/reused start responses share one group.
                    self.assertEqual(len(groups.groups), 1)
                finally:
                    groups.close(reap=process.poll)
                    process.wait(timeout=5)
        with self.subTest('concurrent start responses'):
            process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                       stdin=subprocess.DEVNULL, start_new_session=True)
            groups = PrivateDaemonGroups()
            try:
                with patch('native_processes.PrivateProcessGroup', wraps=PrivateProcessGroup) as capture:
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        list(pool.map(groups.remember, [{'pid': process.pid}] * 8))
                    self.assertEqual(capture.call_count, 1)
                self.assertEqual(list(groups.groups), [process.pid])
                self.assertIsNone(process.poll())
            finally:
                groups.close(reap=process.poll)
                process.wait(timeout=5)
