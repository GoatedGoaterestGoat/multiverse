"""The Antigravity normalization hooks used by core and the Plugin API."""
from bisect import bisect_right
from collections import Counter
from dataclasses import asdict, dataclass, replace
import hashlib
from pathlib import Path
import struct

from ...normalized_transcript import core as nt
from ...session_ids import normalize_session_id
from ..types import (
    NormalizationOptions, NormalizedFile, NormalizedTurnSlice, NormalizeReadRequest, NormalizeReadResult,
    NormalizeWriteRequest, NormalizeWriteResult, RowFact, SessionHandle, TranscriptReader, TranscriptRowsChanged,
    TranscriptSource, TranscriptView,
)
from . import db, norm_read, storage, transcripts


def options() -> NormalizationOptions:
    return NormalizationOptions(read_schema_versions=(1,), read_catalog_versions=(1,),
                                write_schema_versions=(1,), write_catalog_versions=(1,))


def _step_index(ref: str | None) -> int | None:
    digits = ref.removeprefix('step-') if ref and ref.startswith('step-') else ''
    if digits.isascii() and digits.isdecimal() and len(digits) <= 19:
        return int(digits)
    return None


def _history_tip(request: NormalizeReadRequest) -> int | None:
    explicit = _step_index(request.tip)
    if explicit is not None:
        return explicit
    view = request.view
    if view is not None and view.history and view.history[-1] < len(view.rows) - 1:
        return _step_index(view.tip)
    return None


@dataclass(frozen=True, kw_only=True)
class _DatabaseView(TranscriptView):
    stamp: db.SnapshotStamp


def _completed_suffix(turns: tuple[nt.Turn, ...], logged_tip: int) -> tuple[int, int | None] | None:
    """Find the unseen turns through the last one that reached a terminal state."""
    pending = [(index, turn.end_state) for turn in turns
               if turn.kind != 'preamble' and (index := _step_index(turn.id)) is not None and index > logged_tip]
    for number in range(len(pending) - 1, -1, -1):
        if pending[number][1] is not None:
            following = pending[number + 1][0] if number + 1 < len(pending) else None
            return pending[0][0], following
    return None


def _database_positions(stamp: db.SnapshotStamp, revisions: dict[int, db.StepRevision],
                        reader: TranscriptReader | None) -> dict[int, str]:
    digest = hashlib.sha256(stamp.trajectory_id.encode())
    positions = {}
    for index, revision in revisions.items():
        if reader is not None:
            reader.check()
        digest.update(struct.pack('>qq', index, revision.status))
        digest.update(revision.body_digest)
        positions[index] = f'{index}:{digest.hexdigest()}'
    return positions


def _logged_positions(logged: TranscriptView, positions: dict[int, str]) -> tuple[list[RowFact], tuple[tuple[str, int], ...]]:
    """Mint DB-backed cursors while still resolving proved positions from ordinary JSONL cursors."""
    counts = Counter(row.ref for row in logged.rows)
    rows = []
    aliases = []
    for i, row in enumerate(logged.rows):
        index = _step_index(row.ref)
        position = positions.get(index) if index is not None and counts[row.ref] == 1 else None
        if position is not None and position != row.position:
            aliases.append((row.position, i))
            row = replace(row, position=position)
        rows.append(row)
    return rows, tuple(aliases)


def view(session: SessionHandle, *, tip: str | None = None,
         reader: TranscriptReader | None = None) -> TranscriptView:
    """Supply DB turn metadata for conversations or completed turns missing from JSONL."""
    logged = transcripts.view(session, tip=tip, reader=reader)
    home = logged.source.home
    if (home is None or session.native_id is None
            or logged.source.state != 'supported' and not logged.source.retry):
        return logged

    logged_tip = _step_index(logged.tip)
    through = _step_index(tip)
    identity = normalize_session_id(session.native_id)
    with db.open_database(home, identity, reader=reader) as snapshot:
        if snapshot is None:
            return logged
        stamp = snapshot.stamp
        revisions: dict[int, db.StepRevision] = {}
        if logged_tip is not None and (stamp.max_idx is None or stamp.max_idx <= logged_tip
                                       or through is not None and through <= logged_tip):
            for row in snapshot.steps(reader=reader):
                if row.idx > logged_tip:
                    break
                revisions[row.idx] = db.step_revision(row)
            turns, last = (), None
        else:
            media = norm_read._Media(identity, Path(home), None, False)
            transcript, _, last = norm_read._read_transcript(
                snapshot, media, identity, None, (), session.workspace, None,
                reader=reader, through=through, revisions=revisions,
            )
            turns = transcript.turns

    positions = _database_positions(stamp, revisions, reader)
    rows, aliases = _logged_positions(logged, positions) if logged_tip is not None else ([], ())
    bounds = _completed_suffix(turns, logged_tip) if logged_tip is not None else (0, None)
    if bounds is None:
        return _DatabaseView(source=logged.source, rows=tuple(rows), history=logged.history, stamp=stamp,
                             gap=logged.gap, summary=logged.summary, history_version=logged.history_version,
                             context_from=logged.context_from, tip=logged.tip, position_aliases=aliases)
    start, stop = bounds

    entries: dict[int, nt.Entry] = {}
    starts = {}
    for turn in turns:
        if (first := _step_index(turn.id)) is not None and turn.kind != 'preamble':
            starts[first] = turn.kind
        for entry in turn.entries:
            if (index := _step_index(entry.ref)) is not None:
                entries.setdefault(index, entry)

    history = list(logged.history) if logged_tip is not None else []
    prefix_size = len(history)
    context_from = None
    for place in range(logged.context_from, prefix_size):
        prefix = rows[history[place]]
        entry = entries.get(_step_index(prefix.ref))
        if entry is None or entry.in_context:
            context_from = place
            break
    current_kind = 'preamble'
    suffix_tip = None
    for index, position in positions.items():
        if reader is not None:
            reader.check()
        if stop is not None and index >= stop:
            break
        entry = entries.get(index)
        if index < start or entry is None or entry.abandoned:
            continue
        label = starts.get(index)
        if label is not None:
            current_kind = label
        else:
            label = 'command_output' if current_kind == 'command' else 'meta'
        if context_from is None and entry.in_context:
            context_from = len(history)
        history.append(len(rows))
        rows.append(RowFact(position=position, ref=f'step-{index}', kind=entry.kind, label=label, at=entry.at))
        suffix_tip = index
    if logged_tip is not None:
        last = suffix_tip if suffix_tip is not None else logged_tip
    return _DatabaseView(source=TranscriptSource(state='supported', home=home, format=norm_read._FORMAT),
                         rows=tuple(rows), history=tuple(history), stamp=stamp, gap=logged.gap,
                         history_version=logged.history_version, summary=logged.summary,
                         context_from=len(history) if context_from is None else context_from,
                         tip=f'step-{last}' if last is not None else None, position_aliases=aliases)


def _following_step(request: NormalizeReadRequest, turns: tuple[nt.Turn, ...], last: int) -> int | None:
    """Bound the end of the last selected slice by the next unselected turn."""
    if request.view is not None:
        last_row = max((i for group in request.turns for i in group.row_indexes), default=-1)
        for i in request.view.history:
            if i > last_row and (index := _step_index(request.view.rows[i].ref)) is not None and index > last:
                return index
    return next((index for turn in turns if (index := _step_index(turn.id)) is not None and index > last), None)


def _project_turn(group: NormalizedTurnSlice, members: list[tuple[int, int, nt.Entry]], turns: tuple[nt.Turn, ...],
                  native_ends: list[int]) -> nt.Turn:
    if not members:
        return nt.Turn(id=group.id, kind=group.kind, source='harness', source_harness='agy',
                       source_format=norm_read._FORMAT, in_context=group.in_context)
    members.sort(key=lambda item: item[0])
    _, first, first_entry = members[0]
    last_step, last, _ = members[-1]
    cursors = dict(zip(group.refs, group.cursors))
    turn = norm_read._Turn(group.id, group.kind, turns[first].source or 'harness', first_entry.at)
    for index, _, entry in members:
        turn.entries.append((index, replace(entry, cursor=cursors.get(entry.ref),
                                            in_context=group.in_context and entry.in_context)))
        if not entry.abandoned:
            if entry.model is not None:
                turn.model, turn.effort = entry.model, entry.effort
            turn.add_usage(entry.usage)
    if last_step == native_ends[last]:
        native = turns[last]
        turn.ended_at, turn.end_state, turn.end_reason = native.ended_at, native.end_state, native.end_reason
    return replace(turn.normalized(-1), in_context=group.in_context)


def _select_turns(turns: tuple[nt.Turn, ...], request: NormalizeReadRequest,
                  reader: TranscriptReader | None) -> tuple[nt.Turn, ...]:
    if not request.turns:
        return turns if request.view is None else ()

    starts: list[int] = []
    groups: list[int] = []
    last = None
    for number, group in enumerate(request.turns):
        indices = [index for ref in group.refs if (index := _step_index(ref)) is not None]
        if indices:
            if last is not None and indices[0] <= last:
                raise TranscriptRowsChanged()
            starts.append(indices[0])
            groups.append(number)
            last = max(indices)
    stop = _following_step(request, turns, last) if last is not None else None
    members: list[list[tuple[int, int, nt.Entry]]] = [[] for _ in request.turns]
    native_ends = []
    for number, turn in enumerate(turns):
        if reader is not None:
            reader.check()
        end = -1
        for entry in turn.entries:
            index = _step_index(entry.ref)
            if index is None:
                continue
            end = max(end, index)
            before = bisect_right(starts, index) - 1
            if before >= 0 and (stop is None or index < stop):
                members[groups[before]].append((index, number, entry))
        native_ends.append(end)
    return tuple(_project_turn(group, entries, turns, native_ends) for group, entries in zip(request.turns, members))


def to_normalized(request: NormalizeReadRequest, *, reader: TranscriptReader | None = None) -> NormalizeReadResult:
    if reader is not None:
        reader.check()
    home = storage.recorded_home(request.session, request.environment)
    if home is None or request.session.native_id is None:
        raise db.Unreadable('No recorded Antigravity conversation home or ID')
    identity = normalize_session_id(request.session.native_id)
    with db.open_database(home, identity, reader=reader) as snapshot:
        if snapshot is None:
            raise db.Unreadable('Antigravity conversation database is absent')
        if isinstance(request.view, _DatabaseView) and request.view.stamp != snapshot.stamp:
            raise TranscriptRowsChanged()
        media = norm_read._Media(identity, Path(home), None, request.include_media)
        transcript, complete, tip = norm_read._read_transcript(
            snapshot, media, identity, request.generation, request.mcp_servers, request.session.workspace,
            request.account, reader=reader, through=_history_tip(request),
        )
        turns = _select_turns(transcript.turns, request, reader)
        transcript = replace(transcript, turns=turns, partial=request.partial)
        page = norm_read._page(transcript, media, complete=complete, last_step=tip, cursor=None, start=0,
                               limit=None, budget=request.max_bytes, from_end=request.from_end, keep_first=True,
                               reader=reader)
    selected = page.transcript
    return NormalizeReadResult(turns=selected.turns, schema_version=selected.schema_version,
                               catalog_version=selected.catalog_version, cwd=selected.cwd, title=selected.title,
                               system=selected.system, lost=selected.lost,
                               truncated_turns=len(selected.turns) < len(turns))


def from_normalized(request: NormalizeWriteRequest) -> NormalizeWriteResult:
    from .norm_write import write_normalized_session

    home = request.home if request.home is not None else storage.agy_home(request.environment)
    provenance = asdict(request.provenance) if request.provenance is not None else None
    written = write_normalized_session(request.transcript, model=request.model, cwd=request.cwd,
                                       settings=request.settings, target_provenance=provenance, home=home,
                                       native_id=request.native_id, now=request.now)
    return NormalizeWriteResult(native_id=written.native_id, lost=written.lost,
                                files=tuple(NormalizedFile(path=path, content=data) for path, data in written.files.items()))
