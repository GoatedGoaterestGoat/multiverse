"""Codex physical row identities and native rewind records for the normalized store."""

from dataclasses import dataclass, replace
import hashlib
from io import BytesIO

from ...transcript_groups import turn_anchors
from ...types import (NormalizeIncrementalResult, NormalizedRewind, NormalizedWriteBoundary,
                      TranscriptRowsChanged, TranscriptUnavailable)
from .. import transcripts as t
from .calls import OUTPUT_TYPES, OUTPUTS
from .cells import is_notification


def header_fields(payload):
    return {name: t.string(payload.get(name)) for name in
            ('cwd', 'model_provider', 'creator_account_id', 'history_mode', 'id')}


def written_boundary(history, content, transcript):
    """Use the view's row labels on the in-memory bytes already scanned for the watermark."""
    entries = []
    offset, chain = 0, ''
    for line in BytesIO(content):
        entry = t.entry(line, offset, chain)
        entries.append(entry)
        offset, chain = offset + len(line), entry.chain
    facts, indexes, *_ = t.analyse(entries)
    if len(indexes) != len(history.links):
        raise ValueError('Codex written history must cover every physical row')
    links = []
    for i, _, anchor in turn_anchors((i, facts[i].label) for i in indexes):
        ref = 'preamble' if anchor is None else facts[anchor].ref
        turn_kind = 'preamble' if anchor is None else facts[anchor].label
        if not ref:
            raise ValueError('A written Codex turn must open with an item ID')
        link = history.links[i]
        # The trigger is metadata in the preceding turn. Only the following
        # agent_message carries the source entry and opens the new turn.
        if facts[i].kind == 'inter_agent_communication_metadata':
            link = replace(link, entry_index=None)
        links.append(replace(link, turn_ref=ref, turn_kind=turn_kind))

    settings, pending = {}, {}
    for link, row in zip(links, history.rows, strict=True):
        if row['type'] == 'turn_context':
            fields = row['payload']
            model, effort = t.turn_settings(fields)
            settings[link.native_row] = dict(cwd=t.string(fields.get('cwd')), turn_id=fields.get('turn_id'),
                                             model=model, effort=effort)
        elif row['type'] == 'response_item':
            item = row['payload']
            kind, key = item.get('type'), item.get('call_id')
            if key and OUTPUT_TYPES.get(kind) and link.entry_index is not None:
                source = transcript.turns[link.turn_index].entries[link.entry_index].body
                pending[key] = dict(row=link.native_row, tool=source.tool, call_id=source.call_id)
            elif key and kind in OUTPUTS and not is_notification(item):
                pending.pop(key, None)
    through = links[-1].native_row
    state = dict(native_id=history.native_id, segments=[history.native_id], settings=settings, pending=pending,
                 through=through, digest=entries[-1].digest, chain=chain, end_offset=offset,
                 header=header_fields(history.rows[0]['payload']))
    # The watermark and tool lookup above count physical rows. Several
    # normalized parts can share a single native message and ordinal.
    if history.joined_entries:
        links = [replace(link, entry_index=j) for i, link in enumerate(links)
                 for j in history.joined_entries.get(i, (link.entry_index,))]
    return NormalizedWriteBoundary(through=through, rows=tuple(links), state=state,
                                   preamble_started_at=facts[0].at)


@dataclass(frozen=True)
class Window:
    view: t.CodexView
    entries: tuple
    ids: tuple[str, ...]
    first: int
    stop: int
    written: int
    rewinds: tuple
    matched: tuple
    state: dict

    @property
    def new(self):
        return range(self.first, self.stop)


def _cut(native, ids, index, entries, *, trigger):
    return NormalizedRewind(source_native_id=native, cut_by_row=ids[trigger],
                            cut_after_row=ids[index] if index >= 0 else None,
                            cut_before_first=index < 0, at=entries[trigger].fact.at)


def _receipts(request):
    if request.delivered_ids:
        return hashlib.sha256(b'\0'.join(s.encode() for s in sorted(request.delivered_ids))).hexdigest()
    return None


def window(request, reader):
    """Resume after a verified ID. Only a replacement header or rollback event can cut."""
    session = request.session
    native = session.native_id
    view = request.view or t.view(session, reader=reader)
    source = view.source
    if source.state != 'supported':
        raise TranscriptUnavailable(source.reason, state=source.state, retry=source.retry,
                                    native_absent=source.native_absent)
    if not isinstance(view, t.CodexView) or view.native_id != native or source.home != t.reading_home(session):
        raise TranscriptRowsChanged()
    segments, entries = t.snapshot(session, view.source.home, reader)
    if len(entries) != len(view.rows) or any(e.fact.position != f.position for e, f in zip(entries, view.rows)):
        raise TranscriptRowsChanged()
    ids, starts = t.row_identities(segments, native, reader)
    if view.row_ids and ids != view.row_ids:
        raise TranscriptRowsChanged()
    previous = request.state or {}
    if previous.get('native_id', native) != native:
        raise TranscriptRowsChanged()
    through = previous.get('through') or request.written_through
    first, matched, rewinds = 0, (), ()
    if through is not None:
        if through in ids:
            first = ids.index(through) + 1
            last = entries[first - 1]
            if (previous.get('digest') not in (None, last.digest)
                    or previous.get('chain') not in (None, last.chain)
                    or previous.get('end_offset') not in (None, last.offset + last.fact.size)):
                return NormalizeIncrementalResult(unresolved=True)
        else:
            # A cut may skip an intermediate rollout. Walk the verified file
            # references until the first replacement outside the old lineage.
            seen = previous.get('segments') or [native]
            replacement = next((i for key, i in starts.items() if key not in seen and key != native
                                and (entries[i].history_base or (not i and entries[i].ordinal == 0
                                                                 and not entries[i].legacy))), None)
            if replacement is None:
                return NormalizeIncrementalResult(unresolved=True)
            first = replacement
    elif request.known_rows:
        while first < len(ids) and ids[first] in request.known_rows:
            first += 1
        matched = tuple(ids[:first])

    written = 0
    if request.written_through:
        if request.written_through in ids:
            written = ids.index(request.written_through) + 1
        else:
            # A rewind into the written prefix leaves only its original segment.
            written = next((i for key, i in starts.items() if key != native), 0)

    receipts = _receipts(request)
    if first == len(ids) and not matched and (
            first == written or receipts == previous.get('receipts')):
        # A verified written file may have no new rows to emit.
        return NormalizeIncrementalResult(written_matched=bool(ids and request.written_through == ids[-1]))

    stop = len(ids)
    if request.max_rows is not None:
        if request.max_rows < 1:
            raise ValueError('Codex incremental reads require a positive row limit')
        stop = min(stop, first + request.max_rows)
    # A cut resolves against the store BEFORE the batch. Commit every
    # possible target, including zero-entry rows, before sending that cut.
    for boundary in starts.values():
        if first < boundary < stop:
            stop = boundary
    if first in starts.values() and through is not None:
        rewinds = (_cut(native, ids, first - 1, entries, trigger=first),)
    for i in range(first, stop):
        if entries[i].rollback:
            if i == first:
                history = t.analyse(entries[:i + 1], reader=reader)[1]
                rewinds = (_cut(native, ids, history[-2] if len(history) > 1 else -1, entries, trigger=i),)
                stop = i + 1
            else:
                stop = i
            break
    # Future echoes, compactions and rollback events cannot affect an earlier batch.
    if stop < len(ids) or request.view is not None:
        facts, history, context, tip, gap, version = t.analyse(entries[:stop], reader=reader)
        view = replace(view, rows=facts, row_ids=ids[:stop], history=history, context_from=context, tip=tip, gap=gap,
                       history_version=version, text_hashes=view.text_hashes[:stop])
    last = entries[stop - 1]
    state = dict(native_id=native, receipts=receipts, through=ids[stop - 1], digest=last.digest, chain=last.chain,
                 end_offset=last.offset + last.fact.size, segments=[k for k, i in starts.items() if i < stop])
    return Window(view, entries, ids, first, stop, written, rewinds, matched, state)
