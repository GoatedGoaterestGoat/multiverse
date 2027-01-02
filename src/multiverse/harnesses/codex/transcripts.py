"""Read the checked Codex releases' rollout rows without connecting to a native service.

Only the exact recorded thread and home are searched. Recovery's stronger
absence proof in storage.py is independent of this display reader.
"""
from bisect import bisect_left, bisect_right
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass, fields, replace
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from ..types import (RowFact, TranscriptSource, TranscriptView,
                     TranscriptPositionTip, TranscriptRowsChanged, TurnEnded, TurnJoined, TurnProjection, TurnStarted, normalize_session_id)
from . import transcript_index, transcript_state
from .receipt_events import identifier
from .turn_events import end_ref
from .storage import session_home, _header, _metadata_object, MAX_ENTRIES
from .rollout import open_rollout, preferred, decoder, CompressionUnavailable, MAX_ROWS

BODY_LIMIT = 16 << 20
_indexes = OrderedDict()  # bounded metadata only; never retain row bodies
_last_chain = None
NO_STORAGE = "mv2 has no record of this agent's Codex storage; resume it once"


class Unreadable(ValueError):
    pass


FORK_UNAVAILABLE = "This Codex conversation is a fork of another one. mv2 can't read forks yet."


class _ForkedThread(Unreadable):
    """The child header names a distinct parent outside the recorded thread."""


class _UnwrittenHeader(Unreadable):
    """An exact rollout has no complete first row yet."""


def check(reader):
    if reader is not None:
        reader.check()


def deadline(reader):
    # The provider checks identity before and after each phase. In its local
    # scan loops the deadline needs checking without reopening agent records.
    if reader is not None and time.monotonic() >= getattr(reader, 'deadline', 0):
        reader.check()


def reading_home(session):
    if session.home:
        return session.home if Path(session.home).is_absolute() else None
    own = os.environ.get('MV2_AGENT_DIR')
    if (not own or not session.session_file
            or os.path.realpath(own) != os.path.realpath(Path(session.session_file).parent)):
        return None
    return session_home(os.environ)


def open_regular(path):
    return open_rollout(path)


def rollout_pattern(native_id):
    uuid = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
    return re.compile(r'rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-' + re.escape(native_id)
                      + r'(?:_' + uuid + r')?\.jsonl(?:\.zst)?')


def copies(home, native_id, reader=None):
    """Find exact-thread rollout candidates, including archives."""
    try:
        native_id = normalize_session_id(native_id)
    except (TypeError, ValueError):
        raise Unreadable("No valid Codex session ID recorded") from None
    name = rollout_pattern(native_id)
    roots = [Path(home) / part for part in ('sessions', 'archived_sessions')]
    pending, found, scanned = list(roots), {}, 0
    while pending:
        check(reader)
        directory = pending.pop()
        try:
            if directory.is_symlink():
                raise Unreadable('A Codex sessions directory is linked')
            # Only a missing optional root is empty. An entry disappearing
            # during enumeration leaves the rest of that scan unverified.
            try:
                scan = os.scandir(directory)
            except FileNotFoundError:
                if directory in roots:
                    continue
                raise Unreadable('A Codex sessions directory disappeared') from None
            with scan as entries:
                for entry in entries:
                    check(reader)
                    scanned += 1
                    if scanned > MAX_ENTRIES:
                        raise Unreadable('The Codex rollout scan exceeded its entry limit')
                    path = Path(entry.path)
                    status = path.lstat()
                    mode = status.st_mode
                    if name.fullmatch(entry.name):
                        source = preferred(path)
                        if source != path:
                            status = source.lstat()
                        found[source] = status.st_mtime_ns
                    elif entry.name.startswith('rollout-') and native_id in entry.name:
                        raise Unreadable('An exact-thread Codex rollout has an unsupported name')
                    elif stat.S_ISLNK(mode):
                        raise Unreadable('A Codex sessions entry is linked')
                    elif stat.S_ISDIR(mode):
                        pending.append(path)
        except CompressionUnavailable:
            raise
        except OSError:
            raise Unreadable('Codex rollout storage cannot be read') from None
    return sorted(found, key=lambda path: (found[path], str(path)))


def verify_headers(paths, native_id, reader):
    native_id = normalize_session_id(native_id)
    # A pending header cannot hide contradictory complete identity metadata.
    pending = False
    for path in paths:
        if path.suffix == '.zst':
            decoder()  # Preserve missing-module advice rather than hiding it as bad metadata.
        evidence = _header(path, native_id, budget=lambda: deadline(reader))
        if evidence.state != 'ok':
            if evidence.value != {'header_pending': True}:
                raise Unreadable('The Codex rollout header cannot verify this thread')
            pending = True
    if pending:
        raise _UnwrittenHeader('The Codex rollout header cannot verify this thread')


def mapping(value):
    return value if isinstance(value, dict) else {}


def string(value):
    return value if isinstance(value, str) and value else None


def turn_settings(payload):
    model = payload.get('model')
    effort = payload.get('effort')
    try:
        if (isinstance(model, str) and model.strip() and model.isprintable() and len(model.encode()) <= 4096
                and (effort is None or isinstance(effort, str) and effort.strip() and effort.isprintable()
                     and len(effort.encode()) <= 128)):
            return model, effort
    except UnicodeError:
        pass
    return None, None


@dataclass(frozen=True)
class Entry:
    fact: RowFact
    offset: int
    digest: str
    chain: str
    role: str | None = None
    text_hash: str | None = None
    turn: str | None = None
    rollback: int = 0
    version: str | None = None
    trigger: bool = False
    input_kind: str | None = None
    echo: bool = False
    history_base: bool = False
    native_id: str | None = None
    rollback_boundary: bool | None = False
    trim_context: bool | None = False
    rollback_echo: bool = False
    model_member: bool | None = False
    model: str | None = None
    effort: str | None = None
    review: bool | None = None
    primary: bool | None = None
    ordinal: int | None = None
    legacy: bool = False


@dataclass(frozen=True, kw_only=True)
class CodexFact(RowFact):
    native_turn: str | None
    user_item_id: str | None
    user_item_thread: str | None
    end_identity: str | None


@dataclass(frozen=True, kw_only=True)
class CodexView(TranscriptView):
    native_id: str
    text_hashes: tuple[str | None, ...]


# Codex still reports explicit edges. The stored-turn provenance flag is not part of its saved row format.
_INDEX_FACT = tuple(field.name for field in fields(CodexFact)
                    if field.name not in ('position', 'command', 'args', 'stop', 'ends_turn', 'typed', 'turn_end_state', 'native_turn'))
_INDEX_ENTRY = tuple(field.name for field in fields(Entry)
                     if field.name not in ('fact', 'offset', 'digest', 'chain', 'model', 'effort', 'review', 'primary'))


def encode_entry(item):
    fact = [getattr(item.fact, name) for name in _INDEX_FACT]
    extra = [getattr(item, name) for name in _INDEX_ENTRY]
    if any(isinstance(value, str) and len(value) > transcript_index.MAX_FIELD for value in (*fact, *extra)):
        raise transcript_index.InvalidIndex('Oversized indexed metadata')
    return [item.digest, fact, extra]


def decode_entry(row, previous, suffix=''):
    if not isinstance(row, list) or len(row) != 3:
        raise transcript_index.InvalidIndex('Invalid index row shape')
    digest, fact, extra = row
    if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise transcript_index.InvalidIndex('Invalid row digest')
    if (not isinstance(fact, list) or len(fact) != len(_INDEX_FACT)
            or not isinstance(extra, list) or len(extra) != len(_INDEX_ENTRY)):
        raise transcript_index.InvalidIndex('Invalid row metadata shape')
    if any(isinstance(value, str) and len(value) > transcript_index.MAX_FIELD for value in (*fact, *extra)):
        raise transcript_index.InvalidIndex('Oversized indexed metadata')
    fact, extra = dict(zip(_INDEX_FACT, fact)), dict(zip(_INDEX_ENTRY, extra))
    if (type(fact['size']) is not int or fact['size'] <= 0
            or not all(isinstance(fact[key], str) for key in ('kind', 'label', 'preview'))
            or type(extra['legacy']) is not bool
            or (extra['ordinal'] is not None and type(extra['ordinal']) is not int)
            or len(fact['preview']) > 200 or type(extra['rollback']) is not int or extra['rollback'] < 0
            or any(value is not None and not isinstance(value, str)
                   for key, value in fact.items() if key != 'size')
            or any(value is not None and not isinstance(value, str)
                   for key, value in extra.items() if key in
                   ('role', 'text_hash', 'turn', 'version', 'input_kind', 'native_id'))
            or any(value is not None and type(value) is not bool
                   for key, value in extra.items() if key in
                   ('trigger', 'echo', 'history_base', 'rollback_boundary', 'trim_context', 'rollback_echo', 'model_member'))):
        raise transcript_index.InvalidIndex('Invalid row metadata')
    offset = previous.offset + previous.fact.size if previous else 0
    chain = hashlib.sha256(((previous.chain if previous else '') + ':' + digest).encode()).hexdigest()
    return Entry(fact=CodexFact(position=f"{offset + fact['size']}:{chain}{suffix}", native_turn=extra['turn'], **fact),
                 offset=offset, chain=chain, digest=digest, **extra)


# Codex 0.164.0 core/src/event_mapping.rs and context/contextual_user_message.rs.
# These predicates govern native rollback only; public labels still use provenance.
DEV_CONTEXT_PREFIXES = (
    '<permissions instructions>', 'Approved command prefix saved:', '<model_switch>',
    '<managed_developer_instructions>', '<persistent_mode>', '<apps_instructions>',
    '<collaboration_mode>', '<multi_agent_role>', '<multi_agent_mode>',
    '<environments_instructions>', '<git_attribution>', '<plugins_instructions>',
    '<realtime_conversation>', '<skills_instructions>', '<tools>', '<personality_spec>',
    '<token_budget>', '<context_window>', '<context_window_guidance>', '<rollout_budget>',
)
USER_CONTEXT_PAIRS = (
    ('# AGENTS.md instructions', '</INSTRUCTIONS>'),
    ('<environment_context>', '</environment_context>'),
    ('<agent_message_board_notification>', '</agent_message_board_notification>'),
    ('<skill>', '</skill>'), ('<user_shell_command>', '</user_shell_command>'),
    ('<turn_aborted>', '</turn_aborted>'), ('<subagent_notification>', '</subagent_notification>'),
    ('<recommended_plugins>', '</recommended_plugins>'),
)
ASCII_CASE = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')


def user_context(text):
    trimmed = text.strip()
    folded = trimmed.translate(ASCII_CASE)
    if any(folded.startswith(start.translate(ASCII_CASE)) and folded.endswith(end.translate(ASCII_CASE))
           for start, end in USER_CONTEXT_PAIRS):
        return True
    return (trimmed.startswith('<goal_context>') and trimmed.endswith('</goal_context>')
            or re.fullmatch(r'<external_([^>]*)>.*</external_\1>', trimmed, re.DOTALL) is not None
            or re.fullmatch(r'<codex_internal_context source="[a-z][a-z0-9_]*">.*</codex_internal_context>', trimmed, re.DOTALL) is not None
            or trimmed.startswith('Warning: The maximum number of unified exec processes you can keep open is')
            or trimmed.startswith('Warning: Your account was flagged for potentially high-risk cyber activity')
            or trimmed.startswith('Warning: apply_patch was requested via ')
            and trimmed.endswith('Use the apply_patch tool instead of exec_command.'))


def clear_ordinary_text(content):
    """An older echo cannot settle unknown contextual/summary-looking input."""
    return isinstance(content, list) and bool(content) and all(
        isinstance(block, dict) and block.get('type') == 'input_text' and isinstance(block.get('text'), str)
        and not block['text'].lstrip().startswith((
            '<', '# AGENTS.md instructions',
            'Another language model started to solve this problem and produced a summary'))
        for block in content)


def context_update(role, content, input_kind):
    """Known pre-input context, known barrier, or None where trimming cannot be proved."""
    if role not in ('developer', 'user'):
        return False
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict):
            return None
        kind = block.get('type')
        if kind in ('input_text', 'output_text'):
            if not isinstance(block.get('text'), str):
                return None
        elif kind == 'input_image':
            if not any(isinstance(block.get(key), str) for key in ('image_url', 'file_id')):
                return None
        elif kind == 'input_audio':
            if not isinstance(block.get('audio_url'), str):
                return None
        else:
            return None
    texts = [block['text'] for block in content if block.get('type') == 'input_text']
    if role == 'developer':
        return any(text.lstrip().translate(ASCII_CASE).startswith(prefix.translate(ASCII_CASE))
                   for text in texts for prefix in DEV_CONTEXT_PREFIXES)
    if any(user_context(text) for text in texts):
        return True
    # Unknown/dynamic user fragments need the native parser. Proven ordinary
    # input can stop trimming; an older input may gain that proof from its echo.
    ordinary = content and all(block.get('type') != 'input_text' or clear_ordinary_text([block]) for block in content)
    return False if input_kind == 'user' and ordinary else None


def checkpoint_context(payload):
    """A raw compaction row cannot expose only part of its replacement history."""
    replacement = payload.get('replacement_history')
    if replacement is None:
        return False  # Legacy compaction ends with its non-contextual summary.
    if not isinstance(replacement, list) or not replacement:
        return None
    metadata = payload.get('replacement_history_metadata')
    if metadata is not None and (not isinstance(metadata, list) or len(metadata) != len(replacement)):
        return None
    last = None
    for index in range(len(replacement) - 1, -1, -1):
        candidate = mapping(replacement[index])
        member = model_member('response_item', string(candidate.get('type')), string(candidate.get('role')),
                              mapping(metadata[index]) if metadata is not None else {})
        if member is None:
            return None
        if member:
            last = candidate
            break
    if last is None:
        return None
    if last.get('type') == 'message':
        parts = mapping(last.get('internal_chat_message_metadata_passthrough')).get('content_item_metadata')
        ordinary = (isinstance(parts, list) and parts and isinstance(last.get('content'), list)
                    and len(parts) == len(last['content']) and all(
                        mapping(mapping(part).get('provenance')).get('type') == 'user' for part in parts))
        status = context_update(last.get('role'), last.get('content'), 'user' if ordinary else None)
        return False if status is False else None
    if last.get('type') in ('agent_message', 'reasoning', 'function_call', 'function_call_output',
                            'custom_tool_call', 'custom_tool_call_output', 'local_shell_call',
                            'tool_search_call', 'tool_search_output', 'web_search_call', 'image_generation_call'):
        return False
    return None


def model_member(outer, inner, role, metadata):
    """Codex 0.164.0 history.rs is_api_message, separate from stored-row labels."""
    if outer in ('compacted', 'inter_agent_communication'):
        return True
    if outer != 'response_item':
        return None if outer == 'unreadable' else False
    if inner == 'message':
        return role != 'system' if role is not None else None
    if inner == 'configuration_update':
        authored = metadata.get('harness_authored_configuration', False)
        return authored if type(authored) is bool else None
    if inner in ('additional_tools', 'agent_message', 'function_call_output', 'function_call',
                 'tool_search_call', 'tool_search_output', 'custom_tool_call', 'custom_tool_call_output',
                 'local_shell_call', 'reasoning', 'web_search_call', 'image_generation_call',
                 'compaction', 'context_compaction'):
        return True
    # Unknown named variants deserialize to native Other; missing type is damage.
    return False if inner is not None else None


def row_value(line):
    """Every identity record uses the header's strict duplicate-key interpretation."""
    try:
        return json.loads(line, object_pairs_hook=_metadata_object)
    except (ValueError, RecursionError):
        root_types = ()
        def recover(pairs):
            nonlocal root_types
            # Object hooks run inside-out; for a top-level object this ends
            # with every root type value, including one hidden by a duplicate.
            root_types = tuple(value for key, value in pairs if key == 'type')
            return dict(pairs)
        try:
            value = json.loads(line, object_pairs_hook=recover)
        except (ValueError, RecursionError):
            return None
        if isinstance(value, dict) and 'session_meta' in root_types:
            # Preserve identity-bearing classification with no usable ID, so
            # verify_thread refuses it instead of treating it as generic damage.
            return {'type': 'session_meta', 'payload': {}}
        return None  # Ambiguous non-identity fields cannot prove native history facts.


def entry(line, offset, previous, suffix=''):
    digest = hashlib.sha256(line).hexdigest()
    chain = hashlib.sha256((previous + ':' + digest).encode()).hexdigest()
    row = mapping(row_value(line))
    payload = mapping(row.get('payload'))
    outer, inner = string(row.get('type')) or 'unreadable', string(payload.get('type'))
    kind = outer + ('/' + inner if inner else '')
    role = string(payload.get('role'))
    content = payload.get('content')
    text = '\n'.join(block['text'] for block in content if isinstance(block, dict)
                     and isinstance(block.get('text'), str)) if isinstance(content, list) else ''
    if outer == 'event_msg' and inner == 'user_message':
        text = payload.get('message') if isinstance(payload.get('message'), str) else ''
    passthrough = mapping(payload.get('internal_chat_message_metadata_passthrough'))
    parts = passthrough.get('content_item_metadata')
    provenance = [mapping(mapping(part).get('provenance')).get('type') for part in parts] if isinstance(parts, list) else []
    metadata = mapping(row.get('metadata'))
    input_kind = ('user' if 'user' in provenance else 'injected' if provenance and all(
        value in ('harness', 'skills', 'agents_md', 'developer_instructions', 'tool') for value in provenance) else None)
    rollback_boundary = False
    if outer == 'response_item' and inner == 'message' and role == 'user':
        complete = (isinstance(content, list) and bool(content) and isinstance(parts, list)
                    and len(parts) == len(content) and all(value in (
                        'user', 'harness', 'skills', 'agents_md', 'developer_instructions', 'tool')
                        for value in provenance))
        rollback_boundary = (True if all(value == 'user' for value in provenance) else
                             False if 'user' not in provenance else None) if complete else None
    elif outer == 'inter_agent_communication' or outer == 'response_item' and inner == 'agent_message':
        rollback_boundary = True
    elif outer == 'response_item' and inner == 'message' and role == 'assistant' and isinstance(content, list) and len(content) == 1:
        try:
            legacy = json.loads(text)
        except (ValueError, RecursionError):
            legacy = None
        if isinstance(legacy, dict) and {'author', 'recipient', 'content', 'trigger_turn'} <= legacy.keys():
            # Older structured assistant instructions need native AgentPath and
            # payload parsing; refuse rollback rather than treating them as prose.
            rollback_boundary = None
    elif outer == 'unreadable':
        rollback_boundary = None
    if metadata.get('compaction_output') is True:
        rollback_boundary = False
    trim_context = (context_update(role, content, input_kind) if outer == 'response_item' and inner == 'message'
                    else checkpoint_context(payload) if outer == 'compacted' else False)
    if role == 'user':
        if trim_context is True:
            rollback_boundary = False
        elif trim_context is None:
            rollback_boundary = None
    if metadata.get('inherited_user_message') is True:
        input_kind = 'injected'
    completed_item = mapping(payload.get('item'))
    echo = outer == 'event_msg' and (inner == 'user_message' or inner == 'item_completed'
                                                   and completed_item.get('type') == 'UserMessage')
    if echo and inner == 'item_completed':
        content = completed_item.get('content')
        text = '\n'.join(block['text'] for block in content if isinstance(block, dict)
                         and isinstance(block.get('text'), str)) if isinstance(content, list) else ''
    label = 'meta'
    if outer == 'compacted':
        label = 'compaction'
    elif outer == 'inter_agent_communication':
        label = 'prompt' if payload.get('trigger_turn') is True else 'mid_turn'
        text = payload.get('content') if isinstance(payload.get('content'), str) else ''
    elif outer == 'response_item':
        if inner == 'additional_tools':
            label = 'injected'
        elif inner in ('compaction', 'context_compaction', 'compaction_trigger'):
            label = 'compaction'
        elif inner == 'message':
            label = 'response' if role == 'assistant' else 'injected'
        elif inner in ('function_call_output', 'custom_tool_call_output', 'local_shell_call_output',
                        'tool_search_output', 'computer_call_output'):
            label = 'tool_result'
        elif inner in ('reasoning', 'function_call', 'custom_tool_call', 'local_shell_call',
                        'web_search_call', 'computer_call', 'image_generation_call', 'tool_search_call', 'agent_message'):
            label = 'response'
    elif outer == 'event_msg' and inner == 'turn_aborted':
        label = 'injected'
    if metadata.get('compaction_output') is True:
        label = 'compaction'
    member = model_member(outer, inner, role, metadata)
    if member is None:
        rollback_boundary = None
    call = string(payload.get('call_id'))
    model, effort = turn_settings(payload) if outer == 'turn_context' else (None, None)
    review = None
    if outer == 'event_msg':
        item_type = mapping(payload.get('item')).get('type') if inner in ('item_started', 'item_completed') else None
        if inner == 'entered_review_mode' or item_type == 'EnteredReviewMode':
            review = True
        elif inner == 'exited_review_mode' or item_type == 'ExitedReviewMode':
            review = False
    primary = None
    if outer == 'session_meta':
        primary = (payload.get('source') in (None, 'cli', 'vscode', 'exec', 'mcp')
                   and payload.get('thread_source') in (None, 'user'))
    native_turn = string(payload.get('turn_id')) or string(passthrough.get('turn_id'))
    user_item = echo and inner == 'item_completed'
    user_item_id, user_item_thread = completed_item.get('id'), payload.get('thread_id')
    terminal = outer == 'event_msg' and inner in ('task_complete', 'turn_complete', 'turn_aborted')
    fact = CodexFact(position=f'{offset + len(line)}:{chain}{suffix}', ref=string(payload.get('id'))
                     if outer in ('response_item', 'inter_agent_communication') else None,
                     kind=kind, label=label, source='peer' if outer == 'inter_agent_communication' else None,
                     call_id=call, at=string(row.get('timestamp')), size=len(line),
                     preview=text[:200] if label == 'prompt' or (
                         outer == 'response_item' and inner == 'message' and role == 'user'
                         and input_kind != 'injected' and label != 'compaction') else '',
                     native_turn=native_turn,
                     user_item_id=user_item_id if user_item and identifier(user_item_id) else None,
                     user_item_thread=user_item_thread if user_item and identifier(user_item_thread) else None,
                     end_identity=end_ref(payload.get('completed_at'), payload.get('duration_ms')) if terminal else None)
    rollback = payload.get('num_turns') if outer == 'event_msg' and inner == 'thread_rolled_back' else 0
    plain_text = (isinstance(content, list) and bool(content) and all(
        isinstance(block, dict) and block.get('type') in ('input_text', 'text', 'output_text')
        and isinstance(block.get('text'), str) for block in content))
    if outer == 'event_msg' and inner == 'user_message':
        plain_text = not any(payload.get(key) for key in ('images', 'local_images', 'file_ids', 'audio'))
    # Historical UI echoes flatten media differently from model input. Only
    # plain text can be paired exactly; current provenance covers media inputs.
    text_hash = hashlib.sha256(text.encode()).hexdigest() if text and plain_text else None
    return Entry(fact, offset, digest, chain, role, text_hash,
                 native_turn, rollback if type(rollback) is int and rollback > 0 else 0,
                 string(payload.get('cli_version')) if outer == 'session_meta' else None,
                 payload.get('trigger_turn') is True, input_kind, echo,
                 outer == 'session_meta' and payload.get('history_base') is not None,
                 string(payload.get('id')) if outer == 'session_meta' else None, rollback_boundary, trim_context,
                 clear_ordinary_text(content) if outer == 'response_item' and role == 'user' else False,
                 member, model=model, effort=effort, review=review, primary=primary,
                 ordinal=row.get('ordinal') if type(row.get('ordinal')) is int else None,
                 legacy=outer == 'session_meta' and payload.get('history_mode', 'legacy') == 'legacy')


def signature(status):
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


def verify_thread(entries, native_id):
    try:
        expected = normalize_session_id(native_id)
        if not entries or entries[0].fact.kind.partition('/')[0] != 'session_meta':
            raise Unreadable('The Codex rollout has no identity header')
        for item in entries:
            if item.fact.kind.partition('/')[0] == 'session_meta' and normalize_session_id(item.native_id) != expected:
                raise Unreadable('The Codex rollout changed its native thread')
    except (TypeError, ValueError):
        raise Unreadable('The Codex rollout changed its native thread') from None


def validate_scan(handle, entries, before, reader=None):
    """Never publish a mixed scan; appends are allowed only after an open-file prefix proof."""
    after = signature(os.fstat(handle.fileno()))
    if after != before:
        if getattr(handle, 'compressed', False):
            raise Unreadable('The compressed Codex rollout changed during its metadata scan')
        if not same_file_prefix(before, after):
            raise Unreadable('The Codex rollout changed during its metadata scan')
        try:
            # Use the same open inode, independently of the iterator's buffer.
            with os.fdopen(os.dup(handle.fileno()), 'rb') as proof:
                prove_prefix(proof, entries, len(entries) - 1, reader)
        except TranscriptRowsChanged:
            raise Unreadable('The Codex rollout changed during its metadata scan') from None
        if signature(os.fstat(handle.fileno())) != after:
            raise Unreadable('The Codex rollout changed during prefix validation')
    return after


def read_copy(path, reader=None, *, native_id, index_dir=None):
    check(reader)
    old_signature, old = _indexes.get(path, (None, ()))
    with open_regular(path) as handle:
        compressed = getattr(handle, 'compressed', False)
        if compressed:
            handle.set_check(lambda: deadline(reader))
        status = os.fstat(handle.fileno())
        stamp = signature(status)
        if stamp == old_signature:
            return old, old_signature
        # Qualify paginated positions as we build the facts. The index omits
        # positions, and a rewritten first row can change the history mode.
        physical = ':' + _rollout_id(path, normalize_session_id(native_id))
        suffix = ''

        def header(item):
            nonlocal suffix
            suffix = '' if item.legacy else physical
            if not suffix:
                return item
            return replace(item, fact=replace(item.fact, position=item.fact.position + suffix))

        def decode(row, previous):
            return decode_entry(row, previous, suffix) if previous else header(decode_entry(row, None))

        disk = index_dir is not None
        restored = ()
        remaining = getattr(reader, 'deadline', float('inf')) - time.monotonic()
        if disk and not old and remaining > 1:
            budget = time.monotonic() + min(5, remaining / 4)

            def check_index():
                if time.monotonic() >= budget:
                    raise transcript_index.InvalidIndex('Index read budget expired')

            restored = transcript_index.load(index_dir, path, decode, check_index)
            old = restored
        scan_stamp = stamp
        out, offset, previous = [], 0, ''
        for number, line in enumerate(handle):
            deadline(reader)
            if compressed and number >= MAX_ROWS:
                raise Unreadable('The compressed Codex rollout exceeds its row limit')
            if not line.endswith(b'\n'):
                break
            if (number < len(old) and old[number].offset == offset
                    and old[number].digest == hashlib.sha256(line).hexdigest()):
                item = old[number]
                if not number:
                    suffix = '' if item.legacy else physical
            else:
                old = ()  # Every later position depends on the changed prefix.
                item = entry(line, offset, previous, suffix) if number else header(entry(line, 0, ''))
            out.append(item)
            previous, offset = item.chain, offset + len(line)
        stamp = validate_scan(handle, out, stamp, reader)
    check(reader)
    # A tail appended after iterator EOF may be missing. Keep the initial
    # stamp so the next read indexes it even if the writer stops.
    entries = tuple(out)
    # Keep optional writes out of short turn-edge reads and leave time for
    # the caller to validate and use the resulting view.
    write_deadline = getattr(reader, 'deadline', float('inf')) - 1
    if disk and entries != restored and time.monotonic() < write_deadline:
        verify_thread(entries, native_id)
        if not any(item.history_base for item in entries):
            transcript_index.save(index_dir, path, entries, encode_entry, deadline=write_deadline)
    _indexes[path] = (scan_stamp, entries)
    _indexes.move_to_end(path)
    while len(_indexes) > 32:
        _indexes.popitem(last=False)
    return entries, stamp


@dataclass(frozen=True)
class Segment:
    path: Path
    entries: tuple[Entry, ...]
    stamp: tuple
    selection: str | None = None
    start: int = 0
    cut: int | None = None
    replacement: bool = False
    selected: bool = False


def read_segment(path, native_id, reader, index_dir=None):
    entries, stamp = read_copy(path, reader, index_dir=index_dir, native_id=native_id)
    verify_thread(entries, native_id)
    if any(item.history_base for i, item in enumerate(entries) if i):
        raise Unreadable('Only the first Codex header can reference a parent')
    return Segment(path, entries, stamp)


def verify_copies(segment, paths, native_id, reader):
    """Copies of one physical rollout must agree, even when it has descendants."""
    entries = segment.entries
    for older in paths:
        if older == segment.path:
            continue
        prior, _ = read_copy(older, reader, native_id=native_id)
        verify_thread(prior, native_id)
        if len(prior) > len(entries) or any(a.chain != b.chain for a, b in zip(prior, entries)):
            raise Unreadable('Copies of the Codex rollout disagree')


def active_rollout(session, home, reader):
    check(reader)
    return transcript_state.selected(session, home, lambda: deadline(reader),
                                     deadline=getattr(reader, 'deadline', float('inf')))


def _rollout_id(path, native_id):
    return path.name.removesuffix('.zst').removesuffix('.jsonl').partition('_')[2] or native_id


def parent_position(segment, reader):
    """Read a strict header from the same snapshot, without caching arbitrary header fields."""
    first = segment.entries[0]
    with open_rollout(segment.path, check=lambda: deadline(reader)) as handle:
        line = handle.read(first.fact.size)
    if hashlib.sha256(line).hexdigest() != first.digest:
        raise Unreadable('The Codex header changed')
    payload = mapping(mapping(row_value(line)).get('payload'))
    if payload.get('history_mode') != 'paginated':
        raise Unreadable('Referenced Codex histories must be paginated')
    base = payload.get('history_base')
    if base is None:
        return None
    base = mapping(base)
    parent, end, size = base.get('thread_id'), base.get('end_ordinal_exclusive'), base.get('end_byte_offset')
    if (not isinstance(parent, str) or type(end) is not int or end <= 0
            or type(size) is not int or size <= 0):
        raise Unreadable('Invalid Codex history position')
    # After a revert the logical parent and its physical rollout differ.
    # Only the child's explicit fork cut can confirm that shape without opening the parent.
    fork = payload.get('forked_from_id')
    if fork is not None and first.ordinal == end:
        try:
            child = normalize_session_id(first.native_id)
            logical = normalize_session_id(fork)
            physical = normalize_session_id(parent)
        except ValueError as error:
            raise Unreadable('Invalid Codex fork identity') from error
        cut = payload.get('forked_from_ordinal_exclusive')
        if (logical != child and physical not in (child, _rollout_id(segment.path, child))
                and (physical == logical or type(cut) is int and cut == end)):
            raise _ForkedThread(FORK_UNAVAILABLE)
    return parent, end, size


def verify_lineage(session, home, segments, reader):
    for segment in segments:
        deadline(reader)
        after = signature(preferred(segment.path).lstat())
        if after == segment.stamp:
            continue
        with open_regular(segment.path) as handle:
            if validate_scan(handle, segment.entries, segment.stamp, reader) != after:
                raise Unreadable('Codex history changed during prefix validation')
    if active_rollout(session, home, reader) != segments[-1].selection:
        raise Unreadable('Codex switched rollouts during the read')


def _read_branch(paths, native_id, reader, *, selected=None):
    verify_headers(paths, native_id, reader)
    segment = read_segment(selected or paths[-1], native_id, reader)
    verify_copies(segment, paths, native_id, reader)
    base = parent_position(segment, reader)
    for ordinal, item in enumerate(segment.entries, base[1] if base else 0):
        deadline(reader)
        if item.ordinal != ordinal:
            raise Unreadable('Discontinuous Codex history ordinals')
    check(reader)
    return segment, base


def _end_index(parent, base):
    count = base[1] - parent.entries[0].ordinal
    if not 0 < count <= len(parent.entries):
        raise Unreadable('Invalid Codex ancestor ordinal')
    last = parent.entries[count - 1]
    if last.offset + last.fact.size != base[2]:
        raise Unreadable('Invalid Codex ancestor byte offset')
    return count - 1


def lineage(session, home, paths, reader, active, selected):
    """Verify the selected chain, then retain readable discarded branches."""
    if selected is None:
        raise Unreadable('Active Codex rollout is missing')
    # Only exact-thread candidates can serve as ancestors.
    native_id = session.native_id
    by_id = defaultdict(list)
    for path in paths:
        by_id[_rollout_id(path, native_id)].append(path)

    selected_id = _rollout_id(selected, native_id)
    branches, required = {}, set()
    current = selected_id
    while current is not None:
        check(reader)
        if current in required or current not in by_id:
            raise Unreadable('Missing or cyclic Codex history reference')
        required.add(current)
        segment, base = _read_branch(by_id[current], native_id, reader,
                                     selected=selected if current == selected_id else None)
        branches[current] = segment, base
        current = base[0] if base else None

    optional_rows = 0
    for physical, candidates in sorted(by_id.items(), key=lambda pair: pair[1][-1].name):
        if physical in required or optional_rows >= MAX_ROWS:
            continue
        check(reader)
        try:
            segment, base = _read_branch(candidates, native_id, reader)
        except (OSError, Unreadable):
            continue
        optional_rows += len(segment.entries)
        if optional_rows <= MAX_ROWS:
            branches[physical] = segment, base

    children = defaultdict(list)
    for physical, (segment, base) in sorted(branches.items(), key=lambda pair: pair[1][0].path.name):
        children[base[0] if base else None].append(physical)
    pending = list(reversed(children[None]))
    segments, placed, start = [], {}, 0
    while pending:
        check(reader)
        physical = pending.pop()
        segment, base = branches[physical]
        cut = None
        if base:
            parent = placed[base[0]]
            try:
                cut = parent.start + _end_index(parent, base)
            except Unreadable:
                if physical in required:
                    raise
                continue
        segment = replace(segment, selection=active, start=start, cut=cut,
                          replacement=physical != native_id, selected=physical == selected_id)
        segments.append(segment)
        placed[physical] = segment
        start += len(segment.entries)
        pending.extend(reversed(children[physical]))
    if not required <= placed.keys():
        raise Unreadable('Missing or cyclic Codex history reference')
    verify_lineage(session, home, segments, reader)
    return segments


def replacement_cuts(segments):
    """Map each replacement header to its last retained physical row."""
    return {segment.start: segment.cut for segment in segments if segment.replacement}


def row_identities(segments, native_id, reader):
    """Use physical IDs because a replacement can reuse its ancestor's discarded ordinals."""
    ids, starts = [], {}
    occurrences = Counter()
    for segment in segments:
        physical = _rollout_id(segment.path, native_id)
        starts[physical] = len(ids)
        for item in segment.entries:
            deadline(reader)
            if item.ordinal is not None and not segment.entries[0].legacy:
                identity = f'{physical}:{item.ordinal}'
            else:
                # Legacy items may have neither an ordinal nor a native ID. The
                # occurrence keeps repeated identical lifecycle records distinct.
                key = item.fact.ref or item.digest
                identity = f'{physical}:legacy:{key}:{occurrences[key]}'
                occurrences[key] += 1
            ids.append(identity)
    if len(set(ids)) != len(ids):
        raise TranscriptRowsChanged()
    return tuple(ids), starts


def snapshot(session, home, reader=None, *, index_dir=None):
    paths = copies(home, session.native_id, reader)
    if not paths:
        return (), ()
    single = None
    if len({_rollout_id(path, session.native_id) for path in paths}) == 1:
        verify_headers(paths, session.native_id, reader)
        single = read_segment(paths[-1], session.native_id, reader, index_dir)
        # The native history mode defaults to legacy. Only paginated
        # threads can have a committed replacement missing from this scan.
        if single.entries[0].legacy:
            if single.entries[0].history_base:
                raise Unreadable('No same-thread Codex history base')
            verify_copies(single, paths, session.native_id, reader)
            return (single,), single.entries

    active = active_rollout(session, home, reader)
    selected = next((path for path in paths if str(path).removesuffix('.zst') == active), None)
    if active and selected is None:
        raise Unreadable('Active Codex rollout is missing')
    if single:
        if selected and selected != single.path:
            single = read_segment(selected, session.native_id, reader, index_dir)
        verify_copies(single, paths, session.native_id, reader)
        if active_rollout(session, home, reader) != active:
            raise Unreadable('Codex switched rollouts during the read')
        if single.entries[0].history_base:
            parent_position(single, reader)  # Classify only the selected child's strict header.
            raise Unreadable('No same-thread Codex history base')
        single = replace(single, selection=active, selected=True,
                         replacement=_rollout_id(single.path, session.native_id) != session.native_id)
        segments = (single,)
        return segments, _positions(segments, reader)

    segments = lineage(session, home, paths, reader, active, selected)
    return segments, _positions(segments, reader)


def _positions(segments, reader):
    """Reuse logical positions only after revalidating the physical files and all cuts."""
    global _last_chain
    # Require the same verified physical pieces and cuts, even when a
    # replacement reuses an ordinal or copies the bytes of another segment.
    key = tuple((part.path, part.entries, part.cut) for part in segments)
    cached = _last_chain
    if cached is not None and cached[0] == key:
        check(reader)
        return cached[1]

    # The starting hash is the parent's actual cut, independent of which
    # complete branches happen to precede this file in stored order.
    entries = []
    for segment in segments:
        physical = _rollout_id(segment.path, normalize_session_id(segment.entries[0].native_id))
        if segment.cut is None:
            # _read_branch requires a paginated header for every lineage segment;
            # snapshot returns standalone legacy rollouts before calling _positions.
            entries.extend(segment.entries)
            continue
        parent = entries[segment.cut]
        offset = int(parent.fact.position.partition(':')[0])
        previous = parent.chain
        for item in segment.entries:
            deadline(reader)
            previous = hashlib.sha256((previous + ':' + item.digest).encode()).hexdigest()
            offset += item.fact.size
            fact = replace(item.fact, position=f'{offset}:{previous}:{physical}')
            entries.append(replace(item, fact=fact, chain=previous))
    result = tuple(entries)
    check(reader)
    if len(result) <= MAX_ROWS:
        _last_chain = key, result
    return result


def trim_pre_input_context(entries, history, cut, first_input, native_inputs, reader=None):
    """Mirror trim_pre_turn_context_updates over model items, not rollout bookkeeping."""
    cursor = cut - 1
    while cursor >= first_input:
        check(reader)
        number = history[cursor]
        item = entries[number]
        if item.model_member is None:
            raise Unreadable('Codex model-item membership cannot be established')
        if item.model_member:
            if number in native_inputs:
                break
            if item.trim_context is None:
                raise Unreadable('Codex pre-input context trimming cannot be established')
            if not item.trim_context:
                break
            cut = cursor
        cursor -= 1
    return cut


def _row_facts(entries, reader):
    facts = [item.fact for item in entries]
    segments, segment, active = [], [], None
    # Segment by native turn ID, including repeated starts for a recovered turn.
    for number, item in enumerate(entries):
        deadline(reader)
        if item.fact.kind in ('event_msg/task_started', 'event_msg/turn_started'):
            if item.turn != active and segment:
                segments.append(segment)
                segment = []
            active = item.turn
        segment.append(number)
    if segment:
        segments.append(segment)
    active = None
    native_inputs = {i for i, item in enumerate(entries) if item.rollback_boundary is True}
    uncertain_inputs = {i for i, item in enumerate(entries) if item.rollback_boundary is None}
    for group in segments:
        candidates = [i for i in group if entries[i].fact.kind == 'response_item/message'
                      and entries[i].role == 'user' and entries[i].input_kind != 'injected'
                      and facts[i].label != 'compaction']
        authenticated = {i for i in candidates if entries[i].input_kind == 'user'}
        by_text, echoes = defaultdict(list), defaultdict(lambda: defaultdict(int))
        for i in candidates:
            if entries[i].text_hash:
                by_text[entries[i].text_hash].append(i)
        for number in group:
            deadline(reader)
            item = entries[number]
            if item.echo and item.text_hash:
                echoes[item.text_hash][item.fact.kind] += 1
        for key, matches in by_text.items():
            # With fewer echoes than indistinguishable inputs, no unproven
            # occurrence can be selected safely. Native provenance still stands.
            # Old and new echo formats may describe the same input. Count
            # each stream separately, so mixed formats cannot invent a prompt.
            if max(echoes[key].values(), default=0) >= len(matches):
                authenticated.update(matches)
        native_inputs.update(i for i in authenticated if entries[i].input_kind is None
                             and entries[i].rollback_boundary is None and entries[i].rollback_echo)
        uncertain_inputs.difference_update(native_inputs)
        prompted = False
        for number in group:
            item = entries[number]
            kind = item.fact.kind
            if kind in ('event_msg/task_started', 'event_msg/turn_started'):
                active = item.turn
            if number in authenticated:
                label = 'mid_turn' if prompted else 'prompt'
                facts[number] = replace(facts[number], label=label,
                                        preview=facts[number].preview if label == 'prompt' else '')
                prompted = True
            elif kind == 'inter_agent_communication' and item.trigger:
                prompted = True
            elif (kind == 'response_item/agent_message' and number > 0
                  and entries[number - 1].fact.kind == 'inter_agent_communication_metadata'):
                # Newer Codex writes the turn trigger and the actual model
                # input as a pair. The message still owns the public turn ID.
                trigger = entries[number - 1].trigger
                facts[number] = replace(facts[number], label='prompt' if trigger else 'mid_turn', source='peer')
                prompted = prompted or trigger
            if kind in ('event_msg/task_complete', 'event_msg/turn_complete', 'event_msg/turn_aborted'):
                # Stop hooks can finish after a newer turn starts. Only exact
                # native attribution can finish this segment's current prompt.
                if item.turn is not None and item.turn == active:
                    facts[number] = replace(facts[number], ends_turn=True)
    facts = [replace(fact, preview='') if fact.preview and fact.label not in ('prompt', 'command') else fact for fact in facts]
    return facts, native_inputs, uncertain_inputs


def analyse(entries, tip=None, reader=None):
    facts, native_inputs, uncertain_inputs = _row_facts(entries, reader)
    # Replay rollback markers in stored order. A marker removes the newest N
    # non-contextual input boundaries, including steers within a public turn.
    cutoff = len(entries)
    if tip is not None:
        index = next((i for i, fact in enumerate(facts) if fact.ref == tip), None)
        if index is not None:
            cutoff = index + 1
            # Ref-less rows follow their preceding item, up to a new turn or rollback.
            while cutoff < len(entries):
                following = entries[cutoff]
                if (facts[cutoff].ref is not None or following.rollback
                        or following.fact.kind in ('event_msg/task_started', 'event_msg/turn_started')):
                    break
                cutoff += 1
    history, starts, version = [], [], 0
    for number, item in enumerate(entries[:cutoff]):
        deadline(reader)
        if number in native_inputs:
            start = len(history)
            if (item.fact.kind == 'response_item/agent_message' and history and history[-1] == number - 1
                    and entries[number - 1].fact.kind == 'inter_agent_communication_metadata'):
                start -= 1
            starts.append(start)
        if item.rollback:
            if any(i in uncertain_inputs for i in history):
                raise Unreadable('Codex rollback input boundaries cannot be established')
            count = min(item.rollback, len(starts))
            if count:
                cut = trim_pre_input_context(entries, history, starts[-count], starts[0], native_inputs, reader)
                del history[cut:]
                del starts[-count:]
            version += 1
        history.append(number)
    context = max((n for n, i in enumerate(history) if facts[i].kind == 'compacted'), default=0)
    latest = next((facts[i].ref for i in reversed(history) if facts[i].ref), None)
    return tuple(facts), tuple(history), context, latest, None, version


def _branch_rows(segments, end):
    starts = [segment.start for segment in segments]
    ranges = []
    while end is not None:
        segment = segments[bisect_right(starts, end) - 1]
        ranges.append(range(segment.start, end + 1))
        end = segment.cut
    return tuple(index for indices in reversed(ranges) for index in indices)


def _project_branch(entries, segments, end, tip, reader, *, size):
    indexes = _branch_rows(segments, end)
    if len(indexes) == size:
        return analyse(entries[:size], tip, reader)

    # Facts for discarded physical rows stay addressable. Rebuild the chosen
    # branch in isolation so a sibling's echoes and turn ends cannot influence it.
    facts = [item.fact for item in entries[:size]]
    for segment in segments:
        start = segment.start
        stop = min(start + len(segment.entries), size)
        if start >= stop:
            break
        retained = bisect_left(indexes, stop) - bisect_left(indexes, start)
        if retained < stop - start:
            local, *_ = _row_facts(entries[start:stop], reader)
            facts[start + retained:stop] = local[retained:]
    chosen, history, context, latest, gap, version = analyse(tuple(entries[i] for i in indexes), tip, reader)
    for index, fact in zip(indexes, chosen, strict=True):
        facts[index] = fact
    return tuple(facts), tuple(indexes[i] for i in history), context, latest, gap, version


def analyse_prefix(segments, entries, end, reader=None):
    """Project a branch through its inclusive final physical row."""
    return _project_branch(entries, segments, end, None, reader, size=end + 1)


def _analyse_snapshot(segments, entries, tip, reader):
    if isinstance(tip, TranscriptPositionTip):
        matched = None
        for i, item in enumerate(entries):
            deadline(reader)
            if item.fact.position == tip.position:
                if matched is not None:
                    raise TranscriptRowsChanged()
                matched = i
        if matched is None:
            raise TranscriptRowsChanged()
        return analyse_prefix(segments, entries, matched, reader=reader)

    selected = next((segment for segment in segments if segment.selected), segments[-1])
    if tip is not None:
        found = []
        for segment in segments:
            deadline(reader)
            if any(item.fact.ref == tip for item in segment.entries):
                found.append(segment)
        if len(found) == 1:
            # Prefer the selected history for refs it already contains.
            indices = _branch_rows(segments, selected.start + len(selected.entries) - 1)
            if not any(entries[index].fact.ref == tip for index in indices):
                selected = found[0]
    end = selected.start + len(selected.entries) - 1
    return _project_branch(entries, segments, end, tip, reader, size=len(entries))


def input_links(view, *, reader=None):
    """Yield each history index, its active native turn, and any input proved by this echo."""
    check(reader)
    active = candidate = None
    ambiguous = False
    for index in view.history:
        # This pass only scans pinned metadata. Revalidate the binding on
        # either side without reopening the agent records for every fact.
        deadline(reader)
        fact = view.rows[index]
        chosen = None
        if fact.kind in ('event_msg/task_started', 'event_msg/turn_started'):
            active = fact.native_turn
            candidate, ambiguous = None, False
        elif (active is not None and fact.native_turn in (None, active) and fact.kind == 'response_item/message'
              and fact.label in ('prompt', 'mid_turn')):
            # Do not choose between multiple unclaimed inputs by text.
            ambiguous = candidate is not None
            candidate = index
        elif (candidate is not None and not ambiguous and fact.native_turn == active
              and fact.user_item_thread == view.native_id and fact.user_item_id is not None):
            input_hash, echo_hash = view.text_hashes[candidate], view.text_hashes[index]
            if input_hash is None or echo_hash is None or input_hash == echo_hash:
                chosen, candidate = candidate, None
        yield index, active, chosen
        if fact.ends_turn:
            active = candidate = None
            ambiguous = False
    check(reader)


def delivery_candidates(view, bodies_by_index, *, reader=None):
    """Return possible delivery edges by model input index for core's receipt join.

    The call site supplies all user echoes in this history. No client ID goes into
    the index, and even a unique ID alone never proves delivery by mv2.
    """
    candidates = {}
    identities, attempts = Counter(), Counter()
    for index, active, chosen in input_links(view, reader=reader):
        fact = view.rows[index]
        if fact.user_item_id is None or fact.user_item_thread != view.native_id:
            continue
        identities[fact.native_turn, fact.user_item_id] += 1
        row = bodies_by_index.get(index)
        if not row:
            # An unreadable echo could contain a duplicate attempt.
            return {}
        item = mapping(mapping(row.get('payload')).get('item'))
        client = item.get('client_id')
        if not identifier(client):
            continue
        attempts[client] += 1
        if chosen is None:
            continue
        if view.rows[chosen].label == 'prompt':
            edge = TurnStarted(turn=active, kind='prompt', ref=fact.user_item_id, source='harness', attempt=client)
        else:
            edge = TurnJoined(turn=active, ref=fact.user_item_id, source='harness', attempt=client)
        candidates[chosen] = edge
    return {i: edge for i, edge in candidates.items()
            if identities[edge.turn, edge.ref] == attempts[edge.attempt] == 1}


def project_turn_event(session, view, transition, *, reader=None):
    if (not isinstance(view, CodexView) or view.source.state != 'supported'
            or view.native_id != session.native_id or view.source.home != session.home):
        return TurnProjection()
    anchor = row = None
    anchors = matches = 0
    ending = isinstance(transition, TurnEnded)
    # Check the whole validated history for duplicate identities, with no second
    # rollout read or truncated per-view index that could hide an older match.
    for index, active, chosen in input_links(view, reader=reader):
        fact = view.rows[index]
        if active == transition.turn and fact.native_turn in (None, active) and fact.label in ('prompt', 'command'):
            anchor, anchors = fact.position, anchors + 1
        if transition.ref is None or fact.native_turn != transition.turn:
            continue  # A recovered end cannot borrow the previous occurrence.
        if ending:
            aborted = fact.kind == 'event_msg/turn_aborted'
            if (fact.end_identity == transition.ref
                    and (transition.state == 'unknown' or aborted == (transition.state == 'interrupted'))):
                matches += 1
                if fact.ends_turn:
                    row = fact.position
        elif fact.user_item_thread == session.native_id and fact.user_item_id == transition.ref:
            row = view.rows[chosen].position if chosen is not None else None
            matches += 1
    return TurnProjection(turn_position=anchor if anchors == 1 else None,
                          row_position=row if matches == 1 else None)


def _logical_aliases(facts, reader):
    """Old logical positions resolve only when they name one physical row."""
    aliases = {}
    for i, fact in enumerate(facts):
        deadline(reader)
        logical = fact.position.rsplit(':', 1)[0]
        aliases[logical] = i if logical not in aliases else None
    return tuple((position, index) for position, index in aliases.items() if index is not None)


def empty(state, reason, *, retry=False, native_absent=False):
    source = TranscriptSource(state=state, reason=reason, retry=retry, native_absent=native_absent)
    return TranscriptView(source=source, rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0)


def view(session, *, tip=None, reader=None):
    check(reader)
    if not session.native_id:
        return empty('unavailable', 'No Codex session ID recorded')
    home = reading_home(session)
    if home is None:
        return empty('unavailable', NO_STORAGE)
    try:
        segments, entries = snapshot(session, home, reader, index_dir=transcript_index.location(session))
    except CompressionUnavailable as error:
        return empty('error', str(error))
    except _ForkedThread:
        return empty('unavailable', FORK_UNAVAILABLE)
    except _UnwrittenHeader:
        return empty('error', 'Codex rollout storage cannot be read consistently', retry=True)
    except (Unreadable, OSError):
        return empty('error', 'Codex rollout storage cannot be read consistently')
    if not segments:
        # Only a completed scan with no matching file can justify using a
        # stored generation. A pending header or an unsupported fork cannot.
        return empty('unavailable', 'Codex has not written a rollout for this session yet',
                     retry=True, native_absent=True)
    check(reader)
    try:
        facts, history, context, latest, gap, version = _analyse_snapshot(segments, entries, tip, reader)
        ids, _ = row_identities(segments, session.native_id, reader)
    except TranscriptRowsChanged:
        if isinstance(tip, TranscriptPositionTip):
            raise
        return empty('error', 'Codex rollout row identities are ambiguous')
    except Unreadable:
        return empty('error', 'Codex rollback input boundaries cannot be established')
    check(reader)
    selected = next((segment for segment in segments if segment.selected), segments[-1])
    stored = (range(len(entries)) if len(segments) == 1 else
              _branch_rows(segments, selected.start + len(selected.entries) - 1))
    return CodexView(native_id=session.native_id, source=TranscriptSource(state='supported', home=home, format='codex-jsonl',
                          position_tips=not selected.entries[0].legacy,
                          version=next((entries[i].version for i in reversed(stored) if entries[i].version), None),
                          size=sum(entries[i].fact.size for i in stored),
                          updated_at=next((entries[i].fact.at for i in reversed(stored) if entries[i].fact.at), None)),
                          rows=facts, history=history, context_from=context, tip=latest, gap=gap,
                          position_aliases=_logical_aliases(facts, reader) if not selected.entries[0].legacy else (),
                          row_ids=ids[:len(facts)],
                          history_version=version, text_hashes=tuple(item.text_hash for item in entries[:len(facts)]))


def same_file_prefix(before, after):
    """An open snapshot may grow while its indexed prefix stays addressable."""
    return before[:2] == after[:2] and after[2] >= before[2]


def prove_prefix(handle, entries, last, reader=None):
    """Re-prove indexed bytes on this open file when a concurrent write grew it."""
    handle.seek(0)
    for number in range(last + 1):
        item = entries[number]
        digest, remaining = hashlib.sha256(), item.fact.size
        while remaining:
            deadline(reader)
            chunk = handle.read(min(65536, remaining))
            if not chunk:
                raise TranscriptRowsChanged()
            digest.update(chunk)
            remaining -= len(chunk)
        if digest.hexdigest() != item.digest:
            raise TranscriptRowsChanged()


def read_bodies(segment, start, requests, out, max_bytes, reader, echo_only):
    path, entries, expected = segment.path, segment.entries, segment.stamp
    last = max(number for _, number in requests)
    with open_regular(path) as handle:
        if getattr(handle, 'compressed', False):
            handle.set_check(lambda: deadline(reader))
        stamp = signature(os.fstat(handle.fileno()))
        if (not same_file_prefix(expected, stamp)
                or getattr(handle, 'compressed', False) and stamp != expected):
            raise TranscriptRowsChanged()
        if stamp != expected:
            prove_prefix(handle, entries, last, reader)
        for slot, number in requests:
            if number + start in echo_only:
                deadline(reader)
            else:
                check(reader)
            item = entries[number]
            handle.seek(item.offset)
            line = handle.read(item.fact.size)
            if hashlib.sha256(line).hexdigest() != item.digest:
                raise TranscriptRowsChanged()
            if item.fact.kind == 'unreadable' or item.fact.size > min(max_bytes, BODY_LIMIT):
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                row = None
            if number + start in echo_only and isinstance(row, dict):
                client = mapping(mapping(row.get('payload')).get('item')).get('client_id')
                row = {'payload': {'item': {'client_id': client if identifier(client) else None}}}
            out[slot] = row if isinstance(row, dict) else None
        after = signature(os.fstat(handle.fileno()))
        if after != stamp:
            if getattr(handle, 'compressed', False):
                raise TranscriptRowsChanged()
            prove_prefix(handle, entries, last, reader)
            if not same_file_prefix(stamp, signature(os.fstat(handle.fileno()))):
                raise TranscriptRowsChanged()


def bodies(session, view, indexes, *, max_bytes, reader=None, echo_only=()):
    check(reader)
    home = reading_home(session)
    try:
        segments, entries = snapshot(session, home, reader) if home else ((), ())
        if not segments:
            raise TranscriptRowsChanged()
        starts, offset = [], 0
        for segment in segments:
            starts.append(offset)
            offset += len(segment.entries)
        requests = defaultdict(list)
        out = []
        for number in indexes:
            if (not 0 <= number < min(len(entries), len(view.rows))
                    or entries[number].fact.position != view.rows[number].position):
                raise TranscriptRowsChanged()
            index = bisect_right(starts, number) - 1
            requests[index].append((len(out), number - starts[index]))
            out.append(None)
        for index, batch in requests.items():
            read_bodies(segments[index], starts[index], batch, out, max_bytes, reader, echo_only)
        if len(segments) > 1:
            verify_lineage(session, home, segments, reader)
        elif not entries[0].legacy and active_rollout(session, home, reader) != segments[-1].selection:
            raise TranscriptRowsChanged()
        check(reader)
        return out
    except (OSError, Unreadable):
        raise TranscriptRowsChanged() from None


def readable(session, *, reader=None):
    check(reader)
    home = reading_home(session)
    if not home or not session.native_id:
        return None
    state = view(session, reader=reader).source.state
    return True if state == 'supported' else False if state == 'unavailable' else None
