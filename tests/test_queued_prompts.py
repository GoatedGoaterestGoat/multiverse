"""Queue observations and the sender's read-first check."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
import io
import json
import os
import threading
import time
from unittest.mock import patch
from uuid import uuid4

from test_multiverse import BaseTest
from multiverse import harnesses, store
from multiverse.harnesses.types import Capability, NativeResult
from multiverse.runtime import native, queued_prompts
from multiverse.tools import send
from multiverse.universe import agents, mailbox


class QueueTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.directories = {}
        for name in ('a', 'b', 'c'):
            directory = self.root / 'state/agents' / str(uuid4())
            self.directories[name] = directory
            store.write(directory / 'properties.json', {
                'id': directory.name, 'name': name, 'harness': 'fixture', 'workspace': str(self.work),
                'universe_id': store.read(self.root / 'universe.json')['id'], 'native_session_id': str(uuid4())})
            store.write(directory / 'runtime.json', {
                'launch_id': str(uuid4()), 'session_generation': 1, 'state': 'running',
                'tmux': {'socket': str(self.work / 'absent.sock'), 'session': '$1', 'pane': '%1'}})
        self.entries, self.sent, self.reads = [], [], []
        self.coverage, self.reason, self.reply_state = 'complete', None, 'ok'
        owner = self
        class Adapter:
            def capabilities(self, session, executor=None):
                return {name: Capability('supported') for name in ('send_steer', 'send_follow_up')}
            def queued_prompts(self, session, executor):
                owner.reads.append(session.agent_id)
                return NativeResult(owner.reply_state, owner.reason, value={
                    'entries': list(owner.entries), 'coverage': owner.coverage,
                    'reason': owner.reason, 'observed_at': store.now()})
            def send(self, session, message, executor):
                owner.sent.append((session.agent_id, message))
                return NativeResult('native_queued')
        self.adapter = Adapter()
        self.enterContext(patch.object(harnesses, 'load', return_value=self.adapter))
        self.enterContext(patch.object(native, 'owned'))
        self.enterContext(patch.object(native, 'observe', return_value={'live': 'alive'}))
        self.enterContext(patch.object(native, 'session_snapshot', side_effect=lambda root, d, p, f, **kw: (p, f)))

    def environment(self):
        directory = self.directories['a']
        return {'MV2_UNIVERSE': str(self.root), 'MV2_AGENT_ID': directory.name, 'MV2_AGENT_DIR': str(directory),
                'MV2_LAUNCH_ID': store.read(directory / 'runtime.json')['launch_id']}

    def queued(self, sender='b', mode='follow-up', *, wire=None):
        directory = self.directories['a']
        message = mailbox.append_message(directory, 'PRIVATE MESSAGE', {
            'agent_id': self.directories[sender].name, 'name': 'old name', 'universe': str(self.root)}, delivery=mode)
        properties, facts = store.read(directory / 'properties.json'), store.read(directory / 'runtime.json')
        attempt = {'launch_id': facts['launch_id'], 'native_session_id': properties['native_session_id'],
                   'state': 'unknown', 'mode': mode}
        if wire:
            attempt['native_message_id'] = wire
        mailbox.update_message(directory, message['id'], submission_state='submitting', attempts=[attempt])
        row = {'message_id': wire or message['id'], 'mode': mode, 'since': store.now(), 'native_id': None}
        self.entries.append(row)
        return message, row

    def test_exact_queue_join_is_read_only_and_never_guesses_source_or_mode(self):
        """Only delivery identities proven for the current conversation may block a send, including retained queues."""
        directory = self.directories['a']
        message, first = self.queued(wire=str(uuid4()))
        _, steer = self.queued('c', 'steer')
        first['mode'], steer['mode'] = 'steer', 'follow-up'  # The harness cannot reclassify the original mode.
        self.entries.append({'message_id': 'foreign-client', 'mode': 'follow-up', 'text': 'PRIVATE TYPED INPUT'})
        before = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
        report, senders, unconfirmed = queued_prompts.for_send(self.root, directory.name)
        self.assertEqual(report.state, 'ok', report)
        self.assertEqual(report.coverage, 'complete')
        self.assertEqual([r.mode for r in report.entries], ['follow-up', 'steer'])
        self.assertEqual([r.message_id for r in report.entries], [first['message_id'], steer['message_id']])
        self.assertEqual(senders, {self.directories['b'].name})
        self.assertEqual(unconfirmed, {self.directories['b'].name})
        self.assertNotIn('PRIVATE', json.dumps(asdict(report)))
        self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}, before)
        self.assertFalse(self.sent)
        for change in ({'launch_id': str(uuid4())}, {'native_session_id': str(uuid4())}):
            with self.subTest(change=change):
                ledger = store.read(directory / 'inbox-state.json')
                old = ledger[message['id']]['attempts'][0]
                ledger[message['id']]['attempts'][0] = {**old, **change}
                store.write(directory / 'inbox-state.json', ledger)
                found, senders, unconfirmed = queued_prompts.for_send(self.root, directory.name)
                self.assertEqual([r.message_id for r in found.entries], [steer['message_id']])
                self.assertFalse(senders)
                ledger[message['id']]['attempts'][0] = old
                store.write(directory / 'inbox-state.json', ledger)
        self.entries[0]['since'] = None
        self.assertIsNone(queued_prompts.report(self.root, directory.name).entries[0].since)
        # Native queues may survive a frontend resume, but an old ID alone is not storage proof.
        properties_path = directory / 'properties.json'
        properties = store.read(properties_path)
        home = str(self.work / 'native-home')
        store.write(properties_path, {**properties, 'native_session_home': home})
        ledger_path = directory / 'inbox-state.json'
        original_ledger = store.read(ledger_path)
        old_launch = str(uuid4())
        cases = (
            ('attempt snapshot', 'attempt', {}, True),
            ('logical ID state snapshot', 'state', {}, True),
            ('ambiguous logical ID state snapshot', 'state retries', {}, False),
            ('missing snapshot', 'missing', {}, False),
            ('missing home', 'attempt', {'home': None}, False),
            ('other home', 'attempt', {'home': str(self.work / 'other-home')}, False),
            ('relative home', 'attempt', {'home': 'native-home'}, False),
            ('other workspace', 'attempt', {'workspace': str(self.work / 'elsewhere')}, False),
            ('other native ID', 'attempt', {'native_id': str(uuid4())}, False),
            ('other launch snapshot', 'attempt', {'launch_id': str(uuid4())}, False),
            ('other input snapshot', 'attempt', {'native_message_id': str(uuid4())}, False),
        )
        try:
            for label, source, changes, matches in cases:
                with self.subTest(retained=label):
                    ledger = json.loads(json.dumps(original_ledger))
                    attempt = ledger[message['id']]['attempts'][0]
                    attempt['launch_id'] = old_launch
                    wire = message['id'] if source.startswith('state') else first['message_id']
                    if source.startswith('state'):
                        attempt.pop('native_message_id')
                    snapshot = {'launch_id': old_launch, 'native_id': properties['native_session_id'],
                                'home': home, 'workspace': str(self.work), **changes}
                    if source == 'attempt':
                        snapshot.setdefault('native_message_id', wire)
                        attempt['delivery_context'] = snapshot
                    elif source.startswith('state'):
                        ledger[message['id']]['delivery_context'] = snapshot
                        if source == 'state retries':
                            ledger[message['id']]['attempts'].append(dict(attempt))
                    store.write(ledger_path, ledger)
                    self.entries[0] = {**first, 'message_id': wire}
                    result, senders, unconfirmed = queued_prompts.for_send(self.root, directory.name)
                    expected = [wire, steer['message_id']] if matches else [steer['message_id']]
                    self.assertEqual([entry.message_id for entry in result.entries], expected, result)
                    self.assertEqual(result.coverage, 'complete' if matches else 'unknown', result)
                    self.assertEqual(bool(senders), matches)
                    self.assertEqual(bool(unconfirmed), matches)
                    self.assertFalse(self.sent)
        finally:
            store.write(properties_path, properties)
            store.write(ledger_path, original_ledger)
            self.entries[0] = first

    def test_queued_follow_ups_refuse_only_the_matching_batch_recipients(self):
        """A blocked recipient must not silently drop another recipient's message or duplicate it on a forced retry."""
        self.queued()
        with patch.dict(os.environ, self.environment()):
            for targets, names in (('c,b', ['c', 'b']), ('b,c,b', ['b', 'c']),
                                   ('missing,c,b', ['missing', 'c', 'b'])):
                with self.subTest(targets=targets):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    before = len(self.reads), len(self.sent)
                    with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as exit:
                        send.cli_run(self.root, agent=targets, text='text batch')
                    self.assertEqual(exit.exception.code, 1)
                    self.assertIn('Sent to c; it reads this at its next pause.', stdout.getvalue())
                    self.assertIn('Your message to b is not delivered', stderr.getvalue())
                    self.assertEqual(stderr.getvalue().count('resend with --force'), 1)
                    self.assertEqual(len(self.reads), before[0] + 1)
                    self.assertEqual(len(self.sent), before[1] + 1)
                    result = send.cli_run(self.root, agent=targets, text='JSON batch', json=True)
                    self.assertFalse(result['ok'])
                    self.assertEqual(result['blocked_recipients'], ['b'])
                    self.assertEqual([row['agent'] for row in result.get('recipients', [])], names)
                    for row in result['recipients']:
                        self.assertEqual(row['ok'], row['agent'] == 'c')
                        self.assertEqual(row['saved'], row['agent'] == 'c')
                    self.assertEqual(len(self.sent), before[1] + 2)
                    self.assertFalse((self.directories['b'] / 'inbox.jsonl').exists())
            self.assertTrue((self.directories['c'] / 'inbox.jsonl').is_file())
            delivered = (self.directories['c'] / 'inbox.jsonl').read_bytes()
            self.assertTrue(send.run(self.root, agent='b', text='forced retry', force=True)['ok'])
            self.assertEqual((self.directories['c'] / 'inbox.jsonl').read_bytes(), delivered)
            # Several blocked recipients still produce one unsuccessful outcome per recipient, with no write.
            self.queued('c')
            before = {name: (self.directories[name] / 'inbox.jsonl').read_bytes() for name in ('b', 'c')}
            result = send.cli_run(self.root, agent='b,c', text='both blocked', json=True)
            self.assertEqual([row['agent'] for row in result.get('recipients', [])], ['b', 'c'])
            self.assertTrue(all(row['ok'] is False and row['saved'] is False for row in result['recipients']))
            self.assertEqual({name: (self.directories[name] / 'inbox.jsonl').read_bytes() for name in ('b', 'c')}, before)

    def test_send_checks_queued_follow_ups_and_preserves_exceptions(self):
        """Read-first refusal must save nothing for the blocked recipient while force, inbox-only and non-agent callers still send."""
        pending, row = self.queued()
        lines = []
        with patch.dict(os.environ, self.environment()):
            for targets in ('b',):
                with self.subTest(targets=targets):
                    outcome = send.run(self.root, agent=targets, text='outgoing', _present_error=lines.append)
                    self.assertFalse(outcome['ok'])
                    self.assertFalse(outcome['saved'])
                    self.assertEqual(outcome['blocked_recipients'], ['b'])
                    self.assertIn('--force', outcome['reason'])
                    self.assertIn('unread messages from b queued as follow-ups', outcome['reason'])
                    self.assertNotIn('mv2 inbox', outcome['reason'])
                    self.assertFalse(self.sent)
                    for name in ('b', 'c'):
                        self.assertFalse((self.directories[name] / 'inbox.jsonl').exists())
            props = store.read(self.directories['b'] / 'properties.json')
            store.write(self.directories['b'] / 'properties.json', {**props, 'name': 'b\x1b[2J'})
            with self.subTest('damaged name cannot inject terminal controls'):
                output = []
                blocked = send.run(self.root, agent=self.directories['b'].name, text='outgoing',
                                   _present_error=output.append)
                self.assertFalse(blocked['ok'])
                self.assertNotIn('\x1b', '\n'.join(output))
            store.write(self.directories['b'] / 'properties.json', {**props, 'name': 'renamed'})
            blocked = send.run(self.root, agent='renamed', text='outgoing')
            self.assertEqual(blocked.get('blocked_recipients'), ['renamed'])
            self.assertTrue(send.run(self.root, agent='renamed', text='outgoing', force=True)['ok'])
            before = len(self.reads)
            for options in ({'delivery': 'inbox-only'}, {'queue_only': True},
                            {'sender': {'plugin': 'fixture', 'name': 'plugin'}},
                            {'sender': {'name': 'user'}}):
                with self.subTest(options=options):
                    self.assertTrue(send.run(self.root, agent='renamed', text='outgoing', **options).get('ok', True))
                    self.assertEqual(len(self.reads), before)
            self.entries.clear()
            for state, coverage in (('ok', 'complete'), ('ok', 'unknown'), ('unavailable', 'unknown')):
                self.reply_state, self.coverage = state, coverage
                self.reason = 'Fixture queue cannot be read' if coverage == 'unknown' else None
                output = []
                outcome = send.run(self.root, agent='renamed', text='allowed', _present=output.append)
                self.assertTrue(outcome['ok'], outcome)
                self.assertEqual('queue_check_note' in outcome, coverage == 'unknown')
                self.assertEqual("couldn't check" in '\n'.join(output), coverage == 'unknown')
            self.reply_state, self.coverage, self.reason = 'ok', 'complete', None
            self.queued('b', 'steer')
            self.assertTrue(send.run(self.root, agent='renamed', text='steers do not block')['ok'])
            # Positive presence still blocks under incomplete coverage.
            self.entries.append(row)
            self.coverage, self.reason = 'unknown', 'Only part of the queue is visible'
            self.assertFalse(send.run(self.root, agent='renamed', text='not saved')['ok'])
            # The old inbox advice remains independent of the native queue.
            self.entries.clear()
            mailbox.append_message(self.directories['a'], 'manual reply', {'agent_id': self.directories['b'].name})
            output = []
            send.run(self.root, agent='renamed', text='allowed', _present=output.append)
            self.assertIn('Reminder: you have unread inbox messages from renamed. Read them with mv2 inbox.',
                          '\n'.join(output))
            # Unknown queue notes concern this recipient's unconfirmed follow-ups only.
            ledger_path = self.directories['a'] / 'inbox-state.json'
            ledger = store.read(ledger_path)
            cases = (
                ('unconfirmed', {}, {}, True),
                ('confirmed receipt', {'native_receipt': {'transcript_confirmed': True}}, {}, False),
                ('confirmed timestamp', {'transcript_confirmed_at': store.now()}, {}, False),
                ('damaged timestamp', {'transcript_confirmed_at': {'bad': True}}, {}, True),
                ('truthy is not proof', {'native_receipt': {'transcript_confirmed': 1}}, {}, True),
                ('only steer', {}, {'mode': 'steer'}, False),
                ('prior launch', {}, {'launch_id': str(uuid4())}, False),
                ('other conversation', {}, {'native_session_id': str(uuid4())}, False),
            )
            for label, changes, attempt_changes, expected_note in cases:
                with self.subTest(note=label):
                    altered = json.loads(json.dumps(ledger))
                    altered[pending['id']].update(changes)
                    altered[pending['id']]['attempts'][0].update(attempt_changes)
                    store.write(ledger_path, altered)
                    # A provider without the method must still consult the ledger.
                    with patch.object(self.adapter, 'queued_prompts', None):
                        result = send.run(self.root, agent='c,renamed', text='allowed')
                    self.assertNotIn('queue_check_note', result['recipients'][0], result)
                    self.assertEqual('queue_check_note' in result['recipients'][1], expected_note, result)
            # Confirmation of one attempt cannot hide another queued input from the same sender.
            altered = json.loads(json.dumps(ledger))
            old = altered[pending['id']]['attempts'][0]
            newer = {**old, 'native_message_id': str(uuid4())}
            altered[pending['id']].update(attempts=[old, newer], native_receipt={'transcript_confirmed': True})
            store.write(ledger_path, altered)
            with patch.object(self.adapter, 'queued_prompts', None):
                self.assertIn('queue_check_note', send.run(self.root, agent='renamed', text='allowed'))
                old['delivery_receipt'] = {'state': 'native_queued', 'value': {'transcript_confirmed': True}}
                store.write(ledger_path, altered)
                self.assertNotIn('queue_check_note', send.run(self.root, agent='renamed', text='allowed'))
                store.write(ledger_path, {})  # No submission in this launch, despite saved history.
                self.assertNotIn('queue_check_note', send.run(self.root, agent='renamed', text='allowed'))
            # Stable client IDs can recur, but another launch or conversation owns its own confirmation.
            for scope in ('launch_id', 'native_session_id'):
                for proof in ({'native_receipt': {'transcript_confirmed': True}},
                              {'transcript_confirmed_at': store.now()}):
                    with self.subTest(reused_id_scope=scope, proof=proof):
                        altered = json.loads(json.dumps(ledger))
                        state = altered[pending['id']]
                        current = state['attempts'][0]
                        state.update(attempts=[current, {**current, scope: str(uuid4())}], **proof)
                        store.write(ledger_path, altered)
                        with patch.object(self.adapter, 'queued_prompts', None):
                            result = send.run(self.root, agent='renamed', text='allowed')
                        self.assertTrue(result['ok'])
                        self.assertIn('queue_check_note', result)
            store.write(ledger_path, ledger)
            # A custom or not-yet-bound harness still has enough history to rule out a follow-up.
            properties_path = self.directories['a'] / 'properties.json'
            properties = store.read(properties_path)
            store.write(properties_path, {**properties, 'native_session_id': None})
            self.reads.clear()
            try:
                for history, expected_note in (({}, False), ([], True)):
                    with self.subTest(unbound_history=history):
                        store.write(ledger_path, history)
                        result = send.run(self.root, agent='c', text='allowed while unbound')
                        self.assertTrue(result['ok'], result)
                        self.assertEqual('queue_check_note' in result, expected_note, result)
                        self.assertFalse(self.reads)  # An unbound native queue must never be queried.
            finally:
                store.write(properties_path, properties)
                store.write(ledger_path, ledger)

    def test_force_advice_requires_a_complete_queue_and_matches_each_recipient(self):
        """Force advice must not mistake unreadable queues or another recipient's follow-ups for unnecessary force."""
        self.queued('b')
        self.queued('c', 'steer')
        properties = self.directories['b'] / 'properties.json'
        store.write(properties, {**store.read(properties), 'name': 'renamed'})
        with patch.dict(os.environ, self.environment()):
            output = []
            result = send.run(self.root, agent='renamed,c,c', text='forced batch', force=True, _present=output.append)
            self.assertTrue(result['ok'], result)
            self.assertEqual(len(result['recipients']), 2)
            self.assertEqual(len(self.reads), 1)
            self.assertEqual(len(self.sent), 2)
            self.assertNotIn('force_note', result['recipients'][0])
            self.assertIn('force_note', result['recipients'][1])
            note = result['recipients'][1]['force_note']
            self.assertIn('from c', note)
            self.assertIn('--force', note)
            self.assertNotIn('--force', output[0])
            self.assertIn(note, output[1])
            # Folder recovery addresses cannot hide a sender's stored identity from either queue check.
            previous = self.directories['b']
            recovered = previous.with_name('legacy-b-folder')
            entries = list(self.entries)
            previous.rename(recovered)
            self.directories['b'] = recovered
            try:
                result = send.run(self.root, agent='renamed', text='forced legacy', force=True, delivery='inbox-only')
                self.assertTrue(result['saved'], result)
                self.assertNotIn('force_note', result)
                before = len(self.sent)
                result = send.run(self.root, agent='renamed,c', text='blocked legacy')
                self.assertFalse(result['ok'], result)
                self.assertEqual(len(result.get('recipients', [])), 2, result)
                self.assertFalse(result['recipients'][0]['saved'])
                self.assertEqual(result['recipients'][0]['blocked_recipients'], ['renamed'])
                self.assertTrue(result['recipients'][1]['saved'])
                self.assertEqual(len(self.sent), before + 1)
                self.entries.clear()
                self.coverage, self.reason = 'unknown', 'Fixture queue is incomplete'
                result = send.run(self.root, agent='renamed', text='unknown legacy')
                self.assertIn('queue_check_note', result)
            finally:
                recovered.rename(previous)
                self.directories['b'] = previous
                self.coverage, self.reason = 'complete', None
                self.entries[:] = entries
            saved_properties = store.read(properties)
            store.write(properties, {key: value for key, value in saved_properties.items() if key != 'id'})
            try:
                result = send.run(self.root, agent='renamed', text='legacy without stored ID')
                self.assertFalse(result['ok'], result)
                self.assertFalse(result['saved'], result)
                self.assertEqual(result['blocked_recipients'], ['renamed'])
                result = send.run(self.root, agent='renamed', text='forced legacy', force=True, delivery='inbox-only')
                self.assertTrue(result['saved'], result)
                self.assertNotIn('force_note', result)
            finally:
                store.write(properties, saved_properties)
            for state, coverage in (('ok', 'complete'), ('ok', 'unknown'), ('unavailable', 'complete')):
                with self.subTest(state=state, coverage=coverage):
                    self.reply_state, self.coverage = state, coverage
                    self.entries.clear()
                    before = len(self.sent)
                    result = send.run(self.root, agent='renamed', text='forced', force=True, json=True)
                    self.assertTrue(result['ok'], result)
                    self.assertEqual(len(self.sent), before + 1)
                    self.assertEqual('force_note' in result, state == 'ok' and coverage == 'complete', result)
                    self.assertNotIn('queue_check_note', result)
            self.reply_state, self.coverage = 'ok', 'complete'
            # The flag can also be unnecessary on an inbox-only send, but it never checks a non-agent caller.
            for options in ({'delivery': 'inbox-only'}, {'queue_only': True}):
                with self.subTest(options=options):
                    result = send.run(self.root, agent='c', text='forced inbox', force=True, **options)
                    self.assertIn('force_note', result)
            before = len(self.reads)
            for sender in ({'name': 'user'}, {'plugin': 'fixture', 'name': 'plugin'}):
                with self.subTest(sender=sender):
                    result = send.run(self.root, agent='c', text='non-agent', force=True, sender=sender)
                    self.assertNotIn('force_note', result)
                    self.assertEqual(len(self.reads), before)

    def test_failed_slow_or_changed_queue_reads_are_unknown_without_mutation(self):
        """An advisory queue read cannot stall sends, trust stale binding or authorize a native mutation."""
        directory = self.directories['a']
        self.queued()
        original = self.adapter.queued_prompts
        for mutation in ('exception', 'duplicate', 'timestamp', 'generation', 'generation bool',
                         'generation float', 'act', 'special file'):
            with self.subTest(mutation=mutation):
                saved = (directory / 'runtime.json').read_bytes()
                def changed(session, executor):
                    result = original(session, executor)
                    if mutation == 'exception':
                        raise RuntimeError('PRIVATE ERROR')
                    if mutation == 'duplicate':
                        result.value['entries'] *= 2
                    if mutation == 'timestamp':
                        result.value['observed_at'] = '2026-11-10'
                    if mutation == 'generation':
                        agents.update_runtime(directory, session.launch_id, session_generation=2)
                    if mutation in ('generation bool', 'generation float'):
                        value = True if mutation == 'generation bool' else 1.0
                        agents.update_runtime(directory, session.launch_id, session_generation=value)
                    if mutation == 'act':
                        from multiverse.runtime import effects
                        effects.call(self.adapter, 'send', session, None, executor)
                    return result
                cursor = directory / 'inbox.cursor'
                os.mkfifo(cursor)  # Cursor damage is outside this observation.
                if mutation == 'special file':
                    ledger = directory / 'inbox-state.json'
                    old = ledger.read_bytes()
                    ledger.unlink()
                    os.mkfifo(ledger)
                try:
                    with patch.object(self.adapter, 'queued_prompts', side_effect=changed):
                        result = queued_prompts.report(self.root, directory.name)
                    self.assertEqual(result.coverage, 'unknown', result)
                    self.assertFalse(result.entries)
                    self.assertNotIn('PRIVATE', result.reason)
                    self.assertFalse(self.sent)
                finally:
                    cursor.unlink()
                    (directory / 'runtime.json').write_bytes(saved)
                    if mutation == 'special file':
                        ledger.unlink()
                        ledger.write_bytes(old)
        for stage in ('read', 'thread cleanup'):
            with self.subTest(slow=stage):
                release, entered = threading.Event(), threading.Event()
                workers = []
                local = threading.local()
                class Cleanup:
                    def __del__(self):
                        entered.set()
                        release.wait(5)
                def slow(*args):
                    workers.append(threading.current_thread())
                    if stage == 'read':
                        entered.set()
                        release.wait(5)
                    else:
                        local.cleanup = Cleanup()
                    return original(*args)
                try:
                    with patch.object(self.adapter, 'queued_prompts', side_effect=slow), \
                            patch.object(queued_prompts, 'BUDGET', .05):
                        start = time.monotonic()
                        result, _, unconfirmed = queued_prompts.for_send(self.root, directory.name)
                        self.assertTrue(entered.is_set())
                        self.assertLess(time.monotonic() - start, .5)
                        self.assertEqual(result.coverage, 'unknown')
                        self.assertEqual(unconfirmed, {self.directories['b'].name})
                        self.assertIn('longer', result.reason)
                        reads = len(self.reads)
                        self.assertIn('still running', queued_prompts.report(self.root, directory.name).reason)
                        self.assertEqual(len(self.reads), reads)
                finally:
                    release.set()
                    for worker in workers:
                        worker.join(5)
                        self.assertFalse(worker.is_alive())
                self.assertEqual(queued_prompts.report(self.root, directory.name).coverage, 'complete')

    def test_focus_reads_its_target_queue_and_sees_a_person_s_unconfirmed_follow_up(self):
        """Focus reads its target's own queue and flags a person's unconfirmed follow-up; a break gives wrong advice."""
        from types import SimpleNamespace
        from multiverse.tools import focus as focus_command
        from multiverse.universe import focus, mailbox
        directory = self.directories['a']
        properties, facts = store.read(directory / 'properties.json'), store.read(directory / 'runtime.json')
        for kind in ('user', 'plugin'):
            with self.subTest(sender=kind):
                message = mailbox.append_message(directory, 'answer', {'name': kind, 'agent_id': None}, 'follow-up')
                mailbox.update_message(directory, message['id'], submission_state='accepted', attempts=[{
                    'launch_id': facts['launch_id'], 'native_session_id': properties['native_session_id'],
                    'state': 'native_queued', 'mode': 'follow-up'}])
                self.entries[:] = [{'message_id': message['id']}]
                self.reply_state = 'ok'
                self.assertEqual(focus_command.cli_run(self.root, agent='a', as_user=True, json=True)['queued_follow_ups'], 1)
                focus.end(directory)
                self.reply_state, self.reason = 'unavailable', 'Fixture queue unavailable'
                note = focus_command.cli_run(self.root, agent='a', as_user=True, json=True)['queue_note']
                self.assertTrue(note and note.startswith("mv2 couldn't check"), note)
                focus.end(directory)
                mailbox.update_message(directory, message['id'], transcript_confirmed_at=store.now())
        # An agent focusing itself with another universe selected: the focus and the read are both its own.
        self.entries.clear()
        self.reply_state = 'ok'
        self.queued()
        other = self.work / 'other-universe'
        store.write(other / 'universe.json', {'schema': 1, 'id': store.uid(), 'name': 'other', 'workspace': str(self.work)})
        (other / 'state/agents').mkdir(parents=True)
        with patch.object(focus_command, 'caller', return_value=SimpleNamespace(directory=directory)):
            result = focus_command.cli_run(other, until_unfocus=True, json=True)
        self.assertIsNotNone(focus.current(directory))
        self.assertEqual(result['queued_follow_ups'], 1, result)

    def test_an_agents_own_inbox_and_held_say_when_follow_ups_are_queued(self):
        """An agent waiting in mv2 inbox or held for a queued follow-up is told to end its turn, only when mv2 knows and
        only about itself; a break is silent, or holds the inbox lock for the whole queue read."""
        from multiverse.tools import held, inbox
        from multiverse.universe import focus
        directory, other = self.directories['a'], self.directories['b']
        (directory / '.launch.lock').touch()
        read, held_locks = self.adapter.queued_prompts, []
        def unlocked(session, executor):
            for name in ('.launch.lock', '.inbox.lock', '.focus.lock'):
                try:
                    with store.lock(directory / name, blocking=False):
                        pass
                except BlockingIOError:
                    held_locks.append(name)
            return read(session, executor)
        self.adapter.queued_prompts = unlocked
        store.write(directory / 'focus-last.json', {'id': 'f', 'since': store.now(), 'held': 0, 'report': None})
        commands = {'inbox': lambda **options: inbox.cli_run(self.root, agent=directory.name, **options),
                    'held': lambda **options: held.cli_run(self.root, **options)}

        def output(command, *, person=False, **options):
            text = io.StringIO()
            with patch.dict(os.environ, {} if person else self.environment()), redirect_stdout(text):
                commands[command](**options)
            return text.getvalue()

        def note(command):
            return (f'You have follow-up messages queued for you. They are not shown in mv2 {command}. '
                    'End your current turn to receive them.')
        def add(sender, mode='follow-up'):
            message = mailbox.append_message(directory, 'queued', sender, delivery=mode)
            properties, facts = store.read(directory / 'properties.json'), store.read(directory / 'runtime.json')
            mailbox.update_message(directory, message['id'], submission_state='accepted', attempts=[{
                'launch_id': facts['launch_id'], 'native_session_id': properties['native_session_id'],
                'state': 'native_queued', 'mode': mode}])
            return {'message_id': message['id']}
        agent = {'agent_id': other.name, 'name': 'b', 'universe': str(self.root)}
        rows = [add(agent), add({'name': 'user', 'agent_id': None}), add({'name': 'plugin x', 'plugin': 'x', 'agent_id': None})]
        steer, typed = add(agent, 'steer'), {'message_id': 'typed in the terminal'}
        cases = [('agent', [rows[0]], 'complete', 'ok', True), ('person', [rows[1]], 'complete', 'ok', True),
                 ('plugin', [rows[2]], 'complete', 'ok', True), ('part known', [rows[0]], 'unknown', 'ok', True),
                 ('steer and typed', [steer, typed], 'complete', 'ok', False), ('none', [], 'complete', 'ok', False),
                 ('unknown', [], 'unknown', 'ok', False), ('unavailable', [rows[0]], 'complete', 'unavailable', False)]
        for label, entries, coverage, state, expected in cases:
            self.entries[:], self.coverage, self.reason, self.reply_state = entries, coverage, 'fixture', state
            for command in commands:
                with self.subTest(label, command=command):
                    self.assertEqual(output(command).endswith('\n\n' + note(command) + '\n'), expected)
                    value = json.loads(output(command, json=True))
                    self.assertEqual(value.get('queue_note'), note(command) if expected else None)
                    self.assertEqual('queue_note' in value, expected)
        self.entries[:], self.coverage, self.reply_state = [rows[0]], 'complete', 'ok'
        for options in ({'peek': True}, {'all_messages': True}, {'all_messages': True, 'json': True}):
            with self.subTest(options=options):
                self.assertIn(note('inbox'), output('inbox', **options))
        # A peek, and output that fails, leave the message unread; the note never marks it.
        mailbox.append_message(directory, 'hello', agent, delivery='inbox-only')
        self.assertIn('hello', output('inbox', peek=True))
        # A message --wait gets is shown without the check, which would show it later; only a timeout makes it, once.
        self.reads.clear()
        text = output('inbox', wait=True, timeout='5s')
        self.assertIn('hello', text)
        self.assertNotIn('follow-up messages queued', text)
        self.assertEqual(self.reads, [])
        out = io.StringIO()
        with patch.dict(os.environ, self.environment()), redirect_stdout(out), self.assertRaises(SystemExit):
            commands['inbox'](wait=True, timeout='0.1s', json=True)
        self.assertEqual(json.loads(out.getvalue())['queue_note'], note('inbox'))
        self.assertEqual(len(self.reads), 1)
        self.assertEqual(held_locks, [])
        # Nobody else's reading, and no program that calls run itself, checks the queue.
        self.reads.clear()
        self.assertNotIn('follow-up messages queued', output('inbox', person=True))
        with patch.dict(os.environ, self.environment()):
            self.assertNotIn('queue_note', inbox.run(self.root, agent=directory.name))
            self.assertNotIn('queue_note', inbox.run(self.root, agent=directory.name, wait=True, timeout='0.1s'))
            self.assertNotIn('queue_note', held.run(self.root))
            focus.start(directory)
            with self.assertRaisesRegex(ValueError, 'You are focused'):
                commands['held']()
            focus.end(directory)
        self.assertEqual(self.reads, [])
        # A failed or slow check says nothing, and the messages are still read.
        release, answered = threading.Event(), threading.Event()
        def slow(session, executor):
            release.wait(30)
            answered.set()
            return read(session, executor)
        for failure in (patch.object(queued_prompts, 'for_send', side_effect=RuntimeError('broken')),
                        patch.object(queued_prompts, 'BUDGET', .3)):
            mailbox.append_message(directory, 'still read', agent, delivery='inbox-only')
            self.adapter.queued_prompts = slow
            with failure:
                text = output('inbox')
            self.assertIn('still read', text)
            self.assertNotIn('follow-up messages queued', text)
        release.set()
        self.assertTrue(answered.wait(10))  # the slow read was really made, and ends before its folder goes
        for worker in [thread for thread in threading.enumerate() if thread.name == 'mv2-queued-prompts']:
            worker.join(10)
            self.assertFalse(worker.is_alive())
