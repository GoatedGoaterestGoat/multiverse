"""Normalized tool catalog (catalog version 1).

Every tool defines a frozen keyword-only `*Args` and `*Detail` dataclass with
`tool_name: ClassVar[str]`. Unset optional arguments are `None`. Every detail
record's outcome includes `'error'` and `'raw'`.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, ClassVar, Literal, Mapping

from .core import OpaquePayload, Part, TaskUsage, ToolCall, ToolResult


# ---------------------------------------------------------------------------
# Shared supporting records
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ArtifactMetadata:
    """Antigravity artifact metadata on write_file / edit_file."""

    summary: str | None = None
    user_facing: bool | None = None
    request_feedback: bool | None = None


@dataclass(frozen=True, kw_only=True)
class TextEdit:
    """One replacement inside edit_file."""

    old_string: str
    new_string: str
    context_hint: str | None = None
    at_eof: bool | None = None


@dataclass(frozen=True, kw_only=True)
class DiffHunk:
    """Whole-line unified diff hunk on EditFileDetail."""

    old_start: int
    old_lines: int
    new_start: int
    new_lines: int
    lines: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class PatchHunk:
    """One hunk inside a PatchUpdate operation."""

    lines: tuple[str, ...] = ()
    context_hint: str | None = None
    at_eof: bool | None = None


@dataclass(frozen=True, kw_only=True)
class PatchAdd:
    """Add-file operation inside patch_files."""

    op: ClassVar[Literal['add']] = 'add'
    path: str
    content: str


@dataclass(frozen=True, kw_only=True)
class PatchDelete:
    """Delete-file operation inside patch_files."""

    op: ClassVar[Literal['delete']] = 'delete'
    path: str


@dataclass(frozen=True, kw_only=True)
class PatchUpdate:
    """Update (and optionally move) operation inside patch_files."""

    op: ClassVar[Literal['update']] = 'update'
    path: str
    move_to: str | None = None
    hunks: tuple[PatchHunk, ...] = ()


PatchOperation = PatchAdd | PatchDelete | PatchUpdate


@dataclass(frozen=True, kw_only=True)
class WebSource:
    """One cited result inside WebSearchDetail."""

    url: str
    title: str | None = None


@dataclass(frozen=True, kw_only=True)
class QuestionOption:
    """One selectable option inside an ask_question item."""

    label: str
    description: str | None = None
    preview: str | None = None


@dataclass(frozen=True, kw_only=True)
class QuestionItem:
    """One blocking question inside ask_question."""

    question: str
    options: tuple[QuestionOption, ...] = ()
    id: str | None = None
    header: str | None = None
    multi_select: bool | None = None
    kind: str | None = None
    description: str | None = None
    is_secret: bool | None = None


@dataclass(frozen=True, kw_only=True)
class QuestionAnswer:
    """One answered question inside AskQuestionDetail."""

    question_index: int | None = None
    question_id: str | None = None
    selected: tuple[str, ...] = ()
    free_text: str | None = None
    note: str | None = None
    skipped: bool | None = None
    selected_preview: str | None = None


@dataclass(frozen=True, kw_only=True)
class AsyncQuestionItem:
    """One non-blocking question inside ask_question_async."""

    title: str
    options: tuple[str, ...] | None = None


@dataclass(frozen=True, kw_only=True)
class ChecklistItem:
    """One checklist step inside update_checklist."""

    title: str
    status: Literal['pending', 'in_progress', 'completed', 'skipped', 'failed']
    active_form: str | None = None


@dataclass(frozen=True, kw_only=True)
class TaskRecord:
    """One task inside TaskBoardDetail."""

    id: str
    subject: str | None = None
    status: str | None = None
    description: str | None = None
    blocks: tuple[str, ...] | None = None
    blocked_by: tuple[str, ...] | None = None
    owner: str | None = None


@dataclass(frozen=True, kw_only=True)
class GoalRecord:
    """Goal state returned by set_goal, get_goal and update_goal."""

    objective: str | None = None
    status: str | None = None
    token_budget: int | None = None
    tokens_used: int | None = None
    time_used_seconds: int | float | None = None
    created_at: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class SpawnedAgent:
    """One spawned agent entry inside SpawnAgentDetail."""

    agent_id: str | None = None
    name: str | None = None
    nickname: str | None = None
    output_file_path: str | None = None
    workspace_paths: tuple[str, ...] | None = None
    workspace_branch: str | None = None
    session_url: str | None = None


@dataclass(frozen=True, kw_only=True)
class AgentRecipient:
    """Resolved recipient inside SendAgentMessageDetail."""

    name: str | None = None
    id: str | None = None
    ref: str | None = None


@dataclass(frozen=True, kw_only=True)
class AgentRecord:
    """One agent row inside ListAgentsDetail."""

    id: str | None = None
    name: str | None = None
    ref: str | None = None
    type: str | None = None
    group: str | None = None
    state: str | None = None
    state_detail: str | None = None
    last_activity_at: str | None = None
    transcript_path: str | None = None


@dataclass(frozen=True, kw_only=True)
class AgentListNote:
    """One section note inside ListAgentsDetail."""

    kind: str
    text: str


@dataclass(frozen=True, kw_only=True)
class AgentWaitStatus:
    """One agent status inside WaitAgentDetail."""

    agent_id: str
    state: str
    state_detail: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpResourceInfo:
    """One resource descriptor inside McpListResourcesDetail."""

    uri: str
    server: str | None = None
    name: str | None = None
    description: str | None = None
    mime_type: str | None = None
    title: str | None = None
    size: int | None = None


@dataclass(frozen=True, kw_only=True)
class McpResourceTemplate:
    """One resource template inside McpListResourceTemplatesDetail."""

    uri_template: str
    server: str | None = None
    name: str | None = None
    title: str | None = None
    description: str | None = None
    mime_type: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpResourceDirEntry:
    """One directory entry inside McpReadResourceDirDetail."""

    uri: str
    name: str | None = None
    mime_type: str | None = None


@dataclass(frozen=True, kw_only=True)
class ScheduleInfo:
    """One scheduled job inside ListSchedulesDetail."""

    schedule_id: str | None = None
    cron: str | None = None
    human_schedule: str | None = None
    prompt: str | None = None
    recurring: bool | None = None
    next_fire_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class MemoryMatch:
    """One search hit inside MemorySearchDetail."""

    path: str | None = None
    store: str | None = None
    text: str | None = None
    line_number: int | None = None
    matched_queries: tuple[str, ...] | None = None
    doc_type: str | None = None
    description: str | None = None
    score: float | None = None


@dataclass(frozen=True, kw_only=True)
class MemoryListEntry:
    """One document entry inside MemoryListDetail."""

    path: str | None = None
    kind: str | None = None
    size_bytes: int | None = None
    updated_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class ToolSearchMatch:
    """One matched tool inside ToolSearchDetail."""

    name: str
    definition: Mapping[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class ScriptAction:
    """One nested normalized tool call (and its result) recorded inside a run_script span."""

    call: ToolCall
    result: ToolResult | None = None
    ref: str | None = None
    at: str | None = None


# ---------------------------------------------------------------------------
# Files and shell
# ---------------------------------------------------------------------------


ShellState = Literal['completed', 'running', 'killed', 'timed_out', 'error', 'raw']


@dataclass(frozen=True, kw_only=True)
class ShellArgs:
    tool_name: ClassVar[Literal['shell']] = 'shell'
    command: str
    description: str | None = None
    cwd: str | None = None
    shell: str | None = None
    login: bool | None = None
    tty: bool | None = None
    timeout_ms: int | None = None
    wait_ms_before_async: int | None = None
    notification_timeout_s: int | float | None = None
    background: bool | None = None
    daemon: bool | None = None
    environment_id: str | None = None
    max_output_tokens: int | None = None
    sandbox_mode: str | None = None
    justification: str | None = None
    prefix_rule: tuple[str, ...] | None = None
    additional_permissions: Mapping[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class ShellDetail:
    tool_name: ClassVar[Literal['shell']] = 'shell'
    state: ShellState
    exit_code: int | None = None
    signal: str | None = None
    task_id: str | None = None
    output_file_path: str | None = None
    truncated: bool | None = None
    original_size_bytes: int | None = None
    original_token_count: int | None = None
    wall_time_ms: int | float | None = None
    chunk_id: str | None = None
    cwd_reset_to: str | None = None


TaskControlOutcome = Literal['ok', 'not_running', 'terminated', 'failed', 'error', 'raw']


@dataclass(frozen=True, kw_only=True)
class TaskControlArgs:
    tool_name: ClassVar[Literal['task_control']] = 'task_control'
    action: Literal['poll', 'send_input', 'kill', 'list']
    task_id: str | None = None
    input: str | None = None
    wait_ms: int | None = None
    max_output_tokens: int | None = None
    script: bool | None = None


@dataclass(frozen=True, kw_only=True)
class TaskControlDetail:
    tool_name: ClassVar[Literal['task_control']] = 'task_control'
    outcome: TaskControlOutcome
    state: str | None = None
    exit_code: int | None = None
    tasks: tuple[Mapping[str, Any], ...] | None = None


@dataclass(frozen=True, kw_only=True)
class ReadFileArgs:
    tool_name: ClassVar[Literal['read_file']] = 'read_file'
    path: str
    start_line: int | None = None
    end_line: int | None = None
    byte_offset: int | None = None
    pages: str | None = None
    allow_large: bool | None = None
    image_detail: str | None = None
    environment_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class ReadFileDetail:
    tool_name: ClassVar[Literal['read_file']] = 'read_file'
    outcome: Literal['ok', 'unchanged', 'error', 'raw'] = 'ok'
    start_line: int | None = None
    end_line: int | None = None
    total_lines: int | None = None
    empty: bool | None = None
    truncated: bool | None = None
    byte_offset: int | None = None
    byte_end: int | None = None
    total_bytes: int | None = None
    first_line: int | None = None
    starts_mid_line: bool | None = None


@dataclass(frozen=True, kw_only=True)
class WriteFileArgs:
    tool_name: ClassVar[Literal['write_file']] = 'write_file'
    path: str
    content: str
    overwrite: bool | None = None
    append: bool | None = None
    artifact_metadata: ArtifactMetadata | None = None
    environment_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class WriteFileDetail:
    tool_name: ClassVar[Literal['write_file']] = 'write_file'
    outcome: Literal['created', 'updated', 'appended', 'staged', 'error', 'raw']
    staged_wording: str | None = None
    user_modified: bool | None = None
    wall_time_ms: int | float | None = None
    request_feedback: bool | None = None


@dataclass(frozen=True, kw_only=True)
class EditFileArgs:
    tool_name: ClassVar[Literal['edit_file']] = 'edit_file'
    path: str
    edits: tuple[TextEdit, ...]
    replace_all: bool | None = None
    artifact_metadata: ArtifactMetadata | None = None
    environment_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class EditFileDetail:
    tool_name: ClassVar[Literal['edit_file']] = 'edit_file'
    outcome: Literal['updated', 'staged', 'error', 'raw']
    diff_hunks: tuple[DiffHunk, ...] | None = None
    additions: int | None = None
    deletions: int | None = None
    replacement_count: int | None = None
    user_modified: bool | None = None
    stale_recovered: bool | None = None
    content_not_in_context: bool | None = None
    staged_wording: str | None = None
    wall_time_ms: int | float | None = None
    request_feedback: bool | None = None


@dataclass(frozen=True, kw_only=True)
class PatchFilesArgs:
    tool_name: ClassVar[Literal['patch_files']] = 'patch_files'
    operations: tuple[PatchOperation, ...] = ()
    environment_id: str | None = None
    raw_patch: str | None = None


@dataclass(frozen=True, kw_only=True)
class PatchFilesDetail:
    tool_name: ClassVar[Literal['patch_files']] = 'patch_files'
    outcome: Literal['applied', 'error', 'raw']
    wall_time_ms: int | float | None = None


@dataclass(frozen=True, kw_only=True)
class EditNotebookArgs:
    tool_name: ClassVar[Literal['edit_notebook']] = 'edit_notebook'
    path: str
    new_source: str
    cell_id: str | None = None
    cell_type: Literal['code', 'markdown'] | None = None
    edit_mode: Literal['replace', 'insert', 'delete'] | None = None


@dataclass(frozen=True, kw_only=True)
class EditNotebookDetail:
    tool_name: ClassVar[Literal['edit_notebook']] = 'edit_notebook'
    outcome: Literal['ok', 'error', 'raw']
    old_source: str | None = None
    language: str | None = None
    cell_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class EnterWorktreeArgs:
    tool_name: ClassVar[Literal['enter_worktree']] = 'enter_worktree'
    name: str | None = None
    path: str | None = None


@dataclass(frozen=True, kw_only=True)
class EnterWorktreeDetail:
    tool_name: ClassVar[Literal['enter_worktree']] = 'enter_worktree'
    outcome: Literal['entered', 'error', 'raw']
    created: bool | None = None
    worktree_path: str | None = None
    branch: str | None = None


@dataclass(frozen=True, kw_only=True)
class ExitWorktreeArgs:
    tool_name: ClassVar[Literal['exit_worktree']] = 'exit_worktree'
    action: Literal['keep', 'remove'] | None = None
    discard_changes: bool | None = None


@dataclass(frozen=True, kw_only=True)
class ExitWorktreeDetail:
    tool_name: ClassVar[Literal['exit_worktree']] = 'exit_worktree'
    outcome: Literal['exited', 'refused', 'error', 'raw']
    original_dir: str | None = None
    worktree_path: str | None = None
    branch: str | None = None
    discarded_files: int | None = None
    discarded_commits: int | None = None


# ---------------------------------------------------------------------------
# Web
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class WebSearchArgs:
    tool_name: ClassVar[Literal['web_search']] = 'web_search'
    query: str
    queries: tuple[str, ...] | None = None
    allowed_domains: tuple[str, ...] | None = None
    blocked_domains: tuple[str, ...] | None = None
    mode: Literal['standard', 'extended'] | None = None
    recency: int | None = None
    response_length: Literal['short', 'medium', 'long'] | None = None
    hosted_opaque: OpaquePayload | None = None


@dataclass(frozen=True, kw_only=True)
class WebSearchDetail:
    tool_name: ClassVar[Literal['web_search']] = 'web_search'
    outcome: Literal['ok', 'missing', 'error', 'raw']
    sources: tuple[WebSource, ...] | None = None
    duration_ms: int | float | None = None
    search_count: int | None = None
    plain_page_text: bool | None = None
    has_redirect_urls: bool | None = None


@dataclass(frozen=True, kw_only=True)
class WebFetchArgs:
    tool_name: ClassVar[Literal['web_fetch']] = 'web_fetch'
    url: str
    prompt: str | None = None
    find_pattern: str | None = None
    offset: int | None = None
    hosted_opaque: OpaquePayload | None = None


@dataclass(frozen=True, kw_only=True)
class WebFetchDetail:
    tool_name: ClassVar[Literal['web_fetch']] = 'web_fetch'
    outcome: Literal['ok', 'redirect', 'http_error', 'missing', 'error', 'raw']
    status_code: int | None = None
    status_text: str | None = None
    resolved_url: str | None = None
    title: str | None = None
    content_mode: Literal['summary', 'raw', 'saved_file'] | None = None
    bytes_size: int | None = None
    duration_ms: int | float | None = None
    saved_path: str | None = None


# ---------------------------------------------------------------------------
# The user
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class AskQuestionArgs:
    tool_name: ClassVar[Literal['ask_question']] = 'ask_question'
    questions: tuple[QuestionItem, ...]


@dataclass(frozen=True, kw_only=True)
class AskQuestionDetail:
    tool_name: ClassVar[Literal['ask_question']] = 'ask_question'
    outcome: Literal['answered', 'timeout', 'follow_up', 'error', 'raw']
    answers: tuple[QuestionAnswer, ...] = ()
    free_response: str | None = None
    afk_timeout_ms: int | None = None


@dataclass(frozen=True, kw_only=True)
class AskQuestionAsyncArgs:
    tool_name: ClassVar[Literal['ask_question_async']] = 'ask_question_async'
    questions: tuple[AsyncQuestionItem, ...]


@dataclass(frozen=True, kw_only=True)
class AskQuestionAsyncDetail:
    tool_name: ClassVar[Literal['ask_question_async']] = 'ask_question_async'
    outcome: Literal['accepted', 'error', 'raw']


@dataclass(frozen=True, kw_only=True)
class MessageUserArgs:
    tool_name: ClassVar[Literal['message_user']] = 'message_user'
    message: str


@dataclass(frozen=True, kw_only=True)
class MessageUserDetail:
    tool_name: ClassVar[Literal['message_user']] = 'message_user'
    outcome: Literal['delivered', 'error', 'raw']
    sent_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class NotifyUserArgs:
    tool_name: ClassVar[Literal['notify_user']] = 'notify_user'
    message: str
    proactive: bool | None = None


@dataclass(frozen=True, kw_only=True)
class NotifyUserDetail:
    tool_name: ClassVar[Literal['notify_user']] = 'notify_user'
    outcome: Literal['sent', 'not_sent', 'error', 'raw']
    local_sent: bool | None = None
    push_sent: bool | None = None
    not_sent_reason: str | None = None
    sent_at: str | None = None


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class UpdateChecklistArgs:
    tool_name: ClassVar[Literal['update_checklist']] = 'update_checklist'
    items: tuple[ChecklistItem, ...]
    explanation: str | None = None


@dataclass(frozen=True, kw_only=True)
class UpdateChecklistDetail:
    tool_name: ClassVar[Literal['update_checklist']] = 'update_checklist'
    outcome: Literal['ok', 'error', 'raw']


@dataclass(frozen=True, kw_only=True)
class TaskBoardArgs:
    tool_name: ClassVar[Literal['task_board']] = 'task_board'
    action: Literal['create', 'update', 'get', 'list']
    task_id: str | None = None
    subject: str | None = None
    description: str | None = None
    active_form: str | None = None
    status: Literal['pending', 'in_progress', 'completed', 'deleted'] | None = None
    add_blocks: tuple[str, ...] | None = None
    add_blocked_by: tuple[str, ...] | None = None
    owner: str | None = None
    metadata: Mapping[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class TaskBoardDetail:
    tool_name: ClassVar[Literal['task_board']] = 'task_board'
    outcome: Literal['ok', 'not_found', 'refused', 'error', 'raw']
    task_id: str | None = None
    task: TaskRecord | None = None
    tasks: tuple[TaskRecord, ...] | None = None
    updated_fields: tuple[str, ...] | None = None
    status_change: Mapping[str, Any] | None = None
    app_keeps_statuses: bool | None = None


@dataclass(frozen=True, kw_only=True)
class PlanModeArgs:
    tool_name: ClassVar[Literal['plan_mode']] = 'plan_mode'
    action: Literal['enter', 'exit']
    plan: str | None = None
    file_path: str | None = None
    reason: str | None = None
    allowed_prompts: tuple[Mapping[str, str], ...] | None = None


@dataclass(frozen=True, kw_only=True)
class PlanModeDetail:
    tool_name: ClassVar[Literal['plan_mode']] = 'plan_mode'
    outcome: Literal['entered', 'approved', 'edited', 'submitted', 'exited', 'rejected', 'error', 'raw']
    plan_was_edited: bool | None = None
    is_agent: bool | None = None
    awaiting_leader_approval: bool | None = None
    request_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class SetGoalArgs:
    tool_name: ClassVar[Literal['set_goal']] = 'set_goal'
    objective: str
    token_budget: int | None = None
    ask_user: bool | None = None


@dataclass(frozen=True, kw_only=True)
class SetGoalDetail:
    tool_name: ClassVar[Literal['set_goal']] = 'set_goal'
    outcome: Literal['set', 'proposed', 'refused', 'error', 'raw']
    goal: GoalRecord | None = None
    remaining_tokens: int | None = None


@dataclass(frozen=True, kw_only=True)
class GetGoalArgs:
    tool_name: ClassVar[Literal['get_goal']] = 'get_goal'


@dataclass(frozen=True, kw_only=True)
class GetGoalDetail:
    tool_name: ClassVar[Literal['get_goal']] = 'get_goal'
    outcome: Literal['ok', 'error', 'raw']
    goal: GoalRecord | None = None
    last_reason: str | None = None
    remaining_tokens: int | None = None


@dataclass(frozen=True, kw_only=True)
class UpdateGoalArgs:
    tool_name: ClassVar[Literal['update_goal']] = 'update_goal'
    status: Literal['paused', 'blocked', 'complete']
    reason: str | None = None


@dataclass(frozen=True, kw_only=True)
class UpdateGoalDetail:
    tool_name: ClassVar[Literal['update_goal']] = 'update_goal'
    outcome: Literal['ok', 'no_goal', 'error', 'raw']
    goal: GoalRecord | None = None
    remaining_tokens: int | None = None
    completion_report: Any = None


# ---------------------------------------------------------------------------
# Subagents and messaging
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class SpawnAgentArgs:
    tool_name: ClassVar[Literal['spawn_agent']] = 'spawn_agent'
    prompt: str | None = None
    prompt_opaque: OpaquePayload | None = None
    prompt_parts: tuple[Part, ...] | None = None
    label: str | None = None
    name: str | None = None
    agent_type: str | None = None
    model: str | None = None
    effort: str | None = None
    service_tier: str | None = None
    fork_context: bool | None = None
    isolation: Literal['none', 'worktree', 'shared', 'remote'] | None = None
    background: bool | None = None
    count: int | None = None
    environment_ids: tuple[str, ...] | None = None


@dataclass(frozen=True, kw_only=True)
class SpawnAgentDetail:
    tool_name: ClassVar[Literal['spawn_agent']] = 'spawn_agent'
    outcome: Literal['completed', 'launched', 'waiting_permission', 'error', 'raw']
    agents: tuple[SpawnedAgent, ...] = ()
    usage: TaskUsage | None = None


@dataclass(frozen=True, kw_only=True)
class SendAgentMessageArgs:
    tool_name: ClassVar[Literal['send_agent_message']] = 'send_agent_message'
    to: str | None = None
    broadcast: Literal['children'] | None = None
    message: str | None = None
    message_opaque: OpaquePayload | None = None
    message_parts: tuple[Part, ...] | None = None
    message_object: Mapping[str, Any] | None = None
    summary: str | None = None
    notify_when_idle: bool | None = None
    wake: bool | None = None
    interrupt: bool | None = None


@dataclass(frozen=True, kw_only=True)
class SendAgentMessageDetail:
    tool_name: ClassVar[Literal['send_agent_message']] = 'send_agent_message'
    outcome: Literal['sent', 'resumed', 'queued', 'replied', 'partial', 'failed', 'error', 'raw']
    recipient: AgentRecipient | None = None
    resumed_agent_id: str | None = None
    revived_agent_id: str | None = None
    submission_id: str | None = None
    delivered_to: tuple[str, ...] | None = None
    failed_to: tuple[str, ...] | None = None


@dataclass(frozen=True, kw_only=True)
class ListAgentsArgs:
    tool_name: ClassVar[Literal['list_agents']] = 'list_agents'
    scope: Literal['children', 'peers'] | None = None
    query: str | None = None
    channel: str | None = None
    cursor: str | None = None
    path_prefix: str | None = None


@dataclass(frozen=True, kw_only=True)
class ListAgentsDetail:
    tool_name: ClassVar[Literal['list_agents']] = 'list_agents'
    outcome: Literal['ok', 'error', 'raw']
    agents: tuple[AgentRecord, ...] = ()
    notes: tuple[AgentListNote, ...] | None = None


@dataclass(frozen=True, kw_only=True)
class StopAgentArgs:
    tool_name: ClassVar[Literal['stop_agent']] = 'stop_agent'
    targets: tuple[str, ...] = ()
    all: bool | None = None
    mode: Literal['stop', 'interrupt', 'close'] | None = None


@dataclass(frozen=True, kw_only=True)
class StopAgentDetail:
    tool_name: ClassVar[Literal['stop_agent']] = 'stop_agent'
    outcome: Literal['stopped', 'unconfirmed', 'none_active', 'partial', 'error', 'raw']
    previous_status: str | None = None
    description: str | None = None
    stopped_count: int | None = None
    stopped_names: tuple[str, ...] | None = None


@dataclass(frozen=True, kw_only=True)
class WaitAgentArgs:
    tool_name: ClassVar[Literal['wait_agent']] = 'wait_agent'
    targets: tuple[str, ...] | None = None
    timeout_ms: int | None = None


@dataclass(frozen=True, kw_only=True)
class WaitAgentDetail:
    tool_name: ClassVar[Literal['wait_agent']] = 'wait_agent'
    outcome: Literal['finished', 'activity', 'interrupted', 'timed_out', 'error', 'raw']
    statuses: tuple[AgentWaitStatus, ...] | None = None
    timeout_clamped_to_ms: int | None = None


@dataclass(frozen=True, kw_only=True)
class DefineAgentTypeArgs:
    tool_name: ClassVar[Literal['define_agent_type']] = 'define_agent_type'
    name: str | None = None
    description: str | None = None
    system_prompt: str | None = None
    enable_write_tools: bool | None = None
    enable_subagent_tools: bool | None = None
    enable_mcp_tools: bool | None = None


@dataclass(frozen=True, kw_only=True)
class DefineAgentTypeDetail:
    tool_name: ClassVar[Literal['define_agent_type']] = 'define_agent_type'
    outcome: Literal['defined', 'error', 'raw']
    compiled_config: OpaquePayload | None = None


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class McpCallArgs:
    tool_name: ClassVar[Literal['mcp_call']] = 'mcp_call'
    server: str | None = None
    tool: str | None = None
    arguments: Mapping[str, Any] | None = None
    raw_arguments: str | None = None
    arguments_opaque: OpaquePayload | None = None
    indirect: bool | None = None
    environment_id: str | None = None
    connector_id: str | None = None
    connector_name: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpCallDetail:
    tool_name: ClassVar[Literal['mcp_call']] = 'mcp_call'
    outcome: Literal['ok', 'tool_error', 'backgrounded', 'error', 'raw']
    duration_ms: int | float | None = None
    structured_content: Any = None
    meta: Mapping[str, Any] | None = None
    app_view: OpaquePayload | None = None
    truncated: bool | None = None
    saved_path: str | None = None
    original_size: int | None = None
    idle: bool | None = None
    task_id: str | None = None
    server_task_id: str | None = None
    server_note: str | None = None
    log_path: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpListResourcesArgs:
    tool_name: ClassVar[Literal['mcp_list_resources']] = 'mcp_list_resources'
    server: str | None = None
    cursor: str | None = None
    environment_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpListResourcesDetail:
    tool_name: ClassVar[Literal['mcp_list_resources']] = 'mcp_list_resources'
    outcome: Literal['ok', 'error', 'raw']
    resources: tuple[McpResourceInfo, ...] = ()
    next_cursor: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpReadResourceArgs:
    tool_name: ClassVar[Literal['mcp_read_resource']] = 'mcp_read_resource'
    server: str | None = None
    uri: str | None = None
    environment_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpReadResourceDetail:
    tool_name: ClassVar[Literal['mcp_read_resource']] = 'mcp_read_resource'
    outcome: Literal['ok', 'error', 'raw']
    meta: Mapping[str, Any] | None = None
    truncated: bool | None = None
    saved_path: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpListResourceTemplatesArgs:
    tool_name: ClassVar[Literal['mcp_list_resource_templates']] = 'mcp_list_resource_templates'
    server: str | None = None
    cursor: str | None = None
    environment_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpListResourceTemplatesDetail:
    tool_name: ClassVar[Literal['mcp_list_resource_templates']] = 'mcp_list_resource_templates'
    outcome: Literal['ok', 'error', 'raw']
    templates: tuple[McpResourceTemplate, ...] = ()
    next_cursor: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpReadResourceDirArgs:
    tool_name: ClassVar[Literal['mcp_read_resource_dir']] = 'mcp_read_resource_dir'
    server: str | None = None
    uri: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpReadResourceDirDetail:
    tool_name: ClassVar[Literal['mcp_read_resource_dir']] = 'mcp_read_resource_dir'
    outcome: Literal['ok', 'error', 'raw']
    resources: tuple[McpResourceDirEntry, ...] = ()
    left_out: int | None = None


@dataclass(frozen=True, kw_only=True)
class McpAuthenticateArgs:
    tool_name: ClassVar[Literal['mcp_authenticate']] = 'mcp_authenticate'
    server: str | None = None
    action: Literal['start', 'complete'] | None = None
    callback_url: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpAuthenticateDetail:
    tool_name: ClassVar[Literal['mcp_authenticate']] = 'mcp_authenticate'
    outcome: Literal['ok', 'error', 'raw']


@dataclass(frozen=True, kw_only=True)
class McpEnableArgs:
    tool_name: ClassVar[Literal['mcp_enable']] = 'mcp_enable'
    family: str | None = None
    task: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpEnableDetail:
    tool_name: ClassVar[Literal['mcp_enable']] = 'mcp_enable'
    outcome: Literal['ok', 'error', 'raw']


@dataclass(frozen=True, kw_only=True)
class McpTaskControlArgs:
    tool_name: ClassVar[Literal['mcp_task_control']] = 'mcp_task_control'
    action: str | None = None
    task_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class McpTaskControlDetail:
    tool_name: ClassVar[Literal['mcp_task_control']] = 'mcp_task_control'
    outcome: Literal['ok', 'error', 'raw']


@dataclass(frozen=True, kw_only=True)
class McpWaitForServersArgs:
    tool_name: ClassVar[Literal['mcp_wait_for_servers']] = 'mcp_wait_for_servers'
    servers: tuple[str, ...] | None = None


@dataclass(frozen=True, kw_only=True)
class McpWaitForServersDetail:
    tool_name: ClassVar[Literal['mcp_wait_for_servers']] = 'mcp_wait_for_servers'
    outcome: Literal['ok', 'error', 'raw']
    servers: Mapping[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class McpRefreshToolsArgs:
    tool_name: ClassVar[Literal['mcp_refresh_tools']] = 'mcp_refresh_tools'


@dataclass(frozen=True, kw_only=True)
class McpRefreshToolsDetail:
    tool_name: ClassVar[Literal['mcp_refresh_tools']] = 'mcp_refresh_tools'
    outcome: Literal['ok', 'error', 'raw']


@dataclass(frozen=True, kw_only=True)
class McpRegistryArgs:
    tool_name: ClassVar[Literal['mcp_registry']] = 'mcp_registry'
    action: Literal['search', 'list', 'suggest'] | None = None
    arguments: Mapping[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class McpRegistryDetail:
    tool_name: ClassVar[Literal['mcp_registry']] = 'mcp_registry'
    outcome: Literal['ok', 'error', 'raw']
    results: Any = None


# ---------------------------------------------------------------------------
# Scheduling, time and waiting
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class SchedulePromptArgs:
    tool_name: ClassVar[Literal['schedule_prompt']] = 'schedule_prompt'
    prompt: str
    delay_seconds: int | None = None
    cron: str | None = None
    recurring: bool | None = None
    max_iterations: int | None = None
    end_early_on: str | None = None
    outlive_task: bool | None = None
    exact_timing: bool | None = None
    reason: str | None = None
    quiet: bool | None = None
    replaces: str | None = None


@dataclass(frozen=True, kw_only=True)
class SchedulePromptDetail:
    tool_name: ClassVar[Literal['schedule_prompt']] = 'schedule_prompt'
    outcome: Literal['scheduled', 'fired', 'completed', 'cancelled', 'cancelled_early', 'error', 'raw']
    schedule_id: str | None = None
    next_fire_at: str | None = None
    human_schedule: str | None = None
    expires_after_ms: int | None = None
    clamped_delay_seconds: int | None = None
    iterations: int | None = None
    cancelled_by: str | None = None
    log_path: str | None = None


@dataclass(frozen=True, kw_only=True)
class CancelScheduleArgs:
    tool_name: ClassVar[Literal['cancel_schedule']] = 'cancel_schedule'
    schedule_id: str | None = None
    all_pending: bool | None = None


@dataclass(frozen=True, kw_only=True)
class CancelScheduleDetail:
    tool_name: ClassVar[Literal['cancel_schedule']] = 'cancel_schedule'
    outcome: Literal['cancelled', 'none_pending', 'not_found', 'not_running', 'error', 'raw']
    cancelled_count: int | None = None


@dataclass(frozen=True, kw_only=True)
class ListSchedulesArgs:
    tool_name: ClassVar[Literal['list_schedules']] = 'list_schedules'


@dataclass(frozen=True, kw_only=True)
class ListSchedulesDetail:
    tool_name: ClassVar[Literal['list_schedules']] = 'list_schedules'
    outcome: Literal['ok', 'error', 'raw']
    schedules: tuple[ScheduleInfo, ...] = ()


@dataclass(frozen=True, kw_only=True)
class PauseArgs:
    tool_name: ClassVar[Literal['pause']] = 'pause'
    duration_ms: int


@dataclass(frozen=True, kw_only=True)
class PauseDetail:
    tool_name: ClassVar[Literal['pause']] = 'pause'
    outcome: Literal['completed', 'interrupted', 'error', 'raw']
    duration_ms: int | float | None = None


@dataclass(frozen=True, kw_only=True)
class CurrentTimeArgs:
    tool_name: ClassVar[Literal['current_time']] = 'current_time'


@dataclass(frozen=True, kw_only=True)
class CurrentTimeDetail:
    tool_name: ClassVar[Literal['current_time']] = 'current_time'
    outcome: Literal['ok', 'error', 'raw']
    time: str | None = None


@dataclass(frozen=True, kw_only=True)
class MonitorArgs:
    tool_name: ClassVar[Literal['monitor']] = 'monitor'
    description: str | None = None
    timeout_ms: int | None = None
    command: str | None = None
    websocket_url: str | None = None
    websocket_protocols: tuple[str, ...] | None = None


@dataclass(frozen=True, kw_only=True)
class MonitorDetail:
    tool_name: ClassVar[Literal['monitor']] = 'monitor'
    outcome: Literal['started', 'error', 'raw']
    task_id: str | None = None
    timeout_ms: int | None = None


@dataclass(frozen=True, kw_only=True)
class CloudScheduleArgs:
    tool_name: ClassVar[Literal['cloud_schedule']] = 'cloud_schedule'
    action: str | None = None
    trigger_id: str | None = None
    session_id: str | None = None
    cursor: str | None = None
    body: Any = None


@dataclass(frozen=True, kw_only=True)
class CloudScheduleDetail:
    tool_name: ClassVar[Literal['cloud_schedule']] = 'cloud_schedule'
    outcome: Literal['ok', 'error', 'raw']
    status: str | int | None = None


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class MemoryReadArgs:
    tool_name: ClassVar[Literal['memory_read']] = 'memory_read'
    path: str | None = None
    store: str | None = None
    start_line: int | None = None
    max_lines: int | None = None


@dataclass(frozen=True, kw_only=True)
class MemoryReadDetail:
    tool_name: ClassVar[Literal['memory_read']] = 'memory_read'
    outcome: Literal['ok', 'not_found', 'refused', 'error', 'raw']
    version: str | None = None
    updated_at: str | None = None
    store_kind: str | None = None
    start_line: int | None = None
    truncated: bool | None = None
    size_bytes: int | None = None
    line_count: int | None = None
    doc_type: str | None = None
    description: str | None = None
    pinned: bool | None = None


@dataclass(frozen=True, kw_only=True)
class MemoryWriteArgs:
    tool_name: ClassVar[Literal['memory_write']] = 'memory_write'
    path: str | None = None
    store: str | None = None
    mode: Literal['create', 'overwrite', 'patch'] | None = None
    content: str | None = None
    old_text: str | None = None
    new_text: str | None = None
    expected_version: str | None = None
    description: str | None = None
    doc_type: str | None = None


@dataclass(frozen=True, kw_only=True)
class MemoryWriteDetail:
    tool_name: ClassVar[Literal['memory_write']] = 'memory_write'
    outcome: Literal['created', 'updated', 'conflict', 'missing', 'refused', 'error', 'raw']
    version: str | None = None
    size_bytes: int | None = None
    current_version: str | None = None
    current_content: str | None = None
    line_count: int | None = None
    added_lines: int | None = None
    removed_lines: int | None = None


@dataclass(frozen=True, kw_only=True)
class MemoryDeleteArgs:
    tool_name: ClassVar[Literal['memory_delete']] = 'memory_delete'
    path: str | None = None
    store: str | None = None
    reason: str | None = None
    expected_version: str | None = None


@dataclass(frozen=True, kw_only=True)
class MemoryDeleteDetail:
    tool_name: ClassVar[Literal['memory_delete']] = 'memory_delete'
    outcome: Literal['deleted', 'error', 'raw']


@dataclass(frozen=True, kw_only=True)
class MemorySearchArgs:
    tool_name: ClassVar[Literal['memory_search']] = 'memory_search'
    queries: tuple[str, ...] | None = None
    store: str | None = None
    path: str | None = None
    doc_type: str | None = None
    limit: int | None = None
    match_mode: str | None = None
    context_lines: int | None = None
    case_sensitive: bool | None = None
    normalized: bool | None = None
    cursor: str | None = None


@dataclass(frozen=True, kw_only=True)
class MemorySearchDetail:
    tool_name: ClassVar[Literal['memory_search']] = 'memory_search'
    outcome: Literal['ok', 'error', 'raw']
    matches: tuple[MemoryMatch, ...] = ()
    next_cursor: str | None = None
    truncated: bool | None = None


@dataclass(frozen=True, kw_only=True)
class MemoryListArgs:
    tool_name: ClassVar[Literal['memory_list']] = 'memory_list'
    store: str | None = None
    path: str | None = None
    cursor: str | None = None
    limit: int | None = None


@dataclass(frozen=True, kw_only=True)
class MemoryListDetail:
    tool_name: ClassVar[Literal['memory_list']] = 'memory_list'
    outcome: Literal['ok', 'error', 'raw']
    entries: tuple[MemoryListEntry, ...] = ()
    stores: tuple[Any, ...] | None = None
    next_cursor: str | None = None
    truncated: bool | None = None


# ---------------------------------------------------------------------------
# Other tools
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class LoadSkillArgs:
    tool_name: ClassVar[Literal['load_skill']] = 'load_skill'
    name: str
    args: str | None = None


@dataclass(frozen=True, kw_only=True)
class LoadSkillDetail:
    tool_name: ClassVar[Literal['load_skill']] = 'load_skill'
    outcome: Literal['loaded', 'forked', 'refused', 'error', 'raw']
    skill_dir: str | None = None
    allowed_tools: tuple[str, ...] | None = None
    reinvoked: bool | None = None
    agent_id: str | None = None
    background: bool | None = None


@dataclass(frozen=True, kw_only=True)
class ToolSearchArgs:
    tool_name: ClassVar[Literal['tool_search']] = 'tool_search'
    query: str | None = None
    limit: int | None = None


@dataclass(frozen=True, kw_only=True)
class ToolSearchDetail:
    tool_name: ClassVar[Literal['tool_search']] = 'tool_search'
    outcome: Literal['ok', 'error', 'raw']
    tools: tuple[ToolSearchMatch, ...] = ()
    total_deferred: int | None = None
    pending_servers: tuple[str, ...] | None = None
    failed_servers: tuple[str, ...] | None = None


@dataclass(frozen=True, kw_only=True)
class GenerateImageArgs:
    tool_name: ClassVar[Literal['generate_image']] = 'generate_image'
    prompt: str | None = None
    reference_image_paths: tuple[str, ...] | None = None
    name: str | None = None
    aspect_ratio: str | None = None
    transparent_background: bool | None = None
    include_recent_images: int | None = None
    animated: bool | None = None
    hosted_opaque: OpaquePayload | None = None


@dataclass(frozen=True, kw_only=True)
class GenerateImageDetail:
    tool_name: ClassVar[Literal['generate_image']] = 'generate_image'
    outcome: Literal['ok', 'error', 'raw']
    saved_paths: tuple[str, ...] | None = None
    hint: str | None = None
    revised_prompt: str | None = None


@dataclass(frozen=True, kw_only=True)
class RunWorkflowArgs:
    tool_name: ClassVar[Literal['run_workflow']] = 'run_workflow'
    script: str | None = None
    script_path: str | None = None
    language: str | None = None
    name: str | None = None
    args: Any = None
    resume_run_id: str | None = None
    working_dir: str | None = None
    description: str | None = None
    wait_ms_before_async: int | None = None


@dataclass(frozen=True, kw_only=True)
class RunWorkflowDetail:
    tool_name: ClassVar[Literal['run_workflow']] = 'run_workflow'
    outcome: Literal['started', 'completed', 'error', 'raw']
    task_id: str | None = None
    run_id: str | None = None
    summary: str | None = None
    script_path: str | None = None
    transcript_dir: str | None = None
    session_url: str | None = None


@dataclass(frozen=True, kw_only=True)
class StructuredOutputArgs:
    tool_name: ClassVar[Literal['structured_output']] = 'structured_output'
    output: Any = None


@dataclass(frozen=True, kw_only=True)
class StructuredOutputDetail:
    tool_name: ClassVar[Literal['structured_output']] = 'structured_output'
    outcome: Literal['ok', 'error', 'raw']


@dataclass(frozen=True, kw_only=True)
class RunScriptArgs:
    tool_name: ClassVar[Literal['run_script']] = 'run_script'
    source: str
    yield_time_ms: int | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True, kw_only=True)
class RunScriptDetail:
    tool_name: ClassVar[Literal['run_script']] = 'run_script'
    outcome: Literal['completed', 'running', 'terminated', 'failed', 'error', 'raw']
    wall_time_ms: int | float | None = None
    cell_id: str | None = None
    actions: tuple[ScriptAction, ...] = ()


# ---------------------------------------------------------------------------
# Fallback: other_tool
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class OtherToolArgs:
    tool_name: ClassVar[Literal['other_tool']] = 'other_tool'
    name: str
    namespace: str | None = None
    arguments: Any = None
    native: OpaquePayload | None = None


@dataclass(frozen=True, kw_only=True)
class OtherToolDetail:
    tool_name: ClassVar[Literal['other_tool']] = 'other_tool'
    outcome: Literal['ok', 'error', 'raw']
    native: OpaquePayload | None = None


# ---------------------------------------------------------------------------
# Catalog registry and unions
# ---------------------------------------------------------------------------


ToolArgs = (
    ShellArgs
    | TaskControlArgs
    | ReadFileArgs
    | WriteFileArgs
    | EditFileArgs
    | PatchFilesArgs
    | EditNotebookArgs
    | EnterWorktreeArgs
    | ExitWorktreeArgs
    | WebSearchArgs
    | WebFetchArgs
    | AskQuestionArgs
    | AskQuestionAsyncArgs
    | MessageUserArgs
    | NotifyUserArgs
    | UpdateChecklistArgs
    | TaskBoardArgs
    | PlanModeArgs
    | SetGoalArgs
    | GetGoalArgs
    | UpdateGoalArgs
    | SpawnAgentArgs
    | SendAgentMessageArgs
    | ListAgentsArgs
    | StopAgentArgs
    | WaitAgentArgs
    | DefineAgentTypeArgs
    | McpCallArgs
    | McpListResourcesArgs
    | McpReadResourceArgs
    | McpListResourceTemplatesArgs
    | McpReadResourceDirArgs
    | McpAuthenticateArgs
    | McpEnableArgs
    | McpTaskControlArgs
    | McpWaitForServersArgs
    | McpRefreshToolsArgs
    | McpRegistryArgs
    | SchedulePromptArgs
    | CancelScheduleArgs
    | ListSchedulesArgs
    | PauseArgs
    | CurrentTimeArgs
    | MonitorArgs
    | CloudScheduleArgs
    | MemoryReadArgs
    | MemoryWriteArgs
    | MemoryDeleteArgs
    | MemorySearchArgs
    | MemoryListArgs
    | LoadSkillArgs
    | ToolSearchArgs
    | GenerateImageArgs
    | RunWorkflowArgs
    | StructuredOutputArgs
    | RunScriptArgs
    | OtherToolArgs
)

ToolDetail = (
    ShellDetail
    | TaskControlDetail
    | ReadFileDetail
    | WriteFileDetail
    | EditFileDetail
    | PatchFilesDetail
    | EditNotebookDetail
    | EnterWorktreeDetail
    | ExitWorktreeDetail
    | WebSearchDetail
    | WebFetchDetail
    | AskQuestionDetail
    | AskQuestionAsyncDetail
    | MessageUserDetail
    | NotifyUserDetail
    | UpdateChecklistDetail
    | TaskBoardDetail
    | PlanModeDetail
    | SetGoalDetail
    | GetGoalDetail
    | UpdateGoalDetail
    | SpawnAgentDetail
    | SendAgentMessageDetail
    | ListAgentsDetail
    | StopAgentDetail
    | WaitAgentDetail
    | DefineAgentTypeDetail
    | McpCallDetail
    | McpListResourcesDetail
    | McpReadResourceDetail
    | McpListResourceTemplatesDetail
    | McpReadResourceDirDetail
    | McpAuthenticateDetail
    | McpEnableDetail
    | McpTaskControlDetail
    | McpWaitForServersDetail
    | McpRefreshToolsDetail
    | McpRegistryDetail
    | SchedulePromptDetail
    | CancelScheduleDetail
    | ListSchedulesDetail
    | PauseDetail
    | CurrentTimeDetail
    | MonitorDetail
    | CloudScheduleDetail
    | MemoryReadDetail
    | MemoryWriteDetail
    | MemoryDeleteDetail
    | MemorySearchDetail
    | MemoryListDetail
    | LoadSkillDetail
    | ToolSearchDetail
    | GenerateImageDetail
    | RunWorkflowDetail
    | StructuredOutputDetail
    | RunScriptDetail
    | OtherToolDetail
)


@dataclass(frozen=True, kw_only=True)
class ToolSpec:
    """Catalog entry mapping a normalized tool name to its typed argument and detail classes."""

    name: str
    args_type: type
    detail_type: type


_RAW_SPECS: tuple[tuple[str, type, type], ...] = (
    ('shell', ShellArgs, ShellDetail),
    ('task_control', TaskControlArgs, TaskControlDetail),
    ('read_file', ReadFileArgs, ReadFileDetail),
    ('write_file', WriteFileArgs, WriteFileDetail),
    ('edit_file', EditFileArgs, EditFileDetail),
    ('patch_files', PatchFilesArgs, PatchFilesDetail),
    ('edit_notebook', EditNotebookArgs, EditNotebookDetail),
    ('enter_worktree', EnterWorktreeArgs, EnterWorktreeDetail),
    ('exit_worktree', ExitWorktreeArgs, ExitWorktreeDetail),
    ('web_search', WebSearchArgs, WebSearchDetail),
    ('web_fetch', WebFetchArgs, WebFetchDetail),
    ('ask_question', AskQuestionArgs, AskQuestionDetail),
    ('ask_question_async', AskQuestionAsyncArgs, AskQuestionAsyncDetail),
    ('message_user', MessageUserArgs, MessageUserDetail),
    ('notify_user', NotifyUserArgs, NotifyUserDetail),
    ('update_checklist', UpdateChecklistArgs, UpdateChecklistDetail),
    ('task_board', TaskBoardArgs, TaskBoardDetail),
    ('plan_mode', PlanModeArgs, PlanModeDetail),
    ('set_goal', SetGoalArgs, SetGoalDetail),
    ('get_goal', GetGoalArgs, GetGoalDetail),
    ('update_goal', UpdateGoalArgs, UpdateGoalDetail),
    ('spawn_agent', SpawnAgentArgs, SpawnAgentDetail),
    ('send_agent_message', SendAgentMessageArgs, SendAgentMessageDetail),
    ('list_agents', ListAgentsArgs, ListAgentsDetail),
    ('stop_agent', StopAgentArgs, StopAgentDetail),
    ('wait_agent', WaitAgentArgs, WaitAgentDetail),
    ('define_agent_type', DefineAgentTypeArgs, DefineAgentTypeDetail),
    ('mcp_call', McpCallArgs, McpCallDetail),
    ('mcp_list_resources', McpListResourcesArgs, McpListResourcesDetail),
    ('mcp_read_resource', McpReadResourceArgs, McpReadResourceDetail),
    ('mcp_list_resource_templates', McpListResourceTemplatesArgs, McpListResourceTemplatesDetail),
    ('mcp_read_resource_dir', McpReadResourceDirArgs, McpReadResourceDirDetail),
    ('mcp_authenticate', McpAuthenticateArgs, McpAuthenticateDetail),
    ('mcp_enable', McpEnableArgs, McpEnableDetail),
    ('mcp_task_control', McpTaskControlArgs, McpTaskControlDetail),
    ('mcp_wait_for_servers', McpWaitForServersArgs, McpWaitForServersDetail),
    ('mcp_refresh_tools', McpRefreshToolsArgs, McpRefreshToolsDetail),
    ('mcp_registry', McpRegistryArgs, McpRegistryDetail),
    ('schedule_prompt', SchedulePromptArgs, SchedulePromptDetail),
    ('cancel_schedule', CancelScheduleArgs, CancelScheduleDetail),
    ('list_schedules', ListSchedulesArgs, ListSchedulesDetail),
    ('pause', PauseArgs, PauseDetail),
    ('current_time', CurrentTimeArgs, CurrentTimeDetail),
    ('monitor', MonitorArgs, MonitorDetail),
    ('cloud_schedule', CloudScheduleArgs, CloudScheduleDetail),
    ('memory_read', MemoryReadArgs, MemoryReadDetail),
    ('memory_write', MemoryWriteArgs, MemoryWriteDetail),
    ('memory_delete', MemoryDeleteArgs, MemoryDeleteDetail),
    ('memory_search', MemorySearchArgs, MemorySearchDetail),
    ('memory_list', MemoryListArgs, MemoryListDetail),
    ('load_skill', LoadSkillArgs, LoadSkillDetail),
    ('tool_search', ToolSearchArgs, ToolSearchDetail),
    ('generate_image', GenerateImageArgs, GenerateImageDetail),
    ('run_workflow', RunWorkflowArgs, RunWorkflowDetail),
    ('structured_output', StructuredOutputArgs, StructuredOutputDetail),
    ('run_script', RunScriptArgs, RunScriptDetail),
    ('other_tool', OtherToolArgs, OtherToolDetail),
)

TOOL_SPECS: Mapping[str, ToolSpec] = MappingProxyType({
    name: ToolSpec(name=name, args_type=args_type, detail_type=detail_type)
    for name, args_type, detail_type in _RAW_SPECS
})

TOOL_NAMES: tuple[str, ...] = tuple(TOOL_SPECS)


def tool_spec(name: str) -> ToolSpec:
    """Return the ToolSpec for a catalog tool name, raising ValueError if unknown."""
    try:
        return TOOL_SPECS[name]
    except KeyError:
        raise ValueError(f'Unknown normalized tool {name!r}') from None
