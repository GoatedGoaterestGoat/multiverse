"""Build a fresh, self-contained Codex root without installing or running it."""
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from multiverse import normalized_transcript as n

from . import fragments, messages, tool_writer
from .context import Context
from .rollout import Rollout
from ..transcripts import mapping, string


def _checkpoint(entry, ctx, conversation, handlers):
    checkpoint = entry.body
    if checkpoint.instructions:
        ctx.lost.append('Codex checkpoints cannot carry compaction instructions')
    replacement, metadata = [], []
    message = checkpoint.summary
    opaque = checkpoint.opaque
    markers = defaultdict(list)
    # Like encrypted reasoning, a normalized checkpoint follows the account and
    # provider across model changes. Raw RunRows keep their own stricter gate.
    if opaque and opaque.format == 'codex-compaction' and ctx.matches(opaque):
        for index, item in opaque.to_json():
            if (type(index) is not int or index < 0 or not isinstance(item, dict)
                    or item.get('type') not in ('compaction', 'context_compaction', 'compaction_summary')):
                raise ValueError('Unsupported Codex checkpoint item')
            markers[min(index, len(checkpoint.kept))].append(item)
    elif opaque and not message:
        message = 'Compaction summary unavailable for this account.'
        ctx.lost.append('The encrypted compaction summary could not be restored')
    plan = tool_writer.project(checkpoint.kept, ctx, handlers)
    for row, _, _ in _entries(checkpoint.kept, ctx, conversation, plan, markers=markers):
        if row['type'] == 'response_item':
            replacement.append(row['payload'])
            metadata.append(row.get('metadata') or {})
    if not markers and message is not None:
        replacement.append(fragments.summary_fragment(message))
        metadata.append({})
    return {'type': 'compacted', 'payload': {
        'message': fragments.SUMMARY_PREFIX + message if message is not None else '',
        'replacement_history': replacement, 'replacement_history_metadata': metadata}}


def _entries(entries, ctx, conversation, plan, **options):
    """Reassemble adjacent parts of one native message, retaining all their source positions."""
    pending = None
    for row, at, index in _rows(entries, ctx, conversation, plan, **options):
        entry = entries[index] if index is not None else None
        payload = row['payload']
        part = (entry is not None and entry.group_id and entry.part_index is not None
                and row['type'] == 'response_item' and payload.get('type') == 'message'
                and payload.get('role') in ('developer', 'system', 'user')
                and conversation.injected_message_part(entry))
        if pending:
            first, _, indexes = pending
            prev = entries[indexes[-1]]
            if (part and index == indexes[-1] + 1 and entry.group_id == prev.group_id
                    and entry.part_index == prev.part_index + 1 and entry.ref == prev.ref
                    and first['payload']['role'] == payload['role'] and first.get('metadata') == row.get('metadata')
                    and messages.extend_message(first['payload'], payload)):
                indexes.append(index)
                continue
            yield pending
            pending = None
        if part:
            pending = row, at, [index]
        else:
            yield row, at, index
    if pending:
        yield pending


def _rows(entries, ctx, conversation, plan, *, offset=0, handlers=(), markers=None, checkpoints=None):
    for i, entry in enumerate(entries):
        if markers:
            for item in markers.get(i, ()):
                yield {'type': 'response_item', 'payload': item}, None, None
        if entry.abandoned:
            continue
        if offset + i in plan:
            for kind, payload in plan[offset + i]:
                if kind == 'notice':
                    for row in conversation.write(payload, ctx=ctx):
                        yield row, entry.at, i
                else:
                    yield {'type': kind, 'payload': payload}, entry.at, i
        elif isinstance(entry.body, n.Compaction):
            if markers is not None:
                raise ValueError('Nested compaction inside a Codex replacement history')
            cp_ctx = replace(ctx, shell_task_ids=checkpoints[offset + i]) if checkpoints and offset + i in checkpoints else ctx
            yield _checkpoint(entry, cp_ctx, conversation, handlers), entry.at, i
        else:
            if isinstance(entry.body, n.Prompt) and entry.body.reply_to in ctx.question_ids:
                reply = replace(entry.body, reply_to=ctx.question_ids[entry.body.reply_to])
                entry = replace(entry, body=reply)
            for row in conversation.write(entry, ctx=ctx):
                yield row, entry.at, i
    if markers:
        for item in markers.get(len(entries), ()):
            yield {'type': 'response_item', 'payload': item}, None, None


def _output(history, row, at, *, turn_index, entry_index, turn_id):
    payload = row['payload']
    if row['type'] == 'display':
        history.display(payload, at=at, turn_index=turn_index, entry_index=entry_index, turn_id=turn_id)
    elif row['type'] == 'event_msg' and payload.get('type') == 'item_completed':
        history.display(payload['item'], at=at, turn_index=turn_index, entry_index=entry_index, turn_id=turn_id)
    else:
        indexes = entry_index if isinstance(entry_index, list) else [entry_index]
        ordinal = history.append(row['type'], payload, metadata=row.get('metadata'), at=at,
                                 turn_index=turn_index, entry_index=indexes[0], turn_id=turn_id)
        if len(indexes) > 1:
            history.joined_entries[ordinal] = indexes


def _usage(value):
    if value is None:
        return None
    fields = dict(input_tokens=value.input_tokens, output_tokens=value.output_tokens,
                  total_tokens=value.total_tokens, cached_input_tokens=value.cached_input_tokens,
                  reasoning_output_tokens=value.reasoning_tokens, cache_write_input_tokens=value.cache_write_tokens)
    # Native TokenUsage only defaults the cache-write counter. Never supply invented zeros.
    if fields['cache_write_input_tokens'] is None:
        del fields['cache_write_input_tokens']
    if all(type(n) is int and n >= 0 for n in fields.values()):
        return fields
    return None


def _record_usage(history, turn, ctx, totals, *, turn_index):
    usage = _usage(turn.usage)
    if usage is None:
        if turn.usage is not None:
            ctx.lost.append('Incomplete token counts were omitted from a Codex usage record')
        return
    # Each native sampling record distinguishes this response from its turn
    # and the thread. A turn total alone is not an individual model reply.
    saved = turn.native
    if not saved or saved.harness != 'codex' or saved.format != 'codex-turn':
        ctx.lost.append('Codex needs per-response usage to restore a turn total')
        return
    records = mapping(saved.to_json()).get('usage_records')
    if not isinstance(records, list) or not records:
        ctx.lost.append('Codex needs per-response usage to restore a turn total')
        return
    def counters(values):
        return {k: v for k, v in mapping(values).items() if k in usage and type(v) is int and v >= 0}

    required = usage.keys() - {'cache_write_input_tokens'}
    samples = []
    for record in records:
        tick = counters(mapping(record).get('turn_token_usage'))
        reply = counters(mapping(record).get('usage'))
        if not required <= tick.keys() & reply.keys():
            ctx.lost.append('Invalid Codex sampling counters were omitted')
            return
        samples.append((record, tick, reply))
    for record, tick, reply in samples:
        thread = {k: totals.get(k, 0) + tick.get(k, 0) for k in totals.keys() | tick.keys()}
        history.append('token_usage_record', {
            'thread_id': history.native_id, 'session_id': history.native_id,
            'turn_id': history.turn_id, 'root_turn_id': history.turn_id,
            'response_id': 'resp_' + ctx.new_id().replace('-', ''), 'model': string(record.get('model')),
            'usage': reply, 'turn_token_usage': tick, 'thread_token_usage': thread,
        }, at=string(record.get('at')) or turn.ended_at, turn_index=turn_index, turn_id=turn.id)
    totals.update(thread)


def build(transcript, *, cwd, destination, conversation, handlers, account=None, created=None, native_id=None):
    """Return the in-memory rollout and ordered conversion losses."""
    for key, version in (('schema_version', n.SCHEMA_VERSION), ('catalog_version', n.CATALOG_VERSION)):
        if type(getattr(transcript, key)) is not int or getattr(transcript, key) != version:
            raise ValueError(f'Unsupported normalized transcript {key}')
    if not Path(cwd).is_absolute():
        raise ValueError('A Codex rollout needs an absolute working directory')
    history = Rollout(cwd=cwd, target=destination, system=transcript.system, created=created, native_id=native_id)
    if native_id is not None and history.native_id == transcript.session_id:
        raise ValueError('Codex normalization needs a fresh session ID')
    base = Context(cwd=str(cwd), model=destination.model, provider=destination.provider,
                   account=account, thread_id=history.native_id, target=destination)
    if transcript.title:
        base.lost.append('Codex stores the conversation title outside the rollout')
    if account:
        history.rows[0]['payload']['creator_account_id'] = account
    totals = {}
    # A background tool may finish after a later prompt has started.
    entries = [entry for turn in transcript.turns for entry in turn.entries]
    sources = [turn.source_harness for turn in transcript.turns for _ in turn.entries]
    base.mcp_names = tool_writer.mcp_names(entries, destination)
    checkpoints = {}
    plan = tool_writer.project(entries, base, handlers, sources=sources, checkpoints=checkpoints)
    offset = 0
    for turn_index, turn in enumerate(transcript.turns):
        start = offset
        offset += len(turn.entries)
        same = turn.source_harness == 'codex'
        ctx = (replace(base, source_harness=turn.source_harness) if turn.kind == 'preamble'
               else replace(base, turn_id=base.new_id(), source_harness=turn.source_harness))
        rendered = list(_entries(turn.entries, ctx, conversation, plan, offset=start, handlers=handlers,
                                 checkpoints=checkpoints))
        if not rendered:
            continue
        if turn.kind == 'preamble':
            for row, at, entry_index in rendered:
                if row['type'] not in ('display', 'event_msg'):
                    _output(history, row, at, turn_index=turn_index, entry_index=entry_index, turn_id=turn.id)
            continue
        history.start(at=turn.started_at, turn_id=ctx.turn_id,
                      source_turn_index=turn_index, source_turn_id=turn.id)
        history.context(model=turn.model if same else None, effort=turn.effort if same else None,
                        approval_policy='on-request', sandbox_policy={'type': 'read-only'}, at=turn.started_at)
        last = None
        for row, at, entry_index in rendered:
            payload = row['payload']
            if (row['type'] == 'response_item' and payload.get('type') == 'message'
                    and payload.get('role') == 'assistant'):
                last = ''.join(p['text'] for p in payload.get('content', ()) if p.get('type') == 'output_text')
            _output(history, row, at, turn_index=turn_index, entry_index=entry_index, turn_id=turn.id)
        if same:
            _record_usage(history, turn, ctx, totals, turn_index=turn_index)
        reason = turn.end_reason
        if turn.end_state == 'interrupted':
            if reason == 'newer_turn':
                reason = 'replaced'
            elif reason in (None, 'user', 'interrupted', 'budget_limited'):
                developer = destination.multi_agent_version in ('v2', 'v3') or reason == 'budget_limited'
                history.append('response_item', fragments.turn_aborted(developer=developer), at=turn.ended_at,
                               turn_index=turn_index, turn_id=turn.id)
            elif reason not in ('replaced', 'review_ended'):
                # A shutdown or other foreign stop does not prove a deliberate user interrupt.
                ctx.lost.append('Codex could not preserve the turn interruption reason')
        if turn.end_state:
            history.finish(turn.end_state, reason=reason, last_message=last, at=turn.ended_at)
        else:
            history.leave_open()
    return history, tuple(base.lost)
