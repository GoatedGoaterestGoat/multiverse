"""A Claude call and its result must survive the normalized form, and one from another harness must come out as Claude's own."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from multiverse import normalized_transcript as nt
from multiverse.harnesses.claude import REJECT_NOTE
from multiverse.harnesses.claude.normalize import registry
from multiverse.harnesses.claude.normalize.context import Context, Task
from multiverse.harnesses.claude.normalize.names import MCP, MCP_AUTHENTICATE, canonical
from multiverse.harnesses.claude.normalize.results import MISSING, NO_RESULT, Native
from multiverse.harnesses.claude.normalize.tools import agents, mcp
from multiverse.harnesses.claude.normalize.wording import to_json


NOW = 1_767_262_800_000  # 2026-01-01 10:20 UTC


def through(body):
    """`body` as it comes back from a stored transcript."""
    return nt.entry_from_data(json.loads(json.dumps(nt.entry_to_data(nt.Entry(body=body))))).body


def read(name, given, native, rows=(), wire=None, ctx=None, **block):
    """What the reader makes of a stored call and its result."""
    ctx = ctx or Context()
    row = {} if wire is None else {'wireToolInputs': {'toolu_1': wire}}
    call = registry.read_call({'type': 'tool_use', 'id': 'toolu_1', 'name': name, 'input': given, **block}, row, ctx)
    call, result = registry.read_result(call, native, rows, ctx)
    return through(call), result and through(result)


def write(args, result=None, harness='codex', ctx=None, call_id='c1', **fields):
    """The steps for a call from another harness, and what was lost. `result` is its detail."""
    ctx = ctx or Context(harness=harness)
    call = nt.ToolCall(call_id=call_id, arguments=args)
    if result is not None or fields:
        result = nt.ToolResult(call_id=call_id, tool=call.tool, detail=result, **fields)
    return registry.write(call, result, ctx), ctx.losses()


def text(*lines):
    return tuple(nt.TextPart(text=line) for line in lines)


class ToolConversionTest(unittest.TestCase):
    def assert_kept(self, name, given, native, rows=(), **more):
        call, result = read(name, given, native, rows, **more)
        step, = registry.write(call, result, Context())
        self.assertEqual((step.name, json.dumps(step.input)), (name, json.dumps(given)))  # the order of the fields counts
        self.assertEqual((step.result.content, step.result.is_error, step.result.structured),
                         (native.content, native.is_error, native.structured))
        return call, result, step

    def test_what_claude_stored_comes_back_though_no_field_holds_it(self):
        """Nothing lists what the normalized form leaves out: it is found by writing each entry back at once. So a new field of
        Claude's is kept without anyone noticing it, and a gap here would show only as a changed session."""
        done = 'Updated task #3 status\n\nTask completed. Call TaskList now to find your next available task or see if your work '\
               'unblocked others.'
        record = {'success': True, 'taskId': '3', 'updatedFields': ['status'], 'statusChange': {'from': 'pending', 'to': 'completed'}}
        for native in (
            Native(done, None, record), Native(done, False, record), Native(done, None, MISSING),
            Native([{'type': 'text', 'text': done}], None, record), Native(done, None, {**record, 'new in 2.2': [1, {'a': None}]}),
            Native('Task 3 is no longer here.', None, {'success': False}), Native('<tool_use_error>No.</tool_use_error>', True, 'Error: No.'),
            Native('Something broke.', True, 'Error: Something broke.'),
            Native('[Request interrupted by user for tool use]', True, 'Error: [Request interrupted by user for tool use]',
                   {'toolDenialKind': 'interrupted'}),
        ):
            with self.subTest(native=native):
                self.assert_kept('TaskUpdate', {'taskId': '3', 'status': 'completed', 'new': 1}, native)

    def test_the_payload_of_a_tool_nobody_knows_is_where_every_harness_looks_for_it(self):
        """The catalog has a place for it in the tool's own records. Anywhere else, only Claude's own writer would find it."""
        native, caller = Native('2 symbols', None, {'resultCount': 2}), {'type': 'direct'}
        call, result = read('LSP', {'operation': 'hover'}, native, caller=caller)
        self.assertEqual((call.tool, call.native, result.native), ('other_tool', None, None))
        self.assertEqual(call.arguments.native.to_json(), {'caller': caller})
        self.assertEqual(result.detail.native.to_json(), {'record': {'whole': {'resultCount': 2}}})
        step, = registry.write(call, result, Context())
        self.assertEqual((step.name, step.input, step.caller, step.result), ('LSP', {'operation': 'hover'}, caller, native))
        # A call that was cut short has no detail, so its result keeps the payload itself.
        said = '[Request interrupted by user for tool use]'
        call, result, _ = self.assert_kept('LSP', {'operation': 'hover'}, Native(said, True, MISSING, {'toolDenialKind': 'interrupted'}))
        self.assertEqual((result.detail, result.native.to_json()['bare']), (None, True))

    def test_one_odd_field_does_not_keep_its_neighbours(self):
        """A record's fields can hold a whole file or picture, which the normalized content already has."""
        native = Native('Task #3 created successfully: Fix', None, {'task': {
            'id': '3', 'subject': 'Fix', 'description': 'All of it.', 'colour': 'red'}})
        _, result, _ = self.assert_kept('TaskCreate', {'subject': 'Fix', 'description': 'All of it.'}, native)
        self.assertEqual(result.native.to_json(), {'record': {'in': {'task': {'set': {'colour': 'red'}}}}})
        self.assertEqual(registry._changed({'a': {'b': 1}}, {'a': {'b': 1, 'copy': 'x', 'c': 2}, 'old': 'x'}, ('old', 'a.copy')),
                         {'in': {'a': {'set': {'c': 2}}}})

    def test_the_models_own_arguments_go_back_to_it(self):
        """Claude sends `caller` and the arguments as the model wrote them, not the ones it stored tidied."""
        call, _, step = self.assert_kept('TaskGet', {'taskId': '3'}, Native('Task not found', None, {'task': None}),
                                         wire={'taskId': 3}, caller={'type': 'direct'})
        self.assertEqual((step.wire, step.caller), ({'taskId': 3}, {'type': 'direct'}))

    def test_a_call_is_not_stored_twice(self):
        """Claude stores the model's own arguments beside nearly every call. They are the same but for a field, and can hold a whole
        file."""
        given, long = {'subject': 'Fix', 'description': 'All of it. ' * 50}, 'All of it. ' * 50
        for wire in (given, {'description': long, 'subject': 'Fix'}, {**given, 'subject': ' Fix'}):
            call, _, step = self.assert_kept('TaskCreate', given, Native('Task 3 is here.', None, MISSING), wire=wire)
            self.assertEqual(json.dumps(step.wire), json.dumps(wire))
            self.assertNotIn('All of it', json.dumps(call.native.to_json()))

    def test_the_arguments_keep_their_order(self):
        """Claude sends them as they are stored. Equal objects compare equal in any order, so nothing else would show it."""
        option = {'description': 'Dark.', 'label': 'Red'}
        self.assert_kept('AskUserQuestion', {'questions': [
            {'question': 'Which?', 'header': 'Colour', 'options': [{'label': 'Blue', 'description': 'Light.'}, option], 'multiSelect': False},
            {'multiSelect': False, 'question': 'And?', 'options': [option, option], 'header': 'More'}]},
            Native('The user did not answer the questions.', None, MISSING))

    def test_input_that_does_not_fit_is_kept_as_an_unknown_tools(self):
        """A model can leave out an argument or give it another type. Claude stores the call and its error."""
        for given in ({}, {'todos': 'all'}, {'todos': [{'content': 'A', 'status': 'later', 'activeForm': 'A'}]}, {'todos': [3]}):
            call, _, _ = self.assert_kept('TodoWrite', given, Native('<tool_use_error>No.</tool_use_error>', True, 'Error: No.'))
            self.assertEqual((call.tool, call.arguments.arguments), ('other_tool', given))

    def test_a_null_does_not_make_the_transcript_unreadable(self):
        """A model can write null for any argument. The schema's writer leaves a null out, also where a value is needed, and then one
        such call keeps the whole stored transcript from being read."""
        refused = Native('<tool_use_error>No.</tool_use_error>', True, 'Error: No.')
        values = {'prompt': 'p', 'cron': '0 * * * *', 'delaySeconds': 60, 'condition': 'c', 'skill': 's', 'message': 'm', 'to': 'a',
                  'todos': [], 'questions': [], 'plan': 'p', 'command': 'ls', 'file_path': '/a', 'content': 'x', 'url': 'u'}
        for name in registry.ARGS:
            stored = {MCP: 'mcp__notes__find', MCP_AUTHENTICATE: 'mcp__notes__authenticate'}.get(name, name)
            for left_out in (None, *values):
                given = {key: None if key == left_out else value for key, value in values.items()}
                with self.subTest(name=name, null=left_out):
                    self.assert_kept(stored, given, refused)  # reads each entry back from its stored form

    def test_a_lost_result_is_no_result(self):
        call, result = read('TaskList', {}, Native(NO_RESULT, True))
        self.assertIsNone(result)
        step, = registry.write(call, None, Context())
        self.assertEqual((step.name, step.result), ('TaskList', None))

    def test_a_payload_nobody_can_read_is_passed_over(self):
        """It comes from a stored transcript, which an older or a newer mv2 may have written."""
        call, result = read('TaskUpdate', {'taskId': '3'}, Native('Updated task #3 owner', None, {}))
        for left in ({'fields': {'gone': {'json': 1}}}, {'fields': {'text': {'record': 'planning.Gone', 'fields': {}}}}):
            odd = nt.OpaquePayload.from_json(left, format='claude-result', harness='claude')
            step, = registry.write(call, replace(result, native=odd), Context())
            self.assertEqual(step.result.content, 'Updated task #3 owner')

    def test_a_tool_claude_lacks_keeps_every_fact(self):
        """The next model sees only this pair, so a fact that is in the detail alone must be in the text."""
        (step,), _ = write(nt.WaitAgentArgs(targets=('a1',), timeout_ms=500), nt.WaitAgentDetail(
            outcome='timed_out', statuses=(nt.AgentWaitStatus(agent_id='a1', state='running'),)))
        self.assertEqual((step.name, step.input), ('wait_agent', {'targets': ['a1'], 'timeout_ms': 500}))
        self.assertEqual(json.loads(step.result.content),
                         {'outcome': 'timed_out', 'statuses': [{'agent_id': 'a1', 'state': 'running'}]})
        (step,), _ = write(nt.OtherToolArgs(name='wait', arguments='all'), nt.OtherToolDetail(outcome='ok'), content=text('Done.'))
        self.assertEqual((step.name, step.input, step.result.content), ('codex_wait', {'input': 'all'}, 'Done.'))

    def test_a_loss_is_told_once(self):
        """The result is built in steps, and a writer reports each line with its count."""
        stopped = nt.Interruption(kind='cancelled', by='user', reason='Too slow.', started=True)
        for args in (nt.McpCallArgs(server='s', tool='t'), nt.WaitAgentArgs()):
            _, lost = write(args, interruption=stopped, content=text('half'))
            self.assertEqual(sorted(line.split(': ')[1] for line in lost),
                             ['reason is left out', 'the output before the interruption is left out'])

    def test_a_stop_that_found_its_agent_ended_is_told_as_that(self):
        """It is an error in Claude. Read as one, nobody would know that no agent was running."""
        said = 'Task a1b2c3d4e5f60718a is not running (status: completed)'
        for native in (Native(f'<tool_use_error>{said}</tool_use_error>', True, f'Error: {said}'),
                       Native(f'<tool_use_error>{said}</tool_use_error>', True, MISSING)):
            call, result, _ = self.assert_kept('TaskStop', {'task_id': 'a1b2c3d4e5f60718a'}, native)
            self.assertEqual(call.arguments, nt.StopAgentArgs(targets=('a1b2c3d4e5f60718a',)))
            self.assertEqual((result.detail, result.content),
                             (nt.StopAgentDetail(outcome='none_active', previous_status='completed'), ()))

    def test_the_only_fact_of_a_foreign_result_reaches_the_model(self):
        """The outcome is left out where it says nothing beside another fact. That fact went with it, so a result that had no
        content either was empty, and nothing was told as lost."""
        detail = nt.GenerateImageDetail(outcome='ok', saved_paths=('/a.png',))
        for parts, content in (((), '{"saved_paths":["/a.png"]}'), (text('Made.'), [
                {'type': 'text', 'text': 'Made.'}, {'type': 'text', 'text': '{"saved_paths":["/a.png"]}'}])):
            (step,), lost = write(nt.GenerateImageArgs(prompt='A cat'), detail, content=parts)
            self.assertEqual((step.result.content, lost), (content, ()))
        (step,), _ = write(nt.GenerateImageArgs(prompt='A cat'), nt.GenerateImageDetail(outcome='ok'))
        self.assertEqual(step.result.content, 'ok')

    def test_a_goal_status_claude_lacks_is_told_as_lost_and_a_finished_goal_is_not_called_paused(self):
        """Claude's goals are active or paused. Its words for a paused one say that the goal goes on with the next message, and
        nothing would show that a goal was finished, or had stopped for another reason."""
        def told(args, kind, status):
            goal = nt.GoalRecord(objective='Tests pass', status=status)
            (step,), lost = write(args, kind(outcome='ok', goal=goal))
            return step, lost
        for status in ('active', 'paused'):
            self.assertEqual(told(nt.GetGoalArgs(), nt.GetGoalDetail, status)[1], ())
        for status in ('blocked', 'usageLimited', 'budgetLimited'):
            for args, kind in ((nt.GetGoalArgs(), nt.GetGoalDetail), (nt.UpdateGoalArgs(status='paused'), nt.UpdateGoalDetail),
                               (nt.UpdateGoalArgs(status='blocked'), nt.UpdateGoalDetail)):
                with self.subTest(status=status, args=args):
                    step, lost = told(args, kind, status)
                    self.assertIn('paused', step.result.content)
                    self.assertEqual(lost, (f'{args.tool_name}: status is left out',))  # once, also when the call has it
        for args, kind in ((nt.GetGoalArgs(), nt.GetGoalDetail), (nt.UpdateGoalArgs(status='complete'), nt.UpdateGoalDetail)):
            step, lost = told(args, kind, 'complete')
            self.assertEqual((step.name, json.loads(step.result.content)['goal']['status'], lost), (args.tool_name, 'complete', ()))

    def test_an_mcp_result_with_nothing_in_it_has_claudes_sentence_for_that(self):
        """Claude never gives its model an empty result: it says that the tool had no output. In another harness the sentence would
        name a tool of Claude's, so there it is an empty result again."""
        said = '(mcp__notes__save completed with no output)'
        args, ok = nt.McpCallArgs(server='notes', tool='save'), nt.McpCallDetail(outcome='ok')
        for parts in ((), text(''), text('', ' \n')):
            (step,), lost = write(args, ok, content=parts)
            self.assertEqual((step.result.content, step.result.is_error, lost), (said, None, ()))
        for stored in ('', [], [{'type': 'text', 'text': ''}]):  # what the server gave, for Claude's screen
            _, result, _ = self.assert_kept('mcp__notes__save', {'a': 1}, Native(said, None, stored))
            self.assertEqual((result.detail.outcome, result.content), ('ok', ()))
        # One that is no success, or that holds something, says so itself.
        self.assertEqual(write(args, nt.McpCallDetail(outcome='tool_error'))[0][0].result.content, '')
        self.assertEqual(write(args, nt.McpCallDetail(outcome='ok', structured_content={'n': 0}))[0][0].result.content, '{"n":0}')

    def test_an_encrypted_item_of_an_mcp_result_says_that_it_is_lost(self):
        """Without the sentence the model is told that the tool gave nothing, or only a part without a sign that more was there."""
        sealed = nt.OpaquePayload(format='codex-mcp-content-v1', data=b'{"encrypted_content": "x"}', harness='codex')
        said = 'Result lost in transcript; call the tool again if you need it.'
        blocks = [{'type': 'text', 'text': 'Found 1'}, {'type': 'text', 'text': said}]
        for outcome, parts, content in (
                ('ok', (sealed,), said), ('ok', (*text('Found 1'), sealed), blocks), ('tool_error', (sealed,), said),
                ('error', (sealed,), said)):
            with self.subTest(outcome=outcome, parts=len(parts)):
                (step,), lost = write(nt.McpCallArgs(server='s', tool='t'), nt.McpCallDetail(outcome=outcome), content=parts)
                self.assertEqual((step.name, step.result.content), ('mcp__s__t', content))
                self.assertEqual(lost, ('mcp_call: an encrypted item of the result is left out',))

    def test_a_secret_payload_is_not_given_to_the_model(self):
        sealed = nt.OpaquePayload(format='codex', data=b'sealed', harness='codex')
        (step,), lost = write(nt.OtherToolArgs(name='notes', arguments={'a': 1}, native=sealed),
                              nt.OtherToolDetail(outcome='ok', native=sealed), content=text('Saved.'))
        self.assertNotIn('sealed', json.dumps([step.input, step.result.content]))

    def test_checklists_and_goals_of_other_harnesses_become_claudes(self):
        (step,), lost = write(nt.UpdateChecklistArgs(explanation='Because.', items=(
            nt.ChecklistItem(title='Read', status='completed'), nt.ChecklistItem(title='Ask', status='skipped'),
            nt.ChecklistItem(title='Run', status='failed'))), nt.UpdateChecklistDetail(outcome='ok'))
        self.assertEqual([(item['content'], item['status']) for item in step.input['todos']],
                         [('Read', 'completed'), ('[skipped] Ask', 'completed'), ('[failed] Run', 'pending')])
        self.assertEqual(len(lost), 2)
        self.assertTrue(step.result.content.startswith('Todos have been modified'))
        goal = nt.GoalRecord(objective='Ship', status='blocked', tokens_used=5)
        (step,), lost = write(nt.UpdateGoalArgs(status='blocked'), nt.UpdateGoalDetail(outcome='ok', goal=goal))
        self.assertEqual((step.name, len(lost)), ('PauseGoal', 2))
        (step,), _ = write(nt.UpdateGoalArgs(status='complete'), nt.UpdateGoalDetail(outcome='ok', goal=goal))
        self.assertEqual((step.name, step.input), ('update_goal', {'status': 'complete'}))

    def test_a_plan_turned_down_elsewhere_is_a_rejection(self):
        """Claude has no result for it: the model learns it from the words of a refused call."""
        (step,), _ = write(nt.PlanModeArgs(action='exit', plan='Do it.'), nt.PlanModeDetail(outcome='rejected'),
                           harness='agy', content=text('Smaller steps.'))
        self.assertEqual((step.name, step.result.is_error), ('ExitPlanMode', True))
        self.assertTrue(step.result.content.endswith('the user said:\nSmaller steps.' + REJECT_NOTE))

    def test_a_skill_holds_the_text_that_claude_hides_in_a_later_row(self):
        """The result is one line. The reader reads it at once and again when the row comes, and another harness gets only what is
        in the content."""
        launched = Native('Launching skill: notes', None, {'success': True, 'commandName': 'notes', 'allowedTools': ['Read']})
        hidden = {'isMeta': True, 'sourceToolUseID': True, 'turnCompanion': True}
        said = 'Keep notes.\n\nBase directory for this skill: is a line of its own.'
        for given, stored in (
            ({'skill': 'notes'}, f'Base directory for this skill: /s/notes\n\n{said}'),
            ({'skill': 'notes', 'args': 'today'}, f'Base directory for this skill: /s/notes\n\n{said}\n\nARGUMENTS: today'),
            ({'skill': 'notes', 'args': 'today'}, said), ({'skill': 'notes'}, f'{said}\n\nARGUMENTS: today'),
        ):
            with self.subTest(given=given, stored=stored):
                blocks = [{'type': 'text', 'text': stored}]
                _, first, step = self.assert_kept('Skill', given, launched)
                self.assertEqual((first.content, step.rows), ((), ()))
                _, result, step = self.assert_kept('Skill', given, launched, [{'message': {'content': blocks}}])
                self.assertEqual(step.rows, ((blocks, hidden),))
                self.assertTrue(result.content[0].text.startswith('Keep notes.'))
                self.assertEqual(result.detail.skill_dir, '/s/notes' if stored.startswith('Base') else None)

    def test_questions_of_other_harnesses_become_claudes(self):
        """Codex names a question by an ID, and neither it nor Antigravity has the header Claude shows."""
        options = (nt.QuestionOption(label='Red, dark'), nt.QuestionOption(label='Blue'))
        args = nt.AskQuestionArgs(questions=(nt.QuestionItem(id='q_a', question='Which?', options=options),
                                             nt.QuestionItem(id='q_b', question='And?', options=options, multi_select=True)))
        detail = nt.AskQuestionDetail(outcome='answered', answers=(
            nt.QuestionAnswer(question_id='q_b', selected=('Red, dark', 'Blue')), nt.QuestionAnswer(question_id='q_a', selected=('Red, dark',))))
        (step,), _ = write(args, detail)
        self.assertEqual([each['header'] for each in step.input['questions']], ['Q1', 'Q2'])
        self.assertEqual(step.result.content, 'Your questions have been answered: "Which?"="Red, dark", "And?"=""Red, dark", Blue". '
                                              'You can now continue with these answers in mind.')
        _, again = read('AskUserQuestion', step.input, step.result)
        self.assertEqual({each.question_index: each.selected for each in again.detail.answers},
                         {0: ('Red, dark',), 1: ('Red, dark', 'Blue')})
        (step,), _ = write(args, nt.AskQuestionDetail(outcome='timeout'))
        self.assertEqual(step.result.content, 'The user did not answer the questions.')  # nobody said how long

    def test_a_tool_that_only_claude_can_run_again_stays_a_foreign_pair(self):
        """A Python workflow and another harness's memory have the same normalized tool as Claude's own, but not its input."""
        (step,), _ = write(nt.RunWorkflowArgs(script='print()', language='python'), nt.RunWorkflowDetail(outcome='started'), 'agy')
        self.assertEqual(step.name, 'run_workflow')
        self.assert_kept('Workflow', {'script': 'x', 'args': ['a']}, Native(
            'Workflow launched in background. Task ID: w1\n\nYou will be notified when it completes. Use /workflows to watch live '
            'progress.', False, {'status': 'async_launched', 'taskId': 'w1'}))
        for name, given, native in (
            ('memory_write', {'store': 's', 'path': 'a.md', 'content': 'x', 'if_version': 'new'}, Native(
                'Wrote 1 bytes. [version: v1] (pass as if_version on your next memory_write to this path)', None, {
                    'outcome': 'ok', 'path': 'a.md', 'op': 'created', 'version': 'v1', 'bytes': 1})),
            ('memory_read', {'store': 's', 'path': 'b.md'}, Native('memory_read failed: not found', True, {
                'outcome': 'not_found', 'path': 'b.md'})),
            ('memory_list', {}, Native('(empty)', None, {'outcome': 'ok', 'store_kind': 'personal', 'entries': []})),
        ):
            with self.subTest(name=name):
                self.assert_kept(name, given, native)

    def test_claudes_schedules_are_known_to_the_table_on_both_ways(self):
        """The table makes the row that keeps a job alive after a compaction. A wake-up has no ID of its own, and Claude doesn't say
        which one a call replaced."""
        created = ('CronCreate', {'cron': '0 * * * *', 'prompt': 'Look.'}, Native(
            'Scheduled recurring job 6ac540d9 (Every hour). Session-only (not written to disk, dies when Claude exits). '
            'Auto-expires after 30 days. Use CronDelete to cancel sooner.', None, MISSING))
        woken = ('ScheduleWakeup', {'delaySeconds': 600, 'prompt': 'Again.'}, Native(
            'Next wakeup scheduled for 10:10:05 (in 605s). If you owe the user a status update this tick, write it now as ordinary '
            'response text; then end the turn — the harness re-invokes you when the wakeup fires or a task-notification arrives.',
            None, MISSING))
        ctx = Context(at=NOW)
        read(*created, ctx=ctx)
        call, _ = read(*woken, ctx=ctx)
        self.assertEqual([each.schedule_id for each in ctx.schedules.pending(NOW)], ['6ac540d9', 'toolu_1'])
        self.assertIsNone(call.arguments.replaces)
        again = registry.read_call({'type': 'tool_use', 'id': 'toolu_2', 'name': woken[0], 'input': woken[1]}, {}, ctx)
        self.assertEqual(again.arguments.replaces, 'toolu_1')
        read('CronDelete', {'id': '6ac540d9'}, Native('Cancelled job 6ac540d9.', None, {'id': '6ac540d9'}), ctx=ctx)
        self.assertEqual([each.schedule_id for each in ctx.schedules.pending(NOW)], ['toolu_1'])
        self.assert_kept(*created), self.assert_kept(*woken)

    def test_an_antigravity_timer_takes_the_form_that_claude_can_hold(self):
        """Claude has room for one wake-up. The cancel must name the form its timer got, and a timer that ended must not start
        again in the new session, which nothing in the written rows would show."""
        ctx = Context(harness='agy', at=NOW)
        made = lambda name, outcome='scheduled', **args: write(
            nt.SchedulePromptArgs(prompt='Look.', **args), nt.SchedulePromptDetail(outcome=outcome, schedule_id=name), ctx=ctx,
            call_id=f'call-{name}')[0][0]
        first, second = made('t1', delay_seconds=600), made('t2', delay_seconds=600)
        hourly, over = made('t3', cron='0 * * * *', exact_timing=True), made('t4', 'cancelled_early', delay_seconds=7200)
        self.assertEqual([step.name for step in (first, second, hourly, over)], ['ScheduleWakeup', *['CronCreate'] * 3])
        self.assertIn('(in 600s)', first.result.content)
        self.assertEqual((second.input['recurring'], hourly.input['recurring']), (False, True))
        self.assertEqual(len(ctx.losses()), 2)  # its exact timing, and how the last one ended
        self.assertEqual([each.schedule_id for each in ctx.schedules.pending(NOW)], ['t1', 't2', 't3'])
        for name, tool, text in (('t1', 'ScheduleWakeup', 'cancelled 1 pending wakeup(s)'), ('t2', 'CronDelete', 'Cancelled job ')):
            (step,), _ = write(nt.CancelScheduleArgs(schedule_id=name), nt.CancelScheduleDetail(outcome='cancelled'), ctx=ctx)
            self.assertEqual(step.name, tool)
            self.assertIn(text, step.result.content)
        self.assertEqual(step.input['id'], second.result.structured['id'])
        self.assertEqual([each.schedule_id for each in ctx.schedules.pending(NOW)], ['t3'])

    def test_a_timer_that_was_refused_is_not_pending(self):
        ctx = Context(harness='agy', at=NOW)
        (step,), _ = write(nt.SchedulePromptArgs(prompt='Look.', cron='0 * * * *'), None, ctx=ctx,
                           interruption=nt.Interruption(kind='rejected', by='user'))
        self.assertEqual((step.name, step.result.is_error, ctx.schedules.pending(NOW)), ('CronCreate', True, []))

    def test_a_launch_is_kept_though_the_model_wrote_its_flag_as_a_text(self):
        """The flag must reach another harness as a flag, and the prompt must not be stored again for it."""
        given = {'description': 'Audit', 'subagent_type': 'Plan', 'prompt': 'Look at all of it.', 'run_in_background': 'true'}
        notice = agents.render_spawn(given, agents.SpawnResult('launched', 'a1', '/tmp/a1.output'))
        ctx = Context(at=NOW)
        call, result = read('Agent', given, notice, ctx=ctx)
        self.assertIs(call.arguments.background, True)
        self.assertNotIn('Look at', json.dumps(call.native.to_json()))
        self.assertEqual((ctx.tasks['a1'].kind, ctx.tasks['a1'].title), ('agent', 'Audit'))
        self.assert_kept('Agent', given, notice)

    def test_a_report_is_the_content_without_claudes_words_around_it(self):
        """Another harness gets the subagent's answer, and Claude must get its frame back, which keeps a report from passing for the
        harness's words."""
        given = {'description': 'Audit', 'subagent_type': 'general-purpose', 'prompt': 'Look.'}
        done = agents.SpawnResult('completed', 'a1', tokens=5, tool_uses=2, duration_ms=900, report=('All good.\n\nReally.',),
                                  note='It ran 2 tools.', layout='framed')
        native = agents.render_spawn(given, done)
        _, result, _ = self.assert_kept('Agent', given, native)
        self.assertEqual([part.text for part in result.content], ['All good.\n\nReally.'])
        sent = agents.SendResult('replied', agents.REPLY_FOLLOWS, {'ref': 'r', 'id': 'a1', 'name': 'audit'}, 'a1', reply='Yes.')
        native = agents.render_send({}, sent)
        _, result, _ = self.assert_kept('SendMessage', {'to': 'audit', 'message': 'Sure?'}, native)
        self.assertEqual(result.content[0].text, 'Yes.')

    def test_what_claude_adds_to_a_message_for_its_hooks_is_dropped(self):
        """Claude sends the model's own arguments, which it stores beside the call. A row that a compaction stored again has none,
        and then the model is sent the added fields too."""
        given = {'to': 'audit', 'message': 'Go on.'}
        native = agents.render_send(given, agents.SendResult('queued', 'Message queued for delivery to audit at its next tool round.'))
        added = {**given, 'type': 'message', 'recipient': 'audit', 'content': 'Go on.'}
        call, result = read('SendMessage', added, native, wire=given)
        step, = registry.write(call, result, Context())
        self.assertEqual((step.input, step.wire), (given, given))
        self.assert_kept('SendMessage', added, native)

    def test_one_call_for_several_agents_becomes_one_each(self):
        sealed = nt.OpaquePayload(format='codex', data=b'sealed', harness='codex')
        two = tuple(nt.SpawnedAgent(agent_id=name) for name in ('x1', 'x2'))
        steps, lost = write(nt.SpawnAgentArgs(prompt_opaque=sealed, label='Audit', count=2, model='fast', background=True),
                            nt.SpawnAgentDetail(outcome='launched', agents=two), 'agy')
        self.assertEqual([step.input['prompt'] for step in steps], [agents.LOST_PROMPT] * 2)
        self.assertEqual([f'agentId: x{number}' in step.result.content[0]['text'] for number, step in enumerate(steps, 1)], [True] * 2)
        self.assertNotIn('model', steps[0].input)
        self.assertEqual(len(lost), 2)  # the model and the prompt
        steps, _ = write(nt.StopAgentArgs(targets=('x1', 'x2')), nt.StopAgentDetail(outcome='stopped'))
        self.assertEqual([step.input for step in steps], [{'task_id': 'x1'}, {'task_id': 'x2'}])
        for args in (nt.StopAgentArgs(all=True), nt.SendAgentMessageArgs(broadcast='children', message='Stop.')):
            (step,), _ = write(args, None, 'agy')
            self.assertEqual(step.name, args.tool_name)

    def test_a_servers_items_are_parts_and_claudes_lines_for_them_come_back(self):
        """Another harness writes a resource or a saved file in its own way, so it must not get Claude's line about one."""
        picture = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'iVBORw0KGgo='}}
        lines = ('[Resource from notes at n://1] First.', '[Resource from notes at n://2] Binary content (application/zip, 1.5KB) saved '
                 'to /t/2.zip', '[Audio from notes] Binary content (audio/wav, 20 bytes) saved to /t/3.wav', '[Resource link: Plan] '
                 'n://4 (The plan)', '[Resource from notes at n://5] ', 'Plain.', '[Resource from other at n://6] Not its own.', '')
        blocks = [{'type': 'text', 'text': line} for line in lines]
        blocks.insert(5, picture)
        _, result, _ = self.assert_kept('mcp__notes__find', {'q': 1}, Native(blocks, None, blocks))
        self.assertEqual([part.kind for part in result.content],
                         ['resource', 'resource', 'audio', 'resource_link', 'resource', 'text', 'text', 'text'])
        self.assertEqual((result.content[1].size_bytes, result.content[4].mime_type), (1536, 'image/png'))
        meta = {'structuredContent': {'a': None}, '_meta': {'b': 1}, 'opensMcpApp': True}
        native = Native('{"a":null}', False, '{"a":null}', {'mcpMeta': meta})
        _, result, step = self.assert_kept('mcp__notes__find', {}, native)
        self.assertEqual((result.detail.structured_content, step.result.row), ({'a': None}, {'mcpMeta': meta}))

    def test_what_only_claudes_screen_showed_is_left_out_and_told(self):
        """The model got the text alone. The pictures beside it can be megabytes, in every stored transcript."""
        ctx = Context()
        shown = [{'type': 'text', 'text': 'A page.'}, {'type': 'image', 'source': {'data': 'x' * 900}}]
        _, result = read('mcp__notes__find', {}, Native('A page.', False, shown), ctx=ctx)
        self.assertLess(result.native.byte_size, 50)
        self.assertEqual(len(ctx.losses()), 1)

    def test_calls_to_servers_from_another_harness(self):
        args = nt.McpCallArgs(server='codex_apps', tool='find', connector_name='Google Drive', arguments={'q': 1})
        (step,), _ = write(args, nt.McpCallDetail(outcome='ok', structured_content={'n': 2}))
        self.assertEqual((step.name, step.result.content), ('mcp__Google_Drive__find', '{"n":2}'))
        (step,), _ = write(args, nt.McpCallDetail(outcome='tool_error'), content=text('No such file.'))
        self.assertEqual((step.result.content, step.result.is_error), ('No such file.', True))
        (step,), _ = write(args, nt.McpCallDetail(outcome='backgrounded', task_id='t9'))
        self.assertIn('in the background as task t9', step.result.content)
        self.assertNotIn('still running after', step.result.content)  # nobody said for how long
        (step,), _ = write(args, interruption=nt.Interruption(kind='timed_out'))
        self.assertEqual((step.result.content, step.result.is_error), ('Timed out', True))
        (step,), _ = write(nt.McpCallArgs(tool='find', arguments={}), nt.McpCallDetail(outcome='ok'), content=text('x'))
        self.assertEqual(step.name, 'mcp_call')  # no server is named

    def test_claudes_own_tools_for_servers_come_back(self):
        listed = [{'uri': 'n://1', 'name': 'One', 'mimeType': 'text/plain', 'server': 'notes'}]
        piece = {'contents': [{'uri': 'n://1', 'mimeType': 'application/zip', 'blobSavedTo': '/t/1.zip',
                               'text': '[Resource from notes at n://1] Binary content (application/zip, 1.5KB) saved to /t/1.zip'}]}
        states = {'ready': False, 'connected': ['a'], 'failed': ['b'], 'stillPending': [], 'needsAuth': [], 'disabled': [], 'unknown': []}
        for name, given, native in (
            ('ListMcpResourcesTool', {'server': 'notes'}, Native(to_json(listed), None, listed)),
            ('ReadMcpResourceTool', {'server': 'notes', 'uri': 'n://1'}, Native(to_json(piece), None, piece)),
            ('mcp__notes__authenticate', {}, Native('Open this link.', None, {'message': 'Open this link.'})),
            ('mcp__notes__complete_authentication', {'callback_url': 'http://x'}, Native('Signed in.', None, {'message': 'Signed in.'})),
            ('request_computer', {}, Native('It is on.', None, {'message': 'It is on.'})),
            ('McpTaskCheck', {'task_id': 'k1'}, Native('No such task.', True, 'Error: No such task.')),
            ('WaitForMcpServers', {'servers': ['a', 'b']}, Native(
                'ready: false\nConnected (their tools are now available — call them directly): a\nFailed to connect: b', True, states)),
            ('SearchMcpRegistry', {'keywords': ['k']}, Native('{"results":[]}', None, {'results': []})),
        ):
            with self.subTest(name=name):
                call, result, _ = self.assert_kept(name, given, native)
                self.assertNotEqual(call.tool, 'other_tool')
                self.assertNotEqual(result.detail.outcome, 'raw')

    def test_a_call_that_claude_has_no_words_for_becomes_a_foreign_pair(self):
        """Claude's text can need a value that nobody stated. An error there would stop the conversion of a whole conversation,
        and what was lost on the way to it isn't true of the pair."""
        for args, detail in (
            (nt.SchedulePromptArgs(prompt='Look.', exact_timing=True), nt.SchedulePromptDetail(outcome='scheduled')),
            (nt.PlanModeArgs(action='exit', plan='Do it.'), nt.PlanModeDetail(outcome='submitted')),
            *((nt.TaskBoardArgs(action=action, task_id='3'), nt.TaskBoardDetail(outcome='refused')) for action in (
                'create', 'update', 'get', 'list')),
            (nt.PlanModeArgs(action='exit', plan='Do it.', reason='Why.'), nt.PlanModeDetail(outcome='entered')),
        ):
            (step,), lost = write(args, detail, 'agy')
            self.assertEqual((step.name, step.result.content), (args.tool_name, detail.outcome))
            self.assertEqual(lost, (f"{args.tool_name}: Claude's own form is left out",))
            (step,), _ = write(args, interruption=nt.Interruption(kind='rejected', by='user'), harness='agy')
            self.assertTrue(step.result.is_error)

    def test_an_outcome_is_not_told_as_another_one(self):
        """Claude's texts take a fact for granted that another harness may not have stored. The nearest text would then tell the next
        model something false, as that a task is gone that was only refused."""
        question = nt.QuestionItem(question='Q?', options=(nt.QuestionOption(label='A'),))
        for args, detail in (
            (nt.AskQuestionArgs(questions=(question,)), nt.AskQuestionDetail(outcome='answered')),
            (nt.NotifyUserArgs(message='x'), nt.NotifyUserDetail(outcome='sent')),
            (nt.NotifyUserArgs(message='x'), nt.NotifyUserDetail(outcome='not_sent')),
            (nt.PlanModeArgs(action='enter'), nt.PlanModeDetail(outcome='exited')),
            (nt.SetGoalArgs(objective='x'), nt.SetGoalDetail(outcome='refused')),
            (nt.SendAgentMessageArgs(to='a', message='x'), nt.SendAgentMessageDetail(outcome='partial')),
            (nt.SendAgentMessageArgs(to='a', message='x'), nt.SendAgentMessageDetail(outcome='replied')),
            (nt.LoadSkillArgs(name='x'), nt.LoadSkillDetail(outcome='refused')),
            (nt.McpCallArgs(server='s', tool='t'), nt.McpCallDetail(outcome='backgrounded')),
        ):
            (step,), _ = write(args, detail, 'agy')
            self.assertEqual((step.name, step.result.content), (args.tool_name, detail.outcome))
        for args in (nt.TaskBoardArgs(action='get', task_id='3'), nt.TaskBoardArgs(action='list')):
            (step,), _ = write(args, nt.TaskBoardDetail(outcome='refused'), 'agy', content=text('Not yours.'))
            self.assertEqual(step.result.content, 'Not yours.')
        (step,), _ = write(nt.StopAgentArgs(targets=('a',)), nt.StopAgentDetail(outcome='unconfirmed'))
        self.assertEqual(json.loads(step.result.content)['message'], 'Task a is not known to have stopped.')

    def test_a_plan_is_found_in_the_call_when_the_answer_only_approves_it(self):
        (step,), _ = write(nt.PlanModeArgs(action='exit', plan='Do it.'), nt.PlanModeDetail(outcome='approved'), 'agy')
        self.assertTrue(step.result.content.endswith('## Approved Plan:\nDo it.'))
        (step,), _ = write(nt.PlanModeArgs(action='exit'), nt.PlanModeDetail(outcome='approved'), 'agy')
        self.assertEqual(step.result.content, 'User has approved exiting plan mode. You can now proceed.')
        (step,), _ = write(nt.PlanModeArgs(action='exit', plan='Do it.'), nt.PlanModeDetail(outcome='edited'), 'agy')
        self.assertEqual((step.name, step.result.content), ('plan_mode', 'edited'))  # the call has the plan before the edit

    def test_every_name_of_a_server_and_its_tool_is_one_that_claude_splits(self):
        """A name that doesn't split is taken for a tool nobody knows, and one over 64 characters is refused by the API."""
        names = ('notes', 'a' * 50, 'a' * 90, '日本語', '📁', '__', '__x', 'Google Drive', 'b' * 50 + 'c')
        made = {(server, tool): mcp.join_name(server, tool) for server in names for tool in names}
        for (server, tool), name in made.items():
            self.assertRegex(name, '^[a-zA-Z0-9_-]{1,64}$')
            self.assertEqual(canonical(name), MCP, name)
            (step,), _ = write(nt.McpCallArgs(server=server, tool=tool), nt.McpCallDetail(outcome='ok'), content=text('x'))
            self.assertEqual((step.name, step.result.content), (name, 'x'))
        self.assertEqual(len(set(made.values())), len(made))
        self.assertEqual(made['notes', 'notes'], 'mcp__notes__notes')

    def test_a_search_names_the_tools_as_their_calls_are_named(self):
        """Claude shows the model a found tool only by its name."""
        found = tuple(nt.ToolSearchMatch(name=name) for name in ('mcp__notes__add', 'mcp__codex_apps__drive__find', 'web.run', 'wait'))
        (step,), _ = write(nt.ToolSearchArgs(query='x'), nt.ToolSearchDetail(outcome='ok', tools=found))
        self.assertEqual([block['tool_name'] for block in step.result.content],
                         ['mcp__notes__add', 'mcp__drive__find', 'web_run', 'codex_wait'])

    def test_an_agent_is_not_said_to_have_stopped_when_it_may_run_on(self):
        """The next model would take a running agent for a stopped one, or an undelivered message for a delivered one."""
        args = nt.StopAgentArgs(targets=('x1', 'x2'))
        ctx = Context(harness='agy')
        ctx.tasks['x2'] = Task('c0', 'agent', 'Audit')
        steps, _ = write(args, nt.StopAgentDetail(outcome='partial', stopped_names=('Audit',)), ctx=ctx, content=text('x1 is\nbusy.'))
        said = [json.loads(step.result.content)['message'] for step in steps]
        self.assertEqual(said[0], 'Task x1 is not known to have stopped. Stopped: Audit. x1 is busy.')
        self.assertTrue(said[1].startswith('Successfully stopped task: x2'))
        (step,), _ = write(nt.SendAgentMessageArgs(to='audit', message='Go.'), nt.SendAgentMessageDetail(outcome='failed'), 'agy')
        self.assertEqual(json.loads(step.result.content[0]['text']),
                         {'success': False, 'message': 'The message was not delivered to audit.'})
        (step,), _ = write(nt.ListAgentsArgs(), nt.ListAgentsDetail(outcome='ok'))
        self.assertEqual(step.result.content, 'No agents were listed.')  # Codex doesn't always store the list

    def test_a_launch_without_a_name_does_not_invite_a_message(self):
        (step,), _ = write(nt.SpawnAgentArgs(prompt='Look.', background=True), nt.SpawnAgentDetail(outcome='launched'))
        self.assertNotIn('SendMessage', step.result.content[0]['text'])
        (step,), _ = write(nt.SpawnAgentArgs(prompt='Look.'), nt.SpawnAgentDetail(outcome='completed'), content=text('Good.'))
        self.assertEqual([block['text'] for block in step.result.content], ['Good.'])

    def test_no_bytes_and_no_sealed_payload_reach_the_model_at_any_depth(self):
        """In base64 a picture is a text of megabytes."""
        sealed = nt.OpaquePayload(format='agy', data=b'sealed', harness='agy')
        picture = nt.ImagePart(mime_type='image/png', data=b'\x89PNG', path='/t/1.png')
        (step,), lost = write(nt.SendAgentMessageArgs(broadcast='children', message_parts=(*text('a'), picture, sealed)), None, 'agy')
        self.assertEqual(step.input['message_parts'], [{'kind': 'text', 'text': 'a'}, {
            'kind': 'image', 'mime_type': 'image/png', 'left_out': '4 bytes', 'path': '/t/1.png'}])
        self.assertEqual(len(lost), 2)

    def test_a_script_that_stays_one_keeps_the_id_a_later_wait_names(self):
        """Codex's wait gives only the ID of a cell. The model must have met it before, as Codex said it."""
        actions = tuple(nt.ScriptAction(call=nt.ToolCall(call_id=f'n{number}', arguments=nt.ShellArgs(command='ls')), result=nt.ToolResult(
            call_id=f'n{number}', detail=nt.ShellDetail(state='completed'), content=text('never shown'))) for number in (1, 2))
        for detail, content, said in (
            (nt.RunScriptDetail(outcome='running', cell_id='7', wall_time_ms=10_040, actions=actions), text('half'),
             'Script running with cell ID 7\nWall time 10.0 seconds\nOutput:\nhalf'),
            (nt.RunScriptDetail(outcome='completed'), (), 'Script completed\nOutput:'),
            (nt.RunScriptDetail(outcome='failed', cell_id='7'), text('Script error:', 'no x'), 'Script failed\nOutput:\nScript error:\nno x'),
        ):
            (step,), lost = write(nt.RunScriptArgs(source='x()'), detail, content=content)
            self.assertEqual((step.name, step.input, step.result.content), ('run_script', {'source': 'x()'}, said))
            self.assertEqual(lost, ('run_script: actions is left out',) if detail.actions else ())
        (step,), _ = write(nt.TaskControlArgs(action='poll', task_id='7', script=True), nt.TaskControlDetail(
            outcome='ok', state='running'), content=text('more'))
        self.assertEqual((step.name, step.input['task_id']), ('task_control', '7'))

    def test_what_claude_has_no_place_for_is_told(self):
        agent = nt.SpawnedAgent(agent_id='a1', nickname='Ada')
        option = nt.QuestionOption(label='A')
        for args, detail, name in (
            (nt.SpawnAgentArgs(prompt='x'), nt.SpawnAgentDetail(outcome='launched', agents=(agent,)), 'nickname'),
            (nt.SendAgentMessageArgs(to='a', message='x'), nt.SendAgentMessageDetail(outcome='sent', submission_id='s'), 'submission_id'),
            (nt.StopAgentArgs(targets=('a',)), nt.StopAgentDetail(outcome='stopped', previous_status='idle'), 'previous_status'),
            (nt.ListAgentsArgs(), nt.ListAgentsDetail(outcome='ok', agents=(nt.AgentRecord(id='a', transcript_path='/t'),)), 'transcript_path'),
            (nt.McpCallArgs(server='s', tool='t'), nt.McpCallDetail(outcome='backgrounded', task_id='t', log_path='/l'), 'log_path'),
            (nt.SchedulePromptArgs(prompt='x', cron='0 * * * *'), nt.SchedulePromptDetail(outcome='scheduled', log_path='/l'), 'log_path'),
            (nt.AskQuestionArgs(questions=(nt.QuestionItem(question='Q?', options=(option,)),)), nt.AskQuestionDetail(
                outcome='timeout', answers=(nt.QuestionAnswer(question_index=0, selected=('A',)),)), 'outcome'),
        ):
            _, lost = write(args, detail, 'agy')
            self.assertEqual(lost, (f'{args.tool_name}: {name} is left out',))
        _, lost = write(nt.McpReadResourceArgs(server='s', uri='n://1'), nt.McpReadResourceDetail(outcome='ok'), content=(
            nt.ResourcePart(uri='n://1', mime_type='image/png', data=b'\x89PNG'),))
        self.assertEqual(len(lost), 1)

    def test_input_that_is_no_object_is_kept(self):
        call, result = read('TaskList', 'all', Native('No tasks found', None, MISSING))
        self.assertEqual((call.tool, call.arguments.arguments), ('other_tool', 'all'))
        step, = registry.write(call, result, Context())
        self.assertEqual((step.name, step.input), ('TaskList', {'input': 'all'}))  # the API takes nothing but an object

    def test_a_result_that_would_come_back_otherwise_is_kept_as_it_is(self):
        """The model would be sent a changed conversation, and nothing but this look at the written result would tell."""
        given, native = {'taskId': '3', 'status': 'completed'}, Native('Updated task #3 status', None, {})
        parse, _ = registry.RESULTS['TaskUpdate']
        with patch.dict(registry.RESULTS, TaskUpdate=(parse, lambda given, record: Native('Another text'))):
            call, result = read('TaskUpdate', given, native)
        self.assertEqual((result.detail.outcome, result.content[0].text), ('raw', 'Updated task #3 status'))


if __name__ == '__main__':
    unittest.main()
