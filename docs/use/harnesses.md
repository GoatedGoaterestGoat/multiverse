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

With a live connection, mv2 loads its `multiverse` mod into Claude Code and gives the session a private inbox. `steer` merges a message into the current turn at the next tool result, or starts a turn when Claude is idle. `follow-up` waits for the turn to end. Both arrive as your own words, so Claude shows them as `The user sent a new message`, with mv2's `Message from NAME` line inside. After you press Esc, Claude takes no message from a plugin until you type something, so mv2 hands it to Claude as another session's message instead, and it runs as a turn of its own. The mod also reports status, delivery receipts, context use, cost and rate limits, and it answers `mv2 ask`. The dashboard's `v` details list the account's rate-limit windows under native session usage.

If the installed Claude Code is too old for the mod and `inbox_bridge` is unset, the agent starts launch-only, unless you turned on or require a plugin that needs the connection. `mv2 inspect NAME` then shows the reason on its `Note:` line. With `inbox_bridge` set to `false`, mv2 loads no mod, plugin or hook. Minimum versions are in [compatibility](../reference/compatibility.md#bridge-feature-minimums).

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

**Your own flags.** mv2 keeps the Claude flags in `args`, `spawn_args` and `resume_args`, the same way on spawn, resume and wake:

- **Instructions add up.** Text from your `--append-system-prompt` follows mv2's. Files from `--append-system-prompt-file` are kept too.
- **The same value is fine.** Your `--name`, `--model`, `--effort` or conversation flag can repeat what mv2 passes. Two different values of `--permission-mode` are refused, so it's always clear which one applies.
- **Some flags are refused.** mv2 stops with the file, the flag and the fix when a flag would:
  - open another conversation, such as `--continue` or `--fork-session`
  - run somewhere else, such as `--worktree`, `--bg`, `--cloud` or `--desktop`
  - not be a saved, interactive session, such as `--print`
  - carry over another session's permission mode (`--inherit-permission-mode`); use `--permission-mode` instead
- **An effort without a model** stays Claude's own flag. If the agent has no model in mv2, mv2 neither records nor checks an `--effort` in your flags. `mv2 spawn --effort` still needs `--model`.
- **A first message** goes in `mv2 spawn --task`, not in `args`.
- **A flag mv2 doesn't know** goes to Claude as it is. Write one that takes a value as `--flag=value`.

**Your own settings.** Put Claude Code settings in the harness definition's `native_settings`. mv2 passes them on every spawn, resume and wake, with or without a live connection:

```json
{
  "schema": 2,
  "adapter": "claude",
  "settings": {
    "native_settings": {
      "permissions": {"deny": ["Read(//Users/me/secrets/**)"]},
      "sandbox": {"enabled": true, "filesystem": {"denyRead": ["~/secrets"]}}
    }
  }
}
```

- **They always apply.** If mv2 can't pass them, the agent doesn't start, and mv2 says why. A waiting message is kept.
- **Everything is merged.** Claude keeps only its last `--settings`, so mv2 merges `native_settings`, every `--settings` in your flags, and its own settings into one. Objects merge, and lists of rules, hooks and sandbox entries add up. Two different values for one setting are refused.
- **Write paths in full.** Start a rule's path with `//` or `~/`, and a sandbox path with `/` or `~/`. Claude reads other paths from the settings file's own folder, and `native_settings` has none. In a file passed with `--settings`, mv2 writes such paths in full for you.
- **Claude checks them first.** mv2 asks Claude to load a copy, with an empty home folder and no model call. It runs none of your hooks or sign-in commands. Good settings are remembered, so only the first launch after a change waits for this, up to 30 seconds. On Linux, settings that turn the sandbox on are checked at every launch, because the programs it needs may have been removed. `mv2 doctor` runs the same check.
- **If the check can't finish,** it depends on what the settings hold. If Claude cannot finish its settings check and a bad launch settings payload could drop protective settings, mv2 refuses and asks you to try again. Otherwise mv2 keeps the plugin and warns that Claude could not check its settings. If those settings are invalid, Claude may drop the entire payload, including mv2's settings.
- **If Claude crashes while checking a plugin's settings,** mv2 tries once more if time allows. If Claude crashes twice with them and accepts the settings without them, the agent doesn't start, and mv2 names the plugin. If that happens only with several plugins together, mv2 names all of them. A single crash with no time to retry, a timeout, or a crash without the plugin leaves the check unfinished.
- **If Claude rejects a plugin's settings,** the agent doesn't start. mv2 names the plugin and says why. Fix the plugin, or turn it off with `mv2 plugins disable NAME`. A waiting message is kept.
- **Some mistakes can't be caught.** Claude ignores a misspelled setting or tool name without an error. Check that an important rule really blocks what it should.
- **What turns off the live connection.** In the harness definition: the flags `--safe-mode`, `--bare` and `--messaging-socket-path`, `disableAllHooks`, and a `crossSessionInbound` other than `accept`. In Claude's own settings files: `disableAllHooks`, and `enabledPlugins` with mv2's `multiverse` set to `false`. With `inbox_bridge` unset, the agent starts without the connection and mv2 says why. With `true`, it doesn't start.
- **Plugins that need the connection.** If you turned it off yourself, with a flag or with `inbox_bridge` set to `false`, the agent starts without them, with a note. If a setting or an old Claude turned it off, and you turned on a plugin that needs it, the agent doesn't start. A required plugin always stops the start.
- **Plugins can't open your sandbox.** If you set a sandbox, here or in Claude's own settings files, and a plugin would open it, the agent doesn't start. mv2 names the plugin. A rule that allows `Edit`, `Write` or another editing tool counts, because those tools run outside the sandbox. So does a permission mode that lets them write without asking, such as `acceptEdits`, unless you set that mode yourself. So do rules for shell commands, unless leaving the sandbox is forbidden. mv2 also refuses any rule, mode or setting that isn't known to keep a sandbox closed, such as a `Grep` rule or `plan` mode, and names it. The same goes for a plugin that could loosen a sandbox when mv2 can't read those files. mv2 then names the file too.
- **Plugins can't open each other's sandbox.** If one plugin sets a sandbox and another would open it, the agent doesn't start. mv2 names both plugins, so you can turn one off.
- **Two plugins with one name in Claude.** Claude runs only one plugin of each name, so if two plugins' Claude folders have the same name, or two folders of one plugin do, or one has the name of mv2's own mod (`multiverse`), the agent doesn't start. mv2 names both. Rename one, or turn one off.

**Secrets in these settings.** Other users of the computer can read a program's command line, for example with `ps`. So if the launch's settings could hold a secret, yours or a plugin's, mv2 gives Claude all of them in a file that only you can read, in `~/.multiverse/run/claude-settings/`. That covers variables, hooks, a status line, sign-in helpers, rules for shell commands, a list that holds anything but text, and any key mv2 doesn't know. It also covers a file you pass with `--settings`. Other settings stay on the command line. Most plugins' settings hold a hook, so with compaction on, for example, most launches use the file. mv2 removes the file when the agent stops. After a crash, or if mv2 is killed while it writes the file, the file can stay in `~/.multiverse/run/claude-settings/` until you start or remove that agent. `mv2 remove` deletes only the latest launch's, when it ran on this computer and nothing holds it, and names any it leaves. A file half written when mv2 was killed (`.mv2-tmp-` in its name) stays. Only you can read it. You may delete the files there while no agent runs. The values also stay in plain text wherever you wrote them, such as `harness.json`.

**Whoever can write that file can remove or change its settings and limits.** Claude reads it again at `/restart`. The change then takes effect, and Claude gives no warning. An empty file drops every setting and limit in it. An agent without a sandbox can write that file. If a required plugin's sandbox could let commands write it, mv2 asks you first. Claude refuses to `/restart` if the file is missing. Stop and resume the agent instead.

Claude's own settings files can still turn off its hooks, and so the live connection. They can also turn off a plugin's hooks or change its variables. mv2 reads those files when it starts an agent, and a [required plugin](plugins.md#require-a-plugin) that they switch off stops the launch. It doesn't read them again while the agent runs.

**When something of yours weakens a required plugin.** A flag or a settings file can open a sandbox that a [required plugin](plugins.md#require-a-plugin) sets, or change its permission mode. When you start or resume such an agent, mv2 says which plugin, what weakens it, where it comes from and how to undo it, and asks whether to go on. An agent, a message or a plugin that starts it gets the same warning without a question. For Claude, these count:

| What | Weakens |
| --- | --- |
| `--add-dir` | the plugin's sandbox |
| `--dangerously-skip-permissions`, or `bypassPermissions` or `auto` mode in a flag, the harness definition or your `~/.claude/settings.json` | the plugin's sandbox, unless leaving it is forbidden |
| An allow rule for `Bash`, `PowerShell` or `Monitor` commands, such as the ones "Always allow" saves | the plugin's sandbox, unless leaving it is forbidden |
| A looser `--permission-mode`, or `--dangerously-skip-permissions` | the plugin's permission mode |
| In a settings file: a folder to write to, an `Edit` rule with a path, an extra folder, an allowed site, or commands to run outside the sandbox (`excludedCommands`) | the plugin's sandbox. In a project's files, not when leaving it is forbidden |
| Any other `sandbox` setting that could loosen one | the plugin's sandbox |

Leaving a sandbox is forbidden with `"allowUnsandboxedCommands": false`, in the plugin or in the harness definition's `native_settings`. It holds even when a project's settings say `true`. It doesn't stop `--add-dir`. In a terminal, an allow rule that matches a command also lets that command leave the sandbox without asking. The warning covers a sandbox and a permission mode. It doesn't cover `deny` and `ask` rules. A rule such as `WebSearch` brings no question. mv2 looks only when the agent starts. During a session you can still change its mode.

**What a required plugin doesn't prevent.** A permission flag of yours, such as `--permission-mode`, can override the plugin's. And a project's `.claude/settings.json` can loosen a sandbox at the next start: it can add a folder to write to, an `Edit` rule or an extra folder. An agent that runs without permission prompts can write that file. Turning on `sandbox.enabled` in the harness definition doesn't prevent it. Adding `"allowUnsandboxedCommands": false` to that sandbox does, for sandboxed shell commands: Claude's docs say that it then ignores what loosens a sandbox in a project's files. It doesn't stop `--add-dir`, which always opens the sandbox. Claude's file tools still follow a project's `Edit` rules and extra folders. On Linux, a required plugin's sandbox is only sure to hold with `"failIfUnavailable": true` in it: without it, Claude starts with the sandbox off when it can't run it, and only warns. mv2 then says so at each start, in the launch's notes (`mv2 inspect NAME`). mv2 checks at each start that it can run, but from Claude Code 2.1.337 to 2.1.345 there is one more way it can be off that mv2 can't see: `bwrap` or `socat` has moved since Claude first found it, and you haven't run `claude accept-program` yet.

**What a project can't change.** A project's `.claude/settings.json` can set variables for its Claude sessions. mv2 puts the ones that say who the agent is, such as `MV2_AGENT_ID`, in its own settings too, so a project can't replace them.

**Resume and the bootstrap.** A resumed Claude agent gets the universe's current bootstrap, because mv2 resumes it with `--system-prompt-snapshot off`. To keep the prompt Claude recorded at the conversation's start instead, set `"system_prompt_snapshot": "on"`. A bootstrap change then reaches only new agents. A `--system-prompt-snapshot` flag you pass yourself in `args` or `resume_args` wins over the setting.

**`/clear`, `/resume` and `/restart`.** `/clear` moves Claude to a new conversation, and `/resume` typed in the session to the one you pick. mv2 follows either, so messages, context use and resume go to that conversation, and the earlier one stays recorded for the agent. Claude's own `/restart` relaunches without mv2's inbox. It keeps the settings, plugin folders, variables, model and instructions, but not `--name` (2.1.334). mv2 doesn't check them at that point. mv2 still delivers when it can confirm the relaunched process is the same agent; otherwise `mv2 inspect NAME` says to kill and resume it.

**After an Esc.** Claude refuses a plugin's prompts after an interrupt until you type something, so until then each message runs as Claude's own message from another session, shown and stored as mv2's text alone. Claude refuses `mv2 slash` commands the same way, so until you type, each is reported failed with Claude's reason. A message Claude refuses is reported not delivered, and `mv2 deliver NAME --retry` sends it again. One Claude has taken but not stored after a few idle seconds, or by the end of a later turn, is reported not confirmed instead, and `--retry` leaves it: Claude holds a taken message while `/compact` or a dialog holds its turn, and stores it afterwards. Its row confirms it when it comes, and Claude refusing it later makes it not delivered. A message queued while Claude is busy shows as mv2's text alone, in Claude's queue line and its transcript. Rows an older mv2 stored may still show a `<<MV2 id=…>>` tag there; the agent never reads it.

**Permissions.** Claude's permission prompts, login and workspace trust stay native. The agent shows `waiting`, and you attach to answer. Claude asks some questions before its session starts, such as whether to trust the folder, and its plugin can't report those, so mv2 reads them from the launch's screen: `spawn`, `resume`, `mv2 list` and `mv2 inspect` name the prompt ([agents](../cli/agents.md)). Where Chrome has Claude's extension, Claude Code 2.1.358 also asks "Claude in Chrome extension detected" at every start until you answer it once, except in bypass-permissions mode: answer it in the pane, or add `--no-chrome` to `args` to keep browser tools off and skip it. Since Claude Code 2.1.349 a sandboxed command to a site you haven't allowed fails at once, and Claude asks after the turn in the agent's pane, so mv2 doesn't show the agent waiting (from Claude's changelog, not run). It also shows `waiting` while a command's own dialog is open, such as `/model`'s "Switch model?" confirmation or its picker; a message sent meanwhile waits until the dialog closes. To run without prompts in a sandbox, pass Claude's own flags in `args`, for example `"args": ["--dangerously-skip-permissions"]`. mv2 gives each agent its own folder as an extra working directory through `--settings`, merged with any `--settings` of yours.

**Answering prompts from mv2.** You can also read and answer what a waiting agent asks without attaching, with [`mv2 answer`](../cli/waiting-prompts.md): its permission prompts, its own questions (several at once, multi-select and typed answers included) and plan approval. Claude shows its dialog at the same time, and whichever answer comes first wins, so you can still answer in the terminal. The choices are mv2's own words for what Claude can take: allow once; allow and apply one of Claude's suggestions for the session; allow and save a rule to your settings (only you can choose that one, never a plugin); or deny with a message. A denial from mv2 lets the agent carry on with your message, which it reads as your answer given through mv2 (or as the plugin's, naming it), where your No in the terminal stops its turn, and the terminal shows "Allowed by PermissionRequest hook" or "Denied by PermissionRequest hook". The outcome comes from what Claude stored: whether mv2's answer took, or that you answered first and what you chose. Claude stores Esc on its dialog as your refusal, so it reads as that too. An MCP server's form and a subagent's prompt are listed, but you answer them in the terminal: Claude asks plugins before it draws a form, and a background subagent's prompt has no dialog to wait in. An agent launched before this mv2 lists none until its next start, and a Claude Code version newer than the last checked one lists its prompts without offering to answer them.

**Queued messages.** mv2's Claude plugin keeps a list of mv2's messages Claude holds for the agent: taken from its inbox, waiting for the agent's turn to end, not yet in its conversation. mv2 reads it when this agent sends another agent a steer or follow-up, to tell it that agent's follow-ups are still waiting for it (see [queued prompts](../design/queued-prompts.md)). It lists only mv2's messages, never what you type. After the plugin reloads, as when mv2 updates, it can't be sure what Claude took before, so mv2 says it couldn't check until the agent has next been idle. The same goes for a message Claude took but didn't store in time, which `/compact` or a dialog may still hold.

## Codex

```json
{"schema": 2, "adapter": "codex", "settings": {}}
```

The live connection runs through Codex's shared app-server daemon. There is one daemon per OS user and Codex home, shared by every agent, project and dashboard. A bridged spawn starts or reuses it with `codex app-server daemon start`, then connects the terminal through a private relay. mv2 never stops, restarts or updates the daemon. Closing the dashboard leaves it running. Older connected conversations can keep their original tool settings after a frontend restart. Use the current mv2 installation: it verifies their retained bridge request before allowing data callbacks. A separate old checkout is not covered. See [cached tool identity](../reference/environment.md#variables-mv2-sets-in-agent-sessions).

**Codex home.** Set `CODEX_HOME` (and `CODEX_SQLITE_HOME`, if you use it) in the environment you run mv2 from, not in harness `env`. An empty `CODEX_HOME` selects the default home, just as an unset value does. Codex launches select canonical storage paths, including the default home, in plain mode and automatic fallback too; the tmux server's inherited values do not choose another home. Every Codex agent remembers its storage paths and unset selections and keeps using them on resume. If you pass a different value, the resume result names the kept path or unset selection and the ignored override. A saved path that resolves somewhere else, such as after a symlink change, is refused. Restore the original storage at its saved path, or spawn another agent to use different storage. Introducing `CODEX_SQLITE_HOME` where a saved service scope omitted it is refused.

**Launch flags.** Use `args`, `spawn_args` and `resume_args` for native options. Equal aliases coalesce. A different workspace, model or effort, a resume selector such as `--last`, or a custom remote endpoint refuses with the option to change. Pass startup text with `mv2 spawn --task`. Native `-c developer_instructions=...` adds text to the bootstrap and eligible plugin instructions. A tool environment allowlist must keep the mv2 identity variables after filtering. Run `mv2 doctor` to check your definitions.

**Fallback.** In auto mode, mv2 reports when it selects a compatible plain launch. `mv2 inspect NAME` shows the selected mode and its reason. A shared resume with unchanged settings keeps the live connection. Inspect shows that Codex does not confirm whether it reapplied mv2's startup text or unchanged launch settings. When a prior launch record is unavailable, Inspect says mv2 could not compare its settings. If mv2 detects a change to a setting you or a plugin supplied and the shared conversation cannot confirm it, mv2 names the setting and refuses before input. Restore the previous settings or start a new conversation for the change. Any wake message stays saved. A queued wake requires the live connection. `inbox_bridge: false` explicitly selects launch-only delivery. Plain resume is available on unchecked releases. On Codex 0.180.0, plain resume and wake can fail before input if Codex cannot confirm an `--add-dir` path in the saved conversation. See the [checked release limits](../reference/compatibility.md#checked-harness-versions).

**Launch configuration.** Codex 0.175.0 and newer restrict `-c` (`--config`) to legacy keys. mv2 passes simple Boolean feature settings through Codex's `--enable` and `--disable` flags and uses `--no-alt-screen` for `tui.alternate_screen="never"`. Use your native `config.toml` for newer keys that have no dedicated flag.

**Plugins.** When an enabled plugin has invalid settings for this launch, mv2 refuses to start and tells you what to fix. In auto mode a valid connected plan can still start when its plain fallback is refused. If an enabled plugin needs the live connection, mv2 refuses automatic fallback and explains why. Choose plain mode with `settings.inbox_bridge` set to `false` or with `--no-daemon` in auto mode. If this leaves out an enabled plugin or part of its contribution, the launch names the plugin and the setting or flag that turned the connection off. Codex adds plugin MCP servers on spawn only. Resume skips those definitions and still checks the plugin's other settings.

**Permissions.** Put sandbox and approval flags that must hold on spawn and resume in `args`. An explicit read-only launch omits mv2's writable-root flag for the agent folder and explains which agent commands need approval. Native approval settings such as `-c approval_policy="untrusted"` and granular policies stay in effect in launch-only mode. Automatic bridge selection explains when it needs that mode to preserve the policy. Double braces in inline TOML tables in the argument arrays so mv2 reads them as literal braces.

On launch-only spawn and resume, including automatic fallback, mv2 requests an extra writable root for the agent folder. Codex decides whether its effective permissions allow it, including project trust and named profiles. If Codex exits before startup because it runs the folder read-only, mv2 retries once without its own root and prints a note, including with `--no-alt-screen`. The retry requires the complete read-only diagnostic in the final output paragraph. The agent then needs approval for session-bind, report and inbox to write there; with approval policy `never`, those calls fail. Any `--add-dir` arguments you supply remain unchanged and Codex validates them.

On Codex 0.180.0, a launch-only resume or wake with an explicit full-access flag skips mv2's extra writable root. Full access already covers the agent folder, and Codex can refuse extra roots before it applies the resume flags.

```json
{"schema": 2, "adapter": "codex", "settings": {"args": ["--sandbox", "workspace-write"]}}
```

**Interrupted queues.** After an interrupt (such as Esc), accepted server-side queued messages stay paused with Codex's own queue. The shared daemon retains the pause after its terminal detaches. A new terminal prompt on that conversation lets Codex continue its queue. A new steer or follow-up submitted over a verified running bridge starts the native FIFO head. Server-side queued messages, from mv2 or another client, run oldest first. A prompt queued with Tab in the terminal comes back to your editable composer after an interrupt and stays unsent until you submit it. Default `mv2 kill` cancels queued work; `deliver --check` reports those messages as cancelled. Inbox-only sends do not restart it unless they upgrade to follow-up because the recipient is blocked on the sender. `deliver --check` and `deliver --retry` do not restart it. A retry accepted into a paused queue reports that pause and what ends it. `deliver --check` shows server-side queued messages as paused until a new turn starts; it never resends them, and `mv2 list` and `mv2 inspect` show the count of saved messages mv2 knows are paused while the agent is live.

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

Pass session-only Antigravity settings with `settings.native_settings` (a literal JSON object whose `{...}` text is never expanded as placeholders) or `--settings` in `args` / `spawn_args` / `resume_args` (inline JSON in `args` needs doubled braces `{{...}}`; relative file paths resolve against the launch workspace and `~/` resolves against the launch `HOME`). In both connected and launch-only launches, mv2 reads and validates every explicit settings source up front, recursively merges objects while joining `permissions.allow`, `permissions.ask` and `permissions.deny`, and refuses missing, non-regular, invalid or conflicting values (naming the key path without printing values) in both launch and `mv2 doctor`. When `settings.native_settings` is set, the launch record publishes `plugins.native_settings` with `applied: true` and its canonical SHA-256 hash without values.

Raw launch flags in `args`, `spawn_args` and `resume_args` are validated before startup and by `mv2 doctor`: equal `--conversation`, `--model` or `--effort` choices coalesce, `--no-server` is accepted (and on Antigravity `1.6.0` and newer, mv2 passes `--no-server` automatically so a personal `sharedServer` setting stays isolated in an embedded server without editing personal `settings.json`), and an unambiguous raw `--model` or `--effort` overrides the harness's default `settings.model` and is normalized, checked and recorded as the launch's model and effort; choices that disagree with an explicit CLI `--model`/`--effort` or a saved agent's model or effort (such as from `mv2 set-model`), explicit harness `sharedServer` (`attach` or `auto-start`), personal `sharedServer` (`attach` or `auto-start`) when the CLI version cannot be read and `--no-server` is not passed, and flags that replace mv2's session, prompt, server isolation or interactive mode (`--continue`/`-c`, `--conversation`/`-r`/`--resume` on spawn or for another conversation, `--prompt-interactive`/`-i`—use `mv2 spawn --task` instead—`-p`/`--print`/`--prompt`, `--remote-agent`, `--hub`, `--hub-port`, `--server`, `--no-server=false`, `--`, positional arguments, unknown flags and `-h`/`-v`), are refused while keeping a spawn task saved and any wake message retryable.

With a live connection (`inbox_bridge` unset or `true`), mv2 writes launch-private `.agents/hooks.json` and `settings.json` inside the launch folder. Connected launches preserve your `statusLine` beside mv2's own line: mv2 selects `statusLine` from your harness settings when set, otherwise from `~/.gemini/antigravity-cli/settings.json`, keeps your `stack_with_default` boolean (defaulting to `true`), stores the original command in private `agy-user-statusline.json` pinned by its SHA-256 digest on the bridge `statusLine.command` line, and runs mv2's status update first before verifying that digest and invoking your command through `/bin/sh -c` with the same raw stdin JSON bytes, workspace directory and launch environment. An unset or disabled `statusLine` (such as Antigravity's default `{"type": "", "command": "", "enabled": true}`, an empty or missing `command`, `null`, `{}` or `enabled: false`) counts as no custom status line and launches normally with mv2's line alone. If `agy-user-statusline.json` is modified or no digest was pinned at launch, mv2 never runs it. Both lines appear on separate rows. mv2 finishes its own status update first without interruption, then gives your script whatever remains of a 1.0 s budget counted from process start (leaving room below Antigravity's 2.2 s timeout; Python's own startup cannot be cut off beforehand). If no time remains, mv2 skips your script for that tick; otherwise it kills the script's process group with `SIGKILL` at the deadline, on failure, or on oversize. On a very busy computer, or when your script fails or times out, your custom row can be missing for that tick (never half printed and never kept from an earlier tick) while mv2's status update and line stay intact and exit `0` so Antigravity cannot disable the bridge callback. Genuinely malformed `statusLine` objects are refused with their file path and field, and the dashboard keeps the raw pane when unrecognized custom status rows appear. Launch-only launches leave `statusLine` to Antigravity while still refusing malformed explicit harness `statusLine`.

- **Status and binding.** Antigravity's `statusLine` and `SessionStart` / `PreInvocation` / `PreToolUse` / `PostToolUse` hooks bind the conversation UUID, follow `/clear` switches inside the session, and report `working`, `waiting` (for tool approvals and open `ask_question` dialogs), `idle`, context window, cost and quota usage. Callbacks from spawned Antigravity subagents (where `rootConversationId` or `ANTIGRAVITY_ROOT_CONVERSATION_ID` differs from the conversation ID, except when the callback names the agent's already-bound conversation) are ignored so subagents never switch the bound session, overwrite `agy-ls.json` or consume queued messages. If an already-bound subagent conversation is resumed into a new launch, Antigravity replays its frozen `static_config` hooks from the original launch instead of the new launch's hooks, so mv2 ignores those stale-launch hooks (rebind to the root conversation or start a fresh session to recover; `statusLine` and `shell_callback` keep working). A resume that reports a different conversation ID before observing the resumed conversation records a binding conflict instead of rebinding. Antigravity's mv2 status line reads the agent's current name and shows `phase retired` while the agent is retired.
- **Session name and live rename.** With a live connection, mv2 names the conversation through Antigravity's local `ConversationService/UpdateConversation` endpoint using the launch's `agy-ls.json` credentials. Because Antigravity has no CLI name flag, spawn, resume, `/clear` and a rename while stopped are synced once by an unsandboxed hook (`SessionStart`, `PreInvocation`, `PostInvocation` or `Stop`, never `statusLine`) once the connection is registered, storing the synced pair in `agy-name-sync.json` so a later manual `/rename` in Antigravity is left alone. `mv2 rename` updates a registered running session immediately and keeps the saved rename if the live call fails; a launch without the bridge cannot rename its conversation.
- **Bridge handoff and delivery.** Launches with `--task` or a wake prompt become ready under `--wait` as soon as Antigravity's `SessionStart` or `PreInvocation` hook binds the conversation. mv2 messages arrive as real user messages that the hooks inject, so Antigravity and its transcript show them as user input:
  - A `steer` sent while the agent works goes in before its next model call (`PreInvocation`).
  - A `follow-up` sent while the agent works goes in when the turn ends (`PostInvocation`), and the agent carries on with it. A `steer` that arrives during the final reply goes in there too, ahead of any follow-up. After 15 messages chained this way, mv2 lets the turn end and wakes the agent for the rest.
  - An idle agent is woken by a fixed ping through `agy agentapi send-message`, and that turn's `PreInvocation` injects the message. The ping never carries the message text. If you type a prompt at the same moment, your turn runs first and a woken `follow-up` waits for it to end.

  Waking an idle agent needs its live connection. Antigravity exposes its per-session loopback language server and CSRF token only to tool shells inside the session. The first `mv2` command the agent runs (such as `mv2 report`, `mv2 inbox` or `mv2 send`) hands those credentials to core, which writes the `0600` launch-private file `agy-ls.json` (removed when the runner exits normally; a force-killed runner leaves it until cleanup). A message sent to an idle agent before then stays queued and visible (`NAME has your message queued; its next turn has not started`) and goes in at the next turn or once the connection is up, never twice. Each launch pins its `.agents/hooks.json` commands to its own launch ID, so retained hook folders from earlier resumed launches are ignored. An agent launched by an mv2 release without hook-injected messages needs a restart (`mv2 kill NAME`, then `mv2 resume NAME`) before mv2 delivers to it. `mv2 list`, `mv2 inspect` and `mv2 deliver NAME --check` say so, and a message it still holds shows as waiting for restart until the kill settles it as failed for `mv2 deliver NAME --retry`. Stopping the agent with `mv2 kill NAME` settles undelivered queued messages as failed, so `mv2 deliver NAME --retry` wakes the session with them. Promptless fresh launches have no conversation until the first prompt; they become ready once Antigravity starts.
- **Paused queues.** Canceling a turn (`Esc`, `USER_CANCELED`, including when Antigravity returns to `idle` without running its `Stop` hook) or ending a turn on an error (`ERROR`, such as a quota or auth failure) pauses queued messages so idle `statusLine` events and composer keystrokes leave the session idle instead of consuming queued work into a canceled or failing turn. Background work still running when a turn ends (`fullyIdle=false`) does not hold messages back. A new prompt typed in the terminal, or a new `steer` or `follow-up` submitted by mv2, resumes a canceled or errored queue (a new idle `follow-up` queues behind the paused FIFO head and starts the head first). Inbox-only sends do not restart it unless upgraded to `follow-up`. `mv2 deliver NAME --check` reports paused messages as paused and never resends them; `mv2 deliver NAME --retry` does not restart a paused queue, because paused messages are accepted rather than failed. Stopping the agent with `mv2 kill NAME` and running `mv2 deliver NAME --check` settles undelivered queued messages as failed so `mv2 deliver NAME --retry` can wake and resend them.
- **Delivery confirmation.** `mv2 deliver NAME --check` confirms each submission against Antigravity's `transcript_full.jsonl` or `transcript.jsonl`, matching its delivery route and submission time and keeping ambiguous identical-text cohorts unconfirmed until every attempt is accounted for. Only rows the hooks injected confirm a message, never a typed prompt with the same text. A message still queued when the agent stops or switches conversations (by `mv2 kill` or `/clear`) stays accepted until `mv2 deliver NAME --check` settles it as failed, after which `mv2 deliver NAME --retry` resends or wakes with it. An unconfirmed submission from an earlier launch is reconciled once the same conversation resumes idle.
- **Transcripts and turn events.** Plugins can read an Antigravity agent's conversation rows, turns and `CHECKPOINT` compaction boundaries for both connected and launch-only agents. mv2 reads `transcript_full.jsonl` and enriches it read-only from `conversations/<uuid>.db` (including live WAL, with zero writes to Antigravity's home) for tool `call_id`s and finished backgrounded `GENERIC` commands' final status and output. If the database uses an unknown version, schema or step format, or a live WAL snapshot exceeds the 512 MiB limit while `transcript_full.jsonl` is present, mv2 still reads `transcript_full.jsonl` without those additions. When `transcript_full.jsonl` is absent, mv2 reads `conversations/<uuid>.db` before falling back to `transcript.jsonl` (used only when no database steps exist), failing closed on unknown database versions, schemas, step formats, oversized live snapshots or symlinks. Connected Antigravity sessions also publish `turn.started`, `turn.joined` and `turn.ended` events into the plugin journal from `PreInvocation`, `PostInvocation`, `Stop` and `Esc` idle transitions, resolved off the hook path against the transcript. Each mv2 message gets its own event, even when one hook reply injects several: the first input of a turn starts it, and a steer injected with it, or into a running turn, joins it. A background task's notice that Antigravity takes in right after a reply starts a turn of its own, as the transcript groups it. When Antigravity goes on after a reply with no input of its own, or only with housekeeping such as its server-restart notice, the turn goes on too.
- **Plugins.** Plugins can declare `harnesses.agy` directories (passed with `--add-dir` in both connected and launch-only launches, gated by `harness.agy`) and `mv.launch.contribute("agy")` environment contributions. Core blocks `ANTIGRAVITY_*` session credentials, `ANTIGRAVITY_GEMINI_DIR` and any variables explicitly removed in `settings.unset_env`. A plugin that proposes a non-absolute, unresolvable, sensitive or overly broad `--add-dir` directory, sets a blocked or removed variable, or disagrees with another plugin refuses the launch. When `inbox_bridge` is automatic and falls back to launch-only, a plugin you turned on or required that needs the live connection (`needs_bridge: true`) refuses the launch. With `inbox_bridge: false`, the launch starts launch-only and notes that the bridge-only entry was skipped.
- **Sandbox permissions and `mv2 listen`.** Launch-private `settings.json` reads any personal `permissions` (`allow`, `ask`, `deny`) from `~/.gemini/antigravity-cli/settings.json` read-only and merges them with your explicit harness settings (`settings.native_settings` and `--settings`) before adding minimal `permissions.allow` rules for mv2's own files: `write_file(...)` for the universe's `state/` directory (and the launch's own folder inside `state/`), mv2's run directory and `~/.multiverse/tmux-servers`, plus `permissions.deny` `write_file(...)` rules protecting this launch's own immutable control files (`settings.json`, `.agents`, `agy-user-statusline.json`, `request.json` and `AGENTS.md`) from modification inside the sandbox, plus read-only `read_file(...)` for the universe directory, mv2's own CLI, source, virtual environment and resolved Python installation (accepting `pyvenv.cfg` `home` only when both `home` and its base directory resolve to `MV2_PYTHON`'s real installation), personal plugin directories (`~/.multiverse/plugins`, `trusted-plugins.json`, `plugin-cache`, `plugin-packages`), non-symlink checkout plugins, `MV2_PLUGIN_PATH` directories holding a regular `plugin.json`, and `state/plugins/registry.json` directories only when enabled in `plugins.json`, matching their manifest name, pinned with a valid fingerprint in `~/.multiverse/trusted-plugins.json` and holding a regular `plugin.json`. Antigravity's OS sandbox does not separate agents in the same universe from each other: because sandboxed `mv2` commands need write access to `state/`, a sandboxed Antigravity agent can write files other agents in that universe use and may cause commands to run outside the sandbox that way. Harness `--settings` files inside sandbox-writable `state/`, the run directory or `~/.multiverse/tmux-servers` are refused. Two exclusion lists protect sensitive paths depending on where a rule comes from: rules mv2 derives itself (from plugin registries, `MV2_PLUGIN_PATH`, the venv and interpreter, resume records, plugin `--add-dir` directories and other computed paths) never cover broad OS roots, `$HOME`, or the wide sensitive list (`~/.ssh`, `~/.gnupg`, `~/Library/Keychains`, `~/.multiverse/plugin-secrets`, `~/.gemini`, `~/.claude`, `~/.codex`, `~/.pi`, `~/.aws`, `~/.kube`, `~/.docker`, `~/.password-store`, `~/Library/Cookies`, `~/Library/Application Support`, `~/.local/share/keyrings`, `~/.config/gh`, `~/.config/gcloud`); rules you write yourself (in harness settings or personal `~/.gemini/antigravity-cli/settings.json`) are honored in full—including `permissions.allow`, `sandbox` and approval settings—except for five protected credential paths: `~/.ssh`, `~/.gnupg`, `~/Library/Keychains`, Antigravity's sign-in and file-backed secret stores (`~/.gemini/antigravity-browser-profile` holding cookies and saved logins, `~/.gemini/jetski-standalone-oauth-token`, `~/.gemini/antigravity-cli/antigravity-oauth-token`, `~/.gemini/antigravity-cli/jetski-oauth-token`, `~/.gemini/antigravity-cli/jetski-cli-oauth-token`, `~/.gemini/antigravity/antigravity-oauth-token`, `~/.gemini/antigravity-cli/mcp_oauth_tokens.json`, `~/.gemini/antigravity-cli/cache/acp-auth-state.json`, `~/Library/Application Support/antigravity/plugin-secrets.json`, `~/.config/antigravity/plugin-secrets.json`, `~/Library/Application Support/antigravity/byok-secrets.json`, `~/.config/antigravity/byok-secrets.json` (and `$XDG_CONFIG_HOME/antigravity/{plugin,byok}-secrets.json` when `XDG_CONFIG_HOME` is set), and rules covering `~/.gemini/antigravity-cli`, `~/.gemini`, or `~/Library/Application Support/antigravity` as a whole, while non-sign-in paths such as `~/.gemini/GEMINI.md`, `~/.gemini/antigravity-cli/brain/...` or `~/Library/Application Support/Code` still apply) and `~/.multiverse/plugin-secrets` (plus rules enclosing them such as `$HOME`, `/` or broad wildcards). User configuration such as `~/.gemini/config/mcp_config.json` (which may hold MCP servers' API keys) is not on the person-written exclusion list—like `~/.aws`, your own rule can read it (avoid granting broad folders under `~/.gemini/config` if you keep MCP keys there), while mv2-derived rules still never reach anything under `~/.gemini`. A launch notice names any person-written `permissions.allow` rule dropped by those five exclusions. Because older supported Antigravity releases reject non-absolute file paths and globs in the OS sandbox (breaking every sandboxed command), and even current releases silently ignore globbed deny rules, mv2 expands leading `~` and `~/` against `HOME` in every file permission rule (`allow`, `ask`, `deny` and mv2-derived rules) whenever it writes a launch `settings.json` before exclusion checks run, leaving non-file rules such as `command(...)` unchanged. Any person-written `permissions.allow` rule mv2 cannot parse, expand or pass safely to the sandbox (such as another user's `~name`, relative paths, unexpanded `$HOME/...`, globs or malformed syntax) is dropped and named in a launch notice rather than breaking the launch. For `permissions.deny` (from either personal `~/.gemini/antigravity-cli/settings.json` or harness settings, in both bridged and launch-only launches), Antigravity runs its OS sandbox by default—even without `--sandbox`, even when `settings.json` sets `sandbox` to `false`, and even alongside `--dangerously-skip-permissions` when `--sandbox` is also passed in either order. On releases checked in [compatibility](../reference/compatibility.md#bridge-feature-minimums) that resolve workspace-relative deny rules, Antigravity enforces clean workspace-relative non-glob, non-symlink `permissions.deny` paths (such as `.env`) on both file tools and sandboxed shell commands, while silently ignoring globbed deny rules; older supported releases reject non-absolute deny rules in the OS sandbox as well. Because mv2 never drops or rewrites a `deny` rule, whenever the OS sandbox is on for a launch mv2 accepts clean workspace-relative non-glob, non-symlink `deny` rules on releases that enforce them, still refuses relative `deny` rules on older or unknown versions, and refuses globbed, symlink, `..`, unexpandable (including unexpanded `~/` when launch-only mode passes no `settings.json`) or malformed `deny` rules everywhere—naming each offending rule and which file to fix (preserving a spawn `--task` as a private retry file and keeping a wake message retryable in the mailbox). When CLI flags turn the OS sandbox off (`--dangerously-skip-permissions` without `--sandbox`, as in the `Silicon23` template, or `--sandbox=false`), Antigravity still enforces absolute and workspace-relative non-glob `deny` rules on its file tools (`read_file`, `write_file`)—not on shell commands, so they do not stop an agent's shell from reading or writing those paths—while silently ignoring globs and unexpandable paths: mv2 keeps valid absolute, `~/`-expanded and workspace-relative non-glob `deny` rules, leaves ignored personal `deny` rules out with a launch notice, and refuses unsupported `deny` rules passed via harness settings. For `permissions.ask`, Antigravity enforces absolute and workspace-relative non-glob file rules without breaking the sandbox, while silently ignoring globs, unexpandable paths and malformed syntax: mv2 keeps valid absolute, `~/`-expanded and workspace-relative non-glob `ask` rules, leaves ignored personal `ask` rules out with a launch notice, and refuses the launch up front (in both bridged and launch-only launches) if an unsupported `ask` rule is passed through harness settings. Resumed launches ignore smuggled `HOME`, `MV2_PLUGIN_PATH` and unverified `MV2_RUN_DIR` from agent-writable `properties.json` or `runtime.json` (on resume, `write_file(MV2_RUN_DIR)` is granted only when the recorded run directory matches the resuming shell's `MV2_RUN_DIR` or default `~/.multiverse/run`; a launch notice reports when it is skipped, so pass a matching `MV2_RUN_DIR` if sandboxed `mv2` commands need it). Your own `permissions` entries (including `deny` rules) stay enforced (covering Antigravity's file tools only, not shell commands, when CLI flags turn the OS sandbox off), Antigravity's terminal sandbox stays enabled unless your launch flags turn it off, and mv2 never edits `~/.gemini/antigravity-cli/settings.json`; personal permissions are copied when the launch starts, so edits made afterwards take effect on the next launch. If `MV2_TMUX_SOCKET` points outside `MV2_RUN_DIR`, mv2 adds no write rule for that socket path, so a sandboxed `mv2 send` cannot wake another agent on it. Because Antigravity's terminal sandbox denies host process queries, Antigravity launches opt into mv2's launch-local runner file check (`launches/<launch_id>/.mv2-listen-proof`) so `mv2 listen` stays alive inside the sandbox.
- **Workspace trust.** Antigravity CLI can start `--prompt-interactive` before its workspace trust dialog is answered. Before launching with `--task` or a wake prompt, mv2 reads `trustedWorkspaces` from `~/.gemini/antigravity-cli/settings.json` read-only (exact resolved path match; never writing to Antigravity's home) and refuses if trust cannot be confirmed, keeping the prompt for retry after you open the agent without a task and approve trust. On a promptless launch in an untrusted folder, mv2 reads Antigravity's trust dialog from the bottom of the pane so `mv2 list` and `mv2 inspect` show it until you attach and answer.
- **Mouse scrolling.** mv2 turns on session-scoped tmux mouse mode (`CommandSpec.mouse`) for every Antigravity CLI launch (bridged and launch-only) without altering global tmux options. Because Antigravity renders its interactive composer on the normal screen by default without requesting terminal mouse tracking, scrolling the mouse wheel scrolls the pane through tmux copy-mode scrollback.
- **Queued messages.** With a live connection, mv2 reads its launch-local message queue before the agent replies to another agent, warning when that recipient's steers or follow-ups are still waiting to go in. Damaged, in-flight or launch-only queues report unknown coverage without blocking sends.
- **Models and effort.** Antigravity supports per-launch `--effort` (`mv2 spawn --harness agy --model gemini-4-hydrogen --effort medium`) and mv2's bundled model table (`harnesses/agy/models.json`). Which models an account may run depends on its plan, so every launch checks the normalized model and effort against `agy models` in the final launch environment (including harness `env`, `unset_env` and accepted plugin environment, so it sees the same `GEMINI_API_KEY` as Antigravity) and refuses one the account doesn't list, since Antigravity would otherwise silently run its default model instead. The listing calls no model and adds about 2 s to a launch; it runs agy, which logs and checks for updates as at any start. One `mv2` process reuses its account's listing for a minute, so launches in a batch (or in the dashboard) list once. A model from `customModels` in your Antigravity settings (personal, `settings.native_settings` or `--settings`) is never refused, and the launch goes ahead when the listing fails, takes over 5 s, or Antigravity has never run in that home. Both the `base` and `Silicon23` templates default new Antigravity agents to `gemini-4-neon`; `Silicon23` narrows the catalog to `gemini-4-neon`, `gemini-4-carbon`, `gemini-4-argon`, `gemini-4-hydrogen` and `gemini-3.8-flash` and labels them `Neon`, `Carbon`, `Argon`, `Hydrogen` and `Flash` (its `agy` harness passes `--dangerously-skip-permissions`, which turns off Antigravity's OS sandbox so `deny` rules bind Antigravity's file tools but not shell commands). Running Antigravity transcripts record effort-suffixed model IDs such as `gemini-4-neon-xhigh`, which mv2 splits into observed model and effort so the dashboard renders `Gemini Neon (xhigh)` or `Neon (xhigh)`.

With `inbox_bridge` set to `false`, mv2 writes no hooks and runs launch-only. If explicit harness settings are present, mv2 still validates and composes them: when those settings include `permissions`, mv2 layers personal permissions first and writes a launch `settings.json` so Antigravity's top-level overlay does not drop your personal rules; when they omit `permissions`, mv2 leaves personal permission loading to Antigravity (passing a single unchanged legacy `--settings` file directly when nothing needs composing). Minimum versions are in [compatibility](../reference/compatibility.md#bridge-feature-minimums).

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
If you explicitly set `inbox_bridge` to `false`, mv2 names any enabled
plugins that need the connection and are left out. Pi's `--no-extensions`
still loads explicit extension paths, including mv2's when the bridge is on.

### Launch options

You can add Pi options in `args`, `spawn_args` and `resume_args`. Extra
`--append-system-prompt` values and `--extension` paths are kept alongside
mv2's. Explicit appends work even when Pi skips automatic discovery of
`APPEND_SYSTEM.md`. Put a first message in `mv2 spawn --task` and send later
messages to the agent.

Use `{name}` and `{session_file}` if your options name the agent or its
session. A conflicting name, session or model, an option such as
`--continue` or `--no-session`, or an option for a noninteractive run
refuses the launch. Use `mv2 doctor` to find the definitions to fix.
If a Pi session's workspace moved, restore its old path or link it to the
new one before resuming. Choose a new agent to use a different workspace.
Pi launches ignore an inherited `PI_STARTUP_BENCHMARK`. Remove that variable
from the harness's `env` if it enables benchmark mode.
If a wake reopens a session with a prompt starting with `@`, Pi would read
that prompt as a filename. mv2 keeps the message saved. Resume the agent
separately. With the bridge, run `mv2 deliver NAME --retry`. For a launch-only
agent, have it run `mv2 inbox` to read the message.

If a plugin extension fails during startup, fix it or turn off its plugin
before starting the agent again. On Pi 0.84.3, when the error proves which
plugins failed before taking input, mv2 gives the disable commands, keeps
the native error and leaves a waking message unread. If Pi gives the
bridge's `/multiverse` command a numbered name, the bridge shows that name in Pi.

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
| `native_settings` | Claude only: Claude Code settings for every launch, described under [Claude Code](#claude-code) |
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

Run `mv2 doctor` to find conflicting harness settings. It names the file,
the setting to fix and the affected launch modes. A refused wake keeps the
message so you can retry it after fixing the harness definition.

`env` can't set the names mv2 manages, such as `MV2_*`, `PATH` and `HOME`, or the harness's own storage variables (`CODEX_HOME` and `CODEX_SQLITE_HOME` for Codex, `CLAUDE_CONFIG_DIR` for Claude). Pi's `env` can set `PI_CODING_AGENT_DIR`; spawn records its value. Persistent launches also refuse to put inherited session markers back with `env` or remove required launch variables with `unset_env`. [Files](../reference/files.md#harnessesnameharnessjson) lists them all. Its values are stored in plain text in `harness.json` and in each launch's records, so keep secrets out of it. `mv2 capabilities --harness NAME` reports an invalid file. The full schema is in [files](../reference/files.md#harnessesnameharnessjson).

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

In this universe's `harnesses/NAME/harness.json`, add `settings.models` to allow only the model IDs and aliases you list.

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

The dashboard dropdowns show these models and efforts. The lists also govern new choices made by agents, plugins and mv2 itself. You can type another model ID or effort in the dashboard or give it to `mv2 spawn`, `mv2 resume` or `mv2 set-model`. The harness still decides what it can run.

For a known model, `{}` offers every effort in its catalog. An `efforts` list narrows those offers and keeps the catalog's order. For an unverified model, the list keeps the order you wrote. Use distinct level names without whitespace or control characters. mv2 resolves offered aliases to canonical IDs for the launch environment.

An effort is optional. Set `"default_effort": "medium"` beside the model's `efforts` list to use an offered level when no effort was chosen, saved or supplied in the harness arguments. Without that setting, mv2 leaves the effort to the harness. Resume and wake reuse saved choices, including choices the person made outside the list. A configured default applies to a launch without becoming a saved override. Use `mv2 resume NAME --effort default` to clear a saved effort and leave that launch's effort to the harness.

With `models`, an omitted model needs an offered harness `model` setting or a model already saved on the agent. A harness without a catalog can take a typed model but cannot define offers. `mv2 doctor` reports invalid lists, such as duplicate aliases, stale effort levels and defaults outside the offered choices.

You can list a new model ID before it appears in mv2's catalog. The dashboard marks it **unverified**. The Model column uses its ID or its `model_names` label. `mv2 doctor` names unverified entries and their files so you can check their spelling. `mv2 set-model`, `mv2 spawn` and `mv2 resume` show a notice for an unverified choice. For a wake, the notice appears in `mv2 inspect AGENT`.

Claude computes `default`, `best` and `opusplan` itself, so use a canonical ID or alias in the offer list. A known Claude model in the list also needs the spelling and ID for its provider. The model or effort the native session ends up using can differ from the request due to account policy or changes made inside the harness.

The bundled base and Silicon23 templates default new Codex agents to `gpt-6.2-sol`.
Silicon23 allows `gpt-6.3-astra` (Astra), `gpt-6.2-sol` (Sol), `gpt-6.1-terra` (Terra)
and `gpt-6-luna` (Luna). Run `mv2 refresh --apply` to merge template changes
into an existing universe.

Codex can renew Astra’s 24-hour Persistent deadline while the turn is still running.
On a checked Codex bridge, mv2 sends a follow-up as a steer when it can verify that
the working turn uses Astra with Persistent effort. Otherwise it keeps the usual
follow-up behavior. If verification times out and the follow-up queues behind a
running turn, mv2 tells the sender it may wait for the turn to end.

Changing a default or a display name leaves the agent's recorded model in place.

### Model display names

Set `settings.model_names` in `harnesses/NAME/harness.json` to override names in the Model column:

```json
{"schema": 2, "adapter": "claude", "settings": {"model_names": {"opus": "Planning model", "claude-sonnet-5-5": "Builder"}}}
```

Each key matches the recorded spelling exactly. Without an exact override, mv2 ignores surrounding whitespace and uses the table's name for that ID or alias, including known provider IDs. Custom override keys are never normalized. Table aliases follow the universe's current harness environment. These are labels for the recorded choice, not observations of the model serving a session. Names can change when the bundled tables or harness settings change. They do not change which models are allowed.

A model with no known name shows its raw ID. A running agent shows the model its session last reported, when available; otherwise the cell shows the recorded model, else the harness's default (`settings.model`), else `-`. See [dashboard columns](../reference/dashboard.md) for the Model column and its optional effort suffix.

### Claude's models

Claude Code has no command that lists its models, so mv2 keeps a table of them, `harnesses/claude/models.json`. It is updated with each Claude Code version check, for the version in the [compatibility table](../reference/compatibility.md), from Anthropic's public model catalog, which the `/model` picker shows, and from what that Claude Code itself answers about each model on each provider. Plugins read it through `harness.models()` and `harness.check()` ([plugin API](../develop/plugins.md)).

- **Provider.** An alias names a different model on each provider: `haiku` is Haiku 5.5 on the Anthropic API and Haiku 4.5 on Amazon Bedrock. mv2 picks the provider as Claude Code does, from the first of `CLAUDE_CODE_USE_BEDROCK`, `_FOUNDRY`, `_ANTHROPIC_AWS`, `_ANTHROPIC_GOOGLE_CLOUD`, `_MANTLE` and `_VERTEX` that is set to `1`, `true`, `yes` or `on`, else the Anthropic API. It reads them as a launch from mv2 would see them: the harness's settings `env` over the environment mv2 runs in.
- **Efforts.** Claude Code never refuses an effort: it uses the model's default instead. `harness.check()` refuses an effort the model doesn't take on your provider, such as `xhigh` for Sonnet 4.6, or any effort for Opus 4.5 on Amazon Bedrock and Google Vertex AI, and the `[1m]` suffix on a model that doesn't take it.
- **Your account.** The table isn't your account's, so your account may not offer every model, and your plan may have another default. A model the picker doesn't list on your provider is marked hidden. Claude also takes models the table doesn't list, such as ones only your account has, and the alias `default`, which Claude resolves for your account: `harness.check()` lets those through, marked as unverified.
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

These calls require a ChatGPT file login and a model in the checked catalogue. Other login stores, forced login constraints, custom providers and unchecked Codex releases report unavailable. Unverifiable configuration or current model settings also make the call unavailable. Copied native history with images stored outside the rollout reports unavailable because the private process cannot replay those images.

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
| Antigravity CLI | Live delivery and live conversation rename activate on the agent's first `mv2` shell command (such as `mv2 report`); a launch without the bridge cannot rename its conversation. It has no `mv2 ask`, compaction, `/multiverse` slash command or terminal reconnect. Resume refuses when no valid saved conversation database (`conversations/<id>.db`) exists under `~/.gemini/antigravity-cli`. |
| Pi | It has no `mv2 ask`, context use or compaction, and no `waiting` status. Resume refuses when the agent's session file is missing; use `mv2 resume NAME --start-fresh` to explicitly recover with a new conversation while keeping the agent and inbox. A present or unreadable file is never discarded. |
| Custom | It is launch-only, with no delivery, status, wake or naming. |

Tested versions are listed in [compatibility](../reference/compatibility.md).
