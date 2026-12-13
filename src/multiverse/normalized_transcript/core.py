"""Core types of the normalized transcript (schema version 1).

Leaf package with no imports from harnesses, runtime, universe or plugins.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
from typing import Any, ClassVar, Literal, Sequence, TYPE_CHECKING

if TYPE_CHECKING:
    from .tools import ToolArgs, ToolDetail

SCHEMA_VERSION = 1
CATALOG_VERSION = 1

Role = Literal['user', 'assistant', 'harness']
TurnKind = Literal['prompt', 'command', 'preamble']
TurnSource = Literal['person', 'mv2', 'agent', 'task_notice', 'schedule', 'harness']
TurnEndState = Literal['finished', 'interrupted', 'error']
PromptSource = Literal['person', 'mv2', 'harness']
PartKind = Literal['text', 'image', 'audio', 'file', 'resource', 'resource_link', 'opaque']
EntryKind = Literal[
    'prompt',
    'text',
    'thinking',
    'tool_call',
    'tool_result',
    'user_command',
    'user_shell',
    'session_context',
    'harness_note',
    'task_notice',
    'agent_message',
    'scheduled_prompt',
    'compaction',
]
InterruptionKind = Literal['cancelled', 'rejected', 'blocked', 'timed_out']
InterruptionBy = Literal['user', 'rule', 'hook', 'safety', 'plugin', 'harness']
TaskKind = Literal['shell', 'agent', 'mcp', 'workflow', 'monitor', 'script']
TaskNoticeStatus = Literal['completed', 'failed', 'cancelled', 'stopped', 'unfinished_at_restart', 'event']
AgentRelation = Literal['subagent', 'coordinator', 'teammate', 'other_session']
ScheduleKind = Literal['timer', 'cron']
CompactionTrigger = Literal['person', 'harness', 'plugin']
GoalNoteEvent = Literal['goal_set', 'goal_continue', 'goal_not_met', 'goal_met', 'goal_paused', 'goal_cleared']
GOAL_NOTE_EVENTS: tuple[str, ...] = (
    'goal_set', 'goal_continue', 'goal_not_met', 'goal_met', 'goal_paused', 'goal_cleared',
)


@dataclass(frozen=True, kw_only=True)
class OpaquePayload:
    """Harness-private bytes with provenance; restored only for matching source provenance."""

    kind: ClassVar[Literal['opaque']] = 'opaque'
    format: str
    data: bytes
    harness: str | None = None
    model: str | None = None
    account: str | None = None
    provider: str | None = None
    byte_size: int | None = None

    def __post_init__(self):
        if not isinstance(self.format, str) or not self.format:
            raise ValueError('OpaquePayload.format must be a non-empty string')
        if not isinstance(self.data, bytes):
            raise TypeError('OpaquePayload.data must be bytes')

    @classmethod
    def from_json(
        cls,
        value: Any,
        *,
        format: str,
        harness: str | None = None,
        model: str | None = None,
        account: str | None = None,
        provider: str | None = None,
    ) -> OpaquePayload:
        """Encode a JSON-safe value as UTF-8 bytes inside an OpaquePayload."""
        raw = json.dumps(value, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
        return cls(
            format=format,
            data=raw,
            harness=harness,
            model=model,
            account=account,
            provider=provider,
            byte_size=len(raw),
        )

    def to_json(self) -> Any:
        """Decode UTF-8 JSON bytes carried by this payload."""
        return json.loads(self.data.decode('utf-8'))


@dataclass(frozen=True, kw_only=True)
class TextPart:
    """Plain text content part."""

    kind: ClassVar[Literal['text']] = 'text'
    text: str


@dataclass(frozen=True, kw_only=True)
class ImagePart:
    """Self-contained image part, or a missing-file placeholder with its original path."""

    kind: ClassVar[Literal['image']] = 'image'
    mime_type: str | None = None
    data: bytes | None = None
    path: str | None = None
    missing: bool = False
    file_id: str | None = None
    detail: str | None = None
    size_bytes: int | None = None


@dataclass(frozen=True, kw_only=True)
class AudioPart:
    """Self-contained audio part, or a saved-file/missing placeholder."""

    kind: ClassVar[Literal['audio']] = 'audio'
    mime_type: str | None = None
    data: bytes | None = None
    path: str | None = None
    missing: bool = False
    file_id: str | None = None
    size_bytes: int | None = None


@dataclass(frozen=True, kw_only=True)
class FilePart:
    """Generic binary or document part (PDF, video, office documents, attachments)."""

    kind: ClassVar[Literal['file']] = 'file'
    mime_type: str | None = None
    data: bytes | None = None
    path: str | None = None
    name: str | None = None
    missing: bool = False
    file_id: str | None = None
    size_bytes: int | None = None


@dataclass(frozen=True, kw_only=True)
class ResourcePart:
    """Embedded MCP resource carrying text, raw bytes, or a saved file path."""

    kind: ClassVar[Literal['resource']] = 'resource'
    uri: str
    mime_type: str | None = None
    text: str | None = None
    data: bytes | None = None
    path: str | None = None
    missing: bool = False
    size_bytes: int | None = None


@dataclass(frozen=True, kw_only=True)
class ResourceLinkPart:
    """Reference to an MCP resource without embedded content."""

    kind: ClassVar[Literal['resource_link']] = 'resource_link'
    uri: str
    name: str | None = None
    description: str | None = None
    mime_type: str | None = None


Part = TextPart | ImagePart | AudioPart | FilePart | ResourcePart | ResourceLinkPart | OpaquePayload


@dataclass(frozen=True, kw_only=True)
class TokenUsage:
    """Recorded token counters and cost; None is distinct from an observed zero.

    `input_tokens` includes `cached_input_tokens`, matching `harnesses.types.Usage`.
    """

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    cost_usd: float | None = None


@dataclass(frozen=True, kw_only=True)
class TaskUsage:
    """Summary usage attached to a finished subagent or background task."""

    tokens: int | None = None
    tool_uses: int | None = None
    duration_ms: int | float | None = None


@dataclass(frozen=True, kw_only=True)
class Interruption:
    """Shared interruption record attachable to any ToolResult."""

    kind: InterruptionKind
    by: InterruptionBy | None = None
    reason: str | None = None
    feedback: str | None = None
    started: bool | None = None
    timeout_ms: int | None = None


@dataclass(frozen=True, kw_only=True)
class Prompt:
    """Input prompt delivered to the agent; optionally carries an async-question reply."""

    entry_kind: ClassVar[Literal['prompt']] = 'prompt'
    parts: tuple[Part, ...] = ()
    source: PromptSource | None = None
    started_turn: bool | None = None
    reply_to: str | None = None
    question: str | None = None
    answer: str | None = None


@dataclass(frozen=True, kw_only=True)
class Text:
    """Ordered content parts of a conversational message (typically assistant text)."""

    entry_kind: ClassVar[Literal['text']] = 'text'
    parts: tuple[Part, ...] = ()


@dataclass(frozen=True, kw_only=True)
class Thinking:
    """Model reasoning block: readable text, optional opaque payload, and redacted flag."""

    entry_kind: ClassVar[Literal['thinking']] = 'thinking'
    text: str | None = None
    opaque: OpaquePayload | None = None
    redacted: bool = False


@dataclass(frozen=True, kw_only=True)
class ToolCall:
    """One normalized tool call; `tool` is inferred from `arguments` when omitted.

    `unanswered` marks a call with no stored result (separate from `Entry.abandoned`,
    which marks an entry off the history after a rewind).
    """

    entry_kind: ClassVar[Literal['tool_call']] = 'tool_call'
    call_id: str
    arguments: ToolArgs
    tool: str = ''
    unanswered: bool = False
    native: OpaquePayload | None = None

    def __post_init__(self):
        from .tools import TOOL_SPECS
        inferred = getattr(type(self.arguments), 'tool_name', None)
        tool = self.tool or inferred
        if not tool or tool not in TOOL_SPECS:
            raise ValueError(f'Unknown normalized tool {tool!r}')
        spec = TOOL_SPECS[tool]
        if not isinstance(self.arguments, spec.args_type):
            raise TypeError(
                f'ToolCall({tool!r}) requires {spec.args_type.__name__}, got {type(self.arguments).__name__}'
            )
        if not self.tool:
            object.__setattr__(self, 'tool', tool)


@dataclass(frozen=True, kw_only=True)
class ToolResult:
    """One normalized tool result; `content` is the single canonical payload home.

    `detail` may be None only when `interruption` is set; in that case `tool` must be named.
    """

    entry_kind: ClassVar[Literal['tool_result']] = 'tool_result'
    call_id: str
    detail: ToolDetail | None = None
    tool: str = ''
    content: tuple[Part, ...] = ()
    interruption: Interruption | None = None
    native: OpaquePayload | None = None

    def __post_init__(self):
        from .tools import TOOL_SPECS
        if self.detail is None:
            if self.interruption is None:
                raise ValueError('ToolResult.detail may be None only when interruption is set')
            if not self.tool or self.tool not in TOOL_SPECS:
                raise ValueError(f'Unknown normalized tool {self.tool!r}')
            return
        inferred = getattr(type(self.detail), 'tool_name', None)
        tool = self.tool or inferred
        if not tool or tool not in TOOL_SPECS:
            raise ValueError(f'Unknown normalized tool {tool!r}')
        spec = TOOL_SPECS[tool]
        if not isinstance(self.detail, spec.detail_type):
            raise TypeError(
                f'ToolResult({tool!r}) requires {spec.detail_type.__name__}, got {type(self.detail).__name__}'
            )
        if not self.tool:
            object.__setattr__(self, 'tool', tool)


@dataclass(frozen=True, kw_only=True)
class UserCommand:
    """A slash command typed by the person."""

    entry_kind: ClassVar[Literal['user_command']] = 'user_command'
    name: str
    args: str | None = None
    output: str | None = None
    expansion: str | None = None
    model_saw: bool | None = None


@dataclass(frozen=True, kw_only=True)
class UserShell:
    """A shell escape (`!cmd`) run by the person from the prompt."""

    entry_kind: ClassVar[Literal['user_shell']] = 'user_shell'
    command: str
    output: str | None = None
    stderr: str | None = None
    exit_code: int | None = None


@dataclass(frozen=True, kw_only=True)
class SessionContext:
    """Session-bound context added by the source harness; written back only to the same harness."""

    entry_kind: ClassVar[Literal['session_context']] = 'session_context'
    kind: str
    text: str | None = None
    opaque: OpaquePayload | None = None


@dataclass(frozen=True, kw_only=True)
class HarnessNote:
    """Event-bound note from the harness; written into every harness as its own system note.

    When `topic == 'goal'`, `event` (if set) must be one of `GOAL_NOTE_EVENTS`.
    """

    entry_kind: ClassVar[Literal['harness_note']] = 'harness_note'
    content: tuple[Part, ...] = ()
    event: str | None = None
    topic: str | None = None
    started_turn: bool | None = None

    def __post_init__(self):
        if self.topic == 'goal' and self.event is not None and self.event not in GOAL_NOTE_EVENTS:
            raise ValueError(f'Goal HarnessNote.event must be one of {GOAL_NOTE_EVENTS!r}, got {self.event!r}')


@dataclass(frozen=True, kw_only=True)
class TaskNotice:
    """Completion or status notice from background work."""

    entry_kind: ClassVar[Literal['task_notice']] = 'task_notice'
    task_id: str | None = None
    started_by: str | None = None
    task_kind: TaskKind | None = None
    status: TaskNoticeStatus | None = None
    summary: str | None = None
    content: tuple[Part, ...] = ()
    usage: TaskUsage | None = None
    output_path: str | None = None
    workspace: str | None = None
    started_turn: bool | None = None


@dataclass(frozen=True, kw_only=True)
class AgentMessage:
    """Message from another agent through the harness's own inter-agent messaging."""

    entry_kind: ClassVar[Literal['agent_message']] = 'agent_message'
    sender: str | None = None
    recipient: str | None = None
    relation: AgentRelation | None = None
    content: tuple[Part, ...] = ()
    opaque: OpaquePayload | None = None
    sent_at: str | None = None
    priority: str | None = None
    summary: str | None = None
    started_turn: bool | None = None


@dataclass(frozen=True, kw_only=True)
class ScheduledPrompt:
    """A timer or cron job firing."""

    entry_kind: ClassVar[Literal['scheduled_prompt']] = 'scheduled_prompt'
    prompt: str
    schedule_id: str | None = None
    kind: ScheduleKind | None = None
    iteration: int | None = None
    fired_at: str | None = None
    started_turn: bool | None = None


@dataclass(frozen=True, kw_only=True)
class Compaction:
    """Compaction boundary keeping both summary/opaque checkpoint and carried-across entries.

    An empty `covers` tuple means everything before this compaction.
    """

    entry_kind: ClassVar[Literal['compaction']] = 'compaction'
    trigger: CompactionTrigger | None = None
    instructions: str | None = None
    summary: str | None = None
    opaque: OpaquePayload | None = None
    covers: tuple[str, ...] = ()
    kept: tuple[Entry, ...] = ()


EntryBody = (
    Prompt
    | Text
    | Thinking
    | ToolCall
    | ToolResult
    | UserCommand
    | UserShell
    | SessionContext
    | HarnessNote
    | TaskNotice
    | AgentMessage
    | ScheduledPrompt
    | Compaction
)

ENTRY_BODY_TYPES: dict[str, type] = {
    'prompt': Prompt,
    'text': Text,
    'thinking': Thinking,
    'tool_call': ToolCall,
    'tool_result': ToolResult,
    'user_command': UserCommand,
    'user_shell': UserShell,
    'session_context': SessionContext,
    'harness_note': HarnessNote,
    'task_notice': TaskNotice,
    'agent_message': AgentMessage,
    'scheduled_prompt': ScheduledPrompt,
    'compaction': Compaction,
}


@dataclass(frozen=True, kw_only=True)
class Entry:
    """One atomic normalized transcript item with uniform provenance and history metadata."""

    body: EntryBody
    role: Role | None = None
    ref: str | None = None
    part_index: int | None = None
    cursor: str | None = None
    group_id: str | None = None
    at: str | None = None
    working_dir: str | None = None
    phase: str | None = None
    stop: str | None = None
    model: str | None = None
    effort: str | None = None
    usage: TokenUsage | None = None
    in_context: bool = True
    abandoned: bool = False
    native: OpaquePayload | None = None

    @property
    def kind(self) -> EntryKind:
        return self.body.entry_kind


@dataclass(frozen=True, kw_only=True)
class Turn:
    """One conversation turn grouping atomic entries from a single source harness."""

    id: str | None = None
    kind: TurnKind = 'prompt'
    entries: tuple[Entry, ...] = ()
    source: TurnSource | None = None
    source_harness: str | None = None
    source_format: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    end_state: TurnEndState | None = None
    end_reason: str | None = None
    model: str | None = None
    effort: str | None = None
    usage: TokenUsage | None = None
    in_context: bool = True
    native: OpaquePayload | None = None

    def with_entry(self, entry: Entry) -> Turn:
        """Return a new Turn with `entry` appended."""
        return replace(self, entries=(*self.entries, entry))

    def with_entries(self, entries: Sequence[Entry]) -> Turn:
        """Return a new Turn with `entries` appended."""
        return replace(self, entries=(*self.entries, *entries))


@dataclass(frozen=True, kw_only=True)
class NormalizedTranscript:
    """Top-level normalized transcript envelope and ordered turns."""

    turns: tuple[Turn, ...] = ()
    schema_version: int = SCHEMA_VERSION
    catalog_version: int = CATALOG_VERSION
    partial: bool = False
    session_id: str | None = None
    generation: str | None = None
    cwd: str | None = None
    title: str | None = None
    system: str | None = None
    tip: str | None = None
    gap: str | None = None
    summary: str | None = None
    lost: tuple[str, ...] = ()

    def with_turn(self, turn: Turn) -> NormalizedTranscript:
        """Return a new NormalizedTranscript with `turn` appended."""
        return replace(self, turns=(*self.turns, turn))
