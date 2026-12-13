"""Codex paginated JSONL. The model consumes response items, the UI consumes events."""
from datetime import datetime, timezone
import json
from pathlib import Path
from uuid import uuid4

from .. import models
from ...types import NormalizedWriteBoundary, WrittenRowLink, normalize_session_id


def session_header(native_id, *, at, cwd, version, provider, source, system):
    """Always start a new root, without inheriting a fork, a history base or live tools."""
    payload = {
        'id': native_id, 'session_id': native_id, 'timestamp': at, 'cwd': str(cwd),
        'runtime_workspace_roots': [], 'originator': 'multiverse-run' if source == 'exec' else 'multiverse',
        'cli_version': version, 'source': source, 'model_provider': provider,
        'dynamic_tools': [], 'selected_capability_roots': [], 'history_mode': 'paginated',
    }
    if system is not None:
        payload['base_instructions'] = {'text': system}
    return {'type': 'session_meta', 'payload': payload}


def encode(rows, *, at):
    """Allocate physical ordinals only after all joins and history selection."""
    content = bytearray()
    for ordinal, row in enumerate(rows):
        line = {'timestamp': row.get('timestamp') or at, 'ordinal': ordinal,
                'type': row['type'], 'payload': row['payload']}
        if 'metadata' in row:
            line['metadata'] = row['metadata']
        content.extend(json.dumps(line, ensure_ascii=False, allow_nan=False).encode())
        content.extend(b'\n')
    return bytes(content)


def _millis(at):
    # Avoid rounding a value like .001 down to .000 through a floating point timestamp.
    moment = datetime.fromisoformat(at)
    if moment.tzinfo is None:
        raise ValueError('Codex timestamps need a UTC offset')
    return int(moment.replace(microsecond=0).timestamp()) * 1000 + moment.microsecond // 1000


class Rollout:
    """Build a standalone paginated thread in memory, in the caller's entry order."""

    def __init__(self, *, cwd, target, system=None, created=None, native_id=None):
        if not Path(cwd).is_absolute():
            raise ValueError('A Codex rollout needs an absolute working directory')
        created = created or datetime.now().astimezone()
        if created.tzinfo is None:
            raise ValueError('Codex creation time needs a UTC offset')
        self.native_id = str(uuid4()) if native_id is None else normalize_session_id(native_id)
        self.cwd = str(cwd)
        self.target = target
        self.path = f'sessions/{created:%Y/%m/%d}/rollout-{created:%Y-%m-%dT%H-%M-%S}-{self.native_id}.jsonl'
        self.at = created.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        header = session_header(self.native_id, at=self.at, cwd=self.cwd, version=models.table()['codex'],
                                provider=target.provider, source='cli', system=system)
        # On a cold resume Codex falls back to V1 for histories predating this
        # field, even if a newly created thread with this model would use V2.
        header['payload']['multi_agent_version'] = target.multi_agent_version
        self.rows = [header]
        self.links = [WrittenRowLink(native_row=f'{self.native_id}:0')]
        self.turn_id = None
        self.started_ms = None
        self._source_turn_index = None
        self._source_turn_id = None

    def append(self, kind, payload, *, at=None, metadata=None, turn_index=None, entry_index=None,
               kept_index=None, turn_id=None):
        ordinal = len(self.rows)
        row = {'type': kind, 'payload': payload}
        if at is not None:
            row['timestamp'] = at
        if metadata is not None:
            row['metadata'] = metadata
        self.rows.append(row)
        self.links.append(WrittenRowLink(
            native_row=f'{self.native_id}:{ordinal}',
            turn_index=turn_index,
            entry_index=entry_index,
            kept_index=kept_index,
            turn_id=turn_id,
        ))
        return ordinal

    def start(self, *, at=None, turn_id=None, source_turn_index=None, source_turn_id=None):
        if self.turn_id is not None:
            raise ValueError('Previous Codex turn is still open')
        self.started_ms = _millis(at) if at is not None else None
        self.turn_id = turn_id or str(uuid4())
        self._source_turn_index = source_turn_index
        self._source_turn_id = source_turn_id
        payload = {'type': 'task_started', 'turn_id': self.turn_id, 'root_turn_id': self.turn_id,
                   'model_context_window': None, 'collaboration_mode_kind': 'default'}
        if self.started_ms is not None:
            payload['started_at'] = self.started_ms // 1000
        self.append('event_msg', payload, at=at, turn_index=source_turn_index, turn_id=source_turn_id)
        return self.turn_id

    def _active_turn(self):
        if self.turn_id is None:
            raise ValueError('No open Codex turn')
        return self.turn_id

    def context(self, *, model=None, effort=None, approval_policy, sandbox_policy, at=None):
        # TurnContextItem accepts sandbox_policy for older and current releases.
        # Do not transfer the original workspace's permission profile or approval grants.
        turn = self._active_turn()
        payload = {'turn_id': turn, 'root_turn_id': turn, 'cwd': self.cwd,
                   'model': model or self.target.model, 'multi_agent_version': self.target.multi_agent_version,
                   'approval_policy': approval_policy, 'sandbox_policy': sandbox_policy}
        if effort is not None:
            payload['effort'] = effort
        self.append('turn_context', payload, at=at,
                    turn_index=self._source_turn_index, turn_id=self._source_turn_id)

    def display(self, item, *, at=None, started_at=None, content_token_count=None,
                turn_index=None, entry_index=None, kept_index=None, turn_id=None):
        payload = {'type': 'item_completed', 'thread_id': self.native_id, 'turn_id': self._active_turn(),
                   'item': item, 'completed_at_ms': _millis(at) if at is not None else 0}
        if started_at is not None:
            payload['started_at_ms'] = _millis(started_at)
        if content_token_count is not None:
            payload['content_token_count'] = content_token_count
        self.append(
            'event_msg', payload, at=at,
            turn_index=self._source_turn_index if turn_index is None else turn_index,
            entry_index=entry_index, kept_index=kept_index,
            turn_id=self._source_turn_id if turn_id is None else turn_id,
        )

    def finish(self, state, *, at=None, reason=None, last_message=None):
        turn = self._active_turn()
        payload = {'turn_id': turn, 'root_turn_id': turn}
        if state == 'interrupted':
            payload['type'] = 'turn_aborted'
            payload['reason'] = reason if reason in ('replaced', 'review_ended', 'budget_limited') else 'interrupted'
        elif state in ('finished', 'error'):
            payload.update(type='task_complete', last_agent_message=last_message)
            if state == 'error':
                payload['error'] = {'message': reason or ''}
        else:
            raise ValueError('Unknown Codex turn end state')
        if self.started_ms is not None:
            payload['started_at'] = self.started_ms // 1000
        if at is not None:
            completed_ms = _millis(at)
            payload['completed_at'] = completed_ms // 1000
            if self.started_ms is not None and self.started_ms <= completed_ms:
                payload['duration_ms'] = completed_ms - self.started_ms
        self.append('event_msg', payload, at=at,
                    turn_index=self._source_turn_index, turn_id=self._source_turn_id)
        self.leave_open()

    def leave_open(self):
        """An incomplete source turn must not acquire a synthetic completion."""
        self.turn_id = self.started_ms = None
        self._source_turn_index = self._source_turn_id = None

    def boundary(self, *, state=None):
        """Return the written-prefix boundary recorded during rendering."""
        if len(self.links) != len(self.rows):
            raise ValueError('Codex rollout row links are out of sync with physical rows')
        through = self.links[-1].native_row if self.links else None
        return NormalizedWriteBoundary(through=through, rows=tuple(self.links), state=state)

    def content(self):
        return encode(self.rows, at=self.at)
