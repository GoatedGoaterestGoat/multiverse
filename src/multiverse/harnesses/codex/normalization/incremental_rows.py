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
    state = dict(native_id=history.native_id, settings=settings, pending=pending,
                 tails={history.native_id: [len(entries), through, entries[-1].digest, chain, offset]},
                 branch={history.native_id: len(entries)},
                 through=through, digest=entries[-1].digest, chain=chain, end_offset=offset,
                 headers={links[0].native_row: header_fields(history.rows[0]['payload'])})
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
    has_more: bool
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


def _mark(entries, ids, start, stop):
    item = entries[stop - 1]
    return [stop - start, ids[stop - 1], item.digest, item.chain, item.offset + item.fact.size]


def _branch(starts, segments, ids, stop):
    """Local lengths survive insertions or removals of other physical files."""
    lengths = {}
    end = stop - 1
    while end is not None:
        key = ids[end].partition(':')[0]
        start = starts[key]
        lengths[key] = end - start + 1
        end = segments[start].cut
    return lengths


def _suffixes(lengths, retained, tails):
    """Name a physical file's rows beyond the header cut, even if the file since disappeared."""
    for key, count in lengths.items():
        keep = retained.get(key, 0)
        if count > keep:
            size, last, *_ = tails[key]
            start = int(last.partition(':')[2]) + 1 - size
            for n in range(keep, count):
                yield f'{key}:{start + n}'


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
    cuts = t.replacement_cuts(segments)
    if view.row_ids and ids != view.row_ids:
        raise TranscriptRowsChanged()
    previous = request.state or {}
    if previous.get('native_id', native) != native:
        raise TranscriptRowsChanged()
    through = previous.get('through') or request.written_through
    first, matched, rewinds = 0, (), ()
    tails = dict(previous.get('tails', {}))
    by_start = {segment.start: segment for segment in segments}
    remaining = len(ids)
    if tails:
        first, remaining = len(ids), 0
        # An active file can sort before a discarded sibling. Its append
        # must be read without consuming the sibling a second time.
        for key, start in starts.items():
            end = start + len(by_start[start].entries)
            mark = tails.get(key)
            cursor = start
            if mark:
                cursor += mark[0]
                if cursor > end or mark != _mark(entries, ids, start, cursor):
                    return NormalizeIncrementalResult(unresolved=True)
            if cursor < end:
                first = min(first, cursor)
                remaining = end
    elif through is not None:
        if through not in ids:
            if selected_reset := next((s for s in segments if s.selected and s.start in cuts and s.cut is None), None):
                first = selected_reset.start
            else:
                return NormalizeIncrementalResult(unresolved=True)
        else:
            first = ids.index(through) + 1
            # A single watermark in a later segment cannot prove whether
            # an older reader stored the discarded suffix of an ancestor.
            if first > len(segments[0].entries):
                return NormalizeIncrementalResult(unresolved=True)
            last = entries[first - 1]
            if (previous.get('digest') not in (None, last.digest)
                    or previous.get('chain') not in (None, last.chain)
                    or previous.get('end_offset') not in (None, last.offset + last.fact.size)):
                return NormalizeIncrementalResult(unresolved=True)
    elif request.known_rows:
        while first < len(ids) and ids[first] in request.known_rows:
            first += 1
        matched = tuple(ids[:first])

    selected = next((part for part in segments if part.selected), segments[-1])
    active_stop = selected.start + len(selected.entries)
    receipts = _receipts(request)
    stop = len(ids)
    if first == stop and not matched:
        if through == ids[active_stop - 1] and (
                through == request.written_through or receipts == previous.get('receipts')):
            return NormalizeIncrementalResult(written_matched=through == request.written_through)
        # A selection change or a late receipt can require an update without
        # new rows. Project the selected branch, even if a sibling sorts last.
        first = stop = active_stop
    if request.max_rows is not None:
        if request.max_rows < 1:
            raise ValueError('Codex incremental reads require a positive row limit')
        stop = min(stop, first + request.max_rows)
    # A cut resolves against the store BEFORE the batch. Commit every
    # possible target, including zero-entry rows, before sending that cut.
    for boundary in starts.values():
        if first < boundary < stop:
            stop = boundary
    if matched and (first in cuts or (first < stop and entries[first].rollback)):
        # The cut points into the copied rows. Commit their aliases first.
        stop = first
    for i in range(first, stop):
        if entries[i].rollback:
            if i == first:
                stop = i + 1
            else:
                stop = i
            break
    more = stop < remaining or stop != active_stop
    # Future echoes, compactions and rollback events cannot affect an earlier batch.
    if stop < len(ids) or request.view is not None or len(segments) > 1:
        facts, history, context, tip, gap, version = t.analyse_prefix(segments, entries, stop - 1, reader=reader)
        view = replace(view, rows=facts, row_ids=ids[:stop], history=history, context_from=context, tip=tip, gap=gap,
                       history_version=version, position_aliases=(), text_hashes=view.text_hashes[:stop])
    if first < stop and first in cuts and through is not None:
        # A preceding physical row can belong to an entirely different branch.
        retained = cuts[first]
        rewinds = (_cut(native, ids, retained if retained is not None else -1, entries, trigger=first),)
    elif first < stop and entries[first].rollback:
        retained = view.history[-2] if len(view.history) > 1 else -1
        rewinds = (_cut(native, ids, retained, entries, trigger=first),)
    root = view.history[0]
    written = 0
    if request.written_through and starts.get(native) == root and request.written_through in ids:
        written = ids.index(request.written_through) + 1
    branch = _branch(starts, by_start, ids, stop)
    prior = previous.get('branch', {})
    if prior and (cuts or len(tails) > 1):
        # A header cut alone cannot revive an earlier sibling. Reconcile
        # already stored ranges from the verified chains before appending.
        kept = {key: min(count, first - starts[key]) for key, count in branch.items()}
        restored = tuple(_suffixes(kept, prior, tails))
        # A revived sibling can precede the cut target in the log. In that
        # case a positional cut is not enough to take it off the history.
        removed = tuple(_suffixes(prior, kept, tails)) if not rewinds or restored else ()
        if restored or removed:
            rewinds += (NormalizedRewind(source_native_id=native, off_rows=removed, on_rows=restored),)
    if not tails:
        for key, start in starts.items():
            if start >= stop:
                break
            tails[key] = _mark(entries, ids, start, min(stop, start + len(by_start[start].entries)))
    else:
        key = ids[stop - 1].partition(':')[0]
        tails[key] = _mark(entries, ids, starts[key], stop)
    state = dict(native_id=native, receipts=receipts, through=ids[stop - 1], tails=tails, branch=branch)
    return Window(view, entries, ids, first, stop, written, more, rewinds, matched, state)
