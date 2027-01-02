# Transcript normalization

One harness-neutral form for an agent's conversation, how each harness's transcript is read into it, and how a resumable session of any harness is written from it. This record is the design: schema version 1. The tool catalog is its own page, [normalized tools](normalized-tools.md).

It builds on the [transcript protocols](transcript-protocols.md), which read a transcript as native rows and group them into turns.

## Scope

- **Harnesses:** Claude Code, Codex and Antigravity CLI. Pi reports normalization unavailable until it gets its own implementation.
- **Designed against:** Claude Code 2.1.337 to 2.1.358, Codex 0.174.0 to 0.180.0, Antigravity CLI 1.5.25 to 1.6.7.
- **Reading:** a native transcript, whole or in part, into the normalized form.
- **Writing:** a normalized transcript into a session the target harness can resume, returned as files.
- **Storing:** mv2 keeps a normalized transcript for every agent.
- **Left for later:** placing a written session in a harness's home and starting an agent on it; any `mv2` command for normalization; the commands in [Commands for later](#commands-for-later).

## Principles

1. **Native where the meaning matches.** A tool call or entry is written in the target's own form when the target has something that means the same. Its result is rebuilt in the target's own result text.
2. **A faithful foreign pair where it doesn't.** Otherwise the call and its result are written as a tool pair under the normalized tool's name. No note is added to explain it.
3. **Follow the target.** Where the right native form depends on the target's setup, the writer uses the target session's setup, never what the source history used. MCP tool names, Codex web search, Codex Code Mode and a required model value all work this way.
4. **One copy of every payload.** A result's content lives in one place, with formatting facts beside it as typed fields.
5. **Nothing is invented.** A writer makes up no file paths, token counts, summaries or assistant text.
6. **Losses are recorded.** What a target cannot carry is listed in `lost`. The normalized transcript keeps it.
7. **Same-harness round trips are exact** wherever the source stored enough.
8. **An unknown tool never blocks a conversion** ([the fallback](normalized-tools.md#the-fallback-other_tool)).
9. **Normalize only from native rows.** The stored transcript grows only from rows a harness itself wrote. A session mv2's own writer produced is never normalized back ([the stored transcript](#the-stored-transcript)).
10. **The schema fixes shapes and rules.** The exact native strings each writer produces belong to that harness's implementation.

## The normalized transcript

A transcript is a list of turns, and a turn is a list of entries. Entries are atomic: one piece of text, one thinking block, one tool call, one tool result, or one of the kinds under [Entries](#entries). An Antigravity planner response that holds several of these is unpacked into separate entries that share a native reference and a group ID.

There is no free-form per-harness field. Data that only one harness understands, and that must survive a round trip to it, is carried in a typed **opaque payload**: its format, its bytes, and the harness, model, account and provider it came from. A turn, an entry, a tool call and a tool result can each carry one, `native`, for row fields only their own harness uses. A writer for another harness ignores it, so nothing another harness needs may live there.

### Envelope

| Field | Holds |
| --- | --- |
| `schema_version` | the version of this format |
| `catalog_version` | the version of the [tool catalog](normalized-tools.md) |
| `partial` | whether this is a range of the conversation |
| `session_id`, `generation` | the native session, as the transcript protocols name it |
| `cwd`, `title`, `system` | the session's folder, title and system prompt, where stored |
| `tip`, `gap`, `summary` | as in the [transcript protocols](transcript-protocols.md#history-and-context) |
| `lost` | what a conversion could not carry, one line each |

### Turn

| Field | Holds |
| --- | --- |
| `id`, `kind` | the turn's ID and kind (prompt, command, or preamble for what comes before the first turn), from the transcript protocols |
| `source` | who started it: person, mv2, agent, task notice, schedule, harness |
| `source_harness`, `source_format` | the harness and format the turn was read from |
| `started_at`, `ended_at` | times |
| `end_state` | finished, interrupted or error |
| `end_reason` | why, when the source says: the user, a newer turn, a budget, a shutdown |
| `model`, `effort`, `usage` | as the source recorded them |
| `in_context` | whether the latest compaction kept the turn |

The source harness is per turn because one conversation can hold turns from several harnesses.

### Entry

| Field | Holds |
| --- | --- |
| `kind`, `role` | what the entry is, and whose it is |
| `ref`, `part_index`, `cursor` | the native row it came from, and its position |
| `group_id` | shared by entries unpacked from one native response |
| `at` | its time |
| `working_dir` | the agent's default folder at that moment, where the source records it |
| `phase`, `stop` | an assistant entry's phase and stop reason, where stored |
| `model`, `effort`, `usage` | for one reply, where the source records them per reply |
| `in_context`, `abandoned` | kept by the latest compaction; off the history for this tip |

`working_dir` is recorded for later use. No writer turns it into a `cd` prefix or a per-call folder.

### Text and thinking

A text entry is an ordered list of parts: text, image, audio, file.

A thinking entry holds readable text, an optional opaque payload and a redacted flag. The opaque payload is never written into a different harness. Written back into its own harness, it is kept or dropped as that harness itself does when a person switches models in a session: kept if the harness keeps earlier thinking across the switch, dropped if it drops it. Where that is not established for a harness, the payload goes back only when the model, account and provider match. Thinking is never sent to a different harness's model; a harness may show the readable text where it can.

### Tool calls and results

A tool call names a tool of the [catalog](normalized-tools.md) and carries its typed arguments and a call ID. A call the transcript holds no result for is marked `unanswered`; this is separate from `abandoned`, which marks an entry off the history. A tool result is `ToolResult(content, detail)`: `content` is an ordered list of parts and is the only home of the payload, and `detail` is a typed record per tool from which each writer builds its native result text.

### Roles and usage

An entry's `role` is user, assistant or harness. A harness's own finer role, such as Codex's developer role, lives in the entry's `native` payload. In `usage`, `input_tokens` includes cached input, as mv2's usage figures do.

### Versions

`schema_version` rises when the format changes. `catalog_version` rises when a tool is added or its shape changes. A reader states the versions it produces, and a writer the versions it accepts.

## Entries

Beside text, thinking and tool entries, a transcript holds these.

### Prompts

A prompt is text given to the agent as its input. Its `source` says who gave it.

- **A person's prompt** is an ordered list of parts. An attached image sits at the exact place it was pasted: the text is split at each of the harness's image markers, and the markers themselves are not stored. A writer joins the parts and adds its own markers. Only a marker matched to a stored image is a marker.
- **A message mv2 delivered** is a prompt with source mv2, and its text is kept as delivered, including the `Message from` line. It is written as that harness stores a real delivery: Claude a user row with mv2's plugin origin, Antigravity a user input with the SDK source and no wake-up ping, Codex an ordinary user message. On every harness the model receives an ordinary user message. Nothing from the live delivery is copied: no queue rows, delivery IDs or receipts.
- **On Codex** the transcript does not mark a delivery. The reader identifies one by joining the row's client ID to mv2's saved delivery history, including large inboxes. A busy inbox can ask the reader to retry.
- **A reply to an asynchronous question** is a person's prompt that also holds the question's ID, the question and the answer. Codex gets its own wrapper; the others get an ordinary prompt stating both.

### `user_command`

A command the person typed: its `name`, `args`, `output`, `expansion` (the prompt it expanded into) and whether the model was shown it. Commands are not mapped to each other across harnesses.

A writer does what its harness does for its own commands:

| A command that | Claude | Codex | Antigravity |
| --- | --- | --- | --- |
| only changed the screen or a setting | its command record: the kind Claude sends the model when the model saw the command, and the display-only kind when it did not | nothing | nothing |
| expanded into a prompt | the command line and the hidden expansion | the expansion as a prompt | a prompt carrying the command and its expansion |

Nothing in a stored command is run again on resume, and an unknown command name is harmless on all three.

### `user_shell`

A shell command the person ran from the prompt: the command, its output, and the exit code where stored. Claude and Codex store these and show them to the model; Antigravity stores nothing. It is written natively into Claude and Codex, and always into Antigravity as an ordinary user message, so that its model sees what the others saw.

### `session_context`

Context a harness adds that describes the session it ran in: the folder and environment, the date, the model and user, instruction files, lists of skills, tools, agents and MCP servers, memory snapshots, mode notes and token reminders.

It is kept with a neutral kind and the text the model was given. It is written back only into the same harness. It is never written into a different harness, which supplies its own. Codex's structural state rows belong here too.

The Codex reader tells harness context from typed text by Codex's per-part provenance labels, not by the message's role.

### `harness_note`

A note from the harness about something that happened: a file changed on disk, a read was cut short, a hook added context, the person changed a setting, the editor's selection at prompt time. It holds its content as parts, the event it belongs to, a `topic`, and whether it started a turn.

It is written into every harness in that harness's own system-note form: a Claude system reminder, a Codex developer message, an Antigravity system message.

### `task_notice`

Background work finished or reported.

| Field | Holds |
| --- | --- |
| `task_id` | the task |
| `started_by` | the tool call that started it, where recorded |
| `task_kind` | shell, agent, mcp, workflow, monitor, script |
| `status` | completed, failed, cancelled, stopped, unfinished_at_restart, event |
| `summary`, content | a short summary and the result |
| `usage`, `output_path`, `workspace` | where stored |
| `started_turn` | whether it arrived while the agent was idle and started a turn |

Claude writes its task notification, and Antigravity its "Task id ... finished" system message. Codex writes a subagent's forwarded final answer; for anything else it writes a `harness_note`.

### `agent_message`

A message from another agent through the harness's own messaging: `sender`, `recipient`, `relation` (a subagent reporting back, a coordinator addressing its subagent, a teammate, another session), the content, and `sent_at`, `priority`, `summary` and `started_turn` where stored. Each writer uses its harness's own form. Text Codex stored encrypted is an opaque payload.

### `scheduled_prompt`

A timer or cron job firing: `schedule_id` (linking to the [`schedule_prompt`](normalized-tools.md#schedule_prompt) call), `kind` (timer, cron), the prompt, `iteration`, `fired_at` and `started_turn`. Claude and Antigravity write their own forms. Codex, which has no scheduling, gets an ordinary prompt.

### `compaction`

A compaction: `trigger` (person, harness, plugin), `instructions`, `summary`, `covers` (the entries it replaces; empty means everything before it) and `kept` (what the harness carried across, as an ordered list of ordinary entries). A kept entry is a copy inside the compaction, not a place in the conversation: its `cursor` can be empty, and a plugin goes on from a turn's own entries.

- **The whole history is kept.** Entries from before a compaction stay in the normalized transcript, as they stay in every harness's own file.
- **A message a compaction kept is in context through `kept`.** Its original, from before the compaction, is out of context like its neighbours, and so is the turn that holds it.
- **A writer reproduces the compaction** in its harness's own form at the same point, after the older entries. The resuming model then sees what the source model saw. Where the harness names the rows a compaction kept, as Claude's boundary does, it names the rows the writer wrote for them.
- **A compaction may have no summary of its own.** A plugin's compaction, such as mv2's tree compaction, installs summaries and compacted turns as ordinary rows. They are the `kept` entries, and the compaction is written as them alone. Original turns keep their IDs across it.
- **A summary that follows what was kept,** as after Claude's "Summarize from here", is the last of the `kept` entries, with no `summary` of its own, so every writer keeps the order. On Antigravity, tool results still go directly after their calls and in the order of the calls, and `lost` says so: anywhere else, its model would see neither the result nor the call.
- **A Codex server-side compaction has no readable summary.** It is restored as stored for the same account. Elsewhere it is a compaction whose summary says the summary is unavailable, with `lost`. The older history is not expanded in its place.

### Goals

Goals have no entry of their own. A typed `/goal` is a `user_command`, and the harness's goal messages are `harness_note` entries with the topic `goal`. The goal tools are in the [catalog](normalized-tools.md#set_goal-get_goal-update_goal).

A goal note's `event` is one of `goal_set`, `goal_continue`, `goal_not_met`, `goal_met`, `goal_paused`, `goal_cleared`, so that a writer can tell how a goal ended without reading another harness's wording.

Nothing is armed or disarmed by a conversion. What happens next is each harness's own behaviour:

- **Antigravity** treats a `/goal` command in its history as active unless a later reply carries its completion marker. So a goal that was still active is written there as the `/goal` command and carries on. A goal that had ended or was paused elsewhere is written as plain prompt text.
- **Codex** keeps goals outside its transcript, so a converted goal does not run.
- **Claude** continues a goal from its own last goal-check record, which only a Claude transcript has.

### Interruptions

An interrupted turn is a fact about the turn (`end_state`, `end_reason`). The harness's marker text is not stored; each writer produces its own. What the assistant wrote before the interruption is kept, and a tool call left with no result is marked `unanswered`.

### Model, effort and usage across harnesses

These are kept when writing back into the harness they came from. They are left out when writing into a different one, and no zero counts are written. Where a target row requires a model, the writer uses the target session's own model.

Each harness then sizes the conversation itself. Claude estimates from the text, Antigravity measures on every request, and Codex starts from zero until its first reply.

## Codex Code Mode

Most current Codex models call tools only by writing JavaScript for an `exec` tool. The transcript stores the script and what it printed. The calls a script makes are not stored as model-facing rows of their own; Codex records each as a display record, which is what its screen is built from.

### Reading

The reader follows Codex's own display rebuild.

- Each script is one [`run_script`](normalized-tools.md#run_script) entry, holding the source and the printed output.
- The actions recorded inside its span, by file order, are attached as ordinary normalized calls: a command as `shell`, an MCP call as `mcp_call`, a file change as `patch_files`, a web search as `web_search` or `web_fetch`.
- A record outside every script stays at its recorded position as a standalone action.
- A `wait` is [`task_control`](normalized-tools.md#task_control), marked as targeting a script.
- A session stored without display records keeps its scripts as scripts only.

### Writing it elsewhere

| A script with | Claude and Antigravity get |
| --- | --- |
| recorded actions | those actions as native calls, each with its full recorded output |
| no recorded action | a foreign `run_script` pair |
| a "still running" result and exactly one command | a backgrounded shell call, which introduces the task ID a later poll uses |
| a "still running" result and anything else | a foreign pair that keeps the "running" line and its ID |

The model on the other harness sees each command's full recorded output, where the Codex model saw only what its script printed.

### Writing into Codex

The writer follows the target model's mode. For a model that calls tools directly it writes direct calls. For a Code Mode model it writes one script per call that Codex exposes inside JavaScript. Tools that Codex keeps outside JavaScript retain their direct or hosted form. Examples include `clock.sleep`, asynchronous questions and hosted web search. In both modes the writer supplies the native display records for the actions.

An interrupted tool call keeps its direct form so Codex can preserve the interruption. A result that requires an encrypted block or a media file ID also stays direct. The JavaScript output helpers cannot emit these blocks. Conversion never runs a stored script.

## Rich media

- **The transcript is self-contained.** A media part holds its bytes, its type, and its original path when known. Claude and Codex store media inline. Antigravity stores a path, so its reader loads the file at conversion time, and its writer returns each item as a file beside the conversation.
- **Each item is held once.**
- **A Codex file ID** stands for media Codex keeps outside the transcript. The part holds the ID and no bytes.
- **A file that is gone** is a part marked missing, with its path.
- **A writer shrinks an image the way its harness does,** to that harness's own size limits, with `lost`. A still picture from an animation is named there too. So is an image that only lost detail to compression, except on Codex.
- **A type the target cannot take** is replaced in place by a short note with its path, with `lost`: audio on Claude, a PDF on Codex, video and office documents on both, and media in an assistant message on both.

## Reading Antigravity

The resumable conversation is `conversations/<uuid>.db`, a SQLite file of protobuf steps, and it is what the reader reads. The JSONL log beside it drops data, so it is used for one thing only: a step Antigravity emptied before mv2 first read it gets its text, its tool calls and its tool output back from its log line, once that line is checked against the database.

- **The reader never writes to Antigravity's folder.** A closed database is opened read-only and immutable. A database in write-ahead mode is read without creating side files or triggering a checkpoint.
- **It fails closed** on a database version or step format it does not know.
- **A step can change in place** from running to done, so the reader does not assume an append-only file.
- A step's index matches the JSONL log's step index until a rewind. After one, the log keeps the discarded steps and repeats their numbers, so the database decides.

## The stored transcript

mv2 keeps a normalized transcript for every agent. A plugin with permission to read transcripts can read it.

- **It grows only from native rows.** Each row a harness writes is normalized once, as soon as the row is complete.
- **A written session is never read back.** When an agent's conversation is written into another harness, the stored transcript already holds those turns as they were first read. mv2 records where the written part of the new native session ends, and normalizes only what that harness writes after it. Once a reply from after the written part stands in a written turn, the turn's model, effort and usage are those Claude's replies give, as the file holds them, and what opened the turn stays as it was stored. The written reply keeps its own on its entry: a converted turn with its reply from the other harness that Claude then goes on in shows Claude's model and the new reply's usage, and the other harness's model and token count only on that reply. An entry the new harness has no form for stays stored, with the row before it.
- **Losses do not add up.** A turn is converted for another harness's model without changing the stored copy.
- **Its turns may come from several harnesses,** each marked with its own.
- **A fork of a session mv2 wrote** reads the written turns with the details that session has, such as their times, model and usage, and not with what the new harness's file says of them. A detail counts while the fork has the written row it came with, also when that row holds several rows of the source. Only a row stored after the written part changes such a turn.
- **A turn's ID belongs to the session it is read in.** In a session mv2 wrote, it is the ID that session's own transcript gives the turn, whether the file is whole, cleaned up or gone. The turn it was written from keeps its own ID in its own session, and an entry's `ref` still names the original row.

### Where it lives

`state/agents/UUID/normalized-2/`, a name reserved for core:

| File | Holds |
| --- | --- |
| a transcript log | the entries in order, one per line, appended as rows are normalized |
| a media folder | each media item as one file, named by a hash of its bytes |
| a position record | how far each native transcript is normalized, the native row each entry came from, and where a part mv2's writer produced ends |

It is as private as the native transcript, and moves and is trashed with the agent.

There is one stored transcript per conversation. A fresh conversation, as after Claude's `/clear`, starts a new one in its own subfolder, and the earlier one stays readable by its generation. A conversation continued in another harness keeps the same stored transcript. So does a copy of the conversation the harness makes under the same row IDs, such as a fork or a branch: the copied rows are matched, not normalized again. Switching the agent to a different existing conversation uses that conversation's own stored transcript.

### An entry and its row

An entry is stored with the row it came from. It lives as long as that row is on the history, and stands where the row stands.

- **Its name** is the row's ID and its place in the row: which block it came from, and which of that block's entries it is. It doesn't depend on how long a file is or on another branch, so it is the same in every session that shares the row.
- **A result names its call's row.** The reader also says whether the result answers the call: a Codex script's `notify()` doesn't, because the script still runs. `unanswered` is worked out on reading, from the results on the history. Claude's and Antigravity's results are read in their call's turn, Codex's in the turn of their own row. A result stored before its call is read right after it. One whose call a rewind left isn't read.
- **A later row can change an entry:** what a call was, what a result holds, or an entry its own row didn't show yet. The change is stored under both rows and counts wherever both are on the history. Where several rows change one entry, the last on the history counts.
- **A row that changes in place,** as Antigravity's background steps do, gives a new version of its entry. The latest counts.
- **A session tells only its own rows** and what they change. A fork takes the entries of the rows it shares as they are stored, whichever session stored them first.
- **A row is shared only when it says the same in both sessions.** A reader offers a row as shared only when nothing it says depends on a row the other session lacks: a later row that decides how it reads, the other blocks of its reply, or the rows a compaction kept. Otherwise the row is the session's own.
- **Which turn a shared row stands in** is each session's own, as is every other turn detail. The reader says the turn for each row it shares; a row whose turn it can't say is stored as the session's own, never in another session's turn.
- **Claude's reader shares nothing.** A Claude fork, made with `/branch` or `--fork-session`, is stored as its own conversation, so its copied part is stored again; its first sync takes no longer than its original's did. Where the fork holds turns mv2 wrote, their entries and details are copied once from the written session, by their rows' IDs.
- **What a compaction kept** is listed in the compaction's entry, and each is read only while its own row is on the history.

This asks one thing of a reader: what a row it shares says or changes may depend only on that row and the rows it hangs on.

The first version of the stored transcript kept a late result with another row. It lived in `normalized/`. mv2 leaves that folder on disk and never changes or deletes it. It reads only the folder's list of conversations, to say when one is stored nowhere else, and the conversion below reads from it. Each conversation is stored again from the harness's files, and a cursor that names a place in the old store, as a stored read's did, gives `rewritten`; one that names a place in the harness's file reads on. A conversation whose harness file is gone can't be stored again from it, so `mv2 update` converts it from the old folder into the new store, as that version stored it, and `mv2 doctor` names `mv2 migrate-transcripts --apply` for any it hasn't converted yet. Until then a read of it is an error that says so, never a wait. Keep the folder until `mv2 doctor` no longer names it: till then it is those conversations' only copy.

### Updates

- When the plugin host is running, its background lane catches the stored transcript up after each turn, with rows stored up to about six seconds after it. Rows stored later while the agent is idle, such as a command's output, are added after the next turn, at the launch's end or on a read. Any read first catches up with rows not yet normalized.
- Without a running plugin host, a running agent's newest turns are stored only on a read or when the launch ends — caught up once by the agent's own runner outside locks in bounded, resumable steps (5 s) covering both its final conversation and any earlier ones that launch switched away from, so callbacks, running memory and shutdown are never held up. Each committed batch is kept on disk so the next attempt or read continues from where it stopped; without a host, a long conversation may be only partly stored until it is read. Because Antigravity deletes rewound steps in place, Antigravity turns rewound away before any sync are then not stored.
- A read that names no end is refused while the agent is in a turn, whatever its page size. A read with an explicit end is served.
- Facts that settle after a row is first seen, such as a reply's usage or a turn's end state, are appended as updates and folded in on reading. An entry keeps its place.
- A Codex script entry is complete when its result row arrives.
- Each Claude row is normalized on a history that has it, also when a rewind had left it before the first sync. What a row changes in an earlier entry or turn names that row. So a read with an old `tip` gets what was true there, with the file or, for a conversation this version stored, without it, apart from what [Limits](#limits) names.

### Rewinds

A rewind is applied only from the harness's own record of it, which names one native row:

| Harness | The record |
| --- | --- |
| Claude | the parent of the next stored row |
| Codex | the new transcript file's reference to the old file and the position of the cut |
| Antigravity | the last step kept, recorded with a new conversation ID |

The entry made from that row is found by its stored native row. Entries after it stay in the log, marked `abandoned`, and a normal read returns the current history. The cut is on entries, so it can fall inside a turn.

The record can name a row that made no entry, or the point before the first row, so the store tracks every native row it has processed. Where a harness's links decide the history row by row, as Claude's do around the rows a compaction kept, its normalizer reports exactly which rows left the history and which returned to it, and the mark follows that report in both directions.

A change the harness did not record, such as rows removed by its clean-up, is never treated as a rewind. The stored entries stay, and reading continues from the last stored row, found by its ID.

Antigravity's clean-up empties old steps in place instead of removing them. What was stored before stays whole. On a first read after it, every turn is there, with what the database still has and the text from Antigravity's log.

## The Plugin API

### Reading

`agent.normalized_transcript(*, after=None, before=None, limit=50, max_bytes=1 << 20, tip=None, generation=None, include_media=True)` sits beside the row and turn readers of the [transcript protocols](transcript-protocols.md), with the same range arguments and the same permission (`transcripts.read`, observe).

- It returns an `api.NormalizedTranscriptPage` holding `transcript` (an `api.normalized.NormalizedTranscript` with the envelope, turns in range and `lost`), `next`, `previous`, `at_end`, `generation` and `remaining`.
- **A range is made of whole turns,** so a tool call and its result stay together.
- **Media comes as bytes,** under the read's byte limit, with paging.
- A harness with no normalizer raises `api.TranscriptUnavailable`.

### Writing

`harness.from_normalized(transcript, *, model=None, cwd=None, settings=None, home=None, provenance=None, native_id=None)` builds a session of that harness, and `harness.normalization_options()` reports the schema and catalog versions supported per direction.

| Returns | Holds |
| --- | --- |
| `native_id` | the new session's ID |
| `files` | tuple of `api.NormalizedFile(path, content)`, each a POSIX path relative to the harness's home and its bytes: the transcript file for Claude and Codex, the conversation database and its media for Antigravity |
| `lost` | what could not be carried |

- **`model` and `settings` default per target harness:** that harness's own default model, and its own configuration. For Claude, `settings` can hold `version`, the Claude Code version the rows name, and `memory_dir`, the folder of its memory files.
- **Claude's turn numbers follow the named version.** From Claude Code 2.1.285, Claude numbers each turn in a `turnPosition`. Given such a `version`, the writer numbers the turns as Claude does, along the written file: each row that begins a turn, a prompt or notice that joined one, and each compaction's summary. Nothing is copied from the source's numbers. With no `version` named, the writer takes the installed one's (see the [Claude adapter](transcript-protocols.md#the-adapters-part)). If the writer can't determine the target version, or is writing for a version older than 2.1.285, it leaves out the positions. In an unnumbered file, mv2 groups prompts by their links. Claude resumes that file without numbering its turns.
- **A turn another harness left without a reply is answered as Claude answers one.** When another turn follows, the writer gives it Claude's own "No response requested.", so the model is sent one more assistant message than the source sent. Without it, Claude would send the two prompts as one request.
- **The call builds and returns.** It writes nothing to disk and needs only permission to read transcripts.
- **It always makes a new session.** It never overwrites or edits one. The session gets a new ID unless the caller names one with `native_id=`.

### One-shot runs

[`run_once`](transcript-protocols.md#the-one-shot-run) accepts `api.normalized.Turn` values in `messages` as its history, beside native `api.Row` and plain `api.Message` items. The harness's writer converts them. `run_options` reports `normalized_schemas` (the schema versions accepted) and `normalized_media`, and the reply's `lost` includes what the conversion could not carry.

### The adapter's part

A harness adapter optionally implements `NormalizerProvider` in `harnesses/types.py` (`normalization_options`, `to_normalized`, `from_normalized`, all observe in `EFFECTS`). Core provides the schema (`multiverse.normalized_transcript`), the catalog, the shared image helper, the orchestration and the API.

## Version checks

A version check of a harness covers, for this design:

1. **The tool list.** Compare every model-facing tool with the last checked version. A new tool is mapped to the [catalog](normalized-tools.md) or given an entry.
2. **Foreign pairs.** For each tool that is a foreign pair on that harness, look for a new native equivalent.
3. **Fixed wordings.** Every sentence a reader recognises: cancel, reject, block and timeout texts, result templates, omission notes.
   Still to record, kept raw until then: Claude's answer when a subagent's plan is approved, which tells it to put the plan in its report (`reportsToCaller`, new in 2.1.358: "User has approved the plan. Your caller has not seen it: ..."). It needs a subagent that has `ExitPlanMode`.
   Also still to record: Claude's notes from the desktop app on resume, which 2.1.358 marks `desktopMessageCard` and sends as one line, not as the person's message. They need a session of the desktop app.
4. **What chooses the tools.** Flags, models and settings that change which tools a session has. For Codex: its multi-agent versions, its feature flags, which models use Code Mode, and the display-rebuild code the reader follows.
5. **Media.** Image size limits and accepted types. For Codex, check whether `rollout_image_blobs` is on by default and which fields can refer to external images, including replay originals and display items.
6. **Stored forms** this page relies on: delivery marks, goal records, compaction rows, schedule records. For Antigravity: that it makes no conversation database before the first prompt (checked on 1.5.30 and 1.6.6). A database with no steps is read as an empty conversation, and a missing one as not written yet.
7. **Rules known only from live runs**, which no program text would show changing. Run them again. For Claude: a worktree that `ExitWorktree` removed has deleted its branch when the record has `removed: true`, a `worktreeBranch` and no `removalNote`, and the text doesn't say the branch was kept (observed on 2.1.358).
8. **Mixed MCP results.** For Codex, check whether `mcp_direct_call_mixed_output` is on by default and whether the rollout identifies the structured result separately from the content blocks.

## Limits

- After a harness clean-up, a plugin that follows a stored conversation can keep the old end of a turn that a rewind cut, without being told.
- mv2 refuses a paginated Codex fork that refers to its parent's history, even after a rewind. It returns no history and doesn't open the parent's files.
- An image that Codex stored outside its rollout file, which it does only with an option that is off by default, is read as missing.
- Codex gives the model no error flag for an MCP tool that reported an error.
- With a Codex option that is off by default, a tool's structured result shaped like a content item is read as that item.
- A Codex server-side compaction summary, and Codex's encrypted prompts, agent messages and MCP results, can be read only by Codex on the same account.
- A converted goal does not run on Codex, nor on Claude when it came from another harness.
- Codex underestimates the size of a converted history until its first reply.
- A Code Mode script with no recorded action, and most scripts still running at their result, are foreign pairs outside Codex.
- A command Claude ran inside a worktree is written elsewhere with no folder shown.
- Antigravity stores a failed MCP call and a server's error the same way, so the two are told apart only by known texts.
- An Antigravity step emptied before mv2 first read it gets its text, its tool calls and its tool output back from the log, but has no thinking, media or native step data, and a background step's final state is unknown. Tool calls come back only when the log and the database agree on their count, order and tool names; otherwise the results stay without their calls. If the log lacks an emptied step, it can't start a turn and counts as part of the turn before it.
- While Antigravity's database is there, an emptied task notice that its log still holds can start no turn in a stored read. The notice and the steps after it are then read in the turn before, where a direct read, and a stored read once the database is gone, start a turn. If an emptied task notice splits a turn, a stored read can mark the earlier turn finished using a reply after the notice. A direct read leaves the earlier turn's end state unset when its last step shows a background command still running.
- Antigravity cannot keep the boundaries between an MCP result's text items, nor its resource links or audio.
- In an Antigravity fork made while a background task ran, a stored read can show that step's state and result as the other session stored it, such as the task's final result where the fork's own file still has it as running.
- In an Antigravity fork read from mv2's store, a direct MCP call whose server name contains `_`, and which only a later call in the original names, can show another server and tool name.
- A memory call that passes through Claude comes back as a regular file call.
- What a harness's file no longer had when mv2 stored the conversation again, such as rows a clean-up removed, is only in the first version's `normalized/` folder, which mv2 doesn't read.
- A conversation converted from the version before's store, because its harness file was gone, reads as that version stored it: its turns, including the groupings this version changed (prompts answered together, scheduled firings), and what that version got wrong. If its whole harness file comes back, mv2 stores the conversation again from it and retires the converted copy, and a cursor on that copy gives `rewritten`. A file that no longer holds everything the copy holds, such as a cleaned-up or different one, leaves the converted copy in place, so nothing is lost.
- Where a local command's caveat row, the row Claude writes just before the command itself, is the last row read, the direct read lists the command's turn with the caveat as its one entry, session context. A stored read at such a row, at an earlier point or at the end of the file, lists that turn with no entries while the file is there, and doesn't list it once the file is gone.
- In a Claude fork, which wake-up fired or which one a new one replaces, and what a call about an earlier background task was, can read otherwise than in the original. The fork lacks the rows that say Claude was restarted, which have no ID, and, if it begins at a compaction, the rows before it.
- A Claude conversation stored by an earlier version keeps a `/loop` wake-up whose fire row Claude stored while another turn was still replying as that version read it: a cron job's firing at its prompt's time, or, where the wake-up took the `/loop` command's form, no firing at all. Nothing stores such a conversation again yet.
- When a Claude sync ends at a row Claude wrote before its parent, such as an attachment, a turn end or a `/loop` fire row, the stored read can give an existing opening turn that row's timestamp or a later turn's end, leaving that later turn unfinished. These differences can appear with the file, along with a different turn entry count or different `native` data for an attachment entry. Once the file is gone, an attachment's entry can move into the opening turn and a command turn that held only that entry can be left out. If the selected history has no opening turn of its own, the read without the file can show an extra `preamble`, empty or holding an attachment entry.
- If Claude resumes and a sync ends where a chain of attachments written before their parents joins the earlier history, a stored read without the file can leave out a declared opening turn until a sync reads past the join.
- A plugin that follows a Claude conversation isn't told that a turn went away when a person rewound to the first message an "up to here" summary kept and then chose "Summarize from here" at exactly that point.
- A reader that reports copied rows and a cut in one first read can lose the rows a fork shares with its original. No reader of today does.
- A Claude fork made after one of Claude's own compactions that kept messages, with `/branch` or `--fork-session`, is read wrong. Claude writes the rows since that compaction again in history order, under the same IDs, and links two of them to other rows, so a normalized read of the fork shows the compaction keeping nothing, and after "Summarize from here" its summary as a second compaction. At or after the summary row in a "Summarize from here" fork, the stored read with the file marks the kept messages Claude sends to the model, their compaction and their opening turn as in context, and both the direct read and the stored read without the file mark them out of context. Storing the fork changes nothing in the original's read. The ordinary transcript read of such a fork is right. mv2 doesn't fork a Claude conversation itself: it takes a person typing `/branch`.
- A Claude fork that shared stored rows with its original before this version keeps sharing them after the upgrade, including when the fork takes new turns. Its stored read can show the original's native row details and list messages the original's compaction kept.
- For a Claude conversation stored before this version (whose rows carry no linking fields), with its file gone, a stored read at an earlier point can differ from the read with the file: it can miss the messages of a branch that a rewind left, leave out a later compaction that kept that point's message, or show the rest of the turn the point is in. Nothing stores such a conversation again yet.
- Read at an earlier point inside the rows a plugin's compaction installed, an installed entry can already show what a later installed row added, such as a command's output or a call's result. At a row that a compaction kept and the current history has since left, as a later "Summarize from here" can, the compaction lists only the kept rows still on the current history, with the file too, where the direct read lists every one up to that row. And at a local command's caveat row that a compaction kept, before its command row, the command already shows, where the direct read has the caveat alone as session context. And read without the file at an earlier point past a row whose parent is missing from the file, the rows after the gap stand in the turn they were stored in, where the direct read has them in the opening turn.
- Read at the boundary row of one of Claude's compactions, or at a row between the boundary and its summary, a stored read shows the compaction as it is once the summary is there. Claude writes these rows together, so a conversation doesn't stop there.
- After a rewind that puts the next prompt on the boundary row of one of Claude's compactions, or on a row before its summary, the stored compaction can differ from Claude's file. Only `claude --resume-session-at` can do that: Claude's rewind list offers only prompts.
- With a Claude session's file gone, a compaction made by "Summarize from here" can stand in another turn than with the file: an earlier one, or, after a later rewind or compaction moved it into an earlier turn, the turn it was made in, which is then listed holding only it. And read without the file at a row that a compaction kept and a later "Summarize from here" left, that compaction stands in its turn on the current history, where the direct read has it in the turn of the row read.
- A command the model never saw, such as `/rename`, in a Claude conversation from before 2.1.285 is written back as a note shown on screen, so in the written session its turn isn't listed. The model is told nothing new.
- In a Claude session mv2 wrote, the note that carries its scheduled jobs past one of Claude's own compactions reads back as one more piece of the session context that compaction kept.
- A Claude conversation mv2 writes can order a reply's parallel tool calls and their results otherwise than its source did, so a read of that file can list them in another order. The model is sent the same, and mv2's own read of the conversation keeps the source's order.
- In a Claude conversation from 2.1.317 or earlier that mv2 wrote or that Claude forked, a `!` command typed after a `/compact` that a plugin answered, with a note such as a plugin's reload notice between them, is read in that compaction's turn, not as a turn of its own. The model is sent the same.
- In a Claude conversation forked with `--fork-session`, Claude gives every copied row one `promptId`. In the copied part, a `!` command, a typed `/compact`, a local command run right after a compaction, and a prompt from an older Claude that stores no `origin` are read in the turn before them, not as turns of their own, and an older typed `/compact`'s output can read as a command of its own. Other prompts and messages keep their turns. mv2 itself never forks with `--fork-session`.
- A typed `/compact`'s instructions show on its compaction only where Claude stored the command before it, as Claude did up to 2.1.318. From 2.1.322 Claude stores the command after the summary, so the compaction shows no instructions, in a conversation and its fork alike; the command's own turn, right after, still has them.
- When a paginated Codex conversation is first stored after a rewind, the turns the rewind removed are not stored.
- A turn that Codex itself wrote, read from mv2's store without its rollout files, is named by Codex's task ID, not by the ID a read with the files gives, so a turn ID saved earlier doesn't find it there. A turn mv2 wrote keeps its ID. An opening turn without entries can be left out.
- With the rollout files gone, a normalized read pinned at a Codex reply's row ref can omit the turn's end time, end state and usage recorded in the ref-less rows after that reply.
- Without its rollout files, a Codex conversation can show set-up in the next prompt's turn instead of the opening block or the turn before it. This happens even in a fresh store when Codex records set-up after starting a task as a user message with no mark of its source. Set-up following that message or other task content stays with it. Where no prompt follows, as in some sub-agent conversations, the read can show one or more prompt turns that never happened. Both cases were seen in rollouts created by Codex 0.139.0 through 0.163.0. A placement already stored stays as it is when the conversation is synced again.
- In a Codex turn that is still running, a read from mv2's store holds back a script call until its result arrives or the turn ends, where the direct read already shows the call, unanswered.
- A direct read of a Codex turn can leave out earlier usage samples (`native.usage_records`) that the stored read includes. The turn's usage and its entries are the same in both.
- When mv2 reads a Codex conversation directly, not from its store, and a page ends between a tool call and its answer, the call reads as unanswered and the answer as a note.
- Thinking written back within Claude is kept whatever the model, as Claude's own sessions keep it across a switch between Haiku, Sonnet, Opus and Fable. Another account, Bedrock and Vertex are untested.
- After Claude cleaned up a session's file, a turn that a rewind had removed can come back on the history before Claude's summary, if nothing was sent after the rewind and "Summarize from here" came next. The clean-up removes the rows that would show the rewind.

## Commands for later

A foreign pair can later become an `mv2` command the agent runs, with no change to the schema.

| Normalized tool | Missing on | Command |
| --- | --- | --- |
| `schedule_prompt`, `cancel_schedule`, `list_schedules` | Codex | `mv2 schedule` |
| `monitor` | Codex, Antigravity | a watch command |
| `notify_user` | Codex, Antigravity | `mv2 notify` |
