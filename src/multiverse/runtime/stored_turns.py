"""Derive ordered turn edges from the public reader's grouping."""

from ..harnesses.types import TurnEnded, TurnJoined, TurnStarted
from .transcripts import CURSOR_PREFIX, TurnReference, _pack


def initial(previous):
    """Carry a witnessed opener across an upgrade from explicit edges."""
    active = previous.get('active')
    if active is None:
        return {}
    kind = active['kind']
    return {kind: {'anchor': active['identity'], 'turn': previous.get('starts', {}).get(active['identity']),
                   'last': previous.get('last_ref') or active['identity'], 'ended': False}}


def derive(state, edge, projection, *, closing=False, end_only=False):
    """Update one conversation's checkpoint and derive transitions with their current references."""
    found = []
    if projection is None:
        if edge is not None:
            state['fallbacks'] = state.get('fallbacks', 0) + 1
            covered = state.get('covered')
            state['covered'] = edge.through
            state['covered_command'] = False
            if edge.starting and edge.through not in (covered, state.get('last_call')):
                state['last_call'] = edge.through
                state['prompt'] = {'anchor': edge.through, 'turn': None, 'last': edge.through, 'ended': False}
                attempts = set(edge.attempts.values())
                attempt = attempts.pop() if len(attempts) == 1 else None
                found.append((TurnStarted(turn=edge.through, ref=None, kind='prompt', source='harness',
                                           attempt=attempt),
                              TurnReference()))
            prompt = state.get('prompt')
            if (not edge.starting and edge.ending is None and edge.command_ending is None
                    and edge.through != covered and prompt is not None and not prompt['ended']):
                for attempt in dict.fromkeys(edge.attempts.values()):
                    found.append((TurnJoined(turn=prompt['anchor'], ref=None, source='harness', attempt=attempt),
                                  TurnReference()))
            if edge.ending is not None and state.get('last_ending') != [edge.through, edge.ending]:
                state['last_ending'] = [edge.through, edge.ending]
                identity = prompt['anchor'] if prompt is not None else edge.through
                found.append((TurnEnded(turn=identity, ref=None, kind='prompt', state=edge.ending),
                              TurnReference()))
                if prompt is not None:
                    prompt['ended'] = True
            command = state.get('command')
            command_receipt = [edge.through, edge.command_ending]
            if (edge.command_ending is not None and state.get('last_command_ending') != command_receipt
                    and (command is None or not command['ended'])):
                state['last_command_ending'] = command_receipt
                identity = command['anchor'] if command is not None else edge.through
                found.append((TurnEnded(turn=identity, ref=None, kind='command', state=edge.command_ending),
                              TurnReference()))
                if command is not None:
                    command['ended'] = True
        if closing:
            _close(state, found)
        return found

    selected, generation, universe, agent = projection
    if selected.stale:
        if closing:
            _close(state, found)
        return found
    if edge is not None and state.get('covered') == selected.through:
        rows = ()
    else:
        rows = selected.rows
    through_command = state.get('covered') == selected.through and state.get('covered_command') is True
    state['covered'] = selected.through
    latest_name = {row.anchor: index for index, row in enumerate(rows) if row.names_command}

    def cursor(row):
        return _pack(CURSOR_PREFIX, {'u': universe, 'a': agent, 'g': generation, 'p': row.position,
                                    'r': row.nearest, 'h': False, 's': 'after', 'b': None})

    def reference(turn, row=None):
        return TurnReference(turn=turn['turn'], ref=cursor(row) if row is not None else turn.get('cursor'),
                             generation=generation)

    def finish(kind, turn, status, row=None):
        found.append((TurnEnded(turn=turn['anchor'], ref=row.ref if row is not None else turn['last'],
                                kind=kind, state=status), reference(turn, row)))
        turn['ended'] = True

    if end_only:
        tip = next((row for row in selected.rows if row.ref == selected.through), None)
        for kind, status, key in (('prompt', edge.ending, 'last_ending'),
                                  ('command', edge.command_ending, 'last_command_ending')):
            receipt = [edge.through, status]
            turn = state.get(kind)
            if status is None or state.get(key) == receipt or turn is not None and turn['ended']:
                continue
            state[key] = receipt
            if turn is not None and tip is not None and tip.anchor == turn['anchor']:
                turn.update(turn=turn['turn'] or tip.anchor, last=tip.ref, cursor=cursor(tip))
                finish(kind, turn, status, tip)
            else:
                identity = turn['anchor'] if turn is not None else edge.through
                found.append((TurnEnded(turn=identity, ref=None, kind=kind, state=status), TurnReference()))
                if turn is not None:
                    turn['ended'] = True
        return found

    attempts = edge.attempts if edge is not None else {}
    command_attempts = {}
    for row in rows:
        if row.names_command and row.anchor is not None and row.ref in attempts:
            command_attempts.setdefault(row.anchor, set()).add(attempts[row.ref])
    last = None
    for index, row in enumerate(rows):
        if row.label in ('prompt', 'command') and row.ref is not None and row.ref == row.anchor:
            kind = row.label
            turn = state.get(kind)
            if turn is None or turn['anchor'] != row.anchor:
                command = state.get('command')
                if command is not None and not command['ended']:
                    _unknown('command', command, found)
                if kind == 'prompt' and turn is not None and not turn['ended']:
                    finish(kind, turn, 'finished')
                turn = {'anchor': row.ref, 'turn': row.ref, 'last': row.ref, 'ended': False}
                state[kind] = turn
                attempt = attempts.get(row.ref)
                names = command_attempts.get(row.ref, ())
                if kind == 'command' and attempt is None and len(names) == 1:
                    # A caveat opens the grouped turn, but the naming row can witness its slash run.
                    attempt = next(iter(names))
                found.append((TurnStarted(turn=row.ref, ref=row.ref, kind=kind, source=_source(row),
                                           first_task=kind == 'prompt' and edge is not None and row.ref == edge.task,
                                           attempt=attempt), reference(turn, row)))
        prompt = state.get('prompt')
        command = state.get('command')
        is_command = row.anchor is not None and command is not None and row.anchor == command['anchor']
        turn = command if is_command else prompt
        if not is_command and row.anchor is not None and (turn is None or row.anchor != turn['anchor']):
            if row.ends_turn or row.label in ('mid_turn', 'response'):
                turn = {'anchor': row.anchor, 'turn': row.anchor, 'last': row.ref, 'ended': False}
                state['prompt'] = turn
        if turn is None or row.anchor is not None and row.anchor != turn['anchor']:
            if row.label == 'mid_turn' and row.ref is not None:
                found.append((TurnJoined(turn=row.ref, ref=row.ref, source=_source(row),
                                        attempt=attempts.get(row.ref)), TurnReference()))
            continue
        # A fallback opener may have named this anchor without proving a public ID.
        if turn['turn'] is None and row.anchor == turn['anchor']:
            turn['turn'] = row.anchor
        if row.ref is not None:
            turn.update(last=row.ref, cursor=cursor(row))
        if is_command:
            if row.ref == selected.through:
                through_command = True
            if not command['ended'] and row.label == 'command_output' and index > latest_name.get(row.anchor, -1):
                finish('command', command, 'finished', row)
            continue
        if row.ref == selected.through:
            last = row
        if row.label == 'mid_turn' and row.ref is not None:
            found.append((TurnJoined(turn=turn['anchor'], ref=row.ref, source=_source(row),
                                    attempt=attempts.get(row.ref)), reference(turn, row)))
        if closing and row.ends_turn and not turn['ended']:
            finish('prompt', turn, row.turn_end_state or 'finished', row)
    state['covered_command'] = through_command
    if edge is not None and edge.command_ending is not None:
        command = state.get('command')
        command_receipt = [edge.through, edge.command_ending]
        if state.get('last_command_ending') != command_receipt:
            state['last_command_ending'] = command_receipt
            if command is None:
                found.append((TurnEnded(turn=edge.through, ref=None, kind='command', state=edge.command_ending),
                              TurnReference()))
            elif not command['ended']:
                finish('command', command, edge.command_ending)
    if edge is not None and edge.starting:
        state['last_call'] = edge.through
    if edge is not None and edge.ending is not None and state.get('last_ending') != [edge.through, edge.ending]:
        state['last_ending'] = [edge.through, edge.ending]
        prompt = state.get('prompt')
        if prompt is not None and prompt['ended'] and not rows:
            return found
        if prompt is not None and (prompt['last'] == edge.through or through_command):
            finish('prompt', prompt, edge.ending, last)
        else:
            identity = prompt['anchor'] if prompt is not None else edge.through
            found.append((TurnEnded(turn=identity, ref=None, kind='prompt', state=edge.ending), TurnReference()))
            if prompt is not None:
                prompt['ended'] = True
    if closing:
        _close(state, found)
    return found


def _close(state, found):
    for kind in ('prompt', 'command'):
        turn = state.get(kind)
        if turn is not None and not turn['ended']:
            _unknown(kind, turn, found)


def _unknown(kind, turn, found):
    found.append((TurnEnded(turn=turn['anchor'], ref=None, kind=kind, state='unknown'), TurnReference()))
    turn['ended'] = True


def _source(row):
    return 'person' if row.typed else 'harness'
