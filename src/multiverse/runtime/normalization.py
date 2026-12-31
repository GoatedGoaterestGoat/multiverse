"""Core orchestration for normalized transcript reads and in-memory native writes.

Core owns session reconciliation, generation/cursor/tip paging, whole-turn
boundaries, version checks, scoped delivery attribution, target defaults and
output validation. Adapters implement NormalizerProvider in harnesses/types.py.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import os
import time
from pathlib import Path
from types import MappingProxyType
from typing import Any
from uuid import UUID

from ..harnesses.base import PARENT_AGY, PARENT_CLAUDE
from ..harnesses.types import (
    NormalizationOptions,
    NormalizedFile,
    NormalizedTurnSlice,
    NormalizeReadRequest,
    NormalizeReadResult,
    NormalizeWriteRequest,
    NormalizeWriteResult,
    TargetProvenance,
    TranscriptRowsChanged,
    TranscriptUnavailable,
)
from ..normalized_transcript import (
    CATALOG_VERSION,
    NormalizedTranscript,
    SCHEMA_VERSION,
    Turn as NormalizedTurn,
)
from ..plugins.access import Denied
from ..plugins.agent_files import AgentGone
from ..store import open_regular, read as read_json, retry_missing
from . import effects, model_choices, native, run_environment, transcripts

ENV_BYTES = 1 << 20
_LAUNCH_REQUEST_MAX_BYTES = 8 * 1024 * 1024  # valid launch requests with argv/env can exceed 256 KiB
_DELIVERY_LOCK_WAIT = 2.0
IDENTITY = frozenset((*PARENT_CLAUDE, *PARENT_AGY, 'CLAUDE_CODE_ENABLE_FUNCTION_HOOKS', 'CODEX_THREAD_ID'))


@dataclass(frozen=True, kw_only=True)
class NormalizedTranscriptPage:
    """One bounded, whole-turn page of a normalized transcript with paging cursors."""

    transcript: NormalizedTranscript
    next: str
    previous: str
    at_end: bool
    generation: str
    remaining: int | None = None


def _scrub_environment(environment):
    if environment is None:
        return MappingProxyType({})
    if not isinstance(environment, Mapping):
        raise ValueError('Normalization environment must be a mapping')
    result = {}
    for key, value in environment.items():
        if not isinstance(key, str) or not key or '=' in key or '\0' in key:
            raise ValueError('Invalid environment key')
        if value is not None and (not isinstance(value, str) or '\0' in value):
            raise ValueError('Invalid environment value')
        if not key.startswith('MV2_') and key not in IDENTITY:
            result[key] = value
    if sum(len(k.encode()) + len((v or '').encode()) + 2 for k, v in result.items()) > ENV_BYTES:
        raise ValueError('Environment is too large')
    return MappingProxyType(result)


def _valid_versions(values) -> bool:
    return (isinstance(values, tuple)
            and all(isinstance(v, int) and not isinstance(v, bool) and v >= 1 for v in values))


def _translate_unavailable(error: TranscriptUnavailable) -> transcripts.Unavailable:
    if error.retry and error.state == 'unavailable':
        return transcripts.Retry(error.reason, native_absent=error.native_absent)
    return transcripts.Unavailable(error.reason, retry=error.retry, state=error.state,
                                   native_absent=error.native_absent)


def options(adapter, *, environment=None) -> NormalizationOptions:
    """Read an adapter's normalization capabilities and supported versions (observe)."""
    effects.require('normalization_options', getattr(adapter, 'name', 'harness'))
    if native.adapter_hook(adapter, 'normalization_options') is None:
        name = getattr(adapter, 'name', 'this harness')
        return NormalizationOptions(reason=f'Transcript normalization is not implemented for {name} yet')
    env = _scrub_environment(environment if environment is not None else run_environment.launch(adapter))
    try:
        value = effects.call(adapter, 'normalization_options', environment=env)
    except (Denied, transcripts.Unavailable):
        raise
    except TranscriptUnavailable as error:
        raise _translate_unavailable(error) from None
    except Exception:
        raise transcripts.Unavailable('The harness could not describe its transcript normalization support',
                                      state='error') from None
    if (not isinstance(value, NormalizationOptions)
            or not _valid_versions(value.read_schema_versions)
            or not _valid_versions(value.read_catalog_versions)
            or not _valid_versions(value.write_schema_versions)
            or not _valid_versions(value.write_catalog_versions)
            or not isinstance(value.reason, str)):
        raise transcripts.Unavailable('The harness returned invalid normalization options', state='error')
    return value


def _delivered_ids(directory: Path, native_id: str | None, *, reader=None, blocking=True) -> frozenset[str]:
    """Wire message/attempt IDs submitted to `native_id` in this agent's delivery ledger."""
    if reader is not None:
        reader.check()
    if not native_id:
        return frozenset()
    from ..universe import mailbox

    deadline = time.monotonic() + _DELIVERY_LOCK_WAIT
    while True:
        try:
            snapshot = mailbox.delivery_observation_snapshot(directory, growing=True)
            break
        except BlockingIOError:
            if not blocking:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise transcripts.Retry('The inbox delivery record is busy; retry shortly') from None
            time.sleep(min(.01, remaining))
            if reader is not None:
                reader.check()
        except (OSError, ValueError, KeyError, RecursionError) as error:
            if isinstance(error, (FileNotFoundError, NotADirectoryError)) and not directory.is_dir():
                raise AgentGone(f'Agent folder {directory} is gone; it was removed or moved') from None
            raise transcripts.Unavailable('The inbox delivery record could not be read', state='error') from None
    if reader is not None:
        reader.check()
    found: set[str] = set()
    for idx, (logical, state) in enumerate(snapshot.items(), start=1):
        if reader is not None and idx % 64 == 0:
            reader.check()
        if not isinstance(state, dict):
            continue
        for attempt in state.get('attempts') or ():
            if not isinstance(attempt, dict):
                continue
            if attempt.get('native_session_id') != native_id:
                continue
            if attempt.get('mode') not in ('follow-up', 'steer', 'resume_prompt', None):
                continue
            if attempt.get('state') in ('error', 'unavailable', 'failed', 'cancelled', 'refused'):
                continue
            wire = attempt.get('native_message_id') or logical
            if isinstance(wire, str) and wire:
                found.add(wire)
            receipt = attempt.get('delivery_receipt')
            saved = receipt.get('value') if isinstance(receipt, dict) else None
            if isinstance(saved, dict):
                client_id = saved.get('client_message_id')
                if isinstance(client_id, str) and client_id:
                    found.add(client_id)
    return frozenset(found)


def _launch_times(directory: Path, *, reader=None) -> tuple[str, ...]:
    """Sorted aware ISO timestamps of launches recorded under `directory/launches` (nonblocking regular files only)."""
    if reader is not None:
        reader.check()
    launches = Path(directory) / 'launches'
    try:
        dir_fd = os.open(launches, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return ()
    try:
        times: list[str] = []
        for name in os.listdir(dir_fd):
            if reader is not None:
                reader.check()
            try:
                child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            except OSError:
                continue
            try:
                with open_regular('request.json', 'rb', follow=False, dir_fd=child_fd) as handle:
                    raw = handle.read(_LAUNCH_REQUEST_MAX_BYTES + 1)
                    if len(raw) > _LAUNCH_REQUEST_MAX_BYTES:
                        continue
                    data = json.loads(raw.decode('utf-8'))
            except (OSError, ValueError):
                continue
            finally:
                os.close(child_fd)
            if isinstance(data, dict):
                at = data.get('created_at') or data.get('started_at')
                if isinstance(at, str) and at:
                    times.append(at)
        times.sort()
        return tuple(times)
    except OSError:
        return ()
    finally:
        os.close(dir_fd)


def _launch_proven_dead(rt: Mapping[str, Any]) -> bool:
    """Return True only when this launch's local processes are positively proven gone (absent/zombie/reused).

    Follows attachments._gone's absent vs unknown distinction: an unavailable process_snapshot
    (timeout or inspection error) is unknown (returns False), never proof of exit. Never decides
    foreign-host or foreign-PID-namespace liveness from local PIDs or local boot time.
    """
    import socket
    import sys
    from . import attachments, listen_proof

    recorded_host = rt.get('host')
    if recorded_host is not None:
        if not isinstance(recorded_host, str) or not recorded_host or recorded_host != socket.gethostname():
            return False
    recorded_ns = rt.get('runner_pid_namespace')
    if recorded_ns is not None:
        if sys.platform.startswith('linux'):
            if not listen_proof.direct_checks_ok(rt):
                return False
        else:
            local_ns = listen_proof.pid_namespace()
            if local_ns is None or local_ns != recorded_ns:
                return False
    recorded_pids = [
        (rt.get(pk), rt.get(sk))
        for pk, sk in (('pid', 'pid_started'), ('runner_pid', 'runner_started'))
        if type(rt.get(pk)) is int and rt.get(pk) > 0
    ]
    if not recorded_pids:
        return False
    before_boot = attachments._before_boot(rt)
    observations: dict[int, tuple[bool, Any]] = {}
    return all(
        attachments._gone(
            pid,
            started,
            recorded_at=rt.get('started_at'),
            before_boot=before_boot,
            observations=observations,
        )
        for pid, started in recorded_pids
    )


_MAX_CLEANUP_BYTES = 65536
_TERMINAL_RUNTIME_STATES = ('stopped', 'failed', 'dormant')


def _cleanup_record_complete(directory: Path, launch_id: str) -> bool:
    """True only when `launches/<launch_id>/cleanup.json` is a validated complete teardown record for `launch_id`."""
    if not launch_id or launch_id in ('.', '..') or '/' in launch_id or '\\' in launch_id:
        return False
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    agent_fd = launches_fd = launch_fd = -1
    try:
        agent_fd = os.open(os.fspath(directory), dir_flags)
        launches_fd = os.open('launches', dir_flags, dir_fd=agent_fd)
        launch_fd = os.open(launch_id, dir_flags, dir_fd=launches_fd)
        from ..store import open_regular, retry_missing

        def _read_cleanup() -> bytes:
            with open_regular('cleanup.json', follow=False, dir_fd=launch_fd) as handle:
                raw = handle.read(_MAX_CLEANUP_BYTES + 1)
            if len(raw) > _MAX_CLEANUP_BYTES:
                raise ValueError('cleanup record exceeds size bound')
            return raw

        raw = retry_missing(_read_cleanup)
        cleanup = json.loads(raw.decode('utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    finally:
        for fd in (launch_fd, launches_fd, agent_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    return (
        isinstance(cleanup, Mapping)
        and cleanup.get('schema') == 1
        and cleanup.get('launch_id') == launch_id
        and cleanup.get('state') == 'complete'
        and isinstance(cleanup.get('errors'), list)
        and not cleanup['errors']
        and isinstance(cleanup.get('completed_at'), str)
        and bool(cleanup['completed_at'])
        and type(cleanup.get('pid')) is int
        and cleanup['pid'] > 0
    )


def _is_launch_proven_stopped(directory: Path, snapshot) -> bool:
    """Return True only when `snapshot`'s exact launch is positively proven stopped (never unknown or changed)."""
    snapshot.reader.check()
    try:
        from ..universe import records
        rt = records.runtime(Path(directory) / 'runtime.json')
    except (OSError, ValueError):
        return False
    if not isinstance(rt, Mapping):
        return False
    expected_launch = getattr(snapshot.session, 'launch_id', None)
    if not isinstance(expected_launch, str) or not expected_launch or rt.get('launch_id') != expected_launch:
        return False
    proven = _launch_proven_dead(rt)
    if not proven and rt.get('state') in _TERMINAL_RUNTIME_STATES:
        proven = _cleanup_record_complete(directory, expected_launch)
    snapshot.reader.check()
    return proven


def _is_current_in_turn(directory: Path, generation: str | None, snapshot) -> bool:
    """Whether `directory` is currently in a live turn on the conversation being read.

    An explicit `generation` naming a finished earlier generation is never in a turn, and
    stale runtime state whose recorded launch processes are positively proven dead is never
    treated as live.
    """
    if generation is not None:
        session = snapshot.session
        if session.native_id is None:
            return False
        if session.home is not None:
            if generation != transcripts._generation(session):
                return False
        else:
            # Home not recorded on properties yet: check if generation names a different native_id.
            try:
                parsed = transcripts._unpack(generation, transcripts.GENERATION_PREFIX)
            except ValueError:
                return False
            if parsed.get('n') != session.native_id or parsed.get('h') != session.harness:
                return False
    try:
        from ..universe import records
        rt = records.runtime(Path(directory) / 'runtime.json')
    except (OSError, ValueError):
        return False
    if not isinstance(rt, Mapping):
        return False
    if rt.get('state') in ('stopped', 'failed', 'dormant'):
        return False
    if not (rt.get('in_turn') is True or rt.get('status') == 'working'):
        return False
    if _launch_proven_dead(rt):
        return False
    return True


def read_normalized(
    root,
    directory,
    *,
    after=None,
    before=None,
    limit: int = 50,
    max_bytes: int = transcripts.DEFAULT_BYTES,
    tip=None,
    generation=None,
    include_media: bool = True,
) -> NormalizedTranscriptPage:
    """Read a bounded, whole-turn page of an agent's transcript in normalized form (observe)."""
    transcripts._bound(limit, 'limit', transcripts.MAX_TURNS)
    transcripts._bound(max_bytes, 'max_bytes', transcripts.MAX_BYTES, 1024)
    if type(include_media) is not bool:
        raise ValueError('include_media must be a boolean')
    if after is not None and before is not None:
        raise ValueError('Use either after or before, not both')

    snapshot = transcripts._snapshot(root, directory, allow_navigation=generation is not None)
    if before is None and tip is None and _is_current_in_turn(snapshot.directory, generation, snapshot):
        raise transcripts.Retry(
            'The agent is in a turn; retry when it finishes or pass an explicit end (before or tip)',
            in_turn=True,
        )
    if native.adapter_hook(snapshot.adapter, 'normalize_incremental') is not None:
        from . import normalized_store
        return normalized_store.read_stored(
            root, directory, after=after, before=before, limit=limit, max_bytes=max_bytes,
            tip=tip, generation=generation, include_media=include_media, snapshot=snapshot,
        )

    return _read_direct(
        root, directory, after=after, before=before, limit=limit, max_bytes=max_bytes,
        tip=tip, generation=generation, include_media=include_media, snapshot=snapshot,
    )


def _read_direct(
    root,
    directory,
    *,
    after=None,
    before=None,
    limit: int = 50,
    max_bytes: int = transcripts.DEFAULT_BYTES,
    tip=None,
    generation=None,
    include_media: bool = True,
    snapshot=None,
    loaded=None,
) -> NormalizedTranscriptPage:
    """Direct (non-stored) normalized read via adapter.to_normalized()."""
    if loaded is None:
        loaded = transcripts._load(root, directory, generation=generation, tip=tip, snapshot=snapshot, for_normalization=True)
    adapter = loaded.snapshot.adapter
    effects.require('to_normalized', getattr(adapter, 'name', 'harness'))
    if native.adapter_hook(adapter, 'to_normalized') is None:
        raise transcripts.Unavailable(f'Transcript normalization is not implemented for {adapter.name} yet')

    env = _scrub_environment(run_environment.launch(adapter))
    opts = options(adapter, environment=env)
    if SCHEMA_VERSION not in opts.read_schema_versions or CATALOG_VERSION not in opts.read_catalog_versions:
        raise transcripts.Unavailable(
            opts.reason or f'{adapter.name} does not support reading normalized schema v{SCHEMA_VERSION} '
                           f'(catalog v{CATALOG_VERSION})'
        )

    groups = transcripts._groups(loaded)
    boundary = transcripts._turn_boundary(loaded, groups, before if before is not None else after,
                                          before=before is not None)
    selected = groups[max(0, boundary - limit):boundary] if before is not None else groups[boundary:boundary + limit]
    slices = tuple(
        NormalizedTurnSlice(
            id=item.id,
            kind=item.kind,
            row_indexes=indexes,
            refs=tuple(loaded.view.rows[i].ref for i in indexes),
            cursors=tuple(transcripts._cursor(loaded, i, history=True) for i in indexes),
            in_context=item.in_context,
            start=item.start,
            end=item.end,
        )
        for item, indexes in selected
    )

    request = NormalizeReadRequest(
        session=loaded.session,
        view=loaded.view,
        turns=slices,
        generation=loaded.generation,
        tip=tip,
        partial=len(selected) < len(groups) or after is not None or before is not None,
        max_bytes=max_bytes,
        from_end=before is not None,
        include_media=include_media,
        environment=env,
        delivered_ids=_delivered_ids(loaded.snapshot.directory, loaded.session.native_id, reader=loaded.snapshot.reader),
        launch_times=_launch_times(loaded.snapshot.directory),
    )

    loaded.snapshot.reader.check()
    try:
        result = effects.call(adapter, 'to_normalized', request, reader=loaded.snapshot.reader)
    except TranscriptRowsChanged:
        fresh = transcripts._load(
            loaded.snapshot.root,
            loaded.snapshot.directory,
            generation=loaded.generation if loaded.explicit else None,
            tip=tip if tip is not None else loaded.view.tip,
            for_normalization=True,
        )
        anchor = before if before is not None else after
        nearest = None
        if selected:
            first_idx = selected[0][1][0]
            nearest = loaded.nearest[first_idx]
        elif isinstance(anchor, str) and not anchor.startswith(transcripts.CURSOR_PREFIX):
            nearest = anchor
        raise transcripts._rewrite(fresh, nearest) from None
    except (Denied, AgentGone, transcripts.Unavailable):
        raise
    except TranscriptUnavailable as error:
        raise _translate_unavailable(error) from None
    except Exception:
        raise transcripts.Unavailable('The harness could not normalize its transcript', state='error') from None
    loaded.snapshot.reader.check()

    if (not isinstance(result, NormalizeReadResult)
            or not isinstance(result.turns, tuple)
            or any(not isinstance(t, NormalizedTurn) for t in result.turns)
            or not isinstance(result.lost, tuple)
            or any(not isinstance(item, str) for item in result.lost)
            or type(result.truncated_turns) is not bool):
        raise transcripts.Unavailable('The harness returned an invalid normalized transcript', state='error')
    if result.schema_version != SCHEMA_VERSION or result.catalog_version != CATALOG_VERSION:
        raise transcripts.Unavailable(
            f'The harness returned unsupported normalized version '
            f'(schema {result.schema_version}, catalog {result.catalog_version})',
            state='error',
        )

    if selected and result.truncated_turns:
        count = len(result.turns)
        if not 1 <= count <= len(selected):
            raise transcripts.Unavailable('The harness returned an invalid truncated turn count', state='error')
        used = selected[-count:] if before is not None else selected[:count]
    else:
        if selected and len(result.turns) > len(selected):
            raise transcripts.Unavailable('The harness returned more turns than requested', state='error')
        used = selected

    if used:
        first, last = used[0], used[-1]
        next_cursor = transcripts._cursor(loaded, last[1][-1], history=True, turn=last[0].id, edge='after')
        previous = transcripts._cursor(loaded, first[1][0], history=True, turn=first[0].id, edge='before')
    else:
        next_cursor = previous = after or before or transcripts._cursor(loaded)
    remaining = max(0, boundary - len(used)) if before is not None else max(0, len(groups) - boundary - len(used))
    is_partial = len(used) < len(groups)

    envelope = NormalizedTranscript(
        turns=result.turns,
        schema_version=result.schema_version,
        catalog_version=result.catalog_version,
        partial=is_partial,
        session_id=loaded.session.native_id,
        generation=loaded.generation,
        cwd=result.cwd if result.cwd is not None else loaded.session.workspace,
        title=result.title,
        system=result.system,
        tip=loaded.view.tip,
        gap=loaded.view.gap,
        summary=loaded.view.summary,
        lost=result.lost,
    )
    loaded.snapshot.reader.check()
    return NormalizedTranscriptPage(
        transcript=envelope,
        next=next_cursor,
        previous=previous,
        at_end=remaining == 0,
        generation=loaded.generation,
        remaining=remaining,
    )


def _settings_model(settings) -> str | None:
    """Return any model explicitly chosen inside target `settings` (or its selected `profile`)."""
    if not isinstance(settings, Mapping):
        return None
    profile = settings.get('profile')
    if isinstance(profile, str) and profile:
        profiles = settings.get('profiles')
        if isinstance(profiles, Mapping):
            selected = profiles.get(profile)
            if isinstance(selected, Mapping):
                prof_model = selected.get('model')
                if isinstance(prof_model, str) and prof_model.strip():
                    return prof_model.strip()
    explicit = settings.get('model')
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return None


def _configured_default_model(adapter, settings) -> str | None:
    """Return the universe-configured default model unless explicit target settings choose model/profile."""
    if isinstance(settings, Mapping) and ('model' in settings or 'profile' in settings):
        return None
    configured = getattr(adapter, 'default_model', None)
    return configured.strip() if isinstance(configured, str) and configured.strip() else None


def _canonical_session_id(value: str) -> str:
    trimmed = value.strip()
    try:
        return str(UUID(trimmed))
    except ValueError:
        return trimmed


def write_normalized(
    root,
    adapter,
    transcript: NormalizedTranscript,
    *,
    model: str | None = None,
    cwd: str | None = None,
    home: str | None = None,
    settings: Mapping | None = None,
    environment: Mapping | None = None,
    provenance: TargetProvenance | None = None,
    native_id: str | None = None,
    now: str | None = None,
) -> NormalizeWriteResult:
    """Build a resumable native session in memory from a NormalizedTranscript (observe, no disk writes)."""
    if not isinstance(transcript, NormalizedTranscript):
        raise ValueError('transcript must be a NormalizedTranscript')
    if model is not None and (not isinstance(model, str) or not model.strip() or '\0' in model):
        raise ValueError('model must be a non-empty model name or None')
    if cwd is not None and (not isinstance(cwd, str) or not cwd.strip() or '\0' in cwd or not os.path.isabs(cwd)):
        raise ValueError('cwd must be an absolute path or None')
    if home is not None and (not isinstance(home, str) or not home.strip() or '\0' in home):
        raise ValueError('home must be a non-empty path or None')
    if settings is not None and not isinstance(settings, Mapping):
        raise ValueError('settings must be a mapping or None')
    if provenance is not None and not isinstance(provenance, TargetProvenance):
        raise ValueError('provenance must be a TargetProvenance or None')
    if native_id is not None and (not isinstance(native_id, str) or not native_id.strip() or '\0' in native_id):
        raise ValueError('native_id must be a non-empty string or None')
    if now is not None and (not isinstance(now, str) or not now.strip()):
        raise ValueError('now must be an ISO timestamp string or None')

    source_id = (_canonical_session_id(transcript.session_id)
                 if isinstance(transcript.session_id, str) and transcript.session_id.strip() else None)
    if native_id is not None and source_id is not None and _canonical_session_id(native_id) == source_id:
        raise ValueError(f'native_id must differ from the session_id of the source ({transcript.session_id!r})')

    effects.require('from_normalized', getattr(adapter, 'name', 'harness'))
    if native.adapter_hook(adapter, 'from_normalized') is None:
        raise transcripts.Unavailable(f'Transcript normalization is not implemented for {adapter.name} yet')

    base_env = dict(environment) if environment is not None else run_environment.launch(adapter)
    resolved_home = None
    if home is not None:
        resolved_home = home if os.path.isabs(home) else os.path.normpath(os.path.join(os.getcwd(), home))
        storage_keys = tuple(getattr(adapter, 'storage_env', ()) or ())
        if storage_keys:
            base_env[storage_keys[0]] = resolved_home
    env = _scrub_environment(run_environment.absolute_storage(adapter, base_env, os.getcwd()) or {})
    opts = options(adapter, environment=env)
    if (transcript.schema_version not in opts.write_schema_versions
            or transcript.catalog_version not in opts.write_catalog_versions):
        raise transcripts.Unavailable(
            opts.reason or f'{adapter.name} does not support writing normalized schema v{transcript.schema_version} '
                           f'(catalog v{transcript.catalog_version})'
        )

    resolved_model = model.strip() if model is not None else _configured_default_model(adapter, settings)
    if model_choices.restricted(adapter):
        candidate = resolved_model if resolved_model is not None else _settings_model(settings)
        checked = model_choices.check(root, adapter, candidate, environment=env)
        if not checked.ok:
            raise ValueError(checked.reason or f'Model {candidate!r} is not allowed for {adapter.name}')
        resolved_model = checked.model

    resolved_cwd = cwd if cwd is not None else transcript.cwd
    request = NormalizeWriteRequest(
        transcript=transcript,
        model=resolved_model,
        cwd=resolved_cwd,
        home=resolved_home,
        settings=dict(settings) if settings is not None else None,
        environment=env,
        provenance=provenance,
        native_id=native_id,
        now=now,
    )

    try:
        result = effects.call(adapter, 'from_normalized', request)
    except (Denied, transcripts.Unavailable):
        raise
    except TranscriptUnavailable as error:
        raise _translate_unavailable(error) from None
    except ValueError:
        raise
    except Exception:
        raise transcripts.Unavailable('The harness could not write the normalized transcript', state='error') from None

    if (not isinstance(result, NormalizeWriteResult)
            or not isinstance(result.native_id, str) or not result.native_id
            or not isinstance(result.files, tuple)
            or any(not isinstance(item, NormalizedFile) for item in result.files)
            or not isinstance(result.lost, tuple)
            or any(not isinstance(item, str) for item in result.lost)):
        raise transcripts.Unavailable('The harness returned an invalid normalized session', state='error')
    if source_id is not None and _canonical_session_id(result.native_id) == source_id:
        raise transcripts.Unavailable(
            f'The harness reused the session_id of the source ({transcript.session_id!r})',
            state='error',
        )
    seen_paths: set[str] = set()
    for item in result.files:
        if item.path in seen_paths:
            raise transcripts.Unavailable(f'The harness returned duplicate output path {item.path!r}', state='error')
        seen_paths.add(item.path)
    return result
