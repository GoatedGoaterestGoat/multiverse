# Compatibility

mv2's requirements and the harness versions it was checked against are listed here. Version numbers appear only on this page and in the README's badges, and other pages link to it.

## Requirements

| Requirement | Version | Notes |
| --- | --- | --- |
| Python | 3.11 or newer | `uv sync` or `pip install .` adds the Python dependencies, `pillow>=11,<14`, `textual>=8.2.3,<9`, `websockets>=15,<18`, and `zstandard` below Python 3.14. Python 3.14 and newer use the built-in `compression.zstd`. |
| tmux | 3.2 or newer | Every agent runs in a tmux pane. mv2 was tested with tmux 3.6a on macOS and 3.4 on Linux. |
| Platform | macOS or Linux | Windows isn't supported, because mv2 needs tmux and POSIX file locks. |
| Harness CLI | See below | Install and sign in to at least one of Codex, Claude Code, Antigravity CLI or Pi. Codex is the default harness. |
| Git, uv | Any | Only `mv2 update` needs them. It needs a Git checkout of mv2, and it syncs its environment with `uv sync --locked` when `uv` is available. |

## Checked harness versions

| Harness | Version | What was checked |
| --- | --- | --- |
| Codex CLI | 0.180.0 | Launch and resume, startup screens, delivery and queue reporting, observed model and effort, waiting prompts and asynchronous questions, private runs, and the navigation limits below. |
| Claude Code | 2.1.358 | Launch and resume flags, the multiverse mod, and the input box the dashboard's live pane leaves out. Resuming needs 2.1.267 or newer (`--system-prompt-snapshot`). |
| Antigravity CLI | 1.6.7 | Launch and resume flags (`--add-dir`, `--conversation`, `--model`, `--effort`, `--settings`, `--prompt-interactive`, automatic `--no-server` on `1.6.0`+ so personal `sharedServer` settings stay isolated in an embedded server; `--hub`, `--hub-port`, `--server`, `--no-server=false`, explicit harness `sharedServer`, and personal `sharedServer` with unreadable CLI version refused), bootstrap and `--add-dir` directories, session-only `--settings`, shell-callback handoff, `statusLine` turn state (including `phase retired`; `statusLine` carries no root-conversation marker and `authenticating` stays `unknown`), `PreToolUse` / `PostToolUse` `ask_question` waiting status and custom `statusLine` preservation, subagent root-binding preservation, live conversation rename and hook title sync (`ConversationService/UpdateConversation`, manual `/rename` preservation), hook-injected user messages (`PreInvocation` and `PostInvocation` `injectSteps`, with `force_continue`), `Stop`, resumed root conversation hooks, the `agentapi send-message` wake ping, delivery confirmation, usage (`mv2 get-usage`), observed model and effort from `transcript_full.jsonl`, SQLite `conversations/<uuid>.db` (`PRAGMA user_version = 1`, `step_format = 0`, WAL live, no `.db` created before the first prompt, `.db`-before-JSONL commit ordering), workspace-relative `permissions.deny` enforcement (file tools and sandboxed shell commands) with the OS sandbox on, `--model` with `--effort` (including `none` in raw args), unlisted-model launch refusal against `agy models`, missing-conversation resume refusal, workspace-trust refusal (standalone recheck on `1.6.6` no longer runs tools behind the unanswered trust dialog, upstream issue `#2223`; mv2 keeps its read-only `trustedWorkspaces` guard for older releases and defense in depth), and the composer and stacked footer the dashboard's live pane leaves out (`1.6.7` delta verified offline changelog/help/models/binary diff and live auto `--no-server`, hooks/`statusLine`/pane, queued follow-up, subagent root binding, and `.db`; full rename/retire/sandbox/`#2223` checks last ran live on `1.6.6`). The bundled model catalog (`harnesses/agy/models.json`) keeps the subscription models listed on `1.6.7` (unchanged from `1.6.6`, including `gemini-helium`, `claude-opus-5-5`, and `claude-sonnet-5-5`, with `Gemini Neon`, `Gemini Carbon`, and `Gemini Hydrogen` display names), `gemini-pro-orchestrator-argon` last listed on `1.5.30`, the non-subscription models last listed on `1.5.18`, and earlier models (`gemini-4-argon`, `gemini-pro-orchestrator-g1-pro`) last listed on `1.5.16`. Canceled/continued tool rows (`status: CANCELED`, `ERROR`, `RUNNING`) from `transcript_full.jsonl` and glob ignore in `permissions.deny` were last checked live on `1.5.22`, a prompt typed during a tool call (held until the turn ends), a background task's notice taken in right after a reply and turn projection from `transcript_full.jsonl` on `1.5.18`, and queued-prompt reporting on `1.5.17`. |
| Pi | 0.84.3 | The integration and its optional bridge extension. |

The [Codex 0.180.0 audit](../design/harness-adapters.md#codex-01800-compatibility-audit) lists what was checked and the limits found. The bundled Codex catalog defaults to GPT-6.3-Astra. The base and Silicon23 templates explicitly select GPT-6.2-Sol. Silicon23 offers GPT-6.3-Astra under the name Astra.

Codex features are attempted on newer releases using the same request, reply and session checks. Startup watches the current pane for the known composer and ownership refusal layouts on any release. If the screen stays unrecognized, mv2 reports that startup could not be confirmed from the screen and uses process readiness.

Connected Codex terminals can use native `/btw` when their client and daemon support ephemeral forks. The relay checks the request and reply on every release. The full-access side chat passed on 0.180.0. Codex can refuse a workspace-write side chat when the fork does not confirm the saved grants or workspace.

On 0.180.0, plain resume or wake can fail before input if Codex cannot confirm an `--add-dir` path in the saved thread's runtime workspace roots. A connected launch with unchanged settings can still rejoin its conversation.

When checking a new Codex release, also regenerate the adapter's bundled model catalog from that release's source and review changes to the rollout format.

Codex `ask` and one-shot runs were checked through 0.180.0. The planned executable and the private server greeting must agree. To check a release, capture empty tool inventories in a private process, home and workspace with the trimmed same-model catalog and explicit feature settings. Verify that MCP, hooks, plugins and new instruction discovery stay off. Check copied same-model history and encrypted reasoning, validate the `auth.json` and `auth.lock` link targets without reading or logging credential contents, and prove cleanup after success, timeout, cancellation and startup failure. Regenerate the private catalogue with `scripts/gen_codex_run_models.py SOURCE --version VERSION` and run `tests/run.py --live test_codex_run_native` alongside the replay, ask and cleanup tests.

Following in-terminal Codex `/new`, `/clear` and `/resume` requires matching CLI and daemon versions on the owning verified bridge, an explicit selection, and exact workspace and grant evidence. Codex 0.169.0 and later report environments. Navigation on those versions requires an ordinary root conversation with one built-in local environment and exact workspace and runtime roots. Run `tests/run.py --live test_codex_navigation_native` with a private home, daemon and local provider, alongside relay and lineage tests. Check idle and empty-queue refusal, callback identity, lineage, original receipt targets, and frontend loading failure after RPC success.

Two 0.180.0 navigation limits were found. The stock remote TUI sends `thread/resume` with a null `cwd` for the picker, just as it does for reattach and reconnect. The captured request fails mv2's workspace check. Use an ordinary `mv2 resume` for that conversation. Codex also defaults eligible OpenAI workspace-write sessions with on-request approvals to `auto_review`. mv2's mapper can preserve the `user` reviewer and refuses a switch with unrepresentable grants. Explicit `/new` and `/clear` passed with the `user` reviewer and a verified local environment. See the [source and checks](../design/harness-adapters.md#codex-01800-compatibility-audit).

Codex waiting prompts and asynchronous questions require matching CLI and daemon versions and the current verified prompt relay. A disposable native test on 0.180.0 verified offered command approval and Cancel, a typed blocking answer, an asynchronous question answered across turns by exact question ID, and a sandbox retry with a distinct approval callback and a stale reply refused. File-change approvals, granular permission grants, MCP elicitation, and live prompt routing in review and side conversations were covered by schema or fake-relay checks. Run `tests/run.py --live test_codex_waiting_native` with a local provider alongside `test_codex_prompts`, `test_codex_async_prompts` and `test_relay_connections`. A resolution notification alone cannot identify which reply Codex used.

Codex observed model and effort use the latest primary turn context outside review. Missing or malformed observations stay unknown. Bridge readings require matching CLI and daemon versions. The 0.180.0 audit checked both fields.

Codex durable delivery and turn observations require matching CLI and daemon versions and the owning primary bridge. Delivery uses the native user item and exact client ID. The bounded delivery check remains available when the bridge misses the event.

Codex queued-prompt reports require a matching native greeting, exact thread and client IDs, and a complete, bounded `thread/queue/list` read. A partial or failed read stays unknown. The two-second check never starts, resumes or changes a queue. The 0.180.0 audit checked the native after-turn queue and FIFO delivery.

Automatic steering for a Persistent follow-up requires a verified working primary turn with the right model and effort. The daemon greeting and recorded version must match. The active turn is checked again before sending.

When checking a new Claude Code or Codex release, also add its screens to
`tests/fixtures/`: real captures, or Codex's renderer snapshots labelled as
such. Then run `tests/test_pane_display.py`. The dashboard's live pane must
still leave out the input box and the rows under it, and keep dialogs
unchanged.

Other releases may behave differently. The Claude Code mod API is early access and can change between releases.

## Bridge feature minimums

| Feature | Needs | When the requirement is missing |
| --- | --- | --- |
| Claude bridge (the multiverse mod: message delivery, status, receipts, `ask`, status line, compaction) | Claude Code 2.1.333 | With `inbox_bridge` unset, the agent launches plain and `mv2 inspect` shows why. With `inbox_bridge: true`, the launch fails. A version mv2 can't read counts as new enough. |
| `/multiverse` typeahead in Claude's prompt box | Claude Code 2.1.292 | The typeahead isn't loaded, but the `/multiverse` command works without it. A version mv2 can't read also skips it, unlike the bridge: Claude refuses a plugin that uses an event it doesn't know, and suggestions aren't worth that risk. |
| Codex bridge | A working CLI, app-server and relay | With `inbox_bridge` unset, mv2 falls back to plain if the bridge cannot start. mv2 records both versions at launch. |
| Codex in-terminal conversation navigation | The owning verified bridge with matching CLI and daemon versions, and exact workspace and grant evidence | mv2 refuses a conversation switch that cannot be verified. Plain and fallback launches have no relay to follow a switch. |
| Codex waiting prompts | Matching CLI and daemon versions with a current verified prompt relay | Resume a launch that predates the relay. Plain and fallback launches have no relay to publish or answer prompts. |
| Antigravity CLI bridge (`statusLine`, hooks, message delivery, receipts) | Antigravity CLI 1.5.17 | `mv2 capabilities --harness agy --probe` reports an older version. With `inbox_bridge` unset, an older version launches plain; with `inbox_bridge: true`, the launch fails. Hook-injected user messages were only proven on 1.5.17. Set `inbox_bridge` to `false` to launch plain without hooks, `statusLine` or live delivery. |
| Antigravity CLI workspace-relative `permissions.deny` with OS sandbox on | Antigravity CLI 1.5.22 | Older or unknown Antigravity CLI versions still refuse relative `permissions.deny` rules when the OS sandbox is on (globs, `..`, symlinks and unexpandable paths remain refused on all versions). |
| Pi bridge | No version check | The bridge is off unless `inbox_bridge` is `true`. |

See [harnesses](../use/harnesses.md) for `inbox_bridge` and launch-only agents.
