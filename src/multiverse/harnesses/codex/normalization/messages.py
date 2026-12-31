"""Codex message payloads and their paginated-history TurnItem projections.

These helpers operate inside the rollout envelope. A UI echo projects the
message for display and omits the original client's delivery ID.
"""
import json
import re

from .. import async_questions
from ..transcripts import mapping, row_value
from .media import prompt_parts

_METADATA = 'internal_chat_message_metadata_passthrough'
_USER_KINDS = {'input_text': 'user.text', 'input_image': 'user.image', 'input_audio': 'user.audio'}


def _provenance(metadata):
    # codex-protocol models/item_metadata.rs also reads the pre-provenance form.
    source = metadata.get('provenance')
    if isinstance(source, dict):
        if source.get('type') in (None, 'user_configured'):
            return {'type': 'unknown'}
        return source
    namespace = metadata.get('source_tool_namespace')
    if isinstance(namespace, str):
        return {'type': 'tool', 'namespace': namespace}
    if metadata.get('harness_injected') is True:
        return {'type': 'harness', 'hook': False}
    return {'type': 'unknown'}


def annotated_parts(payload):
    """Yield (native block, content kind, provenance) in source order, including labels."""
    meta = mapping(payload.get(_METADATA))
    kinds = meta.get('content_item_kinds')
    sources = meta.get('content_item_metadata')
    for index, block in enumerate(payload['content']):
        kind = kinds[index] if isinstance(kinds, list) and index < len(kinds) else None
        source = sources[index] if isinstance(sources, list) and index < len(sources) else None
        yield block, kind if isinstance(kind, str) else 'unknown', _provenance(mapping(source))


def message(role, content, *, item_id=None, turn_id=None, phase=None, annotations=None):
    """Build a response_item/message. Supply (kind, provenance) pairs for injected content."""
    content = list(content)
    payload = {'type': 'message', 'role': role, 'content': content}
    if item_id is not None:
        payload['id'] = item_id
    if phase is not None:
        payload['phase'] = phase
    metadata = {}
    if turn_id is not None:
        metadata['turn_id'] = turn_id
    if annotations is None and role == 'user':
        annotations = [(_USER_KINDS.get(part['type'], 'unknown'), {'type': 'user'}) for part in content]
    if annotations is not None:
        annotations = list(annotations)
        if len(annotations) != len(content):
            raise ValueError('Codex message annotations must align with the content')
        metadata['content_item_kinds'] = [kind for kind, _ in annotations]
        metadata['content_item_metadata'] = [{'provenance': source} for _, source in annotations]
    if metadata:
        payload[_METADATA] = metadata
    return payload


def extend_message(first, part):
    """Append a freshly rendered fragment, keeping each block's annotation at the same index."""
    fields = ('content_item_kinds', 'content_item_metadata')
    if any(field not in payload.get(_METADATA, {}) for payload in (first, part) for field in fields):
        return False
    first['content'].extend(part['content'])
    for field in fields:
        first[_METADATA][field].extend(part[_METADATA][field])
    return True


def fragment(kind, text, *, role='user', provenance=None, item_id=None, turn_id=None):
    """Build one native contextual fragment with explicit non-prompt attribution."""
    if provenance is None:
        provenance = {'type': 'harness', 'hook': False}
    return message(role, [{'type': 'input_text', 'text': text}], item_id=item_id, turn_id=turn_id,
                   annotations=[(kind, provenance)])


def _user_inputs(content):
    for _, part, path in prompt_parts(content):
        kind = part['type']
        if kind == 'input_text':
            yield {'type': 'text', 'text': part['text'], 'text_elements': []}
        elif kind in ('input_image', 'input_audio'):
            if path is None:
                yield {**part, 'type': kind.removeprefix('input_')}
            else:
                local = {'type': 'local_' + kind.removeprefix('input_'), 'path': path}
                if part.get('detail') is not None:
                    local['detail'] = part['detail']
                yield local


def message_item(payload, *, item_id):
    """Project a visible prompt, assistant message or reasoning into an item_completed item.

    The reader already distinguishes authenticated legacy prompts from injected
    context. Never use a marker's spelling to override proven user attribution.
    """
    if payload['type'] == 'reasoning':
        return {'type': 'Reasoning', 'id': item_id,
                'summary_text': [part['text'] for part in payload.get('summary') or ()
                                 if isinstance(part, dict) and isinstance(part.get('text'), str)],
                'raw_content': [part['text'] for part in payload.get('content') or ()
                                if isinstance(part, dict) and isinstance(part.get('text'), str)]}
    if payload['type'] != 'message':
        return None
    if payload['role'] == 'user':
        annotated = list(annotated_parts(payload))
        if all(source['type'] == 'unknown' for _, _, source in annotated):
            content = payload['content']
        else:
            content = [part for part, _, source in annotated if source['type'] == 'user']
        if not content:
            return None
        return {'type': 'UserMessage', 'id': item_id, 'content': list(_user_inputs(content))}
    if payload['role'] == 'assistant':
        content = [
            {'type': 'Text', 'text': part['text']} for part in payload['content']
            if part.get('type') in ('output_text', 'input_text') and isinstance(part.get('text'), str)]
        if not content:
            return None
        item = {'type': 'AgentMessage', 'id': item_id, 'content': content}
        if payload.get('phase') is not None:
            item['phase'] = payload['phase']
        return item
    return None


def question_replies(payload):
    """Recognize the native async answer in a user message with the existing TUI codec."""
    if payload.get('type') != 'message' or payload.get('role') != 'user':
        return ()
    if any(part.get('type') != 'input_text'
           or (source['type'] not in ('user', 'unknown') and kind != 'user.answered_question')
           for part, kind, source in annotated_parts(payload)):
        return ()
    return async_questions.replies(list(_user_inputs(payload['content'])))


def question_reply(question_id, question, answer, *, item_id=None, turn_id=None):
    """Render a stable native question ID, or Codex's fallback for oversized identities."""
    title = async_questions.quoted_title(question)
    if len(question_id.encode('utf-8')) > 512:
        text = f'> {title}\n\n{answer}'
    else:
        body = json.dumps([{'answer': answer, 'question': title, 'questionItemId': question_id}],
                          ensure_ascii=False, separators=(',', ':'))
        text = f'{async_questions.START}\n{body}\n{async_questions.END}'
    return message('user', [{'type': 'input_text', 'text': text}], item_id=item_id, turn_id=turn_id)


_AGENT_PATH = re.compile(r'/morpheus|/root(?:/(?!root(?:/|$))[a-z0-9_]+)*')
_AGENT_TYPES = ('MESSAGE', 'NEW_TASK', 'FINAL_ANSWER')
_AGENT_TEXT = re.compile(
    r'Message Type: (MESSAGE|NEW_TASK|FINAL_ANSWER)\nTask name: ([^\n]+)\nSender: ([^\n]+)\nPayload:\n(.*)',
    re.DOTALL,
)


def is_agent_path(value):
    """Check whether value is a valid Codex AgentPath."""
    return isinstance(value, str) and _AGENT_PATH.fullmatch(value) is not None


def _agent_header(kind, author, recipient):
    return f'Message Type: {kind}\nTask name: {recipient}\nSender: {author}\nPayload:\n'


def parse_agent_text(text):
    """Parse an assistant-role InterAgentMessage/InterAgentCompletionMessage body."""
    if not isinstance(text, str):
        return None
    match = _AGENT_TEXT.fullmatch(text)
    if not match:
        return None
    kind, recipient, author, body = match.groups()
    if not (is_agent_path(author) and is_agent_path(recipient)):
        return None
    return kind, author, recipient, body


def agent_message(author, recipient, text, *, kind='MESSAGE', encrypted_content=None, namespace='functions',
                  item_id=None, turn_id=None):
    """Build response_item/agent_message. Its preceding metadata row carries trigger_turn."""
    if kind not in _AGENT_TYPES:
        raise ValueError('Unknown Codex agent message type')
    header = _agent_header(kind, author, recipient)
    if encrypted_content is None:
        content = [{'type': 'input_text', 'text': header + text}]
    else:
        if text:
            raise ValueError('An encrypted Codex agent message has no plaintext body')
        content = [{'type': 'input_text', 'text': header},
                   {'type': 'encrypted_content', 'encrypted_content': encrypted_content}]
    passthrough = {'content_item_metadata': [{'provenance': {'type': 'tool', 'namespace': namespace}} for _ in content]}
    if turn_id is not None:
        passthrough['turn_id'] = turn_id
    payload = {'type': 'agent_message', 'author': author, 'recipient': recipient, 'content': content,
               _METADATA: passthrough}
    if item_id is not None:
        payload['id'] = item_id
    return payload


def agent_body(payload):
    """Return (native message type, body blocks), accepting only a matching sender and recipient."""
    content = payload['content']
    if isinstance(content, str):  # Older inter_agent_communication payload.
        if payload.get('encrypted_content') is not None:
            kind = 'NEW_TASK' if payload['trigger_turn'] else 'MESSAGE'
            return kind, [{'type': 'encrypted_content', 'encrypted_content': payload['encrypted_content']}]
        content = [{'type': 'input_text', 'text': content}]
    if content and content[0].get('type') == 'input_text':
        text = content[0]['text']
        for kind in _AGENT_TYPES:
            header = _agent_header(kind, payload['author'], payload['recipient'])
            if text.startswith(header):
                body = text[len(header):]
                if not body and len(content) > 1:
                    return kind, content[1:]
                return kind, [{'type': 'input_text', 'text': body}, *content[1:]]
    return None, content


def legacy_communication(payload):
    """Older assistant rows could hold serialized InterAgentCommunication as their only text."""
    if (payload.get('type') != 'message' or payload.get('role') != 'assistant'
            or len(payload['content']) != 1):
        return None
    part = payload['content'][0]
    if part.get('type') not in ('output_text', 'input_text'):
        return None
    if not isinstance(part.get('text'), str) or not part['text'].lstrip().startswith('{'):
        return None
    value = row_value(part['text'])
    if not isinstance(value, dict) or not isinstance(value.get('content'), str):
        return None
    if type(value.get('trigger_turn')) is not bool or not isinstance(value.get('other_recipients', []), list):
        return None
    paths = [value.get('author'), value.get('recipient'), *value.get('other_recipients', ())]
    if all(isinstance(path, str) and _AGENT_PATH.fullmatch(path) for path in paths):
        return value
    return None


def realtime_input(payload):
    """Rebuild a saved voice-session tail. The caller deduplicates by input_item_id."""
    if not isinstance(payload, dict) or payload.get('type') != 'session_input_saved' or payload.get('reason') != 'session_end':
        return None
    text = payload.get('input')
    item_id = payload.get('input_item_id')
    if not isinstance(text, str) or not isinstance(item_id, str) or not item_id:
        return None
    item = message('user', [{'type': 'input_text', 'text': text}], item_id=item_id)
    observed = payload.get('observed_at_ms')
    if isinstance(observed, (int, float)) and not isinstance(observed, bool):
        item[_METADATA]['create_time'] = observed / 1000
    return item
