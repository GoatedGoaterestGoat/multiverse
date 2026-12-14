"""Person-controlled agent names, retirement and successor relationships."""
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from shlex import quote
import time
from uuid import UUID

from .. import display, harnesses, universe
from ..harnesses.types import Message, NativeResult, SessionHandle
from ..plugins import access
from ..store import lock, now, uid, write
from ..terminal.tmux import observe, owned
from ..universe import agents, blocked, mailbox, records
from ..universe.agents import former_names, retired
from . import agent_identity, effects, native, navigation

KEEP = object()


def _controller(root, action):
    access.require('act', action)
    if agent_identity.runs_in_agent(root=root):
        raise ValueError(f'An agent cannot {action}. Use a terminal outside an agent.')


def _current(root, reference, directory):
    if agents.directory(root, reference, allow_damaged=True) != directory:
        raise ValueError('The agent changed while waiting. Select it again.')
    return records.properties(directory / 'properties.json')


def _event(directory, kind, properties, data):
    agents._event(directory, kind, None, data, properties)


def rename(root, reference, name):
    root = universe.resolve(root)
    _controller(root, 'rename an agent')
    universe.slug(name)
    directory = agents.directory(root, reference, allow_damaged=True)
    result = {'ok': True, 'name': name, 'notices': []}
    with lock(directory / '.launch.lock', create_parent=False):
        with agents.sessions.namespace(root), lock(root / 'state' / '.agents.lock'), \
                lock(directory / '.properties.lock', create_parent=False):
            properties = _current(root, reference, directory)
            old = properties['name']
            result.update(id=properties['id'], previous=old)
            if old == name:
                return {**result, 'session_name': 'unchanged'}
            agents.check_available_name(root, name, locked=True, exclude=directory)
            stamp = now()
            history = [*former_names(properties), {'name': old, 'at': stamp}][-8:]
            properties.update(name=name, renamed_from=history, updated_at=stamp)
            _set_note(properties, 'rename', f'You are now named {name}.')
            write(directory / 'properties.json', properties)
        _event(directory, 'agent.renamed', properties, {'old': old, 'new': name})
        _rename_native(root, directory, properties, result)
    deliver_notes(root, directory)
    return result


def _rename_native(root, directory, properties, result):
    """The saved rename is authoritative even when an optional title update fails."""
    result['session_name'] = 'unavailable'
    try:
        facts = agents.runtime(directory)
        live = observe(properties, facts)['live']
        if live == 'alive':
            backend, pane = owned(properties, facts)
            backend.run('rename-window', '-t', pane, display.clean(properties['name']) or 'agent')
        adapter = harnesses.load(root, properties['harness'])
        session = SessionHandle.from_records(properties, facts, directory)
        capabilities = effects.call(adapter, 'capabilities', session, None)
        supported = capabilities.get('session_name')
        rename_hook = native.adapter_hook(adapter, 'rename_session')
        if supported and supported.state == 'supported':
            result['session_name'] = 'next_resume'
        elif not rename_hook and getattr(adapter, 'family', None) == '':
            result['session_reason'] = 'This harness has no session naming.'
        if live != 'alive' or not rename_hook:
            return
        if navigation.pending(facts):
            raise ValueError('The conversation is changing. Its current session cannot be renamed.')
        _, adapter, session, executor = native.context(root, directory.name, reconcile=True)
        executor.check_session()
        if not session.native_id:
            raise ValueError('The native session is not bound yet.')
        reply = effects.call(adapter, 'rename_session', session, properties['name'], executor)
        if isinstance(reply, NativeResult) and reply.state == 'ok':
            result['session_name'] = 'renamed'
        elif isinstance(reply, NativeResult):
            if reply.state == 'native_queued':
                result['session_name'] = 'queued'
            elif reply.state == 'unknown':
                result['session_name'] = 'unconfirmed'
            result['session_reason'] = reply.reason
        else:
            result['session_reason'] = 'The harness returned an invalid rename result.'
    except Exception as error:  # A native rename can fail after the record was saved.
        result['session_reason'] = str(error)


def _successor(root, properties, reference):
    target_dir = agents.directory(root, reference)
    target = records.properties(target_dir / 'properties.json')
    if target['id'] == properties['id']:
        raise ValueError('An agent cannot be its own successor.')
    if retired(target):
        raise ValueError(f'{target["name"]} is retired. Choose an active successor.')
    return {'id': target['id'], 'name': target['name']}


def retire(root, reference, *, successor_ref=KEEP, undo=False):
    root = universe.resolve(root)
    _controller(root, 'unretire an agent' if undo else 'retire an agent')
    directory = agents.directory(root, reference, allow_damaged=True)
    with agents.sessions.namespace(root), lock(directory / '.properties.lock', create_parent=False):
        properties = _current(root, reference, directory)
        previous = successor(properties)
        selected = previous if successor_ref is KEEP else (
            _successor(root, properties, successor_ref) if successor_ref is not None else None)
        was_retired = retired(properties)
        if was_retired != (not undo) or selected != previous:
            _save_retirement(root, directory, properties, selected, undo=undo)
    deliver_notes(root, directory)
    return {'ok': True, 'id': properties['id'], 'name': properties['name'],
            'retired': properties.get('retired'), 'successor': current_successor(root, properties)}


def _save_retirement(root, directory, properties, selected, *, undo=False):
    previous, was_retired = successor(properties), retired(properties)
    stamp = now()
    retirement = properties['retired'] if was_retired else {'at': stamp}
    properties.update(retired=None if undo else retirement,
                      successor=selected, updated_at=stamp)
    note = 'You are no longer retired.' if undo else _retired_reason(root, properties, own=True)
    _set_note(properties, 'retirement', note)
    write(directory / 'properties.json', properties)
    if undo:
        _event(directory, 'agent.unretired', properties, {})
    elif not was_retired:
        _event(directory, 'agent.retired', properties, {'successor': selected})
    elif previous != selected:
        _event(directory, 'agent.successor', properties, {'successor': selected})


def successor(properties):
    entry = properties.get('successor')
    if isinstance(entry, dict) and all(isinstance(entry.get(key), str) and entry[key] for key in ('id', 'name')):
        return {key: entry[key] for key in ('id', 'name')}
    return None


def _find(root, identity):
    try:
        if str(UUID(identity)) == identity:
            return blocked._find(root, identity)
    except (OSError, ValueError):
        pass
    return None


def current_successor(root, properties):
    link = successor(properties)
    if link and (data := _find(root, link['id'])):
        return {'id': link['id'], 'name': data['name']}
    return link


def _retired_reason(root, properties, *, own=False):
    name = display.clean(properties['name'])
    text = 'You are retired.' if own else f'{name} is retired.'
    if link := current_successor(root, properties):
        owner = 'Your' if own else f"{name}'s"
        text += f" {owner} work has been handed over to {display.clean(link['name'])}."
    return text


def _set_note(properties, kind, text):
    notes = properties.get('policy_notes')
    notes = dict(notes) if isinstance(notes, dict) else {}
    notes[kind] = text
    properties['policy_notes'] = notes


def project_rows(rows, *, only=None):
    """Resolve relationships from the same listing, including retired rows hidden by the caller."""
    by_scope = {}
    for _, row in rows:
        if not row.get('damaged'):
            by_scope.setdefault(row['universe'], {})[row['id']] = row
    if only is not None:
        for scope, known in by_scope.items():
            for path in agents.record_paths(Path(scope)):
                try:
                    data = records.properties(path)
                    identity = records.require_agent_id(path, data)
                except records.RecordError:
                    continue
                known.setdefault(identity, data)
    predecessors = {}
    for scope, known in by_scope.items():
        for row in known.values():
            if retired(row) and (link := successor(row)) and link['id'] in known:
                predecessors.setdefault((scope, link['id']), []).append({'id': row['id'], 'name': row['name']})
    for _, row in rows:
        scope, identity = row.get('universe'), row.get('id')
        row['renamed_from'] = former_names(row)
        row['succeeds'] = sorted(predecessors.get((scope, identity), ()), key=lambda item: (item['name'], item['id']))
        row['retired'] = row.get('retired') if retired(row) else None
        if row['retired']:
            row.update(phase='retired', blocked_on=None)
        link = successor(row)
        if link and (following := by_scope.get(scope, {}).get(link['id'])):
            link = {'id': link['id'], 'name': following['name']}
        row['successor'] = link
    return rows


def deliver_notes(root, directory, launch_id=None):
    """Offer only the latest note of each kind, once, when its native session can take a follow-up."""
    try:
        properties = records.properties(directory / 'properties.json')
        if not properties.get('policy_notes'):
            return
        deadline = time.monotonic() + (1 if launch_id is not None else 0)
        with ExitStack() as locks:
            while True:
                try:
                    locks.enter_context(lock(directory / '.launch.lock', create_parent=False, blocking=False))
                    locks.enter_context(lock(directory / '.delivery.lock', create_parent=False, blocking=False))
                except BlockingIOError:
                    locks.close()  # A competing delivery can finish while this callback waits.
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    time.sleep(min(.05, remaining))
                else:
                    break
            _, adapter, session, executor = native.context(root, directory.name, reconcile=True)
            facts = executor.facts
            if (launch_id is not None and session.launch_id != launch_id
                    or not facts.get('startup_checked', True) or navigation.pending(facts)
                    or facts.get('startup_delivery') == 'waiting'):
                return
            executor.check_session()
            supported = effects.call(adapter, 'capabilities', session, executor).get('send_follow_up')
            if supported is None or supported.state != 'supported':
                return
            with agents.sessions.namespace(root), lock(directory / '.properties.lock', create_parent=False):
                properties = records.properties(directory / 'properties.json')
                notes = properties.pop('policy_notes', None)
                if not isinstance(notes, dict):
                    return
                # An interrupted submission is never replayed. A newer note can be queued independently.
                write(directory / 'properties.json', properties)
            for kind in ('rename', 'retirement'):
                if isinstance(text := notes.get(kind), str) and text:
                    native.submit_input(directory, adapter, session,
                                        Message(uid(), text, {'core': True, 'name': 'mv2'}, delivery='follow-up',
                                                framed=text, sent_at=now()), executor)
    except Exception:
        pass  # The saved name and policy stand when the native channel is unavailable.


def _message_origin(root, sender):
    if not isinstance(sender, dict) or sender.get('core') is True:
        return None
    origin = sender.get('agent_origin') or sender
    identity = origin.get('agent_id') if isinstance(origin, dict) else None
    saved = origin.get('universe') if isinstance(origin, dict) else None
    if not identity and not sender.get('agent_process'):
        return None
    scope = None
    if isinstance(saved, str) and Path(saved).is_absolute():
        try:
            scope = universe.exact(Path(saved))
        except (OSError, ValueError):
            pass
    tops = sorted({agents.sessions.top(path) for path in (root, scope) if path is not None})
    return identity, scope, tops


def _blocking_retirement(root, recipient, sender, origin):
    identity, scope, tops = origin
    caller = _find(scope, identity) if scope is not None and isinstance(identity, str) else None
    if caller is None and isinstance(identity, str) and sender.get('agent_origin'):
        for top in tops:  # Moves within the related tree keep the sender's identity.
            found = next(((path, record) for path in universe.tree(top) if path != scope
                          and (record := _find(path, identity))), None)
            if found:
                scope, caller = found
                break
    if caller and retired(caller) and (scope != root or (successor(caller) or {}).get('id') != recipient['id']):
        return scope, caller
    if retired(recipient) and (not caller or scope != root or (successor(recipient) or {}).get('id') != identity):
        return root, recipient
    return None


@contextmanager
def message_admission(root, directory, sender):
    """Serialize the saved-input or submission decision with retirement in either universe."""
    origin = _message_origin(root, sender)
    if origin is None:
        yield None
        return
    with ExitStack() as stack:
        for selected in origin[2]:
            stack.enter_context(agents.sessions.namespace(selected))
        recipient = records.properties(directory / 'properties.json')
        blocked = _blocking_retirement(root, recipient, sender, origin)
        yield _retired_reason(*blocked) if blocked else None


def retirement_delivery_advice(root, recipient, sender, previous_refusal=False):
    """Read current policy for a retired recipient or a saved retirement refusal without taking namespace locks."""
    with suppress(OSError, ValueError, TypeError, KeyError):  # Advice must not hide existing evidence.
        if (previous_refusal or retired(recipient)) and (origin := _message_origin(root, sender)):
            if blocked := _blocking_retirement(root, recipient, sender, origin):
                scope, agent = blocked
                command = 'mv2' if root == scope else f'mv2 -u {quote(str(scope))}'
                return f"{_retired_reason(scope, agent)} Run {command} unretire {quote(agent['name'])}."
    return None


def refuse_saved(directory, message, tracking, reason):
    """Keep refused deferred input in the unread inbox with its exact refusal."""
    receipt = {'state': 'unavailable', 'ok': False, 'reason': reason, 'message_id': message['id'],
               'at': now(), 'value': {'read_inbox': True}}
    if (tracking.get('submission_state', 'pending') in ('pending', 'failed')
            and (tracking.get('last_receipt') or {}).get('reason') != reason):
        saved = {**receipt, 'value': {'retirement_refused': True}}
        mailbox.update_message(directory, message['id'], submission_state='failed',
                               attempts=[*tracking.get('attempts', ()), saved])
    return receipt


def handoff_actor(root):
    actor = agent_identity.sender_actor(acting='spawn a successor')
    if actor is None:
        raise ValueError('Only an agent can spawn its own successor.')
    if root != actor.root:
        raise ValueError('A successor must be spawned in the calling agent’s universe.')
    return actor


def reserve_handoff(root, actor, child, launch_id):
    """Reserve one child for this authenticated predecessor before releasing the new runner."""
    with agents.sessions.namespace(root), lock(actor.directory / '.properties.lock', create_parent=False):
        current = handoff_actor(root)
        if current.identity != actor.identity or current.directory != actor.directory:
            raise ValueError('The calling agent changed before the successor could start.')
        data = records.properties(actor.directory / 'properties.json')
        if pending := data.get('handoff_pending'):
            _recover_handoff(root, actor.directory, data)
            if data.get('handoff_pending') and _handoff_in_flight(root, pending):
                raise ValueError('A successor is already starting. Wait for that launch to finish.')
        data['handoff_pending'] = {'id': child['id'], 'launch': launch_id}
        write(actor.directory / 'properties.json', data)


def _handoff_record(root, pending):
    folder = root / 'state' / 'agents' / str(UUID(pending['id']))
    child = records.properties(folder / 'properties.json')
    link = child.get('handoff_from')
    if child['id'] != pending['id'] or not isinstance(link, dict) or link.get('launch') != pending['launch']:
        raise ValueError('The saved handoff does not identify this successor.')
    return folder, child


def _handoff_in_flight(root, pending):
    try:
        folder, child = _handoff_record(root, pending)
        facts = agents.runtime(folder)
        return (facts.get('launch_id') == pending['launch'] and facts.get('state') not in ('failed', 'stopped', 'dormant')
                and observe(child, facts)['live'] not in ('stopped', 'dormant'))
    except (OSError, KeyError, TypeError, ValueError):
        return False


def _recover_handoff(root, directory, properties):
    """Complete a ready child’s saved handoff once, with the namespace and predecessor properties locked."""
    pending = properties.get('handoff_pending')
    if not isinstance(pending, dict):
        return False
    try:
        _, child = _handoff_record(root, pending)
    except (OSError, KeyError, TypeError, ValueError):
        return False
    link = child['handoff_from']
    if link.get('id') != properties['id'] or link.get('ready') is not True:
        return False
    properties.pop('handoff_pending')
    _save_retirement(root, directory, properties, {'id': child['id'], 'name': child['name']})
    return True


def repair_handoff(root, directory):
    """A report can settle a recorded handoff, even if the harness definition is damaged."""
    path = directory / 'properties.json'
    if not records.properties(path, harness_optional=True).get('handoff_pending'):
        return
    with agents.sessions.namespace(root), lock(directory / '.properties.lock', create_parent=False):
        completed = _recover_handoff(root, directory, records.properties(path, harness_optional=True))
    if completed:
        deliver_notes(root, directory)


def finish_handoff(root, directory, launch_id, *, ready, blocking=True):
    """Save readiness before retirement, so an interrupted two-record update can finish later."""
    properties = records.properties(directory / 'properties.json')
    if not isinstance(properties.get('handoff_from'), dict):
        return
    predecessor = None
    with lock(directory / '.launch.lock', create_parent=False, blocking=blocking), \
            agents.sessions.namespace(root), lock(directory / '.properties.lock', create_parent=False):
        properties = records.properties(directory / 'properties.json')
        link = properties.get('handoff_from')
        if (not isinstance(link, dict) or link.get('launch') != launch_id or link.get('complete')
                or not isinstance(link.get('id'), str) or not link['id']):
            return
        if agents.runtime(directory).get('launch_id') != launch_id:
            return
        predecessor = agents.directory(root, link['id'], allow_damaged=True)
        with lock(predecessor / '.properties.lock', create_parent=False):
            other = records.properties(predecessor / 'properties.json')
            if other['id'] != link['id']:
                raise ValueError('The handoff predecessor changed.')
            ready = ready or link.get('ready') is True
            if ready:
                if link.get('ready') is not True:
                    link['ready'] = True
                    write(directory / 'properties.json', properties)
                _recover_handoff(root, predecessor, other)
                link['complete'] = True
            else:
                if other.get('handoff_pending') == {'id': properties['id'], 'launch': launch_id}:
                    other.pop('handoff_pending')
                    write(predecessor / 'properties.json', other)
                properties.pop('handoff_from')
            write(directory / 'properties.json', properties)
    if ready and predecessor is not None:
        deliver_notes(root, predecessor)


@contextmanager
def handoff_attempt(root, directory, launch_id, *, enabled):
    try:
        yield
    except BaseException:
        if enabled:
            with suppress(OSError, ValueError, RuntimeError):
                finish_handoff(root, directory, launch_id, ready=False)
        raise


def handoff_result(root, directory, launch_id, actor, result):
    ready = result.get('ready') is True
    with suppress(OSError, ValueError, RuntimeError):
        finish_handoff(root, directory, launch_id, ready=ready)
    if not ready:
        return result
    parent = _find(root, actor.identity)
    if parent and retired(parent) and (successor(parent) or {}).get('id') == result['id']:
        return {**result, 'notices': [*result.get('notices', ()), f"Retired {parent['name']} after its successor started."]}
    return {**result, 'notices': [*result.get('notices', ()),
                                  'The successor started, but the calling agent was not retired.']}
