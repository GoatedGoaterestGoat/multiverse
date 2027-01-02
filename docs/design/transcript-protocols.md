# Transcript protocols

How plugins read an agent's conversation and a harness's models, and what a
harness adapter provides for them. This record covers what API 1.13 builds:
reading rows by cursor, labels, history, context and turns, and a harness's
models with a check of a model and effort; and what API 1.14 adds: where a
history starts after the harness's own compaction, and the one-shot run.
Harness-neutral conversation entries come later (see [Later](#later)).

The protocols are mv2's own. A plugin uses them; it never defines what an
adapter implements ([plugins](plugins.md)). Reading is implemented for Claude, Codex and Antigravity CLI. Pi reports it unavailable
("not implemented for this harness yet") until it gets its own implementation.

## Rules

- **Reading is observe.** It needs no grant beyond observe, and the plugin
  must be on in the agent's own universe ([effect classes and access
  grants](plugins.md#effect-classes-and-access-grants-113)). Manifests that
  list permissions need `transcripts.read`.
- **Core may bring its own records up to date first.** Before choosing which
  transcript to read, core checks whether the agent's process has moved to
  another session, and records a verified move, as listing and usage do
  ([session lineage](session-lineage.md)): in `sessions.jsonl`, and in the
  agent's current session record (`properties.json`'s `native_session_id` and
  `updated_at` move to the new session). The read itself changes nothing.
- **Nothing is recorded.** Row content never goes into the event journal,
  `errors.log`, status items or any log. Errors name a row by cursor or ref.
- **Bounded.** A page holds at most `limit` rows (default 200, at most 2000)
  and `max_bytes` (default 1 MiB, at most 16 MiB). A row larger than
  `max_bytes` comes alone; one larger than 16 MiB comes without its data.
- **Read-only, from the agent's records.** The native ID and the storage home
  come from the agent's records, never from the caller's environment. Inside
  the agent's own session, an agent launched before mv2 recorded its storage
  uses the session's inherited environment, as its launch did.
- **Not for render paths.** A cold read indexes the whole transcript once, so
  reads belong off the dashboard's event loop and outside a column's budget.

## Rows, cursors and generations

A **row** is one record as the harness keeps it: for Claude, one line of the
session's JSONL transcript. A **ref** is the harness's own ID for a row
(Claude's `uuid`); about a third of a long Claude session's rows have none.

A **cursor** is an opaque position between rows, made by core. It encodes the
generation, the adapter's own position and the nearest ref before it. Rows are
never addressed by number, because every view of a conversation shifts:

- a compaction stores kept rows again under new IDs, or moves them after its
  summary;
- `/clear` starts a new session;
- a rewind leaves a branch behind;
- Claude removes a row by truncating its file at the row and writing the rest
  back (a tombstone), and can rewrite a whole file in place.

A **generation** is one native session in its recorded storage: the native
ID, the harness and the storage home together. It changes when the agent moves
to another session (`/clear`, a fresh start), never on a compaction, a moved
file or a rewrite. Earlier generations come from the agent's
`sessions.jsonl`; one whose transcript can still be found can be read with its
token.

Malformed generation syntax raises `api.Error`. For a well-formed token that
is unknown or whose transcript is unreadable, `agent.transcript()` reports
`state` (`unavailable`, or `error` for a provider error) and `reason`. Row and
turn reads raise `TranscriptUnavailable` with `retry=False` instead. This lets
a plugin check availability before asking for data, while keeping invalid
arguments distinct from unavailable storage.

The info result also says whether an `unavailable` state is passing (1.19):
`retry` is true for the same refusals for which a row or turn read raises
`TranscriptUnavailable` with `retry=True`, such as a conversation switch still
in progress, so a caller can try again shortly instead of taking the empty
result as the agent's history. A lasting refusal or a provider error has
`retry` false.

When history changed under a cursor, the read raises
`api.TranscriptChanged` with a reason and a place to resume:

| Reason | Means | `resume` |
| --- | --- | --- |
| `replaced` | The cursor's generation is no longer the agent's | The current generation's start |
| `rewritten` | The bytes before the cursor changed | The same place, found again by the nearest ref, or none. None where the harness reuses refs |
| `diverged` | A row that was read is no longer on the history (a rewind) | A row read resumes from shared history. A forward turn read resumes before the first unread or shortened turn |

A turn-page cursor names its turn and the last row its pages gave, so it
diverges whenever one of those turns lost a row, also when the cursor's own row
stays: a prompt's turn can go on after a command that ran inside it, and the
rewind can cut there. Going forwards, resume before the first turn that those
pages never gave, or gave with a row that is gone. They gave every turn that
began up to the named turn's opening row. If that row is gone too, they gave
what both histories share before it. A late row, such as a command's output,
proves nothing: it can follow turns they never gave. So no turn before the
resume place lost a row (it can still have gained new ones). The follower drops
the turns it kept after that place. A backward turn read whose cursor row
survives resumes just after that row. Without proof there is no resume cursor.
A forward resume is itself a turn-page cursor, so a second rewind before you
use it is handled the same way.

A place to resume is proved or not given. With none, read again from the
start: the cursor's place is gone, and a guess could skip new rows without a
sign. When a provider looks up an old history by ref, core checks the stored
row positions before using that history. For a prior ref to prove the branch,
its stored row must be off the current history. A harness that can give a new row
an old row's ref sets `TranscriptSource.refs_reused`, and core then never
looks a cursor's place up by ref. If the cursor's row is still stored, the
resume is after the last row on the history that was stored before it, or
before that row's turn when the turn goes on or lost rows. A forward turn read
restarts when the stored prefix contains a command. The command can overlap a
prompt turn whose later rows the rewind removed. A cursor whose row is gone
from storage also has no resume.

## Copies

A **copy** is one file holding a session's transcript. A Claude session
normally has one. Claude Code 2.1.310 moves a transcript by renaming it, and
sets an existing destination aside under a `.superseded-…` name. Reading uses
the newest copy. Older copies must hold a prefix of the newest copy's rows
(by uuid), or the read says it can't tell. The adapter's evidence readers,
which confirm deliveries, read every copy and check that copies agree.

## Labels

The adapter labels every row, and gives a row that names a command its
`command` and `args`, whatever its label. That is all the harness knowledge
turns need: which rows are real prompts.

| Label | Means |
| --- | --- |
| `prompt` | Starts a turn. `source` says who: `human`, `plugin` (mv2's deliveries), `peer`, `task-notification`, `auto-continuation`, `schedule` (a scheduled task firing). A prompt mv2 puts on Claude's command line, such as a spawn's `--task`, is `human`: Claude stores it as typed |
| `mid_turn` | Joins the running turn: a steer, a prompt typed while the model works, or one the harness answers together with the turn's prompt |
| `tool_result` | A tool's result |
| `command` | Starts a slash command; core makes it a turn of its own |
| `command_output` | That command's echo or output, and the note a local command stores for the model under its output (`/context`'s report, `/rename`'s) |
| `injected` | Context the harness added: reminders, file and environment notes, a background notice merged mid-turn, a skill's instructions |
| `compaction` | Written by a compaction: the boundary, a summary, rows it stored |
| `response` | The model's output |
| `meta` | Anything else: titles, modes, snapshots, API request records |

Claude's rules, checked on rows written by Claude Code 2.1.286 to 2.1.310:

- A `prompt` is a user row with `origin`, which only rows that start a turn
  have, except a command's caveat and echo (below), which a command mv2 runs
  has stamped too, and a hidden row under a command's output, its note to the
  model, which a command a plugin runs stamps too (a rename, 2.1.337).
  `source` is `origin.kind`. Rows from versions without
  `origin` fall back to a new `promptId` with text or image content.
- A `mid_turn` message is a `queued_command` attachment with `commandMode`
  `prompt`. With `commandMode` `task-notification` it is `injected`.
- A prompt row is also `mid_turn` when it hangs on a prompt through `injected`
  and `meta` rows only, with no reply, tool result, command, compaction,
  interruption or turn end on the links between, and the two `turnPosition`s
  don't differ (either may be missing). The links decide, not the file's order,
  so a session and its fork read the same. It was stored before any reply to
  that prompt, so Claude answered them in one request and one turn: the first
  prompt opens the turn, and each later one joins it with its own source. Claude
  stores prompts queued together so, mv2's messages delivered together, and
  background-task notifications delivered together. So does a prompt nobody
  answered, because the session stopped before any reply and left no
  interruption row, and the next one sent after it resumed: they are one turn,
  which starts when the first was sent. The same holds after a rewind or a
  resume onto a prompt left unanswered, also one from before a compaction.
  Claude writes no `turnPosition` before 2.1.285, nor after a compaction that a
  plugin installed, so there the link alone decides. Positions that differ keep
  prompts apart, and so does a link to anything else, such as a reply, as for
  most prompts typed after a rewind. The version before this one read each such
  prompt as a turn of its own. The joined turn keeps the first prompt's ID, so a
  turn ID saved for a later prompt names no turn any more.
- A scheduled task's firing is a `system/scheduled_task_fire` row with the
  task's prompt as a user row under it, hidden (`isMeta`) or, for `/loop`, a
  visible command row. That user row is a `prompt` with source `schedule`, also
  inside a compaction's span, or `mid_turn` when the rule above joins it. A row
  the latest boundary keeps is not: written after the boundary (in Claude's fork,
  or by mv2's writer), it is that compaction's
  copy of an earlier firing, and reads like the compaction's other kept rows.
  Claude stores firings so from 2.1.299 on, and
  answers each in a turn of its own. The version before this one read the
  firing inside the turn before.
- A plugin that follows turns is told of these regroupings only where its own
  turn cursor names a turn that no longer exists, a later joined prompt's: it
  gets `diverged` once, with a resume before the joined turn. A cursor made
  before these regroupings, or by a reader that groups otherwise, whose turn now
  holds rows after the cursor's own row gets `diverged` once, with a resume
  before that turn. This holds for a harness that has a grouping version,
  Claude's today. A cursor before or past the regrouped rows isn't told, and the
  turns it read before stay as they were read.
- A `command` is a typed slash command (a new `promptId`, no `origin`), or the
  `<command-name>` or `system/local_command` row that starts one. Where Claude
  stores a local command as user rows, its first row is a meta caveat
  (`<local-command-caveat>`): that row is the `command`, whatever its
  `origin`, and the `<command-name>` row after it that belongs to it (the same
  `promptId`, or the caveat as its parent, since Claude Code 2.1.332 stores
  `/clear`'s caveat with no `promptId`) is its `command_output`, which still
  names it, so a typed command and one mv2 runs are each one command turn. A
  `<command-name>` row with no caveat before it, such as a skill's, keeps its
  own label. The same holds inside a compaction's span, where Claude stores a
  `/compact`'s own caveat, `<command-name>` row and output last, so the caveat
  opens the `/compact`'s turn there too. Claude Code 2.1.288 to 2.1.318 store
  the typed `/compact` row before the boundary, and its caveat,
  `<command-name>` row and output in the span under that row's `promptId`:
  there they are that row's `command_output`, so the `/compact` stays one
  turn, and only a caveat with no command before it under its `promptId` opens
  one. Any other command or output row in the span, one that belongs to
  neither, is `compaction`, part of what the compaction installed, so a
  command copied into a compacted conversation is never read back as one of
  its turns.
- A skill's instructions are a user row with `isMeta`, `turnCompanion` and
  `sourceToolUseID`: `injected`, with `call_id` naming the tool call.
- Claude's interruption row ("[Request interrupted by user…") is `injected`
  and ends its turn.
- `compaction` covers the `compact_boundary` row, Claude's summary
  (`isCompactSummary`), and the rows after a boundary up to the first
  assistant row with nonzero usage, user row with `origin`, or `tool_result`
  row with `toolUseResult`; a manual compaction's span also ends after its
  `/compact`'s own output, the last row Claude writes for it, so a command
  typed next is outside it. That finds the rows a `session.compact` hook
  installed, which carry no field of their own, without knowing the plugin
  that wrote them. Where the boundary names the rows it kept, a `!` command's
  input that isn't one of them ends the span and opens its turn. A boundary that
  names none, such as a plugin's installed compaction, keeps the rule above. In
  any compaction's span, a `!` command's input that hangs on the caveat of a
  command Claude ran after the compaction, such as its own typed `/compact`'s
  echo, ends the span too: it was typed after the compaction ended.

### Codex rollout rules

Codex reads the exact recorded thread's rollout under its recorded `CODEX_HOME`, including `archived_sessions`. These are read-only file operations for plain and bridge agents alike. Draft 7 proposed native paged reads; those could come later if the reader contract gains an executor. Ephemeral threads such as `/btw` have no rollout, so their transcript is unavailable.

Plain JSONL and Zstandard-compressed `.jsonl.zst` rollouts use the same logical rows, byte positions and digest proofs. A plain sibling takes precedence, even if the compressed copy differs. Reading never creates a sibling or changes native storage.

Compressed reads stream with a 64 MiB decoder-window cap, a 64 MiB row cap, 512 MiB input and decompression budgets per open, and at most 200,000 indexed rows or frame/block headers. Complete frame boundaries are checked before decoding, including concatenated frames and frames without a content size. Header checks, frame scanning and decoding honor the caller's cancellation budget.

Truncated or corrupt compression refuses as unknown/error. A compressed file must remain unchanged for its whole read. A rewrite or a newly appearing plain sibling refuses instead of mixing snapshots, so the caller can retry. If Zstandard support is missing, the refusal explains how to restore it.

The reader may keep a metadata index for the selected rollout in the agent's
state folder. It keeps at most 200,000 rows and 64 MiB on disk, including the
bounded preview needed for a possible prompt. Row bodies stay in the rollout.
On a new process or a changed file, the reader hashes every reused complete
line before using its metadata. It parses new rows and rebuilds from the first
line whose bytes disagree. A missing, invalid or oversized index leaves a
regular cold scan. Like other mv2 agent state, the index trusts the local
account and checks for corruption and native transcript changes. The reader
checks the launch and conversation at scan boundaries and the deadline between
rows. Short turn-event reads use the in-memory index when available. Reads
neither change nor unpack native files.

- Every complete JSONL line is one row. An unfinished last line waits for its newline. Damaged rows remain as `meta` with no body. Refs are native item IDs from response items or inter-agent communication only; session metadata, turn context and events have no item ref. A missing item ID leaves `ref=None`. `call_id` separately correlates a call and its output. Positions chain the hashes of all preceding line bytes. A ref-less prompt gets core's cursor-based turn ID.
- When a question times out or needs a follow-up, Codex keeps the explanation and the partial answers as text. A native answer map would mark the reply as final.
- A user-role `response_item/message` whose content metadata has native `provenance.type=user` is `prompt`, or `mid_turn` after the first input in the same native turn. Native harness/skill/AGENTS.md provenance stays `injected`, as do inherited parent messages. For older rows without provenance, an ordered exact plain-text matching `event_msg/user_message` or `item_completed` with a `UserMessage` item authenticates the input. These event echoes are `meta`. Unpaired or ambiguous legacy inputs stay `injected`; fewer echoes than indistinguishable inputs cannot authenticate one occurrence. Legacy media inputs need native provenance because their UI echoes are not exact model-input copies. Old and new echo streams are counted separately to avoid double counting an input. Unmatched user messages and developer/system messages are `injected`. Message framing never proves provenance, so ordinary input has `source=None`.
- Foreign calls keep their namespace and use JSON objects for arguments. The writer prefixes names that could dispatch to a Codex tool with `foreign_`. It also prefixes an MCP namespace that would route the call to a server.
- A turn event's `ref` is the input's own row, labelled `prompt` or `mid_turn`, never its echo. Codex stores an input as a user `response_item/message`, then an `item_completed` echo, and only the echo carries the item ID a running Codex reports. The echo's input is the one `prompt` or `mid_turn` row stored before it in the same stretch of the same native turn that no earlier echo has taken; where both texts can be compared they must be equal. With no such row, or more than one, the event is unresolved. Events recorded before plugin API 1.23 name the echo, the row right after the input's; they are never rewritten, and reading from them still works.
- For a foreign tool result, Codex keeps the readable content and appends the public result details as JSON. Media blocks stay in order.
- If the source no longer contains a result’s call, the Codex writer omits that result and records the omission in `lost`. All other pairs keep their place.
- Native `inter_agent_communication` is `prompt` with source `peer` when `trigger_turn` is true, and `mid_turn` otherwise. In the newer two-row form, `inter_agent_communication_metadata` supplies that flag for the immediately following `response_item/agent_message`. The message carries the turn reference and a rollback removes both rows together. Assistant messages, reasoning and tool calls are `response`. Tool outputs are `tool_result`, with their native `call_id`. Other events are `meta`; `turn_aborted` is `injected`.
- `task_complete` (also read as `turn_complete`) and `turn_aborted` end the active native turn only when their `turn_id` matches its recorded start. A final assistant message alone proves no end. Core still requires a usable timestamp at or after the prompt.
- The Codex writer maps `newer_turn` to `replaced`. Replacements and review endings have an abort event without a user interrupt message. When a stop such as `shutdown` has no Codex equivalent, the writer records a generic interruption, omits the user interrupt message and reports the loss of the reason in `lost`.
- A `compacted` row and a response marked `metadata.compaction_output` are `compaction`. Its replacement history stays inside the checkpoint and opens no turns. In that history, plain legacy user messages without provenance remain prompts. Inherited messages and recognized harness instructions stay separate. Context starts at the latest surviving `compacted` boundary.
- The writer reports omitted compaction instructions, task notice usage and model-visible commands without an expansion in `lost`. For an interrupted tool it lists the fields the native message cannot preserve.
- A normalized page can start after the native turn's opening events. The reader checks the header, preceding turn start, settings and any adjacent peer metadata. An earlier turn can supply the workspace and model without supplying its start time, effort or usage. The reader keeps core's row cursors. A prompt or steer counts as `mv2` only when its paired user item carries a client ID confirmed for this thread and unique across the pinned history. The reader checks off-page echoes for duplicates without retaining their message bodies.
- A read with rendered PDF pages or multiple images keeps its text and images together in a foreign pair. Codex’s `view_image` represents a single image.
- The Codex writer builds a new paginated rollout in memory. Codex stores conversation titles in a separate session index, so the writer reports an omitted title in `lost`. It resolves MCP names across the tools present in the transcript, including retained checkpoint entries and recorded script actions. It does not contact servers to discover unused tools. Code Mode uses direct rows for raw web and image results that contain blocks the script cannot reproduce.
- Staged writes and edits stay [foreign pairs](normalized-tools.md#conventions). Their results explain what awaits review without reporting a completed file change.
- An append preserves the existing content, so `overwrite=False` counts as a loss only on a plain write.
- The [stored transcript](transcript-normalization.md#the-stored-transcript) tracks each paginated row by physical rollout ID and ordinal, including rows with no entries. In legacy files it uses the item ID or a line digest with an occurrence count. The writer links each emitted row to its source and takes its new turn ID and kind from the same opening row as the Codex view. Rows before the first prompt belong to `preamble`. Later reads start after the generated prefix.
- When writing back to Codex, the writer rejoins adjacent context and note parts from the same native message. Each part keeps its annotation and its own link to the shared row.
- When a worktree exit explains why the worktree was kept, the writer preserves that explanation and emits no removal command.
- The Codex reader records the public turn ID alongside the task key. It takes the ID from the prompt or command that opens the turn, or uses `preamble` for the opening block. A later echo that confirms a prompt supplies the evidence for that ID. A copy uses its own opener. If the opener has no item ref, only core can issue its cursor-based ID and the reader leaves the field empty.
- Instructions before the first prompt or command belong to the Codex preamble even if the native task has already started. So do the settings Codex writes there for its own compaction (a `turn_context` whose turn ID starts with `auto-compact-`): they apply to the instructions after them and open no turn, whether the rollout is still there or gone. The preamble belongs to the root header and keeps its Codex format even if a rewind leaves no entries. The preamble starts at its first row’s timestamp, if present. Task timing, model, effort and usage stay with the task.
- When Codex starts a task, its leading set-up stays in the preceding prompt's turn, or in the opening block if no prompt has appeared. This includes developer and system messages, added tools and user messages Codex marks as injected. Once an unmarked message or other content stays in the task, later set-up stays after it to preserve entry order. Starting another task without a prompt does not change that order.
- On a direct Codex target, a script poll or cancellation stays a foreign pair. A running task keeps its session or cell ID. An acknowledgement without output, exit code or timing keeps its recorded status.
- A non-script `task_control` kill writes `write_stdin` with Ctrl-C only when earlier non-abandoned history at that position—across turns, nested script actions or retained checkpoint entries—or Codex `write_stdin` provenance affirmatively identifies the task as a shell, with no future lookahead. Unknown and non-shell tasks stay foreign pairs.
- Modern Codex `exec_command` output has no field for `killed` or `timed_out` shell states, so the writer reports those state losses even when an exit code is present; only a direct legacy shell output with a recorded `timed_out_ms` preserves `timed_out`.
- If a page separates a Codex call from its answer, a direct read checks the matching row on the requested history. The pair keeps the model and workspace of the call, and each entry appears only on its own page. A tip before the answer leaves the call unanswered. If a rollback removed the call, a later unmatched output stays a harness note.
- Each Codex tool result stays in its own row's turn and links to the physical row of its call. Hosted calls and standalone display items can hold both in one row. A yielded script or shell answers the call. An exec `notify()` reports progress and leaves the call unanswered.
- When a script's result arrives, the reader fills the script's reserved position. Later display items can extend that result. If the turn closes without a result, the call stays unanswered and completed inner actions stand on their own. Each revision identifies the row that supplied it so a rewind can undo it.
- The Codex reader and writer use UTC for direct and JSON clock results. They treat bare clock timestamps as UTC and convert explicit offsets before adding the UTC suffix.
- A replacement rollout cuts at the last retained ancestor row named by its header, or before the first row for an empty replacement. The incremental reader records copied rows before applying a cut into them. It verifies the last processed row of each file separately, so new rows in an earlier file cannot be skipped. Each batch uses only the history leading to its last row, so a discarded branch cannot supply settings or tool calls to its replacement.
- Codex can select a branch that sorts before a discarded sibling. After processing the sibling, the incremental reader restores the selected branch by naming the exact rows on and off its recorded lineage. This also works when the selection changes without an append. If an older checkpoint records only a position in a later file, mv2 reads directly from Codex because it cannot tell which earlier rows were stored. If two branches share a task start, a late completion uses the opening entry on the selected branch.
- A legacy `thread_rolled_back` event cuts at the native input boundary, which can be a steer. If a saved position disappears without a recorded cut, the reader reports the gap and leaves the stored history intact.
- The Codex `web.run` result includes cited URLs missing from the summary so the model can see them even without the display record.
- Only turns sourced from Codex may emit `file_id`-backed image or audio blocks (and `ImageGeneration.fileId` display references). Foreign or unknown-provenance media parts with only a `file_id` are omitted as unavailable text with a loss record across messages, compactions and tool outputs.
- Multi-part injected Codex messages classify each part by its own annotation and split contiguous runs whenever parts differ in normalized kind, event or topic, so harness notes are not swallowed by a leading session context block and session context does not leak through a leading harness note.
- For each shared row, the Codex reader gives the store the local turn chosen by the reading session's public grouping. A task start before the first prompt still belongs to the preamble.
- When one Codex row yields several entries, direct and stored reads use the same native row ID as their `group_id`. A public cursor can change across agents or generations without changing that group.
- When the Codex writer re-encodes an image at unchanged dimensions without flattening animation (for example, converting a BMP to JPEG or a static GIF to PNG), it records one re-encoding loss. Images that pass through with unchanged bytes record no loss, and resized or flattened animated images keep their resize or animation loss without a duplicate re-encoding notice.
- Codex can block a subagent's app action before execution when human approval is unavailable. The exact refusal on the direct result or Code Mode display records a rule block with `started=False`.
- Codex can put its three MCP resource helpers under `mcp_utils`. The reader requires the helper's unframed resource JSON or a matching `McpToolCall` for a different server. A known MCP server using that namespace takes precedence. The writer uses `mcp_utils` only when the target model lists `deferred_mcp_resource_tools` and no known server uses that namespace.
- A Codex tool search can return an app namespace and a member named `_search`. The normalized match uses an explicit separator, as in `mcp__codex_apps__my_drive__search`, and keeps `_search` in the original definition. A result stored only as a flat name stays as written because the app boundary is unknown.
- `thread_rolled_back.num_turns` removes the newest non-contextual native input boundaries and their following rows, including steers within one public prompt turn. These boundaries are tracked separately from public turn grouping. The cut moves backward over immediately preceding contextual developer/user model messages, as native `trim_pre_turn_context_updates` does; rollout bookkeeping and response records filtered by native `is_api_message` (system messages, unowned configuration updates, compaction triggers and `Other`) do not block it. Harness-authored configuration updates and other actual model items still act as barriers. Context before the first ordinary input and context separated by a non-context model item stay. An unknown fragment or malformed context shape makes trimming unreadable rather than preserving guessed instructions. Supported native input/context predicates, ordinary-user provenance and unambiguous plain-text legacy echoes establish the boundaries; native inter-agent items also count. Context-looking legacy text cannot gain a rollback boundary from its echo alone. Uncertain input boundaries make a rollback history unreadable rather than deleting an earlier proven prompt. A compaction checkpoint whose tail cannot be proved a non-context barrier is also unreadable when trimming would reach it, because its replacement history is one stored row. Raw reads retain these abandoned rows. A native item ref can select the stored history before that rollback. An unknown tip falls back to the current history with its actual tip and no gap. An in-place rewrite changes positions instead.
- Copies of one physical rollout must agree byte for byte through the older copy's complete rows. Every other copy must be a prefix of the selected file. Without a committed selection the newest copy wins. Every identity-bearing session header must name the recorded thread under the same strict duplicate-key parsing as the first header; an ambiguous later header remains an invalid identity record. Other ambiguous records remain unreadable metadata and cannot supply rollback or model-membership proof. A completed metadata scan is validated before publication or caching; a changed file needs a stable open-file prefix proof, so mixed scans never release previews. Conflicting copies, unreadable storage, links and unsupported matching filenames report an error rather than guessed history. Body reads permit concurrent appends, re-proving the indexed prefix on the opened file when its signature changes; a rewrite hidden by growth still fails. Earlier-generation readability uses these same consistency and history checks, returning unknown for unsupported or inconsistent storage.
- Codex `thread/revert` keeps the thread ID and creates another rollout with a distinct ID after an underscore in the filename. For paginated history the reader checks `threads.rollout_path` in `state_5.sqlite` even when only the original survives. Legacy rollouts bypass the database. A committed path must match a file already verified for this thread. A newer archive cannot override it. A single rollout remains readable without a database entry.
- The state database lives in the recorded service's `CODEX_SQLITE_HOME` or the recorded Codex home. The reader opens a closed database as immutable. When a write-ahead log contains data, it queries a temporary private copy of the database and log so SQLite cannot create files beside the originals. It checks the file identities and timestamps before reusing the selected path. Each lookup allows up to 512 MiB for the database and log combined across attempts. It stops after five seconds or at the caller's earlier deadline. Failure to verify a paginated selection never restores a discarded suffix.
- Each paginated `session_meta.history_base.thread_id` names an ancestor rollout ID. The reader follows these references within the recorded thread. The retained prefix must end at both `end_ordinal_exclusive` and `end_byte_offset` in decoded JSONL. Each segment's own header occupies its first ordinal. Positions chain across the rows a rollout continues from. Missing or ambiguous selection, cycles, cross-thread references and inconsistent ranges fail the read.
- **A rewind** keeps its discarded rows readable, as a legacy rollback does. The view's rows hold every verified rollout of the thread, each after the one it continues from, and siblings in the order of the times in their names. Its history holds the selected rollout's. So a cursor on a discarded row gives `diverged` with a resume after the last row both share, and a discarded `tip` gives the branch that holds it. A forward turn read gives the last kept turn once more: the new file's header and start rows come before its first prompt, so they belong to that turn. Paginated positions include the physical rollout ID, so even identical rows in separate files have distinct positions. Earlier unqualified cursors still work where they name one row. The transcript's end cursor follows the raw tail for raw reads and the selected tail for history reads. A discarded rollout that is missing or damaged is left out and never makes the current history unreadable.
- For repeated reads after a rewind, the process remembers the logical positions of one chain of at most 200,000 rows. Every read still verifies the selected files and cuts. Reuse requires the same ordered paths and retained row metadata, including each row digest. Larger chains remain readable without this cache.

A Codex conversation switch (`/new`, `/clear`, `/resume` in a running bridge
terminal; see [session lineage](session-lineage.md#codex-conversation-switches))
starts a new generation, as Claude's `/clear` does. A current read or cursor
that crosses it reports `TranscriptChanged("replaced")` with the new start; an
explicitly selected earlier generation stays pinned to its token, and each
earlier thread is listed once, at its latest departure. A fresh thread with no
rollout yet reads as not stored yet, never as the previous thread. While a
switch is unresolved, current reads and Codex ask are unavailable (try again)
rather than choosing a conversation; a read of an explicitly selected earlier
generation still works.

### Antigravity transcript rules

Antigravity reads `brain/<uuid>/.system_generated/logs/transcript_full.jsonl` under the agent's recorded `~/.gemini/antigravity-cli` home and enriches it read-only from `conversations/<uuid>.db` (including a live `-wal` file, without creating `-shm` or writing under Antigravity's home). When `transcript_full.jsonl` is absent, mv2 reads `conversations/<uuid>.db` (format `agy-db-v1`) if it holds steps, falls back to `transcript.jsonl` when the database is absent or has no steps, and treats a valid 0-step database with no log beside it as an empty conversation rather than absent. Path components below the recorded home are opened with `O_NOFOLLOW`; symlinks and unreadable files report an error rather than absence, while missing storage reports unavailable with `retry=True`.

- Every complete newline-terminated JSONL line is one row; an unfinished last line waits for its newline, and damaged rows remain `meta` with no body. Unique nonnegative `step_index` values form refs `step-<n>`. Positions chain the SHA-256 digests of preceding line bytes and take nothing from the database; body reads re-prove the prefix on concurrent growth and raise `TranscriptRowsChanged` on rewrites.
- On the JSONL path, `conversations/<uuid>.db` supplies `RowFact.call_id` (and `call_id` in row bodies) for matching `GENERIC` steps, plus the final status, output, error and `full_output_uri` once a backgrounded or mismatched `GENERIC` step reaches a terminal database status (`DONE`, `INVALID`, `CANCELED`, `ERROR` or `INTERRUPTED`). Steps that are still non-terminal in the database leave the JSONL row as it is until they finish. A row can say more once its step finishes, at the same position, so the source sets `stable_rows` to false. `CLEARED` steps never overwrite preserved JSONL content, and steps whose database type no longer matches `GENERIC` after a rewind are ignored. If the database has an unknown `user_version`, table/column schema or `step_format`, or a live WAL snapshot exceeds the 512 MiB limit while `transcript_full.jsonl` is readable, mv2 reads `transcript_full.jsonl` without database enrichment (recording the reason on `TranscriptSource.reason`); transient concurrent changes, symlinks and corrupt databases still fail closed rather than flipping positions.
- When `conversations/<uuid>.db` is the primary source (no `transcript_full.jsonl`), closed databases open read-only in SQLite immutable mode (or from a private copy on Linux) and live WAL databases replay committed frames in memory up to 512 MiB per file. Unknown `user_version`, incompatible tables or columns, unknown `step_format`, oversized live snapshots, symlinks and corrupt files fail closed instead of falling back to lossy `transcript.jsonl`. Positions chain `trajectory_id` with each step's number, type and creation time (`<idx>:<chain>`), never its status or content, matching the normalized reader, and body reads verify `trajectory_id` and every preceding step revision on snapshot changes.
- Antigravity logs only the steps it takes itself. In a conversation mv2 wrote, `transcript_full.jsonl` therefore starts at the first new step (checked live on 1.5.30). The steps before the log's first line come from the database, with their database positions. Without the database, the history starts at the log's first line and `gap` names the step before it.
- `USER_INPUT` is `prompt` (`source="human"` for `USER_EXPLICIT`). `USER_INPUT` with `source: SYSTEM_SDK` is a message mv2's hooks injected: `prompt` with `source="plugin"` when no turn is open and `mid_turn` while one is. `PLANNER_RESPONSE` is `response` and ends the turn when `status` is `DONE` with text and no `tool_calls`, or `CANCELED`/`CANCELLED`/`INTERRUPTED`. A failed one (`ERROR` or `INVALID`) has `stop` `error` but doesn't end the turn by itself, because Antigravity may try again. It closes the turn only when a `SYSTEM_MESSAGE` or a message from mv2's hooks comes before the model goes on, so a failure with nothing after it isn't finished until the next prompt. `GENERIC` rows from `MODEL` are `tool_result`; a `GENERIC` row with `status` `CANCELED`/`CANCELLED`/`INTERRUPTED` closes the prior open turn only when the next non-`injected` row is a `SYSTEM_MESSAGE` or hook-injected `SYSTEM_SDK` `USER_INPUT` (never when another `MODEL` row continues the turn, and without setting `ends_turn` on the tool row itself).
- `SYSTEM_MESSAGE` rows carrying Antigravity's `Stop hook blocked termination:` envelope (follow-ups from mv2 releases before hook injection) are `prompt` (`source="plugin"`). Rows carrying `[Message] ... content=` with `sender=system` and `priority=MESSAGE_PRIORITY_HIGH`, `priority=MESSAGE_PRIORITY_NORMAL` or no priority field (excluding server-restart notices and mv2's fixed wake ping, which is `injected`) are `agentapi` deliveries: `mid_turn` while a turn is open and `prompt` when idle (`source="plugin"`). Rows with `sender=<conversation>/task-<n>`, or with database `event_type="task_notification"` and a non-`system` sender (for written sessions carrying foreign task IDs), use `source="task-notification"` (`mid_turn` while a turn is open, `prompt` when idle). Rows with a plain UUID sender, or with database `event_type="agent_message"` and a non-`system` sender, are inter-agent messages with `source="peer"` (`mid_turn` while a turn is open, `prompt` when idle). Low-priority system notices (such as Antigravity's `priority=MESSAGE_PRIORITY_LOW` server-restart notice), other `[Message]` senders and all other system messages are `injected`.
- In a long conversation Antigravity empties its oldest steps in the database and marks them `CLEARED`. That is its clean-up, not a rewind and not a `/clear`: the steps stay on the history, with their turns and refs, and no cursor moves. A cleared step may no longer say who sent it, or that it starts or ends a turn. Its log line still does: the line with the same number, type and creation time. `CHECKPOINT` alone decides what is in context.
- `CHECKPOINT` rows are `compaction` and advance `context_from` so earlier rows read as out of context.
- A rewind deletes the later steps from `conversations/<uuid>.db`, and the next steps take their numbers. `transcript_full.jsonl` isn't rewritten: it stays as it was until the next prompt, and the new steps are then appended under the same numbers (checked live on 1.5.30). So a `step-<n>` ref or turn ID can name another row after a rewind, and the source sets `refs_reused`.
- On the JSONL path, a line whose step number an earlier line already has, or that is lower than every earlier line's, starts a new branch: every earlier line from that number on is discarded. After a rewind, a line is current only if the database's step with its number has the same type and creation time. While the log is behind and no line is current, the database's newer steps come after the old lines. Until the next prompt, the database shows the cut, and lines past its last step are discarded. Discarded lines stay in the stored rows with their positions, but they are off the history and have no ref, so `step-<n>` always names the current step. Database facts, the context start and turn events use only the lines on the history. Parallel tools can log their steps out of order. That repeats no number, so it isn't a rewind.

## History and context

The **history** is the conversation as it now stands, across every
compaction, without the rows a rewind abandoned. The adapter computes it,
since only it knows the harness's linking rules (Claude: `parentUuid`, and
`logicalParentUuid` across a boundary; parallel tool results branch off their
own call). A row off the history is **abandoned**.

A compaction that stores rows again keeps the IDs of their calls. So a Claude
result belongs to the nearest call above it with that ID, and is on the history
only with that call, or by the ID alone when that call was never stored. The
result of a copied call stays with the copy.

- A history read (`history=True`) returns the history's rows in order and
  takes an optional **tip**, a row ref. Right after a rewind,
  before the next prompt, only the live session knows which branch is
  current. Without a stored tip, the history starts at the newest leaf. A read
  with a pinned `tip` is told what a read at the head is told, and no more:
  `diverged` with a resume when a change takes its cursor's row off the history
  walked from the tip. A compaction that keeps the tip's message changes the
  history before the cursor without saying so, as one at the head does;
  `history_version` rises.
- A Claude compaction can keep the end of the last turn (the boundary's
  `preservedMessages`). The kept rows keep their old parents, before the
  boundary, but the live session holds them right after Claude's summary, so
  the history puts them there, even where their old parents don't lead. The
  compaction that moves them raises the history version, since its boundary
  and summary come before rows already read. A tip that is one of them, as the
  live session's last message is right after an idle or automatic compaction,
  is read through the latest compaction that kept it: everything before it,
  the boundary, the summary and the kept rows. Rows stored after that summary
  are left out, since the live session no longer holds them.
  A rewind to a kept prompt hangs the next row on the kept row before it, or
  leaves that row as the tip. The history then holds the kept rows up to there,
  after the summary as before, and not the later ones. A later compaction whose
  boundary links to a kept row is read the same way, so both compactions are on
  the history, and rows both kept follow the later summary. After a rewind to
  the *first* kept prompt, the next row hangs on the summary: the running
  session drops the kept rows, but a resume brings them back, and the history
  follows the resume. A later compaction can show which of them were really
  left: "Summarize from here" names the earlier boundary and the kept rows still
  there, and a boundary that links to the earlier summary had none left before
  it. The others were rewound, and are off the history, or replaced by that
  later compaction, and then they stay as its replaced rows (below). Where no later
  compaction shows it, they stay.
- The rewind list's "Summarize from here" keeps the rows *before* a person's
  message and replaces the rest: its boundary is the kept rows' anchor
  (`anchorUuid`). The history then holds the boundary, the kept rows, the rows
  the summary replaced, and the summary. Only a rewind takes rows off the
  history. A compaction never does: what it replaced stays, out of context.
  - The replaced rows start after the last kept row (`logicalParentUuid`), on
    the history as it stood before the boundary. A tool's result counts right
    after its call there, as in Claude's session: a message typed while the tool
    ran can be stored before it. They end where that history
    ended, or right before a person's message (a mid-turn one too): a rewind
    with nothing sent after it isn't stored, so the last rows can be rewound
    ones. The boundary's `messagesSummarized` counts the messages that were
    live, so the end is the one whose live rows come closest to it. Claude also
    counts progress messages, which it never stores, so the count can be a
    little higher than the rows. Without a count, the rows up to the boundary
    are taken. After a rewind to the first prompt an earlier compaction kept,
    the count also tells whether the kept rows came back (a resume) or were
    rewound; a tie means rewound.
  - At the conversation's first message it keeps no row, so its boundary has
    no link and no kept rows, only the count (2.1.346). The rows it replaced
    then come before the boundary, as after any other compaction.
  - A rewind to a kept row drops the summary, and the rows it replaced with it.
    A row that hangs on the boundary itself follows a rewind to the first kept
    prompt: a resume puts the kept rows back before it, as behind a summary.
    A later compaction that leaves the summary out ("Summarize up to here" at an
    earlier message does) leaves the replaced rows where they are.
- A **gap** is a parent the history needs that Claude never stored (its writes
  failed for a while), or a link back into rows the history already holds, as
  when an automatic compaction's boundary links to a row Claude stored after
  its summary. It is reported on the read. When a Claude compaction lies
  between the tip and the gap, no gap is reported, and the read names that
  compaction's summary instead (`summary`, 1.14): it stands for what is missing.
  Every row the links still reach stays on the history, before the compaction
  too, since only a rewind takes rows off. So the summary isn't always the first
  row, and it can repeat turns that are there. Tree compaction puts it first and
  has those turns twice, where a gap would stop it for the rest of the session.
  This is also how a session reads whose old rows a clean-up removed. A
  compaction here is a boundary with Claude's summary under it: directly, for a
  manual `/compact`, or under the attachment rows (the turn's instructions,
  session context and date) that a compaction run as a turn starts stores
  between them, never under a message row. A fork (`--fork-session`, `/branch`)
  is the one exception. It stores the rows since the last boundary in the order
  the session has them: the kept rows come after their boundary, and after
  "Summarize from here" the summary hangs on the last of them (2.1.347). That
  summary is the boundary's too.
- The typed `/compact` row stays on the history, although the boundary's link
  skips it. It is the last one typed after the previous boundary in the file, so
  one that an earlier compaction answered never comes back. The rewind list's
  two options, the only ones that write a count, answer none.
- A row without a ref (Claude's API request records, queue and title rows)
  belongs to the history with the nearest row before it that has one, and
  comes right after it, so it is abandoned exactly when that row is.

A row is **in context** when the latest compaction on the history kept it:
from the latest boundary on, or every row when there was none, except the rows
after it that a summary replaced. The adapter names those
(`TranscriptView.replaced`) and core leaves them out. The latest boundary is
the one stored last: after Claude's "Summarize from here", an older boundary
that it kept follows it in the history. The model may
still receive less (Claude's server-side context editing, thinking a model
drops).

## Turns

Core groups turns once, from labels, over the history. No adapter implements
turns.

- A `prompt` row starts a prompt turn, which becomes the current one.
- A `command` row starts a command turn, which holds its `command_output`
  rows and the `compaction` rows written while it is the latest turn (so a
  typed `/compact` holds its compaction).
- A command turn's `command`, `args` and `preview` come from its first row
  that names a command. A caveat can start the turn before that row. When no
  row names one, `command` and `args` are `None` and the preview is its first
  row's.
- Every other row joins the current prompt turn.
- Rows before the first turn form the `preamble` turn.

A command run mid-turn is its own turn, and the running turn's later rows
stay with their prompt. Turns are listed by where they start. A turn's ID is
its first row's ref. Since turns interleave in history order, each history
row names its turn (`Row.turn`, 1.14; `None` for an abandoned row), so a
plugin slices one history read by turn instead of reading turn by turn.

**Finished:**

- A prompt turn is finished once a later prompt turn is stored, or a
  turn-end row of its own, timed at or after its prompt. A command turn run
  meanwhile doesn't finish it. A turn-end row without a usable time leaves
  "finished" unknown.
- A command turn is finished once a `command_output` row is stored after the
  last row that names its command (any `command_output` row when none names
  one), so a command's echo alone doesn't finish it.
- Claude's turn-end rows are `system/turn_duration` and its interruption row
  ("[Request interrupted by user…"). An interrupted turn usually writes no
  `turn_duration`.
- Claude writes a turn's last rows after its Stop hooks run, so a turn never
  counts as finished from the Stop hook or the agent's status alone.

## Turn events

A plugin follows conversations through the event journal: an event when an
input starts or joins a turn, and one when the turn ends (asked for by a
plugin author, 2026-11-20). Any harness that provides transcripts gets them
the same way, whether it reports each edge or only which rows it stored
(below). They carry no text: a plugin reads the rows through this protocol,
with `transcripts.read`.

| Event | `data` |
| --- | --- |
| `turn.started` | `turn`, `kind`, `ref`, `generation`, `resolved`, `source`, `message`, `first_task` |
| `turn.joined` | `turn`, `ref`, `generation`, `resolved`, `source`, `message` |
| `turn.ended` | `turn`, `kind`, `ref`, `generation`, `resolved`, `state` |

- `turn` and `kind` are the turn's ID and kind as the turns above group it, so
  a skill a harness stores as a prompt is a `prompt` turn. `ref` and
  `generation` are the row's cursor: the input's row for a start or join, the
  turn's last stored row for an end, its own turn-end row included where the
  harness has stored one, or the last row the harness's in-session part saw
  where it can't see that one (a compaction writes a `/compact`'s output
  straight to the file). `resolved` is true when mv2 proved all three; false
  when it couldn't, and then they are null. An unresolved event is published
  anyway, in its place, never dropped; a plugin pairs a null-turn start and
  end by order, since a conversation runs one turn at a time. A compaction run
  mid-turn can cut the running turn's opening row out of the history, which
  then starts at the compaction's summary, so the rest of that turn is the new
  history's preamble. A join or end of that turn still names the turn its
  start named, and its `ref` and `generation` name its row in the new history,
  so a plugin matches it to the start it saw and reads the reply from there.
- `source` is `person` (typed in the terminal), `mv2` (an input mv2 delivered:
  a message, including the one a wake starts the resumed session with, a
  plugin's send, an answer, a command run with `mv2 slash` or by `mv2 rename`,
  the launch's task)
  or `harness` (anything else). `message` is the mv2 message ID for a message,
  from which a plugin reads its sender, and null otherwise; mv2 matches the
  delivery from its own records, even in a large inbox, including one the harness took in after
  moving to a later conversation of the same launch (a `/clear` typed while it
  was queued), and never adds the ID to the row or anything the agent sees.
  `first_task` marks the start of the turn that ran the launch's task, when
  the harness proves that input was the task; a wake's message is not a task.
- `state` is `finished`, `interrupted`, `error` (a model or harness error
  ended it, where the harness records one) or `unknown` (the harness can't
  tell, or mv2 closed the turn because its end was never reported). A plugin
  never matches a harness's interruption text.

**Order.** A turn starts once, before its joins and its end, and the journal
keeps the order the harness reported them in (within one report of stored
rows, the order the rows were stored), prompt events and status changes
included: a turn's end comes before the `idle` that follows it, whenever mv2
can see the end by then. A harness may continue a turn on its own after it
ended, with no new input; the turn then ends again with a later `ref`, and the
latest end wins.

**From stored rows.** A harness whose rows core groups can report which rows
it stored instead of each edge: the newest row it proved stored, whether a
model call started or ended there and how it ended, and which of the rows were
mv2's deliveries. Core then derives the events from its own grouping of those
rows, in the order they were stored: a start for each turn that opens among
them, the previous prompt turn's `finished` end before a later prompt turn's
start, a join for each input that joins a turn, a command turn's end once it
is finished, or with the state the harness gives for a command it ran itself
that stored no output (a cancelled `/compact`), or as `unknown` at the next
turn's start, and, when a call ended, the end of the prompt turn it ran, with
the state the harness gave. So the events name the same turns as a transcript
read, whatever the harness stores. `source` is `mv2` for a row whose delivery
mv2 matches (for a command turn, the row that names its command), `person` for
one the harness proves was typed in its terminal, and `harness` otherwise.
Rows on an abandoned branch publish nothing, and events already published for
them stay. Core reads the rows from the harness's saved index where it
answers, within about half a second per report. Where it can't (no usable
index yet, as after an upgrade, a rebuild or in a fresh process), core reads
the transcript within the same bound as any read in the plugin host, 60
seconds, and the reports staged behind wait meanwhile. A reported row not
stored yet gets a short wait. A busy conversation binding uses the read's
existing bound. Only if the rows still can't be read does core publish in
their place what the report proves alone: one unresolved start where a call
started, carrying the message when the report names exactly one mv2 delivery
and source `harness` otherwise, since only the rows say who typed an input; an
unresolved join for each mv2 delivery a report made while a call ran names,
carrying its message; and an end with the harness's state where one ended. It
then goes on from there, so nothing comes later out of order, and a later
report whose rows can be read resolves that turn's joins and end from them.
Claude reports this way; Codex and Antigravity report each edge.

After an upgrade, pending explicit edges are published as before. If the first
stored report has no starting boundary, core resumes after the last published
explicit row it recorded, or after the active turn's opener on older ledgers
that recorded only that opener. When an older ledger records closed turns but
has no checkpoint, a report with no starting boundary covers through its
reported row without replaying the conversation. If the agent goes idle while
a turn its explicit edges opened is still open, before the conversation's
first stored report, core first looks in the transcript for that turn's own
end row only, and publishes its end before the `idle` when it finds one; the
stored reports after it then start past that row. Without that row nothing is
inferred from the status: the turn ends with later evidence, or `unknown` at
the next start. A follow-up that the plugin from before the upgrade delivered
in the moment before the upgrade reloaded it, behind a running call, starts
its turn with source `harness` and no message: that plugin recorded no row for
it, and core never matches a delivery by its text.

**Inputs taken in together.** A harness can take several stored inputs in at
once, such as ones queued behind a turn. Each is still named as the turns
above group its row, and none is merged into another: an input whose row opens
a turn gets its own `turn.started`, and one whose row joins a turn gets
`turn.joined`, each with its own `ref` and, for an mv2 message, its own
`message`. Which of the two it is follows the harness: where it answers the
inputs in one turn, as Claude does, the later ones join the first one's turn.
Where it answers each in a turn of its own, a turn that the next input's turn
follows before any reply of its own ends
`finished`, since a later prompt turn is stored, with `ref` its last stored
row, usually its input's own. It holds no reply, so its `finished` doesn't
mean its input was answered: the reply to them all is in the last one's turn,
whose end says how it went. These edges come when the harness takes the inputs
in, in the order their rows were stored: each such turn's start and end come
before the next input's start, and all of them before the last turn's end and
the `idle` after it; against `working` they are like any start. Core keeps
each start's own message and never matches one input's delivery to another's.
Where a harness reports each edge, an end it doesn't report is still recorded
as `unknown` by the next start, as for any missed end; where core derives
them, it ends such a turn `finished` itself.

**Missed ends.** A new turn whose predecessor's end was never reported records
that end as `unknown` first. A command turn that starts while a prompt turn
runs doesn't end it: the prompt turn stays open and ends with its own end. A
launch's end, a crash noticed later, or a conversation switch ends an open
turn as `unknown` before `agent.exited`, `agent.killed`, the next
`agent.launched` or `agent.session`. A harness that reports each edge reports
every edge of a conversation, an input stored there and never taken in
included, before it records the switch away from it: core takes edges only for
the agent's recorded conversation, so one reported after the switch is lost,
and a lost start has nothing to stand in for it. Where core derives the
events, a switch first derives the old conversation's remaining turns from its
file, up to its last stored row, so a turn whose own end is stored ends there,
`interrupted` at an interruption the harness stores and `finished` otherwise,
a turn already ended isn't ended again, and only one still running ends
`unknown`; a later report for that conversation still counts while mv2's
records prove it the same launch's earlier conversation. An end or a join
whose turn's start mv2 never saw is recorded alone, resolved from its rows:
the in-session part reloaded mid-turn, or the start's row was among rows core
covered without publishing them, after an upgrade or a reload with nothing to
resume after. After a gap the journal no longer holds, a plugin reads the
turns once.

**How it's kept.** A status report never reads a transcript: the harness's
report, each edge with its native row and turn or the rows it stored, is
staged with the status change in the agent's ordered queue, and the agent's
status is recorded at once. A status report looks up which plugins subscribe
once for all the events it records, and skips reading plugin settings only
when no plugin here could subscribe to any of them. The plugin host then
resolves each staged edge off every report path: it derives the events where
the harness reported stored rows, proves the public turn ID, cursor and
generation (from the harness's own small index where it keeps one, otherwise
from a bounded read in a separate process), maps the delivery to the message,
and publishes the queue in order. So a status event in the journal can trail
the agent's status by the time resolution takes, but never comes before an
edge staged ahead of it. Edges are staged only while a plugin subscribes to
turn events. The queue lives in the agent's folder, so a host restart resumes
it. The host resolves at most 512 entries per agent in a batch. Entries beyond
the active queue spill to files beside it, in order. Spilled explicit
turn edges publish with unresolved cursors. Spilled stored-row reports
still go through grouping to discover the events they represent. Other
events publish as usual. These files exist only while the host falls behind
or isn't running, and each is removed, oldest first, once everything in it
is published. Nothing staged is ever dropped. Turn events carry only the public
turn ID and cursor fields; what the harness reports privately for each edge
stays in the queue.

A staged edge wakes the host, and a recovery scan picks up missed wakes. The
host reuses workers for indexed reads. Full reads and index builds run one at
a time in a process that exits.

## The adapter's part

An adapter that provides transcripts implements `TranscriptProvider` in
`harnesses/types.py`: a view of one generation for one tip (row facts without
bodies, the history order, where context starts, the gap), row bodies by
index, and whether an earlier generation's transcript can still be found.
Its methods are observe in `EFFECTS`. Core owns cursors, bounds, the
generation token, turn grouping and the access checks, and never parses a
harness's rows.

**What a cold read costs.** A view starts from the harness's own index of the
transcript, which a fresh process must build before it can answer. Built from
nothing, that is a full read of the transcript, and it grows with its size:
tens of seconds for a transcript of a few hundred megabytes, against core's
read limit. So an adapter may persist its index across processes, in the
agent's folder: proved against the transcript by a digest of the bytes it
covers, extended by parsing only the lines appended since, rebuilt from
scratch when the proof fails, bounded in size, and holding nothing of a row's
text beyond what the index needs. A fresh process then starts from the saved
index instead of a full parse, so a cold read stays well inside the limit. The
same index can also answer the turn events' cursors.

The Claude adapter reads every transcript through
`harnesses/claude/transcripts.py`: finding a session's copies (the folder
rule, regular files only, an unreadable folder that could hold the session as
"can't tell"), an incremental index of the newest copy, rebuilt when the
copy shrinks, changes inode or changes before a cursor, and raw copies for the
evidence readers.

A Claude session the adapter writes from a normalized transcript is written
for the Claude Code version the caller names in `settings`, else for the one
the target agent is launched with. That one is read with `claude --version`,
once per binary per process, waiting at most two seconds; when it can't be
read, the session names no version, as before. A session written for a version
that numbers turns is numbered on past a plugin's compaction, where Claude
itself stops numbering; nothing reads otherwise for it, and a resumed Claude
goes on numbering from there.

## Models

`mv.universe(root).harness(NAME)` gives a harness's `info` (what
`mv.harness_info` gives), `models()` and `check(model, effort=)`. Both calls
are observe, need the plugin on in that universe, and spend nothing: a
settings screen checks a model before a run would fail on it.

- **From a table, for Claude.** `scripts/gen_claude_models.py` updates
  `harnesses/claude/models.json` at each Claude Code version check, and stamps
  it with that version. Since 2.1.339 the binary holds no readable catalog, so
  it takes names, limits and the picker from Anthropic's public catalog, and
  efforts, default efforts and what an alias means from Claude Code itself,
  asked on each provider without a model request. Neither gives a model's IDs
  on other providers or its `[1m]` window: those are kept by hand, and the
  script stops on a model the table lacks. An effort list may differ by
  provider (`efforts_on`). mv2 never asks Claude at run time, nor reads Claude's
  `cache/model-catalog` or any other account cache (the user's choice).
  `source` is `"table"`; a harness that lists its own models natively will say
  `"native"`.
- **For a provider.** Aliases and IDs depend on where the harness sends
  requests: first-party `sonnet` is not Bedrock's. The adapter decides the
  provider the way Claude does, from the environment a launch from this
  process would get (the harness's settings `env` over this process's,
  without mv2's own variables). A cloud gateway chosen from Claude's login
  state isn't visible to mv2, so aliases there may resolve to older models.
- **Defaults and hidden models.** A model's default effort is the one Claude
  Code says it would use; none where the model takes no effort on that
  provider. The public catalog's global default model is marked `default`, and
  a model its picker doesn't list for the launch's provider is `hidden`
  (`--model` may still take it). None of this is the account's, so an account
  may not offer every model or may have another default.
- **The check refuses what Claude Code would change silently.** Claude Code
  never rejects an effort: an effort a model doesn't take is sent as another,
  or as none. So `check()` is not ok for one, with the reason ("claude-sonnet-4-6
  does not take effort xhigh"). `[1m]` is accepted only where the model has a
  long context window. A model the table knows but the provider doesn't offer
  is not ok.
- **Free-form.** Claude takes models the table doesn't list (account-specific
  ones, newer ones). Those pass the check with `verified` false and a reason
  saying the table doesn't know them; Claude decides at the request.
- **`effort`** in a check is what a run would use: the one given, the model's
  default when none was given, or none for a model that takes none.
- **Codex's release table.** `harnesses/codex/models.json` is generated by `scripts/gen_codex_models.py` from the official release's `codex-rs/models-manager/models.json`, with its version and source hash. It never reads an account cache, a running daemon or `model/list`. The table supplies IDs, display names, efforts, default effort, input modalities, context windows and picker visibility. The first picker-visible model by native priority is the release default. Account defaults and custom providers can differ, so `provider=None` and a verified check means the release table knows the ID and effort, not that an account offers it. Unknown IDs remain free-form and unverified. No environment variable alone proves Codex's configured provider or login mode.
- **Unavailable.** A harness without models (Pi for now, a custom
  command harness) raises `api.ModelsUnavailable`, so a settings screen can
  offer a free-form field. An adapter's own failure becomes the same error
  with a fixed reason, never with what the adapter read.

An adapter provides models by implementing `ModelProvider` in
`harnesses/types.py`: `models(environment=)` and `check_model(model, effort=,
environment=)`, both observe in `EFFECTS`. Core passes the environment; the
adapter reads only the variables it needs from it.

## The one-shot run

`harness.run_once(messages, prompt=, system=, model=, effort=, agent=,
transport_retries=, timeout=, cancel=)` (API 1.14, `spend`, needs
`models.FAMILY`) gets one model reply to a context the plugin supplies, with
no tools and no saved conversation. `run_options()` (`observe`, but it may start
the harness once per process to read its version) says whether a
harness runs at all and what it keeps. Claude and Codex implement it; Antigravity CLI (1.5.14 lacks a zero-tools headless mode, a persistence-free option and synthetic conversation-history import), Pi and custom harnesses report it unsupported.

- **Messages.** A `Row` is the native passthrough: this harness's format, with
  its body, used in the order given as one linear conversation, with the
  fix-ups only the adapter knows. A `Message(role, blocks)` of `TextBlock` and
  `ImageBlock` is built by the adapter. Shape errors the API sees (types, a
  row without a body or of another format) are `api.Error`; the harness's own
  checks (Claude: messages, when there are any, end on the model's, and
  every tool call is answered; with none the prompt runs alone)
  are `RunError("invalid_request")`. Both come before anything is written or
  spent, and so does `check_model` on the run's environment.
- **Environment.** What a launch from this process gets (its environment
  without `MV2_*`, the harness's `unset_env` removed, its settings `env` on
  top), then, for `agent=`, that agent's replayable `HarnessInfo.storage`,
  then a final scrub of every agent identity. Unproven storage is refused
  ("resume it once") except inside the agent's own session. A relative
  storage variable is made absolute where it was set (the agent's recorded
  workspace, or this process's directory without an agent), since the run's
  process starts in a directory of its own. Provider routing
  is this process's, not the agent's: launches don't record it.
- **The run** is core's (`runtime/runs.py`): a private directory under
  `~/.multiverse/runs/`, including when `~/.multiverse` is a home-folder
  universe. The complete destination, including plugin, owner and run UUID,
  stays outside agent folders and every universe's `state/`, `subverses/`
  and `trash/`, the namespaces mv2 scans or removes. Both the destination and
  protected folders are resolved through links. `run_options()` checks the
  plugin/owner directory with the same rule; execution checks its exact run path. The adapter's declared session
  file is created exclusively and removed afterwards, and a small supervisor owns
  the child's process group, the deadline and `cancel`, and stops it with TERM then KILL
  when the caller ends. A reply is returned even when cleanup leaves
  something behind: the next run sweeps what is proven dead, and `mv2
  doctor` reports what is left. Input is bounded at 32 MiB (over it,
  `too_long`); output is bounded and never logged.
- **Errors** are `api.RunError` with an open `kind` (`rate_limit`,
  `usage_limit`, `refused`, `too_long`, `invalid_request`, `timeout`,
  `cancelled`, `unavailable`, `failed`) and `retry_after`, carrying the
  harness's own error text and never the run's input or reply.
- **Records.** Each run appends its metadata (time, harness, model, agent,
  input, output and cache read and write tokens, cost, duration, outcome) to `state/plugins/NAME/runs.jsonl` in the
  run's universe, never content; `mv2 plugins info` sums the last day. The
  event journal is not that record: it is written only while a plugin
  subscribes, and pruned.

### Claude

The Claude plan (`harnesses/claude/run.py`) resumes a session it declares in
the selected store's `projects/<key of the run directory's real path>/`,
named by the run's ID, and keeps nothing. With no messages it declares no file
and leaves out `--resume`: Claude answers the prompt alone. A run directory
whose key would pass 200 characters gets Claude's own shortened name: its first
200, `-`, and a base-36 hash of the path:

```text
CLAUDE -p --resume RUN_ID --no-session-persistence --tools ''
  --strict-mcp-config --disable-slash-commands --setting-sources user
  --max-turns 1 --output-format json --model M [--effort E]
  --system-prompt S --system-prompt-snapshot off -- PROMPT
```

- **Command.** `CLAUDE` is the harness's `claude` looked up once on the
  run's own `PATH`, as one absolute path: `run_options()` checks that
  binary's version and the plan runs it, so a `PATH` from the harness's
  settings can't make the check and the run use different Claudes. The
  prompt comes last, after `--`, so Claude reads it as text whatever it
  starts with; before `--`, a prompt such as `--resume=ID` would be an option
  and read another conversation. `--max-turns` is hidden in Claude Code's
  help but present.
  `--system-prompt-snapshot off` (2.1.267 and newer; `run_options()` refuses
  an older Claude) keeps a recorded prompt from replacing the run's own. The
  model and effort are the ones `check_model` resolved for the provider; a
  model that takes no effort gets no `--effort`.
- **Environment.** The plan adds only its own variables:
  `CLAUDE_CODE_MAX_RETRIES` from `transport_retries` (0 to 15),
  `CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK` and
  `CLAUDE_CODE_DISABLE_REFUSAL_RETRY` (Claude retries a refused request and
  can switch models after a flagged message, so a refusal would otherwise come
  back answered by another model), and `CLAUDE_CODE_DISABLE_CLAUDE_MDS` and
  `CLAUDE_CODE_DISABLE_AUTO_MEMORY`. It removes
  `CLAUDE_CODE_ENABLE_FUNCTION_HOOKS`, so a run loads no mod; core removes the
  identity every launch drops.
- **What still loads.** `--setting-sources user` keeps the user's own
  settings, so their enabled Claude plugins' hooks and language servers still
  start. `--strict-mcp-config` skips MCP servers; `--bare` would skip the rest
  but reads no OAuth login. The model gets no tools. A real 2.1.312 run read no
  CLAUDE.md from its own folder even without the switch, which stays for the
  user's `~/.claude/CLAUDE.md`.
- **Cleanup.** The supervisor creates and records a private `.claude/` in the run's working directory. Once the run's process group has stopped, it removes that directory and its contents after checking its recorded identity. The session file in the selected Claude store is tracked separately.
- **Rows** (passthrough) get the run's session ID, folder and a linear parent
  chain; `isSidechain`, `logicalParentUuid` and `agentId` are dropped, and
  recorded usage is cleared, since Claude sizes a resumed session from the last
  usage it finds and would refuse a small run as too long. Each keeps its
  recorded model: copied thinking carries the writing model's signature.
  Rows are user and assistant rows with their bodies, plus a message Claude
  took while busy (a prompt typed or a message delivered mid-turn), which it
  stores as an attachment of type `queued_command`: that is conversation, and
  Claude replays it in a resumed session. Any other attachment is Claude's own
  and is refused.
  Claude runs a response's tool calls as they stream in and stores each
  result as soon as its call ends, so one response with several calls can be
  stored call, call, result, call, result. The session lays such a response
  out as the API saw it: its own rows in their stored order, then the rows
  holding the results of its calls. Only a row that holds nothing but results
  for that response's calls moves; anything else ends the response there.
- **Messages** (built) are stored the way Claude stores them: a user message
  as one row, images only there; an assistant message as one row per block,
  sharing one message ID, `end_turn` on the last only, on the run's model,
  with empty usage. No title row: a real run needed none.
- **Normalized turns** (`normalize/writer.py`) are written as a Claude session
  would hold them, whatever harness they came from. The run gets what was said
  since their last compaction, with its summary. It doesn't get the context that
  a harness adds to its sessions, such as the folder and the date, since the run
  has its own. What Claude can't be given is in the reply's `lost`.
  A turn that got no reply ends as Claude ends one, so that the next prompt
  doesn't join it: a failed one with Claude's API error reply, which the model
  is never sent, and one with no end of its own, when another turn follows,
  with "No response requested.", as Claude writes it when a session goes on
  after such a turn (2.1.358).
  The last turn may have ended without a reply, in an interruption or a tool's
  result: Claude puts "No response requested." between that and the prompt. One
  that ends with a prompt is refused, since the model would answer both.
- **Checks** before anything is written: the conversation ends with an
  assistant message, every tool call has exactly one result in the next user
  message, no result lacks its call, and no call ID repeats (Claude fails
  those as a 400 `tool_history_mismatch`). A response split by a typed
  prompt is not refused: Claude 2.1.312 resumes it and sends one assistant
  message with all its calls, then their results and the prompt in one user
  message. The check refuses only what Claude would refuse, since a refused
  turn is never built.
- **Reply.** Claude's JSON result. Its typed `api_error` comes first:
  `usage_limit_reached`, `model_requires_usage_credits` and
  `long_context_credits_required` are `usage_limit`;
  `tool_history_mismatch` is `invalid_request`; `safety_monitor_blocked` is
  `refused`; `no_response` is `rate_limit`; `provider_credentials`,
  `gateway_signin_required`, `gateway_session_expired` and
  `api_key_auth_disabled` are `failed`. Then the text rules: `stop_reason`
  `refusal` is `refused`, "Prompt is too long" `too_long`, a 404 on the model
  `invalid_request`, 408, 429, 529, 5xx, overloaded or network `rate_limit`,
  a usage-limit message `usage_limit`, anything else `failed`. A failed run
  still reports the model, usage and cost the result gives. `retry_after` is
  None: the JSON result has none.

### Codex

The Codex plan starts an owned `app-server` over stdio in a disposable home. Its same-model catalogue removes tool declarations, with explicit settings disabling the remaining tool and extension paths. The private app-server greeting must match the planned executable. Release qualification verifies the tool inventory in an isolated native run. Production has no request proxy or per-request attestation. The native file-login links and refresh behavior are described in [harnesses](../use/harnesses.md#codexs-questions-and-one-shot-runs).

Login preflight checks credential metadata without reading credentials. It opens configuration nonblocking, refuses symlinks, and checks the descriptor is a regular file distinct from both credential targets by device and inode. Only that validated descriptor receives a bounded read. Special or unverifiable files report unavailable during synchronous capability and plan checks, before any producer starts.

The adapter's dialogue runs in the caller. Core relays bounded JSON objects, owns the child process group and removes the declared private tree after proving the producers stopped. It never follows the borrowed login links during cleanup. EOF, cancellation and scope disappearance stop the private process. Journals contain ownership metadata, not prompts, replies or credentials.

Native rows are replayed in the supplied order. The reader's model-membership rule excludes UI echoes and runtime metadata. A compaction replaces the prefix with its `replacement_history`; legacy compactions without a complete replacement history are unavailable. Historical tool calls and results remain conversation. `additional_tools`, tool-search declarations and saved dynamic-tool configuration do not restore capabilities. Removed declarations are reported in `Reply.lost`.

A plugin supplies `session_meta` and `turn_context` rows to establish encrypted-history provenance. The preceding `turn_context` identifies the writing model. A settings update cannot relabel items from that turn. Reasoning supplied as raw rows requires the same model and a matching creator account. For normalized turns, Codex keeps encrypted Codex reasoning across a model switch when the verified account and provider match. This follows the native request history. A different harness, account or provider gets no ciphertext.

Only encrypted items that survive compaction require a login check. This includes encrypted tool arguments, result blocks and agent messages. If the login cannot be verified, Codex omits optional encrypted content and reports the loss. A raw encrypted checkpoint requires its original model and login. A normalized checkpoint can keep its readable summary or an unavailable-summary notice with the retained entries. Neither path restores the discarded prefix.

Built messages preserve text and image order. A successful reply contains text and last-turn token usage. Dollar cost remains unknown.

Codex `ask` uses this same provider with an exact recorded generation and a pinned in-context transcript snapshot. Core revalidates the captured generation and storage just before starting; the live agent can continue during inference. The copy preserves the agent's base instructions, model, effort and encrypted history as its next native turn would. A gap, unreadable model row or repeated snapshot change makes the question unavailable. Only the copied rollout is resumed, under a fresh private identity; the live daemon and original session are not contacted.

An ask Codex doesn't answer has a refusal code, as for every harness. A refusal by either version check, of the installed CLI or of the private process's greeting, is `unchecked`. A conversation whose rollout holds only its header and any initial settings has no turn yet, and is `no_turn_yet`. A missing identity or storage, and the snapshot cases above (a gap, an unreadable model row, a snapshot that keeps changing), are `failed`, with the reason saying which, though the run's own outcome stays unavailable. Codex asks from the agent's saved history, so it answers for a stopped agent or from an earlier launch, and never refuses with `not_running`.

The question's model and effort come from the latest `turn_context` or `thread_settings_applied` in the whole stored history, including before compaction. A settings snapshot must belong to the recorded thread and name the standard provider and model. Its omitted effort means the default. Unreadable or unproven current settings make the question unavailable. Copied turn contexts remain unchanged, preserving the separate writing-model provenance.

## Later

- **Conversation entries**: each row's content in one form for every harness
  ([transcript normalization](transcript-normalization.md)).
- **Pi reading, models and one-shot runs; a schema for the reply; provider routing recorded at
  launch for per-agent runs** ([future work](future-work.md)).
