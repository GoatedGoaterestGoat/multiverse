"""Core's per-agent stored normalized transcript under state/agents/UUID/normalized/.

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

All paths under normalized/ are validated (canonical UUIDs and SHA-256 hex digests) and
accessed strictly through directory file descriptors with O_NOFOLLOW and O_NONBLOCK.
"""
from __future__ import annotations

import base64
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any

from ..harnesses.types import (
    NormalizeIncrementalRequest,
    NormalizeIncrementalResult,
    NormalizeWriteResult,
    NormalizedEntryUpdate,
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

STORE_DIR = 'normalized'
STORE_SCHEMA = 1
NORM_CURSOR_PREFIX = 'mv2-norm-v1:'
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
    'end_state', 'end_reason', 'model', 'effort', 'usage', 'native',
})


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
    """Acquire the exclusive lock on normalized/.store.lock and yield the normalized/ directory fd.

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
        'copied_source_offsets': {},
        'state': None,
        'state_file': None,
        'first_row': None,
        'last_row': None,
        'last_row_seq': 0,
        'row_count': 0,
        'turn_count': 0,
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
        sinfo.setdefault('copied_source_offsets', {})
        sinfo.setdefault('state', None)
        sinfo.setdefault('state_file', None)
        sinfo.setdefault('first_row', None)
        sinfo.setdefault('last_row', None)
        sinfo.setdefault('last_row_seq', 0)
        sinfo.setdefault('row_count', 0)
        sinfo.setdefault('turn_count', 0)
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


def _all_known_rows(
    store_fd: int,
    registry: Mapping[str, Any],
    harness: str,
    *,
    reader=None,
) -> tuple[frozenset[str], dict[str, list[tuple[str, str]]]]:
    """Return (known_row_ids, row_id -> [(conv_id, owner_native_id), ...]) across conversations of `harness`."""
    row_owners: dict[str, list[tuple[str, str]]] = {}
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
            owners = normalized_index.list_all_native_rows(conv_fd, pos['log_offset'], reader=reader)
            for row_id, owner_nid in owners.items():
                row_owners.setdefault(row_id, []).append((conv_id, owner_nid))
    return frozenset(row_owners), row_owners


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


def _register_session(registry: dict[str, Any], harness: str, native_id: str, conv_id: str) -> None:
    _require_conv_id(conv_id)
    key = _session_key(harness, native_id)
    registry['sessions'][key] = conv_id
    info = registry['conversations'].setdefault(conv_id, {'created_at': utc_now(), 'sessions': []})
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
        boundary_seq = 0
        turn_id: str | None = None
        written_ord: int | None = None
        cum_row_seq: int | None = None
        seqs: list[int] = []
        by_part: dict[int, int] = {}
        for r in recs:
            k = r.get('k')
            if k == 'row':
                row_seq = r.get('rs', row_seq)
                boundary_seq = r.get('bs', boundary_seq)
                if r.get('t') is not None:
                    turn_id = r['t']
                for s in r.get('seqs') or ():
                    if s not in seqs:
                        seqs.append(s)
            elif k == 'e':
                if row_seq is None:
                    row_seq = r.get('rs', 0)
                if r.get('t') is not None:
                    turn_id = r['t']
                s = r.get('seq')
                if s is not None:
                    if s not in seqs:
                        seqs.append(s)
                    by_part[r.get('p', 0)] = s
                    boundary_seq = max(boundary_seq, s)
            elif k == 'w':
                if row_seq is None and r.get('src_rs') is not None:
                    row_seq = r['src_rs']
                elif r.get('src_rs') is not None:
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
                if row_seq is None and r.get('rs') is not None:
                    row_seq = r['rs']
                if r.get('t') is not None and turn_id is None:
                    turn_id = r['t']
                # Follow alias to populate seqs/by_part for updates on copied/rotated rows.
                target = self._resolve_alias(r['to_nid'], r['to_row'], visited={(native_id, native_row)})
                if target is not None:
                    if row_seq is None:
                        row_seq = target['row_seq']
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
            'boundary_seq': boundary_seq,
            'turn_id': turn_id,
            'written_ord': written_ord,
            'cum_row_seq': cum_row_seq,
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
    reader=None,
) -> list[dict[str, Any]]:
    """Return rewinds applicable to session `native_id`, hydrating compact log-backed `mode == 'rows'` lists lazily."""
    raw_matches: list[dict[str, Any]] = []
    needs_log = False
    for rw in position.get('rewinds') or ():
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


def _written_ord_for_row(
    idx: normalized_index.HashIndex,
    native_id: str,
    row_id: str,
) -> int | None:
    """Resolve a written-prefix step ordinal for a target native row or its mapped source row."""
    for r in idx.get_all(normalized_index.row_key(native_id, row_id)):
        if r.get('k') == 'w' and r.get('wo') is not None:
            return r['wo']
    for r in idx.get_all(normalized_index.written_src_key(native_id, row_id)):
        if r.get('k') == 'ws' and r.get('wo') is not None:
            return r['wo']
    return None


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
) -> bool:
    if row_id in view_ids:
        return True
    return any(equiv in view_ids for equiv in _equivalent_row_ids(idx, native_id, row_id))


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
        log_items.append(rw_rec)
        compact = {k: v for k, v in rw_rec.items() if k != 'op'}
        position['rewinds'].append(compact)
    else:
        return

    if rewind.cut_by_row is not None:
        position['applied_cuts'].append([session_nid, rewind.cut_by_row])


def _apply_batch(
    conv_fd: int,
    position: dict[str, Any],
    idx: normalized_index.HashIndex,
    harness: str,
    native_id: str,
    result: NormalizeIncrementalResult,
    *,
    matched_owners: Mapping[str, list[tuple[str, str]]] | None = None,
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

    def _resolve_tid(turn_id: str | None) -> str | None:
        if turn_id is None:
            return None
        if turn_id in written_turns:
            return written_turns[turn_id]
        if turn_id in turn_aliases:
            return turn_aliases[turn_id]
        # Scope a new 'preamble' on a continued/written session separately from the prefix's 'preamble'.
        if (turn_id == 'preamble'
                and sess_pos.get('written_from_session') is not None
                and (lookup.get(normalized_index.turn_rows_key(native_id, 'preamble'))
                     or lookup.get(normalized_index.turn_meta_key(native_id, 'preamble')))):
            scoped = f'{native_id}:preamble'
            turn_aliases['preamble'] = scoped
            return scoped
        return turn_id

    with _dir_handle('media', dir_fd=conv_fd, create=True) as media_fd:
        def _owner_in_conv(row_id: str) -> str | None:
            if not matched_owners or row_id not in matched_owners:
                return None
            for cid, nid in matched_owners[row_id]:
                if cid == position['conv_id']:
                    return nid
            return None

        # 0a. Alias matched copied rows (from /branch, --fork-session, etc.) scoped strictly to `native_id`.
        for row_id in result.matched_rows:
            if not isinstance(row_id, str) or not row_id:
                continue
            if lookup.row_info(native_id, row_id) is not None:
                continue
            owner_nid = _owner_in_conv(row_id)
            found = lookup.find_row_anywhere(position, owner_nid or native_id, row_id)
            if found is not None:
                src_nid, src_info = found
                alias_tid = src_info['turn_id']
                if alias_tid:
                    _ensure_session_turn_ord(lookup, position, sess_pos, native_id, alias_tid, log_items, known_turns_in_batch)
                alias_rec = {
                    'op': 'alias',
                    'native_id': native_id,
                    'alias_row': row_id,
                    'target_native_id': src_nid,
                    'target_row': row_id,
                    'kind': 'match',
                    'row_seq': src_info['row_seq'],
                    'turn_id': alias_tid,
                }
                log_items.append(alias_rec)
                lookup.add_pending(normalized_index.row_key(native_id, row_id), {
                    'k': 'a', 'to_nid': src_nid, 'to_row': row_id, 'kind': 'match',
                    'rs': src_info['row_seq'], 't': alias_tid,
                })
                if alias_tid:
                    lookup.add_pending(normalized_index.turn_rows_key(native_id, alias_tid), {
                        'k': 'tr', 'row': row_id, 'rs': src_info['row_seq'],
                    })
                if sess_pos['first_row'] is None:
                    sess_pos['first_row'] = row_id
                sess_pos['row_count'] += 1
                copied_from = sess_pos.setdefault('copied_from_sessions', [])
                if src_nid != native_id and src_nid not in copied_from:
                    copied_from.append(src_nid)
                if src_nid != native_id:
                    sess_pos.setdefault('copied_source_offsets', {}).setdefault(src_nid, position['log_offset'])
                if src_info['row_seq'] > sess_pos.get('copied_max_row_seq', 0):
                    sess_pos['copied_max_row_seq'] = src_info['row_seq']
                # Copy compaction metadata if the matched row was a compaction in the source session.
                src_sess = _session_entry(position, harness, src_nid)
                if src_sess is not None:
                    for comp in src_sess.get('compactions') or ():
                        if comp.get('native_row') == row_id:
                            if not any(c.get('seq') == comp.get('seq') for c in sess_pos['compactions']):
                                sess_pos['compactions'].append(dict(comp))

        # Inherit any prior rewinds whose cut_by_row was copied into this session.
        copied = {r for r in result.matched_rows if isinstance(r, str)}
        for rw in list(position['rewinds']) if copied else ():
            cut = rw.get('cut_by_row')
            if (cut in copied and rw.get('session_native_id') != native_id
                    and not _cut_already_applied(position['applied_cuts'], native_id, cut)):
                taken = {**rw, 'session_native_id': native_id}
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
            found = lookup.find_row_anywhere(position, native_id, target_row)
            if found is not None:
                src_nid, src_info = found
                alias_rec = {
                    'op': 'alias',
                    'native_id': native_id,
                    'alias_row': alias_row,
                    'target_native_id': src_nid,
                    'target_row': target_row,
                    'kind': 'rotate',
                    'row_seq': src_info['row_seq'],
                    'turn_id': src_info['turn_id'],
                }
                log_items.append(alias_rec)
                lookup.add_pending(normalized_index.row_key(native_id, alias_row), {
                    'k': 'a', 'to_nid': src_nid, 'to_row': target_row, 'kind': 'rotate',
                    'rs': src_info['row_seq'], 't': src_info['turn_id'],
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
                    cut_rseq = (
                        cut_info['cum_row_seq']
                        if cut_w_ord is not None and cut_info.get('cum_row_seq') is not None
                        else cut_info['row_seq']
                    )
                    src_rewinds = _session_rewinds(position, src_nid, conv_fd=conv_fd, idx=idx, reader=reader)
                    copied_from = sess_pos.setdefault('copied_from_sessions', [])
                    if src_nid != native_id and src_nid not in copied_from:
                        copied_from.append(src_nid)
                    if src_nid != native_id:
                        sess_pos.setdefault('copied_source_offsets', {}).setdefault(src_nid, position['log_offset'])
                    if cut_rseq > sess_pos.get('copied_max_row_seq', 0):
                        sess_pos['copied_max_row_seq'] = cut_rseq
                    for ord_idx in range(src_sess.get('turn_count', 0)):
                        to_recs = lookup.get(normalized_index.turn_ord_key(src_nid, ord_idx))
                        if not to_recs:
                            continue
                        src_tid = to_recs[-1]['t']
                        tr_recs = lookup.get(normalized_index.turn_rows_key(src_nid, src_tid))
                        seen_r: set[str] = set()
                        for tr in tr_recs:
                            rname, rs = tr['row'], tr.get('rs', 0)
                            wo = tr.get('wo')
                            if rname in seen_r:
                                continue
                            if cut_w_ord is not None and wo is not None:
                                if wo > cut_w_ord:
                                    continue
                            elif rs > cut_rseq:
                                continue
                            seen_r.add(rname)
                            if _is_row_abandoned(rname, rs, None, False, src_rewinds, written_ord=wo):
                                continue
                            _ensure_session_turn_ord(
                                lookup, position, sess_pos, native_id, src_tid, log_items, known_turns_in_batch)
                            alias_rec = {
                                'op': 'alias',
                                'native_id': native_id,
                                'alias_row': rname,
                                'target_native_id': src_nid,
                                'target_row': rname,
                                'kind': 'match',
                                'row_seq': rs,
                                'turn_id': src_tid,
                            }
                            log_items.append(alias_rec)
                            lookup.add_pending(normalized_index.row_key(native_id, rname), {
                                'k': 'a', 'to_nid': src_nid, 'to_row': rname, 'kind': 'match',
                                'rs': rs, 't': src_tid,
                            })
                            lookup.add_pending(normalized_index.turn_rows_key(native_id, src_tid), {
                                'k': 'tr', 'row': rname, 'rs': rs,
                            })
                            if sess_pos['first_row'] is None:
                                sess_pos['first_row'] = rname
                            sess_pos['row_count'] += 1
            _apply_rewind(position, lookup, native_id, rewind, log_items, pending_row_rewinds)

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

        # 3. Processed native rows (including zero-entry rows for exact rewind boundaries & row_seq).
        last_row_id = None
        for row in result.rows:
            if not isinstance(row, NormalizedRowRecord) or not isinstance(row.native_row, str) or not row.native_row:
                raise transcripts.Unavailable('The harness returned an invalid normalized row record', state='error')
            row_nid = row.native_id or native_id
            last_row_id = row.native_row
            existing_info = lookup.row_info(row_nid, row.native_row)
            if existing_info is not None and (existing_info['seqs'] or not row.entries):
                continue
            owner_nid = _owner_in_conv(row.native_row) if existing_info is None else None
            if existing_info is None and owner_nid is not None:
                found = lookup.find_row_anywhere(position, owner_nid, row.native_row)
                if found is not None:
                    src_nid, src_info = found
                    alias_tid = src_info['turn_id']
                    if alias_tid:
                        _ensure_session_turn_ord(
                            lookup, position, sess_pos, row_nid, alias_tid, log_items, known_turns_in_batch)
                    alias_rec = {
                        'op': 'alias',
                        'native_id': row_nid,
                        'alias_row': row.native_row,
                        'target_native_id': src_nid,
                        'target_row': row.native_row,
                        'kind': 'match',
                        'row_seq': src_info['row_seq'],
                        'turn_id': alias_tid,
                    }
                    log_items.append(alias_rec)
                    lookup.add_pending(normalized_index.row_key(row_nid, row.native_row), {
                        'k': 'a', 'to_nid': src_nid, 'to_row': row.native_row, 'kind': 'match',
                        'rs': src_info['row_seq'], 't': alias_tid,
                    })
                    if alias_tid:
                        lookup.add_pending(normalized_index.turn_rows_key(row_nid, alias_tid), {
                            'k': 'tr', 'row': row.native_row, 'rs': src_info['row_seq'],
                        })
                    if sess_pos['first_row'] is None:
                        sess_pos['first_row'] = row.native_row
                    sess_pos['row_count'] += 1
                    continue

            resolved_turn = _resolve_tid(row.turn_id) or ('preamble' if row.entries else None)
            if resolved_turn is not None:
                _ensure_session_turn_ord(lookup, position, sess_pos, native_id, resolved_turn, log_items, known_turns_in_batch)
                if row_nid != native_id:
                    _ensure_session_turn_ord(lookup, position, sess_pos, row_nid, resolved_turn, log_items, known_turns_in_batch)
            row_seq = existing_info['row_seq'] if existing_info is not None else position['next_row_seq']
            if existing_info is None:
                position['next_row_seq'] = row_seq + 1
                position['last_row_seq'] = row_seq
                if sess_pos['first_row'] is None:
                    sess_pos['first_row'] = row.native_row
                sess_pos['row_count'] += 1
                sess_pos['last_row_seq'] = row_seq

            emitted_seqs: list[int] = []
            for part_idx, entry in enumerate(row.entries):
                if not isinstance(entry, nt.Entry):
                    raise transcripts.Unavailable('The harness returned a non-Entry normalized item', state='error')
                encoded = _externalize_media(nt.entry_to_data(entry), media_fd)
                seq = position['next_seq']
                position['next_seq'] = seq + 1
                position['last_seq'] = seq
                emitted_seqs.append(seq)
                _record_compaction_summary(sess_pos, row.native_row, seq, row_seq, encoded)
                entry_rec = {
                    'op': 'entry',
                    'seq': seq,
                    'row_seq': row_seq,
                    'turn_id': resolved_turn,
                    'native_id': row_nid,
                    'native_row': row.native_row,
                    'part_index': part_idx,
                    'entry': encoded,
                }
                log_items.append(entry_rec)
                lookup.add_pending(normalized_index.row_key(row_nid, row.native_row), {
                    'k': 'e', 'seq': seq, 'p': part_idx, 'rs': row_seq, 't': resolved_turn,
                })
                if resolved_turn:
                    lookup.add_pending(normalized_index.turn_rows_key(row_nid, resolved_turn), {
                        'k': 'tr', 'row': row.native_row, 'rs': row_seq,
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
            if row.digest is not None:
                row_rec['digest'] = row.digest
            if row.end_offset is not None:
                row_rec['end_offset'] = row.end_offset
            log_items.append(row_rec)
            if resolved_turn and not emitted_seqs:
                lookup.add_pending(normalized_index.turn_rows_key(row_nid, resolved_turn), {'k': 'tr', 'row': row.native_row, 'rs': row_seq})
            lookup.add_pending(normalized_index.row_key(row_nid, row.native_row), {
                'k': 'row', 'rs': row_seq, 't': resolved_turn, 'bs': boundary_seq, 'seqs': emitted_seqs,
            })
            if row_nid != native_id:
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

        def _caused_by_rseq(nid: str, caused_by_row: str | None) -> int | None:
            if caused_by_row is None:
                return None
            found = lookup.find_row_anywhere(position, nid, caused_by_row)
            return found[1]['row_seq'] if found is not None else None

        # 4. Updates, unanswered-only patches, and late insertions to earlier entries.
        for upd in result.updates:
            if not isinstance(upd, NormalizedEntryUpdate) or not isinstance(upd.native_row, str) or not upd.native_row:
                raise transcripts.Unavailable('The harness returned an invalid entry update', state='error')
            upd_nid = upd.native_id or native_id
            part_idx = 0 if upd.part_index is None else upd.part_index
            row_info = lookup.row_info(upd_nid, upd.native_row)
            existing_seq = row_info['by_part'].get(part_idx) if row_info is not None else None
            caused_rseq = _caused_by_rseq(upd_nid, upd.caused_by_row)

            if upd.entry is None:
                if type(upd.unanswered) is not bool:
                    raise transcripts.Unavailable(
                        'Entry update without entry must provide boolean unanswered', state='error')
                if existing_seq is None:
                    continue
                patch_log: dict[str, Any] = {
                    'op': 'patch_unanswered',
                    'seq': existing_seq,
                    'native_id': upd_nid,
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

            if not isinstance(upd.entry, nt.Entry):
                raise transcripts.Unavailable('The harness returned a non-Entry update payload', state='error')
            encoded = _externalize_media(nt.entry_to_data(upd.entry), media_fd)
            if existing_seq is not None:
                _record_compaction_summary(
                    sess_pos, upd.native_row, existing_seq, row_info['row_seq'], encoded)
                upd_log: dict[str, Any] = {
                    'op': 'update',
                    'seq': existing_seq,
                    'native_id': upd_nid,
                    'native_row': upd.native_row,
                    'part_index': part_idx,
                    'entry': encoded,
                }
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
                    'native_row': upd.native_row,
                    'part_index': part_idx,
                    'entry': encoded,
                }
                if upd.caused_by_row is not None:
                    entry_log['caused_by_row'] = upd.caused_by_row
                if caused_rseq is not None:
                    entry_log['caused_by_row_seq'] = caused_rseq
                log_items.append(entry_log)
                lookup.add_pending(normalized_index.row_key(upd_nid, upd.native_row), {
                    'k': 'e', 'seq': seq, 'p': part_idx, 'rs': row_seq, 't': resolved_turn,
                })
                lookup.add_pending(normalized_index.turn_rows_key(upd_nid, resolved_turn), {
                    'k': 'tr', 'row': upd.native_row, 'rs': row_seq,
                })

        # 5. Turn metadata declarations / patches.
        for tmeta in result.turns:
            if not isinstance(tmeta, NormalizedTurnMeta) or not isinstance(tmeta.id, str) or not tmeta.id:
                raise transcripts.Unavailable('The harness returned invalid turn metadata', state='error')
            t_nid = tmeta.native_id or native_id
            tid = _resolve_tid(tmeta.id) or tmeta.id
            declared_rseq = _ensure_session_turn_ord(
                lookup, position, sess_pos, native_id, tid, log_items, known_turns_in_batch, allocate_rseq=True)
            rows_key = normalized_index.turn_rows_key(native_id, tid)
            mine = [r['rs'] for r in lookup.pending.get(rows_key, ())] or [r['rs'] for r in lookup.idx.get_all(rows_key)[-1:]]
            meta_rseq = min(mine) if mine else (declared_rseq if declared_rseq is not None else position['last_row_seq'])
            item: dict[str, Any] = {'op': 'turn', 'native_id': native_id, 'turn_id': tid,
                                    'row_seq': meta_rseq}
            if tmeta.clear:
                invalid = [f for f in tmeta.clear if f not in _CLEARABLE_TURN_FIELDS]
                if invalid:
                    raise transcripts.Unavailable(f'Invalid NormalizedTurnMeta.clear fields: {invalid}', state='error')
                item['clear'] = list(tmeta.clear)
            for field_name in ('kind', 'source', 'source_harness', 'source_format', 'started_at', 'ended_at',
                               'in_context', 'end_state', 'end_reason', 'model', 'effort'):
                val = getattr(tmeta, field_name)
                if val is not None:
                    item[field_name] = val
            if tmeta.usage is not None:
                item['usage'] = nt.to_data(tmeta.usage)
            if tmeta.native is not None:
                item['native'] = nt.to_data(tmeta.native)
            if tmeta.caused_by_row is not None:
                item['caused_by_row'] = tmeta.caused_by_row
                caused_rseq = _caused_by_rseq(t_nid, tmeta.caused_by_row)
                if caused_rseq is not None:
                    item['caused_by_row_seq'] = caused_rseq
            log_items.append(item)

    # 6. Update session watermark & persist adapter JSON-safe state in its own crash-safe file.
    old_state_file: str | None = None
    if result.state is not None:
        _, old_state_file = _prepare_session_state(conv_fd, sess_pos, result.state)
    if last_row_id is not None:
        sess_pos['last_row'] = last_row_id
    sess_pos['unresolved'] = bool(result.unresolved)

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
    changed = bool(log_items) or result.state is not None or bool(result.matched_rows) or bool(result.row_aliases) or bool(result.unresolved)
    position['log_offset'] = new_offset
    _save_position(conv_fd, position)
    _cleanup_old_state_file(conv_fd, position, old_state_file)

    if spans:
        index_pairs: list[tuple[str, dict[str, Any]]] = []
        for rec, off, length in spans:
            index_pairs.extend(normalized_index.index_entries_for_log_record(rec, off, length))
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
    _visited: set[tuple[str, str]] | None = None,
) -> tuple[list[_LoadedEntry], str | None, int | None]:
    """Load and fold all entries for ONE `(native_id, native_row)` using O(1) index lookups and os.pread."""
    committed_offset = idx.log_offset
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
        elif k == 'w':
            written_links.append(r)
            if r.get('t') is not None and found_turn_id is None:
                found_turn_id = r['t']
            if r.get('src_rs') is not None:
                found_row_seq = max(found_row_seq or 0, r['src_rs'])

    def _apply_updates_to_entry(entry_dict: dict[str, Any], seq: int, part_idx: int, extra_updates: list[dict[str, Any]]) -> dict[str, Any]:
        # Combine updates indexed by seq (includes updates from aliases/written sessions) and local row updates.
        seq_recs = idx.get_all(normalized_index.seq_key(seq))
        all_upds: list[dict[str, Any]] = [u for u in seq_recs if u.get('k') in ('u', 'pu')]
        seen_offs = {u['o'] for u in all_upds}
        for u in extra_updates:
            if u.get('p', 0) == part_idx and u['o'] not in seen_offs:
                all_upds.append(u)
                seen_offs.add(u['o'])
        all_upds.sort(key=lambda u: u['o'])
        cur = entry_dict
        for u in all_upds:
            if not is_cause_active(u.get('cb'), u.get('cbrs')):
                continue
            log_rec = normalized_index.read_log_record_at(
                log_fd, u['o'], u['l'], committed_offset=committed_offset, index=idx)
            if log_rec['op'] == 'update':
                cur = dict(log_rec['entry'])
            elif log_rec['op'] == 'patch_unanswered':
                if cur.get('kind') == 'tool_call' and isinstance(cur.get('body'), dict):
                    body = dict(cur['body'])
                    body['unanswered'] = bool(log_rec['unanswered'])
                    cur = {**cur, 'body': body}
        return cur

    # 1. Direct entries on this row.
    for er in entry_recs:
        seq = er['seq']
        if seen_seqs is not None and seq in seen_seqs:
            continue
        rseq = er.get('rs', seq)
        if not is_cause_active(er.get('cb'), er.get('cbrs')):
            continue
        if branch_filter is not None:
            is_ab = not branch_filter(native_row, rseq, seq, bool(er.get('ab', False)))
        else:
            is_ab = _is_row_abandoned(native_row, rseq, seq, bool(er.get('ab', False)), rewinds)
        if is_ab and not include_abandoned:
            continue
        base = dict(normalized_index.read_log_record_at(
            log_fd, er['o'], er['l'], committed_offset=committed_offset, index=idx)['entry'])
        data = _apply_updates_to_entry(base, seq, er.get('p', 0), local_updates)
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
        ))

    # 2. Aliased rows (forks / Antigravity double-rewind rotation).
    for al in aliases:
        sub_entries, sub_tid, sub_rseq = _load_entries_for_row(
            idx, log_fd, al['to_nid'], al['to_row'],
            is_cause_active=is_cause_active,
            rewinds=rewinds,
            include_abandoned=include_abandoned,
            branch_filter=branch_filter,
            seen_seqs=seen_seqs,
            _visited=visited,
        )
        if found_turn_id is None:
            found_turn_id = sub_tid
        if found_row_seq is None:
            found_row_seq = sub_rseq
        for se in sub_entries:
            # Apply any updates attached specifically to the alias row.
            updated = _apply_updates_to_entry(se.data, se.seq, se.part_index, local_updates) if local_updates else se.data
            entries_out.append(_LoadedEntry(
                seq=se.seq,
                row_seq=se.row_seq,
                turn_id=found_turn_id or se.turn_id,
                native_id=se.native_id,
                native_row=native_row,
                part_index=se.part_index,
                data=updated,
                abandoned=se.abandoned,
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
                is_ab = _is_row_abandoned(native_row, rseq, src_seq, False, rewinds, written_ord=w_ord)
            if is_ab and not include_abandoned:
                continue
            base = dict(normalized_index.read_log_record_at(
                log_fd, base_srec['o'], base_srec['l'], committed_offset=committed_offset, index=idx)['entry'])
            data = _apply_updates_to_entry(base, src_seq, base_srec.get('p', 0), local_updates)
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
            ))

    entries_out.sort(key=lambda e: (e.row_seq, e.part_index, e.seq))
    return entries_out, found_turn_id, found_row_seq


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


def _load_turn_meta(
    idx: normalized_index.HashIndex,
    log_fd: int,
    native_id: str,
    turn_id: str,
    *,
    is_cause_active,
    rewinds: list[dict[str, Any]] = (),
    fallback_native_id: str | None = None,
    copied_from_sessions: tuple[str, ...] | list[str] = (),
    copied_max_row_seq: int | None = None,
    copied_source_offsets: Mapping[str, int] = (),
    active_entry_rseqs: tuple[int, ...] | list[int] = (),
) -> dict[str, Any]:
    """Load and fold turn metadata patches for ONE `(native_id, turn_id)` in O(1)."""
    recs = list(idx.get_all(normalized_index.turn_meta_key(native_id, turn_id)))
    seen = {r['o'] for r in recs}
    if fallback_native_id and fallback_native_id != native_id:
        for r in idx.get_all(normalized_index.turn_meta_key(fallback_native_id, turn_id)):
            if r['o'] not in seen:
                recs.append(r)
                seen.add(r['o'])
    turn_alias_cutoff: dict[str, int] = {}
    if copied_from_sessions:
        for tr in idx.get_all(normalized_index.turn_rows_key(native_id, turn_id)):
            to_nid = tr.get('to_nid')
            alias_off = tr.get('o')
            if isinstance(to_nid, str) and isinstance(alias_off, int):
                prev_off = turn_alias_cutoff.get(to_nid)
                if prev_off is None or alias_off > prev_off:
                    turn_alias_cutoff[to_nid] = alias_off
    for src_nid in copied_from_sessions:
        if not src_nid or src_nid == native_id or src_nid == fallback_native_id:
            continue
        if src_nid in turn_alias_cutoff:
            src_cutoff = turn_alias_cutoff[src_nid]
        elif isinstance(copied_source_offsets, Mapping):
            src_cutoff = copied_source_offsets.get(src_nid)
        else:
            src_cutoff = None
        for r in idx.get_all(normalized_index.turn_meta_key(src_nid, turn_id)):
            if r['o'] in seen:
                continue
            if src_cutoff is not None and r['o'] >= src_cutoff:
                continue
            cb = r.get('cb')
            if cb is not None:
                if not idx.get_all(normalized_index.row_key(native_id, cb)):
                    continue
            elif copied_max_row_seq is not None and r.get('rs') is not None and r['rs'] > copied_max_row_seq:
                continue
            recs.append(r)
            seen.add(r['o'])
    if len(recs) > 1:
        recs.sort(key=lambda r: r['o'])
    meta: dict[str, Any] = {}
    for r in recs:
        if not is_cause_active(r.get('cb'), r.get('cbrs')):
            continue
        if r.get('cb') is None and r.get('rs') is not None and rewinds:
            if _is_turn_meta_abandoned(r['rs'], rewinds, active_entry_rseqs):
                continue
        rec = normalized_index.read_log_record_at(
            log_fd, r['o'], r['l'], committed_offset=idx.log_offset, index=idx)
        for field_name in rec.get('clear') or ():
            meta.pop(field_name, None)
        for key, val in rec.items():
            if key not in ('op', 'native_id', 'turn_id', 'row_seq', 'clear', 'caused_by_row', 'caused_by_row_seq'):
                meta[key] = val
    return meta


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
    covered_refs: set[str] | None = None,
    cursor_scope: tuple[str, str, str] | None = None,
    view_history_row_ids: set[str] | None = None,
    view_all_row_ids: set[str] | None = None,
    reader=None,
) -> tuple[Any, int]:
    from .. import normalized_transcript as nt

    byte_counter = [0]
    entries = []
    has_compaction_bounds = context_boundary_row_seq is not None or bool(covered_refs)
    for pos, item in enumerate(entries_loaded):
        if reader is not None:
            reader.check()
        data = dict(item.data)
        data['abandoned'] = item.abandoned
        if entry_cursors is not None and pos < len(entry_cursors) and entry_cursors[pos]:
            data['cursor'] = entry_cursors[pos]
        elif cursor_scope is not None and not data.get('cursor'):
            data['cursor'] = _fallback_entry_cursor(*cursor_scope, item, turn_id)
        if entry_in_context is not None and pos < len(entry_in_context):
            data['in_context'] = entry_in_context[pos]
        elif has_compaction_bounds:
            out_of_ctx = (
                (context_boundary_row_seq is not None and item.row_seq < context_boundary_row_seq)
                or (bool(covered_refs) and (item.native_row in covered_refs or data.get('ref') in covered_refs))
            )
            data['in_context'] = not out_of_ctx
        if (data.get('kind') == 'compaction' and isinstance(data.get('body'), dict)
                and (rewinds or view_all_row_ids is not None)):
            body = dict(data['body'])
            raw_kept = list(body.get('kept') or ())
            new_kept = []
            for kidx, kept_item in enumerate(raw_kept):
                if not isinstance(kept_item, dict):
                    continue
                kref = kept_item.get('ref') if isinstance(kept_item.get('ref'), str) else None
                if view_all_row_ids is not None and view_history_row_ids is not None and kref is not None:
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


def _fallback_entry_cursor(universe_id: str, agent_id: str, generation: str, item: _LoadedEntry, turn_id: str) -> str:
    return transcripts._pack(transcripts.CURSOR_PREFIX, {
        'u': universe_id,
        'a': agent_id,
        'g': generation,
        'p': f'norm:{item.row_seq}:{item.part_index}',
        'r': item.data.get('ref') or item.native_row or None,
        'h': True,
        's': 'after',
        't': turn_id,
        'e': 'after',
    })


# ---------------------------------------------------------------------------
# Public API: written-session recording & incremental sync
# ---------------------------------------------------------------------------


def _load_session_active_turns_for_write(
    idx: normalized_index.HashIndex,
    log_fd: int,
    position: Mapping[str, Any],
    source_harness: str,
    source_native_id: str,
) -> list[tuple[str, list[_LoadedEntry]]]:
    """Load active turns of `source_native_id` in order to map WrittenRowLinks."""
    sess_pos = _session_entry(position, source_harness, source_native_id)
    if sess_pos is None:
        return []
    rewinds = _session_rewinds(position, source_native_id, log_fd=log_fd, idx=idx)
    has_written_cut = any(rw.get('cut_written_ord') is not None for rw in rewinds)

    def _cause_active(cb_row: str | None, cb_rseq: int | None) -> bool:
        if cb_row is None:
            return True
        cb_wo = _written_ord_for_row(idx, source_native_id, cb_row) if has_written_cut else None
        return not _is_row_abandoned(cb_row, cb_rseq or 0, None, False, rewinds, written_ord=cb_wo)

    active_turns: list[tuple[str, list[_LoadedEntry]]] = []
    seen_seqs: set[int] = set()
    for ord_idx in range(sess_pos.get('turn_count', 0)):
        to_recs = idx.get_all(normalized_index.turn_ord_key(source_native_id, ord_idx))
        if not to_recs:
            continue
        tid = to_recs[-1]['t']
        tr_recs = idx.get_all(normalized_index.turn_rows_key(source_native_id, tid))
        seen_rows: set[str] = set()
        turn_entries: list[_LoadedEntry] = []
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
            turn_entries.extend(loaded)
        turn_entries.sort(key=lambda e: (e.row_seq, e.part_index, e.seq))
        if turn_entries or not tr_recs:
            active_turns.append((tid, turn_entries))
    return active_turns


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
                    active_turns = (
                        _load_session_active_turns_for_write(idx, log_fd, position, source_harness, source_native_id)
                        if log_fd >= 0 else []
                    )
                finally:
                    if log_fd >= 0:
                        os.close(log_fd)

                target_nid = write_result.native_id
                skey = _session_key(target_harness, target_nid)
                target_sess = _new_session_meta(target_harness, target_nid)
                src_sess = _session_entry(position, source_harness, source_native_id)
                if src_sess is not None:
                    target_sess['cwd'] = src_sess.get('cwd')
                    target_sess['title'] = src_sess.get('title')
                    target_sess['system'] = src_sess.get('system')
                    target_sess['lost'] = list(src_sess.get('lost') or ())
                    target_sess['compactions'] = [dict(c) for c in (src_sess.get('compactions') or ())]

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
                linked_seqs: set[int] = set()
                if boundary is not None:
                    for link in boundary.rows:
                        if not isinstance(link, WrittenRowLink) or not link.native_row:
                            raise ValueError('WrittenRowLink.native_row must be a non-empty string')
                        if link.turn_index is not None and 0 <= link.turn_index < len(active_turns):
                            _, active_entries = active_turns[link.turn_index]
                            if link.entry_index is not None and 0 <= link.entry_index < len(active_entries):
                                linked_seqs.add(active_entries[link.entry_index].seq)

                # Emit all active source turns in order, aliasing any unmapped source entries into target_nid.
                for stored_tid, active_entries in active_turns:
                    _emit_turn_ord(stored_tid)
                    for entry_obj in active_entries:
                        if entry_obj.seq not in linked_seqs:
                            log_items.append({
                                'op': 'alias',
                                'native_id': target_nid,
                                'alias_row': entry_obj.native_row,
                                'target_native_id': entry_obj.native_id,
                                'target_row': entry_obj.native_row,
                                'kind': 'match',
                                'row_seq': entry_obj.row_seq,
                                'turn_id': stored_tid,
                            })

                if boundary is not None:
                    seen_written_seqs: set[int] = set()
                    for link in boundary.rows:
                        if link.native_row == boundary.through:
                            through_seen = True
                        matched_turn_id = link.turn_id
                        src_nid = source_native_id
                        src_row: str | None = None
                        src_part: int | None = None
                        src_seq: int | None = None
                        src_rseq: int | None = None
                        if link.turn_index is not None and 0 <= link.turn_index < len(active_turns):
                            stored_tid, active_entries = active_turns[link.turn_index]
                            matched_turn_id = stored_tid
                            if link.entry_index is not None and 0 <= link.entry_index < len(active_entries):
                                entry_obj = active_entries[link.entry_index]
                                src_nid = entry_obj.native_id
                                src_row = entry_obj.native_row
                                src_part = entry_obj.part_index
                                src_rseq = entry_obj.row_seq
                                running_seq = entry_obj.seq
                                running_row_seq = max(running_row_seq, entry_obj.row_seq)
                                # An entry written across multiple native rows follows its first written row.
                                if link.kept_index is not None or entry_obj.seq not in seen_written_seqs:
                                    src_seq = entry_obj.seq
                                    if link.kept_index is None:
                                        seen_written_seqs.add(entry_obj.seq)
                        if matched_turn_id is not None:
                            written_turns[link.native_row] = matched_turn_id
                            _emit_turn_ord(matched_turn_id)
                        w_ord = written_ord_by_row.get(link.native_row)
                        if w_ord is None:
                            w_ord = next_written_ord
                            written_ord_by_row[link.native_row] = w_ord
                            next_written_ord += 1
                        if src_seq is not None and link.kept_index is None:
                            for comp in target_sess.get('compactions') or ():
                                if comp.get('seq') == src_seq:
                                    comp['written_ord'] = w_ord
                        lo = link_order_by_row.get(link.native_row, 0)
                        link_order_by_row[link.native_row] = lo + 1
                        log_items.append({
                            'op': 'written_link',
                            'native_id': target_nid,
                            'native_row': link.native_row,
                            'src_native_id': src_nid,
                            'src_row': src_row,
                            'src_part': src_part,
                            'src_seq': src_seq,
                            'src_row_seq': src_rseq if src_rseq is not None else running_row_seq,
                            'cum_row_seq': running_row_seq,
                            'written_ord': w_ord,
                            'turn_id': matched_turn_id,
                            'kept_index': link.kept_index,
                            'link_order': lo,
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

                old_written_state: str | None = None
                if boundary is not None and boundary.state is not None:
                    _, old_written_state = _prepare_session_state(conv_fd, target_sess, boundary.state)

                target_sess['written_through'] = boundary.through if boundary is not None else None
                target_sess['written_from_session'] = source_native_id
                target_sess['written_turns'] = written_turns
                target_sess['last_row'] = boundary.through if boundary is not None else None
                target_sess['last_row_seq'] = running_row_seq or position['last_row_seq']

                position['sessions'][skey] = target_sess
                new_offset, spans = _append_log_records(conv_fd, position['log_offset'], log_items)
                position['log_offset'] = new_offset
                _register_session(registry, target_harness, target_nid, conv_id)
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
) -> tuple[str | None, bool]:
    """Catch up the stored normalized transcript for `session` using adapter.normalize_incremental().

    Returns (conv_id, changed). Runs under the store lock so concurrent writers serialize cleanly.
    """
    conv_id, changed, _ = sync_session_slice(
        root, agent_dir, adapter, session,
        generation=generation, view=view, reader=reader,
        blocking=blocking, max_rows=max_rows, max_batches=max_batches,
    )
    return conv_id, changed


def _translate_unavailable(error: TranscriptUnavailable) -> transcripts.Unavailable:
    if error.retry and error.state == 'unavailable':
        return transcripts.Retry(error.reason)
    return transcripts.Unavailable(error.reason, retry=error.retry, state=error.state)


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
            return transcripts.Retry(reason)
        return transcripts.Unavailable(reason, state=source.state, retry=source.retry)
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
    env = _build_incremental_env(adapter, session)
    delivered_ids = normalization._delivered_ids(agent_dir, native_id, reader=reader)
    launch_times = normalization._launch_times(agent_dir, reader=reader)

    with _store_lock(agent_dir, create=True, blocking=blocking, reader=reader) as store_fd:
        if reader is not None:
            reader.check()
        registry = _load_registry(store_fd, reader=reader)
        conv_id = _find_conversation_by_native_id(registry, harness, native_id)
        known_rows: frozenset[str] = frozenset()
        row_owners: dict[str, list[tuple[str, str]]] = {}
        prior_state = None
        written_through = None
        position = None

        if conv_id is not None:
            with _conv_handle(store_fd, conv_id, create=True) as conv_fd:
                position = _load_position(conv_fd, conv_id, reader=reader)
                sess_info = position['sessions'].get(_session_key(harness, native_id))
                if isinstance(sess_info, dict):
                    prior_state = _load_session_state(conv_fd, sess_info, reader=reader)
                    written_through = sess_info.get('written_through')
                    if sess_info.get('copy_matching'):
                        owners = normalized_index.list_all_native_rows(conv_fd, position['log_offset'], reader=reader)
                        row_owners = {r: [(conv_id, nid)] for r, nid in owners.items() if nid != native_id}
                        known_rows = frozenset(row_owners)
        else:
            known_rows, row_owners = _all_known_rows(store_fd, registry, harness, reader=reader)

        changed_any = False
        has_more = False
        batches = 0
        registered = conv_id is not None
        pending_batches: list[NormalizeIncrementalResult] = []
        pending_candidates: set[str] | None = None
        while True:
            if reader is not None:
                reader.check()
            req = NormalizeIncrementalRequest(
                session=session,
                view=view,
                generation=generation,
                environment=env,
                delivered_ids=delivered_ids,
                launch_times=launch_times,
                state=prior_state,
                written_through=written_through,
                known_rows=known_rows,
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

            joined_existing = False
            if conv_id is None:
                for rw in res.rewinds:
                    if rw.source_native_id:
                        conv_id = _find_conversation_by_native_id(registry, harness, rw.source_native_id)
                        if conv_id is not None:
                            joined_existing = True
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
                            conv_id = next(iter(pending_candidates))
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
                with _conv_handle(store_fd, conv_id, create=True) as conv_fd:
                    position = _load_position(conv_fd, conv_id, reader=reader)
            elif position is None:
                with _conv_handle(store_fd, conv_id, create=True) as conv_fd:
                    position = _load_position(conv_fd, conv_id, reader=reader)

            to_apply = [*pending_batches, res]
            pending_batches.clear()
            pending_candidates = None
            with _conv_handle(store_fd, conv_id, create=True) as conv_fd:
                idx = normalized_index.open_index(
                    conv_fd, position['log_gen'], position['log_offset'], writable=True, reader=reader)
                changed = False
                try:
                    for batch_res in to_apply:
                        batch_changed, idx = _apply_batch(
                            conv_fd, position, idx, harness, native_id, batch_res,
                            matched_owners=row_owners, view=view, reader=reader,
                        )
                        changed = changed or batch_changed
                finally:
                    idx.close()
                sess_entry = position['sessions'][_session_key(harness, native_id)]
                # Keep copy_matching active across multi-batch copy syncs until has_more becomes False.
                still_matching = bool(res.has_more) and (joined_existing or bool(sess_entry.get('copy_matching')))
                if sess_entry.get('copy_matching') != still_matching:
                    sess_entry['copy_matching'] = still_matching
                    _save_position(conv_fd, position)
            if not registered:
                # Commit registry ONLY after batch 1 succeeded, so an interrupted first copy sync retries cleanly.
                _register_session(registry, harness, native_id, conv_id)
                _save_registry(store_fd, registry)
                registered = True
            if joined_existing and res.has_more:
                # Narrow subsequent batches' known_rows to the resolved conversation only.
                row_owners = {
                    rid: [(c, nid) for c, nid in owners if c == conv_id]
                    for rid, owners in row_owners.items()
                    if any(c == conv_id for c, _ in owners)
                }
                known_rows = frozenset(row_owners)
            changed_any = changed_any or changed
            if res.state is not None:
                prior_state = json.loads(json.dumps(dict(res.state), allow_nan=False))
            else:
                with _conv_handle(store_fd, conv_id, create=False) as st_fd:
                    if st_fd is not None:
                        prior_state = _load_session_state(
                            st_fd, position['sessions'][_session_key(harness, native_id)], reader=reader)
            if not res.has_more:
                known_rows = frozenset()
            batches += 1
            has_more = bool(res.has_more)
            if not has_more or (max_batches is not None and batches >= max_batches):
                break
        return conv_id, changed_any, has_more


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
        if item[0] != 'view':
            continue
        for i in item[2]:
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
    rewinds: list[dict[str, Any]],
    is_cause_active,
    reader=None,
) -> list[tuple[int, str, tuple[str, ...]]]:
    """Rule 2(b): collect (min_row_seq, turn_id, row_names) for non-abandoned vanished turns without reading log.jsonl."""
    first_row = sess_pos.get('first_row')
    if first_row is None or _row_in_view_set(idx, native_id, first_row, all_view_row_ids):
        return []  # O(1) fast path when native storage has not been retention-trimmed
    vanished: list[tuple[int, str, tuple[str, ...]]] = []
    for ord_idx in range(sess_pos.get('turn_count', 0)):
        if reader is not None and ord_idx % _CHECK_STRIDE == 0:
            reader.check()
        to_recs = idx.get_all(normalized_index.turn_ord_key(native_id, ord_idx))
        if not to_recs:
            continue
        tid = to_recs[-1]['t']
        tr_recs = idx.get_all(normalized_index.turn_rows_key(native_id, tid))
        missing_rows = [
            tr['row'] for tr in tr_recs
            if not _row_in_view_set(idx, native_id, tr['row'], all_view_row_ids)
        ]
        if not missing_rows or len(missing_rows) < len(tr_recs):
            continue
        deduped_rows: list[str] = []
        seen_rows: set[str] = set()
        min_rseq: int | None = None
        has_active = False
        for rname in missing_rows:
            if rname in seen_rows:
                continue
            seen_rows.add(rname)
            deduped_rows.append(rname)
            for r in idx.get_all(normalized_index.row_key(native_id, rname)):
                k = r.get('k')
                if k == 'e':
                    rseq = r.get('rs', r.get('seq', 0))
                    if (is_cause_active(r.get('cb'), r.get('cbrs'))
                            and not _is_row_abandoned(rname, rseq, r.get('seq'), bool(r.get('ab', False)), rewinds)):
                        has_active = True
                        min_rseq = rseq if min_rseq is None else min(min_rseq, rseq)
                elif k == 'a':
                    rseq = r.get('rs', 0)
                    if not _is_row_abandoned(rname, rseq, None, False, rewinds):
                        has_active = True
                        min_rseq = rseq if min_rseq is None else min(min_rseq, rseq)
                elif k == 'w' and r.get('ki') is None:
                    rseq = r.get('src_rs', r.get('src_seq', 0))
                    if not _is_row_abandoned(rname, rseq, r.get('src_seq'), False, rewinds, written_ord=r.get('wo')):
                        has_active = True
                        min_rseq = rseq if min_rseq is None else min(min_rseq, rseq)
        if has_active and min_rseq is not None:
            vanished.append((min_rseq, tid, tuple(deduped_rows)))
    vanished.sort(key=lambda item: item[0])
    return vanished


def _group_min_row_seq(
    idx: normalized_index.HashIndex,
    native_id: str,
    view,
    row_indexes: tuple[int, ...],
) -> int | None:
    best: int | None = None
    for i in row_indexes:
        rid = _view_row_id(view, i)
        if rid is None:
            continue
        for r in idx.get_all(normalized_index.row_key(native_id, rid)):
            rs = r.get('rs')
            if rs is None and r.get('k') == 'w':
                rs = r.get('src_rs')
            if isinstance(rs, int):
                best = rs if best is None else min(best, rs)
        if best is not None:
            break
    return best


def _build_combined_view_turns(
    idx: normalized_index.HashIndex,
    native_id: str,
    groups,
    view,
    vanished_specs: list[tuple[int, str, tuple[str, ...]]],
) -> list[tuple[Any, ...]]:
    """Merge vanished stored turns and remaining view turns into one ordered turn list by stored row_seq."""
    combined: list[tuple[Any, ...]] = []
    v_idx = 0
    for turn_item, row_indexes in groups:
        g_rseq = _group_min_row_seq(idx, native_id, view, row_indexes)
        if g_rseq is not None:
            while v_idx < len(vanished_specs) and vanished_specs[v_idx][0] < g_rseq:
                _, vtid, vrows = vanished_specs[v_idx]
                combined.append(('vanished', vtid, vrows))
                v_idx += 1
        combined.append(('view', turn_item, row_indexes))
    while v_idx < len(vanished_specs):
        _, vtid, vrows = vanished_specs[v_idx]
        combined.append(('vanished', vtid, vrows))
        v_idx += 1
    return combined


def _resolve_combined_boundary(
    loaded,
    groups,
    combined: list[tuple[Any, ...]],
    cursor: str | None,
    *,
    before: bool,
) -> int:
    """Resolve `after` / `before` against a combined vanished + view turn list."""
    if cursor is None:
        return len(combined) if before else 0
    if isinstance(cursor, str) and cursor.startswith(NORM_CURSOR_PREFIX):
        start_cursor = _pack_norm_cursor(
            loaded.snapshot.universe_id, loaded.session.agent_id,
            loaded.generation, turn_id=None, edge='start')
        payload = _unpack_norm_cursor(
            cursor, loaded.snapshot.universe_id, loaded.session.agent_id, loaded.generation,
            explicit_generation=loaded.explicit, start_cursor=start_cursor,
        )
        target_tid = payload.get('t')
        if payload.get('e') == 'start' or target_tid is None:
            return len(combined) if before else 0
        for pos, item in enumerate(combined):
            tid = item[1] if item[0] == 'vanished' else item[1].id
            if tid == target_tid:
                return pos if before else pos + 1
        resume = (
            _pack_norm_cursor(loaded.snapshot.universe_id, loaded.session.agent_id,
                              loaded.generation, turn_id=None, edge='after')
            if combined else transcripts._cursor(loaded)
        )
        raise transcripts.Changed('diverged', resume=resume, generation=loaded.generation)
    if isinstance(cursor, str) and not cursor.startswith(transcripts.CURSOR_PREFIX):
        for pos, item in enumerate(combined):
            tid = item[1] if item[0] == 'vanished' else item[1].id
            if tid == cursor:
                return pos if before else pos + 1
        # Fall through to transcripts._turn_boundary for canonical error handling.
        transcripts._turn_boundary(loaded, groups, cursor, before=before)
    view_boundary = transcripts._turn_boundary(loaded, groups, cursor, before=before)
    view_positions = [pos for pos, item in enumerate(combined) if item[0] == 'view']
    if not view_positions:
        return len(combined) if before else 0
    if before:
        if view_boundary >= len(view_positions):
            return len(combined)
        if view_boundary == 0 and isinstance(cursor, str) and cursor.startswith(transcripts.CURSOR_PREFIX):
            try:
                if transcripts._unpack(cursor, transcripts.CURSOR_PREFIX).get('p') is None:
                    return 0
            except ValueError:
                pass
        return view_positions[view_boundary]
    if view_boundary == 0:
        return 0
    if view_boundary >= len(view_positions):
        return view_positions[-1] + 1
    return view_positions[view_boundary - 1] + 1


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
    is_norm_cursor = isinstance(cursor_arg, str) and cursor_arg.startswith(NORM_CURSOR_PREFIX)

    history_row_ids = {
        rid for i in loaded.view.history
        if (rid := _view_row_id(loaded.view, i)) is not None
    }
    all_view_row_ids = {
        rid for i in range(len(loaded.view.rows))
        if (rid := _view_row_id(loaded.view, i)) is not None
    }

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
                has_written_cut = any(rw.get('cut_written_ord') is not None for rw in rewinds)

                with normalized_index.open_index(
                        conv_fd, position['log_gen'], position['log_offset'],
                        writable=False, reader=snapshot.reader) as idx:
                    cause_cache: dict[tuple[str, int | None], bool] = {}

                    def _is_cause_active(cb_row: str | None, cb_rseq: int | None) -> bool:
                        if cb_row is None:
                            return True
                        if cb_row in history_row_ids:
                            return True
                        if cb_row in all_view_row_ids:
                            return False
                        cache_key = (cb_row, cb_rseq)
                        cached = cause_cache.get(cache_key)
                        if cached is not None:
                            return cached
                        equivs = _equivalent_row_ids(idx, native_id, cb_row)
                        if any(eq in history_row_ids for eq in equivs):
                            cause_cache[cache_key] = True
                            return True
                        if any(eq in all_view_row_ids for eq in equivs):
                            cause_cache[cache_key] = False
                            return False
                        cb_wo = _written_ord_for_row(idx, native_id, cb_row) if has_written_cut else None
                        active = not _is_row_abandoned(cb_row, cb_rseq or 0, None, False, rewinds, written_ord=cb_wo)
                        cause_cache[cache_key] = active
                        return active

                    vanished_specs = _find_vanished_turn_specs(
                        idx, sess_pos, native_id, all_view_row_ids,
                        rewinds, _is_cause_active, reader=snapshot.reader,
                    )
                    if vanished_specs or is_norm_cursor:
                        combined = _build_combined_view_turns(idx, native_id, groups, loaded.view, vanished_specs)
                        boundary = _resolve_combined_boundary(
                            loaded, groups, combined, cursor_arg, before=before is not None)
                        window = (
                            combined[max(0, boundary - limit):boundary] if before is not None
                            else combined[boundary:boundary + limit]
                        )
                        total_count = len(combined)
                    else:
                        boundary = transcripts._turn_boundary(
                            loaded, groups, cursor_arg, before=before is not None)
                        slice_groups = (
                            groups[max(0, boundary - limit):boundary] if before is not None
                            else groups[boundary:boundary + limit]
                        )
                        window = [('view', g[0], g[1]) for g in slice_groups]
                        total_count = len(groups)

                    missing = _find_missing_selected_rows(idx, native_id, loaded.view, window)
                    if not missing:
                        return _assemble_view_page(
                            loaded, conv_fd, position, sess_pos, rewinds, _is_cause_active, idx,
                            total_count=total_count, boundary=boundary, window=window,
                            history_row_ids=history_row_ids, all_view_row_ids=all_view_row_ids,
                            after=after, before=before, max_bytes=max_bytes,
                            include_media=include_media,
                        )
        if attempt == 0:
            sync_session(
                snapshot.root, snapshot.directory, adapter, session,
                generation=loaded.generation, view=loaded.view, reader=snapshot.reader, blocking=True,
            )
            continue
        raise transcripts.Retry(
            'Newly stored transcript rows are not normalized yet; retry shortly')


def _assemble_view_page(
    loaded,
    conv_fd: int,
    position: Mapping[str, Any],
    sess_pos: Mapping[str, Any],
    rewinds: list[dict[str, Any]],
    is_cause_active,
    idx: normalized_index.HashIndex,
    *,
    total_count: int,
    boundary: int,
    window: list[tuple[Any, ...]],
    history_row_ids: set[str],
    all_view_row_ids: set[str],
    after: str | None,
    before: str | None,
    max_bytes: int,
    include_media: bool,
):
    from .. import normalized_transcript as nt
    from .normalization import NormalizedTranscriptPage

    snapshot = loaded.snapshot
    session = loaded.session
    native_id = session.native_id
    written_from = sess_pos.get('written_from_session')
    copied_from = tuple(sess_pos.get('copied_from_sessions') or ())
    copied_max_rseq = sess_pos.get('copied_max_row_seq') or None
    copied_src_offsets = sess_pos.get('copied_source_offsets') or {}

    log_fd = _open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY) if position['log_offset'] > 0 else -1
    try:
        # Hydrate only the selected page turns (O(page)) within max_bytes.
        iterate_indices = list(reversed(range(len(window)))) if before is not None else list(range(len(window)))
        chosen_positions: list[int] = []
        hydrated_by_pos: dict[int, Any] = {}
        used_bytes = 0
        context_set = loaded.analysis.context

        with _dir_handle('media', dir_fd=conv_fd, create=False) as media_fd:
            for pos in iterate_indices:
                snapshot.reader.check()
                item = window[pos]
                if item[0] == 'view':
                    _, turn_item, row_indexes = item
                    turn_entries: list[_LoadedEntry] = []
                    entry_cursors: list[str | None] = []
                    entry_in_ctx: list[bool] = []
                    seen_seqs: set[int] = set()
                    meta_tid = turn_item.id
                    if log_fd >= 0:
                        for i in row_indexes:
                            rid = _view_row_id(loaded.view, i)
                            if rid is None:
                                continue
                            row_cursor = transcripts._cursor(loaded, i, history=True)
                            row_in_ctx = i in context_set
                            loaded_rows, stored_tid, _ = _load_entries_for_row(
                                idx, log_fd, native_id, rid,
                                is_cause_active=is_cause_active, rewinds=rewinds,
                                include_abandoned=True, seen_seqs=seen_seqs,
                            )
                            if (loaded_rows and stored_tid and meta_tid == turn_item.id
                                    and turn_item.kind != 'preamble'):
                                meta_tid = stored_tid
                            for le in loaded_rows:
                                le.abandoned = False  # row is on loaded.view.history
                                turn_entries.append(le)
                                entry_cursors.append(row_cursor)
                                entry_in_ctx.append(row_in_ctx)
                        entry_rseqs = [le.row_seq for le in turn_entries]
                        meta = _load_turn_meta(
                            idx, log_fd, native_id, turn_item.id,
                            is_cause_active=is_cause_active, rewinds=rewinds,
                            fallback_native_id=written_from,
                            copied_from_sessions=copied_from, copied_max_row_seq=copied_max_rseq,
                            copied_source_offsets=copied_src_offsets,
                            active_entry_rseqs=entry_rseqs,
                        )
                        if not meta and meta_tid != turn_item.id:
                            meta = _load_turn_meta(
                                idx, log_fd, native_id, meta_tid,
                                is_cause_active=is_cause_active, rewinds=rewinds,
                                fallback_native_id=written_from,
                                copied_from_sessions=copied_from, copied_max_row_seq=copied_max_rseq,
                                copied_source_offsets=copied_src_offsets,
                                active_entry_rseqs=entry_rseqs,
                            )
                    else:
                        meta = {}

                    if turn_item.kind == 'preamble':
                        meta = {'source': 'harness', **meta}
                    if meta.get('source_harness') is None:
                        # A writer treats its own harness's entries differently, so the origin is never left out.
                        # A moved conversation holds entries from more than one session.
                        owner = turn_entries[0].native_id if turn_entries else native_id
                        meta = {**meta, 'source_harness': next(
                            (each.get('harness') for each in position['sessions'].values()
                             if each.get('native_id') == owner), session.harness)}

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
                        reader=snapshot.reader,
                    )
                else:
                    # Vanished non-abandoned stored turn (Rule 2b clean-up).
                    _, vtid, vrows = item
                    ventries: list[_LoadedEntry] = []
                    seen_seqs = set()
                    if log_fd >= 0:
                        for rname in vrows:
                            loaded_rows, _, _ = _load_entries_for_row(
                                idx, log_fd, native_id, rname,
                                is_cause_active=is_cause_active, rewinds=rewinds,
                                include_abandoned=False, seen_seqs=seen_seqs,
                            )
                            ventries.extend(loaded_rows)
                        ventries.sort(key=lambda e: (e.row_seq, e.part_index, e.seq))
                        vmeta = _load_turn_meta(
                            idx, log_fd, native_id, vtid,
                            is_cause_active=is_cause_active, rewinds=rewinds,
                            fallback_native_id=written_from,
                            copied_from_sessions=copied_from, copied_max_row_seq=copied_max_rseq,
                            copied_source_offsets=copied_src_offsets,
                            active_entry_rseqs=[le.row_seq for le in ventries],
                        )
                    else:
                        vmeta = {}
                    if not ventries:
                        chosen_positions.append(pos)
                        continue
                    turn_obj, actual_bytes = _materialize_loaded_turn(
                        vtid,
                        ventries,
                        vmeta,
                        media_fd,
                        include_media=include_media,
                        rewinds=rewinds,
                        entry_in_context=[False] * len(ventries) if loaded.view.context_from > 0 else [True] * len(ventries),
                        cursor_scope=(snapshot.universe_id, session.agent_id, loaded.generation),
                        view_history_row_ids=history_row_ids,
                        view_all_row_ids=all_view_row_ids,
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
            next_cursor = _pack_norm_cursor(
                snapshot.universe_id, session.agent_id, loaded.generation, turn_id=last_item[1], edge='after')
        if first_item[0] == 'view':
            previous = transcripts._cursor(
                loaded, first_item[2][0], history=True, turn=first_item[1].id, edge='before')
        else:
            previous = _pack_norm_cursor(
                snapshot.universe_id, session.agent_id, loaded.generation, turn_id=first_item[1], edge='before')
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


def _pack_norm_cursor(universe_id: str, agent_id: str, generation: str, *, turn_id: str | None, edge: str) -> str:
    payload = {'u': universe_id, 'a': agent_id, 'g': generation, 't': turn_id, 'e': edge}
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


def _fallback_resolve_tip(
    idx: normalized_index.HashIndex,
    sess_pos: Mapping[str, Any],
    native_id: str,
    rewinds: list[dict[str, Any]],
    tip: str | None,
    log_fd: int = -1,
) -> tuple[int | None, str | None, Any]:
    """Return (tip_row_seq, effective_tip_label, branch_filter_or_None).

    - Unknown tip: falls back to newest active row (never raises) and reports effective tip as None (filled from newest).
    - Kept row after a compaction: extends through that compaction.
    - Tip on an abandoned branch: returns a branch_filter that walks that branch up through tip_row_seq.
    """
    if tip is None:
        return None, None, None

    nrow, rseq, seq, tid, tip_wo = _fallback_row_lookup(idx, native_id, tip)
    if nrow is None:
        # Check if tip names a turn_id of this session.
        tr_recs = idx.get_all(normalized_index.turn_rows_key(native_id, tip))
        if tr_recs:
            nrow = tr_recs[-1]['row']
            _, rseq, seq, tid, tip_wo = _fallback_row_lookup(idx, native_id, nrow)
    if nrow is None or rseq is None:
        # Unknown tip: protocol falls back to newest row and reports the tip really used.
        return None, None, None

    # Check if tip is currently abandoned (on an old branch left by a rewind).
    if _is_row_abandoned(nrow, rseq, seq, False, rewinds, written_ord=tip_wo):
        # Find the first rewind that abandoned this row; walk the history as it existed right before that rewind.
        prefix_rewinds: list[dict[str, Any]] = []
        abandoned_at_rseq: int | None = None
        for rw in rewinds:
            if _is_row_abandoned(nrow, rseq, seq, False, prefix_rewinds + [rw], written_ord=tip_wo):
                abandoned_at_rseq = rw.get('at_row_seq')
                break
            prefix_rewinds.append(rw)

        def _branch_filter(
            row_name: str, row_s: int, entry_seq: int | None, init_ab: bool, written_ord: int | None = None,
        ) -> bool:
            if tip_wo is not None and written_ord is not None:
                if written_ord > tip_wo:
                    return False
            elif row_s > rseq:
                return False
            if abandoned_at_rseq is not None and row_s > abandoned_at_rseq:
                return False
            return not _is_row_abandoned(row_name, row_s, entry_seq, init_ab, prefix_rewinds, written_ord=written_ord)

        return rseq, tip, _branch_filter

    # Active tip: if tip names a row kept by a non-abandoned compaction, read through that compaction.
    effective_rseq = rseq
    effective_wo = tip_wo
    for comp in sess_pos.get('compactions') or ():
        comp_rseq = comp.get('row_seq', 0)
        comp_row = comp.get('native_row', '')
        comp_seq = comp.get('seq')
        comp_wo = comp.get('written_ord')
        if _is_row_abandoned(comp_row, comp_rseq, comp_seq, False, rewinds, written_ord=comp_wo):
            continue
        if comp_rseq <= effective_rseq or not comp.get('has_kept') or 'log_o' not in comp or log_fd < 0:
            continue
        record = normalized_index.read_log_record_at(
            log_fd, comp['log_o'], comp['log_l'], committed_offset=idx.log_offset, index=idx)
        kept = {item.get('ref') for item in (((record.get('entry') or {}).get('body') or {}).get('kept') or ())}
        if tip in kept or nrow in kept:
            effective_rseq = comp_rseq
            effective_wo = comp_wo

    if effective_wo is not None:
        def _written_tip_filter(
            row_name: str, row_s: int, entry_seq: int | None, init_ab: bool, written_ord: int | None = None,
        ) -> bool:
            if written_ord is not None:
                if written_ord > effective_wo:
                    return False
            elif row_s > effective_rseq:
                return False
            return not _is_row_abandoned(row_name, row_s, entry_seq, init_ab, rewinds, written_ord=written_ord)

        return effective_rseq, tip, _written_tip_filter

    return effective_rseq, tip, None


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
            written_from = sess_pos.get('written_from_session')
            copied_from = tuple(sess_pos.get('copied_from_sessions') or ())
            copied_max_rseq = sess_pos.get('copied_max_row_seq') or None
            copied_src_offsets = sess_pos.get('copied_source_offsets') or {}

            with normalized_index.open_index(
                    conv_fd, position['log_gen'], position['log_offset'],
                    writable=False, reader=snapshot.reader) as idx:
                tip_fd = (_open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY)
                          if tip is not None and position['log_offset'] > 0 else -1)
                try:
                    tip_row_seq, resolved_tip_label, branch_filter = _fallback_resolve_tip(
                        idx, sess_pos, native_id, rewinds, tip, tip_fd)
                finally:
                    if tip_fd >= 0:
                        os.close(tip_fd)

                has_written_cut = any(rw.get('cut_written_ord') is not None for rw in rewinds) or branch_filter is not None

                def _is_cause_active(cb_row: str | None, cb_rseq: int | None) -> bool:
                    if cb_row is None:
                        return True
                    rseq = cb_rseq or 0
                    cb_wo = _written_ord_for_row(idx, native_id, cb_row) if has_written_cut else None
                    if branch_filter is not None:
                        return branch_filter(cb_row, rseq, None, False, cb_wo)
                    if tip_row_seq is not None and rseq > tip_row_seq:
                        return False
                    return not _is_row_abandoned(cb_row, rseq, None, False, rewinds, written_ord=cb_wo)

                def _is_turn_active(tid: str, declared_rseq: int | None = None) -> bool:
                    tr_recs = idx.get_all(normalized_index.turn_rows_key(native_id, tid))
                    if not tr_recs:
                        if declared_rseq is None:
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
                        if tip_row_seq is not None and rs > tip_row_seq:
                            continue
                        if not _is_row_abandoned(rname, rs, None, False, rewinds, written_ord=wo):
                            return True
                    return False

                def _is_turn_known_abandoned(tid: str, declared_rseq: int | None = None) -> bool:
                    tr_recs = idx.get_all(normalized_index.turn_rows_key(native_id, tid))
                    if not tr_recs and declared_rseq is None:
                        return False
                    return not _is_turn_active(tid, declared_rseq)

                turn_count = sess_pos.get('turn_count', 0)
                start_cursor = _pack_norm_cursor(
                    snapshot.universe_id, session.agent_id, selected_generation, turn_id=None, edge='start')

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

                def _resume_cursor_before(ord_idx: int) -> str | None:
                    for prev_o in range(ord_idx - 1, -1, -1):
                        if prev_o % _CHECK_STRIDE == 0:
                            snapshot.reader.check()
                        ptid, pdrseq = _turn_ord_info(prev_o)
                        if ptid is not None and _is_turn_active(ptid, pdrseq):
                            return _pack_norm_cursor(
                                snapshot.universe_id, session.agent_id, selected_generation,
                                turn_id=ptid, edge='after',
                            )
                    return start_cursor

                def _resolve_anchor(value: str) -> tuple[int | None, str | None]:
                    if not isinstance(value, str) or not value:
                        raise ValueError('A transcript position must be a cursor, turn id or row ref')
                    target_tid: str | None = None
                    target_ref: str | None = None
                    edge: str | None = None
                    if value.startswith(NORM_CURSOR_PREFIX):
                        data = transcripts._unpack(value, NORM_CURSOR_PREFIX)
                        if data.get('u') != snapshot.universe_id or data.get('a') != session.agent_id:
                            raise ValueError('Transcript cursor belongs to a different agent or universe')
                        if data.get('g') != selected_generation:
                            if explicit_generation:
                                raise ValueError('This cursor belongs to another generation')
                            raise transcripts.Changed('replaced', start_cursor, selected_generation)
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
                        if data.get('b') == 'start':
                            return None, 'start'
                        target_tid = data.get('t')
                        target_ref = data.get('r')
                        edge = data.get('e') or data.get('s')
                    else:
                        target_tid = value
                        target_ref = value

                    ord_found, drseq = _find_turn_ord(target_tid) if target_tid is not None else (None, None)
                    if ord_found is None and target_ref is not None:
                        _, _, _, row_tid = _fallback_row_lookup(idx, native_id, target_ref)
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
                covered_refs: set[str] = set()
                log_fd = _open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY) if position['log_offset'] > 0 else -1
                try:
                    for comp in sess_pos.get('compactions') or ():
                        comp_rseq = comp.get('row_seq', 0)
                        comp_row = comp.get('native_row', '')
                        comp_seq = comp.get('seq')
                        comp_wo = comp.get('written_ord')
                        if branch_filter is not None:
                            if not branch_filter(comp_row, comp_rseq, comp_seq, False, comp_wo):
                                continue
                        else:
                            if tip_row_seq is not None and comp_rseq > tip_row_seq:
                                continue
                            if _is_row_abandoned(comp_row, comp_rseq, comp_seq, False, rewinds, written_ord=comp_wo):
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
                        if not covers:
                            context_boundary_row_seq = comp_rseq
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
                        for o in iterate_ords:
                            snapshot.reader.check()
                            tid = _turn_id_at(o)
                            if tid is None:
                                continue
                            tr_recs = idx.get_all(normalized_index.turn_rows_key(native_id, tid))
                            seen_rows: set[str] = set()
                            seen_seqs: set[int] = set()
                            turn_entries: list[_LoadedEntry] = []
                            if log_fd >= 0:
                                for tr in tr_recs:
                                    rname = tr['row']
                                    if rname in seen_rows:
                                        continue
                                    seen_rows.add(rname)
                                    rs = tr.get('rs', 0)
                                    if branch_filter is None and tip_row_seq is not None and rs > tip_row_seq:
                                        continue
                                    loaded_rows, _, _ = _load_entries_for_row(
                                        idx, log_fd, native_id, rname,
                                        is_cause_active=_is_cause_active, rewinds=rewinds,
                                        include_abandoned=False, branch_filter=branch_filter,
                                        seen_seqs=seen_seqs,
                                    )
                                    for le in loaded_rows:
                                        if branch_filter is None and tip_row_seq is not None and le.row_seq > tip_row_seq:
                                            continue
                                        turn_entries.append(le)
                                turn_entries.sort(key=lambda e: (e.row_seq, e.part_index, e.seq))
                                meta = _load_turn_meta(
                                    idx, log_fd, native_id, tid,
                                    is_cause_active=_is_cause_active, rewinds=rewinds,
                                    fallback_native_id=written_from,
                                    copied_from_sessions=copied_from, copied_max_row_seq=copied_max_rseq,
                                    copied_source_offsets=copied_src_offsets,
                                    active_entry_rseqs=[le.row_seq for le in turn_entries],
                                )
                            else:
                                meta = {}
                            if not turn_entries and tr_recs:
                                # Count zero-entry row turns as consumed so paging advances and terminates.
                                chosen_ords.append(o)
                                chosen_tid_by_ord[o] = tid
                                continue
                            turn_obj, actual_bytes = _materialize_loaded_turn(
                                tid, turn_entries, meta, media_fd,
                                include_media=include_media, rewinds=rewinds,
                                context_boundary_row_seq=context_boundary_row_seq,
                                covered_refs=covered_refs,
                                cursor_scope=(snapshot.universe_id, session.agent_id, selected_generation),
                                reader=snapshot.reader,
                            )
                            if hydrated_by_ord and used_bytes + actual_bytes > max_bytes:
                                break
                            chosen_ords.append(o)
                            chosen_tid_by_ord[o] = tid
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
                                if not _is_row_abandoned(rname, rs, None, False, rewinds):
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
        )
        prev_cursor = _pack_norm_cursor(
            snapshot.universe_id, session.agent_id, selected_generation,
            turn_id=chosen_tid_by_ord[chosen_ords[0]], edge='before',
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
    """Catch up and serve a bounded, whole-turn page from state/agents/UUID/normalized/.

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

    adapter = snapshot.adapter
    harness = getattr(adapter, 'family', None) or getattr(adapter, 'name', session.harness)

    # Full catch-up in committed chunks before reading so a long first sync makes resumable progress.
    # Fall back to stored data ONLY when an earlier generation's native conversation is unavailable (gone),
    # never on provider/store errors or for the current live conversation.
    is_earlier_generation = generation is not None and session.native_id != snapshot.session.native_id
    conv_id: str | None = None
    try:
        conv_id, _ = sync_session(
            snapshot.root, snapshot.directory, adapter, session,
            generation=selected_generation, reader=snapshot.reader, blocking=True,
            max_rows=_READ_SYNC_BATCH_ROWS,
        )
    except transcripts.Unavailable as error:
        if error.retry or error.state != 'unavailable' or not is_earlier_generation:
            raise
        with _store_lock(snapshot.directory, create=False, reader=snapshot.reader) as existing_fd:
            if existing_fd is not None:
                reg = _load_registry(existing_fd, reader=snapshot.reader)
                conv_id = _find_conversation_by_native_id(reg, harness, session.native_id)
        if conv_id is None:
            raise

    if conv_id is None:
        raise transcripts.Unavailable('No stored normalized transcript is available')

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
            if error.retry or error.state != 'unavailable':
                raise
            loaded = None
        if loaded is not None:
            return _read_view_backed(
                loaded, conv_id,
                after=after, before=before, limit=limit, max_bytes=max_bytes,
                tip=tip, include_media=include_media,
            )

    # Fallback path: native file deleted/unavailable or view-less incremental adapter.
    return _read_store_only(
        snapshot, session, selected_generation, conv_id,
        explicit_generation=generation is not None,
        after=after, before=before, limit=limit, max_bytes=max_bytes,
        tip=tip, include_media=include_media,
    )
