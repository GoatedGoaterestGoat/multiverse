"""Claude's results for checklists, tasks, plans and goals must read into their parts and build back unchanged."""
import unittest

from claude_texts import check
from multiverse.harnesses.claude.normalize.results import Native
from multiverse.harnesses.claude.normalize.tools import planning
from multiverse.harnesses.claude.normalize.tools.planning import (BoardResult, ChecklistSaved, GoalResult, PlanAnswer, Task)


class PlanningTextTest(unittest.TestCase):
    def test_every_result_goes_both_ways(self):
        """No stored transcript holds most of these, so nothing else would show a text that reads into the wrong part."""
        task = Task('3', 'Fix (the) parser', 'pending', 'Line one\n\nStatus: not this', blocks=('4',), blocked_by=('1', '2'))
        row = Task('3', 'Fix (the) parser', 'pending', owner='worker', blocked_by=('1', '2'))
        plan = {'plan': '# Plan\n\n## Approved Plan:\nnot here', 'file_path': '/p/a plan.md'}
        for name, call_input, record in (
            ('TodoWrite', {'todos': []}, ChecklistSaved(({'content': 'a', 'status': 'pending', 'activeForm': 'b'},))),
            ('TaskCreate', {'subject': 'Fix\nthis'}, BoardResult('ok', '3', Task('3', 'Fix\nthis'), app_keeps_statuses=True)),
            ('TaskCreate', {}, BoardResult('refused', text='TaskCreate was refused and the task list did not change. Ask.')),
            ('TaskGet', {}, BoardResult('ok', '3', task)),
            ('TaskGet', {'taskId': '9'}, BoardResult('not_found', '9')),
            ('TaskUpdate', {}, BoardResult('ok', '3', updated_fields=('status', 'blockedBy'), text='No #9.', unblocked=True,
                                           status_change={'from': 'pending', 'to': 'completed'})),
            ('TaskUpdate', {'taskId': '9'}, BoardResult('not_found', '9')),
            ('TaskList', {}, BoardResult('ok', tasks=(row, Task('4', 'Ship', 'completed')))),
            ('TaskList', {}, BoardResult('ok', tasks=())),
            ('EnterPlanMode', {}, PlanAnswer('entered', planning.ENTERED)),
            ('EnterPlanMode', {}, PlanAnswer('entered', planning.ENTERED, edition='2.1.341')),
            ('ExitPlanMode', {}, PlanAnswer('approved', may_spawn=True, **plan)),
            ('ExitPlanMode', {}, PlanAnswer('edited', plan='Do it.', edit_not_saved=True)),
            ('ExitPlanMode', {}, PlanAnswer('submitted', file_path='/p/plan.md', request_id='r-1')),
            ('ExitPlanMode', {}, PlanAnswer('approved', is_agent=True)),
            ('ExitPlanMode', {}, PlanAnswer('exited')),
            ('SetGoal', {'condition': 'Tests pass'}, GoalResult('set', 'Tests pass', 'active')),
            ('SetGoal', {'condition': 'Tests pass'}, GoalResult('proposed', 'Tests pass')),
            ('GetGoal', {}, GoalResult('ok')),
            ('GetGoal', {}, GoalResult('ok', 'Tests pass', 'paused', 'Two fail.')),
            ('PauseGoal', {}, GoalResult('ok', 'Tests pass', 'paused')),
        ):
            parse, render = planning.RESULTS[name]
            with self.subTest(name, record=record):
                check(self, parse, render, call_input, record)

    def test_an_owner_is_read_only_where_the_row_names_one(self):
        """A subject may end in brackets, and the list shows an owner the same way."""
        text = '#3 [pending] Fix the parser (again)'
        self.assertEqual(planning.parse_task_list({}, Native(text)).tasks[0].subject, 'Fix the parser (again)')
        known = {'id': '3', 'subject': 'Fix the parser', 'status': 'pending', 'owner': 'again', 'blockedBy': []}
        owned = planning.parse_task_list({}, Native(text, structured={'tasks': [known]})).tasks[0]
        self.assertEqual((owned.subject, owned.owner), ('Fix the parser', 'again'))

    def test_a_tasks_own_last_line_is_not_read_as_claudes(self):
        """Claude puts the tasks it waits for under the description, and a description can end in a line like that."""
        text = planning.TASK.render(id='3', subject='Fix', status='pending', description='Wait.\nBlocked by: the review')
        task = planning.parse_task_get({}, Native(text)).task
        self.assertEqual((task.description, task.blocked_by), ('Wait.\nBlocked by: the review', ()))
        self.assertEqual(planning.render_task_get({}, planning.parse_task_get({}, Native(text))).content, text)


if __name__ == '__main__':
    unittest.main()
