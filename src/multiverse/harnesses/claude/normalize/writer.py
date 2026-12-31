"""A normalized transcript as the rows of a new Claude session.

`write` walks the entries in the order they were said and tells each to the row builder (`rows.Session`). What an entry
means is decided by the harness its turn came from:

- **Claude's own** gets its row back, from the entry and its `native`. The model is sent what it was sent before.
- **Another harness's** is said the way Claude says such a thing: a notice, a message, a note. What only describes the
  other session (its context, its models, its token counts) is left out, and its reasoning is shown to the person only.

A call and its result are written together, so a call that never got a result is found before the next reply begins.
"""
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json

from .... import normalized_transcript as nt
from . import bodies, entries, media, registry
from .context import Context, kept
from .reader import NOTES, _milliseconds
from .results import MISSING
from .rows import MV2, TYPED, Session, Unusable
from .tools import task_control
from .tools.schedule_table import WAKEUP, ScheduleTable

# The attachments that say something to the model. Claude makes the others itself, for the session it runs.
SAID = frozenset(('queued_command', *NOTES)) - {'goal_status'}  # a goal would start in the new session
HIDDEN = {'isMeta': True}
LOCAL = {'rowSource': 'local'}
HARNESS = {'rowSource': 'harness'}
NOTICE = {'origin': {'kind': 'task-notification', 'producer': 'session-task'}, 'promptSource': 'system',
          'rowSource': 'recorded', 'turnOrigin': 'task_notification'}
FIRED = {'isMeta': True, 'promptSource': 'system', 'turnOrigin': 'scheduled'}
CONTINUED = {'isMeta': True, 'origin': {'kind': 'auto-continuation'}, 'promptSource': 'system',
             'turnOrigin': 'auto_continuation'}
NO_SUMMARY = ('The conversation before this point was compacted by another harness, and its summary can be read only '
              'there. The full conversation is not repeated here.')
NOTHING_LEFT = ('The conversation before this point was compacted by another harness, which left no summary of it. The full '
                'conversation is not repeated here.')
# What of a row would make it look, after a compaction, like one that was said then.
REAL = ('origin', 'promptSource', 'turnOrigin')


def write(transcript, *, cwd, model=None, session_id=None, version=None, memory_dir=None, now=None):
    """`(rows, lost)` of a new session with the conversation of `transcript`. `model` is the one the session will run
    on, for the replies of other harnesses. `now` is the time of what has none."""
    rows, lost, _ = linked(transcript, cwd=cwd, model=model, session_id=session_id, version=version, memory_dir=memory_dir,
                           now=now)
    return rows, lost


def _rename(boundary, source, kept, rows, sources):
    """The rows a compaction of Claude's own kept are written under new IDs: its boundary names those, as Claude's own
    does. Claude finds the kept rows by these names when it resumes, and so do labels and the walk; names that are not
    in the file keep nothing. The summary stands for the anchor, the boundary for one that named itself."""
    written, every, at = {}, {}, {about: number for number, about in reversed(list(enumerate(sources)))}
    summary = next((row['uuid'] for row in rows[rows.index(boundary) + 1:] if row.get('isCompactSummary')), None)
    for ref, about in kept:
        number = at.get(about)
        if ref is None or number is None:
            continue
        mine = [row for row, each in zip(rows[number:], sources[number:]) if each == about]
        written.setdefault(ref, next((row['uuid'] for row in mine if row['type'] in ('user', 'assistant')), mine[0]['uuid']))
        every.setdefault(ref, [row['uuid'] for row in mine])  # with a firing or a turn's end written for it
    name = lambda ref: written.get(ref) or (boundary['uuid'] if ref == source else summary)
    metadata = dict(boundary['compactMetadata'])
    if (messages := metadata.get('preservedMessages')) is not None:
        messages = dict(messages)
        for key in ('uuids', 'allUuids'):  # every row written for what it kept, as Claude names its system rows there too
            if key in messages:
                messages[key] = [uuid for ref in dict.fromkeys(messages[key]) if ref in every for uuid in every[ref]]
        if messages.get('anchorUuid') is not None:
            messages['anchorUuid'] = name(messages['anchorUuid'])
        metadata['preservedMessages'] = messages
    if (segment := metadata.get('preservedSegment')) is not None:
        names = (metadata.get('preservedMessages') or {}).get('uuids') or []
        segment = dict(segment)
        for key, place in (('headUuid', 0), ('tailUuid', -1)):
            if key in segment:
                segment[key] = names[place] if names else None
        if segment.get('anchorUuid') is not None:
            segment['anchorUuid'] = name(segment['anchorUuid'])
        metadata['preservedSegment'] = {key: value for key, value in segment.items() if value is not None}
    boundary['compactMetadata'] = metadata


def linked(transcript, *, cwd, model=None, session_id=None, version=None, memory_dir=None, now=None):
    """The same, and a third value: `(row, source)` pairs in the order of the rows, where `row` is a row's name and `source`
    the indexes `(turn, entry, kept)` of what it was written from. `entry` is None for a row about the turn, `kept` for one
    that no compaction holds, and `source` for one about the session. An entry that Claude has no row for goes with the row
    before it in its turn, or the next one."""
    start = next((entry.at for turn in transcript.turns for entry in turn.entries if _milliseconds(entry.at) is not None), None)
    session = Session(cwd=cwd, at=start or now or datetime.now(timezone.utc), session_id=session_id, model=model,
                      version=version)
    writer = _Writer(transcript, session, Context(cwd=str(cwd), memory_dir=memory_dir))
    rows = writer.rows()
    return rows, writer.ctx.losses(), _sourced(transcript, rows, session.sources)


@dataclass
class _Scope:
    """One stretch in which calls and results find each other: the conversation, or what one compaction kept."""
    results: dict  # the place of a call among the entries: its result entry
    paired: set  # the result entries that have a call
    within: bool = False
    waiting: list = field(default_factory=list)  # [step ID, its step, the result entry or None, within, the call's source]
    sources: dict = field(default_factory=dict)  # the id() of an entry: where it stands in the transcript
    ids: dict = field(default_factory=dict)  # a call's ID in the transcript: its ID in the session
    ended: list = field(default_factory=list)  # (the result entry that showed a command's end, the notice of it)


class _Writer:
    def __init__(self, transcript, session, ctx):
        self.renamed = []  # (boundary row, its source ref, the source refs and places of what it kept): named at the end
        self.transcript, self.session, self.ctx = transcript, session, ctx
        self.schedules, self.scope, self.turn = ctx.schedules, None, None
        self.fired = None  # the firing written before the command it ran, as Claude stores a /loop wake-up
        self.last = None  # the time of the last entry, in milliseconds
        self.told = {entry.body.task_id for turn in transcript.turns for entry in turn.entries
                     if isinstance(entry.body, nt.TaskNotice) and not entry.abandoned}  # the tasks with a notice

    def rows(self):
        turns = {id(turn): number for number, turn in enumerate(self.transcript.turns)}
        places = {id(entry): (number, place, None) for number, turn in enumerate(self.transcript.turns)
                  for place, entry in enumerate(turn.entries)}
        said = _in_order(self.transcript.turns)
        self._walk(said, [places.get(id(entry), (turns[id(turn)], None, None)) for turn, entry in said])
        self._carry(None)
        rows = self.session.rows()
        for boundary, source, kept in self.renamed:
            _rename(boundary, source, kept, rows, self.session.sources)
        return rows

    def _carry(self, at):
        """The row that tells Claude which scheduled jobs go on, where it needs one."""
        if self.last is not None and (row := self.schedules.row(self.last)) is not None:
            self.session.attach(row, at=at, restored=True)

    def _walk(self, said, sources, within=False):
        """Write the pairs that `_in_order` gives. `sources`: where each stands in the transcript."""
        outer, self.scope = self.scope, _scope([entry for _, entry in said], within)
        counting, self.session.counting = self.session.counting, self.session.counting and not within
        self.scope.sources = {id(entry): source for (_, entry), source in zip(said, sources)}
        self.ctx.schedules = ScheduleTable() if within else self.schedules  # what a compaction stored starts nothing
        for place, (turn, entry) in enumerate(said):
            self.turn, self.ctx.harness, self.session.about = turn, _harness(turn), sources[place]
            if isinstance(entry, tuple):
                self._end(turn, *entry)
                continue
            if entry.abandoned:
                continue
            self.ctx.at, self.ctx.folder = _milliseconds(entry.at), entry.working_dir
            self.last = self.ctx.at or self.last
            try:
                getattr(self, f'_{entry.kind}')(entry, entry.body, kept(entry.native), place)
            except (Unusable, *registry.MISFIT):  # a damaged row of Claude's, which came in as it was
                self.ctx.lost(f'an entry of the kind {entry.kind} whose shape is unknown')
        self._settle()
        self.scope, self.ctx.schedules, self.session.counting = outer, self.schedules, counting

    @property
    def own(self):
        return self.ctx.harness == 'claude'

    def _marks(self, native):
        marks = native.get('marks') or {}
        return {key: value for key, value in marks.items() if key not in REAL} if self.scope.within else marks

    # Replies.

    def _reply(self, entry, native):
        """What the row builder needs to know of the reply that `entry` is a block of."""
        if not self.session.continues(entry.group_id):
            self._settle()
        if not self.own:
            return {'at': entry.at, 'group': entry.group_id}
        message = dict(native.get('message') or {})
        message.setdefault('model', entry.model)
        message['stop_reason'] = entry.stop
        if self.scope.within:
            message.pop('usage', None)
        marks = dict(self._marks(native))
        if entry.effort is not None:
            marks = {'effort': entry.effort, 'perTurnEffort': entry.effort, **marks}
        if entry.model is not None:
            marks = {'requestedModel': entry.model, **marks}
        return {'at': entry.at, 'group': entry.group_id, 'marks': marks,
                'message': {key: value for key, value in message.items() if value is not None}}

    def _text(self, entry, body, native, place):
        for text in media.to_texts(body.parts, self.ctx):
            self.session.text(text, **self._reply(entry, native))

    def _thinking(self, entry, body, native, place):
        opaque = body.opaque
        if opaque is not None and opaque.harness == 'claude':
            reply, data = self._reply(entry, native), opaque.data.decode()
            if body.redacted:
                self.session.redacted(data, **reply)
            else:
                self.session.thinking(body.text or '', data, **reply)
            return
        if body.text:
            self.session.aside(body.text, at=entry.at)
        if opaque is not None or not body.text:
            self.ctx.lost('reasoning that only its own harness can read')

    def _tool_call(self, entry, body, native, place):
        result = self.scope.results.get(place)
        answer = None if result is None else result.body
        if result is not None:  # Claude counts a wake-up's time from the result
            self.ctx.at = _milliseconds(result.at) or self.ctx.at
        for call, said in self._calls(body, answer):
            steps = registry.write(replace(call, unanswered=said is None), said, self.ctx)
            for number, step in enumerate(steps):
                try:
                    json.dumps(step.input, allow_nan=False)
                except ValueError:
                    self.ctx.lost("a number in a call's arguments that JSON has no word for")
                made = self.session.call(
                    step.name, step.input, id=call.call_id if len(steps) == 1 else f'{call.call_id}_{number}',
                    caller=step.caller, wire=step.wire, **self._reply(entry, native))
                self.scope.ids[call.call_id] = self.scope.ids[body.call_id] = made
                self.scope.waiting.append((made, step, result, self.scope.within, self.session.about))
            if not self.own and not self.scope.within and said is not None:
                self._saw_end(call.arguments, said.detail, result)

    def _saw_end(self, args, detail, result):
        """Another harness can learn of a command's end from a call that asked. Claude goes by its own notices: with none,
        it tells the model on resume that the command didn't finish."""
        if not isinstance(args, nt.TaskControlArgs) or not isinstance(detail, nt.TaskControlDetail):
            return
        task, status = task_control.task_of(args, self.ctx), task_control.ended(detail)
        if task is None or task.kind != 'shell' or status is None or args.task_id in self.told:
            return
        if args.action == 'kill' and status == 'killed':  # its TaskStop says so, unless the command was over before it
            return
        self.told.add(args.task_id)
        command = getattr(task, 'ended', None)  # of a script: what its command came to
        code = detail.exit_code if command is None or command.detail is None else command.detail.exit_code
        status = {'killed': 'stopped', 'completed': 'failed' if code else 'completed'}.get(status, status)
        self.scope.ended.append((result, entries.render_notice(entries.TaskNotice(
            args.task_id, status, 'shell', task.title, exit_code=code, started_by=self.scope.ids.get(task.call_id),
            output_path=task.output_path))))

    def _calls(self, call, result):
        """The calls that stand for one, with their results. A script of Codex stands for the calls it made, where Codex
        recorded them: Claude has no scripts, but it has those tools. A script that still runs is one call."""
        detail = result and result.detail
        if not isinstance(detail, nt.RunScriptDetail) or detail.outcome == 'running' or not detail.actions:
            return [(call, result)]
        self.ctx.lost('run_script', 'source')
        if result.content:  # what the script printed of its calls' results, which are written in full
            self.ctx.lost('run_script', 'output')
        return [(action.call, action.result) for action in detail.actions]

    def _tool_result(self, entry, body, native, place):
        if place not in self.scope.paired:
            self.ctx.lost('the result of a call that is not in the transcript')
            return
        self._settle(entry)
        for result, notice in self.scope.ended:
            if result is entry:
                self.session.join(notice, at=entry.at, marks=NOTICE, mode='task-notification')

    def _settle(self, entry=None):
        """Store the results that are due: those of one result entry, or all before another reply begins."""
        due = [each for each in self.scope.waiting if entry is None or each[2] is entry]
        self.scope.waiting = [each for each in self.scope.waiting if each not in due]
        about = self.session.about
        for made, step, result, within, call in due:
            at = result.at if result is not None else None
            self.session.about = call if result is None else self.scope.sources[id(result)]
            if step.result is None:
                self.session.abandon(made, at=at)
                continue
            stored, own = step.result, kept(result.native).get('marks') if result is not None else None
            try:
                self.session.result(
                    made, stored.content, error=stored.is_error, at=at, marks={**stored.row, **(own or {})},
                    record=None if within or stored.structured is MISSING else stored.structured)
            except (Unusable, *registry.MISFIT):  # the API refuses a call with no result
                self.session.abandon(made, at=at)
                raise
            for content, marks in step.rows:
                of_call = {'sourceToolUseID': made} if marks.get('sourceToolUseID') else {}
                self.session.note(content, at=at, marks={**marks, **of_call})
        self.session.about = about

    # What was given to the model.

    def _given(self, entry, content, native, *, started, marks, mode='prompt', joins=False):
        """A message to the model: a row of its own when it started a turn, else one that joins the turn. Claude's own
        goes back as the kind of row it was. `joins`: a prompt or a notice, which can join the turn as a row of its own."""
        at, session = entry.at, self.session
        if self.own and 'attachment' in native:
            attachment = {**self._renamed(native['attachment']), 'prompt': content}
            session.attach(attachment, at=at, marks=self._marks(native), restored=True)
        elif self.own and started:
            session.prompt(content, at=at, marks=self._marks(native))
        elif self.own:
            session.note(content, at=at, marks=self._marks(native), joins=joins)
        elif self.scope.within:
            session.note(content, at=at, marks=self._marks({'marks': marks}))
        elif started:
            session.prompt(content, at=at, marks=marks)
        else:
            session.join(content, at=at, marks=marks, mode=mode)

    def _prompt(self, entry, body, native, place):
        numbers = native.get('images') if self.own else ()
        parts = body.parts
        if not self.own and body.question is not None:
            answer = body.answer or '\n'.join(media.to_texts(parts, self.ctx))
            parts = (nt.TextPart(text=f'You asked: {body.question}\nThe answer: {answer}'),)
        content, numbers = bodies.write_prompt(parts, numbers, self.ctx)
        marks = {'mv2': MV2, 'harness': {'promptSource': 'system'}}.get(body.source, TYPED)
        if numbers and (not self.own or native.get('listed')):
            marks = {**marks, 'imagePasteIds': numbers}
            native = {**native, 'marks': {**(native.get('marks') or {}), 'imagePasteIds': numbers}}
        if self.own and 'around' in native:
            content = entries.render_message(entries.AgentMessage(content, values={**native['around'], 'bare': True}))
        if self.own and 'frame' in native:
            name = native['frame']
            content = entries.FRAMES['plugin' if name else 'person'].render(text=content, **({'plugin': name} if name else {}))
        started = body.started_turn if body.started_turn is not None or self.own else self._first(entry)
        self._given(entry, content, native, started=started, marks=marks, joins=True)

    def _first(self, entry):
        return bool(self.turn.entries) and self.turn.entries[0] is entry

    def _task_notice(self, entry, body, native, place):
        if body.status == 'unfinished_at_restart':
            self.ctx.schedules.restart(self.ctx.harness)
        body = replace(body, started_by=self.scope.ids.get(body.started_by, body.started_by))
        text = bodies.write_notice(body, native.get('values') or {}, self.ctx)
        self._given(entry, text, native, started=body.started_turn, marks=NOTICE, mode='task-notification', joins=True)

    def _agent_message(self, entry, body, native, place):
        text = bodies.write_message(body, native.get('values') or {}, self.ctx)
        origin = {'kind': 'coordinator' if body.relation == 'coordinator' else 'peer'}
        if body.sender is not None:
            origin['from'] = body.sender
        self._given(entry, text, native, started=body.started_turn,
                    marks={'isMeta': True, 'origin': origin, 'promptSource': 'system', 'turnOrigin': origin['kind']})

    def _harness_note(self, entry, body, native, place):
        if body.topic == 'restart':  # it ended the other harness's timers, and Claude would start them again
            self.ctx.schedules.restart(self.ctx.harness)
        if self.own and native.get('attachment', {}).get('type') not in (None, 'queued_command'):
            texts = [part.text for part in body.content if isinstance(part, nt.TextPart)]
            self._restore(entry, native, texts, body.content)
            return
        content, at = media.to_content(body.content, self.ctx), entry.at
        if body.topic == 'summary' and self.scope.within and isinstance(content, str):
            self._summary(entry, content, native.get('summary') if self.own else None)
        elif self.own and native.get('system'):
            self.session.system('local_command', at=at, marks={**self._marks(native), 'content': content})
        elif self.own:
            if isinstance(content, str) and body.topic == 'interrupted':
                content = _stopped(content)
            elif isinstance(content, str):
                content = bodies.write_reminder(content, native.get('wrapped'))
            self._given(entry, content, native, started=body.started_turn, marks=None)
        elif isinstance(content, list):  # an attachment is sent as text alone
            self.session.note(content, at=at, marks=HIDDEN)
        elif content and body.started_turn and not self.scope.within:
            self.session.prompt(entries.reminder(content), at=at, marks=CONTINUED)
        elif content:
            note = {'type': 'hook_additional_context', 'content': [content], 'hookName': body.topic or 'note',
                    'hookEvent': body.event or 'UserPromptSubmit', 'toolUseID': ''}
            self.session.attach(note, at=at, marks={
                'rendered': [{'content': entries.reminder(content)}], 'renderedRole': 'system'})

    def _session_context(self, entry, body, native, place):
        if not self.own:  # another harness's session is not this one
            return
        if body.kind == 'schedules' and 'carry' in native:
            # Claude's carry can say a job ended, as when the person stopped it at exit. Without that, Claude would start
            # it again from its call; the session's own carry now says so where Claude needs it.
            self.schedules.read_row(native['carry'])
        if 'attachment' in native:
            self._restore(entry, native, native.get('texts') or ([] if body.text is None else [body.text]))
        elif body.kind == 'command':
            self._heading(body.text, entry, self._marks(native), native)

    def _restore(self, entry, native, texts, parts=()):
        """An attachment of Claude's, with the text it was sent as."""
        marks, attachment = dict(self._marks(native)), self._renamed(native['attachment'])
        if (wraps := native.get('wraps')) is not None:
            marks['rendered'] = [{'content': bodies.write_reminder(*each)} for each in zip(texts, wraps)]
        picture = next((part for part in parts if isinstance(part, (nt.ImagePart, nt.FilePart))), None)
        if picture is not None:
            content = attachment['content']
            block, = media.to_blocks((picture,), self.ctx)
            attachment['content'] = {**content, 'file': {**content['file'], 'base64': block['source']['data']}}
        self.session.attach(attachment, at=entry.at, marks=marks, restored=True)

    def _renamed(self, attachment):
        """The attachment, with the ID that the call it belongs to has in this session."""
        call = attachment.get('toolUseID')
        known = isinstance(call, str) and call in self.scope.ids
        return {**attachment, 'toolUseID': self.scope.ids[call]} if known else attachment

    # What the person ran.

    def _user_command(self, entry, body, native, place):
        session, at = self.session, entry.at
        # Claude would send a `local_command` row, also one from when it didn't yet. What a command expanded into was sent.
        if not body.model_saw and (body.expansion is None or body.model_saw is False):
            said = f'/{body.name} {body.args or ""}'.rstrip()
            session.system('informational', at=at, marks={
                'content': said if body.output is None else f'{said}\n{body.output}', 'level': 'notice'})
            return
        if self.own and 'rows' in native:
            # A /loop wake-up whose prompt is the command: Claude stores the firing, then the command, then its prompt.
            after = self._ran(entry)
            fire = after is not None and kept(after.native).get('fire')
            if fire:
                fire, marks = self._firing(after, after.body, kept(after.native))
                self.session.system('scheduled_task_fire', at=after.body.fired_at or at, marks=fire)
                self.fired = (id(after), marks)
            for row in native['rows']:
                self._command_row(entry, body, row, opens=bool(fire))
            return
        ran = entries.Command(body.name, body.args)
        if (after := self._ran(entry)) is not None and not self.own:
            # Another harness's /loop wake-up whose prompt is the command, written as Claude stores one: else the prompt
            # under the firing would open a turn of its own and leave the command alone.
            fire, marks = self._firing(after, after.body, kept(after.native))
            self.session.system('scheduled_task_fire', at=after.body.fired_at or at, marks=fire)
            self.fired = (id(after), marks)
            session.prompt(entries.render_command(replace(ran, form='expands')), at=at, marks={
                **({'scheduledTaskId': marks['scheduledTaskId']} if 'scheduledTaskId' in marks else {}),
                'turnOrigin': 'scheduled', **({'wakeupSource': 'loop_wakeup'} if fire.get('taskKind') == 'loop' else {})})
            return
        if body.expansion is not None:
            session.prompt(entries.render_command(replace(ran, form='expands')), at=at, marks=TYPED)
            session.note(body.expansion, at=at, marks=HIDDEN)
            return
        output = [] if body.output is None else [entries.render_command_output(entries.CommandOutput(body.output))]
        session.prompt(entries.CAVEAT.render(), at=at, marks={**HIDDEN, **HARNESS})
        for text in (entries.render_command(ran), *output):
            session.note(text, at=at, marks=LOCAL)

    def _command_row(self, entry, body, row, opens=False):
        kind, marks = row['row'], self._marks(row)
        if kind == 'unseen':
            self.session.system('informational', at=entry.at, marks={'content': row['text'], 'level': 'notice'})
            return
        if kind == 'caveat':
            text = row['text'] if 'text' in row else entries.CAVEAT.render(edition=row['edition'])
        elif kind == 'typed':
            text = row['text']
        elif kind == 'name':
            text = entries.render_command(entries.Command(body.name, body.args, row['form']))
        elif kind == 'output':
            output = entries.CommandOutput(row.get('text', body.output), row['stream'], row['launch'])
            text = entries.render_command_output(output)
        else:
            text = row.get('content', body.expansion)
        if row.get('system'):
            self.session.system('local_command', at=entry.at, marks={**marks, 'content': text})
        elif kind == 'caveat':
            self._heading(text, entry, marks, row)
        elif kind == 'typed' or kind == 'name' and (body.expansion is not None or opens):
            self.session.prompt(text, at=entry.at, marks=marks)
        else:
            self.session.note(text, at=entry.at, marks=marks)

    def _heading(self, text, entry, marks, native):
        """The hidden row before what a command did. It starts the command's turn, unless the command was typed before."""
        if native.get('asked'):
            self.session.note(text, at=entry.at, marks=marks, asked=True)
        else:
            self.session.prompt(text, at=entry.at, marks=marks)

    def _user_shell(self, entry, body, native, place):
        rows = native.get('rows') if self.own else None
        first, *more = rows or (LOCAL, LOCAL)
        say = self.session.prompt if self._first(entry) else self.session.note
        say(entries.SHELL_INPUT.render(command=body.command), at=entry.at, marks=first)
        if more and (rows or any(said is not None for said in (body.output, body.stderr, body.exit_code))):
            said = entries.ShellOutput(body.output or '', body.stderr or '', body.exit_code)
            self.session.note(entries.render_shell_output(said), at=entry.at, marks=more[0])

    def _ran(self, entry):
        """The scheduled prompt right after a command in its turn: the command is a /loop wake-up's, and its firing comes first.
        Not among what a compaction kept, which is written in the order it was kept."""
        if self.scope.within:
            return None
        refs = [each.ref for each in self.turn.entries]
        place = refs.index(entry.ref) if entry.ref in refs else None
        after = self.turn.entries[place + 1] if place is not None and place + 1 < len(refs) else None
        return after if after is not None and isinstance(after.body, nt.ScheduledPrompt) else None

    def _scheduled_prompt(self, entry, body, native, place):
        if self.fired is not None and self.fired[0] == id(entry):  # its firing and its command are written: under the command
            marks, self.fired = self.fired[1], None
            self.session.note(body.prompt, at=entry.at, marks=marks)
            return
        fire, marks = self._firing(entry, body, native)
        if fire:
            self.session.system('scheduled_task_fire', at=body.fired_at or entry.at, marks=fire)
        self.session.prompt(body.prompt, at=entry.at, marks=marks)

    def _firing(self, entry, body, native):
        """A scheduled prompt's firing row and its own marks, as Claude stores them. Told once: it ends the schedule's wait."""
        timer, schedule = body.kind != 'cron', body.schedule_id
        # What a compaction kept has fired before, and is no second firing.
        made = self.schedules.get(schedule) if self.scope.within else self.schedules.fired(schedule, self.ctx.at, wakeup=timer)
        fire, marks = native.get('fire'), self._marks(native)
        if not self.own:
            if made is not None:  # as Claude has it: another harness's timer can be a job here, and a job has an ID of Claude's
                timer, schedule = made.form == WAKEUP, made.job_id or schedule
            when = _local(body.fired_at or entry.at)
            fire = {'content': entries.FIRED['timer' if timer else 'cron'].render(when=when), 'isMeta': False,
                    'prompt': body.prompt, 'taskId': schedule, **({'taskKind': 'loop', 'cronKind': 'loop'} if timer else {})}
            marks = {**FIRED, 'scheduledTaskId': schedule}
            fire, marks = ({key: value for key, value in each.items() if value is not None} for each in (fire, marks))
        return fire, marks

    # Compactions and the ends of turns.

    def _compaction(self, entry, body, native, place):
        self._settle()
        metadata, said, text = native.get('metadata'), native.get('summary'), body.summary
        if not self.own or metadata is None:
            # 0 is what Claude itself puts in where the count is missing, and it shows none then.
            metadata = {'trigger': 'manual' if body.trigger == 'person' else 'auto', 'preTokens': 0}
        self.session.boundary(metadata, at=entry.at, marks=self._marks(native))
        boundary = self.session.last()
        if said is not None:
            self._summary(entry, text, said)
            text = None
        elif not self.own:
            if body.instructions:
                self.ctx.lost('compaction', 'instructions')
            if text is None and body.opaque is not None:
                self.ctx.lost('the summary of a compaction, which only its own harness can read')
                text = NO_SUMMARY
            elif text is None and not body.kept:
                self.ctx.lost('what came before a compaction that left neither a summary nor messages')
                text = NOTHING_LEFT
        if text is not None:  # with none, what it kept says all there is, as a plugin's summaries do
            self._summary(entry, text, kept=bool(body.kept))
        turn, about = self.turn, self.session.about
        kept_at = [(*about[:2], number) if about is not None else None for number in range(len(body.kept))]
        self._walk([(turn, each) for each in body.kept], kept_at, within=True)
        named = boundary.get('compactMetadata') or {}
        if self.own and about is not None and (named.get('preservedMessages') or named.get('preservedSegment')):
            self.renamed.append((boundary, entry.ref, [(each.ref, at) for each, at in zip(body.kept, kept_at)]))
        self.turn, self.ctx.harness, self.session.about = turn, _harness(turn), about
        self.last = _milliseconds(entry.at) or self.last
        self.schedules.compacted()
        self._carry(entry.at)

    def _summary(self, entry, text, said=None, kept=False):
        """A compaction's summary in Claude's words, or as Claude stored it when `said` has that."""
        said = {'marks': {}, 'kept': kept, 'values': {}} if said is None else said
        text = said['content'] if 'content' in said else entries.render_compaction(
            entries.Summary(text, said['kept'], said['values']))
        self.session.note(text, at=entry.at, marks={
            **said['marks'], 'isCompactSummary': True, 'isVisibleInTranscriptOnly': True})

    def _end(self, turn, part, what):
        """Something that happened to a turn and has no entry: it was interrupted, it failed, or it ended."""
        at = turn.ended_at
        if part == 'interrupted':
            self.session.note(_stopped(what['text']), at=at, marks=what['marks'])
        elif part == 'unanswered':  # what Claude writes under a prompt that got no reply, once the session goes on
            self._settle()
            self.session.text(entries.NO_RESPONSE, at=at, group=('unanswered', turn.id), marks=(what or {}).get('marks'),
                              message={**(what or {}).get('message', {}), 'model': '<synthetic>'})
        elif part == 'error' and what is None:  # another harness's: as Claude's API error, which the model is never sent
            self._settle()
            self.session.text(turn.end_reason, at=at, group=('error', turn.id), marks={'isApiErrorMessage': True},
                              message={'model': '<synthetic>'})
        elif part == 'error':
            self._settle()
            self.session.text(turn.end_reason, at=at, group=('error', turn.id), marks=what['marks'],
                              message={**what['message'], 'model': '<synthetic>'})
        else:
            self.session.system('turn_duration', at=at, marks=what['marks'])


def _harness(turn):
    """The harness that a turn came from. One that doesn't say isn't Claude's: Claude's own entries go back as the rows they
    were, so another harness's instructions would become a message of the person."""
    return turn.source_harness or 'other'


def _sourced(transcript, rows, sources):
    """The pairs that `linked` gives, for every row and then for each entry without one."""
    homes, pairs = {}, []
    for row, source in zip(rows, sources):
        if source is not None and source[2] is None:
            homes.setdefault(source[:2], row['uuid'])
    beside = {}
    for number, turn in enumerate(transcript.turns):
        row = next((homes[number, place] for place in range(len(turn.entries)) if (number, place) in homes), None)
        for place, entry in enumerate(turn.entries):
            if (number, place) in homes:
                row = homes[number, place]
            elif row is not None and not entry.abandoned:
                beside.setdefault(row, []).append((number, place, None))
    for row, source in zip(rows, sources):
        pairs.append((row['uuid'], source))
        pairs += [(row['uuid'], each) for each in beside.pop(row['uuid'], ())]
    return pairs


def _scope(said, within):
    """Which result belongs to which call. A call's ID can come again after a compaction, so the latest call counts."""
    results, paired, calls = {}, set(), {}
    early = {}
    for place, entry in enumerate(said):
        body = None if isinstance(entry, tuple) or entry.abandoned else entry.body
        if isinstance(body, nt.ToolCall):
            calls[body.call_id] = place
            if body.call_id in early:
                at = early.pop(body.call_id)
                results[place] = said[at]
                paired.add(at)
        elif isinstance(body, nt.ToolResult):
            call = calls.get(body.call_id)
            if call is None:
                early[body.call_id] = place
            elif call not in results:
                results[call] = entry
                paired.add(place)
    return _Scope(results, paired, within)


def _in_order(turns):
    """What was said as `(turn, entry)`, in its order, and as `(turn, (part, what))` what happened to a turn. A turn can
    go on after a later one began, as it does around a command run meanwhile: the reader says which entry came
    before."""
    plain, behind = [], {}  # `behind`: the ref of an entry: what comes right after it
    known = {entry.ref for turn in turns for entry in turn.entries}  # in a part of a conversation, another may be named
    for turn in turns:
        own = _harness(turn) == 'claude'
        refs = {entry.ref for entry in turn.entries if entry.ref}
        for end in _ends(turn, own, goes_on=turn is not turns[-1]):
            after = end[1].get('after') if own else None
            behind.setdefault(after if after in refs else (id(turn), 'end'), []).append((turn, end))
        for entry in turn.entries:
            after = kept(entry.native).get('after') if own else None
            if after not in known or after is None:
                plain.append((turn, entry))
            else:
                behind.setdefault(after, []).append((turn, entry))
        plain.append((turn, None))
    said = []
    for place, (turn, entry) in enumerate(plain):
        ref = entry.ref if entry is not None else (id(turn), 'end')
        if entry is not None:
            said.append((turn, entry))
            if ref is None or plain[place + 1][1] is not None and plain[place + 1][1].ref == ref:
                continue  # another part of the same row follows
        waiting = [iter(behind.pop(ref, ()))]
        while waiting:
            if (each := next(waiting[-1], None)) is None:
                waiting.pop()
                continue
            said.append(each)
            if isinstance(each[1], nt.Entry):
                waiting.append(iter(behind.pop(each[1].ref, ())))
    return said + [each for left in behind.values() for each in left]


def _ends(turn, own, goes_on=False):
    """What happened to a turn, as Claude has a row for it. A turn that got no reply and nothing else to end it is
    followed by Claude's words for that, as Claude writes them when the session goes on: else the next prompt hangs on
    this one with nothing between, which is how Claude stores prompts it sent in one request."""
    if own:
        native = kept(turn.native)
        if 'unanswered' in native:
            yield 'unanswered', native['unanswered']
        yield from (('interrupted', each) for each in native.get('interrupted') or ())
        if 'error' in native and turn.end_reason:
            yield 'error', native['error']
        if 'ended' in native:
            yield 'ended', native['ended']
        return
    start, stop = _milliseconds(turn.started_at), _milliseconds(turn.ended_at)
    timed = start is not None and stop is not None and start <= stop
    if turn.end_state == 'interrupted':
        yield 'interrupted', {'text': entries.INTERRUPTED[_in_a_call(turn)], 'marks': HARNESS}
    elif turn.end_state == 'error' and turn.end_reason:
        yield 'error', None
    elif turn.end_state == 'finished' and turn.kind == 'prompt' and timed:
        yield 'ended', {'marks': {'durationMs': stop - start}}
    elif goes_on and turn.kind == 'prompt' and not any(isinstance(entry.body, (nt.Text, nt.Thinking, nt.ToolCall))
                                                       for entry in turn.entries):
        yield 'unanswered', None


def _stopped(text):
    """Claude's words for an interruption, as it stores them. Stored as a string, its rewind list offers them as a prompt."""
    return [{'type': 'text', 'text': text}]


def _in_a_call(turn):
    """Whether the person stopped a turn while a tool ran, or while the model wrote."""
    bodies = [entry.body for entry in turn.entries if not entry.abandoned]
    answered = {body.call_id: body for body in bodies if isinstance(body, nt.ToolResult)}
    calls = [body for body in bodies if isinstance(body, nt.ToolCall)]
    if any(body.call_id not in answered for body in calls):
        return True
    last = next((body for body in reversed(bodies) if isinstance(body, (nt.ToolResult, nt.Text, nt.Thinking))), None)
    return isinstance(last, nt.ToolResult) and last.interruption is not None


def _local(at):
    """A time as Claude writes it on the screen: `Dec 10 5:25pm`."""
    try:
        moment = datetime.fromisoformat(at).astimezone()
    except (TypeError, ValueError):
        moment = datetime.now()
    return f"{moment:%b} {moment.day} {moment.hour % 12 or 12}:{moment:%M}{'am' if moment.hour < 12 else 'pm'}"
