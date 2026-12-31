"""The texts Claude writes for `GetTask` and `TaskStop`, both ways. Each is one JSON object.

`TaskStop` stops any background task: a shell, an agent, a monitor. Its result's `task_type` says which, so both
`task_control` and `stop_agent` are read from here.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re

from ..... import normalized_transcript as nt
from .. import media
from ..results import Native, parse_tool_error, render_tool_error, text_of
from ..wording import Wording, first, to_json
from . import scripts

STOPPED = {
    'stopped': Wording('Successfully stopped task: {task_id:word}{?command} ({command}){/command}'
                       '{?also}. Also stopping {also:line} left running by its earlier commands or those of agents it '
                       'started.{?git} Git was among them and may have left a lock file such as .git/index.lock; before '
                       'removing one, check that no git is running in that repository and that the user has none open '
                       'there.{/git}{/also}'
                       '{?refused}. Not stopping {refused:line} left running by its earlier commands or those of agents '
                       'it started: Claude Code has no permission to end at least one of them, and ending only the '
                       'others could let it go on to its next step.{/refused}'),
    'stopped elsewhere': Wording('Successfully stopped background command {task_id:word} on {host:line}'),
    'stopped asking': Wording('Stopped agent {task_id:word}. Its permission request is closed.'),
    'unconfirmed': Wording('Task {task_id:word} may still be running: the machine that runs it did not confirm the '
                           'stop. Another TaskStop cannot reach it, and no notice will come when it ends.'),
    'noted': Wording('Task {task_id:word} {note:line}'),
}
NOT_RUNNING = Wording('Task {task_id:word} is not running (status: {status:word})')  # an error, in Claude's tags

OUTPUT_AT = '{?output_file_path} %s: {output_file_path:line}{/output_file_path}'
STATUS = {
    'running': Wording('Still running.{?output_file_path} Output is being written to {output_file_path:line}; use Read '
                       'on that path for interim output.{/output_file_path}{?advice} {advice:line}{/advice}'),
    'exited': Wording('Exited with code {exit_code:int}.' + OUTPUT_AT % 'Full output'),
    'exited, code unknown': Wording('Exited; the exit code is not known.' + OUTPUT_AT % 'Full output'),
    'stopped': Wording('The command was {reason}' + OUTPUT_AT % 'Output so far'),
}
CUT = Wording('[… earlier output omitted; full output: {path:line}]\n{output}')


@dataclass(frozen=True)
class StopResult:
    """What `TaskStop` answered. `outcome` is a STOPPED name, or 'not running' for a task that had ended before."""
    outcome: str
    task_id: str
    task_type: str | None = None  # 'local_bash' for a shell, 'local_agent' for an agent, ...
    command: str | None = None
    message_command: str | None = None  # the command as the message has it, where Claude cut the two differently
    fields: dict | None = None  # the message's other fields


@dataclass(frozen=True)
class TaskResult:
    """What `GetTask` answered. `outcome` is a STATUS name."""
    outcome: str
    task_id: str
    created_at: str
    last_updated_at: str
    output: str = ''
    cut: bool = False  # `output` is only the end of it
    failed: bool = False
    exit_code: int | None = None
    output_file_path: str | None = None
    note: str | None = None  # why it was stopped, or the advice for one still running


def parse_stop(call_input, native):
    if native.is_error:
        fields = NOT_RUNNING.parse(parse_tool_error(native.text or '') or '')
        return fields and StopResult('not running', fields['task_id'], fields={'status': fields['status']})
    record = _object(native)
    if record is None or not record.keys() <= {'message', 'task_id', 'task_type', 'command'}:
        return None
    found = first(STOPPED, _text(record.get('message')))
    if found is None:
        return None
    outcome, fields = found
    if fields.pop('task_id') != record.get('task_id'):
        return None
    command = record.get('command')
    shown = fields.pop('command', command)
    result = StopResult(outcome, record['task_id'], record.get('task_type'), command, shown if shown != command else None,
                        {name: value for name, value in fields.items() if value not in (None, False)} or None)
    return result if render_stop(call_input, result).content == native.text else None


def render_stop(call_input, result):
    fields = {'task_id': result.task_id, **(result.fields or {})}
    if result.outcome == 'not running':
        text = NOT_RUNNING.render(**fields)
        return Native(render_tool_error(text), True, f'Error: {text}')
    if result.outcome == 'stopped':
        fields['command'] = result.command if result.message_command is None else result.message_command
    record = {'message': STOPPED[result.outcome].render(**fields), 'task_id': result.task_id,
              'task_type': result.task_type}
    if result.command is not None:
        record['command'] = result.command
    return Native(to_json(record), structured=record)


_STATUS_OF = {'working': ('running',), 'completed': ('exited', 'exited, code unknown'), 'cancelled': ('stopped',)}


def parse_status(call_input, native):
    record = _object(native)
    if record is None or (names := _STATUS_OF.get(_text(record.get('status')))) is None:
        return None
    found = first({name: STATUS[name] for name in names}, _text(record.get('statusMessage')))
    if found is None:
        return None
    outcome, fields = found
    answer = record.get('result') if isinstance(record.get('result'), dict) else {}
    blocks = answer.get('content')
    output = _text(blocks[0].get('text')) if isinstance(blocks, list) and blocks and isinstance(blocks[0], dict) else ''
    cut = CUT.parse(output)
    result = TaskResult(outcome, record.get('taskId'), record.get('createdAt'), record.get('lastUpdatedAt'),
                        output=cut['output'] if cut else output, cut=cut is not None,
                        failed=answer.get('isError') is True, exit_code=fields.get('exit_code'),
                        output_file_path=fields.get('output_file_path') or (cut or {}).get('path'),
                        note=fields.get('reason') or fields.get('advice'))
    return result if render_status(call_input, result).content == native.text else None


def render_status(call_input, result):
    fields = {'output_file_path': result.output_file_path}
    if result.outcome == 'exited':
        fields['exit_code'] = result.exit_code
    elif result.outcome in ('running', 'stopped'):
        fields['advice' if result.outcome == 'running' else 'reason'] = result.note
    status = next(status for status, names in _STATUS_OF.items() if result.outcome in names)
    record = {'taskId': result.task_id, 'status': status, 'statusMessage': STATUS[result.outcome].render(**fields),
              'createdAt': result.created_at, 'lastUpdatedAt': result.last_updated_at}
    if status == 'completed':
        output = CUT.render(path=result.output_file_path, output=result.output) if result.cut else result.output
        record['result'] = {'content': [{'type': 'text', 'text': output}] if output else [], 'isError': result.failed}
    return Native(to_json(record), structured=record)


def _text(value):
    return value if isinstance(value, str) else ''


def _object(native):
    """The result's JSON object. Claude never marks one as an error."""
    if native.is_error:
        return None
    try:
        record = json.loads(native.text or '')
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


# --- The same as normalized calls and results ---

AGENTS = ('local_agent', 'remote_agent', 'in_process_teammate')  # the `task_type`s that `stop_agent` stands for
_OUTPUT = 'the output of a command up to where it was stopped is left out'
_AGENT_ID = re.compile(r'[art][0-9a-z]{8,}')  # Claude's IDs start with a letter for the kind of task
_TYPES = {'shell': 'local_bash', 'agent': 'local_agent', 'monitor': 'monitor', 'workflow': 'local_workflow', 'mcp': 'mcp_task'}
# Claude's status of a task that ended, by the state that each harness gives it.
_ENDED = {'killed': 'killed', 'terminated': 'killed', 'timed_out': 'killed', 'canceled': 'killed', 'cancelled': 'killed',
          'completed': 'completed', 'done': 'completed', 'failed': 'failed', 'error': 'failed'}


def _stop_args(given, ctx):
    """A `TaskStop` by what it stops, as far as the conversation before it tells."""
    task_id = given['task_id'] if 'task_id' in given else given['shell_id']
    task = ctx.tasks.get(task_id)
    is_agent = task.kind == 'agent' if task is not None else _AGENT_ID.fullmatch(task_id)
    return _stop_of(task_id, is_agent)


def _stop_of(task_id, is_agent):
    return nt.StopAgentArgs(targets=(task_id,)) if is_agent else nt.TaskControlArgs(action='kill', task_id=task_id)


def _settle(given, record, ctx):
    """Claude's result names the kind of task it stopped."""
    if not isinstance(record, StopResult) or record.task_type is None:
        return None
    args = _stop_of(given['task_id'] if 'task_id' in given else given['shell_id'], record.task_type in AGENTS)
    return args if args != _stop_args(given, ctx) else None


def task_of(args, ctx):
    """What is known of the task that a call names, or None."""
    return ctx.tasks.get(scripts.key(args.task_id) if args.script else args.task_id)


def ended(detail):
    """Claude's status of the task, or None for one that runs on, or whose state its harness didn't say."""
    by_outcome = {'terminated': 'killed', 'failed': 'failed', 'not_running': 'completed'}.get(detail.outcome)
    if detail.state is None and by_outcome is None:
        return None if detail.exit_code is None else 'completed'
    return _ENDED.get((detail.state or '').casefold(), by_outcome)


def _call(args, ctx):
    if args.task_id is None or args.action not in ('poll', 'kill') or args.script and task_of(args, ctx) is None:
        return None  # a script that was itself a foreign pair has no task of Claude's
    for name in ('wait_ms', 'max_output_tokens'):
        if getattr(args, name) is not None:
            ctx.lost('task_control', name)
    return ('GetTask', {'taskId': args.task_id}) if args.action == 'poll' else ('TaskStop', {'task_id': args.task_id})


def _detail(args, record, ctx):
    if isinstance(record, TaskResult):
        state = {'running': 'running', 'stopped': 'killed'}.get(record.outcome, 'completed')
        return nt.TaskControlDetail(outcome='ok', state=state, exit_code=record.exit_code), _parts(record.output)
    if record.outcome == 'not running':
        return nt.TaskControlDetail(outcome='not_running', state=record.fields['status']), ()
    if record.outcome == 'stopped':
        return nt.TaskControlDetail(outcome='ok', state='killed'), ()
    # Whether the task has ended is in Claude's sentence alone.
    return nt.TaskControlDetail(outcome='ok'), _parts(json.loads(render_stop({}, record).content)['message'])


def _parts(text):
    return (nt.TextPart(text=text),) if text else ()


def _record(args, detail, parts, ctx):
    task, status = task_of(args, ctx), ended(detail)
    said = '\n'.join(media.to_texts(parts, ctx, "a task's result"))
    if args.action == 'poll':
        return _status(args, detail, said, status, task, ctx)
    if detail.outcome == 'not_running':  # any text with it is the harness's own sentence for that
        return StopResult('not running', args.task_id, fields={'status': status})
    stopped = {'task_type': _TYPES.get(task and task.kind, 'local_bash'), 'command': task and task.title and _cut(task.title)}
    if detail.state is None and (found := first(STOPPED, said)):
        outcome, fields = found
        del fields['task_id']
        return StopResult(outcome, args.task_id, **stopped, fields=fields or None)
    if said:
        ctx.lost(_OUTPUT)
    if status in ('completed', 'failed') and (args.script or detail.outcome == 'failed'):  # it had ended before the stop came
        return StopResult('not running', args.task_id, fields={'status': status})
    if detail.state is not None and status is None:
        return StopResult('noted', args.task_id, **stopped, fields={'note': 'is still running.'})
    return StopResult('stopped', args.task_id, **stopped)


def _status(args, detail, output, status, task, ctx):
    code, command = detail.exit_code, getattr(task, 'ended', None)
    if status is not None and command is not None and command.detail is not None:
        # A script's command: all that it printed, in place of what the script made of it. The script's own error is shown too.
        printed, code = text_of(command.content) or '', command.detail.exit_code if status == 'completed' else code
        if status == 'completed' and printed and output.strip() not in printed:
            ctx.lost('run_script', 'output')
        output = '\n'.join(text for text in (printed, output) if text) if status == 'failed' else printed or output
    if status == 'killed' and output:
        ctx.lost(_OUTPUT)
    outcome = 'running' if status is None else 'stopped' if status == 'killed' else 'exited' if code is not None else (
        'exited, code unknown')
    started, seen = _iso(task and task.started_at or ctx.at), _iso(ctx.at)
    return TaskResult(outcome, args.task_id, started, started if status is None else seen, output=output,
                      failed=bool(code) or status == 'failed', exit_code=code, output_file_path=task and task.output_path,
                      note='stopped before it completed.' if outcome == 'stopped' else None)


def _iso(milliseconds):
    at = datetime.fromtimestamp((milliseconds or 0) / 1000, timezone.utc)
    return at.strftime('%Y-%m-%dT%H:%M:%S.') + f'{at.microsecond // 1000:03d}Z'


def _cut(command):
    """A long command as Claude names it in a result: without its middle."""
    if len(command) <= 1000:
        return command
    return f'{command[:500]}\n\n... [{len(command) - 800} characters truncated] ...\n\n{command[-300:]}'


def _write(call, result, native, ctx):
    """Claude's `GetTask` has no place for what a command printed while it still runs, or for a state that nobody knows."""
    if call.arguments.action != 'poll' or result is None or native is not None or ended(result.detail) is not None:
        return NotImplemented
    return None if result.content or result.detail.state is None else NotImplemented


ARGS = {'GetTask': lambda given, ctx: nt.TaskControlArgs(action='poll', task_id=given['taskId']), 'TaskStop': _stop_args}
CALLS = {'task_control': _call}
DETAILS = {'task_control': (_detail, _record)}
SETTLE = {'TaskStop': _settle}
WRITE = {'task_control': _write}
