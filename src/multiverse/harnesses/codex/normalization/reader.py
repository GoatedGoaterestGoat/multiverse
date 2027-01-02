"""Normalize a selected Codex history. The transcript provider owns storage and rollbacks."""
from collections import defaultdict
from dataclasses import replace

from multiverse import normalized_transcript as n

from . import fragments, tool_reader
from .context import Context
from ..transcripts import mapping, string, turn_settings


_COUNTERS = {'input_tokens': 'input_tokens', 'output_tokens': 'output_tokens', 'total_tokens': 'total_tokens',
             'cached_input_tokens': 'cached_input_tokens', 'cache_write_input_tokens': 'cache_write_tokens',
             'reasoning_output_tokens': 'reasoning_tokens'}
_CHECKPOINT = ('compaction', 'context_compaction', 'compaction_summary')


def _usage(values):
    fields = {key: values[k] for k, key in _COUNTERS.items()
              if type(values.get(k)) is int and values[k] >= 0}
    return n.TokenUsage(**fields) if fields else None


def _checkpoint(payload, ctx, conversation, handlers):
    """Keep compacted inputs as entries, independent of the pre-compaction conversation."""
    replacement = payload.get('replacement_history')
    summary = string(payload.get('message'))
    if summary:
        summary = summary.removeprefix(fragments.SUMMARY_PREFIX)
    items, opaque = [], []
    annotations = payload.get('replacement_history_metadata')
    for i, item in enumerate(replacement if isinstance(replacement, list) else ()):
        if not isinstance(item, dict):
            ctx.lost.append('Unreadable Codex checkpoint input omitted')
            continue
        if isinstance(item.get('content'), list) and fragments.is_compaction_summary(item):
            text = string(mapping(item['content'][0]).get('text'))
            if text:
                summary = text.removeprefix(fragments.SUMMARY_PREFIX)
            continue
        meta = annotations[i] if isinstance(annotations, list) and i < len(annotations) else None
        items.append({'type': 'response_item', 'payload': item, 'metadata': meta or {}})
    tools = tool_reader.project(items, [ctx] * len(items), handlers)
    kept = []
    for i, row in enumerate(items):
        if row['payload'].get('type') in _CHECKPOINT:
            # One native message may become zero or several kept entries.
            opaque.append((len(kept), row['payload']))
            continue
        batch = _entries(items, i, tools, ctx, conversation, handlers, label='checkpoint', source=None)
        if len(batch) > 1 and row['payload'].get('type') == 'message':
            batch = tuple(replace(e, group_id=f'checkpoint:{i}') for e in batch)
        kept.extend(batch)
    return n.Compaction(summary=summary, kept=tuple(kept),
                        opaque=ctx.opaque('codex-compaction', opaque) if opaque else None)


def _entries(rows, i, tools, ctx, conversation, handlers, *, label, source):
    row = rows[i]
    payload = mapping(row.get('payload'))
    if i in tools:
        return tuple(n.Entry(body=body, role='assistant' if isinstance(body, n.ToolCall) else 'harness')
                     for body in tools[i])
    if row.get('type') == 'compacted':
        return (n.Entry(body=_checkpoint(payload, ctx, conversation, handlers), role='harness'),)
    if row.get('type') == 'response_item' and payload.get('type') in _CHECKPOINT:
        saved = ctx.opaque('codex-compaction', [(0, payload)])
        return (n.Entry(body=n.Compaction(opaque=saved), role='harness'),)
    previous = rows[i-1] if i else None
    following = rows[i+1] if i+1 < len(rows) else None
    return conversation.read(row, ctx=ctx, label=label, source=source, previous=previous, following=following)


def _settings(rows, selected, ctx):
    """Track native turn IDs independently of prompt-based public turn boundaries."""
    active = ctx.turn_id
    contexts, starts, ends, usage = [], {}, {}, defaultdict(list)
    prompted = False
    for row, fact in zip(rows, selected):
        payload = mapping(row.get('payload'))
        kind = payload.get('type')
        turn_id = string(payload.get('turn_id'))
        if row.get('type') == 'event_msg':
            if kind in ('task_started', 'turn_started'):
                active = turn_id
                prompted = False
                if active:
                    starts.setdefault(active, row)
                ctx = replace(ctx, turn_id=active)
            elif kind in ('task_complete', 'turn_complete', 'turn_aborted') and turn_id:
                ends[turn_id] = row
                if active == turn_id:
                    active = None
                    ctx = replace(ctx, turn_id=None)
        elif row.get('type') == 'turn_context':
            model, _ = turn_settings(payload)
            if turn_id and turn_id != active:
                prompted = False
            active = turn_id or active
            ctx = replace(ctx, cwd=string(payload.get('cwd')) or ctx.cwd, model=model or ctx.model, turn_id=active)
        elif row.get('type') == 'token_usage_record' and turn_id:
            if _usage(mapping(payload.get('turn_token_usage'))):
                usage[turn_id].append({key: payload.get(key) for key in ('usage', 'turn_token_usage', 'model')}
                                      | {'at': string(row.get('timestamp'))})
        if fact.label in ('prompt', 'command'):
            if prompted:
                active = None
                ctx = replace(ctx, turn_id=None)
            prompted = True
        contexts.append(ctx)
    return contexts, starts, ends, usage


def _finish(entries, kind, anchor, ctx, starts, ends, usage, effort):
    if kind == 'preamble':
        return n.Turn(id=anchor, kind=kind, entries=tuple(entries), source='harness',
                      source_harness='codex', source_format='codex-jsonl',
                      in_context=any(entry.in_context for entry in entries))
    native = ctx.turn_id
    start = starts.get(native, {})
    end = ends.get(native, {})
    fields = mapping(end.get('payload'))
    state = reason = None
    if fields.get('type') == 'turn_aborted':
        state, reason = 'interrupted', string(fields.get('reason'))
    elif fields.get('error') is not None:
        state, reason = 'error', string(mapping(fields['error']).get('message'))
    elif end:
        state = 'finished'
    records = usage.get(native, [])
    counters = _usage(records[-1]['turn_token_usage']) if records else None
    first = next((entry.body for entry in entries if isinstance(entry.body, (n.Prompt, n.AgentMessage,
                     n.TaskNotice, n.ScheduledPrompt, n.UserShell, n.UserCommand))), None)
    if isinstance(first, n.Prompt):
        source = first.source or 'person'
    elif isinstance(first, n.AgentMessage):
        source = 'agent'
    elif isinstance(first, n.TaskNotice):
        source = 'task_notice'
    elif isinstance(first, n.ScheduledPrompt):
        source = 'schedule'
    elif isinstance(first, (n.UserCommand, n.UserShell)):
        source = 'person'
    else:
        source = 'harness'
    return n.Turn(id=anchor, kind=kind, entries=tuple(entries), source=source,
                  source_harness='codex', source_format='codex-jsonl',
                  started_at=string(start.get('timestamp')), ended_at=string(end.get('timestamp')),
                  end_state=state, end_reason=reason, model=ctx.model, effort=effort, usage=counters,
                  in_context=any(entry.in_context for entry in entries),
                  native=ctx.opaque('codex-turn', {'usage_records': records}) if records else None)


def read(selected, *, conversation, handlers, header=None, generation=None, partial=False,
         tip=None, gap=None, summary=None, delivery_rows=(), mcp_servers=(), account=None,
         turn_kinds=None, inherited=None):
    """Read provider rows with original cursors. Only core-confirmed inputs count as mv2 deliveries."""
    rows = [r.data if isinstance(r.data, dict) else {} for r in selected]
    if header is None:
        header = next((mapping(r.get('payload')) for r in rows if r.get('type') == 'session_meta'), {})
    base = Context(cwd=string(header.get('cwd')) or '', provider=string(header.get('model_provider')),
                   account=string(header.get('creator_account_id')) or account, thread_id=string(header.get('id')),
                   non_prefixed_servers=mcp_servers)
    # A previous turn can supply the workspace and model, never its identity or usage.
    initial = replace(base, cwd=string((inherited or {}).get('cwd')) or base.cwd,
                      model=turn_settings(inherited or {})[0])
    contexts, starts, ends, usage = _settings(rows, selected, initial)
    for i, fact in enumerate(selected):
        if (settings := getattr(fact, 'pair_context', None)) is not None:
            contexts[i] = replace(base, cwd=string(settings.get('cwd')) or base.cwd, model=turn_settings(settings)[0])
    tools = tool_reader.project(rows, contexts, handlers, history_mode=header.get('history_mode'))
    grouped, anchors, efforts = defaultdict(list), {}, {}
    input_ids = {string(mapping(row.get('payload')).get('id')) for row in rows
                 if row.get('type') == 'response_item' and mapping(row.get('payload')).get('role') == 'user'}
    for i, (fact, row, ctx) in enumerate(zip(selected, rows, contexts)):
        if getattr(fact, 'pair_context', None) is not None:
            continue
        if not row:
            ctx.lost.append('Unreadable Codex row omitted')
            continue
        if row.get('type') == 'turn_context' and ctx.turn_id is not None:
            efforts[ctx.turn_id] = turn_settings(mapping(row.get('payload')))[1]
        realtime = row.get('type') == 'realtime_item'
        if realtime and string(mapping(row.get('payload')).get('input_item_id')) in input_ids:
            continue
        source = 'mv2' if i in delivery_rows else 'agent' if fact.source == 'peer' else None
        batch = _entries(rows, i, tools, ctx, conversation, handlers, label=fact.label, source=source)
        if not batch:
            continue
        key = fact.turn or 'preamble'
        if key not in anchors or fact.label in ('prompt', 'command'):
            kind = 'preamble' if key == 'preamble' else 'command' if fact.label == 'command' else 'prompt'
            anchors[key] = ((turn_kinds or {}).get(key, kind), ctx)
        # Public cursors depend on the agent and generation. Only in-memory
        # input without a native view needs a local row number.
        group = None
        if len(batch) > 1:
            group = getattr(fact, 'native_row', None) or f'row:{i}'
        for j, entry in enumerate(batch):
            if realtime and entry.ref:
                input_ids.add(entry.ref)
            grouped[key].append(replace(entry, at=string(fact.at) or entry.at, ref=fact.ref or entry.ref, cursor=fact.cursor,
                                        part_index=entry.part_index if entry.part_index is not None else j,
                                        group_id=entry.group_id or group,
                                        working_dir=ctx.cwd or None, phase=string(entry.phase) if entry.role == 'assistant' else None,
                                        stop=fact.stop, abandoned=fact.abandoned, in_context=fact.in_context))
    turns = tuple(_finish(entries, anchors[key][0], key, anchors[key][1], starts, ends, usage,
                          efforts.get(anchors[key][1].turn_id)) for key, entries in grouped.items())
    return n.NormalizedTranscript(turns=turns, partial=partial, session_id=base.thread_id,
                                  generation=generation, cwd=base.cwd or None,
                                  system=string(mapping(header.get('base_instructions')).get('text')),
                                  title=string(header.get('thread_name')), tip=tip, gap=gap, summary=summary,
                                  lost=tuple(base.lost))
