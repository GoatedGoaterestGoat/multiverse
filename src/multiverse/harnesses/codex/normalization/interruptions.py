"""Recognize complete Codex tool-result notices, after removing any MCP header.

Structured tool outcomes (including wait timeouts), process output and turn
events are separate. In particular, never search stdout for these sentences.
"""
from dataclasses import dataclass
import json
import re

from multiverse import normalized_transcript as n


MCP_SUBAGENT_APPROVAL = (
    'This action requires human approval, which is unavailable in this subagent. '
    'The action was not executed. Report the proposed action and target account to the '
    'user-facing root agent so it can request approval and perform the action if permitted. '
    'Do not retry this action yourself.'
)

_FIXED = {
    'before_dispatch': 'aborted before dispatch',
    'user_declined': 'rejected by user',
    'command_declined': 'exec command rejected by user',
    'patch_declined': 'patch rejected by user',
    'configuration': 'rejected by configuration',
    'post_hook': 'PostToolUse hook blocked the tool result',
    'question_cancelled': 'request_user_input was cancelled before receiving a response',
    'permissions_cancelled': 'request_permissions was cancelled before receiving a response',
    'dynamic_cancelled': 'dynamic tool call was cancelled before receiving a response',
    'mcp_declined': 'user rejected MCP tool call',
    'mcp_user_cancelled': 'user cancelled MCP tool call',
    'mcp_before_approval': 'MCP tool call cancelled before approval',
    'mcp_noninteractive': 'MCP tool call cancelled: interactive approval is unavailable in exec mode',
    'mcp_disabled': 'MCP tool call blocked by app configuration',
    'mcp_subagent_approval': MCP_SUBAGENT_APPROVAL,
    'outside_project': 'writing outside of the project; rejected by user approval settings',
    'read_only': 'writing is blocked by read-only sandbox; rejected by user approval settings',
    'never': 'approval required by policy, but AskForApproval is set to Never',
    'sandbox_approval': 'approval required by policy, but AskForApproval::Granular.sandbox_approval is false',
    'rules_approval': 'approval required by policy rule, but AskForApproval::Granular.rules is false',
    'review_denied': 'automatic approval review denied the action',
    'review_cancelled': 'automatic approval review was cancelled',
    'review_incomplete': 'automatic approval review did not complete',
    'review_timeout': (
        'The automatic permission approval review did not finish before its deadline. '
        'Do not assume the action is unsafe based on the timeout alone. '
        'You may retry once, or ask the user for guidance or explicit approval.'
    ),
}
_BY_TEXT = {text: form for form, text in _FIXED.items()}
_PREFIXES = {
    'before_handler': 'aborted before handler start: ',
    'before_mcp': 'aborted before MCP handoff: ',
    'command_hook': 'Command blocked by PreToolUse hook: ',
}
_REVIEW_PREFIX = 'This action was rejected due to unacceptable risk.\nReason: '
_REVIEW_SUFFIX = (
    '\nThe agent must not attempt to achieve the same outcome via workaround, '
    'indirect execution, or policy circumvention. '
    'Proceed only with a materially safer alternative, '
    'or if the user explicitly approves the action after being informed of the risk. '
    'Otherwise, stop and request user input.'
)
_TOOL_HOOK = 'Tool call blocked by PreToolUse hook: '
_MCP_TIMEOUT = re.compile(
    r'tool call error: (?:tool call failed for `(?P<tool>[^`/\n]+/[^`\n]+)`\n\nCaused by:\n    )?'
    r'timed out awaiting tools/call after (?P<duration>[0-9]{1,20}(?:s|ms|µs|ns))'
)
_EXEC_PREFIX = 'exec_command failed: CreateProcess { message: '
_STDIN_PREFIX = 'write_stdin rejected: '


@dataclass(frozen=True)
class Notice:
    """A native sentence and its variable fields. Duration includes the unit."""
    form: str
    reason: str = ''
    tool: str = ''
    duration: str = ''
    wrapper: str = ''


def _exec_rejection(text):
    # Rust Debug quotes the rejection inside another quoted message. A launch
    # failure without Rejected(...) is an ordinary error. Leave truncated or
    # unfamiliar escapes intact for the caller's raw fallback.
    if not text.endswith(' }'):
        return None
    quoted = text[len(_EXEC_PREFIX):-2]
    if not quoted.startswith('"Rejected('):
        return None
    try:
        message = json.loads(quoted)
        if message.startswith('Rejected("') and message.endswith('")'):
            return json.loads(message[len('Rejected('):-1])
    except ValueError:
        return None
    return None


def parse(text: str) -> Notice | None:
    wrapper = ''
    if text.startswith(_EXEC_PREFIX):
        text = _exec_rejection(text)
        if text is None:
            return None
        wrapper = 'exec_command'
    elif text.startswith(_STDIN_PREFIX):
        text = text.removeprefix(_STDIN_PREFIX)
        wrapper = 'write_stdin'
    if text in _BY_TEXT:
        return Notice(_BY_TEXT[text], wrapper=wrapper)
    if text.startswith(_REVIEW_PREFIX) and text.endswith(_REVIEW_SUFFIX):
        return Notice('review_rationale', text[len(_REVIEW_PREFIX):-len(_REVIEW_SUFFIX)], wrapper=wrapper)
    if match := re.fullmatch(r'`(.+)` rejected: (.+)', text, re.DOTALL):
        return Notice('policy', match[2], tool=match[1], wrapper=wrapper)
    if wrapper:
        return Notice('rejection', text, wrapper=wrapper)
    for form, prefix in _PREFIXES.items():
        if text.startswith(prefix):
            return Notice(form, text.removeprefix(prefix))
    if text.startswith(_TOOL_HOOK):
        reason, separator, tool = text.removeprefix(_TOOL_HOOK).rpartition('. Tool: ')
        if separator and tool:
            return Notice('tool_hook', reason, tool)
    if match := re.fullmatch(r'aborted by user after ([0-9]{1,20}\.[0-9]s)', text):
        return Notice('aborted', duration=match[1])
    if match := re.fullmatch(r'Wall time: ([0-9]{1,20}\.[0-9]) seconds\naborted by user', text):
        return Notice('exec_aborted', duration=match[1] + 's')
    if match := _MCP_TIMEOUT.fullmatch(text):
        return Notice('mcp_timeout', tool=match['tool'] or '', duration=match['duration'])
    return None


def render(notice: Notice) -> str:
    form = notice.form
    if form in _FIXED:
        text = _FIXED[form]
    elif form in _PREFIXES:
        text = _PREFIXES[form] + notice.reason
    elif form == 'tool_hook':
        text = f'{_TOOL_HOOK}{notice.reason}. Tool: {notice.tool}'
    elif form == 'review_rationale':
        text = _REVIEW_PREFIX + notice.reason + _REVIEW_SUFFIX
    elif form == 'policy':
        text = f'`{notice.tool}` rejected: {notice.reason}'
    elif form == 'rejection':
        text = notice.reason
    elif form == 'aborted':
        text = f'aborted by user after {notice.duration}'
    elif form == 'exec_aborted':
        text = f'Wall time: {notice.duration.removesuffix("s")} seconds\naborted by user'
    elif form == 'mcp_timeout':
        text = 'tool call error: '
        if notice.tool:
            text += f'tool call failed for `{notice.tool}`\n\nCaused by:\n    '
        text += f'timed out awaiting tools/call after {notice.duration}'
    else:
        raise ValueError(f'Unknown Codex interruption form {form!r}')
    if notice.wrapper == 'exec_command':
        rejection = 'Rejected(' + json.dumps(text, ensure_ascii=False) + ')'
        return _EXEC_PREFIX + json.dumps(rejection, ensure_ascii=False) + ' }'
    if notice.wrapper == 'write_stdin':
        return _STDIN_PREFIX + text
    if notice.wrapper:
        raise ValueError(f'Unknown Codex rejection wrapper {notice.wrapper!r}')
    return text


def classify(notice):
    """Distinguish refusal, cancellation and timeout without treating an exit as a tool error."""
    form = notice.form
    if form in ('before_dispatch', 'before_handler', 'before_mcp', 'mcp_before_approval'):
        return n.Interruption(kind='cancelled', started=False, reason=notice.reason or None)
    if form in ('aborted', 'exec_aborted', 'mcp_user_cancelled'):
        return n.Interruption(kind='cancelled', by='user', started=True)
    if form in ('review_timeout', 'mcp_timeout'):
        limit = None
        if form == 'mcp_timeout':
            value, unit = re.fullmatch(r'(\d+)(s|ms|µs|ns)', notice.duration).groups()
            ns = int(value) * {'s': 10**9, 'ms': 10**6, 'µs': 1000, 'ns': 1}[unit]
            if ns % 10**6 == 0:
                limit = ns // 10**6
        return n.Interruption(kind='timed_out', by='harness', started=form == 'mcp_timeout', timeout_ms=limit)
    if form.endswith('_cancelled') or form == 'review_incomplete':
        return n.Interruption(kind='cancelled')
    if form.endswith('_hook'):
        return n.Interruption(kind='blocked', by='hook', reason=notice.reason or None, started=form == 'post_hook')
    if form.startswith('review_'):
        return n.Interruption(kind='blocked', by='safety', reason=notice.reason or None, started=False)
    if form.endswith('_declined') or form == 'rejection':
        return n.Interruption(kind='rejected', by='user', feedback=notice.reason or None, started=False)
    return n.Interruption(kind='blocked', by='rule', reason=notice.reason or None, started=False)


def sentence(result, tool, *, lost):
    """A saved native form carries only the template and variable fields."""
    interruption = result.interruption
    native = result.native
    header = None
    if native and native.harness == 'codex' and native.format == 'codex-interruption':
        fields = native.to_json()
        header = fields.pop('header', None)
        notice = Notice(**fields)
        text = render(notice)
    else:
        text = _sentence(interruption, tool)
        notice = parse(text)
    # Only the native notice carries structured fields. A plain "aborted"
    # or "timed out" supplies no attribution, timing or explanation.
    actual = classify(notice) if notice else n.Interruption(kind=interruption.kind)
    missing = [key for key in ('kind', 'by', 'started', 'reason', 'feedback', 'timeout_ms')
               if getattr(interruption, key) is not None and getattr(interruption, key) != getattr(actual, key)]
    if missing:
        lost.append(f'Codex could not preserve {tool} interruption fields ({", ".join(missing)})')
    if isinstance(header, dict):
        return [header, {'type': 'input_text', 'text': text}]
    return (header or '') + text


def _sentence(interruption, tool):
    if interruption.kind == 'cancelled':
        return 'aborted before dispatch' if interruption.started is False else 'aborted'
    if interruption.kind == 'timed_out':
        if tool == 'mcp_call' and interruption.timeout_ms is not None:
            return render(Notice('mcp_timeout', duration=f'{interruption.timeout_ms}ms'))
        return 'timed out'
    if interruption.by == 'hook' and interruption.reason:
        return render(Notice('tool_hook', tool=tool, reason=interruption.reason))
    if interruption.by == 'safety' and interruption.reason:
        return render(Notice('review_rationale', reason=interruption.reason))
    if interruption.reason or interruption.feedback:
        return render(Notice('policy', tool=tool, reason=interruption.feedback or interruption.reason))
    if interruption.kind == 'blocked':
        return render(Notice('configuration'))
    form = {'shell': 'command_declined', 'patch_files': 'patch_declined', 'mcp_call': 'mcp_declined'}
    return render(Notice(form.get(tool, 'user_declined')))
