# Making plugins

A plugin is a directory with a `plugin.json` and, usually, Python code. Its `register(mv)` function says what the plugin adds. The code imports only `multiverse.plugins.api`, plus `multiverse.plugins.ui` for a settings screen of its own.

To install plugins and turn them on, see [plugins](../use/plugins.md). The full design, with its reasons, is in [design/plugins.md](../design/plugins.md).

## Quickstart

```sh
mv2 plugins new my-plugin
```

This creates `my-plugin/` with `plugin.json`, `plugin.py` and `tests/test_my_plugin.py`. The manifest lists each extension point the plugin uses in `extends`:

```json
{"schema": 1, "name": "my-plugin", "version": "0.1.0", "description": "", "api": "1.11",
 "module": "plugin", "extends": ["dashboard.column"], "permissions": []}
```

`plugin.py` registers one column:

```python
def shout(row):
    """An example column value: the agent's name in capitals. Column functions must be quick."""
    return str(row.get("name", "")).upper()


def register(mv):
    # Each call below needs its extension point in plugin.json "extends".
    mv.dashboard.column("shout", "Shout", 12, shout)
```

Try it in a scratch universe, and run its tests with the Python that runs mv2 (in a checkout, `.venv/bin/python`):

```sh
export MV2_PLUGIN_PATH="$PWD/my-plugin"
mv2 init ~/scratch && cd ~/scratch
mv2 plugins check "$MV2_PLUGIN_PATH"     # my-plugin: ready.
mv2 plugins enable my-plugin
python -m unittest discover -s "$MV2_PLUGIN_PATH/tests"
```

To see the column, add `"shout"` to `columns` in `.multiverse/views/default.json` and run `mv2`. `mv2 plugins check DIR` checks the manifest, API version, command names and settings files, then imports the plugin and runs `register`. It exits 1 when the plugin can't be used.

`MV2_PLUGIN_PATH` reaches the commands and dashboard you start from that shell. Agents never get it, and the plugin host may not. For a plugin with harness code, event handlers or a service, link it into your personal folder instead: `mkdir -p ~/.multiverse/plugins && ln -s "$PWD/my-plugin" ~/.multiverse/plugins/`.

| `plugin.json` field | Meaning |
| --- | --- |
| `schema` | `1`. |
| `name` | Lowercase letters, digits and single hyphens, starting with a letter, at most 40 characters. It can't be a name mv2 keeps (`state`, `events`, `launches`, …), and `mv2 plugins new` also refuses core command names. The name is used for the plugin's state, events and status-line items. |
| `version`, `description` | The plugin's own version, recorded at each launch it adds to, and one line about it. `mv2 plugins` shows both. |
| `api` | The plugin API it needs, `"MAJOR.MINOR"`; see [versions](#versions). |
| `module` | The module or package in the plugin directory whose `register(mv)` runs. Leave it out for a plugin with no Python. |
| `default` | `"on"` or `"off"` (the default). Only a bundled plugin's `"on"` counts. |
| `extends` | The extension points it uses. Registering for one it doesn't list raises `api.Error`. |
| `permissions` | What it asks to do; see [permissions](#permissions). |
| `access` | `{"request": LEVEL, "minimum": LEVEL, "why": "..."}` (1.13): the access level it asks for, the least it can work with, and one line on why; see [access levels](#access-levels). Without it, a plugin asks for `act` with `act` as its least. |
| `commands` | `{"NAME": "help text"}` for each `mv2 NAME` it registers. Needs `cli`. |
| `statusline` | `{"ITEM": {"claude": true, "tmux": false}}`: its status-line items, and whether each shows by default on Claude's line and the tmux bar. Needs `statusline`. An item can't take a name mv2 draws itself (`agent`, `harness`, `status`, `phase`, `summary`, `inbox`, `context`). An item named `focus`, which mv2 took after 1.8, isn't shown, and `mv2 doctor` says why. |
| `events` | Event types it subscribes to: `"agent.status"`, `"message.*"`, `"*"`. Needs `events`. |
| `harnesses` | Harness extensions that need no code; see [launch additions](#launch-additions). |
| `settings` | `{"version", "schema", "defaults", "legacy"}`; see [settings](#settings). |
| `secrets` | `{"KEY": {"label": "API key", "help": "...", "required": true}}` (1.20): API keys and tokens it needs, kept apart from its settings; see [secrets](#secrets). |
| `python` | `{"requirements": "requirements.txt"}` (1.20): a file in the plugin naming the Python packages it needs, each pinned and hashed; see [Python packages](#python-packages). |

`register(mv)` runs once in each process that loads the plugin: a command, the dashboard, a host worker or a helper (`mv.process` is `cli`, `dashboard`, `host` or `helper`). It only declares things. mv2 calls what it registered later, and guards each call.

Keep `mv` in a module variable (`global mv`) for code that mv2 calls without it, such as a command's `run`. Name Textual screens as `"module:Class"`, so the command line never imports Textual.

## Extension points

A method that takes a function also works as a decorator: `@mv.events.on("agent.status")`.

| `extends` | Call | What it adds |
| --- | --- | --- |
| `cli` | `mv.cli.command("hello", configure, run, cli_run=None)` | `mv2 hello`. `configure(parser)` adds options. `run(root, **options)` returns a record, and a record with `"ok": false` exits 1. `cli_run` takes the same arguments and returns text for people |
| `catalog` | No call. Ship `skills/NAME/`, `commands/NAME/` or `workflows/NAME/` laid out as in a universe | Entries for `mv2 catalog`. The universe's own entry of the same name wins, but `mv2 command NAME@my-plugin` always reaches the plugin's |
| `bootstrap` | `mv.bootstrap.line("Run mv2 hello NAME to greet an agent.")` | A line in every agent's bootstrap: at most 2 lines and 300 characters per plugin. Every agent gets it, so while your plugin is on and can't be used, no agent starts there, whatever its harness (1.25) |
| `doctor` | `mv.doctor.check(fn)`: `fn(universe)` returns a list of sentences | Problems for `mv2 doctor`, prefixed with the plugin's name |
| `dashboard.column` | `mv.dashboard.column("mood", "Mood", 6, value, compact=False, flexible=False, group=None, fallback=None, replaces=None)` | A column a view names as `mood` or `my-plugin:mood`. `value(row)` gets a copy of the agent's row and returns text, or `None` for `—`. `group(row)` fills subverse rows. It can also stand in for a core column; see [columns](#columns) |
| `dashboard.panel` | `mv.dashboard.panel("greetings", render, title=None, auto=False)` | A widget type for a view's `widgets`. `render(context)` returns `api.Markdown(text)`, `api.Table(columns, rows)`, `api.Artifacts(items)` or a list of them. `auto=True` also shows it wherever the plugin is on, unless the view's `plugin_panels` (`"auto"`, `"none"` or a list of types) leaves it out |
| `dashboard.inspector` | `mv.dashboard.inspector(fn)`: `fn(row)` returns a line or `None` | A line in the agent inspector |
| `dashboard.action` | `mv.dashboard.action("Say hello", fn)`: `fn(context)` may return a status line | A palette entry, `my-plugin: Say hello`. `context.row` is a copy of the selected row or `None`, and `context.scope` is the selected universe's path |
| `dashboard.screen` | `mv.dashboard.screen("Board", "screens:Board")` | A Textual screen opened from the palette, built as `Board(root=PATH, backend=...)`. Its `.row` (1.25) is a copy of the highlighted agent's row, or `None` on a group's row: read it from `compose` or `on_mount` on |
| `dashboard.settings` | `mv.dashboard.settings(fields=[api.Field("greeting", "Greeting")])` or `screen="screens:Settings"` | What Configure opens on `P`; see [settings](#settings) |
| `dashboard.theme` | `mv.dashboard.theme({"BLUE": "#89b4fa"})` | Colors by their `ui/theme.py` names, used where `plugins.json` has `"theme": "my-plugin"` |
| `statusline` | `mv.statusline.write(agent, "mood", "calm")` | A declared item's text for one agent (an `Agent` or its directory). The text is one line of up to 200 characters, and `""` removes it. People order and hide items in `statusline.json` |
| `launch` | `mv.launch.contribute("claude", fn)`: `fn(info)` returns an `api.Contribution` or `None` | Additions to every launch of that family (`claude`, `codex` or `pi`); see [launch additions](#launch-additions) |
| `capabilities` | `mv.capabilities.add("greeting", fn)`: `fn(session)` returns `api.Capability("supported", "why")` | A capability `mv2 capabilities` reports for each agent: `supported`, `unavailable` or `error`. Core's names are refused. While your plugin's settings can't be used, it reports `error` with the reason for the harnesses its manifest names, and `unavailable` for the rest (1.25), by the plugin's own name when its code isn't loaded; so give your main capability that name |
| `usage` | `mv.usage.adjust(fn)`: `fn(session, usage)` returns the usage record | A change to what `mv2 get-usage` and the dashboard report, after the harness measured it. Its changes to `context`, mv2's measured reading, are dropped (1.13), and so are its changes to the [observed](#observed-model) `model`, `effort` and `observed_at` and to the measured `native_session_id` (1.19): show an estimate in a [column](#columns) of your own |
| `events` | `mv.events.on("agent.status", fn)`: `fn(event)` | A handler in the plugin host; see [events and the host](#events-and-the-host) |
| `service` | `mv.service(start, stop=None)` | Long-running work in the plugin host |
| `updated` | `mv.updated(fn)`: `fn(universe, deadline)`, where `universe` is the universe's folder (a `pathlib.Path`; `mv.universe(universe)` gives the API's) | A one-time step after an update (1.28). Each `mv2 update` runs it with the code it installed, as its last step, once in the updated universe and in each subverse where the plugin is on and trusted. What it prints goes to stderr, because updaters read stdout as JSON, so a program it starts mustn't write to stdout either. Decide yourself whether there is anything to do, and record what you did. `deadline` is a `time.monotonic()` value shared by every plugin, about a minute in all: mv2 stops waiting there, so do one small piece at a time, never wait on a lock other work may hold long, and leave the rest for the plugin's next use. A failure goes to its `errors.log`; it never fails the update. A step that failed or didn't finish is named by `mv2 doctor` in that universe until it succeeds, and `mv2 plugins migrate --apply` runs it again. When your plugin finishes the work itself at its next use, call `mv.update_done(universe)` so doctor stops naming it. |
| `helper` | `mv.helper.action("ping", fn)`: `fn(arguments)` returns an exit code | An action that harness code runs as `PYTHONPATH="${MV2_SOURCE:+$MV2_SOURCE${PYTHONPATH:+:}}$PYTHONPATH" "$MV2_PYTHON" -m multiverse.plugins run my-plugin ping ARGS`, so the mv2 that launched the agent runs it. `mv.helper.command("ping", *args)` gives an argv that runs it with the mv2 running your plugin |

### Columns

`value(row)` gets a copy of the agent's listing row of its own, nested records included: changing it changes nothing in the dashboard. An inspector line, a palette action's `context.row` and a data panel's `agent.record` are copies the same way. These keys are promised for 1.x (1.13): `id`, `name`, `harness`, `universe` (the agent's universe's path), `live`, `status`, `phase`, `summary`, `task`, `focus` (its focus record, or `None`), `tokens`, `reason` (why it isn't running, when set), and `usage`: `state` (`ok`, `unavailable` or `error`) and `value`, whose `context` has `tokens`, `percent`, `window`, `responded_at` and `last_known`, as core measured them, and whose `model`, `effort` and `observed_at` (1.19) are as `agent.usage()` gives them. Every other key is core's and may change.

Listing rows also provide `active_now` and `status_changed_at` (1.21). `active_now` is true for a live agent reporting `working`. `status_changed_at` is the last known harness-reported status change as a UTC ISO timestamp, or `None` if the current launch has no readable timestamp. Reports, usage samples, and internal runtime updates leave the time alone.

`value` runs on every refresh, off the dashboard's event loop and within 2 s, for every row. Keep it cheap: read the row, or a cache of your own, never `mv.universe(...).agent(...)` per row (about 25 ms each).

Two keywords (1.13) let a column work with core's own:

- **`fallback="KEY"`:** a row `value(row)` gives `None` for shows that core column's cell instead of `—`.
- **`replaces="KEY"`:** the column stands in for that core column wherever a view lists it (or its alias: `tokens` for `context`, `activity` for `status`), where your plugin is on. It implies `fallback="KEY"` unless you give another. Rows whose universe has your plugin off show the core cell. A view keeps core's column with `core:KEY`, or with `"replace": false`; naming your column itself keeps both. Nothing is written to a view file.
- **Not replaceable:** Name, Live, Status and Focus, which carry the focus, waiting and damaged markers. Asking is a problem `mv2 doctor` and the Plugins screen show, and the column loads under its own key without it.
- **Two plugins** replacing one column cancel: neither does, and `mv2 doctor` says so.
- `listing()`'s `provides.replaces` lists the core columns a loaded plugin stands in for.

### Launch additions

```python
@mv.launch.contribute("claude")
def launch(info):
    if not info.bridge:
        return None
    return api.Contribution(environment={"MV2_MY_PLUGIN": "1"}, mode="with my-plugin")
```

- `info` is an `api.LaunchInfo` with `universe`, `agent_id`, `agent_name`, `mode` (`spawn` or `resume`), `family`, `harness`, `version` (the harness's `(major, minor, patch)`, or `None`) and `bridge` (whether the launch has the live connection).
- `api.Contribution` has these fields:
  - `environment`.
  - `claude_settings`, merged into Claude Code's `--settings`. Objects merge. `hooks` lists and `permissions` lists (`allow`, `ask`, `deny`, `additionalDirectories`) are joined, with your entries after mv2's. A sandbox's `filesystem.denyRead`, `filesystem.denyWrite` and `network.deniedDomains` are joined too. Any other list must be equal (1.23). Only a connected Claude launch takes it. If the person set a sandbox, in the harness definition or in Claude's settings files, yours may only repeat it or make it stricter: no new allow rule, folder, socket, domain or excluded command. You can't turn off hooks, mv2's mod or its inbox. Claude checks the settings before the launch, and settings that it would drop refuse the launch. Settings that could hold a secret, such as a variable or a hook's command, put the launch's settings in a file that only the person can read, instead of on Claude's command line, where other users of the computer can see them. Pass a secret in `environment` instead: it is never on a command line.
  - `problem`: why the plugin can't do its job in this launch. It refuses the launch with this reason (1.23). To stay out of a launch, return `None`.
  - `mode`: how the launch runs for your plugin, such as `"without my-plugin"`. It is shown as your plugin's, on the inspector's Plugins line and in `mv2 inspect`, and kept in the launch's `plugins` record. It never changes the harness's own mode or fallback reason (1.13).
- A plugin may set `MV2_<NAME>` and `MV2_<NAME>_*` (its name upper-cased, hyphens as underscores). It may also set any variable outside `MV2_` except `HOME`, `PATH`, `CODEX_HOME`, `CODEX_SQLITE_HOME`, `CLAUDE_CONFIG_DIR`, `PI_CODING_AGENT_DIR`, and what mv2 removes because it belongs to the session that started mv2 (`CLAUDECODE`, `CODEX_THREAD_ID`, `CLAUDE_CODE_CHILD_SESSION` and similar, 1.23). mv2's own switches, such as `MV2_EFFECTS`, are never yours, whatever your plugin's name (1.23). `env` inside `claude_settings` follows the same rules (1.23).
- **A plugin that is on and should be in a launch, but can't be, refuses that launch** (1.23). The refusal names every such plugin, why, and what the person can do: fix it, or run `mv2 plugins disable NAME`. A waiting message is kept. That covers a plugin that isn't installed or trusted, one that fails to load (for the harnesses its manifest names; for every one when it names none, or its `api` is older than 1.23, since mv2 can't tell what such code adds to) or loads too late, settings that can't be used, an answer that fails, and every rule below.
- **What you add never replaces what mv2 or the harness definition sets or removes.** A plugin that would refuses the launch. Equal values agree.
- **Two plugins that want different values** in one launch refuse it, naming both (1.23). A plugin's name never decides.
- **Two Claude folders with one name in Claude** refuse a connected Claude launch, naming both plugins, and so do two folders of one plugin, and a folder with the name of mv2's own mod (`multiverse`): Claude would run only one of them. A folder's name is the `name` in its `.claude-plugin/plugin.json`, or the folder's own name when it has none.
- **A plugin that would loosen another's limits** stops the launch (1.23). When one plugin limits what the agent may do, such as with a sandbox, and another's settings would loosen that, mv2 refuses to start the agent and names both. It also refuses when it can't check that. If the limits are the person's own, the refusal names only the plugin that would loosen them.
- **Not in a launch, and no problem:** a plugin with nothing for that harness, an entry for another version, and a plugin that needs the live connection when the person turned it off. It is marked `informational` in the launch's `plugins` record, and stays out whole: its files, variables and settings. One with nothing for that harness is in the record only if a person turned it on and it adds to launches of another, and its status items stay. If a person turned your plugin on and it misses only a connection that a person turned off, or every entry of it is for another version, the launch's problems say so.
- **The live connection can't be made.** A plugin that a person turned on, or requires, and that needs it, refuses the launch. In a plain launch, mv2 asks your function as if connected too, and uses that answer only for this: if all your functions return `None`, the plugin isn't wanted and the launch goes on. `info.version` may be `None` then. A variable you set only when connected counts as needing the connection. A plugin that is on only by default is noted, and the agent starts.
- **The harness's version can't be read.** A plugin that a person turned on, or requires, with an entry for certain versions, refuses the launch, since mv2 can't tell whether it fits. One that is on only by default stays out, the launch's problems say so, and the agent starts.
- **Less access than it needs.** Below your `access.minimum`, the launch is refused. With your minimum but less than `act`, your plugin is left out and the agent starts, with the reason in the launch's problems.
- **What you return must be plain data.** `claude_settings` must be JSON: text keys, no `NaN`, nested at most 64 deep. `environment` and `claude_settings` may be at most 32 KiB each, over all your functions together, and all text must be valid (1.23). Anything else refuses the launch. If the plugins of one launch together add more than 96 KiB of settings, or 96 KiB of variables, mv2 refuses to start the agent and names them (1.23). A value several plugins agree on counts once, and one mv2 or the harness already sets doesn't count. mv2 also refuses when all Claude settings together, the person's included, are too long for one argument (about 128 KiB on Linux, 512 KiB elsewhere), and gives the sizes. mv2 keeps a copy, so later changes to it have no effect. If your function raises, the launch record names only the kind of error: the text is in your `errors.log`.
- **Asked once.** Each launch asks your function at most once per mode (connected or plain) and keeps the answer (1.23). A plain launch asks once more, as if connected, so a one-time token you make there may go unused.
- **What applied.** In the launch's `plugins` record, your entry's `added` names only what is really in the launch. `overridden` lists single items the harness kept instead (1.23).
- **The person's own settings.** `info.native_settings` of a `SessionInfo` (1.23) is `{"applied": True, "sha256": HASH}` when the launch used the harness definition's `settings.native_settings`, or `None`. Compare the hash with `api.native_settings_hash(your_object)`. It is the SHA-256 of the object as JSON, with sorted keys, no spaces, and every character outside ASCII as `\uXXXX`. It says which settings mv2 passed on. It doesn't say what the harness then allowed.
- Additions are read at launch, so a running agent keeps what it started with.

`harnesses` in the manifest adds files with no code. Each family needs its `harness.FAMILY` permission. Typeahead's entry is `"harnesses": {"claude": [{"dir": "claude", "min_version": "2.1.292", "needs_bridge": true}]}`. Each family's entries hold:

- `claude`: a Claude Code plugin directory (`dir`, with `needs_bridge` defaulting to `true`). A plain Claude launch loads none, whatever `needs_bridge` says.
- `pi`: an extension file (`extension`, with `needs_bridge` defaulting to `false`).
- `codex`: allowlisted `config` keys, an `instructions` file and `mcp_servers` (see the [design](../design/plugins.md#codex)).

Every entry takes `min_version` and `max_version`, which are inclusive `"MAJOR.MINOR.PATCH"` bounds. An entry that doesn't fit the harness's version or connection is left out. A plugin with no entry that fits stays out of the launch, contributions included.

Harness code reaches mv2 through `"$MV2_CLI"` and helper actions, with `MV2_PYTHON`, `MV2_AGENT_DIR` and `MV2_UNIVERSE` set. Test a Claude directory with `claude plugin test DIR`.

## The rule

A plugin adds; it never alters mv2. It adds commands, columns, status items, capabilities and contributions to the launches it takes part in, and never changes what core measures, reports or does without it. Uninstalled, it leaves mv2 as if it had never been there, apart from its own files and the notice that it is missing. mv2's protocols (this API, the harness adapters' protocols) are mv2's; a protocol a plugin defines for itself, it implements in its own code. The full rule is in the [design](../design/plugins.md#the-rule-for-plugins-and-protocols).

## The `mv` API

| Call | Gives | Needs |
| --- | --- | --- |
| `mv.universe(path=None)` | A `Universe`: `.path`, `.id`, `.name`, `.parent`, `.subverses()`. With no path, the one this process works in | |
| `universe.subverse(name, template=None, workspace=None)` | Create a nested subverse and return its `Universe` (1.24). `template=None` inherits the parent's definitions; a template name or path installs cleanly; `workspace` overrides the inherited workspace | `universe.write` |
| `universe.agents(recursive=False, retired=True)`, `universe.agent(name_or_id)` | `Agent`s, as the listing shows them; `retired=False` (1.26) leaves retired agents out | `agents.read` |
| `universe.agent_by_id(id)` | An `Agent` from its saved records (1.22). Pass the full ID in this universe. It reads no other agent's records, so its `succeeds` (1.26) is empty; `reload()` gives it | `agents.read` |
| `universe.spawn(name, harness="codex", task=None, model=None, effort=None, wait=False)` | The new `Agent`; `model` and `effort` (1.16) are its own, used at each launch | `agents.control`, `agents.read` |
| `universe.catalog()`, `universe.command(name, arguments="")`, `universe.refresh(apply=False)` | Catalog entries; a prompt's text; the template refresh plan | `universe.write` to apply |
| `agent.id`, `.name`, `.harness`, `.live`, `.status`, `.phase`, `.summary`, `.task`, `.universe`, `.directory`, `.record` | The agent as it was read; `agent.reload()` reads it again | `agents.read` to reload |
| `agent.retired`, `.successor`, `.succeeds` | 1.26: whether the person retired it; its successor's ID while it is retired, or `None`; the IDs of the retired agents it succeeds. A retired agent's `phase` is `"retired"`, whatever it reported. See [renaming and retiring](../design/rename-retire.md) | |
| `agent.terminal(lines=30)`, `agent.usage()`, `agent.capabilities()`, `universe.doctor()` | The terminal's last lines; usage, capability and doctor results; see [observed model](#observed-model) | `agents.read` |
| `agent.resume(model=None, effort=None, wait=False)`, `agent.kill()` | `model` and `effort` (1.16) change the agent's own from that launch on | `agents.control` |
| `agent.rename(name)`, `agent.retire(successor=...)`, `agent.unretire()` | As `mv2 rename`, `retire` and `unretire` (1.26). `retire` with an `Agent` or an ID sets or replaces the successor, with `None` clears it, and with nothing keeps the one on record. Core's refusals raise `api.Error`; inside an agent's session they're refused, as the agent's own command is. Key your records by agent ID: a name changes, the ID never does | `agents.control` |
| `agent.send(text, delivery="steer", as_user=False)` | `SendResult(ok, delivery, state, reason, record, id)`; `id` (1.23) is the message's mv2 ID, for `agent.message(id)` later, also in another process; the agent reads `Message from plugin NAME`, or `Message from plugin NAME, run by agent B` when agent B ran your command. A steer or follow-up reaches a focused agent too, as the person's does (1.20): a focus holds only agents' messages. Sent from inside an agent's session, such as by a command of yours an agent runs, it counts as that agent's and is held. Before 1.20 it was saved as inbox-only, with `state` `"held"`. With `as_user=True` (1.21), for relaying what the person wrote, such as a remote control, the agent reads the text bare, as if the person typed it, and its inbox lists it as the user's; mv2's record and events still name your plugin. Sent inside an agent's session, `as_user` does nothing | `messages.send` |
| `agent.ask(question)` | The answer to a side question that never enters the conversation. One it doesn't answer raises `api.AskError` (1.22), an `api.Error`, whose `code` says why, the same for every harness and the most specific that's true: `not_running` (resume the agent), `not_ready` (its harness runs but isn't ready to answer yet, as just after a start: try again shortly, and stop after a while, since a launch that never gets ready looks the same), `no_turn_yet` (no finished turn to answer from yet, in this launch or in the conversation: ask after the next turn), `not_settled` (a conversation switch is unresolved), `unchecked` (mv2 can't use this harness version for side questions, not checked yet or too old: an update may fix it), `unsupported` (the harness, or this launch of it, has none), `timeout` (asked, with no answer within mv2's wait; it may still come) or `failed`. The first six ask the model nothing. Read a code a later minor adds like `failed`; the message is for people, not for matching | `messages.ask` |
| `agent.slash(command, args="", timeout=600, wait=True)`, `agent.slash_result(id)` | A `CommandResult`: the harness's own command run in the agent (1.16); see [harness commands](#harness-commands) | `agents.control`; `agents.read` for the result |
| `agent.slash_commands()` | A `CommandList` of what the agent's harness offers, and why mv2 refuses any (1.16) | `agents.read` |
| `agent.waiting_prompts()`, `agent.prompt_result(id)` | A `PromptList` of the prompts the agent waits on now; an earlier answer's `PromptResult` (1.17); see [waiting prompts](#waiting-prompts) | `agents.read` |
| `agent.answer_prompt(id, choice=None, message=None, answers=None, notes=None, timeout=30, wait=True)` | A `PromptResult`: the answer, given through the harness's own answer path (1.17) | `prompts.answer` |
| `agent.inbox()`, `agent.history(last=20)` | Messages as `{at, from, text, delivery}`. Both leave read state alone. `inbox()` gives the unread messages that `mv2 inbox` would show. `history()` gives the last `last` messages, each also with `unread` (1.20) indicating whether the agent's inbox would still show it. `from` has the sender's `kind` and `universe`, as `agent.message(id)` gives them (1.23): `universe` is now `None` for a sender that isn't an agent | `messages.read` |
| `agent.message(id)` | One message by its mv2 ID (1.21), as a turn event's `message` names it: `{at, from, delivery, as_user, text, outcome}`, `from` the sender as mv2 records it (`name`, `agent_id`, `plugin`); `api.Error` for an ID this agent didn't receive. `text` (1.22) is the message as its sender wrote it, whole, and never the sender line mv2 adds when it delivers it, so a plugin needn't cut that line, or a harness's wrapping, out of a transcript row; your own send and a plugin's `as_user` send are kept bare too. It stays readable while the agent exists. The journal's message and turn events still carry no text. `from` also says who sent it (1.22): `kind` is `person` (your own `mv2 send`), `mv2` (mv2's own note), `agent` or `plugin`, or `unknown` when mv2 can't tell; read a kind a later minor adds as `unknown`. `universe` is the path of a sending agent's universe, where mv2 recorded it, and otherwise `None`. A command an agent ran in its session reads as that agent's, with no `agent_id`, and a plugin command it ran as that plugin's; `as_user` still marks a plugin's message relaying your words | `messages.read` `outcome` (1.23): see [whether a message arrived](#whether-a-message-arrived) |
| `agent.transcript()`, `transcript_rows(...)`, `iter_transcript_rows(...)`, `transcript_turns(...)`, `transcript_turn(id, ...)`, `normalized_transcript(...)` | The agent's conversation, by cursor (1.13); normalized form (1.27), see [transcripts](#transcripts) | `transcripts.read` |
| `mv.agent_at(directory)`, `mv.current_agent()` | The agent of a `state/agents/ID` directory; the agent this process runs for, or `None` | `agents.read` |
| `mv.in_agent_session(universe=None)` | Whether this process runs inside an agent's session (1.21): mv2's launch markers, or an agent's own tmux pane in that universe's tree (by default the universe this process is in), as core tells an agent from the person. For a command only the person should run, such as one that shows a credential; a guard against mistakes, not a sandbox | none |

Use `universe.agent_by_id(id)` when you have the full ID and need the agent's name, harness, task, recorded status, or its transcript or prompt methods. The lookup reads the selected agent's saved records. `status` is `"unknown"` if there is no recorded status. `live` is `None`, and listing observations such as `active_now` are absent from `record`. Use `agent.reload()` for a listing snapshot with these observations. An invalid ID or a missing or damaged agent record raises `api.Error`.

In an event handler, use `event.universe` to read the agent in the universe that recorded the event. Some events have no agent.

```python
if event.agent is not None:
    agent = event.universe.agent_by_id(event.agent["id"])
```

These need no permission:

- `agent.session()`, the `SessionInfo` that capability and usage functions get. Its `workspace` (1.11) is the agent's current workspace as `properties.json` records it, the same value the harness adapters use, or `None` when none is recorded.
- `mv.harness_info(universe, name)`, a harness's `family`, `executable`, `unset_env`, `bridge`, `settings` and `home`. `home` is as this process's environment names it. Pass `agent=mv.universe(universe).agent(NAME)` (an `Agent` of that harness, not its name; 1.12) for the home that agent's launches use, from its records (its session home, its recorded storage, or the launch evidence an older agent's resume adopts): the dashboard or the plugin host may run with another environment than the agent. A variable recorded as unset means its default under the launch's recorded `HOME`. `home` is `None` (unknown) when a launched agent has no such record; only an agent never launched (no session, storage or service record, runtime record, session journal or launch yet) gets this process's environment. With `agent=`, `storage` gives the environment that selects the agent's store wherever it is replayed: its recorded storage variables for that harness (for Claude, `CLAUDE_CONFIG_DIR`), each name mapped to its value, or to `None` where the launch had it unset. A relative value is made absolute against the agent's workspace, where its launches start, and an unset or empty home variable comes with the launch's `HOME`, under which its default lies. An explicit value stays apart from a recorded absence even where both name one directory, since an explicit `CLAUDE_CONFIG_DIR` moves Claude's login and global config. `storage` is `None` when it isn't proven (including when that `HOME` or an absolute workspace isn't recorded), the agent was never launched, or no agent was given.
- `mv.settings` ([settings](#settings)).
- `mv.state_dir(universe=None)` and `mv.agent_state_dir(agent)`, which give `state/plugins/NAME/` and `state/agents/ID/NAME/`.
- (1.10) An agent's folder (`state/agents/ID/`) and a universe's root are core's. The plugin API never makes them, so a late write can't bring back an agent or a universe that was removed or moved: `mv.agent_state_dir`, `mv.state_dir`, `api.files.write_json`, `lock` and `ensure_dir` raise `api.AgentGone` or `api.UniverseGone` (both `api.Gone`, which is also an `OSError`, as these raised before 1.10) for one that is gone, and `mv.statusline.write` and `mv.log` write nothing. Make anything under an agent's folder or a plugin's state with these, never with a `mkdir` that creates parents. To keep writing for one exact universe, keep its `Universe` object (from `mv.universe`): a plain path is resolved at or above, so for a removed subverse it would find its parent.
- `mv.log(text, universe=None)`, which writes a line in `state/plugins/NAME/plugin.log`.
- `api.files` (`read_json`, atomic `write_json`, `lock`, `ensure_dir` (1.10), `now`) and `api.text` (`clean`, `tokens`).
- `mv.name`, `mv.version`, `mv.directory` and `mv.can(permission)`.

A call that can't be done raises `api.Error` with a readable message. A filesystem or system failure (such as `EACCES` or `ENOSPC`) raises an `api.Error` that is also the `OSError` it was, with its `errno`, so `except OSError` catches it too.

### Access levels

Every call above has an effect class, and a plugin works under the access level a person grants it in each universe (1.13):

| Class | Means | Calls |
| --- | --- | --- |
| `observe` | Reads, and changes nothing | `agents`, `agent`, `agent_by_id`, `reload`, `terminal`, `usage`, `capabilities`, `doctor`, `catalog`, `command`, `refresh()`, `inbox`, `history`, the transcript reads, a harness's `models()`, `check()`, `run_options()`, `normalization_options()` and `from_normalized()`, `harness_info(..., agent=)`, `slash_commands()`, `slash_result()`, `waiting_prompts()`, `prompt_result()`, `session`, `agent_at`, `current_agent` |
| `spend` | Uses model tokens, money or time, still changing nothing | `ask`, a harness's `run_once()` |
| `act` | Changes a session, a launch, an inbox or a universe's files | `spawn`, `resume`, `kill`, `send`, `slash`, `answer_prompt`, `subverse`, `refresh(apply=True)`, `mv.settings.edit`, launch contributions and harness extensions |

A plugin writing its own state is outside the classes: `mv.state_dir`, `mv.agent_state_dir`, `api.files`, `mv.log`, `mv.statusline.write`, `mv.events.emit` and `mv.settings.read` never raise for access, so they stay safe in `finally` blocks. So are a universe's own facts that a plugin needs to configure itself before it is turned on there: `universe.id`, `.name`, `.parent`, `.subverses()` and `mv.harness_info(universe, name)` without `agent=`. With `agent=`, `harness_info` reads that agent's records and is `observe`.

- **Its level here:** `mv.access(universe=None)` gives `"observe"`, `"spend"` or `"act"`, or `None` where the plugin is off. It's the level granted there (when nothing is recorded, what it requests, or the least for a new personal install), never above its request, and capped by the universe's `access_ceiling` and by `MV2_EFFECTS` for the process. Register or offer only what fits it: compaction with `spend` could build trees but not install them.
- **A call above it** raises `api.AccessDenied` (an `api.Error`, never an `OSError`), before core does anything: `planner has observe access here; send needs act`. A plugin that is off in a universe has no access there at all.
- **Declared classes:** `mv.cli.command(..., effect=)`, `mv.dashboard.action(..., effect=)` and `mv.helper.action(..., effect=)` declare what each does; undeclared means `act`. One whose class is above the plugin's level there is refused before it runs. A call above the declared class, made inside it, is refused too. Columns, panels, inspector lines, capabilities, usage adjustments and settings checks run as `observe`.
- **Your own functions:** `@mv.effect("observe")`, or `with mv.effect("observe"):`, declares the class of code of your own. It follows a context variable, so it doesn't follow threads your code starts. An async function stays declared across its awaits, until its body ends. A generator can't be declared, since its body runs between your caller's code: wrap its body in `with mv.effect(...)` instead.
- **Permissions stay:** a manifest that lists `permissions` keeps them checked, and the level check comes on top. A manifest with `access` and no `permissions` gets the permissions of the level it requests: `agents.read`, `messages.read` and `transcripts.read` for `observe`, plus `messages.ask` and `models.*` for `spend`, plus `agents.control`, `messages.send`, `universe.write` and `prompts.answer` (1.25) for `act`. `harness.*`, `process.spawn` and `network.listen` stay declarations.

Like permissions, this guards against mistakes and makes a plugin's reach readable. It isn't a sandbox: a plugin's code runs with your permissions.

### Transcripts

A Claude, Codex or Antigravity CLI agent's conversation reads by cursor (1.13). The design is [transcript-protocols](../design/transcript-protocols.md).

```python
info = agent.transcript()                     # cheap: counts, cursors, info.earlier
page = agent.transcript_rows(after=info.start, limit=200)
tail = agent.transcript_rows(before=info.end, limit=50)                 # the newest 50, oldest first
for row in agent.iter_transcript_rows(after=saved, history=True): ...   # a bounded page at a time
turns = agent.transcript_turns(limit=50)      # prompt turns, command turns, a preamble
rows = agent.transcript_turn(turns.turns[-1].id)
```

- **Cursors** are opaque. `after` and `before` take a cursor (`row.cursor`, `page.next`, `info.start`) or a row's `ref`; turn pages take a turn ID too. To go on through turns, use the turn page's `next` or a turn's ID: a row's or an entry's cursor, a `ref` or a row page's `next` stands after every turn that had begun by that row, so it passes over a command that ran inside the row's turn. Keep `info.end` and `info.history_version` with what you parsed, and skip work while both are unchanged.
- **Rows** carry `label` (`prompt`, `mid_turn`, `tool_result`, `command`, `command_output`, `injected`, `compaction`, `response`, `meta`; treat a label you don't know as `meta`), `source`, `call_id`, `abandoned`, `in_context`, `stop`, `ends_turn`, `data`, the row as stored (a fresh copy each call), and `turn` (1.14), the `Turn.id` of the turn it belongs to, or `None` for a row a rewind abandoned. Turns interleave in history order (a row after a mid-turn command goes back to the prompt turn), so slice a history read by `row.turn`, rather than calling `transcript_turn()` per turn. To read only what the model still has, read the history after `info.context_start` and keep the rows with `in_context` true: a row after it can have `in_context` false, because a summary of Claude's can replace messages that come after the ones it kept.
- **History:** `history=True` reads only the conversation's rows, in its order, leaving out what a rewind abandoned. `tip=` (a row ref) starts the history there; `page.tip` and `page.gap` say which tip was used and which parent the harness never stored, and the page's refs are the walked history. A tip reads the history the conversation would go on from if it went on from that row now, with each row as the history up to the tip makes it. So a later compaction or "Summarize from here" that keeps that row changes what the same tip reads. A read with a pinned tip is told of that only when it takes the cursor's row off the history, as a read at the head is: `diverged` with a resume. Otherwise `transcript().history_version` rises without a word, so read again from the start if you need the turns before your cursor as they are now. `page.summary` (1.14), also on `info` and turn pages, is the ref of the harness's own compaction summary when something before it was never stored or is gone: that row, labelled `compaction`, is then the only record of what is missing, so keep it. It isn't always the history's first row, and turns it covers can still be there too. `bodies=False` leaves `data` out and reads no bodies, to walk a whole history's refs cheaply.
- **Filters:** `labels` and `kinds` keep only those rows; the others are neither counted against `limit` and `max_bytes` nor read. `limit` is 1–2000 (turn pages 1–500) and `max_bytes` 1 KiB–16 MiB; a row over 16 MiB comes with `data` `None`.
- **When the transcript changed** under a cursor, a read raises `api.TranscriptChanged` with `reason` (`replaced` after a `/clear`, `rewritten`, `diverged`; treat one you don't know as `replaced`) and `resume`, where to continue. When `resume` is `None`, read again from the start and drop what you had: the same turn ID can then be another turn. If you follow turns, a `diverged` with a `resume` means that a rewind took back turns you kept, or the end of one, or that a newer mv2 groups those rows into other turns. So after the update to plugin API 1.28, which joins the prompts Claude answered together into one turn, a cursor resting on the first of them gets `diverged` once, with a resume before that turn, and you read the turn again whole; a cursor made by this version on a turn still running isn't affected. The same one-time `diverged` comes for an older cursor that sat on a turn still running at the update, and after any later update that changes how mv2 reads Claude's rows. Turn cursors of a Claude conversation made from this version on are refused by an older mv2, so saved cursors don't carry across a downgrade. The last turn of `transcript_turns(before=error.resume)` still stands: drop the turns you kept after it (all of them when that page is empty), and go on with `after=error.resume`. Three changes aren't announced. Going on doesn't give a turn again that was still running when you read it, so read it again after its `turn.ended`. When a prompt is sent while a tool runs, the tool's late result can still change the turn before it, so read a turn again when you need it exactly as it is now. And after a "Summarize from here" right behind an earlier summary, a turn that was neither kept nor replaced can leave the history; `transcript().history_version` rises, but going on doesn't say so. `api.TranscriptUnavailable` says why it can't be read now; with `retry` true, try again soon, unless `in_turn` is true (1.27), which means the agent is in a turn that may last a long time, so wait for `turn.ended` instead of polling tightly. A conversation the version before this one stored, whose harness file is gone since, raises it with `state` `unavailable` and `retry` false until `mv2 update` converts it, or `mv2 migrate-transcripts --apply`, which `mv2 doctor` names; its reason says so, or says it can't be converted as it is; once a person repairs the older store, `mv2 migrate-transcripts --apply` converts it. Once converted, it reads from its start, so read it again after the next `mv2 update`, when your plugin's `mv.updated` step runs, or once `mv2 doctor` no longer names it. `transcript()` says the same without raising (1.19): `state` `unavailable` with `retry` true means it's unavailable only for now, as during a conversation switch, so try again soon rather than taking it as an empty history; `retry` false means it stays so until something changes.
- **Generations:** without `generation=`, every read is of the agent's current session, and a cursor from an earlier one raises `TranscriptChanged` (`replaced`, resuming at the current start). `info.earlier` lists the sessions it was on before (a `/clear`, a fresh start); `generation=TOKEN` reads one of those while it's `readable`, and only with its own cursors. Malformed generation syntax raises `api.Error`, including in `transcript()`. For a well-formed unknown or unreadable token, `transcript()` returns `state` (`unavailable`, or `error` for a provider error) and `reason`; row and turn reads raise `TranscriptUnavailable` with `retry=False`.
- Codex reads recorded rollout files. Ephemeral threads such as `/btw` have none and read as `unavailable`. Pi does not implement transcript reading.

#### Normalized transcripts

A harness with a normalizer can read an agent's conversation into the harness-neutral schema (`api.normalized`) and build a resumable native session in memory (1.27; both `observe`, needing `transcripts.read`). The design is [transcript-normalization](../design/transcript-normalization.md).

```python
import dataclasses

page = agent.normalized_transcript()
tip = page.transcript.tip                     # pin the end so a new turn starting mid-read won't refuse later pages
turns, lost = list(page.turns), list(page.lost)
while not page.at_end:
    page = agent.normalized_transcript(after=page.next, tip=tip)
    turns += page.turns
    lost += page.lost
whole = dataclasses.replace(
    page.transcript, turns=tuple(turns), lost=tuple(dict.fromkeys(lost)), partial=False)

target = mv.universe(root).harness("codex")
opts = target.normalization_options()         # read/write schema and catalog versions, or empty + reason
built = target.from_normalized(whole, model=None, cwd=None, settings=None)
built.native_id, built.files, built.lost      # api.NormalizedFile(path, content); writes nothing to disk
```

- **Reading** pages by whole turns with the `after`, `before`, `limit`, `tip` and `generation` arguments of `transcript_turns()` and `max_bytes` of `transcript_rows()`, raising `api.TranscriptChanged` or `api.TranscriptUnavailable` on the same conditions. A page always holds at least one turn, so a single large turn can exceed `max_bytes`. Pass `include_media=False` to drop media bytes and keep metadata only.
- **While the agent is in a turn:** a read of the current conversation with no explicit end (`before` and `tip` both omitted) is refused with `api.TranscriptUnavailable` (`retry=True`, `in_turn=True`), whatever `limit` is; wait for `turn.ended` (a plugin can subscribe to it) rather than polling tightly. To read a working agent's finished prefix, pass `before=` with the running turn's ID (or `tip=` with an earlier row ref). Finished earlier generations (`generation=`) are served even while the current conversation is in a turn.
- **Writing** (`from_normalized`) builds a new session in memory (generating a fresh `native_id` unless one is given) and returns `api.NormalizedFile(path, content)` entries whose paths are relative to the harness's home, along with `lost`. A `native_id` equal to the source transcript's `session_id` is refused, so a built session can't overwrite its source. Omitted `model` (subject to the person's model choices) defaults to the target harness's own launch default; `settings` is an optional mapping of target-harness-specific overrides in that harness's own keys (omitted keys default to its configuration); `cwd` (an absolute path) defaults to `transcript.cwd`; `home` (the destination harness home, resolved against the current directory if relative) defaults to this process's harness home. Pass `provenance=api.TargetProvenance(account=..., provider=..., model=...)` only for a verified destination identity.
- **`normalization_options()`** does not raise for a harness without a normalizer: it returns empty version tuples and a `reason`. `normalized_transcript()` and `from_normalized()` raise `api.TranscriptUnavailable` when the harness has no normalizer or does not support the transcript's schema or catalog version.

### Models

A harness's models and a check of a model and effort (1.13), observe and free of cost. The design is [transcript-protocols](../design/transcript-protocols.md#models).

```python
claude = mv.universe(root).harness("claude")  # .info is what mv.harness_info(root, "claude") gives
catalog = claude.models()                     # catalog.models: api.Model(id, name, aliases, efforts, ...)
check = claude.check("sonnet", effort="xhigh")
if not check.ok:
    print(check.reason)                       # "claude-sonnet-4-6 does not take effort xhigh"
```

- **The answer is for a launch from this process**: its provider (`catalog.provider`: first-party, Bedrock, Vertex, ...) decides the aliases and IDs.
- The catalog preserves mv2's table order even with `settings.models`, oldest first within each Claude Code family.
- **`check()`** gives the resolved ID as `model`, and as `effort` the one given; with none given and no model choices (below), the model's default from mv2's table, which is not proof of the effort the harness will use. An effort the model doesn't take is not ok, since Claude Code would silently use another.
- **`verified` false** means the model isn't in mv2's table (without model choices, `catalog.free_form` is true for Claude and Codex) and is taken unchecked; `reason` says so.
- **The person's model choices** affect both calls. With `settings.models`, `models()` gives only the listed choices and sets `free_form` to false. `check()` refuses any other model with a `reason`. It resolves allowed aliases to their table IDs. For a listed ID outside the table, `check()` reports `verified=False`. The catalog supplies the ID and any configured efforts. Empty `efforts` or `inputs` for that ID mean mv2 has no information about them. When the entry has an `efforts` list, an effort you give must be on it. When you leave the effort out, `check()` returns the entry's `default_effort`, which `run_once()` then uses, as `spawn` and `resume` do for an agent with no saved effort. Without one, it returns `effort=None` and the harness decides. `spawn`, `resume`, `run_once` and `from_normalized` (1.27) enforce the same list. It doesn't limit the person, so an agent can run a model or effort that `models()` leaves out. Use `check()` when validating a model in your plugin's settings.
- **`api.ModelsUnavailable`** comes from a harness without models (Pi for now), whose models can't be read, or whose `settings.models` can't be used. For a harness without models, catch it to offer a free-form model field. For unusable model choices, show its reason, which names the file to fix, rather than a way around it: a later `check()` or run still refuses.
- **Codex** and **Antigravity CLI** use their release's bundled model tables, with `source="table"` and `provider=None`. A check verifies the release's ID and effort, not account availability or custom-provider support. The release default may differ from your account's. Neither call reads login state, account caches or a running daemon.
- Treat a `source`, `provider`, input or effort you don't know as an opaque name: later minors may add them.

### Observed model

When `agent.usage()["state"]` is `"ok"`, its `value` says which model and effort the agent's session used for its latest turn (1.19), the reading the Model column shows while the agent runs:

- **`model`, `effort`:** what the main conversation's latest recorded turn used, spelled as the harness recorded it. Subagent and side-thread turns don't count. It's the latest turn, not the current setting: after `/model` they change with the next recorded turn.
- **`observed_at`:** when that turn was recorded.
- **This launch only:** a turn from before the current launch doesn't count, so while this launch has no observation yet, all three are `None`. They are also `None` while Codex is still verifying a large rollout. A stopped agent's current launch may still give its last turn; the Model column uses it only while the agent runs.
- **Each on its own:** in an observation the harness admits, `model` or `effort` may be `None` when it wasn't recorded, without clearing the other or `observed_at`. A turn missing a field its harness requires gives no observation at all, so all three are `None`: Codex's turn context always names its model, so one without a readable model counts as damaged, and its effort and time aren't used. Nothing fills them in, neither a table default nor the launch's value; the agent's recorded `model` and `effort` are then the best guess.
- **Not adjustable:** a `mv.usage.adjust` function's changes to these three, and to the measured `native_session_id` they belong to, are dropped, as with `context`: they're what the harness recorded. Its changes to the token counts still apply.
- **In tests:** `ClaudeRows.response(model=..., per_turn_effort=...)` sets the model and effort a fake Claude reply records (`effort=` writes the older field Claude falls back to; each is left out unless given, and `None` writes `null`, Claude's "no effort").

### One-shot runs

One model reply to a context you supply, with no tools and nothing saved (1.14; `spend`, needs `models.FAMILY`). Claude and Codex run it; Antigravity CLI, Pi and custom harnesses report it unavailable. The design is [transcript-protocols](../design/transcript-protocols.md#the-one-shot-run).

```python
claude = mv.universe(root).harness("claude")
options = claude.run_options()                # observe: .supported, .reason, .images, .formats, .transport_retries
reply = claude.run_once(
    [*rows, api.Message("user", [api.TextBlock("Here is the change"), api.ImageBlock("image/png", data)]),
     api.Message("assistant", [api.TextBlock("Understood")])],
    prompt="Summarise the conversation so far",  # required: the final user message
    system=SYSTEM_PROMPT,                     # required: replaces the harness's own system prompt ("" for none)
    model="haiku", effort="low",              # model required; effort optional
    agent=agent,                              # optional: run with this agent's recorded storage (its login)
    transport_retries=3, timeout=600, cancel=event)
reply.text, reply.model, reply.usage, reply.cost_usd, reply.stop, reply.lost
```

- **Codex:** requires a known model, ChatGPT file login and a matching private server greeting; see [Codex private runs](../use/harnesses.md#codexs-questions-and-one-shot-runs). Retry control is unavailable, so omit `transport_retries`. Pass `session_meta` and `turn_context` rows with history to preserve verified same-model encrypted reasoning. Unknown login or model provenance drops optional reasoning and reports it in `reply.lost`; opaque compaction without verified provenance is unavailable.
- **`reply.usage`** counts tokens under `input`, `output`, `cache_read` and `cache_write`, where the harness reports them; `reply.cost_usd` is the harness's own figure.
- **Messages:** an `api.Row` is passed as stored, the native passthrough: it must be this harness's format (`options.formats`) and carry its body (a row read with `bodies=False` is refused). An `api.Message("user" or "assistant", blocks)` is built by the harness from `api.TextBlock(text)` and, in user messages, `api.ImageBlock(media_type, data)` (PNG, JPEG, GIF or WebP, at most 5 MB). An `api.normalized.Turn` (1.27) is converted by the harness when `api.normalized.SCHEMA_VERSION` is in `options.normalized_schemas` (`options.normalized_media` says whether media in normalized turns is kept). Messages, when there are any, end with the model's, since `prompt` is the next user message; with none, the prompt runs alone. For Claude, a normalized turn at the end may also have ended in an interruption or a tool's result. What the harness can't carry is listed in `reply.lost`.
- **Checked before anything is sent:** the arguments (`prompt`, `system` and `model` are required; messages may be empty), the messages, the model and effort (`check()`'s rules), access and permission. A refusal is `api.Error`, or `api.RunError` with kind `invalid_request` or `unavailable`, and nothing is spent.
- **`agent=`:** an agent of this universe running this harness. The run uses its recorded storage, so its login and settings; without a record it is refused ("resume it once"), except inside that agent's own session. A relative storage variable (`CLAUDE_CONFIG_DIR=relative`) is made absolute where it was set: the agent's recorded workspace, or this process's directory without `agent=`. Provider routing (Bedrock, Vertex and the like) comes from this process and the harness's settings, not the agent. An agent removed or replaced before its run starts is `api.AgentGone`, and nothing runs: the run uses the storage of the very folder it checked.
- **`api.RunError`** has `kind`: `rate_limit` (retry after a while), `usage_limit` (the account's limit: stop), `refused`, `too_long` (the context doesn't fit, or is over 32 MiB; don't retry), `invalid_request`, `timeout`, `cancelled` (with `confirmed` false when the stop couldn't be proved), `unavailable` or `failed`. Treat a kind you don't know as `failed`. `retry_after` is seconds when the harness says. The message has the harness's own error text, never your messages or the reply.
- **`cancel`**, a `threading.Event`, stops the run from another thread. `run_once` is safe from several threads at once and installs no signal handlers. Call it from a helper action, a service thread or the plugin host, not from a column, panel or settings check, which run as `observe` under a 2-second budget.
- **`run_options()` takes a moment too:** it's `observe`, but its first call in a process may start the harness to read its version (Claude: `claude --version`, up to 10 seconds, then remembered per executable). Like `run_once()`, call it from a command, a helper action or a service thread, not from capability, usage, column, panel, settings-check or doctor code, where it would run past the 2-second budget and come back as "could not answer".
- **`run_options().supported` covers where runs live too:** a run works in any universe, one made in the home folder included, but where the run's own folder (`~/.multiverse/runs/PLUGIN/...`) would lie inside an agent's folder or under any universe's `state/`, `subverses/` or `trash/`, through a link too, `run_options()` says it isn't supported, with the same reason `run_once()` raises as `unavailable`.
- **What still loads:** your own Claude settings, so their enabled plugins' hooks, but no MCP servers, CLAUDE.md files or auto memory. The model gets no tools.
- **Records:** each run's metadata (time, harness, model, agent, input, output and cache read and write tokens, cost, duration, outcome), never its content, goes to `state/plugins/NAME/runs.jsonl` in the run's universe. `mv2 plugins info NAME` shows the last day's runs and cost.

### Harness commands

```python
agent = mv.universe(universe).agent("worker")
listed = agent.slash_commands()                 # observe: .state, .reason, .commands
result = agent.slash("compact", timeout=60)     # act: runs /compact once the agent is idle
if result.state == "queued":                    # the wait ended first: it may still run
    later = agent.slash_result(result.id)
agent.resume(model="sonnet", effort="high")     # an agent's own model and effort: /model is the person's
```

- **The command** is named without its slash, and `args` is the rest of the line as a person would type it. It joins the harness's own queue, after anything queued before it, and runs once the agent is idle, never mid-turn.
- **`CommandResult`:** `state` is `ran`, `queued`, `refused`, `failed` or `lost` (the agent stopped before it ran); treat one you don't know like `failed`. `output` is what it printed (at most 64 KiB), `prompted` says it became a prompt (its answer is the agent's next turn), `changed` names what mv2 recorded because of it (`session` after `/clear`, `model`, `effort`), `saved_default` says it was also saved as the person's own default, and `reason` says why it didn't run or, for one that ran, why its output isn't available.
- **Waiting:** `slash()` waits up to `timeout` seconds. When the wait ends first, or with `wait=False`, the command stays queued and may still run: read it later with `slash_result(id)`, and never run it again.
- **Refused before anything reaches the harness:** commands mv2 manages (`exit`, `quit`, `resume`, `login`, `logout`, Claude's `restart`, `/plugin` changes to mv2's own plugin, `/multiverse`), a bare command that only opens a screen (`/model` alone), a name the harness doesn't list, and any command to a focused agent: a plugin counts as not the person there. `slash_commands()` says which are refused and why.
- **Settings:** a command with `changes_settings` (Claude's `/model`, `/effort`, ...) also saves the person's own Claude defaults, so it runs only when the person runs it. A plugin's is refused; change an agent's own model or effort with `agent.resume(model=, effort=)` instead. `effort="default"` clears the agent's saved effort. A model change without an effort drops an incompatible saved level and reports it.
- **Where:** Claude agents launched with mv2's bridge. Codex and Pi say unavailable. Call `slash()` from a command, a helper action or a service thread; it's `act`, so column, panel and settings-check code can't call it.

### Waiting prompts

```python
agent = mv.universe(universe).agent("worker")
waiting = agent.waiting_prompts()               # observe: .state, .coverage, .reason, .prompts
for prompt in waiting.prompts:                  # kind: permission, question, plan, form
    if prompt.kind == "permission" and prompt.answerable:
        result = agent.answer_prompt(prompt.id, choice="allow")
    elif prompt.kind == "question" and prompt.answerable:
        first = prompt.questions[0]
        result = agent.answer_prompt(prompt.id, answers={first.id: first.options[0][0]})
if result.state == "submitted":                 # the wait ended first: it may still take
    later = agent.prompt_result(prompt.id)
```

- **Which prompts:** permissions, blocking questions, plans and forms require an open prompt and an agent whose status is `waiting`. Codex's retained asynchronous questions can be listed and answered regardless of status. `PromptList.state` is `ok`, `unavailable` (a harness or launch that can't show them) or `refused` (such as a read from an agent's shell), with `reason`. A later question, a new launch or a switched conversation never matches an earlier `id`.
- **`WaitingPrompt`:** `summary` is one line (the command, the file, the first question). `display` (1.21) shows it the same way for every harness: `title`, one short line saying what is asked (`Run a command`, `Edit a file`, `Answer 2 questions`, `Approve the plan`, `Fill in a form`); `subject`, its main argument or `None` (the command line, the file, the server and tool); `lines`, up to 8 more (a command's purpose, the files a change touches, a form's message). `request` (1.25) is what a permission would allow, the same shape for every harness, or `None`: `command` (the whole line) and `cwd`; `changes`, one `PromptChange` per change, in order, several of which can name one file (`path`, `action`: write, edit, delete or move; a write's whole `content`, an edit's `old` and `new` with `all`, or a `diff`; a move's `to`); `url`, whole; `server` and `tool` of an MCP tool; `input`, any other tool's input. A text is at most 64 KiB and the whole request 256 KiB; `cut` names each field that was cut (`changes[0].content`) with its whole length in characters. When the harness can't give the request whole enough to fit, or gives one core can't accept, `request` is only `cut` with `$`, the whole request, as its key: `{"$": N}`, its length in characters, or `None` when unknown. `detail` is the harness's own, with no stable keys across harnesses, at most 64 KiB: read `display`, `request`, `tool`, `choices` and `questions` instead, unless you know that harness. `request` and `detail` need `transcripts.read` (1.25): without it they are `None` and empty. `choices` are the decisions in the harness's order; `questions` are a question's or a form's fields, keyed by `id` in `answers`. `requires_waiting` (1.18) defaults to true; only a retained question the agent asked without stopping sets it false.
- **`PromptChoice`:** `id` is what an answer names, `label` its full wording. `meaning` (1.21) is what it does, the same for every harness, and `short` its short label:

  | `meaning` | `short` | It |
  | --- | --- | --- |
  | `allow` | Allow once | allows this request, remembering nothing |
  | `allow_session` | Allow for session | allows it, and the same for the rest of the session |
  | `allow_always` | Allow always | allows it and saves a rule (`saves_rule`) |
  | `deny` | Deny | refuses it; the agent carries on |
  | `deny_always` | Deny always | refuses it and saves a rule (`saves_rule`) |
  | `stop` | Stop | refuses it and stops the turn |
  | `dismiss` | Dismiss | closes a request without an answer |
  | `approve_plan` | Approve plan | approves the plan |
  | `keep_planning` | Keep planning | refuses the plan, with the message |
  | `other` | its own | none of these; `saves_rule` says whether it saves a rule |

  Two choices can share a meaning (two session-wide suggestions, say); their labels tell them apart. A harness that doesn't map its choices yet leaves both `None`: go by `label` then. One with `answerable` false says where to answer it in `reason`. `coverage` is `unknown`, with a reason, when mv2 cannot establish a complete list.
- **The answer:** a permission's `choice` (with `message` where it `takes_message`), or `answers` mapping each required question's `id` to one of its labels, typed text where `free_text`, or a list of labels where `multiple`, and `notes` mapping a question that `takes_note` (Codex) to a note sent with its label. It's sent once: anything else, a second answer, or a choice that `saves_rule` to the person's settings, comes back `refused` and sends nothing. A secret question's answer and note are never recorded, logged or shown back. From 1.21 mv2 keeps the rest of the answer it sends, notes and message included, in the agent's folder, never in the event journal; see `answer` below.
- **`PromptResult`:** `state` is `answered` (it took; `saved_rule`), `sent_first` (mv2's answer reached the harness first while the prompt was open and nothing contradicts it, but the harness doesn't confirm it took it, as with Codex; count it as success, and never answer again), `person` (it was answered in its terminal first: by the person, or, for a Codex question marked not blocking, possibly by the terminal itself after its countdown; `person_answer` is that answer in the same shape as `answer`, below: from 1.21 its `choice` is `{id, label, short}`, and from 1.22 `{id, label, short, meaning}`; notes are in `notes`, and a `message` comes only with a choice that takes one. Where none of the prompt's choices did what the person did, as with Claude's plain No, which stops the turn, the choice is the harness's own: an `id` the prompt didn't list, its own `label`, the `meaning` of what it did, and its short label: core's for that meaning, such as `Stop`, or for `other` the harness's own; it never carries a `message`; at most 64 KiB, never a secret answer, and only with `transcripts.read`), `gone` (the prompt closed another way), `submitted` (the wait ended first: read it later with `prompt_result(id)`, never answer again), `unknown` (sent, and which answer took can't be told) or `refused`; treat one you don't know like `unknown`. Every state but `answered` says why in `reason`: as a fact where mv2 knows it, as possibilities where it doesn't, always keeping "nothing was sent" apart from "sent, possibly taken". `cause` names a known one for code (`person`, `choice_pending` when the terminal choice is still being recorded and the result can be read again, `replaced`, whose `reason` names the prompt the agent waits on now, `interrupted`, `turn_ended`, `stopped`, `switched`, or a refusal's: `already_answered`, `not_offered`, `person_only`, `missing_answer`, `agent_caller`, ...); it's an open set, and `None` when the cause is unknown.
- **Who answered, and what (1.21):** `by` says whose answer the state describes, with `agents.read` (on every route, `answer_prompt`'s result included): `{"kind": "person"}` (answered in the terminal), `{"kind": "mv2"}` (`mv2 answer` or the dashboard: the person through mv2) or `{"kind": "plugin", "name": NAME}`. It is `None` for `gone`, `refused` and `unknown`, where no answer is known to have taken. `answer` is that answer in full, and needs `transcripts.read` too, since answers are conversation content: `choice` (`{id, label, short, meaning}`, `meaning` from 1.22), the `message` sent with it, `answers` (`{question id: [labels]}`), `typed` (`{question id: [text]}`), `notes` (`{question id: text}`) and `truncated`. A secret question's entry is `{"secret": true}` in place of its answer, which mv2 never keeps. mv2 keeps the answer it sends in the agent's folder before sending it, never in the event journal, and names it as given only once it was handed to the harness. A prompt whose choices and questions alone would overfill that record is refused with cause `too_large`, and nothing is sent; for a person's answer `answer` equals `person_answer`. An offered choice's `meaning` and `short` are the ones the prompt listed for it, so either may be `null`, as in `PromptChoice`; a harness's own choice always has a `meaning`. A result mv2 kept before 1.22 gives an offered choice `meaning` `null`. For a terminal pick, `prompt_result(id)` uses the choice and offered schema proved by the harness, even when mv2 sent no answer and the agent has stopped. If the harness can only tell that the person answered, there is no choice. A result with `state: person` and `cause: choice_pending` identifies the terminal answerer while the harness is recording the choice. Read `prompt_result(id)` again for the choice or for a reason it could not be read.
- **Who:** a plugin and the person. An agent can't read or answer them. A focused agent can still be answered: answering is attention to it.
- **Asynchronous answers** (1.18): a Codex `request_user_input_async` answer uses `prompts.answer`, not `messages.send`. mv2 submits ordinary native input containing the exact original question ID and answer. A terminal skip is not observable and does not prevent submission. Accepted or queued input is `submitted`; a matching client message ID in the conversation confirms `answered`, with a reason describing that delivery. This does not prove the card was open or that the agent acted on it. An uncertain send is `unknown` and is never repeated. Caller attribution stays in mv2's audit record; the message uses Codex's native answer format.
- **Where:** Claude agents launched with mv2's bridge, on a checked Claude Code version, and Codex agents on mv2's verified bridge, on [matching checked CLI and app-server releases](../reference/compatibility.md#checked-harness-versions). Pi says unavailable. Answering is `act`, so call it from a command, a helper action or a service thread.

### Permissions

| Permission | Checked | Where |
| --- | --- | --- |
| `agents.read` | By the API | `agents`, `agent`, `agent_by_id`, `reload`, `terminal`, `usage`, `capabilities`, `doctor`, `agent_at`, `current_agent`; without it a panel's `context.agents` is empty |
| `agents.control` | By the API | `spawn`, `resume`, `kill`, `slash` (1.16), `rename`, `retire`, `unretire` (1.26) |
| `prompts.answer` | By the API (1.17) | `answer_prompt`: approving an agent's commands and answering its questions, with your authority. It needs `act`. From 1.25 `act` carries it, but only where a person chose `act` for the plugin in that universe (`plugins.json` `answering`, which names its universe, so a copied one counts nowhere): a grant made before 1.25, an agent's, or none, doesn't cover it, and `answer_prompt` raises `api.AccessDenied` with the command a person runs. A manifest that lists it in `permissions` needs no such step, because `mv2 plugins enable` showed it |
| `messages.send`, `messages.ask`, `messages.read` | By the API | `send`; `ask`; `inbox` and `history` |
| `transcripts.read` | By the API | The transcript reads (1.13); a waiting prompt's `request` and `detail` (1.25); normalized transcript reads, `harness.normalization_options()` and `harness.from_normalized()` (1.27) |
| `universe.write` | By the API | `refresh(apply=True)`, `subverse(...)` (1.24) |
| `harness.claude`, `harness.codex`, `harness.pi`, `harness.agy` | By the manifest | A `harnesses` entry for that family (`dir` for `claude` and `agy`, `extension` for `pi`); `mv.launch.contribute(family, ...)`, when the manifest names any harness and says `"api": "1.23"` or newer |
| `process.spawn` | By the manifest | A Codex entry's local MCP server; otherwise declared only |
| `models.HARNESS` | By the API (1.14) | A harness's `run_once()`: spending that harness's model tokens (`models.claude`) |
| `network.listen` | Declared only | Listening for connections |

A checked call that the manifest didn't ask for raises `api.Error`. Declared-only permissions tell the person turning the plugin on what it does, and a reviewer can hold the plugin to them. None of this is a sandbox. A plugin's code runs with the user's permissions.

### Versions

mv2 loads a plugin when the major version of its `api` is mv2's (`api.VERSION`) and its minor version is no higher. Otherwise the plugin is `incompatible`, and the reason says whether to update mv2 or the plugin. A plugin that needs the number reads `api.VERSION`; `multiverse.plugins.loader.API_VERSION` holds the same value but isn't part of the API. `mv2 plugins new` writes this mv2's version.

A minor version only adds things. Changing or removing anything needs a new major version, except for changes the user decided, which the [design](../design/plugins.md#versioning) lists. 1.23 makes five, all to [launch additions](#launch-additions): a plugin that is on and can't be in a launch refuses it (before, it was left out), two plugins that disagree refuse it, a list mv2 doesn't know how to join must be equal, more variables are protected, and what plugins add is checked and limited in size, for each plugin and for all together. 1.25 makes one: a waiting prompt's `detail` needs `transcripts.read`, where `agents.read` gave it before, since it holds what the agent's tool call says. The rule covers the public names of `multiverse.plugins.api`, `multiverse.plugins.ui` and `multiverse.plugins.testing`, what `multiverse.plugins.dashboard_testing` documents, the manifest, `plugins.json`, settings files, status-item files, the event record and `python -m multiverse.plugins run`. It doesn't cover names starting with `_`, a result's `record`, or anything else in `multiverse`. `api.normalized` follows versions of its own, `SCHEMA_VERSION` and `CATALOG_VERSION`: a shape may change when one of them rises, which a minor version may do. Check `page.schema_version` and `page.catalog_version` before you rely on a shape, and expect entry kinds and tools you don't know.

## Python packages

A plugin that needs packages mv2 doesn't have names them in a requirements file, with `"python": {"requirements": "requirements.txt"}` in `plugin.json` (1.20). Write the file with `uv pip compile --generate-hashes requirements.in -o requirements.txt`, so it lists every package, those it needs included, each:

- pinned to one version with `==`, and
- followed by the `--hash=sha256:` of every file it may install.

A package without a version or a hash, a range such as `>=`, a wildcard such as `==1.*`, a second clause, extras such as `pkg[extra]`, or an installer option such as `-r` or `--index-url` makes the manifest unusable, and `mv2 plugins check` says which line. An environment marker such as `; python_version < "3.12"` is kept, and the installer decides it. A marker may hold only marker variables, comparisons, quoted values, `and`, `or`, `not in` and parentheses, so no installer option can hide in one.

- **Only with the person's yes.** Installing a package runs none of its code, since mv2 takes only wheels, but the plugin imports it, so its code runs inside mv2 with the plugin's own trust. `mv2 plugins enable NAME` lists the packages and asks before it installs them, and `mv2 plugins packages NAME` shows them and asks the same. The yes is for the list shown: if the file changes before the install, nothing installs. `--install-packages` says yes without asking. An agent can't say yes, and listing, loading or refreshing never installs anything.
- **Where they go.** Into a folder of the plugin's own under `~/.multiverse/plugin-packages/`, never into mv2's environment, which `mv2 update` would empty. The folder's name comes from the plugin's name, its requirements file and the Python that runs mv2. So changing the list, or running mv2 on another Python, needs the person's yes again.
- **What it imports.** When the plugin loads, its folder goes on the import path after mv2's own packages, so mv2's always win. A package mv2 already has at the same version is left out of the folder and mv2's copy is used; a list that is all such packages needs no yes, since nothing installs. At another version, the install is refused. Each load checks this again, against mv2's packages as they are then, the packages left out included, and so do `mv2 plugins`, `info`, the Plugins screen and `mv2 doctor`, without loading the plugin. When a package left out as mv2's has changed in mv2, `mv2 plugins packages NAME` installs the list again. Plugins share one Python process: when two plugins that are on hold one package at two versions, `mv2 plugins`, `info` and `mv2 doctor` name it for both, and whichever loads second fails and names the first. A plugin whose list moved to a new version of a package this process already loaded for it fails to load until that process restarts.
- **When they're missing.** A plugin that is on but whose packages aren't installed fails to load, saying `run mv2 plugins packages NAME to review and install them`. `mv2 plugins` and `mv2 doctor` show it.
- **When an install fails.** For example, the network, a hash that doesn't match or a package without a wheel. Nothing is left behind, and the installer's last lines say why. `enable` leaves a plugin that was off off, and one already on stays on but can't load until they install, which it says. mv2 uses `uv` when it is on `PATH`, otherwise this Python's `pip`, with their own index settings.
- **Disabling.** Disabling keeps the folder, ready for when the plugin is turned on again. A folder no process has used for 14 days is removed at the next install.

## Secrets

API keys and tokens never belong in a plugin's settings, which are plain JSON in the universe. Declare each in `plugin.json` instead (1.20):

```json
"secrets": {"api_key": {"label": "API key", "help": "From your provider's console.", "required": true}}
```

- **The key** is lowercase letters, digits and `_`, starting with a letter. **The label** is what the person sees, at most 60 characters, and **help** one line. **required** is `false` unless you say so.
- **Reading one.** `mv.universe(root).secret("api_key")` returns the value set for that universe, or its nearest parent's. Only your plugin reads its own, only for keys it declares, and only while it is on and trusted there: another plugin, or yours where it is off, gets `api.Error`. Not set: `api.SecretMissing`, whose message says how to set it.
- **A required one missing** makes your plugin unusable in that universe, like settings that can't be used, with `NAME needs its LABEL: set it with mv2 plugins secret NAME KEY, or with Enter on the Plugins screen`. It still loads, so its screens work.
- **Where the person sets them.** `mv2 plugins secret NAME KEY` from a hidden prompt or stdin, or the Plugins screen. Never as an argument, and never by an agent. mv2 keeps them in the system keychain, or a file only the user can read where there's no keychain. They are never in the universe, a settings file, a log or an agent's environment.
- **Your part.** Never log a secret, put it in an error, a record or a settings file, or hand it to an agent. Read it when you need it, rather than keeping it in a module variable.
- **Changes from elsewhere.** A secret set or cleared by any process changes what every listing says, here and in subverses that read it. `plugins.secrets_stamp()` changes with it, for a screen to watch; it never holds a value.
- **In tests,** `PluginTestCase` keeps secrets in a file in the test's own home, never the keychain: set one with `tool.run(root, plugin_action="secret", name=NAME, level=KEY, secret_value=VALUE)`.

## Settings

A manifest's `"settings": {"version": 1, "schema": "settings.schema.json", "defaults": "defaults/settings.json"}` describes its settings file. `defaults` is what `mv2 plugins enable` writes to `plugin-settings/NAME.json` when the universe has none. The defaults file holds `"schema"` equal to `version`.

`schema` is a JSON Schema for the rest of the file, using only `type`, `enum`, `const`, `properties`, `required`, `additionalProperties`, `items`, `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `minLength`, `maxLength`, `pattern`, `minItems`, `maxItems`, `title`, `description` and `default`. A schema with any other keyword is refused, so no check you rely on is skipped.

```python
values, problem = mv.settings.read(universe)   # {} and the reason when they can't be used
mv.settings.edit({"quiet_seconds": 60, "notify.done": api.DELETE}, universe)

@mv.settings.check
def check(settings):                            # or check(settings, universe_directory)
    if settings.get("quiet_seconds", 0) > 3600:
        raise ValueError("quiet_seconds is at most 3600")
```

- `read` gives the file as written, or the defaults while there is no file. Keys a person removed aren't filled in, so merge your own defaults, as notifier does.
- `edit` changes only the named keys (dotted paths). It writes nothing unless the whole result passes the schema and your check.
- Settings that fail the schema or your check make the plugin act as off in that universe. Its command still runs, after a line saying why.
- **Notes (1.15):** a check that returns a list of strings passes and reports them, for something worth saying that isn't a refusal, such as a key you ignore. `mv2 plugins info` and `mv2 plugins settings` show up to 20 notes, keeping each full first line so a long diagnostic retains the settings path needed to fix it. `mv2 doctor` names each as a problem, with the settings file, so it exits 1 until the cause is fixed. Don't report the same thing from your own doctor check too. A check that raises still refuses.
- Configure on `P` builds fields from the schema for strings, numbers, booleans and enums. `mv.dashboard.settings(fields=[...])` chooses and labels them with `api.Field(path, label, kind="text", options=(), placeholder="", help="")`, where `kind` is `text`, `int`, `float`, `bool` or `choice`.
- `screen="screens:Settings"` names your own screen, built on `multiverse.plugins.ui.FieldScreen`. That module's docstring lists what it promises.

```python
@mv.settings.migrate
def upgrade(data, source):
    if source == "legacy":                      # the file settings.legacy names
        return {"schema": 2, "greeting": data.get("text", "hello")}, data.get("enabled")
    return {**data, "schema": 2}                # source is the older settings version
```

- When the shape changes, raise `settings.version` and register `migrate`. A file with an older `schema` can't be used until `mv2 plugins migrate --apply` converts it.
- `settings.legacy` names a file at a universe's root that the plugin used before it was a plugin, such as compaction's `compaction.json`. It is converted before the next `mv2` command in that universe (`init`, `update` and `plugins` excepted) or helper action, or by `mv2 plugins migrate --apply`. Returning `(settings, on)` also sets the plugin's switch in `plugins.json`.
- A converted legacy file goes to the universe's trash. A conversion that fails leaves every file as it was.

## Events and the host

```python
# plugin.json: "extends": ["events"], "events": ["agent.status"]
@mv.events.on("agent.status")
def waiting(event):
    if event.data.get("to") == "waiting" and event.age < 300:
        mv.log(f"{event.agent['name']} needs you", event.universe)
```

A handler runs in the plugin host, in the plugin's own worker process, for every universe in the tree where the plugin is on. An `api.Event` has `type`, `seq`, `at`, `universe`, `agent` (`{"id", "name"}` or `None`), `launch`, `data` and `age`, the seconds since it happened.

Core records `agent.created`, `agent.launched`, `agent.ready`, `agent.status` (`data`: `from`, `to`), `agent.exited` (`state`, `exit_code`, `reason`), `agent.killed`, `agent.reported` (`phase`, `summary`), `agent.session` (`from`, `to`, `reason`, after a native session change), `agent.command` (`command`, `state`, `caller`, for a harness command, 1.16; never its arguments or output), `agent.moved`, `agent.removed`, and (1.26) `agent.renamed` (`old`, `new`), `agent.retired` (`successor`: `{id, name}` or `None`), `agent.successor` (`successor`, one assigned, changed or cleared later) and `agent.unretired`, `message.saved`, `message.delivered`, `message.failed`, `message.read`, `universe.created`, `refresh.applied`, and, for waiting prompts (1.21), `prompt.opened` (`id`, `kind`, `requires_waiting`), `prompt.closed` (`id`, `kind`, `state`, `cause`) and `agent.prompt` (`id`, `kind`, `tool`, `caller`, `state`, `cause`: an answer mv2 sent changed outcome; `outcome` is the same as `state`, kept until 2.0), and for turns (1.21) `turn.started` (`turn`, `kind`, `ref`, `generation`, `resolved`, `source`, `message`, `first_task`), `turn.joined` (`turn`, `ref`, `generation`, `resolved`, `source`, `message`) and `turn.ended` (`turn`, `kind`, `ref`, `generation`, `resolved`, `state`: `finished`, `interrupted`, `error` or `unknown`). The [design](../design/plugins.md#seeing-lifecycle-events-from-any-process) lists each one's `data`. Message text is never recorded, nor a prompt's text, choices or answers.

Key your own records by agent ID, which never changes (1.26): a name can. A record you keep by name has to follow `agent.renamed` itself, because core never rewrites a plugin's records.

### Whether a message arrived

`agent.message(id)["outcome"]` (1.23) is `{"state", "at"}`: what mv2's saved records say became of a message. It is the same for every harness, and for a message you didn't send. It needs `messages.read`, and `at` is the time when mv2 knows it.

| `state` | Meaning |
| --- | --- |
| `confirmed` | Seen in the agent's conversation. Proof counts even if the message was dismissed or a later try failed |
| `waiting` | Not seen in the conversation, but an unread copy is in the agent's inbox. It may still arrive in the conversation too |
| `read` | Not seen in the conversation, but the agent read its copy in the inbox |
| `inbox` | Sent to the inbox only |
| `dismissed` | Someone closed it without proof. It may have arrived |
| `failed` | Definitely not delivered, and no copy is waiting in the agent's inbox |
| `unknown` | mv2 can't tell. Never take it as not delivered |

Only a `failed` message may be sent again: in every other state the agent has it, or may have it. When `send()` raises after mv2 saved the message, the error's `message_id` is its ID, so you can ask the same way.

Treat a state you don't know as `unknown`. The call reads only what is saved, so it can be behind. `mv2 deliver AGENT --check` looks for new proof, and the `message.delivered` and `message.failed` events tell you when the records change.

**Following turns.** `turn.started` and `turn.joined` say which input started or joined a turn: `source` `person` (typed in the terminal), `mv2` (an input from mv2, including the launch task; for a message, `message` is its ID and `agent.message(id)` gives its sender) or `harness` (anything else). `turn.ended` says how it ended, so no plugin matches a harness's interruption text. `ref` and `generation` are the row's cursor for the transcript API (`transcripts.read`). In events recorded before API 1.23, a Codex `ref` names the row right after the input's own. `resolved` is true when `turn`, `ref` and `generation` were proved, and false, with them `None`, when they couldn't be; the event is published in its place either way, never dropped. The plugin host proves them, off the agent's own report path, so an `agent.status` event can reach the journal a moment after the agent's status changed. In the journal, a turn's end comes before the following status event to `idle` when mv2 has already seen the end. A join or end can come without its start, and a turn can end again later. When the agent takes in several queued inputs at once, each gets its own event, with its own `ref` and, for an mv2 message, its own `message`. Where the transcript groups them into one turn, as Claude's does for the prompts it answers together (1.28), the first gets `turn.started` and each later one `turn.joined`, and the turn's end says how they all went. Where it doesn't, each gets its own `turn.started`, and each of those turns but the last ends `finished` before the next input's start, with no reply of its own: an earlier turn's `finished` doesn't mean its input was answered; the reply to them all is in the last turn, and that turn's end says how it went. When `turn` is known, keep its last end. A command run while a prompt turn runs, such as an agent's `/multiverse inbox`, is a turn of its own, `kind` `command`, with its own start and end inside the prompt turn, so two turns can be open at once: match each end to its start by `turn`. The prompt turn ends only with its own end. The events never carry text: read it through the transcript API.

**Following prompts.** Subscribe to `prompt.*`, and to `agent.prompt` to follow an answer's outcome, instead of calling `waiting_prompts()` on every `agent.status` change or on a timer. Every harness that lists prompts records them the same way. Then:

- Dedupe by `id`, the prompt's ID that `waiting_prompts()` lists and `prompt_result()` takes. Each prompt opens once and closes once, but an event can arrive twice.
- On start, and after an `events.gap`, read `waiting_prompts()` once per agent: events carry it from there.
- A prompt that makes the agent wait closes before the `agent.status` change that ends the wait, whenever mv2 can see it end by then, so an agent leaving `waiting` normally has no listed prompt of that wait still open. The exception is a prompt that ended where mv2 can't see it, such as one another client of the harness answered: it closes when the harness reports that, after the status change. Its open can come either side of the change to `waiting`: never assume a `waiting` agent has its prompt yet. A question asked without stopping (`requires_waiting` false) has no order against `agent.status`.
- A `prompt.closed` whose `state` is `submitted` or `sent_first` is an answer mv2 sent that's still settling: each later change comes as `agent.prompt`, and `prompt_result(id)` stays the authority.

`mv.events.emit("KIND", data, universe=None, agent=None)` records `my-plugin.KIND` for any plugin that subscribes. A handler whose events were pruned before it read them gets one `events.gap` event, with `missed`, `from` and `to`.

- **Recording.** A universe records a type only while a plugin that is on there subscribes to it, however the plugin was found: the universe's `state/plugins/registry.json` keeps each such plugin's event types, so an agent's process records them even when it can't find the plugin itself. A plugin's types are those of the files that run: a plugin run at approved content (a trusted universe plugin, one `mv2 plugins install` placed, a recorded folder) has its approved copy's types, so an edit's new types count once it's approved; any other has its manifest's as the process finds it now, so a type it starts or stops following counts at once, with no listing. The record answers only for a plugin found where the process can't look (an agent's own `MV2_PLUGIN_PATH`); a plugin of a shared source that's gone gets no events. A plugin pinned before mv2 kept the approved types with the pin has its events journaled by its manifest's and its record's types, more rather than fewer, until your next `mv2 plugins` listing proves and keeps its approved types; the host delivers only what the verified plugin follows. Events in an agent's ordered record make one attempt to take the journal lock. If the lock is busy, those events stay in the ordered record. These include prompt and turn events and any status or lifecycle events queued behind them. The plugin host retries them in order even if the agent reports nothing else. Each keeps its original time, which for `agent.status` is when mv2 saw the change. An event recorded directly waits up to 0.2 s for the journal. If it is still busy, the event goes to a spill file of the recording process's own, and the next writer, or the plugin host's next poll, merges it in before anything newer, so nothing is dropped. Spilled events from all processes are merged in the order they were recorded (by `at`), each process's in its own order, and a spill file that can't be read yet, or that its process is still writing, holds back the events recorded after it rather than being passed; a recorder merges only a little, from one spill file, before its own event, and the plugin host's poll merges the rest, including any row a cut-off merge may already have added. A spilled event keeps its `at` and gets its `seq` when merged, so a plugin turned on meanwhile can receive an event dated a moment before it was turned on. If another reader holds its spill file, the process writes to a new spill file that merges after the first. If mv2 cannot write an event, it tries to log the drop in `state/plugins/events.log`. Events are at most 16 KiB, and larger `data` becomes `{"truncated": true, "bytes": N}`.
- **At least once, in order.** The plugin's cursor, `state/plugins/NAME/events.cursor`, moves past an event once every matching handler finished it, raised (recorded, not retried) or was given up on. After a host restart, an event can arrive again. Make handlers idempotent, and skip old events by `event.age`.
- **Time.** A handler has 60 s per event. A handler that runs out of time holds up only itself, and its siblings go on, however far ahead they get. A call counts one try when it runs out of time, and one more for every further 60 s it keeps running. After 3 tries, the handler is given up on for that event, and its next events get calls of their own. A call that ran out of time but then returns counts as finished, with what it returned (or raised, recorded), so the event isn't given to it again, unless it was given up on first. `mv2 plugins`, `mv2 doctor` and `P` show each give-up for a day.
- **Hangs.** A worker left with two calls that never returned restarts itself, and the stuck calls' child processes end with it. After 3 such restarts within a day, however long each run takes, the plugin is left stopped, and `mv2 plugins` and `doctor` say so. Each handler's progress is kept in `state/plugins/NAME/handlers.json`, so a restart never repeats an event to a handler that finished it.
- **Start and retention.** Turning a plugin on starts its cursor at the journal's end. A journal keeps 7 days and 32 MiB by default (`"events": {"retain_days": 7, "max_mb": 32}` in `plugins.json`). `mv2 plugins events` shows its size and cursors, and `--prune` prunes it now.

```python
def start(context):            # api.ServiceContext: universes, stopping, log, caught_up
    while not context.stopping.wait(5):
        poll(context.universes)

mv.service(start)
```

A service that tells another system what the plugin's handlers saw can wait for them first: `context.caught_up` (1.22) is a `threading.Event` the host sets once the handlers have handled (finished, raised or been given up on) every event recorded before the service started, in each of its universes. That includes the events the host publishes only once it runs, from what agents staged while it wasn't: an agent's turn events reach the journal that way. It is set at once for a plugin with no handlers, and a handler still on an event from before holds it until that call ends. A service started again, because its universes changed or its worker restarted, gets a new one. Wait on it with a bound, such as `context.caught_up.wait(20)`: a handler that hangs holds it until it is given up on, and a universe or an agent mv2 can't read when the host starts (a damaged folder, records it can't schedule) holds it until mv2 can, since what that one staged can't be told. A context made by hand, in a test, is caught up.

A service's `start` runs in a thread of the plugin's worker until it returns or `context.stopping` is set. When you give `stop()`, it runs as the host stops the service. When the host restarts after `mv2 update`, it starts no new handler call, lets the one in flight finish and waits for `start` to return after `context.stopping` is set, however long that takes: finish what is under way, and take nothing new. `mv2 plugins host stop` gives `start` 5 seconds. Turning the plugin on or off in another universe restarts the service with the new `universes`.

## Testing

```python
from pathlib import Path
import unittest

from multiverse.plugins.testing import PluginTestCase


class MyPluginTest(PluginTestCase, unittest.IsolatedAsyncioTestCase):
    plugin = Path(__file__).resolve().parents[1]

    def test_column(self):
        column = self.loaded().registrations.columns["shout"]
        self.assertEqual(column.value({"name": "worker"}), "WORKER")

    async def test_the_dashboard_shows_it(self):
        self.agent("worker")
        (self.root / "views" / "default.json").write_text('{"columns": ["name", "shout"]}')
        async with self.dashboard() as d:
            headers, rows = d.table()
            self.assertIn("Shout", headers)
            self.assertIn("WORKER", rows[-1])
```

Each test gets:

- a temporary universe from the base template (`self.root`), with the plugin found and on;
- a temporary home, `CLAUDE_CONFIG_DIR`, tmux socket folder (`TMUX_TMPDIR`, so the default tmux server, where your agents run, is out of reach) and run folder (`MV2_RUN_DIR`), and `bin/` first on `PATH`;
- no inherited agent identity: none of the `MV2_*`, `CODEX_*`, `CLAUDE_CODE_*`, `ANTIGRAVITY_*` or `AGY_*` variables of the shell or agent running the tests (its identity, identity mode, universe and sockets among them), nor Claude's or tmux's, except `MV2_PYTHON`, set to the test's own Python;
- `self.transcript(agent, rows)` (1.13): a Claude transcript the agent reads through the real API, core and Claude adapter, its rows written as that session's (1.19: a `ClaudeRows` row names it; a row you give another `sessionId` or an explicit `null` keeps it and isn't this session's, and a row with none is taken as this session's, as Claude's older rows are), with `append(*rows)`, `rewrite(rows)` (the same file, its bytes changed), `clear(rows)` (a `/clear`: a new session, the old one in `info.earlier`) and `unreadable()`; build rows with `testing.ClaudeRows` (`prompt`, `response`, `tool_result`, `turn_end`, `interrupted`, `steer`, `command`, `rewind`, and `compaction(summary, stored=True)` (1.14), Claude's own compaction, whose `stored=False` starts the history at its summary);
- `self.fake_runs(*answers)` (1.14): one-shot runs answered from a script of `api.Reply` and `api.RunError`, in order, for the rest of the test. Claude and Codex runs both work (Codex from 1.16): the test's `bin/` gets stand-in `claude` and `codex` that only print a checked version, and its home a Codex file login whose contents are never read. The API's, the harness's and core's checks still run, so a request the real harness refuses fails here too; only the run is replaced, and nothing is spawned or written. `fake.requests` holds what each run was asked, in full (including `api.normalized.Turn` messages (1.27));
- `self.fake_prompts(prompts, *outcomes)` (1.17): the prompts this test's agents wait on, answered from a script for the rest of the test. `prompts` are the `api.WaitingPrompt` the harness shows; each answer it receives takes the next outcome: a dict of what the harness reports (`state`, default `answered`; `saved_rule`, `person_answer`), or `"pending"` (no outcome until `fake.settle(id, outcome)`). The API's and core's checks, refusals, the exclusive answer, its record and the wait are real; agents count as waiting only while the test sets their status so. `fake.answers` holds each answer the harness received, with its notes, a secret question's answer and note masked; `fake.show(prompt, agent)` and `fake.end(id, agent, state="gone", cause="resolved")` (1.21) open and end a prompt as the harness reports them, so the journal records `prompt.opened` and `prompt.closed` for a subscribed plugin (`state="person"`: answered in the terminal), and `fake.settle` reports the end of an answer mv2 sent (the agent needs a conversation: `self.agent(..., native_id=...)`);
- `self.fake_slash(commands, *answers)` (1.16): harness commands answered from a script for the rest of the test. `commands` are the `api.SlashCommand` the harness lists; each run takes the next answer: a dict of what it reports (`output`, `reason`, `prompted`, ...), `"queued"` (no result until `fake.finish(id, answer)`) or `"lost"` (the agent stops before it runs). The API's and core's checks, refusals, run records and wait are real, and this test's agents count as running with mv2's bridge. `fake.requests` holds each command the harness was sent;
- a guard on your real `~/.multiverse`, `~/.claude`, `~/.claude.json`, `~/.codex` and `~/.gemini/antigravity-cli`: a write there, by the test or a thread it started, is refused with `PermissionError` and fails that test, and writes no test can be charged with fail the run. The plugin's own directory, and Python's bytecode in a personal plugin, are not guarded, so a plugin in `~/.multiverse/plugins/NAME` can run its tests from there.

Nothing starts an agent, tmux, a harness or the plugin host. A test sees only its own plugins unless the class sets `bundled = True`.

| Helper | Does |
| --- | --- |
| `loaded()`, `module(name)` | The plugin, loaded and registered. `registrations` holds what `register` added (`commands`, `columns`, `data_panels`, `actions`, `launch`, `handlers`, `helpers`, …), so you can call it directly. `module(name)` is one of its modules, as mv2 loaded it |
| `agent(name, harness="claude", native_id=None, runtime=None, **properties)`, `claude_transcript(native_id, records)`, `executable(name, script)` | An agent's records, written without starting anything (returns its directory); a Claude transcript where Claude keeps it; a fake program on `PATH` |
| `transcript(agent, rows=())`, `testing.ClaudeRows` | A Claude transcript the agent reads through the real API, core and Claude adapter (1.13), with `append`, `rewrite`, `clear` and `unreadable`; rows built with `prompt`, `response`, `tool_result`, `turn_end`, `interrupted`, `steer`, `command`, `rewind` and `compaction` (1.14) |
| `fake_runs(*answers)` | One-shot runs answered from a script of Replies and RunErrors behind the real checks (1.14); `.requests` records each request |
| `fake_slash(commands, *answers)` | Harness commands answered from a script behind the real checks (1.16); `.requests`, `.finish(id, answer)` |
| `write_plugin(name, manifest, files)`, `enable(name, on=True)`, `subverse(name)`, `entry(name)` | Other plugins and scopes |
| `dashboard(size=(120, 40))` | The real dashboard on `self.root`, in an `IsolatedAsyncioTestCase`. Drive it with `press`, `until`, `refresh`, `select`, `enter`, `back`, `open_plugins()`, `open_settings(name)`, `run_action(title)` and `close_screen()`. Read `table()`, `local_view()`, `palette()`, `status` and `header`. A plugin still loading adds its palette entries after the first refresh, so check for one with `until`; `run_action` waits for its own. `multiverse.plugins.dashboard_testing` lists what is promised |

`multiverse.plugins.testing.plugin_module(directory, name)` imports a plugin's module as mv2 does, for a test module that imports it at module level. Plugins load afresh for each test, so keep a plugin's relative imports at module level.

## Shipping

| Where | How |
| --- | --- |
| A git repository | People install it with `mv2 plugins install URL[@REF][#PATH]`: a repository of its own, or a folder inside one. Tag releases, so `mv2 plugins update` can move to the newest tag. An update that changes the plugin's access, permissions, extension points, harness launches or packages asks the person again |
| Personal | `~/.multiverse/plugins/NAME/` |
| A universe | `<universe>/plugins/NAME/`, such as a repository's `.multiverse/plugins/` or a template's `plugins/`. Each person runs `mv2 plugins trust NAME`, and runs it again after every change |
| Python package | An entry point in the `multiverse.plugins` group, such as `my-plugin = "mv2_my_plugin"` under `[project.entry-points."multiverse.plugins"]` in `pyproject.toml`. It names a top-level package whose directory holds `plugin.json`. mv2 finds it without importing it |
| mv2 checkout | A Git submodule at `plugins/NAME` of the mv2 repository. `mv2 plugins install NAME` initializes it and `mv2 update` moves it |

Don't declare mv2 as a dependency, so installing the plugin never replaces the mv2 someone runs. The `pyproject.toml` files of `plugins/compaction` and `plugins/remote` are full examples.

## Failure rules

| Plugin code | Time limit | When it raises or runs out of time |
| --- | --- | --- |
| Import and `register(mv)` | 10 s | Past 10 s, the plugin is `failed` for now, and its load goes on: the result is used when it ends. For the next 10 minutes, later processes wait for it at most 0.5 s. A launch that the plugin would be in always waits the full 10 s, and is refused if it still hasn't loaded. A load that raises, or a registration the API refuses, leaves it `failed` until its files change or another process tries it |
| A column | 2 s per refresh, for all its rows | The cell shows `—`, or `…` while a slow pass still runs |
| A panel; inspector lines | 2 s; 2 s each and 4 s together | One line saying why; `unavailable` |
| A palette action | 30 s | A status line saying it failed |
| Launch, capability and usage functions | 2 s | The launch is refused with the reason; the capability reads `error`; usage stays as measured |
| An event handler | 60 s per event | Recorded and passed. After 3 tries, counted as above, the event is given up on for that handler |
| A command | None | `mv2: plugin NAME: …` and exit 1. `ValueError`, `OSError`, `KeyError` and `RuntimeError` print `mv2: MESSAGE`, as built-in commands do |
| A helper action | None | `mv2 plugin NAME ACTION: …` and exit 1; exit code 2 is left to the action |
| Doctor and settings checks | None | A doctor problem; settings that can't be used |
| A service | None | Its worker ends; the host restarts it at most 3 times in 5 minutes, then leaves it stopped |

- Every failure is recorded against the plugin in two places. `state/plugins/NAME/errors.log` gets it with its traceback (at most one traceback per call site a minute, rotated at 1 MiB), and the dashboard's error count includes it.
- Python can't stop a thread, so a call that runs out of time keeps running. mv2 doesn't start the same call again until it returns.
- Outside its own commands and helper actions, a plugin can't end the process, because `SystemExit` is recorded like any error. Sends, `mv2 list` and the dashboard go on without it. A launch it should be in is [refused](#launch-additions). When finding or planning the plugins itself fails, launches go on without any plugin, and say so.
