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
| Codex CLI | 0.177.4 | Launch and resume flags, app-server schemas, slash command classifications, startup and live-pane screens, isolated shared-daemon launches and wakes, in-terminal navigation, and private native runs. |
| Claude Code | 2.1.358 | Launch and resume flags, the multiverse mod, and the input box the dashboard's live pane leaves out. Resuming needs 2.1.267 or newer (`--system-prompt-snapshot`). |
| Antigravity CLI | 1.6.7 | Launch and resume flags (`--add-dir`, `--conversation`, `--model`, `--effort`, `--settings`, `--prompt-interactive`, automatic `--no-server` on `1.6.0`+ so personal `sharedServer` settings stay isolated in an embedded server; `--hub`, `--hub-port`, `--server`, `--no-server=false`, explicit harness `sharedServer`, and personal `sharedServer` with unreadable CLI version refused), bootstrap and `--add-dir` directories, session-only `--settings`, shell-callback handoff, `statusLine` turn state (including `phase retired`; `statusLine` carries no root-conversation marker and `authenticating` stays `unknown`), `PreToolUse` / `PostToolUse` `ask_question` waiting status and custom `statusLine` preservation, subagent root-binding preservation, live conversation rename and hook title sync (`ConversationService/UpdateConversation`, manual `/rename` preservation), hook-injected user messages (`PreInvocation` and `PostInvocation` `injectSteps`, with `force_continue`), `Stop`, resumed root conversation hooks, the `agentapi send-message` wake ping, delivery confirmation, usage (`mv2 get-usage`), observed model and effort from `transcript_full.jsonl`, SQLite `conversations/<uuid>.db` (`PRAGMA user_version = 1`, `step_format = 0`, WAL live, no `.db` created before the first prompt, `.db`-before-JSONL commit ordering), workspace-relative `permissions.deny` enforcement (file tools and sandboxed shell commands) with the OS sandbox on, `--model` with `--effort` (including `none` in raw args), unlisted-model launch refusal against `agy models`, missing-conversation resume refusal, workspace-trust refusal (standalone recheck on `1.6.6` no longer runs tools behind the unanswered trust dialog, upstream issue `#2223`; mv2 keeps its read-only `trustedWorkspaces` guard for older releases and defense in depth), and the composer and stacked footer the dashboard's live pane leaves out (`1.6.7` delta verified offline changelog/help/models/binary diff and live auto `--no-server`, hooks/`statusLine`/pane, queued follow-up, subagent root binding, and `.db`; full rename/retire/sandbox/`#2223` checks last ran live on `1.6.6`). The bundled model catalog (`harnesses/agy/models.json`) keeps the subscription models listed on `1.6.7` (unchanged from `1.6.6`, including `gemini-helium`, `claude-opus-5-5`, and `claude-sonnet-5-5`, with `Gemini Neon`, `Gemini Carbon`, and `Gemini Hydrogen` display names), `gemini-pro-orchestrator-argon` last listed on `1.5.30`, the non-subscription models last listed on `1.5.18`, and earlier models (`gemini-4-argon`, `gemini-pro-orchestrator-g1-pro`) last listed on `1.5.16`. Canceled/continued tool rows (`status: CANCELED`, `ERROR`, `RUNNING`) from `transcript_full.jsonl` and glob ignore in `permissions.deny` were last checked live on `1.5.22`, a prompt typed during a tool call (held until the turn ends), a background task's notice taken in right after a reply and turn projection from `transcript_full.jsonl` on `1.5.18`, and queued-prompt reporting on `1.5.17`. |
| Pi | 0.84.3 | The integration and its optional bridge extension. |

The [Codex 0.180.0 audit](../design/harness-adapters.md#codex-01800-compatibility-audit) covers bridge delivery and queue reporting, observed model and effort, initial bridge MCP settings, and private runs. The 0.177.4 entry above remains the latest complete release check. The bundled Codex catalog defaults to GPT-6.3-Astra. The base and Silicon23 templates explicitly select GPT-6.2-Sol. Silicon23 offers GPT-6.3-Astra under the name Astra. The plain startup observer recognizes the bordered composer when the active cursor and footer confirm it is ready.

Startup-screen checks are qualified for 0.163.0, 0.164.0, 0.166.0, 0.167.0, 0.167.1, 0.167.2, 0.169.0, 0.170.0, 0.171.0, 0.172.0, 0.173.0, 0.174.0, 0.177.4 and 0.180.0. Codex can launch on other releases with startup-screen observation disabled.

Connected Codex terminals can use native `/btw` when their client and daemon support ephemeral forks. The relay checks the request and reply on every release. The full-access side chat passed on 0.180.0. Codex can refuse a workspace-write side chat when the fork does not confirm the saved grants or workspace.

On 0.180.0, plain resume or wake can fail before input if Codex cannot confirm an
`--add-dir` path in the saved thread's runtime workspace roots. A connected
launch with unchanged settings can still rejoin its conversation. Waiting
prompts remain answerable in the terminal.

When checking a new Codex release, also regenerate the adapter's bundled model
catalog from that release's source and review changes to the rollout format.

Codex `ask` and one-shot runs support **0.166.0, 0.167.0, 0.167.1, 0.167.2, 0.169.0, 0.170.0, 0.171.0, 0.172.0, 0.173.0, 0.174.0, 0.177.4 and 0.180.0**. They require a separate release check; leave them unavailable on releases that have not passed it. In a private process, home and workspace, capture empty tool inventories with the trimmed same-model catalog and explicit feature settings, and verify that MCP, hooks, plugins and new instruction discovery stay off. Check copied same-model history and encrypted reasoning, validate the `auth.json` and `auth.lock` link targets without reading or logging credential contents, and prove cleanup after success, timeout, cancellation and startup failure. Regenerate the private catalogue with `scripts/gen_codex_run_models.py SOURCE --version VERSION` and run `tests/run.py --live test_codex_run_native` alongside the replay, ask and cleanup tests. This checks the recipe's tool declarations without adding a per-request gate.

Following in-terminal Codex `/new`, `/clear` and `/resume` requires **matching CLI
and daemon releases on 0.166.0, 0.167.0, 0.167.1, 0.167.2, 0.169.0, 0.170.0, 0.171.0, 0.172.0, 0.173.0, 0.174.0 or 0.177.4**. This has its own version gate: expanding startup-screen or
`/btw` support does not enable navigation. Before qualifying another release,
recheck the explicit request shapes and correlated replies, unchanged workspace
and grants, idle and empty-queue refusal, callback identity, lineage and original
receipt targets. Run `tests/run.py --live test_codex_navigation_native` in a private home with a
private daemon and local provider, alongside the relay and lineage tests. Include
`/clear`'s early view reset, the resume picker with concurrent input, and history
loading failure after RPC success. The [selection boundary](../design/session-lineage.md#codex-conversation-switches)
must remain explicit; a successful RPC does not prove which view the TUI shows. Codex 0.169.0, 0.170.0, 0.171.0, 0.172.0, 0.173.0, 0.174.0 and 0.177.4 require an ordinary root conversation with a single built-in local environment and exact workspace/root agreement with the complete grant envelope. Missing, empty, remote, multiple, inherited or conflicting evidence cannot qualify navigation. Recheck the local ID reservation, effective primary permission projection and explicit new/clear environment pinning when extending this mapping.

Codex waiting prompts have a separate **matching CLI and daemon 0.166.0, 0.167.0, 0.167.1, 0.167.2, 0.169.0, 0.170.0, 0.171.0, 0.172.0, 0.173.0, 0.174.0, 0.177.4 or 0.180.0** gate. Before extending it, check the terminal's offered decisions and typed response schemas, review and side-thread routing, request resolution and cancellation, and any observable effects. Run `test_codex_prompts` and `test_relay_connections` with their fake native peer, alongside the core, CLI and plugin prompt tests. Run `tests/run.py --live test_codex_waiting_native` with a disposable Codex home, daemon and localhost provider. Startup-screen support alone does not qualify answering prompts, and a resolution notice still does not identify whose response Codex took.

The same gate covers asynchronous questions. Check `AgentMessage.questions`, native question IDs and the `AnsweredQuestion` message format against the release's source. Run `test_codex_async_prompts` alongside the prompt tests. Recheck that an answer uses normal delivery and receipts, keeps the exact question identity, and may still reach the conversation after a local terminal skip. A terminal card's open state is not an app-server admission check.

Codex observed model and effort readings are qualified on 0.166.0, 0.167.0, 0.167.1, 0.167.2, 0.169.0, 0.170.0, 0.171.0, 0.172.0, 0.173.0, 0.174.0, 0.177.4 and 0.180.0. They use the latest primary turn context outside review intervals and keep missing or malformed values unknown. Bridge readings require matching CLI and daemon versions.

Codex durable delivery observations require matching CLI and daemon releases on 0.166.0, 0.167.0, 0.167.1, 0.167.2, 0.169.0, 0.170.0, 0.171.0, 0.172.0, 0.173.0, 0.174.0, 0.177.4 or 0.180.0 and the owning primary bridge. Observations use the native user item and its exact client ID. The bounded delivery check remains available when the bridge misses the event.

Codex queued-prompt reports have their own **matching CLI and daemon 0.166.0, 0.167.0, 0.167.1, 0.167.2, 0.169.0, 0.170.0, 0.171.0, 0.172.0, 0.173.0, 0.174.0, 0.177.4 or 0.180.0** gate. Before extending it, recheck the actual initialization greeting, `thread/queue/list` schema and limits, exact client IDs and queue ordering. Run the offline queued-prompt tests: a partial or failed read stays unknown, the whole read is bounded to 2 seconds, and it never starts, resumes or changes a queue. Startup-screen support alone does not qualify this report.

When checking a new Claude Code or Codex release, also add its screens to
`tests/fixtures/`: real captures, or Codex's renderer snapshots labelled as
such. Then run `tests/test_pane_display.py`. The dashboard's live pane must
still leave out the input box and the rows under it, and keep dialogs
unchanged.

Other releases may behave differently. The Claude Code mod API is early access and can change between releases.

## Bridge feature minimums

| Feature | Needs | With an older version |
| --- | --- | --- |
| Claude bridge (the multiverse mod: message delivery, status, receipts, `ask`, status line, compaction) | Claude Code 2.1.333 | With `inbox_bridge` unset, the agent launches plain and `mv2 inspect` shows why. With `inbox_bridge: true`, the launch fails. A version mv2 can't read counts as new enough. |
| `/multiverse` typeahead in Claude's prompt box | Claude Code 2.1.292 | The typeahead isn't loaded, but the `/multiverse` command works without it. A version mv2 can't read also skips it, unlike the bridge: Claude refuses a plugin that uses an event it doesn't know, and suggestions aren't worth that risk. |
| Codex bridge | No version check | Other CLI releases receive a launch notice that mv2 startup screen checks are disabled. At each launch, mv2 checks that the CLI, the shared app-server and its relay work. It falls back to plain when `inbox_bridge` is unset. The CLI and app-server versions are recorded at launch and may differ. |
| Codex in-terminal conversation navigation | Matching CLI and daemon 0.166.0, 0.167.0, 0.167.1, 0.167.2, 0.169.0, 0.170.0, 0.171.0, 0.172.0, 0.173.0, 0.174.0 or 0.177.4 | Other releases refuse primary conversation switches through the bridge. Plain and fallback launches are not upgraded into navigation support. |
| Codex waiting prompts | Matching CLI and daemon 0.166.0, 0.167.0, 0.167.1, 0.167.2, 0.169.0, 0.170.0, 0.171.0, 0.172.0, 0.173.0, 0.174.0, 0.177.4 or 0.180.0, with a current verified prompt relay | Other versions and older launches require a checked bridge resume. Plain and fallback launches cannot publish or answer prompts. |
| Antigravity CLI bridge (`statusLine`, hooks, message delivery, receipts) | Antigravity CLI 1.5.17 | `mv2 capabilities --harness agy --probe` reports an older version. With `inbox_bridge` unset, an older version launches plain; with `inbox_bridge: true`, the launch fails. Hook-injected user messages were only proven on 1.5.17. Set `inbox_bridge` to `false` to launch plain without hooks, `statusLine` or live delivery. |
| Antigravity CLI workspace-relative `permissions.deny` with OS sandbox on | Antigravity CLI 1.5.22 | Older or unknown Antigravity CLI versions still refuse relative `permissions.deny` rules when the OS sandbox is on (globs, `..`, symlinks and unexpandable paths remain refused on all versions). |
| Pi bridge | No version check | The bridge is off unless `inbox_bridge` is `true`. |

See [harnesses](../use/harnesses.md) for `inbox_bridge` and launch-only agents.
