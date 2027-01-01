"""What a Claude transcript adds to the stored normalized transcript (`IncrementalNormalizerProvider` in
harnesses/types.py).

Core keeps each entry with the row it came from, and asks the transcript view which rows are on the history. So every row
is read once, on a history that has it, also when a rewind has left it since. What it changes in an earlier entry or turn
names it as the cause, and a read of another branch leaves that change out. A result names its call's row, and a read works
out from that which calls are answered. Nothing is told of a row that another session of the conversation has stored, so
what a row says may depend only on it and the rows it hangs on.

One call reads one run: rows that follow each other in the file and share a history. The rows from before it that it goes
on from are read again, and nothing is told of them: the turn at hand, the turns of calls it answers, what a compaction
keeps, and the calls that started schedules and background tasks. So little has to be held between two calls (`state`):
the place in the file, the names of a few rows, and the turns and schedules that were open at the latest compactions.
Claude's clean-up drops the rows from before one, and they can go on after it.

The part that mv2's writer produced is read silently. Its entries are stored as they were first read, and no later row
changes them.
"""
from bisect import bisect_left, bisect_right, insort
from dataclasses import replace
import hashlib
from math import ceil
from weakref import WeakKeyDictionary

from .... import normalized_transcript as nt
from ...transcript_groups import turn_anchors
from ...types import (NormalizedEntryUpdate, NormalizedResultLink, NormalizedRewind, NormalizedRowRecord, NormalizedTurnMeta,
                      NormalizeIncrementalResult)
from .. import transcripts
from .reader import FORMAT, OPENING, STOPPED, Reader, _row, labelled, unanswered

LATEST = 32  # how many rows the state names, to find the place again in a file that Claude rewrote
OPEN = 4  # at how many compactions it says which turns were open: a rewind can go back to before the latest
TITLES = {'custom-title': 'customTitle', 'ai-title': 'aiTitle'}  # the first one found counts
SNAPSHOT, FIRED = 'prompt_snapshot', 'system/scheduled_task_fire'
LINE = 1  # the version of the rules that derive a row's line (the tip fields): up whenever they change
ENDS = ('ended_at', 'end_state', 'end_reason')  # what a written row can say of a turn that mv2 wrote
LATER = (*ENDS, 'model', 'effort', 'usage')  # and a row after the written part, a reply that goes on in it

_known = WeakKeyDictionary()  # the _Rows of a transcript's index


def normalize(request, index, line, check=None):
    """The next run of rows. `index` is the transcript's, read up to date, and `line(item)` gives a row's line."""
    rows = _known.get(index)
    if rows is None or rows.epoch != index.epoch:
        rows = _known[index] = _Rows(index.epoch)
    state = dict(request.state or {})
    current, items = rows.grow(index, check, state.get('open', {})), rows.items
    first, gone, unresolved = _place(rows, state)
    # Claude writes a fork after one of its own compactions from the boundary on, and reads that boundary and the summary it
    # moved otherwise than the original does; a clean-up can leave an original opening with such a boundary too. Such a file
    # shares nothing: its rows are stored as the session's own, and the store offers them to no other session. It is said on
    # every result, also one with nothing new, so a clean-up that brings no new entry still says it.
    opening = next((x for x in items if x.ref and not x.sidechain), None)
    unshared = opening is not None and opening.kind == 'system/compact_boundary' and bool(opening.preserved)

    # The rows that left the history since the store last heard of it, and those that came back.
    told, left = set(state.get('off', ())), [items[i].ref for i in rows.left[:bisect_left(rows.left, first)]]
    went = [*gone, *(ref for ref in left if ref not in told)]
    back = [ref for ref in state.get('off', ()) if rows.refs.get(ref) in current.on]
    if first == len(items) == state.get('count', 0) and not went and not back:
        return NormalizeIncrementalResult(unshared=unshared)

    run, history = _run(rows, current, first, request.max_rows, check)
    named = [i for i in run if items[i].ref]
    known = frozenset() if unshared else request.known_rows
    made = _Run(rows, history, run, written=rows.refs.get(request.written_through, -1), copied=known,
                delivered=request.delivered_ids, launches=request.launch_times)
    made.read(state, line, transcripts.ticker(check) or (lambda: None))
    stop = run[-1] + 1 if run else first
    shared = {ref: None for i in named if (ref := items[i].ref) in known}  # in the order of the file
    more = stop < len(items) or any(i >= first for i in rows.left[:bisect_left(rows.left, stop)])
    rewinds = (NormalizedRewind(off_rows=tuple(went), on_rows=tuple(back), cut_by_row=items[named[0]].ref if named else None,
                                at=items[named[0]].at if named else None),) if went or back else ()
    state |= {'count': stop, 'at': transcripts.position_of(items[stop - 1]) if stop else None, 'latest': rows.latest(stop),
              'off': [*(ref for ref in state.get('off', ()) if ref not in rows.refs), *gone, *left],
              'tracked': [*state.get('tracked', ()), *made.tracked], 'cwd': state.get('cwd') or made.cwd,
              'open': rows.opened({**state.get('open', {}), **made.open})}
    said = {} if more else _envelope(rows, current, state, line)
    # Which turn a shared row stands in is each session's own: the turn of its place on this run's history, which for a branch
    # that a rewind left is that branch. An ID written again off that history has no place there and is left out, so the store
    # keeps that row as this session's own. On a history every row is in a turn or the opening block: none is in no turn.
    local = {}
    for i in named:
        if items[i].ref in shared and i in made.history.on:
            local.setdefault(items[i].ref, made._turn_id(i))
    return NormalizeIncrementalResult(
        rewinds=rewinds, rows=made.records(named), updates=tuple(made.updates), turns=tuple(made.turns),
        matched_rows=tuple(shared), matched_row_turns=local,
        row_order=tuple(items[i].ref for i in named if i > made.written or items[i].ref in shared),
        schema_version=nt.SCHEMA_VERSION, catalog_version=nt.CATALOG_VERSION, gap=current.gap, summary=current.summary,
        lost=made.lost, state=state, has_more=more, unresolved=unresolved,
        written_matched=request.written_through in rows.refs, unshared=unshared, **said)


# The rows of a transcript, and which of them belong together.

class _History:
    """The rows of a history in the order of the file, and those of them that begin a turn.

    `cut`: the row that the file begins with since a clean-up, and the turns that were open there. Each began with a row
    that is gone, and has a number between that of the cut and the one before."""

    def __init__(self, rows, labels, walked=None, cut=None):
        self.rows, self.on, self._labels = rows, frozenset(rows), labels
        self._starts = {kind: [i for i in rows if labels[i].label == kind] for kind in ('prompt', 'command')}
        self.gap, self.summary = (walked.gap, walked.summary) if walked is not None else (None, None)
        self.cut, self.gone = None, {}
        if cut is not None and cut[1] in self.on:
            self.cut = cut[1]
            for place, turn in enumerate(cut[2]['turns']):
                anchor = self.cut - .75 + place / 4 if turn['kind'] in self._starts else None
                self.gone[anchor] = turn
                if anchor is not None:
                    insort(self._starts[turn['kind']], anchor)

    def open(self, i):
        """The last prompt and the last command before row `i`, in their order: `(the row it began with, its kind)`."""
        return sorted((starts[at - 1], kind) for kind, starts in self._starts.items() if (at := bisect_left(starts, i)))

    def anchor(self, i):
        """The row that the turn of row `i` began with, or None: the preamble."""
        label = self._labels[i].label
        return i if label in self._starts else [*turn_anchors(iter([*self.open(i), (i, label)]))][-1][2]

    def began(self, i):
        """The first row there is of the turn of row `i`, or None."""
        anchor = self.anchor(i)
        return None if anchor is None else ceil(anchor)

    def around(self, i):
        """The rows from the last prompt up to row `i` to the next one."""
        prompts = self._starts['prompt']
        at = bisect_right(prompts, i)
        return self.rows[bisect_left(self.rows, prompts[at - 1]) if at else 0:
                         bisect_left(self.rows, prompts[at]) if at < len(prompts) else len(self.rows)]


class _Before:
    """Where a named row is in the file, for the rows before row `i` only: for typed_compact, without copying `refs`."""

    def __init__(self, refs, i):
        self.refs, self.i = refs, i

    def get(self, ref, default=None):
        at = self.refs.get(ref)
        return at if at is not None and at <= self.i else default


class _Rows:
    """What the rows of one transcript say of each other, while the file only grows."""

    def __init__(self, epoch):
        self.epoch, self.items, self.labels, self._state = epoch, [], [], transcripts.LabelState()
        self.refs, self.calls = {}, {}  # a row by its name, and the rows that make a call by its ID
        self.replies = {}  # a reply's ID: the name of its first row
        self.up = []  # the nearest row with calls from each row up its parents, as the walk finds a result's call
        self.named = {name: [] for name in (*TITLES, SNAPSHOT, FIRED, STOPPED)}  # the rows of these kinds
        self.left = []  # the rows that aren't on the current history
        self._keeps = False  # whether one of Claude's own compactions kept rows
        self.cut = None  # the compaction that the file was cleaned up to: its name, its row, what was open there
        self._analysis = self._current = self._branch = self._line = None

    def grow(self, index, check, known):
        """Take in the rows that are new in the index, and return the current history. `known`: what `opened` kept."""
        analysis = transcripts.analyse(index, None, check)
        if analysis is self._analysis:
            return self._current
        self.items = index.entries[:analysis.count]
        tick = transcripts.ticker(check) or (lambda: None)
        for i in range(len(self.labels), len(self.items)):
            tick()
            item = self.items[i]
            if item.ref in known and item.logical not in self.refs:
                self.cut = item.ref, i, known[item.ref]
                self._state.command = known[item.ref]['command']
            self.labels.append(labelled(item, self._state))
            if item.ref and not item.sidechain:
                self.refs[item.ref] = i
            for call in item.calls:
                self.calls.setdefault(call, []).append(i)
            if item.response and item.ref and not item.sidechain:
                self.replies.setdefault(item.response, item.ref)
            named = item.ref and not item.sidechain
            self.up.append(None if not named else i if item.calls else self._up(item.parent, i))
            if (name := item.attachment or item.kind) in self.named:
                self.named[name].append(i)
            self._keeps = self._keeps or bool(item.preserved)
        self._analysis, self._branch, self._line = analysis, None, None
        self._current = self._history(analysis.history.rows, analysis.history)
        self.left = [i for i in self.refs.values() if i not in self._current.on]
        return self._current

    def _up(self, ref, i):
        """The nearest row with calls from row `ref` up its parents, before row `i`, or None."""
        at = self.refs.get(ref)
        return self.up[at] if at is not None and at < i else None

    def line(self, i):
        """What row `i` says of where it stands, from it and the rows before it alone, so it holds once stored (the tip fields): the
        row the walk goes on to, the first row of its reply, the boundary a summary is for, the call a result answers as the walk finds
        it (the nearest above it up its parents, not the latest with its ID); of a boundary, the rows it kept and how, the rows
        "Summarize from here" replaced, and the typed /compact it answers."""
        item = self.items[i]
        boundary = item.kind == 'system/compact_boundary'
        line = {'version': LINE, 'link': item.logical if boundary else item.parent,
                'reply': self.replies.get(item.response) if item.response else None}
        if item.answers:  # a result a compaction took in has no link of its own, so its call is here: the walk's, not the latest
            asked, at, passed = set(item.answers), self._up(item.parent, i), set()
            while at is not None and at not in passed and not asked & set(self.items[at].calls):
                passed.add(at)
                at = self._up(self.items[at].parent, i)
            if at is not None:
                line['call_rows'] = [self.items[at].ref]
        if item.summary:
            link, passed = item.parent, set()
            while (at := self.refs.get(link, i)) < i and self.items[at].kind == 'attachment' and link not in passed:
                passed.add(link)
                link = self.items[at].parent
            if (at := self.refs.get(link, i)) < i and self.items[at].kind == 'system/compact_boundary':
                line['summary_of'] = link
        if boundary:  # the rows up to it only: what comes later doesn't change it (summarized_by reads only those)
            line |= {'kept': list(item.preserved), 'kept_first': bool(item.kept_first), 'from_here': item.summarized is not None,
                     'typed': transcripts.typed_compact(self.items, i, self.labels, _Before(self.refs, i)),
                     'replaced': transcripts.summarized_by(self.items, i, self.labels) if item.summarized is not None else []}
        return line

    def _above(self, i):
        item = self.items[i]
        return self.refs.get(item.logical if item.kind == 'system/compact_boundary' else item.parent)

    def _stem(self):
        """The rows that the latest one of the current history goes on from, as far as they stand in the order of the file.
        A result is mostly beside them: the next row goes on from one of several, or from a prompt typed before it came."""
        if self._line is None:
            at, lowest, passed = self.refs.get(self._analysis.history.tip), len(self.items), set()
            self._line = set()
            while at is not None and at not in passed:
                passed.add(at)
                if at < lowest:
                    lowest = at
                    if at in self._current.on:  # not so where a gap or a compaction cut it off
                        self._line.add(at)
                at = self._above(at)
        return self._line

    def _history(self, rows, walked=None):
        return _History(sorted(rows), self.labels, walked, self.cut)

    def opened(self, known):
        """What was open at the compactions that the file can begin with: where it does now, and the latest."""
        latest = sorted((ref for ref in known if ref in self.refs), key=self.refs.get)[-OPEN:]
        return {ref: each for ref, each in known.items() if ref in latest or self.cut and ref == self.cut[0]}

    def leads(self, i):
        """Whether row `i` is on the histories of later rows alone. A compaction is also on those of the rows it kept."""
        return self.refs.get(self.items[i].ref) == i and self.labels[i].label != 'compaction'

    def latest(self, stop):
        """The names of the last rows before `stop`, back to a compaction: Claude's clean-up drops rows from before one."""
        found = []
        for item in reversed(self.items[:stop]):
            if item.ref in self.refs:
                found.append(item.ref)
            if len(found) == LATEST or item.kind == 'system/compact_boundary':
                break
        return found[::-1]

    def branch(self, first, check):
        """The history of a row that the current one doesn't have: that of the last row that goes on from it."""
        if self._branch is not None and first in self._branch.on:
            return self._branch
        current, after, last = self._current, {self.items[first].ref}, first
        for i in range(first + 1, len(self.items)):
            item = self.items[i]
            if item.ref and i in current.on:
                break
            if item.ref and item.parent in after:
                after.add(item.ref)
                last = i
        at, mine = first, set()  # back to the row that both histories go on from
        while at is not None and at not in self._stem() and at not in mine:
            mine.add(at)
            at = self._above(at)
        if not self._keeps and at is not None and at < min(mine):  # what the two share needs no second walk
            part = [replace(self.items[at], parent=None, logical=None), *self.items[at + 1:last + 1]]
            walked = transcripts.walk(part, self.items[last].ref, self.labels[at:last + 1], check)
            self._branch = self._history([*current.rows[:bisect_left(current.rows, at)], *(at + i for i in walked.rows)])
            if first in self._branch.on:
                return self._branch
        for tip in (last, first):
            walked = transcripts.walk(self.items, self.items[tip].ref, self.labels, check)
            self._branch = self._history(walked.rows)
            if first in self._branch.on:
                break
        return self._branch


def _place(rows, state):
    """`(first, gone, unresolved)`: the first row that is new, the names of rows that Claude has taken back since they were
    read, as it does with those of a reply it gave up, and whether the file has none of the latest rows any more."""
    count = state.get('count', 0)
    if not count or count <= len(rows.items) and transcripts.position_of(rows.items[count - 1]) == state['at']:
        return count, [], False
    found = [rows.refs[ref] for ref in state['latest'] if ref in rows.refs]
    if not found:
        return 0, [], True
    return max(found) + 1, [ref for ref in state['latest'] if ref not in rows.refs and ref not in state['off']], False


def _run(rows, current, first, limit, check):
    """The rows from `first` on that share a history, and that history. A run isn't cut where a compaction stored rows, which
    are all in its one entry. It has at least one row, so a sync always gets on."""
    run, count, history = [], 0, current
    for i in range(first, len(rows.items)):
        if rows.refs.get(rows.items[i].ref) == i:
            if not count:
                history = current if i in current.on else rows.branch(i, check)
            elif i not in history.on or history is not current and i in current.on:
                break
            elif limit is not None and count >= limit and not rows.labels[i].span:
                break
            count += 1
        run.append(i)
    return run, history


def _needed(rows, history, run, tracked):
    """The rows from before a run that it goes on from."""
    items, first, needed = rows.items, run[0], set()

    def turn_of(i):
        if i is not None and i < first and i not in needed:
            needed.update(each for each in history.around(i) if each < first)

    def calls_of(i):
        """The rows with the calls that row `i` belongs to. A compaction stores calls again under their ID, so the last one
        before it counts."""
        for call in filter(None, (*items[i].answers, items[i].companion)):
            yield next((each for each in reversed(rows.calls.get(call, ())) if each < i and each in history.on), None)

    if at := bisect_left(history.rows, first):
        turn_of(history.rows[at - 1])
    for i in run:
        for each in (*calls_of(i), history.began(i)):
            turn_of(each)
    begun = first if history.cut is None else history.cut
    for ref in tracked:  # what it started is in a table that any later row can look into
        if (i := rows.refs.get(ref, first)) < first and i in history.on:
            needed.add(i)
            begun = min(begun, i)
            if not items[i].answers:  # the prompt of a schedule, somewhere after the row that says it fired
                needed.update(next(([each] for each in reversed(rows.named[FIRED]) if each < i and each in history.on), ()))
    needed.update(i for i in rows.named[STOPPED] if begun < i < first and i in history.on)  # it ends some of that
    for i in (*needed, *run):
        needed.update(each for ref in items[i].preserved if (each := rows.refs.get(ref, first)) < first and each in history.on)
    for i in tuple(needed):
        # A result without its call would be taken for that of a later call with the same ID, and a late output of a command
        # without the command for the beginning of another turn.
        needed.update(each for each in (*calls_of(i), history.began(i)) if each is not None)
    fired = set(rows.named[FIRED])
    for i in tuple(needed):  # a fired wake-up's prompt is one only after the row that says it fired, right before its turn
        at = bisect_left(history.rows, i) - 1
        while at >= 0 and not items[history.rows[at]].ref:
            at -= 1
        if at >= 0 and history.rows[at] in fired:
            needed.add(history.rows[at])
    # and the one a row hangs on, wherever Claude stored it: it can come while another turn still replies
    needed.update(p for i in (*needed, *run) if (p := rows.refs.get(items[i].parent, first)) < first and p in fired)
    return sorted(needed)


# What the rows of a run say.

class _Run:
    def __init__(self, rows, history, run, *, written, copied, delivered, launches):
        self.rows, self.history, self.run, self.delivered, self.launches = rows, history, run, delivered, launches
        self.written, self.copied = written, copied  # the last row that mv2 wrote, and the names of rows the store has already
        self.updates, self.turns, self.tracked, self.lost, self.cwd = [], [], [], (), None
        self._entries = {}  # a row of the run: its entries
        self._facts = {}  # a turn: what the store knows of it
        self._later = set()  # the written turns that a row after the written part has told of
        self._compactions = {}  # a compaction: the first row of the run that it kept
        self.open = {}  # a compaction of the run: what was open there

    def read(self, state, line, tick):
        if not self.run:
            return
        self._opening()
        rows, reader = self.rows, Reader(delivered=self.delivered, launches=self.launches)
        reader.cwd = state.get('cwd')
        if self.history.cut is not None:  # any later row can look into this table, also in a turn that began after the cut
            reader.ctx.schedules.take_up(rows.cut[2].get('schedules', ()))  # a state from before they were kept has none

        def feed(i):
            tick()
            if i == self.history.cut:
                for anchor, turn in self.history.gone.items():
                    reader.go_on(anchor, nt.turn_from_data(turn))
            elif i >= self.run[0] and rows.items[i].kind == 'system/compact_boundary':
                self.open[rows.items[i].ref] = self._open_at(reader, i)
            item, row = rows.items[i], _row(line(rows.items[i]))
            anchor = self.history.anchor(i)
            if unanswered(item, row) and (parent := rows.refs.get(item.parent)) is not None and parent in self.history.on:
                anchor = self.history.anchor(parent)  # the turn its row hangs in, as the direct read has it
            return reader.feed(item, row, placed=(rows.labels[i], anchor, i))

        for i in _needed(rows, self.history, self.run, state.get('tracked', ())):
            feed(i)
        reader.ctx.take()
        self._facts, table = {turn: reader.facts(turn) for turn in range(reader.turns)}, _table(reader.ctx)
        again = self._rewound_to(reader)
        for i in self.run:
            if i not in self.history.on:
                continue
            places, ref = feed(i), rows.items[i].ref
            if ref and (now := _table(reader.ctx)) != table:
                self.tracked.append(ref)
                table = now
            for place in places:
                if i <= self.written:
                    self._facts[place[0]] = reader.facts(place[0])
                elif place[1] is None:  # also of a copy: where it starts inside a turn, its turns are others
                    self._turn(reader, place[0], i)
                elif ref not in self.copied:
                    self._entry(reader, place, i)
            if rows.leads(i):
                for turn in again:
                    del self._facts[turn]
                    self._turn(reader, turn, i)
                again = ()
        for place, i in self._compactions.items():
            self._changed(reader.slot(place), i)
        if reader.unpaired and i == len(rows.items) - 1:
            reader.ctx.lost('the result of a call that is not in the transcript')
        self.lost, self.cwd = reader.ctx.take(), reader.cwd

    def _opening(self):
        """Say with the first named row that the file begins with rows before any prompt. Mostly none of those has an entry or
        a name, so no record of a row says it. Where one has an entry, what the reader says of the turn comes later and counts. The
        writer tells of the block that mv2 wrote."""
        items, rows = self.rows.items, self.history.rows
        named = next((i for i in rows if items[i].ref), -1)
        if named > self.written and named >= self.run[0] and self.history.anchor(rows[0]) is None:
            self.turns.append(NormalizedTurnMeta(id='preamble', started_at=items[rows[0]].at, **OPENING))

    def _rewound_to(self, reader):
        """The turns that the run goes on from, if it doesn't go on from the row before it. They were read again in full. A
        compaction can be in another of them now than the one it was told for, and the store doesn't know that one's facts."""
        items, first, history = self.rows.items, self.run[0], self.history
        last = next(filter(self.rows.leads, reversed(range(first))), None)
        at = bisect_left(history.rows, first)
        if last is None or last in history.on or not at:
            return []
        found = (reader.so_far(anchor) for anchor in {history.anchor(i) for i in history.around(history.rows[at - 1]) if i < first})
        return sorted(index for index, _ in filter(None, found))

    def _entry(self, reader, place, i):
        """What row `i` made or changed at a place."""
        slot, before = reader.slot(place), reader.before(place)
        own = slot.entry.ref
        if slot.kept is not None:  # told once, with all it kept
            self._compactions.setdefault(place, i)
        if own == self.rows.items[i].ref:
            self._entries.setdefault(own, {})[slot.part] = _told(slot.entry), _link(slot)
        elif slot.kept is None and (before is None or _told(before) != _told(slot.entry)):
            self._changed(slot, i)

    def _changed(self, slot, i):
        """An earlier entry as row `i` left it, or a new one that is stored with an earlier row."""
        own = slot.entry.ref
        if slot.kept is not None and own in self._entries:
            self._entries[own] = {slot.part: (slot.built(), None)}
        elif self.rows.refs[own] > self.written:  # the others are stored as what mv2 wrote them from
            self.updates.append(NormalizedEntryUpdate(
                native_row=own, part_index=slot.part, entry=_told(slot.built()), result_link=_link(slot),
                turn_id=self._turn_id(self.rows.refs[own]), caused_by_row=self.rows.items[i].ref, pending=_open(slot.entry)))

    def _turn(self, reader, turn, i):
        """What row `i` says of a turn."""
        now, before = reader.facts(turn), self._facts.get(turn)
        self._facts[turn], name = now, now['id']
        changed = {key: value for key, value in now.items()
                   if key != 'id' and value is not None and value != (before or {}).get(key)}
        clear = [key for key, value in (before or {}).items() if value is not None and now.get(key) is None]
        if self.rows.refs.get(name, self.written + 1) <= self.written:
            told = LATER if i > self.written else ENDS  # what opened the turn stays as written
            if i > self.written and turn not in self._later:  # what the written rows said of these was never told
                self._later.add(turn)
                changed |= {key: now[key] for key in LATER[len(ENDS):] if now.get(key) is not None}
            changed = {key: value for key, value in changed.items() if key in told}
            clear = [key for key in clear if key in told]
        elif before is None:
            changed |= {'source_harness': 'claude', 'source_format': FORMAT}
        if name and (changed or clear):
            self.turns.append(NormalizedTurnMeta(
                id=name, clear=tuple(clear), caused_by_row=self.rows.items[i].ref, **changed))

    def _turn_id(self, i):
        return self._named(self.history.anchor(i))

    def _named(self, anchor):
        return (self.history.gone[anchor]['id'] if anchor in self.history.gone else
                'preamble' if anchor is None else self.rows.items[anchor].ref)

    def _open_at(self, reader, i):
        """What the rows after a compaction go on from: the turns that are open there, the schedules that are pending, and the
        promptId of the last command, which its later rows have."""
        items, starts, history = self.rows.items, self.history.open(i), self.history
        turns = [reader.so_far(anchor) or (-1, nt.Turn(id=self._named(anchor), kind=kind)) for anchor, kind in starts]
        if not any(kind == 'prompt' for _, kind in starts) and (preamble := reader.so_far(None)):
            turns.append(preamble)
        command = next((items[anchor].prompt_id for anchor, kind in starts
                        if kind == 'command' and anchor not in history.gone), None)
        turns.sort(key=lambda each: each[0])
        return {'turns': [nt.turn_to_data(turn) for _, turn in turns], 'command': command,
                'schedules': reader.ctx.schedules.saved()}

    def records(self, named):
        """A record of every row with a name, also of one with no entry: a rewind can go back to it."""
        made = []
        for i in named:
            ref = self.rows.items[i].ref
            if i > self.written and ref not in self.copied:
                entries = self._entries.get(ref, {})
                made.append(NormalizedRowRecord(
                    native_row=ref, turn_id=self._turn_id(i) if i in self.history.on else None, line=self.rows.line(i),
                    entries=tuple(entry for entry, _ in entries.values()), parts=tuple(entries),
                    pending=tuple(part for part, (entry, _) in entries.items() if _open(entry)),
                    result_links={part: link for part, (_, link) in entries.items() if link is not None}))
        return tuple(made)


def _open(entry):
    return isinstance(entry.body, nt.ToolCall) and entry.body.unanswered


def _link(slot):
    """Of a result: the row with its call, which it answers and in whose turn it is read."""
    return slot.call and NormalizedResultLink(call_row=slot.call.entry.ref, answers=True, in_call_turn=True)


def _told(entry):
    """An entry as it is stored. A call is always an open one there: a read knows which results it has."""
    is_call = isinstance(entry.body, nt.ToolCall)
    return replace(entry, body=replace(entry.body, unanswered=True)) if is_call and not entry.body.unanswered else entry


def _table(ctx):
    """What the tables of background tasks and schedules hold, as far as a row can change it."""
    return len(ctx.tasks), tuple(each.schedule_id for each in ctx.schedules.pending(0))


def _envelope(rows, current, state, line):
    """The title and the system prompt, where they changed: those of the latest row of the history that has one."""
    def latest(name):
        return next((_row(line(rows.items[i])) for i in reversed(rows.named[name]) if i in current.on), {})

    title = next((said for name, key in TITLES.items() if isinstance(said := latest(name).get(key), str)), None)
    prompt = (latest(SNAPSHOT).get('attachment') or {}).get('systemPrompt')
    system = '\n\n'.join(map(str, prompt)) if isinstance(prompt, list) else None
    digest = system and hashlib.sha256(system.encode(errors='surrogatepass')).hexdigest()
    new = {'title': title if title != state.get('title') else None, 'system': system if digest != state.get('system') else None}
    state |= {'title': title, 'system': digest}
    if state['cwd'] and state.get('folder') is None:
        new['cwd'] = state['folder'] = state['cwd']
    return new
