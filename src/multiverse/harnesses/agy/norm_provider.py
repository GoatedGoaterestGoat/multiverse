"""The Antigravity normalization hooks used by core and the Plugin API."""
from bisect import bisect_right
from collections import Counter, OrderedDict
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field, replace
import hashlib
import json
from pathlib import Path
from threading import Lock
from typing import Any

from ...normalized_transcript import core as nt, tools as nt_tools
from ...session_ids import normalize_session_id
from ..transcript_groups import turn_anchors
from ..types import (
    NormalizationOptions, NormalizedEntryUpdate, NormalizedFile, NormalizedResultLink, NormalizedRewind,
    NormalizedRowRecord, NormalizedTurnMeta, NormalizedTurnSlice, NormalizeIncrementalRequest,
    NormalizeIncrementalResult, NormalizeReadRequest, NormalizeReadResult,
    NormalizeWriteRequest, NormalizeWriteResult, RowFact, SessionHandle, TranscriptReader, TranscriptRowsChanged,
    TranscriptSource, TranscriptUnavailable, TranscriptView,
)
from . import db, norm_formats as fmt, norm_read, proto, storage, transcripts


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


@dataclass(frozen=True)
class _Parent:
    trajectory: str
    through: int
    kind: int
    # Persisted lineage comparisons use the trajectory ID, index and reference type.
    conversation_id: str | None = field(default=None, compare=False)

    def same_conversation(self, identity: str) -> bool:
        return not self.conversation_id or self.conversation_id == identity


_REWIND_REFERENCE_TYPES = (
    proto.CortexTrajectoryReferenceType.UNSPECIFIED,
    proto.CortexTrajectoryReferenceType.PRUNE,
    proto.CortexTrajectoryReferenceType.FORK,
)


def _parents(snapshot: db.Database) -> tuple[_Parent, ...]:
    parents = []
    for row in snapshot.parent_references():
        if row.data is None:
            raise db.Unreadable('Missing Antigravity trajectory reference')
        value = proto.CortexTrajectoryReference.parse(row.data)
        if not (trajectory := value.get('trajectory_id')):
            raise db.Unreadable('Missing Antigravity parent trajectory ID')
        parents.append(_Parent(trajectory, value.get('step_index', 0), value.get('reference_type', 0),
                               value.get('conversation_id')))
    return tuple(parents)


class _Origins:
    """Find the first native trajectory whose retained range includes an index."""

    def __init__(self, trajectory: str, parents: tuple[_Parent, ...]):
        self.trajectory = trajectory
        ordered = sorted(parents, key=lambda item: item.through)
        self.ends = tuple(item.through for item in ordered)
        self.ids = tuple(item.trajectory for item in ordered)

    def __call__(self, idx: int) -> str:
        place = bisect_right(self.ends, idx - 1)
        return self.ids[place] if place < len(self.ids) else self.trajectory

    def row(self, idx: int) -> str:
        return _native_row(self(idx), idx)


def _native_row(trajectory: str, idx: int) -> str:
    return f'{trajectory}:step-{idx}'


def _same_second(left: str | None, right: str | None) -> bool:
    a, b = storage.moment(left), storage.moment(right)
    if a is None or b is None:
        return left == right
    return int(a.timestamp()) == int(b.timestamp())


@dataclass(frozen=True)
class _HistoryView:
    full: _DatabaseView
    places: dict[int, int]
    checkpoints: tuple[int, ...]

    def at(self, ref: str | None) -> _DatabaseView:
        place = self.places.get(_step_index(ref))
        if place is None or place + 1 == len(self.full.history):
            return self.full
        checkpoint = bisect_right(self.checkpoints, place)
        context_from = self.checkpoints[checkpoint - 1] if checkpoint else 0
        return replace(self.full, tip=self.full.rows[place].ref, history=self.full.history[:place + 1],
                       context_from=context_from)


_VIEW_LOCK = Lock()
_VIEWS: OrderedDict[tuple, _HistoryView] = OrderedDict()
_STEPS = proto.CortexStepType
_STATUS = proto.CortexStepStatus
_VIEW_SOURCES = {'person': 'human', 'mv2': 'plugin', 'task_notice': 'task-notification'}


def _wire_value(data: bytes | memoryview | None, number: int) -> memoryview | None:
    """Find a length-delimited field without copying its content or decoding a message."""
    if data is None:
        return None
    return next((value for field, wire, value, _, _ in proto._wire_fields(memoryview(data), proto._WireBudget())
                 if field == number and wire == proto.WireType.LENGTH_DELIMITED), None)


def _planner_transition(row: db.StepRow) -> tuple[bool, nt.TurnEndState | None]:
    planner = _wire_value(row.step_payload, 20)
    if planner is None:
        return False, None
    if row.status in norm_read._ERRORS:
        return False, 'error'
    if row.status in (_STATUS.CANCELED, _STATUS.INTERRUPTED):
        return False, 'interrupted'
    text_or_media = tools = False
    stop = 0
    # Read only field presence and the stop enum. Large reasoning, tool
    # arguments and attachments stay unmaterialized.
    for number, wire, value, _, _ in proto._wire_fields(planner, proto._WireBudget()):
        if wire == proto.WireType.LENGTH_DELIMITED:
            if number == 7:
                tools = True
            elif number == 20 or number == 1 and value:
                text_or_media = True
        elif number == 12 and wire == proto.WireType.VARINT:
            stop = value
    if stop == 16:
        return False, 'interrupted'
    return tools, 'finished' if not tools and (text_or_media or stop) else None


def _background_row(row: db.StepRow) -> bool:
    if row.task_details is not None or _wire_value(_wire_value(row.step_payload, 148), 1):
        return True
    result = _wire_value(_wire_value(row.step_payload, 140), 2)
    text = _wire_value(result, 1)
    # Only a running row without task details needs the text-only fallback.
    prefix = b'Tool is running as a background task with task id: '
    return text is not None and text[:len(prefix)] == prefix and fmt.parse_background(str(text, 'utf-8')) is not None


def _boundary(step: norm_read._Step, open_turn: bool) -> tuple[str | None, str | None]:
    if step.kind == _STEPS.USER_INPUT:
        value = norm_read._get(step.payload, 'user_input')
        if value is not None:
            source = norm_read._user_source(step)
            if source == 'person' or not open_turn:
                return 'prompt', _VIEW_SOURCES.get(source)
    elif (value := norm_read._get(step.payload, 'system_message')) is not None:
        event = norm_read._system_event(step, value)
        if event.note.kind != 'wake_ping' and event.source != 'harness' and (event.stop_hook or not open_turn):
            return 'prompt', _VIEW_SOURCES.get(event.source)
    return None, None


def written_turn_refs(rows: Sequence[db.StepRow]) -> tuple[dict[int, tuple[str, str]], str | None]:
    """Return each written step's (turn ID, turn kind) and optional preamble timestamp using the view's rules."""
    labels: list[tuple[int, str]] = []
    open_turn = False
    turn_kind: str | None = None
    first_at: str | None = None
    for row in rows:
        idx, kind, status = row.idx, row.step_type, row.status
        label, end_state, continues = None, None, False
        if kind in (_STEPS.USER_INPUT, _STEPS.SYSTEM_MESSAGE):
            label, _ = _boundary(norm_read._Step.from_row(row, preserve_native=False), open_turn)
        elif kind == _STEPS.PLANNER_RESPONSE:
            continues, end_state = _planner_transition(row)
        if kind == _STEPS.ERROR_MESSAGE and status in norm_read._ERRORS:
            end_state = 'error'
        elif kind == _STEPS.GENERIC and status in (_STATUS.CANCELED, _STATUS.INTERRUPTED):
            if db._call_identity(row.decode_metadata())[0]:
                end_state = 'interrupted'
        if label:
            open_turn, turn_kind = True, label
        elif kind == _STEPS.CHECKPOINT:
            label = 'compaction'
            open_turn, turn_kind = False, None
        else:
            label = 'command_output' if turn_kind == 'command' and kind != _STEPS.EPHEMERAL_MESSAGE else 'meta'
        if end_state:
            open_turn = False
        elif continues and turn_kind is not None:
            open_turn = True
        if not labels:
            first_at = db._created_at(row.decode_metadata())
        labels.append((idx, label))
    label_by_idx = dict(labels)
    refs = {
        idx: ('preamble', 'preamble') if anchor is None else (f'step-{anchor}', label_by_idx[anchor])
        for idx, _, anchor in turn_anchors(labels)
    }
    preamble_at = first_at if labels and refs.get(labels[0][0]) == ('preamble', 'preamble') else None
    return refs, preamble_at


def _logged_rewind(logged: transcripts.AgyView, cut: int, reader: TranscriptReader | None) -> tuple[int, int]:
    """Find the surviving log block that replaced indexed lines after this cut."""
    previous = -1
    for offset, index in enumerate(logged.history):
        _check(reader)
        step = logged._entries[index].step_idx
        if step is None:
            continue
        if step <= cut:
            previous = index
            continue

        # A block can start with newly logged step numbers before the first
        # repeated one. A repeat must displace an older line in the gap.
        discarded: Counter[int] = Counter()
        for place in range(previous + 1, index):
            _check(reader)
            entry = logged._entries[place]
            if entry.step_idx is not None and entry.step_idx > cut and entry.fact.ref is None:
                discarded[entry.step_idx] += 1
        if not discarded:
            return index, 0
        count = 0
        for place in range(offset, len(logged.history)):
            _check(reader)
            row_index = logged.history[place]
            if row_index != index + place - offset:
                break
            step = logged._entries[row_index].step_idx
            if step is not None and discarded[step]:
                # Later numbers can also repeat because of an earlier, shallower rewind.
                count = discarded[step]
                break
        return index, count
    return -1, 0


def _unconfirmed_log_cut(logged: transcripts.AgyView, cuts: list[int],
                         reader: TranscriptReader | None) -> int | None:
    """Locate the first DB cut the append-only log has yet to demonstrate."""
    seen: Counter[int] = Counter()
    for cut in cuts:
        _check(reader)
        block, occurrences = _logged_rewind(logged, cut, reader)
        # A later DB cut needs its own repeat even when the log folds several
        # discarded branches into one gap.
        seen[block] += 1
        if seen[block] > occurrences:
            return cut
    return None


def _cleared_jsonl_rows(home: str, identity: str, snapshot: db.Database,
                        cleared: Mapping[int, tuple[int, str | None]],
                        reader: TranscriptReader | None, *,
                        logged: transcripts.AgyView | None = None,
                        status_only: bool = False) -> dict[int, dict[str, Any]]:
    """Read surviving JSONL rows for CLEARED steps matching (idx, type, created_at to the second)."""
    if not cleared:
        return {}
    if logged is None:
        name, handle, info = transcripts._open_transcript_file(home, identity, 'transcript_full.jsonl')
        if handle is None or info is None:
            return {}
        logged = transcripts._view_from_jsonl(name, handle, info, home, identity, tip=None,
                                              enrich_from_db=False, reader=reader)
    if logged.transcript_name is None:
        return {}
    parents = _parents(snapshot)
    cuts = sorted(parent.through for parent in parents
                  if parent.kind in _REWIND_REFERENCE_TYPES and parent.same_conversation(identity))
    unconfirmed_cut = _unconfirmed_log_cut(logged, cuts, reader)
    by_step: dict[int, int | None] = {}
    for place in logged.history:
        _check(reader)
        entry = logged._entries[place]
        step_idx = entry.step_idx
        if entry.from_db or step_idx is None or step_idx not in cleared:
            continue
        if unconfirmed_cut is not None and step_idx > unconfirmed_cut:
            continue
        step_type, created_at = cleared[step_idx]
        if entry.fact.kind != db.STEP_TYPE_NAMES.get(step_type) or not _same_second(entry.fact.at, created_at):
            continue
        by_step[step_idx] = place if step_idx not in by_step else None
    if not any(place is not None for place in by_step.values()):
        return {}
    _, body_handle, body_info = transcripts._open_transcript_file(home, identity, logged.transcript_name)
    if body_handle is None or body_info is None:
        return {}
    with body_handle:
        if transcripts._signature(body_info) != logged._signature:
            return {}
        recovered: dict[int, dict[str, Any]] = {}
        for step_idx, place in by_step.items():
            if place is None:
                continue
            _check(reader)
            entry = logged._entries[place]
            if entry.size > transcripts.BODY_LIMIT:
                continue
            body_handle.seek(entry.offset)
            raw = body_handle.read(entry.size)
            if len(raw) != entry.size or hashlib.sha256(raw).hexdigest() != entry.digest:
                continue
            try:
                doc = json.loads(raw.decode('utf-8'))
            except (UnicodeDecodeError, ValueError, RecursionError):
                continue
            if isinstance(doc, dict):
                recovered[step_idx] = {'status': doc.get('status')} if status_only else doc
        return recovered


def _build_history(snapshot: db.Database, home: str, identity: str, logged: transcripts.AgyView | None,
                   reader: TranscriptReader | None) -> _HistoryView:
    stamp = snapshot.stamp
    if stamp.step_count > transcripts.MAX_ROWS:
        raise db.Unreadable('Antigravity transcript exceeds the indexed row limit')
    parents = _parents(snapshot)
    origins = _Origins(stamp.trajectory_id, parents)
    headers = tuple(snapshot.step_headers(reader=reader))
    planner_transitions = {}
    background = set()

    for row in snapshot.steps(reader=reader):
        if row.step_type == _STEPS.PLANNER_RESPONSE:
            planner_transitions[row.idx] = _planner_transition(row)
        elif row.step_type == _STEPS.GENERIC and row.status == _STATUS.RUNNING and _background_row(row):
            background.add(row.idx)

    step_keys = tuple((header.idx, header.step_type, header.created_at) for header in headers)
    positions = db.database_positions(stamp.trajectory_id, step_keys, reader=reader)
    stable = []
    for header in headers:
        _check(reader)
        if header.status in norm_read._ACTIVE and header.idx not in background:
            break
        stable.append(header)
    routing = snapshot.steps_by_index(
        (header.idx for header in stable if header.step_type in (_STEPS.USER_INPUT, _STEPS.SYSTEM_MESSAGE)),
        reader=reader,
    )
    recovered_results = _cleared_jsonl_rows(home, identity, snapshot, {
        header.idx: (header.step_type, header.created_at) for header in stable
        if header.step_type == _STEPS.GENERIC and header.status == _STATUS.CLEARED and header.call_id
    }, reader, logged=logged, status_only=True) if logged is not None else {}
    logged_rows: dict[str, RowFact | None] = {}
    cuts = sorted(parent.through for parent in parents
                  if parent.kind in _REWIND_REFERENCE_TYPES and parent.same_conversation(identity))
    unconfirmed_cut = None
    if logged is not None:
        unconfirmed_cut = _unconfirmed_log_cut(logged, cuts, reader)
        for place in logged.history:
            _check(reader)
            row = logged.rows[place]
            if row.ref is not None:
                logged_rows[row.ref] = row if row.ref not in logged_rows else None

    rows, ids, aliases, checkpoints = [], [], [], []
    places = {}
    open_turn = False
    turn_kind = None
    for header in stable:
        _check(reader)
        idx, kind, status = header.idx, header.step_type, header.status
        ref = f'step-{idx}'
        kind_name = db.STEP_TYPE_NAMES.get(kind, f'STEP_{kind}')
        previous = logged_rows.get(ref) if unconfirmed_cut is None or idx <= unconfirmed_cut else None
        if previous is not None and cuts and idx > cuts[0] and previous.kind != kind_name:
            previous = None
        cleared_log = (previous if status == _STATUS.CLEARED and previous is not None
                       and previous.kind == kind_name and _same_second(previous.at, header.created_at) else None)
        place = len(rows)
        position = positions[idx]
        label, source = None, None
        if row := routing.get(idx):
            label, source = _boundary(norm_read._Step.from_row(row, preserve_native=False), open_turn)
        if label is None and cleared_log is not None and cleared_log.label in ('prompt', 'command'):
            label, source = cleared_log.label, cleared_log.source
        continues, end_state = planner_transitions.get(idx, (False, None))
        if cleared_log is not None:
            # Carry the error even when the ordinary view leaves ends_turn False for auto-retries.
            if cleared_log.ends_turn or cleared_log.stop == 'error':
                if cleared_log.stop in ('interrupted', 'error'):
                    end_state = cleared_log.stop
                elif not continues and end_state is None:
                    end_state = 'finished'
            elif end_state == 'finished':
                end_state = None
        if kind == _STEPS.ERROR_MESSAGE and status in norm_read._ERRORS:
            end_state = 'error'
        elif kind == _STEPS.GENERIC and header.call_id:
            if norm_read._ended_status(status, recovered_results.get(idx)) in (_STATUS.CANCELED, _STATUS.INTERRUPTED):
                end_state = 'interrupted'
        if label:
            open_turn, turn_kind = True, label
        elif kind == _STEPS.CHECKPOINT:
            label = 'compaction'
            checkpoints.append(place)
            open_turn, turn_kind = False, None
        else:
            label = 'command_output' if turn_kind == 'command' and kind != _STEPS.EPHEMERAL_MESSAGE else 'meta'
        if end_state:
            open_turn = False
        elif continues and turn_kind is not None:
            open_turn = True
        if previous is not None and previous.position != position:
            aliases.append((previous.position, place))
        rows.append(RowFact(
            position=position, ref=ref, kind=kind_name,
            label=label, source=source, at=header.created_at, call_id=header.call_id,
            ends_turn=end_state is not None, turn_end_state=end_state,
            preview=previous.preview if previous is not None else '',
        ))
        places[idx] = place
        ids.append(origins.row(idx))

    known_positions = set(positions.values()) | {position for position, _ in aliases}
    for parent in parents:
        inherited = db.database_positions(parent.trajectory, step_keys, reader=reader, through=parent.through)
        for idx, position in inherited.items():
            if idx in places and position not in known_positions:
                aliases.append((position, places[idx]))
                known_positions.add(position)

    full = _DatabaseView(
        source=TranscriptSource(state='supported', home=home, format=norm_read._FORMAT,
                                refs_reused=True, stable_rows=False),
        rows=tuple(rows), history=tuple(range(len(rows))), stamp=stamp,
        gap=logged.gap if logged else None, history_version=logged.history_version if logged else 0,
        summary=logged.summary if logged else None, context_from=checkpoints[-1] if checkpoints else 0,
        tip=rows[-1].ref if rows else None, position_aliases=tuple(aliases), row_ids=tuple(ids),
    )
    return _HistoryView(full, places, tuple(checkpoints))


def _absent_view(home: str) -> TranscriptView:
    return TranscriptView(
        source=TranscriptSource(state='unavailable', home=home, format=norm_read._FORMAT,
                                reason='Antigravity conversation database is absent', retry=True, native_absent=True),
        rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
    )


def view(session: SessionHandle, *, tip: str | None = None,
         reader: TranscriptReader | None = None) -> TranscriptView:
    """Expose stable DB history with the ordinary view's native cursor positions."""
    _check(reader)
    home = transcripts.reading_home(session)
    if home is None or session.native_id is None:
        return transcripts.view(session, tip=tip, reader=reader)
    try:
        identity = normalize_session_id(session.native_id)
    except ValueError:
        return transcripts.view(session, tip=tip, reader=reader)

    try:
        with ExitStack() as files:
            signatures = db.database_signatures(home, identity, reader=reader)
            if signatures[0] is None:
                return _absent_view(home)
            name, handle, info = transcripts._open_transcript_file(home, identity, 'transcript_full.jsonl')
            log_signature = transcripts._signature(info) if info is not None else None
            if handle is not None:
                files.callback(handle.close)
            key = (home, identity, signatures, log_signature)
            with _VIEW_LOCK:
                cached = _VIEWS.get(key)
                if cached is not None:
                    _VIEWS.move_to_end(key)
            if cached is not None:
                _check(reader)
                return cached.at(tip)

            with db.open_database(home, identity, reader=reader) as snapshot:
                if snapshot is None:
                    return _absent_view(home)
                logged = (transcripts._view_from_jsonl(name, handle, info, home, identity, tip=None,
                                                     enrich_from_db=True, reader=reader)
                          if handle is not None else None)
                if logged is not None and logged._db_stamp is not None and logged._db_stamp != snapshot.stamp:
                    raise TranscriptRowsChanged()
                built = _build_history(snapshot, home, identity, logged, reader)
    except (proto.InvalidProto, UnicodeDecodeError) as error:
        raise db.Unreadable('Invalid Antigravity transcript protobuf') from error

    stamp = built.full.stamp
    key = (home, identity, (stamp.db_signature, stamp.wal_signature), log_signature)
    with _VIEW_LOCK:
        _VIEWS[key] = built
        _VIEWS.move_to_end(key)
        while len(_VIEWS) > 2:
            _VIEWS.popitem(last=False)
    return built.at(tip)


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
        through = _history_tip(request)
        headers = tuple(snapshot.step_headers(reader=reader))
        cleared = {
            header.idx: (header.step_type, header.created_at)
            for header in headers
            if header.status == _STATUS.CLEARED and (through is None or header.idx <= through)
        }
        cleared_log = _cleared_jsonl_rows(home, identity, snapshot, cleared, reader) if cleared else None
        following_tools = (
            norm_read._following_from_headers(headers, {header.idx: i for i, header in enumerate(headers)},
                                              snapshot=snapshot, reader=reader)
            if cleared_log else None
        )
        transcript, complete, tip = norm_read._read_transcript(
            snapshot, media, identity, request.generation, request.mcp_servers, request.session.workspace,
            request.account, reader=reader, through=through, cleared_log=cleared_log,
            following_tools=following_tools,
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
    cwd = request.cwd if request.cwd is not None else request.transcript.cwd
    provenance = asdict(request.provenance) if request.provenance is not None else None
    written = write_normalized_session(request.transcript, model=request.model, cwd=cwd,
                                       settings=request.settings, target_provenance=provenance, home=home,
                                       native_id=request.native_id, now=request.now)
    return NormalizeWriteResult(native_id=written.native_id, lost=written.lost, written=written.written,
                                files=tuple(NormalizedFile(path=path, content=data) for path, data in written.files.items()))


_DEFAULT_BATCH_ROWS = 512
_MODEL_LOCK = Lock()
_MODEL_INDICES: OrderedDict[tuple, dict[int, set[tuple[str, str | None]]]] = OrderedDict()


def _check(reader: TranscriptReader | None) -> None:
    if reader is not None:
        reader.check()


def _models(snapshot: db.Database, steps: list[norm_read._Step], identity: str) -> dict[int, str]:
    if not any(step.kind == proto.CortexStepType.PLANNER_RESPONSE for step in steps):
        return {}
    # The generation table is keyed by generation, not step. Keep a small index
    # for a stable file snapshot so slicing a transcript never scans it per batch.
    key = (identity, snapshot._signatures)
    with _MODEL_LOCK:
        index = _MODEL_INDICES.get(key)
        if index is not None:
            _MODEL_INDICES.move_to_end(key)
    if index is None:
        index = norm_read._generation_model_index(snapshot)
        with _MODEL_LOCK:
            _MODEL_INDICES[key] = index
            while len(_MODEL_INDICES) > 2:
                _MODEL_INDICES.popitem(last=False)
    return norm_read._generation_models(snapshot, steps, index=index)


def _step_chunks(snapshot: db.Database, start: int, through: int, reader: TranscriptReader | None):
    while start <= through:
        steps = list(snapshot.steps(start_idx=start, limit=min(_DEFAULT_BATCH_ROWS, through - start + 1),
                                    reader=reader))
        steps = [row for row in steps if row.idx <= through]
        if not steps:
            break
        yield steps
        start = steps[-1].idx + 1


def _clip_ranges(ranges: list[list], through: int) -> list[list]:
    kept = []
    if through >= 0:
        for trajectory, end in ranges:
            kept.append([trajectory, min(through, end)])
            if end >= through:
                break
    return kept


def _extend_ranges(ranges: list[list], trajectory: str, end: int) -> None:
    if ranges and ranges[-1][0] == trajectory:
        ranges[-1][1] = end
    else:
        ranges.append([trajectory, end])


def _range_origin(ranges: list[list], idx: int) -> str | None:
    return next((trajectory for trajectory, end in ranges if idx <= end), None)


def _rewind_cut(saved: str, parents: tuple[_Parent, ...], previous: tuple[_Parent, ...],
                ranges: list[list], identity: str) -> int | None:
    def proves_cut(parent: _Parent) -> bool:
        return parent.kind != proto.CortexTrajectoryReferenceType.FORK or parent.same_conversation(identity)

    for offset, parent in enumerate(parents):
        if parent.trajectory == saved and proves_cut(parent):
            return min(item.through for item in parents[offset:] if proves_cut(item))
    common = 0
    for old, new in zip(previous, parents):
        if old != new:
            break
        common += 1
    changed_prunes = [item for item in parents[common:]
                      if item.kind in _REWIND_REFERENCE_TYPES and proves_cut(item)]
    if not changed_prunes:
        return None

    # An earlier trajectory can survive in the native parent chain or only in
    # the store's row ownership ranges after a reference was collapsed.
    ancestors = {trajectory: end for trajectory, end in ranges}
    for item in previous:
        ancestors[item.trajectory] = max(item.through, ancestors.get(item.trajectory, item.through))
    cut = min(item.through for item in changed_prunes)
    if not any(item.through == cut and item.trajectory in ancestors for item in changed_prunes):
        return None

    # Before aliasing a surviving prefix, prove each segment the new view
    # assigns to a parent. An ancestor may extend farther in the replacement
    # than it did in the saved history, so keep only their shared portion.
    start = 0
    for parent in sorted(parents, key=lambda item: item.through):
        if start > cut:
            break
        if parent.through >= start:
            previous_end = ancestors.get(parent.trajectory)
            if previous_end is None or previous_end < start:
                return None
            cut = min(cut, previous_end)
            start = parent.through + 1
    return cut


def _turn_fields(turn: norm_read._Turn) -> dict[str, Any]:
    return {name: getattr(turn, name) for name in (
        'kind', 'source', 'started_at', 'ended_at', 'end_state', 'end_reason', 'model', 'effort',
    )} | {'usage': dict(turn.usage)}


def _turn_patch(turn: norm_read._Turn, before: dict[str, Any], cause: str) -> NormalizedTurnMeta | None:
    after = _turn_fields(turn)
    changes = {name: value for name, value in after.items() if value != before.get(name)}
    if not changes:
        return None
    clear = tuple(name for name, value in changes.items() if value is None or name == 'usage' and not value)
    changes = {name: value for name, value in changes.items() if name not in clear}
    if 'usage' in changes:
        changes['usage'] = nt.TokenUsage(**changes['usage'])
    return NormalizedTurnMeta(id=turn.id, source_harness='agy', source_format=norm_read._FORMAT,
                              caused_by_row=cause, clear=clear, **changes)


@dataclass(frozen=True)
class _OpenCall:
    step_idx: int
    ordinal: int | None
    part: int | None
    call_id: str
    turn_id: str
    recovered: tuple[str, str, str, int | None] | None = None

    @classmethod
    def capture(cls, pair: norm_read._Pair, turn: norm_read._Turn) -> '_OpenCall':
        recovered = None
        if pair.recovered and pair.native_call is not None:
            recovered = (
                pair.native_call.get('id', ''),
                pair.native_call.get('name', ''),
                pair.native_call.get('arguments_json', ''),
                pair.target_idx,
            )
        return cls(pair.call_step.row.idx, pair.ordinal, pair.part, pair.call_id, turn.id, recovered)

    @classmethod
    def from_state(cls, saved: Sequence[Any]) -> '_OpenCall':
        step_idx, ordinal, part, call_id, turn_id, *rest = saved
        recovered = None
        if rest and rest[0] is not None:
            native_id, name, arguments_json, *extra = rest[0]
            recovered = (native_id, name, arguments_json, extra[0] if extra else None)
        return cls(step_idx, ordinal, part, call_id, turn_id, recovered)

    def restore(self, step: norm_read._Step, turn: norm_read._Turn) -> norm_read._Pair | None:
        if self.recovered is not None:
            native_id, name, arguments_json, target_idx = self.recovered
            call = proto.ChatToolCall.build(id=native_id, name=name, arguments_json=arguments_json)
            return norm_read._Pair(step, call, self.call_id, turn=turn, part=self.part,
                                   ordinal=self.ordinal, recovered=True, target_idx=target_idx)
        if self.ordinal is None:
            call = step.call or step.modified_call
        else:
            response = norm_read._get(step.payload, 'planner_response')
            calls = norm_read._get(response, 'tool_calls', ())
            if not 0 <= self.ordinal < len(calls):
                return None
            call = calls[self.ordinal]
        return norm_read._Pair(step, call, self.call_id, turn=turn, part=self.part, ordinal=self.ordinal)

    def state(self) -> list:
        base = [self.step_idx, self.ordinal, self.part, self.call_id, self.turn_id]
        if self.recovered is not None:
            base.append(list(self.recovered))
        return base


@dataclass(frozen=True)
class _Background:
    revision: str
    call: _OpenCall


def _has_media(entry: nt.Entry) -> bool:
    body = entry.body
    if isinstance(body, nt.Compaction):
        return any(_has_media(item) for item in body.kept)
    parts = body.parts if isinstance(body, (nt.Text, nt.Prompt)) else getattr(body, 'content', ())
    return any(isinstance(part, (nt.ImagePart, nt.AudioPart, nt.FilePart, nt.ResourcePart)) for part in parts)


def _omit_native_media(entry: nt.Entry) -> nt.Entry:
    # The store pages typed attachments separately and has no way to hide bytes
    # embedded in an opaque CortexStep when include_media is false.
    body = entry.body
    if isinstance(body, nt.Compaction):
        body = replace(body, opaque=None, kept=tuple(_omit_native_media(item) for item in body.kept))
    elif isinstance(body, nt.ToolResult):
        detail = replace(body.detail, native=None) if isinstance(body.detail, nt_tools.OtherToolDetail) else body.detail
        body = replace(body, native=None, detail=detail)
    elif isinstance(body, nt.AgentMessage):
        body = replace(body, opaque=None)
    return replace(entry, native=None, body=body)


def _revision(step: norm_read._Step) -> str:
    revision = db.step_revision(step.row)
    return f'{revision.status}:{revision.body_digest.hex()}'


class _Batch:
    def __init__(self, snapshot: db.Database, request: NormalizeIncrementalRequest, identity: str,
                 home: str, origins: _Origins, ranges: list[list], reader: TranscriptReader | None):
        self.snapshot = snapshot
        self._headers: tuple[db.StepHeader, ...] | None = None
        self._header_positions: dict[int, int] | None = None
        self._tool_results: dict[str, list[db.StepHeader]] | None = None
        self.request = request
        self.identity = identity
        self.home = Path(home)
        self.origins = origins
        self.ranges = ranges
        self.reader = reader
        self.current: norm_read._Turn | None = None
        self.open_turns: dict[str, norm_read._Turn] = {}
        self.calls: dict[tuple[int, int | None], _OpenCall] = {}
        self.allocated_call_ids: set[str] = set()
        self.background: dict[int, _Background] = {}
        self.tasks: dict[str, tuple[str, nt.TaskKind]] = {}
        self.schedules: dict[str, int] = {}
        self.servers = set(request.mcp_servers)
        self.rows: list[NormalizedRowRecord] = []
        self.updates: list[NormalizedEntryUpdate] = []
        self.turns: list[NormalizedTurnMeta] = []
        self.matched: list[str] = []
        self.matched_turns: dict[str, str | None] = {}
        self.row_order: list[str] = []
        self.lost: list[str] = []
        self.title: str | None = None
        self.written_origin, _, written_ref = (request.written_through or '').rpartition(':')
        self.written_idx = _step_index(written_ref)
        self.cwd = request.session.workspace
        if self.cwd is None and (data := snapshot.trajectory_metadata_blob()) is not None:
            uris = proto.CortexTrajectoryMetadata.parse(data).get('workspace_uris')
            if len(uris) == 1:
                self.cwd = norm_read._local_path(uris[0])

    def restore(self, state: dict[str, Any]) -> None:
        for id, fields in state.get('turns', {}).items():
            self.open_turns[id] = norm_read._Turn(id=id, **fields)
        self.current = self.open_turns.get(state.get('current'))
        self.allocated_call_ids.update(state.get('allocated_call_ids', ()))
        for saved in state.get('calls', ()):
            call = _OpenCall.from_state(saved)
            self.calls[(call.step_idx, call.ordinal)] = call
        for idx, revision, saved in state.get('background', ()):
            self.background[idx] = _Background(revision, _OpenCall.from_state(saved))
        self.tasks.update(state.get('tasks', {}))
        self.schedules.update(state.get('schedules', {}))
        self.servers.update(state.get('servers', ()))
        self.title = state.get('title')

    def _prune_turns(self) -> None:
        turn_ids = {call.turn_id for call in self.calls.values()}
        turn_ids.update(item.call.turn_id for item in self.background.values())
        if self.current is not None:
            turn_ids.add(self.current.id)
        self.open_turns = {id: turn for id, turn in self.open_turns.items() if id in turn_ids}

    def state(self) -> dict[str, Any]:
        return {
            'current': self.current.id if self.current is not None else None,
            'turns': {id: _turn_fields(turn) | {'has_assistant': turn.has_assistant, 'compacted': turn.compacted}
                      for id, turn in self.open_turns.items()},
            'calls': [call.state() for call in self.calls.values()],
            'allocated_call_ids': sorted(self.allocated_call_ids),
            'background': [[idx, item.revision, item.call.state()] for idx, item in self.background.items()],
            'tasks': {id: list(task) for id, task in self.tasks.items()}, 'schedules': self.schedules,
            'servers': sorted(self.servers), 'title': self.title, 'cwd': self.cwd,
        }

    def _stored_row(self, idx: int) -> str:
        return _native_row(_range_origin(self.ranges, idx) or self.origins(idx), idx)

    def _turn_id(self, turn: norm_read._Turn | None) -> str | None:
        if turn is None:
            return None
        idx = _step_index(turn.id)
        if idx is not None and self._in_written_prefix(idx):
            return self._stored_row(idx)
        return 'preamble' if turn.kind == 'preamble' else turn.id

    def _in_written_prefix(self, idx: int) -> bool:
        return (self.written_idx is not None and idx <= self.written_idx
                and _range_origin(self.ranges, idx) == self.written_origin)

    def _checkpoint_indices(self, start: int, stop: int):
        for chunk in _step_chunks(self.snapshot, start, stop, self.reader):
            yield from (row.idx for row in chunk)

    def _remember_turns(self, *turns: norm_read._Turn | None) -> None:
        for turn in turns:
            if turn is not None:
                self.open_turns[turn.id] = turn

    def _restore_pairs(self, previous: dict[int, norm_read._Step]) -> tuple[norm_read._Pair, ...]:
        pairs = []
        for call in self.calls.values():
            _check(self.reader)
            step, turn = previous.get(call.step_idx), self.open_turns.get(call.turn_id)
            if step is not None and turn is not None and (pair := call.restore(step, turn)) is not None:
                pairs.append(pair)
        return tuple(pairs)

    def _refresh_background(self, previous: dict[int, norm_read._Step], engine: norm_read._Reader) -> None:
        for idx, item in tuple(self.background.items()):
            _check(self.reader)
            step = previous.get(idx)
            if step is None:
                continue
            revision = _revision(step)
            if revision == item.revision or not step.stable:
                continue
            owner = previous.get(item.call.step_idx)
            turn = self.open_turns.get(item.call.turn_id)
            pair = item.call.restore(owner, turn) if owner is not None and turn is not None else None
            if pair is None:
                continue
            before = _turn_fields(turn)
            pair.result_step = step
            # A terminal result can replace all native evidence that the task ran in the background.
            pair.backgrounded = True
            engine.results[idx] = pair
            engine._result(step)
            del engine.results[idx]
            if turn.entries:
                entry = turn.entries.pop()[1]
                if _has_media(entry):
                    entry = _omit_native_media(entry)
                entry = engine.media._load_entry(entry)
                row_id = self._stored_row(idx)
                link = (
                    NormalizedResultLink(call_row=self._stored_row(item.call.step_idx), answers=True, in_call_turn=True)
                    if item.call.step_idx != idx and isinstance(entry.body, nt.ToolResult) else None
                )
                self.updates.append(NormalizedEntryUpdate(native_row=row_id, entry=entry,
                                                           part_index=entry.part_index, caused_by_row=row_id,
                                                           pending=step.background, result_link=link))
                if patch := _turn_patch(turn, before, row_id):
                    self.turns.append(replace(patch, id=self._turn_id(turn)))
            if step.background:
                self.background[idx] = _Background(revision, item.call)
            else:
                del self.background[idx]

    def _snapshot_headers(self) -> tuple[tuple[db.StepHeader, ...], dict[int, int]]:
        if self._headers is None or self._header_positions is None:
            self._headers = tuple(self.snapshot.step_headers(reader=self.reader))
            self._header_positions = {header.idx: i for i, header in enumerate(self._headers)}
        return self._headers, self._header_positions

    def _competing_tool_result(self, pair: norm_read._Pair, first: int, last: int) -> bool:
        native = pair.native_call
        if native is None or not (call_id := native.get('id')):
            return False
        name = native.get('name')
        call_idx = pair.call_step.row.idx
        if self._tool_results is None:
            index: dict[str, list[db.StepHeader]] = {}
            headers, _ = self._snapshot_headers()
            for header in headers:
                if header.step_type in norm_read._NON_TOOLS:
                    continue
                for alias in {header.call_id, header.modified_call_id}:
                    if alias:
                        index.setdefault(alias, []).append(header)
            self._tool_results = index
        # In-batch pairing handles live results and duplicate cleared results
        # there. Check the rest of the snapshot before treating a cleared
        # result as the sole answer to its call.
        return any(
            header.idx > call_idx
            and (header.idx > last or header.status == _STATUS.CLEARED and header.idx < first)
            and (not name or not (header.tool_name or header.modified_tool_name)
                 or name in (header.tool_name, header.modified_tool_name))
            for header in self._tool_results.get(call_id, ())
        )

    def process(self, steps: list[norm_read._Step], *, emit: bool, refresh_background: bool = False) -> None:
        indices = {call.step_idx for call in self.calls.values()}
        if refresh_background:
            indices.update(self.background)
            indices.update(item.call.step_idx for item in self.background.values())
        previous = {idx: norm_read._Step.from_row(row, preserve_native=emit)
                    for idx, row in self.snapshot.steps_by_index(indices, reader=self.reader).items()}
        media = norm_read._Media(self.identity, self.home, None, emit)
        cleared = {step.row.idx: (step.kind, db.step_created_at(step.row))
                   for step in steps if step.status == _STATUS.CLEARED}
        if refresh_background:
            for idx in self.background:
                if (prev := previous.get(idx)) is not None and prev.status == _STATUS.CLEARED:
                    cleared[idx] = (prev.kind, db.step_created_at(prev.row))
        cleared_log = (_cleared_jsonl_rows(str(self.home), self.identity, self.snapshot, cleared, self.reader)
                       if cleared else None)
        def competing_result(pair: norm_read._Pair) -> bool:
            return self._competing_tool_result(pair, steps[0].row.idx, steps[-1].row.idx)

        following_tools = (
            norm_read._following_from_headers(*self._snapshot_headers(), snapshot=self.snapshot, reader=self.reader)
            if cleared_log else None
        )
        engine = norm_read._Reader(steps, media, self.cwd, tuple(self.servers), self.request.account, True,
                                  _models(self.snapshot, steps, self.identity),
                                  prior=self._restore_pairs(previous), checkpoint_indices=self._checkpoint_indices,
                                  cleared_log=cleared_log, competing_result=competing_result if steps else None,
                                  following_tools=following_tools,
                                  allocated_ids=self.allocated_call_ids)
        engine.tasks.update(self.tasks)
        engine.schedules = self.schedules | engine.schedules
        engine.current = self.current
        if refresh_background:
            self._refresh_background(previous, engine)
        for step in steps:
            _check(self.reader)
            self._process_step(engine, step, emit=emit)
        self.current = engine.current
        self.tasks, self.schedules = engine.tasks, engine.schedules
        self.servers.update(engine.servers)
        self.title = engine.title or self.title
        self._remember_turns(self.current)
        self._prune_turns()
        self.lost.extend(media.lost)

    def _base_call(self, engine: norm_read._Reader, pair: norm_read._Pair) -> nt.ToolCall:
        if pair.base_call is None:
            call = pair.resolved_call if pair.result_step is None else None
            if call is None:
                call, _ = norm_read._tool_entries(
                    replace(pair, result_step=None, result=None), engine.media, engine.schedules, engine.servers)
            pair.base_call = replace(call, unanswered=True)
        return pair.base_call

    def _answer_call(self, engine: norm_read._Reader, pair: norm_read._Pair, cause: str) -> NormalizedEntryUpdate | None:
        step = pair.call_step
        idx = step.row.idx
        if pair.resolved_call is None or self._in_written_prefix(idx):
            return None
        call = replace(pair.resolved_call, unanswered=True)
        if call == self._base_call(engine, pair):
            return None
        # Core answers the call from the result link. This update carries the
        # call fields learned from that result and is active only with it.
        model, effort, _, usage = norm_read._reply_metadata(
            step, _models(self.snapshot, [step], self.identity).get(idx))
        reply = norm_read._get(step.payload, 'planner_response')
        stop = norm_read._get(reply, 'stop_reason')
        entry = nt.Entry(body=call, role='assistant', ref=step.ref,
                         part_index=pair.part, group_id=step.ref, cursor=step.ref, at=step.at,
                         working_dir=self.cwd, model=model, effort=effort,
                         stop=norm_read._STOPS.get(stop, str(stop)) if stop else None,
                         usage=usage if pair.part == 0 else None,
                         native=step.native if pair.part == 0 and not norm_read._get(reply, 'media') else None)
        return NormalizedEntryUpdate(native_row=self._stored_row(idx), part_index=pair.part,
                                     entry=entry, caused_by_row=cause)

    def _process_step(self, engine: norm_read._Reader, step: norm_read._Step, *, emit: bool) -> None:
        idx = step.row.idx
        row_id = self.origins.row(idx) if emit else self._stored_row(idx)
        cleared = step.status == _STATUS.CLEARED
        matched = (emit and not cleared and self.origins(idx) != self.origins.trajectory
                   and row_id in self.request.known_rows)
        result = engine.results.get(idx)
        owners = {turn.id: turn for turn in (engine.current, result.turn if result else None) if turn is not None}
        before = {id: _turn_fields(turn) for id, turn in owners.items()}
        engine.convert_step(step)
        if result is not None and result.turn is not None:
            owner = result.turn
        else:
            owner = engine.current
        if owner is not None:
            owners[owner.id] = owner
        self._remember_turns(*owners.values())

        call_parts = {}
        for pair in engine.calls.get(idx, ()):
            if pair.turn is None or pair.part is None or pair.abandoned:
                continue
            if norm_read._get(pair.native_call, 'id'):
                self.calls[(idx, pair.ordinal)] = _OpenCall.capture(pair, pair.turn)
            call_parts[pair.part] = pair

        entries, pending, result_links = [], [], {}
        if emit and not matched and owner is not None:
            carries_media = any(_has_media(entry) for _, entry in owner.entries)
            for _, entry in owner.entries:
                if entry.abandoned:
                    # The view includes zero-entry rows as native cursor anchors.
                    continue
                if carries_media:
                    entry = _omit_native_media(entry)
                part_idx = len(entries)
                if isinstance(entry.body, nt.ToolCall) and (pair := call_parts.get(entry.part_index)) is not None:
                    entry = replace(entry, body=self._base_call(engine, pair))
                    pending.append(part_idx)
                if isinstance(entry.body, nt.ToolResult):
                    if step.background and not entry.abandoned:
                        pending.append(part_idx)
                    if result is not None and (result.call_step is not step or step.kind != _STEPS.GENERIC):
                        call_row = row_id if result.call_step is step else self._stored_row(result.call_step.row.idx)
                        result_links[part_idx] = NormalizedResultLink(call_row=call_row, answers=True,
                                                                      in_call_turn=True)
                entries.append(engine.media._load_entry(entry))
        if owner is not None:
            owner.entries.clear()

        if result is not None and result.call_step is not step:
            self.calls.pop((result.call_step.row.idx, result.ordinal), None)
            if emit and not matched and result.part is not None and not result.abandoned and result.result is not None:
                if (update := self._answer_call(engine, result, row_id)) is not None:
                    self.updates.append(update)
        if (step.kind == proto.CortexStepType.GENERIC and step.background
                and result is not None and owner is not None and not result.abandoned):
            self.background[idx] = _Background(_revision(step), _OpenCall.capture(result, owner))

        if emit:
            _extend_ranges(self.ranges, self.origins(idx), idx)
            self.row_order.append(row_id)
            row_turn = engine.current or owner
            if matched:
                self.matched.append(row_id)
                self.matched_turns[row_id] = self._turn_id(row_turn)
            else:
                self.rows.append(NormalizedRowRecord(native_row=row_id, turn_id=self._turn_id(row_turn),
                                                     entries=tuple(entries), pending=tuple(pending),
                                                     result_links=result_links, shareable=not cleared))
            for id, turn in owners.items():  # also of a copy: the turn it ends can be the fork's own
                if patch := _turn_patch(turn, before.get(id, {}), row_id):
                    self.turns.append(replace(patch, id=self._turn_id(turn)))


def normalize_incremental(request: NormalizeIncrementalRequest, *,
                          reader: TranscriptReader | None = None) -> NormalizeIncrementalResult:
    _check(reader)
    home = storage.recorded_home(request.session, request.environment)
    if home is None or request.session.native_id is None:
        raise db.Unreadable('No recorded Antigravity conversation home or ID')
    identity = normalize_session_id(request.session.native_id)
    try:
        with db.open_database(home, identity, reader=reader) as snapshot:
            if snapshot is None:
                raise TranscriptUnavailable(
                    'Antigravity conversation database is absent',
                    state='unavailable', retry=True, native_absent=True,
                )
            return _incremental_snapshot(snapshot, request, identity, home, reader)
    except proto.InvalidProto as error:
        raise db.Unreadable('Invalid Antigravity transcript protobuf') from error


def _incremental_snapshot(snapshot: db.Database, request: NormalizeIncrementalRequest, identity: str,
                          home: str, reader: TranscriptReader | None) -> NormalizeIncrementalResult:
    trajectory = snapshot.trajectory_meta().trajectory_id
    parents = _parents(snapshot)
    origins = _Origins(trajectory, parents)
    state = dict(request.state or {})
    if state and state.get('version') != 1:
        return NormalizeIncrementalResult(unresolved=True)
    saved = state.get('trajectory_id')
    last = state.get('last_step_idx', -1)
    ranges = [list(item) for item in state.get('ranges', ())]
    writer, delimiter, ref = (request.written_through or '').rpartition(':')
    written_idx = _step_index(ref) if writer and delimiter else None
    if request.written_through is not None and written_idx is None:
        return NormalizeIncrementalResult(unresolved=True)
    if not state and written_idx is not None:
        last, saved, ranges = written_idx, writer, [[writer, written_idx]]

    rewinds = ()
    # Older resume states need one replay to reconstruct the allocated IDs.
    upgrade_call_ids = last >= 0 and saved == trajectory and 'turns' in state and 'allocated_call_ids' not in state
    replay = last >= 0 and ('turns' not in state or upgrade_call_ids)
    if saved is not None and saved != trajectory:
        previous = tuple(_Parent(*item) for item in state.get('parents', ()))
        cut = _rewind_cut(saved, parents, previous, ranges, identity)
        if cut is None:
            return NormalizeIncrementalResult(unresolved=True)
        if cut < last:
            last = max(-1, cut)
            owner = _range_origin(ranges, last)
            rewinds = (NormalizedRewind(cut_after_row=_native_row(owner, last) if last >= 0 and owner else None,
                                        cut_before_first=last < 0, cut_by_row=trajectory),)
            ranges = _clip_ranges(ranges, last)
        replay = True

    written_matched = False
    if written_idx is not None:
        if rewinds:
            # A proved rewind can deliberately discard the written boundary.
            written_matched = last < 0 or next(snapshot.step_headers((last,), reader=reader), None) is not None
        elif origins.row(written_idx) == request.written_through:
            written_matched = next(snapshot.step_headers((written_idx,), reader=reader), None) is not None
        if saved == writer and not written_matched:
            # Without the written boundary or a proved cut, a later row cannot
            # extend the stored prefix or establish that the write was opened.
            return NormalizeIncrementalResult(unresolved=True)

    batch = _Batch(snapshot, request, identity, home, origins, ranges, reader)
    aliases = []
    if replay:
        for chunk in _step_chunks(snapshot, 0, last, reader):
            steps = [norm_read._Step.from_row(row, preserve_native=False) for row in chunk]
            if saved is not None and saved != trajectory:
                for row in chunk:
                    logical = batch._stored_row(row.idx)
                    physical = origins.row(row.idx)
                    if physical != logical:
                        aliases.append((physical, logical))
            batch.process(steps, emit=False)
        if upgrade_call_ids:
            # Keep IDs of pending calls already written by the older adapter.
            allocated_ids = batch.allocated_call_ids
            batch = _Batch(snapshot, request, identity, home, origins, ranges, reader)
            batch.restore(state)
            batch.allocated_call_ids.update(allocated_ids)
    else:
        batch.restore(state)

    limit = request.max_rows if request.max_rows is not None else _DEFAULT_BATCH_ROWS
    if type(limit) is not int or not 0 < limit < (1 << 63) - 1:
        raise ValueError('max_rows must be a positive SQLite integer')
    steps = []
    has_more = False
    for row in snapshot.steps(start_idx=last + 1, limit=limit + 1, reader=reader):
        step = norm_read._Step.from_row(row, preserve_native=True)
        if not step.stable:
            break
        if len(steps) >= limit:
            has_more = True
            break
        steps.append(step)
    batch.process(steps, emit=True, refresh_background=True)
    changed_cwd = batch.cwd != state.get('cwd')
    changed_title = batch.title != state.get('title')
    updated = bool(steps or replay or rewinds or batch.updates or request.state is None or changed_cwd or changed_title)
    state_out = (batch.state() | {
        'version': 1, 'trajectory_id': trajectory, 'last_step_idx': steps[-1].row.idx if steps else last,
        'ranges': ranges, 'parents': [[item.trajectory, item.through, item.kind] for item in parents],
    }) if updated or saved != trajectory else None
    return NormalizeIncrementalResult(
        rewinds=rewinds, rows=tuple(batch.rows), updates=tuple(batch.updates), turns=tuple(batch.turns),
        matched_rows=tuple(batch.matched), matched_row_turns=batch.matched_turns,
        row_order=tuple(batch.row_order), row_aliases=tuple(aliases),
        state=state_out, has_more=has_more, written_matched=written_matched,
        cwd=batch.cwd if changed_cwd else None, title=batch.title if changed_title else None,
        lost=tuple(dict.fromkeys(batch.lost)),
    )
