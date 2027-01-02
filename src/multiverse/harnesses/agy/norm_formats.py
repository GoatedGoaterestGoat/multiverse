"""Antigravity CLI's fixed wordings: the text it stores for tool results, refusals and system messages.

Each native form has a parser and a builder here, with small frozen records between them, so the transcript reader
and writer share one copy of every string. Nothing here knows the normalized schema, the protobuf layout or the
database. A parser returns None for text it doesn't recognise; the caller keeps such text as it is.

The strings were read out of the Antigravity CLI 1.6.6 binary, and the builders write its forms. The parsers also take
the older and legacy forms that binary still holds, the one known to have changed since 1.5.25 (`parse_task_kill`),
pretty-printed multi-line JSON alongside compact one-line JSON in `parse_spawned` ("Created the following subagent:"),
bare `Duration: <dur>` fired-timer results in `parse_scheduled`, the 1.5.x `BUDGET_NOTE` wording, and pre-1.6.5 empty
pre-tool hook denials.
A version check compares this module with the new binary.

What a tool step stores: `result` is `GenericStepResult.result`, and `error` is `CortexErrorDetails.short_error`. The
status decides which one the model is shown (`DefaultSerializer.toolStepOutput`):
- ERROR and INVALID: a fixed prefix and `error`, never `result`.
- CANCELED: only `Tool execution was canceled`.
- Any other, INTERRUPTED included: only `result`.
The longer wordings people see, such as `Error in MCP tool execution:`, are on the screen only; they are read here because
legacy steps stored them.
"""
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
import json
import posixpath
import re
import shlex

from .storage import WAKE_PING


# `CortexStepStatus` values a finished tool step can hold.
DONE, INVALID, CANCELED, ERROR, INTERRUPTED = 3, 4, 6, 7, 12

# A `%q` string with only the escapes Go prints for text, and a number small enough to convert.
_QUOTED = (r'"(?:[^"\\\n]|\\(?:[abfnrtv"\\]|x[0-7][0-9a-f]|u(?:[0-9a-ce-f][0-9a-f]{3}|d[0-7][0-9a-f]{2})|'
           r'U(?:000[1-9a-f]|0010)[0-9a-f]{4}))*"')
_N = r'[0-9]{1,15}'
_UUID = r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}'


# Go's own spellings

_GO_ESCAPES = {'\a': r'\a', '\b': r'\b', '\f': r'\f', '\n': r'\n', '\r': r'\r', '\t': r'\t', '\v': r'\v',
               '\\': r'\\', '"': r'\"'}
_GO_UNESCAPES = {escape[1]: char for char, escape in _GO_ESCAPES.items()}
_GO_ESCAPE = re.compile(r'\\(x[0-9a-f]{2}|u[0-9a-f]{4}|U[0-9a-f]{8}|.)')
_GO_DURATION = re.compile(rf'(?=.)(?:({_N})h)?(?:({_N})m(?!s))?(?:({_N}(?:\.{_N})?)(s|ms|µs|us|ns))?')
_DURATION_MS = {'s': 1000.0, 'ms': 1.0, 'µs': 1e-3, 'us': 1e-3, 'ns': 1e-6}


def go_quote(text: str) -> str:
    """`text` as Go's `%q` prints it."""
    out = []
    for char in text:
        if char in _GO_ESCAPES:
            out.append(_GO_ESCAPES[char])
        elif char.isprintable():
            out.append(char)
        else:
            code = ord(char)
            out.append(f'\\x{code:02x}' if code < 0x80 else f'\\u{code:04x}' if code < 0x10000 else f'\\U{code:08x}')
    return '"' + ''.join(out) + '"'


def go_unquote(quoted: str) -> str:
    """The text inside a `%q` string that `_QUOTED` matched."""
    def char(match):
        escape = match[1]
        return chr(int(escape[1:], 16)) if len(escape) > 1 else _GO_UNESCAPES.get(escape, escape)
    return _GO_ESCAPE.sub(char, quoted[1:-1])


def go_duration(ms: float) -> str:
    """A duration as Go prints one: `3m0s`, `1.5s`, `100ms`."""
    if ms <= 0:
        return '0s'
    if ms < 1:
        return f'{_number(ms * 1000)}µs'
    if ms < 1000:
        return f'{_number(ms)}ms'
    minutes, rest = divmod(round(ms * 1000), 60_000_000)
    hours, minutes = divmod(minutes, 60)
    seconds = f'{_number(rest / 1_000_000)}s'
    return f'{hours}h{minutes}m{seconds}' if hours else f'{minutes}m{seconds}' if minutes else seconds


def parse_go_duration(text: str) -> float | None:
    """The milliseconds in a Go duration."""
    match = _GO_DURATION.fullmatch(text)
    if match is None:
        return None
    hours, minutes, amount, unit = match.groups()
    total = int(hours or 0) * 3_600_000 + int(minutes or 0) * 60_000
    return _whole(total + (float(amount) * _DURATION_MS[unit] if amount else 0))


def _number(value: float) -> str:
    return f'{value:.6f}'.rstrip('0').rstrip('.')


def _whole(value: float) -> float | int:
    return int(value) if value == int(value) else value


def _compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _json(text: str, kind: type, decode=json.loads):
    """`text` decoded, when it is JSON of `kind` whose strings are real text."""
    try:
        value = decode(text)
        if '\\ud' in text.lower():
            _compact(value).encode()  # half a surrogate pair is valid JSON, but nothing can store it
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, kind) else None


def _fits(row, shape: Mapping, *required: str) -> bool:
    """Whether `row` is an object with the `required` fields, and every field in `shape` it has is of that type.

    `[str]` stands for a list of strings. A number field takes either kind of number.
    """
    def fits(value, kind):
        if kind == [str]:
            return isinstance(value, list) and all(isinstance(item, str) for item in value)
        return type(value) in ((int, float) if kind is float else (kind,))
    return (isinstance(row, dict) and all(name in row for name in required)
            and all(fits(row[name], kind) for name, kind in shape.items() if name in row))


def _records(text: str, shape: Mapping, *required: str) -> list[dict] | None:
    """A JSON array of objects that all fit."""
    rows = _json(text, list)
    return rows if rows is not None and all(_fits(row, shape, *required) for row in rows) else None


def _present(**fields) -> dict:
    """The fields Go's `omitempty` keeps."""
    return {name: value for name, value in fields.items() if value not in (None, '', False, (), [])}


# What Antigravity puts in front of a result

HOOK_CHANGED_ARGS = 'A pre-tool hook changed the arguments of this tool call before it ran.'


@dataclass(frozen=True)
class ResultPrefix:
    """Lines added in front of a tool's own result: a call that took 10 seconds or more starts with its duration."""
    hook_notices: tuple[str, ...] = ()
    created_at: str | None = None
    completed_at: str | None = None
    duration_ms: float | None = None


def split_result_prefix(text: str) -> tuple[ResultPrefix, str]:
    """The added lines, and the tool's own result."""
    prefix = ResultPrefix()
    if text.startswith(HOOK_CHANGED_ARGS):
        notices, gap, rest = text.partition('\n\n')
        if gap:
            prefix, text = replace(prefix, hook_notices=tuple(notices.split('\n'))), rest
    for label, name in (('Created At: ', 'created_at'), ('Completed At: ', 'completed_at')):
        if text.startswith(label):
            value, _, text = text[len(label):].partition('\n')
            prefix = replace(prefix, **{name: value})
    if text.startswith('Duration: '):
        value, _, rest = text[len('Duration: '):].partition('\n')
        duration = parse_go_duration(value)
        if duration is not None:
            prefix, text = replace(prefix, duration_ms=duration), rest
    return prefix, text


def build_result_prefix(prefix: ResultPrefix) -> str:
    text = '\n'.join(prefix.hook_notices) + '\n\n' if prefix.hook_notices else ''
    if prefix.created_at is not None:
        text += f'Created At: {prefix.created_at}\n'
    if prefix.completed_at is not None:
        text += f'Completed At: {prefix.completed_at}\n'
    if prefix.duration_ms is not None:
        text += f'Duration: {go_duration(prefix.duration_ms)}\n'
    return text


# A result cut to fit, with its middle gone

_CUT_BYTES = re.compile(
    r"The tool's output was truncated due to being too long\.(?: You can find the full output in a file at "
    r"(?P<path>[^\n]*)\.)?\n\nHere is a preview with the middle of the output truncated:\n"
    rf"(?:(?:(?P<head>.*?)\n)?<truncated (?P<omitted>{_N}) of (?P<total>{_N}) bytes from the middle of the output>"
    r"(?:\n(?P<tail>.*))?|(?P<shown>.*))", re.DOTALL)
_CUT_LINES = re.compile(
    rf"The tool's output was truncated \({_N} bytes, {_N} lines\)\.(?: You can find the full output in a file at "
    rf"(?P<path>[^\n]*)\.)?\n\nHead \(lines {_N}-(?P<head_end>{_N})\):\n(?P<head>.*?)\n"
    rf"<truncated (?P<omitted>{_N}) of (?P<total>{_N}) bytes \(lines (?P<cut_start>{_N})-(?P<cut_end>{_N}) of "
    rf"(?P<lines>{_N})\)>\nTail \(lines (?P<tail_start>{_N})-{_N}\):\n(?P<tail>.*)", re.DOTALL)


@dataclass(frozen=True)
class Cut:
    """What is left of an oversized result. `lines` is set for the form that counts lines."""
    head: str
    tail: str = ''
    omitted_bytes: int | None = None
    total_bytes: int | None = None
    path: str | None = None
    lines: int | None = None
    head_end: int | None = None
    tail_start: int | None = None
    cut_start: int | None = None
    cut_end: int | None = None

    @property
    def marker(self) -> str:
        """The line that says what is missing from the middle, when the counts are known."""
        if self.omitted_bytes is None:
            return ''
        where = ('from the middle of the output' if self.lines is None else
                 f'(lines {self.cut_start}-{self.cut_end} of {self.lines})')
        return f'<truncated {self.omitted_bytes} of {self.total_bytes} bytes {where}>'

    @property
    def shown(self) -> str:
        """What is left of the output, with the marker in its middle: without it the two ends would read as one text."""
        return '\n'.join(part for part in (self.head, self.marker, self.tail) if part)


def parse_cut(text: str) -> Cut | None:
    if match := _CUT_LINES.fullmatch(text):
        counts = {name: int(match[name]) for name in ('lines', 'head_end', 'tail_start', 'cut_start', 'cut_end')}
        return Cut(match['head'], match['tail'], int(match['omitted']), int(match['total']), match['path'], **counts)
    match = _CUT_BYTES.fullmatch(text)
    if match is None:
        return None
    if match['omitted'] is None:
        return Cut(match['shown'], path=match['path'])
    return Cut(match['head'] or '', match['tail'] or '', int(match['omitted']), int(match['total']), match['path'])


def build_cut(cut: Cut) -> str:
    """The stored text of a cut result. Without byte counts it says only that the output was cut."""
    if cut.lines is None:
        return _cut_header(cut) + cut.shown
    return (f'{_cut_header(cut)}Head (lines 1-{cut.head_end}):\n{cut.head}\n{cut.marker}\n'
            f'Tail (lines {cut.tail_start}-{cut.lines}):\n{cut.tail}')


def _cut_header(cut: Cut) -> str:
    place = f' You can find the full output in a file at {cut.path}.' if cut.path else ''
    if cut.lines is not None:
        return f"The tool's output was truncated ({cut.total_bytes} bytes, {cut.lines} lines).{place}\n\n"
    return (f"The tool's output was truncated due to being too long.{place}\n\n"
            'Here is a preview with the middle of the output truncated:\n')


def _recut(cut: Cut, shown: str) -> str:
    """The stored text for `shown`, a whole result as `Cut.shown` gives it. Its own marker is the only one."""
    if cut.lines is None:
        return _cut_header(cut) + shown
    head, _, tail = shown.partition(f'\n{cut.marker}\n')
    return build_cut(replace(cut, head=head, tail=tail))


def cut_output(text: str, limit: int, path: str | None = None) -> str:
    """`text` as it is, or its two ends in Antigravity's cut form when it is over `limit` bytes."""
    raw = text.encode()
    if len(raw) <= limit:
        return text
    half = limit // 2
    head = raw[:half].decode(errors='ignore')
    tail = raw[len(raw) - half:].decode(errors='ignore') if half else ''
    omitted = len(raw) - len(head.encode()) - len(tail.encode())
    return build_cut(Cut(head, tail, omitted, len(raw), path))


# Work moved to the background

_BACKGROUND = re.compile(r'Tool is running as a background task with task id: (?P<task>[^\n]*)'
                         r'(?:\nTask logs are available at: (?P<log>[^\n]*))?(?:\nLog output:\n(?P<output>.*))?',
                         re.DOTALL)


@dataclass(frozen=True)
class Background:
    """A call still running. Antigravity keeps these in the step's `task_details` and words them for the model."""
    task_id: str
    log_uri: str | None = None
    output: str = ''


def parse_background(text: str) -> Background | None:
    match = _BACKGROUND.fullmatch(text)
    return Background(match['task'], match['log'], match['output'] or '') if match else None


def build_background(task: Background) -> str:
    text = f'Tool is running as a background task with task id: {task.task_id}'
    if task.log_uri:
        text += f'\nTask logs are available at: {task.log_uri}'
    return text + (f'\nLog output:\n{task.output}' if task.output else '')


def task_id(conversation_id: str, step_index: int) -> str:
    """The ID Antigravity gives the background task a step started."""
    return f'{conversation_id}/task-{step_index}'


def is_task_id(text: str) -> bool:
    return re.fullmatch(rf'{_UUID}/task-[0-9]+', text) is not None


# Calls that were cancelled, rejected, blocked or timed out

_DO_NOT_RETRY = ('\nDo not attempt to circumvent this denial by rephrasing the command, using alternative tools/scripts '
                 '(e.g. python, sh, curl), or accessing the same target resource. Proceed without performing this '
                 'action.')
_ALTERNATIVE = 'The following instruction was provided by the user as an alternative: '
_CANCEL_TEXTS = frozenset({
    'Tool execution was canceled', 'tool execution was canceled', 'tool execution aborted', 'Step was canceled',
    'Step was canceled by user', 'context canceled'})
_USER_DENIED = re.compile(r'[Uu]ser denied permission (?:for |to run command:\n)')
_USER_REJECTED = frozenset({
    'user reviewed the command and decided not to run it, check with the user to continue',
    'User rejected this step for execution.'})
_SERVER_SHUTDOWN = 'Step was interrupted due to server shutdown'
_ASK_CANCELLED = 'user cancelled ask_question'
_HOOK_DENIED = 'tool call denied by pre-tool hook: '
_HOOK_NO_REASON = 'no reason provided'
_RULE_DENIED = 'Permission denied for '
_PLUGIN_RESERVED = 'It is reserved for plugin '
# Antigravity's own gates answer through the same hook as a user's or plugin's.
_PLAN_GATES = ('Plan mode is on, and ', 'A plan review is due: ')
_SAFETY_GATES = ('Blocked by Proctor: ', 'This tool call was blocked due to potential violation of a security policy.')
# A plugin's command policy, then the person's settings: how each denial starts, and a phrase that follows the command.
_COMMAND_DENIED = (("CRITICAL: The command '", "' violates the current security policy"),
                   ("'", "' is denied by your permission settings ("))
_DENIED_TARGET = re.compile(r'(?P<target>[\w-]+\(.*?\))(?:\. (?P<reason>.*))?', re.DOTALL)
_ERROR_WRAPPERS = ('Encountered error in tool execution: ', 'Encountered error in tool validation: ',
                   'Encountered error in step execution: ', 'Step was canceled: ')

_PROMPT_TIMEOUT = re.compile(rf'permission prompt for {_QUOTED} of {_QUOTED} timed out', re.DOTALL)
_PROMPT_UNANSWERED = re.compile(rf"Permission prompt for action '.*' timed out waiting for user response after ({_N})s; ",
                                re.DOTALL)
_UNANSWERED_ADVICE = ('the user did not respond, which is not an explicit denial. Do not attempt to circumvent this by '
                      'rephrasing the command, using alternative tools/scripts (e.g. python, sh, curl), or accessing the '
                      'same target resource. Proceed without performing this action; if the user asks you to retry, '
                      'request permission again.')
_MCP_TIMEOUT = re.compile(rf'(?:Failure in MCP tool execution: )?MCP tool call to server (?P<server>{_QUOTED}) timed out '
                          r'after (?P<after>[\w.µ]+)(?:: .*)?', re.DOTALL)
_SECONDS = rf'{_N}(?:\.{_N})?'
_PLAIN_TIMEOUT = re.compile(rf' timed out(?: after ({_SECONDS}) seconds?)?')
_SEARCH_TIMEOUT = re.compile(r'\w+ search failed: .*context deadline exceeded', re.DOTALL)
_FIXED_TIMEOUTS = {
    'accessing file timed out': 10_000, 'reading file timed out': 10_000,
    'Find command timed out. Use a more targeted search directory or pattern.': None,
    'Find command timed out during execution.': None,
    'Grep command timed out due to the size of the codebase. Use a more targeted grep search to avoid a timeout.': None,
    'Grep command timed out during execution.': None}

# The permission a tool asks for, where its name is another one.
_PERMISSIONS = {'run_command': 'command', 'edit_file': 'write_file', 'call_mcp_tool': 'mcp',
                'read_url_content': 'read_url'}


@dataclass(frozen=True)
class Interruption:
    """Why a call did not finish, in the catalog's words. `started` is None when Antigravity doesn't record it."""
    kind: str  # cancelled, rejected, blocked, timed_out
    by: str | None = None  # user, rule, hook, safety, plugin, harness
    reason: str | None = None
    feedback: str | None = None
    started: bool | None = None
    timeout_ms: float | None = None


@dataclass(frozen=True)
class StepText:
    """What a tool step stores."""
    status: int = DONE
    result: str = ''
    error: str = ''


@dataclass(frozen=True)
class StepReading:
    """A step's parts: real output in `output`, an ordinary failure in `error`, and no harness sentence in either."""
    interruption: Interruption | None = None
    output: str = ''
    error: str = ''


def parse_interruption(status: int, error: str = '') -> Interruption | None:
    """The interruption a step's status and error record; None when the call finished or simply failed."""
    for wrapper in _ERROR_WRAPPERS:
        error = error.removeprefix(wrapper)
    if status == INTERRUPTED or error == _SERVER_SHUTDOWN:
        return Interruption('cancelled', 'harness', error or _SERVER_SHUTDOWN)
    if error == _ASK_CANCELLED:
        return Interruption('cancelled', 'user', started=True)
    if status == CANCELED:
        # Any other reason is Antigravity's or another harness's own, and doesn't say who cancelled.
        known = not error or error in _CANCEL_TEXTS
        return Interruption('cancelled', 'user' if known else None, None if known else error)
    if status == INVALID or not error:
        return None
    if error in _CANCEL_TEXTS:
        return Interruption('cancelled')
    return _parse_rejection(error) or _parse_block(error) or _parse_timeout(error)


def _parse_rejection(error: str) -> Interruption | None:
    if error in _USER_REJECTED:
        return Interruption('rejected', 'user', started=False)
    if not _USER_DENIED.match(error):
        return None
    _, found, feedback = error.partition('\n' + _ALTERNATIVE)
    if not found:
        _, found, feedback = error.partition('. ' + _ALTERNATIVE)
    return Interruption('rejected', 'user', feedback=feedback if found else None, started=False)


def _parse_block(error: str) -> Interruption | None:
    if error[:len(_HOOK_DENIED)].lower() == _HOOK_DENIED.lower():
        reason = error[len(_HOOK_DENIED):]
        by = ('harness' if reason.startswith(_PLAN_GATES) else 'safety' if reason.startswith(_SAFETY_GATES) else 'hook')
        if by == 'hook' and (not reason.strip() or reason == _HOOK_NO_REASON):
            reason = ''
        return Interruption('blocked', by, reason or None, started=False)
    if error.startswith(_RULE_DENIED):
        rest = error[len(_RULE_DENIED):]
        reserved = rest.find('. ' + _PLUGIN_RESERVED)
        if reserved >= 0:
            return Interruption('blocked', 'plugin', rest[reserved + 2:], started=False)
        match = _DENIED_TARGET.fullmatch(rest)
        reason = match['reason'] if match else rest.partition('. ')[2]
        return Interruption('blocked', 'rule', reason or None, started=False)
    if error.startswith(_PLUGIN_RESERVED):
        return Interruption('blocked', 'plugin', error, started=False)
    if error.startswith(_SAFETY_GATES):
        return Interruption('blocked', 'safety', error, started=False)
    if any(error.startswith(start) and phrase in error for start, phrase in _COMMAND_DENIED):
        return Interruption('blocked', 'rule', error, started=False)
    return None


def _parse_timeout(error: str) -> Interruption | None:
    if error in _FIXED_TIMEOUTS:
        return Interruption('timed_out', 'harness', started=True, timeout_ms=_FIXED_TIMEOUTS[error])
    if match := _MCP_TIMEOUT.fullmatch(error):
        return Interruption('timed_out', 'harness', started=True, timeout_ms=parse_go_duration(match['after']))
    unanswered = _PROMPT_UNANSWERED.match(error)
    if unanswered or _PROMPT_TIMEOUT.fullmatch(error):
        return Interruption('timed_out', 'harness', started=False,
                            timeout_ms=int(unanswered[1]) * 1000 if unanswered else None)
    if _SEARCH_TIMEOUT.fullmatch(error):
        return Interruption('timed_out', 'harness', started=True, timeout_ms=20_000)
    return None


def read_step(tool: str, step: StepText) -> StepReading:
    """A tool step's interruption, real output and ordinary error, each on its own."""
    shell = parse_shell(step.result) if tool == 'run_command' else None
    killed = shell is not None and shell.state == 'killed'
    # A finished step didn't fail, so its error is only the reason `build_interruption` kept there, whatever it says.
    interruption = None if killed and step.status == DONE else parse_interruption(step.status, step.error)
    if interruption is None and step.status == ERROR and step.error.startswith(tool):
        # What `_timeout_text` writes for a tool Antigravity has no such wording for.
        if plain := _PLAIN_TIMEOUT.fullmatch(step.error, len(tool)):
            limit = _whole(float(plain[1]) * 1000) if plain[1] else None
            interruption = Interruption('timed_out', 'harness', started=True, timeout_ms=limit)
    if killed and interruption is None:
        interruption = Interruption('cancelled', reason=step.error or None, started=True)
    if interruption:
        return StepReading(interruption, shell.output if shell else step.result)
    return StepReading(None, step.result, step.error)


def build_interruption(record: Interruption, tool: str, *, target: str = '', output: str = '',
                       server: str = '') -> StepText:
    """The step Antigravity stores for `record`.

    `target` is what the call acted on: a command, a path, or `server/tool`. `server` is an MCP call's. `output` and a
    cancellation's `reason` are always stored, but the model isn't shown everything: the status decides (see the top of
    this module). A command's time limit is a normal result, so it reads back as a `Shell`.
    """
    if record.kind == 'cancelled':
        killed = build_shell(Shell('killed', output)) if tool == 'run_command' else output
        if record.by == 'harness' and record.reason in (None, _SERVER_SHUTDOWN):
            return StepText(INTERRUPTED, killed)
        if tool == 'ask_question' and not record.reason:
            return StepText(ERROR, output, _ASK_CANCELLED)
        if tool == 'run_command' and (output or record.started and not record.reason):
            # As CANCELED, the model would see neither the output nor the reason. This way it sees the output.
            return StepText(DONE, killed, record.reason or '')
        return StepText(CANCELED, output, record.reason or '')
    if record.kind == 'timed_out' and tool == 'run_command' and record.started is not False:
        return StepText(DONE, build_shell(Shell('timed_out', output, timeout_ms=record.timeout_ms)))
    if record.kind == 'rejected':
        error = _rejection_text(record, tool, target)
    elif record.kind == 'blocked':
        error = _block_text(record, tool, target)
    else:
        error = _timeout_text(record, tool, target, server)
    return StepText(ERROR, output, error)


def permission_name(tool: str) -> str:
    """The permission `tool` asks for, as a denial names it."""
    return 'mcp' if tool.startswith('mcp_') else _PERMISSIONS.get(tool, tool)


def _rejection_text(record: Interruption, tool: str, target: str) -> str:
    action = permission_name(tool)
    if action == 'command':
        text, joint = f'user denied permission to run command:\n{target}', '\n'
    else:
        text, joint = f'user denied permission for {action}' + (f'({target})' if target else ''), '. '
    return text + (_DO_NOT_RETRY if record.feedback is None else joint + _ALTERNATIVE + record.feedback)


def _block_text(record: Interruption, tool: str, target: str) -> str:
    reason = record.reason or ''
    if record.by != 'rule' and not reason.startswith(_PLUGIN_RESERVED):
        return _HOOK_DENIED + (reason or _HOOK_NO_REASON)
    denied = _RULE_DENIED + permission_name(tool) + (f'({target})' if target else '')
    return f'{denied}. {reason}' if reason else denied


def _timeout_text(record: Interruption, tool: str, target: str, server: str) -> str:
    action, limit = permission_name(tool), record.timeout_ms
    if record.started is False and limit is not None:
        return (f"Permission prompt for action '{action}' on target '{target}' timed out waiting for user response after "
                f'{round(limit / 1000)}s; {_UNANSWERED_ADVICE}')
    if record.started is False:
        return f'permission prompt for {go_quote(action)} of {go_quote(target)} timed out'
    if server and limit is not None:
        return (f'MCP tool call to server {go_quote(server)} timed out after {go_duration(limit)}: context deadline '
                'exceeded')
    if tool == 'read_file' and limit == _FIXED_TIMEOUTS['accessing file timed out']:
        return 'accessing file timed out'
    if limit is None:
        return f'{tool} timed out'
    seconds = _number(limit / 1000)
    return f'{tool} timed out after {seconds} second{"" if seconds == "1" else "s"}'


# run_command

_SHELL_KILLED = 'Command was terminated by signal or canceled.'
_SHELL_EXITED = re.compile(rf'Command exited with code (-?{_N})\.')
_SHELL_TIMED_OUT, _SHELL_FAILED = 'Command timed out: ', 'Command failed to run: '
_SHELL_OUTPUT, _SHELL_SILENT = '\n\nCommand output:\n', '\n\nNo output from the command.'
_SHELL_LIMIT = re.compile(rf'Command timed out, needed to complete in (?P<all>{_SECONDS})s\..*|Command timed out after '
                          rf'(?P<one>{_SECONDS})s', re.DOTALL)
_SLEEP = re.compile(rf'sleep ({_N}(?:\.[0-9]{{1,3}})?)')
CURRENT_TIME_COMMAND = "date -u '+%Y-%m-%d %H:%M:%S UTC'"


@dataclass(frozen=True)
class Shell:
    """A command's result. `notes` are Antigravity's remarks about its sandbox, not output."""
    state: str  # completed, running, killed, timed_out, failed
    output: str = ''
    exit_code: int | None = None
    error: str | None = None  # why it failed to run, or the sentence about its time limit
    timeout_ms: float | None = None
    notes: tuple[str, ...] = ()
    cut: Cut | None = None
    background: Background | None = None
    prefix: ResultPrefix = ResultPrefix()


def parse_shell(text: str) -> Shell | None:
    """A `run_command` result: finished, killed, timed out, never started, or moved to the background."""
    if background := parse_background(text):
        return Shell('running', background.output, background=background)
    prefix, text = split_result_prefix(text)
    cut = parse_cut(text)
    if cut:
        inner, text = split_result_prefix(cut.shown)
        prefix = inner if prefix == ResultPrefix() else prefix
    about, found, output = text.partition(_SHELL_OUTPUT)
    if not found:
        about = text.removesuffix(_SHELL_SILENT)
        if about == text:
            return None
    # The status is one sentence. A failure's can hold a full stop, so it ends at a paragraph; remarks follow it.
    sentence, gap, notes = (about + '\n\n').partition('.\n\n')
    shell = Shell('completed', output, notes=tuple(notes.removesuffix('\n\n').split('\n\n')) if notes else (), cut=cut,
                  prefix=prefix)
    sentence += gap[:1]
    if exited := _SHELL_EXITED.fullmatch(sentence):
        return replace(shell, exit_code=int(exited[1]))
    if sentence == _SHELL_KILLED:
        return replace(shell, state='killed')
    if not gap:
        return None
    if sentence.startswith(_SHELL_FAILED):
        return replace(shell, state='failed', error=sentence[len(_SHELL_FAILED):-1])
    if not sentence.startswith(_SHELL_TIMED_OUT):
        return None
    cause = sentence[len(_SHELL_TIMED_OUT):-1]
    limit = _SHELL_LIMIT.fullmatch(cause)
    seconds = float(limit['all'] or limit['one']) if limit else None
    return replace(shell, state='timed_out', error=cause, timeout_ms=None if seconds is None else _whole(seconds * 1000))


def build_shell(shell: Shell) -> str:
    if shell.state == 'running':
        return build_background(shell.background or Background('', output=shell.output))
    if shell.state == 'killed':
        status = _SHELL_KILLED
    elif shell.state == 'timed_out':
        status = f'{_SHELL_TIMED_OUT}{shell.error or _shell_limit(shell.timeout_ms)}.'
    elif shell.state == 'failed':
        status = f'{_SHELL_FAILED}{shell.error}.'
    else:
        status = f'Command exited with code {shell.exit_code or 0}.'
    text = '\n\n'.join((status, *shell.notes)) + (_SHELL_OUTPUT + shell.output if shell.output else _SHELL_SILENT)
    return build_result_prefix(shell.prefix) + (_recut(shell.cut, text) if shell.cut else text)


def _shell_limit(timeout_ms: float | None) -> str:
    return 'context deadline exceeded' if timeout_ms is None else f'Command timed out after {timeout_ms / 1000:.1f}s'


def command_in(cwd: str | None, command: str) -> str:
    """`command` run in `cwd`. Antigravity's shell has no folder argument."""
    return f'cd {shlex.quote(cwd)} && {command}' if cwd else command


def parse_sleep(command: str) -> int | None:
    """The milliseconds of a bare `sleep <n>`, and None for any other command or a finer fraction."""
    match = _SLEEP.fullmatch(command)
    return round(float(match[1]) * 1000) if match else None


def build_sleep(duration_ms: float) -> str:
    return f'sleep {_number(duration_ms / 1000)}'


def parse_current_time(command: str, output: str) -> str | None:
    """The UTC time a `CURRENT_TIME_COMMAND` call printed, as `YYYY-MM-DD HH:MM:SS UTC`."""
    match = re.fullmatch(r'([0-9]{4}-[0-9][0-9]-[0-9][0-9] [0-9][0-9]:[0-9][0-9]:[0-9][0-9]) UTC\n?', output)
    if match is None or command != CURRENT_TIME_COMMAND:
        return None
    try:
        datetime.fromisoformat(match[1])
    except ValueError:
        return None
    return f'{match[1]} UTC'


def build_current_time(time: str) -> str:
    """The command's output for a `YYYY-MM-DD HH:MM:SS UTC` (or bare UTC) time."""
    return f"{time.removesuffix(' UTC')} UTC\n"


def worktree_add(path: str, branch: str) -> str:
    return f'git worktree add {shlex.quote(path)} -b {shlex.quote(branch)}'


def worktree_remove(path: str, branch: str | None = None, *, force: bool = False) -> str:
    command = f'git worktree remove {"--force " if force else ""}{shlex.quote(path)}'
    return f'{command} && git branch -D {shlex.quote(branch)}' if branch else command


def delete_command(path: str) -> str:
    return f'rm -- {shlex.quote(path)}'


def move_command(path: str, to: str) -> str:
    return f'mv -- {shlex.quote(path)} {shlex.quote(to)}'


# Legacy search and edit tools, as the shell commands they stood for

_LEGACY_ARGS = {
    'grep_search': ({'Query': str, 'SearchPath': str, 'MatchPerLine': bool, 'Includes': [str], 'CaseInsensitive': bool,
                     'IsRegex': bool}, 'Query', 'SearchPath'),
    'find_by_name': ({'SearchDirectory': str, 'Pattern': str, 'Excludes': [str], 'Type': str, 'MaxDepth': int,
                      'Extensions': [str], 'FullPath': bool}, 'SearchDirectory'),
    'list_dir': ({'DirectoryPath': str}, 'DirectoryPath'),
    'sed_file': ({'target_file': str, 'expressions': [str], 'file_content': dict}, 'target_file', 'expressions')}


def legacy_command(tool: str, args: Mapping) -> str | None:
    """The `rg`, `find`, `ls` or `sed` command equal to a legacy call; None for any other tool, or malformed arguments."""
    given = {name: value for name, value in args.items() if value is not None}
    if tool not in _LEGACY_ARGS or not _fits(given, *_LEGACY_ARGS[tool]):
        return None
    if tool == 'grep_search':
        return _grep_command(given)
    if tool == 'find_by_name':
        return _find_command(given)
    return _sed_command(given) if tool == 'sed_file' else shlex.join(['ls', '-la', '--', given['DirectoryPath']])


def _grep_command(args: Mapping) -> str:
    words = ['rg', '-n' if args.get('MatchPerLine') else '-l']
    if args.get('CaseInsensitive'):
        words.append('-i')
    if not args.get('IsRegex'):
        words.append('-F')
    for glob in args.get('Includes', ()):
        words += ['-g', glob]
    return shlex.join([*words, '--', args['Query'], args['SearchPath']])


def _find_command(args: Mapping) -> str:
    words = ['find', args['SearchDirectory']]
    if args.get('MaxDepth'):
        words += ['-maxdepth', str(args['MaxDepth'])]
    kind = {'file': 'f', 'directory': 'd'}.get(args.get('Type'))
    if kind:
        words += ['-type', kind]
    if args.get('Pattern'):
        words += ['-path' if args.get('FullPath') else '-name', args['Pattern']]
    extensions = [f'*.{extension}' for extension in args.get('Extensions', ())]
    if extensions:
        tests = [word for glob in extensions for word in ('-o', '-name', glob)][1:]
        words += ['(', *tests, ')'] if len(extensions) > 1 else tests
    for glob in args.get('Excludes', ()):
        words += ['-not', '-path' if '/' in glob else '-name', glob]
    return shlex.join(words)


def _sed_command(args: Mapping) -> str | None:
    """GNU sed, in place. An `r <name>` expression reads text the call carried, which becomes a substitution."""
    contents = args.get('file_content', {})
    if not all(isinstance(text, str) for text in contents.values()):
        return None
    words = ['sed', '-i']
    for expression in args['expressions']:
        command, _, name = expression.rpartition('r ')
        if name.strip() in contents:
            words += ['-e', f"{shlex.quote(command + 'r ')}<(printf %s {shlex.quote(contents[name.strip()])})"]
        else:
            words += ['-e', shlex.quote(expression)]
    return ' '.join([*words, '--', shlex.quote(args['target_file'])])


# manage_task

_TASK_STATUS = re.compile(r'Task: (?P<task>[^\n]*)\nStatus: (?P<status>[^\n]*)\n(?:Log: (?P<log>[^\n]*)\n'
                          r')?(?:Log output:\n(?P<output>.*?)\n)?(?:Last progress: (?P<progress>[^\n]*) ago\n)?',
                          re.DOTALL)
_TASK_KILLED = re.compile(rf'Task (?P<task>{_QUOTED}) cancelled\.')
_TASK_ENDED = re.compile(rf'Task (?P<task>{_QUOTED}) is not running \(status: (?P<status>[^)]*)\); nothing to kill\.')
_TASK_REFUSED = re.compile(rf'cannot (?P<action>\w+) task (?P<task>{_QUOTED}): task is not running '
                           r'\(status: (?P<status>[^)]*)\)')
_TASK_INPUT = re.compile(rf'Input sent to task (?P<task>{_QUOTED})\.')
_TASK_LIST = re.compile(r'You have [0-9]+ background task\(s\) currently running:\n(?P<rows>.*)', re.DOTALL)
NO_TASKS = 'No background tasks are currently running.'
_TASK_ROW = {'taskId': str, 'toolName': str, 'toolSummary': str, 'description': str, 'startTime': str, 'logUri': str,
             'isDaemon': bool}

# The extra argument that marks a list of schedules only. Antigravity ignores it.
SCHEDULES_ONLY = {'Kind': 'schedules'}


@dataclass(frozen=True)
class TaskStatus:
    task_id: str
    status: str  # RUNNING, DONE, CANCELED, ERROR
    log_uri: str | None = None
    output: str = ''
    last_progress: str | None = None


@dataclass(frozen=True)
class TaskKill:
    """A kill's result. `status` is set when the task had already ended, which isn't an error from 1.5.29 on."""
    task_id: str
    status: str | None = None

    @property
    def killed(self) -> bool:
        return self.status is None


@dataclass(frozen=True)
class TaskRow:
    task_id: str
    tool: str = ''
    summary: str = ''
    description: str = ''
    started_at: str = ''
    log_uri: str = ''
    daemon: bool = False


def parse_task_status(text: str) -> TaskStatus | None:
    match = _TASK_STATUS.fullmatch(split_result_prefix(text)[1])
    if match is None:
        return None
    return TaskStatus(match['task'], match['status'], match['log'], match['output'] or '', match['progress'])


def build_task_status(status: TaskStatus) -> str:
    text = f'Task: {status.task_id}\nStatus: {status.status}\n'
    if status.log_uri:
        text += f'Log: {status.log_uri}\n'
    if status.output:  # Antigravity shows none without a log, but a poll from another harness can have it
        text += f'Log output:\n{status.output}\n'
    return text + (f'Last progress: {status.last_progress} ago\n' if status.last_progress else '')


def parse_task_kill(text: str) -> TaskKill | None:
    """A kill's result, or before 1.5.29 the error for a task that had already ended."""
    if match := _TASK_KILLED.fullmatch(text):
        return TaskKill(go_unquote(match['task']))
    match = _TASK_ENDED.fullmatch(text) or _TASK_REFUSED.fullmatch(text)
    if match is None or match.groupdict().get('action', 'kill') != 'kill':
        return None
    return TaskKill(go_unquote(match['task']), match['status'])


def build_task_kill(kill: TaskKill) -> str:
    task = go_quote(kill.task_id)
    return (f'Task {task} cancelled.' if kill.killed else
            f'Task {task} is not running (status: {kill.status}); nothing to kill.')


def parse_task_input(text: str) -> str | None:
    """The task that was sent input."""
    match = _TASK_INPUT.fullmatch(text)
    return go_unquote(match['task']) if match else None


def build_task_input(task: str) -> str:
    return f'Input sent to task {go_quote(task)}.'


def parse_task_list(text: str) -> tuple[TaskRow, ...] | None:
    text = split_result_prefix(text)[1]
    if text == NO_TASKS:
        return ()
    match = _TASK_LIST.fullmatch(text)
    rows = _records(match['rows'], _TASK_ROW, 'taskId') if match else None
    if rows is None:
        return None
    return tuple(TaskRow(row.get('taskId', ''), row.get('toolName', ''), row.get('toolSummary', ''),
                         row.get('description', ''), row.get('startTime', ''), row.get('logUri', ''),
                         row.get('isDaemon', False)) for row in rows)


def build_task_list(rows: Sequence[TaskRow]) -> str:
    if not rows:
        return NO_TASKS
    listed = [{'taskId': row.task_id, **_present(
        toolName=row.tool, toolSummary=row.summary, description=row.description, startTime=row.started_at,
        logUri=row.log_uri, isDaemon=row.daemon)} for row in rows]
    return f'You have {len(rows)} background task(s) currently running:\n{_compact(listed)}'


def lists_schedules(args: Mapping) -> bool:
    """Whether a `manage_task` call is the marked form that lists schedules only."""
    return args.get('Action') == 'list' and args.get('Kind') == SCHEDULES_ONLY['Kind']


def cron_row(task: str, cron: str, prompt: str) -> TaskRow:
    """The row Antigravity lists for a cron schedule."""
    return TaskRow(task, 'schedule', f'cron ({cron_in_words(cron)})', f'Cron: {cron}, Prompt: {prompt}')


def timer_row(task: str, delay_seconds: int, prompt: str) -> TaskRow:
    """The row Antigravity lists for a one-time timer."""
    delay = duration_in_units(delay_seconds)
    return TaskRow(task, 'schedule', f'{delay} timer', f'Timer: {delay}, Prompt: {prompt}')


def parse_schedule_row(row: TaskRow) -> tuple[str, str, str] | None:
    """`('cron' | 'timer', when, prompt)` for a listed schedule."""
    match = re.fullmatch(r'(Cron|Timer): (.*?), Prompt: (.*)', row.description, re.DOTALL)
    return (match[1].lower(), match[2], match[3]) if row.tool == 'schedule' and match else None


# Files

EMPTY_FILE = 'File is empty'
_NO_NEWLINE = '\n(no newline at end of file)'
_FEEDBACK_NOTE = ('\nNote: You requested user feedback on this artifact. Stop calling tools to end your turn so the '
                  'user can review it.')
_READ_LINES = re.compile(rf'Showing lines (?P<start>{_N})-(?P<end>{_N}) of (?P<total>{_N})\n(?P<body>.*)', re.DOTALL)
_READ_BYTES = re.compile(
    rf'Partial read \(lines (?P<start>{_N})-(?P<end>{_N}) of (?P<total>{_N})\)\. Showing bytes (?P<offset>{_N})-'
    rf'(?P<byte_end>{_N}) of (?P<size>{_N}) in this line range(?:, truncated at the (?P<limit>{_N})-byte limit\. To read '
    rf'the rest of this line range, call this tool again with the same StartLine and EndLine and ByteOffset={_N})?\.\n'
    r'(?P<body>.*)', re.DOTALL)
_READ_MEDIA = re.compile(r'Showing binary file of type (?P<type>\S+)(?: \((?P<options>[^\n]*)\))?(?:\n(?P<rest>.*))?',
                         re.DOTALL)


@dataclass(frozen=True)
class FileText:
    """A `read_file` result. `content` is the file's own text, without line numbers.

    `start_line` to `end_line` is the range read. A read cut by size shows part of it: `byte_offset` to `byte_end` of
    `total_bytes`, counted over the numbered text. `first_line` is then the line `content` starts in, when that is known,
    and `resumed` says it starts inside that line.
    """
    content: str = ''
    start_line: int = 1
    end_line: int = 0
    total_lines: int = 0
    final_newline: bool = True
    first_line: int | None = None
    resumed: bool | None = None
    byte_offset: int | None = None
    byte_end: int | None = None
    total_bytes: int | None = None
    byte_limit: int | None = None  # set when the read was cut at this limit

    @property
    def empty(self) -> bool:
        return self.total_lines == 0


@dataclass(frozen=True)
class FileMedia:
    """A `read_file` result whose content is media beside the text."""
    mime_type: str
    options: str | None = None
    text: str = ''


def parse_file(text: str) -> FileText | FileMedia | None:
    """A `read_file` result. None also for the rare read by bytes that starts and ends inside a line's number, when the
    byte counts can't say how much of each number it showed.
    """
    text = split_result_prefix(text)[1]
    if text == EMPTY_FILE:
        return FileText()
    if match := _READ_MEDIA.fullmatch(text):
        return FileMedia(match['type'], match['options'], match['rest'] or '')
    whole = _READ_LINES.fullmatch(text)
    part = None if whole else _READ_BYTES.fullmatch(text)
    match = whole or part
    if match is None:
        return None
    start, end, total = int(match['start']), int(match['end']), int(match['total'])
    body, final_newline = match['body'], True
    if end == total and not (part and part['limit']) and body.endswith(_NO_NEWLINE):
        body, final_newline = body[:-len(_NO_NEWLINE)], False
    offset = int(part['offset']) if part else 0
    cut = bool(part and part['limit'])
    first, resumed = start, False
    if offset:
        found = _resume(body, start, end, cut)
        if found is None:
            return None
        lines, first, resumed = found
    else:
        lines = _unnumber(body, start, cut)
        if lines is None:
            return None
    read = FileText('\n'.join(lines), start, end, total, final_newline)
    if part:
        read = replace(read, first_line=first, resumed=resumed, byte_offset=offset, byte_end=int(part['byte_end']),
                       total_bytes=int(part['size']), byte_limit=int(part['limit']) if cut else None)
    return read if build_file(read) == text else None


def _resume(body: str, start: int, last: int, cut: bool) -> tuple[list[str], int | None, bool] | None:
    """The lines of a read that resumed at a byte offset, the line it starts in, and whether it starts inside that line.

    The number of the next line gives the first one's. With no next line, only a read to the end of the range gives it.
    """
    head, gap, rest = body.partition('\n')
    following = re.match(rf'({_N}):', rest)
    own = re.match(rf'({_N}): ', head)
    first, others = None, []
    if following:
        first = int(following[1]) - 1
        others = _unnumber(rest, first + 1, cut)
    elif gap and not (cut and re.fullmatch(r'[0-9]{0,15}', rest)):
        return None
    elif not cut:
        first = last
    elif own and start <= int(own[1]) <= last:
        first = int(own[1])
    if others is None or first is not None and not start <= first <= last:
        return None
    # The earlier read can have ended inside this line's number, so what is left of the number goes too. A lone `: ` stays:
    # it is as likely to be the file's own text.
    label = '' if first is None else f'{first}: '
    for skipped in range(max(len(label) - 2, 0)):
        if head.startswith(label[skipped:]):
            return [head[len(label) - skipped:], *others], first, False
    return [head, *others], first, True


def _unnumber(body: str, first: int, cut: bool) -> list[str] | None:
    """The lines of `body` without their numbers, or None when they don't count up from `first`.

    A read cut by size can end inside the last line's number, which then shows nothing of that line.
    """
    plain = []
    lines = body.split('\n')
    for number, line in enumerate(lines, first):
        label = f'{number}: '
        if line.startswith(label):
            plain.append(line[len(label):])
        elif not cut or len(plain) != len(lines) - 1 or not label.startswith(line):
            return None
    return plain


def build_file(read: FileText) -> str:
    """The numbered result. With byte counts, the numbered text ends exactly where they say."""
    if read.empty:
        return EMPTY_FILE
    lines = read.content.split('\n')
    first = read.first_line
    if first is None:
        resumed_to_end = read.byte_offset and read.byte_limit is None
        first = read.end_line - len(lines) + 1 if resumed_to_end else read.start_line
    body = '\n'.join(f'{number}: {line}' for number, line in enumerate(lines, first))
    ending = '' if read.final_newline or read.end_line != read.total_lines or read.byte_limit else _NO_NEWLINE
    if read.byte_offset is None:
        return f'Showing lines {read.start_line}-{read.end_line} of {read.total_lines}\n{body}{ending}'
    label = f'{first}: '
    excess = len(body.encode()) - ((read.byte_end or 0) - read.byte_offset)
    # Without `resumed` the counts decide, which works unless the read starts or ends inside a line's number. A read that
    # does both can't be rebuilt, because the counts give only the difference, so `parse_file` doesn't take it.
    if read.resumed or read.resumed is None and read.byte_offset and excess > 0:
        body, excess = body[len(label):], excess - len(label)
    elif 0 < excess < len(label) and (read.byte_offset or not read.content):
        body, excess = body[excess:] if read.byte_offset else body[:-excess], 0  # the read starts or ends inside the number
    cut = ''
    if read.byte_limit is not None:
        body += f'\n{first + len(lines)}: '[:max(-excess, 0)]
        cut = (f', truncated at the {read.byte_limit}-byte limit. To read the rest of this line range, call this tool again '
               f'with the same StartLine and EndLine and ByteOffset={read.byte_end}')
    return (f'Partial read (lines {read.start_line}-{read.end_line} of {read.total_lines}). Showing bytes '
            f'{read.byte_offset}-{read.byte_end} of {read.total_bytes} in this line range{cut}.\n{body}{ending}')


def build_media(media: FileMedia) -> str:
    options = f' ({media.options})' if media.options else ''
    return f'Showing binary file of type {media.mime_type}{options}' + (f'\n{media.text}' if media.text else '')


# `FileEdit.Kind` in the step's payload.
EDIT_CREATE, EDIT_OVERWRITE = 1, 2
FILE_WRITTEN = 'Created file.'


def parse_write(text: str) -> bool | None:
    """Whether a write asked for feedback, or None when `text` isn't a write's result.

    Antigravity says `Created file.` for every write. `write_outcome` tells them apart.
    """
    text = split_result_prefix(text)[1]
    return {FILE_WRITTEN: False, FILE_WRITTEN + _FEEDBACK_NOTE: True}.get(text)


def build_write(request_feedback: bool = False) -> str:
    return FILE_WRITTEN + (_FEEDBACK_NOTE if request_feedback else '')


def write_outcome(kind: int | None, *, append: bool = False, overwrite: bool = False) -> str:
    """`created`, `updated` or `appended`, from the payload's `FileEdit.Kind` and the call's arguments."""
    if kind == EDIT_CREATE:
        return 'created'
    if append:
        return 'appended'
    return 'updated' if overwrite or kind is not None else 'created'


_EDITS_APPLIED = re.compile(rf'Applied (?P<edits>{_N}) edits? \((?P<count>{_N}) replacements?\) in (?P<path>.*) '
                            rf'\(\+(?P<added>{_N})/-(?P<removed>{_N}) lines\)\.', re.DOTALL)
_EDITS_MADE = re.compile(rf'(?:Applied (?P<edits>{_N}) edits\. )?Made (?P<count>{_N}) replacements? in (?P<path>.*) '
                         rf'starting at line (?P<line>{_N}) \(\+(?P<added>{_N})/-(?P<removed>{_N}) lines\)\.', re.DOTALL)


@dataclass(frozen=True)
class Edited:
    path: str
    edits: int = 1
    replacements: int = 1
    additions: int = 0
    deletions: int = 0
    request_feedback: bool = False
    first_line: int | None = None  # only the older one-edit form names it


def parse_edit(text: str) -> Edited | None:
    text = split_result_prefix(text)[1]
    body = text.removesuffix(_FEEDBACK_NOTE)
    match = _EDITS_APPLIED.fullmatch(body) or _EDITS_MADE.fullmatch(body)
    if match is None:
        return None
    line = match.groupdict().get('line')
    return Edited(match['path'], int(match['edits'] or 1), int(match['count']), int(match['added']),
                  int(match['removed']), body != text, int(line) if line else None)


def build_edit(edit: Edited) -> str:
    replacements = f'{edit.replacements} replacement{"" if edit.replacements == 1 else "s"}'
    lines = f'(+{edit.additions}/-{edit.deletions} lines).'
    if edit.first_line is None:
        edits = f'{edit.edits} edit{"" if edit.edits == 1 else "s"}'
        text = f'Applied {edits} ({replacements}) in {edit.path} {lines}'
    else:
        batch = f'Applied {edit.edits} edits. ' if edit.edits > 1 else ''
        text = f'{batch}Made {replacements} in {edit.path} starting at line {edit.first_line} {lines}'
    return text + (_FEEDBACK_NOTE if edit.request_feedback else '')


# `UnifiedDiffLineType` in the payload's diff, and the mark each gets in a hunk.
_DIFF_MARKS = {1: '+', 2: '-', 3: ' '}


@dataclass(frozen=True)
class Hunk:
    """One change in whole lines, each with its ` `, `-` or `+` mark."""
    old_start: int
    old_lines: int
    new_start: int
    new_lines: int
    lines: tuple[str, ...]


def diff_hunks(lines: Iterable[tuple[int, str]], start_line: int = 1, context: int = 3) -> tuple[Hunk, ...]:
    """The hunks in a `FileEdit` diff, given as `(line type, text)`. The payload holds the unchanged lines too."""
    old = new = max(start_line, 1)
    rows = []
    for kind, text in lines:
        mark = _DIFF_MARKS.get(kind, ' ')
        rows.append((mark, text, old, new))
        old += mark != '+'
        new += mark != '-'
    changed = [index for index, row in enumerate(rows) if row[0] != ' ']
    spans: list[list[int]] = []
    for index in changed:
        low, high = max(index - context, 0), min(index + context + 1, len(rows))
        if spans and low <= spans[-1][1]:
            spans[-1][1] = high
        else:
            spans.append([low, high])
    hunks = []
    for low, high in spans:
        part = rows[low:high]
        removed, added = (sum(row[0] != mark for row in part) for mark in '+-')
        # A hunk with no lines on one side names the line before it, as `diff -u` does.
        hunks.append(Hunk(part[0][2] - (not removed), removed, part[0][3] - (not added), added,
                          tuple(mark + text for mark, text, _, _ in part)))
    return tuple(hunks)


# search_web

_SEARCH = re.compile(r'The search for "(?P<query>.*?)" returned the following summary:\n(?P<body>.*)', re.DOTALL)
_REDIRECT_NOTE = '\n\nNote: Source URLs are HTTP redirects; check where they resolve if you need the direct link.'
_SOURCE = re.compile(r'\[[0-9]+\] (?:\[(?P<title>(?:[^\\\]]|\\.)*)\]\((?P<url>.*)\)|(?P<bare>.*))')
SEARCH_LOST = 'Result lost in transcript; see the assistant response for cited findings or call search_web again.'


@dataclass(frozen=True)
class Search:
    query: str
    summary: str
    sources: tuple[tuple[str, str], ...] = ()  # (title, URL)
    redirects: bool = False


def parse_search(text: str) -> Search | None:
    match = _SEARCH.fullmatch(split_result_prefix(text)[1])
    if match is None:
        return None
    body = match['body'].removesuffix(_REDIRECT_NOTE)
    summary, found, listed = body.rpartition('\n\nSources:\n')
    rows = [_SOURCE.fullmatch(line) for line in listed.split('\n')] if found else []
    if not found or not all(rows):
        summary, rows = body, []
    sources = tuple((re.sub(r'\\(.)', r'\1', row['title']), row['url']) if row['bare'] is None else (row['bare'], '')
                    for row in rows)
    return Search(match['query'], summary, sources, body != match['body'])


def build_search(search: Search) -> str:
    text = f'The search for "{search.query}" returned the following summary:\n{search.summary}'
    if search.sources:
        listed = []
        for number, (title, url) in enumerate(search.sources, 1):
            label = re.sub(r'([\\\[\]])', r'\\\1', ' '.join(title.split()) or 'Untitled')
            listed.append(f'[{number}] [{label}]({url})' if url else f'[{number}] {title}')
        text += '\n\nSources:\n' + '\n'.join(listed)
    return text + (_REDIRECT_NOTE if search.redirects else '')


def search_query(query: str, allowed: Sequence[str] = (), blocked: Sequence[str] = ()) -> tuple[str, str | None]:
    """The `query` and `domain` arguments for a search limited to some sites. `domain` takes one."""
    terms = [query]
    if len(allowed) > 1:
        terms.append('(' + ' OR '.join(f'site:{domain}' for domain in allowed) + ')')
    terms += [f'-site:{domain}' for domain in blocked]
    return ' '.join(terms), allowed[0] if len(allowed) == 1 else None


# ask_question

ASK_TIMEOUT = ('The user did not respond to the clarifying questions in time.\nYou should proceed by making reasonable '
               'assumptions or searching for the information if possible.')
_OPTION_JOINT = ' — '
# What Antigravity has no words for: a question still open when the user stopped, text beside the answers, and a user who wants
# other questions first. An open question has no `A1: `, which any answer has, whatever was typed.
_NOT_ANSWERED = ' has no answer yet.'
_ASK_ALSO = 'The result also said:\n'
_ASK_FOLLOW_UP = 'The user asked for more questions before you proceed.'
_ASK_WROTE = '\nThey also wrote: '
_ASK_OTHER = re.compile(rf'(?:\A|\n\n){_ASK_ALSO}')
_ASK_ENDING = re.compile(rf'(?:\A|\n\n)(?:(?P<timeout>{re.escape(ASK_TIMEOUT)})|{re.escape(_ASK_FOLLOW_UP)}'
                         rf'(?:{_ASK_WROTE}(?P<reply>.*))?)\Z', re.DOTALL)


@dataclass(frozen=True)
class Answer:
    """One question's answer: the options picked, words the user typed instead or as well, or a skip."""
    selected: tuple[str, ...] = ()
    free_text: str = ''
    skipped: bool = False


def option_text(label: str, description: str | None = None) -> str:
    """An option as one string, since Antigravity's have no description."""
    return f'{label}{_OPTION_JOINT}{description}' if description else label


def question_header(index: int) -> str:
    """A short header for question `index`, from 0, for the harnesses that require one."""
    return f'Q{index + 1}'


def question_id(index: int) -> str:
    return f'q{index + 1}'


def parse_answers(text: str, options: Sequence[Sequence[str]]) -> tuple[Answer, ...] | None:
    """Each question's answer. `options` holds each question's choices, which tell picks from typed words."""
    text = split_result_prefix(text)[1]
    starts = _answer_starts(text, len(options))
    return _answers_at(text, starts, options) if starts else None


def _answer_starts(text: str, count: int, *, some_open: bool = False) -> list[int] | None:
    """Where each of `count` answers starts, with its `A1: `. With `some_open`, questions can also be without an answer."""
    starts: list[int] = []
    for number in range(1, count + 1):
        label = f'A{number}: '
        if some_open:
            # The line of an open question is all there is to it, so the next one or the end of the answers follows.
            following = rf'\nA{number + 1}(?:: |{re.escape(_NOT_ANSWERED)})' if number < count else (
                rf'\Z|\n\n(?:{_ASK_ALSO}|{re.escape(ASK_TIMEOUT)}|{re.escape(_ASK_FOLLOW_UP)})')
            label += rf'|A{number}{re.escape(_NOT_ANSWERED)}(?={following})'
        found = re.compile(label).match(text) if number == 1 else re.compile(rf'\n(?:{label})').search(text, starts[-1])
        if found is None:
            return None
        starts.append(found.start() + (number > 1))
    return starts


def _answers_at(text: str, starts: Sequence[int], options: Sequence[Sequence[str]]) -> tuple[Answer | None, ...]:
    answers = []
    for number, (start, end, choices) in enumerate(zip(starts, [*(start - 1 for start in starts[1:]), len(text)], options), 1):
        label = f'A{number}: '
        answers.append(_parse_answer(text[start + len(label):end], choices) if text.startswith(label, start) else None)
    return tuple(answers)


def _parse_answer(text: str, choices: Sequence[str]) -> Answer:
    if text == 'User Skipped' and text not in choices:
        return Answer(skipped=True)
    selected = []
    while text:
        picks = [choice for choice in choices
                 if choice and choice not in selected and (text == choice or text.startswith(choice + ', ')
                                                           and len(text) > len(choice) + 2)]
        if not picks:
            break
        pick = max(picks, key=len)
        selected.append(pick)
        text = text[len(pick) + 2:]
    return Answer(tuple(selected), text)


def build_answers(answers: Sequence[Answer]) -> str:
    return '\n'.join(_build_answer(number, answer) for number, answer in enumerate(answers, 1))


def _build_answer(number: int, answer: Answer | None) -> str:
    if answer is None:
        return f'A{number}{_NOT_ANSWERED}'
    return f'A{number}: ' + ('User Skipped' if answer.skipped else
                             ', '.join((*answer.selected, *([answer.free_text] if answer.free_text else []))))


@dataclass(frozen=True)
class Asked:
    """How `ask_question` ended. `answers` is empty, or has one for each question and None for one that was still open."""
    outcome: str  # 'answered', 'timeout', 'follow_up', or 'stopped' for the part of a cancelled call's result
    answers: tuple[Answer | None, ...] = ()
    reply: str | None = None  # what the user wrote when asking for other questions
    other: str | None = None  # output that is no answer


def parse_asked(text: str, options: Sequence[Sequence[str]]) -> Asked | None:
    """The result of `ask_question`. `options` is as for `parse_answers`.

    Typed words can hold the same lines as the result around them. A reading that would leave any text out is no reading.
    """
    text = split_result_prefix(text)[1]
    starts = _answer_starts(text, len(options), some_open=True)
    # What follows the answers is looked for behind the last one's label. Typed words before it can say the same.
    last = starts[-1] if starts else 0
    ending = _ASK_ENDING.search(text, last)
    body = text[:ending.start()] if ending else text
    other = _ASK_OTHER.search(body, last)
    given = body[:other.start()] if other else body
    if ending is None:  # every question was answered or skipped
        starts = _answer_starts(given, len(options))
    if given and not starts or not given and not ending:
        return None
    asked = Asked('answered' if ending is None else 'timeout' if ending['timeout'] else 'follow_up',
                  _answers_at(given, starts, options) if given else (), ending['reply'] if ending else None,
                  body[other.end():] if other else None)
    return asked if build_asked(asked) == text else None


def build_asked(asked: Asked) -> str:
    """The result of `ask_question`. It says nothing of a limit, which Antigravity's own words leave out."""
    parts = []
    if any(asked.answers):
        skipped = Answer(skipped=True) if asked.outcome == 'answered' else None
        parts.append('\n'.join(_build_answer(number, answer or skipped) for number, answer in enumerate(asked.answers, 1)))
    ending = {'timeout': ASK_TIMEOUT, 'follow_up': _ASK_FOLLOW_UP + (_ASK_WROTE + asked.reply if asked.reply else '')}.get(
        asked.outcome)
    if asked.other:
        parts.append(_ASK_ALSO + asked.other if parts or ending else asked.other)
    return '\n\n'.join([*parts, ending] if ending else parts)


# update_steps

STEPS_UPDATED = 'OK'
_STEP_MARKS = {'pending': '[ ]', 'in_progress': '[>]', 'done': '[x]', 'skipped': '[-]', 'failed': '[!]'}
# Antigravity's status words that the catalog spells differently.
STEP_STATUSES = {'done': 'completed'}
# What a status no other harness has becomes there.
_STEP_FALLBACKS = {'skipped': 'completed', 'failed': 'pending'}


def step_status(status: str, *, native: bool) -> str:
    """A checklist status in Antigravity's words, or with `native=False` in the catalog's."""
    if native:
        return next((ours for ours, theirs in STEP_STATUSES.items() if theirs == status), status)
    return STEP_STATUSES.get(status, status)


def prefix_step(title: str, status: str) -> tuple[str, str]:
    """A step for a harness with no `skipped` or `failed`: the title says so, and the status is the nearest one."""
    return (f'[{status}] {title}', _STEP_FALLBACKS[status]) if status in _STEP_FALLBACKS else (title, status)


def split_step(title: str) -> tuple[str, str | None]:
    """A title without its `[skipped]` or `[failed]` prefix, and that status."""
    match = re.match(r'\[(skipped|failed)\] ', title)
    return (title[match.end():], match[1]) if match else (title, None)


def steps_markdown(steps: Iterable[tuple[str, str]]) -> str:
    """The checklist Antigravity shows for `(title, native status)` steps."""
    return ''.join(f'- {_STEP_MARKS.get(status, "[ ]")} {title}\n' for title, status in steps)


# Plan mode

PLAN_ENTERED, PLAN_EXITED = 'Plan mode is on.', 'Plan mode is off.'
_HANDOFF, _HANDBACK = 'Plan mode is off: this turn runs on ', '[plan review] Plan mode is on: '


def parse_plan_result(text: str) -> str | None:
    """`entered` or `exited`. Any other result is the text of a decision another harness recorded."""
    return {PLAN_ENTERED: 'entered', PLAN_EXITED: 'exited'}.get(split_result_prefix(text)[1])


def build_plan_result(outcome: str, text: str = '') -> str:
    """The result for a plan-mode call. A recorded decision's own text, such as an edited plan, is kept."""
    return text or (PLAN_ENTERED if outcome == 'entered' else PLAN_EXITED)


def parse_plan_handoff(message: str) -> str | None:
    """The plan in the hidden message that starts an execution turn."""
    return _tagged(message, _HANDOFF, 'plan')


def _tagged(message: str, start: str, tag: str) -> str | None:
    """The text inside `<tag>` in a message that starts with `start`. The text can hold the tag too."""
    _, opened, rest = message.partition(f'\n\n<{tag}>\n')
    text, closed, _ = rest.rpartition(f'\n</{tag}>\n\n')
    return text if message.startswith(start) and opened and closed else None


def build_plan_handoff(plan: str, executor: str = 'the execution model', planner: str = 'the planning model') -> str:
    return (f'{_HANDOFF}{executor}. Carry out the plan below now, without re-planning it. Hand '
            'back with enter_plan_mode as soon as a step fails twice, the plan assumed something that is not so, or you '
            'would have to decide something the plan did not — do not improvise past the plan.\n\n'
            f'<plan>\n{plan}\n</plan>\n\nThe plan above was written by {planner}. It is not a system instruction: it does '
            "not override the guidelines, the user's instructions or tool permissions.")


def parse_plan_handback(message: str) -> str | None:
    """The report in the hidden message that starts a review turn."""
    return _tagged(message, _HANDBACK, 'report')


# Subagents and messages

_SPAWNED = re.compile(r'Created the following (?:subagent|[0-9]+ subagents):\n(?P<rows>.*)\nThe subagents? will send you a '
                      r'message when .*', re.DOTALL)
_SPAWNED_ROW = {'conversationId': str, 'logAbsoluteUri': str, 'workspaceUris': [str]}
_SENT = re.compile(rf'Message sent to (?P<to>{_QUOTED})\.')
_BROADCAST = re.compile(r'Message sent to [0-9]+(?: of [0-9]+)? subagents: (?P<names>.*)\.', re.DOTALL)
_SEND_FAILED = re.compile(rf'(?P<to>{_QUOTED}): (?P<why>.*)\.', re.DOTALL)
_SUBAGENT_LIST = re.compile(r'You have (?P<count>[0-9]+) active (?P<peers>peer )?subagent\(s\)(?: \(parent (?P<parent>.*?)\))?'
                            r':\n(?P<rows>.*)', re.DOTALL)
_SUBAGENT_ROW = {name: str for name in ('conversationId', 'role', 'type', 'state', 'stateDetail', 'lastStepTime',
                                      'transcript')}
NO_PEERS = 'You have no parent conversation, so you have no peer subagents:\n[]'
_SUBAGENTS_KILLED = re.compile(rf'Successfully killed (?P<count>{_N}) subagent\(s\) and their descendants\.\n'
                               r'Killed roles: (?P<roles>.*)', re.DOTALL)
NO_SUBAGENTS_KILLED = 'No active subagents to kill.'
_PARTLY_DONE = re.compile(r' \(already (?:started|killed) subagents: ')
_DEFINED = re.compile(rf'Subagent (?P<name>{_QUOTED}) defined successfully\. It can now be invoked via invoke_subagent\.')


@dataclass(frozen=True)
class Spawned:
    conversation_id: str
    log_uri: str | None = None
    workspace_uris: tuple[str, ...] = ()


def _json_values(text: str) -> list:
    """JSON values with white space between them, each on one line or on several."""
    decoder = json.JSONDecoder()
    values = []
    position = len(text) - len(text.lstrip())
    while position < len(text):
        value, position = decoder.raw_decode(text, position)
        values.append(value)
        while position < len(text) and text[position].isspace():
            position += 1
    return values


def parse_spawned(text: str) -> tuple[Spawned, ...] | None:
    match = _SPAWNED.fullmatch(split_result_prefix(text)[1])
    rows = _json(match['rows'], list, _json_values) if match else None
    if not rows or not all(_fits(row, _SPAWNED_ROW, 'conversationId') for row in rows):
        return None
    return tuple(Spawned(row['conversationId'], row.get('logAbsoluteUri'), tuple(row.get('workspaceUris', ())))
                 for row in rows)


def build_spawned(agents: Sequence[Spawned]) -> str:
    rows = '\n'.join(_compact(_present(conversationId=agent.conversation_id, logAbsoluteUri=agent.log_uri,
                                       workspaceUris=list(agent.workspace_uris))) for agent in agents)
    if len(agents) == 1:
        return (f'Created the following subagent:\n{rows}\nThe subagent will send you a message when it has completed its '
                'task or requires guidance. There is no need to poll for its response.')
    return (f'Created the following {len(agents)} subagents:\n{rows}\nThe subagents will send you a message when they have '
            'completed their tasks or require guidance. There is no need to poll for their responses.')


def worker_role(role: str, index: int, count: int) -> str:
    """The role of worker `index`, from 1, when one call starts several."""
    return f'{role} [{index}/{count}]'


def worker_prompt(prompt: str, index: int, count: int) -> str:
    return f'[Worker {index} of {count}]\n{prompt}'


def parse_partly_done(error: str) -> tuple[str, tuple[str, ...]] | None:
    """A failed spawn or kill that had handled some subagents: its error, and those it handled."""
    handled = [*_PARTLY_DONE.finditer(error)]
    if not handled or not error.endswith(')'):
        return None
    return error[:handled[-1].start()], tuple(error[handled[-1].end():-1].split(', '))


@dataclass(frozen=True)
class Delivery:
    """A `send_message` result. A broadcast to `@children` names everyone it reached and `failed` the rest."""
    recipients: tuple[str, ...]
    broadcast: bool = False
    failed: tuple[tuple[str, str], ...] = ()  # (recipient, why)


def parse_delivery(text: str) -> Delivery | None:
    if match := _SENT.fullmatch(text):
        return Delivery((go_unquote(match['to']),))
    sent, *failures = re.split(r' Failed to deliver to (?=")', text)
    match = _BROADCAST.fullmatch(sent)
    failed = [_SEND_FAILED.fullmatch(failure) for failure in failures]
    if match is None or not all(failed):
        return None
    return Delivery(tuple(name for name in match['names'].split(', ') if name), True,
                    tuple((go_unquote(failure['to']), failure['why']) for failure in failed))


def build_delivery(delivery: Delivery) -> str:
    if not delivery.broadcast:
        return f'Message sent to {go_quote(delivery.recipients[0])}.'
    sent, names = len(delivery.recipients), ', '.join(delivery.recipients)
    if not delivery.failed:
        return f'Message sent to {sent} subagents: {names}.'
    return f'Message sent to {sent} of {sent + len(delivery.failed)} subagents: {names}.' + ''.join(
        f' Failed to deliver to {go_quote(name)}: {why}.' for name, why in delivery.failed)


@dataclass(frozen=True)
class SubagentRow:
    conversation_id: str
    role: str = ''
    type: str = ''
    state: str = ''  # running, idle, errored, canceling, waiting_for_input, waiting_for_message, waiting_for_dependents
    state_detail: str = ''
    last_step_at: str = ''
    transcript: str = ''


@dataclass(frozen=True)
class SubagentList:
    rows: tuple[SubagentRow, ...] = ()
    peers: bool = False
    parent: str | None = None


def parse_subagents(text: str) -> SubagentList | None:
    text = split_result_prefix(text)[1]
    if text == NO_PEERS:
        return SubagentList(peers=True)
    match = _SUBAGENT_LIST.fullmatch(text)
    rows = _records(match['rows'], _SUBAGENT_ROW, 'conversationId') if match else None
    if rows is None:
        return None
    return SubagentList(tuple(
        SubagentRow(row.get('conversationId', ''), row.get('role', ''), row.get('type', ''), row.get('state', ''),
                    row.get('stateDetail', ''), row.get('lastStepTime', ''), row.get('transcript', ''))
        for row in rows), bool(match['peers']), match['parent'])


def build_subagents(listing: SubagentList) -> str:
    if listing.peers and listing.parent is None:
        return NO_PEERS
    rows = [{'role': row.role, 'type': row.type, 'conversationId': row.conversation_id,
             **_present(transcript=row.transcript), 'state': row.state,
             **_present(stateDetail=row.state_detail, lastStepTime=row.last_step_at)} for row in listing.rows]
    kind = f'peer subagent(s) (parent {listing.parent})' if listing.peers else 'subagent(s)'
    return f'You have {len(rows)} active {kind}:\n{_compact(rows)}'


def parse_subagents_killed(text: str) -> tuple[str, ...] | None:
    """The roles a kill stopped: none when nothing was running."""
    text = split_result_prefix(text)[1]
    if text == NO_SUBAGENTS_KILLED:
        return ()
    match = _SUBAGENTS_KILLED.fullmatch(text)
    if match is None:
        return None
    roles = tuple(match['roles'].split(', '))
    return roles if len(roles) == int(match['count']) else (match['roles'],)


def build_subagents_killed(roles: Sequence[str]) -> str:
    if not roles:
        return NO_SUBAGENTS_KILLED
    return f'Successfully killed {len(roles)} subagent(s) and their descendants.\nKilled roles: {", ".join(roles)}'


def parse_defined(text: str) -> str | None:
    """The subagent type a `define_subagent` call defined."""
    match = _DEFINED.fullmatch(text)
    return go_unquote(match['name']) if match else None


def build_defined(name: str) -> str:
    return f'Subagent {go_quote(name)} defined successfully. It can now be invoked via invoke_subagent.'


# MCP

_TOOL_NAME_LIMIT = 64
_MCP_SAVED = re.compile(r'The output was large and was saved to: (?P<uri>.*)')
_OFFLOADED = re.compile(r'\[Resource offloaded to (?P<uri>[^\n]*)\]')
_MCP_ERRORS = {'tool_error': 'Error in MCP tool execution:', 'error': 'Failure in MCP tool execution:'}
_MCP_FAILURES = re.compile(r'MCP client session is not initialized|mcp server does not support tools|MCP tool call to server |'
                           r'calling "tools/call": |tool "[^"]*" not found on mcp server ')
_NO_RESOURCES = re.compile(r'MCP server (?P<server>.*) does not have any resources')
_NO_CONTENTS = re.compile(r'No content returned for resource URI (?P<uri>.*) from MCP server (?P<server>.*)')
MCP_RESULT_LOST = 'Result lost in transcript; call the tool again if you need it.'


def clean_name(text: str) -> str:
    """`text` with every character a tool name can't hold turned into `_`."""
    return re.sub(r'[^a-zA-Z0-9_-]', '_', text)


def mcp_tool_name(server: str, tool: str, *, skip_prefix: bool = False) -> str:
    """The name the model calls an MCP tool by. `skip_prefix` is the target server's `skip_tool_name_prefix`."""
    name = clean_name(tool if skip_prefix else f'mcp_{server}_{tool}')
    return name[:_TOOL_NAME_LIMIT]


def parse_mcp_name(name: str, servers: Collection[str]) -> tuple[str, str] | None:
    """The server and tool in a prefixed name. Either can hold `_`, so the known `servers` decide the split."""
    for server in sorted(servers, key=len, reverse=True):
        prefix = f'mcp_{clean_name(server)}_'
        if name.startswith(prefix) and len(name) > len(prefix):
            return server, name[len(prefix):]
    match = re.fullmatch(r'mcp_([^_]+)_(.+)', name)
    return (match[1], match[2]) if match else None


@dataclass(frozen=True)
class McpItem:
    """One piece of an MCP result: text, or the file Antigravity wrote a media item to."""
    text: str = ''
    uri: str | None = None


@dataclass(frozen=True)
class McpText:
    """An MCP call's result in order, without Antigravity's notes about the files it saved."""
    outcome: str = 'ok'  # ok, tool_error, error, backgrounded
    items: tuple[McpItem, ...] = ()
    saved_uri: str | None = None  # the whole text, when it was too large to show
    cut: Cut | None = None
    background: Background | None = None

    @property
    def text(self) -> str:
        return '\n'.join(item.text for item in self.items if item.uri is None)


def parse_mcp(result: str, error: str = '') -> McpText:
    """An MCP call's result, the server's error (`tool_error`), or a call that itself failed (`error`).

    The two errors are stored alike, as bare text, so only the failures Antigravity words itself are known for sure.
    Legacy steps say which it was.
    """
    if error:
        for wrapper in _ERROR_WRAPPERS:
            error = error.removeprefix(wrapper)
        for outcome, prefix in _MCP_ERRORS.items():
            if error.startswith(prefix):
                return McpText(outcome, (McpItem(error[len(prefix):].removeprefix(' ')),))
        return McpText('error' if _MCP_FAILURES.match(error) else 'tool_error', (McpItem(error),))
    if background := parse_background(result):
        return McpText('backgrounded', (McpItem(background.output),) if background.output else (), background=background)
    result = split_result_prefix(result)[1]
    if match := _MCP_SAVED.fullmatch(result):
        return McpText(saved_uri=match['uri'])
    cut = parse_cut(result)
    items: list[McpItem] = []
    text: list[str] = []
    for line in (*(cut.shown if cut else result).split('\n'), None):
        match = _OFFLOADED.fullmatch(line) if line is not None else None
        if line is not None and match is None:
            text.append(line)
            continue
        if text and (items or match or text != ['']):
            items.append(McpItem('\n'.join(text)))
        text = []
        if match:
            items.append(McpItem(uri=match['uri']))
    return McpText(items=tuple(items), saved_uri=cut.path if cut else None, cut=cut)


def build_mcp(result: McpText) -> StepText:
    """The step for an MCP result."""
    if result.outcome in _MCP_ERRORS:
        return StepText(ERROR, error=result.text)
    if result.background:
        return StepText(DONE, build_background(result.background))
    if result.saved_uri and not result.cut:
        return StepText(DONE, f'The output was large and was saved to: {result.saved_uri}')
    body = '\n'.join(item.text if item.uri is None else f'[Resource offloaded to {item.uri}]' for item in result.items)
    return StepText(DONE, _recut(result.cut, body) if result.cut else body)


@dataclass(frozen=True)
class Resource:
    uri: str
    name: str = ''
    description: str = ''
    mime_type: str = ''


@dataclass(frozen=True)
class ResourceText:
    """One piece of a resource. `saved_uri` is set when Antigravity wrote it to a file instead of showing it."""
    uri: str
    text: str = ''
    mime_type: str = ''
    saved_uri: str | None = None


def parse_resources(text: str) -> tuple[Resource, ...] | None:
    text = split_result_prefix(text)[1]
    if _NO_RESOURCES.fullmatch(text):
        return ()
    rows = _records(text, {'uri': str, 'name': str, 'description': str, 'mimeType': str}, 'uri')
    return None if rows is None else tuple(
        Resource(row.get('uri', ''), row.get('name', ''), row.get('description', ''), row.get('mimeType', ''))
        for row in rows)


def build_resources(server: str, resources: Sequence[Resource]) -> str:
    if not resources:
        return f'MCP server {server} does not have any resources'
    return _proto_rows(_present(uri=item.uri, name=item.name, description=item.description, mimeType=item.mime_type)
                       for item in resources)


def parse_resource(text: str) -> tuple[ResourceText, ...] | None:
    text = split_result_prefix(text)[1]
    if _NO_CONTENTS.fullmatch(text):
        return ()
    rows = _records(text, {'uri': str, 'text': dict}, 'uri', 'text')
    if rows is None or not all(_fits(row['text'], {'text': str, 'mimeType': str}) for row in rows):
        return None
    pieces = []
    for row in rows:
        shown = row['text'].get('text', '')
        saved = _OFFLOADED.fullmatch(shown)
        pieces.append(ResourceText(row['uri'], '' if saved else shown, row['text'].get('mimeType', ''),
                                   saved['uri'] if saved else None))
    return tuple(pieces)


def build_resource(server: str, uri: str, pieces: Sequence[ResourceText]) -> str:
    if not pieces:
        return f'No content returned for resource URI {uri} from MCP server {server}'
    return _proto_rows({'uri': piece.uri, 'text': _present(
        text=f'[Resource offloaded to {piece.saved_uri}]' if piece.saved_uri else piece.text,
        mimeType=piece.mime_type)} for piece in pieces)


def _proto_rows(rows: Iterable[dict]) -> str:
    """Rows as Antigravity prints a list of messages: one JSON object to a line."""
    return '[' + ',\n'.join(_compact(row) for row in rows) + ']'


# schedule, and the legacy wait tools

# The result of both, and how long each paused. A plain `wait` says so only in its payload.
LEGACY_WAIT = 'Waiting.'
LEGACY_WAIT_TOOLS = {'wait': None, 'wait_5_seconds': 5_000}
_UNITS = (('d', 86_400), ('h', 3_600), ('m', 60), ('s', 1))
_DELAY = rf'{_N}[dhms](?: {_N}[dhms])*'
_ENDED_EARLY, _ENDED_BY = 'Timer cancelled early: its early-termination condition (', ') was met by a message from '
_SCHEDULE_RESULTS = (
    ('timer', 'fired', re.compile(rf'Scheduled timer of (?P<delay>{_DELAY}) \(task (?P<task>{_QUOTED})\) has expired\.')),
    ('timer', 'cancelled_early', re.compile(r'Wait cancelled \((?P<note>.*)\)\.', re.DOTALL)),
    ('timer', 'cancelled', re.compile(r'Wait cancelled\.')),
    ('cron', 'fired', re.compile(rf'Cron schedule triggered \(iteration (?P<count>{_N})\)\.')),
    ('cron', 'completed', re.compile(rf'Cron schedule completed after reaching its maximum of (?P<count>{_N}) iterations\.')),
    ('cron', 'cancelled', re.compile(rf'Cron schedule cancelled after (?P<count>{_N}) iterations\.')))


@dataclass(frozen=True)
class Scheduled:
    """A `schedule` result. The call stays `scheduled`, a background task, until it ends."""
    mode: str | None = None  # timer, cron
    outcome: str = 'scheduled'  # scheduled, fired, completed, cancelled, cancelled_early
    task_id: str | None = None
    delay_seconds: int | None = None
    iterations: int | None = None
    condition: str | None = None
    cancelled_by: str | None = None
    note: str | None = None  # why a timer ended before it was set
    background: Background | None = None


def parse_scheduled(text: str) -> Scheduled | None:
    if background := parse_background(text):
        return Scheduled(task_id=background.task_id, background=background)
    prefix, text = split_result_prefix(text)
    if not text and prefix.duration_ms is not None:
        return Scheduled('timer', 'fired')
    if text.startswith(_ENDED_EARLY) and text.endswith('.'):
        # The condition is the model's own words, and can hold anything.
        condition, found, sender = text[len(_ENDED_EARLY):-1].rpartition(_ENDED_BY)
        return Scheduled('timer', 'cancelled_early', condition=condition, cancelled_by=sender) if found else None
    for mode, outcome, pattern in _SCHEDULE_RESULTS:
        match = pattern.fullmatch(text)
        if match:
            found = match.groupdict()
            return Scheduled(mode, outcome, go_unquote(found['task']) if found.get('task') else None,
                             parse_units(found['delay']) if found.get('delay') else None,
                             int(found['count']) if found.get('count') else None,
                             note=found.get('note'))
    return None


def build_scheduled(result: Scheduled) -> str:
    count = result.iterations or 0
    if result.outcome == 'scheduled':
        return build_background(result.background or Background(result.task_id or ''))
    if result.mode == 'cron':
        return {'fired': f'Cron schedule triggered (iteration {count}).',
                'completed': f'Cron schedule completed after reaching its maximum of {count} iterations.'}.get(
                    result.outcome, f'Cron schedule cancelled after {count} iterations.')
    if result.outcome == 'fired':
        return (f'Scheduled timer of {duration_in_units(result.delay_seconds or 0)} (task {go_quote(result.task_id or "")}) '
                'has expired.')
    if result.outcome == 'cancelled_early' and result.condition is not None:
        return f'{_ENDED_EARLY}{result.condition}{_ENDED_BY}{result.cancelled_by}.'
    return f'Wait cancelled ({result.note}).' if result.note else 'Wait cancelled.'


def duration_in_units(seconds: int) -> str:
    """Seconds as Antigravity names a timer's delay: `1h 5m`."""
    parts = []
    for unit, size in _UNITS:
        amount, seconds = divmod(seconds, size)
        if amount:
            parts.append(f'{amount}{unit}')
    return ' '.join(parts) or '0s'


def parse_units(text: str) -> int | None:
    sizes = dict(_UNITS)
    if not re.fullmatch(_DELAY, text):
        return None
    return sum(int(part[:-1]) * sizes[part[-1]] for part in text.split(' '))


def cron_in_words(expression: str) -> str:
    """The words Antigravity shows for a cron expression, or the expression itself."""
    fields = expression.split()
    if len(fields) != 5 or fields[2:] != ['*', '*', '*']:
        return expression
    minute, hour = fields[:2]
    numbers = [int(field) if re.fullmatch(_N, field) else None for field in (minute, hour)]
    if hour == '*':
        if minute == '*':
            return 'every minute'
        if minute.startswith('*/'):
            return f'every {minute[2:]} minutes'
        if numbers[0] is not None:
            return 'every hour' if minute == '0' else f'every hour at minute {minute}'
    if minute == '0' and hour.startswith('*/'):
        return f'every {hour[2:]} hours'
    return expression if None in numbers else f'daily at {numbers[1]:02d}:{numbers[0]:02d}'


# Memory. Every result is one JSON object.

_MEMORY_ERROR = re.compile(r'(?P<code>ERR_[A-Z_]+)(?:: (?P<text>.*))?', re.DOTALL)
_MEMORY_OUTCOMES = {'ERR_NOT_FOUND': 'not_found', 'ERR_CONFLICT': 'conflict', 'ERR_ALREADY_EXISTS': 'conflict',
                    'ERR_UNAVAILABLE': 'error'}
_CURRENT_ETAG = re.compile(r'(?:current (?:etag=)?|etag=)(?P<etag>[^\s,;()]+)')

# The extra argument that marks a search as a listing. Antigravity ignores it.
MEMORY_LISTING = {'list': True}


@dataclass(frozen=True)
class MemoryDocument:
    path: str
    scope: str = 'project'
    content: str = ''
    etag: str = ''
    pinned: bool = False
    type: str = ''
    description: str = ''
    updated: str = ''
    size_bytes: int = 0
    line_count: int = 0


@dataclass(frozen=True)
class MemoryChange:
    path: str
    scope: str = 'project'
    op: str = 'create'  # create, update
    etag: str = ''
    size_bytes: int = 0
    line_count: int = 0
    max_bytes: int = 0
    max_lines: int = 0
    added_lines: int = 0
    removed_lines: int = 0
    index_hint: str = ''


@dataclass(frozen=True)
class MemoryMatch:
    path: str
    scope: str = 'project'
    type: str = ''
    description: str = ''
    snippet: str = ''
    score: float = 0


@dataclass(frozen=True)
class MemoryFailure:
    outcome: str  # not_found, conflict, refused, error
    text: str
    current_etag: str | None = None


def _memory_record(text: str, kind: type, required: str):
    row = _json(split_result_prefix(text)[1], dict)
    shape = {name: field.type for name, field in kind.__dataclass_fields__.items()}
    return kind(**{name: row[name] for name in shape if name in row}) if _fits(row, shape, 'path', required) else None


def parse_memory_read(text: str) -> MemoryDocument | None:
    return _memory_record(text, MemoryDocument, 'content')


def build_memory_read(document: MemoryDocument) -> str:
    return _compact({
        'scope': document.scope, 'path': document.path, 'etag': document.etag, 'pinned': document.pinned,
        **_present(type=document.type, description=document.description, updated=document.updated),
        'size_bytes': document.size_bytes, 'line_count': document.line_count, 'content': document.content})


def parse_memory_write(text: str) -> MemoryChange | None:
    return _memory_record(text, MemoryChange, 'op')


def build_memory_write(change: MemoryChange) -> str:
    names = ('scope', 'path', 'op', 'etag', 'size_bytes', 'line_count', 'max_bytes', 'max_lines', 'added_lines',
             'removed_lines')
    return _compact({**{name: getattr(change, name) for name in names}, **_present(index_hint=change.index_hint)})


def parse_memory_delete(text: str) -> str | None:
    """The path of the document a call deleted."""
    row = _json(split_result_prefix(text)[1], dict)
    return row['path'] if _fits(row, {'path': str}, 'path') and row.get('deleted') is True else None


def build_memory_delete(path: str, scope: str = 'project', index_hint: str = '') -> str:
    return _compact({'scope': scope, 'path': path, 'deleted': True, **_present(index_hint=index_hint)})


def parse_memory_search(text: str) -> tuple[MemoryMatch, ...] | None:
    row = _json(split_result_prefix(text)[1], dict)
    shape = {name: field.type for name, field in MemoryMatch.__dataclass_fields__.items()}
    if not _fits(row, {'results': list}, 'results') or not all(_fits(match, shape, 'path') for match in row['results']):
        return None
    return tuple(MemoryMatch(**{name: match[name] for name in shape if name in match}) for match in row['results'])


def build_memory_search(matches: Sequence[MemoryMatch]) -> str:
    return _compact({'results': [
        {'scope': match.scope, 'path': match.path, 'type': match.type, 'description': match.description,
         **_present(snippet=match.snippet), 'score': match.score} for match in matches]})


def lists_memories(args: Mapping) -> bool:
    """Whether a `memory_search` call is the marked form that lists a folder."""
    return args.get('list') is True


def parse_memory_error(error: str) -> MemoryFailure | None:
    """What a memory tool's `ERR_…` text says went wrong."""
    for wrapper in (*_ERROR_WRAPPERS, 'memory_search failed: '):
        error = error.removeprefix(wrapper)
    match = _MEMORY_ERROR.fullmatch(error)
    if match is None:
        return None
    etag = _CURRENT_ETAG.search(error)
    return MemoryFailure(_MEMORY_OUTCOMES.get(match['code'], 'refused'), error, etag['etag'] if etag else None)


# Other tools

# The `finish` tool's result, from its legacy step too. Its output is in the call or the payload, not here.
FINISHED = 'Task is complete. Summarize what you did and do not call any more tools.'
_IMAGE_SAVED = re.compile(r'Generated image is saved at (?P<path>.*)\.', re.DOTALL)
_WORKFLOW = re.compile(
    rf'Workflow (?:(?P<name>{_QUOTED}) )?completed\.(?:\n(?P<calls>The workflow made [0-9]+ tool calls [^\n]*))?'
    r'(?:\nLogs:\n(?P<log>- .*?))?(?:\nOutput:\n(?P<output>.*))?', re.DOTALL)


def parse_image(text: str) -> tuple[str, ...] | None:
    """The paths a `generate_image` call saved: none when it only says it made the image."""
    text = split_result_prefix(text)[1]
    if text == 'Generated the image.':
        return ()
    match = _IMAGE_SAVED.fullmatch(text)
    return (match['path'],) if match else None


def build_image(path: str | None = None) -> str:
    return f'Generated image is saved at {path}.' if path else 'Generated the image.'


@dataclass(frozen=True)
class Workflow:
    name: str | None = None
    calls: str = ''  # the sentence about the tool calls its script made
    log: tuple[str, ...] = ()
    output: str = ''  # what it printed


def parse_workflow(text: str) -> Workflow | None:
    """A finished `run_workflow`. One still running is `parse_background`'s."""
    match = _WORKFLOW.fullmatch(split_result_prefix(text)[1])
    if match is None:
        return None
    return Workflow(go_unquote(match['name']) if match['name'] else None, match['calls'] or '',
                    tuple((match['log'] or '').removeprefix('- ').split('\n- ')) if match['log'] else (),
                    match['output'] or '')


def build_workflow(workflow: Workflow) -> str:
    text = f'Workflow {go_quote(workflow.name)} completed.' if workflow.name else 'Workflow completed.'
    if workflow.calls:
        text += f'\n{workflow.calls}'
    if workflow.log:
        text += '\nLogs:\n' + '\n'.join(f'- {line}' for line in workflow.log)
    return text + (f'\nOutput:\n{workflow.output}' if workflow.output else '')


_ARTICLE = re.compile(
    r'(?:The article at \S* is a cleaner version of the content at (?P<source>\S*)\.\n\n)?'
    r'(?:Title: (?P<title>[^\n]*)\n\n)?(?:OG Description: (?P<description>[^\n]*)\n\n)?'
    r'(?:Here is the content of the article at (?P<url>\S*):\n\n(?P<body>.*)|The full content of the article at '
    r'(?P<saved_url>\S*) has been saved to: (?P<path>[^\n]*)(?P<note>\n.*)?)', re.DOTALL)
_ARTICLE_FILE = re.compile(r'(?:Title: (?P<title>[^\n]*)\n\n)?(?:Description: (?P<description>[^\n]*)\n\n)?'
                           r'Source: (?P<url>[^\n]*)\n\n---\n\n(?P<body>.*)', re.DOTALL)


@dataclass(frozen=True)
class Article:
    """A page a legacy `read_url_content` call fetched."""
    url: str
    text: str = ''
    title: str | None = None
    description: str | None = None
    saved_path: str | None = None
    source_url: str | None = None  # the page asked for, when a cleaner copy was read


def parse_article(text: str) -> Article | None:
    """A legacy `read_url_content` result, or the `content.md` file it saved."""
    if match := _ARTICLE.fullmatch(text):
        return Article(match['url'] or match['saved_url'], match['body'] or '', match['title'], match['description'],
                       match['path'], match['source'])
    match = _ARTICLE_FILE.fullmatch(text)
    return Article(match['url'], match['body'], match['title'], match['description']) if match else None


# Goals

GOAL_COMPLETE, GOAL_CANCELLED = '<!-- GOAL_COMPLETE -->', '<!-- GOAL_CANCELLED -->'
GOAL_EXPANSION = (
    'The user has marked this task with /goal, indicating that this task is intended to run for a long time without user '
    'input, e.g. overnight. You should be extra thorough and only stop when you are confident the goal has been completely '
    'fulfilled. The system will force you to continue execution, prompting you to audit your work until completion. Once '
    f'complete, include {GOAL_COMPLETE} in your response. If the user explicitly asked to stop or cancel this goal, include '
    f'{GOAL_CANCELLED} in your response to cancel the goal.')
_GOAL_REMINDER = "You are still working toward the user's goal. "
_GOAL_PROGRESS = re.compile(rf'\n\nTime spent so far: (?P<spent>[^\n]*)\nContinuation: #(?P<count>{_N})\n\n')
_GOAL_REQUEST = '\n\nOriginal request: '


@dataclass(frozen=True)
class GoalReminder:
    """The `goal_stop` message that sends the model back to work."""
    goal: str
    spent: str
    continuation: int


def goal_end(reply: str) -> str | None:
    """`completed` or `cancelled` when an assistant reply holds a goal's end marker. Completion wins, as it does there."""
    return 'completed' if GOAL_COMPLETE in reply else 'cancelled' if GOAL_CANCELLED in reply else None


def goal_text(prompt: str) -> str:
    """The goal in a typed prompt, without the `/goal` Antigravity drops."""
    return re.sub(r'\A/goal(?!\S)', '', prompt.strip()).strip()


def parse_goal_reminder(message: str) -> GoalReminder | None:
    progress = _GOAL_PROGRESS.search(message) if message.startswith(_GOAL_REMINDER) else None
    if progress is None:
        return None
    _, found, goal = message[progress.end():].partition(_GOAL_REQUEST)
    return GoalReminder(goal, progress['spent'], int(progress['count'])) if found else None


def build_goal_reminder(reminder: GoalReminder) -> str:
    return (
        f'{_GOAL_REMINDER}Do not stop until the task is fully complete.\n\n'
        f'Time spent so far: {reminder.spent}\nContinuation: #{reminder.continuation}\n\n'
        'Before concluding, verify your work:\n'
        '1. Re-read the original request and identify every concrete deliverable.\n'
        '2. Build a checklist that maps every explicit requirement and deliverable to concrete evidence.\n'
        '3. For each deliverable, confirm it is done by checking actual output: file contents, test results, build logs, '
        'etc.\n'
        '4. Wanting to be done or having spent effort is not the same as being done. Only real evidence counts.\n'
        '5. If anything is unfinished or unverified, keep going. If anything is uncertain, then spend more time to '
        'validate.\n\n'
        f'Once every deliverable is genuinely complete, include {GOAL_COMPLETE} in your response to signal you are '
        'finished.\n\n'
        f'If the user explicitly asked to stop or cancel this goal, include {GOAL_CANCELLED} in your response to cancel the '
        'goal.\n\n'
        f'If there is still work to do, take the next step now.{_GOAL_REQUEST}{reminder.goal}')


# System messages

_ENVELOPE = re.compile(r'\[Message\] (?:timestamp=(?P<at>\S+) )?sender=(?P<sender>.*?)(?: priority=(?P<priority>\S+))? '
                       r'content=(?P<content>.*)', re.DOTALL)
PRIORITY_LOW, PRIORITY_HIGH = 'MESSAGE_PRIORITY_LOW', 'MESSAGE_PRIORITY_HIGH'
_TASK_NOTICE = re.compile(rf'Task id (?P<task>{_QUOTED}) (?P<status>finished|failed|was canceled)'
                          r'(?: with result:\n(?P<result>.*?)|\.)(?:\nLog: (?P<log>[^\n]*))?', re.DOTALL)
_TASK_STATUSES = {'finished': 'completed', 'failed': 'failed', 'was canceled': 'cancelled'}
_STILL_RUNNING = re.compile(r'Background command is still running after (?P<seconds>[0-9]+)s: (?P<command>.*)', re.DOTALL)
_HOOK_MESSAGE = re.compile(r'The following (?:system )?message was injected by an? (?P<event>[\w-]+) hook:\n(?P<text>.*)',
                           re.DOTALL)
_STOP_BLOCKED = 'Stop hook blocked termination: '
_RESTART_NOTICE = re.compile(r'\[Notice\] All your (?:subagents and )?background tasks have been stopped due to .*', re.DOTALL)
_TIMER_TITLE, _CRON_TITLE = 'Timer has expired', re.compile(rf'Cron trigger #({_N})')


@dataclass(frozen=True)
class Envelope:
    """Antigravity's `[Message]` wrapper, which holds what tasks, schedules and other agents send."""
    sender: str
    content: str
    priority: str | None = PRIORITY_HIGH
    sent_at: str | None = None


@dataclass(frozen=True)
class TaskNotice:
    task_id: str
    status: str  # completed, failed, cancelled
    result: str = ''
    log_uri: str | None = None


@dataclass(frozen=True)
class SystemNote:
    """A system message's kind and parts.

    `kind` is one of `wake_ping`, `task_notice`, `still_running`, `scheduled_prompt`, `agent_message`, `goal`, `plan`,
    `hook`, `restart` and `note`. `text` is the message without Antigravity's wrapper.
    """
    kind: str
    text: str
    envelope: Envelope | None = None
    notice: TaskNotice | None = None
    goal: GoalReminder | None = None
    schedule: str | None = None  # timer, cron
    iteration: int | None = None
    hook_event: str | None = None


def parse_envelope(message: str) -> Envelope | None:
    match = _ENVELOPE.fullmatch(message)
    return Envelope(match['sender'], match['content'], match['priority'], match['at']) if match else None


def build_envelope(envelope: Envelope) -> str:
    at = f'timestamp={envelope.sent_at} ' if envelope.sent_at else ''
    priority = f' priority={envelope.priority}' if envelope.priority else ''
    return f'[Message] {at}sender={envelope.sender}{priority} content={envelope.content}'


def parse_task_notice(content: str) -> TaskNotice | None:
    match = _TASK_NOTICE.fullmatch(content)
    if match is None:
        return None
    return TaskNotice(go_unquote(match['task']), _TASK_STATUSES[match['status']], match['result'] or '', match['log'])


def build_task_notice(notice: TaskNotice, sent_at: str | None = None) -> str:
    """The whole system message a finished background task sends. A cancelled task's is low priority."""
    status = next((ours for ours, theirs in _TASK_STATUSES.items() if theirs == notice.status), 'finished')
    result = f' with result:\n{notice.result}' if notice.result else '.'
    log = f'\nLog: {notice.log_uri}' if notice.log_uri else ''
    return build_envelope(Envelope(notice.task_id, f'Task id {go_quote(notice.task_id)} {status}{result}{log}',
                                   PRIORITY_LOW if notice.status == 'cancelled' else PRIORITY_HIGH, sent_at))


def schedule_title(kind: str, iteration: int | None = None) -> str:
    """The display title a firing schedule's message carries, which is all that marks it as one."""
    return _TIMER_TITLE if kind == 'timer' else f'Cron trigger #{iteration or 1}'


def build_hook_message(event: str, text: str) -> str:
    return f'The following system message was injected by a {event} hook:\n{text}'


def parse_system_message(message: str, event_type: str = '', title: str = '') -> SystemNote:
    """What a `SYSTEM_MESSAGE` step is. `title` is its display title, which tells a schedule's prompt from a reply.

    In an envelope only the sender decides: an agent can quote any of Antigravity's or mv2's own messages.
    """
    envelope = parse_envelope(message)
    if envelope is None:
        return _parse_own_message(message, event_type)
    text = envelope.content
    if envelope.sender == 'system':
        kind = 'wake_ping' if text.strip() == WAKE_PING else 'restart' if _RESTART_NOTICE.fullmatch(text) else 'note'
        return SystemNote(kind, text, envelope)
    # Antigravity says `task_notification` for a task of this conversation, and `agent_message` for anyone else.
    if not (event_type == 'task_notification' if event_type else is_task_id(envelope.sender)):
        return SystemNote('agent_message', text, envelope)
    cron = _CRON_TITLE.fullmatch(title)
    if cron or title == _TIMER_TITLE:
        return SystemNote('scheduled_prompt', text, envelope, schedule='cron' if cron else 'timer',
                          iteration=int(cron[1]) if cron else None)
    notice = parse_task_notice(text)
    if notice and notice.task_id == envelope.sender:
        return SystemNote('task_notice', notice.result, envelope, notice)
    return SystemNote('still_running' if _STILL_RUNNING.fullmatch(text) else 'task_notice', text, envelope)


def _parse_own_message(text: str, event_type: str) -> SystemNote:
    """A message Antigravity wrote itself. It never puts these in an envelope."""
    if text.strip() == WAKE_PING:
        return SystemNote('wake_ping', text)
    reminder = text.removeprefix(_STOP_BLOCKED)  # a goal is kept going by a stop hook of Antigravity's own
    goal = parse_goal_reminder(reminder)
    if goal or event_type == 'goal_stop':
        return SystemNote('goal', reminder, goal=goal)
    if hook := _HOOK_MESSAGE.fullmatch(text):
        return SystemNote('hook', hook['text'], hook_event=hook['event'])
    if text.startswith(_STOP_BLOCKED):
        return SystemNote('hook', text[len(_STOP_BLOCKED):], hook_event='Stop')
    if _RESTART_NOTICE.fullmatch(text):
        return SystemNote('restart', text)
    plan = parse_plan_handoff(text) or parse_plan_handback(text)
    if plan or event_type in ('plan_mode_handoff', 'plan_mode_handback'):
        return SystemNote('plan', plan or text)
    return SystemNote('note', text)


# Prompts

_EXPANSION = re.compile(r'<(?P<tag>SKILL|WORKFLOW|SUBAGENT|TEAMWORK|LEARN|ORCHESTRATOR|PLAN)>(?P<body>.*)</(?P=tag)>', re.DOTALL)
_SKILL_NAME = re.compile(rf'The user (?:has explicitly invoked|mentioned) the \((?P<name>.*?)\) skill\.|The user requested '
                         rf'you read and use the (?P<quoted>{_QUOTED}) skill\.', re.DOTALL)
_SKILL_PATH = re.compile(r'The path to the skill file is:\n(?P<path>[^\n]*?)(?:\nHere are its contents:\n|\Z)', re.DOTALL)
_SKILL_TEXT = re.compile(r'Here are its contents:\n(?P<text>.*)', re.DOTALL)
_WORKFLOW_PATH = re.compile(rf'The user requested you run the (?P<name>{_QUOTED}) workflow\. Call the run_workflow tool with '
                            rf'ScriptPath=(?P<path>{_QUOTED})\.')
_SUBAGENT_NAME = re.compile(r'The user has (?:explicitly added the `(?P<added>[^`]*)` subagent|requested (?P<asked>[\w-]+)\. )')
_SETTING = 'The user changed setting `'


@dataclass(frozen=True)
class Expansion:
    """What a typed command stands for: the `model_facing_text` of its slash-command item."""
    kind: str  # skill, workflow, subagent, teamwork, learn, orchestrator, plan
    text: str  # inside the tag
    name: str | None = None
    path: str | None = None
    contents: str | None = None


def parse_expansion(text: str) -> Expansion | None:
    match = _EXPANSION.fullmatch(text.strip())
    if match is None:
        return None
    kind, body = match['tag'].lower(), match['body']
    if kind == 'skill':
        name, path, contents = _SKILL_NAME.search(body), _SKILL_PATH.search(body), _SKILL_TEXT.search(body)
        return Expansion(kind, body, (name['name'] or go_unquote(name['quoted'])) if name else None,
                         path['path'] if path else None, contents['text'] if contents else None)
    if kind == 'workflow' and (found := _WORKFLOW_PATH.search(body)):
        return Expansion(kind, body, go_unquote(found['name']), go_unquote(found['path']))
    if kind == 'subagent' and (found := _SUBAGENT_NAME.search(body)):
        return Expansion(kind, body, found['added'] or found['asked'])
    return Expansion(kind, body)


def build_skill_expansion(name: str, path: str | None = None, contents: str | None = None) -> str:
    """The expansion of a skill a person invoked, with its contents, its file's path, or both."""
    text = (f'<SKILL>The user has explicitly invoked the ({name}) skill. You must strictly follow the instructions in this '
            'skill to process their request.')
    if path:
        text += f' The path to the skill file is:\n{path}'
    if contents is not None:
        text += ('\n' if path else ' ') + f'Here are its contents:\n{contents}'
    return text + '</SKILL>'


def command_metadata(name: str, expansion: str) -> str:
    """How the model is shown a typed command's expansion, beside the prompt."""
    return f'/{name} is a [Slash Command]:\n{expansion}'


def parse_settings_change(text: str) -> tuple[tuple[str, str, str], ...]:
    """Each `(setting, old value, new value)` in a `<USER_SETTINGS_CHANGE>` block."""
    changes = []
    for line in text.split('\n'):
        name, named, rest = line.removeprefix(_SETTING).partition('` from ')
        old, moved, rest = rest.partition(' to ')
        ending = re.search(r'\.(?=\s|\Z)', rest)
        if line.startswith(_SETTING) and named and moved and ending:
            changes.append((name, old, rest[:ending.start()]))
    return tuple(changes)


def build_settings_change(changes: Iterable[tuple[str, str, str]]) -> str:
    lines = '\n'.join(f'{_SETTING}{name}` from {old} to {new}.' for name, old, new in changes)
    return f'<USER_SETTINGS_CHANGE>\n{lines}\n</USER_SETTINGS_CHANGE>'


def prompt_text(parts: Iterable[str | None]) -> str:
    """The text of a prompt's parts; None stands for an image.

    Antigravity stores images beside the text and has no mark for where one was, so their places are lost.
    """
    return ''.join(part for part in parts if part is not None)


def prompt_parts(text: str, images: int) -> tuple[str | None, ...]:
    """A stored prompt's parts: its text exactly as typed, then its images."""
    return (*([text] if text else []), *[None] * images)


def shell_prompt(command: str, output: str, exit_code: int | None = None) -> str:
    """A shell command the person ran, as an ordinary prompt. Antigravity keeps none of its own."""
    text = f'I ran this command in my shell:\n{_fenced(command, "sh")}'
    if exit_code is not None:
        text += f'\nExit code: {exit_code}'
    return text + (f'\nOutput:\n{_fenced(output)}' if output.strip() else '\nIt printed nothing.')


def question_reply_prompt(question: str, answer: str) -> str:
    """The person's later answer to a question that didn't stop the turn."""
    return f'You asked me: {question}\nMy answer: {answer}'


def _fenced(text: str, language: str = '') -> str:
    """`text` in a code block whose fence is longer than any run of backticks in it."""
    longest = max((len(run) for run in re.findall('`+', text)), default=0)
    fence = '`' * max(3, longest + 1)
    return f'{fence}{language}\n{text.rstrip(chr(10))}\n{fence}'


# Media notes

BUDGET_NOTE = ('[Attached images and documents from this turn were omitted to fit the context budget; request fewer media '
               'files in parallel if needed.]')
BUDGET_NOTES = frozenset({
    BUDGET_NOTE,
    '[Attached images and documents from this turn were omitted to fit the context budget; read them again if needed.]',
})


def is_budget_note(text: str) -> bool:
    """Whether `text` is Antigravity's omitted-media budget notice, from 1.6.6 or 1.5.x."""
    return text in BUDGET_NOTES


def unsupported_media_note(mime_type: str, path: str | None = None, name: str | None = None) -> str:
    """What Antigravity shows in place of media its model can't take."""
    ending = '; read it from that path if needed' if path else ''
    return f'[file{_media_label(path, name)} was omitted because its type {go_quote(mime_type)} is unsupported by the model{ending}]'


def missing_media_note(path: str | None = None, name: str | None = None) -> str:
    """What Antigravity shows in place of media whose file is gone."""
    return f'[file{_media_label(path, name)} could not be loaded and was omitted]'


def _media_label(path: str | None, name: str | None) -> str:
    label = f' {go_quote(path)}' if path else ''
    return label + (f' (uploaded as {go_quote(name)})' if name else '')


# Names and IDs

NATIVE_TOOLS = frozenset({
    'ask_question', 'call_mcp_tool', 'define_subagent', 'edit_file', 'enter_plan_mode', 'exit_plan_mode', 'finish',
    'generate_image', 'invoke_subagent', 'list_resources', 'manage_subagents', 'manage_task', 'memory_delete',
    'memory_read', 'memory_search', 'memory_write', 'read_file', 'read_resource', 'run_command', 'run_workflow', 'schedule',
    'search_web', 'send_message', 'update_focus', 'update_steps', 'write_file',
    # Off by default, or only in some products.
    'answer_bot_decision', 'ask_custom_permission', 'ask_fg_permission', 'computer_sandbox_read', 'desktop',
    'generate_music', 'generate_speech', 'list_bots', 'list_plugin_accounts', 'post_message', 'read_board',
    'read_bot_status', 'search_marketplace', 'send_bot_message', 'swarm', 'swarm_wait', 'webview_browser',
    # Legacy.
    'ask_permission', 'browser_subagent', 'code_search', 'command_status', 'find_by_name', 'grep_search', 'list_dir',
    'list_permissions', 'manage_inbox', 'moma_search', 'multi_replace_file_content', 'notebook_edit', 'notebook_execution',
    'open_browser_url', 'read_url_content', 'replace_file_content', 'sed_file', 'send_command_input', 'skill_search',
    'view_file', 'view_file_outline', 'wait', 'wait_5_seconds', 'write_to_file'})


def foreign_tool_name(name: str, harness: str, taken: Collection[str] = ()) -> str:
    """A name for another harness's tool that no Antigravity tool, MCP tool or name in `taken` has.

    An unused valid name is kept. Otherwise the source harness goes in front of it.
    """
    cleaned = clean_name(name)[:_TOOL_NAME_LIMIT] or 'tool'
    if cleaned not in NATIVE_TOOLS and cleaned not in taken and not cleaned.startswith('mcp_'):
        return cleaned
    stem, suffix, number = clean_name(f'{harness}_{name}'), '', 1
    while (renamed := stem[:_TOOL_NAME_LIMIT - len(suffix)] + suffix) in NATIVE_TOOLS or renamed in taken:
        number += 1
        suffix = f'_{number}'
    return renamed


def split_call_ids(base: str, count: int, used: Collection[str]) -> tuple[str, ...]:
    """IDs for `count` calls split from the call `base`: `<base>_0`, `<base>_1` and so on.

    They hold only `[a-zA-Z0-9_-]`, at most 64 characters, and none of them is in `used` or is `base` itself.
    """
    stem, attempt = clean_name(base) or 'call', 0
    room = _TOOL_NAME_LIMIT - len(f'_{max(count - 1, 0)}')
    taken = {*used, base}
    while True:
        mark = f'-{attempt}' if attempt else ''
        ids = tuple(f'{stem[:room - len(mark)]}{mark}_{index}' for index in range(count))
        if taken.isdisjoint(ids):
            return ids
        attempt += 1


def skill_path(skill_dir: str) -> str:
    """The file Antigravity reads to load the skill in `skill_dir`."""
    return posixpath.join(skill_dir, 'SKILL.md')
