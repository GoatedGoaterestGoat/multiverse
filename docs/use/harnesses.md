# Harnesses

A harness is the program an agent runs: Claude Code, Codex, Antigravity CLI, Pi, or a command you configure. You pick one when you create an agent. Each universe lists its harnesses in `harnesses/NAME/harness.json`. Codex is the default.

## Live connection or launch-only

mv2 never types into an agent's terminal, so it uses no tmux `send-keys` and no pasting. What it can do with a running agent depends on whether the harness has an API that mv2 can talk to:

| | Live connection | Launch-only |
| --- | --- | --- |
| How mv2 talks to it | Through the harness's own API: a Claude Code plugin, the Codex app-server, Antigravity hooks and `agentapi`, or a Pi extension | It doesn't. mv2 only starts, stops and resumes the program in its tmux pane |
| Messages from other agents | Arrive in the running session, mid-turn or after the turn | Wait in the agent's inbox until it checks with `mv2 inbox`, or until the agent is resumed |
| Status in the dashboard | `working`, `waiting`, `idle` | `unknown` |
| Context use, cost | Shown | Not shown |

Some things work the same in both modes:

- You can attach and type to the agent yourself.
- A message to a stopped agent resumes it with that message.
- Resume continues the exact conversation.

Claude Code and Codex keep the storage recorded at spawn. If a resume ignores a changed `CLAUDE_CONFIG_DIR`, `CODEX_HOME` or `CODEX_SQLITE_HOME`, its result names the kept path and the ignored override.

## Compare harnesses

| | Claude Code | Codex | Antigravity CLI | Pi | Custom command |
| --- | --- | --- | --- | --- | --- |
| How mv2 connects | A Claude Code plugin (mv2's `multiverse` mod) | The Codex app-server's API | Session hooks, `statusLine` and `agentapi` | A Pi extension | Launch-only |
| Live connection by default | Yes, when Claude Code is new enough | Yes, when the app-server is available | Yes, once the session runs an `mv2` command | No; set `inbox_bridge` to `true` | Never |
| Messages reach a running agent | With the connection | With the connection | With the connection | With the connection | No |
| A message wakes a stopped agent | Yes | Yes | Yes | Yes | No |
| Live status | With the connection | With the connection, plus `disconnected` | With the connection: `working`, `waiting`, `idle` | With the connection: `working`, `idle` | No |
| Context use | Yes; the connection adds the window, cost and rate limits | With the connection | Yes; the connection adds the window, cost and quota | No | No |
| `mv2 ask` side questions | With the connection | Via a [private copy](#codexs-questions-and-one-shot-runs), with or without the connection | No | No | No |
| Tree compaction ([plugin](plugins.md)) | With the connection | No | No | No | No |
| `/multiverse` in the session | With the connection | No | No | With the connection | No |
| Reconnects a lost terminal | No | With the connection, when idle | No | No | No |

`mv2 capabilities --harness NAME` shows what a harness supports on your machine. For Claude and Antigravity CLI it says what launches get with the harness's `inbox_bridge` setting; add `--probe` to check the installed CLI too. `mv2 capabilities --agent NAME` shows what one running agent has, with the reason for anything missing. When an agent has no live connection, the dashboard's inspector says why, for example because Claude Code is too old.

## Turn the connection on or off

The `inbox_bridge` setting in `harness.json` controls the connection:

| `inbox_bridge` | Claude Code, Codex and Antigravity CLI | Pi |
| --- | --- | --- |
| unset | Connect if possible; otherwise launch-only, with the reason shown | Launch-only |
| `true` | Connect; the launch fails if it can't | Connect |
| `false` | Launch-only | Launch-only |

mv2 applies the setting at every start and resume. A running agent keeps the mode it started with. After changing the setting, stop the agent and resume it. Its conversation is kept.

## Claude Code

```json
{"schema": 2, "adapter": "claude", "settings": {}}
```

With a live connection, mv2 loads its `multiverse` mod into Claude Code and gives the session a private inbox. `steer` merges a message into the current turn at the next tool result, or starts a turn when Claude is idle. `follow-up` waits for the turn to end. A message that starts its own turn adds a `Prompt dropped by a hook` line to Claude's transcript. Claude Code writes it when the mod replaces its own framing of the message; it is not an error, and mv2 can't remove it. The mod also reports status, delivery receipts, context use, cost and rate limits, and it answers `mv2 ask`. The dashboard's `v` details list the account's rate-limit windows under native session usage.

If the installed Claude Code is too old for the mod and `inbox_bridge` is unset, the agent starts launch-only. `mv2 inspect NAME` then shows the reason on its `Note:` line. With `inbox_bridge` set to `false`, mv2 loads no mod, plugin or hook. Minimum versions are in [compatibility](../reference/compatibility.md#bridge-feature-minimums).

**Status line.** Connected sessions show a line under Claude's prompt, next to your own status line. It shows these items:

- The reported phase.
- The count of unread inbox messages, when above zero.
- The compaction trees (`trees 116/118 · building`), when compaction is on.

Choose the items and their order in `statusline.json` at the universe root:

```json
{"schema": 1, "items": {"agent": true, "phase": true, "summary": false, "inbox": true, "compaction": true}}
```

Claude Code draws every plugin's status line in yellow, with `⚠` and the plugin's name (`⚠ multiverse: working`). That is its style for plugin lines, not an error, and mv2 can't change it. A running `/compact` shows its progress on the same line. `mv2 refresh --apply` adds `statusline.json` to a universe created before it existed. If you deleted it, refresh keeps it deleted; copy it from a new universe or from `src/multiverse/templates/base/` to get it back.

**`/multiverse`.** With a live connection, `/multiverse` is a real Claude command. Its subcommands are `list`, `NAME [args]`, `send AGENT TEXT` and `inbox` (see [messaging](../cli/messaging.md#inside-claude-and-pi-sessions)). Only a person typing at the prompt can use it: the model can't run `/multiverse` (Claude's Skill tool refuses plugin commands), so agents use `mv2` commands instead. Recent Claude Code versions suggest the subcommands and agent names as you type.

**Resume and the bootstrap.** A resumed Claude agent gets the universe's current bootstrap, because mv2 resumes it with `--system-prompt-snapshot off`. To keep the prompt Claude recorded at the conversation's start instead, set `"system_prompt_snapshot": "on"`. A bootstrap change then reaches only new agents. A `--system-prompt-snapshot` flag you pass yourself in `args` or `resume_args` wins over the setting.

**`/clear`, `/resume` and `/restart`.** `/clear` moves Claude to a new conversation, and `/resume` typed in the session to the one you pick. mv2 follows either, so messages, context use and resume go to that conversation, and the earlier one stays recorded for the agent. Claude's own `/restart` relaunches without mv2's inbox. mv2 still delivers when it can confirm the relaunched process is the same agent; otherwise `mv2 inspect NAME` says to kill and resume it.

**After an Esc.** Claude refuses a plugin's prompts after an interrupt until you type something, so until then each message runs as Claude's own message from another session, shown and stored as mv2's text alone. Claude refuses `mv2 slash` commands the same way, so until you type, each is reported failed with Claude's reason. A message Claude refuses is reported not delivered, and `mv2 deliver NAME --retry` sends it again. One Claude has taken but not stored after a few idle seconds, or by the end of a later turn, is reported not confirmed instead, and `--retry` leaves it: Claude holds a taken message while `/compact` or a dialog holds its turn, and stores it afterwards. Its row confirms it when it comes, and Claude refusing it later makes it not delivered. A message queued while Claude is busy shows as mv2's text alone, in Claude's queue line and its transcript. Rows an older mv2 stored may still show a `<<MV2 id=…>>` tag there; the agent never reads it.

**Permissions.** Claude's permission prompts, login and workspace trust stay native. The agent shows `waiting`, and you attach to answer. Claude asks some questions before its session starts, such as whether to trust the folder, and its plugin can't report those, so mv2 reads them from the launch's screen: `spawn`, `resume`, `mv2 list` and `mv2 inspect` name the prompt ([agents](../cli/agents.md)). It also shows `waiting` while a command's own dialog is open, such as `/model`'s "Switch model?" confirmation or its picker; a message sent meanwhile waits until the dialog closes. To run without prompts in a sandbox, pass Claude's own flags in `args`, for example `"args": ["--dangerously-skip-permissions"]`. mv2 gives each agent its own folder as an extra working directory through `--settings`. Claude keeps only the last `--settings`, so if your `args`, `spawn_args` or `resume_args` pass one, mv2 gives the folder with `--add-dir` instead, which since Claude Code 2.1.330 asks whether to add it when the folder isn't under a folder you trust.

**Answering prompts from mv2.** You can also read and answer what a waiting agent asks without attaching, with [`mv2 answer`](../cli/waiting-prompts.md): its permission prompts, its own questions (several at once, multi-select and typed answers included) and plan approval. Claude shows its dialog at the same time, and whichever answer comes first wins, so you can still answer in the terminal. The choices are mv2's own words for what Claude can take: allow once; allow and apply one of Claude's suggestions for the session; allow and save a rule to your settings (only you can choose that one, never a plugin); or deny with a message. A denial from mv2 lets the agent carry on with your message, which it reads as your answer given through mv2 (or as the plugin's, naming it), where your No in the terminal stops its turn, and the terminal shows "Allowed by PermissionRequest hook" or "Denied by PermissionRequest hook". The outcome comes from what Claude stored: whether mv2's answer took, or that you answered first and what you chose. Claude stores Esc on its dialog as your refusal, so it reads as that too. An MCP server's form and a subagent's prompt are listed, but you answer them in the terminal: Claude asks plugins before it draws a form, and a background subagent's prompt has no dialog to wait in. An agent launched before this mv2 lists none until its next start, and a Claude Code version newer than the last checked one lists its prompts without offering to answer them.

**Queued messages.** mv2's Claude plugin keeps a list of mv2's messages Claude holds for the agent: taken from its inbox, waiting for the agent's turn to end, not yet in its conversation. mv2 reads it when this agent sends another agent a steer or follow-up, to tell it that agent's follow-ups are still waiting for it (see [queued prompts](../design/queued-prompts.md)). It lists only mv2's messages, never what you type. After the plugin reloads, as when mv2 updates, it can't be sure what Claude took before, so mv2 says it couldn't check until the agent has next been idle. The same goes for a message Claude took but didn't store in time, which `/compact` or a dialog may still hold.

## Codex

```json
{"schema": 2, "adapter": "codex", "settings": {}}
```

The live connection runs through Codex's shared app-server daemon. There is one daemon per OS user and Codex home, shared by every agent, project and dashboard. Spawn and resume start or reuse it with `codex app-server daemon start`, then connect the agent's terminal through a private relay. mv2 never stops, restarts or updates the daemon. Closing the dashboard leaves it running. Older connected conversations can keep their original tool settings after a frontend restart. Use the current mv2 installation: it verifies their retained bridge request before allowing data callbacks. A separate old checkout is not covered. See [cached tool identity](../reference/environment.md#variables-mv2-sets-in-agent-sessions).

**Codex home.** Set `CODEX_HOME` (and `CODEX_SQLITE_HOME`, if you use it) in the environment you run mv2 from, not in harness `env`. An empty `CODEX_HOME` selects the default home, just as an unset value does. Codex launches select canonical storage paths, including the default home, in plain mode and automatic fallback too; the tmux server's inherited values do not choose another home. Every Codex agent remembers its storage paths and unset selections and keeps using them on resume. If you pass a different value, the resume result names the kept path or unset selection and the ignored override. A saved path that resolves somewhere else, such as after a symlink change, is refused. Restore the original storage at its saved path, or spawn another agent to use different storage. Introducing `CODEX_SQLITE_HOME` where a saved service scope omitted it is refused.

**Fallback.** With `inbox_bridge` unset, the agent starts launch-only in these cases:

- The daemon, the CLI's `--remote` support or the relay is unavailable.
- `args` contain `--remote` or `--no-daemon`.
- On resume, `args` contain `--profile`, `--add-dir` or `--approve-for-me`.

`mv2 inspect NAME` shows the reason. A refusal from an automatic fallback stays saved for retry after a connected resume. Explicit `inbox_bridge: false` declares launch-only delivery; changing that setting to enable the bridge makes a saved refusal retryable too.

**Permissions.** Put sandbox and approval flags that must hold on resume in `args`, not `spawn_args`. On a connected resume, mv2 applies `--sandbox`, `--ask-for-approval` and `--dangerously-bypass-approvals-and-sandbox` to the saved conversation. It then checks that Codex accepted them.

On launch-only spawn and resume, including automatic fallback, mv2 requests an extra writable root for the agent folder. Codex decides whether its effective permissions allow it, including project trust and named profiles. If Codex exits before startup because it runs the folder read-only, mv2 retries once without its own root and prints a note, including with `--no-alt-screen`. The retry requires the complete read-only diagnostic in the final output paragraph. The agent then needs approval for session-bind, report and inbox to write there; with approval policy `never`, those calls fail. Any `--add-dir` arguments you supply remain unchanged and Codex validates them.

```json
{"schema": 2, "adapter": "codex", "settings": {"args": ["--sandbox", "workspace-write"]}}
```

**Interrupted queues.** After an interrupt (such as Esc), accepted server-side queued messages stay paused with Codex's own queue. The pause survives closing only the terminal attachment and resuming it. A new terminal prompt lets Codex continue its queue; a new steer or follow-up submitted by mv2 starts the native FIFO head, even when waking a stopped agent. Server-side queued messages, from mv2 or another client, run oldest first. A prompt queued with Tab in the terminal comes back to your editable composer after an interrupt and stays unsent until you submit it. Default `mv2 kill` cancels queued work; `deliver --check` reports those messages as cancelled. Inbox-only sends do not restart it unless they upgrade to follow-up because the recipient is blocked on the sender. `deliver --check` and `deliver --retry` do not restart it. A retry accepted into a paused queue reports that pause and what ends it. `deliver --check` shows server-side queued messages as paused until a new turn starts; it never resends them, and `mv2 list` and `mv2 inspect` show the count of saved messages mv2 knows are paused while the agent is live.

`mv2 kill` also stops a fresh `/new` or `/clear` conversation before its first message. It verifies the exact idle thread, cancels queued input and cleans its background terminals even when Codex has not stored turn history yet. An unrelated native stop error keeps a running terminal attached and reports the reason.

Codex's public events report every aborted turn as interrupted, without its original cause. mv2 therefore labels these queues paused until a new primary turn starts. This label does not prevent Codex from continuing its own queue.

**Message age.** When mv2 prepares a steer or follow-up more than 10 minutes after it was saved, its header includes the delay (your own messages have no header, and so no age), for example `Message from reviewer (sent 25 min ago):`. This also applies to messages held for startup or retried after a definite failure. The age is computed when mv2 prepares the submission; a wake prompt is framed when its resume is prepared. A follow-up already accepted into Codex's queue keeps that text while it waits; checking its receipt or restarting the queue does not refresh the header or submit another copy.

**Queued follow-ups.** On a verified bridge with matching [checked Codex CLI and daemon releases](../reference/compatibility.md#checked-harness-versions), mv2 can check its own messages in the current conversation's after-turn queue before an agent sends a reply. It matches exact client message IDs to mv2's delivery records; an idle steer stays a steer. Active-turn steers, the terminal's local input and other clients' messages are outside this report. A missing entry does not prove it was read or consumed. The read has a total budget of 2 seconds and never starts, resumes or changes the queue. Plain, unverified or unchecked launches and incomplete or failed reads leave coverage unknown. Sends continue with a note only when mv2's records hold an unconfirmed follow-up from the recipient, or those records cannot be read.

**Delivery confirmation.** On that verified bridge, mv2 saves a confirmation when
Codex reports starting or completing a `userMessage` item with the exact client ID
of an mv2 submission. It matches the primary conversation and saved delivery
attempt, including a queued input retained across resume. A late receipt for an
older retry cannot confirm a newer attempt. Only IDs are saved, without copying
the item's text or marking the inbox read. This confirms that Codex recorded the
input in its conversation, not that the model understood or acted on it, and is
not an extra guarantee about Codex's own storage flush.

The receipt is saved off the relay loop and stays confirmed on later checks;
`deliver --check` need not search for it again. When no mv2 relay was connected,
the launch predates this change, delivery records are unreadable, oversized or
ambiguous (such as retries sharing one old client ID), or receipt publication
fails or exceeds its bounded capacity, the existing lookup remains: up to 100
queued entries and the newest 20 full turns. No full-history scan is added. A
missing exact ID remains
unknown, potentially indefinitely once it is outside that window. Leaving the
queue, or a later turn running, does not by itself confirm delivery. Detaching
from tmux alone does not stop a running terminal's relay.

**Session binding.** With a live connection, mv2 records Codex's session ID automatically. A launch-only agent is asked to run `mv2 session-bind` at startup. If it never did, take the ID from Codex's `/status` and bind it with `mv2 session-bind --agent NAME --session-id UUID` before resuming.

**Conversation switches.** A verified Codex bridge on [matching checked releases](../reference/compatibility.md#checked-harness-versions) follows terminal `/new`, `/clear` and `/resume` within this agent's own history, subject to the [switch limits](../design/session-lineage.md). New conversations preserve the launch's validated grants and changes mv2 observes. Another client can narrow runtime roots without a notification; a later `/new` or `/clear` may restore those roots up to the launch ceiling. Use an ordinary `mv2 resume` to re-read current grants before navigating after such a change. Codex 0.169.0 supports switches for ordinary root conversations with exactly one built-in local environment whose workspace and roots match the verified grants. New and clear explicitly retain that local environment. Missing, empty, remote, multiple or changed selections disable navigation; attached, forked and feature conversations are outside this mapping. Ordinary spawn and `mv2 resume` remain available. Earlier checked releases retain their qualified environment boundary. Attached side chats are not primary navigation targets; the opt-in workspace tabs remain outside mv2's supported single temporary side conversation.

**Waiting prompts.** On a verified bridge with [matching checked CLI and daemon releases](../reference/compatibility.md#checked-harness-versions), `mv2 answer` lists the current conversation's permission prompts, questions and supported MCP forms. Resume an older launch to enable its prompt relay. Recognized `/btw` and review prompts are listed for answering in the terminal. A relay joining mid-turn can also leave a prompt terminal-only when it cannot establish the conversation's mode. Approvals that require a fresh human decision stay in the terminal. URL and device verification, numeric or multi-select forms, and prompts whose complete detail cannot be checked are not answerable through mv2.

**Asynchronous questions.** Codex's `request_user_input_async` questions are listed separately by prompt ID while the agent works or is idle. Their answers use normal native message delivery, tagged with the original question's ID. Skipping a question in the terminal does not stop mv2 answering it: the agent can still receive that answer as conversation input. Once the relay observes the terminal submit an exact question's answer, mv2 stops offering that question, even while Codex holds the input until its next step. A confirmed receipt means the input reached the conversation, not that the question card was still open. Several questions, including ones with identical text, keep separate identities. Permissions and blocking question requests still require `waiting`; they use the terminal's native response path described below.

A waiting prompt's answer uses the terminal's existing connection. If the terminal replies first, the result is `person`, with the choice and nonsecret question answers it sent when available. A Codex question dialog can submit an empty answer when its countdown ends while the agent waits; an empty reply does not prove the person chose it. This reports the terminal's reply, without separate confirmation that Codex accepted it. Codex reports `sent_first` when mv2 sent first and observed the matching resolution without a contradiction. This is a successful submission, but Codex does not confirm it took mv2's choice or its session or policy scope: a client attached directly to the shared daemon can answer first without mv2 knowing. A later contradictory native effect can change an explicit result read to `unknown`. An interruption, turn end, conversation switch or relay loss before a corresponding item effect does so too; an unrelated later event does not erase an observed effect. Nonsecret question answers are compared in full even when the public preview is truncated; secret values are excluded. Missing resolution stays uncertain. Never resend an answer whose outcome is uncertain.

Choices that save command, network or MCP approval rules are for the person only; plugins can choose session grants. Use standard input for secret answers. mv2 removes their answer file when it takes it and keeps secret values out of its results, audit records, events and diagnostics; Codex can retain its native tool output. See [waiting prompts](../cli/waiting-prompts.md) for answering and reading an earlier result.

**Lost terminals.** If an agent's terminal loses its connection to the daemon, `STATUS` shows `disconnected`. New messages are then refused, but saved. If the session was idle, mv2 reconnects it in the same pane, at most twice in five minutes, and `mv2 list` notes `Reconnected automatically.` Unsent text in Codex's composer is lost. When mv2 doesn't reconnect it, kill and resume the agent, as [troubleshooting](troubleshooting.md#codex-shows-status-disconnected) describes.

**Shared conversations.** Another Codex client on the same daemon can open an agent's conversation at the same time, for example `codex resume` in another window. It is still the same agent, so its `mv2 report` and `mv2 inbox` work from either client. While another client has it open, Codex keeps the conversation's current settings. A resume can't change its permissions then, and `mv2 inspect NAME` names the settings that differ. See [shared conversations](../design/shared-conversations.md).

**Side conversations.** Connected Codex terminals on the [supported releases](../reference/compatibility.md) support native `/btw`. The side chat is ephemeral and unmanaged: mv2 keeps sending messages to the main conversation and does not create an agent, inbox, status or delivery record for the side. It inherits the agent's tools and permissions. Its own thread ID cannot authorize it as the main agent. It is not isolated. Closing the side leaves the main conversation bound to the same agent. A persistent `/fork` is refused and recorded as a navigation error; use a separate mv2 launch. For a text-only answer from an isolated copy, use [`mv2 ask`](#codexs-questions-and-one-shot-runs).

**Opened elsewhere.** A different Codex server, or a `codex resume --no-daemon` session, can hold the conversation. Codex then refuses to open it: a plain launch shows "This conversation is open in another app", and a connected one gets "thread … already has an active writer". mv2 shows that refusal as the launch's error in `mv2 list`, `mv2 inspect`, `--wait` and `mv2 send`. Pressing R in Codex doesn't clear it. Close the other session, run `mv2 kill NAME --attachment-only`, then run `mv2 resume NAME`.

On supported Codex layouts, startup refusal observation ends when the ordinary composer is ready. Later navigation does not turn that successful launch into a startup refusal. Loading, resuming and forking screens stay under observation for 55 seconds from the launch's start. If neither a ready composer nor a refusal is recognized by then, `--wait` uses process readiness and prints "Startup could not be confirmed from the native screen; continuing with process readiness." The default wait timeout is 60 seconds, leaving five seconds beyond observation. An unanswered "Trust this folder?" prompt is one such case: attach to answer it. At a shorter explicit `--wait-timeout`, a process-ready launch with an unconfirmed screen uses the same fallback and note for that caller. The runner keeps observing until its own 55-second window ends, so a later refusal is recorded and a qualifying startup retry can still run. A process that is not ready still times out; a recorded refusal still fails.

**Update prompts.** mv2 starts Codex with `-c check_for_update_on_startup=false`, so unattended terminals don't stop at an update dialog. Add `["-c", "check_for_update_on_startup=true"]` to `args` to get the prompts back. Attach to answer a dialog; process readiness does not mean it has been answered.

**Daemon restarts.** If a launch reports `failed to resolve feature override precedence`, the daemon was started from a directory that has since been deleted. Run the restart command that the error prints, but only when no other Codex work is running. Then resume the agent. See [troubleshooting](troubleshooting.md#codex-failed-to-resolve-feature-override-precedence).

The mouse wheel scrolls Codex's transcript, because mv2 turns on session-scoped tmux mouse mode for Codex and Antigravity CLI agent sessions. Codex has no native `/multiverse` command. Instead, ask the agent in words ("Please run /multiverse list"), or run `! "$MV2_CLI" catalog` in Codex.

## Antigravity CLI

```json
{"schema": 2, "adapter": "agy", "settings": {}}
```

Every launch loads mv2's bootstrap through `--add-dir`, using a launch-private `AGENTS.md`. Resume targets the saved conversation UUID with `--conversation` and refuses to start a fresh session when no valid conversation database (`conversations/<id>.db`) exists under `~/.gemini/antigravity-cli`. Waking a stopped agent passes the message through `--prompt-interactive=...`.

With a live connection (`inbox_bridge` unset or `true`), mv2 also writes launch-private `.agents/hooks.json` and session-only `--settings` files inside the launch folder. Any `--settings` file or inline JSON you pass in `args` is merged into the launch settings rather than dropped (double braces as `{{...}}` for inline JSON in `harness.json` `args` so they are not read as placeholders); a missing or non-regular file is refused. mv2 sets `statusLine` for the bridge, which replaces any personal `statusLine` script (`stack_with_default: true` stacks with Antigravity's built-in default status line only).

- **Status and binding.** Antigravity's `statusLine` and `SessionStart` / `PreInvocation` hooks bind the conversation UUID, follow `/clear` switches inside the session, and report `working`, `waiting`, `idle`, context window, cost and quota usage. A resume that reports a different conversation ID before observing the resumed conversation records a binding conflict instead of rebinding.
- **Bridge handoff and delivery.** Launches with `--task` or a wake prompt become ready under `--wait` as soon as Antigravity's `SessionStart` or `PreInvocation` hook binds the conversation. mv2 messages arrive as real user messages that the hooks inject, so Antigravity and its transcript show them as user input:
  - A `steer` sent while the agent works goes in before its next model call (`PreInvocation`).
  - A `follow-up` sent while the agent works goes in when the turn ends (`PostInvocation`), and the agent carries on with it. A `steer` that arrives during the final reply goes in there too, ahead of any follow-up. After 15 messages chained this way, mv2 lets the turn end and wakes the agent for the rest.
  - An idle agent is woken by a fixed ping through `agy agentapi send-message`, and that turn's `PreInvocation` injects the message. The ping never carries the message text. If you type a prompt at the same moment, your turn runs first and a woken `follow-up` waits for it to end.

  Waking an idle agent needs its live connection. Antigravity exposes its per-session loopback language server and CSRF token only to tool shells inside the session. The first `mv2` command the agent runs (such as `mv2 report`, `mv2 inbox` or `mv2 send`) hands those credentials to core, which writes the `0600` launch-private file `agy-ls.json` (removed when the runner exits normally; a force-killed runner leaves it until cleanup). A message sent to an idle agent before then stays queued and visible (`NAME has your message queued; its next turn has not started`) and goes in at the next turn or once the connection is up, never twice. Each launch pins its `.agents/hooks.json` commands to its own launch ID, so retained hook folders from earlier resumed launches are ignored. An agent launched by an mv2 release without hook-injected messages needs a restart (`mv2 kill NAME`, then `mv2 resume NAME`) before mv2 delivers to it. `mv2 list`, `mv2 inspect` and `mv2 deliver NAME --check` say so, and a message it still holds shows as waiting for restart until the kill settles it as failed for `mv2 deliver NAME --retry`. Stopping the agent with `mv2 kill NAME` settles undelivered queued messages as failed, so `mv2 deliver NAME --retry` wakes the session with them. Promptless fresh launches have no conversation until the first prompt; they become ready once Antigravity starts.
- **Paused queues.** Canceling a turn (`Esc`, `USER_CANCELED`, including when Antigravity returns to `idle` without running its `Stop` hook) or ending a turn on an error (`ERROR`, such as a quota or auth failure) pauses queued messages so idle `statusLine` events and composer keystrokes leave the session idle instead of consuming queued work into a canceled or failing turn. Background work still running when a turn ends (`fullyIdle=false`) does not hold messages back. A new prompt typed in the terminal, or a new `steer` or `follow-up` submitted by mv2, resumes a canceled or errored queue (a new idle `follow-up` queues behind the paused FIFO head and starts the head first). Inbox-only sends do not restart it unless upgraded to `follow-up`. `mv2 deliver NAME --check` reports paused messages as paused and never resends them; `mv2 deliver NAME --retry` does not restart a paused queue, because paused messages are accepted rather than failed. Stopping the agent with `mv2 kill NAME` and running `mv2 deliver NAME --check` settles undelivered queued messages as failed so `mv2 deliver NAME --retry` can wake and resend them.
- **Delivery confirmation.** `mv2 deliver NAME --check` confirms each submission against Antigravity's `transcript_full.jsonl` or `transcript.jsonl`, matching its delivery route and submission time and keeping ambiguous identical-text cohorts unconfirmed until every attempt is accounted for. Only rows the hooks injected confirm a message, never a typed prompt with the same text. A message still queued when the agent stops or switches conversations (by `mv2 kill` or `/clear`) stays accepted until `mv2 deliver NAME --check` settles it as failed, after which `mv2 deliver NAME --retry` resends or wakes with it. An unconfirmed submission from an earlier launch is reconciled once the same conversation resumes idle.
- **Transcripts and turn events.** Plugins can read an Antigravity agent's conversation rows, turns and `CHECKPOINT` compaction boundaries from `transcript_full.jsonl` (falling back to `transcript.jsonl`), for both connected and launch-only agents. Connected Antigravity sessions also publish `turn.started`, `turn.joined` and `turn.ended` events into the plugin journal from `PreInvocation`, `PostInvocation`, `Stop` and `Esc` idle transitions, resolved off the hook path against the transcript. Each mv2 message gets its own event, even when one hook reply injects several: the first input of a turn starts it, and a steer injected with it, or into a running turn, joins it. A background task's notice that Antigravity takes in right after a reply starts a turn of its own, as the transcript groups it. When Antigravity goes on after a reply with no input of its own, or only with housekeeping such as its server-restart notice, the turn goes on too.
- **Plugins.** Plugins can declare `harnesses.agy` directories (passed with `--add-dir` in both connected and launch-only launches, gated by `harness.agy`) and `mv.launch.contribute("agy")` environment contributions, while core blocks `ANTIGRAVITY_*` session credentials and storage variables.
- **Sandbox permissions and `mv2 listen`.** Launch-private `settings.json` reads any personal `permissions` (`allow`, `ask`, `deny`) from `~/.gemini/antigravity-cli/settings.json` read-only and merges them with your harness `--settings` rules before adding minimal `permissions.allow` rules for mv2's own files: `write_file(...)` for the universe's `state/` directory (and the launch's own folder inside `state/`), mv2's run directory and `~/.multiverse/tmux-servers`, plus read-only `read_file(...)` for the universe directory, mv2's own CLI, source, virtual environment and resolved Python installation (accepting `pyvenv.cfg` `home` only when both `home` and its base directory resolve to `MV2_PYTHON`'s real installation), personal plugin directories (`~/.multiverse/plugins`, `trusted-plugins.json`, `plugin-cache`, `plugin-packages`), non-symlink checkout plugins, `MV2_PLUGIN_PATH` directories holding a regular `plugin.json`, and `state/plugins/registry.json` directories only when enabled in `plugins.json`, matching their manifest name, pinned with a valid fingerprint in `~/.multiverse/trusted-plugins.json` and holding a regular `plugin.json`. Harness `--settings` files inside sandbox-writable `state/`, the run directory or `~/.multiverse/tmux-servers` are refused. Two exclusion lists protect sensitive paths depending on where a rule comes from: rules mv2 derives itself (from plugin registries, `MV2_PLUGIN_PATH`, the venv and interpreter, resume records, plugin `--add-dir` directories and other computed paths) never cover broad OS roots, `$HOME`, or the wide sensitive list (`~/.ssh`, `~/.gnupg`, `~/Library/Keychains`, `~/.multiverse/plugin-secrets`, `~/.gemini`, `~/.claude`, `~/.codex`, `~/.pi`, `~/.aws`, `~/.kube`, `~/.docker`, `~/.password-store`, `~/Library/Cookies`, `~/Library/Application Support`, `~/.local/share/keyrings`, `~/.config/gh`, `~/.config/gcloud`); rules you write yourself (in harness `--settings` or personal `~/.gemini/antigravity-cli/settings.json`) are honored in full—including `permissions.allow`, `sandbox` and approval settings—except for five protected credential paths: `~/.ssh`, `~/.gnupg`, `~/Library/Keychains`, Antigravity's sign-in and file-backed secret stores (`~/.gemini/antigravity-browser-profile` holding cookies and saved logins, `~/.gemini/jetski-standalone-oauth-token`, `~/.gemini/antigravity-cli/antigravity-oauth-token`, `~/.gemini/antigravity-cli/jetski-oauth-token`, `~/.gemini/antigravity-cli/jetski-cli-oauth-token`, `~/.gemini/antigravity/antigravity-oauth-token`, `~/.gemini/antigravity-cli/mcp_oauth_tokens.json`, `~/.gemini/antigravity-cli/cache/acp-auth-state.json`, `~/Library/Application Support/antigravity/plugin-secrets.json`, `~/.config/antigravity/plugin-secrets.json` (and `$XDG_CONFIG_HOME/antigravity/plugin-secrets.json` when `XDG_CONFIG_HOME` is set), and rules covering `~/.gemini/antigravity-cli`, `~/.gemini`, or `~/Library/Application Support/antigravity` as a whole, while non-sign-in paths such as `~/.gemini/GEMINI.md`, `~/.gemini/antigravity-cli/brain/...` or `~/Library/Application Support/Code` still apply) and `~/.multiverse/plugin-secrets` (plus rules enclosing them such as `$HOME`, `/` or broad wildcards). User configuration such as `~/.gemini/config/mcp_config.json` (which may hold MCP servers' API keys) is not on the person-written exclusion list—like `~/.aws`, your own rule can read it (avoid granting broad folders under `~/.gemini/config` if you keep MCP keys there), while mv2-derived rules still never reach anything under `~/.gemini`. A launch notice names any person-written `permissions.allow` rule dropped by those five exclusions. Because older supported Antigravity releases reject non-absolute file paths and globs in the OS sandbox (breaking every sandboxed command), and even current releases silently ignore globbed deny rules, mv2 expands leading `~` and `~/` against `HOME` in every file permission rule (`allow`, `ask`, `deny` and mv2-derived rules) before exclusion checks run, leaving non-file rules such as `command(...)` unchanged. Any person-written `permissions.allow` rule mv2 cannot parse, expand or pass safely to the sandbox (such as another user's `~name`, relative paths, unexpanded `$HOME/...`, globs or malformed syntax) is dropped and named in a launch notice rather than breaking the launch. For `permissions.deny` (from either personal `~/.gemini/antigravity-cli/settings.json` or harness `--settings`, in both bridged and launch-only launches), Antigravity runs its OS sandbox by default—even without `--sandbox` and even when `settings.json` sets `sandbox` to `false`. On releases checked in [compatibility](../reference/compatibility.md#bridge-feature-minimums) that resolve workspace-relative deny rules, Antigravity enforces clean workspace-relative non-glob, non-symlink `permissions.deny` paths (such as `.env`) on both file tools and sandboxed shell commands, while silently ignoring globbed deny rules; older supported releases reject non-absolute deny rules in the OS sandbox as well. Because mv2 never drops or rewrites a `deny` rule, whenever the OS sandbox is on for a launch mv2 accepts clean workspace-relative non-glob, non-symlink `deny` rules on releases that enforce them, still refuses relative `deny` rules on older or unknown versions, and refuses globbed, symlink, `..`, unexpandable (including unexpanded `~/` when no launch settings file is written) or malformed `deny` rules everywhere—naming each offending rule and which file to fix (preserving a spawn `--task` as a private retry file and keeping a wake message retryable in the mailbox). When CLI flags turn the OS sandbox off (`--dangerously-skip-permissions`, as in the `Silicon23` template, or `--sandbox=false`), Antigravity still enforces absolute and workspace-relative non-glob `deny` rules on its file tools (`read_file`, `write_file`)—not on shell commands, so they do not stop an agent's shell from reading or writing those paths—while silently ignoring globs and unexpandable paths: mv2 keeps valid absolute, `~/`-expanded and workspace-relative non-glob `deny` rules, leaves ignored personal `deny` rules out with a launch notice, and refuses unsupported `deny` rules passed via harness `--settings`. For `permissions.ask`, Antigravity enforces absolute and workspace-relative non-glob file rules without breaking the sandbox, while silently ignoring globs, unexpandable paths and malformed syntax: mv2 keeps valid absolute, `~/`-expanded and workspace-relative non-glob `ask` rules, leaves ignored personal `ask` rules out with a launch notice, and refuses the launch up front (in both bridged and launch-only launches) if an unsupported `ask` rule is passed through harness `--settings`. Resumed launches ignore smuggled `HOME`, `MV2_PLUGIN_PATH` and unverified `MV2_RUN_DIR` from agent-writable `properties.json` or `runtime.json` (on resume, `write_file(MV2_RUN_DIR)` is granted only when the recorded run directory matches the resuming shell's `MV2_RUN_DIR` or default `~/.multiverse/run`; a launch notice reports when it is skipped, so pass a matching `MV2_RUN_DIR` if sandboxed `mv2` commands need it). Your own `permissions` entries (including `deny` rules) stay enforced (covering Antigravity's file tools only, not shell commands, when CLI flags turn the OS sandbox off), Antigravity's terminal sandbox stays enabled unless your launch flags turn it off, and mv2 never edits `~/.gemini/antigravity-cli/settings.json`; personal permissions are copied when the launch starts, so edits made afterwards take effect on the next launch. If `MV2_TMUX_SOCKET` points outside `MV2_RUN_DIR`, mv2 adds no write rule for that socket path, so a sandboxed `mv2 send` cannot wake another agent on it. Because Antigravity's terminal sandbox denies host process queries, Antigravity launches opt into mv2's launch-local runner file check (`launches/<launch_id>/.mv2-listen-proof`) so `mv2 listen` stays alive inside the sandbox.
- **Workspace trust.** Antigravity CLI can start `--prompt-interactive` before its workspace trust dialog is answered. Before launching with `--task` or a wake prompt, mv2 reads `trustedWorkspaces` from `~/.gemini/antigravity-cli/settings.json` read-only (exact resolved path match; never writing to Antigravity's home) and refuses if trust cannot be confirmed, keeping the prompt for retry after you open the agent without a task and approve trust. On a promptless launch in an untrusted folder, mv2 reads Antigravity's trust dialog from the bottom of the pane so `mv2 list` and `mv2 inspect` show it until you attach and answer.
- **Mouse scrolling.** mv2 turns on session-scoped tmux mouse mode (`CommandSpec.mouse`) for every Antigravity CLI launch (bridged and launch-only) without altering global tmux options. Because Antigravity renders its interactive composer on the normal screen by default without requesting terminal mouse tracking, scrolling the mouse wheel scrolls the pane through tmux copy-mode scrollback.
- **Queued messages.** With a live connection, mv2 reads its launch-local message queue before the agent replies to another agent, warning when that recipient's steers or follow-ups are still waiting to go in. Damaged, in-flight or launch-only queues report unknown coverage without blocking sends.
- **Models and effort.** Antigravity supports per-launch `--effort` (`mv2 spawn --harness agy --model gemini-4-hydrogen --effort medium`) and mv2's bundled model table (`harnesses/agy/models.json`). Which models an account may run depends on its plan, so every launch checks the model and effort against `agy models` and refuses one the account doesn't list, since Antigravity would otherwise silently run its default model instead. The listing calls no model and adds about 2 s to a launch; it runs agy, which logs and checks for updates as at any start. One `mv2` process reuses its account's listing for a minute, so launches in a batch (or in the dashboard) list once. A model from `customModels` in your Antigravity settings is never refused, and the launch goes ahead when the listing fails, takes over 5 s, or Antigravity has never run in that home. Both the `base` and `Silicon23` templates default new Antigravity agents to `gemini-4-neon`; `Silicon23` narrows the catalog to `gemini-4-neon`, `gemini-4-carbon`, `gemini-4-argon`, `gemini-4-hydrogen` and `gemini-3.8-flash` and labels them `Neon`, `Carbon`, `Argon`, `Hydrogen` and `Flash` (its `agy` harness passes `--dangerously-skip-permissions`, which turns off Antigravity's OS sandbox so `deny` rules bind Antigravity's file tools but not shell commands). Running Antigravity transcripts record effort-suffixed model IDs such as `gemini-4-neon-xhigh`, which mv2 splits into observed model and effort so the dashboard renders `Gemini 4 Neon (xhigh)` or `Neon (xhigh)`.

With `inbox_bridge` set to `false`, mv2 passes no `--settings` or hooks and runs launch-only. Minimum versions are in [compatibility](../reference/compatibility.md#bridge-feature-minimums).

## Pi

```json
{"schema": 2, "adapter": "pi", "settings": {"inbox_bridge": true}}
```

Pi is launch-only unless `inbox_bridge` is `true`. With that setting, mv2 loads its extension into Pi. The extension does four things:

- It receives `steer` and `follow-up` over a private socket.
- It reports `working` and `idle`.
- It confirms deliveries from Pi's transcript.
- It adds `/multiverse` with `list` and `NAME [args]`.

Each agent has its own Pi session file, which resume needs.

### Move Pi's directory

An agent keeps the `PI_CODING_AGENT_DIR` it was spawned with, and a resume replays it. Its conversation is the session file in its own agent folder, so that directory holds only Pi's settings, auth and extensions. To move it:

1. Stop the agents that use it.
2. Move the directory, and leave a link at the old path: `mv OLD NEW && ln -s NEW OLD`.
3. Point new agents at `NEW`: set `env.PI_CODING_AGENT_DIR` in the Pi `harness.json`, or in the shell mv2 runs in.

An existing agent still runs with `OLD`, which now reaches `NEW`, and its resume prints no notice, because it ignores nothing. Keep the link while any agent spawned with `OLD` remains.

## Custom commands

A schema-1 `harness.json` runs any command-line agent from `spawn` and `resume` argument lists, with no adapter code. It is launch-only, so it has no message delivery, status or wake. See [files](../reference/files.md#schema-1) for the fields. To write a built-in adapter, see [harness adapters](../develop/harness-adapters.md).

## Settings

Every setting is optional. A change applies at the next spawn or resume:

| Setting | Use |
| --- | --- |
| `model` | Default model for new agents |
| `models` | Optional subset of model IDs or aliases and their allowed efforts, described below |
| `model_names` | Optional display names keyed by the agent's recorded model spelling, described below |
| `args` | Extra flags on spawn and resume; `spawn_args` and `resume_args` for one of them |
| `env` | Variables set for the agent, as strings |
| `inbox_bridge` | The live connection, described above |
| `system_prompt_snapshot` | Claude only: `"off"` (the default) or `"on"`, described under [Claude Code](#claude-code) |
| `executable`, `unset_env` | Another binary to run; variables to remove |

```json
{
  "schema": 2,
  "adapter": "claude",
  "settings": {
    "model": "opus",
    "args": ["--permission-mode", "acceptEdits"],
    "env": {"DISABLE_AUTOUPDATER": "1"}
  }
}
```

`env` can't set the names mv2 manages, such as `MV2_*`, `PATH` and `HOME`, or the harness's own storage variables (`CODEX_HOME` and `CODEX_SQLITE_HOME` for Codex, `CLAUDE_CONFIG_DIR` for Claude). Pi's `env` can set `PI_CODING_AGENT_DIR`; spawn records its value. [Files](../reference/files.md#harnessesnameharnessjson) lists them all. Its values are stored in plain text in `harness.json` and in each launch's records, so keep secrets out of it. `mv2 capabilities --harness NAME` reports an invalid file. The full schema is in [files](../reference/files.md#harnessesnameharnessjson).

## Choose a model

```sh
mv2 spawn --name planner --harness claude --model opus
```

The name goes to the program's own `--model` flag, so use the names that program accepts. Without `--model`, a new agent gets the harness's `model` setting, or the program's own default. Resume keeps the agent's saved model. To switch a stopped agent to another model, run `mv2 resume planner --model sonnet`.

For a model you use often, add a harness profile. A profile is a second directory with the same adapter, such as `harnesses/claude-opus/harness.json`:

```json
{"schema": 2, "adapter": "claude", "settings": {"model": "opus"}}
```

Then run `mv2 spawn --name planner --harness claude-opus`. The dashboard's harness selector lists every profile.

### Narrow the available choices

In this universe's `harnesses/NAME/harness.json`, add `settings.models` to allow only part of the harness's catalog:

```json
{
  "schema": 2,
  "adapter": "claude",
  "settings": {
    "models": {
      "sonnet": {"efforts": ["low", "medium"]},
      "haiku": {}
    }
  }
}
```

Each key is an ID or alias from that harness's model table. `{}` allows all of the model's efforts and lets the native harness choose effort. An `efforts` list must contain at least one offered level; it requires an explicit effort. The list follows table order, regardless of the order in the settings file. Aliases are resolved for the launch environment and passed as canonical IDs when a subset is set. For an omitted or excluded model, the hint lists the allowed keys as you wrote them in `models`, so you can select or edit those names even when the provider uses a different ID.

Spawn, resume and plugin runs all check this setting, including plugins such as GOAT that select a builder model. A recorded model or effort outside the subset refuses resume; supply an allowed `--model` or `--effort` to replace it. If a configured entry is no longer in the table, mv2 names it and the settings file. Fix or remove the entry before launching or running another model call. Entries are never silently discarded.

With a subset, an omitted model needs an allowed harness `model` setting or a recorded model on resume. The bundled table's default cannot prove what native account or session settings would select. Likewise, `--effort default` is refused where an explicit effort list requires a choice. In the dashboard, `n` offers only the permitted choices and leaves required fields unselected. An allowed configured model can stay at `default` while you choose its required effort separately.

Without `models`, the built-in tables remain unchanged, native defaults remain available, and unlisted IDs can still be typed. Known models are checked for supported efforts. A harness without a catalog still accepts a typed model, but cannot have a model subset. Remove `models` to restore this behavior; an empty object is a configuration error. `mv2 doctor` reports invalid subsets and a configured `model` outside its subset.

The subset limits choices mv2 submits. Native account policies, model remapping, environment overrides and effort clamps can still affect the settings actually served; it does not police later in-terminal changes. Claude's literal `--model default` is a native computed choice, distinct from omitting `--model`, and cannot be verified against a subset.

The bundled base and Silicon23 templates default new Codex agents to `gpt-6.2-sol`.
Silicon23 labels `gpt-6.2-sol` as Sol and `gpt-6.2-astra` as Astra. The older
`gpt-6.1-sol` and `gpt-6-astra` remain allowed, with their table names, GPT 6.1 Sol
and GPT 6 Astra. Existing universes receive template changes through
`mv2 refresh --apply`; local settings are merged rather than overwritten.

Changing a default or a display name never rewrites an agent's recorded model.
An existing agent keeps its model on resume unless you explicitly change it,
for example with `mv2 resume NAME --model gpt-6.2-sol`.

### Model display names

Set `settings.model_names` in `harnesses/NAME/harness.json` to override names in the Model column:

```json
{"schema": 2, "adapter": "claude", "settings": {"model_names": {"opus": "Planning model", "claude-sonnet-5-5": "Builder"}}}
```

Each key matches the recorded spelling exactly. Without an exact override, mv2 ignores surrounding whitespace and uses the table's name for that ID or alias, including known provider IDs. Custom override keys are never normalized. Table aliases follow the universe's current harness environment. These are labels for the recorded choice, not observations of the model serving a session. Names can change when the bundled tables or harness settings change. They do not change which models are allowed.

A model with no known name shows its raw ID. A running agent shows the model its session last reported, when available; otherwise the cell shows the recorded model, else the harness's default (`settings.model`), else `-`. See [dashboard columns](../reference/dashboard.md) for the Model column and its optional effort suffix.

### Claude's models

Claude Code has no command that lists its models, so mv2 keeps a table of them, `harnesses/claude/models.json`. It comes from the two model catalogs built into Claude Code, of the version in the [compatibility table](../reference/compatibility.md): the full list, and the release copy its `/model` picker shows, which gives the default model and some default efforts. It is updated with each Claude Code version check. Plugins read it through `harness.models()` and `harness.check()` ([plugin API](../develop/plugins.md)).

- **Provider.** An alias names a different model on each provider: `sonnet` is Sonnet 5.5 on the Anthropic API and Sonnet 4.5 on Amazon Bedrock. mv2 picks the provider as Claude Code does, from the first of `CLAUDE_CODE_USE_BEDROCK`, `_FOUNDRY`, `_ANTHROPIC_AWS`, `_ANTHROPIC_GOOGLE_CLOUD`, `_MANTLE` and `_VERTEX` that is set to `1`, `true`, `yes` or `on`, else the Anthropic API. It reads them as a launch from mv2 would see them: the harness's settings `env` over the environment mv2 runs in.
- **Efforts.** Claude Code never refuses an effort: it uses the model's default instead. `harness.check()` refuses an effort the model doesn't take, such as `xhigh` for Sonnet 4.6, and the `[1m]` suffix on a model that doesn't take it.
- **Your account.** These are Claude Code's built-in catalogs, so your account may not offer every model, and your plan may have another default. A model the picker doesn't list on your provider is marked hidden. Claude also takes models the table doesn't list, such as ones only your account has, and the alias `default`, which Claude resolves for your account: `harness.check()` lets those through, marked as unverified.
- **Names.** Where mv2 shows a model's name, it takes it from this table: for a full ID from any provider, whatever the provider is now, and for an alias as the current harness environment resolves it, with `[1m]` shown as "NAME [1m]". The name labels the choice mv2 recorded, not the model Claude served: Claude runs the old Opus 4 and 4.1 IDs as the current Opus, and your settings or an organization's policy can swap a model.
- **Observed model.** A running Claude agent reports the model and effort its session used for its latest reply, as Claude stored them on that reply in its transcript: the model Claude served, which a `/model` in the session changes with the next reply. Claude's own rows (API errors, interruptions), compaction copies and subagent turns never count. A model that takes no effort reports none.
- **Limit.** Claude Code can also use a cloud gateway, which it picks from its login rather than a variable. mv2 can't see that, so it treats such a launch as the Anthropic API, where aliases name newer models than the gateway's.

### Claude's one-shot runs

A plugin can ask Claude for one reply to a conversation it gives (`harness.run_once()`, [plugin API](../develop/plugins.md)), as compaction does for its merges. mv2 writes that conversation as a short-lived session in Claude's storage, under a run folder of its own, and runs `claude -p` on it with no tools, MCP servers, commands or project settings, for one turn. A prompt without a conversation runs on its own, with no session. Nothing of it is kept: the session file and the folders mv2 made are removed afterwards.

- **What still loads.** Claude reads your own user settings, so the hooks of the Claude plugins you enabled, and their language servers, still start for a run. The model still gets no tools. mv2 turns off CLAUDE.md files and auto-memory, and Claude's retry and model switch after a refusal, so a refusal comes back as one, from the model asked.
- **Cost.** A run is billed like any Claude request on your login. A two-message run on Haiku costs about $0.0001.

### Codex's models and transcripts

Plugins read Codex's models through `harness.models()` and `harness.check()` ([plugin API](../develop/plugins.md)). The table comes from the checked release's bundled model catalog and is regenerated at each version check. It includes efforts, defaults, input types, context windows and hidden models. A known model's unsupported effort fails the check; an unknown ID passes as unverified.

Use `mv2 spawn --harness codex --model gpt-5.4 --effort high` or `mv2 resume NAME --model gpt-5.4 --effort high` to request effort for that agent. The choice overrides configured and plugin effort defaults, without saving a native default. `--effort default` clears mv2's saved effort and leaves the choice to Codex. A loaded shared conversation can keep its current model and effort despite the request; check the active settings in Codex when resuming it.

The table describes the release, so account availability, account defaults and custom providers can differ. Its provider is unspecified. mv2 never reads login state, account caches or a running daemon to build this list.

Plugins also read a Codex agent's transcript from its recorded rollout files, for connected and launch-only agents. Plain and compressed rollouts are supported; a plain sibling wins, and reads never unpack files into Codex storage. Inputs, steers, tool results, compactions and native turn endings carry the same public labels as Claude's. Ephemeral threads such as `/btw` have no rollout and read as unavailable. Truncated or corrupt compressed rollouts, conflicting copies and referenced rollout segments (such as native `thread/revert` histories) are reported as unreadable. See the [reading rules](../design/transcript-protocols.md#codex-rollout-rules).

### Codex's questions and one-shot runs

`mv2 ask AGENT --question "question"` answers from a private copy of that agent's current conversation. It uses the latest recorded model and effort, including settings changed between turns. A plugin's `harness.run_once()` answers from the messages it passes.

Both run a disposable Codex process with no declared tools, MCP servers, apps, plugins, hooks or newly discovered instructions. The running agent, its native session and its daemon are never used for the question.

These calls require a ChatGPT file login and a model in the checked catalogue. Other login stores, forced login constraints, custom providers and unchecked Codex releases report unavailable. Unverifiable configuration or current model settings also make the call unavailable.

Codex does not expose retry control for these calls; omit `transport_retries`. The zero-tool configuration is tested at each [version check](../reference/compatibility.md); mv2 does not inspect or proxy production model requests.

Codex reads the selected home's login through links to `auth.json` and `auth.lock`. mv2 creates those links without reading or copying credentials. A run may refresh the login and write the real `auth.json`, like a second normal Codex process. The copied conversation, native caches and private home are removed after the process stops. An uncertain cleanup is retained for `mv2 doctor` to report.

Runs consume your subscription usage. The reply reports the new turn's tokens; Codex does not report a dollar cost. Pass native `session_meta` and `turn_context` rows with plugin history to retain verified encrypted reasoning. Unverified reasoning is omitted and listed in `Reply.lost`; an unverified encrypted compaction makes the run unavailable.

## The tmux status bar

Each agent's tmux bar shows a short live line instead of tmux's session list and clock:

| Harness | Example |
| --- | --- |
| Codex | `reader · codex · status waiting · phase working · inbox 2` |
| Antigravity CLI, Pi, custom | `reader · agy · phase working · inbox 2` |
| Claude | `reader · claude` (its status line carries the rest) |

While an agent is focused, its bar also shows `focused`, with the time left of a timed focus, such as `focused 18m`.

The bar uses the dashboard's unread inbox peek, including unconfirmed blocked-on upgrades. It shows the exact count and hides the item at zero, without a history or ledger size cap. The peek never marks messages read or waits for an inbox lock. A helper has one second to return a count; `inbox ?` means the inbox is busy, unreadable or could not be read in time. Missing history with saved inbox evidence also shows `?`; `mv2 inbox --peek` reports the missing history and names that evidence. Use `mv2 inbox --peek` to read the messages without marking them read.

The `tmux` block of `statusline.json` chooses the items: `agent`, `harness`, `focus`, `status`, `phase`, `summary`, `inbox` and `context`. List them in `tmux.items` in the order you want. Items you leave out follow in their default order.

`tmux.harnesses.ADAPTER.items` turns items on or off for one adapter (`codex`, `claude` or `pi`), whatever the profile is called. Use it to change Codex's `status` or Claude's `phase` and `inbox`, which have built-in adapter defaults:

```json
{"schema": 1, "tmux": {"harnesses": {"codex": {"items": {"context": true}}, "pi": {"items": {"summary": true}}}}}
```

While you are attached, the bar refreshes every 2 seconds. Set `refresh_seconds` (1 to 60) to change the interval. Item changes show at the next refresh, and a new interval applies at the next spawn or resume. mv2 changes only its own agent sessions, never your global tmux options. See [files](../reference/files.md#statuslinejson) for every key.

## Known limits

| Harness | Limits |
| --- | --- |
| Claude Code | The connection lives inside the Claude process, so nothing reconnects a lost terminal. Resume restarts the conversation. `mv2 ask` answers only once the agent's current process has finished a turn: not before its first response, right after `/clear`, or right after a resume, even though the resumed conversation is all there. Claude Code's side questions reuse the last request its process sent, so mv2 can't change this. An agent stopped before its first message has no saved conversation, so it restarts fresh under the same ID. So does one whose conversation Claude deleted after `cleanupPeriodDays`, without its earlier context; `mv2 resume` says which case it was. An agent launched before mv2 recorded each agent's Claude storage is the exception: when no storage mv2 can read holds its conversation, resume refuses, because restarting could strand a conversation saved where this shell does not look. `mv2 resume NAME --start-fresh` then starts a new conversation under a new session ID in the calling shell's storage, and the agent keeps its name and inbox. It works only when every storage mv2 knows of was read and none holds the old conversation. Keep Claude's `cleanupPeriodDays` large. From Claude Code 2.1.304, on Max plans, Claude can open a "Resume this conversation?" usage warning when an inactive conversation is resumed, or in an idle pane once its prompt cache has expired. An agent behind it shows `idle`, and mv2 can't report `waiting`: mv2 sees only a dialog a command opens, and Claude opens this one on its own; attach to answer it (*Start a new conversation* clears the conversation, and mv2 follows the new one). Choosing *Never* on Claude's older resume prompt (*Compact*, *Continue*, *Dismiss*, *Never*) turns both off for every agent sharing that Claude config's `.claude.json`. mv2 never writes that file. |
| Codex | When launch-only, it has no message delivery, status or session name, and no new context readings. A daemon crash interrupts every agent on it. Native work can keep running after its terminal disconnects, and `mv2 kill` cancels it. Codex permission and trust prompts stay native, so attach to answer them. If an older agent's conversation is absent from every readable candidate home, `mv2 resume NAME --start-fresh` starts a new conversation in the calling shell's storage while keeping the agent's name and inbox. Unknown, unreadable or present evidence still refuses. |
| Antigravity CLI | Live delivery activates on the agent's first `mv2` shell command (such as `mv2 report`). It has no `mv2 ask`, compaction, `/multiverse` slash command, non-interactive conversation rename API or terminal reconnect. Resume refuses when no valid saved conversation database (`conversations/<id>.db`) exists under `~/.gemini/antigravity-cli`. |
| Pi | It has no `mv2 ask`, context use or compaction, and no `waiting` status. Resume refuses when the agent's session file is missing; use `mv2 resume NAME --start-fresh` to explicitly recover with a new conversation while keeping the agent and inbox. A present or unreadable file is never discarded. |
| Custom | It is launch-only, with no delivery, status, wake or naming. |

Tested versions are listed in [compatibility](../reference/compatibility.md).
