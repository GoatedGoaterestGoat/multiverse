"""Append complete Codex rows, and revise only entries with new native evidence."""

from collections import defaultdict
from dataclasses import replace

from multiverse import normalized_transcript as n

from ...transcript_groups import turn_anchors
from ...types import (NormalizedEntryUpdate, NormalizedResultLink, NormalizedRowRecord, NormalizedTurnMeta,
                      NormalizeIncrementalResult, TranscriptRowsChanged)
from .. import transcripts as t
from . import cells, codecs, incremental_tools, media, reader as decode
from .context import Context
from .incremental_rows import header_fields, window


_START = ('event_msg/task_started', 'event_msg/turn_started')
_END = ('event_msg/task_complete', 'event_msg/turn_complete', 'event_msg/turn_aborted')
_TASK_METADATA = _START + _END + (
    'session_meta', 'turn_context', 'world_state', 'token_usage_record',
    'event_msg/token_count', 'event_msg/thread_settings_applied',
)


def _turns(batch, prior):
    """Keep a native turn's identity across pages, steers, late results and usage."""
    active, prompted = 'preamble', False
    leading = True
    turns, written, setup = {}, {}, {}
    labels = ((i, batch.view.rows[i].label) for i in batch.view.history)
    for i, label, anchor in turn_anchors(labels):
        fact = batch.view.rows[i]
        if i < batch.written:
            if fact.kind in _START and fact.native_turn:
                active, prompted = fact.native_turn, False
                written[active] = batch.ids[i]
            elif active in written and fact.label in ('prompt', 'command'):
                # Task starts precede their public prompt. A continued task
                # belongs to its last written prompt, including after a split.
                written[active] = batch.ids[i]
                prompted = True
            elif fact.kind in _END and fact.native_turn == active:
                active, prompted = 'preamble', False
            continue
        if fact.kind in _START:
            active, prompted = fact.native_turn or batch.ids[i], False
        elif fact.kind == 'turn_context' and fact.native_turn and active != fact.native_turn:
            if active == 'preamble' and fact.native_turn.startswith('auto-compact-'):
                continue
            active, prompted = fact.native_turn, False
        if fact.label in ('prompt', 'command'):
            if prompted or active == 'preamble':
                active = fact.ref or batch.ids[i]
            elif active in written:
                # A cut between task_started and its first prompt left only
                # the start row, which belongs to the preceding public turn.
                del written[active]
            prompted = True
        addressed = fact.kind in _END or fact.kind == 'token_usage_record'
        turns[i] = (fact.native_turn or active) if addressed else active
        if label == 'prompt':
            leading = True
        if prompted or not leading or active == 'preamble' or fact.kind in _TASK_METADATA:
            continue
        # Never pull setup ahead of a task entry, even across task starts.
        # An earlier reader may already have opened this task on setup.
        item = batch.entries[i]
        saved = prior.get(active, ())
        if isinstance(saved, str):
            saved = (saved,)
        confirmed = fact.kind == 'response_item/additional_tools' or (
            fact.kind == 'response_item/message' and (
                item.role in ('developer', 'system') or
                item.role == 'user' and item.input_kind == 'injected'))
        if label != 'injected' or not confirmed or batch.ids[i] in saved:
            # A plain user input must keep its slot for a possible late echo.
            leading = False
            continue
        setup[i] = ('preamble' if anchor is None else
                    batch.ids[anchor] if anchor < batch.written else turns[anchor])
    return turns, written, setup


def _context(batch, previous, bodies, request):
    facts = batch.view.rows
    root = batch.view.history[0]
    headers = batch.state['headers'] = dict(previous.get('headers', {}))
    header = headers.get(batch.ids[root], previous.get('header', {}) if not headers else {})
    if root in batch.new or batch.matched:
        header = header_fields(t.mapping(bodies[root].get('payload')))
    if not header and batch.written:
        header = {'history_mode': 'paginated', 'cwd': request.session.workspace}
    headers[batch.ids[root]] = batch.state['header'] = header
    ctx = Context(cwd=header.get('cwd') or '', provider=header.get('model_provider'),
                  account=header.get('creator_account_id') or request.account, thread_id=request.session.native_id,
                  non_prefixed_servers=request.mcp_servers)
    settings = {}
    for i in batch.view.history:
        fact = facts[i]
        if fact.kind == 'turn_context':
            rid = batch.ids[i]
            if i in batch.new or batch.matched and i < batch.first:
                payload = t.mapping(bodies[i].get('payload'))
                model, effort = t.turn_settings(payload)
                settings[rid] = dict(cwd=t.string(payload.get('cwd')), turn_id=fact.native_turn, model=model, effort=effort)
            elif rid in previous.get('settings', {}):
                settings[rid] = previous['settings'][rid]
                bodies[i] = dict(type='turn_context', payload=settings[rid])
        elif fact.kind in _START + _END and i not in batch.new:
            bodies[i] = dict(type='event_msg', timestamp=fact.at,
                             payload=dict(type=fact.kind.partition('/')[2], turn_id=fact.native_turn))
    batch.state['settings'] = previous.get('settings', {}) | settings
    # The physical rows also include legacy inputs removed by rollback.
    # They must not trip the decoder's second-prompt guard.
    active = batch.view.history
    states, starts, ends, usage = decode._settings(
        (bodies[i] for i in active), (facts[i] for i in active), ctx)
    contexts = [ctx] * batch.stop
    for i, state in zip(active, states, strict=True):
        contexts[i] = state
    return contexts, starts, ends, usage


def _inputs(batch, request, bodies, load, previous, reader):
    """A late user echo can authenticate an earlier input or invalidate a duplicate attempt."""
    view = batch.view
    history = tuple(i for i in view.history if i >= batch.written)
    # An append containing only assistant output cannot change delivery
    # evidence. Avoid reopening every prior echo on each streamed result.
    if (not batch.rewinds and not batch.matched and batch.state['receipts'] == previous.get('receipts')
            and not any(batch.entries[i].role == 'user' or batch.entries[i].echo for i in batch.new)):
        batch.state['inputs'] = previous.get('inputs', {})
        return set(), {}
    deliveries, evidence = set(), {}
    scoped = replace(view, history=history)
    if request.delivered_ids:
        echoes = {i for i in history if view.rows[i].user_item_id and view.rows[i].user_item_thread == view.native_id}
        load(echoes, echo_only=True)
        candidates = t.delivery_candidates(scoped, dict(enumerate(bodies)), reader=reader)
        deliveries = {i for i, edge in candidates.items() if edge.attempt in request.delivered_ids}
    # Attribute a revision to its proof, even if a whole turn arrived together.
    # A later rewind may drop an assistant reply but keep the input and echo.
    attempts, identities, by_text = {}, {}, {}
    for i, active, chosen in t.input_links(scoped, reader=reader):
        if batch.entries[i].echo:
            by_text[active, view.text_hashes[i]] = i
        if view.rows[i].user_item_id and view.rows[i].user_item_thread == view.native_id:
            identities[view.rows[i].native_turn, view.rows[i].user_item_id] = i
            client = t.string(t.mapping(t.mapping(bodies[i].get('payload')).get('item')).get('client_id'))
            if client:
                attempts[client] = i
            if chosen is not None:
                evidence[chosen] = (i, client)
    inputs, changed = {}, {}
    active = None
    for i in history:
        if view.rows[i].kind in _START:
            active = view.rows[i].native_turn
        elif view.rows[i].ends_turn:
            active = None
        if batch.entries[i].role != 'user':
            continue
        rid = batch.ids[i]
        value = [view.rows[i].label, i in deliveries]
        inputs[rid] = value
        old = previous.get('inputs', {}).get(rid)
        if i < batch.first and old is not None and old != value:
            echo, client = evidence.get(i, (by_text.get((active, view.text_hashes[i]), i), None))
            if old[1] and i not in deliveries:
                proof = view.rows[echo]
                echo = max(attempts.get(client, echo), identities.get((proof.native_turn, proof.user_item_id), echo))
            changed[i] = echo
    batch.state['inputs'] = previous.get('inputs', {}) | inputs
    return deliveries, changed


def _metadata(batch, turns, written, emitted, contexts, starts, usage, bodies, previous, inputs, matched_row_turns):
    """Lifecycle and sampling rows can arrive without an entry of their own."""
    facts = batch.view.rows
    # Siblings can share task_started but have different first entries.
    # Earlier checkpoints saved a single row ID per turn.
    prior = {turn: [rows] if isinstance(rows, str) else rows
             for turn, rows in previous.get('turns', {}).items()}
    known, fresh, touched = {}, {}, defaultdict(list)
    efforts, anchor_effort = {}, {}
    # A tip may stop before the first entry. The root header alone
    # establishes the preamble's format, independent of the first task.
    root = batch.view.history[0]
    if not batch.written and root in batch.new:
        yield NormalizedTurnMeta(id='preamble', public_id='preamble', kind='preamble', source='harness',
                                 source_harness='codex', source_format='codex-jsonl',
                                 started_at=facts[root].at, caused_by_row=batch.ids[root])
    for i, turn in turns.items():
        rid = batch.ids[i]
        # A shared entry can belong to a different task in its source.
        # Keep the reading session's own opener, including a copied header.
        local = matched_row_turns.get(rid)
        if local is not None and (i == root or facts[i].label in ('prompt', 'command')):
            public_id = 'preamble' if i == root else facts[i].ref
            if public_id:
                yield NormalizedTurnMeta(id=local, public_id=public_id, caused_by_row=rid)
        if fields := batch.state['settings'].get(rid):
            efforts[turn] = fields['effort']
        if i in emitted:
            anchor_effort[i] = efforts.get(turn)
        copied = local == turn and turn not in known and facts[i].label != 'meta'
        if rid in prior.get(turn, ()) or copied:
            known[turn] = rid
        if i in emitted or i in batch.new:
            touched[turn].append(i)
        if emitted.get(i) and turn not in written and turn not in known and turn not in fresh:
            fresh[turn] = i
    # Key stored turns by their first retained entry, not by a task start
    # that might have been left behind by a rollback.
    for turn, i in fresh.items():
        known[turn] = batch.ids[i]
    for turn, rid in known.items():
        if rid not in prior.get(turn, ()):
            prior[turn] = [*prior.get(turn, ()), rid]
    batch.state['turns'] = prior
    for turn, indexes in touched.items():
        if turn not in known and turn not in written:
            continue
        tid = written.get(turn, turn)
        prompt = next((i for i in indexes if emitted.get(i) and facts[i].label in ('prompt', 'command')), None)
        anchor = prompt if prompt is not None else fresh.get(turn)
        if anchor is not None and turn not in written:
            kind = 'preamble' if turn == 'preamble' else 'command' if facts[anchor].label == 'command' else 'prompt'
            ctx = contexts[anchor]
            info = decode._finish(emitted[anchor], kind, turn, ctx, starts, {}, {}, None)
            yield NormalizedTurnMeta(id=tid, kind=kind, source=info.source, source_harness='codex',
                                     source_format='codex-jsonl', started_at=info.started_at, model=info.model,
                                     public_id=facts[prompt].ref if prompt is not None else None,
                                     effort=anchor_effort[anchor],
                                     caused_by_row=batch.ids[inputs.get(anchor, anchor)])
        for i in indexes:
            if i not in batch.new:
                continue
            fact = facts[i]
            cause = batch.ids[i]
            if fact.kind == 'turn_context':
                model, effort = t.turn_settings(t.mapping(bodies[i].get('payload')))
                yield NormalizedTurnMeta(id=tid, model=model, effort=effort, caused_by_row=cause)
            elif fact.kind in _END:
                ctx = replace(contexts[i], turn_id=turn)
                end = decode._finish([], 'prompt', turn, ctx, {}, {turn: bodies[i]}, {}, None)
                yield NormalizedTurnMeta(id=tid, ended_at=end.ended_at, end_state=end.end_state,
                                         end_reason=end.end_reason, caused_by_row=cause)
        ticks = [i for i in indexes if i in batch.new and facts[i].native_turn == turn
                 and facts[i].kind == 'token_usage_record'
                 and decode._usage(t.mapping(t.mapping(bodies[i].get('payload')).get('turn_token_usage')))]
        records = usage.get(turn, [])
        for count, i in enumerate(ticks, len(records) - len(ticks) + 1):
            if count > 0:
                ctx = replace(contexts[i], turn_id=turn)
                info = decode._finish([], 'prompt', turn, ctx, {}, {}, {turn: records[:count]}, None)
                yield NormalizedTurnMeta(id=tid, usage=info.usage, native=info.native, caused_by_row=batch.ids[i])


def normalize(request, *, reader=None):
    batch = window(request, reader)
    if isinstance(batch, NormalizeIncrementalResult):
        return batch
    previous = request.state or {}
    facts = batch.view.rows
    bodies = [{}] * batch.stop
    loaded = set()

    def load(indexes, *, echo_only=False):
        missing = sorted(set(indexes) - loaded)
        if not missing:
            return
        if missing[0] < batch.written:
            raise TranscriptRowsChanged()
        values = t.bodies(request.session, batch.view, missing, max_bytes=t.BODY_LIMIT, reader=reader,
                          echo_only=set(missing) if echo_only else ())
        for i, value in zip(missing, values, strict=True):
            if value is None and facts[i].kind != 'unreadable':
                raise TranscriptRowsChanged()
            bodies[i] = media.mark_external_images(value) or {}
        loaded.update(missing)

    root = batch.view.history[0]
    turns, written, setup = _turns(batch, previous.get('turns', {}))
    matched_row_turns = dict.fromkeys(batch.matched)
    if batch.matched:
        # A native task can start before its public prompt. Only the public
        # opener determines which local turn owns a shared row.
        labels = ((i, facts[i].label) for i in batch.view.history if i < batch.first)
        for i, _, anchor in turn_anchors(labels):
            matched_row_turns[batch.ids[i]] = 'preamble' if anchor is None else turns[anchor]
    needed = set(batch.new)
    if batch.matched:
        # Rebuild join keys and settings without emitting these entries again.
        needed.update(i for i in batch.view.history if batch.written <= i < batch.first
                      and (i == root or facts[i].kind == 'turn_context' or facts[i].call_id
                           or facts[i].kind.startswith(('event_msg/', 'realtime_item'))))
    tick_turns = {turns.get(i) for i in batch.new if facts[i].kind == 'token_usage_record'}
    for i, turn in turns.items():
        if turn in tick_turns and facts[i].kind == 'token_usage_record':
            needed.add(i)
    if (batch.first > batch.written and facts[batch.first - 1].kind == 'inter_agent_communication_metadata'
            and batch.first - 1 in batch.view.history):
        needed.add(batch.first - 1)
    load(needed)
    contexts, starts, _, usage = _context(batch, previous, bodies, request)
    conversation, handlers = codecs()
    tools, revisions, owners = incremental_tools.project(batch, previous, bodies, load, contexts, handlers)
    delivered, inputs = _inputs(batch, request, bodies, load, previous, reader)
    load(inputs)
    records, updates, emitted = [], [], {}

    def result_link(i, body):
        if isinstance(body, n.ToolResult):
            # Hosted and standalone display pairs share one physical row.
            return NormalizedResultLink(call_row=owners.get(i, batch.ids[i]),
                                        answers=not cells.is_notification(bodies[i]['payload']))

    input_ids = {facts[i].ref for i in batch.view.history if facts[i].ref and batch.entries[i].role == 'user'}
    replay = previous.get('realtime', {})
    seen = {}
    for i in batch.view.history:
        rid = batch.ids[i]
        if i < batch.first and rid in replay:
            seen[rid] = replay[rid]
        elif batch.matched and i < batch.first and bodies[i].get('type') == 'realtime_item':
            saved = t.string(t.mapping(bodies[i].get('payload')).get('input_item_id'))
            if saved:
                seen[rid] = saved
    input_ids.update(seen.values())
    for i in sorted(set(batch.new) | set(inputs) | set(revisions)):
        t.deadline(reader)
        fact, ctx, rid = facts[i], contexts[i], batch.ids[i]
        row = bodies[i]
        if not row:
            ctx.lost.append('Unreadable Codex row omitted')
        source = 'mv2' if i in delivered else 'agent' if fact.source == 'peer' else None
        items = ()
        realtime = row.get('type') == 'realtime_item'
        if not realtime or t.string(t.mapping(row.get('payload')).get('input_item_id')) not in input_ids:
            items = decode._entries(bodies, i, tools, ctx, conversation, handlers, label=fact.label, source=source)
        turn = turns.get(i)
        tid = setup.get(i, written.get(turn, turn))
        entries, pending, links = [], [], {}
        for j, item in enumerate(items):
            if realtime and item.ref:
                input_ids.add(item.ref)
                seen[rid] = item.ref
            entry = replace(item, at=fact.at or item.at, ref=fact.ref or item.ref,
                            part_index=j if item.part_index is None else item.part_index,
                            group_id=item.group_id or (rid if len(items) > 1 else None),
                            working_dir=ctx.cwd or None,
                            phase=t.string(item.phase) if item.role == 'assistant' else None)
            if i in inputs:
                cause = inputs[i]
                updates.append(NormalizedEntryUpdate(
                    native_row=rid, entry=entry, part_index=j, turn_id=tid, caused_by_row=batch.ids[cause],
                    pending=isinstance(entry.body, n.ToolCall) and entry.body.unanswered))
            entries.append(entry)
            if link := result_link(i, entry.body):
                links[j] = link
            if isinstance(entry.body, n.ToolCall) and entry.body.unanswered:
                pending.append(j)
        # Setup takes its settings from the task, but cannot open it.
        if entries and i not in setup:
            emitted[i] = entries
        for cause, revised in revisions.get(i, ()):
            for j, body in enumerate(revised):
                call = isinstance(body, n.ToolCall)
                entry = n.Entry(body=body, role='assistant' if call else 'harness', at=fact.at,
                                ref=fact.ref, part_index=j, group_id=rid if len(revised) > 1 else None,
                                working_dir=ctx.cwd or None)
                updates.append(NormalizedEntryUpdate(
                    native_row=rid, entry=entry, part_index=j, turn_id=tid, caused_by_row=batch.ids[cause],
                    pending=call and body.unanswered, result_link=result_link(i, body)))
                emitted.setdefault(i, [entry])
        if i in batch.new:
            native = batch.entries[i]
            # A retained root keeps the preamble alive even when a cut
            # removes every entry that used to belong to it.
            row_turn = tid if entries or i == root else None
            records.append(NormalizedRowRecord(native_row=rid, native_id=request.session.native_id,
                                               turn_id=row_turn, entries=tuple(entries),
                                               pending=tuple(pending), result_links=links,
                                               digest=native.digest, end_offset=native.offset + native.fact.size))
    batch.state['realtime'] = replay | seen
    meta = tuple(_metadata(batch, turns, written, emitted, contexts, starts, usage, bodies,
                           previous, inputs, matched_row_turns))
    header = t.mapping(bodies[root].get('payload')) if root in batch.new else {}
    t.check(reader)
    return NormalizeIncrementalResult(
        rows=tuple(records), updates=tuple(updates), turns=meta, rewinds=batch.rewinds, matched_rows=batch.matched,
        matched_row_turns=matched_row_turns, state=batch.state, gap=batch.view.gap, summary=batch.view.summary,
        has_more=batch.has_more, lost=tuple(contexts[-1].lost),
        cwd=t.string(header.get('cwd')), title=t.string(header.get('thread_name')),
        system=t.string(t.mapping(header.get('base_instructions')).get('text')))
