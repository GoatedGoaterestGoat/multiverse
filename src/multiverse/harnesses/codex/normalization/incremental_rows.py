"""Codex physical row identities and native rewind records for the normalized store."""

from dataclasses import dataclass, replace
import hashlib
from io import BytesIO

from ...types import NormalizeIncrementalResult, NormalizedRewind, TranscriptRowsChanged, TranscriptUnavailable
from .. import transcripts as t
from .calls import OUTPUT_TYPES, OUTPUTS
from .cells import is_notification


def header_fields(payload):
    return {name: t.string(payload.get(name)) for name in
            ('cwd', 'model_provider', 'creator_account_id', 'history_mode', 'id')}


def written_state(history, content, transcript):
    """Seed a physical watermark at the end of a newly encoded standalone rollout."""
    chain = ''
    for line in BytesIO(content):
        digest = hashlib.sha256(line).hexdigest()
        chain = hashlib.sha256((chain + ':' + digest).encode()).hexdigest()
    settings, pending = {}, {}
    for link, row in zip(history.links, history.rows, strict=True):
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
    return dict(native_id=history.native_id, segments=[history.native_id], settings=settings, pending=pending,
                through=f'{history.native_id}:{len(history.rows) - 1}',
                digest=digest, chain=chain, end_offset=len(content),
                header=header_fields(history.rows[0]['payload']))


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
        return NormalizeIncrementalResult()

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
