"""Codex MCP bindings, Responses output blocks and MCP resource payloads.

The model and the display have different projections of a CallToolResult.
Use the model projection for visible content and the display for facts the
model never received, such as the raw server name and the server error flag.
"""
from __future__ import annotations

from collections import defaultdict
import base64
import binascii
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha1
import json
import re

from multiverse import normalized_transcript as n

from . import display as display_items
from . import interruptions, media
from .calls import tool_call


_APPS = 'codex_apps'
_PREFIX = 'mcp__'
ARGUMENTS_FORMAT = 'codex-mcp-arguments-v1'
CONTENT_FORMAT = 'codex-mcp-content-v1'
APP_VIEW_FORMAT = 'codex-mcp-app-view-v1'
RESOURCE_NATIVE_FORMAT = 'codex-mcp-resource-v1'
_LOST_ENCRYPTED_RESULT = 'Result lost in transcript; call the tool again if you need it.'
_APP_VIEW_EXTRA_KEYS = ('mcpAppResourceUri', 'mcpAppUi', 'linkId', 'actionName', 'pluginId', 'readOnlyHint')
_APP_VIEW_KEYS = ('connectorId', 'appName', *_APP_VIEW_EXTRA_KEYS)
_RESOURCE_FIELDS = {
    'list_mcp_resources': 'resources',
    'list_mcp_resource_templates': 'resourceTemplates',
    'read_mcp_resource': 'contents',
}
_RESOURCE_TOOLS = {
    'list_mcp_resources': 'mcp_list_resources',
    'list_mcp_resource_templates': 'mcp_list_resource_templates',
    'read_mcp_resource': 'mcp_read_resource',
}
_MCP_ERROR_PREFIXES = (
    'tool call error:',
    'failed to parse function arguments:',
    'mcp handler received unsupported payload',
    'Encrypted MCP call or schema changed before approval',
    'Missing encrypted MCP declaration',
    'MCP tool call failed',
)
_RESOURCE_ERROR_PREFIXES = (
    'resources/list failed:',
    'resources/templates/list failed:',
    'resources/read failed:',
    'unknown MCP server ',
    'MCP server ',
    'cursor can only be used',
    'environment_id can only be used',
    'failed to parse function arguments:',
    'failed to serialize MCP resource response:',
    'server must be provided',
    'uri must be provided',
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _sanitize(name):
    return re.sub('[^A-Za-z0-9_]', '_', name) or '_'


def _slug(name):
    return _sanitize(name).strip('_').lower() or 'app'


def _hash(value):
    return sha1(value.encode('utf-8'), usedforsecurity=False).hexdigest()[:12]


@dataclass(frozen=True)
class Tool:
    """Raw MCP identity, using the fields of a Codex McpToolCall item."""
    server: str
    tool: str
    connector_id: str | None = None
    app_name: str | None = None
    environment_id: str | None = None

    def callable_parts(self):
        if self.server != _APPS:
            return self.server, self.tool
        namespace = _APPS if self.app_name is None else _APPS + '__' + _slug(self.app_name)
        name = _slug(self.tool)
        # codex-mcp/src/codex_apps.rs strips just the prefix. An underscore
        # immediately after it remains part of the callable name.
        for prefix in (self.app_name, self.connector_id):
            if prefix is not None:
                short = name.removeprefix(_slug(prefix))
                if short and short != name:
                    return namespace, short
        return namespace, name


def _unique(namespace, name, identity, used):
    # tools.rs reserves two separator bytes but checks uniqueness on the
    # concatenation, even when the split between namespace and name differs.
    if len(namespace) + len(name) <= 126 and namespace + name not in used:
        return namespace, name
    namespace = namespace[:113]
    attempt = 0
    while True:
        suffix = _hash(identity if not attempt else f'{identity}\0{attempt}')
        candidate = name[:113 - len(namespace)] + '_' + suffix
        if namespace + candidate not in used:
            return namespace, candidate
        attempt += 1


def callable_names(tools, *, prefix=True, non_prefixed_servers=(), environment_qualified=False):
    """Bind a target catalog at once so collisions are independent of call order."""
    candidates = {}
    namespaces = defaultdict(set)
    for tool in tools:
        raw_namespace, raw_name = tool.callable_parts()
        environment = tool.environment_id if environment_qualified else None
        server = _json([environment, tool.server]) if environment is not None else tool.server
        scope = '\0'.join((server, raw_namespace, tool.connector_id or ''))
        identity = '\0'.join((scope, raw_name, tool.tool))
        namespace = _sanitize(raw_namespace)
        if environment is not None:
            namespace = _hash(environment) + '__' + namespace
        if prefix and tool.server not in non_prefixed_servers and not namespace.startswith(_PREFIX):
            namespace = _PREFIX + namespace
        namespaces[namespace].add(scope)
        candidates[tool] = (namespace, _sanitize(raw_name), scope, identity)

    names = defaultdict(set)
    for tool, (namespace, name, scope, identity) in candidates.items():
        if len(namespaces[namespace]) > 1:
            end = '__' if namespace.endswith('__') else ''
            namespace = namespace.removesuffix(end) + '_' + _hash(scope) + end
        names[namespace, name].add(identity)
        candidates[tool] = (namespace, name, scope, identity)

    used, bound, result = set(), {}, {}
    for tool in sorted(candidates, key=lambda key: candidates[key][3]):
        namespace, name, _, identity = candidates[tool]
        if identity not in bound:
            if len(names[namespace, name]) > 1:
                name += '_' + _hash(identity)
            bound[identity] = _unique(namespace, name, identity, used)
            used.add(''.join(bound[identity]))
        result[tool] = bound[identity]
    return result


def display_item(event):
    """Accept a paginated item or project a legacy mcp_tool_call_end event."""
    if event.get('type') == 'item_completed':
        event = event.get('item')
        if not isinstance(event, dict):
            return None
    if event.get('type') == 'McpToolCall':
        return event
    if event.get('type') != 'mcp_tool_call_end':
        return None
    invocation = event.get('invocation')
    result = event.get('result')
    if not isinstance(invocation, dict) or not isinstance(result, dict):
        return None
    item = {'type': 'McpToolCall', 'id': event.get('call_id'),
            'server': invocation.get('server'), 'tool': invocation.get('tool'),
            'arguments': invocation.get('arguments')}
    if invocation.get('environment_id') is not None:
        item['environmentId'] = invocation['environment_id']
    for old, new in (('connector_id', 'connectorId'), ('app_name', 'appName'), ('duration', 'duration'),
                     ('mcp_app_resource_uri', 'mcpAppResourceUri'), ('mcp_app_ui', 'mcpAppUi'),
                     ('link_id', 'linkId'), ('action_name', 'actionName'),
                     ('plugin_id', 'pluginId'), ('read_only_hint', 'readOnlyHint')):
        if event.get(old) is not None:
            item[new] = event[old]
    if isinstance(result.get('Ok'), dict):
        item['result'] = result['Ok']
        item['status'] = 'failed' if result['Ok'].get('isError') is True else 'completed'
    elif isinstance(result.get('Err'), str):
        item['status'] = 'failed'
        item['error'] = {'message': result['Err']}
    else:
        return None
    return item


def identify(namespace, name, display=None, *, non_prefixed_servers=()):
    """Recover the binding from paired UI evidence, then recognizable wire names."""
    if namespace in (None, '', 'functions') and name in _RESOURCE_FIELDS:
        return None
    if display and all(isinstance(display.get(key), str) and display[key] for key in ('server', 'tool')):
        return Tool(display['server'], display['tool'], display.get('connectorId'),
                    display.get('appName'), display.get('environmentId'))
    if not isinstance(name, str) or not name:
        return None
    if namespace in (None, '', 'functions'):
        if not name.startswith(_PREFIX):
            return None
        namespace, _, name = name[len(_PREFIX):].partition('__')
        if namespace == _APPS and '__' in name:
            app, _, name = name.partition('__')
            namespace += '__' + app
    elif namespace.startswith(_PREFIX):
        namespace = namespace.removeprefix(_PREFIX)
    elif namespace not in non_prefixed_servers and not namespace.startswith(_APPS + '__'):
        return None
    if not namespace or not name:
        return None
    if namespace.startswith(_APPS + '__'):
        return Tool(_APPS, name, app_name=namespace[len(_APPS) + 2:])
    return Tool(namespace, name)


def _sealed_fields(call):
    markers = call.get('encrypted_function_args')
    raw = call.get('arguments')
    if not (isinstance(raw, str) and isinstance(markers, list) and markers
            and all(isinstance(marker, str) for marker in markers)):
        raise ValueError('Invalid Codex encrypted MCP arguments')
    return {'arguments': raw, 'encrypted_function_args': markers}


def argument_fields(call, display=None):
    """Extract just one representation. The caller tags opaque bytes with their origin."""
    if call.get('encrypted_function_args') not in (None, []):
        # Neither parse the encrypted argument string nor substitute the UI's
        # sanitized projection. No call identifiers belong in the opaque value.
        return {'arguments_opaque': _json(_sealed_fields(call)).encode()}
    raw = call.get('arguments')
    if raw is None:
        value = display.get('arguments') if display else None
        return {'arguments': value} if isinstance(value, dict) else {}
    if not isinstance(raw, str):
        raise ValueError('Invalid Codex MCP argument string')
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        value = None
    return {'arguments': value} if isinstance(value, dict) else {'raw_arguments': raw}


def restore_arguments(data, *, source_format, source_harness, source_provider, source_account, provider, account, lost):
    """Restore the two function_call fields only for a verified destination."""
    if (source_format == ARGUMENTS_FORMAT and source_harness == 'codex'
            and isinstance(account, str) and account.strip()
            and isinstance(provider, str) and provider.strip()
            and source_account == account and source_provider == provider):
        try:
            payload = json.loads(data)
            if isinstance(payload, dict):
                return _sealed_fields(payload)
        except (TypeError, ValueError, RecursionError):
            pass
        lost.append('Encrypted MCP arguments were omitted because the stored payload was invalid')
    else:
        lost.append('Encrypted MCP arguments were omitted because the format, Codex account or provider was unverified')
    return {'arguments': '{}'}


def _model_block(block, original_detail):
    """protocol/src/models/mcp_content.rs::from_mcp_content_block."""
    kind = block.get('type') if isinstance(block, dict) else None
    meta = block.get('_meta') if kind else None
    meta = meta if isinstance(meta, dict) else {}
    if kind == 'text' and isinstance(block.get('text'), str):
        if meta.get('codex/encryptedContent') is True:
            return {'type': 'encrypted_content', 'encrypted_content': block['text']}
        return {'type': 'input_text', 'text': block['text']}
    if kind in ('image', 'audio') and isinstance(block.get('data'), str):
        data = block['data']
        if data[:5].lower() != 'data:':
            mime = block.get('mimeType') or block.get('mime_type') or 'application/octet-stream'
            data = f'data:{mime};base64,{data}'
        if kind == 'audio':
            return {'type': 'input_audio', 'audio_url': data}
        detail = meta.get('codex/imageDetail')
        if detail not in ('high', 'low', 'auto') and not (original_detail and detail == 'original'):
            detail = 'high'
        return {'type': 'input_image', 'image_url': data, 'detail': detail}
    return {'type': 'input_text', 'text': _json(block)}


def render(result, wall_time_seconds=None, *, original_detail=True):
    """Project an MCP CallToolResult into a function_call_output.output value."""
    header = 'Output:'
    if wall_time_seconds is not None:
        header = f'Wall time: {wall_time_seconds:.4f} seconds\n' + header
    blocks = [_model_block(block, original_detail) for block in result['content']]
    if result.get('structuredContent') is not None and not any(b['type'] == 'encrypted_content' for b in blocks):
        return header + '\n' + _json(result['structuredContent'])
    return [{'type': 'input_text', 'text': header}, *blocks]


def _server_block(block):
    kind = block.get('type')
    if kind == 'encrypted_content' and isinstance(block.get('encrypted_content'), str):
        return {'type': 'text', 'text': block['encrypted_content'], '_meta': {'codex/encryptedContent': True}}
    if kind == 'input_text' and isinstance(block.get('text'), str):
        text = block['text']
        if text.startswith('{'):
            try:
                value = json.loads(text)
            except (ValueError, RecursionError):
                value = None
            if isinstance(value, dict) and value.get('type') in ('resource', 'resource_link'):
                return value
        return {'type': 'text', 'text': text}
    if kind in ('input_image', 'input_audio'):
        media = kind.removeprefix('input_')
        url = block.get(media + '_url')
        if isinstance(url, str) and url[:5].lower() == 'data:':
            mime, separator, data = url[5:].partition(';base64,')
            if separator:
                value = {'type': media, 'data': data, 'mimeType': mime}
                if media == 'image' and block.get('detail') is not None:
                    value['_meta'] = {'codex/imageDetail': block['detail']}
                return value
    return None


_HEADER = re.compile(r'(?:Wall time: ([0-9]{1,20}\.[0-9]{4}) seconds\n)?Output:')
_CUT = re.compile(r'…[0-9]+ (?:tokens|chars) truncated…|\n\.\.\. MCP error truncated for persistence \.\.\.\n')
_OMITTED = re.compile(r'\[omitted [0-9]+ (?:text|audio) items \.\.\.\]')


@dataclass(frozen=True)
class McpOutput:
    """A CallToolResult or transport error. Absent isError means unknown on the model wire."""
    result: dict | None
    wall_time_seconds: Decimal | None
    error: str | None = None
    truncated: bool = False


def _visible(output):
    if isinstance(output, str):
        match = _HEADER.match(output)
        if not match or output[match.end():match.end() + 1] != '\n':
            return None
        text = output[match.end() + 1:]
        if not _CUT.search(text):
            try:
                structured = json.loads(text)
            except (ValueError, RecursionError):
                structured = None
            if structured is not None:
                return match[1], {'structuredContent': structured, 'content': []}
        return match[1], {'content': [{'type': 'text', 'text': text}]}
    if not isinstance(output, list) or not output or not isinstance(output[0], dict):
        return None
    header = output[0]
    if header.get('type') != 'input_text' or not isinstance(header.get('text'), str):
        return None
    match = _HEADER.fullmatch(header['text'])
    if not match:
        return None
    content = []
    for block in output[1:]:
        value = _server_block(block) if isinstance(block, dict) else None
        if value is None:
            return None
        content.append(value)
    return match[1], {'content': content}


def _clean(result):
    """Strip native omission marks from visible text only, never from ciphertext."""
    content, truncated = [], False
    for block in result.get('content', []):
        if isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str):
            meta = block.get('_meta')
            if isinstance(meta, dict) and meta.get('codex/encryptedContent') is True:
                content.append(block)
                continue
            text = block['text']
            if _OMITTED.fullmatch(text):
                truncated = True
                continue
            if _CUT.search(text) or text.startswith('Truncated tool output:\n'):
                truncated = True
                block = {**block, 'text': _CUT.sub('', text.removeprefix('Truncated tool output:\n'))}
        content.append(block)
    return {**result, 'content': content}, truncated


def parse(output, display=None) -> McpOutput | None:
    """Combine a direct output and its McpToolCall item, or read a display-only action."""
    display = display or {}
    saved = display.get('result')
    error = display.get('error')
    message = error.get('message') if isinstance(error, dict) else None
    duration = display.get('duration')
    seconds = None
    if isinstance(duration, dict) and type(duration.get('secs')) is int and type(duration.get('nanos')) is int:
        seconds = Decimal(duration['secs']) + Decimal(duration['nanos']).scaleb(-9)
    if output is not None:
        visible = _visible(output)
        if visible is None:
            return None
        elapsed, result = visible
        if elapsed is not None:
            seconds = Decimal(elapsed)
        result, truncated = _clean(result)
    elif isinstance(message, str):
        text, count = _CUT.subn('', message)
        return McpOutput(None, seconds, error=text, truncated=bool(count))
    elif isinstance(saved, dict) and isinstance(saved.get('content'), list):
        result, truncated = _clean(saved)
    else:
        return None

    if isinstance(message, str):
        # Paginated errors have a separate 64 KiB cap. Prefer the direct text.
        blocks = result['content']
        if len(blocks) == 1 and blocks[0].get('type') == 'text':
            return McpOutput(None, seconds, error=blocks[0]['text'], truncated=truncated)
        return McpOutput(None, seconds, error=message, truncated=truncated)
    if isinstance(saved, dict):
        if output is not None:
            # A structured reply hid all ordinary content. Recover those
            # blocks only when the persisted result is more than a preview.
            if not truncated and isinstance(saved.get('content'), list):
                blocks, preview = _clean(saved)
                if not preview and render(blocks, Decimal(elapsed) if elapsed else None) == output:
                    result['content'] = blocks['content']
            if '_meta' in saved:
                result['_meta'] = saved['_meta']
            if not truncated and 'structuredContent' in saved:
                result.setdefault('structuredContent', saved['structuredContent'])
        if display.get('status') == 'failed':
            result['isError'] = True
        elif 'isError' in saved:
            result['isError'] = saved['isError']
    return McpOutput(result, seconds, truncated=truncated)


def parse_resource(name, text):
    """The built-in resource helpers return unframed compact JSON, including empty pages."""
    if name not in _RESOURCE_FIELDS or not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    entries = value.get(_RESOURCE_FIELDS[name])
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        return None
    if name == 'read_mcp_resource':
        if not isinstance(value.get('server'), str) or not isinstance(value.get('uri'), str):
            return None
        if any(not isinstance(entry.get('uri'), str)
               or not isinstance(entry.get('text', entry.get('blob')), str) for entry in entries):
            return None
    else:
        uri = 'uriTemplate' if name == 'list_mcp_resource_templates' else 'uri'
        if any(not isinstance(entry.get(key), str) for entry in entries for key in ('server', 'name', uri)):
            return None
    return value


def render_resource(name, payload):
    text = _json(payload)
    if parse_resource(name, text) is None:
        raise ValueError(f'Invalid resource result for {name}')
    return text


def _duration_ms(seconds):
    if seconds is None:
        return None
    ms = seconds * 1000
    return int(ms) if ms == int(ms) else float(ms)


def _display_duration(display):
    duration = display.get('duration') if isinstance(display, dict) else None
    if isinstance(duration, dict) and type(duration.get('secs')) is int and type(duration.get('nanos')) is int:
        return Decimal(duration['secs']) + Decimal(duration['nanos']).scaleb(-9)
    return None


def _decode_b64(raw, default_mime=None):
    if not isinstance(raw, str):
        return None
    mime = default_mime
    encoded = raw
    if raw[:5].lower() == 'data:':
        header, comma, payload = raw.partition(',')
        if not comma:
            return None
        parts = header[5:].split(';')
        if 'base64' not in [p.lower() for p in parts[1:]]:
            return None
        mime = parts[0].lower() or default_mime
        encoded = payload
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None
    return mime, data


def _extract_app_view(display, *, ctx):
    if not isinstance(display, dict):
        return None
    view = {key: display[key] for key in _APP_VIEW_KEYS if display.get(key) is not None}
    if not any(key in view for key in _APP_VIEW_EXTRA_KEYS):
        return None
    return ctx.opaque(APP_VIEW_FORMAT, view)


def _read_mcp_block(block, *, ctx):
    if not isinstance(block, dict):
        return n.TextPart(text=_json(block))
    kind = block.get('type')
    meta = block.get('_meta') if isinstance(block.get('_meta'), dict) else {}
    if kind == 'text' and isinstance(block.get('text'), str):
        if meta.get('codex/encryptedContent') is True:
            return ctx.opaque(CONTENT_FORMAT, {'encrypted_content': block['text']})
        return n.TextPart(text=block['text'])
    if kind == 'image' and isinstance(block.get('data'), str):
        decoded = _decode_b64(block['data'], block.get('mimeType') or block.get('mime_type'))
        if decoded is not None:
            mime, data = decoded
            detail = meta.get('codex/imageDetail')
            detail = detail if isinstance(detail, str) else None
            return n.ImagePart(mime_type=mime, data=data, detail=detail, size_bytes=len(data))
        ctx.lost.append('Invalid base64 image in Codex MCP result was preserved as raw text')
        return n.TextPart(text=_json(block))
    if kind == 'audio' and isinstance(block.get('data'), str):
        decoded = _decode_b64(block['data'], block.get('mimeType') or block.get('mime_type'))
        if decoded is not None:
            mime, data = decoded
            return n.AudioPart(mime_type=mime, data=data, size_bytes=len(data))
        ctx.lost.append('Invalid base64 audio in Codex MCP result was preserved as raw text')
        return n.TextPart(text=_json(block))
    if kind == 'resource' and isinstance(block.get('resource'), dict):
        res = block['resource']
        uri = res.get('uri')
        if isinstance(uri, str):
            mime = res.get('mimeType') or res.get('mime_type')
            mime = mime if isinstance(mime, str) else None
            if isinstance(res.get('text'), str):
                return n.ResourcePart(uri=uri, mime_type=mime, text=res['text'])
            if isinstance(res.get('blob'), str):
                decoded = _decode_b64(res['blob'], mime)
                if decoded is not None:
                    _, data = decoded
                    return n.ResourcePart(uri=uri, mime_type=mime, data=data, size_bytes=len(data))
                ctx.lost.append(f'Invalid base64 resource blob for {uri} was preserved as raw text')
                return n.TextPart(text=_json(block))
            return n.ResourcePart(uri=uri, mime_type=mime)
    if kind == 'resource_link' and isinstance(block.get('uri'), str):
        mime = block.get('mimeType') or block.get('mime_type')
        return n.ResourceLinkPart(
            uri=block['uri'],
            name=block['name'] if isinstance(block.get('name'), str) else None,
            description=block['description'] if isinstance(block.get('description'), str) else None,
            mime_type=mime if isinstance(mime, str) else None,
        )
    return n.TextPart(text=_json(block))


def _read_wire_blocks(blocks, *, ctx, unwrap_mcp_json=False):
    parts = []
    pending = []

    def flush():
        if pending:
            parts.extend(media.read_parts(pending, ctx=ctx))
            pending.clear()

    for block in blocks:
        if not isinstance(block, dict):
            flush()
            parts.append(n.TextPart(text=_json(block)))
            continue
        kind = block.get('type')
        if kind == 'encrypted_content' and isinstance(block.get('encrypted_content'), str):
            flush()
            parts.append(ctx.opaque(CONTENT_FORMAT, {'encrypted_content': block['encrypted_content']}))
            continue
        if unwrap_mcp_json and kind == 'input_text' and isinstance(block.get('text'), str):
            text = block['text']
            if text.startswith('{'):
                try:
                    value = json.loads(text)
                except (ValueError, RecursionError):
                    value = None
                if isinstance(value, dict) and value.get('type') in ('resource', 'resource_link'):
                    flush()
                    parts.append(_read_mcp_block(value, ctx=ctx))
                    continue
        pending.append(block)
    flush()
    return tuple(parts)


def _read_framed_with_media(raw_output, display, *, ctx):
    """Handle framed MCP block lists that include file_id media references."""
    if not isinstance(raw_output, list) or not raw_output or not isinstance(raw_output[0], dict):
        return None
    header = raw_output[0]
    if header.get('type') != 'input_text' or not isinstance(header.get('text'), str):
        return None
    match = _HEADER.fullmatch(header['text'])
    if not match:
        return None
    seconds = Decimal(match[1]) if match[1] is not None else _display_duration(display)
    cleaned = []
    truncated = False
    for block in raw_output[1:]:
        if isinstance(block, dict) and block.get('type') == 'input_text' and isinstance(block.get('text'), str):
            text = block['text']
            if _OMITTED.fullmatch(text):
                truncated = True
                continue
            if _CUT.search(text) or text.startswith('Truncated tool output:\n'):
                truncated = True
                block = {**block, 'text': _CUT.sub('', text.removeprefix('Truncated tool output:\n'))}
        cleaned.append(block)
    parts = _read_wire_blocks(cleaned, ctx=ctx, unwrap_mcp_json=True)
    saved = display.get('result') if isinstance(display, dict) and isinstance(display.get('result'), dict) else None
    outcome = 'ok'
    if isinstance(display, dict) and display.get('status') == 'failed':
        outcome = 'tool_error'
    elif saved is not None and saved.get('isError') is True:
        outcome = 'tool_error'
    meta = saved.get('_meta') if saved is not None and isinstance(saved.get('_meta'), dict) else None
    structured = saved.get('structuredContent') if saved is not None and not truncated else None
    return parts, seconds, outcome, structured, meta, truncated


def uses_resource_namespace(server):
    return isinstance(server, str) and _sanitize(server) == 'mcp_utils'


def _deferred_resource(call, output, display, ctx):
    # spec_plan.rs gives an MCP server first claim on mcp_utils. Only the
    # built-ins return unframed resource JSON or report another server as
    # the owner of the operation in a matching McpToolCall.
    if call.get('encrypted_function_args') or any(map(uses_resource_namespace, ctx.non_prefixed_servers)):
        return False
    name = call['name']
    body = output.get('output') if output is not None else None
    if display is not None:
        server = display.get('server')
        if (display.get('id') != call.get('call_id') or display.get('tool') != name
                or not isinstance(server, str) or not server or not _is_resource_display(display)):
            return False
        # A prefixed server can itself be named mcp_utils. In that case
        # the display alone cannot distinguish a helper from a server call.
        if not uses_resource_namespace(server):
            return output is None or isinstance(body, str) and not _HEADER.match(body)
    return parse_resource(name, body) is not None


def _is_resource_display(display):
    if not isinstance(display, dict):
        return False
    tool = display.get('tool')
    if tool not in _RESOURCE_FIELDS:
        return False
    if display.get('connectorId') is not None or display.get('appName') is not None:
        return False
    args = display.get('arguments')
    server = display.get('server')
    if tool == 'read_mcp_resource':
        if isinstance(args, dict):
            return (set(args) <= {'server', 'uri', 'environment_id'}
                    and isinstance(args.get('server'), str) and isinstance(args.get('uri'), str)
                    and args['server'] == server)
        if args is None:
            text = _display_result_text(display)
            return text is not None and parse_resource(tool, text) is not None
        return False
    expected = (args.get('server') if isinstance(args, dict) and isinstance(args.get('server'), str)
                and args['server'].strip() else None) or 'codex'
    if args is not None and (not isinstance(args, dict) or not set(args) <= {'server', 'cursor', 'environment_id'}):
        return False
    if server != expected:
        return False
    if isinstance(display.get('error'), dict) or display.get('status') == 'in_progress':
        return True
    text = _display_result_text(display)
    if text is None:
        return False
    return parse_resource(tool, text) is not None or bool(_CUT.search(text)) or text.startswith('Truncated tool output:\n')


def _display_result_text(display):
    saved = display.get('result') if isinstance(display, dict) else None
    if not isinstance(saved, dict):
        return None
    blocks = saved.get('content')
    if not isinstance(blocks, list) or len(blocks) != 1:
        return None
    first = blocks[0]
    if isinstance(first, dict) and first.get('type') == 'text' and isinstance(first.get('text'), str):
        return first['text']
    return None


def _is_valid_json(raw):
    if not isinstance(raw, str):
        return False
    try:
        json.loads(raw)
    except (ValueError, RecursionError):
        return False
    return True


def _parse_json_object(raw):
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _opt_str(mapping, key):
    value = mapping.get(key)
    return value if isinstance(value, str) else None


def _read_resource(name, call_id, args_dict, output, display, *, ctx, paired=False):
    tool_name = _RESOURCE_TOOLS[name]
    env_id = _opt_str(args_dict, 'environment_id') or (_opt_str(display, 'environmentId') if display else None)
    if name == 'list_mcp_resources':
        tool_args = n.McpListResourcesArgs(
            server=_opt_str(args_dict, 'server'),
            cursor=_opt_str(args_dict, 'cursor'),
            environment_id=env_id,
        )
    elif name == 'list_mcp_resource_templates':
        tool_args = n.McpListResourceTemplatesArgs(
            server=_opt_str(args_dict, 'server'),
            cursor=_opt_str(args_dict, 'cursor'),
            environment_id=env_id,
        )
    else:
        tool_args = n.McpReadResourceArgs(
            server=_opt_str(args_dict, 'server') or (_opt_str(display, 'server') if display else None),
            uri=_opt_str(args_dict, 'uri'),
            environment_id=env_id,
        )
    tool_call_entry = n.ToolCall(call_id=call_id, arguments=tool_args)

    if paired and output is None:
        return n.ScriptAction(call=tool_call_entry, result=None)
    if output is None and display is None:
        return n.ScriptAction(call=tool_call_entry, result=None)
    if output is None and display is not None:
        if display.get('status') == 'in_progress' and display.get('result') is None and display.get('error') is None:
            return n.ScriptAction(call=tool_call_entry, result=None)

    raw_text = None
    has_display_error = False
    truncated = False
    if output is not None:
        body = output.get('output')
        if isinstance(body, str):
            raw_text = body
        elif isinstance(body, list):
            if all(isinstance(b, dict) and b.get('type') == 'input_text' and isinstance(b.get('text'), str)
                   for b in body):
                raw_text = ''.join(b['text'] for b in body)
            else:
                parts = _read_wire_blocks(body, ctx=ctx)
                detail = _resource_detail(name, 'raw')
                return n.ScriptAction(call=tool_call_entry,
                                      result=n.ToolResult(call_id=call_id, detail=detail, content=parts))
        else:
            detail = _resource_detail(name, 'raw')
            return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail))
        if isinstance(display, dict) and isinstance(display.get('error'), dict):
            has_display_error = True
    elif display is not None:
        err = display.get('error')
        if isinstance(err, dict) and isinstance(err.get('message'), str):
            raw_text, count = _CUT.subn('', err['message'])
            truncated = bool(count)
            has_display_error = True
        else:
            text = _display_result_text(display)
            if text is None:
                detail = _resource_detail(name, 'raw')
                return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail))
            raw_text = text

    parsed = None if has_display_error else parse_resource(name, raw_text)
    if parsed is not None:
        if name == 'read_mcp_resource' and tool_args.uri is None and isinstance(parsed.get('uri'), str):
            tool_call_entry = n.ToolCall(
                call_id=call_id,
                arguments=n.McpReadResourceArgs(server=tool_args.server, uri=parsed['uri'],
                                                environment_id=tool_args.environment_id),
            )
        return n.ScriptAction(call=tool_call_entry, result=_build_resource_result(name, call_id, parsed, ctx=ctx))

    if raw_text is None:
        detail = _resource_detail(name, 'raw')
        return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail))

    if _CUT.search(raw_text) or raw_text.startswith('Truncated tool output:\n'):
        truncated = True
    is_error = (has_display_error
                or (isinstance(display, dict) and display.get('status') == 'failed')
                or raw_text.startswith(_RESOURCE_ERROR_PREFIXES))
    outcome = 'error' if is_error else 'raw'
    detail = _resource_detail(name, outcome, truncated=True if truncated else None)
    content = (n.TextPart(text=raw_text),) if raw_text else ()
    return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail, content=content))


def _resource_detail(name, outcome, *, truncated=None):
    if name == 'list_mcp_resources':
        return n.McpListResourcesDetail(outcome=outcome)
    if name == 'list_mcp_resource_templates':
        return n.McpListResourceTemplatesDetail(outcome=outcome)
    return n.McpReadResourceDetail(outcome=outcome, truncated=truncated)


def _build_resource_result(name, call_id, parsed, *, ctx):
    if name == 'list_mcp_resources':
        items = tuple(
            n.McpResourceInfo(
                uri=entry['uri'],
                server=_opt_str(entry, 'server'),
                name=_opt_str(entry, 'name'),
                description=_opt_str(entry, 'description'),
                mime_type=_opt_str(entry, 'mimeType'),
                title=_opt_str(entry, 'title'),
                size=entry['size'] if type(entry.get('size')) is int else None,
            )
            for entry in parsed['resources']
        )
        extras = {k: parsed[k] for k in ('deferredServers', 'environment_id') if k in parsed}
        native = ctx.opaque(RESOURCE_NATIVE_FORMAT, extras) if extras else None
        detail = n.McpListResourcesDetail(
            outcome='ok',
            resources=items,
            next_cursor=_opt_str(parsed, 'nextCursor'),
        )
        return n.ToolResult(call_id=call_id, detail=detail, native=native)

    if name == 'list_mcp_resource_templates':
        items = tuple(
            n.McpResourceTemplate(
                uri_template=entry['uriTemplate'],
                server=_opt_str(entry, 'server'),
                name=_opt_str(entry, 'name'),
                title=_opt_str(entry, 'title'),
                description=_opt_str(entry, 'description'),
                mime_type=_opt_str(entry, 'mimeType'),
            )
            for entry in parsed['resourceTemplates']
        )
        extras = {k: parsed[k] for k in ('deferredServers', 'environment_id') if k in parsed}
        native = ctx.opaque(RESOURCE_NATIVE_FORMAT, extras) if extras else None
        detail = n.McpListResourceTemplatesDetail(
            outcome='ok',
            templates=items,
            next_cursor=_opt_str(parsed, 'nextCursor'),
        )
        return n.ToolResult(call_id=call_id, detail=detail, native=native)

    parts = []
    for entry in parsed['contents']:
        uri = entry['uri']
        mime = _opt_str(entry, 'mimeType')
        if isinstance(entry.get('text'), str):
            parts.append(n.ResourcePart(uri=uri, mime_type=mime, text=entry['text']))
        elif isinstance(entry.get('blob'), str):
            decoded = _decode_b64(entry['blob'], mime)
            if decoded is not None:
                _, data = decoded
                parts.append(n.ResourcePart(uri=uri, mime_type=mime, data=data, size_bytes=len(data)))
            else:
                ctx.lost.append(f'Invalid base64 blob for MCP resource {uri} was preserved as raw text')
                parts.append(n.ResourcePart(uri=uri, mime_type=mime, text=entry['blob']))
    meta = parsed.get('_meta') if isinstance(parsed.get('_meta'), dict) else None
    detail = n.McpReadResourceDetail(outcome='ok', meta=meta)
    return n.ToolResult(call_id=call_id, detail=detail, content=tuple(parts))


def read(call, output, item, *, ctx) -> n.ScriptAction | None:
    """Read a Codex MCP tool call or MCP resource helper into normalized form."""
    disp = display_item(item) if isinstance(item, dict) else None

    if call is None:
        if disp is None:
            return None
        call_id = _opt_str(disp, 'id')
        if not call_id:
            return None
        if _is_resource_display(disp):
            args_dict = disp['arguments'] if isinstance(disp.get('arguments'), dict) else {}
            return _read_resource(disp['tool'], call_id, args_dict, None, disp, ctx=ctx)
        binding = identify(None, None, disp)
        if binding is None:
            return None
        return _read_mcp_call(None, call_id, binding, None, disp, ctx=ctx)

    if not isinstance(call, dict) or call.get('type') != 'function_call':
        return None
    name = call.get('name')
    namespace = call.get('namespace')
    call_id = _opt_str(call, 'call_id') or (_opt_str(disp, 'id') if disp else None)
    if not call_id:
        return None

    if isinstance(name, str) and name in _RESOURCE_FIELDS and (
            namespace in (None, '', 'functions') or
            namespace == 'mcp_utils' and _deferred_resource(call, output, disp, ctx)):
        args_dict = _parse_json_object(call.get('arguments'))
        if not args_dict and disp and isinstance(disp.get('arguments'), dict):
            args_dict = disp['arguments']
        return _read_resource(name, call_id, args_dict, output, disp, ctx=ctx, paired=True)

    binding = identify(namespace, name, disp, non_prefixed_servers=getattr(ctx, 'non_prefixed_servers', ()))
    if binding is None:
        return None
    return _read_mcp_call(call, call_id, binding, output, disp, ctx=ctx)


def _read_mcp_call(call, call_id, binding, output, disp, *, ctx):
    try:
        arg_fields = argument_fields(call or {}, disp)
    except ValueError:
        ctx.lost.append('Invalid Codex encrypted MCP arguments were omitted')
        arg_fields = {}

    arguments_opaque = None
    if 'arguments_opaque' in arg_fields:
        arguments_opaque = ctx.opaque(ARGUMENTS_FORMAT, json.loads(arg_fields['arguments_opaque'].decode('utf-8')))

    tool_call_entry = n.ToolCall(
        call_id=call_id,
        arguments=n.McpCallArgs(
            server=binding.server,
            tool=binding.tool,
            arguments=arg_fields.get('arguments'),
            raw_arguments=arg_fields.get('raw_arguments'),
            arguments_opaque=arguments_opaque,
            environment_id=binding.environment_id,
            connector_id=binding.connector_id,
            connector_name=binding.app_name,
        ),
    )

    # Paired call with no output: leave result None for unanswered or interrupted handling.
    if call is not None and output is None:
        return n.ScriptAction(call=tool_call_entry, result=None)
    # Standalone display item still in progress.
    if call is None and disp is not None and disp.get('status') == 'in_progress' and disp.get('result') is None and disp.get('error') is None:
        return n.ScriptAction(call=tool_call_entry, result=None)

    app_view = _extract_app_view(disp, ctx=ctx)
    raw_output = output.get('output') if isinstance(output, dict) else None
    parsed = parse(raw_output, disp)

    if parsed is not None:
        duration_ms = _duration_ms(parsed.wall_time_seconds)
        truncated = True if parsed.truncated else None
        if parsed.error is not None:
            detail = n.McpCallDetail(outcome='error', duration_ms=duration_ms, truncated=truncated, app_view=app_view)
            content = (n.TextPart(text=parsed.error),) if parsed.error else ()
            return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail, content=content))
        res = parsed.result
        raw_blocks = res.get('content', ())
        if (disp is None and res.get('structuredContent') is None and len(raw_blocks) == 1
                and isinstance(raw_blocks[0], dict) and raw_blocks[0].get('type') == 'text'
                and isinstance(raw_blocks[0].get('text'), str)
                and not (isinstance(raw_blocks[0].get('_meta'), dict)
                         and raw_blocks[0]['_meta'].get('codex/encryptedContent') is True)
                and raw_blocks[0]['text'].startswith('tool call error:')):
            detail = n.McpCallDetail(outcome='error', duration_ms=duration_ms, truncated=truncated, app_view=app_view)
            return n.ScriptAction(call=tool_call_entry,
                                  result=n.ToolResult(call_id=call_id, detail=detail,
                                                      content=(n.TextPart(text=raw_blocks[0]['text']),)))
        parts = tuple(_read_mcp_block(block, ctx=ctx) for block in raw_blocks)
        outcome = 'tool_error' if res.get('isError') is True else 'ok'
        meta = res.get('_meta') if isinstance(res.get('_meta'), dict) else None
        detail = n.McpCallDetail(
            outcome=outcome,
            duration_ms=duration_ms,
            structured_content=res.get('structuredContent'),
            meta=meta,
            app_view=app_view,
            truncated=truncated,
        )
        return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail, content=parts))

    framed = _read_framed_with_media(raw_output, disp, ctx=ctx)
    if framed is not None:
        parts, seconds, outcome, structured, meta, truncated = framed
        detail = n.McpCallDetail(
            outcome=outcome,
            duration_ms=_duration_ms(seconds),
            structured_content=structured,
            meta=meta,
            app_view=app_view,
            truncated=True if truncated else None,
        )
        return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail, content=parts))

    # Unframed transport/admission failure (AbortedToolOutput / RespondToModel).
    disp_err = disp.get('error') if isinstance(disp, dict) else None
    disp_msg = disp_err.get('message') if isinstance(disp_err, dict) and isinstance(disp_err.get('message'), str) else None
    disp_failed = isinstance(disp, dict) and disp.get('status') == 'failed' and disp.get('result') is None
    if disp_msg is not None or disp_failed:
        cleaned_disp, disp_cut = _CUT.subn('', disp_msg) if disp_msg is not None else ('', 0)
        if isinstance(raw_output, str) and raw_output:
            err_text, raw_cut = _CUT.subn('', raw_output)
            truncated = True if raw_cut else None
        else:
            err_text = cleaned_disp
            truncated = True if disp_cut else None
        detail = n.McpCallDetail(
            outcome='error', duration_ms=_duration_ms(_display_duration(disp)),
            truncated=truncated, app_view=app_view,
        )
        content = (n.TextPart(text=err_text),) if err_text else ()
        return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail, content=content))
    if isinstance(raw_output, str) and raw_output.startswith(_MCP_ERROR_PREFIXES):
        err_text, raw_cut = _CUT.subn('', raw_output)
        detail = n.McpCallDetail(
            outcome='error', duration_ms=_duration_ms(_display_duration(disp)),
            truncated=True if raw_cut else None, app_view=app_view,
        )
        return n.ScriptAction(call=tool_call_entry,
                              result=n.ToolResult(call_id=call_id, detail=detail, content=(n.TextPart(text=err_text),)))

    # Identifiable MCP tool with unknown/unframed output: preserve as raw.
    if isinstance(raw_output, str):
        content = (n.TextPart(text=raw_output),) if raw_output else ()
    elif isinstance(raw_output, list):
        content = _read_wire_blocks(raw_output, ctx=ctx)
    else:
        content = ()
    detail = n.McpCallDetail(outcome='raw', duration_ms=_duration_ms(_display_duration(disp)), app_view=app_view)
    return n.ScriptAction(call=tool_call_entry, result=n.ToolResult(call_id=call_id, detail=detail, content=content))


def _join_text(parts):
    return '\n'.join(part.text for part in parts if isinstance(part, n.TextPart))


def _write_raw_parts(parts, *, ctx):
    blocks = []
    pending = []

    def flush():
        if pending:
            blocks.extend(media.write_parts(tuple(pending), ctx=ctx))
            pending.clear()

    for part in parts:
        if isinstance(part, n.OpaquePayload):
            flush()
            if part.format == CONTENT_FORMAT and ctx.matches(part):
                try:
                    decoded = part.to_json()
                except (ValueError, UnicodeDecodeError):
                    decoded = None
                if isinstance(decoded, dict) and isinstance(decoded.get('encrypted_content'), str):
                    blocks.append({'type': 'encrypted_content', 'encrypted_content': decoded['encrypted_content']})
                    continue
                ctx.lost.append('Encrypted MCP result block was omitted because the stored payload was invalid')
            else:
                ctx.lost.append('Encrypted MCP result block was omitted because the format, Codex account or provider was unverified')
            blocks.append({'type': 'input_text', 'text': _LOST_ENCRYPTED_RESULT})
            continue
        pending.append(part)
    flush()
    return blocks


def _requires_direct_wire(blocks):
    return isinstance(blocks, list) and any(
        isinstance(b, dict) and (b.get('type') == 'encrypted_content' or b.get('file_id') is not None)
        for b in blocks
    )


def _raw_blocks_to_nested(wire_blocks, *, ctx):
    """Convert raw wire input blocks into a CallToolResult for Code Mode content() emission."""
    content = []
    for block in wire_blocks:
        kind = block.get('type') if isinstance(block, dict) else None
        if kind == 'input_text' and isinstance(block.get('text'), str):
            content.append({'type': 'text', 'text': block['text']})
        elif kind == 'input_image':
            url = block.get('image_url')
            if isinstance(url, str) and url[:5].lower() == 'data:':
                mime, sep, encoded = url[5:].partition(';base64,')
                if sep:
                    entry = {'type': 'image', 'data': encoded, 'mimeType': mime}
                    if block.get('detail') is not None:
                        entry['_meta'] = {'codex/imageDetail': block['detail']}
                    content.append(entry)
                    continue
            ctx.lost.append('Raw MCP image file reference cannot be embedded in Codex Code Mode')
            content.append({'type': 'text', 'text': media.omission_text('image/png', missing=True)})
        elif kind == 'input_audio':
            url = block.get('audio_url')
            if isinstance(url, str) and url[:5].lower() == 'data:':
                mime, sep, encoded = url[5:].partition(';base64,')
                if sep:
                    content.append({'type': 'audio', 'data': encoded, 'mimeType': mime})
                    continue
            ctx.lost.append('Raw MCP audio file reference cannot be embedded in Codex Code Mode')
            content.append({'type': 'text', 'text': media.omission_text('audio/wav', missing=True)})
    return {'content': content}


def _write_mcp_part(part, *, ctx):
    if isinstance(part, n.TextPart):
        return [{'type': 'text', 'text': part.text}]
    if isinstance(part, n.OpaquePayload):
        if part.format == CONTENT_FORMAT and ctx.matches(part):
            try:
                decoded = part.to_json()
            except (ValueError, UnicodeDecodeError):
                decoded = None
            if isinstance(decoded, dict) and isinstance(decoded.get('encrypted_content'), str):
                return [{'type': 'text', 'text': decoded['encrypted_content'],
                         '_meta': {'codex/encryptedContent': True}}]
            ctx.lost.append('Encrypted MCP result block was omitted because the stored payload was invalid')
        else:
            ctx.lost.append('Encrypted MCP result block was omitted because the format, Codex account or provider was unverified')
        return [{'type': 'text', 'text': _LOST_ENCRYPTED_RESULT}]
    if isinstance(part, n.ResourcePart):
        res = {'uri': part.uri}
        if part.mime_type is not None:
            res['mimeType'] = part.mime_type
        if part.text is not None:
            res['text'] = part.text
        elif part.data is not None:
            res['blob'] = base64.b64encode(part.data).decode('ascii')
        else:
            ctx.lost.append(f'Embedded MCP resource {part.uri} had no inline content')
            res['text'] = media.omission_text(part.mime_type or 'application/octet-stream',
                                              path=part.path, missing=True)
        return [{'type': 'resource', 'resource': res}]
    if isinstance(part, n.ResourceLinkPart):
        link = {'type': 'resource_link', 'uri': part.uri, 'name': part.name if part.name is not None else part.uri}
        if part.description is not None:
            link['description'] = part.description
        if part.mime_type is not None:
            link['mimeType'] = part.mime_type
        return [link]
    # ImagePart, AudioPart, FilePart: delegate resizing, limits, and omissions to media.write_parts.
    converted = media.write_parts((part,), ctx=ctx)
    blocks = []
    for block in converted:
        kind = block.get('type')
        if kind == 'input_text' and isinstance(block.get('text'), str):
            blocks.append({'type': 'text', 'text': block['text']})
        elif kind == 'input_image':
            url = block.get('image_url')
            if isinstance(url, str) and url[:5].lower() == 'data:':
                mime, sep, encoded = url[5:].partition(';base64,')
                if sep:
                    out = {'type': 'image', 'data': encoded, 'mimeType': mime}
                    if block.get('detail') is not None:
                        out['_meta'] = {'codex/imageDetail': block['detail']}
                    blocks.append(out)
                    continue
            ctx.lost.append('MCP image file reference could not be embedded inline')
            blocks.append({'type': 'text', 'text': media.omission_text(
                getattr(part, 'mime_type', None) or 'image/png', path=getattr(part, 'path', None), missing=True)})
        elif kind == 'input_audio':
            url = block.get('audio_url')
            if isinstance(url, str) and url[:5].lower() == 'data:':
                mime, sep, encoded = url[5:].partition(';base64,')
                if sep:
                    blocks.append({'type': 'audio', 'data': encoded, 'mimeType': mime})
                    continue
            ctx.lost.append('MCP audio file reference could not be embedded inline')
            blocks.append({'type': 'text', 'text': media.omission_text(
                getattr(part, 'mime_type', None) or 'audio/wav', path=getattr(part, 'path', None), missing=True)})
    return blocks


def _native(**kwargs):
    from .context import Native
    return Native(**kwargs)


def _write_mcp_call(call, result, *, ctx):
    args = call.arguments
    if not isinstance(args.server, str) or not args.server or not isinstance(args.tool, str) or not args.tool:
        return None
    binding = Tool(args.server, args.tool, args.connector_id, args.connector_name, args.environment_id)
    bound = getattr(ctx, 'mcp_names', None)
    if isinstance(bound, dict) and binding in bound:
        namespace, name = bound[binding]
    else:
        namespace, name = callable_names(
            [binding],
            prefix=getattr(ctx.target, 'mcp_prefix', True),
            non_prefixed_servers=getattr(ctx.target, 'non_prefixed_servers', ()),
            environment_qualified=bool(args.environment_id),
        )[binding]

    if args.arguments_opaque is not None:
        restored = restore_arguments(
            args.arguments_opaque.data,
            source_format=args.arguments_opaque.format,
            source_harness=args.arguments_opaque.harness,
            source_provider=args.arguments_opaque.provider,
            source_account=args.arguments_opaque.account,
            provider=ctx.provider,
            account=ctx.account,
            lost=ctx.lost,
        )
        if 'encrypted_function_args' in restored:
            call_payload = {
                'type': 'function_call',
                'name': name,
                'namespace': namespace,
                'call_id': call.call_id,
                'arguments': restored['arguments'],
                'encrypted_function_args': restored['encrypted_function_args'],
            }
            disp_args = None
        else:
            call_payload = tool_call(name, {}, call.call_id, namespace=namespace)
            disp_args = {}
    elif args.raw_arguments is not None:
        call_payload = {
            'type': 'function_call',
            'name': name,
            'namespace': namespace,
            'call_id': call.call_id,
            'arguments': args.raw_arguments,
        }
        disp_args = None
    elif args.arguments is not None:
        disp_args = dict(args.arguments)
        call_payload = tool_call(name, disp_args, call.call_id, namespace=namespace)
    else:
        disp_args = {}
        call_payload = tool_call(name, {}, call.call_id, namespace=namespace)

    if (result and result.interruption and args.server == _APPS and result.native
            and result.native.harness == 'codex' and result.native.format == 'codex-interruption'
            and isinstance(info := result.native.to_json(), dict) and info.get('form') == 'mcp_subagent_approval'):
        # A nested action is written as its display item alone.
        item = display_items.mcp(call.call_id, args.server, args.tool, disp_args,
                                 error=interruptions.MCP_SUBAGENT_APPROVAL, duration_ms=0,
                                 environment_id=args.environment_id,
                                 app_view={'connectorId': args.connector_id, 'appName': args.connector_name})
        return (_native(call=call_payload, item=item),)
    if result is None or result.detail is None:
        return (_native(call=call_payload),)

    detail = result.detail
    wall_time_ms = detail.duration_ms if detail.duration_ms is not None and detail.duration_ms >= 0 else None
    wall_time_seconds = Decimal(str(wall_time_ms)) / Decimal(1000) if wall_time_ms is not None else None
    valid_json_args = args.raw_arguments is None or _is_valid_json(args.raw_arguments)
    use_script = bool(valid_json_args and ctx.target is not None and ctx.target.use_script(call_payload, binding=binding))

    app_view = {}
    if detail.app_view is not None:
        if detail.app_view.format == APP_VIEW_FORMAT and ctx.matches(detail.app_view):
            try:
                decoded = detail.app_view.to_json()
            except (ValueError, UnicodeDecodeError):
                decoded = None
            if isinstance(decoded, dict):
                app_view.update(decoded)
        elif detail.app_view.harness == 'codex':
            ctx.lost.append('MCP app widget view was omitted because the Codex account or provider did not match')
    if args.connector_id is not None:
        app_view.setdefault('connectorId', args.connector_id)
    if args.connector_name is not None:
        app_view.setdefault('appName', args.connector_name)
    app_view = app_view or None

    if detail.outcome == 'raw':
        if len(result.content) == 1 and isinstance(result.content[0], n.TextPart):
            raw_out = result.content[0].text
            nested = None
        elif result.content:
            raw_out = _write_raw_parts(result.content, ctx=ctx)
            nested = (_raw_blocks_to_nested(raw_out, ctx=ctx)
                      if use_script and not _requires_direct_wire(raw_out) else None)
        else:
            raw_out = ''
            nested = None
        return (_native(call=call_payload, output=raw_out, nested=nested, wall_time_ms=wall_time_ms),)

    if detail.outcome == 'error':
        err_text = _join_text(result.content) or 'MCP tool call failed'
        item = display_items.mcp(
            call.call_id, args.server, args.tool, disp_args, error=err_text,
            duration_ms=wall_time_ms, environment_id=args.environment_id, app_view=app_view,
        )
        return (_native(call=call_payload, output=err_text, item=item, wall_time_ms=wall_time_ms),)

    if detail.outcome == 'backgrounded':
        text = _join_text(result.content)
        if not text:
            text = f'MCP tool call still running (task {detail.task_id})' if detail.task_id else 'MCP tool call still running'
        if any(value is not None for value in (detail.task_id, detail.server_task_id, detail.server_note, detail.log_path)):
            ctx.lost.append('MCP background task handle is not native to Codex')
        call_result = {'content': [{'type': 'text', 'text': text}]}
        wire_output = render(call_result, wall_time_seconds)
        item = display_items.mcp(
            call.call_id, args.server, args.tool, disp_args, result=call_result,
            duration_ms=wall_time_ms, environment_id=args.environment_id, app_view=app_view,
        )
        return (_native(call=call_payload, output=wire_output, nested=call_result if use_script else None,
                        item=item, wall_time_ms=wall_time_ms),)

    if detail.saved_path is not None:
        ctx.lost.append('MCP spilled result file path is not native to Codex')

    blocks = []
    for part in result.content:
        blocks.extend(_write_mcp_part(part, ctx=ctx))

    call_result = {'content': blocks}
    if detail.structured_content is not None:
        call_result['structuredContent'] = detail.structured_content
    if detail.meta is not None:
        call_result['_meta'] = dict(detail.meta)
    if detail.outcome == 'tool_error':
        call_result['isError'] = True

    has_encrypted = any(
        isinstance(b, dict) and b.get('type') == 'text'
        and isinstance(b.get('_meta'), dict) and b['_meta'].get('codex/encryptedContent') is True
        for b in blocks
    )
    wire_output = render(call_result, wall_time_seconds)
    item = display_items.mcp(
        call.call_id, args.server, args.tool, disp_args, result=call_result,
        duration_ms=wall_time_ms, environment_id=args.environment_id, app_view=app_view,
    )
    nested = call_result if use_script and not has_encrypted else None
    return (_native(call=call_payload, output=wire_output, nested=nested, item=item, wall_time_ms=wall_time_ms),)


def _write_resource(call, result, *, ctx):
    args = call.arguments
    tool = call.tool
    if tool == 'mcp_list_resources':
        native_name = 'list_mcp_resources'
        args_dict = {k: v for k, v in (('server', args.server), ('cursor', args.cursor),
                                       ('environment_id', args.environment_id)) if v is not None}
    elif tool == 'mcp_list_resource_templates':
        native_name = 'list_mcp_resource_templates'
        args_dict = {k: v for k, v in (('server', args.server), ('cursor', args.cursor),
                                       ('environment_id', args.environment_id)) if v is not None}
    elif tool == 'mcp_read_resource':
        if not args.server or not args.uri:
            return None
        native_name = 'read_mcp_resource'
        args_dict = {'server': args.server, 'uri': args.uri}
        if args.environment_id is not None:
            args_dict['environment_id'] = args.environment_id
    else:
        return None

    namespace = ctx.target.resource_namespace if ctx.target else None
    if namespace and any(bound == namespace for bound, _ in ctx.mcp_names.values()):
        namespace = None
    call_payload = tool_call(native_name, args_dict, call.call_id, namespace=namespace)
    if result is None or result.detail is None:
        return (_native(call=call_payload),)

    detail = result.detail
    disp_server = args.server or 'codex'

    if detail.outcome == 'raw':
        raw_text = _join_text(result.content)
        return (_native(call=call_payload, output=raw_text),)

    if detail.outcome == 'error':
        err_text = _join_text(result.content) or f'{native_name} failed'
        item = display_items.mcp(call.call_id, disp_server, native_name, args_dict, error=err_text,
                                 environment_id=args.environment_id)
        return (_native(call=call_payload, output=err_text, item=item),)

    extras = {}
    if result.native is not None and result.native.format == RESOURCE_NATIVE_FORMAT and result.native.harness == 'codex':
        try:
            decoded = result.native.to_json()
            if isinstance(decoded, dict):
                extras = decoded
        except (ValueError, UnicodeDecodeError):
            pass

    if native_name == 'list_mcp_resources':
        entries = []
        for res in detail.resources:
            entry = {'server': res.server or disp_server, 'uri': res.uri,
                     'name': res.name if res.name is not None else res.uri}
            if res.title is not None:
                entry['title'] = res.title
            if res.description is not None:
                entry['description'] = res.description
            if res.mime_type is not None:
                entry['mimeType'] = res.mime_type
            if res.size is not None:
                entry['size'] = res.size
            entries.append(entry)
        body = {'resources': entries}
        if args.server is not None:
            body['server'] = args.server
        if args.environment_id is not None:
            body['environment_id'] = args.environment_id
        elif 'environment_id' in extras:
            body['environment_id'] = extras['environment_id']
        if detail.next_cursor is not None:
            body['nextCursor'] = detail.next_cursor
        if 'deferredServers' in extras:
            body['deferredServers'] = extras['deferredServers']
    elif native_name == 'list_mcp_resource_templates':
        entries = []
        for tpl in detail.templates:
            entry = {'server': tpl.server or disp_server, 'uriTemplate': tpl.uri_template,
                     'name': tpl.name if tpl.name is not None else tpl.uri_template}
            if tpl.title is not None:
                entry['title'] = tpl.title
            if tpl.description is not None:
                entry['description'] = tpl.description
            if tpl.mime_type is not None:
                entry['mimeType'] = tpl.mime_type
            entries.append(entry)
        body = {'resourceTemplates': entries}
        if args.server is not None:
            body['server'] = args.server
        if args.environment_id is not None:
            body['environment_id'] = args.environment_id
        elif 'environment_id' in extras:
            body['environment_id'] = extras['environment_id']
        if detail.next_cursor is not None:
            body['nextCursor'] = detail.next_cursor
        if 'deferredServers' in extras:
            body['deferredServers'] = extras['deferredServers']
    else:
        if detail.saved_path is not None:
            ctx.lost.append('MCP resource spilled file path is not native to Codex')
        contents = []
        for part in result.content:
            if isinstance(part, n.ResourcePart):
                entry = {'uri': part.uri}
                if part.mime_type is not None:
                    entry['mimeType'] = part.mime_type
                if part.text is not None:
                    entry['text'] = part.text
                elif part.data is not None:
                    entry['blob'] = base64.b64encode(part.data).decode('ascii')
                else:
                    ctx.lost.append(f'MCP resource {part.uri} had no inline content')
                    entry['text'] = media.omission_text(part.mime_type or 'application/octet-stream',
                                                        path=part.path, missing=True)
                contents.append(entry)
            elif isinstance(part, n.TextPart):
                contents.append({'uri': args.uri, 'text': part.text})
        body = {'server': args.server, 'uri': args.uri, 'contents': contents}
        if args.environment_id is not None:
            body['environment_id'] = args.environment_id
        if detail.meta is not None:
            body['_meta'] = dict(detail.meta)

    text = render_resource(native_name, body)
    item = display_items.mcp(
        call.call_id, disp_server, native_name, args_dict,
        result={'content': [{'type': 'text', 'text': text}]},
        environment_id=args.environment_id,
    )
    return (_native(call=call_payload, output=text, item=item),)


def write(call, result, *, ctx) -> tuple['Native', ...] | None:
    """Write normalized mcp_call or Codex MCP resource helpers into native Codex items."""
    if call.tool == 'mcp_call':
        return _write_mcp_call(call, result, ctx=ctx)
    if call.tool in ('mcp_list_resources', 'mcp_read_resource', 'mcp_list_resource_templates'):
        return _write_resource(call, result, ctx=ctx)
    return None
