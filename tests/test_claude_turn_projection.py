"""The compact Claude turn reader must make the same claims as public history."""

import fcntl
import json
import time
from collections import Counter
from unittest.mock import patch
from uuid import uuid4

from multiverse import harnesses
from multiverse.harnesses.claude import transcripts as claude
from multiverse.harnesses.types import TurnEnded, TurnJoined, TurnStarted, TurnsStored
from multiverse.plugins import events, host
from multiverse.plugins.testing import ClaudeRows
from multiverse.runtime import prompt_events, transcripts, turn_events
from multiverse.store import lock, read, write
from multiverse.tools import runtime_update
from multiverse.universe import agents, mailbox
from test_multiverse import BaseTest


class ClaudeTurnProjectionTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.native, self.launch, name = (str(uuid4()) for _ in range(3))
        self.agent = self.root / 'state' / 'agents' / name
        self.home = self.work / 'claude'
        project = self.home / 'projects' / claude.project_key(str(self.work))
        project.mkdir(parents=True)
        self.path = project / f'{self.native}.jsonl'
        write(self.agent / 'properties.json', {'id': name, 'name': 'turn-test', 'harness': 'claude',
              'workspace': str(self.work), 'native_session_id': self.native, 'native_session_home': str(self.home)})
        write(self.agent / 'runtime.json', {'launch_id': self.launch, 'state': 'running', 'status': 'idle'})
        self.adapter = harnesses.load(self.root, 'claude')
        _, self.session, _ = transcripts.transcript_snapshot(self.root, self.agent)
        claude._transcripts.clear()
        self.addCleanup(claude._transcripts.clear)

    def append(self, *rows):
        with self.path.open('a') as stream:
            for row in rows:
                stream.write(json.dumps({**row, 'sessionId': self.native}) + '\n')

    def check_projection(self, expected):
        page = transcripts.rows(self.root, self.agent, bodies=False)
        by_ref = {row.ref: row for row in page.rows}
        turns = {turn.id: turn for turn in transcripts.turns(self.root, self.agent).turns}
        with patch.object(transcripts, '_load', side_effect=AssertionError('Cold view used for indexed evidence')):
            actual = transcripts.turn_references(self.root, self.agent, self.launch, self.native, 0,
                                                 tuple(expected), storage=self.session,
                                                 deadline=time.monotonic() + 5)
        for edge, item in zip(expected, actual, strict=True):
            row = by_ref[edge.ref]
            turn = turns[row.turn]
            self.assertEqual(item, transcripts.TurnReference(turn=turn.id, ref=row.cursor,
                                                           generation=page.generation, kind=turn.kind))

    def capture(self):
        published = []

        def journal(_, row):
            published.append((row['kind'], row['data']))
            return 'unsubscribed'

        return published, journal

    def report(self, native, *edges):
        prompt_events.stage_turns(self.root, self.agent, self.launch, native, edges)
        prompt_events.publish(self.agent, resolve_turns=True)

    def stored_attempt(self, mode):
        message = mailbox.append_message(self.agent, 'Saved input', {'name': 'user'}, delivery=mode)['id']
        wire = str(uuid4())
        attempt = {'mode': mode, 'state': 'native_queued', 'agent_id': self.agent.name,
                   'launch_id': self.launch, 'native_session_id': self.native, 'native_message_id': wire,
                   'delivery_context': {'launch_id': self.launch, 'native_id': self.native,
                                        'home': str(self.home), 'workspace': str(self.work),
                                        'native_message_id': wire}}
        mailbox.update_message(self.agent, message, submission_state='accepted', attempts=[attempt])
        return wire, message

    def assert_reader_turn_events(self, published, messages=None):
        """Every reader turn starts once, every finished one ends, with the exact saved message."""
        messages = messages or {}
        turns = [turn for turn in transcripts.turns(self.root, self.agent).turns if turn.kind != 'preamble']
        starts = [data for kind, data in published if kind == 'turn.started']
        ends = Counter(data['turn'] for kind, data in published if kind == 'turn.ended' and data['turn'] is not None)
        self.assertEqual([data['turn'] for data in starts], [turn.id for turn in turns])
        self.assertTrue(all(ends[turn.id] == 1 for turn in turns if turn.finished))
        self.assertLessEqual(max(ends.values(), default=0), 1, ends)
        self.assertEqual([data['message'] for data in starts], [messages.get(turn.id) for turn in turns])

    def slow_snapshot(self, seconds):
        real = transcripts._snapshot
        calls = []

        def slow(*args, **kwargs):
            if not calls:
                calls.append(1)
                time.sleep(seconds)
            return real(*args, **kwargs)
        return patch.object(transcripts, '_snapshot', side_effect=slow)

    def test_stored_report_requests_host_upgrade_only_after_admission(self):
        """An older worker cannot decode stored reports, and restart requests must stay outside the runtime lock."""
        ref = str(uuid4())
        stored = TurnsStored(through=ref, starting=True)
        explicit = TurnStarted(turn=ref, ref=ref, kind='prompt', source='person')

        def unlocked(root):
            self.assertEqual(root, self.root)
            with lock(self.agent / '.runtime.lock', create_parent=False, blocking=False):
                rows = read(self.agent / 'prompts/journal/events.json')['pending']
                self.assertIn('stored', [row['data'].get('edge', {}).get('type') for row in rows])

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(host, 'ask_older_host', side_effect=unlocked) as request:
            agents.mutate_runtime(self.agent, self.launch, lambda _: {'status': 'working'})
            agents.mutate_runtime(self.agent, self.launch, lambda _: None,
                                  turn_batch=(self.root, self.native, (explicit,)))
            agents.mutate_runtime(self.agent, self.launch, lambda _: None,
                                  turn_batch=(self.root, str(uuid4()), (stored,)))
            request.assert_not_called()
            agents.mutate_runtime(self.agent, self.launch, lambda _: None,
                                  turn_batch=(self.root, self.native, (stored,)))
            request.assert_called_once_with(self.root)

    def test_warm_stored_projection_retries_busy_conversation_ownership(self):
        """A momentarily busy ownership lock should not send a proved index range to the cold worker."""
        fixture = ClaudeRows()
        opener = fixture.prompt('Already stored')
        self.append(opener)
        page = transcripts.rows(self.root, self.agent, bodies=False)
        self.assertTrue(list((self.agent / claude.ROW_STORE).glob('*.idx')))
        published, journal = self.capture()
        snapshot = transcripts._snapshot
        busy = []

        with (self.root / 'state' / '.sessions.lock').open('a') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def contention(*args, **kwargs):
                try:
                    return snapshot(*args, **kwargs)
                except transcripts.Retry as error:
                    busy.append(str(error))
                    fcntl.flock(held, fcntl.LOCK_UN)
                    raise

            with patch.object(events, 'subscribers', return_value=['fixture']), \
                    patch.object(prompt_events, '_journal_event', side_effect=journal), \
                    patch.object(transcripts, '_snapshot', side_effect=contention):
                prompt_events.stage_turns(self.root, self.agent, self.launch, self.native,
                                          (TurnsStored(through=opener['uuid'], starting=True),))
                prompt_events.publish(self.agent, resolve_turns=True, indexed_only=True)

        self.assertEqual(busy, ['Native conversation ownership is updating; retry shortly'])
        self.assertEqual([(kind, data['turn'], data['ref'], data['resolved']) for kind, data in published],
                         [('turn.started', opener['uuid'], page.rows[0].cursor, True)])

    def test_a_cold_read_slower_than_half_a_second_resolves_like_an_explicit_start(self):
        """The explicit path gives a cold read 60 s and waits 0.5 s only for unstored rows."""
        results = {}
        for name in ('explicit', 'stored'):
            self.path.unlink(missing_ok=True)
            (self.agent / 'prompts' / 'journal' / 'events.json').unlink(missing_ok=True)
            fixture = ClaudeRows()
            opening = fixture.prompt('Start', source='composer')
            self.append(opening)
            published, journal = self.capture()
            edge = (TurnStarted(turn=opening['uuid'], ref=opening['uuid'], kind='prompt', source='person')
                    if name == 'explicit' else TurnsStored(through=opening['uuid'], starting=True))
            with patch.object(events, 'subscribers', return_value=['fixture']), \
                    patch.object(prompt_events, '_journal_event', side_effect=journal), self.slow_snapshot(.7):
                self.report(self.native, edge)
            results[name] = [(kind, data['turn'] == opening['uuid'], data['resolved']) for kind, data in published]
        self.assertEqual(results, {'explicit': [('turn.started', True, True)],
                                   'stored': [('turn.started', True, True)]})

    def test_a_switch_names_an_interrupted_turn_interrupted(self):
        """An Esc's row ends the turn; the switch-time derivation must not call it finished."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Start', source='composer')
        self.append(opening)
        published, journal = self.capture()
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnsStored(through=opening['uuid'], starting=True))
            self.append(fixture.response('Partial'), fixture.interrupted())
            agents.rebind_session(self.root, self.agent.name, self.native, str(uuid4()), 'detected', self.launch)
            prompt_events.publish(self.agent, resolve_turns=True)
        ends = [(data['turn'], data['state']) for kind, data in published if kind == 'turn.ended']
        self.assertEqual(ends, [(opening['uuid'], 'interrupted')])

    def test_a_switch_does_not_end_an_ended_turn_again(self):
        """An ending reported at the reply, with turn_duration stored after it, ends the turn once."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Start', source='composer')
        self.append(opening)
        published, journal = self.capture()
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnsStored(through=opening['uuid'], starting=True))
            reply = fixture.response('Reply')
            self.append(reply)
            self.report(self.native, TurnsStored(through=reply['uuid'], ending='finished'))
            self.append(fixture.turn_end())
            agents.rebind_session(self.root, self.agent.name, self.native, str(uuid4()), 'detected', self.launch)
            prompt_events.publish(self.agent, resolve_turns=True)
        ends = [(data['turn'], data['state']) for kind, data in published if kind == 'turn.ended']
        self.assertEqual(ends, [(opening['uuid'], 'finished')])

    def test_several_pending_reports_and_the_status_behind_them(self):
        """A burst of stored reports drains in one pass before the status behind it."""
        fixture = ClaudeRows()
        first = fixture.prompt('First', source='composer')
        reply = fixture.response('Reply')
        end = fixture.turn_end()
        second = fixture.prompt('Second', source='composer')
        self.append(*fixture.rows)
        published, journal = self.capture()
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native,
                                      (TurnsStored(through=first['uuid'], starting=True),))
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native,
                                      (TurnsStored(through=end['uuid'], ending='finished'),))
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native,
                                      (TurnsStored(through=second['uuid'], starting=True),))
            prompt_events.publish_ordered(self.agent, 'agent.status', self.launch, {'from': 'idle', 'to': 'working'})
            passes = 0
            while passes < 10:
                before = len(published)
                prompt_events.publish(self.agent, resolve_turns=True)
                passes += 1
                if len(published) == before:
                    break
        self.assertEqual(passes - 1, 1)
        self.assertEqual([kind for kind, _ in published],
                         ['turn.started', 'turn.ended', 'turn.started', 'agent.status'])

    def test_binding_contention_does_not_use_the_missing_row_budget(self):
        """An unreadable binding cannot prove that a stored join's row is still missing."""
        fixture = ClaudeRows()
        first = fixture.prompt('Running')
        join = fixture.steer('Already stored')
        self.append(*fixture.rows)
        published, journal = self.capture()
        read_rows = transcripts.stored_turn_rows
        ready = None

        def briefly_busy(*args, **kwargs):
            nonlocal ready
            if ready is None:
                ready = time.monotonic() + .15
            if time.monotonic() < ready:
                raise transcripts.Retry()
            return read_rows(*args, **kwargs)

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnsStored(through=first['uuid'], starting=True))
            with patch.object(prompt_events, '_TURN_ROW_WAIT', .05), \
                    patch.object(transcripts, 'stored_turn_rows', side_effect=briefly_busy):
                self.report(self.native, TurnsStored(through=join['uuid'], since=first['uuid']))

        self.assertEqual([kind for kind, _ in published], ['turn.started', 'turn.joined'])
        self.assertTrue(published[-1][1]['resolved'])

    def test_spilled_stored_ranges_still_derive_their_joins(self):
        """Spill must preserve inputs whose event kinds are only known after grouping."""
        fixture = ClaudeRows()
        first = fixture.prompt('Running')
        joins = [fixture.steer(f'Steer {i}') for i in range(10)]
        end = fixture.turn_end()
        self.append(*fixture.rows)
        published, journal = self.capture()

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal), \
                patch.object(prompt_events, '_TURN_WORK_LIMIT', 6):
            self.report(self.native, TurnsStored(through=first['uuid'], starting=True))
            after, burst = first['uuid'], []
            for row in (*joins, end):
                burst.append(TurnsStored(through=row['uuid'], since=after,
                                         ending='finished' if row is end else None))
                after = row['uuid']
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, tuple(burst))
            pending = self.agent / 'prompts' / 'journal'
            self.assertTrue(list(pending.glob('overflow-*.json')))
            prompt_events.publish_ordered(self.agent, 'agent.status', self.launch, {'from': 'working', 'to': 'idle'})
            for _ in range(len(burst)):
                prompt_events.publish(self.agent, resolve_turns=True)

        self.assertEqual([kind for kind, _ in published],
                         ['turn.started', *(['turn.joined'] * len(joins)), 'turn.ended', 'agent.status'])
        page = transcripts.rows(self.root, self.agent, bodies=False)
        cursors = {row.ref: row.cursor for row in page.rows}
        self.assertEqual([data['ref'] for kind, data in published if kind == 'turn.joined'],
                         [cursors[row['uuid']] for row in joins])
        self.assertFalse(list(pending.glob('overflow-*.json')))

    def test_an_ending_whose_last_row_belongs_to_a_command(self):
        """An interleaved command output cannot hide a prompt's last proved row."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Start', source='composer')
        self.append(opening)
        published, journal = self.capture()
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnsStored(through=opening['uuid'], starting=True))
            reply = fixture.response('Reply')
            command = fixture.add('system', subtype='local_command', content='<command-name>/context</command-name>')
            output = fixture.add('system', subtype='local_command',
                                 content='<local-command-stdout>Context</local-command-stdout>')
            self.append(reply, command, output)
            self.report(self.native, TurnsStored(through=output['uuid'], ending='finished'))
        got = [(kind, data['turn'], data.get('state'), data['resolved']) for kind, data in published]
        self.assertEqual(got[-1], ('turn.ended', opening['uuid'], 'finished', True))
        page = transcripts.rows(self.root, self.agent, bodies=False)
        self.assertEqual(published[-1][1]['ref'], next(row.cursor for row in page.rows if row.ref == reply['uuid']))

    def test_attribution_keeps_its_own_budget_after_a_slow_read(self):
        """A delivered input keeps its message when the read used most of the bound and the inbox is briefly busy."""
        fixture = ClaudeRows()
        row = fixture.prompt('Queued input', source='plugin')
        self.append(row)
        message = mailbox.append_message(self.agent, 'Queued input', {'name': 'user'}, delivery='follow-up')['id']
        wire = str(uuid4())
        attempt = {'mode': 'follow-up', 'state': 'native_queued', 'agent_id': self.agent.name,
                   'launch_id': self.launch, 'native_session_id': self.native, 'native_message_id': wire,
                   'delivery_context': {'launch_id': self.launch, 'native_id': self.native, 'home': str(self.home),
                                        'workspace': str(self.work), 'native_message_id': wire}}
        mailbox.update_message(self.agent, message, submission_state='accepted', attempts=[attempt])
        real = mailbox.delivery_observation_snapshot
        busy = []

        def snapshot(directory, *, growing=False):
            if len(busy) < 10:
                busy.append(1)
                raise BlockingIOError
            return real(directory, growing=growing)

        published, journal = self.capture()
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal), self.slow_snapshot(.45), \
                patch.object(mailbox, 'delivery_observation_snapshot', side_effect=snapshot):
            self.report(self.native, TurnsStored(through=row['uuid'], attempts={row['uuid']: wire}, starting=True))
        got = [(data['source'], data['message']) for kind, data in published if kind == 'turn.started']
        self.assertEqual(got, [('mv2', message)])


    def test_index_preserves_public_membership_across_overlapping_command_and_prompt(self):
        """Stored order alone could wrongly associate a later prompt reply with an intervening command."""
        fixture = ClaudeRows()
        first = fixture.prompt('First')['uuid']
        command = fixture.command('/context', output='Report')['uuid']
        output = fixture.rows[-1]['uuid']
        join = fixture.steer('A steer')['uuid']
        fixture.response('Still part of the prompt')
        end = fixture.turn_end()['uuid']
        second = fixture.prompt('Second')['uuid']
        self.append(*fixture.rows)
        finish = TurnEnded(turn=first, ref=end, kind='prompt', state='finished')
        self.check_projection((
            TurnStarted(turn=first, ref=first, source='person', kind='prompt'),
            TurnJoined(turn=first, ref=join, source='person'),
            TurnEnded(turn=command, ref=output, kind='command', state='finished'),
            finish,
        ))
        wrong = TurnEnded(turn=first, ref=second, kind='prompt', state='finished')
        self.assertIsNone(self.adapter.turn_cursor_projection(self.session, (wrong,)))

    def test_stored_call_start_reads_prompts_queued_together_as_one_turn(self):
        """Prompts stored together before any answer went to Claude in one request: one turn, the later ones joined.
        Read as turns of their own, all but the last would end with no reply."""
        fixture = ClaudeRows()
        first, second, third = [fixture.prompt(text)['uuid'] for text in ('First', 'Second', 'Third')]
        self.append(*fixture.rows)
        published = []

        def journal(_, row):
            published.append((row['kind'], row['data']))
            return 'unsubscribed'

        start = TurnsStored(through=third, starting=True)
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (start,))
            prompt_events.publish(self.agent, resolve_turns=True)
            reply = fixture.response('Reply')
            end = fixture.turn_end()
            self.append(reply, end)
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native,
                                      (TurnsStored(through=end['uuid'], ending='finished'),))
            prompt_events.publish(self.agent, resolve_turns=True)

        self.assertEqual([(kind, data['turn'], data['resolved'], data.get('state')) for kind, data in published],
                         [('turn.started', first, True, None), ('turn.joined', first, True, None),
                          ('turn.joined', first, True, None), ('turn.ended', first, True, 'finished')])

    def test_stored_batch_events_match_reader_turns_and_receipts(self):
        """A batch can mix typed and delivered prompts without merging their public turns or message IDs."""
        for origins in (('plugin', 'plugin'), ('plugin', 'plugin', 'plugin'),
                        ('plugin', 'composer', 'plugin')):
            with self.subTest(origins=origins):
                self.path.unlink(missing_ok=True)
                (self.agent / 'prompts' / 'journal' / 'events.json').unlink(missing_ok=True)
                fixture = ClaudeRows()
                attempts, messages = {}, {}
                for origin in origins:
                    row = fixture.prompt('Queued input', source=origin)
                    if origin == 'plugin':
                        message = mailbox.append_message(self.agent, 'Queued input', {'name': 'user'},
                                                         delivery='follow-up')['id']
                        wire = str(uuid4())
                        attempt = {'mode': 'follow-up', 'state': 'native_queued', 'agent_id': self.agent.name,
                                   'launch_id': self.launch, 'native_session_id': self.native,
                                   'native_message_id': wire,
                                   'delivery_context': {'launch_id': self.launch, 'native_id': self.native,
                                                        'home': str(self.home), 'workspace': str(self.work),
                                                        'native_message_id': wire}}
                        mailbox.update_message(self.agent, message, submission_state='accepted', attempts=[attempt])
                        attempts[row['uuid']], messages[row['uuid']] = wire, message
                last = fixture.rows[-1]['uuid']
                self.append(*fixture.rows)
                published = []

                def journal(_, row):
                    published.append((row['kind'], row['data']))
                    return 'unsubscribed'

                with patch.object(events, 'subscribers', return_value=['fixture']), \
                        patch.object(prompt_events, '_journal_event', side_effect=journal):
                    edge = TurnsStored(through=last, attempts=attempts, starting=True)
                    prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (edge,))
                    prompt_events.publish(self.agent, resolve_turns=True)
                    reply, end = fixture.response('Last prompt gets the reply'), fixture.turn_end()
                    self.append(reply, end)
                    prompt_events.stage_turns(self.root, self.agent, self.launch, self.native,
                                              (TurnsStored(through=end['uuid'], since=last, ending='finished'),))
                    prompt_events.publish(self.agent, resolve_turns=True)

                turns = [turn for turn in transcripts.turns(self.root, self.agent).turns if turn.kind != 'preamble']
                starts = [data for kind, data in published if kind == 'turn.started']
                ends = [data for kind, data in published if kind == 'turn.ended']
                self.assertEqual([data['turn'] for data in starts], [turn.id for turn in turns])
                self.assertEqual([data['turn'] for data in ends], [turn.id for turn in turns if turn.finished])
                self.assert_reader_turn_events(published, messages)
                self.assertEqual([data['source'] for data in starts], ['mv2' if turn.id in messages else 'person'
                                                                     for turn in turns])

    def test_stored_steer_joins_before_a_queued_followup_opens(self):
        """The issue #47 control keeps a steer in its running turn and the next input's own message."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Running')
        call = fixture.response(tool=('read', 'Read', {}))
        self.append(opening, call)
        steer_wire, steer_id = self.stored_attempt('steer')
        followup_wire, followup_id = self.stored_attempt('follow-up')
        published, journal = self.capture()

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnsStored(through=call['uuid'], starting=True))
            result = fixture.tool_result('read', 'Result')
            steer = fixture.steer('During the call')
            # The delivered attachment can have an unmarked echo under the running prompt ID.
            echo = fixture.add('user', message={'role': 'user', 'content': 'During the call'})
            self.append(result, steer, echo)
            self.report(self.native, TurnsStored(through=echo['uuid'], since=call['uuid'],
                                                 attempts={steer['uuid']: steer_wire}))
            reply, end = fixture.response('Reply'), fixture.turn_end()
            self.append(reply, end)
            self.report(self.native, TurnsStored(through=end['uuid'], since=echo['uuid'], ending='finished'))
            following = fixture.prompt('Queued for the next call', source='plugin')
            self.append(following)
            self.report(self.native, TurnsStored(through=following['uuid'], since=end['uuid'], starting=True,
                                                 attempts={following['uuid']: followup_wire}))

        self.assertEqual([(kind, data['turn']) for kind, data in published],
                         [('turn.started', opening['uuid']), ('turn.joined', opening['uuid']),
                          ('turn.ended', opening['uuid']), ('turn.started', following['uuid'])])
        page = transcripts.rows(self.root, self.agent, bodies=False)
        self.assertEqual((published[1][1]['message'], published[1][1]['ref']),
                         (steer_id, next(row.cursor for row in page.rows if row.ref == steer['uuid'])))
        self.assert_reader_turn_events(published, {following['uuid']: followup_id})

    def test_prompts_claude_answers_in_one_turn_start_it_once_and_join_it(self):
        """Claude answers prompts queued together in one turn (2.1.358), as it does a batch of task notices: one start,
        a join with its own message for each later prompt, one end. Only a shared turnPosition and the link tell them
        from prompts Claude answers one by one, and read wrong the first turn holds a prompt with no reply."""
        fixture = ClaudeRows()
        first = fixture.prompt('Say ALPHA')
        reminder = fixture.add('attachment', attachment={'type': 'total_tokens_reminder'})
        first['turnPosition'] = {'promptIndex': 4, 'turnIndex': 5}
        self.append(first, reminder)
        wire, message = self.stored_attempt('follow-up')
        published, journal = self.capture()

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnsStored(through=reminder['uuid'], starting=True))
            # The second report proves its row as an append, from the label state saved past the reminder.
            second = fixture.prompt('Then BETA', source='plugin')
            second['turnPosition'] = {'promptIndex': 4, 'turnIndex': 5}
            self.append(second)
            self.report(self.native, TurnsStored(through=second['uuid'], since=reminder['uuid'],
                                                 attempts={second['uuid']: wire}))
            reply, end = fixture.response('ALPHA BETA'), fixture.turn_end()
            self.append(reply, end)
            self.report(self.native, TurnsStored(through=end['uuid'], since=second['uuid'], ending='finished'))

        self.assertEqual([(kind, data['turn']) for kind, data in published],
                         [('turn.started', first['uuid']), ('turn.joined', first['uuid']), ('turn.ended', first['uuid'])])
        page = transcripts.rows(self.root, self.agent, bodies=False)
        joined = published[1][1]
        self.assertEqual((joined['message'], joined['source'], joined['ref']),
                         (message, 'mv2', next(row.cursor for row in page.rows if row.ref == second['uuid'])))
        self.assert_reader_turn_events(published)

    def test_a_firing_a_boundary_keeps_starts_no_turn(self):
        """The rows a boundary keeps, written after it (Claude's fork, mv2's writer), are copies: read as a firing, a kept
        firing's prompt starts a turn with nothing in it. The kept list comes from the state saved past the fire row."""
        fixture = ClaudeRows()
        first = fixture.prompt('Set a schedule')
        reply, end = fixture.response('Done'), fixture.turn_end()
        boundary = fixture.add('system', subtype='compact_boundary', parentUuid=None, logicalParentUuid=end['uuid'])
        command = fixture.add('user', message={'role': 'user', 'content': '<command-message>loop</command-message>'})
        fired = fixture.add('system', subtype='scheduled_task_fire', content='Running scheduled task')
        kept = fixture.add('user', isMeta=True, message={'role': 'user', 'content': 'Look at the build'})
        boundary['compactMetadata'] = {'preservedMessages': {'uuids': [command['uuid'], kept['uuid']]}}
        self.append(first, reply, end)
        published, journal = self.capture()
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal), patch.object(claude, 'ROW_SAVE_INTERVAL', 0):
            self.report(self.native, TurnsStored(through=first['uuid'], starting=True))
            self.report(self.native, TurnsStored(through=end['uuid'], since=first['uuid'], ending='finished'))
            self.append(boundary, command, fired)
            self.report(self.native, TurnsStored(through=fired['uuid'], since=end['uuid']))
            transcripts.rows(self.root, self.agent, bodies=False)  # a read here saves the index, ending at the fire row
            self.append(kept)
            self.report(self.native, TurnsStored(through=kept['uuid'], since=fired['uuid']))
        self.assertEqual([(kind, data['turn']) for kind, data in published if kind == 'turn.started'],
                         [('turn.started', first['uuid'])])
        self.assertNotIn(kept['uuid'], [turn.id for turn in transcripts.turns(self.root, self.agent).turns])

    def test_a_scheduled_firing_starts_a_turn_of_its_own(self):
        """A scheduled task's prompt is a hidden row under the fire row: read as anything else, the firing stays inside
        the turn before, and a plugin following turns never gets a turn.started for it. The fire row and its prompt
        come in two reports, so the second labels on from the state saved past the first."""
        fixture = ClaudeRows()
        first = fixture.prompt('Set a schedule')
        reply, end = fixture.response('Done'), fixture.turn_end()
        self.append(first, reply, end)
        published, journal = self.capture()

        # Every read saves the row index, so the prompt is proved as an append past the fire row alone.
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal), patch.object(claude, 'ROW_SAVE_INTERVAL', 0):
            self.report(self.native, TurnsStored(through=first['uuid'], starting=True))
            self.report(self.native, TurnsStored(through=end['uuid'], since=first['uuid'], ending='finished'))
            fired = fixture.add('system', subtype='scheduled_task_fire', content='Running scheduled task')
            self.append(fired)
            self.report(self.native, TurnsStored(through=fired['uuid'], since=end['uuid']))
            transcripts.rows(self.root, self.agent, bodies=False)  # a read here saves the index, ending at the fire row
            scheduled = fixture.add('user', isMeta=True, turnPosition={'promptIndex': 2, 'turnIndex': 3},
                                    message={'role': 'user', 'content': 'Look at the build'})
            self.append(scheduled)
            self.report(self.native, TurnsStored(through=scheduled['uuid'], since=fired['uuid'], starting=True))
            answer, done = fixture.response('Built'), fixture.turn_end()
            self.append(answer, done)
            self.report(self.native, TurnsStored(through=done['uuid'], since=scheduled['uuid'], ending='finished'))

        self.assertEqual([(kind, data['turn']) for kind, data in published if kind.startswith('turn.')],
                         [('turn.started', first['uuid']), ('turn.ended', first['uuid']),
                          ('turn.started', scheduled['uuid']), ('turn.ended', scheduled['uuid'])])
        started = [data for kind, data in published if kind == 'turn.started']
        self.assertEqual([data['source'] for data in started], ['person', 'harness'])
        turns = [turn for turn in transcripts.turns(self.root, self.agent).turns if turn.kind != 'preamble']
        self.assertEqual([(turn.id, turn.source) for turn in turns], [(first['uuid'], 'human'), (scheduled['uuid'], 'schedule')])

    def test_a_turn_follower_ends_with_the_merged_turn_after_the_reader_change(self):
        """A plugin that followed turns before ROW_DERIVATION 14 kept such a pair as two turns, the first with no reply.
        By the guide's steps (diverged, read back to the resume, drop the turns kept after it, read on) it ends with
        what a fresh read gives. If the resume lay after the first turn, it would keep that turn without the joined
        prompt and nothing would tell it."""
        fixture = ClaudeRows()
        first = fixture.prompt('Say ALPHA')
        fixture.add('attachment', attachment={'type': 'total_tokens_reminder'})
        second = fixture.prompt('Then BETA')
        for row in (first, second):
            row['turnPosition'] = {'promptIndex': 4, 'turnIndex': 5}
        fixture.response('ALPHA BETA')
        fixture.turn_end()
        self.append(*fixture.rows)
        prompts = lambda page: [turn.id for turn in page.turns if turn.kind != 'preamble']
        real = claude.label_row

        def separate(item, state):  # the reader before ROW_DERIVATION 14 read each prompt as a turn of its own
            label, source = real(item, state)
            return ('prompt', source) if label == 'mid_turn' and item.kind == 'user' else (label, source)
        with patch.object(claude, 'ROW_DERIVATION', 13), patch.object(claude, 'label_row', separate):
            old = transcripts.turns(self.root, self.agent)  # as the reader before this change grouped them
        kept = prompts(old)
        self.assertEqual(kept, [first['uuid'], second['uuid']])
        claude._transcripts.clear()
        with self.assertRaises(transcripts.Changed) as changed:
            transcripts.turns(self.root, self.agent, after=old.next)
        self.assertEqual(changed.exception.reason, 'diverged')
        back = prompts(transcripts.turns(self.root, self.agent, before=changed.exception.resume))
        kept = kept[:kept.index(back[-1]) + 1] if back else []
        kept += prompts(transcripts.turns(self.root, self.agent, after=changed.exception.resume))
        fresh = transcripts.turns(self.root, self.agent)
        self.assertEqual(kept, prompts(fresh))
        self.assertEqual([(turn.id, turn.finished) for turn in fresh.turns if turn.kind != 'preamble'], [(first['uuid'], True)])
        # The merged turn keeps the first prompt's ID and holds the second; the second's old turn ID names no turn.
        self.assertEqual([row.label for row in transcripts.turn(self.root, self.agent, first['uuid']).rows],
                         ['prompt', 'injected', 'mid_turn', 'response', 'meta'])
        with self.assertRaisesRegex(ValueError, 'Unknown transcript turn'):
            transcripts.turn(self.root, self.agent, second['uuid'])

    def test_stored_report_fallback_keeps_order_and_consumes_the_report(self):
        """A fallback must not replay its opener or prevent later rows from resolving its turn."""
        for mode, hook in (('none', False), ('one', False), ('two', False),
                           ('unmatched', False), ('slash', False), ('one', True)):
            with self.subTest(mode=mode, hook=hook):
                self.path.unlink(missing_ok=True)
                (self.agent / 'prompts/journal/events.json').unlink(missing_ok=True)
                fixture = ClaudeRows()
                opening = fixture.prompt('Not stored yet')
                turn = opening['uuid']  # a prompt taken in with it joins this turn
                tip = fixture.add('system', subtype='hook_context') if hook else opening
                attempts, message = {}, None
                if mode in ('one', 'two'):
                    wire, message = self.stored_attempt('follow-up')
                    attempts[opening['uuid']] = wire
                if mode == 'two':
                    wire, _ = self.stored_attempt('follow-up')
                    opening = tip = fixture.prompt('Another input taken in together')
                    attempts[opening['uuid']] = wire
                    message = None
                if mode == 'unmatched':
                    attempts[opening['uuid']] = str(uuid4())
                if mode == 'slash':
                    wire = str(uuid4())
                    write(self.agent / 'slash' / f'{wire}.json', {
                        'schema': 1, 'id': wire, 'agent': self.agent.name, 'result': {'id': wire},
                        'session': {key: getattr(self.session, key)
                                    for key in ('agent_id', 'launch_id', 'native_id', 'workspace', 'home')},
                    })
                    attempts[opening['uuid']] = wire
                published, journal = self.capture()

                with patch.object(events, 'subscribers', return_value=['fixture']), \
                        patch.object(prompt_events, '_journal_event', side_effect=journal), \
                        patch.object(prompt_events, '_TURN_ROW_WAIT', .05):
                    start = TurnsStored(through=tip['uuid'], starting=True, attempts=attempts)
                    prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (start,))
                    prompt_events.publish_ordered(self.agent, 'agent.status', self.launch,
                                                  {'from': 'idle', 'to': 'working'})
                    prompt_events.publish(self.agent, resolve_turns=True)

                    join = fixture.steer('Additional input')
                    fixture.response('Reply')
                    end = fixture.turn_end()
                    self.append(*fixture.rows)
                    prompt_events.stage_turns(
                        self.root, self.agent, self.launch, self.native,
                        (TurnsStored(through=end['uuid'], since=tip['uuid'], ending='finished'),))
                    prompt_events.publish_ordered(self.agent, 'agent.status', self.launch,
                                                  {'from': 'working', 'to': 'idle'})
                    prompt_events.publish(self.agent, resolve_turns=True)

                self.assertEqual([kind for kind, _ in published],
                                 ['turn.started', 'agent.status', 'turn.joined', 'turn.ended', 'agent.status'])
                fallback = published[0][1]
                self.assertEqual((fallback['source'], fallback['message'], fallback['resolved']),
                                 ('mv2' if message else 'harness', message, False))
                self.assertEqual([fallback[key] for key in ('turn', 'ref', 'generation')], [None] * 3)
                page = transcripts.rows(self.root, self.agent, bodies=False)
                cursors = {row.ref: row.cursor for row in page.rows}
                for (_, data), row in zip(published[2:4], (join, end), strict=True):
                    self.assertEqual((data['turn'], data['ref'], data['generation'], data['resolved']),
                                     (turn, cursors[row['uuid']], page.generation, True))
                self.assertEqual(published[3][1]['state'], 'finished')

    def test_stored_midcall_fallback_preserves_exact_join_messages(self):
        """An unreadable mid-call report must keep its proved deliveries in report order."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Running')
        self.append(opening)
        first_wire, first_message = self.stored_attempt('steer')
        second_wire, second_message = self.stored_attempt('steer')
        first, second = fixture.steer('First reported'), fixture.steer('Second reported')
        attempts = {first['uuid']: first_wire, str(uuid4()): str(uuid4()),
                    second['uuid']: second_wire, str(uuid4()): first_wire}
        report = TurnsStored(through=second['uuid'], since=opening['uuid'], attempts=attempts)
        published, journal = self.capture()

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal), \
                patch.object(prompt_events, '_TURN_ROW_WAIT', .05):
            self.report(self.native, TurnsStored(through=opening['uuid'], starting=True))
            self.report(self.native, report)
            self.report(self.native, report)
            end = fixture.turn_end()
            self.append(first, second, end)
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native,
                                      (TurnsStored(through=end['uuid'], since=second['uuid'], ending='finished'),))
            prompt_events.publish_ordered(self.agent, 'agent.status', self.launch, {'from': 'working', 'to': 'idle'})
            prompt_events.publish(self.agent, resolve_turns=True)

        self.assertEqual([kind for kind, _ in published],
                         ['turn.started', 'turn.joined', 'turn.joined', 'turn.ended', 'agent.status'])
        for (_, data), message in zip(published[1:3], (first_message, second_message), strict=True):
            self.assertEqual((data['source'], data['message'], data['resolved']), ('mv2', message, False))
            self.assertEqual([data[key] for key in ('turn', 'ref', 'generation')], [None] * 3)
        self.assertTrue(published[3][1]['resolved'])

    def test_pending_explicit_start_sets_the_stored_checkpoint_after_upgrade(self):
        """An old outbox edge still publishes normally and its input is never replayed by TurnsStored."""
        fixture = ClaudeRows()
        earlier = fixture.prompt('Earlier history')
        fixture.response('Earlier reply')
        opening = fixture.prompt('Already staged')
        self.append(*fixture.rows)
        published = []

        def journal(_, row):
            published.append((row['kind'], row['data']))
            return 'unsubscribed'

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            start = TurnStarted(turn=opening['uuid'], ref=opening['uuid'], kind='prompt', source='person')
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (start,))
            reply = fixture.response('Reply')
            end = fixture.turn_end()
            self.append(reply, end)
            stored = TurnsStored(through=end['uuid'], since=earlier['uuid'], ending='finished')
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (stored,))
            prompt_events.publish(self.agent, resolve_turns=True)
            prompt_events.publish(self.agent, resolve_turns=True)

        self.assertEqual([(kind, data['turn'], data['resolved']) for kind, data in published],
                         [('turn.started', opening['uuid'], True), ('turn.ended', opening['uuid'], True)])

    def test_stored_first_is_inclusive_and_does_not_replay_a_checkpoint(self):
        """A reloaded adapter can name its first new row without knowing the preceding row."""
        fixture = ClaudeRows()
        old = fixture.prompt('Before the load')
        fixture.response('Reply')
        first = fixture.prompt('First noted after reload')
        fixture.response('Reply')
        last = fixture.prompt('After the checkpoint')
        self.append(*fixture.rows)
        published, journal = self.capture()
        edge = turn_events.decode({'type': 'stored', 'through': first['uuid'],
                                   'starting': True, 'first': first['uuid']})
        with self.assertRaises(ValueError):
            turn_events.decode({**turn_events.encode(edge), 'since': old['uuid']})
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal), \
                patch.object(type(self.adapter), 'stored_turn_rows', return_value=None) as indexed:
            self.report(self.native, edge)
            self.report(self.native, TurnsStored(through=last['uuid'], first=old['uuid'], starting=True))
            self.assertEqual([call.kwargs['first'] for call in indexed.call_args_list],
                             [first['uuid'], old['uuid']])

            missing = str(uuid4())
            self.assertIsNone(transcripts.stored_turn_rows(
                self.root, self.agent, self.session, None, last['uuid'], first=missing,
                deadline=time.monotonic() + 5))

        self.assertEqual([(kind, data['turn'], data['resolved']) for kind, data in published],
                         [('turn.started', first['uuid'], True), ('turn.ended', first['uuid'], True),
                          ('turn.started', last['uuid'], True)])

    def test_published_main_start_supplies_checkpoint_without_since(self):
        """An upgraded live turn must not replay history from a ledger without last_ref."""
        fixture = ClaudeRows()
        earlier = fixture.prompt('Already published')
        fixture.response('Earlier reply')
        earlier_end = fixture.turn_end()
        opening = fixture.prompt('Open across upgrade')
        fixture.response('Reply before upgrade')
        self.append(*fixture.rows)
        path = self.agent / 'prompts' / 'journal' / 'events.json'
        published, journal = self.capture()
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnStarted(turn=earlier['uuid'], kind='prompt',
                                                  ref=earlier['uuid'], source='person'),
                        TurnEnded(turn=earlier['uuid'], kind='prompt', ref=earlier_end['uuid'], state='finished'))
            self.report(self.native, TurnStarted(turn=opening['uuid'], kind='prompt',
                                                  ref=opening['uuid'], source='person'))
            data = json.loads(path.read_text())
            self.assertEqual(data['turns'].pop('last_ref'), opening['uuid'])
            self.assertEqual(data['turns']['active']['identity'], opening['uuid'])
            end = fixture.turn_end()
            self.append(end)
            page = transcripts.rows(self.root, self.agent, bodies=False)
            expected_ref = next(row.cursor for row in page.rows if row.ref == end['uuid'])

            for first in (None, earlier['uuid']):
                with self.subTest(first=first):
                    write(path, data)
                    published.clear()
                    # The pre-upgrade adapter can decline an indexed range with the new boundary.
                    with patch.object(type(self.adapter), 'stored_turn_rows', return_value=None):
                        self.report(self.native, TurnsStored(through=end['uuid'], first=first, ending='finished'))
                    self.assertEqual([(kind, row['turn'], row['ref'], row['resolved']) for kind, row in published],
                                     [('turn.ended', opening['uuid'], expected_ref, True)])

    def test_upgrade_keeps_a_legacy_idle_behind_its_running_turn_end(self):
        """The old adapter can send idle before the reloaded adapter names its last turn."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Already running at the upgrade')
        self.append(opening)
        published, journal = self.capture()
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnStarted(turn=opening['uuid'], kind='prompt',
                                                  ref=opening['uuid'], source='person'))
            path = self.agent / 'prompts/journal/events.json'
            ledger = read(path)
            del ledger['turns']['last_ref']
            write(path, ledger)
            agents.mutate_runtime(self.agent, self.launch, lambda _: {'status': 'working'})
            fixture.response('Old turn reply')
            old_end = fixture.turn_end()
            self.append(*fixture.rows[1:])
            with patch.object(host, 'ask_older_host') as restart:
                agents.mutate_runtime(self.agent, self.launch, lambda _: {'status': 'idle'})
                restart.assert_called_once_with(self.root)
            self.assertEqual(read(self.agent / 'runtime.json')['status'], 'idle')
            self.assertEqual([kind for kind, _ in published], ['turn.started', 'agent.status'])
            prompt_events.publish(self.agent, resolve_turns=True)

            next_input = fixture.prompt('Queued input taken in after the reload', source='plugin')
            self.append(next_input)
            self.report(self.native, TurnsStored(through=next_input['uuid'], first=next_input['uuid'],
                                                 starting=True, reload=True))

        self.assertEqual([(kind, data.get('turn'), data.get('to')) for kind, data in published],
                         [('turn.started', opening['uuid'], None), ('agent.status', None, 'working'),
                          ('turn.ended', opening['uuid'], None), ('agent.status', None, 'idle'),
                          ('turn.started', next_input['uuid'], None)])
        page = transcripts.rows(self.root, self.agent, bodies=False)
        cursor = next(row.cursor for row in page.rows if row.ref == old_end['uuid'])
        self.assertEqual((published[2][1]['ref'], published[2][1]['state'], published[2][1]['resolved']),
                         (cursor, 'finished', True))

    def test_upgrade_idle_without_its_own_end_row_does_not_infer_an_end(self):
        """The host must release idle even when a later turn's marker cannot close the old one."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Active legacy input')
        fixture.response('No end stored for this turn')
        fixture.prompt('A different turn')
        fixture.turn_end()
        self.append(*fixture.rows)
        published, journal = self.capture()

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnStarted(turn=opening['uuid'], kind='prompt',
                                                  ref=opening['uuid'], source='person'))
            path = self.agent / 'prompts/journal/events.json'
            ledger = read(path)
            del ledger['turns']['last_ref']
            write(path, ledger)
            agents.mutate_runtime(self.agent, self.launch, lambda _: {'status': 'working'})
            agents.mutate_runtime(self.agent, self.launch, lambda _: {'status': 'idle'})
            prompt_events.publish(self.agent, resolve_turns=True)

        self.assertEqual([(kind, data.get('to')) for kind, data in published],
                         [('turn.started', None), ('agent.status', 'working'), ('agent.status', 'idle')])
        self.assertEqual(read(path)['turns']['active']['identity'], opening['uuid'])

    def test_reload_after_a_published_explicit_start_preserves_rows_during_the_gap(self):
        """A live reload can miss both the previous end and a queued input before its first observed row."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Started by the old adapter')
        self.append(opening)
        first_wire, first_message = self.stored_attempt('follow-up')
        second_wire, second_message = self.stored_attempt('follow-up')
        published, journal = self.capture()

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnStarted(turn=opening['uuid'], kind='prompt',
                                                  ref=opening['uuid'], source='person'))
            path = self.agent / 'prompts' / 'journal' / 'events.json'
            ledger = read(path)
            del ledger['turns']['last_ref']
            fixture.response('Reply from the old call')
            old_end = fixture.turn_end()
            first = fixture.prompt('Queued input written while reloading', source='plugin')
            second = fixture.prompt('First row observed after reloading', source='plugin')
            self.append(*fixture.rows[1:])
            page = transcripts.rows(self.root, self.agent, bodies=False)
            end_ref = next(row.cursor for row in page.rows if row.ref == old_end['uuid'])

            for witnessed in (False, True):
                with self.subTest(witnessed=witnessed):
                    write(path, ledger)
                    published.clear()
                    attempts = {second['uuid']: second_wire}
                    if witnessed:
                        attempts[first['uuid']] = first_wire
                    self.report(self.native, TurnsStored(through=second['uuid'], first=second['uuid'], reload=True,
                                                         attempts=attempts, starting=True))

                    self.assertEqual([(kind, row['turn'], row.get('message'), row['resolved'])
                                      for kind, row in published],
                                     [('turn.ended', opening['uuid'], None, True),
                                      ('turn.started', first['uuid'], first_message if witnessed else None, True),
                                      ('turn.joined', first['uuid'], second_message, True)])
                    self.assertEqual(published[0][1]['ref'], end_ref)
                    self.assertEqual(published[1][1]['source'], 'mv2' if witnessed else 'harness')

    def test_reload_empty_first_report_recovers_ending_from_checkpoint(self):
        """A reloaded adapter can signal the end before it notes any row itself."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Before reload')
        self.append(opening)
        published, journal = self.capture()
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnsStored(through=opening['uuid'], starting=True))
            fixture.response('During reload')
            end = fixture.turn_end()
            self.append(*fixture.rows[1:])
            self.report(self.native, TurnsStored(through=end['uuid'], since=end['uuid'],
                                                 ending='finished', reload=True))

        page = transcripts.rows(self.root, self.agent, bodies=False)
        cursor = next(row.cursor for row in page.rows if row.ref == end['uuid'])
        self.assertEqual([(kind, data['turn'], data['resolved']) for kind, data in published],
                         [('turn.started', opening['uuid'], True), ('turn.ended', opening['uuid'], True)])
        self.assertEqual(published[-1][1]['ref'], cursor)

    def test_empty_range_uses_through_only_as_evidence_for_the_active_end(self):
        """An empty range can resolve its active turn's end without replaying a row as a start."""
        for layout in ('explicit', 'stored', 'other prompt', 'command'):
            with self.subTest(layout=layout):
                self.path.unlink(missing_ok=True)
                (self.agent / 'prompts/journal/events.json').unlink(missing_ok=True)
                fixture = ClaudeRows()
                if layout == 'command':
                    opening = fixture.add('system', subtype='local_command',
                                          content='<command-name>/compact</command-name>')
                else:
                    opening = fixture.prompt('Active turn')
                self.append(opening)
                published, journal = self.capture()
                if layout == 'command':
                    tip = opening
                elif layout == 'other prompt':
                    fixture.response('Reply')
                    tip = fixture.prompt('Outside the empty range')
                else:
                    tip = fixture.turn_end()
                ref = tip['uuid']
                end = (TurnsStored(through=ref, since=ref, command_ending='interrupted') if layout == 'command'
                       else TurnsStored(through=ref, since=ref, ending='finished'))

                with patch.object(events, 'subscribers', return_value=['fixture']), \
                        patch.object(prompt_events, '_journal_event', side_effect=journal):
                    start = (TurnStarted(turn=opening['uuid'], kind='prompt', ref=opening['uuid'], source='person')
                             if layout == 'explicit' else
                             TurnsStored(through=opening['uuid'], starting=layout != 'command'))
                    self.report(self.native, start)
                    self.append(*fixture.rows[1:])
                    self.report(self.native, end)

                self.assertEqual([kind for kind, _ in published], ['turn.started', 'turn.ended'])
                data = published[-1][1]
                self.assertEqual(data['state'], 'interrupted' if layout == 'command' else 'finished')
                if layout == 'other prompt':
                    self.assertFalse(data['resolved'])
                    self.assertEqual([data[key] for key in ('turn', 'ref', 'generation')], [None] * 3)
                else:
                    page = transcripts.rows(self.root, self.agent, bodies=False)
                    cursor = next(row.cursor for row in page.rows if row.ref == ref)
                    self.assertEqual((data['turn'], data['ref'], data['generation'], data['resolved']),
                                     (opening['uuid'], cursor, page.generation, True))

    def test_unread_empty_range_does_not_publish_a_start(self):
        """A false starting flag cannot invent a turn when the report excludes every row."""
        published, journal = self.capture()
        ref = str(uuid4())
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal), \
                patch.object(prompt_events, '_TURN_ROW_WAIT', .05):
            self.report(self.native, TurnsStored(through=ref, since=ref, starting=True))
        self.assertEqual(published, [])

    def test_reload_does_not_recover_rows_across_an_unstaged_report(self):
        """A subscription gap must stay skipped even when the adapter later reloads."""
        fixture = ClaudeRows()
        first = fixture.prompt('Before the gap')
        end = fixture.turn_end()
        skipped = fixture.prompt('No subscriber')
        fixture.response('Reply')
        next_input = fixture.prompt('First noted after reload')
        self.append(*fixture.rows)
        published, journal = self.capture()
        with patch.object(prompt_events, '_journal_event', side_effect=journal):
            with patch.object(events, 'subscribers', return_value=['fixture']):
                self.report(self.native, TurnsStored(through=end['uuid'], starting=True, ending='finished'))

            with patch.object(events, 'subscribers', return_value=[]):
                agents.mutate_runtime(self.agent, self.launch, lambda _: None,
                                      turn_batch=(self.root, self.native,
                                                  (TurnsStored(through=skipped['uuid'], since=end['uuid'],
                                                               starting=True),)))

            with patch.object(events, 'subscribers', return_value=['fixture']):
                self.report(self.native, TurnsStored(through=next_input['uuid'], first=next_input['uuid'],
                                                     starting=True, reload=True))

        self.assertEqual([(kind, data['turn']) for kind, data in published],
                         [('turn.started', first['uuid']), ('turn.ended', first['uuid']),
                          ('turn.started', next_input['uuid'])])

    def test_boundaryless_report_after_a_closed_legacy_turn_covers_without_replay(self):
        """A closed main-era ledger lacks last_ref, but its published history must remain final."""
        fixture = ClaudeRows()
        first = fixture.prompt('Already published')
        end = fixture.turn_end()
        unknown = fixture.prompt('No boundary supplied for this report')
        next_input = fixture.prompt('After the new checkpoint')
        for row, index in ((unknown, 1), (next_input, 2)):  # answered apart, as Claude's numbering says
            row['turnPosition'] = {'promptIndex': index, 'turnIndex': index}
        self.append(*fixture.rows)
        path = self.agent / 'prompts/journal/events.json'
        published, journal = self.capture()

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnStarted(turn=first['uuid'], kind='prompt', ref=first['uuid'], source='person'),
                        TurnEnded(turn=first['uuid'], kind='prompt', ref=end['uuid'], state='finished'))
            ledger = read(path)
            self.assertEqual(ledger['turns'].pop('last_ref'), end['uuid'])
            self.assertNotIn('active', ledger['turns'])
            write(path, ledger)
            published.clear()

            self.report(self.native, TurnsStored(through=unknown['uuid'], starting=True))
            self.assertEqual(published, [])
            self.report(self.native, TurnsStored(through=next_input['uuid'], starting=True))

        self.assertEqual([(kind, data['turn'], data['resolved']) for kind, data in published],
                         [('turn.started', next_input['uuid'], True)])

    def test_stored_since_never_replays_the_gap_or_rewinds_the_checkpoint(self):
        """A reloaded report can skip rows lived through without an observing plugin."""
        fixture = ClaudeRows()
        first = fixture.prompt('Typed before the gap')
        fixture.response('Reply')
        gap = fixture.prompt('Input before reload')
        fixture.response('Reply')
        third = fixture.prompt('First stored input after reload', source='plugin')
        fixture.response('Reply')
        final = fixture.prompt('Typed after reload')
        self.append(*fixture.rows)
        published = []

        def journal(_, row):
            published.append((row['kind'], row['data']))
            return 'unsubscribed'

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            for edge in (TurnsStored(through=first['uuid'], starting=True),
                         TurnsStored(through=third['uuid'], since=gap['uuid'], starting=True),
                         TurnsStored(through=gap['uuid'], starting=True),
                         TurnsStored(through=final['uuid'], starting=True)):
                prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (edge,))
                prompt_events.publish(self.agent, resolve_turns=True)

        self.assertEqual([(data['turn'], data['source']) for kind, data in published if kind == 'turn.started'],
                         [(first['uuid'], 'person'), (third['uuid'], 'harness'), (final['uuid'], 'person')])

    def clear_rows(self, fixture):
        caveat = fixture.add('user', isMeta=True, promptId='clear-command',
                             message={'role': 'user', 'content': '<local-command-caveat>Notice</local-command-caveat>'})
        fixture.add('user', promptId='clear-command',
                    message={'role': 'user', 'content': '<command-name>/clear</command-name>'})
        output = fixture.add('system', subtype='local_command',
                             content='<local-command-stdout>Cleared</local-command-stdout>')
        return caveat, output

    def test_detected_switch_derives_the_old_turn_before_the_session_event(self):
        """S1: a clear between a steer and two queued inputs preserves all three receipts. The two, delivered
        together after the clear, are one turn: the second joins it with its own receipt."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Start')
        self.append(opening)
        steer_wire, steer_id = self.stored_attempt('steer')
        carries = dict(self.stored_attempt('follow-up') for _ in range(2))
        published, journal = self.capture()

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(self.native, TurnsStored(through=opening['uuid'], starting=True))
            steer = fixture.steer('Steer before clear')
            self.append(steer)
            self.report(self.native, TurnsStored(through=steer['uuid'], attempts={steer['uuid']: steer_wire}))
            end = fixture.turn_end()
            self.append(end)

            switched = str(uuid4())
            agents.rebind_session(self.root, self.agent.name, self.native, switched, 'detected', self.launch)
            prompt_events.publish(self.agent, resolve_turns=True)
            self.report(self.native, TurnsStored(through=end['uuid'], ending='finished'))
            self.assertEqual([kind for kind, _ in published],
                             ['turn.started', 'turn.joined', 'turn.ended', 'agent.session'])

            following = ClaudeRows()
            caveat, output = self.clear_rows(following)
            attempts = {following.prompt('Queued input', source='plugin')['uuid']: wire for wire in carries}
            following.response('Last reply')
            last = following.turn_end()
            self.path.with_name(f'{switched}.jsonl').write_text(
                ''.join(json.dumps({**row, 'sessionId': switched}) + '\n' for row in following.rows))
            self.report(switched, TurnsStored(through=output['uuid']))
            self.report(switched, TurnsStored(through=last['uuid'], since=output['uuid'],
                                              attempts=attempts, starting=True, ending='finished'))

        first, second = attempts
        self.assertEqual([(kind, data.get('turn')) for kind, data in published],
                         [('turn.started', opening['uuid']), ('turn.joined', opening['uuid']),
                          ('turn.ended', opening['uuid']), ('agent.session', None),
                          ('turn.started', caveat['uuid']), ('turn.ended', caveat['uuid']),
                          ('turn.started', first), ('turn.joined', first), ('turn.ended', first)])
        self.assertEqual(published[1][1]['message'], steer_id)
        self.assertEqual(published[7][1]['message'], carries[attempts[second]])
        self.assertTrue(all(data['resolved'] for kind, data in published if kind.startswith('turn.')))
        self.assert_reader_turn_events(published[4:], {ref: carries[wire] for ref, wire in attempts.items()})

    def test_stored_clear_after_queued_inputs(self):
        """S2: a clear as B arrives cannot overtake the stored queued starts."""
        self.check_clear_after_turn(queued=2)

    def test_stored_clear_without_queued_inputs(self):
        """S3: a clear with nothing queued publishes neither a phantom prompt nor a duplicate end."""
        self.check_clear_after_turn(queued=0)

    def check_clear_after_turn(self, queued):
        original, switched = self.native, str(uuid4())
        fixture = ClaudeRows()
        opening = fixture.prompt('Running before clear')
        self.append(opening)
        published, journal = self.capture()

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(original, TurnsStored(through=opening['uuid'], starting=True))
            end = fixture.turn_end()
            self.append(end)
            self.report(original, TurnsStored(through=end['uuid'], ending='finished'))
            starts = [opening['uuid']]
            receipts = {}
            if queued:
                attempts = {}
                for index in range(queued):
                    wire, message = self.stored_attempt('follow-up')
                    row = fixture.prompt(f'Queued {index}', source='plugin')
                    self.append(row)
                    starts.append(row['uuid'])
                    attempts[row['uuid']] = wire
                    receipts[row['uuid']] = message
                prompt_events.stage_turns(
                    self.root, self.agent, self.launch, original,
                    (TurnsStored(through=row['uuid'], since=end['uuid'], starting=True, attempts=attempts),))
                self.append(fixture.turn_end())
            agents.rebind_session(self.root, self.agent.name, original, switched, 'detected', self.launch)
            command = ClaudeRows()
            caveat, output = self.clear_rows(command)
            self.path.with_name(f'{switched}.jsonl').write_text(
                ''.join(json.dumps({**row, 'sessionId': switched}) + '\n' for row in command.rows))
            self.report(switched, TurnsStored(through=output['uuid']))
            for _ in range(4):
                prompt_events.publish(self.agent, resolve_turns=True)

        # Follow-ups queued together are one turn: the first starts it, the others join it with their own receipts.
        expected = [('turn.started', opening['uuid']), ('turn.ended', opening['uuid'])]
        if queued:
            expected += [('turn.started', starts[1]), *[('turn.joined', starts[1])] * (queued - 1), ('turn.ended', starts[1])]
        before = published[:len(expected)]
        self.assertEqual([(kind, data['turn']) for kind, data in before], expected)
        self.assertEqual([data['message'] for kind, data in before if kind in ('turn.started', 'turn.joined') and data['message']],
                         list(receipts.values()))
        after = published[len(before):]
        self.assertEqual([kind for kind, _ in after], ['agent.session', 'turn.started', 'turn.ended'])
        self.assert_reader_turn_events(after[1:])
        self.assertEqual(after[1][1]['turn'], caveat['uuid'])
        self.assertTrue(all(data['resolved'] for kind, data in published if kind.startswith('turn.')))


    def test_stored_rapid_switches_then_resume_keep_each_conversation_checkpoint(self):
        """Two detected moves can commit before the host resolves the middle conversation's command."""
        original, middle, current = self.native, str(uuid4()), str(uuid4())
        first = ClaudeRows()
        opening = first.prompt('Initial call')
        self.append(opening)
        published, journal = self.capture()

        def append(native_id, *rows):
            with self.path.with_name(f'{native_id}.jsonl').open('a') as stream:
                for row in rows:
                    stream.write(json.dumps({**row, 'sessionId': native_id}) + '\n')

        def move(before, after, reason):
            agents.rebind_session(self.root, self.agent.name, before, after, reason, self.launch)

        def drain():
            for _ in range(8):
                prompt_events.publish(self.agent, resolve_turns=True)

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            self.report(original, TurnsStored(through=opening['uuid'], starting=True))
            first_reply, first_end = first.response('Finish before clear'), first.turn_end()
            self.append(first_reply, first_end)
            move(original, middle, 'detected')
            command_rows = ClaudeRows()
            caveat, output = self.clear_rows(command_rows)
            append(middle, *command_rows.rows)
            prompt_events.stage_turns(self.root, self.agent, self.launch, middle, (TurnsStored(through=output['uuid']),))
            move(middle, current, 'detected')
            final = ClaudeRows()
            last = final.prompt('After the second clear')
            append(current, last)
            prompt_events.stage_turns(self.root, self.agent, self.launch, current,
                                      (TurnsStored(through=last['uuid'], starting=True),))
            drain()
            self.assertEqual([kind for kind, _ in published],
                             ['turn.started', 'turn.ended', 'agent.session', 'turn.started', 'turn.ended',
                              'agent.session', 'turn.started'])
            self.assertEqual([data['turn'] for kind, data in published if kind == 'turn.started'],
                             [opening['uuid'], caveat['uuid'], last['uuid']])
            self.assertTrue(all(data['resolved'] for kind, data in published if kind.startswith('turn.')))
            move(current, middle, 'resume')
            resumed = command_rows.prompt('After resuming the middle conversation')
            append(middle, resumed)
            self.report(middle, TurnsStored(through=resumed['uuid'], since=output['uuid'], starting=True))
            drain()

        self.assertEqual([(data['from'], data['to']) for kind, data in published if kind == 'agent.session'],
                         [(original, middle), (middle, current), (current, middle)])
        self.assertEqual([data['turn'] for kind, data in published if kind == 'turn.started'],
                         [opening['uuid'], caveat['uuid'], last['uuid'], resumed['uuid']])
        self.assert_reader_turn_events([(kind, data) for kind, data in published
                                        if data.get('turn') in (caveat['uuid'], resumed['uuid'])])

    def test_stored_command_and_compaction_do_not_close_the_running_prompt(self):
        """The prompt and local command have independent lives even when compaction cuts the opener."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Start')
        call = fixture.response(tool=('call', 'Read', {}))
        receipt = fixture.tool_result('call', 'Result')
        self.append(opening, call, receipt)
        published = []

        def journal(_, row):
            published.append((row['kind'], row['data']))
            return 'unsubscribed'

        def report(row, **metadata):
            edge = TurnsStored(through=row['uuid'], **metadata)
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (edge,))
            prompt_events.publish(self.agent, resolve_turns=True)

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            report(receipt, starting=True)
            command = fixture.add('system', subtype='local_command',
                                  content='<command-name>/context</command-name>')
            output = fixture.add('system', subtype='local_command',
                                 content='<local-command-stdout>Context</local-command-stdout>')
            self.append(command, output)
            report(output, since=receipt['uuid'])
            previous = output
            joins = []
            for _ in range(2):
                boundary_index = len(fixture.rows)
                fixture.compaction()
                continuation = fixture.add('attachment', attachment={'type': 'total_tokens_reminder'})
                fixture.rows[boundary_index]['logicalParentUuid'] = continuation['uuid']
                joined = fixture.steer('After compaction', source='peer')
                wire, message = self.stored_attempt('steer')
                self.append(*fixture.rows[boundary_index:])
                report(joined, since=previous['uuid'], attempts={joined['uuid']: wire})
                joins.append((joined['uuid'], message))
                previous = joined
            reply, end = fixture.response('Reply'), fixture.turn_end()
            self.append(reply, end)
            report(end, since=previous['uuid'], ending='finished')
            following = fixture.prompt('Next turn')
            self.append(following)
            report(following, since=end['uuid'], starting=True)

        self.assertEqual([(kind, data['turn'], data.get('state')) for kind, data in published],
                         [('turn.started', opening['uuid'], None), ('turn.started', command['uuid'], None),
                          ('turn.ended', command['uuid'], 'finished'), ('turn.joined', opening['uuid'], None),
                          ('turn.joined', opening['uuid'], None), ('turn.ended', opening['uuid'], 'finished'),
                          ('turn.started', following['uuid'], None)])
        page = transcripts.rows(self.root, self.agent, bodies=False)
        rows = {row.ref: row for row in page.rows}
        self.assertTrue(rows[joins[0][0]].abandoned)
        self.assertEqual(rows[joins[-1][0]].turn, 'preamble')
        for (ref, message), (_, data) in zip(joins, published[3:5], strict=True):
            self.assertEqual((data['ref'], data['message']), (rows[ref].cursor, message))
        self.assertEqual(published[-2][1]['ref'], rows[end['uuid']].cursor)
        self.assert_reader_turn_events(published[-1:])

    def test_failed_switch_worker_keeps_the_session_event_publishable(self):
        """An abandoned stored boundary must not send the same failed read to the worker again."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Start')
        self.append(opening)
        published = []

        def journal(_, row):
            published.append((row['kind'], row['data']))
            return 'unsubscribed'

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            start = TurnsStored(through=opening['uuid'], starting=True)
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (start,))
            prompt_events.publish(self.agent, resolve_turns=True)
            agents.rebind_session(self.root, self.agent.name, self.native, str(uuid4()), 'detected', self.launch)
            _, keys = prompt_events.turn_work(self.agent, prompt_events.outbox_stamp(self.agent))
            prompt_events.abandon_turn_projection(self.agent, keys)
            with patch.object(transcripts, 'stored_turn_rows', wraps=transcripts.stored_turn_rows) as project:
                prompt_events.publish(self.agent, resolve_turns=True)
            project.assert_not_called()

        self.assertEqual([kind for kind, _ in published], ['turn.started', 'turn.ended', 'agent.session'])
        self.assertEqual((published[1][1]['state'], published[1][1]['resolved']), ('unknown', False))
        ledger = read(self.agent / 'prompts' / 'journal' / 'events.json')
        self.assertEqual(sum(state.get('fallbacks', 0) for state in ledger['stored_turns'].values()), 1)

    def test_switch_without_a_stored_checkpoint_does_not_replay_old_rows(self):
        """An explicit-only launch must not get stored-row events just because the reader understands them."""
        fixture = ClaudeRows()
        opening = fixture.prompt('Explicit start')
        self.append(opening)
        published = []

        def journal(_, row):
            published.append((row['kind'], row['data']))
            return 'unsubscribed'

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            start = TurnStarted(turn=opening['uuid'], ref=opening['uuid'], kind='prompt', source='person')
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (start,))
            prompt_events.publish(self.agent, resolve_turns=True)
            path = self.agent / 'prompts' / 'journal' / 'events.json'
            ledger = read(path)
            # A stored-scope marker alone does not establish a range.
            ledger['stored_scope'] = {'agent_id': self.agent.name, 'harness': 'claude', 'workspace': str(self.work),
                                      'native_id': self.native, 'home': str(self.home), 'generation': 0}
            write(path, ledger)
            self.append(fixture.response('Old reply'), fixture.turn_end())
            with patch.object(transcripts, 'stored_turn_rows', wraps=transcripts.stored_turn_rows) as project:
                agents.rebind_session(self.root, self.agent.name, self.native, str(uuid4()), 'detected', self.launch)
                prompt_events.publish(self.agent, resolve_turns=True)
            project.assert_not_called()

        self.assertEqual([kind for kind, _ in published], ['turn.started', 'turn.ended', 'agent.session'])
        self.assertEqual((published[1][1]['state'], published[1][1]['resolved']), ('unknown', False))

    def test_stored_startup_witness_attributes_task_and_wake_only_once(self):
        """The same startup witness is a task or a wake according to the recorded launch request."""
        request = self.agent / 'launches' / self.launch / 'request.json'
        for task_launch in (True, False):
            with self.subTest(task_launch=task_launch):
                self.path.unlink(missing_ok=True)
                (self.agent / 'prompts' / 'journal' / 'events.json').unlink(missing_ok=True)
                fixture = ClaudeRows()
                opening = fixture.prompt('Startup', source='composer')
                fixture.response('Reply')
                later = fixture.prompt('Later input', source='composer')
                self.append(*fixture.rows)
                if task_launch:
                    wake_id = None
                    write(request, {'task_launch': True})
                else:
                    wake_id = mailbox.append_message(self.agent, 'Saved wake', {'name': 'user'},
                                                      delivery='steer')['id']
                    mailbox.update_message(self.agent, wake_id, attempts=[{'state': 'ok', 'launch_id': self.launch}],
                                           delivery_method='resume_prompt', wake_launch_id=self.launch)
                    write(request, {'resume_message_id': wake_id, 'expected_native_id': self.native,
                                    'env': {'MV2_AGENT_ID': self.agent.name, 'MV2_LAUNCH_ID': self.launch}})
                published = []

                def journal(_, row):
                    if row['kind'] == 'turn.started':
                        published.append(row['data'])
                    return 'unsubscribed'

                with patch.object(events, 'subscribers', return_value=['fixture']), \
                        patch.object(prompt_events, '_journal_event', side_effect=journal):
                    for row in (opening, later):
                        edge = TurnsStored(through=row['uuid'], task=row['uuid'], starting=True)
                        prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (edge,))
                        prompt_events.publish(self.agent, resolve_turns=True)
                self.assertEqual([(data['source'], data['message'], data['first_task']) for data in published],
                                 [('mv2', wake_id, task_launch), ('person', None, False)])

    def test_stored_compact_without_output_ends_before_the_next_prompt(self):
        """An empty, aborted or failed compact must never leave its command open across the next input."""
        for label, state, stderr, expected in (
            ('empty', None, True, 'finished'),
            ('output takes precedence', 'error', True, 'finished'),
            ('aborted', 'interrupted', False, 'interrupted'),
            ('failed', 'error', False, 'error'),
            ('no outcome', None, False, 'unknown'),
        ):
            with self.subTest(label=label):
                self.path.unlink(missing_ok=True)
                (self.agent / 'prompts' / 'journal' / 'events.json').unlink(missing_ok=True)
                fixture = ClaudeRows()
                prompt_id = str(uuid4())
                caveat = fixture.add('user', isMeta=True, promptId=prompt_id,
                                     message={'role': 'user', 'content': '<local-command-caveat>Notice</local-command-caveat>'})
                name = fixture.add('user', promptId=prompt_id,
                                   message={'role': 'user', 'content': '<command-name>/compact</command-name>'})
                last = (fixture.add('system', subtype='local_command',
                                    content='<local-command-stderr>No messages to compact</local-command-stderr>')
                        if stderr else name)
                self.append(*fixture.rows)
                published = []

                def journal(_, event):
                    published.append((event['kind'], event['data']))
                    return 'unsubscribed'

                def report(edge):
                    prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (edge,))
                    prompt_events.publish(self.agent, resolve_turns=True)

                with patch.object(events, 'subscribers', return_value=['fixture']), \
                        patch.object(prompt_events, '_journal_event', side_effect=journal):
                    report(TurnsStored(through=last['uuid']))
                    if state is not None:
                        end = TurnsStored(through=last['uuid'], since=last['uuid'], command_ending=state)
                        report(end)
                        report(end)
                    next_prompt = fixture.prompt('Continue')
                    self.append(next_prompt)
                    report(TurnsStored(through=next_prompt['uuid'], since=last['uuid'], starting=True))

                self.assertEqual([(kind, data['kind'], data.get('state')) for kind, data in published],
                                 [('turn.started', 'command', None), ('turn.ended', 'command', expected),
                                  ('turn.started', 'prompt', None)])
                if expected != 'unknown':
                    page = transcripts.rows(self.root, self.agent, bodies=False)
                    cursor = next(row.cursor for row in page.rows if row.ref == last['uuid'])
                    self.assertEqual((published[1][1]['turn'], published[1][1]['ref']),
                                     (caveat['uuid'], cursor))

    def test_stored_empty_compact_then_slash_reload(self):
        """S4: a compact's stderr finishes that command and leaves the next slash command independent."""
        self.check_compact_then_reload(empty=True)

    def test_stored_successful_compact_then_reload(self):
        """S6–S8: each reload after a typed or mv2 compact belongs to its own command turn."""
        self.check_compact_then_reload(empty=False)

    def check_compact_then_reload(self, empty):
        fixture = ClaudeRows()
        published, journal = self.capture()
        expected = []

        def command(name, *, mv2, compact=False):
            offset = len(fixture.rows)
            successful = compact and not empty
            if successful:
                fixture.compaction()
            # mv2's run is stamped with its plugin; a typed one has no origin, as Claude Code 2.1.332 stores it.
            stamp = {'origin': {'kind': 'plugin', 'name': 'multiverse'}} if mv2 else {}
            prompt_id = str(uuid4())
            caveat = fixture.add('user', isMeta=True, promptId=prompt_id, **stamp,
                                 message={'role': 'user', 'content': '<local-command-caveat>Notice</local-command-caveat>'})
            fixture.add('user', promptId=prompt_id, **stamp,
                        message={'role': 'user', 'content': f'<command-name>{name}</command-name>'})
            if successful:
                output = fixture.add('user', promptId=prompt_id,
                                     message={'role': 'user', 'content': '<local-command-stdout>Compacted</local-command-stdout>'})
            else:
                body = ('<local-command-stderr>No messages to compact</local-command-stderr>' if compact
                        else '<local-command-stdout>Reloaded</local-command-stdout>')
                output = fixture.add('system', subtype='local_command', content=body)
            attempts = {}
            if mv2:
                wire = str(uuid4())
                write(self.agent / 'slash' / f'{wire}.json', {
                    'schema': 1, 'id': wire, 'agent': self.agent.name, 'result': {'id': wire},
                    'session': {key: getattr(self.session, key)
                                for key in ('agent_id', 'launch_id', 'native_id', 'workspace', 'home')},
                })
                attempts[caveat['uuid']] = wire
            self.append(*fixture.rows[offset:])
            self.report(self.native, TurnsStored(through=output['uuid'], attempts=attempts,
                                                 since=fixture.rows[offset - 1]['uuid'] if offset else None))
            expected.append((caveat['uuid'], output['uuid'], name, 'mv2' if mv2 else 'person'))

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            for mv2 in (False, True):
                if not empty:
                    offset = len(fixture.rows)
                    fixture.prompt('Prompt before compaction')
                    fixture.response('Reply to compact')
                    last = fixture.turn_end()
                    self.append(*fixture.rows[offset:])
                    self.report(self.native, TurnsStored(through=last['uuid'], starting=True, ending='finished'))
                command('/compact', mv2=mv2, compact=True)
                command('/reload-plugins', mv2=empty)
                if not empty:
                    command('/reload-plugins', mv2=True)

        self.assert_reader_turn_events(published)
        rows = {row.ref: row.cursor for row in transcripts.rows(self.root, self.agent, bodies=False).rows}
        turns = {turn.id: turn for turn in transcripts.turns(self.root, self.agent).turns}
        self.assertEqual([turns[ref].command for ref, *_ in expected], [name for _, _, name, _ in expected])
        self.assertEqual([(kind, data['turn'], data['ref'], data.get('source'), data.get('state'), data['resolved'])
                          for kind, data in published if data['kind'] == 'command'],
                         [edge for ref, tip, _, source in expected for edge in
                          (('turn.started', ref, rows[ref], source, None, True),
                           ('turn.ended', ref, rows[tip], None, 'finished', True))])

    def test_stored_command_layouts_and_a_later_prompt_match_reader_turns(self):
        """Q-6 and typed/mv2 command layouts end on their output, including with no later input."""
        for command, args, layout, mv2 in (
            ('/model', 'haiku', 'caveat', False), ('/effort', 'medium', 'caveat', False),
            ('/reload-plugins', '', 'caveat', False), ('/multiverse', 'inbox', 'caveat', True),
            ('/model', 'haiku', 'system', False), ('/project-skill', '', 'name', False),
            ('/project-command', '', 'name', False),
        ):
            with self.subTest(command=command, layout=layout, mv2=mv2):
                self.path.unlink(missing_ok=True)
                (self.agent / 'prompts' / 'journal' / 'events.json').unlink(missing_ok=True)
                fixture = ClaudeRows()
                initial = fixture.prompt('First prompt')
                fixture.response('First reply')
                end = fixture.turn_end()
                self.append(*fixture.rows)
                published, journal = self.capture()
                with patch.object(events, 'subscribers', return_value=['fixture']), \
                        patch.object(prompt_events, '_journal_event', side_effect=journal):
                    self.report(self.native, TurnsStored(through=end['uuid'], starting=True, ending='finished'))
                    cursor = len(fixture.rows)
                    prompt_id = str(uuid4())
                    stamp = {'origin': {'kind': 'plugin', 'name': 'multiverse'}} if mv2 else {}
                    name = f'<command-name>{command}</command-name><command-args>{args}</command-args>'
                    if layout == 'caveat':
                        opener = fixture.add('user', isMeta=True, promptId=prompt_id, **stamp,
                                             message={'role': 'user', 'content': '<local-command-caveat>Notice</local-command-caveat>'})
                        naming = fixture.add('user', promptId=prompt_id, **stamp,
                                             message={'role': 'user', 'content': name})
                    elif layout == 'system':
                        naming = opener = fixture.add('system', subtype='local_command', content=name)
                    else:
                        naming = opener = fixture.add('user', promptId=prompt_id,
                                                      message={'role': 'user', 'content': name})
                    self.append(*fixture.rows[cursor:])
                    attempts = {}
                    if mv2:
                        wire = str(uuid4())
                        write(self.agent / 'slash' / f'{wire}.json', {
                            'schema': 1, 'id': wire, 'agent': self.agent.name, 'result': {'id': wire},
                            'session': {key: getattr(self.session, key)
                                        for key in ('agent_id', 'launch_id', 'native_id', 'workspace', 'home')},
                        })
                        # Claude observes the slash run at its naming echo, after the grouped opener.
                        attempts[naming['uuid']] = wire
                    self.report(self.native, TurnsStored(through=naming['uuid'], since=end['uuid'], attempts=attempts))
                    self.assertEqual([kind for kind, _ in published], ['turn.started', 'turn.ended', 'turn.started'])
                    output = fixture.add('system', subtype='local_command',
                                         content='<local-command-stdout>Command output</local-command-stdout>')
                    self.append(output)
                    self.report(self.native, TurnsStored(through=output['uuid'], since=naming['uuid']))
                    self.assertEqual((published[-1][0], published[-1][1]['state']), ('turn.ended', 'finished'))
                    if mv2:
                        self.assertEqual(published[-2][1]['source'], 'mv2')
                    following = fixture.prompt('Prompt after the command')
                    reply = fixture.response('Partial reply')
                    self.append(following, reply)
                    self.report(self.native, TurnsStored(through=reply['uuid'], since=output['uuid'],
                                                         starting=True, ending='error'))
                    self.assertEqual(published[-1][1]['state'], 'error')
                    self.assertEqual(published[-1][1]['turn'], following['uuid'])
                self.assert_reader_turn_events(published)
                self.assertEqual(published[0][1]['turn'], initial['uuid'])

    def test_stored_rewind_filters_abandoned_rows_before_resolving_the_report(self):
        """A report covers file positions but publishes only rows on the reader's chosen history."""
        fixture = ClaudeRows()
        prompt = fixture.prompt('Base input')
        fixture.response('Base reply')
        first_end = fixture.turn_end()
        abandoned = fixture.prompt('Not on the selected branch')
        fixture.response('Abandoned reply')
        fixture.rewind(first_end)
        chosen = fixture.prompt('Current branch')
        end = fixture.interrupted()
        self.append(*fixture.rows)
        published = []

        def journal(_, row):
            published.append((row['kind'], row['data']))
            return 'unsubscribed'

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            edge = TurnsStored(through=end['uuid'], starting=True, ending='interrupted')
            prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (edge,))
            prompt_events.publish(self.agent, resolve_turns=True)

        turns = [turn for turn in transcripts.turns(self.root, self.agent).turns if turn.kind == 'prompt']
        self.assertEqual([turn.id for turn in turns], [prompt['uuid'], chosen['uuid']])
        self.assertEqual([(kind, data['turn'], data.get('state')) for kind, data in published],
                         [('turn.started', prompt['uuid'], None), ('turn.ended', prompt['uuid'], 'finished'),
                          ('turn.started', chosen['uuid'], None), ('turn.ended', chosen['uuid'], 'interrupted')])
        self.assertNotIn(abandoned['uuid'], str(published))

    def test_mid_turn_compaction_uses_the_published_opening_and_current_row_cursors(self):
        """A compaction can put a running turn's reply in the preamble even when its start already published."""
        for opener in ('resolved', 'no row', 'row from another turn'):
            with self.subTest(opener=opener):
                self.path.unlink(missing_ok=True)
                fixture = ClaudeRows()
                previous = fixture.prompt('Earlier turn')
                fixture.response('Earlier reply')
                fixture.turn_end()
                first = fixture.prompt('Begin')
                fixture.response(tool=('call', 'Read', {}))
                fixture.tool_result('call', 'Result before the compaction')
                self.append(*fixture.rows)
                refs = {'resolved': first['uuid'], 'no row': None, 'row from another turn': previous['uuid']}
                start = TurnStarted(turn=first['uuid'], ref=refs[opener], kind='prompt', source='person')
                start_resolved = opener == 'resolved'
                if opener == 'row from another turn':
                    (proof,) = transcripts.turn_references(self.root, self.agent, self.launch, self.native, 0,
                                                           (start,), storage=self.session,
                                                           deadline=time.monotonic() + 5)
                    self.assertEqual(proof, transcripts.TurnReference(turn=first['uuid'], kind='prompt'))
                published = []

                def journal(_, row):
                    published.append((row['kind'], row['data']))
                    return 'unsubscribed'

                with patch.object(events, 'subscribers', return_value=['fixture']), \
                        patch.object(prompt_events, '_journal_event', side_effect=journal):
                    prompt_events.stage_turns(self.root, self.agent, self.launch, self.native, (start,))
                    prompt_events.publish(self.agent, resolve_turns=True)
                    [(_, opened)] = published
                    self.assertEqual(opened['resolved'], start_resolved)
                    self.assertEqual(opened['turn'], first['uuid'] if start_resolved else None)

                    start_at = len(fixture.rows)
                    fixture.compaction()
                    continuation = fixture.add('attachment', attachment={'type': 'total_tokens_reminder'})
                    # The automatic boundary links forward to a row stored after the summary.
                    fixture.rows[start_at]['logicalParentUuid'] = continuation['uuid']
                    joined = fixture.steer('One more detail')
                    fixture.response('Final response')
                    ended = fixture.turn_end()
                    later = fixture.prompt('Next turn')
                    self.append(*fixture.rows[start_at:])
                    abandoned = TurnJoined(turn=start.turn, ref=first['uuid'], source='person')
                    other_turn = TurnJoined(turn=start.turn, ref=later['uuid'], source='person')
                    join = TurnJoined(turn=start.turn, ref=joined['uuid'], source='person')
                    end = TurnEnded(turn=start.turn, ref=ended['uuid'], kind='prompt', state='finished')
                    prompt_events.stage_turns(self.root, self.agent, self.launch, self.native,
                                              (abandoned, other_turn, join, end))
                    prompt_events.publish(self.agent, resolve_turns=True)

                page = transcripts.rows(self.root, self.agent, bodies=False)
                by_ref = {row.ref: row for row in page.rows}
                self.assertTrue(by_ref[first['uuid']].abandoned)
                self.assertEqual([kind for kind, _ in published],
                                 ['turn.started', 'turn.joined', 'turn.joined', 'turn.joined', 'turn.ended'])
                for _, result in published[1:3]:
                    self.assertEqual((result['resolved'], result['turn'], result['ref'], result['generation']),
                                     (False, None, None, None))
                for edge, (_, result) in zip((join, end), published[3:], strict=True):
                    row = by_ref[edge.ref]
                    self.assertEqual(row.turn, 'preamble')
                    self.assertEqual(
                        (result['resolved'], result['turn'], result['ref'], result['generation']),
                        (True, opened['turn'], row.cursor, page.generation) if start_resolved
                        else (False, None, None, None),
                    )

    def test_plain_append_uses_only_new_rows_but_a_new_branch_has_to_fall_back(self):
        """A late assistant row can displace the former leaf without a new user prompt."""
        fixture = ClaudeRows()
        first = fixture.prompt('First')
        after = fixture.response('First response')
        self.append(*fixture.rows)
        self.adapter.transcript_view(self.session)
        joined = fixture.steer('New input')
        self.append(joined)
        edge = TurnJoined(turn=first['uuid'], ref=joined['uuid'], source='person')
        with patch.object(claude, 'entry', wraps=claude.entry) as parsed:
            proved, = self.adapter.turn_cursor_projection(self.session, (edge,))
        self.assertEqual(parsed.call_count, 1)
        self.assertIsNotNone(proved.row_position)
        fixture.rewind(first)
        self.append(fixture.response('New branch'))
        old = TurnEnded(turn=first['uuid'], ref=after['uuid'], kind='prompt', state='finished')
        self.assertIsNone(self.adapter.turn_cursor_projection(self.session, (old,)))
        page = transcripts.rows(self.root, self.agent, bodies=False)
        self.assertTrue(next(row for row in page.rows if row.ref == after['uuid']).abandoned)
        self.assertIsNone(self.adapter.turn_cursor_projection(self.session, (old,)))

    def test_an_appended_local_command_opened_by_its_caveat_is_never_claimed_from_new_rows_alone(self):
        """A caveat and its '<command-name>' row are labelled by the rows before them: read from appended rows alone,
        the stamped rows of a command mv2 ran would count as prompt turns, and a plugin from before the caveat opened
        command turns, reporting the name row as a prompt's start, would have it resolved to a turn the history doesn't
        have."""
        fixture = ClaudeRows()
        fixture.prompt('First')
        fixture.response('First response')
        fixture.turn_end()
        self.append(*fixture.rows)
        self.adapter.transcript_view(self.session)  # the saved index: the rows below are an append
        start = len(fixture.rows)
        fixture._prompt = str(uuid4())
        ours = {'kind': 'plugin', 'name': 'multiverse'}
        caveat = fixture.add('user', isMeta=True, origin=ours,
                             message={'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'})
        name = fixture.add('user', origin=ours, message={'role': 'user', 'content': '<command-name>/reload-plugins</command-name>'})
        output = fixture.add('system', subtype='local_command', content='<local-command-stdout>Reloaded</local-command-stdout>')
        after = fixture.prompt('Second')
        self.append(*fixture.rows[start:])
        edges = (TurnStarted(turn=caveat['uuid'], ref=caveat['uuid'], source='person', kind='command'),
                 TurnEnded(turn=caveat['uuid'], ref=output['uuid'], kind='command', state='finished'),
                 TurnStarted(turn=after['uuid'], ref=after['uuid'], source='person', kind='prompt'))
        page = transcripts.rows(self.root, self.agent, bodies=False)
        by_ref = {row.ref: row for row in page.rows}
        turns = {turn.id: turn for turn in transcripts.turns(self.root, self.agent).turns}
        self.assertEqual(turns[by_ref[caveat['uuid']].turn].kind, 'command')
        # First, while the saved index still ends before these rows (a full read since may save a newer one).
        claude._transcripts.clear()
        old = TurnStarted(turn=name['uuid'], ref=name['uuid'], source='harness', kind='prompt')
        resolved, = transcripts.turn_references(self.root, self.agent, self.launch, self.native, 0, (old,),
                                                storage=self.session, deadline=time.monotonic() + 5)
        self.assertIn(resolved.turn, (None, *turns))  # never a turn the public history doesn't have
        for batch in (edges, edges[2:]):  # the next prompt alone too: nothing else in the batch to refuse
            claude._transcripts.clear()  # what a new process starts from: the saved index and the appended rows
            actual = transcripts.turn_references(self.root, self.agent, self.launch, self.native, 0, batch,
                                                 storage=self.session, deadline=time.monotonic() + 5)
            for edge, item in zip(batch, actual, strict=True):
                row = by_ref[edge.ref]
                turn = turns[row.turn]
                self.assertEqual(item, transcripts.TurnReference(turn=turn.id, ref=row.cursor,
                                                               generation=page.generation, kind=turn.kind))

    def test_a_command_turn_opened_by_a_caveat_is_named_by_its_echo_and_finished_only_at_its_output(self):
        """The caveat names no command and the echo after it is command_output: counted finished at the echo, GOAT
        would build a /multiverse inbox run before its output, with no leaves, and the turn would name no command.
        Claude's older layout names the command twice, the typed row and its echo: it too is finished only after both."""
        for case, origin in (('typed', None), ('run by mv2', {'kind': 'plugin', 'name': 'multiverse'})):
            with self.subTest(case):
                self.path.unlink(missing_ok=True)
                claude._transcripts.clear()
                fixture = ClaudeRows()
                fixture.prompt('First')
                fixture.response('First response')
                fixture.turn_end()
                fixture._prompt = str(uuid4())
                stamp = {'origin': origin} if origin else {}
                caveat = fixture.add('user', isMeta=True, **stamp,
                                     message={'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'})
                naming_text = '<command-name>/multiverse</command-name>\n<command-args>inbox</command-args>'
                fixture.add('user', **stamp, message={'role': 'user', 'content': naming_text})
                self.append(*fixture.rows)
                turn = next(turn for turn in transcripts.turns(self.root, self.agent).turns if turn.id == caveat['uuid'])
                self.assertEqual((turn.kind, turn.command, turn.args, turn.finished), ('command', '/multiverse', 'inbox', False))
                self.assertEqual(turn.preview, naming_text)
                self.append(fixture.add('system', subtype='local_command', content='<local-command-stdout>Inbox</local-command-stdout>'))
                turn = next(turn for turn in transcripts.turns(self.root, self.agent).turns if turn.id == caveat['uuid'])
                self.assertTrue(turn.finished)
        with self.subTest('the older layout: a typed command row, then its echo'):
            self.path.unlink(missing_ok=True)
            claude._transcripts.clear()
            fixture = ClaudeRows()
            fixture.prompt('First')
            fixture.response('First response')
            fixture.turn_end()
            fixture._prompt = str(uuid4())
            typed = fixture.add('user', message={'role': 'user', 'content': '/compact keep the plan'})
            fixture.add('user', message={'role': 'user', 'content': '<command-name>/compact</command-name>\n<command-args>keep the plan</command-args>'})
            self.append(*fixture.rows)
            turn = next(turn for turn in transcripts.turns(self.root, self.agent).turns if turn.id == typed['uuid'])
            self.assertEqual((turn.kind, turn.command, turn.args, turn.finished), ('command', '/compact', 'keep the plan', False))
            self.append(fixture.add('user', message={'role': 'user', 'content': '<local-command-stdout>Compacted</local-command-stdout>'}))
            turn = next(turn for turn in transcripts.turns(self.root, self.agent).turns if turn.id == typed['uuid'])
            self.assertTrue(turn.finished)

    def test_a_working_compact_s_caveat_is_in_the_compact_s_own_turn(self):
        """A /compact that worked stores its caveat in its compaction's span, before the row that names it; read as
        output, core put it in the last command turn before (an old /reload-plugins), which gained a row after its
        end, and the /compact's turn lacked its first row (qa-claude's Q-4)."""
        def user(uuid, parent, text, prompt, **more):
            return {'type': 'user', 'uuid': uuid, 'parentUuid': parent, 'promptId': prompt, 'timestamp': '2026-11-27T10:00:00Z',
                    'message': {'role': 'user', 'content': text}, **more}
        caveat = '<local-command-caveat>Caveat</local-command-caveat>'
        self.append(
            user('r1', None, caveat, 'q1', isMeta=True),
            user('r2', 'r1', '<command-name>/reload-plugins</command-name>', 'q1'),
            {'type': 'system', 'subtype': 'local_command', 'uuid': 'r3', 'parentUuid': 'r2',
             'content': '<local-command-stdout>Reloaded</local-command-stdout>'},
            user('p1', 'r3', 'Say one.', 'q2', origin={'kind': 'plugin'}),
            {'type': 'assistant', 'uuid': 'a1', 'parentUuid': 'p1',
             'message': {'id': 'm1', 'role': 'assistant', 'content': [{'type': 'text', 'text': 'one'}], 'usage': {'output_tokens': 1}}},
            {'type': 'system', 'subtype': 'turn_duration', 'uuid': 'd1', 'parentUuid': 'a1'},
            {'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'b1', 'parentUuid': None, 'logicalParentUuid': 'd1'},
            user('s1', 'b1', 'This session is being continued.', 'q3', isCompactSummary=True),
            user('c1', 's1', caveat, 'q3', isMeta=True),
            user('c2', 'c1', '<command-name>/compact</command-name>', 'q3'),
            user('c3', 'c2', '<local-command-stdout>Compacted</local-command-stdout>', 'q3'),
            user('t1', 'c3', caveat, 'q4', isMeta=True),
            user('t2', 't1', '<command-name>/reload-plugins</command-name>', 'q4'),
            {'type': 'system', 'subtype': 'local_command', 'uuid': 't3', 'parentUuid': 't2',
             'content': '<local-command-stdout>Reloaded</local-command-stdout>'})
        page = transcripts.rows(self.root, self.agent, bodies=False)
        turn = {row.ref: row.turn for row in page.rows}
        self.assertEqual({ref: turn[ref] for ref in ('c1', 'c2', 'c3')}, {'c1': 'c1', 'c2': 'c1', 'c3': 'c1'})
        self.assertEqual([ref for ref, of in turn.items() if of == 'r1'], ['r1', 'r2', 'r3'])  # the old command keeps its own
        turns = {item.id: item for item in transcripts.turns(self.root, self.agent).turns}
        self.assertEqual((turns['c1'].kind, turns['c1'].command, turns['c1'].finished), ('command', '/compact', True))
        self.assertEqual([turn[ref] for ref in ('t1', 't2', 't3')], ['t1', 't1', 't1'])  # the command typed next: its own

        published, journal = self.capture()
        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=journal):
            for edge in (TurnsStored(through='r3'), TurnsStored(through='d1', since='r3', starting=True, ending='finished'),
                         TurnsStored(through='c3', since='d1'), TurnsStored(through='t3', since='c3')):
                self.report(self.native, edge)
        self.assert_reader_turn_events(published)
        page = transcripts.rows(self.root, self.agent, bodies=False)
        compact_end = next(data for kind, data in published if kind == 'turn.ended' and data['turn'] == 'c1')
        self.assertEqual(compact_end['ref'], next(row.cursor for row in page.rows if row.ref == 'c3'))

    def test_appended_system_caveat_keeps_the_system_command_opening(self):
        """The new user caveat label must not promote legacy system command output to an opener."""
        fixture = ClaudeRows()
        fixture.prompt('Initial input')
        command = fixture.add('system', subtype='local_command', content='<command-name>/context</command-name>')
        self.append(*fixture.rows)
        self.adapter.transcript_view(self.session)
        caveat = fixture.add('system', subtype='local_command',
                             content='<local-command-caveat>Notice</local-command-caveat>')
        self.append(caveat)
        edge = TurnEnded(turn=command['uuid'], ref=caveat['uuid'], kind='command', state='finished')
        page = transcripts.rows(self.root, self.agent, bodies=False)
        row = next(row for row in page.rows if row.ref == caveat['uuid'])
        with self.subTest(reader='public history'):
            self.assertEqual(row.turn, command['uuid'])
        with self.subTest(reader='indexed append'):
            proof = self.adapter.turn_cursor_projection(self.session, (edge,))
            self.assertIsNotNone(proof)
            self.assertEqual(proof[0].row_nearest, caveat['uuid'])
            self.assertEqual(proof[0].turn_nearest, command['uuid'])

    def test_worker_builds_missing_index_before_requesting_a_full_view(self):
        """Preparing a missing index must use the worker's deadline and stay off the status path."""
        fixture = ClaudeRows()
        first = fixture.prompt('First')['uuid']
        self.append(*fixture.rows)
        edge = TurnStarted(turn=first, ref=first, source='person', kind='prompt')
        deadline = time.monotonic() + 5
        original = type(self.adapter).transcript_index

        def prepare(adapter, session, *, reader):
            self.assertEqual(reader.deadline, deadline)
            return original(adapter, session, reader=reader)

        with patch.object(type(self.adapter), 'transcript_index', autospec=True, side_effect=prepare) as build, \
                patch.object(transcripts, '_load', side_effect=AssertionError('Cold view used for indexed evidence')):
            with patch.object(runtime_update, 'callback', return_value=(self.root, self.agent, self.launch)), \
                    patch.object(events, 'subscribers', return_value=['projection-fixture']):
                runtime_update.run(status='working', turn_session_id=self.native,
                                   turn_events_json=json.dumps([turn_events.encode(edge)]))
            self.assertEqual(read(self.agent / 'runtime.json')['status'], 'working')
            with self.assertRaises(transcripts.TurnIndexRequired):
                transcripts.turn_references(self.root, self.agent, self.launch, self.native, 0, (edge,),
                                            storage=self.session, deadline=deadline, indexed_only=True)
            build.assert_not_called()
            proved, = transcripts.turn_references(self.root, self.agent, self.launch, self.native, 0, (edge,),
                                                  storage=self.session, deadline=deadline, prepare_index=True)
            build.assert_called_once()
        self.assertEqual(proved.turn, first)
        self.assertEqual(len(list((self.agent / claude.ROW_STORE).glob('*.idx'))), 1)
