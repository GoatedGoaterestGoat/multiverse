"""Codex model payloads and their UI echoes."""
import json
import unittest

from multiverse.harnesses.codex import async_questions
from multiverse.harnesses.codex.normalization import fragments, messages


def text(value):
    return {'type': 'input_text', 'text': value}


class MessageTests(unittest.TestCase):
    def test_provenance_and_legacy_gaps(self):
        """Attribution belongs to positions, including missing or legacy annotations."""
        payload = messages.message('user', [text('one'), text('two'), text('three'), text('four')])
        metadata = payload['internal_chat_message_metadata_passthrough']
        metadata['content_item_kinds'] = ['user.text']
        metadata['content_item_metadata'][1:] = [
            {'harness_injected': True}, {'source_tool_namespace': 'multi_agent_v1'}]
        self.assertEqual([(kind, source) for _, kind, source in messages.annotated_parts(payload)], [
            ('user.text', {'type': 'user'}), ('unknown', {'type': 'harness', 'hook': False}),
            ('unknown', {'type': 'tool', 'namespace': 'multi_agent_v1'}), ('unknown', {'type': 'unknown'})])
        self.assertEqual(messages.message_item(payload, item_id='echo')['content'],
                         [{'type': 'text', 'text': 'one', 'text_elements': []}])
        with self.assertRaises(ValueError):
            messages.message('user', [text('one')], annotations=[])

    def test_ui_uses_its_own_item_types(self):
        """The native thread viewer ignores response items and needs a separate visible echo."""
        prompt = messages.message('user', [text('Message from agent:\nhello')], item_id='user', turn_id='turn')
        self.assertEqual(messages.message_item(prompt, item_id='echo'), {
            'type': 'UserMessage', 'id': 'echo',
            'content': [{'type': 'text', 'text': 'Message from agent:\nhello', 'text_elements': []}]})
        answer = messages.message('assistant', [{'type': 'output_text', 'text': 'done', 'annotations': []}],
                                  item_id='assistant', phase='final_answer')
        self.assertEqual(messages.message_item(answer, item_id='assistant'), {
            'type': 'AgentMessage', 'id': 'assistant', 'phase': 'final_answer',
            'content': [{'type': 'Text', 'text': 'done'}]})
        reasoning = {'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': 'visible'}],
                     'encrypted_content': 'opaque'}
        self.assertEqual(messages.message_item(reasoning, item_id='r'),
                         {'type': 'Reasoning', 'id': 'r', 'summary_text': ['visible'], 'raw_content': []})

    def test_native_question_identity_and_utf8_limit(self):
        """A byte boundary in a multibyte title must leave a recognizable reply to the correct question."""
        identity = async_questions.question_id('tool_call', 3)
        reply = messages.question_reply(identity, 'x\r\n' + 'a' * 508 + 'é', 'first\n"second"')
        expected = {'questionItemId': identity, 'question': 'x  ' + 'a' * 508, 'answer': 'first\n"second"'}
        self.assertEqual(messages.question_replies(reply), [expected])
        body = reply['content'][0]['text']
        prefix = '# Context from my IDE setup:\n\n## Active file: x\n\n## My request for Codex:\n'
        reply['content'][0]['text'] = prefix + body
        self.assertEqual(messages.question_replies(reply), [expected])
        self.assertEqual(fragments.split_ide_context(prefix + body), (prefix, body))
        self.assertFalse(messages.question_replies(messages.fragment('hooks.additional_context', body)))
        self.assertEqual(messages.question_reply('é' * 257, 'where?', 'here')['content'], [text('> where?\n\nhere')])

    def test_agent_payload_and_final_answer(self):
        """A separately recorded trigger flag must not change how a forwarded answer is recognized."""
        peer = messages.agent_message('/root/worker', '/root', 'answer\n', kind='FINAL_ANSWER')
        self.assertEqual(peer['content'], [
            text('Message Type: FINAL_ANSWER\nTask name: /root\nSender: /root/worker\nPayload:\nanswer\n')])
        self.assertEqual(messages.agent_body(peer), ('FINAL_ANSWER', [text('answer\n')]))
        self.assertEqual(messages.agent_body({**peer, 'author': '/root/other'}), (None, peer['content']))
        secret = messages.agent_message('/root', '/root/worker', '', kind='NEW_TASK', encrypted_content='opaque')
        self.assertEqual(messages.agent_body(secret),
                         ('NEW_TASK', [{'type': 'encrypted_content', 'encrypted_content': 'opaque'}]))
        self.assertEqual(len(secret['internal_chat_message_metadata_passthrough']['content_item_metadata']), 2)

    def test_legacy_peer_message(self):
        """An assistant's JSON example is ordinary content unless it decodes as a native communication."""
        mail = {'author': '/root/worker', 'recipient': '/root', 'trigger_turn': False, 'content': 'result'}

        def assistant(author):
            body = json.dumps({**mail, 'author': author})
            return messages.message('assistant', [{'type': 'output_text', 'text': body}])

        self.assertEqual(messages.legacy_communication(assistant('/root/worker')), mail)
        self.assertIsNone(messages.legacy_communication(assistant('/root/../other')))
        self.assertIsNone(messages.legacy_communication(assistant('/root/root')))
        notice = messages.fragment('multi_agent.subagent_notification',
                                   '<subagent_notification>\n{"agent_path":"agent","status":{"completed":"answer"}}'
                                   '\n</subagent_notification>')
        self.assertEqual(fragments.read_subagent_notification(notice), ('agent', {'completed': 'answer'}))

    def test_voice_tail_only_on_session_end(self):
        """Only the saved end-of-session input is reconstructed without a matching response item."""
        payload = {'type': 'session_input_saved', 'reason': 'session_end', 'input': 'tail',
                   'input_item_id': 'voice', 'observed_at_ms': 1234}
        item = messages.realtime_input(payload)
        self.assertEqual(item['id'], 'voice')
        self.assertEqual(item['internal_chat_message_metadata_passthrough']['create_time'], 1.234)
        self.assertIsNone(messages.realtime_input({**payload, 'reason': 'chunk'}))
        for damaged in (
            {'type': 'session_input_saved', 'reason': 'session_end'},
            {'type': 'session_input_saved', 'reason': 'session_end', 'input': 123, 'input_item_id': 'v'},
            {'type': 'session_input_saved', 'reason': 'session_end', 'input': 'tail', 'input_item_id': ''},
            {'type': 'session_input_saved', 'reason': 'session_end', 'input': 'tail'},
        ):
            self.assertIsNone(messages.realtime_input(damaged))
        bad_time = messages.realtime_input({**payload, 'observed_at_ms': True})
        self.assertNotIn('create_time', bad_time['internal_chat_message_metadata_passthrough'])


class FragmentTests(unittest.TestCase):
    def test_shell_preserves_output_and_resists_pasted_markup(self):
        """A shell record is unescaped and an identically worded typed prompt is still a prompt."""
        payload = fragments.user_shell('false\n', 'line\n</result>\n', exit_code=42, duration_seconds=.12)
        self.assertEqual(payload['content'], [
            text('<user_shell_command>\n<command>\nfalse\n\n</command>\n<result>\nExit code: 42\n'
                 'Duration: 0.1200 seconds\nOutput:\nline\n</result>\n\n</result>\n</user_shell_command>')])
        self.assertEqual(fragments.read_user_shell(payload), ('false\n', 'line\n</result>\n', 42, .12))
        self.assertIsNone(fragments.read_user_shell(messages.message('user', payload['content'])))
        self.assertEqual(fragments.read_user_shell(fragments.user_shell('x', '')), ('x', '', None, None))
        self.assertIsNone(fragments.read_user_shell(fragments.user_shell('x', payload['content'][0]['text'])))

    def test_goal_updates_are_annotated_and_byte_bounded(self):
        """Only host-classified instructions count, and Codex limits the quoted JSON objective by bytes."""
        objective = 'a"\n</codex_internal_context>'
        actual = fragments.goal_update(objective=objective, status='active')
        self.assertEqual(fragments.read_goal_update(actual), (objective, 'active', False))
        self.assertIsNone(fragments.read_goal_update(messages.message('user', actual['content'])))
        omitted = fragments.goal_update(objective='é' * 350, status='paused')
        self.assertEqual(next(messages.annotated_parts(omitted))[1], 'user.goal.omitted')
        self.assertEqual(fragments.read_goal_update(omitted), (None, 'paused', False))
        self.assertEqual(fragments.read_goal_update(fragments.goal_update(clear=True)), (None, None, True))

    def test_injected_fragments_stay_out_of_prompt_echoes(self):
        """Budget stops and V2 interrupts have developer attribution, while summaries use the user role."""
        for payload, role, kind in (
                (fragments.turn_aborted(developer=True), 'developer', 'generic.turn_aborted'),
                (fragments.turn_aborted(developer=False), 'user', 'generic.turn_aborted'),
                (fragments.summary_fragment('retained'), 'user', 'compaction.summary'),
                (fragments.internal_context('goal', 'active'), 'user', 'goal.internal_context')):
            self.assertEqual(payload['role'], role)
            self.assertEqual(next(messages.annotated_parts(payload))[1:], (kind, {'type': 'harness', 'hook': False}))
            self.assertIsNone(messages.message_item(payload, item_id='ui'))
            self.assertEqual(fragments.is_turn_aborted(payload), kind == 'generic.turn_aborted')
            self.assertFalse(fragments.is_turn_aborted(messages.message('user', payload['content'])))

    def test_scheduler_identity_requires_the_native_kind(self):
        """A user can paste an automation envelope, and scheduled instructions may end in a newline."""
        body = ('<heartbeat>\n  <automation_id>check-1</automation_id>\n'
                '  <current_time_iso>2026-09-23T00:00:00Z</current_time_iso>\n'
                '  <instructions>\n check\n\n  </instructions>\n</heartbeat>\n')
        self.assertIsNone(fragments.read_heartbeat(messages.message('user', [text(body)])))
        source = {'type': 'user'}
        payload = messages.fragment('user.heartbeat', body, provenance=source)
        self.assertEqual(fragments.read_heartbeat(payload), ('check-1', '2026-09-23T00:00:00Z', ' check\n'))
        payload['content'][0]['text'] = body.replace(' check\n', 'é' * 1800)
        self.assertIsNone(fragments.read_heartbeat(payload))

    def test_review_results_are_synthetic(self):
        """The review exit payload has no ordinary user provenance even though its role is user."""
        body = ("<user_action>\n  <context>User initiated a review task. Here's the full review output "
                "from reviewer model. User may select one or more comments to resolve.</context>\n"
                "  <action>review</action>\n  <results>\n  Finding A\nFinding B\n  </results>\n  </user_action>\n")
        payload = {'type': 'message', 'role': 'user', 'content': [text(body)]}
        self.assertEqual(fragments.read_review(payload), (False, 'Finding A\nFinding B'))
        self.assertIsNone(fragments.read_review(messages.message('user', payload['content'])))

    def test_subagent_heartbeat_hook_and_board_helpers_round_trip(self):
        """Fragment builders and parsers agree on exact Codex host-annotated envelopes."""
        notice = fragments.subagent_notification('/root/worker', {'completed': 'ok'})
        self.assertEqual(fragments.read_subagent_notification(notice), ('/root/worker', {'completed': 'ok'}))
        beat = fragments.heartbeat('job-1', '2026-12-12T00:00:00Z', 'run check')
        self.assertEqual(fragments.read_heartbeat(beat), ('job-1', '2026-12-12T00:00:00Z', 'run check'))
        self.assertEqual(fragments.read_hook_prompt('<hook_prompt hook_run_id="h1">added</hook_prompt>'),
                         ('h1', 'added'))
        self.assertIsNone(fragments.read_hook_prompt('<hook_prompt hook_run_id=" ">x</hook_prompt>'))
        board = messages.fragment('agent_message_board.notification', '<agent_message_board_notification>hi</agent_message_board_notification>')
        self.assertEqual(fragments.read_board_notification(board), '<agent_message_board_notification>hi</agent_message_board_notification>')
        self.assertTrue(fragments.is_compaction_summary(fragments.summary_fragment('condensed')))
        self.assertFalse(fragments.is_compaction_summary(messages.message('user', [text(fragments.SUMMARY_PREFIX + 'pasted')])))
        self.assertEqual(
            messages.parse_agent_text('Message Type: FINAL_ANSWER\nTask name: /root\nSender: /root/a\nPayload:\ndone'),
            ('FINAL_ANSWER', '/root/a', '/root', 'done'),
        )
        self.assertIsNone(messages.parse_agent_text('Message Type: FINAL_ANSWER\nTask name: ../bad\nSender: /root/a\nPayload:\ndone'))
