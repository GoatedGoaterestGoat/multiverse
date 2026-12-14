"""Custom recipes receive this resume's prompt, never the saved original task."""
import os
from pathlib import Path
import signal
import subprocess
import sys
from contextlib import nullcontext
from unittest.mock import patch
from multiverse import display, harnesses
from multiverse.harnesses.types import Capability, NativeResult
from multiverse.runtime import attachments, lifecycle
from multiverse.terminal import recovery
from multiverse.store import lock, read, uid, write
from multiverse.tools import deliver, send
from multiverse.universe import mailbox
from test_multiverse import TerminalBase, until, until_runner_exits


def placement_environment():
    """Keep the test timings while clearing the caller's mv2 identity and placement."""
    return {key: value for key, value in os.environ.items()
            if key == 'MV2_TEST_TIMINGS' or not key.startswith('MV2_')}


class ResumePlaceholderTest(TerminalBase):
    def recorder(self):
        """A declared harness that writes the {task} and {task_file} it was launched with, and launched(), which
        starts it with wait=True and returns (result, task, task file)."""
        folder = self.root / 'harnesses' / 'recorder'
        folder.mkdir()
        output = self.work / 'seen-task'
        file_output = self.work / 'seen-file'
        # Each launch writes both values whole, then renames them into place, so a file that exists is complete.
        command = ['/bin/sh', '-c', 'printf "%s" "$1" > "$3.new"; cat "$2" > "$4.new"; mv "$3.new" "$3"; '
                   'mv "$4.new" "$4"; exec sleep 600', 'sh', '{task}', '{task_file}', str(output), str(file_output)]
        write(folder / 'harness.json', {'schema': 1, 'session': 'assigned', 'spawn': command, 'resume': command})
        adapter = harnesses.load(self.root, 'recorder')
        # This declared adapter consumes its verified interactive prompt through
        # its recipe; unlike a built-in it needs no additional positional args.
        adapter.resume_prompt_args = ()

        def launched(**options):
            for path in (output, file_output):
                path.unlink(missing_ok=True)
            with patch.object(harnesses, 'load', return_value=adapter):
                result = lifecycle.start(self.root, socket_path=self.socket, wait=True, **options)
            self.assertTrue(result['ready'], result)
            until(lambda: output.exists() and file_output.exists())
            return result, output.read_text(), file_output.read_text()
        return adapter, launched

    def test_wake_values_and_task_file_both_contain_only_wake_prompt(self):
        """On resume a custom recipe's {task} and {task_file} carry only the wake prompt, or nothing without one, while
        properties keep the original task; a break goes unnoticed because a resumed agent redoes its whole task, which
        looks like work (797bfec, qa Q3)."""
        adapter, launched = self.recorder()
        first, task, task_file = launched(name='recorded', task='ORIGINAL', harness='recorder')
        self.assertEqual((task, task_file), ('ORIGINAL', 'ORIGINAL'))
        for prompt, expected in ((None, ''), ('ONLY-WAKE', 'ONLY-WAKE')):
            with self.subTest(resume_prompt=prompt):
                lifecycle.kill(self.root, first['id'])
                resumed, task, task_file = launched(resume=first['id'], resume_prompt=prompt)
                self.assertEqual((task, task_file), (expected, expected))
                self.assertEqual(resumed['task'], 'ORIGINAL')
                self.assertEqual(read(self.root / 'state' / 'agents' / first['id'] / 'properties.json')['task'],
                                 'ORIGINAL')

    def test_explicit_resume_settles_only_unsubmitted_input_for_the_ended_launch(self):
        """A dead runner can leave startup messages waiting forever, including across an upgrade."""
        _, launched = self.recorder()
        for writer in ('current', 'main'):
            with self.subTest(writer=writer):
                first, _, _ = launched(name='retired-' + writer, harness='recorder')
                directory = self.root / 'state' / 'agents' / first['id']
                old = first['runtime']['launch_id']
                target = first['native_session_id']
                upgrade = mailbox.append_message(directory, 'framed text', {}, delivery='follow-up',
                                                 target_session=target, inbox_only_text='original text')
                pending = [upgrade]
                ordinary = None
                if writer == 'current':
                    ordinary = mailbox.append_message(directory, 'unsent', {}, delivery='steer', target_session=target)
                    pending.append(ordinary)
                for msg in pending:
                    # The deferral fields are the same as main's native delivery writer.
                    mailbox.update_message(directory, msg['id'], submission_state='pending', deferred_launch_id=old,
                                           delivery_method='native', target_session=target, restart_on_delivery=True)
                untouched = {}
                for state, launch in (('accepted', old), ('submitting', old), ('unknown', old), ('pending', uid())):
                    msg = mailbox.append_message(directory, state, {}, delivery='steer', target_session=target)
                    mailbox.update_message(directory, msg['id'], submission_state=state, deferred_launch_id=launch,
                                           attempts=[{'state': state, 'launch_id': launch}])
                    untouched[msg['id']] = mailbox.message_record(directory, msg['id'])
                ledger = directory / 'inbox-state.json'
                before = ledger.read_bytes()
                with self.assertRaisesRegex(ValueError, 'liveness is unknown'):
                    launched(resume=first['id'])
                self.assertEqual(ledger.read_bytes(), before)
                # An outside close of the pane does not go through mv2 stop.
                self.backend.run('kill-pane', '-t', first['runtime']['tmux']['pane'])
                attachments.wait(directory, old, lifecycle.TEARDOWN_TIMEOUT)
                if writer == 'main':
                    facts = read(directory / 'runtime.json')
                    facts.pop('child_start_claimed', None)
                    write(directory / 'runtime.json', facts)

                def publish(path, value):
                    if path == directory / 'runtime.json':
                        self.assertEqual(mailbox.message_record(directory, upgrade['id'])[1]['submission_state'], 'failed')
                        with self.assertRaises(BlockingIOError), lock(directory / '.launch.lock', blocking=False):
                            pass
                    write(path, value)

                with patch.object(lifecycle, 'write', side_effect=publish):
                    resumed, _, _ = launched(resume=first['id'])
                self.assertNotEqual(resumed['runtime']['launch_id'], old)
                self.assertEqual({msg: mailbox.message_record(directory, msg) for msg in untouched}, untouched)
                _, fallback = mailbox.message_record(directory, upgrade['id'])
                self.assertEqual(fallback['submission_state'], 'failed')
                self.assertTrue(fallback.get('inbox_fallback_at'))
                self.assertIn('Previous launch ended', fallback['last_receipt']['reason'])
                notices = '\n'.join(resumed['notices'])
                self.assertIn(notices, display.outcome(resumed, 'Resumed', 'did not resume'))
                expected = {upgrade['id']: 'original text'}
                if ordinary:
                    _, failed = mailbox.message_record(directory, ordinary['id'])
                    self.assertEqual(failed['submission_state'], 'failed')
                    self.assertNotIn('dismissed_at', failed)
                    self.assertIn('2 saved messages were not submitted', notices)
                    self.assertIn("2 were left unread in retired-current's inbox", notices)
                    self.assertIn('1 is eligible for retry', notices)
                    self.assertIn('mv2 deliver retired-current --retry', notices)
                    expected[ordinary['id']] = 'unsent'
                else:
                    self.assertIn('1 saved message was not submitted', notices)
                    self.assertIn("1 was left unread in retired-main's inbox", notices)
                    self.assertNotIn('--retry', notices)
                unread = {message['id']: message['text'] for message in mailbox.inbox(directory, peek=True)['messages']}
                self.assertEqual(unread, expected)

    def test_resume_keeps_an_unstarted_wake_when_its_terminal_closes_outside_mv2(self):
        """Only the exact pre-child launch proves that a submitting wake was never submitted."""
        adapter, launched = self.recorder()
        create = lifecycle.Tmux.create

        def before_registration(backend, name, workdir, argv):
            return create(backend, name, workdir, ['/bin/sleep', '60'])

        # One agent for every proof: each stops it, saves a wake of its own and closes that wake's pre-child pane.
        # The proof that returns its wake to the inbox comes last, as it delivers that wake afterwards.
        first, _, _ = launched(name='wake', harness='recorder')
        directory = self.root / 'state' / 'agents' / first['id']
        for proof in ('claimed', 'legacy', 'another request', 'native delivery', 'unclaimed'):
            with self.subTest(proof=proof):
                lifecycle.kill(self.root, first['id'])
                mailbox.inbox(directory, limit=None)  # read what a broken earlier proof left: it fails only its own row
                wake = mailbox.append_message(directory, 'saved wake', {'name': 'user'}, delivery='steer')
                with patch.object(harnesses, 'load', return_value=adapter), \
                        patch.object(lifecycle.Tmux, 'create', before_registration):
                    waiting = lifecycle.start(self.root, resume=first['id'], resume_message_id=wake['id'],
                                              socket_path=self.socket)
                facts = waiting['runtime']
                old = facts['launch_id']
                self.assertIs(facts['child_start_claimed'], False)
                self.assertEqual(mailbox.message_record(directory, wake['id'])[1]['submission_state'], 'submitting')
                self.backend.run('kill-pane', '-t', facts['tmux']['pane'])
                if proof == 'claimed':
                    write(directory / 'runtime.json', {**facts, 'child_start_claimed': True})
                elif proof == 'legacy':
                    write(directory / 'runtime.json', {key: value for key, value in facts.items()
                                                       if key != 'child_start_claimed'})
                elif proof == 'another request':
                    path = directory / 'launches' / old / 'request.json'
                    request = read(path)
                    request['env']['MV2_LAUNCH_ID'] = uid()
                    write(path, request)
                elif proof == 'native delivery':
                    mailbox.update_message(directory, wake['id'], delivery_method='native')
                resumed, task, _ = launched(resume=first['id'])
                self.assertNotEqual(resumed['runtime']['launch_id'], old)
                self.assertEqual(task, '')
                _, tracking = mailbox.message_record(directory, wake['id'])
                unread = mailbox.inbox(directory, peek=True)['messages']
                notice = f"The previous wake message was left unread in {first['name']}'s inbox."
                self.assertEqual(notice in resumed.get('notices', ()), proof == 'unclaimed')
                if proof == 'unclaimed':
                    self.assertEqual(tracking['submission_state'], 'failed')
                    self.assertEqual([(row['id'], row['text']) for row in unread], [(wake['id'], 'saved wake')])
                    lifecycle.kill(self.root, first['id'])
                    _, received, _ = launched(resume=first['id'], resume_message_id=wake['id'])
                    self.assertIn('saved wake', received)
                    self.assertEqual(mailbox.message_record(directory, wake['id'])[1]['submission_state'], 'accepted')
                else:
                    self.assertEqual(tracking['submission_state'], 'submitting')
                    self.assertEqual(unread, [])

    def test_resume_explains_when_a_failed_launch_is_still_finishing(self):
        """A failed runner can own its live pane briefly after a wait returns the failure."""
        adapter, launched = self.recorder()
        first, _, _ = launched(name='finishing', harness='recorder')
        directory = self.root / 'state' / 'agents' / first['id']
        facts = first['runtime']
        for state, expected in (('running', 'refusing a duplicate launch'),
                                ('failed', 'previous launch failed and is still finishing. Retry shortly. '
                                 'If it does not finish, run mv2 kill finishing.')):
            with self.subTest(state=state), patch.object(harnesses, 'load', return_value=adapter):
                write(directory / 'runtime.json', {**facts, 'state': state})
                with self.assertRaisesRegex(ValueError, expected):
                    lifecycle.start(self.root, resume=first['id'], socket_path=self.socket)
                receipt = {'state': 'unavailable', 'ok': False, 'reason': "This agent isn't running: resume it first"}
                lines = []
                with patch('multiverse.runtime.native.send_or_wake', return_value=receipt):
                    result = send.run(self.root, agent='finishing', text='saved', _present=lines.append)
                self.assertTrue(result['saved'])
                if state == 'failed':
                    self.assertIn('failed and is still finishing. Saved. Retry shortly', lines[-1])
                    self.assertNotIn('mv2 resume finishing', lines[-1])
                else:
                    self.assertIn('restart it with mv2 kill finishing, then mv2 resume finishing', lines[-1])
        self.backend.run('kill-pane', '-t', facts['tmux']['pane'])
        resumed, _, _ = launched(resume=first['id'])
        self.assertNotEqual(resumed['runtime']['launch_id'], facts['launch_id'])

    def test_start_fresh_does_not_suggest_retrying_input_for_the_retired_conversation(self):
        """Input stranded by an outside pane kill must never be suggested for retry into a fresh conversation."""
        adapter, launched = self.recorder()
        first, _, _ = launched(name='fresh', harness='recorder')
        directory = self.root / 'state' / 'agents' / first['id']
        old = first['runtime']['launch_id']
        target = first['native_session_id']
        message = mailbox.append_message(directory, 'waiting on startup', {}, delivery='steer', target_session=target)
        mailbox.update_message(directory, message['id'], submission_state='pending', deferred_launch_id=old)
        self.backend.run('kill-pane', '-t', first['runtime']['tmux']['pane'])
        attachments.wait(directory, old, lifecycle.TEARDOWN_TIMEOUT)

        absent = NativeResult('ok', value={'present': False, 'store_read': True})
        with patch.object(adapter, 'session_home', side_effect=lambda env: env.get('HOME')), \
                patch.object(adapter, 'session_storage_evidence', return_value=absent):
            resumed, _, _ = launched(resume=first['id'], start_fresh=True)
        self.assertNotEqual(resumed['native_session_id'], target)
        self.assertEqual(mailbox.message_record(directory, message['id'])[1]['submission_state'], 'failed')
        outcome = display.outcome(resumed, 'Resumed', 'did not resume')
        self.assertIn('1 saved message was not submitted', outcome)
        self.assertNotIn('--retry', outcome)

    def wake_socket_case(self, case):
        """One case of SOCKET_CASES: a wake must survive a swept legacy default without silently moving a
        custom, isolated server onto the operator's default server."""
        adapter, launched = self.recorder()
        output, file_output = self.work / 'seen-task', self.work / 'seen-file'
        self.kill_server()
        with self.subTest(socket_selection=case):
            run_root = self.work / 'run'
            legacy_root = self.work / 'old-tmp'
            old = (legacy_root / f'tmux-{os.getuid()}' / 'multiverse-v2' if case.startswith('legacy')
                   else run_root / 'tmux.sock' if case == 'default operator' else self.work / 'custom' / 'tmux.sock')
            old.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.socket, self.backend = str(old), type(self.backend)(str(old))
            environment = placement_environment()
            environment.update(MV2_RUN_DIR=str(run_root), TMUX_TMPDIR=str(legacy_root), MV2_TMUX_SOCKET=str(old))
            with patch.dict(os.environ, environment, clear=True), patch.object(harnesses, 'load', return_value=adapter):
                first, _, _ = launched(name='socket-' + case.replace(' ', '-'), task='ORIGINAL', harness='recorder')
                directory = self.root / 'state/agents' / first['id']
                pid = self.backend.run('display-message', '-p', '#{pid}')
                live = case in ('legacy live', 'legacy recover', 'legacy peer recover', 'legacy peer unknown', 'custom live')
                peer_facts = None
                if live:
                    if case.startswith('legacy peer'):
                        peer, _, _ = launched(name=case.replace(' ', '-'), task='KEEPER', harness='recorder')
                        peer_dir = self.root / 'state/agents' / peer['id']
                        peer_facts = read(peer_dir / 'runtime.json')
                        peer_facts.pop('run_directory', None)
                        peer_facts['tmux'].pop('server', None)
                        peer_facts['tmux'].pop('server_identity', None)
                        write(peer_dir / 'runtime.json', peer_facts)
                    else:
                        self.backend.create('keeper', self.work, [sys.executable, '-c', 'import time; time.sleep(60)'])
                    lifecycle.kill(self.root, first['id'])
                else:
                    self.kill_server()
                if case not in ('legacy live', 'custom live', 'custom present', 'operator custom'):
                    old.unlink(missing_ok=True)
                    old.parent.rmdir()
                # A main-era launch has no saved run_directory, but its
                # request still exported the old server socket.
                if case.startswith('legacy'):
                    facts = read(directory / 'runtime.json')
                    facts.pop('run_directory', None)
                    if peer_facts is not None:
                        facts['tmux'].pop('server', None)
                        facts['tmux'].pop('server_identity', None)
                        request_path = directory / 'launches' / facts['launch_id'] / 'request.json'
                        request = read(request_path)
                        request['env'].pop('MV2_RUN_DIR', None)
                        write(request_path, request)
                        recovery.registry(old.resolve()).unlink(missing_ok=True)
                        self.assertEqual(recovery.runner_server(peer_facts)['pid'], int(pid))
                    write(directory / 'runtime.json', facts)
                for path in (output, file_output):
                    path.unlink(missing_ok=True)
                os.environ.pop('MV2_TMUX_SOCKET')
                if case == 'legacy changed tmp':
                    os.environ['TMUX_TMPDIR'] = str(self.work / 'new-tmp')
                expected = str(old) if live or case in ('custom present', 'operator custom') else str(run_root / 'tmux.sock')
                expected_run = run_root
                if case == 'operator custom':
                    os.environ['MV2_TMUX_SOCKET'] = str(old)
                elif case in ('legacy operator', 'default operator'):
                    expected = str(self.work / 'chosen.sock')
                    expected_run = self.work / 'next'
                    os.environ.update(MV2_TMUX_SOCKET=expected, MV2_RUN_DIR=str(expected_run))
                elif live:
                    # A live/recoverable recorded server wins over the
                    # operator's different current placement.
                    os.environ.update(MV2_TMUX_SOCKET=str(self.work / 'other.sock'), MV2_RUN_DIR=str(self.work / 'next'))
                advice = []
                try:
                    if case in ('explicit resume', 'operator custom'):
                        result = lifecycle.start(self.root, resume=first['id'], wait=True)
                    elif case == 'legacy retry':
                        with patch.object(lifecycle, 'start', side_effect=ValueError('retry fixture')):
                            failed = send.run(self.root, agent=first['id'], text='WAKE:' + case)
                        self.assertFalse(failed['ok'])
                        result = deliver.run(self.root, agent=first['id'], retry=True)
                    elif case == 'legacy peer unknown':
                        # Earlier rows can leave a socket inode after their
                        # server exits. Start this refusal check with absent
                        # candidates, after independently proving each gone.
                        for candidate in (run_root / 'tmux.sock', Path(os.environ['MV2_TMUX_SOCKET'])):
                            self.assertEqual(type(self.backend)(str(candidate)).snapshot(), ({}, None))
                            candidate.unlink(missing_ok=True)
                        observed = recovery.process_snapshot
                        def unreadable(peer_pid):
                            return None if peer_pid == peer_facts['runner_pid'] else observed(peer_pid)
                        with patch.object(recovery, 'process_snapshot', side_effect=unreadable), \
                                patch.object(recovery.os, 'kill', wraps=os.kill) as signals, \
                                patch.object(lifecycle.Tmux, 'create', side_effect=AssertionError('Unknown peer permitted creation')) as create:
                            result = send.run(self.root, agent=first['id'], text='WAKE:' + case)
                        self.assertFalse(result['ok'], result)
                        self.assertIn(str(peer_facts['runner_pid']), result['native_delivery']['reason'])
                        create.assert_not_called()
                        self.assertFalse(any(call.args[1] == signal.SIGUSR1 for call in signals.call_args_list))
                        self.assertFalse(old.exists())
                        self.assertFalse((run_root / 'tmux.sock').exists())
                        self.assertFalse(Path(os.environ['MV2_TMUX_SOCKET']).exists())
                        return
                    else:
                        guard = (patch.object(lifecycle.Tmux, 'create', side_effect=AssertionError('A refused wake created a server'))
                                 if case == 'custom swept' else nullcontext())
                        with guard:
                            result = send.run(self.root, agent=first['id'], text='WAKE:' + case, _present=advice.append)
                    if case == 'custom swept':
                        self.assertFalse(result['ok'], result)
                        self.assertIn('recorded tmux socket folder', result['native_delivery']['reason'])
                        self.assertIn('MV2_TMUX_SOCKET', result['native_delivery']['reason'])
                        self.assertFalse(old.parent.exists())
                        self.assertEqual(type(self.backend)(str(run_root / 'tmux.sock')).snapshot(), ({}, None))
                        # Following the resume advice does not deliver the
                        # saved prompt: retry needs a bridge, while a plain
                        # agent can only receive manual inbox delivery.
                        os.environ['MV2_TMUX_SOCKET'] = expected
                        resumed = lifecycle.start(self.root, resume=first['id'], wait=True)
                        self.assertTrue(resumed['ready'], resumed)
                        plain = deliver.run(self.root, agent=first['id'], retry=True)
                        self.assertFalse(plain['ok'], plain)
                        self.assertIn('launch-only', plain['messages'][0]['reason'])
                        manual = send.run(self.root, agent=first['id'], text='MANUAL', delivery='inbox-only')
                        self.assertTrue(manual['saved'])
                        self.assertEqual(manual['state'], 'queued')
                        capabilities = {**adapter.capabilities(None), 'send_steer': Capability('supported')}
                        with patch.object(adapter, 'capabilities', return_value=capabilities), \
                                patch.object(adapter, 'send', return_value=NativeResult('native_queued')) as submit:
                            bridged = deliver.run(self.root, agent=first['id'], retry=True)
                            self.assertTrue(bridged['ok'], bridged)
                            submit.assert_called_once()
                            self.assertIn('WAKE:' + case, submit.call_args.args[1].text)
                        self.assertIn('With a working bridge', advice[0])
                        self.assertIn("It is waiting in socket-custom-swept's inbox.", advice[0])
                        self.assertNotIn('--delivery inbox-only', advice[0])
                    else:
                        self.assertTrue(result['ok'] if 'ok' in result else result['ready'], result)
                        until(lambda: output.exists() and file_output.exists())
                        facts = read(directory / 'runtime.json')
                        self.assertEqual(facts['tmux']['socket'], expected)
                        self.assertEqual(read(directory / 'launches' / facts['launch_id'] / 'request.json')['env']['MV2_TMUX_SOCKET'], expected)
                        # Main-era records have no run root to retain.
                        self.assertEqual(facts['run_directory'], str(self.work / 'next' if live and case.startswith('legacy') else expected_run))
                        if live:
                            self.assertEqual(self.backend.run('display-message', '-p', '#{pid}'), pid)
                        if case not in ('explicit resume', 'operator custom'):
                            self.assertIn('WAKE:' + case, output.read_text())
                            self.assertEqual(output.read_text(), file_output.read_text())
                finally:
                    if peer_facts is not None:
                        # A mutation may skip the peer proof and leave the
                        # old server hidden. Recover through that same proof
                        # before cleanup, never through an unchecked PID.
                        recovery.observe(self.backend, facts=peer_facts)
                    # End both private candidates before the fixture waits
                    # for runners, even when a mutation chose the wrong one.
                    for candidate in {expected, str(old), str(run_root / 'tmux.sock'),
                                      str(lifecycle.paths.run_directory() / 'tmux.sock'),
                                      os.environ.get('MV2_TMUX_SOCKET')} - {None}:
                        try:
                            type(self.backend)(candidate).run('kill-server')
                        except (OSError, RuntimeError):
                            pass
                    self.backend = type(self.backend)(str(old))
                    self.kill_server()


    def test_an_unknown_recorded_server_cannot_select_another_socket(self):
        """An unknown recorded tmux server stops a wake instead of selecting another socket; a break goes unnoticed
        because the agent wakes on a second server beside its own (5d0a2851)."""
        self.socket = str(self.work / 'custom' / 'tmux.sock')  # as the socket table left it
        Path(self.socket).parent.mkdir(mode=0o700)
        with self.subTest('an unknown recorded server cannot select another socket'), \
                patch.object(recovery, 'observe', side_effect=recovery.Unreachable('Recorded server is unknown')), \
                patch.object(lifecycle.Tmux, 'create', side_effect=AssertionError('Created an unverified replacement')):
            with self.assertRaisesRegex(recovery.Unreachable, 'Recorded server is unknown'):
                lifecycle._wake_socket(self.root, {}, self.work / 'run', self.socket)

    def test_a_recordless_wake_uses_only_the_operators_or_a_verified_senders_placement(self):
        """A wake with no runtime record uses the operator's current choice or a verified same-tree sender's
        placement, and refuses cross-tree and unprovable callers; a break goes unnoticed because the agent wakes on
        another universe's or the operator's default server (6216d52d)."""
        adapter, launched = self.recorder()
        first, _, _ = launched(name='recordless', task='ORIGINAL', harness='recorder')
        directory = self.root / 'state/agents' / first['id']
        self.kill_server()
        # Recordless wakes use an operator's current choice or a verified
        # same-tree sender's placement. No cross-tree or unprovable fallback.
        for caller in ('operator default', 'operator custom', 'operator legacy', 'same tree', 'cross tree', 'unprovable',
                       'legacy sender HOME', 'legacy sender override'):
            with self.subTest(recordless_wake=caller):
                environment = placement_environment()
                environment['MV2_RUN_DIR'] = str(self.work / 'recordless-run')
                environment['TMUX_TMPDIR'] = str(self.work / 'recordless-tmp')
                default = str(Path(environment['MV2_RUN_DIR']) / 'tmux.sock')
                selected = (str(Path(environment['TMUX_TMPDIR']) / f'tmux-{os.getuid()}' / 'multiverse-v2')
                            if caller == 'operator legacy' else str(self.work / 'operator' / 'tmux.sock'))
                Path(selected).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if caller != 'operator default':
                    environment['MV2_TMUX_SOCKET'] = selected
                expected = selected if caller in ('operator custom', 'operator legacy') else default
                expected_run = Path(environment['MV2_RUN_DIR'])
                if not caller.startswith('operator'):
                    sender_root = self.work / 'foreign' if caller == 'cross tree' else self.root / 'subverses/sender'
                    sender_universe = {'schema': 1, 'id': uid(), 'workspace': str(self.work)}
                    write(sender_root / 'universe.json', sender_universe)
                    sender_id, sender_launch = uid(), uid()
                    sender_dir = sender_root / 'state/agents' / sender_id
                    write(sender_dir / 'properties.json', {'id': sender_id, 'universe_id': sender_universe['id'],
                          'name': 'sender', 'harness': 'recorder', 'workspace': str(self.work)})
                    expected_run = self.work / 'caller-run'
                    write(sender_dir / 'runtime.json', {'launch_id': sender_launch, 'state': 'stopped',
                          'run_directory': str(expected_run), 'tmux': {'socket': selected}})
                    environment.update(MV2_AGENT_ID=sender_id, MV2_AGENT_DIR=str(sender_dir), MV2_UNIVERSE=str(sender_root),
                                       MV2_LAUNCH_ID='stale' if caller == 'unprovable' else sender_launch,
                                       MV2_TMUX_SOCKET=str(self.work / 'cached.sock'))
                    if caller.startswith('legacy sender'):
                        sender_facts = read(sender_dir / 'runtime.json')
                        sender_facts.pop('run_directory')
                        write(sender_dir / 'runtime.json', sender_facts)
                        if caller.endswith('HOME'):
                            environment.pop('MV2_RUN_DIR')
                    expected = selected
                write(directory / 'runtime.json', {})
                message = mailbox.append_message(directory, 'NO-PARENT', {'name': 'user'}, delivery='follow-up')
                with patch.dict(os.environ, environment, clear=True), patch.object(harnesses, 'load', return_value=adapter):
                    try:
                        if caller in ('cross tree', 'unprovable') or caller.startswith('legacy sender'):
                            with patch.object(lifecycle.Tmux, 'create', side_effect=AssertionError('Unproven wake created a server')):
                                with self.assertRaisesRegex(recovery.Unreachable, 'operator with MV2_TMUX_SOCKET'):
                                    lifecycle.start(self.root, resume=first['id'], resume_message_id=message['id'], wait=True)
                            self.assertEqual(read(directory / 'runtime.json'), {})
                            continue
                        resumed = lifecycle.start(self.root, resume=first['id'], resume_message_id=message['id'], wait=True)
                        self.assertTrue(resumed['ready'], resumed)
                        self.assertEqual(resumed['runtime']['tmux']['socket'], expected)
                        facts = resumed['runtime']
                        request = read(directory / 'launches' / facts['launch_id'] / 'request.json')
                        self.assertEqual(request['env']['MV2_TMUX_SOCKET'], expected)
                        self.assertEqual(facts['run_directory'], str(expected_run))
                        self.assertEqual(request['env']['MV2_RUN_DIR'], str(expected_run))
                        self.assertTrue(Path(request['env']['MV2_CONTROL_SOCKET']).is_relative_to(expected_run))
                    finally:
                        for candidate in {default, selected, str(expected_run / 'tmux.sock'),
                                          str(Path.home() / '.multiverse/run/tmux.sock'),
                                          environment.get('MV2_TMUX_SOCKET')} - {None}:
                            try:
                                type(self.backend)(candidate).run('kill-server')
                            except (OSError, RuntimeError):
                                pass
                        self.backend = type(self.backend)(expected)
                        self.kill_server()

    def test_a_reply_only_server_blocks_migration_until_its_exit_is_proven(self):
        """A tmux server recorded without OS signal bookkeeping still blocks migration after its socket is swept,
        until its exit is proven, while its records are active; a break goes unnoticed because a wake starts a
        second server while the first still runs (e2141919)."""
        adapter, launched = self.recorder()
        # An answering creation can legitimately lack OS signal bookkeeping.
        # Its retained native reply must still block migration after a sweep.
        old_root, next_root = self.work / 'reply-run', self.work / 'reply-next'
        self.socket, self.backend = str(old_root / 'tmux.sock'), type(self.backend)(str(old_root / 'tmux.sock'))
        environment = placement_environment()
        environment['MV2_RUN_DIR'] = str(old_root)
        cleanup_facts = None
        with patch.dict(os.environ, environment, clear=True), patch.object(harnesses, 'load', return_value=adapter):
            try:
                with patch.object(recovery, '_remember', return_value=None):
                    first, _, _ = launched(name='reply-only', task='ORIGINAL', harness='recorder')
                    directory = self.root / 'state/agents' / first['id']
                    self.backend.create('reply-keeper', self.work, [sys.executable, '-c', 'import time; time.sleep(120)'])
                    lifecycle.kill(self.root, first['id'])
                facts = read(directory / 'runtime.json')
                self.assertIsNone(facts['tmux']['server'])
                until_runner_exits(facts)  # alive, its parent would prove the server too
                identity = facts['tmux']['server_identity']
                pid = identity['pid']
                # This independent positive proof is only for fixture cleanup.
                observed = recovery.process_snapshot(pid)
                self.assertIsNotNone(observed)
                self.assertTrue(recovery._tmux(pid))
                proof = {**identity, 'started': observed[0], 'socket': self.socket}
                cleanup_facts = {**facts, 'tmux': {**facts['tmux'], 'server': proof}}
                self.assertFalse(recovery.registry(Path(self.socket).resolve()).exists())
                Path(self.socket).unlink()
                old_root.rmdir()
                os.environ['MV2_RUN_DIR'] = str(next_root)
                actual_snapshot, actual_kill = recovery.process_snapshot, os.kill
                for condition in ('live', 'unreadable', 'permission denied', 'gone'):
                    with self.subTest(reply_only_server=condition):
                        if condition == 'gone':
                            recovery.observe(self.backend, facts=cleanup_facts)
                            self.kill_server()
                            until(lambda: recovery._state(proof) == 'gone')
                            cleanup_facts = None
                            resumed = send.run(self.root, agent=first['id'], text='PROVEN-GONE', delivery='follow-up')
                            self.assertTrue(resumed['ok'], resumed)
                            until(lambda: read(directory / 'runtime.json').get('state') == 'running')
                            self.assertEqual(read(directory / 'runtime.json')['tmux']['socket'], str(next_root / 'tmux.sock'))
                            continue
                        def snapshot(candidate):
                            return None if candidate == pid and condition == 'unreadable' else actual_snapshot(candidate)
                        def signal_process(candidate, number):
                            if candidate == pid and number == 0 and condition == 'permission denied':
                                raise PermissionError('fixture access denied')
                            return actual_kill(candidate, number)
                        with patch.object(recovery, 'process_snapshot', side_effect=snapshot), \
                                patch.object(recovery.os, 'kill', side_effect=signal_process) as signals, \
                                patch.object(lifecycle.Tmux, 'create', side_effect=AssertionError('Reply-only server allowed creation')) as create:
                            # An ended record cannot block unrelated creation.
                            # Active records still protect their missing server.
                            self.backend.ensure(self.root)
                            try:
                                for state in ('starting', 'running', 'ending'):
                                    write(directory / 'runtime.json', {**facts, 'state': state})
                                    with self.assertRaisesRegex(recovery.Unreachable, 'exit is not proven'):
                                        self.backend.ensure(self.root)
                            finally:
                                write(directory / 'runtime.json', facts)
                            result = send.run(self.root, agent=first['id'], text='UNKNOWN:' + condition, delivery='follow-up')
                        self.assertFalse(result['ok'], result)
                        self.assertIn(str(pid), result['native_delivery']['reason'])
                        self.assertIn('operator with MV2_TMUX_SOCKET', result['native_delivery']['reason'])
                        create.assert_not_called()
                        self.assertFalse(any(call.args[1] == signal.SIGUSR1 for call in signals.call_args_list))
                        self.assertFalse(Path(self.socket).exists())
                        self.assertFalse((next_root / 'tmux.sock').exists())
            finally:
                if cleanup_facts is not None:
                    recovery.observe(self.backend, facts=cleanup_facts)
                for candidate in (self.socket, str(next_root / 'tmux.sock')):
                    try:
                        type(self.backend)(candidate).run('kill-server')
                    except (OSError, RuntimeError):
                        pass
                self.kill_server()

    def test_a_dormant_reply_only_pid_cannot_block_unrelated_launches(self):
        """A dormant record's reply-only PID, possibly reused after a reboot, never blocks an unrelated launch; a
        break shows only as launches refused for a server long gone (e2141919)."""
        adapter, launched = self.recorder()
        self.socket = str(self.work / 'reused-run' / 'tmux.sock')
        self.backend = type(self.backend)(self.socket)
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        try:
            # This unrelated child stands in for a PID reused after reboot.
            old = {'launch_id': uid(), 'state': 'dormant', 'run_directory': str(self.work / 'reused-run'),
                   'tmux': {'socket': self.socket, 'session': '$0', 'pane': '%0', 'server': None,
                            'server_identity': {'pid': child.pid, 'epoch': 1}}}
            write(self.root / 'state/agents' / uid() / 'runtime.json', old)
            with self.assertRaisesRegex(recovery.Unreachable, 'operator with MV2_TMUX_SOCKET'):
                lifecycle._wake_socket(self.root, old, self.work / 'reused-run', self.socket)
            Path(self.socket).parent.mkdir(mode=0o700)
            fresh, _, _ = launched(name='unrelated-after-reuse', task='FRESH', harness='recorder')
            self.assertTrue(fresh['ready'], fresh)
            self.assertIsNone(child.poll())
        finally:
            child.terminate()
            child.wait(timeout=5)
            self.kill_server()


SOCKET_CASES = ('legacy swept', 'legacy retry', 'legacy live', 'legacy recover', 'legacy peer recover',
                'legacy peer unknown', 'legacy changed tmp', 'legacy operator', 'default operator', 'custom present',
                'custom live', 'custom swept', 'explicit resume', 'operator custom')


def _socket_test(case):
    def test(self):
        self.wake_socket_case(case)
    test.__doc__ = (f"A wake picks the tmux server its record proves ({case}): it survives a swept legacy default, "
                    "never moves a custom, isolated server onto the operator's default, and refuses rather than "
                    "guess; a break goes unnoticed because the woken agent runs, on the wrong server or a second one "
                    "(5d0a2851, b34e1ce2, 6216d52d, c3510249, e2141919).")
    return test


# One test per case, so the runner spreads the table over its workers.
for _case in SOCKET_CASES:
    setattr(ResumePlaceholderTest, 'test_a_wake_picks_the_proven_server_' + _case.replace(' ', '_'),
            _socket_test(_case))
del _case
