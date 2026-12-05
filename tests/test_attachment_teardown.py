"""A child exit must not admit a replacement while its runner owns connections."""
import os
from dataclasses import asdict
from pathlib import Path
import socket
import subprocess
import sys
import time
import threading
import shutil
import signal
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from multiverse.runtime import lifecycle
from multiverse.runtime import attachments, listen_proof, recovery
from multiverse.runtime.process import process_snapshot, start_matches
from multiverse.harnesses.types import AttachmentSpec, NativeActivity, NativeEndpoint, NativeResult, NativeServiceHandle, ServiceIdentity, RpcSpec
from multiverse.store import read, write
from multiverse.terminal.tmux import Tmux, observe
from test_multiverse import BaseTest, TerminalBase, ROOT, until


CHILD = r'''
import socket, sys, time
from pathlib import Path
from types import SimpleNamespace
from multiverse import harnesses
from multiverse.runtime import runner, rpc, lifecycle
base, launch, native = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
class Proxy:
 def __init__(self, spec, protocol, bind, *args, **kwargs): self.bind=bind; self.protocol=protocol
 def start(self):
  self.connection=socket.socket(socket.AF_UNIX); self.connection.connect(str(base/'provider.sock')); self.bind(native)
 def stage_prompt_transitions(self): pass  # This fixture has no native event batches to drain.
 def stage_status_events(self, status): self.stage_prompt_transitions()
 stage_adapter_events = stage_prompt_transitions
 stage_boundary_events = stage_prompt_transitions
 def close(self): self.connection.close(); (base/'relay-closed').touch()
class Watcher:
 def __init__(self, directory, launch_id, root, *, before_status_event=None): pass
 def start(self): pass
 def close(self):
  (base/'closing').touch()
  deadline=time.monotonic()+10
  while not (base/'release').exists():
   if time.monotonic()>deadline: raise RuntimeError('fixture release missing')
   time.sleep(.01)
class Startup:
 def __init__(self,*args): pass
 def start(self): pass
 def close(self): pass
harnesses.load=lambda *args: SimpleNamespace(launch_proxy=lambda settings: object())
rpc.LaunchProxy=Proxy; runner.StatusWatcher=Watcher; runner.StartupDelivery=Startup
runner.launch_diagnostic=lambda *args: {}; lifecycle._event=lambda *args, **kwargs: None
sys.argv=['runner',str(launch)]
raise SystemExit(runner.main())
'''


LEGACY_RUNNER = r'''
import os, subprocess, sys, time
from pathlib import Path
from multiverse.store import read, now
from multiverse.universe.agents import update_runtime
launch=Path(sys.argv[1]); directory=launch.parent.parent
while not (launch/'ready').exists(): time.sleep(.01)
request=read(launch/'request.json')
child=subprocess.Popen(request['argv'], env={**os.environ, **request['env']})
update_runtime(directory, launch.name, state='running', runner_pid=os.getpid(), pid=child.pid)
code=child.wait()
update_runtime(directory, launch.name, state='stopped', exit_code=code, stopped_at=now())
'''


HANGUP_RUNNER = r'''
import signal, subprocess, sys, threading, time
from pathlib import Path
from multiverse.runtime import runner, attachments
from multiverse.store import read
launch = Path(sys.argv[1])
directory = launch.parent.parent
route = sys.argv[2]
original_wait = subprocess.Popen.wait
original_signal = signal.signal
original_finish = attachments.finish
armed = False
def install(signum, handler):
    if signum in (signal.SIGHUP, signal.SIGTERM) and callable(handler):
        def observed(*args):
            (launch / f'signal-{signum}-observed').touch()
            return handler(*args)
        return original_signal(signum, observed)
    return original_signal(signum, handler)
signal.signal = install
def finish(*args, **kwargs):
    if route == 'waitpid-lock':
        (launch / 'finishing-cleanup').touch()
        while not (launch / 'release-cleanup').exists(): time.sleep(.01)
    return original_finish(*args, **kwargs)
attachments.finish = finish
class WaitWindow:
    def __init__(self, lock): self.lock = lock; self.armed = False
    def acquire(self, *args, **kwargs):
        acquired = self.lock.acquire(*args, **kwargs)
        if acquired and not self.armed:
            self.armed = True
            # Pause after real acquisition but before Popen enters its
            # release try/finally: an asynchronous exception leaks this lock.
            (launch / 'waiting-for-child').touch()
            while not (launch / 'release-window').exists(): time.sleep(.01)
        return acquired
    def release(self): return self.lock.release()
    def __enter__(self): return self.lock.__enter__()
    def __exit__(self, *args): return self.lock.__exit__(*args)
def observe_wait(child):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        frame = sys._current_frames().get(threading.main_thread().ident)
        while frame is not None:
            if frame.f_code is subprocess.Popen._wait.__code__ and frame.f_locals.get('self') is child:
                # Publish only once the main thread entered the real wait,
                # not just before it (where a pending handler could run first).
                (launch / 'waiting-for-child').touch()
                return
            frame = frame.f_back
        time.sleep(.001)
def wait(child, timeout=None):
    global armed
    facts = read(directory / 'runtime.json')
    if not armed and facts.get('pid') == child.pid and (route == 'waitpid-lock' or facts.get('startup_checked')):
        # Make the OS's permitted choice of a helper thread deterministic.
        # Helpers already exist and retain their unblocked signal mask.
        if route == 'waitpid-lock':
            threads = threading.enumerate()
            assert len(threads) == 1, threads
            child._waitpid_lock = WaitWindow(child._waitpid_lock)
        else:
            assert any(t.name == 'session binding' and t.is_alive() for t in threading.enumerate())
            threading.Thread(target=observe_wait, args=(child,), daemon=True).start()
            if route == 'helper':
                signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP})
        armed = True
    return original_wait(child, timeout=timeout)
subprocess.Popen.wait = wait
sys.argv = ['runner', str(launch)]
raise SystemExit(runner.main())
'''


class LegacyAttachmentTest(TerminalBase):
    def test_server_hangup_reaches_cleanup_without_stranding_the_child_wait(self):
        """A helper-delivered hangup or one inside Popen's lock acquisition must not strand the runner and child after tmux dies."""
        script = self.work / 'hangup-runner.py'
        script.write_text(HANGUP_RUNNER)
        create = Tmux.create

        def gone(pid):
            snapshot = process_snapshot(pid)
            if snapshot is not None:
                return snapshot[1].startswith('Z')
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            return False

        def cleanup(owned):
            # Reap a failing control too, without touching a reused PID.
            for pid, started in owned:
                if not gone(pid) and start_matches(started, pid):
                    os.kill(pid, signal.SIGKILL)
            until(lambda: all(gone(pid) for pid, _ in owned))

        for route in ('normal', 'helper', 'waitpid-lock'):
            with self.subTest(signal_thread=route):
                if route == 'waitpid-lock':
                    recipe = self.root / 'harnesses/fake/harness.json'
                    write(recipe, {**read(recipe), 'session': 'assigned'})
                def wrapper(backend, name, workdir, argv):  # [python, runner.py, LAUNCH, options...]
                    return create(backend, name, workdir, [sys.executable, str(script), argv[2], route])
                with patch.object(Tmux, 'create', wrapper):
                    launched = lifecycle.start(self.root, route, '', 'fake', socket_path=self.socket)
                directory = self.root / 'state' / 'agents' / launched['id']
                launch = directory / 'launches' / launched['runtime']['launch_id']
                until(lambda: (launch / 'waiting-for-child').exists())
                facts = read(directory / 'runtime.json')
                owned = [(facts['pid'], facts['pid_started']), (facts['runner_pid'], facts['runner_started'])]
                self.addCleanup(cleanup, owned)
                self.assertTrue(all(start_matches(started, pid) for pid, started in owned))
                self.assertEqual(read(launch / 'cleanup.json')['state'], 'active')
                self.backend.run('kill-server')
                if route == 'waitpid-lock':
                    # kill-server returning is not proof the hangup arrived.
                    # Release only after the real installed handler saw it.
                    until(lambda: (launch / f'signal-{signal.SIGHUP}-observed').exists())
                    (launch / 'release-window').touch()
                    until(lambda: (launch / 'finishing-cleanup').exists(), seconds=10)
                    self.assertTrue(start_matches(facts['runner_started'], facts['runner_pid']))
                    os.kill(facts['runner_pid'], signal.SIGTERM)
                    until(lambda: (launch / f'signal-{signal.SIGTERM}-observed').exists())
                    (launch / 'release-cleanup').touch()
                until(lambda: all(gone(pid) for pid, _ in owned), seconds=10)
                self.assertEqual(read(launch / 'cleanup.json')['state'], 'complete')
                for role in (launch / 'roles').glob('*.json'):
                    self.assertEqual(read(role)['state'], 'closed')

    def test_pre_update_runner_without_cleanup_record_can_stop_and_resume(self):
        """An agent started by a runner from before the cleanup marker can still be killed and resumed; fragile because
        it is an upgrade path nobody exercises after release, and a break leaves existing agents unresumable after an
        update."""
        legacy = self.work / 'legacy-runner.py'
        legacy.write_text(LEGACY_RUNNER)
        original = Tmux.create
        def create(backend, name, workdir, argv):  # [python, runner.py, LAUNCH, options...]
            return original(backend, name, workdir, [sys.executable, str(legacy), argv[2]])
        with patch.object(Tmux, 'create', create):
            result, directory = self.spawn()
        until(lambda: read(directory / 'runtime.json').get('runner_pid'))
        launch = directory / 'launches' / result['runtime']['launch_id']
        self.assertFalse((launch / 'cleanup.json').exists())
        self.assertNotIn('runner_started', read(directory / 'runtime.json'))
        self.assertEqual(lifecycle.kill(self.root, result['id'])['state'], 'dormant')
        self.assertFalse((launch / 'cleanup.json').exists(), 'Old runners never gain a marker')
        resumed = lifecycle.start(self.root, resume=result['id'], socket_path=self.socket)
        self.assertNotEqual(resumed['runtime']['launch_id'], launch.name)

    def test_resume_clears_only_the_recorded_proof_of_a_stopped_launch(self):
        """A leftover listen file should disappear on resume only if it still belongs to the stopped launch."""
        result, directory = self.spawn()
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                facts = read(directory / 'runtime.json')
                launch = directory / 'launches' / facts['launch_id']
                proof = launch / listen_proof.NAME
                proof.write_text('leftover')
                proof.chmod(0o600)
                info = proof.stat()
                lifecycle.update_runtime(directory, launch.name, runner_listen_file=[info.st_dev, info.st_ino])
                with self.assertRaisesRegex(ValueError, 'Agent is running'):
                    lifecycle.start(self.root, resume=result['id'], socket_path=self.socket)
                self.assertEqual(proof.read_text(), 'leftover')
                self.assertEqual(lifecycle.kill(self.root, result['id'])['state'], 'dormant')
                if replaced:
                    proof.rename(launch / 'original-probe')
                    proof.write_text('replacement')
                    proof.chmod(0o600)
                resumed = lifecycle.start(self.root, resume=result['id'], socket_path=self.socket, wait=True)
                self.assertNotEqual(resumed['runtime']['launch_id'], launch.name)
                self.assertTrue((launch / 'request.json').is_file())
                if replaced:
                    self.assertEqual(proof.read_text(), 'replacement')
                else:
                    self.assertFalse(proof.exists())


class AttachmentTeardownTest(BaseTest):
    def launch(self):
        directory = self.root / 'state' / 'agents' / str(uuid4())
        return directory, directory / 'launches' / str(uuid4())

    def test_role_records_block_stay_bounded_and_never_recreate(self):
        """Active and pending role records block resume, closed connection history stays bounded, only metadata (no
        prompt text) is written, and neither a late close, a monitor's safety reads nor a logger for a missing launch
        writes records again; fragile because pruning and blocking act on the same files, and a break grows files
        forever, leaks prompt text or resurrects a removed folder."""
        with self.subTest('a connection records only metadata and blocks until its close'):
            directory, launch = self.launch()
            launch.mkdir(parents=True)
            facts = {'launch_id': launch.name}
            attachments.begin(launch, None)
            attachments.finish(launch)
            log = attachments.connection_logger(launch)
            metadata = {'id': str(uuid4()), 'role': 'test RPC', 'endpoint': '/isolated/provider.sock',
                        'state': 'opening', 'prompt': 'MUST NEVER BE RECORDED'}
            log(metadata)
            self.assertIsNotNone(attachments.problem(directory, facts))
            log({**metadata, 'state': 'closed'})
            self.assertIsNone(attachments.problem(directory, facts))
            row, = (launch / 'roles').glob('*.json')
            self.assertNotIn('MUST NEVER', row.read_text())
        with self.subTest('closed history is bounded, and active, pending and unknown records are kept'):
            directory, launch = self.launch()
            launch.mkdir(parents=True)
            facts = {'launch_id': launch.name}
            write(directory / 'runtime.json', facts)
            attachments.begin(launch, None)
            attachments.finish(launch)
            log = attachments.connection_logger(launch)
            active = {'id': str(uuid4()), 'role': 'terminal relay', 'endpoint': '/isolated/service.sock',
                      'state': 'opening'}
            log(active)
            pending = attachments.Role(launch, 'recovery worker', pending=True)
            unknown = launch / 'roles' / ('connection-' + str(uuid4()) + '.json')
            write(unknown, {'state': 'closed'})
            for _ in range(220):
                item = {'id': str(uuid4()), 'role': 'control RPC', 'endpoint': '/isolated/service.sock',
                        'state': 'opening'}
                log(item)
                # Old per-connection lock files must be bounded as well.
                (launch / 'roles' / ('connection-' + item['id'] + '.lock')).touch()
                log({**item, 'state': 'closed'})
            self.assertTrue(unknown.exists(), 'Malformed evidence is not proof of closure')
            unknown.unlink()
            self.assertEqual(len(list((launch / 'roles').glob('connection-*.json'))), 101)
            self.assertEqual(len(list((launch / 'roles').glob('connection-*.lock'))), 100)
            with self.assertRaisesRegex(RuntimeError, 'still closing'):
                attachments.wait(directory, launch.name, .01)
            log({**active, 'state': 'closed'})
            self.assertIn('recovery worker', attachments.problem(directory, facts))
            pending.close()
            attachments.wait(directory, launch.name, .01)
            self.assertEqual(len(list((launch / 'roles').glob('connection-*.json'))), 100)
        with self.subTest('a pending worker blocks after its runner finished, and a late close recreates nothing'):
            directory, launch = self.launch()
            launch.mkdir(parents=True)
            facts = {'launch_id': launch.name, 'state': 'stopped'}
            write(directory / 'runtime.json', facts)
            attachments.begin(launch, None)
            attachments.finish(launch)
            worker = attachments.Role(launch, 'recovery worker', pending=True)
            self.assertIn('recovery worker', attachments.problem(directory, facts))
            with self.assertRaisesRegex(RuntimeError, 'still closing'):
                attachments.wait(directory, launch.name, .01)
            worker.claimed(os.getpid(), None)
            self.assertIsNotNone(attachments.problem(directory, facts))
            worker.close()
            self.assertIsNone(attachments.problem(directory, facts))
            shutil.rmtree(directory)
            worker.close()
            self.assertFalse(directory.exists())
        with self.subTest('repeated monitor safety reads write no connection history'):
            directory, launch = self.launch()
            service = NativeServiceHandle(ServiceIdentity('fixture', {'FIXTURE_HOME': str(self.work)}),
                                          NativeEndpoint('unix-websocket', '/isolated/service.sock'))
            props = {'id': directory.name, 'name': 'monitor', 'harness': 'fixture',
                     'workspace': str(self.work), 'native_session_id': str(uuid4())}
            facts = {'launch_id': launch.name, 'state': 'running', 'status': 'idle', 'startup_checked': True,
                     'control_endpoint': asdict(service.endpoint), 'native_service': asdict(service),
                     'native_relay': {'state': 'ready'},
                     'attachment': asdict(AttachmentSpec('service', 'binding', 'idle-existing-service', True, True))}
            write(directory / 'properties.json', props)
            write(directory / 'runtime.json', facts)
            (directory / '.launch.lock').touch()
            attachments.begin(launch, None)
            attachments.finish(launch)
            role = attachments.Role(launch, 'recovery monitor')
            specification = RpcSpec(service.endpoint.address, lambda: iter(()))
            activity = NativeActivity(props['native_session_id'], str(self.work), service, 'idle',
                                      False, False, False, False)
            def execute(spec, timeout, record_connection=None):
                if record_connection:
                    item = {'id': str(uuid4()), 'role': 'control RPC', 'endpoint': spec.socket_path, 'state': 'opening'}
                    record_connection(item)
                    record_connection({**item, 'state': 'closed'})
                return NativeResult('ok', value=activity)
            monitor = recovery.RecoveryMonitor(directory, launch.name, self.root)
            monitor.stopped = Mock()
            monitor.stopped.wait.side_effect = [False, False] * 250 + [True]
            adapter = SimpleNamespace(attachment_recovery=lambda session: specification)
            with patch.object(recovery.harnesses, 'load', return_value=adapter), \
                 patch.object(recovery.rpc, 'execute', side_effect=execute) as rpc:
                monitor._run()
            self.assertEqual(rpc.call_count, 250)
            self.assertEqual(list((launch / 'roles').glob('connection-*')), [])
            self.assertIn('recovery monitor', attachments.problem(directory, facts))
            role.close()
            attachments.wait(directory, launch.name, .01)
        with self.subTest('a logger for a missing launch directory writes nothing and logs once'):
            directory, launch = self.launch()
            log = attachments.connection_logger(launch)
            item = {'id': str(uuid4()), 'role': 'status stream', 'endpoint': '/isolated/service.sock',
                    'state': 'opening'}
            with self.assertLogs('multiverse.runtime.attachments', level='WARNING') as captured:
                log(item)
                log({**item, 'state': 'closed'})
            self.assertEqual(len(captured.output), 1)
            self.assertIn(launch.name, captured.output[0])
            self.assertFalse(directory.exists())

    def test_teardown_scan_and_closed_history_pruning_are_serialized(self):
        """The teardown scan and closed-history pruning are serialized; fragile because it is a race no manual run
        hits, and a break lets a scan miss an active connection and resume too early."""
        directory = self.root / 'state' / 'agents' / str(uuid4())
        launch = directory / 'launches' / str(uuid4())
        launch.mkdir(parents=True)
        facts = {'launch_id': launch.name}
        attachments.begin(launch, None)
        attachments.finish(launch)
        log = attachments.connection_logger(launch)
        first = None
        for _ in range(100):
            item = {'id': str(uuid4()), 'role': 'control RPC', 'endpoint': '/isolated/service.sock', 'state': 'closed'}
            log(item)
            first = first or launch / 'roles' / ('connection-' + item['id'] + '.json')
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        errors, results = [], []
        original = attachments.read
        def read_record(path):
            if Path(path) == first and threading.current_thread().name == 'teardown-scan':
                entered.set()
                if not release.wait(3):
                    raise TimeoutError('fixture scan was not released')
            return original(path)
        def scan():
            try:
                results.append(attachments.problem(directory, facts))
            except Exception as error:
                errors.append(error)
        def prune():
            try:
                log({'id': str(uuid4()), 'role': 'control RPC', 'endpoint': '/isolated/service.sock', 'state': 'closed'})
            except Exception as error:
                errors.append(error)
            finally:
                done.set()
        reader = threading.Thread(target=scan, name='teardown-scan')
        writer = threading.Thread(target=prune, name='connection-prune')
        with patch.object(attachments, 'read', side_effect=read_record):
            reader.start()
            try:
                self.assertTrue(entered.wait(3))
                writer.start()
                self.assertFalse(done.wait(.05), 'Pruning must wait for the teardown snapshot')
            finally:
                release.set()
                reader.join(3)
                if writer.ident is not None:
                    writer.join(3)
        self.assertFalse(reader.is_alive() or writer.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, [None])
        self.assertFalse(first.exists())
        active = attachments.Role(launch, 'recovery worker', pending=True)
        self.assertIn('recovery worker', attachments.problem(directory, facts))
        active.close()
        self.assertIsNone(attachments.problem(directory, facts))

    def test_exited_child_with_open_old_relay_blocks_resume_until_cleanup_finishes(self):
        """A child exit with an open relay blocks resume until the runner finished its cleanup; fragile because it
        spans runner, relay and launch lock, and a break lets two relays bind one native session."""
        agent, native_id, launch_id = (str(uuid4()) for _ in range(3))
        directory = self.root / 'state' / 'agents' / agent
        launch = directory / 'launches' / launch_id
        props = {'id': agent, 'name': 'fixture', 'universe_id': read(self.root / 'universe.json')['id'],
                 'harness': 'codex', 'workspace': str(self.work), 'task': '', 'native_session_id': native_id,
                 'native_session_provider': 'codex'}
        terminal = {'socket': str(self.work / 'tmux.sock'), 'session': '$1', 'pane': '%1'}
        write(directory / 'properties.json', props)
        write(directory / 'runtime.json', {'launch_id': launch_id, 'state': 'starting', 'tmux': terminal})
        write(launch / 'request.json', {'argv': ['/usr/bin/true'],
            'attachment': {'readiness': 'binding', 'observe_status': True},
            'rpc_proxy': {'socket_path': f'/tmp/mv2-native-{launch_id}/rpc.sock', 'settings': {}, 'binds_session': True},
            'control_endpoint': {'transport': 'unix-websocket', 'address': f'/tmp/mv2-native-{launch_id}/rpc.sock'},
            'env': {'MV2_CLI': str(ROOT / 'bin' / 'mv2'), 'MV2_UNIVERSE': str(self.root)}})
        (launch / 'ready').touch()
        env = {key: value for key, value in os.environ.items() if not key.startswith('MV2_')}
        env.update(MV2_PLUGINS='off', PYTHONPATH=str(ROOT / 'src'))
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.work / 'provider.sock'))
            server.listen()
            server.settimeout(5)
            process = subprocess.Popen([sys.executable, '-c', CHILD, str(self.work), str(launch), native_id],
                                       env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                connection, _ = server.accept()
                with connection:
                    until(lambda: (self.work / 'closing').exists(), seconds=5)
                    facts = read(directory / 'runtime.json')
                    pane = {'pane_id': '%1', 'pane_dead': '0', 'pane_pid': str(process.pid),
                            '@mv2_agent_id': agent, '@mv2_universe_id': props['universe_id'], '@mv2_launch_id': launch_id}
                    self.assertEqual(observe(props, facts, {terminal['socket']: ({'%1': pane}, None)})['live'], 'stopped')
                    connection.settimeout(.05)
                    with self.assertRaises(TimeoutError):
                        connection.recv(1)
                    reached = []
                    def resume(*args):
                        reached.append(True)
                        raise RuntimeError('adapter preparation reached before teardown')
                    adapter = SimpleNamespace(default_model=None, session_mode='assigned', bootstrap='', resume=resume)
                    with patch.object(Tmux, 'snapshot', return_value=({'%1': pane}, None)), \
                         patch.object(lifecycle.harnesses, 'load', return_value=adapter), \
                         patch.object(lifecycle.catalog, 'bootstrap', return_value='fixture'), \
                         patch.object(lifecycle, 'TEARDOWN_TIMEOUT', .1, create=True):
                        with self.assertRaisesRegex(RuntimeError, 'closing'):
                            lifecycle.start(self.root, resume=agent)
                    self.assertEqual(reached, [])
                    (self.work / 'release').touch()
                    stdout, stderr = process.communicate(timeout=5)
                    self.assertEqual(process.returncode, 0, stdout + stderr)
                    connection.settimeout(1)
                    self.assertEqual(connection.recv(1), b'')
                    record = read(launch / 'cleanup.json')
                    self.assertEqual((record['launch_id'], record['state']), (launch_id, 'complete'))
                    self.assertIsNotNone(record['pid_started'])
                    for path in (launch / 'roles').glob('*.json'):
                        self.assertEqual(read(path)['pid_started'], record['pid_started'])
            finally:
                (self.work / 'release').touch()
                if process.poll() is None:
                    try:
                        process.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()
