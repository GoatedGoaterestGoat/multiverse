"""What the Claude adapter gives core for normalized transcripts (`NormalizerProvider` in harnesses/types.py), built on
the reader and the writer.

A read returns the turns that were asked for, and loads no other rows than theirs. It keeps no state between reads: what
earlier rows say of later ones is in the row index. A write gives one session file.
"""
from dataclasses import fields, is_dataclass, replace
import os
from uuid import UUID, uuid4

from .... import normalized_transcript as nt
from ...transcript_groups import turn_anchors
from ...types import (NormalizationOptions, NormalizedFile, NormalizedWriteBoundary, NormalizeReadResult,
                      NormalizeWriteResult, WrittenRowLink)
from .. import transcripts
from . import writer
from .reader import FORMAT, OPENING, walk
from .rows import encode

OPTIONS = NormalizationOptions(
    read_schema_versions=(nt.SCHEMA_VERSION,), read_catalog_versions=(nt.CATALOG_VERSION,),
    write_schema_versions=(nt.SCHEMA_VERSION,), write_catalog_versions=(nt.CATALOG_VERSION,))


def read(request, items, view, line, check=None):
    """The turns of `request`. `items` are the index entries of the view's rows, and `line(index)` one of their lines."""
    cursors = {index: cursor for each in request.turns for index, cursor in zip(each.row_indexes, each.cursors)}
    began = [None if each.kind == 'preamble' else each.row_indexes[0] for each in request.turns if each.row_indexes]
    made = walk(items, view.history, line, wanted=began, cursors=cursors, delivered=request.delivered_ids,
                launches=request.launch_times, check=check)
    # The reader names a turn by its first row, and core does too unless that row has no ID of its own.
    names = ['preamble' if each.kind == 'preamble' else next(iter(each.refs), None) for each in request.turns]
    found, turns, size, cut = list(zip(request.turns, made.named(names))), [], 0, False
    for each, turn in reversed(found) if request.from_end else found:
        if turn is None:  # rows that have no entry, such as a title's
            turn = nt.Turn(kind=each.kind, source_harness='claude', source_format=FORMAT)
            if each.kind == 'preamble':
                turn = replace(turn, **OPENING, started_at=items[each.row_indexes[0]].at)
        # In context when one of its entries is. Core's word is about the rows: those a compaction kept are, but here their
        # entries are not, since the compaction's own entry holds them.
        turn = replace(turn, id=each.id, in_context=turn.in_context if turn.entries else each.in_context)
        turn = turn if request.include_media else _without_media(turn)
        size += _size(turn)
        if turns and size > request.max_bytes:
            cut = True
            break
        turns.append(turn)
    return NormalizeReadResult(
        turns=tuple(reversed(turns) if request.from_end else turns), truncated_turns=cut, lost=made.ctx.losses(),
        schema_version=nt.SCHEMA_VERSION, catalog_version=nt.CATALOG_VERSION, title=made.title, system=made.system,
        cwd=None if request.partial else made.cwd)


def _without_media(value):
    """The record without the bytes of its media, whose type, size and path stay."""
    if isinstance(value, tuple):
        return tuple(map(_without_media, value))
    if not is_dataclass(value) or isinstance(value, nt.OpaquePayload):
        return value
    if isinstance(getattr(value, 'data', None), bytes):
        return replace(value, data=None, size_bytes=len(value.data))
    changed = {each.name: new for each in fields(value)
               if (new := _without_media(old := getattr(value, each.name))) is not old and new != old}
    return replace(value, **changed) if changed else value


def _size(value):
    """About how many bytes the record holds."""
    if isinstance(value, (str, bytes)):
        return len(value)
    if isinstance(value, dict):
        return sum(len(key) + _size(each) for key, each in value.items())
    if isinstance(value, (tuple, list)):
        return sum(map(_size, value))
    return sum(_size(getattr(value, each.name)) for each in fields(value)) if is_dataclass(value) else 8


def _installed(executable):
    """The version of the Claude at `executable`, as `2.1.358`, or None when it can't be read in time."""
    from .. import claude_version
    found = claude_version(executable, timeout=VERSION_WAIT) if executable else None
    return '.'.join(map(str, found)) if found else None


def _turns(content):
    """The name of each row of a session file: the turn it is in, with the ID and the kind that the transcript view will
    give that turn. Claude's labels decide both: the row that opens a turn is its ID, and the label of that row its kind.
    A message that joined a turn elsewhere can begin one here, and a command that only the screen showed begins none."""
    items, offset, chain = [], 0, ''
    for line in content.splitlines(keepends=True):
        items.append(transcripts.entry(offset, line, chain))
        offset, chain = offset + items[-1].size, items[-1].chain
    labels = transcripts.labels(items)
    return {items[i].ref: {'turn_ref': 'preamble', 'turn_kind': 'preamble'} if anchor is None else {
        'turn_ref': items[anchor].ref, 'turn_kind': labels[anchor][0]} for i, _, anchor in turn_anchors(
            (i, labels[i][0]) for i in transcripts.walk(items, labelled=labels).rows)}


# How long a write waits to learn the installed Claude's version before it goes on without one.
VERSION_WAIT = 2


def write(request, model=None, executable=None):
    """The session file of `request`, for a Claude that runs `model`. `settings` can name the Claude `version` that its
    rows say they are from, and the `memory_dir`, when that isn't Claude's own for the folder. With no `version` it is
    written for `executable`, the Claude the target agent is launched with, when its version can be read."""
    cwd = request.cwd or request.transcript.cwd
    if not cwd:
        raise ValueError('A Claude session needs a folder: pass cwd')
    try:
        native_id = str(UUID(request.native_id)) if request.native_id is not None else str(uuid4())
    except ValueError:
        raise ValueError('A Claude session ID is a UUID') from None
    cwd, settings = os.path.realpath(cwd), request.settings or {}
    folder = f'projects/{transcripts.project_key(cwd)}'
    home = request.home or transcripts.claude_home(request.environment)
    rows, lost, sources = writer.linked(
        request.transcript, cwd=cwd, model=model, session_id=native_id, version=settings.get('version') or _installed(executable),
        now=request.now, memory_dir=settings.get('memory_dir') or os.path.join(home, folder, 'memory'))
    if request.transcript.title:
        rows = [*rows, {'type': 'ai-title', 'aiTitle': request.transcript.title, 'sessionId': native_id}]
    file = NormalizedFile(path=f'{folder}/{native_id}.jsonl', content=encode(rows))
    turns, begun = request.transcript.turns, _turns(file.content)
    links = tuple(WrittenRowLink(native_row=row, **begun.get(row, {}), **({} if source is None else {
        'turn_index': source[0], 'entry_index': source[1], 'kept_index': source[2], 'turn_id': turns[source[0]].id}))
        for row, source in sources)
    return NormalizeWriteResult(native_id=native_id, files=(file,), lost=lost, written=NormalizedWriteBoundary(
        through=links[-1].native_row if links else None, rows=links))
