# Harness operations

Multiverse exposes the same operations to its CLI, importable tools and TUI backend:

| Operation | Contract |
| --- | --- |
| `spawn` | Start a native terminal in the saved workspace with bootstrap, optional initial prompt and model override; apply the mv2 agent name where supported. |
| `kill` / `stop` | Cancel native work, terminate the owned native process, wait for exit, then remove its tmux wrapper; never stop a shared daemon. |
| `resume` | Reopen the exact saved conversation, never the latest or a replacement session; reapply the mv2 agent name where supported. |
| `wake` | Resume a stopped/dormant agent with a message as its interactive starting prompt; no native message API is needed for that prompt. |
| `send` with `steer` | Deliver at the next safe boundary, without aborting shell tools; wake an idle session where supported. |
| `send` with `follow-up` | Deliver as the next turn after current work finishes. |
| `ask` | Answer an isolated side question without adding it to the main conversation. |
| `get_usage` | Return measured context and/or cumulative session usage, or an explicit unavailable/error result. |

`harnesses/types.py` defines `HarnessAdapter`, `SessionHandle`, `Message`, results
and the execution boundary. A handle contains the stable Multiverse agent ID,
provider name, exact native ID/session file, saved workspace, and current launch
ID. Core derives it from authoritative properties/runtime records; it does not
maintain another copy of those records. Spawn/resume return `session` in their
result. `list` reads current core identity, process state and reported status after
asynchronous identity binding; these are not adapter operations.
Native ID can be null while a reported session has not registered; operations
must not guess a recent session. Claude receives an assigned UUID, and resumes it
with `--resume` only once Claude has saved a transcript for it (it writes none before
the first message); a session Claude has no transcript for restarts fresh under
the same UUID with `--session-id`, without replaying its task, and says so in the
resume result (the `resume_notice` hook) and the agent's details, where core keeps
it with the launch's notices (never in `fallback_reason`, which is for a plain
launch's cause). The same hook names a caller's `CLAUDE_CONFIG_DIR` that the resume
ignored for the storage recorded at spawn, as Codex names an ignored `CODEX_HOME`. The note tells
"stopped before its first message" from "the saved conversation is missing"
(Claude deletes transcripts after `cleanupPeriodDays`) by what outlives the
transcript: a message to this session whose receipt the mod wrote, context the
mod reported after the agent last moved to this session, or the session in
Claude's prompt history (`history.jsonl`, which Claude prunes too, so its absence
proves nothing). Only `/exit`, `/clear`, `/compact` or `/model` typed there, or another
name of one, is no conversation, but Claude removes old lines one by one, so an
earlier prompt may be gone. They are ignored only when every line has a time, in order,
the file begins before the conversation did, and mv2's inbox records don't name the
session. The conversation began when the agent was made, if it has the agent's own ID
and every launch, from the first on, recorded the same Claude home and that it carried no
task or message, or with the one
`/clear` that led to it, in that home. Otherwise they count. This changes only the note.
When a launch carrying a wake prompt exits during startup, core
asks `startup_prompt_evidence(session, prompt, since, environment)`: Claude says
True when the session's transcript has a user row with that prompt from the
launch's start on, False when the transcript is missing or complete without one
(the message is then a definite failure that `--retry` resends), and None when it
can't tell (unreadable or damaged rows, a storage folder it can't read, or no aware
start time), which keeps the message uncertain. It reads the launch's own storage:
`session.home`, pinned before the launch started, else the launch environment's
absolute `CLAUDE_CONFIG_DIR` or `HOME`, and never the checking process's, which
could find nothing and wrongly prove the prompt absent. Usage and the context
reading use `session.home` the same way, so a dashboard or CLI running with
another `CLAUDE_CONFIG_DIR` still reads the launch's own transcripts. After a None, core asks the
optional `startup_prompt_evidence_reason` with the same arguments: one line naming
the folder or transcript that can't be read, or the damaged row, and what to fix,
without the command, which core adds. Claude keeps an accepted message only in its in-memory prompt queue until
it reaches the conversation, so one still queued when the process dies is gone. Once
that launch has exited and a later one on the same session has come up idle, core asks
`accepted_message_evidence(session, message_id, text, since, home)`: delivered when the
transcript holds a peer row carrying the message ID (a message sent after an interruption,
or an older mod's mid-turn steer) or a copy of the text from the accept time on
(a steer's `queued_command` row, a follow-up's or an idle steer's user row), lost only
when every transcript that could hold it was read whole without either, else unknown.
For an older record that kept only the body, a body match stays unknown. It never confirms
falsely: each stored copy of a text counts once (by its row uuid, across copies of the
transcript, and once however many paths reach a file), and among the session's acceptances of
the same text (the cohort core passes), an exact receipt first takes its own copy: a prompt or
peer-prompt receipt the copy stored just before it (a peer row that lost its `msg_id` is just text
then), a mid-turn receipt, an older peer row that carries its ID, none. The remaining copies go to the
others oldest first. A receipt that could match more than one copy, a copy without a row uuid, or
a copy left to another identical message makes the answer unknown. So does an identical message the
current live launch accepted that has no receipt yet, since it may still write one for a copy, and
copies of one row uuid that disagree on anything allocation reads (its type, its raw text or
message ID, or its time, an attachment's own when the row has none), whatever order they're read in. Missing reason hooks default to no additional
diagnostic; they cannot change the evidence result.

Messages accepted before the mod wrote receipts have no saved frame to compare,
so `mv2 update`'s one-time pass asks `message_id_evidence(session, message_id, home)`
instead: delivered only when a well-formed row of the session carries the exact
message ID (a row naming another session doesn't count), and unknown otherwise, never lost. A message typed in as a prompt has
no such row and stays unknown; damage elsewhere in the transcript doesn't cancel a
found row, but any copy of that row (by its uuid) that differs does: another kind
of row, a malformed one, or one naming another session.

Core retains the failed launch's exact prompt, start time, conversation identity
and storage context after observing its process exit. `deliver --check` re-asks
the evidence hook with that snapshot, even after another launch or conversation
replaces the current one. True confirms consumption; False makes the message
retryable; None remains uncertain. This path never reconciles the current native
binding or resends input. Older receipts can be qualified from the matching
exited runtime, request and task while those original facts remain available;
missing facts never authorize retry. A new wake clears the preceding snapshot.

Every transcript lookup lists
Claude's folders itself rather than with a glob, which skips unreadable folders
silently. Every reader opens a transcript (and Claude's prompt history)
without waiting, and reads it only if the opened file is a regular file: a FIFO,
device or directory at its name means can't tell, never an empty file. Only a folder that could hold the session counts: Claude names a project
folder after the real path it was launched in, NFC-normalized, with every UTF-16
code unit that isn't an ASCII letter or digit replaced by `-` (past 200 units, the
first 200 plus `-` and a hash). So an unreadable folder blocks when its name,
ignoring case, is the key of the handle's workspace (as recorded or as its real
path) or starts with that key plus `-`, which covers Claude's own worktrees under
the workspace and the hashed long form. Another workspace's unreadable folder is
skipped; with no absolute workspace, every unreadable folder blocks. A dangling
link in such a folder's place, or a folder gone before it was searched, counts as
unreadable, while a link to a real folder is searched through it. The handle's
workspace is the launch's own, so a recheck of a failed wake reads that launch's
folder even after the agent moved on. The
same scan answers core's `session_storage_evidence(session, home)` for each
candidate home of an agent with no recorded storage: present, absent only when
every folder that could hold the transcript was read, or unknown. An absent answer
says `store_read`: false, with a reason naming it, when the conversation store
(`projects/`) doesn't exist, so core counts absence in a recorded home only where
the store was read.
When part of the storage that could hold the session can't be read, resume tries the saved
conversation and usage names the folder, instead of either reading the scan as
proof that nothing is there. Claude takes the bootstrap with `--append-system-prompt` on spawn and on
every resume. Claude Code keeps a conversation's system prompt as recorded at its
first request (`--system-prompt-snapshot`, on by default since 2.1.267), which
would leave a resumed agent with the bootstrap it started with: a plugin's
bootstrap line added or removed since, or a template change, would never reach
it. Resume therefore passes `--system-prompt-snapshot off`, so the current
bootstrap applies; an unchanged one keeps the prompt cache, and a changed one is
cached afresh once. Resuming a Claude agent therefore needs Claude Code 2.1.267
or newer, the first with that flag: the flag is left out where the version is
read and known to be older (an auto launch falling back to plain), but a plain
launch never asks the version, so on an older Claude its resume fails on the
unknown option, which the failed-launch diagnostics show. A Claude harness can
keep Claude's snapshot instead with `"system_prompt_snapshot": "on"` in its
`harness.json` settings (default `"off"`): resume then passes no flag, the
bootstrap applies only to new conversations, and a resumed agent keeps the one it
started with, including bootstrap lines of plugins disabled or removed since.
A `--system-prompt-snapshot` the harness passes itself in `args` or
`resume_args` wins: mv2 then adds none, and never removes it.
Measured on 2.1.301, the flag costs nothing while the bootstrap is unchanged: git
changes, within a session or between stop and resume, do not change the rendered
system prompt. A changed bootstrap re-caches the prompt and the conversation once.
Passing the flag only when the bootstrap changed is not enough, because a later
resume without it returns to the prompt recorded at the first request. Pi owns an
exact session file and its bridge reports its UUID. Codex bridge binds the exact
thread ID and workspace from the native launch reply. Plain Codex uses
prompt-driven `session-bind` with the native `CODEX_THREAD_ID`.

## Ownership and implementation

```
CLI / tools / LocalBackend
          |
    shared orchestration -- identities, inbox, retries, generation locks
          |
    HarnessAdapter operations
          |
    provider-native API / extension, using core execution where needed
```

Each built-in has its own folder under `src/multiverse/harnesses/`:

- `codex/`: launch/resume preferences and native app-server queue/steer protocol.
- `pi/`: launch/resume preferences, interactive TypeScript extension, transcript receipts.
- `claude/`: launch/resume preferences, peer-inbox steering (auto by default) and its Claude mod (`mod/`).
- `legacy/`: lossless compatibility for existing schema-1 local definitions.

`base.py` shares argument rendering and default unsupported operations. Built-ins
do not inherit from the legacy compatibility adapter. Provider-specific settings,
assets and native probe interpretation live in their provider folders. The
registry only resolves the configured implementation. A provider need not inherit
from the rendering base: the contract test uses an independent fourth provider.

Adapters return native results from `send`, `ask` and `get_usage`.
Launch operations return process specifications; core owns actual process/tmux
creation. `spawn(context)` takes launch options; `resume(session, context)` also
takes the exact saved `SessionHandle`. The session supplies the authoritative
agent/native IDs, session file and workspace; launch options cannot override
that identity. `resume()` validates the saved target before returning its command;
core does not create a launch record or start a process if it rejects the target.
The injected executor owns subprocess/RPC deadlines and terminal ownership
checks; the provider interprets native replies. Internal command/RPC plans are
never public send results. There is no new model loop, simulated chat
UI, or fallback that invokes another model to forward a message.

Any adapter with a local queue can report a pause in `queue_state` for the
launch and conversation it owns. The optional `paused_message_ids` names
the mv2 submissions still held. The optional `paused_count` describes the
adapter's local queue. List and inspect read saved delivery records to count
accepted, unconfirmed queued messages in the pause's scope. When present,
`paused_message_ids` limits the count to those submissions. Listing needs
no native queue query and shows a pause only for a positive count.

Core owns universes, agent IDs, launch generations, environment scrubbing,
workspace preservation, processes and tmux. `attach`, `inspect` and process
`kill`/`stop` remain core operations; stop first calls the adapter to cancel work hosted outside the terminal. Reported phase/summary are separate
from observed liveness. The report CLI prints one line (`Reported working.`, or `Reported blocked on NAME.`
when a dependency is named). Only a report whose phase is `done` adds `You have N unread inbox messages.`
when unread inbox messages wait, counted without marking them read. The separate blocked-on reminder names
the dependency with unread inbox messages and directs the agent to `mv2 inbox`. The CLI never echoes the summary or task/properties data; its Python `run()` result
remains the full record. `task` is a compatibility name for the optional initial
prompt, not a scheduler object. It is no longer copied into the status summary.

An adapter can stop initial spawn or resume preparation by raising
`LaunchRefused` with an actionable reason. Core shows that reason before
starting a native service or opening a pane. It releases a refused spawn's
name and saves its task in a private retry file. A refused wake keeps its
message in the delivery ledger as a retryable failure.

### Native service, session and terminal attachment

These are separate identities. `SessionHandle` still identifies the exact
conversation and workspace. Its optional `service` is a `NativeServiceHandle`
with a provider-selected `ServiceIdentity` (provider plus canonical storage or
account scope), an existing endpoint and `lifetime="external"`. Its optional
`attachment` is the current `AttachmentSpec`: where work executes (`terminal`
or `service`), readiness (`process` or validated `binding`), recovery policy,
passive status observation and the legacy session-local mouse preference.
`CommandSpec.mouse` lets any harness request session-scoped tmux mouse mode
directly without declaring an `AttachmentSpec` (which would bypass
`adapter.attachment_ready`). Claude, Pi and legacy adapters keep terminal
execution and their existing registration readiness; their service and
attachment fields default to `None`.

`SharedServiceSpec` describes only idempotent explicit start/reuse. Core has no
service stop or restart operation. Its optional identity is persisted separately
from launch-local sockets and compared on resume; a changed scope is rejected.
Identity excludes daemon PIDs, so a legitimate restart at the same endpoint and
storage scope does not change it. Old specifications without scope still work
but cannot authorize automatic recovery. Codex supplies canonical `CODEX_HOME`
and any selected `CODEX_SQLITE_HOME`; core never guesses a provider's home.

`RpcProxySpec.binds_session=True` declares a validating launch protocol.
`launch_proxy(settings).incoming(reply)` must return a native ID only after
checking exact identity, workspace and effective requested permissions. A
binding-ready attachment stays `starting` until that callback succeeds. Merely
having an RPC proxy does not authorize readiness or recovery. The usual child
startup check and startup-input acceptance still gate readiness. Each fallback carries its own attachment policy and `mouse` flag; automatic
recovery has no fallback. Core applies the effective mouse preference
(`command.mouse` or `command.attachment.mouse`) before runner startup and
records it in the launch request. A late relay fallback computes its effective
mouse preference the same way and applies changes under the launch lock after
checking the exact owned pane; clearing an earlier mv2 mouse override restores
the inherited option (`set-option -u`). Global options and other wrappers are
untouched.

The optional `AttachmentProvider` extension leaves the original adapter protocol
sufficient. `attachment_recovery(session)` defaults to `None`; opted-in providers
return a bounded, read-only `RpcSpec` targeting the saved service endpoint. Its
successful result contains `NativeActivity`, binding the native ID, workspace
and service to explicit status, active-work, wait, queue and background-work
observations. Every work flag must be exactly `False` and status must be `idle`;
unknown, malformed, unsupported or mismatched results fail closed. Core owns the
recent proof, activity invalidation, message and child-process checks, locks,
backoff and pane replacement. Neither a service nor a relay alone opts in.
Adapters never mutate runtime files or tmux. Optional `retained_usage` returns an
existing exact-session measurement; core preserves its timestamp on resume.

Older providers returning an RPC proxy without an attachment declaration are
adapted to `legacy-binding`: work ownership is `unknown`, readiness keeps the
original native-ID/callback gate, and recovery is `unavailable`. Saved requests
missing the new fields retain the same behavior. Startup-input acceptance is
still required. This compatibility policy does not claim effective permission
validation or independent service work. To opt into recovery, a provider must
supply the scoped external service, an explicit service-owned binding attachment,
`RpcProxySpec.binds_session=True`, and the read-only typed activity plan. No
legacy relay inference can authorize automatic recovery.

Native RPC method and handshake names also belong to the provider. A request's
`on_success` tuple contains `RpcNotification` objects for core to send after a
successful response. Codex declares its `initialized` notification there; core
has no implicit handshake and never answers unsolicited native requests.

## Lifecycle paths

`tools/spawn.py` and `tools/resume.py` call `agents.start()`. Spawn creates a new
agent UUID and saves its name, prompt, harness, model and workspace. Resume loads
that record, keeps its workspace and exact native identity, and accepts an
optional model override. Under the agent's `.launch.lock`, core refuses another
launch unless observation says the previous one is stopped or dormant. Unknown
liveness also blocks a duplicate launch.

The adapter first validates and describes its command. Core then records a fresh
launch ID, bootstrap, prompt and request; starts/reuses a shared native service
when required; creates a detached tmux session running `runtime/runner.py`; and tags the
pane with universe, agent and launch IDs. The runner waits up to 15 seconds for
core's `ready` file, scrubs inherited identities, opens any relay, launches the
native child, and owns the relay/status watcher until that child exits. A clean
child exit or requested shutdown records `stopped`; other nonzero exits record
`failed`. Bridged launches
remain `starting` until the native reply validates and binds; plain launches
become `running` when the runner starts the child. Setup failures
retain the failed record and clean up a created terminal/socket directory.
Returning from `spawn` means the launch was registered; it does not mean native
authentication, session binding or the first model turn has finished.

`spawn --wait` and `resume AGENT --wait` opt into a readiness wait after
registration (`--wait-timeout SECONDS`, default 60). Core waits outside the launch
lock so native binding can finish. Every child must first survive a two-second
startup check (`runtime.startup_checked`); plain/legacy launches then require a running child.
A supported plain refusal observer must also settle before readiness: a started screen
proceeds, refusal fails with the native reason, and the bounded window ending without
either proceeds with an explicit unconfirmed-screen notice. Unsupported versions keep
process readiness;
bridge launches also require the exact native ID and delivery readiness. For
Codex, `running` means the relay validated the native reply and effective grants.
Claude/Pi wait for their bridge registration capability. A changed generation is
refused. The usual result carries the latest runtime/session plus `ready` and
`ok`; failures return `error` and CLI exit 1. Timeout also sets `timed_out`, keeps
the launch intact and never retries it. This waits for launch readiness, not
completion of the first model turn. The dashboard remains asynchronous.

If a native child exits during that check or later exits nonzero, core captures
its owned pane before publishing the end state. The child keeps its real TTY;
stdout/stderr are not redirected. The saved tail contains at most 40 lines and
8 KiB of UTF-8 text, with terminal controls removed. It lives in
`launches/<uuid>/output-tail.txt`; `runtime.json` records `output_tail_file` and
a `reason` containing the exit code and tail. A missing, inaccessible or replaced
pane produces an explicit output-unavailable reason instead. `list` (including
JSON), `inspect`, the dashboard inspector and `doctor` retain the diagnostic even
after the wrapper disappears. `--wait` returns it as its error. Explicit shutdown
and clean exits after the startup check do not create failure tails. Readiness
cannot guarantee that a child will not fail later.

`tools/kill.py` and its `stop` alias call the same core shutdown operation.
Core verifies the pane's universe, agent and launch tags under the launch lock,
sets `state=ending`, clears observed status, and enables `remain-on-exit` even
for panes launched by older versions. `LIVE` is then `ending` and `STATUS` is
`-`. Native status callbacks cannot make an ending row appear active again.

The adapter's `stop()` cancels work hosted outside the terminal first. Codex
bridge cancels up to 128 queued submissions on the exact thread, interrupts its
active turn and cleans background terminals. A validated already-unloaded
thread needs no cancellation and is never resumed by kill. A failure retains
a still-running terminal and reports an error. If the child has already exited,
core removes its owned wrapper even when native cancellation fails, recording
`native_cancellation.state=unknown` and a retry diagnostic in runtime and the result.
This does not claim that shared-server work stopped; retry stop once the server
is reachable. Core records unsubmitted startup messages as delivery failures for
`mv2 deliver NAME --retry`. The shared daemon and sibling agents remain running.
Stop also works when the pane is gone: under the same launch lock,
core authorizes native cancellation through the saved endpoint and exact bound
thread, without authorizing any pane operation. Results report cancelled
submissions, interrupt requests and background-terminal cleanup; receipt IDs
remain internal. Local adapters rely on termination of their native process and
report that nothing was running for stopped or dormant sessions.

Core then sends SIGTERM only to the recorded native child after checking its
parent against the owned tmux runner. If it has not exited after ten seconds,
core rechecks ownership and sends SIGKILL, with another five-second exit bound.
The wait polls, so a process that exits sooner is never kept waiting; the ten
seconds let a busy Claude finish writing its transcript instead of being cut off.
No text or control keys are injected into the pane. Core releases the launch
lock while waiting, so the runner's binding and shutdown callbacks can finish.
Every later mutation checks the original launch again; a concurrent replacement
can never be torn down by the older request.

Once the child exits, `LIVE` is `stopped` while the tmux wrapper still exists.
Core removes that owned wrapper with `kill-pane`, then records `dormant`. A
shutdown error leaves diagnostic evidence and any remaining wrapper for retry.
The stopped stage may be brief during automatic teardown. New launches always
set `remain-on-exit` while the runner closes its relay, status watcher and startup
delivery. After a running native child exits, a short-lived core cleanup process
outside the pane takes the launch lock, verifies the exact generation and pane
ownership, detaches only clients viewing that pane, then removes it and records
`dormant`. Detachment precedes removal so tmux cannot switch those clients into
another agent. The runner lets the native CLI handle SIGINT: Ctrl+C that only
interrupts a turn leaves the runner and wrapper alive. A startup exit before the
two-second check retains its wrapper for diagnostics, except SIGINT/exit 130.
Explicit kill retains its existing teardown path. Cleanup failures retain a
retry diagnostic in `runtime.json.wrapper_cleanup` and `error`; use `kill` to
retry. Conversations and saved native IDs survive teardown. This cleanup does
not cancel work in a shared native daemon; use `stop`/`kill` if such work remains.
Absent or foreign panes are dormant for the recorded launch and never authorize
signals or pane control. Observation errors remain unknown.

Resume accepts stopped and dormant agents, preserves their native identity, and
removes a retained owned wrapper before launching a new one. Move/remove also
accept both end states and clear any retained wrapper; alive, ending and unknown
agents remain ineligible. Killing keeps agent records, files and native history.
The dashboard's `K` (Shift+k) opens a confirmation and calls the same kill tool;
`s` is an alias. Lowercase `k` keeps its navigation binding. The footer shows
`K Kill`, while `d` remains available through the help screen. `r` resumes either
end state. Header and group live counts include agents that are ending.

### Codex launch inputs and permissions

The persistent adapter parses the harness argument arrays before rendering
the recipe or the literal session and input operands. Native model and
effort aliases use core's selection before validation and persistence.
Matching workspace and scalar selections collapse to one argument.
`-c` uses Codex's literal dotted paths and TOML values. Explicit developer
instructions compose with the managed bootstrap and accepted plugin text.
Plain launches check the combined, encoded instructions against the
platform's per-argument limit before startup.
Codex's other config keys retain native precedence.

Connected spawn plans map explicit sandbox and approval aliases into the
initial `thread/start`. The reply still has to match the exact workspace
and requested grant settings. Plain launches retain native approval
config such as `untrusted` and granular rules. An automatic bridge
selection uses plain mode and reports why when it cannot carry the
approval policy. An explicit read-only sandbox leaves out mv2's
incompatible writable-folder flag and explains which agent commands
need approval. The narrow startup retry still requires the checked
diagnostic for mv2's own grant.

Check shell environment policy at the tool boundary. The Codex config
reply uses null for unset policy fields. Omit them before applying the
checks and composing the launch policy. Native filtering
applies excludes before the named `set` values, then applies the include
allowlist after those values. The relay preserves the native legacy or
canonical filter representation and restores only launch-scoped identity.
Each mode verifies its own tool identity. Doctor checks the bridge's
selected storage variables along with its agent identity. A filter that
preserves the bridge identity can prevent fallback to plain.

For a shared resume, `thread/read` can report that the exact thread is
currently unloaded. A different client can load it again before the TUI's
`thread/resume`. The resume reply exposes neither effective developer
instructions nor tool config. Codex reports ignored overrides in daemon
tracing, outside the reply. Shared resume keeps the live connection and
records the limit of this verification in the launch notices when the
settings are unchanged, including when mv2's own startup text changes.
Compare the person's and plugins' settings with the last launch for this
agent. Older records use their saved launch request and startup text
when available. If no comparison is possible, report that limit and
still confirm explicitly requested model settings from the native reply.
The connected pass checks the final plugin selection and refuses changes
that the exact conversation cannot confirm, including instructions and
tool settings such as explicit environment removals. A changed setting
that requires confirmation cannot trigger automatic plain fallback.
The initial reply must confirm a changed model or effort and the
requested grants before input. A resume that omits grant overrides
retains the conversation's saved grants. A refusal keeps the earlier
comparison point and any saved wake message. A successful attachment
remains the comparison point after connection loss. A queued wake
requires the bridge. In-terminal navigation requires the owning bridge and
checks the selected conversation and grants.

Codex plans both launch modes with the selected executable version in
`LaunchInfo`. Bridge mode plans in the first pass, including environment
and Codex setting size limits, including contributions that the daemon
may later exclude. It reuses the same callback answers in the connected
pass. The greeting can exclude entries that supply session settings or
instructions. If every entry a plugin supplied is excluded, its launch
contribution is left out too. Admission and conflict decisions from the
first pass still apply. A person override suppresses only the overlapping
config or MCP field. The record contains names and reasons for additions and
omissions. An optional MCP command that cannot connect is a native
connection failure. Invalid configuration and authentication selectors
are handled during planning.

## Shared tools and delivery results

```sh
mv2 spawn --name worker --harness codex
mv2 spawn --name reviewer --prompt 'Review the current diff.'
mv2 resume worker
mv2 send worker --delivery steer <<'EOF'
Consider this now.
Preserve the user's $variables and `backticks` literally.
EOF
mv2 send worker --delivery follow-up <<'EOF'
Next, inspect the tests.
Report any failures with reproduction steps.
EOF
mv2 ask worker --question 'What would this alternative cost?'
mv2 get-usage worker
mv2 list --json
mv2 capabilities --agent worker --probe
```

For multiline messages, use `mv2 send AGENT <<'EOF'` with a quoted delimiter.
No escaping is needed for quotes, apostrophes, dollar signs or backticks in the
body; use a delimiter that does not appear alone on a message line. Piped or
redirected stdin is read automatically when no `--text`, `--file` or `--stdin`
option is supplied. `--stdin` explicitly reads stdin, `--file PATH` reads a file
and `--text` remains available for short messages. Empty messages are rejected;
terminal stdin without a message option fails clearly instead of waiting.

The corresponding Python modules have `run(...)` functions and standalone entry
points, e.g. `python -m multiverse.tools.ask`. They do not import Textual.
`LocalBackend` delegates to the same tools, with no provider-name branches.
Public capabilities are `spawn`, `resume`, `wake`, `stop`, `send_steer`, `send_follow_up`,
`ask`, `get_usage` and `get_delivery`, plus any a plugin adds for its own feature. The `session_name` capability describes
naming during spawn/resume; `rename` is renaming a running session. Claude and Pi pass
`--name` in both modes. A connected Claude also renames a running session: the
adapter sends the mod a command frame for Claude's own `/rename NAME`, under the ID
`executor.command_proof` reserves, so the run's turn is mv2's. Claude runs it at once
when idle, or once its current turn ends. The adapter waits 3 s for the mod's record
of the run: ran is `ok`, refused or failed gives its reason, and none yet is
`unknown`. It removes a record it read; one written after that, which nobody reads,
the mod removes when the session ends (the frame marks the run `transient`). One a
crash leaves goes with the mod's usual pruning of its records. A launch whose mod runs no commands for mv2 renames at its next resume.
Codex bridge calls `thread/name/set` after validating and
binding the launch reply. Its separate `rename` capability uses the same
method on the running, bound bridge's exact thread once the launch's initial
naming request has settled. When live naming is unavailable, the next bridged
launch uses the saved name. Plain Codex has no CLI naming flag.
Legacy manifests report naming unverified. Capabilities describe adapter
support, not confirmation of an individual launch's display name. Support may
depend on configuration and a registered, running native session. Discovery returns supported/unavailable/error plus a reason.

`send` first persists the text, sender, timing and an internal receipt identifier,
then resumes an ended session or calls the running adapter. Its result includes `saved`, `state`, and a delivery
summary without message identifiers. Unavailable or failed native delivery
produces `ok: false` and a nonzero CLI exit while retaining the saved message.
Use recipient-scoped recovery instead of repeating `send`, which creates a new
message.

Steer/follow-up to `stopped` or `dormant` resumes the exact agent, preserving its
workspace, task, native identity and launch preferences. The framed sender line
and text become `LaunchContext.resume_prompt`. Claude appends a positional prompt
to `claude --resume UUID` (never `--print`); Codex appends it after the UUID in
`codex resume`; Pi appends literal text after `--` while reopening its exact
session file. All remain interactive. The `wake` capability is supported by
these adapters in both plain and bridge modes; legacy manifests have no verified
resume-prompt recipe. Dashboard `m` uses the same send path. An inbox-only send can upgrade to follow-up
when the recipient reports blocked on its sender; otherwise it never wakes. A live plain session still
reports native delivery unavailable.

Core records the wake attempt before releasing the runner. Surviving the startup
check becomes `accepted` with `delivery_method: resume_prompt` and consumption
unconfirmed. There is no bridge/mod delivery for this first prompt and no
correlatable native receipt for it. Failure before process startup is retryable;
an early exit after the child starts records the native diagnostic as `unknown`
for `deliver AGENT --check`, because the prompt may already have been consumed;
an interrupted/uncertain attempt is never replayed, including by receipt checks.
The saved task is unchanged; each launch retains its own prompt in `task.md`.

New bridge launches hold subsequent messages durably as `pending`, tied to that
launch. A runner thread waits for exact binding, validated Codex permissions or
Claude/Pi extension registration. For a Codex wake it also observes acceptance
of the TUI's first `turn/start`, so queued input cannot race ahead of its CLI
prompt. It then delivers the batch in saved order. Timing modes still apply
inside the native harness. Send and queue draining take `.send.lock` before
`.launch.lock`; wake releases the latter before calling `start`. Readiness waits
hold neither. Failed startup leaves never-submitted input as definite failures;
`deliver AGENT --check` also detects an abandoned launch queue after a runner
crash. Explicit kill records pending startup messages as delivery failures for
`mv2 deliver NAME --retry`. Messages upgraded from inbox-only return to the inbox.
Recovery never replays accepted or uncertain submissions. Existing runners predating this queue retain
their binding-time refusal until relaunched.

One logical inbox lives in `inbox.jsonl` (immutable messages),
`inbox-state.json` (delivery attempts and receipts), and `inbox.cursor` (the
ordinary read position). These files are core-owned; providers have no mailbox
or retry database.

| Submission state | Meaning |
| --- | --- |
| pending | Saved; no completed submission attempt. |
| submitting | Attempt persisted before native API submission or prompt-bearing process startup; a crash makes acceptance unknown. |
| accepted | Native API accepted, or the resumed interactive process started with its prompt; consumption may remain unconfirmed. |
| failed | Definite rejection or pre-submission failure; explicit retry permitted. |
| launch-only | Final refusal: this launch has no native delivery path. History only; not retried or counted as an open failure. |
| unknown | Submission may have succeeded; never blindly resent, including with `--retry`. |

The immediate tool result `native_queued` maps to accepted. `unavailable` and `error`
map to failed. A typed `launch_only: true` refusal goes to the final launch-only
state unless its receipt says `final: false`, which leaves it retryable. A launch-only
refusal stays in history and does not appear as an unread failed copy. Only old
failed receipts with explicit final proof are normalized to the final state. Supported
stopped-agent wake and failed wake retry stay separate from live delivery.
Transcript confirmation and an answer are independent evidence,
never inferred from acceptance.

```sh
mv2 inbox                         # show unread sender/content blocks and mark them read
mv2 inbox --wait --timeout 30s     # wait for unread inbox messages
mv2 inbox --all --last 20          # recent history, oldest first
mv2 inbox --all --since 2h         # history from the last two hours
mv2 inbox --all --json --after 0   # raw history and delivery evidence, paged for scripts
mv2 send worker --delivery inbox-only <<'EOF'
Later, check the workspace configuration.
EOF
mv2 deliver worker --retry        # retry this recipient's definite failures
mv2 deliver worker --check        # reconcile pending/uncertain deliveries, record accepted receipts
```

The CLI prints one `Message from NAME:` block per unread inbox message,
with its full text and no metadata. Steers and follow-ups whose delivery failed
or was cancelled appear in this view until read or delivered by a retry.
Names are resolved from the sender's agent
record; people appear as `user`, and another universe keeps core's
`(in universe NAME)` wording. An empty page prints `No unread messages.`
Unread pages contain up to 50 messages. The CLI advances the read position only
after output has been written and flushed successfully, while holding the
launch and inbox locks. A failed write or flush leaves the page unread;
concurrent consumers cannot overtake the output. Stale launch callbacks cannot
read or advance the current launch's inbox. Cursor advancement includes skipped
native records and stops at the last complete record in the page.
Python `inbox.run()` still returns and consumes the existing dictionary for
callers such as the dashboard. CLI `--json` preserves that machine output
(sender, text, time and delivery mode on ordinary reads).

`inbox --wait` returns as soon as an unread inbox message is available. It waits
indefinitely unless `--timeout DURATION` is given (seconds, or units `s`, `m`,
`h`, `d`, `w`). It polls file metadata between reads, releases the launch and
inbox locks between checks, and still rejects outdated launches. Native
delivery that is still in progress or accepted does not make an explicit steer
or follow-up unread in the inbox. Timeout exits 1 without advancing the read
position: readable output says `Timed out waiting for unread messages.`; JSON
adds `timed_out: true` and `ok: false`. It can combine with `--peek` and `--json`,
but not history options.

`inbox --peek` returns the same unread page (up to 50 messages) without changing the read position; it cannot be combined with `--all` or `--after`.

`inbox --all` prints the full history, including native messages, without changing
the ordinary read position. `--last N` selects the newest positive N messages,
still printed oldest first; `--since TIME` filters by an ISO timestamp or a
relative duration such as `30m` or `2h` (also `s`, `d` and `w`). Timestamps without
a zone use UTC; undated legacy records do not match time filters. Time filtering
precedes `--last`. Both options require `--all`, and `--last` cannot combine with
cursor paging. `inbox --all --json` retains the raw view, including internal
identifiers and delivery evidence, with 50-message pages; `--last` can select a
larger batch. Page with `--after CURSOR`, which requires `--all --json`.
Reading history does not cancel pending native delivery, so viewing a message
there and later receiving it natively can produce a duplicate.

`--queue-only` is a compatibility alias for `inbox-only`. Native-assigned messages
never also appear in ordinary mailbox reads, including failed/pending submissions.
They remain inspectable through `inbox --all`; no automatic switch to manual
handling occurs. Native delivery presents only the core sender line and text.

`send` and `deliver` print short readable outcomes by default, never the message
body or receipt identifiers. Queued input is described as waiting for a turn;
uncertain input tells the sender to check before resending. Confirmation means
the receipt shows the message in the conversation, not that the agent answered.
`--json` preserves the existing delivery records and exit codes.

`send first,second,third` reads its message source once and processes recipients
in order. Repeated names or aliases of one recipient send only once. An invalid
recipient or definite delivery failure does not prevent later recipients from
receiving the message. Batch JSON contains `recipients` (each original record
plus the recipient name) and `ok`, false if any recipient failed; single-recipient
JSON remains unchanged. An unsaved lookup failure is distinguished from a saved
delivery failure. Empty comma-separated names are rejected before any send.

Per-recipient sends serialize persistence and submission. Urgent messages may
overtake native follow-ups. Existing schema-less logs retain manual semantics
without rewriting their contents. Retired per-message read markers and reply
references are ignored; an existing byte cursor remains the read position.
Existing `native-delivery.json` receipts remain readable for compatibility;
accepted or uncertain old attempts are not replayed. New attempts use inbox state.

`deliver AGENT --retry` selects definite failures; `--check` selects pending,
interrupted or unknown submissions, plus messages the current launch accepted
without a recorded receipt, and queries receipts without submitting. Missing
evidence for an accepted message is reported but is not a failure; a resume
prompt has no receipt to correlate and is skipped.
Both preserve exact native session identity, allow a new launch of that same
session, and refuse a different session. Core persists each attempt before the
native call and merges delivery evidence separately from inbox read position.
Pi supports receipt reconciliation against metadata in its exact transcript and
current in-process acceptance records. Missing evidence remains unknown. Codex
checks up to 100 queued submissions and 20 recent turns using internal client
correlation; absence remains unknown and requires investigation. Accepted
submissions are never automatically resubmitted.

The old `native-status` command remains a tool compatibility shim for usage.
Its status operation (formerly `activity`) reports unavailable and points callers to
`list`; there is no native status query or adapter `observe` operation. Adapters expose
feature methods directly, with no `control`, `native_capabilities`, `probes`, or
`NativeContext` conversion layer. Resume validation is part of `resume()`, not
a separate adapter method. Binding and built-in resume use the shared
`normalize_session_id()` UUID helper; it validates an ID without discovering a
session. Pi additionally checks its exact session-file header, while Codex
checks unsupported profile/directory resume overrides before any native RPC
and verifies supported explicit grants against the native launch reply.

## Configuration and compatibility

New universes retain references and preferences, not copied implementations:

```json
{"schema": 2, "adapter": "pi", "settings": {"inbox_bridge": true}}
```

Codex defaults to automatic bridge selection when `settings.inbox_bridge` is
absent. `true` requires the bridge; `false` always uses plain native argv. `null`
is not an accepted setting. Pi retains its opt-in boolean behavior; Claude, like Codex, takes an unset `inbox_bridge` as auto, `true` as required and `false` as plain.
All three bundled Codex templates leave the setting absent, including development.
Existing explicit settings and live universe files are not rewritten.

At each spawn/resume, auto first describes a bridge launch and a plain fallback
with the same bootstrap, task/prompt, model, saved native identity and preferences.
Core reuses the existing idempotent daemon startup and socket checks; one
bounded, read-only `codex --help` check verifies `--remote`. There is no speculative
thread or second service probe. Before a native child starts, unavailable daemon,
CLI flag, configuration RPC or local relay preparation selects plain.
Bridge-incompatible preferences such as `--no-daemon` or resume profile overrides
also select plain in auto, with a reason. Invalid configuration is still rejected.
Explicit `true` fails with a diagnostic for unavailable preparation, and `false`
does not call daemon startup or bridge checks at all.

`runtime.json.native_mode` records `policy` (`auto`, `required`, `plain`), actual
`mode` (`bridge`, `plain`), and nullable `fallback_reason`. The session handle
carries it too. Capabilities report the selection in the spawn/resume reasons;
naming, native usage and the status watcher follow the actual launch mode. The
inspector displays mode and fallback reason. A runner fallback rewrites its launch
request before starting the child, and `--wait` uses the actual selected mode.
Messages queued during relay preparation stay saved with a retryable delivery
failure if that launch falls back to plain; the plain launch itself can be ready.
Selected native storage is retained across resume, including when switching modes.
No fallback occurs after a native child starts or after a relay has bound a thread:
identity, workspace and effective permission validation failures stay loud. The
shared daemon is never stopped or restarted to repair a launch. A later resume
reevaluates availability, so a plain-started session can return on the bridge.

Codex allows different CLI and daemon versions, because their native update paths
are independent. `runtime.json.native_versions` records the `cli` and `daemon`
versions returned during launch preparation; the session handle carries them too.
Capabilities and the inspector display these recorded versions, highlighting a
difference without blocking spawn/resume. Opening either view does not start a
daemon or poll for version changes. Native CLI support, configuration RPC, exact
thread/workspace binding and effective permission checks still apply. Invalid
version metadata is a preparation error. `SharedServiceSpec.require_matching_versions`
defaults to `true` for other services; the Codex adapter explicitly sets it to
`false`. mv2 never updates or restarts the daemon to align versions.

### Codex 0.163.0 compatibility audit

The CLI flags and bridge were rechecked against **0.163.0**. Live fixtures use
`native_safety.install()`, disposable `CODEX_HOME` directories, disabled native
updates, and local scripted providers or no model turn. They never connect to the
developer's daemon. The plugin native fixtures explicitly accept 0.162.1 and
0.163.0; `CONFIG_VERSION = (0, 159, 3)` and `MCP_VERSION = (0, 162, 1)` remain
minimum support floors, not the last tested version.

The audit generated schemas from the official 0.159.3, 0.162.1 and 0.163.0
binaries with `codex app-server generate-json-schema --experimental --out DIR`
and compared them with descriptions and titles removed. Relative to 0.159.3,
0.163.0 adds 12 schema files and changes 41 existing files; relative to 0.162.1 it
adds five and changes 14. Neither comparison removes a schema file.

| Surface used by mv2 | 0.163.0 finding |
| --- | --- |
| Initialize, status and token-usage notifications | Wire shapes unchanged from 0.159.3, including active wait flags and last/total token breakdowns. |
| Thread start, read, turns/list, naming, queue add/list/start/delete, steer, interrupt and terminal cleanup request parameters | Unchanged from 0.159.3. Resume's top-level parameters are unchanged; nested raw history content types evolved. |
| Thread replies | `thread/read` adds optional `readState`; turn data adds optional `rootTurnId`, `partial_answer` message phase and item/error variants since 0.159.3. mv2 reads only the fields it needs and tolerates these additions. |
| CLI | `--remote unix://PATH`, `--cd`, `--add-dir`, `--model`, sandbox/approval flags, bypass, `-c`, and `resume [SESSION_ID] [PROMPT]` remain available. Sandbox values remain `read-only`, `workspace-write`, `danger-full-access`; approval CLI values remain `on-request`, `never`. |
| Config passed by mv2 | `check_for_update_on_startup`, `developer_instructions`, `shell_environment_policy.exclude/set`, `sandbox_workspace_write`, and `tui.status_line` remain supported. |
| Plugin allowlist | All currently allowed config keys, status-line items/aliases and MCP fields remain valid. The new `daybreak` status item is outside mv2's conservative allowlist; no new plugin key is implicitly authorized. |

The [versioned config schema](https://github.com/openai/codex/blob/rust-v0.163.0/codex-rs/core/config.schema.json)
retains the allowlisted config types and enums and the MCP server config shape.
The [status-line item definitions](https://github.com/openai/codex/blob/rust-v0.163.0/codex-rs/tui/src/bottom_pane/status_line_setup.rs)
retain the existing names and aliases. CLI help and native fixtures cover the
launch flags, resume prompt, environment forwarding, naming, update suppression,
status, usage, queue delivery and effective permissions.

Release notes from [0.160.0](https://github.com/openai/codex/releases/tag/rust-v0.160.0)
through [0.163.0](https://github.com/openai/codex/releases/tag/rust-v0.163.0)
include saved-permission restoration, server model-default preservation,
explicit-feature-only daemon compatibility checks and cold-resume permission
fixes. These do not eliminate mv2's relay transforms:
[remote startup](https://github.com/openai/codex/blob/rust-v0.163.0/codex-rs/tui/src/startup_orchestration.rs)
still rejects `--add-dir` and writable-root config overrides, and
[remote resume construction](https://github.com/openai/codex/blob/rust-v0.163.0/codex-rs/tui/src/app_server_session.rs)
clears sandbox/permission and approval overrides. Bootstrap instructions still
need injection into the thread request. Already-loaded threads can still retain
their existing configuration; the effective-reply checks remain necessary.

Native `/new` and `/clear` request `thread/start`; selecting another conversation
through `/resume` requests `thread/resume` on the existing transport. This follows
the 0.163.0 [slash-command dispatch](https://github.com/openai/codex/blob/rust-v0.163.0/codex-rs/tui/src/chatwidget/slash_dispatch.rs),
[event dispatch](https://github.com/openai/codex/blob/rust-v0.163.0/codex-rs/tui/src/app/event_dispatch.rs)
and [session lifecycle](https://github.com/openai/codex/blob/rust-v0.163.0/codex-rs/tui/src/app/session_lifecycle.rs).
The bridge refuses a second start, a persistent fork or a resume with a different native ID;
it never adopts that conversation. An offline relay regression checks that these
requests cannot reach the daemon, cannot replace the stored binding, and leave
the original connection usable. An isolated 0.163.0 TUI probe also exercised
`/new`, `/clear` and a resume to another native UUID without permission CLI flags:
all displayed the relay refusal, retained the saved UUID and allowed subsequent
native inbox delivery. With explicit launch permission flags, the TUI instead
refuses in-TUI resume during its
[remote permission preflight](https://github.com/openai/codex/blob/rust-v0.163.0/codex-rs/tui/src/app/resume_config.rs),
before reaching the relay. Neither path silently changes mv2's conversation.

### Codex 0.166.0 compatibility audit

This audit compares official tags `rust-v0.164.0` (`6aaac694803004a63c6f393d153c96d22521a6b9`) and `rust-v0.166.0` (`6ff1e1ca3b30fc8b914720681fcf5fe62e95f856`). The [0.165.0](https://github.com/openai/codex/releases/tag/rust-v0.165.0) and [0.166.0](https://github.com/openai/codex/releases/tag/rust-v0.166.0) release notes were read together. The installed 0.166.0 CLI's generated experimental schema matches all 467 official schema files. The comparison adds nine files, removes none and changes 40, including aggregate schemas.

| Surface used by mv2 | Finding |
| --- | --- |
| Initialize, thread start/resume/read/turns/naming, queue operations, steer/interrupt, status, usage and cleanup | Existing request fields remain compatible. Of 44 directly reviewed types, only fork parameters add a field: optional `attachToSource`. mv2's ephemeral `/btw` does not use it. Nested additions include optional item timestamps, additional-context names and error variants; mv2 tolerates them. |
| CLI and release layout | The TUI flag declarations are unchanged. Installed help and private fixtures cover `--remote`, `--cd`, `--add-dir`, model, sandbox/approval, `-c` and exact-ID resume. Canonical CLI and app-server packages also ship the standalone executor; daemon discovery and private startup still work. |
| Config and plugin allowlist | All eight allowed config keys retain their types, as do MCP server configuration, shell environment policy, developer instructions and update suppression. Every allowed status item and alias remains valid. Native additions such as `profile` and `provider` do not expand mv2's allowlist. The existing config and MCP minimum versions stay unchanged. |
| Side conversations and queue control | The private native `/btw` fixture confirms primary-only delivery and receipts while the side runs and after it closes. Queue fixtures confirm FIFO restart, interrupted pause, explicit restart and exact-ID stop/resume. The server queue RPC shapes are unchanged; the new `codex queue --resume` CLI feature is not used by mv2. |
| Startup and live pane | The checked gate includes 0.166.0 alongside 0.163.0 and 0.164.0. Private native refusal and plain-permission fixtures pass, including inline read-only retry. Fourteen labelled 0.166.0 renderer snapshots cover composers, drafts, queues, status and warning footers, plus dialogs, history search and reconnect controls. They are upstream snapshots, not claimed tmux captures. |
| Rollouts and models | A private 0.166.0 rollout preserves provenance, prompt/steer echoes, tool results and interrupted turn endings. It passes the existing reader alongside the retained 0.164.0 capture. Compaction and rollback shapes remain supported. The new approved-prefix metadata also retains the older text marker used by the reader. `scripts/gen_codex_models.py` regenerates the release table, adding GPT-6.1 Terra. |

The [loaded resume branch](https://github.com/openai/codex/blob/6ff1e1ca3b30fc8b914720681fcf5fe62e95f856/codex-rs/app-server/src/request_processors/thread_processor.rs#L4698) still rebuilds a changed configuration only for a direct-input thread with no subscribers, idle status and no running agent, after completed shutdown. Otherwise it rejoins the existing configuration. The cold path waits for its initial history checkpoint and reads stored metadata for nested `thread.cwd`; top-level `cwd` alone is not proof. mv2 keeps its exact nested UUID, workspace and permission checks. The private shared-identity fixture tests subscribed rejoin versus an idle, unsubscribed resume; the timing fixture retains the same thread through resume.

The native default `thread_unload_delay_secs` changed from 1800 to 60 ([config source](https://github.com/openai/codex/blob/6ff1e1ca3b30fc8b914720681fcf5fe62e95f856/codex-rs/core/src/config/mod.rs#L4143)). It remains configurable and depends on inactivity, subscriber state and completed shutdown. A fixed wait or frontend restart does not prove that a thread is unloaded.

Native checks ran on macOS with private homes and daemons, both updaters disabled, and scripted localhost providers or no model turn. They exercised plain and bridge permissions, read-only retry, concurrent daemon startup, recovery, refusal, shared identity, generated plugin configuration, side conversations and queue timing. No user home, shared daemon or login was used. The checked-in rollout and renderer fixtures also run without a Codex binary. Earlier release captures keep their original filenames and provenance.

### Codex 0.167.0 compatibility audit

This audit compares official tags `rust-v0.166.0` (`6ff1e1ca3b30fc8b914720681fcf5fe62e95f856`) and `rust-v0.167.0` (`086ccc833bc9cf01024ad2dd6af7dbd421b6bf9a`), together with the [release notes](https://github.com/openai/codex/releases/tag/rust-v0.167.0). The installed CLI's generated experimental schema matches all 470 official JSON schema files. The export adds three files, removes none and changes 39. The 63 directly used types reach 405 dependency types; six dependency changes are additive.

| Surface used by mv2 | Finding |
| --- | --- |
| Bridge RPCs and permissions | Start, resume, read, queue, steer, interrupt, grants and status shapes remain compatible. The new experimental `thread/guardianReview` mutation remains behind the stale-thread mutation fence. Private probes retain exact nested thread ID and cwd, and unchanged full grants including the outside-workspace agent folder. |
| CLI, config and packaging | Resume and app-server help, permission flags, all eight plugin config allowlist entries, MCP and shell environment policy retain their shapes. Native agent-command help changes and removal of Bazel release artifacts do not change mv2's canonical package paths or daemon discovery. Status item names and aliases remain compatible. |
| Startup and live pane | The ownership-refusal footer now offers command center navigation. The matcher handles its two command-center keys, optional or remapped transcript hint, and platform control labels only for this release. Earlier release matchers are retained. A private native refusal test fails before that correction and passes after. Sixteen labelled renderer snapshots and a private refusal capture cover composers, drafts, queues, warnings, expanded patch approval and dialog controls; snapshots are identified as upstream output, not tmux captures. |
| Waiting prompts | Matched CLI/daemon pairs from either separately checked release qualify; mixed pairs do not. Existing typed decisions, question forms, notes, cancellation, effect matching, review and side-thread routing remain compatible in source and fake-daemon tests. The new `humanCommand` approval requires a fresh human decision, so mv2 lists it as terminal-only; unknown approval kinds also fail closed. Resolution still identifies no winning responder. |
| Ask and one-shot runs | The private native fixture captures empty tool inventories with the same-model trimmed catalog, copied history and the explicit feature recipe. No MCP, hooks, plugins or new instruction discovery is enabled. Both model catalogs regenerate with identical model data and a new version stamp. Auth saves are now atomic, but resolve the `auth.json` symlink target before replacement and lock that target, preserving the private-home login-link contract without reading credentials. |
| Navigation and cleanup | The full private scenario covers new, clear, own-lineage resume, busy and paused-queue refusals, concurrent picker input, historical receipts and history-load failure after RPC success. It preserves the documented RPC/widget boundary, stale-input refusal and normal reattachment. After reattachment, new-thread callbacks retain the exact outside-workspace grant. A separate untouched fresh thread stops safely before its first model input. |
| Rollouts and compression | A private rollout retains prompt provenance, steering, follow-ups, tool results and interrupted turn endings. Its plain and compressed copies produce identical reader facts alongside older captures. Native compression code is unchanged: cold local plain rollouts become zstd streams; readers keep plain-sibling precedence, bounded streaming and concurrent-file proofs. Compaction and rollback controls remain green. |

Native checks used private homes and daemons, disabled updaters and scripted localhost providers, with no user home, shared daemon, login or paid model call. They also cover plain permissions, read-only retry, subscribed versus exclusive resume, plugin configuration, side conversations, queue restart, concurrent daemon startup and recovery. A changed refusal footer was the sole native compatibility failure and is corrected here. Waiting-prompt routing is checked from pinned source and fake peers, without claiming a live approval test. Historical captures retain their original version filenames and provenance. General checked-version metadata does not automatically enable separately gated features on future releases.

### Codex 0.167.1 compatibility audit

This compares official tags `rust-v0.167.0` (`086ccc833bc9cf01024ad2dd6af7dbd421b6bf9a`) and `rust-v0.167.1` (`0a94398fa60c4fac0e7659e4213a0a36e613dd46`). The protocol export and installed CLI's 470 generated schema files match 0.167.0. CLI help, release asset names after version normalization, the plugin config allowlist and its resolved schemas also match. See the [release notes](https://github.com/openai/codex/releases/tag/rust-v0.167.1).

The patch retains hosted web search in the top-level tool list during incremental tool declaration and compaction. Its new incremental mode for regular Bedrock Responses defaults off. mv2's private runs select OpenAI, disable web search and use the trimmed model catalog. Both regenerated catalogs have the same model data and shape.

The TUI renderer and rollout reader inputs retain the 0.167.0 contracts. The startup gate uses the same command-center footer matcher for both patch releases. The checked release's refusal fixture comes from its upstream renderer snapshot. The existing pane, plain and compressed rollout, navigation and waiting-prompt tests cover those contracts. Each version gate names 0.167.1 explicitly, and navigation and prompt answering still require a matching CLI and daemon pair.

### Codex 0.167.2 compatibility audit

This compares official tags `rust-v0.167.1` (`0a94398fa60c4fac0e7659e4213a0a36e613dd46`) and `rust-v0.167.2` (`ce21072c90d32c40af7a55b60b2fb35c84a43a6a`). All 470 installed experimental protocol schemas and five CLI help outputs match the previous checked release. Protocol, app-server, TUI, rollout and model-catalog source files are byte-identical. The existing plugin configuration fields keep their schemas and allowlist. See the [release notes](https://github.com/openai/codex/releases/tag/rust-v0.167.2).

The patch enables incremental declarations for regular GCP Responses through a new GCP-only feature flag. mv2's private runs select OpenAI and keep their existing tool-free recipe. Both regenerated catalogs retain identical model data and shape, changing only their version stamps.

Startup-screen checks, private ask and one-shot runs, native side conversations, navigation, waiting prompts and queued-prompt reporting each name this release explicitly. Older qualified versions remain supported; navigation, prompts and queue reports still require matching checked CLI and daemon releases. The refusal fixture retains its pinned upstream-renderer provenance rather than claiming a terminal capture.

The user-authorized native suite used isolated homes and daemons with scripted localhost providers. Seventeen checks passed in the initial run. A shared-daemon stop check hit a terminal/runner ownership error; the same module passed on clean main and on an unchanged targeted repeat. Ask and tool-free runs, navigation and restored grants, refusals, side conversations, queue continuation, permissions, identity and recovery were covered. The private captured rollout produced identical facts and body reads in plain and compressed form. Prompt and queue version routing also passed their offline fake-peer tests. Linux validation was unavailable because Docker was not running.

### Codex 0.169.0 compatibility audit

This compares official tags `rust-v0.167.2` (`ce21072c90d32c40af7a55b60b2fb35c84a43a6a`) and `rust-v0.169.0` (`d32063f96c2dff1dc96af839b3952abb6acfeda4`). The installed experimental protocol export grows from 470 to 479 schemas: nine are added and 54 change. All five recorded CLI help outputs match. Both model catalogs regenerate from the release's bundled metadata with identical model data and shape, changing only the checked-version stamps. See the [release notes](https://github.com/openai/codex/releases/tag/rust-v0.169.0).

The native queue adds optional Responses API metadata while retaining exact client message IDs, FIFO listing and a maximum page of 100. mv2 continues to ignore bodies and metadata in queue reports, and confirms deliveries only by exact client IDs in the conversation. Thread settings add environments and thread history adds attached-thread lineage. These additions do not grant new permissions or change mv2's exact primary-thread routing. For 0.169.0, navigation requires the exact single-local mapping below when establishing, selecting, reselecting or preserving grants. Earlier checked releases retain their qualified environment boundary. Attached-thread replies cannot establish primary navigation grants.

The private run recipe keeps OpenAI, its trimmed same-model catalog and explicit tool/discovery settings. The native regular-provider incremental tool feature remains provider-specific; the new code-mode host defaults cannot enable code mode when it is disabled. The rollout compression implementation is byte-identical to 0.167.2: plain siblings take precedence, cold files use zstd streams and active writers materialize plain files under native writer locks. Turn-context model remains required and effort optional; observed readings keep the latest primary context, its timestamp and the review exclusions.

Startup screens, native side conversations, waiting prompts, retained asynchronous questions, queue reports, observed model readings, private ask and one-shot runs explicitly admit this release. Navigation additionally requires the single-local mapping and ordinary-root provenance described below. The initial empty-only guard refused normal resolved environments; its failed repeat is retained and is not counted as qualification. Older qualified versions remain supported. Navigation, prompt publication and queue reports still require matching checked CLI and daemon versions; 0.168.0 and future releases are not inferred from this check. The refusal fixture is the pinned upstream renderer snapshot, not a terminal capture.

Eighteen tests in the user-authorized native audit passed using private homes, copied release packages, daemons and localhost scripted providers. They covered tool-free fresh and replayed ask/run input, startup refusals, side routing, queued input, permissions, identity and recovery. That initial candidate also passed navigation before source review exposed the incomplete environment projection; it does not qualify navigation after the corrective guard. The captured rollout has identical facts and body reads in plain and compressed form. Waiting-prompt answering remains source- and fake-peer-qualified; this does not claim a live approval exercise.

The first isolation attempts hit two fixture setup limits: a cleanup guard refused a temporary executable symlink, and an executable-only copy could not start a daemon without its package resources. A byte-verified private copy of the complete installed package resolved both without weakening guards or touching the user's native state. Those failed setup logs are retained separately from the successful checks.

#### Codex 0.169.0 local environment mapping

An ordinary root thread may use exactly one built-in `local` environment, with
explicitly null parent, attachment and fork relations and no feature thread source.
Its cwd and runtime root set must equal the primary workspace and complete grant
envelope. The local ID is reserved by native construction, TOML and registration;
a label or a guessed path is not evidence of local execution. Empty, missing,
multiple, remote and mismatched selections remain unsupported.

`SessionConfiguration::effective_permission_profile` projects the Ready primary
configuration into `ThreadConfigSnapshot`; its sandbox and active profile are
therefore effective primary fields. Public root environment requests construct
`FromThread` configuration. Inherited, attached, fork and feature provenance is
excluded because the wire does not expose Pending/Failed owner readiness.
New and clear explicitly pin the existing environment parameter to the verified
local cwd and roots. Resume retains its saved semantics and must return the same
representable envelope. Notifications only preserve existing matching authority;
selection/root changes invalidate it without widening the ceiling or reviving it.
This is an observed-launch boundary, not a universal native lease.

The isolated native navigation scenario passes this mapping: nine full primary
responses retain the same canonical local selection and five-field grants across
seven recorded transitions, including reattachment. Outside-workspace bind, report
and inbox callbacks succeed after new; untouched fresh-thread stop and private
process cleanup retain their existing checks.


### Codex 0.170.0 compatibility audit

This compares official tags rust-v0.169.0 (d32063f96c2dff1dc96af839b3952abb6acfeda4) and rust-v0.170.0 (29eb79e9866b3262a777fdf8195c1b9e63684c91). All five recorded CLI help outputs match. Both installed experimental exports contain 479 JSON schemas; 27 change. The source export keeps 329 files, with changes mainly in nested moderation display types. The selected plugin configuration schemas and allowlist are unchanged. See the [release notes](https://github.com/openai/codex/releases/tag/rust-v0.170.0).

The model catalogs regenerate from the release metadata with the same public shape and 14 entries. GPT-6.2-Sol and GPT-6.2-Astra are added, GPT-6.2-Sol is the default, and GPT-6.1-Sol's reported window increases to 500,000 tokens. Private catalogs retain the same explicit tool and discovery restrictions. The newly enabled legacy incremental-tool mode is provider-specific; the private OpenAI recipe still advertises no tools, including a fresh request for the new default model and replayed histories.

Permission internals add portable legacy-template conversions, but start/resume and settings responses retain the cwd-aware effective Ready projection. Loaded-resume checks use a diagnostic sandbox label and add an active-turn safeguard; mv2 still validates actual full replies rather than treating that label as authority. The strict singleton built-in local environment, ordinary-root provenance, complete grants and roots, sticky invalidation and launch ceiling remain required for both releases. New/clear pin the known local selection; resume retains its existing request semantics. This does not extend navigation to remote environments, inherited feature threads or opt-in multiple side tabs.

Agent-message moderation display becomes a versioned show/hide/block enum. The question codec does not consume that display field, and native asynchronous question emission still has no moderation. Callback/async IDs, local skip behavior and queue client IDs keep their existing contracts. Stored response items add allocation metadata while their wire IDs remain strings; generated context-window IDs can carry allocation data. Captured private rollout rows and bodies remain equal in plain and compressed form, with no plain file created by reading the compressed copy.

The authorized fixtures used a byte-verified private release package, disposable homes and daemons, and localhost scripted providers. They covered startup/resume, navigation and full local grant envelopes, queue continuation, permissions, side routing, shared identity, recovery, private ask/run and tool-free requests. Exact newer and retained release gates remain explicit; navigation, prompt and queue operations require matched CLI/daemon versions and the verified greeting. Unchecked and mixed pairs stay refused. The refusal fixture is the upstream renderer snapshot, not a tmux capture.

### Codex 0.171.0 compatibility audit

The official 0.170.0 and 0.171.0 tags are `29eb79e9866b` and `ccf9be8cc458`.
The five recorded CLI help outputs match. The installed experimental schema
export goes from 479 to 483 files, with six additions, two removals and 47
changed files. The two bundled catalogs regenerate with only the release stamp
changed. See the [release notes](https://github.com/openai/codex/releases/tag/rust-v0.171.0).

The current-directory update now retains the stored permission profile while
environment and root selection can change. The bridge invalidates cached
navigation grants before forwarding an explicit primary directory override
that cannot be verified against the agent workspace. Even equal cwd and
roots can trigger daemon default selection. The bridge pins the verified local
selection on an owning terminal's turn start when the explicit cwd and roots
and any grant settings match. Other unproven reselections invalidate grants
before forwarding. In-terminal navigation
still requires the owning verified bridge, matching checked releases, an
ordinary root and one built-in local environment with the exact cwd and grant
roots. A settings notification cannot restore invalidated grants. Task mention
search cancellation can be refused by the stale-conversation fence during or
after a switch.

Prompt callbacks, retained async question identities and response formats keep
their existing contracts. MCP registration scope is additive metadata. A late
completion for an older turn cannot settle a newer turn's callback. Exact
primary user-item and client IDs still support durable delivery observations.
The queue's single-page read contract is unchanged. Codex now resolves local
media paths in queued inputs using the thread cwd. mv2 queues text.

Private macOS fixtures used isolated homes and daemons with updates disabled
and localhost scripted providers. The checkout tests covered mixed and
unchecked version refusal, launch and resume, permission and lineage checks,
navigation, side conversations, queue continuation, prompt routing, delivery
observations, rollout reading and private requests with empty tool lists.

### Codex 0.172.0 compatibility audit

The official 0.171.0 and 0.172.0 source pins are `ccf9be8cc458` and
`3d86e43b075a`. All five recorded CLI help outputs match. The installed
experimental export has 483 schemas, of which 32 changed. The two bundled
model catalogs differ only in the release stamp. See the
[release notes](https://github.com/openai/codex/releases/tag/rust-v0.172.0).

The built-in slash command names, aliases and availability while a turn runs
are unchanged. Codex adds argument completion and thread links. The bridge
still requires exact ownership and saved lineage for a conversation switch.
The renderer fixtures cover the idle composer, queued follow-up and status
footer, argument completion, question and approval dialogs, and the
ownership warning.

The 0.172.0 remote terminal leaves runtime workspace roots to the server
and sends null roots with its cwd on ordinary turn start. Even an equal cwd
would otherwise select daemon defaults. For matched 0.172.0 on the owning
terminal, the bridge can carry forward the already verified single local
environment when the request targets the current grant-bound primary and
its cwd and grant overrides agree. Explicit roots still have to match.
Other unproved reselections still invalidate cached navigation grants.
The 0.169.0 through 0.171.0 request checks retain their earlier boundaries.

Local start and resume still return plain absolute paths, the full grant
envelope and the native identity expected by the bridge. The stock terminal's
`/new`, `/clear` and owned `/resume` are tested against a private daemon.
The queue, approval/async response and exact user-item receipt checks retain
their separate matched-version gates. The checks cover the local workspace
and scripted provider; cross-OS workspaces, Bedrock and external services
remain outside this qualification.

### Codex 0.173.0 compatibility audit

The [official release](https://github.com/openai/codex/releases/tag/rust-v0.173.0)
pins source `fcff6f6317b5`. The downloaded arm64 macOS CLI's five help outputs
match 0.172.0. Its experimental export contains 484 schemas, one added and
ten changed. The turn start and steer shapes are unchanged. An omitted
`additionalContext` now keeps native context. An explicit empty map clears
it. mv2 sends no context override. The public model catalog changes only
its release stamp. The private catalog keeps the 0.172.0 stamp used in
copied rollouts.

Built-in slash names, aliases and turn and side availability are unchanged.
The dispatch refactor shares argument range calculation. The startup
ownership warning and six existing renderer snapshots are byte-identical.
The live-pane parser keeps the full screen when a customized status line
does not prove the composer. 0.173.0 adds alignment options to native custom
status lines. The plugin status-line allowlist still describes ordinary
named items.

The waiting-prompt callback and resolution shapes, user-item IDs, queue
list and model and effort context retain their existing contracts. The
offline fixtures check their independently gated 0.173.0 paths. A mixed
or unreadable version pair still cannot authorize a matched-version
operation. The bridge launch checks use synthetic native replies. On
resume, Codex now replays pending prompts in the background. A successful
`turn/start` reply can arrive first and establish normal mode. Codex
rejects that request during review, leaving an unverified mode and any
replayed prompt terminal-only.

0.173.0 still sends the remote TUI's cwd with null roots on ordinary turn
start. The owning terminal can pin the already verified local selection under
the same exact grant checks as 0.172.0. The isolated navigation fixture checks
the pin and the grants, lineage, callbacks and receipts through `/new`,
`/clear` and owned `/resume`. Private ask and one-shot fixtures check fresh
and replayed requests with zero tool declarations using synthetic login data.
The private model catalog keeps the same entries with the 0.173.0 stamp.

Codex enables MCP connection sharing by default and can enforce refreshed
Guardian requirements on running threads. Live MCP sharing, external
approval services and daemon recovery remain outside this check.

### Codex 0.174.0 compatibility audit

The [official release](https://github.com/openai/codex/releases/tag/rust-v0.174.0)
pins source `2d42293d1d32`. The downloaded arm64 macOS CLI's experimental
export contains 487 schemas, three added and 37 changed. The new schemas
describe account voice settings. Turn start and steer requests, settings
notifications and queue list, add and start requests keep their fields.
Thread, queue-start, turn and item replies gain optional image metadata
and moderation details. mv2's user-item and grant readers use the same fields.
Host dynamic tool results and realtime voice settings changed outside the
requests mv2 makes.

The CLI adds `--cloud` and `--env`. mv2 keeps its local launch boundary and
refuses both in a harness definition. App-server help adds `--startup-oauth`,
which mv2's local daemon recipe does not use. The launch, sandbox, tool
environment and update-check options mv2 passes still have the same shapes.
The MCP schema adds an HTTP header helper environment allowlist outside mv2's
plugin fields. The TUI can choose reasoning summaries in `/config`. A
sampling record can now carry a model name, while mv2's observed model and
effort still come from the primary `turn_context` row. The bundled model
catalog is byte-identical upstream, and the public catalog changes only its
release stamp.

The seven retained upstream snapshots are byte-identical. The new
`/status` modal stays visible in the dashboard. The live renderer can add
two solid rules around the composer. The dashboard trims them when the
matching pair and footer identify a composer. Plain startup also requires
the visible cursor on the initialized composer. The completed-turn marker
can appear above the final reply in the new turn-details view.

Native `/archive` works within a temporary side conversation by returning
to the parent and using the existing interrupt and unsubscribe requests.
Saved side chats, Cloud sessions and reconnect behavior are outside this
check. The remote TUI still sends an explicit cwd with null runtime roots
on ordinary turn start. The isolated macOS checks covered matching CLI and
daemon launches, plain and connected wakes, and `/new`, `/clear` and
`/resume` with the existing verified local selection and grants. The FIFO
fixture uses terminal bracketed paste so Codex's 120 ms suppression of
Enter after a burst of keystrokes cannot keep its input in the draft.
The private model catalog changes only its release stamp. The isolated
one-shot fixture used a local provider and synthetic file login to verify
empty tool inventories for fresh and copied-history requests.

### Codex 0.177.4 compatibility audit

The [official release](https://github.com/openai/codex/releases/tag/rust-v0.177.4) pins source `50c90d2e9294`. The arm64 macOS package matches the GitHub asset digest and the installed CLI binary. The experimental app-server export contains 495 schemas. It adds eight schemas without removing any. The additions cover temporary directories, voice settings, environment attachment, turn metadata and text previews.

Codex marks `-c` (`--config`) deprecated and restricts it to a fixed list of legacy keys. The keys in mv2's launch, plugin and private-run recipes still work. A harness or plugin override that passes a newer key through `-c` can make Codex refuse to start. Codex also removes the old `cloud` and `apply` subcommands.

The checked response fields still carry the complete local permission projection. A normal TUI turn sends null cwd, runtime workspace roots and environments. App-server inherits the thread's existing selection when all three are null. Native `/new`, `/clear` and `/resume` still prove their exact local environment, roots and grants before mv2 commits the selection.

The generated catalog adds GPT-6.3-Astra with audio input metadata and the Persistent effort. The bundled catalog selects it by default. Both mv2 templates select GPT-6.2-Sol explicitly. Silicon23's Astra label points to GPT-6.3-Astra. The live pane recognizes the `persistent` footer label, and isolated captures cover the bordered composer and ownership refusal.

The isolated macOS matrix checked the shared daemon, plain and bridged wakes, grant preservation, recovery, in-terminal switches and temporary `/btw`. The stale-view case uses bracketed paste to submit the shell draft after entering shell mode. The permission fixture waits for the existing wake receipt to settle and checks the replacement pane after the retry notice. The private-run probe captured zero tools for both copied history and a fresh GPT-6.3-Astra request at low effort.

The native queue can delete an exact entry by its submission ID before dispatch. The queue probe observed successful deletion, a false result on repeat, and normal draining of the remaining entries. mv2 uses deletion for explicit stop. Focus holds mv2 delivery and an already queued native follow-up can still start. The TUI adds the feature-gated `/dot` command. Its dispatcher registers built-ins and built-in service tier commands. Skills and plugins can expose skill mentions, and the stock TUI has no per-launch custom slash registration for `/multiverse` or catalog names.

mv2 still uses accepted legacy overrides for plain startup instructions, tool
environment restoration and shell policy, reasoning effort, granular approvals
and workspace permissions, startup update checks, other TUI settings, and plugin
settings that need to reach the frontend. Named profiles read from your existing
Codex home. The private runner's app-server accepts its configuration overrides
on 0.177.4. A version check must requalify any of these paths if Codex rejects a
needed key, changes which layer wins, or restricts app-server overrides.

### Codex 0.180.0 compatibility audit

The [official release](https://github.com/openai/codex/releases/tag/rust-v0.180.0) pins source `cc8ab2ea5654`. The macOS arm64 package matches the published asset digest and the installed binary. The bundled model source is byte-identical to 0.177.4. It changes no models, efforts or template choices.

The isolated bridge checks passed shared startup and resume, idle recovery, steering, queued delivery and FIFO continuation. The connected spawn check confirmed that the relay sends plugin MCP settings with explicit overrides applied. Its argument list carries no duplicate MCP config for matching 0.177.4 or 0.180.0 clients and daemons. Plain fallback retains its complete MCP config.

Plain resume in 0.180.0 checks each `--add-dir` against the saved thread's local runtime workspace roots before sending input. The tested plain wake exited when an mv2 agent path failed that check. The captured remote TUI picker sent `thread/resume` with a null `cwd`. In the pinned `tui/src/app_server_session.rs`, Navigate, PreserveExistingThread and Reconnect construct the same request fields. The request failed mv2's workspace check. The pinned `core/src/config/mod.rs` defaults eligible OpenAI workspace-write sessions with on-request approvals to `auto_review`. The mapper refuses those settings because it can carry the `user` reviewer only. Explicit `/new` and `/clear` passed with the `user` reviewer and verified grants.

Paired waiting-prompt schemas retain the same wire types. The 0.180.0 native fixture checks command approval and cancellation, typed blocking answers and retained asynchronous answers. A sandbox retry retains the command item ID and requests a distinct approval callback. The relay refuses an answer to the settled callback.

Paired startup captures confirm the existing ownership refusal, folder-access prompt and read-only retry. The 0.180.0 startup reader recognizes the bordered composer. A wrapped footer leaves readiness unconfirmed.

The full-access `/btw` fixture completed the side turn and kept messages, usage and status on the primary. A workspace-write fixture failed the TUI's fork permission or directory check. The relay checks the fork shape and ownership on every release and forwards native failures back to the side chat.

The `-c` switch remains deprecated. The frozen list drops `features.incremental_tools_legacy_gcp`. The direct stdio app-server now validates legacy keys. Only Boolean feature overrides on the default Unix listener retain the compatibility exemption. The existing private-run keys pass validation. This release also sends an authenticated feature-gate bootstrap request even with analytics exposure logging off. The 0.180.0 private runner disables `statsig_gates`. Its isolated fixture verifies that each turn sends only its Responses request and declares zero tools. The planned binary release must match the private server greeting.

The native rollout probe confirmed the same rewind and fork history-base contract, including forks from the inherited prefix of a rewound thread. Turn pages gained an `itemsRevision` field. Default image records remain inline. The experimental `rollout_image_blobs` setting writes image references and placeholder media in the rollout. Private native replay refuses copied rows with external images to avoid sending the placeholder.

Codex adds `/persistent` and allows some settings and navigation actions while a turn is running. mv2 still requires an idle primary and empty queue for a conversation switch. The built-in dispatcher has no per-launch custom slash registration. Native queue deletion targets one submission ID. Interruption pauses queue drainage, and focus holds mv2 delivery.

### Codex shared daemon

`SharedServiceSpec.cwd` optionally selects the service startup directory; other
services retain the launch workspace when it is absent. Codex selects the OS
user's home directory for daemon startup and CLI checks. The native terminal and
thread still use the saved agent workspace, and `CODEX_HOME` still selects native
storage. Workspace-relative executable paths resolve before changing directory.
This keeps a shared daemon usable after its originating worktree or temporary
universe is removed.

Codex also owns a separate `pid-update-loop` process. Restarting only the daemon
does not necessarily replace an existing updater. When diagnosing repeated
shutdowns, inspect both PID records under `CODEX_HOME/app-server-daemon`, each
process's executable and working directory, and the managed package's `current`
link. A stranded 0.159.3 updater was observed forcing hourly restarts of an
already-0.160.0 daemon after its original temporary working directory was deleted.
The native updater selects a forced restart when the managed executable differs
from its own running executable
([native update decision](https://github.com/openai/codex/blob/rust-v0.159.3/codex-rs/app-server-daemon/src/update_loop.rs#L412)).
Explicit recovery can replace just the verified stale updater, then use native
`daemon start` from a persistent directory to reuse the server and start the
current updater; verify that the daemon PID remains unchanged. mv2 does not
signal or replace native updater processes automatically.

Native tests use isolated Codex homes with
`app-server-daemon/settings.json` setting `updater.autoUpdateEnabled=false` and
top-level `check_for_update_on_startup=false` in `config.toml`. The subprocess
guard rejects native execution without either setting, as well as access to the
default native home/socket. `isolated_home(..., config=...)` writes fixture
configuration together with the TUI setting, so provider configuration cannot
overwrite it accidentally. Tests seed a newer cached release and enable checks
in a trusted project override: an unmodified remote TUI shows the update notice,
while mv2's launch argument suppresses it on promptless resume. Disabling the daemon updater
prevents disposable tests from leaving scheduled helpers behind; daemon stop alone
does not stop the updater. The TUI setting separately suppresses update checks and
interactive update prompts in Codex 0.159.3 and 0.160.0.

Before releasing the native child, core enables tmux's session-scoped `mouse`
option when the prepared `CommandSpec` sets `mouse=True` or its `AttachmentSpec`
sets `mouse=True` (honouring saved Codex requests and letting adapters without an
`AttachmentSpec` opt in without altering readiness). For Codex wrappers on every
spawn and resume, including custom profiles and both plain and bridge modes,
Codex 0.160.0 lets wheel events scroll the TUI transcript rather than recall
composer history. Global tmux options, root key bindings, alternate-screen
behavior and other sessions are unchanged; legacy schema-1 definitions keep
their existing behavior.
Already-running Codex terminals need a resume to pick up the setting. An
isolated real-TUI test injects wheel events through an attached PTY and verifies
native transcript scrolling, an unchanged composer, and no tmux copy mode on
plain spawn and bridge spawn/resume.

The Codex adapter adds `-c check_for_update_on_startup=false` before `--` on
spawn and resume, including wake prompts, plain mode, bridge mode and plain
fallbacks. This suppresses unattended startup update dialogs and banners even if
the user's configuration enables them. Remote TUI mode honors this local setting;
the relay does not move it into the thread request like `developer_instructions`.
If the applicable `args`, `spawn_args` or `resume_args` already sets that key with
`-c` or `--config`, its value is retained and no default is added. Both separated
and joined forms (such as `--config=check_for_update_on_startup=true`) are recognized.
Prompt text after `--` is never treated as configuration.

Users can explicitly restore native update prompts with
`["-c", "check_for_update_on_startup=true"]` in `settings.args`, or just one
mode's argument list. With that opt-in, ordinary resumes and promptless spawns
can wait for terminal input before binding; a bridge stays `starting` and
`--wait` can time out. Native configuration files and the shared daemon's
separate automatic-update policy are unchanged.

A daemon already running from a deleted directory cannot be repaired by reusing
its socket. Codex 0.159.3 returns `config/read` error -32603, `failed to resolve
feature override precedence: No such file or directory`, even when the requested
workspace exists. The adapter retains this error and adds a restart command with
the configured executable and exact `CODEX_HOME`, from the user's home directory.
Run it explicitly only when other Codex work is idle, then retry resume. Required
bridge mode still fails; auto still records the reason and selects plain. mv2
never restarts the daemon on its own. A disposable native-daemon regression test
removes the original workspace and verifies that configuration reads still work.

Shared preferences are `executable`, `model`, `args`, `spawn_args`, `resume_args`,
`unset_env` and `env`. Codex, Pi and Claude additionally support `inbox_bridge`, and Claude also supports `system_prompt_snapshot` (see the Claude section). Native flags,
models, permissions and workspaces are preserved. Inherited `MV2_*`,
`CODEX_THREAD_ID` and `CLAUDECODE` identities are scrubbed before child execution,
and so is an inherited `CLAUDE_CODE_CHILD_SESSION` (Claude Code sets it for its own
tool subprocesses, and a Claude that inherits it saves no transcript), and a
parent Claude's `CLAUDE_CODE_SSE_PORT` (its IDE connection) and
`CLAUDE_CODE_MESSAGING_SOCKET` and `CLAUDE_CODE_MESSAGING_TOKEN` (its inbox and
its secret), which an agent spawned from inside Claude inherits, and since Claude
Code 2.1.328 `CLAUDE_CODE_LAUNCHED_BY_SESSION_IDS` and `CLAUDE_CODE_CHILD_NOTES_DIR`
(the sessions that launched it, which a Claude records itself as derived from,
and their notes folder), and the `CLAUDE_CODE_PROJECT_DIR_NAME` and
`CLAUDE_CODE_SCRATCHPAD_DIR` a host may set for the parent: with
`CLAUDE_CONFIG_DIR` set, the first moves a Claude's transcripts to
`projects/<name>/`, where mv2 would no longer find the agent's, and the second is
the parent's scratchpad. Also its `CLAUDE_CODE_CHROME_MCP_ORG_DENIED` (that its
organization denied the Chrome tools), and since 2.1.330 the
`CLAUDE_CODE_STARTER_MAY_HOLD_CONNECTOR_FILE` Claude sets for its own tool shells
when its host holds connector downloads, with two more such marks of the session that
started a Claude (`CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS`,
`CLAUDE_CODE_STARTER_SAVES_NOTHING`; Claude 2.1.337 reads them only beside
`CLAUDE_CODE_CHILD_SESSION`, so on their own they do nothing), and since 2.1.332
`CLAUDE_CODE_BRIDGE_CHILD_HELD_TO_AUTO` (Remote Control's hold on a session it
starts: any permission mode but auto is dropped, so an agent spawned from inside
such a session would lose its harness's mode), beside `CLAUDE_PID` and `CLAUDE_EFFORT`.
Claude itself removes the identity names when it starts a fresh Claude, but keeps
the project-folder name and scratchpad. Also removed is what Claude's background-session
host gives a session, which Claude removes for a fresh Claude too: its credential
(`CLAUDE_BG_SESSION_CREDENTIAL`, `CLAUDE_BG_AUTH_SNAPSHOT_PATH`), the pipes its
tokens come through (five `*_FILE_DESCRIPTOR` names; an inherited
pipe number means nothing in an agent's pane), and its permission rules, memory
toggles and gateway routing (`CLAUDE_BG_SESSION_PERMISSION_RULES`,
`CLAUDE_BG_MEMORY_TOGGLED_OFF`, `CLAUDE_BG_AUTO_MEMORY_OFF`,
`CLAUDE_BG_GATEWAY_WITHHELD`, `CLAUDE_BG_GATEWAY_ROUTED`). The plugin folders and
claude.ai Project a person names (`CLAUDE_CODE_PLUGIN_DIRS`,
`CLAUDE_CODE_ATTRIBUTION_PROJECT`) pass through, although Claude removes them for a
fresh Claude: they are the person's own choice for their sessions. A harness that
sets one in `env` keeps its value.
Bundled defaults also unset `NO_COLOR`: the tmux server keeps the environment of
whatever first started it, often an agent's tool shell, and agent panes are
interactive terminals. Setting `unset_env` replaces this list, which opts back in.

`env` maps variable names to string values that every spawn and resume of the
harness starts with, replacing any inherited value:

```json
{"schema": 2, "adapter": "claude", "settings": {
  "env": {"IS_SANDBOX": "1"},
  "args": ["--dangerously-skip-permissions"]
}}
```

The agent's pane otherwise inherits the tmux server's environment, which is fixed
when that server starts, so `env` is the way to give one harness, in one universe,
its own variables. A name in `env` is no longer removed by the default `unset_env`
list (`NO_COLOR`, for example); naming it in an explicit `unset_env` as well is an
error. Names are `[A-Za-z_][A-Za-z0-9_]*`. mv2 rejects names it manages for every
launch (`MV2_*`, `PATH`, `HOME`, `CODEX_THREAD_ID`, `CLAUDECODE`) and those it reads
itself to find a harness's sessions (`CODEX_HOME` and `CODEX_SQLITE_HOME` for Codex,
`CLAUDE_CONFIG_DIR` for Claude); set those in the environment mv2 runs in. Variables
an adapter sets for its bridge, such as Claude's `CLAUDE_CODE_ENABLE_FUNCTION_HOOKS`,
take precedence. Codex bridge tools run in the shared daemon rather than the
terminal process, so the relay forwards harness and plugin variables in the
session RPC config's `shell_environment_policy.set`. These values do not appear
on argv. Plain Codex tools inherit them from the process under Codex's own
`shell_environment_policy`; explicit native filtering still applies. Normal
exclusive idle resume applies the requested tool environment. Codex can retain
old config when rejoining a thread that is still subscribed or active; mv2 never
forces an unload or service restart to change it. Plugin MCP servers receive
only their declared `env` and `env_vars`; bridge MCP entries cannot reference
launch IDs or attachment/tmux sockets. Stable references do not implicitly
authorize a helper as the conversation's shell: plugins keep their explicit API
permissions (see [the Codex plugin contract](plugins.md#codex)).
Claude's compaction builder runs with the same variables, except those it always
scrubs. Values remain plain text in `harness.json` and each launch's
`request.json`, including its RPC settings.
Schema-1 manifests accept the same `env` object.
No adapter changes installed native configuration. The Claude bridge reads only the
inbox key Claude publishes for its own launch's socket; no other credentials are read.

Existing schema-1 manifests, custom bootstrap and assets remain authoritative;
there is no automatic rewrite or migration. Compare source defaults and transfer
all local preferences before opting into schema 2. Retain schema 1 for custom
behavior schema 2 cannot express. Existing universes are never overwritten.

Codex bridge mode uses the shared native daemon for the current OS user and
`CODEX_HOME`. Spawn/resume invokes `codex app-server daemon start`, reads its JSON
socket address, and connects the native TUI through a private launch relay to that
socket using `--remote unix://...`. Concurrent
monitors use Codex's native startup lock; there is no native app-server process per agent, project,
or dashboard. Opening/closing a dashboard does not start/stop the daemon. Core
never invokes daemon stop, restart, bootstrap, install or update. Codex's own
configured daemon update policy remains authoritative. Codex 0.159.2 can install
its daemon package from the installed CLI during native startup, including a
Homebrew CLI. A CLI/daemon version difference is reported, while actual protocol
checks decide whether the bridge is usable. Codex owns daemon
persistence and native history. No Multiverse-specific Codex home is created.

The selected Codex home is saved for exact resume even if another monitor has a
different environment. Agent workspace, model and initial permissions remain
per-thread. The shared server must not inherit an agent identity: startup scrubs
`MV2_*`, native parent IDs and configured exclusions. Before terminal launch the
adapter reads native effective environment exclusions, preserves them, adds
identity exclusions, and supplies only agent-stable tool identity through the
session RPC. The terminal/runner retains its strict launch identity and private
relay; neither is copied into the conversation. Native configuration files are
never rewritten.
Other daemon process environment (provider credentials, proxies and environment
used by integrations) remains shared; it does not change to match each monitor.
Different process-level environments require separately configured native homes.

Exact thread ID/workspace are checked before queueing or steering. Urgent busy
input uses `turn/steer` with `expectedTurnId`; normal/idle input uses
`thread/queue/add`. A racing busy steer is never converted to a fresh turn.
Codex can leave automatic queue draining paused after an interrupt. The owning
terminal relay publishes interrupt intent before forwarding it, and records
exact-primary turn starts and completions. The relay writes only queue state
on this path. Plugin journal recovery and transcript reads run separately
from that write. An interrupted completion labels the
queue paused; a newer start clears it. The public API flattens several abort
reasons, so this label never blocks Codex's own native draining. Old-turn and
side-thread events cannot change the primary's state.

Only a new steer or follow-up submitted by mv2 authorizes an explicit restart.
Core durably claims that message ID under delivery locks and exposes the claim
to that send invocation only. Ordinary handles strip it; receipt checks,
retries, inbox-only messages and idle polling cannot reuse it. After accepting
new idle input, the adapter uses queue/start without an item ID, so the native
FIFO head runs even if an older item came from another client. A busy race or
lost acceptance never retries that start or resubmits text. The returned head's
turn is separate from the new tail's receipt.

Pause state survives an attachment-only resume of the exact conversation. A new
message waking a paused bridge resumes without an interactive prompt, waits for
binding, then queues through normal startup delivery. Thus it cannot jump ahead
of older accepted input. Failed startup leaves it saved for an explicit retry.
Default kill still cancels native queued work, and delivery checks report those
messages as cancelled. There is no background idle queue starter.
Approvals remain unanswered by the delivery client. Core bounds transport
requests, frames and deadlines. Explicit sandbox/approval flags in `args` or
`resume_args` are applied and verified on bridge resume as described above;
without them, native TUI permission fields pass through unchanged. Unsupported
profile/directory resume overrides are diagnosed, never silently removed. Whole-table `shell_environment_policy`
CLI overrides are rejected in bridge mode; individual keys remain supported.
Codex 0.159.2 rejects `--add-dir` with `--remote` and drops the
`developer_instructions` CLI override from remote thread requests. The adapter
therefore returns an optional `RpcProxySpec` in its `CommandSpec`.
A command candidate may also carry `notices`, a tuple of presentation strings.
A plain fallback carries its own notices, independently of the bridge candidate;
these strings never change permissions or launch selection. Core sanitizes and
records only the selected candidate's notices in the launch request and runtime.
Spawn, resume, readiness waits and message wakes return them in text and JSON.
A runner-selected fallback replaces the discarded candidate's notices before
starting the child, preserving independent saved-storage notices; inspect also
shows these notes when an asynchronous fallback happened after the CLI returned. Core serializes
it in the launch request, creates a private 0700 socket directory, and starts the
relay in the runner before starting the TUI. The provider supplies pure request
and reply interpretation; core owns WebSocket connections, backpressure, size
limits, error recording, exact session binding and cleanup.
Interactive relay messages have a separate 64 MiB limit and a two-frame receive
queue: native resume replies include conversation history and can exceed the
1 MiB default used for small control RPCs. A control plan can request a larger
receive budget through `RpcSpec.max_response_bytes`, capped at 64 MiB with a
two-frame queue. Codex receipt reads use this budget for full history and queued
input; turn-count pagination cannot bound the size of one tool result or message.
Outgoing control requests retain their 1 MiB cap. Oversized incoming messages
still close the connection with a runtime diagnostic and never authorize a resend.

An adapter may supply `for_connection(connection_id, owns_primary)` to give each
relay connection a protocol view. The owner callback reads current ownership;
request correlation belongs to the view, while the adapter may share validated
primary binding state. Core uses that view for request/reply transforms, binding,
refusal and usage observations, and post-bind naming. Its optional `closed()`
hook discards only local memory and runs once even if the upstream connection
fails. Cleanup errors do not change the primary launch's health. Adapters without
this hook retain their existing shared protocol behavior.

A view can raise `LocalProtocolError` to reject one frame without invoking
binding, naming, refusal, usage or launch-error callbacks. It supplies a correlated
string or integer request ID and an explicit reply destination: client for client
requests or native responses, upstream for native server requests. Core checks
the frame's ID and direction before replying; a missing ID means drop, and an
uncorrelated frame or notification gets no fabricated response. Ordinary primary
validation and transport failures keep their existing diagnostics and loss rules.

The relay adds the bootstrap to the TUI's initial `thread/start` or exact `thread/resume`
requests, preserving existing developer instructions. Initial writable roots from
mv2, user arguments and native configuration are combined in the thread request,
so external state directories remain supported without the rejected CLI flag.
Resume applies and verifies explicit sandbox/approval grants when configured.
Other traffic, including approvals,
passes through to the native TUI. A malformed launch request gets an explicit
RPC error and a runtime diagnostic; it is never forwarded without its bootstrap.
The relay records the exact thread ID/workspace from the matching native reply
before passing it to the TUI, so bridge launches do not rely on prompt-driven
`session-bind`. It then names the exact thread after the mv2 agent using a separate
initialized control connection to the upstream server (`thread/name/set`, at most
two requests and three seconds). This also reapplies the name on resume. Naming
errors or timeouts are recorded in `runtime.json` without failing the terminal
launch; unrelated TUI requests, native notifications and approvals retain their
own connection. Existing saved launch requests without a name remain usable.
Switching or persistently forking into a different thread requires a separate
Multiverse launch. The relay closes with the launch and never restarts the shared
daemon. Relay loss stays sticky for that launch; the qualified idle-recovery worker described below can create a fresh launch. Plain launches have no relay. The development
template, like base and testing, uses auto; existing unset profiles also try the bridge on their next launch.

Native `/btw` is an exception for temporary forks. Only the bound terminal's
connection may fork its exact primary into one ephemeral side conversation.
The view keeps the pending fork, side ID and bounded request correlation in
memory until unsubscribe or connection close. It never publishes a side binding,
name, usage, refusal, status, inbox or delivery record. Returning to the exact
primary does not repeat the startup grants, bootstrap or naming. Side input and
host requests retain Codex's normal tools and permissions; there is no execution
isolation, and the side can run mv2 commands as the user. Primary send, receipt and
queue-continuation RPCs still address only the saved primary ID. A native side
error is forwarded locally without failing the primary. The relay validates the fork
request and reply on every version. Side resume and persistent forks remain unavailable. Codex `ask` uses the [private tool-free copy provider](transcript-protocols.md#codex).

The runner records `native_relay.state=ready` after binding. Loss of the bound
TUI's relay connection (or an upstream connection failure before binding) records
`native_relay.state=lost`, with a reason, transport detail and timestamp. A live
agent then shows `STATUS disconnected` in list and the dashboard; the inspector
shows recovery guidance. Secondary-client failures and optional naming errors do
not mark a healthy primary connection lost. An ordinary terminal exit still
briefly produces `LIVE stopped` and `STATUS -`, then automatically detaches
its clients and removes the wrapper (`LIVE dormant`).

Relay loss is sticky for that launch. New sends fail before submission and stay
saved for explicit retry; `--wait` returns failure immediately. Already accepted
messages are never replayed automatically. Exact-thread receipt checks and native
cancellation remain available independently of the relay. Kill the launch, then
resume its saved conversation; if the launch never bound a thread, kill it and
spawn again. Native work may survive a disconnected TUI. The relay never restarts
the daemon or reconnects to conceal a broken terminal session.

### One Codex conversation, one agent

Codex bridge shell calls use the persisted `codex-agent-v1` identity policy,
not the terminal launch ID. The native tool environment contains a stable mode,
universe, full agent UUID, directory, CLI/Python paths and pinned native storage.
`CODEX_THREAD_ID` must match the saved native binding. Missing or mismatched
proof is an error, never an operator fallback. `MV2_LAUNCH_ID` and launch-private
control/tmux addresses are absent. The attachment's `--remote` relay remains
private to that launch; there is no stable raw-native relay. Each new launch requests
`MV2_CLI`, `MV2_PYTHON`, `MV2_SOURCE` and `PATH` from the launching mv2 installation. The
requested map is kept in that launch's `request.json.agent_environment` and the
agent's latest `properties.json.agent_environment`; it is not an attestation of
the environment in an already-loaded shared conversation. Executable paths are
not part of actor authority. A shared native conversation can retain its old
tools while another client remains attached; close those clients, then use a
normal mv2 kill/resume to reload it after moving an installation.

Before a manual resume or completed stop, mv2 waits for the previous launch's
owned relay, status, recovery and startup roles to close. A bounded cleanup
failure remains visible and blocks handover. Per-launch cleanup and connection
records contain role, endpoint and timing metadata, never conversation content;
outside clients and the native daemon are left running. Each role and connection
records its owner's PID and UTC process start once, so PID reuse and unreaped
zombies do not block a handover. Older records use their post-creation timestamp
(or a recorded terminal exit) to rule out later processes; launch start time is
not such proof. Unclaimed recovery roles expire after 60 seconds. Unknown process
identities still block with the PID, command, start time and record path so the
operator can inspect the cause; no cleanup check signals an unrelated process.

`report` (including `status`) and every `inbox` form address that one agent;
`send` records its stable sender identity, including cross-universe sends. These
calls remain valid when an attachment stops, fails or is replaced. Reports use
last-writer-wins semantics; the inbox has one cursor. `inbox --wait` follows
ordinary attachment replacement but rejects a changed binding, native scope,
identity policy or removed agent. Agent calls never clear a launch refusal or
publish native status/usage. Management and delivery commands remain available,
with their exact target launch, pane, native service, permissions and receipt
checks unchanged.

Runner binding/runtime updates and raw attachment control remain launch-strict.
New bridge bootstrap does not ask the model to bind a session. In stable agent
mode, `session-bind` can only verify the identical already-bound native UUID,
without changing properties, timestamps, runtime or events. It cannot establish
or replace a binding. Plain-mode registration retains its existing strict
launch callback. An adapter's optional `allow_recorded_launch(session)` hook
can permit core's retained bridge proof for data callbacks when the mode marker
is absent. It defaults false and must return exactly true; the current adapter
policy must match the saved policy. Core never substitutes a current launch ID
or redirects an old relay. See [upgrade identity proof](shared-conversations.md#upgrade-running-codex-bridge-agents).

A native competing writer is different from same-server sharing. Codex 0.163.0
can return `-32600` with `already has an active writer`; plain TUI shows
`This conversation is open in another app`. The adapter preserves that native
cause as the launch error in list, inspect, wait and send. Plain recognition is
limited to the actual active native refusal widget in an owned visible pane,
with its controls and hidden cursor, at the tested version; quoted history is
not a refusal. Same-server successful rejoin is never labelled in use.

The plain startup observer runs only for a supported native layout, with a
55-second observation window from the launch's start. The default 60-second
readiness wait leaves a five-second margin beyond observation; explicit wait
timeouts are unchanged. At the observation bound, an unrecognized screen
(including an unanswered trust prompt) falls back to process readiness with a
notice instead of blocking the launch. The readiness waiter can settle this
bound while a pane query is still in flight. The observer discards frames
completed after the bound; expiry and refusal publication serialize on the
runtime lock, so a late frame cannot reclassify an unverified startup. It stops sooner after validated
bridge binding, a recognized ordinary composer, native refusal, relay loss or launch exit. Unsupported versions
perform no pane polling; later TUI navigation is outside this startup observer.

Agent data callbacks (`report` and `inbox`) validate the selected properties and
actor or current-launch proof independently of harness configuration. A damaged
harness name or configuration cannot block those callbacks; all other identity
fields still require valid records. Reporting itself does not need runtime data
for its optional event metadata. Launch, terminal and delivery operations retain
their full record validation.

### Startup prompts

An adapter may provide `launch_prompt(evidence) -> dict | None` beside the startup hooks: given the same owned-pane
snapshot, it names a prompt the person must answer before the native session starts, as `{"title", "detail"}`
(printable text, at most 120 and 500 characters; core refuses anything else). Such a prompt never fails the launch.
Core records it in the runtime as `startup_prompt`, with status `waiting` while the harness has reported no status
of its own in this launch (a harness report is never overwritten), and keeps watching past the startup window while
it shows, at a slower pace; a wait that reaches the window meanwhile leaves the observation open. `launch_started`
returning true clears it and settles startup, and the harness's own status takes over. A harness plugin's first
report (Claude's bridge) also retires it, since a plugin reports only from a started session, and the screen can't
record one after that. While one is recorded the launch isn't ready, so startup delivery and the ready event wait too. `--wait` ends at
once at a startup prompt, as ok and not ready; `mv2 spawn` and `mv2 resume` without `--wait` wait up to 10 seconds
for the screen to show the harness started or a startup prompt, and only for an adapter with the hook. Each pass of
that short wait checks the pane, so a pane gone or dead says the launch didn't start, and it names a prompt only from
a record read after a check found the pane alive. The check is read-only, one tmux query of a server it can prove and
never the recovery lock; it gets only the time left, and a server that doesn't answer holds one query at a time. A
query still running for another launch on the same server is waited on, never used, since it may predate this
launch's pane. Raw screen text never leaves the observer.

Claude implements both hooks from its screen (`harnesses/claude/screen.py`), since its plugin can't report these:
Claude runs a plugin's calls only once a session has started. A startup prompt is a selection list (one row marked
`❯`) with an "enter to confirm" footer (capitalized before Claude 2.1.341) and no input box, named by the first line
under the rule that opens the block ending in that footer (output above it, another section of the screen, never names it): the folder-trust
question ("Accessing workspace", with the folder, titled "Trust this folder?" from 2.1.358), its variant for a folder
whose settings declare hooks, the `--add-dir` question ("Adding a new directory"), and from 2.1.358 "Claude in Chrome
extension detected". Claude asks that one where Chrome has its extension, after folder trust, at a new session and a
resume alike, in every permission mode but bypass, until it is answered once on the machine; `--no-chrome` skips it
(run on 2.1.358). A dialog inside a session (a tool's approval, a question, `/model`)
has another footer, and the plugin reports those itself. Claude has started once its input box shows: a rule, a row
starting `❯` (or `!` in shell mode), and another rule within a draft's rows.

### Successful plain startup observation

An adapter may provide `launch_started(evidence) -> bool` beside its refusal
classifier. Both receive the same current owned-pane snapshot: actual CLI
version, visible text, cursor visibility and integer cursor coordinates. Core
checks refusal first. Only an exact `True` from the startup hook confirms the
additional plain startup condition and ends observation. All process and liveness
readiness checks still apply; screen evidence never establishes a binding,
changes permissions or clears a refusal. If neither classifier settles the screen
within the startup window, process readiness applies with a notice. For tested Codex 0.163.0, the active empty ordinary composer with its
configured status content or legacy context-percentage footer is startup evidence;
the status content need not contain a separator. The exact placeholder may be
clipped using the owned pane's measured width (at least 24 columns). Startup's
hint-only footer and deferred-submission hint are not success evidence. No Codex
config file is read for this classification. The real loading composer is not. Later
navigation after that success is no longer classified as a launch failure.
Unknown layouts retain the bounded startup window and existing relay-loss exit.

The native refusal remains latched for that launch, even if pressing R later
succeeds in Codex. Use `mv2 kill NAME --attachment-only` to end mv2's refused
frontend and await its owned cleanup, then explicitly resume through mv2 to ask
Codex again. This attachment-only exit must
not cancel the conversation's running work; `kill`/`stop` retains its distinct
explicit conversation-wide cancellation semantics. Definitely unsubmitted core startup
messages can fail with the native cause, but a plain frontend's retained wake
prompt may still submit on R: its acceptance stays uncertain until evidence or
frontend exit resolves it. Accepted/uncertain prompts are never replayed.

### Automatic recovery of idle Codex terminals

While a bound bridge is running and idle, the runner keeps a read-only proof for the exact thread and saved workspace, including its latest turn, native queue and background-terminal inventory. Observed activity invalidates it; a proof older than 15 seconds cannot authorize recovery. Startup messages and uncertain submissions prevent recovery. A normal terminal exit never triggers recovery.

On primary relay loss, a qualified launch schedules a detached worker. Transport failures retain a five-check bound against the existing endpoint, with delays of 0, 1, 2, 4 and 8 seconds. Codex restores previously loaded conversations asynchronously after a daemon restart. If a read validates the exact saved thread and workspace but reports `notLoaded`, recovery checks `thread/loaded/list` (including pagination) and reads the exact thread again. Only a fresh, validated `notLoaded` result permits up to 60 seconds of read-only waiting from the first pending observation; it is never treated as idle. If Codex does not restore the conversation within that bound, recovery skips with “Codex did not restore this conversation after its restart”. Once loaded, the same thread must pass the full qualification: idle with no active turn, approval/input wait, queue entries, background terminals or local frontend child processes, followed by a final exact-thread recheck. Unsupported, malformed, busy, unknown or mismatched observations fail closed immediately. Qualification never resumes, subscribes to or starts a conversation. The worker never invokes daemon start, stop, restart or update and never submits, cancels or replays a message. Sessions that cannot qualify retain sticky disconnection and manual recovery guidance.

When qualified, the worker terminates only the owned idle TUI, waits for its runner to exit, and respawns the same dead, tagged pane with a new launch generation. Attached viewers remain in that pane; the TUI redraws its saved conversation, but unsent composer drafts are not recoverable. Normal resume checks the saved workspace, exact native identity and effective requested permissions before accepting new input; automatic recovery cannot downgrade to plain mode. The wrapper status bar is refreshed and the original timestamp of last-known context is retained. A concurrent manual stop or resume cancels the old worker.

`runtime.json.auto_recovery` records checking, restarting, resuming, reconnected, skipped, failed or cancelled, with a reason and attempt count. `automatic_restarts` keeps the last five restart events and their original/new launch identities; no more than two automatic restarts are allowed in five minutes. Failure stops with a visible diagnostic instead of a restart loop. Successful recovery appears as a note in `mv2 list`, `inspect` and `doctor`; doctor reports failures/disconnections as problems and successful recovery separately in `notes`. Receipts remain unchanged. Existing launches without `attachment` and `native_service` runtime records remain ineligible; an explicit resume acquires this runner and its declarations.

Codex bridge context usage comes from the TUI connection's native
`thread/tokenUsage/updated` notifications. The adapter interprets only the exact
thread after its launch reply has validated the ID and workspace; the core relay
passes every frame to the TUI and publishes observations through the runner's
existing runtime update path. No extra subscription or thread resume is performed.
`runtime.json` stores `usage.context` (`tokens`, optional `window` and `percent`),
the native session ID, source and `reported_at`. The adapter's `get_usage` exposes
the reading only for the current launch handle and its exact native thread.
The last reading remains available with its original timestamp after
disconnection or launch end. Resume carries that same thread's newest valid
measurement into `runtime.json.last_usage`, including repeated resumes and
fallback to plain mode. The dashboard keeps showing the count and labels it
`(last known)` in the inspector until a fresh native notification replaces it,
including Codex's resume usage replay. This is retained measurement, not an
estimate. A changed thread ID never inherits another thread's count.

Codex usage keeps a bounded observation cache separate from transcript row indexes. Unchanged rollout stamps reuse the saved result without opening the rollout, including empty observations and failures read from a stable copy. Plain growth verifies the complete prior prefix in fixed-size chunks, then parses only the appended complete lines; rewrites and changed compressed copies are rescanned. Inconsistent copies never supply an observed model.

For a large growing conversation, the dashboard shows the configured model and effort until mv2 verifies the current rollout. The first check waits too. Each process budgets full checks at 64 MiB per minute per thread, so a single 262 MB rollout takes about four minutes and a 1 GiB rollout takes about sixteen.

If the conversation grows during the check, the attempt still counts. The saved context count stays visible. Plugins receive `None` for the observed model, effort and timestamp until verification succeeds. Small checks run immediately, and a cached unchanged rollout needs no file read.

Context tokens are `tokenUsage.last.totalTokens`, not the cumulative `total`:
cached input and reasoning output are already included and are not added again.
The window is native `modelContextWindow`; a missing window stays unknown.
The percentage matches Codex 0.159.2's native TUI: subtract its 12,000-token
baseline from the used count and window, clamp and round the remaining percentage,
then report 100 minus that value as used. Thus the percentage can differ from
raw tokens divided by window. Compaction may reduce the count. Until this thread
has a saved measurement, usage displays N/A; a measured zero is zero.
Plain Codex can display a saved bridge reading but cannot refresh it.
Cumulative usage, cost and rate-limit reporting remain unavailable in this adapter.

Explicit `kill` (or `stop`) holds the recipient's launch lock during native cancellation, deletes its pending native
queue entries, interrupts its exact active turn and cleans its native background
terminals before closing its terminal. Confirmed queue cancellations are recorded
by message ID in the core inbox and cannot be replayed with `deliver --retry`.
Native cancellation is bounded to 128 queued submissions; errors leave a running
terminal attached with a diagnostic. An already-stopped wrapper can still be
removed, with native cancellation reported as unconfirmed. Cancellation requires a bound native session ID and a
reachable server. Closing a terminal by other means only disconnects its client
and can leave native work running. Closing a dashboard or detaching tmux never
calls native stop.

The per-launch runner owns a passive status watcher for bridge launches. Once
an exact native session ID is bound, the Codex adapter describes an initialize
and metadata-only `thread/read` exchange and interprets the snapshot and
`thread/status/changed` notifications. Core owns the connection and writes status
through the launch-checked runtime update path. Status notifications are broadcast
by app-server, so the watcher filters by the exact bound thread ID; it never calls
`thread/resume` to subscribe to turn/item events or reload a thread. The initial
read checks both thread ID and saved workspace before accepting observations.
`active` with no flags maps to `working`; `waitingOnApproval` or
`waitingOnUserInput` maps to `waiting`; `idle` maps to `idle`. Other states,
unbound sessions, watcher transport/protocol failures and plain launches remain `unknown`.
The separate primary-relay loss described above overrides that observation with
`disconnected` while the native process is alive.
The watcher never answers approvals or questions. It closes when the terminal
launch ends and clears its observation on disconnection; it never restarts the
daemon or reconnects automatically. Existing running launches need an explicit
stop/resume to acquire the new runner; status is detected, never agent-reported.

A daemon crash can interrupt every thread it hosts. Status reads and sends to a
live agent never restart it. Qualified idle-terminal recovery reuses only the existing endpoint as described above. Explicit resume, including message-triggered wake
of a stopped/dormant agent, may start the daemon and reloads saved history, not
old live processes/PTYs. One shared
daemon also shares resource pressure and a version upgrade's impact. SSH use is
local to the remote host: run Multiverse and Codex there. Cross-host routing and
shared-filesystem distributed ownership are not implemented. Existing standalone
live sessions are not killed/migrated automatically, and native session IDs must
not be independently adopted by two universes.

Pi's opt-in extension retains the native interactive terminal. It listens on a
core-assigned private Unix socket and receives actual messages with exact native
session and launch IDs. `sendMessage` uses the saved `steer`/`followUp` mode.
There are no polling timers or inbox reads in the extension.
Native acceptance is deduplicated in process; a bounded exact-transcript reader
recognizes receipt metadata in `custom_message.details.ids` across launches.
Pi converts only custom-message content into model input; details stay out of
that input ([native conversion](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/messages.ts)). Socket loss leaves acceptance unknown.
Core owns the private socket directory lifecycle. Pi's separate headless RPC mode
is not substituted for its interactive terminal.

Core frames each message for its recipient: `Message from <sender>:`, with
` (in universe <name>)` when the sender is in another universe, then the text.
Every provider sends `Message.framed` as the message content. Receipt identifiers
remain separate: Codex uses `clientUserMessageId`, Pi persists custom-message
details, and the Claude mod removes its transport tag before presenting text.

### Codex waiting prompt detail

Use the portable `display` fields for a prompt's title, subject and lines.
Codex keeps its own request fields in `detail`. Their names and shapes are
specific to Codex.

| Prompt | Codex detail |
| --- | --- |
| Command approval | `command` and `reason` supply the command and purpose in `display`. `networkApprovalContext` can supply a host. `cwd`, `parsedCmd`, `kind` and `availableDecisions` describe the native request. |
| File change approval | `changes` has `path`, `kind` and `diff` for each change. `display` shows paths and the request's `reason`. |
| Permission grant | `permissions` holds the native grant profile. `display` shows its network and filesystem scopes, path and glob access, and reason. |
| Callback question | `questions` holds the native question fields. `isBlocking` describes the terminal countdown. Read the portable `questions` field for the choices. |
| Retained question | `question` holds the native title. The portable `questions` field supplies its options. |
| MCP approval or form | `serverName`, `message`, `mode`, `requestedSchema`, `environmentId` and `_meta` come from the native request. `display` shows the requesting server or tool and its message, or the host for a URL request. |

The callback detail can include routing fields such as `threadId`, `turnId`,
`itemId` and `approvalId`. A terminal-only placeholder carries
`terminal_only` and may carry `truncated` when a size bound was reached.
The bounded display fields and choice meanings use a separate presentation
budget from the native prompt and answer.

The portable permission `request` uses the same scoped snapshot and keeps
the full command and cwd, each exact file diff and known action or move
destination, and the native permission profile. An MCP tool approval
includes the server, tool name and `_meta.tool_params` when supplied.
A network approval's host stays in the Codex detail. The catalog derives
the request from the saved offer at read time, with a separate budget.
An answerable permission whose request cannot be projected carries the
whole-request marker.
Requests outside the native detail limit stay terminal-only.

The owning terminal can stop a command even when the offered choices omit stop.
Codex reports a known terminal decision with its meaning when the listing has
no matching choice. Strict review, external setup, user verification and
terminal-only MCP form submission use their own short labels. A recognized
form submission reports choice `submit`, meaning `other` and short label
“Submit form”. A callback that leaves the action ambiguous produces a result
with no choice. Verification proofs and terminal-only form contents stay out
of the result.

### Claude: a terminal-hosted bridge

Claude fits the service, session and attachment model above with one piece
missing on purpose: there is no service.

| Part | Claude |
| --- | --- |
| Native service | None. Core never sees a `SharedServiceSpec`, `native_service` or `rpc_proxy` for Claude: nothing is started, reused or reconnected to. |
| Exact session | The assigned UUID (`--session-id`, later `--resume`). A session never used has no saved conversation and restarts under the same ID. |
| Terminal attachment | The `claude` process in the agent's tmux pane; it does the work (`work_owner` is `terminal`). Claude declares no `AttachmentSpec`, so core starts no recovery worker, status observer or mouse preference for it. |
| Bridge | `--plugin-dir` (the `multiverse` mod), `--settings` and `--messaging-socket-path`: a `unix-lines` inbox hosted by the Claude process. It carries delivery, receipts, `ask`, status and usage reports, `/multiverse`, the status line and compaction. |

The bridge is part of the Claude process, not a service beside it. When the
process ends, the mod and its inbox end with it, so there is nothing external to
reconnect a replacement terminal to, and Claude never takes part in automatic
attachment recovery (`recovery_unavailable` reports that it declared none).
Restarting the same conversation from its transcript, with `mv2 resume` or a
message to a stopped agent, is an ordinary resume. This differs from Codex, whose
shared app-server outlives its terminal. Neither is a general model: a bridge says
what an integration can do, a service says where work lives.

A listing reconciles each row once and passes those same properties and runtime
records to usage measurement. Direct usage calls still reconcile independently.
Connection diagnostics retain their own process identity check; there is no
process-wide identity cache between reads.

Claude's own `/restart` (offered once a newer Claude Code is installed) runs the
new version in the same process, with a command line Claude rebuilds from the
session. Seen on 2.1.302, it keeps `--resume`, `--settings`, every
`--plugin-dir`, the model, the effort, `--append-system-prompt` and the
environment, and turns `--dangerously-skip-permissions` into the session's
permission mode and allowed tools; it drops `--messaging-socket-path`, `--name`
and `--add-dir` (mv2 passes the agent's folder in `--settings`, which it keeps). Claude then listens on its own default socket
(`/tmp/cc-socks/<pid>.sock`, listed in `~/.claude/sessions/<pid>.json`) and
publishes the key for that path, while the mod and its status and usage reports
keep working. mv2's own socket then has no key, so the adapter follows Claude to
that socket: it reads `~/.claude/sessions/<pid>.json` for the agent's process and
uses its `messagingSocketPath` and key only when the file belongs to that exact
process: the start the runner recorded when it started Claude is the pid's start
now (so a reused pid fails), the file's `procStart` is that start in Claude's own
format (field 22 of `/proc/<pid>/stat`, in clock ticks since boot, on Linux;
`ps -o lstart=` in UTC on macOS), the process isn't a zombie, and the file's
`sessionId` is the agent's session. Only a running launch with a sessions file is
checked, so a listing runs no process query for stopped agents. For a running
one, each check costs one `ps` on macOS, and on Linux a `/proc` read plus one
`ps` once the file matches.
When it cannot follow (the file is another process's, or the launch was recorded
before mv2 kept the start time), `mv2 list`, `inspect` and `send` say "Claude
relaunched itself (/restart) without mv2's inbox; restart the agent". Restarting
the agent through mv2 (stop, then resume) brings all of mv2's flags back,
including `--name`.

`/clear` keeps the process but moves it to a new session ID, and Claude's inbox
drops a message addressed to another session. mv2 follows the move. With the
bridge, the mod reports the new ID when the cleared session starts, but only
once Claude's process file names it: Claude starts that write before the hook
runs without waiting for it, so the mod waits up to 5 s and reports nothing if
the file never changes. Core also reads that file for the exact process
(`observed_binding`, evidence `claude-process-file`) before it lists, measures,
sends to or resumes an agent, so a launch without the bridge follows a `/clear`
too. A report that names another session than the process file shows is
refused. Core then rebinds the agent and records the move in its session history
([session lineage](session-lineage.md)). Messages, usage and resume go to the new session;
the old conversation stays on disk as an earlier generation. A `/resume` typed in the
session, or a fork, moves the same process to another conversation, and the mod
reports it as it does a `/clear`, with its own reason: Claude raises `SessionStart`
with source `resume` for it, and no `session.start`.

The pieces keep to their own side of the boundary:

- **Adapter** (`harnesses/claude/__init__.py`): launch flags, the inbox socket,
  the peer-token format, the `<<MV2>>` tag, the registered bridge id (`BRIDGE`,
  `claude-mod-v4`), receipts, `ask`, `mv2 slash`, waiting prompts, capabilities and readiness. Everything about
  a launch's bridge comes from one pure `Bridge` view (`launched`, `registered`,
  `ready`, `reason`), so capabilities, `send`, `ask` and readiness cannot disagree.
- **Mod** (`mod/`): hooks inside Claude. It reports itself once running
  (`runtime_update --bridge`) and reports status; nothing in it touches tmux.
- **Core**: `write_lines` transport, locks, runtime files, readiness polling and
  tmux. It has no Claude-specific type or name checks; a bridge id is data the
  integration reports.

Readiness has no `AttachmentSpec`: the optional `attachment_ready` hook answers
it. A launch with no inbox (plain, or an auto fallback) is ready once its process
runs. A bridged launch is ready when the mod has registered exactly `BRIDGE` for
this launch, so `spawn --wait` returns, and `send`, `ask` and receipts become
available, only then. Registration compares the exact constant: a well-formed id
reported for another integration (for example `pi-socket-v1`, or an unknown
`other-bridge-v1`) never makes a Claude launch ready or deliverable. The hook
reads only the session record, never the other capabilities (building them reads
`compaction.json`), because core asks on every readiness poll.

Status is whatever the mod reports and is never overwritten: core runs no
observer for Claude and produces no `NativeActivity` for it. A launch that fell
back to plain says so in its `native_mode`, its capabilities and `mv2 inspect`.
A plain launch (`inbox_bridge` false, or an auto launch Claude Code is too old
for) is launch-only by design: `send` and `ask` return `unavailable` with
`{"launch_only": true}` and `This agent is launch-only: REASON`, so core advises
no restart, which could not connect it. A bridged launch whose mod has not
registered carries no flag. With no agent (`mv2 capabilities --harness`), the
adapter answers for the harness's launches: launch-only for `false`, and for auto
or `true` the bridge, checked against the installed version only with `--probe`,
since reading it runs `claude`.

Claude bridge mode steers through the session's own peer inbox. `inbox_bridge` unset is auto: the bridge is used unless the installed
Claude Code is older than 2.1.333 (the first whose plugins can put a prompt into the running turn, as the mod submits every steer; a version that cannot be read does not count), in which case the
launch is plain and `native_mode.fallback_reason` says why. `true` makes that case an error and `false` never loads the mod. Each launch
passes `--messaging-socket-path` (the core-assigned private socket),
`--plugin-dir` for the source-owned `multiverse` mod, `--settings` with
`crossSessionInbound: accept` (Claude otherwise holds peer messages for approval
when the session skips permission prompts) and `CLAUDE_CODE_ENABLE_FUNCTION_HOOKS=1`
(mods are early access).

The built-in Claude adapter gives every launch, bridge or plain, the agent's own
folder as an extra working directory for permissions (the workspace stays the
current directory) through `--settings`, as `permissions.additionalDirectories`.
It is not `--add-dir`: since Claude Code 2.1.330 that flag stops the launch at an
"Adding a new directory" dialog when the folder is under no folder the person
trusts, because Claude then also loads the folder's own skills, commands and
agents. The setting grants only access to the files, needs no dialog and trusts
nothing on the person's behalf. A harness with its own launch recipe (schema 1)
passes exactly the flags its recipe names.

`claude/launch.py` reads the definition's flags as Claude's own parser does, from
the unexpanded `args` and mode arguments, with Claude 2.1.358's option table and
most of its hidden options.
mv2's command comes from its recipe alone, and the kept flags follow it, so order
decides nothing. A flag the table lacks is passed on. If it is the last word, the
name follows once more as `--name=NAME`, so a flag that takes a value can swallow
nothing that matters. One in front of a flag mv2 manages is refused.

`claude/native_settings.py` merges `native_settings` and every `--settings` into
one object, with mv2's folder grant, `crossSessionInbound` (bridge only) and the
launch's identity variables in `env`. The variables are there because a project's
`.claude/settings.json` can set the same names and would win over the process
environment (2.1.334). `PATH` is not among them, since a project may extend it.
Core learns `MV2_TMUX_SOCKET` only when the terminal exists, after the command is
built, so `finalize_launch_argv` adds it then. Its longest form is counted in the
size of the settings.

Other users can read a command line. So when the settings could hold a secret, the
launch sets `CommandSpec.private_flag`, by the user's decisions of 2026-12-03 and
2026-12-05. That counts the definition's settings and each plugin's, never mv2's own, which
hold no secret. `native_settings.PUBLIC` lists the keys known to hold none, so an unknown
key means a file. So does a list item that isn't text. Sites, in the sandbox's lists
and in `WebFetch(domain:...)` rules, count as public whatever they hold: keeping them
private isn't mv2's job (user, 2026-12-05). Proof and checks use the inline payload. Core then moves it to
`run/claude-settings/LAUNCH.json`, the runner compares its hash just before Claude
starts, and the launch records keep the path. Everyone else's command is unchanged.

The launch folder wouldn't do: the agent's folder is a working directory, so a
sandboxed command may write there. `weaker.limits` asks when one may write in the run
folder too: through the workspace, a granted folder, `--add-dir`, `allowWrite`, or an
`Edit` or `Write` allow rule, which Claude's sandbox also takes. A relative `allowWrite` path counts
from the settings file's folder, where Claude reads it (below), and also from the workspace and
Claude's home, where Claude's docs start one in a project's or the user's settings, in case a
later Claude reads a `--settings` file the same way. Run on 2.1.336, macOS, in a terminal, without mv2 and without a sandbox;
older versions and Linux weren't run:

| The settings file | Claude |
| --- | --- |
| Edited while Claude runs | Keeps the settings it started with |
| Edited, then `/restart` | Takes the new text |
| Missing, a link to nothing, a pipe or a folder, then `/restart` | Refuses: "Nothing was changed" |
| A link to another file, then `/restart` | Takes that file |
| Unreadable, then `/restart` | Exits with an error |
| Broken JSON, then `/restart` | Asks the person, who may go on without the settings |
| Empty, then `/restart` | Starts without the settings, and says nothing |

Claude names a file in its skip lines, not `--settings`, so the check's own copy has a
name of its own (`mv2-checked.json`).

Measured on 2.1.334, and why the code does what it does:

| Claude | mv2 |
| --- | --- |
| Only the last `--settings` counts. | One merged payload. |
| One bad value, such as a permission mode or a `deny` that is text, drops every setting. Interactive Claude stops at a dialog whose default starts without them. | Claude loads a copy first. The copy's `outputStyle` is a marker that the reply to an initialize request must name. |
| A number in `deny`, `Bash(`, or a bad hook drops only that part (seven kinds of bad hook tried). Only the debug log says so. | A local check of the shapes, and the log's skip lines. |
| A bad `sandbox.enabled` stops the start. An unavailable sandbox only warns. | The reply must say `sandbox_enabled`. |
| A misspelled key or tool name is ignored silently. | Can't be caught; the user page says so. |
| `Read(/x)` and a relative sandbox path are read from the settings file's folder. In inline JSON they match nothing. A relative `additionalDirectories` entry is read from where Claude runs, in both. | A file's paths are written in full; inline ones are refused. |
| `--setting-sources ''` alone still runs hooks in the settings; with `--safe-mode` it doesn't. | The check passes both, in an empty home with its own `CLAUDE_CONFIG_DIR` and a nearly empty environment. |
| `apiKeyHelper`, `awsAuthRefresh`, `awsCredentialExport` and `gcpAuthRefresh` run even then, the last three when `env` chooses their provider. | The copy has no sign-in command and no `env`. mv2 checks their types itself. |
| Safe mode keeps the instructions and the folder grant. | An auto launch may start plain in it. |

The check takes 0.2 to 4 s and no model call. Proofs are kept under a hash of the
executable's path, time and size, its version, the settings with stand-ins for
mv2's own values, and the managed settings files. On Linux a sandbox is checked at
every launch, since its programs may be removed later. From 2.1.337, behind a switch on
Anthropic's side that is off by default, Claude saves where it first found 66 programs. On
Linux it turns the sandbox off when `PATH` finds `bwrap` or `socat` somewhere else, until a
person runs `claude accept-program` (read in 2.1.337, not run). The check has its own home
with no saved paths, so it can't see that. Only `sandbox.failIfUnavailable: true` makes such
a start refuse. From 2.1.346 Claude starts the system's own `bwrap` and `socat`, whatever
comes first on `PATH` (its changelog, not run). So on Linux, a launch with a required
plugin that turns a sandbox on without `failIfUnavailable`, in the plugin's settings or the
person's, carries a note saying so (`plugin_checks.check`).
On macOS and Windows that check leaves the sandbox alone. One launch has 30 s for all its
checks, the person's settings first.

mv2 checks the program the agent's pane will start: found on the launch's `PATH`,
which begins with mv2's own folder, and from the workspace when it is a relative path.

A check may not finish: it runs out of time, Claude isn't found or is too old, or it
crashes or gives no usable answer. A crash is tried once more if time allows. One crash
is never an answer. Then:

- **No limits in this launch's settings:** it starts with all of them, and the launch's
  problems say which were not checked. They may turn out bad, and Claude may then
  ignore all of mv2's settings.
- **Limits from the person or any plugin:** the launch is refused, naming what failed
  and what to try. A refused wake keeps its message.

A limit is any sandbox setting, a permission setting other than `allow` and
`additionalDirectories`, any hook of the person's, a plugin's hook outside
`native_settings.WATCHING`, or a key mv2 doesn't know. `Stop`, `SubagentStop` and
`PreCompact` hooks can hold something up too. Counting them as no limit is a choice, so
that a plugin like compaction still starts.

Only what travels in `--settings` counts. One bad value can take that away, but Claude
kept the rules in its user, project and local files (run on 2.1.334). The managed file
wasn't run. [Claude's docs](https://code.claude.com/docs/en/settings) say that nothing
in `--settings` overrides it. They don't mention an invalid `--settings`.

When Claude refuses a plugin's settings, or crashes with them twice and not without
them, the launch is refused and names that plugin. When that happens only with several
together, it names all of them. `LaunchChecks.validate` gives Claude's answer, and the
planner asks again for each plugin alone.

A plain launch that nobody chose sets `LaunchChecks.connection_lost`: Claude is too old,
or a setting turns off the mod or mv2's inbox. The setting may be in the definition or in
one of Claude's settings files, which an agent may be able to write. The planner then
refuses for a plugin that a person turned on or requires and that needs the connection.
`connection_fixes` lists what the person can do, each entry enough alone. Starting without
the connection is left out where a plugin is required, since that start is refused too.
A flag that the person wrote is their choice, as `inbox_bridge: false` is: the agent
starts, with a note. A lost launch knows Claude's version, so a folder for another
version isn't needed. A plain launch that the person chose starts nothing to learn it.

`claude/proof.py` says which plugins a connected command holds in full, for
`CommandSpec.proved_plugins`. It reads the finished words and variables, and the
planner's accepted offers, never the display record. A plugin is proved when:

- it adds something, reports no problem, and no part of it was left out
- every key of its settings is in the one `--settings`, and every entry of its lists
- each of its folders is passed by mv2 and holds a Claude plugin. Claude runs only
  the first of two plugins with one name, so the second isn't proved. The launch's
  checks refuse such a pair before that, for any enabled plugin, also two folders of one
  plugin, and a folder with the name of mv2's own mod (`plugin_checks`); the proof reads the finished command, so it
  looks again
- each of its variables has its value, and the settings' `env` doesn't change it
- Claude's own settings files don't switch it off. A user, project or local file can:
  `disableAllHooks` stops its hooks and `enabledPlugins` its folder (run on 2.1.334).
  `--settings` wins over those files. In a subfolder or a worktree Claude also reads the
  local file at the top of the repository or the main checkout, which wins over the
  folder's own (18 cases run). In a bare repository's worktree it reads
  the local file beside the common Git directory only when that directory is named
  `.git` (10 cases run), and in a submodule's worktree none (6 cases run). mv2 reads it for a person's sandbox too. The managed file
  wins over `--settings`: one that sets a plugin's value differently, or any
  `allowManaged...Only` key, leaves it unproved. Only lists that Claude's docs say add up
  may differ: hooks, permission rules and folders, and sandbox file paths
- every check of this launch's settings finished, if it sets any

For each other plugin it says why, in `CommandSpec.plugin_proof_problems`: the file that
switches it off or can't be read, the part that is missing, or why Claude's check didn't
finish. A reason never holds a value. For `mv2 doctor`, `required_plugin_problem` gives a
reason that shows without running Claude or a plugin: no live connection, hooks turned
off, or a settings file that can't be read.

What it doesn't show: a flag of the person's, such as `--permission-mode`, can override a
plugin's mode. Managed settings can also come from device management or a server, which
mv2 doesn't read. And a project's `.claude/settings.json` can loosen a sandbox, unless
`allowUnsandboxedCommands` is false in `--settings`. Claude's
[docs](https://code.claude.com/docs/en/sandbox-admin-config) say that it then ignores what loosens
one in a repository's files. Claude's file tools can write such a file.

`claude/weaker.py` reports what weakens a plugin's sandbox or permission mode, in
`CommandSpec.weakened_limits`. It reads the definition's flags and settings and Claude's
settings files, and names kinds and places, never values. A person would be asked at every
start about anything listed, so only what Claude's docs or a run shows to weaken a limit is:

| The person's input | Opens the plugin's sandbox | With `allowUnsandboxedCommands: false` |
| --- | --- | --- |
| `--add-dir` | yes (run) | yes (run) |
| `--dangerously-skip-permissions`, a bypass or `auto` mode: in a flag, the definition, or the user's or managed file | yes (docs) | no (docs) |
| An allow rule for `Bash`, `PowerShell` or `Monitor`, in a file or in `--allowedTools` | yes (docs) | no (docs) |
| `allowWrite`, an `Edit` rule with a path, a folder, a site or `excludedCommands`: in the definition, or the user's or managed file | yes (docs) | yes (docs) |
| The same in a project's or local file | yes (docs) | no (docs) |
| Any other `sandbox` key mv2 doesn't know to be strict | counted | as above |

A bypass or `auto` mode "don't take effect from project or local settings"
([settings reference](https://code.claude.com/docs/en/settings-reference)), and Claude
ignores an `allowRead` there that reopens what `--settings` denies. An administrator's
`allowUnsandboxedCommands` wins over the plugin's, so the warning then leaves out its tip
to set it.

A `--permission-mode` looser than the plugin's counts too, and so does one mv2 doesn't
know. A plugin's `deny` and `ask` rules aren't covered.

A plain launch proves none. Once the terminal exists, `finalize_launch_argv` changes
only mv2's own variable in the settings.

When those files can't be read, a plugin that could loosen a sandbox refuses the launch,
which names the file. Anything but a regular file, or a link to one, counts as one that
can't be read. A pipe there is never waited on.

A plugin that would open a sandbox refuses the launch, which names the plugin. The
sandbox may be the person's, in the definition or in Claude's user, project, local or
managed files, or another plugin's. Only what is listed as closed passes, or what is in
force already:

| Added by the plugin | The sandbox | From |
| --- | --- | --- |
| `Edit(//path/**)`, `additionalDirectories`, `filesystem.allowRead`, `WebFetch(domain:...)` | opened | runs |
| A rule for `Bash`, `PowerShell` or `Monitor` | opened, unless leaving is forbidden | docs: among the commands that "can skip approval" are "Unsandboxed retries and excluded commands that match an allow rule such as `Bash(curl *)`" |
| `defaultMode: bypassPermissions` or `acceptEdits` | counted as opened | Claude's file tools run outside the sandbox and would write without asking. In the first, also, for an unsandboxed command: "The command can run with no prompt" |
| `defaultMode: dontAsk` | closed | docs: an unsandboxed command that needs approval is "Denied" |
| `defaultMode: default` | closed | docs: "In the Manual permission mode, you see a prompt" |
| `WebSearch` | closed | docs: "runs a query against Anthropic's web search backend and returns result titles and URLs" |
| `WebFetch` without a site | closed | docs: "Doesn't change which hosts sandboxed commands can reach" |
| `Edit`, `Write`, `MultiEdit` or `NotebookEdit` | counted as opened | docs: "Claude's file and web tools, such as Read, Edit, Write, WebFetch, and WebSearch, run outside the sandbox". These tools run outside it, so they would write anywhere without asking, also a settings file that loosens the sandbox |
| `Read`, or an MCP tool | passes | docs: the same sentence, and "Local MCP servers" are listed among what runs with your access |

Leaving is forbidden by `allowUnsandboxedCommands: false`: "Claude Code ignores the
`dangerouslyDisableSandbox` parameter when the value in effect comes from user settings,
`--settings`, or managed settings. By default, the same applies when the value in effect comes from a project or local
file." The sandbox covers `Bash`, `PowerShell` and
`Monitor` commands. The quotes are from Claude's pages on
[sandboxing](https://code.claude.com/docs/en/sandbox-reference), its
[setup](https://code.claude.com/docs/en/sandbox-setup), the
[settings](https://code.claude.com/docs/en/settings-reference),
[permissions](https://code.claude.com/docs/en/permissions) and
[tools](https://code.claude.com/docs/en/tools-reference).

The runs (Haiku, 2.1.334 and 2.1.335) were headless, `claude -p`. They show what a
sandboxed command can reach. They don't show what an agent in a terminal does with a
command that asks to leave, so nothing here rests on that: `Bash` rules held in them.
The last row leaves this open: a plugin's MCP server runs outside the sandbox anyway, and
`Read` can read a file that the sandbox denies to commands. Such a rule only stops the
question. A person's own `Edit` rule without a path, or `*`, brings no question.

`plan` is refused: the docs say that "planning commands can run with neither the classifier
nor a prompt" where bypass is available ([permission
modes](https://code.claude.com/docs/en/permission-modes)). So is every other rule, mode and
permission key, and any other `sandbox` key that isn't proved to keep or tighten it. A newer
Claude may add one that opens a sandbox. Credentials that are only denied pass, but a masked
one doesn't: the docs say that masking a file can make the rest of its hidden folder readable.

Two more things refuse a launch: a rule or denial starting with `!`, which may undo
another, and a change of the provider of the launch's model.

`send` reads the key Claude publishes for that socket and
writes one message at `next` priority, addressed to the exact session UUID. Its
framed text sits between `<<MV2 steer id=UUID>>` (or `follow-up`) and `<</MV2>>`:
the mode, which the mod honors, and the message ID for its receipt. The mod acts
only on tagged text and shows the model the text alone:

- Every message is taken in `session.receive` and submitted as its clean text,
  as the person's own words: `$.prompt.submit({ text, asUser: true })`. Claude
  keeps a prompt's text as given, in its queue line, the stored row and the screen,
  so a tag left in it would show for good.
- A steer goes in with `wait: false` (Claude Code 2.1.333 and newer): it enters the
  running turn after the tool calls under way, stored as a `queued_command`
  attachment with the plugin's origin, in Claude's own wrapper ("The user sent a
  new message while you were working"), in the same turn. Claude places one that
  comes as the turn ends, or while idle, as a turn of its own.
- A follow-up goes in without it: a turn of its own once the current turn has
  ended. The terminal shows these as ordinary prompts; the transcript names the plugin.
- After an interruption (a main-loop turn that ended aborted, such as Esc; a
  `/compact` the person stopped, which Claude's abort signal tells whichever plugin
  compacts; or Claude's "[Request interrupted by user]" note, all that Esc on a `!`
  command leaves), Claude refuses a plugin's prompt ("the session was stopped and nobody has sent
  input since") until the person types, but not a peer prompt. Until the person's
  own input at the terminal, the mod leaves each message in Claude's queue
  without its tags: it runs as Claude's own peer prompt, and `session.append`
  stores that row without the wrapper. Only its own `session.receive` hook can
  queue a peer prompt, so the hook waits there (two seconds at most) for mv2's
  entries that reached the mod before it, such as a command still being checked
  against Claude's list, and later entries wait for it: commands and messages
  keep their order. If the earlier entries take longer, the message would run
  before them, so it stays out of Claude's queue and is reported not
  delivered, for `mv2 deliver --retry`. A submit Claude refuses (after a reload forgot the
  interruption) sends later messages this way too. Other input may not lift
  Claude's refusal, so only the terminal's ends this. Claude refuses a plugin's
  command runs the same way (Claude Code 2.1.316), so until then `mv2 slash`
  reports each command failed, with Claude's reason.

The tag also carries the message's send time (`sent=`, the inbox record's). If
the message reaches the model more than ten minutes after it was sent, the mod
gives the sender line its age, in core's wording (`Message from lead (sent 25 min
ago):`), when Claude stores the row: after a tool result for a mid-turn steer,
and when its own turn starts for the others, so a follow-up that waited behind a
long turn says so. An age core already put in the frame for a wake or a retry is
replaced, never doubled. Delivery evidence compares framed texts without that
age, since the saved text and the stored copy can differ there.

Core gives each delivery attempt its own message ID (the adapter sets
`delivery_attempt_ids`), so the tag's `id=`, the frame's `msg_id` and a receipt
all name one attempt, and a retry is a new one. When the message's row enters the
conversation, the mod writes `claude-receipts/<id>.json` in the agent's
directory, naming the row and its launch and conversation. When Claude refuses its submit, or doesn't store the row within five
seconds while idle (idle as the mod has seen it: after a load, a hot reload
included, it knows of no turn until one starts or ends, so a session just loaded,
perhaps mid-turn, never times a message out) or by the end of a turn that
started after the mod took it,
the mod writes `claude-receipts/<id>.not-delivered.json` (`delivered: false`).
Only Claude's own refusal is `definite: true`. The timeout and the turn-end check
write `definite: false`, because Claude holds a taken message while a local
command such as `/compact`, or a dialog, holds its turn, and stores it afterwards;
a retry then would run it twice. Claude refusing the held submit later replaces
an unsure receipt with a definite one, never the other way round: the mod writes
one attempt's refusals one at a time, in that order, so an unsure write still
running when Claude refuses can't land after it. A row stored
later still writes the delivery receipt, which wins wherever both exist,
whichever write finished last. Nothing is ever resubmitted.
`get_delivery` reads it: delivered is accepted and transcript-confirmed, not
delivered is a definite failure that `--retry` may send again, and no file, or
one that can't be read or isn't definite, stays `unknown`. An earlier attempt's
receipt names its own ID, so it never decides a retry. Every message goes to
Claude as its clean text, queued or submitted, since Claude shows both in its
queue line until they run, and stores them as given. A stored row is credited to
the waiting message, sent the same way, whose whole text it holds: a peer row
to a queued steer, a prompt row from the multiverse plugin to a submitted
prompt. Among those, the longest, so a short text inside a longer one doesn't
take its row, then the oldest, which is Claude's own order. When the row holds
a tag as well, containment decides: a tag inside that text is the message's own
words (a message about this protocol may quote one), so the message wins; a tag
around it is the outer envelope an older mod wrote, which names its message
exactly, so the tag wins, and only then does an envelope come off. An envelope
counts only around the whole message: nothing before the tag but Claude's peer
header (or nothing at all, for a prompt row) and nothing after it but Claude's
trailer. A tag anywhere else is quoted in the message's own text, so with
nothing waiting, after a reload say, such a row names no message and stays
unconfirmed, and the attachment hook leaves its text whole for the model. That's safe
because a message Claude may still hold is never retried, and one Claude
refused is never stored, so a late copy and its retry are never both waiting
with one text. Two different messages with the same text both waiting, the
first lost silently, would credit the second's row to the first: reported
wrongly, never sent twice. After a reload, which forgets what
is waiting, a clean row is nobody's, and its message stays unconfirmed. `get_delivery` counts a receipt only when it names the
requested ID in the shape the mod writes. It reads receipts (and `ask` answers) without waiting on
the file and with a size bound: core holds the agent's launch and delivery locks
while it reads, so a FIFO at a receipt's name, or anything too large to be one,
reads as unknown at once. Claude also stamps a peer row (the peer prompt a
message runs as after an interruption, or an older mod's mid-turn steer) with
the attempt's ID, so delivery evidence matches it exactly.

`mv2 ask` sends the question tagged `<<MV2 ask id=UUID>>` over the same inbox.
The mod consumes it in `session.receive`, so nothing enters the conversation,
and answers with `$.model.fork`: one tool-less completion over the session's own
transcript as the main thread last sent it, reusing its prompt cache. It writes
`claude-asks/<id>.json` in the agent's directory, which the adapter waits for (up
to 120 s) and removes. Before the session's first response, or right after
`/clear`, there is nothing to answer from and `ask` reports unavailable. Core
resolves the session under the launch lock but waits for the answer outside it,
so sends and stop are not held.

The mod registers a native `/multiverse` command at session start (listed in the
typeahead with an argument hint, and runnable while a turn is running):

- `/multiverse` or `/multiverse list` prints `mv2 catalog` as command output, with
  no model turn.
- `/multiverse <name> [args]` loads that command, workflow or skill with `mv2
  command` and submits it as the person's own prompt.
- `/multiverse send <agent> <text>` runs `mv2 send` with this session's own
  `MV2_AGENT_ID`, so the recipient reads `Message from <this agent>`. The person
  types it to speak as this agent; to message an agent as themselves they type to
  it directly or run `mv2 send` from a shell. The result names the recipient and
  the text, then gives `mv2 send`'s own text as printed: what was delivered, or
  what was saved and why it was not. Claude stores a plugin command without its
  arguments, so that first line is the only place the model sees what was sent.
- `/multiverse inbox` is a normal `mv2 inbox --json` read (the mod parses the JSON
  and formats it; the CLI's default output is readable text for people): it shows
  this agent's unread inbox messages and marks them read. The output is
  ordinary command output, so the model sees it on its next turn under Claude's
  "do not respond" caveat and acts only if asked. (The status line's count uses `mv2 inbox --peek --json` instead,
  which marks nothing read.)

`list`, `send` and `inbox` are reserved: a catalog entry with one of those names is
shadowed. Everything but `list` acts with the person's authority at this terminal
(it sends as this agent, submits a prompt as the person's, or changes what the
agent has read), so it runs only for a prompt the person typed (the composer, or
Remote Control); a plugin, the SDK or a peer can only list. The model can't run
it at all: Claude's Skill tool refuses plugin commands, so agents use `mv2`.

On Claude Code 2.1.292 or newer the launch also loads `claude/typeahead/`, a
second small plugin that fills the prompt box's typeahead while `/multiverse` is
typed: the first word offers `list`, `send`, `inbox` and the catalog's commands,
workflows and skills (`kind/name` when a bare name is shared or reserved); after
`send` it offers this universe's agents, except this one and any row built from a
damaged record, which `send` can't reach (a comma list
completes its last name); a catalog entry's arguments get nothing. It reads `mv2
catalog` and `mv2 list --json --columns id,name,universe,live,status,phase,damaged`
(the fields its rows use, and no usage field, so mv2 doesn't read every agent's
transcript) in the background and keeps them five seconds. Typing never waits on
mv2: Claude draws a plugin's rows whenever its answer comes. A query made before
anything was read answers when that first read lands (at most 3 s), so its rows
appear without another key; later queries answer from what is kept. A failed read
offers no rows. It is separate
because it hooks `prompt.autocomplete`, which older Claude refuses: there the
adapter does not load it, and the mod keeps working without it.

The mod also keeps one status line under the prompt (Claude allows one per plugin;
the person's own `statusLine` command is untouched). Its items come from
`statusline.json` at the universe root, which every template ships and `mv2
refresh` manages (a local edit is kept):

```json
{"schema": 1, "items": {"agent": false, "phase": true, "summary": false, "inbox": true, "compaction": true}}
```

The order of the keys is the order on screen; a missing key keeps the default shown,
an unknown key is ignored, and an unreadable file means the defaults (logged once).
`agent` is the agent's name, plus `(universe)` only for an agent in a subverse (the
root universe is left out, the same rule as the tmux bar), `phase` and `summary` the agent's last `mv2 report`
(shown as one segment, `working: reading the diff`), `inbox` the unread inbox
count (only when above zero, `50+` at the cap), and `compaction` the built trees out of
all turns (`trees 70/76`, then ` · building` while a builder runs and any failure notes),
shown only for an agent launched with tree compaction enabled. A 2 s timer compares the size and time of four files (`properties.json`,
the inbox and its cursor, `statusline.json`) with no subprocess, reads only what
changed, and runs `mv2 inbox --peek --json` only when the inbox changed; the line also
refreshes at session start and at each turn's start and end. A running `/compact`'s
progress takes the slot while it lasts and the normal line returns after. Text
reported by other agents is shown with control characters removed and a summary is
shortened.

Plugins add items of their own ([plugins](plugins.md#status-lines)). A launch
declares them in `runtime.json` (`plugins.status_items`: each item's name, plugin
and whether the Claude line shows it by default), and the plugin writes the text to
`state/agents/<id>/status-items/<name>.txt`. A declared item is a key like the core
ones: `statusline.json` places it or turns it on or off, and one the file does not
name shows by its default, after everything else. The timer then also watches
`runtime.json` (status reports rewrite it often; the items are read again only when
they change) and the file of each item that is on; an item that is off is never
read. The text is its first line, cleaned and shortened like a summary, and an
empty or missing file shows nothing. A malformed record, a name that breaks the
manifest rule or is a core name, and a repeated name declare nothing.

Waiting prompts (`mv2 answer`, [waiting-prompts.md](waiting-prompts.md)) go
through `classic.PermissionRequest`, which Claude runs beside its own dialog: the
first answer wins. Once the rest of the hook chain (the person's own hooks) has
left a prompt undecided, the mod publishes it as `claude-prompts/<id>.json`, with
the choices it can return and its call: a prompt names no call ID, but it carries
exactly the input `tool.check` saw for that call, so the mod pairs them by tool and
input, never by order, and lists a prompt it can't pair (two identical calls asked
at once) as one to answer in the terminal. It holds the hook in `$.process.run` waits, which
don't count against a hook's budget (`$.clock.sleep` does). It takes core's answer
from `prompts/<id>.answer.json`, checks it against what it published, returns the
decision and writes `<id>.end.json`. Claude gives a deny's message to the model as
the call's bare result, which a model can take for an error, so the mod words it as
an answer and says who gave it, from the answer's `caller`: "The user declined this
tool use through mv2: …", or "The plugin NAME, answering for the user through mv2,
declined this tool use: …" (for a plan, "…wants you to keep planning…"). The adapter reads the outcome from Claude's
stored rows, in that conversation's own transcript in the launch's recorded
storage (`session.home`), never a file of the same name elsewhere: a
`hook_permission_decision` row with the decision mv2 sent means its answer took,
and the person's accept or rejection on the call's result means they answered
first. A row naming another decision, two decisions for one call, a hook's and the
person's both, or another conversation's row leaves it unknown (`contradicted`). Two
things Claude can't tell apart decide the choices: a hook's deny with `interrupt`
is stored exactly like the person's No or Esc, so mv2 offers no "deny and stop",
and an ask Claude lets hooks only deny (`hooksMayAllow: false`) isn't visible to
the hook, so an allow there comes back unknown. A subagent's prompt and an MCP
form are listed, never held.

Each published choice carries its meaning from core's set: allow once is `allow`,
deny (the agent carries on) `deny`, and a plan's approve and keep planning are
`approve_plan` and `keep_planning`. A suggestion choice allows the call and applies
one of Claude's suggestions: an allow rule or a directory is `allow_session`, or
`allow_always` when it is saved to settings. A mode switch (`setMode`, such as
accept edits) or another change of the rules does more than allow the same again,
so it is `other` with its own short label ("Allow, accept edits"), saved or not:
only the named meanings are tied to `saves_rule`. The adapter lists a meaning only
when it is in the set, a named one agrees with `saves_rule`, and `other` comes with
a short label of 1 to 24 printable characters (core's `isprintable` rule, so a bidi
or zero-width control falls back to the long label); an older mod's choice has none. The adapter builds `display` from the published prompt: the
tool's title ("Run a command", "Edit a file", "Use an MCP tool" with the server and
tool), its main argument (the command's first line, the file path, a fetched page's
host and port, never the URL's credentials, path, query or fragment, or the search
query) and its other lines (a command's description, its further lines); a
question's count and, for one, its header; a plan's first lines; a form's server
and message. Text is cut to core's bounds. `detail` is Claude's own: `input` (the
call's whole input, each text cut to 64K characters; `display` repeats its main
parts), `cut` (each cut text's place in `input`, such as `edits[1].old_string`, with
its whole length in characters), `cwd` (the folder Claude was in when it asked),
`reason` (the reason Claude's permission check gave) and `permission_mode` (Claude's
mode at the time; internal) for a permission, question or plan; `server`, `message`,
`mode` and `schema` (the form's requested schema) for an MCP form. A permission's
`request` (waiting-prompts, "What a permission would allow") is built from `input`,
`cut` and `cwd` by `prompt_request`: each text is cut to 64 KiB of UTF-8 and the
longest again until the whole fits in 256 KiB, each cut named with its whole length.
Past 512 KiB once its texts are cut, the mod keeps only a preview of `input`, with no
`cut`, as an older mod did for anything past 64 KiB. Such a prompt's `request` is core's
whole-request mark, `{"cut": {"$": null}}`, and so is one whose tool input has a key
that holds `.`, `[` or `]` (a cut's path would name two places) or is longer than core
takes, or that won't fit even with every text cut, or a damaged record with no input:
never a part of the request, which a plugin would read as all of it. Such a record is
still listed, with an empty `detail`. An older mod's input that wasn't cut is given whole.

A person who answers in Claude's own dialog first can make choices no published
choice describes, and Claude stores some different answers alike. So the adapter
reads the choice from the call's stored result, Claude's fixed words, and three
facts the mod adds to the end record: the permission mode when the prompt was
asked (`mode_before`), the mode once its allowed call ran (`mode_after`, from
`classic.PostToolUse`), and the mode each offered choice switches to (`modes`). A
call that draws its progress ends its prompt as it starts running, so the mod
replaces that end record, whole, once the mode after is known, before Claude stores
the call's result. Claude Code 2.1.332's choices, and how each is reported:

- Permission: Yes is `allow`, and a suggestion is its offered choice. Claude stores
  only the scope, session or saved, so the adapter matches a scoped allow to the
  offered choice of that scope whose mode fits: a mode switch when the mode after is
  its mode, any other choice when the mode didn't change. "Yes, and switch to auto
  mode", which Claude never offers plugins, is Claude's own `auto_mode` (`other`,
  "Allow, auto mode"). No with typed text is `deny` with that message, and a plain
  No or Esc is Claude's own `stop`. A note added to Yes with Tab isn't part of the
  choice.
- A mode the person changes while a call runs can't be told from one their answer
  set: Claude raises no hook between its dialog's answer and the call running, and
  its stored `permission-mode` rows are snapshots at save points, ordered against
  nothing. So a changed mode pins a choice only for a call proved short: one that drew
  no progress, of Bash (which draws its progress whenever it runs long) or a file tool
  (Read, Write, Edit, MultiEdit, NotebookEdit, Glob, Grep, LS), which runs without
  waiting; the mod records each prompt's tool for this. For any other tool (an MCP
  tool, WebFetch, WebSearch, a subagent) and for a call that drew its progress, a
  changed mode gives no choice, its reason saying the mode changed while the call
  ran. A kept mode still pins the choice that kept it.
- Plan: Claude stores every approval alike. An approval with edits then asked for
  (the mode after is `default`) is the offered approve. One into another mode
  ("Yes, and use auto mode", or Shift+Tab to approve with feedback) is Claude's own
  `approve_auto`: `approve_plan`, its label naming the mode, with the feedback not
  reported. "Tell Claude what to change" with text is `keep_planning` with the
  message; with nothing typed, or Esc, it is `stop`.
- Question: the person's answers. "Chat about this" is Claude's own `chat` (`other`,
  "Chat about this"), never with Claude's own wording as the person's message. Esc
  is `stop`.
- MCP form: Submit is `submit` (`other`, "Submit form"), Decline is `decline`
  (`deny`) and Esc is `cancel` (`dismiss`), from `classic.ElicitationResult`'s
  action. The form's contents are never kept.

A scoped allow or a plan approval that fits no offered choice or several, or that an
end record without the modes (an older mod's) can't place, gives no choice: the
outcome still says the person answered.

A person's pick is read only from Claude's stored result for the prompt's own call,
against the choices the end record keeps, whether or not mv2 answered the prompt.
For a subagent's prompt that result is in the subagent's own transcript,
`<session>/subagents/agent-<id>.jsonl` beside the conversation's, whose rows name
the main session: the mod records the subagent's ID and where its new rows start,
and the adapter reads that file only, found from the conversation's own transcript,
never a path the record names. A main turn's end, an aborted one too, leaves a
background subagent's prompt open, as its dialog stays in the terminal: Esc goes to
the open dialog, never to the main turn, and denies the subagent's call (Claude
tells the subagent to try another way, so it is `deny`). That call's end closes the
prompt, as does stopping background agents (Ctrl+F twice) or the subagent's own stop
(`classic.SubagentStop`). A long call the person allowed ends its prompt as it
starts running, before Claude stores its result: until then the outcome is the
person's with cause `choice_pending`, as the prompt's closed event says too, which
core reads again, and once the launch ended or the conversation moved on without the
result, it is the person's with no choice, its reason saying the pick couldn't be
read. The pick can't be told for a prompt mv2 couldn't pair with its call (two
identical calls asked at once), for the mode changes above, and from an end record
without the prompt's choices (the session start's sweep writes one, and never says
the person answered).

For the prompt events ([waiting-prompts.md](waiting-prompts.md)), the mod queues
each prompt's open once its file is written, and its end as it is decided, and
sends them with its status reports (`runtime_update --prompt-events-json`, one
conversation's per call, at most 32): core records them before the report's status,
so an end goes in or before the report that ends its wait. Claude reports `waiting`
before the person's own hooks run and the mod can publish, so a prompt's open can
follow its `waiting`. The end carries the state and cause `prompt_result` gives from
the end record alone (`closedOutcome`); a reload's sweep reports the ends of this
launch's prompts, and core closes an earlier launch's at that launch's end. A batch
core fails three times is dropped, so it can never keep the status unreported; core
closes what it still holds open from its own reads and the launch's end. A wait that
publishes nothing (a command's dialog, a prompt the person's own hook answered) has
no events. Each end record names its launch and conversation, so before an agent
leaves `waiting` core can ask `prompt_outcome` in its metadata-only mode, which reads
only that record and says `closed` only when the record is this launch's and
conversation's, never from Claude's transcript.

Turn events go the same way (`--turn-events-json`), as stored-rows reports (type
`stored`): core groups the rows into turns with the transcript reader and derives the
events ([transcript protocols](transcript-protocols.md#turn-events)), so the mod reads
no row's text and knows no layout. It notes each main row Claude stores
(`session.append`, with the row's id) in the order its append was entered, which is
the order Claude stores them in, with the mv2 delivery attempt (or `mv2 slash` run) it
matched the row to, which goes with the first report to cover that row, whatever order
the reports are proved in. It reports, in order per conversation:

- at each main `turn.start` (`starting`), covering every input stored before it, one
  still being stored waited for;
- at `turn.complete` (`ending`: `answer` and `refusal` finished, `aborted` (Esc)
  interrupted, `error` an error), over the rows the call stores up to the first input
  (a prompt or an outside origin's row, never a local command's own rows, which an
  immediate command typed during the call stores at its end, before `turn_duration`)
  stored after that hook was entered: Claude can store an input queued behind the call
  before its own part of the hook returns, and the call's `turn_duration` row after.
  Its range is drawn once it is proved after that part returns, or when the
  conversation's next report is queued;
- once rows stored between calls stop arriving for 150 ms (a local command's), and
  150 ms after an outside input stored while a call runs (a steer, a queued command, a
  typed prompt, a slash run's rows; the call's other rows don't extend the wait), so
  rows Claude stores together, such as a slash run's caveat and its name row, which
  carries the run, go in one report;
- after `session.compact` returns, worked or failed, and, for the conversation a
  `/clear` or a `/resume` leaves, in its `SessionEnd`, up to the file's last row:
  Claude writes a compaction's boundary and summary, and a `/compact`'s output,
  without `session.append`. A manual compaction that failed may leave its `/compact`
  no output to end it, so that report carries `command_ending`: interrupted when Esc
  aborted its request, error otherwise (core lets an output stored for it win). One
  with nothing to compact raises no `session.compact`; its stderr output ends it.

Each report names `through`, the newest of its rows once the file holds it (Claude
raises `turn.complete` about 0.1 to 0.2 s before it writes a call's last rows). One
the file doesn't prove within 2 s is dropped if it only covers rows, and the next
report covers them: Claude writes a typed `/compact`'s row only once the compaction
has run (never, when Esc aborts it), and a report named after it would start the next
one past the caveat Claude writes before it. A call's start or end, or a command's,
goes anyway, with the newest row it noted, which core looks for within its own bound. An ending
keeps the agent `working` until it is sent, so a call's end goes with or before the
idle report. A report is proved in its own conversation's file, named after its
session beside the current one, so one a `/clear` overtakes is still proved there.
The first report after a load, and after a `/resume` or a fork to a conversation the
load hasn't seen, carries `first`, the first row the plugin noted there; every later
one carries `since`, the previous report's `through`. A `/clear`'s new conversation
is one the load hasn't seen too, and a first report with no row noted yet covers
nothing (`since` its own `through`), so the next one carries `first`. After a hot
reload within the same launch, the first report also carries `reload`, and the
deliveries an earlier load's receipts from the last minute name for rows this load
didn't note: Claude can store a follow-up taken in behind a call and reload the
plugin before the earlier load's report goes, and the new load never sees that row
stored. A receipt that names no row (one an older mod wrote) is left alone. After a
hot reload, the plugin's first report goes before its first status (Claude stores
its notice of the reload as the load starts, so that report comes within a few
hundred milliseconds, and the status waits for it 2 s at most), so core derives the
rows no plugin noted before the status that came after them.
On the first load, `MV2_FIRST_TASK` marks the first composer prompt row as the
launch's command-line input (`task`), a task or a wake message. Core reads a report's
rows through `stored_turn_rows`, which the adapter answers from the saved row index
when the rows appended since it was saved extend its history as one chain, as
`turn_cursor_projection` proves them, reading back from the transcript only the text
of a row that names a command. A switch's range (no `through`) runs to the saved
history's newest leaf. The append proof labels each appended row with the reader's
own per-row rule (`label_row`), from the reader's state saved with the index where
its rows end (the latest typed command, an open caveat, Claude's own command in a
span and whether a span is open) and the promptIds and command outputs its saved rows
hold. What could change the history goes to a full read: a compaction, a row off the
single chain (parallel tool results, which branch off their calls), and a link that
could revive an abandoned row.

The move itself (`--native-session-id`) goes only once the old conversation's reports
and prompt events have reached core, at most a report's bound and every try a report
gets later, and each conversation a switch (a `/clear`, a `/resume`, a fork) moved to
keeps its reports until the move to it is recorded or given up: core drops a batch for
a conversation other than the one it has recorded. Reports and prompt events go one
conversation at a time, so one waiting for its move never holds up another's. The
moves go one at a time, in order, each from the conversation core has; a move overtaken
by a later switch before Claude's process file named its conversation is given up
(core would refuse it), so the next goes from the one before it. Before a `/clear` or
a `/resume` switches at all, the conversation it leaves hands its reports to core in
Claude's `SessionEnd` hook, beside the other `SessionEnd` hooks, which Claude waits for
(about 1.5 s at most) before it switches and before its process file names the new
conversation: any mv2 read after that rebinds the agent itself (reason `detected`),
and core derives the old conversation's last turns from its file then. A move into
the old conversation still pending is recorded first, so the middle conversation of
two quick `/clear`s is recorded too.

The mod also writes `claude-queue.json`: the mv2 messages Claude holds now
(`waitingRows`: taken, neither stored nor refused), each by its delivery attempt's
ID, with its mode and when it was taken. It is rewritten whenever one is taken,
stored or refused, beside its name and moved over it so a reader never sees half
of one. The adapter's `queued_prompts` reads it only for the current launch and
conversation. Its coverage is complete from a launch's first load, or once the
session has been idle since a reload: a reload empties the mod's memory while
Claude may still hold what the code before it handed over. A load is a reload
when the file or `runtime.json` already names this launch with its bridge. A
message Claude took but didn't store in time (unsure) isn't listed, since it may
never come, but it keeps coverage unknown until the session has settled idle
after a turn end, because `/compact` or a dialog may still hold it.

The mod also registers the bridge (`BRIDGE`, `claude-mod-v4`; the ID changes
when the mod gains something an older one can't do: v2 reads a tag's send time,
v3 runs `mv2 slash` commands and v4 publishes the prompts the agent waits on. A
mod still on an older ID until it reloads stays connected and is sent only what it
reads: tags without a send time for v1, no command frames before v3, and no
prompts are listed before v4) for its launch
(steering, `ask` and receipts are reported unavailable, and `--wait` does not
return, until it has) and reports status through `python -m
multiverse.tools.runtime_update --status`, which is not an `mv2` command. Each
such `python -m` call (status, usage, the /clear move, and Pi's status) puts
`MV2_SOURCE`, the package root of the mv2 that launched the agent, first on that
call's `PYTHONPATH` (left as it is when it already starts there), so it runs the same code even when the interpreter has another
mv2 installed or none; the agent's own shells never get it. A report that
exits non-zero or throws (a timeout, or a call Claude refuses before its trust
prompt is answered) is logged in the pane and tried again at the next status
change. Agents
report their phase with `mv2 report` but never set their status: `working` while a main-loop turn runs; `waiting` while an
`AskUserQuestion` or `ExitPlanMode` call, a permission prompt or an MCP
elicitation waits on the person; `idle` otherwise. A permission prompt is matched
to its call through the engine's `ask` verdict and ends when the call finishes, is
denied, or (Bash) draws its progress row; an approved call that runs briefly
without a progress row can read `waiting` until it finishes. A command's own
dialog (`/model`'s "Switch model?" confirmation, its picker, `/config`) reaches no
hook, so while a command runs the mod asks the prompt box every second to take an
empty insert at the cursor: Claude refuses it with the cause `dialog` while a
dialog holds the keys, and otherwise it changes nothing. The wait belongs to the
command, not the turn: an immediate command runs mid-turn, so a turn's end leaves
its dialog waiting until the dialog closes or the command ends. The insert passes
through other plugins' `prompt.fill` hooks like any plugin's fill, so one that
rewrote every fill would rewrite this one; none of mv2's bundled plugins hooks it.
A dialog Claude opens outside a command, such as its "Resume this conversation?"
usage warning, is still not seen.

With the bridge, plugins extend Claude launches as they extend any harness
([plugins](plugins.md)): a launch contribution adds environment variables,
settings such as hooks, and its own Claude plugin directory, and a plugin reads
the session through the transcript protocol
([transcript protocols](transcript-protocols.md)). The adapter has no plugin's
code. What a plugin can't do in a launch, such as settings it can't use, is
recorded as that plugin's problem or mode in the launch's plugins record, which
`mv2 inspect` and the inspector's Plugins line show; the harness's own
`native_mode` never carries it.

Claude usage is measured from the session's own transcript under Claude's
`projects` directory, plus any subagent transcripts: each response's recorded
usage, counted once per response ID. It works with or without the bridge. The
adapter reads each transcript once, then only what was appended. A row that a
compaction stored again (with zero usage) never replaces its response's usage.
Usage keeps only those totals and the latest turn per transcript, never a record
per row: a listing reads every agent's transcripts, and a per-row index holds
about 1.5 times its file. The transcript reads keep their per-row index for the
eight most recently read transcripts. History versions come from one counter
that only grows, so an index built again after its eviction never reuses a
version a reader holds. A read has one deadline, core's reader's, which the
adapter never re-arms: it is checked right before every step that can block or
grow with the transcript (opening the projects listing and taking each entry,
each project folder, opening the transcript and each chunk, each row parsed,
each analysis phase, each fact of the view) and once more, with everything
decided, before an analysis or a view is kept. A cold index of a large transcript takes tens of seconds, and a turn
event's read has 0.5 s, so past the deadline a read stops and keeps nothing
partial: the index is left as it was, and the next read starts from there.

A new process would parse every transcript from its start, about a second per
large agent, so each agent's usage indexes are also kept in its folder
(`claude-usage.json`): per transcript, the inode, how far it was read and a
SHA-256 of those bytes, the latest time and turn, and each response's counted
usage, never transcript text. A new process takes one over only after hashing
the file's bytes up to that point and finding the same digest, which costs no
parse, then parses only what Claude wrote since; another inode, a shorter file,
another digest or a damaged entry means a read from the start, as before. Any
process that reads usage writes it, whole and moved over the old one, at most
every few seconds, for the session's current transcripts only; past 32 MiB it is
neither written nor read.

A transcript read's full row index is kept the same way, in `claude-rows/` in
the agent's folder, one file per transcript copy, so a new process (the
dashboard, the plugin host) doesn't parse a large transcript from its start. The
index is mv2's own state, checked against corruption and transcript change, not
against deliberate rewriting by the same user. Its header names the schema, the
reader's derivation version (changed whenever the reader would derive a row's
fields or labels differently), the transcript's path, and the inode, length,
SHA-256 and line chain of the bytes it covers; then one section per row field,
each with its own length and SHA-256, and the labels and history order from the
newest row. It holds no row text: each row keeps only its labelling mark, which
of Claude's markers its text starts with, and of a reply's usage only the
counters mv2 reads; a view reads a prompt's preview (also a prompt that joined
the running turn) or a command's name and arguments from the transcript at that
row's offset. The folder is opened
without following a link, and the index is read and written relative to it, so
a linked folder is neither read nor written, and a FIFO in its place never
blocks a read. A save writes one snapshot of the rows and the proof of the
bytes they cover, taken together, and marks only that snapshot saved, so a read
that goes on meanwhile is written by the next save. Its labels and history must
be of exactly those rows, and an older save never replaces what a newer one for
the same transcript published: only the index the process still holds for it
publishes, after one more deadline check. A read whose deadline leaves less
than 2 s neither loads nor saves it: reading the transcript itself comes first.
A new
process takes it over only after checking every section and hashing the
transcript's bytes up to the point it covers, then parses only what Claude wrote
since; another schema, version or path, a damaged section, another inode, a
shorter file, another digest or a file past 128 MiB means a read from the start.
It is written whole and moved over the old one, at most every 5 s per
transcript, by a process that has just made a full view, and only when that
read's deadline leaves 2 s, so a turn event's 0.5 s read never writes it; the
save stops at that deadline, writing nothing, and the view stands. A
big transcript's full read can end too close to its deadline to write one, so
the adapter's `transcript_index` brings the saved index up to the transcript for
a process with no report-path limit (the plugin host's worker), under that
process's own deadline: it writes only when the saved copy is behind, once per
change, and a deadline during the write leaves neither an index nor a temporary
file.

An accepted `send` means written to the Claude session inbox; the receipt
confirms delivery. The mod was tested against Claude Code 2.1.358; the mod API
may change between releases. Its offline tests (`mod/tests/*.test.ts`, run with
`claude plugin test src/multiverse/harnesses/claude/mod`) cover status, every
delivery path, `ask` and older tags; the Python suite runs them and `claude
plugin validate` when Claude Code is installed.

## Agent tmux status line

Every new or resumed agent wrapper has one status row and a window named after
the agent. Automatic window renaming and native terminal rename sequences are
disabled for that window. All other options are session-local: mv2 does not
change global tmux options or the user's tmux configuration. Existing wrappers
pick up the setup on resume.

| Harness | Default row (example) |
| --- | --- |
| Codex | `reader · codex · status waiting · phase working · inbox 2` |
| Pi / custom legacy | `reader · pi · phase working · inbox 2` |
| Claude | `reader · claude` |

`agent` means the name, plus `(universe)` only in a subverse (a universe directory
under `subverses/<name>`), matching the Claude mod. The harness segment is the
configured profile name. Inbox is omitted at zero. Codex context is **off by
default**; native status is omitted when unavailable, as in plain mode. When
status and phase have the same value, only the phase segment appears. Claude's
default avoids repeating the mod's phase, inbox and compaction line; a plain
Claude profile can opt into those available tmux items.

The existing universe-root `statusline.json` configures both displays. Keep
`schema: 1` and the top-level Claude `items` unchanged; all three templates add
this independent block after `items`:

```json
"tmux": {
  "refresh_seconds": 2,
  "items": {
    "agent": true,
    "harness": true,
    "focus": true,
    "status": false,
    "phase": true,
    "summary": false,
    "inbox": true,
    "context": false
  },
  "harnesses": {
    "codex": {"items": {"status": true}},
    "claude": {"items": {"phase": false, "inbox": false}}
  }
}
```

`tmux.items` key order sets display order; missing items are appended in default
order. Harness overrides apply by adapter family (`codex`, `claude`, `pi`), even
for a renamed profile. Built-in family defaults apply after common items, then
explicit family overrides apply. For example, turn off Codex status with
`"codex": {"items": {"status": false}}`, or opt into its context with
`"codex": {"items": {"context": true}}`. Unknown keys are ignored; missing,
partial or invalid configuration falls back to the corresponding defaults.
`refresh_seconds` rounds up and clamps to 1–60 seconds; non-numbers use 2.
`mv2 refresh` manages the template files and preserves local edits. The code
defaults also work with older files that have no `tmux` block.

`phase` and `summary` share a segment, positioned at the first enabled one.
Summary is optional and capped at 60 characters, cutting at a word where
possible. Text has terminal control sequences removed and tmux formats escaped.
`focus` shows `focused` while the agent is focused (`focused 18m` with the time
left of a timed focus, `focused (turn)` until its next turn ends), read from the
agent's `focus.json`; an expired or unreadable record shows nothing.
`inbox` uses `tools.inbox.unread(blocking=False)`, the dashboard's non-consuming
peek, and shows the exact unread count with no byte or count cap. At zero the
item is hidden. Ordinary native-delivered steer/follow-up messages do not count;
unconfirmed blocked-on upgrades do, including copies behind the cursor.
Optional `context` shows measured latest request tokens/window (for example `ctx 82k/200k`), only when available for the
current running launch and, for Codex, its exact thread. No compaction item is
provided in tmux; Claude's mod supplies that information.

The row uses tmux's asynchronous `#()` pull mechanism at `status-interval`, only
while attached. Each refresh starts a Python renderer with site loading
disabled. It reads the display metadata with the standard library. When inbox
is enabled, a second isolated Python process imports the same installation's
core and returns only the shared unread count. Its inbox lock is nonblocking,
and it never advances cursors or read marks. A one-second timeout kills and
reaps the helper; a busy, unreadable or timed-out inbox shows `inbox ?`. There
is no native query or push publisher. Item choices, file edits and state changes
appear on the next refresh; the interval itself takes effect on spawn/resume.
Detached wrappers do not poll; increasing the interval reduces the attached cost.

In a local QA measurement, an empty-inbox refresh took about 262 ms wall time
and 147 ms CPU, compared with 89 ms and 37 ms for the earlier independent
counter. A 9.2 MiB ledger took about 491 ms wall time and 371 ms CPU. These are
machine-specific costs, about 7% and 19% of one core at a two-second interval;
the shared peek trades the old size cutoff for exact counts and the same inbox
rules as the dashboard.

Codex 0.160.x can separately opt into its built-in native footer without editing
`~/.codex/config.toml`. Add these two entries to the Codex harness's existing
`settings.args` array (preserving its other arguments):

```json
"-c", "tui.status_line=[\"thread-name\",\"run-state\",\"context-remaining\"]"
```

This applies to plain and bridge (`--remote`) launches/resumes. The selected
native values update live; the selection is a launch setting. `thread-name`
appears when named, including mv2's bridge-assigned name. Codex's footer accepts
its fixed item names, not arbitrary mv2 phase/inbox text or a shell renderer.
mv2 leaves this native footer choice to the user.

## Implemented capabilities and verification limits

| Operation | Codex bridge | Claude | Pi bridge | Plain/legacy |
| --- | --- | --- | --- | --- |
| Spawn / exact resume | Yes | Yes | Yes | Manifest-dependent |
| Wake stopped/dormant with an interactive resume prompt | Yes | Yes, with or without bridge | Yes | Built-in plain adapters: yes; legacy: unverified |
| Native session name on spawn / resume | `thread/name/set` | `--name`, with or without bridge | `--name`, with or without bridge | Plain Codex unavailable; legacy unverified |
| Explicit stop | Native queue cancellation/interrupt/terminal cleanup | Owned terminal | Owned terminal | Owned terminal |
| Safe-boundary steer | Yes | Bridge: peer inbox + mod | Yes | Unavailable |
| After-turn send / idle wake | Yes | Bridge: follow-up after the turn; idle wake | Yes | Unavailable |
| Observe launch / terminal | Yes | Yes | Yes | Yes |
| Receipt reconciliation | Bounded queue/history lookup | Bridge: mod receipt when the row is stored | Exact transcript/current acceptance | Unavailable |
| Native status | Bridge: working / waiting / idle from app-server | Bridge: working / waiting / idle from the mod | Lifecycle events | Unknown |
| Latest context usage | Native latest-request tokens, window and percentage | Transcript tokens; bridge adds native window and percentage | Unavailable | Claude transcript tokens; Codex retains a saved bridge reading |
| Measured cumulative usage | Unavailable | Session transcript (with or without the bridge) | Unavailable | Unavailable |
| Isolated ask | [Private tool-free transcript copy](transcript-protocols.md#codex) | Bridge: `$.model.fork` over the transcript | Unavailable | Plain Codex: the same private-copy provider; others unavailable |

Unsupported usage displays N/A, not zero. The usage representation includes
cache-inclusive input, output, total, optional cache subsets, source, timestamp
and completeness. No token estimation or native-history guessing is performed.
An unsupported ask never becomes ordinary input or launches a separate agent.
Claude steering needs the mod to load; basic lifecycle does not depend on it.

Contract tests cover a provider implementing only the public protocol, shared
CLI/backend dispatch, exact handles across resume, optional prompts, side-question
isolation, saved-message failure/retry and explicit unsupported operations. Native
Codex/Pi timing tests exercise the public `send` tool using installed native TUIs,
local scripted providers and real disposable shell tools. Full suite:

```sh
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

References: [Codex app-server](https://learn.chatgpt.com/docs/app-server),
[Pi extensions](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/extensions.md),
[Claude channels](https://code.claude.com/docs/en/channels-reference),
[Claude Mod types](https://github.com/anthropics/claude-code/blob/main/mods/types/claude-code.d.ts).
