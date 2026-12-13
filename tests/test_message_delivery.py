"""Durable delivery evidence and automatic inbox read positions."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import contextlib
import io
import json
import threading
from unittest.mock import Mock, patch
from uuid import uuid4

from multiverse import harnesses
from multiverse.runtime import native, attachments, lifecycle
from multiverse.harnesses.types import Capability, FollowUpSteerOutcome, NativeResult
from multiverse.harnesses.claude import ClaudeAdapter
from multiverse.universe.mailbox import append_message, delivery_problem, inbox, message_record, update_message
from multiverse.store import lock, read, write, now
from multiverse.tools import send, deliver
from multiverse.tools import inbox as inbox_tool
from multiverse.universe import agents, focus
from test_multiverse import BaseTest


class DeliveryFixture(BaseTest):
    """A running Claude recipient whose adapter records each send and answers with self.behavior. It holds no tests,
    so a module that builds on it runs only its own."""

    def setUp(self):
        super().setUp()
        self.terminal = {'socket': str(self.work / 'absent.sock'), 'session': '$1', 'pane': '%1'}
        self.enterContext(patch.object(native, 'owned'))
        self.enterContext(patch.object(native, 'observe', return_value={'live': 'alive'}))
        self.behavior = NativeResult('native_queued', value={'receipt': 'native'})
        owner = self
        class Adapter:
            def get_delivery(self, session, message_id, executor):
                return owner.behavior
            def send(self, session, message, executor):
                owner.calls.append((session, message, message.delivery))
                if isinstance(owner.behavior, Exception):
                    raise owner.behavior
                return owner.behavior
        self.enterContext(patch.object(harnesses, 'load', return_value=Adapter()))
        self.recipient()

    def recipient(self, **properties):
        """A new recipient with its own ids and no recorded sends, so each case of a table starts clean."""
        self.agent = str(uuid4())
        self.directory = self.root / 'state/agents' / self.agent
        self.native_id = str(uuid4())
        self.launch = str(uuid4())
        write(self.directory / 'properties.json', {'id': self.agent, 'name': f'recipient-{self.agent[:8]}',
            'harness': 'claude', 'workspace': str(self.work), 'native_session_id': self.native_id, **properties})
        write(self.directory / 'runtime.json', {'launch_id': self.launch, 'state': 'running', 'tmux': self.terminal})
        self.calls = []
        self.behavior = NativeResult('native_queued', value={'receipt': 'native'})

    def send(self, text=None, **kwargs):
        text = text if text is not None else str(uuid4())
        result = send.run(self.root, agent=self.agent, text=text, **kwargs)
        # Internal delivery tests recover IDs from raw history, never tool output.
        self.assertNotIn('id', result)
        record = next(m for m in inbox(self.directory, limit=None, all_messages=True)['messages'] if m['text'] == text)
        return {**result, 'id': record['id']}


class InboxDeliveryTest(DeliveryFixture):
    def test_adapter_redirects_a_follow_up_without_changing_held_or_saved_intent(self):
        """A redirected follow-up must persist the steer before I/O and leave focused messages in the inbox."""
        adapter = harnesses.load(self.root, 'claude')
        selected = Mock(return_value='exact-turn')
        agent_name = read(self.directory / 'properties.json')['name']
        agents.update_runtime(self.directory, self.launch, status='working')
        sender = str(uuid4())
        write(self.root / 'state' / 'agents' / sender / 'properties.json', {'id': sender, 'name': 'sender'})
        original = adapter.send

        def observe_attempt(session, message, executor):
            record, = [item for item in inbox(self.directory, all_messages=True)['messages']
                       if item['text'] == message.text]
            self.assertEqual(record['delivery'], 'follow-up')
            attempt = record['tracking']['attempts'][-1]
            self.assertEqual((attempt['mode'], message.delivery, message.expected_turn_id),
                             ('steer', 'steer', 'exact-turn'))
            return original(session, message, executor)

        with patch.object(adapter, 'follow_up_steer', selected, create=True), \
                patch.object(adapter, 'send', side_effect=observe_attempt):
            focus.start(self.directory)
            held = self.send('hold me', delivery='follow-up', sender={'name': 'sender', 'agent_id': sender})
            self.assertEqual((held['state'], held['delivery'], held['intended']), ('held', 'inbox-only', 'follow-up'))
            selected.assert_not_called()
            focus.end(self.directory)
            lines = []
            result = self.send('steer me', delivery='follow-up', _present=lines.append)
            self.assertEqual(result['delivery'], 'follow-up')
            self.assertEqual(result['native_delivery']['mode'], 'steer')
            self.assertEqual(lines, [f'Sent to {agent_name}; it reads this at its next pause.'])
            native.deliver(self.root, self.agent, result['id'], retry=True)
            selected.assert_called_once()
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(message_record(self.directory, held['id'])[0]['delivery'], 'inbox-only')
            agents.update_runtime(self.directory, self.launch, startup_delivery='waiting')
            pending = self.send('defer me', delivery='follow-up')
            self.assertEqual(pending['state'], 'pending')
            selected.assert_called_once()

        agents.update_runtime(self.directory, self.launch, startup_delivery='ready')
        with patch.object(adapter, 'follow_up_steer', return_value=None, create=True):
            result = self.send('queue me', delivery='follow-up')
        self.assertNotIn('mode', result['native_delivery'])
        self.assertEqual(self.calls[-1][2], 'follow-up')

    def test_timed_out_steering_probe_notifies_only_after_queue_acceptance_behind_a_turn(self):
        """Only an accepted, potentially delayed follow-up should show the proof-timeout notice."""
        adapter = harnesses.load(self.root, 'claude')
        agents.update_runtime(self.directory, self.launch, status='working')
        timed_out = FollowUpSteerOutcome.TIMED_OUT
        notice = 'mv2 could not verify the running turn. The follow-up may wait for it to end.'
        for proof, state, active, warns in ((timed_out, 'native_queued', True, True),
                                           (None, 'native_queued', True, False),
                                           (timed_out, 'native_queued', False, False),
                                           (timed_out, 'error', True, False)):
            with self.subTest(proof=proof, state=state, active=active):
                self.behavior = NativeResult(state, value={'queued_submission_id': 'native-queue',
                                                           'queued_behind_turn': active})
                lines = []
                with patch.object(adapter, 'follow_up_steer', return_value=proof, create=True):
                    result = self.send(f'{proof} {state} {active}', delivery='follow-up', _present=lines.append)
                self.assertEqual(self.calls[-1][2], 'follow-up')
                self.assertEqual(result.get('notices', []), [notice] if warns else [])
                self.assertEqual(any(notice in line for line in lines), warns)

    def test_concurrent_senders_have_unique_ids_and_preserve_individual_modes(self):
        """24 concurrent senders get unique ids and keep their own modes, and 16 concurrent deliver --retry calls
        submit once; fragile because correctness rests on file locks, and races show only as rare silent
        duplicates; cross-universe sender labels must also survive framing or identically named agents silently
        become indistinguishable to the recipient; damaged sender metadata must not block another agent's inbox."""
        with ThreadPoolExecutor(max_workers=8) as pool:
            messages = list(pool.map(lambda i: self.send(str(i), delivery='steer' if i % 2 else 'follow-up'), range(24)))
        self.assertEqual(len({m['id'] for m in messages}), 24)
        self.assertEqual(len(self.calls), 24)
        self.assertEqual(len(inbox(self.directory, all_messages=True)['messages']), 24)
        for _, message, mode in self.calls:
            self.assertEqual(mode, 'steer' if int(message.text) % 2 else 'follow-up')
        self.assertEqual([m['id'] for m in inbox(self.directory, all_messages=True)['messages']],
                         [call[1].id for call in self.calls])
        # Concurrent duplicate deliver commands cannot submit a second copy.
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: native.deliver(self.root, self.agent, messages[0]['id'], retry=True), range(16)))
        self.assertTrue(all(r['reused'] for r in results))
        self.assertEqual(len(self.calls), 24)
        origin = self.work / 'origin-universe'
        write(origin / 'universe.json', {'name': 'review'})
        for scope, suffix in ((self.root, ''), (origin, ' (in universe review)')):
            with self.subTest(sender_universe=str(scope)):
                # An agent sender, as mv2 names one; a name alone, with no agent behind it, reads as the person.
                auditor = str(uuid4())
                write(scope / 'state/agents' / auditor / 'properties.json', {'id': auditor, 'name': 'auditor'})
                self.send('sender context', sender={'agent_id': auditor, 'name': 'auditor', 'universe': str(scope)})
                self.assertEqual(self.calls[-1][1].framed, f'Message from auditor{suffix}:\nsender context')
        sender_id = str(uuid4())
        sender_record = origin / 'state/agents' / sender_id / 'properties.json'
        universe_record = origin / 'universe.json'
        for damaged_path in (sender_record, universe_record):
            for value in ([], None, 'not an object', 7, {}, {'name': []}):
                with self.subTest(sender_record=damaged_path.name, value=value):
                    write(sender_record, {'id': sender_id, 'name': 'current-sender'})
                    write(universe_record, {'name': 'review'})
                    write(damaged_path, value)
                    sender = {'agent_id': sender_id, 'universe': str(origin), 'name': 'saved-sender'}
                    label = 'saved-sender' if damaged_path == sender_record else 'current-sender'
                    scope = 'review' if damaged_path == sender_record else str(origin)
                    framed = f'Message from {label} (in universe {scope}):\nsender context'
                    self.assertEqual(native.framed_text(self.root, {'from': sender, 'text': 'sender context'}), framed)
                    self.send('sender context', sender=sender)
                    self.assertEqual(self.calls[-1][1].framed, framed)
                    append_message(self.directory, 'sender context', sender)
                    append_message(self.directory, 'still readable', {'name': 'user'})
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        inbox_tool.cli_run(self.root, agent=self.agent)
                    self.assertEqual(output.getvalue().strip(), framed + '\n\nMessage from user:\nstill readable')

    def test_message_age_uses_send_time_at_preparation_without_rewriting_acceptances(self):
        """Delayed inbox, wake and retry frames must expose their age without re-adding an accepted native message."""
        from multiverse.runtime import lifecycle
        from multiverse.universe import mailbox
        clock = datetime(2026, 10, 23, 20, 0, tzinfo=timezone.utc)
        for seconds, label in ((0, ''), (600, ''), (601, '10 min'), (1500, '25 min'),
                               (3600, '1 hour'), (7200, '2 hours'), (86400, '1 day'), (172800, '2 days')):
            with self.subTest(seconds=seconds):
                message = {'text': 'Keep the body unchanged.', 'from': {'name': 'lead'},
                           'at': (clock - timedelta(seconds=seconds)).isoformat()}
                suffix = f' (sent {label} ago)' if label else ''
                self.assertEqual(native.framed_text(self.root, message, at=clock),
                                 f'Message from lead{suffix}:\nKeep the body unchanged.')
        for timestamp in (None, '', 'broken', '2026-10-22T12:00:00', 123, (clock + timedelta(days=1)).isoformat()):
            with self.subTest(unproven_time=timestamp):
                self.assertEqual(native.framed_text(self.root, {'text': 'body', 'from': {'name': 'lead'}, 'at': timestamp},
                                                    at=clock), 'Message from lead:\nbody')
        sent_at = (clock - timedelta(minutes=25)).isoformat()
        origin = self.work / 'age-origin'
        write(origin / 'universe.json', {'name': 'review'})
        self.assertEqual(native.framed_text(self.root, {'text': 'body', 'at': sent_at,
                         'from': {'name': 'lead', 'universe': str(origin)}}, at=clock),
                         'Message from lead (in universe review) (sent 25 min ago):\nbody')
        with patch.object(mailbox, 'now', return_value=sent_at):
            message = append_message(self.directory, 'held body', {'name': 'lead'}, delivery='follow-up',
                                     target_session=self.native_id)
        with patch.object(native, 'now', return_value=clock.isoformat()):
            self.assertIn('(sent 25 min ago)', inbox_tool.readable(self.root, {'messages': [message]}))
            prompt, _ = lifecycle._wake_prompt(self.root, self.directory, read(self.directory / 'properties.json'), message['id'])
            self.assertEqual(prompt, 'Message from lead (sent 25 min ago):\nheld body')
            # A starting bridge frames only when core flushes the held submission.
            update_message(self.directory, message['id'], submission_state='pending', deferred_launch_id=self.launch)
            native.flush_startup(self.root, self.directory, self.launch)
            self.assertEqual(self.calls[-1][1].framed, prompt)
            self.assertEqual(self.calls[-1][1].sent_at, sent_at)
            with patch.object(mailbox, 'now', return_value=sent_at):
                failed = append_message(self.directory, 'failed body', {'name': 'lead'}, delivery='steer',
                                        target_session=self.native_id)
            self.behavior = NativeResult('error', 'definitely not submitted')
            native.deliver(self.root, self.agent, failed['id'])
            self.behavior = NativeResult('native_queued')
        saved = message_record(self.directory, message['id'])[1]['delivery_context']['text']
        with patch.object(native, 'now', return_value=(clock + timedelta(days=1)).isoformat()):
            native.deliver(self.root, self.agent, message['id'], retry=True)
            self.assertEqual(len(self.calls), 2)
            self.assertEqual(message_record(self.directory, message['id'])[1]['delivery_context']['text'], saved)
            # A definite failed attempt may be framed again, preserving the original send time.
            native.deliver(self.root, self.agent, failed['id'], retry=True)
            self.assertIn('(sent 1 day ago)', self.calls[-1][1].framed)
            self.assertEqual(self.calls[-1][1].sent_at, sent_at)

    def test_definite_failure_is_retryable_and_unknown_never_is(self):
        """A definite failure (rejected, or a harness load error) is saved and retryable, while unknown or submitting
        never is; fragile because this classification decides whether a retry double-sends, and a misclassified
        timeout looks like a normal failure."""
        self.behavior = NativeResult('error', 'Rejected before acceptance')
        rejected = self.send()
        self.assertEqual(message_record(self.directory, rejected['id'])[1]['submission_state'], 'failed')
        self.behavior = NativeResult('native_queued')
        self.assertTrue(native.deliver(self.root, self.agent, rejected['id'])['reused'])
        self.assertEqual(native.deliver(self.root, self.agent, rejected['id'], retry=True)['state'], 'native_queued')
        with patch.object(harnesses, 'load', side_effect=ValueError('malformed settings')):
            misconfigured = self.send()
        self.assertFalse(misconfigured['ok'])
        tracking = message_record(self.directory, misconfigured['id'])[1]
        self.assertEqual(tracking['submission_state'], 'failed')
        self.assertIn('malformed settings', tracking['attempts'][-1]['reason'])
        retried = native.deliver(self.root, self.agent, misconfigured['id'], retry=True)
        self.assertEqual(retried['state'], 'native_queued')
        self.behavior = TimeoutError('connection lost')
        uncertain = self.send()
        self.assertEqual(uncertain['state'], 'unknown')
        crashed = append_message(self.directory, 'crash', {}, delivery='steer', target_session=self.native_id)
        update_message(self.directory, crashed['id'], submission_state='submitting', attempts=[{'state': 'unknown'}])
        before = len(self.calls)
        self.behavior = NativeResult('native_queued')
        for message in (uncertain, crashed):
            with self.subTest(message=message['text']):
                self.assertEqual(native.deliver(self.root, self.agent, message['id'], retry=True)['state'], 'unknown')
        self.assertEqual(len(self.calls), before)
        self.assertEqual(inbox(self.directory)['messages'], [])

    def test_receipt_failures_and_late_rows_belong_to_one_submission_attempt(self):
        """A manual retry must not inherit an old attempt's failure or late delivery, or it silently duplicates input."""
        from multiverse.runtime import lifecycle
        failure = NativeResult('error', 'No row was stored before the delivery deadline',
                               {'route': 'not-delivered', 'transcript_confirmed': False, 'definite_failure': True})
        confirmed = NativeResult('native_queued', value={'transcript_confirmed': True})
        for case in ('retry', 'preflight-error', 'policy-after-failure', 'late-before-retry', 'late-before-wake', 'unknown-before-wake',
                     'late-after-retry', 'uncertain', 'malformed-certainty'):
            with self.subTest(case=case):
                self.recipient()
                receipts, checked_ids = {}, []
                adapter = harnesses.load(self.root, 'claude')
                def check(session, identifier, executor):
                    checked_ids.append(identifier)
                    return receipts.get(identifier, NativeResult('unknown', 'No receipt yet'))
                with patch.object(adapter, 'delivery_attempt_ids', True, create=True), \
                        patch.object(adapter, 'get_delivery', side_effect=check):
                    sent = self.send('same message body', delivery='follow-up')
                    logical = sent['id']
                    first = self.calls[-1][1].id
                    self.assertNotEqual(first, logical)
                    tracking = message_record(self.directory, logical)[1]
                    self.assertEqual(tracking['attempts'][-1]['native_message_id'], first)
                    self.assertEqual(tracking['delivery_context']['native_message_id'], first)
                    receipts[first] = (NativeResult('unknown', 'The receipt is damaged') if case == 'uncertain' else
                                       NativeResult('error', 'No trustworthy rejection', {'definite_failure': 1})
                                       if case == 'malformed-certainty' else failure)
                    lines = []
                    checked = deliver.run(self.root, agent=self.agent, check=True, _present=lines.append)
                    self.assertEqual(checked_ids[-1], first)
                    tracking = message_record(self.directory, logical)[1]
                    self.assertEqual(len(tracking['attempts']), 1)  # Checking is not another submission.
                    if case in ('uncertain', 'malformed-certainty'):
                        self.assertEqual(tracking['submission_state'], 'accepted')
                        deliver.run(self.root, agent=self.agent, retry=True)
                        self.assertEqual(len(self.calls), 1)
                        continue
                    self.assertFalse(checked['ok'])
                    self.assertEqual(tracking['submission_state'], 'failed')
                    self.assertTrue(any('1 not delivered' in line for line in lines), lines)
                    self.assertTrue(any('--retry or --dismiss' in line for line in lines), lines)
                    self.assertEqual(tracking['last_receipt']['reason'], failure.reason)
                    if case == 'policy-after-failure':
                        with patch.object(adapter, 'capabilities', return_value={
                                'send_follow_up': Capability('unavailable', 'Messaging is off', 'launch-only')}, create=True):
                            message = message_record(self.directory, logical)[0]
                            self.assertIsNone(native.launch_only_receipt(adapter, self.calls[-1][0], message, tracking, 'alive'))
                        continue
                    if case == 'preflight-error':
                        with patch.object(native, 'owned', side_effect=ValueError('temporary ownership failure')):
                            self.assertFalse(native.deliver(self.root, self.agent, logical, retry=True)['ok'])
                        self.assertEqual(len(self.calls), 1)
                        receipts[first] = confirmed
                        self.assertTrue(native.deliver(self.root, self.agent, logical, retry=True)['ok'])
                        self.assertEqual(len(self.calls), 1, 'A preflight diagnostic cannot hide a late receipt')
                        continue
                    if case.startswith('late-before') or case == 'unknown-before-wake':
                        receipts[first] = (NativeResult('unknown', 'Receipt cannot be read')
                                           if case == 'unknown-before-wake' else confirmed)
                        with patch.object(native, 'observe', return_value={
                                'live': 'dormant' if case.endswith('wake') else 'alive'}), \
                                patch.object(lifecycle, 'start', side_effect=AssertionError('must not wake')):
                            result = deliver.run(self.root, agent=self.agent, retry=True)
                        self.assertEqual(len(self.calls), 1)
                        self.assertEqual(result['ok'], case != 'unknown-before-wake')
                        if case != 'unknown-before-wake':
                            self.assertTrue(message_record(self.directory, logical)[1]['native_receipt']['transcript_confirmed'])
                        continue
                    deliver.run(self.root, agent=self.agent, retry=True)
                    second = self.calls[-1][1].id
                    self.assertEqual(len(self.calls), 2)
                    self.assertNotIn(second, (first, logical))
                    tracking = message_record(self.directory, logical)[1]
                    self.assertEqual([attempt['native_message_id'] for attempt in tracking['attempts']], [first, second])
                    # The retained rejection for attempt 1 cannot fail the new acceptance.
                    deliver.run(self.root, agent=self.agent, check=True)
                    self.assertEqual(message_record(self.directory, logical)[1]['submission_state'], 'accepted')
                    if case == 'late-after-retry':
                        receipts[first] = confirmed
                        deliver.run(self.root, agent=self.agent, check=True)
                        tracking = message_record(self.directory, logical)[1]
                        self.assertFalse((tracking.get('native_receipt') or {}).get('transcript_confirmed'))
                        self.assertTrue(tracking['attempts'][0]['delivery_receipt']['value']['transcript_confirmed'])
                    deliver.run(self.root, agent=self.agent, retry=True)
                    self.assertEqual(len(self.calls), 2)
                    receipts[second] = confirmed
                    deliver.run(self.root, agent=self.agent, check=True)
                    self.assertTrue(message_record(self.directory, logical)[1]['native_receipt']['transcript_confirmed'])

    def test_retry_skips_failed_input_the_recipient_read(self):
        """A read settles the failed inbox copy without changing the receipt or suppressing retries of unread copies."""
        self.behavior = NativeResult('error', 'definite failure')
        seen = self.send('read first', delivery='steer')
        self.assertEqual([row['text'] for row in inbox_tool.run(self.root, agent=self.agent)['messages']], ['read first'])
        _, tracking = message_record(self.directory, seen['id'])
        unread = self.send('peek only', delivery='follow-up')
        self.assertEqual([row['text'] for row in inbox_tool.run(self.root, agent=self.agent, peek=True)['messages']],
                         ['peek only'])
        self.behavior = NativeResult('native_queued')
        lines = []
        result = deliver.run(self.root, agent=self.agent, retry=True, _present=lines.append)
        self.assertTrue(result['ok'])
        self.assertEqual([row['state'] for row in result['messages']], ['read', 'native_queued'])
        self.assertIn('message already read in the inbox, not resent.', lines[0])
        self.assertEqual(result['messages'][0]['reason'], 'Message already read in the inbox, not resent')
        self.assertEqual([message.id for _, message, _ in self.calls], [seen['id'], unread['id'], unread['id']])
        _, settled = message_record(self.directory, seen['id'])
        self.assertTrue(settled.pop('inbox_read_reported_at'))
        self.assertEqual(settled, tracking)
        self.assertIsNone(delivery_problem(self.directory, self.agent))

    def test_a_read_failure_is_reported_once_across_checks_and_retries(self):
        """Concurrent operators share one final report and no later check advises a resend."""
        self.behavior = NativeResult('error', 'definite failure')
        self.send('read just before check', delivery='steer')
        inbox_tool.run(self.root, agent=self.agent)
        lines = []
        result = deliver.run(self.root, agent=self.agent, check=True, _present=lines.append)
        self.assertEqual(lines[-1], f'recipient-{self.agent[:8]}: message already read in the inbox.')
        self.assertEqual(result['messages'][0]['reason'], 'Message already read in the inbox')

        self.recipient()
        self.behavior = NativeResult('error', 'definite failure')
        message = self.send('read before checking', delivery='steer')
        inbox_tool.run(self.root, agent=self.agent)

        def report(check):
            return deliver.run(self.root, agent=self.agent, check=check, retry=not check)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(report, [True, False, True, False]))
        self.assertTrue(all(result['ok'] for result in results))
        self.assertEqual([row['state'] for result in results for row in result['messages']], ['read'])
        self.assertEqual(report(True), {'messages': [], 'ok': True})
        self.assertEqual(report(False), {'messages': [], 'ok': True, 'finalized': 1})
        self.assertEqual(deliver.run(self.root, agent=self.agent, dismiss=True)['dismissed'], 0)
        self.assertEqual(len(self.calls), 1)
        _, tracking = message_record(self.directory, message['id'])
        self.assertEqual(tracking['submission_state'], 'failed')
        self.assertEqual(len(tracking['attempts']), 1)

    def test_retry_rechecks_an_inbox_read_before_live_submission_or_wake(self):
        """A read that wins the launch lock between retry selection and submission cannot be replayed."""
        for wake in (False, True):
            with self.subTest(wake=wake):
                self.recipient()
                self.behavior = NativeResult('error', 'definite failure')
                message = self.send('read while retrying', delivery='steer')
                self.behavior = NativeResult('native_queued')
                live_deliver = native.deliver

                def received():
                    result = inbox_tool.run(self.root, agent=self.agent)
                    self.assertEqual([row['text'] for row in result['messages']], ['read while retrying'])

                def live(*args, **kwargs):
                    received()
                    return live_deliver(*args, **kwargs)

                def start(root, *, resume_message_id, **options):
                    received()
                    with lock(self.directory / '.launch.lock'):
                        lifecycle._wake_prompt(root, self.directory, read(self.directory / 'properties.json'),
                                               resume_message_id)
                    self.fail('The waking launch admitted a prompt already read in the inbox')

                adapter = harnesses.load(self.root, 'claude')
                with patch.object(adapter, 'capabilities', create=True, return_value={'wake': Capability('supported')}), \
                        patch.object(native, 'observe', return_value={'live': 'stopped' if wake else 'alive'}), \
                        patch.object(native, 'deliver', side_effect=live) as submitted, \
                        patch.object(lifecycle, 'start', side_effect=start) as launched:
                    with lock(self.directory / '.send.lock'):
                        receipt = native.send_or_wake(self.root, self.agent, message['id'], retry=True)
                self.assertEqual((receipt['state'], receipt['ok']), ('read', True))
                self.assertEqual((submitted.call_count, launched.call_count), (int(not wake), int(wake)))
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(message_record(self.directory, message['id'])[1]['submission_state'], 'failed')

    def test_check_and_retry_select_eligible_messages_across_the_whole_history(self):
        """deliver --check selects accepted, unknown and pending messages and --retry only definite failures, across
        the whole history, and concurrent checks claim one final cancellation report; fragile because stale
        snapshots can double-report work that kill deliberately cancelled."""
        accepted = self.send()
        self.behavior = NativeResult('error', 'definite failure')
        failed = self.send()
        self.behavior = TimeoutError('uncertain')
        unknown = self.send()
        pending = append_message(self.directory, 'pending', {}, delivery='follow-up')
        self.send(delivery='inbox-only')
        checked = []
        def check(session, message_id, executor):
            checked.append(message_id)
            return NativeResult('native_queued', value={'message_id': message_id, 'transcript_confirmed': True})
        adapter = harnesses.load(self.root, 'claude')
        with patch.object(adapter, 'get_delivery', side_effect=check):
            result = deliver.run(self.root, agent=self.agent, check=True)
        self.assertEqual(checked, [accepted['id'], unknown['id'], pending['id']])
        self.assertFalse(result['ok'])  # The definite failure remains visible, without a native check.
        self.assertEqual(len(result['messages']), 4)
        self.assertEqual(sum(m.get('transcript_confirmed') is True for m in result['messages']), 3)
        self.assertEqual([m['reason'] for m in result['messages'] if m.get('ok') is False], ['definite failure'])
        for message in (accepted, failed, unknown, pending):
            self.assertNotIn(message['id'], json.dumps(result))
        before = len(self.calls)
        self.behavior = NativeResult('native_queued')
        retried = deliver.run(self.root, agent=self.agent, retry=True)
        self.assertTrue(retried['ok'])
        self.assertEqual(len(self.calls), before + 1)
        self.assertEqual(self.calls[-1][1].id, failed['id'])
        self.assertEqual(deliver.run(self.root, agent=self.agent, retry=True)['messages'], [])
        self.assertEqual(len(inbox(self.directory)['messages']), 1)
        for index in range(55):
            message = append_message(self.directory, str(index), {}, delivery='steer')
            update_message(self.directory, message['id'], submission_state='failed')
        result = deliver.run(self.root, agent=self.agent, retry=True)
        self.assertTrue(result['ok'])
        self.assertEqual(len(result['messages']), 55)
        self.assertEqual(len(self.calls), before + 1 + 55)
        self.recipient()
        message = append_message(self.directory, 'cancel me', {}, delivery='follow-up')
        update_message(self.directory, message['id'], submission_state='accepted')
        adapter = harnesses.load(self.root, 'claude')
        with patch.object(adapter, 'stop', create=True, return_value=NativeResult('ok', value={
                'cancelled_message_ids': [message['id']]})):
            self.assertEqual(native.stop(self.root, self.agent).value['cancelled_messages_in_inbox'], 1)
        before = message_record(self.directory, message['id'])[1]
        lines = []
        # Final cancellation remains reportable even if the harness can no longer load.
        with patch.object(harnesses, 'load', side_effect=ValueError('harness removed')):
            snapshot, barrier = deliver.mailbox.inbox, threading.Barrier(2)
            def simultaneous_snapshot(*args, **kwargs):
                result = snapshot(*args, **kwargs)
                barrier.wait(timeout=5)
                return result
            with patch.object(deliver.mailbox, 'inbox', side_effect=simultaneous_snapshot), \
                    ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: deliver.run(self.root, agent=self.agent,
                                        check=True, _present=lines.append), range(2)))
            self.assertEqual(sorted(len(result['messages']) for result in results), [0, 1])
            checked = next(result for result in results if result['messages'])
            self.assertFalse(checked['ok'], checked)
            self.assertEqual([item['state'] for item in checked['messages']], ['cancelled'])
            name = read(self.directory / 'properties.json')['name']
            self.assertEqual(sum(line == f"{name}: message cancelled before delivery. It is waiting in {name}'s inbox."
                                 for line in lines), 1)
            self.assertFalse(any('Send a new message' in line for line in lines))
            self.assertEqual(deliver.run(self.root, agent=self.agent, check=True)['messages'], [])
            self.assertEqual(deliver.run(self.root, agent=self.agent, retry=True)['messages'], [])
        after = message_record(self.directory, message['id'])[1]
        self.assertEqual(after['submission_state'], 'cancelled')
        self.assertEqual(after.get('attempts'), before.get('attempts'))
        self.assertEqual(self.calls, [])

        another = append_message(self.directory, 'cancelled before a sender retry', {}, delivery='follow-up')
        update_message(self.directory, another['id'], submission_state='cancelled')
        lines.clear()
        with patch.object(native, 'send_or_wake', side_effect=AssertionError('cancellations cannot be resent')):
            self.assertTrue(deliver.run(self.root, agent=self.agent, retry=True, _present=lines.append)['ok'])
        self.assertEqual(lines, [f"{name}: message cancelled before delivery. It is waiting in {name}'s inbox."])

        read_copy = append_message(self.directory, 'cancelled before the inbox read', {}, delivery='follow-up')
        update_message(self.directory, read_copy['id'], submission_state='cancelled')
        self.assertIn(read_copy['id'], [row['id'] for row in inbox(self.directory)['messages']])
        lines.clear()
        deliver.run(self.root, agent=self.agent, check=True, _present=lines.append)
        self.assertEqual(lines, [f'{name}: 1 not delivered.',
                                 f'{name}: message cancelled before delivery. {name} already read it in the inbox.'])

    def test_an_ended_acceptance_needs_exit_and_same_idle_conversation_proof(self):
        """Lost acceptances need independent exit and exact idle-session evidence; guessing from a new launch can
        invite a duplicate resend; receipts that publish late, copied histories and final acceptances must share row counts or silently confirm a lost identical message (LC-30)."""
        cases = ('lost', 'confirmed', 'unknown', 'legacy-lost', 'legacy-match', 'current-launch',
                 'working', 'unready', 'other-session', 'other-home', 'no-cleanup', 'live-child',
                 'unknown-process', 'legacy-no-home', 'legacy-unreadable', 'concurrent-checks', 'identical-acceptances',
                 'identical-receipt', 'identical-ledger-receipt', 'identical-final-receipt',
                 'identical-damaged-receipt', 'identical-copy', 'identical-alias', 'identical-no-row-id',
                 'identical-attempt-receipt', 'identical-old-attempt-receipt',
                 'identical-late-publication', 'identical-active-ended', 'attempt-text', 'attempt-id')
        for case in cases:
            with self.subTest(case=case):
                self.recipient(native_session_home=str(self.work / 'claude-home'))
                old = self.launch
                message = self.send('a message accepted before stopping', sender={'name': 'old-name'})
                _, tracking = message_record(self.directory, message['id'])
                context = tracking.get('delivery_context')
                if case.startswith('attempt-'):
                    wire_id = str(uuid4())
                    update_message(self.directory, message['id'],
                        attempts=[{**tracking['attempts'][0], 'native_message_id': wire_id}],
                        delivery_context={**context, 'native_message_id': wire_id})
                    from multiverse.harnesses.claude import project_key
                    transcript = Path(context['home']) / 'projects' / project_key(str(self.work)) / (self.native_id + '.jsonl')
                    transcript.parent.mkdir(parents=True, exist_ok=True)
                    row = ({'type': 'user', 'message': {'content': context['text']}} if case == 'attempt-text' else
                           {'type': 'attachment', 'attachment': {'type': 'queued_command',
                            'origin': {'msg_id': wire_id}, 'prompt': context['text']}})
                    transcript.write_text(json.dumps({**row, 'uuid': str(uuid4()),
                        'sessionId': self.native_id, 'timestamp': now()}) + '\n')
                if case in ('lost', 'confirmed'):
                    self.assertEqual(context['text'], self.calls[0][1].framed)
                identical = case.startswith('identical-')
                active_peer = case in ('identical-late-publication', 'identical-active-ended')
                current = old if case == 'current-launch' else str(uuid4())
                if identical:
                    if active_peer:
                        facts = read(self.directory / 'runtime.json')
                        write(self.directory / 'runtime.json', {**facts, 'launch_id': current})
                    self.send(message['text'], sender={'name': 'old-name'})
                    second = {'id': self.calls[-1][1].id}
                    self.assertNotEqual(second['id'], message['id'])
                    second_receipt_id = second['id']
                    if case in ('identical-attempt-receipt', 'identical-old-attempt-receipt'):
                        saved = message_record(self.directory, second['id'])[1]
                        second_receipt_id = str(uuid4())
                        snapshot = {**saved['delivery_context'], 'native_message_id': second_receipt_id}
                        attempts = [{**saved['attempts'][0], 'native_message_id': second_receipt_id,
                                     'delivery_context': snapshot}]
                        if case == 'identical-old-attempt-receipt':
                            newer = str(uuid4())
                            snapshot = {**snapshot, 'native_message_id': newer}
                            attempts.append({**attempts[0], 'native_message_id': newer, 'delivery_context': snapshot})
                        update_message(self.directory, second['id'], attempts=attempts, delivery_context=snapshot)
                    older_peer = self.send('a different legacy body', sender={'name': 'old-name'})
                    update_message(self.directory, older_peer['id'], delivery_context=None)
                    from multiverse.harnesses.claude import project_key
                    transcript = Path(context['home']) / 'projects' / project_key(str(self.work)) / (self.native_id + '.jsonl')
                    transcript.parent.mkdir(parents=True, exist_ok=True)
                    timestamp = now()
                    row = {'type': 'user', 'uuid': str(uuid4()), 'sessionId': self.native_id,
                           'timestamp': timestamp, 'message': {'content': context['text']}}
                    if case == 'identical-no-row-id':
                        row.pop('uuid')
                    transcript.write_text(json.dumps(row) + '\n')
                    if case == 'identical-copy':
                        copy = transcript.parent.with_name('copied-history') / transcript.name
                        copy.parent.mkdir(exist_ok=True)
                        copy.write_bytes(transcript.read_bytes())
                    if case == 'identical-alias':
                        transcript.parent.with_name('same-project-alias').symlink_to(transcript.parent, target_is_directory=True)
                    if 'receipt' in case:
                        at = int(datetime.fromisoformat(timestamp).timestamp() * 1000) + 1
                        receipt = {'transcript_confirmed': True, 'route': 'prompt', 'delivered_at_ms': at}
                        if case in ('identical-receipt', 'identical-attempt-receipt', 'identical-old-attempt-receipt'):
                            write(self.directory / 'claude-receipts' / (second_receipt_id + '.json'),
                                  {'id': second_receipt_id, 'route': 'prompt', 'at': at})
                        else:
                            if case == 'identical-damaged-receipt':
                                receipt.pop('route')
                            update_message(self.directory, second['id'], native_receipt=receipt, transcript_confirmed_at=timestamp)
                            if case == 'identical-final-receipt':
                                update_message(self.directory, second['id'], submission_state='cancelled',
                                               final_reason='cancelled', cancelled_reported_at=timestamp)
                legacy = case.startswith('legacy-')
                if legacy:
                    update_message(self.directory, message['id'], delivery_context=None)
                home = str(self.work / 'claude-home')
                write(self.directory / 'launches' / old / 'request.json', {
                    'env': {'CLAUDE_CONFIG_DIR': home, 'HOME': str(self.work)},
                    'unset_env': []})
                cleanup = self.directory / 'launches' / old / 'cleanup.json'
                write(cleanup, {'schema': 1, 'launch_id': old, 'state': 'complete',
                               'pid': 990001, 'child_pid': 990002, 'at': now()})
                if case == 'no-cleanup':
                    cleanup.unlink()
                if case == 'legacy-no-home':
                    write(self.directory / 'launches' / old / 'request.json',
                          {'env': {}, 'unset_env': ['CLAUDE_CONFIG_DIR']})
                write(self.directory / 'runtime.json', {'launch_id': current, 'state': 'running',
                    'status': 'working' if case == 'working' else 'idle', 'pid': 990003,
                    'startup_checked': case != 'unready', 'tmux': self.terminal})
                if case in ('other-session', 'other-home'):
                    properties = read(self.directory / 'properties.json')
                    properties['native_session_id' if case == 'other-session' else 'native_session_home'] = (
                        str(uuid4()) if case == 'other-session' else str(self.work / 'elsewhere'))
                    write(self.directory / 'properties.json', properties)
                    if case == 'other-session':
                        # An authorized lineage change still cannot prove loss from another session.
                        self.enterContext(patch.object(native, '_session_changes', return_value=True))
                answer = (NativeResult('unknown', 'storage unreadable') if case in ('unknown', 'legacy-match', 'legacy-unreadable')
                          else NativeResult('ok', value={'delivered': case == 'confirmed'}))
                adapter = harnesses.load(self.root, 'claude')
                adapter.storage_env = ('CLAUDE_CONFIG_DIR',)
                self.behavior = NativeResult('unknown', 'No receipt yet')
                observations = ((False, ('Sun Oct 18 23:07:11 2026', 'S')) if case == 'live-child'
                                else (False, None) if case == 'unknown-process' else (True, None))
                lines = []
                actual = (ClaudeAdapter.configured('claude', {}).accepted_message_evidence
                          if case in ('lost', 'legacy-lost', 'legacy-unreadable') or identical or case.startswith('attempt-') else None)
                blocked = Path(home) / 'projects' / 'unrelated-project' / (self.native_id + '.jsonl')
                if case == 'legacy-unreadable':
                    blocked.parent.mkdir(parents=True, exist_ok=True)
                original_stat = Path.stat
                def stat(path, *args, **kwargs):
                    if case == 'legacy-unreadable' and path == blocked:
                        raise PermissionError('legacy workspace unknown; this folder may hold the transcript')
                    return original_stat(path, *args, **kwargs)
                from multiverse.harnesses import claude
                original_receipt = claude._receipt
                publications = []
                def receipt_after_negative(directory, receipts, identifier):
                    value = original_receipt(directory, receipts, identifier)
                    if case == 'identical-late-publication' and identifier == second['id'] and value is None:
                        at = int(datetime.fromisoformat(now()).timestamp() * 1000) + 1
                        write(self.directory / 'claude-receipts' / (identifier + '.json'),
                              {'id': identifier, 'route': 'prompt', 'at': at})
                        publications.append(identifier)
                    return value
                with patch.object(adapter, 'accepted_message_evidence', return_value=answer,
                                  side_effect=actual, create=True) as evidence, \
                        patch.object(adapter, 'session_home', side_effect=lambda env: env.get('CLAUDE_CONFIG_DIR'), create=True), \
                        patch.object(attachments, '_observation', return_value=observations), patch.object(Path, 'stat', stat), \
                        patch.object(claude, '_receipt', side_effect=receipt_after_negative), \
                        patch.object(adapter, 'get_delivery', side_effect=(ClaudeAdapter.configured('claude', {}).get_delivery
                            if case == 'identical-late-publication' else lambda *args: self.behavior)), \
                        patch.object(deliver.mailbox, '_event') as event:
                    if case == 'concurrent-checks':
                        snapshot = deliver.mailbox.inbox
                        barrier = threading.Barrier(2)
                        def simultaneous(*args, **kwargs):
                            result = snapshot(*args, **kwargs)
                            barrier.wait(timeout=5)
                            return result
                        with patch.object(deliver.mailbox, 'inbox', side_effect=simultaneous), ThreadPoolExecutor(2) as pool:
                            results = list(pool.map(lambda _: deliver.run(self.root, agent=self.agent,
                                                    check=True, _present=lines.append), range(2)))
                        self.assertEqual(sorted(len(item['messages']) for item in results), [0, 1])
                        checked = next(item for item in results if item['messages'])
                    else:
                        checked = deliver.run(self.root, agent=self.agent, check=True, _present=lines.append)
                    if identical:
                        first_state = message_record(self.directory, message['id'])[1]
                        second_state = message_record(self.directory, second['id'])[1]
                        if active_peer:
                            self.assertEqual(first_state['submission_state'], 'accepted')
                            self.assertIsNot(first_state['native_receipt'].get('transcript_confirmed'), True)
                            if case == 'identical-late-publication':
                                self.assertEqual(publications, [second['id']])
                                self.assertTrue(second_state['native_receipt']['transcript_confirmed'])
                                deliver.run(self.root, agent=self.agent, check=True)
                                self.assertIsNot(message_record(self.directory, message['id'])[1]['native_receipt'].get('transcript_confirmed'), True)
                                # Receipt now known: a separate, later stored occurrence can confirm A.
                                receipt = read(self.directory / 'claude-receipts' / (second['id'] + '.json'))
                                later = datetime.fromtimestamp((receipt['at'] + 1) / 1000, timezone.utc).isoformat()
                                with transcript.open('a') as out:
                                    out.write(json.dumps({**row, 'uuid': str(uuid4()),
                                        'timestamp': later}) + '\n')
                            else:
                                self.assertIsNot(second_state['native_receipt'].get('transcript_confirmed'), True)
                                write(self.directory / 'launches' / current / 'cleanup.json', {
                                    'schema': 1, 'launch_id': current, 'state': 'complete', 'pid': 990004, 'child_pid': 990005})
                                facts = read(self.directory / 'runtime.json')
                                write(self.directory / 'runtime.json', {**facts, 'launch_id': str(uuid4())})
                            deliver.run(self.root, agent=self.agent, check=True)
                            self.assertIs(message_record(self.directory, message['id'])[1]['native_receipt'].get('transcript_confirmed'), True)
                            if case == 'identical-active-ended':
                                self.assertIsNot(message_record(self.directory, second['id'])[1]['native_receipt'].get('transcript_confirmed'), True)
                            self.assertEqual(deliver.run(self.root, agent=self.agent, retry=True)['messages'], [])
                            self.assertEqual(len(self.calls), 3, 'Checking a receipt race never resends')
                            continue
                        if 'receipt' in case or case == 'identical-no-row-id':
                            self.assertEqual(first_state['submission_state'], 'accepted')
                            self.assertIsNot(first_state['native_receipt'].get('transcript_confirmed'), True)
                            if 'receipt' in case and case != 'identical-old-attempt-receipt':
                                self.assertTrue(second_state['native_receipt']['transcript_confirmed'])
                            else:
                                self.assertIsNot(second_state['native_receipt'].get('transcript_confirmed'), True)
                            deliver.run(self.root, agent=self.agent, check=True)
                            self.assertEqual(deliver.run(self.root, agent=self.agent, retry=True)['messages'], [])
                            self.assertEqual(len(self.calls), 3, 'A check cannot resend an unconfirmed acceptance')
                            continue
                        self.assertIs(first_state['native_receipt'].get('transcript_confirmed'), True)
                        self.assertEqual(second_state['submission_state'], 'accepted')
                        self.assertIsNot(second_state['native_receipt'].get('transcript_confirmed'), True)
                        self.assertEqual(len(deliver.run(self.root, agent=self.agent, check=True)['messages']), 1)
                        self.assertEqual(deliver.run(self.root, agent=self.agent, retry=True)['messages'], [])
                        # A legacy same-body acceptance cannot consume an exact-ID receipt.
                        update_message(self.directory, message['id'], delivery_context=None, target_session=None,
                            attempts=[{key: value for key, value in attempt.items() if key != 'native_session_id'}
                                      for attempt in first_state['attempts']])
                        deliver.run(self.root, agent=self.agent, check=True)
                        self.assertIsNot(message_record(self.directory, second['id'])[1]['native_receipt'].get('transcript_confirmed'), True)
                        with transcript.open('a') as out:
                            out.write(json.dumps({'type': 'attachment', 'attachment': {'type': 'queued_command',
                                'origin': {'msg_id': second['id']}, 'prompt': context['text']}}) + '\n')
                        deliver.run(self.root, agent=self.agent, check=True)
                        self.assertTrue(message_record(self.directory, second['id'])[1]['native_receipt']['transcript_confirmed'])
                        self.assertEqual(deliver.run(self.root, agent=self.agent, check=True)['messages'], [])
                        self.assertEqual(len(self.calls), 3, 'Checks never submit or reuse a consumed transcript row')
                        continue
                    if case.startswith('attempt-'):
                        self.assertEqual(evidence.call_args.args[1], wire_id)
                        self.assertFalse(evidence.call_args.kwargs['framed'])
                        state = message_record(self.directory, message['id'])[1]
                        self.assertEqual(state['submission_state'], 'accepted')
                        self.assertEqual(state['native_receipt'].get('transcript_confirmed') is True, case == 'attempt-id')
                        self.assertEqual(len(self.calls), 1)
                        continue
                    queried = case in ('lost', 'confirmed', 'unknown', 'legacy-lost', 'legacy-match', 'legacy-unreadable', 'concurrent-checks')
                    self.assertEqual(evidence.call_count, int(queried))
                    if queried:
                        self.assertEqual(evidence.call_args.kwargs['framed'], not legacy)
                        args = evidence.call_args.args
                        self.assertEqual((args[0].native_id, args[0].workspace, args[1], args[4]),
                                         (self.native_id, '' if legacy else str(self.work), message['id'], home))
                        self.assertEqual(args[2], message['text'] if legacy else self.calls[0][1].framed)
                    final = case in ('lost', 'legacy-lost', 'concurrent-checks')
                    self.assertEqual(checked['ok'], not final)
                    state = message_record(self.directory, message['id'])[1]
                    self.assertEqual(state['submission_state'], 'cancelled' if final else 'accepted')
                    if final:
                        self.assertEqual(state['final_reason'], 'lost')
                        self.assertTrue(any('lost when' in line and 'draft' in line and message['text'] in line for line in lines))
                        self.assertEqual(deliver.run(self.root, agent=self.agent, check=True)['messages'], [])
                        failures = [call.args[2] for call in event.call_args_list if call.args[1] == 'message.failed']
                        self.assertEqual(len(failures), 1)
                        self.assertEqual(failures[0]['id'], message['id'])
                        self.assertTrue(failures[0]['lost_when_stopped'])
                    elif case == 'confirmed':
                        self.assertTrue(state['native_receipt']['transcript_confirmed'])
                    self.assertEqual(deliver.run(self.root, agent=self.agent, retry=True)['messages'], [])
                self.assertEqual(len(self.calls), 1, 'No reconciliation or retry can replay an accepted message')

    def test_check_confirms_without_resending(self):
        """deliver --check scopes old acceptances to available same-session evidence, treats a still-queued native entry as
        accepted, reports failed messages, and never resends; fragile because check and retry share code paths, and
        a resend duplicates a prompt in the conversation, and a weak queued-receipt scope silently polls another session (d292f88)."""
        with self.subTest('an uncertain submission is confirmed'):
            self.behavior = TimeoutError('lost response')
            message = self.send()
            self.behavior = NativeResult('native_queued', value={'transcript_confirmed': True})
            result = native.deliver(self.root, self.agent, message['id'], check=True)
            self.assertEqual(result['state'], 'native_queued')
            state = message_record(self.directory, message['id'])[1]
            self.assertEqual(state['submission_state'], 'accepted')
            self.assertIn('transcript_confirmed_at', state)
            self.assertNotIn('acknowledged_at', state)
            self.assertEqual(native.deliver(self.root, self.agent, message['id'], retry=True)['state'], 'native_queued')
            self.assertEqual(len(self.calls), 1)
        for retained in (False, True):
            with self.subTest(older_acceptance_hook=retained):
                self.recipient()
                self.behavior = NativeResult('native_queued')  # accepted, no receipt yet
                older = self.send()
                update_message(self.directory, older['id'], attempts=[{'state': 'native_queued', 'launch_id': 'earlier'}])
                current = self.send()
                missing = self.send()
                checked = []
                def check(session, message_id, executor):
                    checked.append(message_id)
                    if message_id == missing['id']:
                        return NativeResult('unknown', 'No receipt yet')
                    return NativeResult('native_queued', value={'transcript_confirmed': True})
                adapter = harnesses.load(self.root, 'claude')
                proof = patch.object(adapter, 'accepted_message_evidence', lambda *a, **kw: None, create=True)
                with proof if retained else contextlib.nullcontext(), patch.object(adapter, 'get_delivery', side_effect=check):
                    first = deliver.run(self.root, agent=self.agent, check=True)
                    second = deliver.run(self.root, agent=self.agent, check=True)
                # Missing evidence for an accepted message is not a failure, and is asked again.
                self.assertTrue(first['ok'] and second['ok'])
                self.assertEqual(checked, ([older['id']] if retained else []) + [current['id'], missing['id'], missing['id']])
                tracking = inbox(self.directory, all_messages=True, limit=None)['messages']
                confirmed = {m['id']: m['tracking'].get('transcript_confirmed_at') for m in tracking}
                self.assertTrue(confirmed[current['id']])
                self.assertEqual(bool(confirmed[older['id']]), retained)
                self.assertEqual(len(self.calls), 3)
        with self.subTest('an entry still waiting in the native queue'):
            self.recipient()
            self.behavior = NativeResult('native_queued', 'Accepted by native after-turn queue',
                                         {'queued_submission_id': 'native-queue-entry'})
            message = self.send(delivery='follow-up')
            self.behavior = NativeResult('native_queued', 'Message remains in native queue',
                                         {'queued_submission_id': 'native-queue-entry', 'transcript_confirmed': False})
            for _ in range(2):
                result = deliver.run(self.root, agent=self.agent, check=True)
                self.assertEqual(len(result['messages']), 1)
                self.assertEqual(result['messages'][0]['state'], 'native_queued')
                self.assertFalse(result['messages'][0]['transcript_confirmed'])
            self.assertEqual(len(self.calls), 1, 'Checking a waiting entry must never send another copy')
            self.assertEqual(deliver.run(self.root, agent=self.agent, retry=True)['messages'], [])
            self.assertEqual(len(self.calls), 1)
            self.behavior = NativeResult('native_queued', 'Message observed in native thread history',
                                         {'transcript_confirmed': True})
            self.assertEqual(len(deliver.run(self.root, agent=self.agent, check=True)['messages']), 1)
            self.assertEqual(deliver.run(self.root, agent=self.agent, check=True)['messages'], [])
        for scope, eligible in (('matching', True), ('unbound', False), ('earlier-target', False), ('different-attempt', False)):
            with self.subTest(older_codex_queue_scope=scope):
                self.recipient(harness='codex', native_session_home=str(self.work))
                earlier = str(uuid4())
                saved = None if scope == 'unbound' else self.native_id
                target = earlier if scope == 'earlier-target' else saved
                attempted = earlier if scope == 'different-attempt' else saved
                properties = read(self.directory / 'properties.json')
                write(self.directory / 'properties.json', {**properties, 'native_session_id': saved})
                if scope == 'earlier-target':
                    # A valid earlier owned conversation must not qualify just
                    # because its receipt contains a native queue item ID.
                    (self.directory / 'sessions.jsonl').write_text(json.dumps({
                        'schema': 1, 'id': str(uuid4()), 'at': now(), 'harness': 'codex',
                        'launch': self.launch, 'reason': 'clear', 'home': str(self.work),
                        'from': earlier, 'to': saved}) + '\n')
                    self.assertTrue(native._session_changes(self.directory,
                                    read(self.directory / 'properties.json'), target))
                message = append_message(self.directory, 'queued before resume', {}, 'follow-up', target_session=target)
                update_message(self.directory, message['id'], submission_state='accepted', delivery_method='native',
                    native_receipt={'queued_submission_id': 'old-queue-item'},
                    attempts=[{'state': 'native_queued', 'launch_id': str(uuid4()), 'native_session_id': attempted}])
                adapter = harnesses.load(self.root, 'codex')
                self.assertIsNone(native.adapter_hook(adapter, 'accepted_message_evidence'))
                with patch.object(adapter, 'get_delivery', return_value=NativeResult('native_queued', 'Paused',
                        {'queued_submission_id': 'old-queue-item', 'paused': True})) as checked:
                    for _ in range(2):
                        result = deliver.run(self.root, agent=self.agent, check=True)
                        self.assertEqual(len(result['messages']), int(eligible))
                        if eligible:
                            self.assertTrue(result['messages'][0]['paused'])
                    self.assertEqual(checked.call_count, 2 if eligible else 0)
                self.assertEqual(self.calls, [], 'Receipt checks never submit or restart the queue')
        for outside_state in ('accepted', 'failed', 'unknown', 'pending'):
            with self.subTest(outside_lineage_state=outside_state):
                self.recipient()
                message = self.send('uncheckable old conversation')
                update_message(self.directory, message['id'], submission_state=outside_state)
                properties = read(self.directory / 'properties.json')
                write(self.directory / 'properties.json', {**properties, 'native_session_id': str(uuid4())})
                lines = []
                adapter = harnesses.load(self.root, 'claude')
                with patch.object(adapter, 'get_delivery', side_effect=AssertionError('foreign conversation must not be queried')):
                    snapshot = deliver.mailbox.inbox
                    barrier = threading.Barrier(2)
                    def simultaneous(*args, **kwargs):
                        result = snapshot(*args, **kwargs)
                        barrier.wait(timeout=5)
                        return result
                    with patch.object(deliver.mailbox, 'inbox', side_effect=simultaneous), ThreadPoolExecutor(2) as pool:
                        results = list(pool.map(lambda _: deliver.run(self.root, agent=self.agent,
                                                check=True, _present=lines.append), range(2)))
                    self.assertEqual(sorted(len(result['messages']) for result in results), [0, 1])
                    first = next(result for result in results if result['messages'])
                    self.assertFalse(first['ok'])
                    self.assertEqual(len(first['messages']), 1)
                    self.assertEqual(deliver.run(self.root, agent=self.agent, check=True)['messages'], [])
                self.assertEqual(message_record(self.directory, message['id'])[1]['submission_state'], outside_state)
                self.assertTrue(any(message['text'] in line and 'Do not resend' in line for line in lines), lines)
                self.assertEqual(len(self.calls), 1)
                retry_lines = []
                with patch.object(native, 'send_or_wake', side_effect=AssertionError('final lineage report must not retry')):
                    retried = deliver.run(self.root, agent=self.agent, retry=True, _present=retry_lines.append)
                self.assertTrue(retried['ok'])
                self.assertEqual(retried['messages'], [])
                self.assertEqual(retried['finalized'], 1)
                self.assertTrue(any('1 earlier message is final' in line for line in retry_lines), retry_lines)
                self.assertIsNone(deliver.mailbox.delivery_problem(self.directory, self.agent))
        with self.subTest('old acceptances and failures stay final after a fresh start and repeated retries'):
            from multiverse.universe import sessions
            self.recipient(native_session_home=str(self.work))
            older = [self.send(f'old acceptance {index}') for index in range(5)]
            self.behavior = NativeResult('error', 'refused before retirement')
            retired_failure = self.send('retired failure')
            self.assertEqual([row['id'] for row in inbox(self.directory, peek=True)['messages']], [retired_failure['id']])
            properties = read(self.directory / 'properties.json')
            replacement = {**properties, 'native_session_id': str(uuid4()), 'native_storage_environment': {}}
            next_launch = str(uuid4())
            sessions.retire(self.root, self.directory, self.native_id, replacement, next_launch,
                            previous_launch=self.launch)
            self.assertEqual(inbox(self.directory, peek=True)['messages'], [])
            write(self.directory / 'runtime.json', {'launch_id': next_launch, 'state': 'running', 'tmux': self.terminal})
            self.behavior = NativeResult('error', 'refused before submission')
            current = self.send('new conversation input')
            self.behavior = NativeResult('native_queued')
            lines = []
            adapter = harnesses.load(self.root, 'claude')
            with patch.object(adapter, 'get_delivery', side_effect=AssertionError('retired conversation must not be queried')):
                checked = deliver.run(self.root, agent=self.agent, retry=True, _present=lines.append)
            self.assertTrue(checked['ok'], checked)
            self.assertEqual(checked['finalized'], 6)
            self.assertEqual(len(checked['messages']), 7)
            self.assertEqual(sum('never reached the new conversation' in line and 'Send a new message' in line for line in lines), 6)
            name = properties['name']
            self.assertIn(f'{name}: message "retired failure" never reached the new conversation. '
                          'Send a new message if you still want it delivered.', lines)
            self.assertFalse(any('cannot check' in line for line in lines), lines)
            for repeat in range(3):
                lines = []
                retried = deliver.run(self.root, agent=self.agent, retry=True, _present=lines.append)
                self.assertTrue(retried['ok'])
                self.assertEqual(retried['messages'], [])
                self.assertEqual(retried['finalized'], 6)
                self.assertTrue(any('6 earlier messages are final' in line for line in lines), lines)
            self.assertEqual(len(self.calls), 8)  # Five old accepts, two refusals, one retry.
            update_message(self.directory, current['id'], native_receipt={'transcript_confirmed': True})
            self.assertEqual(deliver.run(self.root, agent=self.agent, check=True)['messages'], [])
            self.assertTrue(all(message_record(self.directory, item['id'])[1]['submission_state'] == 'accepted' for item in older))
        for damage in ('journal', 'harness'):
            with self.subTest(per_message_error=damage):
                self.recipient(native_session_home=str(self.work))
                messages = [self.send(f'error input {index}') for index in range(2)]
                for item in messages:
                    update_message(self.directory, item['id'], attempts=[{'state': 'native_queued', 'launch_id': 'earlier'}])
                properties = read(self.directory / 'properties.json')
                if damage == 'journal':
                    write(self.directory / 'properties.json', {**properties, 'native_session_id': str(uuid4())})
                    (self.directory / 'sessions.jsonl').write_text('{')
                lines = []
                manager = patch.object(harnesses, 'load', side_effect=ValueError('fixture harness cannot load')) if damage == 'harness' else contextlib.nullcontext()
                with manager:
                    result = deliver.run(self.root, agent=self.agent, check=True, _present=lines.append)
                self.assertFalse(result['ok'])
                self.assertEqual(len(result['messages']), 2)
                self.assertEqual(lines.pop(0), f'{properties["name"]}: 2 could not check.')
                self.assertEqual(len(lines), 2)
                reason = str(self.directory / 'sessions.jsonl') if damage == 'journal' else 'fixture harness cannot load'
                self.assertTrue(all(reason in line for line in lines), lines)
                self.assertEqual(len(self.calls), 2)
                if damage == 'journal':
                    self.assertTrue(all('repair' in line.lower() and 'resume it' not in line for line in lines), lines)
                    from multiverse.runtime import lifecycle
                    from multiverse.universe import sessions
                    try:
                        sessions.journal(self.directory)
                    except sessions.JournalError as error:
                        row = lifecycle.damaged_row(self.root, error)
                    self.assertEqual(row['id'], self.agent)
                    self.assertIn('sessions.jsonl', row['damaged']['file'])
                    for item in messages:
                        update_message(self.directory, item['id'], submission_state='failed')
                    # A submission needs an intact journal, even for the saved current pointer.
                    # Reading its saved failure does not: only the other target needs lineage proof.
                    update_message(self.directory, messages[1]['id'], target_session=read(self.directory / 'properties.json')['native_session_id'])
                    checked = deliver.run(self.root, agent=self.agent, check=True)
                    self.assertEqual(len(checked['messages']), 2)
                    self.assertNotIn('session journal', checked['messages'][1]['reason'])
                    lines = []
                    retried = deliver.run(self.root, agent=self.agent, retry=True, _present=lines.append)
                    self.assertEqual(len(retried['messages']), 2)
                    self.assertTrue(all(reason in line and 'repair' in line.lower() and 'resume it' not in line for line in lines), lines)
                    self.assertEqual(len(self.calls), 2, 'Damaged authority never authorizes another submission')
        with self.subTest('an older acceptance in an earlier owned conversation stays out of checks'):
            from multiverse.universe import agents
            self.recipient(native_session_home=str(self.work))
            message = self.send('older owned conversation')
            target = str(uuid4())
            agents.rebind_session(self.root, self.agent, self.native_id, target, 'clear', self.launch, home=str(self.work))
            write(self.directory / 'runtime.json', {'launch_id': str(uuid4()), 'state': 'running', 'tmux': self.terminal})
            adapter = harnesses.load(self.root, 'claude')
            with patch.object(adapter, 'get_delivery', side_effect=AssertionError('older conversation must not be queried')), \
                    patch.object(adapter, 'accepted_message_evidence', side_effect=AssertionError('older conversation has no applicable evidence'), create=True):
                self.assertEqual(deliver.run(self.root, agent=self.agent, check=True)['messages'], [])
            self.assertEqual(message_record(self.directory, message['id'])[1]['submission_state'], 'accepted')
        with self.subTest('retry reports an outside-lineage failure once without needing check first'):
            self.recipient()
            self.behavior = NativeResult('error', 'failed before submission')
            message = self.send('failed in an unrelated conversation')
            properties = read(self.directory / 'properties.json')
            write(self.directory / 'properties.json', {**properties, 'native_session_id': str(uuid4())})
            with patch.object(native, 'send_or_wake', side_effect=AssertionError('outside lineage must not retry')):
                lines = []
                first = deliver.run(self.root, agent=self.agent, retry=True, _present=lines.append)
                second = deliver.run(self.root, agent=self.agent, retry=True)
                third = deliver.run(self.root, agent=self.agent, check=True)
            self.assertTrue(first['ok'], first)
            self.assertEqual(first['finalized'], 1)
            self.assertIn('outside', first['messages'][0]['reason'])
            self.assertTrue(any('cannot retry' in line for line in lines), lines)
            self.assertFalse(any('then mv2 deliver' in line for line in lines), lines)
            self.assertTrue(second['ok'])
            self.assertEqual(second['finalized'], 1)
            self.assertEqual(second['messages'], [])
            self.assertEqual(third['messages'], [])
            self.assertIsNone(deliver.mailbox.delivery_problem(self.directory, self.agent))
        with self.subTest('a failed message is reported, never reconciled or resent'):
            self.recipient()
            message = append_message(self.directory, 'refused', {}, delivery='steer')
            update_message(self.directory, message['id'], submission_state='failed',
                attempts=[{'state': 'error', 'ok': False, 'reason': 'Harness startup refused',
                           'value': {'wake_refused': True}}])
            with patch.object(native, 'deliver', side_effect=AssertionError('failed receipt is already definite')), \
                    patch.object(native, 'send_or_wake', side_effect=AssertionError('check must not retry')):
                result = deliver.run(self.root, agent=self.agent, check=True)
            self.assertFalse(result['ok'], result)
            self.assertEqual(len(result['messages']), 1)
            self.assertIn('Harness startup refused', result['messages'][0]['reason'])

    def test_read_cursor_and_receipts_survive_each_other(self):
        """Inbox reads and delivery receipts, which both write inbox-state.json, never clobber each other under
        concurrency; a break silently drops a receipt or shows a message twice."""
        manual = self.send(delivery='inbox-only')
        original = native.update_message
        def update(directory, message_id, **changes):
            if changes.get('submission_state') == 'accepted':
                self.assertEqual([m['id'] for m in inbox(directory)['messages']], [manual['id']])
            return original(directory, message_id, **changes)
        with patch.object(native, 'update_message', side_effect=update):
            message = self.send()
        tracking = message_record(self.directory, message['id'])[1]
        self.assertEqual(inbox(self.directory)['messages'], [])
        self.assertNotIn('acknowledged_at', tracking)
        self.assertEqual(tracking['submission_state'], 'accepted')
        self.assertEqual(tracking['native_receipt'], {'receipt': 'native'})
        for index in range(25):
            append_message(self.directory, str(index), {})
        with ThreadPoolExecutor(max_workers=8) as pool:
            batches = list(pool.map(lambda _: inbox(self.directory, limit=1), range(30)))
        self.assertEqual(sorted(int(m['text']) for batch in batches for m in batch['messages']), list(range(25)))

    def test_old_inbox_and_receipt_formats_keep_their_meaning(self):
        """Old native-delivery.json receipts, old inbox lines and old acknowledged_at markers keep their meaning and
        are not rewritten; fragile because they exist only in universes from older mv2, which no new code path
        writes."""
        with self.subTest('an old native receipt'):
            message = append_message(self.directory, 'old accepted', {}, delivery='steer')
            write(self.directory / 'native-delivery.json', {message['id']: [{'state': 'native_queued',
                'native_session_id': self.native_id}]})
            self.assertTrue(native.deliver(self.root, self.agent, message['id'], retry=True)['reused'])
            self.assertEqual(self.calls, [])
        with self.subTest('old inbox lines with reply references and read markers'):
            self.recipient()
            old = [{'id': 'legacy', 'text': 'old text', 'delivery': 'steer', 'reply_to': 'old-parent'},
                   {'id': 'older', 'reply_to': 'old-parent', 'text': 'still readable', 'from': {'name': 'reviewer'}}]
            path = self.directory / 'inbox.jsonl'
            path.write_text(''.join(json.dumps(line) + '\n' for line in old))
            before = path.read_bytes()
            write(self.directory / 'inbox-state.json', {line['id']: {'acknowledged_at': 'old-time'} for line in old})
            self.assertEqual(inbox(self.directory, peek=True)['messages'], old)
            for line in old:
                self.assertEqual(message_record(self.directory, line['id'])[1], {})
            history = inbox_tool.run(self.root, agent=self.agent, all_messages=True)
            self.assertEqual([message['id'] for message in history['messages']], ['legacy', 'older'])
            batch = inbox_tool.run(self.root, agent=self.agent)
            self.assertEqual(batch['messages'], [{'text': 'old text', 'delivery': 'steer'},
                                                 {'from': {'name': 'reviewer'}, 'text': 'still readable'}])
            for internal in ('legacy', 'older', 'old-parent'):
                self.assertNotIn(internal, json.dumps(batch))
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(inbox(self.directory)['messages'], [])
        with self.subTest('an old read marker on a failed message'):
            self.recipient()
            message = append_message(self.directory, 'legacy failure', {}, delivery='steer')
            write(self.directory / 'inbox-state.json', {message['id']: {
                'acknowledged_at': 'old-time', 'submission_state': 'failed',
                'attempts': [{'state': 'error', 'reason': 'failed before submission'}]}})
            self.assertEqual(native.deliver(self.root, self.agent, message['id'], retry=True)['state'], 'native_queued')
            tracking = read(self.directory / 'inbox-state.json')[message['id']]
            self.assertNotIn('acknowledged_at', tracking)
            self.assertEqual(len(tracking['attempts']), 2)
