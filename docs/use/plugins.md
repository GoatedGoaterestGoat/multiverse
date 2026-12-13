# Plugins

Plugins add features to mv2 without changing mv2 itself. Each universe and subverse turns them on for itself.

```sh
mv2 plugins                    # every plugin this universe sees, on or off, and any problem
mv2 plugins info compaction    # what it may do, its command and its settings file
mv2 plugins enable compaction  # turn it on here
```

```text
compaction  off          checkout  1.0.0     Tree compaction: per-turn summary trees in place of a harness's own summary
remote      off          checkout  0.1.0     Remote control: list agents and send to them from outside, over a local, token-checked endpoint
typeahead   on           bundled   1.0.0     Suggests /multiverse subcommands, catalog entries and agent names while you type in Claude Code
```

## What plugins add

| Kind | Example |
| --- | --- |
| `mv2` commands | `mv2 compaction AGENT` sets an agent's compaction; `mv2 remote` shows the remote control's address and token |
| Launch additions for Claude Code, Codex, Antigravity CLI and Pi | typeahead loads a Claude Code plugin into every connected Claude session; compaction adds its hooks |
| Status-line items, on Claude's line and the tmux bar | compaction's `compaction` (`trees 51/52 · building`), cost-item's `cost` (`$0.42`) |
| Dashboard columns, panels, inspector lines, palette actions and settings screens (under `P`) | hello-column's `uptime` column; compaction's settings screen |
| Background work in the [plugin host](#the-plugin-host) | notifier's desktop notifications; the remote control's endpoint |
| Skills, commands and workflows for `mv2 catalog`, bootstrap lines and `mv2 doctor` checks | compaction's and the remote control's `mv2 doctor` checks |

A column or panel shows only where a view names it. To show a column, add its key (`uptime`, or `hello-column:uptime`) to `columns` in `views/default.json`. See [files](../reference/files.md#viewsdefaultjson).

## Where plugins come from

When two sources have a plugin with the same name, the first in this order wins:

| Source (as `mv2 plugins` shows it) | Where | Trusted |
| --- | --- | --- |
| `path` | Each directory in `MV2_PLUGIN_PATH`: a plugin, or a folder of plugins | Yes |
| `universe` | The universe's own `plugins/NAME/`, such as a repository's `.multiverse/plugins/` | Only once you [trust it](#trust-a-universes-own-plugins) |
| `personal` | `~/.multiverse/plugins/NAME/` | Yes; one that [`mv2 plugins install`](#install-a-plugin) placed only at the content it installed |
| `installed` | Python packages that name a plugin in the `multiverse.plugins` entry point group | Yes |
| `checkout` | `plugins/NAME/` in the mv2 checkout you run: optional Git submodules | Yes |
| `bundled` | Inside mv2 itself | Yes |

A plugin that's on behaves the same in every process of the universe, however you found it. Listing the plugins (`mv2 plugins`, `P`) records what events each one follows, so agents' processes record them too. A plugin gets an event type it newly follows as soon as the files that run say so, without waiting for a listing: at once for one that runs as it is (edited, updated, or come with an mv2 upgrade), and when you approve the edit for one that runs at approved content (`mv2 plugins trust`). That includes a package installed in the Python that runs mv2 (`pip install`, editable or not): it isn't pinned, so after `pip install -U` each process runs the new version once it restarts. Turning a plugin on, or listing the plugins in your own shell while it's on, also records, for one only your own environment finds (`MV2_PLUGIN_PATH`, or a package found only through your `PYTHONPATH`, such as another Python's), its folder, pinned at the files it has then, the ones your shell already runs. From then on every process, your own included, runs exactly those files and records the events they follow: after you edit it, `mv2 plugins` and `P` show it as changed until you run `mv2 plugins trust NAME`, and from then on every process records the events the approved files follow. Only you record a folder: turning a plugin on from an agent, or an agent's listing, records just its events, and no listing ever moves a recorded folder or approves an edit. After moving a plugin, turn it off, then on again where your environment finds its new place (a plugin that's on is never moved from one folder to another while on). If an agent turns such a plugin off, or its switch is edited by hand, mv2 remembers the folder you turned it on from: an agent can turn it on again only from there, and only as you approved it. To use another folder, turn it off yourself, even though it's already off (`mv2 plugins disable NAME`), then on. If you edit such a plugin, it reads `changed` in every universe that finds that folder, also where it's off. `mv2 plugins trust NAME` in any of them approves the edit for all of them.

An untrusted universe copy never hides a plugin of the same name from another source. A trusted copy does, and `mv2 plugins` and the `P` screen say what it overrides. Installing a plugin doesn't turn it on in any universe.

## Install a plugin

```sh
mv2 plugins install https://github.com/me/notes.git           # its default branch
mv2 plugins install https://github.com/me/notes.git@v1.2      # a tag, branch or commit
mv2 plugins install git@github.com:me/tools.git@v2#plugins/notes   # a folder inside the repository
mv2 plugins install ~/src/notes                               # a folder on this machine
mv2 plugins enable notes
```

`install` takes a git URL (`https://`, `ssh://`, `git@host:path`, `git://` or `file://`), optionally followed by `@REF` and `#PATH`, or a plugin's folder on this machine. It fetches the plugin into a staging folder and shows what it is before anything is placed: its version, where it comes from and at which commit, the access and permissions it asks for, the Python packages it needs, and the files that run when it loads. It installs only when you say yes. Without a terminal to ask on, it shows the same and installs nothing, unless you add `--yes`.

- **Where it goes.** Your personal plugins, `~/.multiverse/plugins/NAME/`, so any universe can turn it on. With `--here`, the current universe's own `plugins/NAME/` instead. Installing turns it on nowhere: `mv2 plugins enable NAME` does that, and asks to install its Python packages.
- **What runs.** Exactly the files you saw. Nothing from the repository runs while it is fetched, and nothing is checked out. mv2 records the source, the commit and a SHA-256 of the files, adds `.mv2-installed.json` to the plugin, and runs it from a copy of exactly those bytes. If its installed files change later, it's listed as changed and doesn't run, until you run `mv2 plugins trust NAME` after reviewing them, or `mv2 plugins update NAME` to put back what the source has.
- **Needs a newer mv2.** A version made for a plugin API this mv2 doesn't have is refused, and the message says so. An update then keeps the version you have.
- **Name clashes.** A plugin of that name from another source, or a folder already at the target that `install` didn't place, refuses the install, naming where the other one is.
- **Who.** Only you: an agent can't install, update or remove a plugin.
- **When it fails** (no network, a ref or folder that isn't there, a folder that isn't a plugin, a symbolic link or a submodule inside it), nothing is installed and nothing is left behind.

`mv2 plugins info NAME` shows where an installed plugin came from and at which commit.

### Update and remove

```sh
mv2 plugins update notes            # a tag install: the newest tag; a branch install: that branch's tip
mv2 plugins update notes@v2.0       # a given tag, branch or commit
mv2 plugins remove notes
```

- **Update** fetches the new version and says what changed: the commits since the installed one, and anything in what it can do. When only its code changes, it updates without asking and shows the commits. When its access, permissions, extension points, what it adds to harness launches, or Python packages change, it asks first, as `install` does. It also asks when the installed files were changed since the install, since what runs then may not be what was installed. A plugin installed at a commit updates only to a ref you name. One installed from a folder updates from that folder.
- **Remove** removes only what `install` placed: the plugin's folder, its record and its pin. It refuses a plugin you placed by hand. It turns the plugin off nowhere and keeps its settings, grants, secrets and Python packages, then lists what's left with the command that clears each. `mv2 plugins disable NAME` on a plugin a universe no longer has forgets it there: `plugins.json` then neither turns it on nor grants it anything.

In the dashboard, press `P`, then `i` to install: type a git URL or a folder, and the screen shows the same words as `mv2 plugins install` before anything is placed, with Install or Cancel (`PgUp`/`PgDn` scroll a long one). It installs into your personal plugins; use `--here` on the command line for a universe's own. `u` updates the selected plugin and `d` removes it, as `update` and `remove` do: an update asks only when what the plugin can do changes, and otherwise shows what changed afterwards; a removal lists what it left with how to clear each. Both work only on a plugin `install` placed. While a fetch, install or removal is under way, `Esc` waits, so nothing fetched is left behind and what a removal left is still listed. A universe that still has a plugin of that name turned on from before loads it as soon as it's installed, and the screen says so for the universe you're in.

## Install a checkout plugin

```sh
mv2 plugins install compaction
mv2 plugins enable compaction
```

`install` runs `git submodule update --init` for `plugins/NAME` in the mv2 checkout you run. It therefore needs access to the plugin's repository. Afterwards, `mv2 update` moves the plugin with the checkout; see [updating](updating.md).

If you installed mv2 with pip, there is no checkout, so `mv2 plugins install compaction` fetches the plugin's repository and asks first, as for [a git URL](#install-a-plugin); `mv2 plugins update compaction` updates it. You can also `pip install` the repository, which mv2 finds through its entry point. Restart a running dashboard to see it.

## Turn plugins on or off

```sh
mv2 plugins enable notifier
mv2 plugins disable notifier
mv2 -u .multiverse/subverses/ops plugins enable remote   # a subverse
```

A plugin can need Python packages that mv2 doesn't have. Enabling it then lists each package with its exact version and asks before installing them. Installing runs none of their code, but the plugin imports them, so their code runs inside mv2 with the plugin's trust: say yes only if you trust the plugin and its packages. They go in a folder of the plugin's own under `~/.multiverse/plugin-packages/`, never into mv2's own environment, and `mv2 update` leaves them alone. `mv2 plugins packages NAME` shows them and installs them when you say yes; `--install-packages` says yes without the question, for scripts. When the plugin's list changes, it asks again. An agent can't approve an install.

`enable` lists what the plugin may do, installs its default settings when the universe has none, and says when the plugin needs the plugin host. In the dashboard, press `P`, select the plugin and press `Space`. If the plugin can work with less access than it asks for, the dashboard asks which access to grant it in that universe; `Esc` leaves it off. If its Python packages aren't installed, it first shows the same list as `mv2 plugins packages NAME` and asks: Install installs exactly the list it showed and then turns the plugin on; if the plugin's list changed meanwhile, nothing installs and the screen says so. Cancel or `Esc` leaves it off. On a plugin that's on but can't load without them, `Enter` asks the same. While they install, `Esc` waits, so the install isn't left running.

The switch lives in the universe's `plugins.json`, which you can also edit by hand:

```json
{"schema": 1, "enabled": {"compaction": true, "remote": false}}
```

- If `plugins.json` is there but can't be used (damaged, a folder, a pipe, or a link to a file that isn't there), agents in that universe and in the ones below it don't start. Nobody can tell which plugins they need. The message and `mv2 doctor` name the file and what is wrong. Fix it, or move it away to start over, which turns off the plugins it listed. mv2 never overwrites it. A missing file is fine, and `MV2_PLUGINS=off` starts agents without plugins.
- A plugin that `plugins.json` doesn't name stays at its default. Every plugin is off by default, except typeahead.
- A subverse has its own `plugins.json`. A new subverse starts with a copy of its parent's, unless you make it with `--template`. After that, turning a plugin on or off in one changes nothing in the other.
- Running agents keep the plugins they launched with, so a plugin you turn on reaches an agent at its next launch (`mv2 kill`, then `mv2 resume`). A plugin can react sooner to being turned off: with compaction off, a running agent's next `/compact` is Claude's own.

### Access

Each plugin works under an access level you grant it in each universe:

| Level | The plugin |
| --- | --- |
| `observe` | Reads agents, messages and transcripts, and changes nothing |
| `spend` | Also uses model tokens, money or time (side questions, one-shot runs), still changing nothing |
| `act` | Also changes agents, inboxes and files: spawns, sends, stops, and answers agents' permission prompts and questions |

```sh
mv2 plugins enable compaction                  # on a terminal, asks which level to grant
mv2 plugins enable compaction --grant spend    # grants spend without asking
mv2 plugins grant compaction observe           # changes it later
```

- **What it asks for:** `enable` and `info` say the level a plugin asks for and the least it can work with, with its own reason. You grant that level or a lower one, never below its least. If you grant none of them, or the universe's `access_ceiling` is below its least, the plugin isn't turned on, and `enable` says so. A plugin with less than it asks for offers fewer features.
- **What it can do here:** `info`, `enable` and the Plugins screen list what its level allows, then what that level holds back, each with the level it needs (`send messages ... (needs act)`). What a plugin's own code does, such as listening on a port, no level holds back. While it is off, they list what it asks to do.
- **Without a terminal,** `enable` grants the plugin's least level and says how to grant more.
- **Already turned on:** `plugins.json` may turn a plugin on before it's installed. If no grant is recorded, `install` asks which level it gets, and records the least where nobody can be asked. For one of this checkout's own plugins it always records the least. The output says which level it got. This covers only the universe you install from. If you install a personal plugin that another universe already turns on with no grant, it has only the least access there. For more, run `mv2 -u UNIVERSE plugins grant NAME LEVEL`. A plugin installed before this rule keeps the access it has, through updates too, and so does a folder you put in place by hand.
- **Answering prompts:** `act` covers answering agents' permission prompts and questions only where you chose `act` for the plugin in that universe, when you turned it on or with `mv2 plugins grant NAME act`. A plugin that had `act` before, granted earlier, by an agent or with no grant recorded, can't answer until you run that, or press `a` on it in the Plugins screen. `mv2 plugins`, `mv2 doctor`, the Plugins screen and `mv2 update` name each one. A lower grant takes it away. It belongs to its universe: a new subverse, or a universe made from a template copied from this one, keeps the grant but not this. A plugin whose manifest lists `prompts.answer` itself needs no such step: `enable` showed it.
- **No grant recorded** means the plugin has what it asks for, so plugins that were on before levels existed keep working. A new personal install has the least access instead.
- **Agents can't raise a grant.** From an agent, `enable` grants at most the plugin's least level and `grant` won't raise one; both print the command a person runs. Like permissions, this guards against mistakes, not against an agent that edits `plugins.json`.
- **Read-only:** `"access_ceiling": "observe"` in `plugins.json` caps every plugin in that universe, and `MV2_EFFECTS=observe` caps every plugin in one command or dashboard.

A call above a plugin's level fails with a reason, such as `planner has observe access here; send needs act`, and what it would add to a launch stays out when that needs more, with the reason on the agent's `mv2 inspect` `Note:` line. Each says what holds the plugin back and how to change it: its grant (`mv2 plugins grant`), the universe's `access_ceiling`, or `MV2_EFFECTS` for that process. A plugin that is on but held below the least level it can work with is reported by `mv2 plugins` and `mv2 doctor`, and agents it would be part of don't start until you grant it or turn the plugin off.

## Set a plugin's secrets

A plugin that needs an API key or a token declares it as a secret, which mv2 keeps out of its settings:

```sh
mv2 plugins secrets notifier        # what it declares, and whether each is set
mv2 plugins secret notifier api_key   # asks for the value; typing is hidden
some-command | mv2 plugins secret notifier api_key   # or from stdin
mv2 plugins secret notifier api_key --clear
```

- **Where they go.** The system keychain: macOS Keychain, or the Secret Service on Linux. Where there is none, a file only you can read, `~/.multiverse/plugin-secrets/secrets.json`, and the command says so. `MV2_SECRET_STORE=file` picks the file anyway, for example in tests or on a machine whose keychain you'd rather not use. Never the universe's folder, a settings file, a log, `mv2 doctor`, a transcript or an agent's environment, and never shown again: only "set" or "not set".
- **Per universe.** Each universe has its own. A subverse without one of its own uses its nearest parent's, so changing the parent's changes theirs. Set one in the subverse to override it there; clearing it there goes back to the parent's.
- **Who.** Only you: an agent can't set or clear one, and the value is never taken as an argument, which your shell would keep in its history. On a terminal that can't hide what you type, the command reads nothing and asks you to pipe the value in. Only the plugin that declared a secret reads it, while it is on and trusted in that universe.
- **Missing.** A plugin missing a required secret is listed with the command that sets it, and acts as off in that universe until it's set.
- **When the keychain refuses.** Setting or clearing one fails with the keychain tool's exit status, never its output. A secret the keychain refused to remove stays set, and `--clear` says so.
- **Disabling** keeps them, so turning the plugin on again needs nothing; a disabled plugin can't read them. `--clear` removes one, and `mv2 doctor` names a secret whose plugin no longer declares it, with the command that clears it.

In the dashboard, press `P`, select the plugin and press `Enter`; for a plugin with settings too, choose Secrets. Each secret says whether it is set here, comes from a parent universe, or is missing, and never shows a value. `Enter` on one asks for its value in the terminal, as `mv2 plugins secret` does: the dashboard steps aside, typing is hidden, and an empty line or `Ctrl+C` keeps it as it is. A terminal that can't hide typing is asked nothing; the screen names the command to run in one that can. The value never passes through the dashboard, so its logs can't hold it. `Ctrl+D` clears the selected one here, after asking. The Plugins screen follows a secret set or cleared in another terminal, so a plugin missing a required one shows it within a second. A secret that comes from a parent universe is cleared there; a value set here overrides it here.

## Change a plugin's settings

```sh
mv2 plugins settings notifier                          # its file, whether it can be used, and its values
mv2 plugins settings notifier --set quiet_seconds=60   # VALUE is JSON, or else text
mv2 plugins settings notifier --set notify.done=false --unset max_age_seconds
```

Each plugin keeps its settings for a universe in `plugin-settings/NAME.json`. If the plugin's schema or its own settings check refuses an edit, nothing is written and the command exits 1 with the reason. A plugin whose code can't run here (untrusted, failed to load, safe mode) has only its schema checked, and `mv2 plugins settings` says so. In the dashboard, press `P`, select the plugin and press `Enter` (Configure). This opens the plugin's own settings screen, or fields built from its schema, whether the plugin is on or off there. If its code can't run (untrusted, failed to load, safe mode), the screen says why.

While a plugin's settings can't be used, agents it would be part of [don't start](#when-a-plugin-breaks), and everything else of it acts as off in that universe. `mv2 plugins` lists it as `unusable`, and `mv2 plugins settings NAME` and `mv2 doctor` say why.

A plugin's own check can also pass the settings with notes, such as a key it ignores. The settings stay usable, and `mv2 plugins info`, `mv2 plugins settings` and the Plugins screen show each note as `Note: ...`. `mv2 doctor` lists each one as a problem, naming the settings file, until it's fixed.

Some plugins used a settings file before they became plugins, such as `compaction.json`. The next `mv2` command that runs in the universe converts that file to `plugin-settings/`. `mv2 plugins migrate` shows what it would convert, and `--apply` converts it now. Once converted, an old file found again (brought back by an old branch, say) is ignored, and `mv2 doctor` says so: remove it.

## Trust a universe's own plugins

```sh
mv2 plugins check .multiverse/plugins/my-plugin   # reads its manifest and settings; runs none of its code
mv2 plugins trust my-plugin
mv2 plugins untrust my-plugin
```

A repository can carry plugins in its `.multiverse/plugins/`, and cloning the repository must not run their code. Until you trust such a plugin, it is `untrusted`. mv2 never imports it, and you can't turn it on. Review its files first.

- `trust` records the plugin's path and a SHA-256 of all its files in `~/.multiverse/trusted-plugins.json`, outside every universe. It warns when the plugin ships compiled code you can't read.
- `trust NAME` trusts the universe's own copy, even when a bundled, checkout or personal plugin has the same name. It says which copy it trusted and what that copy now overrides. Use this to run your own fork of a plugin such as compaction.
- Python bytecode and test-tool caches are left out of the hash and never run, so running a plugin's own tests keeps it trusted.
- Any change to the files makes the plugin `changed`, and you must trust it again.
- If a copy you trusted is changed, broken, deleted, moved, or a link that now leads elsewhere, no other copy of that plugin is used in its place. While it is on, agents that should have it don't start. The message names the copy and what happened. Put it back, trust it again if its files are there, or turn the plugin off. To use another copy instead, give the trusted one up with `mv2 plugins prune FOLDER`, or with `mv2 plugins remove NAME` if you installed it. If the copy is another universe's folder that a link here leads to, `prune` takes back that universe's trust too, so it has to be trusted there again. Removing the link isn't enough. Deleting it isn't enough.
  - This holds for copies in this universe's `plugins/`, in the personal folder, and in a folder you turned the plugin on from. What you trusted in another universe doesn't count here.
  - For copies you trusted before this rule came, your own mv2 adds what was missing from the trust list when it lists that universe's plugins, while a copy's files are exactly those you trusted. An agent's mv2 never does. A link or a universe that changed before that isn't noticed. `mv2 plugins` names a link that leads to files nobody trusted.
  - mv2 tells which plugin a copy was from its own copy of the files. If that copy is gone too, it goes by the folder's name.
  - If a universe moved, by `mv2 move --subverse` or by hand, its plugins must be trusted again there. Until then agents that should have them don't start. The message names the old and the new place. A copy of a universe whose original is still there was never trusted, and neither is one whose `universe.json` was replaced.
- Removing `~/.multiverse/trusted-plugins.json` starts trust over: every plugin you trusted needs `mv2 plugins trust` again. If the file is there but can't be read (damaged, or a link), the plugins mv2 would check against it don't run, path plugins included, `mv2 plugins` names the file to fix or remove, and `mv2 plugins trust` won't write over it, so you can still restore it.
- mv2 runs a copy of exactly the files you trusted, kept in `~/.multiverse/plugin-cache/`. If that copy's files are edited, the plugin is listed as changed and doesn't run; the problem names the copy to remove, and mv2 then makes it again from the trusted plugin.
- Only universe plugins need trust. The other sources hold code that you or mv2 installed.

### Require a plugin

When agents must never run without a plugin, such as one that sets their sandbox, require it:

```sh
mv2 plugins require NAME
```

From then on, mv2 starts an agent in that universe, or in any universe below it, only when it can prove that the plugin is in that launch. Otherwise it refuses and says why. Turning the plugin off doesn't change that. Agents that are already running keep running. `mv2 plugins require NAME --off` takes it back.

- **Where it works now:** mv2 can prove it for Claude agents with the live connection. Where a plugin is required, every other agent is refused: Codex, Pi, Antigravity CLI, and Claude without the connection.
- **Universes below:** a subverse needs everything the universes above it require. It can add more, and can't remove any.
- **Only you:** agents can't change the list through mv2, and `MV2_PLUGINS=off` doesn't skip it.
- **Two lists:** mv2 keeps the list in the universe's `plugins.json` and in a file of its own in `~/.multiverse/required-plugins/`. If they differ, or one can't be read, no agent starts in that universe or below it, and mv2 names the file. Run the same command again to settle them. If the folder `~/.multiverse/required-plugins/` itself can't be read, no agent starts anywhere, because nothing shows which universes it covers.
- **Another `HOME`:** mv2 also reads the copies in your account's own home, whatever `HOME` says, so starting mv2 with another `HOME` hides nothing. If the copies in your own home can't be read, no agent starts under another `HOME` either. The same holds when your own home, `~/.multiverse` or a folder of yours above them (or above where they link to) can't be searched, even if nothing is required: the refusal names the folder and the `chmod` command that opens it again. `mv2 plugins require` writes in `HOME` only, so a refusal names the `HOME` to use when it is another one.
- **Moved, copied or replaced universes:** a moved or copied universe keeps its requirement. A new universe in a folder where a required one was is refused until you run `mv2 plugins require NAME --off` there. If you require a plugin there instead, it keeps what the earlier one required too. Changing one never changes the other.
- **What it can't stop:**
  - An agent that can write to both lists can get around it. So can one that can write to mv2's launch files in `state/`. A sandbox must deny those.
  - Claude's own settings files can turn off a plugin or its hooks. For a required plugin, mv2 reads those files when it starts an agent, and refuses if they do. It doesn't read them again while the agent runs.
  - A permission flag of yours can override a required plugin's, and a project's settings file can loosen a sandbox at the next start. When mv2 finds that, it asks you in a terminal or the dashboard before it [starts or resumes](../cli/agents.md) the agent. Without a terminal, or with `--json`, it refuses and names `--accept-weaker-limits`. A start by an agent, a plugin or a message shows a warning and goes on. mv2 looks only when the agent starts. What helps is in "What a required plugin doesn't prevent" under [Claude Code](harnesses.md#claude-code).
  - mv2 doesn't prepare a conversation you resume by hand. Claude's `/restart` keeps what the launch passed, but mv2 doesn't check it again.
  - A subverse that is a link to a folder somewhere else gets nothing from the universes above the link.
  - If the copy is gone, and `plugins.json` is gone too or too damaged to show a list, nothing shows that anything was required.
- **Which plugins:** only one that adds something to a Claude launch can be required, because mv2 could never prove that another one is there. There is one exception: a plugin written for a plugin API older than 1.23 whose code adds to launches. Its manifest can't say which harnesses the code adds to, so mv2 lets you require it. If it adds nothing to Claude, no agent starts until you take the requirement back with `mv2 plugins require NAME --off`.

`mv2 plugins` marks a required plugin, and `mv2 doctor` says why no agent can start. A harness that can't prove it is a problem there only where an agent uses that harness. The rest are one note for the whole tree.

## Remove the records of plugins you no longer use

```sh
mv2 plugins prune                       # the records of plugin folders that are gone
mv2 plugins prune ~/old/run-copy        # the records of plugins at or under a folder, gone or not
```

mv2 keeps records in `~/.multiverse` for each plugin folder it trusted or pinned: the pin, a fingerprint memo and a cached copy, plus a package scan for each Python that ran mv2. Deleting a plugin's folder, or a whole universe or run copy, leaves them. `mv2 plugins prune` lists what it would remove and asks; with no terminal, add `--yes`. With `--json` and no `--yes`, it only shows the list.

- It never touches a plugin's folder or its files, another folder's records, or a cached copy that another trusted plugin still uses.
- A cached copy that something used in the last 14 days may be a running plugin's files, so it stays, as after `untrust`. mv2 removes it at a later cache prune, once nothing has used it for 14 days.
- It leaves a plugin that `mv2 plugins install` placed and names `mv2 plugins remove` for it. It also leaves anything trusted again after the list was shown. Whatever it leaves keeps its fingerprint memo, so mv2 doesn't hash it again.
- A plugin whose trust it removes needs `mv2 plugins trust` before it runs again. A path plugin that's off is pinned again when you turn it on.
- Only the person runs it. `mv2 plugins untrust` of a path plugin names the `prune` command for its folder, since nothing trusts a path plugin by name.
- If `~/.multiverse/trusted-plugins.json` is there but can't be read, `prune` removes nothing, as `trust` does.

Trust and permissions are not a sandbox. A plugin runs with your permissions. The permissions that `enable` lists are what the plugin asked for. Anything running as you, including an agent, can run `mv2 plugins trust`.

## The plugin host

```sh
mv2 plugins host          # status
mv2 plugins host start
mv2 plugins host stop
mv2 plugins host restart
```

The plugin host runs plugins' event handlers and services. This is the work that goes on while no command runs and the dashboard is closed, such as notifier's notifications. Each plugin gets a worker process of its own, so a plugin that hangs or crashes affects only itself.

There is one host per top-level universe, in a tmux session on mv2's server. It runs only while a plugin that needs it is on somewhere in the universe tree.

- If a plugin needs the host and it isn't running, the dashboard starts it. It does this when it opens, and again after you change plugins on `P`. The header shows `host off` while the host is needed but not running. On `P`, press `h` to start or stop it.
- Quitting the dashboard doesn't stop the host. The host stops by itself once no plugin needs it.
- A worker that exits is restarted at most 3 times in 5 minutes. After that it stays stopped, and `mv2 plugins host` and `P` show the reason. Turn the plugin off and on again to give it a fresh start.
- When a plugin changes, its worker starts again on the new version before it handles any later event, so nothing the new version follows is skipped. That happens when you approve its edit (`mv2 plugins trust`) for one that runs at approved content, when the event types its `plugin.json` names change for one that runs as it is, or when another copy of it appears, changes or is approved elsewhere, so mv2 chooses again which copy runs. One case is noticed only within 5 seconds, and events in that time still go to the copy that was running: a competing copy that was passed over, whose files are put back as they were approved without a new trust. A competing copy whose `plugin.json` can't be read counts as absent, as everywhere in mv2; if the running copy's own `plugin.json` can't be read, its worker waits and handles nothing until it can. This restart doesn't count toward that limit.
- A plugin whose event handlers keep hanging is also left stopped, after 3 such restarts within a day, however long each run takes. `mv2 plugins` and `mv2 doctor` say so too.
- `mv2 update` restarts the host when it still runs the code from before the update, which its plugins would otherwise fail on. It first lets everything in flight finish, however long that takes (the remote control answers new requests 503 meanwhile), so the update may say the host restarts once that is done. A handler that never returns keeps it waiting; `mv2 plugins host stop` then stops it. A host started by an mv2 from before this restart check is stopped and started instead, which can end a call in flight.
- When mv2 is upgraded some other way, such as a `git pull`, the host keeps the code from before, and `mv2 plugins host` and `mv2 doctor` say so. `mv2 plugins host restart` restarts it the same way, on this mv2's code, even when it already runs it. If agents record events that the older host can't publish, the first of them asks it to restart, and their events wait for the new code, in order, not lost.
- `mv2 plugins host stop` gives each plugin 10 seconds, so it can end work in flight.
- The host's log is `state/plugins/host/host.log` in the top-level universe.
- If the host's `state/plugins/host/status.json` is damaged, `mv2 plugins host` says its status is unknown and why. The host rewrites the file when it starts.

## Safe mode

```sh
MV2_PLUGINS=off mv2
```

With `MV2_PLUGINS=off`, no plugin loads at all, bundled ones included. This applies to that command or dashboard and to the agents it launches. `mv2 plugins` shows the plugins that are on as `safe-mode`. Use safe mode to tell whether a problem comes from a plugin.

Agents don't inherit the variable, so their own `mv2` commands load plugins as usual. See [environment](../reference/environment.md#plugin-variables).

## When a plugin breaks

A broken plugin loses only its own part of mv2:

- Its column shows `—`.
- Its panel shows one line saying why.
- Its inspector line shows `unavailable`.
- Its command fails with `mv2: plugin NAME: …`. An error the command gives on purpose (a `ValueError`, `OSError`, `KeyError` or `RuntimeError`) prints `mv2: MESSAGE`, as a built-in command's does.

**If an agent should have the plugin, it doesn't start.** A plugin that is on is expected to be there, so mv2 refuses the launch. The message names each such plugin, what is wrong, and what to do: fix it, or run `mv2 plugins disable NAME`. A message that would have woken the agent is kept. The agents that don't start are those of the harnesses the plugin is for, and every agent, custom ones too, when it adds startup text, which every agent gets. That covers a plugin that:

- isn't installed, isn't trusted, or changed since you trusted it
- fails to load, or is still loading (try again)
- has settings that can't be used, or less access than it needs
- gives something the launch can't take, or too much of it
- disagrees with another plugin, or would change what the harness definition sets
- might not fit, because mv2 can't read the harness's version, when you turned the plugin on or require it (try again)
- needs the live connection, when that can't be made and you turned the plugin on or require it

**The agent starts without the plugin** when the plugin isn't for that harness or version, when you turned the live connection off, when a plugin that is on only by default misses the connection or can't be checked against the harness's version, and when a plugin works with the access you gave it but that isn't enough for launches. If finding the plugins fails in some other way, agents start without them, with a warning. With `MV2_PLUGINS=off`, they start without plugins.

`mv2 inspect` and the inspector say which plugins stayed out and why, also a plugin you turned on that adds only to other harnesses. Spawn, resume and a send that wakes the agent also say it, in `notices` with `--json`, for a plugin you turned on that is for another version of the harness (whether or not the connection is off), that misses the connection you turned off, or that you gave too little access, and for one that is on only by default when the harness's version can't be read. With `MV2_PLUGINS=off`, all of them say only that no plugin is in the launch. A custom harness gets no settings, variables or folders from plugins, only status-line items and startup text, so there it is said only when a plugin that is on adds one of them.

| Where | What you see |
| --- | --- |
| `mv2 plugins`, `mv2 plugins info NAME` | Each plugin's state and the reason it isn't working |
| `mv2 doctor` | The same, plus the plugins' own checks. It doesn't ask plugins what they add to a launch, so it can't show what goes wrong only there |
| Dashboard header and `P` | `N plugin errors` for errors in the open dashboard, with the last ones per plugin on `P` |
| `state/plugins/NAME/errors.log` | Every recorded error, with its traceback |

| State | Meaning | What to do |
| --- | --- | --- |
| `loading` | Its code is still loading | Wait. It shows on the next refresh after it loads |
| `failed` | Its code failed to load, or took longer than 10 s | Run `mv2 plugins info NAME`. A slow load is used once it finishes. Otherwise mv2 tries again once its files change |
| `unusable` | Its settings here can't be used, so it acts as off here | `mv2 plugins settings NAME` |
| `untrusted`, `changed` | A plugin that isn't trusted, or has changed since you trusted it: one in the universe's `plugins/`, or one found by path that you turned on before, in this universe or another | Review it, then run the command its message names: `mv2 plugins trust NAME`. If it was turned on from another folder, turn it off, then on again |
| `incompatible` | It needs another plugin API | Update mv2 or the plugin, as the reason says |
| `invalid` | Its `plugin.json` can't be used | Fix or remove it |
| `missing` | It is on in `plugins.json` but not installed | `mv2 plugins install NAME`, or turn it off |
| `safe-mode` | `MV2_PLUGINS=off` is set | Unset it |

## Plugins in this repo

| Plugin | What it does | Where | Details |
| --- | --- | --- | --- |
| `typeahead` | Suggests `/multiverse` subcommands, catalog entries and agent names in Claude Code's prompt. It is on by default | Bundled | The Claude Code it needs is in [compatibility](../reference/compatibility.md#bridge-feature-minimums) |
| `compaction` | Tree compaction for Claude Code agents | Submodule `plugins/compaction`, repository `GoatedGoaterestGoat/GOAT` | [README](../../plugins/compaction/README.md) |
| `remote` | Remote control: list agents and send them messages from outside mv2, over a local, token-checked endpoint | Submodule `plugins/remote`, repository `GoatedGoaterestGoat/mv2-remote-control` | [README](../../plugins/remote/README.md) |
| `redteam` | Red-team and audit workflows: track which agent each auditor reviews, inspect target traces and surface findings in the dashboard | Submodule `plugins/redteam`, repository `GoatedGoaterestGoat/redteam` | [README](../../plugins/redteam/README.md) |
| `hello-column`, `notifier`, `cost-item` | Examples: a column and an inspector line, desktop notifications, a cost status-line item | `examples/plugins/` | Each `plugin.py`; [making plugins](../develop/plugins.md) |

To try the examples from a checkout:

1. Run `export MV2_PLUGIN_PATH="$PWD/examples/plugins"`.
2. Run `mv2 plugins enable hello-column`.
3. Add `uptime` to a view's `columns`.

To write your own, see [making plugins](../develop/plugins.md).
