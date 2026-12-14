"""Real, isolated tmux shutdown stages and exact-launch process ownership."""
from contextlib import nullcontext
from dataclasses import replace
import os
from pathlib import Path
import shutil
import signal
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from multiverse.harnesses.types import NativeResult
from multiverse.universe import agents, mailbox, records, relocate, templates
from multiverse.runtime import attachments, lifecycle, private_files
from multiverse.runtime import native
from multiverse.store import lock, read, write
from multiverse.terminal.tmux import ChildInspectionTimeout, Tmux
from test_multiverse import BaseTest, TerminalBase, until


class StopRegistrationTest(BaseTest):
    def test_stop_waits_for_the_same_launch_before_changing_state_or_messages(self):
        """The runner can publish its PID after a stop begins, and a timeout must leave queued input pending."""
        for attachment_only in (False, True):
            for outcome in ('registered', 'exited', 'timeout', 'replaced'):
                with self.subTest(attachment_only=attachment_only, outcome=outcome):
                    self.check_stop_registration(attachment_only, outcome)

    def test_stop_waits_when_an_older_runner_has_no_child_start_marker(self):
        """A runtime with neither a PID nor the launch handoff cannot prove a pre-child stop."""
        self.check_stop_registration(False, 'timeout', claimed=False)

    def test_stop_waits_for_registration_when_the_runner_clears_its_pid(self):
        """Startup retry writes a null PID. Stop must still wait before touching the launch or its input."""
        for outcome in ('registered', 'timeout'):
            with self.subTest(outcome=outcome):
                self.check_stop_registration(True, outcome, null_pid=True)

    def check_stop_registration(self, attachment_only, outcome, *, claimed=True, null_pid=False):
        directory = self.root / 'state/agents' / str(uuid4())
        launch_id = str(uuid4())
        properties = {'id': directory.name, 'name': directory.name, 'harness': 'fake',
                      'universe_id': read(self.root / 'universe.json')['id'], 'workspace': str(self.work)}
        write(directory / 'properties.json', properties)
        path = directory / 'runtime.json'
        facts = {'launch_id': launch_id, 'state': 'starting', 'status': 'unknown',
                 'tmux': {'socket': str(self.work / 'tmux.sock'), 'session': '$1', 'pane': '%1'}}
        if claimed:
            facts['child_start_claimed'] = True
        if null_pid:
            facts['pid'] = None
        write(path, facts)
        original = path.read_bytes()
        message = mailbox.append_message(directory, 'Wait for startup', {}, delivery='steer')
        mailbox.update_message(directory, message['id'], submission_state='pending', deferred_launch_id=launch_id)
        saved = mailbox.message_record(directory, message['id'])
        replacement = {**facts, 'launch_id': str(uuid4()), 'pid': 4567}
        elapsed, live = 0, 'alive'

        def sleep(seconds):
            nonlocal elapsed, live
            if not elapsed:
                with lock(directory / '.launch.lock', blocking=False):
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(mailbox.message_record(directory, message['id']), saved)
                    if outcome == 'registered':
                        agents.update_runtime(directory, launch_id, pid=1234)
                    elif outcome == 'exited':
                        live = 'stopped'  # The pane can die before the runner can write an exit record.
                    elif outcome == 'replaced':
                        write(path, replacement)
            elapsed += seconds

        def signal_child(_properties, selected, number):
            nonlocal live
            self.assertEqual((selected['launch_id'], selected.get('pid'), number), (launch_id, 1234, signal.SIGTERM))
            live = 'stopped'

        backend = Mock()
        backend.signal_child.side_effect = signal_child
        clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep)
        with patch.object(lifecycle, 'time', clock), \
                patch.object(lifecycle, 'observe', side_effect=lambda *_: {'live': live}), \
                patch.object(lifecycle, 'owned', return_value=(backend, '%1')) as owned, \
                patch.object(attachments, 'wait'), patch.object(attachments, 'problem', return_value=None), \
                patch.object(native, 'stop', return_value=NativeResult('ok')) as cancel:
            if outcome in ('timeout', 'replaced'):
                reason = 'Retry the stop after startup' if outcome == 'timeout' else 'Outdated launch'
                with self.assertRaisesRegex(ValueError, reason):
                    lifecycle.kill(self.root, directory.name, attachment_only=attachment_only)
                cancel.assert_not_called()
                backend.run.assert_not_called()
                self.assertEqual(mailbox.message_record(directory, message['id']), saved)
                if outcome == 'timeout':
                    self.assertEqual(elapsed, 2)
                    self.assertEqual(path.read_bytes(), original)
                else:
                    self.assertEqual(read(path), replacement)
            else:
                result = lifecycle.kill(self.root, directory.name, attachment_only=attachment_only)
                self.assertEqual(result['state'], 'dormant')
                backend.run.assert_any_call('kill-pane', '-t', '%1')
                self.assertEqual(cancel.call_count, int(not attachment_only))
                if outcome == 'registered':
                    registered = {**facts, 'pid': 1234}
                    self.assertTrue(any(all(value == call.args[1].get(key) for key, value in registered.items())
                                        for call in owned.call_args_list))
        self.assertEqual(backend.signal_child.call_count, int(outcome == 'registered'))


class KillTest(TerminalBase):
    def start(self, name):
        launched = lifecycle.start(self.root, name, 'a task', 'fake', socket_path=self.socket)
        directory = agents.directory(self.root, launched['id'])
        until(lambda: (directory / 'seen.json').exists())
        return launched, directory

    def live(self, launched):
        return lifecycle.listing(self.root, only=launched['id'])[0]['live']

    def start_at_child_gate(self, name, stage):
        script = self.work / 'gated-runner.py'
        script.write_text('''\
from pathlib import Path
import runpy
import subprocess
import sys
import time

runner, directory, stage = sys.argv[1:]
launch = Path(directory)
sys.stderr = (launch / 'gate-error.log').open('w', buffering=1)
sys.path.insert(0, str(Path(runner).resolve().parents[2]))
from multiverse.plugins import requirements

def hold():
    deadline = time.monotonic() + 20
    (launch / 'at-gate').touch()
    while not (launch / 'release-gate').exists():
        if time.monotonic() >= deadline:
            raise RuntimeError('Test did not release the startup gate')
        time.sleep(.02)

check = requirements.required_for
def settings(root, off=None):
    if stage == 'settings':
        hold()
    return check(root, off)
requirements.required_for = settings

class Child(subprocess.Popen):
    def __init__(self, argv, *args, **kwargs):
        native = len(argv) > 1 and Path(argv[1]).name == 'worker.py'
        if native:
            (launch / 'native-popen').touch()
        super().__init__(argv, *args, **kwargs)
        if native and stage == 'popen':
            hold()
subprocess.Popen = Child

if stage == 'import':
    hold()
sys.argv = [runner, directory]
runpy.run_path(runner, run_name='__main__')
''')
        create = Tmux.create

        def stuck(backend, name, workdir, argv):
            return create(backend, name, workdir, [argv[0], str(script), *argv[1:3], stage])

        with patch.object(Tmux, 'create', stuck):
            launched = lifecycle.start(self.root, name, harness='fake', socket_path=self.socket)
        directory = agents.directory(self.root, launched['id'])
        launch = directory / 'launches' / launched['runtime']['launch_id']
        self.addCleanup((launch / 'release-gate').touch, exist_ok=True)
        pane = launched['runtime']['tmux']['pane']
        until(lambda: (launch / 'at-gate').exists() or self.backend.snapshot()[0].get(pane, {}).get('pane_dead') == '1')
        if not (launch / 'at-gate').exists():
            error = launch / 'gate-error.log'
            self.fail(error.read_text() if error.exists() else self.backend.run('capture-pane', '-p', '-S', '-100', '-t', pane))
        return launched, directory, launch

    def test_stop_ends_a_runner_stuck_before_native_startup(self):
        """A plugin settings read can hang before Popen. Stop must end the runner and keep both kinds of input."""
        for attachment_only in (False, True):
            with self.subTest(attachment_only=attachment_only):
                launched, directory, launch = self.start_at_child_gate(f'stuck-{attachment_only}'.lower(), 'settings')
                launch_id = launch.name
                if attachment_only:
                    agents.update_runtime(directory, launch_id, pid=None)
                facts = agents.runtime(directory)
                self.assertIs(facts.get('child_start_claimed'), False)
                self.assertIsNone(facts.get('pid'))
                wake = mailbox.append_message(directory, 'wake prompt', {}, delivery='steer')
                mailbox.update_message(directory, wake['id'], submission_state='submitting', wake_launch_id=launch_id)
                request = launch / 'request.json'
                write(request, {**read(request), 'resume_message_id': wake['id']})
                held = mailbox.append_message(directory, 'queued follow-up', {}, delivery='follow-up')
                mailbox.update_message(directory, held['id'], submission_state='pending', deferred_launch_id=launch_id)
                with patch.object(native, 'stop', side_effect=RuntimeError('native cancellation unavailable')) as cancel:
                    stopped = lifecycle.kill(self.root, launched['id'], attachment_only=attachment_only)
                self.assertEqual(stopped['state'], 'dormant')
                self.assertEqual(cancel.call_count, int(not attachment_only))
                self.assertEqual(stopped['native_cancellation']['state'], 'ok' if attachment_only else 'unknown')
                self.assertNotIn(facts['tmux']['pane'], self.backend.snapshot()[0])
                self.assertFalse((launch / 'native-popen').exists())
                for message in (wake, held):
                    _, tracking = mailbox.message_record(directory, message['id'])
                    self.assertEqual(tracking['submission_state'], 'failed')

    def test_pre_child_stop_timeout_keeps_the_startup_fence(self):
        """Once stop settles the saved input, even a failed ownership lookup must keep Popen fenced."""
        for stage, exit_during_lookup in (('settings', False), ('settings', True), ('import', False)):
            with self.subTest(stage=stage, exit_during_lookup=exit_during_lookup):
                name = f'timeout-{stage}-{int(exit_during_lookup)}'
                started, directory, launch = self.start_at_child_gate(name, stage)
                pane = started['runtime']['tmux']['pane']
                release, popen = launch / 'release-gate', launch / 'native-popen'
                message = mailbox.append_message(directory, 'queued before startup', {}, delivery='steer')
                mailbox.update_message(directory, message['id'], submission_state='pending', deferred_launch_id=launch.name)
                signals = []

                def ended():
                    return self.backend.snapshot()[0].get(pane, {}).get('pane_dead') == '1'

                def timeout(backend, properties, facts, signum, *, runner=False):
                    self.assertTrue(runner)
                    self.assertTrue(facts['ending_at'])
                    signals.append(signum)
                    if exit_during_lookup and len(signals) == 2:
                        release.touch()
                        until(ended)
                    raise ChildInspectionTimeout('Process lookup timed out')

                with patch.object(Tmux, 'signal_child', timeout), self.assertRaisesRegex(RuntimeError, 'finish stopping'):
                    lifecycle.kill(self.root, started['id'], attachment_only=True)
                self.assertEqual(signals, [signal.SIGTERM, signal.SIGTERM])
                release.touch()
                until(lambda: ended() or popen.exists())
                self.assertFalse(popen.exists())
                facts = agents.runtime(directory)
                self.assertEqual(facts['state'], 'ending')
                self.assertTrue(facts['ending_at'])
                self.assertIn('Kill incomplete', facts['error'])
                self.assertEqual(mailbox.message_record(directory, message['id'])[1]['submission_state'], 'failed')

    def test_force_stopping_a_pre_child_runner_uses_short_grace_and_removes_private_settings(self):
        """A runner forced to exit before Popen cannot clean its own private file."""
        original_prepare = lifecycle._prepare_command

        def prepare(*args):
            command = original_prepare(*args)
            return replace(command, argv=(*command.argv, '--settings', 'synthetic settings fixture'),
                           private_flag='--settings')

        with patch.object(lifecycle, '_prepare_command', prepare):
            started, directory, launch = self.start_at_child_gate('private-settings', 'settings')
        request = read(launch / 'request.json')
        folder = private_files.folder(request['env']['MV2_RUN_DIR'], request['private_file']['family'])
        path = folder / f'{launch.name}.json'
        self.assertTrue(path.is_file())
        elapsed, signals = 0, []
        original_signal = Tmux.signal_child

        def sleep(seconds):
            nonlocal elapsed
            if signals and signals[-1][0] == signal.SIGKILL:
                time.sleep(seconds)
            elapsed += seconds

        def signal_child(backend, properties, facts, signum, **options):
            self.assertTrue(options.get('runner'))
            self.assertTrue(path.is_file(), 'The file belongs to the runner until its exit is proved')
            signals.append((signum, elapsed))
            return original_signal(backend, properties, facts, signum, **options)

        with patch.object(lifecycle, 'time', SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep)), \
                patch.object(Tmux, 'signal_child', signal_child):
            self.assertEqual(lifecycle.kill(self.root, started['id'], attachment_only=True)['state'], 'dormant')
        self.assertFalse((launch / 'native-popen').exists())
        self.assertFalse(path.exists())
        self.assertEqual([number for number, _ in signals], [signal.SIGTERM, signal.SIGKILL])
        self.assertAlmostEqual(signals[1][1] - signals[0][1], 1)

    def test_stop_racing_popen_waits_for_and_signals_the_native_child(self):
        """Popen can create the child before the runner can record its PID. Stop must signal that child, not its runner."""
        launched, directory, launch = self.start_at_child_gate('during-popen', 'popen')
        self.assertTrue((launch / 'native-popen').exists())
        facts = agents.runtime(directory)
        self.assertIs(facts.get('child_start_claimed'), True)
        self.assertNotIn('pid', facts)
        release = launch / 'release-gate'
        signals = []
        original = Tmux.signal_child

        def sleep(seconds):
            if not release.exists():
                with lock(directory / '.launch.lock', blocking=False):
                    self.assertEqual(agents.runtime(directory), facts)
                    release.touch()
                until(lambda: agents.runtime(directory).get('pid'))
            else:
                time.sleep(seconds)

        def signal_child(backend, properties, selected, signum, **options):
            self.assertFalse(options.get('runner'))
            self.assertGreater(selected.get('pid', 0), 0)
            signals.append(signum)
            original(backend, properties, selected, signum, **options)

        with patch.object(lifecycle, 'time', SimpleNamespace(monotonic=time.monotonic, sleep=sleep)), \
                patch.object(Tmux, 'signal_child', signal_child):
            result = lifecycle.kill(self.root, launched['id'], attachment_only=True)
        self.assertEqual(result['state'], 'dormant')
        self.assertEqual(signals, [signal.SIGTERM])

    def test_attachment_only_describes_service_and_terminal_work_ownership(self):
        """kill --attachment-only never requests native cancellation, closes the pane, and says whether the agent's
        work keeps running in a service or ends with the terminal, also for a record naming no owner; a break goes
        unnoticed because an agent trusting a wrong description stops work it meant to keep (5609703)."""
        for owner in ('service', None):
            with self.subTest(owner=owner):
                launched, directory = self.start('attachment-' + str(owner))
                # The child can write seen.json before the runner registers its PID.
                facts = until(lambda: (current := agents.runtime(directory)).get('pid') and current)
                agents.update_runtime(directory, facts['launch_id'],
                                      attachment={'work_owner': owner} if owner else None)
                with patch.object(native, 'stop', side_effect=AssertionError('must not request cancellation')):
                    result = lifecycle.kill(self.root, launched['id'], attachment_only=True)
                reason = result['native_cancellation']['reason']
                self.assertEqual(result['state'], 'dormant')
                self.assertNotIn(launched['runtime']['tmux']['pane'], self.backend.snapshot()[0])
                if owner == 'service':
                    self.assertIn('conversation work was not cancelled', reason)
                else:
                    self.assertNotIn('work was not cancelled', reason)
                    self.assertIn('ends work owned by that process', reason)

    def retain_wrapper(self, launched, directory):
        # Simulate an older/interrupted runner: compatibility paths must still
        # handle dead panes even though normal native exits now remove them.
        os.kill(agents.runtime(directory)['runner_pid'], signal.SIGTERM)
        until(lambda: lifecycle.listing(directory.parents[2])[0]['live'] == 'stopped')

    def test_native_exit_precedes_wrapper_teardown_including_older_panes(self):
        """kill goes native exit, ending, stopped, dormant, removing the pane only after the native process exits and
        keeping the session for resume, and a native process that exits by itself leaves no pane either; fragile
        because the order spans threads, tmux and native stop, and a break silently loses the last turn."""
        with self.subTest('kill'):
            launched, directory = self.spawn()
            identifier = str(uuid4())
            agents.bind_session(self.root, launched['id'], identifier)
            pane = launched['runtime']['tmux']['pane']
            self.backend.run('set-option', '-p', '-t', pane, 'remain-on-exit', 'off')
            cancelling, release, errors, stages = threading.Event(), threading.Event(), [], []
            original = Tmux.run

            def native_stop(*args):
                stages.append(lifecycle.listing(self.root)[0]['live'])
                self.assertEqual(lifecycle.listing(self.root)[0]['status'], '-')
                self.assertEqual(self.backend.run('show-options', '-pv', '-t', pane, 'remain-on-exit'), 'on')
                cancelling.set()
                if not release.wait(3):
                    raise TimeoutError('test release was not signalled')

            def command(backend, *args):
                if args[:1] == ('kill-pane',):
                    row = lifecycle.listing(self.root)[0]
                    stages.append(row['live'])
                    self.assertEqual(row['status'], '-')
                    self.assertIn(pane, self.backend.snapshot()[0])
                    with self.assertRaises(ProcessLookupError):
                        os.kill(row['runtime']['pid'], 0)
                return original(backend, *args)

            def kill():
                try:
                    lifecycle.kill(self.root, launched['id'])
                except Exception as error:
                    errors.append(error)

            with patch.object(native, 'stop', side_effect=native_stop), patch.object(Tmux, 'run', command):
                worker = threading.Thread(target=kill)
                worker.start()
                try:
                    self.assertTrue(cancelling.wait(3))
                    self.assertEqual(lifecycle.listing(self.root)[0]['live'], 'ending')
                finally:
                    release.set()
                    worker.join(10)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(stages, ['ending', 'stopped'])
            row = lifecycle.listing(self.root)[0]
            self.assertEqual((row['live'], row['status']), ('dormant', '-'))
            self.assertNotIn(pane, self.backend.snapshot()[0])
            self.assertEqual(read(directory / 'properties.json')['native_session_id'], identifier)
            resumed = lifecycle.start(self.root, resume=launched['id'], socket_path=self.socket)
            self.assertEqual(resumed['native_session_id'], identifier)
            self.assertEqual(lifecycle.listing(self.root)[0]['live'], 'alive')
        with self.subTest('the native process exits by itself'):
            (self.root / 'harnesses/fake/worker.py').write_text(
                'import os, sys, time\nfrom pathlib import Path\nprint("NATIVE READY", flush=True)\n'
                "while not Path(os.environ['MV2_AGENT_DIR'], 'exit').exists(): time.sleep(.05)\nsys.exit(0)\n")
            launched = lifecycle.start(self.root, 'self-exit', 'a task', 'fake', socket_path=self.socket)
            directory = agents.directory(self.root, launched['id'])
            until(lambda: agents.runtime(directory).get('startup_checked'))  # a clean exit, not a startup failure
            (directory / 'exit').touch()
            until(lambda: agents.runtime(directory).get('state') == 'dormant')
            self.assertEqual(agents.runtime(directory)['exit_code'], 0)
            self.assertNotIn(launched['runtime']['tmux']['pane'], self.backend.snapshot()[0])

    def test_a_dead_wrapper_is_removed_without_signals_or_the_daemon(self):
        """A dead wrapper left by an older or interrupted runner is removed, by kill without signals or the native
        daemon, and by a move or a removal of its agent, each keeping the session; fragile because only older runners
        create it, and a break leaves undeletable panes, signals a reused pid, or leaves a terminal behind for
        records already moved to another universe or the trash (02569a6)."""
        launched, directory = self.spawn()
        identifier = str(uuid4())
        agents.bind_session(self.root, launched['id'], identifier)
        with self.subTest('kill'):
            pane = launched['runtime']['tmux']['pane']
            self.retain_wrapper(launched, directory)
            with patch.object(native, 'stop', side_effect=ConnectionRefusedError(61, 'Connection refused')), \
                    patch.object(Tmux, 'signal_child') as signal_child:
                result = lifecycle.kill(self.root, launched['id'])
            signal_child.assert_not_called()
            self.assertEqual(result['state'], 'dormant')
            self.assertEqual(result['native_cancellation']['state'], 'unknown')
            self.assertIn('unconfirmed', agents.runtime(directory)['error'])
            self.assertNotIn(pane, self.backend.snapshot()[0])
            resumed = lifecycle.start(self.root, resume=launched['id'], socket_path=self.socket)
            self.assertEqual(resumed['native_session_id'], identifier)
        destination = templates.create(self.root / 'subverses/review', 'review', workdir=self.work)
        shutil.copytree(self.root / 'harnesses/fake', destination / 'harnesses/fake')
        with self.subTest('a move to another universe'):
            until(lambda: agents.runtime(directory).get('pid'))
            pane = resumed['runtime']['tmux']['pane']
            self.retain_wrapper(resumed, directory)
            relocate.move_agent(self.root, launched['id'], destination)
            self.assertNotIn(pane, self.backend.snapshot()[0])
            self.assertEqual(lifecycle.listing(destination)[0]['live'], 'dormant')
            resumed = lifecycle.start(destination, resume=launched['id'], socket_path=self.socket)
            self.assertEqual(resumed['native_session_id'], identifier)
        with self.subTest('a removal to the trash'):
            moved = agents.directory(destination, launched['id'])
            until(lambda: agents.runtime(moved).get('pid'))
            pane = resumed['runtime']['tmux']['pane']
            self.retain_wrapper(resumed, moved)
            removed = relocate.remove_agent(destination, launched['id'])
            self.assertNotIn(pane, self.backend.snapshot()[0])
            self.assertEqual(read(Path(removed['trash']) / 'properties.json')['native_session_id'], identifier)

    def test_kill_never_controls_a_pane_or_process_it_cannot_prove_is_its_own(self):
        """kill never controls a pane tagged with another launch or signals a pid that is not its child, and both
        agents can still be stopped once the evidence is right, retrying transient inspection failures without
        escalating unknown proof; fragile because panes and pids get reused and every
        agent runs as the same user, so a break signals an unrelated process."""
        with self.subTest('a pane tagged with another launch'):
            launched, directory = self.start('foreign-pane')
            pane = launched['runtime']['tmux']['pane']
            self.backend.run('set-option', '-p', '-t', pane, '@mv2_launch_id', 'someone-else')
            row = lifecycle.listing(self.root, only=launched['id'])[0]
            self.assertEqual(row['live'], 'unknown')
            self.assertEqual(row['damaged']['file'], str((directory / 'runtime.json').relative_to(self.root)))
            with self.assertRaises(ValueError):
                lifecycle.terminal_action(self.root, launched['id'], 'inspect')
            # The pane was retagged, not exited: the old owned runner is still live.
            cleanup = directory / 'launches' / launched['runtime']['launch_id'] / 'cleanup.json'
            self.assertEqual(read(cleanup)['state'], 'active')
            with patch.object(Tmux, 'signal_child') as signal_child:
                with patch.object(lifecycle, 'TEARDOWN_TIMEOUT', .1), \
                        self.assertRaisesRegex(records.RecordError, 'runtime.json.*tagged terminal.*valid saved'):
                    lifecycle.terminal_action(self.root, launched['id'], 'stop')
                self.assertIn(pane, self.backend.snapshot()[0])
                self.backend.run('kill-pane', '-t', pane)
                # tmux returns before SIGHUP cleanup and the runner's exit.
                until(lambda: attachments.recorded_process_problem(directory, agents.runtime(directory)) is None)
                result = lifecycle.terminal_action(self.root, launched['id'], 'stop')
            signal_child.assert_not_called()
            self.assertEqual(result['state'], 'dormant')
        with self.subTest('a pid that is not its child'):
            launched, directory = self.start('foreign-pid')
            # The child writes seen.json before its runner publishes the PID.
            # Wait for that write so it cannot overwrite our foreign-PID fixture.
            until(lambda: agents.runtime(directory).get('pid'))
            facts = agents.runtime(directory)
            agents.update_runtime(directory, facts['launch_id'], pid=os.getpid())
            with self.assertRaisesRegex(ValueError, 'no longer belongs'):
                lifecycle.kill(self.root, launched['id'])
            self.assertEqual(self.live(launched), 'ending')
            agents.update_runtime(directory, facts['launch_id'], pid=facts['pid'])
            lifecycle.kill(self.root, launched['id'])
            self.assertEqual(self.live(launched), 'dormant')
        for number, case in enumerate(('initial inspection failure', 'transient inspection failure',
                                       'persistent inspection failure', 'replacement during inspection')):
            with self.subTest(case=case):
                launched, directory = self.start('inspection-' + str(number))
                until(lambda: agents.runtime(directory).get('pid_started'))
                saved = agents.runtime(directory)
                signal_child, observe, stop = Tmux.signal_child, lifecycle.observe, native.stop
                signals, failures, cancellations = [], [], []
                def stop_native(*args, **kwargs):
                    result = stop(*args, **kwargs)
                    if case == 'initial inspection failure':
                        # Native cancellation can end its child before core tries
                        # to observe exit or sends any terminal signal itself.
                        signal_child(self.backend, read(directory / 'properties.json'), saved, signal.SIGTERM)
                    cancellations.append(True)
                    return result
                def signal_native(backend, properties, facts, number):
                    signals.append(number)
                    if case == 'transient inspection failure':
                        return signal_child(backend, properties, facts, number)
                def inspect(properties, facts, *args, **kwargs):
                    if failures and case == 'replacement during inspection':
                        self.fail('A replacement launch was observed during the old launch exit wait')
                    if (case == 'initial inspection failure' and cancellations or
                            signals and (not failures or case == 'persistent inspection failure')):
                        failures.append(True)
                        if case == 'replacement during inspection':
                            # Locked, as a real launch publishes it: the live runner's own update can't undo it.
                            with lock(directory / '.runtime.lock'):
                                write(directory / 'runtime.json', {**saved, 'launch_id': str(uuid4())})
                        return {'live': 'unknown', 'reason': 'Process inspection unavailable'}
                    return observe(properties, facts, *args, **kwargs)
                elapsed = 0.
                def advance(seconds):
                    nonlocal elapsed
                    elapsed += seconds
                clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=advance)
                simulated_wait = (patch.object(lifecycle, 'time', clock)
                                  if case == 'persistent inspection failure' else nullcontext())
                try:
                    with simulated_wait, patch.object(Tmux, 'signal_child', signal_native), \
                            patch.object(native, 'stop', side_effect=stop_native), \
                            patch.object(lifecycle, 'observe', side_effect=inspect):
                        if case == 'transient inspection failure':
                            self.assertEqual(lifecycle.kill(self.root, launched['id'])['state'], 'dormant')
                        else:
                            message = 'Outdated launch' if case == 'replacement during inspection' else 'Run mv2 kill'
                            with self.assertRaisesRegex((RuntimeError, ValueError), message):
                                lifecycle.kill(self.root, launched['id'])
                    self.assertEqual(signals, [] if case == 'initial inspection failure' else [signal.SIGTERM],
                                     'Unknown proof must never permit a signal or escalation to SIGKILL')
                    if case == 'persistent inspection failure':
                        self.assertGreater(len(failures), 1, 'Unknown proof must be retried within the existing deadline')
                        self.assertGreaterEqual(elapsed, lifecycle.STOP_GRACE)
                    if case != 'transient inspection failure':
                        self.assertIn(saved['tmux']['pane'], self.backend.snapshot()[0])
                finally:
                    if case == 'replacement during inspection':
                        write(directory / 'runtime.json', saved)
                    # Retrying after process access returns must finish normally.
                    lifecycle.kill(self.root, launched['id'])
                self.assertEqual(self.live(launched), 'dormant')

    def test_kill_can_signal_a_runner_only_with_exact_pre_child_ownership(self):
        """A reused pane PID must never receive a signal without proof that it is the owned runner."""
        properties = {'id': 'worker', 'universe_id': 'universe'}
        pane = {'@mv2_agent_id': 'worker', '@mv2_universe_id': 'universe',
                '@mv2_launch_id': 'launch', 'pane_dead': '0', 'pane_pid': '1234'}
        identity = {'pid': 4321, 'epoch': 1}
        launch = {'launch_id': 'launch', 'runner_pid': 1234, 'tmux': {'pane': '%1'}}
        ending = {**launch, 'ending_at': '2026-12-05T12:00:00Z'}
        fenced = {**ending, 'child_start_claimed': False}
        rows = (
            ('foreign parent', identity, fenced, 9876),
            ('missing server identity', None, fenced, 4321),
            ('missing stop intent', identity, {**launch, 'child_start_claimed': False}, 4321),
            ('registered child', identity, {**fenced, 'pid': 6789}, 4321),
            ('claimed child', identity, {**fenced, 'child_start_claimed': True}, 4321),
            ('unknown child claim', identity, ending, 4321),
            ('non-boolean child claim', identity, {**fenced, 'child_start_claimed': 0}, 4321),
        )
        for case, server, facts, parent in rows:
            with self.subTest(case=case):
                backend = Tmux(self.socket, identity=server)
                inspected = SimpleNamespace(returncode=0, stdout=f' {parent}\n')
                reason = ('Cannot verify that the pane runner belongs to the owned tmux server'
                          if parent != identity['pid'] else 'Cannot prove the owned runner was stopped')
                with patch.object(backend, 'snapshot', return_value=({'%1': pane}, None)), \
                        patch.object(subprocess, 'run', return_value=inspected) as lookup, \
                        patch.object(os, 'kill') as send_signal, self.assertRaisesRegex(ValueError, reason):
                    backend.signal_child(properties, facts, signal.SIGTERM, runner=True)
                send_signal.assert_not_called()
                if parent != identity['pid']:
                    self.assertEqual(lookup.call_args.args[0], ['ps', '-p', '1234', '-o', 'ppid='])
                else:
                    lookup.assert_not_called()

    def test_native_stop_failure_keeps_identity_and_reports_alive(self):
        """An unreachable daemon during kill keeps a live terminal and reports it alive without signalling it, and on
        a dormant agent never loses the session id; a break goes unnoticed until a daemon is down, and then the
        conversation is lost."""
        launched, directory = self.spawn()
        identifier = str(uuid4())
        agents.bind_session(self.root, launched['id'], identifier)
        pane = launched['runtime']['tmux']['pane']
        with self.subTest('a live terminal'):
            with patch.object(native, 'stop', side_effect=RuntimeError('native daemon unreachable')), \
                    patch.object(Tmux, 'signal_child') as signal_child:
                with self.assertRaisesRegex(RuntimeError, 'native daemon unreachable'):
                    lifecycle.kill(self.root, launched['id'])
            signal_child.assert_not_called()
            row = lifecycle.listing(self.root)[0]
            self.assertEqual(row['live'], 'alive')
            self.assertIn('terminal retained', row['runtime']['error'])
            self.assertIn(pane, self.backend.snapshot()[0])
        with self.subTest('a dormant agent'):
            self.backend.run('kill-pane', '-t', pane)
            until(lambda: attachments.recorded_process_problem(directory, agents.runtime(directory)) is None)
            with patch.object(native, 'stop', side_effect=RuntimeError('native daemon unreachable')):
                result = lifecycle.kill(self.root, launched['id'])
            self.assertEqual(result['native_cancellation']['state'], 'unknown')
            self.assertIn('native daemon unreachable', result['native_cancellation']['reason'])
            self.assertEqual(lifecycle.listing(self.root)[0]['live'], 'dormant')
            self.assertEqual(read(directory / 'properties.json')['native_session_id'], identifier)

    def test_a_slow_exit_gets_its_grace_and_a_process_ignoring_term_is_killed_before_wrapper_removal(self):
        """A slow SIGTERM exit may finish, one ignoring it is killed; else Claude loses a write or an orphan stays."""
        script = self.root / 'harnesses/fake/worker.py'
        original = script.read_text()
        cases = (
            ('exits 3 s after SIGTERM, past the old 2 s grace',
             'import signal, sys, time\nfrom pathlib import Path\n'
             'def finish(*_):\n    time.sleep(3)\n    Path(sys.argv[-1]).with_name("finished").write_text("clean")\n'
             '    sys.exit(0)\nsignal.signal(signal.SIGTERM, finish)\n', None),
            ('ignores SIGTERM', 'import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n', 1))
        for number, (case, prefix, grace) in enumerate(cases):
            with self.subTest(case):
                script.write_text(prefix + original)
                launched = lifecycle.start(self.root, f'slow{number}', 'a task', 'fake', socket_path=self.socket)
                directory = agents.directory(self.root, launched['id'])
                until(lambda: (directory / 'seen.json').exists())
                start = time.monotonic()
                with patch.object(lifecycle, 'STOP_GRACE', grace) if grace else nullcontext():
                    lifecycle.kill(self.root, launched['id'])
                waited = time.monotonic() - start
                facts = agents.runtime(directory)
                row = next(row for row in lifecycle.listing(self.root) if row['id'] == launched['id'])
                self.assertEqual(row['live'], 'dormant')
                if grace:
                    self.assertEqual(facts['exit_code'], -signal.SIGKILL)
                    self.assertGreaterEqual(waited, grace)
                else:
                    self.assertNotEqual(facts['exit_code'], -signal.SIGKILL, 'killed before its grace ran out')
                    self.assertEqual(next(directory.glob('launches/*/finished')).read_text(), 'clean')
                    self.assertGreaterEqual(waited, 3)

    def test_slow_parent_lookup_keeps_stop_retryable(self):
        """A timed-out parent lookup may be retried, but must never signal without proof or strand a live agent."""
        script = self.root / 'harnesses/fake/worker.py'
        # Exercise the same escalation after a successful retry at either stage.
        # The child cannot race the grace period by exiting on SIGTERM.
        script.write_text('import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n' + script.read_text())
        run, send_signal = subprocess.run, os.kill
        for stage, offset in (('SIGTERM', 0), ('SIGKILL', 1)):
            with self.subTest(stage=stage):
                launched, directory = self.start('slow-' + stage.lower())
                facts = until(lambda: (current := agents.runtime(directory)).get('pid_started') and current)
                agents.update_runtime(directory, facts['launch_id'], status='idle')
                pid = facts['pid']
                attempts, signals = [], []
                timeout_count = 2

                def slow_parent(argv, *args, **kwargs):
                    if argv == ['ps', '-p', str(pid), '-o', 'ppid='] and 'env' not in kwargs:
                        attempts.append(argv)
                        if offset < len(attempts) <= offset + timeout_count:
                            raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
                    return run(argv, *args, **kwargs)

                def record_signal(target, number):
                    if target == pid and number != 0:
                        signals.append((number, len(attempts)))
                    return send_signal(target, number)

                with patch('multiverse.terminal.tmux.subprocess.run', side_effect=slow_parent), \
                        patch('multiverse.terminal.tmux.os.kill', side_effect=record_signal), \
                        patch.object(lifecycle, 'STOP_GRACE', .1):
                    with self.assertRaisesRegex(RuntimeError, f'lookup timed out.*mv2 stop slow-{stage.lower()} again'):
                        lifecycle.terminal_action(self.root, launched['id'], 'stop')
                    self.assertEqual(len(attempts), offset + 2)
                    self.assertEqual(signals, [(signal.SIGTERM, 1)] if offset else [])
                    retained = agents.runtime(directory)
                    self.assertEqual(retained['state'], facts['state'])
                    self.assertEqual(retained['status'], 'idle')
                    self.assertIsNone(retained.get('ending_at'))
                    self.assertEqual(self.live(launched), 'alive')
                    native.context(self.root, launched['id'])[3].check_session()  # The delivery guard also accepts it.
                    self.assertIn(facts['tmux']['pane'], self.backend.snapshot()[0])

                    # A single timeout is retried. Both signals need their own successful ownership read.
                    attempts.clear()
                    signals.clear()
                    timeout_count = 1
                    self.assertEqual(lifecycle.kill(self.root, launched['id'])['state'], 'dormant')
                    self.assertEqual(len(attempts), 3)
                    term_lookup = 1 if offset else 2
                    self.assertEqual(signals, [(signal.SIGTERM, term_lookup), (signal.SIGKILL, 3)])
                    self.assertEqual(agents.runtime(directory)['exit_code'], -signal.SIGKILL)

    def test_two_stops_can_finish_the_same_launch(self):
        """Both callers should see a stopped agent when their verified signals target the same launch."""
        script = self.root / 'harnesses/fake/worker.py'
        script.write_text('import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n' + script.read_text())
        launched, directory = self.start('two-stops')
        until(lambda: agents.runtime(directory).get('pid_started'))
        first_term = threading.Event()
        let_first_finish = threading.Event()
        outcomes = []
        original = Tmux.signal_child

        def signal_then_wait(backend, properties, facts, number):
            original(backend, properties, facts, number)
            if threading.current_thread() is first and number == signal.SIGTERM:
                first_term.set()
                if not let_first_finish.wait(20):
                    raise TimeoutError('Second stop did not finish')

        def stop_first():
            try:
                outcomes.append(lifecycle.kill(self.root, launched['id'])['state'])
            except Exception as error:
                outcomes.append(error)

        first = threading.Thread(target=stop_first)
        with patch.object(Tmux, 'signal_child', signal_then_wait), patch.object(lifecycle, 'STOP_GRACE', .1):
            first.start()
            try:
                self.assertTrue(first_term.wait(10), 'First stop did not signal the child')
                self.assertEqual(lifecycle.kill(self.root, launched['id'])['state'], 'dormant')
            finally:
                let_first_finish.set()
                first.join(20)
        self.assertFalse(first.is_alive())
        self.assertEqual(outcomes, ['dormant'])
        self.assertEqual(self.live(launched), 'dormant')

    def test_timed_out_stop_keeps_exit_and_newer_stop_records(self):
        """A timeout rollback must never overwrite an exit already recorded or another stop's state."""
        launched, directory = self.start('protected-stop')
        saved = until(lambda: (current := agents.runtime(directory)).get('pid_started') and current)
        for changes in ({'exit_code': 0}, {'ending_at': '2099-01-01T00:00:00+00:00'}):
            with self.subTest(changes=changes):
                attempts = []

                def busy(_properties, facts, _number):
                    attempts.append(facts['ending_at'])
                    if len(attempts) == 2:
                        agents.update_runtime(directory, saved['launch_id'], **changes)
                    raise ChildInspectionTimeout('Native process ownership lookup timed out')

                try:
                    with patch.object(Tmux, 'signal_child', side_effect=busy):
                        with self.assertRaisesRegex(RuntimeError, 'lookup timed out'):
                            lifecycle.kill(self.root, launched['id'])
                    self.assertEqual(len(attempts), 2)
                    latest = agents.runtime(directory)
                    self.assertEqual(latest['state'], 'ending')
                    self.assertEqual(latest['ending_at'], changes.get('ending_at', attempts[0]))
                    for key, expected in changes.items():
                        self.assertEqual(latest[key], expected)
                    self.assertEqual(latest.get('error'), saved.get('error'))
                finally:
                    with lock(directory / '.runtime.lock'):  # or the live runner's own update can bring `changes` back
                        write(directory / 'runtime.json', saved)
        self.assertEqual(lifecycle.kill(self.root, launched['id'])['state'], 'dormant')

    def test_resume_race_never_tears_down_replacement_launch(self):
        """A kill racing a resume never tears down the replacement launch; fragile because it is a race, and the
        resumed agent just vanishes."""
        launched, directory = self.spawn()
        original_signal = Tmux.signal_child
        replacement = []

        def signal_then_resume(backend, properties, facts, signum):
            original_signal(backend, properties, facts, signum)
            until(lambda: lifecycle.listing(self.root)[0]['live'] == 'stopped')
            replacement.append(lifecycle.start(self.root, resume=launched['id'], socket_path=self.socket))

        with patch.object(Tmux, 'signal_child', signal_then_resume), self.assertRaisesRegex(ValueError, 'Outdated launch'):
            lifecycle.kill(self.root, launched['id'])
        row = lifecycle.listing(self.root)[0]
        self.assertEqual(row['live'], 'alive')
        self.assertEqual(row['runtime']['launch_id'], replacement[0]['runtime']['launch_id'])
        self.assertNotIn('error', row['runtime'])
