# Renaming and retiring agents

An agent is kept by its ID; its name is a label the person picks. This page says
how the person changes that label (`mv2 rename`), and how the person retires an
agent whose work is done or has moved to another agent (`mv2 retire`), with an
optional successor and a hand-off skill that spawns one.

## Decisions

The user's spec (2026-12-05/06) and answers (2026-12-06):

- Only the person renames, retires or un-retires an agent, or assigns its
  successor. A plugin granted act may too, as it may spawn and kill. An agent
  that runs `mv2 rename`, `mv2 retire` or `mv2 unretire` is refused, and so is a
  plugin command an agent runs, which counts as that agent. The one exception is
  the hand-off below.
- Other agents can't message a retired agent (steer, follow-up or inbox-only),
  and it can't message them. Its successor is the exception, both ways.
  `mv2 ask` isn't blocked: side questions still go both ways.
- The person can still use a retired agent: attach, type, resume, stop, answer.
- A refused message always says "A is retired." With a successor B, it adds
  "A's work has been handed over to B."
- A retired agent's phase shows `retired`, whatever it reports.
- Retired agents are hidden by default in `mv2 list` and the dashboard. An
  option and a key show them; the dashboard doesn't remember the key's choice.
- `mv2 unretire A` restores normal messaging. A's successor stays on record.
- An agent that spawns its successor through the hand-off skill is retired once
  the successor has started, even if the person hasn't retired it yet.
- A message to an old name is refused: "No agent named OLD here. It was renamed
  to NEW." The old name is not an alias.
- mv2 tells the agent in one line when it is renamed, retired or un-retired.
  An idle agent can take the note immediately. It needs no reply.
- In the dashboard, R turns the Name cell into an edit field, and H shows
  retired agents.

## What's stored

All in the agent's `properties.json`, written under the same locks as every
other change to it:

| Field | Holds |
| --- | --- |
| `name` | The current name, as today |
| `renamed_from` | The names it had before, newest last, each with the time it changed (at most 8). Used only for the hint |
| `retired` | `null`, or `{at}`: when it was retired |
| `successor` | `null`, or `{id, name}`: the successor's ID, and its name when assigned. Kept when the agent is un-retired, so retiring it again keeps it |

A successor is an agent in the same universe, not retired when assigned, and
not the agent itself. Its ID is what counts: its name is read from its current
record, and the stored one is shown only once the successor is gone. Retirement
moves with `mv2 move`; a successor left behind in the old universe reads as
gone.

## Commands

| Command | Does |
| --- | --- |
| `mv2 rename OLD NEW` | Renames the agent. Refuses a taken name, an ID-shaped name and an agent caller. The native result is `renamed`, `queued`, `unconfirmed`, `next_resume` or `unavailable` in `session_name`, with an optional `session_reason`. Renaming to the current name returns `unchanged` without updating the native title or submitting a note |
| `mv2 retire A` | Retires A. A successor already on record stays |
| `mv2 retire A --successor B` | Retires A with B as its successor. On a retired agent, it sets or replaces the successor |
| `mv2 retire A --no-successor` | Retires A, or keeps it retired, with no successor |
| `mv2 unretire A` | A is active again. Its successor stays on record but means nothing until A is retired again |
| `mv2 spawn --name NAME ... --successor` | Run by an agent: spawns NAME in the caller's universe as its successor, then retires the caller with NAME as successor, replacing one already on record. Refused outside an agent, and for another universe |

The hand-off spawn binds the link in the new agent's record when it is
published, before its runner starts. The caller is retired once the new agent's
launch is verified ready, never on the `agent.ready` event, which needs a
subscriber. A crash between the two is finished later, once. If the new agent
never becomes ready, the caller stays as it was and the link is dropped. The
result says both that the successor started and that the caller is retired.

Rename takes the agent's launch lock, the universe's session namespace, the
agents lock and the agent's properties lock, then checks the name and the
folder again, so two renames, or a rename and a spawn, can't take one name.
`mv2 move` reads the name again under the same locks. Everything that shows the
name reads the record when it shows it, except labels a launch already got,
which stay until its next launch. mv2 also changes the visible title of the
agent's own tmux window, only on the exact pane it owns.

## Who can message whom

`mv2 send` checks each recipient, beside the check for queued follow-ups. A
message is refused when:

- the sender is a retired agent, and the recipient isn't its successor; or
- the recipient is retired, the sender is an agent, and the sender isn't its
  successor.

The sender is an agent when the call has an agent's identity: its own
`mv2 send`, or a plugin command it runs in its session. Always allowed: the
person, mv2's own notes, and a plugin outside an agent's session, as itself or
as the user.

The refusal is per recipient; the others in the same send still get it. It
names the retired agent and, if it has one, its successor:

- To a retired recipient: "Not sent to A: A is retired. A's work has been
  handed over to B."
- From a retired sender: "Not sent to C: A is retired. A's work has been handed
  over to B."

Neither `--force` nor `as_user` overrides it for an agent's call. The check runs
before a message is saved, held or handed over, and again before a delivery mv2
deferred: a held message, a wake or a retry between a retired agent and anyone
but its successor isn't delivered later; it stays in the inbox, readable,
saying why. If retirement blocks a wake before its native process starts, the
launch stops and Inspect shows the refusal as a note. What mv2 already handed
to the harness, or an unread inbox-only message, stays where it is: nothing is
recalled. A refused message saves nothing and wakes nobody. When B is retired later, the rule applies to each
side, so only B's own successor reaches B.
Removing a sender leaves its already saved messages eligible for delivery to
active recipients.

## Retired overrides the phase

The listing row, which `mv2 list`, the dashboard, the plugin API and the
harnesses' status lines read, shows phase `retired` for a retired agent, with
no report age. `mv2 report` still saves what the agent reports, and
`agent.reported` still carries it; un-retiring shows it again. The summary stays
the agent's own. Another agent blocked on A has phase `blocked`, and its
summary starts "Waiting for A (retired)", as it says "(gone)" for a removed one.

## Lists

`mv2 list` leaves retired agents out unless `--retired` is given, `--json` and
`--columns` included. The table listing then ends with "N retired agents not
shown (--retired shows them)"; `--json` and a single `--columns`, which print
only their values, don't.
`mv2 inspect A` always shows one. The dashboard hides them each time it opens;
H shows them until it quits, and its header says how many are hidden.
JSON column projections can select `retired`, `successor`, `succeeds` and
`renamed_from`.

## The harness's own session name

mv2 already names the harness's session at spawn and resume from the agent's
name (the `session_name` capability), so a stopped agent takes its new name at
its next resume.

For a running agent, adapters gain one optional operation,
`rename_session(session, name, executor)`, which returns a `NativeResult`, and
a capability, `rename`. Core calls it after the record changes, for the exact
current conversation. Its result never undoes the rename: if it fails or isn't
supported, `mv2 rename` says the session takes the new name at its next resume.
A harness that confirms queueing returns `native_queued`. The session name
changes at the end of the current turn or at the next resume if it stops first.
An `unknown` result is shown as `unconfirmed`. The harness may still apply the
rename, and the saved name is available when the agent resumes.

A live rename that runs a native command reserves its attempt ID with
`Executor.command_proof` before sending. A turn that reports that ID for the
exact session is credited to mv2, as with `mv2 slash`.

The adapter reads the saved name. This list is the source for what each harness
supports:

- **Claude**: the session name is the conversation's title, set by `--name` at
  spawn and resume. A live rename sends the mod a tagged frame over the inbox,
  as `ask` and harness commands do, and the mod runs `/rename NEW`. It can run
  immediately when idle or at the end of a turn. If the mod hasn't reported an
  outcome by the time mv2 returns, the result is `unconfirmed`.
- **Codex**: the bridge already calls `thread/name/set` at spawn, resume and
  wake. A live rename calls it once more, for the exact thread, through the
  recorded service, inside core's launch and navigation fence. A plain or
  unreachable launch takes the name at its next bind. If naming at bind fails,
  the launch output and Inspect show a warning. Resume waits briefly for that
  result and points to Inspect if it is still pending. The saved name still
  applies to mv2. No keys are typed into the pane, no old conversation is opened and no
  service is started just to rename.
- **agy**: its local service's `UpdateConversation` sets the conversation's
  title, live, through the address and token mv2 already saves for the launch.
  agy has no name flag, so spawn, resume and a rename while stopped are synced
  once by an agy hook after the service is known, leaving a later manual
  `/rename` alone. A launch without the bridge can't be renamed.
- **Pi**: `--name` at spawn and resume only.

A running agent's own instructions name it by its old name until its next
resume, which is one reason for the note below.

## The one-line notes

mv2 sends the agent one line as a follow-up from mv2 itself, with no sender
line, the way it sends the focus-end note. An idle agent takes it at once, and
one that is working takes it when its turn ends:

- "You are now named NEW."
- "You are retired." With a successor: "You are retired. Your work has been
  handed over to B."
- "You are no longer retired."

A note waits until the current session can accept a follow-up. If the ready
launch's locks are busy, mv2 tries briefly to acquire them before claiming the
note for delivery. mv2 attempts delivery once. Of several waiting, only the
latest rename note and the latest retirement note are sent. A note already
handed to the harness is never withdrawn, so two renames during one turn give
two lines, in order.

## What follows a rename

| Record | Keyed by | After a rename |
| --- | --- | --- |
| Agent folder, runtime, sessions, launches | ID | Unchanged |
| tmux session (`mv2-ID8-LAUNCH8`) | ID | Unchanged; the window's visible title changes |
| A message's sender line | Sender's ID; the name read at delivery and in `mv2 inbox` | The new name |
| Inbox and held records (`from.name`) | ID, with the name at send time | Shown with the new name; the record keeps the old |
| Blocked-on | ID, the name refreshed on read | The new name |
| Focus | ID | Unchanged |
| Journal events already written | As written | Keep the old name |
| Status lines, typeahead | The record, read again within seconds | The new name |
| Harness session name | Set at spawn, resume and `rename_session` | See above |
| Other agents' notes and memory | Text | The old name; a message to it gets the hint |
| Plugin records | The plugin's choice | Keyed by ID, unchanged; keyed by name, they follow `agent.renamed` |

The hint is given only on a miss: once another agent takes the old name,
messages to it go to that agent.

## Plugin API and journal

API 1.26:

- `agent.retired`: true or false.
- `agent.successor`: the successor's ID on record, or `None`; it counts only
  while the agent is retired.
- `agent.succeeds`: the IDs of the retired agents whose successor this agent is.
- `agent.phase` is `"retired"` for a retired agent; its own report stays in the
  record.
- `universe.agents()` lists retired agents too, so nothing vanishes from a
  plugin that exists today; `universe.agents(retired=False)` leaves them out.
- A plugin's `agent.send` to a retired agent works, unless it runs inside an
  agent's session, where it counts as that agent's message.
- `agent.rename(name)`, `agent.retire(successor=...)` and `agent.unretire()`
  need `agents.control`. `retire` with an agent or ID sets or replaces the
  successor, with `None` clears it, and with nothing keeps the one on record.
  Core's refusals come back as `api.Error` with core's text. Run inside an
  agent's session, they're refused like the agent's own command.
- Events, keyed by the agent's ID: `agent.renamed` (old, new), `agent.retired`
  (successor or none), `agent.successor` (one assigned or changed later), and
  `agent.unretired`.
- Plugin authors key records by ID. A record keyed by a name follows
  `agent.renamed`; core never rewrites a plugin's records.

## Upgrade from main

No migration. A record without the new fields is an active agent that was never
renamed. An older mv2 ignores fields it doesn't know, so it reads a rename at
once and treats a retired agent as active; messages sent through it aren't
refused. A plugin that doesn't know `retired` as a phase shows it as text.

## The hand-off skill

The skill, in the base and Silicon23 templates:

1. Use the harness and model the person chose, or ask the person for the
   missing ones. Pick or confirm the successor's name.
2. Write the handoff doc at `$MV2_AGENT_DIR/handoff.md`: scope and limits,
   finished work and evidence, work in progress and next steps, the workspace
   or worktree, and unresolved messages or decisions. It stays with the retired
   agent's record and survives a rename. Start it with the predecessor's name
   and ID, and ask the successor to check the workspace before continuing.
   Keep it to at most 16 KiB, point to workspace files for detail and leave out
   credentials.
3. Spawn the successor with `mv2 spawn --name NAME --harness H --model M
   --successor --task-file "$MV2_AGENT_DIR/handoff.md"`. Finish the doc before
   spawning because mv2 reads it once at spawn. Tell the person the successor's
   name and the doc's path. On a refusal or timeout, keep the doc and look
   before retrying.
4. The handoff is the successor's first prompt. The successor checks the
   workspace and follows the unresolved messages in the handoff. The
   predecessor summarizes its inbox because only it can read it as an agent.

## Not in this PR

- A dashboard key to retire or un-retire.
- A successor in another universe; it would widen the locking.
