"""Bounded reads from a pinned Codex snapshot and in-memory writes of a fresh rollout."""
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import datetime

from multiverse import normalized_transcript as n

from ...types import (NormalizationOptions, NormalizeReadResult, NormalizeWriteResult, NormalizedFile,
                      TranscriptRowsChanged)
from .. import transcripts
from . import codecs, conversation, media, read, target, writer
from .calls import CallIndex


def options():
    schemas = (n.SCHEMA_VERSION,)
    catalogs = (n.CATALOG_VERSION,)
    return NormalizationOptions(read_schema_versions=schemas, read_catalog_versions=catalogs,
                                write_schema_versions=schemas, write_catalog_versions=catalogs)


def from_normalized(request):
    from .incremental_rows import written_boundary

    environment = request.environment
    if request.home is not None:
        environment = dict(environment, CODEX_HOME=request.home)
    destination = target.resolve(model=request.model, settings=request.settings, environment=environment)
    identity = request.provenance
    account = None
    if identity and identity.provider == destination.provider and identity.model in (None, destination.model):
        account = identity.account
    conversation, handlers = codecs()
    history, lost = writer.build(
        request.transcript, cwd=request.cwd or request.transcript.cwd or '', destination=destination,
        conversation=conversation, handlers=handlers, account=account, native_id=request.native_id,
        created=datetime.fromisoformat(request.now) if request.now is not None else None,
    )
    content = history.content()
    file = NormalizedFile(path=history.path, content=content)
    written = written_boundary(history, content, request.transcript)
    return NormalizeWriteResult(native_id=history.native_id, files=(file,), lost=lost, written=written)


@dataclass(frozen=True, kw_only=True)
class _Selected:
    """Keep the native position private. Only core can issue public cursors."""
    turn: str
    native_row: str | None
    cursor: str | None
    data: dict | None
    ref: str | None
    at: str | None
    label: str
    source: str | None
    stop: str | None
    abandoned: bool
    in_context: bool
    pair_context: dict | None


def _page(request, view):
    """Keep a whole turn even when the first one alone exceeds the page budget."""
    ids, indexes = set(), set()
    for turn in request.turns:
        if not turn.id or turn.id in ids:
            raise ValueError('Codex turn selections need distinct IDs')
        ids.add(turn.id)
        if turn.cursors and len(turn.cursors) != len(turn.row_indexes):
            raise ValueError('Codex row cursors must match the selected rows')
        for i in turn.row_indexes:
            if type(i) is not int or not 0 <= i < len(view.rows) or i in indexes:
                raise ValueError('Invalid row selection for a Codex turn')
            indexes.add(i)
    chosen = []
    remaining = request.max_bytes
    for turn in reversed(request.turns) if request.from_end else request.turns:
        size = sum(view.rows[i].size for i in turn.row_indexes)
        if chosen and size > remaining:
            break
        chosen.append(turn)
        remaining -= size
    if request.from_end:
        chosen.reverse()
    return chosen


def _prefix(view, first):
    """Public turns start at a prompt. Its native start and settings usually precede it."""
    prefix = []
    current = True
    settings = False
    inherited = None
    for pos in range(first - 1, -1, -1):
        i = view.history[pos]
        fact = view.rows[i]
        if fact.ends_turn or fact.label in ('prompt', 'command'):
            current = False
        elif current and fact.kind in ('event_msg/task_started', 'event_msg/turn_started'):
            prefix.append(i)
            current = False
        elif not settings and fact.kind == 'turn_context':
            if current:
                prefix.append(i)
            else:
                inherited = i
            settings = True
        elif pos == first - 1 and fact.kind == 'inter_agent_communication_metadata':
            prefix.append(i)
        if not current and settings:
            break
    return prefix[::-1], inherited


def _counterparts(view, selected):
    """Find the other half on this history, even when a call ID was reused."""
    keys = {view.rows[i].call_id for i in selected if view.rows[i].call_id}
    if not keys or len(selected) == len(view.history):
        return {}

    # Results are decoded in the calling model's context. The answer
    # page can start after a model switch, even for a single call ID.
    settings = {}

    def items():
        latest = None
        for i in view.history:
            fact = view.rows[i]
            if fact.kind == 'turn_context':
                latest = i
            elif fact.call_id in keys and fact.kind.startswith('response_item/'):
                settings[i] = latest
                yield i, fact.kind.removeprefix('response_item/'), fact.call_id

    paired = {}
    for result, call in CallIndex.from_items(items()).owners.items():
        if call in selected and result not in selected:
            paired[result] = None
        elif result in selected and call not in selected:
            paired[call] = settings[call]
    return paired


def _without_media(value):
    """Keep typed metadata and file references, including in checkpoints and script actions."""
    if isinstance(value, (n.ImagePart, n.AudioPart, n.FilePart, n.ResourcePart)):
        if value.data is not None:
            return replace(value, data=None, size_bytes=len(value.data))
    elif isinstance(value, n.SessionContext) and value.opaque:
        # Legacy context may contain untyped media. Never mistake literal
        # data URLs in code samples for these native attachment blocks.
        blob = value.opaque
        if blob.format == conversation.MESSAGE_CONTEXT_FORMAT:
            payload = blob.to_json()
            blocks = payload.get('content') or []
            keep = [i for i, block in enumerate(blocks)
                    if not (isinstance(block, dict) and block.get('type') in ('input_image', 'input_audio')
                            and (block.get('image_url') or block.get('audio_url')))]
            if len(keep) != len(blocks):
                payload['content'] = [blocks[i] for i in keep]
                annotations = payload.get('annotations')
                if isinstance(annotations, list) and len(annotations) == len(blocks):
                    payload['annotations'] = [annotations[i] for i in keep]
                return replace(value, opaque=n.OpaquePayload.from_json(
                    payload, format=blob.format, harness=blob.harness, model=blob.model,
                    account=blob.account, provider=blob.provider))
    elif isinstance(value, tuple):
        return tuple(_without_media(v) for v in value)
    elif is_dataclass(value) and not isinstance(value, n.OpaquePayload):
        changes = {}
        for field in fields(value):
            original = getattr(value, field.name)
            clean = _without_media(original)
            if clean is not original:
                changes[field.name] = clean
        if changes:
            return replace(value, **changes)
    return value


def to_normalized(request, *, reader=None):
    session = request.session
    transcripts.check(reader)
    view = request.view or transcripts.view(session, reader=reader)
    if (not isinstance(view, transcripts.CodexView) or view.source.state != 'supported'
            or view.native_id != session.native_id or view.source.home != transcripts.reading_home(session)):
        raise TranscriptRowsChanged()
    page = _page(request, view)
    positions = {idx: pos for pos, idx in enumerate(view.history)}
    selected = {}
    for turn in page:
        cursors = turn.cursors
        for offset, i in enumerate(turn.row_indexes):
            selected[i] = (turn.id, cursors[offset] if cursors else None)
    first = min((positions[i] for i in selected if i in positions), default=0)
    prefix, inherited = _prefix(view, first)
    paired = _counterparts(view, selected)
    root = view.history[0] if view.history else 0
    needed = {root, *prefix, *selected, *paired}
    needed.update(i for i in paired.values() if i is not None)
    if inherited is not None:
        needed.add(inherited)
    # An attempt must be unique across the pinned history, independent of
    # page size. Discard off-page echo content as each row is read.
    echo_only = {i for i in view.history if i not in needed and view.rows[i].user_item_id is not None
                 and view.rows[i].user_item_thread == view.native_id} if request.delivered_ids else set()
    indexes = sorted(needed | echo_only)
    values = transcripts.bodies(session, view, indexes, max_bytes=transcripts.BODY_LIMIT, reader=reader,
                                echo_only=echo_only)
    bodies = dict(zip(indexes, values))
    header = transcripts.mapping((bodies[root] or {}).get('payload'))
    delivered = set()
    if request.delivered_ids:
        edges = transcripts.delivery_candidates(view, bodies, reader=reader)
        delivered = {i for i, edge in edges.items() if edge.attempt in request.delivered_ids}
    rows = []
    delivery_rows = set()
    for i in sorted((*prefix, *selected, *paired)):
        fact = view.rows[i]
        turn, cursor = selected.get(i, ('preamble', None))
        if i in delivered:
            delivery_rows.add(len(rows))
        settings = None
        if i in paired:
            settings = transcripts.mapping((bodies.get(paired[i]) or {}).get('payload'))
        rows.append(_Selected(turn=turn, pair_context=settings, native_row=view.row_ids[i] if view.row_ids else None,
                              cursor=cursor, data=media.mark_external_images(bodies[i]), ref=fact.ref, at=fact.at,
                              label=fact.label, source=fact.source, stop=fact.stop, abandoned=i not in positions,
                              in_context=positions.get(i, -1) >= view.context_from))
    previous = transcripts.mapping((bodies.get(inherited) or {}).get('payload'))
    transcript = read(rows, header=header, delivery_rows=delivery_rows, account=request.account,
                      turn_kinds={turn.id: turn.kind for turn in page}, inherited=previous,
                      mcp_servers=request.mcp_servers)
    converted = {turn.id: turn for turn in transcript.turns}
    # A page may consist entirely of header or book-keeping rows. Keep the
    # selected turn ID so that core can still advance its paging boundary.
    turns = []
    for group in page:
        turn = converted.get(group.id) or n.Turn(id=group.id, kind=group.kind, source='harness',
                                                source_harness='codex', source_format='codex-jsonl')
        if group.kind == 'preamble' and group.row_indexes:
            # The first row can be a header that emits no entry of its own.
            turn = replace(turn, started_at=view.rows[group.row_indexes[0]].at)
        turns.append(replace(turn, kind=group.kind, in_context=group.in_context))
    result = tuple(turns) if request.include_media else _without_media(tuple(turns))
    transcripts.check(reader)
    return NormalizeReadResult(turns=result, schema_version=transcript.schema_version,
                               catalog_version=transcript.catalog_version, cwd=transcript.cwd,
                               title=transcript.title, system=transcript.system, lost=transcript.lost,
                               truncated_turns=len(page) < len(request.turns))
