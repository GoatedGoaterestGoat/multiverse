"""Claude's tool calls and results as normalized ones, and back: the one way in for the reader and the writer.

Each tool module says what only it knows, in tables that are put together here:

| Table | Key | Function |
| --- | --- | --- |
| `RESULTS` | a Claude tool | `parse(input, native)` -> the record of a result, and `render(input, record)` back |
| `ARGS` | a Claude tool | `(input, ctx)` -> the normalized arguments |
| `CALLS` | a normalized tool | `(args, ctx)` -> the Claude tool and its input, or None where Claude has no call for it |
| `DETAILS` | a normalized tool | `out(args, record, ctx)` -> the detail and the parts, and `back(args, detail, parts, ctx)` |
| `ROWS` | a Claude tool | `join(input, record, rows)` -> the record with what later rows add, and `split(input, record)` back |
| `SETTLE` | a Claude tool | `(input, record, ctx)` -> other arguments where the result shows it was another tool, or None |
| `UNKEPT` | a Claude tool | fields of `toolUseResult` that are dropped, as `file.base64`: a second copy of a file or an output. `*`: all that the content doesn't give back, with a line in `lost` |
| `UNSENT` | a Claude tool | input fields that Claude adds for its own hooks. They are dropped where the row has the model's own arguments, which Claude sends in their place |
| `WRITE` | a normalized tool | `(call, result, native, ctx)` -> the steps of a call from another harness that is no single call, None for a foreign pair, or `NotImplemented` for the usual way |
| `TRACK` | a normalized tool | `(call, result, ctx)`: what the call changes in the tables of `ctx`. It can run twice for one call |

Everything that is the same for all tools is done here: interruptions, failures, results nobody knows, calls with no result,
input that doesn't fit, foreign pairs, and what of Claude's own a normalized entry has no field for. That last part needs no
list. An entry is written back at once, and what comes out otherwise than Claude stored it goes into the entry's `native`.
"""
from dataclasses import fields, is_dataclass, replace
from functools import partial

from .... import normalized_transcript as nt
from . import foreign, media, results
from .context import CALL, RESULT, Step, keep, kept
from .names import MCP, MCP_AUTHENTICATE, canonical
from .results import Native, text_of
from .tools import (
    agents, clock, fan_out, files, mcp, memory_files, misc, planning, schedule, scripts, shell, skills, task_control, user, web,
    worktree)

MODULES = (agents, clock, fan_out, files, mcp, memory_files, misc, planning, schedule, scripts, shell, skills, task_control,
           user, web, worktree)

RESULTS = {  # a Claude tool -> how its results are read and written
    **agents.RESULTS, **mcp.RESULTS, **misc.RESULTS, **planning.RESULTS, **schedule.RESULTS, **skills.RESULTS, **user.RESULTS,
    MCP_AUTHENTICATE: (mcp.parse_said, mcp.render_said),
    'Bash': (shell.parse, shell.render),
    'PowerShell': (partial(shell.parse, tool='PowerShell'), partial(shell.render, tool='PowerShell')),
    'Grep': (shell.parse_listing, shell.render_listing), 'Glob': (shell.parse_listing, shell.render_listing),
    'GetTask': (task_control.parse_status, task_control.render_status),
    'TaskStop': (task_control.parse_stop, task_control.render_stop),
    'Read': (files.parse_read, files.render_read), 'Write': (files.parse_write, files.render_write),
    'Edit': (files.parse_edit, files.render_edit), 'NotebookEdit': (files.parse_notebook, files.render_notebook),
    'EnterWorktree': (worktree.parse_enter, worktree.render_enter),
    'ExitWorktree': (worktree.parse_exit, worktree.render_exit),
    'WebSearch': (web.parse_search, web.render_search), 'WebFetch': (web.parse_fetch, web.render_fetch),
}

def _together(table):
    return {name: entry for module in MODULES for name, entry in getattr(module, table, {}).items()}


ARGS, CALLS, DETAILS, ROWS, SETTLE, UNKEPT, UNSENT, WRITE, TRACK = map(
    _together, ('ARGS', 'CALLS', 'DETAILS', 'ROWS', 'SETTLE', 'UNKEPT', 'UNSENT', 'WRITE', 'TRACK'))

MISFIT = (AttributeError, IndexError, KeyError, TypeError, ValueError)  # what a value of another shape raises


def result_form(name):
    """`(parse, render)` for the results of `name`, as `parse(call_input, native)` and `render(call_input, record)`, or None
    when its results are only ever kept as they are."""
    known = canonical(name)
    parse, render = RESULTS.get(known, (None, None))
    if parse is None:
        return None
    if known == MCP:  # a server's result says nothing of its tool, and Claude's texts about it name both
        return partial(parse, name=name), partial(render, name=name)
    return parse, render


# --- Reading ---

def read_call(block, row, ctx):
    """A `tool_use` block as a normalized call. Input that the arguments can't hold, which a model can write, goes to the
    fallback as a tool nobody knows does."""
    name, quiet, wires = block['name'], _Quiet(ctx, block['id']), row.get('wireToolInputs')
    beside = block.get('caller'), wires.get(block['id']) if isinstance(wires, dict) else None
    given = block.get('input') or {}
    if isinstance(given, dict) and beside[1] is not None:  # without the model's own arguments Claude sends these as they are
        given = {key: value for key, value in given.items() if key not in UNSENT.get(canonical(name), ())}
    call = None
    try:
        if isinstance(given, dict) and (make := ARGS.get(canonical(name))) is not None:
            args = make(given, quiet, name) if name.startswith(MCP) else make(given, quiet)
            call = _call(args, name, given, *beside, quiet)
    except MISFIT:
        pass
    if call is None:
        call = _call(nt.OtherToolArgs(name=name, arguments=given), name, given, *beside, quiet)
    _track(call, None, ctx)
    return call


def _call(args, name, given, caller, wire, ctx):
    """The call with these arguments, and in its payload what they don't give back. It raises for arguments with a value the
    schema doesn't take. `wire` is the input as the model wrote it, which nearly always is the stored one again."""
    nt.to_data(args)
    made = CALLS[args.tool_name](args, ctx) if args.tool_name != 'other_tool' else (name, given)
    own = {} if caller is None else {'caller': caller}
    if made[0] != name:
        own['name'] = name
    if delta := _delta(made[1], given):
        own['input'] = delta
    if wire is not None:
        own['wire'] = _delta(given, wire)
    return _with_own(nt.ToolCall(call_id=ctx.call_id, arguments=args), keep(CALL, own))


def _with_own(body, payload):
    """A call or a result with Claude's payload. A tool that nobody knows has a place for it in its own arguments and detail,
    where the other harnesses look for theirs. The result of a call that was cut short has no detail."""
    name = 'arguments' if isinstance(body, nt.ToolCall) else 'detail'
    record = getattr(body, name)
    if body.tool == 'other_tool' and record is not None:
        return replace(body, **{name: replace(record, native=payload)})
    return replace(body, native=payload)


def _own(body):
    """The values of the payload that `_with_own` gave a call or a result."""
    record = body.arguments if isinstance(body, nt.ToolCall) else body.detail
    return kept(record.native if body.tool == 'other_tool' and record is not None else body.native)


def _delta(made, stored):
    """What turns `made` into `stored`, in the order of its fields too, or {}. The model is sent a call's arguments in the order
    they are stored."""
    changed = _changed(made, stored)
    order = _order(_restore(made, changed), stored)
    return {**changed, **({'order': order} if order else {})}


def _applied(made, delta):
    return _ordered(_restore(made, delta), delta.get('order', {}))


def _order(made, stored):
    """How the fields of equal values are ordered in `stored`, where `made` has them otherwise, or {}."""
    if isinstance(stored, dict) and isinstance(made, dict):
        inside = {key: order for key in stored if (order := _order(made[key], stored[key]))}
        keys = {} if list(made) == list(stored) else {'keys': list(stored)}
    elif isinstance(stored, (list, tuple)) and isinstance(made, (list, tuple)):
        inside = {str(at): order for at, value in enumerate(stored) if (order := _order(made[at], value))}
        keys = {}
    else:
        return {}
    return {**keys, **({'in': inside} if inside else {})}


def _ordered(made, order):
    """`made` in the order that `_order` found. A field the order doesn't know comes last."""
    inside = order.get('in', {})
    if isinstance(made, dict):
        keys = [key for key in order.get('keys', ()) if key in made]
        return {key: _ordered(made[key], inside.get(key, {})) for key in dict.fromkeys([*keys, *made])}
    return [_ordered(value, inside.get(str(at), {})) for at, value in enumerate(made)] if isinstance(made, list) else made


def read_result(call, native, rows, ctx):
    """`(call, result)` for a stored result and the rows that belong to it. The result is None when Claude lost it. The call is
    another one when only the result tells which tool it was."""
    (name, given), quiet = _claude_call(call, ctx), _Quiet(ctx, call.call_id)
    form = result_form(name) if call.tool != 'other_tool' else None
    record = results.read(native, name, given, form and form[0])
    if isinstance(record, results.NoResult):
        return call, None
    if rows and canonical(name) in ROWS and not isinstance(record, (results.Interruption, results.Failure, results.Raw)):
        record = ROWS[canonical(name)][0](given, record, rows)
    if (settle := SETTLE.get(canonical(name))) is not None and call.tool != 'other_tool' and (
            args := settle(given, record, quiet)) is not None:
        call = _call(args, name, given, *_beside(call, given), quiet)
    try:
        result = _normalized(call, record, quiet)
        result = _with_own(result, keep(RESULT, _left(call, result, record, native, ctx)))
        nt.to_data(result)
    except MISFIT:  # a record the schema can't hold is kept as a text, like one nobody knows
        if rows:
            ctx.lost(call.tool, 'a hidden row after its result')
        record = results.Raw(native.content)
        result = _normalized(call, record, quiet)
        result = _with_own(result, keep(RESULT, _left(call, result, record, native, ctx)))
    _track(call, result, ctx)
    return call, result


def _normalized(call, record, ctx):
    detail, parts, interruption = None, (), None
    if isinstance(record, results.Interruption):
        interruption = nt.Interruption(**{each.name: getattr(record, each.name) for each in fields(nt.Interruption)})
        if call.tool == 'pause':  # cutting a pause short is also one of its own outcomes
            detail = nt.PauseDetail(outcome='interrupted')
    elif isinstance(record, (results.Failure, results.Raw)):
        outcome = 'error' if isinstance(record, results.Failure) else 'raw'
        kind = nt.TOOL_SPECS[call.tool].detail_type
        detail = kind(**{'state' if call.tool == 'shell' else 'outcome': outcome})
        parts = media.to_parts(record.content)
        if call.tool == 'other_tool' and outcome == 'raw':
            detail = kind(outcome='ok')
    else:
        detail, parts = DETAILS[call.tool][0](call.arguments, record, ctx)
    return nt.ToolResult(call_id=call.call_id, tool=call.tool, detail=detail, content=parts, interruption=interruption)


def _left(call, result, record, native, ctx):
    """What the stored result has that the normalized one doesn't give back. The row's own fields are the reader's."""
    quiet, left = _Quiet(ctx, call.call_id), {}
    back = _record(call, result, quiet)
    if type(back) is not type(record):
        raise TypeError(f'a {type(record).__name__} of {call.tool} comes back as a {type(back).__name__}')
    other = {}
    for each in fields(record):
        stored, again = getattr(record, each.name), getattr(back, each.name)
        if each.name == 'content' and again and _blocks(stored) == _blocks(again):  # a text, as one or as a list: see `listed`
            continue
        # An object's order counts: some of Claude's texts are JSON
        if each.name != 'marks' and (stored != again or _order(again, stored)):
            other[each.name] = stored
    if other:
        left['fields'] = {name: _pack(value) for name, value in other.items()}
    made = _render(call, replace(back, **other), quiet)
    if made.content != native.content:
        if _blocks(made.content) != _blocks(native.content):
            raise ValueError(f'a {type(record).__name__} of {call.tool} comes back with another text')
        left['listed'] = isinstance(native.content, list)
    if made.is_error != native.is_error:
        left['is_error'] = native.is_error
    if native.structured is results.MISSING:
        left['bare'] = True
    elif made.structured != native.structured and native.structured in (native.content, _blocks(native.content)):
        left['record'] = {'as': 'content' if native.structured == native.content else 'blocks'}  # the content again
    else:
        unkept = () if _shared(call, result) else UNKEPT.get(canonical(_claude_call(call, quiet)[0]), ())
        if changed := _changed(made.structured, native.structured, unkept):
            if '*' in unkept:
                ctx.lost(call.tool, "what only Claude's screen showed")
            else:
                left['record'] = changed
    return left


def _blocks(content):
    return [{'type': 'text', 'text': content}] if isinstance(content, str) else content


def _changed(made, stored, unkept=()):
    """How `stored` differs from `made`, or {}. Objects are compared field by field, so that one odd field doesn't keep its
    neighbours, which can hold a whole file. The fields named in `unkept` are passed over."""
    if not isinstance(made, dict) or not isinstance(stored, dict):
        return {'whole': stored} if made != stored else {}
    changed = {'set': {}, 'in': {}, 'gone': [key for key in made if key not in stored and key not in unkept]}
    for key, value in stored.items():
        if key in unkept:
            continue
        if key in made and isinstance(made[key], dict) and isinstance(value, dict):
            inner = tuple(name[len(key) + 1:] for name in unkept if name.startswith(f'{key}.'))
            if inside := _changed(made[key], value, inner):
                changed['in'][key] = inside
        elif key not in made or made[key] != value:
            changed['set'][key] = value
    return {name: value for name, value in changed.items() if value}


def _restore(made, changed):
    """`made` with what `_changed` found put back."""
    if 'whole' in changed or not isinstance(made, dict):
        return changed.get('whole', made)
    again = {key: value for key, value in made.items() if key not in changed.get('gone', ())}
    again.update(changed.get('set', {}))
    again.update({key: _restore(again.get(key), inside) for key, inside in changed.get('in', {}).items()})
    return again


# --- Writing ---

def write(call, result, ctx):
    """The steps that stand for a call and its result in a Claude session. `result` is None for a call that has none.

    Claude's text can need a value that another harness doesn't state. Such a call becomes a foreign pair: no call may stop a
    conversion, and none may say what nobody knows."""
    if call.tool == 'mcp_call' and result is not None:
        result = mcp.readable(result, ctx)
    held = _Held(ctx, call.call_id)
    try:
        steps = _steps(call, result, held)
        if any(step.result is not None and not isinstance(step.result.content, (str, list)) for step in steps):
            raise ValueError(f'{call.tool} has no text of its own for this result')
        _track(call, result, ctx)
    except MISFIT:
        held = _Held(ctx, call.call_id)
        held.lost(call.tool, "Claude's own form")
        shared = result is not None and _shared(call, result)
        native = _render(call, _record(call, result, held), held, call.tool, {}) if shared else None
        steps = [foreign.pair(call, result, native, held)]
    held.tell()
    return steps


def _steps(call, result, ctx):
    native, rows, steps = None, (), NotImplemented
    if ctx.harness != 'claude':
        if result is not None and _shared(call, result):
            native = _render(call, _record(call, result, ctx), ctx)
        if call.tool in WRITE:
            steps = WRITE[call.tool](call, result, native, ctx)
    if steps is NotImplemented:
        steps = None
        if (made := _claude_call(call, ctx)) is not None:
            if result is not None and native is None:
                native, rows = _restored(call, result, ctx)
            steps = [Step(*made, native, *_beside(call, made[1]), rows=rows)]
    return [foreign.pair(call, result, native, ctx)] if steps is None else steps


def _claude_call(call, ctx):
    """`(name, input)` of the Claude call for a normalized one, or None when Claude has none for it."""
    args, own = call.arguments, _own(call)
    if call.tool == 'other_tool':
        return (args.name, foreign.tool_input(args.arguments)) if ctx.harness == 'claude' else None
    made = CALLS[call.tool](args, _Quiet(ctx, call.call_id) if ctx.harness == 'claude' else ctx) if call.tool in CALLS else None
    return made and (own.get('name', made[0]), _applied(made[1], own.get('input', {})))


def _beside(call, given):
    """Claude's `caller` and the input as the model wrote it, for a call with the input `given`."""
    own = _own(call)
    return own.get('caller'), _applied(given, own['wire']) if 'wire' in own else None


def _restored(call, result, ctx):
    """Claude's result for a normalized one, with what `_left` found put back, and the hidden rows after it."""
    left = _own(result)
    record = _record(call, result, _Quiet(ctx, call.call_id) if left else ctx)
    try:
        record = replace(record, **{name: _unpack(value) for name, value in left.get('fields', {}).items()})
        made = _render(call, record, ctx)
    except MISFIT:  # a payload of an mv2 whose records had other fields
        left, record = {}, _record(call, result, ctx)
        made = _render(call, record, ctx)
    if 'listed' in left:
        made = replace(made, content=_blocks(made.content) if left['listed'] else made.text or made.content)
    if 'is_error' in left:
        made = replace(made, is_error=left['is_error'])
    if left.get('bare'):
        made = replace(made, structured=results.MISSING)
    elif (changed := left.get('record')) is not None:
        made = replace(made, structured=_restore(made.structured, changed) if 'as' not in changed else made.content
                       if changed['as'] == 'content' else _blocks(made.content))
    name, given = _claude_call(call, _Quiet(ctx, call.call_id))
    split = ROWS.get(canonical(name), (None, None))[1]
    return made, split(given, record) if split is not None and not _shared(call, result) else ()


def _shared(call, result):
    """Whether the result is one that every tool words alike: an interruption, a failure, or one nobody knows. A command with
    an exit code ran, however its harness calls that."""
    if result.detail is None or result.interruption is not None:
        return True
    return _outcome(result) in ('error', 'raw') and getattr(result.detail, 'exit_code', None) is None


def _outcome(result):
    return getattr(result.detail, 'outcome', None) or getattr(result.detail, 'state', None)


def _record(call, result, ctx):
    """The record of a normalized result, as the tool's renderer takes it."""
    if result.interruption is not None:
        if result.content:  # Claude's text for a call that was cut short has no place for what it had given so far
            ctx.lost(call.tool, 'the output before the interruption')
        return results.Interruption(**{each.name: getattr(result.interruption, each.name) for each in fields(nt.Interruption)})
    if call.tool == 'other_tool' or _shared(call, result):
        kind = results.Failure if _outcome(result) == 'error' else results.Raw
        return kind(media.to_content(result.content, ctx))
    return DETAILS[call.tool][1](call.arguments, result.detail, result.content, ctx)


def _render(call, record, ctx, name=None, given=None):
    """The result for a record, of the Claude call that the normalized one is, or of the one named."""
    if name is None:
        name, given = _claude_call(call, _Quiet(ctx, call.call_id)) or (call.tool, {})
    form = result_form(name)
    if isinstance(record, results.Interruption):
        if record.kind != 'timed_out':
            for field in results.unsaid(record, name):
                ctx.lost(call.tool, field)
            return results.render_interruption(record, name)
        if canonical(name) not in (MCP, 'WebFetch') or not record.timeout_ms:  # only these two have a text of Claude's
            seconds = '' if record.timeout_ms is None else f' after {record.timeout_ms / 1000:g}s'
            return results.render_failure(results.Failure(f'Timed out{seconds}'))
    if isinstance(record, results.Failure):
        return results.render_failure(record)
    if isinstance(record, results.Raw):
        return Native(record.content, structured=text_of(media.to_parts(record.content)) or '')
    return form[1](given, record)


def _track(call, result, ctx):
    if (track := TRACK.get(call.tool)) is not None:
        track(call, result, ctx)


class _Quiet:
    """`ctx` for a look in which nothing is lost: a value is only compared, or comes back from Claude's own payload. It also
    names the call at hand, for a schedule that has no other name."""
    def __init__(self, ctx, call_id=None):
        self._ctx, self.call_id = ctx, call_id

    def __getattr__(self, name):
        return getattr(self._ctx, name)

    def lost(self, *_):
        pass


class _Held(_Quiet):
    """`ctx` that keeps what is lost to itself until it is certain how the call is written."""
    def __init__(self, ctx, call_id):
        super().__init__(ctx, call_id)
        self._told = []

    def lost(self, *what):
        self._told.append(what)

    def tell(self):
        for what in self._told:
            self._ctx.lost(*what)


# --- Claude's payload ---

_KINDS = {f'{module.__name__.rpartition(".")[2]}.{kind.__name__}': kind for module in (results, *MODULES)
          for kind in vars(module).values() if is_dataclass(kind) and kind.__module__ == module.__name__}
_NAMES = {kind: name for name, kind in _KINDS.items()}


def _pack(value):
    """A record's value as JSON that keeps tuples and records apart from lists and objects."""
    if isinstance(value, tuple):
        return {'tuple': [_pack(each) for each in value]}
    if type(value) in _NAMES:
        return {'record': _NAMES[type(value)], 'fields': {each.name: _pack(getattr(value, each.name)) for each in fields(value)}}
    return {'json': value}


def _unpack(value):
    if 'tuple' in value:
        return tuple(_unpack(each) for each in value['tuple'])
    if 'record' in value:
        return _KINDS[value['record']](**{name: _unpack(each) for name, each in value['fields'].items()})
    return value['json']
