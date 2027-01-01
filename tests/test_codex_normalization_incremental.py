"""Offline row-by-row Codex normalization against actual rollout storage."""
import base64
from dataclasses import replace
import json
from unittest.mock import patch
from uuid import uuid4

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex import transcripts as t
from multiverse.harnesses.codex.normalization import calls, cells, messages
from multiverse.harnesses.types import (
    NormalizeIncrementalRequest, NormalizedResultLink, NormalizeReadRequest, NormalizedTurnSlice, NormalizeWriteRequest,
)
from test_codex_normalization_tool_stream import command, response
import test_codex_transcript_reading as fixtures
from test_codex_transcript_reading import message, event
from test_multiverse import BaseTest


# rollout/src/image_envelope.rs, UNAVAILABLE_DATA_URL
FALLBACK_URL = (
    'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAHgAAAAYAQAAAAAZ6wQlAAAAiElEQVR42r2QKw7CQBiEv/2rScDV'
    'sSeAHoEbcBdM7QbB4zYcoQ5biaxAYBqWYEjIMojyPACMmsk3YjJOfMn4d749nJrYfHL37K/3K18Ox9s0SwGD0eVYMw1RPU0wIM'
    'czXxYZHWdHJIXNlazCgD4xOrxBlw+DwmtRt+dTBZJU6iUDyN/73I//uQNz3zV8D3vRdAAAAABJRU5ErkJggg=='
)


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

    def test_rollout_image_references_never_present_the_fallback_as_real_content(self):
        """The blob envelope in Codex 0.180.0 hides missing images behind a decodable 120 by 24 PNG."""
        url = FALLBACK_URL
        image = {'type': 'input_image', 'image_url': url}
        encoded = url.partition(',')[2]

        def external(row, pointer, digit):
            return dict(row, images=[dict(pointer='/payload/' + pointer, digest=digit * 64, dimensions=[32, 48],
                                          prefix='' if pointer.endswith('result') else 'data:image/png;base64,')])

        prompt = response(messages.message('user', [{'type': 'input_text', 'text': 'ask'}, image, image],
                                           item_id='p', turn_id='t'))
        call = calls.tool_call('view_image', {'path': '/example.png'}, 'v')
        custom = calls.tool_call('example', 'input', 'c', freeform=True)
        generated = {'type': 'image_generation_call', 'id': 'g', 'status': 'completed', 'result': encoded}
        extension = dict(type='Extension', kind='image_gen.generation', status='completed', id='e', result=encoded)
        checkpoint = dict(type='compacted', payload=dict(message='', replacement_history=[
            message('prior', content=[image])['payload']]))
        self.segment([
            event('task_started', turn_id='t'), external(prompt, 'content/1/image_url', 'a'),
            event('item_completed', thread_id=self.native, turn_id='t', item={
                'type': 'UserMessage', 'id': 'echo', 'content': [{'type': 'text', 'text': 'ask'}]}),
            response(call), external(response(calls.tool_output(call, [image])), 'output/0/image_url', 'b'),
            response(custom), external(response(calls.tool_output(custom, [image])), 'output/0/image_url', 'c'),
            external(response(generated), 'result', 'd'),
            external(event('item_completed', item=extension), 'item/result', 'e'),
            external(checkpoint, 'replacement_history/0/content/0/image_url', 'f'),
        ])
        view = t.view(self.session)
        direct = self.adapter.to_normalized(NormalizeReadRequest(
            session=self.session, view=view, turns=(NormalizedTurnSlice(id='p', kind='prompt', row_indexes=view.history),)))
        stored = self.sync()
        for result, groups in ((direct, direct.turns), (stored, stored.rows)):
            with self.subTest(path=type(result).__name__):
                entries = [e.body for group in groups for e in group.entries]
                text, missing, inline = entries[0].parts
                self.assertEqual(text.text, 'ask')
                self.assertEqual(inline.data, base64.b64decode(encoded))
                self.assertFalse(inline.missing)
                images = [missing, *(body.content[0] for body in entries if body.entry_kind == 'tool_result'),
                          entries[-1].kept[0].body.parts[0]]
                self.assertEqual(len(images), 6)
                for part, digit in zip(images, 'abcdef', strict=True):
                    self.assertTrue(part.missing)
                    self.assertIsNone(part.data)
                    self.assertIsNone(part.detail)
                    self.assertIsNone(part.file_id)
                    self.assertEqual(sum(f'digest {digit * 12}..., 32x48' in line for line in result.lost), 1)

    def test_stale_image_pointer_cannot_hide_real_inline_media(self):
        """Codex binds a pointer only to its own fallback value and a matching representation."""
        prefix = 'data:image/png;base64,'
        real = {'type': 'input_image', 'image_url': 'data:image/gif;base64,R0lGODlhAQABAA=='}
        fallback = {'type': 'input_image', 'image_url': FALLBACK_URL}
        row = response(messages.message('user', [real, fallback, fallback, fallback, fallback], item_id='p'))
        row['images'] = [dict(pointer=f'/payload/content/{i}/image_url', digest='a' * 64,
                              prefix=value, dimensions=[0, 1])
                         for i, value in enumerate((prefix, '', 'data:text/plain;base64,', prefix))]
        row['images'].append(dict(pointer='/payload/content/4/image_url', digest='g' * 64, prefix=prefix))
        self.segment([row])
        result = self.sync()
        actual, empty, wrong, missing, bad_digest = result.rows[1].entries[0].body.parts
        self.assertEqual(actual.data, base64.b64decode('R0lGODlhAQABAA=='))
        self.assertEqual(empty.data, base64.b64decode(FALLBACK_URL.partition(',')[2]))
        self.assertEqual(wrong, empty)
        self.assertTrue(missing.missing)
        self.assertEqual(bad_digest, empty)
        self.assertEqual(len(result.lost), 1)
        self.assertIn(f"(digest {'a' * 12}...)", result.lost[0])

    def test_missing_images_in_opaque_context_replay_as_text(self):
        """An inherited or unconfirmed input can bypass media decoding and replay an invalid image URL."""
        def context(inherited):
            row = message('', content=[{'type': 'input_image', 'image_url': FALLBACK_URL}])
            row['metadata'] = {'inherited_user_message': inherited}
            row['images'] = [dict(pointer='/payload/content/0/image_url', digest='b' * 64,
                                  prefix='data:image/jpeg;base64,')]
            return row

        self.segment([context(False), context(True)])
        result = self.sync()
        for row in result.rows[1:]:
            body = row.entries[0].body
            self.assertEqual(body.opaque.to_json()['content'], [{'type': 'input_text', 'text': '[image unavailable]'}])
        self.assertEqual(sum('b' * 12 in line for line in result.lost), 2)

    def test_missing_replay_original_cannot_reenter_a_written_context(self):
        """Codex can externalize the original separately from the prepared image on a context row."""
        row = message('', content=[{'type': 'input_image', 'image_url': FALLBACK_URL}])
        replay = {'prepared_url_digest': [0] * 20, 'original_data_url': FALLBACK_URL}
        original = dict(replay, original_data_url='data:application/octet-stream;base64,YWJj')
        row['metadata'] = {'inherited_user_message': True, 'image_replay_sources': [replay, original]}
        row['images'] = [
            dict(pointer='/payload/content/0/image_url', digest='a' * 64, prefix='data:image/png;base64,'),
            dict(pointer='/metadata/image_replay_sources/0/original_data_url', digest='b' * 64,
                 prefix='data:application/octet-stream;base64,')]
        checkpoint = dict(type='compacted', payload=dict(
            message='', replacement_history=[row['payload']], replacement_history_metadata=[row['metadata']]),
            images=[dict(row['images'][0], pointer='/payload/replacement_history/0/content/0/image_url'),
                    dict(row['images'][1], pointer='/payload/replacement_history_metadata/0/image_replay_sources/0/original_data_url')])
        self.segment([row, checkpoint])
        view = t.view(self.session)
        direct = self.adapter.to_normalized(NormalizeReadRequest(
            session=self.session, view=view,
            turns=(NormalizedTurnSlice(id='preamble', kind='preamble', row_indexes=view.history),)))
        written = self.adapter.from_normalized(NormalizeWriteRequest(
            transcript=n.NormalizedTranscript(turns=direct.turns), cwd=str(self.work), model='gpt-6-luna', settings={}))
        content = written.files[0].content
        self.assertNotIn(FALLBACK_URL.partition(',')[2].encode(), content)
        self.assertIn(b'[image unavailable]', content)
        rows = [json.loads(line) for line in content.splitlines()]
        context, = (r for r in rows if r['type'] == 'response_item')
        checkpoint, = (r for r in rows if r['type'] == 'compacted')
        self.assertEqual(context['metadata']['image_replay_sources'], [original])
        kept = checkpoint['payload']['replacement_history_metadata']
        self.assertEqual(kept[0]['image_replay_sources'], [original])

    def test_image_prefix_cannot_bind_a_replay_original(self):
        """Only an octet-stream pointer may remove an original from replay metadata."""
        row = message('context')
        source = {'prepared_url_digest': [0] * 20, 'original_data_url': FALLBACK_URL}
        row['metadata'] = {'inherited_user_message': True, 'image_replay_sources': [source]}
        row['images'] = [dict(pointer='/metadata/image_replay_sources/0/original_data_url',
                              digest='b' * 64, prefix='data:image/png;base64,')]
        self.segment([row])
        context = self.sync().rows[1].entries[0].body
        self.assertEqual(context.opaque.to_json()['metadata']['image_replay_sources'], [source])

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
        self.assertEqual(output.updates[1].result_link, NormalizedResultLink(call_row=self.native + ':2'))
        yielded = NormalizedResultLink(call_row=self.native + ':2', answers=True)
        self.assertEqual(output.rows[0].result_links, {0: yielded})
        self.assertEqual([a.ref for a in output.rows[0].entries[0].body.detail.actions], ['nested'])
        after = self.sync()
        update, = after.updates
        self.assertEqual(update.result_link, yielded)
        self.assertEqual(after.rows[-1].result_links, {0: NormalizedResultLink(call_row=self.native + ':6', answers=True)})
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
        self.assertEqual(second.updates, ())
        answer = second.rows[-2]
        self.assertEqual((answer.turn_id, answer.entries[0].working_dir), ('b', '/b'))
        self.assertEqual(answer.result_links, {0: NormalizedResultLink(call_row=self.native + ':5', answers=True)})
        self.assertEqual([(m.id, m.usage.input_tokens) for m in second.turns if m.usage], [('a', 23)])
        self.assertEqual([m.id for m in second.turns if m.end_state], ['a'])

    def test_reused_call_id_links_to_each_physical_call(self):
        """Reusing a call ID must not let a later answer complete an unrelated earlier call."""
        call = calls.tool_call('exec_command', {'cmd': 'sleep 10'}, 'same')
        yielded = 'Wall time: 0.1 seconds\nProcess running with session ID 8\nOutput:\n'
        self.segment([response(call), response(call), response(calls.tool_output(call, yielded))])
        result = self.sync()
        self.assertEqual(result.updates, ())
        self.assertEqual(result.rows[-1].result_links, {0: NormalizedResultLink(call_row=self.native + ':2', answers=True)})

    def test_direct_page_splits_tool_pair_without_losing_its_link(self):
        """A page boundary cannot orphan a result, leak a different call, or turn progress into an answer."""
        call = calls.tool_call('list_agent_models', {}, 'reuse')
        script = cells.exec_call('script', 'notify(1)')
        later = calls.tool_call('another', {}, 'reuse')
        self.segment([response(call), response(script), response(calls.tool_output(call, 'first')),
                      response(dict(calls.tool_output(script, 'progress'), name='exec')),
                      response(later), response(calls.tool_output(later, 'second'))])
        turns = (NormalizedTurnSlice(id='preamble', kind='preamble', row_indexes=(1, 2)),
                 NormalizedTurnSlice(id='answers', kind='prompt', row_indexes=(3, 4)),
                 NormalizedTurnSlice(id='reuse', kind='prompt', row_indexes=(5, 6)))

        def read(groups):
            return self.adapter.to_normalized(NormalizeReadRequest(session=self.session, turns=groups))

        full = read(turns).turns
        self.assertFalse(full[0].entries[0].body.unanswered)
        self.assertTrue(full[0].entries[1].body.unanswered)
        for group, expected in zip(turns, full, strict=True):
            with self.subTest(group=group.id):
                page = read((group,))
                self.assertEqual(len(page.turns[0].entries), 2)
                self.assertEqual(page.turns, (expected,))
                self.assertFalse(any('without a matching call' in note for note in page.lost))

    def test_off_page_calls_keep_their_own_model_after_a_switch(self):
        """A result can belong to a later page than both the call and the call's model settings."""
        a = calls.tool_call('first', {}, 'a')
        b = calls.tool_call('second', {}, 'b')
        self.segment([response(a), {'type': 'turn_context', 'payload': {'model': 'gpt-6-luna'}},
                      response(b), {'type': 'turn_context', 'payload': {'model': 'gpt-6.1-terra'}},
                      response(calls.tool_output(a, 'one')), response(calls.tool_output(b, 'two'))])
        page = NormalizedTurnSlice(id='answers', kind='prompt', row_indexes=(5, 6))
        result = self.adapter.to_normalized(NormalizeReadRequest(session=self.session, turns=(page,)))
        turn, = result.turns
        self.assertEqual(turn.model, 'gpt-6.1-terra')
        self.assertEqual([entry.body.detail.native.model for entry in turn.entries], [None, 'gpt-6-luna'])

    def test_page_does_not_pair_an_output_with_a_rolled_back_call(self):
        """Looking across a page boundary must never cross a rollback boundary."""
        call = calls.tool_call('list_agent_models', {}, 'left')
        fixtures.CodexTranscriptReadingTest.write(self, [
            message('prompt'), event('user_message', message='prompt'), response(call),
            event('thread_rolled_back', num_turns=1), response(calls.tool_output(call, 'late')),
        ])
        view = self.adapter.transcript_view(self.session)
        self.assertNotIn(3, view.history)
        self.assertIn(5, view.history)
        group = NormalizedTurnSlice(id='preamble', kind='preamble', row_indexes=(5,))
        page = self.adapter.to_normalized(NormalizeReadRequest(session=self.session, view=view, turns=(group,)))
        entry, = page.turns[0].entries
        self.assertEqual(entry.body.event, 'unpaired_tool_output')
        self.assertTrue(self.sync().has_more)
        self.assertTrue(self.sync().has_more)
        result, = self.sync().rows
        self.assertEqual(result.entries[0].body, entry.body)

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

    def test_new_setup_cannot_pass_setup_stored_by_an_older_reader(self):
        """The older reader could already have opened a task on its first instruction."""
        self.segment([event('task_started', turn_id='task'),
                      message('first', role='developer'), message('next', role='developer')])
        first = self.sync(max_rows=3)
        self.assertEqual(first.rows[-1].turn_id, 'preamble')
        state = dict(first.state, turns={'task': [first.rows[-1].native_row]})
        self.assertEqual(self.sync(state=state).rows[0].turn_id, 'task')

    def test_late_echo_supplies_the_public_opener_but_usage_cannot_replace_it(self):
        """A split user input is only a prompt once its echo has authenticated it."""
        self.segment([event('task_started', turn_id='task'), message('ask', id='input'),
                      event('user_message', message='ask'),
                      {'type': 'token_usage_record', 'payload': {
                          'turn_id': 'task', 'turn_token_usage': {'input_tokens': 2}}},
                      event('task_complete', turn_id='task')])
        first = self.sync(max_rows=3)
        self.assertEqual([(m.id, m.public_id, m.caused_by_row) for m in first.turns if m.public_id],
                         [('preamble', 'preamble', self.native + ':0')])
        # A later echo updates the entry in place. Its original task slot must survive.
        self.assertEqual(first.rows[-1].turn_id, 'task')
        echo = self.sync(max_rows=1)
        self.assertEqual([(m.id, m.public_id, m.caused_by_row) for m in echo.turns],
                         [('task', 'input', self.native + ':3')])
        final = self.sync()
        self.assertEqual([(m.id, m.public_id) for m in final.turns], [('task', None), ('task', None)])

    def test_empty_preamble_is_owned_by_its_root_header(self):
        """An unassigned header loses the preamble when the only other rows are copied or discarded."""
        path, base = self.segment([])
        at = '2026-12-13T10:00:00Z'
        path.write_text(json.dumps(dict(json.loads(path.read_bytes()), timestamp=at)) + '\n')
        base['end_byte_offset'] = path.stat().st_size
        child, _ = self.segment([], rollout=str(uuid4()), base=base)
        self.select_rollout(child)
        first = self.sync()
        header, = first.rows
        meta, = first.turns
        self.assertEqual((header.turn_id, header.entries), ('preamble', ()))
        self.assertEqual((meta.id, meta.started_at, meta.caused_by_row), ('preamble', at, header.native_row))
        replacement = self.sync()
        self.assertIsNone(replacement.rows[0].turn_id)
        self.assertFalse(replacement.turns)

    def test_initial_sync_retains_the_discarded_suffix_but_cuts_at_the_verified_base(self):
        """The row before a replacement in storage is usually on the discarded side of the cut."""
        prefix = [message('first'), event('user_message', message='first')]
        _, base = self.segment(prefix)
        self.segment(prefix + [message('discarded', 'assistant')])
        replacement = str(uuid4())
        child, _ = self.segment([message('new', 'assistant')], rollout=replacement, base=base)
        self.select_rollout(child)
        with patch.object(t, 'bodies', wraps=t.bodies) as fetch:
            parent = self.sync()
        self.assertTrue(fetch.call_args_list)
        self.assertTrue(all(not call.args[1].position_aliases for call in fetch.call_args_list))
        self.assertEqual([r.native_row for r in parent.rows], [f'{self.native}:{i}' for i in range(4)])
        self.assertEqual(parent.rows[-1].entries[0].body.parts[0].text, 'discarded')
        self.assertTrue(parent.has_more)
        self.assertFalse(parent.rewinds)
        header = self.sync(max_rows=1)
        cut, = header.rewinds
        self.assertEqual((cut.source_native_id, cut.cut_after_row, cut.cut_by_row),
                         (self.native, self.native + ':2', replacement + ':3'))
        self.assertEqual(header.rows[0].native_row, cut.cut_by_row)
        last = self.sync()
        self.assertEqual([r.native_row for r in last.rows], [replacement + ':4'])
        self.assertFalse(last.rewinds or last.has_more)
        self.assertFalse(self.sync().rows)

    def test_old_replacement_watermark_cannot_prove_the_original_suffix_was_stored(self):
        """A clipped first read and a rewind after storage leave the same old checkpoint."""
        _, base = self.segment([message('shared')])
        self.segment([message('shared'), message('discarded', 'assistant')])
        replacement = str(uuid4())
        rows = [message('new', 'assistant')]
        child, _ = self.segment(rows, rollout=replacement, base=base)
        self.select_rollout(child)
        last = t.snapshot(self.session, str(self.home), None)[1][-1]
        old = dict(native_id=self.native, segments=[self.native, replacement], through=replacement + ':3',
                   digest=last.digest, chain=last.chain, end_offset=last.offset + last.fact.size)
        for append in (False, True):
            with self.subTest(append=append):
                if append:
                    self.segment([*rows, message('later', 'assistant')], rollout=replacement, base=base)
                result = self.sync(state=old)
                self.assertTrue(result.unresolved)
                self.assertFalse(result.rows or result.state or result.rewinds or result.updates)

    def test_copied_prefix_commits_before_the_replacement_cut(self):
        """A copied branch must prove its cut target before the store can resolve a replacement header."""
        _, base = self.segment([message('first')])
        self.segment([message('first'), message('old', 'assistant')])
        known = t.view(self.session).row_ids
        replacement = str(uuid4())
        child, _ = self.segment([message('new', 'assistant')], rollout=replacement, base=base)
        self.select_rollout(child)
        parent = self.sync(known_rows=frozenset(known))
        self.assertEqual(parent.matched_rows, known)
        self.assertFalse(parent.rows or parent.rewinds)
        self.assertTrue(parent.has_more)
        child = self.sync()
        cut, = child.rewinds
        self.assertEqual((cut.cut_after_row, cut.cut_by_row), (known[1], replacement + ':2'))
        self.assertFalse(child.matched_rows or child.has_more)

    def test_partial_replacement_does_not_inherit_discarded_settings_or_calls(self):
        """Before the last slice, the new branch must ignore the discarded turn and its unfinished tool."""
        native = event('task_started', turn_id='active')
        context = {'type': 'turn_context', 'payload': {'turn_id': 'active', 'cwd': '/kept', 'model': 'one'}}
        _, base = self.segment([native, context])
        call = calls.tool_call('list_agent_models', {}, 'old')
        self.segment([native, context, event('task_started', turn_id='dropped'),
                      {'type': 'turn_context', 'payload': {'turn_id': 'dropped', 'cwd': '/wrong'}},
                      response(call)])
        child, _ = self.segment([response(calls.tool_output(call, 'orphan')), message('later', 'assistant')],
                                rollout=str(uuid4()), base=base)
        self.select_rollout(child)
        self.sync()
        part = self.sync(max_rows=2)
        self.assertTrue(part.has_more)
        self.assertEqual(part.rows[1].turn_id, 'active')
        orphan, = part.rows[1].entries
        self.assertEqual((orphan.working_dir, orphan.body.event), ('/kept', 'unpaired_tool_output'))
        self.assertNotIn('dropped', [turn.id for turn in part.turns])

    def test_replacement_can_cut_past_a_discarded_intermediate_rollout(self):
        """A second rewind may cut back into the original rather than the last replacement."""
        _, earlier = self.segment([message('one')])
        _, later = self.segment([message('one'), message('two')])
        self.segment([message('one'), message('two'), message('three')])
        self.sync()
        child, _ = self.segment([message('branch')], rollout=str(uuid4()), base=later)
        db = self.select_rollout(child)
        first = self.sync()
        self.assertEqual(first.rewinds[0].cut_after_row, self.native + ':2')
        replacement = str(uuid4())
        second, _ = self.segment([message('different')], rollout=replacement, base=earlier)
        second = second.rename(second.with_name(second.name.replace('10-00-00', '10-01-00')))
        db.execute('UPDATE threads SET rollout_path = ?', (str(second),))
        db.commit()
        result = self.sync()
        cut, = result.rewinds
        self.assertEqual((cut.cut_after_row, cut.cut_by_row), (self.native + ':1', replacement + ':2'))
        self.assertEqual(len(result.rows), 2)

    def test_active_branch_before_processed_sibling_can_finish_its_script(self):
        """A later physical sibling must not hide an active append or steal its tool and settings."""
        _, base = self.segment([message('shared')])
        active, sibling = sorted((str(uuid4()), str(uuid4())))
        start = [event('task_started', turn_id='t'),
                 {'type': 'turn_context', 'payload': {'turn_id': 't', 'cwd': '/active'}},
                 response(cells.exec_call('c', 'text("answer")'))]
        selected, _ = self.segment(start, rollout=active, base=base)
        self.segment([message('other')], rollout=sibling, base=base)
        self.select_rollout(selected)
        self.sync()
        self.sync()
        self.assertTrue(self.sync().has_more)
        switch = self.sync()
        selection, = switch.rewinds
        self.assertEqual(selection.on_rows, tuple(f'{active}:{i}' for i in range(2, 6)))
        self.assertEqual(selection.off_rows, (sibling + ':2', sibling + ':3'))
        self.assertFalse(switch.rows or switch.has_more)
        self.segment([*start, response(cells.cell_output('c')), event('task_complete', turn_id='t')],
                     rollout=active, base=base)
        answer = self.sync(max_rows=1)
        self.assertTrue(answer.has_more)
        self.assertFalse(answer.rewinds)
        self.assertEqual([r.native_row for r in answer.rows], [active + ':6'])
        self.assertEqual([(m.id, m.kind) for m in answer.turns], [('t', 'prompt')])
        self.assertEqual(answer.rows[0].entries[0].working_dir, '/active')
        self.assertEqual([(u.native_row, u.entry.body.tool) for u in answer.updates], [(active + ':5', 'run_script')])
        end = self.sync()
        self.assertEqual([r.native_row for r in end.rows], [active + ':7'])
        self.assertFalse(end.has_more)
        self.assertIsNone(self.sync().state)

    def test_late_end_after_reselection_uses_the_retained_opening_entry(self):
        """Sibling prompts after one task start must not overwrite each other's turn anchors."""
        _, base = self.segment([event('task_started', turn_id='t')])
        active, sibling = sorted((str(uuid4()), str(uuid4())))
        rows = [message('active', id='a'), event('user_message', message='active')]
        selected, _ = self.segment(rows, rollout=active, base=base)
        self.segment([message('other', id='b'), event('user_message', message='other')], rollout=sibling, base=base)
        self.select_rollout(selected)
        facts = [m for _ in range(4) for m in self.sync().turns if m.id == 't']
        self.assertEqual([(m.public_id, m.caused_by_row) for m in facts], [('a', active + ':3'), ('b', sibling + ':3')])
        self.segment([*rows, event('task_complete', turn_id='t')], rollout=active, base=base)
        end, = self.sync().turns
        self.assertEqual((end.id, end.caused_by_row), ('t', active + ':5'))
        self.assertIsNotNone(end.end_state)

    def test_optional_sibling_inserted_before_saved_position_is_consumed_once(self):
        """Restoring an older discarded file can shift row indexes without moving a verified cut."""
        _, base = self.segment([message('shared')])
        sibling, active = sorted((str(uuid4()), str(uuid4())))
        selected, _ = self.segment([message('active')], rollout=active, base=base)
        self.select_rollout(selected)
        self.sync()
        self.sync()
        other, _ = self.segment([message('other')], rollout=sibling, base=base)
        change = self.sync()
        self.assertEqual([r.native_row for r in change.rows], [sibling + ':2', sibling + ':3'])
        self.assertEqual(change.rewinds[0].cut_after_row, self.native + ':1')
        self.assertTrue(change.has_more)
        other.unlink()
        switch = self.sync()
        self.assertFalse(switch.rows or switch.has_more)
        self.assertEqual(switch.rewinds[0].on_rows, (active + ':2', active + ':3'))
        self.assertEqual(switch.rewinds[0].off_rows, (sibling + ':2', sibling + ':3'))
        self.assertIsNone(self.sync().state)
        self.segment([message('other')], rollout=sibling, base=base)
        self.assertIsNone(self.sync().state)

    def test_receipt_arriving_after_an_inactive_sibling_can_authenticate_the_selected_prompt(self):
        """The last file scanned may lack the selected branch's prompt and echo."""
        _, base = self.segment([message('shared')])
        active, sibling = sorted((str(uuid4()), str(uuid4())))
        echo = event('item_completed', thread_id=self.native, turn_id='a', item={
            'type': 'UserMessage', 'id': 'item', 'client_id': 'client',
            'content': [{'type': 'text', 'text': 'ask'}]})
        selected, _ = self.segment([event('task_started', turn_id='a'), message('ask'), echo],
                                   rollout=active, base=base)
        self.segment([], rollout=sibling, base=base)
        self.select_rollout(selected)
        for _ in range(4):
            self.sync()
        update, = self.sync(delivered_ids=frozenset({'client'})).updates
        self.assertEqual((update.native_row, update.caused_by_row, update.entry.body.source),
                         (active + ':4', active + ':5', 'mv2'))

    def test_written_reset_can_precede_or_replace_the_generated_file(self):
        """The written watermark belongs to one physical file, never to a reset sorted before it."""
        from multiverse import normalized_transcript as n
        from multiverse.harnesses.types import NormalizeWriteRequest
        result = self.adapter.from_normalized(NormalizeWriteRequest(
            transcript=n.NormalizedTranscript(turns=()), native_id=self.native, settings={}, cwd=str(self.work)))
        self.path.write_bytes(result.files[0].content)
        child, _ = self.segment([message('fresh', 'assistant')], rollout=str(uuid4()))
        child = child.rename(child.with_name(child.name.replace('10-00-00', '09-59-00')))
        self.select_rollout(child)
        for present in (True, False):
            with self.subTest(present=present):
                if not present:
                    self.path.unlink()
                change = self.sync(written_through=result.written.through, state=result.written.state)
                self.assertTrue(change.rewinds[0].cut_before_first)
                self.assertEqual(change.rows[-1].entries[0].body.parts[0].text, 'fresh')
                self.assertFalse(change.unresolved or change.has_more)

    def test_rewind_to_later_sibling_retires_the_earlier_selection(self):
        """A cut at the last stored row alone cannot abandon an earlier sibling Codex had reselected."""
        _, base = self.segment([])
        a, b = sorted((str(uuid4()), str(uuid4())))
        active, _ = self.segment([message('active')], rollout=a, base=base)
        _, fork = self.segment([message('sibling')], rollout=b, base=base)
        db = self.select_rollout(active)
        for _ in range(4):
            self.sync()
        child, _ = self.segment([message('new')], rollout=str(uuid4()), base=fork)
        db.execute('UPDATE threads SET rollout_path = ?', (str(child),))
        db.commit()
        cut, switch = self.sync().rewinds
        self.assertEqual(cut.cut_after_row, b + ':2')
        self.assertEqual(switch.on_rows, (b + ':1', b + ':2'))
        self.assertEqual(switch.off_rows, (a + ':1', a + ':2'))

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
        known = t.view(self.session).row_ids
        copy = self.sync(state=None, known_rows=set(known))
        self.assertEqual([copy.matched_row_turns[rid] for rid in known], ['preamble', 'preamble', 't', None, 't'])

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

    def test_late_displays_and_notifications_do_not_revise_unchanged_entries(self):
        """A slice boundary before a display or progress row must not manufacture a call or result revision."""
        direct = calls.tool_call('exec_command', {'cmd': 'printf inner'}, 'direct')
        script = cells.exec_call('script', 'notify("progress")')
        self.segment([
            event('task_started', turn_id='t'), response(direct),
            response(calls.tool_output(direct, 'Wall time: 1 seconds\nProcess exited with code 0\nOutput:\ninner')),
            event('item_completed', item=command('direct')),
            response(script), response(cells.cell_output('script', outcome='running', cell_id='1')),
            response(dict(calls.tool_output(script, 'progress'), name='exec')),
        ])
        whole = self.sync()
        self.request = replace(self.request, state=None)
        pages = [self.sync(max_rows=1) for _ in whole.rows]
        self.assertEqual(tuple(u for page in pages for u in page.updates), whole.updates)
        self.assertEqual(pages[-1].rows[0].result_links, {0: NormalizedResultLink(call_row=self.native + ':5')})

    def test_turn_abort_releases_incomplete_script(self):
        """A permanently interrupted cell must keep its unanswered call and completed inner actions."""
        self.segment([event('task_started', turn_id='t'), response(cells.exec_call('c', 'text(1)')),
                      event('item_completed', item=command('nested')), event('turn_aborted', turn_id='t')])
        self.assertFalse(any(r.entries for r in self.sync(max_rows=4).rows))
        closed = self.sync()
        self.assertEqual([u.entry.body.tool for u in closed.updates], ['run_script', 'shell', 'shell'])
        self.assertTrue(closed.updates[0].entry.body.unanswered)
        self.assertEqual(closed.updates[2].result_link, NormalizedResultLink(call_row=self.native + ':3', answers=True))
        self.assertTrue(all(u.caused_by_row == closed.rows[0].native_row for u in closed.updates))

    def test_first_prompt_after_written_task_start_keeps_its_own_end(self):
        """A cut before the prompt must not attach the resumed task or its end to the preceding turn."""
        self.segment([event('task_started', turn_id='t1'), message('one', id='u1'),
                      event('user_message', message='one'), event('task_complete', turn_id='t1'),
                      event('task_started', turn_id='t2'),
                      message('setup', internal_chat_message_metadata_passthrough={
                          'content_item_metadata': [{'provenance': {'type': 'harness'}}]}),
                      message('two', id='u2'), event('user_message', message='two'),
                      event('task_complete', turn_id='t2')])
        result = self.sync(written_through=f'{self.native}:5')
        self.assertEqual([row.turn_id for row in result.rows if row.entries], [f'{self.native}:2', 't2'])
        self.assertEqual([(turn.id, turn.end_state) for turn in result.turns if turn.end_state], [('t2', 'finished')])

    def test_late_answer_to_written_call_uses_source_id(self):
        """A late answer must identify the written call without translating its arguments back."""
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
        self.assertEqual(sync.updates, ())
        self.assertEqual(sync.rows[0].result_links, {0: NormalizedResultLink(call_row=result.written.through, answers=True)})

    def test_matched_task_start_does_not_open_a_prompt(self):
        """Matching a task start before its prompt must not invent an empty turn."""
        rows = [event('task_started', turn_id='first')]
        self.segment(rows)
        known = t.view(self.session).row_ids
        sync = self.sync(known_rows=set(known))
        self.assertEqual(sync.matched_rows, known)
        self.assertEqual([(m.id, m.public_id) for m in sync.turns], [('preamble', 'preamble')])
        self.assertEqual(sync.matched_row_turns, dict.fromkeys(known, 'preamble'))

        # Instructions after the start still belong to the preamble. A
        # subsequent end event alone cannot turn them into a prompt.
        self.segment([*rows, message('instructions', role='developer'), event('task_complete', turn_id='first')])
        known = t.view(self.session).row_ids[:3]
        sync = self.sync(state=None, known_rows=set(known))
        self.assertEqual(sync.matched_row_turns, dict.fromkeys(known, 'preamble'))
        self.assertEqual([(m.id, m.public_id) for m in sync.turns], [('preamble', 'preamble')])

    def test_rewind_retaining_only_a_matched_task_start_does_not_finish_a_turn(self):
        """A copied prompt on the discarded branch cannot make its task start an opener on the replacement."""
        start = event('task_started', turn_id='t')
        _, base = self.segment([start])
        self.segment([start, message('discarded'), event('user_message', message='discarded')])
        known = t.view(self.session).row_ids
        replacement, _ = self.segment([event('task_complete', turn_id='t')], rollout=str(uuid4()), base=base)
        self.select_rollout(replacement)

        copied = self.sync(known_rows=set(known))
        self.assertEqual(copied.matched_rows, known)
        self.assertEqual(copied.matched_row_turns[known[1]], 'preamble')
        self.assertEqual(copied.matched_row_turns[known[2]], 't')
        cut = self.sync()
        self.assertEqual(cut.rewinds[0].cut_after_row, known[1])
        self.assertFalse(cut.turns)

    def test_copied_turn_realtime_input_and_late_end(self):
        """A copied prefix must seed model settings and deduplicate a second saved voice tail."""
        voice = {'type': 'realtime_item', 'payload': {'type': 'session_input_saved', 'reason': 'session_end',
                 'input_item_id': 'voice', 'input': 'saved'}}
        self.segment([event('task_started', turn_id='a'),
                      {'type': 'turn_context', 'payload': {'turn_id': 'a', 'model': 'one', 'cwd': '/one'}},
                      message('first'), event('user_message', message='first'), voice, voice,
                      message('answer', role='assistant'), event('task_complete', turn_id='a')])
        known = t.view(self.session).row_ids[:6]

        class KnownRows:
            def __contains__(self, key):
                return key in known

        sync = self.sync(known_rows=KnownRows())
        self.assertEqual(sync.matched_rows, known)
        self.assertFalse(sync.row_order)
        self.assertEqual([sync.matched_row_turns[rid] for rid in known], ['preamble'] * 3 + ['a'] * 3)
        self.assertFalse(sync.rows[0].entries)
        self.assertEqual(sync.rows[1].entries[0].working_dir, '/one')
        self.assertEqual([(m.id, m.public_id, m.end_state) for m in sync.turns],
                         [('preamble', 'preamble', None), ('a', None, 'finished')])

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
        self.assertEqual(call.result_links, {1: NormalizedResultLink(call_row=call.native_row, answers=True)})
        self.assertEqual(result.result_link, call.result_links[1])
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
