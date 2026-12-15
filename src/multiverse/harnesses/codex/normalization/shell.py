"""Codex's model-visible exec_command, write_stdin and legacy shell output."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import PurePosixPath, PureWindowsPath
import posixpath
import re
import shlex
from urllib.parse import unquote, urlsplit

from multiverse import normalized_transcript as n

from . import calls, cells, display, interruptions, media
from .context import Native


# core/src/tools/context.rs::ExecCommandToolOutput::response_header. An
# intercepted apply_patch can have neither an exit code nor a process ID.
_EXEC = re.compile(
    r'(?:Chunk ID: (?P<chunk>[^\n]+)\n)?'
    r'(?:Wall time: (?P<seconds>[0-9]{1,20}\.[0-9]{4}) seconds\n)?'
    r'(?:Process exited with code (?P<exit>-?[0-9]{1,10})\n)?'
    r'(?:Process running with session ID (?P<session>[^\n]+)\n)?'
    r'(?:Original token count: (?P<tokens>[0-9]{1,20})\n)?'
    r'Output:\n'
)
# core/src/tools/mod.rs::format_exec_output_for_model, also used by apply_patch.
_LEGACY = re.compile(
    r'Exit code: (?P<exit>-?[0-9]{1,10})\n'
    r'Wall time: (?P<seconds>[0-9]{1,20}(?:\.[0-9])?) seconds\n'
    r'(?:Total output lines: (?P<lines>[0-9]{1,20})\n)?'
    r'Output:\n'
)
_TIMEOUT = re.compile(r'command timed out after ([0-9]{1,20}) milliseconds\n')
_TRUNCATION = re.compile(
    r'^Warning: truncated output \(original token count: [0-9]+\)\n'
    r'|…[0-9]+ (?:tokens|chars) truncated…'
    r'|(?:^|\n)\.\.\. [0-9]+ bytes omitted \.\.\.\n'
    r'|\n\.\.\. command output truncated for persistence \.\.\.\n'
)


@dataclass(frozen=True)
class ExecOutput:
    """Keep seconds at wire precision, including tenths of a millisecond."""
    output: str
    wall_time_seconds: Decimal | None
    exit_code: int | None = None
    session_id: str | None = None
    chunk_id: str | None = None
    original_token_count: int | None = None
    legacy: bool = False
    total_lines: int | None = None
    timed_out_ms: int | None = None

    @property
    def truncated(self):
        # Original token count is also present for short, complete responses.
        return self.total_lines is not None or _TRUNCATION.search(self.output) is not None


def parse(text: str) -> ExecOutput | None:
    """Return None for an unframed error, interruption or unknown format."""
    if match := _EXEC.match(text):
        # Imported polls may have only a process status. A bare Output:
        # prefix does not prove there was a shell header.
        if not (match['seconds'] or match['exit'] or match['session']):
            return None
        return ExecOutput(
            text[match.end():], Decimal(match['seconds']) if match['seconds'] else None,
            exit_code=int(match['exit']) if match['exit'] else None,
            session_id=match['session'], chunk_id=match['chunk'],
            original_token_count=int(match['tokens']) if match['tokens'] else None,
        )
    if match := _LEGACY.match(text):
        # core/src/exec.rs sets both the exit code and the timeout sentence.
        # Either can occur alone in a normal command's result.
        exit_code = int(match['exit'])
        timeout = _TIMEOUT.match(text, match.end()) if exit_code == 124 else None
        return ExecOutput(
            text[timeout.end() if timeout else match.end():], Decimal(match['seconds']),
            exit_code=exit_code, legacy=True,
            total_lines=int(match['lines']) if match['lines'] else None,
            timed_out_ms=int(timeout[1]) if timeout else None,
        )
    return None


def render(result: ExecOutput) -> str:
    if result.legacy:
        if result.wall_time_seconds is None or result.exit_code is None or any(value is not None for value in (
                result.session_id, result.chunk_id, result.original_token_count)):
            raise ValueError('Invalid legacy shell result')
        # Codex rounds to a tenth and displays whole seconds without ".0".
        seconds = result.wall_time_seconds.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
        wall_time = str(seconds).removesuffix('.0')
        lines = [f'Exit code: {result.exit_code}', f'Wall time: {wall_time} seconds']
        if result.total_lines is not None:
            lines.append(f'Total output lines: {result.total_lines}')
        lines.append('Output:')
        if result.timed_out_ms is not None:
            if result.exit_code != 124:
                raise ValueError('A timed out legacy shell command must have exit code 124')
            lines.append(f'command timed out after {result.timed_out_ms} milliseconds')
    else:
        if result.total_lines is not None or result.timed_out_ms is not None:
            raise ValueError('Only legacy shell output has an explicit line count or timeout')
        if any(value is not None and (not value or '\n' in value)
               for value in (result.session_id, result.chunk_id)):
            raise ValueError('Shell result IDs must fit on a single header line')
        lines = []
        if result.chunk_id:
            lines.append(f'Chunk ID: {result.chunk_id}')
        if result.wall_time_seconds is not None:
            lines.append(f'Wall time: {result.wall_time_seconds:.4f} seconds')
        elif result.exit_code is None and result.session_id is None:
            return result.output
        if result.exit_code is not None:
            lines.append(f'Process exited with code {result.exit_code}')
        if result.session_id is not None:
            lines.append(f'Process running with session ID {result.session_id}')
        if result.original_token_count is not None:
            lines.append(f'Original token count: {result.original_token_count}')
        lines.append('Output:')
    lines.append(result.output)
    return '\n'.join(lines)


_INT_ID = re.compile(r'-?(?:0|[1-9][0-9]*)')
_WINDOWS_DRIVE = re.compile(r'^[a-zA-Z]:[\\/]')
_UNIX_SHELLS = frozenset(('bash', 'zsh', 'sh'))
_PWSH_SHELLS = frozenset(('pwsh', 'powershell'))
_CODEX_SANDBOX_MODES = frozenset(('use_default', 'with_additional_permissions', 'require_escalated'))
_UNKNOWN_PROCESS_ID = re.compile(r'^(?:write_stdin failed: )?Unknown process id .+$')


def _is_int(value):
    return type(value) is int


def _is_bool(value):
    return type(value) is bool


def _default_namespace(call):
    return call.get('namespace') in (None, '', 'functions')


def _json_object(raw):
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _seconds_to_ms(seconds: Decimal) -> int | float:
    ms = seconds * Decimal(1000)
    whole = int(ms)
    return whole if ms == whole else float(ms)


def _ms_to_seconds(ms: int | float | None) -> Decimal | None:
    if ms is None:
        return None
    return Decimal(str(ms)) / Decimal(1000)


def _duration_to_ms(duration) -> int | float | None:
    if not isinstance(duration, dict):
        return None
    secs, nanos = duration.get('secs'), duration.get('nanos')
    if not (_is_int(secs) and _is_int(nanos)) or secs < 0 or nanos < 0:
        return None
    ms = Decimal(secs) * Decimal(1000) + Decimal(nanos) / Decimal(1_000_000)
    whole = int(ms)
    return whole if ms == whole else float(ms)


def _session_id_wire(task_id: str) -> int | str:
    if _INT_ID.fullmatch(task_id):
        value = int(task_id)
        if -(1 << 31) <= value < (1 << 31):
            return value
    return task_id


def uri_to_path(value: str) -> str:
    """Convert a Codex file:// PathUri back to a path string without filesystem access."""
    if not value.startswith('file:'):
        return value
    parsed = urlsplit(value)
    path = unquote(parsed.path)
    if len(path) >= 3 and path[0] == '/' and path[1].isalpha() and path[2] == ':':
        return path[1:]
    if parsed.netloc and parsed.netloc != 'localhost':
        return f'//{parsed.netloc}{path}'
    return path


def resolve_path(path: str, cwd: str) -> str:
    """Resolve a relative path lexically against cwd for display PathUri fields."""
    if path.startswith('file:') or path.startswith('/') or _WINDOWS_DRIVE.match(path) or path.startswith('\\\\'):
        return path
    base = uri_to_path(cwd)
    if _WINDOWS_DRIVE.match(base) or base.startswith('\\\\'):
        return str(PureWindowsPath(base) / path)
    if base.startswith('/'):
        return posixpath.normpath(posixpath.join(base, path))
    return str(PurePosixPath(base) / path)


def plain_text(parts, ctx, *, tool: str) -> str:
    """Join text parts and record any dropped non-text parts in ctx.lost."""
    chunks = []
    for part in parts:
        if isinstance(part, n.TextPart):
            chunks.append(part.text)
        else:
            ctx.lost.append(f'{tool} non-text output part ({part.kind})')
    return ''.join(chunks)


def _read_parts(blocks, ctx) -> tuple[n.Part, ...]:
    if not blocks:
        return ()
    if all(isinstance(block, dict) and block.get('type') == 'input_text' and isinstance(block.get('text'), str)
           for block in blocks):
        return tuple(n.TextPart(text=block['text']) for block in blocks)
    return media.read_parts(blocks, ctx=ctx)


def _write_parts(parts, ctx) -> list[dict]:
    if not parts:
        return []
    if all(isinstance(part, n.TextPart) for part in parts):
        return [{'type': 'input_text', 'text': part.text} for part in parts]
    return media.write_parts(parts, ctx=ctx)


def _shell_stem(executable: str) -> str:
    base = executable.replace('\\', '/').rsplit('/', 1)[-1]
    stem = base.rsplit('.', 1)[0] if '.' in base else base
    return stem.lower()


def _unwrap_argv(argv: list[str]) -> tuple[str, str | None, bool | None]:
    if len(argv) == 1:
        return argv[0], None, None
    if len(argv) == 3:
        exe, flag, script = argv
        stem = _shell_stem(exe)
        if stem in _UNIX_SHELLS and flag in ('-lc', '-c'):
            return script, exe, flag == '-lc'
        if stem in _PWSH_SHELLS and flag.lower() == '-command':
            return script, exe, True
        if stem == 'cmd' and flag.lower() == '/c':
            return script, exe, None
    if len(argv) == 4:
        exe, skip, flag, script = argv
        if _shell_stem(exe) in _PWSH_SHELLS and skip.lower() == '-noprofile' and flag.lower() == '-command':
            return script, exe, False
    return shlex.join(argv), None, None


def _native_json(payload, fmt: str):
    if payload is not None and payload.harness == 'codex' and payload.format == fmt:
        try:
            value = payload.to_json()
        except (ValueError, UnicodeDecodeError):
            return None
        if isinstance(value, dict):
            return value
    return None


def _pty_nested(result: ExecOutput) -> dict:
    nested = {}
    if result.chunk_id:
        nested['chunk_id'] = result.chunk_id
    if result.wall_time_seconds is not None:
        nested['wall_time_seconds'] = float(result.wall_time_seconds)
    if result.exit_code is not None:
        nested['exit_code'] = result.exit_code
    if result.session_id is not None:
        nested['session_id'] = _session_id_wire(result.session_id)
    if result.original_token_count is not None:
        nested['original_token_count'] = result.original_token_count
    nested['output'] = result.output
    return nested


def _safe_command_item(item_id, command, *, cwd, **kwargs):
    try:
        return display.command(item_id, command, cwd=cwd, **kwargs)
    except ValueError:
        return None


def build_exec_native(call_id: str, command: str, *, ctx, output_text: str | None = None,
                      exit_code: int | None = None, state: str | None = None,
                      wall_time_ms: int | float | None = None, environment_id: str | None = None,
                      cwd: str | None = None, unanswered: bool = False,
                      interruption: n.Interruption | None = None,
                      raw: bool = False, error: bool = False) -> Native:
    """Build a synthetic exec_command Native for file/skill tools translated to shell."""
    arguments = {'cmd': command}
    if cwd is not None:
        arguments['workdir'] = cwd
    if environment_id is not None:
        arguments['environment_id'] = environment_id
    native_call = calls.tool_call('exec_command', arguments, call_id)
    if unanswered:
        return Native(call=native_call)
    display_cwd = resolve_path(cwd, ctx.cwd) if cwd else ctx.cwd
    if interruption is not None:
        status = 'declined' if interruption.kind == 'rejected' else 'failed'
        item = _safe_command_item(call_id, command, cwd=display_cwd, status=status, output=output_text)
        return Native(call=native_call, output=None, nested=None, item=item)
    text = output_text or ''
    if raw:
        return Native(call=native_call, output=text, nested=text, item=None, wall_time_ms=wall_time_ms)
    if error:
        if exit_code is None:
            item = _safe_command_item(call_id, command, cwd=display_cwd, status='failed',
                                      output=text, duration_ms=wall_time_ms)
            return Native(call=native_call, output=text, nested=text, item=item, wall_time_ms=wall_time_ms)
    seconds = _ms_to_seconds(wall_time_ms)
    exec_out = ExecOutput(text, seconds, exit_code=exit_code)
    rendered = render(exec_out)
    nested = _pty_nested(exec_out)
    status = 'completed' if (state == 'completed' and (exit_code is None or exit_code == 0)) else 'failed'
    if state is None and exit_code is not None:
        status = 'completed' if exit_code == 0 else 'failed'
    item = _safe_command_item(call_id, command, cwd=display_cwd, status=status, output=text,
                              exit_code=exit_code, duration_ms=wall_time_ms)
    return Native(call=native_call, output=rendered, nested=nested, item=item, wall_time_ms=wall_time_ms)


def _read_command_item(item, *, ctx) -> n.ScriptAction | None:
    if not isinstance(item, dict) or item.get('type') != 'CommandExecution':
        return None
    call_id = item.get('id')
    if not isinstance(call_id, str) or not call_id:
        return None
    source = item.get('source')
    if source == 'user_shell':
        return None
    if source == 'unified_exec_interaction':
        process_id = item.get('process_id')
        if not isinstance(process_id, (str, int)) or _is_bool(process_id) or str(process_id) == '':
            return None
        interaction = item.get('interaction_input')
        if interaction == '\x03':
            action, text_in = 'kill', None
        elif isinstance(interaction, str) and interaction:
            action, text_in = 'send_input', interaction
        else:
            action, text_in = 'poll', None
        tool_call = n.ToolCall(
            call_id=call_id,
            arguments=n.TaskControlArgs(action=action, task_id=str(process_id), input=text_in),
            native=ctx.opaque('codex.write_stdin', {}),
        )
        agg = item.get('aggregated_output')
        content = (n.TextPart(text=agg),) if isinstance(agg, str) and agg else ()
        status = item.get('status')
        exit_code = item.get('exit_code') if _is_int(item.get('exit_code')) else None
        if status == 'declined':
            tool_result = n.ToolResult(call_id=call_id, tool='task_control', detail=None, content=content,
                                       interruption=n.Interruption(kind='rejected', by='user'))
        elif status == 'in_progress':
            tool_result = n.ToolResult(call_id=call_id, detail=n.TaskControlDetail(outcome='ok', state='running'),
                                       content=content)
        elif status in ('completed', 'failed'):
            state = 'completed' if (status == 'completed' or exit_code is not None) else 'failed'
            outcome = 'ok' if (status == 'completed' or exit_code is not None) else 'error'
            tool_result = n.ToolResult(call_id=call_id,
                                       detail=n.TaskControlDetail(outcome=outcome, state=state, exit_code=exit_code),
                                       content=content)
        else:
            tool_result = n.ToolResult(call_id=call_id, detail=n.TaskControlDetail(outcome='raw'), content=content)
        return n.ScriptAction(call=tool_call, result=tool_result)

    argv = item.get('command')
    if isinstance(argv, list) and argv and all(isinstance(part, str) for part in argv):
        command, shell_bin, login = _unwrap_argv(argv)
    else:
        parsed_cmd = item.get('parsed_cmd')
        if (isinstance(parsed_cmd, list) and parsed_cmd and isinstance(parsed_cmd[0], dict)
                and isinstance(parsed_cmd[0].get('cmd'), str)):
            command, shell_bin, login = parsed_cmd[0]['cmd'], None, None
            argv = None
        else:
            return None

    raw_cwd = item.get('cwd')
    call_cwd = None
    if isinstance(raw_cwd, str) and raw_cwd:
        decoded_cwd = uri_to_path(raw_cwd)
        if decoded_cwd != uri_to_path(ctx.cwd):
            call_cwd = decoded_cwd

    display_meta = {}
    if argv is not None:
        display_meta['argv'] = argv
    for key in ('parsed_cmd', 'source', 'plugin_id', 'script_path'):
        if item.get(key) is not None:
            display_meta[key] = item[key]
    call_native = ctx.opaque('codex.shell_display', display_meta) if display_meta else None
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.ShellArgs(command=command, cwd=call_cwd, shell=shell_bin, login=login),
        native=call_native,
    )

    agg = item.get('aggregated_output')
    content = (n.TextPart(text=agg),) if isinstance(agg, str) and agg else ()
    truncated = True if (isinstance(agg, str) and _TRUNCATION.search(agg)) else None
    exit_code = item.get('exit_code') if _is_int(item.get('exit_code')) else None
    wall_time_ms = _duration_to_ms(item.get('duration'))
    raw_pid = item.get('process_id')
    process_id = str(raw_pid) if (isinstance(raw_pid, (str, int)) and not _is_bool(raw_pid) and str(raw_pid)) else None
    status = item.get('status')

    if status == 'declined':
        tool_result = n.ToolResult(call_id=call_id, tool='shell', detail=None, content=content,
                                   interruption=n.Interruption(kind='rejected', by='user'))
    elif status == 'in_progress':
        tool_result = n.ToolResult(
            call_id=call_id,
            detail=n.ShellDetail(state='running', task_id=process_id, truncated=truncated, wall_time_ms=wall_time_ms),
            content=content,
        )
    elif status == 'completed':
        tool_result = n.ToolResult(
            call_id=call_id,
            detail=n.ShellDetail(state='completed', exit_code=exit_code, truncated=truncated,
                                 wall_time_ms=wall_time_ms),
            content=content,
        )
    elif status == 'failed':
        state = 'completed' if exit_code is not None else 'error'
        tool_result = n.ToolResult(
            call_id=call_id,
            detail=n.ShellDetail(state=state, exit_code=exit_code, truncated=truncated, wall_time_ms=wall_time_ms),
            content=content,
        )
    else:
        tool_result = n.ToolResult(
            call_id=call_id,
            detail=n.ShellDetail(state='raw', exit_code=exit_code, truncated=truncated, wall_time_ms=wall_time_ms),
            content=content,
        )
    return n.ScriptAction(call=tool_call, result=tool_result)


def _display_meta_from_item(item, ctx):
    if not isinstance(item, dict) or item.get('type') != 'CommandExecution':
        return None
    meta = {}
    argv = item.get('command')
    if isinstance(argv, list) and argv and all(isinstance(part, str) for part in argv):
        meta['argv'] = argv
    for key in ('parsed_cmd', 'source', 'plugin_id', 'script_path'):
        if item.get(key) is not None:
            meta[key] = item[key]
    return ctx.opaque('codex.shell_display', meta) if meta else None


def _read_shell_result(call_id: str, output, *, ctx, allow_json_legacy=False) -> n.ToolResult | None:
    if output is None:
        return None
    raw = output.get('output')
    if isinstance(raw, list):
        return n.ToolResult(call_id=call_id, detail=n.ShellDetail(state='raw'), content=_read_parts(raw, ctx))
    if not isinstance(raw, str):
        return n.ToolResult(call_id=call_id, detail=n.ShellDetail(state='raw'), content=())

    parsed = parse(raw)
    if parsed is not None:
        if parsed.timed_out_ms is not None:
            state = 'timed_out'
        elif parsed.session_id is not None:
            state = 'running'
        else:
            state = 'completed'
        wall_time_ms = _seconds_to_ms(parsed.wall_time_seconds) if parsed.wall_time_seconds is not None else None
        content = (n.TextPart(text=parsed.output),) if parsed.output else ()
        result_native = None
        if parsed.legacy:
            meta = {'legacy': True}
            if parsed.total_lines is not None:
                meta['total_lines'] = parsed.total_lines
            if parsed.timed_out_ms is not None:
                meta['timed_out_ms'] = parsed.timed_out_ms
            result_native = ctx.opaque('codex.shell_output', meta)
        detail = n.ShellDetail(
            state=state,
            exit_code=parsed.exit_code,
            task_id=parsed.session_id,
            truncated=True if parsed.truncated else None,
            original_token_count=parsed.original_token_count,
            wall_time_ms=wall_time_ms,
            chunk_id=parsed.chunk_id,
        )
        return n.ToolResult(call_id=call_id, detail=detail, content=content, native=result_native)

    if allow_json_legacy:
        obj = _json_object(raw)
        if obj is not None and isinstance(obj.get('output'), str) and isinstance(obj.get('metadata'), dict):
            meta = obj['metadata']
            exit_code = meta.get('exit_code') if _is_int(meta.get('exit_code')) else None
            dur = meta.get('duration_seconds')
            wall_time_ms = (_seconds_to_ms(Decimal(str(dur)))
                            if isinstance(dur, (int, float)) and not _is_bool(dur) and dur >= 0 else None)
            text = obj['output']
            content = (n.TextPart(text=text),) if text else ()
            return n.ToolResult(
                call_id=call_id,
                detail=n.ShellDetail(state='completed', exit_code=exit_code, wall_time_ms=wall_time_ms),
                content=content,
            )

    content = (n.TextPart(text=raw),) if raw else ()
    if interruptions.parse(raw) is not None:
        return n.ToolResult(call_id=call_id, detail=n.ShellDetail(state='raw'), content=content)
    if raw.startswith(('exec_command failed: ', 'failed to parse function arguments: ',
                       'login shell is disabled by config;')):
        return n.ToolResult(call_id=call_id, detail=n.ShellDetail(state='error'), content=content)
    return n.ToolResult(call_id=call_id, detail=n.ShellDetail(state='raw'), content=content)


def _read_exec_command(call, output, item, *, ctx) -> n.ScriptAction | None:
    call_id = call.get('call_id')
    args = _json_object(call.get('arguments'))
    if not isinstance(call_id, str) or not call_id or args is None or not isinstance(args.get('cmd'), str):
        return None
    prefix = args.get('prefix_rule')
    prefix_rule = tuple(prefix) if isinstance(prefix, list) and all(isinstance(p, str) for p in prefix) else None
    additional = args.get('additional_permissions')
    shell_args = n.ShellArgs(
        command=args['cmd'],
        cwd=args['workdir'] if isinstance(args.get('workdir'), str) and args['workdir'] else None,
        shell=args['shell'] if isinstance(args.get('shell'), str) else None,
        login=args['login'] if _is_bool(args.get('login')) else None,
        tty=args['tty'] if _is_bool(args.get('tty')) else None,
        timeout_ms=args['timeout_ms'] if _is_int(args.get('timeout_ms')) else None,
        wait_ms_before_async=args['yield_time_ms'] if _is_int(args.get('yield_time_ms')) else None,
        environment_id=args['environment_id'] if isinstance(args.get('environment_id'), str) else None,
        max_output_tokens=args['max_output_tokens'] if _is_int(args.get('max_output_tokens')) else None,
        sandbox_mode=args['sandbox_permissions'] if isinstance(args.get('sandbox_permissions'), str) else None,
        justification=args['justification'] if isinstance(args.get('justification'), str) else None,
        prefix_rule=prefix_rule,
        additional_permissions=additional if isinstance(additional, dict) else None,
    )
    tool_call = n.ToolCall(call_id=call_id, arguments=shell_args, native=_display_meta_from_item(item, ctx))
    tool_result = _read_shell_result(call_id, output, ctx=ctx)
    return n.ScriptAction(call=tool_call, result=tool_result)


def _read_local_shell(call, output, item, *, ctx) -> n.ScriptAction | None:
    call_id = call.get('call_id') or call.get('id')
    action = call.get('action')
    if not isinstance(call_id, str) or not call_id or not isinstance(action, dict) or action.get('type') != 'exec':
        return None
    argv = action.get('command')
    if not isinstance(argv, list) or not argv or not all(isinstance(part, str) for part in argv):
        return None
    command, shell_bin, login = _unwrap_argv(argv)
    if action.get('env'):
        ctx.lost.append('local_shell_call env')
    if action.get('user'):
        ctx.lost.append('local_shell_call user')
    workdir = action.get('working_directory')
    timeout_ms = action.get('timeout_ms') if _is_int(action.get('timeout_ms')) else None
    native = _display_meta_from_item(item, ctx) or ctx.opaque('codex.shell_display', {'argv': argv})
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.ShellArgs(
            command=command,
            cwd=workdir if isinstance(workdir, str) and workdir else None,
            shell=shell_bin,
            login=login,
            timeout_ms=timeout_ms,
        ),
        native=native,
    )
    tool_result = _read_shell_result(call_id, output, ctx=ctx, allow_json_legacy=True)
    return n.ScriptAction(call=tool_call, result=tool_result)


def _read_legacy_shell_fn(call, output, item, *, ctx) -> n.ScriptAction | None:
    call_id = call.get('call_id')
    args = _json_object(call.get('arguments'))
    if not isinstance(call_id, str) or not call_id or args is None:
        return None
    name = call.get('name')
    raw_cmd = args.get('command')
    argv = None
    if name == 'shell' and isinstance(raw_cmd, list) and raw_cmd and all(isinstance(p, str) for p in raw_cmd):
        command, shell_bin, login = _unwrap_argv(raw_cmd)
        argv = raw_cmd
    elif name == 'shell_command' and isinstance(raw_cmd, str):
        command, shell_bin = raw_cmd, None
        login = args['login'] if _is_bool(args.get('login')) else None
    else:
        return None
    workdir = args.get('workdir')
    prefix = args.get('prefix_rule')
    prefix_rule = tuple(prefix) if isinstance(prefix, list) and all(isinstance(p, str) for p in prefix) else None
    native = _display_meta_from_item(item, ctx) or (
        ctx.opaque('codex.shell_display', {'argv': argv}) if argv is not None else None
    )
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.ShellArgs(
            command=command,
            cwd=workdir if isinstance(workdir, str) and workdir else None,
            shell=shell_bin,
            login=login,
            timeout_ms=args['timeout_ms'] if _is_int(args.get('timeout_ms')) else None,
            sandbox_mode=args['sandbox_permissions'] if isinstance(args.get('sandbox_permissions'), str) else None,
            justification=args['justification'] if isinstance(args.get('justification'), str) else None,
            prefix_rule=prefix_rule,
        ),
        native=native,
    )
    tool_result = _read_shell_result(call_id, output, ctx=ctx, allow_json_legacy=True)
    return n.ScriptAction(call=tool_call, result=tool_result)


def _read_write_stdin(call, output, *, ctx) -> n.ScriptAction | None:
    call_id = call.get('call_id')
    args = _json_object(call.get('arguments'))
    if not isinstance(call_id, str) or not call_id or args is None:
        return None
    raw_sid = args.get('session_id')
    if not (_is_int(raw_sid) or (isinstance(raw_sid, str) and raw_sid)):
        return None
    task_id = str(raw_sid)
    chars = args.get('chars')
    if chars is not None and not isinstance(chars, str):
        return None
    if chars == '\x03':
        action, text_in = 'kill', None
    elif chars:
        action, text_in = 'send_input', chars
    else:
        action, text_in = 'poll', None
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.TaskControlArgs(
            action=action,
            task_id=task_id,
            input=text_in,
            wait_ms=args['yield_time_ms'] if _is_int(args.get('yield_time_ms')) else None,
            max_output_tokens=args['max_output_tokens'] if _is_int(args.get('max_output_tokens')) else None,
        ),
        native=ctx.opaque('codex.write_stdin', {}),
    )
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    raw = output.get('output')
    if isinstance(raw, list):
        tool_result = n.ToolResult(call_id=call_id, detail=n.TaskControlDetail(outcome='raw'),
                                   content=_read_parts(raw, ctx))
        return n.ScriptAction(call=tool_call, result=tool_result)
    if not isinstance(raw, str):
        return n.ScriptAction(call=tool_call, result=n.ToolResult(call_id=call_id,
                                                                  detail=n.TaskControlDetail(outcome='raw')))
    parsed = parse(raw)
    if parsed is not None:
        content = (n.TextPart(text=parsed.output),) if parsed.output else ()
        if parsed.session_id is not None:
            state = 'running'
        elif parsed.exit_code is not None:
            state = 'completed'
        else:
            state = None
        meta = {}
        if parsed.wall_time_seconds is not None:
            meta['wall_time_seconds'] = str(parsed.wall_time_seconds)
        if parsed.chunk_id is not None:
            meta['chunk_id'] = parsed.chunk_id
        if parsed.original_token_count is not None:
            meta['original_token_count'] = parsed.original_token_count
        if parsed.session_id is not None:
            meta['session_id'] = parsed.session_id
        result_native = ctx.opaque('codex.shell_output', meta) if meta else None
        tool_result = n.ToolResult(
            call_id=call_id,
            detail=n.TaskControlDetail(outcome='ok', state=state, exit_code=parsed.exit_code),
            content=content,
            native=result_native,
        )
        return n.ScriptAction(call=tool_call, result=tool_result)

    content = (n.TextPart(text=raw),) if raw else ()
    if interruptions.parse(raw) is not None:
        detail = n.TaskControlDetail(outcome='raw')
    elif _UNKNOWN_PROCESS_ID.fullmatch(raw) and action == 'kill':
        detail = n.TaskControlDetail(outcome='not_running')
    elif raw.startswith(('write_stdin failed: ', 'write_stdin approval failed: ',
                         'failed to parse function arguments: ')):
        detail = n.TaskControlDetail(outcome='error')
    else:
        detail = n.TaskControlDetail(outcome='raw')
    return n.ScriptAction(call=tool_call, result=n.ToolResult(call_id=call_id, detail=detail, content=content))


def _read_wait(call, output, *, ctx) -> n.ScriptAction | None:
    call_id = call.get('call_id')
    parsed_args = cells.parse_wait(call)
    if not isinstance(call_id, str) or not call_id or parsed_args is None:
        return None
    action = 'kill' if parsed_args.get('terminate') else 'poll'
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.TaskControlArgs(
            action=action,
            task_id=parsed_args['cell_id'],
            wait_ms=parsed_args.get('yield_time_ms'),
            max_output_tokens=parsed_args.get('max_tokens'),
            script=True,
        ),
    )
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    raw = output.get('output')
    parsed_out = cells.parse_output(raw)
    if parsed_out is not None:
        cell_outcome = parsed_out['outcome']
        if cell_outcome == 'running':
            outcome, state = 'ok', 'running'
        elif cell_outcome == 'completed':
            outcome, state = 'ok', 'completed'
        elif cell_outcome == 'terminated':
            outcome, state = 'terminated', 'terminated'
        else:
            outcome, state = 'failed', 'failed'
        meta = {}
        for key in ('wall_time_ms', 'overhead', 'cell_id'):
            if key in parsed_out:
                meta[key] = parsed_out[key]
        result_native = ctx.opaque('codex.cell_output', meta) if meta else None
        tool_result = n.ToolResult(
            call_id=call_id,
            detail=n.TaskControlDetail(outcome=outcome, state=state),
            content=_read_parts(parsed_out['content'], ctx),
            native=result_native,
        )
        return n.ScriptAction(call=tool_call, result=tool_result)

    if isinstance(raw, list):
        return n.ScriptAction(call=tool_call, result=n.ToolResult(call_id=call_id,
                                                                  detail=n.TaskControlDetail(outcome='raw'),
                                                                  content=_read_parts(raw, ctx)))
    if isinstance(raw, str):
        content = (n.TextPart(text=raw),) if raw else ()
        if interruptions.parse(raw) is not None:
            detail = n.TaskControlDetail(outcome='raw')
        elif raw.startswith(('failed to parse function arguments: ', 'wait expects ', 'exec cell ')):
            detail = n.TaskControlDetail(outcome='error')
        else:
            detail = n.TaskControlDetail(outcome='raw')
        return n.ScriptAction(call=tool_call, result=n.ToolResult(call_id=call_id, detail=detail, content=content))
    return n.ScriptAction(call=tool_call, result=n.ToolResult(call_id=call_id,
                                                              detail=n.TaskControlDetail(outcome='raw')))


def read(call, output, item, *, ctx) -> n.ScriptAction | None:
    """Decode Codex shell, write_stdin, wait and standalone CommandExecution items."""
    if call is None:
        return _read_command_item(item, ctx=ctx)
    if not isinstance(call, dict):
        return None
    kind = call.get('type')
    if kind == 'local_shell_call':
        return _read_local_shell(call, output, item, ctx=ctx)
    if kind != 'function_call' or not _default_namespace(call):
        return None
    name = call.get('name')
    if name == 'exec_command':
        return _read_exec_command(call, output, item, ctx=ctx)
    if name in ('shell', 'shell_command'):
        return _read_legacy_shell_fn(call, output, item, ctx=ctx)
    if name == 'write_stdin':
        return _read_write_stdin(call, output, ctx=ctx)
    if name == 'wait':
        return _read_wait(call, output, ctx=ctx)
    return None


def _write_shell(call: n.ToolCall, result: n.ToolResult | None, *, ctx) -> tuple[Native, ...]:
    args = call.arguments
    assert isinstance(args, n.ShellArgs)
    arguments = {'cmd': args.command}
    if args.cwd is not None:
        arguments['workdir'] = args.cwd
    if args.shell is not None:
        arguments['shell'] = args.shell
    if args.login is not None:
        arguments['login'] = args.login
    if args.tty is not None:
        arguments['tty'] = args.tty
    if args.wait_ms_before_async is not None:
        arguments['yield_time_ms'] = args.wait_ms_before_async
    if args.timeout_ms is not None:
        arguments['timeout_ms'] = args.timeout_ms
    if args.max_output_tokens is not None:
        arguments['max_output_tokens'] = args.max_output_tokens
    if args.environment_id is not None:
        arguments['environment_id'] = args.environment_id
    if args.sandbox_mode is not None:
        if args.sandbox_mode in _CODEX_SANDBOX_MODES:
            arguments['sandbox_permissions'] = args.sandbox_mode
        else:
            ctx.lost.append(f'shell sandbox_mode ({args.sandbox_mode})')
    if args.justification is not None:
        arguments['justification'] = args.justification
    if args.prefix_rule is not None:
        arguments['prefix_rule'] = list(args.prefix_rule)
    if args.additional_permissions is not None:
        arguments['additional_permissions'] = dict(args.additional_permissions)

    if args.description is not None:
        ctx.lost.append('shell description')
    if args.background is True:
        ctx.lost.append('shell background flag')
    if args.daemon is True:
        ctx.lost.append('shell daemon flag')
    if args.notification_timeout_s is not None:
        ctx.lost.append('shell notification_timeout_s')

    native_call = calls.tool_call('exec_command', arguments, call.call_id)
    if result is None:
        return (Native(call=native_call),)

    display_meta = _native_json(call.native, 'codex.shell_display') or {}
    argv = display_meta.get('argv') if isinstance(display_meta.get('argv'), list) else args.command
    display_cwd = resolve_path(args.cwd, ctx.cwd) if args.cwd else ctx.cwd
    display_extras = {
        key: display_meta[key]
        for key in ('parsed_cmd', 'source', 'plugin_id', 'script_path')
        if key in display_meta and display_meta[key] is not None
    }

    text = plain_text(result.content, ctx, tool='shell')
    if result.detail is None:
        status = 'declined' if (result.interruption and result.interruption.kind == 'rejected') else 'failed'
        item = _safe_command_item(call.call_id, argv, cwd=display_cwd, status=status,
                                  output=text if result.content else None, **display_extras)
        return (Native(call=native_call, output=None, nested=None, item=item),)

    detail = result.detail
    assert isinstance(detail, n.ShellDetail)
    if detail.signal is not None:
        ctx.lost.append('shell signal')
    if detail.output_file_path is not None:
        ctx.lost.append('shell output_file_path')
    if detail.original_size_bytes is not None:
        ctx.lost.append('shell original_size_bytes')
    if detail.cwd_reset_to is not None:
        ctx.lost.append('shell cwd_reset_to')

    if detail.state == 'raw':
        return (Native(call=native_call, output=text, nested=text, item=None, wall_time_ms=detail.wall_time_ms),)
    if detail.state == 'error':
        item = _safe_command_item(call.call_id, argv, cwd=display_cwd, status='failed', output=text,
                                  exit_code=detail.exit_code, duration_ms=detail.wall_time_ms, **display_extras)
        return (Native(call=native_call, output=text, nested=text, item=item, wall_time_ms=detail.wall_time_ms),)

    seconds = _ms_to_seconds(detail.wall_time_ms)
    out_meta = _native_json(result.native, 'codex.shell_output') or {}
    legacy = bool(out_meta.get('legacy') and seconds is not None and detail.exit_code is not None
                  and detail.state != 'running' and detail.chunk_id is None and detail.original_token_count is None)
    if legacy:
        timed_out_ms = out_meta.get('timed_out_ms') if detail.exit_code == 124 else None
        in_script = bool(ctx.target and ctx.target.use_script(native_call))
        if detail.state == 'timed_out' and (timed_out_ms is None or in_script):
            ctx.lost.append('shell timed_out state')
        elif detail.state == 'killed':
            ctx.lost.append('shell killed state')
        exec_out = ExecOutput(
            text, seconds, exit_code=detail.exit_code, legacy=True,
            total_lines=out_meta.get('total_lines'), timed_out_ms=timed_out_ms,
        )
        rendered = render(exec_out)
        nested = _pty_nested(ExecOutput(text, seconds, exit_code=detail.exit_code))
    else:
        if detail.state == 'timed_out':
            ctx.lost.append('shell timed_out state')
        elif detail.state == 'killed':
            ctx.lost.append('shell killed state')
        session_id = detail.task_id if detail.state == 'running' else None
        exec_out = ExecOutput(
            text, seconds, exit_code=detail.exit_code, session_id=session_id,
            chunk_id=detail.chunk_id, original_token_count=detail.original_token_count,
        )
        rendered = render(exec_out)
        nested = _pty_nested(exec_out)

    if detail.state == 'running':
        status = 'in_progress'
    elif detail.state == 'completed' and (detail.exit_code is None or detail.exit_code == 0):
        status = 'completed'
    else:
        status = 'failed'
    item = _safe_command_item(
        call.call_id, argv, cwd=display_cwd, status=status, output=text, exit_code=detail.exit_code,
        duration_ms=detail.wall_time_ms, process_id=detail.task_id if detail.state == 'running' else None,
        **display_extras,
    )
    return (Native(call=native_call, output=rendered, nested=nested, item=item, wall_time_ms=detail.wall_time_ms),)


def _write_task_control(call: n.ToolCall, result: n.ToolResult | None, *, ctx) -> tuple[Native, ...] | None:
    args = call.arguments
    assert isinstance(args, n.TaskControlArgs)
    if args.action == 'list' or not args.task_id:
        return None

    if args.script:
        if (ctx.target and ctx.target.tool_mode == 'direct') or args.action not in ('poll', 'kill'):
            return None
        native_call = cells.wait_call(
            call.call_id, args.task_id, yield_time_ms=args.wait_ms,
            max_tokens=args.max_output_tokens, terminate=True if args.action == 'kill' else None,
        )
        if result is None or result.detail is None:
            return (Native(call=native_call),)
        detail = result.detail
        assert isinstance(detail, n.TaskControlDetail)
        if detail.outcome in ('raw', 'error'):
            if all(isinstance(part, n.TextPart) for part in result.content):
                raw_out = ''.join(part.text for part in result.content)
            else:
                raw_out = _write_parts(result.content, ctx)
            return (Native(call=native_call, output=raw_out),)
        out_meta = _native_json(result.native, 'codex.cell_output') or {}
        wall_time_ms = out_meta.get('wall_time_ms')
        overhead = out_meta.get('overhead')
        if detail.outcome == 'terminated':
            cell_outcome = 'terminated'
        elif detail.outcome == 'failed':
            cell_outcome = 'failed'
        elif detail.outcome == 'not_running':
            cell_outcome = 'terminated'
        elif (detail.state or '').lower() == 'running':
            cell_outcome = 'running'
        else:
            cell_outcome = 'completed'
        cell_id = (out_meta.get('cell_id') or args.task_id) if cell_outcome == 'running' else None
        blocks = _write_parts(result.content, ctx)
        out_body = cells.cell_output(
            call.call_id, blocks, wait=True, outcome=cell_outcome,
            wall_time_ms=wall_time_ms, cell_id=cell_id, overhead=overhead,
        )['output']
        return (Native(call=native_call, output=out_body, wall_time_ms=wall_time_ms),)

    if args.action not in ('poll', 'send_input', 'kill'):
        return None
    if args.action == 'kill' and not (
        args.task_id in ctx.shell_task_ids
        or _native_json(call.native, 'codex.write_stdin') is not None
        or (result is not None and _native_json(result.native, 'codex.shell_output') is not None)
    ):
        return None
    session_wire = _session_id_wire(args.task_id)
    arguments = {'session_id': session_wire}
    if args.action == 'send_input':
        arguments['chars'] = args.input or ''
    elif args.action == 'kill':
        arguments['chars'] = '\x03'
    if args.wait_ms is not None:
        arguments['yield_time_ms'] = args.wait_ms
    if args.max_output_tokens is not None:
        arguments['max_output_tokens'] = args.max_output_tokens
    native_call = calls.tool_call('write_stdin', arguments, call.call_id)
    if result is None or result.detail is None:
        return (Native(call=native_call),)

    detail = result.detail
    assert isinstance(detail, n.TaskControlDetail)
    text = plain_text(result.content, ctx, tool='task_control')
    if detail.outcome in ('raw', 'error'):
        return (Native(call=native_call, output=text, nested=text),)
    if detail.outcome == 'not_running':
        message = text or f'write_stdin failed: Unknown process id {session_wire}'
        return (Native(call=native_call, output=message, nested=message),)

    out_meta = _native_json(result.native, 'codex.shell_output') or {}
    wall_raw = out_meta.get('wall_time_seconds')
    wall_seconds = Decimal(wall_raw) if isinstance(wall_raw, str) else None
    running = (detail.state or '').lower() == 'running'
    session_id = (out_meta.get('session_id') or args.task_id) if running else None
    if session_id is None and detail.exit_code is None and wall_seconds is None:
        # A foreign acknowledgement may carry only an outcome or task
        # state. Keep it readable without inventing an exit code or runtime.
        if detail.state or not text:
            status = json.dumps(n.to_data(detail), ensure_ascii=False, separators=(',', ':'))
            text = text + '\n' + status if text else status
    exec_out = ExecOutput(
        text, wall_seconds, exit_code=detail.exit_code, session_id=session_id,
        chunk_id=out_meta.get('chunk_id'), original_token_count=out_meta.get('original_token_count'),
    )
    rendered = render(exec_out)
    nested = _pty_nested(exec_out)
    wall_ms = _seconds_to_ms(wall_seconds) if wall_seconds is not None else None
    return (Native(call=native_call, output=rendered, nested=nested, wall_time_ms=wall_ms),)


def write(call: n.ToolCall, result: n.ToolResult | None, *, ctx) -> tuple[Native, ...] | None:
    """Write normalized shell and task_control calls into Codex native payloads."""
    if call.tool == 'shell':
        return _write_shell(call, result, ctx=ctx)
    if call.tool == 'task_control':
        return _write_task_control(call, result, ctx=ctx)
    return None
