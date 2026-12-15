"""Codex turn, usage and checkpoint invariants independent of the live provider."""
import json
import unittest
from dataclasses import replace

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex import async_questions, normalization, run_history
from multiverse.harnesses.codex.normalization import calls, display, fragments, messages
from multiverse.harnesses.types import RunFailure, RunMessage, RunRow, RunText
from multiverse.runtime.transcripts import Row


def sample(value, **changes):
    return dict(input_tokens=value, cached_input_tokens=0, output_tokens=1,
                reasoning_output_tokens=0, total_tokens=value + 1) | changes


def selected(*rows):
    return [Row(cursor=str(i), ref=None, label='prompt' if i == 3 else 'meta', kind=row['type'],
                turn='public-turn', data=row, at=row.get('timestamp')) for i, row in enumerate(rows)]


def source(*extras):
    return selected(
        {'type': 'session_meta', 'payload': {'id': 'old', 'creator_account_id': 'account',
                                            'model_provider': 'openai', 'cwd': '/old'}},
        {'type': 'event_msg', 'timestamp': '2026-12-12T10:00:00Z',
         'payload': {'type': 'task_started', 'turn_id': 'a', 'client_turn_id': 'client'}},
        {'type': 'turn_context', 'payload': {'turn_id': 'a', 'model': 'gpt-6-luna', 'effort': 'low'}},
        {'type': 'response_item', 'payload': messages.message('user', [{'type': 'input_text', 'text': 'go'}])},
        *extras,
        {'type': 'event_msg', 'timestamp': '2026-12-12T10:00:01Z',
         'payload': {'type': 'task_complete', 'turn_id': 'a'}},
    )


def build(transcript, *, account=None):
    history, losses = normalization.write(transcript, cwd='/work', model='gpt-6.1-terra', settings={}, account=account)
    return list(map(json.loads, history.content().splitlines())), losses


def replay(*items, drop=False):
    return run_history.session(items, model='gpt-6-luna', session_id='test', cwd='/work',
                               at='2026-12-12T12:00:00Z', system='', drop_reasoning=drop)


def native(payload, outer='response_item'):
    return RunRow(format=run_history.FORMAT, data={'type': outer, 'payload': payload})


class CodexHistoryTest(unittest.TestCase):
    def test_title_is_outside_the_rollout(self):
        """Silently adding a title to the header would look successful but leave the session unnamed."""
        rows, lost = build(n.NormalizedTranscript(title='Private thread name'))
        self.assertNotIn('Private thread name', json.dumps([rows, lost]))
        self.assertEqual(len(lost), 1)
        self.assertIn('title', lost[0])
        self.assertFalse(build(n.NormalizedTranscript())[1])

    def test_mcp_names_span_turns_and_checkpoints(self):
        """Two servers can sanitize to one namespace even when one appears only inside a checkpoint."""
        def pair(server):
            call = n.ToolCall(call_id=server, arguments=n.McpCallArgs(server=server, tool='lookup', arguments={}))
            result = n.ToolResult(call_id=server, detail=n.McpCallDetail(outcome='ok'),
                                  content=(n.TextPart(text='ok'),))
            return n.Entry(body=call), n.Entry(body=result)

        def render(a, b, model):
            first = n.Turn(entries=pair(a))
            checkpoint = n.Entry(body=n.Compaction(kept=pair(b), summary='state'))
            last = n.Turn(entries=(checkpoint, replace(pair('solo-a')[0], abandoned=True), *pair('solo_a')))
            history, lost = normalization.write(n.NormalizedTranscript(turns=(first, last)), cwd='/work',
                                                model=model, settings={'features': {'non_prefixed_mcp_tool_names': True}})
            self.assertFalse(lost)
            direct, solo = [r['payload'] for r in history.rows if r['type'] == 'response_item'
                            and r['payload'].get('name')]
            saved, = [r['payload']['replacement_history'][0] for r in history.rows if r['type'] == 'compacted']
            return direct, saved, solo

        left, right, solo = render('docs-a', 'docs_a', 'gpt-5.5')
        self.assertEqual(solo['namespace'], 'solo_a')
        self.assertNotEqual(left['namespace'], right['namespace'])
        for item in (left, right):
            self.assertRegex(item['namespace'], r'^docs_a_[0-9a-f]{12}$')
        for script, direct in zip(render('docs_a', 'docs-a', 'gpt-6.1-terra'), (right, left, solo)):
            self.assertIn('tools.' + direct['namespace'] + '__lookup', script['input'])
            self.assertIn('content(block)', script['input'])

    def test_release_fallback_calls(self):
        """The new 0.177.4 settings and inventory tools have no portable equivalent but must survive natively."""
        for namespace, name, args in [
            ('codex_settings', 'list', {}), ('codex_settings', 'update', {'reasoning_effort': 'low'}),
            (None, 'environment_info', {'environment_id': 'local'}), (None, 'list_agent_models', {}),
        ]:
            call = calls.tool_call(name, args, 'id', namespace=namespace)
            output = calls.tool_output(call, '{"ok":true}')
            transcript = normalization.read(source(*({'type': 'response_item', 'payload': p} for p in (call, output))))
            _, request, result = transcript.turns[0].entries
            self.assertEqual(request.body.tool, 'other_tool')
            self.assertEqual(result.body.tool, 'other_tool')
            rows, lost = build(n.from_data(n.to_data(transcript)))
            self.assertEqual(lost, ())
            _, restored, reply = [r['payload'] for r in rows if r['type'] == 'response_item']
            self.assertEqual(restored, dict(call, call_id=restored['call_id']))
            self.assertEqual(reply, dict(output, call_id=restored['call_id']))

    def test_display_caps_do_not_change_model_input(self):
        """The UI's 256 KiB argument and 64 KiB error caps must never replace exact model-facing bytes."""
        args = {'query': 'ü' * 131072}
        error = 'tool call error: ' + 'é' * 35000
        call = calls.tool_call('lookup', args, 'm', namespace='mcp__fixture')
        output = calls.tool_output(call, 'Wall time: 0.1000 seconds\nOutput:\n' + error)
        item = display.mcp('m', 'fixture', 'lookup', args, error=error, duration_ms=100)
        rows = source({'type': 'response_item', 'payload': call},
                      {'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': item}},
                      {'type': 'response_item', 'payload': output})
        rows[0].data['payload']['history_mode'] = 'paginated'
        transcript = normalization.read(rows)
        _, request, result = transcript.turns[0].entries
        self.assertEqual(request.body.arguments.arguments, args)
        self.assertEqual(result.body.content[0].text, error)
        history, _ = normalization.write(transcript, model='gpt-5.5', settings={}, cwd='/work')
        stored, = [r['payload']['item'] for r in history.rows if r['payload'].get('item', {}).get('type') == 'McpToolCall']
        self.assertIsNone(stored['arguments'])
        self.assertLessEqual(len(stored['error']['message'].encode()), 65536)
        self.assertIn('MCP error truncated for persistence', stored['error']['message'])
        restored, reply = [r['payload'] for r in history.rows if r['payload'].get('call_id')]
        self.assertEqual(json.loads(restored['arguments']), args)
        self.assertIn(error, json.dumps(reply, ensure_ascii=False))

    def test_only_surviving_ciphertext_pins_login(self):
        """An ordinary Codex entry or a replaced checkpoint cannot force a fallback copy or a second login."""
        meta = n.OpaquePayload.from_json({'status': 'completed'}, format='codex-turn', harness='codex',
                                         provider='openai', account='A')
        prompt = n.Entry(body=n.Prompt(parts=(n.TextPart(text='input'),)), native=meta)
        first = n.Turn(entries=(prompt,), native=meta, source_harness='codex')
        plain = replay(first)
        self.assertFalse(plain.accounts or plain.reasoning_accounts)
        self.assertIn(b'input', plain.content)
        def checkpoint(account):
            saved = n.OpaquePayload.from_json([[0, {'type': 'compaction', 'encrypted_content': 'sealed-' + account}]],
                                               format='codex-compaction', harness='codex', provider='openai',
                                               model='gpt-6.1-terra', account=account)
            return n.Entry(body=n.Compaction(opaque=saved))
        old = n.Turn(entries=(checkpoint('A'),), source_harness='codex')
        for kind in ('prompt', 'preamble'):
            latest = n.Turn(kind=kind, entries=(checkpoint('B'),), source_harness='codex', model='gpt-6.1-terra')
            full = replay(first, old, latest)
            self.assertEqual(full.accounts, {'B'})
            self.assertEqual(full.reasoning_accounts, {'B'})
            self.assertIn(b'sealed-B', full.content)
            self.assertNotIn(b'sealed-A', full.content)
            self.assertNotIn(b'sealed-', replay(first, old, latest, drop=True).content)
        reset = native({'message': '', 'replacement_history': []}, 'compacted')
        self.assertFalse(replay(old, reset).accounts)

    def test_native_encryption_boundaries(self):
        """Raw call markers, encrypted blocks and legacy agent communications must all obey the login gate."""
        header = native({'creator_account_id': 'A', 'model_provider': 'openai'}, 'session_meta')
        block = {'type': 'encrypted_content', 'encrypted_content': 'sealed'}
        for row in (
            native({'type': 'function_call', 'encrypted_function_args': ['token'], 'arguments': '{"token":"sealed"}'}),
            native({'type': 'function_call_output', 'output': [block]}),
            native({'type': 'custom_tool_call_output', 'output': [block]}),
            native({'type': 'agent_message', 'content': [block]}),
            native({'type': 'message', 'role': 'user', 'content': [block]}),
            native({'content': [block]}, 'inter_agent_communication'),
            native({'encrypted_content': 'sealed'}, 'inter_agent_communication'),
        ):
            full = replay(header, row)
            self.assertEqual(full.accounts, {'A'})
            self.assertEqual(full.reasoning_accounts, {'A'})
            self.assertIn(b'sealed', full.content)
            for stripped in (replay(row), replay(header, row, drop=True)):
                self.assertNotIn(b'sealed', stripped.content)
                self.assertFalse(stripped.accounts)
                self.assertTrue(stripped.lost)

    def test_tool_pair_across_turns(self):
        """Background results stay at their arrival position, even after the next prompt."""
        call = n.ToolCall(call_id='bg', arguments=n.ShellArgs(command='printf hello'))
        answer = n.ToolResult(call_id='bg', detail=n.ShellDetail(state='completed', exit_code=0),
                              content=(n.TextPart(text='hello'),))
        prompt = n.Entry(body=n.Prompt(parts=(n.TextPart(text='next'),)))
        turns = (n.Turn(entries=(n.Entry(body=call),)), n.Turn(entries=(prompt, n.Entry(body=answer))))
        rows, _ = build(n.NormalizedTranscript(turns=turns))
        start, message, end = [r['payload'] for r in rows if r['type'] == 'response_item']
        self.assertEqual(message['role'], 'user')
        self.assertEqual(start['call_id'], end['call_id'])
        self.assertIn('hello', json.dumps(end['output']))

    def test_missing_tool_call_does_not_break_remaining_pairs(self):
        """A cleared call must not strand later replies or make a reused ID look like a shell."""
        orphan = n.Entry(body=n.ToolResult(call_id='old', detail=n.ShellDetail(state='running', task_id='5'),
                                           content=(n.TextPart(text='orphan output'),)))
        stop = n.Entry(body=n.ToolCall(call_id='stop', arguments=n.TaskControlArgs(action='kill', task_id='5')))
        reply = n.Entry(body=n.ToolResult(call_id='stop', detail=n.TaskControlDetail(outcome='not_running')))
        for first in (orphan, n.Entry(body=n.Compaction(kept=(orphan,), summary='summary'))):
            with self.subTest(kind=first.kind):
                turn = n.Turn(entries=(first, stop, reply))
                rows, lost = build(n.NormalizedTranscript(turns=(turn,)))
                self.assertEqual(lost, ('Omitted the result of a call that is not in the transcript',))
                self.assertNotIn('orphan output', json.dumps(rows))
                call, result = [r['payload'] for r in rows if r['type'] == 'response_item']
                self.assertEqual(call['name'], 'task_control')
                self.assertEqual(call['call_id'], result['call_id'])
                self.assertIn('not_running', result['output'])

    def test_version_and_empty_turn(self):
        """A newer catalog cannot be guessed, and dead context alone cannot manufacture an empty turn."""
        turn = n.Turn(entries=(n.Entry(body=n.SessionContext(kind='foreign')),), end_state='finished')
        transcript = n.NormalizedTranscript(turns=(turn,))
        for field in ('schema_version', 'catalog_version'):
            with self.assertRaisesRegex(ValueError, field):
                build(replace(transcript, **{field: 100}))
        rows, _ = build(transcript)
        self.assertEqual([r['type'] for r in rows], ['session_meta'])

    def test_checkpoint_positions_and_readable_fallback(self):
        """Discarded markers must not move encrypted checkpoints past retained messages or erase readable summaries."""
        checkpoint = {'type': 'compacted', 'payload': {'message': '', 'replacement_history': [
            fragments.turn_aborted(developer=False), {'type': 'compaction', 'encrypted_content': 'secret'},
            messages.message('user', [{'type': 'input_text', 'text': 'kept'}]),
            {'type': 'message', 'role': 'user', 'content': [
                {'type': 'input_text', 'text': fragments.SUMMARY_PREFIX + 'available'}]}]}}
        transcript = normalization.read(source(checkpoint))
        self.assertEqual(transcript.turns[0].entries[-1].body.summary, 'available')
        for account in ('account', 'other'):
            rows, lost = build(transcript, account=account)
            self.assertFalse(lost)
            payload, = [r['payload'] for r in rows if r['type'] == 'compacted']
            if account == 'account':
                self.assertEqual(payload['replacement_history'][0]['type'], 'compaction')
            else:
                self.assertIn('available', payload['message'])
                self.assertNotIn('secret', json.dumps(payload))

    def test_preamble_and_realtime_identity(self):
        """Preamble entries do not inherit reply counters, and saved voice tails appear only once."""
        voice = {'type': 'realtime_item', 'payload': {'type': 'session_input_saved', 'reason': 'session_end',
                  'input_item_id': 'voice', 'input': 'saved'}}
        rows = source(voice, voice, {'type': 'token_usage_record', 'payload': {
            'turn_id': 'a', 'usage': sample(1), 'turn_token_usage': sample(1)}})
        rows.insert(3, replace(rows[3], turn=None, label='injected', data={'type': 'response_item',
                    'payload': messages.message('developer', [{'type': 'input_text', 'text': 'note'}])}))
        rows[4].data['payload']['phase'] = {'invalid': True}
        rows[1].data['timestamp'] = 123
        preamble, turn = n.from_data(n.to_data(normalization.read(rows))).turns
        self.assertEqual(preamble.kind, 'preamble')
        self.assertFalse(any((preamble.usage, preamble.effort, preamble.started_at, preamble.ended_at,
                              preamble.end_state, preamble.native)))
        self.assertEqual(turn.usage.total_tokens, 2)
        self.assertIsNone(turn.started_at)
        self.assertEqual([e.ref for e in turn.entries], [None, 'voice'])
        self.assertIsNone(turn.entries[0].phase)
    def test_async_reply_after_turn_boundary(self):
        """A later answer must refer to the newly emitted call and keep its original question index."""
        questions = (n.AsyncQuestionItem(title='A'), n.AsyncQuestionItem(title='B'))
        call = n.ToolCall(call_id='old', arguments=n.AskQuestionAsyncArgs(questions=questions))
        result = n.ToolResult(call_id='old', detail=n.AskQuestionAsyncDetail(outcome='accepted'))
        reply = n.Prompt(reply_to=async_questions.question_id('old', 1), question='B', answer='Yes')
        first = n.Turn(entries=(n.Entry(body=call), n.Entry(body=result)), end_state='finished')
        last = n.Turn(entries=(n.Entry(role='user', body=reply),))
        rows, lost = build(n.NormalizedTranscript(turns=(first, last)))
        self.assertEqual(lost, ())
        items = [row['payload'] for row in rows if row['type'] == 'response_item']
        self.assertEqual(items[0]['name'], 'request_user_input_async')
        self.assertNotEqual(items[0]['call_id'], 'old')
        expected = async_questions.question_id(items[0]['call_id'], 1)
        answer = json.loads(items[-1]['content'][0]['text'].splitlines()[1])
        self.assertEqual(answer[0]['questionItemId'], expected)

    def test_normalized_one_shot_login_scope(self):
        """The private login is known only after setup; an unverified login gets the safe checkpoint copy."""
        saved = n.OpaquePayload.from_json([[0, {'type': 'compaction', 'encrypted_content': 'sealed'}]],
                                          format='codex-compaction', harness='codex', account='A', provider='openai')
        prefix = RunMessage(role='user', blocks=(RunText(text='old input'),))
        turn = n.Turn(source_harness='codex', model='gpt-6-luna', end_state='finished',
                      entries=(n.Entry(role='harness', body=n.Compaction(opaque=saved)),))
        def replay(drop):
            return run_history.session((prefix, turn), model='gpt-6-luna', session_id='test',
                                       cwd='/work', at='2026-12-12T12:00:00Z', system='', drop_reasoning=drop)
        full, fallback = replay(False), replay(True)
        self.assertEqual(full.reasoning_accounts, {'A'})
        full.check_login({'workspaceRouting': {'chatgptAccountId': 'A'}})
        with self.assertRaises(RunFailure):
            full.check_login({'workspaceRouting': {'chatgptAccountId': 'B'}})
        fallback.check_login({})
        self.assertIn(b'sealed', full.content)
        self.assertNotIn(b'sealed', fallback.content)
        self.assertIn(b'Compaction summary unavailable', fallback.content)
        for copy in (full, fallback):
            self.assertNotIn(b'old input', copy.content)
            self.assertNotIn(b'task_started', copy.content)
            self.assertNotIn(b'dynamic_tools": [{', copy.content)

    def test_native_usage_is_not_context_or_thread_usage(self):
        """Turn counters accumulate over replies; summing snapshots or replaying context totals overstates cost."""
        rows = source(
            {'type': 'token_usage_record', 'payload': {'turn_id': 'a', 'usage': sample(2),
             'turn_token_usage': sample(2), 'thread_token_usage': sample(2000)}},
            {'type': 'token_usage_record', 'payload': {'turn_id': 'a', 'usage': sample(6),
             'turn_token_usage': sample(8, output_tokens=2, total_tokens=10), 'thread_token_usage': sample(2006)}},
            {'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {'last_token_usage': sample(400)}}},
            {'type': 'event_msg', 'payload': {'type': 'turn_aborted', 'turn_id': 'different'}},
        )
        history = normalization.read(rows, delivery_rows={3})
        turn, = history.turns
        self.assertEqual((turn.id, turn.source, turn.end_state), ('public-turn', 'mv2', 'finished'))
        self.assertEqual((turn.usage.total_tokens, turn.usage.cached_input_tokens), (10, 0))
        output, lost = build(n.from_data(n.to_data(history)))
        self.assertEqual(lost, ())
        usage = [row['payload'] for row in output if row['type'] == 'token_usage_record']
        self.assertEqual([u['thread_token_usage']['total_tokens'] for u in usage], [3, 10])
        self.assertNotEqual(usage[0]['turn_id'], 'a')
        self.assertNotIn('client_turn_id', json.dumps(output))
        self.assertFalse(any(row['payload'].get('type') == 'token_count' for row in output))

    def test_omitted_usage_does_not_inflate_subsequent_turns(self):
        """Only replayed counters may contribute to thread totals, even with missing optional fields."""
        rows = source({'type': 'token_usage_record', 'payload': {'turn_id': 'a', 'usage': sample(1),
                       'turn_token_usage': sample(1, cache_write_input_tokens=None)}})
        turn, = normalization.read(rows).turns
        corrupt = turn.native.to_json()
        corrupt['usage_records'][0]['turn_token_usage']['total_tokens'] = None
        invalid = n.OpaquePayload.from_json(corrupt, format='codex-turn', harness='codex')
        turns = (replace(turn, native=None), replace(turn, native=invalid), turn)
        output, lost = build(n.NormalizedTranscript(turns=turns))
        record, = [r['payload'] for r in output if r['type'] == 'token_usage_record']
        self.assertEqual(record['thread_token_usage']['total_tokens'], 2)
        self.assertEqual(len(lost), 2)

    def test_checkpoint_keeps_only_intended_inputs(self):
        """A foreign account cannot receive the encrypted summary, and replay must still cut older history."""
        checkpoint = {'type': 'compacted', 'payload': {'message': '', 'replacement_history': [
            {'type': 'compaction', 'encrypted_content': 'private-checkpoint'},
            messages.message('user', [{'type': 'input_text', 'text': 'kept'}])]}}
        transcript = normalization.read(source(checkpoint))
        for account in ('account', 'other', None):
            output, lost = build(transcript, account=account)
            restored, = [row['payload'] for row in output if row['type'] == 'compacted']
            remaining = restored['replacement_history']
            self.assertEqual(len(remaining), 2)
            self.assertIn('kept', json.dumps(remaining))
            self.assertNotIn('"go"', json.dumps(remaining))
            self.assertEqual('private-checkpoint' in json.dumps(output), account == 'account')
            self.assertEqual(bool(lost), account != 'account')
            if not lost:
                self.assertEqual(remaining[0]['type'], 'compaction')

    def test_interrupted_turn_reasons(self):
        """A superseded turn must remain distinguishable from a generic interruption on resume."""
        prompt = n.Entry(body=n.Prompt(parts=(n.TextPart(text='go'),)))
        for reason, expected in [('newer_turn', 'replaced'), ('shutdown', 'interrupted'), ('user', 'interrupted'),
                                 ('interrupted', 'interrupted'), ('review_ended', 'review_ended'),
                                 ('budget_limited', 'budget_limited'), (None, 'interrupted')]:
            with self.subTest(reason=reason):
                turn = n.Turn(entries=(prompt,), end_state='interrupted', end_reason=reason)
                rows, lost = build(n.NormalizedTranscript(turns=(turn,)))
                self.assertEqual(rows[-1]['payload']['reason'], expected)
                self.assertEqual(bool(lost), reason == 'shutdown')
                marked = reason in (None, 'user', 'interrupted', 'budget_limited')
                self.assertEqual('<turn_aborted>' in json.dumps(rows), marked)

    def test_foreign_turn_and_incomplete_history(self):
        """An imported or interrupted turn must not transfer foreign model settings or fabricate an end."""
        prompt = n.Entry(body=n.Prompt(parts=(n.TextPart(text='go'),)), role='user')
        first = n.Turn(entries=(prompt,), source_harness='claude', model='foreign', effort='foreign',
                       usage=n.TokenUsage(total_tokens=73))
        last = n.Turn(entries=(prompt,), end_state='interrupted', end_reason='replaced')
        output, lost = build(n.NormalizedTranscript(turns=(first,last)))
        self.assertNotIn('foreign', json.dumps(output))
        self.assertFalse(any(r['type'] == 'token_usage_record' for r in output))
        self.assertEqual([r['payload']['type'] for r in output if r['type'] == 'event_msg'],
                         ['task_started', 'item_completed', 'task_started', 'item_completed', 'turn_aborted'])
        self.assertEqual(output[-1]['payload']['reason'], 'replaced')
        self.assertNotIn('<turn_aborted>', json.dumps(output[-2]))

    def test_missing_command_notice_and_checkpoint_details(self):
        """The readable notice and summary can survive even when usage and instructions are lost."""
        command = n.UserCommand(name='setting', model_saw=True)
        notice = n.TaskNotice(task_kind='shell', status='completed', summary='complete', usage=n.TaskUsage(tokens=0))
        checkpoint = n.Compaction(summary='checkpoint', instructions='private instructions')
        def write(*bodies):
            turn = n.Turn(entries=tuple(n.Entry(body=b) for b in bodies))
            return build(n.NormalizedTranscript(turns=(turn,)))

        rows, lost = write(command, notice, checkpoint)
        self.assertEqual(len(lost), 3)
        for key in ('command', 'usage', 'instructions'):
            self.assertIn(key, ' '.join(lost))
        self.assertNotIn(checkpoint.instructions, json.dumps([rows, lost]))
        self.assertIn('complete', json.dumps(rows))
        self.assertIn('checkpoint', json.dumps(rows))
        self.assertFalse(write(replace(command, model_saw=False), replace(command, expansion='expanded'),
                               replace(notice, usage=None), replace(checkpoint, instructions=None))[1])

    def test_legacy_checkpoint_user_prompts_and_injection_wrappers(self):
        """Legacy user prompts in replacement_history must stay Prompts without misclassifying wrappers, roles or summaries."""
        def raw(role, text, **extra):
            return {'type': 'message', 'role': role, 'content': [{'type': 'input_text', 'text': text}], **extra}

        replacement = [
            raw('user', '<environment_context>\n<cwd>/old</cwd>\n</environment_context>'),
            raw('user', '# AGENTS.md instructions for /old\n\n<INSTRUCTIONS>\nrules\n</INSTRUCTIONS>'),
            raw('user', '<goal_context>Continue working toward the active thread goal.</goal_context>'),
            raw('user', '<hook_prompt hook_run_id="h1">hook note</hook_prompt>'),
            raw('user', 'explicit harness context', internal_chat_message_metadata_passthrough={
                'content_item_metadata': [{'provenance': {'type': 'harness'}}],
            }),
            raw('user', 'inherited copy'),
            raw('developer', 'developer guidance'),
            raw('user', 'legacy plain prompt'),
            raw('user', 'Message from lead:\ndo not guess mv2'),
            raw('user', fragments.SUMMARY_PREFIX + 'kept summary'),
        ]
        meta = [{}] * len(replacement)
        meta[5] = {'inherited_user_message': True}
        checkpoint = {'type': 'compacted', 'payload': {
            'message': '', 'replacement_history': replacement, 'replacement_history_metadata': meta,
        }}
        transcript = normalization.read(source(checkpoint))
        comp = transcript.turns[0].entries[-1].body
        self.assertIsInstance(comp, n.Compaction)
        self.assertEqual(comp.summary, 'kept summary')
        self.assertEqual(
            [(e.role, e.kind, getattr(e.body, 'kind', getattr(e.body, 'topic', getattr(e.body, 'source', None))))
             for e in comp.kept],
            [
                ('harness', 'session_context', 'environment'),
                ('harness', 'session_context', 'instructions'),
                ('harness', 'harness_note', 'goal'),
                ('harness', 'harness_note', 'hook'),
                ('harness', 'session_context', 'context'),
                ('harness', 'session_context', 'inherited_user_message'),
                ('harness', 'harness_note', None),
                ('user', 'prompt', 'person'),
                ('user', 'prompt', 'person'),
            ],
        )
        prompts = [e.body for e in comp.kept if isinstance(e.body, n.Prompt)]
        self.assertEqual([p.parts[0].text for p in prompts],
                         ['legacy plain prompt', 'Message from lead:\ndo not guess mv2'])
        self.assertTrue(all(p.source == 'person' and p.started_turn is None for p in prompts))

        # Cross-harness write to Claude preserves the legacy prompts and drops SessionContext wrappers.
        from multiverse.harnesses.claude.normalize import provider as claude_provider
        from multiverse.harnesses.types import NormalizeWriteRequest
        written = claude_provider.write(NormalizeWriteRequest(transcript=transcript, cwd='/work'))
        blob = b''.join(f.content for f in written.files).decode('utf-8')
        self.assertIn('legacy plain prompt', blob)
        self.assertIn('Message from lead:\\ndo not guess mv2', blob)
        self.assertIn('kept summary', blob)
        self.assertNotIn('<environment_context>', blob)
        self.assertNotIn('AGENTS.md instructions', blob)
        self.assertNotIn('inherited copy', blob)

    def test_foreign_media_file_id_blocked_across_messages_compactions_and_tools(self):
        """Foreign file_id handles must not escape into Codex messages, compactions or tool outputs while Codex handles stay."""
        def entries_for(tag):
            img = n.ImagePart(file_id=f'{tag}_img', mime_type='image/png', path=f'/work/{tag}.png')
            aud = n.AudioPart(file_id=f'{tag}_aud', mime_type='audio/wav', path=f'/work/{tag}.wav')
            view_call = n.ToolCall(call_id=f'{tag}_v', arguments=n.ReadFileArgs(path=f'/work/{tag}.png'))
            view_res = n.ToolResult(call_id=f'{tag}_v', detail=n.ReadFileDetail(outcome='ok'), content=(img,))
            gen_call = n.ToolCall(call_id=f'{tag}_g', arguments=n.GenerateImageArgs(prompt='draw'))
            gen_res = n.ToolResult(call_id=f'{tag}_g', detail=n.GenerateImageDetail(outcome='ok'), content=(img,))
            other_call = n.ToolCall(call_id=f'{tag}_o', arguments=n.OtherToolArgs(name='custom_tool'))
            other_res = n.ToolResult(call_id=f'{tag}_o', detail=n.OtherToolDetail(outcome='ok'), content=(img, aud))
            kept_call = n.ToolCall(call_id=f'{tag}_kv', arguments=n.ReadFileArgs(path=f'/work/{tag}_kept.png'))
            kept_res = n.ToolResult(call_id=f'{tag}_kv', detail=n.ReadFileDetail(outcome='ok'),
                                    content=(n.ImagePart(file_id=f'{tag}_kept_img', mime_type='image/png'),))
            comp = n.Compaction(summary='summary', kept=(
                n.Entry(role='user', body=n.Prompt(parts=(n.ImagePart(file_id=f'{tag}_comp_img', mime_type='image/png'),))),
                n.Entry(role='assistant', body=kept_call),
                n.Entry(role='harness', body=kept_res),
            ))
            return (
                n.Entry(role='user', body=n.Prompt(parts=(n.TextPart(text=tag), img, aud))),
                n.Entry(role='assistant', body=view_call), n.Entry(role='harness', body=view_res),
                n.Entry(role='assistant', body=gen_call), n.Entry(role='harness', body=gen_res),
                n.Entry(role='assistant', body=other_call), n.Entry(role='harness', body=other_res),
                n.Entry(role='harness', body=comp),
            )

        # Also check a cross-harness split where a Codex call's result arrives in a foreign turn.
        split_call = n.ToolCall(call_id='split_v', arguments=n.ReadFileArgs(path='/work/split.png'))
        split_res = n.ToolResult(call_id='split_v', detail=n.ReadFileDetail(outcome='ok'),
                                 content=(n.ImagePart(file_id='split_foreign_img', mime_type='image/png'),))
        transcript = n.NormalizedTranscript(turns=(
            n.Turn(source_harness='codex', entries=(*entries_for('cdx'), n.Entry(role='assistant', body=split_call))),
            n.Turn(source_harness='agy', entries=(*entries_for('agy'), n.Entry(role='harness', body=split_res))),
            n.Turn(source_harness=None, entries=(
                n.Entry(role='user', body=n.Prompt(parts=(n.ImagePart(file_id='unknown_img', mime_type='image/png'),))),
            )),
        ))
        history, lost = normalization.write(transcript, cwd='/work', model='gpt-6.3-astra', settings={})
        rendered = history.content().decode('utf-8')
        # Valid Codex file_ids survive across prompts, tools and compactions.
        for expected in ('cdx_img', 'cdx_aud', 'cdx_comp_img', 'cdx_kept_img'):
            self.assertIn(expected, rendered)
        # Foreign (agy) and unknown-provenance file_ids never escape anywhere (including ImageGeneration.fileId).
        for forbidden in ('agy_img', 'agy_aud', 'agy_comp_img', 'agy_kept_img', 'split_foreign_img', 'unknown_img'):
            self.assertNotIn(forbidden, rendered)
        self.assertTrue(any('foreign image reference' in line for line in lost))
        self.assertTrue(any('foreign audio reference' in line for line in lost))
