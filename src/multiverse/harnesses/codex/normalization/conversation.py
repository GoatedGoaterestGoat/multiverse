"""Typed conversion of non-tool Codex conversational rows and normalized entries.

Compaction orchestration and turn metadata live outside this module.
"""
from __future__ import annotations

import copy
import posixpath
import re

from multiverse import normalized_transcript as n

from ..transcripts import DEV_CONTEXT_PREFIXES, mapping, string, user_context
from . import display, fragments, media, messages

REASONING_FORMAT = 'codex-reasoning-v1'
REASONING_PLAIN_FORMAT = 'codex-reasoning-plain-v1'
AGENT_ENCRYPTED_FORMAT = 'codex-agent-encrypted-v1'
AGENT_META_FORMAT = 'codex-agent-meta-v1'
SUBAGENT_NOTICE_FORMAT = 'codex-subagent-notice-v1'
STRUCTURAL_CONTEXT_FORMAT = 'codex-structural-context-v1'
MESSAGE_CONTEXT_FORMAT = 'codex-message-context-v1'
MESSAGE_NATIVE_FORMAT = 'codex-message-native-v1'
USER_SHELL_FORMAT = 'codex-user-shell-v1'
GOAL_UPDATE_FORMAT = 'codex-goal-update-v1'
HEARTBEAT_FORMAT = 'codex-heartbeat-v1'

_VALID_PHASES = frozenset(('commentary', 'partial_answer', 'final_answer'))
_PROMPT_SOURCES = frozenset(('person', 'mv2', 'harness'))
_GOAL_EVENTS = frozenset(n.GOAL_NOTE_EVENTS)
_GOAL_PAUSED_STATUSES = frozenset((
    'paused', 'blocked', 'usageLimited', 'usage_limited', 'budgetLimited', 'budget_limited',
))
_GOAL_EVENT_FALLBACK_TEXT = {
    'goal_set': 'Goal set.',
    'goal_continue': 'Continue working toward the active goal.',
    'goal_not_met': 'Goal not yet met.',
    'goal_met': 'Goal met.',
    'goal_paused': 'Goal paused.',
    'goal_cleared': 'Goal cleared.',
}
_MEDIA_REPLACEMENT_KINDS = frozenset((
    'images.unavailable', 'images.preparation_error', 'images.unsupported', 'audio.unsupported',
))
_HARNESS_NOTE_KINDS = {
    'hooks.additional_context': ('hook', 'hook'),
    'permissions.approved_command_prefix_saved': ('setting_changed', 'permissions'),
    'network_proxy.rule_saved': ('setting_changed', 'network_rule'),
    'images.resize_notice': ('image_resized', 'media'),
    'images.unavailable': ('media_omitted', 'media'),
    'images.preparation_error': ('media_omitted', 'media'),
    'images.unsupported': ('media_omitted', 'media'),
    'audio.unsupported': ('media_omitted', 'media'),
    'user_verification.notice': ('verification', 'user_verification'),
    'generic.content_filter_guidance': ('content_filter', 'safety'),
    'apply_patch.legacy_exec_command_warning': ('warning', 'warning'),
    'unified_exec.legacy_process_limit_warning': ('warning', 'warning'),
    'model_switch.legacy_mismatch_warning': ('warning', 'model_switch'),
    'agent_message_board.notification': ('board_notification', 'agent_message_board'),
    'realtime_conversation.delegation': ('realtime_delegation', 'realtime'),
    'task.notice': ('task_notice', 'task'),
}
_SESSION_CONTEXT_PREFIXES = (
    ('agents_md.', 'instructions'),
    ('environment_context', 'environment'),
    ('environments.', 'environment'),
    ('skills.', 'skills'),
    ('permissions.instructions', 'permissions'),
    ('managed_config.', 'instructions'),
    ('generic.developer_instructions', 'instructions'),
    ('model.instructions', 'instructions'),
    ('base_instructions', 'instructions'),
    ('collaboration_mode.', 'mode'),
    ('persistent_mode.', 'mode'),
    ('multi_agent.mode_instructions', 'agents'),
    ('multi_agent.usage_hint', 'agents'),
    ('multi_agent.model_catalog', 'agents'),
    ('tools.', 'tools'),
    ('apps.', 'apps'),
    ('plugins.', 'plugins'),
    ('token_budget.', 'token_budget'),
    ('rollout_budget.', 'token_budget'),
    ('compaction.auto_fallback_prompt', 'token_budget'),
    ('current_time.', 'date'),
    ('memory.', 'memory'),
    ('memories.', 'memory'),
    ('model_switch.instructions', 'model'),
    ('personality.', 'personality'),
    ('git_attribution.', 'git_attribution'),
    ('realtime_conversation.start_instructions', 'realtime'),
    ('realtime_conversation.custom_start_instructions', 'realtime'),
    ('realtime_conversation.end_instructions', 'realtime'),
    ('exec.command_sessions', 'command_sessions'),
    ('notes.', 'notes'),
    ('guardian.', 'guardian'),
    ('additional_content.', 'additional_context'),
)
_DEV_SESSION_PREFIXES = tuple(
    p.lower() for p in DEV_CONTEXT_PREFIXES if p != 'Approved command prefix saved:'
)
_UNAVAILABLE_AGENT_TEXT = 'Message text lost in transcript; see surrounding messages for context.'
_NON_CONVERSATION_BODIES = (n.ToolCall, n.ToolResult, n.Compaction)
_NON_CONVERSATION_RESPONSE_TYPES = frozenset((
    'function_call', 'function_call_output',
    'custom_tool_call', 'custom_tool_call_output',
    'local_shell_call', 'local_shell_call_output',
    'tool_search_call', 'tool_search_output',
    'web_search_call', 'image_generation_call',
    'computer_call', 'computer_call_output',
    'compaction', 'context_compaction', 'compaction_trigger',
))


def _is_codex_payload(payload, expected_format=None):
    return bool(payload is not None and payload.harness == 'codex'
                and (expected_format is None or payload.format == expected_format))


def _decode_json(payload):
    try:
        value = payload.to_json()
    except (ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _agent_relation(author, recipient):
    if not (isinstance(author, str) and isinstance(recipient, str)):
        return None
    if author == recipient:
        return 'other_session'
    if author.startswith(recipient.rstrip('/') + '/'):
        return 'subagent'
    if recipient.startswith(author.rstrip('/') + '/'):
        return 'coordinator'
    if author.startswith('/root/') and recipient.startswith('/root/'):
        return 'teammate'
    return 'other_session'


def _to_agent_path(name, *, default='/root'):
    if messages.is_agent_path(name):
        return name
    if not isinstance(name, str) or not name.strip():
        return default
    slug = re.sub(r'[^a-z0-9_]+', '_', name.strip().lower()).strip('_')
    if not slug or slug in ('root', 'coordinator', 'lead'):
        return '/root'
    return '/root/' + slug


def _display_row(item):
    return {'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': item}}


def _previous_trigger_turn(previous):
    if isinstance(previous, dict) and previous.get('type') == 'inter_agent_communication_metadata':
        flag = mapping(previous.get('payload')).get('trigger_turn')
        if isinstance(flag, bool):
            return flag
    return None


def _agent_namespace(payload):
    passthrough = mapping(payload.get('internal_chat_message_metadata_passthrough'))
    sources = passthrough.get('content_item_metadata')
    if isinstance(sources, list) and sources:
        prov = mapping(mapping(sources[0]).get('provenance'))
        if prov.get('type') == 'tool' and isinstance(prov.get('namespace'), str):
            return prov['namespace']
    return 'functions'


def _session_context_kind(kind, text):
    for prefix, mapped in _SESSION_CONTEXT_PREFIXES:
        if kind == prefix or (prefix.endswith('.') and kind.startswith(prefix)):
            return mapped
    if kind.endswith('.instructions'):
        return 'instructions'
    if kind.endswith('.internal_context'):
        return kind.removesuffix('.internal_context')
    trimmed = (text or '').strip()
    low = trimmed.lower()
    if low.startswith('# agents.md instructions'):
        return 'instructions'
    if low.startswith('<environment_context>') or low.startswith('<environments_instructions>'):
        return 'environment'
    if low.startswith('<skill>') or low.startswith('<skills_instructions>'):
        return 'skills'
    if low.startswith('<permissions instructions>'):
        return 'permissions'
    if low.startswith('<recommended_plugins>') or low.startswith('<plugins_instructions>'):
        return 'plugins'
    if low.startswith(('<token_budget>', '<context_window>', '<context_window_guidance>', '<rollout_budget>')):
        return 'token_budget'
    if low.startswith(('<collaboration_mode>', '<persistent_mode>')):
        return 'mode'
    if low.startswith(('<multi_agent_role>', '<multi_agent_mode>')):
        return 'agents'
    if low.startswith('<tools>'):
        return 'tools'
    if low.startswith('<apps_instructions>'):
        return 'apps'
    if low.startswith('<model_switch>'):
        return 'model'
    if low.startswith('<managed_developer_instructions>'):
        return 'instructions'
    if low.startswith('<personality_spec>'):
        return 'personality'
    if low.startswith('<git_attribution>'):
        return 'git_attribution'
    if low.startswith('<realtime_conversation>'):
        return 'realtime'
    if re.fullmatch(r'<external_([^>]*)>.*</external_\1>', trimmed, re.DOTALL):
        return 'additional_context'
    match = re.match(r'<codex_internal_context source="([a-z][a-z0-9_]*)">', trimmed)
    if match:
        return match[1]
    return kind if kind and kind != 'unknown' else 'context'


def _goal_update_event(objective, status, cleared, omitted_objective):
    if cleared:
        return 'goal_cleared'
    if status == 'complete':
        return 'goal_met'
    if status in _GOAL_PAUSED_STATUSES:
        return 'goal_paused'
    if objective is not None or omitted_objective:
        return 'goal_set'
    if status == 'active':
        return 'goal_continue'
    return None


def _goal_context_event(text):
    inner = (text or '').strip()
    if inner.startswith('<codex_internal_context source="goal">') and inner.endswith('</codex_internal_context>'):
        inner = inner[len('<codex_internal_context source="goal">'):-len('</codex_internal_context>')].strip()
    elif inner.lower().startswith('<goal_context>') and inner.lower().endswith('</goal_context>'):
        inner = inner[len('<goal_context>'):-len('</goal_context>')].strip()
    if inner.startswith('Continue working toward the active thread goal.'):
        return 'goal_continue'
    if inner.startswith('The active thread goal objective was edited by the user.'):
        return 'goal_set'
    if inner.startswith('The active thread goal has reached its token budget.'):
        return 'goal_paused'
    return None


def _classify_harness_note(kind, provenance, text, *, role):
    if kind in _HARNESS_NOTE_KINDS:
        return _HARNESS_NOTE_KINDS[kind]
    if kind == 'goal.internal_context':
        return _goal_context_event(text), 'goal'
    if provenance == {'type': 'harness', 'hook': True}:
        return 'hook', 'hook'
    if kind.startswith('harness.'):
        suffix = kind.removeprefix('harness.')
        if suffix in _GOAL_EVENTS:
            return suffix, 'goal'
        return None, None if suffix == 'note' else suffix
    trimmed = (text or '').strip()
    low = trimmed.lower()
    if fragments.read_hook_prompt(trimmed) is not None:
        return 'hook', 'hook'
    if trimmed.startswith('Approved command prefix saved:'):
        return 'setting_changed', 'permissions'
    if re.match(r'^(?:Allowed|Denied) network rule saved in execpolicy ', trimmed):
        return 'setting_changed', 'network_rule'
    if low.startswith('<image_resize_notice>') and low.endswith('</image_resize_notice>'):
        return 'image_resized', 'media'
    if low.startswith('<user_verification_notice>') and low.endswith('</user_verification_notice>'):
        return 'verification', 'user_verification'
    if low.startswith('<goal_context>') and low.endswith('</goal_context>'):
        return _goal_context_event(trimmed), 'goal'
    if trimmed.startswith('<codex_internal_context source="goal">') and trimmed.endswith('</codex_internal_context>'):
        return _goal_context_event(trimmed), 'goal'
    if low.startswith('<agent_message_board_notification>') and low.endswith('</agent_message_board_notification>'):
        return 'board_notification', 'agent_message_board'
    if trimmed.startswith((
        'Warning: The maximum number of unified exec processes you can keep open is',
        'Warning: Your account was flagged for potentially high-risk cyber activity',
        'Warning: apply_patch was requested via ',
    )):
        return 'warning', 'warning'
    if role == 'developer':
        for prefix, _ in _SESSION_CONTEXT_PREFIXES:
            if kind == prefix or (prefix.endswith('.') and kind.startswith(prefix)):
                return None
        if kind.endswith('.instructions') or kind.endswith('.internal_context'):
            return None
        if any(low.startswith(prefix) for prefix in _DEV_SESSION_PREFIXES):
            return None
        return None, None
    return None


def _is_session_context_kind(kind, provenance, text, *, role):
    if role == 'system':
        return True
    if _classify_harness_note(kind, provenance, text, role=role) is not None:
        return False
    if kind in ('user.text', 'user.image', 'user.audio', 'user.answered_question'):
        return False
    for prefix, _ in _SESSION_CONTEXT_PREFIXES:
        if kind == prefix or (prefix.endswith('.') and kind.startswith(prefix)):
            return True
    if kind.endswith('.instructions') or kind.endswith('.internal_context'):
        return True
    if provenance.get('type') in ('skills', 'agents_md', 'developer_instructions', 'harness', 'tool'):
        return True
    trimmed = (text or '').strip()
    low = trimmed.lower()
    if role == 'developer':
        return any(low.startswith(prefix) for prefix in _DEV_SESSION_PREFIXES)
    return (low.startswith('# agents.md instructions') and low.endswith('</instructions>')
            or low.startswith('<environment_context>') and low.endswith('</environment_context>')
            or low.startswith('<skill>') and low.endswith('</skill>')
            or low.startswith('<recommended_plugins>') and low.endswith('</recommended_plugins>')
            or re.fullmatch(r'<external_([^>]*)>.*</external_\1>', trimmed, re.DOTALL) is not None
            or re.fullmatch(r'<codex_internal_context source="[a-z][a-z0-9_]*">.*</codex_internal_context>',
                            trimmed, re.DOTALL) is not None)


def _is_legacy_user_injection(annotated):
    """True when an unannotated user-role message carries a known Codex injection wrapper or non-user kind."""
    for part, kind, prov in annotated:
        if (kind not in ('unknown', 'user.text', 'user.image', 'user.audio', 'user.answered_question')
                and kind not in _MEDIA_REPLACEMENT_KINDS):
            return True
        text = part.get('text') if isinstance(part, dict) and isinstance(part.get('text'), str) else ''
        if text and (
            user_context(text)
            or _classify_harness_note(kind, prov, text, role='user') is not None
            or _is_session_context_kind(kind, prov, text, role='user')
        ):
            return True
    return False


def _read_agent_communication(payload, *, ctx, label, previous, ref, at, legacy_outer=False):
    author = string(payload.get('author'))
    recipient = string(payload.get('recipient'))
    kind, blocks = messages.agent_body(payload)
    trigger = _previous_trigger_turn(previous)
    if trigger is None:
        if isinstance(payload.get('trigger_turn'), bool):
            trigger = payload['trigger_turn']
        elif label in ('prompt', 'mid_turn'):
            trigger = label == 'prompt'
        elif kind == 'NEW_TASK':
            trigger = True
    namespace = _agent_namespace(payload) if not legacy_outer else 'functions'
    other_recipients = payload.get('other_recipients') if isinstance(payload.get('other_recipients'), list) else None

    encrypted = None
    text_blocks = []
    for block in blocks:
        if isinstance(block, dict) and block.get('type') == 'encrypted_content' and isinstance(block.get('encrypted_content'), str):
            encrypted = block['encrypted_content']
        else:
            text_blocks.append(block)

    if kind == 'FINAL_ANSWER':
        if encrypted is not None:
            content = (ctx.opaque(media.ENCRYPTED_CONTENT_FORMAT, {'encrypted_content': encrypted}),)
        else:
            content = media.read_parts(text_blocks, ctx=ctx)
        meta = {'form': 'agent_message', 'kind': 'FINAL_ANSWER', 'author': author,
                'recipient': recipient, 'namespace': namespace}
        if other_recipients:
            meta['other_recipients'] = other_recipients
        return (n.Entry(
            body=n.TaskNotice(
                task_id=author,
                task_kind='agent',
                status='completed',
                content=content,
                started_turn=trigger,
            ),
            role='harness',
            ref=ref,
            at=at,
            native=ctx.opaque(AGENT_META_FORMAT, meta),
        ),)

    opaque = ctx.opaque(AGENT_ENCRYPTED_FORMAT, {'encrypted_content': encrypted}) if encrypted is not None else None
    content = () if opaque is not None else media.read_parts(text_blocks, ctx=ctx)
    meta = {'form': 'agent_message', 'kind': kind or ('NEW_TASK' if trigger else 'MESSAGE'),
            'author': author, 'recipient': recipient, 'namespace': namespace}
    if other_recipients:
        meta['other_recipients'] = other_recipients
    return (n.Entry(
        body=n.AgentMessage(
            sender=author,
            recipient=recipient,
            relation=_agent_relation(author, recipient),
            content=content,
            opaque=opaque,
            started_turn=trigger,
        ),
        role='harness',
        ref=ref,
        at=at,
        native=ctx.opaque(AGENT_META_FORMAT, meta),
    ),)


def _read_reasoning(payload, *, ctx, ref, at):
    summary = [part for part in payload.get('summary') or () if isinstance(part, dict) and isinstance(part.get('text'), str)]
    raw_content = [part for part in payload.get('content') or () if isinstance(part, dict) and isinstance(part.get('text'), str)]
    encrypted = payload.get('encrypted_content') if isinstance(payload.get('encrypted_content'), str) else None
    summary_text = '\n'.join(part['text'] for part in summary if part['text'])
    raw_text = '\n'.join(part['text'] for part in raw_content if part['text'])
    readable = raw_text or summary_text or None
    redacted = bool(encrypted) and readable is None
    if encrypted is not None:
        opaque = ctx.opaque(REASONING_FORMAT, {
            'summary': summary,
            'content': raw_content or None,
            'encrypted_content': encrypted,
        })
        native = None
    else:
        opaque = None
        native = ctx.opaque(REASONING_PLAIN_FORMAT, {
            'summary': summary,
            'content': raw_content or None,
        })
    if readable is None and opaque is None:
        return ()
    return (n.Entry(
        body=n.Thinking(text=readable, opaque=opaque, redacted=redacted),
        role='assistant',
        ref=ref,
        at=at,
        native=native,
    ),)


def _read_assistant_message(payload, metadata, *, ctx, ref, at):
    if metadata.get('delivered_assistant_message') is not None:
        return ()
    legacy = messages.legacy_communication(payload)
    if legacy is not None:
        return _read_agent_communication(legacy, ctx=ctx, label=None, previous=None, ref=ref, at=at, legacy_outer=True)
    content = payload.get('content')
    if not isinstance(content, list) or not content:
        return ()
    annotated = list(messages.annotated_parts(payload))
    if len(annotated) == 1:
        part, kind, source = annotated[0]
        if kind in ('multi_agent.inter_agent_completion_message', 'multi_agent.inter_agent_message'):
            parsed = messages.parse_agent_text(part.get('text'))
            if parsed is not None:
                msg_type, author, recipient, body = parsed
                if msg_type == 'FINAL_ANSWER':
                    return (n.Entry(
                        body=n.TaskNotice(
                            task_id=author,
                            task_kind='agent',
                            status='completed',
                            content=(n.TextPart(text=body),) if body else (),
                        ),
                        role='harness',
                        ref=ref,
                        at=at,
                        native=ctx.opaque(AGENT_META_FORMAT, {
                            'form': 'agent_message', 'kind': 'FINAL_ANSWER',
                            'author': author, 'recipient': recipient, 'namespace': 'functions',
                        }),
                    ),)
                return (n.Entry(
                    body=n.AgentMessage(
                        sender=author,
                        recipient=recipient,
                        relation=_agent_relation(author, recipient),
                        content=(n.TextPart(text=body),) if body else (),
                        started_turn=(msg_type == 'NEW_TASK'),
                    ),
                    role='harness',
                    ref=ref,
                    at=at,
                    native=ctx.opaque(AGENT_META_FORMAT, {
                        'form': 'agent_message', 'kind': msg_type,
                        'author': author, 'recipient': recipient, 'namespace': 'functions',
                    }),
                ),)
        board = fragments.read_board_notification(payload)
        if board is not None:
            return (n.Entry(
                body=n.HarnessNote(
                    content=(n.TextPart(text=board),),
                    event='board_notification',
                    topic='agent_message_board',
                ),
                role='harness',
                ref=ref,
                at=at,
                native=ctx.opaque(MESSAGE_NATIVE_FORMAT, {
                    'role': 'assistant', 'annotations': [(kind, source)],
                }),
            ),)

    parts = media.read_parts(content, ctx=ctx)
    if not parts:
        return ()
    phase = string(payload.get('phase'))
    native_data = {}
    if isinstance(payload.get('status'), str):
        native_data['status'] = payload['status']
    if isinstance(payload.get('encrypted_content'), str):
        native_data['encrypted_content'] = payload['encrypted_content']
    output_meta = []
    has_output_meta = False
    for block in content:
        if isinstance(block, dict) and block.get('type') == 'output_text':
            entry_meta = {}
            if 'annotations' in block and block['annotations'] is not None:
                entry_meta['annotations'] = block['annotations']
                has_output_meta = True
            if 'logprobs' in block and block['logprobs'] is not None:
                entry_meta['logprobs'] = block['logprobs']
                has_output_meta = True
            output_meta.append(entry_meta)
        else:
            output_meta.append({})
    if has_output_meta:
        native_data['output_meta'] = output_meta
    native = ctx.opaque(MESSAGE_NATIVE_FORMAT, native_data) if native_data else None
    return (n.Entry(
        body=n.Text(parts=parts),
        role='assistant',
        ref=ref,
        at=at,
        phase=phase,
        native=native,
    ),)


def _classify_injected_part(block, kind, prov, *, role, previous_key=None):
    is_text = isinstance(block, dict) and isinstance(block.get('text'), str)
    if not is_text and kind == 'unknown' and previous_key is not None:
        return previous_key
    text = block['text'] if is_text else ''
    classified = _classify_harness_note(kind, prov, text, role=role)
    if classified is not None:
        return ('note', classified[0], classified[1])
    return ('context', _session_context_kind(kind, text))


def _context_blocks(blocks, ctx):
    """Opaque context replays native blocks directly and has no typed media parts."""
    result = copy.deepcopy(blocks)
    for i, block in enumerate(result):
        image = mapping(block).get('image_url')
        if isinstance(image, media.ExternalImage):
            image.report(ctx)
            result[i] = {'type': 'input_text', 'text': media.omission_text('image/png', missing=True)}
    return result


def _build_injected_entry(blocks, annotations, *, ctx, role, label, ref, at, metadata=None, part_index=None,
                          classification=None):
    texts = [b['text'] for b in blocks if isinstance(b, dict) and isinstance(b.get('text'), str)]
    joined = '\n'.join(texts)
    if classification is None:
        first_kind, first_prov = annotations[0]
        classified = _classify_harness_note(first_kind, first_prov, joined, role=role)
        classification = ('note', classified[0], classified[1]) if classified is not None else (
            'context', _session_context_kind(first_kind, joined))
    if classification[0] == 'note':
        _, event, topic = classification
        parts = media.read_parts(blocks, ctx=ctx)
        if not parts:
            return None
        native_data = {'role': role, 'annotations': [[k, p] for k, p in annotations]}
        if metadata:
            native_data['metadata'] = metadata
        return n.Entry(
            body=n.HarnessNote(
                content=parts,
                event=event,
                topic=topic,
                started_turn=(label == 'prompt') if label in ('prompt', 'mid_turn') else None,
            ),
            role='harness',
            ref=ref,
            part_index=part_index,
            at=at,
            native=ctx.opaque(MESSAGE_NATIVE_FORMAT, native_data),
        )
    ctx_kind = classification[1]
    opaque_data = {
        'role': role,
        'annotations': [[k, p] for k, p in annotations],
        'content': _context_blocks(blocks, ctx),
    }
    if metadata:
        opaque_data['metadata'] = metadata
    return n.Entry(
        body=n.SessionContext(
            kind=ctx_kind,
            text=joined if texts else None,
            opaque=ctx.opaque(MESSAGE_CONTEXT_FORMAT, opaque_data),
        ),
        role='harness',
        ref=ref,
        part_index=part_index,
        at=at,
    )


def _emit_injected_entries(blocks, annotations, *, ctx, role, label, ref, at, metadata=None, base_index=None):
    runs = []
    previous_key = None
    for block, (kind, prov) in zip(blocks, annotations):
        key = _classify_injected_part(block, kind, prov, role=role, previous_key=previous_key)
        previous_key = key
        if runs and runs[-1][0] == key:
            runs[-1][1].append(block)
            runs[-1][2].append((kind, prov))
        else:
            runs.append((key, [block], [(kind, prov)]))
    multi = base_index is not None or len(runs) > 1
    next_index = 0 if base_index is None else base_index
    emitted = []
    for key, run_blocks, run_anns in runs:
        entry = _build_injected_entry(
            run_blocks, run_anns,
            ctx=ctx, role=role, label=label, ref=ref, at=at, metadata=metadata,
            part_index=next_index if multi else None,
            classification=key,
        )
        if entry is not None:
            emitted.append(entry)
            next_index += 1
    return tuple(emitted)


def _prompt_source(source):
    return source if source in _PROMPT_SOURCES else 'person'


def _emit_user_prompt(blocks, *, ctx, label, source, ref, at, base_index=None):
    prompt_source = _prompt_source(source)
    parts = media.read_parts(blocks, ctx=ctx, split_markers=(prompt_source != 'mv2'))
    if not parts:
        return ()
    started_turn = (label == 'prompt') if label in ('prompt', 'mid_turn') else None
    ide_prefix = ''
    if prompt_source != 'mv2' and isinstance(parts[0], n.TextPart):
        ide_prefix, request = fragments.split_ide_context(parts[0].text)
        if ide_prefix:
            rest = parts[1:]
            parts = ((n.TextPart(text=request),) + rest) if (request or not rest) else rest
    if ide_prefix:
        first_idx = 0 if base_index is None else base_index
        return (
            n.Entry(
                body=n.HarnessNote(
                    content=(n.TextPart(text=ide_prefix),),
                    event='ide_context',
                    topic='ide_context',
                ),
                role='harness',
                ref=ref,
                part_index=first_idx,
                at=at,
            ),
            n.Entry(
                body=n.Prompt(parts=parts, source=prompt_source, started_turn=started_turn),
                role='user',
                ref=ref,
                part_index=first_idx + 1,
                at=at,
            ),
        )
    return (n.Entry(
        body=n.Prompt(parts=parts, source=prompt_source, started_turn=started_turn),
        role='user',
        ref=ref,
        part_index=base_index,
        at=at,
    ),)


def _map_subagent_status(raw_status):
    if raw_status == 'completed':
        return 'completed', (), None
    if isinstance(raw_status, dict) and 'completed' in raw_status:
        text = raw_status['completed']
        content = (n.TextPart(text=text),) if isinstance(text, str) and text else ()
        return 'completed', content, None
    if isinstance(raw_status, dict) and 'errored' in raw_status:
        err = raw_status['errored']
        content = (n.TextPart(text=err),) if isinstance(err, str) and err else ()
        return 'failed', content, None
    if raw_status == 'interrupted':
        return 'cancelled', (), None
    if raw_status == 'shutdown':
        return 'stopped', (), None
    return 'event', (), str(raw_status) if raw_status is not None else None


def _read_user_message(payload, metadata, *, ctx, label, source, ref, at):
    if fragments.is_turn_aborted(payload) or fragments.is_compaction_summary(payload):
        return ()
    content = payload.get('content')
    if not isinstance(content, list) or not content:
        return ()

    if metadata.get('inherited_user_message') is True:
        annotated = list(messages.annotated_parts(payload))
        texts = [b['text'] for b in content if isinstance(b, dict) and isinstance(b.get('text'), str)]
        return (n.Entry(
            body=n.SessionContext(
                kind='inherited_user_message',
                text='\n'.join(texts) if texts else None,
                opaque=ctx.opaque(MESSAGE_CONTEXT_FORMAT, {
                    'role': 'user',
                    'annotations': [[k, p] for _, k, p in annotated],
                    'content': _context_blocks(content, ctx),
                    'metadata': copy.deepcopy(metadata),
                }),
            ),
            role='harness',
            ref=ref,
            at=at,
        ),)

    shell = fragments.read_user_shell(payload)
    if shell is not None:
        command, output, exit_code, duration_seconds = shell
        native = ctx.opaque(USER_SHELL_FORMAT, {'duration_seconds': duration_seconds}) if duration_seconds is not None else None
        return (n.Entry(
            body=n.UserShell(command=command, output=output, exit_code=exit_code),
            role='user',
            ref=ref,
            at=at,
            native=native,
        ),)

    goal = fragments.read_goal_update(payload)
    if goal is not None:
        objective, status, cleared = goal
        text = content[0]['text']
        part_kind = next(messages.annotated_parts(payload))[1]
        omitted_objective = part_kind == 'user.goal.omitted' and objective is None and not cleared
        return (n.Entry(
            body=n.HarnessNote(
                content=(n.TextPart(text=text),),
                event=_goal_update_event(objective, status, cleared, omitted_objective),
                topic='goal',
            ),
            role='harness',
            ref=ref,
            at=at,
            native=ctx.opaque(GOAL_UPDATE_FORMAT, {
                'objective': objective, 'status': status, 'cleared': cleared,
                'omitted_objective': omitted_objective,
            }),
        ),)

    subagent = fragments.read_subagent_notification(payload)
    if subagent is not None:
        agent, raw_status = subagent
        mapped_status, parts, summary = _map_subagent_status(raw_status)
        return (n.Entry(
            body=n.TaskNotice(
                task_id=agent,
                task_kind='agent',
                status=mapped_status,
                summary=summary,
                content=parts,
                started_turn=(label == 'prompt') if label in ('prompt', 'mid_turn') else None,
            ),
            role='harness',
            ref=ref,
            at=at,
            native=ctx.opaque(SUBAGENT_NOTICE_FORMAT, {'agent': agent, 'status': raw_status}),
        ),)

    beat = fragments.read_heartbeat(payload)
    if beat is not None:
        automation_id, timestamp_iso, instructions = beat
        return (n.Entry(
            body=n.ScheduledPrompt(
                prompt=instructions,
                schedule_id=automation_id,
                fired_at=timestamp_iso,
                started_turn=(label == 'prompt') if label in ('prompt', 'mid_turn') else None,
            ),
            role='harness',
            ref=ref,
            at=at,
            native=ctx.opaque(HEARTBEAT_FORMAT, {
                'automation_id': automation_id, 'timestamp_iso': timestamp_iso,
            }),
        ),)

    review = fragments.read_review(payload)
    if review is not None:
        interrupted, findings = review
        return (n.Entry(
            body=n.HarnessNote(
                content=(n.TextPart(text=findings),),
                event='review_interrupted' if interrupted else 'review_completed',
                topic='review',
            ),
            role='harness',
            ref=ref,
            at=at,
            native=ctx.opaque(MESSAGE_NATIVE_FORMAT, {
                'role': 'user', 'raw_text': content[0]['text'], 'annotations': [['unknown', {'type': 'unknown'}]],
            }),
        ),)

    board = fragments.read_board_notification(payload)
    if board is not None:
        annotated = list(messages.annotated_parts(payload))
        return (n.Entry(
            body=n.HarnessNote(
                content=(n.TextPart(text=board),),
                event='board_notification',
                topic='agent_message_board',
            ),
            role='harness',
            ref=ref,
            at=at,
            native=ctx.opaque(MESSAGE_NATIVE_FORMAT, {
                'role': 'user', 'annotations': [[annotated[0][1], annotated[0][2]]],
            }),
        ),)

    annotated = list(messages.annotated_parts(payload))
    has_user = any(src.get('type') == 'user' or kind == 'user.answered_question' for _, kind, src in annotated)
    all_unknown = all(src.get('type') == 'unknown' for _, _, src in annotated)
    legacy_checkpoint_prompt = (
        label == 'checkpoint'
        and all_unknown
        and not _is_legacy_user_injection(annotated)
    )

    # Async question reply check (only on user-attributed, authenticated, or legacy checkpoint prompt rows).
    if has_user or (all_unknown and label in ('prompt', 'mid_turn')) or legacy_checkpoint_prompt:
        replies = messages.question_replies(payload)
        if replies:
            entries = []
            ide_prefix = ''
            if isinstance(content[0], dict) and isinstance(content[0].get('text'), str):
                ide_prefix, _ = fragments.split_ide_context(content[0]['text'])
            if ide_prefix:
                entries.append(n.Entry(
                    body=n.HarnessNote(
                        content=(n.TextPart(text=ide_prefix),),
                        event='ide_context',
                        topic='ide_context',
                    ),
                    role='harness',
                    ref=ref,
                    part_index=0,
                    at=at,
                ))
            started_turn = (label == 'prompt') if label in ('prompt', 'mid_turn') else None
            multi = bool(ide_prefix) or len(replies) > 1
            for offset, item in enumerate(replies):
                part_idx = (len(entries) if ide_prefix else offset) if multi else None
                entries.append(n.Entry(
                    body=n.Prompt(
                        parts=(n.TextPart(text=item['answer']),),
                        source='person',
                        started_turn=started_turn,
                        reply_to=item['questionItemId'],
                        question=item['question'],
                        answer=item['answer'],
                    ),
                    role='user',
                    ref=ref,
                    part_index=part_idx,
                    at=at,
                ))
            return tuple(entries)

    # Pure legacy prompt (no provenance annotations, authenticated by transcripts.py or kept in a checkpoint).
    if (all_unknown and label in ('prompt', 'mid_turn')) or legacy_checkpoint_prompt:
        prompt_source = None if legacy_checkpoint_prompt else source
        return _emit_user_prompt(content, ctx=ctx, label=label, source=prompt_source, ref=ref, at=at)

    # Pure non-user injected user-role message (or unauthenticated legacy contextual fragment).
    if not has_user:
        return _emit_injected_entries(
            content, [(k, s) for _, k, s in annotated],
            ctx=ctx, role='user', label=label, ref=ref, at=at, metadata=metadata or None,
        )

    # User-attributed or mixed-provenance message: split contiguous user vs injected runs.
    runs = []
    for part, kind, prov in annotated:
        is_user_part = (
            prov.get('type') == 'user'
            or kind in ('user.text', 'user.image', 'user.audio', 'user.answered_question')
            or (kind in _MEDIA_REPLACEMENT_KINDS and has_user)
        )
        if runs and runs[-1][0] == is_user_part:
            runs[-1][1].append((part, kind, prov))
        else:
            runs.append((is_user_part, [(part, kind, prov)]))

    if len(runs) == 1 and runs[0][0]:
        return _emit_user_prompt(content, ctx=ctx, label=label, source=source, ref=ref, at=at)

    emitted = []
    for is_user_part, group in runs:
        blocks = [p for p, _, _ in group]
        anns = [(k, s) for _, k, s in group]
        if is_user_part:
            emitted.extend(_emit_user_prompt(
                blocks, ctx=ctx, label=label, source=source, ref=ref, at=at, base_index=len(emitted),
            ))
        else:
            emitted.extend(_emit_injected_entries(
                blocks, anns, ctx=ctx, role='user', label=label, ref=ref, at=at, base_index=len(emitted),
            ))
    return tuple(emitted)


def _read_developer_or_system_message(payload, metadata, *, ctx, role, label, ref, at):
    if fragments.is_turn_aborted(payload):
        return ()
    content = payload.get('content')
    if not isinstance(content, list) or not content:
        return ()
    annotated = list(messages.annotated_parts(payload))
    return _emit_injected_entries(
        content, [(k, s) for _, k, s in annotated],
        ctx=ctx, role=role, label=label, ref=ref, at=at, metadata=metadata or None,
    )


def _read_structural_context(payload, metadata, *, ctx, kind, ref, at):
    stored = copy.deepcopy(payload)
    stored.pop('id', None)
    opaque_data = {'payload': stored}
    if metadata:
        opaque_data['metadata'] = copy.deepcopy(metadata)
    return (n.Entry(
        body=n.SessionContext(
            kind=kind,
            text=None,
            opaque=ctx.opaque(STRUCTURAL_CONTEXT_FORMAT, opaque_data),
        ),
        role='harness',
        ref=ref,
        at=at,
    ),)


def read(row, *, ctx, label, source, previous=None, following=None) -> tuple[n.Entry, ...]:
    """Read one native Codex rollout row into normalized conversational entries.

    Returns an empty tuple for tool items, compaction rows, lifecycle/UI echoes,
    turn metadata and standalone inter_agent_communication_metadata rows.
    """
    del following
    if not isinstance(row, dict):
        return ()
    payload = row.get('payload')
    if not isinstance(payload, dict):
        return ()
    metadata = mapping(row.get('metadata'))
    if label == 'compaction' or metadata.get('compaction_output') is True:
        return ()

    outer = row.get('type')
    inner = payload.get('type')
    at = string(row.get('timestamp'))
    ref = string(payload.get('id')) if outer in ('response_item', 'inter_agent_communication') else None

    if outer == 'inter_agent_communication_metadata':
        return ()

    if outer == 'inter_agent_communication':
        return _read_agent_communication(payload, ctx=ctx, label=label, previous=previous, ref=ref, at=at,
                                         legacy_outer=True)

    if outer == 'realtime_item':
        rebuilt = messages.realtime_input(payload)
        if rebuilt is None:
            return ()
        return _emit_user_prompt(
            rebuilt['content'], ctx=ctx, label=label or 'prompt', source=source,
            ref=string(rebuilt.get('id')), at=at,
        )

    if outer != 'response_item':
        return ()

    if inner in _NON_CONVERSATION_RESPONSE_TYPES:
        return ()

    if inner == 'agent_message':
        return _read_agent_communication(payload, ctx=ctx, label=label, previous=previous, ref=ref, at=at)

    if inner == 'reasoning':
        return _read_reasoning(payload, ctx=ctx, ref=ref, at=at)

    if inner == 'additional_tools':
        return _read_structural_context(payload, metadata, ctx=ctx, kind='tools', ref=ref, at=at)

    if inner == 'configuration_update':
        return _read_structural_context(payload, metadata, ctx=ctx, kind='configuration_update', ref=ref, at=at)

    if inner == 'message':
        role = payload.get('role')
        if role == 'assistant':
            return _read_assistant_message(payload, metadata, ctx=ctx, ref=ref, at=at)
        if role == 'user':
            return _read_user_message(payload, metadata, ctx=ctx, label=label, source=source, ref=ref, at=at)
        if role in ('developer', 'system'):
            return _read_developer_or_system_message(payload, metadata, ctx=ctx, role=role, label=label, ref=ref, at=at)

    return ()


def _parts_to_plain_text(parts, *, ctx, context_label):
    chunks = []
    for part in parts:
        if isinstance(part, n.TextPart):
            chunks.append(part.text)
        elif isinstance(part, n.OpaquePayload):
            ctx.lost.append(f'Omitted opaque payload in {context_label} because target provenance did not match')
            chunks.append(_UNAVAILABLE_AGENT_TEXT)
        else:
            mime = getattr(part, 'mime_type', None) or 'application/octet-stream'
            path = getattr(part, 'path', None) or getattr(part, 'name', None) or getattr(part, 'uri', None)
            missing = bool(getattr(part, 'missing', False))
            ctx.lost.append(f'Omitted non-text {part.kind} part in {context_label} for Codex')
            chunks.append(media.omission_text(mime, path=path, missing=missing))
    return '\n'.join(chunks)


def _write_prompt(entry, *, ctx):
    body = entry.body
    if body.reply_to is not None:
        answer = body.answer if body.answer is not None else _parts_to_plain_text(body.parts, ctx=ctx, context_label='async reply')
        payload = messages.question_reply(
            body.reply_to, body.question or '', answer, item_id=ctx.new_id(), turn_id=ctx.turn_id,
        )
        item = messages.message_item(payload, item_id=ctx.new_id())
        rows = [{'type': 'response_item', 'payload': payload}]
        if item is not None:
            rows.append(_display_row(item))
        return tuple(rows)

    content = media.write_parts(body.parts, ctx=ctx, tagged=True, allow_media=True, allow_encrypted=False)
    if not content:
        content = [{'type': 'input_text', 'text': ''}]
    payload = messages.message('user', content, item_id=ctx.new_id(), turn_id=ctx.turn_id)
    item = messages.message_item(payload, item_id=ctx.new_id())
    rows = [{'type': 'response_item', 'payload': payload}]
    if item is not None:
        rows.append(_display_row(item))
    return tuple(rows)


def _write_text(entry, *, ctx):
    body = entry.body
    role = entry.role or 'assistant'
    if role == 'user':
        content = media.write_parts(body.parts, ctx=ctx, tagged=True, allow_media=True, allow_encrypted=False)
        if not content:
            content = [{'type': 'input_text', 'text': ''}]
        payload = messages.message('user', content, item_id=ctx.new_id(), turn_id=ctx.turn_id)
        item = messages.message_item(payload, item_id=ctx.new_id())
        rows = [{'type': 'response_item', 'payload': payload}]
        if item is not None:
            rows.append(_display_row(item))
        return tuple(rows)
    if role == 'harness':
        content = media.write_parts(body.parts, ctx=ctx, tagged=False, allow_media=True, allow_encrypted=False)
        if not content:
            return ()
        annotations = [('harness.note', {'type': 'harness', 'hook': False})] * len(content)
        payload = messages.message('developer', content, item_id=ctx.new_id(), turn_id=ctx.turn_id,
                                   annotations=annotations)
        return ({'type': 'response_item', 'payload': payload},)

    # Assistant text. ResponseItem::Message only permits text/image/audio ContentItem variants.
    native_data = _decode_json(entry.native) if _is_codex_payload(entry.native, MESSAGE_NATIVE_FORMAT) else None
    output_meta = native_data.get('output_meta') if native_data else None
    content = []
    for index, part in enumerate(body.parts):
        for block in media.write_parts((part,), ctx=ctx, tagged=False, allow_media=False, allow_encrypted=False):
            if block.get('type') == 'input_text' and isinstance(block.get('text'), str):
                out = {'type': 'output_text', 'text': block['text']}
                if isinstance(output_meta, list) and len(output_meta) == len(body.parts):
                    extra = output_meta[index]
                    if isinstance(extra, dict):
                        if 'annotations' in extra:
                            out['annotations'] = copy.deepcopy(extra['annotations'])
                        if 'logprobs' in extra:
                            out['logprobs'] = copy.deepcopy(extra['logprobs'])
                content.append(out)
    if not content:
        return ()
    phase = entry.phase
    if phase is not None and phase not in _VALID_PHASES:
        ctx.lost.append(f'Dropped unsupported Codex assistant phase {phase!r}')
        phase = None
    payload = messages.message('assistant', content, item_id=ctx.new_id(), turn_id=ctx.turn_id, phase=phase)
    if native_data:
        if isinstance(native_data.get('status'), str):
            payload['status'] = native_data['status']
        if isinstance(native_data.get('encrypted_content'), str):
            if ctx.matches(entry.native, model=True):
                payload['encrypted_content'] = native_data['encrypted_content']
            else:
                ctx.lost.append('Omitted encrypted assistant message payload because target provenance did not match')
    item = messages.message_item(payload, item_id=ctx.new_id())
    rows = [{'type': 'response_item', 'payload': payload}]
    if item is not None:
        rows.append(_display_row(item))
    return tuple(rows)


def _write_thinking(entry, *, ctx):
    body = entry.body
    if body.opaque is not None:
        if body.opaque.format == REASONING_FORMAT and ctx.matches(body.opaque):
            decoded = _decode_json(body.opaque)
            if decoded is not None and isinstance(decoded.get('encrypted_content'), str):
                summary = decoded.get('summary') if isinstance(decoded.get('summary'), list) else []
                payload = {
                    'type': 'reasoning',
                    'id': ctx.new_id(),
                    'summary': copy.deepcopy(summary),
                    'encrypted_content': decoded['encrypted_content'],
                }
                if isinstance(decoded.get('content'), list) and decoded['content']:
                    payload['content'] = copy.deepcopy(decoded['content'])
                item = messages.message_item(payload, item_id=ctx.new_id())
                return ({'type': 'response_item', 'payload': payload}, _display_row(item))
        ctx.lost.append('Omitted opaque thinking payload because its format, harness, account or provider could not be verified')

    # Unencrypted same-harness, same-model Codex reasoning (e.g. local/open model).
    target_model = ctx.model or (ctx.target.model if ctx.target is not None else None)
    if (body.opaque is None and _is_codex_payload(entry.native, REASONING_PLAIN_FORMAT)
            and target_model and entry.native.model == target_model):
        decoded = _decode_json(entry.native)
        if decoded is not None:
            summary = decoded.get('summary') if isinstance(decoded.get('summary'), list) else []
            payload = {'type': 'reasoning', 'id': ctx.new_id(), 'summary': copy.deepcopy(summary)}
            if isinstance(decoded.get('content'), list) and decoded['content']:
                payload['content'] = copy.deepcopy(decoded['content'])
            item = messages.message_item(payload, item_id=ctx.new_id())
            return ({'type': 'response_item', 'payload': payload}, _display_row(item))

    # Never send foreign or mismatched thinking to Codex's model; show readable text in UI only.
    if body.text:
        item = {'type': 'Reasoning', 'id': ctx.new_id(), 'summary_text': [body.text], 'raw_content': []}
        return (_display_row(item),)
    if body.redacted and body.opaque is None:
        ctx.lost.append('Omitted redacted thinking without readable text')
    return ()


def _write_user_command(entry, *, ctx):
    body = entry.body
    if not body.expansion:
        if body.model_saw:
            ctx.lost.append('Omitted a model-visible command without its expansion')
        return ()
    payload = messages.message('user', [{'type': 'input_text', 'text': body.expansion}],
                               item_id=ctx.new_id(), turn_id=ctx.turn_id)
    item = messages.message_item(payload, item_id=ctx.new_id())
    rows = [{'type': 'response_item', 'payload': payload}]
    if item is not None:
        rows.append(_display_row(item))
    return tuple(rows)


def _resolve_cwd(working_dir, fallback_cwd):
    if not isinstance(working_dir, str) or not working_dir or '\0' in working_dir:
        return fallback_cwd
    if working_dir.startswith('/') or working_dir.startswith('file:') or re.match(r'^[A-Za-z]:[\\/]', working_dir):
        return working_dir
    if isinstance(fallback_cwd, str) and fallback_cwd.startswith('/'):
        return posixpath.normpath(posixpath.join(fallback_cwd, working_dir))
    return fallback_cwd


def _write_user_shell(entry, *, ctx):
    body = entry.body
    if body.output is not None and body.stderr:
        sep = '' if (not body.output or body.output.endswith('\n')) else '\n'
        combined = body.output + sep + body.stderr
    elif body.output is not None:
        combined = body.output
    else:
        combined = body.stderr or ''

    duration_seconds = None
    if _is_codex_payload(entry.native, USER_SHELL_FORMAT):
        decoded = _decode_json(entry.native)
        if decoded is not None and isinstance(decoded.get('duration_seconds'), (int, float)):
            duration_seconds = float(decoded['duration_seconds'])

    payload = fragments.user_shell(
        body.command, combined, exit_code=body.exit_code, duration_seconds=duration_seconds,
        item_id=ctx.new_id(), turn_id=ctx.turn_id,
    )
    status = 'completed' if body.exit_code in (None, 0) else 'failed'
    duration_ms = round(duration_seconds * 1000) if duration_seconds is not None else None
    item = display.command(
        ctx.new_id(), body.command, cwd=_resolve_cwd(entry.working_dir, ctx.cwd),
        status=status, output=combined, exit_code=body.exit_code,
        duration_ms=duration_ms, source='user_shell',
    )
    return ({'type': 'response_item', 'payload': payload}, _display_row(item))


def _write_session_context(entry, *, ctx):
    body = entry.body
    opaque = body.opaque
    if not _is_codex_payload(opaque):
        return ()
    decoded = _decode_json(opaque)
    if decoded is None:
        ctx.lost.append('Omitted malformed Codex session context payload')
        return ()

    if opaque.format == STRUCTURAL_CONTEXT_FORMAT:
        payload = copy.deepcopy(decoded.get('payload'))
        if not isinstance(payload, dict) or payload.get('type') not in ('additional_tools', 'configuration_update'):
            ctx.lost.append('Omitted invalid Codex structural context payload')
            return ()
        payload.pop('id', None)
        row = {'type': 'response_item', 'payload': payload}
        if isinstance(decoded.get('metadata'), dict):
            row['metadata'] = copy.deepcopy(decoded['metadata'])
        return (row,)

    if opaque.format == MESSAGE_CONTEXT_FORMAT:
        role = decoded.get('role')
        raw_content = decoded.get('content')
        raw_annotations = decoded.get('annotations')
        if role not in ('user', 'developer', 'system'):
            ctx.lost.append('Omitted Codex session context with unsupported role')
            return ()
        if isinstance(raw_content, list) and raw_content:
            invalid = [b for b in raw_content
                       if not isinstance(b, dict) or b.get('type') not in media._VALID_MESSAGE_CONTENT_TYPES]
            if invalid:
                ctx.lost.append('Omitted Codex session context containing non-message content blocks')
                return ()
            content = copy.deepcopy(raw_content)
        elif body.text is not None:
            content = [{'type': 'input_text', 'text': body.text}]
        else:
            return ()
        annotations = None
        if isinstance(raw_annotations, list) and len(raw_annotations) == len(content):
            annotations = [(pair[0], pair[1]) for pair in raw_annotations
                           if isinstance(pair, (list, tuple)) and len(pair) == 2]
            if len(annotations) != len(content):
                annotations = None
        payload = messages.message(role, content, item_id=ctx.new_id(), turn_id=ctx.turn_id, annotations=annotations)
        row = {'type': 'response_item', 'payload': payload}
        if isinstance(decoded.get('metadata'), dict):
            row['metadata'] = copy.deepcopy(decoded['metadata'])
        return (row,)

    return ()


def _write_harness_note(entry, *, ctx):
    body = entry.body
    if _is_codex_payload(entry.native, GOAL_UPDATE_FORMAT):
        decoded = _decode_json(entry.native)
        if decoded is not None:
            objective = decoded.get('objective')
            status = decoded.get('status')
            cleared = bool(decoded.get('cleared'))
            omitted_objective = bool(decoded.get('omitted_objective'))
            if cleared or omitted_objective or objective is not None or status is not None:
                payload = fragments.goal_update(
                    objective=objective,
                    status=status,
                    clear=cleared,
                    omitted_objective=omitted_objective,
                    item_id=ctx.new_id(),
                    turn_id=ctx.turn_id,
                )
                return ({'type': 'response_item', 'payload': payload},)

    if _is_codex_payload(entry.native, MESSAGE_NATIVE_FORMAT):
        decoded = _decode_json(entry.native)
        if decoded is not None and decoded.get('role') in ('developer', 'system', 'user', 'assistant'):
            role = decoded['role']
            if isinstance(decoded.get('raw_text'), str):
                content = [{'type': 'input_text', 'text': decoded['raw_text']}]
            else:
                content = media.write_parts(body.content, ctx=ctx, tagged=False,
                                            allow_media=(role != 'assistant'), allow_encrypted=False)
            if not content:
                return ()
            raw_annotations = decoded.get('annotations')
            annotations = None
            if isinstance(raw_annotations, list) and len(raw_annotations) == len(content):
                annotations = [(pair[0], pair[1]) for pair in raw_annotations
                               if isinstance(pair, (list, tuple)) and len(pair) == 2]
                if len(annotations) != len(content):
                    annotations = None
            if annotations is None:
                annotations = [('harness.note', {'type': 'harness', 'hook': False})] * len(content)
            payload = messages.message(role, content, item_id=ctx.new_id(), turn_id=ctx.turn_id,
                                       annotations=annotations)
            row = {'type': 'response_item', 'payload': payload}
            if isinstance(decoded.get('metadata'), dict):
                row['metadata'] = copy.deepcopy(decoded['metadata'])
            return (row,)

    content = media.write_parts(body.content, ctx=ctx, tagged=False, allow_media=True, allow_encrypted=False)
    if not content:
        if body.event in _GOAL_EVENTS:
            content = [{'type': 'input_text', 'text': _GOAL_EVENT_FALLBACK_TEXT[body.event]}]
        else:
            return ()
    if body.topic == 'hook' or body.event == 'hook':
        kind = 'hooks.additional_context'
        provenance = {'type': 'harness', 'hook': True}
    elif (body.topic == 'goal' or body.event in _GOAL_EVENTS) and body.event in _GOAL_EVENTS:
        kind = f'harness.{body.event}'
        provenance = {'type': 'harness', 'hook': False}
    elif body.topic and re.fullmatch(r'[a-z][a-z0-9_]*', body.topic):
        kind = f'harness.{body.topic}'
        provenance = {'type': 'harness', 'hook': False}
    else:
        kind = 'harness.note'
        provenance = {'type': 'harness', 'hook': False}
    payload = messages.message(
        'developer', content, item_id=ctx.new_id(), turn_id=ctx.turn_id,
        annotations=[(kind, provenance)] * len(content),
    )
    return ({'type': 'response_item', 'payload': payload},)


def _write_task_notice(entry, *, ctx):
    body = entry.body
    if _is_codex_payload(entry.native, SUBAGENT_NOTICE_FORMAT):
        decoded = _decode_json(entry.native)
        if decoded is not None and isinstance(decoded.get('agent'), str) and 'status' in decoded:
            payload = fragments.subagent_notification(
                decoded['agent'], decoded['status'], item_id=ctx.new_id(), turn_id=ctx.turn_id,
            )
            return ({'type': 'response_item', 'payload': payload},)

    if body.task_kind == 'agent' and body.status == 'completed':
        meta = _decode_json(entry.native) if _is_codex_payload(entry.native, AGENT_META_FORMAT) else {}
        meta = meta or {}
        author = meta.get('author') if messages.is_agent_path(meta.get('author')) else _to_agent_path(body.task_id, default='/root/subagent')
        recipient = meta.get('recipient') if messages.is_agent_path(meta.get('recipient')) else '/root'
        namespace = meta.get('namespace') if isinstance(meta.get('namespace'), str) else 'functions'

        encrypted = None
        if len(body.content) == 1 and isinstance(body.content[0], n.OpaquePayload):
            part = body.content[0]
            if part.format == media.ENCRYPTED_CONTENT_FORMAT and ctx.matches(part):
                decoded = _decode_json(part)
                if decoded is not None and isinstance(decoded.get('encrypted_content'), str):
                    encrypted = decoded['encrypted_content']
            if encrypted is None:
                ctx.lost.append('Omitted encrypted subagent answer because target provenance did not match')
                text = body.summary or _UNAVAILABLE_AGENT_TEXT
            else:
                text = ''
        else:
            text = _parts_to_plain_text(body.content, ctx=ctx, context_label='subagent task notice') if body.content else (body.summary or '')
        if body.usage is not None or body.output_path is not None or body.workspace is not None:
            ctx.lost.append('Dropped subagent task metadata (usage/output_path/workspace) not supported in Codex agent messages')

        payload = messages.agent_message(
            author, recipient, text, kind='FINAL_ANSWER', encrypted_content=encrypted,
            namespace=namespace, item_id=ctx.new_id(), turn_id=ctx.turn_id,
        )
        return (
            {'type': 'inter_agent_communication_metadata', 'payload': {'trigger_turn': bool(body.started_turn)}},
            {'type': 'response_item', 'payload': payload},
        )

    # All non-subagent-completion task notices become developer harness notes on Codex.
    if body.usage is not None:
        ctx.lost.append('Omitted task usage from a Codex task notice')
    header_parts = []
    if body.task_kind:
        header_parts.append(f'kind={body.task_kind}')
    if body.task_id:
        header_parts.append(f'id={body.task_id}')
    if body.status:
        header_parts.append(f'status={body.status}')
    header = 'Task notice' + (f' ({", ".join(header_parts)})' if header_parts else '')
    lines = [header]
    if body.summary:
        lines.append(body.summary)
    if body.output_path:
        lines.append(f'Output path: {body.output_path}')
    if body.workspace:
        lines.append(f'Workspace: {body.workspace}')
    content = [{'type': 'input_text', 'text': '\n'.join(lines)}]
    if body.content:
        content.extend(media.write_parts(body.content, ctx=ctx, tagged=False, allow_media=True, allow_encrypted=False))
    annotations = [('task.notice', {'type': 'harness', 'hook': False})] * len(content)
    payload = messages.message('developer', content, item_id=ctx.new_id(), turn_id=ctx.turn_id,
                               annotations=annotations)
    return ({'type': 'response_item', 'payload': payload},)


def _write_agent_message(entry, *, ctx):
    body = entry.body
    meta = _decode_json(entry.native) if _is_codex_payload(entry.native, AGENT_META_FORMAT) else {}
    meta = meta or {}
    author = meta.get('author') if messages.is_agent_path(meta.get('author')) else _to_agent_path(body.sender, default='/root/agent')
    recipient = meta.get('recipient') if messages.is_agent_path(meta.get('recipient')) else _to_agent_path(body.recipient, default='/root')
    kind = meta.get('kind') if meta.get('kind') in ('MESSAGE', 'NEW_TASK', 'FINAL_ANSWER') else (
        'NEW_TASK' if body.started_turn else 'MESSAGE'
    )
    namespace = meta.get('namespace') if isinstance(meta.get('namespace'), str) else 'functions'

    encrypted = None
    if body.opaque is not None:
        if body.opaque.format == AGENT_ENCRYPTED_FORMAT and ctx.matches(body.opaque):
            decoded = _decode_json(body.opaque)
            if decoded is not None and isinstance(decoded.get('encrypted_content'), str):
                encrypted = decoded['encrypted_content']
        if encrypted is None:
            ctx.lost.append('Omitted encrypted agent message content because target provenance did not match')
            text = _parts_to_plain_text(body.content, ctx=ctx, context_label='agent message') if body.content else (
                body.summary or _UNAVAILABLE_AGENT_TEXT
            )
        else:
            text = ''
    else:
        text = _parts_to_plain_text(body.content, ctx=ctx, context_label='agent message')

    payload = messages.agent_message(
        author, recipient, text, kind=kind, encrypted_content=encrypted,
        namespace=namespace, item_id=ctx.new_id(), turn_id=ctx.turn_id,
    )
    return (
        {'type': 'inter_agent_communication_metadata', 'payload': {'trigger_turn': bool(body.started_turn)}},
        {'type': 'response_item', 'payload': payload},
    )


def _write_scheduled_prompt(entry, *, ctx):
    body = entry.body
    if _is_codex_payload(entry.native, HEARTBEAT_FORMAT):
        decoded = _decode_json(entry.native)
        if decoded is not None and isinstance(decoded.get('automation_id'), str) and isinstance(decoded.get('timestamp_iso'), str):
            payload = fragments.heartbeat(
                decoded['automation_id'], decoded['timestamp_iso'], body.prompt,
                item_id=ctx.new_id(), turn_id=ctx.turn_id,
            )
            item = messages.message_item(payload, item_id=ctx.new_id())
            rows = [{'type': 'response_item', 'payload': payload}]
            if item is not None:
                rows.append(_display_row(item))
            return tuple(rows)

    payload = messages.message('user', [{'type': 'input_text', 'text': body.prompt}],
                               item_id=ctx.new_id(), turn_id=ctx.turn_id)
    item = messages.message_item(payload, item_id=ctx.new_id())
    rows = [{'type': 'response_item', 'payload': payload}]
    if item is not None:
        rows.append(_display_row(item))
    return tuple(rows)


def injected_message_part(entry):
    """Only Codex message fragments have native annotations to reassemble."""
    if isinstance(entry.body, n.SessionContext):
        return _is_codex_payload(entry.body.opaque, MESSAGE_CONTEXT_FORMAT)
    return isinstance(entry.body, n.HarnessNote) and _is_codex_payload(entry.native, MESSAGE_NATIVE_FORMAT)


def write(entry, *, ctx) -> tuple[dict, ...]:
    """Write one normalized conversational Entry into Codex rollout row dicts.

    Returns an empty tuple for non-conversational entries (ToolCall, ToolResult,
    Compaction) and for entries that have no Codex representation (e.g. foreign
    SessionContext or screen-only UserCommand).
    """
    if not isinstance(entry, n.Entry):
        raise TypeError(f'Expected normalized Entry, got {type(entry).__name__}')
    body = entry.body
    if isinstance(body, _NON_CONVERSATION_BODIES):
        return ()
    if isinstance(body, n.Prompt):
        return _write_prompt(entry, ctx=ctx)
    if isinstance(body, n.Text):
        return _write_text(entry, ctx=ctx)
    if isinstance(body, n.Thinking):
        return _write_thinking(entry, ctx=ctx)
    if isinstance(body, n.UserCommand):
        return _write_user_command(entry, ctx=ctx)
    if isinstance(body, n.UserShell):
        return _write_user_shell(entry, ctx=ctx)
    if isinstance(body, n.SessionContext):
        return _write_session_context(entry, ctx=ctx)
    if isinstance(body, n.HarnessNote):
        return _write_harness_note(entry, ctx=ctx)
    if isinstance(body, n.TaskNotice):
        return _write_task_notice(entry, ctx=ctx)
    if isinstance(body, n.AgentMessage):
        return _write_agent_message(entry, ctx=ctx)
    if isinstance(body, n.ScheduledPrompt):
        return _write_scheduled_prompt(entry, ctx=ctx)
    raise TypeError(f'Unsupported EntryBody {type(body).__name__}')
