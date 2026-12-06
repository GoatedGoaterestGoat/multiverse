"""Definite failures remain visible, launch-only refusals stay final, and neither leaks message text."""
from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch
from multiverse.runtime import attachments, lifecycle, native
from multiverse.store import now, read, uid, write
from multiverse.tools import deliver, doctor, inspect, list_agents, retire, send, unretire
from multiverse.tools._messaging import delivery_line
from multiverse.universe import mailbox, templates
from multiverse import harnesses
from multiverse.harnesses.claude import BRIDGE, CONVERSATION_MISSING, FRESH_SESSION, NEVER_USED, NOT_REGISTERED
from multiverse.harnesses.types import Capability, NativeResult, Message, NativeEndpoint, RestartRequired, SessionHandle
from multiverse.ui.inspector import agent_state
from test_multiverse import BaseTest

TOO_OLD = 'Claude Code 2.1.279 is older than 2.1.280, which the multiverse mod needs'
OLD_LEDGER = Path(__file__).parent / 'fixtures/delivery/main-52b9df4-launch-only.json'  # written by main@52b9df4
CUSTOM = {'schema': 1, 'spawn': [sys.executable, '-c', 'pass'], 'resume': [sys.executable, '-c', 'pass']}


class DeliveryProblemTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.directory = self.recipient(self.root)

    def recipient(self, root, facts=None, **properties):
        directory = root / 'state' / 'agents' / uid()
        write(directory / 'properties.json', {'id': directory.name, 'name': 'recipient',
            'harness': 'claude', 'workspace': str(self.work), 'native_session_id': uid(), **properties})
        write(directory / 'runtime.json', facts or {'launch_id': uid(), 'state': 'stopped'})
        return directory

    def universe(self, name):
        return templates.create(self.work / name, name, workdir=self.work)

    def running(self):
        return {'launch_id': uid(), 'state': 'running', 'native_mode': {'mode': 'plain', 'policy': 'plain'},
                'tmux': {'socket': str(self.work / 'absent.sock'), 'pane': '%1', 'session': '$1'}}

    def message(self, state, directory=None):
        directory = directory or self.directory
        message = mailbox.append_message(directory, 'PRIVATE BODY ' + state, {}, delivery='steer')
        mailbox.update_message(directory, message['id'], submission_state=state,
            attempts=[{'state': 'error' if state == 'failed' else state, 'ok': False,
                       'reason': 'Harness startup refused', 'value': {'wake_refused': True}}])
        return message

    def test_only_failed_messages_count_as_undelivered(self):
        """list, inspect and doctor count only failed messages as undelivered, never unknown, accepted or cancelled
        ones; a break goes unnoticed because an undelivered message gives no other signal."""
        for state in ('failed', 'failed', 'unknown', 'accepted', 'cancelled'):
            self.message(state)
        expected = '2 messages not delivered: mv2 deliver recipient --retry or --dismiss'
        self.assertIn(expected, list_agents.run(self.root, wide=True))
        self.assertIn(expected, inspect.cli_run(self.root, agent='recipient'))
        self.assertTrue(any(expected in reason for reason in doctor.run(self.root)['problems']))
        row = lifecycle.listing(self.root)[0]
        self.assertEqual(row['delivery_problem'], expected)
        self.assertNotIn('PRIVATE BODY', expected)

    def test_failed_delivery_advice_tracks_current_retirement_and_the_successor(self):
        """A saved failure remains readable without suggesting a retry retirement would refuse."""
        sender = self.recipient(self.root, name='sender')
        successor = self.recipient(self.root, name='next-agent')

        def failed(source):
            message = mailbox.append_message(self.directory, 'saved text', {
                'agent_id': source.name, 'universe': str(self.root),
            }, delivery='steer')
            mailbox.update_message(self.directory, message['id'], submission_state='failed',
                                   attempts=[{'state': 'error', 'ok': False, 'reason': 'Wake stopped',
                                              'value': {'wake_refused': True}}])
            return message['id']

        waiting = failed(sender)
        for successor_name, handoff in ((None, ''), (successor.name, 'handed over to next-agent.')):
            with self.subTest(successor=successor_name):
                retire.run(self.root, agent='recipient', successor=successor_name)
                ledger = (self.directory / 'inbox-state.json').read_bytes()
                lines = []
                report = deliver.run(self.root, agent='recipient', check=True, _present=lines.append)
                inspected = inspect.cli_run(self.root, agent='recipient', json=True)['delivery_problem']
                for text in (inspected, list_agents.run(self.root, wide=True, retired=True),
                             '\n'.join(doctor.run(self.root)['problems']), '\n'.join(lines),
                             '\n'.join(report['messages'][0].get('notices', ()))):
                    self.assertIn('recipient is retired.', text)
                    self.assertIn('mv2 unretire recipient', text)
                    self.assertNotIn('--retry', text)
                    if handoff:
                        self.assertIn(handoff, text)
                self.assertIn('Have recipient run mv2 inbox', inspected)
                self.assertEqual((self.directory / 'inbox-state.json').read_bytes(), ledger)

        refused = deliver.run(self.root, agent='recipient', retry=True)
        self.assertIn('recipient is retired.', refused['messages'][0]['reason'])
        _, tracking = mailbox.message_record(self.directory, waiting)
        attempt = tracking['attempts'][-1]
        failed(successor)
        for saved_copy in (True, False):
            with self.subTest(saved_copy=saved_copy):
                mailbox.update_message(self.directory, waiting, failed_inbox_copy=saved_copy)
                mixed = inspect.cli_run(self.root, agent='recipient', json=True)['delivery_problem']
                self.assertIn('For the other 1, run mv2 deliver recipient --retry or --dismiss.', mixed)
                self.assertEqual('Have recipient run mv2 inbox' in mixed, saved_copy)
        lines = []
        deliver.run(self.root, agent='recipient', check=True, _present=lines.append)
        self.assertEqual(sum('--retry' in line for line in lines), 1)
        unretire.run(self.root, agent='recipient')
        mailbox.update_message(self.directory, waiting, failed_inbox_copy=True)
        for old_receipt in (False, True):
            with self.subTest(old_receipt=old_receipt):
                if old_receipt:
                    older = {**attempt, 'value': {'read_inbox': True}}
                    mailbox.update_message(self.directory, waiting, attempts=[*tracking['attempts'][:-1], older])
                ledger = (self.directory / 'inbox-state.json').read_bytes()
                lines = []
                report = deliver.run(self.root, agent='recipient', check=True, _present=lines.append)
                for advice in (inspect.cli_run(self.root, agent='recipient', json=True)['delivery_problem'],
                               list_agents.run(self.root, wide=True), '\n'.join(doctor.run(self.root)['problems'])):
                    self.assertIn('2 messages not delivered: mv2 deliver recipient --retry', advice)
                self.assertIn('A previous delivery was blocked by retirement', lines[1])
                self.assertIn('Run mv2 deliver recipient --retry or --dismiss.', lines[1])
                self.assertNotIn('recipient is retired.', lines[1])
                self.assertEqual(report['messages'][0]['reason'], attempt['reason'])
                self.assertEqual((self.directory / 'inbox-state.json').read_bytes(), ledger)
                unread = mailbox.inbox(self.directory, peek=True)['messages']
                self.assertIn(waiting, {message['id'] for message in unread})
        self.assertIs(attempt['value'].get('retirement_refused'), True)

    def test_doctor_shows_a_plugin_launch_blocker_before_delivery_advice(self):
        """Retry advice can send a person back to the same failed wake before they see what blocked it."""
        self.message('failed')
        blocker = 'Plugin guard failed to load: RuntimeError: fixture plugin failed'
        advice = 'recipient: 1 message not delivered: mv2 deliver recipient --retry or --dismiss'
        with patch.object(doctor, '_plugins', return_value=[blocker]):
            problems = doctor.run(self.root)['problems']
        self.assertLess(problems.index(blocker), problems.index(advice))

    def test_a_recorded_bridge_restart_is_visible_before_sending_and_while_input_waits(self):
        """A launch-local restart diagnosis must reach every inspection surface without a native probe."""
        facts = {**self.running(), 'native_mode': {'mode': 'bridge', 'policy': 'auto'},
                 'control_endpoint': {'transport': 'unix-json', 'address': str(self.work / 'bridge.sock')}}
        properties = read(self.directory / 'properties.json')
        write(self.directory / 'properties.json', {**properties, 'restart_required': 'stale property'})
        write(self.directory / 'runtime.json', facts)
        reason = 'This bridge predates queued input delivery'
        expected = f'{reason}. Run mv2 kill recipient, then mv2 resume recipient.'
        adapter = SimpleNamespace(
            connection_problem=Mock(return_value=RestartRequired(reason)),
            capabilities=Mock(side_effect=AssertionError('inspection must not probe capabilities')),
            get_delivery=Mock(return_value=NativeResult('pending', reason, {'restart_required': True})),
            send=Mock(side_effect=AssertionError('a check must never submit')),
        )
        with patch.object(harnesses, 'load', return_value=adapter), \
                patch.object(lifecycle, 'observe', return_value={'live': 'alive'}), \
                patch.object(native, 'observe', return_value={'live': 'alive'}), \
                patch.object(native, 'usage_snapshot', return_value={}), \
                patch.object(inspect, 'run', return_value=''):
            row, = lifecycle.listing(self.root, usage=False)
            self.assertEqual(row['restart_required'], expected)
            self.assertIn(expected, list_agents.run(self.root))
            self.assertIn(expected, inspect.cli_run(self.root, agent='recipient'))
            self.assertEqual(inspect.cli_run(self.root, agent='recipient', json=True)['restart_required'], expected)
            self.assertIn(expected, agent_state(row).plain)
            diagnosis = doctor.run(self.root)
            self.assertFalse(diagnosis['ok'])
            self.assertIn(f'recipient: {expected}', diagnosis['problems'])

            lines = []
            empty = deliver.run(self.root, agent='recipient', check=True, _present=lines.append)
            self.assertEqual(empty, {'messages': [], 'ok': True, 'restart_required': expected})
            self.assertIn(f'recipient: {expected}', lines)
            adapter.get_delivery.assert_not_called()
            with patch.object(native, 'observe', return_value={'live': 'dormant'}):
                self.assertNotIn('restart_required', deliver.run(self.root, agent='recipient', check=True))
            with patch.object(lifecycle, 'observe', return_value={'live': 'dormant'}):
                self.assertIsNone(lifecycle.listing(self.root, usage=False)[0]['restart_required'])
                self.assertNotIn(f'recipient: {expected}', doctor.run(self.root)['problems'])

            message = mailbox.append_message(self.directory, 'already queued', {}, delivery='follow-up',
                                             target_session=properties['native_session_id'])
            mailbox.update_message(self.directory, message['id'], submission_state='accepted', attempts=[{
                'state': 'native_queued', 'launch_id': facts['launch_id'], 'native_session_id': properties['native_session_id'],
            }])
            _, before = mailbox.message_record(self.directory, message['id'])
            lines.clear()
            result = deliver.run(self.root, agent='recipient', check=True, _present=lines.append)
            self.assertTrue(result['ok'])
            self.assertEqual(result['restart_required'], expected)
            self.assertTrue(result['messages'][0]['restart_required'])
            self.assertIn('recipient: 1 waiting for restart.', lines)
            self.assertIn('recipient: message waiting for restart.', lines)
            self.assertEqual(mailbox.message_record(self.directory, message['id'])[1], before)

            refused = mailbox.append_message(self.directory, 'refused input', {}, delivery='steer',
                                             target_session=properties['native_session_id'])
            mailbox.update_message(self.directory, refused['id'], submission_state='failed', attempts=[{
                'state': 'unavailable', 'ok': False, 'reason': reason,
            }])
            lines.clear()
            errors = []
            result = deliver.run(self.root, agent='recipient', check=True, _present=lines.append,
                                 _present_error=errors.append)
            self.assertFalse(result['ok'])
            self.assertEqual(lines, [f'recipient: {expected}',
                                     'recipient: 1 waiting for restart, 1 not delivered.',
                                     'recipient: message waiting for restart.'])
            self.assertEqual(errors, [f'recipient: message not delivered: {reason}. '
                                      'After the restart, run mv2 deliver recipient --retry. '
                                      "It is waiting in recipient's inbox. A retry submits it as a prompt if it is still unread."])
        self.assertEqual(adapter.get_delivery.call_count, 2)  # Only the queued message was checked.
        adapter.capabilities.assert_not_called()
        adapter.send.assert_not_called()

    def test_delivery_failure_advice_distinguishes_running_and_stopped_agents(self):
        """Resume alone cannot restore a running agent's connection after a check or retry fails."""
        write(self.directory / 'runtime.json', self.running())
        message = self.message('pending')
        self.message('pending')  # A check shares one live observation across its failure lines.
        failure = {'state': 'unavailable', 'reason': 'Bridge refused connection', 'ok': False}
        name = 'recipient'
        with patch.object(native, 'deliver', return_value=failure), \
                patch.object(native, 'send_or_wake', return_value=failure), \
                patch.object(native, 'finalize_launch_only', return_value=None), \
                patch.object(native, 'connection_problem', return_value=None):
            for check in (True, False):
                if not check:
                    mailbox.update_message(self.directory, message['id'], submission_state='failed')
                for live in ('alive', 'stopped'):
                    with self.subTest(check=check, live=live), \
                            patch.object(native, 'observe', return_value={'live': live}) as observed:
                        lines = []
                        deliver.run(self.root, agent=name, check=check, retry=not check, _present=lines.append)
                        observed.assert_called_once()
                        if check and live == 'alive':
                            self.assertEqual(lines[-1], 'recipient: could not check delivery: Bridge refused connection. '
                                             'Saved. Restart it with mv2 kill recipient, then mv2 resume recipient. '
                                             'Then run mv2 deliver recipient --check.')
                        elif not check and live == 'alive':
                            self.assertEqual(lines[-1], 'Not delivered to recipient: Bridge refused connection. Saved; '
                                             'restart it with mv2 kill recipient, then mv2 resume recipient, '
                                             'then mv2 deliver recipient --retry or --dismiss. '
                                             "It is waiting in recipient's inbox. A retry submits it as a prompt if it is still unread.")
                        else:
                            self.assertIn('Saved; resume it', lines[-1])
                with patch.object(deliver, 'delivery_advice_state') as observed:
                    deliver.run(self.root, agent=name, check=check, retry=not check, json=True)
                    observed.assert_not_called()

    def test_dismissed_messages_stay_in_history_and_can_never_be_resent(self):
        """Dismissal must close uncertainty without replaying it, hiding confirmation, or cancelling pending startup input."""
        selected = [self.message(state) for state in ('failed', 'launch-only', 'accepted', 'unknown', 'submitting')]
        untouched = [self.message(state) for state in ('pending', 'cancelled')]
        mailbox.update_message(self.directory, untouched[0]['id'], deferred_launch_id='startup')
        for evidence in ({'native_receipt': {'transcript_confirmed': True}},
                         {'transcript_confirmed_at': '2026-10-28T12:00:00+00:00'}):
            confirmed = self.message('accepted')
            mailbox.update_message(self.directory, confirmed['id'], **evidence)
            untouched.append(confirmed)
        # Dismissing a queued native acceptance does not cancel the native queue or erase its receipt.
        mailbox.update_message(self.directory, selected[2]['id'],
                               native_receipt={'queued_submission_id': 'held-by-native', 'paused': True})
        before = {item['id']: mailbox.message_record(self.directory, item['id'])[1]
                  for item in selected + untouched}
        with patch.object(native, 'send_or_wake', side_effect=AssertionError('dismiss must not submit')), \
                patch.object(lifecycle, 'start', side_effect=AssertionError('dismiss must not wake')):
            lines = []
            result = deliver.run(self.root, agent='recipient', dismiss=True, _present=lines.append)
            self.assertTrue(result['ok'])
            self.assertEqual(result['dismissed'], 5)
            self.assertEqual((result['dismissed_failures'], result['dismissed_unconfirmed']), (2, 3))
            self.assertEqual(lines, ['recipient: 2 delivery failures dismissed; kept in history. Nothing resent. '
                                    "1 of the messages just dismissed is still waiting in recipient's inbox.",
                                    'recipient: 3 unconfirmed messages dismissed; they may still have arrived. Kept in history. Nothing resent.'])
            self.assertEqual(deliver.run(self.root, agent='recipient', dismiss=True)['dismissed'], 0)
        self.assertIsNone(mailbox.delivery_problem(self.directory, 'recipient'))
        history = mailbox.inbox(self.directory, all_messages=True)['messages']
        self.assertEqual(len(history), len(selected) + len(untouched))
        for message in history:
            state = dict(message['tracking'])
            if message['id'] in {item['id'] for item in selected}:
                self.assertTrue(state.pop('dismissed_at'))
            self.assertEqual(state, before[message['id']])
        with patch.object(native, 'context', side_effect=AssertionError('dismissed input needs no native connection')):
            for message in selected:
                self.assertTrue(native.deliver(self.root, self.directory.name, message['id'], retry=True)['value']['dismissed'])
                self.assertTrue(native.send_or_wake(self.root, self.directory.name, message['id'], retry=True)['value']['dismissed'])
        # A late receipt is evidence in history, never a reason to list or replay a dismissed message.
        for message in selected:
            write(self.directory / 'claude-receipts' / (message['id'] + '.json'),
                  {'id': message['id'], 'route': 'prompt', 'at': 123})
            with patch.object(native, 'context', side_effect=AssertionError('dismissed input needs no receipt read')):
                self.assertTrue(native.deliver(self.root, self.directory.name, message['id'], check=True)['value']['dismissed'])
        dismissed_history = [message for message in history if message['id'] in {item['id'] for item in selected}]
        with patch.object(mailbox, 'inbox', return_value={'messages': dismissed_history}), \
                patch.object(native, 'deliver', side_effect=AssertionError('dismissed messages must stay out of checks')):
            self.assertEqual(deliver.run(self.root, agent='recipient', check=True)['messages'], [])
        # A retry snapshot taken before dismissal must re-read the final marker under the delivery locks.
        stale = [{**item, 'tracking': before[item['id']]} for item in selected]
        with patch.object(mailbox, 'inbox', return_value={'messages': stale}), \
                patch.object(harnesses, 'load', side_effect=AssertionError('stale retry must not load an adapter')):
            self.assertTrue(deliver.run(self.root, agent='recipient', retry=True)['ok'])
        for message in untouched:
            self.assertEqual(mailbox.message_record(self.directory, message['id'])[1], before[message['id']])
        self.message('failed')
        lines = []
        self.assertEqual(deliver.run(self.root, agent='recipient', dismiss=True, _present=lines.append)['dismissed'], 1)
        self.assertEqual(lines, ['recipient: 1 delivery failure dismissed; kept in history. Nothing resent. '
                                 "1 of the messages just dismissed is still waiting in recipient's inbox."])
        self.message('unknown')
        lines = []
        result = deliver.run(self.root, agent='recipient', dismiss=True, _present=lines.append)
        self.assertEqual((result['dismissed_failures'], result['dismissed_unconfirmed']), (0, 1))
        self.assertEqual(lines, ['recipient: 1 unconfirmed message dismissed; it may still have arrived. Kept in history. Nothing resent.'])

        # Existing native evidence must settle an attempt before dismissal, without a prior --check.
        for case, state in (('receipt', 'accepted'), ('receipt', 'unknown'), ('receipt', 'submitting'),
                            ('receipt', 'failed'), ('transcript', 'accepted'), ('outside-lineage', 'accepted'),
                            ('lost', 'accepted'), ('damaged-receipt', 'accepted'), ('startup-finishes', 'accepted')):
            with self.subTest(evidence=case, state=state):
                home = self.work / uid()
                current, old, identifier = uid(), uid(), uid()
                directory = self.recipient(self.root, {'launch_id': current, 'state': 'running', 'status': 'idle'},
                                           native_session_home=str(home), native_session_provider='claude')
                session_id = read(directory / 'properties.json')['native_session_id']
                target = uid() if case == 'outside-lineage' else session_id
                message = self.message(state, directory)
                refusal = {'state': 'error', 'value': {'definite_failure': True, 'delivery_rejected': True}}
                attempt = {'launch_id': old if case in ('transcript', 'lost') else current, 'native_session_id': target,
                           'native_message_id': identifier, 'at': now(),
                           **({'delivery_receipt': refusal} if state == 'failed' else {})}
                mailbox.update_message(directory, message['id'], attempts=[attempt], target_session=target,
                                       **({'last_receipt': refusal} if state == 'failed' else {}))
                if case in ('receipt', 'startup-finishes'):
                    write(directory / 'claude-receipts' / f'{identifier}.json',
                          {'id': identifier, 'route': 'mid-turn', 'at': 123})
                if case == 'damaged-receipt':
                    write(directory / 'claude-receipts' / f'{identifier}.json', {})
                if case in ('transcript', 'lost'):
                    write(directory / 'launches' / old / 'request.json', {'env': {'CLAUDE_CONFIG_DIR': str(home)}, 'unset_env': []})
                    write(directory / 'launches' / old / 'cleanup.json',
                          {'schema': 1, 'launch_id': old, 'pid': 990001, 'child_pid': 990002})
                    transcript = home / 'projects' / 'fixture' / (session_id + '.jsonl')
                    transcript.parent.mkdir(parents=True)
                    transcript.write_text(json.dumps({'type': 'attachment', 'uuid': uid(), 'sessionId': session_id,
                        'timestamp': now(), 'attachment': {'type': 'queued_command', 'prompt': message['text'],
                        'origin': {'kind': 'peer', 'msg_id': identifier if case == 'transcript' else uid()}}}) + '\n')
                pending = self.message('pending', directory)
                mailbox.update_message(directory, pending['id'], deferred_launch_id=current)
                pending_before = mailbox.message_record(directory, pending['id'])[1]
                original_get_delivery = harnesses.ClaudeAdapter.get_delivery
                def receipt(adapter, session, message_id, executor=None):
                    self.assertEqual(message_id, identifier)  # Never check pending startup input.
                    for name in ('.send.lock', '.launch.lock', '.delivery.lock'):
                        with (directory / name).open('a') as handle:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    answer = original_get_delivery(adapter, session, message_id, executor)
                    if case == 'startup-finishes':
                        # The runner can publish completion while dismiss reads another message's evidence.
                        mailbox.update_message(directory, pending['id'], submission_state='accepted')
                    return answer
                lines = []
                with patch.object(harnesses.ClaudeAdapter, 'get_delivery', new=receipt), \
                        patch.object(native, 'send_or_wake' , side_effect=AssertionError('reconciliation must not send')), \
                        patch.object(harnesses.ClaudeAdapter, 'send', side_effect=AssertionError('must not submit')), \
                        patch.object(lifecycle, 'start', side_effect=AssertionError('must not wake')), \
                        patch.object(lifecycle, 'launch_ready', return_value=True), \
                        patch.object(native, 'observe', return_value={'live': 'alive'}), \
                        patch.object(attachments, 'recorded_process_problem', return_value=None), \
                        patch.object(attachments, 'problem', return_value=None):
                    result = deliver.run(self.root, agent=directory.name, dismiss=True, _present=lines.append)
                    tracking = mailbox.message_record(directory, message['id'])[1]
                    self.assertTrue(result['ok'])
                    self.assertEqual(result.get('confirmed', 0), int(case not in ('outside-lineage', 'lost', 'damaged-receipt')))
                    self.assertEqual(result['dismissed'], int(case == 'damaged-receipt'))
                    self.assertEqual(bool(tracking.get('dismissed_at')), case == 'damaged-receipt')
                    if case == 'lost':
                        self.assertEqual(tracking['submission_state'], 'cancelled')
                        self.assertTrue(tracking['cancelled_reported_at'])
                        self.assertTrue(any('lost when the agent stopped' in line for line in lines), lines)
                    elif case == 'damaged-receipt':
                        self.assertEqual(lines, ['recipient: 1 unconfirmed message dismissed; it may still have arrived. Kept in history. Nothing resent.'])
                    elif case == 'outside-lineage':
                        self.assertTrue(tracking['uncheckable_reported_at'])
                        self.assertTrue(any('outside' in line for line in lines), lines)
                    else:
                        self.assertTrue(tracking['native_receipt']['transcript_confirmed'])
                        self.assertTrue(tracking['transcript_confirmed_at'])
                        self.assertEqual(lines, ['recipient: 1 message confirmed in its conversation; not dismissed.'])
                    pending_after = mailbox.message_record(directory, pending['id'])[1]
                    self.assertEqual(pending_after, {**pending_before, **({'submission_state': 'accepted'} if case == 'startup-finishes' else {})})
                    if case == 'startup-finishes':
                        # Restore pending to leave this row's repeated-dismiss assertion about the original candidate.
                        mailbox.update_message(directory, pending['id'], submission_state='pending')
                    lines.clear()
                    again = deliver.run(self.root, agent=directory.name, dismiss=True, _present=lines.append)
                    self.assertEqual((again.get('confirmed', 0), again['dismissed']), (0, 0))
                    self.assertEqual(lines, ['recipient: no failed or unconfirmed messages to dismiss.'])

    def test_launch_only_or_broken_connection_per_harness(self):
        """For each harness, mode and state an unavailable send or ask is classed launch-only (restarting cannot
        help) or a broken connection, with the cause; fragile because the cause combines setting, native mode, state
        and fallback notes, and a wrong class drops messages as final or retries a launch-only agent forever
        (74887d9, CLAUDE-2, 526733d)."""
        self.enterContext(patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.work / 'claude-config')}))
        self.enterContext(patch('multiverse.harnesses.claude.claude_version', return_value=(2, 1, 302)))
        plain = harnesses.ClaudeAdapter.configured('claude', {'inbox_bridge': False})
        auto = harnesses.ClaudeAdapter.configured('claude', {})
        codex = harnesses.CodexAdapter.configured('codex', {'inbox_bridge': False})
        endpoint = NativeEndpoint('unix-lines', str(self.work / 'in.sock'))

        def claude(state='running', policy='auto', fallback=None, mode='plain', **fields):
            return SessionHandle(self.directory.name, 'claude', str(self.work), launch_id='launch', native_id=uid(),
                                 state=state, native_mode={'policy': policy, 'mode': mode, 'fallback_reason': fallback},
                                 **fields)

        def bridged(state='running', **fields):
            return claude(state, mode='bridge', endpoint=endpoint, **fields)

        def launch_only(cause, final=True):
            return f'This agent is launch-only: {cause}', {'launch_only': True, 'final': final}
        setting = launch_only('its harness sets inbox_bridge to false')
        stopped = "This agent isn't running: resume it first", None
        registered = {'bridge': BRIDGE, 'session_file': str(self.work / 'agent/session.jsonl')}
        down = ('stopped', 'dormant', 'failed')
        rows = [  # (case, adapter, session, send mechanism, (send and ask reason, value) or None)
            ('setting, no mode recorded', plain, SessionHandle(self.directory.name, 'claude', str(self.work),
                native_id=uid(), state='running'), 'launch-only', None),
            # inbox_bridge false: the setting is the cause, also after a fresh start added its note.
            ('setting', plain, claude(policy='plain'), 'launch-only', setting),
            ('setting, fresh start', plain, claude(policy='plain', fallback=NEVER_USED), 'launch-only', setting),
            ('setting, stopped', auto, claude('stopped', policy='plain'), None, stopped),
            # Unset (auto) on a Claude too old for the mod: the version is the cause, never the fresh-start note.
            ('too old', auto, claude(fallback=TOO_OLD), None, launch_only(TOO_OLD, False)),
            ('too old, missing', auto, claude(fallback=f'{TOO_OLD}; {CONVERSATION_MISSING}'), None,
             launch_only(TOO_OLD, False)),
            ('too old, older record', auto, claude(fallback=f'{TOO_OLD}; {FRESH_SESSION}'), None,
             launch_only(TOO_OLD, False)),
            # A bridged launch whose mod has not registered yet should be connected: a restart case, no flag.
            ('not registered', auto, bridged(), None, (NOT_REGISTERED, None)),
            ('starting', auto, bridged('starting'), None, (NOT_REGISTERED, None)),
            ('registered', auto, bridged(**registered), 'claude-peer-inbox', None),
            # A launch that is not running is a resume case, registered or not, never launch-only.
            *[(state, auto, bridged(state, **registered), None, stopped) for state in down],
            *[(f'{state}, unregistered', auto, bridged(state), None, None) for state in down],
            # Codex set to plain: only a plain launch is launch-only, never a starting or lost bridge.
            *[(f'codex {mode}', codex, SessionHandle(self.directory.name, 'codex', str(self.work), state='starting',
                native_mode={'mode': mode, 'policy': 'auto'}, native_relay=relay),
               'launch-only' if mode == 'plain' else None, None)
              for mode, relay in (('plain', None), ('bridge', None), ('bridge', {'state': 'lost', 'reason': 'lost'}))],
        ]
        executor = Mock()
        message = Message(uid(), 'hi', framed='Message from lead:\nhi')
        for case, adapter, session, mechanism, outcome in rows:
            with self.subTest(case, state=session.state):
                found = adapter.capabilities(session)
                for name in ('send_steer', 'send_follow_up'):
                    self.assertEqual(found[name].mechanism, mechanism)
                if outcome is None:
                    continue
                reason, value = outcome
                for result in (adapter.send(session, message, executor), adapter.ask(session, 'why?', executor)):
                    self.assertEqual((result.state, result.reason, result.value), ('unavailable', reason, value))
                self.assertEqual(found['ask'].reason, reason)
                if value:
                    for name in ('send_steer', 'send_follow_up', 'ask'):
                        self.assertEqual((found[name].state, found[name].reason), ('unavailable', reason))
                    supported = {name for name, capability in found.items() if capability.state == 'supported'}
                    self.assertNotIn('get_delivery', supported)
        executor.write_lines.assert_not_called()
        self.assertNotEqual(plain.capabilities(replace(rows[0][2], agent_id=''))['send_steer'].mechanism, 'launch-only')

    def test_fallback_codex_retry_says_the_launch_is_plain(self):
        """A fallback launch has no bridge to wait for, even if the refusal mentions a bound ID."""
        root = self.universe('fallback')
        facts = {**self.running(), 'native_mode': {'mode': 'plain', 'policy': 'auto',
                                                  'fallback_reason': 'The shared service could not start'}}
        directory = self.recipient(root, facts, harness='codex')
        self.message('failed', directory)
        lines = []
        with patch.object(native, 'observe', return_value={'live': 'alive'}), \
                patch.object(native.NativeExecutor, 'check_session'):
            for command in ('retry', 'check'):
                with self.subTest(command=command):
                    lines.clear()
                    report = deliver.run(root, agent='recipient', _present=lines.append, **{command: True})
                    self.assertFalse(report['ok'])
                    self.assertIn('this launch does not support messaging', lines[-1])
                    self.assertNotIn('still starting', lines[-1])
        starting = {'state': 'unavailable', 'reason': 'Native launch is still binding'}
        self.assertIn('the session is still starting', delivery_line('recipient', starting))

    def test_unsupported_wake_diagnostics_offer_manual_reading(self):
        """A saved input can remain unread after switching to a harness that cannot wake."""
        self.message('failed')
        manifest = self.root / 'harnesses/claude/harness.json'
        original = read(manifest)
        write(manifest, CUSTOM)
        with patch.object(native, 'observe', return_value={'live': 'alive'}):
            self.assertEqual(deliver.delivery_advice_state(self.directory, root=self.root), (True, False, False))
        expected = '1 message not delivered. Have recipient run mv2 inbox to read 1 saved message.'
        self.assertEqual(inspect.cli_run(self.root, agent='recipient', json=True)['delivery_problem'], expected)
        self.assertTrue(any(expected in reason for reason in doctor.run(self.root)['problems']))
        retry = '1 message not delivered: mv2 deliver recipient --retry or --dismiss'
        with patch.object(lifecycle, 'observe', return_value={'live': 'alive'}):
            self.assertEqual(inspect.cli_run(self.root, agent='recipient', json=True)['delivery_problem'], retry)
        manifest.write_text('{')
        self.assertEqual(inspect.cli_run(self.root, agent='recipient', json=True)['delivery_problem'], retry)
        write(manifest, original)
        self.assertEqual(inspect.cli_run(self.root, agent='recipient', json=True)['delivery_problem'], retry)

        write(manifest, CUSTOM)
        other = self.message('failed')
        mailbox.update_message(self.directory, other['id'], failed_inbox_copy=False)
        dismiss = ('This harness cannot wake the agent with a message. '
                   'Run mv2 deliver recipient --dismiss to clear the delivery warnings.')
        mixed = '2 messages not delivered. Have recipient run mv2 inbox to read 1 saved message. ' + dismiss
        self.assertEqual(inspect.cli_run(self.root, agent='recipient', json=True)['delivery_problem'], mixed)
        lines = []
        deliver.run(self.root, agent='recipient', check=True, _present=lines.append)
        self.assertIn('Have recipient run mv2 inbox', lines[1])
        self.assertIn('--dismiss', lines[2])
        self.assertNotIn(' --retry', '\n'.join(lines))
        self.assertNotIn('A retry submits it as a prompt', '\n'.join(lines))
        write(manifest, original)
        lines.clear()
        deliver.run(self.root, agent='recipient', check=True, _present=lines.append)
        self.assertIn('mv2 deliver recipient --retry', lines[1])
        write(manifest, CUSTOM)
        mailbox.inbox(self.directory)
        self.assertEqual(inspect.cli_run(self.root, agent='recipient', json=True)['delivery_problem'],
                         '1 message not delivered. ' + dismiss)

    def test_refused_retry_keeps_an_unread_inbox_copy(self):
        """A delivery check or refusal can reclassify failures and accidentally hide their unread copies."""
        write(self.directory / 'runtime.json', self.running())
        definition = self.root / 'harnesses/claude/harness.json'
        manifest = read(definition)
        manifest['settings']['inbox_bridge'] = False
        write(definition, manifest)
        wake = self.message('failed')
        other = mailbox.append_message(self.directory, 'other failed input', {}, delivery='follow-up')
        mailbox.update_message(self.directory, other['id'], submission_state='failed',
                               attempts=[{'state': 'error', 'reason': 'No submission'}])
        ledger = self.directory / 'inbox-state.json'
        before = ledger.read_bytes()
        capabilities = harnesses.ClaudeAdapter.capabilities
        def no_wake(adapter, session):
            return {**capabilities(adapter, session), 'wake': Capability('unavailable')}
        def late_refusal(*_):
            return {}  # Let send report that delivery is unavailable.
        for live, command, caps in (('alive', 'retry', capabilities), ('alive', 'check', capabilities),
                                    ('dormant', 'retry', no_wake), ('dormant', 'check', no_wake),
                                    ('alive', 'retry', late_refusal)):
            with self.subTest(live=live, command=command, capabilities=caps.__name__), \
                    patch.object(native, 'observe', return_value={'live': live}), \
                    patch.object(native.NativeExecutor, 'check_session'), \
                    patch.object(harnesses.ClaudeAdapter, 'capabilities', caps):
                ledger.write_bytes(before)
                result = deliver.run(self.root, agent='recipient', **{command: True})
                self.assertEqual([m['id'] for m in mailbox.inbox(self.directory, peek=True)['messages']],
                                 [wake['id'], other['id']])
                if caps is not late_refusal:
                    self.assertEqual(ledger.read_bytes(), before)
                self.assertFalse(result['ok'])
                self.assertEqual(len(result['messages']), 2)

    def test_launch_only_refusal_is_final_and_failed_wakes_stay_retryable(self):
        """A policy refusal stays final until explicit retry sees messaging connected, including after a ledger reset, while a
        failed wake, pre-submission failure and temporary fallback stay retryable; fragile because three ledger generations and two
        delivery mechanisms share submission_state, and a break silently loses or duplicates messages (LC-23,
        CLAUDE-13, e5bbba0); Codex must probe the resumed bridge before reopening its policy refusal."""
        never = patch.object(native, 'send_or_wake', side_effect=AssertionError('a final refusal must not be resent'))
        with self.subTest('a typed refusal'):
            for state in ('failed', 'accepted', 'unknown', 'cancelled'):
                message = self.message(state)
                mailbox.update_message(self.directory, message['id'], native_receipt={'launch_only': True},
                    attempts=[{'state': 'unavailable', 'ok': False, 'reason': 'This harness is launch-only',
                               'value': {'launch_only': True, 'final': True}}])
                tracking = mailbox.message_record(self.directory, message['id'])[1]
                self.assertEqual(tracking['submission_state'], 'launch-only' if state == 'failed' else state)
                if state == 'failed':
                    self.assertEqual(tracking['final_reason'], 'launch-only')
            with never:
                self.assertEqual(deliver.run(self.root, agent='recipient', retry=True)['messages'], [])
            self.assertNotIn('messages not delivered', list_agents.run(self.root, wide=True))
        with self.subTest('a failed wake keeps its retry path'):
            root = self.universe('wakes')
            directory = self.recipient(root)
            for changes in ({'delivery_method': 'resume_prompt'}, {'wake_launch_id': uid()}, {}):
                message = self.message('failed', directory)  # Its saved receipt also marks a refused wake.
                mailbox.update_message(directory, message['id'], **changes)
                with patch.object(native, 'context', side_effect=AssertionError('wake must keep its retry path')):
                    self.assertIsNone(native.finalize_launch_only(root, directory, message['id']))
                self.assertEqual(mailbox.message_record(directory, message['id'])[1]['submission_state'], 'failed')
        with self.subTest('a pre-submission failure wakes a stopped plain Claude'):
            root = self.universe('stopped')
            facts = {'state': 'stopped', 'launch_id': uid(), 'native_mode': {'mode': 'plain', 'policy': 'plain'}}
            directory = self.recipient(root, facts)
            message = mailbox.append_message(directory, 'wake after repair', {}, delivery='steer')
            mailbox.update_message(directory, message['id'], submission_state='failed',
                attempts=[{'state': 'error', 'reason': 'Ledger failed before submission',
                           'value': {'pre_submission_failure': True}}])
            with patch.object(native, 'observe', return_value={'live': 'stopped'}):
                deliver.run(root, agent='recipient', check=True)
                self.assertEqual(mailbox.message_record(directory, message['id'])[1]['submission_state'], 'failed')
                def wake(root, *, resume, resume_message_id, socket_path=None):
                    mailbox.update_message(directory, resume_message_id, submission_state='accepted',
                        delivery_method='resume_prompt', attempts=[{'state': 'ok', 'ok': True}])
                    return {'runtime': facts}
                with patch.object(lifecycle, 'start', side_effect=wake) as start:
                    self.assertTrue(deliver.run(root, agent='recipient', retry=True)['ok'])
                start.assert_called_once()
        with self.subTest('auto fallbacks and older final markers remain retryable after bridge recovery'):
            for old_state in (None, 'failed', 'launch-only'):
                with self.subTest(old_state=old_state):
                    root = self.universe('transient-' + str(old_state))
                    facts = {**self.running(), 'native_mode': {
                        'mode': 'plain', 'policy': 'auto', 'fallback_reason': TOO_OLD}}
                    directory = self.recipient(root, facts)
                    with patch.object(native, 'observe', return_value={'live': 'alive'}), \
                            patch.object(lifecycle, 'observe', return_value={'live': 'alive'}), \
                            patch.object(native.NativeExecutor, 'check_session'):
                        if old_state is None:
                            result = send.run(root, agent='recipient', text='keep for bridge')
                            self.assertFalse(result['ok'])
                            message = mailbox.inbox(directory, all_messages=True)['messages'][0]
                        else:
                            message = mailbox.append_message(directory, 'keep for bridge', {}, delivery='steer')
                            mailbox.update_message(directory, message['id'], submission_state=old_state,
                                final_reason='launch-only', attempts=[{'state': 'unavailable', 'ok': False,
                                    'value': {'launch_only': True}}])
                        before = (directory / 'inbox-state.json').read_bytes()
                        self.assertEqual(mailbox.message_record(directory, message['id'])[1]['submission_state'], 'failed')
                        self.assertIn('1 message not delivered', list_agents.run(root, wide=True))
                        self.assertEqual((directory / 'inbox-state.json').read_bytes(), before)
                        with patch.object(harnesses.ClaudeAdapter, 'capabilities', return_value={}), \
                                patch.object(harnesses.ClaudeAdapter, 'send',
                                             return_value=NativeResult('ok', value={'transcript_confirmed': True})) as submit:
                            self.assertTrue(deliver.run(root, agent='recipient', retry=True)['ok'])
                            submit.assert_called_once()
                            deliver.run(root, agent='recipient', retry=True)
                            self.assertEqual(submit.call_count, 1)

        with self.subTest('explicit retry rechecks a final refusal only after messaging connects'):
            root = self.universe('enabled-bridge')
            directory = self.recipient(root, self.running())
            manifest = root / 'harnesses/claude/harness.json'
            definition = read(manifest)
            definition['settings']['inbox_bridge'] = False
            write(manifest, definition)
            with patch.object(native, 'observe', return_value={'live': 'alive'}), \
                    patch.object(lifecycle, 'observe', return_value={'live': 'alive'}), \
                    patch.object(native.NativeExecutor, 'check_session'):
                self.assertFalse(send.run(root, agent='recipient', text='keep until messaging connects')['ok'])
                message = mailbox.inbox(directory, all_messages=True)['messages'][0]
                self.assertEqual(message['tracking']['submission_state'], 'launch-only')
                ledger = directory / 'inbox-state.json'
                original = ledger.read_bytes()
                lines = []
                with patch.object(harnesses.ClaudeAdapter, 'send',
                                  return_value=NativeResult('ok', value={'transcript_confirmed': True})) as submit:
                    result = deliver.run(root, agent='recipient', retry=True, _present=lines.append)
                    self.assertEqual(ledger.read_bytes(), original)
                    submit.assert_not_called()
                    definition['settings']['inbox_bridge'] = True
                    write(manifest, definition)
                    facts = {**self.running(), 'native_mode': {'mode': 'bridge', 'policy': 'required'},
                             'native_bridge': BRIDGE,
                             'control_endpoint': {'transport': 'unix-lines', 'address': str(self.work / 'inbox.sock')}}
                    write(directory / 'runtime.json', facts)
                    # Observing the newly connected launch must not reopen anything.
                    deliver.run(root, agent='recipient', check=True)
                    list_agents.run(root, wide=True)
                    self.assertEqual(ledger.read_bytes(), original)
                    protected = []
                    for state in ('accepted', 'unknown', 'submitting'):
                        saved = self.message(state, directory)
                        protected.append((saved['id'], mailbox.message_record(directory, saved['id'])[1]))
                    self.assertTrue(deliver.run(root, agent='recipient', retry=True)['ok'])
                    submit.assert_called_once()
                    for identifier, tracking in protected:
                        self.assertEqual(mailbox.message_record(directory, identifier)[1], tracking)
                    self.assertEqual(result.get('finalized'), 1)
                    self.assertIn('final', lines[-1])
                    tracking = mailbox.message_record(directory, message['id'])[1]
                    self.assertEqual(submit.call_args.args[1].id, tracking['attempts'][-1]['native_message_id'])
                    self.assertNotEqual(submit.call_args.args[1].id, message['id'])
                    self.assertEqual(tracking['submission_state'], 'accepted')
                    deliver.run(root, agent='recipient', retry=True)
                    self.assertEqual(submit.call_count, 1)

        with self.subTest('Codex plain refusals retry once after the same session resumes with an auto bridge'):
            root = self.universe('codex-enabled-bridge')
            directory = self.recipient(root, self.running(), harness='codex')
            native_id = read(directory / 'properties.json')['native_session_id']
            manifest = root / 'harnesses/codex/harness.json'
            definition = read(manifest)
            definition['settings']['inbox_bridge'] = False
            write(manifest, definition)
            requests, queued = [], []
            controllable = False
            def rpc(specification, workspace, timeout):
                plan = specification.plan()
                request = next(plan)
                while True:
                    requests.append(request)
                    if 'threadId' in request.params:
                        self.assertEqual(request.params['threadId'], native_id)
                    if request.method == 'thread/queue/add':
                        queued.append({'id': 'queue-' + str(len(queued)),
                                       'clientUserMessageId': request.params['clientUserMessageId']})
                        answer = {'queuedSubmission': queued[-1]}
                    else:
                        answer = {'initialize': {}, 'thread/read': {'thread': {'id': native_id,
                            'cwd': str(self.work), 'status': {'type': 'idle' if controllable else 'notLoaded'}}},
                            'thread/turns/list': {'data': []}, 'thread/queue/list': {'data': queued[:1]},
                            'thread/queue/start': {'turn': {'id': 'turn'}}}[request.method]
                    try:
                        request = plan.send({'result': answer})
                    except StopIteration as done:
                        return done.value
            with patch.object(native, 'observe', return_value={'live': 'alive'}), \
                    patch.object(native, 'owned'), patch.object(native, 'execute_rpc', side_effect=rpc):
                for mode in ('steer', 'follow-up'):
                    self.assertFalse(send.run(root, agent='recipient', text='saved ' + mode, delivery=mode)['ok'])
                history = mailbox.inbox(directory, all_messages=True)['messages']
                self.assertEqual([m['tracking']['submission_state'] for m in history], ['launch-only'] * 2)
                ledger = directory / 'inbox-state.json'
                original = ledger.read_bytes()
                self.assertEqual(deliver.run(root, agent='recipient', retry=True)['finalized'], 2)
                self.assertEqual(requests, [])
                definition['settings'].pop('inbox_bridge')  # Auto, as on a resumed real bridge.
                write(manifest, definition)
                write(directory / 'runtime.json', {**self.running(),
                    'native_mode': {'mode': 'bridge', 'policy': 'auto'},
                    'control_endpoint': {'transport': 'unix-websocket', 'address': str(self.work / 'codex.sock')}})
                # A bridge whose exact thread is not controllable cannot reopen a refusal.
                deliver.run(root, agent='recipient', retry=True)
                self.assertEqual(ledger.read_bytes(), original)
                self.assertEqual(queued, [])
                controllable = True
                self.assertTrue(deliver.run(root, agent='recipient', retry=True)['ok'])
                self.assertEqual([item['clientUserMessageId'] for item in queued], [m['id'] for m in history])
                self.assertEqual([m['tracking']['submission_state'] for m in
                    mailbox.inbox(directory, all_messages=True)['messages']], ['accepted'] * 2)
                self.assertEqual(deliver.run(root, agent='recipient', retry=True)['messages'], [])
                self.assertEqual(len(queued), 2)

        with self.subTest('a custom harness, running then stopped'):
            root = self.universe('custom')
            write(root / 'harnesses/custom/harness.json', CUSTOM)
            directory = self.recipient(root, self.running(), harness='custom')
            for live in ('alive', 'stopped'):
                with patch.object(native, 'observe', return_value={'live': live}), patch.object(native, 'owned'), \
                        patch.object(lifecycle, 'observe', return_value={'live': live}):
                    for delivery in ('steer', 'follow-up'):
                        result = send.run(root, agent='recipient', text='refused', delivery=delivery)
                        self.assertEqual((result['saved'], result['ok']), (True, False))
                    history = mailbox.inbox(directory, all_messages=True)['messages']
                    self.assertEqual({m['tracking']['submission_state'] for m in history}, {'launch-only'})
                    self.assertNotIn('not delivered', list_agents.run(root, wide=True))
                    self.assertEqual(doctor.run(root)['problems'], [])
                    with never, patch.object(lifecycle, 'start', side_effect=AssertionError('a final refusal')):
                        for option in ('retry', 'check'):
                            result = deliver.run(root, agent='recipient', **{option: True})
                            self.assertEqual(result, {'messages': [], 'ok': True,
                                **({'finalized': len(history)} if option == 'retry' else {})})
        with self.subTest('a ledger written by main@52b9df4, then reset'):
            fixture = json.loads(OLD_LEDGER.read_text())
            attempt = fixture['tracking']['attempts'][-1]
            root = self.universe('upgraded')
            manifest = root / 'harnesses/claude/harness.json'
            definition = read(manifest)
            definition['settings']['inbox_bridge'] = False
            write(manifest, definition)
            directory = root / 'state/agents' / attempt['agent_id']
            write(directory / 'properties.json', {'id': directory.name, 'name': 'recipient', 'harness': 'claude',
                'task': '', 'universe_id': read(root / 'universe.json')['id'], 'workspace': str(self.work),
                'native_session_id': attempt['native_session_id']})
            write(directory / 'runtime.json', {**self.running(), 'launch_id': attempt['launch_id']})
            (directory / 'inbox.jsonl').write_text(json.dumps(fixture['message']) + '\n')
            ledger = directory / 'inbox-state.json'
            write(ledger, {fixture['message']['id']: fixture['tracking']})
            with patch.object(native, 'observe', return_value={'live': 'alive'}), \
                    patch.object(lifecycle, 'observe', return_value={'live': 'alive'}):
                with never:
                    result = deliver.run(root, agent='recipient', retry=True)
                self.assertEqual(result, {'messages': [], 'ok': True, 'finalized': 1})
                write(root / 'harnesses/custom/harness.json', CUSTOM)
                write(directory / 'properties.json', {**read(directory / 'properties.json'), 'harness': 'custom'})
                ledger.write_text('[]')
                self.assertTrue(send.run(root, agent='recipient', text='saved while the ledger was damaged')['saved'])
                ledger.unlink()  # Both inbox messages survive the explicit ledger reset.
                lines = []
                with patch.object(native, 'deliver', side_effect=AssertionError('no receipt implementation exists')):
                    deliver.run(root, agent='recipient', check=True, _present=lines.append)
                self.assertEqual(lines.pop(0), 'recipient: 2 not delivered.')
                self.assertEqual(len(lines), 2)
                self.assertIn('inbox-only', lines[0])
                self.assertIn('attach', lines[0])
                self.assertIn("It is waiting in recipient's inbox", lines[1])
                history = mailbox.inbox(directory, all_messages=True)['messages']
                self.assertEqual([m['tracking']['submission_state'] for m in history], ['launch-only', 'failed'])
                self.assertEqual(len(deliver.run(root, agent='recipient', check=True)['messages']), 1)
                self.assertEqual(len(deliver.run(root, agent='recipient', retry=True)['messages']), 1)
                self.assertEqual(doctor.run(root)['problems'], [])

    def test_paused_queue_displays_only_accepted_unconfirmed_queued_messages(self):
        """An interrupted empty queue must stay quiet, and list/inspect should count only current queued receipts."""
        conversation = read(self.directory / 'properties.json')['native_session_id']
        launch = uid()

        def runtime(queue):
            write(self.directory / 'runtime.json', {
                **self.running(), 'launch_id': launch, 'status': 'idle', 'queue_state': queue,
            })

        def saved(value, *, target=conversation, accepted='accepted', confirmation=None, launched=launch):
            message = mailbox.append_message(self.directory, 'saved input', {}, delivery='follow-up',
                                             target_session=target)
            mailbox.update_message(self.directory, message['id'], submission_state=accepted,
                                   attempts=[{'launch_id': launched, 'native_session_id': target}],
                                   native_receipt=value, transcript_confirmed_at=confirmation)
            return message

        with patch.object(lifecycle, 'observe', return_value={'live': 'alive'}), \
                patch.object(lifecycle, 'terminal_action', return_value=''), \
                patch.object(native, 'deliver', side_effect=AssertionError('listing must not query native delivery')):
            def check(expected):
                listed = list_agents.run(self.root, wide=True)
                inspected = inspect.cli_run(self.root, agent='recipient')
                public = inspect.cli_run(self.root, agent='recipient', json=True)
                self.assertEqual(public.get('paused_queue'), expected)
                self.assertEqual('Queue paused' in listed, expected is not None)
                self.assertEqual('Queue paused' in inspected, expected is not None)
                self.assertNotIn('delivery_problem', public)
                return listed

            codex = {'native_session_id': conversation, 'state': 'paused'}
            runtime(codex)
            check(None)
            # A stored adapter count by itself still proves no local message.
            runtime({**codex, 'paused_count': 9})
            check(None)
            stale_launch = uid()
            saved({'queued_submission_id': 'native-queued'}, launched=stale_launch)
            saved({'queued': True, 'transcript_confirmed': True})
            saved({'queued': True}, target=uid())
            saved({'queued': True}, accepted='pending')
            saved({'queued': True}, confirmation=now())
            saved({'transcript_confirmed': False})  # A native acceptance alone does not prove queuing.
            saved({'queued_submission_id': 'former-queue-id', 'queued': False})
            saved({'queued': True}, accepted='cancelled')
            runtime(codex)
            self.assertIn('Queue paused (1 message)', check({'state': 'paused', 'count': 1}))
            runtime({'state': 'paused'})
            check({'state': 'paused', 'count': 1})
            # Conversation-scoped Codex receipts survive resume, launch-scoped Agy receipts do not.
            agy = {**codex, 'launch_id': launch, 'reason': 'error', 'paused_count': 9}
            runtime(agy)
            check(None)
            receipt = saved({'queued': True})
            self.assertIn('Queue paused (1 message) after a turn error',
                          check({'state': 'paused', 'count': 1, 'reason': 'error'}))
            second = saved({'paused': True})
            check({'state': 'paused', 'count': 2, 'reason': 'error'})
            # Older accepted receipts can outlive a handoff. The current pause
            # names only the retry submission that is still held.
            retry_id = uid()
            mailbox.update_message(self.directory, second['id'], attempts=[{
                'launch_id': launch, 'native_session_id': conversation, 'native_message_id': retry_id,
            }])
            paused_retry = {**agy, 'paused_message_ids': [retry_id, retry_id, uid()]}
            runtime(paused_retry)
            check({'state': 'paused', 'count': 1, 'reason': 'error'})
            for damaged in (None, [], [retry_id, {}], [second['id']]):
                runtime({**agy, 'paused_message_ids': damaged})
                check(None)
            bad_attempt = saved({'queued': True})
            mailbox.update_message(self.directory, bad_attempt['id'], attempts=[{
                'launch_id': launch, 'native_session_id': conversation, 'native_message_id': [],
            }])
            runtime(paused_retry)
            check({'state': 'paused', 'count': 1, 'reason': 'error'})
            mailbox.update_message(self.directory, bad_attempt['id'], dismissed_at=now())
            mailbox.update_message(self.directory, second['id'], transcript_confirmed_at=now())
            runtime(paused_retry)
            check(None)
            runtime({**agy, 'reason': ['damaged'], 'paused_count': True})
            check({'state': 'paused', 'count': 1})
            for stale in ({'launch_id': stale_launch}, {'native_session_id': uid()}, {'state': 'idle'}):
                runtime({**agy, **stale})
                check(None)
            runtime(agy)
            with patch.object(lifecycle, 'observe', return_value={'live': 'stopped'}):
                check(None)
            mailbox.update_message(self.directory, receipt['id'], dismissed_at=now())
            check(None)

    def test_deliver_check_renders_a_recorded_pause_cause_without_guessing(self):
        """Bad or unfamiliar receipt metadata must not break deliver --check or invent a cause."""
        self.message('pending')
        cases = (({}, 'after an interrupt'),
                 ({'paused_reason': 'interrupt'}, 'after an interrupt'),
                 ({'paused_reason': 'error'}, 'after a turn error'),
                 ({'paused_reason': 'cancel'}, 'after turn cancellation'),
                 ({'paused_reason': []}, ''), ({'paused_reason': {}}, ''),
                 ({'paused_reason': 'unrecognized'}, ''))
        for evidence, cause in cases:
            with self.subTest(evidence=evidence):
                receipt = {'state': 'native_queued', 'ok': True,
                           'value': {'queued': True, 'paused': True, **evidence}}
                lines = []
                with patch.object(native, 'finalize_launch_only', return_value=None), \
                        patch.object(native, 'deliver', return_value=receipt):
                    deliver.run(self.root, agent='recipient', check=True, _present=lines.append)
                suffix = f' {cause}' if cause else ''
                self.assertIn(f'message queued and paused{suffix}.', '\n'.join(lines))
