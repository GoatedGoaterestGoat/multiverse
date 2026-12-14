"""Codex user-interaction, checklist, goal, clock, subagent and memory tools.

Exposes read(call, output, item, *, ctx) and write(call, result, *, ctx).
Unsupported tools (including notes.*, history.* and V1 resume_agent) return None
so the dispatcher handles fallback or explicit dropping.
"""
from datetime import datetime, timezone
from decimal import Decimal
import json
import re

from multiverse import normalized_transcript as n

from . import calls, display, media, memory_tools, subagent_tools
from .context import Native

MESSAGE_USER_NAMESPACE = 'message_user'
GOALS_NAMESPACE = 'goals'
CLOCK_NAMESPACE = 'clock'

_USER_NAMESPACES = (None, '', 'functions', MESSAGE_USER_NAMESPACE)
_GOAL_NAMESPACES = (None, '', 'functions', GOALS_NAMESPACE)
_DEFAULT_NAMESPACES = (None, '', 'functions')

_SLEEP_OUTPUT = re.compile(
    r'^Wall time: ([0-9]{1,20}\.[0-9]{4}) seconds\n'
    r'(Sleep completed\.|Sleep interrupted by new input\.)$'
)
_CURR_TIME_OUTPUT = re.compile(r'^It is ([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2} UTC)\.$')

_GOAL_STATUS_MAP = {
    'active': 'active',
    'paused': 'paused',
    'blocked': 'blocked',
    'complete': 'complete',
    'completed': 'complete',
    'usageLimited': 'usageLimited',
    'usage_limited': 'usageLimited',
    'budgetLimited': 'budgetLimited',
    'budget_limited': 'budgetLimited',
}
_USER_ERRORS = (
    'request_user_input ',
    'request_user_input_async ',
    'send_message_to_user_async ',
    'questions must not be empty',
    'question titles must not be empty',
    'options must contain at least one non-empty answer',
    'message must not be empty',
    'failed to parse',
)
_PLAN_ERRORS = (
    'update_plan ',
    'failed to parse',
)
_GOAL_REFUSED = 'cannot create a new goal because this thread has an unfinished goal'
_GOAL_NONE = 'cannot update goal because this thread has no goal'
_GOAL_ERRORS = (
    'Goal tools require a persistent thread',
    'failed to read goal:',
    'failed to create goal:',
    'failed to update goal:',
    'failed to account goal progress:',
    'goal objective must ',
    'goal budgets must ',
    'goal token budget ',
    'update_goal can only ',
    'cannot create a new goal ',
    'missing field ',
    'unknown field ',
    'invalid type:',
)
_CLOCK_ERRORS = (
    'duration_ms must be between ',
    'failed to read current time',
    'sleep handler received unsupported payload',
    'curr_time handler received unsupported payload',
    'failed to parse',
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _is_int(value):
    return type(value) is int


def _parse_object(text):
    if not isinstance(text, str):
        return None
    if not text.strip():
        return {}
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _output_text(output):
    if not isinstance(output, dict):
        return None
    body = output.get('output')
    if isinstance(body, str):
        return body
    if (isinstance(body, list) and len(body) == 1 and isinstance(body[0], dict)
            and body[0].get('type') == 'input_text' and isinstance(body[0].get('text'), str)):
        return body[0]['text']
    return None


def _raw_parts(output, *, ctx):
    text = _output_text(output)
    if text is not None:
        return (n.TextPart(text=text),) if text else ()
    body = output.get('output') if isinstance(output, dict) else None
    if isinstance(body, list):
        return media.read_parts(body, ctx=ctx)
    return ()


def _content_text(parts):
    return '\n'.join(part.text for part in parts if isinstance(part, n.TextPart))


def _iso_from_unix(value):
    if _is_int(value):
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat().replace('+00:00', 'Z')
    return value if isinstance(value, str) else None


def _unix_from_iso(value):
    if _is_int(value):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp())
    except ValueError:
        try:
            return int(value)
        except ValueError:
            return None


# ---------------------------------------------------------------------------
# User questions and messaging
# ---------------------------------------------------------------------------


def _read_ask_question(call_id, args, output, *, ctx):
    raw_questions = args.get('questions')
    if not isinstance(raw_questions, list):
        return None
    questions = []
    for raw in raw_questions:
        if not isinstance(raw, dict) or not isinstance(raw.get('question'), str):
            return None
        opts = raw.get('options')
        parsed_opts = []
        if opts is not None:
            if not isinstance(opts, list):
                return None
            for opt in opts:
                if not isinstance(opt, dict) or not isinstance(opt.get('label'), str):
                    return None
                desc = opt.get('description')
                if desc is not None and not isinstance(desc, str):
                    return None
                parsed_opts.append(n.QuestionOption(label=opt['label'], description=desc))
        is_secret = raw['isSecret'] if type(raw.get('isSecret')) is bool else None
        questions.append(n.QuestionItem(
            question=raw['question'],
            options=tuple(parsed_opts),
            id=raw.get('id') if isinstance(raw.get('id'), str) else None,
            header=raw.get('header') if isinstance(raw.get('header'), str) else None,
            is_secret=is_secret,
        ))
    tool_call = n.ToolCall(call_id=call_id, arguments=n.AskQuestionArgs(questions=tuple(questions)))
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if isinstance(data, dict) and isinstance(data.get('answers'), dict):
        answers_map = data['answers']
        answers = []
        seen = set()
        valid = True
        ordered_ids = [
            (idx, q.id) for idx, q in enumerate(questions) if q.id is not None and q.id in answers_map
        ]
        for idx, qid in ordered_ids:
            seen.add(qid)
            entry = answers_map[qid]
            if not isinstance(entry, dict) or not isinstance(entry.get('answers'), list):
                valid = False
                break
            ans = _parse_question_answer(entry['answers'], question_index=idx, question_id=qid)
            if ans is None:
                valid = False
                break
            answers.append(ans)
        if valid:
            for qid, entry in answers_map.items():
                if qid in seen:
                    continue
                if not isinstance(qid, str) or not isinstance(entry, dict) or not isinstance(entry.get('answers'), list):
                    valid = False
                    break
                ans = _parse_question_answer(entry['answers'], question_index=None, question_id=qid)
                if ans is None:
                    valid = False
                    break
                answers.append(ans)
        if valid:
            return n.ScriptAction(
                call=tool_call,
                result=n.ToolResult(
                    call_id=call_id,
                    detail=n.AskQuestionDetail(outcome='answered', answers=tuple(answers)),
                ),
            )
    if isinstance(text, str) and text.startswith(_USER_ERRORS):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.AskQuestionDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.AskQuestionDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _parse_question_answer(entries, *, question_index, question_id):
    if not all(isinstance(v, str) for v in entries):
        return None
    if not entries:
        return n.QuestionAnswer(question_index=question_index, question_id=question_id, skipped=True)
    selected = []
    notes = []
    for entry in entries:
        if entry.startswith('user_note: '):
            notes.append(entry[len('user_note: '):])
        else:
            selected.append(entry)
    return n.QuestionAnswer(
        question_index=question_index,
        question_id=question_id,
        selected=tuple(selected),
        note='\n'.join(notes) if notes else None,
    )


def _write_ask_question(call, result, *, ctx):
    args = call.arguments
    native_questions = []
    q_ids = []
    lost_multi = False
    lost_preview = False
    lost_extra = set()
    for idx, q in enumerate(args.questions):
        qid = q.id if q.id else f'q{idx + 1}'
        header = q.header if q.header else f'Q{idx + 1}'
        q_ids.append(qid)
        if q.multi_select:
            lost_multi = True
        if q.kind is not None:
            lost_extra.add('kind')
        if q.description is not None:
            lost_extra.add('description')
        entry = {'id': qid, 'header': header, 'question': q.question}
        if q.is_secret is not None:
            entry['isSecret'] = q.is_secret
        if q.options:
            opts = []
            for opt in q.options:
                if opt.preview is not None:
                    lost_preview = True
                opts.append({'label': opt.label, 'description': opt.description or ''})
            entry['options'] = opts
        native_questions.append(entry)
    if lost_multi:
        ctx.lost.append('Codex request_user_input does not support multi_select')
    if lost_preview:
        ctx.lost.append('Codex request_user_input does not support option previews')
    if lost_extra:
        ctx.lost.append(f'Codex request_user_input omitted question fields: {", ".join(sorted(lost_extra))}')

    native_call = calls.tool_call(
        'request_user_input', {'questions': native_questions}, call.call_id, namespace=MESSAGE_USER_NAMESPACE,
    )
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'answered':
        answers_map = {}
        lost_selected_preview = False
        for idx, ans in enumerate(detail.answers):
            if ans.selected_preview is not None:
                lost_selected_preview = True
            if ans.question_id is not None:
                qid = ans.question_id
            elif ans.question_index is not None and 0 <= ans.question_index < len(q_ids):
                qid = q_ids[ans.question_index]
            elif idx < len(q_ids):
                qid = q_ids[idx]
            else:
                qid = f'q{idx + 1}'
            values = []
            if ans.selected:
                values.append(', '.join(ans.selected))
            if ans.free_text:
                values.append(f'user_note: {ans.free_text}' if ans.selected else ans.free_text)
            if ans.note:
                values.append(f'user_note: {ans.note}')
            answers_map[qid] = {'answers': values}
        if detail.free_response is not None:
            if not answers_map and q_ids:
                answers_map[q_ids[0]] = {'answers': [f'user_note: {detail.free_response}']}
            else:
                ctx.lost.append('Codex request_user_input does not carry a top-level free_response')
        if lost_selected_preview:
            ctx.lost.append('Codex request_user_input omitted selected_preview')
        return (Native(call=native_call, output=_json({'answers': answers_map})),)
    if detail.outcome in ('timeout', 'follow_up'):
        # A native answers map alone would present a partial reply as final.
        ctx.lost.append(f'Codex request_user_input has no structured {detail.outcome} result')
        text = _content_text(result.content)
        if any(not isinstance(part, n.TextPart) for part in result.content):
            ctx.lost.append('Codex request_user_input omitted non-text result parts')
        # A result starting with request_user_input is read as a native error.
        heading = 'Timed out waiting for user input' if detail.outcome == 'timeout' else 'Follow-up requested'
        lines = [heading, text, _json(n.to_data(detail))]
        return (Native(call=native_call, output='\n'.join(line for line in lines if line)),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def _read_ask_question_async(call_id, args, output, *, ctx):
    raw_questions = args.get('questions')
    if not isinstance(raw_questions, list) or not raw_questions:
        return None
    questions = []
    for raw in raw_questions:
        if not isinstance(raw, dict) or not isinstance(raw.get('title'), str):
            return None
        opts = raw.get('options')
        if opts is not None:
            if not isinstance(opts, list) or not all(isinstance(o, str) for o in opts):
                return None
            opts = tuple(opts)
        questions.append(n.AsyncQuestionItem(title=raw['title'], options=opts))
    tool_call = n.ToolCall(call_id=call_id, arguments=n.AskQuestionAsyncArgs(questions=tuple(questions)))
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if isinstance(data, dict) and data.get('accepted') is True:
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.AskQuestionAsyncDetail(outcome='accepted')),
        )
    if isinstance(text, str) and text.startswith(_USER_ERRORS):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.AskQuestionAsyncDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.AskQuestionAsyncDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _write_ask_question_async(call, result, *, ctx):
    args = call.arguments
    native_questions = []
    display_questions = []
    rendered = []
    for q in args.questions:
        entry = {'title': q.title}
        display_entry = {'title': q.title, 'options': None}
        lines = [q.title]
        if q.options is not None:
            opts = list(q.options)
            entry['options'] = opts
            display_entry['options'] = opts
            lines.extend(f'- {opt}' for opt in opts)
        native_questions.append(entry)
        display_questions.append(display_entry)
        rendered.append('\n'.join(lines))
    namespace = ctx.target.async_namespace if ctx.target else None
    native_call = calls.tool_call(
        'request_user_input_async', {'questions': native_questions}, call.call_id, namespace=namespace,
    )
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'accepted':
        item = {
            'type': 'AgentMessage',
            'id': call.call_id,
            'content': [{'type': 'Text', 'text': '\n\n'.join(rendered)}],
            'phase': 'final_answer',
            'delivery': 'async',
            'questions': display_questions,
        }
        return (Native(call=native_call, output='{"accepted":true}', item=item),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def _read_message_user(call_id, args, output, *, ctx):
    message = args.get('message')
    if not isinstance(message, str):
        return None
    tool_call = n.ToolCall(call_id=call_id, arguments=n.MessageUserArgs(message=message))
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if isinstance(data, dict) and data.get('accepted') is True:
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.MessageUserDetail(outcome='delivered')),
        )
    if isinstance(text, str) and text.startswith(_USER_ERRORS):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.MessageUserDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.MessageUserDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _write_message_user(call, result, *, ctx):
    args = call.arguments
    namespace = ctx.target.async_namespace if ctx.target else None
    native_call = calls.tool_call(
        'send_message_to_user_async', {'message': args.message}, call.call_id, namespace=namespace,
    )
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'delivered':
        if detail.sent_at is not None:
            ctx.lost.append('Codex send_message_to_user_async does not record sent_at')
        item = {
            'type': 'AgentMessage',
            'id': call.call_id,
            'content': [{'type': 'Text', 'text': args.message.strip() or args.message}],
            'phase': 'final_answer',
            'delivery': 'async',
        }
        return (Native(call=native_call, output='{"accepted":true}', item=item),)
    return (Native(call=native_call, output=_content_text(result.content)),)


# ---------------------------------------------------------------------------
# Planning: update_checklist
# ---------------------------------------------------------------------------


def _read_update_plan(call_id, args, output, *, ctx):
    plan = args.get('plan')
    if not isinstance(plan, list):
        return None
    explanation = args.get('explanation')
    if explanation is not None and not isinstance(explanation, str):
        return None
    items = []
    for step in plan:
        if (not isinstance(step, dict) or not isinstance(step.get('step'), str)
                or step.get('status') not in ('pending', 'in_progress', 'completed')):
            return None
        items.append(n.ChecklistItem(title=step['step'], status=step['status']))
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.UpdateChecklistArgs(items=tuple(items), explanation=explanation),
    )
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    if text in ('Plan updated', '{}'):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.UpdateChecklistDetail(outcome='ok')),
        )
    if isinstance(text, str) and text.startswith(_PLAN_ERRORS):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.UpdateChecklistDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.UpdateChecklistDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _write_update_checklist(call, result, *, ctx):
    args = call.arguments
    plan = []
    lost_status = set()
    lost_active_form = False
    for item in args.items:
        if item.active_form is not None:
            lost_active_form = True
        if item.status == 'skipped':
            lost_status.add('skipped')
            plan.append({'step': f'[skipped] {item.title}', 'status': 'completed'})
        elif item.status == 'failed':
            lost_status.add('failed')
            plan.append({'step': f'[failed] {item.title}', 'status': 'pending'})
        else:
            plan.append({'step': item.title, 'status': item.status})
    if lost_status:
        ctx.lost.append(f'Codex update_plan mapped checklist statuses: {", ".join(sorted(lost_status))}')
    if lost_active_form:
        ctx.lost.append('Codex update_plan does not support checklist active_form')
    payload = {'plan': plan}
    if args.explanation is not None:
        payload['explanation'] = args.explanation
    native_call = calls.tool_call('update_plan', payload, call.call_id)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'ok':
        return (Native(call=native_call, output='Plan updated', nested={}),)
    return (Native(call=native_call, output=_content_text(result.content)),)


# ---------------------------------------------------------------------------
# Goals: set_goal, get_goal, update_goal (no external store side effects)
# ---------------------------------------------------------------------------


def _read_goal_record(raw):
    if not isinstance(raw, dict):
        return None
    objective = raw.get('objective')
    status = raw.get('status')
    if not isinstance(objective, str) or not isinstance(status, str):
        return None
    token_budget = raw.get('tokenBudget')
    tokens_used = raw.get('tokensUsed')
    time_used = raw.get('timeUsedSeconds')
    return n.GoalRecord(
        objective=objective,
        status=status,
        token_budget=token_budget if _is_int(token_budget) else None,
        tokens_used=tokens_used if _is_int(tokens_used) else None,
        time_used_seconds=time_used if isinstance(time_used, (int, float)) and type(time_used) is not bool else None,
        created_at=_iso_from_unix(raw.get('createdAt')),
        updated_at=_iso_from_unix(raw.get('updatedAt')),
    )


def _write_goal_record(goal, *, ctx):
    if goal is None:
        return None
    status = _GOAL_STATUS_MAP.get(goal.status or '')
    if status is None:
        if goal.status:
            ctx.lost.append(f'Codex goal mapped unknown status {goal.status!r} to paused')
        status = 'paused'
    out = {}
    if ctx.thread_id is not None:
        out['threadId'] = ctx.thread_id
    out['objective'] = goal.objective or ''
    out['status'] = status
    if goal.token_budget is not None:
        out['tokenBudget'] = goal.token_budget
    if goal.tokens_used is not None:
        out['tokensUsed'] = goal.tokens_used
    if goal.time_used_seconds is not None:
        out['timeUsedSeconds'] = round(goal.time_used_seconds)
    created = _unix_from_iso(goal.created_at)
    if created is not None:
        out['createdAt'] = created
    updated = _unix_from_iso(goal.updated_at)
    if updated is not None:
        out['updatedAt'] = updated
    return out


def _read_create_goal(call_id, args, output, *, ctx):
    objective = args.get('objective')
    token_budget = args.get('token_budget')
    if not isinstance(objective, str):
        return None
    if token_budget is not None and not _is_int(token_budget):
        return None
    tool_call = n.ToolCall(call_id=call_id, arguments=n.SetGoalArgs(objective=objective, token_budget=token_budget))
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if isinstance(data, dict) and 'goal' in data:
        goal = _read_goal_record(data['goal'])
        if goal is not None:
            rem = data.get('remainingTokens')
            detail = n.SetGoalDetail(
                outcome='set',
                goal=goal,
                remaining_tokens=rem if _is_int(rem) else None,
            )
            return n.ScriptAction(call=tool_call, result=n.ToolResult(call_id=call_id, detail=detail))
    if isinstance(text, str) and text.startswith(_GOAL_REFUSED):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.SetGoalDetail(outcome='refused'),
                                content=(n.TextPart(text=text),)),
        )
    if isinstance(text, str) and text.startswith(_GOAL_ERRORS):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.SetGoalDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.SetGoalDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _write_set_goal(call, result, *, ctx):
    args = call.arguments
    payload = {'objective': args.objective}
    if args.token_budget is not None:
        payload['token_budget'] = args.token_budget
    if args.ask_user is not None:
        ctx.lost.append('Codex create_goal does not support ask_user')
    native_call = calls.tool_call('create_goal', payload, call.call_id, namespace=GOALS_NAMESPACE)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'set':
        resp = {
            'goal': _write_goal_record(detail.goal, ctx=ctx),
            'remainingTokens': detail.remaining_tokens,
            'completionBudgetReport': None,
        }
        return (Native(call=native_call, output=_json(resp), nested=resp),)
    if detail.outcome == 'proposed':
        ctx.lost.append('Codex create_goal has no proposed outcome')
        text = _content_text(result.content) or 'Goal proposed'
        return (Native(call=native_call, output=text),)
    if detail.outcome == 'refused':
        text = (_content_text(result.content)
                or 'cannot create a new goal because this thread has an unfinished goal; '
                   'complete the existing goal first')
        return (Native(call=native_call, output=text),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def _read_get_goal(call_id, args, output, *, ctx):
    if args:
        return None
    tool_call = n.ToolCall(call_id=call_id, arguments=n.GetGoalArgs())
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if isinstance(data, dict) and 'goal' in data:
        raw_goal = data['goal']
        goal = None if raw_goal is None else _read_goal_record(raw_goal)
        if raw_goal is None or goal is not None:
            rem = data.get('remainingTokens')
            detail = n.GetGoalDetail(
                outcome='ok',
                goal=goal,
                remaining_tokens=rem if _is_int(rem) else None,
            )
            return n.ScriptAction(call=tool_call, result=n.ToolResult(call_id=call_id, detail=detail))
    if isinstance(text, str) and text.startswith(_GOAL_ERRORS):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.GetGoalDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.GetGoalDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _write_get_goal(call, result, *, ctx):
    native_call = calls.tool_call('get_goal', {}, call.call_id, namespace=GOALS_NAMESPACE)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'ok':
        if detail.last_reason is not None:
            ctx.lost.append('Codex get_goal does not carry last_reason')
        resp = {
            'goal': _write_goal_record(detail.goal, ctx=ctx),
            'remainingTokens': detail.remaining_tokens,
            'completionBudgetReport': None,
        }
        return (Native(call=native_call, output=_json(resp), nested=resp),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def _read_update_goal(call_id, args, output, *, ctx):
    status = args.get('status')
    if status not in ('paused', 'blocked', 'complete'):
        return None
    tool_call = n.ToolCall(call_id=call_id, arguments=n.UpdateGoalArgs(status=status))
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if isinstance(data, dict) and 'goal' in data:
        goal = _read_goal_record(data['goal'])
        if goal is not None:
            rem = data.get('remainingTokens')
            detail = n.UpdateGoalDetail(
                outcome='ok',
                goal=goal,
                remaining_tokens=rem if _is_int(rem) else None,
                completion_report=data.get('completionBudgetReport'),
            )
            return n.ScriptAction(call=tool_call, result=n.ToolResult(call_id=call_id, detail=detail))
    if text == _GOAL_NONE:
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.UpdateGoalDetail(outcome='no_goal'),
                                content=(n.TextPart(text=text),)),
        )
    if isinstance(text, str) and text.startswith(_GOAL_ERRORS):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.UpdateGoalDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.UpdateGoalDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _write_update_goal(call, result, *, ctx):
    args = call.arguments
    if args.reason is not None:
        ctx.lost.append('Codex update_goal does not accept a reason')
    native_call = calls.tool_call('update_goal', {'status': args.status}, call.call_id, namespace=GOALS_NAMESPACE)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'ok':
        resp = {
            'goal': _write_goal_record(detail.goal, ctx=ctx),
            'remainingTokens': detail.remaining_tokens,
            'completionBudgetReport': detail.completion_report,
        }
        return (Native(call=native_call, output=_json(resp), nested=resp),)
    if detail.outcome == 'no_goal':
        text = _content_text(result.content) or _GOAL_NONE
        return (Native(call=native_call, output=text),)
    return (Native(call=native_call, output=_content_text(result.content)),)


# ---------------------------------------------------------------------------
# Clock: pause (clock.sleep) and current_time (clock.curr_time)
# ---------------------------------------------------------------------------


def _read_sleep(call_id, args, output, *, ctx):
    duration_ms = args.get('duration_ms')
    if not _is_int(duration_ms) or duration_ms < 0:
        return None
    tool_call = n.ToolCall(call_id=call_id, arguments=n.PauseArgs(duration_ms=duration_ms))
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    match = _SLEEP_OUTPUT.fullmatch(text) if isinstance(text, str) else None
    if match:
        ms_dec = Decimal(match[1]) * 1000
        elapsed = int(ms_dec) if ms_dec == ms_dec.to_integral_value() else float(ms_dec)
        outcome = 'interrupted' if match[2] == 'Sleep interrupted by new input.' else 'completed'
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.PauseDetail(outcome=outcome, duration_ms=elapsed)),
        )
    if isinstance(text, str) and text.startswith(_CLOCK_ERRORS):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.PauseDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.PauseDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _write_pause(call, result, *, ctx):
    args = call.arguments
    native_call = calls.tool_call('sleep', {'duration_ms': args.duration_ms}, call.call_id, namespace=CLOCK_NAMESPACE)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome in ('completed', 'interrupted'):
        elapsed = detail.duration_ms if detail.duration_ms is not None else args.duration_ms
        seconds = Decimal(str(elapsed)) / Decimal(1000)
        message = 'Sleep interrupted by new input.' if detail.outcome == 'interrupted' else 'Sleep completed.'
        item = display.sleep(call.call_id, args.duration_ms)
        return (Native(call=native_call, output=f'Wall time: {seconds:.4f} seconds\n{message}',
                       item=item, wall_time_ms=elapsed),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def _utc_time(value):
    """Clock timestamps without an offset are already UTC."""
    stamp = value.strip().removesuffix(' UTC')
    if not re.match(r'[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}', stamp):
        return value
    try:
        instant = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
        if instant.tzinfo is not None:
            instant = instant.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return value
    return instant.strftime('%Y-%m-%d %H:%M:%S UTC')


def _read_curr_time(call_id, args, output, *, ctx):
    if args:
        return None
    tool_call = n.ToolCall(call_id=call_id, arguments=n.CurrentTimeArgs())
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    match = _CURR_TIME_OUTPUT.fullmatch(text) if isinstance(text, str) else None
    if match:
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.CurrentTimeDetail(outcome='ok', time=match[1])),
        )
    data = _parse_object(text) if isinstance(text, str) and text.lstrip().startswith('{') else None
    if isinstance(data, dict) and isinstance(data.get('current_time'), str):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.CurrentTimeDetail(
                outcome='ok', time=_utc_time(data['current_time']))),
        )
    if isinstance(text, str) and text.startswith(_CLOCK_ERRORS):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.CurrentTimeDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.CurrentTimeDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _write_current_time(call, result, *, ctx):
    native_call = calls.tool_call('curr_time', {}, call.call_id, namespace=CLOCK_NAMESPACE)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'ok':
        if detail.time is not None:
            value = _utc_time(detail.time)
            return (Native(call=native_call, output=f'It is {value}.', nested={'current_time': value}),)
        text = _content_text(result.content)
        return (Native(call=native_call, output=text, nested={'current_time': text}),)
    return (Native(call=native_call, output=_content_text(result.content)),)


# ---------------------------------------------------------------------------
# Standalone display items
# ---------------------------------------------------------------------------


def _read_display(item, *, ctx):
    if not isinstance(item, dict):
        return None
    item_id = item.get('id')
    if not isinstance(item_id, str) or not item_id:
        return None
    kind = item.get('type')
    if kind == 'Extension' and item.get('kind') == 'clock.sleep':
        duration_ms = item.get('durationMs')
        if not _is_int(duration_ms) or duration_ms < 0:
            return None
        return n.ScriptAction(
            call=n.ToolCall(call_id=item_id, arguments=n.PauseArgs(duration_ms=duration_ms)),
            result=n.ToolResult(call_id=item_id, detail=n.PauseDetail(outcome='completed')),
        )
    if kind == 'AgentMessage' and item.get('delivery') == 'async':
        raw_questions = item.get('questions')
        if isinstance(raw_questions, list) and raw_questions:
            questions = []
            for raw in raw_questions:
                if not isinstance(raw, dict) or not isinstance(raw.get('title'), str):
                    return None
                opts = raw.get('options')
                if opts is not None:
                    if not isinstance(opts, list) or not all(isinstance(o, str) for o in opts):
                        return None
                    opts = tuple(opts)
                questions.append(n.AsyncQuestionItem(title=raw['title'], options=opts))
            return n.ScriptAction(
                call=n.ToolCall(call_id=item_id, arguments=n.AskQuestionAsyncArgs(questions=tuple(questions))),
                result=n.ToolResult(call_id=item_id, detail=n.AskQuestionAsyncDetail(outcome='accepted')),
            )
        if raw_questions is None:
            blocks = item.get('content')
            if not isinstance(blocks, list):
                return None
            parts = [b['text'] for b in blocks if isinstance(b, dict) and b.get('type') == 'Text'
                     and isinstance(b.get('text'), str)]
            return n.ScriptAction(
                call=n.ToolCall(call_id=item_id, arguments=n.MessageUserArgs(message='\n'.join(parts))),
                result=n.ToolResult(call_id=item_id, detail=n.MessageUserDetail(outcome='delivered')),
            )
    return subagent_tools.read(None, None, item, ctx=ctx)


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def read(call, output, item, *, ctx) -> n.ScriptAction | None:
    """Decode one Codex tool call/output pair or standalone display item."""
    if call is None:
        return _read_display(item, ctx=ctx)
    if call.get('type') != 'function_call':
        return None
    call_id = call.get('call_id')
    if not isinstance(call_id, str) or not call_id:
        return None
    name = call.get('name')
    namespace = call.get('namespace')

    if namespace == memory_tools.MEMORY_NAMESPACE:
        return memory_tools.read(call, output, item, ctx=ctx)

    if namespace in _USER_NAMESPACES and name in (
        'request_user_input', 'request_user_input_async', 'send_message_to_user_async',
    ):
        args = _parse_object(call.get('arguments'))
        if args is None:
            return None
        if name == 'request_user_input':
            return _read_ask_question(call_id, args, output, ctx=ctx)
        if name == 'request_user_input_async':
            return _read_ask_question_async(call_id, args, output, ctx=ctx)
        return _read_message_user(call_id, args, output, ctx=ctx)

    if namespace in _DEFAULT_NAMESPACES and name == 'update_plan':
        args = _parse_object(call.get('arguments'))
        return None if args is None else _read_update_plan(call_id, args, output, ctx=ctx)

    if namespace in _GOAL_NAMESPACES and name in ('create_goal', 'get_goal', 'update_goal'):
        args = _parse_object(call.get('arguments'))
        if args is None:
            return None
        if name == 'create_goal':
            return _read_create_goal(call_id, args, output, ctx=ctx)
        if name == 'get_goal':
            return _read_get_goal(call_id, args, output, ctx=ctx)
        return _read_update_goal(call_id, args, output, ctx=ctx)

    if namespace == CLOCK_NAMESPACE and name in ('sleep', 'curr_time'):
        args = _parse_object(call.get('arguments'))
        if args is None:
            return None
        if name == 'sleep':
            return _read_sleep(call_id, args, output, ctx=ctx)
        return _read_curr_time(call_id, args, output, ctx=ctx)

    return subagent_tools.read(call, output, item, ctx=ctx)


def write(call, result, *, ctx) -> tuple[Native, ...] | None:
    """Encode one normalized tool call and optional result into Codex native items."""
    tool = call.tool
    if tool == 'ask_question':
        return _write_ask_question(call, result, ctx=ctx)
    if tool == 'ask_question_async':
        return _write_ask_question_async(call, result, ctx=ctx)
    if tool == 'message_user':
        return _write_message_user(call, result, ctx=ctx)
    if tool == 'update_checklist':
        return _write_update_checklist(call, result, ctx=ctx)
    if tool == 'set_goal':
        return _write_set_goal(call, result, ctx=ctx)
    if tool == 'get_goal':
        return _write_get_goal(call, result, ctx=ctx)
    if tool == 'update_goal':
        return _write_update_goal(call, result, ctx=ctx)
    if tool == 'pause':
        return _write_pause(call, result, ctx=ctx)
    if tool == 'current_time':
        return _write_current_time(call, result, ctx=ctx)
    written = subagent_tools.write(call, result, ctx=ctx)
    if written is not None:
        return written
    return memory_tools.write(call, result, ctx=ctx)
