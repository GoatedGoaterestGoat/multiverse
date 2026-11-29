"""The rows a stored-rows report covers, from the metadata of a proved Claude transcript.

Core derives a harness's turn events from the rows its plugin reports stored (`TurnsStored`): the history rows
after the latest of its own checkpoint, the report's `since` and the row before its `first`, up to its `through`, each with its label and
its turn's first row. A cold read gives them by reading the whole transcript; this gives the same rows from the
saved row index (ROW_STORE) and the rows appended since it was saved, as `turn_projection` proves them, reading only
the columns it needs. The text of a row that names a command, which the index keeps none of, is read from the
transcript at the row's offset, as a view reads it. None whenever the index can't prove the range: core then reads
cold.
"""

import os
import stat
from pathlib import Path

from ..transcript_groups import turn_anchors
from ..types import StoredTurnRange, StoredTurnRow
from . import transcripts as rows
from .turn_projection import _TranscriptChanged, _column, _extension, _proof_and_tail, _saved, _saved_tip

# What a row's facts need from the index besides its ref and label: labelling's own fields, and where it is.
FACTS = ('kind', 'origin', 'mark', 'offset', 'size', 'digest', 'chain')


def stored(session, home, store, after, through, since, check, first=None):
    if store is None:
        return None
    paths = rows.session_transcripts(session.native_id, {'CLAUDE_CONFIG_DIR': home}, (session.workspace,), check=check)
    if len(paths) != 1:
        return None  # the general reader validates copies against one another
    path = Path(paths[0])
    check()
    store_fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        check()
        fd = os.open(rows.row_file(store, path).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=store_fd)
        with os.fdopen(fd, 'rb') as stream:
            return _from_index(stream, path, after, through, since, first, check)
    finally:
        os.close(store_fd)


def _appended(header, tail, check):
    """The rows the proof accepted after the saved prefix: its whole lines, in order."""
    offset, chain, added = header['offset'], header['chain'], []
    for line in tail.splitlines(keepends=True):
        if not line.endswith(b'\n'):
            break  # the public reader does not admit a partial line
        check()
        item = rows.entry(offset, line, chain)
        offset, chain = offset + item.size, item.chain
        added.append(item)
    return added


def _from_index(stream, path, after, through, since, first, check):
    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        return None
    saved = _saved(stream, path, check)
    if saved is None:
        return None
    header, sections, columns = saved
    for attempt in range(2):
        try:
            tail = _proof_and_tail(path, header, check)
            break
        except _TranscriptChanged:
            if attempt == 1:
                return None
    if tail is None or not _extension(stream, header, sections, columns, tail, check):
        return None
    if through is None:
        # A switch's range runs to the conversation's tip: the newest leaf, which the proof found for an append.
        through = columns['tip'] if 'tip' in columns else _saved_tip(stream, header, sections, columns, check)[0]
        if through is None:
            return None
    refs, history, labels, codes = (columns[key] for key in ('ref', 'history', 'label', 'codes'))
    base, count = header['rows'], len(refs)
    added = _appended(header, tail, check)
    if base + len(added) != count:
        return None
    # A ref the range is drawn by must name one row: an ambiguous one can't locate it.
    wanted = {ref for ref in (after, since, first, through) if ref is not None}
    found = {}
    for i, ref in enumerate(refs):
        if ref in wanted:
            found[ref] = i if ref not in found else None
    stop = found.get(through)
    bounds = [found.get(ref) for ref in (after, since) if ref is not None]
    if first is not None:  # inclusive: the range starts at it
        begin = found.get(first)
        bounds.append(None if begin is None else begin - 1)
    if stop is None or None in bounds:
        return None
    start = max(bounds, default=-1)
    if stop < start:
        return StoredTurnRange(through=through, rows=(), stale=True)
    facts = _facts(stream, sections, base, added, range(start + 1, stop + 1), check)

    def label_of(i):
        code = labels[i]
        if type(code) is not int or not 0 <= code < len(codes) or not isinstance(codes[code], str):
            raise ValueError('Invalid saved Claude row label')
        return codes[code]

    tick = rows.ticker(check)
    seen = bytearray(count)

    def ordered():
        for i in history:
            tick()
            if type(i) is not int or not 0 <= i < count or seen[i]:
                raise ValueError('Invalid saved Claude history')
            seen[i] = True
            yield i, label_of(i)

    nearest = _nearest(refs, start, stop)
    out, transcript = [], None
    try:
        for i, label, anchor in turn_anchors(ordered()):
            if not start < i <= stop:
                continue
            item = facts[i]
            names = _names(item, label)
            if names and item.head is None:
                transcript = transcript or rows.open_regular(path)
                item = rows.with_text(transcript, item)
            out.append(StoredTurnRow(
                position=rows.position_of(item), nearest=nearest[i - start - 1], ref=refs[i], label=label,
                anchor=refs[anchor] if anchor is not None else None, typed=rows.typed(item, label),
                names_command=bool(names and rows.command_of(item.head)[0]), ends_turn=rows.ends_turn(item),
                turn_end_state=rows.turn_end_state(item)))
    finally:
        if transcript is not None:
            transcript.close()
    check()
    return StoredTurnRange(through=through, rows=tuple(out))


def _names(item, label):
    # As the adapter's view decides a row names a command: a local command's echo after its caveat is command_output
    # and still names it.
    return label == 'command' or item.mark == 'command-name'


def _facts(stream, sections, base, added, wanted, check):
    """{row: its entry, without text for a saved row}, for the rows in `wanted`."""
    saved = [i for i in wanted if i < base]
    entries, fields = {}, {i: {} for i in saved}
    for name in FACTS if saved else ():
        values = _column(stream, sections, name, base, check)  # one column decoded at a time, dropped once read
        for i in saved:
            fields[i][name] = values[i]
        del values
    for i in saved:
        entries[i] = rows.Entry(**fields[i], head=None)
    for i in wanted:
        if i >= base:
            entries[i] = added[i - base]
    return entries


def _nearest(refs, start, stop):
    """Each row's last native ref at or before it in stored order, as core's view gives it, for rows start+1..stop."""
    previous = next((refs[j] for j in range(start, -1, -1) if refs[j] is not None), None)
    out = []
    for i in range(start + 1, stop + 1):
        previous = refs[i] if refs[i] is not None else previous
        out.append(previous)
    return out
