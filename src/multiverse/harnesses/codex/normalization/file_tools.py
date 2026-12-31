"""Codex view_image, ImageView display and file/skill normalization bridges."""
from dataclasses import replace
import difflib
import json
from pathlib import PureWindowsPath
import re
import shlex

from multiverse import normalized_transcript as n

from . import calls, display, interruptions, media, patch, shell
from .context import Native


_IMAGE_EXTENSIONS = frozenset((
    '.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp', '.tif', '.tiff', '.heic', '.heif', '.avif', '.svg',
))
_WINDOWS_DRIVE = re.compile(r'^[a-zA-Z]:\\')
_VIEW_IMAGE_ERROR_PREFIXES = (
    'view_image is not allowed because you do not support image inputs',
    'unable to process image: invalid or unsupported image data',
    'view_image handler received unsupported payload',
    'view_image.detail only supports ',
    'unable to resolve image path ',
    'unable to locate image at ',
    'unable to read image at ',
    'failed to parse function arguments: ',
)


def _json_object(raw):
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _is_view_image_error(text: str) -> bool:
    if text.startswith(_VIEW_IMAGE_ERROR_PREFIXES):
        return True
    return text.startswith('image path `') and text.endswith('` is not a file')


def _has_image_extension(path: str) -> bool:
    lower = path.lower()
    dot = lower.rfind('.')
    return dot != -1 and lower[dot:] in _IMAGE_EXTENSIONS


def _safe_image_view_item(call_id: str, path: str, cwd: str):
    try:
        return display.image_view(call_id, shell.resolve_path(path, cwd))
    except ValueError:
        return None


def _read_image_view_item(item) -> n.ScriptAction | None:
    if not isinstance(item, dict) or item.get('type') != 'ImageView':
        return None
    call_id = item.get('id')
    raw_path = item.get('path')
    if not isinstance(call_id, str) or not call_id or not isinstance(raw_path, str) or not raw_path:
        return None
    path = shell.uri_to_path(raw_path)
    tool_call = n.ToolCall(call_id=call_id, arguments=n.ReadFileArgs(path=path))
    tool_result = n.ToolResult(call_id=call_id, detail=n.ReadFileDetail(outcome='ok'), content=())
    return n.ScriptAction(call=tool_call, result=tool_result)


def _classify_view_image_text(call_id: str, text: str) -> n.ToolResult:
    content = (n.TextPart(text=text),) if text else ()
    if interruptions.parse(text) is not None:
        return n.ToolResult(call_id=call_id, detail=n.ReadFileDetail(outcome='raw'), content=content)
    if _is_view_image_error(text):
        return n.ToolResult(call_id=call_id, detail=n.ReadFileDetail(outcome='error'), content=content)
    return n.ToolResult(call_id=call_id, detail=n.ReadFileDetail(outcome='raw'), content=content)


def _read_view_image(call, output, *, ctx) -> n.ScriptAction | None:
    if call.get('type') != 'function_call' or call.get('namespace') not in (None, '', 'functions'):
        return None
    if call.get('name') != 'view_image':
        return None
    call_id = call.get('call_id')
    args = _json_object(call.get('arguments'))
    if not isinstance(call_id, str) or not call_id or args is None or not isinstance(args.get('path'), str):
        return None
    path = args['path']
    detail_arg = args['detail'] if isinstance(args.get('detail'), str) else None
    env_id = args['environment_id'] if isinstance(args.get('environment_id'), str) else None
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.ReadFileArgs(path=path, image_detail=detail_arg, environment_id=env_id),
    )
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)

    raw = output.get('output')
    if isinstance(raw, list):
        parts = media.read_parts(raw, ctx=ctx)
        if len(parts) == 1 and isinstance(parts[0], n.ImagePart) and parts[0].path is None:
            parts = (replace(parts[0], path=path),)
        if any(isinstance(part, n.ImagePart) for part in parts):
            tool_result = n.ToolResult(call_id=call_id, detail=n.ReadFileDetail(outcome='ok'), content=parts)
        elif len(parts) == 1 and isinstance(parts[0], n.TextPart):
            tool_result = _classify_view_image_text(call_id, parts[0].text)
        else:
            tool_result = n.ToolResult(call_id=call_id, detail=n.ReadFileDetail(outcome='raw'), content=parts)
        return n.ScriptAction(call=tool_call, result=tool_result)

    if isinstance(raw, str):
        return n.ScriptAction(call=tool_call, result=_classify_view_image_text(call_id, raw))
    return n.ScriptAction(call=tool_call, result=n.ToolResult(call_id=call_id, detail=n.ReadFileDetail(outcome='raw')))


def read(call, output, item, *, ctx) -> n.ScriptAction | None:
    """Decode Codex view_image calls and standalone ImageView display items."""
    if call is None:
        return _read_image_view_item(item)
    if not isinstance(call, dict):
        return None
    return _read_view_image(call, output, ctx=ctx)


def _number_lines(text: str, start_line: int) -> str:
    if not text:
        return ''
    return ''.join(f'{start_line + idx:6d}\t{line}' for idx, line in enumerate(text.splitlines(keepends=True)))


def _unchanged_text(path: str, result: n.ToolResult, ctx) -> str:
    text = shell.plain_text(result.content, ctx, tool='read_file')
    return text if text else f'File {path} is unchanged since it was last read.'


def _write_raw_pdf(call: n.ToolCall, result: n.ToolResult | None, pdf_part: n.FilePart | None, *, ctx) -> tuple[Native, ...]:
    args = call.arguments
    assert isinstance(args, n.ReadFileArgs)
    foreign_args = {'path': args.path}
    for field in ('start_line', 'end_line', 'byte_offset', 'pages', 'allow_large', 'image_detail', 'environment_id'):
        value = getattr(args, field)
        if value is not None:
            foreign_args[field] = value
    pdf_path = pdf_part.path if (pdf_part is not None and pdf_part.path) else args.path
    ctx.lost.append(f'read_file raw PDF ({pdf_path})')
    native_call = calls.tool_call('read_file', foreign_args, call.call_id)
    if result is None:
        return (Native(call=native_call, direct=True),)
    if result.detail is None:
        return (Native(call=native_call, output=None, nested=None, item=None, direct=True),)
    detail = result.detail
    assert isinstance(detail, n.ReadFileDetail)
    if detail.outcome == 'unchanged':
        note = _unchanged_text(pdf_path, result, ctx)
        return (Native(call=native_call, output=note, nested=note, item=None, direct=True),)
    if detail.outcome in ('error', 'raw'):
        text = shell.plain_text(result.content, ctx, tool='read_file')
        return (Native(call=native_call, output=text, nested=text, item=None, direct=True),)
    size = None
    if pdf_part is not None and pdf_part.size_bytes is not None:
        size = pdf_part.size_bytes
    elif pdf_part is not None and pdf_part.data is not None:
        size = len(pdf_part.data)
    elif detail.total_bytes is not None:
        size = detail.total_bytes
    size_suffix = f', {size} bytes' if size is not None else ''
    if pdf_part is not None and pdf_part.missing:
        note = f'[file unavailable] ({pdf_path}{size_suffix})'
    else:
        note = f'[unsupported file type: application/pdf] ({pdf_path}{size_suffix})'
    extras = [part.text for part in result.content if isinstance(part, n.TextPart) and part.text]
    output_text = '\n'.join([note, *extras]) if extras else note
    return (Native(call=native_call, output=output_text, nested=output_text, item=None, direct=True),)


def _write_read_file(call: n.ToolCall, result: n.ToolResult | None, *, ctx) -> tuple[Native, ...] | None:
    args = call.arguments
    assert isinstance(args, n.ReadFileArgs)

    if args.pages is not None:
        return None

    content = result.content if result is not None else ()
    file_parts = [part for part in content if isinstance(part, n.FilePart)]
    has_image_part = any(isinstance(part, n.ImagePart) for part in content)
    has_text_part = any(isinstance(part, n.TextPart) for part in content)
    is_pdf_path = args.path.lower().endswith('.pdf')
    # A single view_image cannot carry a PDF page set or its accompanying text.
    if has_image_part and (is_pdf_path or len(content) != 1):
        return None

    pdf_part = next(
        (part for part in file_parts
         if part.mime_type == 'application/pdf'
         or (part.mime_type is None and (part.path or args.path).lower().endswith('.pdf'))),
        None,
    )
    is_error_or_raw = (result is not None and isinstance(result.detail, n.ReadFileDetail)
                       and result.detail.outcome in ('error', 'raw'))
    if pdf_part is not None:
        return _write_raw_pdf(call, result, pdf_part, ctx=ctx)
    if file_parts or any(not isinstance(part, (n.TextPart, n.ImagePart)) for part in content):
        return None
    if (is_pdf_path and (not has_text_part or is_error_or_raw) and not has_image_part
            and args.start_line is None and args.end_line is None and args.byte_offset is None):
        return _write_raw_pdf(call, result, None, ctx=ctx)

    is_image = (
        args.image_detail is not None
        or has_image_part
        or (args.start_line is None and args.end_line is None and args.byte_offset is None
            and (not has_text_part or is_error_or_raw) and _has_image_extension(args.path))
    )
    if is_image:
        arguments = {'path': args.path}
        if args.image_detail is not None:
            arguments['detail'] = args.image_detail
        if args.environment_id is not None:
            arguments['environment_id'] = args.environment_id
        if args.allow_large is not None:
            ctx.lost.append('read_file allow_large')
        native_call = calls.tool_call('view_image', arguments, call.call_id)
        if result is None:
            return (Native(call=native_call),)
        if result.detail is None:
            return (Native(call=native_call, output=None, nested=None, item=None),)
        detail = result.detail
        assert isinstance(detail, n.ReadFileDetail)
        if detail.outcome == 'unchanged':
            note = _unchanged_text(args.path, result, ctx)
            item = _safe_image_view_item(call.call_id, args.path, ctx.cwd)
            return (Native(call=native_call, output=note, nested=note, item=item),)
        if detail.outcome in ('error', 'raw'):
            text = shell.plain_text(result.content, ctx, tool='read_file')
            return (Native(call=native_call, output=text, nested=text, item=None),)
        prepared = tuple(
            replace(part, detail=args.image_detail or 'high')
            if isinstance(part, n.ImagePart) and part.detail is None else part
            for part in result.content
        )
        blocks = media.write_parts(prepared, ctx=ctx)
        image_block = next(
            (block for block in blocks
             if isinstance(block, dict) and block.get('type') == 'input_image'
             and isinstance(block.get('image_url'), str)),
            None,
        )
        file_id_block = next(
            (block for block in blocks
             if isinstance(block, dict) and block.get('type') == 'input_image'
             and isinstance(block.get('file_id'), str) and 'image_url' not in block),
            None,
        )
        if image_block is not None:
            nested = {'image_url': image_block['image_url'],
                      'detail': image_block.get('detail') or args.image_detail or 'high'}
        elif file_id_block is not None:
            nested = None
        elif len(blocks) == 1 and isinstance(blocks[0], dict) and blocks[0].get('type') == 'input_text':
            nested = blocks[0]['text']
        else:
            nested = blocks
        item = _safe_image_view_item(call.call_id, args.path, ctx.cwd)
        return (Native(call=native_call, output=blocks, nested=nested, item=item),)

    quoted = shlex.quote(args.path)
    if args.byte_offset is not None:
        offset = args.byte_offset + 1
        if args.start_line is not None and args.end_line is not None:
            command = f'sed -n {args.start_line},{args.end_line}p {quoted} | tail -c +{offset}'
        elif args.start_line is not None:
            command = f'tail -n +{args.start_line} {quoted} | tail -c +{offset}'
        elif args.end_line is not None:
            command = f'head -n {args.end_line} {quoted} | tail -c +{offset}'
        else:
            command = f'tail -c +{offset} {quoted}'
        number_output = False
    else:
        if args.start_line is not None and args.end_line is not None:
            command = f'nl -ba {quoted} | sed -n {args.start_line},{args.end_line}p'
        elif args.start_line is not None:
            command = f'nl -ba {quoted} | tail -n +{args.start_line}'
        elif args.end_line is not None:
            command = f'nl -ba {quoted} | head -n {args.end_line}'
        else:
            command = f'nl -ba {quoted}'
        number_output = True

    if args.allow_large is not None:
        ctx.lost.append('read_file allow_large')
    if result is None:
        return (shell.build_exec_native(call.call_id, command, ctx=ctx,
                                        environment_id=args.environment_id, unanswered=True),)
    if result.detail is None:
        text = shell.plain_text(result.content, ctx, tool='read_file') if result.content else None
        return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=text,
                                        environment_id=args.environment_id, interruption=result.interruption),)

    detail = result.detail
    assert isinstance(detail, n.ReadFileDetail)
    if detail.outcome == 'unchanged':
        note = _unchanged_text(args.path, result, ctx)
        return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=note,
                                        exit_code=0, state='completed', environment_id=args.environment_id),)
    text = shell.plain_text(result.content, ctx, tool='read_file')
    if detail.outcome == 'raw':
        return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=text,
                                        environment_id=args.environment_id, raw=True),)
    if detail.outcome == 'error':
        return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=text,
                                        exit_code=1, environment_id=args.environment_id, error=True),)
    if detail.truncated:
        ctx.lost.append('read_file truncated flag')
    start_line = (detail.start_line if detail.start_line is not None else args.start_line) or 1
    rendered_text = _number_lines(text, start_line) if number_output else text
    return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=rendered_text,
                                    exit_code=0, state='completed', environment_id=args.environment_id),)


def _record_write_file_losses(args: n.WriteFileArgs, result: n.ToolResult | None, ctx):
    if args.overwrite is False and not args.append:
        ctx.lost.append('write_file overwrite=False')
    if args.artifact_metadata is not None:
        ctx.lost.append('write_file artifact_metadata')
    if result is not None and isinstance(result.detail, n.WriteFileDetail):
        detail = result.detail
        if detail.user_modified:
            ctx.lost.append('write_file user_modified')
        if detail.request_feedback:
            ctx.lost.append('write_file request_feedback')


def _is_staged(result: n.ToolResult | None) -> bool:
    detail = result.detail if result else None
    return (isinstance(detail, (n.WriteFileDetail, n.EditFileDetail))
            and (detail.outcome == 'staged' or detail.staged_wording is not None))


def _write_write_file(call: n.ToolCall, result: n.ToolResult | None, *, ctx) -> tuple[Native, ...] | None:
    if _is_staged(result):
        return None
    args = call.arguments
    assert isinstance(args, n.WriteFileArgs)
    meta = patch._native_patch_meta(call.native) or {}
    native_text = meta.get('text')
    if isinstance(native_text, str):
        native_parsed = patch.parse(native_text)
        if native_parsed is not None and len(native_parsed.files) == 1 and native_parsed.environment_id == args.environment_id:
            single = native_parsed.files[0]
            matches_add = not args.append and single.action == 'Add' and single.path == args.path and single.contents == args.content
            matches_append = (bool(args.append) and patch._is_pure_append(single) and single.path == args.path
                              and ''.join(chunk.new_text() for chunk in single.chunks) == args.content)
            if matches_add or matches_append:
                _record_write_file_losses(args, result, ctx)
                return (patch.build_patch_native(call.call_id, native_text, native_parsed, result, ctx=ctx,
                                                 tool='write_file'),)

    if args.append:
        if args.content and args.content.endswith('\n'):
            chunk = patch.UpdateChunk(
                lines=tuple('+' + line for line in args.content.split('\n')[:-1]),
                header='@@', at_eof=True,
            )
            candidate = patch.Patch((patch.FileHunk('Update', args.path, chunks=(chunk,)),),
                                    environment_id=args.environment_id)
            try:
                patch_text = patch.render(candidate)
            except ValueError:
                patch_text = None
            if patch_text is not None:
                _record_write_file_losses(args, result, ctx)
                return (patch.build_patch_native(call.call_id, patch_text, candidate, result, ctx=ctx,
                                                 tool='write_file'),)
        if '\0' in args.content or '\0' in args.path:
            return None
        command = f"printf '%s' {shlex.quote(args.content)} >> {shlex.quote(args.path)}"
    else:
        candidate = patch.Patch((patch.FileHunk('Add', args.path, contents=args.content),),
                                environment_id=args.environment_id)
        try:
            patch_text = patch.render(candidate)
        except ValueError:
            patch_text = None
        if patch_text is not None:
            _record_write_file_losses(args, result, ctx)
            return (patch.build_patch_native(call.call_id, patch_text, candidate, result, ctx=ctx,
                                             tool='write_file'),)
        if '\0' in args.content or '\0' in args.path:
            return None
        command = f"printf '%s' {shlex.quote(args.content)} > {shlex.quote(args.path)}"

    _record_write_file_losses(args, result, ctx)
    if result is None:
        return (shell.build_exec_native(call.call_id, command, ctx=ctx,
                                        environment_id=args.environment_id, unanswered=True),)
    if result.detail is None:
        text = shell.plain_text(result.content, ctx, tool='write_file') if result.content else None
        return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=text,
                                        environment_id=args.environment_id, interruption=result.interruption),)
    detail = result.detail
    assert isinstance(detail, n.WriteFileDetail)
    text = shell.plain_text(result.content, ctx, tool='write_file')
    if detail.outcome == 'raw':
        return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=text,
                                        wall_time_ms=detail.wall_time_ms, environment_id=args.environment_id, raw=True),)
    if detail.outcome == 'error':
        return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=text, exit_code=1,
                                        wall_time_ms=detail.wall_time_ms, environment_id=args.environment_id,
                                        error=True),)
    return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=text, exit_code=0,
                                    state='completed', wall_time_ms=detail.wall_time_ms,
                                    environment_id=args.environment_id),)


def _record_edit_file_losses(args: n.EditFileArgs, result: n.ToolResult | None, ctx):
    if args.artifact_metadata is not None:
        ctx.lost.append('edit_file artifact_metadata')
    if result is not None and isinstance(result.detail, n.EditFileDetail):
        detail = result.detail
        if detail.user_modified:
            ctx.lost.append('edit_file user_modified')
        if detail.stale_recovered:
            ctx.lost.append('edit_file stale_recovered')
        if detail.content_not_in_context:
            ctx.lost.append('edit_file content_not_in_context')
        if detail.request_feedback:
            ctx.lost.append('edit_file request_feedback')


def _chunks_from_diff_hunks(diff_hunks: tuple[n.DiffHunk, ...]) -> tuple[patch.UpdateChunk, ...] | None:
    chunks = []
    for hunk in diff_hunks:
        lines = tuple(line for line in hunk.lines if not line.startswith('\\ No newline'))
        if not lines or any(line and line[0] not in ' +-' for line in lines):
            return None
        chunks.append(patch.UpdateChunk(lines=lines, header='@@', at_eof=False))
    return tuple(chunks) if chunks else None


def _aligned_lines(edit: n.TextEdit) -> tuple[list[str], list[str]] | None:
    old, new = edit.old_string, edit.new_string
    if not old and not new:
        return None
    old_ends = not old or old.endswith('\n')
    new_ends = not new or new.endswith('\n')
    if old_ends and new_ends:
        old_lines = old.split('\n')[:-1] if old else []
        new_lines = new.split('\n')[:-1] if new else []
        return old_lines, new_lines
    if not old.endswith('\n') and not new.endswith('\n') and '\n' in old and '\n' in new:
        return old.split('\n'), new.split('\n')
    return None


def _chunk_from_edit(edit: n.TextEdit) -> patch.UpdateChunk | None:
    aligned = _aligned_lines(edit)
    if aligned is None:
        return None
    old_lines, new_lines = aligned
    diff_lines: list[str] = []
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            diff_lines.extend(' ' + line for line in old_lines[i1:i2])
        elif tag == 'delete':
            diff_lines.extend('-' + line for line in old_lines[i1:i2])
        elif tag == 'insert':
            diff_lines.extend('+' + line for line in new_lines[j1:j2])
        elif tag == 'replace':
            diff_lines.extend('-' + line for line in old_lines[i1:i2])
            diff_lines.extend('+' + line for line in new_lines[j1:j2])
    if not diff_lines:
        return None
    header = f'@@ {edit.context_hint}' if edit.context_hint else '@@'
    return patch.UpdateChunk(lines=tuple(diff_lines), header=header, at_eof=bool(edit.at_eof))


def _write_edit_file(call: n.ToolCall, result: n.ToolResult | None, *, ctx) -> tuple[Native, ...] | None:
    if _is_staged(result):
        return None
    args = call.arguments
    assert isinstance(args, n.EditFileArgs)
    detail = result.detail if (result is not None and isinstance(result.detail, n.EditFileDetail)) else None
    diff_hunks = detail.diff_hunks if detail is not None else None
    diff_by_path = {args.path: diff_hunks} if diff_hunks else None

    meta = patch._native_patch_meta(call.native) or {}
    native_text = meta.get('text')
    if isinstance(native_text, str):
        native_parsed = patch.parse(native_text)
        if (native_parsed is not None and len(native_parsed.files) == 1
                and native_parsed.environment_id == args.environment_id):
            single = native_parsed.files[0]
            if single.action == 'Update' and single.move_to is None and single.path == args.path:
                expected = tuple(
                    n.TextEdit(
                        old_string=chunk.old_text(),
                        new_string=chunk.new_text(),
                        context_hint=patch._chunk_context_hint(chunk),
                        at_eof=True if chunk.at_eof else None,
                    )
                    for chunk in single.chunks
                )
                if expected == args.edits:
                    _record_edit_file_losses(args, result, ctx)
                    return (patch.build_patch_native(call.call_id, native_text, native_parsed, result, ctx=ctx,
                                                     diff_hunks_by_path=diff_by_path, tool='edit_file'),)

    chunks = None
    if diff_hunks:
        chunks = _chunks_from_diff_hunks(diff_hunks)
    else:
        if args.replace_all or not args.edits:
            return None
        built = []
        for edit in args.edits:
            chunk = _chunk_from_edit(edit)
            if chunk is None:
                return None
            built.append(chunk)
        chunks = tuple(built)

    if not chunks:
        return None
    candidate = patch.Patch((patch.FileHunk('Update', args.path, chunks=chunks),),
                            environment_id=args.environment_id)
    try:
        patch_text = patch.render(candidate)
    except ValueError:
        return None
    _record_edit_file_losses(args, result, ctx)
    return (patch.build_patch_native(call.call_id, patch_text, candidate, result, ctx=ctx,
                                     diff_hunks_by_path=diff_by_path, tool='edit_file'),)


def _skill_md_path(skill_dir: str) -> str:
    if _WINDOWS_DRIVE.match(skill_dir):
        return str(PureWindowsPath(skill_dir) / 'SKILL.md')
    return skill_dir.rstrip('/') + '/SKILL.md'


def _write_load_skill(call: n.ToolCall, result: n.ToolResult | None, *, ctx) -> tuple[Native, ...] | None:
    args = call.arguments
    assert isinstance(args, n.LoadSkillArgs)
    if result is None or result.detail is None:
        return None
    detail = result.detail
    assert isinstance(detail, n.LoadSkillDetail)
    if detail.outcome != 'loaded' or not detail.skill_dir:
        return None
    if not any(isinstance(part, n.TextPart) and part.text for part in result.content):
        return None
    skill_text = shell.plain_text(result.content, ctx, tool='load_skill')
    if args.args is not None:
        ctx.lost.append('load_skill args')
    if detail.allowed_tools is not None:
        ctx.lost.append('load_skill allowed_tools')
    if detail.reinvoked:
        ctx.lost.append('load_skill reinvoked')
    command = f'cat {shlex.quote(_skill_md_path(detail.skill_dir))}'
    return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=skill_text,
                                    exit_code=0, state='completed'),)


def _write_enter_worktree(call: n.ToolCall, result: n.ToolResult | None, *, ctx) -> tuple[Native, ...] | None:
    if result is None or result.detail is None or not isinstance(result.detail, n.EnterWorktreeDetail):
        return None
    detail = result.detail
    if detail.created is not True or not detail.worktree_path or not detail.branch or detail.outcome == 'raw':
        return None
    command = f'git worktree add {shlex.quote(detail.worktree_path)} -b {shlex.quote(detail.branch)}'
    text = shell.plain_text(result.content, ctx, tool='enter_worktree')
    if detail.outcome == 'error':
        return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=text, exit_code=1, error=True),)
    return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=text, exit_code=0, state='completed'),)


def _write_exit_worktree(call: n.ToolCall, result: n.ToolResult | None, *, ctx) -> tuple[Native, ...] | None:
    args = call.arguments
    assert isinstance(args, n.ExitWorktreeArgs)
    if args.action != 'remove':
        return None
    if result is None or result.detail is None or not isinstance(result.detail, n.ExitWorktreeDetail):
        return None
    detail = result.detail
    if not detail.worktree_path or detail.outcome == 'raw':
        return None
    # Claude records a remove that kept the worktree as outcome='exited' with
    # a non-empty explanation in content; never claim it was deleted on disk.
    if detail.outcome == 'exited' and result.content:
        return None
    force = bool(args.discard_changes or detail.discarded_files or detail.discarded_commits)
    remove_cmd = (f'git worktree remove --force {shlex.quote(detail.worktree_path)}'
                  if force else f'git worktree remove {shlex.quote(detail.worktree_path)}')
    command = f'{remove_cmd} && git branch -D {shlex.quote(detail.branch)}' if detail.branch else remove_cmd
    text = shell.plain_text(result.content, ctx, tool='exit_worktree')
    if detail.original_dir is not None:
        ctx.lost.append('exit_worktree original_dir')
    if detail.discarded_files is not None:
        ctx.lost.append('exit_worktree discarded_files')
    if detail.discarded_commits is not None:
        ctx.lost.append('exit_worktree discarded_commits')
    if detail.outcome == 'exited':
        return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=text,
                                        exit_code=0, state='completed'),)
    return (shell.build_exec_native(call.call_id, command, ctx=ctx, output_text=text, exit_code=1, error=True),)


def write(call: n.ToolCall, result: n.ToolResult | None, *, ctx) -> tuple[Native, ...] | None:
    """Write normalized file, worktree and load_skill calls into Codex payloads."""
    if call.tool == 'read_file':
        return _write_read_file(call, result, ctx=ctx)
    if call.tool == 'write_file':
        return _write_write_file(call, result, ctx=ctx)
    if call.tool == 'edit_file':
        return _write_edit_file(call, result, ctx=ctx)
    if call.tool == 'load_skill':
        return _write_load_skill(call, result, ctx=ctx)
    if call.tool == 'enter_worktree':
        return _write_enter_worktree(call, result, ctx=ctx)
    if call.tool == 'exit_worktree':
        return _write_exit_worktree(call, result, ctx=ctx)
    return None
