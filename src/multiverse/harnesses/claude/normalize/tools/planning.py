"""The texts Claude writes for checklists, the task board, plan mode and goals, both ways."""
from dataclasses import dataclass
from functools import partial
import re

from ..... import normalized_transcript as nt
from ..results import Failure, Interruption, Native, text_of
from ..wording import Wording, first

# --- TodoWrite ---

CHECKLIST_SAVED = ('Todos have been modified successfully. Ensure that you continue to use the todo list to track your progress. '
                   'Please proceed with the current tasks if applicable')


@dataclass(frozen=True)
class ChecklistSaved:
    old_items: tuple | None = None  # the checklist before this call, as Claude's `todos`; None when the row doesn't say


def parse_checklist(call_input, native):
    if native.is_error or native.text != CHECKLIST_SAVED:
        return None
    known = native.structured if isinstance(native.structured, dict) else {}
    return ChecklistSaved(None if known.get('oldTodos') is None else tuple(known['oldTodos']))


def render_checklist(call_input, record):
    return Native(CHECKLIST_SAVED, structured={'oldTodos': list(record.old_items or ()),
                                               'newTodos': list(call_input.get('todos') or ())})


# --- TaskCreate, TaskUpdate, TaskGet, TaskList ---

TASK_CREATED = Wording(
    'Task #{id:word} created successfully: {subject}{?app_keeps_statuses}\n\nThe app marks these items in progress and checks '
    "them off by itself as the work gets done, so you don't need to call TaskUpdate to change their status. Use it to rename "
    'or delete an item.{/app_keeps_statuses}')
TASK = Wording('Task #{id:word}: {subject}\nStatus: {status:word}\nDescription: {description}'
               '{?blocked_by}\nBlocked by: {blocked_by:line}{/blocked_by}{?blocks}\nBlocks: {blocks:line}{/blocks}')
TASK_UPDATED = Wording(
    'Updated task #{id:word} {fields:line}{?error}\n\n{error}{/error}{?unblocked}\n\nTask completed. Call TaskList now to find '
    'your next available task or see if your work unblocked others.{/unblocked}')
NO_TASK, NO_TASKS = 'Task not found', 'No tasks found'
TASK_ROW = Wording('#{id:word} [{status:word}] {shown:line}{?blocked_by} [blocked by {blocked_by:line}]{/blocked_by}')
_REFUSED = ' was refused and the task list did not change. '


@dataclass(frozen=True)
class Task:
    id: str
    subject: str | None = None
    status: str | None = None
    description: str | None = None
    owner: str | None = None
    blocks: tuple = ()
    blocked_by: tuple = ()


@dataclass(frozen=True)
class BoardResult:
    """What a Task tool answered."""
    outcome: str  # 'ok', 'not_found', 'refused'
    task_id: str | None = None
    task: Task | None = None
    tasks: tuple | None = None
    updated_fields: tuple | None = None
    status_change: dict | None = None
    app_keeps_statuses: bool = False
    text: str | None = None  # why the board didn't change, or the part of an update that failed
    unblocked: bool = False  # whether Claude says to look for the next task


_IDS = re.compile(r'#\w+(?:, #\w+)*')


def _numbers(text):
    return () if text is None else tuple(part.removeprefix('#') for part in text.split(', '))


def _hashes(ids):
    return ', '.join(f'#{each}' for each in ids) or None


def _refusal(native):
    text = native.text
    return BoardResult('refused', text=text) if text and _REFUSED in text and not native.is_error else None


def parse_task_create(call_input, native):
    if native.is_error or native.text is None or (fields := TASK_CREATED.parse(native.text)) is None:
        return _refusal(native)
    if fields['subject'] != call_input.get('subject', fields['subject'].split('\n')[0]):
        return None  # what follows the subject is a note in other words
    return BoardResult('ok', fields['id'], Task(fields['id'], fields['subject']),
                       app_keeps_statuses=fields['app_keeps_statuses'])


def render_task_create(call_input, record):
    if record.outcome == 'refused':
        return Native(record.text)
    return Native(TASK_CREATED.render(id=record.task.id, subject=record.task.subject,
                                      app_keeps_statuses=record.app_keeps_statuses),
                  structured={'task': {'id': record.task.id, 'subject': record.task.subject,
                                       'description': call_input.get('description', '')}})


def parse_task_get(call_input, native):
    if native.is_error or native.text is None:
        return None
    if native.text == NO_TASK:
        return BoardResult('not_found', call_input.get('taskId'))
    known = native.structured.get('task') if isinstance(native.structured, dict) else None
    if known is not None:
        task = Task(known['id'], known['subject'], known['status'], known['description'], blocks=tuple(known['blocks']),
                    blocked_by=tuple(known['blockedBy']))
        record = BoardResult('ok', task.id, task)
        return record if render_task_get(call_input, record).text == native.text else None
    if (fields := TASK.parse(native.text)) is None:
        return None
    description, blocked_by, blocks = fields['description'], fields['blocked_by'], fields['blocks']
    if blocks is not None and not _IDS.fullmatch(blocks):  # the description's own last line
        return None
    if blocked_by is not None and not _IDS.fullmatch(blocked_by):
        description, blocked_by = f'{description}\nBlocked by: {blocked_by}', None
    task = Task(fields['id'], fields['subject'], fields['status'], description, blocks=_numbers(blocks),
                blocked_by=_numbers(blocked_by))
    return BoardResult('ok', task.id, task)


def render_task_get(call_input, record):
    task = record.task
    if record.outcome == 'refused':
        return Native(record.text)
    if record.outcome == 'not_found':
        return Native(NO_TASK, structured={'task': None})
    text = TASK.render(id=task.id, subject=task.subject, status=task.status, description=task.description,
                       blocks=_hashes(task.blocks), blocked_by=_hashes(task.blocked_by))
    return Native(text, structured={'task': {
        'id': task.id, 'subject': task.subject, 'description': task.description, 'status': task.status,
        'blocks': list(task.blocks), 'blockedBy': list(task.blocked_by)}})


def parse_task_update(call_input, native):
    if native.is_error or native.text is None:
        return None
    known = native.structured if isinstance(native.structured, dict) else {}
    if native.text == NO_TASK:
        return BoardResult('not_found', call_input.get('taskId'))
    if (fields := TASK_UPDATED.parse(native.text)) is None:
        return _refusal(native)
    if fields['error'] != known.get('error'):  # only the row tells a failure from a hint in other words
        return None
    return BoardResult('ok', fields['id'], updated_fields=tuple(fields['fields'].split(', ')) if fields['fields'] else (),
                       status_change=known.get('statusChange'), text=fields['error'], unblocked=fields['unblocked'])


def render_task_update(call_input, record):
    structured = {'success': record.outcome == 'ok', 'taskId': record.task_id,
                  'updatedFields': list(record.updated_fields or ())}
    if record.outcome == 'refused':
        return Native(record.text, structured={**structured, 'error': record.text})
    if record.outcome == 'not_found':
        return Native(NO_TASK, structured={**structured, 'error': NO_TASK})
    if record.text is not None:
        structured['error'] = record.text
    if record.status_change is not None:
        structured['statusChange'] = record.status_change
    return Native(TASK_UPDATED.render(id=record.task_id, fields=', '.join(record.updated_fields or ()), error=record.text,
                                      unblocked=record.unblocked), structured=structured)


def parse_task_list(call_input, native):
    """A row shows an owner in brackets after the subject. Only `toolUseResult` tells one from a subject that ends in
    brackets, so without it they stay together as the subject."""
    if native.is_error or native.text is None:
        return None
    if native.text == NO_TASKS:
        return BoardResult('ok', tasks=())
    if isinstance(native.structured, dict):
        tasks = [Task(task['id'], task['subject'], task['status'], owner=task.get('owner'), blocked_by=tuple(task['blockedBy']))
                 for task in native.structured['tasks']]
    else:
        rows = [TASK_ROW.parse(line) for line in native.text.split('\n')]
        if None in rows:
            return None
        tasks = [Task(row['id'], row['shown'], row['status'], blocked_by=_numbers(row['blocked_by'])) for row in rows]
    record = BoardResult('ok', tasks=tuple(tasks))
    return record if render_task_list(call_input, record).text == native.text else None


def render_task_list(call_input, record):
    if record.outcome == 'refused':
        return Native(record.text)
    rows = [TASK_ROW.render(id=task.id, status=task.status, blocked_by=_hashes(task.blocked_by),
                            shown=task.subject if task.owner is None else f'{task.subject} ({task.owner})')
            for task in record.tasks]
    return Native('\n'.join(rows) or NO_TASKS, structured={'tasks': [
        {'id': task.id, 'subject': task.subject, 'status': task.status, 'blockedBy': list(task.blocked_by),
         **({} if task.owner is None else {'owner': task.owner})} for task in record.tasks]})


# --- EnterPlanMode, ExitPlanMode ---

ENTERED = 'Entered plan mode. You should now focus on exploring the codebase and designing an implementation approach.'
_READ_ONLY = '\n\nRemember: DO NOT write or edit any files yet. This is a read-only exploration and planning phase.'
IN_PLAN_MODE = Wording('{message:line}' + _READ_ONLY, {
    '2.1.341': '{message:line}\n\nIn plan mode, you should:\n1. Thoroughly explore the codebase to understand existing patterns\n2. '
               'Identify similar features and architectural approaches\n3. Consider multiple approaches and their trade-offs\n'
               '4. Use AskUserQuestion if you need to clarify the approach\n5. Design a concrete implementation strategy\n6. '
               'When ready, use ExitPlanMode to present your plan for approval' + _READ_ONLY})
PLAN_ANSWERS = {
    'approved': Wording(
        'User has approved your plan. You can now start coding. Start with updating your todo list if applicable{?file_path}\n\n'
        'Your plan has been saved to: {file_path:line}\nYou can refer back to it if needed during implementation.{/file_path}'
        '{?edit_not_saved}\n\nThe edit could not be saved to the plan file, so work from the text below.{/edit_not_saved}'
        '{?may_spawn}\n\nIf this plan can be broken down into multiple independent tasks, consider spawning named teammates '
        'with the Agent tool (pass a `name`) to parallelize the work.{/may_spawn}\n\n## Approved Plan{?edited} (edited by '
        'user){/edited}:\n{plan}'),
    'submitted': Wording(
        'Your plan has been submitted to the team lead for approval.\n\nPlan file: {file_path:line}\n\n**What happens next:**\n'
        '1. Wait for the team lead to review your plan\n2. You will receive a message in your inbox with approval/rejection\n'
        '3. If approved, you can proceed with implementation\n4. If rejected, refine your plan based on the feedback\n\n'
        '**Important:** Do NOT proceed until you receive approval. Check your inbox for response.\n\nRequest ID: '
        '{request_id:line}'),
    'approved_for_agent': Wording('User has approved the plan. There is nothing else needed from you now. Please respond with '
                                  '"ok"'),
    'exited': Wording('User has approved exiting plan mode. You can now proceed.'),
}


@dataclass(frozen=True)
class PlanAnswer:
    """What `EnterPlanMode` or `ExitPlanMode` answered. A plan the person turned down is a rejection: see `results`."""
    outcome: str  # 'entered', 'approved', 'edited', 'submitted', 'exited'
    message: str | None = None  # `EnterPlanMode`'s first sentence
    plan: str | None = None
    file_path: str | None = None
    request_id: str | None = None
    is_agent: bool = False
    may_spawn: bool = False  # whether Claude suggests teammates for the work
    edit_not_saved: bool = False
    edition: str | None = None


def parse_plan_enter(call_input, native):
    if native.is_error or native.text is None or (fields := IN_PLAN_MODE.parse(native.text)) is None:
        return None
    return PlanAnswer('entered', **fields)


def render_plan_enter(call_input, record):
    message = record.message or ENTERED
    return Native(IN_PLAN_MODE.render(record.edition, message=message), structured={'message': message})


def parse_plan_exit(call_input, native):
    if native.is_error or native.text is None or (found := first(PLAN_ANSWERS, native.text)) is None:
        return None
    form, fields = found
    if form == 'approved_for_agent':
        return PlanAnswer('approved', is_agent=True)
    if fields.pop('edited', False):
        form = 'edited'
    return PlanAnswer(form, **fields)


def render_plan_exit(call_input, record):
    form, fields = record.outcome, {}
    if record.is_agent:
        form = 'approved_for_agent'
    elif form == 'submitted':
        fields = {'file_path': record.file_path, 'request_id': record.request_id}
    elif form in ('approved', 'edited'):
        form, fields = 'approved', {'file_path': record.file_path, 'edited': form == 'edited', 'plan': record.plan,
                                    'may_spawn': record.may_spawn, 'edit_not_saved': record.edit_not_saved}
    structured = {'plan': record.plan, 'isAgent': record.is_agent}
    for name, value in (('filePath', record.file_path), ('requestId', record.request_id),
                        ('hasTaskTool', record.may_spawn or None), ('planWasEdited', record.outcome == 'edited' or None),
                        ('awaitingLeaderApproval', record.outcome == 'submitted' or None)):
        if value is not None:
            structured[name] = value
    return Native(PLAN_ANSWERS[form].render(**fields), structured=structured)


# --- SetGoal, GetGoal, PauseGoal ---

GOAL_SET = {
    'set': 'The goal is set, without an approval dialog. The user can see it and can clear it with /goal clear. The stop check '
           'applies from your next stop.',
    'proposed': 'Sent the goal proposal to the user for approval. If they approve, any previously set goal ends, the proposed '
                'goal is set, and you will receive a "Goal set" message; until they answer, any previously set goal remains in '
                'effect. A decline is not reported.',
}
GOAL_PAUSED = 'The goal is paused. The stop check will not send you back until the user sends a message.'
NO_GOAL = 'No goal set with /goal or SetGoal is active.'
GOAL = Wording("Session goal: {objective}{?paused}\nIt is paused until the user's next message.{/paused}"
               "{?last_reason}\nThe evaluator's last reason it isn't met: {last_reason}{/last_reason}")


@dataclass(frozen=True)
class GoalResult:
    outcome: str  # 'set', 'proposed', 'ok'
    objective: str | None = None
    status: str | None = None  # 'active', 'paused'
    last_reason: str | None = None


def parse_goal_set(call_input, native):
    for outcome, text in GOAL_SET.items():
        if native.text == text and not native.is_error:
            return GoalResult(outcome, call_input.get('condition'), 'active' if outcome == 'set' else None)
    return None


def render_goal_set(call_input, record):
    return Native(GOAL_SET[record.outcome], structured={'condition': record.objective,
                                                        'askUser': record.outcome == 'proposed'})


def parse_goal_get(call_input, native):
    if native.is_error or native.text is None:
        return None
    if native.text == NO_GOAL:
        return GoalResult('ok')
    if (fields := GOAL.parse(native.text)) is None:
        return None
    known = native.structured if isinstance(native.structured, dict) else {}
    if fields['objective'] != known.get('condition', fields['objective'].split('\n')[0]):
        return None  # what follows the goal is a note in other words
    return GoalResult('ok', fields['objective'], 'paused' if fields['paused'] else 'active', fields['last_reason'])


def render_goal_get(call_input, record):
    structured = {'condition': record.objective}
    if record.objective is None:
        return Native(NO_GOAL, structured=structured)
    if record.last_reason is not None:
        structured['lastReason'] = record.last_reason
    if record.status == 'paused':
        structured['paused'] = True
    return Native(GOAL.render(objective=record.objective, paused=record.status == 'paused', last_reason=record.last_reason),
                  structured=structured)


def parse_goal_pause(call_input, native):
    if native.is_error or native.text != GOAL_PAUSED:
        return None
    known = native.structured if isinstance(native.structured, dict) else {}
    return GoalResult('ok', known.get('condition'), 'paused')


def render_goal_pause(call_input, record):
    return Native(GOAL_PAUSED, structured={'condition': record.objective})


RESULTS = {'TodoWrite': (parse_checklist, render_checklist), 'TaskCreate': (parse_task_create, render_task_create),
           'TaskGet': (parse_task_get, render_task_get), 'TaskUpdate': (parse_task_update, render_task_update),
           'TaskList': (parse_task_list, render_task_list), 'EnterPlanMode': (parse_plan_enter, render_plan_enter),
           'ExitPlanMode': (parse_plan_exit, render_plan_exit), 'SetGoal': (parse_goal_set, render_goal_set),
           'GetGoal': (parse_goal_get, render_goal_get), 'PauseGoal': (parse_goal_pause, render_goal_pause)}


# --- The same as normalized calls and results ---

_PREFIXED = {'skipped': 'completed', 'failed': 'pending'}  # a status Claude lacks -> the one it is written as


def _checklist_args(given, ctx):
    return nt.UpdateChecklistArgs(items=tuple(
        nt.ChecklistItem(title=item['content'], status=item['status'], active_form=item.get('activeForm'))
        for item in given['todos']))


def _checklist_call(args, ctx):
    if args.explanation:
        ctx.lost('update_checklist', 'explanation')
    todos = []
    for item in args.items:
        title, status = item.title, item.status
        if status in _PREFIXED:
            ctx.lost('update_checklist', 'status')
            title, status = f'[{status}] {title}', _PREFIXED[status]
        todos.append({'content': title, 'status': status, 'activeForm': item.active_form or title})
    return 'TodoWrite', {'todos': todos}


_BOARD = {'create': 'TaskCreate', 'update': 'TaskUpdate', 'get': 'TaskGet', 'list': 'TaskList'}
_BOARD_INPUT = {'task_id': 'taskId', 'subject': 'subject', 'description': 'description', 'active_form': 'activeForm',
                'status': 'status', 'add_blocks': 'addBlocks', 'add_blocked_by': 'addBlockedBy', 'owner': 'owner',
                'metadata': 'metadata'}


def _board_args(action, given, ctx):
    values = {name: given[key] for name, key in _BOARD_INPUT.items() if key in given}
    return nt.TaskBoardArgs(action=action, **{name: tuple(value) if isinstance(value, list) else value
                                             for name, value in values.items()})


def _board_call(args, ctx):
    values = {key: getattr(args, name) for name, key in _BOARD_INPUT.items()}
    return _BOARD[args.action], {key: list(value) if isinstance(value, tuple) else value
                                 for key, value in values.items() if value is not None}


def _task_out(task):
    return nt.TaskRecord(id=task.id, subject=task.subject, status=task.status, description=task.description,
                         blocks=task.blocks or None, blocked_by=task.blocked_by or None, owner=task.owner)


def _task_in(task):
    return Task(task.id, task.subject, task.status, task.description, task.owner, task.blocks or (), task.blocked_by or ())


def _board_detail(args, record, ctx):
    detail = nt.TaskBoardDetail(
        outcome=record.outcome, task_id=record.task_id, task=record.task and _task_out(record.task),
        tasks=None if record.tasks is None else tuple(_task_out(task) for task in record.tasks),
        updated_fields=record.updated_fields, status_change=record.status_change,
        app_keeps_statuses=record.app_keeps_statuses or None)
    return detail, () if record.text is None else (nt.TextPart(text=record.text),)


def _board_record(args, detail, parts, ctx):
    return BoardResult(detail.outcome, detail.task_id, detail.task and _task_in(detail.task),
                       None if detail.tasks is None else tuple(_task_in(task) for task in detail.tasks), detail.updated_fields,
                       detail.status_change and dict(detail.status_change), bool(detail.app_keeps_statuses), text_of(parts))


def _plan_exit_args(given, ctx):
    prompts = given.get('allowedPrompts')
    return nt.PlanModeArgs(action='exit', plan=given.get('plan'), file_path=given.get('planFilePath'),
                           allowed_prompts=None if prompts is None else tuple(prompts))


def _plan_call(args, ctx):
    if args.reason:
        ctx.lost('plan_mode', 'reason')
    if args.action == 'enter':
        return 'EnterPlanMode', {}
    given = {'allowedPrompts': None if args.allowed_prompts is None else [dict(each) for each in args.allowed_prompts],
             'plan': args.plan, 'planFilePath': args.file_path}
    return 'ExitPlanMode', {key: value for key, value in given.items() if value is not None}


def _plan_detail(args, record, ctx):
    detail = nt.PlanModeDetail(outcome=record.outcome, plan_was_edited=True if record.outcome == 'edited' else None,
                               is_agent=record.is_agent or None, request_id=record.request_id,
                               awaiting_leader_approval=True if record.outcome == 'submitted' else None)
    return detail, () if record.plan is None else (nt.TextPart(text=record.plan),)


def _plan_record(args, detail, parts, ctx):
    if detail.outcome == 'rejected':
        return Interruption('rejected', 'user', feedback=text_of(parts), started=False)
    if (detail.outcome == 'entered') != (args.action == 'enter'):
        raise ValueError(f'{args.action} is no call that ends as {detail.outcome}')
    if detail.outcome == 'entered':
        return PlanAnswer('entered')
    plan, outcome = text_of(parts), detail.outcome
    if outcome == 'approved' and plan is None and not detail.is_agent:  # the answer may be only that it was approved
        plan = args.plan  # not for an edited one: the call has the plan before the edit, and that one becomes a foreign pair
        outcome = 'exited' if plan is None else outcome
    return PlanAnswer(outcome, plan=plan, file_path=args.file_path, request_id=detail.request_id,
                      is_agent=bool(detail.is_agent))


def _goal(record):
    return None if record.objective is None else nt.GoalRecord(objective=record.objective, status=record.status)


def _goal_set_call(args, ctx):
    if args.token_budget is not None:
        ctx.lost('set_goal', 'token_budget')
    return 'SetGoal', {'condition': args.objective, **({} if args.ask_user is None else {'ask_user': args.ask_user})}


def _goal_update_call(args, ctx):
    """Claude's model can only pause a goal."""
    if args.status == 'complete':
        return None
    if args.status != 'paused':
        ctx.lost('update_goal', 'status')
    return 'PauseGoal', {'reason': args.reason or ''}


def _goal_record(args, detail, parts, ctx):
    goal = detail.goal or nt.GoalRecord()
    for name in ('token_budget', 'tokens_used', 'time_used_seconds', 'created_at', 'updated_at'):
        if getattr(goal, name) is not None:
            ctx.lost(args.tool_name, name)
    if getattr(detail, 'remaining_tokens', None) is not None:
        ctx.lost(args.tool_name, 'remaining_tokens')
    if detail.outcome in ('refused', 'no_goal'):
        return Failure(text_of(parts) or (NO_GOAL if detail.outcome == 'no_goal' else None))
    if goal.status not in (None, 'active', 'paused') and getattr(args, 'status', 'paused') == 'paused':  # else told for the call
        ctx.lost(args.tool_name, 'status')
    objective = goal.objective or getattr(args, 'objective', None)
    status = None if goal.status is None else 'active' if goal.status == 'active' else 'paused'
    return GoalResult(detail.outcome, objective, status, getattr(detail, 'last_reason', None))


def _write_goal(call, result, native, ctx):
    """Claude has no words for a goal that is complete: it would call it paused."""
    goal = result and getattr(result.detail, 'goal', None)
    return None if goal and goal.status == 'complete' else NotImplemented


ARGS = {
    'TodoWrite': _checklist_args, 'EnterPlanMode': lambda given, ctx: nt.PlanModeArgs(action='enter'),
    'ExitPlanMode': _plan_exit_args, **{name: partial(_board_args, action) for action, name in _BOARD.items()},
    'SetGoal': lambda given, ctx: nt.SetGoalArgs(objective=given['condition'], ask_user=given.get('ask_user')),
    'GetGoal': lambda given, ctx: nt.GetGoalArgs(), 'PauseGoal': lambda given, ctx: nt.UpdateGoalArgs(status='paused', reason=given['reason']),
}
CALLS = {'update_checklist': _checklist_call, 'task_board': _board_call, 'plan_mode': _plan_call, 'set_goal': _goal_set_call,
         'get_goal': lambda args, ctx: ('GetGoal', {}), 'update_goal': _goal_update_call}
DETAILS = {
    'update_checklist': (lambda args, record, ctx: (nt.UpdateChecklistDetail(outcome='ok'), ()),
                         lambda args, detail, parts, ctx: ChecklistSaved()),
    'task_board': (_board_detail, _board_record), 'plan_mode': (_plan_detail, _plan_record),
    'set_goal': (lambda args, record, ctx: (nt.SetGoalDetail(outcome=record.outcome, goal=_goal(record)), ()), _goal_record),
    'get_goal': (lambda args, record, ctx: (nt.GetGoalDetail(outcome='ok', goal=_goal(record), last_reason=record.last_reason), ()),
                 _goal_record),
    'update_goal': (lambda args, record, ctx: (nt.UpdateGoalDetail(outcome='ok', goal=_goal(record)), ()), _goal_record),
}
WRITE = {name: _write_goal for name in ('set_goal', 'get_goal', 'update_goal')}
