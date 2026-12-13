"""Codex Code Mode's native exec/wait payloads and JavaScript bridge.

Only the outer script and its printed output appear in model history. Display
events are projected separately, without interpreting historical JavaScript.
"""
from dataclasses import dataclass, replace
import json
import re

_PRAGMA = '// @exec:'
_MAX_SAFE_INTEGER = (1 << 53) - 1
_HEADER = re.compile(
    r'Script (?:(completed|terminated|failed)|running with cell ID ([^\r\n]+))\n'
    r'(?:Wall time ([0-9]{1,20})\.([0-9]{1,3}) seconds'
    r'( \(code-mode [0-9]+\.[0-9]{3} seconds; overhead -?[0-9]+\.[0-9]{3} seconds\))?\n)?'
    r'Output:\n'
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def _object(text):
    if isinstance(text, str):
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            return None
        if isinstance(value, dict):
            return value
    return None


def parse_exec_source(text):
    """Retain unrecognized directives as JS, and a valid first line for exact replay."""
    line, _, code = text.partition('\n')
    first = line.lstrip()
    if first.startswith(_PRAGMA) and code.strip():
        fields = _object(first[len(_PRAGMA):])
        if (fields is not None and fields.keys() <= {'yield_time_ms', 'max_output_tokens'}
                and all(n is None or type(n) is int and 0 <= n <= _MAX_SAFE_INTEGER
                        for n in fields.values())):
            return {'source': code, 'pragma': line, **fields}
    return {'source': text}


def exec_call(call_id, source, *, yield_time_ms=None, max_output_tokens=None, pragma=None):
    if pragma is None:
        options = {'yield_time_ms': yield_time_ms, 'max_output_tokens': max_output_tokens}
        fields = {k: v for k, v in options.items() if v is not None}
        if fields:
            pragma = _PRAGMA + ' ' + _json(fields)
    if pragma is not None:
        source = pragma + '\n' + source
    return {'type': 'custom_tool_call', 'name': 'exec', 'call_id': call_id, 'input': source}


def parse_wait(payload):
    """Return native arguments or None for a malformed or unrelated historical call."""
    if (payload.get('type') != 'function_call' or payload.get('name') != 'wait'
            or payload.get('namespace') not in (None, '', 'functions')):
        return None
    args = _object(payload.get('arguments'))
    if not args or not isinstance(args.get('cell_id'), str) or type(args.get('terminate', False)) is not bool:
        return None
    for key in ('yield_time_ms', 'max_tokens'):
        if key not in args or key == 'max_tokens' and args[key] is None:
            continue
        if type(args[key]) is not int or not 0 <= args[key] < 1 << 64:
            return None
    return {k: v for k, v in args.items() if k in ('cell_id', 'yield_time_ms', 'max_tokens', 'terminate')}


def wait_call(call_id, cell_id, *, yield_time_ms=None, max_tokens=None, terminate=None):
    values = {'cell_id': cell_id, 'yield_time_ms': yield_time_ms, 'max_tokens': max_tokens, 'terminate': terminate}
    return {'type': 'function_call', 'name': 'wait', 'call_id': call_id,
            'arguments': _json({k: v for k, v in values.items() if v is not None})}


def _text(text):
    return {'type': 'input_text', 'text': text}


def parse_output(output):
    """Separate a cell header from ordered output blocks. Leave unframed results to the caller."""
    if isinstance(output, str):
        first = output
    elif isinstance(output, list) and output and isinstance(output[0], dict) and output[0].get('type') == 'input_text':
        first = output[0].get('text')
    else:
        return None
    match = _HEADER.match(first) if isinstance(first, str) else None
    if not match:
        return None
    status, cell_id, seconds, fraction, overhead = match.groups()
    parts = output[1:] if isinstance(output, list) else []
    if len(first) > match.end():
        parts.insert(0, _text(first[match.end():]))
    parsed = {'outcome': status or 'running', 'content': parts}
    if cell_id is not None:
        parsed['cell_id'] = cell_id
    if seconds is not None:
        parsed['wall_time_ms'] = int(seconds) * 1000 + int(fraction.ljust(3, '0'))
    if overhead:
        parsed['overhead'] = overhead
    return parsed


def cell_output(call_id, content=(), *, wait=False, outcome='completed', wall_time_ms=None, cell_id=None,
                overhead=None):
    """Return a native output payload. An imported action can have no recorded time."""
    if outcome == 'running':
        if not cell_id:
            raise ValueError('A running Codex script needs a cell ID')
        status = 'running with cell ID ' + cell_id
    elif outcome in ('completed', 'terminated', 'failed'):
        status = outcome
    else:
        raise ValueError('Unknown Codex script status')
    header = f'Script {status}\n'
    if wall_time_ms is not None:
        if overhead:
            header += f'Wall time {wall_time_ms / 1000:.3f} seconds{overhead}\n'
        else:
            tenths = int((wall_time_ms + 50) // 100)
            header += f'Wall time {tenths // 10}.{tenths % 10} seconds\n'
    header += 'Output:\n'
    # function_tool_response collapses a lone text block to a string.
    body = [_text(header), *content] if content else header
    return {'type': 'function_call_output' if wait else 'custom_tool_call_output', 'call_id': call_id,
            'output': body}


def _identifier(namespace, name):
    # codex_tools::code_mode_name_for_tool_name, then normalize_code_mode_identifier.
    if namespace and namespace != 'functions':
        joiner = '' if namespace.endswith('_') or name.startswith('_') else '__'
        name = namespace + joiner + name
    return re.sub(r'^[0-9]|[^a-zA-Z0-9_$]', '_', name) or '_'


def _invocation(call):
    if call.get('encrypted_function_args'):
        raise ValueError('Encrypted Codex arguments require a direct function call')
    kind = call['type']
    if kind == 'custom_tool_call':
        args = call['input']
    elif kind == 'function_call':
        args = json.loads(call['arguments'])
    elif kind == 'tool_search_call':
        args = call['arguments']
    else:
        raise ValueError('A Codex cell needs a nestable tool call')
    name = 'tool_search' if kind == 'tool_search_call' else call['name']
    identifier = _identifier(call.get('namespace'), name)
    if identifier in ('exec', 'wait'):
        raise ValueError('Codex cell controls cannot be nested')
    literal = _json(args)
    # In JS object literals __proto__ changes the prototype instead of setting a field.
    if '"__proto__":' in literal:
        literal = f'JSON.parse({_json(literal)})'
    return f'await tools.{identifier}({literal})'


def _printed(value):
    if isinstance(value, str):
        return value
    return _json(value)


def _mcp_block(block):
    """Mirror the content() helper for a JS-visible MCP block."""
    kind = block.get('type')
    metadata = block.get('_meta')
    if not isinstance(metadata, dict):
        metadata = {}
    if kind == 'text':
        if metadata.get('codex/encryptedContent') is True:
            raise ValueError('The Codex content() helper cannot emit an encrypted MCP block')
        return _text(block['text'])
    if kind in ('image', 'audio'):
        data = block['data']
        if data[:5].lower() != 'data:':
            mime = block.get('mimeType') or block.get('mime_type') or 'application/octet-stream'
            data = f'data:{mime};base64,{data}'
        if kind == 'audio':
            return {'type': 'input_audio', 'audio_url': data}
        detail = metadata.get('codex/imageDetail')
        if detail not in ('auto', 'low', 'high', 'original'):
            detail = 'high'
        return {'type': 'input_image', 'image_url': data, 'detail': detail}
    return _text(_json(block))


def one_call(call_payload, nested_result, *, wall_time_ms=None, is_mcp=False):
    """Frame one already-routed native call and its JS-visible return value.

    The caller supplies the handler's typed result, e.g. the PTY result object,
    never the header-formatted output of a direct exec_command.
    """
    invoke = _invocation(call_payload)
    if isinstance(nested_result, list) and any(
            isinstance(p, dict) and p.get('type') in ('input_text', 'input_image', 'input_audio', 'encrypted_content')
            for p in nested_result):
        raise ValueError('Direct response content blocks cannot be printed as a JS return value')
    if isinstance(nested_result, dict) and nested_result.get('file_id'):
        raise ValueError('Code Mode needs inline media')
    name = call_payload.get('name')
    namespace = call_payload.get('namespace') or 'functions'
    if (isinstance(nested_result, dict) and 'image_url' in nested_result
            and (namespace, name) in (('functions', 'view_image'), ('image_gen', 'imagegen'))):
        helper = 'image' if name == 'view_image' else 'generatedImage'
        source = f'{helper}({invoke})'
        content = [{'type': 'input_image', 'image_url': nested_result['image_url'],
                    'detail': nested_result.get('detail') or 'high'}]
        if helper == 'generatedImage' and 'output_hint' in nested_result:
            content.append(_text(nested_result['output_hint']))
    elif (is_mcp or namespace.startswith('mcp__')) and isinstance(nested_result, dict) and 'content' in nested_result:
        source = f'const result = {invoke}\nfor (const block of result.content) content(block)'
        content = [_mcp_block(block) for block in nested_result['content']]
        if 'structuredContent' in nested_result:
            source += '\ntext(result.structuredContent)'
            content.append(_text(_printed(nested_result['structuredContent'])))
    else:
        source = f'text({invoke})'
        content = [_text(_printed(nested_result))]
    call_id = call_payload['call_id']
    return exec_call(call_id, source), cell_output(call_id, content, wall_time_ms=wall_time_ms)


@dataclass(frozen=True)
class DisplayAction:
    """Row indexes refer to the supplied rollout, including non-action rows.

    A direct_index joins an echo to its call. An exec_index attaches an action
    to its script. With neither, keep the action at index as display-only.
    """
    index: int
    item: dict
    exec_index: int | None = None
    direct_index: int | None = None
    ambiguous: bool = False


def _legacy_item(event):
    """Undo the legacy command, patch, web and MCP projections in protocol/src/legacy_events.rs."""
    kind = event.get('type')
    identifier = event.get('call_id')
    if kind == 'image_generation_end':
        return dict(event, id=identifier)
    if kind == 'exec_command_end':
        if event.get('source') == 'user_shell':
            return None
        item = {k: event[k] for k in (
            'command', 'cwd', 'parsed_cmd', 'source', 'status', 'aggregated_output',
            'exit_code', 'duration', 'process_id', 'interaction_input', 'plugin_id', 'script_path',
        ) if k in event}
        if 'status' not in item and type(event.get('exit_code')) is int:
            item['status'] = 'completed' if event['exit_code'] == 0 else 'failed'
        return {'type': 'CommandExecution', 'id': identifier, **item}
    if kind == 'patch_apply_end':
        item = {k: event[k] for k in ('changes', 'stdout', 'stderr', 'status') if k in event}
        if 'status' not in item and 'success' in event:
            item['status'] = 'completed' if event['success'] else 'failed'
        return {'type': 'FileChange', 'id': identifier, **item}
    if kind == 'web_search_end':
        item = {k: event[k] for k in ('action', 'query', 'results') if k in event}
        return {'type': 'Extension', 'kind': 'web.search', 'id': identifier, **item}
    if kind != 'mcp_tool_call_end':
        return None
    call, result = event.get('invocation'), event.get('result')
    if not isinstance(call, dict) or not isinstance(result, dict):
        return None
    item = {'type': 'McpToolCall', 'id': identifier, 'server': call.get('server'),
            'tool': call.get('tool'), 'arguments': call.get('arguments')}
    if 'environment_id' in call:
        item['environmentId'] = call['environment_id']
    for key in ('connector_id', 'mcp_app_resource_uri', 'mcp_app_ui', 'link_id', 'app_name', 'action_name',
                'plugin_id', 'read_only_hint', 'duration'):
        if key in event:
            item[re.sub('_([a-z])', lambda match: match[1].upper(), key)] = event[key]
    if isinstance(result.get('Ok'), dict):
        item['result'] = result['Ok']
        item['status'] = 'failed' if result['Ok'].get('isError') else 'completed'
    elif 'Err' in result:
        item.update(status='failed', error={'message': result['Err']})
    else:
        return None
    return item


def _is_direct_only(item):
    kind = item.get('type')
    return kind in ('WebSearch', 'ImageGeneration') or (kind == 'Extension' and item.get('kind') == 'clock.sleep')


def _action(event, mode):
    if event.get('type') != 'item_completed':
        return _legacy_item(event) if mode != 'paginated' else None
    item = event.get('item')
    if mode == 'legacy' or not isinstance(item, dict):
        return None
    kind = item.get('type')
    if kind == 'CommandExecution' and item.get('source') != 'user_shell':
        return item
    if kind == 'AgentMessage' and item.get('delivery') == 'async':
        return item
    if kind in ('FileChange', 'McpToolCall', 'ImageView', 'CollabAgentToolCall', 'SubAgentActivity',
                'WebSearch', 'ImageGeneration'):
        return item
    if kind == 'Extension' and item.get('kind') in ('web.search', 'image_gen.generation', 'clock.sleep'):
        return item
    return None


def is_notification(payload):
    """notify() explicitly names exec, while the handler's own output omits name."""
    return payload.get('type') == 'custom_tool_call_output' and payload.get('name') == 'exec'


class _Spans:
    """Track exec through any number of yields. Each wait has its own call ID."""

    def __init__(self):
        self.open = {}      # exec call ID -> rollout index
        self.yielded = {}   # runtime cell ID -> exec call ID
        self.waits = {}     # wait call ID -> runtime cell ID

    def response(self, index, payload):
        kind = payload.get('type')
        call_id = payload.get('call_id')
        if not isinstance(call_id, str) or not call_id:
            return
        default = payload.get('namespace') in (None, '', 'functions')
        if kind == 'custom_tool_call' and default and payload.get('name') == 'exec':
            self.open[call_id] = index
        elif kind == 'function_call' and default and payload.get('name') == 'wait':
            args = parse_wait(payload)
            if args:
                self.waits[call_id] = args['cell_id']
        elif kind == 'custom_tool_call_output' and call_id in self.open and not is_notification(payload):
            output = parse_output(payload.get('output'))
            if output and output['outcome'] == 'running':
                self.yielded[output['cell_id']] = call_id
            else:
                del self.open[call_id]
        elif kind == 'function_call_output' and call_id in self.waits:
            cell_id = self.waits.pop(call_id)
            output = parse_output(payload.get('output'))
            if output and output['outcome'] != 'running' and cell_id in self.yielded:
                self.open.pop(self.yielded.pop(cell_id), None)

    def action(self, index, item):
        if len(self.open) == 1:
            return DisplayAction(index, item, exec_index=next(iter(self.open.values())))
        return DisplayAction(index, item, ambiguous=len(self.open) > 1)


def project_actions(rows, *, history_mode=None, versions=None):
    """Read in file order. Repeated completions update the item at its first position.

    A partial range can omit session_meta. Its caller can supply the known mode,
    otherwise either event shape is accepted. The incremental reader can
    request every contributing index for reversible display updates.
    """
    actions, direct, direct_by_id = {}, {}, {}
    spans = _Spans()
    mode, turn = history_mode, None
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get('payload'), dict):
            continue
        payload = row['payload']
        outer, kind = row.get('type'), payload.get('type')
        if outer == 'session_meta' and history_mode is None:
            mode = payload.get('history_mode', 'legacy')
        elif outer == 'response_item':
            if kind in ('function_call', 'custom_tool_call', 'local_shell_call',
                        'web_search_call', 'image_generation_call'):
                call_id = payload.get('call_id')
                if not call_id and kind in ('local_shell_call', 'web_search_call', 'image_generation_call'):
                    call_id = payload.get('id')
                if isinstance(call_id, str) and call_id:
                    direct[turn, call_id] = index
                    direct_by_id.setdefault(call_id, []).append(index)
            spans.response(index, payload)
        elif outer == 'event_msg':
            if kind in ('task_started', 'turn_started'):
                turn = payload.get('turn_id') if isinstance(payload.get('turn_id'), str) else None
                spans = _Spans()
            elif kind in ('task_complete', 'turn_complete', 'turn_aborted') and payload.get('turn_id') == turn:
                spans.open.clear()
            item = _action(payload, mode)
            if not item or not isinstance(item.get('id'), str) or not item['id']:
                continue
            origin = payload.get('turn_id') or turn
            key = (origin if isinstance(origin, str) else None, item['id'])
            if key in actions:
                actions[key] = replace(actions[key], item=item)
            elif _is_direct_only(item):
                actions[key] = DisplayAction(index, item)
            elif origin and turn and origin != turn:
                actions[key] = DisplayAction(index, item)
            else:
                actions[key] = spans.action(index, item)
            if versions is not None:
                versions.setdefault(actions[key].index, []).append(index)
    # A background direct command can finish during another turn, possibly
    # carrying the later turn's ID. A hosted search or image generation event
    # can also precede its own response_item.
    resolved = []
    by_direct = {}
    for key, action in actions.items():
        call_id = key[1]
        direct_index = direct.get(key, direct.get((None, call_id)))
        if direct_index is None:
            candidates = direct_by_id.get(call_id)
            if candidates and len(candidates) == 1 and (
                    candidates[0] < action.index or _is_direct_only(action.item)):
                direct_index = candidates[0]
        if direct_index is not None:
            if direct_index in by_direct:
                pos = by_direct[direct_index]
                if versions is not None:
                    versions[resolved[pos].index].extend(versions.pop(action.index))
                resolved[pos] = replace(resolved[pos], item=action.item)
            else:
                by_direct[direct_index] = len(resolved)
                resolved.append(DisplayAction(action.index, action.item, direct_index=direct_index))
        elif not _is_direct_only(action.item):
            resolved.append(action)
    return tuple(resolved)
