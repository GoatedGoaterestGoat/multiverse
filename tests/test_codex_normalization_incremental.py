"""Offline row-by-row Codex normalization against actual rollout storage."""
from dataclasses import replace
import json
from unittest.mock import patch
from uuid import uuid4

from multiverse.harnesses.codex import transcripts as t
from multiverse.harnesses.codex.normalization import calls, cells
from multiverse.harnesses.types import NormalizeIncrementalRequest
from test_codex_normalization_tool_stream import command, response
import test_codex_transcript_reading as fixtures
from test_codex_transcript_reading import message, event
from test_multiverse import BaseTest


class IncrementalTest(BaseTest):
    segment = fixtures.CodexTranscriptReadingTest.segment
    select_rollout = fixtures.CodexTranscriptReadingTest.select_rollout

    def setUp(self):
        super().setUp()
        from multiverse import harnesses
        from multiverse.harnesses.types import SessionHandle
        self.home = self.work / 'codex'
        self.native = str(uuid4())
        self.path = self.home / 'sessions' / f'rollout-2026-10-25T10-00-00-{self.native}.jsonl'
        self.path.parent.mkdir(parents=True)
        self.adapter = harnesses.load(self.root, 'codex')
        self.session = SessionHandle(str(uuid4()), 'codex', str(self.work), native_id=self.native, home=str(self.home))
        self.request = NormalizeIncrementalRequest(session=self.session)
        self.addCleanup(t._indexes.clear)

    def sync(self, **kwargs):
        result = self.adapter.normalize_incremental(replace(self.request, **kwargs))
        if result.state is not None:
            self.request = replace(self.request, state=json.loads(json.dumps(result.state, allow_nan=False)))
        return result

    def test_paged_script_waits_for_output_and_accepts_action_after_yield(self):
        """A partial script cannot turn into an unanswered call or leak a standalone nested action."""
        call = cells.exec_call('c', 'notify("secret"); text("result")')
        self.segment([event('task_started', turn_id='t'), response(call),
                      response(dict(calls.tool_output(call, 'secret'), name='exec')),
                      event('item_completed', item=command('nested')),
                      response(cells.cell_output('c', outcome='running', cell_id='1')),
                      response(cells.wait_call('w', '1')), event('item_completed', item=command('second')),
                      response(cells.cell_output('w', wait=True))])
        first = self.sync(max_rows=5)
        self.assertTrue(first.has_more)
        self.assertFalse(any(r.entries for r in first.rows))
        self.assertNotIn('secret', json.dumps(first.state))
        output = self.sync(max_rows=1)
        self.assertEqual([u.native_row for u in output.updates], [self.native + ':2', self.native + ':3'])
        self.assertEqual(output.updates[0].entry.body.tool, 'run_script')
        self.assertEqual([a.ref for a in output.rows[0].entries[0].body.detail.actions], ['nested'])
        after = self.sync()
        update, answered = after.updates
        self.assertEqual(answered.native_row, self.native + ':6')
        self.assertEqual(answered.caused_by_row, self.native + ':8')
        self.assertFalse(answered.entry.body.unanswered)
        self.assertEqual(update.native_row, self.native + ':5')
        self.assertEqual(update.caused_by_row, self.native + ':7')
        self.assertEqual([a.ref for a in update.entry.body.detail.actions], ['nested', 'second'])
        self.assertFalse(after.has_more)
        with patch.object(t, 'bodies', side_effect=AssertionError('Re-read completed rows')):
            self.assertIsNone(self.sync().state)

    def test_answer_with_new_turn_and_late_usage(self):
        """A new turn's model and timestamp must not replace the owner of a background call."""
        call = calls.tool_call('example', {'hidden': 'raw'}, 'x')
        self.segment([event('task_started', turn_id='a'),
                      {'type': 'turn_context', 'payload': {'turn_id': 'a', 'cwd': '/a', 'model': 'one', 'effort': 'high'}},
                      message('first'), event('user_message', message='first'), response(call),
                      event('task_complete', turn_id='a'), event('task_started', turn_id='b'),
                      {'type': 'turn_context', 'payload': {'turn_id': 'b', 'cwd': '/b', 'model': 'two'}},
                      message('next'), event('user_message', message='next'), response(calls.tool_output(call, 'ok')),
                      {'type': 'token_usage_record', 'payload': {'turn_id': 'a', 'turn_token_usage': {'input_tokens': 23}}}])
        first = self.sync(max_rows=6)
        self.assertTrue(first.rows[-1].entries[0].body.unanswered)
        self.assertNotIn('raw', json.dumps(first.state))
        second = self.sync()
        answer, = second.updates
        self.assertEqual((answer.turn_id, answer.entry.working_dir, answer.entry.body.unanswered), ('a', '/a', False))
        self.assertEqual(answer.caused_by_row, self.native + ':11')
        self.assertEqual([(m.id, m.usage.input_tokens) for m in second.turns if m.usage], [('a', 23)])
        self.assertEqual([m.id for m in second.turns if m.end_state], ['a'])

    def test_delivery_receipt_can_follow_the_last_native_row(self):
        """A delayed receipt authenticates one echo, and a duplicate revokes that evidence."""
        def turn(key):
            return [event('task_started', turn_id=key), message(key),
                    event('item_completed', thread_id=self.native, turn_id=key, item={
                        'type': 'UserMessage', 'id': 'item-' + key, 'client_id': 'private-client',
                        'content': [{'type': 'text', 'text': key}]})]

        self.segment(turn('a'))
        initial = self.sync()
        self.assertEqual(initial.rows[2].entries[0].body.source, 'person')
        receipts = frozenset({'private-client'})
        late = self.sync(delivered_ids=receipts)
        self.assertFalse(late.rows)
        self.assertEqual(late.updates[0].entry.body.source, 'mv2')
        self.assertNotIn('private-client', json.dumps(late.state))
        self.assertIsNone(self.sync(delivered_ids=receipts).state)
        self.segment(turn('a') + turn('b'))
        revoked = self.sync(delivered_ids=receipts)
        self.assertEqual(revoked.updates[0].entry.body.source, 'person')

    def test_rewind_after_zero_entry_and_missing_selection(self):
        """A replacement header names a physical ordinal even when its predecessor emitted no entries."""
        prefix = [message('first'), event('user_message', message='first')]
        _, base = self.segment(prefix)
        self.segment(prefix + [message('old', 'assistant')])
        self.sync()
        child_id = str(uuid4())
        child, _ = self.segment([message('new', 'assistant')], rollout=child_id, base=base)
        db = self.select_rollout(child)
        cut = self.sync()
        self.assertEqual(cut.rewinds[0].cut_after_row, self.native + ':2')
        self.assertEqual(cut.rewinds[0].cut_by_row, child_id + ':3')
        self.assertEqual([r.native_row for r in cut.rows], [child_id + ':3', child_id + ':4'])
        empty, _ = self.segment([], rollout=str(uuid4()))
        db.execute('UPDATE threads SET rollout_path = ?', (str(empty),))
        db.commit()
        self.assertTrue(self.sync().rewinds[0].cut_before_first)
        self.assertFalse(self.sync().rewinds)

    def test_unrecorded_removal_is_never_a_rewind(self):
        """Cleanup without a recorded cut cannot abandon a stored suffix."""
        self.segment([message('one'), message('two')])
        self.sync()
        self.segment([message('one'), message('replacement')])
        result = self.sync()
        self.assertTrue(result.unresolved)
        self.assertFalse(result.rows or result.rewinds or result.updates)

    def test_legacy_rollback_batches_after_native_inputs(self):
        """A stored rollback marker can remove only a steer within a public turn."""
        provenance = {'content_item_metadata': [{'provenance': {'type': 'user'}}]}
        data = [event('task_started', turn_id='t'), message('prompt', internal_chat_message_metadata_passthrough=provenance),
                message('steer', internal_chat_message_metadata_passthrough=provenance), event('thread_rolled_back', num_turns=1)]
        fixtures.CodexTranscriptReadingTest.write(self, data)
        before = self.sync()
        self.assertTrue(before.has_more)
        after = self.sync()
        self.assertEqual(after.rewinds[0].cut_after_row, before.rows[2].native_row)
        self.assertEqual(after.rewinds[0].cut_by_row, after.rows[0].native_row)
        self.assertFalse(self.sync().rewinds)

    def test_active_row_ids_and_revisions_are_the_same_across_page_sizes(self):
        """One append can contain several reversible revisions of a yielded cell, command and usage."""
        def tick(tokens):
            return {'type': 'token_usage_record', 'payload': {
                'turn_id': 't', 'turn_token_usage': {'input_tokens': tokens}}}

        self.segment([event('task_started', turn_id='t'), response(cells.exec_call('c', 'text(1)')),
                      response(cells.cell_output('c', outcome='running', cell_id='1')),
                      event('item_completed', item=command('nested')), tick(1), tick(5),
                      {'type': 'token_usage_record', 'payload': {'turn_token_usage': {'input_tokens': 9}}},
                      event('turn_aborted', turn_id='t')])
        view = t.view(self.session)
        complete = self.sync(view=view)
        self.assertEqual(view.row_ids, tuple(r.native_row for r in complete.rows))
        self.assertFalse(complete.rows[2].entries)
        self.assertFalse(complete.rows[3].entries[0].body.detail.actions)
        self.assertEqual([(u.native_row, u.caused_by_row) for u in complete.updates],
                         [(view.row_ids[2], view.row_ids[3]), (view.row_ids[3], view.row_ids[4])])
        self.assertEqual([(m.caused_by_row, m.usage.input_tokens) for m in complete.turns if m.usage],
                         [(view.row_ids[5], 1), (view.row_ids[6], 5)])
        self.request = replace(self.request, state=None)
        pages = [self.sync(max_rows=1) for _ in view.rows]
        self.assertEqual(tuple(u for page in pages for u in page.updates), complete.updates)

    def test_turn_abort_releases_incomplete_script(self):
        """A permanently interrupted cell must keep its unanswered call and completed inner actions."""
        self.segment([event('task_started', turn_id='t'), response(cells.exec_call('c', 'text(1)')),
                      event('item_completed', item=command('nested')), event('turn_aborted', turn_id='t')])
        self.assertFalse(any(r.entries for r in self.sync(max_rows=4).rows))
        closed = self.sync()
        self.assertEqual([u.entry.body.tool for u in closed.updates], ['run_script', 'shell', 'shell'])
        self.assertTrue(closed.updates[0].entry.body.unanswered)
        self.assertTrue(all(u.caused_by_row == closed.rows[0].native_row for u in closed.updates))

    def test_first_prompt_after_written_task_start_keeps_its_own_end(self):
        """A cut before the prompt must not attach the resumed task or its end to the preceding turn."""
        self.segment([event('task_started', turn_id='t1'), message('one', id='u1'),
                      event('user_message', message='one'), event('task_complete', turn_id='t1'),
                      event('task_started', turn_id='t2'), message('two', id='u2'),
                      event('user_message', message='two'), event('task_complete', turn_id='t2')])
        result = self.sync(written_through=f'{self.native}:5')
        self.assertEqual([row.turn_id for row in result.rows if row.entries], ['t2'])
        self.assertEqual([(turn.id, turn.end_state) for turn in result.turns if turn.end_state], [('t2', 'finished')])

    def test_late_answer_to_written_call_uses_source_id(self):
        """Closing an open foreign call may patch unanswered but must never translate its arguments back."""
        from multiverse import normalized_transcript as n
        from multiverse.harnesses.types import NormalizeWriteRequest
        call = n.ToolCall(call_id='original', arguments=n.ShellArgs(command='printf private'), unanswered=True)
        turn = n.Turn(id='t', source_harness='claude', entries=(n.Entry(role='assistant', body=call),))
        result = self.adapter.from_normalized(NormalizeWriteRequest(
            transcript=n.NormalizedTranscript(turns=(turn,)), model='gpt-6-luna', settings={},
            cwd=str(self.work), native_id=self.native))
        content = result.files[0].content
        self.path.write_bytes(content)
        matched = self.sync(written_through=result.written.through, state=result.written.state)
        self.assertTrue(matched.written_matched)
        self.assertFalse(matched.rows)
        wire = json.loads(content.splitlines()[-1])
        output = response(calls.tool_output(wire['payload'], 'Wall time: 1 seconds\nProcess exited with code 0\nOutput:\nok'))
        self.path.write_bytes(content + json.dumps(dict(output, ordinal=wire['ordinal'] + 1)).encode() + b'\n')
        with patch.object(t, 'bodies', wraps=t.bodies) as fetch:
            sync = self.sync(written_through=result.written.through, state=result.written.state)
        self.assertEqual([c.args[2] for c in fetch.call_args_list], [[wire['ordinal'] + 1]])
        self.assertNotIn('printf private', json.dumps(sync.state))
        answer, = sync.rows[0].entries
        self.assertEqual((answer.body.tool, answer.body.call_id), ('shell', 'original'))
        patch_call, = sync.updates
        self.assertEqual((patch_call.native_row, patch_call.entry, patch_call.unanswered),
                         (result.written.through, None, False))

    def test_copied_turn_realtime_input_and_late_end(self):
        """A copied prefix must seed model settings and deduplicate a second saved voice tail."""
        voice = {'type': 'realtime_item', 'payload': {'type': 'session_input_saved', 'reason': 'session_end',
                 'input_item_id': 'voice', 'input': 'saved'}}
        self.segment([event('task_started', turn_id='a'),
                      {'type': 'turn_context', 'payload': {'turn_id': 'a', 'model': 'one', 'cwd': '/one'}},
                      message('first'), event('user_message', message='first'), voice, voice,
                      message('answer', role='assistant'), event('task_complete', turn_id='a')])
        known = t.view(self.session).row_ids[:6]
        sync = self.sync(known_rows=frozenset(known))
        self.assertEqual(sync.matched_rows, known)
        self.assertFalse(sync.rows[0].entries)
        self.assertEqual(sync.rows[1].entries[0].working_dir, '/one')
        self.assertEqual([(m.source, m.end_state) for m in sync.turns], [(None, 'finished')])

    def test_unchanged_tail_does_not_authenticate_a_rewritten_prefix(self):
        """A replacement in the same file is not a native rewind even when its last line stays identical."""
        end = event('task_complete', turn_id='a')
        self.segment([message('old'), end])
        self.sync()
        self.segment([message('new'), end])
        self.assertTrue(self.sync().unresolved)

    def test_legacy_image_revisions_keep_original_position(self):
        """A legacy image completion may add a path only after its hosted call was stored."""
        hosted = {'type': 'image_generation_call', 'id': 'im', 'status': 'completed',
                  'revised_prompt': 'cat', 'result': 'R0lGODlhAQABAA=='}
        fixtures.CodexTranscriptReadingTest.write(self, [
            response(hosted), event('image_generation_end', call_id='im', status='completed',
                                    saved_path='/work/cat.gif', revised_prompt='cat')])
        sync = self.sync()
        call, event_row = sync.rows[1:]
        self.assertFalse(event_row.entries)
        result = next(u for u in sync.updates if u.part_index == 1)
        self.assertEqual((result.native_row, result.caused_by_row), (call.native_row, event_row.native_row))
        self.assertEqual(result.entry.body.detail.saved_paths, ('/work/cat.gif',))

    def test_duplicate_item_id_revises_delivery_at_the_duplicate(self):
        """A rewind removing a conflicting echo must restore the original delivery proof."""
        def echo(client):
            return event('item_completed', thread_id=self.native, turn_id='a', item={
                'type': 'UserMessage', 'id': 'item', 'client_id': client,
                'content': [{'type': 'text', 'text': 'first'}]})

        self.segment([event('task_started', turn_id='a'), message('first'), echo('auth'),
                      message('reply', 'assistant'), echo('different'), event('task_complete', turn_id='a')])
        receipts = frozenset({'auth'})
        self.sync(max_rows=3, delivered_ids=receipts)
        proof = self.sync(max_rows=2, delivered_ids=receipts)
        self.assertEqual(proof.updates[0].caused_by_row, self.native + ':3')
        revoked = self.sync(delivered_ids=receipts)
        update, = revoked.updates
        self.assertEqual((update.caused_by_row, update.entry.body.source), (self.native + ':5', 'person'))
