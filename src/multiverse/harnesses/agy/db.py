"""Read Antigravity CLI trajectory databases without writing to their storage.

SQLite reads closed databases in immutable mode. Live snapshots use a private
in-memory image with the WAL's committed frames applied.
"""
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import astuple, dataclass, replace
from datetime import datetime, timezone
from functools import cached_property
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import struct
import sys
from tempfile import TemporaryDirectory
import time

from ...session_ids import normalize_session_id
from ..types import TranscriptReader
from . import proto


USER_VERSION = 1
STEP_FORMAT_PROTOBUF = 0
MAX_DATABASE_BYTES = 512 << 20
MAX_WAL_BYTES = 512 << 20
_SNAPSHOT_ATTEMPTS = 3
_WAL_RETRY_DELAY = 0.005
_IMMUTABLE_OPEN_RETRIES = 20
_IMMUTABLE_RETRY_DELAY = 0.001
_SQLITE_MAGIC = b'SQLite format 3\0'
_WAL_VERSION = 3007000
_WAL_HEADER_BYTES = 32
_WAL_FRAME_HEADER_BYTES = 24
_WRITE_PAGE_SIZE = 32768
_READ_CHUNK_BYTES = 1 << 20
_INDEX_BATCH_SIZE = 500
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
_SNAPSHOT_TEMP_ROOTS = ('/tmp', '/var/tmp')

FileSignature = tuple[int, int, int, int, int]
_SnapshotSignatures = tuple[FileSignature | None, FileSignature | None]

# Antigravity 1.5.30's protobuf enum names with the prefix removed by JSONL.
STEP_TYPE_NAMES = {
    0: 'UNSPECIFIED',
    1: 'DUMMY',
    2: 'FINISH',
    3: 'PLAN_INPUT',
    4: 'MQUERY',
    5: 'CODE_ACTION',
    6: 'GIT_COMMIT',
    7: 'GREP_SEARCH',
    8: 'VIEW_FILE',
    9: 'LIST_DIRECTORY',
    10: 'COMPILE',
    13: 'VIEW_CODE_ITEM',
    14: 'USER_INPUT',
    15: 'PLANNER_RESPONSE',
    17: 'ERROR_MESSAGE',
    21: 'RUN_COMMAND',
    23: 'CHECKPOINT',
    24: 'PROPOSE_CODE',
    25: 'FIND',
    27: 'SUGGESTED_RESPONSES',
    28: 'COMMAND_STATUS',
    29: 'MEMORY',
    31: 'READ_URL_CONTENT',
    32: 'VIEW_CONTENT_CHUNK',
    33: 'SEARCH_WEB',
    34: 'RETRIEVE_MEMORY',
    38: 'MCP_TOOL',
    39: 'MANAGER_FEEDBACK',
    40: 'TOOL_CALL_PROPOSAL',
    41: 'TOOL_CALL_CHOICE',
    42: 'TRAJECTORY_CHOICE',
    45: 'CLIPBOARD',
    47: 'VIEW_FILE_OUTLINE',
    49: 'POST_PR_REVIEW',
    51: 'LIST_RESOURCES',
    52: 'READ_RESOURCE',
    53: 'LINT_DIFF',
    54: 'FIND_ALL_REFERENCES',
    55: 'BRAIN_UPDATE',
    56: 'OPEN_BROWSER_URL',
    57: 'RUN_EXTENSION_CODE',
    59: 'PROPOSAL_FEEDBACK',
    60: 'TRAJECTORY_SEARCH',
    61: 'EXECUTE_BROWSER_JAVASCRIPT',
    62: 'LIST_BROWSER_PAGES',
    63: 'CAPTURE_BROWSER_SCREENSHOT',
    64: 'CLICK_BROWSER_PIXEL',
    65: 'READ_TERMINAL',
    66: 'CAPTURE_BROWSER_CONSOLE_LOGS',
    67: 'READ_BROWSER_PAGE',
    68: 'BROWSER_GET_DOM',
    73: 'CODE_SEARCH',
    74: 'BROWSER_INPUT',
    75: 'BROWSER_MOVE_MOUSE',
    76: 'BROWSER_SELECT_OPTION',
    77: 'BROWSER_SCROLL_UP',
    78: 'BROWSER_SCROLL_DOWN',
    79: 'BROWSER_CLICK_ELEMENT',
    80: 'BROWSER_PRESS_KEY',
    81: 'TASK_BOUNDARY',
    82: 'NOTIFY_USER',
    83: 'CODE_ACKNOWLEDGEMENT',
    84: 'INTERNAL_SEARCH',
    85: 'BROWSER_SUBAGENT',
    86: 'FILE_CHANGE',
    87: 'MOVE',
    88: 'BROWSER_SCROLL',
    89: 'KNOWLEDGE_GENERATION',
    90: 'EPHEMERAL_MESSAGE',
    91: 'GENERATE_IMAGE',
    92: 'DELETE_DIRECTORY',
    93: 'COMPILE_APPLET',
    94: 'INSTALL_APPLET_DEPENDENCIES',
    95: 'INSTALL_APPLET_PACKAGE',
    96: 'BROWSER_RESIZE_WINDOW',
    97: 'BROWSER_DRAG_PIXEL_TO_PIXEL',
    98: 'CONVERSATION_HISTORY',
    99: 'KNOWLEDGE_ARTIFACTS',
    100: 'SEND_COMMAND_INPUT',
    101: 'SYSTEM_MESSAGE',
    102: 'WAIT',
    103: 'AGENCY_TOOL_CALL',
    104: 'CIDER_AGENT_DUMMY',
    105: 'BUILD_CLEANER',
    106: 'BLAZE_BUILD_TARGETS',
    107: 'BLAZE_TEST_TARGETS',
    108: 'SET_UP_FIREBASE',
    109: 'MOMA',
    110: 'RESTART_DEV_SERVER',
    111: 'DEPLOY_FIREBASE',
    112: 'SHELL_EXEC',
    113: 'BROWSER_MOUSE_WHEEL',
    114: 'LINT_APPLET',
    116: 'KI_INSERTION',
    117: 'RETRIEVE_CONTENT',
    118: 'CRITIQUE',
    119: 'FINDINGS',
    120: 'BROWSER_MOUSE_UP',
    121: 'BROWSER_MOUSE_DOWN',
    122: 'WORKSPACE_API',
    123: 'BROWSER_LIST_NETWORK_REQUESTS',
    124: 'BROWSER_GET_NETWORK_REQUEST',
    125: 'BROWSER_REFRESH_PAGE',
    126: 'EDIT_NOTEBOOK',
    127: 'INVOKE_SUBAGENT',
    128: 'WRITE_BLOB',
    129: 'READ_NOTEBOOK',
    130: 'PROPOSE_AI_COMMENTS',
    131: 'START_CODE_REVIEW',
    132: 'GENERIC',
    133: 'SET_UP_CLOUD_SQL',
    134: 'EXECUTE_NOTEBOOK',
    135: 'CLOUD_SQL_UPDATE_SCHEMA',
    136: 'RPC_ACTION',
    137: 'CLOUD_SQL_EXECUTE_SQL',
    138: 'ASK_QUESTION',
    139: 'DIRECTORY_RULES',
    140: 'TOOL_SEARCH',
    141: 'CONFIG',
}
STEP_STATUS_NAMES = {int(status): status.name for status in proto.CortexStepStatus}
STEP_SOURCE_NAMES = {int(source): source.name for source in proto.CortexStepSource}


class Unreadable(ValueError):
    """The trajectory database could not be read safely."""


class UnsupportedSchema(Unreadable):
    """The trajectory database uses an unknown version, schema or step format."""


class SnapshotTooLarge(Unreadable):
    """The live trajectory database or WAL exceeds the in-memory snapshot limit."""


class _TruncatedWALCommit(Unreadable):
    """A current-generation commit frame header is present without its full page."""


class _ChangedSnapshot(Unreadable):
    """The native files changed while the snapshot was being opened."""


@dataclass(frozen=True)
class TrajectoryMeta:
    trajectory_id: str
    cascade_id: str | None
    trajectory_type: int | None = 1  # TRAJECTORY_TYPE_CASCADE
    source: int | None = 17  # CORTEX_TRAJECTORY_SOURCE_CLI


@dataclass(frozen=True)
class GenMetadata:
    idx: int
    data: bytes | None
    size: int = 0


@dataclass(frozen=True)
class IndexedBlob:
    idx: int
    data: bytes | None


@dataclass(frozen=True)
class StepHeader:
    idx: int
    step_type: int
    status: int
    has_subtrajectory: bool
    call_id: str | None
    tool_name: str | None
    source: int | None
    created_at: str | None
    has_task_details: bool
    modified_call_id: str | None = None
    modified_tool_name: str | None = None
    tool_arguments: tuple[tuple[str | None, str], ...] = ()


@dataclass(frozen=True)
class GenericStepSummary:
    tool_name: str | None
    call_id: str | None
    status: int
    result_text: str | None
    error_text: str | None
    full_output_uri: str | None


@dataclass(frozen=True)
class SnapshotStamp:
    db_signature: FileSignature | None
    wal_signature: FileSignature | None
    trajectory_id: str
    step_count: int
    max_idx: int | None


@dataclass(frozen=True)
class StepRow:
    """A native step row, with column status/type authoritative for indexing."""

    idx: int
    step_type: int
    status: int
    has_subtrajectory: bool = False
    metadata: bytes | None = None
    error_details: bytes | None = None
    permissions: bytes | None = None
    task_details: bytes | None = None
    render_info: bytes | None = None
    step_payload: bytes | None = None
    step_format: int = STEP_FORMAT_PROTOBUF

    @classmethod
    def from_step(cls, idx: int, step: proto.Message) -> 'StepRow':
        """Decompose the full protobuf into the columns populated by Antigravity."""
        if step.schema is not proto.CortexStep:
            raise TypeError('Expected a CortexStep')
        metadata = step.get('metadata')
        error = step.get('error')
        task = step.get('task_details')
        return cls(
            idx, step.get('type', 0), step.get('status', 0),
            has_subtrajectory=step.get('subtrajectory') is not None,
            metadata=metadata.to_bytes() if metadata is not None else None,
            error_details=error.to_bytes() if error is not None else None,
            task_details=task.to_bytes() if task is not None else None,
            step_payload=step.to_bytes(),
        )

    def decode_payload(self) -> proto.Message | None:
        """Decode the Step, validating known nested messages and retaining raw fields."""
        if self.step_format != STEP_FORMAT_PROTOBUF:
            raise UnsupportedSchema(f'Unsupported Antigravity step_format {self.step_format}')
        return self._decode(proto.CortexStep, self.step_payload)

    def decode_metadata(self) -> proto.Message | None:
        return self._decode(proto.CortexStepMetadata, self.metadata)

    def decode_error_details(self) -> proto.Message | None:
        return self._decode(proto.CortexErrorDetails, self.error_details)

    def decode_permissions(self) -> proto.Message | None:
        return self._decode(proto.TrajectoryPermissions, self.permissions)

    def decode_task_details(self) -> proto.Message | None:
        return self._decode(proto.TaskDetails, self.task_details)

    def decode_render_info(self) -> proto.Message | None:
        return self._decode(proto.StepRenderInfo, self.render_info)

    def decode_generic_summary(self) -> GenericStepSummary | None:
        return generic_step_summary(self)

    def _decode(self, schema: proto.MessageType, data: bytes | None) -> proto.Message | None:
        try:
            return schema.parse(data) if data is not None else None
        except proto.InvalidProto as error:
            raise Unreadable(f'Invalid {schema.name} protobuf at step {self.idx}') from error


@dataclass(frozen=True)
class StepRevision:
    status: int
    body_digest: bytes


def step_revision(row: StepRow) -> StepRevision:
    """Fingerprint raw step bytes, tracking the authoritative SQL status separately."""
    digest = hashlib.sha256()
    digest.update(struct.pack('>q?', row.step_type, row.has_subtrajectory))
    blobs = (row.metadata, row.error_details, row.permissions, row.task_details, row.render_info, row.step_payload)
    for blob in blobs:
        digest.update(struct.pack('>q', -1 if blob is None else len(blob)))
        if blob is not None:
            digest.update(blob)
    return StepRevision(row.status, digest.digest())


def step_created_at(row: StepRow) -> str | None:
    """Return the ISO-8601 UTC creation timestamp from `row.metadata`, or None."""
    return _created_at(row.decode_metadata())


def position_hasher(trajectory_id: str):
    """Start a trajectory position chain for DB-backed Antigravity views."""
    return hashlib.sha256(trajectory_id.encode('utf-8'))


def step_position(chain, idx: int, step_type: int, created_at: str | None) -> str:
    """Advance `chain` with one step's number, type and creation time and return its position."""
    stamp = (created_at or '').encode('utf-8')
    chain.update(struct.pack('>qqq', idx, step_type, len(stamp)))
    chain.update(stamp)
    return f'{idx}:{chain.hexdigest()}'


def database_positions(trajectory_id: str, steps: Iterable[tuple[int, int, str | None]], *,
                       reader: TranscriptReader | None = None,
                       through: int | None = None) -> dict[int, str]:
    """Compute stable DB positions from trajectory_id and each step's (idx, step_type, created_at)."""
    chain = position_hasher(trajectory_id)
    positions: dict[int, str] = {}
    for idx, step_type, created_at in steps:
        if through is not None and idx > through:
            break
        _check(reader)
        positions[idx] = step_position(chain, idx, step_type, created_at)
    return positions


def _get(message: proto.Message | None, field: str):
    return message.get(field) if message is not None else None


def _call_identity(metadata: proto.Message | None) -> tuple[str | None, str | None]:
    call = _get(metadata, 'tool_call')
    modified = _get(metadata, 'modified_tool_call')
    return (_get(call, 'id') or _get(modified, 'id') or None,
            _get(call, 'name') or _get(modified, 'name') or None)


def _tool_arguments(*calls: proto.Message | None) -> tuple[tuple[str | None, str], ...]:
    return tuple((_get(call, 'name') or None, raw) for call in calls if (raw := _get(call, 'arguments_json')))


def generic_step_summary(row: StepRow) -> GenericStepSummary | None:
    """Read a generic tool result's identity and stored text using the column status."""
    if row.step_type != proto.CortexStepType.GENERIC:
        return None
    payload = row.decode_payload()
    metadata = row.decode_metadata() or _get(payload, 'metadata')
    call_id, tool_name = _call_identity(metadata)
    generic = _get(payload, 'generic')
    result = _get(generic, 'result')
    call = _get(generic, 'tool_call_step') or _get(result, 'tool_call_step')
    reply = _get(result, 'tool_result_step')
    details = row.decode_error_details() or _get(payload, 'error')
    return GenericStepSummary(
        tool_name or _get(_get(call, 'function_call'), 'name') or _get(_get(reply, 'function_result'), 'name') or None,
        call_id or _get(reply, 'call_id') or _get(call, 'id') or None,
        row.status, _get(result, 'result'),
        _get(details, 'short_error') or _get(details, 'user_error_message') or _get(details, 'model_error_message') or None,
        _get(result, 'full_output_uri') or None,
    )


@dataclass(frozen=True)
class StepChange:
    """A changed step index. An absent revision represents an insertion or removal."""

    idx: int
    before: StepRevision | None
    after: StepRevision | None

    @property
    def status_changed(self) -> bool:
        return self.before is not None and self.after is not None and self.before.status != self.after.status

    @property
    def body_changed(self) -> bool:
        return (self.before is not None and self.after is not None
                and self.before.body_digest != self.after.body_digest)


def step_changes(before: Mapping[int, StepRevision], after: Mapping[int, StepRevision]) -> tuple[StepChange, ...]:
    """Compare complete snapshots, including edits and removals at existing indexes."""
    return tuple(StepChange(idx, before.get(idx), after.get(idx))
                 for idx in sorted(before.keys() | after.keys()) if before.get(idx) != after.get(idx))


# Antigravity's initSchema migrates Go stepRecord through GORM's SQLite driver.
# The other tables also have literal CREATE statements in the CLI.
_TABLES = {
    'trajectory_meta': (
        'trajectory_id TEXT PRIMARY KEY', 'cascade_id TEXT', 'trajectory_type INTEGER', 'source INTEGER',
    ),
    'steps': (
        'idx INTEGER PRIMARY KEY', 'step_type INTEGER NOT NULL DEFAULT 0',
        'status INTEGER NOT NULL DEFAULT 0', 'has_subtrajectory NUMERIC NOT NULL DEFAULT false',
        'metadata BLOB', 'error_details BLOB', 'permissions BLOB', 'task_details BLOB',
        'render_info BLOB', 'step_payload BLOB', 'step_format INTEGER NOT NULL DEFAULT 0',
    ),
    'gen_metadata': ('idx INTEGER PRIMARY KEY', 'data BLOB', 'size INTEGER NOT NULL DEFAULT 0'),
    'executor_metadata': ('idx INTEGER PRIMARY KEY', 'data BLOB'),
    'parent_references': ('idx INTEGER PRIMARY KEY', 'data BLOB'),
    'trajectory_metadata_blob': ('id TEXT PRIMARY KEY DEFAULT "main"', 'data BLOB'),
    'battle_mode_infos': ('idx INTEGER PRIMARY KEY', 'data BLOB'),
}
_STEP_COLUMNS = ', '.join(column.split()[0] for column in _TABLES['steps'])
_HEADER_COLUMNS = 'idx, step_type, status, has_subtrajectory, metadata, task_details, step_format'


def _check(reader: TranscriptReader | None) -> None:
    if reader is not None:
        reader.check()


def _wait_to_retry(reader: TranscriptReader | None) -> None:
    _check(reader)
    delay = _WAL_RETRY_DELAY if reader is None else min(_WAL_RETRY_DELAY, reader.deadline - time.monotonic())
    if delay > 0:
        time.sleep(delay)
    _check(reader)


def _stat_at(directory: int, name: str):
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _signature(info: os.stat_result | None) -> FileSignature | None:
    if info is None:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _open_file(stack: ExitStack, directory: int, name: str):
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=directory)
    except FileNotFoundError:
        return None, None
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise Unreadable(f'Antigravity database entry {name} is not a regular file')
    return fd, info


def _read_file(fd: int | None, info: os.stat_result | None, limit: int, *,
               reader: TranscriptReader | None = None) -> bytearray:
    if fd is None:
        return bytearray()
    _check(reader)
    if info.st_size > limit:
        raise SnapshotTooLarge('Antigravity database or WAL exceeds the snapshot size limit')
    # Read only the length we statted. A racing append must also pass the second stat.
    data = bytearray(info.st_size)
    offset = 0
    with os.fdopen(fd, 'rb', buffering=0, closefd=False) as handle, memoryview(data) as view:
        while offset < len(data):
            _check(reader)
            size = handle.readinto(view[offset:offset + _READ_CHUNK_BYTES])
            if not size:
                break
            offset += size
    _check(reader)
    del data[offset:]
    return data


def _open_directory(path: str | os.PathLike) -> int:
    root = Path(path)
    fd = os.open(root.anchor or '.', _DIR_FLAGS)
    try:
        parts = root.parts[1:] if root.anchor else root.parts
        for part in parts:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _read_snapshot(root: int, directory: int, name: str, *,
                   reader: TranscriptReader | None = None) -> 'Iterator[Database | None]':
    wal_name = name + '-wal'
    with ExitStack() as files:
        db_fd, db_info = _open_file(files, directory, name)
        if db_fd is None:
            yield None
            return
        wal_fd, wal_info = _open_file(files, directory, wal_name)
        db_signature, wal_signature = _signature(db_info), _signature(wal_info)

        def check_unchanged() -> None:
            try:
                anchored = _stat_at(root, 'conversations')
                opened = os.fstat(directory)
                if (anchored is None or (anchored.st_dev, anchored.st_ino) != (opened.st_dev, opened.st_ino)
                        or db_signature != _signature(_stat_at(directory, name))
                        or wal_signature != _signature(_stat_at(directory, wal_name))):
                    raise _ChangedSnapshot('Antigravity database changed while reading')
            except OSError as error:
                raise Unreadable("Antigravity database files can't be read safely") from error

        if wal_info is not None and wal_info.st_size:
            data = _read_file(db_fd, db_info, MAX_DATABASE_BYTES, reader=reader)
            wal = _read_file(wal_fd, wal_info, MAX_WAL_BYTES, reader=reader)
            check_unchanged()
            if len(data) != db_info.st_size or len(wal) != wal_info.st_size:
                raise _ChangedSnapshot('Antigravity database changed while reading')
            database = files.enter_context(_open_image(data, wal, signatures=(db_signature, wal_signature),
                                                       reader=reader))
            del data, wal
            yield database
            return

        try:
            database = files.enter_context(_open_immutable(db_fd, db_info.st_size, root,
                                                           signatures=(db_signature, wal_signature), reader=reader))
        except Unreadable:
            check_unchanged()
            raise
        check_unchanged()
        yield database
        check_unchanged()


def _valid_page_size(size: int) -> bool:
    return 512 <= size <= 65536 and size & (size - 1) == 0


def _page_size(data: bytes | bytearray, file_size: int | None = None) -> int:
    if len(data) < 100 or data[:16] != _SQLITE_MAGIC:
        raise Unreadable('Invalid Antigravity SQLite header')
    encoded_size = int.from_bytes(data[16:18], 'big')
    size = 65536 if encoded_size == 1 else encoded_size
    if (not _valid_page_size(size) or (len(data) if file_size is None else file_size) % size
            or data[18:20] not in (b'\1\1', b'\2\2')
            or data[21:24] != b'@  '):
        raise Unreadable('Invalid Antigravity SQLite header')
    return size


def _wal_checksum(data: memoryview, state: tuple[int, int], words: struct.Struct) -> tuple[int, int]:
    first, second = state
    for left, right in words.iter_unpack(data):
        first = (first + left + second) & 0xffffffff
        second = (second + right + first) & 0xffffffff
    return first, second


def _committed_image(data: bytes | bytearray, page_size: int, base_count: int, page_count: int,
                     pages: dict[int, int], wal: memoryview, reader: TranscriptReader | None) -> bytearray:
    size = page_count * page_size
    base_size = base_count * page_size
    image = bytearray(memoryview(data)[:base_size])
    if page_count > base_count:
        if sum(base_count < page <= page_count for page in pages) != page_count - base_count:
            raise Unreadable('Committed Antigravity WAL is missing database pages')
        image.extend(bytes(size - len(image)))
    for page, offset in pages.items():
        _check(reader)
        start = (page - 1) * page_size
        image[start:start + page_size] = wal[offset:offset + page_size]
    return image


def _frame_starts(start: int, end: int, frame_size: int, reader: TranscriptReader | None) -> Iterator[int]:
    for offset in range(start, end, frame_size):
        _check(reader)
        yield offset


def _overlay_wal(data: bytes | bytearray, wal_bytes: bytes | bytearray, page_size: int, *,
                 reader: TranscriptReader | None = None) -> bytearray:
    if not wal_bytes:
        return bytearray(data)
    if data[18:20] != b'\2\2' or len(wal_bytes) < _WAL_HEADER_BYTES:
        raise Unreadable('Invalid Antigravity SQLite WAL header')
    wal = memoryview(wal_bytes)
    magic, version, size, checkpoint, salt1, salt2, check1, check2 = struct.unpack_from('>8I', wal)
    if magic not in (0x377f0682, 0x377f0683) or version != _WAL_VERSION or size != page_size:
        raise Unreadable('Invalid Antigravity SQLite WAL header')
    words = struct.Struct('<II' if magic == 0x377f0682 else '>II')
    checksum = _wal_checksum(wal[:24], (0, 0), words)
    if checksum != (check1, check2):
        raise Unreadable('Invalid Antigravity SQLite WAL header checksum')

    frame_size = _WAL_FRAME_HEADER_BYTES + size
    complete_frames, tail_size = divmod(len(wal) - _WAL_HEADER_BYTES, frame_size)
    end = _WAL_HEADER_BYTES + complete_frames * frame_size
    # A full, current-generation commit header is evidence of a truncated
    # commit. Partial uncommitted frames can be left by an append.
    if tail_size >= _WAL_FRAME_HEADER_BYTES:
        commit_size, frame_salt1, frame_salt2 = struct.unpack_from('>3I', wal, end + 4)
        if commit_size and (frame_salt1, frame_salt2) == (salt1, salt2):
            raise _TruncatedWALCommit('Truncated Antigravity SQLite WAL commit frame')

    pending = {}
    committed = {}
    base_count = page_count = len(data) // size
    for start in _frame_starts(_WAL_HEADER_BYTES, end, frame_size, reader):
        page, commit_size, frame_salt1, frame_salt2, check1, check2 = struct.unpack_from('>6I', wal, start)
        if (frame_salt1, frame_salt2) != (salt1, salt2):
            # A RESTART checkpoint can leave frames from earlier generations.
            age = (salt1 - frame_salt1) & 0xffffffff
            if (0 < age <= checkpoint and frame_salt2 != salt2
                    and not any(struct.unpack_from('>2I', wal, tail + 8) == (salt1, salt2)
                                for tail in _frame_starts(start + frame_size, end, frame_size, reader))):
                break
            raise Unreadable('Invalid Antigravity SQLite WAL frame salts')
        if not page:
            raise Unreadable('Invalid Antigravity SQLite WAL page number')
        offset = start + _WAL_FRAME_HEADER_BYTES
        checksum = _wal_checksum(wal[start:start + 8], checksum, words)
        checksum = _wal_checksum(wal[offset:offset + size], checksum, words)
        if checksum != (check1, check2):
            # After rollback, SQLite can reuse the start of the spill and
            # leave same-salt frames with checksums from the abandoned
            # transaction. A claimed commit still requires a valid chain.
            if not commit_size:
                later = (struct.unpack_from('>3I', wal, tail + 4)
                         for tail in _frame_starts(start + frame_size, end, frame_size, reader))
                if not any(count and (s1, s2) == (salt1, salt2) for count, s1, s2 in later):
                    break
            raise Unreadable('Invalid Antigravity SQLite WAL frame checksum')
        if page * size > MAX_DATABASE_BYTES:
            raise SnapshotTooLarge('Committed Antigravity database exceeds the snapshot size limit')
        pending[page] = offset
        if commit_size:
            if commit_size * size > MAX_DATABASE_BYTES:
                raise SnapshotTooLarge('Committed Antigravity database exceeds the snapshot size limit')
            if commit_size < page_count:
                committed = {page: offset for page, offset in committed.items() if page <= commit_size}
            committed.update((page, offset) for page, offset in pending.items() if page <= commit_size)
            pending.clear()
            base_count = min(base_count, commit_size)
            page_count = commit_size
    # A checkpoint may have already truncated the file. Only the last commit
    # needs a complete image, since older commits can refer to freed DB pages.
    image = _committed_image(data, size, base_count, page_count, committed, wal, reader)
    if _page_size(image) != page_size:
        raise Unreadable('Committed Antigravity WAL changed the SQLite page size')
    return image


def _check_schema(connection: sqlite3.Connection) -> None:
    if connection.execute('PRAGMA user_version').fetchone()[0] != USER_VERSION:
        raise UnsupportedSchema('Unsupported Antigravity database user_version')
    tables = {row[1]: tuple(row[2:]) for row in connection.execute('PRAGMA main.table_list')
              if row[1] != 'sqlite_schema'}
    if tables.keys() != _TABLES.keys():
        raise UnsupportedSchema('Incompatible Antigravity database table set')
    for name, declarations in _TABLES.items():
        if tables[name] != ('table', len(declarations), 0, 0):
            raise UnsupportedSchema(f'Incompatible Antigravity database table {name}')
        columns = {}
        for _, column, kind, required, default, primary, hidden in connection.execute(
            f'PRAGMA main.table_xinfo({name})'
        ):
            if default and default.upper() == 'FALSE':
                default = 'false'
            if name == 'trajectory_metadata_blob' and column == 'id' and default == "'main'":
                # GORM quotes this default with double quotes. The native
                # literal CREATE statement and older mv2 writes use single quotes.
                default = '"main"'
            columns[column] = (kind.upper(), required, default, primary, hidden)
        expected = {}
        for declaration in declarations:
            spec, _, default = declaration.partition(' DEFAULT ')
            column, kind, *constraints = spec.split(maxsplit=2)
            expected[column] = (kind, 'NOT NULL' in constraints, default or None, 'PRIMARY KEY' in constraints, 0)
        if columns != expected:
            raise UnsupportedSchema(f'Incompatible Antigravity database table {name}')
    if connection.execute('PRAGMA quick_check(1)').fetchone() != ('ok',):
        raise Unreadable('Corrupt Antigravity SQLite database')
    if connection.execute('SELECT 1 FROM steps WHERE step_format IS NULL OR step_format != ? LIMIT 1',
                          (STEP_FORMAT_PROTOBUF,)).fetchone():
        raise UnsupportedSchema('Unsupported Antigravity step_format')


def _int(value) -> bool:
    return isinstance(value, int)


def _blob(value) -> bool:
    return value is None or isinstance(value, bytes)


def _validate_step(row: StepRow) -> None:
    if (not _int(row.idx) or row.idx < 0 or not _int(row.step_type) or not _int(row.status)
            or not _int(row.has_subtrajectory) or row.has_subtrajectory not in (0, 1)
            or not all(_blob(value) for value in (row.metadata, row.error_details, row.permissions,
                                                  row.task_details, row.render_info, row.step_payload))):
        raise Unreadable('Invalid Antigravity database step row')
    if not _int(row.step_format) or row.step_format != STEP_FORMAT_PROTOBUF:
        raise UnsupportedSchema(f'Unsupported Antigravity step_format {row.step_format}')


def _created_at(metadata: proto.Message | None) -> str | None:
    stamp = _get(metadata, 'created_at')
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


def _step_row(values: tuple) -> StepRow:
    row = StepRow(*values)
    _validate_step(row)
    return replace(row, has_subtrajectory=bool(row.has_subtrajectory))


class Database:
    """Read a stable Antigravity snapshot inside an open_database context."""

    def __init__(self, connection: sqlite3.Connection, *, signatures: _SnapshotSignatures = (None, None),
                 reader: TranscriptReader | None = None):
        self._connection = connection
        self._signatures = signatures
        self._reader = reader

    def _rows(self, sql: str, args: tuple = (), *, reader: TranscriptReader | None = None):
        reader = self._reader if reader is None else reader
        _check(reader)
        try:
            for row in self._connection.execute(sql, args):
                _check(reader)
                yield row
        except sqlite3.Error as error:
            raise Unreadable("Antigravity database row can't be read") from error
        _check(reader)

    def trajectory_meta(self) -> TrajectoryMeta:
        rows = list(self._rows('SELECT trajectory_id, cascade_id, trajectory_type, source FROM trajectory_meta LIMIT 2'))
        if len(rows) != 1:
            raise Unreadable('Expected one Antigravity trajectory_meta row')
        trajectory_id, cascade_id, trajectory_type, source = rows[0]
        if (not isinstance(trajectory_id, str) or not trajectory_id
                or cascade_id is not None and not isinstance(cascade_id, str)
                or any(value is not None and not _int(value) for value in (trajectory_type, source))):
            raise Unreadable('Invalid Antigravity trajectory_meta row')
        return TrajectoryMeta(*rows[0])

    @cached_property
    def stamp(self) -> SnapshotStamp:
        """Capture the identity and extent of this SQLite snapshot without reading step bodies."""
        identity = self.trajectory_meta().trajectory_id
        count, max_idx = next(self._rows('SELECT COUNT(*), MAX(idx) FROM steps'))
        return SnapshotStamp(*self._signatures, identity, count, max_idx)

    def steps(self, start_idx: int = 0, limit: int | None = None, *,
              reader: TranscriptReader | None = None) -> Iterator[StepRow]:
        """Read rows at or above start_idx in index order, up to limit rows."""
        if not _int(start_idx) or not 0 <= start_idx < (1 << 63):
            raise ValueError('start_idx must be a nonnegative SQLite integer')
        if limit is not None and (not _int(limit) or not 0 <= limit < (1 << 63)):
            raise ValueError('limit must be a nonnegative SQLite integer')
        sql = f'SELECT {_STEP_COLUMNS} FROM steps WHERE idx >= ? ORDER BY idx LIMIT ?'
        for values in self._rows(sql, (start_idx, -1 if limit is None else limit), reader=reader):
            yield _step_row(values)

    def _selected_rows(self, columns: str, indices: Iterable[int] | None, reader: TranscriptReader | None):
        select = f'SELECT {columns} FROM steps'
        if indices is None:
            yield from self._rows(select + ' ORDER BY idx', reader=reader)
            return

        reader = self._reader if reader is None else reader
        _check(reader)
        unique = set()
        for position, index in enumerate(indices, 1):
            if position % _INDEX_BATCH_SIZE == 0:
                _check(reader)
            if not _int(index) or not 0 <= index < (1 << 63):
                raise ValueError('Step indices must be nonnegative SQLite integers')
            unique.add(index)
        ordered = sorted(unique)
        for start in range(0, len(ordered), _INDEX_BATCH_SIZE):
            batch = tuple(ordered[start:start + _INDEX_BATCH_SIZE])
            placeholders = ', '.join('?' for _ in batch)
            yield from self._rows(f'{select} WHERE idx IN ({placeholders}) ORDER BY idx', batch, reader=reader)

    def step_headers(self, indices: Iterable[int] | None = None, *, include_tool_arguments: bool = False,
                     reader: TranscriptReader | None = None) -> Iterator[StepHeader]:
        """Stream the selected step headers in index order without fetching step_payload."""
        for idx, kind, status, subtrajectory, meta, task, step_format in self._selected_rows(
            _HEADER_COLUMNS, indices, reader
        ):
            row = StepRow(idx, kind, status, subtrajectory, metadata=meta, task_details=task, step_format=step_format)
            _validate_step(row)
            metadata = row.decode_metadata()
            call_id, tool_name = _call_identity(metadata)
            modified = _get(metadata, 'modified_tool_call')
            yield StepHeader(idx, kind, status, bool(subtrajectory), call_id, tool_name, _get(metadata, 'source'),
                             _created_at(metadata), task is not None,
                             modified_call_id=_get(modified, 'id') or None,
                             modified_tool_name=_get(modified, 'name') or None,
                             tool_arguments=_tool_arguments(_get(metadata, 'tool_call'), modified)
                             if include_tool_arguments else ())

    def steps_by_index(self, indices: Iterable[int], *, reader: TranscriptReader | None = None) -> dict[int, StepRow]:
        """Fetch the existing rows among the given step indices."""
        return {row.idx: row for row in map(_step_row, self._selected_rows(_STEP_COLUMNS, indices, reader))}

    def step_revisions(self, indices: Iterable[int] | None = None, *,
                       reader: TranscriptReader | None = None,
                       visit: Callable[[StepRow], None] | None = None) -> dict[int, StepRevision]:
        """Fingerprint raw rows, optionally inspecting them during the same scan."""
        revisions = {}
        for row in map(_step_row, self._selected_rows(_STEP_COLUMNS, indices, reader)):
            revisions[row.idx] = step_revision(row)
            if visit is not None:
                visit(row)
        return revisions

    def revisions(self) -> dict[int, StepRevision]:
        return self.step_revisions()

    def gen_metadata(self) -> Iterator[GenMetadata]:
        for idx, data, size in self._rows('SELECT idx, data, size FROM gen_metadata ORDER BY idx'):
            if idx < 0 or not _blob(data) or not _int(size) or size < 0:
                raise Unreadable('Invalid Antigravity gen_metadata row')
            yield GenMetadata(idx, data, size)

    def executor_metadata(self) -> Iterator[IndexedBlob]:
        yield from self._indexed_blobs('executor_metadata')

    def parent_references(self) -> Iterator[IndexedBlob]:
        yield from self._indexed_blobs('parent_references')

    def battle_mode_infos(self) -> Iterator[IndexedBlob]:
        yield from self._indexed_blobs('battle_mode_infos')

    def _indexed_blobs(self, table: str) -> Iterator[IndexedBlob]:
        for idx, data in self._rows(f'SELECT idx, data FROM {table} ORDER BY idx'):
            if idx < 0 or not _blob(data):
                raise Unreadable(f'Invalid Antigravity {table} row')
            yield IndexedBlob(idx, data)

    def trajectory_metadata_blob(self) -> bytes | None:
        row = next(self._rows("SELECT data FROM trajectory_metadata_blob WHERE id = 'main'"), None)
        if row is None:
            return None
        if not _blob(row[0]):
            raise Unreadable('Invalid Antigravity trajectory_metadata_blob row')
        return row[0]


def _inside_home(directory: int, home: os.stat_result) -> bool:
    info = os.fstat(directory)
    with ExitStack() as parents:
        while not os.path.samestat(info, home):
            directory = os.open('..', _DIR_FLAGS, dir_fd=directory)
            parents.callback(os.close, directory)
            parent = os.fstat(directory)
            if os.path.samestat(info, parent):
                return False
            info = parent
    return True


@contextmanager
def _snapshot_directory(home: int) -> Iterator[Path]:
    # tempfile's implicit root can probe TMPDIR by creating a file. Check the
    # system roots against the open source home before creating anything.
    home_info = os.fstat(home)
    for candidate in _SNAPSHOT_TEMP_ROOTS:
        with ExitStack() as stack:
            try:
                root = _open_directory(candidate)
                stack.callback(os.close, root)
                if _inside_home(root, home_info):
                    continue
                name = stack.enter_context(TemporaryDirectory(prefix='mv2-agy-', dir=f'/proc/self/fd/{root}'))
            except OSError:
                continue
            yield Path(name)
            return
    raise Unreadable('No safe temporary directory outside the Antigravity home')


def _is_cantopen(error: sqlite3.Error) -> bool:
    code = getattr(error, 'sqlite_errorcode', None)
    return isinstance(code, int) and (code & 0xFF) == sqlite3.SQLITE_CANTOPEN


def _connect_immutable(uri: str, reader: TranscriptReader | None) -> sqlite3.Connection:
    for attempt in range(_IMMUTABLE_OPEN_RETRIES + 1):
        _check(reader)
        try:
            return sqlite3.connect(uri, uri=True)
        except sqlite3.Error as error:
            if not _is_cantopen(error) or attempt == _IMMUTABLE_OPEN_RETRIES:
                raise Unreadable('Invalid Antigravity SQLite database') from error
            _check(reader)
            if attempt > 0:
                delay = _IMMUTABLE_RETRY_DELAY
                if reader is not None:
                    delay = min(delay, reader.deadline - time.monotonic())
                if delay > 0:
                    time.sleep(delay)
    raise AssertionError('unreachable')


@contextmanager
def _open_immutable(fd: int, size: int, home: int, *, signatures: _SnapshotSignatures,
                    reader: TranscriptReader | None = None) -> Iterator[Database]:
    _check(reader)
    _page_size(os.pread(fd, 100, 0), size)
    with ExitStack() as stack:
        if sys.platform == 'darwin':
            path = Path(f'/dev/fd/{fd}')
        else:
            # Linux SQLite resolves /dev/fd symlinks back to a mutable pathname.
            # Copy from the anchored descriptor to a private path in fixed-size chunks.
            directory = stack.enter_context(_snapshot_directory(home))
            path = directory / 'snapshot.db'
            with path.open('wb') as target:
                offset = 0
                while offset < size:
                    _check(reader)
                    chunk = os.pread(fd, min(_READ_CHUNK_BYTES, size - offset), offset)
                    if not chunk:
                        raise _ChangedSnapshot('Antigravity database changed while reading')
                    target.write(chunk)
                    offset += len(chunk)
        connection = _connect_immutable(path.as_uri() + '?mode=ro&immutable=1', reader)
        stack.callback(connection.close)
        yield _checked_database(connection, signatures, reader)


def _checked_database(connection: sqlite3.Connection, signatures: _SnapshotSignatures,
                      reader: TranscriptReader | None) -> Database:
    _check(reader)
    if reader is not None:
        connection.set_progress_handler(lambda: time.monotonic() >= reader.deadline, 1000)
    try:
        connection.execute('PRAGMA trusted_schema = OFF')
        connection.execute('PRAGMA temp_store = MEMORY')
        connection.execute('PRAGMA query_only = ON')
        _check_schema(connection)
    except sqlite3.Error as error:
        _check(reader)
        raise Unreadable('Invalid Antigravity SQLite database') from error
    finally:
        if reader is not None:
            connection.set_progress_handler(None, 0)
    _check(reader)
    return Database(connection, signatures=signatures, reader=reader)


@contextmanager
def _open_image(data: bytes | bytearray, wal: bytes | bytearray, *, signatures: _SnapshotSignatures = (None, None),
                reader: TranscriptReader | None = None) -> Iterator[Database]:
    _check(reader)
    if len(data) > MAX_DATABASE_BYTES or len(wal) > MAX_WAL_BYTES:
        raise SnapshotTooLarge('Antigravity database or WAL exceeds the snapshot size limit')
    image = _overlay_wal(data, wal, _page_size(data), reader=reader)
    # A standalone deserialized image cannot reference a WAL.
    image[18:20] = b'\1\1'
    connection = sqlite3.connect(':memory:')
    try:
        try:
            connection.deserialize(image)
        except sqlite3.Error as error:
            raise Unreadable('Invalid Antigravity SQLite database') from error
        del image, data, wal
        yield _checked_database(connection, signatures, reader)
    finally:
        connection.close()


@contextmanager
def _conversation_directory(home: str | os.PathLike):
    with ExitStack() as dirs:
        try:
            root = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
            dirs.callback(os.close, root)
            directory = os.open('conversations', _DIR_FLAGS, dir_fd=root)
            dirs.callback(os.close, directory)
        except FileNotFoundError:
            yield None
            return
        except OSError as error:
            raise Unreadable("Antigravity database files can't be read safely") from error
        yield root, directory


def database_signatures(home: str | os.PathLike, native_id: str, *,
                        reader: TranscriptReader | None = None) -> _SnapshotSignatures:
    """Identify an already validated snapshot without opening SQLite or copying its files."""
    name = f'{normalize_session_id(native_id)}.db'
    _check(reader)
    with _conversation_directory(home) as directories, ExitStack() as files:
        if directories is None:
            return None, None
        _, directory = directories
        try:
            _, info = _open_file(files, directory, name)
            if info is None:
                return None, None
            _, wal = _open_file(files, directory, name + '-wal')
        except OSError as error:
            raise Unreadable("Antigravity database files can't be read safely") from error
        _check(reader)
        return _signature(info), _signature(wal)


@contextmanager
def open_database(home: str | os.PathLike, native_id: str, *,
                  reader: TranscriptReader | None = None) -> Iterator[Database | None]:
    """Open the exact conversation ID under home, or yield None for clean absence.

    Conversation paths below the supplied home must be free of symlinks.
    A closed database must remain unchanged through the end of the context.
    """
    name = f'{normalize_session_id(native_id)}.db'
    _check(reader)
    with _conversation_directory(home) as directories:
        if directories is None:
            yield None
            return
        root, directory = directories
        for attempt in range(_SNAPSHOT_ATTEMPTS):
            with ExitStack() as files:
                _check(reader)
                try:
                    database = files.enter_context(_read_snapshot(root, directory, name, reader=reader))
                except (_ChangedSnapshot, _TruncatedWALCommit):
                    if attempt == _SNAPSHOT_ATTEMPTS - 1:
                        raise
                    _wait_to_retry(reader)
                    continue
                except OSError as error:
                    raise Unreadable("Antigravity database files can't be read safely") from error
                _check(reader)
                yield database
                _check(reader)
                return


@contextmanager
def open_bytes(data: bytes) -> Iterator[Database]:
    """Open a standalone trajectory database image in memory."""
    with _open_image(data, b'') as database:
        yield database


def write_database(
    meta: TrajectoryMeta, steps: Iterable[StepRow], *, trajectory_metadata_blob: bytes | None = None,
    gen_metadata: Iterable[GenMetadata] = (), executor_metadata: Iterable[IndexedBlob] = (),
    parent_references: Iterable[IndexedBlob] = (), battle_mode_infos: Iterable[IndexedBlob] = (),
) -> bytes:
    """Return a resumable version 1 Antigravity database without writing files."""
    connection = sqlite3.connect(':memory:')
    try:
        connection.execute('PRAGMA temp_store = MEMORY')
        connection.execute(f'PRAGMA page_size = {_WRITE_PAGE_SIZE}')
        connection.execute(f'PRAGMA max_page_count = {MAX_DATABASE_BYTES // _WRITE_PAGE_SIZE}')
        connection.execute(f'PRAGMA user_version = {USER_VERSION}')
        for table, declarations in _TABLES.items():
            connection.execute(f'CREATE TABLE {table} ({", ".join(declarations)})')
        connection.execute('CREATE INDEX idx_steps_step_type ON steps(step_type)')
        connection.execute('CREATE INDEX idx_steps_status ON steps(status)')

        connection.execute('INSERT INTO trajectory_meta VALUES (?, ?, ?, ?)', astuple(meta))
        for row in steps:
            _validate_step(row)
            connection.execute(f'INSERT INTO steps ({_STEP_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                               astuple(row))
        if trajectory_metadata_blob is not None:
            connection.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (trajectory_metadata_blob,))
        connection.executemany('INSERT INTO gen_metadata VALUES (?, ?, ?)', map(astuple, gen_metadata))
        for name, rows in (('executor_metadata', executor_metadata), ('parent_references', parent_references),
                           ('battle_mode_infos', battle_mode_infos)):
            connection.executemany(f'INSERT INTO {name} VALUES (?, ?)', map(astuple, rows))
        connection.commit()
        return connection.serialize()
    finally:
        connection.close()
