# Dashboard reference

Every dashboard key, column and view setting is listed here. For a quick start, see the [dashboard](../use/dashboard.md) page.

```sh
mv2              # the current universe, created if there is none
mv2 tui          # the current universe
mv2 -u .multiverse/subverses/review tui
```

![The dashboard: a universe with subverse folders and their agents](../media/dashboard-tour.png)

## Layout

- **The list** is one tree. The universe and each subverse are folders, with their agents underneath. Folders fold and unfold. Marks follow an agent's name: `●` waiting for you or blocked on you, `⚠` a damaged record, `◉` focused, and its unread count where the view shows it. The Universe / agent and Model columns are as wide as their widest entry, up to a limit, so short names leave no gap; a name too long for its column is shortened, never its marks.
- **The header** counts the agents, such as `3 live · 1 waiting · 2 blocked (1 on user) · 5 agents`. Each count shows only when there are some: live agents, agents waiting for you (an orange `●` marks them), focused agents (a `◉` marks them), blocked agents, with how many are blocked on you, and the total, so a universe with no agents shows only the notes that apply. Retired agents are counted apart, such as `2 retired hidden`, or `2 retired` while `H` shows them. In a window too narrow for every count, the total goes first, then the focused and live counts, so the waiting, blocked and retired counts stay in view. `mv2 changed: reopen` appears when mv2's own code changed on disk after the dashboard started (see [troubleshooting](../use/troubleshooting.md#the-dashboard-says-mv2-changed)).
- **The inspector** (`p`) shows the selected agent's work, harness and model, state, and a live view of its terminal. The live view leaves out the harness's input box, with any text typed in it, and the rows under it: Claude's status line, permission mode, tips and notices such as an installed update, and Codex's footer. A dialog in place of the input box, such as a permission prompt, stays, and so does a screen with nothing but the input box on it. `mv2 inspect` keeps every row. A dormant agent has no terminal, so the inspector shows none and offers `r` to resume it; `v` shows why it is dormant. When the agent has unread inbox messages, the inspector says how many. When something is wrong, the reason comes right after the agent's name: an unusable record (with its file), a failed launch, a resume mv2 refused because a required plugin couldn't be proved (with how long ago), what weakens a required plugin's limits in its last launch, a lost connection, a paused queue, the reason a launch fell back to plain, or a `Plugins:` line with the plugins the launch left out and any it started with less. That line is yellow when a plugin is a problem, and the problems come first. After them it names the plugins that only don't fit this launch and any single value the harness kept instead of a plugin's. A paused queue reads as `mv2 inspect` says it, such as `Queue paused (1 message) after turn cancellation: send a new steer or follow-up, or type a terminal prompt, to resume.`, for any harness whose queue paused with messages still behind it; an Esc with nothing queued shows nothing. What is wrong gets more rows than the rest, paths in the universe start at its folder, and text that still doesn't fit ends with `… v shows the rest`. The fallback reason is the harness's own; what the plugins did is on the `Plugins:` line. For a folder, it shows counts and recent work. It sits on the right in wide terminals and below the list in narrow ones. `v` lists all of it, with the same refusal, weaker limits, launch mode, fallback reason and plugins.
- **The bottom line** shows key hints and the result of your last action. The hints are clickable.

In a narrow terminal, the optional columns are hidden first. The whole tree fits in 60×20. The dashboard respects `NO_COLOR`.

## Columns

| Column | Shows |
| --- | --- |
| `name` | The agent's name (always shown) |
| `live` | `alive`, `ending`, `stopped`, `dormant`, `starting` (a new agent still being prepared) or `unknown` |
| `status` | `working`, `waiting`, `idle` or `disconnected`, from the harness over a live connection |
| `context` | The latest request's size against the model's window, such as `82k/200k`. It turns yellow at 70% and red at 90%. It shows `…` until the agent's usage has been read, which can take a few seconds after the dashboard opens; the agents are listed before then. An agent whose conversation can't be confirmed shows `N/A`, never an earlier reading |
| `cost` | The session's cost so far (off by default), or `…` until it has been read |
| `phase`, `summary` | What the agent last reported with `mv2 report`. A `working` or `blocked` phase also says how long ago it was reported, so how current the summary is, such as `working (10m)` or `blocked (2h)`. An agent blocked on you (`mv2 report --phase blocked --blocked-on user`) has its Phase cell filled yellow, as a waiting agent's Status cell is filled orange, whatever the view shows of what it waits on |
| `focus` | How long the agent's focus lasts: the time left, `turn` or `on` (off by default) |
| `harness` | The harness the agent runs |
| `model` | The agent's model by its display name, such as `Opus 5.5` or `GPT 6.1 Sol`: the universe's own name for it from its harness settings, else the one mv2 ships in its model tables (which follow new releases, so an alias such as `opus` can later name a newer model). A running agent shows the model its session last reported, so a switch with `/model` shows after its next reply. Otherwise, and until the first reading lands, it shows the model the agent was launched with, else its harness's default model (`settings.model`), the one it would resume on, else `-`. After its saved model or effort is changed for the next resume (`e`, or `mv2 set-model`), a running agent with no reading yet keeps showing the model and effort it was launched with; it shows the saved choice once it's stopped and resumed. A model neither names shows as recorded (off by default) |
| `effort` | Not a column of its own: with `model` also listed, the agent's effort in parentheses in the Model cell, such as `Opus 5.5 (xhigh)`. It is the effort a running agent's session reports where its harness records one, else the effort it was launched with; nothing when neither is known. Without `model` it shows nowhere (off by default) |
| `id`, `universe`, `task`, `updated_at` | Optional extra columns |
| `unread` | Not a column of its own: the agent's unread inbox messages as a count after its name, such as `reviewer ✉2`, shown only while there are some (off by default). Counting them never marks them read, and an inbox that can't be read shows no count |
| `inactive` | Not a column of its own: with `status` also listed, how long an agent that isn't working has been inactive, since its status last changed, in the Status cell, such as `idle (3m)` or `waiting (40s)` (off by default). A working agent shows just `working`, and an agent whose last status change isn't known (a record from before it, or a damaged one) shows its bare status, such as `idle`. A Status cell too narrow for it shows only the status |
| `blocked_on` | Not a column of its own: a blocked agent's summary starts with what it's waiting for, in its own colour, such as `Waiting for user: decide the model list`, `Waiting for tester in qa: …` or `Waiting for self: tests running, ETA 5 min`, or just `Waiting for lifecycle` with no summary (on in both bundled templates). An agent mv2 can no longer find reads `Waiting for ada (gone)`, and one named `user` or `self` reads `agent user`. A view without `summary` (or `core:summary`) shows it nowhere, the inspector included; a plugin column standing in for Summary shows its own value, and core's summary where it has none |

Choose columns with `C`, or in the universe's `views/default.json` (see [views](#views)). [Concepts](../concepts.md#agent-state) explains the state fields.

Plugins can add columns. Name one in `columns` by its key, or as `PLUGIN:KEY`. A plugin's column can also stand in for a core column. Where the view lists that core key, such as `context`, and the plugin is on, the dashboard shows the plugin's column there, and a row the plugin has no value for shows core's cell. To keep core's own column, list it as `core:context`, set `"replace": false` in the view, or name the plugin's column to place it yourself. Name, Live, Status and Focus always show core's own. The Plugins screen says when a plugin's column replaces a core one.

## Keys

| Key | Action |
| --- | --- |
| `↑`/`↓` or `k`/`j` | Select a row |
| `←`/`h`, `→`/`l` | Fold, or go to the parent; expand, or go to the first child |
| `Space` | Fold or expand the selected folder |
| `Enter` | Attach to a live agent; enter a subverse |
| `Backspace` | Return to the previous universe |
| `/`, `Esc` | Search every folder, including folded ones; clear the search |
| `n` | Create an agent in the selected folder |
| `g` | Create a subverse in the selected folder |
| `m` | Message the selected agent |
| `f` | Focus the selected agent, or unfocus it |
| `K` or `s` | Kill the selected agent, after confirming |
| `r` | Resume a stopped or dormant agent |
| `e` | Choose the selected agent's model and effort for its next resume |
| `R` | Rename the selected agent: its name turns into an edit field in its row; `Enter` renames, `Esc` cancels. A name mv2 refuses, such as one already taken, keeps the field with what you typed. The bottom line says what became of the harness's own session name, as [`mv2 rename`](../cli/agents.md#rename-or-retire-an-agent) does: renamed too, renamed when its current turn ends or at its next resume, mv2 couldn't confirm it (the session has the name by its next resume at the latest), or not changed |
| `H` | Show or hide retired agents. They're hidden each time the dashboard opens, and a search doesn't find them while hidden. A retired agent's row is dimmed and its phase reads `retired`; the inspector says when it was retired and who its work went to, its successor's says `Successor of NAME`, and `v` lists RETIRED, SUCCESSOR OF and FORMER NAMES. An agent blocked on a retired one reads `Waiting for NAME (retired)` |
| `p` | Show or hide the inspector |
| `v` | Show full details of an agent or folder |
| `i` | Read the selected agent's unread inbox messages; they stay unread for the agent |
| `a` | Answer the prompt a waiting agent is stopped at (a permission prompt, a question or a plan), or a retained asynchronous question of a Codex agent |
| `x` | Move the selected agent or subverse |
| `d` | Send the selected agent or subverse to the trash, after confirming |
| `P` | Open the selected universe's plugins: turn each on or off (choosing its access when it can work with less than it asks for; `Esc` there leaves it off and says why; where `access_ceiling` or `MV2_EFFECTS` leaves less than it needs, it stays off too, except that one that needs all it asks for still turns on under `MV2_EFFECTS`, which caps only this dashboard), see what it adds and its access (`a` allows a plugin's `act` to answer agents' waiting prompts where it doesn't yet, after a question with Cancel first), and Configure it; see [plugins](../use/plugins.md) |
| `C` | Choose the agent list's columns: turn each on or off and order them; see [the Columns screen](#the-columns-screen) |
| `Tab` | Move between the list, a local view and its links |
| `F5` | Refresh now |
| `?` | Show all keys |
| `Ctrl-p` | Open the command palette, including plugins' actions |
| `q` | Quit. Agents keep running |

In forms, `Tab` and `Shift-Tab` move between fields, `Ctrl+Enter` submits and `Esc` cancels.

**Mouse:** click a folder to fold it, and double-click it to enter it. Click an agent to select it, and double-click it to attach. Click the breadcrumb to go back.

## Create agents and subverses

Press `n` to add a draft row in the selected folder. Type the name, then press `Tab` to choose a harness with `↑`/`↓`. Press `Tab` again for the model. A harness with a model list (Claude, Codex and Antigravity CLI) offers it to choose from with `↑`/`↓`, each model named as the Model column names it, with its ID. You can also type any model ID there. If the universe's harness settings narrow the list, it shows only their models, and a model you type can still be another one. A dashboard an agent runs takes only the listed ones. `default` leaves the choice to the harness, and is offered only where the settings allow that. Where the harness settings name the model (`settings.model`), `default` says which, such as `default (Opus 5.5)`, and its efforts are offered as for that model. Where the chosen model takes an effort, `Tab` again chooses one the same way, or you type another. `default` names the effort the harness settings start that model with, such as `default (high)`. For a model mv2 has no effort list for, type the effort, or leave it empty. A listed model that takes none has no Effort field. For a harness without a list, type the model, or leave it empty for the harness's default. `mv2 spawn` checks the choice, and its reason shows on the status line if it refuses.

`Enter` creates the agent, and `Esc` discards the draft. If it can't be created, the list closes so you can read why; the next key or paste, or a click on the row, opens it again. A reason too long for the screen opens in a dialog instead of a pop-up: `PgUp`/`PgDn` scroll it, and `Enter` or `Esc` closes it. If your settings weaken a required plugin's limits, a question shows what changed and how to keep the limit, with **Cancel** first: cancelling starts nothing and keeps the draft, and a yes counts for that start only. `r` asks the same way. The draft has no field for a first prompt, so the new agent goes `idle` once it has started. Send it a message with `m`. An agent created with a prompt (`mv2 spawn --task`) is `working` until it finishes that prompt, then `idle`.

`status` and `phase` are separate. `status` is the harness's own state (`working`, `waiting` or `idle`). `phase` is what the agent last reported with `mv2 report`, and reads `starting` until it reports.

Press `g` for a new subverse, type a name and press `Enter`. The subverse uses its parent's workspace and starts from a copy of its parent's definitions, as `mv2 subverse` does without `--template`. For another workspace or a clean template, use `mv2 subverse` (see [universes](../cli/universes.md#subverses)).

## Change an agent's model

Press `e` on an agent to choose the model and effort it launches with next time, as `mv2 set-model` does. Its row turns into the new-agent picker for its harness, starting from the saved choice: `↑`/`↓` choose, `Tab` moves between Model and Effort, `Enter` saves and `Esc` discards. The lists show what the harness's settings offer, and you can type another model or effort, as for a new agent. A saved choice they don't offer stays until you change it. A model with no efforts sends none, so a saved effort the model still takes is kept. A running agent's session keeps its current model until it's stopped and resumed, and nothing restarts. The Model column still shows what the session uses.

## Message, focus, kill and resume

- **`m`** opens a message form for the selected agent. A stopped agent is resumed with your message as its first prompt. It's a `steer`, which reaches a focused agent too: a focus holds only agents' messages.
- **`f`** asks how long to [focus](../cli/messaging.md#focus-an-agent) the selected agent: 5 minutes, 20 minutes, 1 hour, until its next turn ends, or until you unfocus it. The turn choice shows only while the harness reports the agent's status. On a focused agent, `f` unfocuses it and says how many inbox messages wait. The inspector and `v` say until when an agent is focused.
- **`i`** shows the selected agent's unread inbox messages as the agent will read them with `mv2 inbox`. Reading them here doesn't mark them read, so the agent still gets them.
- **`a`** answers the prompt a `waiting` agent is stopped at, as [`mv2 answer`](../cli/waiting-prompts.md) does. The inspector names the prompt (`⏸ Waiting on: permission · Bash: git push`). A Codex agent can also ask asynchronous questions while it works. The inspector shows its retained ones as `Open questions: …`, and `a` answers them the same way, also after a question was skipped in its terminal; the terminal's question card may still show it ([Codex](../use/harnesses.md#codex)). `a` opens it with what it asks, such as `Run a command`, what it is about and any further lines, or the harness's own details where it gives none, and the choices the harness offers, or its questions. Each choice shows its short label, such as `Allow for session`, and the highlighted one's full label, such as a rule's scope, shows under them. A choice that saves a rule to your settings is marked. A form with both questions and choices, such as Codex's cancel, takes one or the other: its answers, or a choice you pick instead, which goes alone; `Enter` on the picked choice again takes it back. A question that takes a note, such as Codex's "Other", has a note box beside it. A secret answer or note is typed into a hidden box. Nothing counts until you pick it: a choice with `Enter`, an option with `Space`. `Ctrl+Enter` answers and `Esc` closes without sending. The outcome, and why when the answer didn't take, shows on the bottom line and in the inspector as `Last answer`, with who answered and the answer, as `mv2 answer --result` gives them. One that doesn't fit there, such as a long message, starts with `(v shows the whole answer)` and is cut: `v` lists it whole under `LAST ANSWER`. A prompt takes one answer, so mv2 never sends a second one.
- **`K`** asks for confirmation, then kills the agent. Its record and conversation are kept.
- **`r`** resumes it, after the same [question about weaker limits](#create-agents-and-subverses) as a new agent.

The bottom line shows each result, such as `worker has your message for its next turn.` When an agent starts with something other than what was saved, such as without its saved effort, the notice `mv2` prints follows the result of `n`, `r` or `m`. A notice too long for the line is also shown whole in a message over the dashboard. [Messaging](../cli/messaging.md#read-the-result) explains each one.

**A damaged record.** An agent whose record file cannot be read shows as a row marked `⚠`, with `live` and `status` `unknown`. Its summary and the inspector name the file and the reason. The other agents are not affected, and the row recovers on the next refresh once the file is repaired or restored. Message, resume, move, delete and attach refuse such a row and say why. `K` does the same, except for an agent whose `runtime.json` is missing: `K` then asks for confirmation and finds the agent's tagged terminal to stop it. A folder with no agent record at all, only leftover files, shows as a leftover folder, and the inspector says what to do: `d` checks that no terminal is running for it, then moves the folder to the trash. For an agent whose `runtime.json` is missing, the inspector points to `K`. The [agents guide](../cli/agents.md#damaged-records) covers the same records from the CLI.

## Move and delete

Press `x` on an agent or subverse to pick it up. Move to the destination folder and press `Enter` or `x` to drop it there, or press `Esc` to cancel. Press `d` to send it to the trash; the confirmation says what will go. Neither works on running agents, so stop them first.

## Attach and detach

`Enter` on a live agent attaches to its terminal. `Ctrl-b d` detaches and returns you to the dashboard, with your selection where you left it. This works even when the dashboard itself runs inside tmux. Custom tmux prefixes and bindings are kept.

For a Codex agent, the mouse wheel scrolls its transcript; for an Antigravity CLI agent, it scrolls the pane through tmux copy-mode scrollback. For keyboard scrollback in any agent, press `Ctrl-b [` and then use Page Up and Page Down. Press `q` to leave scrollback.

## Subverse portals

`Enter` on a subverse opens it as its own view. Its title, columns and widgets replace the parent's. `Backspace` or the breadcrumb takes you back, and restores folds, selection, search and scroll. You can't go above the universe the dashboard was opened on.

## The Columns screen

`C` (or Columns in the command palette) lists the columns of the universe on show, as its `views/default.json` sets them, and the ones it could show: core's, and those the plugins on here add.

- **Space** turns the selected column on or off. Universe / agent always shows.
- **Shift+↑ / Shift+↓** moves it. A column that is off waits at its usual place, so turning it on puts it there.
- **Enter** writes the file and the list follows; **Esc** discards.

Unread, Effort, Time inactive and Blocked on aren't columns of their own, so they sit under the column they add to (Universe / agent, Model, Status, Working on, or core's own of it, such as `core:model`, where that one is shown) and move with it. While that column is off, the mark reads, for example, `(needs Model)`, and stays saved, so turning the column on brings it back.

Enter changes only the file's `columns` value: its other keys and their layout stay as written. If the file changed on disk after the screen read it, nothing is written: the screen reads it again and says so. A file that isn't a regular file of plain UTF-8 JSON, or whose `columns` isn't a list of names, opens read-only, with why. Once you save, the file is the universe's own edit, so `mv2 refresh` keeps it and reports a later template change to it as a conflict.

## Views

Each universe can style its folder and its portal in `views/default.json`:

```json
{
  "title": "Review",
  "accent": "#cba6f7",
  "columns": ["name", "live", "status", "phase", "summary"],
  "sort": ["status", "name"],
  "widgets": [
    {"type": "markdown", "title": "Scope", "text": "**Goal:** review the login change."},
    {"type": "table", "title": "Findings", "columns": ["ID", "Status"], "rows": [["F-1", "open"]]},
    {"type": "artifacts", "title": "Evidence", "items": [{"label": "Test log", "path": "artifacts/test.log"}]}
  ]
}
```

| Field | Meaning |
| --- | --- |
| `title` | The folder and portal title |
| `accent` | A hex color, or `auto` to pick one from the universe's ID |
| `columns` | Agent columns, in order. The top universe's choice applies to the whole tree. `unread` adds each agent's unread inbox count to its name, `blocked_on` what a blocked agent waits on to its summary, and `effort` an agent's effort to its Model cell, instead of a column each. Both bundled templates turn `blocked_on` on. `Silicon23` also turns on `unread` and `model`, in place of `harness`, and leaves `context` out; `base` leaves those off and shows `context` |
| `sort` | What this universe's own agents are sorted by: a field, or a list of them, each breaking the ties of the one before. See [sort agents](#sort-agents). Both bundled templates set `name`. Without it, the oldest agent comes first |
| `replace` | `false` keeps every core column core's own, even where a plugin's column would stand in for it. The default is `true` |
| `widgets` | Optional panels in this universe's portal: `markdown` (`title`, `text`), `table` (`title`, `columns`, `rows`) and `artifacts` (`title`, `items` with `label`, `path`, optional `description`) |

### Sort agents

`sort` names one field, or several in order: `["status", "name"]` sorts by status, and agents with the same status by name. A `-` before a field reverses it, as in `"-name"`.

| Field | Order |
| --- | --- |
| `name` | A to Z. Letter case doesn't count |
| `status` | `waiting`, `working`, `idle`, `disconnected`, `unknown`, then stopped agents |
| `phase` | `blocked`, `working`, `starting`, `done` |
| `last_activity` | Working agents, then the latest status change first |
| `created_at` | The newest first. Without `sort`, agents go by `-created_at`, the oldest first |

An agent whose field has no place in the order, such as a retired agent's phase or a time that isn't known, comes after the others, reversed or not. Agents still tied are sorted by ID.

Each universe sorts its own agents, and the order holds in every dashboard that shows them: a subverse without `sort` lists its oldest agent first, whatever its parent uses. Subverses stay under their parent. Sorting by `status`, `phase` or `last_activity` moves rows as agents work; the selection stays on its agent. A mistake in `sort` shows as an error among that universe's widgets, and its agents are listed as if it weren't set. `mv2 list` doesn't use this setting.

Artifact paths are relative to the universe directory and must stay inside it. Text and Markdown files preview in the dashboard. Other files open in your system's viewer when you choose the link.

Views never run commands. A widget with a mistake shows an error in its place, and the rest of the view still works.

The limits are 32 widgets, 16 table columns, 500 rows, 100 artifacts per widget, and 32 KiB of Markdown per block.
