"""Keep only structural join keys between batches. Reopen bodies for affected pairs."""

from collections import defaultdict
from dataclasses import replace

from multiverse import normalized_transcript as n

from . import cells, interruptions, shell, tool_reader
from .calls import CallIndex, OUTPUTS, OUTPUT_TYPES
from ..transcripts import mapping, string


def _key(row, mode):
    """Enough to track a cell across yields. Never put JS, arguments or media in state."""
    payload = mapping(row.get('payload'))
    kind = string(payload.get('type'))
    if row.get('type') == 'event_msg':
        item = cells._action(payload, mode)
        if item and string(item.get('id')):
            return {'item': {k: string(item.get(k)) for k in ('id', 'type', 'kind', 'delivery')}}
    if row.get('type') != 'response_item':
        return None
    if kind == 'custom_tool_call' and payload.get('name') == 'exec' and payload.get('namespace') in (None, 'functions'):
        return {'name': 'exec'}
    if args := cells.parse_wait(payload):
        return {'wait': args['cell_id']}
    if cells.is_notification(payload):
        return {'name': 'exec'}
    if kind in OUTPUTS:
        parsed = cells.parse_output(payload.get('output'))
        if parsed:
            return {'outcome': parsed['outcome'], 'cell_id': parsed.get('cell_id')}
    return None


def _skeleton(fact, key):
    outer, _, kind = fact.kind.partition('/')
    if outer == 'response_item' and (kind in OUTPUT_TYPES or kind in OUTPUTS):
        payload = dict(type=kind, call_id=fact.call_id, id=fact.ref)
        if 'wait' in key:
            payload = cells.wait_call(fact.call_id, key['wait'])
        elif 'outcome' in key:
            payload = cells.cell_output(fact.call_id, wait=kind == 'function_call_output', **key)
        elif key.get('name'):
            payload['name'] = key['name']
    elif outer == 'event_msg' and key.get('item'):
        item = dict(key['item'])
        if item['type'] == 'image_generation_end':
            item.update(type='Extension', kind='image_gen.generation')
        payload = dict(type='item_completed', turn_id=fact.native_turn, item=item)
    elif outer == 'event_msg' and kind in ('task_started', 'turn_started', 'task_complete', 'turn_complete', 'turn_aborted'):
        payload = dict(type=kind, turn_id=fact.native_turn)
    else:
        return {}
    return dict(type=outer, payload=payload)


def _written_result(binding, output, ctx):
    """The original call lives in the store. Recover its ID without re-reading generated arguments."""
    call_id, tool = binding['call_id'], binding['tool']
    body = output.get('output', output.get('tools'))
    if isinstance(body, str) and (notice := interruptions.parse(body)):
        return n.ToolResult(call_id=call_id, tool=tool, interruption=interruptions.classify(notice))
    if tool == 'shell':
        return shell._read_shell_result(call_id, output, ctx=ctx)
    # Some results require the original arguments for a typed parse. Keep
    # the exact answer as raw content instead of guessing those arguments.
    detail = n.tool_spec(tool).detail_type(outcome='raw')
    return n.ToolResult(call_id=call_id, content=tool_reader._content(body, ctx), detail=detail)


def project(window, previous, bodies, load, contexts, handlers):
    """Resolve joins in file order, decoding only new or newly completed actions."""
    mode = window.state['header'].get('history_mode') or 'legacy'
    keys = {}
    history = [{}] * window.stop
    for i in window.view.history:
        if i < window.written:
            # An open generated turn can finish after the writer's last
            # row. Its lifecycle facts suffice to close any new scripts.
            fact = window.view.rows[i]
            if fact.kind.startswith('event_msg/'):
                history[i] = _skeleton(fact, {})
            continue
        rid = window.ids[i]
        key = (_key(bodies[i], mode) if i in window.new or window.matched and i < window.first
               else previous.get('joins', {}).get(rid))
        if key:
            keys[rid] = key
        history[i] = _skeleton(window.view.rows[i], key or {})
    window.state['joins'] = previous.get('joins', {}) | keys
    index = CallIndex.build(history)
    groups, versions = defaultdict(list), {}
    for action in cells.project_actions(history, history_mode='paginated', versions=versions):
        owner = action.exec_index if action.exec_index is not None else action.direct_index
        groups[owner if owner is not None else action.index].append(action)

    # Resolve each join at the rows where its value can change. A single
    # native append may contain both sides of a future cut or explicit tip.
    closures, active, waiters = {}, None, []
    for i in window.view.history:
        item = history[i].get('payload', {})
        if item.get('type') in ('task_started', 'turn_started') or (
                item.get('type') in ('task_complete', 'turn_complete', 'turn_aborted')
                and item.get('turn_id') == active):
            closures.update(dict.fromkeys(waiters, i))
            waiters.clear()
            active = item.get('turn_id')
        if item.get('type') == 'custom_tool_call' and item.get('name') == 'exec':
            waiters.append(i)

    plans, needed = [], set()
    for owner in sorted(index.outputs.keys() | groups.keys()):
        positions = index.outputs.get(owner, [])
        actions = groups[owner]
        members = {owner, *positions, *(j for a in actions for j in versions[a.index])}
        call = history[owner]['payload']
        script = call.get('type') == 'custom_tool_call' and call.get('name') == 'exec'
        if script:
            # While running there is no script entry yet. If interrupted
            # without a result, preserve the unanswered call and actions.
            complete = next((p for p in positions if not cells.is_notification(history[p]['payload'])),
                            closures.get(owner))
            if complete is None:
                continue
        else:
            complete = owner
        changes = sorted({i for i in members | {complete} if i >= complete and i in window.new})
        if changes:
            needed.update(members)
            plans.append((owner, positions, actions, changes, script, complete))
    load(needed)

    tools, revisions = {}, defaultdict(list)
    for owner, positions, actions, changes, script, complete in plans:
        prior = {}
        # Compare even the first change with the previous slice. A late
        # display or output must revise only entries it actually changes.
        if complete < window.first:
            changes.insert(0, window.first - 1)
        for cause in changes:
            displays = []
            for action in actions:
                latest = max((j for j in versions[action.index] if j <= cause), default=None)
                if latest is not None:
                    item = cells._action(mapping(bodies[latest].get('payload')), mode)
                    if item:
                        displays.append(replace(action, item=item))
            selection = CallIndex()
            if owner in index.outputs:
                selection.outputs[owner] = [p for p in positions if p <= cause]
            active = contexts
            if cause < window.first:
                active = {i: replace(contexts[i], lost=[]) for i in (owner, *(a.index for a in displays))}
            rendered = tool_reader.project(bodies, active, handlers, displays=displays, index=selection)
            for i, items in rendered.items():
                # A result in another row answers the call only on branches
                # that retain that result. Same-row pairs are inseparable.
                if i == owner and selection.outputs.get(owner) and isinstance(items[0], n.ToolCall):
                    items[0] = replace(items[0], unanswered=True)
                if cause < window.first:
                    continue
                if i == cause:
                    tools[i] = items
                elif i in prior and prior[i] == items:
                    continue
                elif script and cause > complete and i != complete:
                    continue
                else:
                    revisions[i].append((cause, items))
            prior = rendered

    written = set(window.ids[:window.written])
    window.state['pending'] = previous.get('pending', {})
    pending = {key: binding for key, binding in window.state['pending'].items() if binding['row'] in written}
    unpaired = CallIndex()
    owners = {i: window.ids[owner] for i, owner in index.owners.items()}
    for i in index.unpaired:
        if i in window.new:
            key = window.view.rows[i].call_id
            if key in pending:
                output = bodies[i]['payload']
                tools[i] = [_written_result(pending[key], output, contexts[i])]
                owners[i] = pending[key]['row']
            else:
                unpaired.unpaired.append(i)
    if unpaired.unpaired:
        tools.update(tool_reader.project(bodies, contexts, handlers, displays=(), index=unpaired))
    return tools, revisions, owners
