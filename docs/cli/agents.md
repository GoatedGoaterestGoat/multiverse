# Agent commands

Start, find, watch, stop, resume, move and remove agents from a shell. Agents run these commands to manage their helpers. You can run them in scripts too. The [dashboard](../use/dashboard.md) has a key for each of the same actions.

## Start an agent

```sh
mv2 spawn --name reviewer --harness claude --task 'Review the current diff.'
mv2 spawn --name tester --harness claude --model sonnet --task-file brief.md --wait
```

| Option | Meaning |
| --- | --- |
| `--name` | Must be unique in the universe, counting stopped and failed agents, and cannot look like a UUID |
| `--harness` | A harness configured in this universe. The default is `codex` |
| `--task` / `--prompt`, `--task-file` | The first prompt. Leave it out to start the agent idle |
| `--model` | Model ID or alias; passed to the harness unless a subset or effort requires validation |
| `--effort` | Set effort for this agent only; supported by Claude and Codex, with a refusal for unsupported harnesses or levels. Give `--model` too when the launch has no recorded or configured model. `default` leaves effort unset when the subset permits it |
| `--wait`, `--wait-timeout SECONDS` | Return only once the agent can receive messages or has failed. The timeout defaults to 60 s |
| `--accept-weaker-limits` | Accept weaker limits from a required plugin for this spawn or resume |

If your settings weaken a required plugin's limits, `spawn` and `resume`
show what changed and ask whether to continue once. Press Ctrl-C or
Ctrl-D at the question to cancel the launch. Without a terminal, or with
`--json`, mv2 refuses and names `--accept-weaker-limits`.
A spawn stopped by the confirmation leaves the name free and saves no task.
Repeat the command with its task to try again.
An agent, plugin, or message that starts a session shows a warning and
continues. The flag has no effect on those launches. `mv2 inspect`
shows the warning from the last launch.

A harness can [narrow its model and effort choices](../use/harnesses.md#narrow-the-available-choices). Those choices apply to both spawn and resume. Without a subset or a recorded or requested effort, spawn, resume and wake pass the model spelling unchanged to the harness, including choices saved by older mv2 versions. The harness decides whether it can use that model. A subset or effort choice still requires model validation.

Without `--wait`, `spawn` returns as soon as the launch is registered. For a harness that can read its own launch screen (Claude Code), it first waits up to 10 seconds, until the screen shows the harness started or a prompt you must answer before the session starts, such as Claude's folder-trust question. A normal start takes a few seconds. Use `--wait` in scripts that send a message right after starting an agent. A timeout leaves the launch running, so check it with `mv2 inspect` before you retry.

A launch that stops at such a prompt is neither ready nor failed. `spawn`, `resume` and `--wait` say it's waiting there and name the prompt, `mv2 list` and `mv2 inspect` show it under the agent, and its status is `waiting`:

```text
Started tester (Claude, bridge). It's waiting at Claude's prompt "Accessing workspace" (/home/me/project): answer it in its pane with mv2 attach tester.
```

mv2 never answers these prompts for you: each asks whether to trust a folder or a mode. Once you answer, the session starts and the agent's status comes from its plugin again.

When a harness requires verified workspace trust before running an initial prompt, mv2 refuses a task-bearing start until it can verify approval. Open the named CLI in that folder without a task and approve trust before retrying.

If a spawn refusal names a private saved task file, pass it with `--task-file` after fixing the problem. You can remove that copy once the task starts or you discard it.

The operating system limits launch arguments and environment variables. If mv2 reports a size limit, put long task text in a file the agent can read and give it a short task pointing to the file. A harness can still put the contents of `--task-file` on its command line.

If a message tried to wake the agent, use `mv2 deliver NAME --retry` after approval.

To start an agent in a subverse, select the subverse with `-u`:

```sh
mv2 -u .multiverse/subverses/review spawn --name reviewer --task '...'
```

## Find and refer to agents

```sh
mv2 list                        # this universe
mv2 list --recursive            # and every subverse
mv2 list --wide                 # full summaries and errors
mv2 list --columns name,phase   # only these columns, in this order
mv2 list --columns name         # one name per line, for scripts
mv2 list --retired              # retired agents too
```

Each line shows the agent's name, status, reported phase and summary. A `working` or `blocked` phase also says how long ago the agent last reported, such as `working (10m)`. A blocked agent's summary starts with what it's waiting for, if it said, such as `Waiting for user: decide the model list`; `--json` gives them as `reported_at` and `blocked_on`. The status is what a live agent is doing, or why it isn't live, such as `dormant`. Lines that start with `!` under an agent say what is wrong with it. When a live agent has paused messages that mv2 knows are still queued, `mv2 list` and `mv2 inspect` show their count and the cause when recorded. `mv2 inspect --json` includes these details as `paused_queue`. Agents waiting for you come first. Retired agents are left out unless you add `--retired`. While they're left out, the table ends with a line such as `2 retired agents not shown (--retired shows them)`; `--json` and a single `--columns` leave them out the same way, with no such line. A retired agent's phase reads `retired`, and an agent blocked on one reads `Waiting for NAME (retired)`.

`--columns` chooses the columns and their order from `name`, `status`, `phase`, `summary`, `harness`, `model`, `universe` and `id`. `model` shows the agent's model by its display name with its effort, such as `Opus 5.5 (xhigh)`: for a running agent, what its session last reported, otherwise its launch choice or its harness's default ([the dashboard's Model column](../reference/dashboard.md) explains which). It reads running agents' usage, so it takes longer than the other columns. With one column, `mv2 list` prints one value per line and nothing else, so `for name in $(mv2 list --columns name)` sees only agents. An empty list, an empty entry or a column named twice is refused rather than guessed at.

`--json` gives every field of each agent. With `--columns`, it gives only the fields named, in that order, such as `mv2 list --json --columns id,name,live,status`. Their values are the same as in the full `--json` output, and a field an agent doesn't have is left out of its entry. Reading each agent's token usage is the slow part of a listing, so mv2 reads it only for plain `--json`, or when `--columns` names `usage`, `tokens`, `usage_detail` or `observed_model_name`. The text listing reads it only for `--columns model`, and only for running agents.

The `active_now` field is true while a live agent is working. `status_changed_at` gives the UTC time of the last change to a known harness-reported status. An idle, waiting or dormant agent keeps that time until the harness reports another change. The value is `null` while the current launch has no readable timestamp. A report, usage update or internal status reset leaves the time alone, including when the harness repeats its previous status afterward.

Wherever a command takes an agent, you can give its name, its full ID or an unambiguous ID prefix. An exact full ID wins over an older agent's colliding name; use that older agent's own full ID to address it. An exact name wins over another agent's ID prefix. Leftover folders and unreadable identity records require an exact recovery address. Distinct damaged IDs do not make a healthy agent's prefix ambiguous, but a collision in the full address does: if a recovered agent's stored ID also names a leftover folder, shortening that ID cannot select either one. Duplicate names and ambiguous IDs or prefixes are refused with the matching folders listed. Names may contain underscores; only the hexadecimal UUID forms, with or without hyphens, are reserved as IDs.

If no local agent matches, the error also looks in related universes: parents, siblings and subverses in the same tree. It lists the matches with their paths and the `-u` option to reach them. Put that option before the command, as in `mv2 -u .multiverse/subverses/qa inspect worker`. The command never chooses another universe for you. This quick, read-only search skips damaged records and linked directories; if its search limit is reached, any matches shown may be incomplete. With no match before that limit, the error suggests `mv2 -u TOP list --recursive`, naming the top related universe so parents and siblings are included, and `-u PATH` to select a match explicitly. If the top cannot be verified within the budget, it asks you to run that listing from the related tree’s top universe instead of guessing its path. Missing-file presence probes share one retry budget across the search; a record first seen missing after that budget is exhausted remains unverified. A completed search with no match keeps the usual error.

## Watch an agent

```sh
mv2 inspect worker            # key facts and the last 30 terminal lines
mv2 inspect worker --lines 100
mv2 attach worker             # open its terminal
```

`inspect` uses the agent's existing record folder, even if recovery left its folder name different from the stored ID. You can still select it by its name, stored ID or folder name.

Press `Ctrl-b d` to detach from an attached terminal; the agent keeps running. [Concepts](../concepts.md#agent-state) explains the live, status and phase fields.

`mv2 capabilities --agent worker` lists what that agent can do now, one line each, such as `steer: supported` or `ask: unavailable: REASON`. `--harness NAME` answers for a harness's launches instead; with `--probe` it also checks that the executable exists and, for Claude, its version. `--json` prints every record.

## Stop and resume

```sh
mv2 kill worker
mv2 resume worker
mv2 resume worker --model opus --wait
mv2 resume worker --model sonnet --effort high
mv2 resume worker --effort default
```

`kill` (alias `stop`) cancels the agent's current work, ends its process and closes its pane, then prints `Stopped NAME.` If mv2 couldn't confirm the work was cancelled, the line says so and why; `--json` prints the record. Its record, inbox and native conversation are kept, so `resume` continues the same conversation. You can resume an agent that is `stopped` or `dormant`. If a caller storage override is ignored to preserve the saved conversation, the resume summary explains it on a separate line (also with `--wait`); `--json` includes it in `notices`. A message that wakes the agent returns the same notice.

If a process ownership check times out twice, mv2 keeps the pane and tells
you to run `mv2 stop NAME` again. A running native process can still receive
messages after the failed stop. If the stop reached the runner before it
could start a native process, startup stays blocked.

When mv2 can prove that native startup has yet to begin, `kill` stops the runner and prevents it from starting the native process. A runner that has yet to start a child gets one second to exit before mv2 forces it to stop. A registered native process keeps its ten-second grace. If a process may have started but has yet to register, `kill` waits up to 2 seconds. If registration times out, retry after startup. The refused stop leaves the agent and its queued messages alone. This also applies to `--attachment-only`.

`kill --attachment-only` closes mv2's terminal and connection without requesting native cancellation. Work owned by a separate native service, such as a Codex bridge conversation, keeps running. Work owned by the terminal process ends when that process closes; the flag does not preserve it. You can also close a refused Codex terminal this way before a new `mv2 resume`, leaving the other client's conversation alone.

If you stop an agent while a steer or follow-up is still waiting in mv2 for the launch to be ready, mv2 records it as a delivery failure. The stop output counts unread inbox copies left by that stop. It shows `mv2 deliver NAME --retry` when you can retry a message. That command submits a retryable message as a prompt only while its inbox copy is unread. Messages that were upgraded from inbox-only return to the inbox.

`--model` and `--effort` are saved with the agent and reused on later resumes. These launch options change only that agent; they do not save defaults for the person's other sessions. `--effort default` clears the saved effort when permitted. Without a model subset, changing `--model` without `--effort` keeps a compatible saved effort; otherwise mv2 drops it and reports that choice. With a [model subset](../use/harnesses.md#narrow-the-available-choices), an excluded recorded choice refuses resume until you explicitly replace it with an allowed one. An explicitly requested unsupported effort is refused before launch. A refusal for a saved effort identifies its origin in the agent's record. If the agent has no recorded model and its harness has no configured model, give `--model` with an effort level: mv2 cannot reliably infer the native effective default from the person's settings, account and saved conversation.

If an old conversation is missing, `mv2 resume NAME --start-fresh` keeps the
agent's folder, name and inbox and starts a new conversation in the calling
shell's storage, except that Pi's current harness setting for `PI_CODING_AGENT_DIR` takes precedence over the shell. It requires a stopped agent and proof that the old conversation
is absent from every candidate storage home (or the harness's session file).
Present, duplicate, unreadable or unknown evidence refuses without changing the
records. The result announces the fresh start. The old ID stays retired in the
session journal; it is not reused for the new conversation, and old messages are
not moved into it. This flag does not reset a readable conversation.
If a replacement Codex conversation stops before any native ID was bound,
the matching fresh-start journal proves there is no bound conversation to
protect, so another `--start-fresh` is allowed. A missing ID alone is not proof.
A plain Codex agent that has never bound a session must first bind its
conversation with `mv2 session-bind --agent NAME --session-id SESSION_ID`, or
be removed with `mv2 remove NAME`; `--start-fresh` cannot discover an unknown
conversation by guessing an ID.

Before stop completes or a replacement terminal starts, mv2 waits for its old connections to close. If process identity cannot be verified, the error names the PID, command, readable UTC start time when available, and record path, and says whether the recorded process is still running or its identity is uncertain. Inspect those before retrying; do not kill a process just because it reused an old PID. Unclaimed reconnect workers expire after 60 seconds.

While waiting for native exit, `kill` retries a temporarily unavailable observation within its existing shutdown wait. If the final observation is still unknown, it keeps the terminal and asks you to run `kill` again. This advice also applies when exit could not be observed before any terminal signal was sent. It never escalates to `SIGKILL` on unknown evidence, and each observation must still name the same launch.

Linux launches record the process's start ticks and boot ID, so a wall-clock adjustment cannot change its identity. Older records can also prove PID reuse from their stopped or dormant time, or prove that the launch predates this boot. If inspection is unavailable, restore it first. If you independently verify that the old process has exited but its stale evidence still blocks recovery, back up the named record and remove its obsolete PID and start-token fields (or its obsolete cleanup or role record), then retry. Never discard evidence for a live or unverified process.

A `steer` or `follow-up` message to a stopped agent also resumes it (with a harness that supports waking: Claude Code, Codex and Pi; a custom command harness doesn't), with the message as its first prompt. An `inbox-only` send can also wake an agent if it [upgrades to a follow-up because the recipient is blocked on the sender](messaging.md).

If a failed launch is still finishing, `resume` and a failed `send` ask you to retry shortly. Use `mv2 kill NAME` if it does not finish. When an outside terminal close ends a waking launch before its native process starts, an explicit resume reports that it left the wake message unread if mv2 can prove it was never submitted.

For a plain Codex version whose startup screen mv2 recognizes, `--wait` also waits for that screen to settle. A native refusal fails with Codex's reason; a started session proceeds. If the bounded startup window or your explicit `--wait-timeout` ends without either, a healthy process that passed its startup check proceeds with a notice that screen startup could not be confirmed. A process that has not passed that check still times out. Other versions keep process readiness. Screen observations never bind a conversation or grant permissions.


## Rename or retire an agent

Run `mv2 rename OLD NEW` to change the agent's name. Its ID, messages and conversation stay with it. mv2 updates the title in its terminal and reports whether the harness's session name changes now or at a later launch. For a custom harness without session naming, mv2 explains that the harness has no session name to update.

Run `mv2 retire NAME` to retire an agent, or give `--successor AGENT` to name an active agent in the same universe. Run `mv2 unretire NAME` to restore normal messaging. Retired agents can message their successor, and the successor can message them. You can still attach to or resume a retired agent, and send messages to it.

Use `mv2 spawn --name NAME --successor` from the predecessor's session to hand off work. The predecessor retires once the successor is verified ready. A failed start leaves it as it was.

### Use the hand-off skill

Ask the predecessor to load `"$MV2_CLI" command skills/handoff` and tell it which harness and model the successor should use. The agent writes `handoff.md` in its state folder and passes it to `spawn --successor --task-file`. The successor receives the handoff as its first prompt.

The base and Silicon23 templates include this skill. In an existing universe installed from either template, run `mv2 refresh` to preview the addition, then `mv2 refresh --apply` to install it.

## Save a model without resuming

```sh
mv2 set-model worker --model sonnet --effort high
mv2 set-model worker --model opus
mv2 set-model worker --effort default
mv2 set-model worker --model default --effort default
```

`set-model` saves the model and effort for the agent's next resume. It works for running and stopped agents. A running session keeps its current choice until you stop and resume it. The command never restarts it or changes the person's harness defaults.

Omitted fields keep their saved values. `--model default` clears the saved model and uses the harness's configured default on resume. `--effort default` clears the saved effort. Changing only the model keeps a compatible saved effort, or drops it with a note when the harness permits an unset effort. A subset that requires a specific effort still requires an allowed choice. The same model-subset rules and access as `resume` apply. An unconfirmed native model or effort command must settle before another choice is saved. Damaged or incomplete agent records must be repaired first.

`mv2 inspect worker` and `mv2 list --json` show the saved `model` and `effort`. The dashboard's Model column continues to show the running session's latest observation. Before an observation arrives, it keeps the model and effort shown before the saved edit, for that launch only. `--json` on `set-model` returns the saved fields and its `notices`.

## Move and remove

```sh
mv2 move worker review                     # into the subverse "review"
mv2 move worker review/verification        # into a nested subverse
mv2 move --subverse review ../other/.multiverse
mv2 remove worker                          # into this universe's trash/
mv2 remove --subverse review
mv2 trash                                  # list what's in the trash
mv2 trash --empty                          # delete it permanently
```

Stop agents before you move or remove them. A subverse can move only when all its agents are stopped. A moved agent keeps its inbox and conversation. `remove` also deletes the private Claude settings file its latest launch left after a crash, when that launch ran on this computer and nothing holds the file. It names any file it leaves, an older launch's included, with `Left PATH`. `move` prints `Moved NAME to UNIVERSE (PATH).` or `Moved subverse NAME to PATH.`, with the commands that trust its plugins again for those you trusted that are still there, and `remove` prints `Moved NAME to the trash.`, and `trash` lists one entry per line, such as `agent worker, removed 2026-10-18 00:30 UTC`. All three take `--json` for the records.

Move and remove use the same ownership checks when `runtime.json` is missing or
its launch identity is damaged. A tagged terminal, a live or unverified recorded
process, or incomplete terminal discovery refuses the operation and names the
file to repair. Restore the record or use `mv2 kill NAME` to close its verified
terminal first. A subverse operation checks every contained agent. Proven absence
allows the move or removal without rewriting the damaged runtime record.

A removed agent or subverse goes to `trash/` with a record of where it came from. Moving it back restores it. Top-level universes can't be moved or removed this way.

## What an agent gets

At launch, each agent gets:

- **Bootstrap:** a short note in its system prompt on how to use mv2, taken from the universe's `bootstrap.md`.
- **Its first prompt:** the task, if one was given.
- **Environment variables:** `MV2_CLI` (the mv2 command to run), `MV2_UNIVERSE`, `MV2_AGENT_ID` and a few more; see [environment](../reference/environment.md).

Agents run mv2 through their shell as `"$MV2_CLI"`. Inside an agent, commands default to the agent's own universe and identity. An agent can therefore run `send`, `inbox`, `report`, `list` and `spawn` without extra options.

## Damaged records

An old agent folder containing only plugin leftovers, with no `properties.json`,
`runtime.json` or `sessions.jsonl`, cannot reserve a name or native
conversation. It does not block spawns, session claims or resumes elsewhere.
This includes abandoned launch folders containing only bootstrap or task files,
with no request, ready marker, registration, cleanup or connection records.
A regular file named `launches` cannot hold launch records either; it stays with
the leftovers instead of blocking unrelated names or conversations.
List, inspect and doctor identify it as a leftover folder and offer `mv2 remove UUID` to move it to trash. Removal
checks that no terminal is tagged for that agent on the current servers before
moving the folder and its plugin leftovers to trash; unreadable servers or new
core records refuse the move. A refusal names any tagged pane that must be verified and closed first.
Any surviving core record or native startup evidence, or an error inspecting it,
keeps the usual recovery checks. A missing properties file does not block an
unrelated session claim when the surviving readable records cannot hold its ID.

While a launch is being prepared, both the text listing and `mv2 list --json`
show its live state as `starting`, including the short interval while its
terminal is being tagged and published. An unreadable terminal server is still
reported as unknown.

If an agent's `properties.json` or `runtime.json` is unusable, list and inspect
show that agent with its file and reason. This includes a missing or empty ID
in a readable `properties.json`. Other agents remain readable. Doctor
reports the damage as a problem and exits nonzero. Use the damaged row's UUID
when its name cannot be recovered. A folder with surviving core records still reserves its
UUID when properties.json is missing. Commands that would act on damaged
identity refuse until it is repaired; listing does not rewrite or reset it.
A missing properties file reserves only names still mentioned by surviving
records. A runtime-only folder does not block unrelated spawns. You can remove
such a folder by its full UUID: mv2 checks tagged terminals, saved process
identities and launch cleanup records first, then preserves its files in trash.

A missing runtime.json, or damaged launch authority inside it (such as an invalid
launch UUID or terminal socket, pane or session identity), is reported even though
the agent's name and harness remain readable. Before resume or wake, mv2 checks the launch's recorded and
current tmux servers for its exact universe, agent and launch tags, and checks
recorded process identities. A surviving terminal or process prevents a second
launch. An unreachable server names the discovery problem instead of guessing
that the agent stopped. If neither a terminal nor a process remains, resume
starts a new launch with a note naming the missing or damaged runtime record.
Unknown process identity is not proof of exit, and refusal leaves the damaged
record unchanged.

A valid-looking pane or socket can also be wrong. If it has no owned pane while
the recorded runner or child is still alive with a matching process start time,
list and doctor name `runtime.json` as inconsistent, and resume refuses. Kill
can find and close the uniquely tagged terminal for that exact saved launch;
it never adopts a different generation. A missing process-start token, a reused
PID, or failed process inspection does not establish that identity.

If damaged process fields prevent recovery, restore `runtime.json` from a
verified backup. Alternatively, after independently verifying that this agent's
terminal, runner and child are all gone, remove the damaged `runtime.json` and
resume. Deleting a record does not stop a process.

Kill can close a uniquely tagged terminal even when runtime.json is missing,
contains unreadable JSON, or has damaged launch authority. Move and remove also
check tags and retained process records before treating readable malformed bytes
as lost authority; they preserve those bytes in the moved record. A file that
cannot be read because of permissions must be made readable first. Recovery
rechecks the record before acting, so a concurrent repair is never overwritten.
If `properties.json` is missing, kill can still close the exact tagged terminal
using the folder's agent and universe IDs. It preserves recorded process evidence
for cleanup and reports native cancellation as unconfirmed; it does not guess a
harness or conversation to cancel.
Discovery skips an earlier launch whose request was never written; a malformed
or unreadable request still refuses recovery with its path and repair advice.
Repair that request or restore it from a verified backup before retrying; editing
runtime.json cannot replace the request's missing terminal-server evidence.
It never guesses a child PID or contacts a shared server from the conversation
UUID alone. Native cancellation uses only a validated generation-private relay
when available; otherwise the result says cancellation is unconfirmed. Other
clients and their server are not closed. A new spawn refused during validation,
before native preparation starts, releases its reserved name so it can be retried.
Once native preparation begins, a failure keeps a named record that doctor
reports and mv2 remove can clear. New agent folders
are published with complete minimal properties and a starting runtime record,
including during concurrent spawns. While the publishing process holds its launch
lock, list shows `starting`; it is not a damaged record. Doctor also accepts the
full starting record while that same launch is still preparing its terminal
under the lock. If registration or the launch request appears after a listing
reads an earlier runtime record, list re-reads the same launch. It can recheck
both publication steps in one listing. Unchanged or still-damaged records
remain errors. Once the lock is released, unexplained unknown state is reported. If preparation is
interrupted before any native startup, doctor reports the failed preparation and
the record can be resumed or removed. Unknown child evidence still requires
repair of the runtime record rather than assuming the process stopped.
Name and conversation claims skip a readable damaged peer only when its bytes
(and, for conversations, its lineage journal) do not mention the requested name
or UUID. A possible collision or unreadable evidence names the peer and refuses
until that evidence is repaired. The check is a conservative substring search,
so a damaged file may reserve a name mentioned elsewhere in that file too.
Unreadable peer evidence can block new names or conversation claims; it does not
prevent inspecting, stopping or messaging a healthy agent. Doctor also names an
agent whose recorded workspace folder has disappeared.
Doctor names each damaged harness definition, including unsupported schema
versions, and continues checking the other definitions and agents. Catalog and
command lookup skip damaged definitions with a named warning on stderr. Restore or remove a missing peer properties file before
claiming a name that mv2 cannot safely rule out.

## When a launch fails

Starting without `--wait` returns after setup; that command's normal exit does not fail the agent. A launch that is still preparing isn't failed for being slow. mv2 waits while preparation makes progress, up to 60 seconds without progress and 180 seconds in total.

The agent's record stays, marked `failed`, with the error. The error includes the last lines of the agent's terminal. `mv2 list`, `mv2 inspect` and `mv2 doctor` all show it. Fix the cause, then run `mv2 resume NAME`.

If the launch never got as far as a native session, `resume` says so. In that case, remove the failed record with `mv2 remove NAME` to free its name, then spawn again. See [troubleshooting](../use/troubleshooting.md).

Resume never replays the original task. In a custom harness recipe, `{task}`
and the contents of `{task_file}` contain only a wake message on resume, or are
empty when there is no wake message. The saved original task remains in the
agent's properties and original launch history.

A preflight failure prints `mv2: NAME did not start: REASON` (or `did not resume`
for resume). A failed native launch with a retained terminal shows LIVE stopped
and its error; a failure before terminal creation has no wrapper and is dormant
with the error. Inspect and doctor retain the reason in either case.
With `--json`, preflight refusals also return a record on stdout with `ok: false`,
the agent's name and the reason, and exit 1. Any saved failed record is retained.
