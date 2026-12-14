"""Read Antigravity trajectory databases as normalized transcripts."""
from __future__ import annotations

import base64
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import cached_property
import json
import math
import mimetypes
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from ...normalized_transcript import core as nt, tools as tools
from ...normalized_transcript.codec import transcript_to_data, turn_to_data
from ...session_ids import normalize_session_id
from ..types import TranscriptReader
from . import db, models, norm_formats as fmt, proto, storage

Status = proto.CortexStepStatus
StepType = proto.CortexStepType
Source = proto.CortexStepSource
_ACTIVE = {Status.PENDING, Status.RUNNING, Status.GENERATING, Status.WAITING, Status.QUEUED}
_ERRORS = {Status.ERROR, Status.INVALID}
_HIDDEN_OUTPUT = _ERRORS | {Status.CANCELED}
_MAX_MEDIA_BYTES = 32 << 20
_MAX_PAGE_MEDIA_BYTES = 128 << 20
_FORMAT = 'agy-db-v1'
_CURSOR_PREFIX = 'agy-turn-'
_MESSAGE_PRIORITIES = {
    0: 'MESSAGE_PRIORITY_UNSPECIFIED', 1: fmt.PRIORITY_LOW,
    2: 'MESSAGE_PRIORITY_NORMAL', 3: fmt.PRIORITY_HIGH,
}
_PROVIDERS = {
    1: 'internal', 3: 'google_vertex', 24: 'google_gemini', 26: 'anthropic_vertex',
    30: 'google_evergreen', 31: 'openai_vertex', 32: 'openai_responses_vertex',
}
_STOPS = {
    1: 'incomplete', 2: 'stop_pattern', 3: 'max_tokens', 4: 'min_log_prob', 5: 'max_newlines',
    6: 'exit_scope', 7: 'nonfinite_logit_or_prob', 8: 'first_non_whitespace_line', 9: 'partial',
    10: 'function_call', 11: 'content_filter', 12: 'non_insertion', 13: 'error', 14: 'improper_format',
    15: 'other', 16: 'client_canceled', 17: 'client_tool_parse_error', 18: 'client_stream_error',
    19: 'client_looping', 20: 'client_invalid_message_order',
}
_LEGACY_NAMES = {
    StepType.FINISH: 'finish', StepType.GREP_SEARCH: 'grep_search', StepType.FIND: 'find_by_name',
    StepType.LIST_DIRECTORY: 'list_dir', StepType.RUN_COMMAND: 'run_command',
    StepType.READ_URL_CONTENT: 'read_url_content', StepType.WAIT: 'wait',
    StepType.SEARCH_WEB: 'search_web', StepType.MCP_TOOL: 'call_mcp_tool',
    StepType.LIST_RESOURCES: 'list_resources', StepType.READ_RESOURCE: 'read_resource',
}


@dataclass(frozen=True)
class ReadPage:
    transcript: nt.NormalizedTranscript
    next_cursor: str | None
    prev_cursor: str | None
    complete: bool
    last_step_index: int | None


def read_normalized_db(
    db_path: Path, *, home: Path | None = None, native_id: str | None = None,
    generation: str | None = None, start_turn: int = 0, limit_turns: int | None = None,
    max_bytes: int | None = None, include_media: bool = True, cursor: str | None = None,
    mcp_servers: tuple[str, ...] = (), cwd: str | None = None, account: str | None = None,
) -> ReadPage:
    """Read one conversation without opening live files in SQLite.

    Paging uses zero-based turn offsets. A byte limit counts the compact JSON
    envelope. If the envelope or the first requested whole turn cannot fit,
    raise ValueError with the required size. Retry the same cursor with a
    larger budget. If media makes a turn too large, disabling it also omits
    unfiltered native protobuf copies. A zero turn limit returns only the
    envelope and no next cursor.
    """
    path = Path(db_path).absolute()
    root = Path(home).absolute() if home is not None else path.parent.parent
    identity = normalize_session_id(native_id if native_id is not None else path.stem)
    if path != root / 'conversations' / f'{identity}.db':
        raise db.Unreadable('Antigravity database path does not match its conversation ID')
    with db.open_database(root, identity) as snapshot:
        if snapshot is None:
            raise db.Unreadable('Antigravity conversation database is absent')
        media = _Media(identity, root, None, include_media)
        return _read(snapshot, media, identity, generation, cursor, start_turn, limit_turns,
                     max_bytes, mcp_servers, cwd, account)


def read_normalized_bytes(
    db_bytes: bytes, *, media_files: Mapping[str, bytes] | None = None, native_id: str | None = None,
    generation: str | None = None, start_turn: int = 0, limit_turns: int | None = None,
    max_bytes: int | None = None, include_media: bool = True, cursor: str | None = None,
    mcp_servers: tuple[str, ...] = (), cwd: str | None = None, account: str | None = None,
) -> ReadPage:
    """Read in-memory bytes and home-relative media with the same limits as read_normalized_db."""
    with db.open_bytes(db_bytes) as snapshot:
        meta = snapshot.trajectory_meta()
        identity = native_id or meta.cascade_id or meta.trajectory_id
        media = _Media(identity, None, media_files, include_media)
        return _read(snapshot, media, identity, generation, cursor, start_turn, limit_turns,
                     max_bytes, mcp_servers, cwd, account)


def _part_text(text: str | None) -> tuple[nt.TextPart, ...]:
    return (nt.TextPart(text=text),) if text else ()


def _get(message: proto.Message | None, name: str, default=None):
    return message.get(name, default) if message is not None else default


def _nonnegative(value):
    if type(value) is int or type(value) is float and math.isfinite(value):
        return value if value >= 0 else None
    return None


def _timestamp(value: proto.Message | None) -> str | None:
    if value is None:
        return None
    try:
        seconds = value.get('seconds', 0)
        nanos = value.get('nanos', 0)
        if not 0 <= nanos < 10 ** 9:
            return None
        at = datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec='seconds').removesuffix('+00:00')
        return at + (f'.{nanos:09d}'.rstrip('0') if nanos else '') + 'Z'
    except (ValueError, OverflowError, OSError):
        return None


def _local_path(value: str | None) -> str | None:
    if not value:
        return None
    if not value.startswith('file:'):
        return value
    try:
        uri = urlsplit(value)
    except ValueError:
        return None
    return unquote(uri.path) if uri.netloc in ('', 'localhost') and not uri.query and not uri.fragment else None


_MediaPart = nt.ImagePart | nt.AudioPart | nt.FilePart | nt.ResourcePart


@dataclass(frozen=True, slots=True)
class _MediaRequest:
    part: _MediaPart
    inline: bytes | None
    encoded: str | None


@dataclass
class _Media:
    native_id: str
    home: Path | None
    files: Mapping[str, bytes] | None
    include: bool
    loaded: int = 0
    cache: dict[str, bytes | None] = field(default_factory=dict)
    pending: dict[int, _MediaRequest] = field(default_factory=dict)
    lost: list[str] = field(default_factory=list)

    def _key(self, source: str) -> str | None:
        path = _local_path(source)
        if not path or '\x00' in path or ('://' in path and not path.startswith('/')):
            return None
        relative = Path(path)
        try:
            brain = Path('brain') / normalize_session_id(self.native_id)
        except ValueError:
            return None
        if '..' in relative.parts:
            return None
        if relative.is_absolute():
            if self.home is None:
                parts = relative.parts
                match = next((pos for pos in range(len(parts) - 2) if parts[pos:pos + 2] == brain.parts), None)
                if match is None:
                    return None
                relative = Path(*parts[match:])
            else:
                root = self.home
                if not relative.is_relative_to(root):
                    try:
                        root = root.resolve()
                    except (OSError, RuntimeError):
                        return None
                if not relative.is_relative_to(root):
                    return None
                relative = relative.relative_to(root)
        elif not relative.parts or relative.parts[0] != 'brain':
            relative = brain / relative
        if not relative.is_relative_to(brain) or relative == brain:
            return None
        return relative.as_posix()

    def _read(self, key: str) -> bytes | None:
        if self.home is None:
            return self.files.get(key) if self.files is not None else None
        handle = storage._open_under_home(self.home, *Path(key).parts)
        if handle is None:
            return None
        with handle:
            before = os.fstat(handle.fileno())
            if before.st_size > _MAX_MEDIA_BYTES:
                return None
            data = handle.read(before.st_size + 1)
            after = os.fstat(handle.fileno())
        if len(data) == before.st_size and db._signature(before) == db._signature(after):
            return data
        return None

    def has_regular_file(self, source: str) -> bool:
        """Verify a native output reference without reading it or following links."""
        key = self._key(source)
        if key is None:
            return False
        if self.home is None:
            return self.files is not None and isinstance(self.files.get(key), bytes)
        try:
            handle = storage._open_under_home(self.home, *Path(key).parts)
            if handle is not None:
                handle.close()
                return True
        except OSError:
            pass
        return False

    def _file(self, source: str | None) -> bytes | None:
        key = self._key(source) if source else None
        if key is None:
            return None
        if key not in self.cache:
            try:
                data = self._read(key)
            except (OSError, ValueError):
                data = None
            self.cache[key] = self._bounded(data, source)
        return self.cache[key]

    def _bounded(self, data: bytes | None, source: str | None) -> bytes | None:
        if data is None:
            return None
        if len(data) > _MAX_MEDIA_BYTES or self.loaded + len(data) > _MAX_PAGE_MEDIA_BYTES:
            self.lost.append(f'Antigravity media exceeds the read limit: {source or "inline attachment"}')
            return None
        self.loaded += len(data)
        return data

    def attachment(self, *, path: str | None = None, mime: str | None = None, name: str | None = None,
                   inline: bytes | None = None, encoded: str | None = None, file_id: str | None = None) -> nt.Part:
        mime = mime or (mimetypes.guess_type(path)[0] if path else None)
        attrs = dict(mime_type=mime, path=path, file_id=file_id)
        if mime and mime.startswith('image/'):
            part: _MediaPart = nt.ImagePart(**attrs)
        elif mime and mime.startswith('audio/'):
            part = nt.AudioPart(**attrs)
        else:
            part = nt.FilePart(name=name, **attrs)
        if self.include:
            self.pending[id(part)] = _MediaRequest(part, inline, encoded)
        return part

    def resource(self, item: fmt.ResourceText) -> nt.ResourcePart:
        part = nt.ResourcePart(uri=item.uri, text=item.text if not item.saved_uri else None,
                               mime_type=item.mime_type or None, path=item.saved_uri)
        if item.saved_uri and self.include:
            self.pending[id(part)] = _MediaRequest(part, None, None)
        return part

    def _load_part(self, part: nt.Part) -> nt.Part:
        request = self.pending.get(id(part))
        if request is None:
            return part
        source = request.part.path
        inline = request.inline
        if inline is None and request.encoded and len(request.encoded) <= 4 * ((_MAX_MEDIA_BYTES + 2) // 3):
            try:
                inline = base64.b64decode(request.encoded, validate=True)
            except ValueError:
                pass
        data = self._bounded(inline, source) if inline is not None else self._file(source)
        return replace(request.part, data=data, missing=data is None, size_bytes=len(data) if data is not None else None)

    def _load_entry(self, entry: nt.Entry) -> nt.Entry:
        body = entry.body
        if isinstance(body, (nt.Prompt, nt.Text)):
            body = replace(body, parts=tuple(self._load_part(part) for part in body.parts))
        elif isinstance(body, (nt.HarnessNote, nt.TaskNotice, nt.AgentMessage, nt.ToolResult)):
            body = replace(body, content=tuple(self._load_part(part) for part in body.content))
        elif isinstance(body, nt.Compaction):
            body = replace(body, kept=tuple(self._load_entry(item) for item in body.kept))
        return replace(entry, body=body) if body is not entry.body else entry

    def load_turn(self, turn: nt.Turn) -> nt.Turn:
        """Resolve attachments only for a turn considered for the requested page."""
        if not self.pending:
            return turn
        return replace(turn, entries=tuple(self._load_entry(entry) for entry in turn.entries))

    def parts(self, messages: tuple[proto.Message, ...]) -> tuple[nt.Part, ...]:
        parts = []
        for media in messages:
            if media.schema is proto.ImageData:
                parts.append(self.attachment(path=media.get('uri'), mime=media.get('mime_type'),
                                             encoded=media.get('base64_data')))
            else:
                blob = _get(media.get('blobref'), 'blob_id')
                parts.append(self.attachment(path=media.get('uri') or blob or media.get('source_uri'),
                                             mime=media.get('mime_type'), name=media.get('display_name'),
                                             inline=media.get('inline_data'), file_id=media.get('media_id')))
        return tuple(parts)


def _opaque(data: bytes | None, format: str, *, model=None, provider=None, account=None) -> nt.OpaquePayload | None:
    if data is None:
        return None
    return nt.OpaquePayload(format=format, data=data, harness='agy', model=model, provider=provider,
                            account=account, byte_size=len(data))


def _native(message: proto.Message | None, format: str = 'agy-step-v1') -> nt.OpaquePayload | None:
    return _opaque(message.to_bytes(), format) if message is not None else None


def _json(raw: str | None):
    if not raw:
        return None
    try:
        def invalid(value):
            raise ValueError(value)

        def finite(value):
            number = float(value)
            return number if math.isfinite(number) else invalid(value)

        return json.loads(raw, parse_constant=invalid, parse_float=finite)
    except (ValueError, RecursionError):
        return raw


class _Args:
    """Typed access to native JSON, which uses several casing conventions."""
    def __init__(self, value: Any):
        self.raw = value
        self.values = {key.casefold().replace('_', ''): val for key, val in value.items()} if isinstance(value, dict) else {}

    def get(self, *names: str):
        return next((self.values[key] for name in names if (key := name.casefold().replace('_', '')) in self.values), None)

    def value(self, kind: type, *names: str):
        val = self.get(*names)
        return val if type(val) is kind else None

    def text(self, *names: str) -> str | None:
        return self.value(str, *names)

    def integer(self, *names: str) -> int | None:
        return self.value(int, *names)

    def boolean(self, *names: str) -> bool | None:
        return self.value(bool, *names)

    def strings(self, *names: str) -> tuple[str, ...] | None:
        val = self.get(*names)
        return tuple(val) if isinstance(val, (list, tuple)) and all(isinstance(item, str) for item in val) else None

    def objects(self, *names: str) -> tuple[_Args, ...]:
        val = self.get(*names)
        return tuple(_Args(item) for item in val if isinstance(item, dict)) if isinstance(val, list) else ()


@dataclass
class _Step:
    row: db.StepRow
    payload: proto.Message | None
    meta: proto.Message | None
    preserve_native: bool

    @classmethod
    def from_row(cls, row: db.StepRow, *, preserve_native: bool) -> _Step:
        payload = row.decode_payload()
        return cls(row, payload, row.decode_metadata() or _get(payload, 'metadata'), preserve_native)

    @property
    def background(self) -> bool:
        return self.is_tool and self.status == Status.RUNNING and (
            self.row.task_details is not None or _task_id(self) is not None
            or fmt.parse_background(_get(self.result, 'result', '')) is not None
        )

    @property
    def stable(self) -> bool:
        return self.status not in _ACTIVE or self.kind == StepType.GENERIC and self.background

    @property
    def ref(self) -> str:
        return f'step-{self.row.idx}'

    @property
    def kind(self) -> int:
        return self.row.step_type

    @property
    def status(self) -> int:
        return self.row.status

    @property
    def call(self) -> proto.Message | None:
        return _get(self.meta, 'tool_call')

    @property
    def modified_call(self) -> proto.Message | None:
        return _get(self.meta, 'modified_tool_call')

    @property
    def result(self) -> proto.Message | None:
        return _get(_get(self.payload, 'generic'), 'result')

    @property
    def at(self) -> str | None:
        return _timestamp(_get(self.meta, 'created_at') or _get(self.meta, 'started_at'))

    @property
    def ended_at(self) -> str | None:
        return _timestamp(_get(self.meta, 'completed_at') or _get(self.meta, 'finished_generating_at')) or self.at

    @property
    def error(self) -> str:
        details = self.row.decode_error_details() or _get(self.payload, 'error')
        return _get(details, 'short_error') or ''

    @property
    def native(self) -> nt.OpaquePayload | None:
        return _opaque(self.row.step_payload, 'agy-step-v1') if self.preserve_native else None

    @property
    def is_tool(self) -> bool:
        return self.kind in _LEGACY_NAMES or self.kind == StepType.GENERIC or (
            self.kind not in _NON_TOOLS and (self.call is not None or self.modified_call is not None)
        )

    @property
    def empty_cleared_generic(self) -> bool:
        if self.kind != StepType.GENERIC or self.status != Status.CLEARED:
            return False
        messages = (self.call, self.modified_call, _get(self.payload, 'generic'),
                    _get(self.payload, 'task_details'), _get(self.payload, 'error'))
        return not (self.row.task_details or self.row.error_details
                    or any(message is not None and message.fields for message in messages))


_NON_TOOLS = {
    StepType.USER_INPUT, StepType.PLANNER_RESPONSE, StepType.SYSTEM_MESSAGE, StepType.CHECKPOINT,
    StepType.DIRECTORY_RULES, StepType.CONFIG, StepType.ERROR_MESSAGE, StepType.EPHEMERAL_MESSAGE,
}


@dataclass(frozen=True)
class _ToolTarget:
    """Identity of a database tool step used to validate positional cleared-call pairing."""

    idx: int
    call_id: str | None
    names: frozenset[str]
    arguments: tuple[tuple[str | None, str], ...] = ()


def _step_target(step: _Step) -> _ToolTarget:
    original, modified = step.call, step.modified_call
    reply = _get(step.result, 'tool_result_step')
    aliases = tuple(alias for alias in (_get(original, 'id'), _get(modified, 'id'), _get(reply, 'call_id')) if alias)
    names = frozenset(name for name in (
        _get(original, 'name'), _get(modified, 'name'), _get(_get(reply, 'function_result'), 'name'),
    ) if name)
    return _ToolTarget(step.row.idx, aliases[0] if aliases else None, names, db._tool_arguments(original, modified))


def _header_is_tool(header: db.StepHeader) -> bool:
    return (header.step_type in _LEGACY_NAMES or header.step_type == StepType.GENERIC
            or (header.step_type not in _NON_TOOLS and bool(header.call_id or header.modified_call_id)))


def _header_stable(header: db.StepHeader, snapshot: db.Database | None = None,
                   reader: TranscriptReader | None = None) -> bool:
    if header.status not in _ACTIVE:
        return True
    if header.step_type == StepType.GENERIC and header.status == Status.RUNNING:
        if header.has_task_details:
            return True
        if snapshot is not None:
            row = snapshot.steps_by_index((header.idx,), reader=reader).get(header.idx)
            if row is not None:
                return _Step.from_row(row, preserve_native=False).background
    return False


def _following_from_headers(headers: Sequence[db.StepHeader],
                            positions: Mapping[int, int], *,
                            snapshot: db.Database | None = None,
                            reader: TranscriptReader | None = None,
                            ) -> Callable[[int], tuple[_ToolTarget, ...]]:
    def lookup(planner_idx: int) -> tuple[_ToolTarget, ...]:
        pos = positions.get(planner_idx)
        if pos is None:
            return ()
        found: list[_ToolTarget] = []
        for index in range(pos + 1, len(headers)):
            header = headers[index]
            if not _header_stable(header, snapshot, reader) or not _header_is_tool(header):
                break
            call_id = header.call_id or header.modified_call_id or None
            names = frozenset(name for name in (header.tool_name, header.modified_tool_name) if name)
            found.append(_ToolTarget(header.idx, call_id, names))
        if snapshot is not None and found:
            arguments = {header.idx: header.tool_arguments for header in snapshot.step_headers(
                (target.idx for target in found), include_tool_arguments=True, reader=reader,
            ) if header.tool_arguments}
            return tuple(replace(target, arguments=arguments[target.idx]) if target.idx in arguments else target
                         for target in found)
        return tuple(found)
    return lookup


def _compatible_tool_arguments(name: str, args: Mapping[str, Any],
                               evidence: tuple[tuple[str | None, str], ...]) -> bool:
    explicit = [_json(raw) for tool, raw in evidence if tool in (None, name)]
    if not explicit:
        return True
    canonical = json.dumps(args, sort_keys=True)
    return any(isinstance(item, dict) and json.dumps(item, sort_keys=True) == canonical for item in explicit)


def _recover_cleared_calls(logged: Mapping[str, Any] | None,
                           targets: Sequence[_ToolTarget]) -> list[tuple[proto.Message, int]] | None:
    """Rebuild cleared planner calls only when position, count, call ID and tool name all agree."""
    if not isinstance(logged, Mapping):
        return None
    raw_calls = logged.get('tool_calls')
    if not isinstance(raw_calls, list) or not raw_calls or len(raw_calls) != len(targets):
        return None
    recovered: list[tuple[proto.Message, int]] = []
    seen_ids: set[str] = set()
    for raw_call, target in zip(raw_calls, targets):
        if not isinstance(raw_call, Mapping) or not target.call_id or target.call_id in seen_ids:
            return None
        name = raw_call.get('name')
        args = raw_call.get('args')
        if not isinstance(name, str) or not name or not isinstance(args, Mapping):
            return None
        if not target.names or name not in target.names:
            return None
        try:
            args_json = json.dumps(args, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
            args_json.encode('utf-8')
            if not _compatible_tool_arguments(name, args, target.arguments):
                return None
        except (TypeError, ValueError, RecursionError, UnicodeEncodeError):
            return None
        seen_ids.add(target.call_id)
        recovered.append((proto.ChatToolCall.build(id=target.call_id, name=name, arguments_json=args_json),
                          target.idx))
    return recovered


@dataclass
class _Pair:
    call_step: _Step
    native_call: proto.Message | None
    call_id: str
    result_step: _Step | None = None
    result: nt.ToolResult | None = None
    turn: _Turn | None = None
    part: int | None = None
    ordinal: int | None = None
    backgrounded: bool = False
    recovered: bool = False
    target_idx: int | None = None
    resolved_call: nt.ToolCall | None = None
    base_call: nt.ToolCall | None = None

    @property
    def abandoned(self) -> bool:
        return False


def _pair_steps(steps: list[_Step], prior: tuple[_Pair, ...] = (), *,
                competing_result: Callable[[_Pair], bool] | None = None,
                cleared_log: Mapping[int, Mapping[str, Any]] | None = None,
                following_tools: Callable[[int], Sequence[_ToolTarget]] | None = None,
                allocated_ids: set[str] | None = None,
                ) -> tuple[dict[int, list[_Pair]], dict[int, _Pair]]:
    calls: dict[int, list[_Pair]] = defaultdict(list)
    results: dict[int, _Pair] = {}
    pending: dict[tuple[str, bool], deque[_Pair]] = defaultdict(deque)
    targeted: dict[int, _Pair] = {}
    cleared_results: list[tuple[_Step, tuple[str, ...], set[str]]] = []
    used = allocated_ids if allocated_ids is not None else set()
    for pair in prior:
        used.add(pair.call_id)
        if pair.result_step is None:
            if pair.target_idx is not None:
                targeted[pair.target_idx] = pair
            elif alias := _get(pair.native_call, 'id'):
                pending[alias, pair.call_step.status == Status.CLEARED].append(pair)

    def identify(alias: str | None, ref: str) -> str:
        candidate = alias or ref
        number = 0
        while candidate in used:
            number += 1
            candidate = f'{ref}-{number}'
        used.add(candidate)
        return candidate

    def take(aliases: tuple[str, ...], names: set[str], cleared: bool) -> _Pair | None:
        for cleared_call in ((True,) if cleared else (False, True)):
            unnamed = None
            for alias in aliases:
                queue = pending.get((alias, cleared_call))
                if not queue:
                    continue
                for index, candidate in enumerate(queue):
                    name = _get(candidate.native_call, 'name')
                    if not names or name in names:
                        del queue[index]
                        return candidate
                    if not name and unnamed is None:
                        unnamed = queue, index
            if unnamed is not None:
                queue, index = unnamed
                candidate = queue[index]
                del queue[index]
                return candidate
        return None

    for position, step in enumerate(steps):
        if step.kind == StepType.PLANNER_RESPONSE:
            planner_calls: list[tuple[proto.Message, int | None]] = [
                (call, None) for call in _get(_get(step.payload, 'planner_response'), 'tool_calls', ())
            ]
            recovered = False
            logged = cleared_log.get(step.row.idx) if step.status == Status.CLEARED and cleared_log else None
            if not planner_calls and logged and logged.get('tool_calls'):
                if following_tools is not None:
                    targets = following_tools(step.row.idx)
                else:
                    found = []
                    for index in range(position + 1, len(steps)):
                        later = steps[index]
                        if not later.is_tool:
                            break
                        found.append(_step_target(later))
                    targets = found
                if (rebuilt := _recover_cleared_calls(logged, targets)) is not None:
                    planner_calls = rebuilt
                    recovered = True
            for number, (call, target_idx) in enumerate(planner_calls):
                alias = call.get('id')
                pair = _Pair(step, call, identify(alias, f'{step.ref}-call-{number}'), ordinal=number,
                             recovered=recovered, target_idx=target_idx)
                calls[step.row.idx].append(pair)
                if target_idx is not None:
                    targeted[target_idx] = pair
                elif alias:
                    pending[alias, step.status == Status.CLEARED].append(pair)
        elif step.is_tool and not step.empty_cleared_generic:
            original, modified = step.call, step.modified_call
            reply = _get(step.result, 'tool_result_step')
            aliases = tuple(alias for alias in (_get(original, 'id'), _get(modified, 'id'), _get(reply, 'call_id'))
                            if alias)
            names = {name for name in (_get(original, 'name'), _get(modified, 'name'),
                                       _get(_get(reply, 'function_result'), 'name')) if name}
            cleared = step.status == Status.CLEARED
            matched = None
            if (candidate := targeted.get(step.row.idx)) is not None:
                expected_id = _get(candidate.native_call, 'id')
                expected_name = _get(candidate.native_call, 'name')
                expected_args = _json(_get(candidate.native_call, 'arguments_json'))
                if (expected_id and expected_id in aliases
                        and expected_name and (not names or expected_name in names)
                        and isinstance(expected_args, dict)
                        and _compatible_tool_arguments(expected_name, expected_args,
                                                       db._tool_arguments(original, modified))):
                    matched = targeted.pop(step.row.idx)
            if matched is None:
                matched = take(aliases, names, cleared)
            if matched is None and cleared and aliases:
                cleared_results.append((step, aliases, names))
            matched = matched or _Pair(step, original or modified,
                                       identify(aliases[0] if aliases else None, f'{step.ref}-call'))
            matched.result_step = step
            results[step.row.idx] = matched
    # Give live results first use of their compatible calls. A cleared result
    # can then restore a pair when it is the sole candidate for a live call.
    candidates: dict[tuple[int, int | None], list[tuple[_Step, _Pair]]] = defaultdict(list)
    for step, aliases, names in cleared_results:
        matches = [
            pair for alias in dict.fromkeys(aliases) for pair in pending.get((alias, False), ())
            if pair.call_step.row.idx < step.row.idx
            and (not names or not (name := _get(pair.native_call, 'name')) or name in names)
        ]
        if len(matches) == 1:
            pair, = matches
            call_idx = pair.call_step.row.idx
            if competing_result is None or not competing_result(pair):
                candidates[call_idx, pair.ordinal].append((step, pair))
    for matches in candidates.values():
        if len(matches) == 1:
            step, pair = matches[0]
            pair.result_step = step
            results[step.row.idx] = pair
    return calls, results


@dataclass(frozen=True)
class _LegacyTool:
    """A legacy result whose failure may be recorded without an error string."""

    arguments: dict[str, Any]
    output: str
    error: str | None = None
    rejected: bool = False


def _legacy(step: _Step | None) -> _LegacyTool:
    if step is None or step.payload is None:
        return _LegacyTool({}, '')
    payload = step.payload
    if step.kind == StepType.FINISH:
        finish = payload.get('finish')
        output = _get(finish, 'output_string')
        if output is not None:
            return _LegacyTool({'output': _json(output)}, fmt.FINISHED)
        entries = _get(finish, 'output', ())
        return _LegacyTool({'output': {item.get('key', ''): item.get('value', '') for item in entries}}, fmt.FINISHED)
    if step.kind == StepType.WAIT:
        return _LegacyTool({'DurationMs': _get(payload.get('wait'), 'duration_ms')}, fmt.LEGACY_WAIT)
    if step.kind == StepType.READ_URL_CONTENT:
        result = payload.get('read_url_content')
        return _LegacyTool({'Url': _get(result, 'url')}, _get(_get(result, 'web_document'), 'text') or '',
                           rejected=_get(result, 'user_rejected', False))
    if step.kind == StepType.GREP_SEARCH:
        grep = payload.get('grep_search')
        args = dict(Query=_get(grep, 'query'), SearchPath=_local_path(_get(grep, 'search_path_uri')),
                    Includes=list(_get(grep, 'includes', ())), MatchPerLine=_get(grep, 'match_per_line'),
                    CaseInsensitive=_get(grep, 'case_insensitive'), IsRegex=_get(grep, 'is_regex'))
        return _LegacyTool({**args, 'CommandLine': _get(grep, 'command_run')}, _get(grep, 'raw_output') or '',
                           _get(grep, 'grep_error') or None)
    if step.kind == StepType.FIND:
        find = payload.get('find')
        args = dict(SearchDirectory=_local_path(_get(find, 'search_directory')), Pattern=_get(find, 'pattern'),
                    Extensions=list(_get(find, 'extensions', ())), Excludes=list(_get(find, 'excludes', ())),
                    MaxDepth=_get(find, 'max_depth'), FullPath=_get(find, 'full_path'),
                    Type={1: 'file', 2: 'directory', 3: 'any'}.get(_get(find, 'type')))
        return _LegacyTool({**args, 'CommandLine': _get(find, 'command_run')},
                           _get(find, 'truncated_output') or _get(find, 'raw_output') or '',
                           _get(find, 'find_error') or None)
    if step.kind == StepType.LIST_DIRECTORY:
        listing = payload.get('list_directory')
        return _LegacyTool({'DirectoryPath': _local_path(_get(listing, 'directory_path_uri'))},
                           '\n'.join(_get(listing, 'children', ())),
                           '' if _get(listing, 'dir_not_found') else None)
    return _LegacyTool({}, '')


def _map_entries(message: proto.Message | None, name: str) -> dict[str, str]:
    return {item.get('key', ''): item.get('value', '') for item in _get(message, name, ())}


def _tool_name(pair: _Pair) -> str:
    step = pair.result_step
    name = _get(pair.native_call, 'name')
    if not step:
        return name or 'agy_tool'
    return (name or _get(step.call, 'name') or _get(step.modified_call, 'name')
            or _LEGACY_NAMES.get(step.kind) or f'agy_step_{step.kind}')


def _stored_text(step: _Step | None, fallback: str) -> str:
    if step is None:
        return ''
    if step.status in _HIDDEN_OUTPUT and step.kind in (StepType.FINISH, StepType.WAIT):
        fallback = ''
    text = _get(step.result, 'result', fallback) or ''
    if step.status == Status.RUNNING and not fmt.parse_background(text):
        task = step.row.decode_task_details() or _get(step.payload, 'task_details')
        if task is not None and task.get('id'):
            return fmt.build_background(fmt.Background(task.get('id'), task.get('log_uri')))
    return text


_LOGGED_RESULT_HEADER = re.compile(
    r'^Created At: \d{4}-\d{2}-\d{2}T[^\n]+\n(?:Completed At: \d{4}-\d{2}-\d{2}T[^\n]+\n)?'
)
_LOGGED_ERROR_PREFIX = 'Encountered error in step execution: '


def _logged_string(value: Any) -> str:
    if not isinstance(value, str):
        return ''
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return ''
    return value


def _ended_status(status: int, logged: Mapping[str, Any] | None) -> int:
    if not isinstance(logged, Mapping):
        return status
    saved = str(logged.get('status') or '').upper()
    if saved == 'CANCELLED':
        return Status.CANCELED
    return Status.__members__.get(saved, status)


def _logged_result(step: _Step | None, logged: Mapping[str, Any] | None) -> tuple[int, str, str] | None:
    """Recover (status, stored_text, error) from a verified GENERIC log line when DB fields were cleared."""
    if step is None or step.kind != StepType.GENERIC or step.status != Status.CLEARED or not isinstance(logged, Mapping):
        return None
    ended = _ended_status(step.status, logged)
    db_text = _get(step.result, 'result')
    db_error = step.error
    logged_text = _LOGGED_RESULT_HEADER.sub('', _logged_string(logged.get('content')), count=1)
    if ended == Status.RUNNING and not fmt.parse_background(logged_text):
        logged_text = ''
    logged_error = _logged_string(logged.get('error'))
    if ended in _ERRORS and logged_error and logged_text in (logged_error, f'{_LOGGED_ERROR_PREFIX}{logged_error}'):
        logged_text = ''
    text = db_text if db_text is not None else logged_text
    error = db_error or logged_error
    if ended == step.status and text == (db_text or '') and error == db_error:
        return None
    return ended, text, error


@dataclass
class _Tool:
    pair: _Pair
    media: _Media
    schedules: dict[str, int]
    servers: tuple[str, ...]
    logged: Mapping[str, Any] | None = None
    name: str = field(init=False)
    args: _Args = field(init=False)
    text: str = field(init=False)
    stored: str = field(init=False)
    error: str = field(init=False)
    legacy_error: str | None = field(init=False)
    legacy_rejected: bool = field(init=False)
    interruption: nt.Interruption | None = field(init=False)
    _status: int | None = field(init=False)

    def __post_init__(self):
        self.name = _tool_name(self.pair)
        step = self.step
        recovered = _logged_result(step, self.logged)
        self._status = recovered[0] if recovered is not None else (step.status if step is not None else None)
        legacy = _legacy(step)
        legacy_args = legacy.arguments
        native_args = _json(_get(self.pair.native_call, 'arguments_json'))
        if native_args is None and step is not None:
            native_args = _json(_get(step.call or step.modified_call, 'arguments_json'))
        if isinstance(native_args, dict) and legacy_args:
            native_args = {**{key: val for key, val in legacy_args.items() if val is not None}, **native_args}
        if native_args is None:
            generic = _get(step.payload if step else None, 'generic')
            native_args = _map_entries(generic, 'args') or legacy_args or None
        self.args = _Args(native_args)
        self.stored = recovered[1] if recovered is not None else _stored_text(step, legacy.output)
        self.text = '' if self.status in _HIDDEN_OUTPUT else self.stored
        short = recovered[2] if recovered is not None else (step.error if step else '')
        self.legacy_error = legacy.error
        self.legacy_rejected = legacy.rejected
        self.error = (short if self.status in _ERRORS else '') or legacy.error or ''
        inspect_shell = short and self.name == 'run_command' and self.status == Status.DONE
        shell = fmt.parse_shell(self.stored) if inspect_shell else None
        keep_reason = self.status in _HIDDEN_OUTPUT or self.status == Status.INTERRUPTED or (
            shell is not None and shell.state == 'killed'
        )
        interrupt = None
        if step is not None:
            saved = fmt.StepText(self.status, self.stored, short if keep_reason else '')
            interrupt = fmt.read_step(self.name, saved).interruption
        self.interruption = (
            nt.Interruption(kind=interrupt.kind, by=interrupt.by, reason=interrupt.reason,
                            feedback=interrupt.feedback, started=interrupt.started, timeout_ms=interrupt.timeout_ms)
            if interrupt else None
        )
        if legacy.rejected:
            self.interruption = nt.Interruption(kind='rejected', by='user', started=False)

    @property
    def step(self) -> _Step | None:
        return self.pair.result_step

    @property
    def status(self) -> int | None:
        return self._status

    @property
    def payload(self) -> proto.Message | None:
        return _get(self.step.result if self.step else None, 'payload')

    @property
    def result_media(self) -> tuple[nt.Part, ...]:
        return () if self.status in _HIDDEN_OUTPUT else self.stored_media

    @cached_property
    def stored_media(self) -> tuple[nt.Part, ...]:
        return self.media.parts(_get(self.step.result if self.step else None, 'media', ()))

    @property
    def failure(self) -> bool:
        return self.status in _ERRORS or self.legacy_error is not None

    @property
    def raw_outcome(self) -> str:
        return 'error' if self.failure or self.interruption else 'raw'

    @property
    def raw_content(self) -> tuple[nt.Part, ...]:
        if self.legacy_error is not None:
            return (_part_text(self.error) + (_part_text(self.text) if self.text != self.error else ())
                    + self.result_media)
        return _part_text(self.error if self.failure else self.text) + self.result_media

    def partial_content(self) -> tuple[nt.Part, ...]:
        """Recover output which the native status hides from the model's display."""
        text = self.stored
        # Error and interruption parsing belongs to the status and short_error.
        # A refusal-looking line in the result may be the tool's own output.
        if text == self.error or self.status == Status.CANCELED and text == 'Tool execution was canceled':
            text = ''
        if self.name == 'run_command' and (shell := fmt.parse_shell(text)) is not None:
            text = _cut_shell_output(shell)
        if self.name == 'call_mcp_tool' or fmt.parse_mcp_name(self.name, self.servers):
            parsed = fmt.parse_mcp(text)
            if parsed.cut or parsed.background or parsed.saved_uri or any(item.uri for item in parsed.items):
                return _mcp_parts(self.media, parsed) + self.stored_media
        return _part_text(text) + self.stored_media


@dataclass(frozen=True)
class _MappedTool:
    args: tools.ToolArgs
    detail: tools.ToolDetail
    content: tuple[nt.Part, ...] = ()


def _cut_marker(cut: fmt.Cut | None) -> str | None:
    if cut is None or cut.omitted_bytes is None:
        return None
    # Use the native formatter for either the byte-only or line-range marker.
    probe = fmt.build_cut(replace(cut, head='\0head\0', tail='\0tail\0'))
    return probe.partition('\0head\0\n')[2].partition('\n')[0] or None


def _cut_shell_output(shell: fmt.Shell) -> str:
    marker = _cut_marker(shell.cut)
    if marker is None or marker in shell.output.splitlines():
        return shell.output
    tail = shell.cut.tail
    if tail and shell.output.endswith(tail):
        head = shell.output[:-len(tail)].removesuffix('\n')
    else:
        head, tail = shell.output, ''
    return '\n'.join(part for part in (head, marker, tail) if part)


def _shell(tool: _Tool) -> _MappedTool | None:
    args, step = tool.args, tool.step
    command = args.text('CommandLine', 'Command')
    if tool.name != 'run_command':
        command = command or fmt.legacy_command(tool.name, args.raw if isinstance(args.raw, dict) else {})
    if not command:
        return None
    shell = fmt.parse_shell(tool.text) if tool.name == 'run_command' and tool.text else None
    if tool.name == 'run_command' and tool.status in _ERRORS and tool.stored and not tool.interruption:
        # A framed exit code survives even when native rendering hides the output.
        stored_shell = fmt.parse_shell(tool.stored)
        if stored_shell and stored_shell.exit_code is not None:
            shell = stored_shell
    full_output = _get(step.result if step else None, 'full_output_uri')
    foreground = not (tool.pair.backgrounded or _task_id(step))
    if (foreground and shell and tool.status == Status.DONE and not tool.failure and not tool.interruption
            and shell.state == 'completed' and shell.exit_code == 0 and shell.cut is None
            and not shell.notes and not shell.prefix.hook_notices and not full_output):
        if at := fmt.parse_current_time(command, shell.output):
            return _MappedTool(tools.CurrentTimeArgs(), tools.CurrentTimeDetail(outcome='ok', time=at))
    if foreground and tool.name == 'run_command' and (duration := fmt.parse_sleep(command)) is not None:
        completed = tool.text and shell and shell.state == 'completed' and shell.exit_code == 0 and not tool.interruption
        interrupted = (shell and shell.state == 'killed') or tool.status in (Status.INTERRUPTED, Status.CANCELED)
        if completed or interrupted:
            return _MappedTool(tools.PauseArgs(duration_ms=duration), tools.PauseDetail(
                outcome='completed' if completed else 'interrupted', duration_ms=duration if completed else None),
                _part_text(_cut_shell_output(shell) if shell else tool.text))
    normalized = tools.ShellArgs(
        command=command, description=args.text('Description', 'ToolSummary'), tty=True,
        wait_ms_before_async=args.integer('WaitMsBeforeAsync'), timeout_ms=args.integer('TimeoutMs'),
        notification_timeout_s=_nonnegative(args.get('NotificationTimeoutS', 'NotificationTimeoutSeconds')),
        daemon=args.boolean('Daemon', 'IsDaemon'), environment_id=args.text('EnvironmentId'),
        sandbox_mode='require_escalated' if args.boolean('BypassSandbox') else None,
    )
    if shell:
        task = shell.background
        cut = shell.cut
        paths = (cut.path if cut else None, task.log_uri if task else None, full_output)
        output_path = next((path for path in paths if path and tool.media.has_regular_file(path)), None)
        content = _part_text(_cut_shell_output(shell) or shell.error) + tool.result_media if tool.text else ()
        return _MappedTool(normalized, tools.ShellDetail(
            state='error' if shell.state == 'failed' else shell.state, exit_code=shell.exit_code,
            task_id=task.task_id if task else None,
            output_file_path=output_path,
            truncated=True if cut else None, original_size_bytes=cut.total_bytes if cut else None,
            wall_time_ms=shell.prefix.duration_ms,
        ), content)
    if tool.name != 'run_command' and not tool.failure:
        return _MappedTool(normalized, tools.ShellDetail(state='completed'), tool.raw_content)
    return _MappedTool(normalized, tools.ShellDetail(state=tool.raw_outcome), tool.raw_content)


_TASK_STATES = {
    'RUNNING': 'running',
    'DONE': 'completed',
    'COMPLETED': 'completed',
    'CANCELED': 'cancelled',
    'CANCELLED': 'cancelled',
    'KILLED': 'killed',
    'ERROR': 'failed',
    'FAILED': 'failed',
}


def _task_state(status: str | None) -> str | None:
    return _TASK_STATES.get(status.upper(), status.lower()) if status else None


def _manage_task(tool: _Tool) -> _MappedTool | None:
    args = tool.args
    action = args.text('Action')
    action = 'poll' if action == 'status' else action
    if action not in ('poll', 'send_input', 'kill', 'list'):
        return None
    task_id = args.text('TaskId', 'Id')
    if fmt.lists_schedules(args.raw if isinstance(args.raw, dict) else {}):
        rows = fmt.parse_task_list(tool.text)
        schedules = []
        for row in rows or ():
            if parsed := fmt.parse_schedule_row(row):
                mode, when, prompt = parsed
                schedules.append(tools.ScheduleInfo(schedule_id=row.task_id, prompt=prompt, recurring=mode == 'cron',
                                                    cron=when if mode == 'cron' else None, human_schedule=when))
        return _MappedTool(tools.ListSchedulesArgs(), tools.ListSchedulesDetail(
            outcome='ok' if rows is not None else tool.raw_outcome, schedules=tuple(schedules)),
            () if rows is not None else tool.raw_content)
    killed = None
    if action == 'kill':
        _, shown = fmt.split_result_prefix(tool.text)
        killed = fmt.parse_task_kill(shown) or fmt.parse_task_kill(tool.error)
    task_id = task_id or (killed.task_id if killed else None)
    if action == 'kill' and task_id in tool.schedules and tool.schedules[task_id] < (
        tool.step.row.idx if tool.step else tool.pair.call_step.row.idx
    ):
        outcome = ('cancelled' if killed.killed else 'not_running') if killed else tool.raw_outcome
        return _MappedTool(tools.CancelScheduleArgs(schedule_id=task_id),
                           tools.CancelScheduleDetail(outcome=outcome, cancelled_count=1 if outcome == 'cancelled' else None),
                           () if killed else tool.raw_content)
    normalized = tools.TaskControlArgs(action=action, task_id=task_id, input=args.text('Input', 'Stdin'),
                                       wait_ms=args.integer('WaitMs'), max_output_tokens=args.integer('MaxOutputTokens'))
    if killed is not None:
        return _MappedTool(normalized, tools.TaskControlDetail(
            outcome='ok' if killed.killed else 'not_running', state=_task_state(killed.status)))
    if status := fmt.parse_task_status(tool.text):
        return _MappedTool(normalized, tools.TaskControlDetail(outcome='ok', state=_task_state(status.status)),
                           _part_text(status.output))
    if fmt.parse_task_input(tool.text) is not None:
        return _MappedTool(normalized, tools.TaskControlDetail(outcome='ok'))
    if (rows := fmt.parse_task_list(tool.text)) is not None:
        tasks = tuple({key: value for key, value in dict(
            task_id=row.task_id, tool=row.tool, summary=row.summary, description=row.description,
            started_at=row.started_at, log_path=row.log_uri, daemon=row.daemon).items() if value != ''}
            for row in rows)
        return _MappedTool(normalized, tools.TaskControlDetail(outcome='ok', tasks=tasks))
    return _MappedTool(normalized, tools.TaskControlDetail(outcome=tool.raw_outcome), tool.raw_content)


def _read_file(tool: _Tool) -> _MappedTool | None:
    args = tool.args
    path = args.text('FilePath', 'AbsolutePath', 'Path', 'TargetFile')
    if path is None:
        return None
    normalized = tools.ReadFileArgs(path=path, start_line=args.integer('StartLine'), end_line=args.integer('EndLine'),
                                    byte_offset=args.integer('ByteOffset'), pages=args.text('Pages'),
                                    allow_large=args.boolean('AllowLarge'), image_detail=args.text('ImageDetail'),
                                    environment_id=args.text('EnvironmentId'))
    parsed = fmt.parse_file(tool.text)
    if isinstance(parsed, fmt.FileText):
        resumed = parsed.byte_offset is not None and parsed.byte_offset > 0
        content = parsed.content
        if not parsed.empty and parsed.final_newline and parsed.byte_limit is None:
            content += '\n'
        return _MappedTool(normalized, tools.ReadFileDetail(
            start_line=parsed.start_line, end_line=parsed.end_line, total_lines=parsed.total_lines, empty=parsed.empty,
            truncated=parsed.byte_limit is not None, byte_offset=parsed.byte_offset, byte_end=parsed.byte_end,
            total_bytes=parsed.total_bytes, first_line=parsed.first_line if resumed else None,
            starts_mid_line=parsed.resumed if resumed else None,
        ), _part_text(content))
    if isinstance(parsed, fmt.FileMedia):
        media = tool.result_media or (tool.media.attachment(path=path, mime=parsed.mime_type),)
        return _MappedTool(normalized, tools.ReadFileDetail(), _part_text(parsed.text) + media)
    return _MappedTool(normalized, tools.ReadFileDetail(outcome='error' if tool.failure else 'raw'), tool.raw_content)


def _artifact(edit: proto.Message | None, args: _Args) -> tools.ArtifactMetadata | None:
    recorded = _get(edit, 'artifact_metadata')
    given = _Args(args.get('ArtifactMetadata'))
    summary = _get(recorded, 'summary', given.text('Summary'))
    user_facing = _get(recorded, 'user_facing', given.boolean('UserFacing'))
    request = _get(recorded, 'request_feedback', given.boolean('RequestFeedback'))
    if request is None:
        request = args.boolean('RequestFeedback')
    if any(value is not None for value in (summary, user_facing, request)):
        return tools.ArtifactMetadata(summary=summary, user_facing=user_facing, request_feedback=request)
    return None


def _edit_file(tool: _Tool) -> _MappedTool | None:
    args = tool.args
    edit = proto.unpack_file_edit(tool.payload)
    path = args.text('FilePath', 'TargetFile', 'Path') or _get(edit, 'path')
    if path is None:
        return None
    artifact = _artifact(edit, args)
    prefix = fmt.split_result_prefix(tool.text)[0]
    if tool.name == 'write_file':
        content = args.text('CodeContent', 'Content', 'Text')
        if content is None:
            return None
        overwrite, append = args.boolean('Overwrite'), args.boolean('Append')
        request = fmt.parse_write(tool.text)
        normalized = tools.WriteFileArgs(path=path, content=content, overwrite=overwrite, append=append,
                                         artifact_metadata=artifact, environment_id=args.text('EnvironmentId'))
        outcome = (fmt.write_outcome(_get(edit, 'kind'), append=bool(append), overwrite=bool(overwrite))
                   if request is not None or edit is not None and not tool.failure else tool.raw_outcome)
        return _MappedTool(normalized, tools.WriteFileDetail(
            outcome=outcome, request_feedback=(request or artifact.request_feedback if artifact else request),
            wall_time_ms=prefix.duration_ms,
        ), () if request is not None else tool.raw_content)
    edits = []
    for item in args.objects('Edits', 'ReplacementChunks') or (args,):
        old = item.text('Target', 'OldString', 'TargetContent')
        new = item.text('Replacement', 'NewString', 'ReplacementContent')
        if old is not None and new is not None:
            edits.append(tools.TextEdit(old_string=old, new_string=new, context_hint=item.text('ContextHint'),
                                        at_eof=item.boolean('AtEof')))
    if not edits:
        return None
    normalized = tools.EditFileArgs(path=path, edits=tuple(edits), replace_all=args.boolean('ReplaceAll'),
                                    artifact_metadata=artifact, environment_id=args.text('EnvironmentId'))
    parsed = fmt.parse_edit(tool.text)
    block = _get(edit, 'diff')
    diff = _get(block, 'unified_diff')
    hunks = None
    if diff is not None:
        hunks = tuple(tools.DiffHunk(old_start=h.old_start, old_lines=h.old_lines, new_start=h.new_start,
                                     new_lines=h.new_lines, lines=h.lines) for h in fmt.diff_hunks(
            ((line.get('type', 0), line.get('text', '')) for line in diff.get('lines')),
            start_line=block.get('start_line', 1)))
    stats = _get(edit, 'diff_stats')
    return _MappedTool(normalized, tools.EditFileDetail(
        outcome='updated' if not tool.failure and (parsed is not None or edit is not None) else tool.raw_outcome,
        diff_hunks=hunks, additions=_get(stats, 'additions', parsed.additions if parsed else None),
        deletions=_get(stats, 'deletions', parsed.deletions if parsed else None),
        replacement_count=parsed.replacements if parsed else None, wall_time_ms=prefix.duration_ms,
        request_feedback=parsed.request_feedback if parsed else artifact.request_feedback if artifact else None,
    ), () if parsed else tool.raw_content)


def _web(tool: _Tool) -> _MappedTool | None:
    args = tool.args
    if tool.name == 'search_web':
        result = fmt.parse_search(tool.text)
        query = args.text('Query', 'SearchQuery') or (result.query if result else None)
        if query is None:
            return None
        domain = args.text('Domain')
        normalized = tools.WebSearchArgs(query=query, queries=args.strings('Queries'),
                                         allowed_domains=(domain,) if domain else args.strings('AllowedDomains'),
                                         blocked_domains=args.strings('BlockedDomains'))
        if result:
            prefix = fmt.split_result_prefix(tool.text)[0]
            return _MappedTool(normalized, tools.WebSearchDetail(
                outcome='ok', sources=tuple(tools.WebSource(url=url, title=title or None)
                                            for title, url in result.sources),
                duration_ms=prefix.duration_ms, has_redirect_urls=result.redirects,
            ), _part_text(result.summary))
        outcome = 'missing' if tool.text == fmt.SEARCH_LOST else tool.raw_outcome
        return _MappedTool(normalized, tools.WebSearchDetail(outcome=outcome), tool.raw_content)
    article = fmt.parse_article(tool.text)
    legacy = _get(tool.step.payload, 'read_url_content') if tool.step is not None else None
    document = _get(legacy, 'web_document')
    url = args.text('Url') or _get(legacy, 'url') or (article.source_url or article.url if article else None)
    if not url:
        return None
    normalized = tools.WebFetchArgs(url=url, prompt=args.text('Prompt'))
    if article or document or _get(legacy, 'content_path'):
        saved = article.saved_path if article else _get(legacy, 'content_path')
        content = article.text if article else _get(document, 'text')
        media = _get(document, 'media') or _get(document, 'image')
        return _MappedTool(normalized, tools.WebFetchDetail(
            outcome='ok', resolved_url=article.url if article else _get(legacy, 'resolved_url') or _get(document, 'url'),
            title=article.title if article else _get(document, 'title'), content_mode='saved_file' if saved else 'raw',
            duration_ms=_get(legacy, 'latency_ms'), saved_path=saved,
        ), _part_text(content) + (tool.media.parts((media,)) if media else ()))
    return _MappedTool(normalized, tools.WebFetchDetail(outcome=tool.raw_outcome), tool.raw_content)


def _ask(tool: _Tool) -> _MappedTool | None:
    questions = []
    for item in tool.args.objects('Questions'):
        question = item.text('Question', 'Title')
        if question is None:
            continue
        options = item.strings('Options', 'Choices') or ()
        index = len(questions)
        questions.append(tools.QuestionItem(
            question=question, options=tuple(tools.QuestionOption(label=label) for label in options),
            id=fmt.question_id(index), header=fmt.question_header(index),
            multi_select=item.boolean('IsMultiSelect', 'MultiSelect'),
        ))
    if not questions:
        return None
    args = tools.AskQuestionArgs(questions=tuple(questions))
    asked = fmt.parse_asked(tool.text, [tuple(opt.label for opt in q.options) for q in questions])
    if asked is None and not tool.text and fmt.split_result_prefix(tool.error)[1] == fmt.ASK_TIMEOUT:
        asked = fmt.Asked('timeout')
    if asked is not None:
        return _MappedTool(args, tools.AskQuestionDetail(
            outcome=asked.outcome, free_response=asked.reply, answers=tuple(
                tools.QuestionAnswer(question_index=i, question_id=fmt.question_id(i), selected=item.selected,
                                     free_text=item.free_text or None, skipped=item.skipped)
                for i, item in enumerate(asked.answers) if item is not None)), _part_text(asked.other))
    return _MappedTool(args, tools.AskQuestionDetail(outcome=tool.raw_outcome), tool.raw_content)


def _checklist(tool: _Tool) -> _MappedTool:
    items = []
    for row in tool.args.objects('Steps', 'Items'):
        title = row.text('Title', 'Description', 'Content')
        if title is None:
            continue
        title, marked = fmt.split_step(title)
        status = marked or fmt.step_status(row.text('Status') or 'pending', native=False)
        if status in ('pending', 'in_progress', 'completed', 'skipped', 'failed'):
            items.append(tools.ChecklistItem(title=title, status=status, active_form=row.text('ActiveForm')))
    normalized = tools.UpdateChecklistArgs(items=tuple(items), explanation=tool.args.text('Explanation'))
    ok = fmt.split_result_prefix(tool.text)[1] == fmt.STEPS_UPDATED
    return _MappedTool(normalized, tools.UpdateChecklistDetail(outcome='ok' if ok else tool.raw_outcome),
                       () if ok else tool.raw_content)


def _plan(tool: _Tool) -> _MappedTool:
    args = tool.args
    allowed = args.get('AllowedPrompts')
    allowed = tuple(item for item in allowed if isinstance(item, dict)
                    and all(isinstance(value, str) for value in item.values())) if isinstance(allowed, list) else None
    normalized = tools.PlanModeArgs(action='enter' if tool.name == 'enter_plan_mode' else 'exit',
                                   plan=args.text('Plan'), file_path=args.text('PlanFile', 'FilePath', 'Path'),
                                   reason=args.text('Reason'), allowed_prompts=allowed)
    outcome = fmt.parse_plan_result(tool.text)
    return _MappedTool(normalized, tools.PlanModeDetail(outcome=outcome or tool.raw_outcome),
                       () if outcome else tool.raw_content)


def _subagent(tool: _Tool) -> _MappedTool | None:
    args = tool.args
    text = fmt.split_result_prefix(tool.text)[1]
    if tool.name == 'invoke_subagent':
        role = args.text('Role', 'Name')
        normalized = tools.SpawnAgentArgs(
            prompt=args.text('Prompt', 'Task'), label=args.text('Description', 'Label'), name=role,
            agent_type=args.text('TypeName', 'Type', 'AgentType', 'SubagentType'), model=args.text('Model'),
            background=True, count=args.integer('Count'), fork_context=args.boolean('Fork'),
            isolation={'inherit': 'none', 'branch': 'worktree', 'share': 'shared'}.get(args.text('Workspace')),
        )
        spawned = fmt.parse_spawned(text)
        if spawned is not None:
            agents = tuple(tools.SpawnedAgent(
                agent_id=agent.conversation_id,
                name=fmt.worker_role(role, i + 1, len(spawned)) if role and len(spawned) > 1 else role,
                output_file_path=_local_path(agent.log_uri),
                workspace_paths=tuple(_local_path(uri) or uri for uri in agent.workspace_uris) or None,
            ) for i, agent in enumerate(spawned))
            return _MappedTool(normalized, tools.SpawnAgentDetail(outcome='launched', agents=agents))
        return _MappedTool(normalized, tools.SpawnAgentDetail(outcome=tool.raw_outcome), tool.raw_content)
    if tool.name == 'send_message':
        to = args.text('Recipient', 'To', 'Role', 'ConversationId')
        normalized = tools.SendAgentMessageArgs(
            to=to if to != '@children' else None, broadcast='children' if to == '@children' else None,
            message=args.text('Message', 'Content'), summary=args.text('Summary'), wake=args.boolean('Wake'),
            interrupt=args.boolean('Interrupt'),
        )
        if delivery := fmt.parse_delivery(text):
            return _MappedTool(normalized, tools.SendAgentMessageDetail(
                outcome='partial' if delivery.failed and delivery.recipients else 'failed' if delivery.failed else 'sent',
                recipient=tools.AgentRecipient(name=delivery.recipients[0]) if not delivery.broadcast else None,
                delivered_to=delivery.recipients if delivery.broadcast else None,
                failed_to=tuple(name for name, _ in delivery.failed) or None,
            ))
        return _MappedTool(normalized, tools.SendAgentMessageDetail(outcome=tool.raw_outcome), tool.raw_content)
    if tool.name == 'define_subagent':
        defined = fmt.parse_defined(text)
        normalized = tools.DefineAgentTypeArgs(
            name=args.text('Name', 'Type') or defined, description=args.text('Description'),
            system_prompt=args.text('SystemPrompt'), enable_write_tools=args.boolean('EnableWriteTools'),
            enable_subagent_tools=args.boolean('EnableSubagentTools'), enable_mcp_tools=args.boolean('EnableMcpTools'),
        )
        return _MappedTool(normalized, tools.DefineAgentTypeDetail(
            outcome='defined' if defined else tool.raw_outcome,
            compiled_config=_native(tool.payload, 'agy-any-v1') if tool.media.include else None,
        ), () if defined else tool.raw_content)
    action = args.text('Action')
    if action in ('list', 'list_peers'):
        normalized = tools.ListAgentsArgs(scope='peers' if action == 'list_peers' else 'children')
        listing = fmt.parse_subagents(text)
        if listing is not None:
            return _MappedTool(normalized, tools.ListAgentsDetail(outcome='ok', agents=tuple(
                tools.AgentRecord(id=row.conversation_id, name=row.role or None, type=row.type or None,
                                  state=row.state or None, state_detail=row.state_detail or None,
                                  last_activity_at=row.last_step_at or None, transcript_path=_local_path(row.transcript))
                for row in listing.rows)))
        return _MappedTool(normalized, tools.ListAgentsDetail(outcome=tool.raw_outcome), tool.raw_content)
    if action in ('kill', 'kill_all'):
        target = args.text('Role', 'Target', 'ConversationId', 'Agent')
        targets = args.strings('ConversationIds', 'Roles', 'Targets') or ((target,) if target else ())
        normalized = tools.StopAgentArgs(targets=targets, all=action == 'kill_all', mode='stop')
        killed = fmt.parse_subagents_killed(text)
        if killed is not None:
            return _MappedTool(normalized, tools.StopAgentDetail(
                outcome='stopped' if killed else 'none_active', stopped_count=len(killed), stopped_names=killed))
        if partly := fmt.parse_partly_done(tool.error):
            return _MappedTool(normalized, tools.StopAgentDetail(
                outcome='partial', stopped_count=len(partly[1]), stopped_names=partly[1]), _part_text(partly[0]))
        return _MappedTool(normalized, tools.StopAgentDetail(outcome=tool.raw_outcome), tool.raw_content)
    return None


def _mcp(tool: _Tool) -> _MappedTool:
    args = tool.args
    server = args.text('Server', 'ServerName')
    env = args.text('EnvironmentId')
    if tool.name == 'list_resources':
        normalized = tools.McpListResourcesArgs(server=server, cursor=args.text('Cursor'), environment_id=env)
        resources = fmt.parse_resources(tool.text)
        if resources is None:
            return _MappedTool(normalized, tools.McpListResourcesDetail(outcome=tool.raw_outcome), tool.raw_content)
        return _MappedTool(normalized, tools.McpListResourcesDetail(outcome='ok', resources=tuple(
            tools.McpResourceInfo(server=server, uri=item.uri, name=item.name or None,
                                  description=item.description or None, mime_type=item.mime_type or None)
            for item in resources)))
    if tool.name == 'read_resource':
        normalized = tools.McpReadResourceArgs(server=server, uri=args.text('Uri', 'ResourceUri'), environment_id=env)
        resources = fmt.parse_resource(tool.text)
        if resources is None:
            return _MappedTool(normalized, tools.McpReadResourceDetail(outcome=tool.raw_outcome), tool.raw_content)
        content = tuple(tool.media.resource(item) for item in resources)
        return _MappedTool(normalized, tools.McpReadResourceDetail(outcome='ok'), content + tool.result_media)
    indirect = tool.name == 'call_mcp_tool'
    if indirect:
        name = args.text('Tool', 'ToolName', 'Name')
        arguments = args.get('Arguments', 'ToolArguments', 'Input', 'ArgumentsJson')
    else:
        server, name = fmt.parse_mcp_name(tool.name, tool.servers) or (None, tool.name)
        arguments = args.raw
    raw = arguments if isinstance(arguments, str) else None
    if isinstance(arguments, str):
        arguments = _json(arguments)
    parsed_dict = arguments if isinstance(arguments, dict) else None
    normalized = tools.McpCallArgs(server=server, tool=name, environment_id=env, indirect=indirect,
                                    arguments=parsed_dict, raw_arguments=None if parsed_dict is not None else raw)
    parsed = fmt.parse_mcp(tool.text, tool.error)
    return _MappedTool(normalized, tools.McpCallDetail(
        outcome=parsed.outcome, truncated=True if parsed.cut else None, saved_path=parsed.saved_uri,
        original_size=parsed.cut.total_bytes if parsed.cut else None,
        task_id=parsed.background.task_id if parsed.background else None,
        log_path=parsed.background.log_uri if parsed.background else None,
    ), _mcp_parts(tool.media, parsed) + tool.result_media)


def _mcp_parts(media: _Media, parsed: fmt.McpText) -> tuple[nt.Part, ...]:
    items = parsed.items
    marker = _cut_marker(parsed.cut)
    if marker and not any(marker in item.text.splitlines() for item in items):
        preview = '\n'.join(part for part in (parsed.cut.head, marker, parsed.cut.tail) if part)
        items = fmt.parse_mcp(preview).items
    content = []
    for item in items:
        if item.uri:
            content.append(media.attachment(path=item.uri))
        else:
            content.extend(_part_text(item.text))
    return tuple(content)


def _schedule(tool: _Tool) -> _MappedTool | None:
    args = tool.args
    prompt = args.text('Prompt', 'Message')
    if prompt is None:
        return None
    cron = args.text('Cron', 'CronExpression')
    normalized = tools.SchedulePromptArgs(
        prompt=prompt, cron=cron, delay_seconds=args.integer('DurationSeconds', 'DelaySeconds', 'Seconds', 'Delay'),
        recurring=True if cron else None, max_iterations=args.integer('MaxIterations'),
        end_early_on=args.text('TimerCondition', 'EndEarlyOn', 'Condition'), outlive_task=args.boolean('IsDaemon', 'OutliveTask'),
        exact_timing=args.boolean('ExactTiming'), reason=args.text('Reason'), quiet=args.boolean('Quiet'),
        replaces=args.text('Replaces'),
    )
    result = fmt.parse_scheduled(tool.text)
    if result is not None and result.mode == 'timer' and result.outcome == 'fired' and result.task_id is None:
        if tool.status != Status.DONE or cron or not _task_id(tool.step):
            result = None
    if result is None:
        return _MappedTool(normalized, tools.SchedulePromptDetail(outcome=tool.raw_outcome), tool.raw_content)
    return _MappedTool(normalized, tools.SchedulePromptDetail(
        outcome=result.outcome, schedule_id=result.task_id or _task_id(tool.step),
        human_schedule=fmt.cron_in_words(cron) if cron else None,
        clamped_delay_seconds=result.delay_seconds, iterations=result.iterations,
        cancelled_by=result.cancelled_by, log_path=result.background.log_uri if result.background else None,
    ), _part_text(result.note))


def _wait(tool: _Tool) -> _MappedTool | None:
    args = tool.args
    duration = (args.integer('DurationMs', 'Milliseconds') if tool.name == 'wait'
                else fmt.LEGACY_WAIT_TOOLS['wait_5_seconds'])
    if duration is None and (seconds := args.integer('DurationSeconds', 'Seconds')) is not None:
        duration = seconds * 1000
    if duration is None:
        return None
    scheduled = fmt.parse_scheduled(tool.text)
    interrupted = tool.interruption is not None or scheduled is not None and scheduled.outcome.startswith('cancelled')
    completed = not interrupted and not tool.failure and tool.text == fmt.LEGACY_WAIT
    return _MappedTool(tools.PauseArgs(duration_ms=duration), tools.PauseDetail(
        outcome='interrupted' if interrupted else 'completed' if completed else tool.raw_outcome,
        duration_ms=duration if completed else None,
    ), () if completed or interrupted else tool.raw_content)


def _memory(tool: _Tool) -> _MappedTool:
    args = tool.args
    text = fmt.split_result_prefix(tool.text)[1]
    path = args.text('Path', 'DocumentPath')
    store = args.text('Scope', 'Store')
    failure = fmt.parse_memory_error(tool.error)
    if tool.name == 'memory_read':
        normalized = tools.MemoryReadArgs(path=path, store=store, start_line=args.integer('StartLine'),
                                         max_lines=args.integer('MaxLines'))
        record = fmt.parse_memory_read(text)
        if record:
            return _MappedTool(normalized, tools.MemoryReadDetail(
                outcome='ok', version=record.etag or None, updated_at=record.updated or None, store_kind=record.scope,
                size_bytes=record.size_bytes, line_count=record.line_count, doc_type=record.type or None,
                description=record.description or None, pinned=record.pinned,
            ), _part_text(record.content))
        outcome = failure.outcome if failure and failure.outcome in ('not_found', 'refused') else tool.raw_outcome
        return _MappedTool(normalized, tools.MemoryReadDetail(outcome=outcome), tool.raw_content)
    if tool.name == 'memory_write':
        mode = args.text('Mode', 'Operation', 'Op')
        normalized = tools.MemoryWriteArgs(
            path=path, store=store, mode=mode if mode in ('create', 'overwrite', 'patch') else None,
            content=args.text('Content'), old_text=args.text('OldText', 'Target'),
            new_text=args.text('NewText', 'Replacement'), expected_version=args.text('ExpectedVersion', 'ExpectedEtag', 'Etag'),
            description=args.text('Description'), doc_type=args.text('Type', 'DocType'),
        )
        record = fmt.parse_memory_write(text)
        if record:
            return _MappedTool(normalized, tools.MemoryWriteDetail(
                outcome='created' if record.op == 'create' else 'updated', version=record.etag or None,
                size_bytes=record.size_bytes, line_count=record.line_count,
                added_lines=record.added_lines, removed_lines=record.removed_lines,
            ))
        outcome = ('missing' if failure.outcome == 'not_found' else failure.outcome) if failure else tool.raw_outcome
        return _MappedTool(normalized, tools.MemoryWriteDetail(
            outcome=outcome, current_version=failure.current_etag if failure else None), tool.raw_content)
    if tool.name == 'memory_delete':
        deleted = fmt.parse_memory_delete(text)
        normalized = tools.MemoryDeleteArgs(path=path or deleted, store=store, reason=args.text('Reason'),
                                            expected_version=args.text('ExpectedVersion', 'ExpectedEtag', 'Etag'))
        return _MappedTool(normalized, tools.MemoryDeleteDetail(outcome='deleted' if deleted else tool.raw_outcome),
                           () if deleted else tool.raw_content)
    matches = fmt.parse_memory_search(text)
    if fmt.lists_memories(args.raw if isinstance(args.raw, dict) else {}):
        normalized = tools.MemoryListArgs(path=path, store=store, limit=args.integer('Limit'), cursor=args.text('Cursor'))
        return _MappedTool(normalized, tools.MemoryListDetail(
            outcome='ok' if matches is not None else tool.raw_outcome,
            entries=tuple(tools.MemoryListEntry(path=match.path, kind=match.type or None) for match in matches or ()),
        ), () if matches is not None else tool.raw_content)
    query = args.text('Query')
    normalized = tools.MemorySearchArgs(
        queries=args.strings('Queries') or ((query,) if query else None), path=path, store=store,
        doc_type=args.text('Type', 'DocType'), limit=args.integer('Limit'), match_mode=args.text('MatchMode'),
        context_lines=args.integer('ContextLines'), case_sensitive=args.boolean('CaseSensitive'),
        normalized=args.boolean('Normalized'), cursor=args.text('Cursor'),
    )
    return _MappedTool(normalized, tools.MemorySearchDetail(
        outcome='ok' if matches is not None else tool.raw_outcome, matches=tuple(
            tools.MemoryMatch(path=match.path, store=match.scope, text=match.snippet or None,
                              doc_type=match.type or None, description=match.description or None, score=match.score)
            for match in matches or ()),
    ), () if matches is not None else tool.raw_content)


def _image(tool: _Tool) -> _MappedTool:
    args = tool.args
    normalized = tools.GenerateImageArgs(
        prompt=args.text('Prompt'), reference_image_paths=args.strings('ReferenceImagePaths', 'ImagePaths'),
        name=args.text('Name', 'ImageName', 'Filename'), aspect_ratio=args.text('AspectRatio'),
        transparent_background=args.boolean('TransparentBackground'), include_recent_images=args.integer('IncludeRecentImages'),
        animated=args.boolean('Animated'),
    )
    paths = fmt.parse_image(tool.text)
    media = tool.result_media or tuple(tool.media.attachment(path=path, mime=mimetypes.guess_type(path)[0] or 'image/png')
                                      for path in paths or ())
    if paths is not None or media and not tool.failure:
        return _MappedTool(normalized, tools.GenerateImageDetail(outcome='ok', saved_paths=paths), media)
    return _MappedTool(normalized, tools.GenerateImageDetail(outcome=tool.raw_outcome), tool.raw_content)


def _workflow(tool: _Tool) -> _MappedTool:
    args = tool.args
    normalized = tools.RunWorkflowArgs(
        script=args.text('Script', 'Code'), script_path=args.text('ScriptPath', 'Path', 'WorkflowPath'),
        language='python', name=args.text('Name'), args=args.get('Args', 'Arguments'),
        resume_run_id=args.text('ResumeRunId', 'RunId'), working_dir=args.text('WorkingDir', 'Cwd'),
        description=args.text('Description'), wait_ms_before_async=args.integer('WaitMsBeforeAsync'),
    )
    if run := fmt.parse_workflow(tool.text):
        return _MappedTool(normalized, tools.RunWorkflowDetail(
            outcome='completed', summary=run.calls or None, script_path=normalized.script_path),
            _part_text(run.output) + tool.result_media)
    if task := fmt.parse_background(tool.text):
        return _MappedTool(normalized, tools.RunWorkflowDetail(outcome='started', task_id=task.task_id),
                           _part_text(task.output))
    return _MappedTool(normalized, tools.RunWorkflowDetail(outcome=tool.raw_outcome), tool.raw_content)


def _structured_output(tool: _Tool) -> _MappedTool:
    value = tool.args.raw
    if tool.step is not None and tool.step.kind == StepType.FINISH:
        value = _legacy(tool.step).arguments.get('output', value)
    ok = fmt.split_result_prefix(tool.text)[1] == fmt.FINISHED
    return _MappedTool(tools.StructuredOutputArgs(output=value),
                       tools.StructuredOutputDetail(outcome='ok' if ok else tool.raw_outcome),
                       () if ok else tool.raw_content)


_MAPPERS = {
    'run_command': _shell, 'grep_search': _shell, 'find_by_name': _shell, 'list_dir': _shell, 'sed_file': _shell,
    'manage_task': _manage_task, 'read_file': _read_file, 'write_file': _edit_file, 'edit_file': _edit_file,
    'search_web': _web, 'read_url_content': _web, 'ask_question': _ask, 'update_steps': _checklist,
    'enter_plan_mode': _plan, 'exit_plan_mode': _plan, 'invoke_subagent': _subagent, 'send_message': _subagent,
    'manage_subagents': _subagent, 'define_subagent': _subagent, 'list_resources': _mcp, 'read_resource': _mcp,
    'call_mcp_tool': _mcp, 'schedule': _schedule, 'wait': _wait, 'wait_5_seconds': _wait,
    'memory_read': _memory, 'memory_write': _memory, 'memory_delete': _memory, 'memory_search': _memory,
    'generate_image': _image, 'run_workflow': _workflow, 'finish': _structured_output,
}


def _task_id(step: _Step | None) -> str | None:
    if step is None:
        return None
    task = step.row.decode_task_details() or _get(step.payload, 'task_details')
    return _get(task, 'id')


def _tool_entries(pair: _Pair, media: _Media, schedules: dict[str, int],
                  servers: tuple[str, ...], *,
                  logged: Mapping[str, Any] | None = None) -> tuple[nt.ToolCall, nt.ToolResult | None]:
    try:
        native = _Tool(pair, media, schedules, servers, logged=logged)
        mapper = _MAPPERS.get(native.name)
        if mapper is None and fmt.parse_mcp_name(native.name, servers):
            mapper = _mcp
        mapped = mapper(native) if mapper else None
    except proto.InvalidProto as error:
        raise db.Unreadable(f'Invalid Antigravity tool payload at {pair.result_step.ref if pair.result_step else pair.call_step.ref}') from error

    raw_call = _native(pair.native_call, 'agy-tool-call-v1') if media.include and not pair.recovered else None
    raw_result = pair.result_step.native if pair.result_step else None
    if mapped is None:
        mapped = _MappedTool(
            tools.OtherToolArgs(name=native.name, arguments=native.args.raw, native=raw_call),
            tools.OtherToolDetail(outcome='error' if native.failure else 'ok', native=raw_result),
            native.raw_content,
        )
        raw_call = None
        if not native.interruption or native.status not in _HIDDEN_OUTPUT:
            raw_result = None
    call = nt.ToolCall(call_id=pair.call_id, arguments=mapped.args, unanswered=pair.result_step is None, native=raw_call)
    if pair.result_step is None:
        return call, None

    detail, content = mapped.detail, mapped.content
    if native.legacy_rejected:
        detail, content = None, ()
    elif native.status in _HIDDEN_OUTPUT:
        partial = native.partial_content()
        if native.interruption:
            detail, content = None, partial
        else:
            content += partial
    result = nt.ToolResult(call_id=call.call_id, tool=call.tool, detail=detail, content=content,
                           interruption=native.interruption, native=raw_result)
    return call, result


def _generation_model_index(snapshot: db.Database) -> dict[int, set[tuple[str, str | None]]]:
    index: dict[int, set[tuple[str, str | None]]] = defaultdict(set)
    for row in snapshot.gen_metadata():
        if row.data is None:
            continue
        try:
            record = proto.CortexStepGeneratorMetadata.parse(row.data)
            name = _get(record.get('chat_model'), 'response_model')
        except proto.InvalidProto:
            # Generation records are optional provenance for an already decoded step.
            continue
        if name is None or not models.split_model_effort(name)[0]:
            continue
        execution = record.get('execution_id')
        for step_index in record.get('step_indices'):
            index[step_index].add((name.strip(), execution))
    return index


def _generation_models(snapshot: db.Database, steps: list[_Step], *,
                       index: Mapping[int, set[tuple[str, str | None]]] | None = None) -> dict[int, str]:
    executions = {step.row.idx: _get(step.meta, 'execution_id')
                  for step in steps if step.kind == StepType.PLANNER_RESPONSE}
    if not executions:
        return {}
    if index is None:
        index = _generation_model_index(snapshot)
    resolved = {}
    for step_index, execution in executions.items():
        names = {name for name, owner in index.get(step_index, ())
                 if not execution or not owner or execution == owner}
        if len(names) == 1:
            resolved[step_index] = next(iter(names))
    return resolved


def _reply_metadata(step: _Step, generation_model: str | None) -> tuple[
    str | None, str | None, str | None, nt.TokenUsage | None,
]:
    usage = _get(step.meta, 'model_usage')
    info = _get(step.meta, 'model_info')
    ident = _get(step.meta, 'generator_model') or _get(usage, 'model') or _get(info, 'model_id')
    model, effort = models.split_model_effort(
        generation_model or _get(info, 'model_name') or _get(info, 'chat_model_name') or (str(ident) if ident else None)
    )
    provider_id = _get(usage, 'api_provider') or _get(info, 'api_provider')
    provider = _PROVIDERS.get(provider_id, str(provider_id)) if provider_id else None
    uncached = _get(usage, 'input_tokens')
    cached = _get(usage, 'cache_read_tokens')
    cache_write = _get(usage, 'cache_write_tokens')
    counters = {
        'input_tokens': uncached + (cached or 0) + (cache_write or 0) if uncached is not None else None,
        'output_tokens': _get(usage, 'output_tokens'),
        'cached_input_tokens': cached,
        'cache_write_tokens': cache_write,
        'reasoning_tokens': _get(usage, 'thinking_output_tokens'),
        'cost_usd': _nonnegative(_get(step.meta, 'model_cost')),
    }
    return model, effort, provider, nt.TokenUsage(**counters) if any(v is not None for v in counters.values()) else None


def _thinking(response: proto.Message, model: str | None, provider: str | None,
              account: str | None) -> nt.Thinking | None:
    text = response.get('thinking') or response.get('raw_thinking')
    redacted = response.get('thinking_redacted', False)
    bits = b''.join(item.raw for item in response.fields if item.number in (4, 5, 11, 14, 16))
    if text is not None or redacted or bits:
        return nt.Thinking(text=text, redacted=redacted, opaque=_opaque(
            bits or None, 'agy-thinking-v1', model=model, provider=provider, account=account))
    return None


@dataclass
class _Turn:
    id: str
    kind: nt.TurnKind
    source: nt.TurnSource
    started_at: str | None
    entries: list[tuple[int, nt.Entry]] = field(default_factory=list)
    end_state: nt.TurnEndState | None = None
    end_reason: str | None = None
    ended_at: str | None = None
    model: str | None = None
    effort: str | None = None
    usage: dict[str, int | float] = field(default_factory=dict)
    has_assistant: bool = False
    compacted: bool = False

    def normalized(self, checkpoint: int) -> nt.Turn:
        entries = tuple(
            replace(entry, in_context=False) if index < checkpoint else entry
            for index, entry in self.entries
        )
        return nt.Turn(
            id=self.id, kind=self.kind, entries=entries, source=self.source, source_harness='agy',
            source_format=_FORMAT, started_at=self.started_at, ended_at=self.ended_at, end_state=self.end_state,
            end_reason=self.end_reason, model=self.model, effort=self.effort,
            usage=nt.TokenUsage(**self.usage) if self.usage else None,
            in_context=any(entry.in_context for entry in entries),
        )

    def end(self, step: _Step, state: nt.TurnEndState | None, reason: str | None = None) -> None:
        self.end_state = state
        self.ended_at = step.ended_at if state else None
        self.end_reason = reason if state else None

    def add_usage(self, usage: nt.TokenUsage | None) -> None:
        if usage is None:
            return
        for key, value in vars(usage).items():
            if value is not None:
                self.usage[key] = self.usage.get(key, 0) + value


def _prompt_parts(text: str, media: tuple[nt.Part, ...]) -> tuple[nt.Part, ...]:
    files = iter(media)
    return tuple(next(files) if item is None else nt.TextPart(text=item)
                 for item in fmt.prompt_parts(text, len(media)))


def _scope_entries(value: proto.Message, response: str, trailing: str) -> list[nt.EntryBody]:
    bodies = []
    for item in value.get('items'):
        scope = item.get('item')
        if scope is None:
            continue
        if slash := scope.get('slash_command'):
            info = slash.get('info')
            if name := _get(info, 'name'):
                name = name.removeprefix('/')
                supplied = _map_entries(slash, 'argument_values')
                words = response.split(maxsplit=1)
                args = supplied.get('args') if supplied else None
                if args is None:
                    args = ' '.join(words[1:]) if words and words[0] == f'/{name}' else trailing or (
                        fmt.goal_text(response) if name == 'goal' and response else None
                    )
                bodies.append(nt.UserCommand(name=name, args=args or None, expansion=info.get('model_facing_text'),
                                             model_saw=True))
        for field, kind in (('mcp_prompt', 'mcp_prompt'), ('recipe', 'recipe')):
            part = scope.get(field)
            if part is None:
                continue
            if field == 'recipe':
                text = part.get('system_prompt')
            else:
                text = '\n'.join(message.get('text') for message in part.get('messages') if message.get('text'))
            bodies.append(nt.SessionContext(kind=kind, text=text or None))
    return bodies


def _settings_note(before: bytes | None, after: bytes) -> nt.HarnessNote:
    old, new = (proto.decode_fields(value or b'') for value in (before, after))
    labels = {6: 'apply_model_default_override', 8: 'split_dynamic_prompt_sections',
              10: 'use_db_trajectory', 12: 'dynamic_workspace_uris'}
    changes = []
    for number, name in labels.items():
        previous = tuple(item.value for item in old if item.number == number)
        current = tuple(item.value for item in new if item.number == number)
        if previous != current:
            def display(values):
                return ', '.join(item.decode('utf-8', errors='replace') if isinstance(item, bytes)
                                 else str(bool(item)).lower() for item in values)
            changes.append((name, display(previous), display(current)))
    text = fmt.build_settings_change(changes) if changes else 'Antigravity conversation settings changed.'
    return nt.HarnessNote(content=_part_text(text), topic='settings_change')


def _message_priority(message: proto.Message | None) -> str | None:
    priority = _get(message, 'priority')
    return _MESSAGE_PRIORITIES.get(priority, str(priority)) if priority is not None else None


def _mv2_delivery(
    text: str, note: fmt.SystemNote, event: str, message: proto.Message | None,
) -> tuple[tuple[str, ...], bool]:
    """Return the native delivery text and whether it always starts a turn."""
    if event == 'goal_stop' or note.kind == 'goal':
        return (), False
    row = {'type': 'SYSTEM_MESSAGE', 'content': text}
    if stop := storage._extracted_candidates(row, route='stop-hook'):
        if note.kind == 'hook' and note.hook_event == 'Stop':
            stop = (note.text,)
        return stop, True
    envelope = note.envelope
    if envelope and storage._is_agentapi_envelope(envelope.sender, envelope.priority, envelope.content):
        return (envelope.content,), False
    if bodies := storage._extracted_candidates(row, route='agentapi'):
        return bodies, False
    # The DB also carries agent-message provenance outside the rendered envelope.
    if envelope is None and note.kind == 'note' and event in ('', 'agent_message', 'agentapi'):
        body = _get(message, 'content') or note.text
        if body and storage._is_agentapi_envelope(_get(message, 'sender'), _message_priority(message), body):
            return (body,), False
    return (), False



def _user_source(step: _Step) -> nt.TurnSource:
    source = _get(step.meta, 'source')
    if source == Source.SYSTEM_SDK:
        return 'mv2'
    return 'person' if source in (None, Source.UNSPECIFIED, Source.USER_EXPLICIT) else 'harness'


@dataclass(frozen=True)
class _SystemEvent:
    event: str
    message: proto.Message | None
    note: fmt.SystemNote
    delivery: tuple[str, ...]
    stop_hook: bool
    source: nt.TurnSource


def _system_event(step: _Step, value: proto.Message) -> _SystemEvent:
    event = value.get('event_type', '')
    render = value.get('render_info') or step.row.decode_render_info()
    message = value.get('agent_message')
    text = value.get('message', '')
    if not text and _get(message, 'sender'):
        text = fmt.build_envelope(fmt.Envelope(message.get('sender'), message.get('content', ''),
                                               priority=_message_priority(message),
                                               sent_at=_timestamp(message.get('timestamp'))))
    note = fmt.parse_system_message(text, event, _get(render, 'title', ''))
    delivery, stop_hook = _mv2_delivery(text, note, event, message)
    envelope = note.envelope
    source: nt.TurnSource = 'harness'
    if delivery:
        source = 'mv2'
    elif note.kind in ('task_notice', 'still_running'):
        source = 'task_notice'
    elif note.kind == 'scheduled_prompt':
        source = 'schedule'
    elif note.kind == 'agent_message' or event == 'agent_message' and (
        (envelope.sender if envelope else _get(message, 'sender')) != 'system'
    ):
        source = 'agent'
    return _SystemEvent(event, message, note, delivery, stop_hook, source)

_LOGGED_SYSTEM_MESSAGE = re.compile(
    r'The following is a <SYSTEM_MESSAGE> not actually sent by the user\.[^\n]*\n\n'
    r'<SYSTEM_MESSAGE>\n(?P<text>.*)\n</SYSTEM_MESSAGE>\s*',
    re.DOTALL,
)
_CLEARED_LOST = 'cleared step payload recovered without native payload, thinking, or full tool data'


def _logged_text(doc: Mapping[str, Any] | None) -> str:
    if not isinstance(doc, Mapping):
        return ''
    for key in ('content', 'response', 'text'):
        if value := _logged_string(doc.get(key)):
            return value
    return ''


class _Reader:
    def __init__(self, steps: list[_Step], media: _Media, cwd: str | None, servers: tuple[str, ...], account: str | None,
                 complete: bool, generation_models: Mapping[int, str], *, prior: tuple[_Pair, ...] = (),
                 checkpoint_indices: Callable[[int, int], Iterable[int]] | None = None,
                 cleared_log: Mapping[int, Mapping[str, Any]] | None = None,
                 competing_result: Callable[[_Pair], bool] | None = None,
                 following_tools: Callable[[int], Sequence[_ToolTarget]] | None = None,
                 allocated_ids: set[str] | None = None):
        self.steps = steps
        self.media = media
        self.cwd = cwd
        self.account = account
        self.complete = complete
        self.generation_models = generation_models
        self.turns: list[_Turn] = []
        self.current: _Turn | None = None
        self.calls, self.results = _pair_steps(steps, prior, competing_result=competing_result,
                                               cleared_log=cleared_log, following_tools=following_tools,
                                               allocated_ids=allocated_ids)
        self.checkpoint = -1
        self.checkpoint_indices = checkpoint_indices
        self.cleared_log = cleared_log or {}
        self.title: str | None = None
        self.schedules: dict[str, int] = {}
        self.tasks: dict[str, tuple[str, nt.TaskKind]] = {}
        learned_servers = set(servers)
        for pair in self.results.values():
            if pair.abandoned:
                continue
            step = pair.result_step
            name = _tool_name(pair)
            if name == 'schedule':
                recovered = _logged_result(step, self._cleared_log(step))
                raw_text = recovered[1] if recovered is not None else _get(step.result, 'result', '')
                schedule = fmt.parse_scheduled(raw_text)
                task_id = (schedule.task_id if schedule else None) or _task_id(step)
                if task_id is not None:
                    self.schedules[task_id] = step.row.idx
            if name in ('call_mcp_tool', 'list_resources', 'read_resource'):
                args = _Args(_json(_get(pair.native_call, 'arguments_json')))
                if server := args.text('Server', 'ServerName'):
                    learned_servers.add(server)
        self.servers = tuple(sorted(learned_servers))

    def _start(self, step: _Step, source: nt.TurnSource, kind: nt.TurnKind) -> _Turn:
        previous = self.current
        if previous is not None and previous.end_state is None and previous.has_assistant:
            previous.end_state = 'interrupted'
            previous.end_reason = 'newer_turn'
            previous.ended_at = step.at
        self.current = _Turn(step.ref, kind, source, step.at)
        self.turns.append(self.current)
        return self.current

    def _turn(self, step: _Step) -> _Turn:
        return self.current or self._start(step, 'harness', 'preamble')

    def _add(self, step: _Step, bodies: list[tuple[nt.EntryBody, nt.Role]], *,
             turn: _Turn | None = None, native: bool = True, usage: nt.TokenUsage | None = None,
             model: str | None = None, effort: str | None = None, stop: str | None = None,
             abandoned: bool = False) -> None:
        if not bodies:
            return
        target = turn if turn is not None else self._turn(step)
        indexed = len(bodies) > 1 or step.kind == StepType.PLANNER_RESPONSE
        for index, (body, role) in enumerate(bodies):
            target.has_assistant |= role == 'assistant' and not abandoned
            target.entries.append((step.row.idx, nt.Entry(
                body=body, role=role, ref=step.ref, part_index=index if indexed else None,
                group_id=step.ref if indexed else None, cursor=step.ref, at=step.at, working_dir=self.cwd,
                model=model, effort=effort, stop=stop, usage=usage if index == 0 else None,
                native=step.native if native and index == 0 else None, abandoned=abandoned, in_context=not abandoned,
            )))

    def _open_turn(self) -> bool:
        return (self.current is not None and self.current.kind != 'preamble'
                and self.current.end_state is None and not self.current.compacted)

    def _cleared_log(self, step: _Step | None) -> Mapping[str, Any] | None:
        return self.cleared_log.get(step.row.idx) if step is not None and step.status == Status.CLEARED else None

    def _ended_as(self, step: _Step) -> int:
        """How a step ended. A cleared one no longer says, but its log line does."""
        return _ended_status(step.status, self._cleared_log(step))

    def _lose_cleared(self) -> None:
        self.media.lost.append(_CLEARED_LOST)

    def _user(self, step: _Step) -> None:
        value = _get(step.payload, 'user_input')
        if value is None:
            logged_text = _logged_text(self._cleared_log(step))
            if not logged_text:
                return
            value = proto.CortexStepUserInput.build(user_response=logged_text)
            self._lose_cleared()
        source = _user_source(step)
        response = value.get('user_response') or value.get('query') or ''
        items = ''.join(item.get('text', '') for item in value.get('items'))
        scoped = _scope_entries(value, response, items)
        command = any(isinstance(body, nt.UserCommand) for body in scoped)
        new_turn = source == 'person' or not self._open_turn()
        if new_turn:
            self._start(step, source, 'prompt')
        bodies: list[tuple[nt.EntryBody, nt.Role]] = [
            (body, 'user' if isinstance(body, nt.UserCommand) else 'harness') for body in scoped
        ]
        media = self.media.parts(value.get('media') or value.get('images'))
        text = items if command else response or items
        if text or media or not bodies:
            bodies.append((nt.Prompt(parts=_prompt_parts(text, media), source=source, started_turn=new_turn), 'user'))
        if (active := value.get('active_user_state')) is not None:
            context = _opaque(active, 'agy-user-state-v1') if self.media.include else None
            bodies.append((nt.SessionContext(kind='active_user_state', opaque=context), 'harness'))
        config, previous = value.get('user_config'), value.get('last_user_config')
        if config is not None and previous is not None and config != previous:
            bodies.append((_settings_note(previous, config), 'harness'))
        self._add(step, bodies)

    def _planner(self, step: _Step) -> None:
        response = _get(step.payload, 'planner_response')
        if response is None and step.status != Status.CLEARED:
            return
        model, effort, provider, usage = _reply_metadata(step, self.generation_models.get(step.row.idx))
        bodies: list[tuple[nt.EntryBody, nt.Role]] = []
        text = ''
        media: tuple[nt.Part, ...] = ()
        stop = None
        if response is not None:
            if reasoning := _thinking(response, model, provider, self.account):
                bodies.append((reasoning, 'assistant'))
            text = response.get('response') or ''
            media = self.media.parts(response.get('media'))
            if text or media:
                bodies.append((nt.Text(parts=_part_text(text) + media), 'assistant'))
            stop = response.get('stop_reason')
        logged_text = ''
        logged = self._cleared_log(step) if step.status == Status.CLEARED else None
        logged_tools = bool(isinstance(logged, Mapping) and isinstance(logged.get('tool_calls'), list)
                            and logged['tool_calls'])
        if step.status == Status.CLEARED and not bodies:
            logged_text = _logged_text(logged)
            if logged_text:
                bodies.append((nt.Text(parts=_part_text(logged_text)), 'assistant'))
        turn = self._turn(step)
        pairs = self.calls.get(step.row.idx, ())
        for pair in pairs:
            # Beyond an in-flight row, the prefix cannot prove that a result is absent.
            if pair.result_step is None and not self.complete:
                continue
            call, pair.result = _tool_entries(pair, self.media, self.schedules, self.servers,
                                              logged=self._cleared_log(pair.result_step))
            pair.resolved_call = call
            pair.turn = turn
            pair.part = len(bodies)
            bodies.append((call, 'assistant'))
        if step.status == Status.CLEARED and (
            response is None or any(pair.recovered for pair in pairs) or logged_tools and not pairs
        ):
            self._lose_cleared()
        if model:
            turn.model, turn.effort = model, effort
        turn.add_usage(usage)
        stop_name = _STOPS.get(stop, str(stop)) if stop else None
        if not bodies and usage is not None:
            bodies.append((nt.Text(), 'assistant'))
        self._add(step, bodies, turn=turn, model=model, effort=effort, stop=stop_name, usage=usage)
        ended = self._ended_as(step)
        if ended == Status.INTERRUPTED or stop == 16:
            turn.end(step, 'interrupted', 'shutdown' if ended == Status.INTERRUPTED else 'client_canceled')
        elif ended == Status.CANCELED:
            turn.end(step, 'interrupted', step.error or None)
        elif ended in _ERRORS:
            turn.end(step, 'error', step.error or stop_name)
        elif pairs or logged_tools:
            turn.end(step, None)
        elif text or media or stop or logged_text:
            turn.end(step, 'finished')

    def _result(self, step: _Step) -> None:
        pair = self.results[step.row.idx]
        turn = pair.turn or self._turn(step)
        bodies: list[tuple[nt.EntryBody, nt.Role]] = []
        if pair.result is None:
            call, pair.result = _tool_entries(pair, self.media, self.schedules, self.servers,
                                              logged=self._cleared_log(step))
            pair.resolved_call = call
            # A legacy step can hold both sides of the exchange. A modern
            # result without its planner call only survives as a history row.
            if step.kind != StepType.GENERIC:
                bodies.append((call, 'assistant'))
        result = pair.result
        if result is None:
            return
        if step.status == Status.CLEARED:
            self._lose_cleared()
        bodies.append((result, 'harness'))
        self._add(step, bodies, turn=turn, native=False)
        detail = result.detail
        task_id, kind = _task_id(step), None
        if isinstance(detail, tools.ShellDetail):
            task_id, kind = detail.task_id or task_id, 'shell'
        elif isinstance(detail, tools.McpCallDetail):
            task_id, kind = detail.task_id or task_id, 'mcp'
        elif isinstance(detail, tools.RunWorkflowDetail):
            task_id, kind = detail.task_id or task_id, 'workflow'
        if task_id and kind:
            self.tasks[task_id] = (result.call_id, kind)
        ended = step.status
        if (step.kind == StepType.GENERIC and ended == Status.CLEARED
                and db._call_identity(step.row.decode_metadata())[0]):
            ended = self._ended_as(step)
        if ended == Status.INTERRUPTED:
            turn.end(step, 'interrupted', 'shutdown')
        elif ended == Status.CANCELED:
            turn.end(step, 'interrupted', 'user' if result.interruption and result.interruption.by == 'user' else None)

    def _system(self, step: _Step) -> None:
        value = _get(step.payload, 'system_message')
        # Emptying leaves nothing, or a shell without the text.
        logged_text = '' if value is not None and value.get('message') else _logged_text(self._cleared_log(step))
        if value is None and not logged_text:
            return
        if logged_text:
            # The log wraps what the database held in an introduction and a <SYSTEM_MESSAGE> block.
            wrapped = _LOGGED_SYSTEM_MESSAGE.fullmatch(logged_text)
            fields: dict[str, Any] = {'message': wrapped['text'] if wrapped else logged_text}
            if value is not None:
                for key in ('event_type', 'render_info', 'agent_message'):
                    if (existing := value.get(key)) is not None:
                        fields[key] = existing
            value = proto.CortexStepSystemMessage.build(**fields)
            self._lose_cleared()
        parsed = _system_event(step, value)
        event, structured, note = parsed.event, parsed.message, parsed.note
        if note.kind == 'wake_ping':
            return
        envelope = note.envelope
        media = self.media.parts(value.get('media'))
        open_turn = self._open_turn()
        delivery, stop_hook = parsed.delivery, parsed.stop_hook
        if delivery:
            started = stop_hook or not open_turn
            if started:
                self._start(step, 'mv2', 'prompt')
            prompt = nt.Prompt(parts=tuple(nt.TextPart(text=part) for part in delivery) + media,
                               source='mv2', started_turn=started)
            self._add(step, [(prompt, 'user')])
            return

        parts = _part_text(note.text) + media
        source = parsed.source
        started_turn = source != 'harness' and not open_turn
        if started_turn:
            self._start(step, source, 'prompt')
        additional: list[tuple[nt.EntryBody, nt.Role]] = []
        if source == 'task_notice':
            notice = note.notice
            task_id = notice.task_id if notice else envelope.sender if envelope else None
            call_id, kind = self.tasks.get(task_id, (None, None))
            body = nt.TaskNotice(
                task_id=task_id, started_by=call_id, task_kind=kind, status=notice.status if notice else 'event',
                content=parts, output_path=_local_path(notice.log_uri) if notice else None, started_turn=started_turn,
            )
        elif source == 'schedule':
            body = nt.ScheduledPrompt(prompt=note.text, schedule_id=envelope.sender if envelope else None,
                                      kind=note.schedule, iteration=note.iteration,
                                      fired_at=envelope.sent_at if envelope else step.at, started_turn=started_turn)
            if media:
                additional.append((nt.HarnessNote(content=media, topic='schedule_media', event=event or None),
                                   'harness'))
        elif source == 'agent':
            contents = (_part_text(_get(structured, 'content')) + media) if not note.text else parts
            body = nt.AgentMessage(
                sender=_get(structured, 'sender') or (envelope.sender if envelope else None),
                recipient=_get(structured, 'recipient'), content=contents, started_turn=started_turn,
                sent_at=_timestamp(_get(structured, 'timestamp')) or (envelope.sent_at if envelope else None),
                priority=envelope.priority if envelope else None,
                opaque=step.native if not contents else None,
            )
        else:
            if event == 'goal_stop' or note.kind == 'goal':
                topic, note_event = 'goal', 'goal_continue'
            else:
                topic = note.kind if note.kind != 'note' else None
                if fmt.parse_settings_change(note.text):
                    topic = 'settings_change'
                note_event = note.hook_event or event or None
            body = nt.HarnessNote(content=parts, topic=topic, event=note_event, started_turn=False)
        self._add(step, [(body, 'harness'), *additional],
                  native=not isinstance(body, nt.AgentMessage) or body.opaque is None)

    def _compaction(self, step: _Step) -> None:
        checkpoint = _get(step.payload, 'checkpoint')
        if checkpoint is None:
            if step.status != Status.CLEARED:
                return
            self.checkpoint = step.row.idx
            indices = (self.checkpoint_indices(0, step.row.idx - 1) if self.checkpoint_indices is not None
                       else (item.row.idx for item in self.steps if item.row.idx < step.row.idx))
            summary = _logged_text(self._cleared_log(step)) or None
            body = nt.Compaction(
                trigger='harness', summary=summary,
                covers=tuple(f'step-{index}' for index in indices if index < step.row.idx),
                kept=(),
            )
            self._lose_cleared()
            self._add(step, [(body, 'harness')], native=False)
            if self.current is not None:
                self.current.compacted = True
            return
        self.checkpoint = step.row.idx
        self.title = checkpoint.get('conversation_title') or self.title
        indices = checkpoint.get('included_step_indices')
        first, last = checkpoint.get('included_step_index_start'), checkpoint.get('included_step_index_end')
        if not indices and last is not None:
            start, stop = first or 0, min(last, step.row.idx - 1)
            indices = (self.checkpoint_indices(start, stop) if self.checkpoint_indices is not None
                       else (item.row.idx for item in self.steps if start <= item.row.idx <= stop))
        kept = []
        for parent, name in ((False, 'captured_user_requests'), (True, 'captured_parent_messages')):
            for record in checkpoint.get(name):
                parts = _prompt_parts(record.get('text', ''), self.media.parts(record.get('media')))
                body = nt.AgentMessage(content=parts) if parent else nt.Prompt(parts=parts, source='person')
                kept.append(nt.Entry(ref=step.ref, body=body, role='harness' if parent else 'user', at=step.at))
        if not checkpoint.get('captured_user_requests'):
            for text in checkpoint.get('user_requests'):
                kept.append(nt.Entry(ref=step.ref, body=nt.Prompt(parts=_part_text(text), source='person'),
                                     role='user', at=step.at))
        body = nt.Compaction(
            trigger='harness', instructions=checkpoint.get('user_intent'),
            summary=checkpoint.get('session_summary') or checkpoint.get('memory_summary'),
            opaque=step.native, covers=tuple(f'step-{index}' for index in indices if index < step.row.idx),
            kept=tuple(kept),
        )
        self._add(step, [(body, 'harness')], native=False)
        if self.current is not None:
            self.current.compacted = True

    def convert_step(self, step: _Step) -> None:
        if step.kind == StepType.USER_INPUT:
            self._user(step)
        elif step.kind == StepType.PLANNER_RESPONSE:
            self._planner(step)
        elif step.kind == StepType.SYSTEM_MESSAGE:
            self._system(step)
        elif step.kind == StepType.CHECKPOINT:
            self._compaction(step)
        elif step.kind in (StepType.DIRECTORY_RULES, StepType.CONFIG):
            kind = 'directory_rules' if step.kind == StepType.DIRECTORY_RULES else 'config'
            message = _get(step.payload, kind)
            text = _get(message, 'content') if kind == 'directory_rules' else None
            self._add(step, [(nt.SessionContext(kind=kind, text=text, opaque=step.native), 'harness')],
                      native=False)
        elif step.kind == StepType.ERROR_MESSAGE:
            message = _get(step.payload, 'error_message')
            detail = _get(message, 'error')
            error = _get(detail, 'short_error') or step.error or _get(detail, 'user_error_message')
            self._add(step, [(nt.HarnessNote(content=_part_text(error), topic='error'), 'harness')])
            if self.current is not None and step.status in _ERRORS:
                self.current.end(step, 'error', error)
        elif step.empty_cleared_generic:
            self.media.lost.append('cleared tool result could not be recovered')
        elif step.row.idx in self.results:
            self._result(step)

    def convert(self, *, reader: TranscriptReader | None = None) -> tuple[nt.Turn, ...]:
        for step in self.steps:
            if reader is not None:
                reader.check()
            self.convert_step(step)
        return tuple(turn.normalized(self.checkpoint) for turn in self.turns if turn.entries)


def _json_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=True, separators=(',', ':'), allow_nan=False))


def _page(transcript: nt.NormalizedTranscript, media: _Media, *, complete: bool,
          last_step: int | None, cursor: str | None,
          start: int, limit: int | None, budget: int | None, from_end: bool = False,
          keep_first: bool = False, reader: TranscriptReader | None = None) -> ReadPage:
    if cursor is not None:
        position = cursor.removeprefix(_CURSOR_PREFIX)
        if not cursor.startswith(_CURSOR_PREFIX) or not position.isascii() or not position.isdecimal() or len(position) > 20:
            raise ValueError('Invalid Antigravity turn cursor')
        start = int(position)
    for name, value in (('start_turn', start), ('limit_turns', limit), ('max_bytes', budget)):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f'{name} must be a nonnegative integer')
    turns = transcript.turns
    start = min(start, len(turns))
    stop = len(turns) if limit is None else min(start + limit, len(turns))
    selected = []
    lost: tuple[str, ...] = ()
    if budget is not None:
        size = _json_size(transcript_to_data(replace(transcript, turns=(), partial=True)))
        minimum = size + (start == 0 and not turns and complete and not transcript.partial)
        if budget < minimum and not (keep_first and start < stop):
            raise ValueError(f'max_bytes cannot fit the Antigravity transcript envelope (requires {minimum} bytes)')
    order = range(start, stop)
    for index in reversed(order) if from_end else order:
        if reader is not None:
            reader.check()
        turn = media.load_turn(turns[index])
        candidate_lost = tuple(dict.fromkeys(media.lost))
        if budget is not None:
            size += _json_size(turn_to_data(turn)) + bool(selected)
            # JSON "false" is one byte longer than "true".
            full_envelope = complete and not transcript.partial and len(selected) + 1 == len(turns)
            needed = size + full_envelope + _json_size(candidate_lost) - len('[]')
            if needed > budget and (selected or not keep_first):
                if not selected:
                    raise ValueError(
                        f'max_bytes cannot fit the whole turn at offset {index} (requires {needed} bytes)'
                    )
                break
        selected.append(turn)
        lost = candidate_lost
    if from_end:
        start = stop - len(selected)
        selected.reverse()
    else:
        stop = start + len(selected)
    partial = transcript.partial or start != 0 or stop != len(turns) or not complete
    page = replace(transcript, turns=tuple(selected), partial=partial, lost=lost)
    previous = f'{_CURSOR_PREFIX}{max(0, start - (limit or max(stop - start, 1)))}' if start else None
    following = f'{_CURSOR_PREFIX}{stop}' if selected and stop < len(turns) else None
    return ReadPage(page, following, previous, complete, last_step)


def _read_transcript(snapshot: db.Database, media: _Media, identity: str, generation: str | None,
                     servers: tuple[str, ...], cwd: str | None, account: str | None, *,
                     reader: TranscriptReader | None = None,
                     through: int | None = None,
                     revisions: dict[int, db.StepRevision] | None = None,
                     cleared_log: Mapping[int, Mapping[str, Any]] | None = None,
                     following_tools: Callable[[int], Sequence[_ToolTarget]] | None = None,
                     ) -> tuple[nt.NormalizedTranscript, bool, int | None]:
    steps: list[_Step] = []
    complete = True
    try:
        if cwd is None and (metadata := snapshot.trajectory_metadata_blob()) is not None:
            workspaces = proto.CortexTrajectoryMetadata.parse(metadata).get('workspace_uris')
            cwd = _local_path(workspaces[0]) if len(workspaces) == 1 else None
        for row in snapshot.steps(reader=reader):
            if through is not None and row.idx > through:
                break
            if revisions is not None:
                revisions[row.idx] = db.step_revision(row)
            if not complete:
                continue
            step = _Step.from_row(row, preserve_native=media.include)
            stable = step.stable if revisions is not None else (
                step.status not in _ACTIVE or step.kind == StepType.EPHEMERAL_MESSAGE or step.background
            )
            if not stable:
                complete = False
                if revisions is None:
                    break
                continue
            steps.append(step)
        # The metadata pass needs turn boundaries and revisions, without generation names.
        generation_models = _generation_models(snapshot, steps) if revisions is None else {}
        adapter = _Reader(steps, media, cwd, servers, account, complete or revisions is not None, generation_models,
                          cleared_log=cleared_log, following_tools=following_tools)
        turns = adapter.convert(reader=reader)
    except proto.InvalidProto as error:
        raise db.Unreadable('Invalid Antigravity transcript protobuf') from error
    tip = steps[-1] if steps else None
    transcript = nt.NormalizedTranscript(
        turns=turns, session_id=identity, generation=generation, cwd=cwd, title=adapter.title,
        tip=tip.ref if tip else None,
    )
    return transcript, complete, tip.row.idx if tip else None


def _read(snapshot: db.Database, media: _Media, identity: str, generation: str | None, cursor: str | None,
          start: int, limit: int | None, budget: int | None, servers: tuple[str, ...], cwd: str | None,
          account: str | None) -> ReadPage:
    transcript, complete, tip = _read_transcript(snapshot, media, identity, generation, servers, cwd, account)
    return _page(transcript, media, complete=complete, last_step=tip, cursor=cursor,
                 start=start, limit=limit, budget=budget)
