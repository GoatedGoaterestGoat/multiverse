"""Tool TurnItems for paginated Codex history, before the item_completed envelope.

These are the on-disk protocol types. The app-server converts them to the
slightly different public ThreadItem shapes when the client reads a turn.
"""
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
from urllib.parse import urlsplit


# rollout/src/policy.rs and utils/output-truncation/src/lib.rs (0.177.4).
_DISPLAY_BYTES = 64 * 1024
_MCP_ARGUMENT_BYTES = 256 * 1024
_MCP_EVENT_BYTES = 1024 * 1024
_APP_KEYS = ('connectorId', 'mcpAppResourceUri', 'mcpAppUi', 'linkId', 'appName', 'actionName',
             'pluginId', 'readOnlyHint')


def _optional(**fields):
    return {key: value for key, value in fields.items() if value is not None}


def path_uri(path):
    """Convert absolute paths lexically, without resolving anything on the writer's machine."""
    value = str(path)
    if '\0' in value:
        raise ValueError('Invalid Codex path')
    if value.startswith('file:'):
        parsed = urlsplit(value)
        if (not parsed.path.startswith('/') or '?' in value or '#' in value
                or '@' in parsed.netloc or parsed.port is not None):
            raise ValueError('Invalid Codex file URI')
        return value
    if value.startswith('/'):
        return PurePosixPath(value).as_uri()
    return PureWindowsPath(value).as_uri()  # as_uri rejects relative paths.


def _duration(duration_ms):
    if duration_ms is None:
        return None
    if duration_ms < 0:
        raise ValueError('Codex durations must be nonnegative')
    seconds, nanos = divmod(int(duration_ms * 1_000_000), 1_000_000_000)
    return {'secs': seconds, 'nanos': nanos}


def _bounded(text, limit, marker=None):
    """Codex reserves space for fixed markers, and adds counted markers outside the budget."""
    data = text.encode()
    if len(data) <= limit:
        return text
    budget = limit - len(marker.encode()) if marker else limit
    prefix = data[:budget // 2].decode(errors='ignore')
    suffix = data[len(data) - (budget - budget // 2):].decode(errors='ignore')
    if marker is None:
        marker = f'…{len(text) - len(prefix) - len(suffix)} chars truncated…'
    return prefix + marker + suffix


def command(item_id, command, *, cwd, status=None, output=None, exit_code=None, duration_ms=None,
            process_id=None, source='unified_exec_startup', parsed_cmd=None, interaction_input=None,
            plugin_id=None, script_path=None):
    """Use recorded argv when available. Literal command text alone implies no particular shell."""
    if isinstance(command, str):
        if parsed_cmd is None:
            parsed_cmd = [{'type': 'unknown', 'cmd': command}]
        command = [command]
    if status is None:
        if exit_code is None:
            raise ValueError('A Codex command display needs a status or exit code')
        status = 'completed' if exit_code == 0 else 'failed'
    if output is not None:
        output = _bounded(output, _DISPLAY_BYTES, '\n... command output truncated for persistence ...\n')
    return {'type': 'CommandExecution', 'id': item_id, 'command': list(command), 'cwd': path_uri(cwd),
            'parsed_cmd': list(parsed_cmd or ()), 'source': source, 'status': status,
            **_optional(aggregated_output=output, exit_code=exit_code, duration=_duration(duration_ms),
                        process_id=str(process_id) if process_id is not None else None,
                        interaction_input=interaction_input, plugin_id=plugin_id, script_path=script_path)}


def file_change(item_id, changes, *, status=None, stdout=None, stderr=None, auto_approved=None):
    """Take a native map of paths to add/delete content or update diffs, without reading files."""
    files = {}
    for path, change in changes.items():
        kind = change['type']
        if kind == 'update' and isinstance(change.get('unified_diff'), str):
            move = change.get('move_path')
            files[str(path)] = {'type': kind, 'unified_diff': change['unified_diff'],
                                'move_path': str(move) if move is not None else None}
        elif kind in ('add', 'delete') and isinstance(change.get('content'), str):
            files[str(path)] = {'type': kind, 'content': change['content']}
        else:
            raise ValueError('Incomplete Codex file change')
    return {'type': 'FileChange', 'id': item_id, 'changes': files,
            **_optional(status=status, stdout=stdout, stderr=stderr, auto_approved=auto_approved)}


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def _plain_text(block):
    # protocol/src/mcp.rs reserves structured and fenced output for a JSON preview.
    if not isinstance(block, dict) or len(block) != 2 or block.get('type') != 'text':
        return False
    text = block.get('text')
    return isinstance(text, str) and not re.sub(r'^[\s\ufeff]+', '', text).startswith(('{', '[', '~~~', '```'))


def _mcp_preview(result, limit):
    serialized = _json(result)
    if len(serialized.encode()) <= limit:
        return result
    blocks = result['content']
    if (not result.get('isError') and result.get('structuredContent') is None and result.get('_meta') is None
            and all(map(_plain_text, blocks)) and any(block['text'] for block in blocks)):
        serialized = 'Truncated tool output:\n' + '\n'.join(block['text'] for block in blocks)
    # The replacement JSON escapes the preview again. Reduce the byte budget
    # by the measured overrun ratio until the complete result fits.
    budget = limit
    while True:
        preview = _bounded(serialized, budget) if budget else ''
        truncated = {'content': [{'type': 'text', 'text': preview}], **_optional(isError=result.get('isError'))}
        size = len(_json(truncated).encode())
        if size <= limit or not budget:
            return truncated
        budget = budget * limit // size


def mcp(item_id, server, tool, arguments, *, result=None, error=None, duration_ms=None, environment_id=None,
        app_view=None, status=None):
    """A server-reported failure retains result.isError. A transport failure has error.message."""
    if result is not None and error is not None:
        raise ValueError('A Codex MCP display cannot have both a result and a transport error')
    app = {key: app_view[key] for key in _APP_KEYS if app_view and key in app_view and app_view[key] is not None}
    if len(_json(arguments).encode()) > _MCP_ARGUMENT_BYTES:
        requested = arguments.get('link_id') if isinstance(arguments, dict) else None
        if (server == 'codex_apps' and isinstance(requested, str) and requested.strip()
                and requested != app.get('linkId')):
            app.pop('mcpAppResourceUri', None)
            app.pop('mcpAppUi', None)
        arguments = None
    if result is not None:
        status = 'failed' if result.get('isError') else 'completed'
        result = _mcp_preview(_mcp_preview(result, _MCP_EVENT_BYTES), _DISPLAY_BYTES)
    elif error is not None:
        status = 'failed'
        message = error['message'] if isinstance(error, dict) else error
        message = _bounded(message, _MCP_EVENT_BYTES)
        error = {'message': _bounded(message, _DISPLAY_BYTES, '\n... MCP error truncated for persistence ...\n')}
    elif status is None:
        raise ValueError('A Codex MCP display needs a result, an error or a status')
    return {'type': 'McpToolCall', 'id': item_id, 'server': server, 'tool': tool, 'arguments': arguments,
            'status': status, **app, **_optional(environmentId=environment_id, result=result, error=error,
                                              duration=_duration(duration_ms))}


def web_search(item_id, action, *, hosted=False, results=None):
    """Mirror web_search_action_detail and the two distinct action enums."""
    action = action or {}
    kind = action.get('type')
    query = ''
    if kind == 'search':
        queries = action.get('queries')
        query = action.get('query') or ''
        if not query and queries:
            query = queries[0]
            if query and len(queries) > 1:
                query += ' ...'
        fields = {'query': action.get('query'), 'queries': queries}
    elif kind in ('open_page', 'openPage'):
        kind = 'open_page' if hosted else 'openPage'
        query = action.get('url') or ''
        fields = {'url': action.get('url')}
    elif kind in ('find_in_page', 'findInPage'):
        kind = 'find_in_page' if hosted else 'findInPage'
        pattern, url = action.get('pattern'), action.get('url')
        fields = {'url': url, 'pattern': pattern}
        query = url or ''
        if pattern is not None:
            query = f"'{pattern}'" if url is None else f"'{pattern}' in {url}"
    else:
        kind, fields = 'other', {}
    if hosted:
        return {'type': 'WebSearch', 'id': item_id, 'query': query,
                'action': {'type': kind, **_optional(**fields)}, **_optional(results=results)}
    return {'type': 'Extension', 'kind': 'web.search', 'id': item_id, 'query': query,
            'action': {'type': kind, **fields}, 'results': results}


def web_run(item_id, arguments, *, results=None):
    """The web extension chooses a single display action even for a batch."""
    for key in ('search_query', 'literature_search_query', 'image_query'):
        if arguments.get(key):
            queries = [item['q'] for item in arguments[key]]
            query = {'query': queries[0]} if len(queries) == 1 else {'queries': queries}
            return web_search(item_id, {'type': 'search', **query}, results=results)
    for key in ('open', 'find'):
        if arguments.get(key):
            first = arguments[key][0]
            ref = first['ref_id']
            try:
                url = ref if urlsplit(ref).scheme else None
            except ValueError:
                url = None
            if key == 'find':
                action = {'type': 'find_in_page', 'url': url, 'pattern': first['pattern']}
                return web_search(item_id, action, results=results)
            if url:
                return web_search(item_id, {'type': 'open_page', 'url': url}, results=results)
    return web_search(item_id, None, results=results)


def image_view(item_id, path):
    return {'type': 'ImageView', 'id': item_id, 'path': path_uri(path)}


def image_generation(item_id, *, status, result=None, file_id=None, hosted=False, revised_prompt=None,
                     saved_path=None, transparent_background=None, failure=None, generation_id=None,
                     input_images=(), image_metadata=None):
    """Hosted image generation stores inline base64. The extension can also reference an attachment."""
    if saved_path is not None:
        saved_path = str(saved_path)
    if hosted:
        if result is None:
            raise ValueError('Hosted Codex image display needs an inline result')
        return {'type': 'ImageGeneration', 'id': item_id, 'status': status, 'result': result,
                **_optional(revised_prompt=revised_prompt, saved_path=saved_path)}
    if file_id is None and result is None:
        raise ValueError('Codex image display needs a file ID or an inline result')
    image = {'fileId': file_id} if file_id is not None else {'result': result}
    return {'type': 'Extension', 'kind': 'image_gen.generation', 'id': item_id, 'status': status,
            'revisedPrompt': revised_prompt, **image, 'transparentBackground': transparent_background,
            'failure': failure, 'generationId': generation_id,
            **_optional(savedPath=saved_path, inputImages=list(input_images) or None,
                        imageMetadata=image_metadata or None)}


def sleep(item_id, duration_ms):
    """SleepItem records the requested duration, even on an early wake."""
    return {'type': 'Extension', 'kind': 'clock.sleep', 'id': item_id, 'durationMs': duration_ms}


def dynamic_tool(item_id, tool, arguments, *, status, namespace=None, content_items=None, success=None,
                 error=None, duration_ms=None):
    return {'type': 'DynamicToolCall', 'id': item_id, 'tool': tool, 'arguments': arguments, 'status': status,
            **_optional(namespace=namespace, content_items=content_items, success=success, error=error,
                        duration=_duration(duration_ms))}


def collaboration(item_id, tool, *, status, sender_thread_id, receiver_thread_ids=(), receiver_agents=(),
                  agents_states=None, prompt=None, model=None, reasoning_effort=None):
    """Use registered thread identities. Agent paths belong to SubAgentActivity."""
    return {'type': 'CollabAgentToolCall', 'id': item_id, 'tool': tool, 'status': status,
            'sender_thread_id': sender_thread_id, 'receiver_thread_ids': list(receiver_thread_ids),
            'receiver_agents': list(receiver_agents), 'agents_states': agents_states or {},
            **_optional(prompt=prompt, model=model, reasoning_effort=reasoning_effort)}


def subagent_activity(item_id, kind, agent_thread_id, agent_path, *, model=None, reasoning_effort=None):
    return {'type': 'SubAgentActivity', 'id': item_id, 'kind': kind, 'agent_thread_id': agent_thread_id,
            'agent_path': agent_path, 'model': model, 'reasoning_effort': reasoning_effort}
