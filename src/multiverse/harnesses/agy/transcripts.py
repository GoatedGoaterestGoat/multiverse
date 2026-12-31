"""Read Antigravity CLI's session transcripts without touching a live service.

Reads only the exact recorded conversation under `session.home`:
`brain/<uuid>/.system_generated/logs/transcript_full.jsonl` enriched from `conversations/<uuid>.db` for
`RowFact.call_id` and finished backgrounded `GENERIC` steps' final status and output, falling back to
`conversations/<uuid>.db` (zero-write, including live WAL) before lossy `transcript.jsonl` when the full log is
absent. Walks path components with `O_DIRECTORY | O_NOFOLLOW`; unknown database versions, schemas, step formats
or oversized live snapshots fall back to plain `transcript_full.jsonl` when present and fail closed when reading
`.db` directly.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from ..types import (
    RowFact, TranscriptRowsChanged, TranscriptSource, TranscriptView,
    TurnEnded, TurnProjection, TurnStarted, normalize_session_id,
)
from . import db as agy_db, proto as agy_proto, storage

BODY_LIMIT = 16 << 20
MAX_ROWS = 200_000
PREVIEW_LIMIT = 160
NO_STORAGE = "mv2 has no record of this agent's Antigravity storage; resume it once"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_TASK_SENDER = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/task-\d+$', re.IGNORECASE)
_AGENT_SENDER = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$', re.IGNORECASE)
_NONTERMINAL_STATUSES = frozenset(('', 'UNSPECIFIED', 'PENDING', 'RUNNING', 'GENERATING', 'WAITING', 'QUEUED'))
_MESSAGE_PRIORITIES = {
    0: 'MESSAGE_PRIORITY_UNSPECIFIED',
    1: 'MESSAGE_PRIORITY_LOW',
    2: 'MESSAGE_PRIORITY_NORMAL',
    3: 'MESSAGE_PRIORITY_HIGH',
}
_DB_FORMAT = 'agy-db-v1'
_REWIND_REFERENCE_TYPES = (
    agy_proto.CortexTrajectoryReferenceType.UNSPECIFIED,
    agy_proto.CortexTrajectoryReferenceType.PRUNE,
    agy_proto.CortexTrajectoryReferenceType.FORK,
)


class Unreadable(ValueError):
    """Transcript storage or file cannot be read safely."""


@dataclass(frozen=True)
class _RowEntry:
    fact: RowFact
    offset: int
    size: int
    digest: str
    chain: str
    pre_logged: bool = False
    step_idx: int | None = None
    db_revision: agy_db.StepRevision | None = None
    overlay_generic: bool = False
    from_db: bool = False


@dataclass(frozen=True, kw_only=True)
class AgyView(TranscriptView):
    native_id: str
    transcript_name: str | None = None
    _entries: tuple[_RowEntry, ...] = ()
    _signature: tuple[int, int, int, int, int] | None = None
    _db_stamp: agy_db.SnapshotStamp | None = None


def _check(reader) -> None:
    if reader is not None:
        reader.check()


def _deadline(reader) -> None:
    if reader is not None and time.monotonic() >= getattr(reader, 'deadline', 0):
        reader.check()


def _signature(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _same_prefix(before: tuple[int, int, int, int, int], after: tuple[int, int, int, int, int]) -> bool:
    return before[:2] == after[:2] and after[2] >= before[2]


def reading_home(session) -> str | None:
    """Recorded storage home for `session`; only falls back to caller env inside the agent's own session."""
    if isinstance(session.home, str) and os.path.isabs(session.home):
        return session.home
    own = os.environ.get('MV2_AGENT_DIR')
    if (not own or not session.session_file
            or os.path.realpath(own) != os.path.realpath(Path(session.session_file).parent)):
        return None
    return os.path.realpath(storage.agy_home(os.environ))


def _open_transcript_file(home: str, canonical_id: str, preferred_name: str | None = None):
    """Open the exact transcript file anchored under `home` without following links.

    Returns `(name, handle, stat_result)` or `(None, None, None)` when cleanly absent.
    Raises `Unreadable` on symlinks, non-regular files, or unreadable directories.
    """
    root = Path(home)
    try:
        cur = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        if error.errno == errno.ENOENT:
            return None, None, None
        raise Unreadable(f"Antigravity storage {root} can't be read") from error
    try:
        for part in ('brain', canonical_id, '.system_generated', 'logs'):
            try:
                child = os.open(part, _DIR_FLAGS, dir_fd=cur)
            except OSError as error:
                if error.errno == errno.ENOENT:
                    return None, None, None
                if error.errno == errno.ELOOP:
                    raise Unreadable(f'Antigravity transcript path component {part!r} is a link') from error
                raise Unreadable(f"Antigravity transcript directory can't be read ({error})") from error
            os.close(cur)
            cur = child
        names = (preferred_name,) if preferred_name else ('transcript_full.jsonl', 'transcript.jsonl')
        for name in names:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=cur)
            except OSError as error:
                if error.errno == errno.ENOENT:
                    continue
                if error.errno == errno.ELOOP:
                    raise Unreadable(f'Antigravity transcript {name} is a link') from error
                raise Unreadable(f"Antigravity transcript {name} can't be read ({error})") from error
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise Unreadable(f'Antigravity transcript {name} is not a regular file')
                os.set_blocking(fd, True)
                return name, os.fdopen(fd, 'rb'), info
            except BaseException:
                os.close(fd)
                raise
        return None, None, None
    finally:
        os.close(cur)


def _preview(text: str | None) -> str:
    if not isinstance(text, str) or not text:
        return ''
    collapsed = ' '.join(text.split())
    if len(collapsed) <= PREVIEW_LIMIT:
        return collapsed
    return collapsed[:PREVIEW_LIMIT - 1].rstrip() + '…'


def _extract_user_preview(row: dict) -> str:
    content = row.get('content')
    if not isinstance(content, str):
        return ''
    match = storage._USER_REQUEST_BLOCK.search(content)
    return _preview(match.group(1) if match else content)


def _classify_row(row: dict, *, turn_open: bool) -> tuple[str, str, str | None, str | None, bool, str, bool, bool]:
    """Return `(kind, label, source, stop, ends_turn, preview, next_turn_open, pre_logged)` for one row.

    `pre_logged` is True for prompt rows Antigravity appends to the trajectory before firing `PreInvocation`
    (`USER_INPUT` and Stop-hook continuations), and False for `agentapi` and background task-notification
    messages, which Antigravity appends after `PreInvocation` at `step-{initialNumSteps}`.
    """
    raw_type = row.get('type')
    kind = raw_type if isinstance(raw_type, str) and raw_type.strip() and raw_type.isprintable() else 'unknown'
    raw_source = row.get('source')

    if kind == 'USER_INPUT':
        if raw_source == 'SYSTEM_SDK':
            if turn_open:
                return kind, 'mid_turn', 'plugin', None, False, '', True, False
            return kind, 'prompt', 'plugin', None, False, _extract_user_preview(row), True, True
        src = 'human' if raw_source == 'USER_EXPLICIT' else None
        return kind, 'prompt', src, None, False, _extract_user_preview(row), True, True

    if kind == 'PLANNER_RESPONSE':
        tools = row.get('tool_calls')
        has_tools = isinstance(tools, list) and len(tools) > 0
        status = str(row.get('status') or '').upper()
        stop = None
        ends_turn = False
        if status in ('CANCELED', 'CANCELLED', 'INTERRUPTED'):
            stop = 'interrupted'
            ends_turn = True
        elif status in ('ERROR', 'INVALID'):
            stop = 'error'  # Antigravity may try again by itself: the tracker closes the turn when nothing of the model follows
        elif not has_tools and status == 'DONE':
            text_present = any(
                isinstance(row.get(key), str) and row.get(key).strip()
                for key in ('content', 'response', 'text')
            )
            if text_present:
                stop = 'end_turn'
                ends_turn = True
        next_open = False if ends_turn else turn_open
        return kind, 'response', None, stop, ends_turn, '', next_open, False

    if kind == 'GENERIC':
        label = 'tool_result' if raw_source == 'MODEL' else 'meta'
        return kind, label, None, None, False, '', turn_open, False

    if kind == 'SYSTEM_MESSAGE':
        stop_payloads = storage._extracted_candidates(row, route='stop-hook')
        if stop_payloads:
            return kind, 'prompt', 'plugin', None, False, _preview(stop_payloads[0]), True, True
        envelopes = storage._extract_message_envelopes(row)
        if envelopes:
            system_bodies = [
                body for sender, priority, body in envelopes
                if storage._is_agentapi_envelope(sender, priority, body)
            ]
            if system_bodies:
                label = 'mid_turn' if turn_open else 'prompt'
                preview = _preview(system_bodies[0]) if label == 'prompt' else ''
                return kind, label, 'plugin', None, False, preview, True, False
            event_type = row.get('event_type') if isinstance(row.get('event_type'), str) else ''
            task_bodies = [
                body for sender, _priority, body in envelopes
                if isinstance(sender, str) and (
                    (event_type == 'task_notification' and sender != 'system')
                    if event_type else _TASK_SENDER.match(sender)
                )
            ]
            if task_bodies:
                label = 'mid_turn' if turn_open else 'prompt'
                preview = _preview(task_bodies[0]) if label == 'prompt' else ''
                return kind, label, 'task-notification', None, False, preview, True, False
            peer_bodies = [
                body for sender, _priority, body in envelopes
                if isinstance(sender, str) and (
                    (event_type == 'agent_message' and sender != 'system')
                    if event_type else _AGENT_SENDER.match(sender)
                )
            ]
            if peer_bodies:
                label = 'mid_turn' if turn_open else 'prompt'
                preview = _preview(peer_bodies[0]) if label == 'prompt' else ''
                return kind, label, 'peer', None, False, preview, True, False
            return kind, 'injected', None, None, False, '', turn_open, False
        return kind, 'injected', None, None, False, '', turn_open, False

    if kind == 'CHECKPOINT':
        return kind, 'compaction', None, None, False, '', False, False

    return kind, 'meta', None, None, False, '', turn_open, False


def _empty(state: str, reason: str, *, home: str | None = None, native_id: str = '', retry: bool = False) -> AgyView:
    return AgyView(
        native_id=native_id,
        source=TranscriptSource(state=state, home=home, reason=reason, retry=retry),
        rows=(),
        history=(),
        context_from=0,
        tip=None,
        gap=None,
        history_version=0,
    )


def _format_timestamp(stamp: agy_proto.Message | None) -> str | None:
    if stamp is None:
        return None
    seconds, nanos = stamp.get('seconds', 0), stamp.get('nanos', 0)
    if not 0 <= nanos < 1_000_000_000:
        return None
    try:
        at = datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec='seconds').removesuffix('+00:00')
    except (OverflowError, OSError, ValueError):
        return None
    return at + (f'.{nanos:09d}'.rstrip('0') if nanos else '') + 'Z'


def _user_input_text(user_input: agy_proto.Message | None) -> str:
    if user_input is None:
        return ''
    text = user_input.get('user_response') or user_input.get('query') or ''
    if text:
        return text
    parts = [item.get('text') or '' for item in user_input.get('items') or () if item.get('text')]
    return ''.join(parts)


def _system_message_text(sys_msg: agy_proto.Message | None) -> str:
    if sys_msg is None:
        return ''
    text = sys_msg.get('message') or ''
    if text:
        return text
    agent_msg = sys_msg.get('agent_message')
    if agent_msg is None:
        return ''
    sender = agent_msg.get('sender') or ''
    content = agent_msg.get('content') or ''
    if not sender:
        return content
    sent_at = _format_timestamp(agent_msg.get('timestamp'))
    prio_val = agent_msg.get('priority')
    prio = _MESSAGE_PRIORITIES.get(prio_val, str(prio_val)) if prio_val is not None else None
    at_part = f'timestamp={sent_at} ' if sent_at else ''
    prio_part = f' priority={prio}' if prio else ''
    return f'[Message] {at_part}sender={sender}{prio_part} content={content}'


def _step_call_id(metadata: agy_proto.Message | None) -> str | None:
    if metadata is not None:
        for field in ('tool_call', 'modified_tool_call'):
            tc = metadata.get(field)
            if tc is not None:
                cid = tc.get('id')
                if isinstance(cid, str) and cid:
                    return cid
    return None


def _db_step_row_size(row: agy_db.StepRow) -> int:
    return sum(
        len(blob) for blob in (
            row.metadata, row.error_details, row.permissions, row.task_details, row.render_info, row.step_payload,
        )
        if blob is not None
    )


def _db_step_to_dict(row: agy_db.StepRow) -> dict:
    """Project one native `.db` `StepRow` into the JSONL-compatible row dictionary shape."""
    kind = agy_db.STEP_TYPE_NAMES.get(row.step_type, f'STEP_{row.step_type}')
    status = agy_db.STEP_STATUS_NAMES.get(row.status, f'STATUS_{row.status}')
    payload = row.decode_payload()
    metadata = row.decode_metadata() or (payload.get('metadata') if payload is not None else None)
    out: dict[str, object] = {
        'step_index': row.idx,
        'type': kind,
        'status': status,
    }
    source_int = metadata.get('source') if metadata is not None else None
    if source_int in agy_db.STEP_SOURCE_NAMES:
        out['source'] = agy_db.STEP_SOURCE_NAMES[source_int]
    at = _format_timestamp(metadata.get('created_at') if metadata is not None else None)
    if at:
        out['created_at'] = at

    if row.step_type == agy_proto.CortexStepType.USER_INPUT:
        text = _user_input_text(payload.get('user_input') if payload is not None else None)
        if text:
            out['content'] = text
    elif row.step_type == agy_proto.CortexStepType.PLANNER_RESPONSE:
        pr = payload.get('planner_response') if payload is not None else None
        if pr is not None:
            text = pr.get('modified_response') or pr.get('response') or ''
            if text:
                out['content'] = text
            thinking = pr.get('thinking') or ''
            if thinking:
                out['thinking'] = thinking
            calls = pr.get('tool_calls') or ()
            if calls:
                tc_list = []
                for tc in calls:
                    entry: dict[str, object] = {'name': tc.get('name') or ''}
                    if tc.get('id'):
                        entry['id'] = tc.get('id')
                    raw_args = tc.get('arguments_json') or ''
                    if raw_args:
                        try:
                            entry['args'] = json.loads(raw_args)
                        except ValueError:
                            entry['args'] = raw_args
                    else:
                        entry['args'] = {}
                    tc_list.append(entry)
                out['tool_calls'] = tc_list
        if metadata is not None:
            model_info = metadata.get('model_info')
            if model_info is not None:
                model_name = model_info.get('model_name') or model_info.get('chat_model_name') or ''
                if model_name:
                    out['model'] = model_name
            usage = metadata.get('model_usage')
            if usage is not None:
                for src_key, dst_key in (
                    ('input_tokens', 'input_tokens'),
                    ('output_tokens', 'output_tokens'),
                    ('cache_read_tokens', 'cache_read_tokens'),
                ):
                    val = usage.get(src_key)
                    if val is not None:
                        out[dst_key] = val
    elif row.step_type == agy_proto.CortexStepType.GENERIC:
        summary = agy_db.generic_step_summary(row)
        if summary is not None:
            if summary.tool_name:
                out['tool_name'] = summary.tool_name
            if summary.call_id:
                out['call_id'] = summary.call_id
            if summary.result_text is not None:
                out['content'] = summary.result_text
            if summary.error_text is not None:
                out['error'] = summary.error_text
            if summary.full_output_uri is not None:
                out['full_output_uri'] = summary.full_output_uri
        generic = payload.get('generic') if payload is not None else None
        if generic is not None:
            args_entries = generic.get('args') or ()
            if args_entries:
                args_map = {a.get('key'): a.get('value', '') for a in args_entries if a.get('key')}
                if args_map:
                    out['args'] = args_map
    elif row.step_type == agy_proto.CortexStepType.SYSTEM_MESSAGE:
        text = _system_message_text(payload.get('system_message') if payload is not None else None)
        if text:
            out['content'] = text
    elif row.step_type == agy_proto.CortexStepType.CHECKPOINT:
        cp = payload.get('checkpoint') if payload is not None else None
        if cp is not None:
            text = cp.get('session_summary') or cp.get('user_intent') or ''
            if text:
                out['content'] = text
    elif row.step_type == agy_proto.CortexStepType.ERROR_MESSAGE:
        em = payload.get('error_message') if payload is not None else None
        err = (em.get('error') if em is not None else None) or row.decode_error_details() or (
            payload.get('error') if payload is not None else None
        )
        if err is not None:
            err_text = (
                err.get('short_error') or err.get('user_error_message')
                or err.get('full_error') or err.get('model_error_message') or ''
            )
            if err_text:
                out['error'] = err_text
    elif payload is not None:
        for field, attr in (
            ('directory_rules', 'content'),
            ('ephemeral_message', 'content'),
            ('finish', 'output_string'),
        ):
            sub = payload.get(field)
            if sub is not None:
                val = sub.get(attr)
                if isinstance(val, str) and val:
                    out['content'] = val
                    break
    return out


def _db_row_classification_dict(row: agy_db.StepRow) -> tuple[dict, str | None]:
    """Build the minimal dict `_classify_row` needs for one `.db` step without decoding `GENERIC` payloads."""
    kind = agy_db.STEP_TYPE_NAMES.get(row.step_type, f'STEP_{row.step_type}')
    status = agy_db.STEP_STATUS_NAMES.get(row.status, f'STATUS_{row.status}')
    metadata = row.decode_metadata()
    source_int = metadata.get('source') if metadata is not None else None
    source_name = agy_db.STEP_SOURCE_NAMES.get(source_int) if source_int is not None else None
    at = _format_timestamp(metadata.get('created_at') if metadata is not None else None)
    call_id = _step_call_id(metadata) if row.step_type == agy_proto.CortexStepType.GENERIC else None
    doc: dict[str, object] = {
        'step_index': row.idx,
        'type': kind,
        'status': status,
    }
    if source_name is not None:
        doc['source'] = source_name
    elif row.step_type == agy_proto.CortexStepType.GENERIC and call_id is not None:
        doc['source'] = 'MODEL'
    if at is not None:
        doc['created_at'] = at

    if (row.step_type in (
            agy_proto.CortexStepType.USER_INPUT,
            agy_proto.CortexStepType.PLANNER_RESPONSE,
            agy_proto.CortexStepType.SYSTEM_MESSAGE,
    ) and row.step_payload is not None and len(row.step_payload) <= BODY_LIMIT):
        payload = row.decode_payload()
        if payload is not None:
            if metadata is None:
                metadata = payload.get('metadata')
                if metadata is not None:
                    s_int = metadata.get('source')
                    if s_int in agy_db.STEP_SOURCE_NAMES:
                        doc['source'] = agy_db.STEP_SOURCE_NAMES[s_int]
                    p_at = _format_timestamp(metadata.get('created_at'))
                    if p_at is not None:
                        doc['created_at'] = p_at
            if row.step_type == agy_proto.CortexStepType.USER_INPUT:
                text = _user_input_text(payload.get('user_input'))
                if text:
                    doc['content'] = text
            elif row.step_type == agy_proto.CortexStepType.PLANNER_RESPONSE:
                pr = payload.get('planner_response')
                if pr is not None:
                    text = pr.get('modified_response') or pr.get('response') or ''
                    if text:
                        doc['content'] = text
                    calls = pr.get('tool_calls') or ()
                    if calls:
                        doc['tool_calls'] = [{'name': tc.get('name') or ''} for tc in calls]
            elif row.step_type == agy_proto.CortexStepType.SYSTEM_MESSAGE:
                sys_msg = payload.get('system_message')
                text = _system_message_text(sys_msg)
                if text:
                    doc['content'] = text
                event_type = sys_msg.get('event_type') if sys_msg is not None else None
                if isinstance(event_type, str) and event_type:
                    doc['event_type'] = event_type
    return doc, call_id


def _build_view_from_entries(
    canonical: str,
    home: str,
    transcript_name: str,
    fmt: str,
    entries: list[_RowEntry],
    *,
    tip: str | None,
    size: int,
    fallback_mtime_ns: int,
    signature: tuple[int, int, int, int, int] | None = None,
    db_stamp: agy_db.SnapshotStamp | None = None,
    reason: str = '',
    base_history: tuple[int, ...] | None = None,
    history_version: int = 0,
    gap: str | None = None,
    position_aliases: tuple[tuple[str, int], ...] = (),
) -> AgyView:
    facts = tuple(entry.fact for entry in entries)
    history = tuple(range(len(facts))) if base_history is None else base_history
    if tip is not None:
        matches = [place for place, idx in enumerate(history) if facts[idx].ref == tip]
        if len(matches) == 1:
            cutoff = matches[0] + 1
            while (cutoff < len(history)
                   and facts[history[cutoff]].ref is None
                   and facts[history[cutoff]].label != 'compaction'):
                cutoff += 1
            history = history[:cutoff]
    context_from = max((place for place, idx in enumerate(history) if facts[idx].label == 'compaction'), default=0)
    latest_tip = next((facts[idx].ref for idx in reversed(history) if facts[idx].ref is not None), None)
    updated_at = next((facts[idx].at for idx in reversed(history) if facts[idx].at is not None), None)
    if updated_at is None:
        updated_at = next((fact.at for fact in reversed(facts) if fact.at is not None), None)
    if updated_at is None and fallback_mtime_ns:
        updated_at = datetime.fromtimestamp(fallback_mtime_ns / 1e9, tz=timezone.utc).isoformat()
    return AgyView(
        native_id=canonical,
        transcript_name=transcript_name,
        _entries=tuple(entries),
        _signature=signature,
        _db_stamp=db_stamp,
        source=TranscriptSource(
            state='supported',
            home=home,
            reason=reason,
            format=fmt,
            size=size,
            updated_at=updated_at,
            refs_reused=True,
            stable_rows=False,
        ),
        rows=facts,
        history=history,
        context_from=context_from,
        tip=latest_tip,
        gap=gap,
        history_version=history_version,
        position_aliases=position_aliases,
    )


def _needs_generic_overlay(jsonl_status: str, header: agy_db.StepHeader) -> bool:
    if (header.step_type != agy_proto.CortexStepType.GENERIC
            or header.status == agy_proto.CortexStepStatus.CLEARED):
        return False
    db_status = agy_db.STEP_STATUS_NAMES.get(header.status, '')
    if db_status in _NONTERMINAL_STATUSES:
        return False
    if jsonl_status in _NONTERMINAL_STATUSES or header.has_task_details:
        return True
    return db_status != jsonl_status


class _TurnTracker:
    """Shared turn-open and canceled-tool tracking for both JSONL and `.db` views."""

    def __init__(self) -> None:
        self.turn_open = False
        self.last_step_index: int | None = None
        self.last_was_tool_call = False
        self.last_was_canceled_tool = False

    def copy(self) -> '_TurnTracker':
        cloned = _TurnTracker()
        cloned.turn_open = self.turn_open
        cloned.last_step_index = self.last_step_index
        cloned.last_was_tool_call = self.last_was_tool_call
        cloned.last_was_canceled_tool = self.last_was_canceled_tool
        return cloned

    def classify(
        self,
        doc: dict,
        step_index: int | None,
        *,
        user_preview: str | None = None,
    ) -> tuple[str, str, str | None, str | None, bool, str, bool]:
        raw_type = doc.get('type')
        raw_source = doc.get('source')
        prev_open = self.turn_open
        closed_for_prev = (
            self.turn_open and (
                raw_type == 'SYSTEM_MESSAGE'
                or (raw_type == 'USER_INPUT' and raw_source == 'SYSTEM_SDK')
            ) and (self.last_was_canceled_tool or (
                self.last_was_tool_call
                and step_index is not None and self.last_step_index is not None
                and step_index > self.last_step_index + 1))
        )
        if closed_for_prev:
            self.turn_open = False
        kind, label, source, stop, ends_turn, preview, self.turn_open, pre_logged = _classify_row(
            doc, turn_open=self.turn_open,
        )
        if closed_for_prev and label == 'injected':
            self.turn_open = prev_open
        if user_preview is not None and kind == 'USER_INPUT' and label == 'prompt':
            preview = user_preview
        if step_index is not None:
            self.last_step_index = step_index
        tools = doc.get('tool_calls')
        self.last_was_tool_call = (kind == 'PLANNER_RESPONSE' and isinstance(tools, list) and len(tools) > 0)
        row_status = str(doc.get('status') or '').upper()
        if (kind == 'GENERIC' and row_status in ('CANCELED', 'CANCELLED', 'INTERRUPTED')
                or kind == 'PLANNER_RESPONSE' and row_status in ('ERROR', 'INVALID')):
            self.last_was_canceled_tool = True
        elif kind in ('PLANNER_RESPONSE', 'GENERIC') or label in ('prompt', 'command', 'compaction'):
            self.last_was_canceled_tool = False
        return kind, label, source, stop, ends_turn, preview, pre_logged


def _db_row_entry(row: agy_db.StepRow, position: str, tracker: _TurnTracker) -> _RowEntry:
    rev = agy_db.step_revision(row)
    chain_hex = position.split(':', 1)[1]
    doc, call_id = _db_row_classification_dict(row)
    step_index = row.idx
    created_at = doc.get('created_at')
    at = created_at if storage.moment(created_at) is not None else None
    kind, label, source, stop, ends_turn, preview, pre_logged = tracker.classify(doc, step_index)
    row_size = _db_step_row_size(row)
    fact = RowFact(
        position=position, ref=f'step-{step_index}', kind=kind, label=label,
        source=source, call_id=call_id if label == 'tool_result' else None,
        stop=stop, ends_turn=ends_turn, at=at, size=row_size, preview=preview,
    )
    return _RowEntry(
        fact=fact, offset=0, size=row_size, digest=rev.body_digest.hex(),
        chain=chain_hex, pre_logged=pre_logged, step_idx=step_index, db_revision=rev,
        from_db=True,
    )


def _db_parent_refs(parent_rows: tuple[agy_db.IndexedBlob, ...], canonical: str) -> tuple[tuple[str, int, bool], ...]:
    parents = []
    for row in parent_rows:
        if row.data is None:
            continue
        ref = agy_proto.CortexTrajectoryReference.parse(row.data)
        traj = ref.get('trajectory_id')
        if not traj:
            continue
        conv_id = ref.get('conversation_id')
        same_conv = not conv_id or conv_id == canonical
        is_rewind = same_conv and ref.get('reference_type', 0) in _REWIND_REFERENCE_TYPES
        parents.append((traj, ref.get('step_index', 0), is_rewind))
    return tuple(parents)


def _view_from_db(
    snapshot: agy_db.Database,
    home: str,
    canonical: str,
    *,
    tip: str | None,
    reader=None,
) -> AgyView:
    stamp = snapshot.stamp
    entries: list[_RowEntry] = []
    step_keys: list[tuple[int, int, str | None]] = []
    tracker = _TurnTracker()
    chain_hasher = agy_db.position_hasher(stamp.trajectory_id)

    for row in snapshot.steps(reader=reader):
        _deadline(reader)
        if len(entries) >= MAX_ROWS:
            raise Unreadable('Antigravity transcript exceeds the indexed row limit')
        step_at = agy_db.step_created_at(row)
        step_keys.append((row.idx, row.step_type, step_at))
        position = agy_db.step_position(chain_hasher, row.idx, row.step_type, step_at)
        entries.append(_db_row_entry(row, position, tracker))

    _check(reader)
    known_positions = {entry.fact.position for entry in entries}
    by_step = {entry.step_idx: idx for idx, entry in enumerate(entries) if entry.step_idx is not None}
    aliases: list[tuple[str, int]] = []
    for traj, through, _ in _db_parent_refs(tuple(snapshot.parent_references()), canonical):
        inherited = agy_db.database_positions(traj, step_keys, reader=reader, through=through)
        for step_idx, pos in inherited.items():
            entry_idx = by_step.get(step_idx)
            if entry_idx is not None and pos not in known_positions:
                aliases.append((pos, entry_idx))
                known_positions.add(pos)

    db_bytes = (stamp.db_signature[2] if stamp.db_signature else 0) + (
        stamp.wal_signature[2] if stamp.wal_signature else 0
    )
    mtime_ns = max(
        stamp.db_signature[3] if stamp.db_signature else 0,
        stamp.wal_signature[3] if stamp.wal_signature else 0,
    )
    first_idx = entries[0].step_idx if entries else None
    gap = f'step-{first_idx - 1}' if first_idx is not None and first_idx > 0 else None
    return _build_view_from_entries(
        canonical, home, 'db', _DB_FORMAT, entries,
        tip=tip, size=db_bytes, fallback_mtime_ns=mtime_ns, db_stamp=stamp,
        gap=gap, position_aliases=tuple(aliases),
    )


def _compact_jsonl_row(parsed: dict) -> tuple[
    int | None, str | None, str, str | None, str | None, bool, bool, str, dict | None, str | None,
]:
    """Extract only the small metadata fields needed to classify a JSONL line without holding large payloads."""
    raw_idx = parsed.get('step_index')
    step_index = raw_idx if type(raw_idx) is int and raw_idx >= 0 else None
    raw_type = parsed.get('type') if isinstance(parsed.get('type'), str) else None
    raw_status = str(parsed.get('status') or '').upper()
    raw_source = parsed.get('source') if isinstance(parsed.get('source'), str) else None
    created_at = parsed.get('created_at') if isinstance(parsed.get('created_at'), str) else None
    tools = parsed.get('tool_calls')
    has_tools = isinstance(tools, list) and len(tools) > 0
    text_present = any(
        isinstance(parsed.get(key), str) and parsed.get(key).strip()
        for key in ('content', 'response', 'text')
    )
    user_preview = _extract_user_preview(parsed) if raw_type == 'USER_INPUT' else ''
    sys_doc = {'type': 'SYSTEM_MESSAGE', 'content': parsed.get('content')} if raw_type == 'SYSTEM_MESSAGE' else None
    raw_cid = parsed.get('call_id')
    jsonl_call_id = raw_cid if isinstance(raw_cid, str) and raw_cid else None
    return (
        step_index, raw_type, raw_status, raw_source, created_at,
        has_tools, text_present, user_preview, sys_doc, jsonl_call_id,
    )


def _surviving_jsonl_indices(
    raw_records: list[tuple[int, int, str, tuple | None]],
    *,
    db_has_rewinds: bool = False,
    db_max_idx: int | None = None,
    db_headers: dict[int, agy_db.StepHeader] | None = None,
) -> tuple[tuple[int, ...], int]:
    """Return `(surviving_row_indices, history_version)` for an append-only Antigravity JSONL log.

    A line whose `step_index` already appears on the active branch starts a new branch and discards every earlier
    active line from that step number on (plus any step-less line after the first discarded entry). Out-of-order
    steps without a repeated `step_index` (such as parallel tools logging 301 then 300) are not a rewind. When the
    database records a rewind (`db_has_rewinds`), active lines past `db_max_idx` are also discarded, and so is a line
    whose step the database has with another type or creation time: the rewind replaced it, and the log is behind.
    """
    def replaced(row_idx: int, step_index: int) -> bool:
        header, compact = (db_headers or {}).get(step_index), raw_records[row_idx][3]
        if header is None:
            return False
        logged, stored = storage.moment(compact[4]), storage.moment(header.created_at)
        return (compact[1] != agy_db.STEP_TYPE_NAMES.get(header.step_type)
                or logged is not None and stored is not None and int(logged.timestamp()) != int(stored.timestamp()))

    active: list[tuple[int, int | None]] = []
    seen_steps: set[int] = set()
    lowest: int | None = None
    rewinds = 0
    for row_idx, (_, _, _, compact) in enumerate(raw_records):
        step_index = compact[0] if compact is not None else None
        # Below the log's first step: a rewind into steps it never had.
        if step_index is not None and (step_index in seen_steps or lowest is not None and step_index < lowest):
            rewinds += 1
            cut = next(pos for pos, (_, si) in enumerate(active) if si is not None and si >= step_index)
            kept: list[tuple[int, int | None]] = []
            seen_steps.clear()
            for pos, item in enumerate(active):
                _, si = item
                if si is not None:
                    if si < step_index:
                        kept.append(item)
                        seen_steps.add(si)
                elif pos < cut:
                    kept.append(item)
            active = kept
        if step_index is not None:
            seen_steps.add(step_index)
            lowest = step_index if lowest is None else min(lowest, step_index)
        active.append((row_idx, step_index))

    db_trimmed = False
    if db_has_rewinds:
        if db_max_idx is None:
            if active:
                active = []
                db_trimmed = True
        else:
            stale = {row_idx for row_idx, si in active if si is not None and (si > db_max_idx or replaced(row_idx, si))}
            first_past = next((pos for pos, (row_idx, _) in enumerate(active) if row_idx in stale), None)
            if first_past is not None:
                db_trimmed = True
                active = [
                    item for pos, item in enumerate(active)
                    if (item[1] is not None and item[0] not in stale) or (item[1] is None and pos < first_past)
                ]
    return tuple(row_idx for row_idx, _ in active), rewinds + (1 if db_trimmed else 0)


def _view_from_jsonl(
    name: str,
    handle,
    info: os.stat_result,
    home: str,
    canonical: str,
    *,
    tip: str | None,
    enrich_from_db: bool,
    reader=None,
) -> AgyView:
    raw_records: list[tuple[int, int, str, tuple | None]] = []
    offset = 0
    before_sig = _signature(info)
    with handle:
        while True:
            _deadline(reader)
            raw = handle.readline(BODY_LIMIT + 1)
            if not raw:
                break
            if len(raw_records) >= MAX_ROWS:
                raise Unreadable('Antigravity transcript exceeds the indexed row limit')
            oversized = False
            if len(raw) > BODY_LIMIT and not raw.endswith(b'\n'):
                oversized = True
                hasher = hashlib.sha256(raw)
                size = len(raw)
                while True:
                    _deadline(reader)
                    chunk = handle.readline(BODY_LIMIT)
                    if not chunk:
                        raw = b''
                        break
                    hasher.update(chunk)
                    size += len(chunk)
                    if chunk.endswith(b'\n'):
                        break
                if not raw:
                    break
                digest = hasher.hexdigest()
            else:
                if not raw.endswith(b'\n'):
                    break
                size = len(raw)
                digest = hashlib.sha256(raw).hexdigest()

            compact = None
            if not oversized and size <= BODY_LIMIT:
                try:
                    value = json.loads(raw.decode('utf-8'))
                    if isinstance(value, dict):
                        compact = _compact_jsonl_row(value)
                except (UnicodeDecodeError, ValueError, RecursionError):
                    compact = None
            raw_records.append((offset, size, digest, compact))
            offset += size
        after_sig = _signature(os.fstat(handle.fileno()))
        if not _same_prefix(before_sig, after_sig):
            raise Unreadable('Antigravity transcript changed while reading')

    db_headers: dict[int, agy_db.StepHeader] = {}
    db_positions: dict[int, str] = {}
    parent_positions: list[dict[int, str]] = []
    prefix_steps: list[agy_db.StepRow] = []
    suffix_steps: list[agy_db.StepRow] = []
    overlay_revs: dict[int, agy_db.StepRevision] = {}
    db_stamp: agy_db.SnapshotStamp | None = None
    db_reason = ''
    surviving_indices: tuple[int, ...] = ()
    history_version = 0
    first_logged: int | None = None
    if enrich_from_db:
        try:
            with agy_db.open_database(home, canonical, reader=reader) as snapshot:
                parent_rows = tuple(snapshot.parent_references()) if snapshot is not None else ()
                db_has_rewinds = bool(parent_rows)
                parents = _db_parent_refs(parent_rows, canonical) if parent_rows else ()
                db_max_idx = snapshot.stamp.max_idx if db_has_rewinds and snapshot is not None else None
                all_headers = (tuple(snapshot.step_headers(reader=reader))
                               if snapshot is not None and 0 < snapshot.stamp.step_count <= MAX_ROWS else ())
                surviving_indices, history_version = _surviving_jsonl_indices(
                    raw_records, db_has_rewinds=db_has_rewinds, db_max_idx=db_max_idx,
                    db_headers={h.idx: h for h in all_headers} if db_has_rewinds else None,
                )
                first_logged = next(
                    (raw_records[i][3][0] for i in surviving_indices
                     if raw_records[i][3] is not None and raw_records[i][3][0] is not None),
                    None,
                )
                if snapshot is not None and snapshot.stamp.step_count > 0:
                    if snapshot.stamp.step_count > MAX_ROWS:
                        raise Unreadable('Antigravity transcript exceeds the indexed row limit')
                    db_stamp = snapshot.stamp
                    db_headers = {h.idx: h for h in all_headers}
                    step_keys = tuple((h.idx, h.step_type, h.created_at) for h in all_headers)
                    db_positions = agy_db.database_positions(snapshot.stamp.trajectory_id, step_keys, reader=reader)
                    for traj, through, _ in parents:
                        parent_positions.append(
                            agy_db.database_positions(traj, step_keys, reader=reader, through=through)
                        )
                    need_prefix = (first_logged is not None and first_logged > 0) or not surviving_indices
                    if need_prefix:
                        if first_logged is not None:
                            prefix_steps = [
                                row for row in snapshot.steps(start_idx=0, limit=first_logged, reader=reader)
                                if row.idx < first_logged
                            ]
                        else:
                            # The steps taken since the earliest rewind may have replaced the discarded lines, so they come after them.
                            cut = min((through for _, through, is_rewind in parents if is_rewind), default=-1)
                            for row in snapshot.steps(reader=reader):
                                (prefix_steps if row.idx <= cut or not raw_records else suffix_steps).append(row)
                        if len(prefix_steps) + len(suffix_steps) + len(raw_records) > MAX_ROWS:
                            raise Unreadable('Antigravity transcript exceeds the indexed row limit')
                    overlay_indices: set[int] = set()
                    for idx in surviving_indices:
                        compact = raw_records[idx][3]
                        if compact is not None and compact[1] == 'GENERIC' and compact[0] is not None:
                            hdr = db_headers.get(compact[0])
                            if hdr is not None and _needs_generic_overlay(compact[2], hdr):
                                overlay_indices.add(compact[0])
                    if overlay_indices:
                        overlay_revs = snapshot.step_revisions(overlay_indices, reader=reader)
        except (agy_db.UnsupportedSchema, agy_db.SnapshotTooLarge, agy_proto.InvalidProto) as error:
            db_headers = {}
            db_positions = {}
            parent_positions = []
            prefix_steps = []
            suffix_steps = []
            overlay_revs = {}
            db_stamp = None
            db_reason = str(error)
            surviving_indices, history_version = _surviving_jsonl_indices(raw_records)
            first_logged = next(
                (raw_records[i][3][0] for i in surviving_indices
                 if raw_records[i][3] is not None and raw_records[i][3][0] is not None),
                None,
            )
    else:
        surviving_indices, history_version = _surviving_jsonl_indices(raw_records)
        first_logged = next(
            (raw_records[i][3][0] for i in surviving_indices
             if raw_records[i][3] is not None and raw_records[i][3][0] is not None),
            None,
        )

    surviving_set = frozenset(surviving_indices)
    entries: list[_RowEntry] = []
    tracker = _TurnTracker()
    for row in prefix_steps:
        _deadline(reader)
        entries.append(_db_row_entry(row, db_positions[row.idx], tracker))
    prefix_count = len(entries)
    abandoned_tracker = tracker.copy()
    chain = ''
    for row_idx, (row_offset, size, digest, compact) in enumerate(raw_records):
        _deadline(reader)
        in_history = row_idx in surviving_set
        if compact is None:
            chain = hashlib.sha256(f'{chain}:{digest}'.encode('ascii')).hexdigest()
            position = f'{row_offset + size}:{chain}'
            fact = RowFact(
                position=position, ref=None, kind='unreadable', label='meta',
                size=size, at=None, preview='',
            )
            entries.append(_RowEntry(
                fact=fact, offset=row_offset, size=size, digest=digest, chain=chain, pre_logged=False,
            ))
            continue

        (
            step_index, raw_type, raw_status, raw_source, created_at,
            has_tools, text_present, user_preview, sys_doc, jsonl_call_id,
        ) = compact
        hdr = (
            db_headers.get(step_index)
            if (in_history and raw_type == 'GENERIC' and step_index is not None)
            else None
        )
        overlay_generic = (
            hdr is not None and step_index is not None
            and step_index in overlay_revs and _needs_generic_overlay(raw_status, hdr)
        )
        db_rev = overlay_revs[step_index] if overlay_generic else None
        chain = hashlib.sha256(f'{chain}:{digest}'.encode('ascii')).hexdigest()
        position = f'{row_offset + size}:{chain}'

        ref = f'step-{step_index}' if (in_history and step_index is not None) else None
        at = created_at if storage.moment(created_at) is not None else None
        effective_status = (
            agy_db.STEP_STATUS_NAMES.get(hdr.status, raw_status)
            if (overlay_generic and hdr is not None)
            else raw_status
        )
        classify_doc = sys_doc if sys_doc is not None else {
            'type': raw_type,
            'source': raw_source,
            'status': effective_status,
            'tool_calls': [{}] if has_tools else [],
            'content': 'x' if (raw_type == 'PLANNER_RESPONSE' and text_present) else '',
        }
        if in_history:
            kind, label, source, stop, ends_turn, preview, pre_logged = tracker.classify(
                classify_doc, step_index, user_preview=user_preview,
            )
            abandoned_tracker = tracker.copy()
        else:
            kind, label, source, stop, ends_turn, preview, pre_logged = abandoned_tracker.classify(
                classify_doc, step_index, user_preview=user_preview,
            )

        call_id = None
        if kind == 'GENERIC' and label == 'tool_result':
            if hdr is not None and hdr.step_type == agy_proto.CortexStepType.GENERIC and hdr.call_id:
                call_id = hdr.call_id
            elif jsonl_call_id:
                call_id = jsonl_call_id

        fact = RowFact(
            position=position, ref=ref, kind=kind, label=label,
            source=source, call_id=call_id, stop=stop, ends_turn=ends_turn,
            at=at, size=size, preview=preview,
        )
        entries.append(_RowEntry(
            fact=fact, offset=row_offset, size=size, digest=digest, chain=chain,
            pre_logged=pre_logged, step_idx=step_index, db_revision=db_rev,
            overlay_generic=overlay_generic,
        ))

    _check(reader)
    suffix_start = len(entries)
    for row in suffix_steps:
        _deadline(reader)
        entries.append(_db_row_entry(row, db_positions[row.idx], tracker))
    surviving_history = (tuple(range(prefix_count)) + tuple(prefix_count + i for i in surviving_indices)
                         + tuple(range(suffix_start, len(entries))))
    first_present = entries[0].step_idx if prefix_count else suffix_steps[0].idx if suffix_steps else first_logged
    gap = f'step-{first_present - 1}' if first_present is not None and first_present > 0 else None

    aliases: list[tuple[str, int]] = []
    if db_positions:
        known_positions = {entry.fact.position for entry in entries}
        surviving_by_step: dict[int, int] = {}
        for entry_idx in surviving_history:
            entry = entries[entry_idx]
            si = entry.step_idx
            if si is None:
                continue
            if entry.from_db:
                surviving_by_step[si] = entry_idx
                continue
            hdr = db_headers.get(si)
            db_pos = db_positions.get(si)
            if hdr is not None and db_pos is not None and agy_db.STEP_TYPE_NAMES.get(hdr.step_type) == entry.fact.kind:
                surviving_by_step[si] = entry_idx
                if db_pos not in known_positions:
                    aliases.append((db_pos, entry_idx))
                    known_positions.add(db_pos)
        for inherited in parent_positions:
            for si, pos in inherited.items():
                entry_idx = surviving_by_step.get(si)
                if entry_idx is not None and pos not in known_positions:
                    aliases.append((pos, entry_idx))
                    known_positions.add(pos)

    total_size = offset + sum(entry.size for entry in entries if entry.from_db)
    return _build_view_from_entries(
        canonical, home, name, 'agy-jsonl', entries,
        tip=tip, size=total_size, fallback_mtime_ns=info.st_mtime_ns,
        signature=before_sig, db_stamp=db_stamp, reason=db_reason,
        base_history=surviving_history, history_version=history_version,
        gap=gap, position_aliases=tuple(aliases),
    )


def view(session, *, tip: str | None = None, reader=None) -> AgyView:
    """Build a metadata-only TranscriptView for `session`'s recorded Antigravity conversation."""
    _check(reader)
    if not session.native_id:
        return _empty('unavailable', 'No Antigravity conversation ID recorded')
    try:
        canonical = normalize_session_id(session.native_id)
    except ValueError:
        return _empty('error', 'Invalid Antigravity conversation ID')
    home = reading_home(session)
    if home is None:
        return _empty('unavailable', NO_STORAGE, native_id=canonical)

    try:
        name, handle, info = _open_transcript_file(home, canonical, preferred_name='transcript_full.jsonl')
        if handle is not None and info is not None and name is not None:
            return _view_from_jsonl(name, handle, info, home, canonical, tip=tip, enrich_from_db=True, reader=reader)

        empty_db_view: AgyView | None = None
        with agy_db.open_database(home, canonical, reader=reader) as snapshot:
            if snapshot is not None:
                if snapshot.stamp.step_count > 0:
                    return _view_from_db(snapshot, home, canonical, tip=tip, reader=reader)
                empty_db_view = _view_from_db(snapshot, home, canonical, tip=tip, reader=reader)

        name, handle, info = _open_transcript_file(home, canonical, preferred_name='transcript.jsonl')
        if handle is not None and info is not None and name is not None:
            return _view_from_jsonl(name, handle, info, home, canonical, tip=tip, enrich_from_db=False, reader=reader)
        if empty_db_view is not None:
            return empty_db_view
    except (Unreadable, agy_db.Unreadable, agy_proto.InvalidProto) as error:
        return _empty('error', str(error), home=home, native_id=canonical)
    except OSError as error:
        return _empty('error', f"Antigravity transcript can't be read ({error})", home=home, native_id=canonical)

    return _empty(
        'unavailable',
        'Antigravity has not written a transcript for this conversation yet',
        home=home, native_id=canonical, retry=True,
    )


def _hash_span(handle, offset: int, size: int, reader=None) -> str:
    """Hash `size` bytes starting at `offset` in bounded chunks; raise TranscriptRowsChanged on short read."""
    handle.seek(offset)
    hasher = hashlib.sha256()
    remaining = size
    while remaining:
        _deadline(reader)
        chunk = handle.read(min(65536, remaining))
        if not chunk:
            raise TranscriptRowsChanged()
        hasher.update(chunk)
        remaining -= len(chunk)
    return hasher.hexdigest()


def _prove_prefix(handle, entries: tuple[_RowEntry, ...], last_index: int, reader=None) -> None:
    """Re-verify exact line hashes from byte 0 through `last_index` on the open descriptor."""
    handle.seek(0)
    for idx in range(last_index + 1):
        entry = entries[idx]
        if entry.from_db:
            continue
        hasher = hashlib.sha256()
        remaining = entry.size
        while remaining:
            _deadline(reader)
            chunk = handle.read(min(65536, remaining))
            if not chunk:
                raise TranscriptRowsChanged()
            hasher.update(chunk)
            remaining -= len(chunk)
        if hasher.hexdigest() != entry.digest:
            raise TranscriptRowsChanged()


def _fits_cap(doc: dict, cap: int) -> bool:
    return len(json.dumps(doc, ensure_ascii=False).encode('utf-8')) <= cap


def _overlay_generic_body(parsed: dict, row: agy_db.StepRow, cap: int) -> dict | None:
    summary = agy_db.generic_step_summary(row)
    if summary is None:
        return parsed if _fits_cap(parsed, cap) else None
    merged = dict(parsed)
    db_status = agy_db.STEP_STATUS_NAMES.get(summary.status)
    if db_status:
        merged['status'] = db_status
    if summary.call_id:
        merged['call_id'] = summary.call_id
    if summary.tool_name and not merged.get('tool_name'):
        merged['tool_name'] = summary.tool_name
    if summary.result_text:
        merged['content'] = summary.result_text
    if summary.error_text is not None:
        merged['error'] = summary.error_text
    if summary.full_output_uri is not None:
        merged['full_output_uri'] = summary.full_output_uri
    return merged if _fits_cap(merged, cap) else None


def _bodies_from_db(
    home: str,
    selected_view: AgyView,
    indexes,
    *,
    cap: int,
    reader=None,
) -> list[dict | None]:
    entries = selected_view._entries
    if selected_view._db_stamp is None:
        raise TranscriptRowsChanged()
    last = max(indexes)
    last_step_idx = entries[last].step_idx
    if last_step_idx is None:
        raise TranscriptRowsChanged()
    wanted_steps = {entries[number].step_idx for number in indexes}
    if None in wanted_steps:
        raise TranscriptRowsChanged()
    wanted_int = {idx for idx in wanted_steps if idx is not None}

    try:
        with agy_db.open_database(home, selected_view.native_id, reader=reader) as snapshot:
            if snapshot is None:
                raise TranscriptRowsChanged()
            stamp = snapshot.stamp
            if stamp.trajectory_id != selected_view._db_stamp.trajectory_id:
                raise TranscriptRowsChanged()
            fetched: dict[int, agy_db.StepRow] = {}
            if stamp == selected_view._db_stamp:
                fetched = snapshot.steps_by_index(wanted_int, reader=reader)
                for number in indexes:
                    entry = entries[number]
                    row = fetched.get(entry.step_idx)
                    if row is None or agy_db.step_revision(row) != entry.db_revision:
                        raise TranscriptRowsChanged()
            else:
                expected = [entry for entry in entries[:last + 1] if entry.from_db]
                seen = 0
                for row in snapshot.steps(reader=reader):
                    _deadline(reader)
                    if row.idx > last_step_idx:
                        break
                    if seen >= len(expected):
                        raise TranscriptRowsChanged()
                    entry = expected[seen]
                    if row.idx != entry.step_idx or agy_db.step_revision(row) != entry.db_revision:
                        raise TranscriptRowsChanged()
                    if row.idx in wanted_int:
                        fetched[row.idx] = row
                    seen += 1
                if seen != len(expected):
                    raise TranscriptRowsChanged()

            out: list[dict | None] = []
            for number in indexes:
                _check(reader)
                entry = entries[number]
                row = fetched.get(entry.step_idx)
                if row is None:
                    raise TranscriptRowsChanged()
                if row.step_payload is not None and len(row.step_payload) > cap:
                    out.append(None)
                    continue
                projected = _db_step_to_dict(row)
                out.append(projected if _fits_cap(projected, cap) else None)
            return out
    except (Unreadable, agy_db.Unreadable, agy_proto.InvalidProto, OSError):
        raise TranscriptRowsChanged() from None


def bodies(session, selected_view: TranscriptView, indexes, *, max_bytes: int, reader=None) -> list[dict | None]:
    """Read verified JSON row bodies for `indexes`, raising TranscriptRowsChanged if the prefix changed."""
    _check(reader)
    if not indexes:
        return []
    if not isinstance(selected_view, AgyView) or not selected_view.transcript_name or not selected_view._entries:
        raise TranscriptRowsChanged()
    home = reading_home(session)
    if home is None or home != selected_view.source.home:
        raise TranscriptRowsChanged()
    entries = selected_view._entries
    for number in indexes:
        if number < 0 or number >= len(entries) or entries[number].fact.position != selected_view.rows[number].position:
            raise TranscriptRowsChanged()
    cap = min(max_bytes, BODY_LIMIT)
    if selected_view.transcript_name == 'db':
        return _bodies_from_db(home, selected_view, indexes, cap=cap, reader=reader)

    db_slots = [pos for pos, number in enumerate(indexes) if entries[number].from_db]
    jsonl_slots = [pos for pos, number in enumerate(indexes) if not entries[number].from_db]
    if db_slots and not jsonl_slots:
        return _bodies_from_db(home, selected_view, indexes, cap=cap, reader=reader)
    db_out = (
        _bodies_from_db(home, selected_view, [indexes[pos] for pos in db_slots], cap=cap, reader=reader)
        if db_slots else []
    )
    jsonl_indexes = [indexes[pos] for pos in jsonl_slots]
    last = max(jsonl_indexes)
    try:
        _, handle, info = _open_transcript_file(home, selected_view.native_id, preferred_name=selected_view.transcript_name)
    except Unreadable:
        raise TranscriptRowsChanged() from None
    if handle is None or info is None:
        raise TranscriptRowsChanged()
    try:
        with handle:
            stamp = _signature(os.fstat(handle.fileno()))
            if selected_view._signature is None or not _same_prefix(selected_view._signature, stamp):
                raise TranscriptRowsChanged()
            if stamp != selected_view._signature:
                _prove_prefix(handle, entries, last, reader)
            jsonl_out: list[dict | None] = []
            for number in jsonl_indexes:
                _check(reader)
                entry = entries[number]
                if entry.fact.kind == 'unreadable' or entry.size > cap:
                    if _hash_span(handle, entry.offset, entry.size, reader) != entry.digest:
                        raise TranscriptRowsChanged()
                    jsonl_out.append(None)
                    continue
                handle.seek(entry.offset)
                raw = handle.read(entry.size)
                if len(raw) != entry.size or hashlib.sha256(raw).hexdigest() != entry.digest:
                    raise TranscriptRowsChanged()
                try:
                    parsed = json.loads(raw.decode('utf-8'))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    parsed = None
                if isinstance(parsed, dict):
                    if not entry.overlay_generic and entry.fact.call_id and 'call_id' not in parsed:
                        parsed['call_id'] = entry.fact.call_id
                        if not _fits_cap(parsed, cap):
                            parsed = None
                    jsonl_out.append(parsed)
                else:
                    jsonl_out.append(None)
            after = _signature(os.fstat(handle.fileno()))
            if after != stamp:
                _prove_prefix(handle, entries, last, reader)
                if not _same_prefix(stamp, _signature(os.fstat(handle.fileno()))):
                    raise TranscriptRowsChanged()
    except OSError:
        raise TranscriptRowsChanged() from None

    prefix_overlaid = [entry for entry in entries[:last + 1] if not entry.from_db and entry.overlay_generic]
    if prefix_overlaid:
        if selected_view._db_stamp is None:
            raise TranscriptRowsChanged()
        overlay_steps = {entry.step_idx for entry in prefix_overlaid if entry.step_idx is not None}
        try:
            with agy_db.open_database(home, selected_view.native_id, reader=reader) as snapshot:
                if snapshot is None or snapshot.stamp.trajectory_id != selected_view._db_stamp.trajectory_id:
                    raise TranscriptRowsChanged()
                db_rows = snapshot.steps_by_index(overlay_steps, reader=reader)
                for entry in prefix_overlaid:
                    row = db_rows.get(entry.step_idx)
                    if row is None or agy_db.step_revision(row) != entry.db_revision:
                        raise TranscriptRowsChanged()
                for pos, number in enumerate(jsonl_indexes):
                    entry = entries[number]
                    if not entry.overlay_generic or jsonl_out[pos] is None:
                        continue
                    row = db_rows.get(entry.step_idx)
                    if row is None:
                        raise TranscriptRowsChanged()
                    jsonl_out[pos] = _overlay_generic_body(jsonl_out[pos], row, cap)
        except (Unreadable, agy_db.Unreadable, agy_proto.InvalidProto, OSError):
            raise TranscriptRowsChanged() from None

    if not db_slots:
        return jsonl_out
    combined: list[dict | None] = [None] * len(indexes)
    for pos, body in zip(db_slots, db_out):
        combined[pos] = body
    for pos, body in zip(jsonl_slots, jsonl_out):
        combined[pos] = body
    return combined


def readable(session, *, reader=None) -> bool | None:
    """True when `session`'s transcript is readable, False when cleanly absent, None when unreadable/unknown."""
    _check(reader)
    home = reading_home(session)
    if not home or not session.native_id:
        return None
    try:
        canonical = normalize_session_id(session.native_id)
    except ValueError:
        return None
    try:
        _, handle, _ = _open_transcript_file(home, canonical, preferred_name='transcript_full.jsonl')
        if handle is not None:
            handle.close()
            try:
                with agy_db.open_database(home, canonical, reader=reader):
                    pass
            except (agy_db.UnsupportedSchema, agy_db.SnapshotTooLarge):
                pass
            return True
        has_empty_db = False
        with agy_db.open_database(home, canonical, reader=reader) as snapshot:
            if snapshot is not None:
                if snapshot.stamp.step_count > 0:
                    return True
                has_empty_db = True
        _, handle, _ = _open_transcript_file(home, canonical, preferred_name='transcript.jsonl')
    except (Unreadable, agy_db.Unreadable):
        return None
    if handle is None:
        return has_empty_db
    handle.close()
    return True


def _step_number(ref: str | None) -> int | None:
    if not isinstance(ref, str) or not ref.startswith('step-'):
        return None
    suffix = ref[5:]
    return int(suffix) if suffix.isdecimal() else None


def _parse_pre_key(key: str | None) -> tuple[str, int] | None:
    if not isinstance(key, str) or not key.startswith(('init:', 'post:')):
        return None
    parts = key.split(':')
    if len(parts) < 2 or not parts[1].isdecimal():
        return None
    steps = int(parts[1])
    return (parts[0], steps) if steps >= 1 else None


def _parse_injected_key(key: str | None) -> tuple[int, int] | None:
    """`inj:{initialNumSteps}:{seq}:{index}` names the index-th message hook replies injected from that step.

    `index` counts the messages of every `PreInvocation` reply at that step in the open turn, in order (agy can repeat
    one, as when it attaches a server-restart notice), so it is the index-th hook-injected row from there.
    """
    if not isinstance(key, str) or not key.startswith('inj:'):
        return None
    parts = key.split(':')
    if len(parts) != 4 or not all(part.isdecimal() for part in parts[1:]):
        return None
    steps, index = int(parts[1]), int(parts[3])
    return (steps, index) if steps >= 1 else None


def project_turn_event(session, selected_view: TranscriptView, transition, *, reader=None) -> TurnProjection:
    """Project one native turn transition onto exact row positions inside `selected_view`."""
    _check(reader)
    home = reading_home(session)
    if (not isinstance(selected_view, AgyView) or selected_view.source.state != 'supported'
            or not session.native_id or home is None or selected_view.source.home != home):
        return TurnProjection()
    try:
        canonical = normalize_session_id(session.native_id)
    except ValueError:
        return TurnProjection()
    if selected_view.native_id != canonical:
        return TurnProjection()
    hist = selected_view.history
    rows = tuple(selected_view.rows[idx] for idx in hist)
    entries = tuple(selected_view._entries[idx] for idx in hist)
    by_ref: dict[str, int | None] = {}
    by_pos: dict[str, int] = {}
    max_step = -1
    for idx, row in enumerate(rows):
        by_pos[row.position] = idx
        if row.ref is not None:
            by_ref[row.ref] = idx if row.ref not in by_ref else None
            step_no = _step_number(row.ref)
            if step_no is not None and step_no > max_step:
                max_step = step_no

    def resolve_index(key: str | None) -> int | None:
        if not isinstance(key, str) or not key:
            return None
        if key in by_ref:
            return by_ref[key]
        if key in by_pos:
            return by_pos[key]
        return None

    def _is_pre_logged(idx: int) -> bool:
        return idx < len(entries) and entries[idx].pre_logged

    def resolve_turn_anchor(key: str | None) -> int | None:
        pre = _parse_pre_key(key)
        if pre is not None:
            mode, init_steps = pre
            if mode == 'init':
                # USER_INPUT and Stop-hook prompts (plus any trailing restart notice) are appended before
                # PreInvocation, so step-{init_steps - 1} is that pre-logged prompt or an injected/meta notice
                # immediately following it. Never walk back from a response/tool_result or a post-logged prompt.
                prev_idx = resolve_index(f'step-{init_steps - 1}')
                if prev_idx is not None:
                    if rows[prev_idx].label in ('prompt', 'command') and _is_pre_logged(prev_idx):
                        return prev_idx
                    if rows[prev_idx].label in ('injected', 'meta'):
                        cursor = prev_idx - 1
                        while cursor >= 0 and rows[cursor].label in ('injected', 'meta'):
                            cursor -= 1
                        if cursor >= 0 and rows[cursor].label in ('prompt', 'command') and _is_pre_logged(cursor):
                            return cursor
            # agentapi messages, background task notifications and PreInvocation-injected user messages are
            # appended after PreInvocation from step-{init_steps}; an mv2 wake ping there is skipped as injected.
            next_idx = resolve_index(f'step-{init_steps}')
            while next_idx is not None and next_idx < len(rows) and rows[next_idx].label in ('injected', 'meta'):
                next_idx += 1
            if next_idx is not None and next_idx < len(rows) and rows[next_idx].label in ('prompt', 'command'):
                return next_idx
            return None

        idx = resolve_index(key)
        if idx is None:
            # Handle a step index whose own row was not logged (only once the transcript has reached that step).
            step_no = _step_number(key)
            if step_no is None or max_step < step_no:
                return None
            for candidate in range(len(rows) - 1, -1, -1):
                c_step = _step_number(rows[candidate].ref)
                if c_step is not None and c_step <= step_no:
                    idx = candidate
                    break
            if idx is None:
                return None
        if rows[idx].label in ('prompt', 'command'):
            return idx
        # Walk back ONLY from housekeeping/meta rows attached right after the turn's prompt (never from a response).
        if rows[idx].label in ('injected', 'meta'):
            cursor = idx - 1
            while cursor >= 0 and rows[cursor].label in ('injected', 'meta'):
                cursor -= 1
            if cursor >= 0 and rows[cursor].label in ('prompt', 'command'):
                return cursor
        return None

    turn_key = getattr(transition, 'turn', None)
    ref_key = getattr(transition, 'ref', None)
    turn_idx = resolve_turn_anchor(turn_key)
    turn_pos = rows[turn_idx].position if turn_idx is not None else None

    if isinstance(transition, TurnEnded) and isinstance(ref_key, str) and ref_key.startswith('end:'):
        if turn_idx is None:
            return TurnProjection()
        last_idx = turn_idx
        next_boundary = False
        for idx in range(turn_idx + 1, len(rows)):
            if rows[idx].label in ('prompt', 'command', 'compaction'):
                next_boundary = True
                break
            last_idx = idx
        if transition.state == 'finished':
            has_end = next_boundary or any(rows[i].ends_turn for i in range(turn_idx, last_idx + 1))
            if not has_end:
                return TurnProjection(turn_position=turn_pos, row_position=None)
        return TurnProjection(turn_position=turn_pos, row_position=rows[last_idx].position)

    injected = _parse_injected_key(ref_key)
    if injected is not None:
        # The injected rows are appended in order from step-{initialNumSteps}, before that invocation's response;
        # count only hook-injected input, and stop at the response so a row agy never wrote names no later one.
        steps, index = injected
        seen = -1
        row_idx = None
        for idx, row in enumerate(rows):
            step_no = _step_number(row.ref)
            if step_no is None or step_no < steps:
                continue
            if row.label not in ('prompt', 'mid_turn', 'injected', 'meta'):
                break
            if row.kind == 'USER_INPUT' and row.source == 'plugin':
                seen += 1
                if seen == index:
                    row_idx = idx
                    break
    else:
        row_idx = resolve_index(ref_key)
    if (isinstance(transition, TurnStarted) and turn_idx is not None
            and ref_key == turn_key and (row_idx is None or rows[row_idx].label in ('injected', 'meta'))):
        # When PreInvocation's initialNumSteps landed on a post-prompt housekeeping notice, anchor start at the prompt.
        row_idx = turn_idx
    row_pos = rows[row_idx].position if row_idx is not None else None
    return TurnProjection(turn_position=turn_pos, row_position=row_pos)
