"""Convert PR #60 v1 normalized/ stores whose harness files are gone into normalized-2/."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import replace
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import time
from typing import Any

from .. import harnesses, normalized_transcript as nt, universe
from ..harnesses.types import (
    NormalizeIncrementalRequest,
    NormalizeIncrementalResult,
    SessionHandle,
    TranscriptRowsChanged,
    TranscriptUnavailable,
)
from ..store import now as utc_now, read as read_json_file, uid, write as write_json_file
from ..universe import agents, records, sessions, storage
from . import effects, native, normalization, normalized_index, normalized_store, transcripts
Denied = normalized_store.Denied
AgentGone = normalized_store.AgentGone

SECONDS = 60  # Independent per-update budget, leaving room inside the 300 s migrate timeout.
LEGACY_DIR = normalized_store._LEGACY_STORE_DIR
STORE_DIR = normalized_store.STORE_DIR
UNCONVERTIBLE_FILE = 'unconvertible.json'
UPDATE_STATUS_FILE = Path('state/migrations/transcript-store-v2.json')
_MAX_REGISTRY_BYTES = 1024 * 1024
_MAX_POSITION_BYTES = 16 * 1024 * 1024
_STAGING_PREFIX = '.migrate-'
_STALE_STAGING_SECONDS = 3600
_DIR_FLAGS = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
_DIR_MODE = 0o700
_FILE_MODE = 0o600
_MEDIA_KINDS = normalized_store._MEDIA_KINDS
_CONV_ID_RE = normalized_store._CONV_ID_RE
_SHA256_RE = normalized_store._SHA256_RE
_MAX_ALIAS_DEPTH = 32


class _UnconvertibleError(Exception):
    """Non-content corruption in a v1 normalized/ store that cannot be converted."""


class _DeferredError(Exception):
    """Agent is busy or live in a turn; retry later without marking unconvertible."""


class _BudgetExceeded(Exception):
    """Per-run time budget expired mid-conversation; staging is discarded cleanly."""


_DEADLINE_CHECK_STRIDE = 256


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise _BudgetExceeded('time budget reached during conversion')


# ---------------------------------------------------------------------------
# Safe no-follow, non-blocking file helpers
# ---------------------------------------------------------------------------


def _open_dir_nofollow(path: Path) -> int:
    return os.open(os.fspath(path), _DIR_FLAGS)


def _open_subdir_nofollow(parent_fd: int, name: str) -> int:
    return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)


def _read_regular_bytes(dir_fd: int, name: str, max_bytes: int) -> bytes:
    fd = normalized_index.open_regular_at(dir_fd, name, os.O_RDONLY)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _UnconvertibleError(f'{name} is not a regular file')
        if st.st_size > max_bytes:
            raise _UnconvertibleError(f'{name} exceeds size limit ({max_bytes} bytes)')
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise _UnconvertibleError(f'{name} exceeds size limit ({max_bytes} bytes)')
        return b''.join(chunks)
    finally:
        with suppress(OSError):
            os.close(fd)


def _write_private_atomic_at(dir_fd: int, name: str, data: bytes) -> None:
    tmp = f'.{name}.{os.getpid()}.{uid()[:8]}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, _FILE_MODE, dir_fd=dir_fd)
    try:
        os.fchmod(fd, _FILE_MODE)
        view = memoryview(data)
        sent = 0
        while sent < len(view):
            written = os.write(fd, view[sent:])
            if written <= 0:
                raise OSError('short write')
            sent += written
        os.fsync(fd)
    except Exception:
        with suppress(OSError):
            os.close(fd)
        with suppress(OSError):
            os.unlink(tmp, dir_fd=dir_fd)
        raise
    os.close(fd)
    os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    with suppress(OSError):
        os.fsync(dir_fd)


def _ensure_private_dir_at(parent_fd: int, name: str) -> int:
    try:
        os.mkdir(name, _DIR_MODE, dir_fd=parent_fd)
    except FileExistsError:
        pass
    dir_fd = _open_subdir_nofollow(parent_fd, name)
    try:
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise _UnconvertibleError(f'{name} is not a directory')
        with suppress(OSError):
            os.fchmod(dir_fd, _DIR_MODE)
        return dir_fd
    except Exception:
        os.close(dir_fd)
        raise


@contextmanager
def _nonblocking_store_lock(store_dir: Path, *, create: bool = False):
    """Acquire `.store.lock` inside `store_dir` non-blocking, raising `_DeferredError` if busy."""
    if create:
        store_dir.mkdir(mode=_DIR_MODE, exist_ok=True)
    dir_fd = -1
    lock_fd = -1
    try:
        dir_fd = _open_dir_nofollow(store_dir)
    except FileNotFoundError:
        yield None
        return
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise _UnconvertibleError(f'{store_dir.name} is a symlink or not a directory') from None
        raise
    try:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) if create else (
            os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        )
        try:
            lock_fd = os.open('.store.lock', flags, _FILE_MODE, dir_fd=dir_fd)
        except FileNotFoundError:
            if not create:
                yield dir_fd
                return
            raise
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _DeferredError('store lock is held by another process') from None
        yield dir_fd
    finally:
        if lock_fd >= 0:
            with suppress(OSError):
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            with suppress(OSError):
                os.close(lock_fd)
        if dir_fd >= 0:
            with suppress(OSError):
                os.close(dir_fd)


def _stat_token(dir_fd: int, name: str) -> str:
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        return 'missing'
    if stat.S_ISLNK(st.st_mode):
        return f'symlink:{st.st_ino}:{st.st_ctime_ns}'
    return f'{st.st_mode}:{st.st_uid}:{st.st_gid}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}'


def legacy_fingerprint(agent_dir: Path, v1_conv_id: str | None = None) -> str | None:
    """Fast stat fingerprint of `normalized/` (and optional `v1_conv_id`) to detect repairs."""
    dir_fd = -1
    conv_fd = -1
    try:
        dir_fd = _open_dir_nofollow(agent_dir / LEGACY_DIR)
        parts = [_stat_token(dir_fd, 'conversations.json')]
        if v1_conv_id and _CONV_ID_RE.match(v1_conv_id):
            try:
                conv_fd = _open_subdir_nofollow(dir_fd, v1_conv_id)
                parts.append(_stat_token(conv_fd, 'position.json'))
                parts.append(_stat_token(conv_fd, 'log.jsonl'))
            except OSError:
                parts.append('conv-missing')
        return '|'.join(parts)
    except OSError as error:
        return f'err:{error.errno}'
    finally:
        if conv_fd >= 0:
            with suppress(OSError):
                os.close(conv_fd)
        if dir_fd >= 0:
            with suppress(OSError):
                os.close(dir_fd)


# ---------------------------------------------------------------------------
# Unconvertible & update-status persistence
# ---------------------------------------------------------------------------


def _load_unconvertible(agent_dir: Path) -> dict[str, Any]:
    dir_fd = -1
    try:
        dir_fd = _open_dir_nofollow(agent_dir / STORE_DIR)
        raw = _read_regular_bytes(dir_fd, UNCONVERTIBLE_FILE, _MAX_REGISTRY_BYTES)
        data = json.loads(raw.decode('utf-8'))
        if isinstance(data, dict) and isinstance(data.get('sessions'), dict):
            return data
    except Exception:
        pass
    finally:
        if dir_fd >= 0:
            with suppress(OSError):
                os.close(dir_fd)
    return {'schema': 1, 'sessions': {}}


def _record_unconvertible(
    agent_dir: Path,
    skey: str,
    *,
    v1_conv_id: str | None,
    reason: str,
    fingerprint: str | None,
) -> None:
    try:
        with _nonblocking_store_lock(agent_dir / STORE_DIR, create=True) as store_fd:
            if store_fd is None:
                return
            data = _load_unconvertible(agent_dir)
            sessions_map = dict(data.get('sessions') or {})
            sessions_map[skey] = {
                'conv_id': v1_conv_id,
                'fingerprint': fingerprint,
                'reason': reason,
                'at': utc_now(),
            }
            payload = json.dumps({'schema': 1, 'sessions': sessions_map}, sort_keys=True, indent=2).encode('utf-8')
            _write_private_atomic_at(store_fd, UNCONVERTIBLE_FILE, payload)
    except Exception:
        pass


def _active_unconvertible_entry(agent_dir: Path, skey: str) -> dict[str, Any] | None:
    data = _load_unconvertible(agent_dir)
    entry = (data.get('sessions') or {}).get(skey)
    if not isinstance(entry, dict) or not isinstance(entry.get('reason'), str):
        return None
    fp = entry.get('fingerprint')
    if legacy_fingerprint(agent_dir, entry.get('conv_id')) != fp:
        return None
    return entry


def _clear_unconvertible_entry(store_fd: int, agent_dir: Path, skey: str) -> None:
    data = _load_unconvertible(agent_dir)
    sessions_map = dict(data.get('sessions') or {})
    if skey not in sessions_map and '*' not in sessions_map:
        return
    sessions_map.pop(skey, None)
    sessions_map.pop('*', None)
    payload = json.dumps({'schema': 1, 'sessions': sessions_map}, sort_keys=True, indent=2).encode('utf-8')
    with suppress(OSError):
        _write_private_atomic_at(store_fd, UNCONVERTIBLE_FILE, payload)


# ---------------------------------------------------------------------------
# Live-agent & proven native_absent checks
# ---------------------------------------------------------------------------


def _agent_is_busy(agent_dir: Path, properties: Mapping[str, Any], target_native_id: str) -> str | None:
    """Return a defer reason if the agent has a live turn or pending navigation on this session."""
    if sessions.pending_fresh(agent_dir, properties) or properties.get('native_session_transition'):
        return 'agent has a pending session transition'
    if properties.get('native_session_id') != target_native_id:
        return None
    try:
        rt = records.runtime(agent_dir / 'runtime.json')
    except (OSError, ValueError):
        return None
    if not isinstance(rt, Mapping):
        return None
    if rt.get('state') in ('stopped', 'failed', 'dormant'):
        return None
    if not (rt.get('in_turn') is True or rt.get('status') == 'working'):
        return None
    if normalization._launch_proven_dead(rt):
        return None
    return 'agent is currently in a live turn'


def _session_home_for(
    root: Path,
    agent_dir: Path,
    properties: Mapping[str, Any],
    lineage_rows: Sequence[Mapping[str, Any]],
    harness: str,
    adapter,
    native_id: str,
) -> str | None:
    if properties.get('native_session_id') == native_id:
        home = properties.get('native_session_home')
        if isinstance(home, str) and home and Path(home).is_absolute():
            return home
        keys = getattr(adapter, 'storage_env', ())
        env = storage.recorded_environment(agent_dir, properties, getattr(adapter, 'family', ''), keys)
        hook = getattr(adapter, 'session_home', None)
        if env and keys and callable(hook):
            selected = env.get(keys[0]) or env.get('HOME')
            if isinstance(selected, str) and Path(selected).is_absolute():
                resolved = hook(env)
                if isinstance(resolved, str) and Path(resolved).is_absolute():
                    return resolved
    claims = sessions.claims(properties, lineage_rows)
    homes = {h for nid, h in claims if nid == native_id and isinstance(h, str) and Path(h).is_absolute()}
    if len(homes) == 1:
        return homes.pop()
    # Earlier session with no per-session claim: fall back to current agent's recorded home only when same harness.
    prop_harness = properties.get('harness')
    prop_provider = properties.get('native_session_provider')
    adapter_family = getattr(adapter, 'family', None)
    same_harness = (
        prop_harness == harness
        or (isinstance(prop_provider, str) and prop_provider in (harness, adapter_family))
    )
    if not same_harness and isinstance(prop_harness, str) and prop_harness and adapter_family:
        try:
            same_harness = getattr(harnesses.load(root, prop_harness), 'family', None) == adapter_family
        except Exception:
            same_harness = False
    if same_harness:
        home = properties.get('native_session_home')
        if isinstance(home, str) and home and Path(home).is_absolute():
            return home
    return None


def _probe_native_absence(
    root: Path,
    agent_dir: Path,
    properties: Mapping[str, Any],
    lineage_rows: Sequence[Mapping[str, Any]],
    harness: str,
    native_id: str,
    *,
    deadline: float | None = None,
) -> tuple[str, str]:
    """Classify native storage as `'absent'` (proven native_absent=True), `'present'`, or `'unreadable'`.

    Never treats missing home, permission error, locked DB, or provider error as absent.
    """
    try:
        adapter = harnesses.load(root, harness)
    except Exception as error:
        return 'unreadable', f'harness {harness!r} could not be loaded: {error}'
    home = _session_home_for(root, agent_dir, properties, lineage_rows, harness, adapter, native_id)
    if not home:
        return 'unreadable', 'no recorded harness home for this session'
    if not Path(home).exists():
        return 'unreadable', f'recorded harness home does not exist: {home}'
    try:
        base_session = SessionHandle.from_records(properties, {}, agent_dir)
    except Exception:
        base_session = SessionHandle(
            agent_id=str(properties.get('id') or agent_dir.name),
            harness=harness,
            workspace=str(properties.get('workspace') or ''),
            native_id=native_id,
            home=home,
        )
    session = replace(base_session, harness=harness, native_id=native_id, home=home)
    timeout = 5.0 if deadline is None else max(0.5, min(5.0, deadline - time.monotonic()))
    reader = transcripts.ReadExecutor(deadline=time.monotonic() + timeout, _validate=lambda: None)

    # Fast O(1) presence check when supported (avoids indexing huge present files in doctor/dry-run).
    readable_hook = native.adapter_hook(adapter, 'transcript_readable')
    if readable_hook is not None:
        try:
            if readable_hook(session, reader=reader) is True:
                return 'present', 'harness file is present'
        except Exception:
            pass  # Fall through to the authoritative view check.

    view_hook_name = (
        'normalization_view' if native.adapter_hook(adapter, 'normalization_view') is not None
        else ('transcript_view' if native.adapter_hook(adapter, 'transcript_view') is not None else None)
    )
    if view_hook_name is None:
        return 'unreadable', f'harness {harness!r} has no transcript view to prove absence'
    view_hook = native.adapter_hook(adapter, view_hook_name)
    try:
        view = view_hook(session, reader=reader)
    except TranscriptUnavailable as error:
        if error.state == 'unavailable' and error.native_absent is True:
            return 'absent', error.reason or 'harness file is absent'
        return 'unreadable', error.reason or str(error)
    except transcripts.Unavailable as error:
        if error.state == 'unavailable' and getattr(error, 'native_absent', None) is True:
            return 'absent', str(error)
        return 'unreadable', str(error)
    except Exception as error:
        return 'unreadable', f'{type(error).__name__}: {error}'

    source = getattr(view, 'source', None)
    if source is None:
        return 'unreadable', 'harness returned no transcript source'
    if source.state == 'supported':
        return 'present', 'harness file is present'
    if source.state == 'unavailable' and source.native_absent is True:
        return 'absent', source.reason or 'harness file is absent'
    return 'unreadable', source.reason or f'harness storage state is {source.state}'


# ---------------------------------------------------------------------------
# V1 snapshot, replay, and self-contained v2 conversion
# ---------------------------------------------------------------------------


def _v1_hydrate_rewinds(v1_pos: Mapping[str, Any], native_id: str, rewinds_by_off: Mapping[int, dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rw in v1_pos.get('rewinds') or ():
        if not isinstance(rw, dict):
            continue
        sess_nid = rw.get('session_native_id')
        src_nid = rw.get('source_native_id')
        if not (sess_nid == native_id or (sess_nid is None and src_nid in (None, native_id))):
            continue
        hydrated = dict(rw)
        if hydrated.get('mode') == 'rows':
            if 'off_rows' not in hydrated and isinstance(hydrated.get('log_o'), int):
                rec = rewinds_by_off.get(hydrated['log_o'])
                if isinstance(rec, dict):
                    for k in ('off_rows', 'on_rows', 'off_seqs', 'on_seqs', 'off_row_seqs', 'on_row_seqs', 'off_kept', 'on_kept'):
                        if k in rec:
                            hydrated[k] = rec[k]
            for k in ('off_rows', 'on_rows', 'off_seqs', 'on_seqs', 'off_row_seqs', 'on_row_seqs'):
                hydrated[k] = frozenset(hydrated.get(k) or ())
        out.append(hydrated)
    return out


def _v1_is_row_abandoned(
    native_row: str,
    row_seq: int,
    seq: int | None,
    init_abandoned: bool,
    rewinds: list[dict[str, Any]],
    *,
    written_ord: int | None = None,
) -> bool:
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


def _degrade_media_part(
    part: Any,
    v1_media_blobs: Mapping[str, bytes],
    copied_media: dict[str, bytes],
    degraded: list[str],
) -> Any:
    if not isinstance(part, dict):
        return part
    kind = part.get('kind')
    digest = part.get('media_ref')
    if kind in _MEDIA_KINDS and isinstance(digest, str):
        raw = v1_media_blobs.get(digest)
        if raw is not None and _SHA256_RE.match(digest) and hashlib.sha256(raw).hexdigest() == digest:
            copied_media[digest] = raw
            return dict(part)
        name = part.get('name')
        label = f'[{kind} unavailable: {name}]' if isinstance(name, str) and name else f'[{kind} unavailable]'
        degraded.append(f'media {digest[:12]} replaced with {label}')
        return {'kind': 'text', 'text': label}
    return part


def _degrade_parts_list(
    parts: Any,
    v1_media_blobs: Mapping[str, bytes],
    copied_media: dict[str, bytes],
    degraded: list[str],
) -> Any:
    if not isinstance(parts, list):
        return parts
    return [_degrade_media_part(p, v1_media_blobs, copied_media, degraded) for p in parts]


def _degrade_tool_call_body(body: Any, v1_media_blobs, copied_media, degraded) -> Any:
    if not isinstance(body, dict):
        return body
    tool = body.get('tool')
    args = body.get('arguments')
    if not isinstance(args, dict):
        return body
    if tool == 'spawn_agent' and isinstance(args.get('prompt_parts'), list):
        return {**body, 'arguments': {**args, 'prompt_parts': _degrade_parts_list(
            args['prompt_parts'], v1_media_blobs, copied_media, degraded)}}
    if tool == 'message_agent' and isinstance(args.get('message_parts'), list):
        return {**body, 'arguments': {**args, 'message_parts': _degrade_parts_list(
            args['message_parts'], v1_media_blobs, copied_media, degraded)}}
    return body


def _degrade_tool_result_body(body: Any, v1_media_blobs, copied_media, degraded) -> Any:
    if not isinstance(body, dict):
        return body
    out = dict(body)
    if isinstance(out.get('content'), list):
        out['content'] = _degrade_parts_list(out['content'], v1_media_blobs, copied_media, degraded)
    if out.get('tool') == 'run_script' and isinstance(out.get('detail'), dict):
        detail = out['detail']
        if isinstance(detail.get('actions'), list):
            new_actions = []
            for act in detail['actions']:
                if isinstance(act, dict):
                    na = dict(act)
                    if isinstance(na.get('call'), dict):
                        na['call'] = _degrade_tool_call_body(na['call'], v1_media_blobs, copied_media, degraded)
                    if isinstance(na.get('result'), dict):
                        na['result'] = _degrade_tool_result_body(na['result'], v1_media_blobs, copied_media, degraded)
                    new_actions.append(na)
                else:
                    new_actions.append(act)
            out['detail'] = {**detail, 'actions': new_actions}
    return out


def _process_entry_media(
    entry_data: Any,
    v1_media_blobs: Mapping[str, bytes],
    copied_media: dict[str, bytes],
    degraded: list[str],
) -> Any:
    if not isinstance(entry_data, dict):
        return entry_data
    kind = entry_data.get('kind')
    body = entry_data.get('body')
    if not isinstance(body, dict):
        return entry_data
    if kind in ('text', 'prompt') and isinstance(body.get('parts'), list):
        return {**entry_data, 'body': {**body, 'parts': _degrade_parts_list(
            body['parts'], v1_media_blobs, copied_media, degraded)}}
    if kind in ('harness_note', 'task_notice', 'agent_message') and isinstance(body.get('content'), list):
        return {**entry_data, 'body': {**body, 'content': _degrade_parts_list(
            body['content'], v1_media_blobs, copied_media, degraded)}}
    if kind == 'tool_call':
        return {**entry_data, 'body': _degrade_tool_call_body(body, v1_media_blobs, copied_media, degraded)}
    if kind == 'tool_result':
        return {**entry_data, 'body': _degrade_tool_result_body(body, v1_media_blobs, copied_media, degraded)}
    if kind == 'compaction' and isinstance(body.get('kept'), list):
        return {**entry_data, 'body': {**body, 'kept': [
            _process_entry_media(item, v1_media_blobs, copied_media, degraded) for item in body['kept']
        ]}}
    return entry_data


def _collect_media_refs(obj: Any, out: set[str]) -> None:
    if isinstance(obj, dict):
        if obj.get('kind') in _MEDIA_KINDS and isinstance(obj.get('media_ref'), str):
            out.add(obj['media_ref'])
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _collect_media_refs(v, out)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _collect_media_refs(item, out)


def _snapshot_v1_conversation(
    agent_dir: Path,
    v1_conv_id: str,
    *,
    deadline: float | None = None,
) -> tuple[dict[str, Any], bytes, dict[str, bytes]]:
    """Snapshot v1 `position.json`, committed `log.jsonl` bytes up to `log_offset`, and media under non-blocking lock."""
    _check_deadline(deadline)
    if not _CONV_ID_RE.match(v1_conv_id):
        raise _UnconvertibleError(f'invalid v1 conversation ID: {v1_conv_id!r}')
    with _nonblocking_store_lock(agent_dir / LEGACY_DIR, create=False) as v1_fd:
        if v1_fd is None:
            raise _UnconvertibleError('normalized/ folder disappeared')
        conv_fd = -1
        log_fd = -1
        media_fd = -1
        try:
            try:
                conv_fd = _open_subdir_nofollow(v1_fd, v1_conv_id)
            except OSError as error:
                raise _UnconvertibleError(f'v1 conversation folder {v1_conv_id} unreadable: {error}') from None
            try:
                pos_bytes = _read_regular_bytes(conv_fd, 'position.json', _MAX_POSITION_BYTES)
                v1_pos = json.loads(pos_bytes.decode('utf-8'))
            except _UnconvertibleError:
                raise
            except Exception as error:
                raise _UnconvertibleError(f'damaged v1 position.json: {error}') from None
            if not isinstance(v1_pos, dict) or v1_pos.get('schema') != 1 or not isinstance(v1_pos.get('sessions'), dict):
                raise _UnconvertibleError('invalid v1 position.json schema')
            log_offset = v1_pos.get('log_offset', 0)
            if type(log_offset) is not int or log_offset < 0:
                raise _UnconvertibleError('invalid v1 log_offset')
            if log_offset == 0:
                log_bytes = b''
            else:
                try:
                    log_fd = normalized_index.open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY)
                    st = os.fstat(log_fd)
                    if st.st_size < log_offset:
                        raise _UnconvertibleError('v1 log.jsonl is shorter than committed log_offset')
                    chunks: list[bytes] = []
                    remaining = log_offset
                    while remaining > 0:
                        _check_deadline(deadline)
                        chunk = os.read(log_fd, min(remaining, 1024 * 1024))
                        if not chunk:
                            raise _UnconvertibleError('unexpected EOF reading v1 log.jsonl')
                        chunks.append(chunk)
                        remaining -= len(chunk)
                    log_bytes = b''.join(chunks)
                except (_UnconvertibleError, _BudgetExceeded):
                    raise
                except Exception as error:
                    raise _UnconvertibleError(f'unreadable v1 log.jsonl: {error}') from None
            media_blobs: dict[str, bytes] = {}
            try:
                media_fd = _open_subdir_nofollow(conv_fd, 'media')
            except OSError:
                media_fd = -1
            if media_fd >= 0:
                for name in os.listdir(media_fd):
                    _check_deadline(deadline)
                    if not _SHA256_RE.match(name):
                        continue
                    try:
                        media_blobs[name] = _read_regular_bytes(media_fd, name, 64 * 1024 * 1024)
                    except Exception:
                        pass  # Content-preserving degradation handles missing/corrupt blobs later.
            return v1_pos, log_bytes, media_blobs
        finally:
            if media_fd >= 0:
                with suppress(OSError):
                    os.close(media_fd)
            if log_fd >= 0:
                with suppress(OSError):
                    os.close(log_fd)
            if conv_fd >= 0:
                with suppress(OSError):
                    os.close(conv_fd)


def _convert_v1_to_v2_staged(
    staged_fd: int,
    new_conv_id: str,
    v1_conv_id: str,
    v1_pos: Mapping[str, Any],
    v1_log_bytes: bytes,
    v1_media_blobs: Mapping[str, bytes],
    harness: str,
    native_id: str,
    *,
    deadline: float | None = None,
) -> list[str]:
    """Replay committed v1 log for `(harness, native_id)` into a self-contained `unshared: True` v2 folder."""
    _check_deadline(deadline)
    skey = normalized_store._session_key(harness, native_id)
    v1_sess = (v1_pos.get('sessions') or {}).get(skey)
    if not isinstance(v1_sess, dict):
        # Fallback match by native_id if harness alias differed in v1.
        for k, v in (v1_pos.get('sessions') or {}).items():
            if isinstance(k, str) and k.partition(':')[2] == native_id and isinstance(v, dict):
                v1_sess = v
                break
    if not isinstance(v1_sess, dict):
        raise _UnconvertibleError(f'session {skey} missing from v1 position.json')

    # 1. Stream-parse committed v1 log lines up to log_offset (failing closed on corrupt bytes below log_offset).
    rows_by_sess: dict[str, dict[str, dict[str, Any]]] = {}
    entries_by_sess: dict[str, dict[str, list[dict[str, Any]]]] = {}
    entry_by_seq: dict[int, dict[str, Any]] = {}
    updates_by_key: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    updates_by_seq: dict[int, list[dict[str, Any]]] = {}
    pu_by_key: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    pu_by_seq: dict[int, list[dict[str, Any]]] = {}
    aliases_by_sess: dict[str, dict[str, list[dict[str, Any]]]] = {}
    wlinks_by_sess: dict[str, dict[str, list[dict[str, Any]]]] = {}
    turns_by_sess: dict[str, dict[str, list[dict[str, Any]]]] = {}
    turn_ords_by_sess: dict[str, dict[int, tuple[str, int | None]]] = {}
    rewinds_by_off: dict[int, dict[str, Any]] = {}
    entries_by_off: dict[int, dict[str, Any]] = {}
    has_native_read = False

    off = 0
    for line_idx, raw_line in enumerate(v1_log_bytes.splitlines(keepends=True)):
        if line_idx % _DEADLINE_CHECK_STRIDE == 0:
            _check_deadline(deadline)
        line_len = len(raw_line)
        stripped = raw_line.strip()
        if not stripped:
            off += line_len
            continue
        try:
            rec = json.loads(stripped.decode('utf-8'))
        except Exception as error:
            raise _UnconvertibleError(f'corrupt v1 log.jsonl at offset {off}: {error}') from None
        if not isinstance(rec, dict) or not isinstance(rec.get('op'), str):
            raise _UnconvertibleError(f'malformed v1 log record at offset {off}')
        op = rec['op']
        rec_nid = rec.get('native_id') or ''
        if rec_nid == native_id and (op == 'row' or (op in ('alias', 'meta') and rec.get('native_read') is True)):
            has_native_read = True
        if op == 'row':
            nrow = rec.get('native_row') or ''
            if rec_nid and nrow:
                rows_by_sess.setdefault(rec_nid, {})[nrow] = rec
        elif op == 'entry':
            nrow = rec.get('native_row') or ''
            if rec_nid and nrow:
                entries_by_sess.setdefault(rec_nid, {}).setdefault(nrow, []).append(rec)
            seq = rec.get('seq')
            if isinstance(seq, int):
                entry_by_seq[seq] = rec
            entries_by_off[off] = rec
        elif op == 'update':
            nrow = rec.get('native_row') or ''
            part = rec.get('part_index', 0)
            seq = rec.get('seq')
            if rec_nid and nrow:
                updates_by_key.setdefault((rec_nid, nrow, part), []).append(rec)
            if isinstance(seq, int):
                updates_by_seq.setdefault(seq, []).append(rec)
        elif op == 'patch_unanswered':
            nrow = rec.get('native_row') or ''
            part = rec.get('part_index', 0)
            seq = rec.get('seq')
            if rec_nid and nrow:
                pu_by_key.setdefault((rec_nid, nrow, part), []).append(rec)
            if isinstance(seq, int):
                pu_by_seq.setdefault(seq, []).append(rec)
        elif op == 'alias':
            arow = rec.get('alias_row') or ''
            if rec_nid and arow:
                aliases_by_sess.setdefault(rec_nid, {}).setdefault(arow, []).append(rec)
        elif op == 'written_link':
            nrow = rec.get('native_row') or ''
            if rec_nid and nrow:
                wlinks_by_sess.setdefault(rec_nid, {}).setdefault(nrow, []).append(rec)
        elif op == 'turn':
            tid = rec.get('turn_id') or ''
            if rec_nid and tid:
                turns_by_sess.setdefault(rec_nid, {}).setdefault(tid, []).append(rec)
        elif op == 'turn_ord':
            tid = rec.get('turn_id') or ''
            ord_idx = rec.get('ord')
            if rec_nid and type(ord_idx) is int and tid:
                turn_ords_by_sess.setdefault(rec_nid, {})[ord_idx] = (tid, rec.get('rs'))
        elif op == 'rewind':
            rewinds_by_off[off] = rec
        off += line_len

    # 2. Hydrate session rewinds & build known-row set for cause activity checks.
    sess_rewinds = _v1_hydrate_rewinds(v1_pos, native_id, rewinds_by_off)
    ancestor_nids: list[str] = [native_id]
    for anc in (v1_sess.get('copied_from_sessions') or ()):
        if isinstance(anc, str) and anc and anc not in ancestor_nids:
            ancestor_nids.append(anc)
    w_from = v1_sess.get('written_from_session')
    if isinstance(w_from, str) and w_from and w_from not in ancestor_nids:
        ancestor_nids.append(w_from)

    # Map native_row -> (row_seq, turn_id, written_ord) for native_id across own rows, aliases, and written_links.
    own_row_meta: dict[str, tuple[int, str | None, int | None]] = {}
    for nrow, rrec in (rows_by_sess.get(native_id) or {}).items():
        own_row_meta[nrow] = (rrec.get('row_seq', 0), rrec.get('turn_id'), None)
    for nrow, erecs in (entries_by_sess.get(native_id) or {}).items():
        if nrow not in own_row_meta and erecs:
            own_row_meta[nrow] = (erecs[0].get('row_seq', 0), erecs[0].get('turn_id'), None)
    for arow, arecs in (aliases_by_sess.get(native_id) or {}).items():
        last_a = arecs[-1]
        own_row_meta.setdefault(arow, (last_a.get('row_seq', 0), last_a.get('turn_id'), last_a.get('written_ord')))
    for wrow, wrecs in (wlinks_by_sess.get(native_id) or {}).items():
        first_w = wrecs[0]
        own_row_meta.setdefault(wrow, (first_w.get('src_row_seq') or 0, first_w.get('turn_id'), first_w.get('written_ord')))

    def _is_cause_active(cb_row: str | None, cb_rseq: int | None) -> bool:
        if cb_row is None:
            return True
        info = own_row_meta.get(cb_row)
        if info is not None:
            rseq_here, _, wo_here = info
            return not _v1_is_row_abandoned(cb_row, cb_rseq if cb_rseq is not None else rseq_here, None, False, sess_rewinds, written_ord=wo_here)
        for anc in ancestor_nids[1:]:
            if cb_row in (rows_by_sess.get(anc) or {}) or cb_row in (entries_by_sess.get(anc) or {}):
                rrec = (rows_by_sess.get(anc) or {}).get(cb_row)
                rseq_a = cb_rseq if cb_rseq is not None else (rrec.get('row_seq', 0) if rrec else 0)
                return not _v1_is_row_abandoned(cb_row, rseq_a, None, False, sess_rewinds)
        return False

    def _resolve_alias_target(nid: str, nrow: str) -> tuple[str, str]:
        cur_nid, cur_row = nid, nrow
        seen: set[tuple[str, str]] = {(cur_nid, cur_row)}
        for _ in range(_MAX_ALIAS_DEPTH):
            arecs = (aliases_by_sess.get(cur_nid) or {}).get(cur_row)
            if not arecs:
                break
            nxt_nid = arecs[-1].get('target_native_id') or ''
            nxt_row = arecs[-1].get('target_row') or ''
            if not nxt_nid or not nxt_row or (nxt_nid, nxt_row) in seen:
                break
            cur_nid, cur_row = nxt_nid, nxt_row
            seen.add((cur_nid, cur_row))
        return cur_nid, cur_row

    def _apply_updates_to_entry(
        src_nid: str,
        src_row: str,
        entry_rec: dict[str, Any],
        *,
        alias_row: str | None = None,
    ) -> dict[str, Any]:
        data = json.loads(json.dumps(entry_rec.get('entry') or {}))
        part = entry_rec.get('part_index', 0)
        seq = entry_rec.get('seq')
        cand_updates: list[dict[str, Any]] = []
        cand_updates.extend(updates_by_key.get((src_nid, src_row, part), ()))
        if alias_row is not None and (native_id != src_nid or alias_row != src_row):
            cand_updates.extend(updates_by_key.get((native_id, alias_row, part), ()))
        if isinstance(seq, int):
            seen_ids = {id(u) for u in cand_updates}
            for u in updates_by_seq.get(seq, ()):
                if id(u) not in seen_ids:
                    cand_updates.append(u)
        for u in cand_updates:
            if _is_cause_active(u.get('caused_by_row'), u.get('caused_by_row_seq')):
                if isinstance(u.get('entry'), dict):
                    data = json.loads(json.dumps(u['entry']))
        cand_pu: list[dict[str, Any]] = []
        cand_pu.extend(pu_by_key.get((src_nid, src_row, part), ()))
        if alias_row is not None and (native_id != src_nid or alias_row != src_row):
            cand_pu.extend(pu_by_key.get((native_id, alias_row, part), ()))
        if isinstance(seq, int):
            seen_ids = {id(p) for p in cand_pu}
            for p in pu_by_seq.get(seq, ()):
                if id(p) not in seen_ids:
                    cand_pu.append(p)
        for p in cand_pu:
            if _is_cause_active(p.get('caused_by_row'), p.get('caused_by_row_seq')):
                if data.get('kind') == 'tool_call' and isinstance(data.get('body'), dict) and 'unanswered' in p:
                    data['body'] = {**data['body'], 'unanswered': bool(p['unanswered'])}
        return data

    # 3. Materialize every row & resolved entry belonging to `native_id` (self-contained: no cross-session aliases).
    # Each row item: {'row': nrow, 'row_seq': int, 'turn_id': str|None, 'written_ord': int|None, 'entries': list[dict]}
    # Each entry dict: {'part': int, 'data': dict, 'orig_seq': int|None, 'caused_by_row': str|None, 'late': bool}
    resolved_rows: dict[str, dict[str, Any]] = {}
    for row_idx, (nrow, (rseq, tid, wo)) in enumerate(sorted(own_row_meta.items(), key=lambda kv: (kv[1][0], kv[0]))):
        if row_idx % _DEADLINE_CHECK_STRIDE == 0:
            _check_deadline(deadline)
        row_entries: list[dict[str, Any]] = []
        if nrow in (entries_by_sess.get(native_id) or {}):
            for erec in entries_by_sess[native_id][nrow]:
                if not _is_cause_active(erec.get('caused_by_row'), erec.get('caused_by_row_seq')):
                    continue
                data = _apply_updates_to_entry(native_id, nrow, erec)
                part = erec.get('part_index', 0)
                row_entries.append({
                    'part': part,
                    'data': data,
                    'orig_seq': erec.get('seq'),
                    'caused_by_row': erec.get('caused_by_row'),
                    'turn_id': erec.get('turn_id') or tid,
                    'late': part >= 1000,
                })
        elif nrow in (aliases_by_sess.get(native_id) or {}):
            # Follow alias chain inside v1 to copy concrete rows directly into this self-contained v2 session.
            target_nid, target_row = _resolve_alias_target(native_id, nrow)
            if target_row in (entries_by_sess.get(target_nid) or {}):
                for erec in entries_by_sess[target_nid][target_row]:
                    if not _is_cause_active(erec.get('caused_by_row'), erec.get('caused_by_row_seq')):
                        continue
                    data = _apply_updates_to_entry(target_nid, target_row, erec, alias_row=nrow)
                    part = erec.get('part_index', 0)
                    row_entries.append({
                        'part': part,
                        'data': data,
                        'orig_seq': erec.get('seq'),
                        'caused_by_row': erec.get('caused_by_row'),
                        'turn_id': erec.get('turn_id') or tid,
                        'late': part >= 1000,
                    })
            elif target_row in (wlinks_by_sess.get(target_nid) or {}):
                for wrec in sorted(wlinks_by_sess[target_nid][target_row], key=lambda w: w.get('link_order', 0)):
                    src_seq = wrec.get('src_seq')
                    src_erec = entry_by_seq.get(src_seq) if isinstance(src_seq, int) else None
                    if src_erec is not None:
                        data = _apply_updates_to_entry(
                            wrec.get('src_native_id') or target_nid, wrec.get('src_row') or target_row,
                            src_erec, alias_row=nrow,
                        )
                        row_entries.append({
                            'part': wrec.get('link_order', len(row_entries)),
                            'data': data,
                            'orig_seq': src_seq,
                            'caused_by_row': None,
                            'late': False,
                        })
        elif nrow in (wlinks_by_sess.get(native_id) or {}):
            for wrec in sorted(wlinks_by_sess[native_id][nrow], key=lambda w: w.get('link_order', 0)):
                src_seq = wrec.get('src_seq')
                src_erec = entry_by_seq.get(src_seq) if isinstance(src_seq, int) else None
                if src_erec is not None:
                    data = _apply_updates_to_entry(
                        wrec.get('src_native_id') or native_id, wrec.get('src_row') or nrow,
                        src_erec, alias_row=nrow,
                    )
                    ki = wrec.get('kept_index')
                    if isinstance(ki, int) and data.get('kind') == 'compaction':
                        kept = (data.get('body') or {}).get('kept') or []
                        if 0 <= ki < len(kept) and isinstance(kept[ki], dict):
                            data = json.loads(json.dumps(kept[ki]))
                    row_entries.append({
                        'part': wrec.get('link_order', len(row_entries)),
                        'data': data,
                        'orig_seq': src_seq,
                        'caused_by_row': None,
                        'late': False,
                    })
        resolved_rows[nrow] = {
            'row': nrow,
            'row_seq': rseq,
            'turn_id': tid,
            'written_ord': wo,
            'entries': row_entries,
        }

    # 4. Content-preserving Claude v1 late-entry placement (part_index >= 1000).
    # Build active ToolCall index across active rows to check unique (call_row, call_id) match.
    active_rows = {
        nrow for nrow, rinfo in resolved_rows.items()
        if not _v1_is_row_abandoned(nrow, rinfo['row_seq'], None, False, sess_rewinds, written_ord=rinfo['written_ord'])
    }
    calls_by_id: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for nrow in active_rows:
        for ent in resolved_rows[nrow]['entries']:
            d = ent['data']
            if d.get('kind') == 'tool_call' and isinstance(d.get('body'), dict):
                cid_call = d['body'].get('call_id')
                if isinstance(cid_call, str) and cid_call:
                    calls_by_id.setdefault(cid_call, []).append((nrow, ent))

    degraded: list[str] = []
    moved_late: list[tuple[str, dict[str, Any]]] = []
    for nrow, rinfo in resolved_rows.items():
        kept_entries: list[dict[str, Any]] = []
        for ent in rinfo['entries']:
            if not ent['late']:
                kept_entries.append(ent)
                continue
            d = ent['data']
            cb_row = ent.get('caused_by_row')
            cid_res = (d.get('body') or {}).get('call_id') if d.get('kind') == 'tool_result' and isinstance(d.get('body'), dict) else None
            matches = calls_by_id.get(cid_res, ()) if isinstance(cid_res, str) and cid_res else ()
            if (isinstance(cb_row, str) and cb_row in active_rows and cb_row in resolved_rows
                    and len(matches) == 1):
                call_row, call_ent = matches[0]
                call_answered = not bool((call_ent['data'].get('body') or {}).get('unanswered', False))
                if call_answered:
                    # Keep ToolCall stored as unanswered=True so v2 clears it from the active result_link.
                    call_ent['data'] = {
                        **call_ent['data'],
                        'body': {**call_ent['data']['body'], 'unanswered': True},
                    }
                ent['result_link'] = {
                    'call_row': call_row,
                    'answers': call_answered,
                    'in_call_turn': harness in ('claude', 'agy'),
                }
                moved_late.append((cb_row, ent))
            else:
                # Ambiguous or missing cause/call: keep on the row v1 stored it with, no result_link.
                degraded.append(f'kept late entry on {nrow} without result_link')
                kept_entries.append(ent)
        rinfo['entries'] = kept_entries

    for target_row, ent in moved_late:
        existing_parts = {e['part'] for e in resolved_rows[target_row]['entries']}
        next_part = max(existing_parts, default=-1) + 1
        ent['part'] = next_part
        resolved_rows[target_row]['entries'].append(ent)

    # Ensure unique non-colliding part_index per row.
    for rinfo in resolved_rows.values():
        seen_parts: set[int] = set()
        next_free = 0
        for ent in rinfo['entries']:
            p = ent['part']
            if not isinstance(p, int) or p < 0 or p in seen_parts:
                while next_free in seen_parts:
                    next_free += 1
                p = next_free
            ent['part'] = p
            seen_parts.add(p)
            next_free = max(next_free, p + 1)

    # 5. Process media blobs (verify SHA-256 or degrade to unavailable text part).
    copied_media: dict[str, bytes] = {}
    for row_idx, rinfo in enumerate(resolved_rows.values()):
        if row_idx % _DEADLINE_CHECK_STRIDE == 0:
            _check_deadline(deadline)
        for ent in rinfo['entries']:
            ent['data'] = _process_entry_media(ent['data'], v1_media_blobs, copied_media, degraded)

    # 6. Build self-contained v2 log.jsonl records.
    ordered_rows = sorted(resolved_rows.values(), key=lambda r: (r['row_seq'], r['row']))
    log_lines: list[bytes] = []
    cur_offset = 0

    def _emit(rec: dict[str, Any]) -> tuple[int, int]:
        nonlocal cur_offset
        encoded = (json.dumps(rec, ensure_ascii=True, separators=(',', ':')) + '\n').encode('utf-8')
        o = cur_offset
        log_lines.append(encoded)
        cur_offset += len(encoded)
        return o, len(encoded)

    # 6a. Emit op='meta' with converted_from_v1 provenance (and native_read if proved in v1).
    converted_meta = {'schema': 1, 'conv_id': v1_conv_id, 'at': utc_now()}
    meta_rec: dict[str, Any] = {
        'op': 'meta',
        'native_id': native_id,
        'converted_from_v1': converted_meta,
    }
    if has_native_read:
        meta_rec['native_read'] = True
    _emit(meta_rec)

    # 6b. Emit turn_ord records in exact v1 ordinal order.
    v1_ords = turn_ords_by_sess.get(native_id) or {}
    if not v1_ords:
        # Synthesize turn_ord in row order if v1 had none (defensive for legacy/minimal logs).
        seen_t: list[tuple[str, int]] = []
        seen_t_set: set[str] = set()
        for rinfo in ordered_rows:
            tid = rinfo['turn_id']
            if isinstance(tid, str) and tid and tid not in seen_t_set:
                seen_t_set.add(tid)
                seen_t.append((tid, rinfo['row_seq']))
        for idx_o, (tid, rseq) in enumerate(seen_t):
            v1_ords[idx_o] = (tid, rseq)
    sorted_ords = sorted(v1_ords.items(), key=lambda kv: kv[0])
    for ord_idx, (tid, rs) in sorted_ords:
        rec_to: dict[str, Any] = {'op': 'turn_ord', 'native_id': native_id, 'ord': ord_idx, 'turn_id': tid}
        if rs is not None:
            rec_to['rs'] = rs
        _emit(rec_to)

    # 6c. Emit op='row' and op='entry' records (preserving v1 row_seq and assigning monotonic session_ord).
    next_seq = 1
    orig_seq_to_new: dict[int, int] = {}
    compaction_entry_loc: dict[tuple[str, int | None], tuple[int, int, int]] = {}  # (nrow, orig_seq) -> (new_seq, o, l)
    session_ord = 0
    max_row_seq = 0
    for row_idx, rinfo in enumerate(ordered_rows):
        if row_idx % _DEADLINE_CHECK_STRIDE == 0:
            _check_deadline(deadline)
        session_ord += 1
        nrow = rinfo['row']
        rseq = rinfo['row_seq']
        if rseq > max_row_seq:
            max_row_seq = rseq
        tid = rinfo['turn_id']
        ent_seqs: list[int] = []
        pending_entries: list[tuple[int, dict[str, Any]]] = []
        for ent in rinfo['entries']:
            seq_here = next_seq
            next_seq += 1
            ent_seqs.append(seq_here)
            if isinstance(ent.get('orig_seq'), int):
                orig_seq_to_new[ent['orig_seq']] = seq_here
            pending_entries.append((seq_here, ent))
        row_rec: dict[str, Any] = {
            'op': 'row',
            'native_id': native_id,
            'native_row': nrow,
            'row_seq': rseq,
            'session_ord': session_ord,
            'turn_id': tid,
            'boundary_seq': ent_seqs[-1] if ent_seqs else 0,
            'seqs': ent_seqs,
            'shareable': False,
        }
        _emit(row_rec)
        for seq_here, ent in pending_entries:
            ent_tid = ent.get('turn_id') or tid or 'preamble'
            erec_out: dict[str, Any] = {
                'op': 'entry',
                'seq': seq_here,
                'row_seq': rseq,
                'session_ord': session_ord,
                'turn_id': ent_tid,
                'native_id': native_id,
                'native_row': nrow,
                'part_index': ent['part'],
                'entry': ent['data'],
            }
            if ent.get('result_link') is not None:
                erec_out['result_link'] = ent['result_link']
            eo, el = _emit(erec_out)
            if ent['data'].get('kind') == 'compaction':
                compaction_entry_loc[(nrow, ent.get('orig_seq'))] = (seq_here, eo, el)
                compaction_entry_loc.setdefault((nrow, None), (seq_here, eo, el))

    # 6d. Emit resolved op='turn' records onto native_id (materializing parent turn meta for forks/copies).
    emitted_turn_tids: set[str] = set()
    for tid_own, trecs in (turns_by_sess.get(native_id) or {}).items():
        emitted_turn_tids.add(tid_own)
        for trec in trecs:
            if not _is_cause_active(trec.get('caused_by_row'), trec.get('caused_by_row_seq')):
                continue
            out_t = {k: v for k, v in trec.items() if k not in ('caused_by_row', 'caused_by_row_seq')}
            out_t['native_id'] = native_id
            _emit(out_t)
    # Materialize any parent turn metadata for turns whose op='turn' lived only on an ancestor in v1.
    for _, (tid_ord, _) in sorted_ords:
        if tid_ord in emitted_turn_tids:
            continue
        for anc in ancestor_nids[1:]:
            anc_trecs = (turns_by_sess.get(anc) or {}).get(tid_ord)
            if anc_trecs:
                for trec in anc_trecs:
                    if not _is_cause_active(trec.get('caused_by_row'), trec.get('caused_by_row_seq')):
                        continue
                    out_t = {k: v for k, v in trec.items() if k not in ('caused_by_row', 'caused_by_row_seq')}
                    out_t['native_id'] = native_id
                    _emit(out_t)
                emitted_turn_tids.add(tid_ord)
                break

    # 6e. Re-emit rewinds for native_id (remapping off_seqs/on_seqs to new seqs).
    v2_rewinds: list[dict[str, Any]] = []
    for rw in sess_rewinds:
        rw_out = {k: v for k, v in rw.items() if k not in ('log_o', 'log_l', 'off_rows', 'on_rows', 'off_seqs', 'on_seqs', 'off_row_seqs', 'on_row_seqs', 'off_kept', 'on_kept')}
        rw_out['session_native_id'] = native_id
        if rw.get('mode') == 'rows':
            off_rows = sorted(rw.get('off_rows') or ())
            on_rows = sorted(rw.get('on_rows') or ())
            off_seqs = sorted(orig_seq_to_new[s] for s in (rw.get('off_seqs') or ()) if s in orig_seq_to_new)
            on_seqs = sorted(orig_seq_to_new[s] for s in (rw.get('on_seqs') or ()) if s in orig_seq_to_new)
            off_rseqs = sorted(rw.get('off_row_seqs') or ())
            on_rseqs = sorted(rw.get('on_row_seqs') or ())
            rw_log: dict[str, Any] = {
                'op': 'rewind',
                'native_id': native_id,
                'off_rows': off_rows,
                'on_rows': on_rows,
                'off_seqs': off_seqs,
                'on_seqs': on_seqs,
                'off_row_seqs': off_rseqs,
                'on_row_seqs': on_rseqs,
            }
            if rw.get('off_kept'):
                rw_log['off_kept'] = [
                    [orig_seq_to_new[p[0]], p[1]] for p in rw['off_kept']
                    if isinstance(p, (list, tuple)) and len(p) == 2 and p[0] in orig_seq_to_new
                ]
            if rw.get('on_kept'):
                rw_log['on_kept'] = [
                    [orig_seq_to_new[p[0]], p[1]] for p in rw['on_kept']
                    if isinstance(p, (list, tuple)) and len(p) == 2 and p[0] in orig_seq_to_new
                ]
            ro, rl = _emit(rw_log)
            rw_out['log_o'] = ro
            rw_out['log_l'] = rl
        else:
            if isinstance(rw_out.get('cut_seq'), int) and rw_out['cut_seq'] in orig_seq_to_new:
                rw_out['cut_seq'] = orig_seq_to_new[rw_out['cut_seq']]
            if isinstance(rw_out.get('at_seq'), int) and rw_out['at_seq'] in orig_seq_to_new:
                rw_out['at_seq'] = orig_seq_to_new[rw_out['at_seq']]
        v2_rewinds.append(rw_out)

    # 6f. Rebuild compactions list pointing at new v2 compaction entry offsets/seqs.
    v2_compactions: list[dict[str, Any]] = []
    for comp in v1_sess.get('compactions') or ():
        if not isinstance(comp, dict):
            continue
        crow = comp.get('native_row', '')
        orig_cseq = comp.get('seq')
        loc = compaction_entry_loc.get((crow, orig_cseq)) or compaction_entry_loc.get((crow, None))
        comp_out = dict(comp)
        if loc is not None:
            comp_out['seq'] = loc[0]
            if comp_out.get('has_covers'):
                comp_out['log_o'] = loc[1]
                comp_out['log_l'] = loc[2]
        elif comp_out.get('has_covers') and isinstance(comp.get('log_o'), int) and comp['log_o'] in entries_by_off:
            # Hydrate covers inline if entry offset didn't match.
            rec_c = entries_by_off[comp['log_o']]
            covers = ((rec_c.get('entry') or {}).get('body') or {}).get('covers') or []
            comp_out['covers'] = list(covers)
            comp_out.pop('has_covers', None)
            comp_out.pop('log_o', None)
            comp_out.pop('log_l', None)
        v2_compactions.append(comp_out)

    # 7. Write media blobs, log.jsonl, position.json, and rebuild index.dat inside staged_fd.
    if copied_media:
        media_fd = _ensure_private_dir_at(staged_fd, 'media')
        try:
            for digest, blob in copied_media.items():
                _check_deadline(deadline)
                _write_private_atomic_at(media_fd, digest, blob)
        finally:
            os.close(media_fd)

    _check_deadline(deadline)
    full_log_bytes = b''.join(log_lines)
    _write_private_atomic_at(staged_fd, 'log.jsonl', full_log_bytes)

    v2_sess = normalized_store._new_session_meta(harness, native_id)
    v2_sess.update({
        'unshared': True,
        'converted_from_v1': converted_meta,
        'state': None,
        'state_file': None,
        'row_count': len(ordered_rows),
        'turn_count': len(sorted_ords),
        'next_session_ord': session_ord + 1,
        'first_row': ordered_rows[0]['row'] if ordered_rows else None,
        'last_row': ordered_rows[-1]['row'] if ordered_rows else None,
        'last_row_seq': max_row_seq,
        'cwd': v1_sess.get('cwd'),
        'title': v1_sess.get('title'),
        'system': v1_sess.get('system'),
        'gap': v1_sess.get('gap'),
        'summary': v1_sess.get('summary'),
        'lost': list(v1_sess.get('lost') or ()),
        'compactions': v2_compactions,
        'unresolved': False,
    })
    log_gen = uid()
    v2_pos: dict[str, Any] = {
        'schema': normalized_store.STORE_SCHEMA,
        'conv_id': new_conv_id,
        'log_gen': log_gen,
        'log_offset': len(full_log_bytes),
        'next_seq': next_seq,
        'last_seq': next_seq - 1,
        'next_row_seq': max(max_row_seq + 1, v1_pos.get('next_row_seq', 1)),
        'last_row_seq': max_row_seq,
        'schema_version': v1_pos.get('schema_version', nt.SCHEMA_VERSION),
        'catalog_version': v1_pos.get('catalog_version', nt.CATALOG_VERSION),
        'sessions': {skey: v2_sess},
        'rewinds': v2_rewinds,
        'applied_cuts': [],
    }
    _write_private_atomic_at(
        staged_fd, 'position.json',
        json.dumps(v2_pos, ensure_ascii=True, separators=(',', ':')).encode('utf-8'),
    )
    _check_deadline(deadline)
    idx_reader = transcripts.ReadExecutor(deadline=deadline, _validate=lambda: None) if deadline is not None else None
    try:
        idx = normalized_index.rebuild_index(staged_fd, log_gen, len(full_log_bytes), reader=idx_reader)
    except transcripts._ReadDeadline:
        raise _BudgetExceeded('time budget reached while indexing converted conversation') from None
    idx.close()
    return degraded


# ---------------------------------------------------------------------------
# Leftover staging reaper & atomic publish
# ---------------------------------------------------------------------------


def _pid_is_dead(pid: int) -> bool:
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return True


def _reap_stale_staging_locked(store_fd: int) -> None:
    """Reap leftover `.migrate-*` directories only while holding exclusive v2 lock and only when owner PID is dead/stale."""
    now_ts = time.time()
    try:
        names = list(os.listdir(store_fd))
    except OSError:
        return
    for name in names:
        if not name.startswith(_STAGING_PREFIX):
            continue
        try:
            st = os.lstat(name, dir_fd=store_fd)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        # Staging name format: .migrate-<pid>-<uid>
        parts = name[len(_STAGING_PREFIX):].split('-', 1)
        owner_pid = int(parts[0]) if parts and parts[0].isdigit() else -1
        if owner_pid == os.getpid():
            continue
        if _pid_is_dead(owner_pid) or (now_ts - st.st_mtime) > _STALE_STAGING_SECONDS:
            _remove_dir_tree_at(store_fd, name)


def _load_v1_registry(agent_dir: Path) -> dict[str, str]:
    """Read and validate `normalized/conversations.json` with O_NOFOLLOW + size cap."""
    v1_dir = agent_dir / LEGACY_DIR
    dir_fd = -1
    try:
        dir_fd = _open_dir_nofollow(v1_dir)
    except FileNotFoundError:
        return {}
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise _UnconvertibleError('normalized/ is a symlink or not a directory') from None
        raise _UnconvertibleError(f'normalized/ unreadable: {error}') from None
    try:
        try:
            raw = _read_regular_bytes(dir_fd, 'conversations.json', _MAX_REGISTRY_BYTES)
        except FileNotFoundError:
            return {}
        except _UnconvertibleError:
            raise
        except Exception as error:
            raise _UnconvertibleError(f'normalized/conversations.json unreadable: {error}') from None
        try:
            data = json.loads(raw.decode('utf-8'))
        except Exception as error:
            raise _UnconvertibleError(f'damaged normalized/conversations.json: {error}') from None
        if not isinstance(data, dict) or data.get('schema') != 1 or not isinstance(data.get('sessions'), dict):
            raise _UnconvertibleError('invalid normalized/conversations.json schema')
        out: dict[str, str] = {}
        for skey, cid in data['sessions'].items():
            if not isinstance(skey, str) or ':' not in skey or not isinstance(cid, str) or not _CONV_ID_RE.match(cid):
                raise _UnconvertibleError(f'invalid session mapping in normalized/conversations.json: {skey!r}')
            out[skey] = cid
        return out
    finally:
        with suppress(OSError):
            os.close(dir_fd)


def _load_v2_registry_readonly(agent_dir: Path) -> dict[str, str]:
    dir_fd = -1
    try:
        dir_fd = _open_dir_nofollow(agent_dir / STORE_DIR)
        raw = _read_regular_bytes(dir_fd, 'conversations.json', _MAX_REGISTRY_BYTES)
        data = json.loads(raw.decode('utf-8'))
        if isinstance(data, dict) and isinstance(data.get('sessions'), dict):
            return {k: v for k, v in data['sessions'].items() if isinstance(k, str) and isinstance(v, str)}
    except Exception:
        pass
    finally:
        if dir_fd >= 0:
            with suppress(OSError):
                os.close(dir_fd)
    return {}


def _is_v2_registered(v2_sessions: Mapping[str, str], harness: str, native_id: str) -> bool:
    if normalized_store._session_key(harness, native_id) in v2_sessions:
        return True
    return any(k.partition(':')[2] == native_id for k in v2_sessions)


def _agent_directories(scope: Path) -> list[Path]:
    agents_dir = scope / 'state' / 'agents'
    if not agents_dir.is_dir() or agents_dir.is_symlink():
        return []
    out: list[Path] = []
    try:
        for entry in sorted(agents_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir():
                continue
            if (entry / LEGACY_DIR).exists() or (entry / LEGACY_DIR).is_symlink():
                out.append(entry)
    except OSError:
        return []
    return out


# ---------------------------------------------------------------------------
# Public migration, update, and doctor entry points
# ---------------------------------------------------------------------------


def _process_agent(
    root: Path,
    agent_dir: Path,
    *,
    apply: bool,
    deadline: float | None,
    skip_recorded_unconvertible: bool = False,
) -> dict[str, Any]:
    """Inspect or convert one agent's `normalized/` store. Never touches `normalized/`."""
    report: dict[str, Any] = {
        'agent': agent_dir.name,
        'converted': [],
        'would_convert': [],
        'skipped': [],
        'deferred': [],
        'unconvertible': [],
        'timed_out': False,
    }
    try:
        v1_sessions = _load_v1_registry(agent_dir)
    except _UnconvertibleError as error:
        fp = legacy_fingerprint(agent_dir)
        entry = {'session': '*', 'conv_id': None, 'reason': str(error)}
        report['unconvertible'].append(entry)
        if apply:
            _record_unconvertible(agent_dir, '*', v1_conv_id=None, reason=str(error), fingerprint=fp)
        return report

    if not v1_sessions:
        return report

    v2_sessions = _load_v2_registry_readonly(agent_dir)
    try:
        properties = records.properties(agent_dir / 'properties.json')
    except Exception as error:
        reason = f'unreadable agent properties.json: {error}'
        for skey, v1_cid in v1_sessions.items():
            if _is_v2_registered(v2_sessions, skey.partition(':')[0], skey.partition(':')[2]):
                continue
            report['unconvertible'].append({'session': skey, 'conv_id': v1_cid, 'reason': reason})
            if apply:
                _record_unconvertible(agent_dir, skey, v1_conv_id=v1_cid, reason=reason,
                                      fingerprint=legacy_fingerprint(agent_dir, v1_cid))
        return report

    try:
        _, lineage_rows = sessions.effective(agent_dir, properties)
    except Exception:
        lineage_rows = []

    agent_ino = os.stat(agent_dir).st_ino
    for skey, v1_cid in sorted(v1_sessions.items()):
        if deadline is not None and time.monotonic() >= deadline:
            report['timed_out'] = True
            break
        harness, _, native_id = skey.partition(':')
        if not harness or not native_id:
            continue
        if _is_v2_registered(v2_sessions, harness, native_id):
            report['skipped'].append({'session': skey, 'reason': 'already in normalized-2'})
            continue
        existing_unconv = _active_unconvertible_entry(agent_dir, skey)
        if existing_unconv is not None and skip_recorded_unconvertible:
            report['unconvertible'].append({
                'session': skey, 'conv_id': v1_cid, 'reason': existing_unconv['reason'],
            })
            continue
        status, reason = _probe_native_absence(
            root, agent_dir, properties, lineage_rows, harness, native_id, deadline=deadline,
        )
        if status == 'present':
            report['skipped'].append({'session': skey, 'reason': 'harness file is present'})
            continue
        if status != 'absent':
            report['skipped'].append({'session': skey, 'reason': f'harness storage unreadable: {reason}'})
            continue

        # Proven native_absent=True and not in normalized-2.
        if not apply:
            if existing_unconv is not None:
                report['unconvertible'].append({
                    'session': skey, 'conv_id': v1_cid, 'reason': existing_unconv['reason'],
                })
                continue
            # Lightly verify v1 position.json / log_offset in dry-run so doctor/dry-run separates damaged stores.
            try:
                _snapshot_v1_conversation(agent_dir, v1_cid, deadline=deadline)
            except _BudgetExceeded:
                report['timed_out'] = True
                break
            except _DeferredError as derr:
                report['deferred'].append({'session': skey, 'reason': str(derr)})
                continue
            except _UnconvertibleError as uerr:
                report['unconvertible'].append({'session': skey, 'conv_id': v1_cid, 'reason': str(uerr)})
                continue
            report['would_convert'].append({'session': skey, 'conv_id': v1_cid})
            continue

        # Apply mode: check live-agent safety, snapshot v1, stage v2 privately, publish atomically under v2 lock.
        busy_reason = _agent_is_busy(agent_dir, properties, native_id)
        if busy_reason is not None:
            report['deferred'].append({'session': skey, 'reason': busy_reason})
            continue
        try:
            v1_pos, v1_log_bytes, v1_media_blobs = _snapshot_v1_conversation(agent_dir, v1_cid, deadline=deadline)
        except _BudgetExceeded:
            report['timed_out'] = True
            break
        except _DeferredError as derr:
            report['deferred'].append({'session': skey, 'reason': str(derr)})
            continue
        except _UnconvertibleError as uerr:
            fp = legacy_fingerprint(agent_dir, v1_cid)
            report['unconvertible'].append({'session': skey, 'conv_id': v1_cid, 'reason': str(uerr)})
            _record_unconvertible(agent_dir, skey, v1_conv_id=v1_cid, reason=str(uerr), fingerprint=fp)
            continue

        v2_root = agent_dir / STORE_DIR
        v2_root.mkdir(mode=_DIR_MODE, exist_ok=True)
        staging_name = f'{_STAGING_PREFIX}{os.getpid()}-{uid()[:12]}'
        new_conv_id = uid()
        parent_fd = -1
        staged_fd = -1
        published = False
        try:
            parent_fd = _open_dir_nofollow(v2_root)
            staged_fd = _ensure_private_dir_at(parent_fd, staging_name)
            degraded = _convert_v1_to_v2_staged(
                staged_fd, new_conv_id, v1_cid, v1_pos, v1_log_bytes, v1_media_blobs, harness, native_id,
                deadline=deadline,
            )
            os.close(staged_fd)
            staged_fd = -1

            # Acquire exclusive v2 lock non-blocking, revalidate inode & registry, publish atomically.
            with _nonblocking_store_lock(v2_root, create=True) as store_fd:
                assert store_fd is not None
                _reap_stale_staging_locked(store_fd)
                if os.stat(agent_dir).st_ino != agent_ino:
                    raise _DeferredError('agent directory changed during staging')
                reg = normalized_store._load_registry(store_fd)
                if normalized_store._find_conversation_by_native_id(reg, harness, native_id) is not None:
                    report['skipped'].append({'session': skey, 'reason': 'registered in normalized-2 meanwhile'})
                    continue
                os.rename(staging_name, new_conv_id, src_dir_fd=store_fd, dst_dir_fd=store_fd)
                with suppress(OSError):
                    os.fsync(store_fd)
                normalized_store._register_session(reg, harness, native_id, new_conv_id)
                normalized_store._save_registry(store_fd, reg)
                _clear_unconvertible_entry(store_fd, agent_dir, skey)
                published = True
                v2_sessions[skey] = new_conv_id
                report['converted'].append({
                    'session': skey, 'from_conv_id': v1_cid, 'to_conv_id': new_conv_id,
                    **({'degraded': degraded} if degraded else {}),
                })
        except _BudgetExceeded:
            report['timed_out'] = True
            break
        except _DeferredError as derr:
            report['deferred'].append({'session': skey, 'reason': str(derr)})
        except _UnconvertibleError as uerr:
            fp = legacy_fingerprint(agent_dir, v1_cid)
            report['unconvertible'].append({'session': skey, 'conv_id': v1_cid, 'reason': str(uerr)})
            _record_unconvertible(agent_dir, skey, v1_conv_id=v1_cid, reason=str(uerr), fingerprint=fp)
        finally:
            if staged_fd >= 0:
                with suppress(OSError):
                    os.close(staged_fd)
            if parent_fd >= 0:
                if not published:
                    _remove_dir_tree_at(parent_fd, staging_name)
                with suppress(OSError):
                    os.close(parent_fd)

    return report


def migrate_scope(
    root: Path,
    *,
    apply: bool = False,
    deadline: float | None = None,
    skip_recorded_unconvertible: bool = False,
) -> dict[str, Any]:
    """Inspect or convert all eligible file-gone v1 stores in one universe scope."""
    root = Path(root)
    agents_out: list[dict[str, Any]] = []
    timed_out = False
    for agent_dir in _agent_directories(root):
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            break
        res = _process_agent(
            root, agent_dir, apply=apply, deadline=deadline,
            skip_recorded_unconvertible=skip_recorded_unconvertible,
        )
        if any(res[k] for k in ('converted', 'would_convert', 'deferred', 'unconvertible')) or res['timed_out']:
            agents_out.append(res)
        if res['timed_out']:
            timed_out = True
            break
    return {
        'universe': str(root),
        'apply': apply,
        'converted': sum(len(a['converted']) for a in agents_out),
        'would_convert': sum(len(a['would_convert']) for a in agents_out),
        'deferred': sum(len(a['deferred']) for a in agents_out),
        'unconvertible': sum(len(a['unconvertible']) for a in agents_out),
        'timed_out': timed_out,
        'agents': agents_out,
    }


def migrate_tree(
    root: Path,
    *,
    apply: bool = False,
    recursive: bool = False,
    deadline: float | None = None,
    skip_recorded_unconvertible: bool = False,
) -> dict[str, Any]:
    """Inspect or convert file-gone v1 stores across `root` (and subverses when `recursive=True`)."""
    root = Path(root)
    scopes = list(universe.tree(root)) if recursive else [root]
    scope_results: list[dict[str, Any]] = []
    timed_out = False
    for scope in scopes:
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            break
        res = migrate_scope(
            scope, apply=apply, deadline=deadline,
            skip_recorded_unconvertible=skip_recorded_unconvertible,
        )
        scope_results.append(res)
        if res['timed_out']:
            timed_out = True
            break
    # Clear any stale update-error status on a clean applied manual run.
    if apply and not timed_out:
        for scope in scopes:
            status_path = scope / UPDATE_STATUS_FILE
            if status_path.exists():
                with suppress(OSError):
                    status_path.unlink()
    return {
        'universe': str(root),
        'apply': apply,
        'recursive': recursive,
        'converted': sum(s['converted'] for s in scope_results),
        'would_convert': sum(s['would_convert'] for s in scope_results),
        'deferred': sum(s['deferred'] for s in scope_results),
        'unconvertible': sum(s['unconvertible'] for s in scope_results),
        'timed_out': timed_out,
        'scopes': scope_results,
    }


def after_update(scopes: Sequence[Path], *, deadline: float | None = None) -> dict[str, Any]:
    """Run bounded v1->v2 conversion during `mv2 update` (`plugins migrate --apply`).

    Enforces `deadline` (default `SECONDS` = 60 s) both between conversations and inside each
    conversation's snapshot, replay, media, and index-rebuild loops, discarding any unfinished
    staging folder cleanly on timeout. Never raises or changes migrate's exit code. Persists
    any unexpected error or timeout under `state/migrations/transcript-store-v2.json` so
    `mv2 doctor` always surfaces it.
    """
    budget = time.monotonic() + SECONDS if deadline is None else deadline
    totals = {'converted': 0, 'deferred': 0, 'unconvertible': 0, 'timed_out': False, 'errors': []}
    for scope in scopes:
        scope = Path(scope)
        status_path = scope / UPDATE_STATUS_FILE
        if time.monotonic() >= budget:
            totals['timed_out'] = True
            try:
                write_json_file(status_path, {
                    'schema': 1, 'at': utc_now(), 'state': 'incomplete',
                    'reason': 'time budget reached before finishing this universe',
                })
            except OSError:
                pass
            continue
        try:
            res = migrate_scope(scope, apply=True, deadline=budget, skip_recorded_unconvertible=True)
            totals['converted'] += res['converted']
            totals['deferred'] += res['deferred']
            totals['unconvertible'] += res['unconvertible']
            if res['timed_out']:
                totals['timed_out'] = True
                write_json_file(status_path, {
                    'schema': 1, 'at': utc_now(), 'state': 'incomplete',
                    'reason': 'time budget reached before converting all older transcripts',
                })
            elif status_path.exists():
                with suppress(OSError):
                    status_path.unlink()
        except Exception as error:
            totals['errors'].append(f'{scope}: {error}')
            with suppress(OSError):
                write_json_file(status_path, {
                    'schema': 1, 'at': utc_now(), 'state': 'error', 'reason': str(error),
                })
    return totals


_MAX_DOCTOR_UNCONV_DETAILS = 5


def _doctor_agent_label(agent_dir: Path) -> str:
    """Bounded, fail-silent display label `name (id)` or `id` for `mv2 doctor`."""
    dir_fd = -1
    try:
        dir_fd = _open_dir_nofollow(agent_dir)
        raw = _read_regular_bytes(dir_fd, 'properties.json', _MAX_REGISTRY_BYTES)
        data = json.loads(raw.decode('utf-8'))
        name = data.get('name') if isinstance(data, dict) else None
        if isinstance(name, str) and name.strip() and name.strip() != agent_dir.name:
            return f'{name.strip()} ({agent_dir.name})'
    except Exception:
        pass
    finally:
        if dir_fd >= 0:
            with suppress(OSError):
                os.close(dir_fd)
    return agent_dir.name


def doctor_problems(root: Path, scope: Path) -> list[str]:
    """Read-only `mv2 doctor` diagnostics for unconverted or damaged `normalized/` stores."""
    problems: list[str] = []
    dry_cmd = (
        'mv2 migrate-transcripts'
        if Path(scope) == Path(root)
        else f'mv2 -u {shlex.quote(str(scope))} migrate-transcripts'
    )
    cmd = f'{dry_cmd} --apply'
    # 1. Surface any recorded failed/incomplete update conversion pass.
    status_path = Path(scope) / UPDATE_STATUS_FILE
    if status_path.is_file() and not status_path.is_symlink():
        try:
            status = read_json_file(status_path)
            if isinstance(status, dict) and status.get('state') in ('error', 'incomplete'):
                reason = status.get('reason') or status.get('state')
                problems.append(
                    f'Older transcript conversion did not finish during the last update ({reason}): run {cmd}'
                )
        except Exception:
            pass

    # 2. Scan agents in this scope read-only (bounded 5 s budget per scope so doctor stays fast).
    eligible_agents = 0
    eligible_convs = 0
    unconv_entries: list[tuple[Path, list[str], int]] = []
    scan_deadline = time.monotonic() + 5.0
    for agent_dir in _agent_directories(Path(scope)):
        if time.monotonic() >= scan_deadline:
            break
        res = _process_agent(Path(scope), agent_dir, apply=False, deadline=scan_deadline)
        if res['would_convert'] or res['deferred']:
            eligible_agents += 1
            eligible_convs += len(res['would_convert']) + len(res['deferred'])
        if res['unconvertible']:
            reasons: list[str] = []
            for item in res['unconvertible']:
                r = item.get('reason')
                if isinstance(r, str) and r and r not in reasons:
                    reasons.append(r)
            unconv_entries.append((agent_dir, reasons, len(res['unconvertible'])))

    if eligible_agents:
        problems.append(
            f'{eligible_agents} agent(s) have older stored transcripts in normalized/ whose harness files are gone '
            f'({eligible_convs} conversation(s)): run {cmd}'
        )
    for agent_dir, reasons, conv_count in unconv_entries[:_MAX_DOCTOR_UNCONV_DETAILS]:
        label = _doctor_agent_label(agent_dir)
        detail = '; '.join(reasons[:2]) or 'damaged store'
        summary = f'{conv_count} conversation(s): {detail}' if conv_count > 1 else detail
        problems.append(
            f'{label}: damaged older transcripts in {agent_dir / LEGACY_DIR} ({summary}); '
            f'mv2 migrate-transcripts will not convert it as is (if it can be repaired, run {cmd})'
        )
    if len(unconv_entries) > _MAX_DOCTOR_UNCONV_DETAILS:
        remaining = len(unconv_entries) - _MAX_DOCTOR_UNCONV_DETAILS
        problems.append(
            f'{remaining} more agent(s) have damaged older transcripts in normalized/; '
            f'run {dry_cmd} to list all'
        )
    return problems


# ---------------------------------------------------------------------------
# Guarded store hooks: returned-file retirement (reusable by Rule B1) & unconvertible error
# ---------------------------------------------------------------------------


def _remove_dir_tree_at(parent_fd: int, name: str) -> None:
    """Best-effort no-follow removal of a private directory inside `parent_fd`."""
    try:
        dir_fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except OSError:
        with suppress(OSError):
            os.unlink(name, dir_fd=parent_fd)
        return
    try:
        for entry in list(os.listdir(dir_fd)):
            try:
                st = os.lstat(entry, dir_fd=dir_fd)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                _remove_dir_tree_at(dir_fd, entry)
            else:
                with suppress(OSError):
                    os.unlink(entry, dir_fd=dir_fd)
    finally:
        with suppress(OSError):
            os.close(dir_fd)
    with suppress(OSError):
        os.rmdir(name, dir_fd=parent_fd)


def cleanup_unreferenced_conv(store_fd: int, registry: Mapping[str, Any], old_conv_id: str) -> None:
    """Best-effort remove `old_conv_id` under `_store_lock` when no session in `registry` references it."""
    if not _CONV_ID_RE.match(old_conv_id):
        return
    if old_conv_id in (registry.get('sessions') or {}).values():
        return
    _remove_dir_tree_at(store_fd, old_conv_id)


def _entry_identity_digest(data: Mapping[str, Any]) -> str:
    """Stable content digest for coverage checks (ignores mutable answered/context/cursor state)."""
    kind = data.get('kind')
    body = data.get('body') if isinstance(data.get('body'), Mapping) else {}
    summary: dict[str, Any] = {'kind': kind, 'role': data.get('role')}
    if kind in ('prompt', 'text'):
        parts = body.get('parts') if isinstance(body.get('parts'), list) else []
        summary['parts'] = [
            (p.get('kind'), p.get('text') if p.get('kind') == 'text' else p.get('media_ref') or p.get('mime_type'))
            for p in parts if isinstance(p, Mapping)
        ]
    elif kind in ('tool_call', 'tool_result'):
        summary['tool'] = body.get('tool')
        summary['call_id'] = body.get('call_id')
    elif kind == 'user_shell':
        summary['command'] = body.get('command')
    elif kind == 'command':
        summary['name'] = body.get('name')
        summary['arguments'] = body.get('arguments')
    elif kind == 'compaction':
        summary['summary'] = body.get('summary')
    else:
        summary['ref'] = data.get('ref')
    return hashlib.sha256(json.dumps(summary, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def stored_session_row_set(
    conv_fd: int,
    idx: normalized_index.HashIndex,
    position: Mapping[str, Any],
    harness: str,
    native_id: str,
    *,
    include_rewound: bool = False,
    reader=None,
) -> tuple[set[str], list[tuple[str, str]]]:
    """Return `(entry_rows, ordered_row_digests)` for `native_id` in `conv_fd` (shared with Rule B1)."""
    sess_pos = normalized_store._session_entry(position, harness, native_id) or normalized_store._new_session_meta(harness, native_id)
    rewinds = normalized_store._session_rewinds(position, native_id, conv_fd=conv_fd, reader=reader)
    has_rotate = bool(idx.get_all(normalized_index.rotate_alias_key(native_id)))
    written_fallbacks = normalized_store._written_source_fallbacks(
        position, sess_pos, native_id, conv_fd=conv_fd, idx=idx, reader=reader)
    row_state = normalized_store._SessionRowState(
        idx, position, sess_pos, native_id, rewinds,
        has_rotate=has_rotate, written_fallbacks=written_fallbacks,
    )
    entry_rows: set[str] = set()
    ordered_digests: list[tuple[str, str]] = []
    seen_rows: set[str] = set()
    log_fd = normalized_store._open_regular_at(conv_fd, 'log.jsonl', os.O_RDONLY) if position.get('log_offset', 0) > 0 else -1
    try:
        turn_count = sess_pos.get('turn_count', 0)
        for o in range(turn_count):
            if o % normalized_store._CHECK_STRIDE == 0 and reader is not None:
                reader.check()
            to_recs = idx.get_all(normalized_index.turn_ord_key(native_id, o))
            if not to_recs:
                continue
            tid = to_recs[-1]['t']
            for tr in idx.get_all(normalized_index.turn_rows_key(native_id, tid)):
                rname = tr.get('row')
                if not isinstance(rname, str) or not rname or rname in seen_rows:
                    continue
                seen_rows.add(rname)
                if log_fd < 0:
                    continue
                loaded, _, _ = normalized_store._load_entries_for_row(
                    idx, log_fd, native_id, rname,
                    is_cause_active=row_state.is_cause_active, rewinds=rewinds,
                    include_abandoned=include_rewound,
                )
                if loaded:
                    entry_rows.add(rname)
                    ordered_digests.append((rname, _entry_identity_digest(loaded[0].data)))
    finally:
        if log_fd >= 0:
            os.close(log_fd)
    return entry_rows, ordered_digests


def staged_covers_old(
    old_conv_fd: int,
    old_idx: normalized_index.HashIndex,
    old_position: Mapping[str, Any],
    new_conv_fd: int,
    new_idx: normalized_index.HashIndex,
    new_position: Mapping[str, Any],
    harness: str,
    native_id: str,
    *,
    check_edge_digests: bool = True,
    include_rewound: bool = False,
    reader=None,
) -> bool:
    """Return True only when staged `new_conv_fd` holds every entry-bearing row of `old_conv_fd`."""
    old_rows, old_digests = stored_session_row_set(
        old_conv_fd, old_idx, old_position, harness, native_id,
        include_rewound=include_rewound, reader=reader,
    )
    if not old_rows:
        return True
    new_rows, new_digests = stored_session_row_set(
        new_conv_fd, new_idx, new_position, harness, native_id,
        include_rewound=include_rewound, reader=reader,
    )
    if not old_rows.issubset(new_rows):
        return False
    if check_edge_digests and old_digests:
        new_digest_map = dict(new_digests)
        for edge_row, edge_digest in (old_digests[0], old_digests[-1]):
            if new_digest_map.get(edge_row) != edge_digest:
                return False
    return True


def try_retire_converted_session(
    store_fd: int,
    registry: dict[str, Any],
    adapter,
    session: SessionHandle,
    old_conv_id: str,
    old_conv_fd: int,
    old_position: Mapping[str, Any],
    *,
    harness: str,
    skey: str,
    generation: str | None = None,
    view=None,
    env: Mapping[str, str],
    delivered_ids: frozenset[str],
    launch_times: tuple[str, ...],
    max_rows: int | None = None,
    check_edge_digests: bool = True,
    include_rewound: bool = False,
    reader=None,
) -> tuple[str, bool]:
    """Stage a fresh private sync from a returned native file and swap `skey` only if it covers `old_conv_id`."""
    native_id = session.native_id
    assert native_id is not None
    new_conv_id = uid()
    swapped = False
    try:
        with normalized_store._conv_handle(store_fd, new_conv_id, create=True) as new_conv_fd:
            new_position = normalized_store._load_position(new_conv_fd, new_conv_id, reader=reader)
            new_idx = normalized_index.open_index(
                new_conv_fd, new_position['log_gen'], new_position['log_offset'],
                writable=True, reader=reader,
            )
            try:
                prior_state = None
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
                        written_through=None,
                        known_rows=frozenset(),
                        max_rows=max_rows,
                    )
                    try:
                        res = effects.call(adapter, 'normalize_incremental', req, reader=reader)
                    except (Denied, AgentGone):
                        raise
                    except (TranscriptUnavailable, transcripts.Unavailable, TranscriptRowsChanged):
                        return old_conv_id, False
                    except Exception:
                        return old_conv_id, False
                    if reader is not None:
                        reader.check()
                    if not isinstance(res, NormalizeIncrementalResult):
                        return old_conv_id, False
                    _, new_idx = normalized_store._apply_batch(
                        new_conv_fd, new_position, new_idx, harness, native_id, res,
                        matched_owners={}, view=view, reader=reader,
                    )
                    if res.state is not None:
                        prior_state = json.loads(json.dumps(dict(res.state), allow_nan=False))
                    if not res.has_more:
                        break
                with normalized_index.open_index(
                        old_conv_fd, old_position['log_gen'], old_position['log_offset'],
                        writable=False, reader=reader) as old_idx:
                    covered = staged_covers_old(
                        old_conv_fd, old_idx, old_position,
                        new_conv_fd, new_idx, new_position,
                        harness, native_id,
                        check_edge_digests=check_edge_digests,
                        include_rewound=include_rewound,
                        reader=reader,
                    )
                if not covered:
                    return old_conv_id, False
            finally:
                new_idx.close()
        normalized_store._register_session(registry, harness, native_id, new_conv_id)
        normalized_store._save_registry(store_fd, registry)
        swapped = True
        return new_conv_id, True
    finally:
        if not swapped:
            _remove_dir_tree_at(store_fd, new_conv_id)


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


def legacy_store_unconvertible_match(agent_dir: Path, harness: str, native_id: str) -> tuple[str, str] | None:
    """Bounded, fail-silent lookup in `normalized-2/unconvertible.json` returning `('session'|'store', reason)`."""
    if not isinstance(native_id, str) or not native_id:
        return None
    data = _load_unconvertible(agent_dir)
    entries = data.get('sessions')
    if not isinstance(entries, Mapping):
        return None
    skey = normalized_store._session_key(harness, native_id)
    kind = 'session'
    rec = entries.get(skey)
    if not isinstance(rec, Mapping):
        for key, val in entries.items():
            if isinstance(key, str) and key.partition(':')[2] == native_id and isinstance(val, Mapping):
                rec = val
                break
    if not isinstance(rec, Mapping):
        kind = 'store'
        rec = entries.get('*')
    if isinstance(rec, Mapping) and isinstance(rec.get('reason'), str) and rec['reason']:
        fp = rec.get('fingerprint')
        if legacy_fingerprint(agent_dir, rec.get('conv_id')) != fp:
            return None
        return kind, rec['reason']
    return None


def legacy_store_unconvertible_reason(agent_dir: Path, harness: str, native_id: str) -> str | None:
    """Bounded, fail-silent lookup in `normalized-2/unconvertible.json` for a damaged v1 conversation."""
    match = legacy_store_unconvertible_match(agent_dir, harness, native_id)
    return match[1] if match is not None else None


def legacy_store_gone_error(
    agent_dir: Path,
    harness: str,
    native_id: str,
    *,
    pending: bool = False,
) -> transcripts.Unavailable:
    """Return the legacy-store read error (Case 1 per-conversation, Case 2 store-wide Unavailable, or Case 4 pending Retry)."""
    match = legacy_store_unconvertible_match(agent_dir, harness, native_id)
    if match is not None:
        kind, reason = match
        if kind == 'session':
            return transcripts.Unavailable(
                f'An earlier version of mv2 stored this conversation, and its harness file is gone. '
                f'The older store is damaged ({reason}) and cannot be converted.',
                state='unavailable', retry=False, native_absent=True,
            )
        if pending:
            return transcripts.Retry(_LEGACY_STORE_WILDCARD_PENDING_MESSAGE, native_absent=True)
        return transcripts.Unavailable(
            _LEGACY_STORE_WILDCARD_UNAVAILABLE_MESSAGE, state='unavailable', retry=False, native_absent=True,
        )
    return transcripts.Unavailable(
        normalized_store._LEGACY_STORE_GONE_MESSAGE, state='unavailable', retry=False, native_absent=True,
    )
