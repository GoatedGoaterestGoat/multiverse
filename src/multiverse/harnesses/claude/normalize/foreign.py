"""Tool calls that Claude has no tool for, written as a call and a result under another name.

Claude Code never checks a stored call's name against the session's tools, and the API takes any name of 1 to 64 letters,
digits, `_` and `-`. The model does read it, though: a foreign `wait` would look like a call of Claude's own `wait`.
"""
from collections.abc import Mapping
from dataclasses import fields, is_dataclass

from .... import normalized_transcript as nt
from . import media
from .context import Step
from .names import ALIASES, FALLBACK, MCP, NORMALIZED
from .results import Native, text_of
from .rows import call_id
from .wording import to_json

# Every name Claude Code gives a tool, old names included, without regard to case: a model hardly tells `bash` from `Bash`.
CLAUDE_NAMES = frozenset(name.casefold() for name in (*NORMALIZED, *FALLBACK, *ALIASES))


def is_claudes(name):
    """Whether `name` would pass for a tool of Claude's: one of its own, or one of an MCP server."""
    return name.casefold() in CLAUDE_NAMES or name.startswith(MCP)


def tool_name(name, harness, namespace=None):
    """The name a tool of `harness` is written under: its own, behind its namespace when it has one, with each character
    the API doesn't take as `_`, and behind the harness's name when it would pass for a tool of Claude's.

    The same tool always gets the same name, so a later call still looks like the earlier ones."""
    own = f'{namespace}_{name}' if namespace else name
    made = call_id(own)
    return call_id(f'{harness}_{own}') if is_claudes(made) else made


def tool_input(arguments):
    """The arguments of a foreign call as the object the API wants. A tool that takes plain text has it as `input`."""
    if arguments is None:
        return {}
    return arguments if isinstance(arguments, dict) else {'input': arguments}


def pair(call, result, native, ctx):
    """A call as one step under a foreign name, with every argument and the readable result. `native` is the result when it is
    one that every tool words alike, such as an interruption."""
    if call.tool == 'other_tool':
        name, given = tool_name(call.arguments.name, ctx.harness, call.arguments.namespace), tool_input(call.arguments.arguments)
    else:
        name, given = tool_name(call.tool, ctx.harness), _facts(call.tool, call.arguments, ctx)
    if result is not None and native is None:
        native = (_script if call.tool == 'run_script' else _answer)(call, result, ctx)
    return Step(name, given, native)


PLAIN = ('ok', 'completed', 'finished', 'accepted', 'defined', 'deleted')  # outcomes that say nothing beside an answer


def _answer(call, result, ctx):
    """The result's content, and after it what only its detail says, as one line of JSON. A result with neither is its outcome."""
    facts = {} if call.tool == 'other_tool' else _facts(call.tool, result.detail, ctx)
    if facts.get('outcome') in PLAIN and (len(facts) > 1 or result.content):
        del facts['outcome']
    told = facts['outcome'] if [*facts] == ['outcome'] else to_json(facts) if facts else None
    parts = (*result.content, nt.TextPart(text=told)) if told else result.content
    return Native(media.to_content(parts, ctx), structured=text_of(parts) or '')


def _script(call, result, ctx):
    """A script's result as Codex gave it to its model: its state, with the ID that a later wait names, and what it printed. The
    model never saw the results of the actions inside it, so they are left out."""
    detail = result.detail
    if detail.actions:
        ctx.lost('run_script', 'actions')
    state = 'running' if detail.outcome == 'running' and detail.cell_id is None else (
        f'running with cell ID {detail.cell_id}' if detail.outcome == 'running' else detail.outcome)
    took = '' if detail.wall_time_ms is None else f'\nWall time {detail.wall_time_ms / 1000:.1f} seconds'
    parts = (nt.TextPart(text=f'Script {state}{took}\nOutput:'), *result.content)
    if all(part.kind == 'text' for part in parts):
        parts = (nt.TextPart(text=text_of(parts)),)
    return Native(media.to_content(parts, ctx), structured=text_of(parts))


def _facts(tool, record, ctx):
    """The fields of arguments or of a detail that are set, as JSON, at every depth. What only the other harness can read is left
    out, and so are a picture's or a file's bytes: the model would get them as a long text."""
    facts = {}
    for each in fields(record):
        value = getattr(record, each.name)
        if each.name == 'native' or (value is False and each.default is False):  # `native` holds nothing another harness needs
            continue
        if isinstance(value, nt.OpaquePayload):
            ctx.lost(tool, each.name)
        elif isinstance(value, bytes):
            facts['left_out'] = f'{len(value):,} bytes'
            ctx.lost(tool, f'{record.kind} data')
        elif (fact := _fact(tool, value, ctx)) not in (None, [], {}):
            facts[each.name] = fact
    kind = getattr(record, 'kind', None) or getattr(record, 'op', None)
    return {'kind': kind, **facts} if kind and 'kind' not in facts else facts


def _fact(tool, value, ctx):
    if is_dataclass(value):
        return _facts(tool, value, ctx)
    if isinstance(value, tuple):
        sealed = [each for each in value if isinstance(each, nt.OpaquePayload)]
        if sealed:
            ctx.lost(tool, 'content that only its own harness can read')
        return [_fact(tool, each, ctx) for each in value if not isinstance(each, nt.OpaquePayload)]
    return dict(value) if isinstance(value, Mapping) else value
