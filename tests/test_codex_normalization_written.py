"""Written-prefix boundary mapping from every Codex physical ordinal back to its source turn/entry."""
import json
from unittest import mock

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex import normalization
from multiverse.harnesses.codex.normalization import messages, provider
from multiverse.harnesses.types import NormalizeWriteRequest, WrittenRowLink
from test_codex_normalization_history import selected
from test_multiverse import BaseTest


def _entry(body, *, role='user', at='2026-12-13T08:00:00.000Z', abandoned=False):
    return n.Entry(body=body, role=role, at=at, abandoned=abandoned)


class CodexWrittenBoundaryTests(BaseTest):
    @staticmethod
    def _injected(role='developer'):
        return {'type': 'response_item', 'payload': messages.message(
            role, [{'type': 'input_text', 'text': text} for text in ('policy', 'hook', 'more policy')],
            annotations=[('permissions.instructions', {'type': 'harness', 'hook': False}),
                         ('hooks.additional_context', {'type': 'harness', 'hook': True}),
                         ('permissions.instructions', {'type': 'harness', 'hook': False})])}

    def _convert(self, *original):
        transcript = normalization.read(selected(*original))
        result = provider.from_normalized(NormalizeWriteRequest(
            transcript=transcript, cwd=str(self.work), model='gpt-6-luna', settings={}))
        self.assertFalse(result.lost)
        rows = [json.loads(line) for line in result.files[0].content.splitlines()]
        return transcript, result.written, [r for r in rows if r['type'] in ('response_item', 'compacted')]

    def test_rejoin_injected_parts(self):
        """The normalized note must remain distinct without splitting the native message on resume."""
        for role in ('developer', 'system', 'user'):
            with self.subTest(role=role):
                original = self._injected(role)
                first, _, (row,) = self._convert(original)
                self.assertEqual(row['payload']['role'], role)
                self.assertEqual(list(messages.annotated_parts(row['payload'])),
                                 list(messages.annotated_parts(original['payload'])))
                for transcript in (first, normalization.read(selected(row))):
                    self.assertEqual([e.kind for e in transcript.turns[0].entries],
                                     ['session_context', 'harness_note', 'session_context'])

    def test_adjacent_native_messages_keep_their_own_boundaries(self):
        """Two adjacent roles with identical content must still produce two distinct messages."""
        _, _, rows = self._convert(self._injected(), self._injected())
        self.assertEqual([len(r['payload']['content']) for r in rows], [3, 3])

    def test_rejoin_injected_parts_inside_checkpoint(self):
        """Checkpoint inputs have no row cursor to distinguish neighboring messages."""
        item = self._injected()['payload']
        checkpoint = {'type': 'compacted', 'payload': {'replacement_history': [item, item]}}
        original, _, (row,) = self._convert(checkpoint)
        self.assertEqual(len(original.turns[0].entries[0].body.kept), 6)
        self.assertEqual([list(messages.annotated_parts(p)) for p in row['payload']['replacement_history']],
                         [list(messages.annotated_parts(item))] * 2)

    def test_each_rejoined_part_links_to_the_same_written_row(self):
        """The store needs all source indexes even though the watermark advances once."""
        _, boundary, (row,) = self._convert(self._injected())
        links = [link for link in boundary.rows if link.entry_index is not None]
        self.assertEqual([link.entry_index for link in links], [0, 1, 2])
        self.assertEqual(len({link.native_row for link in links}), 1)
        self.assertTrue(links[0].native_row.endswith(f":{row['ordinal']}"))
        self.assertEqual(boundary.state['through'], boundary.through)

    def test_empty_transcript(self):
        """An empty transcript still writes one physical session header and a verifiable watermark."""
        request = NormalizeWriteRequest(
            transcript=n.NormalizedTranscript(turns=(), cwd=str(self.work)),
            model='gpt-6-luna',
            cwd=str(self.work),
            settings={},
            now='2026-12-13T08:00:00.000Z',
        )
        with mock.patch.object(provider, 'read', side_effect=AssertionError('Re-read generated rows')):
            result = provider.from_normalized(request)
        rid = f'{result.native_id}:0'
        self.assertEqual(result.written.rows, (WrittenRowLink(native_row=rid, turn_ref='preamble', turn_kind='preamble'),))
        self.assertEqual(result.written.through, rid)
        self.assertEqual(result.written.preamble_started_at, '2026-12-13T08:00:00.000Z')
        self.assertEqual(result.written.state['end_offset'], len(result.files[0].content))

    def test_every_physical_ordinal_maps_to_source_turn_and_entry_across_metadata_tools_compaction_and_skipped_turns(self):
        """Metadata, multi-row entries, split/cross-turn tools, compactions and skipped turns must keep exact ordinals."""
        usage_native = n.OpaquePayload.from_json(
            {
                'usage_records': [{
                    'at': '2026-12-13T08:00:05.000Z',
                    'model': 'gpt-6-luna',
                    'usage': {'input_tokens': 10, 'output_tokens': 4, 'total_tokens': 14,
                              'cached_input_tokens': 0, 'reasoning_output_tokens': 0},
                    'turn_token_usage': {'input_tokens': 10, 'output_tokens': 4, 'total_tokens': 14,
                                         'cached_input_tokens': 0, 'reasoning_output_tokens': 0},
                }],
            },
            format='codex-turn',
            harness='codex',
        )
        preamble = n.Turn(
            id='preamble',
            kind='preamble',
            source_harness='codex',
            entries=(
                _entry(n.HarnessNote(content=(n.TextPart(text='preamble note'),), topic='context'), role='harness'),
                # Prompt emits both response_item and display; preamble filters out the display row without gapping ordinals.
                _entry(n.Prompt(parts=(n.TextPart(text='preamble prompt'),), source='person'), role='user'),
            ),
        )
        # Turn 1 produces zero rows (foreign SessionContext only) -> skipped, must not shift turn_index of Turn 2+.
        skipped_turn = n.Turn(
            id='t-skipped',
            kind='prompt',
            source_harness='claude',
            entries=(
                _entry(n.SessionContext(kind='environment', text='claude env'), role='harness'),
            ),
        )
        # Turn 2: prompt (2 rows), split stop_agent call (2 rows), abandoned entry (0 rows), compaction (1 row),
        # assistant reply (2 rows), token_usage_record (turn metadata), task_complete (turn metadata).
        turn_two = n.Turn(
            id='t2',
            kind='prompt',
            source_harness='codex',
            started_at='2026-12-13T08:00:01.000Z',
            ended_at='2026-12-13T08:00:06.000Z',
            end_state='finished',
            model='gpt-6-luna',
            usage=n.TokenUsage(input_tokens=10, output_tokens=4, total_tokens=14,
                               cached_input_tokens=0, reasoning_tokens=0),
            native=usage_native,
            entries=(
                _entry(n.Prompt(parts=(n.TextPart(text='hi'),), source='person'), role='user'),
                _entry(n.ToolCall(call_id='call-stop', arguments=n.StopAgentArgs(targets=('a1', 'a2'))),
                       role='assistant'),
                _entry(n.Text(parts=(n.TextPart(text='dropped'),)), role='assistant', abandoned=True),
                _entry(n.Compaction(
                    trigger='harness',
                    summary='earlier work',
                    kept=(
                        _entry(n.Prompt(parts=(n.TextPart(text='kept prompt'),), source='person'), role='user'),
                        _entry(n.Text(parts=(n.TextPart(text='kept reply'),)), role='assistant'),
                    ),
                ), role='harness'),
                _entry(n.Text(parts=(n.TextPart(text='done'),)), role='assistant'),
            ),
        )
        # Turn 3 (interrupted): cross-turn ToolResult for call-stop from Turn 2, plus turn_aborted response + event.
        turn_three = n.Turn(
            id='t3',
            kind='prompt',
            source_harness='codex',
            started_at='2026-12-13T08:00:10.000Z',
            ended_at='2026-12-13T08:00:11.000Z',
            end_state='interrupted',
            end_reason='user',
            entries=(
                _entry(n.ToolResult(call_id='call-stop', detail=n.StopAgentDetail(outcome='stopped')),
                       role='harness'),
            ),
        )
        # Turn 4 (open turn, end_state=None): no task_complete row.
        turn_four = n.Turn(
            id='t4',
            kind='prompt',
            source_harness='codex',
            started_at='2026-12-13T08:00:20.000Z',
            entries=(
                _entry(n.Prompt(parts=(n.TextPart(text='still running'),), source='person'), role='user'),
            ),
        )
        transcript = n.NormalizedTranscript(
            turns=(preamble, skipped_turn, turn_two, turn_three, turn_four),
            cwd=str(self.work),
        )
        request = NormalizeWriteRequest(
            transcript=transcript,
            model='gpt-6-luna',
            cwd=str(self.work),
            settings={},
            now='2026-12-13T08:00:00.000Z',
        )
        result = provider.from_normalized(request)

        raw_rows = [json.loads(line) for line in result.files[0].content.splitlines()]
        written = result.written
        self.assertIsNotNone(written)
        self.assertEqual(len(written.rows), len(raw_rows))
        self.assertEqual([link.native_row for link in written.rows],
                         [f'{result.native_id}:{row["ordinal"]}' for row in raw_rows])
        self.assertEqual(written.through, f'{result.native_id}:{len(raw_rows) - 1}')
        self.assertEqual(written.state['through'], written.through)

        # Check every physical row type against its mapped (turn_index, entry_index, kept_index, turn_id).
        by_type = [
            (row['type'], row['payload'].get('type'), link.turn_index, link.entry_index, link.kept_index, link.turn_id)
            for row, link in zip(raw_rows, written.rows, strict=True)
        ]
        # Ordinal 0: session_meta
        self.assertEqual(by_type[0], ('session_meta', None, None, None, None, None))
        # Ordinals 1-2: preamble entry 0 (HarnessNote) and entry 1 (Prompt response_item only, display filtered out)
        self.assertEqual(by_type[1], ('response_item', 'message', 0, 0, None, 'preamble'))
        self.assertEqual(by_type[2], ('response_item', 'message', 0, 1, None, 'preamble'))

        # Turn 1 was skipped: no link may carry turn_index == 1.
        self.assertTrue(all(link.turn_index != 1 for link in written.rows))

        # Turn 2 rows: task_started, turn_context, prompt (entry 0), split calls (entry 1), compacted (entry 3),
        # assistant text (entry 4), token_usage_record (None), task_complete (None).
        t2_rows = [(t, pt, ei) for t, pt, ti, ei, ki, tid in by_type if ti == 2]
        self.assertEqual([t2_rows[0], t2_rows[1]], [('event_msg', 'task_started', None), ('turn_context', None, None)])
        # Entry 1 (split stop_agent) produced multiple response_item calls, all mapped to entry_index=1.
        entry1_rows = [r for r in t2_rows if r[2] == 1]
        self.assertGreaterEqual(len(entry1_rows), 2)
        # Abandoned entry 2 emitted no rows.
        self.assertFalse(any(r[2] == 2 for r in t2_rows))
        # Compaction (entry 3) is one compacted row with kept_index=None.
        compacted_links = [link for row, link in zip(raw_rows, written.rows, strict=True) if row['type'] == 'compacted']
        self.assertEqual(len(compacted_links), 1)
        self.assertEqual((compacted_links[0].turn_index, compacted_links[0].entry_index, compacted_links[0].kept_index),
                         (2, 3, None))
        # Turn 2 tail metadata: token_usage_record + task_complete both map to (turn_index=2, entry_index=None).
        self.assertEqual(t2_rows[-2:], [('token_usage_record', None, None), ('event_msg', 'task_complete', None)])

        # Turn 3 (interrupted): cross-turn ToolResult at entry 0, then turn_aborted response_item & event_msg with entry_index=None.
        t3_rows = [(t, pt, ei) for t, pt, ti, ei, ki, tid in by_type if ti == 3]
        self.assertEqual(t3_rows[:2], [('event_msg', 'task_started', None), ('turn_context', None, None)])
        self.assertTrue(any(ei == 0 for _, _, ei in t3_rows))
        self.assertEqual(t3_rows[-2:], [('response_item', 'message', None), ('event_msg', 'turn_aborted', None)])

        # A source turn with no new public prompt continues the preceding Codex turn.
        prompt = next(row['payload']['id'] for row, link in zip(raw_rows, written.rows, strict=True)
                      if link.turn_index == 2 and link.entry_index == 0 and row['type'] == 'response_item')
        self.assertEqual({link.turn_ref for link in written.rows if link.turn_index == 3}, {prompt})

        # Turn 4 (open): ends on entry 0, no task_complete.
        t4_rows = [(t, pt, ei) for t, pt, ti, ei, ki, tid in by_type if ti == 4]
        self.assertEqual(t4_rows[:2], [('event_msg', 'task_started', None), ('turn_context', None, None)])
        self.assertTrue(all(pt != 'task_complete' for _, pt, _ in t4_rows))
        self.assertEqual(t4_rows[-1][2], 0)

    def test_code_mode_wrapping_and_foreground_spawn_notice_map_to_call_and_result_entries(self):
        """Code Mode wrapped calls/displays/outputs and foreground spawn completion notices must map to their source entries."""
        call_shell = _entry(n.ToolCall(call_id='sh-1', arguments=n.ShellArgs(command='echo hi')), role='assistant')
        res_shell = _entry(
            n.ToolResult(call_id='sh-1', detail=n.ShellDetail(state='completed', exit_code=0, wall_time_ms=10),
                         content=(n.TextPart(text='hi\n'),)),
            role='harness',
        )
        call_spawn = _entry(
            n.ToolCall(call_id='sp-1', arguments=n.SpawnAgentArgs(prompt='check tests')),
            role='assistant',
        )
        res_spawn = _entry(
            n.ToolResult(
                call_id='sp-1',
                detail=n.SpawnAgentDetail(outcome='completed', agents=(n.SpawnedAgent(agent_id='ag-1'),)),
                content=(n.TextPart(text='all green'),),
            ),
            role='harness',
        )
        transcript = n.NormalizedTranscript(
            cwd=str(self.work),
            turns=(n.Turn(
                id='t-cm', kind='prompt', source_harness='claude', end_state='finished',
                entries=(call_shell, res_shell, call_spawn, res_spawn),
            ),),
        )
        request = NormalizeWriteRequest(
            transcript=transcript, model='gpt-6.3-astra', cwd=str(self.work), settings={},
            now='2026-12-13T08:00:00.000Z',
        )
        result = provider.from_normalized(request)

        raw_rows = [json.loads(line) for line in result.files[0].content.splitlines()]
        written = result.written
        self.assertEqual(len(written.rows), len(raw_rows))
        self.assertEqual(written.through, f'{result.native_id}:{len(raw_rows) - 1}')

        # Entry 0 (shell call) -> exec custom_tool_call; Entry 1 (shell result) -> display + custom_tool_call_output.
        e0_rows = [row for row, link in zip(raw_rows, written.rows, strict=True)
                   if link.turn_index == 0 and link.entry_index == 0]
        e1_rows = [row for row, link in zip(raw_rows, written.rows, strict=True)
                   if link.turn_index == 0 and link.entry_index == 1]
        self.assertEqual([(r['type'], r['payload'].get('type')) for r in e0_rows],
                         [('response_item', 'custom_tool_call')])
        self.assertEqual([(r['type'], r['payload'].get('type')) for r in e1_rows],
                         [('event_msg', 'item_completed'), ('response_item', 'custom_tool_call_output')])

        # Trigger metadata precedes the agent_message and carries no entry itself.
        trigger, = [link for row, link in zip(raw_rows, written.rows, strict=True)
                    if row['type'] == 'inter_agent_communication_metadata']
        self.assertIsNone(trigger.entry_index)
        e3_rows = [row for row, link in zip(raw_rows, written.rows, strict=True)
                   if link.turn_index == 0 and link.entry_index == 3]
        self.assertEqual(
            [(r['type'], r['payload'].get('type')) for r in e3_rows],
            [
                ('event_msg', 'item_completed'),
                ('response_item', 'function_call_output'),
                ('response_item', 'agent_message'),
            ],
        )
