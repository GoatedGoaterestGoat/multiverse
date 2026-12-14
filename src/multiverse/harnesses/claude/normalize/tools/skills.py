"""The texts Claude writes for `Skill` and `ToolSearch`, both ways.

Claude answers a `Skill` call with one line and gives the model the skill's text in hidden user rows after it, each
linked to the call by `sourceToolUseID`. `parse_companion` reads the text of those rows.
"""
from dataclasses import dataclass, replace

from ..... import normalized_transcript as nt
from .. import foreign, media
from ..results import Failure, Native, text_of
from ..wording import Wording, first
from .mcp import converted

# --- Skill ---

LAUNCHED = {
    'from_server': Wording('Launching skill from an MCP server: {name:line}'),
    'read_only': Wording('Loaded skill instructions (read-only): {name:line}. Nothing was executed; delegate execution to a '
                         'worker.'),
    'loaded': Wording('Launching skill: {name:line}'),
    'forked_in_background': Wording(
        '{?tools_used}{tools_used:line}\n{/tools_used}Skill "{name:line}" launched (forked execution, running in the '
        'background).\n\n{result}'),
    'forked': Wording('{?tools_used}{tools_used:line}\n{/tools_used}Skill "{name:line}" completed (forked execution).\n\n'
                      'Result:\n{result}'),
}


@dataclass(frozen=True)
class SkillLaunch:
    """What `Skill` answered: the skill's text follows, or a subagent ran it."""
    outcome: str  # 'loaded', 'forked'
    name: str
    form: str = 'loaded'  # a name of LAUNCHED
    allowed_tools: tuple | None = None
    agent_id: str | None = None
    background: bool | None = None
    result: str | None = None  # a forked skill's answer, or where it runs
    tools_used: str | None = None  # Claude's line about the tools a forked skill used
    # The hidden row after the result, which holds the skill
    body: tuple = ()  # the skill's text and pictures, as API blocks
    skill_dir: str | None = None  # None for a skill with no folder, such as one built into Claude Code
    args_follow: bool = False  # whether Claude put the call's arguments after the text
    again: str | None = None  # Claude's line for a skill it loaded before: 'text_before', 'text_cut'


def parse_skill(call_input, native):
    if native.is_error or native.text is None or (found := first(LAUNCHED, native.text)) is None:
        return None
    form, fields = found
    known = native.structured if isinstance(native.structured, dict) else {}
    forked = form.startswith('forked')
    tools = known.get('allowedTools')
    return SkillLaunch('forked' if forked else 'loaded', form=form, allowed_tools=None if tools is None else tuple(tools),
                       agent_id=known.get('agentId'), background=form == 'forked_in_background' if forked else None, **fields)


def render_skill(call_input, record):
    structured = {'success': True, 'commandName': record.name}
    if record.allowed_tools is not None:
        structured['allowedTools'] = list(record.allowed_tools)
    if record.outcome == 'loaded':
        structured.update({'from_server': {'fromMcpServer': True}, 'read_only': {'readOnly': True}}.get(record.form, {}))
        return Native(LAUNCHED[record.form].render(name=record.name), structured=structured)
    structured.update({'status': 'forked', 'agentId': record.agent_id or '', 'result': record.result or ''})
    if record.background:
        structured['background'] = True
    if record.tools_used is not None:
        structured['toolsUsedLine'] = record.tools_used
    text = LAUNCHED['forked_in_background' if record.background else 'forked'].render(
        name=record.name, result=record.result or '', tools_used=record.tools_used)
    return Native(text, structured=structured)


SKILL_TEXT = Wording('{?skill_dir}Base directory for this skill: {skill_dir:line}\n\n{/skill_dir}{text}'
                     '{?args}\n\nARGUMENTS: {args}{/args}')
LOADED_AGAIN = Wording(
    '(Re-invocation of /{name:line} — {?text_before}the skill instructions were previously loaded; the arguments or dynamic '
    'output below are new.{/text_before}{?text_cut}the previously loaded copy was truncated by compaction; the full '
    'instructions follow.{/text_cut})')


@dataclass(frozen=True)
class SkillText:
    """The skill text Claude gave the model after the call."""
    text: str
    skill_dir: str | None = None  # None for a skill with no folder, such as one built into Claude Code
    args: str | None = None  # the call's arguments, when the skill doesn't place them itself


def parse_companion(text, call_input):
    """A `SkillText`, or for the line Claude puts before a skill's second load the name of the skill, as a string.

    A skill's own text can hold a line that looks like the one for arguments, so only the call's own are taken off."""
    if (again := LOADED_AGAIN.parse(text)) is not None:
        return again['name']
    fields = SKILL_TEXT.parse(text)
    body, args = fields['text'], call_input.get('args') or None
    if fields['args'] is not None:
        body += f'\n\nARGUMENTS: {fields["args"]}'
    ending = f'\n\nARGUMENTS: {args}'
    placed = args is not None and body.endswith(ending)
    return SkillText(body[:-len(ending)] if placed else body, fields['skill_dir'], args if placed else None)


def render_companion(record):
    return SKILL_TEXT.render(skill_dir=record.skill_dir, text=record.text, args=record.args)


# --- ToolSearch ---

NOTHING_FOUND = Wording(
    'No matching deferred tools found{?pending}. Some MCP servers are still connecting: {pending:line}. Their tools will become '
    "available shortly — try searching again. If you're looking for a capability rather than a specific tool name, try "
    "keywords that might match the server's purpose (e.g., 'slack message', 'calendar event'). Once you find a matching tool, "
    'call it directly — do not stop after searching.{/pending}{?notes}{notes}{/notes}')


@dataclass(frozen=True)
class ToolsFound:
    tools: tuple = ()  # the tools' names
    total_deferred: int | None = None
    pending_servers: tuple = ()
    failed_servers: tuple = ()  # each as Claude has it: `name`, `error`, ...
    notes: str | None = None  # what Claude says about servers whose tools it could not search


def parse_found(call_input, native):
    if native.is_error:
        return None
    known = native.structured if isinstance(native.structured, dict) else {}
    beside = {'total_deferred': known.get('total_deferred_tools'),
              'failed_servers': tuple(known.get('failed_mcp_servers') or ())}
    if isinstance(native.content, list):
        names = tuple(block.get('tool_name') if isinstance(block, dict) and block.get('type') == 'tool_reference' else None
                      for block in native.content)
        return None if None in names or not names else ToolsFound(
            names, pending_servers=tuple(known.get('pending_mcp_servers') or ()), **beside)
    if (fields := NOTHING_FOUND.parse(native.content)) is None or not (fields['notes'] or '.').startswith(('.', ' ')):
        return None
    pending = tuple(fields['pending'].split(', ')) if fields['pending'] else ()
    if known.get('pending_mcp_servers') and not pending:
        return None  # the notice about them has other words
    return ToolsFound((), pending_servers=pending, notes=fields['notes'] or None, **beside)


def render_found(call_input, record):
    structured = {'matches': list(record.tools), 'query': call_input.get('query', ''),
                  'total_deferred_tools': record.total_deferred or 0}
    if record.pending_servers:
        structured['pending_mcp_servers'] = list(record.pending_servers)
    if record.failed_servers:
        structured['failed_mcp_servers'] = list(record.failed_servers)
    if record.tools:
        return Native([{'type': 'tool_reference', 'tool_name': name} for name in record.tools], structured=structured)
    return Native(NOTHING_FOUND.render(pending=', '.join(record.pending_servers) or None, notes=record.notes),
                  structured=structured)


RESULTS = {'Skill': (parse_skill, render_skill), 'ToolSearch': (parse_found, render_found)}


# --- The same as normalized calls and results ---

_HIDDEN = {'isMeta': True, 'sourceToolUseID': True, 'turnCompanion': True}


def _is_text(block):
    return isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str)


def join_rows(call_input, record, rows):
    """The launch with the skill that its hidden rows hold. A row in another form is the skill's text as it stands."""
    for row in rows:
        content = (row.get('message') or {}).get('content')
        blocks = [{'type': 'text', 'text': content}] if isinstance(content, str) else [
            dict(block) if isinstance(block, dict) else block for block in content or ()]
        texts = [block for block in blocks if _is_text(block)]
        if len(blocks) == 1 and texts and (again := LOADED_AGAIN.parse(texts[0]['text'])) is not None:
            record = replace(record, again='text_cut' if again['text_cut'] else 'text_before')
            continue
        if not blocks:
            continue
        skill_dir, follow = None, False
        if texts:
            if (first_text := SKILL_TEXT.parse(texts[0]['text']))['skill_dir'] is not None:
                skill_dir = first_text['skill_dir']
                texts[0]['text'] = texts[0]['text'].split('\n\n', 1)[1]
            ending = f'\n\nARGUMENTS: {call_input.get("args")}'
            if call_input.get('args') and texts[-1]['text'].endswith(ending):
                follow, texts[-1]['text'] = True, texts[-1]['text'][:-len(ending)]
        record = replace(record, body=tuple(blocks), skill_dir=skill_dir, args_follow=follow)
    return record


def split_rows(call_input, record):
    rows = []
    if record.again is not None:
        line = LOADED_AGAIN.render(name=record.name, **{'text_before': False, 'text_cut': False, record.again: True})
        rows.append(([{'type': 'text', 'text': line}], _HIDDEN))
    if record.body:
        blocks = [dict(block) if isinstance(block, dict) else block for block in record.body]
        texts = [block for block in blocks if _is_text(block)]
        if texts and record.args_follow:
            texts[-1]['text'] += f'\n\nARGUMENTS: {call_input.get("args")}'
        if texts and record.skill_dir is not None:
            texts[0]['text'] = f'Base directory for this skill: {record.skill_dir}\n\n{texts[0]["text"]}'
        rows.append((blocks, _HIDDEN))
    return tuple(rows)


def _skill_out(args, record, ctx):
    parts = media.to_parts(record.result or '') if record.outcome == 'forked' else media.to_parts(list(record.body))
    return nt.LoadSkillDetail(outcome=record.outcome, skill_dir=record.skill_dir, allowed_tools=record.allowed_tools,
                              reinvoked=True if record.again else None, agent_id=record.agent_id,
                              background=record.background), parts


def _skill_back(args, detail, parts, ctx):
    if detail.outcome == 'refused':
        return Failure(text_of(parts))
    beside = {'allowed_tools': detail.allowed_tools, 'agent_id': detail.agent_id, 'background': detail.background}
    if detail.outcome == 'forked':
        return SkillLaunch('forked', args.name, 'forked_in_background' if detail.background else 'forked',
                           result=text_of(parts) or '', **beside)
    body = media.to_content(parts, ctx)
    return SkillLaunch('loaded', args.name, body=({'type': 'text', 'text': body},) if isinstance(body, str) and body else tuple(body),
                       skill_dir=detail.skill_dir, again='text_before' if detail.reinvoked else None, **beside)


def _found_out(args, record, ctx):
    return nt.ToolSearchDetail(
        outcome='ok', tools=tuple(nt.ToolSearchMatch(name=name) for name in record.tools), total_deferred=record.total_deferred,
        pending_servers=record.pending_servers or None,
        failed_servers=tuple(server['name'] for server in record.failed_servers) or None), media.to_parts(record.notes or '')


def _found_back(args, detail, parts, ctx):
    if any(tool.definition is not None for tool in detail.tools):
        ctx.lost('tool_search', 'definition')
    names = tuple(tool.name if ctx.harness == 'claude' else converted(tool.name, ctx.harness) or foreign.tool_name(
        tool.name, ctx.harness) for tool in detail.tools)
    return ToolsFound(names, detail.total_deferred, detail.pending_servers or (),
                      tuple({'name': name} for name in detail.failed_servers or ()), text_of(parts))


def _search_call(args, ctx):
    return 'ToolSearch', {'query': args.query or '', **({} if args.limit is None else {'max_results': args.limit})}


ARGS = {'Skill': lambda given, ctx: nt.LoadSkillArgs(name=given['skill'], args=given.get('args')),
        'ToolSearch': lambda given, ctx: nt.ToolSearchArgs(query=given['query'], limit=given.get('max_results'))}
CALLS = {'load_skill': lambda args, ctx: ('Skill', {'skill': args.name, **({} if args.args is None else {'args': args.args})}),
         'tool_search': _search_call}
DETAILS = {'load_skill': (_skill_out, _skill_back), 'tool_search': (_found_out, _found_back)}
ROWS = {'Skill': (join_rows, split_rows)}
