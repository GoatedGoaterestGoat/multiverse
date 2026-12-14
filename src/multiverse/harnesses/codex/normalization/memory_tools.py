"""Codex memories.* tool normalization (read, add_ad_hoc_note, search, list).

Codex notes.* and history.* are intentionally left to the other_tool fallback.
"""
import json
import re

from multiverse import normalized_transcript as n

from . import calls, media
from .context import Native

MEMORY_NAMESPACE = 'memories'
_SEARCH_META_FORMAT = 'codex-memory-search-v1'

_NOT_FOUND = re.compile(r"^path '.*' was not found$", re.DOTALL)
_ALREADY_EXISTS = re.compile(r"^ad-hoc note '.*' already exists$", re.DOTALL)
_MEMORY_ERRORS = (
    'filename ',
    'ad-hoc note must not be empty',
    'path ',
    'cursor ',
    'line_offset ',
    'max_lines ',
    'queries must not be empty',
    'all_within_lines.line_count ',
    'I/O error while reading memories:',
    'failed to parse',
    'missing field ',
    'unknown field ',
    'invalid type:',
)
_WITHIN_LINES = re.compile(r'^all_within_lines:([1-9][0-9]*)$')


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


def _is_memory_error(text):
    return isinstance(text, str) and text.startswith(_MEMORY_ERRORS)


def _read_match_mode(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return False
    kind = raw.get('type')
    if kind in ('any', 'all_on_same_line'):
        return kind
    if kind == 'all_within_lines' and _is_int(raw.get('line_count')) and raw['line_count'] >= 1:
        return f'all_within_lines:{raw["line_count"]}'
    return False


def _write_match_mode(value, *, ctx):
    if value is None:
        return None
    if value in ('any', 'all_on_same_line'):
        return {'type': value}
    match = _WITHIN_LINES.fullmatch(value) if isinstance(value, str) else None
    if match:
        return {'type': 'all_within_lines', 'line_count': int(match[1])}
    ctx.lost.append(f'Codex memories.search does not support match_mode {value!r}')
    return None


def _read_memory_read(call_id, args, output, *, ctx):
    path = args.get('path')
    line_offset = args.get('line_offset')
    max_lines = args.get('max_lines')
    if not isinstance(path, str):
        return None
    if line_offset is not None and not _is_int(line_offset):
        return None
    if max_lines is not None and not _is_int(max_lines):
        return None
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.MemoryReadArgs(path=path, start_line=line_offset, max_lines=max_lines),
    )
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if (isinstance(data, dict) and isinstance(data.get('content'), str)
            and _is_int(data.get('start_line_number')) and isinstance(data.get('truncated'), bool)):
        detail = n.MemoryReadDetail(
            outcome='ok',
            start_line=data['start_line_number'],
            truncated=data['truncated'],
        )
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=detail, content=(n.TextPart(text=data['content']),)),
        )
    if isinstance(text, str) and _NOT_FOUND.fullmatch(text):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.MemoryReadDetail(outcome='not_found'),
                                content=(n.TextPart(text=text),)),
        )
    if _is_memory_error(text):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.MemoryReadDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.MemoryReadDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _read_memory_write(call_id, args, output, *, ctx):
    filename = args.get('filename')
    note = args.get('note')
    if not isinstance(filename, str) or not isinstance(note, str):
        return None
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.MemoryWriteArgs(path=filename, mode='create', content=note),
    )
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if data == {}:
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.MemoryWriteDetail(outcome='created')),
        )
    if isinstance(text, str) and _ALREADY_EXISTS.fullmatch(text):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.MemoryWriteDetail(outcome='conflict'),
                                content=(n.TextPart(text=text),)),
        )
    if _is_memory_error(text):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.MemoryWriteDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.MemoryWriteDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _read_memory_search(call_id, args, output, *, ctx):
    queries = args.get('queries')
    if not isinstance(queries, list) or not all(isinstance(q, str) for q in queries):
        return None
    match_mode = _read_match_mode(args.get('match_mode'))
    if match_mode is False:
        return None
    path = args.get('path')
    cursor = args.get('cursor')
    context_lines = args.get('context_lines')
    case_sensitive = args.get('case_sensitive')
    normalized = args.get('normalized')
    max_results = args.get('max_results')
    if (path is not None and not isinstance(path, str)
            or cursor is not None and not isinstance(cursor, str)
            or context_lines is not None and not _is_int(context_lines)
            or case_sensitive is not None and type(case_sensitive) is not bool
            or normalized is not None and type(normalized) is not bool
            or max_results is not None and not _is_int(max_results)):
        return None
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.MemorySearchArgs(
            queries=tuple(queries),
            path=path,
            limit=max_results,
            match_mode=match_mode,
            context_lines=context_lines,
            case_sensitive=case_sensitive,
            normalized=normalized,
            cursor=cursor,
        ),
    )
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if (isinstance(data, dict) and isinstance(data.get('matches'), list)
            and isinstance(data.get('truncated'), bool)):
        matches = []
        start_lines = []
        valid = True
        for entry in data['matches']:
            if not isinstance(entry, dict):
                valid = False
                break
            m_path = entry.get('path')
            m_line = entry.get('match_line_number')
            m_start = entry.get('content_start_line_number')
            m_content = entry.get('content')
            m_queries = entry.get('matched_queries')
            if (not isinstance(m_path, str) or not _is_int(m_line) or not _is_int(m_start)
                    or not isinstance(m_content, str) or not isinstance(m_queries, list)
                    or not all(isinstance(q, str) for q in m_queries)):
                valid = False
                break
            matches.append(n.MemoryMatch(
                path=m_path,
                text=m_content,
                line_number=m_line,
                matched_queries=tuple(m_queries),
            ))
            start_lines.append(m_start)
        if valid:
            next_cursor = data.get('next_cursor')
            native = ctx.opaque(_SEARCH_META_FORMAT, {'content_start_line_numbers': start_lines}) if start_lines else None
            detail = n.MemorySearchDetail(
                outcome='ok',
                matches=tuple(matches),
                next_cursor=next_cursor if isinstance(next_cursor, str) else None,
                truncated=data['truncated'],
            )
            return n.ScriptAction(
                call=tool_call,
                result=n.ToolResult(call_id=call_id, detail=detail, native=native),
            )
    if _is_memory_error(text):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.MemorySearchDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.MemorySearchDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _read_memory_list(call_id, args, output, *, ctx):
    path = args.get('path')
    cursor = args.get('cursor')
    max_results = args.get('max_results')
    if (path is not None and not isinstance(path, str)
            or cursor is not None and not isinstance(cursor, str)
            or max_results is not None and not _is_int(max_results)):
        return None
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.MemoryListArgs(path=path, cursor=cursor, limit=max_results),
    )
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if (isinstance(data, dict) and isinstance(data.get('entries'), list)
            and isinstance(data.get('truncated'), bool)):
        entries = []
        valid = True
        for entry in data['entries']:
            if (not isinstance(entry, dict) or not isinstance(entry.get('path'), str)
                    or entry.get('entry_type') not in ('file', 'directory')):
                valid = False
                break
            entries.append(n.MemoryListEntry(path=entry['path'], kind=entry['entry_type']))
        if valid:
            next_cursor = data.get('next_cursor')
            detail = n.MemoryListDetail(
                outcome='ok',
                entries=tuple(entries),
                next_cursor=next_cursor if isinstance(next_cursor, str) else None,
                truncated=data['truncated'],
            )
            return n.ScriptAction(call=tool_call, result=n.ToolResult(call_id=call_id, detail=detail))
    if _is_memory_error(text):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.MemoryListDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.MemoryListDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def read(call, output, item, *, ctx) -> n.ScriptAction | None:
    if call is None or call.get('type') != 'function_call':
        return None
    if call.get('namespace') != MEMORY_NAMESPACE:
        return None
    call_id = call.get('call_id')
    if not isinstance(call_id, str) or not call_id:
        return None
    args = _parse_object(call.get('arguments'))
    if args is None:
        return None
    name = call.get('name')
    if name == 'read':
        return _read_memory_read(call_id, args, output, ctx=ctx)
    if name == 'add_ad_hoc_note':
        return _read_memory_write(call_id, args, output, ctx=ctx)
    if name == 'search':
        return _read_memory_search(call_id, args, output, ctx=ctx)
    if name == 'list':
        return _read_memory_list(call_id, args, output, ctx=ctx)
    return None


def _write_memory_read(call, result, *, ctx):
    args = call.arguments
    if args.path is None:
        return None
    payload = {'path': args.path}
    if args.start_line is not None:
        payload['line_offset'] = args.start_line
    if args.max_lines is not None:
        payload['max_lines'] = args.max_lines
    if args.store is not None:
        ctx.lost.append('Codex memories.read does not select a store')
    native_call = calls.tool_call('read', payload, call.call_id, namespace=MEMORY_NAMESPACE)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'ok':
        dropped = [k for k in ('version', 'updated_at', 'store_kind', 'size_bytes',
                               'line_count', 'doc_type', 'description', 'pinned')
                   if getattr(detail, k) is not None]
        if dropped:
            ctx.lost.append(f'Codex memories.read omitted metadata: {", ".join(dropped)}')
        start_line = detail.start_line if detail.start_line is not None else (args.start_line or 1)
        resp = {
            'path': args.path,
            'start_line_number': start_line,
            'content': _content_text(result.content),
            'truncated': bool(detail.truncated) if detail.truncated is not None else False,
        }
        return (Native(call=native_call, output=_json(resp), nested=resp),)
    if detail.outcome == 'not_found':
        text = _content_text(result.content) or f"path '{args.path}' was not found"
        return (Native(call=native_call, output=text),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def _write_memory_write(call, result, *, ctx):
    args = call.arguments
    if args.mode in ('overwrite', 'patch') or args.path is None or args.content is None:
        return None
    dropped_args = [k for k in ('store', 'expected_version', 'description', 'doc_type')
                    if getattr(args, k) is not None]
    if dropped_args:
        ctx.lost.append(f'Codex memories.add_ad_hoc_note omitted fields: {", ".join(dropped_args)}')
    native_call = calls.tool_call('add_ad_hoc_note', {'filename': args.path, 'note': args.content},
                                  call.call_id, namespace=MEMORY_NAMESPACE)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'created':
        dropped_res = [k for k in ('version', 'size_bytes', 'current_version', 'current_content',
                                   'line_count', 'added_lines', 'removed_lines')
                       if getattr(detail, k) is not None]
        if dropped_res:
            ctx.lost.append(f'Codex memories.add_ad_hoc_note omitted result metadata: {", ".join(dropped_res)}')
        resp = {}
        return (Native(call=native_call, output=_json(resp), nested=resp),)
    if detail.outcome == 'conflict':
        text = _content_text(result.content) or f"ad-hoc note '{args.path}' already exists"
        return (Native(call=native_call, output=text),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def _write_memory_search(call, result, *, ctx):
    args = call.arguments
    if not args.queries:
        return None
    payload = {'queries': list(args.queries)}
    mode = _write_match_mode(args.match_mode, ctx=ctx)
    if mode is not None:
        payload['match_mode'] = mode
    if args.path is not None:
        payload['path'] = args.path
    if args.cursor is not None:
        payload['cursor'] = args.cursor
    if args.context_lines is not None:
        payload['context_lines'] = args.context_lines
    if args.case_sensitive is not None:
        payload['case_sensitive'] = args.case_sensitive
    if args.normalized is not None:
        payload['normalized'] = args.normalized
    if args.limit is not None:
        payload['max_results'] = args.limit
    dropped_args = [k for k in ('store', 'doc_type') if getattr(args, k) is not None]
    if dropped_args:
        ctx.lost.append(f'Codex memories.search omitted fields: {", ".join(dropped_args)}')
    native_call = calls.tool_call('search', payload, call.call_id, namespace=MEMORY_NAMESPACE)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'ok':
        start_lines = None
        if result.native and result.native.harness == 'codex' and result.native.format == _SEARCH_META_FORMAT:
            try:
                meta = result.native.to_json()
                if (isinstance(meta, dict) and isinstance(meta.get('content_start_line_numbers'), list)
                        and len(meta['content_start_line_numbers']) == len(detail.matches)):
                    start_lines = meta['content_start_line_numbers']
            except (ValueError, TypeError):
                start_lines = None
        lost_match_fields = set()
        out_matches = []
        for idx, match in enumerate(detail.matches):
            for field in ('store', 'doc_type', 'description', 'score'):
                if getattr(match, field) is not None:
                    lost_match_fields.add(field)
            line_num = match.line_number if match.line_number is not None else 1
            if start_lines is not None and _is_int(start_lines[idx]):
                start_line = start_lines[idx]
            else:
                start_line = max(1, line_num - (args.context_lines or 0))
            out_matches.append({
                'path': match.path or '',
                'match_line_number': line_num,
                'content_start_line_number': start_line,
                'content': match.text or '',
                'matched_queries': list(match.matched_queries or ()),
            })
        if lost_match_fields:
            ctx.lost.append(f'Codex memories.search omitted match metadata: {", ".join(sorted(lost_match_fields))}')
        resp = {
            'queries': list(args.queries),
            'match_mode': mode or {'type': 'any'},
            'path': args.path,
            'matches': out_matches,
            'next_cursor': detail.next_cursor,
            'truncated': bool(detail.truncated) if detail.truncated is not None else False,
        }
        return (Native(call=native_call, output=_json(resp), nested=resp),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def _write_memory_list(call, result, *, ctx):
    args = call.arguments
    payload = {}
    if args.path is not None:
        payload['path'] = args.path
    if args.cursor is not None:
        payload['cursor'] = args.cursor
    if args.limit is not None:
        payload['max_results'] = args.limit
    if args.store is not None:
        ctx.lost.append('Codex memories.list does not select a store')
    native_call = calls.tool_call('list', payload, call.call_id, namespace=MEMORY_NAMESPACE)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'ok':
        if detail.stores is not None:
            ctx.lost.append('Codex memories.list does not carry store listings')
        lost_entry_fields = set()
        out_entries = []
        for entry in detail.entries:
            for field in ('size_bytes', 'updated_at'):
                if getattr(entry, field) is not None:
                    lost_entry_fields.add(field)
            entry_type = 'directory' if entry.kind in ('directory', 'dir') else 'file'
            out_entries.append({'path': entry.path or '', 'entry_type': entry_type})
        if lost_entry_fields:
            ctx.lost.append(f'Codex memories.list omitted entry metadata: {", ".join(sorted(lost_entry_fields))}')
        resp = {
            'path': args.path,
            'entries': out_entries,
            'next_cursor': detail.next_cursor,
            'truncated': bool(detail.truncated) if detail.truncated is not None else False,
        }
        return (Native(call=native_call, output=_json(resp), nested=resp),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def write(call, result, *, ctx) -> tuple[Native, ...] | None:
    tool = call.tool
    if tool == 'memory_read':
        return _write_memory_read(call, result, ctx=ctx)
    if tool == 'memory_write':
        return _write_memory_write(call, result, ctx=ctx)
    if tool == 'memory_search':
        return _write_memory_search(call, result, ctx=ctx)
    if tool == 'memory_list':
        return _write_memory_list(call, result, ctx=ctx)
    return None
