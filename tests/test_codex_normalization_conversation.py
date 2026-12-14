"""Typed read/write conversion of non-tool Codex conversational entries."""
from dataclasses import replace
import json
import struct
import unittest
import zlib

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex import async_questions
from multiverse.harnesses.codex.normalization import conversation, fragments, media, messages, target
from multiverse.harnesses.codex.normalization.context import Context


def _row(kind, payload, *, at='2026-12-12T10:00:00.000Z', metadata=None):
    out = {'type': kind, 'payload': payload, 'timestamp': at}
    if metadata is not None:
        out['metadata'] = metadata
    return out


def _png_chunk(tag, payload):
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack('>I', len(payload)) + tag + payload + struct.pack('>I', crc)


def _tiny_png():
    ihdr = struct.pack('>IIBBBBB', 2, 2, 8, 2, 0, 0, 0)
    raw = b'\x00' + b'\x00' * 6 + b'\x00' + b'\x00' * 6
    return (b'\x89PNG\r\n\x1a\n' + _png_chunk(b'IHDR', ihdr)
            + _png_chunk(b'IDAT', zlib.compress(raw)) + _png_chunk(b'IEND', b''))


def _read_ctx(*, model='gpt-6.3-astra', account='acct-1', provider='openai'):
    return Context(cwd='/work', model=model, account=account, provider=provider, target=None)


def _write_ctx(*, model='gpt-6.3-astra', account='acct-1', provider='openai', turn_id='turn-1'):
    return Context(cwd='/work', model=model, account=account, provider=provider, turn_id=turn_id,
                   target=target.resolve(model=model))


class ConversationPromptTests(unittest.TestCase):
    def test_person_prompt_media_and_ui_echo_round_trip(self):
        """Prompts preserve attachment positions, strip matched tags on read, and emit UserMessage UI echoes."""
        png = _tiny_png()
        raw_content = media.prompt_content([
            ({'type': 'input_text', 'text': 'look '}, None),
            (media.inline_part('image/png', png, detail='high'), '/work/shot.png'),
            ({'type': 'input_text', 'text': ' and <image> literal'}, None),
        ])
        row = _row('response_item', messages.message('user', raw_content, item_id='msg_1'))
        rctx = _read_ctx()
        entries = conversation.read(row, ctx=rctx, label='prompt', source='person')
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual((entry.role, entry.ref, entry.at), ('user', 'msg_1', '2026-12-12T10:00:00.000Z'))
        self.assertIsInstance(entry.body, n.Prompt)
        self.assertEqual(entry.body.source, 'person')
        self.assertTrue(entry.body.started_turn)
        self.assertEqual(entry.body.parts, (
            n.TextPart(text='look '),
            n.ImagePart(mime_type='image/png', data=png, path='/work/shot.png', detail='high', size_bytes=len(png)),
            n.TextPart(text=' and <image> literal'),
        ))

        wctx = _write_ctx()
        written = conversation.write(entry, ctx=wctx)
        self.assertEqual(wctx.lost, [])
        self.assertEqual([r['type'] for r in written], ['response_item', 'event_msg'])
        self.assertEqual(written[0]['payload']['content'][1]['text'], '<image name=[Image #1] path="/work/shot.png">')
        self.assertEqual(written[0]['payload']['internal_chat_message_metadata_passthrough']['turn_id'], 'turn-1')
        self.assertEqual(written[1]['payload']['type'], 'item_completed')
        self.assertEqual(written[1]['payload']['item']['type'], 'UserMessage')
        self.assertEqual(written[1]['payload']['item']['content'][1], {
            'type': 'local_image', 'path': '/work/shot.png', 'detail': 'high',
        })

    def test_mv2_prompt_stays_verbatim_while_person_ide_context_splits(self):
        """mv2 deliveries keep their exact text, while IDE setup headers split into a harness note for people."""
        ide_text = '# Context from my IDE setup:\n\n## Active file: a.py\n\n## My request for Codex:\nfix bug'
        row = _row('response_item', messages.message('user', [{'type': 'input_text', 'text': ide_text}], item_id='m2'))
        mv2_entries = conversation.read(row, ctx=_read_ctx(), label='prompt', source='mv2')
        self.assertEqual(len(mv2_entries), 1)
        self.assertEqual(mv2_entries[0].body, n.Prompt(parts=(n.TextPart(text=ide_text),), source='mv2', started_turn=True))

        person_entries = conversation.read(row, ctx=_read_ctx(), label='prompt', source='person')
        self.assertEqual(len(person_entries), 2)
        self.assertIsInstance(person_entries[0].body, n.HarnessNote)
        self.assertEqual(person_entries[0].body.topic, 'ide_context')
        self.assertEqual(person_entries[1].body, n.Prompt(parts=(n.TextPart(text='fix bug'),), source='person', started_turn=True))

    def test_async_question_reply_round_trips_and_realtime_tail_reconstructs(self):
        """Async replies keep question ID, question and answer; voice tails read only on session_end."""
        qid = async_questions.question_id('call_q', 0)
        reply_row = _row('response_item', messages.question_reply(qid, 'Deploy now?', 'Yes'))
        entries = conversation.read(reply_row, ctx=_read_ctx(), label='prompt', source='person')
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].body, n.Prompt(
            parts=(n.TextPart(text='Yes'),), source='person', started_turn=True,
            reply_to=qid, question='Deploy now?', answer='Yes',
        ))
        wctx = _write_ctx()
        written = conversation.write(entries[0], ctx=wctx)
        self.assertEqual(messages.question_replies(written[0]['payload']), [{
            'questionItemId': qid, 'question': 'Deploy now?', 'answer': 'Yes',
        }])
        self.assertEqual(written[1]['payload']['item']['type'], 'UserMessage')

        voice_end = _row('realtime_item', {
            'type': 'session_input_saved', 'reason': 'session_end',
            'input': 'finish up', 'input_item_id': 'voice_1', 'observed_at_ms': 1500,
        })
        voice_entries = conversation.read(voice_end, ctx=_read_ctx(), label='meta', source=None)
        self.assertEqual(len(voice_entries), 1)
        self.assertEqual(voice_entries[0].ref, 'voice_1')
        self.assertEqual(voice_entries[0].body.parts, (n.TextPart(text='finish up'),))
        voice_chunk = _row('realtime_item', {**voice_end['payload'], 'reason': 'chunk'})
        self.assertEqual(conversation.read(voice_chunk, ctx=_read_ctx(), label='meta', source=None), ())

    def test_mixed_provenance_user_message_separates_context_from_prompt(self):
        """Per-part provenance labels separate harness context from typed user input inside one user row."""
        payload = messages.message(
            'user',
            [{'type': 'input_text', 'text': '<environment_context><cwd>/work</cwd></environment_context>'},
             {'type': 'input_text', 'text': 'run tests'}],
            annotations=[
                ('environment_context', {'type': 'harness', 'hook': False}),
                ('user.text', {'type': 'user'}),
            ],
        )
        entries = conversation.read(_row('response_item', payload), ctx=_read_ctx(), label='prompt', source='person')
        self.assertEqual(len(entries), 2)
        self.assertIsInstance(entries[0].body, n.SessionContext)
        self.assertEqual(entries[0].body.kind, 'environment')
        self.assertEqual(entries[0].part_index, 0)
        self.assertEqual(entries[1].body, n.Prompt(parts=(n.TextPart(text='run tests'),), source='person', started_turn=True))
        self.assertEqual(entries[1].part_index, 1)


class ConversationAssistantAndThinkingTests(unittest.TestCase):
    def test_assistant_text_phase_annotations_and_media_omission(self):
        """Assistant messages keep valid Codex phases and annotations, emit AgentMessage echo, and drop invalid phase/media."""
        payload = messages.message(
            'assistant',
            [{'type': 'output_text', 'text': 'Working...', 'annotations': [{'type': 'url_citation'}]}],
            item_id='asst_1', phase='partial_answer',
        )
        entries = conversation.read(_row('response_item', payload), ctx=_read_ctx(), label='response', source=None)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].phase, 'partial_answer')
        wctx = _write_ctx()
        written = conversation.write(entries[0], ctx=wctx)
        self.assertEqual(wctx.lost, [])
        self.assertEqual(written[0]['payload']['phase'], 'partial_answer')
        self.assertEqual(written[0]['payload']['content'][0]['annotations'], [{'type': 'url_citation'}])
        self.assertEqual(written[1]['payload']['item']['type'], 'AgentMessage')
        self.assertEqual(written[1]['payload']['item']['phase'], 'partial_answer')

        # Foreign phase + image in assistant text both record loss cleanly.
        foreign = n.Entry(
            body=n.Text(parts=(n.TextPart(text='hi'), n.ImagePart(mime_type='image/png', data=_tiny_png(), path='/work/a.png'))),
            role='assistant', phase='custom_phase',
        )
        fctx = _write_ctx()
        written_foreign = conversation.write(foreign, ctx=fctx)
        self.assertNotIn('phase', written_foreign[0]['payload'])
        self.assertIn('/work/a.png', written_foreign[0]['payload']['content'][1]['text'])
        self.assertEqual(len(fctx.lost), 2)

        # Retained delivered_assistant_message bookkeeping is ignored.
        retained = _row('response_item', payload, metadata={'delivered_assistant_message': 'codex:code-mode-delivery:v1:complete'})
        self.assertEqual(conversation.read(retained, ctx=_read_ctx(), label='response', source=None), ())

    def test_message_writers_never_emit_invalid_opaque_or_encrypted_content_items(self):
        """ResponseItem::Message writers omit opaque/encrypted blocks with loss instead of crashing or emitting invalid variants."""
        rctx = _read_ctx(model='gpt-6.3-astra', account='acct-1', provider='openai')
        raw_asst = _row('response_item', {
            'type': 'message', 'role': 'assistant', 'id': 'asst_op',
            'content': [
                {'type': 'refusal', 'refusal': 'policy'},
                {'type': 'encrypted_content', 'encrypted_content': 'secret-asst'},
                {'type': 'output_text', 'text': 'visible'},
            ],
        })
        entry = conversation.read(raw_asst, ctx=rctx, label='response', source=None)[0]

        # Even with matching provenance, ResponseItem::Message cannot carry encrypted_content or refusal blocks.
        same_ctx = _write_ctx(model='gpt-6.3-astra', account='acct-1', provider='openai')
        same_rows = conversation.write(entry, ctx=same_ctx)
        self.assertEqual(same_rows[0]['payload']['content'], [{'type': 'output_text', 'text': 'visible'}])
        self.assertEqual(same_rows[1]['payload']['item']['content'], [{'type': 'Text', 'text': 'visible'}])
        self.assertNotIn('secret-asst', str(same_rows))
        self.assertEqual(len(same_ctx.lost), 2)

        # Assistant entry with only opaque blocks emits nothing (does not invent assistant text).
        only_opaque = n.Entry(body=n.Text(parts=(entry.body.parts[0], entry.body.parts[1])), role='assistant')
        only_ctx = _write_ctx(model='gpt-6.3-astra', account='acct-1', provider='openai')
        self.assertEqual(conversation.write(only_opaque, ctx=only_ctx), ())
        self.assertEqual(len(only_ctx.lost), 2)

        # Prompt and HarnessNote also never emit encrypted_content inside Message.content.
        for msg_entry in (
            n.Entry(body=n.Prompt(parts=(entry.body.parts[1],), source='person'), role='user'),
            n.Entry(body=n.HarnessNote(content=(entry.body.parts[1],), topic='note'), role='harness'),
        ):
            mctx = _write_ctx(model='gpt-6.3-astra', account='acct-1', provider='openai')
            mrows = conversation.write(msg_entry, ctx=mctx)
            self.assertTrue(all(b['type'] == 'input_text' for b in mrows[0]['payload']['content']))
            self.assertNotIn('secret-asst', str(mrows))
            self.assertEqual(len(mctx.lost), 1)

    def test_thinking_survives_model_switch_with_verified_provenance(self):
        """A model switch must keep encrypted reasoning without letting another harness, account or provider replay it."""
        reasoning_row = _row('response_item', {
            'type': 'reasoning', 'id': 'rs_1',
            'summary': [{'type': 'summary_text', 'text': 'plan step'}],
            'encrypted_content': 'enc-reasoning-blob',
        })
        entries = conversation.read(reasoning_row, ctx=_read_ctx(model='gpt-6.3-astra'), label='response', source=None)
        self.assertEqual(len(entries), 1)
        thinking = entries[0]
        self.assertEqual(thinking.body.text, 'plan step')
        self.assertFalse(thinking.body.redacted)
        self.assertIsNotNone(thinking.body.opaque)

        # Same model, account, provider -> model item + UI Reasoning echo.
        same_ctx = _write_ctx(model='gpt-6.3-astra', account='acct-1', provider='openai')
        same_rows = conversation.write(thinking, ctx=same_ctx)
        self.assertEqual(same_ctx.lost, [])
        self.assertEqual([r['type'] for r in same_rows], ['response_item', 'event_msg'])
        self.assertEqual(same_rows[0]['payload']['encrypted_content'], 'enc-reasoning-blob')
        self.assertEqual(same_rows[1]['payload']['item']['type'], 'Reasoning')

        switched = _write_ctx(model='gpt-6.1-terra')
        switched_rows = conversation.write(thinking, ctx=switched)
        self.assertEqual(switched.lost, [])
        self.assertEqual(switched_rows[0]['type'], 'response_item')
        self.assertEqual(switched_rows[0]['payload']['encrypted_content'], 'enc-reasoning-blob')

        foreign = replace(thinking, body=replace(
            thinking.body, opaque=replace(thinking.body.opaque, harness='claude')))
        for entry, ctx in ((thinking, _write_ctx(provider='another')), (thinking, _write_ctx(account=None)),
                           (thinking, _write_ctx(account='other')), (foreign, _write_ctx())):
            rows = conversation.write(entry, ctx=ctx)
            self.assertEqual([r['type'] for r in rows], ['event_msg'])
            self.assertEqual(rows[0]['payload']['item']['summary_text'], ['plan step'])
            self.assertNotIn('enc-reasoning-blob', str(rows))
            self.assertEqual(len(ctx.lost), 1)

        # Redacted thinking with no readable text -> nothing emitted on mismatch, loss recorded.
        redacted_row = _row('response_item', {
            'type': 'reasoning', 'id': 'rs_2', 'summary': [], 'encrypted_content': 'secret-only',
        })
        redacted = conversation.read(redacted_row, ctx=_read_ctx(), label='response', source=None)[0]
        self.assertTrue(redacted.body.redacted)
        self.assertEqual(conversation.write(redacted, ctx=switched)[0]['payload']['encrypted_content'], 'secret-only')
        other_acct = _write_ctx(model='gpt-6.3-astra', account='acct-other', provider='openai')
        self.assertEqual(conversation.write(redacted, ctx=other_acct), ())
        self.assertEqual(len(other_acct.lost), 1)


class ConversationCommandsContextAndNotesTests(unittest.TestCase):
    def test_user_command_and_user_shell(self):
        """Screen-only commands emit nothing on Codex; expansions become prompts; user_shell round-trips with display echo."""
        noop = n.Entry(body=n.UserCommand(name='/model', args='gpt-6', model_saw=False), role='user')
        self.assertEqual(conversation.write(noop, ctx=_write_ctx()), ())

        expanded = n.Entry(body=n.UserCommand(name='/review', expansion='Review this diff', model_saw=True), role='user')
        exp_rows = conversation.write(expanded, ctx=_write_ctx())
        self.assertEqual(exp_rows[0]['payload']['content'], [{'type': 'input_text', 'text': 'Review this diff'}])
        self.assertEqual(exp_rows[1]['payload']['item']['type'], 'UserMessage')

        shell_row = _row('response_item', fragments.user_shell('pwd', '/work\n', exit_code=0, duration_seconds=0.25))
        entries = conversation.read(shell_row, ctx=_read_ctx(), label='injected', source=None)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].body, n.UserShell(command='pwd', output='/work\n', exit_code=0))
        shell_rows = conversation.write(entries[0], ctx=_write_ctx())
        self.assertEqual(fragments.read_user_shell(shell_rows[0]['payload']), ('pwd', '/work\n', 0, 0.25))
        self.assertEqual(shell_rows[1]['payload']['item']['type'], 'CommandExecution')
        self.assertEqual(shell_rows[1]['payload']['item']['source'], 'user_shell')

    def test_session_context_round_trips_on_codex_and_skips_foreign_context(self):
        """Codex session context and structural rows round-trip; foreign session context is never written into Codex."""
        env_row = _row('response_item', messages.fragment('environment_context', '<environment_context>ok</environment_context>'))
        tools_row = _row('response_item', {'type': 'additional_tools', 'id': 'at_1', 'role': 'developer', 'tools': [{'name': 'x'}]})
        cfg_row = _row('response_item', {'type': 'configuration_update', 'reasoning': {'effort': 'high'}},
                       metadata={'harness_authored_configuration': True})

        for src_row, expected_kind in ((env_row, 'environment'), (tools_row, 'tools'), (cfg_row, 'configuration_update')):
            entries = conversation.read(src_row, ctx=_read_ctx(), label='injected', source=None)
            self.assertEqual(len(entries), 1)
            self.assertIsInstance(entries[0].body, n.SessionContext)
            self.assertEqual(entries[0].body.kind, expected_kind)
            wctx = _write_ctx(account=None)
            written = conversation.write(entries[0], ctx=wctx)
            self.assertEqual(wctx.lost, [])
            self.assertEqual(len(written), 1)
            self.assertEqual(written[0]['payload']['type'], src_row['payload']['type'])
            if 'metadata' in src_row:
                self.assertEqual(written[0]['metadata'], src_row['metadata'])

        foreign_ctx = n.Entry(body=n.SessionContext(kind='instructions', text='CLAUDE.md'), role='harness')
        wctx = _write_ctx()
        self.assertEqual(conversation.write(foreign_ctx, ctx=wctx), ())
        self.assertEqual(wctx.lost, [])

    def test_harness_notes_goal_updates_hooks_and_cross_harness_notes(self):
        """Codex notes and goal updates keep exact native envelopes, and foreign notes become developer messages."""
        goal_row = _row('response_item', fragments.goal_update(objective='ship v1', status='active'))
        goal_entries = conversation.read(goal_row, ctx=_read_ctx(), label='injected', source=None)
        self.assertEqual(len(goal_entries), 1)
        self.assertIsInstance(goal_entries[0].body, n.HarnessNote)
        self.assertEqual((goal_entries[0].body.topic, goal_entries[0].body.event), ('goal', 'goal_set'))
        goal_written = conversation.write(goal_entries[0], ctx=_write_ctx())
        self.assertEqual(fragments.read_goal_update(goal_written[0]['payload']), ('ship v1', 'active', False))

        # All user_goal status/clear operations map to the six schema goal events.
        for payload, expected_event in (
            (fragments.goal_update(objective='é' * 350), 'goal_set'),
            (fragments.goal_update(objective='é' * 350, status='paused'), 'goal_paused'),
            (fragments.goal_update(status='active'), 'goal_continue'),
            (fragments.goal_update(status='complete'), 'goal_met'),
            (fragments.goal_update(status='blocked'), 'goal_paused'),
            (fragments.goal_update(clear=True), 'goal_cleared'),
        ):
            entry = conversation.read(_row('response_item', payload), ctx=_read_ctx(),
                                      label='injected', source=None)[0]
            self.assertEqual((entry.body.topic, entry.body.event), ('goal', expected_event))
            written = conversation.write(entry, ctx=_write_ctx())
            self.assertEqual(written[0]['payload']['content'], payload['content'])
            self.assertEqual(next(messages.annotated_parts(written[0]['payload']))[1],
                             next(messages.annotated_parts(payload))[1])

        # Codex goal.internal_context and legacy <goal_context> templates map cleanly and preserve text.
        for payload, expected_event in (
            (fragments.internal_context('goal', 'Continue working toward the active thread goal.\nDetails.'), 'goal_continue'),
            (fragments.internal_context('goal', 'The active thread goal objective was edited by the user.\nNew.'), 'goal_set'),
            (fragments.internal_context('goal', 'The active thread goal has reached its token budget.\nWrap up.'), 'goal_paused'),
            (fragments.internal_context('goal', 'Unrecognized custom goal reminder.'), None),
            ({'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '<goal_context>\nContinue working toward the active thread goal.\n</goal_context>'}]}, 'goal_continue'),
        ):
            entry = conversation.read(_row('response_item', payload), ctx=_read_ctx(),
                                      label='injected', source=None)[0]
            self.assertEqual((entry.body.topic, entry.body.event), ('goal', expected_event))
            self.assertEqual(entry.body.content[0].text, payload['content'][0]['text'])

        # Cross-harness goal notes preserve factual text as developer messages with all 6 goal events and no side effects.
        for goal_event in n.GOAL_NOTE_EVENTS:
            foreign_goal = n.Entry(
                body=n.HarnessNote(content=(n.TextPart(text=f'Factual {goal_event} note'),),
                                   event=goal_event, topic='goal'),
                role='harness',
            )
            written = conversation.write(foreign_goal, ctx=_write_ctx())
            self.assertEqual(len(written), 1)
            self.assertEqual(written[0]['payload']['role'], 'developer')
            self.assertEqual(written[0]['payload']['content'], [{'type': 'input_text', 'text': f'Factual {goal_event} note'}])
            self.assertEqual(next(messages.annotated_parts(written[0]['payload']))[1], f'harness.{goal_event}')
            reread = conversation.read(_row('response_item', written[0]['payload']), ctx=_read_ctx(),
                                       label='injected', source=None)[0]
            self.assertEqual((reread.body.topic, reread.body.event), ('goal', goal_event))
            self.assertEqual(reread.body.content, (n.TextPart(text=f'Factual {goal_event} note'),))

        # Empty foreign goal note emits factual fallback text rather than dropping the transition.
        empty_goal = n.Entry(body=n.HarnessNote(content=(), event='goal_not_met', topic='goal'), role='harness')
        empty_written = conversation.write(empty_goal, ctx=_write_ctx())
        self.assertEqual(empty_written[0]['payload']['role'], 'developer')
        self.assertTrue(empty_written[0]['payload']['content'][0]['text'])

        hook_row = _row('response_item', messages.fragment('hooks.additional_context', 'hook info', role='developer',
                                                           provenance={'type': 'harness', 'hook': True}))
        hook_entries = conversation.read(hook_row, ctx=_read_ctx(), label='injected', source=None)
        self.assertEqual(hook_entries[0].body.topic, 'hook')
        hook_written = conversation.write(hook_entries[0], ctx=_write_ctx())
        self.assertEqual(hook_written[0]['payload']['role'], 'developer')
        self.assertEqual(next(messages.annotated_parts(hook_written[0]['payload']))[1:],
                         ('hooks.additional_context', {'type': 'harness', 'hook': True}))

        foreign_note = n.Entry(
            body=n.HarnessNote(content=(n.TextPart(text='File changed on disk'),), event='file_changed', topic='files'),
            role='harness',
        )
        foreign_written = conversation.write(foreign_note, ctx=_write_ctx())
        self.assertEqual(len(foreign_written), 1)
        self.assertEqual(foreign_written[0]['payload']['role'], 'developer')
        self.assertEqual(foreign_written[0]['payload']['content'], [{'type': 'input_text', 'text': 'File changed on disk'}])


class ConversationAgentTaskAndScheduleTests(unittest.TestCase):
    def test_agent_metadata_is_never_emitted_twice_and_encrypted_mail_is_isolated(self):
        """Reading metadata returns empty; reading agent_message pulls trigger_turn from previous and isolates ciphertext."""
        meta_row = _row('inter_agent_communication_metadata', {'trigger_turn': True})
        plain_row = _row('response_item', messages.agent_message('/root/worker', '/root', 'status update', kind='MESSAGE'))
        self.assertEqual(conversation.read(meta_row, ctx=_read_ctx(), label='meta', source=None, following=plain_row), ())

        entries = conversation.read(plain_row, ctx=_read_ctx(), label='prompt', source='peer', previous=meta_row)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertIsInstance(entry.body, n.AgentMessage)
        self.assertEqual((entry.body.sender, entry.body.recipient, entry.body.relation, entry.body.started_turn),
                         ('/root/worker', '/root', 'subagent', True))
        written = conversation.write(entry, ctx=_write_ctx())
        self.assertEqual([r['type'] for r in written], ['inter_agent_communication_metadata', 'response_item'])
        self.assertEqual(written[0]['payload'], {'trigger_turn': True})
        self.assertEqual(messages.agent_body(written[1]['payload']),
                         ('MESSAGE', [{'type': 'input_text', 'text': 'status update'}]))

        enc_row = _row('response_item', messages.agent_message('/root', '/root/worker', '', kind='NEW_TASK',
                                                               encrypted_content='sealed-task'))
        enc_entry = conversation.read(enc_row, ctx=_read_ctx(), label='prompt', source='peer', previous=meta_row)[0]
        self.assertEqual(enc_entry.body.content, ())
        self.assertIsNotNone(enc_entry.body.opaque)

        # Matching provenance restores encrypted_content.
        ok_ctx = _write_ctx(account='acct-1', provider='openai')
        ok_rows = conversation.write(enc_entry, ctx=ok_ctx)
        self.assertEqual(ok_ctx.lost, [])
        self.assertEqual(messages.agent_body(ok_rows[1]['payload']),
                         ('NEW_TASK', [{'type': 'encrypted_content', 'encrypted_content': 'sealed-task'}]))

        # Mismatched provenance never leaks ciphertext.
        bad_ctx = _write_ctx(account='acct-2', provider='openai')
        bad_rows = conversation.write(enc_entry, ctx=bad_ctx)
        self.assertNotIn('sealed-task', str(bad_rows))
        self.assertEqual(len(bad_ctx.lost), 1)

        # Legacy outer inter_agent_communication and legacy assistant JSON both read as AgentMessage.
        legacy_outer = _row('inter_agent_communication', {
            'author': '/root', 'recipient': '/root/a', 'other_recipients': [],
            'content': 'hello', 'trigger_turn': False,
        })
        self.assertEqual(conversation.read(legacy_outer, ctx=_read_ctx(), label='mid_turn', source='peer')[0].body.relation,
                         'coordinator')
        legacy_json = json.dumps({'author': '/root/a', 'recipient': '/root/b', 'trigger_turn': False, 'content': 'ping'})
        legacy_asst = _row('response_item', messages.message('assistant', [{'type': 'output_text', 'text': legacy_json}]))
        self.assertEqual(conversation.read(legacy_asst, ctx=_read_ctx(), label='response', source=None)[0].body.relation,
                         'teammate')

    def test_task_notices_map_subagent_answers_and_fallback_to_harness_note(self):
        """Subagent FINAL_ANSWER and V1 notifications round-trip; other task notices become developer harness notes."""
        meta_row = _row('inter_agent_communication_metadata', {'trigger_turn': True})
        final_row = _row('response_item', messages.agent_message('/root/worker', '/root', 'all done', kind='FINAL_ANSWER'))
        entries = conversation.read(final_row, ctx=_read_ctx(), label='prompt', source='peer', previous=meta_row)
        self.assertEqual(len(entries), 1)
        self.assertIsInstance(entries[0].body, n.TaskNotice)
        self.assertEqual((entries[0].body.task_id, entries[0].body.task_kind, entries[0].body.status, entries[0].body.started_turn),
                         ('/root/worker', 'agent', 'completed', True))
        written = conversation.write(entries[0], ctx=_write_ctx())
        self.assertEqual(written[0], {'type': 'inter_agent_communication_metadata', 'payload': {'trigger_turn': True}})
        self.assertEqual(messages.agent_body(written[1]['payload']),
                         ('FINAL_ANSWER', [{'type': 'input_text', 'text': 'all done'}]))

        v1_row = _row('response_item', fragments.subagent_notification('/root/worker', {'errored': 'boom'}))
        v1_entry = conversation.read(v1_row, ctx=_read_ctx(), label='injected', source=None)[0]
        self.assertEqual((v1_entry.body.status, v1_entry.body.content), ('failed', (n.TextPart(text='boom'),)))
        v1_written = conversation.write(v1_entry, ctx=_write_ctx())
        self.assertEqual(fragments.read_subagent_notification(v1_written[0]['payload']),
                         ('/root/worker', {'errored': 'boom'}))

        shell_notice = n.Entry(
            body=n.TaskNotice(task_id='bg_1', task_kind='shell', status='completed', summary='build ok',
                              content=(n.TextPart(text='stdout'),)),
            role='harness',
        )
        shell_rows = conversation.write(shell_notice, ctx=_write_ctx())
        self.assertEqual(len(shell_rows), 1)
        self.assertEqual(shell_rows[0]['payload']['role'], 'developer')
        self.assertIn('build ok', shell_rows[0]['payload']['content'][0]['text'])

    def test_scheduled_prompt_round_trips_heartbeat_and_writes_foreign_as_prompt(self):
        """Codex heartbeats round-trip; scheduled prompts from other harnesses become ordinary user prompts."""
        beat_row = _row('response_item', fragments.heartbeat('auto-1', '2026-12-12T00:00:00Z', 'check status'))
        beat_entry = conversation.read(beat_row, ctx=_read_ctx(), label='prompt', source='schedule')[0]
        self.assertEqual(beat_entry.body, n.ScheduledPrompt(
            prompt='check status', schedule_id='auto-1', fired_at='2026-12-12T00:00:00Z', started_turn=True,
        ))
        beat_written = conversation.write(beat_entry, ctx=_write_ctx())
        self.assertEqual(fragments.read_heartbeat(beat_written[0]['payload']),
                         ('auto-1', '2026-12-12T00:00:00Z', 'check status'))

        foreign_sched = n.Entry(body=n.ScheduledPrompt(prompt='poll CI', schedule_id='cron_1', kind='cron'), role='harness')
        sched_written = conversation.write(foreign_sched, ctx=_write_ctx())
        self.assertEqual(sched_written[0]['payload']['role'], 'user')
        self.assertEqual(sched_written[0]['payload']['content'], [{'type': 'input_text', 'text': 'poll CI'}])
        self.assertEqual(sched_written[1]['payload']['item']['type'], 'UserMessage')

    def test_non_conversational_rows_and_entries_return_empty(self):
        """Turn markers, compactions, tool items and metadata rows return empty without error."""
        ignored_rows = [
            _row('response_item', fragments.turn_aborted(developer=True)),
            _row('response_item', fragments.turn_aborted(developer=False)),
            _row('response_item', fragments.summary_fragment('condensed')),
            _row('compacted', {'message': 'summary'}),
            _row('response_item', {'type': 'compaction', 'encrypted_content': 'x'}),
            _row('response_item', {'type': 'function_call', 'name': 'exec_command', 'arguments': '{}', 'call_id': 'c1'}),
            _row('response_item', {'type': 'function_call_output', 'call_id': 'c1', 'output': 'ok'}),
            _row('event_msg', {'type': 'task_started', 'turn_id': 't1'}),
            _row('turn_context', {'turn_id': 't1'}),
            _row('session_meta', {'id': 's1'}),
            _row('inter_agent_communication_metadata', {'trigger_turn': False}),
        ]
        for row in ignored_rows:
            with self.subTest(row_type=row['type'], payload_type=row['payload'].get('type')):
                self.assertEqual(conversation.read(row, ctx=_read_ctx(), label='injected', source=None), ())

        for body in (
            n.ToolCall(call_id='c1', arguments=n.ShellArgs(command='ls')),
            n.ToolResult(call_id='c1', detail=n.ShellDetail(state='completed')),
            n.Compaction(summary='summary'),
        ):
            with self.subTest(entry_kind=body.entry_kind):
                self.assertEqual(conversation.write(n.Entry(body=body), ctx=_write_ctx()), ())

    def test_foreign_agent_paths_encrypted_final_answer_and_schema_codec_round_trip(self):
        """Foreign agent names map to valid Codex paths, encrypted FINAL_ANSWER isolates ciphertext, and entries survive codec round-trip."""
        foreign_mail = n.Entry(
            body=n.AgentMessage(sender='Researcher 1', recipient='coordinator', relation='subagent',
                                content=(n.TextPart(text='findings'),), started_turn=False),
            role='harness',
        )
        mail_rows = conversation.write(foreign_mail, ctx=_write_ctx())
        self.assertEqual(mail_rows[0]['payload'], {'trigger_turn': False})
        self.assertEqual((mail_rows[1]['payload']['author'], mail_rows[1]['payload']['recipient']),
                         ('/root/researcher_1', '/root'))
        self.assertEqual(messages.agent_body(mail_rows[1]['payload']),
                         ('MESSAGE', [{'type': 'input_text', 'text': 'findings'}]))

        enc_final = _row('response_item', messages.agent_message('/root/worker', '/root', '', kind='FINAL_ANSWER',
                                                                 encrypted_content='sealed-final'))
        final_entry = conversation.read(enc_final, ctx=_read_ctx(), label='prompt', source='peer')[0]
        # Verify codec serialization round-trip of the read Entry.
        self.assertEqual(n.entry_from_data(n.entry_to_data(final_entry)), final_entry)
        mismatch_ctx = _write_ctx(account='acct-other', provider='openai')
        mismatch_rows = conversation.write(final_entry, ctx=mismatch_ctx)
        self.assertNotIn('sealed-final', str(mismatch_rows))
        self.assertEqual(len(mismatch_ctx.lost), 1)
        match_ctx = _write_ctx(account='acct-1', provider='openai')
        match_rows = conversation.write(final_entry, ctx=match_ctx)
        self.assertEqual(match_ctx.lost, [])
        self.assertEqual(messages.agent_body(match_rows[1]['payload']),
                         ('FINAL_ANSWER', [{'type': 'encrypted_content', 'encrypted_content': 'sealed-final'}]))

        # Nonzero UserShell with stderr combines streams, resolves relative working_dir, and marks display failed.
        failed_shell = n.Entry(
            body=n.UserShell(command='make', output='compiling', stderr='error: fail', exit_code=2),
            role='user', working_dir='sub/pkg',
        )
        failed_rows = conversation.write(failed_shell, ctx=_write_ctx())
        self.assertEqual(fragments.read_user_shell(failed_rows[0]['payload']),
                         ('make', 'compiling\nerror: fail', 2, None))
        self.assertEqual(failed_rows[1]['payload']['item']['status'], 'failed')
        self.assertEqual(failed_rows[1]['payload']['item']['exit_code'], 2)
        self.assertEqual(failed_rows[1]['payload']['item']['cwd'], 'file:///work/sub/pkg')

        # Pasted [Image #1] marker inside a person prompt places the image at the pasted position.
        png = _tiny_png()
        pasted = messages.message('user', [
            {'type': 'input_text', 'text': '<image name=[Image #1] path="/work/paste.png">'},
            media.inline_part('image/png', png),
            {'type': 'input_text', 'text': '</image>'},
            {'type': 'input_text', 'text': 'See [Image #1] here'},
        ])
        pasted_entry = conversation.read(_row('response_item', pasted), ctx=_read_ctx(), label='prompt', source='person')[0]
        self.assertEqual(pasted_entry.body.parts, (
            n.TextPart(text='See '),
            n.ImagePart(mime_type='image/png', data=png, path='/work/paste.png', size_bytes=len(png)),
            n.TextPart(text=' here'),
        ))

    def test_multi_part_injected_messages_split_by_per_part_annotation(self):
        """Multi-part injected messages classify each part independently instead of inheriting annotations[0]."""
        # Developer message mixing SessionContext and HarnessNote in both orders.
        dev_ctx_then_hook = messages.message(
            'developer',
            [
                {'type': 'input_text', 'text': '<permissions instructions>read-only</permissions instructions>'},
                {'type': 'input_text', 'text': 'Hook reminder'},
            ],
            annotations=[
                ('permissions.instructions', {'type': 'harness', 'hook': False}),
                ('hooks.additional_context', {'type': 'harness', 'hook': True}),
            ],
        )
        entries = conversation.read(_row('response_item', dev_ctx_then_hook), ctx=_read_ctx(), label='injected', source=None)
        self.assertEqual([(e.kind, e.part_index) for e in entries], [('session_context', 0), ('harness_note', 1)])
        self.assertEqual(entries[0].body.kind, 'permissions')
        self.assertEqual((entries[1].body.event, entries[1].body.topic), ('hook', 'hook'))

        dev_hook_then_ctx = messages.message(
            'developer',
            [
                {'type': 'input_text', 'text': 'Hook reminder'},
                {'type': 'input_text', 'text': '<permissions instructions>read-only</permissions instructions>'},
            ],
            annotations=[
                ('hooks.additional_context', {'type': 'harness', 'hook': True}),
                ('permissions.instructions', {'type': 'harness', 'hook': False}),
            ],
        )
        rev = conversation.read(_row('response_item', dev_hook_then_ctx), ctx=_read_ctx(), label='injected', source=None)
        self.assertEqual([(e.kind, e.part_index) for e in rev], [('harness_note', 0), ('session_context', 1)])
        self.assertEqual((rev[0].body.event, rev[0].body.topic), ('hook', 'hook'))
        self.assertEqual(rev[1].body.kind, 'permissions')

        # Pure non-user role='user' message mixing context and two distinct harness notes.
        mixed_inj = messages.message(
            'user',
            [
                {'type': 'input_text', 'text': '<environment_context><cwd>/work</cwd></environment_context>'},
                {'type': 'input_text', 'text': '<codex_internal_context source="goal">\nContinue working toward the active thread goal.\n</codex_internal_context>'},
                {'type': 'input_text', 'text': '<image_resize_notice>resized</image_resize_notice>'},
            ],
            annotations=[
                ('environment_context', {'type': 'harness', 'hook': False}),
                ('goal.internal_context', {'type': 'harness', 'hook': False}),
                ('images.resize_notice', {'type': 'harness', 'hook': False}),
            ],
        )
        split = conversation.read(_row('response_item', mixed_inj), ctx=_read_ctx(), label='injected', source=None)
        self.assertEqual([(e.kind, e.part_index) for e in split],
                         [('session_context', 0), ('harness_note', 1), ('harness_note', 2)])
        self.assertEqual(split[0].body.kind, 'environment')
        self.assertEqual((split[1].body.event, split[1].body.topic), ('goal_continue', 'goal'))
        self.assertEqual((split[2].body.event, split[2].body.topic), ('image_resized', 'media'))

        # Mixed user + injected message splits distinct injected parts before the user prompt.
        mixed_user = messages.message(
            'user',
            [
                {'type': 'input_text', 'text': '<environment_context><cwd>/work</cwd></environment_context>'},
                {'type': 'input_text', 'text': 'Hook note before prompt'},
                {'type': 'input_text', 'text': 'real user prompt'},
            ],
            annotations=[
                ('environment_context', {'type': 'harness', 'hook': False}),
                ('hooks.additional_context', {'type': 'harness', 'hook': True}),
                ('user.text', {'type': 'user'}),
            ],
        )
        user_entries = conversation.read(_row('response_item', mixed_user), ctx=_read_ctx(), label='prompt', source='person')
        self.assertEqual([(e.kind, e.part_index) for e in user_entries],
                         [('session_context', 0), ('harness_note', 1), ('prompt', 2)])
        self.assertEqual(user_entries[1].body.topic, 'hook')
        self.assertEqual(user_entries[2].body.parts[0].text, 'real user prompt')

        # Homogeneous multi-part harness note stays one entry with part_index=None.
        png = _tiny_png()
        same_note = messages.message(
            'developer',
            [
                {'type': 'input_text', 'text': 'Hook part 1'},
                media.inline_part('image/png', png),
            ],
            annotations=[
                ('hooks.additional_context', {'type': 'harness', 'hook': True}),
                ('unknown', {'type': 'unknown'}),
            ],
        )
        grouped = conversation.read(_row('response_item', same_note), ctx=_read_ctx(), label='injected', source=None)
        self.assertEqual(len(grouped), 1)
        self.assertEqual((grouped[0].kind, grouped[0].part_index), ('harness_note', None))
        self.assertEqual(len(grouped[0].body.content), 2)
