"""Each agent's message log: appended messages, the read position and per-message delivery tracking."""
from contextlib import ExitStack
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
from functools import cache, partial

from ..store import lock, now, open_regular, open_replaced, exists_replaced, missing_records, read, uid, write
from . import records, sessions


def append_message(agent_dir, text, sender, delivery="inbox-only", *, target_session=None, intended=None, focus=None,
                   focus_note=None, inbox_only_text=None, as_user=False):
    """Append a message. `intended` and `focus` mark a steer or follow-up that a focus held as inbox-only;
    `focus_note` marks mv2's follow-up about that focus's held messages. `as_user` marks a plugin's message the
    agent reads as the person's own (native.framed_text); its sender stays the plugin. `inbox_only_text` preserves
    the original input when an inbox-only send was upgraded; it remains readable until delivery is confirmed."""
    if not text.strip():
        raise ValueError("Message cannot be empty")
    if delivery not in ("steer", "follow-up", "inbox-only"):
        raise ValueError("Unknown native delivery mode")
    if intended is not None and (delivery != "inbox-only" or intended not in ("steer", "follow-up") or not focus):
        raise ValueError("A held message is inbox-only and names its intended delivery and focus")
    if focus_note is not None and (delivery != "follow-up" or not isinstance(focus_note, str) or not focus_note):
        raise ValueError("A focus note is a follow-up and names its focus")
    if inbox_only_text is not None and (delivery != 'follow-up' or not isinstance(inbox_only_text, str)
                                       or not inbox_only_text.strip()):
        raise ValueError('An inbox-only upgrade must preserve its original text')
    message = {"schema": 2, "target_session": target_session, "delivery": delivery, "id": uid(), "at": now(), "from": sender, "text": text,
               **({"intended": intended, "focus": focus} if intended else {}),
               **({"focus_note": focus_note} if focus_note else {}),
               **({"as_user": True} if as_user else {}),
               **({'inbox_only_text': inbox_only_text} if inbox_only_text is not None else {})}
    agent_dir = Path(agent_dir)
    with lock(agent_dir / ".inbox.lock"):
        path = agent_dir / "inbox.jsonl"
        with path.open("ab+") as out:
            if out.tell():
                out.seek(-1, os.SEEK_END)
                if out.read(1) != b"\n":
                    raise ValueError(f"Incomplete inbox tail; repair before appending: {path}")
            out.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
            out.flush()
            os.fsync(out.fileno())
    sender = {key: sender.get(key) for key in ("name", "agent_id", "plugin") if isinstance(sender, dict) and key in sender}
    _event(agent_dir, "message.saved", {"id": message["id"], "delivery": delivery, "length": len(text), "from": sender,
                                        **({"intended": intended} if intended else {})})
    return message


def _event(agent_dir, kind, data):
    """A message event in the recipient's universe; never its text. Best effort, never raises."""
    try:
        from ..plugins import events
        events.for_agent(agent_dir, kind, None, data)
    except Exception:
        pass


def _bytes(path, *, max_bytes=None):
    with open_regular(path) as stream:
        # A growing file cannot extend this read indefinitely; writers normally hold the inbox lock.
        size = os.fstat(stream.fileno()).st_size
        if max_bytes is not None and size > max_bytes:
            raise ValueError('The delivery observation history exceeds its bound')
        raw = stream.read(size if max_bytes is None else max_bytes + 1)
        if max_bytes is not None and len(raw) > max_bytes:
            raise ValueError('The delivery observation history exceeds its bound')
        return raw


def _cursor(agent_dir, *, observed_missing=(), max_bytes=None):
    path = agent_dir / "inbox.cursor"
    if path in observed_missing:
        return 0
    try:
        with open_replaced(path) as stream:
            raw = stream.read(os.fstat(stream.fileno()).st_size if max_bytes is None else max_bytes + 1)
            if max_bytes is not None and len(raw) > max_bytes:
                raise ValueError('The inbox cursor exceeds the observation bound')
            return int(raw.decode())
    except FileNotFoundError:
        return 0


def _validate_cursor(data, cursor):
    if cursor < 0 or cursor > len(data) or (cursor and data[cursor - 1:cursor] != b"\n"):
        raise ValueError("Invalid inbox cursor; refusing to skip messages")


def _messages(agent_dir, *, observed_missing=(), max_bytes=None, strict=False):
    path = agent_dir / 'inbox.jsonl'
    try:
        data = _bytes(path) if max_bytes is None else _bytes(path, max_bytes=max_bytes)
    except FileNotFoundError:
        _empty_history(agent_dir, observed_missing=observed_missing)
        data = b''
    strict = strict or max_bytes is not None
    cursor = (_cursor(agent_dir, observed_missing=observed_missing, max_bytes=4096) if strict else
              _cursor(agent_dir, observed_missing=observed_missing))
    _validate_cursor(data, cursor)
    offset = 0
    messages = []
    for line in data.splitlines(keepends=True):
        if not line.endswith(b'\n'):
            break
        offset += len(line)
        message = json.loads(line, object_pairs_hook=records._unique) if strict else json.loads(line)
        messages.append((offset, message))
    return data, cursor, messages


# These files can attest earlier messages even when their parsed value is empty.
INBOX_EVIDENCE = ('inbox.cursor', 'inbox-read.json', 'inbox-state.json', 'native-delivery.json')


def inbox_signature(agent_dir):
    """A polling hint that includes failures recorded without an append or cursor move."""
    stamps = []
    for name in ('inbox.jsonl', *INBOX_EVIDENCE, 'inbox-unsubmitted', 'properties.json', 'sessions.jsonl'):
        try:
            info = (agent_dir / name).stat()
            stamps.append((info.st_ino, info.st_size, info.st_mtime_ns))
        except FileNotFoundError:
            stamps.append(None)
    return tuple(stamps)


def _empty_history(agent_dir, *, observed_missing=()):
    """Missing append-only history is empty only when no saved inbox evidence remains."""
    evidence = tuple(agent_dir / name for name in INBOX_EVIDENCE)
    remaining = tuple(path for path in evidence if path not in observed_missing)
    absent = missing_records(remaining)
    present = [path.name for path in remaining if path not in absent]
    # This directory is created, never atomically replaced; absence needs no per-record retry.
    try:
        (agent_dir / 'inbox-unsubmitted').lstat()
    except FileNotFoundError:
        pass
    else:
        present.append('inbox-unsubmitted')
    if present:
        raise ValueError(f"{agent_dir / 'inbox.jsonl'}: inbox history is missing while saved inbox evidence remains "
                         f"({', '.join(present)}); restore the history before reading unread messages")
    if not agent_dir.is_dir():
        raise ValueError(f"{agent_dir}: inbox directory is missing")


def unread(agent_dir, *, blocking=True):
    """Shared non-consuming peek; a never-messaged inbox needs no lock or directory write."""
    agent_dir = Path(agent_dir)
    try:
        (agent_dir / 'inbox.jsonl').stat()
    except FileNotFoundError:
        _empty_history(agent_dir)
        return []
    return inbox(agent_dir, limit=None, peek=True, blocking=blocking)['messages']


# Leave descriptor headroom for history and ledger reads while batching inbox locks.
UNREAD_BATCH_SIZE = 16


def unread_many(directories):
    """Non-consuming fleet peek in bounded groups, with fresh per-lock absence checks.

    Locks never wait. Each group shares one absence window while its available locks stay held. Descriptor
    pressure releases the whole group before retrying sequential peeks, without reusing its absence snapshot.
    """
    directories = tuple(dict.fromkeys(map(Path, directories)))
    results = {}
    for offset in range(0, len(directories), UNREAD_BATCH_SIZE):
        group = directories[offset:offset + UNREAD_BATCH_SIZE]
        try:
            results.update(_unread_group(group))
        except (OSError, ValueError, KeyError, TypeError) as error:
            if not _descriptor_pressure(error):
                raise
            # _unread_group released every lock. Each ordinary peek now acquires its own lock and fresh window.
            for directory in group:
                try:
                    results[directory] = unread(directory, blocking=False)
                except (OSError, ValueError, KeyError, TypeError) as failure:
                    results[directory] = failure
    return results


def _descriptor_pressure(error):
    """Recognize typed resource errors even when a record reader wrapped the OSError as damage."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, OSError) and error.errno in (errno.EMFILE, errno.ENFILE):
            return True
        error = error.__cause__ or error.__context__
    return False


def _unread_group(directories):
    """One small group, with all locks released before a resource-error fallback or cancellation escapes."""
    results, locked, empty = {}, {}, []
    with ExitStack() as held:
        for directory in directories:
            try:
                try:
                    (directory / 'inbox.jsonl').stat()
                except FileNotFoundError:
                    empty.append(directory)
                    continue  # A never-messaged agent needs no lock file, as in unread().
                guard = ExitStack()
                held.callback(guard.close)
                guard.enter_context(lock(directory / '.inbox.lock', blocking=False, create_parent=False))
                locked[directory] = guard
            except (OSError, ValueError) as error:
                if _descriptor_pressure(error):
                    raise
                results[directory] = error
        absent = missing_records(directory / name for directory in (*locked, *empty) for name in INBOX_EVIDENCE)
        for directory in empty:
            try:
                _empty_history(directory, observed_missing=absent)
                results[directory] = []
            except (OSError, ValueError) as error:
                if _descriptor_pressure(error):
                    raise
                results[directory] = error
        for directory, guard in locked.items():
            try:
                page, _ = _inbox_locked(directory, observed_missing=absent, limit=None, peek=True)
                results[directory] = page['messages']
            except (OSError, ValueError, KeyError, TypeError) as error:
                if _descriptor_pressure(error):
                    raise
                results[directory] = error
            finally:
                guard.close()
    return results


def _ledger_damage(path, reason):
    return ValueError(f'{path}: {reason}; back up and repair or reset the file, '
                      'then check delivery before retrying')


def _ledger(path, *, observed_missing=(), budget=None):
    if path in observed_missing:
        return {}
    try:
        return records.ledger(path) if budget is None else records.ledger(path, budget=budget)
    except records.RecordError as error:
        raise _ledger_damage(error.file, error.reason) from error


def _states(agent_dir, *, observed_missing=None, budget=None):
    # All callers hold the inbox lock; independent acquisitions take a fresh snapshot.
    if observed_missing is None:
        observed_missing = missing_records(agent_dir / name for name in ('inbox-state.json', 'native-delivery.json'))
    path = agent_dir / 'inbox-state.json'
    reader = _ledger if budget is None else partial(_ledger, budget=budget)
    states = reader(path, observed_missing=observed_missing)
    for identifier, state in states.items():
        if (not isinstance(state, dict)
                or ('submission_state' in state and (not isinstance(state['submission_state'], str)
                    or state['submission_state'] not in ('pending', 'submitting', 'accepted', 'unknown', 'failed', 'cancelled', 'manual', 'launch-only')))
                or (state.get('native_receipt') is not None and not isinstance(state['native_receipt'], dict))
                or ('attempts' in state and (not isinstance(state['attempts'], list)
                    or any(not isinstance(attempt, dict) for attempt in state['attempts'])))):
            raise _ledger_damage(path, f'invalid delivery tracking for {identifier!r}')

    # Retired per-message read markers have no effect on delivery or read position.
    states = {identifier: {key: value for key, value in state.items() if key != 'acknowledged_at'}
              for identifier, state in states.items()}
    states = {identifier: state for identifier, state in states.items() if state}
    legacy = agent_dir / 'native-delivery.json'
    for identifier, attempts in reader(legacy, observed_missing=observed_missing).items():
        if (not isinstance(attempts, list) or any(not isinstance(attempt, dict) for attempt in attempts)
                or any(attempt.get('state') not in ('native_queued', 'ok', 'error', 'unavailable', 'unknown', 'pending')
                       for attempt in attempts)):
            raise _ledger_damage(legacy, f'invalid delivery attempts for {identifier!r}')
        if identifier not in states and attempts:
            last = attempts[-1]
            states[identifier] = {'attempts': attempts, 'target_session': last.get('native_session_id'),
                'submission_state': {'native_queued': 'accepted', 'error': 'unknown'}.get(last['state'], 'failed')}
    for state in states.values():
        value = _last_receipt_value(state)
        final = isinstance(value, dict) and value.get('launch_only') is True and value.get('final') is True
        if state.get('submission_state') == 'failed' and final:
            state.update(submission_state='launch-only', final_reason='launch-only')
        elif state.get('submission_state') == 'launch-only' and not final:
            # Earlier writers also finalized temporary fallbacks. Re-evaluate
            # those definite refusals against current policy, without a write.
            state['submission_state'] = 'failed'
            state.pop('final_reason', None)
    for proof in (agent_dir / 'inbox-unsubmitted').glob('*.json'):
        failed = reader(proof)
        identifier = failed.get('message_id')
        if (failed.get('schema') != 1 or identifier != proof.stem
                or not isinstance(identifier, str) or not isinstance(failed.get('reason'), str)):
            raise _ledger_damage(proof, 'invalid pre-submission failure record')
        previous = states.get(identifier, {})
        if previous.get('submission_state', 'pending') in ('pending', 'failed'):
            receipt = {'state': 'error', 'ok': False, 'reason': failed['reason'],
                       'value': {'pre_submission_failure': True}}
            states[identifier] = {**previous, 'submission_state': 'failed',
                                  'attempts': previous.get('attempts') or [receipt],
                                  **({'failed_inbox_copy': True} if failed.get('failed_inbox_copy') is True else {})}
    return states


def delivery_problem(agent_dir, name, *, is_final=None, observed_missing=None):
    """Describe failed delivery in a real inbox, without native queries."""
    problem, _ = delivery_indicators(agent_dir, name, is_final=is_final, observed_missing=observed_missing)
    return problem


def _accepted_queued(identifier, state, native_id, launch_id, held):
    if (state.get('submission_state') != 'accepted' or state.get('dismissed_at')
            or state.get('uncheckable_reported_at') or state.get('transcript_confirmed_at')):
        return False
    attempt = (state.get('attempts') or [{}])[-1]
    if held is not None:
        submitted = attempt.get('native_message_id', identifier)
        if not isinstance(submitted, str) or submitted not in held:
            return False
    last = state.get('last_receipt') or attempt
    last_value = last.get('value') if isinstance(last, dict) else None
    receipt = state.get('native_receipt')
    if receipt is None:
        receipt = last_value
    if (not isinstance(receipt, dict) or receipt.get('transcript_confirmed') is True
            or isinstance(last_value, dict) and last_value.get('transcript_confirmed') is True):
        return False
    if attempt.get('native_session_id') not in (None, native_id):
        return False
    if launch_id is not None and attempt.get('launch_id') != launch_id:
        return False
    if receipt.get('queued') is False:
        return False
    queued_id = receipt.get('queued_submission_id')
    return (receipt.get('paused') is True or receipt.get('queued') is True
            or isinstance(queued_id, str) and bool(queued_id))


def delivery_indicators(agent_dir, name, *, is_final=None, wake_unavailable=None, observed_missing=None,
                        retirement_advice=None, paused_native_id=None, paused_launch_id=None, paused_message_ids=None):
    """Count failures and accepted, unconfirmed receipts in the current paused queue in one inbox read.

    The caller supplies the scope only when the runtime snapshot says its queue is paused. A launch-scoped queue
    requires a receipt from that launch. A conversation-scoped native queue can survive resuming the same session.
    When the snapshot names its held submissions, an older acceptance cannot count towards the current pause.
    """
    ledgers = tuple(agent_dir / entry for entry in ('inbox-state.json', 'native-delivery.json'))
    if observed_missing is None:
        observed_missing = missing_records(ledgers)
    if (not any(path not in observed_missing and exists_replaced(path) for path in ledgers)
            and not (agent_dir / 'inbox-unsubmitted').exists()):
        return None, 0
    with lock(agent_dir / '.inbox.lock'):
        states = _states(agent_dir, observed_missing=observed_missing)
        failed = {identifier for identifier, state in states.items()
                  if state.get('submission_state') == 'failed' and not state.get('uncheckable_reported_at')
                  and not state.get('dismissed_at') and not failed_copy_read(state)}
        queued = ({identifier for identifier, state in states.items()
                   if _accepted_queued(identifier, state, paused_native_id, paused_launch_id, paused_message_ids)}
                  if paused_native_id else set())
        if not failed and not queued:
            return None, 0
        _, _, messages = _messages(agent_dir)
        failures = inbox_failures = blocked_without_copy = paused = 0
        retirement_notices = {}
        cannot_wake = bool(failed and wake_unavailable and wake_unavailable())
        retired = cache(lambda: _retired_targets(agent_dir))
        for _, message in messages:
            if message.get('schema') != 2 or message.get('delivery') not in ('steer', 'follow-up'):
                continue
            identifier = message.get('id')
            if identifier in failed and not (is_final and is_final(message, states[identifier])):
                failures += 1
                state = states[identifier]
                value = _last_receipt_value(state)
                previous_refusal = retirement_refusal(state)
                restriction = retirement_advice(message.get('from'), previous_refusal) if retirement_advice else None
                if restriction:
                    retirement_notices[restriction] = None
                manual_read = isinstance(value, dict) and value.get('read_inbox') is True and not previous_refusal
                if ((restriction or cannot_wake or manual_read)
                        and _failed_inbox_status(message, state, retired) == 'waiting'):
                    inbox_failures += 1
                elif restriction:
                    blocked_without_copy += 1
            if identifier in queued:
                target = states[identifier].get('target_session') or message.get('target_session')
                if target == paused_native_id:
                    paused += 1
                    queued.remove(identifier)
    if not failures:
        return None, paused
    summary = f'{failures} {"message" if failures == 1 else "messages"} not delivered'
    retry = f'mv2 deliver {name} --retry or --dismiss'
    no_wake = (f'This harness cannot wake the agent with a message. '
               f'Run mv2 deliver {name} --dismiss to clear the delivery warnings.')
    if not inbox_failures and not retirement_notices:
        return (f'{summary}. {no_wake}' if cannot_wake else f'{summary}: {retry}'), paused
    problem = f'{summary}.'
    if retirement_notices:
        problem += ' ' + ' '.join(retirement_notices)
    if inbox_failures:
        saved = 'message' if inbox_failures == 1 else 'messages'
        problem += f' Have {name} run mv2 inbox to read {inbox_failures} saved {saved}.'
    if other := failures - inbox_failures - blocked_without_copy:
        problem += ' ' + (no_wake if cannot_wake else f'For the other {other}, run {retry}.')
    return problem, paused


def preflight_delivery(agent_dir):
    """No native request until its delivery ledger is readable."""
    with lock(agent_dir / '.inbox.lock'):
        _states(agent_dir)


def record_unsubmitted(agent_dir, message_id, reason):
    """Durable negative proof for a newly saved message whose preflight failed.

    Never inferred for old messages. Removed durably before any later native
    submission, so deleting inbox-state.json cannot revive this proof afterward.
    """
    with lock(agent_dir / '.inbox.lock'):
        _, _, messages = _messages(agent_dir)
        if not any(message.get('id') == message_id for _, message in messages):
            raise ValueError('Message does not belong to this recipient inbox')
        write(agent_dir / 'inbox-unsubmitted' / (message_id + '.json'),
              {'schema': 1, 'message_id': message_id, 'at': now(), 'reason': reason, 'failed_inbox_copy': True})


def inbox_problem(agent_dir, *, observed_missing=None):
    """Doctor reports damage without consuming or rewriting the message log."""
    try:
        with lock(agent_dir / '.inbox.lock'):
            if observed_missing is None:
                observed_missing = missing_records(agent_dir / name for name in
                    ('inbox.cursor', 'inbox-state.json', 'native-delivery.json', 'inbox-read.json'))
            data, _, _ = _messages(agent_dir, observed_missing=observed_missing)
            _states(agent_dir, observed_missing=observed_missing)
            _read_marks(agent_dir, observed_missing=observed_missing)
            if data and not data.endswith(b'\n'):
                return (f"{agent_dir / 'inbox.jsonl'}: incomplete final line; sends cannot append. "
                        "Back up the file, then repair or remove only the incomplete tail; keep complete messages")
    except (OSError, ValueError, TypeError, KeyError) as error:
        return f"{agent_dir}: inbox cannot be read: {error}"
    return None


def _read_marks(agent_dir, *, observed_missing=()):
    """Messages read ahead of the read position, by `mv2 held`: {message id: when}."""
    path = agent_dir / 'inbox-read.json'
    marks = _ledger(path, observed_missing=observed_missing)
    if any(not isinstance(identifier, str) or not isinstance(stamp, str) for identifier, stamp in marks.items()):
        raise _ledger_damage(path, 'invalid read marks')
    return marks


def _manual(message):
    # Existing logs retain their old mailbox semantics; no live migration.
    return message.get('schema') != 2 or message['delivery'] == 'inbox-only'


def _dated(value):
    """Only a timezone-bearing timestamp can attest confirmation or a consumed inbox copy."""
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _confirmed_receipt(value):
    return isinstance(value, dict) and value.get('transcript_confirmed') is True


def _delivery_confirmed(state):
    if _dated(state.get('transcript_confirmed_at')) or _confirmed_receipt(state.get('native_receipt')):
        return True
    last = state.get('last_receipt')
    if isinstance(last, dict) and _confirmed_receipt(last.get('value')):
        return True
    for attempt in state.get('attempts', ()):
        evidence = attempt.get('delivery_receipt')
        if (_confirmed_receipt(attempt.get('value'))
                or isinstance(evidence, dict) and _confirmed_receipt(evidence.get('value'))):
            return True  # A positive can belong to a retained, older attempt.
    return False


def outcome(message, state, directory):
    """What the saved records say became of a message: {state, at}, the same for every harness. Reads no conversation
    and settles nothing. `failed` is only a definite failure that left the agent no copy; anything unsure is
    `unknown`."""
    def answer(name, at=None):
        return {'state': name, 'at': at if _dated(at) else None}

    if _delivery_confirmed(state):
        return answer('confirmed', state.get('transcript_confirmed_at'))  # proof outlasts a dismissal or a later try
    old = message.get('schema') != 2  # listed in the inbox whatever became of a try to deliver it
    tried = state.get('submission_state') not in (None, 'manual') or any(
        state.get(key) for key in ('attempts', 'native_receipt', 'last_receipt'))
    if message.get('delivery') == 'inbox-only' or old and not tried:
        return answer('inbox')
    if _dated(state.get('inbox_copy_read_at')):
        return answer('read', state['inbox_copy_read_at'])
    copy, unsure = inbox_copy(message, state) or _failed_copy(message, state), old
    if copy:
        retired = cache(lambda: _retired_targets(directory))
        if _copy_in_lineage(message, state, retired):
            return answer('waiting')  # the inbox shows it, so it must not be sent again
        unsure = retired() is None  # nothing proves the agent can no longer read the copy
    if _dated(state.get('dismissed_at')):
        return answer('dismissed', state['dismissed_at'])
    failed = state.get('submission_state') in ('failed', 'cancelled', 'launch-only')
    return answer('failed' if failed and not unsure else 'unknown')


def _failed_copy(message, state):
    """Expose definite native failures without reopening accepted or confirmed input."""
    if (state.get('failed_inbox_copy') is not True or message.get('schema') != 2
            or message.get('delivery') not in ('steer', 'follow-up')
            or state.get('submission_state') not in ('failed', 'cancelled') or _delivery_confirmed(state)):
        return False
    value = _last_receipt_value(state)
    return (not isinstance(value, dict) or value.get('launch_only') is not True
            or value.get('read_inbox') is True)


def _retired_targets(directory):
    # The append is the retirement, even if writing the new properties was interrupted.
    retired, current = set(), set()
    try:
        properties = records.properties(directory / 'properties.json', harness_optional=True)
        rows = sessions.journal(directory)
    except records.RecordError:
        return None  # An unreadable journal cannot prove a copy still belongs here.
    retirement = properties.get('native_session_transition')
    if retirement and not any(row['id'] == retirement and row.get('kind') == 'fresh-start' for row in rows):
        return None  # A missing or truncated journal cannot undo a recorded retirement.
    for row in rows:
        if row['from'] is not None:
            current.add(row['from'])
        if row.get('kind') == 'fresh-start':
            retired.update(current)
            current.clear()
        if row['to'] is not None:
            current.add(row['to'])
    return retired - current


def _copy_in_lineage(message, state, retired):
    target = state.get('target_session') or message.get('target_session')
    if not target:
        return True
    excluded = retired()
    return isinstance(target, str) and excluded is not None and target not in excluded


def _failed_inbox_status(message, state, retired):
    if _failed_copy(message, state) and _copy_in_lineage(message, state, retired):
        return 'read' if _dated(state.get('inbox_copy_read_at')) else 'waiting'
    return None


def failed_inbox_status(directory, message, state):
    """The recipient's read state for an eligible definite failure."""
    return _failed_inbox_status(message, state, lambda: _retired_targets(directory))


def _last_receipt_value(state):
    receipt = state.get('last_receipt') or (state.get('attempts') or [{}])[-1]
    return receipt.get('value') if isinstance(receipt, dict) else None


def retirement_refusal(state):
    """Recognize a retirement refusal saved as the last attempt, including pre-release records."""
    receipt = (state.get('attempts') or [{}])[-1]
    value = receipt.get('value') if isinstance(receipt, dict) else None
    if not isinstance(value, dict):
        return False
    return (value.get('retirement_refused') is True
            or (value == {'read_inbox': True} and receipt.get('state') == 'unavailable' and receipt.get('ok') is False
                and receipt.keys() == {'state', 'ok', 'reason', 'message_id', 'at', 'value'}))


def failed_copy_read(state):
    """A definite failure whose saved input the recipient already read."""
    return state.get('submission_state') == 'failed' and _dated(state.get('inbox_copy_read_at'))


def inbox_copy(message, state):
    """Only blocked-on upgrades retain manual input without positive delivery confirmation.

    Queue acceptance is not confirmation. The copy shares the saved message ID and can overlap a native
    delivery; it neither retries nor cancels that attempt. A successful inbox read consumes only the copy.
    """
    return (message.get('schema') == 2 and message.get('delivery') == 'follow-up'
            and isinstance(message.get('inbox_only_text'), str)
            and not _delivery_confirmed(state))


def _copy_text(message, state, *, failed):
    original = message.get('inbox_only_text')
    if not isinstance(original, str):
        return message['text']
    if failed or inbox_fallback(message, state) or state.get('final_reason') == 'lost':
        return original
    return 'This message may also have arrived as a follow-up.\n\n' + original


def inbox_fallback(message, state):
    """A failed upgrade is final manual input, including a failure written by a pre-update runner."""
    return (message.get('schema') == 2 and message.get('delivery') == 'follow-up'
            and isinstance(message.get('inbox_only_text'), str)
            and (state.get('submission_state') in ('failed', 'launch-only')
                 or bool(state.get('inbox_fallback_at') and state.get('dismissed_at'))))


def inbox(agent_dir, limit=50, *, after=None, all_messages=False, peek=False,
          last=None, since=None, present=None, blocking=True, unread=False):
    """Read unread manual and undelivered messages; peek and full history do not consume them.

    blocking=False raises BlockingIOError on contention so a waiter can check
    its own deadline and lifetime without keeping another lock while waiting.
    A peek never recreates an agent directory removed before its lock opens.
    unread=True (full history only) gives each message `unread`: whether an
    ordinary inbox read would still show it. It marks nothing read, and like
    a peek it never recreates a removed agent directory.
    """
    if peek and (all_messages or after is not None):
        raise ValueError('--peek cannot be combined with --all or --after')
    if unread and not all_messages:
        raise ValueError('unread flags come only with the full history')
    if (last is not None or since is not None) and not all_messages:
        raise ValueError('--last and --since require --all')
    if last is not None and (last <= 0 or after is not None):
        raise ValueError('--last must be positive and cannot be combined with --after')
    if limit is not None and limit <= 0:
        raise ValueError('Inbox limit must be positive')
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock', blocking=blocking, create_parent=not (peek or unread)):
        # These optional records share the inbox lock, so one absence snapshot covers this read/consume.
        observed_missing = missing_records(agent_dir / name for name in
            ('inbox.cursor', 'inbox-state.json', 'native-delivery.json', 'inbox-read.json'))
        result, consumed = _inbox_locked(agent_dir, observed_missing=observed_missing, limit=limit,
                                         after=after, all_messages=all_messages, peek=peek,
                                         last=last, since=since, present=present, unread=unread)
    if consumed and result['messages']:
        # Inbox-only messages read and marked read, after a successful present.
        _event(agent_dir, "message.read", {"count": len(result["messages"])})
    return result


def _inbox_locked(agent_dir, *, observed_missing, limit=50, after=None, all_messages=False, peek=False,
                  last=None, since=None, present=None, unread=False):
    """Read/consume a page under an already-held inbox lock; batch peeks always use peek=True."""
    data, read_cursor, records = _messages(agent_dir, observed_missing=observed_missing)
    states = _states(agent_dir, observed_missing=observed_missing)
    marks = _read_marks(agent_dir, observed_missing=observed_missing)
    if after is not None:
        _validate_cursor(data, after)
        if not all_messages and after > read_cursor:
            raise ValueError('Ordinary inbox reads advance automatically; use --all to browse ahead')
    start = (after or 0) if all_messages else read_cursor
    def recent(message):
        if since is None:
            return True
        try:
            timestamp = datetime.fromisoformat(message.get('at', ''))
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            return timestamp >= since
        except (ValueError, TypeError):
            return False  # Undated legacy records cannot match a time filter.
    if last is not None:
        records = [(offset, message) for offset, message in records if recent(message)][-last:]
    cursor = start
    messages, cursors = [], []
    copies = []
    retired = cache(lambda: _retired_targets(agent_dir))
    for offset, message in records:
        state = states.get(message['id'], {})
        upgraded = inbox_copy(message, state)
        failed = _failed_copy(message, state)
        unread_copy = ((not all_messages or unread) and (upgraded or failed) and not _dated(state.get('inbox_copy_read_at'))
                       and _copy_in_lineage(message, state, retired))
        # Native rows may have been skipped before their evidence changed. Their original inbox input
        # remains unread independently of the cursor; no second message or native attempt is created.
        if offset <= start and (all_messages or not unread_copy):
            continue
        if limit is not None and len(messages) >= limit:
            break
        cursor = max(cursor, offset)
        if not recent(message):
            continue
        if all_messages:
            messages.append({**message, 'tracking': {'submission_state': 'manual' if _manual(message) else 'pending', **state,
                                                     **({'read_at': marks[message['id']]} if message['id'] in marks else {})}})
            if unread:  # what an ordinary inbox read would show now: an unread copy, or an inbox-only
                # message past the read position that mv2 held hasn't read ahead
                messages[-1]['unread'] = bool(unread_copy or (_manual(message) and offset > read_cursor
                                                              and message['id'] not in marks))
        elif unread_copy:
            messages.append({**message, 'delivery': 'inbox-only', 'text': _copy_text(message, state, failed=failed),
                             **({'delivery_failed': True} if failed else {})})
            copies.append(message['id'])
        elif _manual(message) and message['id'] not in marks:
            messages.append(message)
        else:
            continue
        cursors.append(offset)
    result = {'messages': messages, 'cursor': cursor}
    if after is not None:
        result.update(start_cursor=start, read_cursor=read_cursor, message_cursors=cursors,
                      has_more=b'\n' in data[cursor:])
    # A CLI reader presents and flushes while holding the inbox lock. Failed
    # output leaves the page unread; concurrent consumers cannot overtake it.
    if present is not None:
        present(result)
    consumed = not all_messages and not peek and (cursor > read_cursor or bool(copies))
    if consumed:
        if copies:
            stamp = now()
            for identifier in copies:
                states[identifier] = {**states.get(identifier, {}), 'inbox_copy_read_at': stamp}
            write(agent_dir / 'inbox-state.json', states)
        write(agent_dir / 'inbox.cursor', cursor)
        if marks:
            ahead = {message['id'] for offset, message in records if offset > cursor}
            if any(identifier not in ahead for identifier in marks):
                write(agent_dir / 'inbox-read.json',
                      {identifier: stamp for identifier, stamp in marks.items() if identifier in ahead})
    return result, consumed


def held(agent_dir, focus_id, *, peek=False, present=None):
    """The unread messages focus `focus_id` held; unless peeking, marks only those read, after `present`."""
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock'):
        names = ('inbox.cursor', 'inbox-read.json')
        try:
            (agent_dir / 'inbox.jsonl').stat()
        except FileNotFoundError:
            names = INBOX_EVIDENCE
        observed_missing = missing_records(agent_dir / name for name in names)
        _, cursor, records = _messages(agent_dir, observed_missing=observed_missing)
        marks = _read_marks(agent_dir, observed_missing=observed_missing)
        messages = [message for offset, message in records
                    if offset > cursor and focus_id and message.get('focus') == focus_id and message.get('intended')
                    and _manual(message) and message['id'] not in marks]
        result = {'messages': messages}
        if present is not None:
            present(result)
        consumed = not peek and bool(messages)
        if consumed:
            stamp = now()
            write(agent_dir / 'inbox-read.json', {**marks, **{message['id']: stamp for message in messages}})
            # Rewritten unchanged, so whatever watches the read position (the Claude mod's status line, listen)
            # counts again.
            write(agent_dir / 'inbox.cursor', cursor)
    if consumed:
        _event(agent_dir, "message.read", {"count": len(messages)})
    return result


def focus_note(agent_dir, focus_id, *, blocking=True):
    """The ID of mv2's saved note about focus `focus_id`'s held messages, from the whole history, or None."""
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock', blocking=blocking):
        _, _, records = _messages(agent_dir)
    for _, message in records:
        sender = message.get('from')
        if (message.get('schema') == 2 and message.get('delivery') == 'follow-up' and focus_id
                and message.get('focus_note') == focus_id and isinstance(sender, dict) and sender.get('core') is True):
            return message['id']
    return None


def message_record(agent_dir, message_id):
    agent_dir = Path(agent_dir)
    # A read: never makes the agent's folder again (FileNotFoundError once it's gone).
    with lock(agent_dir / '.inbox.lock', create_parent=False):
        observed_missing = missing_records(agent_dir / name for name in
                                           ('inbox.cursor', 'inbox-state.json', 'native-delivery.json'))
        _, _, records = _messages(agent_dir, observed_missing=observed_missing)
        message = next((m for _, m in records if m['id'] == message_id), None)
        if message is None:
            raise ValueError('Message does not belong to this recipient inbox')
        return message, _states(agent_dir, observed_missing=observed_missing).get(message_id, {})


def acceptance_contexts(agent_dir, native_id, home, body, *, current_launch):
    """Snapshot acceptances and their exact receipts together before matching transcript rows."""
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock'):
        cohort, receipts, active = [], {}, []
        observed_missing = missing_records(agent_dir / name for name in
                                           ('inbox.cursor', 'inbox-state.json', 'native-delivery.json'))
        _, _, messages = _messages(agent_dir, observed_missing=observed_missing)
        bodies = {message['id']: message.get('text') for _, message in messages}
        states = _states(agent_dir, observed_missing=observed_missing)

        def add(identifier, logical, saved, target, receipt, launch):
            if target is not None and target != native_id:
                return
            if target is None or not isinstance(saved, dict) or not all(isinstance(saved.get(key), str)
                                                      for key in ('home', 'text', 'since')):
                other_body = bodies.get(logical)
                if isinstance(other_body, str) and other_body.strip() != body.strip():
                    return  # Equal framed text requires equal bodies even before snapshots existed.
                cohort.append((identifier, None, ''))  # Never turn incomplete framing into text proof.
            elif saved['home'] == home:
                cohort.append((identifier, saved['text'], saved['since']))
            else:
                return
            if isinstance(receipt, dict) and receipt.get('transcript_confirmed') is True:
                receipts[identifier] = receipt
            if launch == current_launch:
                active.append(identifier)

        for identifier, state in states.items():
            attempts = state.get('attempts') or []
            accepted = [attempt for attempt in attempts if attempt.get('state') in ('ok', 'native_queued')]
            if state.get('submission_state') != 'accepted' and not accepted:
                continue
            saved = state.get('delivery_context')
            if any('native_message_id' in attempt for attempt in attempts):
                # Every accepted retry owns its own row, including one that arrived
                # after a newer attempt. Keep all of them in a legacy text cohort.
                for attempt in accepted:
                    wire = attempt.get('native_message_id') or identifier
                    snapshot = attempt.get('delivery_context')
                    if not snapshot and isinstance(saved, dict) and saved.get('native_message_id') == wire:
                        snapshot = saved
                    receipt = (attempt.get('delivery_receipt') or {}).get('value')
                    if isinstance(saved, dict) and saved.get('native_message_id') == wire:
                        receipt = state.get('native_receipt') or receipt
                    add(wire, identifier, snapshot, attempt.get('native_session_id'), receipt, attempt.get('launch_id'))
                continue
            target = (saved.get('native_id') if isinstance(saved, dict) else state.get('target_session')
                      or next((attempt.get('native_session_id') for attempt in reversed(accepted)), None))
            launch = (current_launch if isinstance(saved, dict) and saved.get('launch_id') == current_launch
                      or any(attempt.get('launch_id') == current_launch for attempt in accepted) else None)
            add(identifier, identifier, saved, target, state.get('native_receipt'), launch)
        return tuple(cohort), receipts, tuple(active)


def update_message(agent_dir, message_id, **changes):
    """Merge delivery evidence under the recipient inbox lock."""
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock'):
        observed_missing = missing_records(agent_dir / name for name in
                                           ('inbox.cursor', 'inbox-state.json', 'native-delivery.json'))
        _, _, records = _messages(agent_dir, observed_missing=observed_missing)
        message = next((m for _, m in records if m['id'] == message_id), None)
        if message is None:
            raise ValueError('Message does not belong to this recipient inbox')
        states = _states(agent_dir, observed_missing=observed_missing)
        before = states.get(message_id, {})
        states[message_id] = after = {**before, **changes}
        if 'submission_state' in changes:
            terminal = ('failed', 'cancelled')
            if after['submission_state'] not in terminal:
                after.pop('failed_inbox_copy', None)
            elif before.get('submission_state') not in terminal:
                after['failed_inbox_copy'] = True
        if (message.get('schema') == 2 and message.get('delivery') == 'follow-up'
                and isinstance(message.get('inbox_only_text'), str)
                and after.get('submission_state') in ('failed', 'launch-only') and not after.get('dismissed_at')):
            # One atomic ledger write finalizes the original as manual input and excludes every native retry.
            # Unconfirmed attempts keep their native state and also have an inbox copy, without this dismissal.
            stamp = now()
            after.update(dismissed_at=stamp, inbox_fallback_at=stamp)
        write(agent_dir / 'inbox-state.json', states)
        if after.get('submission_state') in ('submitting', 'accepted', 'unknown', 'cancelled', 'launch-only'):
            proof = agent_dir / 'inbox-unsubmitted' / (message_id + '.json')
            if exists_replaced(proof):
                proof.unlink()
                # Do not let a crash resurrect a negative proof after submission.
                descriptor = os.open(proof.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
    # Transitions only, each once: accepted, then (maybe later) confirmed in the transcript; or a definite failure.
    if after.get('submission_state') == 'accepted' and before.get('submission_state') != 'accepted':
        _event(agent_dir, "message.delivered", {"id": message_id, "stage": "accepted"})
    if _dated(after.get('transcript_confirmed_at')) and not _dated(before.get('transcript_confirmed_at')):
        _event(agent_dir, "message.delivered", {"id": message_id, "stage": "confirmed"})
    if after.get('submission_state') == 'failed' and before.get('submission_state') != 'failed':
        attempts = after.get('attempts') or [{}]
        reason = attempts[-1].get('reason') if isinstance(attempts[-1], dict) else None
        receipt = after.get('last_receipt') or {}
        if isinstance(receipt.get('value'), dict) and receipt['value'].get('delivery_rejected') is True:
            reason = receipt.get('reason')
        _event(agent_dir, "message.failed", {"id": message_id, "reason": reason})
    if after.get('final_reason') == 'lost' and before.get('final_reason') != 'lost':
        _event(agent_dir, "message.failed", {"id": message_id,
               "reason": (after.get('last_receipt') or {}).get('reason'), "lost_when_stopped": True})
    return after


def _observation_records(agent_dir, *, growing=False):
    """Caller holds the inbox lock. Both receipt reads allow growing history and ledgers."""
    names = ('inbox.jsonl', 'inbox-state.json', 'native-delivery.json', 'inbox.cursor')
    observed_missing = missing_records(agent_dir / name for name in names)
    max_bytes = None if growing else records.MAX_BYTES
    _, _, messages = _messages(agent_dir, observed_missing=observed_missing, max_bytes=max_bytes, strict=True)
    identifiers, seen = set(), set()
    for _, message in messages:
        identifier = message.get('id') if isinstance(message, dict) else None
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            raise ValueError('The delivery observation history has ambiguous message identities')
        seen.add(identifier)
        if message.get('schema') == 2 and message.get('delivery') in ('steer', 'follow-up'):
            identifiers.add(identifier)
    states = _states(agent_dir, observed_missing=observed_missing,
                     budget=records.ReadBudget(None if growing else 3 * records.MAX_BYTES))
    return states, identifiers


def delivery_observation_snapshot(agent_dir, *, growing=False):
    """Read canonical delivery evidence, with an opt-in for growing inbox files."""
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock', create_parent=False, blocking=False):
        states, identifiers = _observation_records(agent_dir, growing=growing)
        return {identifier: states.get(identifier, {}) for identifier in identifiers}


def confirm_delivery_attempt(agent_dir, message_id, expected, index, event, *, current_index):
    """Commit one scoped observation only while its exact attempt snapshot is current."""
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock', create_parent=False, blocking=False):
        states, identifiers = _observation_records(agent_dir, growing=True)
        if message_id not in identifiers:
            return True
        current = states.get(message_id)
        if current != expected:
            return False
        attempts = list(current.get('attempts') or [])
        attempt = attempts[index]
        latest = (index == current_index and not current.get('dismissed_at')
                  and not current.get('uncheckable_reported_at')
                  and current.get('submission_state') not in ('cancelled', 'launch-only', 'manual'))
        previous = attempt.get('delivery_receipt') or {}
        current_receipt = current.get('native_receipt') or {}
        if (isinstance(previous.get('value'), dict) and previous['value'].get('transcript_confirmed') is True
                and (not latest or current_receipt.get('transcript_confirmed') is True)):
            return True
        value = {'transcript_confirmed': True, 'evidence': 'native-user-item',
                 **{key: event[key] for key in ('native_session_id', 'turn_id', 'item_id', 'client_message_id')}}
        receipt = {'state': 'native_queued', 'ok': True, 'message_id': message_id,
                   'reason': 'Message observed in its native conversation', 'value': value}
        attempts[index] = {**attempt, 'delivery_receipt': receipt}
        after = {**current, 'attempts': attempts}
        if latest:
            after.update(native_receipt=value, last_receipt=receipt,
                         transcript_confirmed_at=current.get('transcript_confirmed_at') or now())
            after['submission_state'] = 'accepted'
        states[message_id] = after
        write(agent_dir / 'inbox-state.json', states)
    if after.get('submission_state') == 'accepted' and current.get('submission_state') != 'accepted':
        _event(agent_dir, 'message.delivered', {'id': message_id, 'stage': 'accepted'})
    if latest and not _dated(current.get('transcript_confirmed_at')):
        _event(agent_dir, 'message.delivered', {'id': message_id, 'stage': 'confirmed'})
    return True


def confirm_message_id(agent_dir, message_id, expected):
    """Commit a migration's exact-ID positive only if the saved acceptance has not changed."""
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock', create_parent=False):
        states = _states(agent_dir)
        current = states.get(message_id)
        if current != expected or not isinstance(current, dict) or current.get('submission_state') != 'accepted':
            return False
        states[message_id] = {**current, 'native_receipt': {'transcript_confirmed': True, 'evidence': 'message-id'},
                              'transcript_confirmed_at': now()}
        write(agent_dir / 'inbox-state.json', states)
    _event(agent_dir, 'message.delivered', {'id': message_id, 'stage': 'confirmed'})
    return True


def dismissible(message, state):
    receipt = state.get('native_receipt')
    confirmed = (state.get('transcript_confirmed_at')
                 or isinstance(receipt, dict) and receipt.get('transcript_confirmed') is True)
    return (message.get('schema') == 2 and message.get('delivery') in ('steer', 'follow-up')
            and state.get('submission_state') in ('failed', 'launch-only', 'accepted', 'unknown', 'submitting')
            and not failed_copy_read(state)
            and not (confirmed or state.get('dismissed_at') or state.get('uncheckable_reported_at')))


def dismiss_messages(agent_dir, message_ids):
    """Caller holds send, launch and delivery locks; close failures and uncertainty without changing evidence."""
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock'):
        observed_missing = missing_records(agent_dir / name for name in
                                           ('inbox.cursor', 'inbox-state.json', 'native-delivery.json'))
        _, _, messages = _messages(agent_dir, observed_missing=observed_missing)
        states = _states(agent_dir, observed_missing=observed_missing)
        dismissed = {'failures': [], 'unconfirmed': [], 'inbox': []}
        retired = cache(lambda: _retired_targets(agent_dir))
        for _, message in messages:
            state = states.get(message['id'], {})
            if message['id'] not in message_ids or not dismissible(message, state):
                continue
            states[message['id']] = {**state, 'dismissed_at': now()}
            category = 'failures' if state['submission_state'] in ('failed', 'launch-only') else 'unconfirmed'
            dismissed[category].append(message['id'])
            if _failed_inbox_status(message, state, retired) == 'waiting':
                dismissed['inbox'].append(message['id'])
        if any(dismissed.values()):
            write(agent_dir / 'inbox-state.json', states)
    return dismissed


def claim_inbox_read_report(agent_dir, message_id):
    """Report a failed copy read in the inbox once, leaving the native receipt intact."""
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock'):
        states = _states(agent_dir)
        current = states.get(message_id, {})
        if not failed_copy_read(current) or current.get('inbox_read_reported_at') or current.get('dismissed_at'):
            return False
        states[message_id] = {**current, 'inbox_read_reported_at': now()}
        write(agent_dir / 'inbox-state.json', states)
        return True


def claim_cancelled_report(agent_dir, message_id):
    """Claim one final cancellation report even when checkers read the same snapshot."""
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock'):
        states = _states(agent_dir)
        current = states.get(message_id, {})
        if current.get('submission_state') != 'cancelled' or current.get('cancelled_reported_at'):
            return None
        states[message_id] = claimed = {**current, 'cancelled_reported_at': now()}
        write(agent_dir / 'inbox-state.json', states)
        return claimed


def claim_uncheckable_report(agent_dir, message_id):
    """Claim a diagnostic once without turning uncertain delivery into failure."""
    agent_dir = Path(agent_dir)
    with lock(agent_dir / '.inbox.lock'):
        states = _states(agent_dir)
        current = states.get(message_id, {})
        if current.get('uncheckable_reported_at'):
            return None
        states[message_id] = claimed = {**current, 'uncheckable_reported_at': now()}
        write(agent_dir / 'inbox-state.json', states)
        return claimed


def finish_wake(directory, launch_id, message_id, started, reason='', *, uncertain=False, prompt_context=None):
    """Record process-start evidence for a CLI prompt and return whether it changed."""
    if not message_id:
        return False
    with lock(directory / '.delivery.lock'):
        _, tracking = message_record(directory, message_id)
        if (tracking.get('wake_launch_id') != launch_id or
                tracking.get('submission_state') not in ('submitting', 'unknown')):
            return False
        if uncertain:
            reason += '\nStarting prompt consumption is unconfirmed; no automatic resend'
        receipt = {'state': 'unknown' if uncertain else 'ok' if started else 'error', 'ok': started, 'at': now(),
                   'reason': ('Started the resumed session with this message as its interactive prompt; '
                              'consumption is unconfirmed') if started else reason,
                   'launch_id': launch_id, 'value': {'transcript_confirmed': None}}
        update_message(directory, message_id, submission_state='unknown' if uncertain else 'accepted' if started else 'failed',
                       attempts=[*tracking.get('attempts', [])[:-1], receipt], native_receipt=receipt['value'],
                       **({'wake_prompt_context': prompt_context} if prompt_context is not None else {}))
        return True


def end_startup_messages(directory, launch_id, reason):
    """Fail never-submitted input and count what can be retried. Caller holds .launch.lock."""
    failed = retryable = waiting = 0
    retired = cache(lambda: _retired_targets(directory))
    if launch_id is not None:
        for message in inbox(directory, all_messages=True, limit=None)['messages']:
            tracking = message['tracking']
            if tracking.get('deferred_launch_id') == launch_id and tracking['submission_state'] == 'pending':
                receipt = {'state': 'unavailable', 'ok': False, 'reason': reason, 'at': now()}
                saved = update_message(directory, message['id'], submission_state='failed',
                                       attempts=[*tracking.get('attempts', []), receipt], last_receipt=receipt)
                failed += 1
                waiting += int(_failed_inbox_status(message, saved, retired) == 'waiting')
                if not saved.get('dismissed_at') and not saved.get('uncheckable_reported_at'):
                    retryable += 1
    return {'failed_startup_messages': failed, 'retryable_startup_messages': retryable,
            **({'startup_messages_in_inbox': waiting} if waiting else {})}


def cancel_delivery_messages(directory, message_ids):
    """Record exact local cancellations and count the unread copies they leave."""
    waiting = 0
    retired = cache(lambda: _retired_targets(directory))
    for message_id in dict.fromkeys(message_ids):
        try:
            message, _ = message_record(directory, message_id)
        except ValueError:
            continue  # Native input from another client is not a core inbox record.
        saved = update_message(directory, message_id, submission_state='cancelled', cancelled_at=now(),
                               last_receipt={'state': 'unavailable', 'reason': 'Cancelled by explicit agent stop'})
        waiting += int(_failed_inbox_status(message, saved, retired) == 'waiting')
    return {'cancelled_messages_in_inbox': waiting} if waiting else {}


def unread_senders(directory):
    """Best-effort advice, never a consuming read or a wait on another inbox reader."""
    try:
        if not (directory / 'inbox.jsonl').exists():
            return set()
        messages = inbox(directory, limit=None, peek=True, blocking=False)['messages']
        # IDs survive moves; the saved universe is the sender's old routing address.
        return {sender['agent_id'] for message in messages
                if isinstance(sender := message.get('from'), dict)
                and isinstance(sender.get('agent_id'), str)}
    except Exception:
        return set()
