"""Write a normalized transcript as a new Antigravity conversation that `agy --conversation` can resume.

`write_normalized_session` builds the conversation database and its media files in memory and returns their bytes. It
writes nothing to Antigravity's home.

How a transcript becomes steps:
- The entries of one assistant reply become one PLANNER_RESPONSE, then one GENERIC step for each answered call.
- Each other entry becomes one step of its own: USER_INPUT, SYSTEM_MESSAGE or CHECKPOINT.
- The serializer drops a PLANNER_RESPONSE that is cancelled or failed, text and calls alike. One that Antigravity stored
  so stays so. What another harness's model said before it was cut short is DONE, and an empty step after it is cancelled.

A turn Antigravity wrote itself (`source_harness == 'agy'`) is rebuilt from the same typed entries, so an edited
transcript is never overridden. What its native payloads hold beyond them, such as signatures, usage and tool payloads, is
added where the rebuilt step still says the same.
"""
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime, timezone
from functools import cached_property
import json
from math import isfinite
from pathlib import Path
import re
from typing import Any
from urllib.parse import unquote
from uuid import uuid4

from ... import normalized_transcript as nt
from ...session_ids import normalize_session_id
from ..types import NormalizedWriteBoundary, WrittenRowLink
from . import db, proto, storage
from . import norm_formats as fmt
from .norm_media import Limits, MediaStore, Placed


SCHEMA_VERSIONS = (1,)
CATALOG_VERSIONS = (1,)

_TRAJECTORY_CASCADE = 4
_SLASH_SYSTEM, _SLASH_SKILL = 1, 2
_STOP_PATTERN = 2  # how every reply that ended normally is stored, with tool calls or without

# The call blocks up to this long before it goes to the background; 10 s is the most the tool allows.
_LONGEST_WAIT_MS, _SHORTEST_WAIT_MS = 10_000, 500
_FOREGROUND_PAUSE_MS = 10_000
_LONG_CALL_MS = 10_000  # a result says how long the call took from here on

_PROMPT_LOST = ('Task text lost in transcript; see the surrounding messages for what this agent was asked to do.')
_NO_ERROR_TEXT = 'the call failed; no error text was recorded'
_UNCHANGED = 'The file has not changed since it was last read. Its contents are in the earlier read_file result.'
_SUMMARY_LOST = 'The summary of the earlier conversation is unavailable.'
_WORKSPACES = {'none': 'inherit', 'worktree': 'branch', 'shared': 'share'}
_TASK_STATES = {
    **dict.fromkeys(('running', 'in_progress', 'pending'), 'RUNNING'),
    **dict.fromkeys(('completed', 'finished', 'succeeded', 'done'), 'DONE'),
    **dict.fromkeys(('failed', 'error'), 'ERROR'),
    **dict.fromkeys(('killed', 'cancelled', 'canceled', 'stopped', 'terminated'), 'CANCELED')}

_GOAL_ENDS = ('goal_met', 'goal_paused', 'goal_cleared')
# What another harness's `/goal` takes in place of a goal.
_GOAL_CLOSING_ARGS = frozenset({'clear', 'cancel', 'stop', 'pause', 'off', 'end', 'reset', 'none'})

StepType, Status, Source = proto.CortexStepType, proto.CortexStepStatus, proto.CortexStepSource
# Steps the serializer leaves out when a reply has them.
_DROPPED = (Status.INVALID, Status.CANCELED, Status.ERROR, Status.INTERRUPTED)
# Steps a conversation was closed in the middle of. Nothing runs them in the new one.
_UNFINISHED = (Status.PENDING, Status.RUNNING, Status.GENERATING, Status.WAITING, Status.QUEUED)


def _fields(text: str) -> dict[str, str]:
    """`field: name name` lines as each native name's field."""
    return {name: field for line in text.strip().splitlines() for field, names in [line.strip().split(': ')]
            for name in names.split()}


_PLACE = 'path: filepath absolutepath targetfile path documentpath\nenvironment_id: environmentid\n'
_SERVER = 'server: server servername\nenvironment_id: environmentid\n'
_MEMORY = _PLACE + '''store: scope store
    expected_version: expectedversion expectedetag etag
    doc_type: type doctype
    limit: limit
    cursor: cursor
    '''
# The typed field that holds each native argument, as `norm_read` maps them. Names are in lower case, with no underscore.
# An argument that isn't here has no typed field, such as the summary Antigravity asks for with every call.
_TYPED_ARGS = {name: _fields(text) for name, text in {
    'run_command': '''command: commandline command
        description: description toolsummary
        wait_ms_before_async: waitmsbeforeasync
        timeout_ms: timeoutms
        notification_timeout_s: notificationtimeouts notificationtimeoutseconds
        daemon: daemon isdaemon
        environment_id: environmentid
        sandbox_mode: bypasssandbox''',
    'manage_task': '''action: action kind
        task_id: taskid id
        input: input stdin
        wait_ms: waitms
        max_output_tokens: maxoutputtokens''',
    'read_file': _PLACE + '''start_line: startline
        end_line: endline
        byte_offset: byteoffset
        pages: pages
        allow_large: allowlarge
        image_detail: imagedetail''',
    'write_file': _PLACE + '''content: codecontent content text
        overwrite: overwrite
        append: append
        artifact_metadata: artifactmetadata requestfeedback''',
    'edit_file': _PLACE + '''edits: edits replacementchunks target oldstring targetcontent
        edits: replacement newstring replacementcontent
        replace_all: replaceall
        artifact_metadata: artifactmetadata requestfeedback''',
    'search_web': '''query: query searchquery
        queries: queries
        allowed_domains: domain alloweddomains
        blocked_domains: blockeddomains''',
    'ask_question': 'questions: questions',
    'update_steps': '''items: steps items
        explanation: explanation''',
    **dict.fromkeys(('enter_plan_mode', 'exit_plan_mode'), '''plan: plan
        file_path: planfile filepath path
        reason: reason
        allowed_prompts: allowedprompts'''),
    'invoke_subagent': '''name: role name
        prompt: prompt task
        label: description label
        agent_type: typename type agenttype subagenttype
        model: model
        count: count
        fork_context: fork
        isolation: workspace''',
    'send_message': '''to: recipient to role conversationid
        message: message content
        summary: summary
        wake: wake
        interrupt: interrupt''',
    'define_subagent': '''name: name type
        description: description
        system_prompt: systemprompt
        enable_write_tools: enablewritetools
        enable_subagent_tools: enablesubagenttools
        enable_mcp_tools: enablemcptools''',
    'manage_subagents': '''mode: action
        targets: conversationids roles targets role target conversationid agent''',
    'call_mcp_tool': _SERVER + '''tool: tool toolname name
        arguments: arguments toolarguments input argumentsjson''',
    'list_resources': _SERVER + 'cursor: cursor',
    'read_resource': _SERVER + 'uri: uri resourceuri',
    'schedule': '''prompt: prompt message
        cron: cron cronexpression
        delay_seconds: durationseconds delayseconds seconds delay
        max_iterations: maxiterations
        end_early_on: timercondition endearlyon condition
        outlive_task: isdaemon outlivetask
        exact_timing: exacttiming
        reason: reason
        quiet: quiet
        replaces: replaces''',
    'memory_read': _MEMORY + '''start_line: startline
        max_lines: maxlines''',
    'memory_write': _MEMORY + '''mode: mode operation op
        content: content
        old_text: oldtext target
        new_text: newtext replacement
        description: description''',
    'memory_delete': _MEMORY + 'reason: reason',
    'memory_search': _MEMORY + '''queries: query queries list
        match_mode: matchmode
        context_lines: contextlines
        case_sensitive: casesensitive
        normalized: normalized''',
    'generate_image': '''prompt: prompt
        reference_image_paths: referenceimagepaths imagepaths
        name: name imagename filename
        aspect_ratio: aspectratio
        transparent_background: transparentbackground
        include_recent_images: includerecentimages
        animated: animated''',
    'run_workflow': '''script: script code
        script_path: scriptpath path workflowpath
        name: name
        args: args arguments
        resume_run_id: resumerunid runid
        working_dir: workingdir cwd
        description: description
        wait_ms_before_async: waitmsbeforeasync''',
}.items()}


@dataclass(frozen=True)
class WrittenSession:
    """A new conversation: its ID, its files by path relative to Antigravity's home, and what could not be carried.

    `written` links each step to the entries it was made of, so the store need not read the conversation back.
    """
    native_id: str
    files: dict[str, bytes]
    lost: tuple[str, ...]
    written: NormalizedWriteBoundary


def write_normalized_session(
    transcript: nt.NormalizedTranscript, *, model: str | None = None, cwd: str | None = None,
    settings: Mapping[str, Any] | None = None, target_provenance: Mapping[str, Any] | None = None,
    home: str | Path | None = None, native_id: str | None = None, now: str | None = None,
) -> WrittenSession:
    """Build a resumable conversation from `transcript`. Nothing is written to disk.

    `model` is the model to resume with. Antigravity takes it at launch and it is not stored. `cwd` is the folder to
    resume in.

    `settings` describes the target session:
    - `skip_tool_name_prefix`: True, or the MCP servers whose tools have no `mcp_<server>_` prefix.
    - `call_mcp_tool`: True, or the MCP servers reached through `call_mcp_tool`. Unset, a call keeps its stored form.
    - `media`: `max_bytes` and `max_side` for images, below Antigravity's own limits.

    `target_provenance` may name the target `account`; signed Antigravity reasoning stays across model and provider
    switches (as Antigravity itself keeps it in the DB) and is dropped on an account mismatch or cross-harness write.
    `home` is Antigravity's home, where the files will be placed: stored media are named by absolute path.

    `native_id` is the new conversation's ID, and a new one is made without it. `now` is an ISO time, and stands for the
    present where the transcript doesn't say when something happened.
    """
    if transcript.schema_version not in SCHEMA_VERSIONS:
        raise ValueError(f'Unsupported normalized transcript schema version {transcript.schema_version}')
    if transcript.catalog_version not in CATALOG_VERSIONS:
        raise ValueError(f'Unsupported normalized tool catalog version {transcript.catalog_version}')
    present = _parse_time(now) if isinstance(now, str) else None
    if now is not None and present is None:
        raise ValueError('now must be an ISO timestamp, with a date and a time')
    writer = _Writer(
        _encodable(transcript), settings or {}, target_provenance or {}, home or storage.agy_home(), model,
        present or (int(datetime.now(timezone.utc).timestamp()), 0),
        str(uuid4()) if native_id is None else normalize_session_id(native_id))
    return writer.write(cwd)


# Small helpers

def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _given(**values) -> dict[str, Any]:
    """The arguments that are set."""
    return {name: value for name, value in values.items() if value is not None}


def _selected(setting: Any, server: str) -> bool:
    return setting is True or isinstance(setting, Collection) and not isinstance(setting, str) and server in setting


def _parse_time(value: str | None) -> tuple[int, int] | None:
    """Seconds and nanoseconds of an ISO time, in UTC unless it says otherwise. None for anything else, and for a bare date.

    Antigravity's times have more digits than a datetime holds.
    """
    match = re.fullmatch(r'(.+?[T ].+?)(?:\.([0-9]{1,9})[0-9]*)?(Z|[+-][0-9]{2}:?[0-9]{2})?', value.strip()) if value else None
    if match is None:
        return None
    zone = match[3] or 'Z'
    try:
        at = datetime.fromisoformat(match[1] + ('+00:00' if zone == 'Z' else zone))
        return int(at.timestamp()), int((match[2] or '').ljust(9, '0'))
    except (ValueError, OverflowError):
        return None


def _stamp(at: tuple[int, int]) -> dict[str, int]:
    return {'seconds': at[0], **({'nanos': at[1]} if at[1] else {})}


def _encodable(value: Any) -> Any:
    """`value` without half surrogate pairs, which JSON transcripts can hold and protobuf text can't."""
    if isinstance(value, str):
        try:
            value.encode()
            return value
        except UnicodeEncodeError:
            return value.encode('utf-16-le', 'surrogatepass').decode('utf-16-le', 'replace')
    if is_dataclass(value):
        changed = {item.name: new for item in fields(value)
                   if (new := _encodable(old := getattr(value, item.name))) is not old}
        return replace(value, **changed) if changed else value
    if isinstance(value, Mapping):
        new = {_encodable(key): _encodable(item) for key, item in value.items()}
        return value if all(a is b and value[a] is new[b] for a, b in zip(value, new)) else new
    if isinstance(value, (list, tuple)):
        new = [_encodable(item) for item in value]
        return value if all(a is b for a, b in zip(value, new)) else type(value)(new)
    return value


def _uri(path: str | None) -> str | None:
    return Path(path).as_uri() if path and path.startswith('/') else path


def _path(uri: str) -> str:
    return unquote(uri.removeprefix('file://'))


def _arguments(call: proto.Message) -> dict[str, Any] | None:
    try:
        args = json.loads(call.get('arguments_json') or '')
    except ValueError:
        return None
    return args if isinstance(args, dict) else None


def _merged(tool: str, before: Mapping[str, Any], args: Mapping[str, Any], typed: Any) -> dict[str, Any]:
    """`args`, with the stored arguments that still hold: those the typed call has no field for, or says the same of."""
    if isinstance(typed, nt.StructuredOutputArgs) or isinstance(typed, nt.McpCallArgs) and not typed.indirect:
        return {**{key: args[key] for key in before if key in args}, **args}  # the stored arguments are the typed ones
    held = _TYPED_ARGS.get(tool, {})

    def field_of(key: str) -> str | None:
        name = held.get(key.casefold().replace('_', ''))
        return name if name and hasattr(typed, name) else None

    made, given = {}, dict(args)
    if 'Edits' in before and 'Target' in given:  # one edit can be written either way
        given['Edits'] = [{name: given.pop(name) for name in ('Target', 'Replacement')}]
    for key, value in before.items():
        name = field_of(key)
        twin = key if key in given else next((other for other in given if name and field_of(other) == name), None)
        if twin is not None:  # perhaps under an older name
            new = given.pop(twin)
            made[key if new == value else twin] = new
        elif name is None:
            made[key] = value
        else:
            now = getattr(typed, name)
            if value == (list(now) if isinstance(now, tuple) else now) or not value and not now:
                made[key] = value
    return {**made, **given}


def _lines(text: str) -> int:
    return text.count('\n') + (not text.endswith('\n')) if text else 0


def _opaque_message(payload: nt.OpaquePayload | None, format: str, schema: proto.MessageType) -> proto.Message | None:
    """A payload Antigravity's reader stored, when it has this format and is sound."""
    if payload is None or payload.harness != 'agy' or payload.format != format:
        return None
    try:
        return schema.parse(payload.data)
    except proto.InvalidProto:
        return None


# The signatures in a stored step, and the parts of a reply that can hold more of them and have no schema to look into.
_SIGNATURES = frozenset({'signature', 'thought_signature', 'thinking_signature'})
_SEALED = frozenset({'steps', 'passback_context', 'side_channels'})


def _unsigned(stored: proto.Message) -> proto.Message:
    """A reply, call or result as Antigravity stored it, without what may not be sent when signatures are refused.

    A step can hold several copies of a call, each with a signature. Everything else in it stays as it is.
    """
    changed: dict[str, Any] = {}
    for name in dict.fromkeys(spec.name for item in stored.fields if (spec := stored.schema._by_number.get(item.number))):
        value = stored.get(name)
        if name in _SIGNATURES or name in _SEALED:
            changed[name] = None
        elif isinstance(value, proto.Message):
            if (new := _unsigned(value)) is not value:
                changed[name] = new
        elif isinstance(value, tuple) and any(isinstance(item, proto.Message) for item in value):
            new = tuple(_unsigned(item) for item in value)
            if any(a is not b for a, b in zip(value, new)):
                changed[name] = new
    return stored.replace(**changed) if changed else stored


# One call, ready to store

@dataclass(frozen=True)
class _Notice:
    """A system message that follows a call's results."""
    message: str
    sender: str
    content: str
    media: tuple[proto.Message, ...] = ()


@dataclass(frozen=True)
class _Native:
    """One native call. `step` is None when no result is stored; `original` is the pair to restore as it was."""
    name: str
    args: Mapping[str, Any]
    step: fmt.StepText | None = None
    media: tuple[proto.Message, ...] = ()
    payload: proto.Message | None = None
    duration_ms: float | None = None
    full_output: str | None = None
    notices: tuple[_Notice, ...] = ()
    foreign: bool = False
    original: tuple[proto.Message | None, proto.Message | None] | None = None
    notes: tuple[str, ...] = ()  # what stands for media an `original` result had
    moved: tuple[tuple[str, str], ...] = ()  # paths the stored result names, and where those files are now

    @property
    def answered(self) -> bool:
        return self.step is not None or bool(self.original and self.original[1])


class _Body:
    """A result's content, placed once: what is text, and what became a media file."""

    def __init__(self, writer: '_Writer', parts: Iterable[nt.Part]):
        self._writer, self._parts = writer, tuple(parts)

    @cached_property
    def _placed(self) -> tuple[tuple[nt.Part, str | Placed], ...]:
        return tuple((part, item) for part in self._parts if (item := self._writer.place(part)) is not None)

    @property
    def items(self) -> tuple[str | Placed, ...]:
        return tuple(item for _, item in self._placed)

    @property
    def text(self) -> str:
        return '\n'.join(item for item in self.items if isinstance(item, str))

    @property
    def media(self) -> tuple[proto.Message, ...]:
        return tuple(item.media for item in self.items if isinstance(item, Placed))

    @property
    def notes(self) -> tuple[str, ...]:
        """The text that stands in place of media."""
        return tuple(item for part, item in self._placed if isinstance(item, str) and not isinstance(part, nt.TextPart))


@dataclass
class _Schedule:
    """A schedule the transcript made: whether it is a timer, what it runs on, and whether it can still fire."""
    timer: bool
    when: int | str
    prompt: str
    once: bool = False
    pending: bool = True


@dataclass
class _Scope:
    """Entries that are written one after the other: those of the turns, or what a compaction kept."""
    entries: tuple[nt.Entry, ...]
    answers: dict[int, nt.Entry]  # the result of each call, by the `id` of the call's entry
    at: nt.Entry | None = None  # the call or the compaction being written
    places: dict[int, int] = field(init=False)  # where each entry is, by its `id`
    asked: dict[str, list[tuple[int, nt.ToolResult]]] = field(init=False)  # where each script is asked about, and the answer

    def __post_init__(self) -> None:
        self.places, self.asked = {}, defaultdict(list)
        for place, entry in enumerate(self.entries):
            self.places.setdefault(id(entry), place)
            args = entry.body.arguments if id(entry) in self.answers else None
            if isinstance(args, nt.TaskControlArgs) and args.script and args.task_id and args.action != 'list':
                self.asked[args.task_id].append((place, self.answers[id(entry)].body))


@dataclass
class _Writer:
    transcript: nt.NormalizedTranscript
    settings: Mapping[str, Any]
    provenance: Mapping[str, Any]
    home: str | Path
    model: str | None
    present: tuple[int, int]
    native_id: str
    trajectory_id: str = field(default_factory=lambda: str(uuid4()))
    rows: list[db.StepRow] = field(default_factory=list)
    links: list[tuple[int, WrittenRowLink]] = field(default_factory=list)

    def __post_init__(self):
        self._lost: Counter[str] = Counter()
        self.media = MediaStore(self.native_id, self.home, self.lose, Limits.from_settings(self.settings.get('media')))
        self.schedules: dict[str, _Schedule] = {}
        self.refs: dict[str, int] = {}  # an Antigravity entry's old step, and its new index
        self.last_checkpoint: tuple[int, int] | None = None  # its number and its index
        self.harness: str | None = None
        self.execution = ''
        self.turn = 0  # the index of the turn being written
        self.sources: Sequence[nt.Entry] = ()  # the entries the next step is made of
        self.ahead: set[int] = set()  # the `id` of each result written before its own place was reached
        self.transcript = replace(self.transcript, turns=tuple(
            replace(turn, entries=_distinct(turn.entries)) for turn in self.transcript.turns))
        # Where each entry is, by its `id`.
        self.places = {id(entry): dict(turn_index=number, entry_index=index, turn_id=turn.id)
                       for number, turn in enumerate(self.transcript.turns) for index, entry in enumerate(turn.entries)}
        entries = [entry for turn in self.transcript.turns for entry in turn.entries if not entry.abandoned]
        self.used_ids = {entry.body.call_id for entry in entries if isinstance(entry.body, (nt.ToolCall, nt.ToolResult))}
        self.given_ids: set[str] = set()
        self.scopes = [self._entered([turn.entries for turn in self.transcript.turns])]
        times = (_parse_time(at) for turn in self.transcript.turns
                 for at in (turn.started_at, *(entry.at for entry in turn.entries if not entry.abandoned)))
        self.now = next((at for at in times if at), self.present)
        self.started = self.now
        self.goals = _goal_commands(self.transcript.turns)
        self.title_written = False

    @property
    def same(self) -> bool:
        return self.harness == 'agy'

    def lose(self, what: str) -> None:
        self._lost[what] += 1

    def unused(self, args: Any, *names: str) -> None:
        """Record the arguments Antigravity's tool has no place for."""
        for name in names:
            if getattr(args, name, None) not in (None, (), ''):
                self.lose(f'{args.tool_name}: {name}')

    def unsaid(self, detail: Any) -> None:
        """Record what a result holds beside its content, where only the content is written. Its status says how it ended, and
        how long it took is no loss."""
        ending = 'outcome' if hasattr(detail, 'outcome') else 'state'  # beside an outcome, a state is that of a task
        for item in fields(detail) if detail is not None else ():
            if item.name not in (ending, 'native', 'wall_time_ms', 'duration_ms') and getattr(detail, item.name):
                self.lose(f'{detail.tool_name}: {item.name}')

    @property
    def answers(self) -> dict[int, nt.Entry]:
        return self.scopes[-1].answers

    def _entered(self, turns: Sequence[Sequence[nt.Entry]]) -> _Scope:
        return _Scope(tuple(entry for entries in turns for entry in entries), self._pair(turns))

    def _pair(self, turns: Iterable[Iterable[nt.Entry]]) -> dict[int, nt.Entry]:
        """The result of each call, by the `id` of the call's entry.

        A later reply can use a call ID again. So a result answers the newest reply that has an open call for it, and of
        that reply's calls the first.
        """
        open_calls: dict[tuple[str, str], list[tuple[tuple, nt.Entry]]] = defaultdict(list)
        answers: dict[int, nt.Entry] = {}
        reply = 0
        for number, entries in enumerate(turns):
            for entry in entries:
                body = entry.body
                if entry.abandoned:
                    continue
                if not _is_reply(entry):
                    reply += 1
                if isinstance(body, nt.ToolCall) and not body.unanswered:
                    place = (number, entry.group_id or reply)
                    open_calls[body.call_id, body.tool].append((place, entry))
                elif isinstance(body, nt.ToolResult):
                    waiting = open_calls[body.call_id, body.tool]
                    if not waiting:
                        self.lose('a tool result whose call is not in the transcript')
                        continue
                    first = next(index for index, (place, _) in enumerate(waiting) if place == waiting[-1][0])
                    answers[id(waiting.pop(first)[1])] = entry
            reply += 1
        return answers

    # The whole conversation

    def write(self, cwd: str | None) -> WrittenSession:
        for self.turn, turn in enumerate(self.transcript.turns):
            self.harness, self.execution = turn.source_harness, str(uuid4())
            self.now = _parse_time(turn.started_at) or self.now
            first = len(self.rows)
            self.entries(turn.entries)
            self._ending(turn, self.rows[first:])
        if self.transcript.title and not self.title_written:
            self.lose('conversation title')
        data = db.write_database(
            db.TrajectoryMeta(self.trajectory_id, self.native_id, _TRAJECTORY_CASCADE), self.rows,
            trajectory_metadata_blob=self._trajectory_metadata(cwd))
        files = {f'conversations/{self.native_id}.db': data, **self.media.files}
        lost = tuple(text if count == 1 else f'{text} ({count} times)' for text, count in self._lost.items())
        return WrittenSession(self.native_id, files, lost, self._boundary())

    def _boundary(self) -> NormalizedWriteBoundary:
        """Where the written steps end, in the row IDs and the state that `normalize_incremental` goes on from."""
        from .norm_provider import written_turn_refs

        last = len(self.rows) - 1
        turns, preamble_started_at = written_turn_refs(self.rows)
        links = tuple(
            replace(link, turn_ref=turn[0], turn_kind=turn[1]) if (turn := turns.get(index)) is not None else link
            for index, link in self.links
        )
        return NormalizedWriteBoundary(
            through=self._row(last) if self.rows else None, rows=links,
            state=dict(version=1, trajectory_id=self.trajectory_id, last_step_idx=last,
                       ranges=[[self.trajectory_id, last]] if self.rows else []),
            preamble_started_at=preamble_started_at)

    def _row(self, index: int) -> str:
        return f'{self.trajectory_id}:step-{index}'

    def _trajectory_metadata(self, cwd: str | None) -> bytes:
        """A `CortexTrajectoryMetadata`, whose created_at (2) has no name in `proto`."""
        created = proto.encode_field(2, proto.WireType.LENGTH_DELIMITED,
                                     proto.Timestamp.build(**_stamp(self.started)).to_bytes())
        return created + proto.CortexTrajectoryMetadata.build(
            workspace_uris=[Path(cwd).absolute().as_uri()] if cwd else ()).to_bytes()

    def entries(self, entries: Sequence[nt.Entry]) -> None:
        """Write entries in order, a reply's as one step.

        A result goes right behind the reply that asked for it, also when something else was stored first. Antigravity pairs
        a call only with the results right behind its reply (`removeUnpairedToolCallsAndResults` in its serializer): with
        a message in between, its model sees neither the call nor the result.
        """
        live = [entry for entry in entries if not entry.abandoned]
        groups: dict[str, list[nt.Entry]] = defaultdict(list)
        for entry in live:
            if entry.group_id is not None and _is_reply(entry):
                groups[entry.group_id].append(entry)
        done: set[str] = set()
        pending: list[nt.Entry] = []

        def put(write: Callable[[tuple[nt.Entry, ...]], None], members: Iterable[nt.Entry]) -> None:
            before, late = len(self.rows), bool(self.ahead)
            write(tuple(members))
            if late and len(self.rows) > before:
                self.lose('the place of a message between a tool call and its result, which it now follows')

        def flush():
            if pending:
                put(self._reply, pending)
                pending.clear()

        index = 0
        while index < len(live):
            entry = live[index]
            index += 1
            if _is_reply(entry) and entry.group_id is not None:
                if entry.group_id not in done:
                    flush()
                    done.add(entry.group_id)
                    put(self._reply, groups[entry.group_id])
            elif _is_reply(entry):
                pending.append(entry)
            else:
                flush()
                self.ahead.discard(id(entry))
                # One Antigravity prompt can be several entries: a command, its text and the state it was typed in.
                together = [entry]
                while (self.same and entry.ref and index < len(live) and live[index].ref == entry.ref
                       and not _is_reply(live[index]) and not isinstance(live[index].body, nt.ToolResult)):
                    together.append(live[index])
                    index += 1
                put(self._other, together)
        flush()

    def _ending(self, turn: nt.Turn, rows: Sequence[db.StepRow]) -> None:
        """Mark a turn that was cut short or failed, unless its own steps do.

        Antigravity calls a turn interrupted when a step from its last reply on is. The model is sent nothing of a reply
        with such a status, so the mark is an empty reply, which also holds the reason.
        """
        if turn.end_state not in ('interrupted', 'error') or not rows:
            return
        if self.same and turn.end_reason == 'newer_turn':  # read off the steps that are there, not off a mark
            return
        last = max((index for index, row in enumerate(rows) if row.step_type == StepType.PLANNER_RESPONSE), default=0)
        if turn.end_state == 'interrupted':
            status, marked = Status.CANCELED, any(row.status in (Status.CANCELED, Status.INTERRUPTED) for row in rows[last:])
        else:  # a failed call doesn't fail its turn
            status, marked = Status.ERROR, rows[last].status in (Status.ERROR, Status.INVALID)
        if not marked:
            self.sources = ()
            self.add(StepType.PLANNER_RESPONSE, status, at=turn.ended_at, source=Source.MODEL,
                     error=turn.end_reason or '', planner_response={})

    # Steps

    def add(self, kind: StepType, status: int, *, at: str | None, source: Source, base: proto.Message | None = None,
            metadata: Mapping[str, Any] | None = None, ref: str | None = None, error: str = '',
            content_id: str | None = None, task_details: proto.Message | None = None, **payload) -> int:
        """Append a step. `base` is the original step, whose other fields are kept; its IDs never are.

        Antigravity shows the model a step's `task_details` in place of its result, whatever the status. So they are never
        taken from `base` unasked.
        """
        index = len(self.rows)
        self.now = _parse_time(at) or self.now
        ids = dict(execution_id=self.execution, model_api_content_id=content_id or str(uuid4()),
                   source_trajectory_step_info=dict(trajectory_id=self.trajectory_id, cascade_id=self.native_id,
                                                    **({'step_index': index} if index else {})))
        original = base.get('metadata') if base else None
        if original:
            described = original.replace(**ids, **(metadata or {}))
            described = described if described.get('created_at') else described.replace(created_at=_stamp(self.now))
        else:
            described = proto.CortexStepMetadata.build(created_at=_stamp(self.now), source=source, **ids,
                                                       **(metadata or {}))
        kept = base.get('error') if base and _short_error(base) == error else None
        values = dict(type=kind, status=status, metadata=described, task_details=task_details,
                      error=kept or (dict(short_error=error) if error else None), **payload)
        step = base.replace(**values) if base else proto.CortexStep.build(**values)
        self.rows.append(db.StepRow.from_step(index, step))
        places = [self.places[id(entry)] for entry in self.sources] or [
            dict(turn_index=self.turn, turn_id=self.transcript.turns[self.turn].id)]
        self.links += [(index, WrittenRowLink(native_row=self._row(index), **place)) for place in places]
        if self.same and ref:
            self.refs.setdefault(ref, index)
        return index

    def _base(self, entry: nt.Entry, payload: nt.OpaquePayload | None = None) -> proto.Message | None:
        """The original step of an entry Antigravity wrote."""
        return _opaque_message(payload or entry.native, 'agy-step-v1', proto.CortexStep) if self.same else None

    # Parts

    def place(self, part: nt.Part) -> str | Placed | None:
        """Text, a stored file, or a note in place of what can't be stored."""
        if isinstance(part, nt.TextPart):
            return part.text
        if isinstance(part, nt.ResourceLinkPart):
            self.lose(f'a link to an MCP resource: {part.uri}')
            return None
        if isinstance(part, nt.OpaquePayload):
            self.lose(f'content only {part.harness or "its own harness"} can read')
            return fmt.MCP_RESULT_LOST
        if isinstance(part, nt.ResourcePart) and part.text is not None:
            return part.text
        placed = self.media.place(part, native=self.same)
        return placed if placed.media else placed.text

    def _prompt(self, parts: Iterable[nt.Part]) -> tuple[str, tuple[proto.Message, ...]]:
        """A message's text and media. Antigravity keeps media beside the text, so their places in it are lost."""
        items = [item for part in parts if (item := self.place(part)) is not None]
        return (fmt.prompt_text(item if isinstance(item, str) else None for item in items),
                tuple(item.media for item in items if isinstance(item, Placed)))

    # Replies

    def _reply(self, members: tuple[nt.Entry, ...]) -> None:
        """One PLANNER_RESPONSE with the calls it made, their results, and what those started."""
        first = members[0]
        base = self._base(first)
        signed = self._signed_for_target(members)
        base = base if signed or base is None else _unsigned(base)
        calls: list[tuple[proto.Message, _Native, nt.Entry | None, bool, nt.Entry]] = []
        self.next_result = len(self.rows) + 1
        for entry in members:
            if isinstance(entry.body, nt.ToolCall):
                self.scopes[-1].at = entry
                result = self.answers.get(id(entry))
                natives = self.convert(entry.body, result.body if result else None)
                for call_id, native in zip(self._call_ids(entry.body.call_id, len(natives)), natives):
                    chat_call = self._chat_call(call_id, native, entry.body)
                    unchanged = self._unchanged(chat_call, entry.body, result)
                    chat_call = chat_call if signed else _unsigned(chat_call)
                    calls.append((chat_call, native, result, unchanged, result or entry))
                    self.next_result += native.answered
        came_back = [self._place(result) for _, _, result, *_ in calls if result]
        if came_back != sorted(came_back):
            self.lose('the order of parallel tool results, which is now that of their calls')
        texts, media = [], []
        for entry in members:
            if isinstance(entry.body, nt.Text):
                text, files = self._prompt(entry.body.parts)
                texts += [text] if text else []
                media += files
        response = dict(response='\n\n'.join(texts) or None, tool_calls=[call for call, *_ in calls], media=media)
        usage = next((entry.usage for entry in members if entry.usage), None)
        original = base.get('planner_response') if base else None
        content_id = str(uuid4())
        planner = self._thinking(members, original, response, content_id, signed)
        metadata = None
        if base is None and self.same:
            metadata = _given(generator_model=_model_number(members), **_usage(usage))
        if any(response.values()) or planner.get('thinking') or planner.get('thinking_signature') or base and usage:
            dropped = base is not None and base.get('status') in _DROPPED
            self.sources = members
            self.add(StepType.PLANNER_RESPONSE, base.get('status') if dropped else Status.DONE, at=first.at,
                     source=Source.MODEL, base=base, metadata=metadata, ref=first.ref, content_id=content_id,
                     error=_short_error(base) if dropped else '', planner_response=planner)
        for call, native, result, unchanged, source in calls:
            if native.answered:
                self.sources = (source,)
                self._result(call, native, result or first, unchanged, signed)
        for _, native, result, _, source in calls:
            self.sources = (source,)
            if result:
                self.ahead.add(id(result))
            for notice in native.notices:
                self._system(notice.message, 'task_notification', at=(result or first).at, sender=notice.sender,
                             content=notice.content, media=notice.media)

    def _place(self, entry: nt.Entry) -> tuple[int, int, int]:
        """Where an entry is in the transcript, to sort by."""
        place = self.places[id(entry)]
        return place['turn_index'], place['entry_index'], place.get('kept_index', 0)

    def _thinking(self, members: Sequence[nt.Entry], original: proto.Message | None,
                  response: dict[str, Any], content_id: str, signed_for_target: bool) -> proto.Message:
        """The planner response, with reasoning only Antigravity may send back, and only where its signature belongs.

        Reasoning from another harness is left out even as readable text: with some models the serializer sends reasoning
        that has no signature.
        """
        known = dict(response_fields := {name: value or None for name, value in response.items()},
                     message_id=content_id, stop_reason=_STOP_PATTERN)
        signed: dict[str, Any] = {}
        refused = False
        for entry in members:
            if not isinstance(entry.body, nt.Thinking):
                continue
            opaque = entry.body.opaque
            stored = _opaque_message(opaque, 'agy-thinking-v1', proto.CortexStepPlannerResponse) if self.same else None
            if stored is None or not signed_for_target:
                refused = True
                self.lose(f'reasoning from {self.harness or "an unknown harness"}')
                continue
            signed.setdefault('thinking', entry.body.text)
            for name in ('signature', 'thinking_signature', 'raw_thinking', 'thinking_redacted', 'thinking_duration'):
                if (value := stored.get(name)) is not None:
                    signed.setdefault(name, value)
        if original is None:
            return proto.CortexStepPlannerResponse.build(**known, **signed)
        unsigned = dict.fromkeys(('thinking', 'signature', 'thinking_signature', 'raw_thinking', 'thinking_redacted',
                                  'thinking_duration'))
        calls = [(call.get('id'), call.get('name'), call.get('arguments_json')) for call in response['tool_calls']]
        stored_calls = [(call.get('id'), call.get('name'), call.get('arguments_json')) for call in original.get('tool_calls')]
        same = (original.get('response') or None) == response_fields['response'] and calls == stored_calls
        # `steps` holds the reply a second time and is preferred by the serializer, so it stays only while it agrees.
        kept = {} if same and not refused else {'steps': None, 'modified_response': None, 'passback_context': None}
        return original.replace(**{**unsigned, **signed, **known, 'stop_reason': original.get('stop_reason'), **kept})

    def _signed_for_target(self, members: Sequence[nt.Entry]) -> bool:
        """Whether this reply's signatures stay in the written DB.

        Across harnesses opaque thinking is never written. Within Antigravity, a native `/model` switch keeps earlier
        thinking and signatures in the DB tagged with each step's `generator_model` (`TrajectoryChatConverter` filters
        incompatible steps at send time), so model and provider switches stay kept while account mismatches fail closed.
        """
        if not self.same:
            return False
        payloads = [entry.body.opaque for entry in members if isinstance(entry.body, nt.Thinking) and entry.body.opaque]
        wanted = self.provenance.get('account')
        found = [payload.account for payload in payloads] or [None]
        return all(value == wanted for value in found)

    def _call_ids(self, call_id: str, count: int) -> tuple[str, ...]:
        """The IDs to store. One call keeps its own ID when Antigravity can hold it and no earlier call has it."""
        if count == 1 and re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', call_id) and call_id not in self.given_ids:
            ids = (call_id,)
        else:
            ids = fmt.split_call_ids(call_id, count, self.used_ids | self.given_ids)
        self.given_ids.update(ids)
        return ids

    def _chat_call(self, call_id: str, native: _Native, body: nt.ToolCall) -> proto.Message:
        if native.original and native.original[0]:
            call = native.original[0]
            return call if call.get('id') == call_id else call.replace(id=call_id)
        stored = _opaque_message(body.native, 'agy-tool-call-v1', proto.ChatToolCall) if self.same else None
        if stored and stored.get('name') == native.name:
            before = _arguments(stored)
            args = _merged(native.name, before or {}, native.args, body.arguments)
            if args == before:
                return stored if stored.get('id') == call_id else stored.replace(id=call_id)
            return stored.replace(id=call_id, arguments_json=_json(args))
        return proto.ChatToolCall.build(id=call_id, name=native.name, arguments_json=_json(dict(native.args)))

    def _unchanged(self, call: proto.Message, body: nt.ToolCall, result: nt.Entry | None) -> bool:
        """Whether a call is still the one Antigravity stored, so that what it stored about the result belongs to it."""
        base = self._base(result, result.body.native) if result else None
        metadata = base.get('metadata') if base else None
        copies = (_opaque_message(body.native, 'agy-tool-call-v1', proto.ChatToolCall) if self.same else None,
                  metadata.get('tool_call') if metadata else None)  # often without its arguments
        stored = [copy for copy in copies if copy and copy.get('arguments_json')]
        return bool(stored) and all(
            copy.get('name') == call.get('name') and _arguments(copy) == _arguments(call) for copy in stored)

    def _result(self, call: proto.Message, native: _Native, entry: nt.Entry, unchanged: bool, signed: bool) -> None:
        """The GENERIC step that answers one call."""
        body = entry.body if isinstance(entry.body, nt.ToolResult) else None
        if native.original and (original := native.original[1]):
            self._original_result(call, native, entry, original if signed else _unsigned(original))
            return
        step = native.step
        base = self._base(entry, body.native if body else None)
        base = base if signed or base is None else _unsigned(base)
        generic = base.get('generic') if base else None
        result = generic.get('result') if generic else None
        before = fmt.StepText(base.get('status'), result.get('result', '') if result else '',
                              _short_error(base)) if base else None
        if before:
            for old, new in native.moved:
                before = replace(before, result=before.result.replace(old, new))
        agrees = unchanged and before and before.status not in _UNFINISHED and _still_says(native.name, before, step)
        if agrees:
            result = _relocated(result, before.result, native.media) if result else None
            step = before
        else:
            result = proto.GenericStepResult.build(result=step.result or None, media=native.media, payload=native.payload,
                                                   full_output_uri=_uri(native.full_output))
        args = [{'key': key, 'value': value if isinstance(value, str) else _json(value)}
                for key, value in (_arguments(call) or {}).items()]
        metadata: dict[str, Any] = dict(tool_call=call)
        if not (base and base.get('metadata')):
            ended = _parse_time(entry.at) or self.now
            began = ended
            if native.duration_ms:
                nanos = ended[0] * 10 ** 9 + ended[1] - round(native.duration_ms * 10 ** 6)
                began = divmod(nanos, 10 ** 9)
            metadata |= dict(started_at=_stamp(began), completed_at=_stamp(ended))
        self.add(StepType.GENERIC, step.status, at=entry.at, source=Source.MODEL, base=base if agrees else None,
                 task_details=_background(base) if agrees else None, ref=entry.ref, metadata=metadata,
                 error=step.error, generic=dict(args=args, result=result))

    def _original_result(self, call: proto.Message, native: _Native, entry: nt.Entry, base: proto.Message) -> None:
        """A result only Antigravity can read, as it was, with its media moved to this conversation."""
        payload: dict[str, Any] = {}
        generic = base.get('generic')
        result = generic.get('result') if generic else None
        if result:
            text = '\n'.join((*((result.get('result'),) if result.get('result') else ()), *native.notes))
            payload['generic'] = generic.replace(result=_relocated(result, text, native.media))
        elif native.media:
            self.lose(f'{native.name}: media in a legacy result')
        status = Status.INTERRUPTED if base.get('status') in _UNFINISHED else base.get('status')
        self.add(base.get('type'), status, at=entry.at, source=Source.MODEL, task_details=_background(base), base=base,
                 ref=entry.ref, metadata=dict(tool_call=call), error=_short_error(base), **payload)

    # Everything that isn't a reply

    def _other(self, entries: tuple[nt.Entry, ...]) -> None:
        self.sources = entries
        if self._restored_prompt(entries):
            return
        together: nt.Entry | None = None
        for entry in entries:
            body = entry.body
            if entry is together:
                continue
            self.sources = (entry,)
            if isinstance(body, nt.Prompt):
                self._person(entry, *self._prompt_body(body), source=body.source)
            elif isinstance(body, nt.Text):  # a message that isn't the assistant's
                self._person(entry, *self._prompt(body.parts))
            elif isinstance(body, nt.UserCommand):
                # Antigravity's own command and what was typed with it are one prompt.
                typed = (body.args or '').strip()
                with_it = next((other for other in entries if isinstance(other.body, nt.Prompt) and fmt.prompt_text(
                    getattr(part, 'text', None) for part in other.body.parts).strip() == typed), None)
                self.sources = (entry, with_it) if with_it else (entry,)
                if self._command(entry, body, with_it.body if with_it else None):
                    together = with_it
            elif isinstance(body, nt.UserShell):
                output = '\n'.join(text.rstrip('\n') for text in (body.output, body.stderr) if text)
                self._person(entry, fmt.shell_prompt(body.command, output, body.exit_code), ())
            elif isinstance(body, nt.SessionContext):
                self._context(entry, body)
            elif isinstance(body, nt.HarnessNote):
                self._note(entry, body)
            elif isinstance(body, nt.TaskNotice):
                self._task_notice(entry, body)
            elif isinstance(body, nt.AgentMessage):
                self._agent_message(entry, body)
            elif isinstance(body, nt.ScheduledPrompt):
                self._scheduled_prompt(entry, body)
            elif isinstance(body, nt.Compaction):
                self._compaction(entry, body)

    def _prompt_body(self, body: nt.Prompt) -> tuple[str, tuple[proto.Message, ...]]:
        if body.question and body.answer is not None:
            return fmt.question_reply_prompt(body.question, body.answer), ()
        if body.question:
            self.lose('prompt: question without answer')
        return self._prompt(body.parts)

    def _person(self, entry: nt.Entry, text: str, media: Sequence[proto.Message], *, source: str | None = None,
                items: Sequence[Mapping] | None = None, response: str | None = None) -> None:
        """A USER_INPUT. mv2 and harness prompts keep their native source; mv2's wake-up ping is never written."""
        if items is None:
            items = [{'text': text}] if text else []
        if items or media:
            self.add(StepType.USER_INPUT, Status.DONE, at=entry.at, ref=entry.ref,
                     source=_PROMPT_SOURCES.get(source, Source.USER_EXPLICIT),
                     user_input=dict(user_response=text if response is None else response, items=items, media=media))

    def _restored_prompt(self, entries: tuple[nt.Entry, ...]) -> bool:
        """Put back the whole USER_INPUT these entries came from, if what it says wasn't changed. Who sent it can be."""
        base = self._base(entries[0])
        stored = base.get('user_input') if base else None
        if stored is None or any(self._goal_to_plain(entry) for entry in entries):
            return False
        typed = ''.join(item.get('text', '') for item in stored.get('items'))
        slashes = [item.get('item').get('slash_command').get('info') for item in stored.get('items')
                   if item.get('item') and item.get('item').get('slash_command')]
        shown = typed if slashes else stored.get('user_response') or typed
        media: tuple[proto.Message, ...] = ()
        metadata = base.get('metadata')
        before = metadata.get('source') if metadata else None
        source = before
        lost = self._lost.copy()
        for entry in entries:
            if isinstance(entry.body, nt.Prompt):
                if entry.body.source not in (None, _prompt_source(before)):
                    source = _PROMPT_SOURCES.get(entry.body.source, Source.USER_EXPLICIT)
                text, media = self._prompt(entry.body.parts)
                if text != shown:
                    self._lost = lost  # the parts are placed again
                    return False
            elif isinstance(entry.body, nt.UserCommand):
                if entry.body.expansion not in [info.get('model_facing_text') for info in slashes if info]:
                    return False
        self.add(StepType.USER_INPUT, Status.DONE, at=entries[0].at, source=source or Source.USER_EXPLICIT, base=base,
                 metadata=dict(source=source) if metadata and source != before else None,
                 ref=entries[0].ref, user_input=stored.replace(media=media, images=None))
        return True

    def _goal_to_plain(self, entry: nt.Entry) -> bool:
        return (isinstance(entry.body, nt.UserCommand) and _command_name(entry.body) == 'goal'
                and id(entry) not in self.goals)

    def _command(self, entry: nt.Entry, body: nt.UserCommand, prompt: nt.Prompt | None = None) -> bool:
        """Write a typed command, with the prompt that holds its text and media, and say whether it was written.

        Only one that became a prompt is. One that just changed the screen or a setting leaves nothing.
        """
        name, args = _command_name(body), (body.args or '').strip()
        if name == 'goal':
            if self._goal_to_plain(entry):
                if not args or not self.same and args.lower() in _GOAL_CLOSING_ARGS:
                    return False
                text, media = self._prompt(prompt.parts) if prompt else (args, ())
                self._person(entry, f'/goal {text}', media, source=prompt.source if prompt else None)
                return True
            expansion, kind = self.same and body.expansion or fmt.GOAL_EXPANSION, _SLASH_SYSTEM
        elif body.model_saw is False or not body.expansion:
            if body.model_saw:
                self.lose(f'the command /{name}, which had no prompt of its own')
            return False
        else:
            expansion, kind = body.expansion, _SLASH_SKILL
        slash = dict(info=dict(name=name, model_facing_text=expansion, type=kind))
        text, media = self._prompt(prompt.parts) if prompt else (args, ())
        items = [{'item': {'slash_command': slash}}, *([{'text': text}] if text else [])]
        # Antigravity reads a goal's text from `user_response` alone.
        self._person(entry, text, media, items=items, response=f'/{name} {args}'.rstrip(),
                     source=prompt.source if prompt else None)
        return True

    def _context(self, entry: nt.Entry, body: nt.SessionContext) -> None:
        """What a harness told its model about its own session, which is of use only to that harness."""
        base = self._base(entry, body.opaque)
        if base and base.get('type') in (StepType.DIRECTORY_RULES, StepType.CONFIG):
            self.add(base.get('type'), Status.DONE, at=entry.at, source=Source.SYSTEM, base=base, ref=entry.ref)

    def _system(self, message: str, event_type: str, *, at: str | None, ref: str | None = None, sender: str = '',
                content: str = '', priority: str = fmt.PRIORITY_HIGH, media: Sequence[proto.Message] = (),
                title: str = '', base: proto.Message | None = None, recipient: str | None = None) -> None:
        """A SYSTEM_MESSAGE. Antigravity stores what an envelope says a second time, in parts."""
        stored = base.get('system_message') if base else None
        if stored and stored.get('message') == message:
            self.add(StepType.SYSTEM_MESSAGE, Status.DONE, at=at, source=Source.SYSTEM, base=base, ref=ref,
                     system_message=stored.replace(media=media))
            return
        self.now = _parse_time(at) or self.now
        levels = {fmt.PRIORITY_LOW: 1, fmt.PRIORITY_HIGH: 3}
        parts = dict(id=str(uuid4()), recipient=recipient or self.native_id, sender=sender, content=content,
                     priority=levels.get(priority, 2), timestamp=_stamp(self.now)) if sender else None
        self.add(StepType.SYSTEM_MESSAGE, Status.DONE, at=at, source=Source.SYSTEM, ref=ref, system_message=dict(
            message=message, render_info=dict(title=title) if title else None, event_type=event_type or None,
            agent_message=parts, media=media))

    def _note(self, entry: nt.Entry, body: nt.HarnessNote) -> None:
        if body.topic == 'restart':
            self._clear_schedules()
        base = self._base(entry)
        text, media = self._prompt(body.content)
        if base and base.get('type') == StepType.ERROR_MESSAGE:
            error = base.get('error_message') and base.get('error_message').get('error')
            if error and text in (error.get(name) for name in ('short_error', 'user_error_message',
                                                              'model_error_message', 'full_error')):
                self.add(StepType.ERROR_MESSAGE, Status.DONE, at=entry.at, source=Source.SYSTEM, base=base, ref=entry.ref)
                return
        if not text and not media:
            return
        stored = base.get('system_message') if base else None
        if stored and fmt.parse_system_message(stored.get('message', ''), stored.get('event_type', '')).text == text:
            text = stored.get('message', '')
        elif body.topic == 'hook' and body.event:
            text = fmt.build_hook_message(body.event, text)
        # Only Antigravity's own reminders count as its `goal_stop`, which numbers the rounds of a goal.
        event = 'goal_stop' if self.same and body.topic == 'goal' else ''
        self._system(text, event, at=entry.at, ref=entry.ref, media=media, base=base)

    def _task_notice(self, entry: nt.Entry, body: nt.TaskNotice) -> None:
        task = body.task_id or body.started_by or 'task'
        text, media = self._prompt(body.content)
        if body.summary and body.summary not in text:
            text = f'{body.summary}\n\n{text}' if text else body.summary
        if body.usage:
            self.lose('task_notice: usage')
        if body.workspace:
            self.lose('task_notice: workspace')
        if body.status == 'unfinished_at_restart':
            self._clear_schedules()
        else:
            self._end_schedule(task, fired=False)
        if body.status in (None, 'event', 'unfinished_at_restart'):  # news of a task that Antigravity has no words for
            envelope = fmt.Envelope(task, text, fmt.PRIORITY_HIGH, self._envelope_time(entry.at))
            message = fmt.build_envelope(envelope)
        else:
            status = 'cancelled' if body.status == 'stopped' else body.status
            message = fmt.build_task_notice(fmt.TaskNotice(task, status, text, body.output_path),
                                            self._envelope_time(entry.at))
            envelope = fmt.parse_envelope(message)
        self._system(self._as_stored(entry, message), 'task_notification', at=entry.at, ref=entry.ref, sender=task,
                     content=envelope.content, priority=envelope.priority, media=media, base=self._base(entry))

    def _agent_message(self, entry: nt.Entry, body: nt.AgentMessage) -> None:
        text, media = self._prompt(body.content)
        if body.opaque and not text:
            self.lose(f'a message only {body.opaque.harness or "its own harness"} can read')
            text = _PROMPT_LOST
        priority = body.priority or fmt.PRIORITY_HIGH
        if not priority.startswith('MESSAGE_PRIORITY_'):
            priority = f'MESSAGE_PRIORITY_{priority.upper()}'
            priority = priority if re.fullmatch(r'\S+_(LOW|NORMAL|HIGH)', priority) else fmt.PRIORITY_HIGH
        sender = ' '.join((body.sender or 'agent').split())
        message = fmt.build_envelope(fmt.Envelope(sender, text, priority, self._envelope_time(body.sent_at or entry.at)))
        self._system(self._as_stored(entry, message), 'agent_message', at=entry.at, ref=entry.ref, sender=sender,
                     content=text, priority=priority, media=media, base=self._base(entry), recipient=body.recipient)

    def _scheduled_prompt(self, entry: nt.Entry, body: nt.ScheduledPrompt) -> None:
        schedule = body.schedule_id or next(
            (name for name, known in self.schedules.items() if known.pending and known.prompt == body.prompt), 'schedule')
        known = self.schedules.get(schedule)
        kind = body.kind or ('timer' if known is None or known.timer else 'cron')
        self._end_schedule(schedule, fired=True)
        message = fmt.build_envelope(fmt.Envelope(schedule, body.prompt, fmt.PRIORITY_HIGH,
                                                  self._envelope_time(body.fired_at or entry.at)))
        self._system(self._as_stored(entry, message), 'task_notification', at=entry.at, ref=entry.ref, sender=schedule,
                     content=body.prompt, title=fmt.schedule_title(kind, body.iteration), base=self._base(entry))

    def _envelope_time(self, at: str | None) -> str | None:
        parsed = _parse_time(at)
        return datetime.fromtimestamp(parsed[0], timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') if parsed else None

    def _as_stored(self, entry: nt.Entry, message: str) -> str:
        """The original message where it differs from `message` only in its envelope's time."""
        base = self._base(entry)
        stored = base.get('system_message') if base else None
        before, after = (fmt.parse_envelope(text) for text in (stored.get('message', '') if stored else '', message))
        return stored.get('message') if before and after and before.content == after.content else message

    def _compaction(self, entry: nt.Entry, body: nt.Compaction) -> None:
        """A CHECKPOINT. The serializer starts from the newest one, so everything before it is history only."""
        index = len(self.rows)
        number = self.last_checkpoint[0] + 1 if self.last_checkpoint else 0
        covered = [self.refs[ref] for ref in body.covers if ref in self.refs]
        start = self.last_checkpoint[1] if self.last_checkpoint else min(covered, default=0)
        span = dict(checkpoint_index=number or None, included_step_index_start=start or None,
                    included_step_index_end=index or None)
        base, content_id = self._base(entry, body.opaque or entry.native), str(uuid4())
        stored = base.get('checkpoint') if base else None
        kept: Sequence[nt.Entry] = [item for item in body.kept if not item.abandoned]
        # What was kept is found through the compaction.
        place = self.places[id(entry)]
        self.places |= {id(item): {'kept_index': position, **place} for position, item in enumerate(body.kept)}
        if stored and (stored.get('session_summary') or stored.get('memory_summary')) == body.summary:
            asked, told = ([self._captured(item.body) for item in kept if isinstance(item.body, kind)]
                           for kind in (nt.Prompt, nt.AgentMessage))
            # What people asked can be in an older list of plain texts, in this one or in both. The older is read when the
            # other is empty, so a request that was rewound has to leave both.
            before = [item.get('text', '') for item in stored.get('captured_user_requests')]
            texts, plain = [item.get('text', '') for item in asked], stored.get('user_requests')
            if plain and not (before and before == texts):
                plain = texts
            captured = dict(captured_user_requests=asked if before or not plain else (), captured_parent_messages=told,
                            user_requests=plain)
            checkpoint: Any = stored.replace(included_step_indices=(), render_user_message_step_index=None, **span, **captured,
                                             **_given(summary_content_id=stored.get('summary_content_id') and content_id))
            if self.transcript.title and stored.get('conversation_title') == self.transcript.title:
                self.title_written = True
            inside, kept = kept, ()
        else:
            base = None
            summary = body.summary
            if not summary and (body.opaque is not None or not kept):
                self.lose('a compaction summary that could not be read')
                summary = _SUMMARY_LOST
            if body.instructions:
                self.lose('compaction: instructions')
            # Write kept entries as ordinary steps after the checkpoint so plugin compactions,
            # Summarize-from-here summaries, and interleaved prompts preserve their exact order.
            inside = ()
            checkpoint = dict(**span, session_summary=summary, render_latest_checkpoint=True)
        self.sources = (entry, *inside)
        self.add(StepType.CHECKPOINT, Status.DONE, at=entry.at, source=Source.SYSTEM, base=base, ref=entry.ref,
                 content_id=content_id, checkpoint=checkpoint)
        self.last_checkpoint = number, index
        if kept:
            self.scopes[-1].at = entry
            self.scopes.append(self._entered([kept]))
            self.entries(kept)
            self.scopes.pop()

    def _captured(self, body: nt.Prompt | nt.AgentMessage) -> proto.Message:
        text, media = self._prompt(body.parts if isinstance(body, nt.Prompt) else body.content)
        return proto.CapturedUserRequest.build(text=text or None, media=media)

    # Calls

    def convert(self, call: nt.ToolCall, result: nt.ToolResult | None) -> list[_Native]:
        """The native calls for one normalized call. A tool Antigravity has no match for becomes a foreign pair."""
        made = getattr(self, f'_{call.tool}', self._foreign)(call.arguments, result, call)
        return made if isinstance(made, list) else [made]

    def _native(self, name: str, args: Mapping[str, Any], result: nt.ToolResult | None,
                ok: Callable[[Any, _Body], fmt.StepText | str], *, target: str = '', server: str = '',
                media: bool = True, said: Callable[[_Body], str] | None = None, **extra) -> _Native:
        """One native call. `ok` words a result that is neither an error, raw text nor interrupted.

        Of those, only the content is written and the rest is lost, unless `said` words what else such a result holds.
        """
        if result is None:
            return _Native(name, args)
        body, detail = _Body(self, result.content), result.detail
        step = self._unfinished(name, result, said(body) if said else body.text, target, server)
        if step is None:
            worded = ok(detail, body)
            step = worded if isinstance(worded, fmt.StepText) else fmt.StepText(fmt.DONE, worded)
        elif not said:
            self.unsaid(detail)
        return _Native(name, args, step, body.media if media else (), **extra)

    def _unfinished(self, name: str, result: nt.ToolResult, said: str, target: str = '',
                    server: str = '') -> fmt.StepText | None:
        if record := result.interruption:
            return fmt.build_interruption(
                fmt.Interruption(record.kind, record.by, record.reason, record.feedback, record.started, record.timeout_ms),
                name, target=target, output=said, server=server)
        outcome = getattr(result.detail, 'outcome', None) or getattr(result.detail, 'state', None)
        if outcome == 'error':
            return fmt.StepText(fmt.ERROR, error=said or _NO_ERROR_TEXT)
        return fmt.StepText(fmt.DONE, said) if outcome == 'raw' else None

    def _foreign(self, args: Any, result: nt.ToolResult | None, call: nt.ToolCall | None = None, *,
                 name: str | None = None, given: Mapping[str, Any] | None = None) -> _Native:
        """The call under its normalized name, with every argument and its readable result."""
        plain = self._plain(result.detail) if result and result.detail is not None else None

        def said(body):
            if not plain or plain.keys() == {'outcome'} and plain['outcome'] in ('ok', 'error', 'raw'):
                return body.text  # Antigravity has a status for these
            return _json({**plain, 'content': body.text} if body.text else plain)

        def ok(detail, body):
            return said(body) or (_json(plain) if plain else '')

        chosen = fmt.foreign_tool_name(name or args.tool_name, self.harness or 'other')
        return replace(self._native(
            chosen, self._plain(args) if given is None else given, result, ok, said=said), foreign=True)

    def _plain(self, value: Any) -> Any:
        """Plain JSON data, without unset fields. Payloads only their own harness can read are left out."""
        if isinstance(value, nt.OpaquePayload):
            self.lose(f'a payload only {value.harness or "its own harness"} can read')
            return None
        if is_dataclass(value):
            data = {name: getattr(value, name) for name in ('op', 'kind') if isinstance(getattr(type(value), name, None), str)}
            for item in fields(value):
                plain = None if (found := getattr(value, item.name)) is None else self._plain(found)
                if plain is not None:
                    data[item.name] = plain
            return data
        if isinstance(value, Mapping):
            return {str(key): self._plain(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._plain(item) for item in value]
        if isinstance(value, bytes):
            self.lose('media inside a tool call')
            return None
        if isinstance(value, float) and not isfinite(value):
            return str(value)
        return value

    def _task(self) -> str:
        """The ID Antigravity would give the task of the result written next."""
        return fmt.task_id(self.native_id, self.next_result)

    # Files and shell

    def _run(self, command: str, result: nt.ToolResult | None, ok, *, wait_ms: int | None = None, **extra) -> _Native:
        args = {'CommandLine': command, 'WaitMsBeforeAsync': _LONGEST_WAIT_MS if wait_ms is None else wait_ms,
                **extra.pop('args', {})}
        return self._native('run_command', args, result, ok, target=command, **extra)

    def _shell(self, args: nt.ShellArgs, result: nt.ToolResult | None, call=None) -> _Native:
        unsandboxed = args.sandbox_mode == 'require_escalated'
        self.unused(args, 'shell', 'login', 'timeout_ms', 'environment_id', 'max_output_tokens', 'justification',
                    'prefix_rule', 'additional_permissions', *(() if unsandboxed else ('sandbox_mode',)))

        def ok(detail: nt.ShellDetail, body: _Body):
            log = detail.output_file_path
            if detail.state == 'running':
                return fmt.build_background(fmt.Background(detail.task_id or self._task(), log, body.text))
            long = (detail.wall_time_ms or 0) >= _LONG_CALL_MS
            return fmt.build_shell(fmt.Shell(
                detail.state, body.text, detail.exit_code, timeout_ms=args.timeout_ms,
                cut=fmt.Cut('', path=log) if detail.truncated else None,
                prefix=fmt.ResultPrefix(duration_ms=detail.wall_time_ms if long else None)))

        detail = result.detail if result and isinstance(result.detail, nt.ShellDetail) else None
        background = args.background or detail and detail.state == 'running'
        wait = args.wait_ms_before_async
        # Antigravity also names the file that holds the whole output of a command it did not cut.
        full = detail.output_file_path if detail and detail.state != 'running' else None
        return self._run(fmt.command_in(args.cwd, args.command), result, ok,
                         wait_ms=_SHORTEST_WAIT_MS if wait is None and background else wait,
                         args=_given(IsDaemon=args.daemon or None, NotificationTimeoutSeconds=args.notification_timeout_s,
                                     BypassSandbox=unsandboxed or None, toolSummary=args.description),
                         full_output=full)

    def _task_control(self, args: nt.TaskControlArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'wait_ms', 'max_output_tokens')
        task = args.task_id or ''
        action = {'poll': 'status'}.get(args.action, args.action)

        def ok(detail: nt.TaskControlDetail, body: _Body):
            if args.action == 'list':
                if detail.outcome == 'ok' and (detail.tasks is not None or not body.text):
                    return fmt.build_task_list([_task_row(row) for row in detail.tasks or ()])
                return body.text or _NO_ERROR_TEXT
            if detail.outcome == 'failed' and args.action != 'poll' and body.text:
                return body.text
            # What was asked for is said to be done only if it was. Otherwise the model is told how the task stands.
            if args.action == 'kill' and detail.outcome != 'failed':
                self._end_schedule(task, fired=False)
                ended = _task_state(detail, 'DONE') if detail.outcome == 'not_running' else None
                killed = fmt.build_task_kill(fmt.TaskKill(task, ended))
                return f'{killed}\n{body.text}' if body.text else killed
            if args.action == 'send_input' and detail.outcome == 'ok':
                sent = fmt.build_task_input(task)
                return f'{sent}\n{body.text}' if body.text else sent
            output = body.text
            if detail.exit_code is not None:
                output = fmt.build_shell(fmt.Shell('completed', output, detail.exit_code))
            default = {'failed': 'ERROR', 'terminated': 'CANCELED', 'not_running': 'DONE'}.get(
                detail.outcome, 'RUNNING' if detail.exit_code is None else 'DONE')
            return fmt.build_task_status(fmt.TaskStatus(task, _task_state(detail, default), output=output))

        return self._native('manage_task', {'Action': action, **_given(TaskId=args.task_id, Input=args.input)}, result, ok)

    def _read_file(self, args: nt.ReadFileArgs, result: nt.ToolResult | None, call=None) -> _Native:
        if args.pages:  # Claude's page images; Antigravity reads a PDF whole
            return self._foreign(args, result)
        self.unused(args, 'allow_large', 'image_detail', 'environment_id')

        def ok(detail: nt.ReadFileDetail, body: _Body):
            if detail.outcome == 'unchanged':  # Claude's answer to a repeated read
                return _UNCHANGED
            if body.media:
                return fmt.build_media(fmt.FileMedia(body.media[0].get('mime_type', ''), text=body.text))
            return fmt.build_file(self._file_text(args, detail, body.text))

        return self._native('read_file', _given(Path=args.path, StartLine=args.start_line, EndLine=args.end_line,
                                                ByteOffset=args.byte_offset), result, ok, target=args.path)

    def _file_text(self, args: nt.ReadFileArgs, detail: nt.ReadFileDetail, content: str) -> fmt.FileText:
        if detail.empty or not content and not detail.total_lines:
            return fmt.FileText()
        start = detail.start_line or args.start_line or 1
        shown = detail.end_line - start + 1 if detail.end_line is not None else None
        final_newline = True
        if content.endswith('\n') and content.count('\n') + 1 != shown:
            content = content[:-1]  # the last line's own ending, not an empty line after it
        elif self.same and not detail.truncated and not content.endswith('\n') and detail.end_line == detail.total_lines:
            final_newline = False  # only Antigravity's reader keeps this
        read = fmt.FileText(content, start, total_lines=detail.total_lines or 0, final_newline=final_newline)
        if detail.byte_offset is None and detail.byte_end is None:
            end = start + content.count('\n')
            return replace(read, end_line=end, total_lines=max(read.total_lines, end))
        end = detail.end_line or detail.total_lines or start
        offset, stop = detail.byte_offset or 0, detail.byte_end or 0
        return replace(read, end_line=end, total_lines=max(read.total_lines, end),
                       first_line=detail.first_line if offset else start, resumed=detail.starts_mid_line if offset else None,
                       byte_offset=offset, byte_end=stop, total_bytes=detail.total_bytes or stop,
                       byte_limit=stop - offset if detail.truncated else None)

    def _write_file(self, args: nt.WriteFileArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'environment_id')
        outcome = getattr(result and result.detail, 'outcome', None)

        def ok(detail: nt.WriteFileDetail, body: _Body):
            if detail.user_modified:
                self.lose('write_file: user_modified')
            if detail.outcome == 'staged':
                return body.text or detail.staged_wording or fmt.build_write()
            return fmt.build_write(bool(detail.request_feedback))

        payload = None
        if outcome in ('created', 'updated', 'appended'):
            payload = proto.pack_file_edit(proto.FileEdit.build(
                kind=proto.FileEditKind.CREATE if outcome == 'created' else proto.FileEditKind.OVERWRITE, path=args.path,
                diff_stats=dict(additions=_lines(args.content)) if outcome == 'created' else None,
                artifact_metadata=_artifact(args.artifact_metadata, stored=True)))
        return self._native('write_file', {'Path': args.path, 'Content': args.content, **_given(
            Overwrite=args.overwrite or (outcome == 'updated' and not args.append) or None, Append=args.append or None,
            ArtifactMetadata=_artifact(args.artifact_metadata))}, result, ok, target=args.path, payload=payload)

    def _edit_file(self, args: nt.EditFileArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'environment_id')
        for edit in args.edits:
            if edit.context_hint or edit.at_eof:
                self.lose('edit_file: where in the file an edit applies')
        edits = [{'Target': edit.old_string, 'Replacement': edit.new_string} for edit in args.edits]
        detail = result.detail if result and isinstance(result.detail, nt.EditFileDetail) else None
        hunks = detail.diff_hunks if detail else None
        added, removed = (detail.additions, detail.deletions) if detail else (None, None)
        if added is None:
            added = (sum(line.startswith('+') for hunk in hunks for line in hunk.lines) if hunks else
                     sum(_lines(edit.new_string) for edit in args.edits))
        if removed is None:
            removed = (sum(line.startswith('-') for hunk in hunks for line in hunk.lines) if hunks else
                       sum(_lines(edit.old_string) for edit in args.edits))

        def ok(detail: nt.EditFileDetail, body: _Body):
            for name in ('user_modified', 'stale_recovered', 'content_not_in_context'):
                if getattr(detail, name, None):
                    self.lose(f'edit_file: {name}')
            if detail.outcome == 'staged':
                return body.text or detail.staged_wording or 'The edit was staged for review.'
            return fmt.build_edit(fmt.Edited(args.path, len(edits), detail.replacement_count or len(edits), added, removed,
                                             bool(detail.request_feedback)))

        payload = None
        if detail and detail.outcome == 'updated':
            payload = proto.pack_file_edit(proto.FileEdit.build(
                kind=proto.FileEditKind.EDIT, path=args.path, diff=_diff(hunks),
                diff_stats=dict(additions=added, deletions=removed),
                artifact_metadata=_artifact(args.artifact_metadata, stored=True)))
        return self._native('edit_file', {'Path': args.path, **(edits[0] if len(edits) == 1 else {'Edits': edits}), **_given(
            ArtifactMetadata=_artifact(args.artifact_metadata))}, result, ok, target=args.path, payload=payload)

    def _patch_files(self, args: nt.PatchFilesArgs, result: nt.ToolResult | None, call=None) -> list[_Native] | _Native:
        applied = result and not result.interruption and result.detail.outcome == 'applied'
        if not args.operations or args.raw_patch or not applied and len(args.operations) > 1:
            return self._foreign(args, result)
        if not applied:
            command = _file_command(args.operations[0])
            return self._run(command, result, _silent) if command else self._foreign(args, result)
        self.unused(args, 'environment_id')
        made: list[_Native] = []
        done = replace(result, content=(), detail=nt.ShellDetail(state='completed', exit_code=0), tool='shell')
        for change in args.operations:
            if isinstance(change, nt.PatchAdd):
                made.append(self._write_file(nt.WriteFileArgs(path=change.path, content=change.content), replace(
                    done, tool='write_file', detail=nt.WriteFileDetail(outcome='created'))))
                continue
            if isinstance(change, nt.PatchDelete) or change.move_to:
                made.append(self._run(fmt.delete_command(change.path) if isinstance(change, nt.PatchDelete)
                                      else fmt.move_command(change.path, change.move_to), done, _silent))
            if isinstance(change, nt.PatchUpdate):
                made += self._patch_update(change, done)
        return made or [self._foreign(args, result)]

    def _patch_update(self, change: nt.PatchUpdate, done: nt.ToolResult) -> list[_Native]:
        path, edits, made = change.move_to or change.path, [], []
        for hunk in change.hunks:
            old = [line[1:] for line in hunk.lines if line[:1] != '+']
            new = [line[1:] for line in hunk.lines if line[:1] != '-']
            if old == new:
                continue
            if not old:  # a patch with only new lines adds them at the end of the file
                made.append(self._write_file(
                    nt.WriteFileArgs(path=path, content='\n'.join(new) + '\n', append=True),
                    replace(done, tool='write_file', detail=nt.WriteFileDetail(outcome='appended'))))
                continue
            ending = '' if new else '\n'  # lines that go take their own ending with them
            edits.append((nt.TextEdit(old_string='\n'.join(old) + ending, new_string='\n'.join(new),
                                      context_hint=hunk.context_hint, at_eof=hunk.at_eof), hunk))
        if edits:
            marks = Counter(line[:1] for _, hunk in edits for line in hunk.lines)
            made.insert(0, self._edit_file(nt.EditFileArgs(path=path, edits=tuple(edit for edit, _ in edits)), replace(
                done, tool='edit_file', detail=nt.EditFileDetail(outcome='updated', additions=marks['+'],
                                                                 deletions=marks['-']))))
        return made

    def _enter_worktree(self, args: nt.EnterWorktreeArgs, result: nt.ToolResult | None, call=None) -> _Native:
        detail = result.detail if result and not result.interruption else None
        if detail is None or not detail.created or not detail.worktree_path or not detail.branch:
            return self._foreign(args, result)
        return self._run(fmt.worktree_add(detail.worktree_path, detail.branch), result, _silent)

    def _exit_worktree(self, args: nt.ExitWorktreeArgs, result: nt.ToolResult | None, call=None) -> _Native:
        detail = result.detail if result and not result.interruption else None
        kept = detail is not None and detail.outcome == 'exited' and bool(result and result.content)
        if args.action != 'remove' or detail is None or not detail.worktree_path or kept:
            return self._foreign(args, result)

        def ok(detail: nt.ExitWorktreeDetail, body: _Body):
            refused = detail.outcome == 'refused'
            return fmt.build_shell(fmt.Shell('completed', body.text if refused else '', 1 if refused else 0))

        return self._run(fmt.worktree_remove(detail.worktree_path, detail.branch, force=bool(args.discard_changes)),
                         result, ok)

    # Web and the user

    def _web_search(self, args: nt.WebSearchArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'mode', 'recency', 'response_length')
        if args.queries and set(args.queries) != {args.query}:
            self.lose('web_search: queries after the first')
        query, domain = fmt.search_query(args.query, args.allowed_domains or (), args.blocked_domains or ())

        def ok(detail: nt.WebSearchDetail, body: _Body):
            if detail.outcome == 'missing':
                self.lose('web_search: a result that was not stored')
                return fmt.SEARCH_LOST
            sources = tuple((source.title or '', source.url) for source in detail.sources or ())
            return fmt.build_search(fmt.Search(query, body.text, sources, bool(detail.has_redirect_urls)))

        return self._native('search_web', _given(query=query, domain=domain), result, ok)

    def _ask_question(self, args: nt.AskQuestionArgs, result: nt.ToolResult | None, call=None) -> _Native:
        options = [{option.label: fmt.option_text(option.label, option.description) for option in question.options}
                   for question in args.questions]
        if any(option.preview for question in args.questions for option in question.options):
            self.lose('ask_question: option previews')
        for name in ('is_secret', 'kind', 'description'):
            if any(getattr(question, name, None) for question in args.questions):
                self.lose(f'ask_question: {name}')

        detail = result.detail if result and isinstance(result.detail, nt.AskQuestionDetail) else None
        if detail and any(answer.selected_preview for answer in detail.answers):
            self.lose('ask_question: selected_preview')
        answers = tuple(_answer(detail.answers, number, question.id, options[number])
                        for number, question in enumerate(args.questions)) if detail else ()
        stopped = result.interruption if result else None
        if stopped and stopped.kind == 'timed_out' and stopped.started is not False:
            # Running out of time is an ordinary result of this tool, with words of its own.
            detail = replace(detail or nt.AskQuestionDetail(outcome='timeout'), outcome='timeout')
            detail = replace(detail, afk_timeout_ms=detail.afk_timeout_ms or stopped.timeout_ms)
            result = replace(result, detail=detail, interruption=None)
        if detail and detail.afk_timeout_ms is not None:
            self.lose('ask_question: afk_timeout_ms')

        def ok(detail: nt.AskQuestionDetail, body: _Body):
            given, reply = answers, detail.free_response
            if detail.outcome == 'answered' and not any(given) and reply and len(args.questions) == 1:
                given, reply = (fmt.Answer(free_text=reply),), None
            other = body.text if detail.outcome == 'follow_up' else '\n'.join(filter(None, (reply, body.text)))
            return (fmt.build_asked(fmt.Asked(detail.outcome, given, reply, other))
                    or fmt.build_answers([fmt.Answer(skipped=True)] * len(args.questions)))

        def said(body: _Body) -> str:  # what was answered before the user gave up
            reply = detail.free_response if detail else None
            return fmt.build_asked(fmt.Asked('stopped', answers, other='\n'.join(filter(None, (reply, body.text)))))

        return self._native('ask_question', {'questions': [
            {'question': question.question, 'options': list(shown.values()), 'is_multi_select': bool(question.multi_select)}
            for question, shown in zip(args.questions, options)]}, result, ok, said=said)

    # Planning

    def _update_checklist(self, args: nt.UpdateChecklistArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'explanation')
        if any(item.active_form for item in args.items):
            self.lose('update_checklist: active_form')
        return self._native('update_steps', {'steps': [
            {'title': item.title, 'status': fmt.step_status(item.status, native=True)} for item in args.items]},
            result, lambda detail, body: fmt.STEPS_UPDATED)

    def _plan_mode(self, args: nt.PlanModeArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'file_path', 'allowed_prompts')
        unsaid = {'rejected': 'The plan was not approved.', 'submitted': 'The plan was submitted for approval.'}
        name, given = (('enter_plan_mode', _given(reason=args.reason)) if args.action == 'enter' else
                       ('exit_plan_mode', _given(plan=args.plan)))
        def ok(detail: nt.PlanModeDetail, body: _Body):
            for name in ('plan_was_edited', 'is_agent', 'awaiting_leader_approval', 'request_id'):
                if getattr(detail, name, None):
                    self.lose(f'plan_mode: {name}')
            return fmt.build_plan_result(detail.outcome, body.text or unsaid.get(detail.outcome, ''))

        return self._native(name, given, result, ok)

    # Subagents and messages

    def _spawn_agent(self, args: nt.SpawnAgentArgs, result: nt.ToolResult | None, call: nt.ToolCall) -> _Native:
        self.unused(args, 'service_tier', 'environment_ids', *(() if self.same else ('model', 'effort')))
        prompt = args.prompt
        if prompt is None and args.prompt_parts:
            prompt = _Body(self, args.prompt_parts).text
        if prompt is None and args.prompt_opaque:
            self.lose('spawn_agent: a prompt only its own harness can read')
            prompt = _PROMPT_LOST
        workspace = _WORKSPACES.get(args.isolation) if args.isolation else None
        if args.isolation and not workspace:
            self.lose(f'spawn_agent: isolation {args.isolation}')
        kind = args.agent_type or 'self'
        role = (self.same and args.name) or args.label or args.name or kind
        given = {'TypeName': kind, 'Role': role, 'Prompt': prompt or '', **_given(
            Workspace=workspace, Model=args.model if self.same else None, Fork=args.fork_context or None, Count=args.count)}
        notices: list[_Notice] = []

        def ok(detail: nt.SpawnAgentDetail, body: _Body):
            agents = detail.agents or (nt.SpawnedAgent(),)
            spawned = [fmt.Spawned(agent.agent_id or agent.name or call.call_id, agent.output_file_path,
                                   tuple(agent.workspace_paths or ())) for agent in agents]
            if detail.outcome == 'waiting_permission' and body.text:
                return body.text
            if detail.outcome == 'completed':
                # Antigravity's subagents always answer later, in a message of their own.
                agent = spawned[0].conversation_id
                message = fmt.build_task_notice(fmt.TaskNotice(agent, 'completed', body.text))
                notices.append(_Notice(message, agent, fmt.parse_envelope(message).content, body.media))
            if detail.usage:
                self.lose('spawn_agent: usage')
            return fmt.build_spawned(spawned)

        native = self._native('invoke_subagent', given, result, ok)
        return replace(native, notices=tuple(notices), media=() if notices else native.media)

    def _send_agent_message(self, args: nt.SendAgentMessageArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'summary', 'notify_when_idle', 'wake', 'interrupt')
        message = args.message
        if message is None and args.message_parts:
            message = _Body(self, args.message_parts).text
        if message is None and args.message_object is not None:
            message = _json(self._plain(args.message_object))
        if message is None and args.message_opaque:
            self.lose('send_agent_message: a message only its own harness can read')
            message = _PROMPT_LOST
        to = '@children' if args.broadcast == 'children' else args.to or ''

        def ok(detail: nt.SendAgentMessageDetail, body: _Body):
            if detail.outcome == 'failed':
                return fmt.StepText(fmt.ERROR, error=body.text or 'the message was not delivered')
            if args.broadcast:
                failed = tuple((name, 'not delivered') for name in detail.failed_to or ())
                return fmt.build_delivery(fmt.Delivery(tuple(detail.delivered_to or ()), True, failed))
            sent = fmt.build_delivery(fmt.Delivery((to,)))
            return f'{sent}\n{body.text}' if detail.outcome == 'replied' and body.text else sent

        return self._native('send_message', {'Recipient': to, 'Message': message or ''}, result, ok)

    def _list_agents(self, args: nt.ListAgentsArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'query', 'channel', 'cursor', 'path_prefix')
        peers = args.scope == 'peers'

        def ok(detail: nt.ListAgentsDetail, body: _Body):
            if not detail.agents and body.text:
                return body.text
            rows = tuple(fmt.SubagentRow(
                agent.id or agent.name or '', agent.name or '', agent.type or '', agent.state or '', agent.state_detail or '',
                agent.last_activity_at or '', agent.transcript_path or '') for agent in detail.agents)
            return fmt.build_subagents(fmt.SubagentList(rows, peers, '' if peers and rows else None))

        return self._native('manage_subagents', {'Action': 'list_peers' if peers else 'list'}, result, ok)

    def _stop_agent(self, args: nt.StopAgentArgs, result: nt.ToolResult | None, call=None) -> _Native:
        if not self.same:
            self.unused(args, 'mode')

        def ok(detail: nt.StopAgentDetail, body: _Body):
            if detail.outcome in ('unconfirmed', 'partial') and body.text:
                return body.text
            if detail.outcome == 'none_active':
                return fmt.build_subagents_killed(())
            return fmt.build_subagents_killed(detail.stopped_names or args.targets or ('subagent',))

        given = {'Action': 'kill_all'} if args.all else {'Action': 'kill', 'ConversationIds': list(args.targets)}
        return self._native('manage_subagents', given, result, ok)

    def _define_agent_type(self, args: nt.DefineAgentTypeArgs, result: nt.ToolResult | None, call=None) -> _Native:
        # Later spawns of this type run on the configuration Antigravity compiled for it.
        config = getattr(result and result.detail, 'compiled_config', None)
        return self._native('define_subagent', _given(
            Name=args.name, Description=args.description, SystemPrompt=args.system_prompt,
            EnableWriteTools=args.enable_write_tools, EnableSubagentTools=args.enable_subagent_tools,
            EnableMCPTools=args.enable_mcp_tools), result, lambda detail, body: fmt.build_defined(args.name or ''),
            payload=_opaque_message(config, 'agy-any-v1', proto.Any))

    # MCP

    def _mcp_call(self, args: nt.McpCallArgs, result: nt.ToolResult | None, call=None) -> _Native:
        server, tool = args.connector_name or args.server or '', args.tool or ''
        self.unused(args, 'environment_id')
        arguments: Any = args.arguments
        if args.arguments_opaque:
            self.lose('mcp_call: arguments only their own harness can read')
        if arguments is None:
            arguments = {'raw_arguments': args.raw_arguments} if args.raw_arguments else {}
        through = self.settings.get('call_mcp_tool')
        if args.indirect if through is None else _selected(through, server):
            name, given = 'call_mcp_tool', {'ServerName': server, 'ToolName': tool, 'Arguments': self._plain(arguments)}
        else:
            skip = _selected(self.settings.get('skip_tool_name_prefix'), server)
            name, given = fmt.mcp_tool_name(server, tool, skip_prefix=skip), self._plain(arguments)

        def ok(detail: nt.McpCallDetail, body: _Body):
            items = tuple(fmt.McpItem(item) if isinstance(item, str) else fmt.McpItem(uri=item.uri) for item in body.items)
            if detail.structured_content is not None and not body.text:
                items = (fmt.McpItem(_json(self._plain(detail.structured_content))), *items)
            if detail.outcome == 'backgrounded':
                return fmt.build_background(fmt.Background(detail.task_id or self._task(), detail.log_path, body.text))
            cut = fmt.Cut('', path=detail.saved_path) if items and (detail.truncated or detail.saved_path) else None
            return fmt.build_mcp(fmt.McpText('tool_error' if detail.outcome == 'tool_error' else 'ok', items,
                                             detail.saved_path, cut))

        content = result.content if result else ()
        if any(isinstance(part, nt.AudioPart) for part in content):
            self.lose('mcp_call: audio')
            result = replace(result, content=tuple(part for part in content if not isinstance(part, nt.AudioPart)))
        return self._native(name, given, result, ok, target=f'{server}/{tool}', server=server,
                            duration_ms=getattr(result and result.detail, 'duration_ms', None))

    def _mcp_list_resources(self, args: nt.McpListResourcesArgs, result: nt.ToolResult | None, call=None):
        found = result.detail.resources if result and not result.interruption and result.detail.outcome == 'ok' else ()
        servers = [args.server] if args.server else list(dict.fromkeys(item.server for item in found if item.server))
        if not servers:
            return self._foreign(args, result)
        self.unused(args, 'cursor', 'environment_id')

        def lister(server: str):
            return lambda detail, body: fmt.build_resources(server, [
                fmt.Resource(item.uri, item.name or item.title or '', item.description or '', item.mime_type or '')
                for item in detail.resources if args.server or item.server == server])

        return [self._native('list_resources', {'ServerName': server}, result, lister(server)) for server in servers]

    def _mcp_read_resource(self, args: nt.McpReadResourceArgs, result: nt.ToolResult | None, call=None) -> _Native:
        if not args.server or not args.uri:
            return self._foreign(args, result)
        self.unused(args, 'environment_id')
        pieces = result.content if result else ()

        def ok(detail: nt.McpReadResourceDetail, body: _Body):
            rows = []
            for part, item in zip(pieces, body.items):
                kind = getattr(part, 'mime_type', None) or ''
                saved = item.uri if isinstance(item, Placed) else None
                rows.append(fmt.ResourceText(getattr(part, 'uri', None) or args.uri, '' if saved else item, kind, saved))
            return fmt.build_resource(args.server, args.uri, rows)

        return self._native('read_resource', {'ServerName': args.server, 'Uri': args.uri}, result, ok)

    # Schedules, time and waiting

    def _clear_schedules(self) -> None:
        for known in self.schedules.values():
            known.pending = False

    def _end_schedule(self, schedule: str, *, fired: bool) -> None:
        known = self.schedules.get(schedule)
        if known and (not fired or known.timer or known.once):
            known.pending = False

    def _kill(self, schedule: str, result: nt.ToolResult | None, ended: str | None = None) -> _Native:
        detail = result.detail if result and not result.interruption else None
        if detail is not None and detail.outcome in ('cancelled', 'not_running'):  # else it may still be pending
            self._end_schedule(schedule, fired=False)
        return self._native('manage_task', {'Action': 'kill', 'TaskId': schedule}, result,
                            lambda detail, body: fmt.build_task_kill(fmt.TaskKill(schedule, ended)))

    def _schedule_prompt(self, args: nt.SchedulePromptArgs, result: nt.ToolResult | None, call: nt.ToolCall):
        if (args.cron is None) == (args.delay_seconds is None):
            return self._foreign(args, result)
        self.unused(args, 'reason', 'quiet')
        once = args.cron is not None and args.recurring is False
        detail = result.detail if result and not result.interruption else None
        made = []
        scheduled = detail is not None and detail.outcome not in ('error', 'raw')
        if args.replaces and scheduled:
            replaced = self.schedules.get(args.replaces)
            if replaced is None or replaced.pending:
                # One Claude wake-up takes the place of another, while Antigravity's timers all stay.
                made.append(self._kill(args.replaces, replace(result, tool='cancel_schedule', content=(), native=None,
                                                              detail=nt.CancelScheduleDetail(outcome='cancelled'))))
        task = (detail.schedule_id if detail else None) or call.call_id
        if scheduled:
            self.schedules[task] = _Schedule(args.cron is None, args.cron or args.delay_seconds, args.prompt, once,
                                             detail.outcome == 'scheduled')

        def ok(detail: nt.SchedulePromptDetail, body: _Body):
            return fmt.build_scheduled(fmt.Scheduled(
                'timer' if args.cron is None else 'cron', detail.outcome, task, args.delay_seconds, detail.iterations,
                args.end_early_on, detail.cancelled_by, body.text or None, fmt.Background(task, detail.log_path)))

        made.append(self._native('schedule', {'Prompt': args.prompt, **_given(
            DurationSeconds=args.delay_seconds, CronExpression=args.cron, MaxIterations=1 if once else args.max_iterations,
            TimerCondition=args.end_early_on, IsDaemon=args.outlive_task or None, ExactTiming=args.exact_timing or None)},
            result, ok))
        return made

    def _cancel_schedule(self, args: nt.CancelScheduleArgs, result: nt.ToolResult | None, call=None):
        targets = [args.schedule_id] if args.schedule_id else [
            name for name, known in self.schedules.items() if known.pending and known.timer]
        detail = result.detail if result and not result.interruption else None
        if not targets or detail is not None and detail.outcome == 'none_pending':
            return self._foreign(args, result)
        if detail is not None and detail.outcome == 'not_found':
            self._end_schedule(targets[0], fired=False)
            result = replace(result, detail=nt.CancelScheduleDetail(outcome='error'), content=result.content or (
                nt.TextPart(text=f'no task {fmt.go_quote(targets[0])} was found'),))
        ended = 'DONE' if detail is not None and detail.outcome == 'not_running' else None
        return [self._kill(target, result, ended) for target in targets]

    def _list_schedules(self, args: nt.ListSchedulesArgs, result: nt.ToolResult | None, call=None) -> _Native:
        def ok(detail: nt.ListSchedulesDetail, body: _Body):
            rows = []
            for item in detail.schedules:
                name = item.schedule_id or ''
                known = self.schedules.get(name)
                prompt = item.prompt or (known.prompt if known else '')
                if known and known.timer and not item.cron:
                    rows.append(fmt.timer_row(name, known.when, prompt))
                elif item.cron:
                    rows.append(fmt.cron_row(name, item.cron, prompt))
                else:
                    when = item.human_schedule or item.next_fire_at or ''
                    rows.append(fmt.TaskRow(name, 'schedule', when, f'Timer: {when}, Prompt: {prompt}'))
            return fmt.build_task_list(rows)

        return self._native('manage_task', {'Action': 'list', **fmt.SCHEDULES_ONLY}, result, ok)

    def _pause(self, args: nt.PauseArgs, result: nt.ToolResult | None, call=None) -> _Native:
        command = fmt.build_sleep(args.duration_ms)
        detail = result.detail if result and not result.interruption else None
        if args.duration_ms <= _FOREGROUND_PAUSE_MS or detail is None or detail.outcome != 'completed':
            return self._run(command, result, lambda detail, body: fmt.build_shell(
                fmt.Shell('killed' if detail.outcome == 'interrupted' else 'completed', body.text)))
        # A command can hold the turn for ten seconds. A longer one runs in the background and says when it is done.
        task = self._task()
        message = fmt.build_task_notice(fmt.TaskNotice(task, 'completed', fmt.build_shell(fmt.Shell('completed'))))
        native = self._run(command, result, lambda detail, body: fmt.build_background(fmt.Background(task)),
                           wait_ms=_SHORTEST_WAIT_MS)
        return replace(native, notices=(_Notice(message, task, fmt.parse_envelope(message).content),))

    def _current_time(self, args: nt.CurrentTimeArgs, result: nt.ToolResult | None, call=None) -> _Native:
        def ok(detail: nt.CurrentTimeDetail, body: _Body):
            at = _parse_time(detail.time.removesuffix(' UTC')) if detail.time else None
            shown = (fmt.build_current_time(datetime.fromtimestamp(at[0], timezone.utc).strftime('%Y-%m-%d %H:%M:%S'))
                     if at else detail.time or body.text)
            return fmt.build_shell(fmt.Shell('completed', shown))

        return self._run(fmt.CURRENT_TIME_COMMAND, result, ok)

    # Memory

    def _scope(self, store: str | None) -> str | None:
        """Antigravity has two stores. Any other name is of another harness's, and the default stands for it."""
        if store in (None, 'project', 'global'):
            return store
        self.lose(f'the memory store {store}')
        return None

    def _memory_read(self, args: nt.MemoryReadArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'start_line', 'max_lines')
        scope = self._scope(args.store)

        def ok(detail: nt.MemoryReadDetail, body: _Body):
            if detail.outcome in ('not_found', 'refused'):
                return _memory_error(detail.outcome, body.text, args.path)
            return fmt.build_memory_read(fmt.MemoryDocument(
                args.path or '', scope or 'project', body.text, detail.version or '', bool(detail.pinned),
                detail.doc_type or '', detail.description or '', detail.updated_at or '',
                len(body.text.encode()) if detail.size_bytes is None else detail.size_bytes,
                _lines(body.text) if detail.line_count is None else detail.line_count))

        return self._native('memory_read', _given(path=args.path, scope=scope), result, ok)

    def _memory_write(self, args: nt.MemoryWriteArgs, result: nt.ToolResult | None, call=None) -> _Native:
        scope = self._scope(args.store)

        def ok(detail: nt.MemoryWriteDetail, body: _Body):
            if detail.outcome not in ('created', 'updated'):
                text = body.text
                if detail.outcome == 'conflict' and detail.current_content and detail.current_content not in text:
                    text = f'{text}\n{detail.current_content}'.lstrip('\n')
                return _memory_error(detail.outcome, text, args.path, detail.current_version)
            content = args.content if args.content is not None else args.new_text or ''
            return fmt.build_memory_write(fmt.MemoryChange(
                args.path or '', scope or 'project', 'create' if detail.outcome == 'created' else 'update',
                detail.version or '', len(content.encode()) if detail.size_bytes is None else detail.size_bytes,
                _lines(content) if detail.line_count is None else detail.line_count,
                added_lines=detail.added_lines or 0, removed_lines=detail.removed_lines or 0))

        return self._native('memory_write', _given(
            path=args.path, mode=args.mode, scope=scope, description=args.description, type=args.doc_type,
            content=args.content, old_text=args.old_text, new_text=args.new_text, expected_etag=args.expected_version),
            result, ok)

    def _memory_delete(self, args: nt.MemoryDeleteArgs, result: nt.ToolResult | None, call=None) -> _Native:
        scope = self._scope(args.store)
        return self._native('memory_delete', _given(
            path=args.path, reason=args.reason, scope=scope, expected_etag=args.expected_version), result,
            lambda detail, body: fmt.build_memory_delete(args.path or '', scope or 'project'))

    def _memory_search(self, args: nt.MemorySearchArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'path', 'match_mode', 'context_lines', 'case_sensitive', 'normalized', 'cursor')
        scope = self._scope(args.store)
        return self._native('memory_search', {'query': ' '.join(args.queries or ()), **_given(
            scope=scope, type=args.doc_type, limit=args.limit)}, result, lambda detail, body: fmt.build_memory_search([
                fmt.MemoryMatch(match.path or '', match.store if match.store in ('project', 'global') else scope or 'project',
                                match.doc_type or '', match.description or '', match.text or '', match.score or 0)
                for match in detail.matches]))

    def _memory_list(self, args: nt.MemoryListArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'cursor')
        scope = self._scope(args.store)

        def ok(detail: nt.MemoryListDetail, body: _Body):
            for name in ('stores', 'next_cursor', 'truncated'):
                if getattr(detail, name, None):
                    self.lose(f'memory_list: {name}')
            return fmt.build_memory_search([
                fmt.MemoryMatch(entry.path or '', scope or 'project') for entry in detail.entries])

        return self._native('memory_search', {'query': args.path or '*', **_given(scope=scope, limit=args.limit),
                                              **fmt.MEMORY_LISTING}, result, ok)

    # Other tools

    def _load_skill(self, args: nt.LoadSkillArgs, result: nt.ToolResult | None, call=None) -> _Native:
        detail = result.detail if result and not result.interruption else None
        text = _Body(self, result.content).text if detail else ''
        if detail is None or detail.outcome != 'loaded' or not detail.skill_dir or not text:
            return self._foreign(args, result)
        self.unused(args, 'args')
        path = fmt.skill_path(detail.skill_dir)
        return self._read_file(nt.ReadFileArgs(path=path), replace(
            result, tool='read_file', detail=nt.ReadFileDetail(), content=(nt.TextPart(text=text),), native=None))

    def _generate_image(self, args: nt.GenerateImageArgs, result: nt.ToolResult | None, call=None) -> _Native:
        self.unused(args, 'transparent_background', 'include_recent_images', 'animated')

        def ok(detail: nt.GenerateImageDetail, body: _Body):
            if detail.revised_prompt:
                self.lose('generate_image: revised_prompt')
            # Without the image itself, the place it was saved at is all there is to say.
            text = '\n'.join(fmt.build_image(path) for path in placed(body) or detail.saved_paths or (None,))
            return f'{text}\n{body.text}' if body.text else text

        def placed(body: _Body) -> list[str]:
            return [item.path for item in body.items if isinstance(item, Placed)]

        native = self._native('generate_image', {'Prompt': args.prompt or '', **_given(
            ImageName=args.name, ImagePaths=list(args.reference_image_paths) if args.reference_image_paths else None,
            AspectRatio=args.aspect_ratio)}, result, ok)
        old = getattr(result and result.detail, 'saved_paths', None) or ()
        new = [item.get('uri') for item in native.media]
        return replace(native, moved=tuple(zip(old, map(_path, new)))) if len(old) == len(new) else native

    def _run_workflow(self, args: nt.RunWorkflowArgs, result: nt.ToolResult | None, call=None) -> _Native:
        if not self.same:  # each harness has a script language of its own
            return self._foreign(args, result)

        def ok(detail: nt.RunWorkflowDetail, body: _Body):
            if detail.outcome == 'started':
                return fmt.build_background(fmt.Background(detail.task_id or self._task(), output=body.text))
            return fmt.build_workflow(fmt.Workflow(args.name, detail.summary or '', output=body.text))

        return self._native('run_workflow', _given(
            Script=args.script, ScriptPath=args.script_path, Args=args.args, Cwd=args.working_dir,
            Description=args.description, WaitMsBeforeAsync=args.wait_ms_before_async), result, ok)

    def _structured_output(self, args: nt.StructuredOutputArgs, result: nt.ToolResult | None, call=None) -> _Native:
        output = self._plain(args.output)
        return self._native('finish', output if isinstance(output, dict) else {'output': output}, result,
                            lambda detail, body: fmt.FINISHED)

    def _untold(self, script: str | None, launched: Sequence[nt.Part], printed: Sequence[nt.Part]) -> tuple[nt.Part, ...]:
        """What a running script's command printed and the model is given nowhere else: neither at the launch nor by a later
        call that asks about the script. Scripts print an output as it is or inside JSON."""
        words, others = [launched], [launched]  # an Antigravity step that failed or was cut short may show less than it holds
        for answer in self._told_later(script):
            if not answer.interruption:
                words.append(answer.content)
                others += [answer.content] if answer.detail.outcome != 'error' else []
        output = _text(printed).strip()
        said = any(form in _text(parts) for parts in words for form in (output, _json(output)[1:-1]))
        return tuple(part for part in printed if (
            not said if isinstance(part, nt.TextPart) else all(part not in parts for parts in others)))

    def _told_later(self, script: str | None) -> Iterable[nt.ToolResult]:
        """The answers about a script to the calls after the one being converted. After what a compaction kept come the turns
        that follow it."""
        for scope in self.scopes:
            place = scope.places[id(scope.at)]
            yield from (answer for later, answer in scope.asked.get(script, ()) if later > place)

    def _run_script(self, args: nt.RunScriptArgs, result: nt.ToolResult | None, call=None):
        """A Codex script: the calls it made, as Codex recorded them, or the script itself when none were."""
        detail = result.detail if result and isinstance(result.detail, nt.RunScriptDetail) else None
        actions = detail.actions if detail else ()
        if detail and detail.outcome == 'running' and not result.interruption:
            only = actions[0].call.arguments if len(actions) == 1 else None
            if isinstance(only, nt.ShellArgs):
                if args.source:
                    self.lose('run_script: source')
                self.unused(args, 'yield_time_ms', 'max_output_tokens')
                # The result names the task that later polls ask about. What its command printed is most often in one of theirs.
                content, done = result.content, actions[0].result
                if done:
                    content += self._untold(detail.cell_id, content, done.content)
                    self.unsaid(done.detail)
                    if done.interruption:
                        self.lose('run_script: interruption of its command')
                return self._shell(replace(only, background=True), replace(
                    result, tool='shell', native=None, content=content,
                    detail=nt.ShellDetail(state='running', task_id=detail.cell_id)))
            if actions:
                self.lose('run_script: actions')
            native = self._foreign(args, None)
            running = f'Script running with cell ID {detail.cell_id}' if detail.cell_id else 'Script running'
            return replace(self._native(native.name, native.args, result, lambda detail, body: (
                f'{running}\n{body.text}' if body.text else running)), foreign=True)
        if not actions:
            return self._foreign(args, result)
        if args.source:
            self.lose('run_script: source')
        self.unused(args, 'yield_time_ms', 'max_output_tokens')
        if result.content:
            self.lose('run_script: output')
        if detail.outcome != 'completed':
            self.lose('run_script: outcome')
        if result.interruption:
            self.lose('run_script: interruption')
        made: list[_Native] = []
        for action in actions:
            for native in self.convert(action.call, action.result):
                made.append(native)
                self.next_result += native.answered  # a later action's task is named by its place
        self.next_result -= sum(native.answered for native in made)
        return made

    def _other_tool(self, args: nt.OtherToolArgs, result: nt.ToolResult | None, call: nt.ToolCall) -> _Native:
        if self.same:
            stored = _opaque_message(args.native or call.native, 'agy-tool-call-v1', proto.ChatToolCall)
            detail = getattr(result and result.detail, 'native', None) or (result.native if result else None)
            step = _opaque_message(detail, 'agy-step-v1', proto.CortexStep)
            if stored and (result is None or step):
                body = _Body(self, result.content if result else ())
                return _Native(args.name, {}, original=(stored, step), notes=body.notes, media=body.media)
        given = self._plain(args.arguments)
        name = f'{args.namespace}_{args.name}' if args.namespace else args.name
        return self._foreign(args, result, name=name,
                             given=given if isinstance(given, dict) else {} if given is None else {'input': given})


# What the calls above need

def _is_reply(entry: nt.Entry) -> bool:
    if isinstance(entry.body, nt.Text):
        return entry.role != 'user'
    return isinstance(entry.body, (nt.Thinking, nt.ToolCall))


def _text(parts: Iterable[nt.Part]) -> str:
    return '\n'.join(part.text for part in parts if isinstance(part, nt.TextPart))


def _silent(detail: Any, body: _Body) -> str:
    return fmt.build_shell(fmt.Shell('completed', body.text))


def _task_state(detail: nt.TaskControlDetail, default: str) -> str:
    return _TASK_STATES.get(detail.state.lower(), detail.state.upper()) if detail.state else default


def _task_row(row: Mapping[str, Any]) -> fmt.TaskRow:
    def text(*names: str) -> str:
        return next((str(row[name]) for name in names if row.get(name)), '')
    return fmt.TaskRow(text('task_id', 'taskId', 'id'), text('tool', 'toolName'), text('summary', 'toolSummary'),
                       text('description'), text('started_at', 'startTime'), text('log_path', 'log_uri', 'logUri'),
                       bool(row.get('daemon') or row.get('isDaemon')))


def _artifact(given: nt.ArtifactMetadata | None, *, stored: bool = False) -> dict[str, Any] | None:
    if given is None:
        return None
    values = (given.summary, given.user_facing, given.request_feedback)
    names = ('summary', 'user_facing', 'request_feedback') if stored else ('Summary', 'UserFacing', 'RequestFeedback')
    return {name: value for name, value in zip(names, values) if value is not None}


def _diff(hunks: Sequence[nt.DiffHunk] | None) -> dict[str, Any] | None:
    """The payload's diff. It is one run of lines, so several separate changes can't be told apart in it."""
    if not hunks or len(hunks) != 1:
        return None
    kinds = {'+': proto.UnifiedDiffLineType.INSERT, '-': proto.UnifiedDiffLineType.DELETE}
    hunk = hunks[0]
    start = hunk.old_start + (not hunk.old_lines)
    return dict(start_line=start, end_line=start + max(hunk.old_lines - 1, 0), unified_diff=dict(lines=[
        dict(text=line[1:], type=kinds.get(line[:1], proto.UnifiedDiffLineType.UNCHANGED)) for line in hunk.lines]))


def _file_command(change: nt.PatchOperation) -> str | None:
    """The command for a change that is only a delete or a move."""
    if isinstance(change, nt.PatchDelete):
        return fmt.delete_command(change.path)
    if isinstance(change, nt.PatchUpdate) and change.move_to and not any(
            line[:1] in '+-' for hunk in change.hunks for line in hunk.lines if line):
        return fmt.move_command(change.path, change.move_to)
    return None


def _answer(answers: Sequence[nt.QuestionAnswer], number: int, question_id: str | None,
            options: Mapping[str, str]) -> fmt.Answer | None:
    """What was answered to one question, if it was. Antigravity names a choice by the whole text it was shown."""
    for position, answer in enumerate(answers):
        if answer.question_index == number or answer.question_index is None and (
                answer.question_id == question_id if answer.question_id and question_id else position == number):
            typed = '; '.join(text for text in (answer.free_text, answer.note) if text)
            if answer.selected or typed or answer.skipped:
                return fmt.Answer(tuple(options.get(label, label) for label in answer.selected), typed, bool(answer.skipped))
    return None


def _memory_error(outcome: str, text: str, path: str | None, version: str | None = None) -> fmt.StepText:
    code = {'not_found': 'ERR_NOT_FOUND', 'missing': 'ERR_NOT_FOUND', 'conflict': 'ERR_CONFLICT'}.get(outcome, 'ERR_REFUSED')
    if not text.startswith('ERR_'):
        current = f' (current etag={version})' if version else ''
        text = f'{code}: {text or path or "no reason was recorded"}{current}'
    return fmt.StepText(fmt.ERROR, error=text)


def _usage(usage: nt.TokenUsage | None) -> dict[str, Any]:
    """Recorded counts only. Antigravity counts cached input apart, where `input_tokens` includes it."""
    if usage is None:
        return {}
    fresh = usage.input_tokens
    if fresh is not None:
        fresh = max(fresh - (usage.cached_input_tokens or 0) - (usage.cache_write_tokens or 0), 0)
    counts = _given(input_tokens=fresh, output_tokens=usage.output_tokens, cache_write_tokens=usage.cache_write_tokens,
                    cache_read_tokens=usage.cached_input_tokens, thinking_output_tokens=usage.reasoning_tokens)
    return _given(model_usage=counts or None, model_cost=usage.cost_usd)


def _model_number(reply: Sequence[nt.Entry]) -> int | None:
    """The number Antigravity knows a reply's model by. Without it, Antigravity sends none of the reply's reasoning back.

    Prefer the signed thinking payload's numeric model over entry.model so generator_model matches the signature's source.
    """
    named = [
        entry.body.opaque.model for entry in reply if isinstance(entry.body, nt.Thinking) and entry.body.opaque
    ] + [entry.model for entry in reply]
    return next((int(name) for name in named if name and re.fullmatch('[0-9]{1,9}', name)), None)


def _relocated(result: proto.Message, text: str, media: Sequence[proto.Message]) -> proto.Message:
    """A stored result with its text and media as they are in this conversation, and untouched when neither changed."""
    changed: dict[str, Any] = {}
    if result.get('result', '') != text:
        changed['result'] = text or None
    if media or result.get('media'):
        changed['media'] = media
    return result.replace(**changed) if changed else result


def _background(step: proto.Message) -> proto.Message | None:
    """The task of a call Antigravity itself moved to the background, which its model saw as one that is running."""
    details = step.get('task_details')
    return details if details and details.get('moved_to_background_at') else None


def _short_error(step: proto.Message) -> str:
    error = step.get('error')
    return error.get('short_error', '') if error else ''


def _still_says(tool: str, before: fmt.StepText, after: fmt.StepText) -> bool:
    """Whether a stored result says what the typed one does, so that its other fields still belong to it.

    What Antigravity put in front of a result, where it made an edit, a task's log file and its remarks about the sandbox
    are not in the typed one.
    """
    kinds = [reading.interruption and reading.interruption.kind for reading in (
        fmt.read_step(tool, step) for step in (before, after))]
    if kinds[0] != kinds[1]:
        return False
    if before.error or after.error:
        failed = fmt.parse_shell(before.result) if tool == 'run_command' and not before.error else None
        return after.error == (failed.output or failed.error if failed and failed.state == 'failed' else before.error)
    if fmt.split_result_prefix(before.result)[1] == fmt.split_result_prefix(after.result)[1]:
        return True
    parser = {'edit_file': fmt.parse_edit, 'manage_task': fmt.parse_task_status, 'run_command': fmt.parse_shell}.get(tool)
    said = [parser(step.result) if parser else None for step in (before, after)]
    if None in said:  # a cancelled command that printed nothing is stored with Antigravity's own sentence about that
        return bool(kinds[0] == 'cancelled' and said[0] and not said[0].output and not after.result)
    names = {'edit_file': ('edits', 'replacements', 'additions', 'deletions'), 'manage_task': ('status', 'output'),
             'run_command': ('state', 'output', 'exit_code')}[tool]
    return all(getattr(said[0], name) == getattr(said[1], name) for name in names)


# Goals

def _command_name(body: nt.UserCommand) -> str:
    return body.name.strip().removeprefix('/')


# Who sent a prompt, as Antigravity stores it. A person is anyone else.
_PROMPT_SOURCES = {'mv2': Source.SYSTEM_SDK, 'harness': Source.USER_IMPLICIT}


def _prompt_source(stored: int | None) -> str:
    """Who sent a stored prompt, as the reader says it. Antigravity has more sources than the transcript."""
    if stored == Source.SYSTEM_SDK:
        return 'mv2'
    return 'person' if stored in (None, Source.UNSPECIFIED, Source.USER_EXPLICIT) else 'harness'


def _distinct(entries: Iterable[nt.Entry]) -> tuple[nt.Entry, ...]:
    """The same entries, each an object of its own. A compaction can keep the very entry of an earlier turn."""
    return tuple(replace(entry, body=replace(entry.body, kept=_distinct(entry.body.kept)))
                 if isinstance(entry.body, nt.Compaction) else replace(entry) for entry in entries)


def _goal_news(entry: nt.Entry) -> tuple[str, ...] | None:
    """What an entry says of a goal, to tell a copy of it by, or None when it says nothing."""
    body = entry.body
    if isinstance(body, nt.UserCommand) and _command_name(body) == 'goal':
        return 'command', (body.args or '').strip()
    if isinstance(body, nt.Text) and entry.role != 'user':
        said = ''.join(part.text for part in body.parts if isinstance(part, nt.TextPart))
        return ('reply', said) if fmt.goal_end(said) else None
    if isinstance(body, (nt.ToolCall, nt.ToolResult)) and body.tool == 'update_goal':
        return body.entry_kind, body.call_id
    if isinstance(body, nt.HarnessNote) and body.topic == 'goal':
        return 'note', body.event or '', ''.join(part.text for part in body.content if isinstance(part, nt.TextPart))
    return None


@dataclass(frozen=True)
class _Goal:
    """The goal a conversation works on, if it has one."""
    entry: nt.Entry | None = None  # its newest `/goal` command
    paused: bool = False
    replaced: tuple[int, ...] = ()  # Antigravity's own goals before it, which end only if it is written as a command

    @property
    def stage(self) -> int:
        """2 for a goal that runs, 1 for one that is paused, 0 for none."""
        return 0 if self.entry is None else 1 if self.paused else 2


def _goal_commands(turns: Iterable[nt.Turn]) -> frozenset[int]:
    """The `/goal` entries, by `id`, to write as commands: the one still running, and those Antigravity itself ended.

    Antigravity runs every `/goal` until a later reply holds its marker or a later `/goal` takes its place. So a goal that
    ended in any other way, or was paused, must be written as plain text.

    What a compaction kept of the past is no news: it neither starts a goal again nor ends the one running now. A goal goes on
    from its newest copy, since the model sees only what follows the compaction. A copy has the row of the original, another
    one or none, as harnesses differ, so without the row it is told by what it says.

    But a new pause or end of a goal can say the same as an old one. It is old for sure when its time is before the goal's, or
    when that goal or a row known from before the compaction was kept after it, as what is kept stays in order. A later time
    proves nothing, since Claude gives copies the time of the compaction. Where none of this tells, the first repeats can be
    old and the rest new, from any of them on. The goal runs on only if it does in every such reading: one started by
    mistake does more harm than one that has to be typed again. It is enough to follow the worst of them, as no event turns a
    worse state into a better one than it makes of a better state.

    A compaction that was itself kept can hold what is older than the entries before it. So what it kept is read by itself,
    from each way the goal can stand there, and says nothing of the age of those entries.
    """
    commands: set[int] = set()
    updates: dict[str, str] = {}
    known: dict[tuple, nt.Entry] = {}  # the original of what was said last, by its row and by its content
    originals: dict[int, nt.Entry] = {}  # the entry that each one is a copy of, or itself, by the `id` of the copy
    order: dict[int, int] = {}  # the place of each original among them, by its `id`
    recent: set[tuple] = set()  # the rows and contents first seen in the compaction being read

    def copied(entry: nt.Entry) -> tuple[nt.Entry | None, bool, bool]:
        """The original of an entry, if it has one, whether they have the same row, and whether that row is from before the
        compaction being read."""
        way = next((way for way in ways(entry) if way in known), None)
        return (known[way], way[0] is not None, way[0] is not None and way not in recent) if way else (None, False, False)

    def ways(entry: nt.Entry) -> tuple[tuple, ...]:
        news = _goal_news(entry)
        return (*(((entry.ref, news), (entry.ref, news[0])) if entry.ref else ()), (None, news)) if news else ()

    def learn(entry: nt.Entry, original: nt.Entry | None = None) -> None:
        originals[id(entry)] = original or entry
        order.setdefault(id(original or entry), len(order))
        for way in ways(entry):
            if way not in known:
                recent.add(way)
            if original is None or way[0] is not None:
                known[way] = original or entry
            else:  # an old copy doesn't take the place of what was said last in these words
                known.setdefault(way, original)

    def happened(now: _Goal, entry: nt.Entry, own: bool) -> _Goal:
        """The goal after an entry that says something new."""
        body, event = entry.body, None
        if isinstance(body, nt.UserCommand):
            args = (body.args or '').strip()
            if own or args.lower() not in _GOAL_CLOSING_ARGS:
                replaced = (*now.replaced, id(now.entry)) if own and now.stage == 2 else now.replaced
                return _Goal(entry, replaced=replaced) if args else now
            event = 'goal_paused' if args.lower() == 'pause' else 'goal_cleared'
        elif isinstance(body, nt.Text):
            if own and now.stage == 2:
                commands.update((*now.replaced, id(now.entry)))
            event = 'goal_met'
        elif isinstance(body, nt.ToolCall):
            updates[body.call_id] = 'goal_met' if body.arguments.status == 'complete' else 'goal_paused'
        elif isinstance(body, nt.ToolResult):
            event = updates.get(body.call_id) if body.detail is not None and body.detail.outcome == 'ok' else None
        elif body.event in _GOAL_ENDS:
            event = body.event
        elif body.event in ('goal_continue', 'goal_not_met'):
            return replace(now, paused=False)  # only a goal that went on is checked or continued
        elif body.event == 'goal_set' and now.paused:
            return _Goal()  # it may be another goal than the paused one
        return now if event is None else _Goal(now.entry, now.entry is not None) if event == 'goal_paused' else _Goal()

    def worst(*goals: _Goal) -> _Goal:
        return min(goals, key=lambda each: each.stage)

    def carried(old: list[_Goal], kept: Iterable[nt.Entry], own: bool) -> tuple[list[_Goal], _Goal]:
        """How a goal stands after a compaction that kept these entries: for each way it can stand before, if all repeats are
        old, and at worst."""
        new = worst(*old)
        goal_kept, last = False, -1  # the place of the newest original so far
        for entry in kept:
            news = _goal_news(entry)
            if entry.abandoned:
                continue
            if isinstance(entry.body, nt.Compaction):
                (*old, new), inner = carried([*old, new], entry.body.kept, own)
                new = worst(new, inner)
            if news is None:
                continue
            original, same_row, known_row = copied(entry)
            learn(entry, original)
            if original is None:
                *old, new = (happened(each, entry, own) for each in (*old, new))
                continue
            goal = next((originals[id(each.entry)] for each in (*old, new) if each.entry), None)
            if known_row or original is goal:
                new = worst(*old)  # what was kept before an old entry is old too
            goal_kept = goal_kept or original is goal
            in_order, last = order[id(original)] > last, max(last, order[id(original)])
            *old, new = (replace(each, entry=entry) if each.entry and originals[id(each.entry)] is original else each
                         for each in (*old, new))
            closing = news[0] == 'command' and not own and news[1].lower() in _GOAL_CLOSING_ARGS
            # Between the copies of a goal and of what came later, `goal_set` is the copy of what was set with that goal.
            set_with_it = news[:2] == ('note', 'goal_set') and goal_kept and in_order
            if goal and (closing or news[0] in ('reply', 'note') and not set_with_it) and not same_row:
                at, began = _parse_time(entry.at), _parse_time(goal.at)
                if not (at and began and at < began):
                    new = happened(worst(*old, new), entry, own)
        return old, new

    now = _Goal()
    for turn in turns:
        own = turn.source_harness == 'agy'
        for entry in turn.entries:
            if entry.abandoned:
                continue
            if _goal_news(entry) is not None:
                learn(entry)
                now = happened(now, entry, own)
            elif isinstance(entry.body, nt.Compaction):
                recent.clear()
                (old,), new = carried([now], entry.body.kept, own)
                now = worst(old, new)
    return frozenset(commands.union(now.replaced, (id(now.entry),)) if now.stage == 2 else commands)
