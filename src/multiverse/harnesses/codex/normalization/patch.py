"""The apply_patch text grammar and its direct result, without accessing files."""
from dataclasses import dataclass
from decimal import Decimal
import json
import re

from multiverse import normalized_transcript as n

from . import calls, display, interruptions, shell
from .context import Native


_BEGIN = '*** Begin Patch'
_END = '*** End Patch'
_ENVIRONMENT = '*** Environment ID:'
_FILE = re.compile(r'\*\*\* (Add|Update|Delete) File: (.+)')
_MOVE = '*** Move to: '
_EOF = '*** End of File'


@dataclass(frozen=True)
class UpdateChunk:
    """One @@ block, retaining the order and prefixes of the diff lines."""
    lines: tuple[str, ...]
    header: str | None = '@@'
    at_eof: bool = False

    @property
    def additions_only(self):
        return all(line.startswith('+') for line in self.lines)

    def old_text(self):
        return ''.join(line[1:] + '\n' for line in self.lines if not line.startswith('+'))

    def new_text(self):
        return ''.join(line[1:] + '\n' for line in self.lines if not line.startswith('-'))


@dataclass(frozen=True)
class FileHunk:
    action: str  # Add, Delete or Update
    path: str
    contents: str = ''
    move_to: str | None = None
    chunks: tuple[UpdateChunk, ...] = ()


@dataclass(frozen=True)
class Patch:
    files: tuple[FileHunk, ...]
    environment_id: str | None = None
    trailing_lf: bool = False


def _chunks(lines):
    # The first @@ is optional. An unprefixed blank line is context, except
    # after an EOF marker, where only whitespace or another @@ is allowed.
    chunks = []
    index = 0
    while index < len(lines):
        header = lines[index].rstrip()
        if header == '@@' or header.startswith('@@ '):
            index += 1
        elif chunks:
            return None
        else:
            header = None
        start = index
        while index < len(lines) and (not lines[index] or lines[index][0] in ' +-'):
            index += 1
        if index == start:
            return None
        at_eof = index < len(lines) and lines[index].rstrip() == _EOF
        chunks.append(UpdateChunk(tuple(lines[start:index]), header, at_eof))
        if at_eof:
            index += 1
            while index < len(lines) and not lines[index].strip():
                index += 1
    return tuple(chunks)


def parse(text: str) -> Patch | None:
    """Read a freeform patch. Keep the caller's raw patch on syntax failure."""
    # Rust str::lines splits LF and CRLF only. A Unicode line separator or a
    # lone CR inside file content must survive.
    lines = text.strip().replace('\r\n', '\n').split('\n')
    if len(lines) >= 4 and lines[0] in ('<<EOF', "<<'EOF'", '<<"EOF"') and lines[-1].endswith('EOF'):
        lines = lines[1:-1]
    if lines[0].strip() != _BEGIN or lines[-1].strip() != _END:
        return None
    end = len(lines) - 1
    index = 1
    environment = None
    if lines[index].strip().startswith(_ENVIRONMENT):
        environment = lines[index].strip().removeprefix(_ENVIRONMENT).strip()
        if not environment:
            return None
        index += 1

    files = []
    while index < end:
        marker = _FILE.fullmatch(lines[index].strip())
        if not marker:
            return None
        action, path = marker.groups()
        index += 1
        start = index
        # An indented marker in an Update is an ordinary context line.
        while index < end:
            candidate = lines[index].rstrip() if action == 'Update' else lines[index].strip()
            if _FILE.fullmatch(candidate):
                break
            index += 1
        body = lines[start:index]
        if action == 'Update':
            move_to = None
            if body and body[0].rstrip().startswith(_MOVE):
                move_to = body.pop(0).rstrip().removeprefix(_MOVE)
            chunks = _chunks(body)
            if not chunks:
                return None
            files.append(FileHunk(action, path, move_to=move_to, chunks=chunks))
        elif action == 'Add':
            if any(not line.startswith('+') for line in body):
                return None
            files.append(FileHunk(action, path, contents=''.join(line[1:] + '\n' for line in body)))
        elif body:
            return None
        else:
            files.append(FileHunk(action, path))
    return Patch(tuple(files), environment, text.endswith('\n'))


def render(patch: Patch) -> str:
    """Emit one native patch, refusing inputs the grammar would silently change."""
    lines = [_BEGIN]
    if patch.environment_id is not None:
        lines.append(f'{_ENVIRONMENT} {patch.environment_id}')
    for file in patch.files:
        lines.append(f'*** {file.action} File: {file.path}')
        if file.action == 'Add':
            # Every emitted + line, including an empty one, contributes one LF.
            if file.contents and not file.contents.endswith('\n'):
                raise ValueError('Adding content without a final newline requires a shell write')
            lines.extend('+' + line for line in file.contents.split('\n')[:-1])
        if file.move_to is not None:
            lines.append(_MOVE + file.move_to)
        for chunk in file.chunks:
            if chunk.header is not None:
                lines.append(chunk.header)
            lines.extend(chunk.lines)
            if chunk.at_eof:
                lines.append(_EOF)
    lines.append(_END)
    text = '\n'.join(lines) + ('\n' if patch.trailing_lf else '')
    # A path containing a newline could introduce a second file operation.
    # Also catch edits the parser would merge or silently change.
    if parse(text) != patch:
        raise ValueError('Codex cannot represent this change as an apply_patch input')
    return text


def _summary(patch):
    # apply-patch/src/lib.rs::print_summary groups by action, retaining the
    # original file order within each group. Moves print the destination.
    lines = ['Success. Updated the following files:']
    for action, prefix in (('Add', 'A'), ('Update', 'M'), ('Delete', 'D')):
        lines.extend(f'{prefix} {file.move_to or file.path}' for file in patch.files if file.action == action)
    return '\n'.join(lines) + '\n'


def success(patch: Patch, wall_time_seconds: Decimal) -> str:
    return shell.render(shell.ExecOutput(_summary(patch), wall_time_seconds, exit_code=0, legacy=True))


def parse_success(text: str, patch: Patch) -> Decimal | None:
    """Only consume a clean success. A partial or mismatched summary is evidence."""
    result = shell.parse(text)
    if (result is None or not result.legacy or result.exit_code != 0
            or result.total_lines is not None or result.timed_out_ms is not None):
        return None
    if result.output.removesuffix('\n') == _summary(patch).removesuffix('\n'):
        return result.wall_time_seconds
    return None


def is_error(text: str) -> bool:
    """Verification can fail before there is an exit code or a file change."""
    if text.startswith(('apply_patch verification failed: ', 'failed to parse apply_patch: ',
                        'failed to prepare patch permissions: ', 'failed to check patch permissions: ',
                        'execution error: ')):
        return True
    result = shell.parse(text)
    return result is not None and result.legacy and result.exit_code != 0


_UNIFIED_HUNK = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: (.*))?$')


def _seconds_to_ms(seconds: Decimal) -> int | float:
    ms = seconds * Decimal(1000)
    whole = int(ms)
    return whole if ms == whole else float(ms)


def _native_patch_meta(payload):
    if payload is not None and payload.harness == 'codex' and payload.format == 'codex.patch':
        try:
            value = payload.to_json()
        except (ValueError, UnicodeDecodeError):
            return None
        if isinstance(value, dict):
            return value
    return None


def parse_unified_diff(diff_text: str) -> tuple[tuple[n.DiffHunk, ...], tuple[n.PatchHunk, ...], int, int]:
    """Parse standard unified diff or Codex progress hunks without inventing line numbers."""
    raw_lines = diff_text.replace('\r\n', '\n').split('\n')
    if raw_lines and raw_lines[-1] == '':
        raw_lines.pop()
    diff_hunks: list[n.DiffHunk] = []
    patch_hunks: list[n.PatchHunk] = []
    additions = 0
    deletions = 0
    index = 0
    while index < len(raw_lines):
        line = raw_lines[index]
        if line.startswith(('--- ', '+++ ')):
            index += 1
            continue
        match = _UNIFIED_HUNK.fullmatch(line)
        if match:
            old_start = int(match[1])
            old_lines = int(match[2]) if match[2] is not None else 1
            new_start = int(match[3])
            new_lines = int(match[4]) if match[4] is not None else 1
            context_hint = match[5] or None
            index += 1
            body: list[str] = []
            while index < len(raw_lines):
                cur = raw_lines[index]
                if cur.startswith('@@') or cur.startswith(('--- ', '+++ ')):
                    break
                if cur.startswith('\\ No newline'):
                    index += 1
                    continue
                if cur.startswith((' ', '-', '+')):
                    body.append(cur)
                    if cur.startswith('+'):
                        additions += 1
                    elif cur.startswith('-'):
                        deletions += 1
                elif cur == '':
                    body.append(' ')
                else:
                    break
                index += 1
            if body:
                lines_tuple = tuple(body)
                diff_hunks.append(n.DiffHunk(
                    old_start=old_start, old_lines=old_lines,
                    new_start=new_start, new_lines=new_lines, lines=lines_tuple,
                ))
                patch_hunks.append(n.PatchHunk(lines=lines_tuple, context_hint=context_hint))
            continue

        if line == '@@' or line.startswith('@@ '):
            context_hint = line[3:] if line.startswith('@@ ') else None
            index += 1
            body = []
            at_eof = False
            while index < len(raw_lines):
                cur = raw_lines[index]
                if cur == _EOF:
                    at_eof = True
                    index += 1
                    break
                if cur == '@@' or cur.startswith('@@ '):
                    break
                if cur.startswith((' ', '-', '+')):
                    body.append(cur)
                    if cur.startswith('+'):
                        additions += 1
                    elif cur.startswith('-'):
                        deletions += 1
                elif cur == '':
                    body.append(' ')
                else:
                    break
                index += 1
            if body:
                patch_hunks.append(n.PatchHunk(
                    lines=tuple(body), context_hint=context_hint, at_eof=True if at_eof else None,
                ))
            continue
        index += 1
    return tuple(diff_hunks), tuple(patch_hunks), additions, deletions


def format_diff_hunks(hunks: tuple[n.DiffHunk, ...]) -> str:
    """Render normalized whole-line DiffHunks into unified diff text for FileChange display."""
    lines = []
    for hunk in hunks:
        old_range = f'{hunk.old_start}' if hunk.old_lines == 1 else f'{hunk.old_start},{hunk.old_lines}'
        new_range = f'{hunk.new_start}' if hunk.new_lines == 1 else f'{hunk.new_start},{hunk.new_lines}'
        lines.append(f'@@ -{old_range} +{new_range} @@')
        lines.extend(hunk.lines)
    return '\n'.join(lines) + ('\n' if lines else '')


def format_chunks_diff(chunks: tuple[UpdateChunk, ...]) -> str:
    """Render UpdateChunks into progress diff text when unified DiffHunks are unavailable."""
    lines = []
    for chunk in chunks:
        lines.append(chunk.header if chunk.header is not None else '@@')
        lines.extend(chunk.lines)
        if chunk.at_eof:
            lines.append(_EOF)
    return '\n'.join(lines) + ('\n' if lines else '')


def _lookup_path(mapping, path: str, cwd: str | None):
    if not mapping:
        return None
    if path in mapping:
        return mapping[path]
    plain = shell.uri_to_path(path)
    if plain in mapping:
        return mapping[plain]
    resolved = shell.resolve_path(plain, cwd) if cwd else None
    if resolved is not None and resolved in mapping:
        return mapping[resolved]
    for key, value in mapping.items():
        if isinstance(key, str):
            key_plain = shell.uri_to_path(key)
            if key_plain == plain or (resolved is not None and key_plain == resolved):
                return value
    return None


def display_changes(parsed: Patch, *, diff_hunks_by_path=None, deleted_contents=None, cwd: str | None = None) -> dict:
    """Build the native FileChange.changes map for display.file_change."""
    diff_hunks_by_path = diff_hunks_by_path or {}
    deleted_contents = deleted_contents or {}
    changes = {}
    for file in parsed.files:
        if file.action == 'Add':
            changes[file.path] = {'type': 'add', 'content': file.contents}
        elif file.action == 'Delete':
            content = _lookup_path(deleted_contents, file.path, cwd)
            changes[file.path] = {'type': 'delete', 'content': content if isinstance(content, str) else ''}
        elif file.action == 'Update':
            hunks = _lookup_path(diff_hunks_by_path, file.path, cwd)
            diff_text = format_diff_hunks(hunks) if hunks else format_chunks_diff(file.chunks)
            changes[file.path] = {'type': 'update', 'unified_diff': diff_text, 'move_path': file.move_to}
    return changes


def build_patch_native(call_id: str, patch_text: str, parsed_patch: Patch | None,
                       result: n.ToolResult | None, *, ctx, diff_hunks_by_path=None,
                       deleted_contents=None, tool: str = 'patch_files') -> Native:
    """Build a native apply_patch call, output, JS {} nested result and FileChange display item."""
    native_call = calls.tool_call('apply_patch', patch_text, call_id, freeform=True)
    if result is None:
        return Native(call=native_call)

    changes = (display_changes(parsed_patch, diff_hunks_by_path=diff_hunks_by_path,
                               deleted_contents=deleted_contents, cwd=ctx.cwd)
               if parsed_patch is not None else {})
    if result.detail is None:
        status = 'declined' if (result.interruption and result.interruption.kind == 'rejected') else 'failed'
        item = display.file_change(call_id, changes, status=status) if changes else None
        return Native(call=native_call, output=None, nested=None, item=item)

    detail = result.detail
    outcome = getattr(detail, 'outcome', None)
    wall_time_ms = getattr(detail, 'wall_time_ms', None)
    if outcome in ('applied', 'created', 'updated', 'appended', 'staged'):
        wall_seconds = Decimal(str(wall_time_ms)) / Decimal(1000) if wall_time_ms is not None else Decimal('0')
        if parsed_patch is not None:
            out_text = success(parsed_patch, wall_seconds)
            item = display.file_change(call_id, changes, status='completed',
                                       stdout=_summary(parsed_patch)) if changes else None
        else:
            out_text = shell.plain_text(result.content, ctx, tool=tool)
            item = None
        return Native(call=native_call, output=out_text, nested={}, item=item, wall_time_ms=wall_time_ms)

    text = shell.plain_text(result.content, ctx, tool=tool)
    if outcome == 'error':
        item = display.file_change(call_id, changes, status='failed', stderr=text) if changes else None
        return Native(call=native_call, output=text, nested=text, item=item, wall_time_ms=wall_time_ms)
    return Native(call=native_call, output=text, nested=text, item=None, wall_time_ms=wall_time_ms)


def _chunk_context_hint(chunk: UpdateChunk) -> str | None:
    if chunk.header and chunk.header.startswith('@@ '):
        return chunk.header[3:]
    return None


def _is_pure_append(file: FileHunk) -> bool:
    return (file.action == 'Update' and file.move_to is None and bool(file.chunks)
            and all(chunk.additions_only and chunk.header in (None, '@@') for chunk in file.chunks))


def _operations_from_patch(parsed: Patch) -> tuple[n.PatchOperation, ...]:
    ops: list[n.PatchOperation] = []
    for file in parsed.files:
        if file.action == 'Add':
            ops.append(n.PatchAdd(path=file.path, content=file.contents))
        elif file.action == 'Delete':
            ops.append(n.PatchDelete(path=file.path))
        else:
            hunks = tuple(
                n.PatchHunk(
                    lines=chunk.lines,
                    context_hint=_chunk_context_hint(chunk),
                    at_eof=True if chunk.at_eof else None,
                )
                for chunk in file.chunks
            )
            ops.append(n.PatchUpdate(path=file.path, move_to=file.move_to, hunks=hunks))
    return tuple(ops)


def _patch_from_operations(operations: tuple[n.PatchOperation, ...], environment_id: str | None) -> Patch:
    files: list[FileHunk] = []
    for op in operations:
        if isinstance(op, n.PatchAdd):
            files.append(FileHunk('Add', op.path, contents=op.content))
        elif isinstance(op, n.PatchDelete):
            files.append(FileHunk('Delete', op.path))
        elif isinstance(op, n.PatchUpdate):
            chunks = tuple(
                UpdateChunk(
                    lines=hunk.lines,
                    header=f'@@ {hunk.context_hint}' if hunk.context_hint else '@@',
                    at_eof=bool(hunk.at_eof),
                )
                for hunk in op.hunks
            )
            files.append(FileHunk('Update', op.path, move_to=op.move_to, chunks=chunks))
    return Patch(tuple(files), environment_id=environment_id)


def _extract_raw_patch(call) -> tuple[str, str] | None:
    if call.get('namespace') not in (None, '', 'functions') or call.get('name') != 'apply_patch':
        return None
    call_id = call.get('call_id')
    if not isinstance(call_id, str) or not call_id:
        return None
    kind = call.get('type')
    if kind == 'custom_tool_call':
        raw = call.get('input')
        return (call_id, raw) if isinstance(raw, str) else None
    if kind == 'function_call':
        raw_args = call.get('arguments')
        if not isinstance(raw_args, str):
            return None
        try:
            args = json.loads(raw_args)
        except (ValueError, RecursionError):
            return None
        if isinstance(args, dict) and isinstance(args.get('input'), str):
            return call_id, args['input']
    return None


def _item_display_info(item):
    deleted = {}
    diffs = {}
    if not isinstance(item, dict) or item.get('type') != 'FileChange':
        return deleted, diffs
    changes = item.get('changes')
    if not isinstance(changes, dict):
        return deleted, diffs
    for path, change in changes.items():
        if not isinstance(path, str) or not isinstance(change, dict):
            continue
        kind = change.get('type')
        if kind == 'delete' and isinstance(change.get('content'), str):
            deleted[path] = change['content']
        elif kind == 'update' and isinstance(change.get('unified_diff'), str):
            diffs[path] = change['unified_diff']
    return deleted, diffs


def _read_file_change_item(item, *, ctx) -> n.ScriptAction | None:
    if not isinstance(item, dict) or item.get('type') != 'FileChange':
        return None
    call_id = item.get('id')
    changes = item.get('changes')
    if not isinstance(call_id, str) or not call_id or not isinstance(changes, dict) or not changes:
        return None
    ops: list[n.PatchOperation] = []
    deleted = {}
    for path, change in changes.items():
        if not isinstance(path, str) or not isinstance(change, dict):
            return None
        kind = change.get('type')
        if kind == 'add' and isinstance(change.get('content'), str):
            ops.append(n.PatchAdd(path=path, content=change['content']))
        elif kind == 'delete':
            if isinstance(change.get('content'), str):
                deleted[path] = change['content']
            ops.append(n.PatchDelete(path=path))
        elif kind == 'update' and isinstance(change.get('unified_diff'), str):
            _, patch_hunks, _, _ = parse_unified_diff(change['unified_diff'])
            move = change.get('move_path')
            move_to = move if isinstance(move, str) and move else None
            ops.append(n.PatchUpdate(path=path, move_to=move_to, hunks=patch_hunks))
        else:
            return None
    call_native = ctx.opaque('codex.patch', {'deleted': deleted}) if deleted else None
    tool_call = n.ToolCall(call_id=call_id, arguments=n.PatchFilesArgs(operations=tuple(ops)), native=call_native)

    status = item.get('status')
    stdout = item.get('stdout') if isinstance(item.get('stdout'), str) else ''
    stderr = item.get('stderr') if isinstance(item.get('stderr'), str) else ''
    if status == 'declined':
        tool_result = n.ToolResult(call_id=call_id, tool='patch_files', detail=None,
                                   interruption=n.Interruption(kind='rejected', by='user'))
    elif status == 'completed' or (status is None and not stderr):
        tool_result = n.ToolResult(call_id=call_id, detail=n.PatchFilesDetail(outcome='applied'), content=())
    elif status == 'failed':
        err = stderr or stdout
        tool_result = n.ToolResult(call_id=call_id, detail=n.PatchFilesDetail(outcome='error'),
                                   content=(n.TextPart(text=err),) if err else ())
    else:
        raw_text = stderr or stdout
        tool_result = n.ToolResult(call_id=call_id, detail=n.PatchFilesDetail(outcome='raw'),
                                   content=(n.TextPart(text=raw_text),) if raw_text else ())
    return n.ScriptAction(call=tool_call, result=tool_result)


def _read_patch_result(call_id: str, output, parsed: Patch | None, *, detail_cls, success_outcome: str,
                       extra_success_fields=None) -> n.ToolResult | None:
    if output is None:
        return None
    raw = output.get('output')
    if not isinstance(raw, str):
        return n.ToolResult(call_id=call_id, detail=detail_cls(outcome='raw'), content=())
    if parsed is not None:
        wall_sec = parse_success(raw, parsed)
        if wall_sec is not None:
            fields = {'outcome': success_outcome, 'wall_time_ms': _seconds_to_ms(wall_sec)}
            if extra_success_fields:
                fields.update(extra_success_fields)
            return n.ToolResult(call_id=call_id, detail=detail_cls(**fields), content=())
    content = (n.TextPart(text=raw),) if raw else ()
    if interruptions.parse(raw) is not None:
        return n.ToolResult(call_id=call_id, detail=detail_cls(outcome='raw'), content=content)
    if is_error(raw):
        return n.ToolResult(call_id=call_id, detail=detail_cls(outcome='error'), content=content)
    return n.ToolResult(call_id=call_id, detail=detail_cls(outcome='raw'), content=content)


def read(call, output, item, *, ctx) -> n.ScriptAction | None:
    """Decode Codex apply_patch calls and standalone FileChange display items."""
    if call is None:
        return _read_file_change_item(item, ctx=ctx)
    if not isinstance(call, dict):
        return None
    extracted = _extract_raw_patch(call)
    if extracted is None:
        return None
    call_id, raw_patch = extracted
    parsed = parse(raw_patch)
    deleted, diffs = _item_display_info(item)
    meta = {'text': raw_patch}
    if deleted:
        meta['deleted'] = deleted
    call_native = ctx.opaque('codex.patch', meta)

    if parsed is None:
        tool_call = n.ToolCall(call_id=call_id, arguments=n.PatchFilesArgs(operations=(), raw_patch=raw_patch),
                               native=call_native)
        tool_result = _read_patch_result(call_id, output, None, detail_cls=n.PatchFilesDetail,
                                         success_outcome='applied')
        return n.ScriptAction(call=tool_call, result=tool_result)

    if len(parsed.files) == 1:
        single = parsed.files[0]
        if single.action == 'Add':
            tool_call = n.ToolCall(
                call_id=call_id,
                arguments=n.WriteFileArgs(path=single.path, content=single.contents,
                                          environment_id=parsed.environment_id),
                native=call_native,
            )
            tool_result = _read_patch_result(call_id, output, parsed, detail_cls=n.WriteFileDetail,
                                             success_outcome='created')
            return n.ScriptAction(call=tool_call, result=tool_result)

        if _is_pure_append(single):
            appended = ''.join(chunk.new_text() for chunk in single.chunks)
            tool_call = n.ToolCall(
                call_id=call_id,
                arguments=n.WriteFileArgs(path=single.path, content=appended, append=True,
                                          environment_id=parsed.environment_id),
                native=call_native,
            )
            tool_result = _read_patch_result(call_id, output, parsed, detail_cls=n.WriteFileDetail,
                                             success_outcome='appended')
            return n.ScriptAction(call=tool_call, result=tool_result)

        if single.action == 'Update' and single.move_to is None:
            edits = tuple(
                n.TextEdit(
                    old_string=chunk.old_text(),
                    new_string=chunk.new_text(),
                    context_hint=_chunk_context_hint(chunk),
                    at_eof=True if chunk.at_eof else None,
                )
                for chunk in single.chunks
            )
            extra = None
            diff_text = _lookup_path(diffs, single.path, ctx.cwd)
            if isinstance(diff_text, str):
                diff_hunks, _, adds, dels = parse_unified_diff(diff_text)
                if diff_hunks:
                    extra = {'diff_hunks': diff_hunks, 'additions': adds, 'deletions': dels}
            tool_call = n.ToolCall(
                call_id=call_id,
                arguments=n.EditFileArgs(path=single.path, edits=edits, environment_id=parsed.environment_id),
                native=call_native,
            )
            tool_result = _read_patch_result(call_id, output, parsed, detail_cls=n.EditFileDetail,
                                             success_outcome='updated', extra_success_fields=extra)
            return n.ScriptAction(call=tool_call, result=tool_result)

    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.PatchFilesArgs(operations=_operations_from_patch(parsed), environment_id=parsed.environment_id),
        native=call_native,
    )
    tool_result = _read_patch_result(call_id, output, parsed, detail_cls=n.PatchFilesDetail,
                                     success_outcome='applied')
    return n.ScriptAction(call=tool_call, result=tool_result)


def write(call: n.ToolCall, result: n.ToolResult | None, *, ctx) -> tuple[Native, ...] | None:
    """Write normalized patch_files calls into Codex apply_patch payloads."""
    if call.tool != 'patch_files':
        return None
    args = call.arguments
    assert isinstance(args, n.PatchFilesArgs)
    meta = _native_patch_meta(call.native) or {}
    deleted = meta.get('deleted') if isinstance(meta.get('deleted'), dict) else None

    if args.raw_patch is not None:
        patch_text = args.raw_patch
        parsed_patch = parse(patch_text)
        return (build_patch_native(call.call_id, patch_text, parsed_patch, result, ctx=ctx,
                                   deleted_contents=deleted, tool='patch_files'),)

    if not args.operations:
        return None

    native_text = meta.get('text')
    if isinstance(native_text, str):
        native_parsed = parse(native_text)
        if (native_parsed is not None and native_parsed.environment_id == args.environment_id
                and _operations_from_patch(native_parsed) == args.operations):
            return (build_patch_native(call.call_id, native_text, native_parsed, result, ctx=ctx,
                                       deleted_contents=deleted, tool='patch_files'),)

    parsed_patch = _patch_from_operations(args.operations, args.environment_id)
    try:
        patch_text = render(parsed_patch)
    except ValueError:
        return None
    return (build_patch_native(call.call_id, patch_text, parsed_patch, result, ctx=ctx,
                               deleted_contents=deleted, tool='patch_files'),)
