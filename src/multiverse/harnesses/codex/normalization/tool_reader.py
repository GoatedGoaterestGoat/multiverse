"""Project the Codex model stream and its UI evidence without interpreting JS."""
from collections import defaultdict
from dataclasses import asdict, replace
import json
import re

from multiverse import normalized_transcript as n

from . import cells, interruptions, mcp, media
from .calls import CallIndex
from ..transcripts import string


def _content(body, ctx):
    if body is None:
        return ()
    if isinstance(body, list) and all(isinstance(part, dict) for part in body):
        return media.read_parts(body, ctx=ctx)
    if not isinstance(body, str):
        body = json.dumps(body, ensure_ascii=False)
    return (n.TextPart(text=body),)


def _other(call, output, ctx):
    arguments = call.get('arguments', call.get('input'))
    if call.get('encrypted_function_args'):
        arguments = None
    elif call.get('type') == 'function_call' and isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            pass
    args = n.OtherToolArgs(name=string(call.get('name')) or call['type'],
                           namespace=string(call.get('namespace')), arguments=arguments,
                           native=ctx.opaque('codex-tool-call', call))
    request = n.ToolCall(call_id=call['call_id'], arguments=args)
    result = None
    if output is not None:
        # Preserve native text block boundaries. Media and private blocks
        # have their own typed parts, and must not be duplicated in a blob.
        body = output.get('output')
        plain = isinstance(body, str) or isinstance(body, list) and all(
            isinstance(part, dict) and part.get('type') == 'input_text' for part in body)
        detail = n.OtherToolDetail(outcome='ok', native=ctx.opaque('codex-tool-output', output) if plain else None)
        result = n.ToolResult(call_id=request.call_id, detail=detail, content=_content(output.get('output'), ctx))
    return n.ScriptAction(call=request, result=result)


def _exec(call, output, nested, ctx):
    params = cells.parse_exec_source(call['input'])
    pragma = params.pop('pragma', None)
    request = n.ToolCall(call_id=call['call_id'], arguments=n.RunScriptArgs(**params),
                         native=ctx.opaque('codex-exec-pragma', pragma) if pragma else None)
    if output is None:
        return n.ScriptAction(call=request)
    body = output.get('output')
    notice = cells.is_notification(output)
    parsed = None if notice else cells.parse_output(body)
    extra = {'notify': True} if notice else {}
    if parsed:
        body = parsed.pop('content')
        if 'overhead' in parsed:
            extra['overhead'] = parsed.pop('overhead')
    detail = n.RunScriptDetail(**(parsed or {'outcome': 'raw'}), actions=nested)
    result = n.ToolResult(call_id=request.call_id, detail=detail, content=_content(body, ctx),
                          native=ctx.opaque('codex-exec-output', extra) if extra else None)
    return n.ScriptAction(call=request, result=result)


def _dispatch(call, output, item, ctx, handlers, nested=()):
    body = output.get('output') if output else None
    notice, header = None, None
    if output and not cells.is_notification(output):
        if isinstance(body, str):
            notice = interruptions.parse(body)
        if not notice and call and mcp.identify(call.get('namespace'), call.get('name'), item,
                                               non_prefixed_servers=ctx.non_prefixed_servers):
            if isinstance(body, str):
                match = re.match(r'((?:Wall time: \d+\.\d{4} seconds\n)?Output:\n)', body)
                if match:
                    header = match[1]
                    notice = interruptions.parse(body[match.end():])
            elif (isinstance(body, list) and len(body) == 2 and
                  all(isinstance(b, dict) and b.get('type') == 'input_text' for b in body)):
                if re.fullmatch(r'(?:Wall time: \d+\.\d{4} seconds\n)?Output:', body[0].get('text', '')):
                    header = body[0]
                    notice = interruptions.parse(body[1].get('text', ''))
    # In Code Mode the app refusal survives only on the display item.
    if call is None and item and item.get('type') == 'McpToolCall' and isinstance(item.get('error'), dict):
        if item['error'].get('message') == interruptions.MCP_SUBAGENT_APPROVAL:
            notice = interruptions.Notice('mcp_subagent_approval')
    if notice and notice.form == 'mcp_subagent_approval':
        binding = mcp.identify((call or {}).get('namespace'), (call or {}).get('name'), item,
                               non_prefixed_servers=ctx.non_prefixed_servers)
        if binding is None or binding.server != 'codex_apps':
            notice = None
    supplied = None if notice else output
    script = (call and call.get('type') == 'custom_tool_call' and call.get('name') == 'exec'
              and call.get('namespace') in (None, 'functions') and isinstance(call.get('input'), str))
    action = None
    if script:
        action = _exec(call, supplied, nested, ctx)
    else:
        for handler in handlers:
            action = handler.read(call, supplied, item, ctx=ctx)
            if action is not None:
                break
    if action is None:
        if not call:
            return None
        action = _other(call, supplied, ctx)
    if notice:
        detail = n.RunScriptDetail(outcome='terminated', actions=nested) if script and nested else None
        result = n.ToolResult(call_id=action.call.call_id, tool=action.call.tool,
                              detail=detail,
                              interruption=interruptions.classify(notice),
                              native=ctx.opaque('codex-interruption', dict(asdict(notice), header=header)))
        action = replace(action, result=result)
    return action


def project(rows, contexts, handlers, *, history_mode=None, displays=None, index=None):
    """Index entries by source row. Calls and later results retain their own positions."""
    if index is None:
        index = CallIndex.build(rows)
    direct, nested, standalone = {}, defaultdict(list), {}
    if displays is None:
        displays = cells.project_actions(rows, history_mode=history_mode)
    for display in displays:
        if display.direct_index is not None:
            direct[display.direct_index] = display.item
            continue
        i = display.index
        ctx = contexts[i]
        action = _dispatch(None, None, display.item, ctx, handlers)
        if action is None:
            ctx.lost.append('Codex display action could not be identified')
            continue
        action = replace(action, ref=display.item['id'], at=rows[i].get('timestamp'))
        if display.exec_index is not None:
            nested[display.exec_index].append((i, action))
        else:
            standalone[i] = action
            if display.ambiguous:
                ctx.lost.append('Overlapping Codex scripts left an action without a unique owner')

    entries = defaultdict(list)
    for i, positions in index.outputs.items():
        ctx = contexts[i]
        payload = rows[i]['payload']
        if (payload.get('type') == 'function_call' and payload.get('name') == 'resume_agent'
                and payload.get('namespace') in (None, 'functions', 'multi_agent_v1')):
            ctx.lost.append('Codex V1 resume_agent has no normalized equivalent')
            continue
        call_id = string(payload.get('call_id')) or string(payload.get('id')) or f'item_{i}'
        call = dict(payload, call_id=call_id)
        terminal = next((p for p in reversed(positions) if not cells.is_notification(rows[p]['payload'])), None)
        if terminal is None:
            standalone.update(nested.pop(i, ()))
        for p in positions or [None]:
            output = rows[p]['payload'] if p is not None else None
            actions = tuple(a for _, a in nested.get(i, ())) if p == terminal else ()
            action = _dispatch(call, output, direct.get(i), ctx, handlers, actions)
            if not entries[i]:
                unanswered = terminal is None and (action.result is None or bool(positions))
                entries[i].append(replace(action.call, unanswered=unanswered))
            if action.result is not None:
                entries[p if p is not None else i].append(action.result)
    for i, action in standalone.items():
        entries[i].append(replace(action.call, unanswered=action.result is None))
        if action.result is not None:
            entries[i].append(action.result)
    for i in index.unpaired:
        ctx = contexts[i]
        ctx.lost.append('Codex tool output without a matching call was kept as a harness note')
        entries[i].append(n.HarnessNote(content=_content(rows[i]['payload'].get('output'), ctx),
                                        event='unpaired_tool_output'))
    return dict(entries)
