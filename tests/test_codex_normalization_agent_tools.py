"""Codex user, checklist, goal, clock, subagent and memory tool normalization."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex import async_questions
from multiverse.harnesses.codex.normalization import agent_tools, calls, display, media, messages, subagent_tools, target
from multiverse.harnesses.codex.normalization.context import Context


def _read_ctx(**kwargs):
    defaults = dict(cwd='/work', model='gpt-6.1-terra', provider='openai', account='acct-a')
    defaults.update(kwargs)
    return Context(**defaults)


def _write_ctx(*, target_overrides=None, **kwargs):
    dest = target.resolve(model='gpt-6.1-terra', settings={})
    if target_overrides:
        dest = replace(dest, **target_overrides)
    defaults = dict(cwd='/work', model=dest.model, provider='openai', account='acct-a', target=dest)
    defaults.update(kwargs)
    return Context(**defaults)


def _fn_output(call_id, body):
    return {'type': 'function_call_output', 'call_id': call_id, 'output': body}


class UserToolsTest(unittest.TestCase):
    def test_ask_question_round_trip_notes_skipped_and_foreign_losses(self):
        """Notes, skipped answers and multi-select joining must survive Codex question conversion."""
        call = calls.tool_call('request_user_input', {
            'questions': [
                {'id': 'mode', 'header': 'Mode', 'question': 'Pick one?', 'isSecret': False,
                 'options': [{'label': 'Fast', 'description': 'Quick path'}]},
                {'id': 'extra', 'header': 'Extra', 'question': 'Anything else?',
                 'options': [{'label': 'None', 'description': 'Skip'}]},
            ],
        }, 'call_q1', namespace='message_user')
        out = _fn_output('call_q1', json.dumps({
            'answers': {
                'mode': {'answers': ['Fast', 'user_note: keep it simple']},
                'extra': {'answers': []},
            },
        }))
        action = agent_tools.read(call, out, None, ctx=_read_ctx())
        self.assertEqual(action.call.tool, 'ask_question')
        self.assertEqual(action.call.arguments.questions[0].is_secret, False)
        self.assertEqual(action.result.detail.outcome, 'answered')
        self.assertEqual(action.result.detail.answers[0],
                         n.QuestionAnswer(question_index=0, question_id='mode',
                                          selected=('Fast',), note='keep it simple'))
        self.assertEqual(action.result.detail.answers[1],
                         n.QuestionAnswer(question_index=1, question_id='extra', skipped=True))

        wctx = _write_ctx()
        (native,) = agent_tools.write(replace(action.call, call_id='new_q1'), action.result, ctx=wctx)
        self.assertEqual(native.call['namespace'], 'message_user')
        self.assertEqual(native.call['call_id'], 'new_q1')
        self.assertEqual(json.loads(native.output), json.loads(out['output']))
        self.assertEqual(wctx.lost, [])

        foreign_call = n.ToolCall(
            call_id='fc1',
            arguments=n.AskQuestionArgs(questions=(
                n.QuestionItem(
                    question='Choose flags',
                    options=(n.QuestionOption(label='A', description='First', preview='a-prev'),
                             n.QuestionOption(label='B')),
                    multi_select=True,
                ),
            )),
        )
        foreign_res = n.ToolResult(
            call_id='fc1',
            detail=n.AskQuestionDetail(
                outcome='answered',
                answers=(n.QuestionAnswer(question_index=0, selected=('A', 'B'), free_text='also C'),),
            ),
        )
        fctx = _write_ctx()
        (fnative,) = agent_tools.write(foreign_call, foreign_res, ctx=fctx)
        self.assertEqual(json.loads(fnative.output),
                         {'answers': {'q1': {'answers': ['A, B', 'user_note: also C']}}})
        self.assertTrue(any('multi_select' in msg for msg in fctx.lost))
        self.assertTrue(any('preview' in msg for msg in fctx.lost))

    def test_questions_keep_partial_answers(self):
        """Follow-up and timeout replies must stay distinct from a final answer, including when content is empty."""
        call = n.ToolCall(call_id='q', arguments=n.AskQuestionArgs(
            questions=(n.QuestionItem(question='Which?', id='choice'),)))
        answers = (n.QuestionAnswer(question_id='choice', selected=('A',), free_text='later', note='tentative'),)
        for outcome in ('follow_up', 'timeout'):
            detail = n.AskQuestionDetail(outcome=outcome, answers=answers,
                                         afk_timeout_ms=5000 if outcome == 'timeout' else None)
            for content in ((), (n.TextPart(text='request_user_input extra context'),)):
                with self.subTest(outcome=outcome, content=bool(content)):
                    partial = replace(detail, free_response='please ask again') if content else detail
                    result = n.ToolResult(call_id='q', detail=partial, content=content)
                    (native,) = agent_tools.write(call, result, ctx=_write_ctx())
                    explanation, record = native.output.rsplit('\n', 1)
                    self.assertTrue(explanation)
                    if content:
                        self.assertIn(content[0].text, explanation)
                    self.assertEqual(json.loads(record), n.to_data(partial))
                    read = agent_tools.read(native.call, _fn_output('q', native.output), None, ctx=_read_ctx())
                    self.assertEqual(read.result.detail.outcome, 'raw')
                    self.assertEqual(read.result.content, (n.TextPart(text=native.output),))

    def test_async_question_and_message_user_follow_target_namespace_and_display(self):
        """Async user tools switch namespaces by model catalog and project async AgentMessage display items."""
        q_call = calls.tool_call('request_user_input_async', {
            'questions': [{'title': 'Ship now?', 'options': ['Yes', 'Wait']}, {'title': 'Notes?'}],
        }, 'call_aq', namespace='message_user')
        action = agent_tools.read(q_call, _fn_output('call_aq', '{"accepted":true}'), None, ctx=_read_ctx())
        self.assertEqual(action.call.tool, 'ask_question_async')
        self.assertEqual(action.result.detail.outcome, 'accepted')

        for async_ns in (None, 'message_user'):
            wctx = _write_ctx(target_overrides={'async_namespace': async_ns})
            (native,) = agent_tools.write(replace(action.call, call_id='remapped_aq'), action.result, ctx=wctx)
            self.assertEqual(native.call.get('namespace'), async_ns)
            self.assertEqual(native.output, '{"accepted":true}')
            self.assertEqual(native.item['type'], 'AgentMessage')
            self.assertEqual(native.item['id'], 'remapped_aq')
            self.assertEqual(native.item['delivery'], 'async')
            self.assertEqual(native.item['questions'][0], {'title': 'Ship now?', 'options': ['Yes', 'Wait']})
            self.assertEqual(native.item['questions'][1], {'title': 'Notes?', 'options': None})

            standalone = agent_tools.read(None, None, native.item, ctx=_read_ctx())
            self.assertEqual(standalone.call.call_id, 'remapped_aq')
            self.assertEqual(standalone.call.arguments, action.call.arguments)
            self.assertEqual(standalone.result.detail.outcome, 'accepted')

            # Async question display ID aligns with native async_questions.question_id / messages.question_reply.
            qid = async_questions.question_id(native.item['id'], 0)
            reply_msg = messages.question_reply(qid, 'Ship now?', 'Yes')
            self.assertEqual(messages.question_replies(reply_msg),
                             [{'answer': 'Yes', 'question': 'Ship now?', 'questionItemId': qid}])

        m_call = calls.tool_call('send_message_to_user_async', {'message': 'Build ready'}, 'call_mu')
        m_action = agent_tools.read(m_call, _fn_output('call_mu', '{"accepted":true}'), None, ctx=_read_ctx())
        self.assertEqual(m_action.call.tool, 'message_user')
        self.assertEqual(m_action.result.detail.outcome, 'delivered')

        wctx = _write_ctx(target_overrides={'async_namespace': 'message_user'})
        m_res = n.ToolResult(call_id='m2', detail=n.MessageUserDetail(outcome='delivered', sent_at='2026-01-01T00:00:00Z'))
        (mnative,) = agent_tools.write(replace(m_action.call, call_id='m2'), m_res, ctx=wctx)
        self.assertEqual(mnative.call['namespace'], 'message_user')
        self.assertEqual(mnative.item['delivery'], 'async')
        self.assertNotIn('questions', mnative.item)
        self.assertTrue(any('sent_at' in msg for msg in wctx.lost))
        standalone_msg = agent_tools.read(None, None, mnative.item, ctx=_read_ctx())
        self.assertEqual(standalone_msg.call.arguments, n.MessageUserArgs(message='Build ready'))

        notify = n.ToolCall(call_id='n1', arguments=n.NotifyUserArgs(message='ping'))
        self.assertIsNone(agent_tools.write(notify, None, ctx=_write_ctx()))

    def test_unanswered_error_and_raw_preservation(self):
        """Missing output leaves result None, known errors map to error, and unknown text stays raw."""
        call = calls.tool_call('request_user_input', {
            'questions': [{'id': 'q1', 'header': 'Q1', 'question': 'Ok?',
                           'options': [{'label': 'Yes', 'description': 'Proceed'}]}],
        }, 'c1')
        unanswered = agent_tools.read(call, None, None, ctx=_read_ctx())
        self.assertIsNone(unanswered.result)
        self.assertFalse(unanswered.call.unanswered)

        err = agent_tools.read(call, _fn_output('c1', 'request_user_input is unavailable in Default mode'),
                               None, ctx=_read_ctx())
        self.assertEqual(err.result.detail.outcome, 'error')
        raw = agent_tools.read(call, _fn_output('c1', 'unexpected text'), None, ctx=_read_ctx())
        self.assertEqual(raw.result.detail.outcome, 'raw')
        self.assertEqual(raw.result.content, (n.TextPart(text='unexpected text'),))


class ChecklistGoalClockTest(unittest.TestCase):
    def test_update_checklist_nested_result_and_status_mapping(self):
        """Codex update_plan returns text directly, an empty object in JS, and maps skipped/failed with loss."""
        call = calls.tool_call('update_plan', {
            'explanation': 'Progress',
            'plan': [{'step': 'Read', 'status': 'completed'}, {'step': 'Write', 'status': 'in_progress'}],
        }, 'p1')
        action = agent_tools.read(call, _fn_output('p1', 'Plan updated'), None, ctx=_read_ctx())
        self.assertEqual(action.call.tool, 'update_checklist')
        self.assertEqual(action.call.arguments.explanation, 'Progress')
        self.assertEqual(action.result.detail.outcome, 'ok')

        wctx = _write_ctx()
        (native,) = agent_tools.write(action.call, action.result, ctx=wctx)
        self.assertEqual(native.output, 'Plan updated')
        self.assertEqual(native.nested, {})
        self.assertEqual(wctx.lost, [])

        foreign = n.ToolCall(
            call_id='p2',
            arguments=n.UpdateChecklistArgs(items=(
                n.ChecklistItem(title='Lint', status='skipped', active_form='Linting'),
                n.ChecklistItem(title='Deploy', status='failed'),
            )),
        )
        fctx = _write_ctx()
        (fnative,) = agent_tools.write(foreign, n.ToolResult(call_id='p2', detail=n.UpdateChecklistDetail(outcome='ok')),
                                       ctx=fctx)
        self.assertEqual(json.loads(fnative.call['arguments'])['plan'], [
            {'step': '[skipped] Lint', 'status': 'completed'},
            {'step': '[failed] Deploy', 'status': 'pending'},
        ])
        self.assertEqual(len(fctx.lost), 2)

        self.assertIsNone(agent_tools.write(n.ToolCall(call_id='tb', arguments=n.TaskBoardArgs(action='list')),
                                            None, ctx=_write_ctx()))
        self.assertIsNone(agent_tools.write(n.ToolCall(call_id='pm', arguments=n.PlanModeArgs(action='enter')),
                                            None, ctx=_write_ctx()))

    def test_goals_round_trip_no_goal_and_refused(self):
        """Goal tools preserve camelCase payloads, timestamps, nested JSON and no_goal/refused outcomes."""
        goal_json = {
            'threadId': '11111111-1111-4111-8111-111111111111',
            'objective': 'Ship release',
            'status': 'active',
            'tokenBudget': 50000,
            'tokensUsed': 1200,
            'timeUsedSeconds': 42,
            'createdAt': 1700000000,
            'updatedAt': 1700000042,
        }
        create_call = calls.tool_call('create_goal', {'objective': 'Ship release', 'token_budget': 50000},
                                      'g1', namespace='goals')
        create_out = _fn_output('g1', json.dumps({
            'goal': goal_json, 'remainingTokens': 48800, 'completionBudgetReport': None,
        }))
        created = agent_tools.read(create_call, create_out, None, ctx=_read_ctx())
        self.assertEqual(created.call.tool, 'set_goal')
        self.assertEqual(created.result.detail.outcome, 'set')
        self.assertEqual(created.result.detail.goal.created_at, '2023-11-14T22:13:20Z')
        self.assertEqual(created.result.detail.remaining_tokens, 48800)

        wctx = _write_ctx(thread_id='11111111-1111-4111-8111-111111111111')
        (gnative,) = agent_tools.write(created.call, created.result, ctx=wctx)
        self.assertEqual(gnative.call['namespace'], 'goals')
        self.assertEqual(gnative.nested['goal'], goal_json)
        self.assertEqual(json.loads(gnative.output), gnative.nested)

        refused = agent_tools.read(
            create_call,
            _fn_output('g1', 'cannot create a new goal because this thread has an unfinished goal; complete the existing goal first'),
            None, ctx=_read_ctx(),
        )
        self.assertEqual(refused.result.detail.outcome, 'refused')

        get_call = calls.tool_call('get_goal', {}, 'g2')
        got_empty = agent_tools.read(get_call, _fn_output('g2', '{"goal":null,"remainingTokens":null,"completionBudgetReport":null}'),
                                     None, ctx=_read_ctx())
        self.assertEqual(got_empty.result.detail, n.GetGoalDetail(outcome='ok', goal=None))

        upd_call = calls.tool_call('update_goal', {'status': 'complete'}, 'g3', namespace='goals')
        upd_none = agent_tools.read(upd_call, _fn_output('g3', 'cannot update goal because this thread has no goal'),
                                    None, ctx=_read_ctx())
        self.assertEqual(upd_none.result.detail.outcome, 'no_goal')
        upd_ok = agent_tools.read(
            upd_call,
            _fn_output('g3', json.dumps({
                'goal': {**goal_json, 'status': 'complete'},
                'remainingTokens': 48800,
                'completionBudgetReport': 'Goal achieved.',
            })),
            None, ctx=_read_ctx(),
        )
        self.assertEqual(upd_ok.result.detail.completion_report, 'Goal achieved.')

        fctx = _write_ctx()
        agent_tools.write(
            n.ToolCall(call_id='g4', arguments=n.UpdateGoalArgs(status='paused', reason='user asked')),
            n.ToolResult(call_id='g4', detail=n.UpdateGoalDetail(outcome='no_goal')),
            ctx=fctx,
        )
        self.assertTrue(any('reason' in msg for msg in fctx.lost))

    def test_bare_clock_time_recovers_utc_suffix(self):
        """A missing or doubled UTC suffix prevents a clock result from being recognized on replay."""
        stamp = '2026-12-12 23:45:00 UTC'
        call = n.ToolCall(call_id='t', arguments=n.CurrentTimeArgs())
        for value in (stamp[:-4], stamp, '2026-12-12T23:45:00Z', '2026-12-13T01:45:00+02:00'):
            with self.subTest(value=value):
                result = n.ToolResult(call_id='t', detail=n.CurrentTimeDetail(outcome='ok', time=value))
                (native,) = agent_tools.write(call, result, ctx=_write_ctx())
                self.assertEqual(native.output, f'It is {stamp}.')
                self.assertEqual(native.nested, {'current_time': stamp})
                for text in (native.output, json.dumps({'current_time': value})):
                    read = agent_tools.read(native.call, _fn_output('t', text), None, ctx=_read_ctx())
                    self.assertEqual(read.result.detail, n.CurrentTimeDetail(outcome='ok', time=stamp))

    def test_clock_sleep_and_curr_time(self):
        """Sleep emits its Extension display item and curr_time separates text output from JS JSON."""
        sleep_call = calls.tool_call('sleep', {'duration_ms': 2500}, 's1', namespace='clock')
        interrupted = agent_tools.read(
            sleep_call, _fn_output('s1', 'Wall time: 0.7500 seconds\nSleep interrupted by new input.'),
            None, ctx=_read_ctx(),
        )
        self.assertEqual(interrupted.call.arguments, n.PauseArgs(duration_ms=2500))
        self.assertEqual(interrupted.result.detail, n.PauseDetail(outcome='interrupted', duration_ms=750))

        (snative,) = agent_tools.write(interrupted.call, interrupted.result, ctx=_write_ctx())
        self.assertEqual(snative.output, 'Wall time: 0.7500 seconds\nSleep interrupted by new input.')
        self.assertEqual(snative.item, display.sleep('s1', 2500))

        standalone = agent_tools.read(None, None, snative.item, ctx=_read_ctx())
        self.assertEqual(standalone.call.arguments, n.PauseArgs(duration_ms=2500))
        self.assertEqual(standalone.result.detail, n.PauseDetail(outcome='completed', duration_ms=None))

        time_call = calls.tool_call('curr_time', {}, 't1', namespace='clock')
        t_action = agent_tools.read(
            time_call,
            _fn_output('t1', [{'type': 'input_text', 'text': 'It is 2026-12-12 23:45:00 UTC.'}]),
            None, ctx=_read_ctx(),
        )
        self.assertEqual(t_action.result.detail, n.CurrentTimeDetail(outcome='ok', time='2026-12-12 23:45:00 UTC'))
        (tnative,) = agent_tools.write(t_action.call, t_action.result, ctx=_write_ctx())
        self.assertEqual(tnative.output, 'It is 2026-12-12 23:45:00 UTC.')
        self.assertEqual(tnative.nested, {'current_time': '2026-12-12 23:45:00 UTC'})


class SubagentToolsTest(unittest.TestCase):
    def test_encrypted_v2_spawn_and_message_never_leak_and_require_matching_provenance(self):
        """Encrypted agent prompts/messages stay opaque, exclude call_id, and never leak ciphertext."""
        child_uuid = '22222222-2222-4222-8222-222222222222'
        raw_args = '{"task_name":"worker","message":"CIPHER-SECRET-123","fork_turns":"none"}'
        enc_call = {
            'type': 'function_call', 'name': 'spawn_agent', 'namespace': 'collaboration',
            'call_id': 'old-call-id', 'arguments': raw_args,
            'encrypted_function_args': ['message'], 'encrypted_content': 'enc-replay-token',
        }
        activity = display.subagent_activity('old-call-id', 'started', child_uuid, '/root/worker', model='gpt-6.1-terra')
        action = agent_tools.read(
            enc_call, _fn_output('old-call-id', '{"task_name":"/root/worker","nickname":"Ada"}'),
            activity, ctx=_read_ctx(),
        )
        self.assertEqual(action.call.tool, 'spawn_agent')
        self.assertIsNone(action.call.arguments.prompt)
        self.assertEqual(action.call.arguments.name, 'worker')
        self.assertIs(action.call.arguments.fork_context, False)
        self.assertIsNotNone(action.call.arguments.prompt_opaque)
        self.assertNotIn(b'old-call-id', action.call.arguments.prompt_opaque.data)
        self.assertEqual(action.result.detail.agents[0],
                         n.SpawnedAgent(agent_id=child_uuid, name='/root/worker', nickname='Ada'))

        # Matching account + provider restores the exact encrypted call with remapped call_id.
        ok_ctx = _write_ctx()
        (restored,) = agent_tools.write(replace(action.call, call_id='new-call-id'), action.result, ctx=ok_ctx)
        self.assertEqual(restored.call['call_id'], 'new-call-id')
        self.assertEqual(restored.call['arguments'], raw_args)
        self.assertEqual(restored.call['encrypted_function_args'], ['message'])
        self.assertEqual(restored.call['encrypted_content'], 'enc-replay-token')
        self.assertEqual(restored.item['type'], 'SubAgentActivity')
        self.assertEqual(ok_ctx.lost, [])

        # Mismatched account or provider must never leak ciphertext or encrypted markers.
        for bad_kwargs in ({'account': 'acct-b'}, {'provider': 'other'}, {'account': None}):
            with self.subTest(bad_kwargs=bad_kwargs):
                bad_ctx = _write_ctx(**bad_kwargs)
                (fallback,) = agent_tools.write(replace(action.call, call_id='new-call-id'), action.result, ctx=bad_ctx)
                self.assertEqual(fallback.call['namespace'], 'multi_agent_v1')
                self.assertNotIn('encrypted_function_args', fallback.call)
                self.assertNotIn('encrypted_content', fallback.call)
                self.assertNotIn('CIPHER-SECRET-123', fallback.call['arguments'])
                self.assertEqual(json.loads(fallback.call['arguments'])['message'], subagent_tools.LOST_PROMPT_TEXT)
                self.assertTrue(bad_ctx.lost)
                self.assertTrue(all('CIPHER-SECRET-123' not in msg for msg in bad_ctx.lost))

        # Explicit empty encrypted_function_args means plaintext.
        plain_call = {
            'type': 'function_call', 'name': 'send_message', 'namespace': 'collaboration',
            'call_id': 'c_plain', 'arguments': '{"target":"/root/worker","message":"hello plain"}',
            'encrypted_function_args': [],
        }
        plain_action = agent_tools.read(plain_call, _fn_output('c_plain', ''), None, ctx=_read_ctx())
        self.assertEqual(plain_action.call.arguments.message, 'hello plain')
        self.assertIsNone(plain_action.call.arguments.message_opaque)
        self.assertIs(plain_action.call.arguments.wake, False)

        # Encrypted followup_task preserves wake=True, restores on match, and falls back without leaking on mismatch.
        enc_followup = {
            'type': 'function_call', 'name': 'followup_task', 'namespace': 'collaboration',
            'call_id': 'old-ft', 'arguments': '{"target":"/root/worker","message":"TOP-SECRET-FOLLOWUP"}',
            'encrypted_function_args': ['message'], 'encrypted_content': 'ft-replay',
        }
        ft_item = display.subagent_activity('old-ft', 'interacted', child_uuid, '/root/worker')
        ft_action = agent_tools.read(enc_followup, _fn_output('old-ft', ''), ft_item, ctx=_read_ctx())
        self.assertIsNone(ft_action.call.arguments.message)
        self.assertIs(ft_action.call.arguments.wake, True)
        self.assertNotIn(b'old-ft', ft_action.call.arguments.message_opaque.data)
        (ft_restored,) = agent_tools.write(replace(ft_action.call, call_id='new-ft'), ft_action.result, ctx=_write_ctx())
        self.assertEqual(ft_restored.call['name'], 'followup_task')
        self.assertEqual(ft_restored.call['call_id'], 'new-ft')
        self.assertEqual(ft_restored.output, '')
        self.assertEqual(ft_restored.item['kind'], 'interacted')
        bad_ft_ctx = _write_ctx(account='acct-other')
        (ft_fallback,) = agent_tools.write(replace(ft_action.call, call_id='new-ft'), ft_action.result, ctx=bad_ft_ctx)
        self.assertEqual(ft_fallback.call['name'], 'send_input')
        self.assertNotIn('TOP-SECRET-FOLLOWUP', ft_fallback.call['arguments'])
        self.assertTrue(bad_ft_ctx.lost)

    def test_same_harness_spawn_v1_wait_v2_stop_and_interruption_writes(self):
        """Same-harness spawn keeps model/effort, V1 wait/V2 stop round-trip, and interrupted writes omit output."""
        sender = '11111111-1111-4111-8111-111111111111'
        child = '55555555-5555-4555-8555-555555555555'
        v1_spawn = calls.tool_call('spawn_agent', {
            'message': 'Run audit', 'agent_type': 'explorer', 'model': 'gpt-6-luna',
            'reasoning_effort': 'medium', 'service_tier': 'flex', 'fork_context': True,
        }, 'sp1', namespace='multi_agent_v1')
        sp_action = agent_tools.read(v1_spawn, _fn_output('sp1', json.dumps({'agent_id': child, 'nickname': 'Lin'})),
                                     None, ctx=_read_ctx())
        wctx = _write_ctx(thread_id=sender)
        (sp_native,) = agent_tools.write(sp_action.call, sp_action.result, ctx=wctx)
        self.assertEqual(json.loads(sp_native.call['arguments']), json.loads(v1_spawn['arguments']))
        self.assertEqual(wctx.lost, [])

        # V1 wait_agent round-trip with completed + errored statuses.
        v1_wait = calls.tool_call('wait_agent', {'targets': [child], 'timeout_ms': 15000},
                                  'wv1', namespace='multi_agent_v1')
        v1_wait_out = _fn_output('wv1', json.dumps({'status': {child: {'completed': 'ok'}}, 'timed_out': False}))
        wv_action = agent_tools.read(v1_wait, v1_wait_out, None, ctx=_read_ctx())
        self.assertEqual(wv_action.result.detail.outcome, 'finished')
        (wv_native,) = agent_tools.write(wv_action.call, wv_action.result, ctx=_write_ctx(thread_id=sender))
        self.assertEqual(wv_native.nested, json.loads(v1_wait_out['output']))
        self.assertEqual(wv_native.item['tool'], 'wait')

        # V2 stop_agent (empty output) and interrupt_agent (previous_status).
        v2_stop = calls.tool_call('stop_agent', {'target': '/root/w'}, 'st1', namespace='collaboration')
        st_action = agent_tools.read(v2_stop, _fn_output('st1', ''), None, ctx=_read_ctx())
        self.assertEqual((st_action.call.arguments.mode, st_action.result.detail.outcome), ('stop', 'stopped'))

        v2_int = calls.tool_call('interrupt_agent', {'target': '/root/w'}, 'in1', namespace='collaboration')
        in_action = agent_tools.read(v2_int, _fn_output('in1', '{"previous_status":{"completed":"final"}}'),
                                     None, ctx=_read_ctx())
        self.assertEqual(in_action.result.detail.previous_status, 'completed')
        self.assertEqual(in_action.result.content, (n.TextPart(text='final'),))

        # Standalone SubAgentActivity: started/interacted/interrupted decode, completed returns None.
        started = agent_tools.read(None, None, display.subagent_activity('sa1', 'started', child, '/root/w'),
                                   ctx=_read_ctx())
        self.assertEqual(started.call.tool, 'spawn_agent')
        self.assertIsNone(agent_tools.read(None, None, display.subagent_activity('sa2', 'completed', child, '/root/w'),
                                           ctx=_read_ctx()))

        # Interruption-only ToolResult (detail=None) and unanswered (result=None) leave Native.output None.
        interrupted_res = n.ToolResult(
            call_id='sp1', tool='spawn_agent',
            interruption=n.Interruption(kind='cancelled', by='user'),
        )
        (int_native,) = agent_tools.write(sp_action.call, interrupted_res, ctx=_write_ctx())
        self.assertIsNone(int_native.output)
        self.assertIsNone(int_native.item)

        # Booleans must not pass as integers in clock.sleep or memories.read.
        self.assertIsNone(agent_tools.read(
            calls.tool_call('sleep', {'duration_ms': True}, 'b1', namespace='clock'), None, None, ctx=_read_ctx(),
        ))
        self.assertIsNone(agent_tools.read(
            calls.tool_call('read', {'path': 'a.md', 'line_offset': False}, 'b2', namespace='memories'),
            None, None, ctx=_read_ctx(),
        ))

    def test_v2_only_agent_tools_fall_back_on_v1_and_disabled_and_report_item_losses(self):
        """V1/disabled targets must not emit collaboration calls, and dropped collab blocks/stop fields record lost."""
        list_call = n.ToolCall(call_id='la1', arguments=n.ListAgentsArgs())
        list_res = n.ToolResult(call_id='la1', detail=n.ListAgentsDetail(outcome='ok'))
        wait_call = n.ToolCall(call_id='wa1', arguments=n.WaitAgentArgs(timeout_ms=5000))
        wait_res = n.ToolResult(call_id='wa1', detail=n.WaitAgentDetail(outcome='activity'))
        for version in ('v1', 'disabled'):
            with self.subTest(version=version):
                ctx = _write_ctx(target_overrides={'multi_agent_version': version})
                self.assertIsNone(agent_tools.write(list_call, list_res, ctx=ctx))
                self.assertIsNone(agent_tools.write(wait_call, wait_res, ctx=ctx))
        for version in ('v2', 'v3'):
            with self.subTest(version=version):
                ctx = _write_ctx(target_overrides={'multi_agent_version': version, 'agent_namespace': 'agents'})
                (lnative,) = agent_tools.write(list_call, list_res, ctx=ctx)
                (wnative,) = agent_tools.write(wait_call, wait_res, ctx=ctx)
                self.assertEqual(lnative.call['namespace'], 'agents')
                self.assertEqual(wnative.call['namespace'], 'agents')

        # Unrecognized block returned by media.write_parts (e.g. encrypted_content) must append to ctx.lost.
        opaque_part = n.OpaquePayload.from_json({'secret': 'x'}, format='other-enc-v1', harness='codex')
        send_call = n.ToolCall(call_id='si_enc', arguments=n.SendAgentMessageArgs(to='a1', message_parts=(opaque_part,)))
        ectx = _write_ctx()
        with patch.object(media, 'write_parts', create=True,
                          return_value=[{'type': 'encrypted_content', 'encrypted_content': 'CIPHER-999'}]):
            (native,) = agent_tools.write(send_call, None, ctx=ectx)
        self.assertEqual(json.loads(native.call['arguments'])['items'], [])
        self.assertTrue(any('encrypted_content' in msg for msg in ectx.lost))
        self.assertTrue(all('CIPHER-999' not in msg for msg in ectx.lost))

        # StopAgentDetail metadata (description, stopped_count, stopped_names) is recorded in ctx.lost once.
        stop_call = n.ToolCall(call_id='st_meta', arguments=n.StopAgentArgs(targets=('a1', 'a2')))
        stop_res = n.ToolResult(
            call_id='st_meta',
            detail=n.StopAgentDetail(outcome='stopped', description='cleanup', stopped_count=2,
                                     stopped_names=('w1', 'w2')),
        )
        sctx = _write_ctx()
        natives = agent_tools.write(stop_call, stop_res, ctx=sctx)
        self.assertEqual(len(natives), 2)
        meta_losses = [msg for msg in sctx.lost if 'description' in msg and 'stopped_count' in msg and 'stopped_names' in msg]
        self.assertEqual(len(meta_losses), 1)

        # Non-string detail on local_image or image items must fail validation instead of polluting ImagePart.
        for bad_item in ({'type': 'local_image', 'path': '/tmp/a.png', 'detail': 123},
                         {'type': 'image', 'image_url': 'data:image/png;base64,YQ==', 'detail': ['high']}):
            with self.subTest(bad_item=bad_item):
                bad_call = calls.tool_call('send_input', {'target': 'a1', 'items': [bad_item]},
                                           'bad_img', namespace='multi_agent_v1')
                self.assertIsNone(agent_tools.read(bad_call, None, None, ctx=_read_ctx()))

    def test_spawn_agent_environment_ids_read_write_and_encrypted_markers(self):
        """Omitted environment_ids inherits, [] grants none, nonempty survives, null is rejected, and encryption stays intact."""
        for raw_envs, expected_norm, expected_present in (
            (None, None, False),
            ([], (), True),
            (['local', 'staging'], ('local', 'staging'), True),
        ):
            with self.subTest(raw_envs=raw_envs):
                body = {'task_name': 'worker', 'message': 'run checks'}
                if raw_envs is not None:
                    body['environment_ids'] = raw_envs
                call = calls.tool_call('spawn_agent', body, 'env_c1', namespace='collaboration')
                action = agent_tools.read(call, _fn_output('env_c1', '{"task_name":"/root/worker"}'),
                                          None, ctx=_read_ctx())
                self.assertEqual(action.call.arguments.environment_ids, expected_norm)
                (native,) = agent_tools.write(action.call, action.result, ctx=_write_ctx())
                written = json.loads(native.call['arguments'])
                self.assertEqual('environment_ids' in written, expected_present)
                if expected_present:
                    self.assertEqual(written['environment_ids'], raw_envs)

        # Explicit null environment_ids must not silently widen to omitted/inherit.
        null_call = calls.tool_call(
            'spawn_agent', {'task_name': 'worker', 'message': 'run', 'environment_ids': None},
            'env_null', namespace='collaboration',
        )
        self.assertIsNone(agent_tools.read(null_call, None, None, ctx=_read_ctx()))

        # Encrypted V2 spawn with environment_ids=[] preserves both encrypted markers and empty list.
        raw_enc = '{"task_name":"worker","message":"CIPHER-ENV","environment_ids":[]}'
        enc_call = {
            'type': 'function_call', 'name': 'spawn_agent', 'namespace': 'collaboration',
            'call_id': 'enc_env_1', 'arguments': raw_enc,
            'encrypted_function_args': ['message'], 'encrypted_content': 'enc-tok',
        }
        action = agent_tools.read(enc_call, _fn_output('enc_env_1', '{"task_name":"/root/worker"}'),
                                  None, ctx=_read_ctx())
        self.assertIsNone(action.call.arguments.prompt)
        self.assertEqual(action.call.arguments.environment_ids, ())
        (restored,) = agent_tools.write(replace(action.call, call_id='enc_env_2'), action.result, ctx=_write_ctx())
        self.assertEqual(restored.call['encrypted_function_args'], ['message'])
        self.assertEqual(restored.call['encrypted_content'], 'enc-tok')
        self.assertEqual(restored.call['arguments'], raw_enc)

        # On account mismatch, fallback drops ciphertext/markers but keeps environment_ids=[] so access is not widened.
        bad_ctx = _write_ctx(account='other-acct')
        (fallback,) = agent_tools.write(replace(action.call, call_id='enc_env_2'), action.result, ctx=bad_ctx)
        self.assertNotIn('encrypted_function_args', fallback.call)
        self.assertNotIn('CIPHER-ENV', fallback.call['arguments'])
        self.assertEqual(json.loads(fallback.call['arguments'])['environment_ids'], [])
        self.assertTrue(bad_ctx.lost)

        # If environment_ids itself were marked encrypted, never leak it into plaintext args.
        enc_env_only = {
            'type': 'function_call', 'name': 'spawn_agent', 'namespace': 'collaboration',
            'call_id': 'enc_env_3', 'arguments': '{"task_name":"worker","message":"CIPHER","environment_ids":["secret-env"]}',
            'encrypted_function_args': ['message', 'environment_ids'],
        }
        hidden = agent_tools.read(enc_env_only, None, None, ctx=_read_ctx())
        self.assertIsNone(hidden.call.arguments.environment_ids)

    def test_old_and_current_goal_messaging_namespaces_and_0177_fallbacks(self):
        """Legacy unqualified and current namespaced goals/messaging all read cleanly, and 0.177.4 fallback tools return None."""
        for ns in (None, 'functions', 'goals'):
            with self.subTest(goal_ns=ns):
                c1 = calls.tool_call('create_goal', {'objective': 'Ship'}, 'cg', namespace=ns)
                c2 = calls.tool_call('get_goal', {}, 'gg', namespace=ns)
                c3 = calls.tool_call('update_goal', {'status': 'paused'}, 'ug', namespace=ns)
                self.assertEqual(agent_tools.read(c1, None, None, ctx=_read_ctx()).call.tool, 'set_goal')
                self.assertEqual(agent_tools.read(c2, None, None, ctx=_read_ctx()).call.tool, 'get_goal')
                self.assertEqual(agent_tools.read(c3, None, None, ctx=_read_ctx()).call.tool, 'update_goal')

        for ns in (None, 'functions', 'message_user'):
            with self.subTest(msg_ns=ns):
                u1 = calls.tool_call('request_user_input', {
                    'questions': [{'id': 'q1', 'header': 'Q1', 'question': 'Go?',
                                   'options': [{'label': 'Yes', 'description': 'Do it'}]}],
                }, 'u1', namespace=ns)
                u2 = calls.tool_call('request_user_input_async', {'questions': [{'title': 'Go?'}]}, 'u2', namespace=ns)
                u3 = calls.tool_call('send_message_to_user_async', {'message': 'Hi'}, 'u3', namespace=ns)
                self.assertEqual(agent_tools.read(u1, None, None, ctx=_read_ctx()).call.tool, 'ask_question')
                self.assertEqual(agent_tools.read(u2, None, None, ctx=_read_ctx()).call.tool, 'ask_question_async')
                self.assertEqual(agent_tools.read(u3, None, None, ctx=_read_ctx()).call.tool, 'message_user')

        for ns, name, args in (
            ('codex_settings', 'list', {}),
            ('codex_settings', 'update', {'reasoning_effort': 'high'}),
            (None, 'environment_info', {'environment_id': 'local'}),
            (None, 'list_agent_models', {}),
            ('skills', 'list', {}),
        ):
            with self.subTest(fallback_ns=ns, fallback_name=name):
                call = calls.tool_call(name, args, 'fb1', namespace=ns)
                self.assertIsNone(agent_tools.read(call, _fn_output('fb1', '{}'), None, ctx=_read_ctx()))

    def test_v1_v2_subagent_lifecycle_cross_harness_and_fallbacks(self):
        """Subagent tools map V1/V2/V3 forms, keep foreground agent_id, split multi-target stops and skip MCP."""
        sender = '11111111-1111-4111-8111-111111111111'
        child = '33333333-3333-4333-8333-333333333333'
        # Claude foreground completed spawn -> V1 launch result with agent_id in output & nested, drops foreign model.
        fg_call = n.ToolCall(
            call_id='fg1',
            arguments=n.SpawnAgentArgs(prompt='Check tests', model='claude-sonnet', effort='high',
                                       isolation='worktree', background=False),
        )
        fg_res = n.ToolResult(
            call_id='fg1',
            detail=n.SpawnAgentDetail(outcome='completed', agents=(n.SpawnedAgent(agent_id=child, nickname='Tess'),)),
            content=(n.TextPart(text='All tests passed'),),
        )
        wctx = _write_ctx(thread_id=sender)
        (native,) = agent_tools.write(fg_call, fg_res, ctx=wctx)
        self.assertEqual(native.call['namespace'], 'multi_agent_v1')
        written_args = json.loads(native.call['arguments'])
        self.assertNotIn('model', written_args)
        self.assertNotIn('reasoning_effort', written_args)
        self.assertEqual(native.nested, {'agent_id': child, 'nickname': 'Tess'})
        self.assertEqual(json.loads(native.output), native.nested)
        self.assertEqual(native.item['type'], 'CollabAgentToolCall')
        self.assertTrue(any('model' in msg for msg in wctx.lost))
        self.assertTrue(any('isolation' in msg for msg in wctx.lost))

        # Broadcast send_agent_message and stop_agent(all=True) go to foreign fallback; multi-target stop splits.
        bcast = n.ToolCall(call_id='bc', arguments=n.SendAgentMessageArgs(broadcast='children', message='stop'))
        self.assertIsNone(agent_tools.write(bcast, None, ctx=_write_ctx()))

        stop_all = n.ToolCall(call_id='sa', arguments=n.StopAgentArgs(all=True))
        self.assertIsNone(agent_tools.write(stop_all, None, ctx=_write_ctx()))

        stop_multi = n.ToolCall(call_id='sm', arguments=n.StopAgentArgs(targets=(child, 'a2'), mode='interrupt'))
        stop_res = n.ToolResult(call_id='sm', detail=n.StopAgentDetail(outcome='stopped', previous_status='running'))
        sctx = _write_ctx(thread_id=sender)
        natives = agent_tools.write(stop_multi, stop_res, ctx=sctx)
        self.assertEqual(len(natives), 2)
        self.assertEqual(json.loads(natives[0].call['arguments']), {'target': child})
        self.assertEqual(json.loads(natives[1].call['arguments']), {'target': 'a2'})
        self.assertIsNotNone(natives[0].item)
        self.assertIsNone(natives[1].item)  # 'a2' is not a UUID, so no invalid ThreadId in display item.
        self.assertTrue(any('interrupt' in msg for msg in sctx.lost))

        # V2 wait_agent with clamped timeout and list_agents with custom target namespace.
        wait_call = calls.tool_call('wait_agent', {'timeout_ms': 100}, 'w1', namespace='agents')
        wait_out = _fn_output('w1', json.dumps({
            'message': 'Wait interrupted by new input.\n\nRequested timeout of 100ms was clamped to the minimum of 5000ms.',
            'timed_out': False,
        }))
        w_action = agent_tools.read(wait_call, wait_out, None, ctx=_read_ctx())
        self.assertEqual(w_action.result.detail,
                         n.WaitAgentDetail(outcome='interrupted', timeout_clamped_to_ms=5000))
        (wnative,) = agent_tools.write(
            w_action.call, w_action.result,
            ctx=_write_ctx(target_overrides={'agent_namespace': 'agents'}),
        )
        self.assertEqual(wnative.call['namespace'], 'agents')
        self.assertEqual(json.loads(wnative.output), json.loads(wait_out['output']))

        list_call = calls.tool_call('list_agents', {'path_prefix': '/root'}, 'l1', namespace='agents')
        list_out = _fn_output('l1', json.dumps({
            'agents': [
                {'agent_name': '/root/w1', 'agent_status': 'running'},
                {'agent_name': '/root/w2', 'agent_status': {'completed': 'done'}},
            ],
        }))
        l_action = agent_tools.read(list_call, list_out, None, ctx=_read_ctx())
        self.assertEqual(l_action.result.detail.agents[1],
                         n.AgentRecord(name='/root/w2', state='completed', state_detail='done'))
        (lnative,) = agent_tools.write(l_action.call, l_action.result,
                                       ctx=_write_ctx(target_overrides={'agent_namespace': 'agents'}))
        self.assertEqual(lnative.nested, json.loads(list_out['output']))

        # V1 resume_agent, define_agent_type, and MCP tools sharing names must return None.
        self.assertIsNone(agent_tools.read(
            calls.tool_call('resume_agent', {'id': child}, 'r1', namespace='multi_agent_v1'),
            _fn_output('r1', '{"status":"running"}'), None, ctx=_read_ctx(),
        ))
        self.assertIsNone(agent_tools.read(
            calls.tool_call('send_message', {'target': '#general', 'message': 'hi'}, 'm1', namespace='mcp__slack'),
            _fn_output('m1', 'ok'), None, ctx=_read_ctx(),
        ))
        self.assertIsNone(agent_tools.write(
            n.ToolCall(call_id='d1', arguments=n.DefineAgentTypeArgs(name='helper')), None, ctx=_write_ctx(),
        ))

    def test_v1_collab_items_media_delegation_and_standalone_display(self):
        """V1 items with images delegate to media.read_parts/write_parts, and standalone CollabAgentToolCall decodes."""
        sender = '11111111-1111-4111-8111-111111111111'
        child = '44444444-4444-4444-8444-444444444444'
        img_part = n.ImagePart(mime_type='image/png', data=b'\x89PNG')
        v1_call = calls.tool_call('send_input', {
            'target': child,
            'items': [
                {'type': 'text', 'text': 'See image'},
                {'type': 'image', 'image_url': 'data:image/png;base64,iVBORw=='},
                {'type': 'skill', 'name': 'lint', 'path': '/skills/lint/SKILL.md'},
            ],
            'interrupt': True,
        }, 'si1', namespace='multi_agent_v1')
        with patch.object(media, 'read_parts', create=True, return_value=(img_part,)) as mock_read, \
                patch.object(media, 'write_parts', create=True,
                             return_value=[{'type': 'input_image', 'image_url': 'data:image/png;base64,iVBORw=='}]) as mock_write:
            action = agent_tools.read(v1_call, _fn_output('si1', '{"submission_id":"sub1"}'), None, ctx=_read_ctx())
            mock_read.assert_called_once()
            self.assertEqual(len(action.call.arguments.message_parts), 3)
            self.assertEqual(action.call.arguments.message_parts[1], img_part)
            self.assertEqual(action.result.detail.submission_id, 'sub1')

            (native,) = agent_tools.write(action.call, action.result, ctx=_write_ctx(thread_id=sender))
            mock_write.assert_called_once()
            written_items = json.loads(native.call['arguments'])['items']
            self.assertEqual(written_items[1]['type'], 'image')
            self.assertEqual(written_items[2], {'type': 'skill', 'name': 'lint', 'path': '/skills/lint/SKILL.md'})

        collab_item = display.collaboration(
            'col1', 'wait', status='completed', sender_thread_id=sender,
            receiver_thread_ids=[child],
            agents_states={child: {'errored': 'boom'}},
        )
        standalone = agent_tools.read(None, None, collab_item, ctx=_read_ctx())
        self.assertEqual(standalone.call.call_id, 'col1')
        self.assertEqual(standalone.call.tool, 'wait_agent')
        self.assertEqual(standalone.result.detail.statuses,
                         (n.AgentWaitStatus(agent_id=child, state='errored', state_detail='boom'),))


class MemoryNotesHistoryTest(unittest.TestCase):
    def test_memories_tools_round_trip_and_fallbacks(self):
        """Codex memories.* map to normalized memory tools while overwrite/patch/delete and notes/history fall back."""
        # memories.read + not_found
        r_call = calls.tool_call('read', {'path': 'prefs.md', 'line_offset': 2, 'max_lines': 10},
                                 'mr1', namespace='memories')
        r_out = _fn_output('mr1', json.dumps({
            'path': 'prefs.md', 'start_line_number': 2, 'content': 'hello\n', 'truncated': False,
        }))
        r_action = agent_tools.read(r_call, r_out, None, ctx=_read_ctx())
        self.assertEqual(r_action.call.tool, 'memory_read')
        self.assertEqual(r_action.result.content, (n.TextPart(text='hello\n'),))
        (r_native,) = agent_tools.write(r_action.call, r_action.result, ctx=_write_ctx())
        self.assertEqual(r_native.nested, json.loads(r_out['output']))
        r_nf = agent_tools.read(r_call, _fn_output('mr1', "path 'prefs.md' was not found"), None, ctx=_read_ctx())
        self.assertEqual(r_nf.result.detail.outcome, 'not_found')

        # memories.add_ad_hoc_note + conflict; overwrite/patch/delete return None
        w_call = calls.tool_call('add_ad_hoc_note', {'filename': '2026-12-12T00-00-00-note.md', 'note': 'Remember X'},
                                 'mw1', namespace='memories')
        w_action = agent_tools.read(w_call, _fn_output('mw1', '{}'), None, ctx=_read_ctx())
        self.assertEqual(w_action.result.detail.outcome, 'created')
        (w_native,) = agent_tools.write(w_action.call, w_action.result, ctx=_write_ctx())
        self.assertEqual((w_native.output, w_native.nested), ('{}', {}))
        w_conf = agent_tools.read(w_call, _fn_output('mw1', "ad-hoc note '2026-12-12T00-00-00-note.md' already exists"),
                                  None, ctx=_read_ctx())
        self.assertEqual(w_conf.result.detail.outcome, 'conflict')

        for mode in ('overwrite', 'patch'):
            self.assertIsNone(agent_tools.write(
                n.ToolCall(call_id='mw_fb', arguments=n.MemoryWriteArgs(path='a.md', mode=mode, content='x')),
                None, ctx=_write_ctx(),
            ))
        self.assertIsNone(agent_tools.write(
            n.ToolCall(call_id='md1', arguments=n.MemoryDeleteArgs(path='a.md')), None, ctx=_write_ctx(),
        ))

        # memories.search with all_within_lines + content_start_line_number round trip
        s_call = calls.tool_call('search', {
            'queries': ['alpha', 'beta'],
            'match_mode': {'type': 'all_within_lines', 'line_count': 3},
            'context_lines': 1,
            'max_results': 20,
        }, 'ms1', namespace='memories')
        s_out = _fn_output('ms1', json.dumps({
            'queries': ['alpha', 'beta'],
            'match_mode': {'type': 'all_within_lines', 'line_count': 3},
            'path': None,
            'matches': [{
                'path': 'notes.md', 'match_line_number': 5, 'content_start_line_number': 4,
                'content': 'alpha\nbeta', 'matched_queries': ['alpha', 'beta'],
            }],
            'next_cursor': 'cur2',
            'truncated': True,
        }))
        s_action = agent_tools.read(s_call, s_out, None, ctx=_read_ctx())
        self.assertEqual(s_action.call.arguments.match_mode, 'all_within_lines:3')
        (s_native,) = agent_tools.write(s_action.call, s_action.result, ctx=_write_ctx())
        self.assertEqual(s_native.nested, json.loads(s_out['output']))

        # memories.list
        l_call = calls.tool_call('list', {'path': 'ad_hoc_notes', 'max_results': 50}, 'ml1', namespace='memories')
        l_out = _fn_output('ml1', json.dumps({
            'path': 'ad_hoc_notes',
            'entries': [{'path': 'ad_hoc_notes/a.md', 'entry_type': 'file'},
                        {'path': 'ad_hoc_notes/sub', 'entry_type': 'directory'}],
            'next_cursor': None,
            'truncated': False,
        }))
        l_action = agent_tools.read(l_call, l_out, None, ctx=_read_ctx())
        (l_native,) = agent_tools.write(l_action.call, l_action.result, ctx=_write_ctx())
        self.assertEqual(l_native.nested, json.loads(l_out['output']))

        # notes.* and history.* must return None so the dispatcher uses other_tool fallback.
        for ns, name, args in (
            ('notes', 'write_file', {'path': 'a', 'text': 'cipher'}),
            ('notes', 'read_file', {'path': 'a'}),
            ('history', 'list_windows', {}),
            ('history', 'search_contents', {'query': 'cipher'}),
        ):
            with self.subTest(ns=ns, name=name):
                call = calls.tool_call(name, args, 'nh1', namespace=ns)
                self.assertIsNone(agent_tools.read(call, _fn_output('nh1', '{}'), None, ctx=_read_ctx()))


if __name__ == '__main__':
    unittest.main()
