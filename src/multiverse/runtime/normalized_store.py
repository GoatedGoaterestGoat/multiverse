"""Core's per-agent stored normalized transcript under state/agents/UUID/normalized-2/.

Each conversation gets one subfolder (named by canonical UUID) with:
- log.jsonl: append-only JSONL of typed content records (authoritative)
- media/<sha256>: content-addressed raw media bytes (mode 0600, deduplicated)
- position.json: small atomic commit record (log_gen, log_offset, per-session resume state,
  compact rewind/compaction lists, and written-prefix boundaries)
- index.dat: descriptor-anchored hash-bucket byte-offset index (rebuildable from log.jsonl)

When the adapter provides `transcript_view` or `normalization_view` and the native transcript
is readable, that view is the single source of truth for history order (sorted in stored order
for normalized reads), tip, gap, summary, cursors, divergence, and in-context boundaries,
while this store supplies the normalized entry/turn content in O(page) reads. The store's own
history marks apply only where the native transcript cannot answer (deleted rewound rows,
unrecorded retention cleanup, written prefixes, or a deleted native transcript).

All paths under normalized-2/ are validated (canonical UUIDs and SHA-256 hex digests) and
accessed strictly through directory file descriptors with O_NOFOLLOW and O_NONBLOCK.
"""
from __future__ import annotations

import base64
from bisect import bisect_left
from collections import OrderedDict
from collections.abc import Container, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from itertools import accumulate
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time
from typing import Any

from ..harnesses.types import (
    NormalizeIncrementalRequest,
    NormalizeIncrementalResult,
    NormalizeWriteResult,
    NormalizedEntryUpdate,
    NormalizedResultLink,
    NormalizedRewind,
    NormalizedRowRecord,
    NormalizedTurnMeta,
    SessionHandle,
    TranscriptRowsChanged,
    TranscriptUnavailable,
    WrittenRowLink,
)
from ..plugins.access import Denied
from ..plugins.agent_files import AgentGone
from ..store import now as utc_now, uid
from ..universe import records
from . import effects, native, normalized_index, run_environment, transcripts

STORE_DIR = 'normalized-2'
_LEGACY_STORE_DIR = 'normalized'
_MAX_LEGACY_REGISTRY_BYTES = 1024 * 1024
_LEGACY_STORE_GONE_MESSAGE = (
    'An earlier version of mv2 stored this conversation, and its harness file is gone. '
    'mv2 no longer reads that store; run mv2 migrate-transcripts --apply to convert it.'
)
_LEGACY_STORE_WILDCARD_UNAVAILABLE_MESSAGE = (
    "mv2 can't read the older transcript store in this universe, so it can't tell whether "
    "that store kept this conversation, and the harness has no file for it. "
    "`mv2 doctor` says what's wrong with the store."
)
_LEGACY_STORE_WILDCARD_PENDING_MESSAGE = (
    "The harness has no file for this conversation yet, and mv2 can't read the older "
    "transcript store in this universe to tell whether that store kept it. "
    "`mv2 doctor` says what's wrong with the store."
)
STORE_SCHEMA = 2
NORM_CURSOR_PREFIX = 'mv2-norm-v2:'
_LEGACY_NORM_CURSOR_PREFIX = 'mv2-norm-v1:'
_NORM_POS_PREFIX = 'norm2:'
_CONVERTED_NORM_POS_PREFIX = 'norm2c:'
_LEGACY_NORM_POS_PREFIX = 'norm:'
_DIR_MODE = 0o700
_FILE_MODE = 0o600
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MEDIA_KINDS = frozenset({'image', 'audio', 'file', 'resource'})
_CONV_ID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_STATE_FILE_RE = re.compile(r'^state-[0-9a-f]{32}\.json$')
_TRY_SYNC_SECONDS = 0.5
_TRY_SYNC_MAX_ROWS = 64
_READ_SYNC_BATCH_ROWS = 512
_MAX_AMBIGUOUS_COPY_BATCHES = 64
_CHECK_STRIDE = 256
_LOCK_POLL_SECONDS = 0.01
_MAX_ALIAS_DEPTH = 8
_META_JSON_MAX_BYTES = 4 * 1024 * 1024
_STATE_JSON_MAX_BYTES = 256 * 1024 * 1024
_STATE_READ_CHUNK = 256 * 1024

_CLEARABLE_TURN_FIELDS = frozenset({
    'kind', 'source', 'source_harness', 'source_format',
    'started_at', 'ended_at', 'in_context',
    'end_state', 'end_reason', 'model', 'effort', 'usage', 'native', 'public_id',
})
_WRITTEN_OPENER_FIELDS = frozenset({'kind', 'source', 'source_harness', 'source_format', 'started_at'})


# ---------------------------------------------------------------------------
# Strict path component validation & descriptor-relative no-follow I/O
# ---------------------------------------------------------------------------


def _require_conv_id(conv_id: Any) -> str:
    if not isinstance(conv_id, str) or not _CONV_ID_RE.fullmatch(conv_id):
        raise transcripts.Unavailable('Stored normalized conversation identifier is invalid', state='error')
    return conv_id


def _require_sha256(digest: Any) -> str:
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise transcripts.Unavailable('Stored normalized media reference is invalid', state='error')
    return digest


def _open_private_dir(target: Path | str, *, dir_fd: int | None = None, create: bool) -> int | None:
    """Open a private 0700 directory without following symlinks; optionally create it."""
    path_arg = os.fspath(target)
    try:
        fd = os.open(path_arg, _DIR_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        if not create:
            return None
        try:
            os.mkdir(path_arg, _DIR_MODE, dir_fd=dir_fd)
        except FileExistsError:
            pass
        try:
            fd = os.open(path_arg, _DIR_FLAGS, dir_fd=dir_fd)
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.EINVAL):
                raise transcripts.Unavailable(
                    'Normalized transcript directory is not a regular folder', state='error') from None
            raise
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.EINVAL):
            raise transcripts.Unavailable(
                'Normalized transcript directory is not a regular folder', state='error') from None
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise transcripts.Unavailable('Normalized transcript directory is not a regular folder', state='error')
        if create and (stat.S_IMODE(info.st_mode) & 0o077):
            os.fchmod(fd, _DIR_MODE)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _dir_handle(target: Path | str, *, dir_fd: int | None = None, create: bool):
    fd = _open_private_dir(target, dir_fd=dir_fd, create=create)
    try:
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


_open_regular_at = normalized_index.open_regular_at


def _read_private_bytes_at(dir_fd: int, name: str, *, max_bytes: int | None = None, reader=None) -> bytes | None:
    if reader is not None:
        reader.check()
    try:
        fd = _open_regular_at(dir_fd, name, os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as handle:
        if max_bytes is None:
            return handle.read()
        data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise transcripts.Unavailable(f'Stored normalized record {name!r} exceeds size bound', state='error')
        return data


def _read_private_json_at(dir_fd: int, name: str, *, reader=None) -> dict[str, Any] | None:
    raw = _read_private_bytes_at(dir_fd, name, max_bytes=_META_JSON_MAX_BYTES, reader=reader)
    if raw is None:
        return None
    if reader is not None:
        reader.check()
    try:
        data = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as error:
        raise transcripts.Unavailable(f'Stored normalized record {name!r} is damaged: {error}', state='error') from None
    if not isinstance(data, dict):
        raise transcripts.Unavailable(f'Stored normalized record {name!r} must hold a JSON object', state='error')
    return data


def _write_private_bytes_at(dir_fd: int, name: str, data: bytes) -> None:
    """Atomically write a private 0600 file inside dir_fd via exclusive temp + fsync + replace."""
    temp_name = f'.write-{uid()}'
    fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, _FILE_MODE, dir_fd=dir_fd)
    replaced = False
    try:
        os.fchmod(fd, _FILE_MODE)
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(temp_name, dir_fd=dir_fd)
            except OSError:
                pass


def _write_private_json_at(
    dir_fd: int,
    name: str,
    payload: Mapping[str, Any],
    *,
    max_bytes: int | None = _META_JSON_MAX_BYTES,
) -> None:
    encoded = (json.dumps(payload, indent=2, ensure_ascii=True, sort_keys=True) + '\n').encode('utf-8')
    if max_bytes is not None and len(encoded) > max_bytes:
        raise transcripts.Unavailable(
            f'Stored normalized record {name!r} exceeds size bound ({len(encoded)} bytes)',
            state='error',
        )
    _write_private_bytes_at(dir_fd, name, encoded)


def _load_session_state(conv_fd: int, sess_pos: Mapping[str, Any], *, reader=None) -> dict[str, Any] | None:
    """Load an adapter's opaque resume state from its own file (unbounded by _META_JSON_MAX_BYTES) or inline."""
    state_file = sess_pos.get('state_file')
    if state_file is None:
        inline = sess_pos.get('state')
        return inline if isinstance(inline, dict) else None
    if not isinstance(state_file, str) or not _STATE_FILE_RE.fullmatch(state_file):
        raise transcripts.Unavailable('Stored normalized adapter state reference is invalid', state='error')
    if reader is not None:
        reader.check()
    try:
        fd = _open_regular_at(conv_fd, state_file, os.O_RDONLY)
    except FileNotFoundError:
        raise transcripts.Unavailable(f'Stored normalized adapter state file {state_file!r} is missing', state='error') from None
    chunks: list[bytes] = []
    total = 0
    with os.fdopen(fd, 'rb') as handle:
        while True:
            if reader is not None:
                reader.check()
            chunk = handle.read(_STATE_READ_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > _STATE_JSON_MAX_BYTES:
                raise transcripts.Unavailable(f'Stored normalized adapter state {state_file!r} exceeds size bound', state='error')
            chunks.append(chunk)
    try:
        data = json.loads(b''.join(chunks).decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as error:
        raise transcripts.Unavailable(f'Stored normalized adapter state {state_file!r} is damaged: {error}', state='error') from None
    if not isinstance(data, dict):
        raise transcripts.Unavailable(f'Stored normalized adapter state {state_file!r} must hold a JSON object', state='error')
    return data


def _prepare_session_state(
    conv_fd: int,
    sess_pos: dict[str, Any],
    state: Mapping[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """Persist adapter state into a crash-safe content-addressed file under conv_fd; return (validated_state, old_file)."""
    try:
        encoded = json.dumps(dict(state), ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
        parsed = json.loads(encoded.decode('utf-8'))
    except (TypeError, ValueError) as error:
        raise transcripts.Unavailable(f'Adapter incremental state must be JSON-safe: {error}', state='error') from None
    if len(encoded) > _STATE_JSON_MAX_BYTES:
        raise transcripts.Unavailable('Adapter incremental state exceeds size bound', state='error')
    digest = hashlib.sha256(encoded).hexdigest()[:32]
    fname = f'state-{digest}.json'
    old_file = sess_pos.get('state_file')
    if old_file != fname:
        _write_private_bytes_at(conv_fd, fname, encoded)
    sess_pos['state_file'] = fname
    sess_pos['state'] = None
    return parsed, (old_file if isinstance(old_file, str) and old_file != fname else None)


def _cleanup_old_state_file(conv_fd: int, position: Mapping[str, Any], old_file: str | None) -> None:
    """Unlink a superseded state file AFTER position.json commits, only if no session still references it."""
    if not old_file or not isinstance(old_file, str) or not _STATE_FILE_RE.fullmatch(old_file):
        return
    for sinfo in (position.get('sessions') or {}).values():
        if isinstance(sinfo, dict) and sinfo.get('state_file') == old_file:
            return
    try:
        os.unlink(old_file, dir_fd=conv_fd)
    except OSError:
        pass


@contextmanager
def _store_lock(agent_dir: Path, *, create: bool = True, blocking: bool = True, reader=None):
    """Acquire the exclusive lock on normalized-2/.store.lock and yield the normalized-2/ directory fd.

    When `reader` is provided with `blocking=True`, polls nonblocking flock against `reader.check()`
    so a held lock can never outwait the caller's read deadline.
    """
    if reader is not None:
        reader.check()
    agent_dir = Path(agent_dir)
    if not agent_dir.is_dir():
        raise AgentGone(f'Agent folder {agent_dir} is gone; it was removed or moved')
    with _dir_handle(agent_dir / STORE_DIR, create=create) as store_fd:
        if store_fd is None:
            yield None
            return
        lock_fd = _open_regular_at(store_fd, '.store.lock', os.O_RDWR | os.O_CREAT, _FILE_MODE)
        try:
            if stat.S_IMODE(os.fstat(lock_fd).st_mode) & 0o077:
                os.fchmod(lock_fd, _FILE_MODE)
            if blocking and reader is not None:
                while True:
                    reader.check()
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(_LOCK_POLL_SECONDS)
            else:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            try:
                yield store_fd
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


@contextmanager
def _conv_handle(store_fd: int, conv_id: str, *, create: bool):
    _require_conv_id(conv_id)
    with _dir_handle(conv_id, dir_fd=store_fd, create=create) as conv_fd:
        if conv_fd is None:
            yield None
            return
        if create:
            with _dir_handle('media', dir_fd=conv_fd, create=True):
                pass
        yield conv_fd


# ---------------------------------------------------------------------------
# Conversation registry & compact position helpers
# ---------------------------------------------------------------------------


def _session_key(harness: str, native_id: str) -> str:
    return f'{harness}:{native_id}'


def _load_registry(store_fd: int, *, reader=None) -> dict[str, Any]:
    data = _read_private_json_at(store_fd, 'conversations.json', reader=reader)
    if data is None:
        return {'schema': STORE_SCHEMA, 'sessions': {}, 'conversations': {}}
    if (data.get('schema') != STORE_SCHEMA
            or not isinstance(data.get('sessions'), dict)
            or not isinstance(data.get('conversations'), dict)):
        raise transcripts.Unavailable('Stored normalized conversation registry is damaged', state='error')
    for sess_key, conv_id in data['sessions'].items():
        if not isinstance(sess_key, str) or not sess_key:
            raise transcripts.Unavailable('Stored normalized conversation registry is damaged', state='error')
        _require_conv_id(conv_id)
    for conv_id, info in data['conversations'].items():
        _require_conv_id(conv_id)
        if not isinstance(info, dict):
            raise transcripts.Unavailable('Stored normalized conversation registry is damaged', state='error')
    return data


def _save_registry(store_fd: int, registry: Mapping[str, Any]) -> None:
    _write_private_json_at(store_fd, 'conversations.json', registry)


def _new_session_meta(harness: str, native_id: str) -> dict[str, Any]:
    return {
        'harness': harness,
        'native_id': native_id,
        'written_through': None,
        'written_from_session': None,
        'written_turns': {},
        'copied_from_sessions': [],
        'copied_max_row_seq': 0,
        'owned_native_ids': [],
        'state': None,
        'state_file': None,
        'first_row': None,
        'last_row': None,
        'last_row_seq': 0,
        'row_count': 0,
        'turn_count': 0,
        'next_session_ord': None,
        'last_seen_conv_offset': None,
        'copy_matching': False,
        'unresolved': False,
        'cwd': None,
        'title': None,
        'system': None,
        'gap': None,
        'summary': None,
        'lost': [],
        'compactions': [],
    }


def _new_position(conv_id: str, *, schema_version: int = 1, catalog_version: int = 1) -> dict[str, Any]:
    _require_conv_id(conv_id)
    return {
        'schema': STORE_SCHEMA,
        'conv_id': conv_id,
        'log_gen': uid(),
        'schema_version': schema_version,
        'catalog_version': catalog_version,
        'log_offset': 0,
        'next_seq': 1,
        'last_seq': 0,
        'next_row_seq': 1,
        'last_row_seq': 0,
        'applied_cuts': [],
        'rewinds': [],
        'sessions': {},
    }


def _load_position(conv_fd: int, conv_id: str, *, reader=None) -> dict[str, Any]:
    _require_conv_id(conv_id)
    data = _read_private_json_at(conv_fd, 'position.json', reader=reader)
    if data is None:
        return _new_position(conv_id)
    if (data.get('schema') != STORE_SCHEMA
            or data.get('conv_id') != conv_id
            or not isinstance(data.get('log_gen'), str) or not _CONV_ID_RE.fullmatch(data['log_gen'])
            or type(data.get('log_offset')) is not int or data['log_offset'] < 0
            or type(data.get('next_seq')) is not int or data['next_seq'] < 1
            or not isinstance(data.get('sessions'), dict)):
        raise transcripts.Unavailable('Stored normalized position record is damaged', state='error')
    data.setdefault('last_seq', data['next_seq'] - 1)
    data.setdefault('next_row_seq', 1)
    data.setdefault('last_row_seq', data['next_row_seq'] - 1)
    data.setdefault('applied_cuts', [])
    data.setdefault('rewinds', [])
    for skey, sinfo in data['sessions'].items():
        if not isinstance(sinfo, dict):
            raise transcripts.Unavailable('Stored normalized position record is damaged', state='error')
        sinfo.setdefault('written_through', None)
        sinfo.setdefault('written_from_session', None)
        sinfo.setdefault('written_turns', {})
        sinfo.setdefault('copied_from_sessions', [])
        sinfo.setdefault('copied_max_row_seq', 0)
        sinfo.setdefault('owned_native_ids', [])
        sinfo.setdefault('state', None)
        sinfo.setdefault('state_file', None)
        sinfo.setdefault('first_row', None)
        sinfo.setdefault('last_row', None)
        sinfo.setdefault('last_row_seq', 0)
        sinfo.setdefault('row_count', 0)
        sinfo.setdefault('turn_count', 0)
        sinfo.setdefault('next_session_ord', None)
        sinfo.setdefault('last_seen_conv_offset', None)
        sinfo.setdefault('copy_matching', False)
        sinfo.setdefault('unresolved', False)
        sinfo.setdefault('cwd', None)
        sinfo.setdefault('title', None)
        sinfo.setdefault('system', None)
        sinfo.setdefault('gap', None)
        sinfo.setdefault('summary', None)
        sinfo.setdefault('lost', [])
        sinfo.setdefault('compactions', [])
    return data


def _save_position(conv_fd: int, position: Mapping[str, Any]) -> None:
    _write_private_json_at(conv_fd, 'position.json', position)


def _session_entry(position: Mapping[str, Any], harness: str, native_id: str) -> dict[str, Any] | None:
    direct = position['sessions'].get(_session_key(harness, native_id))
    if isinstance(direct, dict):
        return direct
    for sinfo in position['sessions'].values():
        if isinstance(sinfo, dict) and sinfo.get('native_id') == native_id:
            return sinfo
    return None


def _recover_log(conv_fd: int, committed_offset: int) -> None:
    """Truncate any uncommitted trailing bytes from a crashed append; fail closed on missing bytes."""
    try:
        fd = _open_regular_at(conv_fd, 'log.jsonl', os.O_RDWR)
    except FileNotFoundError:
        if committed_offset != 0:
            raise transcripts.Unavailable('Stored normalized log is missing committed bytes', state='error')
        return
    try:
        size = os.fstat(fd).st_size
        if size < committed_offset:
            raise transcripts.Unavailable('Stored normalized log is shorter than its committed offset', state='error')
        if size > committed_offset:
            os.ftruncate(fd, committed_offset)
            os.fsync(fd)
    finally:
        os.close(fd)


def _append_log_records(
    conv_fd: int,
    committed_offset: int,
    items: list[dict[str, Any]],
) -> tuple[int, list[tuple[dict[str, Any], int, int]]]:
    """Append JSONL records at committed_offset, fsync, and return (new_offset, [(rec, off, len), ...])."""
    if not items:
        return committed_offset, []
    _recover_log(conv_fd, committed_offset)
    chunks: list[bytes] = []
    spans: list[tuple[dict[str, Any], int, int]] = []
    cursor = committed_offset
    for item in items:
        encoded = json.dumps(item, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
        spans.append((item, cursor, len(encoded)))
        line = encoded + b'\n'
        chunks.append(line)
        cursor += len(line)
    payload = b''.join(chunks)
    fd = _open_regular_at(conv_fd, 'log.jsonl', os.O_WRONLY | os.O_CREAT | os.O_APPEND, _FILE_MODE)
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) & 0o077:
            os.fchmod(fd, _FILE_MODE)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        return os.fstat(fd).st_size, spans
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Content-addressed media externalization / hydration (descriptor-relative)
# ---------------------------------------------------------------------------


def _store_media_blob(media_fd: int, raw: bytes) -> str:
    digest = hashlib.sha256(raw).hexdigest()
    try:
        fd = _open_regular_at(media_fd, digest, os.O_RDONLY)
        os.close(fd)
        return digest
    except FileNotFoundError:
        _write_private_bytes_at(media_fd, digest, raw)
        return digest


def _externalize_media_part(part: Any, media_fd: int) -> Any:
    """Externalize inline base64 bytes on a real ContentPart dict only (never raw tool arguments)."""
    if not isinstance(part, dict):
        return part
    if part.get('kind') in _MEDIA_KINDS and isinstance(part.get('data'), str):
        raw = base64.b64decode(part['data'].encode('ascii'), validate=True)
        digest = _store_media_blob(media_fd, raw)
        out = {k: v for k, v in part.items() if k != 'data'}
        out['media_ref'] = digest
        if 'size_bytes' not in out:
            out['size_bytes'] = len(raw)
        return out
    return part


def _externalize_parts_list(parts: Any, media_fd: int) -> Any:
    if not isinstance(parts, list):
        return parts
    return [_externalize_media_part(p, media_fd) for p in parts]


def _externalize_tool_call_body(body: Any, media_fd: int) -> Any:
    if not isinstance(body, dict):
        return body
    tool = body.get('tool')
    args = body.get('arguments')
    if not isinstance(args, dict):
        return body
    if tool == 'spawn_agent' and isinstance(args.get('prompt_parts'), list):
        new_args = {**args, 'prompt_parts': _externalize_parts_list(args['prompt_parts'], media_fd)}
        return {**body, 'arguments': new_args}
    if tool == 'message_agent' and isinstance(args.get('message_parts'), list):
        new_args = {**args, 'message_parts': _externalize_parts_list(args['message_parts'], media_fd)}
        return {**body, 'arguments': new_args}
    return body


def _externalize_tool_result_body(body: Any, media_fd: int) -> Any:
    if not isinstance(body, dict):
        return body
    out = dict(body)
    if isinstance(out.get('content'), list):
        out['content'] = _externalize_parts_list(out['content'], media_fd)
    if out.get('tool') == 'run_script' and isinstance(out.get('detail'), dict):
        detail = out['detail']
        if isinstance(detail.get('actions'), list):
            new_actions = []
            for act in detail['actions']:
                if isinstance(act, dict):
                    new_act = dict(act)
                    if isinstance(new_act.get('call'), dict):
                        new_act['call'] = _externalize_tool_call_body(new_act['call'], media_fd)
                    if isinstance(new_act.get('result'), dict):
                        new_act['result'] = _externalize_tool_result_body(new_act['result'], media_fd)
                    new_actions.append(new_act)
                else:
                    new_actions.append(act)
            out['detail'] = {**detail, 'actions': new_actions}
    return out


def _externalize_media(entry_data: Any, media_fd: int) -> Any:
    """Replace inline base64 bytes ONLY on schema-defined media part fields of an encoded Entry."""
    if not isinstance(entry_data, dict):
        return entry_data
    kind = entry_data.get('kind')
    body = entry_data.get('body')
    if not isinstance(body, dict):
        return entry_data
    if kind in ('text', 'prompt') and isinstance(body.get('parts'), list):
        return {**entry_data, 'body': {**body, 'parts': _externalize_parts_list(body['parts'], media_fd)}}
    if kind in ('harness_note', 'task_notice', 'agent_message') and isinstance(body.get('content'), list):
        return {**entry_data, 'body': {**body, 'content': _externalize_parts_list(body['content'], media_fd)}}
    if kind == 'tool_call':
        return {**entry_data, 'body': _externalize_tool_call_body(body, media_fd)}
    if kind == 'tool_result':
        return {**entry_data, 'body': _externalize_tool_result_body(body, media_fd)}
    if kind == 'compaction' and isinstance(body.get('kept'), list):
        return {**entry_data, 'body': {**body, 'kept': [_externalize_media(item, media_fd) for item in body['kept']]}}
    return entry_data


def _hydrate_media_part(
    part: Any,
    media_fd: int | None,
    *,
    include_media: bool,
    byte_counter: list[int],
    reader=None,
) -> Any:
    if not isinstance(part, dict):
        return part
    if part.get('kind') in _MEDIA_KINDS and isinstance(part.get('media_ref'), str):
        digest = _require_sha256(part['media_ref'])
        out = {k: v for k, v in part.items() if k != 'media_ref'}
        if include_media:
            if reader is not None:
                reader.check()
            blob = _read_private_bytes_at(media_fd, digest) if media_fd is not None else None
            if blob is None:
                out['missing'] = True
            else:
                byte_counter[0] += len(blob)
                out['data'] = base64.b64encode(blob).decode('ascii')
        return out
    return part


def _hydrate_parts_list(parts: Any, media_fd: int | None, *, include_media: bool, byte_counter: list[int], reader=None) -> Any:
    if not isinstance(parts, list):
        return parts
    return [
        _hydrate_media_part(p, media_fd, include_media=include_media, byte_counter=byte_counter, reader=reader)
        for p in parts
    ]


def _hydrate_tool_call_body(body: Any, media_fd: int | None, *, include_media: bool, byte_counter: list[int], reader=None) -> Any:
    if not isinstance(body, dict):
        return body
    tool = body.get('tool')
    args = body.get('arguments')
    if not isinstance(args, dict):
        return body
    if tool == 'spawn_agent' and isinstance(args.get('prompt_parts'), list):
        new_args = {**args, 'prompt_parts': _hydrate_parts_list(
            args['prompt_parts'], media_fd, include_media=include_media, byte_counter=byte_counter, reader=reader)}
        return {**body, 'arguments': new_args}
    if tool == 'message_agent' and isinstance(args.get('message_parts'), list):
        new_args = {**args, 'message_parts': _hydrate_parts_list(
            args['message_parts'], media_fd, include_media=include_media, byte_counter=byte_counter, reader=reader)}
        return {**body, 'arguments': new_args}
    return body


def _hydrate_tool_result_body(body: Any, media_fd: int | None, *, include_media: bool, byte_counter: list[int], reader=None) -> Any:
    if not isinstance(body, dict):
        return body
    out = dict(body)
    if isinstance(out.get('content'), list):
        out['content'] = _hydrate_parts_list(
            out['content'], media_fd, include_media=include_media, byte_counter=byte_counter, reader=reader)
    if out.get('tool') == 'run_script' and isinstance(out.get('detail'), dict):
        detail = out['detail']
        if isinstance(detail.get('actions'), list):
            new_actions = []
            for act in detail['actions']:
                if isinstance(act, dict):
                    new_act = dict(act)
                    if isinstance(new_act.get('call'), dict):
                        new_act['call'] = _hydrate_tool_call_body(
                            new_act['call'], media_fd, include_media=include_media,
                            byte_counter=byte_counter, reader=reader)
                    if isinstance(new_act.get('result'), dict):
                        new_act['result'] = _hydrate_tool_result_body(
                            new_act['result'], media_fd, include_media=include_media,
                            byte_counter=byte_counter, reader=reader)
                    new_actions.append(new_act)
                else:
                    new_actions.append(act)
            out['detail'] = {**detail, 'actions': new_actions}
    return out


def _hydrate_media(
    entry_data: Any,
    media_fd: int | None,
    *,
    include_media: bool,
    byte_counter: list[int],
    reader=None,
) -> Any:
    """Restore media bytes ONLY on schema-defined media part fields of an encoded Entry."""
    if not isinstance(entry_data, dict):
        return entry_data
    kind = entry_data.get('kind')
    body = entry_data.get('body')
    if not isinstance(body, dict):
        return entry_data
    if kind in ('text', 'prompt') and isinstance(body.get('parts'), list):
        return {**entry_data, 'body': {**body, 'parts': _hydrate_parts_list(
            body['parts'], media_fd, include_media=include_media, byte_counter=byte_counter, reader=reader)}}
    if kind in ('harness_note', 'task_notice', 'agent_message') and isinstance(body.get('content'), list):
        return {**entry_data, 'body': {**body, 'content': _hydrate_parts_list(
            body['content'], media_fd, include_media=include_media, byte_counter=byte_counter, reader=reader)}}
    if kind == 'tool_call':
        return {**entry_data, 'body': _hydrate_tool_call_body(
            body, media_fd, include_media=include_media, byte_counter=byte_counter, reader=reader)}
    if kind == 'tool_result':
        return {**entry_data, 'body': _hydrate_tool_result_body(
            body, media_fd, include_media=include_media, byte_counter=byte_counter, reader=reader)}
    if kind == 'compaction' and isinstance(body.get('kept'), list):
        return {**entry_data, 'body': {**body, 'kept': [
            _hydrate_media(item, media_fd, include_media=include_media, byte_counter=byte_counter, reader=reader)
            for item in body['kept']
        ]}}
    return entry_data


# ---------------------------------------------------------------------------
# Conversation lookup & copy matching
# ---------------------------------------------------------------------------


def _find_conversation_by_native_id(registry: Mapping[str, Any], harness: str, native_id: str) -> str | None:
    direct = registry['sessions'].get(_session_key(harness, native_id))
    if direct is not None:
        return _require_conv_id(direct)
    suffix = f':{native_id}'
    for key, conv_id in registry['sessions'].items():
        if key.endswith(suffix):
            return _require_conv_id(conv_id)
    return None


def _unshared_nids(position: Mapping[str, Any]) -> frozenset[str]:
    """Return native session IDs (and any rotated physical IDs they own) marked as unshared."""
    out: set[str] = set()
    for s in (position.get('sessions') or {}).values():
        if not isinstance(s, Mapping) or not s.get('unshared'):
            continue
        nid = s.get('native_id')
        if isinstance(nid, str) and nid:
            out.add(nid)
        for owned in (s.get('owned_native_ids') or ()):
            if isinstance(owned, str) and owned:
                out.add(owned)
    return frozenset(out)


def _all_known_rows(
    store_fd: int,
    registry: Mapping[str, Any],
    harness: str,
    *,
    reader=None,
) -> tuple[frozenset[str], dict[str, list[tuple[str, str]]], dict[str, dict[str, dict[str, str]]]]:
    """Return `(known_row_ids, member_owners, targets_by_conv)` across conversations of `harness`."""
    row_owners: dict[str, list[tuple[str, str]]] = {}
    targets_by_conv: dict[str, dict[str, dict[str, str]]] = {}
    seen_convs: set[str] = set()
    for sess_key, conv_id in registry['sessions'].items():
        if reader is not None:
            reader.check()
        if not sess_key.startswith(f'{harness}:') or conv_id in seen_convs:
            continue
        seen_convs.add(conv_id)
        with _conv_handle(store_fd, conv_id, create=False) as conv_fd:
            if conv_fd is None:
                continue
            pos = _load_position(conv_fd, conv_id, reader=reader)
            conv_targets = normalized_index.list_all_native_row_targets(
                conv_fd, pos['log_offset'], reader=reader)
            unshared = _unshared_nids(pos)
            if unshared:
                conv_targets = {
                    row_id: filtered
                    for row_id, sess_map in conv_targets.items()
                    if (filtered := {
                        owner_nid: target_nid
                        for owner_nid, target_nid in sess_map.items()
                        if owner_nid not in unshared and target_nid not in unshared
                    })
                }
            targets_by_conv[conv_id] = conv_targets
            for row_id, sess_map in conv_targets.items():
                dest = row_owners.setdefault(row_id, [])
                for owner_nid in sess_map:
                    pair = (conv_id, owner_nid)
                    if pair not in dest:
                        dest.append(pair)
    return frozenset(row_owners), row_owners, targets_by_conv


def _candidate_conversations(
    matched_rows: tuple[str, ...],
    row_owners: Mapping[str, list[tuple[str, str]]],
) -> set[str] | None:
    """Return the set of conversations that contain every recognized row in `matched_rows`, or None if none matched."""
    if not matched_rows:
        return None
    candidate_sets: list[set[str]] = []
    for rid in matched_rows:
        owners = row_owners.get(rid)
        if owners:
            candidate_sets.append({cid for cid, _ in owners})
    if not candidate_sets:
        return None
    return set.intersection(*candidate_sets)


def _resolve_in_conv_session_owner(
    matched_rows: Sequence[str],
    conv_targets: Mapping[str, Mapping[str, str]],
    *,
    exclude_nid: str | None = None,
) -> tuple[str, str | list[str] | None, bool]:
    """Check whether `matched_rows` resolves concrete row targets unambiguously inside a conversation.

    Returns `(state, proved_owner, matched_agree)`:
      - `('unique', owner_or_list_or_None, True)`: unambiguous (either a single session owns all matched rows,
        all candidate sessions agree on the same concrete target for every row in `conv_targets`, or every
        matched row has only one distinct concrete target).
      - `('ambiguous', None, matched_agree)`: multiple candidate sessions own all matched rows AND disagree on
        the concrete target of at least one row in `conv_targets` (`matched_agree` is True when they still agree
        on every row in `matched_rows` itself).
      - `('conflict', None, False)`: no single session owns all matched rows and at least one matched row has
        multiple distinct concrete targets.
    """
    per_row_sets: list[set[str]] = []
    has_multi_target_matched = False
    for rid in matched_rows:
        if not isinstance(rid, str) or rid not in conv_targets:
            continue
        sess_map = {s: t for s, t in conv_targets[rid].items() if s != exclude_nid}
        if not sess_map:
            continue
        if len(set(sess_map.values())) > 1:
            has_multi_target_matched = True
        per_row_sets.append(set(sess_map))
    common = set.intersection(*per_row_sets) if per_row_sets else set()
    if len(common) == 1:
        return 'unique', next(iter(common)), True
    if len(common) > 1:
        matched_targets = {
            conv_targets[rid][s]
            for rid in matched_rows
            if isinstance(rid, str) and rid in conv_targets
            for s in common
            if s in conv_targets[rid]
        }
        sole_target = next(iter(matched_targets)) if len(matched_targets) == 1 else None
        # Hold ambiguous prefixes whenever sessions in `common` disagree on any concrete target OR
        # a session other than `sole_target` owns a distinguishing row that another candidate lacks.
        distinguishable = any(
            len({sess_map[s] for s in common if s in sess_map}) > 1
            or (
                any(s in sess_map and s != sole_target for s in common)
                and any(s not in sess_map for s in common)
            )
            for sess_map in conv_targets.values()
        )
        matched_agree = all(
            len({conv_targets[rid][s] for s in common if s in conv_targets[rid]}) <= 1
            for rid in matched_rows
            if isinstance(rid, str) and rid in conv_targets
        )
        concrete_in_common = common & matched_targets
        fallback_owner: str | list[str] = (
            next(iter(concrete_in_common))
            if matched_agree and len(concrete_in_common) == 1
            else sorted(common)
        )
        if not distinguishable:
            return 'unique', fallback_owner, True
        return 'ambiguous', fallback_owner, matched_agree
    if not has_multi_target_matched:
        return 'unique', None, True
    return 'conflict', None, False


def _pick_row_owner(
    conv_id: str,
    sess_map: Mapping[str, str],
    proved_set: set[str],
    exclude_nid: str | None,
) -> list[tuple[str, str]] | None:
    if exclude_nid is not None and sess_map.get(exclude_nid) == exclude_nid:
        return None  # it has the row itself
    other = {s: t for s, t in sess_map.items() if s != exclude_nid}
    if not other:
        return None
    if proved_set:
        cand_sessions = [s for s in other if s in proved_set]
        cand_targets = {other[s] for s in cand_sessions}
        if len(cand_targets) == 1:
            sole_target = next(iter(cand_targets))
            # Preserve the unique proved matched session so _apply_batch inherits its fork-time
            # alias cutoff instead of flattening prematurely to the concrete owner.
            chosen = cand_sessions[0] if len(cand_sessions) == 1 else sole_target
            return [(conv_id, chosen)]
        if len(cand_targets) > 1:
            return None
    all_targets = set(other.values())
    if len(all_targets) == 1:
        return [(conv_id, next(iter(all_targets)))]
    return None


def _narrow_conv_row_owners(
    conv_id: str,
    conv_targets: Mapping[str, Mapping[str, str]],
    proved_owner: str | Sequence[str] | None,
    *,
    exclude_nid: str | None = None,
) -> dict[str, list[tuple[str, str]]]:
    """Build deterministic single-owner row map inside `conv_id` for copy matching.

    Copy-matching invariant (shared identically at join and slice reload):
      1. If proved candidate session(s) `proved_owner` own `r` and agree on one concrete target `T`,
         `r` binds to `T` (if they disagree on `r`, omit `r`).
      2. Else if every other session in `conv_id` holding `r` points to one concrete target `T`,
         `r` inherits from `T`.
      3. Else (`r` has multiple concrete targets and `proved_owner` does not select one), `r` is omitted
         from `row_owners` and `known_rows` so the adapter emits `r` cleanly rather than choosing by order.
    """
    if isinstance(proved_owner, str):
        proved_set: set[str] = {proved_owner}
    elif isinstance(proved_owner, (list, tuple, set, frozenset)):
        proved_set = {s for s in proved_owner if isinstance(s, str)}
    else:
        proved_set = set()
    out: dict[str, list[tuple[str, str]]] = {}
    for r, sess_map in conv_targets.items():
        picked = _pick_row_owner(conv_id, sess_map, proved_set, exclude_nid)
        if picked is not None:
            out[r] = picked
    return out


class _LazyConvKnownRows:
    """Index-backed membership container for known_rows inside an already-registered conversation.

    Avoids streaming log.jsonl on every sync when a conversation has multiple sessions; resolves
    each queried row ID and its match owner on demand against the same locked index snapshot.
    """

    def __init__(
        self,
        idx: normalized_index.HashIndex,
        conv_id: str,
        session_nids: Sequence[str],
        *,
        exclude_nid: str,
        proved_owner: str | Sequence[str] | None = None,
        unshared_nids: frozenset[str] = frozenset(),
    ):
        self._idx: normalized_index.HashIndex | None = idx
        self._conv_id = conv_id
        self._session_nids = tuple(dict.fromkeys(session_nids))
        self._exclude_nid = exclude_nid
        self._unshared_nids = frozenset(unshared_nids)
        if isinstance(proved_owner, str):
            self._proved_set: set[str] = {proved_owner}
        elif isinstance(proved_owner, (list, tuple, set, frozenset)):
            self._proved_set = {s for s in proved_owner if isinstance(s, str)}
        else:
            self._proved_set = set()
        self._owners: dict[str, list[tuple[str, str]] | None] = {}

    def __bool__(self) -> bool:
        return any(n != self._exclude_nid and n not in self._unshared_nids for n in self._session_nids)

    def _concrete_target(self, nid: str, rid: str) -> str | None:
        if self._idx is None:
            return None
        recs = self._idx.get_all(normalized_index.row_key(nid, rid))
        if not recs:
            return None
        if any(r.get('k') == 'row' and r.get('sh') is False for r in recs):
            return None
        if any(r.get('k') in ('row', 'w') for r in recs):
            return nid
        first_alias = next((r for r in recs if r.get('k') == 'a' and r.get('nr') is True), None)
        if first_alias is None:
            return nid if any(r.get('k') == 'e' for r in recs) else None
        cur_nid = first_alias.get('to_nid')
        cur_row = first_alias.get('to_row') or rid
        visited = {(nid, rid)}
        while (isinstance(cur_nid, str) and cur_nid
               and (cur_nid, cur_row) not in visited and len(visited) < _MAX_ALIAS_DEPTH):
            visited.add((cur_nid, cur_row))
            trecs = self._idx.get_all(normalized_index.row_key(cur_nid, cur_row))
            if any(r.get('k') == 'row' and r.get('sh') is False for r in trecs):
                return None
            if not trecs or any(r.get('k') in ('row', 'w') for r in trecs):
                return cur_nid
            nxt = next((r for r in trecs if r.get('k') == 'a' and r.get('nr') is True), None)
            if nxt is None:
                return cur_nid
            cur_nid = nxt.get('to_nid')
            cur_row = nxt.get('to_row') or cur_row
        return cur_nid if isinstance(cur_nid, str) and cur_nid else None

    def resolve(self, rid: object) -> list[tuple[str, str]] | None:
        if not isinstance(rid, str) or not rid:
            return None
        if rid in self._owners:
            return self._owners[rid]
        if self._idx is None:
            return None
        sess_map: dict[str, str] = {}
        for nid in self._session_nids:
            if nid in self._unshared_nids:
                continue
            target = self._concrete_target(nid, rid)
            if target is not None and target not in self._unshared_nids:
                sess_map[nid] = target
        picked = _pick_row_owner(self._conv_id, sess_map, self._proved_set, self._exclude_nid)
        self._owners[rid] = picked
        return picked

    def __contains__(self, rid: object) -> bool:
        return self.resolve(rid) is not None

    def owners_for(self, row_ids: Sequence[str]) -> dict[str, list[tuple[str, str]]]:
        out: dict[str, list[tuple[str, str]]] = {}
        for rid in row_ids:
            if isinstance(rid, str) and rid and rid not in out:
                picked = self.resolve(rid)
                if picked is not None:
                    out[rid] = picked
        return out

    def rebind(self, idx: normalized_index.HashIndex | None) -> None:
        self._idx = idx
        self._owners.clear()


class _FilteredKnownRows:
    """View of `known_rows` that excludes rows whose local turn could not be proved on replay."""

    def __init__(self, inner: Container[str], excluded: set[str]):
        self._inner = inner
        self._excluded = excluded

    def __bool__(self) -> bool:
        return bool(self._inner)

    def __contains__(self, rid: object) -> bool:
        if isinstance(rid, str) and rid in self._excluded:
            return False
        return rid in self._inner


def _validate_matched_row_turns(matched_row_turns: Any) -> Mapping[str, str | None]:
    if not isinstance(matched_row_turns, Mapping):
        raise transcripts.Unavailable('The harness returned invalid matched_row_turns', state='error')
    for k, v in matched_row_turns.items():
        if not isinstance(k, str) or not k or (v is not None and (not isinstance(v, str) or not v)):
            raise transcripts.Unavailable('The harness returned invalid matched_row_turns', state='error')
    return matched_row_turns


def _find_unproved_matched_turns(
    position: Mapping[str, Any],
    idx: normalized_index.HashIndex,
    harness: str,
    native_id: str,
    to_apply: Sequence[NormalizeIncrementalResult],
    owners_for,
) -> set[str]:
    """Return matched row IDs omitted from `matched_row_turns` (replayed as the session's own)."""
    lookup = _RowLookup(idx)
    unproved: set[str] = set()
    for batch_res in to_apply:
        mrt = _validate_matched_row_turns(batch_res.matched_row_turns)
        for rid in batch_res.matched_rows:
            if not isinstance(rid, str) or not rid:
                continue
            if lookup.row_info(native_id, rid) is not None:
                continue
            if rid not in mrt:
                unproved.add(rid)
    return unproved


def _register_session(
    registry: dict[str, Any],
    harness: str,
    native_id: str,
    conv_id: str,
    *,
    has_written: bool | None = None,
) -> None:
    _require_conv_id(conv_id)
    key = _session_key(harness, native_id)
    registry['sessions'][key] = conv_id
    is_new = conv_id not in registry['conversations']
    info = registry['conversations'].setdefault(conv_id, {'created_at': utc_now(), 'sessions': []})
    if has_written is False and is_new:
        info['has_written'] = False
    elif has_written is True and info.get('has_written') is False:
        info['has_written'] = True
    if key not in info['sessions']:
        info['sessions'].append(key)


# ---------------------------------------------------------------------------
# Index lookup helpers (O(1) per row / turn, honoring pending in-batch writes)
# ---------------------------------------------------------------------------


class _RowLookup:
    """Combines on-disk index.dat with pending records from the current uncommitted batch."""

    def __init__(self, idx: normalized_index.HashIndex):
        self.idx = idx
        self.pending: dict[str, list[dict[str, Any]]] = {}

    def add_pending(self, key: str, val: dict[str, Any]) -> None:
        self.pending.setdefault(key, []).append(val)

    def get(self, key: str) -> list[dict[str, Any]]:
        disk = self.idx.get_all(key)
        extra = self.pending.get(key)
        return disk + extra if extra else disk

    def row_info(self, native_id: str, native_row: str) -> dict[str, Any] | None:
        """Return summary {row_seq, boundary_seq, turn_id, seqs, has_entries, recs} for (native_id, native_row)."""
        recs = self.get(normalized_index.row_key(native_id, native_row))
        if not recs:
            return None
        row_seq: int | None = None
        row_seqs: set[int] = set()
        boundary_seq = 0
        turn_id: str | None = None
        written_ord: int | None = None
        cum_row_seq: int | None = None
        session_ord: int | None = None
        seqs: list[int] = []
        by_part: dict[int, int] = {}
        for r in recs:
            k = r.get('k')
            if k == 'row':
                row_seq = r.get('rs', row_seq)
                if r.get('rs') is not None:
                    row_seqs.add(r['rs'])
                boundary_seq = r.get('bs', boundary_seq)
                if r.get('so') is not None:
                    session_ord = r['so']
                if r.get('t') is not None:
                    turn_id = r['t']
                for s in r.get('seqs') or ():
                    if s not in seqs:
                        seqs.append(s)
            elif k == 'e':
                if row_seq is None:
                    row_seq = r.get('rs', 0)
                if r.get('rs') is not None:
                    row_seqs.add(r['rs'])
                if r.get('t') is not None:
                    turn_id = r['t']
                s = r.get('seq')
                if s is not None:
                    if s not in seqs:
                        seqs.append(s)
                    by_part[r.get('p', 0)] = s
                    boundary_seq = max(boundary_seq, s)
            elif k == 'w':
                if r.get('src_rs') is not None:
                    row_seqs.add(r['src_rs'])
                    if row_seq is None:
                        row_seq = r['src_rs']
                    else:
                        row_seq = max(row_seq or 0, r['src_rs'])
                if r.get('wo') is not None:
                    written_ord = r['wo'] if written_ord is None else max(written_ord, r['wo'])
                if r.get('crs') is not None:
                    cum_row_seq = r['crs'] if cum_row_seq is None else max(cum_row_seq, r['crs'])
                if r.get('t') is not None and turn_id is None:
                    turn_id = r['t']
                s = r.get('src_seq')
                if s is not None:
                    if s not in seqs:
                        seqs.append(s)
                    by_part[r.get('lo', len(by_part))] = s
                    boundary_seq = max(boundary_seq, s)
            elif k == 'a':
                if r.get('rs') is not None:
                    row_seqs.add(r['rs'])
                    if row_seq is None:
                        row_seq = r['rs']
                if session_ord is None and r.get('so') is not None:
                    session_ord = r['so']
                if r.get('t') is not None and turn_id is None:
                    turn_id = r['t']
                # Follow alias to populate seqs/by_part/row_seqs for updates & multi-link written causes on copied/rotated rows.
                target = self._resolve_alias(r['to_nid'], r['to_row'], visited={(native_id, native_row)})
                if target is not None:
                    if row_seq is None:
                        row_seq = target['row_seq']
                    if r.get('kind') != 'retained':
                        row_seqs.update(target['row_seqs'])
                    if turn_id is None:
                        turn_id = target['turn_id']
                    if written_ord is None and target.get('written_ord') is not None:
                        written_ord = target['written_ord']
                    if cum_row_seq is None and target.get('cum_row_seq') is not None:
                        cum_row_seq = target['cum_row_seq']
                    boundary_seq = max(boundary_seq, target['boundary_seq'])
                    for s in target['seqs']:
                        if s not in seqs:
                            seqs.append(s)
                    for p, s in target['by_part'].items():
                        by_part.setdefault(p, s)
        return {
            'row_seq': row_seq if row_seq is not None else 0,
            'row_seqs': row_seqs,
            'boundary_seq': boundary_seq,
            'turn_id': turn_id,
            'written_ord': written_ord,
            'cum_row_seq': cum_row_seq,
            'session_ord': session_ord,
            'seqs': seqs,
            'by_part': by_part,
            'recs': recs,
        }

    def _resolve_alias(
        self,
        native_id: str,
        native_row: str,
        *,
        visited: set[tuple[str, str]],
    ) -> dict[str, Any] | None:
        if len(visited) >= _MAX_ALIAS_DEPTH or (native_id, native_row) in visited:
            return None
        visited.add((native_id, native_row))
        return self.row_info(native_id, native_row)

    def resolve_target(self, native_id: str, native_row: str) -> tuple[str, str, str]:
        """Resolve `(native_id, native_row)` once to `(concrete_nid, concrete_row, access)`.

        `access` is `'own'` (concrete `row`/`w` or not yet stored), `'shared'` (writable `match`/`rotate`
        alias chain), or `'retained'` (any hop crosses a read-only writer-retained source alias).
        """
        cur_nid, cur_row = native_id, native_row
        visited: set[tuple[str, str]] = {(cur_nid, cur_row)}
        access = 'own'
        while len(visited) < _MAX_ALIAS_DEPTH:
            recs = self.get(normalized_index.row_key(cur_nid, cur_row))
            if not recs or any(r.get('k') in ('row', 'w') for r in recs):
                break
            nxt = next((r for r in recs if r.get('k') == 'a' and r.get('to_nid') and r.get('to_row')), None)
            if nxt is None:
                break
            if nxt.get('kind') == 'retained':
                access = 'retained'
            elif access == 'own':
                access = 'shared'
            pair = (nxt['to_nid'], nxt['to_row'])
            if pair in visited:
                break
            visited.add(pair)
            cur_nid, cur_row = pair
        return cur_nid, cur_row, access

    def resolve_concrete(self, native_id: str, native_row: str) -> tuple[str, str]:
        """Follow alias hops to the concrete owning `(native_id, native_row)` so new aliases stay 1-hop."""
        concrete_nid, concrete_row, _ = self.resolve_target(native_id, native_row)
        return concrete_nid, concrete_row

    def is_retained(self, native_id: str, native_row: str) -> bool:
        """Whether `(native_id, native_row)` reaches a read-only writer-retained source alias."""
        return self.resolve_target(native_id, native_row)[2] == 'retained'

    def find_row_anywhere(
        self,
        position: Mapping[str, Any],
        preferred_nid: str,
        native_row: str,
    ) -> tuple[str, dict[str, Any]] | None:
        info = self.row_info(preferred_nid, native_row)
        if info is not None:
            return preferred_nid, info
        for sinfo in position['sessions'].values():
            other_nid = sinfo.get('native_id')
            if isinstance(other_nid, str) and other_nid and other_nid != preferred_nid:
                info = self.row_info(other_nid, native_row)
                if info is not None:
                    return other_nid, info
        return None


# ---------------------------------------------------------------------------
# Rewind evaluation (O(rewinds) in memory — never rewrites 80k index entries)
# ---------------------------------------------------------------------------


def _session_rewinds(
    position: Mapping[str, Any],
    native_id: str,
    *,
    conv_fd: int = -1,
    log_fd: int = -1,
    committed_offset: int | None = None,
    idx: normalized_index.HashIndex | None = None,
    max_count: int | None = None,
    reader=None,
) -> list[dict[str, Any]]:
    """Return rewinds applicable to session `native_id`, hydrating compact log-backed `mode == 'rows'` lists lazily."""
    raw_matches: list[dict[str, Any]] = []
    needs_log = False
    all_rewinds = position.get('rewinds') or ()
    if max_count is not None:
        all_rewinds = all_rewinds[:max_count]
    for rw in all_rewinds:
        sess_nid = rw.get('session_native_id')
        src_nid = rw.get('source_native_id')
        if sess_nid == native_id or (sess_nid is None and src_nid in (None, native_id)):
            raw_matches.append(rw)
            if rw.get('mode') == 'rows' and 'off_rows' not in rw and 'log_o' in rw and 'log_l' in rw:
                needs_log = True
    if not raw_matches:
        return []
    opened_fd = -1
    use_fd = log_fd
    bound = committed_offset if committed_offset is not None else position.get('log_offset')
    try:
        if needs_log and use_fd < 0 and conv_fd >= 0 and (bound is None or bound > 0):
            opened_fd = _open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY)
            use_fd = opened_fd
        out: list[dict[str, Any]] = []
        for rw in raw_matches:
            if rw.get('mode') == 'rows':
                if 'off_rows' not in rw and 'log_o' in rw and 'log_l' in rw and use_fd >= 0:
                    rec = normalized_index.read_log_record_at(
                        use_fd, rw['log_o'], rw['log_l'],
                        committed_offset=bound, index=idx, reader=reader,
                    )
                    hydrated = dict(rw)
                    hydrated['off_rows'] = frozenset(rec.get('off_rows') or ())
                    hydrated['on_rows'] = frozenset(rec.get('on_rows') or ())
                    hydrated['off_seqs'] = frozenset(rec.get('off_seqs') or ())
                    hydrated['on_seqs'] = frozenset(rec.get('on_seqs') or ())
                    hydrated['off_row_seqs'] = frozenset(rec.get('off_row_seqs') or ())
                    hydrated['on_row_seqs'] = frozenset(rec.get('on_row_seqs') or ())
                    if 'off_kept' in rec:
                        hydrated['off_kept'] = rec['off_kept']
                    if 'on_kept' in rec:
                        hydrated['on_kept'] = rec['on_kept']
                    out.append(hydrated)
                else:
                    hydrated = dict(rw)
                    hydrated['off_rows'] = frozenset(rw.get('off_rows') or ())
                    hydrated['on_rows'] = frozenset(rw.get('on_rows') or ())
                    hydrated['off_seqs'] = frozenset(rw.get('off_seqs') or ())
                    hydrated['on_seqs'] = frozenset(rw.get('on_seqs') or ())
                    hydrated['off_row_seqs'] = frozenset(rw.get('off_row_seqs') or ())
                    hydrated['on_row_seqs'] = frozenset(rw.get('on_row_seqs') or ())
                    out.append(hydrated)
            else:
                out.append(rw)
        return out
    finally:
        if opened_fd >= 0:
            os.close(opened_fd)


def _is_row_abandoned(
    native_row: str,
    row_seq: int,
    seq: int | None,
    init_abandoned: bool,
    rewinds: list[dict[str, Any]],
    *,
    written_ord: int | None = None,
    session_ord: int | None = None,
) -> bool:
    """Evaluate a row/entry's saved abandoned mark from recorded rewinds (never inferred)."""
    abandoned = init_abandoned
    for rw in rewinds:
        mode = rw.get('mode')
        if mode == 'cut':
            cut_w_ord = rw.get('cut_written_ord')
            if cut_w_ord is not None and written_ord is not None:
                if written_ord > cut_w_ord:
                    abandoned = True
                continue
            cut_so = rw.get('cut_session_ord')
            at_so = rw.get('at_session_ord')
            if written_ord is not None and cut_w_ord is None and cut_so is not None:
                continue  # a cut at a post-write own row never abandons a written prefix row
            if cut_so is not None and session_ord is not None:
                if session_ord > cut_so and (at_so is None or session_ord <= at_so):
                    abandoned = True
                continue
            cut_rseq = rw.get('cut_row_seq')
            at_rseq = rw.get('at_row_seq')
            if cut_rseq is not None:
                if row_seq > cut_rseq and (at_rseq is None or row_seq <= at_rseq):
                    abandoned = True
            elif seq is not None:
                cut_seq = rw.get('cut_seq', 0)
                at_seq = rw.get('at_seq')
                if seq > cut_seq and (at_seq is None or seq <= at_seq):
                    abandoned = True
        elif mode == 'rows':
            if native_row in (rw.get('off_rows') or ()) or (seq is not None and seq in (rw.get('off_seqs') or ())):
                abandoned = True
            if (native_row in (rw.get('on_rows') or ())
                    or (seq is not None and seq in (rw.get('on_seqs') or ()))
                    or (not native_row and row_seq in (rw.get('on_row_seqs') or ()))):
                abandoned = False
    return abandoned


def _written_as(
    idx: normalized_index.HashIndex,
    native_id: str,
    row_id: str,
    row_seq: int | None,
    sess_pos: Mapping[str, Any],
) -> tuple[str, int | None]:
    """Name a change's cause as this session stores it: the step its source row was written as, matched by row sequence because both sides may use the same row names."""
    copied_from = sess_pos.get('copied_from_sessions') or ()
    if sess_pos.get('written_from_session') or copied_from:
        for nid in (native_id, *copied_from):
            for r in idx.get_all(normalized_index.written_src_key(nid, row_id)):
                if r.get('rs') == row_seq:
                    return r['row'], r['wo']
        for nid in (native_id, *copied_from):
            for r in idx.get_all(normalized_index.row_key(nid, row_id)):
                if r.get('k') == 'w' and r.get('wo') is not None and r.get('src_rs') == row_seq:
                    return row_id, r['wo']
    return row_id, None


def _equivalent_row_ids(
    idx: normalized_index.HashIndex,
    native_id: str,
    row_id: str,
) -> set[str]:
    """Return `row_id` plus all rotate-alias equivalents in `native_id` (bounded)."""
    seen = {row_id}
    queue = [row_id]
    limit = _MAX_ALIAS_DEPTH * 4
    while queue and len(seen) < limit:
        cur = queue.pop()
        for r in idx.get_all(normalized_index.row_key(native_id, cur)):
            if r.get('k') == 'a' and r.get('kind') == 'rotate':
                tgt = r.get('to_row')
                if isinstance(tgt, str) and tgt and tgt not in seen:
                    seen.add(tgt)
                    queue.append(tgt)
        for r in idx.get_all(normalized_index.alias_target_key(native_id, cur)):
            if r.get('k') == 'at':
                al = r.get('row')
                if isinstance(al, str) and al and al not in seen:
                    seen.add(al)
                    queue.append(al)
    return seen


def _row_in_view_set(
    idx: normalized_index.HashIndex,
    native_id: str,
    row_id: str,
    view_ids: set[str],
    *,
    has_rotate: bool = True,
) -> bool:
    if row_id in view_ids:
        return True
    if not has_rotate:
        return False
    return any(equiv in view_ids for equiv in _equivalent_row_ids(idx, native_id, row_id))


def _min_opt(a: int | None, b: int | None) -> int | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def _written_source_fallbacks(
    position: Mapping[str, Any],
    sess_pos: Mapping[str, Any],
    native_id: str,
    *,
    conv_fd: int = -1,
    log_fd: int = -1,
    idx: normalized_index.HashIndex | None = None,
    reader=None,
) -> tuple[tuple[str, int | None, list[dict[str, Any]], Mapping[str, Any]], ...]:
    """Return write-time `(src_nid, max_rseq, src_rewinds_at_write, src_sess)` snapshots across written and copied provenance."""
    fallbacks: list[tuple[str, int | None, list[dict[str, Any]], Mapping[str, Any]]] = []
    seen_src: set[str] = set()
    sessions_by_nid = {
        sinfo.get('native_id'): sinfo
        for sinfo in (position.get('sessions') or {}).values()
        if isinstance(sinfo, Mapping) and isinstance(sinfo.get('native_id'), str)
    }
    visited: set[tuple[str, bool]] = {(native_id, False), (native_id, True)}
    queue: list[tuple[Mapping[str, Any], int | None, int | None, bool, int]] = [(sess_pos, None, None, False, 0)]
    while queue:
        cur, cur_max, cur_rw, behind_written, depth = queue.pop(0)
        if depth >= _MAX_ALIAS_DEPTH:
            continue
        wf = cur.get('written_from_session')
        if wf and wf != native_id:
            next_max = _min_opt(cur_max, cur.get('written_max_row_seq'))
            next_rw = _min_opt(cur_rw, cur.get('written_source_rewind_count'))
            if wf not in seen_src:
                seen_src.add(wf)
                wf_rewinds = _session_rewinds(
                    position, wf, conv_fd=conv_fd, log_fd=log_fd, idx=idx,
                    max_count=next_rw, reader=reader,
                )
                fallbacks.append((wf, next_max, wf_rewinds, sessions_by_nid.get(wf) or {}))
            if (wf, True) not in visited and wf in sessions_by_nid:
                visited.add((wf, True))
                queue.append((sessions_by_nid[wf], next_max, next_rw, True, depth + 1))
        cur_nid = cur.get('native_id') or native_id
        copied_max = cur.get('copied_max_row_seq') or None
        for copied_nid in cur.get('copied_from_sessions') or ():
            if not copied_nid or copied_nid == native_id:
                continue
            target_sess = sessions_by_nid.get(copied_nid)
            # Only a written session drops unmapped zero-entry rows from its source; a native copy already
            # owns every row (including zero-entry rows) it inherited, so never fall back past a native copy
            # into a non-written ancestor whose rewound or uncopied rows would falsely resurrect causes.
            if target_sess is None or not target_sess.get('written_from_session'):
                continue
            through = target_sess.get('written_through')
            # Some of a written source's facts come from zero-entry rows with no written row.
            # A copy that holds `written_through` holds all facts from that written prefix.
            complete = bool(through and idx is not None and idx.get_all(normalized_index.row_key(cur_nid, through)))
            next_max = cur_max if complete else _min_opt(cur_max, copied_max)
            if behind_written and copied_nid not in seen_src:
                seen_src.add(copied_nid)
                cp_rewinds = _session_rewinds(
                    position, copied_nid, conv_fd=conv_fd, log_fd=log_fd, idx=idx,
                    max_count=cur_rw, reader=reader,
                )
                fallbacks.append((copied_nid, next_max, cp_rewinds, sessions_by_nid.get(copied_nid) or {}))
            if (copied_nid, behind_written) not in visited and copied_nid in sessions_by_nid:
                visited.add((copied_nid, behind_written))
                queue.append((sessions_by_nid[copied_nid], next_max, cur_rw, behind_written, depth + 1))
    return tuple(fallbacks)


def _is_cause_known_to_session(
    idx: normalized_index.HashIndex,
    native_id: str,
    cb_row: str,
    cb_rseq: int | None,
    cb_wo: int | None,
    sess_pos: Mapping[str, Any],
    *,
    equivs: set[str] | None = None,
    has_rotate: bool = True,
    written_fallbacks: tuple[tuple[str, int | None, list[dict[str, Any]], Mapping[str, Any]], ...] = (),
) -> bool:
    """Whether `cb_row` (after `_written_as`) belongs to `native_id` (or its frozen write-time source) rather than a sibling fork."""
    if equivs is not None:
        names = equivs
    elif has_rotate:
        names = _equivalent_row_ids(idx, native_id, cb_row)
    else:
        names = {cb_row}
    for name in names:
        recs = idx.get_all(normalized_index.row_key(native_id, name))
        if not recs:
            continue
        if cb_wo is not None or cb_rseq is None:
            return True
        for r in recs:
            if r.get('k') not in ('row', 'a', 'w'):
                continue
            rs = r.get('rs')
            if rs is None and r.get('k') == 'w':
                rs = r.get('src_rs')
            if rs is not None and rs == cb_rseq:
                return True
            # An alias to a multi-link written row proves every k='w' src_rs on that exact concrete written row.
            if r.get('k') == 'a' and r.get('kind') != 'retained':
                to_nid = r.get('to_nid')
                to_row = r.get('to_row') or name
                if isinstance(to_nid, str) and to_nid and isinstance(to_row, str) and to_row:
                    for tr in idx.get_all(normalized_index.row_key(to_nid, to_row)):
                        if tr.get('k') == 'w' and tr.get('src_rs') == cb_rseq:
                            return True
    if cb_wo is None:
        for wf_nid, max_w_rseq, wf_rewinds, wf_sess in written_fallbacks:
            if max_w_rseq is not None and cb_rseq is not None and cb_rseq > max_w_rseq:
                continue
            wf_row, wf_wo = _written_as(idx, wf_nid, cb_row, cb_rseq, wf_sess)
            if wf_wo is not None:
                if not idx.get_all(normalized_index.row_key(wf_nid, wf_row)):
                    return False
                return not _is_row_abandoned(wf_row, cb_rseq or 0, None, False, wf_rewinds, written_ord=wf_wo)
            for r in idx.get_all(normalized_index.row_key(wf_nid, cb_row)):
                if r.get('k') not in ('row', 'a', 'w'):
                    continue
                rs = r.get('rs')
                if rs is None and r.get('k') == 'w':
                    rs = r.get('src_rs')
                matched_rs = cb_rseq is None or (rs is not None and rs == cb_rseq)
                if not matched_rs and r.get('k') == 'a' and r.get('kind') != 'retained':
                    to_nid = r.get('to_nid')
                    to_row = r.get('to_row') or cb_row
                    if isinstance(to_nid, str) and to_nid and isinstance(to_row, str) and to_row:
                        matched_rs = any(
                            tr.get('k') == 'w' and tr.get('src_rs') == cb_rseq
                            for tr in idx.get_all(normalized_index.row_key(to_nid, to_row))
                        )
                if matched_rs:
                    if _is_row_abandoned(cb_row, cb_rseq or 0, None, False, wf_rewinds, session_ord=r.get('so')):
                        return False
                    return True
    return False


def _is_kept_abandoned(
    comp_seq: int,
    kept_idx: int,
    kept_ref: str | None,
    init_abandoned: bool,
    rewinds: list[dict[str, Any]],
) -> bool:
    abandoned = init_abandoned
    for rw in rewinds:
        if rw.get('mode') != 'rows':
            continue
        if kept_ref and kept_ref in (rw.get('off_rows') or ()):
            abandoned = True
        if kept_ref and kept_ref in (rw.get('on_rows') or ()):
            abandoned = False
        if [comp_seq, kept_idx] in (rw.get('off_kept') or ()):
            abandoned = True
        if [comp_seq, kept_idx] in (rw.get('on_kept') or ()):
            abandoned = False
    return abandoned


# ---------------------------------------------------------------------------
# Applying an incremental batch (O(delta) append to log.jsonl + index.dat + tiny position.json)
# ---------------------------------------------------------------------------


def _ensure_session_turn_ord(
    lookup: _RowLookup,
    position: dict[str, Any],
    sess_pos: dict[str, Any],
    native_id: str,
    turn_id: str,
    log_items: list[dict[str, Any]],
    known_turns_in_batch: set[str],
    *,
    allocate_rseq: bool = False,
    fixed_rseq: int | None = None,
) -> int | None:
    if turn_id in known_turns_in_batch:
        return None
    if lookup.get(normalized_index.turn_rows_key(native_id, turn_id)) or lookup.get(
            normalized_index.turn_meta_key(native_id, turn_id)):
        known_turns_in_batch.add(turn_id)
        return None
    ord_idx = sess_pos['turn_count']
    sess_pos['turn_count'] = ord_idx + 1
    known_turns_in_batch.add(turn_id)
    if fixed_rseq is not None:
        declared_rseq = fixed_rseq
    else:
        declared_rseq = position['next_row_seq']
        if allocate_rseq:
            position['next_row_seq'] = declared_rseq + 1
            position['last_row_seq'] = declared_rseq
    rec = {'op': 'turn_ord', 'native_id': native_id, 'ord': ord_idx, 'turn_id': turn_id, 'rs': declared_rseq}
    log_items.append(rec)
    lookup.add_pending(normalized_index.turn_ord_key(native_id, ord_idx), {'k': 'to', 't': turn_id, 'rs': declared_rseq})
    return declared_rseq


def _record_compaction_summary(
    sess_pos: dict[str, Any],
    native_row: str,
    comp_seq: int,
    row_seq: int,
    entry_data: dict[str, Any],
) -> None:
    if entry_data.get('kind') != 'compaction':
        return
    body = entry_data.get('body') or {}
    has_covers = any(isinstance(c, str) for c in (body.get('covers') or ()))
    has_kept = bool(body.get('kept'))
    compactions = sess_pos.setdefault('compactions', [])
    for existing in compactions:
        if existing.get('seq') == comp_seq:
            existing['has_covers'] = has_covers
            existing['has_kept'] = has_kept
            existing.pop('covers', None)
            existing.pop('kept_refs', None)
            return
    compactions.append({
        'seq': comp_seq,
        'row_seq': row_seq,
        'native_row': native_row,
        'has_covers': has_covers,
        'has_kept': has_kept,
    })


def _cut_already_applied(applied_cuts: list[Any], session_nid: str, cut_by_row: str) -> bool:
    return [session_nid, cut_by_row] in applied_cuts


def _apply_rewind(
    position: dict[str, Any],
    lookup: _RowLookup,
    session_nid: str,
    rewind: NormalizedRewind,
    log_items: list[dict[str, Any]],
    pending_row_rewinds: list[tuple[int, dict[str, Any]]],
    *,
    dest_horizon_so: int | None = None,
) -> None:
    if rewind.cut_by_row is not None and _cut_already_applied(position['applied_cuts'], session_nid, rewind.cut_by_row):
        return
    source_nid = rewind.source_native_id or session_nid

    if rewind.off_rows or rewind.on_rows:
        off_seqs: list[int] = []
        on_seqs: list[int] = []
        off_row_seqs: list[int] = []
        on_row_seqs: list[int] = []
        for row_id in rewind.off_rows:
            found = lookup.find_row_anywhere(position, source_nid, row_id)
            if found is None:
                continue
            _, info = found
            off_seqs.extend(info['seqs'])
            if info['row_seq']:
                off_row_seqs.append(info['row_seq'])
        for row_id in rewind.on_rows:
            found = lookup.find_row_anywhere(position, source_nid, row_id)
            if found is None:
                continue
            _, info = found
            on_seqs.extend(info['seqs'])
            if info['row_seq']:
                on_row_seqs.append(info['row_seq'])
        rw_rec: dict[str, Any] = {
            'op': 'rewind',
            'mode': 'rows',
            'session_native_id': session_nid,
            'source_native_id': source_nid,
            'cut_after_row': rewind.cut_after_row,
            'cut_by_row': rewind.cut_by_row,
            'off_rows': list(rewind.off_rows),
            'on_rows': list(rewind.on_rows),
            'off_seqs': sorted(set(off_seqs)),
            'on_seqs': sorted(set(on_seqs)),
            'off_row_seqs': sorted(set(off_row_seqs)),
            'on_row_seqs': sorted(set(on_row_seqs)),
            'at': rewind.at,
        }
        log_idx = len(log_items)
        log_items.append(rw_rec)
        # Keep position.json tiny: long row lists stay only in log.jsonl, referenced by (log_o, log_l).
        compact: dict[str, Any] = {
            'mode': 'rows',
            'session_native_id': session_nid,
            'source_native_id': source_nid,
            'cut_after_row': rewind.cut_after_row,
            'cut_by_row': rewind.cut_by_row,
            'at': rewind.at,
        }
        position['rewinds'].append(compact)
        pending_row_rewinds.append((log_idx, compact))
    elif rewind.cut_before_first:
        rw_rec = {
            'op': 'rewind',
            'mode': 'cut',
            'session_native_id': session_nid,
            'source_native_id': source_nid,
            'cut_seq': 0,
            'cut_row_seq': 0,
            'cut_written_ord': 0,
            'at_seq': position['last_seq'],
            'at_row_seq': position['last_row_seq'],
            'cut_after_row': None,
            'cut_by_row': rewind.cut_by_row,
            'at': rewind.at,
        }
        if dest_horizon_so is not None:
            rw_rec['cut_session_ord'] = 0
            rw_rec['at_session_ord'] = dest_horizon_so
        log_items.append(rw_rec)
        compact = {k: v for k, v in rw_rec.items() if k != 'op'}
        position['rewinds'].append(compact)
    elif rewind.cut_after_row is not None:
        found = lookup.find_row_anywhere(position, source_nid, rewind.cut_after_row)
        if found is None:
            raise transcripts.Unavailable(
                f'Rewind target row {rewind.cut_after_row!r} was not found in the stored transcript',
                state='error',
            )
        _, info = found
        cut_w_ord = info.get('written_ord')
        cut_rseq = (
            info['cum_row_seq']
            if cut_w_ord is not None and info.get('cum_row_seq') is not None
            else info['row_seq']
        )
        if cut_w_ord is not None:
            cut_so: int | None = 0
        else:
            dest_info = lookup.row_info(session_nid, rewind.cut_after_row)
            cut_so = dest_info.get('session_ord') if dest_info is not None else None
            if cut_so is None:
                cut_so = info.get('session_ord')
        rw_rec = {
            'op': 'rewind',
            'mode': 'cut',
            'session_native_id': session_nid,
            'source_native_id': source_nid,
            'cut_seq': info['boundary_seq'],
            'cut_row_seq': cut_rseq,
            'at_seq': position['last_seq'],
            'at_row_seq': position['last_row_seq'],
            'cut_after_row': rewind.cut_after_row,
            'cut_by_row': rewind.cut_by_row,
            'at': rewind.at,
        }
        if cut_w_ord is not None:
            rw_rec['cut_written_ord'] = cut_w_ord
        if cut_so is not None:
            rw_rec['cut_session_ord'] = cut_so
            if dest_horizon_so is not None:
                rw_rec['at_session_ord'] = dest_horizon_so
        log_items.append(rw_rec)
        compact = {k: v for k, v in rw_rec.items() if k != 'op'}
        position['rewinds'].append(compact)
    else:
        return

    if rewind.cut_by_row is not None:
        position['applied_cuts'].append([session_nid, rewind.cut_by_row])


def _validate_result_link(link: Any) -> dict[str, Any] | None:
    """Validate an optional NormalizedResultLink and serialize it for log.jsonl."""
    if link is None:
        return None
    if (not isinstance(link, NormalizedResultLink)
            or not isinstance(link.call_row, str) or not link.call_row
            or type(link.answers) is not bool
            or type(link.in_call_turn) is not bool):
        raise transcripts.Unavailable('The harness returned an invalid NormalizedResultLink', state='error')
    return {
        'call_row': link.call_row,
        'answers': link.answers,
        'in_call_turn': link.in_call_turn,
    }


def _validate_row_line(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise transcripts.Unavailable('NormalizedRowRecord.line must be a mapping', state='error')
    ver, link, reply = raw.get('version'), raw.get('link'), raw.get('reply')
    if (type(ver) is not int or ver <= 0 or (link is not None and not isinstance(link, str))
            or (reply is not None and not isinstance(reply, str))):
        raise transcripts.Unavailable('NormalizedRowRecord.line has invalid link fields', state='error')
    out: dict[str, Any] = {'version': ver}
    if link is not None:
        out['link'] = link
    if reply is not None:
        out['reply'] = reply
    if 'summary_of' in raw:
        if not isinstance(raw['summary_of'], str) or not raw['summary_of']:
            raise transcripts.Unavailable('NormalizedRowRecord.line has invalid summary_of', state='error')
        out['summary_of'] = raw['summary_of']
    if 'call_rows' in raw:
        cr = raw['call_rows']
        if not isinstance(cr, (list, tuple)) or any(not isinstance(x, str) or not x for x in cr):
            raise transcripts.Unavailable('NormalizedRowRecord.line has invalid call_rows', state='error')
        if cr:
            out['call_rows'] = list(cr)
    if 'kept' in raw:
        kept, replaced, kf, fh, typed = (raw.get('kept'), raw.get('replaced'), raw.get('kept_first'), raw.get('from_here'), raw.get('typed'))
        if (not isinstance(kept, (list, tuple)) or any(not isinstance(x, str) for x in kept)
                or not isinstance(replaced, (list, tuple)) or any(not isinstance(x, str) for x in replaced)
                or type(kf) is not bool or type(fh) is not bool or (typed is not None and not isinstance(typed, str))):
            raise transcripts.Unavailable('NormalizedRowRecord.line has invalid boundary fields', state='error')
        out.update(kept=list(kept), kept_first=kf, from_here=fh, replaced=list(replaced), typed=typed)
    return out


def _compact_result_link(link: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(link, Mapping):
        return None
    call_row = link.get('cr') if 'cr' in link else link.get('call_row')
    if not isinstance(call_row, str) or not call_row:
        return None
    answers = bool(link.get('ans') if 'ans' in link else link.get('answers'))
    in_call_turn = bool(link.get('ict') if 'ict' in link else link.get('in_call_turn'))
    return {'cr': call_row, 'ans': answers, 'ict': in_call_turn}


def _expand_result_link(rl: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(rl, Mapping) or not isinstance(rl.get('cr'), str) or not rl['cr']:
        return None
    out: dict[str, Any] = {
        'call_row': rl['cr'],
        'answers': bool(rl.get('ans')),
        'in_call_turn': bool(rl.get('ict')),
    }
    if isinstance(rl.get('cid'), str) and rl['cid']:
        out['call_id'] = rl['cid']
    return out


def _collect_media_refs(obj: Any, media_fd: int | None, out: dict[str, bytes]) -> None:
    if media_fd is None:
        return
    if isinstance(obj, Mapping):
        ref = obj.get('media_ref')
        if isinstance(ref, str) and ref not in out:
            digest = _require_sha256(ref)
            blob = _read_private_bytes_at(media_fd, digest)
            if blob is not None:
                out[digest] = blob
        for val in obj.values():
            _collect_media_refs(val, media_fd, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_media_refs(item, media_fd, out)


def _written_override_candidates(
    store_fd: int,
    registry: Mapping[str, Any],
    harness: str,
    exclude_conv_id: str | None,
    *,
    reader=None,
) -> list[str]:
    """Return other conversation IDs in this agent's store that contain a written session for `harness`."""
    prefix = f'{harness}:'
    convs = registry.get('conversations') or {}
    out: list[str] = []
    for cid, info in convs.items():
        if cid == exclude_conv_id:
            continue
        if isinstance(info, Mapping):
            if info.get('has_written') is False:
                continue
            sessions = info.get('sessions')
            if isinstance(sessions, list) and not any(isinstance(s, str) and s.startswith(prefix) for s in sessions):
                continue
        if reader is not None:
            reader.check()
        with _conv_handle(store_fd, cid, create=False) as w_fd:
            if w_fd is None:
                continue
            w_pos = _load_position(w_fd, cid, reader=reader)
            if w_pos.get('log_offset', 0) <= 0:
                continue
            if any(
                isinstance(s, Mapping) and s.get('harness') == harness and s.get('written_from_session')
                and isinstance(s.get('native_id'), str) and s.get('native_id')
                for s in (w_pos.get('sessions') or {}).values()
            ):
                out.append(cid)
    return out


def _load_written_overrides(
    store_fd: int,
    candidates: Sequence[str],
    harness: str,
    probe_row_ids: set[str],
    *,
    pending_causes: Mapping[str, Any] | None = None,
    reader=None,
) -> dict[str, Any] | None:
    """Read-only lookup of written-session links & turn details in other conversations for an unshared fork."""
    if not probe_row_ids or not candidates:
        return None
    rows_out: dict[str, dict[str, Any]] = {}
    turn_meta_out: dict[tuple[str, str], list[tuple[int, str | None, dict[str, Any]]]] = {}
    media_out: dict[str, bytes] = {}
    all_written: set[str] = set()
    for cid in candidates:
        if reader is not None:
            reader.check()
        with ExitStack() as w_stack:
            w_fd = w_stack.enter_context(_conv_handle(store_fd, cid, create=False))
            if w_fd is None:
                continue
            w_pos = _load_position(w_fd, cid, reader=reader)
            w_sessions = [
                s for s in (w_pos.get('sessions') or {}).values()
                if isinstance(s, Mapping) and s.get('harness') == harness and s.get('written_from_session')
                and isinstance(s.get('native_id'), str) and s.get('native_id')
            ]
            if not w_sessions or w_pos.get('log_offset', 0) <= 0:
                continue
            w_idx = normalized_index.open_index(
                w_fd, w_pos['log_gen'], w_pos['log_offset'], writable=False, reader=reader)
            w_stack.callback(w_idx.close)
            log_fd_w = _open_regular_at(w_fd, 'log.jsonl', os.O_RDONLY)
            w_stack.callback(os.close, log_fd_w)
            media_fd_w = w_stack.enter_context(_dir_handle('media', dir_fd=w_fd, create=False))
            for w_sess in w_sessions:
                w_nid = w_sess['native_id']
                matched = {
                    rid: wlinks for rid in probe_row_ids if rid not in rows_out
                    and (wlinks := [r for r in w_idx.get_all(normalized_index.row_key(w_nid, rid)) if r.get('k') == 'w'])
                }
                if not matched:
                    continue
                all_written.update(matched)
                touched_tids: set[str] = set()
                w_row_state: _SessionRowState | None = None
                for rid, wlinks in matched.items():
                    wlinks.sort(key=lambda w: w.get('lo', 0))
                    w_tid = next((wl.get('t') for wl in wlinks if wl.get('t')), None)
                    if w_tid:
                        touched_tids.add(w_tid)
                    entries_list: list[tuple[int, dict[str, Any], dict[str, Any] | None]] = []
                    seen_seqs: set[int] = set()
                    for wl in wlinks:
                        src_seq = wl.get('src_seq')
                        if src_seq is None or src_seq in seen_seqs or wl.get('ki') is not None:
                            continue
                        srecs = w_idx.get_all(normalized_index.seq_key(src_seq))
                        base_srec = next((s for s in srecs if s.get('k') == 's'), None)
                        if base_srec is None:
                            continue
                        seen_seqs.add(src_seq)
                        base_o = wl['so_o'] if wl.get('so_o') is not None and wl.get('so_l') is not None else base_srec['o']
                        base_l = wl['so_l'] if wl.get('so_o') is not None and wl.get('so_l') is not None else base_srec['l']
                        base = dict(normalized_index.read_log_record_at(
                            log_fd_w, base_o, base_l, committed_offset=w_idx.log_offset, index=w_idx)['entry'])
                        pu_cut = wl.get('pu_cut')
                        if pu_cut is not None and base.get('kind') == 'tool_call' and isinstance(base.get('body'), dict):
                            pu_recs = sorted((u for u in srecs if u.get('k') == 'pu' and u['o'] < pu_cut), key=lambda u: u['o'])
                            if pu_recs:
                                if w_row_state is None:
                                    w_fallbacks = _written_source_fallbacks(
                                        w_pos, w_sess, w_nid, log_fd=log_fd_w, idx=w_idx, reader=reader)
                                    w_row_state = _SessionRowState(
                                        w_idx, w_pos, w_sess, w_nid, [],
                                        has_rotate=bool(w_idx.get_all(normalized_index.rotate_alias_key(w_nid))),
                                        written_fallbacks=w_fallbacks,
                                    )
                                active_pu = [
                                    u for u in pu_recs
                                    if w_row_state.is_cause_active(u.get('cb'), u.get('cbrs'), allow_written_fallback=True)
                                ]
                                if active_pu:
                                    body = dict(base['body'])
                                    for u in active_pu:
                                        body['unanswered'] = bool(normalized_index.read_log_record_at(
                                            log_fd_w, u['o'], u['l'], committed_offset=w_idx.log_offset, index=w_idx)['unanswered'])
                                    base = {**base, 'body': body}
                        _collect_media_refs(base, media_fd_w, media_out)
                        entries_list.append((wl.get('lo', base_srec.get('p', 0)), base, _expand_result_link(wl.get('rl'))))
                    rows_out[rid] = {'w_nid': w_nid, 'w_tid': w_tid, 'entries': entries_list}
                if isinstance(pending_causes, Mapping):
                    for rid in matched:
                        for item in pending_causes.get(rid) or ():
                            if len(item) == 3 and item[0] == w_nid:
                                touched_tids.add(item[1])
                for w_tid in touched_tids:
                    if (w_nid, w_tid) in turn_meta_out:
                        continue
                    kept_tm: list[tuple[int, str | None, dict[str, Any]]] = []
                    for tr in sorted(w_idx.get_all(normalized_index.turn_meta_key(w_nid, w_tid)), key=lambda r: r['o']):
                        cb = tr.get('cb')
                        if cb is not None and not any(
                            x.get('k') == 'w' for x in w_idx.get_all(normalized_index.row_key(w_nid, cb))
                        ):
                            continue
                        if cb is not None:
                            all_written.add(cb)
                        kept_tm.append((tr['o'], cb, normalized_index.read_log_record_at(
                            log_fd_w, tr['o'], tr['l'], committed_offset=w_idx.log_offset, index=w_idx)))
                    if kept_tm:
                        turn_meta_out[(w_nid, w_tid)] = kept_tm
    return {'rows': rows_out, 'turn_meta': turn_meta_out, 'media': media_out, 'all_written': all_written} if (rows_out or all_written) else None


def _apply_batch(
    conv_fd: int,
    position: dict[str, Any],
    idx: normalized_index.HashIndex,
    harness: str,
    native_id: str,
    result: NormalizeIncrementalResult,
    *,
    matched_owners: Mapping[str, list[tuple[str, str]]] | None = None,
    written_overrides: Mapping[str, Any] | None = None,
    shares_rows: bool = True,
    view=None,
    reader=None,
) -> tuple[bool, normalized_index.HashIndex]:
    """Validate and apply one NormalizeIncrementalResult in O(delta) to log.jsonl, position.json and index.dat."""
    from .. import normalized_transcript as nt

    if result.schema_version != nt.SCHEMA_VERSION or result.catalog_version != nt.CATALOG_VERSION:
        raise transcripts.Unavailable(
            f'The harness returned unsupported normalized version '
            f'(schema {result.schema_version}, catalog {result.catalog_version})',
            state='error',
        )

    skey = _session_key(harness, native_id)
    sess_pos = position['sessions'].setdefault(skey, _new_session_meta(harness, native_id))
    written_turns = sess_pos.setdefault('written_turns', {})
    turn_aliases = sess_pos.setdefault('turn_aliases', {})
    lookup = _RowLookup(idx)
    log_items: list[dict[str, Any]] = []
    known_turns_in_batch: set[str] = set()
    pending_row_rewinds: list[tuple[int, dict[str, Any]]] = []

    def _written_turn_of_parent(turn_id: str | None, *, src_nid: str | None = None) -> str | None:
        """The stored turn that a written session this one is a copy of has under this ID."""
        if turn_id is None or sess_pos.get('written_from_session') is not None:
            return None
        parents = sess_pos.get('copied_from_sessions') or ()
        if src_nid and src_nid != native_id and src_nid not in parents:
            parents = (src_nid, *parents)
        for parent in parents:
            named = ((_session_entry(position, harness, parent) or {}).get('written_turns') or {}).get(turn_id)
            if named is not None:
                return named
        return None

    def _resolve_tid(turn_id: str | None) -> str | None:
        if turn_id is None:
            return None
        if turn_id in written_turns:
            return written_turns[turn_id]
        if turn_id in turn_aliases:
            return turn_aliases[turn_id]
        if (named := _written_turn_of_parent(turn_id)) is not None:
            return named
        # Scope a new turn on a written session (or a copy of one) whose ID collides with a carried prefix turn.
        existing_tr = lookup.get(normalized_index.turn_rows_key(native_id, turn_id))
        if (any(r.get('wo') is not None for r in existing_tr)
                or (sess_pos.get('written_from_session') is not None
                    and ((existing_tr and all(r.get('wo') is not None or r.get('to_nid') is not None for r in existing_tr))
                         or (turn_id == 'preamble'
                             and lookup.get(normalized_index.turn_meta_key(native_id, 'preamble')))))):
            scoped = f'{native_id}:{turn_id}'
            turn_aliases[turn_id] = scoped
            return scoped
        return turn_id

    with _dir_handle('media', dir_fd=conv_fd, create=True) as media_fd:
        preferred_copy_src: str | None = None
        if matched_owners and result.matched_rows:
            conv_nid_sets = [
                {nid for cid, nid in matched_owners[r] if cid == position['conv_id'] and nid != native_id}
                for r in result.matched_rows
                if isinstance(r, str) and r in matched_owners
            ]
            conv_nid_sets = [s for s in conv_nid_sets if s]
            if conv_nid_sets:
                common_nids = set.intersection(*conv_nid_sets)
                if len(common_nids) == 1:
                    preferred_copy_src = next(iter(common_nids))

        def _owner_in_conv(row_id: str) -> str | None:
            if not matched_owners or row_id not in matched_owners:
                return None
            nids = [nid for cid, nid in matched_owners[row_id] if cid == position['conv_id']]
            if len(nids) == 1:
                return nids[0]
            if preferred_copy_src is not None and preferred_copy_src in nids:
                return preferred_copy_src
            return None

        def _record_copied_ancestry(src_nid: str, concrete_nid: str, row_seq: int) -> None:
            copied_from = sess_pos.setdefault('copied_from_sessions', [])
            if concrete_nid != native_id and concrete_nid not in copied_from:
                copied_from.append(concrete_nid)
            if src_nid != native_id and src_nid != concrete_nid:
                if src_nid not in copied_from:
                    copied_from.append(src_nid)
                src_sess_anc = _session_entry(position, harness, src_nid)
                if src_sess_anc is not None:
                    for anc_nid in src_sess_anc.get('copied_from_sessions') or ():
                        if anc_nid and anc_nid != native_id and anc_nid not in copied_from:
                            copied_from.append(anc_nid)
            if row_seq > sess_pos.get('copied_max_row_seq', 0):
                sess_pos['copied_max_row_seq'] = row_seq

        def _resolve_matched_tid(raw_local: str | None, *, src_nid: str | None = None) -> str | None:
            if raw_local is None:
                return None
            return written_turns.get(raw_local) or _written_turn_of_parent(raw_local, src_nid=src_nid) or raw_local

        copied_turns: dict[tuple[str, str, str], dict[str, Any]] = {}
        copied_unassigned_rows: dict[str, set[str]] = {}
        copied_matched_rows: dict[str, set[str]] = {}
        pre_batch_turn_count = sess_pos.get('turn_count', 0)

        def _track_copied_turn(
            src_nid: str,
            src_tid: str | None,
            row_id: str,
            row_seq: int,
            *,
            dest_tid: str | None = None,
        ) -> None:
            if not src_nid or src_nid == native_id:
                return
            copied_matched_rows.setdefault(src_nid, set()).add(row_id)
            eff_dest = src_tid if dest_tid is None else dest_tid
            if src_tid and eff_dest:
                key = (src_nid, src_tid, eff_dest)
                entry = copied_turns.get(key)
                if entry is None:
                    copied_turns[key] = {'rows': {row_id}, 'min_rseq': row_seq}
                else:
                    entry['rows'].add(row_id)
                    if row_seq < entry['min_rseq']:
                        entry['min_rseq'] = row_seq
            else:
                copied_unassigned_rows.setdefault(src_nid, set()).add(row_id)

        was_empty_session = (sess_pos['row_count'] == 0 and sess_pos['turn_count'] == 0)
        pre_batch_last_so = (sess_pos['next_session_ord'] - 1) if sess_pos.get('next_session_ord') is not None else 0

        def _alloc_session_ord() -> int:
            cur = sess_pos.get('next_session_ord')
            if cur is None:
                cur = 1 if was_empty_session else max(position['next_row_seq'], sess_pos.get('last_row_seq', 0) + 1)
            sess_pos['next_session_ord'] = cur + 1
            return cur

        # Pre-allocate turn ordinal 0 with row_seq 0 for an opening preamble declared in result.turns
        # BEFORE 0a (matched_rows) and 3 (rows), so both originals and single-sync forks order their
        # own opening block first and strictly before any copied or native rows/compactions (row_seq >= 1).
        preallocated_rseq: dict[str, int] = {}
        if sess_pos['turn_count'] == 0 and sess_pos.get('written_from_session') is None:
            for tmeta in result.turns:
                if isinstance(tmeta, NormalizedTurnMeta) and tmeta.id == 'preamble':
                    copies_written_preamble = False
                    for r_id in result.matched_rows:
                        if not isinstance(r_id, str) or not r_id:
                            continue
                        own = _owner_in_conv(r_id)
                        if matched_owners is not None and own is None:
                            continue
                        fnd = lookup.find_row_anywhere(position, own or native_id, r_id)
                        if fnd is not None and fnd[1].get('written_ord') is not None and fnd[1].get('turn_id') == 'preamble':
                            copies_written_preamble = True
                            break
                    if not copies_written_preamble:
                        prseq = _ensure_session_turn_ord(
                            lookup, position, sess_pos, native_id, 'preamble',
                            log_items, known_turns_in_batch, fixed_rseq=0,
                        )
                        if prseq is not None:
                            preallocated_rseq['preamble'] = prseq
                    break

        # Validate optional batch file order (interleaving matched_rows and rows) and pre-allocate
        # per-session ordinals and turn ordinals in file order when shared rows are present.
        matched_valid = [r for r in result.matched_rows if isinstance(r, str) and r]
        own_rows_by_id: dict[str, NormalizedRowRecord] = {}
        own_valid: list[str] = []
        for row in result.rows:
            if isinstance(row, NormalizedRowRecord) and isinstance(row.native_row, str) and row.native_row:
                own_valid.append(row.native_row)
                own_rows_by_id.setdefault(row.native_row, row)
        if result.row_order:
            if (not isinstance(result.row_order, tuple)
                    or any(not isinstance(r, str) or not r for r in result.row_order)
                    or len(result.row_order) != len(set(result.row_order))
                    or set(result.row_order) != (set(matched_valid) | set(own_valid))):
                raise transcripts.Unavailable('The harness returned an invalid row_order', state='error')
            ordered_ids: tuple[str, ...] = result.row_order
        else:
            ordered_ids = tuple(dict.fromkeys((*matched_valid, *own_valid)))
        matched_row_turns = _validate_matched_row_turns(result.matched_row_turns)
        batch_session_ord: dict[str, int] = {}
        if result.matched_rows:
            matched_set = set(matched_valid)
            for rid in ordered_ids:
                if rid in matched_set:
                    if lookup.row_info(native_id, rid) is not None:
                        continue
                    own_nid = _owner_in_conv(rid)
                    if matched_owners is not None and own_nid is None:
                        continue
                    fnd = lookup.find_row_anywhere(position, own_nid or native_id, rid)
                    if fnd is None:
                        continue
                    batch_session_ord[rid] = _alloc_session_ord()
                    if sess_pos['first_row'] is None:
                        sess_pos['first_row'] = rid
                    if rid in matched_row_turns:
                        eff_tid = _resolve_matched_tid(matched_row_turns[rid], src_nid=fnd[0])
                    else:
                        eff_tid = fnd[1]['turn_id']
                    if eff_tid:
                        _ensure_session_turn_ord(
                            lookup, position, sess_pos, native_id, eff_tid, log_items, known_turns_in_batch)
                elif rid in own_rows_by_id:
                    row_rec_hint = own_rows_by_id[rid]
                    row_nid_hint = row_rec_hint.native_id or native_id
                    if lookup.row_info(row_nid_hint, rid) is not None:
                        continue
                    if row_nid_hint == native_id:
                        batch_session_ord[rid] = _alloc_session_ord()
                        if sess_pos['first_row'] is None:
                            sess_pos['first_row'] = rid
                    hint_tid = _resolve_tid(row_rec_hint.turn_id) or ('preamble' if row_rec_hint.entries else None)
                    if hint_tid is not None:
                        _ensure_session_turn_ord(
                            lookup, position, sess_pos, native_id, hint_tid, log_items, known_turns_in_batch)

        def _retained_alias_extras_list(src_nid_a: str, src_row_a: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
            """Extract frozen write-time snapshot fields for every retained part on `(src_nid_a, src_row_a)`."""
            cur_nid_a, cur_row_a = src_nid_a, src_row_a
            seen_a: set[tuple[str, str]] = {(cur_nid_a, cur_row_a)}
            rets: list[dict[str, Any]] = []
            while len(seen_a) < _MAX_ALIAS_DEPTH:
                recs_a = lookup.get(normalized_index.row_key(cur_nid_a, cur_row_a))
                rets = [r for r in recs_a if r.get('k') == 'a' and r.get('kind') == 'retained']
                if rets:
                    break
                nxt_rot = next((r for r in recs_a if r.get('k') == 'a' and r.get('kind') == 'rotate' and r.get('to_nid') and r.get('to_row')), None)
                if nxt_rot is None or (nxt_rot['to_nid'], nxt_rot['to_row']) in seen_a:
                    break
                cur_nid_a, cur_row_a = nxt_rot['to_nid'], nxt_rot['to_row']
                seen_a.add((cur_nid_a, cur_row_a))
            if not rets:
                return [({}, {})]
            out: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for ret in rets:
                log_extra: dict[str, Any] = {}
                idx_extra: dict[str, Any] = {}
                if ret.get('so_o') is not None and ret.get('so_l') is not None:
                    log_extra['src_o'] = ret['so_o']
                    log_extra['src_l'] = ret['so_l']
                    idx_extra['so_o'] = ret['so_o']
                    idx_extra['so_l'] = ret['so_l']
                if ret.get('src_seq') is not None:
                    log_extra['src_seq'] = ret['src_seq']
                    idx_extra['src_seq'] = ret['src_seq']
                if ret.get('src_p') is not None:
                    log_extra['src_p'] = ret['src_p']
                    idx_extra['src_p'] = ret['src_p']
                if ret.get('pu_cut') is not None:
                    log_extra['pu_cut'] = ret['pu_cut']
                    idx_extra['pu_cut'] = ret['pu_cut']
                if ret.get('rl') is not None:
                    idx_extra['rl'] = ret['rl']
                    log_extra['result_link'] = {
                        'call_row': ret['rl']['cr'],
                        'answers': bool(ret['rl'].get('ans', True)),
                        'in_call_turn': bool(ret['rl'].get('ict', False)),
                    }
                out.append((log_extra, idx_extra))
            return out

        # 0a. Alias matched copied rows (from /branch, --fork-session, etc.) scoped strictly to `native_id`.
        matched_from_nid: dict[str, str] = {}
        for row_id in result.matched_rows:
            if not isinstance(row_id, str) or not row_id:
                continue
            if lookup.row_info(native_id, row_id) is not None:
                continue
            owner_nid = _owner_in_conv(row_id)
            if matched_owners is not None and owner_nid is None:
                continue
            found = lookup.find_row_anywhere(position, owner_nid or native_id, row_id)
            if found is not None:
                src_nid, src_info = found
                matched_from_nid[row_id] = src_nid
                concrete_nid, concrete_row, src_access = lookup.resolve_target(src_nid, row_id)
                alias_kind = 'retained' if src_access == 'retained' else 'match'
                extras_list = _retained_alias_extras_list(src_nid, row_id) if alias_kind == 'retained' else [({}, {})]
                raw_tid = src_info['turn_id']
                if row_id not in matched_row_turns:
                    raise transcripts.Unavailable(
                        'Matched row is missing a local turn in matched_row_turns', state='error')
                _record_copied_ancestry(src_nid, concrete_nid, src_info['row_seq'])
                alias_tid = _resolve_matched_tid(matched_row_turns[row_id], src_nid=src_nid)
                if alias_tid:
                    _ensure_session_turn_ord(lookup, position, sess_pos, native_id, alias_tid, log_items, known_turns_in_batch)
                s_ord = batch_session_ord.get(row_id)
                if s_ord is None:
                    s_ord = _alloc_session_ord()
                for ret_log_ex, ret_idx_ex in extras_list:
                    alias_rec = {
                        'op': 'alias',
                        'native_id': native_id,
                        'alias_row': row_id,
                        'target_native_id': concrete_nid,
                        'target_row': concrete_row,
                        'from_nid': src_nid,
                        'kind': alias_kind,
                        'native_read': True,
                        'row_seq': src_info['row_seq'],
                        'session_ord': s_ord,
                        'turn_id': alias_tid,
                        **({'written_ord': src_info['written_ord']} if src_info.get('written_ord') is not None else {}),
                        **ret_log_ex,
                    }
                    log_items.append(alias_rec)
                    lookup.add_pending(normalized_index.row_key(native_id, row_id), {
                        'k': 'a', 'to_nid': concrete_nid, 'to_row': concrete_row, 'from_nid': src_nid,
                        'kind': alias_kind, 'nr': True, 'rs': src_info['row_seq'],
                        'so': s_ord, 't': alias_tid,
                        **ret_idx_ex,
                    })
                if alias_tid:
                    lookup.add_pending(normalized_index.turn_rows_key(native_id, alias_tid), {
                        'k': 'tr', 'row': row_id, 'rs': src_info['row_seq'],
                        'so': s_ord, 'to_nid': concrete_nid,
                        **({'wo': src_info['written_ord']} if src_info.get('written_ord') is not None else {}),
                    })
                if sess_pos['first_row'] is None:
                    sess_pos['first_row'] = row_id
                sess_pos['row_count'] += 1
                if alias_tid == raw_tid:
                    _track_copied_turn(src_nid, raw_tid, row_id, src_info['row_seq'])
                elif (alias_tid is not None and raw_tid is not None
                      and alias_tid != 'preamble' and raw_tid != 'preamble'
                      and src_info.get('written_ord') is not None):
                    _track_copied_turn(src_nid, raw_tid, row_id, src_info['row_seq'], dest_tid=alias_tid)
                # Copy compaction metadata if the matched row was a compaction in the source session.
                src_sess = _session_entry(position, harness, src_nid)
                if src_sess is not None:
                    for comp in src_sess.get('compactions') or ():
                        if comp.get('native_row') == row_id:
                            if not any(c.get('seq') == comp.get('seq') for c in sess_pos['compactions']):
                                sess_pos['compactions'].append(dict(comp))

        # Inherit any prior cut-based rewinds whose cut_by_row was copied into this session.
        # Never inherit mode='rows' rewinds (e.g. Claude link walks): each session's normalizer
        # reports its own off_rows/on_rows from its own history walk and state['off'].
        inherited_horizon_so = pre_batch_last_so
        copied = {r for r in result.matched_rows if isinstance(r, str)}
        for rw in list(position['rewinds']) if copied else ():
            cut = rw.get('cut_by_row')
            if (rw.get('mode') != 'rows' and cut in copied and rw.get('session_native_id') != native_id
                    and rw.get('session_native_id') == matched_from_nid.get(cut)
                    and not _cut_already_applied(position['applied_cuts'], native_id, cut)):
                taken = {**rw, 'session_native_id': native_id}
                taken.pop('cut_session_ord', None)
                taken.pop('at_session_ord', None)
                cut_by_info = lookup.row_info(native_id, cut)
                cut_by_so = cut_by_info.get('session_ord') if cut_by_info is not None else None
                if cut_by_so is not None:
                    if rw.get('cut_after_row') is None or rw.get('cut_written_ord') is not None:
                        taken['cut_session_ord'] = 0
                        taken['at_session_ord'] = cut_by_so - 1
                    else:
                        ca_info = lookup.row_info(native_id, rw['cut_after_row'])
                        if ca_info is not None and ca_info.get('session_ord') is not None:
                            taken['cut_session_ord'] = ca_info['session_ord']
                            taken['at_session_ord'] = cut_by_so - 1
                log_items.append({'op': 'rewind', **taken})
                position['rewinds'].append(taken)
                position['applied_cuts'].append([native_id, cut])

        # 0b. In-place row ID aliases (e.g. Antigravity double rewind rotating trajectory_id).
        for pair in result.row_aliases:
            if (not isinstance(pair, tuple) or len(pair) != 2
                    or not isinstance(pair[0], str) or not pair[0]
                    or not isinstance(pair[1], str) or not pair[1]):
                raise transcripts.Unavailable('The harness returned an invalid row alias', state='error')
            alias_row, target_row = pair
            if lookup.row_info(native_id, alias_row) is not None:
                continue
            own_rot = lookup.row_info(native_id, target_row)
            if own_rot is not None:
                src_nid, src_info = native_id, own_rot
                concrete_nid, concrete_row, rot_access = lookup.resolve_target(src_nid, target_row)
                # Point a rotation of a retained alias to `(native_id, target_row)` with kind='rotate' so
                # resolve_target still sees 'retained', _equivalent_row_ids tracks alias<->target, and
                # _load_entries_for_row reads target_row's frozen retained snapshot without creating a phantom vanished row.
                rot_to_nid, rot_to_row = (native_id, target_row) if rot_access == 'retained' else (concrete_nid, concrete_row)
                alias_tid = src_info['turn_id']
                rot_so = src_info.get('session_ord')
                alias_rec = {
                    'op': 'alias',
                    'native_id': native_id,
                    'alias_row': alias_row,
                    'target_native_id': rot_to_nid,
                    'target_row': rot_to_row,
                    'from_nid': src_nid,
                    'kind': 'rotate',
                    'row_seq': src_info['row_seq'],
                    **({'session_ord': rot_so} if rot_so is not None else {}),
                    'turn_id': alias_tid,
                    **({'written_ord': src_info['written_ord']} if src_info.get('written_ord') is not None else {}),
                }
                log_items.append(alias_rec)
                lookup.add_pending(normalized_index.row_key(native_id, alias_row), {
                    'k': 'a', 'to_nid': rot_to_nid, 'to_row': rot_to_row, 'from_nid': src_nid,
                    'kind': 'rotate', 'rs': src_info['row_seq'], 't': alias_tid,
                    **({'so': rot_so} if rot_so is not None else {}),
                })
                if alias_tid:
                    lookup.add_pending(normalized_index.turn_rows_key(native_id, alias_tid), {
                        'k': 'tr', 'row': alias_row, 'rs': src_info['row_seq'],
                        'to_nid': rot_to_nid,
                        **({'so': rot_so} if rot_so is not None else {}),
                        **({'wo': src_info['written_ord']} if src_info.get('written_ord') is not None else {}),
                    })

        # 1. Rewinds FIRST (before any new rows, updates or turn metadata).
        for rewind in result.rewinds:
            if not isinstance(rewind, NormalizedRewind):
                raise transcripts.Unavailable('The harness returned an invalid rewind record', state='error')
            # If a brand-new session starts by cutting an ancestor session (e.g. Codex cross-rollout history_base),
            # inherit the ancestor's surviving rows up through the cut point into this session's own turns.
            if (rewind.source_native_id and rewind.source_native_id != native_id
                    and sess_pos['row_count'] == 0 and not rewind.cut_before_first
                    and rewind.cut_after_row is not None):
                src_nid = rewind.source_native_id
                found_cut = lookup.find_row_anywhere(position, src_nid, rewind.cut_after_row)
                src_sess = _session_entry(position, harness, src_nid)
                if found_cut is not None and src_sess is not None:
                    cut_info = found_cut[1]
                    cut_w_ord = cut_info.get('written_ord')
                    cut_so = cut_info.get('session_ord')
                    cut_rseq = (
                        cut_info['cum_row_seq']
                        if cut_w_ord is not None and cut_info.get('cum_row_seq') is not None
                        else cut_info['row_seq']
                    )
                    src_rewinds = _session_rewinds(position, src_nid, conv_fd=conv_fd, idx=idx, reader=reader)
                    _record_copied_ancestry(src_nid, src_nid, cut_rseq)
                    aliased_rows: set[str] = set()
                    candidate_causes: set[str] = {rewind.cut_after_row}
                    inherited_specs: list[tuple[tuple[int, int], str, str, str, int, int | None, str | None]] = []
                    for ord_idx in range(src_sess.get('turn_count', 0)):
                        to_recs = lookup.get(normalized_index.turn_ord_key(src_nid, ord_idx))
                        if not to_recs:
                            continue
                        src_tid = to_recs[-1]['t']
                        tr_recs = lookup.get(normalized_index.turn_rows_key(src_nid, src_tid))
                        seen_r: set[str] = set()
                        turn_survived = False
                        for tr in tr_recs:
                            rname, rs = tr['row'], tr.get('rs', 0)
                            wo = tr.get('wo')
                            if rname in seen_r:
                                continue
                            tr_so = tr.get('so')
                            if tr_so is None:
                                tr_info = lookup.row_info(src_nid, rname)
                                if tr_info is not None:
                                    tr_so = tr_info.get('session_ord')
                            if cut_w_ord is not None:
                                if wo is not None:
                                    if wo > cut_w_ord:
                                        continue
                                elif tr_so is not None:
                                    continue  # post-write rows follow every written row
                                elif rs > cut_rseq:
                                    continue
                            elif cut_so is not None and tr_so is not None:
                                if tr_so > cut_so:
                                    continue
                            elif wo is None and rs > cut_rseq:
                                continue
                            seen_r.add(rname)
                            if _is_row_abandoned(rname, rs, None, False, src_rewinds, written_ord=wo, session_ord=tr_so):
                                continue
                            turn_survived = True
                            aliased_rows.add(rname)
                            c_nid, c_row = lookup.resolve_concrete(src_nid, rname)
                            for er in lookup.get(normalized_index.row_key(c_nid, c_row)):
                                if er.get('k') == 'e':
                                    if isinstance(er.get('cb'), str) and er['cb']:
                                        candidate_causes.add(er['cb'])
                                    for u in lookup.get(normalized_index.seq_key(er['seq'])):
                                        if u.get('k') in ('u', 'pu') and isinstance(u.get('cb'), str) and u['cb']:
                                            candidate_causes.add(u['cb'])
                                elif er.get('k') == 'w' and er.get('src_seq') is not None:
                                    for u in lookup.get(normalized_index.seq_key(er['src_seq'])):
                                        if u.get('k') in ('u', 'pu') and isinstance(u.get('cb'), str) and u['cb']:
                                            candidate_causes.add(u['cb'])
                            for eu in lookup.get(normalized_index.entry_updates_key(rname)):
                                if (eu.get('k') == 'eu'
                                        and (eu.get('tnid') or eu.get('nid')) == c_nid
                                        and isinstance(eu.get('cb'), str) and eu['cb']):
                                    candidate_causes.add(eu['cb'])
                            _ensure_session_turn_ord(
                                lookup, position, sess_pos, native_id, src_tid, log_items, known_turns_in_batch)
                            src_okey = (0, wo) if wo is not None else ((1, tr_so) if tr_so is not None else (-1, rs))
                            inherited_specs.append((src_okey, rname, c_nid, c_row, rs, wo, src_tid))
                        if turn_survived:
                            for tm in lookup.get(normalized_index.turn_meta_key(src_nid, src_tid)):
                                if isinstance(tm.get('cb'), str) and tm['cb']:
                                    candidate_causes.add(tm['cb'])
                    # Inherit surviving turn_id=None causing rows (e.g. Codex task_complete / token_usage_record)
                    # in source session order alongside turn rows so cut_after_row never outranks an earlier cause.
                    for cb in sorted(candidate_causes):
                        if cb in aliased_rows:
                            continue
                        cb_info = lookup.row_info(src_nid, cb)
                        if cb_info is None or cb_info.get('turn_id') is not None:
                            continue
                        cb_rs = cb_info['row_seq']
                        cb_wo = cb_info.get('written_ord')
                        cb_so = cb_info.get('session_ord')
                        if cut_w_ord is not None:
                            if cb_wo is not None:
                                if cb_wo > cut_w_ord:
                                    continue
                            elif cb_so is not None:
                                continue
                            elif cb_rs > cut_rseq:
                                continue
                        elif cut_so is not None and cb_so is not None:
                            if cb_so > cut_so:
                                continue
                        elif cb_wo is None and cb_rs > cut_rseq:
                            continue
                        if _is_row_abandoned(cb, cb_rs, None, False, src_rewinds, written_ord=cb_wo, session_ord=cb_so):
                            continue
                        c_nid, c_row = lookup.resolve_concrete(src_nid, cb)
                        aliased_rows.add(cb)
                        cb_okey = (0, cb_wo) if cb_wo is not None else ((1, cb_so) if cb_so is not None else (-1, cb_rs))
                        inherited_specs.append((cb_okey, cb, c_nid, c_row, cb_rs, cb_wo, None))
                    inherited_specs.sort(key=lambda item: item[0])
                    for _, rname, c_nid, c_row, rs, wo, src_tid in inherited_specs:
                        cut_s_ord = _alloc_session_ord()
                        inherited_horizon_so = max(inherited_horizon_so, cut_s_ord)
                        inh_kind = 'retained' if lookup.is_retained(src_nid, rname) else 'match'
                        inh_extras_list = _retained_alias_extras_list(src_nid, rname) if inh_kind == 'retained' else [({}, {})]
                        for ret_log_ex, ret_idx_ex in inh_extras_list:
                            alias_rec = {
                                'op': 'alias',
                                'native_id': native_id,
                                'alias_row': rname,
                                'target_native_id': c_nid,
                                'target_row': c_row,
                                'from_nid': src_nid,
                                'kind': inh_kind,
                                'row_seq': rs,
                                'session_ord': cut_s_ord,
                                'turn_id': src_tid,
                                **({'written_ord': wo} if wo is not None else {}),
                                **ret_log_ex,
                            }
                            log_items.append(alias_rec)
                            lookup.add_pending(normalized_index.row_key(native_id, rname), {
                                'k': 'a', 'to_nid': c_nid, 'to_row': c_row, 'from_nid': src_nid,
                                'kind': inh_kind, 'rs': rs,
                                'so': cut_s_ord,
                                't': src_tid,
                                **ret_idx_ex,
                            })
                        if src_tid is not None:
                            lookup.add_pending(normalized_index.turn_rows_key(native_id, src_tid), {
                                'k': 'tr', 'row': rname, 'rs': rs,
                                'so': cut_s_ord,
                                'to_nid': c_nid,
                                **({'wo': wo} if wo is not None else {}),
                            })
                        _record_copied_ancestry(src_nid, c_nid, rs)
                        _track_copied_turn(src_nid, src_tid, rname, rs)
                        if sess_pos['first_row'] is None:
                            sess_pos['first_row'] = rname
                        sess_pos['row_count'] += 1
                    # Inherit surviving compactions so in_context stays accurate after a cross-session cut.
                    for comp in src_sess.get('compactions') or ():
                        comp_rseq = comp.get('row_seq', 0)
                        comp_row = comp.get('native_row', '')
                        comp_seq = comp.get('seq')
                        comp_wo = comp.get('written_ord')
                        comp_so = _row_session_ord(idx, src_nid, comp_row) if comp_row else None
                        if cut_w_ord is not None:
                            if comp_wo is not None:
                                if comp_wo > cut_w_ord:
                                    continue
                            elif comp_so is not None:
                                continue
                            elif comp_rseq > cut_rseq:
                                continue
                        elif cut_so is not None and comp_so is not None:
                            if comp_so > cut_so:
                                continue
                        elif comp_wo is None and comp_rseq > cut_rseq:
                            continue
                        if _is_row_abandoned(
                                comp_row, comp_rseq, comp_seq, False, src_rewinds,
                                written_ord=comp_wo, session_ord=comp_so):
                            continue
                        if not any(c.get('seq') == comp_seq for c in sess_pos['compactions']):
                            sess_pos['compactions'].append(dict(comp))
            if rewind.cut_by_row in batch_session_ord:
                rw_horizon_so = max(inherited_horizon_so, batch_session_ord[rewind.cut_by_row] - 1)
            elif was_empty_session and matched_valid:
                rw_horizon_so = max(
                    inherited_horizon_so,
                    max((batch_session_ord[r] for r in matched_valid if r in batch_session_ord), default=0),
                )
            else:
                rw_horizon_so = inherited_horizon_so
            _apply_rewind(
                position, lookup, native_id, rewind, log_items, pending_row_rewinds,
                dest_horizon_so=rw_horizon_so,
            )

        # 2. Envelope metadata (cwd, title, system, gap, summary, lost).
        gap_val = result.gap if result.gap is not None else (getattr(view, 'gap', None) if view is not None else None)
        summary_val = (result.summary if result.summary is not None
                       else (getattr(view, 'summary', None) if view is not None else None))
        if any(v is not None for v in (result.cwd, result.title, result.system, gap_val, summary_val)) or result.lost:
            meta_item: dict[str, Any] = {'op': 'meta', 'native_id': native_id}
            if result.cwd is not None:
                meta_item['cwd'] = result.cwd
                sess_pos['cwd'] = result.cwd
            if result.title is not None:
                meta_item['title'] = result.title
                sess_pos['title'] = result.title
            if result.system is not None:
                meta_item['system'] = result.system
                sess_pos['system'] = result.system
            if gap_val is not None:
                meta_item['gap'] = gap_val
                sess_pos['gap'] = gap_val
            if summary_val is not None:
                meta_item['summary'] = summary_val
                sess_pos['summary'] = summary_val
            if result.lost:
                meta_item['lost'] = list(result.lost)
                existing_lost = set(sess_pos['lost'])
                for line in result.lost:
                    if line not in existing_lost:
                        existing_lost.add(line)
                        sess_pos['lost'].append(line)
            log_items.append(meta_item)

        # Single write-target resolver for rows, updates, and patches inside this batch.
        # Authority comes strictly from native_id's own namespace, its claimed alternate physical IDs,
        # or its own proved non-retained alias chain — never from whether target_nid is registered.
        def _is_owned_by_other_session(target_nid: str) -> bool:
            if target_nid == native_id:
                return False
            if _session_entry(position, harness, target_nid) is not None:
                return True
            for other_key, other_sess in (position.get('sessions') or {}).items():
                if other_key == skey or not isinstance(other_sess, Mapping):
                    continue
                if target_nid in (other_sess.get('owned_native_ids') or ()):
                    return True
            return False

        def _assert_writable_owner(target_nid: str, *, require_owned: bool = False) -> None:
            if target_nid == native_id:
                return
            if _is_owned_by_other_session(target_nid):
                raise transcripts.Unavailable(
                    'A session cannot write directly into another session namespace', state='error')
            if require_owned and target_nid not in (sess_pos.get('owned_native_ids') or ()):
                raise transcripts.Unavailable(
                    'A session cannot write into an alternate physical namespace it does not own', state='error')

        def _resolve_writable_target(req_nid: str, target_row: str, *, is_patch: bool = False) -> tuple[str, str]:
            _assert_writable_owner(req_nid, require_owned=True)
            concrete_nid, concrete_row, access = lookup.resolve_target(req_nid, target_row)
            if access == 'retained':
                raise transcripts.Unavailable(
                    'Updates to retained source rows are not supported on written sessions', state='error')
            if is_patch:
                if (sess_pos.get('written_from_session') is not None
                        or any(r.get('k') == 'w'
                               for r in lookup.get(normalized_index.row_key(concrete_nid, concrete_row)))):
                    raise transcripts.Unavailable(
                        'Unanswered-only entry updates are not supported on written sessions', state='error')
            return concrete_nid, concrete_row

        # 3. Processed native rows (including zero-entry rows for exact rewind boundaries & row_seq).
        written_rows_map = written_overrides['rows'] if written_overrides else {}
        written_all_set = written_overrides['all_written'] if written_overrides else frozenset()
        written_media_copied = False
        matched_written_turns: dict[tuple[str, str, str], dict[str, Any]] = {}
        matched_written_rows_batch: set[str] = set()
        last_row_id = None
        for row in result.rows:
            if not isinstance(row, NormalizedRowRecord) or not isinstance(row.native_row, str) or not row.native_row:
                raise transcripts.Unavailable('The harness returned an invalid normalized row record', state='error')
            row_nid = row.native_id or native_id
            _assert_writable_owner(row_nid)
            last_row_id = row.native_row
            existing_info = lookup.row_info(row_nid, row.native_row)
            if existing_info is not None and (existing_info['seqs'] or not row.entries):
                continue

            resolved_turn = _resolve_tid(row.turn_id) or ('preamble' if row.entries else None)
            if resolved_turn is not None:
                _ensure_session_turn_ord(lookup, position, sess_pos, native_id, resolved_turn, log_items, known_turns_in_batch)
                if row_nid != native_id:
                    _ensure_session_turn_ord(lookup, position, sess_pos, row_nid, resolved_turn, log_items, known_turns_in_batch)
            row_seq = existing_info['row_seq'] if existing_info is not None else position['next_row_seq']
            row_s_ord: int | None = None
            if existing_info is None:
                position['next_row_seq'] = row_seq + 1
                position['last_row_seq'] = row_seq
                if sess_pos['first_row'] is None:
                    sess_pos['first_row'] = row.native_row
                sess_pos['row_count'] += 1
                sess_pos['last_row_seq'] = row_seq
                if row_nid == native_id:
                    row_s_ord = batch_session_ord.get(row.native_row)
                    if row_s_ord is None:
                        row_s_ord = _alloc_session_ord()

            ov_row = written_rows_map.get(row.native_row) if row_nid == native_id else None
            if ov_row is not None:
                matched_written_rows_batch.add(row.native_row)
                if not written_media_copied and written_overrides and written_overrides['media']:
                    for raw_blob in written_overrides['media'].values():
                        _store_media_blob(media_fd, raw_blob)
                    written_media_copied = True
                if resolved_turn is None and ov_row['entries']:
                    resolved_turn = ov_row['w_tid'] or 'preamble'
                    _ensure_session_turn_ord(lookup, position, sess_pos, native_id, resolved_turn, log_items, known_turns_in_batch)
                if ov_row['w_tid'] and resolved_turn:
                    matched_written_turns.setdefault(
                        (ov_row['w_nid'], ov_row['w_tid'], resolved_turn),
                        {'first_row': row.native_row, 'first_rseq': row_seq},
                    )
                    sess_pos.setdefault('copied_written_turns', {})[resolved_turn] = [ov_row['w_nid'], ov_row['w_tid']]
                emit_items = ov_row['entries']
            else:
                if row.parts:
                    if (not isinstance(row.parts, tuple) or len(row.parts) != len(row.entries)
                            or any(type(p) is not int or p < 0 for p in row.parts)
                            or len(set(row.parts)) != len(row.parts)):
                        raise transcripts.Unavailable('The harness returned invalid NormalizedRowRecord.parts', state='error')
                    row_parts = row.parts
                else:
                    row_parts = tuple(range(len(row.entries)))
                if row.result_links:
                    if not isinstance(row.result_links, Mapping):
                        raise transcripts.Unavailable('The harness returned invalid NormalizedRowRecord.result_links', state='error')
                    valid_parts = set(row_parts)
                    row_links = {}
                    for lp, lobj in row.result_links.items():
                        if type(lp) is not int or lp not in valid_parts:
                            raise transcripts.Unavailable('NormalizedRowRecord.result_links references unknown part_index', state='error')
                        row_links[lp] = _validate_result_link(lobj)
                else:
                    row_links = {}
                emit_items = []
                for part_idx, entry in zip(row_parts, row.entries, strict=True):
                    if not isinstance(entry, nt.Entry):
                        raise transcripts.Unavailable('The harness returned a non-Entry normalized item', state='error')
                    emit_items.append((part_idx, _externalize_media(nt.entry_to_data(entry), media_fd), row_links.get(part_idx)))

            emitted_seqs: list[int] = []
            for part_idx, encoded, rl_dict in emit_items:
                seq = position['next_seq']
                position['next_seq'] = seq + 1
                position['last_seq'] = seq
                emitted_seqs.append(seq)
                _record_compaction_summary(sess_pos, row.native_row, seq, row_seq, encoded)
                entry_rec: dict[str, Any] = {
                    'op': 'entry',
                    'seq': seq,
                    'row_seq': row_seq,
                    'turn_id': resolved_turn,
                    'native_id': row_nid,
                    'native_row': row.native_row,
                    'part_index': part_idx,
                    'entry': encoded,
                }
                if rl_dict is not None:
                    entry_rec['result_link'] = rl_dict
                log_items.append(entry_rec)
                pend_e: dict[str, Any] = {
                    'k': 'e', 'seq': seq, 'p': part_idx, 'rs': row_seq, 't': resolved_turn,
                }
                if rl_dict is not None:
                    pend_e['rl'] = _compact_result_link(rl_dict)
                lookup.add_pending(normalized_index.row_key(row_nid, row.native_row), pend_e)
                if resolved_turn:
                    lookup.add_pending(normalized_index.turn_rows_key(row_nid, resolved_turn), {
                        'k': 'tr', 'row': row.native_row, 'rs': row_seq,
                        **({'so': row_s_ord} if row_s_ord is not None else {}),
                    })

            boundary_seq = emitted_seqs[-1] if emitted_seqs else position['last_seq']
            row_rec: dict[str, Any] = {
                'op': 'row',
                'native_id': row_nid,
                'native_row': row.native_row,
                'row_seq': row_seq,
                'boundary_seq': boundary_seq,
                'turn_id': resolved_turn,
                'seqs': emitted_seqs,
            }
            if row_s_ord is not None:
                row_rec['session_ord'] = row_s_ord
            if row.digest is not None:
                row_rec['digest'] = row.digest
            if row.end_offset is not None:
                row_rec['end_offset'] = row.end_offset
            if row.shareable is False:
                row_rec['shareable'] = False
            if row.line is not None:
                row_rec['line'] = _validate_row_line(row.line)
            log_items.append(row_rec)
            if resolved_turn and not emitted_seqs:
                lookup.add_pending(normalized_index.turn_rows_key(row_nid, resolved_turn), {
                    'k': 'tr', 'row': row.native_row, 'rs': row_seq,
                    **({'so': row_s_ord} if row_s_ord is not None else {}),
                })
            pend_row: dict[str, Any] = {
                'k': 'row', 'rs': row_seq, 't': resolved_turn, 'bs': boundary_seq, 'seqs': emitted_seqs,
            }
            if row_s_ord is not None:
                pend_row['so'] = row_s_ord
            if row.shareable is False:
                pend_row['sh'] = False
            lookup.add_pending(normalized_index.row_key(row_nid, row.native_row), pend_row)
            if row_nid != native_id:
                owned_nids = sess_pos.setdefault('owned_native_ids', [])
                if row_nid not in owned_nids:
                    owned_nids.append(row_nid)
                # Also index under the synced session's native_id (e.g. Antigravity rotated trajectory_id).
                alias_rec = {
                    'op': 'alias',
                    'native_id': native_id,
                    'alias_row': row.native_row,
                    'target_native_id': row_nid,
                    'target_row': row.native_row,
                    'kind': 'rotate',
                    'row_seq': row_seq,
                    'turn_id': resolved_turn,
                }
                log_items.append(alias_rec)
                lookup.add_pending(normalized_index.row_key(native_id, row.native_row), {
                    'k': 'a', 'to_nid': row_nid, 'to_row': row.native_row, 'kind': 'rotate',
                    'rs': row_seq, 't': resolved_turn,
                })
                if resolved_turn:
                    lookup.add_pending(normalized_index.turn_rows_key(native_id, resolved_turn), {
                        'k': 'tr', 'row': row.native_row, 'rs': row_seq,
                    })

        def _caused_by_rseq(nid: str, caused_by_row: str | None, *, require_bound: bool = False) -> int | None:
            if caused_by_row is None:
                return None
            own = lookup.row_info(nid, caused_by_row)
            if own is None and nid != native_id:
                own = lookup.row_info(native_id, caused_by_row)
            if own is not None:
                return own['row_seq']
            if require_bound:
                raise transcripts.Unavailable(
                    'Entry update names a causing row not bound in this session', state='error')
            return None

        # 4. Updates, unanswered-only patches, and late insertions to earlier entries.
        for upd in result.updates:
            if not isinstance(upd, NormalizedEntryUpdate) or not isinstance(upd.native_row, str) or not upd.native_row:
                raise transcripts.Unavailable('The harness returned an invalid entry update', state='error')
            if (written_all_set and upd.native_row in written_all_set
                    and (upd.caused_by_row is None or upd.caused_by_row in written_all_set)):
                continue
            upd_nid = upd.native_id or native_id
            part_idx = 0 if upd.part_index is None else upd.part_index
            is_patch = upd.entry is None
            if is_patch:
                if type(upd.unanswered) is not bool:
                    raise transcripts.Unavailable(
                        'Entry update without entry must provide boolean unanswered', state='error')
            elif not isinstance(upd.entry, nt.Entry):
                raise transcripts.Unavailable('The harness returned a non-Entry update payload', state='error')
            holder = _resolve_writable_target(upd_nid, upd.native_row, is_patch=is_patch)
            row_info = lookup.row_info(upd_nid, upd.native_row)
            existing_seq = row_info['by_part'].get(part_idx) if row_info is not None else None
            if existing_seq is not None and not is_patch:
                # A later row of another fork can have added the entry to a shared row: this session doesn't have that one.
                cause = next((r.get('cb') for r in lookup.get(normalized_index.row_key(*holder)) if r.get('seq') == existing_seq), None)
                if cause is not None and lookup.row_info(upd_nid, cause) is None:
                    existing_seq = None
            self_new_cause = (
                not is_patch and row_info is None and upd.caused_by_row == upd.native_row
            )
            caused_rseq = (
                None if self_new_cause
                else _caused_by_rseq(upd_nid, upd.caused_by_row, require_bound=True)
            )

            if is_patch:
                if existing_seq is None:
                    continue
                patch_log: dict[str, Any] = {
                    'op': 'patch_unanswered',
                    'seq': existing_seq,
                    'native_id': upd_nid,
                    'target_nid': holder[0],
                    'native_row': upd.native_row,
                    'part_index': part_idx,
                    'unanswered': upd.unanswered,
                }
                if upd.caused_by_row is not None:
                    patch_log['caused_by_row'] = upd.caused_by_row
                if caused_rseq is not None:
                    patch_log['caused_by_row_seq'] = caused_rseq
                log_items.append(patch_log)
                continue

            upd_rl = _validate_result_link(upd.result_link)
            encoded = _externalize_media(nt.entry_to_data(upd.entry), media_fd)
            if existing_seq is not None:
                _record_compaction_summary(
                    sess_pos, upd.native_row, existing_seq, row_info['row_seq'], encoded)
                upd_log: dict[str, Any] = {
                    'op': 'update',
                    'seq': existing_seq,
                    'native_id': upd_nid,
                    'target_nid': holder[0],
                    'native_row': upd.native_row,
                    'part_index': part_idx,
                    'by_nid': native_id,
                    'entry': encoded,
                }
                if upd_rl is not None:
                    upd_log['result_link'] = upd_rl
                if upd.caused_by_row is not None:
                    upd_log['caused_by_row'] = upd.caused_by_row
                if caused_rseq is not None:
                    upd_log['caused_by_row_seq'] = caused_rseq
                log_items.append(upd_log)
            else:
                row_seq = row_info['row_seq'] if row_info is not None and row_info['row_seq'] else None
                if row_seq is None:
                    row_seq = position['next_row_seq']
                    position['next_row_seq'] = row_seq + 1
                    position['last_row_seq'] = row_seq
                    if sess_pos['first_row'] is None and upd_nid == native_id:
                        sess_pos['first_row'] = upd.native_row
                    if upd_nid == native_id:
                        sess_pos['row_count'] += 1
                        sess_pos['last_row_seq'] = row_seq
                if self_new_cause:
                    caused_rseq = row_seq
                resolved_turn = _resolve_tid(
                    upd.turn_id or (row_info['turn_id'] if row_info is not None else None)) or 'preamble'
                _ensure_session_turn_ord(lookup, position, sess_pos, upd_nid, resolved_turn, log_items, known_turns_in_batch)
                seq = position['next_seq']
                position['next_seq'] = seq + 1
                position['last_seq'] = max(position['last_seq'], seq)
                _record_compaction_summary(sess_pos, upd.native_row, seq, row_seq, encoded)
                entry_log: dict[str, Any] = {
                    'op': 'entry',
                    'seq': seq,
                    'row_seq': row_seq,
                    'turn_id': resolved_turn,
                    'native_id': upd_nid,
                    'target_nid': holder[0],
                    'native_row': upd.native_row,
                    'part_index': part_idx,
                    'by_nid': native_id,
                    'entry': encoded,
                }
                if upd_rl is not None:
                    entry_log['result_link'] = upd_rl
                if upd.caused_by_row is not None:
                    entry_log['caused_by_row'] = upd.caused_by_row
                if caused_rseq is not None:
                    entry_log['caused_by_row_seq'] = caused_rseq
                log_items.append(entry_log)
                pend_e = {'k': 'e', 'seq': seq, 'p': part_idx, 'rs': row_seq, 't': resolved_turn}
                if upd_rl is not None:
                    pend_e['rl'] = _compact_result_link(upd_rl)
                lookup.add_pending(normalized_index.row_key(upd_nid, upd.native_row), pend_e)
                lookup.add_pending(normalized_index.turn_rows_key(upd_nid, resolved_turn), {
                    'k': 'tr', 'row': upd.native_row, 'rs': row_seq,
                })

        # 4b. Materialize inherited turn details onto `native_id` as each proved parent reads them right now
        #     (before Section 5 appends `native_id`'s own turn patches), so copied sessions never walk parents.
        if (copied_turns or copied_unassigned_rows or copied_matched_rows) and position['log_offset'] > 0:
            _materialize_copied_turn_meta(
                conv_fd, idx, lookup, position, harness, native_id, sess_pos,
                copied_turns, copied_unassigned_rows, log_items,
                copied_matched_rows=copied_matched_rows,
                pre_batch_turn_count=pre_batch_turn_count,
                reader=reader,
            )

        # 4c. Copy written-turn details for an unshared fork, each caused by the fork's own copy of the written row.
        if written_overrides and (matched_written_turns or sess_pos.get('pending_written_causes')):
            pending_wc = sess_pos.get('pending_written_causes')
            if pending_wc and matched_written_rows_batch:
                for rid in matched_written_rows_batch:
                    waiters = pending_wc.pop(rid, None)
                    if not waiters:
                        continue
                    for w_nid_w, w_tid_w, dest_tid_w in waiters:
                        matched_written_turns.setdefault(
                            (w_nid_w, w_tid_w, dest_tid_w), {'first_row': rid, 'first_rseq': (lookup.row_info(native_id, rid) or {}).get('row_seq', position['last_row_seq'])},
                        )
                if not pending_wc:
                    sess_pos.pop('pending_written_causes', None)
            tm_map = written_overrides['turn_meta']
            emitted_by_turn = sess_pos.setdefault('copied_written_offs', {})
            for (w_nid_w, w_tid_w, dest_tid_w), wt_info in matched_written_turns.items():
                src_recs = tm_map.get((w_nid_w, w_tid_w))
                if not src_recs:
                    continue
                emitted_offs = set(emitted_by_turn.get(dest_tid_w) or ())
                first_row_w, first_rseq_w = wt_info['first_row'], wt_info['first_rseq']
                for w_off, cb, rec in src_recs:
                    if w_off in emitted_offs:
                        continue
                    if cb is None:
                        out_cb, out_cbrs = first_row_w, first_rseq_w
                    else:
                        cb_info = lookup.row_info(native_id, cb)
                        if cb_info is None:
                            wait_list = sess_pos.setdefault('pending_written_causes', {}).setdefault(cb, [])
                            ref_item = [w_nid_w, w_tid_w, dest_tid_w]
                            if ref_item not in wait_list:
                                wait_list.append(ref_item)
                            continue
                        out_cb, out_cbrs = cb, cb_info['row_seq']
                    emitted_offs.add(w_off)
                    out_rec = _clone_turn_meta_record(
                        rec, native_id=native_id, turn_id=dest_tid_w, row_seq=first_rseq_w,
                        caused_by_row=out_cb, caused_by_row_seq=out_cbrs,
                    )
                    log_items.append(out_rec)
                    lookup.add_pending(normalized_index.turn_meta_key(native_id, dest_tid_w), {
                        'k': 'tm', 'rs': first_rseq_w, 'cb': out_cb, 'cbrs': out_cbrs,
                    })
                if emitted_offs:
                    emitted_by_turn[dest_tid_w] = sorted(emitted_offs)

        # 5. Turn metadata declarations / patches.
        copied_written_turns = sess_pos.get('copied_written_turns') or {}
        for tmeta in result.turns:
            if not isinstance(tmeta, NormalizedTurnMeta) or not isinstance(tmeta.id, str) or not tmeta.id:
                raise transcripts.Unavailable('The harness returned invalid turn metadata', state='error')
            if tmeta.public_id is not None and (not isinstance(tmeta.public_id, str) or not tmeta.public_id):
                raise transcripts.Unavailable('Invalid NormalizedTurnMeta.public_id', state='error')
            t_nid = tmeta.native_id or native_id
            _assert_writable_owner(t_nid, require_owned=True)
            public_id_only = False
            if _written_turn_of_parent(tmeta.id) is not None or tmeta.id in written_turns:
                # A written session is never read back, nor is a copy of it: only a row of its own says more of the turn,
                # except a written or copied opener may still record its own session-local public_id fact.
                cause = lookup.row_info(native_id, tmeta.caused_by_row) if tmeta.caused_by_row is not None else None
                if (tmeta.caused_by_row is None
                        or (cause is not None and cause.get('written_ord') is not None)
                        or (tmeta.caused_by_row is not None and lookup.is_retained(native_id, tmeta.caused_by_row))):
                    if tmeta.public_id is None:
                        continue
                    public_id_only = True
            protect_written_opener = False
            if tmeta.id in copied_written_turns:
                if tmeta.caused_by_row is None or tmeta.caused_by_row in written_all_set:
                    continue
                protect_written_opener = True
            tid = _resolve_tid(tmeta.id) or tmeta.id
            declared_rseq = _ensure_session_turn_ord(
                lookup, position, sess_pos, native_id, tid, log_items, known_turns_in_batch, allocate_rseq=True)
            if declared_rseq is None:
                declared_rseq = preallocated_rseq.get(tid)
            rows_key = normalized_index.turn_rows_key(native_id, tid)
            mine = [r['rs'] for r in lookup.pending.get(rows_key, ())] or [r['rs'] for r in lookup.idx.get_all(rows_key)[-1:]]
            meta_rseq = min(mine) if mine else (declared_rseq if declared_rseq is not None else position['last_row_seq'])
            item: dict[str, Any] = {'op': 'turn', 'native_id': native_id, 'turn_id': tid,
                                    'row_seq': meta_rseq}
            if public_id_only:
                item['public_id'] = tmeta.public_id
            else:
                if tmeta.clear:
                    invalid = [f for f in tmeta.clear if f not in _CLEARABLE_TURN_FIELDS]
                    if invalid:
                        raise transcripts.Unavailable(f'Invalid NormalizedTurnMeta.clear fields: {invalid}', state='error')
                    kept_clear = [f for f in tmeta.clear if not (protect_written_opener and f in _WRITTEN_OPENER_FIELDS)]
                    if kept_clear:
                        item['clear'] = kept_clear
                for field_name in ('kind', 'source', 'source_harness', 'source_format', 'started_at', 'ended_at',
                                   'in_context', 'end_state', 'end_reason', 'model', 'effort', 'public_id'):
                    if protect_written_opener and field_name in _WRITTEN_OPENER_FIELDS:
                        continue
                    val = getattr(tmeta, field_name)
                    if val is not None:
                        item[field_name] = val
                if tmeta.usage is not None:
                    item['usage'] = nt.to_data(tmeta.usage)
                if tmeta.native is not None:
                    item['native'] = nt.to_data(tmeta.native)
                if protect_written_opener and 'clear' not in item and not any(k in item for k in _CLEARABLE_TURN_FIELDS):
                    continue
            if tmeta.caused_by_row is not None:
                item['caused_by_row'] = tmeta.caused_by_row
                caused_rseq = _caused_by_rseq(t_nid, tmeta.caused_by_row)
                if caused_rseq is not None:
                    item['caused_by_row_seq'] = caused_rseq
            log_items.append(item)

    # 5b. Record durable native-read proof ONLY on positive evidence that the written session's own file
    #     existed and was read (an explicit written_matched bit or a verified nonempty native view).
    #     Never treat an empty NormalizeIncrementalResult() with view=None as proof, because Codex and
    #     Claude return empty results when a written file has not been installed yet.
    has_written_proof = (
        bool(result.written_matched)
        or (view is not None and view.source.state == 'supported' and bool(view.rows))
    )
    if (sess_pos.get('written_through') is not None and not result.unresolved
            and has_written_proof
            and not idx.get_all(normalized_index.native_read_key(native_id))
            and not any(normalized_index.is_native_read_record(item) and item.get('native_id') == native_id for item in log_items)):
        log_items.append({'op': 'meta', 'native_id': native_id, 'native_read': True})

    # 6. Update session watermark & persist adapter JSON-safe state in its own crash-safe file.
    old_state_file: str | None = None
    if result.state is not None:
        _, old_state_file = _prepare_session_state(conv_fd, sess_pos, result.state)
    if last_row_id is not None:
        sess_pos['last_row'] = last_row_id
    sess_pos['unresolved'] = bool(result.unresolved)
    eff_unshared = bool(result.unshared) or (not shares_rows)
    unshared_flipped = eff_unshared and not bool(sess_pos.get('unshared'))
    if eff_unshared:
        sess_pos['unshared'] = True

    # 7. Append to log.jsonl (fsynced), attach log pointers for compact rewinds/compactions,
    #    atomically commit tiny position.json, clean up superseded state file, then update index.dat.
    new_offset, spans = _append_log_records(conv_fd, position['log_offset'], log_items)
    for log_idx, compact_rw in pending_row_rewinds:
        _, off, length = spans[log_idx]
        compact_rw['log_o'] = off
        compact_rw['log_l'] = length
    if spans and sess_pos.get('compactions'):
        comp_by_seq = {c['seq']: c for c in sess_pos['compactions'] if isinstance(c, dict) and 'seq' in c}
        for rec, off, length in spans:
            if rec.get('op') in ('entry', 'update') and rec.get('seq') in comp_by_seq:
                comp_by_seq[rec['seq']]['log_o'] = off
                comp_by_seq[rec['seq']]['log_l'] = length
    changed = (
        bool(log_items) or result.state is not None or bool(result.matched_rows)
        or bool(result.row_aliases) or bool(result.unresolved) or unshared_flipped
    )
    position['log_offset'] = new_offset
    _save_position(conv_fd, position)
    _cleanup_old_state_file(conv_fd, position, old_state_file)

    if spans:
        index_pairs: list[tuple[str, dict[str, Any]]] = []
        seen_native_read: set[str] = set()
        seen_rotate_alias: set[str] = set()
        for rec, off, length in spans:
            index_pairs.extend(normalized_index.index_entries_for_log_record(rec, off, length))
            op = rec.get('op')
            if normalized_index.is_native_read_record(rec):
                nid = rec.get('native_id')
                if isinstance(nid, str) and nid and nid not in seen_native_read:
                    seen_native_read.add(nid)
                    if not idx.get_all(normalized_index.native_read_key(nid)):
                        index_pairs.append((normalized_index.native_read_key(nid), {'k': 'nr'}))
            if op == 'alias' and rec.get('kind') == 'rotate':
                nid = rec.get('native_id')
                if isinstance(nid, str) and nid and nid not in seen_rotate_alias:
                    seen_rotate_alias.add(nid)
                    if not idx.get_all(normalized_index.rotate_alias_key(nid)):
                        index_pairs.append((normalized_index.rotate_alias_key(nid), {'k': 'ra'}))
        if idx.needs_grow(len(index_pairs)):
            next_tier = next((t for t in normalized_index._BUCKET_TIERS if t > idx.num_buckets),
                             normalized_index._BUCKET_TIERS[-1])
            idx.close()
            idx = normalized_index.rebuild_index(
                conv_fd, position['log_gen'], new_offset, min_buckets=next_tier, reader=reader)
        else:
            idx.append_batch(index_pairs, new_offset)
    return changed, idx


# ---------------------------------------------------------------------------
# O(page) content loading via index.dat + os.pread(log.jsonl)
# ---------------------------------------------------------------------------


@dataclass
class _LoadedEntry:
    seq: int
    row_seq: int
    turn_id: str
    native_id: str
    native_row: str
    part_index: int
    data: dict[str, Any]
    abandoned: bool
    written_ord: int | None = None
    session_ord: int | None = None
    result_link: dict[str, Any] | None = None
    chosen_offset: int | None = None
    chosen_length: int | None = None


def _entry_sort_key(e: _LoadedEntry) -> tuple[int, int, int, int, int]:
    """Order written entries by written_ord (the written file's order), then the session's own rows.

    Entries that share a written row keep their order in the source: one without a row of its own may
    come before the row's entry.
    """
    if e.written_ord is not None:
        return (0, e.written_ord, e.row_seq, e.part_index, e.seq)
    ord_key = e.session_ord if e.session_ord is not None else e.row_seq
    return (1, 0, ord_key, e.part_index, e.seq)


def _canonical_update_payload(entry_data: Mapping[str, Any], result_link: Mapping[str, Any] | None) -> str:
    """Canonical representation of an update's complete payload (entry + result_link) for Rule 3 equality."""
    return json.dumps(
        {'entry': entry_data, 'rl': _compact_result_link(result_link)},
        sort_keys=True, separators=(',', ':'), ensure_ascii=False,
    )


def _cause_owner_chain(
    idx: normalized_index.HashIndex,
    reading_nid: str,
    cause_row: str,
) -> list[str]:
    """Return `reading_nid`'s proved ownership chain for `cause_row` (own session first, then copy parents)."""
    chain: list[str] = []
    cur = reading_nid
    visited: set[str] = set()
    while cur and cur not in visited and len(visited) < _MAX_ALIAS_DEPTH:
        visited.add(cur)
        chain.append(cur)
        recs = idx.get_all(normalized_index.row_key(cur, cause_row))
        if not recs or any(r.get('k') in ('row', 'e', 'w') for r in recs):
            break
        nxt_alias = next((r for r in recs if r.get('k') == 'a'), None)
        if nxt_alias is None:
            break
        parent = nxt_alias.get('from_nid') or nxt_alias.get('to_nid')
        if not isinstance(parent, str) or not parent:
            break
        cur = parent
    return chain


def _row_session_ord(
    idx: normalized_index.HashIndex,
    native_id: str,
    native_row: str,
) -> int | None:
    """Return the per-session ordinal (`so`) recorded for `(native_id, native_row)`, if any."""
    for r in idx.get_all(normalized_index.row_key(native_id, native_row)):
        if r.get('k') in ('row', 'a') and r.get('so') is not None:
            return r['so']
    return None


def _row_order_key(
    idx: normalized_index.HashIndex,
    native_id: str,
    native_row: str,
) -> tuple[int, int] | None:
    """Return session-order merge key `(bucket, ord)`: written `(0, wo)`, then own/matched `(1, so or rs)`."""
    recs = idx.get_all(normalized_index.row_key(native_id, native_row))
    if not recs:
        return None
    best_wo: int | None = None
    best_so: int | None = None
    best_rs: int | None = None
    for r in recs:
        k = r.get('k')
        if k == 'w' and r.get('wo') is not None:
            best_wo = r['wo'] if best_wo is None else min(best_wo, r['wo'])
        elif k in ('row', 'a'):
            if r.get('so') is not None:
                best_so = r['so'] if best_so is None else min(best_so, r['so'])
            if isinstance(r.get('rs'), int):
                best_rs = r['rs'] if best_rs is None else min(best_rs, r['rs'])
        elif k == 'e' and isinstance(r.get('rs'), int):
            best_rs = r['rs'] if best_rs is None else min(best_rs, r['rs'])
        elif k == 'w' and isinstance(r.get('src_rs'), int):
            best_rs = r['src_rs'] if best_rs is None else min(best_rs, r['src_rs'])
    if best_wo is not None:
        return (0, best_wo)
    if best_so is not None:
        return (1, best_so)
    if best_rs is not None:
        return (-1, best_rs)
    return None


def _session_cause_order(
    idx: normalized_index.HashIndex,
    reading_nid: str,
    cb_row: str,
) -> tuple[int, int]:
    """Fallback ordering key for a causing row in `reading_nid` when view history positions are unavailable."""
    recs = idx.get_all(normalized_index.row_key(reading_nid, cb_row))
    best_wo: int | None = None
    best_so: int | None = None
    best_rs: int | None = None
    for r in recs:
        k = r.get('k')
        if k == 'w' and r.get('wo') is not None:
            best_wo = r['wo'] if best_wo is None else max(best_wo, r['wo'])
        elif k in ('row', 'a'):
            if r.get('so') is not None:
                best_so = r['so'] if best_so is None else max(best_so, r['so'])
            if r.get('rs') is not None:
                best_rs = r['rs'] if best_rs is None else max(best_rs, r['rs'])
        elif k == 'e' and r.get('rs') is not None:
            best_rs = r['rs'] if best_rs is None else max(best_rs, r['rs'])
    if best_wo is not None:
        return (0, best_wo)
    if best_so is not None:
        return (1, best_so)
    if best_rs is not None:
        return (1, best_rs)
    # Causes outside reading_nid's own rows (e.g. frozen pre-write source causes) precede written and own rows.
    return (-1, 0)


class _SessionRowState:
    """Cached per-read session row predicates: on-history, stored-anywhere, and cause-active."""

    def __init__(
        self,
        idx: normalized_index.HashIndex,
        position: Mapping[str, Any],
        sess_pos: Mapping[str, Any],
        native_id: str,
        rewinds: list[dict[str, Any]],
        *,
        has_rotate: bool,
        written_fallbacks: tuple[tuple[str, int | None, list[dict[str, Any]], Mapping[str, Any]], ...] = (),
        tip_row_seq: int | None = None,
        tip_session_ord: int | None = None,
        branch_filter=None,
        history_row_ids: set[str] | None = None,
        all_view_row_ids: set[str] | None = None,
    ):
        self.idx = idx
        self.position = position
        self.sess_pos = sess_pos
        self.native_id = native_id
        self.rewinds = rewinds
        self.has_rotate = has_rotate
        self.written_fallbacks = written_fallbacks
        self.tip_row_seq = tip_row_seq
        self.tip_session_ord = tip_session_ord
        self.branch_filter = branch_filter
        self.history_row_ids = history_row_ids
        self.all_view_row_ids = all_view_row_ids
        self._cause_cache: dict[tuple[str, int | None, bool], bool] = {}
        self._row_active_cache: dict[str, bool] = {}
        self._stored_anywhere_cache: dict[str, bool] = {}

    def past_tip(self, row_name: str | None, rseq: int, so: int | None = None) -> bool:
        if self.tip_session_ord is not None:
            eff_so = so if so is not None else (_row_session_ord(self.idx, self.native_id, row_name) if row_name else None)
            if eff_so is not None:
                return eff_so > self.tip_session_ord
        return self.tip_row_seq is not None and rseq > self.tip_row_seq

    def is_cause_active(
        self,
        cb_row: str | None,
        cb_rseq: int | None,
        *,
        allow_written_fallback: bool = True,
    ) -> bool:
        if cb_row is None:
            return True
        cb_row, cb_wo = _written_as(self.idx, self.native_id, cb_row, cb_rseq, self.sess_pos)
        cache_key = (cb_row, cb_rseq, allow_written_fallback)
        cached = self._cause_cache.get(cache_key)
        if cached is not None:
            return cached
        fallbacks = self.written_fallbacks if allow_written_fallback else ()
        if self.history_row_ids is not None:
            equivs = _equivalent_row_ids(self.idx, self.native_id, cb_row) if self.has_rotate else {cb_row}
            if cb_rseq is not None and not _is_cause_known_to_session(
                    self.idx, self.native_id, cb_row, cb_rseq, cb_wo, self.sess_pos,
                    equivs=equivs, has_rotate=self.has_rotate, written_fallbacks=fallbacks):
                self._cause_cache[cache_key] = False
                return False
            if cb_row in self.history_row_ids or (self.has_rotate and any(eq in self.history_row_ids for eq in equivs)):
                self._cause_cache[cache_key] = True
                return True
            if self.all_view_row_ids is not None and (
                    cb_row in self.all_view_row_ids or (self.has_rotate and any(eq in self.all_view_row_ids for eq in equivs))):
                self._cause_cache[cache_key] = False
                return False
            if cb_rseq is None and not _is_cause_known_to_session(
                    self.idx, self.native_id, cb_row, cb_rseq, cb_wo, self.sess_pos,
                    equivs=equivs, has_rotate=self.has_rotate, written_fallbacks=fallbacks):
                self._cause_cache[cache_key] = False
                return False
        else:
            if not _is_cause_known_to_session(
                    self.idx, self.native_id, cb_row, cb_rseq, cb_wo, self.sess_pos,
                    has_rotate=self.has_rotate, written_fallbacks=fallbacks):
                self._cause_cache[cache_key] = False
                return False
        rseq = cb_rseq
        if rseq is None:
            _, found_rseq, _, _, found_wo = _fallback_row_lookup(self.idx, self.native_id, cb_row)
            rseq = found_rseq
            if cb_wo is None:
                cb_wo = found_wo
        eff_rseq = rseq or 0
        cb_so = _row_session_ord(self.idx, self.native_id, cb_row)
        if self.branch_filter is not None:
            active = self.branch_filter(cb_row, eff_rseq, None, False, cb_wo)
        elif self.past_tip(cb_row, eff_rseq, cb_so):
            active = False
        else:
            active = not _is_row_abandoned(
                cb_row, eff_rseq, None, False, self.rewinds, written_ord=cb_wo, session_ord=cb_so)
        self._cause_cache[cache_key] = active
        return active

    def is_row_active(self, row_id: str) -> bool:
        if self.history_row_ids is not None:
            if row_id in self.history_row_ids:
                return True
            if self.has_rotate:
                equivs = _equivalent_row_ids(self.idx, self.native_id, row_id)
                if any(eq in self.history_row_ids for eq in equivs):
                    return True
                if self.all_view_row_ids is not None and any(eq in self.all_view_row_ids for eq in equivs):
                    return False
            elif self.all_view_row_ids is not None and row_id in self.all_view_row_ids:
                return False
        cached = self._row_active_cache.get(row_id)
        if cached is not None:
            return cached
        nrow, rseq, first_seq, _, wo = _fallback_row_lookup(self.idx, self.native_id, row_id)
        if nrow is None or rseq is None:
            active = False
        else:
            row_so = _row_session_ord(self.idx, self.native_id, nrow)
            if self.branch_filter is not None:
                active = self.branch_filter(nrow, rseq, first_seq, False, wo)
            elif self.past_tip(nrow, rseq, row_so):
                active = False
            else:
                active = not _is_row_abandoned(
                    nrow, rseq, first_seq, False, self.rewinds, written_ord=wo, session_ord=row_so)
        self._row_active_cache[row_id] = active
        return active

    def is_row_stored_anywhere(self, row_id: str) -> bool:
        cached = self._stored_anywhere_cache.get(row_id)
        if cached is not None:
            return cached
        found = bool(self.idx.get_all(normalized_index.row_key(self.native_id, row_id)))
        if not found:
            for sinfo in (self.position.get('sessions') or {}).values():
                other_nid = sinfo.get('native_id')
                if isinstance(other_nid, str) and other_nid and other_nid != self.native_id:
                    if self.idx.get_all(normalized_index.row_key(other_nid, row_id)):
                        found = True
                        break
        self._stored_anywhere_cache[row_id] = found
        return found


def _load_entries_for_row(
    idx: normalized_index.HashIndex,
    log_fd: int,
    native_id: str,
    native_row: str,
    *,
    is_cause_active,
    rewinds: list[dict[str, Any]],
    include_abandoned: bool = False,
    branch_filter=None,
    seen_seqs: set[int] | None = None,
    reading_nid: str | None = None,
    reading_session_ord: int | None = None,
    cause_order=None,
    _visited: set[tuple[str, str]] | None = None,
) -> tuple[list[_LoadedEntry], str | None, int | None]:
    """Load and fold all entries for ONE `(native_id, native_row)` using O(1) index lookups and os.pread."""
    committed_offset = idx.log_offset
    is_top = _visited is None
    eff_reading_nid = reading_nid or native_id
    visited = _visited if _visited is not None else set()
    if (native_id, native_row) in visited or len(visited) >= _MAX_ALIAS_DEPTH:
        return [], None, None
    visited.add((native_id, native_row))

    recs = idx.get_all(normalized_index.row_key(native_id, native_row))
    if not recs:
        return [], None, None

    entries_out: list[_LoadedEntry] = []
    found_turn_id: str | None = None
    found_row_seq: int | None = None
    found_session_ord: int | None = None
    local_updates: list[dict[str, Any]] = []
    aliases: list[dict[str, Any]] = []
    written_links: list[dict[str, Any]] = []
    entry_recs: list[dict[str, Any]] = []

    for r in recs:
        k = r.get('k')
        if k == 'row':
            if r.get('t') is not None:
                found_turn_id = r['t']
            if r.get('rs') is not None:
                found_row_seq = r['rs']
            if r.get('so') is not None:
                found_session_ord = r['so']
        elif k == 'e':
            entry_recs.append(r)
            if r.get('t') is not None:
                found_turn_id = r['t']
            if r.get('rs') is not None:
                found_row_seq = r['rs']
        elif k in ('u', 'pu'):
            local_updates.append(r)
        elif k == 'a':
            aliases.append(r)
            if r.get('t') is not None and found_turn_id is None:
                found_turn_id = r['t']
            if r.get('rs') is not None and found_row_seq is None:
                found_row_seq = r['rs']
            if r.get('so') is not None and found_session_ord is None:
                found_session_ord = r['so']
        elif k == 'w':
            written_links.append(r)
            if r.get('t') is not None and found_turn_id is None:
                found_turn_id = r['t']
            if r.get('src_rs') is not None:
                found_row_seq = max(found_row_seq or 0, r['src_rs'])

    def _eff_cause_order(cb_row: str) -> tuple[int, int]:
        if cause_order is not None:
            return cause_order(cb_row)
        return _session_cause_order(idx, eff_reading_nid, cb_row)

    def _resolve_v2_updates(
        entry_row: str,
        v2_upds: list[dict[str, Any]],
        cur_entry: dict[str, Any],
        cur_rl: dict[str, Any] | None,
        *,
        adopt_rl_only_from_row: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
        """Resolve Rule 4 (same-row latest-wins) and Rule 3 (two-row latest-cause-wins with owner tie-break)."""
        same_row: list[dict[str, Any]] = []
        by_cb: dict[str, list[dict[str, Any]]] = {}
        for u in v2_upds:
            cb = u.get('cb')
            if u.get('same') or cb is None or cb == entry_row:
                same_row.append(u)
            else:
                by_cb.setdefault(cb, []).append(u)

        chosen_rec: dict[str, Any] | None = None
        if same_row:
            latest = max(same_row, key=lambda u: u['o'])
            log_rec = normalized_index.read_log_record_at(
                log_fd, latest['o'], latest['l'], committed_offset=committed_offset, index=idx)
            cur_entry = dict(log_rec['entry'])
            if (adopt_rl_only_from_row is None or log_rec.get('native_row') == adopt_rl_only_from_row) and 'result_link' in log_rec:
                cur_rl = _compact_result_link(log_rec.get('result_link'))
            chosen_rec = latest

        if by_cb:
            cb_list = list(by_cb)
            if len(cb_list) > 1:
                cb_list.sort(key=_eff_cause_order)
            for cb_row in cb_list:
                cands = by_cb[cb_row]
                if len(cands) == 1:
                    win_u = cands[0]
                    log_rec = normalized_index.read_log_record_at(
                        log_fd, win_u['o'], win_u['l'], committed_offset=committed_offset, index=idx)
                    win_entry = dict(log_rec['entry'])
                    win_has_rl = (
                        (adopt_rl_only_from_row is None or log_rec.get('native_row') == adopt_rl_only_from_row)
                        and 'result_link' in log_rec
                    )
                    win_rl = _compact_result_link(log_rec.get('result_link')) if win_has_rl else cur_rl
                else:
                    loaded_cands: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, bool]] = []
                    for u in cands:
                        log_rec = normalized_index.read_log_record_at(
                            log_fd, u['o'], u['l'], committed_offset=committed_offset, index=idx)
                        has_rl = (
                            (adopt_rl_only_from_row is None or log_rec.get('native_row') == adopt_rl_only_from_row)
                            and 'result_link' in log_rec
                        )
                        rl_val = _compact_result_link(log_rec.get('result_link')) if has_rl else None
                        loaded_cands.append((u, dict(log_rec['entry']), rl_val, has_rl))
                    payloads = {_canonical_update_payload(e, rl) for _, e, rl, _ in loaded_cands}
                    if len(payloads) == 1:
                        win_u, win_entry, win_rl_raw, win_has_rl = min(loaded_cands, key=lambda x: x[0]['o'])
                    else:
                        chain = _cause_owner_chain(idx, eff_reading_nid, cb_row)
                        rank = {nid_i: idx_i for idx_i, nid_i in enumerate(chain)}
                        win_u, win_entry, win_rl_raw, win_has_rl = min(
                            loaded_cands,
                            key=lambda x: (rank.get(x[0].get('by') or x[0].get('nid'), len(chain)), -x[0]['o']),
                        )
                    win_rl = win_rl_raw if win_has_rl else cur_rl
                cur_entry = win_entry
                cur_rl = win_rl
                chosen_rec = win_u

        return cur_entry, cur_rl, chosen_rec

    def _apply_updates_to_entry(
        entry_dict: dict[str, Any],
        base_rl: dict[str, Any] | None,
        seq: int,
        part_idx: int,
        extra_updates: list[dict[str, Any]],
        *,
        eu_targets: tuple[tuple[str, str], ...] = (),
        base_offset: int | None = None,
        base_length: int | None = None,
        adopt_rl_only_from_row: str | None = None,
        skip_seq_updates: bool = False,
        seq_target_nids: set[str] | None = None,
        pu_cut: int | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, int | None, int | None]:
        # Combine updates indexed by seq, local row updates, and Rule 3 concrete-row updates.
        target_nids = seq_target_nids if seq_target_nids is not None else ({etnid for etnid, _ in eu_targets} or {native_id})
        seq_recs = idx.get_all(normalized_index.seq_key(seq))
        all_upds: list[dict[str, Any]] = [
            u for u in seq_recs
            if (u.get('k') == 'pu'
                and ((skip_seq_updates and pu_cut is not None and u['o'] < pu_cut)
                     or (not skip_seq_updates and (u.get('tnid') is None or u.get('tnid') in target_nids))))
            or (not skip_seq_updates and u.get('k') == 'u'
                and (u.get('tnid') is None or u.get('tnid') in target_nids))
        ]
        seen_offs = {u['o'] for u in all_upds}
        if base_offset is not None:
            seen_offs.add(base_offset)
        for u in extra_updates:
            if u.get('p', 0) == part_idx and u['o'] not in seen_offs:
                all_upds.append(u)
                seen_offs.add(u['o'])
        for etnid, erow in eu_targets:
            for u in idx.get_all(normalized_index.entry_updates_key(erow)):
                if (u.get('k') == 'eu'
                        and (u.get('tnid') or u.get('nid')) == etnid
                        and u.get('p', 0) == part_idx and u['o'] not in seen_offs):
                    all_upds.append(u)
                    seen_offs.add(u['o'])

        pu_upds: list[dict[str, Any]] = []
        v2_upds: list[dict[str, Any]] = []
        for u in all_upds:
            if not is_cause_active(
                u.get('cb'), u.get('cbrs'),
                allow_written_fallback=(u.get('k') == 'pu'),
            ):
                continue
            if u.get('k') == 'pu':
                pu_upds.append(u)
            else:
                v2_upds.append(u)

        cur = entry_dict
        cur_rl = base_rl
        chosen_o = base_offset
        chosen_l = base_length
        if v2_upds:
            cur, cur_rl, chosen_u = _resolve_v2_updates(
                native_row, v2_upds, cur, cur_rl,
                adopt_rl_only_from_row=adopt_rl_only_from_row,
            )
            if chosen_u is not None:
                chosen_o = chosen_u.get('o')
                chosen_l = chosen_u.get('l')
        if pu_upds:
            pu_upds.sort(key=lambda u: u['o'])
            for u in pu_upds:
                log_rec = normalized_index.read_log_record_at(
                    log_fd, u['o'], u['l'], committed_offset=committed_offset, index=idx)
                if cur.get('kind') == 'tool_call' and isinstance(cur.get('body'), dict):
                    body = dict(cur['body'])
                    body['unanswered'] = bool(log_rec['unanswered'])
                    cur = {**cur, 'body': body}
        return cur, cur_rl, chosen_o, chosen_l

    eff_session_ord = reading_session_ord if reading_session_ord is not None else found_session_ord

    # 1. Direct entries on this row.
    for er in entry_recs:
        # Rule 3 entries caused by a later row are resolved uniformly via entry_updates_key below.
        if er.get('cb') is not None:
            continue
        seq = er['seq']
        if seen_seqs is not None and seq in seen_seqs:
            continue
        rseq = er.get('rs', seq)
        if branch_filter is not None:
            is_ab = not branch_filter(native_row, rseq, seq, bool(er.get('ab', False)))
        else:
            is_ab = _is_row_abandoned(
                native_row, rseq, seq, bool(er.get('ab', False)), rewinds, session_ord=eff_session_ord)
        if is_ab and not include_abandoned:
            continue
        base_rec = normalized_index.read_log_record_at(
            log_fd, er['o'], er['l'], committed_offset=committed_offset, index=idx)
        base = dict(base_rec['entry'])
        base_rl = _compact_result_link(er.get('rl') or base_rec.get('result_link'))
        data, eff_rl, chosen_o, chosen_l = _apply_updates_to_entry(
            base, base_rl, seq, er.get('p', 0), local_updates,
            eu_targets=((native_id, native_row),), base_offset=er['o'], base_length=er['l'],
        )
        if seen_seqs is not None:
            seen_seqs.add(seq)
        entries_out.append(_LoadedEntry(
            seq=seq,
            row_seq=rseq,
            turn_id=er.get('t') or found_turn_id or 'preamble',
            native_id=native_id,
            native_row=native_row,
            part_index=er.get('p', 0),
            data=data,
            abandoned=is_ab,
            session_ord=eff_session_ord,
            result_link=eff_rl,
            chosen_offset=chosen_o,
            chosen_length=chosen_l,
        ))

    # 2. Aliased rows (forks / Antigravity double-rewind rotation). An entry of a shared row that both copies gave later is one entry.
    own_parts = {(e.row_seq, e.part_index) for e in entries_out}
    eu_target_pairs: list[tuple[str, str]] = [] if aliases else [(native_id, native_row)]
    for al in aliases:
        al_so = al.get('so') if al.get('so') is not None else eff_session_ord
        if al.get('kind') == 'retained' and al.get('so_o') is not None and al.get('so_l') is not None:
            ret_seq = al.get('src_seq')
            if ret_seq is not None and seen_seqs is not None and ret_seq in seen_seqs:
                continue
            rseq = al.get('rs', ret_seq or 0)
            if branch_filter is not None:
                is_ab = not branch_filter(native_row, rseq, ret_seq, False)
            else:
                is_ab = _is_row_abandoned(native_row, rseq, ret_seq, False, rewinds, session_ord=al_so)
            if is_ab and not include_abandoned:
                continue
            ret_rec = normalized_index.read_log_record_at(
                log_fd, al['so_o'], al['so_l'], committed_offset=committed_offset, index=idx)
            base_ret = dict(ret_rec['entry'])
            base_rl = _compact_result_link(al.get('rl') or ret_rec.get('result_link'))
            ret_part = al.get('src_p', 0)
            if ret_seq is not None:
                data, eff_rl, chosen_o, chosen_l = _apply_updates_to_entry(
                    base_ret, base_rl, ret_seq, ret_part, [],
                    eu_targets=(), base_offset=al['so_o'], base_length=al['so_l'],
                    skip_seq_updates=True, pu_cut=al.get('pu_cut') or al.get('o'),
                )
                if seen_seqs is not None:
                    seen_seqs.add(ret_seq)
            else:
                data, eff_rl, chosen_o, chosen_l = base_ret, base_rl, al['so_o'], al['so_l']
            entries_out.append(_LoadedEntry(
                seq=ret_seq or 0,
                row_seq=rseq,
                turn_id=al.get('t') or found_turn_id or 'preamble',
                native_id=al['to_nid'],
                native_row=native_row,
                part_index=ret_part,
                data=data,
                abandoned=is_ab,
                session_ord=al_so,
                result_link=eff_rl,
                chosen_offset=chosen_o,
                chosen_length=chosen_l,
            ))
            continue
        pair_to = (al['to_nid'], al['to_row'])
        if pair_to not in eu_target_pairs:
            eu_target_pairs.append(pair_to)
        if al['to_row'] != native_row:
            pair_rot = (al['to_nid'], native_row)
            if pair_rot not in eu_target_pairs:
                eu_target_pairs.append(pair_rot)
        sub_entries, sub_tid, sub_rseq = _load_entries_for_row(
            idx, log_fd, al['to_nid'], al['to_row'],
            is_cause_active=is_cause_active,
            rewinds=rewinds,
            include_abandoned=include_abandoned,
            branch_filter=branch_filter,
            seen_seqs=seen_seqs,
            reading_nid=eff_reading_nid,
            reading_session_ord=al_so,
            cause_order=cause_order,
            _visited=visited,
        )
        if found_turn_id is None:
            found_turn_id = sub_tid
        if found_row_seq is None:
            found_row_seq = sub_rseq
        for se in sub_entries:
            if (se.row_seq, se.part_index) in own_parts:
                continue
            # Apply any updates attached specifically to the alias row (or rotated row name).
            if local_updates or al['to_row'] != native_row:
                updated, eff_rl, chosen_o, chosen_l = _apply_updates_to_entry(
                    se.data, se.result_link, se.seq, se.part_index, local_updates,
                    eu_targets=((al['to_nid'], native_row),) if al['to_row'] != native_row else (),
                    base_offset=se.chosen_offset, base_length=se.chosen_length,
                    adopt_rl_only_from_row=native_row if se.written_ord is not None else None,
                    skip_seq_updates=se.written_ord is not None,
                    seq_target_nids={al['to_nid'], native_id},
                )
            else:
                updated, eff_rl = se.data, se.result_link
                chosen_o, chosen_l = se.chosen_offset, se.chosen_length
            entries_out.append(_LoadedEntry(
                seq=se.seq,
                row_seq=se.row_seq,
                turn_id=found_turn_id or se.turn_id,
                native_id=se.native_id,
                native_row=native_row,
                part_index=se.part_index,
                data=updated,
                abandoned=se.abandoned,
                written_ord=se.written_ord,
                session_ord=al_so if al_so is not None else se.session_ord,
                result_link=eff_rl,
                chosen_offset=chosen_o,
                chosen_length=chosen_l,
            ))

    # 3. Written links (1-to-many per written native row, ordered by link_order, deduplicated by src_seq).
    if written_links:
        written_links.sort(key=lambda w: w.get('lo', 0))
        for wl in written_links:
            src_seq = wl.get('src_seq')
            if src_seq is None or (seen_seqs is not None and src_seq in seen_seqs):
                continue
            if wl.get('ki') is not None:
                continue  # kept_index links point inside a compaction's kept list; the compaction entry carries it
            srecs = idx.get_all(normalized_index.seq_key(src_seq))
            base_srec = next((s for s in srecs if s.get('k') == 's'), None)
            if base_srec is None:
                continue
            rseq = wl.get('src_rs') if wl.get('src_rs') is not None else base_srec.get('rs', src_seq)
            w_ord = wl.get('wo')
            if branch_filter is not None:
                is_ab = not branch_filter(native_row, rseq, src_seq, False, w_ord)
            else:
                is_ab = _is_row_abandoned(
                    native_row, rseq, src_seq, False, rewinds, written_ord=w_ord, session_ord=eff_session_ord)
            if is_ab and not include_abandoned:
                continue
            frozen_src = wl.get('so_o') is not None and wl.get('so_l') is not None
            base_o = wl['so_o'] if frozen_src else base_srec['o']
            base_l = wl['so_l'] if frozen_src else base_srec['l']
            base = dict(normalized_index.read_log_record_at(
                log_fd, base_o, base_l, committed_offset=committed_offset, index=idx)['entry'])
            # Written links carry their own remapped result_link (never leaking source session call_row names).
            base_rl = _compact_result_link(wl.get('rl'))
            data, eff_rl, chosen_o, chosen_l = _apply_updates_to_entry(
                base, base_rl, src_seq, wl.get('lo', base_srec.get('p', 0)), local_updates,
                eu_targets=((native_id, native_row),), base_offset=base_o, base_length=base_l,
                adopt_rl_only_from_row=native_row, skip_seq_updates=frozen_src,
                pu_cut=wl.get('pu_cut'),
            )
            if seen_seqs is not None:
                seen_seqs.add(src_seq)
            entries_out.append(_LoadedEntry(
                seq=src_seq,
                row_seq=rseq,
                turn_id=wl.get('t') or base_srec.get('t') or found_turn_id or 'preamble',
                native_id=base_srec.get('nid') or native_id,
                native_row=native_row,
                part_index=base_srec.get('p', 0),
                data=data,
                abandoned=is_ab,
                written_ord=w_ord,
                session_ord=eff_session_ord,
                result_link=eff_rl,
                chosen_offset=chosen_o,
                chosen_length=chosen_l,
            ))

    # 4. Rule 3 entries created solely by a later causing row (e.g. a result stored before its call, or a late
    #    revision showing an entry its own row alone didn't show), shared across sessions where both rows are active.
    if is_top:
        present_parts = {e.part_index for e in entries_out}
        eu_by_part: dict[int, list[dict[str, Any]]] = {}
        seen_eu_offs: set[int] = set()
        for etnid, erow in eu_target_pairs:
            for u in idx.get_all(normalized_index.entry_updates_key(erow)):
                if u.get('k') != 'eu' or (u.get('tnid') or u.get('nid')) != etnid:
                    continue
                part_idx = u.get('p', 0)
                if part_idx in present_parts or u['o'] in seen_eu_offs:
                    continue
                if not is_cause_active(u.get('cb'), u.get('cbrs'), allow_written_fallback=False):
                    continue
                seen_eu_offs.add(u['o'])
                eu_by_part.setdefault(part_idx, []).append(u)
        if eu_by_part:
            eff_rseq = found_row_seq if found_row_seq is not None else 0
            for part_idx, part_upds in sorted(eu_by_part.items()):
                rseq_cand = found_row_seq if found_row_seq is not None else part_upds[0].get('rs', 0)
                if branch_filter is not None:
                    is_ab = not branch_filter(native_row, rseq_cand, part_upds[0].get('seq'), False)
                else:
                    is_ab = _is_row_abandoned(
                        native_row, rseq_cand, part_upds[0].get('seq'), False, rewinds, session_ord=eff_session_ord)
                if is_ab and not include_abandoned:
                    continue
                entry_data, eff_rl, chosen_u = _resolve_v2_updates(native_row, part_upds, {}, None)
                if not entry_data or chosen_u is None:
                    continue
                chosen_seq = chosen_u.get('seq')
                if chosen_seq is not None and seen_seqs is not None and chosen_seq in seen_seqs:
                    continue
                if chosen_seq is not None and seen_seqs is not None:
                    seen_seqs.add(chosen_seq)
                entries_out.append(_LoadedEntry(
                    seq=chosen_seq if chosen_seq is not None else 0,
                    row_seq=rseq_cand if rseq_cand else eff_rseq,
                    turn_id=found_turn_id or chosen_u.get('t') or 'preamble',
                    native_id=chosen_u.get('nid') or native_id,
                    native_row=native_row,
                    part_index=part_idx,
                    data=entry_data,
                    abandoned=is_ab,
                    session_ord=eff_session_ord,
                    result_link=eff_rl,
                    chosen_offset=chosen_u.get('o'),
                    chosen_length=chosen_u.get('l'),
                ))

    entries_out.sort(key=_entry_sort_key)
    return entries_out, found_turn_id, found_row_seq


def _finalize_turn_entries(
    items: list[tuple[_LoadedEntry, str | None, bool | None]],
    *,
    turn_row_ids: set[str],
    idx: normalized_index.HashIndex,
    log_fd: int,
    reading_nid: str,
    is_row_active,
    is_cause_active,
    rewinds: list[dict[str, Any]],
    branch_filter=None,
    cause_order=None,
    has_rotate: bool = False,
    row_meta_for=None,
    row_order_key=None,
    res_include_abandoned=None,
) -> list[tuple[_LoadedEntry, str | None, bool | None]]:
    """Apply Rules 1, 5, and 7 to one hydrated turn's entries.

    - Rule 5: drop any linked ToolResult whose `call_row` is not active in this session; clear `unanswered`
      on any ToolCall answered by an active result with `answers=True`.
    - Rule 1: suppress `in_call_turn=True` results from foreign turns, pull active `in_call_turn=True` results
      for calls in this turn via `call_results_key`, order by own-row position + part_index, and move any
      result stored before its call immediately after that call.
    - Rule 7: pulled results keep their own row's `in_context` and cursor via `row_meta_for`.
    """
    def _row_in_turn(row_id: str) -> bool:
        if row_id in turn_row_ids:
            return True
        if has_rotate:
            return any(eq in turn_row_ids for eq in _equivalent_row_ids(idx, reading_nid, row_id))
        return False

    # 1. Filter own-turn entries by Rule 5 (rewound call) and Rule 1 (in_call_turn belongs to call's turn).
    kept: list[tuple[_LoadedEntry, str | None, bool | None]] = []
    for triple in items:
        le = triple[0]
        rl = le.result_link
        if rl is not None:
            call_row = rl['cr']
            if not is_row_active(call_row):
                continue
            if rl['ict'] and not _row_in_turn(call_row):
                continue
        kept.append(triple)

    # 2. Gather ToolCalls in this turn.
    calls_by_row: dict[str, set[str]] = {}
    call_row_lookup: dict[tuple[str, str], str] = {}
    for le, _, _ in kept:
        if le.data.get('kind') == 'tool_call' and isinstance(le.data.get('body'), Mapping):
            cid = le.data['body'].get('call_id')
            if isinstance(cid, str) and cid:
                calls_by_row.setdefault(le.native_row, set()).add(cid)
                call_row_lookup[(le.native_row, cid)] = le.native_row
                if has_rotate:
                    for eq in _equivalent_row_ids(idx, reading_nid, le.native_row):
                        call_row_lookup.setdefault((eq, cid), le.native_row)

    # 3. Resolve same-turn and cross-turn linked results (Rule 1 + Rule 5).
    answered_calls: set[tuple[str, str]] = set()
    kept_keys: set[tuple[str, int]] = {(le.native_row, le.part_index) for le, _, _ in kept}

    for le, _, _ in kept:
        rl = le.result_link
        if rl is not None and rl['ans'] and le.data.get('kind') == 'tool_result' and isinstance(le.data.get('body'), Mapping):
            cid = le.data['body'].get('call_id')
            if isinstance(cid, str) and cid:
                owner_call_row = call_row_lookup.get((rl['cr'], cid))
                if owner_call_row is not None:
                    answered_calls.add((owner_call_row, cid))

    if calls_by_row and log_fd >= 0:
        loaded_res_cache: dict[str, list[_LoadedEntry]] = {}
        for call_row, call_ids in calls_by_row.items():
            query_rows = _equivalent_row_ids(idx, reading_nid, call_row) if has_rotate else {call_row}
            cand_res_rows: list[str] = []
            seen_cand_rows: set[str] = set()
            for qrow in query_rows:
                for cr in idx.get_all(normalized_index.call_results_key(qrow)):
                    if cr.get('k') != 'cr':
                        continue
                    rrow = cr.get('row')
                    if not isinstance(rrow, str) or not rrow or rrow in seen_cand_rows:
                        continue
                    seen_cand_rows.add(rrow)
                    cand_res_rows.append(rrow)
            for res_row in cand_res_rows:
                if _row_in_turn(res_row) or not is_row_active(res_row):
                    continue
                res_entries = loaded_res_cache.get(res_row)
                if res_entries is None:
                    inc_ab = bool(res_include_abandoned(res_row)) if res_include_abandoned is not None else False
                    res_entries, _, _ = _load_entries_for_row(
                        idx, log_fd, reading_nid, res_row,
                        is_cause_active=is_cause_active,
                        rewinds=rewinds,
                        include_abandoned=inc_ab,
                        branch_filter=branch_filter,
                        cause_order=cause_order,
                    )
                    if inc_ab:
                        for re_item in res_entries:
                            re_item.abandoned = False
                    loaded_res_cache[res_row] = res_entries
                for re_item in res_entries:
                    rl = re_item.result_link
                    if rl is None or rl['cr'] not in query_rows:
                        continue
                    if re_item.data.get('kind') != 'tool_result' or not isinstance(re_item.data.get('body'), Mapping):
                        continue
                    cid = re_item.data['body'].get('call_id')
                    if not isinstance(cid, str) or cid not in call_ids:
                        continue
                    if rl['ans']:
                        answered_calls.add((call_row, cid))
                    if rl['ict'] and (re_item.native_row, re_item.part_index) not in kept_keys:
                        re_cur, re_ctx = row_meta_for(re_item) if row_meta_for is not None else (None, None)
                        kept.append((re_item, re_cur, re_ctx))
                        kept_keys.add((re_item.native_row, re_item.part_index))

    # 4. Clear `unanswered` at read time for every answered ToolCall (Rule 5).
    if answered_calls:
        for le, _, _ in kept:
            if le.data.get('kind') == 'tool_call' and isinstance(le.data.get('body'), Mapping):
                cid = le.data['body'].get('call_id')
                if isinstance(cid, str) and (le.native_row, cid) in answered_calls and le.data['body'].get('unanswered', False):
                    le.data = {**le.data, 'body': {**le.data['body'], 'unanswered': False}}

    # 5. Sort by own-row position + part_index; move any result stored before its call immediately after it (Rule 1).
    if row_order_key is not None:
        kept.sort(key=lambda triple: row_order_key(triple[0]))
    else:
        kept.sort(key=lambda triple: _entry_sort_key(triple[0]))

    call_pos: dict[tuple[str, str], int] = {}
    for idx_i, (le, _, _) in enumerate(kept):
        if le.data.get('kind') == 'tool_call' and isinstance(le.data.get('body'), Mapping):
            cid = le.data['body'].get('call_id')
            if isinstance(cid, str) and cid:
                call_pos[(le.native_row, cid)] = idx_i
                if has_rotate:
                    for eq in _equivalent_row_ids(idx, reading_nid, le.native_row):
                        call_pos.setdefault((eq, cid), idx_i)

    after_call: dict[int, list[tuple[_LoadedEntry, str | None, bool | None]]] = {}
    moved_indices: set[int] = set()
    for idx_i, triple in enumerate(kept):
        le = triple[0]
        rl = le.result_link
        if rl is not None and le.data.get('kind') == 'tool_result' and isinstance(le.data.get('body'), Mapping):
            cid = le.data['body'].get('call_id')
            c_idx = call_pos.get((rl['cr'], cid)) if isinstance(cid, str) and cid else None
            if c_idx is not None and idx_i < c_idx:
                after_call.setdefault(c_idx, []).append(triple)
                moved_indices.add(idx_i)
    if moved_indices:
        reordered: list[tuple[_LoadedEntry, str | None, bool | None]] = []
        for idx_i, triple in enumerate(kept):
            if idx_i in moved_indices:
                continue
            reordered.append(triple)
            if idx_i in after_call:
                reordered.extend(after_call[idx_i])
        kept = reordered

    return kept


def _is_turn_meta_abandoned(
    meta_rseq: int,
    rewinds: list[dict[str, Any]],
    active_entry_rseqs: tuple[int, ...] | list[int] = (),
) -> bool:
    """Whether uncaused turn metadata at `meta_rseq` is abandoned (distinguishing revived same-turn rows from reused turn IDs)."""
    if not _is_row_abandoned('', meta_rseq, None, False, rewinds):
        return False
    if not active_entry_rseqs:
        return True
    # Find the latest cut that abandoned `meta_rseq`; if any active entry of this turn existed
    # in the same pre-cut span (meta_rseq <= e_rs <= at_rseq), a later walk revived this turn.
    cut_at: int | None = None
    for rw in rewinds:
        if rw.get('mode') == 'cut':
            cut_rseq = rw.get('cut_row_seq')
            at_rseq = rw.get('at_row_seq')
            if cut_rseq is not None and meta_rseq > cut_rseq and (at_rseq is None or meta_rseq <= at_rseq):
                cut_at = at_rseq
    return not any(
        e_rs >= meta_rseq and (cut_at is None or e_rs <= cut_at)
        for e_rs in active_entry_rseqs
    )


_TURN_META_SYSTEM_FIELDS = frozenset((
    'op', 'native_id', 'turn_id', 'row_seq', 'clear', 'caused_by_row', 'caused_by_row_seq',
))


def _clone_turn_meta_record(
    rec: Mapping[str, Any],
    *,
    native_id: str,
    turn_id: str,
    row_seq: int,
    caused_by_row: str | None = None,
    caused_by_row_seq: int | None = None,
) -> dict[str, Any]:
    """Clone one resolved `op='turn'` record onto `native_id` for write-time or copy-time materialization."""
    out: dict[str, Any] = {
        'op': 'turn',
        'native_id': native_id,
        'turn_id': turn_id,
        'row_seq': row_seq,
    }
    if rec.get('clear'):
        out['clear'] = list(rec['clear'])
    if caused_by_row is not None:
        out['caused_by_row'] = caused_by_row
        if caused_by_row_seq is not None:
            out['caused_by_row_seq'] = caused_by_row_seq
    for k, v in rec.items():
        if k not in _TURN_META_SYSTEM_FIELDS:
            out[k] = v
    return out


def _materialize_copied_turn_meta(
    conv_fd: int,
    idx: normalized_index.HashIndex,
    lookup: _RowLookup,
    position: Mapping[str, Any],
    harness: str,
    native_id: str,
    sess_pos: dict[str, Any],
    copied_turns: dict[tuple[str, str, str], dict[str, Any]],
    copied_unassigned_rows: Mapping[str, set[str]],
    log_items: list[dict[str, Any]],
    *,
    copied_matched_rows: Mapping[str, set[str]] = (),
    pre_batch_turn_count: int = 0,
    reader=None,
) -> None:
    """Persist each newly matched turn's resolved details from its proved parent onto `native_id`."""
    def _add_revisit(src_nid: str, src_tid_cand: str, dest_tid: str, matched_rows: set[str]) -> None:
        key = (src_nid, src_tid_cand, dest_tid)
        entry = copied_turns.get(key)
        if entry is None:
            tr_recs = lookup.get(normalized_index.turn_rows_key(native_id, dest_tid))
            min_rs = min((tr.get('rs', 0) for tr in tr_recs), default=position['last_row_seq'])
            copied_turns[key] = {'rows': set(matched_rows), 'min_rseq': min_rs}
        else:
            entry['rows'].update(matched_rows)

    def _check_ord_for_causes(src_nid: str, ord_idx: int, matched_cause_rows: set[str]) -> None:
        to_recs = lookup.get(normalized_index.turn_ord_key(native_id, ord_idx))
        if not to_recs:
            return
        dest_tid = to_recs[-1]['t']
        src_tid_cand = dest_tid
        tm_recs = idx.get_all(normalized_index.turn_meta_key(src_nid, src_tid_cand))
        if not tm_recs and dest_tid != 'preamble':
            tr_recs_probe = lookup.get(normalized_index.turn_rows_key(native_id, dest_tid))
            for tr in tr_recs_probe:
                s_info = lookup.row_info(src_nid, tr['row'])
                if (s_info is not None and s_info.get('turn_id')
                        and s_info['turn_id'] != 'preamble'
                        and s_info.get('written_ord') is not None):
                    src_tid_cand = s_info['turn_id']
                    tm_recs = idx.get_all(normalized_index.turn_meta_key(src_nid, src_tid_cand))
                    break
        if any(r.get('cb') in matched_cause_rows for r in tm_recs):
            _add_revisit(src_nid, src_tid_cand, dest_tid, matched_cause_rows)

    # O(1) per batch: pop any previously-pending cross-turn causes now matched, and check the single
    # immediately preceding turn in case `src_nid` grew after an earlier batch.
    pending_causes: dict[str, list[list[str]]] | None = sess_pos.get('pending_copied_causes')
    for src_nid, matched_rows in (copied_matched_rows.items() if isinstance(copied_matched_rows, Mapping) else ()):
        if not matched_rows or src_nid == native_id:
            continue
        if pending_causes:
            for row_id in matched_rows:
                waiters = pending_causes.get(row_id)
                if not waiters:
                    continue
                remaining: list[list[str]] = []
                for item in waiters:
                    if len(item) == 3 and item[0] == src_nid:
                        _add_revisit(item[0], item[1], item[2], {row_id})
                    else:
                        remaining.append(item)
                if remaining:
                    pending_causes[row_id] = remaining
                else:
                    pending_causes.pop(row_id, None)
        if pre_batch_turn_count > 0:
            _check_ord_for_causes(src_nid, pre_batch_turn_count - 1, matched_rows)
    if pending_causes is not None and not pending_causes:
        sess_pos.pop('pending_copied_causes', None)

    # Rare turn_id=None rows (e.g. task_complete) may close any earlier copied turn.
    for src_nid, matched_cause_rows in copied_unassigned_rows.items():
        if not matched_cause_rows or src_nid == native_id:
            continue
        for ord_idx in range(sess_pos.get('turn_count', 0)):
            _check_ord_for_causes(src_nid, ord_idx, matched_cause_rows)
    if not copied_turns:
        return

    log_fd = _open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY)
    try:
        src_ctx_cache: dict[str, tuple[list[dict[str, Any]], Any]] = {}

        def _src_context(src_nid: str) -> tuple[list[dict[str, Any]], Any] | None:
            cached = src_ctx_cache.get(src_nid)
            if cached is not None:
                return cached
            src_sess = _session_entry(position, harness, src_nid)
            if src_sess is None:
                return None
            src_rewinds = _session_rewinds(position, src_nid, log_fd=log_fd, idx=idx, reader=reader)
            src_has_rotate = bool(idx.get_all(normalized_index.rotate_alias_key(src_nid)))
            src_fallbacks = _written_source_fallbacks(
                position, src_sess, src_nid, log_fd=log_fd, idx=idx, reader=reader)

            def _cause_active(cb_row: str | None, cb_rseq: int | None) -> bool:
                if cb_row is None:
                    return True
                own_cb = lookup.row_info(native_id, cb_row)
                if own_cb is not None:
                    return cb_rseq is None or cb_rseq in own_cb['row_seqs']
                cb_row, cb_wo = _written_as(idx, src_nid, cb_row, cb_rseq, src_sess)
                if not _is_cause_known_to_session(
                        idx, src_nid, cb_row, cb_rseq, cb_wo, src_sess,
                        has_rotate=src_has_rotate, written_fallbacks=src_fallbacks):
                    return False
                return not _is_row_abandoned(
                    cb_row, cb_rseq or 0, None, False, src_rewinds,
                    written_ord=cb_wo, session_ord=_row_session_ord(idx, src_nid, cb_row),
                )

            ctx = (src_rewinds, _cause_active)
            src_ctx_cache[src_nid] = ctx
            return ctx

        for (src_nid, src_tid, dest_tid), info in copied_turns.items():
            ctx = _src_context(src_nid)
            if ctx is None:
                continue
            src_rewinds, src_cause_active = ctx
            active_rseqs = [
                tr.get('rs', 0)
                for tr in idx.get_all(normalized_index.turn_rows_key(src_nid, src_tid))
                if lookup.row_info(native_id, tr['row']) is not None
                or not _is_row_abandoned(
                    tr['row'], tr.get('rs', 0), None, False, src_rewinds,
                    written_ord=tr.get('wo'),
                    session_ord=tr.get('so') if tr.get('so') is not None else _row_session_ord(idx, src_nid, tr['row']),
                )
            ]
            src_recs = _collect_turn_meta_records(
                idx, log_fd, src_nid, src_tid,
                is_cause_active=src_cause_active, rewinds=src_rewinds,
                active_entry_rseqs=active_rseqs,
            )
            if not src_recs:
                continue
            existing_tm = lookup.get(normalized_index.turn_meta_key(native_id, dest_tid))
            if not existing_tm:
                for rec in src_recs:
                    cb = rec.get('caused_by_row')
                    cbrs = rec.get('caused_by_row_seq')
                    if cb is not None and not isinstance(cbrs, int) and lookup.row_info(native_id, cb) is None:
                        continue
                    if src_tid != dest_tid and cb is not None:
                        cb_info = lookup.row_info(native_id, cb)
                        src_cb_info = lookup.row_info(src_nid, cb)
                        if (cb_info is not None and cb_info.get('turn_id') not in (None, dest_tid)
                                and src_cb_info is not None and src_cb_info.get('turn_id') == src_tid):
                            continue
                    out_rec = _clone_turn_meta_record(
                        rec, native_id=native_id, turn_id=dest_tid, row_seq=info['min_rseq'],
                        caused_by_row=cb, caused_by_row_seq=cbrs,
                    )
                    log_items.append(out_rec)
                    lookup.add_pending(normalized_index.turn_meta_key(native_id, dest_tid), {
                        'k': 'tm', 'rs': info['min_rseq'], 'cb': cb, 'cbrs': cbrs,
                    })
            else:
                existing_cbs = {r.get('cb') for r in existing_tm if r.get('cb') is not None}
                newly_matched = info['rows']
                for rec in src_recs:
                    cb = rec.get('caused_by_row')
                    cbrs = rec.get('caused_by_row_seq')
                    if isinstance(cb, str) and cb in newly_matched and cb not in existing_cbs:
                        if src_tid != dest_tid:
                            cb_info = lookup.row_info(native_id, cb)
                            src_cb_info = lookup.row_info(src_nid, cb)
                            if (cb_info is not None and cb_info.get('turn_id') not in (None, dest_tid)
                                    and src_cb_info is not None and src_cb_info.get('turn_id') == src_tid):
                                continue
                        out_rec = _clone_turn_meta_record(
                            rec, native_id=native_id, turn_id=dest_tid, row_seq=info['min_rseq'],
                            caused_by_row=cb, caused_by_row_seq=cbrs,
                        )
                        log_items.append(out_rec)
                        lookup.add_pending(normalized_index.turn_meta_key(native_id, dest_tid), {
                            'k': 'tm', 'rs': info['min_rseq'], 'cb': cb, 'cbrs': cbrs,
                        })
            # Record any still-unmatched cause rows of `(src_nid, src_tid)` so later batches resolve in O(1).
            matched_in_turn = info['rows']
            for r in idx.get_all(normalized_index.turn_meta_key(src_nid, src_tid)):
                cb_wait = r.get('cb')
                if (isinstance(cb_wait, str) and cb_wait
                        and cb_wait not in matched_in_turn
                        and not lookup.get(normalized_index.row_key(native_id, cb_wait))):
                    wait_list = sess_pos.setdefault('pending_copied_causes', {}).setdefault(cb_wait, [])
                    entry_ref = [src_nid, src_tid, dest_tid]
                    if entry_ref not in wait_list:
                        wait_list.append(entry_ref)
    finally:
        os.close(log_fd)


def _collect_turn_meta_records(
    idx: normalized_index.HashIndex,
    log_fd: int,
    native_id: str,
    turn_id: str,
    *,
    is_cause_active,
    rewinds: list[dict[str, Any]] = (),
    active_entry_rseqs: tuple[int, ...] | list[int] = (),
) -> list[dict[str, Any]]:
    """Return active, chronologically ordered `op='turn'` log records for `(native_id, turn_id)` in O(1)."""
    recs = list(idx.get_all(normalized_index.turn_meta_key(native_id, turn_id)))
    if len(recs) > 1:
        recs.sort(key=lambda r: r['o'])
    active_records: list[dict[str, Any]] = []
    for r in recs:
        if not is_cause_active(r.get('cb'), r.get('cbrs')):
            continue
        if r.get('cb') is None and r.get('rs') is not None and rewinds:
            if _is_turn_meta_abandoned(r['rs'], rewinds, active_entry_rseqs):
                continue
        active_records.append(normalized_index.read_log_record_at(
            log_fd, r['o'], r['l'], committed_offset=idx.log_offset, index=idx))
    return active_records


_USAGE_COUNTER_FIELDS = (
    'input_tokens', 'output_tokens', 'total_tokens',
    'cached_input_tokens', 'cache_write_tokens', 'reasoning_tokens', 'cost_usd',
)


def _sum_usage_dicts(usages: list[Mapping[str, Any]]) -> dict[str, Any] | None:
    if not usages:
        return None
    out: dict[str, Any] = {}
    for field in _USAGE_COUNTER_FIELDS:
        vals = [
            u[field] for u in usages
            if isinstance(u.get(field), (int, float)) and not isinstance(u.get(field), bool)
        ]
        if vals:
            out[field] = sum(vals)
    return out or None


def _fold_turn_meta_records(recs: list[dict[str, Any]]) -> dict[str, Any]:
    """Fold chronologically ordered `op='turn'` records, summing active `usage_parts` contributions."""
    meta: dict[str, Any] = {}
    usage_parts: dict[str, Any] = {}
    for rec in recs:
        for field_name in rec.get('clear') or ():
            meta.pop(field_name, None)
            if field_name == 'usage':
                usage_parts.clear()
        for key, val in rec.items():
            if key in _TURN_META_SYSTEM_FIELDS:
                continue
            if key == 'usage_parts' and isinstance(val, Mapping):
                meta.pop('usage', None)
                for slot, uval in val.items():
                    if isinstance(uval, Mapping):
                        usage_parts[slot] = uval
                    else:
                        usage_parts.pop(slot, None)
            elif key == 'usage':
                usage_parts.clear()
                meta['usage'] = val
            else:
                meta[key] = val
    if usage_parts:
        summed = _sum_usage_dicts(list(usage_parts.values()))
        if summed is not None:
            meta['usage'] = summed
    return meta


def _load_turn_meta(
    idx: normalized_index.HashIndex,
    log_fd: int,
    native_id: str,
    turn_id: str,
    *,
    is_cause_active,
    rewinds: list[dict[str, Any]] = (),
    active_entry_rseqs: tuple[int, ...] | list[int] = (),
) -> dict[str, Any]:
    """Load and fold turn metadata patches for ONE `(native_id, turn_id)` in O(1)."""
    return _fold_turn_meta_records(_collect_turn_meta_records(
        idx, log_fd, native_id, turn_id,
        is_cause_active=is_cause_active, rewinds=rewinds,
        active_entry_rseqs=active_entry_rseqs,
    ))


def _tip_kept_entry_data(idx, log_fd, native_id, kref, kept_item, is_cause_active, rewinds, branch_filter=None, cause_order=None):
    recs = idx.get_all(normalized_index.row_key(native_id, kref))
    if not any(r.get('k') in ('e', 'a') for r in recs) or not (
        any(r.get('k') in ('u', 'pu') and not is_cause_active(r.get('cb'), r.get('cbrs')) for r in recs)
        or any(r.get('k') == 'eu' and not is_cause_active(r.get('cb'), r.get('cbrs'))
               for r in idx.get_all(normalized_index.entry_updates_key(kref)))
    ):
        return None
    loaded, _, _ = _load_entries_for_row(
        idx, log_fd, native_id, kref, is_cause_active=is_cause_active, rewinds=rewinds,
        include_abandoned=True, branch_filter=branch_filter, cause_order=cause_order)
    match = next((le for le in loaded if le.part_index == kept_item.get('part_index', 0)),
                 loaded[0] if len(loaded) == 1 and loaded[0].data.get('kind') == kept_item.get('kind') else None)
    return match.data if match is not None else None


def _materialize_loaded_turn(
    turn_id: str,
    entries_loaded: list[_LoadedEntry],
    meta: dict[str, Any],
    media_fd: int | None,
    *,
    include_media: bool,
    rewinds: list[dict[str, Any]],
    entry_cursors: list[str | None] | None = None,
    entry_in_context: list[bool] | None = None,
    default_kind: str | None = None,
    default_source: str | None = None,
    default_at: str | None = None,
    default_in_context: bool | None = None,
    context_boundary_row_seq: int | None = None,
    context_boundary_session_ord: int | None = None,
    context_written_ord: int | None = None,
    covered_refs: set[str] | None = None,
    cursor_scope: tuple[str, str, str] | None = None,
    cursor_conv_id: str | None = None,
    cursor_converted: bool = False,
    view_history_row_ids: set[str] | None = None,
    view_all_row_ids: set[str] | None = None,
    is_row_active=None,
    is_row_stored_anywhere=None,
    tip_kept_fn=None,
    reader=None,
) -> tuple[Any, int]:
    from .. import normalized_transcript as nt

    byte_counter = [0]
    entries = []
    has_compaction_bounds = context_boundary_row_seq is not None or context_written_ord is not None or bool(covered_refs)
    for pos, item in enumerate(entries_loaded):
        if reader is not None:
            reader.check()
        data = dict(item.data)
        data['abandoned'] = item.abandoned
        if entry_cursors is not None and pos < len(entry_cursors) and entry_cursors[pos]:
            data['cursor'] = entry_cursors[pos]
        elif cursor_scope is not None and not data.get('cursor'):
            data['cursor'] = _fallback_entry_cursor(
                *cursor_scope, item, turn_id, conv_id=cursor_conv_id, converted=cursor_converted,
            )
        if entry_in_context is not None and pos < len(entry_in_context):
            data['in_context'] = entry_in_context[pos]
        elif has_compaction_bounds:
            # What was written comes first in the session, in the order of its rows there, and then the session's own rows.
            if context_written_ord is not None and item.written_ord is not None:
                out_of_ctx = item.written_ord < context_written_ord
            else:
                if context_boundary_session_ord is not None and item.session_ord is not None:
                    before_boundary = item.session_ord < context_boundary_session_ord
                else:
                    before_boundary = context_boundary_row_seq is not None and item.row_seq < context_boundary_row_seq
                out_of_ctx = (
                    before_boundary
                    or (bool(covered_refs) and (item.native_row in covered_refs or data.get('ref') in covered_refs))
                )
            data['in_context'] = not out_of_ctx
        if (data.get('kind') == 'compaction' and isinstance(data.get('body'), dict)
                and (rewinds or view_all_row_ids is not None or is_row_active is not None)):
            body = dict(data['body'])
            raw_kept = list(body.get('kept') or ())
            new_kept = []
            for kidx, kept_item in enumerate(raw_kept):
                if not isinstance(kept_item, dict):
                    continue
                kref = kept_item.get('ref') if isinstance(kept_item.get('ref'), str) else None
                if item.written_ord is None and kref is not None and is_row_active is not None:
                    # Rule 8: a native/copied compaction's kept entry lives as long as its own row is on this
                    # session's history; one whose ref names no stored row stays, and off_kept/on_kept rewinds still count.
                    # Written compactions (written_ord is not None) keep their original written-row/rewind handling below.
                    if view_all_row_ids is not None and view_history_row_ids is not None:
                        if kref in view_history_row_ids:
                            is_ab = False
                        elif kref in view_all_row_ids:
                            is_ab = True
                        elif is_row_active(kref):
                            is_ab = _is_kept_abandoned(
                                item.seq, kidx, kref, bool(kept_item.get('abandoned', False)), rewinds)
                        elif is_row_stored_anywhere is not None and is_row_stored_anywhere(kref):
                            is_ab = True
                        else:
                            is_ab = _is_kept_abandoned(
                                item.seq, kidx, kref, bool(kept_item.get('abandoned', False)), rewinds)
                    else:
                        if is_row_active(kref):
                            is_ab = False
                        elif is_row_stored_anywhere is not None and is_row_stored_anywhere(kref):
                            is_ab = True
                        else:
                            is_ab = _is_kept_abandoned(
                                item.seq, kidx, kref, bool(kept_item.get('abandoned', False)), rewinds)
                    if not (view_history_row_ids is not None and kref in view_history_row_ids):
                        for rw in rewinds:
                            if rw.get('mode') == 'rows':
                                if [item.seq, kidx] in (rw.get('off_kept') or ()):
                                    is_ab = True
                                if [item.seq, kidx] in (rw.get('on_kept') or ()):
                                    is_ab = False
                elif view_all_row_ids is not None and view_history_row_ids is not None and kref is not None:
                    if kref in view_history_row_ids:
                        is_ab = False
                    elif kref in view_all_row_ids:
                        is_ab = True
                    else:
                        is_ab = _is_kept_abandoned(
                            item.seq, kidx, kref, bool(kept_item.get('abandoned', False)), rewinds)
                else:
                    is_ab = _is_kept_abandoned(
                        item.seq, kidx, kref, bool(kept_item.get('abandoned', False)), rewinds)
                if is_ab:
                    continue
                copied = dict(kept_item)
                if tip_kept_fn is not None and item.written_ord is None and kref is not None and (fresh := tip_kept_fn(kref, kept_item)) is not None:
                    copied = {**{k: v for k, v in copied.items() if k not in ('kind', 'body', 'stop', 'native')},
                              **{k: fresh[k] for k in ('kind', 'body', 'stop', 'native') if k in fresh}}
                copied['abandoned'] = False
                new_kept.append(copied)
            body['kept'] = new_kept
            data['body'] = body
        hydrated = _hydrate_media(data, media_fd, include_media=include_media,
                                  byte_counter=byte_counter, reader=reader)
        byte_counter[0] += len(json.dumps(data, ensure_ascii=True, separators=(',', ':')).encode('utf-8'))
        entries.append(nt.entry_from_data(hydrated))

    kwargs: dict[str, Any] = {'id': turn_id, 'entries': tuple(entries)}
    for key in ('kind', 'source', 'source_harness', 'source_format', 'started_at', 'ended_at',
                'in_context', 'end_state', 'end_reason', 'model', 'effort'):
        if key in meta and meta[key] is not None:
            kwargs[key] = meta[key]
    if 'kind' not in kwargs and default_kind is not None:
        kwargs['kind'] = default_kind
    if 'source' not in kwargs and default_source is not None:
        kwargs['source'] = default_source
    if 'started_at' not in kwargs and default_at is not None:
        kwargs['started_at'] = default_at
    if entries:
        kwargs['in_context'] = any(e.in_context for e in entries)
    elif default_in_context is not None and 'in_context' not in kwargs:
        kwargs['in_context'] = default_in_context
    if 'usage' in meta and meta['usage'] is not None:
        kwargs['usage'] = nt.from_data(meta['usage'], nt.TokenUsage)
    if 'native' in meta and meta['native'] is not None:
        kwargs['native'] = nt.from_data(meta['native'], nt.OpaquePayload)
    return nt.Turn(**kwargs), byte_counter[0]


def _fallback_entry_cursor(
    universe_id: str,
    agent_id: str,
    generation: str,
    item: _LoadedEntry,
    turn_id: str,
    *,
    conv_id: str | None = None,
    converted: bool = False,
) -> str:
    prefix = _CONVERTED_NORM_POS_PREFIX if converted else _NORM_POS_PREFIX
    payload: dict[str, Any] = {
        'u': universe_id,
        'a': agent_id,
        'g': generation,
        'p': f'{prefix}{item.row_seq}:{item.part_index}',
        'r': item.data.get('ref') or item.native_row or None,
        'h': True,
        's': 'after',
        't': turn_id,
        'e': 'after',
    }
    if converted:
        if conv_id:
            payload['cv'] = conv_id
        payload['c'] = 1
    return transcripts._pack(transcripts.CURSOR_PREFIX, payload)


# ---------------------------------------------------------------------------
# Public API: written-session recording & incremental sync
# ---------------------------------------------------------------------------


def _load_session_active_turns_for_write(
    idx: normalized_index.HashIndex,
    log_fd: int,
    position: Mapping[str, Any],
    source_harness: str,
    source_native_id: str,
) -> tuple[list[tuple[str, list[_LoadedEntry]]], dict[str, list[dict[str, Any]]], dict[int, str]]:
    """Load active turns and write-time resolved turn metadata records of `source_native_id`."""
    sess_pos = _session_entry(position, source_harness, source_native_id)
    if sess_pos is None:
        return [], {}, {}
    rewinds = _session_rewinds(position, source_native_id, log_fd=log_fd, idx=idx)
    has_rotate = bool(idx.get_all(normalized_index.rotate_alias_key(source_native_id)))
    written_fallbacks = _written_source_fallbacks(
        position, sess_pos, source_native_id, log_fd=log_fd, idx=idx)
    row_state = _SessionRowState(
        idx, position, sess_pos, source_native_id, rewinds,
        has_rotate=has_rotate, written_fallbacks=written_fallbacks,
    )
    _cause_active = row_state.is_cause_active
    _is_row_active = row_state.is_row_active

    active_turns: list[tuple[str, list[_LoadedEntry]]] = []
    turn_meta_records: dict[str, list[dict[str, Any]]] = {}
    source_row_by_seq: dict[int, str] = {}
    for ord_idx in range(sess_pos.get('turn_count', 0)):
        to_recs = idx.get_all(normalized_index.turn_ord_key(source_native_id, ord_idx))
        if not to_recs:
            continue
        tid = to_recs[-1]['t']
        tr_recs = idx.get_all(normalized_index.turn_rows_key(source_native_id, tid))
        seen_rows: set[str] = set()
        seen_seqs: set[int] = set()
        raw_items: list[tuple[_LoadedEntry, str | None, bool | None]] = []
        for tr in tr_recs:
            rname = tr['row']
            if rname in seen_rows:
                continue
            seen_rows.add(rname)
            loaded, _, _ = _load_entries_for_row(
                idx, log_fd, source_native_id, rname,
                is_cause_active=_cause_active, rewinds=rewinds,
                include_abandoned=False, seen_seqs=seen_seqs,
            )
            for le in loaded:
                raw_items.append((le, None, None))
        finalized = _finalize_turn_entries(
            raw_items,
            turn_row_ids=seen_rows,
            idx=idx,
            log_fd=log_fd,
            reading_nid=source_native_id,
            is_row_active=_is_row_active,
            is_cause_active=_cause_active,
            rewinds=rewinds,
            has_rotate=has_rotate,
        )
        turn_entries = [triple[0] for triple in finalized]
        for le in turn_entries:
            source_row_by_seq.setdefault(le.seq, le.native_row)
        if turn_entries or not tr_recs:
            active_turns.append((tid, turn_entries))
            turn_meta_records[tid] = _collect_turn_meta_records(
                idx, log_fd, source_native_id, tid,
                is_cause_active=_cause_active, rewinds=rewinds,
                active_entry_rseqs=[le.row_seq for le in turn_entries],
            )
    return active_turns, turn_meta_records, source_row_by_seq


def _with_unwritten_entries(boundary, active_turns):
    """The boundary with a link for every source entry the writer gave none: the written row before it, or the first one.
    The entry stays stored, and in the turn of that row, with the native file and without it."""
    given = {
        (link.turn_index, link.entry_index)
        for link in boundary.rows
        if link.turn_index is not None and link.entry_index is not None and link.kept_index is None
    }
    missing = [(t, e) for t, (_, entries) in enumerate(active_turns) for e in range(len(entries)) if (t, e) not in given]
    if not missing:
        return boundary
    first = next((n for n, link in enumerate(boundary.rows) if link.turn_ref is not None), None)
    if first is None:
        return boundary
    placed, reached = [], {}  # a row with no entry stands where it was written: behind what its turn had by then
    last_of_row: dict[str, int] = {}
    for n, link in enumerate(boundary.rows):
        last_of_row[link.native_row] = n
        if link.turn_ref is not None and link.turn_index is not None:
            so_far = reached.get(link.turn_index, -1)
            place = so_far if link.entry_index is None else link.entry_index
            reached[link.turn_index] = max(so_far, place)
            placed.append(((link.turn_index, place), n))
    placed.sort()
    last = list(accumulate((n for _, n in placed), max))  # the last row written of anything up to each place
    # Attach unwritten entries AFTER the last real link sharing anchor.native_row so real multi-part
    # link_order / by_part indices on that row stay unshifted for late NormalizedEntryUpdate(part_index=k)
    # patches; _entry_sort_key still orders same-row entries by source (row_seq, part_index, seq).
    behind: dict[int, list[tuple[WrittenRowLink, int, int]]] = {}
    for place in missing:
        at = bisect_left(placed, (place,))
        anchor = boundary.rows[last[at - 1] if at else first]
        behind.setdefault(last_of_row[anchor.native_row], []).append((anchor, place[0], place[1]))
    rows = [each for n, link in enumerate(boundary.rows) for each in (link, *(
        WrittenRowLink(
            native_row=anchor.native_row, turn_index=turn, entry_index=entry,
            turn_ref=anchor.turn_ref, turn_kind=anchor.turn_kind,
        )
        for anchor, turn, entry in behind.get(n, ())))]
    return replace(boundary, rows=tuple(rows))


def record_written_session(
    agent_dir: Path,
    *,
    source_harness: str,
    source_native_id: str,
    target_harness: str,
    write_result: NormalizeWriteResult,
) -> str:
    """Record that a native session built by from_normalized() continues the source conversation's stored transcript."""
    boundary = write_result.written
    with _store_lock(agent_dir, create=True) as store_fd:
        registry = _load_registry(store_fd)
        conv_id = _find_conversation_by_native_id(registry, source_harness, source_native_id)
        if conv_id is None:
            raise ValueError(f'No stored normalized conversation for {source_harness}:{source_native_id}')
        with _conv_handle(store_fd, conv_id, create=True) as conv_fd:
            position = _load_position(conv_fd, conv_id)
            with normalized_index.open_index(conv_fd, position['log_gen'], position['log_offset'], writable=True) as idx:
                log_fd = _open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY) if position['log_offset'] > 0 else -1
                try:
                    if log_fd >= 0:
                        active_turns, src_turn_meta_records, source_row_by_seq = (
                            _load_session_active_turns_for_write(
                                idx, log_fd, position, source_harness, source_native_id)
                        )
                    else:
                        active_turns, src_turn_meta_records, source_row_by_seq = [], {}, {}
                finally:
                    if log_fd >= 0:
                        os.close(log_fd)

                target_nid = write_result.native_id
                skey = _session_key(target_harness, target_nid)
                target_sess = _new_session_meta(target_harness, target_nid)
                src_sess = _session_entry(position, source_harness, source_native_id)
                active_entry_seqs = {e.seq for _, active_entries in active_turns for e in active_entries}
                if src_sess is not None:
                    target_sess['cwd'] = src_sess.get('cwd')
                    target_sess['title'] = src_sess.get('title')
                    target_sess['system'] = src_sess.get('system')
                    target_sess['lost'] = list(src_sess.get('lost') or ())
                    target_sess['compactions'] = [
                        {k: v for k, v in c.items() if k != 'written_ord'}
                        for c in (src_sess.get('compactions') or ())
                        if c.get('seq') in active_entry_seqs
                    ]

                log_items: list[dict[str, Any]] = []
                written_turns: dict[str, str] = {}
                emitted_turn_ords: set[str] = set()
                link_order_by_row: dict[str, int] = {}
                written_ord_by_row: dict[str, int] = {}
                next_written_ord = 1
                running_seq = 0
                running_row_seq = 0
                through_seen = False

                def _emit_turn_ord(tid: str) -> None:
                    if tid in emitted_turn_ords:
                        return
                    emitted_turn_ords.add(tid)
                    ord_idx = target_sess['turn_count']
                    target_sess['turn_count'] = ord_idx + 1
                    log_items.append({'op': 'turn_ord', 'native_id': target_nid, 'ord': ord_idx, 'turn_id': tid})

                # Record which source entries have explicit WrittenRowLinks; carry unmapped prefix turns too so losses never add up.
                has_turn_refs = boundary is not None and any(
                    isinstance(link, WrittenRowLink) and link.turn_ref is not None
                    for link in boundary.rows
                )
                if has_turn_refs:
                    boundary = _with_unwritten_entries(boundary, active_turns)
                linked_seqs: set[int] = set()
                # Rule 3: an entry written across multiple rows belongs to the FIRST link carrying a turn_ref
                # (falling back to its first link overall when no link carries turn_ref).
                entry_owning_link_idx: dict[int, int] = {}
                if boundary is not None:
                    first_link_by_seq: dict[int, int] = {}
                    for idx_i, link in enumerate(boundary.rows):
                        if not isinstance(link, WrittenRowLink) or not link.native_row:
                            raise ValueError('WrittenRowLink.native_row must be a non-empty string')
                        if link.turn_index is not None and 0 <= link.turn_index < len(active_turns):
                            _, active_entries = active_turns[link.turn_index]
                            if link.entry_index is not None and 0 <= link.entry_index < len(active_entries):
                                seq_id = active_entries[link.entry_index].seq
                                if link.kept_index is None:
                                    linked_seqs.add(seq_id)
                                    first_link_by_seq.setdefault(seq_id, idx_i)
                                    if link.turn_ref is not None and seq_id not in entry_owning_link_idx:
                                        entry_owning_link_idx[seq_id] = idx_i
                    for seq_id, idx_i in first_link_by_seq.items():
                        entry_owning_link_idx.setdefault(seq_id, idx_i)

                # Pre-map source ToolCall row names to the target written row holding the call so
                # result_link.call_row on written_link points to the target session's written call row.
                target_call_row_by_call: dict[tuple[str, str], str] = {}
                target_row_by_src_row: dict[str, str] = {}
                if boundary is not None:
                    for idx_i, link in enumerate(boundary.rows):
                        if link.kept_index is not None:
                            continue
                        if link.turn_index is not None and 0 <= link.turn_index < len(active_turns):
                            _, active_entries = active_turns[link.turn_index]
                            if link.entry_index is not None and 0 <= link.entry_index < len(active_entries):
                                e_obj = active_entries[link.entry_index]
                                if entry_owning_link_idx.get(e_obj.seq) != idx_i:
                                    continue
                                src_names = [e_obj.native_row]
                                s_alias = source_row_by_seq.get(e_obj.seq)
                                if isinstance(s_alias, str) and s_alias and s_alias not in src_names:
                                    src_names.append(s_alias)
                                s_base_row = next(
                                    (s.get('row') for s in idx.get_all(normalized_index.seq_key(e_obj.seq))
                                     if s.get('k') == 's' and isinstance(s.get('row'), str) and s.get('row')),
                                    None,
                                )
                                if s_base_row and s_base_row not in src_names:
                                    src_names.append(s_base_row)
                                e_body = e_obj.data.get('body') if isinstance(e_obj.data.get('body'), Mapping) else None
                                e_cid = e_body.get('call_id') if (e_obj.data.get('kind') == 'tool_call' and e_body) else None
                                for sname in src_names:
                                    target_row_by_src_row.setdefault(sname, link.native_row)
                                    if isinstance(e_cid, str) and e_cid:
                                        target_call_row_by_call.setdefault((sname, e_cid), link.native_row)

                # Emit unmapped prefix entries (and unmapped source turns in legacy mode, or only turns with
                # unmapped entries in turn_ref mode so source turn IDs never leak into target_nid).
                unmapped_turn_indices: set[int] = set()
                seen_unmapped_rows: set[str] = set()
                for t_idx, (stored_tid, active_entries) in enumerate(active_turns):
                    unmapped_entries = [e for e in active_entries if e.seq not in linked_seqs]
                    if not has_turn_refs:
                        _emit_turn_ord(stored_tid)
                    elif unmapped_entries:
                        unmapped_turn_indices.add(t_idx)
                        _emit_turn_ord(stored_tid)
                    for entry_obj in unmapped_entries:
                        target_row_by_src_row.setdefault(entry_obj.native_row, entry_obj.native_row)
                        if entry_obj.data.get('kind') == 'tool_call' and isinstance(entry_obj.data.get('body'), Mapping):
                            u_cid = entry_obj.data['body'].get('call_id')
                            if isinstance(u_cid, str) and u_cid:
                                target_call_row_by_call.setdefault((entry_obj.native_row, u_cid), entry_obj.native_row)
                        ret_pu_cut: int | None = None
                        ret_check_nids = [source_native_id]
                        if src_sess is not None:
                            for cp_nid in src_sess.get('copied_from_sessions') or ():
                                if cp_nid and cp_nid not in ret_check_nids:
                                    ret_check_nids.append(cp_nid)
                        for p_nid in ret_check_nids:
                            for pr in idx.get_all(normalized_index.row_key(p_nid, entry_obj.native_row)):
                                if pr.get('k') in ('w', 'a') and pr.get('pu_cut') is not None:
                                    if pr.get('k') == 'w' and pr.get('src_seq') != entry_obj.seq:
                                        continue
                                    ret_pu_cut = pr['pu_cut'] if ret_pu_cut is None else min(ret_pu_cut, pr['pu_cut'])
                        ret_rl: dict[str, Any] | None = None
                        if entry_obj.result_link is not None:
                            ret_rl = {
                                'call_row': entry_obj.result_link['cr'],
                                'answers': bool(entry_obj.result_link['ans']),
                                'in_call_turn': bool(entry_obj.result_link['ict']),
                            }
                        log_items.append({
                            'op': 'alias',
                            'native_id': target_nid,
                            'alias_row': entry_obj.native_row,
                            'target_native_id': entry_obj.native_id,
                            'target_row': entry_obj.native_row,
                            'kind': 'retained',
                            'row_seq': entry_obj.row_seq,
                            'turn_id': stored_tid,
                            'src_seq': entry_obj.seq,
                            'src_p': entry_obj.part_index,
                            **(
                                {'src_o': entry_obj.chosen_offset, 'src_l': entry_obj.chosen_length}
                                if entry_obj.chosen_offset is not None and entry_obj.chosen_length is not None
                                else {}
                            ),
                            **({'pu_cut': ret_pu_cut} if ret_pu_cut is not None else {}),
                            **({'result_link': ret_rl} if ret_rl is not None else {}),
                        })
                        if entry_obj.native_row not in seen_unmapped_rows:
                            seen_unmapped_rows.add(entry_obj.native_row)
                            if target_sess['first_row'] is None:
                                target_sess['first_row'] = entry_obj.native_row
                            target_sess['row_count'] += 1

                written_row_by_src: dict[tuple[str, int], tuple[str, int]] = {}
                written_row_by_name: dict[str, tuple[str, int]] = {}
                last_written_row: dict[int, str] = {}  # source row_seq -> the last written row of it
                target_turn_order: list[str] = []
                target_turn_sources: dict[str, list[int]] = {}
                source_turn_targets: dict[int, list[str]] = {}
                target_turn_first_entry: dict[str, _LoadedEntry] = {}
                target_turn_empty_hint: dict[str, Mapping[str, Any]] = {}
                target_turn_kind: dict[str, str] = {}
                target_turn_first_rseq: dict[str, int] = {}
                target_turn_first_written_row: dict[str, tuple[str, int]] = {}
                target_turn_last_written_row: dict[str, dict[int, str]] = {}
                if boundary is not None:
                    seen_written_seqs: set[int] = set()
                    for idx_i, link in enumerate(boundary.rows):
                        if link.native_row == boundary.through:
                            through_seen = True
                        matched_turn_id = link.turn_ref if has_turn_refs else link.turn_id
                        src_nid = source_native_id
                        src_row: str | None = None
                        src_part: int | None = None
                        src_seq: int | None = None
                        src_rseq: int | None = None
                        alt_src_rows: list[str] = []
                        src_pu_cut: int | None = None
                        owned_entry: _LoadedEntry | None = None
                        hint_entry_data: Mapping[str, Any] | None = None
                        if link.turn_index is not None and 0 <= link.turn_index < len(active_turns):
                            stored_tid, active_entries = active_turns[link.turn_index]
                            if not has_turn_refs:
                                matched_turn_id = stored_tid
                            if link.entry_index is not None and 0 <= link.entry_index < len(active_entries):
                                entry_obj = active_entries[link.entry_index]
                                if link.kept_index is not None:
                                    ebody = entry_obj.data.get('body')
                                    kept_list = ebody.get('kept') if isinstance(ebody, Mapping) else None
                                    if (isinstance(kept_list, list) and 0 <= link.kept_index < len(kept_list)
                                            and isinstance(kept_list[link.kept_index], Mapping)):
                                        hint_entry_data = kept_list[link.kept_index]
                                else:
                                    hint_entry_data = entry_obj.data
                                src_nid = entry_obj.native_id
                                src_row = entry_obj.native_row
                                src_part = entry_obj.part_index
                                src_rseq = entry_obj.row_seq
                                running_seq = entry_obj.seq
                                running_row_seq = max(running_row_seq, entry_obj.row_seq)
                                # An entry written across multiple native rows follows its owning link
                                # (the first link with turn_ref in turn_ref mode, or the first link overall).
                                is_owner = (
                                    link.kept_index is not None
                                    or (entry_owning_link_idx.get(entry_obj.seq) == idx_i
                                        and entry_obj.seq not in seen_written_seqs)
                                )
                                if is_owner:
                                    src_seq = entry_obj.seq
                                    if link.kept_index is None:
                                        seen_written_seqs.add(entry_obj.seq)
                                        owned_entry = entry_obj
                                        last_written_row[src_rseq] = link.native_row
                                        # Carry all prior row names for this entry across multi-hop re-exports
                                        # (origin concrete row, parent written row, and any intermediate names).
                                        alt_seen: set[str] = {src_row}
                                        s_base = next(
                                            (s for s in idx.get_all(normalized_index.seq_key(entry_obj.seq))
                                             if s.get('k') == 's'),
                                            None,
                                        )
                                        if s_base is not None:
                                            orig_row = s_base.get('row')
                                            if isinstance(orig_row, str) and orig_row and orig_row not in alt_seen:
                                                alt_seen.add(orig_row)
                                                alt_src_rows.append(orig_row)
                                        src_alias_name = source_row_by_seq.get(entry_obj.seq)
                                        if isinstance(src_alias_name, str) and src_alias_name and src_alias_name not in alt_seen:
                                            alt_seen.add(src_alias_name)
                                            alt_src_rows.append(src_alias_name)
                                        # Also carry any earlier written-chain names on source_native_id's own written_link.
                                        parent_check_nids = [source_native_id]
                                        if src_sess is not None:
                                            for cp_nid in src_sess.get('copied_from_sessions') or ():
                                                if cp_nid and cp_nid not in parent_check_nids:
                                                    parent_check_nids.append(cp_nid)
                                        for p_nid in parent_check_nids:
                                            for pr in idx.get_all(normalized_index.row_key(p_nid, src_row)):
                                                if pr.get('k') in ('w', 'a') and pr.get('pu_cut') is not None:
                                                    if pr.get('k') == 'w' and pr.get('src_seq') != entry_obj.seq:
                                                        continue
                                                    src_pu_cut = (
                                                        pr['pu_cut']
                                                        if src_pu_cut is None
                                                        else min(src_pu_cut, pr['pu_cut'])
                                                    )
                                                if pr.get('k') == 'w' and pr.get('src_seq') == entry_obj.seq:
                                                    for prev_name in (pr.get('src_row'), *(pr.get('alt_src_rows') or ())):
                                                        if isinstance(prev_name, str) and prev_name and prev_name not in alt_seen:
                                                            alt_seen.add(prev_name)
                                                            alt_src_rows.append(prev_name)
                                        for mapped_src_name in (src_row, *alt_src_rows):
                                            written_row_by_src.setdefault(
                                                (mapped_src_name, src_rseq), (link.native_row, src_rseq))
                                            written_row_by_name.setdefault(
                                                mapped_src_name, (link.native_row, src_rseq))
                        if matched_turn_id is not None:
                            written_turns[link.native_row] = matched_turn_id
                            if has_turn_refs and matched_turn_id != 'preamble':
                                written_turns[matched_turn_id] = matched_turn_id
                            _emit_turn_ord(matched_turn_id)
                            if has_turn_refs:
                                if matched_turn_id not in target_turn_order:
                                    target_turn_order.append(matched_turn_id)
                                eff_rs = src_rseq if src_rseq is not None else running_row_seq
                                target_turn_first_written_row.setdefault(matched_turn_id, (link.native_row, eff_rs))
                                prev_rs = target_turn_first_rseq.get(matched_turn_id)
                                if prev_rs is None or (eff_rs and (prev_rs == 0 or eff_rs < prev_rs)):
                                    target_turn_first_rseq[matched_turn_id] = eff_rs
                                if owned_entry is not None:
                                    target_turn_first_entry.setdefault(matched_turn_id, owned_entry)
                                    target_turn_last_written_row.setdefault(matched_turn_id, {})[src_rseq] = link.native_row
                                elif hint_entry_data is not None:
                                    target_turn_empty_hint.setdefault(matched_turn_id, hint_entry_data)
                                if isinstance(link.turn_kind, str) and link.turn_kind:
                                    target_turn_kind.setdefault(matched_turn_id, link.turn_kind)
                                if (link.turn_index is not None and 0 <= link.turn_index < len(active_turns)
                                        and (owned_entry is not None
                                             or (link.entry_index is None and not active_turns[link.turn_index][1]))):
                                    s_list = target_turn_sources.setdefault(matched_turn_id, [])
                                    if link.turn_index not in s_list:
                                        s_list.append(link.turn_index)
                                    t_list = source_turn_targets.setdefault(link.turn_index, [])
                                    if matched_turn_id not in t_list:
                                        t_list.append(matched_turn_id)
                        w_ord = written_ord_by_row.get(link.native_row)
                        if w_ord is None:
                            w_ord = next_written_ord
                            written_ord_by_row[link.native_row] = w_ord
                            next_written_ord += 1
                        if src_seq is not None and link.kept_index is None:
                            for comp in target_sess.get('compactions') or ():
                                if comp.get('seq') == src_seq:
                                    comp['written_ord'] = w_ord
                                    comp['native_row'] = link.native_row
                        lo = link_order_by_row.get(link.native_row, 0)
                        link_order_by_row[link.native_row] = lo + 1
                        written_rl: dict[str, Any] | None = None
                        if owned_entry is not None and owned_entry.result_link is not None:
                            src_cr = owned_entry.result_link['cr']
                            ebody = owned_entry.data.get('body') if isinstance(owned_entry.data.get('body'), Mapping) else None
                            res_cid = ebody.get('call_id') if ebody else None
                            mapped_cr = (
                                target_call_row_by_call.get((src_cr, res_cid))
                                if isinstance(res_cid, str) and res_cid else None
                            ) or target_row_by_src_row.get(src_cr)
                            if mapped_cr:
                                written_rl = {
                                    'call_row': mapped_cr,
                                    'answers': bool(owned_entry.result_link['ans']),
                                    'in_call_turn': bool(owned_entry.result_link['ict']),
                                    **({'call_id': res_cid} if isinstance(res_cid, str) and res_cid else {}),
                                }
                        log_items.append({
                            'op': 'written_link',
                            'native_id': target_nid,
                            'native_row': link.native_row,
                            'src_native_id': src_nid,
                            'src_row': src_row,
                            **({'alt_src_rows': alt_src_rows} if alt_src_rows else {}),
                            'src_part': src_part,
                            'src_seq': src_seq,
                            'src_row_seq': src_rseq if src_rseq is not None else running_row_seq,
                            'cum_row_seq': running_row_seq,
                            'written_ord': w_ord,
                            'turn_id': matched_turn_id,
                            'kept_index': link.kept_index,
                            'link_order': lo,
                            **(
                                {'src_o': owned_entry.chosen_offset, 'src_l': owned_entry.chosen_length}
                                if (owned_entry is not None
                                    and owned_entry.chosen_offset is not None
                                    and owned_entry.chosen_length is not None)
                                else {}
                            ),
                            **({'pu_cut': src_pu_cut} if src_pu_cut is not None else {}),
                            **({'result_link': written_rl} if written_rl is not None else {}),
                        })
                        if target_sess['first_row'] is None:
                            target_sess['first_row'] = link.native_row
                        if lo == 0:
                            target_sess['row_count'] += 1
                    if boundary.through is not None and not through_seen:
                        w_ord = next_written_ord
                        next_written_ord += 1
                        through_rseq = running_row_seq or position['last_row_seq']
                        log_items.append({
                            'op': 'written_link',
                            'native_id': target_nid,
                            'native_row': boundary.through,
                            'src_native_id': source_native_id,
                            'src_row': None,
                            'src_part': None,
                            'src_seq': None,
                            'src_row_seq': through_rseq,
                            'cum_row_seq': through_rseq,
                            'written_ord': w_ord,
                            'turn_id': None,
                            'kept_index': None,
                            'link_order': 0,
                        })
                        target_sess['row_count'] += 1

                # Persist each written turn's already-resolved turn details onto target_nid at write time so
                # reading a written session (or any copy/re-export of it) never walks parent edges.
                _fold_meta_recs = _fold_turn_meta_records

                def _map_meta_cause(
                    rec: Mapping[str, Any],
                    row_last_map: Mapping[int, str],
                ) -> tuple[str, int] | None:
                    cb = rec.get('caused_by_row')
                    cbrs = rec.get('caused_by_row_seq')
                    mapped = None
                    if isinstance(cb, str):
                        if isinstance(cbrs, int):
                            mapped = written_row_by_src.get((cb, cbrs))
                        if mapped is None:
                            mapped = written_row_by_name.get(cb)
                        if mapped is None and isinstance(cbrs, int):
                            # A cause without a written row (a turn_duration) happened after the last one written before it.
                            before_cause = max((rs for rs in row_last_map if rs <= cbrs), default=None)
                            if before_cause is not None:
                                mapped = (row_last_map[before_cause], before_cause)
                    return mapped

                def _emit_turn_meta_records(
                    dest_tid: str,
                    first_rseq: int,
                    meta_recs: list[dict[str, Any]],
                    *,
                    row_last_map: Mapping[int, str],
                    allowed_fields: frozenset[str] | None = None,
                    excluded_fields: frozenset[str] = frozenset(),
                    seed_base: Mapping[str, Any] | None = None,
                    tail_override: Mapping[str, Any] | None = None,
                ) -> None:
                    pending_base: dict[str, Any] = dict(seed_base) if seed_base else {}
                    pending_clear: set[str] = set()
                    emitted_any = False

                    def _keep_field(name: str) -> bool:
                        if name in _TURN_META_SYSTEM_FIELDS or name in excluded_fields or name == 'public_id':
                            return False
                        return allowed_fields is None or name in allowed_fields

                    def _flush_pending() -> None:
                        nonlocal emitted_any
                        if not pending_base and not pending_clear:
                            return
                        rec_out: dict[str, Any] = {
                            'op': 'turn',
                            'native_id': target_nid,
                            'turn_id': dest_tid,
                            'row_seq': first_rseq,
                        }
                        if pending_clear:
                            rec_out['clear'] = sorted(pending_clear)
                        rec_out.update(pending_base)
                        log_items.append(rec_out)
                        pending_base.clear()
                        pending_clear.clear()
                        emitted_any = True

                    for rec in meta_recs:
                        mapped = _map_meta_cause(rec, row_last_map)
                        kept_items = {k: v for k, v in rec.items() if _keep_field(k)}
                        kept_clears = [f for f in (rec.get('clear') or ()) if _keep_field(f)]
                        if not kept_items and not kept_clears:
                            continue
                        if mapped is not None:
                            _flush_pending()
                            filtered_rec = dict(kept_items)
                            if kept_clears:
                                filtered_rec['clear'] = kept_clears
                            log_items.append(_clone_turn_meta_record(
                                filtered_rec, native_id=target_nid, turn_id=dest_tid, row_seq=first_rseq,
                                caused_by_row=mapped[0], caused_by_row_seq=mapped[1],
                            ))
                            emitted_any = True
                        else:
                            for f in kept_clears:
                                pending_base.pop(f, None)
                                if f == 'usage':
                                    pending_base.pop('usage_parts', None)
                                if emitted_any:
                                    pending_clear.add(f)
                            for k, v in kept_items.items():
                                if k == 'usage_parts' and isinstance(v, Mapping):
                                    pending_base.pop('usage', None)
                                    existing_up = pending_base.get('usage_parts')
                                    if isinstance(existing_up, dict):
                                        existing_up.update(v)
                                    else:
                                        pending_base['usage_parts'] = dict(v)
                                elif k == 'usage':
                                    pending_base.pop('usage_parts', None)
                                    pending_base[k] = v
                                else:
                                    pending_base[k] = v
                                pending_clear.discard(k)
                    if tail_override:
                        for k, v in tail_override.items():
                            if v is not None:
                                pending_base[k] = v
                                pending_clear.discard(k)
                    _flush_pending()

                if not has_turn_refs:
                    for stored_tid, active_entries in active_turns:
                        meta_recs = src_turn_meta_records.get(stored_tid)
                        if not meta_recs:
                            continue
                        turn_first_rseq = min(
                            (e.row_seq for e in active_entries),
                            default=running_row_seq or position['last_row_seq'],
                        )
                        _emit_turn_meta_records(
                            stored_tid, turn_first_rseq, meta_recs, row_last_map=last_written_row)
                else:
                    # 1. Any source turn carried solely via unmapped prefix aliases keeps its own details.
                    for t_idx in sorted(unmapped_turn_indices):
                        stored_tid, active_entries = active_turns[t_idx]
                        meta_recs = src_turn_meta_records.get(stored_tid)
                        if not meta_recs:
                            continue
                        turn_first_rseq = min(
                            (e.row_seq for e in active_entries),
                            default=running_row_seq or position['last_row_seq'],
                        )
                        _emit_turn_meta_records(
                            stored_tid, turn_first_rseq, meta_recs, row_last_map=last_written_row)

                    # 2. Target turns named by WrittenRowLink.turn_ref (Rules 1, 4, 5, 6).
                    _end_fields = frozenset(('ended_at', 'end_state', 'end_reason'))
                    _usage_fields = frozenset(('usage', 'usage_parts'))
                    _end_and_usage = _end_fields | _usage_fields | frozenset(('native',))
                    _split_shared = frozenset(('model', 'effort', 'source_harness', 'source_format'))

                    def _emit_merged_usage(
                        dest_tid: str,
                        first_rseq: int,
                        u_sources: list[int],
                        *,
                        row_last_map: Mapping[int, str],
                    ) -> None:
                        """Emit per-source usage_parts contributions preserving each source's own mapped cause."""
                        for s_idx in u_sources:
                            s_recs = src_turn_meta_records.get(active_turns[s_idx][0]) or []
                            slot_prefix = f'{s_idx}:'
                            scalar_slot = str(s_idx)
                            seen_slots: set[str] = set()
                            pending_parts: dict[str, Any] = {}

                            def _flush_src_parts() -> None:
                                if not pending_parts:
                                    return
                                log_items.append({
                                    'op': 'turn',
                                    'native_id': target_nid,
                                    'turn_id': dest_tid,
                                    'row_seq': first_rseq,
                                    'usage_parts': dict(pending_parts),
                                })
                                pending_parts.clear()

                            for rec in s_recs:
                                has_clear = 'usage' in (rec.get('clear') or ())
                                has_usage = 'usage' in rec
                                raw_up = rec.get('usage_parts')
                                has_up = isinstance(raw_up, Mapping)
                                if not has_clear and not has_usage and not has_up:
                                    continue
                                delta: dict[str, Any] = {}
                                if has_clear:
                                    for sl in seen_slots:
                                        delta[sl] = None
                                if has_up:
                                    if scalar_slot in seen_slots:
                                        delta[scalar_slot] = None
                                    for sl, uval in raw_up.items():
                                        ns_sl = f'{slot_prefix}{sl}'
                                        delta[ns_sl] = uval
                                        seen_slots.add(ns_sl)
                                if has_usage:
                                    for sl in seen_slots:
                                        if sl != scalar_slot:
                                            delta[sl] = None
                                    delta[scalar_slot] = rec['usage']
                                    seen_slots.add(scalar_slot)
                                if not delta:
                                    continue
                                mapped = _map_meta_cause(rec, row_last_map)
                                if mapped is None:
                                    pending_parts.update(delta)
                                else:
                                    _flush_src_parts()
                                    log_items.append(_clone_turn_meta_record(
                                        {'usage_parts': delta},
                                        native_id=target_nid, turn_id=dest_tid, row_seq=first_rseq,
                                        caused_by_row=mapped[0], caused_by_row_seq=mapped[1],
                                    ))
                            _flush_src_parts()

                    def _opening_kind_source_at(
                        t_tid: str,
                        opening: _LoadedEntry | None,
                        src_folded: Mapping[str, Any],
                    ) -> dict[str, Any]:
                        out_meta: dict[str, Any] = {}
                        if t_tid == 'preamble':
                            out_meta['kind'] = 'preamble'
                            out_meta['source'] = 'harness'
                        elif opening is not None:
                            ekind = opening.data.get('kind')
                            ebody = opening.data.get('body') if isinstance(opening.data.get('body'), Mapping) else {}
                            if ekind in ('user_command', 'user_shell'):
                                out_meta['kind'] = 'command'
                                out_meta['source'] = 'person'
                            elif ekind == 'prompt':
                                out_meta['kind'] = 'prompt'
                                src_v = ebody.get('source') or src_folded.get('source')
                                if src_v is not None:
                                    out_meta['source'] = src_v
                            elif ekind == 'agent_message':
                                out_meta['kind'] = 'prompt'
                                out_meta['source'] = 'agent'
                            elif ekind == 'task_notice':
                                out_meta['kind'] = 'prompt'
                                out_meta['source'] = 'task_notice'
                            else:
                                out_meta['kind'] = 'prompt'
                                if src_folded.get('source') is not None:
                                    out_meta['source'] = src_folded['source']
                        if opening is not None and opening.data.get('at') is not None:
                            out_meta['started_at'] = opening.data['at']
                        return out_meta

                    def _emit_split_finished(dest_tid: str, first_rseq: int, next_tid: str) -> None:
                        next_open = target_turn_first_written_row.get(next_tid)
                        if next_open is not None:
                            log_items.append(_clone_turn_meta_record(
                                {'end_state': 'finished'},
                                native_id=target_nid, turn_id=dest_tid, row_seq=first_rseq,
                                caused_by_row=next_open[0], caused_by_row_seq=next_open[1],
                            ))
                        else:
                            log_items.append({
                                'op': 'turn', 'native_id': target_nid, 'turn_id': dest_tid,
                                'row_seq': first_rseq, 'end_state': 'finished',
                            })

                    for target_tid in target_turn_order:
                        first_rseq = target_turn_first_rseq.get(target_tid)
                        if first_rseq is None:
                            first_rseq = running_row_seq or position['last_row_seq']
                        sources = target_turn_sources.get(target_tid) or []
                        t_last_map = target_turn_last_written_row.get(target_tid) or last_written_row
                        if not sources:
                            # A written turn with written rows and no own entry (e.g. a metadata-only written
                            # preamble, or a compaction's kept-message row that opens a turn in the target view).
                            if target_tid == 'preamble':
                                empty_rec: dict[str, Any] = {
                                    'op': 'turn',
                                    'native_id': target_nid,
                                    'turn_id': 'preamble',
                                    'row_seq': first_rseq,
                                    'kind': 'preamble',
                                    'source': 'harness',
                                    'source_harness': target_harness,
                                }
                                if boundary is not None and boundary.preamble_started_at is not None:
                                    empty_rec['started_at'] = boundary.preamble_started_at
                            else:
                                empty_rec = {
                                    'op': 'turn',
                                    'native_id': target_nid,
                                    'turn_id': target_tid,
                                    'row_seq': first_rseq,
                                    'source': 'person',
                                    'source_harness': target_harness,
                                }
                                if target_tid in target_turn_kind:
                                    empty_rec['kind'] = target_turn_kind[target_tid]
                                hint = target_turn_empty_hint.get(target_tid)
                                if hint is not None:
                                    hkind = hint.get('kind')
                                    hbody = hint.get('body') if isinstance(hint.get('body'), Mapping) else {}
                                    if hkind == 'prompt' and hbody.get('source') is not None:
                                        empty_rec['source'] = hbody['source']
                                    elif hkind == 'agent_message':
                                        empty_rec['source'] = 'agent'
                                    elif hkind == 'task_notice':
                                        empty_rec['source'] = 'task_notice'
                                    if hint.get('at') is not None:
                                        empty_rec['started_at'] = hint['at']
                            log_items.append(empty_rec)
                            continue

                        opening_src = sources[0]
                        opening_tid = active_turns[opening_src][0]
                        opening_recs = src_turn_meta_records.get(opening_tid) or []
                        split_parts = source_turn_targets.get(opening_src) or [target_tid]
                        is_split = len(split_parts) > 1
                        is_merged = len(sources) > 1

                        if target_tid == 'preamble':
                            kind_override: dict[str, Any] | None = {'kind': 'preamble', 'source': 'harness'}
                        elif target_tid in target_turn_kind:
                            kind_override = {'kind': target_turn_kind[target_tid]}
                        else:
                            kind_override = None
                        kind_excluded = frozenset(kind_override) if kind_override else frozenset()
                        if not is_split and not is_merged:
                            if opening_recs or kind_override:
                                _emit_turn_meta_records(
                                    target_tid, first_rseq, opening_recs,
                                    row_last_map=t_last_map,
                                    excluded_fields=kind_excluded,
                                    seed_base=kind_override,
                                )
                            continue

                        if is_split and not is_merged:
                            part_idx = split_parts.index(target_tid)
                            is_first_part = (part_idx == 0)
                            is_last_part = (part_idx == len(split_parts) - 1)
                            src_folded = _fold_meta_recs(opening_recs)
                            shared_base = {k: src_folded[k] for k in _split_shared if k in src_folded}
                            if is_first_part:
                                _emit_turn_meta_records(
                                    target_tid, first_rseq, opening_recs,
                                    row_last_map=t_last_map,
                                    excluded_fields=_end_and_usage | kind_excluded,
                                    seed_base={**shared_base, **(kind_override or {})},
                                )
                                _emit_split_finished(target_tid, first_rseq, split_parts[part_idx + 1])
                            elif is_last_part:
                                open_base = {
                                    **shared_base,
                                    **_opening_kind_source_at(target_tid, target_turn_first_entry.get(target_tid), src_folded),
                                    **(kind_override or {}),
                                }
                                _emit_turn_meta_records(
                                    target_tid, first_rseq, opening_recs,
                                    row_last_map=t_last_map,
                                    allowed_fields=_end_and_usage | _split_shared,
                                    excluded_fields=kind_excluded,
                                    seed_base=open_base,
                                )
                            else:
                                open_base = {
                                    **shared_base,
                                    **_opening_kind_source_at(target_tid, target_turn_first_entry.get(target_tid), src_folded),
                                    **(kind_override or {}),
                                }
                                _emit_turn_meta_records(
                                    target_tid, first_rseq, [],
                                    row_last_map=t_last_map,
                                    seed_base=open_base,
                                )
                                _emit_split_finished(target_tid, first_rseq, split_parts[part_idx + 1])
                            continue

                        # Rule 5: merged source turns (possibly combined with a split opening turn).
                        # Opening source turn's details count; the end comes from the source turn that ends last;
                        # usage is the counter-by-counter sum of every source turn whose LAST part is in target_tid.
                        last_ending_src: int | None = None
                        last_ended_at: str | None = None
                        for s_idx in sources:
                            s_folded = _fold_meta_recs(src_turn_meta_records.get(active_turns[s_idx][0]) or [])
                            if any(s_folded.get(f) is not None for f in _end_fields):
                                s_at = s_folded.get('ended_at')
                                if (last_ending_src is None
                                        or not isinstance(last_ended_at, str)
                                        or (isinstance(s_at, str) and s_at >= last_ended_at)):
                                    last_ending_src = s_idx
                                    last_ended_at = s_at if isinstance(s_at, str) else last_ended_at
                        other_ends_last = (last_ending_src is not None and last_ending_src != opening_src)
                        # A joined turn that goes on in a later part doesn't end here: that part's opening row ends this one.
                        goes_on = next((s_idx for s_idx in sources[1:] if source_turn_targets[s_idx][-1] != target_tid), None)
                        if goes_on is not None:
                            other_ends_last = True
                        usage_sources = [
                            s_idx for s_idx in sources
                            if (source_turn_targets.get(s_idx) or [target_tid])[-1] == target_tid
                        ]
                        if is_split:
                            part_idx = split_parts.index(target_tid)
                            is_first_part = (part_idx == 0)
                            is_last_part = (part_idx == len(split_parts) - 1)
                            src_folded = _fold_meta_recs(opening_recs)
                            shared_base = {k: src_folded[k] for k in _split_shared if k in src_folded}
                            if is_first_part:
                                _emit_turn_meta_records(
                                    target_tid, first_rseq, opening_recs,
                                    row_last_map=t_last_map,
                                    excluded_fields=_end_and_usage | kind_excluded,
                                    seed_base={**shared_base, **(kind_override or {})},
                                )
                                if not other_ends_last:
                                    _emit_split_finished(target_tid, first_rseq, split_parts[part_idx + 1])
                            else:
                                open_base = {
                                    **shared_base,
                                    **_opening_kind_source_at(target_tid, target_turn_first_entry.get(target_tid), src_folded),
                                    **(kind_override or {}),
                                }
                                _emit_turn_meta_records(
                                    target_tid, first_rseq, opening_recs if is_last_part else [],
                                    row_last_map=t_last_map,
                                    allowed_fields=(_end_and_usage | _split_shared) if is_last_part else None,
                                    excluded_fields=(_end_fields if other_ends_last else frozenset()) | _usage_fields | kind_excluded,
                                    seed_base=open_base,
                                )
                                if not (is_last_part or other_ends_last):
                                    _emit_split_finished(target_tid, first_rseq, split_parts[part_idx + 1])
                        else:
                            if opening_recs or kind_override:
                                _emit_turn_meta_records(
                                    target_tid, first_rseq, opening_recs,
                                    row_last_map=t_last_map,
                                    excluded_fields=(_end_fields if other_ends_last else frozenset()) | _usage_fields | kind_excluded,
                                    seed_base=kind_override,
                                )
                        if usage_sources:
                            _emit_merged_usage(
                                target_tid, first_rseq, usage_sources,
                                row_last_map=t_last_map,
                            )
                        if goes_on is not None:
                            parts = source_turn_targets[goes_on]
                            _emit_split_finished(target_tid, first_rseq, parts[parts.index(target_tid) + 1])
                        elif other_ends_last and last_ending_src is not None:
                            end_recs = src_turn_meta_records.get(active_turns[last_ending_src][0]) or []
                            if end_recs:
                                _emit_turn_meta_records(
                                    target_tid, first_rseq, end_recs,
                                    row_last_map=t_last_map,
                                    allowed_fields=_end_fields,
                                )

                old_written_state: str | None = None
                if boundary is not None and boundary.state is not None:
                    _, old_written_state = _prepare_session_state(conv_fd, target_sess, boundary.state)

                target_sess['written_through'] = boundary.through if boundary is not None else None
                target_sess['written_from_session'] = source_native_id
                target_sess['written_max_row_seq'] = position['last_row_seq']
                target_sess['written_source_rewind_count'] = len(position.get('rewinds') or ())
                target_sess['written_source_offset'] = position['log_offset']
                target_sess['written_turns'] = written_turns
                target_sess['last_row'] = boundary.through if boundary is not None else None
                target_sess['last_row_seq'] = running_row_seq or position['last_row_seq']

                position['sessions'][skey] = target_sess
                new_offset, spans = _append_log_records(conv_fd, position['log_offset'], log_items)
                position['log_offset'] = new_offset
                _register_session(registry, target_harness, target_nid, conv_id, has_written=True)
                _save_position(conv_fd, position)
                _cleanup_old_state_file(conv_fd, position, old_written_state)
                _save_registry(store_fd, registry)
                if spans:
                    pairs: list[tuple[str, dict[str, Any]]] = []
                    for rec, off, length in spans:
                        pairs.extend(normalized_index.index_entries_for_log_record(rec, off, length))
                    if idx.needs_grow(len(pairs)):
                        next_tier = next((t for t in normalized_index._BUCKET_TIERS if t > idx.num_buckets),
                                         normalized_index._BUCKET_TIERS[-1])
                        idx.close()
                        normalized_index.rebuild_index(
                            conv_fd, position['log_gen'], new_offset, min_buckets=next_tier).close()
                    else:
                        idx.append_batch(pairs, new_offset)
        return conv_id


def _build_incremental_env(adapter, session: SessionHandle) -> dict[str, str | None]:
    from . import normalization
    base = run_environment.launch(adapter)
    storage_keys = tuple(getattr(adapter, 'storage_env', ()) or ())
    if session.home is not None and storage_keys:
        base = dict(base)
        base[storage_keys[0]] = session.home
    return normalization._scrub_environment(run_environment.absolute_storage(adapter, base, os.getcwd()) or {})


class _DeadlineReader:
    """Lightweight deadline reader for bounded background catch-up slices."""

    def __init__(self, deadline: float):
        self._deadline = deadline

    @property
    def deadline(self) -> float:
        return self._deadline

    def check(self) -> None:
        if time.monotonic() >= self._deadline:
            raise transcripts._ReadDeadline('Normalized catch-up slice exceeded its budget')


def sync_session(
    root: Path,
    agent_dir: Path,
    adapter,
    session: SessionHandle,
    *,
    generation: str | None = None,
    view=None,
    reader=None,
    blocking: bool = True,
    max_rows: int | None = None,
    max_batches: int | None = None,
    _converted_out: list[bool] | None = None,
) -> tuple[str | None, bool]:
    """Catch up the stored normalized transcript for `session` using adapter.normalize_incremental().

    Returns (conv_id, changed). Runs under the store lock so concurrent writers serialize cleanly.
    """
    conv_id, changed, _ = sync_session_slice(
        root, agent_dir, adapter, session,
        generation=generation, view=view, reader=reader,
        blocking=blocking, max_rows=max_rows, max_batches=max_batches,
        _converted_out=_converted_out,
    )
    return conv_id, changed


def _translate_unavailable(error: TranscriptUnavailable) -> transcripts.Unavailable:
    if error.retry and error.state == 'unavailable':
        return transcripts.Retry(error.reason, native_absent=error.native_absent)
    return transcripts.Unavailable(error.reason, retry=error.retry, state=error.state,
                                   native_absent=error.native_absent)


def _rows_changed(adapter, session: SessionHandle, reader):
    """An adapter may raise TranscriptRowsChanged for an unreadable transcript; only a readable one is a retry."""
    source = None
    view_hook = (
        'normalization_view' if native.adapter_hook(adapter, 'normalization_view') is not None
        else ('transcript_view' if native.adapter_hook(adapter, 'transcript_view') is not None else None)
    )
    if view_hook is not None:
        try:
            source = effects.call(adapter, view_hook, session, reader=reader).source
        except (Denied, AgentGone, transcripts.Unavailable) as error:
            return error
        except TranscriptUnavailable as error:
            return _translate_unavailable(error)
        except Exception:  # A provider error can contain native data. It never becomes API text.
            pass
    if source is not None and source.state != 'supported':
        reason = source.reason or 'The harness could not read its transcript'
        if source.retry and source.state == 'unavailable':
            return transcripts.Retry(reason, native_absent=source.native_absent)
        return transcripts.Unavailable(reason, state=source.state, retry=source.retry,
                                       native_absent=source.native_absent)
    return transcripts.Retry('The native transcript changed during synchronization')


def sync_session_slice(
    root: Path,
    agent_dir: Path,
    adapter,
    session: SessionHandle,
    *,
    generation: str | None = None,
    view=None,
    reader=None,
    blocking: bool = True,
    max_rows: int | None = None,
    max_batches: int | None = None,
    _converted_out: list[bool] | None = None,
) -> tuple[str | None, bool, bool]:
    """Catch up the stored normalized transcript and return `(conv_id, changed, has_more)`."""
    from . import normalization

    if session.native_id is None:
        return None, False, False
    if reader is not None:
        reader.check()
    effects.require('normalize_incremental', getattr(adapter, 'name', 'harness'))
    if native.adapter_hook(adapter, 'normalize_incremental') is None:
        raise transcripts.Unavailable(
            f'Incremental transcript normalization is not implemented for {adapter.name} yet')

    harness = getattr(adapter, 'family', None) or getattr(adapter, 'name', session.harness)
    native_id = session.native_id
    skey = _session_key(harness, native_id)
    env = _build_incremental_env(adapter, session)
    delivered_ids = normalization._delivered_ids(agent_dir, native_id, reader=reader, blocking=blocking)
    launch_times = normalization._launch_times(agent_dir, reader=reader)

    with _store_lock(agent_dir, create=True, blocking=blocking, reader=reader) as store_fd:
        if reader is not None:
            reader.check()
        registry = _load_registry(store_fd, reader=reader)
        shares_rows = getattr(adapter, 'shares_rows', True) is not False
        conv_id = _find_conversation_by_native_id(registry, harness, native_id)
        known_rows: Container[str] = frozenset()
        row_owners: dict[str, list[tuple[str, str]]] = {}
        targets_by_conv: dict[str, dict[str, dict[str, str]]] = {}
        prior_state = None
        written_through = None
        position = None
        lazy_known: _LazyConvKnownRows | None = None
        locked_idx: normalized_index.HashIndex | None = None
        written_candidates: list[str] | None = None

        with ExitStack() as stack:
            locked_conv_fd: int | None = None
            try:
                if conv_id is not None:
                    locked_conv_fd = stack.enter_context(_conv_handle(store_fd, conv_id, create=True))
                    position = _load_position(locked_conv_fd, conv_id, reader=reader)
                    raw_sess = position['sessions'].get(skey)
                    if isinstance(raw_sess, dict) and raw_sess.get('converted_from_v1'):
                        if max_batches is not None:
                            if _converted_out is not None:
                                _converted_out.append(True)
                            return conv_id, False, False
                        from . import store_migration
                        old_cid = conv_id
                        new_cid, swapped = store_migration.try_retire_converted_session(
                            store_fd, registry, adapter, session, old_cid, locked_conv_fd, position,
                            harness=harness, skey=skey, generation=generation, view=view,
                            env=env, delivered_ids=delivered_ids, launch_times=launch_times,
                            max_rows=max_rows, reader=reader,
                        )
                        if swapped:
                            stack.close()
                            store_migration.cleanup_unreferenced_conv(store_fd, registry, old_cid)
                            return new_cid, True, False
                        if _converted_out is not None:
                            _converted_out.append(True)
                        return old_cid, False, False
                    if isinstance(raw_sess, dict):
                        prior_state = _load_session_state(locked_conv_fd, raw_sess, reader=reader)
                        written_through = raw_sess.get('written_through')
                        needs_known = shares_rows and (not bool(raw_sess.get('unshared'))) and (
                            bool(raw_sess.get('copy_matching'))
                            or (
                                len(position.get('sessions') or {}) > 1
                                and raw_sess.get('last_seen_conv_offset') != position['log_offset']
                            )
                        )
                        if needs_known:
                            locked_idx = normalized_index.open_index(
                                locked_conv_fd, position['log_gen'], position['log_offset'],
                                writable=True, reader=reader,
                            )
                            session_nids = [
                                s.get('native_id')
                                for s in (position.get('sessions') or {}).values()
                                if isinstance(s, dict) and isinstance(s.get('native_id'), str) and s.get('native_id')
                            ]
                            lazy_known = _LazyConvKnownRows(
                                locked_idx, conv_id, session_nids,
                                exclude_nid=native_id,
                                proved_owner=raw_sess.get('copy_owner') if raw_sess.get('copy_matching') else None,
                                unshared_nids=_unshared_nids(position),
                            )
                            known_rows = lazy_known
                elif shares_rows:
                    known_rows, row_owners, targets_by_conv = _all_known_rows(
                        store_fd, registry, harness, reader=reader)

                changed_any = False
                has_more = False
                batches = 0
                registered = conv_id is not None
                pending_batches: list[NormalizeIncrementalResult] = []
                pending_candidates: set[str] | None = None
                replaying_joined = False
                replaying_proved_nid: str | None = None
                excluded_known: set[str] = set()
                replay_expected: set[str] = set()
                while True:
                    if reader is not None:
                        reader.check()
                    req_known = _FilteredKnownRows(known_rows, excluded_known) if excluded_known else known_rows
                    req = NormalizeIncrementalRequest(
                        session=session,
                        view=view,
                        generation=generation,
                        environment=env,
                        delivered_ids=delivered_ids,
                        launch_times=launch_times,
                        state=prior_state,
                        written_through=written_through,
                        known_rows=req_known,
                        max_rows=max_rows,
                    )
                    try:
                        res = effects.call(adapter, 'normalize_incremental', req, reader=reader)
                    except (Denied, AgentGone, transcripts.Unavailable):
                        raise
                    except TranscriptUnavailable as error:
                        raise _translate_unavailable(error) from None
                    except TranscriptRowsChanged:
                        raise _rows_changed(adapter, session, reader) from None
                    except Exception:
                        raise transcripts.Unavailable(
                            'The harness could not incrementally normalize its transcript', state='error') from None
                    if reader is not None:
                        reader.check()
                    if not isinstance(res, NormalizeIncrementalResult):
                        raise transcripts.Unavailable('The harness returned an invalid incremental result', state='error')

                    joined_existing = replaying_joined
                    proved_nid: str | None = replaying_proved_nid
                    replaying_joined = False
                    replaying_proved_nid = None
                    if conv_id is None:
                        for rw in res.rewinds:
                            if rw.source_native_id:
                                conv_id = _find_conversation_by_native_id(registry, harness, rw.source_native_id)
                                if conv_id is not None:
                                    joined_existing = True
                                    proved_nid = rw.source_native_id
                                    break
                        if conv_id is None:
                            if res.matched_rows:
                                batch_cands = _candidate_conversations(res.matched_rows, row_owners)
                                if batch_cands is not None:
                                    pending_candidates = (
                                        batch_cands if pending_candidates is None
                                        else (pending_candidates & batch_cands)
                                    )
                            if pending_candidates is not None:
                                if len(pending_candidates) == 1:
                                    cand_cid = next(iter(pending_candidates))
                                    all_matched = [
                                        r for b in (*pending_batches, res) for r in b.matched_rows
                                    ]
                                    sess_state, proved_nid, matched_agree = _resolve_in_conv_session_owner(
                                        all_matched, targets_by_conv.get(cand_cid, {}), exclude_nid=native_id)
                                    if sess_state == 'unique':
                                        conv_id = cand_cid
                                        joined_existing = True
                                    elif (sess_state == 'ambiguous' and res.has_more
                                          and len(pending_batches) + 1 < _MAX_AMBIGUOUS_COPY_BATCHES):
                                        pending_batches.append(res)
                                        prior_state = res.state
                                        batches += 1
                                        continue
                                    elif (sess_state == 'ambiguous' and matched_agree
                                          and (not res.has_more or len(pending_batches) + 1 >= _MAX_AMBIGUOUS_COPY_BATCHES)):
                                        conv_id = cand_cid
                                        joined_existing = True
                                elif (len(pending_candidates) > 1 and res.has_more
                                      and len(pending_batches) + 1 < _MAX_AMBIGUOUS_COPY_BATCHES):
                                    # Ambiguous copy prefix across multiple existing conversations: hold until
                                    # a later batch narrows to one unique owner (never guess by registry/session order).
                                    pending_batches.append(res)
                                    prior_state = res.state
                                    batches += 1
                                    continue
                        if conv_id is None:
                            had_matched = bool(res.matched_rows) or any(b.matched_rows for b in pending_batches)
                            if had_matched:
                                # The adapter omitted matched_rows because core advertised known_rows,
                                # but no unique source conversation was proven (ambiguous, conflicting, or
                                # cap-exhausted). Re-run cleanly from pre-copy state with empty known_rows
                                # so no copied rows are dropped before advancing the watermark.
                                conv_id = uid()
                                pending_batches.clear()
                                pending_candidates = None
                                prior_state = None
                                known_rows = frozenset()
                                row_owners = {}
                                batches = 0
                                continue
                            conv_id = uid()
                            known_rows = frozenset()
                            row_owners = {}
                        if joined_existing:
                            # Apply the exact same narrowing rule used on reload so join and later slices never diverge.
                            row_owners = _narrow_conv_row_owners(
                                conv_id, targets_by_conv.get(conv_id, {}), proved_nid, exclude_nid=native_id)
                            if any(
                                isinstance(r, str) and r and r not in row_owners
                                for b in (*pending_batches, res) for r in b.matched_rows
                            ):
                                # Joining narrowed away a matched_row whose body the adapter omitted under the
                                # broader pre-join known_rows. Replay from pre-copy state with narrowed known_rows.
                                pending_batches.clear()
                                pending_candidates = None
                                prior_state = None
                                known_rows = frozenset(row_owners)
                                replaying_joined = True
                                replaying_proved_nid = proved_nid
                                batches = 0
                                continue
                        locked_conv_fd = stack.enter_context(_conv_handle(store_fd, conv_id, create=True))
                        position = _load_position(locked_conv_fd, conv_id, reader=reader)
                    elif position is None:
                        if locked_conv_fd is None:
                            locked_conv_fd = stack.enter_context(_conv_handle(store_fd, conv_id, create=True))
                        position = _load_position(locked_conv_fd, conv_id, reader=reader)

                    assert locked_conv_fd is not None
                    to_apply = [*pending_batches, res]
                    pending_batches.clear()
                    pending_candidates = None
                    opened_here = locked_idx is None
                    idx = (
                        normalized_index.open_index(
                            locked_conv_fd, position['log_gen'], position['log_offset'],
                            writable=True, reader=reader,
                        )
                        if opened_here else locked_idx
                    )
                    unproved = _find_unproved_matched_turns(
                        position, idx, harness, native_id, to_apply,
                        lambda b: lazy_known.owners_for(list(b.matched_rows)) if lazy_known is not None else row_owners,
                    )
                    if unproved:
                        if opened_here:
                            idx.close()
                        else:
                            locked_idx = idx
                        if unproved.issubset(excluded_known):
                            raise transcripts.Unavailable(
                                'The harness matched a row whose local turn could not be proved', state='error')
                        excluded_known.update(unproved)
                        replay_expected.update(unproved)
                        if not registered:
                            conv_id = None
                            position = None
                            locked_conv_fd = None
                            pending_batches.clear()
                            pending_candidates = None
                            prior_state = None
                            replaying_joined = False
                            replaying_proved_nid = None
                            batches = 0
                            known_rows, row_owners, targets_by_conv = _all_known_rows(
                                store_fd, registry, harness, reader=reader)
                        continue
                    if replay_expected:
                        emitted_rows = {
                            r.native_row for b in to_apply for r in b.rows
                            if isinstance(r, NormalizedRowRecord) and isinstance(r.native_row, str) and r.native_row
                        }
                        replay_expected.difference_update(emitted_rows)
                        replay_empty = not any(
                            b.rows or b.matched_rows or b.updates or b.rewinds or b.turns
                            for b in to_apply
                        )
                        if replay_expected and (replay_empty or not res.has_more):
                            if opened_here:
                                idx.close()
                            else:
                                locked_idx = idx
                            raise transcripts.Unavailable(
                                f'The {harness} harness did not return {len(replay_expected)} replayed row(s) '
                                f'as its own after matched_row_turns was omitted',
                                state='error',
                            )
                    changed = False
                    try:
                        for batch_res in to_apply:
                            if lazy_known is not None:
                                eff_owners = lazy_known.owners_for(list(batch_res.matched_rows))
                            else:
                                eff_owners = row_owners
                            batch_written_ov = None
                            cur_sess_meta = position['sessions'].get(skey)
                            is_written_self = isinstance(cur_sess_meta, Mapping) and cur_sess_meta.get('written_from_session') is not None
                            if (not shares_rows or batch_res.unshared) and not is_written_self:
                                if written_candidates is None:
                                    written_candidates = _written_override_candidates(
                                        store_fd, registry, harness, conv_id, reader=reader)
                                if written_candidates:
                                    probe_ids = {
                                        r.native_row for r in batch_res.rows
                                        if isinstance(r, NormalizedRowRecord) and isinstance(r.native_row, str) and r.native_row
                                    }
                                    if isinstance(cur_sess_meta, Mapping) and cur_sess_meta.get('copied_written_turns'):
                                        for tmeta in batch_res.turns:
                                            if isinstance(tmeta, NormalizedTurnMeta) and isinstance(tmeta.caused_by_row, str):
                                                probe_ids.add(tmeta.caused_by_row)
                                        for upd in batch_res.updates:
                                            if isinstance(upd, NormalizedEntryUpdate):
                                                if isinstance(upd.native_row, str):
                                                    probe_ids.add(upd.native_row)
                                                if isinstance(upd.caused_by_row, str):
                                                    probe_ids.add(upd.caused_by_row)
                                    if probe_ids:
                                        batch_written_ov = _load_written_overrides(
                                            store_fd, written_candidates, harness, probe_ids,
                                            pending_causes=(cur_sess_meta.get('pending_written_causes') if isinstance(cur_sess_meta, Mapping) else None),
                                            reader=reader,
                                        )
                            batch_changed, idx = _apply_batch(
                                locked_conv_fd, position, idx, harness, native_id, batch_res,
                                matched_owners=eff_owners, written_overrides=batch_written_ov,
                                shares_rows=shares_rows, view=view, reader=reader,
                            )
                            if lazy_known is not None:
                                lazy_known.rebind(idx)
                            changed = changed or batch_changed
                    finally:
                        if opened_here:
                            idx.close()
                        else:
                            locked_idx = idx
                    sess_entry = position['sessions'][skey]
                    # Keep copy_matching (and any proved copy_owner) active across multi-batch copy syncs until has_more becomes False.
                    still_matching = (
                        bool(res.has_more)
                        and not bool(sess_entry.get('unshared'))
                        and (joined_existing or bool(sess_entry.get('copy_matching')))
                    )
                    next_owner = (proved_nid or sess_entry.get('copy_owner')) if still_matching else None
                    pos_dirty = False
                    if sess_entry.get('copy_matching') != still_matching:
                        sess_entry['copy_matching'] = still_matching
                        pos_dirty = True
                    if sess_entry.get('copy_owner') != next_owner:
                        if next_owner is None:
                            sess_entry.pop('copy_owner', None)
                        else:
                            sess_entry['copy_owner'] = next_owner
                        pos_dirty = True
                    if not res.has_more and sess_entry.get('last_seen_conv_offset') != position['log_offset']:
                        sess_entry['last_seen_conv_offset'] = position['log_offset']
                        pos_dirty = True
                    if pos_dirty:
                        _save_position(locked_conv_fd, position)
                    if not registered:
                        # Commit registry ONLY after batch 1 succeeded, so an interrupted first copy sync retries cleanly.
                        _register_session(
                            registry, harness, native_id, conv_id,
                            has_written=(False if (not shares_rows or sess_entry.get('unshared')) else None),
                        )
                        _save_registry(store_fd, registry)
                        registered = True
                    if sess_entry.get('unshared'):
                        if lazy_known is not None:
                            lazy_known.rebind(None)
                            lazy_known = None
                        known_rows = frozenset()
                        row_owners = {}
                    elif joined_existing and res.has_more:
                        # Subsequent batches in the same call use the exact narrowed row_owners computed at join.
                        known_rows = frozenset(row_owners)
                    changed_any = changed_any or changed
                    if res.state is not None:
                        prior_state = json.loads(json.dumps(dict(res.state), allow_nan=False))
                    else:
                        prior_state = _load_session_state(locked_conv_fd, sess_entry, reader=reader)
                    if not res.has_more:
                        if lazy_known is not None:
                            lazy_known.rebind(None)
                            lazy_known = None
                        known_rows = frozenset()
                    batches += 1
                    has_more = bool(res.has_more)
                    if not has_more or (max_batches is not None and batches >= max_batches):
                        break
                return conv_id, changed_any, has_more
            finally:
                if lazy_known is not None:
                    lazy_known.rebind(None)
                if locked_idx is not None:
                    locked_idx.close()


def try_sync(root: Path, agent_dir: Path) -> bool:
    """Bounded, non-blocking single-slice catch-up helper (called by background workers or tests)."""
    try:
        agent_dir = Path(agent_dir)
        props = records.properties(agent_dir / 'properties.json')
        facts = records.runtime(agent_dir / 'runtime.json')
        native_id = props.get('native_session_id')
        harness_name = props.get('harness')
        if not native_id or not harness_name:
            return False
        from .. import harnesses
        adapter = harnesses.load(root, harness_name)
        if native.adapter_hook(adapter, 'normalize_incremental') is None:
            return False
        session = SessionHandle.from_records(props, facts, agent_dir)
        deadline_reader = _DeadlineReader(time.monotonic() + _TRY_SYNC_SECONDS)
        _, changed = sync_session(
            Path(root),
            agent_dir,
            adapter,
            session,
            reader=deadline_reader,
            blocking=False,
            max_rows=_TRY_SYNC_MAX_ROWS,
            max_batches=1,
        )
        return changed
    except Exception:
        return False


# ---------------------------------------------------------------------------
# View-backed stored read (primary path — O(page))
# ---------------------------------------------------------------------------


def _view_row_id(view, row_index: int) -> str | None:
    if view.row_ids:
        return view.row_ids[row_index]
    return view.rows[row_index].ref


def _is_row_known(idx: normalized_index.HashIndex, native_id: str, rid: str) -> bool:
    return bool(
        idx.get_all(normalized_index.row_key(native_id, rid))
        or idx.get_all(normalized_index.ref_key(native_id, rid))
    )


def _find_missing_selected_rows(
    idx: normalized_index.HashIndex,
    native_id: str,
    view,
    selected_window,
) -> list[str]:
    """Return any non-None row IDs in `selected_window`, or the view's newest row, not yet known to the store."""
    missing: list[str] = []
    checked: set[str] = set()
    for item in selected_window:
        if item[0] == 'view':
            row_idxs = item[2]
        elif item[0] == 'partial':
            row_idxs = item[3]
        else:
            continue
        for i in row_idxs:
            rid = _view_row_id(view, i)
            if rid is None or rid in checked:
                continue
            checked.add(rid)
            if not _is_row_known(idx, native_id, rid):
                missing.append(rid)
    # Also check the view's newest non-None row (and history tail) so a tool result stored
    # in a later turn after sync is caught before returning an earlier page's unanswered call.
    for i in range(len(view.rows) - 1, -1, -1):
        rid = _view_row_id(view, i)
        if rid is not None:
            if rid not in checked:
                checked.add(rid)
                if not _is_row_known(idx, native_id, rid):
                    missing.append(rid)
            break
    for i in reversed(view.history):
        rid = _view_row_id(view, i)
        if rid is not None:
            if rid not in checked:
                checked.add(rid)
                if not _is_row_known(idx, native_id, rid):
                    missing.append(rid)
            break
    return missing


def _find_vanished_turn_specs(
    idx: normalized_index.HashIndex,
    sess_pos: Mapping[str, Any],
    native_id: str,
    all_view_row_ids: set[str],
    history_row_ids: set[str],
    rewinds: list[dict[str, Any]],
    is_cause_active,
    *,
    has_rotate: bool = True,
    view_has_idless_preamble: bool = False,
    reader=None,
) -> tuple[list[tuple[int, str, tuple[str, ...]]], dict[str, tuple[str, tuple[str, ...], int]]]:
    """Rule 2(b): collect vanished turns and vanished prefixes of partially-vanished turns without reading log.jsonl."""
    if sess_pos.get('turn_count', 0) == 0:
        return [], {}
    vanished: list[tuple[tuple[int, int], str, tuple[str, ...]]] = []
    partial_by_view_row: dict[str, tuple[str, tuple[str, ...], tuple[int, int]]] = {}
    scoped_pre = (sess_pos.get('turn_aliases') or {}).get('preamble')
    written_reset_cut = (
        sess_pos.get('written_from_session') is not None
        and any(rw.get('mode') == 'cut' and rw.get('cut_written_ord') == 0 for rw in rewinds)
    )
    for ord_idx in range(sess_pos.get('turn_count', 0)):
        if reader is not None and ord_idx % _CHECK_STRIDE == 0:
            reader.check()
        to_recs = idx.get_all(normalized_index.turn_ord_key(native_id, ord_idx))
        if not to_recs:
            continue
        tid = to_recs[-1]['t']
        is_preamble_tid = tid == 'preamble' or (scoped_pre is not None and tid == scoped_pre)
        tr_recs = idx.get_all(normalized_index.turn_rows_key(native_id, tid))
        if not tr_recs:
            if is_preamble_tid and not view_has_idless_preamble:
                tm_recs = idx.get_all(normalized_index.turn_meta_key(native_id, tid))
                if tm_recs:
                    drseq = to_recs[-1].get('rs')
                    meta_rseq = tm_recs[0].get('rs', drseq)
                    if (meta_rseq is not None
                            and not _is_row_abandoned('', meta_rseq, None, False, rewinds)
                            and not (drseq is None and written_reset_cut)):
                        meta_key = (-2, 0) if meta_rseq == 0 else (1, meta_rseq)
                        vanished.append((meta_key, tid, ()))
            continue
        missing_rows: list[str] = []
        present_history_rows: list[str] = []
        for tr in tr_recs:
            rname = tr['row']
            if not _row_in_view_set(idx, native_id, rname, all_view_row_ids, has_rotate=has_rotate):
                missing_rows.append(rname)
            elif _row_in_view_set(idx, native_id, rname, history_row_ids, has_rotate=has_rotate):
                present_history_rows.append(rname)
        if not missing_rows:
            continue
        own_preamble_meta = (
            is_preamble_tid and bool(idx.get_all(normalized_index.turn_meta_key(native_id, tid)))
        )
        deduped_rows: list[str] = []
        seen_rows: set[str] = set()
        min_key: tuple[int, int] | None = None
        has_active = False
        for rname in missing_rows:
            if rname in seen_rows:
                continue
            seen_rows.add(rname)
            deduped_rows.append(rname)
            row_so = _row_session_ord(idx, native_id, rname)
            row_key_ord = _row_order_key(idx, native_id, rname)
            for r in idx.get_all(normalized_index.row_key(native_id, rname)):
                k = r.get('k')
                if k == 'e':
                    rseq = r.get('rs', r.get('seq', 0))
                    if (is_cause_active(r.get('cb'), r.get('cbrs'))
                            and not _is_row_abandoned(
                                rname, rseq, r.get('seq'), bool(r.get('ab', False)), rewinds, session_ord=row_so)):
                        has_active = True
                        okey = row_key_ord or (1, rseq)
                        min_key = okey if min_key is None else min(min_key, okey)
                elif k == 'a':
                    rseq = r.get('rs', 0)
                    if not _is_row_abandoned(rname, rseq, None, False, rewinds, session_ord=r.get('so') or row_so):
                        has_active = True
                        okey = row_key_ord or (1, rseq)
                        min_key = okey if min_key is None else min(min_key, okey)
                elif k == 'w':
                    rseq = r.get('src_rs', r.get('src_seq', 0))
                    wo = r.get('wo')
                    if not _is_row_abandoned(
                            rname, rseq, r.get('src_seq'), False, rewinds, written_ord=wo, session_ord=row_so):
                        has_active = True
                        okey = (0, wo) if wo is not None else (row_key_ord or (1, rseq))
                        min_key = okey if min_key is None else min(min_key, okey)
                elif k == 'row':
                    rseq = r.get('rs', 0)
                    if not _is_row_abandoned(rname, rseq, None, False, rewinds, session_ord=r.get('so') or row_so):
                        if own_preamble_meta or any(
                            eu.get('k') == 'eu'
                            and (eu.get('tnid') or eu.get('nid')) == native_id
                            and is_cause_active(eu.get('cb'), eu.get('cbrs'))
                            for eu in idx.get_all(normalized_index.entry_updates_key(rname))
                        ):
                            has_active = True
                        okey = row_key_ord or (1, rseq)
                        min_key = okey if min_key is None else min(min_key, okey)
        if not has_active or min_key is None:
            continue
        if present_history_rows:
            spec = (tid, tuple(deduped_rows), min_key)
            for prow in present_history_rows:
                if prow in history_row_ids:
                    partial_by_view_row[prow] = spec
                elif has_rotate:
                    for eq in _equivalent_row_ids(idx, native_id, prow):
                        if eq in history_row_ids:
                            partial_by_view_row[eq] = spec
        else:
            vanished.append((min_key, tid, tuple(deduped_rows)))
    vanished.sort(key=lambda item: item[0])
    return vanished, partial_by_view_row


_VANISHED_CACHE_LOCK = threading.Lock()
_VANISHED_CACHE: OrderedDict[
    tuple[int, int, str, str, str],
    tuple[
        tuple[int, int, int, int, int, bool, bool, bytes, bytes],
        int,
        tuple[tuple[tuple[int, int], str, tuple[str, ...]], ...],
        tuple[tuple[str, tuple[str, tuple[str, ...], tuple[int, int]]], ...],
    ],
] = OrderedDict()
_VANISHED_CACHE_BYTES = 0
_VANISHED_CACHE_MAX = 8
_VANISHED_CACHE_MAX_BYTES = 1 * 1024 * 1024  # 1 MiB retained cap across all cached vanished/partial specs


def _clear_vanished_cache() -> None:
    global _VANISHED_CACHE_BYTES
    with _VANISHED_CACHE_LOCK:
        _VANISHED_CACHE.clear()
        _VANISHED_CACHE_BYTES = 0


def _row_ids_digest(row_ids: Sequence[str]) -> bytes:
    """256-bit collision-resistant BLAKE2b digest over unambiguously length-prefixed row IDs."""
    payload = '\x00'.join(f'{len(rid)}:{rid}' for rid in row_ids).encode('utf-8', errors='surrogatepass')
    return hashlib.blake2b(payload, digest_size=32).digest()


def _estimate_vanished_cache_bytes(
    vanished: Sequence[tuple[int, str, tuple[str, ...]]],
    partial_items: Sequence[tuple[str, tuple[str, tuple[str, ...], int]]],
    *,
    limit: int,
) -> int | None:
    """Estimate retained bytes, counting each shared partial spec once and bailing out immediately past `limit`."""
    total = 256  # fixed overhead for key, digests, and tuple containers
    if total > limit:
        return None
    for _, tid, rows in vanished:
        total += 64 + len(tid)
        if total > limit:
            return None
        for r in rows:
            total += 64 + len(r)
            if total > limit:
                return None
    seen_specs: set[int] = set()
    for prow, spec in partial_items:
        total += 128 + len(prow)
        if total > limit:
            return None
        spec_id = id(spec)
        if spec_id not in seen_specs:
            seen_specs.add(spec_id)
            ptid, rows, _ = spec
            total += 64 + len(ptid)
            if total > limit:
                return None
            for r in rows:
                total += 64 + len(r)
                if total > limit:
                    return None
    return total


def _find_vanished_turn_specs_cached(
    conv_fd: int,
    position: Mapping[str, Any],
    conv_id: str,
    harness: str,
    idx: normalized_index.HashIndex,
    sess_pos: Mapping[str, Any],
    native_id: str,
    all_view_row_seq: Sequence[str],
    history_row_seq: Sequence[str],
    all_view_row_ids: set[str],
    history_row_ids: set[str],
    rewinds: list[dict[str, Any]],
    is_cause_active,
    *,
    has_rotate: bool = True,
    view_has_idless_preamble: bool = False,
    reader=None,
) -> tuple[list[tuple[int, str, tuple[str, ...]]], dict[str, tuple[str, tuple[str, ...], int]]]:
    """Bounded exact cache around `_find_vanished_turn_specs` so paging a large view pays the scan once."""
    global _VANISHED_CACHE_BYTES
    if reader is not None:
        reader.check()
    if sess_pos.get('turn_count', 0) == 0:
        return [], {}
    st = os.fstat(conv_fd)
    dir_key = (st.st_dev, st.st_ino, conv_id, harness, native_id)
    all_digest = _row_ids_digest(all_view_row_seq)
    hist_digest = all_digest if history_row_seq == all_view_row_seq else _row_ids_digest(history_row_seq)
    store_sig = (
        position['log_gen'],
        position['log_offset'],
        sess_pos.get('turn_count', 0),
        sess_pos.get('row_count', 0),
        len(rewinds),
        bool(has_rotate),
        bool(view_has_idless_preamble),
        all_digest,
        hist_digest,
    )
    with _VANISHED_CACHE_LOCK:
        cached = _VANISHED_CACHE.get(dir_key)
        if cached is not None and cached[0] == store_sig:
            _VANISHED_CACHE.move_to_end(dir_key)
            return list(cached[2]), dict(cached[3])
    vanished, partial_by_view_row = _find_vanished_turn_specs(
        idx, sess_pos, native_id, all_view_row_ids, history_row_ids,
        rewinds, is_cause_active, has_rotate=has_rotate,
        view_has_idless_preamble=view_has_idless_preamble, reader=reader,
    )
    van_tuple = tuple(vanished)
    part_tuple = tuple(partial_by_view_row.items())
    entry_bytes = _estimate_vanished_cache_bytes(van_tuple, part_tuple, limit=_VANISHED_CACHE_MAX_BYTES)
    with _VANISHED_CACHE_LOCK:
        prev = _VANISHED_CACHE.pop(dir_key, None)
        if prev is not None:
            _VANISHED_CACHE_BYTES = max(0, _VANISHED_CACHE_BYTES - prev[1])
        if entry_bytes is not None:
            _VANISHED_CACHE[dir_key] = (store_sig, entry_bytes, van_tuple, part_tuple)
            _VANISHED_CACHE_BYTES += entry_bytes
            _VANISHED_CACHE.move_to_end(dir_key)
            while (len(_VANISHED_CACHE) > _VANISHED_CACHE_MAX
                   or _VANISHED_CACHE_BYTES > _VANISHED_CACHE_MAX_BYTES):
                _, evicted = _VANISHED_CACHE.popitem(last=False)
                _VANISHED_CACHE_BYTES = max(0, _VANISHED_CACHE_BYTES - evicted[1])
    return vanished, partial_by_view_row


def _group_min_order_key(
    idx: normalized_index.HashIndex,
    native_id: str,
    view,
    row_indexes: tuple[int, ...],
) -> tuple[int, int] | None:
    best: tuple[int, int] | None = None
    for i in row_indexes:
        rid = _view_row_id(view, i)
        if rid is None:
            continue
        okey = _row_order_key(idx, native_id, rid)
        if okey is not None:
            best = okey if best is None else min(best, okey)
            break
    return best


def _view_row_order_key(
    idx: normalized_index.HashIndex,
    native_id: str,
    loaded,
    row_index: int,
) -> tuple[int, int] | None:
    """Return the session-order key for a view row, following the nearest preceding named row when ID-less."""
    rid = _view_row_id(loaded.view, row_index)
    if rid is None:
        place = loaded.history_places.get(row_index)
        if place is not None:
            for prev_place in range(place - 1, -1, -1):
                prev_rid = _view_row_id(loaded.view, loaded.view.history[prev_place])
                if prev_rid is not None:
                    rid = prev_rid
                    break
    if rid is None:
        return None
    return _row_order_key(idx, native_id, rid)


def _is_stored_cursor(cursor: str | None) -> bool:
    if not isinstance(cursor, str):
        return False
    if cursor.startswith(NORM_CURSOR_PREFIX) or cursor.startswith(_LEGACY_NORM_CURSOR_PREFIX):
        return True
    if cursor.startswith(transcripts.CURSOR_PREFIX):
        try:
            saved = transcripts._unpack(cursor, transcripts.CURSOR_PREFIX)
        except Exception:
            return False
        pos = saved.get('p')
        return isinstance(pos, str) and (
            pos.startswith(_NORM_POS_PREFIX)
            or pos.startswith(_CONVERTED_NORM_POS_PREFIX)
            or pos.startswith(_LEGACY_NORM_POS_PREFIX)
        )
    return False


def _check_converted_cursor(
    data: Mapping[str, Any],
    *,
    conv_id: str,
    is_converted: bool,
    generation: str,
) -> None:
    """Validate optional `cv` / `c` / `norm2c:` fields; unreachable for ordinary cursors."""
    cv = data.get('cv')
    if cv is not None and not isinstance(cv, str):
        raise ValueError('Invalid transcript cursor')
    c_flag = data.get('c')
    if c_flag is not None and c_flag != 1:
        raise ValueError('Invalid transcript cursor')
    pos = data.get('p')
    is_conv_cur = c_flag == 1 or (isinstance(pos, str) and pos.startswith(_CONVERTED_NORM_POS_PREFIX))
    if (cv is not None and cv != conv_id) or (is_conv_cur and not is_converted):
        raise transcripts.Changed('rewritten', None, generation)


def _reject_legacy_cursor_if_v1(
    cursor: str,
    universe_id: str,
    agent_id: str,
    generation: str,
    *,
    explicit_generation: bool,
    replaced_resume: str | None,
) -> None:
    """Reject saved v1 stored-row cursors (`mv2-norm-v1:` and `norm:` inside `mv2-row-v1:`) with `rewritten` after scope checks."""
    if cursor.startswith(_LEGACY_NORM_CURSOR_PREFIX):
        data = transcripts._unpack(cursor, _LEGACY_NORM_CURSOR_PREFIX)
        if data.get('u') != universe_id or data.get('a') != agent_id:
            raise ValueError('Transcript cursor belongs to a different agent or universe')
        if data.get('g') != generation:
            if explicit_generation:
                raise ValueError('This cursor belongs to another generation')
            raise transcripts.Changed('replaced', replaced_resume, generation)
        raise transcripts.Changed('rewritten', None, generation)
    if cursor.startswith(transcripts.CURSOR_PREFIX):
        data = transcripts._unpack(cursor, transcripts.CURSOR_PREFIX)
        pos = data.get('p')
        if isinstance(pos, str) and pos.startswith(_LEGACY_NORM_POS_PREFIX):
            if data.get('u') != universe_id or data.get('a') != agent_id:
                raise ValueError('This cursor belongs to another agent')
            if data.get('g') != generation:
                if explicit_generation:
                    raise ValueError('This cursor belongs to another generation')
                raise transcripts.Changed('replaced', replaced_resume, generation)
            raise transcripts.Changed('rewritten', None, generation)


def _parse_norm_pos(pos: str) -> int:
    parts = pos.split(':')
    if len(parts) != 3 or parts[0] not in (_NORM_POS_PREFIX[:-1], _CONVERTED_NORM_POS_PREFIX[:-1]):
        raise ValueError('Invalid transcript cursor')
    try:
        row_seq = int(parts[1])
        part_idx = int(parts[2])
    except ValueError:
        raise ValueError('Invalid transcript cursor') from None
    if row_seq < 0 or part_idx < 0:
        raise ValueError('Invalid transcript cursor')
    return row_seq


def _build_combined_view_turns(
    idx: normalized_index.HashIndex,
    native_id: str,
    groups,
    view,
    vanished_specs: list[tuple[tuple[int, int], str, tuple[str, ...]]],
    partial_by_view_row: Mapping[str, tuple[str, tuple[str, ...], tuple[int, int]]] = (),
) -> tuple[list[tuple[Any, ...]], list[tuple[int, int] | None]]:
    """Merge vanished turns, reconstructed partially-vanished turns, and remaining view turns in session order."""
    partial_view_idxs: dict[str, list[int]] = {}
    partial_meta: dict[str, tuple[tuple[int, int], tuple[str, ...]]] = {}
    surviving_groups: list[tuple[int, Any, tuple[int, ...]]] = []
    vanished_by_tid: dict[str, tuple[tuple[int, int], tuple[str, ...]]] = {
        vtid: (v_key, vrows) for v_key, vtid, vrows in vanished_specs
    }
    partial_specs_by_tid: dict[str, tuple[tuple[int, int], tuple[str, ...]]] = {
        ptid: (p_key, prows) for ptid, prows, p_key in partial_by_view_row.values()
    }

    def _claim_into_partial(stid: str, sidxs: Sequence[int]) -> None:
        if stid in vanished_by_tid:
            v_key, vrows = vanished_by_tid.pop(stid)
            partial_meta[stid] = (v_key, vrows)
        elif stid in partial_specs_by_tid and stid not in partial_meta:
            partial_meta[stid] = partial_specs_by_tid[stid]
        elif stid not in partial_meta:
            st_key = _group_min_order_key(idx, native_id, view, tuple(sidxs))
            partial_meta[stid] = (st_key if st_key is not None else (1, 0), ())
        partial_view_idxs.setdefault(stid, []).extend(sidxs)

    for g_idx, (turn_item, row_indexes) in enumerate(groups):
        remaining: list[int] = []
        touched_group = False
        last_claimed_ptid: str | None = None
        if partial_by_view_row:
            for i in row_indexes:
                rid = _view_row_id(view, i)
                if rid is None:
                    # Rows without an ID follow the nearest preceding row that has one.
                    if last_claimed_ptid is not None:
                        partial_view_idxs[last_claimed_ptid].append(i)
                    else:
                        remaining.append(i)
                elif rid in partial_by_view_row:
                    ptid, prows, p_rseq = partial_by_view_row[rid]
                    partial_view_idxs.setdefault(ptid, []).append(i)
                    partial_meta[ptid] = (p_rseq, prows)
                    touched_group = True
                    last_claimed_ptid = ptid
                else:
                    remaining.append(i)
                    last_claimed_ptid = None
        else:
            remaining = list(row_indexes)

        if not remaining:
            continue
        if all(_view_row_id(view, i) is None for i in remaining) and (
            touched_group
            or turn_item.id in vanished_by_tid
            or turn_item.id in partial_view_idxs
            or turn_item.id in partial_specs_by_tid
        ):
            continue
        if touched_group and turn_item.kind == 'preamble':
            # Split any non-partial rows still sitting in a clean-up preamble back to their stored turns.
            by_stored: dict[str, list[int]] = {}
            last_stored_t: str | None = None
            for i in remaining:
                rid = _view_row_id(view, i)
                if rid is None:
                    key_t = last_stored_t or turn_item.id
                else:
                    stored_t: str | None = None
                    for r in idx.get_all(normalized_index.row_key(native_id, rid)):
                        if r.get('t') is not None:
                            stored_t = r['t']
                            break
                    key_t = stored_t or turn_item.id
                    last_stored_t = key_t
                by_stored.setdefault(key_t, []).append(i)
            if any(k != 'preamble' for k in by_stored):
                for stid, sidxs in by_stored.items():
                    if stid == 'preamble' and all(_view_row_id(view, i) is None for i in sidxs):
                        continue
                    _claim_into_partial(stid, sidxs)
                continue
        if (turn_item.id in partial_view_idxs
                or turn_item.id in partial_specs_by_tid
                or turn_item.id in vanished_by_tid):
            _claim_into_partial(turn_item.id, remaining)
            continue
        surviving_groups.append((g_idx, turn_item, tuple(remaining)))

    stored_items: list[tuple[tuple[int, int], tuple[Any, ...]]] = [
        (v_key, ('vanished', vtid, vrows))
        for vtid, (v_key, vrows) in vanished_by_tid.items()
    ]
    for ptid, idxs in partial_view_idxs.items():
        p_key, prows = partial_meta[ptid]
        v_key = _group_min_order_key(idx, native_id, view, tuple(idxs))
        if prows and v_key is not None:
            first_key = min(p_key, v_key)
        elif not prows and v_key is not None:
            first_key = v_key
        else:
            first_key = p_key
        stored_items.append((first_key, ('partial', ptid, prows, tuple(idxs))))
    stored_items.sort(key=lambda item: item[0])

    combined: list[tuple[Any, ...]] = []
    combined_keys: list[tuple[int, int] | None] = []
    s_idx = 0
    for g_idx, turn_item, row_indexes in surviving_groups:
        g_key = _group_min_order_key(idx, native_id, view, row_indexes)
        if g_key is not None:
            while s_idx < len(stored_items) and stored_items[s_idx][0] < g_key:
                combined.append(stored_items[s_idx][1])
                combined_keys.append(stored_items[s_idx][0])
                s_idx += 1
        combined.append(('view', turn_item, row_indexes, g_idx))
        combined_keys.append(g_key)
    while s_idx < len(stored_items):
        combined.append(stored_items[s_idx][1])
        combined_keys.append(stored_items[s_idx][0])
        s_idx += 1
    return combined, combined_keys


def _combined_item_matches_turn_id(item: tuple[Any, ...], target_tid: str, *, public_turn_id=None) -> bool:
    if item[0] in ('vanished', 'partial'):
        return item[1] == target_tid or (public_turn_id is not None and public_turn_id(item[1]) == target_tid)
    return item[1].id == target_tid


def _combined_turn_cursor(loaded, combined, pos, edge, *, public_turn_id=None):
    item = combined[pos]
    if item[0] == 'view':
        return transcripts._turn_cursor(loaded, item[1], item[2], edge)
    overlap = None
    if edge == 'after':
        end = max((loaded.history_places[i] for i in item[3]), default=-1) if item[0] == 'partial' else -1
        last = end
        for earlier in range(pos):
            loaded.snapshot.reader._check_deadline()
            prior = combined[earlier]
            indexes = prior[2] if prior[0] == 'view' else prior[3] if prior[0] == 'partial' else ()
            if indexes:
                last = max(last, max(loaded.history_places[i] for i in indexes))
        if last > end:
            overlap = transcripts._overlap_position(loaded, loaded.view.history[last])
    return _pack_norm_cursor(
        loaded.snapshot.universe_id, loaded.session.agent_id, loaded.generation,
        turn_id=public_turn_id(item[1]) if public_turn_id is not None else item[1],
        edge=edge, overlap=overlap,
    )


def _resolve_combined_boundary(
    loaded,
    groups,
    combined: list[tuple[Any, ...]],
    combined_keys: list[tuple[int, int] | None],
    cursor: str | None,
    *,
    before: bool,
    idx: normalized_index.HashIndex,
    native_id: str,
    rewinds: list[dict[str, Any]],
    history_row_ids: set[str],
    all_view_row_ids: set[str],
    has_rotate: bool = True,
    conv_id: str | None = None,
    is_converted: bool = False,
    public_turn_id=None,
) -> int:
    """Resolve `after` / `before` against a combined vanished + partial + view turn list."""
    if cursor is None:
        return len(combined) if before else 0
    if isinstance(cursor, str):
        _reject_legacy_cursor_if_v1(
            cursor, loaded.snapshot.universe_id, loaded.session.agent_id, loaded.generation,
            explicit_generation=loaded.explicit, replaced_resume=transcripts._cursor(loaded),
        )
    no_ref_fallback = loaded.view.source.refs_reused or loaded.view.source.position_tips

    def _boundary_for_key(cursor_key: tuple[int, int], *, side_after: bool) -> int:
        return max(
            (pos + 1 for pos, item_key in enumerate(combined_keys)
             if item_key is not None and (
                 item_key < cursor_key or (item_key == cursor_key and side_after)
             )),
            default=0,
        )

    def _resume_before_key(cursor_key: tuple[int, int]) -> str:
        prev_pos = max(
            (pos for pos, item_key in enumerate(combined_keys)
             if item_key is not None and item_key < cursor_key),
            default=None,
        )
        if prev_pos is None:
            return transcripts._cursor(loaded)
        return _combined_turn_cursor(loaded, combined, prev_pos, 'after')

    def _resume_from_view_row(index: int | None) -> str | None:
        place = loaded.history_places.get(index)
        if place is None:
            return None
        for pos, item in enumerate(combined):
            indexes = item[2] if item[0] == 'view' else item[3] if item[0] == 'partial' else ()
            if any(loaded.history_places[i] >= place for i in indexes):
                return _combined_turn_cursor(loaded, combined, pos, 'before', public_turn_id=public_turn_id)
        return None

    def _resume_from_stored_opening(turn_id: str) -> str | None:
        # Clean-up can remove the opening from the native file too. In session order,
        # a turn with a row at or beyond the old opening must be read again.
        if no_ref_fallback or not combined:
            return None
        reader = loaded.snapshot.reader
        reader._check_deadline()
        open_row, opening, _, _, written_order = _fallback_row_lookup(idx, native_id, turn_id)
        if opening is None or written_order is not None:
            return None
        opening_key = (_row_order_key(idx, native_id, open_row) if open_row else None) or (1, opening)

        def _needs_replay(ref: str | None) -> bool:
            reader._check_deadline()
            if ref is None:
                return True
            row, row_seq, seq, _, written_order = _fallback_row_lookup(idx, native_id, ref)
            if row_seq is None or written_order is not None:
                return True
            row_okey = (_row_order_key(idx, native_id, row) if row else None) or (1, row_seq)
            if row_okey >= opening_key:
                return True
            row_so = _row_session_ord(idx, native_id, row) if row else None
            # A row whose history membership changed may have been absent when the cursor was minted.
            for rewind in rewinds:
                reader._check_deadline()
                if (_is_row_abandoned(row or '', row_seq, seq, False, [rewind], session_ord=row_so)
                        or not _is_row_abandoned(row or '', row_seq, seq, True, [rewind], session_ord=row_so)):
                    return True
            return False

        for pos, item in enumerate(combined):
            reader._check_deadline()
            indexes = item[2] if item[0] == 'view' else item[3] if item[0] == 'partial' else ()
            stored_rows = item[2] if item[0] != 'view' else ()
            if (any(_needs_replay(row) for row in stored_rows)
                    or any(_needs_replay(_view_row_id(loaded.view, i)) for i in indexes)):
                return _combined_turn_cursor(loaded, combined, pos, 'before', public_turn_id=public_turn_id)
        return _combined_turn_cursor(loaded, combined, len(combined) - 1, 'after', public_turn_id=public_turn_id)

    def _resume_in_combined(resume: str | None, saved: dict) -> str | None:
        turn_id = saved['t']
        last = transcripts._overlap_row(loaded, saved)
        # If the page gave a later row that is gone, the opening alone cannot
        # rule out a shortened earlier turn.
        opening_proves_resume = 'l' not in saved or last in loaded.analysis.history_set
        recovered = transcripts._turn_anchor(resume)
        if recovered is None:
            return _resume_from_stored_opening(turn_id) if opening_proves_resume else None
        index = loaded.positions.get(recovered['p'])
        if recovered['e'] == 'after':
            for pos, item in enumerate(combined):
                if item[0] == 'partial' and index in item[3]:
                    return _combined_turn_cursor(loaded, combined, pos, 'after', public_turn_id=public_turn_id)
            return resume
        return (_resume_from_view_row(index)
                or (_resume_from_stored_opening(turn_id) if opening_proves_resume else None))

    def _is_stored_row_rewound(nrow: str | None, row_seq: int, seq: int | None, wo: int | None) -> bool:
        row_so = _row_session_ord(idx, native_id, nrow) if nrow else None
        if _is_row_abandoned(nrow or '', row_seq, seq, False, rewinds, written_ord=wo, session_ord=row_so):
            return True
        if nrow is not None and _row_in_view_set(idx, native_id, nrow, all_view_row_ids, has_rotate=has_rotate):
            if not _row_in_view_set(idx, native_id, nrow, history_row_ids, has_rotate=has_rotate):
                return True
        return False

    def _stored_overlap_retained(saved: dict) -> bool:
        if 'l' not in saved:
            return False
        overlap = (
            loaded.positions.get(saved['l'][0])
            if loaded.view.source.position_tips
            else transcripts._overlap_row(loaded, saved)
        )
        if overlap is not None:
            return False
        ref = None if no_ref_fallback else transcripts._overlap_ref(saved)
        if ref is not None:
            row, row_seq, seq, _, wo = _fallback_row_lookup(idx, native_id, ref)
            if row is not None and row_seq is not None:
                if _is_stored_row_rewound(row, row_seq, seq, wo):
                    raise transcripts.Changed('diverged', None, loaded.generation)
                return True
        raise transcripts.Changed('rewritten', None, loaded.generation)

    if isinstance(cursor, str) and cursor.startswith(NORM_CURSOR_PREFIX):
        start_cursor = _pack_norm_cursor(
            loaded.snapshot.universe_id, loaded.session.agent_id,
            loaded.generation, turn_id=None, edge='start')
        payload = _unpack_norm_cursor(
            cursor, loaded.snapshot.universe_id, loaded.session.agent_id, loaded.generation,
            explicit_generation=loaded.explicit, start_cursor=start_cursor,
        )
        if conv_id is not None and ('cv' in payload or 'c' in payload):
            _check_converted_cursor(payload, conv_id=conv_id, is_converted=is_converted, generation=loaded.generation)
        target_tid = payload.get('t')
        if payload.get('e') == 'start' or target_tid is None:
            return len(combined) if before else 0
        if not before and 'l' in payload and not _stored_overlap_retained(payload):
            last = transcripts._overlap_row(loaded, payload)
            if last not in loaded.analysis.history_set:
                resume = transcripts._lost_turn_resume(loaded, target_tid, None, last)
                raise transcripts.Changed('diverged', _resume_in_combined(resume, payload), loaded.generation)
        for pos, item in enumerate(combined):
            if _combined_item_matches_turn_id(item, target_tid, public_turn_id=public_turn_id):
                edge = payload.get('e')
                if edge in ('before', 'after'):
                    return pos + (1 if edge == 'after' else 0)
                return pos if before else pos + 1
        resume = (
            _pack_norm_cursor(loaded.snapshot.universe_id, loaded.session.agent_id,
                              loaded.generation, turn_id=None, edge='after')
            if combined else transcripts._cursor(loaded)
        )
        raise transcripts.Changed('diverged', resume=resume, generation=loaded.generation)
    if isinstance(cursor, str) and not cursor.startswith(transcripts.CURSOR_PREFIX):
        for pos, item in enumerate(combined):
            if _combined_item_matches_turn_id(item, cursor, public_turn_id=public_turn_id):
                return pos if before else pos + 1
        if cursor not in loaded.refs and not loaded.view.source.refs_reused:
            nrow, rseq, seq, _tid, wo = _fallback_row_lookup(idx, native_id, cursor)
            if nrow is not None and rseq is not None:
                ckey = _row_order_key(idx, native_id, nrow) or (1, rseq)
                if _is_stored_row_rewound(nrow, rseq, seq, wo):
                    raise transcripts.Changed('diverged', _resume_before_key(ckey), loaded.generation)
                return _boundary_for_key(ckey, side_after=True)
        # Fall through to native row-ref / canonical error resolution.

    saved = transcripts._turn_anchor(cursor)
    if saved is not None and isinstance(saved.get('p'), str) and (
            saved['p'].startswith(_NORM_POS_PREFIX) or saved['p'].startswith(_CONVERTED_NORM_POS_PREFIX)):
        # Validate identically to transcripts._resolve, then place by session order (retaining stable row_seq in cursor).
        if (set(saved) - {'u', 'a', 'g', 'p', 'r', 'h', 't', 'e', 's', 'b', 'l', 'cv', 'c'}
                or not {'u', 'a', 'g', 'p', 'r', 'h'} <= saved.keys()
                or not isinstance(saved['g'], str) or type(saved['h']) is not bool
                or saved.get('s') not in ('before', 'after')
                or saved.get('b') not in (None, 'start', 'end', 'context')
                or (saved['r'] is not None and not isinstance(saved['r'], str))):
            raise ValueError('Invalid transcript cursor')
        if saved['u'] != loaded.snapshot.universe_id or saved['a'] != loaded.session.agent_id:
            raise ValueError('This cursor belongs to another agent')
        if saved['g'] != loaded.generation:
            if loaded.explicit:
                raise ValueError('This cursor belongs to another generation')
            raise transcripts.Changed('replaced', transcripts._cursor(loaded), loaded.generation)
        if conv_id is not None and ('cv' in saved or 'c' in saved or saved['p'].startswith(_CONVERTED_NORM_POS_PREFIX)):
            _check_converted_cursor(saved, conv_id=conv_id, is_converted=is_converted, generation=loaded.generation)
        row_seq = _parse_norm_pos(saved['p'])
        ref = saved.get('r')
        nrow, seq, wo = None, None, None
        if ref is not None and not no_ref_fallback:
            nrow, _stored_rseq, seq, _tid, wo = _fallback_row_lookup(idx, native_id, ref)
        ckey = (_row_order_key(idx, native_id, nrow) if nrow is not None else None) or (1, row_seq)
        if _is_stored_row_rewound(nrow, row_seq, seq, wo):
            raise transcripts.Changed('diverged', _resume_before_key(ckey), loaded.generation)
        return _boundary_for_key(ckey, side_after=(saved.get('s') != 'before'))

    forward_turn = not before and saved is not None and 't' in saved
    try:
        index = transcripts._resolve(loaded, cursor, history=True, forward_turn=forward_turn)
    except transcripts.Changed as exc:
        if forward_turn and exc.reason == 'diverged':
            resume = _resume_in_combined(exc.resume, saved)
            raise transcripts.Changed('diverged', resume, loaded.generation) from None
        if forward_turn and exc.reason == 'rewritten' and exc.resume is None:
            if _stored_overlap_retained(saved) and saved['p'] in loaded.positions:
                raise transcripts.Changed('diverged', None, loaded.generation) from None
        if (exc.reason == 'rewritten' and exc.resume is None
                and saved is not None and saved.get('r') is not None
                and not no_ref_fallback and 'hp' not in saved):
            nrow, rseq, seq, _tid, wo = _fallback_row_lookup(idx, native_id, saved['r'])
            if nrow is not None and rseq is not None:
                if _is_stored_row_rewound(nrow, rseq, seq, wo):
                    if forward_turn:
                        last = transcripts._overlap_row(loaded, saved)
                        resume = transcripts._lost_turn_resume(loaded, saved['t'], None, last)
                        resume = _resume_in_combined(resume, saved)
                    else:
                        ckey = _row_order_key(idx, native_id, nrow) or (1, rseq)
                        resume = _resume_before_key(ckey)
                    raise transcripts.Changed('diverged', resume, loaded.generation) from None
                if (isinstance(saved.get('t'), str)
                        and saved.get('e') in ('before', 'after')
                        and any(_combined_item_matches_turn_id(it, saved['t'], public_turn_id=public_turn_id) for it in combined)):
                    resume = _pack_norm_cursor(
                        loaded.snapshot.universe_id, loaded.session.agent_id,
                        loaded.generation, turn_id=saved['t'], edge=saved['e'], overlap=saved.get('l'),
                    )
                else:
                    resume = transcripts._pack(transcripts.CURSOR_PREFIX, {
                        'u': loaded.snapshot.universe_id,
                        'a': loaded.session.agent_id,
                        'g': loaded.generation,
                        'p': f'{_NORM_POS_PREFIX}{rseq}:0',
                        'r': saved['r'],
                        'h': True,
                        's': saved.get('s') or 'after',
                        'b': None,
                    })
                raise transcripts.Changed('rewritten', resume, loaded.generation) from None
        raise

    # Map every surviving view row index (across BOTH intact 'view' items and reconstructed 'partial' items)
    # to its exact position in `combined`. A partial turn's first surviving view row opens the turn iff no
    # vanished stored row of that turn precedes it in session order.
    row_to_pos: dict[int, int] = {}
    first_row_by_pos: dict[int, int] = {}
    for pos, item in enumerate(combined):
        if item[0] == 'view':
            row_idxs = item[2]
            has_earlier_vanished = False
        elif item[0] == 'partial':
            row_idxs = item[3]
            v_key = _group_min_order_key(idx, native_id, loaded.view, row_idxs) if row_idxs else None
            has_earlier_vanished = bool(item[2]) and (
                v_key is None
                or any((rk := _row_order_key(idx, native_id, r)) is not None and rk < v_key for r in item[2])
            )
        else:
            continue
        if row_idxs:
            if not has_earlier_vanished:
                first_row_by_pos[pos] = row_idxs[0]
            for i in row_idxs:
                row_to_pos[i] = pos

    if saved is not None and 't' in saved:
        tid, edge = saved['t'], saved['e']
        combined_pos = next(
            (pos for pos, item in enumerate(combined)
             if _combined_item_matches_turn_id(item, tid, public_turn_id=public_turn_id)),
            None,
        )
        group_ids = {item.id: n for n, (item, _) in enumerate(groups)}
        if not before and not _stored_overlap_retained(saved):
            change = transcripts._forward_turn_change(
                loaded, saved, index, turn_survives=combined_pos is not None or tid in group_ids)
            if change is not None:
                resume = _resume_in_combined(change.resume, saved) if change.reason == 'diverged' else None
                raise transcripts.Changed(change.reason, resume, loaded.generation)
        elif not before and combined_pos is None and tid not in group_ids:
            raise transcripts.Changed('diverged', None, loaded.generation)
        if combined_pos is not None:
            return combined_pos + (1 if edge == 'after' else 0)
        if tid not in group_ids:
            resume = transcripts._cursor(loaded, index, history=True) if index in row_to_pos else None
            raise transcripts.Changed('diverged', resume, loaded.generation)
        if index is not None and index in row_to_pos:
            return row_to_pos[index] + (1 if edge == 'after' else 0)
        view_boundary = group_ids[tid] + (1 if edge == 'after' else 0)
        view_entries = [(item[3], pos) for pos, item in enumerate(combined) if item[0] == 'view']
        if not view_entries:
            return len(combined) if edge == 'after' else 0
        if edge == 'before':
            return next((pos for g_idx, pos in view_entries if g_idx >= view_boundary), len(combined))
        prev_pos = [pos for g_idx, pos in view_entries if g_idx < view_boundary]
        if prev_pos:
            return prev_pos[-1] + 1
        return next((pos for g_idx, pos in view_entries if g_idx >= view_boundary), len(combined))

    if saved and saved.get('b') == 'end':
        if index is None:
            return next(
                (pos for pos, item in enumerate(combined) if item[0] != 'vanished'),
                len(combined),
            )
        hist_places = {row: place for place, row in enumerate(loaded.view.history)}
        end_place = hist_places.get(index)
        if end_place is None:
            return len(combined)
        reached = [pos for row_i, pos in row_to_pos.items() if hist_places.get(row_i, -1) <= end_place]
        if reached:
            return max(reached) + 1
        return next(
            (pos for pos, item in enumerate(combined) if item[0] != 'vanished'),
            len(combined),
        )

    if index is None:
        return 0

    # Place a raw row cursor by counting turns whose opener precedes `index` (or equals `index` on side='after').
    # Turns whose opener is a surviving view row (pos in first_row_by_pos) compare exact history_places directly,
    # keeping idless openers/mid-turn rows and overlapping turns aligned with transcripts._turn_boundary.
    # Vanished turns and partial turns whose opener vanished compare session-order keys (or surviving-row order
    # when the cursor points at a leading idless row with cursor_key None).
    side_after = not saved or saved.get('s') == 'after'
    cur_place = loaded.history_places.get(index)
    cursor_key = _view_row_order_key(idx, native_id, loaded, index)
    if cur_place is not None:
        nxt_pos: int | None = None
        if cursor_key is None and row_to_pos:
            for row_i in loaded.view.history[cur_place + 1:]:
                if row_i in row_to_pos:
                    nxt_pos = row_to_pos[row_i]
                    break
        boundary = 0
        for pos, item_key in enumerate(combined_keys):
            open_idx = first_row_by_pos.get(pos)
            if open_idx is not None:
                open_place = loaded.history_places.get(open_idx)
                if open_place is not None:
                    if open_place < cur_place or (open_place == cur_place and side_after):
                        boundary = pos + 1
                    continue
            if cursor_key is not None:
                if item_key is not None and (item_key < cursor_key or (item_key == cursor_key and side_after)):
                    boundary = pos + 1
            elif index in row_to_pos:
                if pos <= row_to_pos[index]:
                    boundary = pos + 1
            elif nxt_pos is not None:
                if pos < nxt_pos or (pos == nxt_pos and nxt_pos not in first_row_by_pos):
                    boundary = pos + 1
            else:
                boundary = pos + 1
        return boundary

    if cursor_key is not None:
        return _boundary_for_key(cursor_key, side_after=side_after)

    if index in row_to_pos:
        pos = row_to_pos[index]
        if not side_after and first_row_by_pos.get(pos) == index:
            return pos
        return pos + 1

    # Fallback if a native row index isn't mapped directly.
    view_boundary = transcripts._turn_boundary(loaded, groups, cursor, before=before)
    view_entries = [(item[3], pos) for pos, item in enumerate(combined) if item[0] == 'view']
    if not view_entries:
        return len(combined) if view_boundary > 0 else 0
    if before:
        return next((pos for g_idx, pos in view_entries if g_idx >= view_boundary), len(combined))
    if view_boundary == 0:
        return 0
    prev_pos = [pos for g_idx, pos in view_entries if g_idx < view_boundary]
    if prev_pos:
        return prev_pos[-1] + 1
    return next((pos for g_idx, pos in view_entries if g_idx >= view_boundary), len(combined))


def _read_view_backed(
    loaded,
    conv_id: str,
    *,
    after: str | None,
    before: str | None,
    limit: int,
    max_bytes: int,
    tip: str | None,
    include_media: bool,
):
    snapshot = loaded.snapshot
    session = loaded.session
    native_id = session.native_id
    adapter = snapshot.adapter
    harness = getattr(adapter, 'family', None) or getattr(adapter, 'name', session.harness)

    groups = transcripts._groups(loaded)
    cursor_arg = before if before is not None else after
    is_norm_cursor = _is_stored_cursor(cursor_arg)

    history_row_seq = [
        rid for i in loaded.view.history
        if (rid := _view_row_id(loaded.view, i)) is not None
    ]
    all_view_row_seq = [
        rid for i in range(len(loaded.view.rows))
        if (rid := _view_row_id(loaded.view, i)) is not None
    ]
    history_row_ids = set(history_row_seq)
    all_view_row_ids = set(all_view_row_seq)

    # Close the race between sync and view: every selected non-None view row and the view's
    # newest row must be known to the store before serving the page.
    for attempt in range(2):
        with _store_lock(snapshot.directory, create=False, reader=snapshot.reader) as store_fd:
            if store_fd is None:
                raise transcripts.Unavailable('No stored normalized transcript is available')
            with _conv_handle(store_fd, conv_id, create=False) as conv_fd:
                if conv_fd is None:
                    raise transcripts.Unavailable('Stored normalized conversation folder is missing', state='error')
                position = _load_position(conv_fd, conv_id, reader=snapshot.reader)
                sess_pos = _session_entry(position, harness, native_id) or _new_session_meta(harness, native_id)
                rewinds = _session_rewinds(position, native_id, conv_fd=conv_fd, reader=snapshot.reader)

                with normalized_index.open_index(
                        conv_fd, position['log_gen'], position['log_offset'],
                        writable=False, reader=snapshot.reader) as idx:
                    written_fallbacks = _written_source_fallbacks(
                        position, sess_pos, native_id, conv_fd=conv_fd, idx=idx, reader=snapshot.reader)
                    has_rotate = bool(idx.get_all(normalized_index.rotate_alias_key(native_id)))
                    row_state = _SessionRowState(
                        idx, position, sess_pos, native_id, rewinds,
                        has_rotate=has_rotate, written_fallbacks=written_fallbacks,
                        history_row_ids=history_row_ids, all_view_row_ids=all_view_row_ids,
                    )
                    _is_cause_active = row_state.is_cause_active

                    vanished_specs, partial_by_view_row = _find_vanished_turn_specs_cached(
                        conv_fd, position, conv_id, harness,
                        idx, sess_pos, native_id,
                        all_view_row_seq, history_row_seq, all_view_row_ids, history_row_ids,
                        rewinds, _is_cause_active, has_rotate=has_rotate,
                        view_has_idless_preamble=False, reader=snapshot.reader,
                    )
                    turn_aliases = sess_pos.get('turn_aliases') or {}
                    scoped_pre = turn_aliases.get('preamble')
                    orig_preamble_in_combined = bool(
                        scoped_pre
                        and (
                            any(vtid == 'preamble' for _, vtid, _ in vanished_specs)
                            or any(ptid == 'preamble' for ptid, _, _ in partial_by_view_row.values())
                        )
                    )
                    orig_preamble_in_view = False
                    if turn_aliases:
                        eff_groups = []
                        for turn_item, row_indexes in groups:
                            aliased_tid = turn_aliases.get(turn_item.id)
                            if aliased_tid:
                                stored_tids = {
                                    r.get('t')
                                    for i in row_indexes
                                    if (rid := _view_row_id(loaded.view, i)) is not None
                                    for r in idx.get_all(normalized_index.row_key(native_id, rid))
                                    if r.get('t') is not None
                                }
                                if turn_item.id == 'preamble' and 'preamble' in stored_tids:
                                    orig_preamble_in_view = True
                                if (aliased_tid in stored_tids and turn_item.id not in stored_tids
                                        and not (turn_item.id == 'preamble' and not orig_preamble_in_combined)):
                                    turn_item = replace(turn_item, id=aliased_tid)
                            eff_groups.append((turn_item, row_indexes))
                    else:
                        eff_groups = groups
                    public_scoped_pre = bool(
                        scoped_pre and not orig_preamble_in_combined and not orig_preamble_in_view
                    )
                    _pub_tid = (
                        (lambda tid, _sp=scoped_pre: 'preamble' if tid == _sp else tid)
                        if public_scoped_pre else None
                    )
                    # Suppress a rowless vanished 'preamble' only when the view's opening 'preamble' group
                    # survives _build_combined_view_turns (untouched by partial_by_view_row, or retaining a
                    # named row not owned by a non-preamble stored turn); anonymous-only remainders on a
                    # touched group ([mode, cp1] or [cp1, mode]) are discarded there, so the stored preamble returns.
                    if (eff_groups and eff_groups[0][0].id == 'preamble'
                            and any(vtid == 'preamble' and not vrows for _, vtid, vrows in vanished_specs)):
                        touched = False
                        rem_named: list[str] = []
                        for i in eff_groups[0][1]:
                            rid = _view_row_id(loaded.view, i)
                            if rid is None:
                                continue
                            if rid in partial_by_view_row:
                                touched = True
                            else:
                                rem_named.append(rid)
                        if not touched or any(
                            not any(
                                r.get('t') not in (None, 'preamble')
                                for r in idx.get_all(normalized_index.row_key(native_id, rid))
                            )
                            for rid in rem_named
                        ):
                            vanished_specs = [
                                spec for spec in vanished_specs
                                if not (spec[1] == 'preamble' and not spec[2])
                            ]
                    use_combined = bool(vanished_specs or partial_by_view_row or is_norm_cursor)
                    if not use_combined:
                        try:
                            boundary = transcripts._turn_boundary(
                                loaded, eff_groups, cursor_arg, before=before is not None)
                        except transcripts.Changed as error:
                            saved = transcripts._turn_anchor(cursor_arg)
                            if (before is not None or not saved or 't' not in saved
                                    or error.resume is not None or error.reason not in ('diverged', 'rewritten')):
                                raise
                            # A cleaned-up cursor may need the store even if every current turn is in the file.
                            use_combined = True
                    if use_combined:
                        combined, combined_rseqs = _build_combined_view_turns(
                            idx, native_id, eff_groups, loaded.view, vanished_specs, partial_by_view_row)
                        boundary = _resolve_combined_boundary(
                            loaded, eff_groups, combined, combined_rseqs, cursor_arg,
                            before=before is not None,
                            idx=idx, native_id=native_id, rewinds=rewinds,
                            history_row_ids=history_row_ids, all_view_row_ids=all_view_row_ids,
                            has_rotate=has_rotate,
                            conv_id=conv_id, is_converted=bool(sess_pos.get('converted_from_v1')),
                            public_turn_id=_pub_tid,
                        )
                        window = (
                            combined[max(0, boundary - limit):boundary] if before is not None
                            else combined[boundary:boundary + limit]
                        )
                        total_count = len(combined)
                    else:
                        combined = None
                        slice_groups = (
                            eff_groups[max(0, boundary - limit):boundary] if before is not None
                            else eff_groups[boundary:boundary + limit]
                        )
                        window = [('view', g[0], g[1]) for g in slice_groups]
                        total_count = len(eff_groups)

                    missing = _find_missing_selected_rows(idx, native_id, loaded.view, window)
                    if not missing:
                        return _assemble_view_page(
                            loaded, conv_fd, position, sess_pos, rewinds, row_state, idx,
                            has_rotate=has_rotate,
                            total_count=total_count, boundary=boundary, window=window,
                            combined=combined,
                            history_row_ids=history_row_ids, all_view_row_ids=all_view_row_ids,
                            vanished_present=bool(vanished_specs or partial_by_view_row),
                            after=after, before=before, max_bytes=max_bytes,
                            include_media=include_media,
                            public_scoped_pre=public_scoped_pre,
                            tip_active=tip is not None,
                        )
        if attempt == 0:
            sync_session(
                snapshot.root, snapshot.directory, adapter, session,
                generation=loaded.generation, view=loaded.view, reader=snapshot.reader, blocking=True,
            )
            continue
        raise transcripts.Retry(
            'Newly stored transcript rows are not normalized yet; retry shortly')


def _ensure_source_harness(
    meta: dict[str, Any],
    entries: Sequence[_LoadedEntry],
    position: Mapping[str, Any],
    native_id: str,
    default_harness: str,
    idx: normalized_index.HashIndex | None = None,
    log_fd: int = -1,
) -> dict[str, Any]:
    """Always populate source_harness (and source_format when turn metadata is absent) from the owning session."""
    if meta.get('source_harness') is not None:
        return meta
    owner = entries[0].native_id if entries else native_id
    owner_sess = next((e for e in (position.get('sessions') or {}).values() if e.get('native_id') == owner), None)
    out = {**meta, 'source_harness': (owner_sess.get('harness') if owner_sess else None) or default_harness}
    if not (meta.keys() - {'source'}) and idx is not None and log_fd >= 0 and owner_sess is not None:
        for o in range(min(owner_sess.get('turn_count', 0), 8)):
            to = idx.get_all(normalized_index.turn_ord_key(owner, o))
            tms = idx.get_all(normalized_index.turn_meta_key(owner, to[-1]['t'])) if to else ()
            fmt = next((normalized_index.read_log_record_at(
                log_fd, r['o'], r['l'], committed_offset=position['log_offset'], index=idx).get('source_format')
                for r in tms), None)
            if fmt is not None:
                out['source_format'] = fmt
                break
    return out


def _assemble_view_page(
    loaded,
    conv_fd: int,
    position: Mapping[str, Any],
    sess_pos: Mapping[str, Any],
    rewinds: list[dict[str, Any]],
    row_state: _SessionRowState,
    idx: normalized_index.HashIndex,
    *,
    has_rotate: bool = False,
    total_count: int,
    boundary: int,
    window: list[tuple[Any, ...]],
    combined: list[tuple[Any, ...]] | None,
    history_row_ids: set[str],
    all_view_row_ids: set[str],
    vanished_present: bool = False,
    after: str | None,
    before: str | None,
    max_bytes: int,
    include_media: bool,
    public_scoped_pre: bool = False,
    tip_active: bool = False,
):
    from .. import normalized_transcript as nt
    from .normalization import NormalizedTranscriptPage

    snapshot = loaded.snapshot
    session = loaded.session
    native_id = session.native_id
    scoped_pre = (sess_pos.get('turn_aliases') or {}).get('preamble')

    def _pub_tid(tid: str) -> str:
        return 'preamble' if public_scoped_pre and scoped_pre is not None and tid == scoped_pre else tid
    is_cause_active = row_state.is_cause_active
    _is_row_active = row_state.is_row_active
    _is_row_stored_anywhere = row_state.is_row_stored_anywhere

    log_fd = _open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY) if position['log_offset'] > 0 else -1
    try:
        vanished_ctx_boundary: int | None = None
        vanished_written_ord: int | None = None
        vanished_covered_refs: set[str] = set()
        if vanished_present and sess_pos.get('compactions'):
            for comp in sess_pos.get('compactions') or ():
                comp_rseq = comp.get('row_seq', 0)
                comp_row = comp.get('native_row', '')
                if not is_cause_active(comp_row or None, comp_rseq):
                    continue
                if 'covers' in comp:
                    covers = comp.get('covers') or ()
                elif comp.get('has_covers') and 'log_o' in comp and 'log_l' in comp and log_fd >= 0:
                    comp_rec = normalized_index.read_log_record_at(
                        log_fd, comp['log_o'], comp['log_l'],
                        committed_offset=position['log_offset'], index=idx,
                    )
                    covers = ((comp_rec.get('entry') or {}).get('body') or {}).get('covers') or ()
                else:
                    covers = ()
                comp_wo = comp.get('written_ord')
                vanished_written_ord = max(vanished_written_ord or 0, comp_wo if comp_wo is not None else sys.maxsize)
                if comp_wo is not None:
                    continue
                if not covers:
                    if vanished_ctx_boundary is None or comp_rseq > vanished_ctx_boundary:
                        vanished_ctx_boundary = comp_rseq
                else:
                    vanished_covered_refs.update(c for c in covers if isinstance(c, str))

        view_ctx_rseq: int | None = None
        view_ctx_wo: int | None = None
        view_ctx_all_out = False
        if vanished_present and loaded.view.context_from > 0:
            if loaded.view.context_from >= len(loaded.view.history):
                view_ctx_all_out = True
            else:
                ctx_rid = _view_row_id(loaded.view, loaded.view.history[loaded.view.context_from])
                if ctx_rid is not None:
                    _, view_ctx_rseq, _, _, view_ctx_wo = _fallback_row_lookup(idx, native_id, ctx_rid)
                if view_ctx_rseq is None and view_ctx_wo is None:
                    view_ctx_all_out = True

        def _vanished_entry_in_context(le: _LoadedEntry) -> bool:
            if view_ctx_all_out:
                return False
            if view_ctx_wo is not None:
                if le.written_ord is not None and le.written_ord < view_ctx_wo:
                    return False
            elif view_ctx_rseq is not None:
                if le.written_ord is not None or le.row_seq < view_ctx_rseq:
                    return False
            if vanished_written_ord is not None and le.written_ord is not None:
                return le.written_ord >= vanished_written_ord
            if vanished_ctx_boundary is not None and le.row_seq < vanished_ctx_boundary:
                return False
            if vanished_covered_refs:
                eref = le.data.get('ref')
                if (isinstance(eref, str) and eref in vanished_covered_refs) or le.native_row in vanished_covered_refs:
                    return False
            return True

        # Lazy history position map: only built when a page actually pulls a cross-turn result or has multi-cause updates.
        view_hist_info: dict[str, tuple[int, int]] | None = None

        def _get_view_hist_info() -> dict[str, tuple[int, int]]:
            nonlocal view_hist_info
            if view_hist_info is None:
                view_hist_info = {}
                for h_pos, row_i in enumerate(loaded.view.history):
                    rid = _view_row_id(loaded.view, row_i)
                    if rid is not None:
                        view_hist_info[rid] = (h_pos, row_i)
            return view_hist_info

        def _view_cause_order(cb_row: str) -> tuple[int, int, int]:
            if cb_row in history_row_ids:
                info = _get_view_hist_info().get(cb_row)
                if info is not None:
                    return (1, 0, info[0])
            if has_rotate:
                for eq in _equivalent_row_ids(idx, native_id, cb_row):
                    if eq in history_row_ids:
                        info = _get_view_hist_info().get(eq)
                        if info is not None:
                            return (1, 0, info[0])
            bucket, val = _session_cause_order(idx, native_id, cb_row)
            return (0, bucket, val)

        def _res_in_view_history(row_id: str) -> bool:
            if row_id in history_row_ids:
                return True
            if has_rotate:
                return any(eq in history_row_ids for eq in _equivalent_row_ids(idx, native_id, row_id))
            return False

        # Hydrate only the selected page turns (O(page)) within max_bytes.
        iterate_indices = list(reversed(range(len(window)))) if before is not None else list(range(len(window)))
        chosen_positions: list[int] = []
        hydrated_by_pos: dict[int, Any] = {}
        used_bytes = 0
        context_set = loaded.analysis.context

        def _make_row_meta_for(fallback_tid: str, pulled_flag: list[bool]):
            def _row_meta(re_item: _LoadedEntry) -> tuple[str | None, bool | None]:
                pulled_flag[0] = True
                rrow = re_item.native_row
                if _res_in_view_history(rrow):
                    hmap = _get_view_hist_info()
                    info = hmap.get(rrow)
                    if info is None and has_rotate:
                        for eq in _equivalent_row_ids(idx, native_id, rrow):
                            info = hmap.get(eq)
                            if info is not None:
                                break
                    if info is not None:
                        _, row_i = info
                        return transcripts._cursor(loaded, row_i, history=True), row_i in context_set
                return (
                    _fallback_entry_cursor(
                        snapshot.universe_id, session.agent_id, loaded.generation, re_item, fallback_tid),
                    _vanished_entry_in_context(re_item),
                )
            return _row_meta

        with _dir_handle('media', dir_fd=conv_fd, create=False) as media_fd:
            tip_kept_fn = (lambda kr, ki: _tip_kept_entry_data(idx, log_fd, native_id, kr, ki, is_cause_active, rewinds, None, _view_cause_order)) if tip_active and log_fd >= 0 else None
            for pos in iterate_indices:
                snapshot.reader.check()
                item = window[pos]
                if item[0] == 'view':
                    _, turn_item, row_indexes = item[:3]
                    raw_items: list[tuple[_LoadedEntry, str | None, bool | None]] = []
                    turn_row_ids: set[str] = set()
                    local_row_pos: dict[str, int] = {}
                    seen_seqs: set[int] = set()
                    meta_tid = other_tid = None  # the stored turn of the first row with entries; a later row can be stored under another turn
                    if log_fd >= 0:
                        for loc_idx, i in enumerate(row_indexes):
                            rid = _view_row_id(loaded.view, i)
                            if rid is None:
                                continue
                            turn_row_ids.add(rid)
                            local_row_pos.setdefault(rid, loc_idx)
                            row_cursor = transcripts._cursor(loaded, i, history=True)
                            row_in_ctx = i in context_set
                            loaded_rows, stored_tid, _ = _load_entries_for_row(
                                idx, log_fd, native_id, rid,
                                is_cause_active=is_cause_active, rewinds=rewinds,
                                include_abandoned=True, seen_seqs=seen_seqs,
                                cause_order=_view_cause_order,
                            )
                            if stored_tid and meta_tid is None:
                                if turn_item.kind == 'preamble':
                                    if scoped_pre is not None and stored_tid == scoped_pre:
                                        meta_tid = stored_tid
                                elif loaded_rows:
                                    # A fork can begin a turn at a row that joined an earlier turn where it was stored: its own ID first.
                                    meta_tid = stored_tid if loaded_rows[0].written_ord is not None else turn_item.id
                                    other_tid = turn_item.id if loaded_rows[0].written_ord is not None else stored_tid
                            for le in loaded_rows:
                                le.abandoned = False  # row is on loaded.view.history
                                raw_items.append((le, row_cursor, row_in_ctx))
                        pulled_flag = [False]

                        def _view_order_key(le: _LoadedEntry) -> tuple[Any, ...]:
                            if not pulled_flag[0]:
                                return (0, local_row_pos.get(le.native_row, 0), _entry_sort_key(le))
                            if le.written_ord is not None:
                                return (0, le.written_ord, _entry_sort_key(le))
                            hmap = _get_view_hist_info()
                            info = hmap.get(le.native_row)
                            if info is not None:
                                return (1, info[0], le.part_index, le.seq)
                            return (0, 0, _entry_sort_key(le))

                        finalized = _finalize_turn_entries(
                            raw_items,
                            turn_row_ids=turn_row_ids,
                            idx=idx,
                            log_fd=log_fd,
                            reading_nid=native_id,
                            is_row_active=_is_row_active,
                            is_cause_active=is_cause_active,
                            rewinds=rewinds,
                            cause_order=_view_cause_order,
                            has_rotate=has_rotate,
                            row_meta_for=_make_row_meta_for(turn_item.id, pulled_flag),
                            row_order_key=_view_order_key,
                            res_include_abandoned=_res_in_view_history,
                        )
                        turn_entries = [t[0] for t in finalized]
                        entry_cursors = [t[1] for t in finalized]
                        entry_in_ctx = [bool(t[2]) for t in finalized]
                        entry_rseqs = [le.row_seq for le in turn_entries]
                        meta_tid = meta_tid or turn_item.id
                        meta = _load_turn_meta(
                            idx, log_fd, native_id, meta_tid,
                            is_cause_active=is_cause_active, rewinds=rewinds,
                            active_entry_rseqs=entry_rseqs,
                        )
                        if not meta and other_tid not in (None, meta_tid):
                            meta = _load_turn_meta(
                                idx, log_fd, native_id, other_tid,
                                is_cause_active=is_cause_active, rewinds=rewinds,
                                active_entry_rseqs=entry_rseqs,
                            )
                    else:
                        turn_entries = []
                        entry_cursors = []
                        entry_in_ctx = []
                        meta = {}

                    if turn_item.kind == 'preamble':
                        meta = {'source': 'harness', **meta}
                    meta = _ensure_source_harness(meta, turn_entries, position, native_id, session.harness, idx, log_fd)

                    turn_obj, actual_bytes = _materialize_loaded_turn(
                        turn_item.id,
                        turn_entries,
                        meta,
                        media_fd,
                        include_media=include_media,
                        rewinds=rewinds,
                        entry_cursors=entry_cursors,
                        entry_in_context=entry_in_ctx,
                        default_kind=turn_item.kind,
                        default_source=turn_item.source,
                        default_at=turn_item.at,
                        default_in_context=turn_item.in_context,
                        view_history_row_ids=history_row_ids,
                        view_all_row_ids=all_view_row_ids,
                        is_row_active=_is_row_active,
                        is_row_stored_anywhere=_is_row_stored_anywhere,
                        tip_kept_fn=tip_kept_fn,
                        reader=snapshot.reader,
                    )
                elif item[0] == 'partial':
                    # Partially-vanished stored turn: combine vanished stored rows and surviving view
                    # rows in stored entry order so middle/tail cleanup preserves order and context.
                    _, ptid, prows, p_view_indexes = item
                    is_pre = ptid == 'preamble' or (scoped_pre is not None and ptid == scoped_pre)
                    pub_ptid = _pub_tid(ptid)
                    combined_entries: list[tuple[_LoadedEntry, str | None, bool | None]] = []
                    turn_row_ids = set(prows)
                    seen_seqs = set()
                    if log_fd >= 0:
                        for rname in prows:
                            loaded_rows, _, _ = _load_entries_for_row(
                                idx, log_fd, native_id, rname,
                                is_cause_active=is_cause_active, rewinds=rewinds,
                                include_abandoned=False, seen_seqs=seen_seqs,
                                cause_order=_view_cause_order,
                            )
                            for le in loaded_rows:
                                combined_entries.append((
                                    le,
                                    _fallback_entry_cursor(
                                        snapshot.universe_id, session.agent_id, loaded.generation, le, pub_ptid),
                                    _vanished_entry_in_context(le),
                                ))
                        for i in p_view_indexes:
                            rid = _view_row_id(loaded.view, i)
                            if rid is None:
                                continue
                            turn_row_ids.add(rid)
                            row_cursor = transcripts._cursor(loaded, i, history=True)
                            row_in_ctx = i in context_set
                            loaded_rows, _, _ = _load_entries_for_row(
                                idx, log_fd, native_id, rid,
                                is_cause_active=is_cause_active, rewinds=rewinds,
                                include_abandoned=True, seen_seqs=seen_seqs,
                                cause_order=_view_cause_order,
                            )
                            for le in loaded_rows:
                                le.abandoned = False
                                combined_entries.append((le, row_cursor, row_in_ctx))
                        pulled_flag = [False]
                        finalized = _finalize_turn_entries(
                            combined_entries,
                            turn_row_ids=turn_row_ids,
                            idx=idx,
                            log_fd=log_fd,
                            reading_nid=native_id,
                            is_row_active=_is_row_active,
                            is_cause_active=is_cause_active,
                            rewinds=rewinds,
                            cause_order=_view_cause_order,
                            has_rotate=has_rotate,
                            row_meta_for=_make_row_meta_for(pub_ptid, pulled_flag),
                            res_include_abandoned=_res_in_view_history,
                        )
                        turn_entries = [triple[0] for triple in finalized]
                        entry_cursors = [triple[1] for triple in finalized]
                        entry_in_ctx = [bool(triple[2]) for triple in finalized]
                        pmeta = _load_turn_meta(
                            idx, log_fd, native_id, ptid,
                            is_cause_active=is_cause_active, rewinds=rewinds,
                            active_entry_rseqs=[le.row_seq for le in turn_entries],
                        )
                    else:
                        turn_entries = []
                        entry_cursors = []
                        entry_in_ctx = []
                        pmeta = {}
                    if is_pre:
                        pmeta = {'source': 'harness', **pmeta}
                    pmeta = _ensure_source_harness(pmeta, turn_entries, position, native_id, session.harness, idx, log_fd)
                    turn_obj, actual_bytes = _materialize_loaded_turn(
                        pub_ptid,
                        turn_entries,
                        pmeta,
                        media_fd,
                        include_media=include_media,
                        rewinds=rewinds,
                        entry_cursors=entry_cursors,
                        entry_in_context=entry_in_ctx,
                        default_kind='preamble' if is_pre else None,
                        default_in_context=any(i in context_set for i in p_view_indexes) if not turn_entries else None,
                        view_history_row_ids=history_row_ids,
                        view_all_row_ids=all_view_row_ids,
                        is_row_active=_is_row_active,
                        is_row_stored_anywhere=_is_row_stored_anywhere,
                        tip_kept_fn=tip_kept_fn,
                        reader=snapshot.reader,
                    )
                else:
                    # Vanished non-abandoned stored turn (Rule 2b clean-up).
                    _, vtid, vrows = item
                    is_pre = vtid == 'preamble' or (scoped_pre is not None and vtid == scoped_pre)
                    pub_vtid = _pub_tid(vtid)
                    raw_vitems: list[tuple[_LoadedEntry, str | None, bool | None]] = []
                    seen_seqs = set()
                    if log_fd >= 0:
                        for rname in vrows:
                            loaded_rows, _, _ = _load_entries_for_row(
                                idx, log_fd, native_id, rname,
                                is_cause_active=is_cause_active, rewinds=rewinds,
                                include_abandoned=False, seen_seqs=seen_seqs,
                                cause_order=_view_cause_order,
                            )
                            for le in loaded_rows:
                                raw_vitems.append((
                                    le,
                                    _fallback_entry_cursor(
                                        snapshot.universe_id, session.agent_id, loaded.generation, le, pub_vtid),
                                    _vanished_entry_in_context(le),
                                ))
                        pulled_flag = [False]
                        finalized = _finalize_turn_entries(
                            raw_vitems,
                            turn_row_ids=set(vrows),
                            idx=idx,
                            log_fd=log_fd,
                            reading_nid=native_id,
                            is_row_active=_is_row_active,
                            is_cause_active=is_cause_active,
                            rewinds=rewinds,
                            cause_order=_view_cause_order,
                            has_rotate=has_rotate,
                            row_meta_for=_make_row_meta_for(pub_vtid, pulled_flag),
                            res_include_abandoned=_res_in_view_history,
                        )
                        ventries = [t[0] for t in finalized]
                        ventry_cursors = [t[1] for t in finalized]
                        ventry_in_ctx = [bool(t[2]) for t in finalized]
                        vmeta = _load_turn_meta(
                            idx, log_fd, native_id, vtid,
                            is_cause_active=is_cause_active, rewinds=rewinds,
                            active_entry_rseqs=[le.row_seq for le in ventries],
                        )
                    else:
                        ventries = []
                        ventry_cursors = []
                        ventry_in_ctx = []
                        vmeta = {}
                    active_vanished_written: list[dict[str, Any]] = []
                    if not ventries and not is_pre and vmeta:
                        vrow_set = set(vrows)
                        active_vanished_written = [
                            tr for tr in idx.get_all(normalized_index.turn_rows_key(native_id, vtid))
                            if tr.get('row') in vrow_set
                            and tr.get('wo') is not None
                            and not _is_row_abandoned(
                                tr['row'], tr.get('rs', 0), None, False, rewinds, written_ord=tr.get('wo'))
                        ]
                    keep_written_empty = bool(active_vanished_written)
                    keep_own_empty_preamble = (
                        not ventries
                        and is_pre
                        and bool(vmeta)
                        and (
                            not vrows
                            or any(
                                r.get('k') in ('row', 'a') and r.get('wo') is None
                                and not _is_row_abandoned(
                                    rname, r.get('rs', 0), None, False, rewinds, session_ord=r.get('so'))
                                for rname in vrows
                                for r in idx.get_all(normalized_index.row_key(native_id, rname))
                            )
                        )
                    )
                    if not ventries and not keep_written_empty and not keep_own_empty_preamble:
                        chosen_positions.append(pos)
                        continue
                    vmeta = _ensure_source_harness(vmeta, ventries, position, native_id, session.harness, idx, log_fd)
                    if keep_written_empty:
                        vanished_empty_in_context = (
                            not view_ctx_all_out
                            and (view_ctx_rseq is None or view_ctx_wo is not None)
                            and any(tr['wo'] >= max(vanished_written_ord or 0, view_ctx_wo or 0) for tr in active_vanished_written)
                        )
                    elif keep_own_empty_preamble:
                        vanished_empty_in_context = (
                            loaded.view.context_from == 0
                            and not view_ctx_all_out
                            and vanished_ctx_boundary is None
                            and vanished_written_ord is None
                            and not any(rn in vanished_covered_refs for rn in vrows)
                        )
                    else:
                        vanished_empty_in_context = None
                    turn_obj, actual_bytes = _materialize_loaded_turn(
                        pub_vtid,
                        ventries,
                        vmeta,
                        media_fd,
                        include_media=include_media,
                        rewinds=rewinds,
                        entry_cursors=ventry_cursors,
                        entry_in_context=ventry_in_ctx,
                        default_kind='preamble' if keep_own_empty_preamble else ('prompt' if keep_written_empty else None),
                        default_in_context=vanished_empty_in_context,
                        cursor_scope=(snapshot.universe_id, session.agent_id, loaded.generation),
                        view_history_row_ids=history_row_ids,
                        view_all_row_ids=all_view_row_ids,
                        is_row_active=_is_row_active,
                        is_row_stored_anywhere=_is_row_stored_anywhere,
                        tip_kept_fn=tip_kept_fn,
                        reader=snapshot.reader,
                    )

                if hydrated_by_pos and used_bytes + actual_bytes > max_bytes:
                    break
                chosen_positions.append(pos)
                hydrated_by_pos[pos] = turn_obj
                used_bytes += actual_bytes
    finally:
        if log_fd >= 0:
            os.close(log_fd)

    if before is not None:
        chosen_positions.reverse()
    used_items = [window[p] for p in chosen_positions]
    page_turns = tuple(hydrated_by_pos[p] for p in chosen_positions if p in hydrated_by_pos)

    if used_items:
        first_item, last_item = used_items[0], used_items[-1]
        if last_item[0] == 'view':
            next_cursor = transcripts._cursor(
                loaded, last_item[2][-1], history=True, turn=last_item[1].id, edge='after')
        else:
            start = max(0, boundary - len(window)) if before is not None else boundary
            next_cursor = _combined_turn_cursor(
                loaded, combined, start + chosen_positions[-1], 'after', public_turn_id=_pub_tid)
        if first_item[0] == 'view':
            previous = transcripts._cursor(
                loaded, first_item[2][0], history=True, turn=first_item[1].id, edge='before')
        else:
            previous = _pack_norm_cursor(
                snapshot.universe_id, session.agent_id, loaded.generation,
                turn_id=_pub_tid(first_item[1]), edge='before')
    else:
        next_cursor = previous = after or before or transcripts._cursor(loaded)

    remaining = (
        max(0, boundary - len(used_items)) if before is not None
        else max(0, total_count - boundary - len(used_items))
    )
    envelope = nt.NormalizedTranscript(
        turns=page_turns,
        schema_version=position.get('schema_version', nt.SCHEMA_VERSION),
        catalog_version=position.get('catalog_version', nt.CATALOG_VERSION),
        partial=len(used_items) < total_count,
        session_id=session.native_id,
        generation=loaded.generation,
        cwd=sess_pos.get('cwd') if sess_pos.get('cwd') is not None else session.workspace,
        title=sess_pos.get('title'),
        system=sess_pos.get('system'),
        tip=loaded.view.tip,
        gap=loaded.view.gap,
        summary=loaded.view.summary,
        lost=tuple(sess_pos.get('lost') or ()),
    )
    snapshot.reader.check()
    return NormalizedTranscriptPage(
        transcript=envelope,
        next=next_cursor,
        previous=previous,
        at_end=remaining == 0,
        generation=loaded.generation,
        remaining=remaining,
    )


# ---------------------------------------------------------------------------
# Store-only fallback path (deleted native transcript or view-less adapter — O(page))
# ---------------------------------------------------------------------------


def _pack_norm_cursor(
    universe_id: str,
    agent_id: str,
    generation: str,
    *,
    turn_id: str | None,
    edge: str,
    overlap=None,
    conv_id: str | None = None,
    converted: bool = False,
) -> str:
    payload: dict[str, Any] = {'u': universe_id, 'a': agent_id, 'g': generation, 't': turn_id, 'e': edge}
    if overlap is not None:
        payload['l'] = overlap
    if converted:
        if conv_id:
            payload['cv'] = conv_id
        payload['c'] = 1
    return transcripts._pack(NORM_CURSOR_PREFIX, payload)


def _unpack_norm_cursor(
    value: str,
    universe_id: str,
    agent_id: str,
    generation: str,
    *,
    explicit_generation: bool = False,
    start_cursor: str | None = None,
) -> dict[str, Any]:
    data = transcripts._unpack(value, NORM_CURSOR_PREFIX)
    transcripts._validate_overlap(data)
    if data.get('u') != universe_id or data.get('a') != agent_id:
        raise ValueError('Transcript cursor belongs to a different agent or universe')
    if data.get('g') != generation:
        if explicit_generation:
            raise ValueError('This cursor belongs to another generation')
        resume = start_cursor or _pack_norm_cursor(universe_id, agent_id, generation, turn_id=None, edge='start')
        raise transcripts.Changed('replaced', resume, generation)
    return data


def _fallback_turn_ids(
    idx: normalized_index.HashIndex,
    native_id: str,
    turn_count: int,
    *,
    reader=None,
) -> list[str]:
    out: list[str] = []
    for ord_idx in range(turn_count):
        if reader is not None and ord_idx % _CHECK_STRIDE == 0:
            reader.check()
        recs = idx.get_all(normalized_index.turn_ord_key(native_id, ord_idx))
        if recs:
            out.append(recs[-1]['t'])
    return out


def _fallback_row_lookup(
    idx: normalized_index.HashIndex,
    native_id: str,
    token: str,
) -> tuple[str | None, int | None, int | None, str | None, int | None]:
    """Resolve a row ID or entry.ref token for `native_id` -> (native_row, row_seq, seq, turn_id, written_ord)."""
    lookup = _RowLookup(idx)
    info = lookup.row_info(native_id, token)
    if info is not None:
        first_seq = info['seqs'][0] if info['seqs'] else None
        wo = info.get('written_ord')
        rseq = info['cum_row_seq'] if wo is not None and info.get('cum_row_seq') is not None else info['row_seq']
        return token, rseq, first_seq, info['turn_id'], wo
    ref_recs = idx.get_all(normalized_index.ref_key(native_id, token))
    if ref_recs:
        nrow = ref_recs[-1]['row']
        info = lookup.row_info(native_id, nrow)
        if info is not None:
            first_seq = info['seqs'][0] if info['seqs'] else None
            wo = info.get('written_ord')
            rseq = info['cum_row_seq'] if wo is not None and info.get('cum_row_seq') is not None else info['row_seq']
            return nrow, rseq, first_seq, info['turn_id'], wo
    return None, None, None, None, None


_TIP_LINES_CACHE: OrderedDict[tuple[int, int, bytes, int, str], tuple[dict[str, dict[str, Any]], set[int]]] = OrderedDict()
_TIP_LINES_CACHE_LOCK = threading.Lock()
_TIP_LINES_CACHE_MAX = 4
_TIP_LINES_CHUNK_BYTES = 1 << 20


def _load_tip_lines_from_log(
    idx: normalized_index.HashIndex, native_id: str, log_fd: int,
) -> tuple[dict[str, dict[str, Any]], set[int]] | None:
    """Scan `log.jsonl` up to `idx.log_offset` for `native_id` row lines, with a bounded immutable-prefix cache."""
    if log_fd < 0 or idx.log_offset <= 0:
        return None
    st = os.fstat(log_fd)
    cache_key = (st.st_dev, st.st_ino, idx.log_gen, idx.log_offset, native_id)
    with _TIP_LINES_CACHE_LOCK:
        if (cached := _TIP_LINES_CACHE.get(cache_key)) is not None:
            _TIP_LINES_CACHE.move_to_end(cache_key)
            return cached

    F, versions, all_lines, aliases = {}, set(), {}, {}

    def _put(row_id: str, fln: Any, rec: dict[str, Any], seq_i: int) -> bool:
        if not isinstance(fln, dict) or type(fln.get('version')) is not int or fln['version'] <= 0:
            return False
        versions.add(fln['version'])
        ord_v = rec['session_ord'] if rec.get('session_ord') is not None else rec.get('row_seq', 0)
        f: dict[str, Any] = {'order': (ord_v, seq_i), 'link': fln.get('link'), 'reply': fln.get('reply'), 'boundary': 'kept' in fln,
                             **({'summary_of': fln['summary_of']} if 'summary_of' in fln else {}),
                             **({'call_rows': tuple(fln['call_rows'])} if fln.get('call_rows') else {})}
        if f['boundary']:
            f.update(kept=list(fln.get('kept') or ()), kept_first=bool(fln.get('kept_first')),
                     from_here=bool(fln.get('from_here')), replaced=list(fln.get('replaced') or ()), typed=fln.get('typed'))
        F[row_id] = f
        return True

    pos, limit, rem, seq_i, parsed = 0, idx.log_offset, b'', 0, 0
    while pos < limit:
        if idx.reader is not None:
            idx.reader.check()
        if not (chunk := os.pread(log_fd, min(_TIP_LINES_CHUNK_BYTES, limit - pos), pos)):
            break
        pos += len(chunk)
        lines = (rem + chunk).split(b'\n')
        rem = lines.pop()
        if pos >= limit and rem:
            lines.append(rem)
            rem = b''
        for raw in lines:
            if not ((b'"op":"row"' in raw and b'"line":' in raw) or b'"op":"alias"' in raw):
                continue
            parsed += 1
            if idx.reader is not None and parsed % 4096 == 0:
                idx.reader.check()
            try:
                rec = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise transcripts.Unavailable('Stored normalized log is damaged', state='error') from None
            op, nid = rec.get('op'), rec.get('native_id')
            if op == 'row' and isinstance(ln := rec.get('line'), dict) and nid and (nrow := rec.get('native_row')):
                all_lines[(nid, nrow)] = ln
                if nid == native_id:
                    if not _put(nrow, ln, rec, seq_i):
                        return None
                    seq_i += 1
            elif op == 'alias' and rec.get('kind', 'match') == 'match' and nid and (arow := rec.get('alias_row')):
                cur = (rec.get('target_native_id'), rec.get('target_row'))
                if all(cur):
                    aliases[(nid, arow)] = cur
                    if nid == native_id:
                        for _ in range(_MAX_ALIAS_DEPTH):
                            if (tln := all_lines.get(cur)) is not None:
                                if not _put(arow, tln, rec, seq_i):
                                    return None
                                seq_i += 1
                                break
                            if (cur := aliases.get(cur)) is None:
                                break

    result = (F, versions)
    with _TIP_LINES_CACHE_LOCK:
        _TIP_LINES_CACHE[cache_key] = result
        _TIP_LINES_CACHE.move_to_end(cache_key)
        while len(_TIP_LINES_CACHE) > _TIP_LINES_CACHE_MAX:
            _TIP_LINES_CACHE.popitem(last=False)
    return result


def _walk_tip_from_lines(
    idx: normalized_index.HashIndex, native_id: str, nrow: str, log_fd: int,
) -> tuple[set[str], int | None, set[str]] | None:
    """Rebuild the walked history at `nrow` from persisted `line` fields in `log.jsonl`."""
    if (loaded := _load_tip_lines_from_log(idx, native_id, log_fd)) is None:
        return None
    F, versions = loaded
    if not F or nrow not in F or versions != {1}:
        return None

    order = {r: f['order'] for r, f in F.items()}
    summaries: dict[str, str] = {}
    for r in sorted((r for r in F if 'summary_of' in F[r]), key=order.__getitem__):
        summaries.setdefault(F[r]['summary_of'], r)
    keepers: dict[str, list[str]] = {}
    for b in summaries:
        for kr in F[b]['kept']:
            keepers.setdefault(kr, []).append(b)
    anchors = {(b if F[b]['kept_first'] else s): b for b, s in summaries.items()}
    held, dropped = {}, set()

    def _hold(b: str, count: int) -> None:
        held[b] = tuple(kr for kr in F[b]['kept'][:count] if kr not in dropped)
        dropped.update(F[b]['kept'][count:])

    def _moved(ref: str, until: str | None = None) -> str | None:
        found = [b for b in keepers.get(ref, ()) if until is None or order[b] < order[until]]
        if not found:
            return None
        k = max(found, key=order.__getitem__)
        _hold(k, F[k]['kept'].index(ref) + 1)
        return k if F[k]['kept_first'] else summaries[k]

    current: str | None = _moved(nrow) or nrow
    walked, seen, boundaries, written_wo = [], set(), [], None
    while current in F and current not in seen:
        seen.add(current)
        f = F[current]
        if current not in dropped:
            walked.append(current)
        if f['boundary']:
            boundaries.append(current)
            if current not in held and (summaries.get(current) in seen or current in anchors):
                _hold(current, len(f['kept']))
            for earlier in (kr for kr in held.get(current, ()) if kr in summaries):
                dropped.update(set(F[earlier]['kept']) - set(f['kept']))
            if f['link'] in anchors:
                _hold(anchors[f['link']], 0)
        link = f['link'] or (f['replaced'][-1] if f['boundary'] and f['from_here'] and f['replaced'] else None)
        if link and link not in F and (link_recs := idx.get_all(normalized_index.row_key(native_id, link))):
            wos = [x['wo'] for x in link_recs if x.get('k') == 'w' and x.get('wo') is not None]
            if not wos:
                return None
            written_wo = max(wos) if written_wo is None else max(written_wo, max(wos))
        current = (link and _moved(link, current)) or link

    seen = set(walked) | {kr for b in boundaries for kr in held.get(b, ()) if kr in F}
    replies = {F[r]['reply'] for r in seen if F[r]['reply'] is not None}
    seen.update(r for r, f in F.items() if f['reply'] in replies)
    seen.update(r for r, f in F.items() if any(cr in seen for cr in f.get('call_rows', ())))
    for rr, f in F.items():
        if rr not in seen and f['reply'] is None and not f.get('call_rows') and f['link'] in seen:
            for rec in idx.get_all(normalized_index.row_key(native_id, rr)):
                cb = rec.get('cb')
                if (rec.get('k') in ('e', 'u') and cb in seen and F[cb]['reply'] is not None and order[rr] < order[cb]
                        and any(cr.get('k') == 'cr' and cr.get('row') == rr for cr in idx.get_all(normalized_index.call_results_key(cb)))):
                    seen.add(rr)
                    break
    live = set(seen)
    for b in boundaries:
        ends = [kr for kr in F[b]['kept'] if kr in F and 'summary_of' not in F[kr]]
        left_out = any(ends and ends[-1] in held.get(later, ()) for later in boundaries if order[later] > order[b])
        if F[b]['kept_first'] and b in live and (summaries.get(b) in live or left_out):
            seen.update(kr for kr in F[b]['replaced'] if kr in F)
    seen.update(F[b]['typed'] for b in boundaries if b in seen and not F[b]['from_here'] and F[b]['typed'])
    return seen, written_wo, set(F)


def _fallback_resolve_tip(
    idx: normalized_index.HashIndex,
    sess_pos: Mapping[str, Any],
    native_id: str,
    rewinds: list[dict[str, Any]],
    tip: str | None,
    log_fd: int = -1,
) -> tuple[int | None, str | None, Any, int | None]:
    """Return (tip_row_seq, effective_tip_label, branch_filter_or_None, tip_session_ord).

    - Unknown tip: falls back to newest active row (never raises) and reports effective tip as None (filled from newest).
    - Kept row after a compaction: extends through that compaction.
    - Tip on an abandoned branch: returns a branch_filter that walks that branch up through tip_row_seq / tip_session_ord.
    """
    if tip is None:
        return None, None, None, None

    nrow, rseq, seq, tid, tip_wo = _fallback_row_lookup(idx, native_id, tip)
    if nrow is None:
        # Check if tip names a turn_id of this session.
        tr_recs = idx.get_all(normalized_index.turn_rows_key(native_id, tip))
        if tr_recs:
            nrow = tr_recs[-1]['row']
            _, rseq, seq, tid, tip_wo = _fallback_row_lookup(idx, native_id, nrow)
    if nrow is None or rseq is None:
        # Unknown tip: protocol falls back to newest row and reports the tip really used.
        return None, None, None, None

    tip_so = _row_session_ord(idx, native_id, nrow)

    if (walked := _walk_tip_from_lines(idx, native_id, nrow, log_fd)) is not None:
        walked_set, written_wo, lined_rows = walked

        def _line_branch_filter(
            row_name: str, row_s: int, entry_seq: int | None, init_ab: bool, written_ord: int | None = None,
        ) -> bool:
            if not row_name:
                return not _is_row_abandoned('', row_s, entry_seq, init_ab, rewinds, written_ord=written_ord)
            if row_name in walked_set:
                return True
            return (written_ord is not None and row_name not in lined_rows and written_wo is not None
                    and written_ord <= written_wo
                    and not _is_row_abandoned(row_name, row_s, entry_seq, init_ab, rewinds, written_ord=written_ord))

        return rseq, tip, _line_branch_filter, tip_so

    # Check if tip is currently abandoned (on an old branch left by a rewind).
    if _is_row_abandoned(nrow, rseq, seq, False, rewinds, written_ord=tip_wo, session_ord=tip_so):
        # Find the first rewind that abandoned this row; walk the history as it existed right before that rewind.
        prefix_rewinds: list[dict[str, Any]] = []
        abandoned_at_rseq: int | None = None
        abandoned_at_so: int | None = None
        for rw in rewinds:
            if _is_row_abandoned(nrow, rseq, seq, False, prefix_rewinds + [rw], written_ord=tip_wo, session_ord=tip_so):
                abandoned_at_rseq = rw.get('at_row_seq')
                abandoned_at_so = rw.get('at_session_ord')
                break
            prefix_rewinds.append(rw)

        def _branch_filter(
            row_name: str, row_s: int, entry_seq: int | None, init_ab: bool, written_ord: int | None = None,
        ) -> bool:
            row_so = _row_session_ord(idx, native_id, row_name) if row_name else None
            if tip_wo is not None and written_ord is not None:
                if written_ord > tip_wo:
                    return False
            elif tip_so is not None and row_so is not None:
                if row_so > tip_so:
                    return False
            elif row_s > rseq:
                return False
            if abandoned_at_so is not None and row_so is not None:
                if row_so > abandoned_at_so:
                    return False
            elif abandoned_at_rseq is not None and row_s > abandoned_at_rseq:
                return False
            return not _is_row_abandoned(
                row_name, row_s, entry_seq, init_ab, prefix_rewinds,
                written_ord=written_ord, session_ord=row_so,
            )

        return rseq, tip, _branch_filter, tip_so

    # Active tip: if tip names a row kept by a non-abandoned compaction, read through that compaction.
    effective_rseq = rseq
    effective_wo = tip_wo
    effective_so = tip_so
    for comp in sess_pos.get('compactions') or ():
        comp_rseq = comp.get('row_seq', 0)
        comp_row = comp.get('native_row', '')
        comp_seq = comp.get('seq')
        comp_wo = comp.get('written_ord')
        comp_so = _row_session_ord(idx, native_id, comp_row) if comp_row else None
        if _is_row_abandoned(comp_row, comp_rseq, comp_seq, False, rewinds, written_ord=comp_wo, session_ord=comp_so):
            continue
        if effective_so is not None and comp_so is not None:
            comp_before_or_eq = comp_so <= effective_so
        else:
            comp_before_or_eq = comp_rseq <= effective_rseq
        if comp_before_or_eq or not comp.get('has_kept') or 'log_o' not in comp or log_fd < 0:
            continue
        record = normalized_index.read_log_record_at(
            log_fd, comp['log_o'], comp['log_l'], committed_offset=idx.log_offset, index=idx)
        kept = {item.get('ref') for item in (((record.get('entry') or {}).get('body') or {}).get('kept') or ())}
        if tip in kept or nrow in kept:
            effective_rseq = comp_rseq
            effective_wo = comp_wo
            if comp_so is not None:
                effective_so = comp_so

    if effective_wo is not None:
        def _written_tip_filter(
            row_name: str, row_s: int, entry_seq: int | None, init_ab: bool, written_ord: int | None = None,
        ) -> bool:
            if written_ord is not None:
                if written_ord > effective_wo:
                    return False
            elif row_s > effective_rseq:
                return False
            row_so = _row_session_ord(idx, native_id, row_name) if row_name else None
            return not _is_row_abandoned(
                row_name, row_s, entry_seq, init_ab, rewinds, written_ord=written_ord, session_ord=row_so)

        return effective_rseq, tip, _written_tip_filter, effective_so

    return effective_rseq, tip, None, effective_so


def _read_store_only(
    snapshot,
    session: SessionHandle,
    selected_generation: str,
    conv_id: str,
    *,
    explicit_generation: bool = False,
    after: str | None,
    before: str | None,
    limit: int,
    max_bytes: int,
    tip: str | None,
    include_media: bool,
):
    from .. import normalized_transcript as nt
    from .normalization import NormalizedTranscriptPage

    adapter = snapshot.adapter
    harness = getattr(adapter, 'family', None) or getattr(adapter, 'name', session.harness)
    native_id = session.native_id

    with _store_lock(snapshot.directory, create=False, reader=snapshot.reader) as store_fd:
        if store_fd is None:
            raise transcripts.Unavailable('No stored normalized transcript is available')
        with _conv_handle(store_fd, conv_id, create=False) as conv_fd:
            if conv_fd is None:
                raise transcripts.Unavailable('Stored normalized conversation folder is missing', state='error')
            position = _load_position(conv_fd, conv_id, reader=snapshot.reader)
            sess_pos = _session_entry(position, harness, native_id) or _new_session_meta(harness, native_id)
            rewinds = _session_rewinds(position, native_id, conv_fd=conv_fd, reader=snapshot.reader)

            with normalized_index.open_index(
                    conv_fd, position['log_gen'], position['log_offset'],
                    writable=False, reader=snapshot.reader) as idx:
                tip_fd = (_open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY)
                          if tip is not None and position['log_offset'] > 0 else -1)
                try:
                    tip_row_seq, resolved_tip_label, branch_filter, tip_session_ord = _fallback_resolve_tip(
                        idx, sess_pos, native_id, rewinds, tip, tip_fd)
                finally:
                    if tip_fd >= 0:
                        os.close(tip_fd)

                has_rotate = bool(idx.get_all(normalized_index.rotate_alias_key(native_id)))
                written_fallbacks = _written_source_fallbacks(
                    position, sess_pos, native_id, conv_fd=conv_fd, idx=idx, reader=snapshot.reader)
                row_state = _SessionRowState(
                    idx, position, sess_pos, native_id, rewinds,
                    has_rotate=has_rotate, written_fallbacks=written_fallbacks,
                    tip_row_seq=tip_row_seq, tip_session_ord=tip_session_ord,
                    branch_filter=branch_filter,
                )
                _past_tip = row_state.past_tip
                _is_cause_active = row_state.is_cause_active
                _is_row_active = row_state.is_row_active
                _is_row_stored_anywhere = row_state.is_row_stored_anywhere

                written_reset_cut = (
                    sess_pos.get('written_from_session') is not None
                    and any(rw.get('mode') == 'cut' and rw.get('cut_written_ord') == 0 for rw in rewinds)
                )

                def _is_turn_active(tid: str, declared_rseq: int | None = None) -> bool:
                    tr_recs = idx.get_all(normalized_index.turn_rows_key(native_id, tid))
                    if not tr_recs:
                        if declared_rseq is None:
                            if branch_filter is None and written_reset_cut:
                                return False
                            return True
                        if tip_row_seq is not None and declared_rseq > tip_row_seq:
                            return False
                        if branch_filter is not None:
                            return branch_filter('', declared_rseq, None, False)
                        return not _is_row_abandoned('', declared_rseq, None, False, rewinds)
                    for tr in tr_recs:
                        rname, rs = tr['row'], tr.get('rs', 0)
                        wo = tr.get('wo')
                        if branch_filter is not None:
                            if branch_filter(rname, rs, None, False, wo):
                                return True
                            continue
                        tr_so = tr.get('so') if tr.get('so') is not None else _row_session_ord(idx, native_id, rname)
                        if _past_tip(rname, rs, tr_so):
                            continue
                        if not _is_row_abandoned(
                                rname, rs, None, False, rewinds, written_ord=wo, session_ord=tr_so):
                            return True
                    return False

                def _is_turn_known_abandoned(tid: str, declared_rseq: int | None = None) -> bool:
                    tr_recs = idx.get_all(normalized_index.turn_rows_key(native_id, tid))
                    if not tr_recs and declared_rseq is None:
                        return False
                    return not _is_turn_active(tid, declared_rseq)

                is_converted = bool(sess_pos.get('converted_from_v1'))
                turn_count = sess_pos.get('turn_count', 0)
                start_cursor = _pack_norm_cursor(
                    snapshot.universe_id, session.agent_id, selected_generation,
                    turn_id=None, edge='start', conv_id=conv_id, converted=is_converted)

                # Fast O(1) turn-id -> ordinal resolution when needed; only iterate active turns when rewinds exist.
                def _turn_ord_info(ord_idx: int) -> tuple[str | None, int | None]:
                    recs = idx.get_all(normalized_index.turn_ord_key(native_id, ord_idx))
                    if not recs:
                        return None, None
                    last = recs[-1]
                    return last['t'], last.get('rs')

                def _turn_id_at(ord_idx: int) -> str | None:
                    return _turn_ord_info(ord_idx)[0]

                def _find_turn_ord(target_tid: str) -> tuple[int | None, int | None]:
                    for o in range(turn_count):
                        if o % _CHECK_STRIDE == 0:
                            snapshot.reader.check()
                        tid_here, drseq = _turn_ord_info(o)
                        if tid_here == target_tid:
                            return o, drseq
                    return None, None

                scoped_pre = (sess_pos.get('turn_aliases') or {}).get('preamble')
                orig_pre_ord, orig_pre_drseq = _find_turn_ord('preamble') if scoped_pre else (None, None)
                public_scoped_pre = bool(
                    scoped_pre and not (orig_pre_ord is not None and _is_turn_active('preamble', orig_pre_drseq))
                )

                def _pub_tid(tid: str) -> str:
                    return 'preamble' if public_scoped_pre and scoped_pre is not None and tid == scoped_pre else tid

                def _resume_cursor_before(ord_idx: int) -> str | None:
                    for prev_o in range(ord_idx - 1, -1, -1):
                        if prev_o % _CHECK_STRIDE == 0:
                            snapshot.reader.check()
                        ptid, pdrseq = _turn_ord_info(prev_o)
                        if ptid is not None and _is_turn_active(ptid, pdrseq):
                            return _pack_norm_cursor(
                                snapshot.universe_id, session.agent_id, selected_generation,
                                turn_id=_pub_tid(ptid), edge='after', conv_id=conv_id, converted=is_converted,
                            )
                    return start_cursor

                def _resolve_anchor(value: str) -> tuple[int | None, str | None]:
                    if not isinstance(value, str) or not value:
                        raise ValueError('A transcript position must be a cursor, turn id or row ref')
                    _reject_legacy_cursor_if_v1(
                        value, snapshot.universe_id, session.agent_id, selected_generation,
                        explicit_generation=explicit_generation, replaced_resume=start_cursor,
                    )
                    target_tid: str | None = None
                    target_ref: str | None = None
                    edge: str | None = None
                    data = {}
                    if value.startswith(NORM_CURSOR_PREFIX):
                        data = transcripts._unpack(value, NORM_CURSOR_PREFIX)
                        if data.get('u') != snapshot.universe_id or data.get('a') != session.agent_id:
                            raise ValueError('Transcript cursor belongs to a different agent or universe')
                        if data.get('g') != selected_generation:
                            if explicit_generation:
                                raise ValueError('This cursor belongs to another generation')
                            raise transcripts.Changed('replaced', start_cursor, selected_generation)
                        if 'cv' in data or 'c' in data:
                            _check_converted_cursor(data, conv_id=conv_id, is_converted=is_converted, generation=selected_generation)
                        if data.get('e') == 'start' or data.get('t') is None:
                            return None, 'start'
                        target_tid = data['t']
                        edge = data.get('e')
                    elif value.startswith(transcripts.CURSOR_PREFIX):
                        data = transcripts._unpack(value, transcripts.CURSOR_PREFIX)
                        if data.get('u') != snapshot.universe_id or data.get('a') != session.agent_id:
                            raise ValueError('Transcript cursor belongs to a different agent or universe')
                        if data.get('g') != selected_generation:
                            if explicit_generation:
                                raise ValueError('This cursor belongs to another generation')
                            raise transcripts.Changed('replaced', start_cursor, selected_generation)
                        if 'cv' in data or 'c' in data or (isinstance(data.get('p'), str) and data['p'].startswith(_CONVERTED_NORM_POS_PREFIX)):
                            _check_converted_cursor(data, conv_id=conv_id, is_converted=is_converted, generation=selected_generation)
                        if 'hp' in data:
                            if (data.get('b') != 'end' or data.get('h') is not False or 'd' in data
                                    or (data['hp'] is not None
                                        and (not isinstance(data['hp'], str) or not data['hp']))):
                                raise ValueError('Invalid transcript cursor')
                            raise transcripts.Changed('rewritten', None, selected_generation)
                        if data.get('b') == 'start':
                            return None, 'start'
                        target_tid = data.get('t')
                        target_ref = data.get('r')
                        edge = data.get('e') or data.get('s')
                    else:
                        target_tid = value
                        target_ref = value

                    transcripts._validate_overlap(data)
                    if before is None and 'l' in data:
                        ref = transcripts._overlap_ref(data)
                        if ref is None:
                            raise transcripts.Changed('rewritten', None, selected_generation)
                        row, rs, seq, _, wo = _fallback_row_lookup(idx, native_id, ref)
                        if row is None or rs is None:
                            raise transcripts.Changed('rewritten', None, selected_generation)
                        row_so = _row_session_ord(idx, native_id, row)
                        active = (branch_filter(row, rs, seq, False, wo) if branch_filter is not None else
                                  not _is_row_abandoned(
                                      row, rs, seq, False, rewinds, written_ord=wo, session_ord=row_so))
                        if not active or _past_tip(row, rs, row_so):
                            raise transcripts.Changed('diverged', None, selected_generation)

                    lookup_tid = scoped_pre if (public_scoped_pre and target_tid == 'preamble') else target_tid
                    ord_found, drseq = _find_turn_ord(lookup_tid) if lookup_tid is not None else (None, None)
                    if ord_found is not None:
                        target_tid = lookup_tid
                    if ord_found is None and target_ref is not None:
                        _, _, _, row_tid, _ = _fallback_row_lookup(idx, native_id, target_ref)
                        if row_tid is not None:
                            ord_found, drseq = _find_turn_ord(row_tid)
                            target_tid = row_tid
                    if ord_found is None or target_tid is None:
                        raise ValueError(f'Unknown transcript position {value!r}')
                    if _is_turn_known_abandoned(target_tid, drseq):
                        raise transcripts.Changed('diverged', _resume_cursor_before(ord_found), selected_generation)
                    return ord_found, edge

                # Compute active compaction context boundary (hydrating long covers lists lazily from log.jsonl).
                context_boundary_row_seq: int | None = None
                context_boundary_session_ord: int | None = None
                context_written_ord: int | None = None  # the first written row in context; past all of them once the session compacted itself
                covered_refs: set[str] = set()
                log_fd = _open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY) if position['log_offset'] > 0 else -1
                try:
                    for comp in sess_pos.get('compactions') or ():
                        comp_rseq = comp.get('row_seq', 0)
                        comp_row = comp.get('native_row', '')
                        comp_seq = comp.get('seq')
                        comp_wo = comp.get('written_ord')
                        comp_so = _row_session_ord(idx, native_id, comp_row) if comp_row else None
                        if branch_filter is not None:
                            if not branch_filter(comp_row, comp_rseq, comp_seq, False, comp_wo):
                                continue
                        else:
                            if _past_tip(comp_row, comp_rseq, comp_so):
                                continue
                            if _is_row_abandoned(
                                    comp_row, comp_rseq, comp_seq, False, rewinds,
                                    written_ord=comp_wo, session_ord=comp_so):
                                continue
                        if 'covers' in comp:
                            covers = comp.get('covers') or ()
                        elif comp.get('has_covers') and 'log_o' in comp and 'log_l' in comp and log_fd >= 0:
                            comp_rec = normalized_index.read_log_record_at(
                                log_fd, comp['log_o'], comp['log_l'],
                                committed_offset=position['log_offset'], index=idx,
                            )
                            covers = ((comp_rec.get('entry') or {}).get('body') or {}).get('covers') or ()
                        else:
                            covers = ()
                        context_written_ord = max(context_written_ord or 0, comp_wo if comp_wo is not None else sys.maxsize)
                        if comp_wo is not None:
                            continue
                        if not covers:
                            if context_boundary_row_seq is None or comp_rseq > context_boundary_row_seq:
                                context_boundary_row_seq = comp_rseq
                            comp_so = _row_session_ord(idx, native_id, comp_row) if comp_row else None
                            if comp_so is not None and (context_boundary_session_ord is None or comp_so > context_boundary_session_ord):
                                context_boundary_session_ord = comp_so
                        else:
                            covered_refs.update(c for c in covers if isinstance(c, str))

                    # Select ONLY the O(limit) candidate turn ordinals (never scanning all 20,000 turns!).
                    if before is not None:
                        anchor_ord, edge = _resolve_anchor(before)
                        end_ord = 0 if anchor_ord is None else (anchor_ord + 1 if edge == 'after' else anchor_ord)
                        selected_ords: list[int] = []
                        probe = end_ord - 1
                        while probe >= 0 and len(selected_ords) < limit:
                            snapshot.reader.check()
                            tid, drseq = _turn_ord_info(probe)
                            if tid is not None and _is_turn_active(tid, drseq):
                                selected_ords.append(probe)
                            probe -= 1
                        iterate_ords = selected_ords  # newest first for max_bytes cut
                    else:
                        if after is None:
                            start_ord = 0
                        else:
                            anchor_ord, edge = _resolve_anchor(after)
                            start_ord = 0 if anchor_ord is None else (anchor_ord if edge == 'before' else anchor_ord + 1)
                        selected_ords = []
                        probe = start_ord
                        while probe < turn_count and len(selected_ords) < limit:
                            snapshot.reader.check()
                            tid, drseq = _turn_ord_info(probe)
                            if tid is not None and _is_turn_active(tid, drseq):
                                selected_ords.append(probe)
                            probe += 1
                        iterate_ords = selected_ords

                    chosen_ords: list[int] = []
                    chosen_tid_by_ord: dict[int, str] = {}
                    hydrated_by_ord: dict[int, Any] = {}
                    used_bytes = 0
                    with _dir_handle('media', dir_fd=conv_fd, create=False) as media_fd:
                        tip_kept_fn = (lambda kr, ki: _tip_kept_entry_data(idx, log_fd, native_id, kr, ki, _is_cause_active, rewinds, branch_filter)) if tip is not None and log_fd >= 0 else None
                        for o in iterate_ords:
                            snapshot.reader.check()
                            tid = _turn_id_at(o)
                            if tid is None:
                                continue
                            tr_recs = idx.get_all(normalized_index.turn_rows_key(native_id, tid))
                            seen_rows: set[str] = set()
                            seen_seqs: set[int] = set()
                            raw_items: list[tuple[_LoadedEntry, str | None, bool | None]] = []
                            if log_fd >= 0:
                                for tr in tr_recs:
                                    rname = tr['row']
                                    if rname in seen_rows:
                                        continue
                                    seen_rows.add(rname)
                                    rs = tr.get('rs', 0)
                                    if branch_filter is None and _past_tip(rname, rs, tr.get('so')):
                                        continue
                                    loaded_rows, _, _ = _load_entries_for_row(
                                        idx, log_fd, native_id, rname,
                                        is_cause_active=_is_cause_active, rewinds=rewinds,
                                        include_abandoned=False, branch_filter=branch_filter,
                                        seen_seqs=seen_seqs,
                                    )
                                    for le in loaded_rows:
                                        if branch_filter is None and _past_tip(le.native_row, le.row_seq, le.session_ord):
                                            continue
                                        raw_items.append((le, None, None))
                                finalized = _finalize_turn_entries(
                                    raw_items,
                                    turn_row_ids=seen_rows,
                                    idx=idx,
                                    log_fd=log_fd,
                                    reading_nid=native_id,
                                    is_row_active=_is_row_active,
                                    is_cause_active=_is_cause_active,
                                    rewinds=rewinds,
                                    branch_filter=branch_filter,
                                    has_rotate=has_rotate,
                                )
                                turn_entries = [t[0] for t in finalized]
                                meta = _load_turn_meta(
                                    idx, log_fd, native_id, tid,
                                    is_cause_active=_is_cause_active, rewinds=rewinds,
                                    active_entry_rseqs=[le.row_seq for le in turn_entries],
                                )
                            else:
                                turn_entries = []
                                meta = {}
                            active_written_trs: list[dict[str, Any]] = []
                            if not turn_entries and tr_recs and meta:
                                # Preserve a written turn that has active written rows and no own entries (e.g. a
                                # metadata-only written preamble, or a compaction's kept-message row that opens a turn
                                # in the target view) while skipping other zero-entry row turns so paging terminates.
                                active_written_trs = [
                                    tr for tr in tr_recs
                                    if tr.get('wo') is not None
                                    and (
                                        branch_filter(tr['row'], tr.get('rs', 0), None, False, tr.get('wo'))
                                        if branch_filter is not None
                                        else (
                                            (tip_row_seq is None or tr.get('rs', 0) <= tip_row_seq)
                                            and not _is_row_abandoned(
                                                tr['row'], tr.get('rs', 0), None, False, rewinds, written_ord=tr.get('wo'))
                                        )
                                    )
                                ]
                            keep_written_empty = bool(active_written_trs)
                            is_preamble_tid = tid == 'preamble' or (scoped_pre is not None and tid == scoped_pre)
                            pub_tid = _pub_tid(tid)
                            active_own_preamble_trs = [
                                tr for tr in tr_recs
                                if tr.get('wo') is None
                                and (
                                    branch_filter(tr['row'], tr.get('rs', 0), None, False, None)
                                    if branch_filter is not None
                                    else (
                                        (tip_row_seq is None or not _past_tip(tr['row'], tr.get('rs', 0), tr.get('so')))
                                        and not _is_row_abandoned(
                                            tr['row'], tr.get('rs', 0), None, False, rewinds,
                                            session_ord=(
                                                tr.get('so') if tr.get('so') is not None
                                                else _row_session_ord(idx, native_id, tr['row'])
                                            ),
                                        )
                                    )
                                )
                            ] if (not turn_entries and is_preamble_tid and meta and tr_recs) else []
                            keep_own_empty_preamble = (
                                not turn_entries and is_preamble_tid and bool(meta)
                                and (not tr_recs or bool(active_own_preamble_trs))
                            )
                            if not turn_entries and tr_recs and not keep_written_empty and not keep_own_empty_preamble:
                                chosen_ords.append(o)
                                chosen_tid_by_ord[o] = pub_tid
                                continue
                            meta = _ensure_source_harness(meta, turn_entries, position, native_id, session.harness, idx, log_fd)
                            if keep_written_empty:
                                empty_in_context = any(
                                    tr['wo'] >= (context_written_ord or 0) for tr in active_written_trs
                                )
                            elif keep_own_empty_preamble:
                                if active_own_preamble_trs:
                                    empty_in_context = any(
                                        (context_boundary_row_seq is None or tr.get('rs', 0) >= context_boundary_row_seq)
                                        and (not covered_refs or tr['row'] not in covered_refs)
                                        for tr in active_own_preamble_trs
                                    )
                                else:
                                    _, drseq = _turn_ord_info(o)
                                    empty_in_context = (
                                        context_boundary_row_seq is None
                                        or (drseq is not None and drseq >= context_boundary_row_seq)
                                    )
                                if context_written_ord == sys.maxsize:
                                    empty_in_context = False
                            else:
                                empty_in_context = None
                            turn_obj, actual_bytes = _materialize_loaded_turn(
                                pub_tid, turn_entries, meta, media_fd,
                                include_media=include_media, rewinds=rewinds,
                                default_kind=(
                                    'preamble' if keep_own_empty_preamble
                                    else (('preamble' if is_preamble_tid else 'prompt') if keep_written_empty else None)
                                ),
                                default_in_context=empty_in_context,
                                context_boundary_row_seq=context_boundary_row_seq,
                                context_boundary_session_ord=context_boundary_session_ord,
                                context_written_ord=context_written_ord,
                                covered_refs=covered_refs,
                                cursor_scope=(snapshot.universe_id, session.agent_id, selected_generation),
                                cursor_conv_id=conv_id,
                                cursor_converted=is_converted,
                                is_row_active=_is_row_active,
                                is_row_stored_anywhere=_is_row_stored_anywhere,
                                tip_kept_fn=tip_kept_fn,
                                reader=snapshot.reader,
                            )
                            if hydrated_by_ord and used_bytes + actual_bytes > max_bytes:
                                break
                            chosen_ords.append(o)
                            chosen_tid_by_ord[o] = pub_tid
                            hydrated_by_ord[o] = turn_obj
                            used_bytes += actual_bytes

                    # Compute remaining & partial efficiently (O(1) when no rewinds/tip!).
                    if before is not None:
                        chosen_ords.reverse()
                        first_chosen = chosen_ords[0] if chosen_ords else end_ord
                        if not rewinds and tip_row_seq is None:
                            remaining = first_chosen
                            total_active = turn_count
                        else:
                            remaining = sum(
                                1 for o in range(first_chosen)
                                if (pair := _turn_ord_info(o))[0] is not None and _is_turn_active(*pair)
                            )
                            total_active = remaining + len(chosen_ords) + sum(
                                1 for o in range((chosen_ords[-1] + 1) if chosen_ords else end_ord, turn_count)
                                if (pair := _turn_ord_info(o))[0] is not None and _is_turn_active(*pair)
                            )
                    else:
                        after_last = (chosen_ords[-1] + 1) if chosen_ords else start_ord
                        if not rewinds and tip_row_seq is None:
                            remaining = max(0, turn_count - after_last)
                            total_active = turn_count
                        else:
                            remaining = sum(
                                1 for o in range(after_last, turn_count)
                                if (pair := _turn_ord_info(o))[0] is not None and _is_turn_active(*pair)
                            )
                            total_active = remaining + len(chosen_ords) + sum(
                                1 for o in range(chosen_ords[0] if chosen_ords else start_ord)
                                if (pair := _turn_ord_info(o))[0] is not None and _is_turn_active(*pair)
                            )

                    # Compute effective tip label (actual newest active row when tip was None or unknown).
                    effective_tip = resolved_tip_label
                    if effective_tip is None:
                        for o in range(turn_count - 1, -1, -1):
                            tid, drseq = _turn_ord_info(o)
                            if tid is None or not _is_turn_active(tid, drseq):
                                continue
                            tr_recs = idx.get_all(normalized_index.turn_rows_key(native_id, tid))
                            for tr in reversed(tr_recs):
                                rname, rs = tr['row'], tr.get('rs', 0)
                                if not _is_row_abandoned(
                                        rname, rs, None, False, rewinds,
                                        written_ord=tr.get('wo'),
                                        session_ord=(
                                            tr.get('so') if tr.get('so') is not None
                                            else _row_session_ord(idx, native_id, rname)
                                        ),
                                ):
                                    effective_tip = rname
                                    break
                            if effective_tip is not None:
                                break
                finally:
                    if log_fd >= 0:
                        os.close(log_fd)

    page_turns = tuple(hydrated_by_ord[o] for o in chosen_ords if o in hydrated_by_ord)
    if chosen_ords:
        next_cursor = _pack_norm_cursor(
            snapshot.universe_id, session.agent_id, selected_generation,
            turn_id=chosen_tid_by_ord[chosen_ords[-1]], edge='after',
            conv_id=conv_id, converted=is_converted,
        )
        prev_cursor = _pack_norm_cursor(
            snapshot.universe_id, session.agent_id, selected_generation,
            turn_id=chosen_tid_by_ord[chosen_ords[0]], edge='before',
            conv_id=conv_id, converted=is_converted,
        )
    else:
        next_cursor = prev_cursor = after or before or start_cursor

    envelope = nt.NormalizedTranscript(
        turns=page_turns,
        schema_version=position.get('schema_version', nt.SCHEMA_VERSION),
        catalog_version=position.get('catalog_version', nt.CATALOG_VERSION),
        partial=len(chosen_ords) < total_active,
        session_id=session.native_id,
        generation=selected_generation,
        cwd=sess_pos.get('cwd') if sess_pos.get('cwd') is not None else session.workspace,
        title=sess_pos.get('title'),
        system=sess_pos.get('system'),
        tip=effective_tip,
        gap=sess_pos.get('gap'),
        summary=sess_pos.get('summary'),
        lost=tuple(sess_pos.get('lost') or ()),
    )
    snapshot.reader.check()
    return NormalizedTranscriptPage(
        transcript=envelope,
        next=next_cursor,
        previous=prev_cursor,
        at_end=remaining == 0,
        generation=selected_generation,
        remaining=remaining,
    )


# ---------------------------------------------------------------------------
# Entry point: read_stored
# ---------------------------------------------------------------------------


def _record_written_native_read(
    agent_dir: Path,
    conv_id: str,
    harness: str,
    native_id: str,
    *,
    reader=None,
) -> None:
    """Commit one durable native-read proof record after a verified nonempty view read of a written session."""
    with _store_lock(agent_dir, create=False, blocking=False, reader=reader) as store_fd:
        if store_fd is None:
            return
        with _conv_handle(store_fd, conv_id, create=False) as conv_fd:
            if conv_fd is None:
                return
            position = _load_position(conv_fd, conv_id, reader=reader)
            sess_pos = _session_entry(position, harness, native_id)
            if sess_pos is None or sess_pos.get('written_through') is None or sess_pos.get('unresolved'):
                return
            idx = normalized_index.open_index(
                conv_fd, position['log_gen'], position['log_offset'], writable=True, reader=reader)
            try:
                if idx.get_all(normalized_index.native_read_key(native_id)):
                    return
                rec = {'op': 'meta', 'native_id': native_id, 'native_read': True}
                new_offset, _ = _append_log_records(conv_fd, position['log_offset'], [rec])
                position['log_offset'] = new_offset
                _save_position(conv_fd, position)
                pair = [(normalized_index.native_read_key(native_id), {'k': 'nr'})]
                if idx.needs_grow(1):
                    next_tier = next((t for t in normalized_index._BUCKET_TIERS if t > idx.num_buckets),
                                     normalized_index._BUCKET_TIERS[-1])
                    idx.close()
                    idx = normalized_index.rebuild_index(
                        conv_fd, position['log_gen'], new_offset, min_buckets=next_tier, reader=reader)
                else:
                    idx.append_batch(pair, new_offset)
            finally:
                idx.close()


def _lookup_stored_session_state(
    agent_dir: Path,
    harness: str,
    native_id: str | None,
    reader=None,
) -> tuple[str | None, bool, bool]:
    """Return `(conv_id, has_native_watermark, is_unresolved)` for `(harness, native_id)` without mutating."""
    if not native_id:
        return None, False, False
    with _store_lock(agent_dir, create=False, reader=reader) as store_fd:
        if store_fd is None:
            return None, False, False
        reg = _load_registry(store_fd, reader=reader)
        conv_id = _find_conversation_by_native_id(reg, harness, native_id)
        if conv_id is None:
            return None, False, False
        with _conv_handle(store_fd, conv_id, create=False) as conv_fd:
            if conv_fd is None:
                return conv_id, False, False
            pos = _load_position(conv_fd, conv_id, reader=reader)
            sess_pos = _session_entry(pos, harness, native_id)
            has_watermark = False
            if pos['log_offset'] > 0:
                with normalized_index.open_index(
                        conv_fd, pos['log_gen'], pos['log_offset'], writable=False, reader=reader) as idx:
                    has_watermark = bool(idx.get_all(normalized_index.native_read_key(native_id)))
            return conv_id, has_watermark, bool(sess_pos and sess_pos.get('unresolved'))


def _allows_store_fallback(
    error: transcripts.Unavailable,
    *,
    is_earlier_generation: bool,
    current_proven_gone: bool = False,
) -> bool:
    """Whether `read_stored` may fall back to stored history after `error`."""
    if error.state != 'unavailable':
        return False
    absent = getattr(error, 'native_absent', None)
    if absent is False:
        return False
    # A view that isn't written yet says so by its class: its public `retry` stays False.
    pending = error.retry or isinstance(error, transcripts._PendingTranscript)
    if not pending:
        return is_earlier_generation or absent is True
    return absent is True and (is_earlier_generation or current_proven_gone)


def _legacy_store_gone_error(agent_dir: Path, harness: str, native_id: str) -> transcripts.Unavailable:
    """Delegate legacy-store error wording to `store_migration` lazily (only when `normalized/` exists)."""
    try:
        from . import store_migration
    except ImportError:
        return transcripts.Unavailable(
            _LEGACY_STORE_GONE_MESSAGE, state='unavailable', retry=False, native_absent=True,
        )
    return store_migration.legacy_store_gone_error(agent_dir, harness, native_id)


def _is_pending_fresh_launch(agent_dir: Path) -> bool:
    """Bounded, fail-silent, O_NOFOLLOW check whether `properties.json` marks a pending fresh launch."""
    fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        fd = os.open(os.fspath(agent_dir / 'properties.json'), flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_LEGACY_REGISTRY_BYTES:
            return False
        raw = os.read(fd, _MAX_LEGACY_REGISTRY_BYTES + 1)
        if len(raw) > _MAX_LEGACY_REGISTRY_BYTES:
            return False
        data = json.loads(raw.decode('utf-8'))
        return isinstance(data, Mapping) and data.get('native_fresh_pending') is True
    except Exception:
        return False
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)


def _legacy_store_gone_error_if_any(
    agent_dir: Path,
    harness: str,
    native_id: str,
    *,
    pending: bool = False,
) -> transcripts.Unavailable | None:
    """Return a legacy-store error when `normalized/` holds `native_id` or cannot be read."""
    state = _legacy_store_has_session(agent_dir, harness, native_id)
    if state == 'found':
        return _legacy_store_gone_error(agent_dir, harness, native_id)
    if state == 'damaged':
        if pending and _is_pending_fresh_launch(agent_dir):
            return None
        if pending:
            return transcripts.Retry(_LEGACY_STORE_WILDCARD_PENDING_MESSAGE, native_absent=True)
        return transcripts.Unavailable(
            _LEGACY_STORE_WILDCARD_UNAVAILABLE_MESSAGE, state='unavailable', retry=False, native_absent=True,
        )
    return None


def _legacy_store_has_session(agent_dir: Path, harness: str, native_id: str) -> str:
    """Bounded, fail-silent, O_NOFOLLOW probe of legacy `normalized/conversations.json`: `'found'`, `'damaged'`, or `'absent'`."""
    if not isinstance(native_id, str) or not native_id:
        return 'absent'
    dir_fd = -1
    file_fd = -1
    try:
        dir_flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0)
        try:
            dir_fd = os.open(os.fspath(agent_dir / _LEGACY_STORE_DIR), dir_flags)
        except FileNotFoundError:
            return 'absent'
        try:
            file_fd = os.open(
                'conversations.json',
                os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0),
                dir_fd=dir_fd,
            )
        except FileNotFoundError:
            return 'absent'
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_LEGACY_REGISTRY_BYTES:
            return 'damaged'
        chunks: list[bytes] = []
        total = 0
        while total <= _MAX_LEGACY_REGISTRY_BYTES:
            chunk = os.read(file_fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > _MAX_LEGACY_REGISTRY_BYTES:
            return 'damaged'
        data = json.loads(b''.join(chunks).decode('utf-8'))
        if not isinstance(data, Mapping) or data.get('schema') != 1:
            return 'damaged'
        sessions = data.get('sessions')
        if not isinstance(sessions, Mapping) or any(
            not isinstance(key, str) or ':' not in key or not isinstance(val, str) or not val
            for key, val in sessions.items()
        ):
            return 'damaged'
        direct = sessions.get(_session_key(harness, native_id))
        if isinstance(direct, str) and direct:
            return 'found'
        if any(key.partition(':')[2] == native_id for key in sessions):
            return 'found'
        return 'absent'
    except Exception:
        return 'damaged'
    finally:
        if file_fd >= 0:
            with suppress(OSError):
                os.close(file_fd)
        if dir_fd >= 0:
            with suppress(OSError):
                os.close(dir_fd)


def read_stored(
    root: Path,
    directory: Path,
    *,
    after: str | None = None,
    before: str | None = None,
    limit: int = 50,
    max_bytes: int = transcripts.DEFAULT_BYTES,
    tip: str | None = None,
    generation: str | None = None,
    include_media: bool = True,
    snapshot=None,
):
    """Catch up and serve a bounded, whole-turn page from state/agents/UUID/normalized-2/.

    Uses the adapter's TranscriptView/normalization_view as the single source of truth for
    history, tip, gap, summary, cursors and divergence when native storage is readable;
    falls back to the store's own per-session history when native storage has been deleted.
    """
    from . import normalization

    if type(limit) is not int or not 1 <= limit <= transcripts.MAX_TURNS:
        raise ValueError(f'Transcript turn limit must be between 1 and {transcripts.MAX_TURNS}')
    if type(max_bytes) is not int or not 1024 <= max_bytes <= transcripts.MAX_BYTES:
        raise ValueError(f'Transcript byte limit must be between 1024 and {transcripts.MAX_BYTES}')
    if after is not None and before is not None:
        raise ValueError('Use either after or before, not both')
    if tip is not None and (not isinstance(tip, str) or not tip):
        raise ValueError('Transcript tip must be a non-empty row ref or turn id')

    snapshot = snapshot or transcripts._snapshot(root, directory, allow_navigation=generation is not None)
    if before is None and tip is None and normalization._is_current_in_turn(snapshot.directory, generation, snapshot):
        raise transcripts.Retry(
            'The agent is in a turn; retry when it finishes or pass an explicit end (before or tip)',
            in_turn=True,
        )

    session = transcripts._selected_session(snapshot, generation)
    selected_generation = transcripts._generation(session)
    if generation is not None and selected_generation != generation:
        raise transcripts.Unavailable('Unknown transcript generation')

    # Reject legacy v1 stored-row cursors before sync/dispatch so unresolved direct fallback and
    # cold/absent native files also validate scope/generation and return Changed('rewritten', None).
    cursor_arg = before if before is not None else after
    if isinstance(cursor_arg, str):
        _reject_legacy_cursor_if_v1(
            cursor_arg, snapshot.universe_id, session.agent_id, selected_generation,
            explicit_generation=generation is not None,
            replaced_resume=transcripts._pack(
                transcripts.CURSOR_PREFIX,
                {
                    'u': snapshot.universe_id,
                    'a': session.agent_id,
                    'g': selected_generation,
                    'p': None,
                    'r': None,
                    'h': True,
                    's': 'after',
                    'b': 'start',
                },
            ),
        )

    adapter = snapshot.adapter
    harness = getattr(adapter, 'family', None) or getattr(adapter, 'name', session.harness)

    # Full catch-up in committed chunks before reading so a long first sync makes resumable progress.
    # Fall back to stored data ONLY when an earlier generation's native conversation is unavailable (gone),
    # never on provider/store errors or for the current live conversation.
    is_earlier_generation = generation is not None and session.native_id != snapshot.session.native_id

    def _raise_unfallbackable(error: transcripts.Unavailable, *, absent: bool | None, proven_stopped: bool):
        # An earlier generation or a launch proven stopped will never write a missing native file,
        # and a terminal error or explicit native_absent=False is never a pending write:
        # refuse fallback without returning a permanent Retry(retry=True).
        pending_err = error.retry or isinstance(error, transcripts._PendingTranscript)
        if isinstance(error, transcripts._PendingTranscript):
            if (error.state == 'unavailable' and absent is not False
                    and not is_earlier_generation and not proven_stopped):
                raise transcripts.Retry(str(error), native_absent=absent) from None
            raise transcripts.Unavailable(str(error), state=error.state, native_absent=absent) from None
        if pending_err and (is_earlier_generation or proven_stopped):
            raise transcripts.Unavailable(str(error), state=error.state, native_absent=absent) from None
        raise error

    conv_id: str | None = None
    converted_flag: list[bool] = []
    try:
        conv_id, _ = sync_session(
            snapshot.root, snapshot.directory, adapter, session,
            generation=selected_generation, reader=snapshot.reader, blocking=True,
            max_rows=_READ_SYNC_BATCH_ROWS, _converted_out=converted_flag,
        )
    except transcripts.Unavailable as error:
        absent = getattr(error, 'native_absent', None)
        pending = error.retry or isinstance(error, transcripts._PendingTranscript)
        # Fast-reject errors that prohibit fallback BEFORE touching the store lock or index.
        if error.state != 'unavailable' or absent is False:
            raise
        if pending and absent is not True:
            raise
        if not is_earlier_generation and not pending and absent is not True:
            raise
        proven_stopped = (
            not is_earlier_generation
            and pending
            and normalization._is_launch_proven_stopped(snapshot.directory, snapshot)
        )
        if not is_earlier_generation and pending and not proven_stopped:
            existing_conv_id, _, _ = _lookup_stored_session_state(
                snapshot.directory, harness, session.native_id, snapshot.reader)
            if existing_conv_id is None and absent is True:
                legacy_err = _legacy_store_gone_error_if_any(
                    snapshot.directory, harness, session.native_id, pending=True)
                if legacy_err is not None:
                    raise legacy_err from None
            raise
        existing_conv_id, has_watermark, _ = _lookup_stored_session_state(
            snapshot.directory, harness, session.native_id, snapshot.reader)
        if existing_conv_id is None and absent is True:
            legacy_err = _legacy_store_gone_error_if_any(
                snapshot.directory, harness, session.native_id, pending=False)
            if legacy_err is not None:
                raise legacy_err from None
        current_proven_gone = (
            not is_earlier_generation
            and absent is True
            and (not pending or has_watermark)
        )
        if not _allows_store_fallback(
            error, is_earlier_generation=is_earlier_generation, current_proven_gone=current_proven_gone,
        ):
            _raise_unfallbackable(error, absent=absent, proven_stopped=proven_stopped)
        conv_id = existing_conv_id
        if conv_id is None:
            _raise_unfallbackable(error, absent=absent, proven_stopped=proven_stopped)

    if conv_id is None:
        raise transcripts.Unavailable('No stored normalized transcript is available')

    if converted_flag:
        return _read_store_only(
            snapshot, session, selected_generation, conv_id,
            explicit_generation=generation is not None,
            after=after, before=before, limit=limit, max_bytes=max_bytes,
            tip=tip, include_media=include_media,
        )

    # Primary path: ask the adapter's transcript_view / normalization_view for the history.
    has_view = (
        native.adapter_hook(adapter, 'normalization_view') is not None
        or native.adapter_hook(adapter, 'transcript_view') is not None
    )
    if has_view:
        try:
            loaded = transcripts._load(
                root, directory, generation=generation, tip=tip, snapshot=snapshot, for_normalization=True,
            )
        except transcripts.Unavailable as error:
            absent = getattr(error, 'native_absent', None)
            pending = error.retry or isinstance(error, transcripts._PendingTranscript)
            # Fast-reject errors that prohibit fallback BEFORE touching the store lock or index.
            if (error.state != 'unavailable' or absent is False
                    or (pending and absent is not True)
                    or (not is_earlier_generation and not pending and absent is not True)):
                if isinstance(error, transcripts._PendingTranscript):
                    stopped_pending = (
                        not is_earlier_generation
                        and error.state == 'unavailable'
                        and absent is not False
                        and normalization._is_launch_proven_stopped(snapshot.directory, snapshot)
                    )
                    _raise_unfallbackable(error, absent=absent, proven_stopped=stopped_pending)
                raise
            proven_stopped = False
            current_proven_gone = False
            if not is_earlier_generation and pending and absent is True:
                proven_stopped = normalization._is_launch_proven_stopped(snapshot.directory, snapshot)
                if proven_stopped:
                    _, has_watermark, _ = _lookup_stored_session_state(
                        snapshot.directory, harness, session.native_id, snapshot.reader)
                    current_proven_gone = has_watermark
            if not _allows_store_fallback(
                error, is_earlier_generation=is_earlier_generation, current_proven_gone=current_proven_gone,
            ):
                _raise_unfallbackable(error, absent=absent, proven_stopped=proven_stopped)
            loaded = None
        if loaded is not None:
            _, has_watermark, is_unresolved = _lookup_stored_session_state(
                snapshot.directory, harness, session.native_id, snapshot.reader)
            if is_unresolved:
                if native.adapter_hook(adapter, 'to_normalized') is not None:
                    cursor_arg = before if before is not None else after
                    if isinstance(cursor_arg, str) and cursor_arg.startswith(NORM_CURSOR_PREFIX):
                        _unpack_norm_cursor(
                            cursor_arg, snapshot.universe_id, session.agent_id, selected_generation,
                            explicit_generation=generation is not None, start_cursor=transcripts._cursor(loaded),
                        )
                        raise transcripts.Changed('rewritten', None, selected_generation)
                    return normalization._read_direct(
                        root, directory, after=after, before=before, limit=limit, max_bytes=max_bytes,
                        tip=tip, generation=generation, include_media=include_media,
                        snapshot=snapshot, loaded=loaded,
                    )
                raise transcripts.Unavailable(
                    'The stored transcript could not be matched with the native conversation '
                    'and no direct normalizer is available',
                    state='error',
                )
            page = _read_view_backed(
                loaded, conv_id,
                after=after, before=before, limit=limit, max_bytes=max_bytes,
                tip=tip, include_media=include_media,
            )
            if (not has_watermark and loaded.view.source.state == 'supported'
                    and bool(loaded.view.rows)):
                with suppress(OSError, transcripts.Unavailable):  # the page is whole without it, and the next read tries again
                    _record_written_native_read(
                        snapshot.directory, conv_id, harness, session.native_id, reader=snapshot.reader)
            return page

    # Fallback path: native file deleted/unavailable or view-less incremental adapter.
    return _read_store_only(
        snapshot, session, selected_generation, conv_id,
        explicit_generation=generation is not None,
        after=after, before=before, limit=limit, max_bytes=max_bytes,
        tip=tip, include_media=include_media,
    )
