"""Codex multi-agent V1, V2 and V3 tool normalization, encrypted args and display items."""
import json
import re
from uuid import UUID

from multiverse import normalized_transcript as n

from . import calls, display, media
from .context import Native

V1_NAMESPACE = 'multi_agent_v1'
AGENT_ARGS_FORMAT = 'codex-agent-arguments-v1'
_AGENT_META_FORMAT = 'codex-agent-meta-v1'
_USER_INPUT_FORMAT = 'codex-user-input-v1'
LOST_PROMPT_TEXT = (
    'Task text lost in transcript; see the surrounding messages for what this agent was asked to do.'
)

_NON_AGENT_NAMESPACES = frozenset((
    'message_user', 'goals', 'clock', 'memories', 'notes', 'history',
    'skills', 'permissions', 'web', 'image_gen', 'codex_settings', 'codex_tui',
))
_SIMPLE_STATUSES = frozenset(('pending_init', 'running', 'interrupted', 'shutdown', 'not_found'))
_AGENT_PATH = re.compile(r'/morpheus|/root(?:/(?!root(?:/|$))[a-z0-9_]+)*')
_WAIT_CLAMP = re.compile(
    r'^(Wait completed\.|Wait interrupted by new input\.|Wait timed out\.)'
    r'(?:\n\nRequested timeout of [0-9]+ms was clamped to the minimum of ([0-9]+)ms\.)?$'
)
_AGENT_ERRORS = (
    'Agent depth limit reached',
    'collab spawn failed:',
    'collab manager unavailable',
    'collab tool failed:',
    'collab handler received unsupported payload',
    'agent with id ',
    'invalid agent id ',
    'agent ids must be non-empty',
    'timeout_ms must be ',
    'Empty message can\'t be sent to an agent',
    'Provide either message or items',
    'Provide one of: message or items',
    'Items can\'t be empty',
    'environment_ids is disabled',
    'fork_context is not supported',
    'fork_turns must be ',
    'target agent is missing an agent_path',
    'failed to parse',
    'missing field ',
    'unknown field ',
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _is_int(value):
    return type(value) is int


def _is_uuid(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def _is_agent_path(value):
    return isinstance(value, str) and bool(_AGENT_PATH.fullmatch(value))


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


def _is_agent_error(text):
    return isinstance(text, str) and text.startswith(_AGENT_ERRORS)


def _allow_v2_namespace(namespace):
    if namespace in (None, '', 'functions'):
        return True
    if not isinstance(namespace, str):
        return False
    if namespace == V1_NAMESPACE or namespace in _NON_AGENT_NAMESPACES or namespace.startswith('mcp__'):
        return False
    return True


def _parse_agent_status(raw):
    if isinstance(raw, str) and raw in _SIMPLE_STATUSES:
        return raw, None
    if isinstance(raw, dict) and len(raw) == 1:
        if 'completed' in raw and (raw['completed'] is None or isinstance(raw['completed'], str)):
            return 'completed', raw['completed']
        if 'errored' in raw and isinstance(raw['errored'], str):
            return 'errored', raw['errored']
    return None


def _format_agent_status(state, detail=None):
    if state == 'completed':
        return {'completed': detail}
    if state in ('errored', 'failed'):
        return {'errored': detail or ''}
    if state in _SIMPLE_STATUSES:
        return state
    if state == 'stopped':
        return 'shutdown'
    return 'running' if not state else state


def _encrypted_markers(call):
    markers = call.get('encrypted_function_args')
    if isinstance(markers, list) and markers and all(isinstance(m, str) for m in markers):
        return markers
    return None


def _seal_agent_call(call, *, ctx):
    markers = _encrypted_markers(call)
    raw = call.get('arguments')
    if markers is None or not isinstance(raw, str):
        return None
    sealed = {
        'name': call['name'],
        'arguments': raw,
        'encrypted_function_args': list(markers),
    }
    if call.get('namespace') is not None:
        sealed['namespace'] = call['namespace']
    if isinstance(call.get('encrypted_content'), str):
        sealed['encrypted_content'] = call['encrypted_content']
    return ctx.opaque(AGENT_ARGS_FORMAT, sealed)


def _restore_agent_call(opaque, call_id, *, ctx, label):
    if ctx.matches(opaque) and opaque.format == AGENT_ARGS_FORMAT:
        try:
            sealed = opaque.to_json()
        except (ValueError, TypeError, UnicodeError):
            sealed = None
        if (isinstance(sealed, dict) and isinstance(sealed.get('name'), str)
                and isinstance(sealed.get('arguments'), str)
                and isinstance(sealed.get('encrypted_function_args'), list)
                and sealed['encrypted_function_args']
                and all(isinstance(m, str) for m in sealed['encrypted_function_args'])):
            native = {
                'type': 'function_call',
                'name': sealed['name'],
                'arguments': sealed['arguments'],
                'call_id': call_id,
                'encrypted_function_args': list(sealed['encrypted_function_args']),
            }
            if sealed.get('namespace') is not None:
                native['namespace'] = sealed['namespace']
            if isinstance(sealed.get('encrypted_content'), str):
                native['encrypted_content'] = sealed['encrypted_content']
            return native
        ctx.lost.append(f'Encrypted {label} was omitted because the stored payload was invalid')
    else:
        ctx.lost.append(f'Encrypted {label} was omitted because the format, Codex account or provider was unverified')
    return None


def _read_collab_items(items, *, ctx):
    if not isinstance(items, list):
        return None
    parts = []
    for item in items:
        if not isinstance(item, dict):
            return None
        kind = item.get('type')
        if kind == 'text' and isinstance(item.get('text'), str):
            parts.append(n.TextPart(text=item['text']))
        elif kind == 'image':
            block = {'type': 'input_image'}
            if 'image_url' in item:
                block['image_url'] = item['image_url']
            if 'file_id' in item:
                block['file_id'] = item['file_id']
            if item.get('detail') is not None:
                if not isinstance(item['detail'], str):
                    return None
                block['detail'] = item['detail']
            parts.extend(media.read_parts([block], ctx=ctx))
        elif kind == 'local_image' and isinstance(item.get('path'), str):
            detail = item.get('detail')
            if detail is not None and not isinstance(detail, str):
                return None
            parts.append(n.ImagePart(path=item['path'], detail=detail))
        elif kind == 'audio':
            block = {'type': 'input_audio'}
            if 'audio_url' in item:
                block['audio_url'] = item['audio_url']
            if 'file_id' in item:
                block['file_id'] = item['file_id']
            parts.extend(media.read_parts([block], ctx=ctx))
        elif kind == 'local_audio' and isinstance(item.get('path'), str):
            parts.append(n.AudioPart(path=item['path']))
        elif kind in ('skill', 'mention') and isinstance(item.get('name'), str) and isinstance(item.get('path'), str):
            parts.append(ctx.opaque(_USER_INPUT_FORMAT, item))
        else:
            return None
    return tuple(parts)


def _write_collab_items(parts, *, ctx):
    result = []
    for part in parts:
        if isinstance(part, n.TextPart):
            result.append({'type': 'text', 'text': part.text})
        elif isinstance(part, n.OpaquePayload) and part.format == _USER_INPUT_FORMAT:
            if part.harness == 'codex':
                try:
                    restored = part.to_json()
                    if isinstance(restored, dict) and restored.get('type') in ('skill', 'mention'):
                        result.append(restored)
                        continue
                except (ValueError, TypeError, UnicodeError):
                    pass
            ctx.lost.append('Dropped opaque Codex collaboration input item')
        elif isinstance(part, n.ImagePart) and part.data is None and part.file_id is None and part.path and not part.missing:
            entry = {'type': 'local_image', 'path': part.path}
            if part.detail is not None:
                entry['detail'] = part.detail
            result.append(entry)
        elif isinstance(part, n.AudioPart) and part.data is None and part.file_id is None and part.path and not part.missing:
            result.append({'type': 'local_audio', 'path': part.path})
        else:
            for block in media.write_parts((part,), ctx=ctx):
                btype = block.get('type') if isinstance(block, dict) else None
                if btype == 'input_text':
                    result.append({'type': 'text', 'text': block['text']})
                elif btype == 'input_image':
                    result.append({**block, 'type': 'image'})
                elif btype == 'input_audio':
                    result.append({**block, 'type': 'audio'})
                else:
                    ctx.lost.append(f'Codex collaboration input omitted unsupported {btype or "unknown"} block')
    return result


def _parse_fork_turns(raw):
    if raw is None:
        return None
    text = raw.strip().lower()
    if not text:
        return None
    if text == 'none':
        return False
    if text == 'all' or (text.isdigit() and int(text) > 0):
        return True
    return None


def _read_spawn_agent(call, output, item, *, ctx):
    call_id = call['call_id']
    namespace = call.get('namespace')
    markers = _encrypted_markers(call)
    args = _parse_object(call.get('arguments'))
    if markers is None and args is None:
        return None
    args = args or {}
    is_v1 = (namespace == V1_NAMESPACE
             or (namespace in (None, '', 'functions') and 'task_name' not in args and markers is None))
    if not is_v1 and not _allow_v2_namespace(namespace):
        return None

    encrypted_set = set(markers or ())
    prompt = None
    prompt_opaque = None
    prompt_parts = None
    if markers is not None:
        prompt_opaque = _seal_agent_call(call, ctx=ctx)
    elif 'message' in args and isinstance(args['message'], str):
        prompt = args['message']
    elif is_v1 and 'items' in args:
        prompt_parts = _read_collab_items(args['items'], ctx=ctx)
        if prompt_parts is None:
            return None

    name = None if 'task_name' in encrypted_set else args.get('task_name')
    if name is not None and not isinstance(name, str):
        return None
    agent_type = None if 'agent_type' in encrypted_set else args.get('agent_type')
    model = None if 'model' in encrypted_set else args.get('model')
    effort = None if 'reasoning_effort' in encrypted_set else args.get('reasoning_effort')
    service_tier = None if 'service_tier' in encrypted_set else args.get('service_tier')
    if is_v1:
        fork_context = args.get('fork_context') if type(args.get('fork_context')) is bool else None
    else:
        if type(args.get('fork_context')) is bool:
            fork_context = args['fork_context']
        elif 'fork_turns' in args and 'fork_turns' not in encrypted_set:
            raw_fork = args['fork_turns']
            if raw_fork is not None and not isinstance(raw_fork, str):
                return None
            fork_context = _parse_fork_turns(raw_fork)
        else:
            fork_context = None

    environment_ids = None
    if 'environment_ids' in args and 'environment_ids' not in encrypted_set:
        raw_envs = args['environment_ids']
        # Codex rejects explicit null rather than silently widening to unrestricted inheritance.
        if not isinstance(raw_envs, list) or not all(isinstance(env, str) for env in raw_envs):
            return None
        environment_ids = tuple(raw_envs)

    meta = {'version': 'v1' if is_v1 else 'v2'}
    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.SpawnAgentArgs(
            prompt=prompt,
            prompt_opaque=prompt_opaque,
            prompt_parts=prompt_parts,
            name=name,
            agent_type=agent_type if isinstance(agent_type, str) else None,
            model=model if isinstance(model, str) else None,
            effort=effort if isinstance(effort, str) else None,
            service_tier=service_tier if isinstance(service_tier, str) else None,
            fork_context=fork_context,
            background=True,
            environment_ids=environment_ids,
        ),
        native=ctx.opaque(_AGENT_META_FORMAT, meta),
    )
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    item_thread_id = (item.get('agent_thread_id')
                      if isinstance(item, dict) and item.get('type') == 'SubAgentActivity'
                      and isinstance(item.get('agent_thread_id'), str) else None)
    if isinstance(data, dict):
        if isinstance(data.get('agent_id'), str):
            agent = n.SpawnedAgent(
                agent_id=data['agent_id'],
                nickname=data.get('nickname') if isinstance(data.get('nickname'), str) else None,
            )
            return n.ScriptAction(
                call=tool_call,
                result=n.ToolResult(call_id=call_id, detail=n.SpawnAgentDetail(outcome='launched', agents=(agent,))),
            )
        if isinstance(data.get('task_name'), str):
            agent = n.SpawnedAgent(
                agent_id=item_thread_id,
                name=data['task_name'],
                nickname=data.get('nickname') if isinstance(data.get('nickname'), str) else None,
            )
            return n.ScriptAction(
                call=tool_call,
                result=n.ToolResult(call_id=call_id, detail=n.SpawnAgentDetail(outcome='launched', agents=(agent,))),
            )
    if _is_agent_error(text):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.SpawnAgentDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.SpawnAgentDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _read_send_agent_message(call, output, item, *, ctx):
    call_id = call['call_id']
    name = call['name']
    namespace = call.get('namespace')
    markers = _encrypted_markers(call)
    args = _parse_object(call.get('arguments'))
    if markers is None and args is None:
        return None
    args = args or {}

    if name == 'send_input':
        if namespace not in (None, '', 'functions', V1_NAMESPACE):
            return None
        to = args.get('target', args.get('id'))
        if not isinstance(to, str):
            return None
        message = args.get('message') if isinstance(args.get('message'), str) else None
        message_parts = None
        if message is None and 'items' in args:
            message_parts = _read_collab_items(args['items'], ctx=ctx)
            if message_parts is None:
                return None
        interrupt = args.get('interrupt') if type(args.get('interrupt')) is bool else None
        tool_call = n.ToolCall(
            call_id=call_id,
            arguments=n.SendAgentMessageArgs(
                to=to,
                message=message,
                message_parts=message_parts,
                interrupt=interrupt,
            ),
        )
        if output is None:
            return n.ScriptAction(call=tool_call, result=None)
        text = _output_text(output)
        data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
        if isinstance(data, dict) and isinstance(data.get('submission_id'), str):
            return n.ScriptAction(
                call=tool_call,
                result=n.ToolResult(
                    call_id=call_id,
                    detail=n.SendAgentMessageDetail(outcome='sent', submission_id=data['submission_id']),
                ),
            )
        if _is_agent_error(text):
            return n.ScriptAction(
                call=tool_call,
                result=n.ToolResult(call_id=call_id, detail=n.SendAgentMessageDetail(outcome='error'),
                                    content=(n.TextPart(text=text),)),
            )
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.SendAgentMessageDetail(outcome='raw'),
                                content=_raw_parts(output, ctx=ctx)),
        )

    # V2 / V3 send_message and followup_task
    if not _allow_v2_namespace(namespace):
        return None
    encrypted_set = set(markers or ())
    if markers is None and set(args) - {'target', 'message'}:
        return None
    to = None if 'target' in encrypted_set else args.get('target')
    if markers is None and not isinstance(to, str):
        return None
    message = None
    message_opaque = None
    if markers is not None:
        message_opaque = _seal_agent_call(call, ctx=ctx)
    elif isinstance(args.get('message'), str):
        message = args['message']
    else:
        return None

    tool_call = n.ToolCall(
        call_id=call_id,
        arguments=n.SendAgentMessageArgs(
            to=to if isinstance(to, str) else None,
            message=message,
            message_opaque=message_opaque,
            wake=True if name == 'followup_task' else False,
        ),
    )
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    if text == '':
        recipient = None
        if isinstance(item, dict) and item.get('type') == 'SubAgentActivity':
            recipient = n.AgentRecipient(
                name=item.get('agent_path') if isinstance(item.get('agent_path'), str) else None,
                id=item.get('agent_thread_id') if isinstance(item.get('agent_thread_id'), str) else None,
            )
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.SendAgentMessageDetail(outcome='sent', recipient=recipient)),
        )
    if _is_agent_error(text):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.SendAgentMessageDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.SendAgentMessageDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _read_list_agents(call, output, *, ctx):
    if not _allow_v2_namespace(call.get('namespace')):
        return None
    args = _parse_object(call.get('arguments'))
    if args is None or set(args) - {'path_prefix'}:
        return None
    path_prefix = args.get('path_prefix')
    if path_prefix is not None and not isinstance(path_prefix, str):
        return None
    call_id = call['call_id']
    tool_call = n.ToolCall(call_id=call_id, arguments=n.ListAgentsArgs(path_prefix=path_prefix))
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if isinstance(data, dict) and isinstance(data.get('agents'), list):
        records = []
        valid = True
        for entry in data['agents']:
            if not isinstance(entry, dict) or not isinstance(entry.get('agent_name'), str):
                valid = False
                break
            parsed = _parse_agent_status(entry.get('agent_status'))
            if parsed is None:
                valid = False
                break
            state, detail = parsed
            records.append(n.AgentRecord(name=entry['agent_name'], state=state, state_detail=detail))
        if valid:
            return n.ScriptAction(
                call=tool_call,
                result=n.ToolResult(call_id=call_id, detail=n.ListAgentsDetail(outcome='ok', agents=tuple(records))),
            )
    if _is_agent_error(text):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.ListAgentsDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.ListAgentsDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _read_stop_agent(call, output, *, ctx):
    name = call['name']
    namespace = call.get('namespace')
    if name == 'close_agent':
        if namespace not in (None, '', 'functions', V1_NAMESPACE):
            return None
        mode = 'close'
    elif name in ('stop_agent', 'interrupt_agent'):
        if not _allow_v2_namespace(namespace):
            return None
        mode = 'stop' if name == 'stop_agent' else 'interrupt'
    else:
        return None
    args = _parse_object(call.get('arguments'))
    if args is None:
        return None
    target = args.get('target', args.get('id') if name == 'close_agent' else None)
    if not isinstance(target, str):
        return None
    call_id = call['call_id']
    tool_call = n.ToolCall(call_id=call_id, arguments=n.StopAgentArgs(targets=(target,), mode=mode))
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    if name == 'stop_agent':
        if text == '':
            return n.ScriptAction(
                call=tool_call,
                result=n.ToolResult(call_id=call_id, detail=n.StopAgentDetail(outcome='stopped')),
            )
    else:
        data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
        if isinstance(data, dict) and 'previous_status' in data:
            parsed = _parse_agent_status(data['previous_status'])
            if parsed is not None:
                state, state_detail = parsed
                content = (n.TextPart(text=state_detail),) if state_detail else ()
                return n.ScriptAction(
                    call=tool_call,
                    result=n.ToolResult(
                        call_id=call_id,
                        detail=n.StopAgentDetail(outcome='stopped', previous_status=state),
                        content=content,
                    ),
                )
    if _is_agent_error(text):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.StopAgentDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.StopAgentDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _read_wait_agent(call, output, *, ctx):
    namespace = call.get('namespace')
    if namespace != V1_NAMESPACE and not _allow_v2_namespace(namespace):
        return None
    args = _parse_object(call.get('arguments'))
    if args is None:
        return None
    raw_targets = args.get('targets', args.get('ids'))
    if raw_targets is not None:
        if not isinstance(raw_targets, list) or not all(isinstance(t, str) for t in raw_targets):
            return None
        targets = tuple(raw_targets)
    else:
        targets = None
    timeout_ms = args.get('timeout_ms')
    if timeout_ms is not None and not _is_int(timeout_ms):
        return None
    call_id = call['call_id']
    tool_call = n.ToolCall(call_id=call_id, arguments=n.WaitAgentArgs(targets=targets, timeout_ms=timeout_ms))
    if output is None:
        return n.ScriptAction(call=tool_call, result=None)
    text = _output_text(output)
    data = _parse_object(text) if text is not None and text.lstrip().startswith('{') else None
    if isinstance(data, dict) and type(data.get('timed_out')) is bool:
        if isinstance(data.get('status'), dict):
            statuses = []
            valid = True
            for agent_id, raw_status in data['status'].items():
                parsed = _parse_agent_status(raw_status)
                if not isinstance(agent_id, str) or parsed is None:
                    valid = False
                    break
                state, state_detail = parsed
                statuses.append(n.AgentWaitStatus(agent_id=agent_id, state=state, state_detail=state_detail))
            if valid:
                outcome = 'timed_out' if data['timed_out'] else 'finished'
                return n.ScriptAction(
                    call=tool_call,
                    result=n.ToolResult(
                        call_id=call_id,
                        detail=n.WaitAgentDetail(outcome=outcome, statuses=tuple(statuses)),
                    ),
                )
        if isinstance(data.get('message'), str):
            match = _WAIT_CLAMP.fullmatch(data['message'])
            if match:
                lead, clamped = match.groups()
                if lead == 'Wait timed out.' or data['timed_out']:
                    outcome = 'timed_out'
                elif lead == 'Wait interrupted by new input.':
                    outcome = 'interrupted'
                else:
                    outcome = 'activity'
                return n.ScriptAction(
                    call=tool_call,
                    result=n.ToolResult(
                        call_id=call_id,
                        detail=n.WaitAgentDetail(
                            outcome=outcome,
                            timeout_clamped_to_ms=int(clamped) if clamped is not None else None,
                        ),
                    ),
                )
    if _is_agent_error(text):
        return n.ScriptAction(
            call=tool_call,
            result=n.ToolResult(call_id=call_id, detail=n.WaitAgentDetail(outcome='error'),
                                content=(n.TextPart(text=text),)),
        )
    return n.ScriptAction(
        call=tool_call,
        result=n.ToolResult(call_id=call_id, detail=n.WaitAgentDetail(outcome='raw'),
                            content=_raw_parts(output, ctx=ctx)),
    )


def _read_display(item, *, ctx):
    if not isinstance(item, dict):
        return None
    item_id = item.get('id')
    if not isinstance(item_id, str) or not item_id:
        return None
    kind = item.get('type')
    if kind == 'SubAgentActivity':
        activity = item.get('kind')
        thread_id = item.get('agent_thread_id') if isinstance(item.get('agent_thread_id'), str) else None
        agent_path = item.get('agent_path') if isinstance(item.get('agent_path'), str) else None
        if activity == 'started':
            call = n.ToolCall(
                call_id=item_id,
                arguments=n.SpawnAgentArgs(
                    name=agent_path,
                    model=item.get('model') if isinstance(item.get('model'), str) else None,
                    effort=item.get('reasoning_effort') if isinstance(item.get('reasoning_effort'), str) else None,
                    background=True,
                ),
                native=ctx.opaque(_AGENT_META_FORMAT, {'version': 'v2'}),
            )
            agent = n.SpawnedAgent(agent_id=thread_id, name=agent_path)
            result = n.ToolResult(call_id=item_id, detail=n.SpawnAgentDetail(outcome='launched', agents=(agent,)))
            return n.ScriptAction(call=call, result=result)
        if activity == 'interacted':
            target = agent_path or thread_id
            call = n.ToolCall(call_id=item_id, arguments=n.SendAgentMessageArgs(to=target))
            result = n.ToolResult(
                call_id=item_id,
                detail=n.SendAgentMessageDetail(
                    outcome='sent',
                    recipient=n.AgentRecipient(name=agent_path, id=thread_id),
                ),
            )
            return n.ScriptAction(call=call, result=result)
        if activity == 'interrupted':
            target = agent_path or thread_id
            targets = (target,) if target else ()
            call = n.ToolCall(call_id=item_id, arguments=n.StopAgentArgs(targets=targets, mode='interrupt'))
            result = n.ToolResult(call_id=item_id, detail=n.StopAgentDetail(outcome='stopped'))
            return n.ScriptAction(call=call, result=result)
        return None

    if kind != 'CollabAgentToolCall':
        return None
    tool = item.get('tool')
    status = item.get('status')
    failed = status == 'failed'
    rec_ids = [r for r in (item.get('receiver_thread_ids') or ()) if isinstance(r, str)]
    rec_agents = [a for a in (item.get('receiver_agents') or ()) if isinstance(a, dict)]
    states = item.get('agents_states') if isinstance(item.get('agents_states'), dict) else {}
    prompt = item.get('prompt') if isinstance(item.get('prompt'), str) else None
    model = item.get('model') if isinstance(item.get('model'), str) and item.get('model') else None
    effort = (item.get('reasoning_effort')
              if isinstance(item.get('reasoning_effort'), str) and item.get('reasoning_effort') else None)

    if tool == 'spawn_agent':
        role = rec_agents[0].get('agent_role') if rec_agents and isinstance(rec_agents[0].get('agent_role'), str) else None
        call = n.ToolCall(
            call_id=item_id,
            arguments=n.SpawnAgentArgs(prompt=prompt, agent_type=role, model=model, effort=effort, background=True),
            native=ctx.opaque(_AGENT_META_FORMAT, {'version': 'v1'}),
        )
        agents = []
        if rec_agents:
            for a in rec_agents:
                if isinstance(a.get('thread_id'), str):
                    agents.append(n.SpawnedAgent(
                        agent_id=a['thread_id'],
                        nickname=a.get('agent_nickname') if isinstance(a.get('agent_nickname'), str) else None,
                    ))
        else:
            for tid in rec_ids:
                agents.append(n.SpawnedAgent(agent_id=tid))
        result = n.ToolResult(
            call_id=item_id,
            detail=n.SpawnAgentDetail(outcome='error' if failed else 'launched', agents=tuple(agents)),
        )
        return n.ScriptAction(call=call, result=result)
    if tool in ('send_input', 'send_message', 'followup_task'):
        to = rec_ids[0] if rec_ids else None
        wake = True if tool == 'followup_task' else (False if tool == 'send_message' else None)
        call = n.ToolCall(call_id=item_id, arguments=n.SendAgentMessageArgs(to=to, message=prompt, wake=wake))
        result = n.ToolResult(call_id=item_id, detail=n.SendAgentMessageDetail(outcome='error' if failed else 'sent'))
        return n.ScriptAction(call=call, result=result)
    if tool in ('close_agent', 'interrupt_agent'):
        mode = 'close' if tool == 'close_agent' else 'interrupt'
        call = n.ToolCall(call_id=item_id, arguments=n.StopAgentArgs(targets=tuple(rec_ids), mode=mode))
        prev = None
        content = ()
        if rec_ids and rec_ids[0] in states:
            parsed = _parse_agent_status(states[rec_ids[0]])
            if parsed is not None:
                prev, detail_text = parsed
                if detail_text:
                    content = (n.TextPart(text=detail_text),)
        result = n.ToolResult(
            call_id=item_id,
            detail=n.StopAgentDetail(outcome='error' if failed else 'stopped', previous_status=prev),
            content=content,
        )
        return n.ScriptAction(call=call, result=result)
    if tool == 'wait':
        wait_statuses = []
        for aid, raw_st in states.items():
            parsed = _parse_agent_status(raw_st)
            if isinstance(aid, str) and parsed is not None:
                wait_statuses.append(n.AgentWaitStatus(agent_id=aid, state=parsed[0], state_detail=parsed[1]))
        call = n.ToolCall(call_id=item_id, arguments=n.WaitAgentArgs(targets=tuple(rec_ids) or None))
        outcome = 'error' if failed else ('finished' if wait_statuses else 'timed_out')
        result = n.ToolResult(
            call_id=item_id,
            detail=n.WaitAgentDetail(outcome=outcome, statuses=tuple(wait_statuses) or None),
        )
        return n.ScriptAction(call=call, result=result)
    if tool == 'list_agents':
        call = n.ToolCall(call_id=item_id, arguments=n.ListAgentsArgs())
        result = n.ToolResult(call_id=item_id, detail=n.ListAgentsDetail(outcome='error' if failed else 'ok'))
        return n.ScriptAction(call=call, result=result)
    return None


def read(call, output, item, *, ctx) -> n.ScriptAction | None:
    if call is None:
        return _read_display(item, ctx=ctx)
    if call.get('type') != 'function_call':
        return None
    call_id = call.get('call_id')
    if not isinstance(call_id, str) or not call_id:
        return None
    name = call.get('name')
    if name == 'spawn_agent':
        return _read_spawn_agent(call, output, item, ctx=ctx)
    if name in ('send_input', 'send_message', 'followup_task'):
        return _read_send_agent_message(call, output, item, ctx=ctx)
    if name == 'list_agents':
        return _read_list_agents(call, output, ctx=ctx)
    if name in ('close_agent', 'stop_agent', 'interrupt_agent'):
        return _read_stop_agent(call, output, ctx=ctx)
    if name == 'wait_agent':
        return _read_wait_agent(call, output, ctx=ctx)
    return None


def _write_spawn_agent(call, result, *, ctx):
    args = call.arguments
    restored = None
    if args.prompt_opaque is not None:
        restored = _restore_agent_call(args.prompt_opaque, call.call_id, ctx=ctx, label='spawn_agent prompt')
    if restored is not None:
        is_v2_restored = restored.get('namespace') != V1_NAMESPACE
        if result is None or result.detail is None:
            return (Native(call=restored),)
        detail = result.detail
        if detail.outcome in ('launched', 'completed'):
            ag = detail.agents[0] if detail.agents else None
            if is_v2_restored:
                task_name = (ag.name if ag and ag.name else (args.name or ''))
                resp = {'task_name': task_name, 'nickname': ag.nickname if ag else None}
                item = None
                if ag and _is_uuid(ag.agent_id) and _is_agent_path(task_name):
                    item = display.subagent_activity(
                        call.call_id, 'started', ag.agent_id, task_name,
                        model=args.model, reasoning_effort=args.effort,
                    )
                return (Native(call=restored, output=_json(resp), nested=resp, item=item),)
            agent_id = (ag.agent_id or ag.name or '') if ag else ''
            nickname = ag.nickname if ag else None
            resp = {'agent_id': agent_id, 'nickname': nickname}
            return (Native(call=restored, output=_json(resp), nested=resp),)
        return (Native(call=restored, output=_content_text(result.content)),)

    payload = {}
    if args.prompt_opaque is not None:
        payload['message'] = LOST_PROMPT_TEXT
    elif args.prompt is not None:
        payload['message'] = args.prompt
    elif args.prompt_parts:
        payload['items'] = _write_collab_items(args.prompt_parts, ctx=ctx)
    else:
        payload['message'] = ''

    if args.agent_type is not None:
        payload['agent_type'] = args.agent_type
    if args.fork_context is not None:
        payload['fork_context'] = args.fork_context
    if args.environment_ids is not None:
        payload['environment_ids'] = list(args.environment_ids)

    same_harness = bool(call.native and call.native.harness == 'codex')
    if same_harness:
        if args.model is not None:
            payload['model'] = args.model
        if args.effort is not None:
            payload['reasoning_effort'] = args.effort
        if args.service_tier is not None:
            payload['service_tier'] = args.service_tier
    else:
        if args.model is not None:
            ctx.lost.append('Dropped foreign spawn_agent model override for Codex')
        if args.effort is not None:
            ctx.lost.append('Dropped foreign spawn_agent effort override for Codex')
        if args.service_tier is not None:
            ctx.lost.append('Dropped foreign spawn_agent service_tier for Codex')

    if args.name is not None:
        ctx.lost.append('Codex V1 spawn_agent does not accept a task name argument')
    if args.label is not None:
        ctx.lost.append('Codex spawn_agent does not carry a separate label')
    if args.isolation not in (None, 'none'):
        ctx.lost.append(f'Codex spawn_agent does not support {args.isolation} isolation')
    if args.background is False:
        ctx.lost.append('Codex spawn_agent runs in the background')
    if args.count is not None and args.count != 1:
        ctx.lost.append('Codex spawn_agent spawns a single agent per call')

    native_call = calls.tool_call('spawn_agent', payload, call.call_id, namespace=V1_NAMESPACE)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome in ('launched', 'completed'):
        if len(detail.agents) > 1:
            ctx.lost.append('Codex spawn_agent result carries only one agent')
        ag = detail.agents[0] if detail.agents else None
        if ag:
            dropped = [k for k in ('output_file_path', 'workspace_paths', 'workspace_branch', 'session_url')
                       if getattr(ag, k) is not None]
            if dropped:
                ctx.lost.append(f'Codex spawn_agent omitted agent metadata: {", ".join(dropped)}')
        agent_id = (ag.agent_id or ag.name or '') if ag else ''
        nickname = (ag.nickname if ag and ag.nickname is not None
                    else (ag.name if ag and ag.agent_id and ag.name and ag.name != ag.agent_id else None))
        resp = {'agent_id': agent_id, 'nickname': nickname}
        item = None
        if _is_uuid(ctx.thread_id):
            rec_ids = [agent_id] if _is_uuid(agent_id) else []
            rec_agents = ([{'thread_id': agent_id, 'agent_nickname': nickname, 'agent_role': args.agent_type}]
                          if _is_uuid(agent_id) else [])
            states = {agent_id: 'running'} if _is_uuid(agent_id) else {}
            item = display.collaboration(
                call.call_id, 'spawn_agent', status='completed',
                sender_thread_id=ctx.thread_id,
                receiver_thread_ids=rec_ids,
                receiver_agents=rec_agents,
                agents_states=states,
                prompt=payload.get('message'),
                model=payload.get('model'),
                reasoning_effort=payload.get('reasoning_effort'),
            )
        return (Native(call=native_call, output=_json(resp), nested=resp, item=item),)
    if detail.outcome == 'waiting_permission':
        ctx.lost.append('Codex spawn_agent has no waiting_permission outcome')
        text = _content_text(result.content) or 'waiting for permission'
        return (Native(call=native_call, output=text),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def _write_send_agent_message(call, result, *, ctx):
    args = call.arguments
    if args.broadcast is not None:
        return None
    restored = None
    if args.message_opaque is not None:
        restored = _restore_agent_call(args.message_opaque, call.call_id, ctx=ctx, label='agent message')
    if restored is not None:
        if result is None or result.detail is None:
            return (Native(call=restored),)
        detail = result.detail
        if detail.outcome in ('sent', 'resumed', 'queued', 'replied'):
            item = None
            rec = detail.recipient
            if rec and _is_uuid(rec.id) and _is_agent_path(rec.name):
                item = display.subagent_activity(call.call_id, 'interacted', rec.id, rec.name)
            return (Native(call=restored, output='', item=item),)
        return (Native(call=restored, output=_content_text(result.content)),)

    if args.message_opaque is None and not args.to:
        return None
    payload = {'target': args.to or ''}
    if args.message_opaque is not None:
        payload['message'] = LOST_PROMPT_TEXT
    elif args.message is not None:
        payload['message'] = args.message
    elif args.message_parts:
        payload['items'] = _write_collab_items(args.message_parts, ctx=ctx)
    elif args.message_object is not None:
        payload['message'] = _json(args.message_object)
    else:
        payload['message'] = ''
    if args.interrupt is not None:
        payload['interrupt'] = args.interrupt

    dropped = [k for k in ('summary', 'notify_when_idle') if getattr(args, k) is not None]
    if dropped:
        ctx.lost.append(f'Codex send_input omitted fields: {", ".join(dropped)}')

    native_call = calls.tool_call('send_input', payload, call.call_id, namespace=V1_NAMESPACE)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome in ('sent', 'resumed', 'queued', 'replied'):
        if detail.outcome == 'replied' and result.content:
            ctx.lost.append('Codex send_input does not carry an inline reply')
        resp = {'submission_id': detail.submission_id or ''}
        item = None
        if _is_uuid(ctx.thread_id) and _is_uuid(args.to):
            rec_name = detail.recipient.name if detail.recipient else None
            item = display.collaboration(
                call.call_id, 'send_input', status='completed',
                sender_thread_id=ctx.thread_id,
                receiver_thread_ids=[args.to],
                receiver_agents=[{'thread_id': args.to, 'agent_nickname': rec_name, 'agent_role': None}],
                agents_states={args.to: 'running'},
                prompt=payload.get('message'),
            )
        return (Native(call=native_call, output=_json(resp), nested=resp, item=item),)
    text = _content_text(result.content) or f'send_input {detail.outcome}'
    return (Native(call=native_call, output=text),)


def _write_list_agents(call, result, *, ctx):
    if not ctx.target or ctx.target.multi_agent_version not in ('v2', 'v3'):
        return None
    args = call.arguments
    namespace = ctx.target.agent_namespace
    payload = {}
    if args.path_prefix is not None:
        payload['path_prefix'] = args.path_prefix
    dropped = [k for k in ('scope', 'query', 'channel', 'cursor') if getattr(args, k) is not None]
    if dropped:
        ctx.lost.append(f'Codex list_agents omitted filters: {", ".join(dropped)}')
    native_call = calls.tool_call('list_agents', payload, call.call_id, namespace=namespace)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome == 'ok':
        if detail.notes:
            ctx.lost.append('Codex list_agents does not carry section notes')
        lost_fields = set()
        agents = []
        for rec in detail.agents:
            for field in ('type', 'group', 'last_activity_at', 'transcript_path'):
                if getattr(rec, field) is not None:
                    lost_fields.add(field)
            agents.append({
                'agent_name': rec.name or rec.id or rec.ref or '',
                'agent_status': _format_agent_status(rec.state or 'running', rec.state_detail),
            })
        if lost_fields:
            ctx.lost.append(f'Codex list_agents omitted agent fields: {", ".join(sorted(lost_fields))}')
        resp = {'agents': agents}
        return (Native(call=native_call, output=_json(resp), nested=resp),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def _write_stop_agent(call, result, *, ctx):
    args = call.arguments
    if args.all is True or not args.targets:
        return None
    if args.mode == 'interrupt':
        ctx.lost.append('Codex close_agent closes the agent instead of only interrupting its turn')
    if result is not None and result.detail is not None and result.detail.outcome in (
            'stopped', 'unconfirmed', 'none_active', 'partial'):
        dropped = [k for k in ('description', 'stopped_count', 'stopped_names')
                   if getattr(result.detail, k) is not None]
        if dropped:
            ctx.lost.append(f'Codex close_agent omitted result metadata: {", ".join(dropped)}')
    natives = []
    for target in args.targets:
        native_call = calls.tool_call('close_agent', {'target': target}, call.call_id, namespace=V1_NAMESPACE)
        if result is None or result.detail is None:
            natives.append(Native(call=native_call))
            continue
        detail = result.detail
        if detail.outcome in ('stopped', 'unconfirmed', 'none_active', 'partial'):
            if detail.previous_status is not None:
                prev = _format_agent_status(detail.previous_status, _content_text(result.content) or None)
            elif detail.outcome == 'none_active':
                prev = 'not_found'
            else:
                prev = 'running'
            resp = {'previous_status': prev}
            item = None
            if _is_uuid(ctx.thread_id) and _is_uuid(target):
                item = display.collaboration(
                    call.call_id, 'close_agent', status='completed',
                    sender_thread_id=ctx.thread_id,
                    receiver_thread_ids=[target],
                    receiver_agents=[{'thread_id': target, 'agent_nickname': None, 'agent_role': None}],
                    agents_states={target: prev},
                )
            natives.append(Native(call=native_call, output=_json(resp), nested=resp, item=item))
        else:
            natives.append(Native(call=native_call, output=_content_text(result.content)))
    return tuple(natives)


def _write_wait_agent(call, result, *, ctx):
    args = call.arguments
    if args.targets:
        payload = {'targets': list(args.targets)}
        if args.timeout_ms is not None:
            payload['timeout_ms'] = args.timeout_ms
        native_call = calls.tool_call('wait_agent', payload, call.call_id, namespace=V1_NAMESPACE)
        if result is None or result.detail is None:
            return (Native(call=native_call),)
        detail = result.detail
        if detail.outcome in ('finished', 'timed_out', 'activity', 'interrupted'):
            status_map = {
                st.agent_id: _format_agent_status(st.state, st.state_detail)
                for st in (detail.statuses or ())
            }
            resp = {'status': status_map, 'timed_out': detail.outcome == 'timed_out'}
            item = None
            if _is_uuid(ctx.thread_id):
                valid_states = {k: v for k, v in status_map.items() if _is_uuid(k)}
                is_failed = any(v == 'not_found' or (isinstance(v, dict) and 'errored' in v)
                                for v in valid_states.values())
                item = display.collaboration(
                    call.call_id, 'wait', status='failed' if is_failed else 'completed',
                    sender_thread_id=ctx.thread_id,
                    receiver_thread_ids=list(valid_states),
                    receiver_agents=[{'thread_id': k, 'agent_nickname': None, 'agent_role': None}
                                     for k in valid_states],
                    agents_states=valid_states,
                )
            return (Native(call=native_call, output=_json(resp), nested=resp, item=item),)
        return (Native(call=native_call, output=_content_text(result.content)),)

    if not ctx.target or ctx.target.multi_agent_version not in ('v2', 'v3'):
        return None
    namespace = ctx.target.agent_namespace
    payload = {'timeout_ms': args.timeout_ms} if args.timeout_ms is not None else {}
    native_call = calls.tool_call('wait_agent', payload, call.call_id, namespace=namespace)
    if result is None or result.detail is None:
        return (Native(call=native_call),)
    detail = result.detail
    if detail.outcome in ('activity', 'finished', 'interrupted', 'timed_out'):
        if detail.outcome == 'timed_out':
            message = 'Wait timed out.'
        elif detail.outcome == 'interrupted':
            message = 'Wait interrupted by new input.'
        else:
            message = 'Wait completed.'
        if detail.timeout_clamped_to_ms is not None and args.timeout_ms is not None:
            message += (f'\n\nRequested timeout of {args.timeout_ms}ms was clamped '
                        f'to the minimum of {detail.timeout_clamped_to_ms}ms.')
        resp = {'message': message, 'timed_out': detail.outcome == 'timed_out'}
        item = None
        if _is_uuid(ctx.thread_id):
            item = display.collaboration(
                call.call_id, 'wait', status='completed', sender_thread_id=ctx.thread_id,
            )
        return (Native(call=native_call, output=_json(resp), nested=resp, item=item),)
    return (Native(call=native_call, output=_content_text(result.content)),)


def write(call, result, *, ctx) -> tuple[Native, ...] | None:
    tool = call.tool
    if tool == 'spawn_agent':
        return _write_spawn_agent(call, result, ctx=ctx)
    if tool == 'send_agent_message':
        return _write_send_agent_message(call, result, ctx=ctx)
    if tool == 'list_agents':
        return _write_list_agents(call, result, ctx=ctx)
    if tool == 'stop_agent':
        return _write_stop_agent(call, result, ctx=ctx)
    if tool == 'wait_agent':
        return _write_wait_agent(call, result, ctx=ctx)
    return None
