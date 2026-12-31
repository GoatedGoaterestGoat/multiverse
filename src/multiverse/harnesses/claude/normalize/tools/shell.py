"""The texts Claude writes for a `Bash` (or `PowerShell`) call, both ways.

Claude builds the text of a result from parts, each on lines of its own, and leaves out the empty ones:

1. the output: stdout and stderr together, or a `<persisted-output>` block with a preview when it is too large;
2. `Shell cwd was reset to ...`, when the command left a folder Claude doesn't let the session stay in;
3. `<error>Command was aborted before completion</error>`, when it was interrupted;
4. the background sentence, when it runs on in the background, and a note that its `cd` doesn't carry over;
5. a note that files the model has read changed on disk, then a GitHub rate-limit reminder.

With none of them, the text is `(Bash completed with no output)`. A command that failed is an error result instead:
`Exit code N`, `Command timed out after ...` when the limit ended it, and its output.

Claude no longer writes 3. A command stopped by a person or through the SDK gets one of the shared texts (`results.py`)
and loses its output so far. So the old text is read, and written back only where it was read; a command that another
harness recorded as interrupted is written as `STOPPED`.

A note Claude makes from a server-side rule has no fixed wording. It stays in the output.

Where `GetTask` is on, a command in the background answers with the same text inside a JSON task record, followed by a
sentence on how its result will arrive. An image printed as a `data:` URL answers with an image block.

`render` also builds the row's `toolUseResult`, from which alone Claude's screen draws a result.
"""
from dataclasses import dataclass, replace
import json
import math
import re
import shlex

from ..... import normalized_transcript as nt
from .. import media
from ..context import Task
from ..results import EMPTY, Interruption, Native, Persisted, parse_persisted, render_persisted, render_size
from ..wording import Wording, first, to_json
from .files import in_order

# The ways a failed command ends. Claude stops one itself only with these codes: 143 at its time limit, 137 otherwise.
FAILED = Wording('Exit code {exit_code:int}{?output}\n{output}{/output}')
INTERRUPTED = Wording('Exit code 137\n[Request interrupted by user for tool use]{?output}\n{output}{/output}')
TIMED_OUT = Wording('Exit code 143\nCommand timed out after {timed_out_after:line}{?output}\n{output}{/output}')
# A command in the foreground that the host stopped as a task. The row's `toolCallEnded` says so too.
KILLED = Wording('Exit code {exit_code:int}{?output}\n{output}\n{/output}\n[killed]')
TASK_STOPPED = {'toolCallEnded': 'task_stopped'}
_DURATION = re.compile(r'\d+ms|(\d+[hm] )*\d+s|\d+d \d+h \d+m')
CWD_RESET = Wording('Shell cwd was reset to {cwd_reset_to:line}')
ABORTED = '<error>Command was aborted before completion</error>'
STOPPED = Interruption('cancelled', 'user', started=True)
RATE_LIMITED = ('<system-reminder>GitHub API rate limit exceeded (5,000/hr shared across all tools and agents). Run '
                '`gh api rate_limit --jq .resources` and sleep until reset before further gh calls. If polling in a '
                'loop, use ScheduleWakeup instead of retrying.</system-reminder>')
CHANGED_FILES = {
    'by the command': Wording("[This command modified {count:int} file{?plural}s{/plural} you've previously read: "
                              '{names:line}{?more} and {more:int} more{/more}. Call {tool:word} before editing.]'),
    'on disk': Wording("[{count:int} file{?plural}s{/plural} you've previously read changed on disk: {names:line}"
                       '{?more} and {more:int} more{/more}. Call {tool:word} before editing. If a change looks '
                       'wrong, say so rather than undoing it.]'),
}

# How a command came to run in the background. Advice for the model follows on the same line, and varies.
# Claude always names the file; a command from another harness may have none.
_WRITTEN_TO = ('{?output_file_path} Output is being written to: {output_file_path:line}.{?advice} {advice:line}{/advice}'
               '{/output_file_path}')
BACKGROUND = {
    'requested': Wording('Command running in background with ID: {task_id:word}.' + _WRITTEN_TO),
    'timeout': Wording('Command did not complete within its {seconds:int}s timeout and was moved to the background '
                       '(ID: {task_id:word}).' + _WRITTEN_TO),
    'limit': Wording('Command was moved to the background (ID: {task_id:word}) after running for {seconds:int}s'
                     '{?longest}, the maximum for a foreground command{/longest}.' + _WRITTEN_TO),
    'message': Wording('Command was moved to the background (ID: {task_id:word}) so that a message that arrived while '
                       'it was running can reach you; it was not interrupted.' + _WRITTEN_TO),
    'user': Wording('Command was manually backgrounded by user with ID: {task_id:word}.' + _WRITTEN_TO),
}
BACKGROUND_CWD = Wording('Session cwd {?folder}remains {folder:line}{/folder}{?unknown}is as it was{/unknown}; '
                         'directory changes made by the backgrounded command do not apply to subsequent commands.')

# The sentence that ends a background task record's message: how the result will reach the model.
ARRIVES = 'between your tool calls if you are still working, or by starting a new turn if you have already replied'
DELIVERY = {
    'automatic': Wording(f'When it finishes, its result is delivered to you automatically — {ARRIVES} — so there is no '
                         'need to check whether it is done or to sleep; if that result is all you are waiting for, end '
                         'your turn.'),
    'user': Wording('Its result is delivered to you automatically when it finishes; carry on without waiting for it.'),
    'while working': Wording(
        'If it finishes while you are still working, its result is delivered to you automatically between your tool '
        'calls, so there is no need to check whether it is done or to sleep; if you need its result before you reply, '
        'wait with one foreground shell command that blocks until the output file shows what you need.'),
    'final response': Wording(
        'If you still need its result and have other work, keep working — it reaches you between your tool calls if it '
        'exits in time; if waiting for it is all that is left, wait with one foreground shell command that blocks '
        'until the output file shows what you need, rather than checking on it repeatedly. Next time, run a command '
        'you must wait on in the foreground (with a timeout of up to {minutes:int} minutes) and keep the background '
        'for work you can start and forget.'),
}
_DELIVERY_STARTS = re.compile(r' (?=When it finishes, its|Its result is delivered|If it finishes while|If you still need)')
# A background sentence this module doesn't know, so its text is never taken for the command's own output.
_OTHER_BACKGROUND = re.compile(r'Command [^\n]*\bbackground[^\n]*\bID: \w+')

NOTIFIED = 'You will be notified when it completes'
WAIT = (NOTIFIED + " — do not poll that file or sleep while waiting. Read the file only if the user asks for progress, "
        "or if you need a line it prints before you can go on, such as a server's ready line or port.")
NOT_FINISHED = ' Until then it has not finished, whatever its output shows, so do not start a step that needs its result.'
RUNNING_NOW = ' It is running now: do not start a second copy while it runs.'
NO_OUTPUT_YET = (' No output had been read from it when it was moved. A program that buffers its output, or a pipe '
                 'into one such as tail, can keep the output file empty until the command finishes.')
CHECK_FILE = ' To check interim output, use Read on that file path.'


@dataclass(frozen=True)
class Background:
    """A command that runs on: why, its task, the file its output goes to, and the advice Claude added."""
    how: str  # a BACKGROUND name
    task_id: str
    output_file_path: str | None = None
    seconds: int | None = None  # how long it ran in the foreground, for 'timeout' and 'limit'
    longest: bool = False  # for 'limit': no call may ask for longer
    advice: str | None = None
    cwd_note: dict | None = None  # BACKGROUND_CWD's fields
    delivery: tuple | None = None  # a DELIVERY name and its fields, when the result is a task record


@dataclass(frozen=True)
class ShellResult:
    """What a shell result says. `output` excludes everything else here."""
    output: str = ''
    exit_code: int | None = None  # Claude writes it only for a failure. 0: its record shows that there was none
    timed_out_after: str | None = None  # such as '2m 0s'
    killed: bool = False  # stopped as a task
    interrupted: bool = False  # in Claude's older words; see STOPPED
    persisted: Persisted | None = None  # for an output too large to keep whole
    cwd_reset_to: str | None = None
    background: Background | None = None
    changed_files: tuple | None = None  # a CHANGED_FILES name and its fields
    rate_limited: bool = False
    image: dict | None = None  # the image block's source


def default_advice(how, has_output):
    """What Claude 2.1.346 tells the model about a command it moved to the background."""
    if how == 'requested':
        return WAIT
    if how == 'user':
        return None
    if how == 'message':
        return NOTIFIED + '.' + NOT_FINISHED + RUNNING_NOW + CHECK_FILE
    return NOTIFIED + '.' + RUNNING_NOW + ('' if has_output else NO_OUTPUT_YET) + CHECK_FILE


def parse(call_input, native, tool='Bash'):
    """The fields of a stored result, or None when its text isn't one Claude writes for a shell call."""
    text = native.text
    if text is None:
        return _parse_image(native.content)
    if text.startswith('{"resultType":"task",'):
        result = _parse_task(text, tool)
    elif native.is_error and not text.endswith(ABORTED):
        result = _parse_failure(text, native.row)
    else:
        result = _parse_output(text, tool)
        if result is not None and result.cwd_reset_to is not None and _printed(native, result):
            result = replace(result, output=_joined(result.output, CWD_RESET.render(cwd_reset_to=result.cwd_reset_to)),
                             cwd_reset_to=None)
    if result is None or render(call_input, result, tool).content != text:
        return None
    if result.background is None and _OTHER_BACKGROUND.match(_last_line(result.output)):
        return None
    record = native.structured if isinstance(native.structured, dict) else None
    if result.persisted is not None and record is not None:
        result = replace(result, persisted=_exact(result.persisted, record.get('persistedOutputSize')))
    # For some commands a code above 0 is no failure, as for a `grep` that found nothing. The record then has a note.
    if record is not None and result == replace(result, exit_code=None, background=None, interrupted=False) and (
            'returnCodeInterpretation' not in record):
        result = replace(result, exit_code=0)
    return result


def _printed(native, result):
    """Whether the command itself printed the cwd line. Claude's record holds its own lines apart, in `stderr`."""
    record = native.structured if isinstance(native.structured, dict) else {}
    line, printed = CWD_RESET.render(cwd_reset_to=result.cwd_reset_to), record.get('stdout')
    return isinstance(printed, str) and printed.rstrip().endswith(line) and line not in str(record.get('stderr'))


def _joined(*parts):
    return '\n'.join(part for part in parts if part)


def _exact(persisted, size):
    """The block with the saved output's size in bytes, which its text rounds."""
    if persisted.original_size is None or not isinstance(size, int) or render_size(size) != render_size(persisted.original_size):
        return persisted
    return replace(persisted, original_size=size)


def render(call_input, result, tool='Bash'):
    ended = _failure(result)
    failed = ended is not None or result.interrupted
    if result.image is not None:
        note = [{'type': 'text', 'text': result.output}] if result.output else []
        return Native([{'type': 'image', 'source': result.image}, *note], failed, _record(result))
    text = _text(result, tool) if ended is None else ended
    record = f'Error: {text}' if ended is not None else _record(result)
    if result.background is not None and result.background.delivery is not None:
        name, fields = result.background.delivery
        text = to_json({'resultType': 'task', 'taskId': result.background.task_id, 'status': 'working',
                        'statusMessage': f'{text} {DELIVERY[name].render(**fields)}'})
    return Native(text, failed, record, TASK_STOPPED if result.killed else {})


def _record(result):
    """The `toolUseResult` of a command that didn't fail."""
    output = result.output
    if result.image is not None:
        output = f"data:{result.image.get('media_type')};base64,{result.image.get('data')}"
    elif result.persisted is not None:
        output = _joined(result.persisted.preview, output)
    record = {
        'stdout': output,
        'stderr': '' if result.cwd_reset_to is None else '\n' + CWD_RESET.render(cwd_reset_to=result.cwd_reset_to),
        'interrupted': result.interrupted, 'isImage': result.image is not None, 'noOutputExpected': False,
    }
    if result.persisted is not None:
        record['persistedOutputPath'] = result.persisted.path
        record['persistedOutputSize'] = result.persisted.original_size or result.persisted.saved_size
    if background := result.background:
        record['backgroundTaskId'] = background.task_id
        if background.output_file_path is not None:
            record['backgroundOutputPath'] = background.output_file_path
        if background.seconds is not None:
            record['timedOutAfterMs'] = background.seconds * 1000
        if background.how == 'limit':
            limit = {'backgroundLimitMs': background.seconds * 1000} if background.longest else {'subagentCapApplied': True}
            record.update(limit)
        if background.how in ('user', 'message'):
            record['backgroundedByUser' if background.how == 'user' else 'backgroundedToDeliverMessage'] = True
        if background.cwd_note is not None:
            record['backgroundCwdHint'] = BACKGROUND_CWD.render(**background.cwd_note)
    if result.changed_files is not None:
        record['staleReadFileStateHint'] = CHANGED_FILES[result.changed_files[0]].render(**result.changed_files[1])
    if result.rate_limited:
        record['ghRateLimitHint'] = RATE_LIMITED
    return record


def _parse_image(content):
    if not isinstance(content, list) or [block.get('type') for block in content] not in (['image'], ['image', 'text']) or (
            not isinstance(content[0].get('source'), dict)):
        return None
    return ShellResult(content[1]['text'] if len(content) > 1 else '', image=in_order(content[0])['source'])


def _parse_task(text, tool):
    try:
        message = json.loads(text).get('statusMessage')
    except ValueError:
        return None
    if not isinstance(message, str):
        return None
    for match in _DELIVERY_STARTS.finditer(message):
        if delivery := first(DELIVERY, message[match.end():]):
            result = _parse_output(message[:match.start()], tool)
            if result is not None and result.background is not None:
                return replace(result, background=replace(result.background, delivery=delivery))
    return None


def _parse_failure(text, row):
    if row.get('toolCallEnded') == 'task_stopped' and (fields := KILLED.parse(text)):
        found = {'killed': True}
    elif (fields := TIMED_OUT.parse(text)) and _DURATION.fullmatch(fields['timed_out_after']):
        found = {'exit_code': 143}
    elif fields := INTERRUPTED.parse(text):
        found = {'exit_code': 137, 'interrupted': True}
    elif fields := FAILED.parse(text):
        found = {}
    else:
        return None
    return ShellResult(**{**fields, **found, 'output': fields['output'] or ''})


def _failure(result):
    """The text of a command that failed or was stopped, or None for any other result."""
    output = result.output or None
    if result.killed:
        return KILLED.render(exit_code=result.exit_code or 137, output=output)
    if result.timed_out_after is not None:
        return TIMED_OUT.render(timed_out_after=result.timed_out_after, output=output)
    if not result.exit_code:
        return None
    if result.interrupted:
        return INTERRUPTED.render(output=output)
    return FAILED.render(exit_code=result.exit_code, output=output)


def _parse_output(text, tool):
    empty = EMPTY.parse(text)
    if empty is not None:
        return ShellResult() if empty['tool'] == tool else None
    found = {}
    if text == RATE_LIMITED or text.endswith('\n' + RATE_LIMITED):
        found['rate_limited'], text = True, text[:-len(RATE_LIMITED) - 1]
    if changed := first(CHANGED_FILES, _last_line(text)):
        found['changed_files'], text = changed, _without_last_line(text)
    cwd_note = BACKGROUND_CWD.parse(_last_line(text))
    sentence = _without_last_line(text) if cwd_note else text
    if background := first(BACKGROUND, _last_line(sentence)):
        how, fields = background
        found['background'] = Background(how, **fields, cwd_note=cwd_note)
        text = _without_last_line(sentence)
    if text == ABORTED or text.endswith('\n' + ABORTED):
        found['interrupted'], text = True, text[:-len(ABORTED) - 1]
    if reset := CWD_RESET.parse(_last_line(text)):
        found['cwd_reset_to'], text = reset['cwd_reset_to'], _without_last_line(text)
    if text.startswith('<persisted-output>\n'):
        block, end, rest = text.partition('</persisted-output>')
        if (persisted := parse_persisted(block + end)) is None:
            return None
        found['persisted'], text = persisted, rest[1:]
    return ShellResult(text, **found)


def _text(result, tool):
    parts = [render_persisted(result.persisted) if result.persisted is not None else '', result.output]
    if result.cwd_reset_to is not None:
        parts.append(CWD_RESET.render(cwd_reset_to=result.cwd_reset_to))
    if result.interrupted:
        parts.append(ABORTED)
    if background := result.background:
        fields = {'task_id': background.task_id, 'output_file_path': background.output_file_path,
                  'advice': background.advice}
        if background.seconds is not None:
            fields['seconds'] = background.seconds
        if background.longest:
            fields['longest'] = True
        parts.append(BACKGROUND[background.how].render(**fields))
        if background.cwd_note is not None:
            parts.append(BACKGROUND_CWD.render(**background.cwd_note))
    if result.changed_files is not None:
        wording, fields = result.changed_files
        parts.append(CHANGED_FILES[wording].render(**fields))
    if result.rate_limited:
        parts.append(RATE_LIMITED)
    return _joined(*parts) or EMPTY.render(tool=tool)


def _last_line(text):
    return text[text.rfind('\n') + 1:]


def _without_last_line(text):
    return text[:max(text.rfind('\n'), 0)]


# --- Grep and Glob, which Claude had up to 2.1.2xx ---

def parse_listing(call_input, native):
    """A search's result, which is what the command it stands for would print."""
    return None if native.is_error or native.text is None else ShellResult(native.text)


def render_listing(call_input, result):
    return Native(result.output, structured={})


# --- The same as normalized calls and results ---

UNSANDBOXED = 'require_escalated'  # `sandbox_mode` of a command that asks to run outside the sandbox
_PREVIEW = 2048  # what Claude's 'first 2KB' reads as
# What a call from another harness can say and Claude's can't.
_NO_PLACE = ('login', 'wait_ms_before_async', 'notification_timeout_s', 'environment_id', 'max_output_tokens', 'justification',
             'prefix_rule', 'additional_permissions')


def _args(given, ctx, shell=None):
    return nt.ShellArgs(command=given['command'], description=given.get('description'), shell=shell,
                        timeout_ms=given.get('timeout'), background=given.get('run_in_background'),
                        sandbox_mode=UNSANDBOXED if given.get('dangerouslyDisableSandbox') is True else None)


def _grep(given, ctx):
    mode = given.get('output_mode', 'files_with_matches')
    words = ['rg', *{'files_with_matches': ['-l'], 'count': ['-c']}.get(mode, [])]
    if mode == 'content' and given.get('-n', True):
        words.append('-n')
    words += [flag for flag, key in (('-i', '-i'), ('-U --multiline-dotall', 'multiline')) if given.get(key)]
    for flag, key in (('-A', '-A'), ('-B', '-B'), ('-C', '-C'), ('-C', 'context'), ('-g', 'glob'), ('-t', 'type')):
        if given.get(key) is not None:
            words.append(f'{flag} {shlex.quote(str(given[key]))}')
    words.append(f"-e {shlex.quote(given['pattern'])}")
    if given.get('path'):
        words.append(shlex.quote(given['path']))
    cut = [f"tail -n +{given['offset'] + 1}"] if given.get('offset') else []
    cut += [f"head -n {given['head_limit']}"] if given.get('head_limit') else []
    return nt.ShellArgs(command=' | '.join([' '.join(words), *cut]))


def _glob(given, ctx):
    where = f" {shlex.quote(given['path'])}" if given.get('path') else ''
    return nt.ShellArgs(command=f"rg --files -g {shlex.quote(given['pattern'])}{where}")


def _call(args, ctx):
    for name in _NO_PLACE:
        if getattr(args, name) is not None:
            ctx.lost('shell', name)
    for name in ('tty', 'daemon'):  # False is how every command of Claude's runs
        if getattr(args, name):
            ctx.lost('shell', name)
    program = (args.shell or '').replace('\\', '/').rpartition('/')[2].removesuffix('.exe')
    powershell = program in ('powershell', 'pwsh')
    if program and not powershell:
        ctx.lost('shell', 'shell')
    given = {'command': args.command if args.cwd is None else f'cd {shlex.quote(args.cwd)} && {args.command}',
             'description': args.description, 'timeout': args.timeout_ms,
             'run_in_background': True if args.daemon else args.background}
    if args.sandbox_mode == UNSANDBOXED:
        given['dangerouslyDisableSandbox'] = True
    elif args.sandbox_mode not in (None, 'use_default'):
        ctx.lost('shell', 'sandbox_mode')
    return 'PowerShell' if powershell else 'Bash', {name: value for name, value in given.items() if value is not None}


def _detail(args, record, ctx):
    task, kept = record.background, record.persisted
    state = ('running' if task else 'timed_out' if record.timed_out_after is not None
             else 'killed' if record.killed or record.interrupted else 'completed')
    seconds = None if task is None or task.seconds is None else task.seconds * 1000
    parts = () if record.image is None else media.to_parts([{'type': 'image', 'source': record.image}])
    parts += tuple(nt.TextPart(text=text) for text in (kept and kept.preview, record.output) if text)
    return nt.ShellDetail(
        state=state, exit_code=record.exit_code, task_id=task and task.task_id,
        output_file_path=task.output_file_path if task else kept and kept.path,
        truncated=True if kept else None, original_size_bytes=kept and kept.original_size,
        wall_time_ms=_milliseconds(record.timed_out_after) if state == 'timed_out' else seconds,
        cwd_reset_to=record.cwd_reset_to), parts


def _record_of(args, detail, parts, ctx):
    for name in ('signal', 'original_token_count', 'chunk_id'):
        if getattr(detail, name) is not None:
            ctx.lost('shell', name)
    if detail.state == 'running':  # a picture would leave no room for the sentence that names the task
        output = '\n'.join(filter(None, media.to_texts(parts, ctx, 'the result of a command in the background')))
        return ShellResult(output, cwd_reset_to=detail.cwd_reset_to, background=_background(args, detail, bool(output), ctx))
    image, texts = _blocks(parts, ctx)
    facts = {'image': image, 'cwd_reset_to': detail.cwd_reset_to, 'exit_code': detail.exit_code}
    if detail.output_file_path is not None:
        if detail.truncated and detail.original_size_bytes and texts:
            shown = _PREVIEW if ctx.harness == 'claude' else len(texts[0].encode())
            facts['persisted'] = Persisted(detail.output_file_path, texts.pop(0), detail.original_size_bytes, preview_limit=shown)
        else:
            ctx.lost('shell', 'output_file_path')
    if detail.state == 'timed_out':
        limit = args.timeout_ms if detail.wall_time_ms is None else detail.wall_time_ms
        facts['exit_code'] = 143  # Claude's own for this
        if limit is None:
            texts.insert(0, 'Command timed out')
        else:
            facts['timed_out_after'] = _duration(limit)
    elif detail.state == 'killed':
        facts.update(killed=True, exit_code=detail.exit_code or 137)
    elif detail.wall_time_ms is not None:
        ctx.lost('shell', 'wall_time_ms')
    if 'persisted' in facts and (facts['exit_code'] or facts.get('killed')):  # Claude shows a failed command's output whole
        texts.insert(0, facts.pop('persisted').preview)
        ctx.lost('shell', 'output_file_path')
    return ShellResult('\n'.join(texts), **facts)


def _blocks(parts, ctx):
    """The source of the image among `parts`, or None, and the texts. Claude's shell gives one image at most."""
    made = media.to_content(parts, ctx)
    blocks = [{'type': 'text', 'text': made}] if isinstance(made, str) else made
    images = [block['source'] for block in blocks if block['type'] == 'image']
    if len(images) > 1 or any(block['type'] not in ('image', 'text') for block in blocks):
        ctx.lost("a file or a further image in a command's output")
    return images[0] if images else None, [block['text'] for block in blocks if block['type'] == 'text' and block['text']]


def _background(args, detail, has_output, ctx):
    """How a command came to run on, as far as the call and its result tell."""
    how, seconds = 'requested', None
    if not (args.background or args.daemon) and detail.wall_time_ms is not None:
        seconds = round(detail.wall_time_ms / 1000)
        at_limit = ctx.harness == 'claude' or (args.timeout_ms is not None and detail.wall_time_ms >= args.timeout_ms)
        how = 'timeout' if at_limit else 'limit'
    advice = None if detail.output_file_path is None else default_advice(how, has_output)
    return Background(how, detail.task_id or 'unknown', detail.output_file_path, seconds, advice=advice)


_UNITS = {'ms': 1, 's': 1000, 'm': 60000, 'h': 3600000, 'd': 86400000}


def _milliseconds(text):
    """The time in Claude's words, such as '2m 0s'."""
    return sum(int(number) * _UNITS[unit] for number, unit in re.findall(r'(\d+)(ms|[smhd])', text))


def _duration(milliseconds):
    """A time limit in Claude's words."""
    if milliseconds < 1000:
        return f'{int(milliseconds)}ms'
    if milliseconds < 60000:
        return f'{int(milliseconds // 1000)}s'
    minutes, rest = divmod(milliseconds, 60000)
    seconds = int(minutes) * 60 + math.floor(rest / 1000 + 0.5)
    days, hours, minutes = seconds // 86400, seconds // 3600 % 24, seconds // 60 % 60
    if days:
        return f'{days}d {hours}h {minutes}m'
    return f'{hours}h {minutes}m {seconds % 60}s' if hours else f'{minutes}m {seconds % 60}s'


def _track(call, result, ctx):
    detail = result and result.detail
    if detail is not None and detail.task_id is not None:
        ctx.tasks[detail.task_id] = Task(call.call_id, 'shell', call.arguments.command, ctx.at, detail.output_file_path)


ARGS = {'Bash': _args, 'PowerShell': lambda given, ctx: _args(given, ctx, 'powershell'), 'Grep': _grep, 'Glob': _glob}
CALLS = {'shell': _call}
DETAILS = {'shell': (_detail, _record_of)}
# The screen's copy of the output. It is as the command printed it, so it can differ in white space, and hold more of a saved one.
UNKEPT = {'Bash': ('stdout',), 'PowerShell': ('stdout',)}
TRACK = {'shell': _track}
