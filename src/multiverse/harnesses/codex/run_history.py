"""Materialize selected model history as a private native rollout.

The reader already applies rollbacks. Metadata is used for provenance, never
replayed as a second rollback or as saved tool/session configuration.
"""
import base64
from copy import deepcopy
from dataclasses import dataclass, fields, is_dataclass
from itertools import groupby

from ..types import RunFailure, RunImage, RunMessage, RunRow, RunText
from .normalization.rollout import encode, session_header
from .transcripts import mapping, model_member

FORMAT = 'codex-jsonl'


@dataclass(frozen=True)
class Replay:
    content: bytes
    lost: tuple[str, ...]
    accounts: frozenset[str]
    reasoning_accounts: frozenset[str] = frozenset()

    def check_login(self, account):
        """Native account metadata is sufficient; no credential bytes are requested."""
        current = mapping(account.get('workspaceRouting')).get('chatgptAccountId')
        if self.accounts and self.accounts != {current}:
            raise RunFailure('unavailable', 'The copied encrypted history belongs to an unverified or different Codex login')


def _built(message):
    blocks = []
    for block in message.blocks:
        if isinstance(block, RunText):
            blocks.append({'type': 'input_text' if message.role == 'user' else 'output_text', 'text': block.text})
        elif isinstance(block, RunImage) and message.role == 'user':
            blocks.append({'type': 'input_image', 'image_url': 'data:' + block.media_type + ';base64,' +
                           base64.b64encode(block.data).decode('ascii')})
        else:
            raise RunFailure('invalid_request', 'Unsupported Codex message block')
    return {'type': 'message', 'role': message.role, 'content': blocks}


def _encrypted_block(block):
    return isinstance(block, dict) and block.get('type') == 'encrypted_content'


def _encrypted(value):
    """Inspect only protocol fields, never keys inside user JSON or arguments."""
    return isinstance(value, dict) and (
        value.get('encrypted_content') or value.get('encrypted_function_args')
        or any(_encrypted_block(block) for key in ('output', 'content')
               if isinstance(value.get(key), list) for block in value[key]))


def _account_candidates(value):
    """Only a payload with a native encryption marker needs a candidate login."""
    from multiverse.normalized_transcript import OpaquePayload
    if isinstance(value, OpaquePayload):
        if value.harness == 'codex' and value.provider == 'openai' and value.account:
            try:
                data = value.to_json()
            except (ValueError, RecursionError):
                return
            if _encrypted(data) or (value.format == 'codex-compaction' and isinstance(data, list)
                                    and any(_encrypted(pair[1]) for pair in data
                                            if isinstance(pair, list) and len(pair) == 2)):
                yield value.account
    elif isinstance(value, tuple):
        for item in value:
            yield from _account_candidates(item)
    elif is_dataclass(value):
        for field in fields(value):
            yield from _account_candidates(getattr(value, field.name))


class _ConvertedRow(RunRow):
    """The normalizer already checked each payload's model and provider."""


def _expand(messages, model, cwd, drop_private, lost):
    """Convert each contiguous range together before the one-shot declaration scrub."""
    from multiverse.normalized_transcript import Compaction, NormalizedTranscript, Turn
    from . import normalization
    converted = []
    for normalized, group in groupby(messages, lambda m: isinstance(m, Turn)):
        if not normalized:
            converted.extend(group)
            continue
        turns = tuple(group)
        possible = set()
        if not drop_private:
            for turn in turns:
                for entry in turn.entries:
                    if entry.abandoned:
                        continue
                    if isinstance(entry.body, Compaction):
                        possible.clear()
                    possible.update(_account_candidates(entry))
        account = next(iter(possible)) if len(possible) == 1 else None
        history, discarded = normalization.write(NormalizedTranscript(turns=turns), cwd=cwd, model=model,
                                                  settings={}, account=account, private=True)
        lost.update(discarded)
        converted.extend(_ConvertedRow(format=FORMAT, data=row) for row in history.rows)
        # The writer's scope must not authorize a subsequent native fragment.
        converted.append(RunRow(format=FORMAT, data={'type': 'session_meta', 'payload': {}}))
    return converted


def _image_pointers(row):
    images = row.get('images')
    if not isinstance(images, list):
        return ()
    return tuple(pointer for image in images if isinstance(pointer := mapping(image).get('pointer'), str))


def _has_external_image(pointers, prefix):
    return any(pointer.startswith(prefix) and pointer.endswith(('/image_url', '/result')) for pointer in pointers)


def _replay_metadata(metadata, pointers, prefix):
    # A missing optional original must not override the still-inline prepared image.
    if any(pointer.startswith(prefix + 'image_replay_sources/') for pointer in pointers):
        return {key: value for key, value in metadata.items() if key != 'image_replay_sources'}
    return metadata


def session(messages, *, model, session_id, cwd, at, system, own_conversation=False, drop_reasoning=False):
    rows, lost, accounts, reasoning_accounts = [], set(), set(), set()
    writing_model, writing_account = None, None
    built_prefix = False
    external_image = False
    if any(not isinstance(message, (RunMessage, RunRow)) for message in messages):
        messages = _expand(messages, model, cwd, drop_reasoning, lost)

    def protect(value, *, converted):
        if not _encrypted(value) or own_conversation:
            return value
        kind = value.get('type')
        checkpoint = kind in ('compaction', 'context_compaction')
        # A raw native checkpoint has no readable substitute. Normalized
        # checkpoints have a safe alternate copy generated by the writer.
        mandatory = checkpoint and not converted
        verified = isinstance(writing_account, str) and writing_account
        if not converted and (checkpoint or kind in ('reasoning', 'message') and value.get('encrypted_content')):
            verified = verified and writing_model == model
        if verified and (mandatory or not drop_reasoning):
            accounts.add(writing_account)
            if not mandatory:
                reasoning_accounts.add(writing_account)
            return value
        if mandatory:
            raise RunFailure('unavailable', 'Encrypted Codex compaction needs its writing model and login provenance')
        if kind == 'reasoning':
            lost.add('Encrypted reasoning was omitted because its writing model or login was unverified')
            return None
        lost.add('Encrypted Codex content was omitted because its source login was unverified')
        value.pop('encrypted_content', None)
        if value.pop('encrypted_function_args', None):
            value['arguments'] = '{}'
        for key in ('output', 'content'):
            if isinstance(value.get(key), list):
                value[key] = [
                    {'type': 'input_text', 'text': 'Encrypted content unavailable.'} if _encrypted_block(block)
                    else block for block in value[key]]
        return value

    def item(payload, metadata, *, converted):
        if not isinstance(payload, dict) or not isinstance(payload.get('type'), str):
            raise RunFailure('unavailable', 'A copied Codex model item cannot be read')
        kind = payload['type']
        if kind == 'compaction_summary':
            kind = 'compaction'
            payload = {**payload, 'type': kind}
        member = model_member('response_item', kind, payload.get('role'), metadata)
        if member is None:
            raise RunFailure('unavailable', 'A copied Codex model item has unknown history membership')
        if not member:
            return None
        value = deepcopy(payload)
        if kind == 'additional_tools':
            if value.get('tools'):
                lost.add('Historical tool declarations were removed for the tool-free turn')
            return None
        if kind == 'tool_search_output':
            if value.get('tools'):
                lost.add('Historical tool-search declarations were removed for the tool-free turn')
            value['tools'] = []
        return protect(value, converted=converted)

    for message in messages:
        if isinstance(message, RunMessage):
            rows.append({'type': 'response_item', 'payload': _built(message)})
            built_prefix = True
            continue
        if not isinstance(message, RunRow) or message.format != FORMAT or not isinstance(message.data, dict):
            raise RunFailure('invalid_request', 'A native Codex row needs the codex-jsonl format and its body')
        row = message.data
        converted = isinstance(message, _ConvertedRow)
        outer, payload = row.get('type'), mapping(row.get('payload'))
        if outer == 'session_meta':
            writing_account = (payload.get('creator_account_id')
                               if payload.get('model_provider') in (None, 'openai') else None)
            writing_model = None
            continue
        if outer == 'turn_context':
            writing_model = payload.get('model')
            continue
        # Settings events affect the next turn, not the provenance of items
        # still arriving from the current turn. Only turn_context sets it.
        if outer == 'compacted':
            if built_prefix:
                lost.add('Messages before the Codex compaction checkpoint were replaced by its history')
                built_prefix = False
            replacement = payload.get('replacement_history')
            metadata = payload.get('replacement_history_metadata')
            if (not isinstance(replacement, list) or metadata is not None and
                    (not isinstance(metadata, list) or len(metadata) != len(replacement))):
                raise RunFailure('unavailable', 'The Codex compaction does not contain a complete replacement history')
            accounts.clear()
            reasoning_accounts.clear()
            kept, annotations = [], []
            external_image = False
            pointers = _image_pointers(row)
            for index, entry in enumerate(replacement):
                annotation = mapping(metadata[index]) if metadata is not None else {}
                value = item(entry, annotation, converted=converted)
                if value is not None:
                    external_image |= _has_external_image(pointers, f'/payload/replacement_history/{index}/')
                    kept.append(value)
                    annotations.append(_replay_metadata(annotation, pointers, f'/payload/replacement_history_metadata/{index}/'))
            # A checkpoint resets earlier selected history, as native replay does.
            # Reviewer state can contain a second history; it is not this model's
            # conversation and cannot restore tools in the private session.
            rows = [{'type': 'compacted', 'payload': {'message': payload.get('message', ''),
                    'replacement_history': kept, 'replacement_history_metadata': annotations}}]
            continue
        if outer == 'response_item':
            annotation = mapping(row.get('metadata'))
            value = item(payload, annotation, converted=converted)
            if value is not None:
                pointers = _image_pointers(row)
                external_image |= _has_external_image(pointers, '/payload/')
                annotation = _replay_metadata(annotation, pointers, '/metadata/')
                rows.append({'type': 'response_item', 'payload': value, 'metadata': deepcopy(annotation)})
            continue
        if outer == 'inter_agent_communication':
            value = protect(deepcopy(payload), converted=converted)
            if value is not None:
                rows.append({'type': outer, 'payload': value})
            continue
        if model_member(outer, payload.get('type'), payload.get('role'), mapping(row.get('metadata'))) is None:
            raise RunFailure('unavailable', 'A copied Codex row has unknown history membership')
        # UI echoes, rollback markers, world state and dynamic-tool configuration
        # are not model messages. The supplied row order has already selected history.
    if external_image:
        raise RunFailure('unavailable', 'The copied Codex history contains images stored outside its rollout')
    if not rows:
        return Replay(b'', tuple(sorted(lost)), frozenset())
    from .run import catalogue
    header = session_header(session_id, at=at, cwd=cwd, version=catalogue()['codex'],
                            provider='openai', source='exec', system=system)
    content = encode([header, *rows], at=at)
    return Replay(content, tuple(sorted(lost)), frozenset(accounts), frozenset(reasoning_accounts))
