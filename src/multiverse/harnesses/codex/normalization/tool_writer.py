"""Prepare native model and display rows at their original call and result positions."""
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import fields, is_dataclass, replace
import json
import re
from uuid import uuid4

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex import async_questions

from . import cells, interruptions, mcp, media
from .calls import OUTPUT_TYPES, tool_call, tool_output
from .context import Native


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _saved(blob, format):
    if blob and blob.harness == 'codex' and blob.format == format:
        return blob.to_json()
    return None


def _body(result, ctx):
    if not result:
        return None
    if all(isinstance(part, n.TextPart) for part in result.content):
        return ''.join(part.text for part in result.content)
    return media.write_parts(result.content, ctx=ctx)


def _public_fields(record, tool, ctx):
    """Strip typed private fields and parts without interpreting user-supplied JSON keys."""
    def clean(source, encoded):
        if is_dataclass(source):
            for field in fields(source):
                value = getattr(source, field.name)
                if isinstance(value, n.OpaquePayload):
                    encoded.pop(field.name, None)
                    ctx.lost.append(f'Private {tool} field omitted from foreign pair')
                elif field.name in encoded:
                    clean(value, encoded[field.name])
        elif isinstance(source, tuple) and isinstance(encoded, list):
            for index in reversed(range(len(source))):
                if isinstance(source[index], n.OpaquePayload):
                    del encoded[index]
                    ctx.lost.append(f'Private {tool} part omitted from foreign pair')
                else:
                    clean(source[index], encoded[index])

    data = n.to_data(record)
    clean(record, data)
    return data


# History can be read later under a different model or feature set. Reserve
# legacy spellings too, including agent tools whose namespace is configurable.
_CODEX_NAMES = frozenset({
    'exec', 'wait', 'new_context', 'get_context_remaining', 'shell', 'shell_command', 'local_shell', 'exec_command',
    'wait_for_environment', 'request_plugin_install', 'list_available_plugins_to_install',
    'write_stdin', 'apply_patch', 'view_image', 'update_plan', 'tool_search',
    'request_user_input', 'request_user_input_async', 'send_message_to_user_async',
    'request_permissions', 'create_goal', 'get_goal', 'update_goal', 'environment_info',
    'spawn_agent', 'send_input', 'send_message', 'followup_task', 'list_agents', 'close_agent',
    'stop_agent', 'interrupt_agent', 'wait_agent', 'resume_agent', 'list_agent_models',
    'list_mcp_resources', 'list_mcp_resource_templates', 'read_mcp_resource',
})
_CODEX_NAMESPACES = frozenset({
    'clock', 'web', 'image_gen', 'memories', 'notes', 'history', 'skills', 'codex_tui',
    'codex_settings', 'goals', 'permissions', 'message_user', 'multi_agent_v1', 'collaboration',
})


def _foreign_identity(name, namespace, ctx):
    # A server namespace alone is enough for the reader to classify an MCP
    # call. Prefix that namespace as well, retaining the original spelling.
    if namespace and (namespace.startswith(('mcp__', 'codex_apps__'))
                      or (ctx.target and namespace in ctx.target.non_prefixed_servers)
                      or (namespace, name) in ctx.mcp_names.values()):
        return 'foreign_' + name, 'foreign_' + namespace
    if (name in _CODEX_NAMES or name.startswith('mcp__') or namespace in _CODEX_NAMESPACES
            or name.rpartition('.')[0] in _CODEX_NAMESPACES):
        name = 'foreign_' + name
    return name, namespace


def _foreign(call, result, ctx):
    """Never install a foreign tool or copy opaque native fields into its public JSON."""
    name = call.tool
    args = call.arguments
    namespace = None
    if isinstance(args, n.OtherToolArgs):
        original = _saved(args.native, 'codex-tool-call')
        if original and original.get('type') in OUTPUT_TYPES:
            original.pop('id', None)
            original['call_id'] = call.call_id
            if original.get('encrypted_content') and not ctx.matches(args.native):
                original.pop('encrypted_content')
                ctx.lost.append('Unverified encrypted content was omitted from a Codex tool call')
            if original.get('encrypted_function_args') and not ctx.matches(args.native):
                original.pop('encrypted_function_args')
                original['arguments'] = '{}'
                ctx.lost.append('Unverified encrypted arguments were omitted from a Codex tool call')
            if result and isinstance(result.detail, n.OtherToolDetail) and not result.interruption:
                saved = _saved(result.detail.native, 'codex-tool-output')
                if saved and 'output' in saved:
                    candidate = saved['output']
                    # Keep text block boundaries. Media and encrypted parts
                    # must pass the destination's capability and login checks.
                    if isinstance(candidate, str) or (isinstance(candidate, list) and all(
                            isinstance(p, dict) and p.get('type') == 'input_text' for p in candidate)):
                        return Native(call=original, output=candidate)
            return Native(call=original, output=_body(result, ctx))
        name, namespace = args.name, args.namespace
        raw = args.arguments
        value = {} if raw is None else dict(raw) if isinstance(raw, Mapping) else {'input': raw}
    else:
        value = _public_fields(args, name, ctx)
    body = _body(result, ctx)
    if result and result.detail and not result.interruption:
        detail = _json(_public_fields(result.detail, name, ctx))
        if isinstance(body, list):
            body.append({'type': 'input_text', 'text': detail})
        else:
            body = body + '\n' + detail if body else detail
    name, namespace = _foreign_identity(name, namespace, ctx)
    return Native(call=tool_call(name, value, call.call_id, namespace=namespace), output=body)


def _script(call, result, ctx):
    args = call.arguments
    payload = cells.exec_call(call.call_id, args.source, yield_time_ms=args.yield_time_ms,
                              max_output_tokens=args.max_output_tokens,
                              pragma=_saved(call.native, 'codex-exec-pragma'))
    if not result or result.interruption:
        return Native(call=payload)
    detail = result.detail
    if detail.outcome == 'raw':
        return Native(call=payload, output=_body(result, ctx))
    extra = _saved(result.native, 'codex-exec-output') or {}
    output = cells.cell_output(call.call_id, media.write_parts(result.content, ctx=ctx),
                               outcome=detail.outcome, wall_time_ms=detail.wall_time_ms,
                               cell_id=detail.cell_id, overhead=extra.get('overhead'))
    return Native(call=payload, output=output['output'])


def _convert(call, result, ctx, handlers):
    if call.tool == 'run_script':
        if ctx.target.tool_mode == 'direct':
            # For a cell without an expandable action, retain the script and
            # its native status (including a running cell ID) as a foreign pair.
            payload = tool_call('run_script', _public_fields(call.arguments, call.tool, ctx), call.call_id)
            output = _script(call, result, ctx).output
            return (Native(call=payload, output=output),), False
        return (_script(call, result, ctx),), False
    for handler in handlers:
        native = handler.write(call, result, ctx=ctx)
        if native:
            return native, True
    return (_foreign(call, result, ctx),), False


def _binding(call):
    args = call.arguments
    if isinstance(args, n.McpCallArgs) and args.server and args.tool:
        return mcp.Tool(args.server, args.tool, args.connector_id, args.connector_name, args.environment_id)
    return None


def _bindings(body):
    if isinstance(body, n.ToolCall):
        if binding := _binding(body):
            yield binding
    elif isinstance(body, n.Compaction):
        for entry in body.kept:
            if not entry.abandoned:
                yield from _bindings(entry.body)
    elif isinstance(body, n.ToolResult) and isinstance(body.detail, n.RunScriptDetail):
        for action in body.detail.actions:
            yield from _bindings(action.call)
            yield from _bindings(action.result)


def mcp_names(entries, target):
    """Resolve collisions once, including checkpoint history and recorded script actions."""
    tools = {binding for entry in entries if not entry.abandoned for binding in _bindings(entry.body)}
    return mcp.callable_names(tools, prefix=target.mcp_prefix, non_prefixed_servers=target.non_prefixed_servers,
                              environment_qualified=True)


def _wrap(native, call, result, ctx, routable):
    """Only JS-visible tools run inside Code Mode. A saved script is already framed."""
    if native.direct or (result and result.interruption) or native.call.get('encrypted_content'):
        return native
    if isinstance(native.output, list) and any(isinstance(p, dict) and
            (p.get('file_id') or p.get('type') == 'encrypted_content') for p in native.output):
        return native
    binding = _binding(call)
    if not routable or not ctx.target.use_script(native.call, binding=binding):
        return native
    nested = native.nested if native.nested is not None else native.output
    try:
        script, output = cells.one_call(native.call, nested, wall_time_ms=native.wall_time_ms,
                                        is_mcp=binding is not None)
    except (ValueError, TypeError):
        ctx.lost.append(f'{call.tool} was kept direct because Code Mode could not represent its result')
        return native
    # A matching ID denotes an echo of a direct call on read. The nested
    # handler has its own identity, distinct from the enclosing cell.
    item = dict(native.item, id=ctx.new_id()) if native.item else None
    return replace(native, call=script, output=output['output'], item=item)


def _rows_for_result(rows, native, result, ctx, handlers):
    if native.item is not None:
        rows.append(('display', native.item))
    if result is None:
        return
    if isinstance(result.detail, n.RunScriptDetail):
        for action in result.detail.actions:
            inner = replace(action.call, call_id='call_' + uuid4().hex)
            # Only the display item is emitted. Losses from synthesizing a
            # direct tool result do not apply to the stored JS output.
            converted, _ = _convert(inner, action.result, replace(ctx, lost=[]), handlers)
            for child in converted:
                if child.item is not None:
                    rows.append(('display', child.item))
                else:
                    ctx.lost.append(f'No Codex display record for nested {inner.tool}')
    if not OUTPUT_TYPES.get(native.call['type']):
        return
    body = native.output
    if result.interruption and native.call['type'] == 'tool_search_call':
        body = []
        ctx.lost.append('Codex tool search records an empty list for an interruption')
    elif result.interruption:
        text = interruptions.sentence(result, result.tool, lost=ctx.lost)
        if result.content:
            parts = media.write_parts(result.content, ctx=ctx)
            suffix = text if isinstance(text, list) else [{'type': 'input_text', 'text': text}]
            body = [*parts, *suffix]
        else:
            body = text
    payload = tool_output(native.call, body if body is not None else '')
    if (result.tool == 'run_script' and native.call['type'] == 'custom_tool_call'
            and (_saved(result.native, 'codex-exec-output') or {}).get('notify')):
        payload['name'] = 'exec'
    rows.append(('response_item', payload))


def _completion_notice(launch, result):
    """Read the target agent ID before Code Mode turns the launch JSON into content blocks."""
    value = launch.output
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            value = None
    agent = value.get('agent_id') if isinstance(value, dict) else None
    if not isinstance(agent, str) or not agent:
        agent = next((a.agent_id for a in result.detail.agents if a.agent_id), None)
    notice = n.TaskNotice(task_kind='agent', status='completed', task_id=agent,
                          started_by=launch.call['call_id'], content=result.content, usage=result.detail.usage)
    return n.Entry(body=notice, role='harness')


def _pair_ctx(ctx, sources, call_index, result_index, shell_ids):
    if sources is None:
        return replace(ctx, shell_task_ids=shell_ids)
    call_source = sources[call_index]
    pair_source = call_source if result_index == call_index or call_source == sources[result_index] else None
    return replace(ctx, source_harness=pair_source, shell_task_ids=shell_ids)


def _advance_shells(body, shell_ids, *, call=None):
    """Advance affirmatively-known shell task IDs from one non-abandoned entry body."""
    if isinstance(body, n.TaskNotice):
        if body.task_id and body.task_kind:
            (shell_ids.add if body.task_kind == 'shell' else shell_ids.discard)(body.task_id)
    elif isinstance(body, n.Compaction):
        seen = {}
        for kept in body.kept:
            if kept.abandoned:
                continue
            if isinstance(kept.body, n.ToolCall):
                seen[kept.body.tool, kept.body.call_id] = kept.body
            owner = seen.get((kept.body.tool, kept.body.call_id)) if isinstance(kept.body, n.ToolResult) else None
            _advance_shells(kept.body, shell_ids, call=owner)
    elif isinstance(body, n.ToolCall):
        args = body.arguments
        if isinstance(args, n.TaskControlArgs) and args.task_id:
            if args.script:
                shell_ids.discard(args.task_id)
            elif _saved(body.native, 'codex.write_stdin') is not None:
                shell_ids.add(args.task_id)
        elif isinstance(args, (n.McpTaskControlArgs, n.CancelScheduleArgs)):
            shell_ids.discard(getattr(args, 'task_id', None) or getattr(args, 'schedule_id', None))
        elif isinstance(args, n.StopAgentArgs):
            shell_ids.difference_update(args.targets)
    elif isinstance(body, n.ToolResult) and call is not None:
        detail = body.detail
        if isinstance(detail, n.ShellDetail):
            if detail.task_id:
                shell_ids.add(detail.task_id)
        elif isinstance(detail, n.TaskControlDetail):
            saved = _saved(body.native, 'codex.shell_output')
            if isinstance(saved, dict):
                tid = (call.arguments.task_id if isinstance(call.arguments, n.TaskControlArgs)
                       else None) or saved.get('session_id')
                if isinstance(tid, str) and tid:
                    shell_ids.add(tid)
        elif isinstance(detail, n.RunScriptDetail):
            shell_ids.discard(detail.cell_id)
            for action in detail.actions:
                _advance_shells(action.call, shell_ids)
                if action.result is not None:
                    _advance_shells(action.result, shell_ids, call=action.call)
        elif isinstance(detail, n.SpawnAgentDetail):
            shell_ids.difference_update(a.agent_id for a in detail.agents if a.agent_id)
        elif isinstance(detail, (n.MonitorDetail, n.RunWorkflowDetail, n.McpCallDetail,
                                 n.SchedulePromptDetail, n.TaskBoardDetail)):
            for attr in ('task_id', 'run_id', 'server_task_id', 'schedule_id'):
                shell_ids.discard(getattr(detail, attr, None))


def project(entries, ctx, handlers, *, sources=None, checkpoints=None):
    """Pair parallel calls without collecting all their results at the call site."""
    pending, positions, owners, rows = {}, defaultdict(list), {}, defaultdict(list)
    for i, entry in enumerate(entries):
        if entry.abandoned:
            continue
        body = entry.body
        if isinstance(body, n.ToolCall):
            pending[body.tool, body.call_id] = i
            positions[i] = []
        elif isinstance(body, n.ToolResult):
            owner = pending.get((body.tool, body.call_id))
            if owner is None:
                ctx.lost.append('Omitted the result of a call that is not in the transcript')
                continue
            positions[owner].append(i)
            owners[i] = owner

    shell_ids = set(ctx.shell_task_ids)
    for i, entry in enumerate(entries):
        if entry.abandoned:
            continue
        body = entry.body
        if isinstance(body, n.Compaction):
            if checkpoints is not None:
                checkpoints[i] = frozenset(shell_ids)
            _advance_shells(body, shell_ids)
            continue
        if i not in positions:
            _advance_shells(body, shell_ids, call=entries[owners[i]].body if i in owners else None)
            continue
        targets = positions[i]
        original = body
        if original.tool == 'run_script' and ctx.target.tool_mode == 'direct' and targets:
            final = entries[targets[-1]].body
            if (isinstance(final.detail, n.RunScriptDetail) and final.detail.actions
                    and final.detail.outcome != 'running' and not final.interruption):
                # Direct models see the recorded actions and their real outputs.
                # Never parse or run the script to manufacture missing actions.
                inner = set(shell_ids)
                action_ctx = _pair_ctx(ctx, sources, i, targets[-1], inner)
                for action in final.detail.actions:
                    pair = [n.Entry(body=action.call)]
                    if action.result:
                        pair.append(n.Entry(body=action.result))
                    direct = project(pair, action_ctx, handlers)
                    rows[i].extend(direct.get(0, ()))
                    rows[targets[-1]].extend(direct.get(1, ()))
                    _advance_shells(action.call, inner)
                    if action.result is not None:
                        _advance_shells(action.result, inner, call=action.call)
                ctx.lost.append('Recorded actions replaced the script source and printed output in direct mode')
                continue
            if len(targets) > 1:
                # A foreign function pair can carry only one terminal output.
                ctx.lost.append('Intermediate script notifications were omitted in direct mode')
                targets = targets[-1:]
        call = replace(original, call_id='call_' + uuid4().hex)
        if isinstance(original.arguments, n.AskQuestionAsyncArgs):
            for index in range(len(original.arguments.questions)):
                try:
                    old = async_questions.question_id(original.call_id, index)
                except ValueError:
                    # An oversized ID was never eligible for a tagged reply.
                    continue
                ctx.question_ids[old] = async_questions.question_id(call.call_id, index)
        for seq, position in enumerate(targets or [i]):
            pair_ctx = _pair_ctx(ctx, sources, i, position, shell_ids)
            result = entries[position].body if position != i else None
            if result:
                result = replace(result, call_id=call.call_id)
            converted, routable = _convert(call, result, pair_ctx, handlers)
            for part, native in enumerate(converted):
                if len(converted) > 1:
                    suffix = f'_{part}'
                    base = re.sub('[^A-Za-z0-9_-]', '_', call.call_id)[:64-len(suffix)]
                    identity = base + suffix
                    native = replace(native, call=dict(native.call, call_id=identity),
                                     item=dict(native.item, id=identity) if native.item else None)
                wrapped = _wrap(native, call, result, pair_ctx, routable)
                if seq == 0:
                    rows[i].append(('response_item', wrapped.call))
                _rows_for_result(rows[position], wrapped, result, pair_ctx, handlers)
                if (result and not result.interruption and isinstance(result.detail, n.SpawnAgentDetail)
                        and result.detail.outcome == 'completed'):
                    rows[position].append(('notice', _completion_notice(native, result)))
        _advance_shells(original, shell_ids)
    return dict(rows)
