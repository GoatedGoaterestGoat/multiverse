"""Recognize and render Codex contextual fragments inside response_item/message."""
import json
import re
import xml.etree.ElementTree as ET

from ..transcripts import row_value
from .messages import annotated_parts, fragment

_SHELL_START = '<user_shell_command>\n<command>\n'
_SHELL_END = '\n</result>\n</user_shell_command>'
_SHELL_DIVIDER = re.compile(
    r'\n</command>\n<result>\n(?:Exit code: (-?[0-9]{1,10})\n)?'
    r'(?:Duration: ([0-9]{1,20}\.[0-9]{4}) seconds\n)?Output:\n')
_GOAL_OPEN = '<codex_internal_context source="user_goal">\n'
_GOAL_CLOSE = '\n</codex_internal_context>'
_GOAL_OBJECTIVE = 'User set the goal: '
_GOAL_STATUS = 'User set goal status: '
_GOAL_OMITTED = '[objective omitted; exceeds the evidence limit].'
SUMMARY_PREFIX = (
    'Another language model started to solve this problem and produced a summary of its thinking process. '
    'You also have access to the state of the tools that were used by that language model. '
    'Use this to build on the work that has already been done and avoid duplicating work. '
    'Here is the summary produced by the other language model, use the information in this summary '
    'to assist with your own analysis:\n'
)


def _user_fragment(payload, *kinds):
    """Read a single contextual input. A person can paste identical wrappers."""
    if (payload.get('type') != 'message' or payload.get('role') != 'user'
            or len(payload['content']) != 1):
        return None
    part, kind, source = next(annotated_parts(payload))
    if source.get('type') == 'user' or kind not in kinds or part.get('type') != 'input_text':
        return None
    return part.get('text')


def user_shell(command, output, *, exit_code=None, duration_seconds=None, item_id=None, turn_id=None):
    """Render the stored shell fragment, omitting measurements absent from the source."""
    text = _SHELL_START + command + '\n</command>\n<result>\n'
    if exit_code is not None:
        text += f'Exit code: {exit_code}\n'
    if duration_seconds is not None:
        text += f'Duration: {duration_seconds:.4f} seconds\n'
    return fragment('shell.user_command', text + 'Output:\n' + output + _SHELL_END,
                    item_id=item_id, turn_id=turn_id)


def read_user_shell(payload):
    """Return native (command, output, exit code, seconds), preserving trailing newlines."""
    text = _user_fragment(payload, 'shell.user_command', 'unknown')
    if not isinstance(text, str) or not text.startswith(_SHELL_START) or not text.endswith(_SHELL_END):
        return None
    # Native text is unescaped. If a command or its output repeats the whole
    # divider, preserve the original fragment rather than guess its boundaries.
    matches = _SHELL_DIVIDER.finditer(text)
    divider = next(matches, None)
    if divider is None or next(matches, None) is not None:
        return None
    command = text[len(_SHELL_START):divider.start()]
    output = text[divider.end():-len(_SHELL_END)]
    code = int(divider[1]) if divider[1] is not None else None
    duration = float(divider[2]) if divider[2] is not None else None
    return command, output, code, duration


def turn_aborted(*, developer):
    """The V2/V3 and automatic-budget forms use the neutral developer marker."""
    reason = ('The previous turn was interrupted on purpose.' if developer
              else 'The user interrupted the previous turn on purpose.')
    text = (f'<turn_aborted>\n{reason} Any running unified exec processes may still be running in the '
            'background. If any tools/commands were aborted, they may have partially executed.\n</turn_aborted>')
    return fragment('generic.turn_aborted', text, role='developer' if developer else 'user')


def is_turn_aborted(payload):
    """Identify the synthetic marker separately from the lifecycle event that ends a turn."""
    if (payload.get('type') != 'message' or payload.get('role') not in ('user', 'developer')
            or len(payload['content']) != 1):
        return False
    part, kind, source = next(annotated_parts(payload))
    if source.get('type') == 'user' or part.get('type') != 'input_text':
        return False
    if kind == 'generic.turn_aborted':
        return True
    text = part.get('text')
    return (kind == 'unknown' and isinstance(text, str)
            and text.startswith('<turn_aborted>') and text.endswith('</turn_aborted>'))


def goal_update(*, objective=None, status=None, clear=False, omitted_objective=False, item_id=None, turn_id=None):
    """Render the record of a user goal operation without changing any goal store."""
    kind = 'user.goal'
    lines = []
    if clear:
        lines.append('User cleared the goal.')
    if omitted_objective:
        if objective is not None or clear:
            raise ValueError('Cannot combine omitted_objective with an explicit objective or clear')
        kind = 'user.goal.omitted'
        lines.append(_GOAL_OBJECTIVE + _GOAL_OMITTED)
    elif objective is not None:
        encoded = json.dumps(objective, ensure_ascii=False)
        if len(encoded.encode('utf-8')) > 700:
            kind = 'user.goal.omitted'
            encoded = _GOAL_OMITTED
        lines.append(_GOAL_OBJECTIVE + encoded)
    if status is not None:
        lines.append(_GOAL_STATUS + json.dumps(status) + '.')
    if not lines or (clear and len(lines) != 1):
        raise ValueError('Expected a Codex goal update or a clear operation')
    return fragment(kind, _GOAL_OPEN + '\n'.join(lines) + _GOAL_CLOSE, item_id=item_id, turn_id=turn_id)


def read_goal_update(payload):
    """Return native (objective, status, cleared) only for host-annotated goal changes."""
    text = _user_fragment(payload, 'user.goal', 'user.goal.omitted')
    if not isinstance(text, str) or not text.startswith(_GOAL_OPEN) or not text.endswith(_GOAL_CLOSE):
        return None
    body = text[len(_GOAL_OPEN):-len(_GOAL_CLOSE)]
    if body == 'User cleared the goal.':
        return None, None, True
    lines = body.split('\n')
    objective = status = None
    if lines[0].startswith(_GOAL_OBJECTIVE):
        encoded = lines.pop(0)[len(_GOAL_OBJECTIVE):]
        if encoded != _GOAL_OMITTED:
            objective = row_value(encoded)
            if not isinstance(objective, str):
                return None
    if lines and lines[0].startswith(_GOAL_STATUS) and lines[0].endswith('.'):
        status = row_value(lines.pop(0)[len(_GOAL_STATUS):-1])
        if not isinstance(status, str):
            return None
    return None if lines else (objective, status, False)


def subagent_notification(agent_reference, status, *, item_id=None, turn_id=None):
    """Render a V1 subagent_notification fragment."""
    body = json.dumps({'agent_path': agent_reference, 'status': status}, ensure_ascii=False, separators=(',', ':'))
    return fragment('multi_agent.subagent_notification',
                    f'<subagent_notification>\n{body}\n</subagent_notification>',
                    item_id=item_id, turn_id=turn_id)


def read_subagent_notification(payload):
    """Recover the V1 agent reference and structured status from a complete wrapper."""
    text = _user_fragment(payload, 'multi_agent.subagent_notification', 'unknown')
    start, end = '<subagent_notification>', '</subagent_notification>'
    if not isinstance(text, str) or not text.startswith(start) or not text.endswith(end):
        return None
    body = row_value(text[len(start):-len(end)])
    if not isinstance(body, dict) or 'status' not in body:
        return None
    agent = body.get('agent_path', body.get('agent_id'))
    if isinstance(agent, str):
        return agent, body['status']
    return None


def summary_fragment(summary):
    """The local compaction's message and last replacement item use the same prefixed text."""
    return fragment('compaction.summary', SUMMARY_PREFIX + summary)


def split_ide_context(text):
    """Keep the original prefix so recombining it with the request is lossless."""
    if text.startswith('# Context from my IDE setup:\n'):
        context, marker, request = text.rpartition('\n## My request for Codex:\n')
        if marker:
            return context + marker, request
    return '', text


def internal_context(source, body):
    """Render core's extension-owned, user-role context."""
    if not re.fullmatch('[a-z][a-z0-9_]*', source):
        raise ValueError('Invalid Codex internal context source')
    text = f'<codex_internal_context source="{source}">\n{body}\n</codex_internal_context>'
    return fragment(source + '.internal_context', text)


def read_review(payload):
    """Recover the reviewer findings only from the harness's complete exit template."""
    text = _user_fragment(payload, 'unknown')
    if not isinstance(text, str):
        return None
    prefix = '<user_action>\n  <context>User initiated a review task'
    marker = '</context>\n  <action>review</action>\n  <results>\n  '
    if not text.startswith(prefix):
        return None
    context, separator, result = text[len(prefix):].partition(marker)
    if not separator:
        return None
    interrupted = context.startswith(', but was interrupted.')
    if not interrupted and not context.startswith(". Here's the full review output"):
        return None
    for suffix in ('\n  </results>\n  </user_action>', '\n  </results>\n</user_action>'):
        if result.rstrip('\n').endswith(suffix):
            return interrupted, result.rstrip('\n')[:-len(suffix)]
    return None


_HEARTBEAT = re.compile(
    r'<heartbeat>\n  <automation_id>([a-zA-Z0-9_-]{1,128})</automation_id>'
    r'\n  <current_time_iso>([0-9TZ:.+-]{1,64})</current_time_iso>'
    r'\n  <instructions>\n(.*)\n  </instructions>\n</heartbeat>\n?', re.DOTALL)


def is_compaction_summary(payload):
    """Identify a local compaction summary fragment without matching user prose."""
    if payload.get('type') != 'message' or payload.get('role') != 'user' or len(payload.get('content') or ()) != 1:
        return False
    part, kind, source = next(annotated_parts(payload))
    if source.get('type') == 'user' or part.get('type') != 'input_text':
        return False
    if kind == 'compaction.summary':
        return True
    text = part.get('text')
    return kind == 'unknown' and isinstance(text, str) and text.startswith(SUMMARY_PREFIX)


def heartbeat(automation_id, timestamp_iso, instructions, *, item_id=None, turn_id=None):
    """Render a host-marked Codex heartbeat fragment."""
    text = (f'<heartbeat>\n  <automation_id>{automation_id}</automation_id>\n'
            f'  <current_time_iso>{timestamp_iso}</current_time_iso>\n'
            f'  <instructions>\n{instructions}\n  </instructions>\n</heartbeat>\n')
    return fragment('user.heartbeat', text, provenance={'type': 'user'}, item_id=item_id, turn_id=turn_id)


def read_heartbeat(payload):
    """Mirror codex-history's bounded host-marked (automation ID, timestamp, instructions)."""
    if payload.get('type') != 'message' or payload.get('role') != 'user' or len(payload['content']) != 1:
        return None
    metadata = payload.get('internal_chat_message_metadata_passthrough') or {}
    part = payload['content'][0]
    if metadata.get('content_item_kinds') != ['user.heartbeat'] or part.get('type') != 'input_text':
        return None
    text = part['text']
    lines = text.count('\n') + int(not text.endswith('\n'))
    if len(text.encode('utf-8')) + 6 * lines + 64 > 3600:
        return None
    match = _HEARTBEAT.fullmatch(text)
    return match.groups() if match else None


def read_hook_prompt(text):
    """Parse a Codex <hook_prompt hook_run_id="...">text</hook_prompt> XML fragment."""
    if not isinstance(text, str):
        return None
    trimmed = text.strip()
    if not trimmed.startswith('<hook_prompt') or not trimmed.endswith('</hook_prompt>') or '<!' in trimmed:
        return None
    try:
        element = ET.fromstring(trimmed)
    except ET.ParseError:
        return None
    if element.tag != 'hook_prompt' or list(element):
        return None
    hook_run_id = element.attrib.get('hook_run_id')
    if not isinstance(hook_run_id, str) or not hook_run_id.strip():
        return None
    return hook_run_id, element.text or ''


def read_board_notification(payload):
    """Recognize legacy or annotated agent message board notifications."""
    if payload.get('type') != 'message' or payload.get('role') not in ('user', 'assistant'):
        return None
    if len(payload.get('content') or ()) != 1:
        return None
    part, kind, source = next(annotated_parts(payload))
    if source.get('type') == 'user' or part.get('type') != 'input_text':
        return None
    text = part.get('text')
    if not isinstance(text, str):
        return None
    trimmed = text.strip()
    if kind == 'agent_message_board.notification':
        return trimmed
    low = trimmed.lower()
    if kind == 'unknown' and low.startswith('<agent_message_board_notification>') and low.endswith('</agent_message_board_notification>'):
        return trimmed
    return None
