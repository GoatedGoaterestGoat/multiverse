"""Claude's stored rows as a normalized transcript, one row at a time.

`read` takes a whole transcript file. `Reader` takes its rows one by one, so that a stored normalized transcript can
grow as Claude writes: `feed` says which turns and entries a row added or changed. A later row can change an entry that
was already there: a result tells which tool a call was, a command's output follows it, a skill's text follows its
result.

Labels and turns are those of the transcript protocols (`transcripts.label_row`, `turn_anchors`), so a turn has the same
ID in both. What a compaction kept is listed in its entry, also where Claude's file only refers to rows from before it.
Those rows stay where they were said as well.

What a row holds that its entry has no field for goes into the entry's `native`, so that the writer gives Claude the row
back. The rows that only Claude's screen shows have no entry, and `lost` doesn't name them, because the model never saw
them: the `system` rows `informational`, `away_summary`, `stop_hook_summary`, `bridge_status`, `api_error`,
`model_refusal_fallback` and `model_refusal_no_fallback`. Of `system` rows, Claude sends only `local_command`,
and that since 2.1.285.
"""
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime
import json
import re
from typing import NamedTuple

from .... import normalized_transcript as nt
from ...transcript_groups import turn_anchors
from .. import transcripts
from . import bodies, entries, media, registry, results
from .context import ROW, Context, keep, kept
from .names import canonical
from .tools.schedule_table import ScheduleTable
from .rows import MESSAGE, RECORDS, carried, carried_attachment

FORMAT = 'claude-jsonl'
PAGE = 'claude-turn'  # the payload of a turn
FACTS = ('id', 'kind', 'source', 'started_at', 'ended_at', 'end_state', 'end_reason', 'model', 'effort')  # of a turn
ANOTHER = 'Another Claude session sent a message'
FORKED = '<fork-boilerplate>'  # how the task of an agent that shares its parent's conversation starts
MV2 = re.compile(r'Message from [^\n]+:\n')  # how a message that mv2 delivered starts

# What an attachment is: a fact about the session, which goes back only into Claude, or a note on an event.
CONTEXT = {
    'environment': 'environment', 'date': 'date', 'date_change': 'date', 'model': 'model', 'session_context': 'user',
    'remote_session_change': 'attribution', 'instructions': 'instructions', 'skill_listing': 'skills',
    'deferred_tools_delta': 'tools', 'agent_listing_delta': 'agents', 'mcp_instructions_delta': 'mcp',
    'auto_mode': 'mode', 'auto_mode_exit': 'mode', 'plan_mode': 'mode', 'plan_mode_exit': 'mode',
    'output_style': 'mode', 'output_style_instructions': 'mode', 'sandbox_instructions': 'mode',
    'ultra_effort_enter': 'mode', 'ultra_effort_exit': 'mode', 'total_tokens_reminder': 'budget',
    'critical_system_reminder': 'reminder',
    'silent_turn_reminder': 'reminder', 'task_reminder': 'reminder', 'session_cron_carry': 'schedules',
}
NOTES = {
    'edited_text_file': 'file_changed', 'read_truncation_notice': 'read_truncated', 'hook_additional_context': 'hook',
    'opened_file_in_ide': 'editor', 'selected_lines_in_ide': 'editor', 'diagnostics': 'editor', 'file': 'mention',
    'directory': 'mention', 'compact_file_reference': 'mention', 'unknown_command_fallback': 'command',
    'bash_output_audience_note': 'shell', 'goal_status': 'goal', 'invoked_skills': 'skills',
}
# Never sent as they are. The first ones hold a process's own state, the others are for the screen.
UNSENT = RECORDS | {'hook_success', 'hook_system_message', 'hook_non_blocking_error', 'hook_permission_decision',
                    'command_permissions'}
SOURCES = {'human': 'person', 'composer': 'person', 'peer': 'agent', 'coordinator': 'agent',
           'task-notification': 'task_notice', 'auto-continuation': 'harness', 'plugin': 'harness', 'engine': 'harness',
           'schedule': 'schedule'}  # a scheduled task's firing, by its row's link to the fire row
TRIGGERS = {'manual': 'person', 'auto': 'harness'}  # who asked for a compaction, also for one that a plugin did
# The texts in each kind of a reply's blocks.
BLOCKS = {'text': ('text',), 'thinking': ('thinking', 'signature'), 'redacted_thinking': ('data',),
          'tool_use': ('id', 'name')}
SHAPES = {'message': dict, 'attachment': dict, 'cwd': str, 'sessionId': str}
_SAID = ('user', 'assistant', 'attachment', 'system/compact_boundary')  # rows that end what came before them
MISFIT = registry.MISFIT
STOPPED = 'cost-state'  # the last row of a Claude that exits. It has no name and no time
_NUMBERS = re.compile(r'\d+')
# What is known of the rows before the first prompt, which are a turn also when none of them has an entry.
OPENING = {'kind': 'preamble', 'source': 'harness', 'source_harness': 'claude', 'source_format': FORMAT}
LOCAL_SENT = (2, 1, 285)  # the first Claude known to send the model its `local_command` rows


def unanswered(item, row):
    """Claude's "No response requested.", which it writes under a prompt or command that got no reply once the session goes
    on. It belongs to the turn its row hangs in, which the labels needn't give: after a command, they give the turn before."""
    return item.model == '<synthetic>' and transcripts._text((row.get('message') or {}).get('content')) == entries.NO_RESPONSE


def read(lines, *, tip=None, subagent=False, launches=(), check=None):
    """The transcript in `lines`, the file's lines as bytes: its history up to `tip`, else up to its newest row."""
    items, at, chain = [], 0, ''
    for line in lines:
        items.append(_main(transcripts.entry(at, line, chain), subagent))
        at, chain = at + items[-1].size, items[-1].chain
    history = transcripts.walk(items, tip, check=check)
    reader = walk(items, history.rows, lambda index: lines[index], launches=launches, check=check)
    return replace(reader.transcript(), tip=history.tip, gap=history.gap, summary=history.summary)


def walk(items, history, line, *, wanted=None, cursors=None, delivered=(), launches=(), check=None):
    """The Reader of a transcript whose rows are indexed: `items` are its entries, `history` the indexes of those on its
    history, and `line(index)` is one of its lines.

    `wanted`: the row each turn began with (None: the preamble), when only some are asked for. No other line is then loaded
    than the ones those turns need: a result that came late, what a compaction kept, and what was said of another turn
    between their rows. `cursors` names the place of a row, by its index. `delivered` and `launches`: as for `Reader`."""
    on = set(history)
    chosen = on if wanted is None else _needed(items, on, set(wanted))
    reader, cursors = Reader(delivered=delivered, launches=launches), cursors or {}
    for index, item in enumerate(items):
        if check is not None:
            check()
        if index in chosen:
            reader.feed(item, _row(line(index)), cursors.get(index))
        else:
            reader.skip(item, on_history=index in on)
    reader.end()
    return reader


def _needed(items, on, wanted):
    """The rows to load for the turns that began with a row of `wanted`, and for the latest title and system prompt.

    A turn's rows are those the reader gives it, in the order of the file. The history has what Claude's compaction kept
    after its boundary, so there the boundary can be in another turn."""
    state, opened, calls, refs, latest, owners, rows = transcripts.LabelState(), None, {}, {}, {}, {}, []
    for index, item in enumerate(items):
        label, _ = transcripts.label_row(item, state)
        if index not in on:
            continue
        if item.kind in ('custom-title', 'ai-title') or item.attachment == 'prompt_snapshot':
            latest[item.kind] = index
        if item.kind == 'system/compact_boundary':
            opened = index
        refs[item.ref] = index
        calls.update(dict.fromkeys(item.calls, index))
        # What a compaction stored goes with its boundary, and a result with its call, whatever turn they came in.
        owner = calls.get(item.answers[0], index) if item.answers else index
        if state.span and opened is not None and not _of_compact(item, label, state):
            owner = opened
        owners[index] = owner
        rows.append((index, label))
    spans = {}
    for index, _, anchor in turn_anchors(iter(rows)):
        if anchor in wanted:
            spans[anchor] = spans.get(anchor, (index,))[0], index
    asked = {index for first, last in spans.values() for index in range(first, last + 1)}
    needed = {index for index, owner in owners.items() if owner in asked}
    needed.update(refs[ref] for index in tuple(needed) for ref in items[index].preserved if ref in refs)
    return needed | set(latest.values())


def _of_compact(item, label, state):
    """Whether a row in the stretch that a compaction stored is one of the `/compact` itself: those have the prompt ID
    that its first row opened."""
    return label == 'command' or label == 'command_output' and item.prompt_id == state.opened is not None


def _row(line):
    try:
        row = json.loads(line, parse_constant=lambda _: None)
    except ValueError:
        return {}
    return row if isinstance(row, dict) else {}


def _main(item, subagent):
    """A row of a subagent's transcript as one of a main conversation. There, each has the mark of a side one."""
    return replace(item, sidechain=False) if subagent and item.sidechain else item


class Labels(NamedTuple):
    """What the labels say of a row."""
    label: str
    source: str | None
    span: bool  # it is in a stretch that a compaction stored
    own: bool  # it is one of the `/compact` itself, also there


def labelled(item, state):
    """What the labels say of the next row, after those that `state` has seen."""
    label, source = transcripts.label_row(item, state)
    return Labels(label, source, state.span, _of_compact(item, label, state))


class _Here(NamedTuple):
    """The row at hand."""
    item: transcripts.Entry
    labels: Labels
    anchor: int | None  # the row its turn began with
    order: int
    cursor: str | None


@dataclass
class _Slot:
    """An entry where it stands, so that a later row can replace it."""
    turn: int
    place: int
    entry: nt.Entry
    order: int = 0  # the row it came from, counted over the transcript
    kept: list | None = None  # of a compaction: what it kept
    call: '_Slot | None' = None  # of a result: its call

    @property
    def part(self):
        """Which of its row's entries it is: the block it came from."""
        return self.entry.part_index or 0

    def built(self):
        if not self.kept:
            return self.entry
        return replace(self.entry, body=replace(self.entry.body, kept=tuple(slot.built() for slot in self.kept)))


@dataclass
class _Turn:
    facts: dict
    slots: list = field(default_factory=list)
    native: dict = field(default_factory=dict)
    usage: nt.TokenUsage | None = None  # of all its replies


@dataclass
class _Call:
    slot: _Slot
    name: str  # today's name of its Claude tool
    result: _Slot | None = None
    stored: results.Native | None = None
    rows: list = field(default_factory=list)  # the rows after the result that belong to it
    at: _Here | None = None  # the result's row
    marks: dict = field(default_factory=dict)
    part: int | None = None  # the result's place in its row, where that has more than one block


class Reader:
    """The conversation as far as its rows have come."""

    def __init__(self, *, ctx=None, subagent=False, delivered=(), launches=()):
        """`delivered`: the IDs of the messages that mv2 delivered. `launches`: the times at which mv2 started the session."""
        self.ctx, self.subagent = ctx or Context(), subagent
        self._delivered = delivered
        self._schedules = self.ctx.schedules
        self._launches = deque(sorted(filter(None, map(_milliseconds, launches))))  # those after the row at hand
        self._version, self._newest = None, ()  # the version that stored the last row, and the newest one so far
        self.title, self.cwd, self.session, self.system = None, None, None, None
        self._turns, self._from = [], 0  # `_from`: the row of the latest compaction
        self._changed = {}  # the places that the row at hand changed: what stood there before
        self._labels, self._count, self._queue = transcripts.LabelState(), 0, deque()
        self._anchors = turn_anchors(iter(self._queue.popleft, None))
        self._by_anchor, self._refs, self._last = {}, {}, None
        self._anchors_of = {}  # a row: the row its turn began with
        # Calls by their ID, those with a result by its row, and results before their call.
        self._calls, self._answered, self._early = {}, {}, {}
        # What later rows can add to: the reply, the compaction, the command and the shell escape. Then the rows that
        # wait for the next one: a schedule's firing, and the heading of a command.
        self._reply = self._open = self._command = self._shell = self._fire = self._caveat = None
        self._fires = {}  # fire rows by their ref: Claude can store one while another turn still replies
        self._preserved, self._summarised, self._named = (), False, False
        self._stops = {}  # the rows that say a turn was interrupted, as an entry for a compaction that keeps them
        self._told = {}  # the row of a compaction's summary: its slot

    # What a caller does.

    def feed(self, item, row, cursor=None, placed=None):
        """Take one row of the history: `item` is its `transcripts.Entry`. Returns the places `(turn, entry)` of what it
        added or changed. `(turn, None)` stands for the facts of the turn itself.

        `placed`: what the labels say of the row, the row its turn began with and its own number, for a caller that knows
        them and passes only some rows. Otherwise the reader works them out, and has to get every row, here or by `skip`."""
        item, self._changed, row = _main(item, self.subagent), {}, self._sound(item, row)
        labels, anchor, order = placed or self._labelled(item)
        if placed is None and unanswered(item, row):
            anchor = self._anchors_of.get(item.parent, anchor)
        self._anchors_of[item.ref] = anchor
        self._at, label = _Here(item, labels, anchor, order, cursor), labels.label
        if not labels.span:  # the stretch is over, so one that opens on another branch isn't this compaction's
            self._open = None
        if label in ('prompt', 'command') and anchor == order:
            self._begin(anchor, label, labels.source, item, row)
        self._started_again(item)
        self.cwd = self.cwd or row.get('cwd')
        self.session = self.session or row.get('sessionId')
        self.ctx.cwd, self.ctx.folder, self.ctx.at = self.cwd or '', row.get('cwd'), _milliseconds(item.at)
        # What a compaction stored again starts nothing, so a schedule in it is none.
        self.ctx.schedules = ScheduleTable() if self._within() else self._schedules
        try:
            if item.mark != 'command-name' and item.kind in _SAID:
                self._bare_caveat()
            self._take(item, row, label)
        except MISFIT:
            self.ctx.lost(f'a row of the type {item.kind} whose shape is unknown')
        self.ctx.schedules = self._schedules
        return self._places()

    def _places(self):
        return sorted(self._changed, key=lambda place: (place[0], -1 if place[1] is None else place[1]))

    def before(self, place):
        """The entry that stood at a place before the row at hand changed it, or None."""
        return self._changed.get(place)

    def slot(self, place):
        """What stands at a place `(turn, entry)`."""
        return self._turns[place[0]].slots[place[1]]

    def _sound(self, item, row):
        """The row without the fields that don't have the shape Claude gives them."""
        wrong = {name for name, shape in SHAPES.items() if row.get(name) is not None and not isinstance(row[name], shape)}
        if wrong:
            self.ctx.lost(f'a row of the type {item.kind} whose shape is unknown')
        return {name: value for name, value in row.items() if name not in wrong} if wrong else row

    def skip(self, item, on_history=False):
        """Pass a row that isn't on the history, or that nobody asked for. It still counts for the rows after it."""
        item = _main(item, self.subagent)
        if not on_history:
            transcripts.label_row(item, self._labels)
            return
        labels, _, order = self._labelled(item)
        self._started_again(item)
        if labels.label == 'prompt':
            self._prompt_over()
        if item.kind == 'system/compact_boundary':
            self._open, self._from = None, order

    def _labelled(self, item):
        """What the labels say of the next row, the row that its turn began with, and its number."""
        labels, order = labelled(item, self._labels), self._count
        self._count += 1
        self._queue.append((order, labels.label))
        return labels, next(self._anchors)[2], order

    def end(self):
        """No more rows come. Returns the places of what only that tells."""
        self._changed = {}
        self._bare_caveat()
        for _ in self._early:
            self.ctx.lost('the result of a call that is not in the transcript')
        self._early = {}
        return self._places()

    def turn(self, index):
        """One turn as it is now."""
        made = self._turns[index]
        built = tuple(slot.built() if slot.order >= self._from else replace(slot.built(), in_context=False)
                      for slot in made.slots)
        return nt.Turn(
            **self.facts(index), entries=built, source_harness='claude', source_format=FORMAT,
            in_context=not self._from or any(entry.in_context for entry in built))

    def facts(self, index):
        """What is known of a turn beside its entries."""
        made = self._turns[index]
        return {**made.facts, 'usage': made.usage, 'native': keep(PAGE, made.native)}

    @property
    def turns(self):
        return len(self._turns)

    @property
    def unpaired(self):
        """Whether there is a result whose call didn't come."""
        return bool(self._early)

    def named(self, ids):
        """The turns with these IDs, in that order. One that has no entry at all is None."""
        places = {made.facts['id']: index for index, made in enumerate(self._turns)}
        return [self.turn(places[each]) if each in places else None for each in ids]

    def transcript(self):
        return nt.NormalizedTranscript(
            turns=tuple(self.turn(index) for index in range(len(self._turns))), session_id=self.session, cwd=self.cwd,
            title=self.title, system=self.system, lost=self.ctx.losses())

    # Turns.

    def _begin(self, anchor, kind, source, item, row):
        origin = _origin(row)
        if kind == 'prompt':
            self._prompt_over()
        who = SOURCES.get(source, 'person')
        text = transcripts._text((row.get('message') or {}).get('content'))
        if _by_mv2(origin, text, self._delivered):
            who = 'mv2'
        elif _unframed(text)[0]:
            who = 'harness'
        self._by_anchor[anchor] = len(self._turns)
        self._turns.append(_Turn({'id': item.ref, 'kind': kind, 'source': who, 'started_at': item.at}))
        self._changed[len(self._turns) - 1, None] = None
        self._command = self._shell = None

    def _prompt_over(self):
        """A prompt ends the prompt turn before it."""
        before = next((index for index in reversed(range(len(self._turns)))
                       if self._turns[index].facts['kind'] == 'prompt'), None)
        if before is not None and self._turns[before].facts.get('end_state') is None:
            self._set(before, end_state='finished')

    def _turn(self):
        """The index of the turn the row at hand belongs to."""
        here = self._at
        if here.anchor not in self._by_anchor:
            self._by_anchor[here.anchor] = len(self._turns)
            self._turns.append(_Turn({'id': 'preamble', 'kind': 'preamble', 'source': 'harness', 'started_at': here.item.at}))
            self._changed[len(self._turns) - 1, None] = None
        return self._by_anchor[here.anchor]

    def so_far(self, anchor):
        """The turn that began with this row: its place among the turns, and what is known of it, without its entries. Or None."""
        index = self._by_anchor.get(anchor)
        return None if index is None else (index, nt.Turn(**self.facts(index)))

    def go_on(self, anchor, turn):
        """Take up a turn that `so_far` gave. The row it began with, and others, won't come."""
        facts = {name: value for name in FACTS if (value := getattr(turn, name)) is not None}
        self._by_anchor[anchor] = len(self._turns)
        self._turns.append(_Turn(facts, native=kept(turn.native), usage=turn.usage))

    def _placed(self, index):
        """Where in its turn something without an entry stands: after the entry named here."""
        slots = self._turns[index].slots
        return {'after': slots[-1].entry.ref} if slots else {}

    def _set(self, index, **facts):
        self._turns[index].facts.update(facts)
        self._changed[index, None] = None

    # Entries.

    def _add(self, body, row, role='harness', *, call=None, **more):
        """A new entry for the row at hand, with what `more` says of it. In the stretch that a compaction stored, it is
        one of those the compaction kept. `call`: the entry is its result, and goes into its turn."""
        here, native = self._at if call is None else call.at, {'marks': carried(row), **more.pop('native', {})}
        item, turn, last = here.item, self._turn() if call is None else call.slot.turn, self._last
        # Said after a later turn began. What comes before the first prompt has a turn that is read as the first one, also
        # when a command was run before it.
        late = last is not None and (turn < len(self._turns) - 1 or turn and self._turns[turn].facts['kind'] == 'preamble')
        if late and call is None:  # a result has its place from its call
            native['after'] = last.entry.ref
        entry = nt.Entry(body=body, role=role, ref=item.ref, cursor=here.cursor, at=item.at, working_dir=row.get('cwd'),
                         native=keep(ROW, _said_only(native)), **more)
        # A plugin's compaction stores messages alone, so an attachment after them is what Claude says anew of the session.
        stored = self._within() and (self._summarised or item.kind != 'attachment')
        if stored and not here.labels.own:
            slot = _Slot(self._open.turn, self._open.place, entry, here.order)
            self._open.kept.append(slot)
        else:
            slot = _Slot(turn, len(self._turns[turn].slots), entry, here.order, call=call and call.slot)
            self._turns[turn].slots.append(slot)
            self._last = last if late and call is not None else slot
        self._refs.setdefault(item.ref, []).append(slot)
        self._changed.setdefault((slot.turn, slot.place), None)
        return slot

    def _within(self):
        """Whether the row at hand is one that a compaction stored."""
        return self._open is not None and self._at.labels.span

    def _put(self, slot, **changes):
        if 'native' in changes:
            changes['native'] = keep(ROW, _said_only(changes['native']))
        before, slot.entry = slot.entry, replace(slot.entry, **changes)
        if slot.entry == before:
            return
        self._changed.setdefault((slot.turn, slot.place), before)
        made = self._turns[slot.turn]
        if slot.entry.usage != before.usage and made.slots[slot.place] is slot:
            made.usage = _moved(made.usage, before.usage, slot.entry.usage)
            self._changed[slot.turn, None] = None

    # Rows.

    def _take(self, item, row, label):
        kind = item.kind
        if kind == 'assistant':
            self._fire = None
            self._reply_row(item, row)
        elif kind == 'user':
            self._fire = self._fires.pop(item.parent, self._fire)  # the fire row it hangs on, wherever Claude wrote it
            self._user_row(item, row, label)
        elif kind == 'attachment':
            self._attachment(item, row)
        elif kind == 'system/compact_boundary':
            self._boundary(item, row)
        elif kind == 'system/local_command':
            self._command_row(item, row, row.get('content') or '', system=True)
        elif kind == 'system/turn_duration':
            self._turn_end(item, row)
        elif kind == 'system/scheduled_task_fire':
            self._fire = self._fires[item.ref] = row
        elif kind in ('custom-title', 'ai-title'):
            title = row.get('customTitle') if kind == 'custom-title' else row.get('aiTitle')
            if isinstance(title, str) and (kind == 'custom-title' or not self._named):
                self.title, self._named = title, kind == 'custom-title'
        elif kind == 'unreadable':
            self.ctx.lost('a damaged row')

    def _turn_end(self, item, row):
        index = self._turn()
        made = self._turns[index]
        made.native['ended'] = {'marks': carried(row), **self._placed(index)}
        state = made.facts.get('end_state')
        self._set(index, ended_at=item.at, end_state=state if state in ('interrupted', 'error') else 'finished')

    def _reply_row(self, item, row):
        message = row.get('message') or {}
        content = message.get('content')
        blocks = content if isinstance(content, list) else [{'type': 'text', 'text': content or ''}]
        index = self._turn()
        if row.get('isApiErrorMessage'):  # shown to the person, never sent
            if not self._within():
                self._turns[index].native['error'] = {'marks': carried(row), 'message': _facts(message)}
                self._set(index, end_state='error', end_reason=transcripts._text(content) or None, ended_at=item.at)
            return
        if unanswered(item, row):
            if not self._within():  # Claude's word for a turn that got no reply, written when the session went on after it
                self._turns[index].native['unanswered'] = {'marks': carried(row), 'message': _facts(message)}
                self._changed[index, None] = None  # it places no entry: the store hears of it as of the turn
            return
        if self._turns[index].facts.get('end_state') == 'error' and not self._within():  # it went on after all
            self._turns[index].native.pop('error', None)
            self._set(index, end_state=None, end_reason=None, ended_at=None)
        model = None if item.model == '<synthetic>' else item.model
        marks = carried(row)
        for name in ('effort', 'perTurnEffort'):
            if marks.get(name) == item.effort is not None:  # `perTurnEffort: null` says there was none, whatever `effort` says
                marks.pop(name, None)
        if marks.get('requestedModel') == model:
            marks.pop('requestedModel', None)
        reply, first = (item.response, index), None
        if item.response is not None and self._reply is not None and self._reply[0] == reply:
            first = self._reply[1]
        for number, block in enumerate(blocks):
            body = self._block(block, row, model)
            if body is None:
                continue
            slot = self._add(body, row, 'assistant', group_id=item.response, stop=item.stop, model=model,
                             effort=item.effort, part_index=number if len(blocks) > 1 else None,
                             native={'marks': marks if number == 0 else {}})
            if first is None:
                first = slot
                self._reply = reply, first
            if isinstance(body, nt.ToolCall):
                self._called(slot, block)
        if first is not None:  # each row of a reply repeats its facts, and the last row has the final ones
            said = {**_facts(message), **({'model': item.model} if item.model == '<synthetic>' else {})}
            self._put(first, usage=_usage(message.get('usage')), native={**kept(first.entry.native), 'message': said})
        if not self._within():
            self._set(index, model=model or self._turns[index].facts.get('model'),
                      effort=item.effort or self._turns[index].facts.get('effort'))

    def _block(self, block, row, model):
        kind = block.get('type')
        if any(not isinstance(block.get(name), str) and (kind == 'tool_use' or block.get(name) is not None)
               for name in BLOCKS.get(kind, ())):
            self.ctx.lost(f'a block of the type {kind} whose shape is unknown')
            return None
        if kind == 'text':
            return nt.Text(parts=(nt.TextPart(text=block.get('text') or ''),))
        if kind == 'thinking':
            signature = nt.OpaquePayload(format='claude-signature', data=(block.get('signature') or '').encode(),
                                         harness='claude', model=model)
            return nt.Thinking(text=block.get('thinking') or None, opaque=signature if signature.data else None)
        if kind == 'redacted_thinking':
            return nt.Thinking(redacted=True, opaque=nt.OpaquePayload(
                format='claude-redacted', data=(block.get('data') or '').encode(), harness='claude', model=model))
        if kind == 'tool_use':
            return replace(registry.read_call(block, row, self.ctx), unanswered=True)  # until its result comes
        self.ctx.lost(f'a block of the type {kind} in a reply')
        return None

    # Calls.

    def _called(self, slot, block):
        self._calls[block['id']] = _Call(slot, canonical(block['name']))
        if (early := self._early.pop(block['id'], None)) is not None:
            self._result(*early)

    def _result(self, block, here, row, part=None):
        call = self._calls.get(block.get('tool_use_id'))
        if call is None:
            self._early[block.get('tool_use_id')] = block, here, row, part
        elif call.stored is not None:
            self.ctx.lost('a second result of one call')
        else:
            call.stored, call.at, call.part = results.stored(block, row), here, part
            self._answered[here.item.ref] = call
            call.marks = {key: value for key, value in carried(row).items() if key != 'mcpMeta'}
            self._read_result(call, row)

    def _read_result(self, call, row):
        """Read the result of `call`, or read it again with the rows that came after it."""
        self.ctx.at = _milliseconds(call.at.item.at)
        before = call.slot.entry.body
        made, result = registry.read_result(replace(before, unanswered=False), call.stored, tuple(call.rows), self.ctx)
        made = replace(made, unanswered=result is None)
        if made != before:
            self._put(call.slot, body=made)
        if result is None:
            return
        if call.result is None:
            call.result = self._add(result, row, call=call, native={'marks': call.marks}, part_index=call.part)
        else:
            self._put(call.result, body=result)

    def _belongs(self, call_id, row):
        """Whether `row` is part of the result of the call, which is then read again with it."""
        call = self._calls.get(call_id)
        if call is None or call.stored is None or call.name not in registry.ROWS:
            return False
        call.rows.append(row)
        self._read_result(call, row)
        return True

    # What a person, another agent or Claude Code put in.

    def _user_row(self, item, row, label):
        content = (row.get('message') or {}).get('content')
        if not isinstance(content, str | list):
            self.ctx.lost('a message whose shape is unknown')
            return
        if item.tool_result:
            rest = []
            for part, block in enumerate(content):
                if isinstance(block, dict) and block.get('type') == 'tool_result':
                    self._result(block, self._at, row, part if len(content) > 1 else None)
                else:
                    rest.append(block)
            if rest and (said := transcripts._text(rest)).startswith(FORKED):
                self._said({**row, 'isMeta': True}, rest, said, _origin(row), started=False, part=content.index(rest[0]))
            elif rest:
                self._add(nt.HarnessNote(content=media.to_parts(rest), topic='tool'), row,
                          part_index=content.index(rest[0]), native={'marks': {'isMeta': True}})
            return
        text = transcripts._text(content)
        if item.summary:
            self._summary(content, text, row)
        elif item.mark == 'interrupted' and self._within():
            self._add(nt.HarnessNote(content=media.to_parts(text), topic='interrupted'), row)
        elif item.mark == 'interrupted':
            index = self._turn()
            self._stops[item.ref] = nt.Entry(
                body=nt.HarnessNote(content=media.to_parts(text), topic='interrupted'), role='harness', ref=item.ref,
                cursor=self._at.cursor, at=item.at, working_dir=row.get('cwd'), native=keep(ROW, {'marks': carried(row)}))
            self._turns[index].native.setdefault('interrupted', []).append(
                {'text': text, 'marks': carried(row), **self._placed(index)})
            self._set(index, end_state='interrupted', end_reason='user', ended_at=item.at)
        elif label in ('command', 'command_output') or text.startswith(('<command-name>', '<command-message>')):
            self._command_row(item, row, text, asked=label == 'command_output')
        elif item.meta and self._hidden(item, row, content, text):
            pass
        else:
            self._said(row, content, text, _origin(row), label=label,
                       started=None if label == 'compaction' or item.prompt_id is None else label == 'prompt')

    def _hidden(self, item, row, content, text):
        """A hidden row that belongs to something before it. False when it stands alone."""
        call = item.companion
        if call is None and item.parent in self._answered and any(  # what a Read showed, before 2.1.309
                not isinstance(part, nt.TextPart) for part in media.to_parts(content)):
            call = self._answered[item.parent].slot.entry.body.call_id
        if self._belongs(call, row):
            return True
        if self._fire is not None or row.get('scheduledTaskId'):
            self._fired(item, row, text)
            return True
        slot, expands = self._command or (None, None)
        if slot is None or item.prompt_id is None or item.prompt_id != expands or slot.entry.body.expansion is not None:
            return False
        native, said = kept(slot.entry.native), {} if isinstance(content, str) else {'content': content}
        native['rows'].append({'row': 'expansion', 'marks': carried(row), **said})
        self._put(slot, body=replace(slot.entry.body, expansion=text), native=native)
        return True

    def _said(self, row, content, text, origin, started, label=None, native=None, part=None):
        """Anything given to the model as a message: a prompt, a notice, an agent's message, a shell escape."""
        item, kind, native = self._at.item, origin.get('kind'), native or {}
        body, values, (topic, event) = None, None, _topic(row, text)
        if text.startswith('<bash-') and self._shell_row(row, text):
            return
        framed = None
        if isinstance(content, str):
            framed, content = _unframed(text)
        # Claude can store a hook's feedback with none of its marks.
        hook = topic in ('hook', 'goal') and kind is None and label not in ('prompt', 'mid_turn')
        mine = _by_mv2(origin, text, self._delivered)
        # Claude 2.1.280 to 2.1.310 put its own words around a message that came by its peer channel, also mv2's.
        around = entries.parse_message(text) if mine and isinstance(content, str) and text.startswith(ANOTHER) else None
        if around is not None and around.values.get('bare'):
            content = text = around.content
            native['around'] = {key: value for key, value in around.values.items() if key != 'bare'}
        if kind == 'task-notification' or text.startswith(('<task-notification>', '[SYSTEM NOTIFICATION')):
            body, values = bodies.read_notice(text, started) or (None, None)
            topic, event = 'task', None
            if body is not None and body.status == 'unfinished_at_restart':
                self.ctx.schedules.restart('claude')
        elif kind in ('peer', 'coordinator') and not mine or text.startswith(ANOTHER):
            body, values = bodies.read_message(text, origin, started)
        elif text.startswith(FORKED) and kind is None:
            body = nt.AgentMessage(relation='coordinator', content=media.to_parts(content), started_turn=started)
            values = {'plain': True}
        elif framed is not None or mine and kind == 'peer' or not item.meta and kind != 'auto-continuation' and not hook:
            parts, native['images'] = bodies.read_prompt(content, row.get('imagePasteIds'))
            native['frame'] = framed
            source = 'mv2' if mine else 'harness' if framed or kind == 'plugin' else 'person'
            if source == 'person' and kind is None and label not in ('prompt', 'mid_turn'):
                source = None
            body = nt.Prompt(parts=parts, source=source, started_turn=started)
        if body is None:
            inner, native['wrapped'] = bodies.read_reminder(text) if isinstance(content, str) else (content, None)
            body = nt.HarnessNote(content=media.to_parts(inner), topic=topic, event=event, started_turn=started)
        self._add(body, row, 'user' if isinstance(body, nt.Prompt) else 'harness', part_index=part,
                  native=self._row_native(row, {**native, 'values': values}))

    def _shell_row(self, row, text):
        """One of the two rows of a shell escape. False when it isn't worded as Claude's."""
        if (ran := entries.SHELL_INPUT.parse(text)) is not None:
            self._shell = self._add(nt.UserShell(command=ran['command']), row, 'user',
                                    native={'rows': [carried(row)], 'marks': {}})
            return True
        if self._shell is None or (said := entries.parse_shell_output(text)) is None:
            return False
        native = kept(self._shell.entry.native)
        native['rows'].append(carried(row))
        self._put(self._shell, native=native, body=replace(
            self._shell.entry.body, output=said.stdout, stderr=said.stderr, exit_code=said.exit_code))
        self._shell = None
        return True

    def _row_native(self, row, native):
        marks = carried(row)
        if native.get('images') is not None and marks.get('imagePasteIds') == native['images']:
            del marks['imagePasteIds']
            native['listed'] = True
        return {'marks': marks, **native}

    # Commands.

    def _command_row(self, item, row, text, system=False, asked=False):
        """A row of a command: its heading, the command as typed or as Claude names it, its output, or a note about it.
        `system`: the kind of row it is. Claude sends either kind. `asked`: it goes with a command before it."""
        made = {'marks': carried(row), **({'system': True} if system else {})}
        if item.mark == 'caveat':
            edition = entries.CAVEAT.parse(text)
            said = {'text': text} if edition is None else {'edition': edition['edition']}
            self._caveat = self._at, row, {'row': 'caveat', **made, **said, **({'asked': True} if asked else {})}
            return
        saw = not system or _since(item.version, LOCAL_SENT)
        before, self._caveat = [self._caveat[2]] if self._caveat is not None else [], None
        slot = self._command[0] if self._command is not None else None
        native = kept(slot.entry.native) if slot is not None else {}
        command, output = entries.parse_command(text), entries.parse_command_output(text)
        if command is not None:
            name, args, made = command.name, command.args, {'row': 'name', 'form': command.form, **made}
            echo = slot is not None and slot.entry.body.name == name and slot.order >= self._from
            if echo and all(each['row'] == 'typed' for each in native['rows']):  # it was stored as typed, too
                self._put(slot, native={**native, 'rows': [*native['rows'], *before, made]})
                return
        elif text.startswith('/') and not item.meta:
            name, args = transcripts.command_of(text)
            name, made = name[1:], {'row': 'typed', 'text': text, **made}
        elif output is not None and slot is not None and not saw and slot.entry.body.model_saw:
            # An older Claude told the model of the command, and showed what it said on the screen alone.
            self._put(slot, native={**native, 'rows': [*native['rows'], *before, {'row': 'unseen', 'text': output.text}]})
            self._command_over(slot)
            return
        elif output is not None and slot is not None:
            self._command_output(slot, output, native, [*before, {'row': 'output', **made}])
            return
        else:
            if not saw:  # only the screen showed it
                return
            inner, wrapped = bodies.read_reminder(text)
            self._add(nt.HarnessNote(content=media.to_parts(inner), topic='command'), row,
                      native={'wrapped': wrapped, 'system': system or None})
            return
        slot = self._add(nt.UserCommand(name=name, args=args, model_saw=saw), row, 'user',
                         native={'marks': {}, 'rows': [*before, made]})
        self._command = slot, item.prompt_id if command is not None and command.form != 'local' else None

    def _command_output(self, slot, output, native, rows):
        body = slot.entry.body
        rows[-1] |= {'stream': output.stream, 'launch': output.launch}
        if body.output is not None:  # a second one: each row keeps its own
            rows[-1]['text'] = output.text
            for each in native['rows']:
                if each['row'] == 'output':
                    each.setdefault('text', body.output)
        said = output.text if body.output is None else f'{body.output}\n{output.text}'
        self._put(slot, body=replace(body, output=said), native={**native, 'rows': [*native['rows'], *rows]})
        self._command_over(slot)

    def _command_over(self, slot):
        """The command has said something, which ends the turn that it began."""
        if self._turns[slot.turn].facts['kind'] == 'command':
            self._set(slot.turn, end_state='finished', ended_at=self._at.item.at)

    def _bare_caveat(self):
        """A command's heading with no command after it, as a compaction can store one. It tells the model not to answer
        messages that aren't there, so it goes back into Claude alone."""
        if self._caveat is not None:
            (at, row, made), self._caveat, now = self._caveat, None, self._at
            self._at, text = at, transcripts._text((row.get('message') or {}).get('content'))
            self._add(nt.SessionContext(kind='command', text=text), row, native={
                name: made[name] for name in ('marks', 'asked') if name in made})
            self._at = now

    # Schedules.

    def _started_again(self, item):
        """End the wake-ups that a restart before this row ended. Claude stores STOPPED as it exits, and each row names its
        version. A single row of an older one can stand between the others, which is no restart. mv2 knows its own launches."""
        if item.kind == STOPPED:
            self._schedules.restart('claude')
        if item.version not in (None, self._version):
            self._version, version = item.version, tuple(map(int, _NUMBERS.findall(item.version)))
            if self._newest and version > self._newest:
                self._schedules.restart('claude')
            self._newest = max(self._newest, version)
        at = _milliseconds(item.at) if self._launches else None
        while at is not None and self._launches and self._launches[0] <= at:
            self._schedules.restart('claude', self._launches.popleft())

    def _fired(self, item, row, text):
        fire, self._fire = self._fire, None
        fire = fire or {}
        timer = 'loop' in (fire.get('taskKind'), fire.get('cronKind')) or row.get('wakeupSource') == 'loop_wakeup'
        schedule = row.get('scheduledTaskId')
        # A wake-up's firing has an ID that its call never got, so the table says which one was pending.
        # What a compaction stored again is no second firing: the table at hand is then an empty one.
        made = self.ctx.schedules.fired(None if timer else schedule, self.ctx.at, wakeup=timer)
        if timer:
            schedule = made.schedule_id if made is not None else None
        self._add(nt.ScheduledPrompt(
            prompt=text, schedule_id=schedule, kind='timer' if timer else 'cron', started_turn=True,
            fired_at=fire.get('timestamp') or item.at), row, 'user', native={'fire': carried(fire)})

    # Attachments.

    def _attachment(self, item, row):
        stored = row.get('attachment') or {}
        kind, shown = stored.get('type'), carried_attachment(stored)
        if not isinstance(kind, str):
            self.ctx.lost('a row of the type attachment whose shape is unknown')
            return
        if kind == 'queued_command':
            content = shown.pop('prompt', None)
            self._said(row, content, transcripts._text(content), _origin(row), started=False, label='mid_turn',
                       native={'attachment': shown})
            return
        if kind == 'session_cron_carry':
            self._schedules.read_row(stored)
            # What it says goes with it, so that a written session still knows a job that Claude stopped.
            said = {key: stored[key] for key in ('tasks', 'ended') if key in stored}
            self._add(nt.SessionContext(kind='schedules'), row, native={'marks': {}, **({'carry': said} if said else {})})
            return
        if kind in UNSENT:
            if kind == 'prompt_snapshot' and isinstance(stored.get('systemPrompt'), list):
                self.system = '\n\n'.join(str(each) for each in stored['systemPrompt'])
            return
        if kind == 'read_truncation_notice':
            self._belongs(stored.get('toolUseID'), row)
        marks, texts, wraps = _rendered(carried(row))
        shown, image = _pictured(shown)
        native = {'marks': marks, 'attachment': shown, 'wraps': wraps}
        if kind in NOTES:
            parts = [image] if image is not None else [nt.TextPart(text=text) for text in texts or _worded(stored)]
            event = _goal_event(stored) if kind == 'goal_status' else stored.get('hookEvent')
            self._add(nt.HarnessNote(content=tuple(parts), topic=NOTES[kind], event=event), row, native=native)
            return
        if kind not in CONTEXT:
            self.ctx.lost(f'what Claude means by an attachment of the type {kind}')
            if not texts:
                return
        self._add(nt.SessionContext(kind=CONTEXT.get(kind, 'unknown'), text='\n'.join(texts) if texts else None), row,
                  native={**native, 'texts': texts if len(texts) > 1 else None})

    # Compactions.

    def _boundary(self, item, row):
        metadata = row.get('compactMetadata') or {}
        self._open, self._summarised = None, False
        asked = self._command[0] if self._command is not None and self._command[0].turn == self._turn() else None
        asked = asked.entry.body if asked is not None and asked.entry.body.name == 'compact' else None
        body = nt.Compaction(trigger=TRIGGERS.get(metadata.get('trigger')), instructions=asked and asked.args)
        slot = self._add(body, row, native={'metadata': {
            key: value for key, value in metadata.items()
            if not key.startswith(('preserved', 'preCompactOrganizations'))}})
        slot.kept, self._open, self._preserved = [], slot, item.preserved
        if item.kept_first:  # also when a rewind to one of them left the summary behind
            self._keep(slot)
        self._from, self._reply = slot.order, None
        self._schedules.compacted()
        for index in range(len(self._turns)):
            self._changed.setdefault((index, None))

    def _summary(self, content, text, row):
        summary, slot = entries.parse_compaction(text) if isinstance(content, str) else None, self._open
        if slot is None or self._summarised:  # its boundary isn't on the history
            slot = self._add(nt.Compaction(trigger='harness'), row, native={'marks': {}})
            slot.kept, self._open, self._preserved, self._from = [], slot, (), slot.order
        self._summarised, native = True, kept(slot.entry.native)
        said = {'content': content} if summary is None else {'values': dict(summary.values), 'kept': summary.kept}
        said, text = {'summary': {'marks': carried(row), **said}}, text if summary is None else summary.summary
        if slot.kept:  # it covers what came after the kept entries, so it is the last of them
            self._add(nt.HarnessNote(content=media.to_parts(text), topic='summary'), row, native={'marks': {}, **said})
            self._open = None
            return
        self._put(slot, native={**native, **said}, body=replace(slot.entry.body, summary=text))
        self._told[self._at.item.ref] = slot
        self._keep(slot)

    def _keep(self, slot):
        """List in a compaction's entry what Claude's boundary only names, as far as the history still has it."""
        for ref in self._preserved:
            # An earlier compaction is named by its boundary, its summary and each message that is left of what it kept.
            slot.kept += [_Slot(slot.turn, slot.place, old.entry) for old in self._refs.get(ref, ())
                          if not isinstance(old.entry.body, nt.Compaction)]
            if ref in self._told:
                told = self._told[ref].entry
                slot.kept.append(_Slot(slot.turn, slot.place, replace(
                    told, ref=ref, body=nt.HarnessNote(content=media.to_parts(told.body.summary), topic='summary'),
                    native=keep(ROW, {'summary': kept(told.native)['summary']}))))
            if ref in self._stops:
                slot.kept.append(_Slot(slot.turn, slot.place, self._stops[ref]))


# What the fields of a row say.

def _said_only(native):
    return {key: value for key, value in native.items() if value is not None and value != {}}


def _origin(row):
    origin = row.get('origin')
    if not isinstance(origin, dict):
        origin = (row.get('attachment') or {}).get('origin')
    return origin if isinstance(origin, dict) else {}


def _since(version, first):
    """Whether a row is from the Claude `first` or a later one, as one without a version is taken to be."""
    found = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)', version or '')
    return found is None or tuple(map(int, found.groups())) >= first


def _unframed(text):
    """`(name, text)`: a message without the words that some versions of Claude put around it. `name` is the plugin they
    name, '' for the person, and None where there are none."""
    kind, said = entries.first(entries.FRAMES, text) or (None, {'text': text})
    return said.get('plugin', None if kind is None else ''), said['text']


def _by_mv2(origin, text, delivered=()):
    """Whether mv2 delivered a message. Before it had an origin of its own, it was a peer or had none. It is still a peer right
    after the person pressed Esc, and what the person sent with mv2 then doesn't say so: its ID does."""
    name, text = _unframed(text)
    if name:
        return name == 'multiverse'
    if origin.get('kind') == 'plugin':
        return origin.get('name') == 'multiverse'
    sent = origin.get('msg_id')
    return origin.get('kind') in (None, 'peer') and (MV2.match(text) is not None or isinstance(sent, str) and sent in delivered)


def _topic(row, text):
    """What a hidden row's note is about, and the event it tells of."""
    if entries.GOAL['unmet'].parse(text) is not None:
        return 'goal', 'goal_not_met'
    if entries.GOAL['started'].parse(text) is not None:
        return 'goal', 'goal_set'
    if row.get('hookText') or text.startswith('Stop hook feedback:'):
        return 'hook', 'Stop'
    if _origin(row).get('kind') == 'auto-continuation':
        return 'usage_limit', None
    return 'image' if text.startswith('[Image: ') else 'reminder', None


def _goal_event(status):
    """What a `goal_status` attachment tells of. A person's setting or clearing of a goal has `sentinel`; the others are
    the checks at the end of a turn."""
    if status.get('sentinel'):
        return 'goal_cleared' if status.get('met') else 'goal_set'
    return 'goal_met' if status.get('met') else 'goal_not_met'


def _rendered(marks):
    """`(marks, texts, wraps)`: the texts that Claude sent for an attachment, without its tags around them, and which
    tags those were. What isn't a list of texts stays among the marks."""
    sent = marks.get('rendered')
    if not isinstance(sent, list) or not all(isinstance(each, dict) and set(each) == {'content'} and
                                             isinstance(each['content'], str) for each in sent):
        return marks, [], None
    read = [bodies.read_reminder(each['content']) for each in sent]
    return ({key: value for key, value in marks.items() if key != 'rendered'}, [text for text, _ in read],
            [wrapped for _, wrapped in read])


def _pictured(attachment):
    """An attached image or PDF as a part, and the attachment without its bytes."""
    content = attachment.get('content')
    file = content.get('file') if isinstance(content, dict) else None
    if not isinstance(file, dict) or not isinstance(file.get('base64'), str):
        return attachment, None
    kind, pdf = file.get('type'), content.get('type') == 'pdf'
    block = {'type': 'document' if pdf else 'image', 'source': {
        'type': 'base64', 'media_type': media.PDF if pdf else kind, 'data': file['base64']}}
    part, = media.to_parts([block])
    if isinstance(part, nt.OpaquePayload):
        return attachment, None
    part = replace(part, path=attachment.get('filename'))
    return {**attachment, 'content': {**content, 'file': {**file, 'base64': None}}}, part


_GOALS = {'goal_set': 'Goal set', 'goal_cleared': 'Goal cleared', 'goal_met': 'Goal met',
          'goal_not_met': 'Goal not met yet'}
_FILES = {
    'file': 'The person mentioned', 'directory': 'The person mentioned',
    'compact_file_reference': 'The person mentioned',
    'opened_file_in_ide': 'The person has this file open', 'selected_lines_in_ide': 'The person selected lines of',
}


def _worded(attachment):
    """What an attachment says, where Claude stored only its fields (before 2.1.268)."""
    kind, name = attachment.get('type'), attachment.get('filename') or attachment.get('path')
    content, said = attachment.get('content'), ''
    if isinstance(content, dict):
        content = (content.get('file') or {}).get('content') or content.get('content')
    content = '\n'.join(map(str, content)) if isinstance(content, list) else content if isinstance(content, str) else ''
    if kind == 'edited_text_file':
        said = f"{name} changed on disk. Its lines around the change:\n{attachment.get('snippet') or ''}"
    elif kind == 'hook_additional_context':
        said = f"{attachment.get('hookName') or 'A hook'} says: {content}"
    elif kind == 'goal_status':
        said = f"{_GOALS[_goal_event(attachment)]}: {attachment.get('condition')}"
        said += f"\n{attachment['reason']}" if attachment.get('reason') else ''
    elif kind in _FILES:
        said = f'{_FILES[kind]}: {name}' + (f'\n{content}' if content else '')
    elif content:
        said = content
    return [said] if said else []


def _facts(message):
    """What a row says of its whole reply, beside what an entry has fields for."""
    return {key: value for key, value in message.items()
            if key in MESSAGE and key not in ('model', 'stop_reason') and value not in (None, {})}


def _usage(usage):
    """Claude counts what it read from its cache and wrote to it apart from the other input. Here it is all input."""
    if not isinstance(usage, dict):
        return None
    fresh, out, written, cached = (transcripts.counted(usage, key) for key in transcripts.USAGE_KEYS)
    if not any((fresh, out, written, cached)):
        return None
    total = fresh + written + cached
    return nt.TokenUsage(input_tokens=total, output_tokens=out, total_tokens=total + out, cached_input_tokens=cached,
                         cache_write_tokens=written)


def _moved(total, before, now):
    """A turn's usage after one of its replies went from `before` to `now`."""
    counts = {name: sum(sign * (getattr(each, name, None) or 0) for sign, each in ((1, total), (-1, before), (1, now)))
              for name in ('input_tokens', 'output_tokens', 'total_tokens', 'cached_input_tokens', 'cache_write_tokens')}
    return nt.TokenUsage(**counts) if counts['total_tokens'] else None


def _milliseconds(at):
    try:
        return round(datetime.fromisoformat(at).timestamp() * 1000)
    except (TypeError, ValueError):
        return None
