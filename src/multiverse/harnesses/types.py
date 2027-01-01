"""Adapter boundary: specifications and observations, never tmux or state writes."""
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
import json
from pathlib import Path
from typing import Any, Callable, Container, Generator, Literal, Mapping, Protocol, Required, Sequence, TYPE_CHECKING, TypedDict

from ..errors import LaunchRefused  # noqa: F401 - adapters and core import it from here
from ..session_ids import normalize_session_id  # noqa: F401 - adapters and core import it from here

if TYPE_CHECKING:
    from ..normalized_transcript import NormalizedTranscript, Turn as NormalizedTurn


Effect = Literal['observe', 'spend', 'act']
# Effects belong to the protocol, not an adapter's implementation. Core checks
# them before dispatch; launch/send also check before publishing any records.
EFFECTS: Mapping[str, Effect] = {
    **dict.fromkeys((
        'capabilities', 'get_usage', 'get_delivery', 'observed_binding',
        'session_home', 'session_storage_evidence', 'resume_notice',
        'agent_identity_policy', 'agent_identity_problem', 'allow_recorded_launch',
        'attachment_ready', 'attachment_recovery', 'retained_usage', 'navigation_target',
        'connection_problem', 'status_watch', 'supports_launch_refusal',
        'launch_started', 'launch_refusal', 'launch_prompt', 'startup_retryable', 'startup_failure', 'workspace_trust',
        'startup_prompt_evidence', 'startup_prompt_evidence_reason',
        'accepted_message_evidence', 'message_id_evidence',
        'transcript_view', 'transcript_bodies', 'transcript_readable', 'transcript_index',
        'normalization_options', 'normalization_view', 'to_normalized', 'normalize_incremental', 'from_normalized',
        'project_turn_event', 'turn_cursor_projection', 'stored_turn_rows',
        'models', 'model_names', 'check_model', 'check_offered_model', 'validate_launch', 'select_launch_options',
        'run_options', 'display_pane', 'slash_commands', 'slash_result',
        'waiting_prompts', 'prompt_outcome', 'queued_prompts', 'follow_up_steer',
    ), 'observe'),
    'ask': 'spend',
    'run_plan': 'spend',
    **dict.fromkeys(('spawn', 'resume', 'finalize_launch_argv', 'stop', 'send', 'continue_queued',
                   'launch_proxy', 'run_slash', 'answer_prompt', 'shell_callback', 'rename_session'), 'act'),
}


class BridgeUnavailable(ValueError):
    """Preparation failed before a native child or conversation was started."""


@dataclass(frozen=True)
class RestartRequired:
    """A connection problem proved by the current launch record that needs a fresh launch."""

    reason: str  # Human-readable cause. Core adds the commands for this agent.


class LocalProtocolError(Exception):
    """Reject one correlated relay frame without changing launch health.

    The connection view supplies a previously correlated request ID. None drops
    the frame. Client replies reject client requests or native responses;
    upstream replies reject native server requests. No primary callbacks run.
    """
    def __init__(self, message: str, *, request_id=None, destination='client', code=-32602):
        if request_id is not None and (isinstance(request_id, bool) or not isinstance(request_id, (str, int))):
            raise ValueError('Local protocol request ID must be a string or integer')
        if destination not in ('client', 'upstream'):
            raise ValueError('Local protocol reply destination must be client or upstream')
        if isinstance(code, bool) or not isinstance(code, int) or not -(2 ** 31) <= code < 2 ** 31:
            raise ValueError('Local protocol error code must be a signed 32-bit integer')
        if not isinstance(message, str):
            raise ValueError('Local protocol error message must be a string')
        super().__init__(message)
        self.request_id, self.destination, self.code = request_id, destination, code


@dataclass(frozen=True)
class Capability:
    state: Literal['supported', 'unavailable', 'error']
    reason: str = ''
    mechanism: str | None = None
    required: bool = False


@dataclass(frozen=True)
class NativeEndpoint:
    """`unix-lines` is a local inbox that reads JSON lines and sends no reply."""
    transport: Literal['unix-websocket', 'unix-json', 'unix-lines']
    address: str


@dataclass(frozen=True)
class ServiceIdentity:
    """Provider-selected account/storage scope, independent of a socket name."""
    provider: str
    scope: Mapping[str, str]


@dataclass(frozen=True)
class NativeServiceHandle:
    """An existing externally owned service. Core has no stop/restart authority."""
    identity: ServiceIdentity
    endpoint: NativeEndpoint
    lifetime: Literal['external'] = 'external'

    @classmethod
    def from_record(cls, value):
        return cls(ServiceIdentity(**value['identity']), NativeEndpoint(**value['endpoint']),
                   value.get('lifetime', 'external')) if value else None


@dataclass(frozen=True)
class AttachmentSpec:
    """Terminal policy; a relay alone does not declare independent native work.

    Binding readiness means the adapter validated native identity, workspace and
    effective permissions before its launch protocol reports a binding.
    """
    work_owner: Literal['terminal', 'service', 'unknown'] = 'terminal'
    readiness: Literal['process', 'binding', 'legacy-binding'] = 'process'
    recovery: Literal['unavailable', 'idle-existing-service'] = 'unavailable'
    observe_status: bool = False
    mouse: bool = False


@dataclass(frozen=True)
class NativeActivity:
    """Normalized exact-session safety inventory. Unknown fields fail closed."""
    native_id: str
    workspace: str
    service: NativeServiceHandle
    status: Literal['idle', 'working', 'waiting', 'unknown'] = 'unknown'
    active_work: bool | None = None
    waiting: bool | None = None
    queued_input: bool | None = None
    background_work: bool | None = None


@dataclass(frozen=True)
class SharedServiceSpec:
    """Idempotent native startup command returning a JSON Unix socket address.

    Core may start/connect, but never owns, stops or restarts this service.
    """
    argv: tuple[str, ...]
    socket_field: str
    version_fields: tuple[str, str]
    environment: Mapping[str, str] = field(default_factory=dict)
    required_cli_flags: tuple[str, ...] = ()
    cwd: str | None = None
    require_matching_versions: bool = True
    identity: ServiceIdentity | None = None
    lifetime: Literal['external'] = 'external'


@dataclass(frozen=True)
class RpcProxySpec:
    """Launch-local relay; adapter settings describe pure protocol transforms.

    binds_session promises incoming() returns an ID only after validating the
    exact native binding, workspace and effective requested permissions.
    post_bind_notice lets a CLI resume briefly collect a naming notice.
    """
    socket_path: str
    upstream_path: str
    settings: Mapping[str, Any]
    binds_session: bool = False
    post_bind_notice: bool = False


@dataclass(frozen=True)
class AgentIdentitySpec:
    """Adapter-declared authority of tools in one agent's shared conversation.

    This does not authorize runner callbacks or attachment control. The native
    marker and storage names are provider-owned; core validates persisted scope.
    """
    mode: str
    native_id_env: str
    storage_env: tuple[str, ...] = ()


@dataclass(frozen=True)
class StartupRetrySpec:
    """One replacement after startup_retryable identifies a native refusal."""
    argv: tuple[str, ...]
    notices: tuple[str, ...] = ()


@dataclass(frozen=True)
class WeakenedLimit:
    """A person's effective native input weakens a limit supplied by this plugin."""
    plugin: str
    what: str
    by: str
    fingerprint: str
    keep: str


@dataclass(frozen=True)
class CommandSpec:
    """`environment` is set for the launched process; core identity variables win."""
    argv: tuple[str, ...]
    unset_env: tuple[str, ...] = ('CODEX_THREAD_ID', 'CLAUDECODE')
    control_endpoint: NativeEndpoint | None = None
    shared_service: SharedServiceSpec | None = None
    environment: Mapping[str, str] = field(default_factory=dict)
    rpc_proxy: 'RpcProxySpec | None' = None
    native_mode: Mapping[str, Any] | None = None
    fallback: 'CommandSpec | None' = None
    attachment: AttachmentSpec | None = None
    # What the plugins on in the agent's universe added to this launch, as the adapter applied them
    # (multiverse.plugins.harness.LaunchPlan.record()); lifecycle stores it as runtime.json `plugins`.
    plugins: Mapping[str, Any] | None = None
    agent_identity: AgentIdentitySpec | None = None
    # Presentation for this selected candidate, including a late plain fallback.
    notices: tuple[str, ...] = ()
    startup_retry: StartupRetrySpec | None = None
    # Evidence for startup_failure to diagnose an exit before any input.
    startup_failure: Mapping[str, Any] | None = None
    # Relative paths and UTF-8 contents core writes into launches/<launch_id>/ (0600); never outside it.
    launch_files: Mapping[str, str] = field(default_factory=dict)
    # Relative paths inside launches/<launch_id>/ that core unlinks when this launch ends or fails before release.
    cleanup_files: tuple[str, ...] = ()
    # Opt in to core's in-session tool-shell callback (`shell_callback` hook) for this launch.
    shell_callback: bool = False
    # Opt in to session-scoped tmux mouse mode without declaring an AttachmentSpec.
    mouse: bool = False
    # Let a sandboxed listener ask this launch's runner to verify its own child.
    runner_listen: bool = False
    # A trusted adapter attests that these plugins' full contributions are in this candidate.
    proved_plugins: tuple[str, ...] = ()
    # Reasons an adapter could not prove a plugin in this exact candidate.
    plugin_proof_problems: Mapping[str, str] = field(default_factory=dict)
    weakened_limits: tuple[WeakenedLimit, ...] = ()
    # A flag whose value core moves to a private file (runtime/private_files.py) once the launch is settled; the
    # program gets the file's path. Core refuses private_flag on a fallback or on a command with a fallback or
    # startup_retry before it writes the launch request.
    private_flag: str | None = None
    # Why an unavailable fallback cannot start, for use only if fallback is needed.
    fallback_refusal: str | None = None


@dataclass(frozen=True)
class ShellCallbackResult:
    """Adapter-prepared launch handoff from an in-session tool shell; core owns locks, binding and writes."""
    native_id: str | None = None
    bridge: str | None = None
    launch_files: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RpcNotification:
    method: str
    params: Mapping[str, Any]


@dataclass(frozen=True)
class RpcRequest:
    """One request, with provider notifications after any successful response."""
    method: str
    params: Mapping[str, Any]
    on_success: tuple[RpcNotification, ...] = ()


@dataclass(frozen=True)
class RpcSpec:
    """A bounded adapter protocol; core owns the local WebSocket transport."""
    socket_path: str
    plan: Callable[[], Generator[RpcRequest, Mapping[str, Any], 'NativeResult']]
    max_requests: int = 16
    max_response_bytes: int = 1024 * 1024


@dataclass(frozen=True)
class LaunchArguments:
    """Unexpanded recipe and the two argument arrays from harness.json."""
    recipe: tuple[str, ...]
    args: tuple[str, ...] = ()
    mode_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class LaunchCheck:
    """Read-only launch validation, also used by doctor without an agent or a task body."""
    operation: Literal['spawn', 'resume', 'wake', 'queue-wake']
    mode: Literal['spawn', 'resume']
    definition: Path
    workspace: Path
    environment: Mapping[str, str | None]
    has_task: bool = False
    session: 'SessionHandle | None' = None
    model: str | None = None
    effort: str | None = None
    # A pass can share native settings proof across equivalent candidates.
    cache: dict = field(default_factory=dict, compare=False, repr=False)
    values: Mapping[str, str] = field(default_factory=dict)
    # As in LaunchContext: None denotes a complete selection.
    storage_keys: tuple[str, ...] | None = None


@dataclass(frozen=True)
class LaunchBootstrap:
    base: str
    plugin_lines: tuple[tuple[str, str], ...]
    tail: str = ''

    def render(self, omitted=()):
        lines = [line + '\n' for name, line in self.plugin_lines if name not in omitted]
        return self.base + ('\n' + ''.join(lines) if lines else '') + self.tail


@dataclass(frozen=True)
class LaunchContext:
    mode: Literal['spawn', 'resume']
    values: Mapping[str, str]
    model: str | None = None
    environment: Mapping[str, str] = field(default_factory=dict)
    endpoint: NativeEndpoint | None = None
    executor: 'Executor | None' = None
    resume_prompt: str | None = None
    agent_environment: Mapping[str, str] = field(default_factory=dict)
    # None preserves the complete selection used by existing callers; an empty
    # tuple proves no storage keys. Omitted legacy keys retain native inheritance.
    storage_keys: tuple[str, ...] | None = None
    effort: str | None = None
    check: LaunchCheck | None = None
    # The base environment without this mode's shared service inputs.
    plain_environment: Mapping[str, str] | None = None
    bootstrap_for: Callable[[frozenset[str]], str] | None = field(default=None, compare=False, repr=False)
    bootstrap_parts: Callable[[], LaunchBootstrap] | None = field(default=None, compare=False, repr=False)
    # Owned by this lifecycle.start() call, shared by both preparation passes.
    plugin_answers: dict | None = field(default=None, compare=False, repr=False)

    def with_bootstrap(self, omitted: Sequence[str] = ()):
        """Render startup text after the selected plan identifies failed contributions."""
        if self.bootstrap_for is None:
            return self
        bootstrap = self.bootstrap_for(frozenset(omitted))
        return replace(self, values={**self.values, 'bootstrap': bootstrap,
                                     'bootstrap_json': json.dumps(bootstrap, ensure_ascii=False)})


@dataclass(frozen=True)
class NativeResult:
    state: Literal['ok', 'unavailable', 'error', 'native_queued', 'pending', 'unknown']
    reason: str = ''
    value: Any = None
    # Why an ask wasn't answered, the same for every harness (ASK_CODES); None for an answer. Core fills one an
    # adapter leaves out: timeout for a question that may still be answered, failed for the rest.
    code: str | None = None

    def to_dict(self):
        result = asdict(self)
        if self.code is None:
            del result['code']
        return result


# An ask's refusal codes, the most specific that's true. not_running: no harness runs for the agent (resume it).
# not_ready: its harness runs but isn't ready to answer yet, as just after a start (try again shortly; it looks the
# same when the launch never gets ready, so stop after a while). no_turn_yet:
# there's no finished turn to answer from yet, in this launch or in the conversation (ask after the next turn).
# not_settled: a conversation switch is unresolved. unchecked: mv2 can't use this harness version for side
# questions (not checked yet, or too old): an update may fix it. unsupported: the harness, or this launch of it,
# has no side questions. Those six ask the model nothing. timeout: asked, and no answer came within mv2's wait; it
# may still come. failed: anything else; the reason says what.
ASK_CODES = ('not_running', 'not_ready', 'no_turn_yet', 'not_settled', 'unchecked', 'unsupported', 'timeout', 'failed')

DeliveryMode = Literal['steer', 'follow-up']
# session_name describes naming during spawn/resume, not a live rename operation.
CAPABILITIES = ('spawn', 'resume', 'wake', 'session_name', 'rename', 'stop', 'send_steer', 'send_follow_up', 'ask', 'get_usage', 'get_delivery', 'slash', 'answer', 'queued')


@dataclass(frozen=True)
class SessionHandle:
    """Core-owned identity for one agent conversation and its current launch.

    A missing native_id is explicit while a reported identity is being bound.
    The session file is an exact target, never a native history search hint.
    """
    agent_id: str
    harness: str
    workspace: str
    launch_id: str | None = None
    native_id: str | None = None
    session_file: str | None = None
    state: str = 'unknown'
    endpoint: NativeEndpoint | None = None
    bridge: str | None = None
    status: str = 'unknown'
    native_mode: Mapping[str, Any] | None = None
    native_versions: Mapping[str, str] | None = None
    native_relay: Mapping[str, Any] | None = None
    service: NativeServiceHandle | None = None
    attachment: AttachmentSpec | None = None
    home: str | None = None
    pid: int | None = None
    pid_started: str | None = None
    # Core's exact-conversation pause/restart context; no native ownership grant.
    queue_state: Mapping[str, Any] | None = None

    @classmethod
    def from_records(cls, properties, runtime, directory):
        endpoint = runtime.get('control_endpoint')
        queue = runtime.get('queue_state')
        if not isinstance(queue, dict) or queue.get('native_session_id') != properties.get('native_session_id'):
            queue = None
        elif queue:
            queue = {key: value for key, value in queue.items() if key != 'restart'}
        return cls(properties['id'], properties['harness'], properties['workspace'],
                   runtime.get('launch_id'), properties.get('native_session_id'),
                   str(directory / 'session.jsonl'), runtime.get('state', 'unknown'),
                   NativeEndpoint(**endpoint) if endpoint else None,
                   runtime.get('native_bridge'), runtime.get('status', 'unknown'), runtime.get('native_mode'),
                   runtime.get('native_versions'), runtime.get('native_relay'),
                   NativeServiceHandle.from_record(runtime.get('native_service')),
                   AttachmentSpec(**runtime['attachment']) if runtime.get('attachment') else None,
                   properties.get('native_session_home'), runtime.get('pid'), runtime.get('pid_started'), queue)


@dataclass(frozen=True, kw_only=True)
class ObservedBinding:
    """Adapter-verified identity of the exact launch process, never history inference."""
    native_id: str
    home: str
    evidence: str


class BindingObserver(Protocol):
    def observed_binding(self, session: SessionHandle) -> ObservedBinding | None: ...

@dataclass(frozen=True)
class Message:
    """`framed` is recipient text; `id` is private receipt correlation metadata.

    With delivery_attempt_ids, it names this submission, not the logical inbox message.
    """
    id: str
    text: str
    sender: Mapping[str, Any] = field(default_factory=dict)

    delivery: DeliveryMode = 'steer'
    framed: str = ''
    sent_at: str | None = None  # Original aware ISO send time; never the retry or receipt time.
    expected_turn_id: str | None = None  # A redirected follow-up can steer only this proved native turn.


class FollowUpSteerOutcome(Enum):
    TIMED_OUT = 'timed-out'


class FollowUpSteering(Protocol):
    """Optional read-only selection for a fresh follow-up about to be submitted."""
    def follow_up_steer(self, session: SessionHandle, executor: 'Executor') -> str | FollowUpSteerOutcome | None: ...


class Executor(Protocol):
    """Core owns execution, deadlines and terminal ownership checks."""
    def request(self, session: SessionHandle, payload: dict, timeout: float = 10) -> NativeResult: ...
    def run_once(self, adapter, session: SessionHandle, prepare: Callable[[], 'RunRequest'],
                 *, timeout: float = 600) -> 'RunReply': ...
    def check_session(self) -> None: ...
    def command(self, specification: CommandSpec, timeout: float = 10): ...
    def rpc(self, specification: RpcSpec, timeout: float = 10) -> NativeResult: ...
    def write_lines(self, session: SessionHandle, lines: list[str], timeout: float = 10) -> NativeResult: ...
    def write_prompt_answer(self, session: SessionHandle, answer: 'PromptAnswer') -> NativeResult: ...
    def command_proof(self, session: SessionHandle, *, command: str, args: str) -> str: ...


class HarnessAdapter(Protocol):
    name: str
    session_mode: str
    bootstrap: str
    default_model: str | None

    def spawn(self, context: LaunchContext) -> CommandSpec: ...
    def resume(self, session: SessionHandle, context: LaunchContext) -> CommandSpec: ...
    def stop(self, session: SessionHandle, executor: Executor) -> NativeResult: ...
    def capabilities(self, session: SessionHandle, executor: Executor | None = None) -> dict[str, Capability]: ...
    def send(self, session: SessionHandle, message: Message, executor: Executor) -> NativeResult: ...
    def get_delivery(self, session: SessionHandle, message_id: str, executor: Executor) -> NativeResult: ...
    def ask(self, session: SessionHandle, question: str, executor: Executor) -> NativeResult: ...
    def get_usage(self, session: SessionHandle, executor: Executor | None = None) -> NativeResult: ...


@dataclass(frozen=True, kw_only=True)
class SlashCommand:
    name: str
    description: str = ''
    source: str = 'builtin'
    plugin: str | None = None
    needs_args: bool = False
    refused: str | None = None
    changes_settings: bool = False  # also saves the person's defaults; only an operator may run it


@dataclass(frozen=True, kw_only=True)
class SlashRequest:
    id: str
    command: str
    args: str = ''
    wait_until: float = 0.0


@dataclass(frozen=True, kw_only=True)
class CommandResult:
    id: str
    command: str
    args: str
    state: str
    output: str | None = None
    prompted: bool = False
    changed: tuple[str, ...] = ()
    reason: str | None = None
    saved_default: bool = False


class RenameProvider(Protocol):
    def rename_session(self, session: SessionHandle, name: str, executor: Executor) -> NativeResult: ...


class SlashProvider(Protocol):
    """Live command discovery, one submission, and read-only correlated receipts."""
    def slash_commands(self, session: SessionHandle, executor: Executor) -> NativeResult: ...
    def run_slash(self, session: SessionHandle, request: SlashRequest, executor: Executor) -> NativeResult: ...
    def slash_result(self, session: SessionHandle, request: SlashRequest, executor: Executor) -> NativeResult: ...


PromptChoiceMeaning = Literal[
    'allow', 'allow_session', 'allow_always', 'deny', 'deny_always', 'stop', 'dismiss',
    'approve_plan', 'keep_planning', 'other',
]
PROMPT_CHOICE_LABELS: Mapping[PromptChoiceMeaning, str] = {
    'allow': 'Allow once', 'allow_session': 'Allow for session', 'allow_always': 'Allow always',
    'deny': 'Deny', 'deny_always': 'Deny always', 'stop': 'Stop', 'dismiss': 'Dismiss',
    'approve_plan': 'Approve plan', 'keep_planning': 'Keep planning',
}
PROMPT_CHOICE_SAVES = frozenset(('allow_always', 'deny_always'))


@dataclass(frozen=True, kw_only=True)
class PromptChoice:
    id: str
    label: str
    saves_rule: bool = False
    takes_message: bool = False
    meaning: PromptChoiceMeaning | None = None
    short: str | None = None


@dataclass(frozen=True, kw_only=True)
class PromptQuestion:
    id: str
    question: str
    header: str = ''
    options: tuple[tuple[str, str], ...] = ()
    multiple: bool = False
    free_text: bool = True
    secret: bool = False
    required: bool = True
    takes_note: bool = False


@dataclass(frozen=True, kw_only=True)
class PromptDisplay:
    """Bounded plain text for displaying a waiting prompt across harnesses."""

    title: str
    subject: str | None = None
    lines: tuple[str, ...] = ()


class PromptChange(TypedDict, total=False):
    path: Required[str]
    action: Required[Literal['write', 'edit', 'delete', 'move']]
    content: str
    old: str
    new: str
    all: bool
    diff: str
    to: str


class PromptRequest(TypedDict, total=False):
    """Portable permission input. Omit fields the harness does not supply."""

    command: str
    cwd: str
    changes: list[PromptChange]
    url: str
    server: str
    tool: str
    input: dict[str, Any]
    cut: dict[str, int | None]  # '$' marks the whole request. None means its original length is unknown.


@dataclass(frozen=True, kw_only=True)
class WaitingPrompt:
    id: str
    kind: str
    summary: str
    detail: Mapping[str, Any] = field(default_factory=dict)
    asked_at: str | None = None
    tool: str | None = None
    choices: tuple[PromptChoice, ...] = ()
    questions: tuple[PromptQuestion, ...] = ()
    answerable: bool = True
    reason: str | None = None
    subagent: str | None = None
    requires_waiting: bool = True  # Only retained questions may be answerable outside waiting.
    display: PromptDisplay | None = None
    request: PromptRequest | None = None


@dataclass(frozen=True, kw_only=True)
class PromptList:
    state: str
    coverage: str = 'unknown'
    reason: str | None = None
    prompts: tuple[WaitingPrompt, ...] = ()


@dataclass(frozen=True, kw_only=True)
class PromptAnswer:
    id: str
    choice: str | None = None
    message: str | None = None
    answers: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    allow_rule: bool = False  # Set by core only for a person; checked again at the native boundary.
    notes: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class PromptOutcomeQuery(PromptAnswer):
    """Read exact closure metadata without opening native history."""
    metadata_only: Literal[True] = True


@dataclass(frozen=True)
class PromptInput:
    """Transient native input recipe for a retained question committed to one input.

    The adapter reserves the question before returning this recipe. Core submits it through
    ordinary delivery; its outcome can remain uncertain. The id is 'prompt-' + PromptAnswer.id.
    Text is never an audit or receipt field.
    """
    id: str
    text: str


@dataclass(frozen=True, kw_only=True)
class PromptResult:
    id: str
    state: str
    reason: str | None = None
    saved_rule: bool = False
    person_answer: Mapping[str, Any] | None = None
    cause: str | None = None
    # Whose answer the state describes ({"kind": "person" | "mv2" | "plugin", "name"?}) and that answer in full, as
    # core kept it; both None when no answer is known to have taken. Never stored in the result record or the journal.
    by: Mapping[str, Any] | None = None
    answer: Mapping[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class PromptOpened:
    """A named native prompt can now be listed for this conversation."""
    id: str
    kind: str
    requires_waiting: bool


@dataclass(frozen=True, kw_only=True)
class PromptClosed:
    """A prompt ended with the outcome known when it closed."""
    id: str
    kind: str
    state: str
    cause: str | None = None
    requires_waiting: bool = True  # Describes the opening edge if core has not seen it.


PromptTransition = PromptOpened | PromptClosed


@dataclass(frozen=True, kw_only=True)
class QueuedPrompt:
    """One mv2 input present in the harness queue when observed; no message text."""
    message_id: str
    mode: str
    since: str | None = None
    native_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class QueueReport:
    """Coverage concerns mv2 inputs only; absence says nothing about delivery."""
    state: str
    coverage: str = 'unknown'
    reason: str | None = None
    observed_at: str | None = None
    entries: tuple[QueuedPrompt, ...] = ()


class QueueProvider(Protocol):
    """Read the current launch's queued mv2 inputs without changing their delivery."""
    def queued_prompts(self, session: SessionHandle, executor: Executor) -> NativeResult: ...


class PromptProvider(Protocol):
    """Native prompts and retained questions, one mv2 submission, and read-only outcomes.

    Core reads input receipts through get_delivery; callback prompt_outcome remains read-only.
    Report PromptOpened and PromptClosed for the exact native conversation. A status
    callback can carry the edges, in order, before reporting the status change.
    """
    def waiting_prompts(self, session: SessionHandle, executor: Executor) -> NativeResult: ...
    def answer_prompt(self, session: SessionHandle, answer: PromptAnswer, executor: Executor) -> NativeResult: ...
    def prompt_outcome(self, session: SessionHandle, answer: PromptAnswer, executor: Executor) -> NativeResult: ...


class AttachmentProvider(Protocol):
    """Optional adapter extension; the original HarnessAdapter stays sufficient.

    Plans and retained observations only: no tmux or runtime mutations. Core
    executes recovery plans against the saved endpoint without service startup.
    """
    def attachment_recovery(self, session: SessionHandle) -> RpcSpec | None: ...
    def attachment_ready(self, session: SessionHandle) -> bool: ...
    def retained_usage(self, session: SessionHandle, runtime: Mapping[str, Any]) -> Mapping[str, Any] | None: ...


@dataclass(frozen=True)
class Usage:
    """Measured cumulative usage of one native session.

    Input includes cached input; cache counts are subsets, never added twice.
    Unknown counters are None. An observed zero is distinct from unavailable.
    Model and effort name the latest main-conversation turn, exactly as recorded.
    observed_at is that turn's aware ISO timestamp, not the time this record was read.
    Missing observation fields never inherit requested settings or catalog defaults.
    """
    native_session_id: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    source: str
    reported_at: str
    cached_input_tokens: int | None = None
    cache_write_tokens: int | None = None
    complete: bool = True
    model: str | None = None
    effort: str | None = None
    observed_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class TranscriptSource:
    state: Literal['supported', 'unavailable', 'error']
    home: str | None = None
    reason: str = ''
    format: str | None = None
    version: str | None = None
    size: int | None = None
    updated_at: str | None = None
    stable_rows: bool = True
    retry: bool = False  # a transient absence, such as a native transcript that has not been written yet
    # After a rewind, a new row can take an earlier row's ref; stored rows stay in write order and
    # discarded rows never return to history, so core can derive a diverged resume from stored order.
    refs_reused: bool = False
    native_absent: bool | None = None  # True: native file confirmed absent; False: present but refused (forbids store fallback)
    # The view hook accepts an internal exact position. Plain refs cannot
    # recover a rewritten cursor because another branch may reuse them.
    position_tips: bool = False


@dataclass(frozen=True, kw_only=True)
class RowFact:
    """Provider metadata only; native row bodies never enter the core index."""
    position: str
    ref: str | None
    kind: str
    label: str
    source: str | None = None
    call_id: str | None = None
    command: str | None = None
    args: str | None = None
    stop: str | None = None
    ends_turn: bool = False
    turn_end_state: Literal['finished', 'interrupted', 'error'] | None = None
    at: str | None = None
    size: int = 0
    preview: str = ''
    typed: bool = False


@dataclass(frozen=True, kw_only=True)
class TranscriptView:
    """One native generation at one tip, with history indexes in conversation order."""
    source: TranscriptSource
    rows: tuple[RowFact, ...]
    history: tuple[int, ...]
    context_from: int
    tip: str | None
    gap: str | None
    history_version: int
    # The ref of the harness's own compaction summary row when something before it was never stored or is gone: then the only
    # record of what is missing. Rows before it that are still reached stay on the history. None otherwise.
    summary: str | None = None
    # Alternate native position tokens this view can prove name the same stored rows.
    position_aliases: tuple[tuple[str, int], ...] = ()
    # Optional native row IDs (matching NormalizedRowRecord.native_row), one per row in `rows`.
    # When non-empty, len(row_ids) == len(rows), non-None IDs are unique, and None marks rows that never emit entries.
    row_ids: tuple[str | None, ...] = ()
    # Stored row indexes on the history whose content a later summary replaced.
    replaced: tuple[int, ...] = ()


class TranscriptRowsChanged(ValueError):
    """Selected bytes no longer match the metadata view; never carry row content."""
    def __init__(self):
        super().__init__('Transcript rows changed after the metadata snapshot')


class TranscriptUnavailable(ValueError):
    """The harness cannot read or normalize this conversation's transcript; never carry raw content."""
    def __init__(
        self,
        reason: str,
        *,
        state: Literal['unavailable', 'error'] = 'unavailable',
        retry: bool = False,
        native_absent: bool | None = None,
    ):
        if not isinstance(reason, str):
            raise ValueError('TranscriptUnavailable reason must be a string')
        if state not in ('unavailable', 'error'):
            raise ValueError(f'Invalid TranscriptUnavailable state: {state!r}')
        if native_absent is not None and type(native_absent) is not bool:
            raise ValueError('TranscriptUnavailable native_absent must be bool or None')
        self.reason, self.state, self.retry, self.native_absent = reason, state, bool(retry), native_absent
        super().__init__(reason)


class TranscriptReader(Protocol):
    deadline: float
    def check(self) -> None: ...


@dataclass(frozen=True, kw_only=True)
class TranscriptPositionTip:
    """Internal tip at a stored row, including rows without a native ref."""
    position: str


class TranscriptProvider(Protocol):
    def transcript_view(self, session: SessionHandle, *, tip: str | TranscriptPositionTip | None = None,
                        reader: TranscriptReader | None = None) -> TranscriptView: ...
    def transcript_bodies(self, session: SessionHandle, view: TranscriptView,
                          indexes: Sequence[int], *, max_bytes: int,
                          reader: TranscriptReader | None = None) -> list[dict | None]: ...
    def transcript_readable(self, session: SessionHandle, *, reader: TranscriptReader | None = None) -> bool | None: ...


@dataclass(frozen=True, kw_only=True)
class NormalizationOptions:
    """What transcript normalization an adapter supports, per direction (observe)."""
    read_schema_versions: tuple[int, ...] = ()
    read_catalog_versions: tuple[int, ...] = ()
    write_schema_versions: tuple[int, ...] = ()
    write_catalog_versions: tuple[int, ...] = ()
    reason: str = ''


@dataclass(frozen=True, kw_only=True)
class TargetProvenance:
    """Verified destination identity used to decide whether source opaque payloads may be restored."""
    account: str | None = None
    provider: str | None = None
    model: str | None = None


@dataclass(frozen=True, kw_only=True)
class NormalizedTurnSlice:
    """One core-selected turn to normalize, in history order."""
    id: str
    kind: Literal['prompt', 'command', 'preamble']
    row_indexes: tuple[int, ...] = ()
    refs: tuple[str | None, ...] = ()
    cursors: tuple[str, ...] = ()       # core public row cursors, in row_indexes order
    in_context: bool = True
    start: str = ''
    end: str = ''


@dataclass(frozen=True, kw_only=True)
class NormalizeReadRequest:
    """Bounded, whole-turn read request built by core for an adapter's to_normalized()."""
    session: SessionHandle
    view: TranscriptView | None = None
    turns: tuple[NormalizedTurnSlice, ...] = ()
    generation: str | None = None
    tip: str | None = None  # the caller's explicit native boundary, even if it equals the view's latest ref
    partial: bool = False
    max_bytes: int = 1 << 20
    from_end: bool = False  # True on backwards (`before`) reads: keep the newest fitting turns when cutting on max_bytes
    include_media: bool = True
    environment: Mapping[str, str | None] = field(default_factory=dict)
    # Scoped mv2 delivery IDs proven delivered to this native conversation (e.g. Codex client_id join).
    delivered_ids: frozenset[str] = field(default_factory=frozenset)
    # Aware ISO launch timestamps recorded for this session (e.g. Claude wake-up clearing on restart).
    launch_times: tuple[str, ...] = ()
    # Optional adapter-owned opaque resume state (plain JSON-safe mapping so storage can persist it across processes).
    state: Mapping[str, Any] | None = None
    account: str | None = None
    mcp_servers: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class NormalizeReadResult:
    """Adapter output for one bounded to_normalized() read; core wraps it into the envelope and page.

    On an incremental read (`request.state is not None`), `turns` may also include earlier turns
    modified by newly stored rows (such as a late tool result); callers replace those turns by ID.
    `state`, when returned, must be plain JSON-safe data so it can be persisted across processes.
    """
    turns: tuple['NormalizedTurn', ...] = ()
    schema_version: int = 1
    catalog_version: int = 1
    cwd: str | None = None
    title: str | None = None
    system: str | None = None
    lost: tuple[str, ...] = ()
    truncated_turns: bool = False  # True when stopped early on max_bytes before exhausting request.turns
    state: Mapping[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class NormalizedFile:
    """One generated native session file, as a relative POSIX path under the target harness's home."""
    path: str
    content: bytes

    def __post_init__(self):
        if not isinstance(self.path, str) or not self.path or '\0' in self.path or '\\' in self.path:
            raise ValueError('NormalizedFile.path must be a non-empty relative POSIX path')
        parts = self.path.split('/')
        if any(part in ('', '.', '..') for part in parts):
            raise ValueError(f'NormalizedFile.path must stay inside the harness home: {self.path!r}')
        if not isinstance(self.content, bytes):
            raise TypeError('NormalizedFile.content must be bytes')


@dataclass(frozen=True, kw_only=True)
class NormalizeWriteRequest:
    """Pure, no-disk-write request for an adapter's from_normalized()."""
    transcript: 'NormalizedTranscript'
    model: str | None = None
    cwd: str | None = None
    home: str | None = None             # explicit destination harness home when core overrides session_home(environment)
    settings: Mapping[str, Any] | None = None
    environment: Mapping[str, str | None] = field(default_factory=dict)
    provenance: TargetProvenance | None = None
    native_id: str | None = None
    now: str | None = None


@dataclass(frozen=True, kw_only=True)
class WrittenRowLink:
    """Maps one native row written by from_normalized() back to its source stored entry/turn."""
    native_row: str
    turn_index: int | None = None         # 0-based index in request.transcript.turns (None for session metadata)
    entry_index: int | None = None        # 0-based index in turn.entries (None for turn-level metadata)
    kept_index: int | None = None         # 0-based index in Compaction.kept when inside a compaction
    turn_id: str | None = None
    entry_id: str | None = None
    turn_ref: str | None = None           # the ID, in the new session, of the turn this row is in ('preamble' before first turn; None for session metadata)
    turn_kind: str | None = None          # the kind, in the new session, of the turn this row is in ('prompt', 'command', or 'preamble')


@dataclass(frozen=True, kw_only=True)
class NormalizedWriteBoundary:
    """Where a written native session's prefix ends, so the store skips normalizing it back and can rewind into it."""
    through: str | None = None            # last native row ID written (None when empty)
    rows: tuple[WrittenRowLink, ...] = () # written native rows in storage order, mapped to source entries
    state: Mapping[str, Any] | None = None  # optional plain JSON-safe initial state for normalize_incremental
    preamble_started_at: str | None = None  # timestamp for a metadata-only written preamble (turn_ref='preamble') when present


@dataclass(frozen=True, kw_only=True)
class NormalizeWriteResult:
    """Resumable native session built in memory by from_normalized()."""
    native_id: str
    files: tuple[NormalizedFile, ...]
    lost: tuple[str, ...] = ()
    written: NormalizedWriteBoundary | None = None


@dataclass(frozen=True, kw_only=True)
class NormalizedRewind:
    """One harness-recorded rewind applied BEFORE new rows/updates in the same incremental batch.

    Driven strictly by the harness's own record (never by comparing histories):
    - Cut-point mode (Codex history_base, Antigravity parent_references): set `cut_after_row`
      (or `cut_before_first=True` for an empty reset) and `source_native_id` when cutting in an
      earlier native session/rollout/trajectory; core marks entries after that row's recorded
      position abandoned.
    - Explicit-row mode (Claude's link walk): set `off_rows` and/or `on_rows` (native row IDs
      that left or returned to the current history); core sets or clears `abandoned` on every
      entry (including matching compaction `kept` entries) made from those rows.

    A copy takes over a cut-point rewind (`cut_after_row` or `cut_before_first`) only if it names
    `cut_by_row`, so a cut-point reader should always give it. Explicit-row rewinds (`off_rows`,
    `on_rows`) are never inherited by copies; a reader that names rows must report a copy's own.
    """
    cut_after_row: str | None = None
    cut_before_first: bool = False
    source_native_id: str | None = None   # defaults to current session.native_id
    cut_by_row: str | None = None         # triggering row ID / replacement rollout ID (for dedup & audit)
    off_rows: tuple[str, ...] = ()        # native row IDs taken off the current history
    on_rows: tuple[str, ...] = ()         # native row IDs returned to the current history
    at: str | None = None


@dataclass(frozen=True, kw_only=True)
class NormalizedResultLink:
    """Optional link from a ToolResult entry to the physical row holding its ToolCall.

    Core pairs the result against the ToolCall on `call_row` whose `call_id` matches `ToolResult.call_id`.
    - `answers`: True only when this result answers the call (worked out at read time; defaults to False so
      non-answering notifications such as Codex exec notify() never answer their call).
    - `in_call_turn`: True when the harness's direct read places this result in `call_row`'s turn rather
      than its own row's turn (Claude, Antigravity: True; Codex: False).
    """
    call_row: str
    answers: bool = False
    in_call_turn: bool = False


@dataclass(frozen=True, kw_only=True)
class NormalizedRowRecord:
    """One processed native row (0, 1 or several entries) in native storage order.

    Zero-entry rows (metadata, turn_duration, unchanged CONFIG, etc.) are still emitted with
    `entries=()` so core records their position in case a later rewind names that row.
    """
    native_row: str                       # opaque stable row ID scoped to native_id
    native_id: str | None = None          # defaults to request.session.native_id
    turn_id: str | None = None            # turn this row's entries belong to (may name a written row ID)
    entries: tuple[Any, ...] = ()         # tuple[NormalizedEntry, ...], ordered by part_index (0, 1, ...)
    parts: tuple[int, ...] = ()           # optional unique storage part_index per entry in `entries` (Rule 2)
    pending: tuple[int, ...] = ()         # storage part_indexes in `entries` that may still be updated by later rows
    result_links: Mapping[int, NormalizedResultLink] = field(default_factory=dict)  # keyed by storage part_index
    digest: str | None = None             # optional verification digest (e.g. Codex)
    end_offset: int | None = None         # optional segment-local byte offset (e.g. Codex)
    shareable: bool = True                # set False when this row must never be offered to other sessions
    line: Mapping[str, Any] | None = None  # Claude: where the row stands, from it and the rows before it (the tip fields: link, reply, ...)


@dataclass(frozen=True, kw_only=True)
class NormalizedEntryUpdate:
    """Update, unanswered-only patch, or late insertion of an entry for an earlier native row.

    `part_index=None` counts as 0. An update never changes an entry's `abandoned` mark.
    Provide either `entry` (full replacement or late insertion at the row's original position)
    or `entry=None` with `unanswered` set (to toggle `ToolCall.unanswered` on an existing stored
    entry without overwriting original cross-harness fields).
    When `caused_by_row` names the native row that contributed this revision or late insertion
    (e.g. a later tool result clearing `unanswered` or completing a held script), a rewind cutting
    `caused_by_row` automatically reverts it.
    """
    native_row: str
    entry: Any = None                     # NormalizedEntry | None (None allowed with unanswered patch)
    part_index: int | None = 0
    native_id: str | None = None          # defaults to request.session.native_id
    turn_id: str | None = None            # needed if inserting into a previously zero-entry row
    unanswered: bool | None = None        # unanswered-only patch for an existing ToolCall entry
    caused_by_row: str | None = None      # contributing native row ID (reverted if cut by a rewind)
    pending: bool = False
    result_link: NormalizedResultLink | None = None  # optional call link when `entry` is a ToolResult


@dataclass(frozen=True, kw_only=True)
class NormalizedTurnMeta:
    """Turn-level metadata declared when a turn starts or patched as facts settle (ended_at, end_state, usage, etc.).

    `started_at` and `ended_at` fold independently so later updates never overwrite either.
    `clear` names optional turn metadata fields to unset back to None (e.g. after an API error
    whose reply continues, or a mid-turn rewind). `caused_by_row` ties a patch to its contributing
    native row so a rewind cutting that row automatically reverts the patch. A turn detail that
    settles later, such as `end_state`, needs `caused_by_row`, or a rewind can't take it back.
    """
    id: str                               # turn ID scoped to native_id (or a written native row ID)
    native_id: str | None = None          # defaults to request.session.native_id
    kind: str | None = None               # 'prompt' | 'command' | 'preamble'
    source: str | None = None             # 'person' | 'mv2' | 'harness' | 'schedule' | 'task_notice' | 'agent'
    source_harness: str | None = None
    source_format: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    in_context: bool | None = None
    end_state: str | None = None          # 'finished' | 'interrupted' | 'error'
    end_reason: str | None = None
    model: str | None = None
    effort: str | None = None
    usage: Any = None                     # TokenUsage | None
    native: Any = None                    # OpaquePayload | None
    public_id: str | None = None          # optional public turn ID for this session's opener
    clear: tuple[str, ...] = ()           # optional field names to unset back to None
    caused_by_row: str | None = None      # contributing native row ID (reverted if cut by a rewind)


@dataclass(frozen=True, kw_only=True)
class NormalizeIncrementalRequest:
    """Stateful incremental sync request built by core for IncrementalNormalizerProvider.normalize_incremental()."""
    session: SessionHandle
    view: TranscriptView | None = None    # optional; adapters reading another native store (e.g. .db) ignore it
    generation: str | None = None
    environment: Mapping[str, str | None] = field(default_factory=dict)
    delivered_ids: frozenset[str] = field(default_factory=frozenset)
    launch_times: tuple[str, ...] = ()
    state: Mapping[str, Any] | None = None          # prior plain JSON-safe adapter resume state
    written_through: str | None = None              # last native row ID produced by from_normalized, if any
    known_rows: Container[str] = field(default_factory=frozenset)  # stored row IDs for matching copied conversations (membership/truthiness only, valid during the call)
    account: str | None = None
    mcp_servers: tuple[str, ...] = ()
    max_rows: int | None = None


@dataclass(frozen=True, kw_only=True)
class NormalizeIncrementalResult:
    """One incremental sync batch returned by normalize_incremental().

    Core applies `rewinds` first, then `rows` (in order), then `updates`, then `turns`,
    and commits `state` atomically with the log and position record.
    """
    rewinds: tuple[NormalizedRewind, ...] = ()
    rows: tuple[NormalizedRowRecord, ...] = ()
    updates: tuple[NormalizedEntryUpdate, ...] = ()
    turns: tuple[NormalizedTurnMeta, ...] = ()
    matched_rows: tuple[str, ...] = ()    # copied row IDs matched against request.known_rows without re-normalizing
    # Reading session's local turn ID for each matched row (turn ID, 'preamble' for opening block, or None for off-history / outside any turn).
    matched_row_turns: Mapping[str, str | None] = field(default_factory=dict)
    # Optional file order of all batch rows (matched_rows and rows) when shared and own rows interleave; empty puts matched_rows before rows.
    row_order: tuple[str, ...] = ()
    # Optional (alias_row_id, existing_row_id) pairs for in-place ID rotation (e.g. Antigravity double rewind).
    row_aliases: tuple[tuple[str, str], ...] = ()
    schema_version: int = 1
    catalog_version: int = 1
    cwd: str | None = None
    title: str | None = None
    system: str | None = None
    gap: str | None = None                # fallback gap ref when the native transcript is later deleted
    summary: str | None = None            # fallback compaction summary ref when the native transcript is deleted
    lost: tuple[str, ...] = ()
    state: Mapping[str, Any] | None = None  # plain JSON-safe adapter resume state
    has_more: bool = False
    unresolved: bool = False              # True when unrecorded cleanup left no unique watermark match (no rewind!)
    written_matched: bool = False         # True when the adapter verified request.written_through in an existing native file
    unshared: bool = False                # True when this session's rows must not be matched against or offered to other sessions


class NormalizerProvider(Protocol):
    """Optional: normalize native transcripts and build resumable native sessions in memory (observe)."""
    def normalization_options(self, *, environment: Mapping[str, str | None]) -> NormalizationOptions: ...
    def to_normalized(self, request: NormalizeReadRequest, *,
                      reader: TranscriptReader | None = None) -> NormalizeReadResult: ...
    def from_normalized(self, request: NormalizeWriteRequest) -> NormalizeWriteResult: ...


class IncrementalNormalizerProvider(Protocol):
    """Optional: row-by-row incremental normalization and rewind reporting for the stored transcript (observe)."""
    shares_rows: bool = True  # False when this harness's sessions never share stored rows with other sessions
    def normalize_incremental(self, request: NormalizeIncrementalRequest, *,
                              reader: TranscriptReader | None = None) -> NormalizeIncrementalResult: ...


class NormalizationViewProvider(Protocol):
    """Optional: supply a TranscriptView for normalized reads whose native source differs from transcript_view (observe)."""
    def normalization_view(self, session: SessionHandle, *, tip: str | None = None,
                           reader: TranscriptReader | None = None) -> TranscriptView: ...


@dataclass(frozen=True, kw_only=True)
class TurnCursorProjection:
    """Metadata from a proved transcript index, using the public reader's stored-order positions.

    Give the turn anchor's native row ref if it has one, otherwise core forms the turn ID from its cursor.
    Each nearest ref is the last native row ref at or before that position, as the transcript view
    would supply it. The reported row must belong to the anchor's turn.
    """
    turn_position: str | None = None
    turn_ref: str | None = None
    turn_nearest: str | None = None
    row_position: str | None = None
    row_nearest: str | None = None
    kind: str | None = None
    pending: bool = False


@dataclass(frozen=True, kw_only=True)
class TurnStarted:
    """The first input of a native turn, observed by its owning conversation.

    Set first_task only with proof that this was the launch's starting prompt.
    Core decides whether the prompt was a task or a wake message.
    """
    turn: str
    kind: Literal['prompt', 'command']
    ref: str | None
    source: Literal['person', 'harness']
    attempt: str | None = None
    first_task: bool = False


@dataclass(frozen=True, kw_only=True)
class TurnJoined:
    """Additional input whose native turn and origin are known."""
    turn: str
    ref: str | None
    source: Literal['person', 'harness']
    attempt: str | None = None


@dataclass(frozen=True, kw_only=True)
class TurnEnded:
    """A native turn ended, with its last known stored row."""
    turn: str
    kind: Literal['prompt', 'command']
    ref: str | None
    state: Literal['finished', 'interrupted', 'error', 'unknown']


@dataclass(frozen=True, kw_only=True)
class TurnsStored:
    """Bounded metadata for the newly stored rows of one native conversation."""
    through: str
    command_ending: Literal['finished', 'interrupted', 'error'] | None = None
    ending: Literal['finished', 'interrupted', 'error'] | None = None
    attempts: Mapping[str, str] = field(default_factory=dict)
    task: str | None = None
    since: str | None = None
    first: str | None = None
    starting: bool = False
    reload: bool = False


@dataclass(frozen=True, kw_only=True)
class StoredTurnRow:
    """One row on the current history, selected by its position in storage order."""
    position: str
    nearest: str | None
    ref: str | None
    label: str
    anchor: str | None
    typed: bool = False
    names_command: bool = False
    ends_turn: bool = False
    turn_end_state: Literal['finished', 'interrupted', 'error'] | None = None


@dataclass(frozen=True, kw_only=True)
class StoredTurnRange:
    """Proved history rows in the requested range, in history order."""
    through: str
    rows: tuple[StoredTurnRow, ...]
    stale: bool = False


TurnTransition = TurnStarted | TurnJoined | TurnEnded | TurnsStored


@dataclass(frozen=True, kw_only=True)
class TurnProjection:
    """Exact row positions in the validated TranscriptView passed to the adapter."""
    turn_position: str | None = None
    row_position: str | None = None


class TurnEventProvider(Protocol):
    """Optionally project native turn observations within one immutable transcript view."""
    def project_turn_event(self, session: SessionHandle, view: TranscriptView, transition: TurnTransition, *,
                           reader: TranscriptReader | None = None) -> TurnProjection: ...

    def turn_cursor_projection(self, session: SessionHandle, transitions: tuple[TurnTransition, ...], *,
                               reader: TranscriptReader | None = None) -> tuple[TurnCursorProjection, ...] | None: ...

    def transcript_index(self, session: SessionHandle, *, reader: TranscriptReader | None = None) -> bool | None: ...

    def stored_turn_rows(self, session: SessionHandle, after: str | None, through: str | None, *,
                         since: str | None = None, first: str | None = None,
                         reader: TranscriptReader | None = None) -> StoredTurnRange | None: ...


@dataclass(frozen=True, kw_only=True)
class ModelInfo:
    """A model a harness takes, for one provider (api.Model is copied from it field by field)."""
    id: str                          # the ID the harness sends for this provider
    name: str                        # display name
    family: str | None = None        # "opus", "sonnet", "haiku", "fable"
    aliases: tuple = ()              # names that resolve to it for this provider ("sonnet")
    efforts: tuple = ()              # the efforts it takes, low to high; () when it takes none
    default_effort: str | None = None
    inputs: tuple = ('text',)        # "text", plus "image" where it takes images
    context_window: int | None = None
    long_context_window: int | None = None   # with the "[1m]" suffix, where the model supports it
    max_output_tokens: int | None = None
    default: bool = False            # the model the harness uses when none is given, where known
    hidden: bool = False


@dataclass(frozen=True, kw_only=True)
class ModelCatalog:
    models: tuple                    # ModelInfo; only those offered on `provider`
    free_form: bool                  # the harness also takes model IDs it doesn't list
    source: str                      # "table" (kept by mv2) or "native" (asked of the harness)
    version: str | None = None       # "table": the harness version it was taken from
    provider: str | None = None      # Claude: "first-party", "bedrock", "vertex", "foundry", "mantle", ...


@dataclass(frozen=True, kw_only=True)
class ModelCheck:
    ok: bool
    model: str | None = None         # the resolved ID, when it resolves
    effort: str | None = None        # the effort a run would use: the given one when the model takes it, the
                                     # model's default_effort when none was given, None when it takes none
    verified: bool = False           # the model is in the catalog; False when ok only because it is free-form
    reason: str | None = None        # why not ok, or why ok is unverified


class ModelProvider(Protocol):
    """Optional: a harness's models and a model/effort check (observe). `environment` is what a launch would
    get, a variable mapped to None where the launch removes it; the adapter reads only what it needs from it,
    never os.environ."""
    def models(self, *, environment: Mapping[str, str | None]) -> ModelCatalog: ...
    def check_model(self, model: str, *, effort: str | None = None,
                    environment: Mapping[str, str | None]) -> ModelCheck: ...


class ModelNameProvider(Protocol):
    """Optional table labels beyond the catalog's IDs/aliases (observe), never live model observations.

    Include provider-specific spellings when their names are known. The environment selects current table
    aliases, as for ModelProvider; core applies universe display overrides after these names.
    """
    def model_names(self, *, environment: Mapping[str, str | None]) -> Mapping[str, str]: ...


@dataclass(frozen=True, kw_only=True)
class RunText:
    text: str


@dataclass(frozen=True, kw_only=True)
class RunImage:
    media_type: str
    data: bytes


@dataclass(frozen=True, kw_only=True)
class RunMessage:
    role: str
    blocks: tuple[RunText | RunImage, ...]


@dataclass(frozen=True, kw_only=True)
class RunRow:
    format: str
    data: dict


@dataclass(frozen=True, kw_only=True)
class RunRequest:
    messages: tuple['RunRow | RunMessage | NormalizedTurn', ...]
    prompt: str
    system: str
    model: str
    effort: str | None = None
    transport_retries: int | None = None


@dataclass(frozen=True, kw_only=True)
class RunOptions:
    supported: bool
    reason: str = ''
    code: str | None = None  # why not, for an ask that runs through run_once (ASK_CODES), where the harness knows
    images: bool = False
    formats: tuple[str, ...] = ()
    transport_retries: tuple[int, int] | None = None
    normalized_schemas: tuple[int, ...] = ()  # normalized schema versions accepted in RunRequest.messages
    normalized_media: bool = False            # whether normalized history in RunRequest.messages keeps media


@dataclass(frozen=True, kw_only=True)
class RunDirectory:
    """A core-chosen private cwd and UUID, before anything has been written."""
    path: Path
    id: str


@dataclass(frozen=True, kw_only=True)
class RunFile:
    """An exclusively created relative file, below the run cwd or selected harness home."""
    path: str
    content: bytes
    root: Literal['run', 'store'] = 'run'


@dataclass(frozen=True, kw_only=True)
class RunLink:
    """A link inside a disposable tree; its absolute target is borrowed, never opened by core."""
    path: str
    target: str


class RunChannel(Protocol):
    """Bounded JSON frames to a private stdio child. All dialogue decisions stay in the caller."""
    def send(self, frame: dict) -> None: ...
    def receive(self) -> dict: ...


@dataclass(frozen=True, kw_only=True)
class RunOutcome:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True, kw_only=True)
class RunReply:
    text: str
    model: str | None = None
    usage: Mapping[str, int] = field(default_factory=dict)
    cost_usd: float | None = None
    stop: str | None = None
    lost: tuple[str, ...] = ()
    duration: float = 0.0


class RunFailure(ValueError):
    """A classified, bounded native diagnostic; never attach the request or response body."""
    def __init__(self, kind, reason, *, retry_after=None, confirmed=None, usage=None, cost_usd=None,
                 model=None, duration=0.0, code=None):
        self.kind, self.reason = kind, str(reason)[:4096]
        self.code = code  # an ask's refusal code (ASK_CODES), where known; a run's kind is its public outcome
        self.retry_after, self.confirmed = retry_after, confirmed
        self.usage, self.cost_usd, self.model = dict(usage or {}), cost_usd, model
        self.duration = duration
        super().__init__(self.reason)


@dataclass(frozen=True, kw_only=True)
class RunPlan:
    command: CommandSpec
    interpret: Callable[[RunOutcome], RunReply] | None = None
    files: tuple[RunFile, ...] = ()
    dialogue: Callable[[RunChannel], RunReply] | None = None
    disposable: tuple[str, ...] = ()
    links: tuple[RunLink, ...] = ()


class RunProvider(Protocol):
    """Optional one-shot model call: no tools, no saved conversation, no adapter-owned writes or processes."""
    def run_options(self, *, environment: Mapping[str, str | None]) -> RunOptions: ...
    def run_plan(self, request: RunRequest, *, environment: Mapping[str, str | None],
                 run: RunDirectory) -> RunPlan: ...


class PaneDisplay(Protocol):
    """Optional: a live pane's captured text as the dashboard shows it (observe). A pure function of `text`: no
    files, processes or network. It only drops the harness's own chrome (input-box rules, status rows, footer,
    padding) and returns `text` unchanged when it doesn't recognize the screen. Core shows the raw text when the
    result is not an in-order subset of the lines of `text`."""
    def display_pane(self, text: str) -> str: ...
