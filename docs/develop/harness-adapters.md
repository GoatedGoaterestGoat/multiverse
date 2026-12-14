# Harness adapters

This page explains how to add or change a harness. It covers the adapter contract, session modes, bridges, capabilities and delivery receipts. [design/harness-adapters.md](../design/harness-adapters.md) has the full contract and the reasons behind it.

## Pick a kind of harness

| Kind | Gives you | Needs |
| --- | --- | --- |
| Schema-1 command harness | Spawn, resume and stop of any CLI in a pane | One `harness.json`; no code |
| Built-in adapter | Message delivery, status, usage, receipts, a bridge | A package in `src/multiverse/harnesses/` |

Start with a [command harness](#command-harnesses). Write an adapter when you need mv2 to talk to the running session.

## The adapter interface

`HarnessAdapter` in `harnesses/types.py` is the contract. An adapter has four attributes: `name`, `session_mode`, `bootstrap` (extra text appended to the universe bootstrap) and `default_model`. Its methods are:

| Method | Effect | Returns | Must |
| --- | --- | --- | --- |
| `spawn(context)` | `act` | `CommandSpec` | Build the launch for a new session from `context.values` and `context.model`. |
| `resume(session, context)` | `act` | `CommandSpec` | Reopen exactly `session`. Raise `ValueError` if the saved native ID or session file is missing or wrong, and never fall back to the latest session. When `context.resume_prompt` is set, pass it as the first interactive prompt (wake). |
| `stop(session, executor)` | `act` | `NativeResult` | Cancel work running outside the terminal, such as on a shared server. Core then ends the process and the pane. Return `ok` when there is nothing to cancel. |
| `capabilities(session, executor=None)` | `observe` | `dict[str, Capability]` | Give one entry per name in `CAPABILITIES`, with a reason when not `supported`. Stay cheap without an executor. With one (`mv2 capabilities --probe`), you may ask the native side. |
| `send(session, message, executor)` | `act` | `NativeResult` | Deliver `message.framed` to the exact session, at `message.delivery` (`steer` or `follow-up`). |
| `get_delivery(session, message_id, executor)` | `observe` | `NativeResult` | Look up the receipt for one message, without sending anything. |
| `ask(session, question, executor)` | `spend` | `NativeResult` | Answer a side question without adding it to the conversation, or return `unavailable`. Give a refusal the most specific `code` that's true: `not_running`, `not_ready`, `no_turn_yet`, `not_settled`, `unchecked`, `unsupported`, `timeout` or `failed` (`ASK_CODES`). Core fills one left out: `timeout` for `unknown`, `pending` or `native_queued`, `failed` for the rest. |
| `get_usage(session, executor=None)` | `observe` | `NativeResult` | Return measured context and token usage, or `unavailable`. Never estimate. |

`EFFECTS` in `harnesses/types.py` declares these classes for core dispatch.

Raise `LaunchRefused` from launch preparation when the adapter can identify a condition the person must fix before starting the harness. Give the reason and the steps to fix it. Core saves a task-bearing spawn's input to a private retry file and releases its name. A wake keeps its message in the inbox for retry. The adapter writes no retry files.
An adapter with `ask_snapshot_only = True` receives a read-only source snapshot,
without identity reconciliation or a launch lock. Its `ask` must use
`executor.run_once(adapter, session, prepare)` to revalidate the captured generation
and storage before preparation and private execution. The flag does not hold the
live generation fixed during inference. The pre-start check includes the
conversation generation counter, so switching away and back still invalidates
an earlier preparation.
Core checks the current plugin access limit before calling the adapter, and
before a launch or send writes records. Optional identity, storage, readiness,
receipt and usage evidence methods are `observe`; launching a relay and
continuing a native queue are `act`.

An `observe` call may reconcile core's records with verified native evidence,
such as recording a detected `/clear` in `sessions.jsonl` or a delivery receipt.
It does not start or stop a process, switch a conversation, adopt the caller's
storage, submit a message or mark an inbox read. `deliver --check` is observe;
retrying or dismissing deliveries and consuming an inbox require act. A policy
refusal raises the API's `AccessDenied`, rather than becoming a native delivery
failure. These checks guard plugin API and dispatch mistakes; they are not a
sandbox for Python code.

Core also looks for these optional methods and attributes:

| Method or attribute | Used for |
| --- | --- |
| `family` | Which status line defaults apply: `claude`, `codex`, `pi`, `agy` or `''` |
| `shell_callback(session, environment)` | `act` hook for launches with `CommandSpec.shell_callback = True`. Runs from `mv2 report`, `mv2 inbox`, `mv2 send` and `mv2 listen` in the agent's shell. Returns a `ShellCallbackResult` (binding an unbound `native_id`, publishing `bridge`, and writing only files listed in `CommandSpec.cleanup_files`) or `None`. Core owns the launch/runtime locks, binding checks and file writes. |
| `session_home(environment)` | Resolve an explicit candidate storage home; return `None` when its supplied environment cannot identify one. |
| `workspace_trust(workspace, *, environment)` | Optional read-only startup check for harnesses that can run a command-line prompt before native trust approval. Return `trusted`, `untrusted` or `unknown` for this absolute workspace in the selected native environment. Core requires `trusted` for a task-bearing spawn or wake prompt. The runner checks again before starting the child. |
| `session_storage_evidence(session, home)` | Read-only proof that this exact conversation exists under an absolute candidate home: `ok` with `value.present` true or false, or `unknown` with a reason for incomplete evidence. An absent answer adds `value.store_read`: exactly true proves the primary conversation store existed and was read completely (including other existing stores the finder checks); false means it was missing. Recorded candidates require this proof for `--start-fresh`; normal adoption and caller-only destinations do not. A reason may name the missing store. |
| `resume_notice(session, caller_environment, effective_environment)` | A notice about the selected storage or conversation. If it accepts the optional keyword `fresh_start`, core passes false after announcing its own proven fresh start; other notices still apply. |
| `allow_recorded_launch(session)` | Explicitly allow core to verify retained bridge-launch identity for data callbacks; exactly `True` opts in, absent/default is false. The current adapter policy must equal the saved policy; this never grants control authority. |
| `attachment_ready(session)` | Whether a launch is ready to take messages |
| `connection_problem(session)` | Return a diagnostic string or `None`, or `RestartRequired(reason)` if the current launch record proves a fresh launch is needed. Give only the cause. Core adds the named kill and resume commands. Keep this read cheap and use no native queries. |
| `launch_proxy(settings)` | The protocol of a launch relay, when the spec has `rpc_proxy` |
| `status_watch(session)` | A passive status stream the runner follows |
| `attachment_recovery(session)` | A read-only check that an idle terminal can be reconnected |
| `retained_usage(session, runtime)` | The last usage reading, kept across resume |
| `display_pane(text)` | The dashboard's live pane without the harness's input box and the rows under it; see [pane display](#pane-display) |

Codex checks the native thread UUID in a rollout's metadata header under the candidate's `sessions/` or `archived_sessions/` folder, including reverted rollouts with a separate rollout ID. A matching filename alone is insufficient. Plain and compressed rollouts use the same bounded metadata proof, and a plain sibling takes precedence. Python-zstandard contexts are leased exclusively to each open stream and returned only after successful close, with at most four idle contexts retained. Closed streams release their source references; rewinds and corrupt or cancelled reads keep the same frame, window and byte limits. The Python 3.14 built-in decoder path is unchanged.

Unreadable or malformed metadata, unavailable Zstandard support, damaged compression, linked storage, entries that disappear during traversal and exhausted scan limits return `unknown`, never absence. Core selects candidate homes and owns adoption and notices; this check starts no native process and changes no files.

### Types

| Type | Fields you use |
| --- | --- |
| `LaunchContext` | `mode`, `values` (the [placeholders](../reference/files.md#schema-1)), `model`, `effort`, `environment`, `endpoint`, `executor`, `resume_prompt`, `storage_keys`, `check`, `plain_environment`, `bootstrap_parts`, `plugin_answers` |
| `LaunchCheck` | `operation` (`spawn`, `resume`, `wake`, `queue-wake`), `mode` (the actual spawn or resume recipe), `definition` (the harness.json path), `workspace`, `environment`, `storage_keys`, `has_task`, `session`, `model`, `effort`, `values` (known placeholders), `cache`. |
| `SessionHandle` | `agent_id`, `harness`, `workspace`, `launch_id`, `native_id`, `session_file`, `state`, `endpoint`, `bridge`, `native_mode` |
| `CommandSpec` | `argv`, `unset_env`, `environment`, `control_endpoint`, `shared_service`, `rpc_proxy`, `native_mode`, `fallback`, `fallback_refusal`, `attachment`, `launch_files`, `cleanup_files`, `private_flag`, `startup_retry`, `startup_failure`, `shell_callback`, `mouse`, `runner_listen` |
| `ShellCallbackResult` | `native_id`, `bridge`, `launch_files` (subset of `CommandSpec.cleanup_files`) |
| `NativeResult` | `state` (`ok`, `native_queued`, `pending`, `unavailable`, `error`, `unknown`), `reason`, `value`, and for `ask` a refusal's `code` |
| `Capability` | `state` (`supported`, `unavailable`, `error`), `reason`, `mechanism`, `required` |

For legacy storage adoption, `LaunchContext.storage_keys` lists proven harness storage variables, never `HOME`. A default-storage adoption can retain `HOME` in the launch environment without adding it to this mask. `None` keeps the complete selection used by existing callers; an empty tuple proves none. A listed key absent from `environment` is known unset; an omitted key is unknown and retains native inheritance. Adapters still enforce their own conversation's identity requirements.

`LaunchCheck.storage_keys` uses the same selection. For a saved target,
doctor includes only storage variables proved by its records, including
explicit unsets. An unbound resume or wake check has an empty selection.

### Rules

A configured adapter can read `launch_arguments(mode)` to get the unexpanded recipe,
`args` and the operation's argument array separately. Classify the native grammar
before formatting placeholders. A managed value can look like another option once
rendered. Pass a separate recipe to `_launch_command(context, recipe=...)` after
classifying the person's arguments. Use `supports_native_settings = True` for an adapter that reads the literal
`native_settings` object. When merging objects, name the paths where lists can be joined.

An optional `validate_launch(check)` hook checks explicit launch inputs without
starting a session, invoking plugin launch handlers or changing records. Raise
`LaunchRefused` with the source, setting and how to fix it. Use
`check.definition` for inputs from the harness definition. Launch and
`mv2 doctor` use this check. Doctor checks both kinds of spawn and checks resume
and supported wakes. An unbound check has no saved session. Its cache can reuse
native settings validation across equivalent inputs. Report a context-dependent
conflict when the recorded target and workspace prove it.

Set `CommandSpec.proved_plugins` only for plugins whose full applicable
launch contributions the adapter can verify in that exact command. The
primary command and fallback each need their own proof. An argv
finalizer must preserve the proved contributions. A plugin record for
the inspector is only a description of the plan.

Use `CommandSpec.plugin_proof_problems` for reasons keyed by plugin name.
Core shows them when the selected command lacks required proof. They are
diagnostics only. With requirements set, doctor can also call the optional
`required_plugin_problem(check)` hook. Return a known blocker with its
source and a fix, or `None` when the check found no blocker. This check
must read only and should never start the harness or run plugin code.

Set `CommandSpec.weakened_limits` to `WeakenedLimit` rows when effective
native settings weaken a plugin's limits at launch. Name the plugin,
the effect (`what`), the source (`by`), and how to keep the limit (`keep`).
Keep raw values out of those fields. The `fingerprint` is a SHA-256 of the
relevant facts, including the value. Core confirms or warns only for
required plugins, and still requires proof from the selected command.

An optional `finalize_launch_argv(command, *, tmux_socket)` hook inserts the
owned pane's reported socket into an already prepared argument tuple. Core
calls it before releasing the runner, including for prepared fallback and
retry arguments.
Keep the executable and launch plan. Perform no native checks, plugin planning
or file writes in this hook.

`CommandSpec.private_flag` names a flag whose value must not be on the command line.
After the last check, core writes that value to
`run/FAMILY-settings/LAUNCH.json` (`0600`) and passes the path. The runner refuses to
start if the file was changed and removes it during its exit cleanup. If stop
forces the runner to exit, core removes the exact file once it verifies the
launch is gone. Use it only for a program that accepts a file there. Core refuses
`private_flag` on a fallback or on a command with a `startup_retry` or `fallback`
before writing the launch request.

An optional `select_launch_options(check, *, explicit_model, explicit_effort)`
hook returns the `(model, effort)` pair to validate, render and record.
Each value is a string or `None`. Resolve native options and aliases here.
`check.model` includes the harness default. The explicit values contain only
a CLI choice or a saved choice. `explicit_effort` can be `"default"` when
the caller clears the recorded effort. Return `None` for native default
effort and raise `LaunchRefused` for conflicting choices. Core calls the
hook before launch preparation. When testing whether a changed model can
drop a saved effort, it calls again without that saved choice.

Doctor calls the hook too. A generic check knows the workspace and model
default. A saved check also knows the agent's name, ID, and session ID and
file. Use `check.values` for resolved placeholders and defer a
target-dependent check when its value is missing.

An adapter that plans bootstrap per mode sets `plans_bootstrap = True`. After
selecting that mode's contributions, use `context.with_bootstrap(omitted)` to
get the startup text with those plugins' lines removed. For a file-based recipe,
write the selected text through `CommandSpec.launch_files`. A runner fallback
can reference its own file names if the primary stages the same files and
contents. The `plugin_answers` dictionary belongs to this launch and survives the
second preparation when a service endpoint is ready.

Each command candidate supplies its own environment, unsets and plugin record.
Use `context.plain_environment` when preparing plain alongside a bridge so service
variables stay on the bridge. An automatic fallback carries the plain plan's
environment under core's shared identity and storage. Required bridge and queued
wake cannot take it.

Listing uses the full `ModelProvider` catalog's names and aliases, independently of a configured subset. An optional `ModelNameProvider.model_names(environment=...)` observe hook adds labels for other known spellings, such as IDs used by another provider. It reads table metadata only, never account or session state. Core first checks exact `settings.model_names` overrides, then trims whitespace for table lookup only. It caches both maps per universe and harness for one listing, and returns `model_name: null` when metadata is unavailable. A table label describes the recorded choice; it does not verify the model serving a session.

`runtime.model_choices.catalog` and `check` apply `settings.models` to the `ModelProvider` catalog and checker. Launch, resume, one-shot runs and plugin catalog reads share this policy. A verified key must resolve to an ID in the catalog, with efforts narrowed in table order. An unverified key must pass through `check_model` as its literal ID without an implied effort. The list constrains new agent, plugin and automatic choices. An explicit operator choice bypasses its membership check. Adapters may implement `check_offered_model` when an offered choice needs extra validation.

A restricted launch or run passes the resolved ID. Launch validates against the prepared command's environment, including its automatic fallback, and checks final native preparation again before releasing the runner. Core uses a configured per-model effort when the launch has no chosen or saved effort. With no configured effort, it leaves the value unset even if the adapter catalog advertises a default.

One-shot runs also recheck the exact prepared payload environment, after command additions and removals. A restricted run must keep its admitted canonical model and effort; it is refused before publication or execution if preparation changes that choice.

The dashboard projection's `default_model` is the verified canonical configured model in the offered list, or `None`; it is never the table's default. An offered configured model permits an omitted model. The picker always accepts an omitted effort.

An adapter may opt into session-only effort with `supports_launch_effort = True`. It must validate `LaunchContext.effort` and pass it to both spawn and resume without changing the person's defaults. Core supplies the saved or configured effort to preparation and refuses a nonempty effort for adapters without this opt-in. Claude, Codex and Antigravity support it; Pi refuses it.

Antigravity passes `--effort=LEVEL` before `--prompt-interactive=...` on spawn and resume, keeps `harnesses/agy/models.json` as an offline checked table, and splits known effort-suffixed `PLANNER_RESPONSE.model` transcript spellings into observed `(model, effort)` pairs.

Codex encodes the validated effort as `-c` and `model_reasoning_effort="LEVEL"`, before the literal argument separator and before plain/bridge selection. The same per-launch value wins over configured and plugin defaults in the bridge request merge. Core pairs a nonempty effort with a requested, recorded or configured model; it never infers that model from the release table's default. An omitted effort adds no override. These are requested settings: a loaded native thread can retain its existing settings, and only its owning `thread/start` or `thread/resume` reply reports the observed `model` and `reasoningEffort`. Launch success alone does not verify that they changed.

- **Only describe.** Return specs and results. Core starts processes, owns tmux, writes `runtime.json` and holds the locks. Reach the native side only through the executor: `executor.request`, `executor.rpc` or `executor.write_lines`.
- **No shell.** `argv` runs as given, so prompts and IDs stay literal.
- **Exact sessions.** Every operation targets `session.native_id` or `session.session_file`. Never search for a recent session.
- **Fail closed.** Report `unavailable` with a reason rather than guessing. Core always removes `CODEX_THREAD_ID` and `CLAUDECODE` from the launch environment. A harness's `env` can't set `MV2_*`, `PATH` or `HOME`.

## Queued mv2 messages

The optional `QueueProvider.queued_prompts(session, executor)` is an `observe` operation, advertised by capability `queued`. Return `NativeResult('ok', value=...)` with `entries`, `coverage`, `reason` and `observed_at`, or `unavailable` with a reason. Each entry names `message_id`, the exact native client message ID, optional `native_id`, and `since` only when the harness knows when it took that input. The adapter may omit `mode`; core ignores any supplied mode and fills the normalized `QueuedPrompt.mode` from its ledger. Timestamps include a timezone. No message text belongs in this report.

Core's `runtime.queued_prompts.report(root, agent)` returns `QueueReport` with `QueuedPrompt` entries. It matches IDs to delivery attempts for the current conversation, including per-attempt client IDs, and derives each mode and sender from that ledger. A queue can survive a resume: an earlier launch's attempt also needs its saved delivery context to match the exact client ID, launch, native conversation, absolute home and workspace. A top-level delivery context may stand in only when its launch, native ID and client ID identify exactly one attempt; repeated retries with the same identity are ambiguous. A known historical ID without that proof is omitted and makes coverage unknown when listed; other unmatched IDs are omitted. The current launch and conversation are rechecked around the read. No text, display name or queue position can establish a match. A steer stays a steer even in an after-turn queue.

Coverage is `complete` or `unknown`, with a reason for unknown coverage. It concerns only mv2 inputs the harness can enumerate, never the person's prompts or other clients. Presence is a queue observation; absence does not establish delivery or loss. Delivery receipts remain independent.

The whole read, including connection checks, the ledger join and worker teardown, has a 2 s budget. Core does not add a capability probe, reconcile state, start or resume a conversation, or change queue entries, receipts or inbox read marks. A timed-out read returns unknown; a still-running read prevents another worker for that agent in the same process. Adapters must bound their own I/O too. Core accepts at most 1,024 entries in a 256 KiB report and reads at most 8 MiB from each message-history and delivery-ledger file; exhausted or damaged evidence is unknown. The sender's read-first check is advisory: a listed recipient follow-up refuses before any message is saved unless `--force` was given. Unknown coverage permits sending. The ledger is read first, even without adapter support: the unknown note appears only for a recipient with an unconfirmed follow-up in the proven conversation and storage scope, or if the ledger itself cannot be verified. Confirming one per-attempt client ID does not confirm another.

The optional `FollowUpSteering.follow_up_steer(session, executor)` is an `observe` operation. Core calls it for an eligible follow-up to a working session after focus and startup gates. Return the exact native turn ID when that turn can take the message as a steer, `None` to keep the follow-up, or `FollowUpSteerOutcome.TIMED_OUT` if verification runs out of time. Core keeps the requested mode in history and saves the steer attempt before calling the adapter with `Message.expected_turn_id`. When given that ID, the adapter must verify the turn again and either steer that exact turn or leave the message unsent. It must never queue it or steer a different turn. After a timeout, core warns the sender only if the adapter confirms a queue submission with `queued_behind_turn: true` in the receipt's value.

## Session modes

`session_mode` says who chooses the native session ID and how resume finds it.

| Mode | Native ID | Resume | Used by |
| --- | --- | --- | --- |
| `file` | The argv names a file, `{session_file}` (`state/agents/ID/session.jsonl`) | Reopens that file; refuses if it is missing | Pi; the default for schema 1 |
| `assigned` | mv2 sets it to the agent ID at spawn and passes `{session_id}` | Passes the same `{session_id}` | Claude |
| `reported` | The harness chooses it and mv2 binds it | Refuses until bound | Codex, Antigravity |

A `reported` harness binds its ID in one of two ways:

- A bridge returns it from a validating launch relay (`RpcProxySpec.binds_session`).
- A plain launch uses the harness `bootstrap` to tell the agent to run `"$MV2_CLI" session-bind --session-id ID`. Codex does this with `$CODEX_THREAD_ID`.

### Session changes

An adapter can report a verified native session change, such as Claude's `/clear`, without replacing the mv2 agent. Core records the change in the agent's session lineage, keeps the earlier conversations owned by that agent, and follows the current one for delivery, usage and resume. An adapter that reports no changes keeps exact-session behavior. See [session lineage](../design/session-lineage.md).

An interactive relay can instead qualify an exact navigation request and reply.
Its optional `navigation(direction, value)` returns a semantic event: `begin`
with `previous`, `target` (only for resume), `reason` and request `correlation`;
`commit` with the admission `token`, returned `target` and recorded `home`; or
`abort` with the token for a definite native refusal. Core runs these callbacks
off the relay event loop. Admission holds the launch lock only while checking
and recording the fence; the native idle/empty-queue observation holds no file
lock. An optional observe method `navigation_target(session, target)` must prove
that a resume target is readable in the exact recorded home. Core separately
requires that it belongs to the agent's unretired lineage.

The relay receives `navigation_done(event, answer)` after each core callback.
Only a committed reply may publish the new primary and pass success to the
client. Core journals the selection and callback identity first. A correlated
refusal is local to that request; an ambiguous outcome retains the fence and
must never be retried as a fresh creation. Core flushes only input saved during
that fence after forwarding a definite result. Accepted or uncertain input
keeps its original conversation. `navigation_failed(event, reason)` must not
undo a committed journal or silently restore old-thread mutation authority.
Receipt checks during an unresolved switch report deferred evidence, leave
acceptance unchanged, and ask the caller to check again after it resolves.
After closing the attachment, an explicit `mv2 resume` restores the durable
recorded selection and clears the old launch's fence.

A bridged Codex conversation can have several clients at once. Its tool configuration requests agent-stable values, so `report` and `inbox` work from any client. An adapter can opt into proof from a retained bridge request when an older loaded conversation lacks the mode marker. Runner calls stay bound to their launch. See [shared conversations](../design/shared-conversations.md).

## Bridge and plain

An adapter's `RpcSpec.max_response_bytes` bounds each incoming WebSocket message,
including notifications. It defaults to 1 MiB; core accepts integer budgets from
1 byte through 64 MiB. Larger budgets use a two-frame receive queue. Codex receipt
reads opt into 64 MiB because full turn items and queued input can exceed 1 MiB.
Outgoing control requests remain capped at 1 MiB, with the same request-count
and time limits. An oversized or unreadable reply gives no permission to resend.

The user docs call these a **live connection** and **launch-only**. In both, mv2 never types into the terminal.

A **plain** launch is the CLI in its pane. mv2 sees whether it is alive, can stop it, and can resume it with a message as its first prompt. It can't reach the running session. A **bridge** adds an endpoint that core can write to, plus an integration that reports back.

| Harness | Endpoint | Integration | `inbox_bridge` unset |
| --- | --- | --- | --- |
| Claude | `unix-lines`: Claude's peer inbox (`--messaging-socket-path`) | The `multiverse` mod in `claude/mod/`, loaded with `--plugin-dir` | Auto |
| Codex | `unix-websocket`: a launch relay to the shared app-server | `codex/launch.py` and `codex/protocol.py` | Auto |
| Antigravity | `unix-json` marker; hooks and a loopback `agentapi` wake | `agy/bridge.py`, wired by launch-private `--settings`, `.agents/hooks.json` and `shell_callback` | Auto |
| Pi | `unix-json`: a socket the extension listens on | `pi/extension.ts`, loaded with `--extension` | Off |

`settings.inbox_bridge` in `harness.json` picks the mode. Unset means the default above, `true` requires the bridge, and `false` launches plain.

When the bridge can't be prepared, an adapter in auto mode returns the plain spec with `native_mode.fallback_reason` set. With the bridge required, it raises instead.

Set `CommandSpec.mouse = True` to enable session-scoped tmux mouse mode without declaring an `AttachmentSpec` (so `adapter.attachment_ready` keeps controlling readiness). `AttachmentSpec.mouse = True` remains honoured for adapters that declare an attachment, and a `CommandSpec.fallback` carries its own mouse preference (`runner.py` switches or restores inherited mouse mode with `set-option -u`).

Set `CommandSpec.runner_listen = True` when tool shells can read and write launch-local files but cannot verify host process identity. An unanswered `mv2 listen` process check then asks the launch's runner to verify its own child through a private file in the launch directory. On Linux, a listener that cannot verify a shared PID namespace uses the runner directly. The runner polls the file every 0.1 seconds and answers fresh requests for the recorded process pair while that child is running. The listener gives each check up to 0.3 seconds. An unavailable reply leaves the check unknown.

Core can also meet failures later: starting the shared service, a `BridgeUnavailable` from the adapter once the service is up, or the relay. For those, put the plain spec in `CommandSpec.fallback`. The choice is saved in `runtime.json` as `native_mode`, with `policy`, `mode` and `fallback_reason`.

`CommandSpec.startup_retry` describes one retry after a native process exits
before startup. For an argv-only retry, `startup_retryable(snapshot)` must
return exactly `True` for the native diagnostic. Core checks exit, readiness
and launch ownership. The snapshot includes the agent directory and text from
its owned pane. Core removes leading notices only if it printed them.

A local adapter can save evidence in `CommandSpec.startup_failure` and
return a reason from `startup_failure(snapshot, data)` when it can prove
the child exited without taking startup input. Pi uses it to name a failed
plugin extension. The runner checks launch ownership, complete output,
and that the child did not bind or accept any delivery. It records the
failure and keeps a waking message unread.

When a plain candidate is refused, keep its reason in
`CommandSpec.fallback_refusal` on the connected command. Core reports
that reason if the connection fails and the plain candidate is needed.

An optional relay view's `primary_event(direction, value)` describes exact-primary turn events after protocol validation: `interrupt`, `started`, or `completed`, with `native_session_id` and `turn_id`; completed events also have `status` (`interrupted` or `finished`). Side traffic and stale turn completions must return nothing. Core records an outgoing interrupt before forwarding it. `SessionHandle.queue_state` carries core's exact-conversation pause and explicit restart context to receipt and continuation operations; it grants no additional authority.

An adapter with a local queue can publish `queue_state` for its owned launch
and conversation. A paused record carries `state: "paused"`, `launch_id`
and `native_session_id`. The optional `paused_message_ids` lists the
`Message.id` values still held, including per-attempt IDs when enabled.
`paused_count`, if supplied, describes the adapter's own queue. Core counts
accepted, unconfirmed local delivery records in scope, matching the listed
IDs when present. An empty list produces no pause line.

An optional pure `delivery_observation(value)` hook runs after incoming protocol
validation. It returns `None` or `kind: user_message` with four bounded opaque IDs:
`native_session_id`, `turn_id`, `item_id`, and `client_message_id`. It must qualify
the owning bound primary and checked CLI/greeting pair, and never return content.
This is positive user-item evidence, independent of turn pause or prompt policy.
The runner qualifies the adapter family, retaining its configured harness name;
custom-named Codex definitions use the same receipt path.
The publisher requires the agent ID from owned launch context; it never derives
that identity from a folder name or a refreshed properties record.
Without that context the optional observer stays disabled; relay startup,
binding and fallback keep their existing behavior.
Core coalesces at most 128 observations and publishes through one off-loop worker,
without waiting for send-held locks on incoming forwarding. Publication rechecks
the current launch, primary, navigation and exact saved attempt/storage scope.
Only the matched attempt receives the receipt; current tracking changes only for
the latest native attempt, including legacy logical-ID submissions and ignoring
later pre-submission diagnostics. Admission and the final CAS both use canonical
ledger states, including legacy merging.
Busy locks retry within the bounded worker, while optional
write failures, overflow or shutdown leave the existing receipt lookup fallback.
Admission and commit both bound each ledger file at 8 MiB; canonical JSON reads
also share a 24 MiB / 1,024-file budget per pass. Observer-only JSON reads reject
duplicate fields at every object level; ordinary ledger defaults are unchanged.
Oversized or damaged records leave receipt lookup available without adopting an
unproven ID. Optional
diagnostics queue a fixed code; their worker callback publishes with a
nonblocking runtime lock. Incoming forwarding never invokes a diagnostic writer.
Accepted/confirmed events retain the existing best-effort transition convention,
without promising a crash-atomic exactly-once event log.
No event adds a submission, read mark, queue restart or history read.

A bridged launch takes messages once it is ready. Until then, core holds them as `pending`, and the runner delivers them in order. Readiness comes from the integration registering itself, or from the relay validating the binding:

```sh
PYTHONPATH="${MV2_SOURCE:+$MV2_SOURCE${PYTHONPATH:+:}}$PYTHONPATH" "$MV2_PYTHON" -m multiverse.tools.runtime_update --bridge claude-mod-v2 --status idle
PYTHONPATH="${MV2_SOURCE:+$MV2_SOURCE${PYTHONPATH:+:}}$PYTHONPATH" "$MV2_PYTHON" -m multiverse.tools.runtime_update --usage-json '{"context": {"tokens": 82000, "window": 200000}}'
```

Integrations report `--status` (`idle`, `working`, `waiting`, `unknown`) and `--usage-json` the same way. `MV2_SOURCE` names the running package's import root. Prepend it to `PYTHONPATH` for each callback child only, preserving any existing path. When `MV2_SOURCE` is unset, leave `PYTHONPATH` alone. Do not export that change to the agent or its tool shells. `runtime_update` checks `MV2_LAUNCH_ID` and refuses an outdated launch. The adapter compares the reported bridge ID with its own constant.

## Observed model and effort

`Usage` and the dictionary returned by `get_usage` carry `model`, `effort` and `observed_at`. These describe the main conversation's latest turn, with the exact spelling the harness recorded. In a valid native observation, a missing model or effort is `None`; never fill it from requested settings or a catalog default. `observed_at` is the turn's timezone-bearing ISO timestamp, not the time of the read or a later usage report. Side conversations and subagents cannot supply these fields.

Adapters first validate the native turn record. Codex's checked `turn_context` schema requires `model` and permits an absent `effort`. A missing or invalid model makes that observation unavailable, clearing all three fields even with a valid timestamp. An earlier context cannot supply replacements.

Core keeps observations only when the reading's `native_session_id` matches the current session and its timestamp is at or after `runtime.started_at`. A missing or invalid timestamp, including one without a timezone, clears all three fields to `None`. Token and context readings remain usable. Plugin usage adjustments cannot change the observed fields or their measured native session ID. This check uses the captured launch and session, without another native read or a record write.

Listing rows keep recorded `model`, `model_name` and `effort` separate. `default_model` and `default_model_name` describe the harness's launch default; `observed_model_name` labels the filtered usage model. Labels use the same catalog and `model_names` overrides. An unknown label is `None`, leaving the raw spelling available to the caller. The usage worker returns the observed label with its reading; callers discard it if the row's launch or conversation changed meanwhile.

`lifecycle.USAGE_FIELDS` names the fields supplied by `row_usage`: `usage`, `tokens`, `usage_detail` and `observed_model_name`. A listing with `usage=False` omits all four and reads no native usage or transcripts; recorded and default model labels remain available.

## Plugin launch contributions

Plugins can add to a launch: extra plugin directories for Claude Code, extensions for Pi, and allowlisted config, instructions and MCP servers for Codex. While it prepares a launch, in `spawn` or `resume`, the adapter builds a plan from the plugins that are on (`plugins/harness.py`), before it renders its startup text. It applies the parts it supports, gated by the harness version. It can build the plan again, for a fallback or a retry: each plugin's saved answers are used, and planning changes no file. `runtime.json` records what was applied, skipped or refused under `plugins`. See [plugins](plugins.md#extension-points).

Call `plugins.harness.plan_for(context, family, harness, version, bridge, base_settings, base_environment, checks=, native_settings=)` once per mode you prepare. The base is everything mv2 and the harness definition set, and it never changes. Pass:

- `checks`: your own `LaunchChecks`. Each method has a working default.
  - `additive`: the native settings paths whose lists may be joined, such as `("hooks", "*")`. Other lists must be equal.
  - `reserved`: the variables the definition's `unset_env` names, or this mode owns.
  - `connection_lost`: why this plain launch has no live connection, when nobody turned it off. A plugin that a person turned on, or requires, and that needs it then refuses the launch. Leave it `None` when the person chose plain.
  - `connection_fixes`: what a person can do about that, each as a command without a full stop, such as `update Claude Code`. The refusal then says the reason once and one list, with turning the plugin off last. Empty by default, with the older wording.
  - `connection_off`: what of the person's turned the connection off, such as `--safe-mode in harness.json's args`. The note about a plugin that misses the connection names it.
  - `connection_usual`: `False` for a harness that runs plain unless the person turns its connection on. mv2 then doesn't report what plugins would add to a connected launch.
  - `connected_version()`: the harness's version for a plain launch, when you have it. mv2 asks plugins what they would add to a connected launch, and tells them this version. The default is `None`, which counts as fitting.
  - `check(offer)`: raise `Omit(reason)` when a plugin can't be in this launch, which is then refused, or `Omit(reason, failure=False)` when it only doesn't fit. Return a copy without an item the base overrides, and list it in `overridden`.
  - `compare(one, other)`: the keys two plugins disagree on, beyond variables and Claude settings.
  - `limits(offer)`: whether this offer limits what the agent may do, such as with a sandbox. If it raises, the launch is refused, naming that plugin.
  - `protects(offer)`: whether this offer sets anything that must not be lost when planning the plugins fails. Then no plugin takes part, so the launch is refused if a plugin that had answered protects something. An error here counts as yes. The default is `limits(offer)`.
  - `loosens(limiting, other)`: the keys `other` sets that would loosen those limits, over what mv2 and the person set. Any refuses the launch, and so does an error here. It is asked only when `limits(limiting)`.
  - `validate(offers)`: why the native program wouldn't take the base with these offers, or `None`. It is called first with no offers. A reason refuses the launch, naming the plugins it is about: mv2 asks about each alone to find them. So does `OutOfTime`, for when the launch's time for checks is used up. Raise `Unproved` when the check can't finish and starting anyway could lose limits that were set: the launch is refused with your words. To keep the plugins instead, return `None` and add a sentence to `self.problems`, which become the launch's problems. Cache what you proved.
- `native_settings`: the definition's own object, recorded by hash.

The plan holds the merged `environment` and `claude_settings`, the files to pass, and `record()` for `CommandSpec.plugins`. `offers` has each accepted plugin's `Offer`, and its `whole` says whether that is everything the plugin wanted: compare it with the finished command to prove a required plugin. `omitted` names the plugins the launch goes on without though something holds them back (their access): pass it to `context.with_bootstrap()`. `plan_for` raises `LaunchRefused` when an enabled plugin that should be in the launch can't be (`BrokenPlugins`, with `broken`, `{name: why}`, and `clashes`, `[(names, why)]`), for a base that your checks refuse, when one plugin would loosen another's limits or that can't be checked, when the plugins together add too much to start a program with, and when all Claude settings are too long for one argument.

## Capabilities

`mv2 capabilities --agent NAME` shows what an agent's current launch supports. `--harness NAME` shows the same for a definition. The built-in support is:

| Capability | Claude | Codex | Antigravity | Pi | Schema 1 |
| --- | --- | --- | --- | --- | --- |
| `spawn`, `resume` | Yes | Yes | Yes | Yes | Yes (`resume` if defined) |
| `wake` | Yes | Yes | Yes | Yes | No |
| `session_name` | `--name` | Bridge: `thread/name/set` | Bridge: `ConversationService/UpdateConversation` (live `rename` once `agy-ls.json` is registered; hooks sync spawn/resume once) | `--name` | No |
| `stop` | Terminal | Bridge: cancels app-server work, then terminal | Terminal | Terminal | Terminal |
| `send_steer`, `send_follow_up` | Bridge: peer inbox and mod | Bridge: app-server | Bridge: hook-injected user messages (`PreInvocation` for steers, `PostInvocation` for follow-ups), woken by an `agentapi` ping when idle | Bridge: extension socket | No |
| `get_delivery` | Bridge: mod receipt | Bridge: app-server queue and turns | Bridge: `agy-receipts/` and transcript cohort confirmation | Bridge: extension | No |
| `ask` | Bridge: a model fork over the transcript | [Private tool-free transcript copy](../use/harnesses.md#codexs-questions-and-one-shot-runs), with or without the bridge | No | No | No |
| `get_usage` | Session transcript; the bridge adds window, cost and rate limits | Bridge: app-server context; plain: the last bridge reading | Session transcript; the bridge adds window, cost and quota | No | No |
| `queued` | Bridge: mod queue file | Bridge: app-server after-turn queue | Bridge: launch-local hook message queue | No | No |
| `compaction` | Live connection, when the compaction plugin is on | No | No | No | No |

`spawn`, `resume`, `send_steer` and `send_follow_up` are marked `required`. Codex checks its app-server only with an executor, so its message capabilities read `unavailable` without `--probe`.

## Delivery results and receipts

`send` saves every message in `inbox.jsonl` first. Core then records the attempt as `submitting` before it calls `adapter.send`. A crash therefore can never turn an uncertain send into a resend. The result maps to the message's submission state in `inbox-state.json`:

| `send` returns | Submission state | Means |
| --- | --- | --- |
| (before the call) | `submitting` | Attempt saved; becomes `unknown` if interrupted |
| `native_queued` or `ok` | `accepted` | The native side took it; not proof it was read |
| `pending` | `pending` | Saved; not yet submitted |
| `unavailable` or `error` | `failed` | Definitely not delivered; `mv2 deliver NAME --retry` may resend |
| `unknown`, or an exception | `unknown` | May have arrived; never resent automatically |

A message cancelled by `mv2 kill` becomes `cancelled`. `mv2 deliver NAME --check` calls `get_delivery` for `pending`, `submitting` and `unknown` messages, and for messages any launch accepted without transcript confirmation. From `get_delivery`, return `native_queued` with `value={'transcript_confirmed': True}` when the conversation holds the message. Return `unknown` when there is no evidence.

An adapter may report a retryable failure after acceptance with `error` and
`value={'definite_failure': True, 'transcript_confirmed': False}`. Core records
it as `failed` and keeps the check in `last_receipt`, without adding a submission
attempt. A check error without that exact flag leaves the acceptance unchanged.
An explicit retry rechecks the failed attempt before sending or waking; a late
confirmation prevents another submission, and unreadable evidence blocks it.
A stopped attempt-scoped recipient resumes with no interactive prompt; the durable startup queue submits the retry through `send` after its bridge is ready. This path disables launch fallback and requires a bridge. Nothing retries automatically. Claude also uses this failure result when its
mod's row-storage deadline expires: this is a deliberate policy exception to
proof of non-delivery, so a manual retry may duplicate a late stored copy.

For input still held by the current launch that needs a restart, `get_delivery`
can return `NativeResult('pending', reason, {'restart_required': True})`. Core
shows that it is waiting for restart and preserves the saved delivery evidence.
Use this only for a receipt that proves the input is still held. The adapter's
ordinary stop and delivery logic still owns whether the input can be retried.

Adapters that set `delivery_attempt_ids = True` receive a fresh private UUID in
`Message.id` for every actual submission. Core persists it as `native_message_id`
on the attempt and its `delivery_context` before calling `send`, and passes the
same UUID to `get_delivery`. The logical inbox message ID never changes. Old
records without this field keep their original message ID. Each attempt keeps
its submission context and checked `delivery_receipt`; a late confirmation of an older attempt cannot
change the current attempt's state. Transcript fallback for these IDs accepts
only exact-ID or receipt confirmation, never matching text from another attempt.
Legacy text-allocation cohorts include every scoped acceptance under its native ID, including earlier retries, so their receipts reserve their own rows. Missing attempt context leaves same-body text proof unknown. The legacy receipt migration skips these newer records.

| Harness | Receipt |
| --- | --- |
| Claude | The mod writes `claude-receipts/ATTEMPT_ID.json` for delivery and `ATTEMPT_ID.not-delivered.json` for failure. A valid delivery wins when both exist; older records use the message ID. |
| Codex | The adapter searches the thread's queue (100 entries) and recent turns (20) |
| Antigravity | `agy-receipts/ATTEMPT_ID.json` stores route, submission time and SHA-256 hash; `get_delivery` confirms against `transcript_full.jsonl` / `transcript.jsonl` with route-specific rows (hook-injected `SYSTEM_SDK` user input, or the older `agentapi` and `Stop`-hook envelopes) and oldest-first cohort allocation |
| Pi | The extension answers from its transcript metadata and in-process records |

`message.id` is a private UUID for correlating receipts. Show the model only `message.framed`, which is the sender line and the text. Optional `message.sent_at` carries the original aware ISO send timestamp from the inbox row, never the retry or receipt time. Core frames age at submission preparation when it exceeds 10 minutes; older callers may leave this field `None`. A provider that updates the age when it stores the row must preserve the message body and account for that first-line change when reading delivery evidence.

An optional `message_id_evidence(session, message_id, home)` hook supplies
positive evidence for the once-only update migration. Return `ok` with
`delivered: true` only for an exact message ID in that session's transcript under
the supplied recorded home; otherwise return `unknown`. The base implementation
returns unknown. Never match text or infer non-delivery. Core excludes accepted
wake prompts and records with receipts, reads outside the inbox lock, then
commits a confirmation only if the acceptance and saved session identity are
unchanged. It does not connect to a native service or infer a home from the
updating shell.

An optional `accepted_message_evidence(session, message_id, text, since, home,
framed=True, cohort=(), receipts=None, active_acceptances=())` hook returns `ok` with `delivered: true|false`, or `unknown` with a
named reason. Core calls it only after proving the accepting runner and child
have exited and a newer ready, idle launch uses the same session and storage.
The hook reads the accepting workspace and exact saved framing. `cohort` is a
snapshot of `(message_id, framed_text, accepted_at)` for the conversation's
acceptances, including already confirmed or final entries, read under the inbox
lock before calling the adapter. `receipts` maps those IDs to their saved, transcript-confirmed native receipt values from the same snapshot. The adapter also checks its own receipt files, which may not have reached the ledger. Exact prompt receipts reserve their stored occurrences before identical text consumes remaining rows oldest acceptance first. One row cannot confirm two messages, including copies of that row in another file. Exact attachment-ID rows belong only to that ID and consume no anonymous prompt occurrence. Missing row identity or ambiguous reservations keep text evidence unknown. An older same-body
acceptance with unrecorded framing has a `None` text in the cohort: text evidence
stays unknown, while exact-ID evidence may still confirm. Different bodies cannot
share a framed text row. `active_acceptances` lists cohort IDs accepted by the current live launch, from the same locked snapshot. An identical active acceptance without an exact receipt or attachment-ID row blocks anonymous text allocation: an idle status and a negative receipt read cannot exclude later publication. A later check can allocate again after that launch ends or its exact receipt is available. For older records,
`framed=False` supplies only the body, and an unknown workspace is an empty string
so every storage folder remains a candidate. Absence can prove loss, but a body match
cannot confirm delivery without an exact message ID. Unreadable or unfinished
transcripts must not become a negative answer; missing launch or process facts
prevent core from calling the hook. A proved loss is retained
as a final cancelled record with `final_reason: lost`, reported once by `--check`,
and never retried automatically.

The Claude adapter reads transcripts in one place, `harnesses/claude/transcripts.py`.
It finds a session's copies under the recorded storage, with the folder rule,
opens each through `open_regular`, and raises `Unreadable` when part of the
storage that could hold the session can't be read. Usage reads the newest copy
incrementally (`Transcript`). The evidence readers use `raw_rows`: every copy,
every non-empty line parsed or marked `DAMAGED`, fields as stored and never
deduplicated, because they look for copies of one row that disagree. A new
reader goes through the same module.

The Codex transcript provider reads rollouts through `harnesses/codex/transcripts.py`, independently of recovery's storage-absence proof. It validates every session identity header, checks copies by chained byte prefixes, and exposes only complete stored lines from a validated metadata snapshot. The native user-event echo authenticates a model-visible input without creating a duplicate prompt.

Native turn IDs guard end evidence; rollback markers count ordinary native input boundaries, including steers, independently of public turns. Their cut also trims proven pre-input context updates, skipping rollout bookkeeping and native-filtered response rows but preserving the prefix before the first input and stopping at non-context model items. Uncertain rollback or context boundaries fail closed, and earlier-generation readability uses the same checks as a read.

The release model table is generated by `scripts/gen_codex_models.py`; neither provider connects to the daemon or reads account caches. See [Codex's rules](../design/transcript-protocols.md#codex-rollout-rules).

## Turn events

A harness whose transcript core can group reports `TurnsStored` instead: `through`, the native ref of the newest main-conversation row the adapter has in that conversation, proved stored or, once its bounded wait ends, the newest it noted; `starting`, true when the engine starts a model call that takes in an input stored since the last report (a call the engine continues on its own, with no new input, sends a plain report); `ending`, `None` or the state (`finished`, `interrupted`, `error`) of the call that ended there; `command_ending`, `None` or the state of a command the harness ran itself without the model that ended there with no output row to say so (a `/compact` cancelled or failed); `attempts`, each stored row's ref mapped to the mv2 delivery attempt the adapter matched it to, for rows since its last report (an `mv2 slash` run counts), and, on the first report after a reload, for rows an earlier load delivered and recorded that this one didn't note; core uses an attempt only for a row it derives from that report, never for one already covered; `task`, once, the ref of the row it witnessed as the launch's startup input; and where the range starts: `since`, the previous report's `through`, on every report after the first; or `first`, on the first report after loading or after switching to a conversation the load hasn't seen, the first row the adapter noted there, which core places in the file itself. Core covers the rows from `first`, or after `since`, or after its own last covered row, whichever comes latest in the file, so a reload, or a time when no plugin followed turns, never replays older rows. Set `reload` on the first report after the adapter reloads within the same launch: core then covers after its own covered row for that launch instead, when no report of the launch went unstaged since that row, so the rows stored while it reloaded aren't skipped; otherwise from `first`. Read the range by file position: `through` can name a row the harness wrote without telling the adapter, such as a compaction's. Report one when the engine starts a call (it covers every input taken in at once), when an input is stored mid-call, when a call ends (done, Esc, an error), when such a command ends, after a local command's output or report is stored, after a compaction returns, and, for the old conversation, before recording a switch. Wait, bounded, until the rows up to `through` are stored, as for an end. Report no labels, kinds, turn IDs or sources: core groups the rows with the adapter's labels and derives the events ([design](../design/transcript-protocols.md#turn-events)). The labels mark a row the harness proves was typed in its terminal with `RowFact.typed`. An adapter with a saved index can implement `stored_turn_rows(session, after, through, *, reader=None)`: for each row after the cursor `after` up to `through`, its label, its turn's first row, whether it was typed, and its position. Return `None` when the index can't prove them; core then reads them with a bounded read in the host's worker.

A harness that reports each edge reports `TurnStarted` for the first input of a native turn, `TurnJoined` for a proven additional input, and `TurnEnded` once the last stored row is readable or the bounded wait has ended. Use the same internal `turn` token throughout and use `prompt` or `command` as the transcript reader groups it. The end state is `finished`, `interrupted`, `error` or `unknown`. A continuation without new input can end the same turn again with a later row reference. A reloaded adapter may report a join or an end for a turn whose start was missed.

In-session adapters send the ordered array to `runtime_update --turn-events-json` with `--turn-session-id` for the exact conversation. Each object has `type` (`started`, `joined`, `ended` or `stored`) and the corresponding fields from the dataclass. Send a known end with or before the status update that goes idle. A relay can instead drain `relay_turn_transitions()` as `(native_session_id, transitions)` without I/O. An optional `notify_turn_transitions()` in the relay context requests the same drain for edges discovered outside frame handling. Core stages the edges before the accompanying status event. The runtime status changes immediately, and the plugin host publishes the edges and status events in order.

Set `source` to `person` only when the native input proves a terminal composer or command, and to `harness` otherwise. Include `attempt` only as native delivery correlation. Core supplies a message ID only after a scoped match with a saved delivery attempt. A proved launch task has `source=mv2` and a null message ID. Core retries a busy inbox lock within the same bounded observation window. A verified command or retained answer can have that source without a message ID.

Set the adapter's `first_task` field only with native evidence that this input is the launch's command-line prompt. Core decides whether it was a task or a wake message. The relay context supplies `task_launch` and `wake_prompt`. An in-session caller can use `MV2_FIRST_TASK=1` for either. An adapter that identifies the exact wake can report its message ID as the start's `attempt`. Core checks the launch request and saved delivery attempt and attributes at most one wake opener per launch. Only a spawn task sets the public event's `first_task`. Report metadata only.

The host translates turn and row IDs through the same snapshot the transcript API uses, scoped to the conversation the adapter reported. A provider whose event IDs differ from transcript row IDs can implement `project_turn_event(session, view, transition, *, reader=None)` and return a `TurnProjection` with the exact validated row positions. Honor the supplied reader's deadline during storage reads and metadata indexing. A reported row can be retried briefly if storage lags behind the notification. Event references use the public `rows()` cursor and generation. When proof fails, the event keeps its place with `resolved=false` and null reference fields.

An adapter with a small persisted index can implement `turn_cursor_projection(session, transitions, *, reader=None)` in the host's projection worker. Return one `TurnCursorProjection` per transition, in order: the exact stored positions and nearest native references for the turn anchor and reported row, the anchor's own ref if any, the turn kind and whether the row is still pending. Use the same grouping and positions as the transcript API. Prove the index's prefix against the recorded storage and keep only projection metadata in it. Return `None` to use the bounded full transcript view if the index cannot prove the projection. Core builds the public cursor and checks ownership around the read.

An adapter can also provide `transcript_index(session, *, reader=None)` to prepare or refresh its private index. When a reusable worker cannot prove the cursor from its index, a separate worker calls this hook under the same deadline as the full read. The host runs these jobs one at a time and reaps the process after each job. Return `True` when the saved index is ready so the worker can retry indexed proof. An unavailable index can still fall back to the public view.

## Waiting prompts

`PromptProvider` supplies `waiting_prompts(session, executor)` and `prompt_outcome(session, answer, executor)` at `observe`, and `answer_prompt(session, answer, executor)` at `act`. Capability `answer` is supported only for a checked harness version with its answering connection running. Reading and answering are for a person or an explicitly authorized plugin; core refuses an agent caller, including one with stale identity variables. Focus does not block an answer.

`waiting_prompts` returns `NativeResult('ok', value={'prompts': [...], 'coverage': 'complete' | 'unknown', 'reason': ...})`. Each item is a `WaitingPrompt` or its dictionary form, with `PromptChoice` and `PromptQuestion` entries. Its opaque ID uses 1 to 128 ASCII letters, digits, underscores or hyphens and must identify one request in one launch and conversation; a UUID is recommended. An unknown or incomplete view must say `coverage='unknown'`, not claim that no prompt is open.

Report `PromptOpened(id=ID, kind=KIND, requires_waiting=BOOL)` as soon as an exact conversation can list a prompt. Report `PromptClosed(id=ID, kind=KIND, state=STATE, cause=CAUSE)` as soon as it ends. Send the transitions in order, including when a prompt opens and closes between two listings. Use the same ID and kind as in the listing. If a close is core's first view of a prompt, it records an open first. Set `requires_waiting=False` on that close if it belongs to a retained question. The close carries the outcome known at that point, with the same state and cause as `prompt_outcome`. The transitions contain no summaries, choices, reasons or answers.

An in-session integration passes the ordered array to `runtime_update --prompt-events-json` with `--prompt-session-id` set to the conversation it observed. Each object has `type` (`opened` or `closed`) and the corresponding fields above. The flags can accompany `--status`. Core logs and discards malformed or out-of-conversation prompt metadata while accepting valid status from the current launch. Send the close with or before the status update that ends the wait. The relay's optional `relay_prompt_transitions()` method drains the owning conversation's pending edges as `(native_session_id, transitions)` without I/O. If a poll discovers an edge without an accompanying frame, call the relay context's `notify_prompt_transitions()` on the relay loop. Core writes the events off the loop.

Before recording a status change away from `waiting`, core stages the relay edges it already admitted and checks exact closure receipts for any listed blocking prompts still open. For this check `prompt_outcome` receives `PromptOutcomeQuery(id=ID)`, a `PromptAnswer` with `metadata_only=True`. Return `NativeResult('ok', value={'closed': True, 'state': STATE, 'cause': CAUSE})` only when a receipt for that exact conversation proves closure. A receipt that records a submission without closing the prompt gives no closure proof. Read no native history in this mode. Core records a closure first when it has proof, and accepts later evidence for an end it could not see at the status change. During a stop, core accepts the current launch's reported edges and keeps the waiting status until exit is confirmed. It then closes the remaining prompts as `gone` with cause `stopped` before it records the status leaving `waiting`. If cancellation is refused and the last deferred report was working or idle, core applies it to the continuing launch.

Core reads a fresh list under the launch lock and validates the exact ID, status policy, answerability, offered choice, rule-saving authority and question answers. `WaitingPrompt.requires_waiting` defaults to true and must be a boolean. Only a question can set it false. Outside waiting, core lists only those questions; it still refuses permissions and other prompts that require waiting. A choice marked `saves_rule` is available only to a person. For callback prompts, the adapter validates again against its still-open native request, then calls `executor.write_prompt_answer(session, answer)` once. The executor accepts only the payload core admitted for that call; it publishes `prompts/ID.answer.json` exclusively, atomically and with mode `0600`.

Set `PromptChoice.meaning` to the choice's effect from `PROMPT_CHOICE_LABELS` in `harnesses/types.py`. Core supplies the canonical `short` label in the listing. Use the long `label` for details such as a rule's scope. `saves_rule` must be true for `allow_always` or `deny_always` and false for the other meanings in the table. For `other`, supply a nonempty printable `short` label up to 24 characters and set `saves_rule` to match the choice's effect. The choice ID still selects the exact native option, including when several choices have the same meaning. Older providers that omit both fields keep their long label and original rule-saving policy.

`WaitingPrompt.display` is a `PromptDisplay` with a printable `title` of up to 80 characters, an optional `subject` of up to 500 characters, and up to eight `lines` of 200 characters each. Adapters shorten text with an ellipsis before returning it. Keep secrets and answers out of display text and leave question options in `questions`. When an older provider omits `display`, consumers can use `summary`. The keys in `detail` are specific to the harness.

A retained question that does not require waiting is answered through ordinary native input. After reserving it for that input, its adapter returns `NativeResult('ok', value=PromptInput(id, text))`, with `id` exactly `prompt-` plus the prompt ID. A valid reservation closes the prompt even if delivery is subsequently refused or unconfirmed. The text is the native answer envelope, bounded to 128 KiB, with no NUL. Core accepts this recipe only for an admitted question with `requires_waiting=False`. The adapter must neither send it nor write an answer file. The existing complete-answer admission limit remains 64 KiB. For Codex async questions, the envelope contains only `questionItemId`, the bounded question title and the answer; it adds no options field or caller attribution.

Core permanently reserves the prompt, its input ID and conversation generation before asking for the recipe. It submits the transient text once through the same `native.submit_input` helper as ordinary delivery, under launch, delivery and prompt locks. This creates no inbox row and does not wake an agent. A new input may claim one restart of the native FIFO head, including a paused queue; it never selects its own tail ahead of earlier input. Focus does not hold an answer. The input text is never written to the core record, an event or an error.

For these input records, core reads `get_delivery` using the saved client ID. A bound executor is available only for the same live launch, conversation generation, harness, workspace, home and native service endpoint. Queued or accepted input remains `submitted`; only transcript confirmation makes it `answered`. The reason describes delivery to the conversation, not resolution of a terminal card. An `error` receipt with `definite_failure` exactly true proves non-delivery and becomes `refused`. That literal failure flag paired with any other state, or with transcript confirmation, is contradictory and stays `unknown`. Other errors or uncertain delivery are `unknown`, never `sent_first`. A result read never sends, claims a restart or changes its target. Confirmed input stays confirmed after a switch or stop. Unconfirmed input for the current conversation and generation blocks navigation; the refusal names the prompt and its `mv2 answer NAME --result ID` command. Navigation only reads this tracking, and callback answers keep their existing behavior. If delivery cannot be confirmed or disproved, the input blocks switching for that launch and generation. Ending that launch clears this record-specific guard; the normal native idle and empty-queue checks still apply.

Without a choice, every required question must be answered. An offered choice without question values is that decision, such as decline or cancel; if both are supplied, core validates all required questions and the adapter validates the combination. A choices-only prompt requires a choice.

A question can offer `takes_note=true`, independently of `free_text`. `PromptAnswer.notes` maps its question IDs to text; core trims notes and omits empty ones. An offered label plus a note is valid, including an explicitly offered Other label. A nonlabel answer plus a second note is ambiguous and refused. A note alone satisfies a required question only when it has no offered labels and accepts free text. A decision sent without question answers carries no notes; a decision sent with valid question answers may carry their notes. A secret question makes both its answer and its note secret.

The answer file contains schema `1`, `id`, `launch_id`, `native_id`, `choice`, `message`, `answers` (question IDs to arrays of values), `notes` (question IDs to text) and `allow_rule` (true only for a person).

Its additive `caller` field is core's validated `{kind: person}` or `{kind: plugin, name: NAME}`. Attribute answer text to that caller; an older file without it says only that mv2 answered, never that the person did. This metadata does not grant rule-saving authority.

An answer file proves to core that an attempt was handed over only when it holds exactly these fields, with no name repeated in any object, matches what the attempt's record reserved, and sits in the very prompts folder the record was read through (opened once, never through a link), whose agent folder the record's saved session names too; and only when that record keeps the answer in the shape core writes.

The complete answer file must fit 64 KiB as UTF-8 JSON, including schema, identities, caller and all answer values. Core checks the same envelope the writer publishes before reserving an attempt. An oversized answer leaves the prompt available for a shorter correction. The Codex file reader accepts 64 KiB and the Claude mod accepts 1 MiB; neither may reject a core-admitted file for size.

Codex typed responses and their corresponding question-result evidence have a separate 128 KiB limit. This covers values from the 64 KiB answer file, selected values from the 64 KiB native request, and bounded framing for at most 64 questions or form fields. Native request/detail parsing and public answer projections retain their 64 KiB limits.

The in-session part must match all identities to the request it still holds, recheck choices and rule-saving authority, and atomically take the file by removing it or renaming it to `ID.answer.taken.json` before acting; losing that operation means it must not answer from a copy it already read. Remove the claimed file promptly; core also cleans it after a known end or switch, or a terminal result, without treating a claimed answer as unsent. It must never pick up an old answer for the next prompt, even when the agent is waiting again. Raw secret answers live only in these transient files until consumed or closed, never in a public prompt, outcome, log or error.

A launch relay can use optional per-connection hooks for pickup. Core supplies `relay_context({agent_directory, launch_id})` from the runner's trusted request. Async `relay_run(send)` does bounded file reads off the relay loop, then calls `send(candidate)`. Under the same send gate as terminal replies, core calls synchronous `relay_claim(candidate)` to revalidate and return a JSON-RPC result response or `None`. It sends a result only on that connection's existing upstream socket, then calls `relay_sent(candidate, successful)`; an interrupted or failed send is uncertain and never retried. The synchronous claim and sent hooks must do no file I/O while holding the gate. Optional-hook errors use fixed diagnostics and leave ordinary terminal forwarding available. Async `relay_close()` is called once with a bounded wait; closing must fence any file worker that outlives cancellation so it cannot republish an open inventory. The adapter owns native request parsing and identity; core never chooses a native decision.

An optional async `relay_before_send(value)` runs under that same gate after the outgoing transform and before forwarding terminal input. It can await off-loop publication of a shared prompt winner. Failure prevents that frame from being forwarded; every matching terminal retry must establish a verifiable winner, including after the optional worker has stopped or cleanup has failed. An I/O failure rejects that frame with a fixed local error and keeps the terminal connection available. An unrelated terminal message keeps its ordinary path. After worker shutdown, only a verified stored terminal answer, reserved input or closed claim permits forwarding; unknown or unreadable claims still block it. Adapters without the hook keep their existing path.

Before dispatch, core reserves `prompts/ID.json` with safe audit metadata. That reservation prevents a concurrent or later caller from sending again, even after a crash or an uncertain response. Records omit the prompt's summary and detail and secret values; they retain the caller, kind, tool, choice, question IDs, offered nonsecret labels and outcome, and, for `prompt_result`'s `answer`, the nonsecret answer mv2 sends (its message, typed text and notes), within the record's 64 KiB, with a secret question's entry marked `{"secret": true}`. They say an answer was handed over only once its answer file was published (a regular file naming this attempt) or its input started. A prompt whose schema would leave the record no safe room is refused (`too_large`) before anything is reserved or sent, and a recorded reason keeps at most 2,048 characters, so the whole record stays within 64 KiB. When an answer's outcome changes, `agent.prompt` carries its ID, kind, tool, caller, state and cause. `outcome` is an alias for `state`.

`prompt_outcome` receives `PromptAnswer(id=ID)` without the answer text and must only read the original request's outcome, including after its launch ends. Return `NativeResult('ok', value={...})` with `state`, optional `cause`, `saved_rule` and `person_answer` (`choice`, its `message` for a choice that takes one, and/or `answers`). For an offered choice, report its ID in `choice`. Core takes its labels and meaning from the offered schema. Where the terminal action has no offered choice, report `choice` with a distinct ID, `label` and `meaning`. Core supplies the short label for a named meaning. For `other`, supply a nonempty printable `short` label up to 24 characters. A terminal-only choice carries no `message`. If the terminal answer is proved but the choice is still being recorded, return `state: person` with `cause: choice_pending` and no `person_answer`. Core can read again. Return `person` with cause `person` once the choice is known or can no longer be read. Say why if the choice could not be read. A missing outcome is `unknown`, not permission to submit again. Core accepts `answered`, `sent_first`, `person`, `gone`, `submitted`, `unknown` and `refused`; the first four and `refused` end the bounded wait, except `person` with cause `choice_pending`. `sent_first` means it was sent first but the harness does not confirm it took. A later explicit result read can change it to `unknown` for an observed contradictory effect (`contradicted`), or cancellation before a corresponding item effect (`interrupted`, `turn_ended`, `switched`, `connection_lost`). An absent or unreadable receipt does not erase it. There is no background settlement or second submission. `saved_rule` describes a choice that saves a rule, not proof the harness persisted it.

With no core answer record, `result()` still reads the exact prompt's native closure and current inventory. It reports the person's answer, closure or replacement; a still-open prompt is `refused` with cause `not_answered`, and a stopped agent is `gone` with cause `stopped` unless the harness proves a terminal answer. For a stopped agent, core reads retained prompt evidence without a live executor and requires the adapter's metadata-only `PromptOutcomeQuery` to confirm closure for that prompt in the bound launch and conversation before returning `person`. If no evidence identifies the ID, the reason names that unknown ID. A stop that closed an unattempted prompt says mv2 sent no answer. This path neither reserves an answer nor changes answer files, records, events or session bindings.

The fresh inventory takes precedence when it still lists the prompt. A closure without a known cause gets neutral wording; it does not imply the person answered. A damaged record stays an error. An inconclusive read is `refused` with cause `unconfirmed` or `busy`; it never invents an earlier mv2 submission.

For callback prompts, outcome reads use the in-session part's small files while the prompt is open. Claude's mod events omit the stored decision's call identity, so after closure its adapter reads the exact call's rows from the transcript offset captured when the prompt opened, capped at 16 MiB. An unknown outcome may repeat that bounded tail on a later poll or result read; it never scans the whole transcript on each poll. Keep a short closed-prompt receipt even if mv2 never answered, so a late answer can report that the person already did. After a proven stop or switch, core can atomically remove a still-unclaimed answer and report `gone`; if the native reader took it first and no receipt confirms what happened, the result stays `unknown`.

A closed receipt can include both `choices` and `questions` in their original public schema, without tool detail, so core can interpret a person's answer even when mv2 never attempted one. Core returns `person_answer.choice`, offered labels under `person_answer.answers`, and nonsecret typed question values under `person_answer.typed`. The combined result is bounded to 64 KiB, with `truncated=true` if needed. It omits secret answers, ambiguous duplicate question IDs and refusal messages. A person's nonsecret typed answers may be kept in the prompt result record; they never enter events, logs or errors. Without a trustworthy schema core cannot expose question answers. For a person’s native question note, the adapter returns `person_answer.notes` keyed by question ID; core exposes nonsecret offered notes under `person_answer.typed`, even when direct-answer `free_text` is false. Submitted notes never enter audit records, events, logs or error text; secret notes also stay out of person receipts and comparison hashes.

Known causes include `person`, `interrupted`, `turn_ended`, `stopped`, `switched` and `replaced`. Core adds safe reasons and names the currently open IDs when a fresh read proves that an old ID was replaced. Unconfirmed submission stays distinct from a refusal before sending and suggests reading the result, never sending again. See [the design](../design/waiting-prompts.md) for each harness's outcome evidence and limits.

An adapter's bounded `reason` is retained for a known nonsecret prompt and must be an authored explanation, never copied command, prompt or answer text. For secret questions and stale IDs without a known schema, core uses only the structured cause and a safe explanation; it cannot redact a discarded secret from a later free-form receipt.

## Command harnesses

A schema-1 `harness.json` runs any CLI without Python code:

```json
{
  "schema": 1,
  "description": "My agent CLI.",
  "spawn": ["my-agent", "--session", "{session_file}", "--system-prompt-file", "{bootstrap_file}", "--", "{task}"],
  "resume": ["my-agent", "--session", "{session_file}", "--system-prompt-file", "{bootstrap_file}"],
  "model_args": ["--model", "{model}"]
}
```

Put it in `harnesses/NAME/harness.json` in a universe or template, then run `mv2 spawn --name worker --harness NAME`. The session mode defaults to `file`, so resume refuses to start when the CLI never wrote `{session_file}`. mv2 inserts `model_args` before `--` when a model is chosen. [Files](../reference/files.md#schema-1) lists every field and placeholder.

A command harness has no bridge. Send it messages with `--delivery inbox-only`, and the agent reads them with `mv2 inbox`, as its bootstrap tells it to.

## Add a built-in adapter

1. Create `src/multiverse/harnesses/NAME/__init__.py` with a subclass of `ConfiguredAdapter` (`harnesses/base.py`). Set `package = Path(__file__).parent`, `family`, `supports_bridge`, `resume_prompt_args` if the CLI takes a prompt on resume, and `storage_env` for variables that locate its native sessions.
2. Add `defaults.json` next to it, with the `spawn` and `resume` argv, `model_args`, `unset_env`, `session` and any `bootstrap`. End the `spawn` argv with the initial prompt. mv2 drops it when there is none.
3. Override the methods your harness supports, and override `capabilities` to match. Decide what an unset `inbox_bridge` means. Claude and Codex treat it as auto.
4. Register the class in `BUILTINS` in `harnesses/__init__.py`.
5. Add `templates/base/harnesses/NAME/harness.json` (`{"schema": 2, "adapter": "NAME", "settings": {}}`) and a short `README.md` for agents.
6. Add any new asset types to `package-data` in `pyproject.toml`. JSON and TypeScript are already included.
7. Record the version you tested in [compatibility](../reference/compatibility.md), and describe the harness in [the harnesses guide](../use/harnesses.md).

## Test an adapter

| Test | How | Example |
| --- | --- | --- |
| Contract | A stand-in adapter that implements only `HarnessAdapter`, patched in for `harnesses.load` | `FourthAdapter` in `tests/test_operations.py` |
| Argv | Build a `LaunchContext` and `SessionHandle`; check model flags, literal prompts and refused resumes | `tests/test_adapters.py` |
| Real launch | A fake executable in `settings.executable` that records its argv, on an isolated tmux socket | `HarnessLaunchTest` in `tests/test_harnesses.py` |
| Integration | The bridge's own offline tests | `claude plugin test` for the mod; `tests/pi_bridge_test.mjs` for Pi |

Tests must never touch a person's own native state, and Codex tests use isolated homes. See [testing](testing.md).

## Transcript reading

The optional `TranscriptProvider` methods are observe: `transcript_view`,
`transcript_bodies` and `transcript_readable`. Without them, transcript reads say
that the harness does not implement the protocol yet. Core pins a reconciled
`SessionHandle` and releases its locks before asking the provider. The supplied
reader exposes only a deadline and `check()` for the pinned identity; it has no
native transport or process controls.

`transcript_view` returns a `TranscriptView`: row facts in stored order, history
indexes in conversation order, the context boundary, tip, gap and `summary`, the ref of the harness's own
compaction summary row when something before it was never stored or is gone. Rows before it that are still reached stay on the history. Facts carry
labels and positions, never bodies. A position changes if preceding bytes change
and stays valid when rows are appended. The optional `TranscriptView.replaced` lists distinct indexes into `view.rows` on the history. Those rows stay in history and are out of context even when they follow `context_from`. Where the harness itself fills in or empties
old rows in place, build it from what stays, such as a row's number and creation
time, and set `TranscriptSource.stable_rows` to false: a position says where a row
is, not what it holds. `transcript_bodies` reads only requested
indexes and raises the content-free `TranscriptRowsChanged` if their bytes no
longer match the view. `transcript_readable` checks a recorded earlier generation.
Bodies are fresh dictionaries on every read; core hands them to the caller without
copying their contents again. Providers may reuse the same immutable view object
while its source, facts and history are unchanged, but must return a new object
whenever any of them changes. Core keeps a bounded cache of that view's analysis
and turn membership, never of session authority or bodies. Identity is checked
before and after each page; a provider's per-row loop can check only the deadline
between those page checks, without re-reading agent records for every row. All reads use the pinned native ID and
storage. An unrecorded home can be resolved from inherited values only inside
that agent's own session. A provider can set `TranscriptSource.retry` when an
unavailable transcript may appear shortly, such as before its first write.
Set `TranscriptSource.native_absent` to `True` when the native transcript file is
confirmed absent, or `False` when the file exists but cannot be served (forbidding
stored fallback). For a retryable absence with `native_absent=True`, an earlier
generation can fall back to the store; the current generation needs both its exact
launch proven stopped and a watermark from reading its own native file (stopped
alone is not enough).
Set `TranscriptSource.refs_reused` when a new row can take an old row's ref,
as after an Antigravity rewind. Core then gives no place to resume when a cursor's
row is gone, in every view the adapter returns for that transcript. Such an
adapter lists stored rows in the order they were written, and never puts a
discarded row back on the history: core relies on both to find a safe place when
the row is still stored.

Set `TranscriptSource.position_tips` when the view hook accepts an internal `TranscriptPositionTip` alongside plain tip refs. End the returned history at that exact row in the pinned session, or raise `TranscriptRowsChanged` if the stored position is missing or ambiguous.

A turn edge with a reported row can retry that read within the existing event
deadline. The working status can publish while the row is still being proved.

Core owns the opaque cursor envelope, generation selection, filters, page limits
and turn grouping. Each returned row names its turn at the selected history tip;
an abandoned row has no turn. Commands and their output can interleave with the
rows of a prompt turn, so a caller need not reread each turn to group a history.
Bodies larger than 16 MiB are metadata stubs; metadata-only pages never read bodies. A prompt finishes from a later prompt or timestamped
native end evidence, never from runtime idle status. Commands retain their own
output while later responses remain with the current prompt. Turns, including
the preamble, are listed by their first row in history order. See the
[transcript design](../design/transcript-protocols.md) for the history and
replacement rules, and the [plugin API](plugins.md) for the public read methods.

## Transcript normalization

The optional `NormalizerProvider` methods are all observe: `normalization_options`, `to_normalized` and `from_normalized`. Without them, normalization reports unavailable. An adapter whose normalized reader uses a richer native source than its ordinary row reader may also implement `NormalizationViewProvider.normalization_view(session, *, tip=None, reader=None)` (observe), returning a `TranscriptView` for normalized reads (using `position_aliases` when cursors minted from `transcript_view` must resolve against the richer view's positions). A `TranscriptView` may also supply `row_ids` (same length as `rows`, unique non-empty strings or `None` for rows that never emit entries) to map view rows directly to `NormalizedRowRecord.native_row` when `RowFact.ref` does not match it. On normalized reads, core sorts `view.history` into stored order and places `context_from` at the compaction row that `view.context_from` pointed to, so kept originals stay before the compaction (out of context, since `Compaction.kept` already holds them) and entries from the latest compaction on are in context unless their row is in `replaced`.

- `normalization_options(environment=...)` returns `NormalizationOptions`: which `schema_version` and `catalog_version` values the adapter supports for reading (`read_schema_versions`, `read_catalog_versions`) and writing (`write_schema_versions`, `write_catalog_versions`), plus `reason` when unavailable.
- `to_normalized(request, reader=...)` takes a `NormalizeReadRequest` built by core over the pinned `SessionHandle`, optional `TranscriptView`, core-selected whole-turn slices (`NormalizedTurnSlice`, with `row_indexes`, `refs` and public `cursors`), the caller's explicit `tip` when passed, media/body byte limit (`max_bytes`), scrubbed `environment`, scoped `delivered_ids` (wire client/message IDs submitted to this conversation, for harnesses whose transcript does not mark mv2 deliveries), `launch_times` and optional adapter-owned incremental `state` (plain JSON-safe mapping so future storage can persist it across processes). It returns `NormalizeReadResult` with normalized `Turn` objects, the `schema_version` and `catalog_version` produced, optional envelope metadata (`cwd`, `title`, `system`), `lost`, `truncated_turns` (when stopped early on `max_bytes` at a whole-turn boundary, always emitting at least one turn when requested turns are non-empty) and optional updated JSON-safe `state`. On an incremental read (`request.state is not None`), `turns` may also include earlier turns modified by newly stored rows (for example, a late tool result updating its call's turn), which the caller replaces by turn ID.
- `from_normalized(request)` takes a `NormalizeWriteRequest` (`transcript`, `model`, `cwd`, optional `home`, `settings`, scrubbed `environment`, optional verified `TargetProvenance`, and optional `native_id` and `now` for deterministic output). When `model` is `None` and the harness configuration sets no `default_model`, core keeps `model=None` so the adapter resolves its own default from `settings` or its target configuration; when `home` is given, core also sets the adapter's primary `storage_env` variable in `environment`. It is pure and writes nothing to disk, returning `NormalizeWriteResult(native_id, files, lost, written)` where each `NormalizedFile` holds a POSIX path relative to the harness's home and raw bytes. Optional `written` (`NormalizedWriteBoundary`) reports `through` (the last written native row ID), `rows` (`WrittenRowLink`s mapping written native rows back to source `(turn_index, entry_index, kept_index)` so rewinds into the written prefix resolve to the original stored entries), optional `preamble_started_at` (start timestamp for a metadata-only written preamble so store-only reads keep it) and optional JSON-safe initial `state` for `normalize_incremental`. Set `WrittenRowLink.turn_ref` to the turn ID the new session's own view gives that row: one ID per turn in the new session, `'preamble'` for rows before the first turn, or `None` for rows outside any turn (session metadata). Set `WrittenRowLink.turn_kind` on every row with a `turn_ref` to the turn's kind in the new session (`'prompt'`, `'command'` or `'preamble'`), from the same grouping code; core stores it at write time over the source turn's kind (falling back to the source kind, or to `'prompt'` for a turn without entries when core has no readable target row to classify it from, when omitted). Setting `turn_ref` on any link puts the whole boundary under those rules, so core stores written turns under the writer's IDs and kinds, preserves file entry order, splits or merges turn details and usage across target turns, and keeps unlinked source entries on the preceding written row.
- `IncrementalNormalizerProvider.normalize_incremental(request, reader=...)` (observe) feeds core's stored normalized transcript (`state/agents/UUID/normalized-2/`). Background catch-up runs off every status/report path in the plugin host (`runtime/normalized_sync.py`), and explicit reads catch up within their read deadline before returning. It takes a `NormalizeIncrementalRequest` (`session`, optional `view`, `generation`, scrubbed `environment`, `delivered_ids`, `launch_times`, prior JSON-safe `state`, `written_through` for skipping a prefix mv2 wrote, `known_rows` — a membership/truthiness container valid during the call for matching copied/forked conversations under the same row IDs, `account`, `mcp_servers` and optional `max_rows`). It returns `NormalizeIncrementalResult`: `rewinds` (`NormalizedRewind`, applied first — either cut-point `cut_after_row` / `cut_before_first` with `source_native_id`, or explicit `off_rows` / `on_rows` from the harness's link walk; a copy takes over a cut-point rewind only if it names `cut_by_row`, so a cut-point reader should always give it, whereas a reader that names rows (`off_rows`, `on_rows`) must report a copy's own), `rows` (`NormalizedRowRecord` for every processed native row in order, including zero-entry rows so cuts targeting them resolve; set `shareable=False` when the row must never be offered to other sessions), `updates` (`NormalizedEntryUpdate` replacing or late-inserting an earlier entry at its original position, with `part_index=None` treated as `0`, optional `caused_by_row` so a rewind cutting that contributing row reverts the update or late insertion, and never altering `abandoned`), `turns` (`NormalizedTurnMeta` declarations/patches with independent `started_at` and `ended_at`, `clear` to unset fields back to `None`, and optional `caused_by_row`; a turn detail that settles later, such as `end_state`, needs `caused_by_row`, or a rewind can't take it back), `matched_rows` (copied rows matched without re-normalizing and aliased under the new `native_id` so a trailing `cut_after_row` or later rewind can name them without leaking a fork's turns back into the original), `matched_row_turns` (for each matched row, the reading session's own turn for it: a turn ID, `'preamble'`, or `None` when the row stands on no turn of this session, such as off its history or outside every turn; a row left out triggers the own-row fallback, replaying the batch on the same view with that row excluded from `known_rows` so the reader emits every excluded row as the session's own, never taking another session's turn; returning an empty batch or ending the replay (`has_more=False`) without those rows on the same view fails with `Unavailable` (`state='error'`)), `row_order` (optional batch file order of all `matched_rows` and `rows` IDs when shared and own rows interleave; empty puts `matched_rows` before `rows`), `row_aliases` (`(alias_row_id, existing_row_id)` pairs for in-place ID rotation such as double rewinds), envelope metadata (`cwd`, `title`, `system`, fallback `gap` and `summary`), `lost`, next JSON-safe `state`, `written_matched` (true when the reader verified the written native prefix directly with no new rows to emit, proving the native file existed for core's native-read watermark), `has_more`, `unresolved` (true when unrecorded cleanup left no unique watermark match, never treated as a rewind), and `unshared` (true when this session's rows must not be matched against or offered to other sessions; once committed it persists for the session and leaves `known_rows` empty on later batches). When the native transcript is readable, core takes history order, `tip`, `gap`, `summary`, cursors, divergence and in-context boundaries from `transcript_view` / `normalization_view` and reads only the selected page's content from the store; the store's own marks apply where native storage cannot answer (deleted rewound rows, unrecorded retention cleanup, written prefixes, or a deleted native file).
- Readers store every entry with its own native row and report only their own rows and changes caused by their own rows (never re-reporting shared `matched_rows`). `NormalizedRowRecord.parts` names each entry's stable block place in that row (unique non-negative integers, independent of file length or other branches). `NormalizedRowRecord.result_links` (keyed by storage part index) and `NormalizedEntryUpdate.result_link` carry an optional `NormalizedResultLink(call_row, answers=False, in_call_turn=False)` pointing a `ToolResult` at the physical row holding its `ToolCall`: core pairs on `(call_row, ToolResult.call_id)`, clears `ToolCall.unanswered` at read time only when an active linked result sets `answers=True`, drops linked results whose `call_row` was left by a rewind, moves `in_call_turn=True` results into their call's turn at their own row's history position (with their own row's `in_context` and cursor, and moving a result stored before its call immediately after that call), and remaps `call_row` onto target written rows in `record_written_session`. Changes by a later row (`caused_by_row != native_row`) are keyed by `(native_row, part_index, caused_by_row)` across sessions sharing both rows, with the last active causing row winning and differing content resolved by the causing row's proved fork ownership; same-row revisions (`caused_by_row == native_row`) keep the latest stored version. Compaction `kept` entries whose `ref` names a stored row are read only while that row is active in the session (with mv2-written compactions scoped per compaction). Legacy cursors from `normalized/` (`mv2-norm-v1:` and `norm:` inside `mv2-row-v1:`) raise `Changed('rewritten', resume=None)` after agent and generation validation; ordinary native cursors stay readable.

Both read requests carry sorted `launch_times` from the agent's retained launch requests. Spawn, resume and wake save the launch's `started_at` before releasing its runner. Older requests without a timestamp contribute no entry.

For one-shot runs, `RunOptions` also reports `normalized_schemas` (which normalized `schema_version` values the adapter accepts in `RunRequest.messages` beside `RunRow` and `RunMessage`) and `normalized_media`. See [transcript normalization](../design/transcript-normalization.md).

## One-shot runs

The optional `RunProvider` exposes `run_options(environment=...)` (observe) and
`run_plan(request, environment=..., run=...)` (spend). A plan contains an argv-only
`CommandSpec`, bounded `RunFile` declarations and either a pure `interpret(RunOutcome)` function or a caller-side `dialogue(RunChannel)` for a private stdio process. The channel sends and receives bounded JSON objects; the supervisor never loads adapter dialogue code. A plan may declare disposable child directories and borrowed `RunLink` targets inside them. Core removes those trees without following links, only after proving their producers stopped. It describes no agent launch, shared service or attachment. The adapter makes
no files and starts no process. Core checks the model and effort before asking
for a plan; an unverified but accepted model may run. Unsupported harnesses return
an unavailable result without spending.

The environment is a snapshot selected by the caller, including an agent's
proven storage when requested. `None` means unset and an empty string stays empty.
Core removes inherited mv2 and harness session identity after every overlay.
The adapter receives the same snapshot for options, model checking and planning;
it must not read the caller's environment again. Routing beyond storage is the
calling process's and the harness settings', as described in the
[plugin API](plugins.md).

Core chooses a private directory under the initiating user's
`~/.multiverse/runs/PLUGIN/AGENT-OR-HARNESS/UUID`. This also works when
`~/.multiverse` is the universe. The complete run directory must stay outside
agent folders and every universe's `state/`, `subverses/` and `trash/`
namespaces, which mv2 scans, moves or removes. Core resolves both the destination
and those protected folders before comparing them, including when a namespace is
a link. Options check this plugin's selected owner directory; execution checks
the full path including the fresh run UUID before preparing the provider. The
same location rule applies to both, so an unsafe location reports unsupported
without probing the provider. A home managed as a dotfiles repository
is allowed; the provider disables project settings and instructions for the run. Files are relative to that directory, or one declared session file under
the adapter's selected store. That store file names this run's UUID. All files
are created exclusively with private permissions and a metadata-only ownership
journal precedes their contents. Core removes only files with the recorded file
identity and empty folders it created inside that run and its declared store
path; shared nonempty store parents stay put. The plugin and owner namespace
folders above the run directory are removed once empty, only while their recorded
identities still match. A short, bounded lock on the persistent run root coordinates
namespace creation and removal so cleanup cannot unlink a new run's open parent;
no lock spans the model call. Another run keeps these folders nonempty, and the
last run removes them. Older journals without namespace identities leave those
parents alone.

A disposable supervisor owns the child's new process group. One deadline covers
preparation, execution and interpretation; cancellation, timeout and the calling
worker's death stop that group with TERM then KILL and bounded cleanup. The leader
is not reaped until group cleanup, so a reused PID grants no control. The native
child waits behind a gate until its process identity is saved. The calling
process, the supervisor and the child each have their start recorded, and an
unavailable lookup of any of them (one `ps` can take seconds on a loaded machine)
is retried for at most 5 seconds within the run's remaining deadline, still
checking cancellation and scope; a start still unknown then refuses the run. This
retries only observation; the native command has not started. Agent and
universe folder identities are captured before the API reads the agent's storage
and checked after that read and the preliminary options probe. The same immutable
snapshot is carried into core and checked before preparation and spawning, while
waiting and before returning; replacing a folder cannot establish new authority
for storage read from its predecessor. No agent lock spans the run, and removal never
recreates the agent folder. A run cannot change its runtime, binding or inbox.

Input and prepared file content are bounded to 32 MiB, stdout to 16 MiB and stderr
to 64 KiB. Overflow is a failure, not a truncated success. Replies stay in memory;
errors carry only a bounded native diagnostic or a content-free core reason.
`RunReply` and `RunFailure` carry elapsed time and any known usage and cost for the
plugin's metadata-only run record. For an `ask` that runs through `run_once`, `RunOptions.code` and
`RunFailure.code` carry its refusal code where the harness knows one; a run's own outcome is still its `kind`. Core never retries the native command. The next run performs a
bounded, silent sweep of leftovers only when all recorded producers are proven
gone and all file ownership still matches. After the supervisor records that a run
ended, the calling dashboard or plugin worker need not exit before cleanup. A
cleanup problem does not discard a successful reply: the journal stays for the
next sweep and `mv2 doctor`, which reports leftovers without deleting them.

## Pane display

The optional `PaneDisplay` method `display_pane(text)` is observe. The dashboard inspector's live pane passes each capture of an agent's pane through it, before it keeps the last 100 lines. Claude, Codex and Antigravity implement it; without it, the live pane shows the capture as it is. `mv2 inspect` keeps every row of the terminal.

- **Pure.** It is a function of the text alone, run on every refresh. It reads no files, starts no process and uses no network, and its cost stays linear in the size of the text.
- **The input box and what is under it.** It drops the input box with any text typed in it, and the rows the harness draws around it: rules across the pane, status rows or footer, hints, tips and blank padding. It never drops or rewrites conversation text, so a line of dashes in the conversation stays.
- **Unchanged when unsure.** A screen it doesn't recognize comes back unchanged: a dialog in place of the input box, which the person answers in the pane, a narrow pane or another release's layout.

Core shows the raw capture when the adapter has no `display_pane`, fails to load, raises, returns something other than a string, returns nothing for a non-empty capture, or returns lines that aren't a subset of the capture's lines in their order. A broken adapter can't blank or rewrite the pane. `tests/test_pane_display.py` keeps screens of each checked release with the lines they should show, so a release that changes the screen fails a test.
