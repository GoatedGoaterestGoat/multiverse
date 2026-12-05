"""A background listener never consumes messages or survives its launch."""
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import fcntl
import io
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from isolation import track
from test_multiverse import BaseTest, until
from multiverse import cli, store
from multiverse.harnesses.types import AgentIdentitySpec, NativeEndpoint, NativeResult, NativeServiceHandle, ServiceIdentity
from multiverse.runtime import agent_identity, focus_note, listen_proof, native
from multiverse.runtime.process import process_started
from multiverse.tools import deliver, inbox as inbox_tool, listen, report, send
from multiverse.universe import focus, mailbox, sessions


def start_token(pid):
    """A start token from a ps slow enough to time out would be empty, and every process check after it unknown."""
    deadline = time.monotonic() + 30
    while (token := process_started(pid)) is None and time.monotonic() < deadline:
        time.sleep(.1)
    if token is None:
        raise AssertionError(f'No start token for {pid} within 30 s')
    return token


class ListenTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.agent, self.launch, self.native = store.uid(), store.uid(), store.uid()
        self.directory = self.root / 'state/agents' / self.agent
        self.properties = {'id': self.agent, 'name': 'listener', 'harness': 'pi', 'workspace': str(self.work),
                           'universe_id': store.read(self.root / 'universe.json')['id'],
                           'native_session_id': self.native}
        store.write(self.directory / 'properties.json', self.properties)
        token = start_token(os.getpid())
        self.facts = {'launch_id': self.launch, 'state': 'running', 'pid': os.getpid(),
                      'pid_started': token, 'runner_pid': os.getpid(), 'runner_started': token}
        store.write(self.directory / 'runtime.json', self.facts)
        (self.directory / '.launch.lock').touch()
        self.enterContext(patch.dict(os.environ, {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': self.agent,
            'MV2_AGENT_DIR': str(self.directory), 'MV2_LAUNCH_ID': self.launch}))

    def proven(self):
        """Scripted clocks count listen's polls, and a slow ps adds one; the process proof has its own test."""
        self.enterContext(patch.object(listen, 'ended', return_value=False))

    def command(self, *options):
        output, error, code = io.StringIO(), io.StringIO(), 0
        with redirect_stdout(output), redirect_stderr(error), patch.object(sys, 'argv', ['mv2', 'listen', *options]):
            try:
                cli.main()
            except SystemExit as ended:
                code = ended.code
        return code, output.getvalue(), error.getvalue()

    def message(self, delivery='inbox-only'):
        return mailbox.append_message(self.directory, 'quiet work', {'name': 'sender'}, delivery=delivery)

    def test_listen_hands_off_an_opted_in_shell_before_waiting(self):
        """A turn that only listens must still make its tool shell available to the adapter."""
        with patch.dict(os.environ, {'MV2_SHELL_CALLBACK': '1'}), \
                patch.object(native, 'shell_callback', side_effect=OSError('callback unavailable')) as callback, \
                patch.object(listen, '_wait', side_effect=lambda *_: callback.call_count):
            self.assertEqual(listen.run(self.root), 1)
        root, directory, launch, environment = callback.call_args.args
        self.assertEqual((root, directory, launch), (self.root, self.directory, self.launch))
        self.assertEqual(environment['MV2_LAUNCH_ID'], self.launch)

    def test_sandboxed_check_can_use_a_fresh_reply_about_the_same_child(self):
        """An unanswered process check must keep polling until the owning runner proves its current child."""
        facts = {**self.facts, 'runner_listen': True,
                 'runner_pid_namespace': listen_proof.pid_namespace()}
        checks = []
        live = True

        def current():
            checks.append(True)
            return facts if live and len(checks) > 1 else None

        launch = self.directory / 'launches' / self.launch
        launch.mkdir(parents=True)
        proof = listen_proof.RunnerProof(self.directory, self.launch, current)
        proof.start()
        try:
            facts['runner_listen_file'] = proof.identity
            store.write(self.directory / 'runtime.json', facts)
            self.message()
            with patch.object(listen, 'ended', return_value=None):
                self.assertTrue(listen.run(self.root, timeout='0')['ok'])
            self.assertGreaterEqual(len(checks), 2)
            self.assertFalse(listen_proof.check(self.directory, {**facts, 'pid': facts['pid'] + 1}))
            self.assertFalse(listen_proof.check(self.directory, {**facts, 'runner_listen_file': [0, 0]}))
            with patch.object(listen, 'ended', side_effect=(None, True)):
                with self.assertRaisesRegex(ValueError, 'Listening launch has ended'):
                    listen.run(self.root, timeout='0')
            with patch.object(listen_proof, 'direct_checks_ok', return_value=False), \
                    patch.object(listen, 'ended', side_effect=AssertionError('foreign PID namespace')):
                self.assertTrue(listen._processes(facts, self.directory))
                self.assertFalse(listen._processes({**facts, 'runner_listen_file': None}, self.directory))
            with (launch / listen_proof.NAME).open('r+b') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                self.assertFalse(listen_proof.check(self.directory, facts))
            self.assertTrue(listen_proof.check(self.directory, facts))
            live = False
            self.assertFalse(listen_proof.check(self.directory, facts))  # The previous reply is stale.
        finally:
            proof.close()
        self.assertFalse(listen_proof.check(self.directory, facts))

    def note(self, directory):
        """The real turn-end note, saved and committed, with only its native submission left out."""
        with patch.object(native, 'send_or_wake', return_value={'state': 'native_queued', 'ok': True}) as submitted:
            focus_note.run(directory, focus.last(directory)['id'], wait=0)
        self.assertEqual(submitted.call_count, 1)
        self.assertEqual(mailbox.inbox(directory, all_messages=True, limit=None)['messages'][-1]['id'],
                         focus.last(directory)['note'])

    def ledger(self):
        return {name: (self.directory / name).read_bytes() if (self.directory / name).exists() else None
                for name in ('inbox.cursor', 'inbox-state.json', 'native-delivery.json')}

    @contextmanager
    def listener(self, held, *, timeout=None):
        """An owned CLI, with barriers around real lock attempts and the first quiet poll."""
        attempted, polled = self.work / 'attempted', self.work / 'polled'
        attempted.unlink(missing_ok=True)
        polled.unlink(missing_ok=True)
        code = '''import fcntl,os,sys,time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,sys.argv[1])
from multiverse.tools import inbox as inbox_tool, listen, send
from multiverse.tools._common import output
original=fcntl.flock
def locking(fd,operation):
 descriptor=fd.fileno() if hasattr(fd,'fileno') else fd
 if operation & fcntl.LOCK_EX and os.fstat(descriptor).st_ino==Path(sys.argv[3]).stat().st_ino:
  Path(sys.argv[4]).touch()
 return original(fd,operation)
fcntl.flock=locking
def sleeping(delay):
 Path(sys.argv[5]).touch()
 time.sleep(delay)
listen.time=SimpleNamespace(monotonic=time.monotonic,sleep=sleeping)
output(listen.run,render=listen.format_output,root=sys.argv[2],timeout=sys.argv[6] or None)
'''
        process = subprocess.Popen([sys.executable, '-I', '-c', code,
            str(Path(listen.__file__).resolve().parents[2]), str(self.root), str(held),
            str(attempted), str(polled), timeout or ''], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        track(pid=process.pid)
        try:
            yield process, attempted, polled
        finally:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=5)

    def test_waiters_notice_an_inbox_copy_after_only_its_ledger_changes(self):
        """Unread upgrade copies depend on delivery evidence even if the log and read cursor stay unchanged."""
        for waiter in ('listen', 'inbox'):
            with self.subTest(waiter=waiter):
                mailbox.inbox(self.directory)  # Keep each waiter independent if its neighbor fails.
                message = mailbox.append_message(self.directory, 'native notice', {}, delivery='follow-up',
                                                 inbox_only_text='original reply')
                mailbox.update_message(self.directory, message['id'], submission_state='accepted',
                                       native_receipt={'transcript_confirmed': True})
                self.assertEqual(mailbox.inbox(self.directory)['messages'], [])
                tick, changed = 0.0, False
                def sleeping(delay):
                    nonlocal tick, changed
                    if not changed:
                        # Correct only the authoritative delivery evidence. No new append/cursor write.
                        mailbox.update_message(self.directory, message['id'], submission_state='failed',
                                               native_receipt={}, transcript_confirmed_at=None)
                        changed = True
                    tick += max(delay, .2)
                module = listen if waiter == 'listen' else inbox_tool
                with patch.object(module, 'time', SimpleNamespace(monotonic=lambda: tick, sleep=sleeping)):
                    result = (listen.run(self.root, timeout='1') if waiter == 'listen' else
                              inbox_tool.run(self.root, agent=self.agent, wait=True, peek=True, timeout='1'))
                self.assertTrue(changed)
                self.assertTrue(result.get('ok', True), result)
                self.assertEqual([m['text'] for m in mailbox.inbox(self.directory)['messages']], ['original reply'])

    def test_a_report_reminds_only_its_current_live_listener(self):
        """An agent that starts work should stop its own listener, even when an old listener's lock remains."""
        advice = "Stop your mv2 listen background shell while you work."
        launch = self.directory / 'launches' / self.launch
        launch.mkdir(parents=True)
        self.assertNotIn(advice, report.cli_run(self.root, agent=self.agent, phase='working'))
        with store.lock(launch / focus.LISTENING):
            self.assertNotIn(advice, report.cli_run(self.root, agent=self.agent, phase='working'))
        with self.listener(self.directory / '.launch.lock') as (process, _, polled):
            until(polled.exists)
            self.assertIsNone(process.poll())
            focus.start(self.directory)
            try:
                line = report.cli_run(self.root, agent=self.agent, phase='working')
                self.assertEqual(line.splitlines()[-1], advice)
                self.assertNotIn(advice, report.cli_run(self.root, agent=self.agent, summary='Still working'))
                self.assertNotIn(advice, report.cli_run(self.root, agent=self.agent, phase='blocked', blocked_on='user'))
                for phase in ('starting', 'blocked', 'done'):
                    with self.subTest(phase=phase):
                        self.assertNotIn(advice, report.cli_run(self.root, agent=self.agent, phase=phase))
            finally:
                focus.end(self.directory)
            probe = os.open(launch, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertNotIn(advice, report.cli_run(self.root, agent=self.agent, phase='working'))
            finally:
                os.close(probe)
            stable_env = {key: value for key, value in os.environ.items() if key != 'MV2_LAUNCH_ID'}
            stable = agent_identity.AgentActor(self.root, self.directory, self.agent, 'listener')
            with patch.dict(os.environ, stable_env, clear=True), patch.object(agent_identity, 'actor', return_value=stable):
                self.assertIn(advice, report.cli_run(self.root, agent=self.agent, phase='working'))
            environment = {key: value for key, value in os.environ.items() if not key.startswith('MV2_')}
            with patch.dict(os.environ, environment, clear=True):
                self.assertNotIn(advice, report.cli_run(self.root, agent=self.agent, phase='working'))
        self.assertNotIn(advice, report.cli_run(self.root, agent=self.agent, phase='working'))
        current = store.uid()
        (self.directory / 'launches' / current).mkdir()
        real_running = listen.running

        def replace_before_probe(directory, launch_id):
            store.write(self.directory / 'runtime.json', {**self.facts, 'launch_id': current})
            return real_running(directory, launch_id)

        with focus.listening(self.directory, launch_id=current), \
                patch.object(listen, 'running', side_effect=replace_before_probe):
            self.assertNotIn(advice, report.cli_run(self.root, agent=self.agent, phase='working'))
        with focus.listening(self.directory, launch_id=self.launch), \
                patch.dict(os.environ, {'MV2_LAUNCH_ID': current}):
            self.assertNotIn(advice, report.cli_run(self.root, agent=self.agent, phase='working'))

    def test_listen_notifies_for_unread_manual_messages_and_never_consumes_them(self):
        """A background notification must neither repeat native prompts nor mark quiet work read before the agent sees it."""
        for delivery in ('steer', 'follow-up'):
            self.message(delivery)
        before = self.ledger()
        code, output, _ = self.command('--timeout', '0')
        self.assertEqual(code, 1)
        self.assertIn('Timed out', output)
        self.assertEqual(self.ledger(), before)

        arrived = False
        def arrives(_):
            nonlocal arrived
            # The listener has no default deadline and emits nothing while waiting.
            self.assertEqual(sys.stdout.getvalue(), '')
            if not arrived:
                self.message()
                arrived = True
            else:
                time.sleep(.01)
        with patch.object(listen, 'time', SimpleNamespace(monotonic=time.monotonic, sleep=arrives)):
            code, output, error = self.command()
        self.assertEqual((code, output, error), (0, 'inbox message from sender\n', ''))
        self.assertTrue(arrived)
        self.assertEqual(self.ledger(), before)
        # Immediate success leaves the same message unread too.
        self.assertEqual(self.command('--timeout', '0')[:2], (0, output))
        for _ in range(50):
            self.message()
        self.assertEqual(self.command()[:2], (0, '51 unread inbox messages\n'))
        self.assertEqual(self.ledger(), before)
        self.assertEqual(len(mailbox.inbox(self.directory)['messages']), 50)
        self.assertEqual(self.command()[:2], (0, 'inbox message from sender\n'))
        mailbox.inbox(self.directory)
        before = self.ledger()
        self.assertEqual(self.command('--timeout', '0')[0], 1)
        self.assertEqual(self.ledger(), before)

    def test_a_failed_delivery_wakes_listen_after_focus_and_can_be_read_once(self):
        """A failure can arrive after the inbox cursor passes its row, even while a listener is focused."""
        self.proven()
        message = self.message('steer')
        self.assertEqual(mailbox.inbox(self.directory)['messages'], [])
        adapter = SimpleNamespace(send=Mock(return_value=NativeResult('error', 'test delivery rejected')))

        def fail():
            focus.start(self.directory)
            receipt = native.deliver(self.root, self.agent, message['id'])
            self.assertEqual(receipt['reason'], 'test delivery rejected')

        def release():
            self.assertEqual(sys.stdout.getvalue(), '')
            self.assertTrue(focus.listener(self.directory))
            focus.end(self.directory)

        steps = [fail, release]
        with patch.object(native.harnesses, 'load', return_value=adapter), patch.object(native, 'owned'), \
                patch.object(native, 'observe', return_value={'live': 'alive'}), \
                patch.object(listen, 'time', SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: steps.pop(0)())):
            code, output, error = self.command()
        self.assertEqual(steps, [])
        adapter.send.assert_called_once()
        self.assertEqual((code, output, error),
                         (0, 'inbox message from sender. It could not be delivered. Run mv2 inbox to read it.\n', ''))
        self.assertIsNone(focus.last(self.directory)['report'])
        before = self.ledger()
        self.assertEqual(self.command('--timeout', '0'), (0, output, ''))
        self.assertEqual(self.ledger(), before)
        self.assertEqual([row['text'] for row in inbox_tool.run(self.root, agent=self.agent)['messages']],
                         ['quiet work'])
        self.assertEqual(self.command('--timeout', '0')[0], 1)
        saved, tracking = mailbox.message_record(self.directory, message['id'])
        self.assertEqual((saved['delivery'], tracking['submission_state']), ('steer', 'failed'))

    def test_listen_only_wakes_for_a_cancelled_or_failed_delivery_with_no_positive_receipt(self):
        """A retry or late receipt can supersede an old failure without changing inbox history."""
        self.proven()
        message = self.message('follow-up')
        adapter = SimpleNamespace(send=Mock(side_effect=[
            NativeResult('error', 'test delivery rejected'), NativeResult('native_queued')]))
        with patch.object(native.harnesses, 'load', return_value=adapter), patch.object(native, 'owned'), \
                patch.object(native, 'observe', return_value={'live': 'alive'}):
            self.assertFalse(native.deliver(self.root, self.agent, message['id'])['ok'])
            self.assertTrue(native.deliver(self.root, self.agent, message['id'], retry=True)['ok'])
        for state in ('accepted', 'submitting', 'unknown', 'pending'):
            with self.subTest(state=state):
                mailbox.update_message(self.directory, message['id'], submission_state=state)
                self.assertEqual(self.command('--timeout', '0')[0], 1)
        mailbox.update_message(self.directory, message['id'], submission_state='failed', dismissed_at=store.now())
        self.assertIn('could not be delivered', self.command('--timeout', '0')[1])
        mailbox.update_message(self.directory, message['id'], submission_state='cancelled')
        self.assertIn('could not be delivered', self.command('--timeout', '0')[1])
        mailbox.update_message(self.directory, message['id'], native_receipt={'transcript_confirmed': True})
        self.assertEqual(self.command('--timeout', '0')[0], 1)

        mailbox.update_message(self.directory, message['id'], native_receipt=None,
                               attempts=[{'delivery_receipt': {'value': {'transcript_confirmed': True}}}])
        self.assertEqual(self.command('--timeout', '0')[0], 1)
        refusal = {'state': 'unavailable', 'value': {'launch_only': True, 'final': True}}
        mailbox.update_message(self.directory, message['id'], submission_state='launch-only',
                               dismissed_at=None, attempts=[refusal], last_receipt=refusal)
        self.assertEqual(mailbox.message_record(self.directory, message['id'])[1]['submission_state'], 'launch-only')
        self.assertEqual(self.command('--timeout', '0')[0], 1)
        temporary = {'state': 'unavailable', 'value': {'launch_only': True, 'final': False}}
        mailbox.update_message(self.directory, message['id'], submission_state='failed',
                               attempts=[temporary], last_receipt=temporary)
        self.assertEqual(mailbox.message_record(self.directory, message['id'])[1]['submission_state'], 'failed')
        self.assertEqual(self.command('--timeout', '0')[0], 1)

    def test_new_failures_behind_cursor_stay_with_their_conversation(self):
        """Old records and retirement must not surface a missed message in a newly launched conversation."""
        self.proven()
        lost = self.message('steer')
        failed = self.message('follow-up')
        legacy = self.message('steer')
        # Old writers had no marker. Start with the cursor beyond all three rows.
        store.write(self.directory / 'inbox-state.json', {legacy['id']: {
            'submission_state': 'failed', 'attempts': [{'state': 'error', 'reason': 'previous release'}],
        }})
        self.assertEqual(mailbox.inbox(self.directory)['messages'], [])
        self.assertEqual(self.command('--timeout', '0')[0], 1)
        # Looking at old evidence, or rewriting it, does not backfill a copy.
        mailbox.update_message(self.directory, legacy['id'], submission_state='failed')
        self.assertEqual(self.command('--timeout', '0')[0], 1)
        mailbox.update_message(self.directory, lost['id'], target_session=self.native, submission_state='cancelled',
                               last_receipt={'state': 'cancelled', 'value': {'lost_when_stopped': True}})
        mailbox.update_message(self.directory, failed['id'], target_session=self.native, submission_state='failed',
                               attempts=[{'state': 'error', 'reason': 'rejected'}])
        lines = []
        with patch.object(native, 'finalize_launch_only', return_value=None):
            deliver.run(self.root, agent=self.agent, check=True, _present=lines.append)
            self.assertIn(
                'listener: message "quiet work" not delivered: lost when the agent stopped. '
                "If the harness restored a draft, it has not been submitted. It is waiting in listener's inbox.",
                lines,
            )
            lines.clear()
            deliver.run(self.root, agent=self.agent, dismiss=True, _present=lines.append)
        self.assertEqual(lines, ['listener: 2 delivery failures dismissed; kept in history. Nothing resent. '
                                 "1 of the messages just dismissed is still waiting in listener's inbox."])
        self.assertEqual(self.command('--timeout', '0')[:2], (0, '2 unread inbox messages. 2 could not be delivered. '
                                                              'Run mv2 inbox to read them.\n'))
        self.assertEqual([row['id'] for row in mailbox.inbox(self.directory, peek=True)['messages']],
                         [lost['id'], failed['id']])

        replacement = {**self.properties, 'native_session_id': store.uid(), 'native_storage_environment': {}}
        sessions.retire(self.root, self.directory, self.native, replacement, store.uid())
        self.assertEqual(mailbox.inbox(self.directory, peek=True)['messages'], [])
        self.assertEqual(self.command('--timeout', '0')[0], 1)
        (self.directory / 'sessions.jsonl').unlink()
        self.assertEqual(mailbox.inbox(self.directory, peek=True)['messages'], [])

    def test_failed_delivery_does_not_change_which_held_messages_listen_claims(self):
        """The focus note and listener share the held claim, but the failure remains independently unread."""
        self.proven()
        failed_line = 'inbox message from sender. It could not be delivered. Run mv2 inbox to read it.\n'
        mixed_line = ('2 unread inbox messages (including 1 steer/follow-up message held during focus mode). '
                      '1 could not be delivered. Run mv2 inbox to read them.\n')
        for note_first, line, claim in ((False, mixed_line, 'listener'), (True, failed_line, 'note')):
            with self.subTest(note_first=note_first):
                pending = self.message('steer')

                def hold_and_fail():
                    focus.start(self.directory)
                    focus.hold(self.directory, lambda focus_id: mailbox.append_message(
                        self.directory, 'held', {'name': 'sender'}, 'inbox-only', intended='steer', focus=focus_id))
                    mailbox.update_message(self.directory, pending['id'], submission_state='failed')

                def release():
                    self.assertEqual(sys.stdout.getvalue(), '')
                    self.assertTrue(focus.listener(self.directory))
                    focus.end(self.directory)
                    if note_first:
                        self.note(self.directory)

                steps = [hold_and_fail, release]
                with patch.object(listen, 'time', SimpleNamespace(monotonic=time.monotonic,
                                                                 sleep=lambda _: steps.pop(0)())):
                    self.assertEqual(self.command(), (0, line, ''))
                self.assertEqual(focus.last(self.directory)['report'], claim)
                self.assertEqual([row['text'] for row in mailbox.inbox(self.directory)['messages']],
                                 ['quiet work', 'held'])

    def test_listen_notices_failure_before_native_submission(self):
        """A separate pre-submission failure marker can arrive without changing the inbox or delivery ledger."""
        self.proven()
        message = self.message('follow-up')
        mailbox.inbox(self.directory)
        # An existing marker directory must also show a change when a new entry is recorded.
        (self.directory / 'inbox-unsubmitted').mkdir()
        sleeps = [lambda: mailbox.record_unsubmitted(self.directory, message['id'], 'failed preflight')]
        with patch.object(listen, 'time', SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: sleeps.pop(0)())):
            code, output, error = self.command()
        self.assertEqual((code, error, sleeps), (0, '', []))
        self.assertIn('could not be delivered', output)

    def test_listen_stops_when_its_launch_ends_even_with_stable_conversation_identity(self):
        """Cached Codex identity and stale running records must not leave an old background listener watching a replacement."""
        spec = AgentIdentitySpec('fixture-v1', 'FIXTURE_THREAD', ('FIXTURE_HOME',))
        service = NativeServiceHandle(ServiceIdentity('fixture', {'FIXTURE_HOME': str(self.work)}),
                                      NativeEndpoint('unix-websocket', str(self.work / 'service.sock')))
        rows = [('replaced', {'launch_id': store.uid()}), ('stopped', {'state': 'stopped'}),
                ('ending', {'ending_at': store.now()}), ('exited successfully', {'exit_code': 0}),
                ('failed', {'state': 'failed'}), ('missing', None)]
        for stable in (False, True):
            properties = dict(self.properties)
            env = dict(os.environ)
            if stable:
                properties['native_service_identity'] = asdict(service.identity)
                properties['agent_identity'] = agent_identity.record(spec, properties, service)
                env.pop('MV2_LAUNCH_ID', None)
                env.update(MV2_IDENTITY_MODE=spec.mode, FIXTURE_THREAD=self.native, FIXTURE_HOME=str(self.work))
            store.write(self.directory / 'properties.json', properties)
            for name, changes in rows:
                with self.subTest(stable=stable, end=name), patch.dict(os.environ, env, clear=True):
                    store.write(self.directory / 'runtime.json', self.facts)
                    before = self.ledger()
                    def end(_):
                        if changes is None:
                            (self.directory / 'runtime.json').unlink()
                        else:
                            store.write(self.directory / 'runtime.json', {**self.facts, **changes})
                        self.message()  # An unread message never lets an ended launch succeed.
                    slept = Mock(side_effect=end)
                    with patch.object(listen, 'time', SimpleNamespace(monotonic=time.monotonic, sleep=slept)):
                        code, output, error = self.command()
                    self.assertEqual(code, 1, (output, error))
                    self.assertIn('launch', error)
                    self.assertEqual(slept.call_count, 1)
                    self.assertEqual(self.ledger(), before)
                    mailbox.inbox(self.directory, limit=None)
        store.write(self.directory / 'properties.json', self.properties)
        for pid in ('pid', 'runner_pid'):
            with self.subTest(crashed=pid):
                # A reused PID is gone even if runtime.json still says running.
                facts = {**self.facts, 'pid_started' if pid == 'pid' else 'runner_started':
                         'Mon Jan 1 00:00:00 2001'}
                store.write(self.directory / 'runtime.json', facts)
                code, _, error = self.command('--timeout', '0')
                self.assertEqual(code, 1)
                self.assertIn('launch has ended', error)

        for pid in ('pid', 'runner_pid'):
            with self.subTest(crash_between_polls=pid):
                frontend = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])
                track(pid=frontend.pid)
                store.write(self.directory / 'runtime.json', {**self.facts, pid: frontend.pid,
                    'pid_started' if pid == 'pid' else 'runner_started': start_token(frontend.pid)})
                clock = [0.0]
                def crash_and_arrive(delay):
                    frontend.terminate()
                    frontend.wait(timeout=5)
                    self.message()
                    clock[0] += delay
                try:
                    with patch.object(listen, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=crash_and_arrive)):
                        with self.assertRaisesRegex(ValueError, 'launch has ended'):
                            listen.run(self.root)
                finally:
                    if frontend.poll() is None:
                        frontend.terminate()
                        frontend.wait(timeout=5)
                    mailbox.inbox(self.directory, limit=None)

        store.write(self.directory / 'runtime.json', self.facts)
        read = mailbox.inbox
        for sustained in (False, True):
            with self.subTest(unknown='sustained' if sustained else 'once'):
                self.message()
                checks, reads, clock = [], [], [0.0]
                def unknown(record):
                    checks.append(record)
                    return None if sustained or len(checks) == 1 else False
                def reading(*args, **options):
                    reads.append(len(checks))
                    return read(*args, **options)
                def tick(delay):
                    clock[0] += delay
                    if clock[0] > 4 * listen.UNKNOWN_SECONDS:
                        raise AssertionError('An unknown process check never ended the listener')
                with patch.object(listen, 'ended', side_effect=unknown), \
                        patch.object(mailbox, 'inbox', side_effect=reading), \
                        patch.object(listen, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=tick)):
                    # Even a zero timeout waits for a check that can be told: "timed out" would hide the message.
                    if sustained:
                        with self.assertRaisesRegex(ValueError, 'Cannot verify'):
                            listen.run(self.root, timeout='0')
                    else:
                        self.assertTrue(listen.run(self.root, timeout='0')['ok'])
                # Once: read only after a later poll proved both processes. Sustained: never read, then refused.
                self.assertEqual(reads, [] if sustained else [4])
                if sustained:
                    self.assertGreaterEqual(clock[0], listen.UNKNOWN_SECONDS)
                mailbox.inbox(self.directory, limit=None)
        for first in ('unknown', 'proven'):
            with self.subTest(unknown='proof of a pair the launch replaced', first=first):
                # The launch records new processes between the proof and the read: both the read and the timeout
                # wait for proof of the current ones, whether or not a check was unknown before.
                self.message()
                moved, seen = self.facts['pid'] + 1, []
                swap = 4 if first == 'unknown' else 2
                def replaced(record):
                    seen.append(record['pid'])
                    if len(seen) == swap:
                        store.write(self.directory / 'runtime.json', {**self.facts, 'pid': moved})
                    return None if first == 'unknown' and len(seen) == 1 else False
                with patch.object(listen, 'ended', side_effect=replaced):
                    self.assertTrue(listen.run(self.root, timeout='0')['ok'])
                self.assertIn(moved, seen)
                store.write(self.directory / 'runtime.json', self.facts)
                mailbox.inbox(self.directory, limit=None)
        for moved in (False, True):
            with self.subTest(unknown='a quiet check that becomes a read', moved=moved):
                # After an empty read and an unknown check, a message (and maybe new processes) arrives during the
                # last quiet check before the deadline: the listener reads it with fresh proof, never "Timed out".
                clock, checks = [0.0], []
                def quiet(facts, _directory):
                    checks.append(facts['pid'])
                    if len(checks) == 3:
                        if moved:
                            store.write(self.directory / 'runtime.json', {**self.facts, 'pid': facts['pid'] + 1})
                        self.message()
                    return len(checks) != 2
                def tick(delay):
                    clock[0] += delay
                    self.assertLess(clock[0], 5)
                with patch.object(listen, '_processes', side_effect=quiet), \
                        patch.object(listen, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=tick)):
                    self.assertTrue(listen.run(self.root, timeout='1.1')['ok'])
                self.assertEqual(checks, [self.facts['pid']] * 3 + [self.facts['pid'] + moved])
                store.write(self.directory / 'runtime.json', self.facts)
                mailbox.inbox(self.directory, limit=None)
        with self.subTest(unknown='answered while the launch lock stays busy'):
            # An answered check ends the unknown period even when the lock keeps the pair comparison waiting.
            clock, checks = [0.0], []
            def answered(_facts, _directory):
                checks.append(clock[0])
                return len(checks) != 1
            def tick(delay):
                clock[0] += delay
            with (self.directory / '.launch.lock').open('r+') as busy:
                fcntl.flock(busy, fcntl.LOCK_EX)
                with patch.object(listen, '_processes', side_effect=answered), \
                        patch.object(listen, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=tick)):
                    result = listen.run(self.root, timeout=str(2 * listen.UNKNOWN_SECONDS))
            self.assertEqual(result['ok'], False)
            self.assertGreater(checks[-1], listen.UNKNOWN_SECONDS)
            mailbox.inbox(self.directory, limit=None)
        with self.subTest(unknown='a late answer'):
            # No check starts once the first unanswered one began UNKNOWN_SECONDS ago, however slow each is.
            self.message()
            clock, checks = [0.0], []
            def slow(_facts, _directory):
                clock[0] += 3.9
                checks.append(clock[0])
                return len(checks) == 9
            def tick(delay):
                clock[0] += delay
            with patch.object(listen, '_processes', side_effect=slow), \
                    patch.object(listen, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=tick)):
                with self.assertRaisesRegex(ValueError, 'Cannot verify'):
                    listen.run(self.root, timeout='0')
            self.assertLess(len(checks), 9)
            mailbox.inbox(self.directory, limit=None)

    def test_lock_contention_never_extends_the_deadline_or_adopts_another_launch(self):
        """Native sends, inbox readers and focus changes can hold locks; waiting must still time out or end with its
        original launch."""
        spec = AgentIdentitySpec('fixture-v1', 'FIXTURE_THREAD', ('FIXTURE_HOME',))
        service = NativeServiceHandle(ServiceIdentity('fixture', {'FIXTURE_HOME': str(self.work)}),
                                      NativeEndpoint('unix-websocket', str(self.work / 'service.sock')))
        properties = {**self.properties, 'native_service_identity': asdict(service.identity)}
        properties['agent_identity'] = agent_identity.record(spec, properties, service)
        store.write(self.directory / 'properties.json', properties)
        env = {**os.environ, 'MV2_IDENTITY_MODE': spec.mode, 'FIXTURE_THREAD': self.native, 'FIXTURE_HOME': str(self.work)}
        env.pop('MV2_LAUNCH_ID', None)
        for lock_name in ('.launch.lock', '.inbox.lock', '.focus.lock'):
            held = self.directory / lock_name
            held.touch()
            for case in ('timeout', 'replacement', 'handoff'):
                with self.subTest(lock=lock_name, case=case), patch.dict(os.environ, env, clear=True):
                    store.write(self.directory / 'runtime.json', self.facts)
                    mailbox.inbox(self.directory, limit=None)
                    before = self.ledger()
                    with held.open('r+') as handle:
                        if case != 'replacement':
                            fcntl.flock(handle, fcntl.LOCK_EX)
                        # A deadline far shorter than the 0.5 s below, so a busy focus lock is seen holding back an
                        # expired timeout. A slow ps only delays the exit, well within communicate's 10 s.
                        with self.listener(held, timeout='0.2' if case == 'timeout' else None) as (child, attempted, polled):
                            def reached(path):
                                if path.exists():
                                    return True
                                if child.poll() is not None:
                                    self.fail(f'Listener exited before barrier: {child.communicate()}')
                                return False
                            if case == 'replacement':
                                until(lambda: reached(polled))
                                fcntl.flock(handle, fcntl.LOCK_EX)
                                attempted.unlink(missing_ok=True)
                                # Make the next iteration inspect the inbox too.
                                (self.directory / 'inbox.jsonl').touch()
                            until(lambda: reached(attempted))
                            if case == 'timeout' and lock_name == '.focus.lock':
                                # A busy focus lock may be a focus starting: the timeout waits for it to free.
                                freed_after = time.monotonic() + 0.5
                                until(lambda: time.monotonic() >= freed_after)
                                self.assertIsNone(child.poll())
                                fcntl.flock(handle, fcntl.LOCK_UN)
                            if case != 'timeout':
                                store.write(self.directory / 'runtime.json', {**self.facts, 'launch_id': store.uid()})
                            if case == 'handoff':
                                fcntl.flock(handle, fcntl.LOCK_UN)
                                self.message()
                            try:
                                output, error = child.communicate(timeout=10)
                            except subprocess.TimeoutExpired:
                                self.fail(f'Listener remained blocked on {lock_name} during {case}')
                            self.assertNotEqual(child.returncode, 0, output + error)
                            self.assertIn('Timed out' if case == 'timeout' else 'Listening launch', output + error)
                        fcntl.flock(handle, fcntl.LOCK_UN)
                    self.assertEqual(self.ledger(), before)
                    mailbox.inbox(self.directory, limit=None)

    def test_a_focus_holds_the_report_until_it_ends_and_the_listener_claims_it(self):
        """listen is refused while focused, and one already running reports nothing during a focus, not even a
        timeout, then what is unread once it ends, naming the held messages and claiming the report so the turn-end
        note stays quiet, or leaving out what a note that came first announced; a break interrupts the agent while
        the user answers, or tells it twice."""
        self.proven()
        focus.start(self.directory)
        with patch.object(listen, 'time', SimpleNamespace(monotonic=time.monotonic,
                                                           sleep=Mock(side_effect=AssertionError('listen waited while focused')))):
            code, _, error = self.command('--timeout', '0')
        self.assertEqual((code, 'end focus mode first' in error), (1, True))
        focus.end(self.directory)

        # Registration never waits: with the turn-end note's probe holding it, the listener still listens,
        # and registers on a later poll.
        probe = (self.directory / focus.LISTENING).open('a')
        fcntl.flock(probe, fcntl.LOCK_EX)
        steps = [lambda: probe.close(), lambda: (self.assertTrue(focus.listener(self.directory)), self.message())]
        # Only listen's own clock: subprocess waits on the real time.sleep for the process checks.
        with patch.object(listen, 'time', SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: steps.pop(0)())):
            self.assertEqual(self.command()[:2], (0, 'inbox message from sender\n'))
        self.assertEqual(steps, [])
        mailbox.inbox(self.directory, limit=None)

        def held():
            focus.hold(self.directory, lambda focus_id: mailbox.append_message(
                self.directory, 'stop', {'name': 'sender'}, 'inbox-only', intended='steer', focus=focus_id))
        def quiet():
            self.assertEqual(sys.stdout.getvalue(), '')
            self.assertTrue(focus.listener(self.directory))
        def note_first(directory):
            # The turn-end note gave up waiting for this held-up listener and told the agent itself.
            focus.end(directory)
            self.note(directory)
        for read_during_focus, timed, noted in ((False, False, False), (True, False, False), (False, True, False),
                                                (False, False, True)):
            with self.subTest(read_during_focus=read_during_focus, timed=timed, noted=noted):
                steps = [focus.start, lambda _: (held(), self.message()), lambda _: quiet(),
                         *([mailbox.inbox] if read_during_focus else []), note_first if noted else focus.end]
                if read_during_focus:
                    steps.append(lambda _: (quiet(), self.message()))   # nothing unread at the end: keep waiting
                clock = [0.0]
                def step(delay):
                    clock[0] += delay   # a timed listener's 0.1 s runs out during the focus
                    steps.pop(0)(self.directory)
                with patch.object(listen, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=step)):
                    code, output, _ = self.command(*(['--timeout', '0.1'] if timed else []))
                self.assertEqual(steps, [])
                latest = focus.last(self.directory)
                if read_during_focus or noted:
                    # Only the inbox-only message, after a note that came first announced the held one.
                    self.assertEqual((code, output, latest['report']),
                                     (0, 'inbox message from sender\n', 'note' if noted else None))
                else:
                    self.assertEqual((code, output, latest['report']), (0, '2 unread inbox messages (including 1 '
                                     'steer/follow-up message held during focus mode)\n', 'listener'))
                    before = len(mailbox.inbox(self.directory, all_messages=True, limit=None)['messages'])
                    self.assertIsNone(focus_note.run(self.directory, latest['id'], wait=0))
                    self.assertEqual(len(mailbox.inbox(self.directory, all_messages=True, limit=None)['messages']), before)
                self.assertFalse(focus.listener(self.directory))
                mailbox.inbox(self.directory, limit=None)

    def test_a_report_or_timeout_never_crosses_a_focus_boundary(self):
        """A focus that starts as listen prints waits for the line, a timeout never prints into a focus that began
        during its checks, a failed print claims nothing, and a focus that began as the listener started counts as
        one it waited through; each break wakes the agent during a focus, or loses or repeats the turn-end note."""
        self.proven()
        def held():
            focus.hold(self.directory, lambda focus_id: mailbox.append_message(
                self.directory, 'stop', {'name': 'sender'}, 'inbox-only', intended='steer', focus=focus_id))
        clock = [0.0]
        def run(steps, **options):
            def step(delay):
                clock[0] += delay
                steps.pop(0)(self.directory)
            with patch.object(listen, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=step)):
                result = listen.run(self.root, **options)
            self.assertEqual(steps, [])
            return result

        # A focus that starts while the line is printed waits until it is out.
        self.message()
        waited = []
        def slow_print(result):
            starting = threading.Thread(target=focus.start, args=(self.directory,))
            starting.start()
            starting.join(0.3)
            waited.append(starting.is_alive())
            self.addCleanup(starting.join, 5)
        self.assertTrue(run([], _present=slow_print)['ok'])
        until(lambda: focus.current(self.directory))
        self.assertEqual(waited, [True])
        focus.end(self.directory)
        mailbox.inbox(self.directory, limit=None)

        # A focus that begins during the process check holds back an expired timeout until it ends.
        original, printed, checked = listen._processes, [], []
        def focus_during_check(facts, directory):
            if not checked:
                checked.append(True)
                focus.start(self.directory)
            return original(facts, directory)
        with patch.object(listen, '_processes', side_effect=focus_during_check):
            result = run([focus.end], timeout='0',
                         _present=lambda result: printed.append(focus.current(self.directory)))
        self.assertEqual((result['ok'], printed), (False, [None]))

        # A print that failed claims nothing, so the turn-end note still goes.
        focus.start(self.directory)
        held()
        focus.end(self.directory)
        def broken(result):
            raise BrokenPipeError()
        with self.assertRaises(BrokenPipeError):
            run([], _present=broken)
        self.assertIsNone(focus.last(self.directory)['report'])
        with patch.object(send, 'run', return_value={'ok': True}) as sent:
            focus_note.run(self.directory, focus.last(self.directory)['id'], wait=0)
        self.assertEqual(sent.call_count, 1)
        mailbox.inbox(self.directory, limit=None)

        # A focus that begins just after the listener's check: the note that came first is not repeated.
        current, begun = focus.current, []
        def begin_after_check(directory):
            found = current(directory)
            if not begun:
                begun.append(True)
                focus.start(directory)
            return found
        def note_first(directory):
            focus.end(directory)
            self.note(directory)
        lines = []
        with patch.object(focus, 'current', side_effect=begin_after_check):
            run([lambda _: held(), note_first, lambda _: self.message()],
                _present=lambda result: lines.append(result['line']))
        self.assertEqual((lines, focus.last(self.directory)['report']), (['inbox message from sender'], 'note'))
        mailbox.inbox(self.directory, limit=None)

        # A focus that ends during the process check: what it held is read before an expired timeout.
        def end_during_check(facts, directory):
            proven = original(facts, directory)
            focus.end(self.directory)
            return proven
        def focus_and_hold(directory):
            focus.start(directory)
            held()
            clock[0] += 2   # held up past both the deadline and the next process check
        with patch.object(listen, '_processes', side_effect=end_during_check):
            result = run([focus_and_hold, lambda _: None], timeout='0.1')   # the read, on the next poll
        self.assertEqual(result, {'ok': True, 'line': 'inbox message from sender (a steer/follow-up message held '
                                                      'during focus mode)'})
        mailbox.inbox(self.directory, limit=None)

        # After a focus, a busy launch lock lets an expired timeout finish; the held message stays unread.
        launch_lock = (self.directory / '.launch.lock').open('r+')
        self.addCleanup(launch_lock.close)
        def end_and_hold_the_launch_lock(directory):
            focus.end(directory)
            fcntl.flock(launch_lock, fcntl.LOCK_EX)   # as a native submission might, for as long as it likes
        # One more poll would find no step left: the expired listener must finish on the poll after the focus.
        result = run([focus_and_hold, end_and_hold_the_launch_lock], timeout='0.1')
        self.assertFalse(result['ok'])
        fcntl.flock(launch_lock, fcntl.LOCK_UN)
        self.assertEqual(len(mailbox.inbox(self.directory, limit=None)['messages']), 1)

        # Two listeners that waited through the same focus: the second leaves out what the first reported.
        before = datetime.now(timezone.utc) - timedelta(seconds=1)
        focus.start(self.directory)
        held()
        focus.end(self.directory)
        messages = mailbox.inbox(self.directory, limit=None, peek=True)['messages']
        with focus.locked(self.directory):
            first = listen._report(self.directory, messages, before)
            self.assertTrue(focus.claim_locked(self.directory, first[1], 'listener'))
            self.assertIsNone(listen._report(self.directory, messages, before))
            # A listen started after the focus still reports what is unread, as usual.
            self.assertEqual(listen._report(self.directory, messages, datetime.now(timezone.utc))[0]['line'],
                             'inbox message from sender (a steer/follow-up message held during focus mode)')
        mailbox.inbox(self.directory, limit=None)

        # The saved-note lookup meets a busy inbox lock: the report waits for the next poll, not for a new message.
        focus.start(self.directory)
        held()
        focus.end(self.directory)
        inbox_lock = (self.directory / '.inbox.lock').open('r+')
        self.addCleanup(inbox_lock.close)
        peek, peeks = mailbox.inbox, []
        def busy_after_the_peek(*arguments, **options):
            found = peek(*arguments, **options)
            peeks.append(found)
            if len(peeks) == 1:
                fcntl.flock(inbox_lock, fcntl.LOCK_EX)
            return found
        def free_it(delay):
            fcntl.flock(inbox_lock, fcntl.LOCK_UN)
            clock[0] += delay
        with patch.object(mailbox, 'inbox', side_effect=busy_after_the_peek), \
                patch.object(listen, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=free_it)):
            result = listen.run(self.root, timeout='1')
        self.assertEqual(result, {'ok': True, 'line': 'inbox message from sender (a steer/follow-up message held '
                                                      'during focus mode)'})
        self.assertEqual(len(peeks), 2)
        mailbox.inbox(self.directory, limit=None)

        # A quiet listener still checks, on every poll, that its conversation is the agent's.
        spec = AgentIdentitySpec('fixture-v1', 'FIXTURE_THREAD', ('FIXTURE_HOME',))
        service = NativeServiceHandle(ServiceIdentity('fixture', {'FIXTURE_HOME': str(self.work)}),
                                      NativeEndpoint('unix-websocket', str(self.work / 'service.sock')))
        properties = {**self.properties, 'native_service_identity': asdict(service.identity)}
        properties['agent_identity'] = agent_identity.record(spec, properties, service)
        store.write(self.directory / 'properties.json', properties)
        env = {**os.environ, 'MV2_IDENTITY_MODE': spec.mode, 'FIXTURE_THREAD': self.native, 'FIXTURE_HOME': str(self.work)}
        env.pop('MV2_LAUNCH_ID', None)
        def switch_conversation(directory):
            moved = store.uid()
            store.write(directory / 'properties.json', {**properties, 'native_session_id': moved,
                        'agent_identity': {**properties['agent_identity'], 'native_id': moved}})
        with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(ValueError, 'conversation does not match'):
            run([switch_conversation], timeout='0.5')
