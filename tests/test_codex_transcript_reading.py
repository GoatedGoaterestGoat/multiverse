"""Codex rollout metadata, exact storage, native history and snapshot body reads."""
from dataclasses import replace
import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from multiverse import harnesses, normalized_transcript as n
from multiverse.harnesses.codex import transcripts as t
from multiverse.harnesses.types import (NormalizedTurnSlice, NormalizeReadRequest, NormalizeWriteRequest,
                                        SessionHandle, TargetProvenance, TranscriptPositionTip, TranscriptRowsChanged, TurnEnded,
                                        TurnJoined, TurnProjection, TurnStarted)
from multiverse.runtime import transcripts as core
from multiverse.store import write
from test_multiverse import BaseTest


def event(kind, **fields):
    return {'type': 'event_msg', 'timestamp': '2026-10-25T10:00:01Z', 'payload': {'type': kind, **fields}}


def message(text, role='user', **fields):
    return {'type': 'response_item', 'timestamp': '2026-10-25T10:00:00Z',
            'payload': {'type': 'message', 'role': role, 'content': [{'type': 'output_text' if role == 'assistant' else 'input_text', 'text': text}], **fields}}


class CodexTranscriptReadingTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.home = self.work / 'codex-home'
        self.native = str(uuid4())
        self.path = self.home / 'sessions/2026/10/25' / f'rollout-2026-10-25T10-00-00-{self.native}.jsonl'
        self.path.parent.mkdir(parents=True)
        self.adapter = harnesses.load(self.root, 'codex')
        self.session = SessionHandle(str(uuid4()), 'codex', str(self.work), native_id=self.native,
                                     home=str(self.home), session_file=str(self.work / 'agent/session.jsonl'))
        t._indexes.clear()
        self.addCleanup(t._indexes.clear)

    def write(self, rows, path=None):
        header = {'type': 'session_meta', 'timestamp': '2026-10-25T09:59:00Z',
                  'payload': {'id': self.native, 'cli_version': '0.164.0'}}
        (path or self.path).write_text(''.join(json.dumps(row) + '\n' for row in [header, *rows]))

    def test_native_inputs_are_not_counted_twice_or_confused_with_context_and_late_ends(self):
        """Native events authenticate prompts and ends; counting their echoes or trusting final text silently corrupts turns."""
        cases = [
            ('event after input', [message('go'), event('user_message', message='go')], ['prompt', 'meta']),
            ('event before input', [event('user_message', message='go'), message('go')], ['meta', 'prompt']),
            ('context has no input event', [message('instructions'), message('go'), event('user_message', message='go')],
             ['injected', 'prompt', 'meta']),
            ('repeated body is one steer', [message('go'), event('user_message', message='go'), message('go'),
                                          event('user_message', message='go')], ['prompt', 'meta', 'mid_turn', 'meta']),
            ('ambiguous legacy input stays context', [message('same'), message('same'),
                                                       event('user_message', message='same')],
             ['injected', 'injected', 'meta']),
            ('native media provenance', [
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                 'content': [{'type': 'input_image', 'image_url': 'data:image/png;base64,first'}],
                 'internal_chat_message_metadata_passthrough': {
                     'content_item_metadata': [{'provenance': {'type': 'user'}}]}}}], ['prompt']),
            ('media-only legacy echo is not exact proof', [
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                 'content': [{'type': 'input_image', 'image_url': 'data:image/png;base64,first'}]}},
                event('user_message', message='', images=['data:image/png;base64,other'])], ['injected', 'meta']),
            ('mixed media text is not exact proof', [
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                 'content': [{'type': 'input_text', 'text': 'look'}, {'type': 'input_image', 'image_url': 'first'}]}},
                event('user_message', message='look', images=['other'])], ['injected', 'meta']),
            ('two echo formats cannot authenticate two inputs', [message('same'), message('same'),
                event('user_message', message='same'), event('item_completed', item={
                    'type': 'UserMessage', 'content': [{'type': 'text', 'text': 'same'}]})],
                ['injected', 'injected', 'meta', 'meta']),
            ('framing is not provenance', [message('Message from lead:\ngo'), event('user_message', message='Message from lead:\ngo')],
             ['prompt', 'meta']),
            ('assistant final is not an end', [message('done', 'assistant', phase='final_answer')], ['response']),
            ('tool result', [{'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'call', 'output': 'ok'}}],
             ['tool_result']),
            ('compaction content stays nested', [{'type': 'compacted', 'payload': {'message': 'summary',
                                                                                'replacement_history': [message('go')['payload']]}}],
             ['compaction']),
            ('inherited user stays context', [{**message('old'), 'metadata': {'inherited_user_message': True}},
                                             event('user_message', message='old')], ['injected', 'meta']),
            ('compaction output', [{**message('summary', 'assistant'), 'metadata': {'compaction_output': True}}], ['compaction']),
            ('known harness context cannot match input', [message('same', internal_chat_message_metadata_passthrough={
                'content_item_metadata': [{'provenance': {'type': 'harness'}}]}),
                event('user_message', message='same')], ['injected', 'meta']),
            ('additional tools are context', [{'type': 'response_item', 'payload': {'type': 'additional_tools'}}], ['injected']),
            ('unknown event', [event('future')], ['meta']),
        ]
        for name, rows, labels in cases:
            with self.subTest(name):
                self.write([event('task_started', turn_id='t'), *rows])
                view = self.adapter.transcript_view(self.session)
                self.assertEqual(view.source.state, 'supported')
                self.assertEqual([fact.label for fact in view.rows[2:]], labels)
                self.assertTrue(all(fact.source is None for fact in view.rows))
                self.assertFalse(any(fact.ends_turn for fact in view.rows))
                for fact in view.rows:
                    if fact.call_id is not None:
                        self.assertIsNone(fact.ref)
        for name, row, expected in [
            ('session identity is not an item', {'type': 'session_meta', 'payload': {'id': self.native}}, None),
            ('turn identity is not an item', {'type': 'turn_context', 'payload': {'id': 'turn'}}, None),
            ('event identity is not an item', event('future', id='event'), None),
            ('response item identity', message('answer', 'assistant', id='item'), 'item'),
            ('peer item identity', {'type': 'inter_agent_communication', 'payload': {
                'id': 'peer-item', 'content': 'hello', 'trigger_turn': False}}, 'peer-item'),
            ('missing item identity', message('answer', 'assistant'), None),
        ]:
            with self.subTest(native_item_ref=name):
                self.write([row])
                view = self.adapter.transcript_view(self.session)
                self.assertEqual(view.source.state, 'supported')
                self.assertIsNone(view.rows[0].ref)
                self.assertEqual(view.rows[1].ref, expected)
        for name, ending, end in [('complete', event('task_complete', turn_id='t'), True),
                                  ('abort', event('turn_aborted', turn_id='t'), True),
                                  ('late completion', event('task_complete', turn_id='old'), False),
                                  ('unattributed completion', event('task_complete'), False)]:
            with self.subTest(name):
                self.write([event('task_started', turn_id='t'), message('go'), event('user_message', message='go'), ending])
                self.assertEqual(self.adapter.transcript_view(self.session).rows[-1].ends_turn, end)

    def test_turn_start_waits_for_an_unwritten_rollout_header(self):
        """An empty or partial first write can finish within budget, while a complete foreign header proves nothing."""
        agent = self.root / 'state' / 'agents' / str(uuid4())
        launch = str(uuid4())
        write(agent / 'properties.json', {'id': agent.name, 'name': 'worker', 'harness': 'codex',
              'workspace': str(self.work), 'native_session_id': self.native, 'native_session_home': str(self.home)})
        write(agent / 'runtime.json', {'launch_id': launch, 'state': 'starting'})
        edge = TurnStarted(turn='native-turn', kind='prompt', ref='wire-input', source='person')
        rows = [event('task_started', turn_id='native-turn'), message('input', id='model-input'),
                event('item_completed', thread_id=self.native, turn_id='native-turn',
                      item={'type': 'UserMessage', 'id': 'wire-input', 'content': [{'type': 'text', 'text': 'input'}]})]
        self.write(rows)
        own = self.path.read_text()
        with patch.object(core, 'time') as clock:
            clock.monotonic.return_value = 0.0
            clock.sleep.side_effect = AssertionError('A complete matching input must resolve on the first read')
            expected, = core.turn_references(self.root, agent, launch, self.native, 0, (edge,), deadline=.5)
        self.assertIsNotNone(expected.ref)
        foreign = own.replace(self.native, str(uuid4()))
        for initial, retries in (('', 1), ('{"type":"session_meta"', 1), (foreign, 0)):
            with self.subTest(retries=retries, initial=initial[:22]):
                self.path.write_text(initial)
                elapsed = 0.0

                def finish_write(delay):
                    nonlocal elapsed
                    elapsed += delay
                    self.write(rows)

                with patch.object(core, 'time') as clock:
                    clock.monotonic.side_effect = lambda: elapsed
                    clock.sleep.side_effect = finish_write
                    got, = core.turn_references(self.root, agent, launch, self.native, 0, (edge,), deadline=.5)
                self.assertEqual(clock.sleep.call_count, retries)
                self.assertEqual(got, expected if retries else core.TurnReference())

    def test_incomplete_rollout_copy_cannot_mask_foreign_metadata(self):
        """A complete foreign header is terminal in either scan order."""
        archive = self.home / 'archived_sessions' / self.path.name
        archive.parent.mkdir()
        foreign = json.dumps({'type': 'session_meta', 'payload': {'id': str(uuid4())}}) + '\n'
        for archive_header, active_header in (('', foreign), (foreign, '')):
            with self.subTest(archive_incomplete=not archive_header):
                archive.write_text(archive_header)
                self.path.write_text(active_header)
                view = self.adapter.transcript_view(self.session)
                self.assertEqual(view.source.state, 'error')
                self.assertFalse(view.source.retry)

    def test_turn_projection_uses_the_input_row_and_the_exact_recovered_end(self):
        """An echo must address its paired model row, and each recovered end needs its own proof."""
        def echo(identity, thread=None):
            return event('item_completed', thread_id=thread or self.native, turn_id='native-turn',
                         item={'type': 'UserMessage', 'id': identity, 'client_id': 'private-client',
                               'content': [{'type': 'text', 'text': 'input'}]})
        start = TurnStarted(turn='native-turn', kind='prompt', ref='wire-input', source='person')
        prefix = [event('task_started', turn_id='native-turn'), message('input', id='model-input')]
        first = event('turn_aborted', turn_id='native-turn', completed_at=100, duration_ms=25)
        later = event('task_complete', turn_id='native-turn', completed_at=105, duration_ms=30)
        self.write([*prefix, echo('wire-input'), echo('wire-input', str(uuid4())), first,
                    event('task_started', turn_id='native-turn'), later])
        view = self.adapter.transcript_view(self.session)
        anchor = view.rows[2].position
        actual = self.adapter.project_turn_event(self.session, view, start)
        self.assertEqual(actual, TurnProjection(turn_position=anchor, row_position=anchor))
        self.assertEqual(view.rows[2].ref, 'model-input')
        self.assertIsNone(view.rows[3].ref)
        for ref, state, index in [('end_100_25', 'interrupted', 5), ('end_105_30', 'finished', 7),
                                  ('end_110_25', 'finished', None), ('end_100_25', 'error', None)]:
            with self.subTest(ref=ref, state=state):
                end = TurnEnded(turn='native-turn', kind='prompt', ref=ref, state=state)
                self.assertEqual(self.adapter.project_turn_event(self.session, view, end),
                                 TurnProjection(turn_position=anchor,
                                                row_position=view.rows[index].position if index is not None else None))
        self.assertEqual(self.adapter.project_turn_event(replace(self.session, native_id=str(uuid4())), view, start),
                         TurnProjection())

        self.write([*prefix, echo('wire-input'), first, event('task_started', turn_id='native-turn')])
        view = self.adapter.transcript_view(self.session)
        unknown_occurrence = TurnEnded(turn='native-turn', kind='prompt', ref=None, state='interrupted')
        self.assertEqual(self.adapter.project_turn_event(self.session, view, unknown_occurrence),
                         TurnProjection(turn_position=view.rows[2].position))

        # The first duplicate precedes the anchor and would be hidden by a
        # truncated echo index, even though both still belong to this turn.
        self.write([prefix[0], echo('wire-input'), prefix[1],
                    *(echo(f'other-{number}') for number in range(4094)), echo('wire-input')])
        view = self.adapter.transcript_view(self.session)
        self.assertEqual(self.adapter.project_turn_event(self.session, view, start),
                         TurnProjection(turn_position=view.rows[3].position))

        for name, rows in [('legacy', [event('user_message', message='input')]),
                           ('duplicate item', [echo('wire-input'), echo('wire-input')])]:
            with self.subTest(name=name):
                self.write([*prefix, *rows])
                view = self.adapter.transcript_view(self.session)
                self.assertEqual(self.adapter.project_turn_event(self.session, view, start),
                                 TurnProjection(turn_position=view.rows[2].position))

    def test_normalization_page_recovers_context_and_only_proven_deliveries(self):
        """A page starting at the prompt omits the native start and context that belong to that prompt."""
        self.write([
            event('task_started', turn_id='t'),
            {'type': 'turn_context', 'payload': {'turn_id': 't', 'model': 'gpt-6-luna', 'cwd': '/root-a'}},
            message('same'), event('item_completed', thread_id=self.native, turn_id='t',
                                   item={'type': 'UserMessage', 'id': 'typed', 'content': [{'type': 'text', 'text': 'same'}]}),
            message('same'), event('item_completed', thread_id=self.native, turn_id='t',
                                   item={'type': 'UserMessage', 'id': 'steer', 'client_id': 'wire',
                                         'content': [{'type': 'text', 'text': 'same'}]}),
            event('task_complete', turn_id='t'),
        ])
        view = self.adapter.transcript_view(self.session)
        groups = (NormalizedTurnSlice(id='preamble', kind='preamble', row_indexes=(0, 1, 2)),
                  NormalizedTurnSlice(id='public', kind='prompt', row_indexes=tuple(range(3, 8)),
                                      cursors=('p', 'p-echo', 's', 's-echo', 'end')))
        request = NormalizeReadRequest(session=self.session, view=view, turns=groups, max_bytes=1,
                                       delivered_ids=frozenset({'wire'}))
        first = self.adapter.to_normalized(request)
        self.assertTrue(first.truncated_turns)
        self.assertEqual([turn.id for turn in first.turns], ['preamble'])
        last = self.adapter.to_normalized(replace(request, from_end=True))
        self.assertTrue(last.truncated_turns)
        turn, = last.turns
        self.assertEqual((turn.id, turn.model, turn.end_state), ('public', 'gpt-6-luna', 'finished'))
        self.assertEqual(turn.started_at, '2026-10-25T10:00:01Z')
        prompt, steer = turn.entries
        self.assertEqual((prompt.cursor, steer.cursor), ('p', 's'))
        self.assertEqual(prompt.working_dir, '/root-a')
        self.assertEqual((prompt.body.source, steer.body.source), ('person', 'mv2'))
        self.assertTrue(prompt.body.started_turn)
        self.assertFalse(steer.body.started_turn)
        with self.assertRaises(TranscriptRowsChanged):
            self.adapter.to_normalized(replace(request, session=replace(self.session, native_id=str(uuid4()))))

    def test_normalized_runtime_round_trip_after_preamble(self):
        """A cursor after the preamble must reopen the exact prompt and recover its settings on a cold read."""
        from multiverse.runtime import normalization

        agent = self.root / 'state' / 'agents' / str(uuid4())
        write(agent / 'properties.json', {'id': agent.name, 'name': 'worker', 'harness': 'codex',
              'workspace': str(self.work), 'native_session_id': self.native, 'native_session_home': str(self.home)})
        write(agent / 'runtime.json', {'launch_id': str(uuid4()), 'state': 'running', 'status': 'idle'})
        self.write([event('task_started', turn_id='t'),
                    {'type': 'turn_context', 'payload': {'turn_id': 't', 'model': 'gpt-6-luna'}},
                    message('input'), event('user_message', message='input'),
                    message('reply', role='assistant'), event('task_complete', turn_id='t')])
        start = normalization.read_normalized(self.root, agent, limit=1)
        self.assertEqual(start.remaining, 1)
        t._indexes.clear()
        page = normalization.read_normalized(self.root, agent, after=start.next)
        turn, = page.transcript.turns
        self.assertEqual(turn.model, 'gpt-6-luna')
        self.assertTrue(turn.entries[0].cursor.startswith(core.CURSOR_PREFIX))
        rebuilt = normalization.write_normalized(self.root, self.adapter, page.transcript, cwd=str(self.work),
                                                 model='gpt-6-luna', settings={}, environment={})
        self.assertNotEqual(rebuilt.native_id, self.native)
        self.assertFalse(rebuilt.lost)
        file, = rebuilt.files
        content = [row['payload']['content'][0]['text'] for row in map(json.loads, file.content.splitlines())
                   if row['type'] == 'response_item' and row['payload']['type'] == 'message']
        self.assertEqual(content, ['input', 'reply'])

    def test_normalization_client_ids_must_be_unique_outside_the_page(self):
        """Paging cannot turn a duplicated client ID into evidence that mv2 delivered either prompt."""
        rows = []
        for i in ('one', 'two'):
            rows.extend([event('task_started', turn_id=i), message(i),
                         event('item_completed', thread_id=self.native, turn_id=i, item={
                             'type': 'UserMessage', 'id': 'item-' + i, 'client_id': 'reused',
                             'content': [{'type': 'text', 'text': i}]}),
                         event('task_complete', turn_id=i)])
        self.write(rows)
        groups = (NormalizedTurnSlice(id='one', kind='prompt', row_indexes=(2, 3, 4, 5)),
                  NormalizedTurnSlice(id='two', kind='prompt', row_indexes=(6, 7, 8)))
        request = NormalizeReadRequest(session=self.session, turns=groups, delivered_ids=frozenset({'reused'}))
        full = self.adapter.to_normalized(request)
        self.assertEqual([t.source for t in full.turns], ['person', 'person'])
        for backwards in (False, True):
            page = self.adapter.to_normalized(replace(request, max_bytes=1, from_end=backwards))
            self.assertEqual(page.turns, (full.turns[int(backwards)],))

    def test_untimed_preamble_does_not_borrow_a_later_timestamp(self):
        """A header with no timestamp cannot inherit the time of the first visible entry."""
        self.segment([message('preface', role='developer')])
        group = NormalizedTurnSlice(id='pre', kind='preamble', row_indexes=(0, 1))
        pre, = self.adapter.to_normalized(NormalizeReadRequest(session=self.session, turns=(group,))).turns
        self.assertIsNone(pre.started_at)
        self.assertIsNotNone(pre.entries[0].at)

    def test_normalization_uses_slice_kind_and_does_not_reopen_an_ended_turn(self):
        """A renamed preamble and a missing next start must not duplicate the previous turn's accounting."""
        self.write([event('task_started', turn_id='t'),
                    {'type': 'turn_context', 'payload': {'turn_id': 't', 'model': 'gpt-6-luna',
                                                         'cwd': '/inherited', 'effort': 'low'}},
                    message('preface', role='developer'), message('first'), event('user_message', message='first'),
                    {'type': 'token_usage_record', 'payload': {'turn_id': 't', 'turn_token_usage': {'total_tokens': 42}}},
                    event('task_complete', turn_id='t'), message('second'), event('user_message', message='second')])
        groups = (NormalizedTurnSlice(id='@pre', kind='preamble', row_indexes=(0, 1, 2, 3)),
                  NormalizedTurnSlice(id='one', kind='prompt', row_indexes=(4, 5, 6, 7)),
                  NormalizedTurnSlice(id='two', kind='prompt', row_indexes=(8, 9)))
        request = NormalizeReadRequest(session=self.session, turns=groups)
        pre, one, two = self.adapter.to_normalized(request).turns
        self.assertTrue(pre.entries)
        self.assertIsNone(pre.model)
        self.assertEqual((one.end_state, one.effort, one.usage.total_tokens), ('finished', 'low', 42))
        self.assertEqual(pre.started_at, '2026-10-25T09:59:00Z')
        self.assertIsNone(two.started_at)
        for turn in (pre, two):
            self.assertEqual((turn.ended_at, turn.end_state, turn.effort, turn.usage, turn.native), (None,) * 5)
        self.assertEqual((two.model, two.entries[0].working_dir), ('gpt-6-luna', '/inherited'))
        self.assertEqual(self.adapter.to_normalized(replace(request, turns=groups[2:])).turns, (two,))

    def test_invalid_normalization_slices_fail_before_paging(self):
        """Malformed indexes or cursor arrays must be rejected even in a turn cut off by the byte budget."""
        self.write([message('input')])
        group = NormalizedTurnSlice(id='a', kind='preamble', row_indexes=(0,))
        other = replace(group, id='b', row_indexes=(1,))
        for invalid in (replace(other, row_indexes=(-1,)), replace(other, row_indexes=(2,)),
                        replace(other, row_indexes=(0,)), replace(other, cursors=('x', 'y')), replace(other, id='a')):
            request = NormalizeReadRequest(session=self.session, turns=(group, invalid), max_bytes=1)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.adapter.to_normalized(request)

    def test_normalizer_in_memory_files_and_media(self):
        """Writing must leave the home untouched and a media-free read must omit even nested media bytes."""
        self.assertEqual(self.adapter.normalization_options(environment={}).write_schema_versions, (1,))
        image = n.ImagePart(data=b'abc', mime_type='image/png')
        prompt = n.Entry(body=n.Prompt(parts=(n.TextPart(text='hello'),)))
        transcript = n.NormalizedTranscript(cwd='/work', turns=(n.Turn(entries=(prompt,), end_state='finished'),))
        request = NormalizeWriteRequest(transcript=transcript, model='gpt-6-luna', native_id=self.native,
                                        now='2026-10-25T10:00:00Z', settings={},
                                        provenance=TargetProvenance(account='a', provider='openai'))
        result = self.adapter.from_normalized(request)
        file, = result.files
        self.assertEqual(self.home / file.path, self.path)
        self.assertFalse(self.path.exists())
        self.assertEqual(result.native_id, self.native)
        rows = [json.loads(line) for line in file.content.splitlines()]
        self.assertEqual(rows[0]['payload']['creator_account_id'], 'a')
        foreign = self.adapter.from_normalized(replace(request, settings={'model_provider': 'other'}))
        self.assertNotIn('creator_account_id', json.loads(foreign.files[0].content.splitlines()[0])['payload'])
        (self.home / 'config.toml').write_text('model_provider = "explicit-home"\n')
        explicit = self.adapter.from_normalized(replace(request, settings=None, home=str(self.home),
                                                        environment={'CODEX_HOME': str(self.work)}))
        header = json.loads(explicit.files[0].content.splitlines()[0])['payload']
        self.assertEqual(header['model_provider'], 'explicit-home')
        self.assertNotIn('creator_account_id', header)
        kept = message('media', internal_chat_message_metadata_passthrough={
            'content_item_metadata': [{'provenance': {'type': 'user'}}] * 2})['payload']
        kept['content'].append({'type': 'input_image', 'image_url': 'data:image/png;base64,YWJj'})
        rows.append({'type': 'compacted', 'payload': {'message': 'summary', 'replacement_history': [kept]}})
        self.path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        group = NormalizedTurnSlice(id='only', kind='prompt', row_indexes=tuple(range(len(rows))))
        for include in (False, True):
            page = self.adapter.to_normalized(NormalizeReadRequest(session=self.session, turns=(group,),
                                                                  include_media=include))
            turn, = page.turns
            part = turn.entries[-1].body.kept[0].body.parts[-1]
            self.assertEqual(part.size_bytes, len(image.data))
            self.assertEqual(part.data, image.data if include else None)

    def test_candidate_delivery_uses_user_item_client_id_only(self):
        """A client turn ID or a copied message prefix cannot establish delivery of a prompt or steer."""
        opened = event('task_started', turn_id='turn', client_turn_id='wrong')
        provenance = {'content_item_metadata': [{'provenance': {'type': 'user'}}]}
        prompt = message('same', internal_chat_message_metadata_passthrough=provenance)

        def echo(identity, attempt):
            return event('item_completed', thread_id=self.native, turn_id='turn', item={
                'type': 'UserMessage', 'id': identity, 'client_id': attempt,
                'content': [{'type': 'text', 'text': 'same'}]})

        def candidates(*later):
            rows = [opened, prompt, echo('one', 'first'), prompt, *later]
            self.write(rows)
            view = self.adapter.transcript_view(self.session)
            return t.delivery_candidates(view, dict(enumerate(rows, 1)))

        first = TurnStarted(turn='turn', kind='prompt', ref='one', source='harness', attempt='first')
        second = TurnJoined(turn='turn', ref='two', source='harness', attempt='second')
        self.assertEqual(candidates(echo('two', 'second')), {2: first, 4: second})
        self.assertEqual(candidates(echo('two', None)), {2: first})
        self.assertEqual(candidates(echo('two', 'first')), {})
        self.assertEqual(candidates(echo('one', 'second')), {})
        self.assertEqual(candidates(event('task_complete', turn_id='turn'), echo('two', 'second')), {2: first})

    def test_turn_input_refs_require_one_unclaimed_row_before_the_echo(self):
        """Missing, mismatched or ambiguous input evidence cannot publish an echo or borrow a prior row."""
        turn = 'native-turn'
        opened = event('task_started', turn_id=turn)
        provenance = {'content_item_metadata': [{'provenance': {'type': 'user'}}]}
        prompt = message('same', id='first', internal_chat_message_metadata_passthrough=provenance)
        steer = message('same', id='second', internal_chat_message_metadata_passthrough=provenance)
        different_steer = message('other', id='second', internal_chat_message_metadata_passthrough=provenance)

        def echo(item, *, thread=None, text='same', content=None):
            return event('item_completed', thread_id=thread or self.native, turn_id=turn, item={
                'type': 'UserMessage', 'id': item,
                'content': content if content is not None else [{'type': 'text', 'text': text}]})

        def position(item, *, joined=False):
            edge = (TurnJoined(turn=turn, ref=item, source='person') if joined
                    else TurnStarted(turn=turn, ref=item, source='person', kind='prompt'))
            return self.adapter.project_turn_event(self.session, view, edge).row_position

        self.write([opened, prompt, event('other'), echo('one'), steer, echo('two')])
        view = self.adapter.transcript_view(self.session)
        self.assertEqual(position('one'), view.rows[2].position)
        self.assertEqual(position('two', joined=True), view.rows[5].position)

        media = message('ignored', id='media', content=[{'type': 'input_image', 'image_url': 'fixture'}],
                        internal_chat_message_metadata_passthrough=provenance)
        self.write([opened, media, echo('image', content=[{'type': 'image', 'url': 'fixture'}])])
        view = self.adapter.transcript_view(self.session)
        self.assertEqual(position('image'), view.rows[2].position)

        child = str(uuid4())
        self.write([opened, prompt, echo('review-or-fork', thread=child), echo('one')])
        view = self.adapter.transcript_view(self.session)
        self.assertIsNone(position('review-or-fork'))
        self.assertEqual(position('one'), view.rows[2].position)

        for label, rows in (
                ('unwritten echo', [opened, prompt]),
                ('no input', [opened, echo('one')]),
                ('echo first', [opened, echo('one'), prompt]),
                ('mismatched text', [opened, prompt, echo('one', text='other')]),
                ('two pending', [opened, prompt, different_steer, echo('one')]),
                ('last of two pending matches', [opened, prompt, different_steer, echo('one', text='other')]),
                ('already claimed', [opened, prompt, echo('previous'), echo('one')]),
                ('new stretch', [opened, prompt, opened, echo('one')]),
                ('rolled back', [opened, prompt, echo('one'), event('thread_rolled_back', num_turns=1)])):
            with self.subTest(label=label):
                self.write(rows)
                view = self.adapter.transcript_view(self.session)
                self.assertEqual(view.source.state, 'supported')
                self.assertIsNone(position('one'))

    def test_checked_turn_refs_use_the_input_in_cold_warm_and_indexed_reads(self):
        """Real rollout inputs keep their prompt or steer cursors when restored from the saved index."""
        directory = Path(self.session.session_file).parent
        directory.mkdir()
        for version in ('0.164.0', '0.166.0', '0.167.0'):
            with self.subTest(version=version):
                raw = (Path(__file__).parent / f'fixtures/codex/rollout-{version}.jsonl').read_bytes()
                header = json.loads(raw.splitlines()[0])
                self.native = header['payload']['id']
                self.session = replace(self.session, native_id=self.native)
                self.path = self.path.with_name(f'rollout-2026-10-25T10-00-00-{self.native}.jsonl')
                self.path.write_bytes(raw)
                saved = directory / 'codex-transcript-index.jsonl'
                saved.unlink(missing_ok=True)
                t._indexes.clear()

                def project(view):
                    result = []
                    for index, row in enumerate(view.rows):
                        if row.user_item_thread != self.native or not row.user_item_id:
                            continue
                        expected = view.rows[index - 1]
                        self.assertIn(expected.label, ('prompt', 'mid_turn'))
                        self.assertEqual(view.text_hashes[index], view.text_hashes[index - 1])
                        edge_type = TurnStarted if expected.label == 'prompt' else TurnJoined
                        edge = edge_type(turn=row.native_turn, ref=row.user_item_id, source='person',
                                         **({'kind': 'prompt'} if edge_type is TurnStarted else {}))
                        actual = self.adapter.project_turn_event(self.session, view, edge)
                        self.assertEqual(actual.row_position, expected.position)
                        self.assertIsNotNone(actual.turn_position)
                        result.append(actual)
                    self.assertEqual(len(result), 10)
                    return result

                cold = project(self.adapter.transcript_view(self.session))
                self.assertTrue(saved.is_file())
                self.assertEqual(project(self.adapter.transcript_view(self.session)), cold)
                t._indexes.clear()
                with patch.object(t, 'entry', wraps=t.entry) as parsed:
                    indexed = self.adapter.transcript_view(self.session)
                    self.assertEqual(parsed.call_count, 0)
                self.assertEqual(project(indexed), cold)

    def test_checked_native_rollout_labels_steering_followups_and_interruptions(self):
        """The checked release uses provenance and item_completed echoes, so legacy-only parsing silently loses every prompt."""
        for version, count in (('0.164.0', 111), ('0.166.0', 110), ('0.167.0', 110)):
            with self.subTest(version=version):
                raw = (Path(__file__).parent / f'fixtures/codex/rollout-{version}.jsonl').read_bytes()
                native_rows = [json.loads(line) for line in raw.splitlines()]
                self.native = native_rows[0]['payload']['id']
                self.session = replace(self.session, native_id=self.native)
                self.path = self.path.with_name(f'rollout-2026-10-25T10-00-00-{self.native}.jsonl')
                self.path.write_bytes(raw)
                view = self.adapter.transcript_view(self.session)
                self.assertEqual((view.source.state, view.source.version, len(view.rows)), ('supported', version, count))
                expected = {8: 'injected', 12: 'prompt', 13: 'meta', 14: 'response', 17: 'tool_result',
                            19: 'mid_turn', 20: 'meta', 27: 'response', 30: 'meta', 33: 'prompt',
                            43: 'prompt', 52: 'prompt', 58: 'injected', 59: 'injected', 63: 'prompt'}
                for number, label in expected.items():
                    with self.subTest(number):
                        self.assertEqual(view.rows[number].label, label)
                self.assertEqual(sum(fact.label == 'prompt' for fact in view.rows), 9)
                self.assertEqual(sum(fact.label == 'mid_turn' for fact in view.rows), 1)
                self.assertEqual(sum(fact.ends_turn for fact in view.rows), 9)
                self.assertTrue(all(fact.source is None for fact in view.rows))
                self.assertEqual(view.rows[12].preview, 'Run the offline tool sequence.')
                self.assertEqual(view.rows[17].call_id, native_rows[17]['payload']['call_id'])
                if version == '0.167.0':
                    from codex_compression import compress
                    compressed = self.path.with_suffix('.jsonl.zst')
                    compressed.write_bytes(compress(raw, content_size=False))
                    self.path.unlink()
                    cold = self.adapter.transcript_view(self.session)
                    self.assertEqual(cold.rows, view.rows)
                    self.assertFalse(self.path.exists())
                    compressed.unlink()
                # Provenance is sufficient even before the UI echo is written.
                self.path.write_bytes(b'\n'.join(raw.splitlines()[:13]) + b'\n')
                self.assertEqual(self.adapter.transcript_view(self.session).rows[12].label, 'prompt')

    def test_peer_trigger_belongs_only_to_its_adjacent_message(self):
        """A split peer notification must anchor one turn and disappear with its message on rollback."""
        def peer(ref):
            return {'type': 'response_item', 'payload': {'type': 'agent_message', 'id': ref,
                    'author': '/root/child', 'recipient': '/root',
                    'content': [{'type': 'input_text', 'text': 'agent output'}]}}

        def trigger(value):
            return {'type': 'inter_agent_communication_metadata', 'payload': {'trigger_turn': value}}

        rows = [event('task_started', turn_id='one'), trigger(True), peer('start'),
                message('next'), event('user_message', message='next'),
                trigger(False), peer('joined'), trigger(True), event('token_count'), peer('unpaired')]
        self.write(rows)
        view = self.adapter.transcript_view(self.session)
        self.assertEqual([(view.rows[i].label, view.rows[i].source) for i in (3, 4, 7, 10)],
                         [('prompt', 'peer'), ('mid_turn', None), ('mid_turn', 'peer'), ('response', None)])
        self.write(rows[:7] + [event('thread_rolled_back', num_turns=1)])
        view = self.adapter.transcript_view(self.session)
        self.assertEqual(view.history, (0, 1, 2, 3, 4, 5, 8))

    def test_rollbacks_abandon_native_turns_and_restore_the_prior_context_boundary(self):
        """Native rollback counts every ordinary input, including steers, while uncertain old boundaries must never delete a proven prompt."""
        rows = [event('task_started', turn_id='a'), message('first', id='first'), event('user_message', message='first'),
                {'type': 'compacted', 'payload': {'message': 'kept summary'}}, event('task_complete', turn_id='a'),
                event('task_started', turn_id='b'), message('second', id='second'), event('user_message', message='second'),
                {'type': 'compacted', 'payload': {'message': 'discarded summary'}}, event('task_complete', turn_id='b'),
                event('thread_rolled_back', num_turns=1)]
        self.write(rows)
        view = self.adapter.transcript_view(self.session)
        self.assertEqual([view.rows[i].ref for i in view.history if view.rows[i].label == 'prompt'], ['first'])
        self.assertNotIn(7, view.history)
        self.assertEqual(view.rows[view.history[view.context_from]].label, 'compaction')
        self.assertEqual(view.history[view.context_from], 4)
        self.assertEqual(view.history_version, 1)
        unknown = self.adapter.transcript_view(self.session, tip='not-stored')
        self.assertEqual((unknown.history, unknown.context_from, unknown.tip, unknown.gap),
                         (view.history, view.context_from, view.tip, None))
        old = self.adapter.transcript_view(self.session, tip='second')
        self.assertIn(7, old.history)
        self.assertNotIn(11, old.history)

        # Checked-release steer boundary and uncertain older input probes from review.
        captured = [json.loads(line) for line in (Path(__file__).parent / 'fixtures/codex/rollout-0.164.0.jsonl').read_text().splitlines()][:31]
        captured[0]['payload']['id'] = self.native
        for count in (1, 2):
            with self.subTest(native_inputs_removed=count):
                value = [*captured, event('thread_rolled_back', num_turns=count)]
                self.path.write_text(''.join(json.dumps(row) + '\n' for row in value))
                result = self.adapter.transcript_view(self.session)
                self.assertEqual(result.source.state, 'supported')
                self.assertNotIn(19, result.history)
                self.assertEqual(12 in result.history, count == 1)
        provenance = {'content_item_metadata': [{'provenance': {'type': 'user'}}]}
        for name, injected in [
                ('inherited ordinary input', {**message('copied', id='copied', internal_chat_message_metadata_passthrough=provenance),
                                              'metadata': {'inherited_user_message': True}}),
                ('non-triggering peer input', {'type': 'inter_agent_communication', 'payload': {
                    'id': 'peer', 'author': '/sender', 'recipient': '/receiver', 'content': 'continue', 'trigger_turn': False}})]:
            with self.subTest(native_boundary=name):
                self.write([event('task_started', turn_id='one'), message('keep', id='keep',
                            internal_chat_message_metadata_passthrough=provenance), injected,
                            event('thread_rolled_back', num_turns=1)])
                result = self.adapter.transcript_view(self.session)
                self.assertEqual(result.source.state, 'supported')
                self.assertIn(2, result.history)
                self.assertNotIn(3, result.history)
        context_cases = [
            ('managed developer context', message('<managed_developer_instructions>ROLLED_BACK</managed_developer_instructions>', 'developer', id='context'), False, 'supported'),
            ('case-insensitive developer prefix', message(' \n<MANAGED_DEVELOPER_INSTRUCTIONS>ROLLED_BACK', 'developer', id='context'), False, 'supported'),
            ('mixed developer message', message('', 'developer', id='context', content=[
                {'type': 'input_text', 'text': 'persistent developer text'},
                {'type': 'input_text', 'text': '<model_switch>changed</model_switch>'}]), False, 'supported'),
            ('environment user context', message('<environment_context>ROLLED_BACK</environment_context>', id='context',
                internal_chat_message_metadata_passthrough={'content_item_metadata': [{'provenance': {'type': 'harness'}}]}), False, 'supported'),
            ('external user context', message('<external_context>ROLLED_BACK</external_context>', id='context'), False, 'supported'),
            ('legacy environment user context', message('<environment_context>ROLLED_BACK</environment_context>', id='context'), False, 'supported'),
            ('opaque checkpoint ending in context', {'type': 'compacted', 'payload': {'message': 'summary',
                'replacement_history': [message('<managed_developer_instructions>context</managed_developer_instructions>', 'developer')['payload']]}}, None, 'error'),
            ('opaque checkpoint filtered system tail', {'type': 'compacted', 'payload': {'message': 'summary',
                'replacement_history': [message('<managed_developer_instructions>context</managed_developer_instructions>', 'developer')['payload'],
                                        message('filtered', 'system')['payload']]}}, None, 'error'),
            ('unknown model membership', {'type': 'response_item', 'payload': {}}, None, 'error'),
            ('checkpoint with unknown message shape', {'type': 'compacted', 'payload': {'message': 'summary',
                'replacement_history': [{'type': 'message'}]}}, None, 'error'),
            ('checkpoint ending in a response', {'type': 'compacted', 'payload': {'message': 'summary',
                'replacement_history': [message('summary response', 'assistant')['payload']]}}, True, 'supported'),
            ('persistent developer text', message('keep persistent developer instructions', 'developer', id='context'), True, 'supported'),
            ('unknown user context', message('<opaque_context>unknown</opaque_context>', id='context',
                internal_chat_message_metadata_passthrough={'content_item_metadata': [{'provenance': {'type': 'harness'}}]}), None, 'error'),
            ('malformed developer content', message('', 'developer', id='context', content={'unknown': 'shape'}), None, 'error'),
        ]
        for name, context_row, retained, state in context_cases:
            with self.subTest(pre_input_context=name):
                self.write([event('task_started', turn_id='a'), message('A', id='a',
                            internal_chat_message_metadata_passthrough=provenance), message('answer A', 'assistant', id='answer'),
                            context_row, event('task_started', turn_id='b'), message('B', id='b',
                            internal_chat_message_metadata_passthrough=provenance), message('answer B', 'assistant'),
                            event('thread_rolled_back', num_turns=1)])
                result = self.adapter.transcript_view(self.session)
                self.assertEqual(result.source.state, state)
                if state == 'supported':
                    self.assertEqual(4 in result.history, retained)
                    self.assertIn(2, result.history)
                    self.assertNotIn(6, result.history)
                else:
                    self.assertEqual(result.rows, ())
        for name, filtered, retained in [
                ('system message', message('filtered system record', 'system'), False),
                ('unowned configuration', {'type': 'response_item', 'payload': {'type': 'configuration_update', 'reasoning': {'effort': 'low'}}}, False),
                ('compaction trigger', {'type': 'response_item', 'payload': {'type': 'compaction_trigger'}}, False),
                ('native Other', {'type': 'response_item', 'payload': {'type': 'other'}}, False),
                ('owned configuration barrier', {'type': 'response_item', 'payload': {'type': 'configuration_update', 'reasoning': {'effort': 'low'}},
                                                 'metadata': {'harness_authored_configuration': True}}, True)]:
            with self.subTest(native_model_membership=name):
                self.write([message('A', id='a', internal_chat_message_metadata_passthrough=provenance),
                            message('answer A', 'assistant'),
                            message('<managed_developer_instructions>ROLLED_BACK</managed_developer_instructions>', 'developer', id='context'),
                            filtered, message('B', id='b', internal_chat_message_metadata_passthrough=provenance),
                            message('answer B', 'assistant'), event('thread_rolled_back', num_turns=1)])
                result = self.adapter.transcript_view(self.session)
                self.assertEqual(result.source.state, 'supported')
                self.assertEqual(3 in result.history, retained)
        with self.subTest(ambiguous_model_membership=True):
            self.write([message('A', id='a', internal_chat_message_metadata_passthrough=provenance),
                        message('answer A', 'assistant'),
                        message('<managed_developer_instructions>context</managed_developer_instructions>', 'developer'),
                        {'type': 'response_item', 'payload': {'type': 'configuration_update', 'reasoning': {'effort': 'low'}},
                         'metadata': {'harness_authored_configuration': False}},
                        message('B', id='b', internal_chat_message_metadata_passthrough=provenance),
                        event('thread_rolled_back', num_turns=1)])
            self.path.write_text(self.path.read_text().replace('"harness_authored_configuration": false',
                '"harness_authored_configuration": false, "harness_authored_configuration": true'))
            self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        with self.subTest(unknown_legacy_context_echo=True):
            opaque = '<opaque_context>unknown</opaque_context>'
            self.write([message('A', id='a', internal_chat_message_metadata_passthrough=provenance),
                        message('answer A', 'assistant'), message(opaque, id='unknown'),
                        event('user_message', message=opaque),
                        message('B', id='b', internal_chat_message_metadata_passthrough=provenance),
                        event('thread_rolled_back', num_turns=1)])
            self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        for barrier in (False, True):
            with self.subTest(context_prefix_or_barrier=barrier):
                context_row = message('<managed_developer_instructions>context</managed_developer_instructions>', 'developer', id='context')
                if barrier:
                    self.write([message('A', id='a', internal_chat_message_metadata_passthrough=provenance),
                                context_row, {'type': 'response_item', 'payload': {'type': 'function_call_output', 'id': 'barrier', 'call_id': 'call', 'output': 'ok'}},
                                message('B', id='b', internal_chat_message_metadata_passthrough=provenance),
                                event('thread_rolled_back', num_turns=1)])
                    context_index = 2
                else:
                    self.write([context_row, message('A', id='a', internal_chat_message_metadata_passthrough=provenance),
                                event('thread_rolled_back', num_turns=1)])
                    context_index = 1
                result = self.adapter.transcript_view(self.session)
                self.assertEqual(result.source.state, 'supported')
                self.assertIn(context_index, result.history)
        self.write([event('task_started', turn_id='a'), message('first', id='first'),
                    event('user_message', message='first'), event('task_complete', turn_id='a'),
                    event('task_started', turn_id='b'), message('uncertain', id='unknown'),
                    event('thread_rolled_back', num_turns=1)])
        uncertain = self.adapter.transcript_view(self.session)
        self.assertEqual(uncertain.source.state, 'error')
        self.assertEqual(uncertain.rows, ())
        self.assertIsNone(self.adapter.transcript_readable(self.session))

    def test_body_reads_refuse_rewrites_and_copies_must_agree_on_every_preceding_byte(self):
        """An earlier same-length edit or divergent archive must never mix bodies with an old cursor's facts."""
        self.write([message('first', id='one'), message('second', 'assistant', id='two')])
        original = self.path.read_bytes()
        view = self.adapter.transcript_view(self.session)
        self.path.write_bytes(original + (json.dumps(event('task_complete', turn_id='t')) + '\n').encode())
        appended = self.adapter.transcript_view(self.session)
        self.assertEqual([fact.position for fact in appended.rows[:3]], [fact.position for fact in view.rows])
        result = self.adapter.transcript_bodies(self.session, view, [1], max_bytes=1 << 20)
        result[0]['payload']['role'] = 'changed'
        self.assertEqual(self.adapter.transcript_bodies(self.session, view, [1], max_bytes=1 << 20)[0]['payload']['role'], 'user')
        self.assertEqual(self.adapter.transcript_bodies(self.session, view, [1], max_bytes=1), [None])
        real_open = t.open_regular
        for phase, changed in [('replace before body open', True), ('truncate after selected read', True),
                               ('change selected bytes before body open', True), ('append before body open', False),
                               ('append after selected read', False), ('rewrite plus growth before body open', True),
                               ('rewrite plus growth after selected read', True)]:
            with self.subTest(phase):
                tail = (json.dumps(event('future')) + '\n').encode() if phase == 'truncate after selected read' else b''
                self.path.write_bytes(original + tail)
                calls = []
                def append_row():
                    with self.path.open('ab') as handle:
                        handle.write((json.dumps(event('future')) + '\n').encode())
                class ChangingBody:
                    def __init__(inner, handle):
                        inner.handle = handle
                        inner.changed = False
                    def __enter__(inner):
                        return inner
                    def __exit__(inner, *args):
                        inner.handle.close()
                    def fileno(inner):
                        return inner.handle.fileno()
                    def seek(inner, offset):
                        return inner.handle.seek(offset)
                    def read(inner, size):
                        line = inner.handle.read(size)
                        if not inner.changed:
                            inner.changed = True
                            if phase == 'truncate after selected read':
                                self.path.write_bytes(original)
                            elif phase == 'rewrite plus growth after selected read':
                                self.path.write_bytes(original.replace(b'first', b'other'))
                                append_row()
                            else:
                                append_row()
                        return line
                def change_during_read(path):
                    calls.append(path)
                    if len(calls) == 2:
                        if phase == 'replace before body open':
                            self.path.rename(self.path.with_name('replaced-kept'))
                            self.path.write_bytes(original)
                        elif phase == 'change selected bytes before body open':
                            self.path.write_bytes(original.replace(b'second', b'other!'))
                        elif phase == 'rewrite plus growth before body open':
                            self.path.write_bytes(original.replace(b'first', b'other'))
                            append_row()
                        elif phase == 'append before body open':
                            append_row()
                        else:
                            return ChangingBody(real_open(path))
                    return real_open(path)
                with patch.object(t, 'open_regular', change_during_read):
                    if changed:
                        with self.assertRaises(TranscriptRowsChanged):
                            self.adapter.transcript_bodies(self.session, view, [2], max_bytes=1 << 20)
                    else:
                        result = self.adapter.transcript_bodies(self.session, view, [2], max_bytes=1 << 20)
                        self.assertEqual(result[0]['payload']['id'], 'two')
                self.path.with_name('replaced-kept').unlink(missing_ok=True)
        self.path.write_bytes(original)
        self.path.write_bytes(self.path.read_bytes().replace(b'first', b'other'))
        with self.assertRaises(TranscriptRowsChanged):
            self.adapter.transcript_bodies(self.session, view, [2], max_bytes=1 << 20)
        archive = self.home / 'archived_sessions' / self.path.name
        archive.parent.mkdir()
        archive.write_bytes(original)
        os.utime(archive, (1, 1))
        self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        self.assertIsNone(self.adapter.transcript_readable(self.session))
        self.path.write_bytes(original + b'{"unfinished":')
        view = self.adapter.transcript_view(self.session)
        self.assertEqual((view.source.state, len(view.rows)), ('supported', 3))
        self.assertEqual(self.adapter.transcript_bodies(self.session, view, [2], max_bytes=1 << 20)[0]['payload']['id'], 'two')

        for name, damaged in [
                ('duplicate output', b'{"type":"response_item","payload":{"type":"function_call_output","call_id":"call","output":"first","output":"second"}}\n'),
                ('missing record type', b'{"unexpected":"object"}\n')]:
            with self.subTest(unreadable_body=name):
                self.path.write_bytes(original + damaged)
                damaged_view = self.adapter.transcript_view(self.session)
                self.assertEqual(damaged_view.source.state, 'supported')
                self.assertEqual((damaged_view.rows[-1].kind, damaged_view.rows[-1].label), ('unreadable', 'meta'))
                self.assertEqual(self.adapter.transcript_bodies(self.session, damaged_view, [3], max_bytes=1 << 20), [None])

    def segment(self, rows, *, base=None, rollout=None):
        path = self.path.with_stem(f'{self.path.stem}_{rollout}') if rollout else self.path
        header = {'type': 'session_meta', 'payload': {'id': self.native, 'history_mode': 'paginated'}}
        if base:
            header['payload']['history_base'] = base
        first = base['end_ordinal_exclusive'] if base else 0
        lines = [json.dumps(dict(row, ordinal=i), ensure_ascii=False).encode() + b'\n'
                 for i, row in enumerate([header, *rows], first)]
        path.write_bytes(b''.join(lines))
        return path, {'thread_id': rollout or self.native, 'end_ordinal_exclusive': first + len(lines),
                      'end_byte_offset': path.stat().st_size}

    def select_rollout(self, active, directory=None):
        connection = sqlite3.connect((directory or self.home) / 'state_5.sqlite')
        self.addCleanup(connection.close)
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute('CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT)')
        connection.execute('INSERT INTO threads VALUES (?, ?)', (self.native, str(active)))
        connection.commit()
        return connection

    def test_revert_retains_exact_ancestor_ranges_and_positions(self):
        """A second rewind can retain part of a previous replacement and leave newer discarded branches."""
        from codex_compression import compress

        def turn(key):
            return [event('task_started', turn_id=key), message(key, id=key),
                    event('user_message', message=key), event('task_complete', turn_id=key)]

        _, first = self.segment(turn('α'))
        self.segment(turn('α') + turn('discarded'))
        before = t.view(self.session)
        middle = str(uuid4())
        path, second = self.segment(turn('kept'), base=first, rollout=middle)
        self.segment(turn('kept') + turn('gone'), base=first, rollout=middle)
        active, _ = self.segment(turn('last'), base=second, rollout=str(uuid4()))
        unused, _ = self.segment(turn('unused'), base=first, rollout=str(uuid4()))
        os.utime(active, (1, 1))
        self.select_rollout(active)
        for ancestor in (self.path, path):
            ancestor.with_suffix('.jsonl.zst').write_bytes(compress(ancestor.read_bytes()))
            ancestor.unlink()
        view = self.adapter.transcript_view(self.session)
        self.assertEqual(view.source.state, 'supported')
        self.assertTrue(t.readable(self.session))
        self.assertEqual(view.rows[:5], before.rows[:5])
        def prompts(selection):
            return [selection.rows[i].preview for i in selection.history if selection.rows[i].label == 'prompt']

        self.assertEqual(prompts(view), ['α', 'kept', 'last'])
        self.assertCountEqual([row.preview for row in view.rows if row.label == 'prompt'],
                              ['α', 'discarded', 'kept', 'gone', 'last', 'unused'])
        self.assertEqual(view.source.size, first['end_byte_offset'] + second['end_byte_offset'] + active.stat().st_size)
        active_rows = view.history
        indexes = [12, 2, 5, 7, 12]
        rows = t.bodies(self.session, view, [active_rows[i] for i in indexes], max_bytes=1 << 20)
        self.assertEqual([row['ordinal'] for row in rows], indexes)
        self.assertEqual(rows[2]['payload']['history_base'], first)
        self.assertEqual(rows[1]['payload']['id'], 'α')
        self.assertEqual(t.bodies(self.session, before, [6], max_bytes=1 << 20)[0]['payload']['id'], 'discarded')
        groups = tuple(NormalizedTurnSlice(id=str(i), kind='prompt', row_indexes=active_rows[i:i + 5])
                       for i in (0, 5, 10))
        page = self.adapter.to_normalized(NormalizeReadRequest(session=self.session, turns=groups, view=view))
        self.assertEqual([turn.entries[0].body.parts[0].text for turn in page.turns], ['α', 'kept', 'last'])
        for tip, expected in [('discarded', ['α', 'discarded']), ('gone', ['α', 'kept', 'gone']),
                              ('unused', ['α', 'unused'])]:
            with self.subTest(tip=tip):
                self.assertEqual(prompts(t.view(self.session, tip=tip)), expected)
        unused.write_bytes(b'invalid header\n')
        current = t.view(self.session)
        self.assertEqual(prompts(current), ['α', 'kept', 'last'])
        self.assertNotIn('unused', [row.ref for row in current.rows])
        self.assertFalse(path.exists())

    def test_revert_resumes_a_follower_at_the_retained_prefix(self):
        """A discarded row and turn stay addressable by their old cursors after the selected branch changes."""
        agent = self.root / 'state' / 'agents' / self.session.agent_id
        write(agent / 'properties.json', {'id': agent.name, 'name': 'worker', 'harness': 'codex',
              'workspace': str(self.work), 'native_session_id': self.native, 'native_session_home': str(self.home)})
        write(agent / 'runtime.json', {'launch_id': str(uuid4()), 'state': 'running', 'status': 'idle'})

        def turn(ref):
            return [event('task_started', turn_id=ref), message(ref, id=ref),
                    event('user_message', message=ref), event('task_complete', turn_id=ref)]

        _, base = self.segment(turn('kept'))
        self.segment(turn('kept') + turn('discarded'))
        old_rows = core.rows(self.root, agent, history=True, bodies=False)
        old_turns = core.turns(self.root, agent)
        kept = next(row.cursor for row in old_rows.rows if row.ref == 'kept')
        replacement, _ = self.segment(turn('replacement'), base=base, rollout=str(uuid4()))
        self.select_rollout(replacement)
        for read, cursor, key in ((core.rows, old_rows.next, 'rows'),
                                  (core.turns, old_turns.next, 'turns')):
            with self.subTest(read=key), self.assertRaises(core.Changed) as result:
                read(self.root, agent, after=cursor, **({'history': True, 'bodies': False} if key == 'rows' else {}))
            self.assertEqual(result.exception.reason, 'diverged')
            self.assertIsNotNone(result.exception.resume)
            page = read(self.root, agent, after=result.exception.resume,
                        **({'history': True, 'bodies': False} if key == 'rows' else {}))
            refs = ([row.ref for row in page.rows if row.ref] if key == 'rows'
                    else [item.id for item in page.turns])
            self.assertEqual(refs, ['replacement'] if key == 'rows' else ['kept', 'replacement'], key)
        page = core.rows(self.root, agent, history=True, bodies=False)
        self.assertEqual(next(row.cursor for row in page.rows if row.ref == 'kept'), kept)
        self.assertEqual([turn.id for turn in core.turns(self.root, agent, tip='discarded').turns if turn.kind == 'prompt'],
                         ['kept', 'discarded'])

        # Native refs can be reused after a rewind. A cursor still knows
        # which physical occurrence was discarded.
        rotated = turn('replacement')
        rotated[1]['payload']['id'] = 'discarded'
        self.segment(rotated, base=base, rollout=t._rollout_id(replacement, self.native))
        with self.assertRaises(core.Changed) as ambiguous:
            core.rows(self.root, agent, after=old_rows.next, history=True, bodies=False)
        self.assertEqual(ambiguous.exception.reason, 'diverged')
        resumed = core.rows(self.root, agent, after=ambiguous.exception.resume, history=True)
        prompts = [row.data['payload']['content'][0]['text'] for row in resumed.rows if row.label == 'prompt']
        self.assertEqual(prompts, ['replacement'])

        chosen = core.turns(self.root, agent, tip='discarded')
        self.assertEqual([turn.preview for turn in chosen.turns if turn.kind == 'prompt'], ['kept', 'replacement'])

        real_view = t.view
        original = self.path.read_bytes()
        for missing in (True, False):
            def unavailable_exact(session, *, tip=None, reader=None):
                if isinstance(tip, TranscriptPositionTip):
                    if missing:
                        # The row disappears after the front view has been loaded.
                        self.path.write_bytes(original[:base['end_byte_offset']])
                    else:
                        # A provider that returns the current branch proves no old position.
                        tip = None
                return real_view(session, tip=tip, reader=reader)

            with self.subTest(missing=missing):
                self.path.write_bytes(original)
                with patch.object(t, 'view', side_effect=unavailable_exact):
                    with self.assertRaises(core.Changed) as result:
                        core.rows(self.root, agent, after=old_rows.next, history=True, bodies=False)
                self.assertEqual((result.exception.reason, result.exception.resume), ('diverged', None))

        # If the old row vanished before this read began, the matching ref
        # now belongs only to the replacement. It cannot recover the old cursor.
        for retained_base in (base, None):
            with self.subTest(retained_base=retained_base is not None):
                self.path.write_bytes(original[:base['end_byte_offset']])
                if retained_base is None:
                    self.path.unlink()
                self.segment(rotated, base=retained_base, rollout=t._rollout_id(replacement, self.native))
                with self.assertRaises(core.Changed) as result:
                    core.rows(self.root, agent, after=old_rows.next, history=True, bodies=False)
                self.assertEqual((result.exception.reason, result.exception.resume), ('rewritten', None))

    def test_history_end_can_follow_an_append_before_a_discarded_raw_tail(self):
        """The raw tail can be on a sibling that sorts after the selected rollout."""
        agent = self.root / 'state' / 'agents' / self.session.agent_id
        write(agent / 'properties.json', {'id': agent.name, 'name': 'worker', 'harness': 'codex',
              'workspace': str(self.work), 'native_session_id': self.native, 'native_session_home': str(self.home)})
        write(agent / 'runtime.json', {'launch_id': str(uuid4()), 'state': 'running', 'status': 'idle'})

        def turn(ref):
            return [event('task_started', turn_id=ref), message(ref, id=ref),
                    event('user_message', message=ref), event('task_complete', turn_id=ref)]

        _, base = self.segment(turn('kept'))
        active_id = '12345678-0000-4000-8000-000000000001'
        discarded_id = '12345678-0000-4000-8000-000000000002'
        active, _ = self.segment(turn('present'), base=base, rollout=active_id)
        db = self.select_rollout(active)
        header = core.rows(self.root, agent, kinds=('session_meta',), bodies=False).rows[-1].cursor
        old = core._unpack(header, core.CURSOR_PREFIX)
        old['p'] = old['p'].rsplit(':', 1)[0]
        old_header = core._pack(core.CURSOR_PREFIX, old)

        discarded, _ = self.segment(turn('discarded'), base=base, rollout=discarded_id)
        db.execute('UPDATE threads SET rollout_path = ?', (str(discarded),))
        db.commit()
        with self.assertRaises(core.Changed) as ambiguous:
            core.rows(self.root, agent, after=old_header, bodies=False)
        self.assertEqual((ambiguous.exception.reason, ambiguous.exception.resume), ('rewritten', None))
        raw = core.rows(self.root, agent, after=header, labels=('prompt',), bodies=False)
        self.assertEqual([row.ref for row in raw.rows], ['present', 'discarded'])

        db.execute('UPDATE threads SET rollout_path = ?', (str(active),))
        db.commit()
        view = t.view(self.session)
        self.assertLess(view.history[-1], len(view.rows) - 1)
        info = core.info(self.root, agent)
        self.assertEqual(info.state, 'supported')  # The sibling headers have identical bytes.
        end = info.end
        page = core.rows(self.root, agent, history=True, bodies=False, labels=('prompt',))
        token = core._unpack(page.next, core.CURSOR_PREFIX)
        token['p'] = token['p'].rsplit(':', 1)[0]
        old_cursor = core._pack(core.CURSOR_PREFIX, token)

        self.segment(turn('present') + turn('arrived'), base=base, rollout=active_id)
        for cursor in (end, old_cursor):
            following = core.rows(self.root, agent, after=cursor, history=True, bodies=False, labels=('prompt',))
            self.assertEqual([row.ref for row in following.rows], ['arrived'])
        self.assertEqual([turn.id for turn in core.turns(self.root, agent, after=end).turns], ['arrived'])
        self.assertEqual(core.rows(self.root, agent, after=end, bodies=False).rows, ())
        raw_tail = core.rows(self.root, agent, before=end, labels=('prompt',), limit=1, bodies=False)
        self.assertEqual([row.ref for row in raw_tail.rows], ['discarded'])

        db.execute('UPDATE threads SET rollout_path = ?', (str(discarded),))
        db.commit()
        with self.assertRaises(core.Changed) as changed:
            core.rows(self.root, agent, after=end, history=True, bodies=False)
        self.assertEqual(changed.exception.reason, 'diverged')
        followed = core.rows(self.root, agent, after=changed.exception.resume, history=True,
                             labels=('prompt',), bodies=False)
        self.assertEqual([row.ref for row in followed.rows], ['discarded'])

    def test_original_and_reset_do_not_share_an_old_raw_cursor(self):
        """Identical original and reset headers cannot recover an unqualified physical boundary."""
        agent = self.root / 'state' / 'agents' / self.session.agent_id
        write(agent / 'properties.json', {'id': agent.name, 'name': 'worker', 'harness': 'codex',
              'workspace': str(self.work), 'native_session_id': self.native, 'native_session_home': str(self.home)})
        write(agent / 'runtime.json', {'launch_id': str(uuid4()), 'state': 'running', 'status': 'idle'})
        self.segment([message('original', id='original')])
        header = core.rows(self.root, agent, kinds=('session_meta',), bodies=False).rows[0].cursor
        old = core._unpack(header, core.CURSOR_PREFIX)
        if old['p'].count(':') == 2:
            old['p'] = old['p'].rsplit(':', 1)[0]
        old_header = core._pack(core.CURSOR_PREFIX, old)

        reset, _ = self.segment([message('reset', id='reset')], rollout=str(uuid4()))
        self.select_rollout(reset)
        with self.assertRaises(core.Changed) as ambiguous:
            core.rows(self.root, agent, after=old_header, bodies=False)
        self.assertEqual((ambiguous.exception.reason, ambiguous.exception.resume), ('rewritten', None))
        raw = core.rows(self.root, agent, after=header, kinds=('response_item/message',), bodies=False)
        self.assertEqual([row.ref for row in raw.rows], ['original', 'reset'])

    def test_revert_reuses_only_the_verified_chain(self):
        """Repeated body reads must not rebuild every position or reuse a changed ancestor."""
        _, base = self.segment([message('old')])
        self.segment([message('old'), message('discarded')])
        path, _ = self.segment([message('child')], base=base, rollout=str(uuid4()))
        self.select_rollout(path)
        self.addCleanup(setattr, t, '_last_chain', None)
        segments, first = t.snapshot(self.session, str(self.home))
        fresh, second = t.snapshot(self.session, str(self.home))
        self.assertIs(first, second)
        self.assertIsNot(segments[0], fresh[0])
        view = t.view(self.session)
        self.assertEqual(view.rows[-1].position, first[-1].fact.position)
        self.assertEqual(t.bodies(self.session, view, [view.history[-1]], max_bytes=4096)[0]['ordinal'], 3)

        self.segment([message('new'), message('discarded')])
        changed = t.view(self.session)
        self.assertNotEqual(changed.rows[-1].position, first[-1].fact.position)
        with self.assertRaises(TranscriptRowsChanged):
            t.bodies(self.session, view, [view.history[-1]], max_bytes=4096)
        with patch.object(t, 'MAX_ROWS', 3), patch.object(t, '_last_chain', None):
            self.assertEqual(t.view(self.session).rows, changed.rows)
            self.assertIsNone(t._last_chain)

    def test_revert_requires_matching_ordinals_bytes_and_owner(self):
        """Neither a malformed parent pointer nor a byte offset inside a row can authorize a prefix."""
        _, base = self.segment([message('kept')])
        child = str(uuid4())
        path, _ = self.segment([], base=base, rollout=child)
        self.assertEqual(t.view(self.session).source.state, 'error')  # No committed selection.
        self.select_rollout(path)
        for change in ({'end_byte_offset': base['end_byte_offset'] - 1}, {'end_byte_offset': True},
                       {'end_ordinal_exclusive': 3}, {'end_ordinal_exclusive': False},
                       {'thread_id': str(uuid4())}, {'thread_id': child}):
            with self.subTest(change=change):
                self.segment([], base={**base, **change}, rollout=child)
                self.assertEqual(t.view(self.session).source.state, 'error')
                self.assertIsNone(t.readable(self.session))
        self.segment([], base=base, rollout=child)
        original = self.path.read_bytes()
        for source, target in ((b'"ordinal": 1', b'"ordinal": 8'), (self.native.encode(), str(uuid4()).encode())):
            self.path.write_bytes(original.replace(source, target))
            self.assertEqual(t.view(self.session).source.state, 'error')
        self.path.write_bytes(original)
        self.assertEqual(t.view(self.session).source.state, 'supported')
        self.path.unlink()
        self.assertEqual(t.view(self.session).source.state, 'error')

    def test_legacy_history_never_depends_on_unrelated_state(self):
        """A legacy rollout cannot be reverted and remains readable even when the state DB is corrupt."""
        (self.home / 'state_5.sqlite').write_bytes(b'not a database')
        self.write([message('kept')])
        implicit = self.path.read_bytes()
        for data in (implicit, implicit.replace(b'"cli_version":', b'"history_mode":"legacy","cli_version":')):
            self.path.write_bytes(data)
            with patch.object(t.transcript_state, 'selected', side_effect=AssertionError('Unexpected SQLite read')):
                view = t.view(self.session)
                self.assertEqual(len(view.rows), 2)
                self.assertEqual(t.bodies(self.session, view, [1], max_bytes=4096), [message('kept')])
        self.segment([message('paginated')])
        self.assertEqual(t.view(self.session).source.state, 'error')

    def test_revert_bounds_combined_database_and_wal_before_copy(self):
        """A large state snapshot cannot exhaust disk or expose the original when selection fails."""
        self.segment([message('discarded')])
        db = self.home / 'state_5.sqlite'
        wal = self.home / 'state_5.sqlite-wal'
        with db.open('wb') as handle:
            handle.truncate(4 << 30)
        wal.write_bytes(b'x')
        state = t.transcript_state
        with patch.object(state, 'TemporaryDirectory', side_effect=AssertionError('Unexpected copy')):
            self.assertEqual(t.view(self.session).source.state, 'error')
            db.write_bytes(b'x' * 100)
            with patch.object(state, 'MAX_STATE_BYTES', 100):
                self.assertEqual(t.view(self.session).source.state, 'error')

    def test_revert_deadline_covers_copy_and_sql_query(self):
        """Time limits must interrupt both private copies and unindexed lookups without a core reader."""
        state = t.transcript_state
        self.segment([message('discarded')])
        writer = self.select_rollout(self.path)
        copy = state._copy
        with patch.object(state, 'time') as clock, patch.object(state, '_query') as query:
            clock.monotonic.return_value = 0

            def expire(*args):
                clock.monotonic.return_value = state.MAX_STATE_SECONDS
                return copy(*args)

            with patch.object(state, '_copy', side_effect=expire):
                self.assertEqual(t.view(self.session).source.state, 'error')
            query.assert_not_called()

        writer.execute('DROP TABLE threads')
        writer.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT)')
        writer.executemany('INSERT INTO threads VALUES (?, ?)', [('other', 'unused')] * 3000)
        writer.commit()
        writer.close()
        with self.assertRaisesRegex(sqlite3.OperationalError, 'interrupted'):
            state._query(self.home / 'state_5.sqlite', self.native, lambda: None, 0, immutable=True)

    def test_revert_missing_active_never_restores_discarded_tail(self):
        """A surviving original can look complete even after the selected replacement disappeared."""
        _, base = self.segment([message('kept')])
        self.segment([message('kept'), message('discarded')])
        original = t.view(self.session)
        self.assertEqual(len(original.rows), 3)
        child, _ = self.segment([message('new')], base=base, rollout=str(uuid4()))
        db = self.select_rollout(child)
        self.assertEqual(len(t.view(self.session).history), 4)
        child.unlink()
        self.assertEqual(t.view(self.session).source.state, 'error')
        with self.assertRaises(TranscriptRowsChanged):
            t.bodies(self.session, original, [2], max_bytes=1 << 20)
        db.execute('DELETE FROM threads')
        db.commit()
        self.assertEqual(t.view(self.session), original)

    def test_revert_uses_selected_file_even_with_a_newer_archive(self):
        """A newer mtime on an archive does not supersede a committed selection or excuse conflicting bytes."""
        _, base = self.segment([message('kept')])
        child, _ = self.segment([message('new')], base=base, rollout=str(uuid4()))
        self.select_rollout(child)
        archive = self.home / 'archived_sessions' / child.name
        archive.parent.mkdir()
        archive.write_bytes(child.read_bytes())
        os.utime(child, (1, 1))
        view = t.view(self.session)
        self.assertEqual(len(view.rows), 4)
        self.assertEqual(t.bodies(self.session, view, [3], max_bytes=4096)[0]['ordinal'], 3)
        archive.write_bytes(child.read_bytes().replace(b'new', b'bad'))
        self.assertEqual(t.view(self.session).source.state, 'error')

    def test_revert_last_writer_can_close_before_sqlite_connect(self):
        """SQLite can create WAL and SHM files on a read-only connection after the last writer exits."""
        _, base = self.segment([message('kept')])
        child, _ = self.segment([message('new')], base=base, rollout=str(uuid4()))
        db = self.select_rollout(child)
        connect = sqlite3.connect

        def close_before_open(*args, **kwargs):
            db.close()
            return connect(*args, **kwargs)

        with patch.object(sqlite3, 'connect', side_effect=close_before_open) as opened:
            self.assertEqual(len(t.view(self.session).rows), 4)
        self.assertTrue(opened.called)
        self.assertEqual(list(self.home.glob('state_5.sqlite-*')), [])
        self.assertEqual(len(t.view(self.session).rows), 4)

    def test_revert_uses_recorded_state_and_only_verified_candidates(self):
        """A service can keep SQLite elsewhere, but its pointer must never expand the reader's scope."""
        from multiverse.harnesses.types import NativeEndpoint, NativeServiceHandle, ServiceIdentity
        directory = self.work / 'state #1'
        directory.mkdir()
        service = NativeServiceHandle(ServiceIdentity('codex', {'CODEX_HOME': str(self.home),
                                                                'CODEX_SQLITE_HOME': str(directory)}),
                                      NativeEndpoint('unix-json', 'unused'))
        session = replace(self.session, service=service)
        _, base = self.segment([message('kept')])
        child, _ = self.segment([message('new')], base=base, rollout=str(uuid4()))
        self.select_rollout(self.path)
        db = self.select_rollout(child, directory)
        self.assertEqual(len(t.view(self.session).history), 2)
        self.assertEqual(len(t.view(session).history), 4)
        outside = directory / child.name
        outside.write_bytes(child.read_bytes())
        db.execute('UPDATE threads SET rollout_path = ?', (str(outside),))
        db.commit()
        self.assertEqual(t.view(session).source.state, 'error')

    def test_revert_switch_and_ancestor_rewrite_invalidate_child_reads(self):
        """The selected child bytes alone cannot prove which earlier conversation they follow."""
        _, base = self.segment([message('first')])
        child, _ = self.segment([message('last')], base=base, rollout=str(uuid4()))
        empty, _ = self.segment([], rollout=str(uuid4()))
        db = self.select_rollout(child)
        view = t.view(self.session)
        self.assertEqual(len(view.history), 4)
        original = self.path.read_bytes()
        self.path.write_bytes(original.replace(b'first', b'other'))
        with self.assertRaises(TranscriptRowsChanged):
            t.bodies(self.session, view, [view.history[-1]], max_bytes=1 << 20)
        self.path.write_bytes(original)
        real = t.read_bodies

        def switched(*args):
            real(*args)
            db.execute('UPDATE threads SET rollout_path = ?', (str(empty),))
            db.commit()

        with patch.object(t, 'read_bodies', side_effect=switched):
            with self.assertRaises(TranscriptRowsChanged):
                t.bodies(self.session, view, [view.history[-1]], max_bytes=1 << 20)
        db.close()
        self.assertEqual(len(t.view(self.session).history), 1)
        self.assertFalse((self.home / 'state_5.sqlite-wal').exists())

    def test_paginated_positions_survive_index_reuse_append_and_header_change(self):
        """A cached first row must not leave the next row unqualified or qualify a rewritten legacy file."""
        Path(self.session.session_file).parent.mkdir()
        rows = [message('go'), event('user_message', message='go')]
        self.segment(rows)

        parse = t.entry

        def check_positions(suffix):
            view = self.adapter.transcript_view(self.session)
            offset, chain, logical = 0, '', []
            for line in self.path.read_bytes().splitlines(keepends=True):
                item = parse(line, offset, chain)
                offset, chain = offset + len(line), item.chain
                logical.append(item.fact.position)
            self.assertEqual([f.position for f in view.rows], [p + suffix for p in logical])
            self.assertEqual(view.position_aliases, tuple((p, i) for i, p in enumerate(logical)) if suffix else ())

        suffix = ':' + self.native
        check_positions(suffix)
        t._indexes.clear()
        with patch.object(t, 'entry', wraps=t.entry) as parsed:
            check_positions(suffix)
            parsed.assert_not_called()
        self.segment([*rows, message('added', 'assistant')])
        check_positions(suffix)
        self.write(rows)
        check_positions('')

    def test_saved_rollout_index_proves_prefix_before_reusing_rows(self):
        """A new reader skips proven rows, but a rewrite followed by an append changes the saved cursor."""
        directory = Path(self.session.session_file).parent
        directory.mkdir()
        saved = directory / 'codex-transcript-index.jsonl'
        body = 'prompt-prefix ' + 'p' * 200 + 'private-prompt-tail'
        self.write([message(body), event('user_message', message=body), {
            'type': 'response_item', 'payload': {'type': 'function_call_output',
                                                'output': 'private-tool-output'}}])
        class BriefReader:
            deadline = .5

            def check(self):
                pass

        with patch.object(t, 'time', create=True) as clock:
            clock.monotonic.return_value = 0
            brief = self.adapter.transcript_view(self.session, reader=BriefReader())
        self.assertEqual(brief.source.state, 'supported')
        self.assertFalse(saved.exists())
        t._indexes.clear()

        first = self.adapter.transcript_view(self.session)
        self.assertTrue(saved.is_file())
        data = saved.read_bytes()
        self.assertIn(b'prompt-prefix', data)
        self.assertNotIn(b'private-prompt-tail', data)
        self.assertNotIn(b'private-tool-output', data)

        def read_from_disk(expected_parses):
            t._indexes.clear()
            with patch.object(t, 'entry', wraps=t.entry) as parsed:
                view = self.adapter.transcript_view(self.session)
                self.assertEqual(parsed.call_count, expected_parses)
                return view

        self.assertEqual(read_from_disk(0), first)
        extra = json.dumps(message('added', 'assistant')).encode()
        with self.path.open('ab') as stream:
            stream.write(extra)
        self.assertEqual(read_from_disk(0), first)
        self.assertEqual(saved.read_bytes(), data)
        with self.path.open('ab') as stream:
            stream.write(b'\n')
        grown = read_from_disk(1)
        self.assertEqual(grown.rows[:-1], first.rows)
        self.assertEqual(len(grown.rows), len(first.rows) + 1)

        original = self.path.read_bytes()
        self.path.write_bytes(original.replace(b'prompt-prefix', b'edited-prefix') + extra + b'\n')
        changed = read_from_disk(len(grown.rows))
        self.assertEqual(changed.rows[1].preview[:13], 'edited-prefix')
        self.assertNotEqual(changed.rows[1].position, first.rows[1].position)
        self.assertEqual(changed.rows[0], first.rows[0])

        t._indexes.clear()
        with patch.object(t, 'time') as clock, patch.object(t.transcript_index, 'load') as load, \
                patch.object(t.transcript_index, 'save') as save:
            clock.monotonic.return_value = 0
            self.assertEqual(self.adapter.transcript_view(self.session, reader=BriefReader()), changed)
            load.assert_not_called()
            save.assert_not_called()

        for problem in ('checksum', 'truncated', 'oversized', 'link'):
            with self.subTest(problem=problem):
                valid = saved.read_bytes()
                if problem == 'checksum':
                    saved.write_bytes(valid.replace(b'edited-prefix', b'damage-prefix'))
                elif problem == 'truncated':
                    saved.write_bytes(valid[:-1])
                elif problem == 'oversized':
                    with saved.open('ab') as stream:
                        stream.truncate(t.transcript_index.MAX_BYTES + 1)
                else:
                    foreign = directory / 'foreign'
                    foreign.write_bytes(valid)
                    saved.unlink()
                    saved.symlink_to(foreign)
                self.assertEqual(read_from_disk(len(changed.rows)), changed)
                self.assertFalse(saved.is_symlink())
                self.assertEqual(saved.read_bytes(), valid)
                if problem == 'link':
                    self.assertEqual(foreign.read_bytes(), valid)

    def test_saved_compressed_index_still_checks_decoded_history(self):
        """A saved index cannot hide a corrupt or rewritten compressed archive."""
        from codex_compression import compress
        directory = Path(self.session.session_file).parent
        directory.mkdir()
        compressed = self.path.with_suffix('.jsonl.zst')
        self.write([message('before'), event('user_message', message='before')])
        data = self.path.read_bytes()
        compressed.write_bytes(compress(data))
        self.path.unlink()
        first = self.adapter.transcript_view(self.session)
        self.assertTrue((directory / 'codex-transcript-index.jsonl').is_file())

        t._indexes.clear()
        with patch.object(t, 'entry', wraps=t.entry) as parsed:
            self.assertEqual(self.adapter.transcript_view(self.session), first)
        parsed.assert_not_called()

        compressed.write_bytes(compress(data.replace(b'before', b'edited')))
        t._indexes.clear()
        changed = self.adapter.transcript_view(self.session)
        self.assertEqual(changed.rows[1].preview, 'edited')
        self.assertNotEqual(changed.rows[1].position, first.rows[1].position)

        with compressed.open('ab') as stream:
            stream.write(b'broken')
        t._indexes.clear()
        self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')

    def test_compressed_copies_preserve_logical_rows_bodies_and_plain_precedence(self):
        """Cold compressed history must preserve exact identity/cursors without writing a sibling or selecting stale compressed bytes over plain data."""
        from codex_compression import compress
        compressed = self.path.with_suffix('.jsonl.zst')
        for shape in ('single frame', 'multiple frames', 'empty frame', 'unknown size', 'native window', 'checksum', 'skippable', 'plain sibling'):
            with self.subTest(shape=shape):
                self.write([message('compressed prompt'), event('user_message', message='compressed prompt')])
                if shape == 'native window':
                    with self.path.open('a') as handle:
                        handle.write(json.dumps(event('padding', content='p' * (3 << 20))) + '\n')
                data = self.path.read_bytes()
                plain_view = self.adapter.transcript_view(self.session)
                if shape == 'multiple frames':
                    header, rest = data.split(b'\n', 1)
                    encoded = compress(header + b'\n') + compress(rest)
                else:
                    encoded = compress(data, content_size=shape != 'unknown size', checksum=shape == 'checksum')
                    if shape == 'skippable':
                        encoded = b'\x50\x2a\x4d\x18\x04\x00\x00\x00note' + encoded
                    if shape == 'empty frame':
                        encoded = compress(b'') + encoded
                compressed.write_bytes(encoded)
                if shape == 'plain sibling':
                    self.write([message('plain wins'), event('user_message', message='plain wins')])
                else:
                    self.path.unlink()
                before = {p.name: p.read_bytes() for p in self.path.parent.iterdir()}
                view = self.adapter.transcript_view(self.session)
                self.assertEqual(view.source.state, 'supported')
                if shape != 'plain sibling':
                    self.assertEqual(view.rows, plain_view.rows, 'Compression cannot change logical positions or row proofs')
                self.assertTrue(self.adapter.transcript_readable(self.session))
                self.assertEqual(self.adapter.navigation_target(self.session, self.native).state, 'ok')
                bodies = self.adapter.transcript_bodies(self.session, view, [1, 0, 2], max_bytes=1 << 20)
                self.assertEqual(bodies[0]['payload']['content'][0]['text'],
                                 'plain wins' if shape == 'plain sibling' else 'compressed prompt')
                self.assertEqual(bodies[1]['payload']['id'], self.native)
                self.assertEqual(view.rows[1].label, 'prompt')
                self.assertEqual({p.name: p.read_bytes() for p in self.path.parent.iterdir()}, before)
                compressed.unlink()

        self.write([message('old compressed')])
        compressed.write_bytes(compress(self.path.read_bytes()))
        self.path.unlink()
        real_open = t.open_regular
        def publish_plain(path):
            handle = real_open(path)
            self.write([message('new plain')])
            return handle
        with self.subTest(concurrent='plain winner appears'):
            with patch.object(t, 'open_regular', side_effect=publish_plain):
                self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
            latest = self.adapter.transcript_view(self.session)
            self.assertEqual(latest.source.state, 'supported')
            self.assertEqual(self.adapter.transcript_bodies(self.session, latest, [1], max_bytes=1 << 20)[0]
                             ['payload']['content'][0]['text'], 'new plain')
        self.path.unlink(missing_ok=True)
        class Expired(ValueError):
            pass
        class Budget:
            inside_header = False
            def check(self):
                if self.inside_header:
                    raise Expired('cancelled while checking compressed header')
        budget, real_header = Budget(), t._header
        def header_budget(*args, **kwargs):
            budget.inside_header = True
            try:
                return real_header(*args, **kwargs)
            finally:
                budget.inside_header = False
        with self.subTest(cancellation='compressed header'), patch.object(t, '_header', side_effect=header_budget):
            with self.assertRaises(Expired):
                self.adapter.transcript_view(self.session, reader=budget)

        self.write([message('keep')])
        encoded = compress(self.path.read_bytes())
        self.path.unlink()
        for name, data in (('truncated header', encoded[:5]), ('truncated data', encoded[:-1]),
                           ('corrupt header', b'bad!' + encoded[4:]),
                           ('unfinished trailing header', encoded + b'\x28\xb5'),
                           ('incomplete second frame', encoded + encoded[:-1])):
            with self.subTest(damaged_compression=name):
                compressed.write_bytes(data)
                self.assertEqual(self.adapter.session_storage_evidence(self.session, str(self.home)).state, 'unknown')
                self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
                self.assertIsNone(self.adapter.transcript_readable(self.session))
        compressed.write_bytes(encoded)
        with patch('multiverse.harnesses.codex.rollout.import_module', side_effect=ImportError('missing')):
            view = self.adapter.transcript_view(self.session)
            self.assertEqual(view.source.state, 'error')
            self.assertIn('Zstandard support is missing', view.source.reason)
            self.assertIn('Zstandard support is missing',
                          self.adapter.session_storage_evidence(self.session, str(self.home)).reason)
            self.assertIn('Zstandard support is missing', self.adapter.navigation_target(self.session, self.native).reason)
            self.write([message('plain needs no codec')])
            self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'supported')
            self.path.unlink()
        for setting in ('MAX_BLOCKS', 'MAX_LINE', 'MAX_BYTES', 'MAX_INPUT'):
            with self.subTest(bounded=setting), patch('multiverse.harnesses.codex.rollout.' + setting, 0):
                self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        with patch.object(t, 'MAX_ROWS', 0):
            t._indexes.clear()
            self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        from multiverse.harnesses.codex import rollout
        with self.assertRaises(rollout.RolloutError):
            with rollout.open_rollout(compressed) as handle:
                handle.read(0)  # Finish frame-header validation before exercising the encoded-read budget.
                with patch.object(rollout, 'MAX_INPUT', 0):
                    handle.read(1)
        self.write([message('x' * 2048)])
        compressed.write_bytes(compress(self.path.read_bytes()))
        self.path.unlink()
        with patch('multiverse.harnesses.codex.rollout.MAX_LINE', 1024):
            t._indexes.clear()
            self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        # A valid unknown-size frame can ask for an unreasonable decoder window.
        self.write([message('window')])
        oversized_window = bytearray(compress(self.path.read_bytes(), content_size=False))
        self.path.unlink()
        self.assertFalse(oversized_window[4] & 32)
        oversized_window[5] = (27 - 10) << 3  # 128 MiB, above the bounded reader's 64 MiB.
        compressed.write_bytes(oversized_window)
        self.assertEqual(self.adapter.session_storage_evidence(self.session, str(self.home)).state, 'unknown')
        compressed.write_bytes(encoded)
        self.path.symlink_to(self.path.with_name('missing-plain-target'))
        # Native preference cannot depend on which sibling scandir happens to yield first.
        scandir = os.scandir
        class CompressedFirst:
            def __init__(self, path):
                self.entries = scandir(path)
            def __enter__(self):
                self.entries.__enter__()
                return self
            def __iter__(self):
                return iter(sorted(self.entries, key=lambda item: not item.name.endswith('.zst')))
            def __exit__(self, *args):
                return self.entries.__exit__(*args)
        with patch('multiverse.harnesses.codex.storage.os.scandir', side_effect=CompressedFirst):
            self.assertEqual(self.adapter.session_storage_evidence(self.session, str(self.home)).state, 'unknown')
        self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')

    def test_scope_is_recorded_storage_and_uncertainty_never_becomes_absence(self):
        """A missing, linked, damaged or foreign rollout cannot be read through another caller's home or thread."""
        self.write([message('go')])
        for name, session, environment, state in [
                ('recorded', self.session, {'CODEX_HOME': '/elsewhere'}, 'supported'),
                ('unrecorded outside', replace(self.session, home=None), {'CODEX_HOME': str(self.home)}, 'unavailable'),
                ('unrecorded inside', replace(self.session, home=None), {'MV2_AGENT_DIR': str(self.work / 'agent'), 'CODEX_HOME': str(self.home)}, 'supported'),
                ('another thread', replace(self.session, native_id=str(uuid4())), {}, 'unavailable')]:
            with self.subTest(name), patch.dict(os.environ, environment):
                self.assertEqual(self.adapter.transcript_view(session).source.state, state)
                navigation = self.adapter.navigation_target(session, session.native_id)
                self.assertEqual(navigation.state, 'ok' if state == 'supported' and session.home else 'unavailable')
        self.assertIs(self.adapter.transcript_readable(self.session), True)
        self.assertIs(self.adapter.transcript_readable(replace(self.session, native_id=str(uuid4()))), False)
        # Reviewer probes use actual line bytes and schedule writes between reads.
        proven = message('own', internal_chat_message_metadata_passthrough={
            'content_item_metadata': [{'provenance': {'type': 'user'}}]})
        self.write([proven])
        own_view = self.adapter.transcript_view(self.session)
        foreign_header = {'type': 'session_meta', 'payload': {'id': str(uuid4())}}
        with self.path.open('a') as handle:
            handle.write(json.dumps(foreign_header) + '\n')
            handle.write(json.dumps(message('foreign', internal_chat_message_metadata_passthrough={
                'content_item_metadata': [{'provenance': {'type': 'user'}}]})) + '\n')
        self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        self.assertIsNone(self.adapter.transcript_readable(self.session))
        self.assertEqual(self.adapter.navigation_target(self.session, self.native).state, 'unavailable')
        with self.assertRaises(TranscriptRowsChanged):
            self.adapter.transcript_bodies(self.session, own_view, [1], max_bytes=1 << 20)
        for malformed in ('duplicate identity', 'duplicate record type'):
            with self.subTest(late_header=malformed):
                self.write([proven])
                own_view = self.adapter.transcript_view(self.session)
                foreign = str(uuid4())
                if malformed == 'duplicate identity':
                    late = ('{"type":"session_meta","payload":{"id":"' + foreign
                            + '","id":"' + self.native + '"}}\n')
                else:
                    late = ('{"type":"session_meta","type":"response_item","payload":'
                            '{"type":"message","role":"user","id":"' + self.native + '"}}\n')
                with self.path.open('a') as handle:
                    handle.write(late)
                    handle.write(json.dumps(proven) + '\n')
                self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
                self.assertIsNone(self.adapter.transcript_readable(self.session))
                self.assertEqual(self.adapter.navigation_target(self.session, self.native).state, 'unavailable')
                with self.assertRaises(TranscriptRowsChanged):
                    self.adapter.transcript_bodies(self.session, own_view, [1], max_bytes=1 << 20)
        real_open = t.open_regular
        for change in ('foreign rewrite', 'same-thread mixed rewrite', 'append', 'append after scan'):
            with self.subTest(change):
                header = {'type': 'session_meta', 'payload': {'id': self.native, 'marker': 'old'}}
                raw_header = json.dumps(header).encode()
                raw_header += b' ' * (8191 - len(raw_header)) + b'\n'
                own_body = (json.dumps(proven) + '\n').encode()
                original_scan = raw_header + own_body
                if change.startswith('append'):
                    replacement = original_scan + (json.dumps(event('future')) + '\n').encode()
                else:
                    header['payload']['id'] = str(uuid4()) if change == 'foreign rewrite' else self.native
                    header['payload']['marker'] = 'new'
                    replacement = json.dumps(header).encode()
                    replacement += b' ' * (8191 - len(replacement)) + b'\n'
                    replacement += (json.dumps(message('foreign', internal_chat_message_metadata_passthrough={
                        'content_item_metadata': [{'provenance': {'type': 'user'}}]})) + '\n').encode()
                self.path.write_bytes(original_scan)
                class ChangingScan:
                    def __init__(inner, handle):
                        inner.handle = handle
                    def __enter__(inner):
                        return inner
                    def __exit__(inner, *args):
                        inner.handle.close()
                    def fileno(inner):
                        return inner.handle.fileno()
                    def __iter__(inner):
                        yield inner.handle.readline()
                        if change != 'append after scan':
                            self.path.write_bytes(replacement)
                        yield from inner.handle
                        if change == 'append after scan':
                            self.path.write_bytes(replacement)
                with patch.object(t, 'open_regular', side_effect=lambda path: ChangingScan(real_open(path))):
                    view = self.adapter.transcript_view(self.session)
                self.assertEqual(view.source.state, 'supported' if change.startswith('append') else 'error')
                if change.startswith('append'):
                    self.assertEqual(len(self.adapter.transcript_view(self.session).rows), 3)
                else:
                    self.assertEqual(view.rows, ())
        self.write([message('go')])
        original = self.path.read_bytes()
        self.path.write_bytes(original.replace(self.native.encode(), str(uuid4()).encode()))
        self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        header, rest = original.split(b'\n', 1)
        duplicate = ('{"type":"session_meta","payload":{"id":"' + self.native
                     + '","id":"' + self.native + '"}}\n').encode()
        self.path.write_bytes(duplicate + rest)
        self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        self.path.write_bytes(original)
        real_header = t._header
        def moved_after_header(path, native, **kwargs):
            result = real_header(path, native, **kwargs)
            self.path.write_bytes(original.replace(self.native.encode(), str(uuid4()).encode()))
            return result
        with patch.object(t, '_header', moved_after_header):
            self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        self.path.write_bytes(original)
        header, rest = original.split(b'\n', 1)
        value = json.loads(header)
        value['payload']['history_base'] = {'thread_id': str(uuid4()), 'end_ordinal_exclusive': 12}
        self.path.write_bytes(json.dumps(value).encode() + b'\n' + rest)
        # A lone child is a segment, not a complete transcript even without a conflicting copy.
        self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        self.assertIsNone(self.adapter.transcript_readable(self.session))
        self.path.write_bytes(original)
        compressed = self.path.with_suffix('.jsonl.zst')
        self.path.rename(compressed)
        self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        self.assertIsNone(self.adapter.transcript_readable(self.session))
        compressed.rename(self.path)
        other = self.path.with_name('other')
        self.path.rename(other)
        self.path.symlink_to(other)
        self.assertEqual(self.adapter.transcript_view(self.session).source.state, 'error')
        self.path.unlink()
        other.rename(self.path)
        # Reader cancellation must propagate, including core's ValueError subclass.
        class Expired(ValueError):
            pass
        class Reader:
            calls = 0
            def check(self):
                self.calls += 1
                if self.calls > 1:
                    raise Expired()
        with self.assertRaises(Expired):
            self.adapter.transcript_view(self.session, reader=Reader())
