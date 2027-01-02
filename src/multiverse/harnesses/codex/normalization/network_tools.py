"""Codex web search/fetch, tool_search and image generation normalization.

Covers hosted Responses API items (web_search_call, image_generation_call),
standalone extensions (web.run, image_gen.imagegen), tool_search_call/output,
and their paginated or legacy display records.
"""
import base64
import binascii
import json
import re

from multiverse import normalized_transcript as n

from . import display as display_items
from . import media
from .calls import tool_call
from .context import Native


HOSTED_WEB_FORMAT = 'codex-hosted-web-v1'
WEB_RESULTS_FORMAT = 'codex-web-results-v1'
HOSTED_IMAGE_FORMAT = 'codex-hosted-image-v1'
IMAGE_ARGS_FORMAT = 'codex-imagegen-args-v1'
IMAGE_DISPLAY_FORMAT = 'codex-imagegen-display-v1'

_LOST_SEARCH_RESULT = 'Search result lost in transcript; see the reply or search again.'
_WEB_SEARCH_ONLY_KEYS = frozenset(('search_query', 'response_length'))
_RESPONSE_LENGTHS = frozenset(('short', 'medium', 'long'))
_TOOL_SEARCH_ERRORS = (
    'query must not be empty',
    'limit must be greater than zero',
    'tool_search handler received unsupported payload',
)
_IMAGEGEN_ERRORS = (
    'image generation failed:',
    'image generation returned no image data',
    'GIF output is unavailable',
    'unable to read referenced image',
    'unable to process referenced image',
    'requested the last ',
    'provide only one of ',
    '`referenced_image_paths` must contain',
    '`num_last_images_to_include` must be',
    'referenced image paths are unavailable',
)


def _opt_str(mapping, key):
    value = mapping.get(key) if isinstance(mapping, dict) else None
    return value if isinstance(value, str) else None


def _parse_json_object(raw):
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _join_text(parts):
    return '\n'.join(part.text for part in parts if isinstance(part, n.TextPart))


def _requires_direct_wire(blocks):
    return isinstance(blocks, list) and any(
        isinstance(b, dict) and (b.get('type') == 'encrypted_content' or b.get('file_id') is not None)
        for b in blocks
    )


def _sniff_image_mime(data):
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return 'image/png'


def _decode_image_b64(encoded):
    if not isinstance(encoded, str) or not encoded.strip():
        return None
    text = encoded.strip()
    mime = None
    if text[:5].lower() == 'data:':
        header, comma, payload = text.partition(',')
        if not comma:
            return None
        parts = header[5:].split(';')
        if 'base64' not in [p.lower() for p in parts[1:]]:
            return None
        mime = parts[0].lower() or None
        text = payload
    try:
        data = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error):
        return None
    return mime or _sniff_image_mime(data), data


def _unwrap_item(item):
    if not isinstance(item, dict):
        return None
    if item.get('type') == 'item_completed':
        inner = item.get('item')
        return inner if isinstance(inner, dict) else None
    return item


def _web_display(item):
    event = _unwrap_item(item)
    if event is None:
        return None
    kind = event.get('type')
    if kind == 'WebSearch':
        return event
    if kind == 'Extension' and event.get('kind') == 'web.search':
        return event
    if kind == 'web_search_end':
        out = {'type': 'Extension', 'kind': 'web.search', 'id': event.get('call_id')}
        for key in ('query', 'action', 'results'):
            if key in event:
                out[key] = event[key]
        return out
    return None


def _image_display(item):
    event = _unwrap_item(item)
    if event is None:
        return None
    kind = event.get('type')
    if kind == 'ImageGeneration':
        return event
    if kind == 'Extension' and event.get('kind') == 'image_gen.generation':
        return event
    if kind == 'image_generation_end':
        out = {
            'type': 'Extension',
            'kind': 'image_gen.generation',
            'id': event.get('call_id'),
            'status': event.get('status'),
        }
        if event.get('fileId') is not None:
            out['fileId'] = event['fileId']
        elif event.get('file_id') is not None:
            out['fileId'] = event['file_id']
        elif event.get('result') is not None:
            out['result'] = event['result']
        for old, new in (
            ('revised_prompt', 'revisedPrompt'),
            ('transparent_background', 'transparentBackground'),
            ('failure', 'failure'),
            ('saved_path', 'savedPath'),
            ('input_images', 'inputImages'),
            ('generation_id', 'generationId'),
            ('image_metadata', 'imageMetadata'),
        ):
            if event.get(old) is not None:
                out[new] = event[old]
        return out
    return None


def _extract_web_sources(results):
    if not isinstance(results, list):
        return None
    sources = []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        url = entry.get('url') or entry.get('link')
        if not isinstance(url, str) or not url:
            continue
        title = entry.get('title')
        sources.append(n.WebSource(url=url, title=title if isinstance(title, str) else None))
    return tuple(sources) if sources else None


def _url_present(url, text):
    if not url or url not in text:
        return False
    return bool(re.search(
        r'(?<![A-Za-z0-9_/%?#=&~+.-])' + re.escape(url) + r'(?![A-Za-z0-9_/%?#=&~+-]|\.[A-Za-z0-9_-])',
        text,
    ))


def _format_missing_sources(sources, text):
    if not sources:
        return ''
    deduped = {}
    for source in sources:
        url = source.url.strip() if isinstance(source.url, str) else ''
        if not url or _url_present(url, text):
            continue
        title = ' '.join(source.title.split()) if isinstance(source.title, str) and source.title.strip() else None
        if url not in deduped:
            deduped[url] = title
        elif deduped[url] is None and title is not None:
            deduped[url] = title
    if not deduped:
        return ''
    return '\n'.join(f'- {title}: {url}' if title else f'- {url}' for url, title in deduped.items())


def _normalize_hosted_action(action):
    """Map hosted or camelCase web actions to snake_case Responses API action form."""
    if not isinstance(action, dict):
        return None
    kind = action.get('type')
    if kind == 'search':
        out = {'type': 'search'}
        if isinstance(action.get('query'), str):
            out['query'] = action['query']
        if isinstance(action.get('queries'), list) and all(isinstance(q, str) for q in action['queries']):
            out['queries'] = list(action['queries'])
        return out
    if kind in ('open_page', 'openPage'):
        out = {'type': 'open_page'}
        if isinstance(action.get('url'), str):
            out['url'] = action['url']
        return out
    if kind in ('find_in_page', 'findInPage'):
        out = {'type': 'find_in_page'}
        if isinstance(action.get('url'), str):
            out['url'] = action['url']
        if isinstance(action.get('pattern'), str):
            out['pattern'] = action['pattern']
        return out
    if kind == 'other':
        return {'type': 'other'}
    return None


def _read_hosted_web(call, disp, *, ctx):
    call_id = (_opt_str(call, 'id') if call else None) or (_opt_str(call, 'call_id') if call else None) or (
        _opt_str(disp, 'id') if disp else None
    )
    if not call_id:
        return None
    hosted = call is not None or (disp is not None and disp.get('type') == 'WebSearch')
    raw_action = call.get('action') if isinstance(call, dict) and isinstance(call.get('action'), dict) else None
    if raw_action is None and disp is not None and isinstance(disp.get('action'), dict):
        raw_action = disp['action']
    action = _normalize_hosted_action(raw_action)
    status = _opt_str(call, 'status') if call else None
    results = disp.get('results') if disp is not None and isinstance(disp.get('results'), list) else None
    sources = _extract_web_sources(results)
    result_native = ctx.opaque(WEB_RESULTS_FORMAT, results) if results is not None else None
    outcome = 'error' if status == 'failed' else 'missing'

    hosted_opaque = None
    if hosted:
        sealed = {}
        if status is not None:
            sealed['status'] = status
        if action is not None:
            sealed['action'] = action
        if call is not None and isinstance(call.get('encrypted_content'), str):
            sealed['encrypted_content'] = call['encrypted_content']
        if disp is not None and isinstance(disp.get('query'), str):
            sealed['query'] = disp['query']
        if results is not None:
            sealed['results'] = results
        hosted_opaque = ctx.opaque(HOSTED_WEB_FORMAT, sealed)

    kind = action.get('type') if action else None
    if kind == 'search':
        raw_queries = action.get('queries')
        queries = tuple(raw_queries) if isinstance(raw_queries, list) and raw_queries else None
        query = action.get('query') or (queries[0] if queries else None) or (_opt_str(disp, 'query') if disp else None) or ''
        tool_call_entry = n.ToolCall(
            call_id=call_id,
            arguments=n.WebSearchArgs(query=query, queries=queries, hosted_opaque=hosted_opaque),
        )
        detail = n.WebSearchDetail(outcome=outcome, sources=sources)
        return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail, native=result_native))

    if kind == 'open_page':
        url = _opt_str(action, 'url')
        if not url:
            return None
        tool_call_entry = n.ToolCall(
            call_id=call_id,
            arguments=n.WebFetchArgs(url=url, hosted_opaque=hosted_opaque),
        )
        detail = n.WebFetchDetail(outcome=outcome)
        return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail))

    if kind == 'find_in_page':
        url = _opt_str(action, 'url') or ''
        pattern = _opt_str(action, 'pattern')
        if not url and pattern is None:
            return None
        tool_call_entry = n.ToolCall(
            call_id=call_id,
            arguments=n.WebFetchArgs(url=url, find_pattern=pattern, hosted_opaque=hosted_opaque),
        )
        detail = n.WebFetchDetail(outcome=outcome)
        return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail))

    fallback_query = _opt_str(disp, 'query') if disp else None
    if fallback_query:
        tool_call_entry = n.ToolCall(
            call_id=call_id,
            arguments=n.WebSearchArgs(query=fallback_query, hosted_opaque=hosted_opaque),
        )
        detail = n.WebSearchDetail(outcome=outcome, sources=sources)
        return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail, native=result_native))
    return None


def _read_web_run(call, output, disp, *, ctx):
    call_id = _opt_str(call, 'call_id') or (_opt_str(disp, 'id') if disp else None)
    if not call_id:
        return None
    args = _parse_json_object(call.get('arguments'))
    if not args:
        return None
    active_keys = {k for k, v in args.items() if v not in (None, [])}
    if not active_keys or not active_keys <= _WEB_SEARCH_ONLY_KEYS:
        return None
    search_items = args.get('search_query')
    if not isinstance(search_items, list) or not search_items:
        return None
    if not all(isinstance(entry, dict) and isinstance(entry.get('q'), str) for entry in search_items):
        return None

    qs = [entry['q'] for entry in search_items]
    recencies = [entry['recency'] for entry in search_items if type(entry.get('recency')) is int]
    recency = None
    if recencies:
        recency = recencies[0]
        if len(set(recencies)) > 1 or len(recencies) != len(search_items):
            ctx.lost.append('Per-query recency filters in Codex web.run were collapsed')

    domain_lists = [
        tuple(d for d in entry['domains'] if isinstance(d, str))
        for entry in search_items
        if isinstance(entry.get('domains'), list) and entry['domains']
    ]
    allowed_domains = None
    if domain_lists:
        if len(set(domain_lists)) == 1 and len(domain_lists) == len(search_items):
            allowed_domains = domain_lists[0]
        else:
            seen = []
            for group in domain_lists:
                for domain in group:
                    if domain not in seen:
                        seen.append(domain)
            allowed_domains = tuple(seen)
            ctx.lost.append('Per-query domain filters in Codex web.run were merged')

    resp_len = args.get('response_length')
    response_length = resp_len if resp_len in _RESPONSE_LENGTHS else None

    tool_call_entry = n.ToolCall(
        call_id=call_id,
        arguments=n.WebSearchArgs(
            query=qs[0],
            queries=tuple(qs) if len(qs) > 1 else None,
            allowed_domains=allowed_domains,
            recency=recency,
            response_length=response_length,
        ),
    )
    if output is None:
        return n.ScriptAction(call=tool_call_entry, result=None)

    results = disp.get('results') if disp is not None and isinstance(disp.get('results'), list) else None
    sources = _extract_web_sources(results)
    result_native = ctx.opaque(WEB_RESULTS_FORMAT, results) if results is not None else None
    body = output.get('output')
    if isinstance(body, str):
        content = (n.TextPart(text=body),) if body else ()
        detail = n.WebSearchDetail(outcome='ok', sources=sources)
        return n.ScriptAction(call=tool_call_entry,
                              result=n.ToolResult(call_id=call_id, detail=detail, content=content, native=result_native))
    if isinstance(body, list):
        if all(isinstance(b, dict) and b.get('type') == 'input_text' and isinstance(b.get('text'), str) for b in body):
            text = '\n'.join(b['text'] for b in body)
            content = (n.TextPart(text=text),) if text else ()
            detail = n.WebSearchDetail(outcome='ok', sources=sources)
            return n.ScriptAction(call=tool_call_entry,
                                  result=n.ToolResult(call_id=call_id, detail=detail, content=content, native=result_native))
        parts = media.read_parts(body, ctx=ctx)
        detail = n.WebSearchDetail(outcome='raw', sources=sources)
        return n.ScriptAction(call=tool_call_entry,
                              result=n.ToolResult(call_id=call_id, detail=detail, content=parts, native=result_native))
    detail = n.WebSearchDetail(outcome='raw', sources=sources)
    return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail, native=result_native))


def _join_ns_name(namespace, name):
    if not namespace or namespace == 'functions':
        return name
    if namespace.startswith(('mcp__codex_apps__', 'codex_apps__')):
        # Keep the app boundary even when Codex stripped the app prefix
        # from the member and left its leading underscore.
        return namespace + '__' + name.removeprefix('_')
    if namespace.endswith('_') or name.startswith('_'):
        return namespace + name
    return f'{namespace}__{name}'


def _flatten_search_tools(tools):
    matches = []
    for entry in tools:
        if not isinstance(entry, dict):
            continue
        kind = entry.get('type')
        if kind == 'namespace' and isinstance(entry.get('name'), str) and isinstance(entry.get('tools'), list):
            ns = entry['name']
            for member in entry['tools']:
                if isinstance(member, dict) and isinstance(member.get('name'), str):
                    matches.append(n.ToolSearchMatch(name=_join_ns_name(ns, member['name']), definition=member))
        elif isinstance(entry.get('name'), str):
            matches.append(n.ToolSearchMatch(name=entry['name'], definition=entry))
    return tuple(matches)


def _read_tool_search(call, output, *, ctx):
    call_id = _opt_str(call, 'call_id') or _opt_str(call, 'id')
    if not call_id:
        return None
    raw_args = call.get('arguments')
    args_dict = raw_args if isinstance(raw_args, dict) else (_parse_json_object(raw_args) or {})
    query = _opt_str(args_dict, 'query')
    limit = args_dict.get('limit')
    limit = limit if type(limit) is int else None
    tool_call_entry = n.ToolCall(call_id=call_id, arguments=n.ToolSearchArgs(query=query, limit=limit))

    if output is None:
        return n.ScriptAction(call=tool_call_entry, result=None)

    out_type = output.get('type')
    if out_type == 'tool_search_output':
        tools = output.get('tools')
        if isinstance(tools, list):
            outcome = 'error' if output.get('status') == 'failed' else 'ok'
            detail = n.ToolSearchDetail(outcome=outcome, tools=_flatten_search_tools(tools))
            return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail))
        return n.ScriptAction(call=tool_call_entry,
                              result=n.ToolResult(call_id=call_id, detail=n.ToolSearchDetail(outcome='raw')))

    body = output.get('output')
    if isinstance(body, str):
        parsed = _parse_json_object(body)
        if parsed is not None and isinstance(parsed.get('tools'), list):
            detail = n.ToolSearchDetail(outcome='ok', tools=_flatten_search_tools(parsed['tools']))
            return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail))
        outcome = 'error' if body.startswith(_TOOL_SEARCH_ERRORS) else 'raw'
        content = (n.TextPart(text=body),) if body else ()
        return n.ScriptAction(call=tool_call_entry,
                              result=n.ToolResult(call_id=call_id, detail=n.ToolSearchDetail(outcome=outcome),
                                                  content=content))
    if isinstance(body, list):
        parts = media.read_parts(body, ctx=ctx)
        return n.ScriptAction(call=tool_call_entry,
                              result=n.ToolResult(call_id=call_id, detail=n.ToolSearchDetail(outcome='raw'),
                                                  content=parts))
    return n.ScriptAction(call=tool_call_entry,
                          result=n.ToolResult(call_id=call_id, detail=n.ToolSearchDetail(outcome='raw')))


def _extract_image_display_extras(disp, *, ctx):
    if not isinstance(disp, dict):
        return None
    extras = {}
    for key in ('generationId', 'inputImages', 'imageMetadata', 'failure', 'transparentBackground'):
        value = disp.get(key)
        if value is not None and value != [] and value != {}:
            extras[key] = value
    return ctx.opaque(IMAGE_DISPLAY_FORMAT, extras) if extras else None


def _read_hosted_image(call, disp, *, ctx):
    call_id = (_opt_str(call, 'id') if call else None) or (_opt_str(call, 'call_id') if call else None) or (
        _opt_str(disp, 'id') if disp else None
    )
    if not call_id:
        return None
    status = (_opt_str(call, 'status') if call else None) or (_opt_str(disp, 'status') if disp else None) or 'completed'
    revised_prompt = (_opt_str(call, 'revised_prompt') if call else None) or (
        (_opt_str(disp, 'revised_prompt') or _opt_str(disp, 'revisedPrompt')) if disp else None
    )
    # Legacy image_generation_end is normalized by _image_display to the
    # camel-case extension form even when its owner is a hosted call.
    saved_path = (_opt_str(disp, 'saved_path') or _opt_str(disp, 'savedPath')) if disp else None
    result_b64 = (_opt_str(call, 'result') if call else None) or (_opt_str(disp, 'result') if disp else None) or ''

    sealed = {'status': status}
    if revised_prompt is not None:
        sealed['revised_prompt'] = revised_prompt
    if call is not None and isinstance(call.get('encrypted_content'), str):
        sealed['encrypted_content'] = call['encrypted_content']
    if saved_path is not None:
        sealed['saved_path'] = saved_path
    hosted_opaque = ctx.opaque(HOSTED_IMAGE_FORMAT, sealed)

    tool_call_entry = n.ToolCall(call_id=call_id, arguments=n.GenerateImageArgs(hosted_opaque=hosted_opaque))
    content = ()
    if isinstance(result_b64, media.ExternalImage):
        content = (result_b64.part(ctx, saved_path),)
    elif result_b64:
        decoded = _decode_image_b64(result_b64)
        if decoded is not None:
            mime, data = decoded
            content = (n.ImagePart(mime_type=mime, data=data, path=saved_path, size_bytes=len(data)),)
        else:
            ctx.lost.append('Invalid base64 image in hosted Codex image_generation_call')
    detail = n.GenerateImageDetail(
        outcome='error' if status == 'failed' else 'ok',
        saved_paths=(saved_path,) if saved_path else None,
        revised_prompt=revised_prompt,
    )
    return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail, content=content))


def _read_imagegen_display(disp, *, ctx):
    call_id = _opt_str(disp, 'id')
    if not call_id:
        return None
    status = _opt_str(disp, 'status') or 'completed'
    revised_prompt = _opt_str(disp, 'revisedPrompt')
    saved_path = _opt_str(disp, 'savedPath')
    transparent = disp.get('transparentBackground') if type(disp.get('transparentBackground')) is bool else None

    tool_call_entry = n.ToolCall(
        call_id=call_id,
        arguments=n.GenerateImageArgs(prompt=revised_prompt, transparent_background=transparent),
    )
    if status == 'in_progress':
        return n.ScriptAction(call=tool_call_entry, result=None)

    content = ()
    file_id = _opt_str(disp, 'fileId')
    if file_id:
        content = (n.ImagePart(file_id=file_id, path=saved_path),)
    else:
        raw_b64 = _opt_str(disp, 'result') or ''
        if isinstance(raw_b64, media.ExternalImage):
            content = (raw_b64.part(ctx, saved_path),)
        elif raw_b64:
            decoded = _decode_image_b64(raw_b64)
            if decoded is not None:
                mime, data = decoded
                content = (n.ImagePart(mime_type=mime, data=data, path=saved_path, size_bytes=len(data)),)
            else:
                ctx.lost.append('Invalid base64 image in Codex image_gen.generation display item')

    native = _extract_image_display_extras(disp, ctx=ctx)
    detail = n.GenerateImageDetail(
        outcome='error' if status == 'failed' else 'ok',
        saved_paths=(saved_path,) if saved_path else None,
        revised_prompt=revised_prompt,
    )
    return n.ScriptAction(call=tool_call_entry,
                          result=n.ToolResult(call_id=call_id, detail=detail, content=content, native=native))


def _read_imagegen(call, output, disp, *, ctx):
    call_id = _opt_str(call, 'call_id') or (_opt_str(disp, 'id') if disp else None)
    if not call_id:
        return None
    args = _parse_json_object(call.get('arguments')) or {}
    prompt = _opt_str(args, 'prompt')
    transparent = args.get('transparent_background') if type(args.get('transparent_background')) is bool else None
    include_recent = args.get('num_last_images_to_include') if type(args.get('num_last_images_to_include')) is int else None
    gif = args.get('gif')
    animated = True if gif is not None else None

    call_extras = {}
    if isinstance(gif, dict) and gif:
        call_extras['gif'] = gif

    ref_paths = None
    raw_refs = args.get('referenced_image_paths')
    if isinstance(raw_refs, list) and raw_refs:
        extracted = []
        qualified = []
        has_env = False
        for entry in raw_refs:
            if isinstance(entry, str):
                extracted.append(entry)
                qualified.append({'path': entry})
            elif isinstance(entry, dict) and isinstance(entry.get('path'), str):
                extracted.append(entry['path'])
                qualified.append(entry)
                if entry.get('environment_id') is not None:
                    has_env = True
        if extracted:
            ref_paths = tuple(extracted)
        if has_env:
            call_extras['referenced_image_paths'] = qualified

    call_native = ctx.opaque(IMAGE_ARGS_FORMAT, call_extras) if call_extras else None
    tool_call_entry = n.ToolCall(
        call_id=call_id,
        arguments=n.GenerateImageArgs(
            prompt=prompt,
            reference_image_paths=ref_paths,
            transparent_background=transparent,
            include_recent_images=include_recent,
            animated=animated,
        ),
        native=call_native,
    )
    if output is None:
        return n.ScriptAction(call=tool_call_entry, result=None)

    saved_path = _opt_str(disp, 'savedPath') if disp else None
    revised_prompt = _opt_str(disp, 'revisedPrompt') if disp else None
    result_native = _extract_image_display_extras(disp, ctx=ctx)
    body = output.get('output')

    if isinstance(body, list):
        parts = media.read_parts(body, ctx=ctx)
        images = [p for p in parts if isinstance(p, n.ImagePart)]
        texts = [p for p in parts if isinstance(p, n.TextPart)]
        others = [p for p in parts if not isinstance(p, (n.ImagePart, n.TextPart))]
        if images and not others and len(texts) <= 1:
            hint = texts[0].text if texts else None
            detail = n.GenerateImageDetail(
                outcome='ok',
                saved_paths=(saved_path,) if saved_path else None,
                hint=hint,
                revised_prompt=revised_prompt,
            )
            return n.ScriptAction(call=tool_call_entry,
                                  result=n.ToolResult(call_id=call_id, detail=detail, content=tuple(images),
                                                      native=result_native))
        detail = n.GenerateImageDetail(
            outcome='raw',
            saved_paths=(saved_path,) if saved_path else None,
            revised_prompt=revised_prompt,
        )
        return n.ScriptAction(call=tool_call_entry,
                              result=n.ToolResult(call_id=call_id, detail=detail, content=parts, native=result_native))

    if isinstance(body, str):
        is_error = (disp is not None and disp.get('status') == 'failed') or body.startswith(_IMAGEGEN_ERRORS)
        detail = n.GenerateImageDetail(
            outcome='error' if is_error else 'raw',
            saved_paths=(saved_path,) if saved_path else None,
            revised_prompt=revised_prompt,
        )
        content = (n.TextPart(text=body),) if body else ()
        return n.ScriptAction(call=tool_call_entry,
                              result=n.ToolResult(call_id=call_id, detail=detail, content=content, native=result_native))

    detail = n.GenerateImageDetail(outcome='raw', saved_paths=(saved_path,) if saved_path else None,
                                   revised_prompt=revised_prompt)
    return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail, native=result_native))


def read(call, output, item, *, ctx) -> n.ScriptAction | None:
    """Read Codex web search/fetch, tool_search or image generation items."""
    web_disp = _web_display(item)
    img_disp = _image_display(item)

    if call is None:
        if web_disp is not None:
            return _read_hosted_web(None, web_disp, ctx=ctx)
        if img_disp is not None:
            if img_disp.get('type') == 'ImageGeneration':
                return _read_hosted_image(None, img_disp, ctx=ctx)
            return _read_imagegen_display(img_disp, ctx=ctx)
        return None

    if not isinstance(call, dict):
        return None
    kind = call.get('type')
    if kind == 'web_search_call':
        return _read_hosted_web(call, web_disp, ctx=ctx)
    if kind == 'image_generation_call':
        return _read_hosted_image(call, img_disp, ctx=ctx)
    if kind == 'tool_search_call':
        return _read_tool_search(call, output, ctx=ctx)
    if kind == 'function_call':
        namespace = call.get('namespace')
        name = call.get('name')
        if namespace == 'web' and name == 'run':
            return _read_web_run(call, output, web_disp, ctx=ctx)
        if namespace in (None, '', 'functions') and name == 'tool_search':
            return _read_tool_search(call, output, ctx=ctx)
        if namespace == 'image_gen' and name == 'imagegen':
            return _read_imagegen(call, output, img_disp, ctx=ctx)
    return None


def _decode_hosted_payload(payload, expected_format):
    if payload is None or payload.harness != 'codex' or payload.format != expected_format:
        return None
    try:
        decoded = payload.to_json()
    except (ValueError, UnicodeDecodeError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _write_hosted_web(call, result, sealed, *, ctx):
    payload = {'type': 'web_search_call', 'id': call.call_id}
    if isinstance(sealed.get('status'), str):
        payload['status'] = sealed['status']
    else:
        payload['status'] = 'failed' if (result and result.detail and result.detail.outcome == 'error') else 'completed'
    action = sealed.get('action')
    if isinstance(action, dict):
        payload['action'] = dict(action)
    if isinstance(sealed.get('encrypted_content'), str):
        if ctx.matches(call.arguments.hosted_opaque):
            payload['encrypted_content'] = sealed['encrypted_content']
        else:
            ctx.lost.append('Encrypted hosted web_search_call content was omitted for unverified account or provider')
    results = sealed.get('results') if isinstance(sealed.get('results'), list) else None
    if (results is None and result is not None and result.native is not None
            and result.native.format == WEB_RESULTS_FORMAT and result.native.harness == 'codex'):
        try:
            decoded = result.native.to_json()
            if isinstance(decoded, list):
                results = decoded
        except (ValueError, UnicodeDecodeError):
            pass
    item = display_items.web_search(call.call_id, action, hosted=True, results=results)
    return (Native(call=payload, output=None, item=item),)


def _write_web_search(call, result, *, ctx):
    args = call.arguments
    sealed = _decode_hosted_payload(args.hosted_opaque, HOSTED_WEB_FORMAT)
    if sealed is not None and not ctx.target.standalone_web:
        return _write_hosted_web(call, result, sealed, ctx=ctx)
    if not ctx.target.standalone_web:
        return None

    queries = list(args.queries) if args.queries else [args.query]
    entries = []
    for q in queries:
        entry = {'q': q}
        if args.recency is not None:
            entry['recency'] = args.recency
        if args.allowed_domains:
            entry['domains'] = list(args.allowed_domains)
        entries.append(entry)
    if args.blocked_domains:
        ctx.lost.append('Codex web.run does not support blocked_domains')
    if args.mode is not None:
        ctx.lost.append(f'Codex web.run does not support search mode {args.mode!r}')

    cmd_args = {'search_query': entries}
    if args.response_length is not None:
        cmd_args['response_length'] = args.response_length
    call_payload = tool_call('run', cmd_args, call.call_id, namespace='web')

    if result is None or result.detail is None:
        return (Native(call=call_payload),)

    detail = result.detail
    use_script = bool(ctx.target.use_script(call_payload))
    disp_results = None
    if result.native is not None and result.native.format == WEB_RESULTS_FORMAT and result.native.harness == 'codex':
        try:
            decoded = result.native.to_json()
            if isinstance(decoded, list):
                disp_results = decoded
        except (ValueError, UnicodeDecodeError):
            pass
    if disp_results is None and detail.sources:
        disp_results = [
            {'url': source.url, **({'title': source.title} if source.title is not None else {})}
            for source in detail.sources
        ]

    direct = False
    if detail.outcome == 'missing':
        text = _LOST_SEARCH_RESULT
        sources_text = _format_missing_sources(detail.sources, text)
        if sources_text:
            text = f'{text}\n\nSources:\n{sources_text}'
        ctx.lost.append('Hosted web search had no stored result')
        wire_output = [{'type': 'input_text', 'text': text}]
    elif detail.outcome == 'ok':
        text = _join_text(result.content)
        sources_text = _format_missing_sources(detail.sources, text)
        if sources_text:
            text = f'{text.rstrip()}\n\nSources:\n{sources_text}' if text.strip() else sources_text
        wire_output = [{'type': 'input_text', 'text': text}]
    elif detail.outcome == 'error':
        text = _join_text(result.content) or 'web search failed'
        wire_output = text
    else:
        if len(result.content) == 1 and isinstance(result.content[0], n.TextPart):
            text = result.content[0].text
            wire_output = text
        elif result.content:
            wire_output = media.write_parts(result.content, ctx=ctx)
            if any(not (isinstance(b, dict) and b.get('type') == 'input_text') for b in wire_output):
                direct = True
                text = None
            else:
                text = '\n'.join(b['text'] for b in wire_output if isinstance(b.get('text'), str))
        else:
            text = ''
            wire_output = ''

    item = display_items.web_run(call.call_id, cmd_args, results=disp_results)
    nested = text if use_script and not direct and text is not None and wire_output != text else None
    return (Native(call=call_payload, output=wire_output, nested=nested, item=item, direct=direct),)


def _write_web_fetch(call, result, *, ctx):
    args = call.arguments
    sealed = _decode_hosted_payload(args.hosted_opaque, HOSTED_WEB_FORMAT)
    if sealed is not None and not ctx.target.standalone_web:
        return _write_hosted_web(call, result, sealed, ctx=ctx)
    return None


def _write_tool_search(call, result, *, ctx):
    args = call.arguments
    cmd_args = {}
    if args.query is not None:
        cmd_args['query'] = args.query
    if args.limit is not None:
        cmd_args['limit'] = args.limit
    call_payload = {
        'type': 'tool_search_call',
        'call_id': call.call_id,
        'execution': 'client',
        'arguments': cmd_args,
    }
    if result is None or result.detail is None:
        return (Native(call=call_payload),)

    detail = result.detail
    use_script = bool(ctx.target.use_script(call_payload))
    if detail.tools:
        names = ', '.join(match.name for match in detail.tools)
        ctx.lost.append(f'tool_search results omitted for Codex: {names}')
    if detail.pending_servers:
        ctx.lost.append('tool_search pending_servers is not native to Codex')
    if detail.failed_servers:
        ctx.lost.append('tool_search failed_servers is not native to Codex')

    if detail.outcome in ('error', 'raw'):
        text = _join_text(result.content)
        if text and not use_script:
            ctx.lost.append(f'tool_search {detail.outcome} text omitted for Codex tool_search_output')
        nested = text if use_script else None
        return (Native(call=call_payload, output=[], nested=nested),)

    nested = {'tools': []} if use_script else None
    return (Native(call=call_payload, output=[], nested=nested),)


def _write_hosted_image(call, result, sealed, *, ctx):
    detail = result.detail if result is not None else None
    status = sealed.get('status') if isinstance(sealed.get('status'), str) else None
    if status is None:
        status = 'failed' if (detail is not None and detail.outcome == 'error') else 'completed'
    revised_prompt = (detail.revised_prompt if detail and detail.revised_prompt is not None else None) or (
        sealed.get('revised_prompt') if isinstance(sealed.get('revised_prompt'), str) else None
    )
    saved_path = (detail.saved_paths[0] if detail and detail.saved_paths else None) or (
        sealed.get('saved_path') if isinstance(sealed.get('saved_path'), str) else None
    )

    b64 = ''
    if result is not None:
        image_parts = [p for p in result.content if isinstance(p, n.ImagePart)]
        if image_parts:
            primary = image_parts[0]
            if primary.data is not None:
                b64 = base64.b64encode(primary.data).decode('ascii')
            else:
                ctx.lost.append('Hosted Codex image_generation_call had no inline image bytes')
            if len(image_parts) > 1:
                ctx.lost.append('Hosted Codex image_generation_call supports only one generated image')

    payload = {'type': 'image_generation_call', 'id': call.call_id, 'status': status, 'result': b64}
    if revised_prompt is not None:
        payload['revised_prompt'] = revised_prompt
    if isinstance(sealed.get('encrypted_content'), str):
        if ctx.matches(call.arguments.hosted_opaque):
            payload['encrypted_content'] = sealed['encrypted_content']
        else:
            ctx.lost.append('Encrypted hosted image_generation_call content was omitted for unverified account or provider')
    item = display_items.image_generation(
        call.call_id, status=status, result=b64, hosted=True,
        revised_prompt=revised_prompt, saved_path=saved_path,
    )
    return (Native(call=payload, output=None, item=item),)


def _write_generate_image(call, result, *, ctx):
    args = call.arguments
    sealed = _decode_hosted_payload(args.hosted_opaque, HOSTED_IMAGE_FORMAT)
    if sealed is not None:
        return _write_hosted_image(call, result, sealed, ctx=ctx)

    if args.prompt is None:
        return None

    call_extras = {}
    if call.native is not None and call.native.format == IMAGE_ARGS_FORMAT and call.native.harness == 'codex':
        try:
            decoded = call.native.to_json()
            if isinstance(decoded, dict):
                call_extras = decoded
        except (ValueError, UnicodeDecodeError):
            pass

    cmd_args = {'prompt': args.prompt}
    if args.animated is True:
        cmd_args['gif'] = call_extras['gif'] if isinstance(call_extras.get('gif'), dict) else {}
    if args.transparent_background is not None:
        cmd_args['transparent_background'] = args.transparent_background
    if args.reference_image_paths:
        if isinstance(call_extras.get('referenced_image_paths'), list) and len(call_extras['referenced_image_paths']) == len(args.reference_image_paths):
            cmd_args['referenced_image_paths'] = call_extras['referenced_image_paths']
        else:
            cmd_args['referenced_image_paths'] = list(args.reference_image_paths)
    if args.include_recent_images is not None:
        cmd_args['num_last_images_to_include'] = args.include_recent_images
    if args.name is not None:
        ctx.lost.append('Codex image_gen.imagegen does not support output image name')
    if args.aspect_ratio is not None:
        ctx.lost.append(f'Codex image_gen.imagegen does not support aspect_ratio {args.aspect_ratio!r}')

    call_payload = tool_call('imagegen', cmd_args, call.call_id, namespace='image_gen')
    if result is None or result.detail is None:
        return (Native(call=call_payload),)

    detail = result.detail
    use_script = bool(ctx.target.use_script(call_payload))
    disp_extras = {}
    if result.native is not None and result.native.format == IMAGE_DISPLAY_FORMAT and result.native.harness == 'codex':
        try:
            decoded = result.native.to_json()
            if isinstance(decoded, dict):
                disp_extras = decoded
        except (ValueError, UnicodeDecodeError):
            pass

    revised_prompt = detail.revised_prompt if detail.revised_prompt is not None else args.prompt
    saved_path = detail.saved_paths[0] if detail.saved_paths else None
    if detail.saved_paths and len(detail.saved_paths) > 1:
        ctx.lost.append('Codex image_gen.imagegen stores only one saved_path')
    transparent = args.transparent_background if args.transparent_background is not None else disp_extras.get('transparentBackground')

    if detail.outcome == 'error':
        err_text = _join_text(result.content) or 'image generation failed'
        item = display_items.image_generation(
            call.call_id, status='failed', result='', revised_prompt=revised_prompt,
            transparent_background=transparent, failure=disp_extras.get('failure'),
            generation_id=disp_extras.get('generationId'),
            input_images=disp_extras.get('inputImages') or (),
            image_metadata=disp_extras.get('imageMetadata'),
        )
        return (Native(call=call_payload, output=err_text, item=item),)

    if detail.outcome == 'raw':
        direct = False
        if len(result.content) == 1 and isinstance(result.content[0], n.TextPart):
            raw_out = result.content[0].text
            nested_raw = None
        elif result.content:
            raw_out = media.write_parts(result.content, ctx=ctx)
            if any(not (isinstance(b, dict) and b.get('type') == 'input_text') for b in raw_out):
                direct = True
                nested_raw = None
            else:
                nested_raw = '\n'.join(b['text'] for b in raw_out if isinstance(b.get('text'), str)) if use_script else None
        else:
            raw_out = ''
            nested_raw = None
        return (Native(call=call_payload, output=raw_out, nested=nested_raw, direct=direct),)

    image_parts = tuple(p for p in result.content if isinstance(p, n.ImagePart))
    other_parts = tuple(p for p in result.content if not isinstance(p, n.ImagePart))
    converted = media.write_parts(image_parts + other_parts, ctx=ctx) if (image_parts or other_parts) else []
    wire_output = list(converted)
    if detail.hint is not None:
        wire_output.append({'type': 'input_text', 'text': detail.hint})

    primary_image = image_parts[0] if image_parts else None
    if len(image_parts) > 1:
        ctx.lost.append('Codex image_gen.imagegen display supports only one primary image')

    first_image_block = next((b for b in converted if isinstance(b, dict) and b.get('type') == 'input_image'), None)
    nested = None
    if use_script and not _requires_direct_wire(wire_output):
        if first_image_block is not None and isinstance(first_image_block.get('image_url'), str):
            nested = {'image_url': first_image_block['image_url']}
            if first_image_block.get('detail') is not None:
                nested['detail'] = first_image_block['detail']
            if detail.hint is not None:
                nested['output_hint'] = detail.hint
        else:
            nested = detail.hint or '\n'.join(
                b['text'] for b in converted
                if isinstance(b, dict) and b.get('type') == 'input_text' and isinstance(b.get('text'), str)
            ) or _join_text(result.content) or ''

    file_id = None
    inline_b64 = None
    if first_image_block is not None and isinstance(first_image_block.get('file_id'), str):
        file_id = first_image_block['file_id']
    elif (primary_image is not None and primary_image.file_id and primary_image.data is None
          and ctx.allows_file_id()):
        file_id = primary_image.file_id
    elif first_image_block is not None and isinstance(first_image_block.get('image_url'), str):
        url = first_image_block['image_url']
        if url[:5].lower() == 'data:':
            _, sep, encoded = url[5:].partition(';base64,')
            inline_b64 = encoded if sep else ''
        else:
            inline_b64 = ''
    else:
        inline_b64 = ''

    item = display_items.image_generation(
        call.call_id,
        status='completed',
        file_id=file_id,
        result=inline_b64,
        revised_prompt=revised_prompt,
        saved_path=saved_path,
        transparent_background=transparent,
        failure=disp_extras.get('failure'),
        generation_id=disp_extras.get('generationId'),
        input_images=disp_extras.get('inputImages') or (),
        image_metadata=disp_extras.get('imageMetadata'),
    )
    return (Native(call=call_payload, output=wire_output, nested=nested, item=item),)


def write(call, result, *, ctx) -> tuple[Native, ...] | None:
    """Write normalized web_search, web_fetch, tool_search or generate_image into Codex items."""
    if call.tool == 'web_search':
        return _write_web_search(call, result, ctx=ctx)
    if call.tool == 'web_fetch':
        return _write_web_fetch(call, result, ctx=ctx)
    if call.tool == 'tool_search':
        return _write_tool_search(call, result, ctx=ctx)
    if call.tool == 'generate_image':
        return _write_generate_image(call, result, ctx=ctx)
    return None
