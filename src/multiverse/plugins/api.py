"""The mv2 plugin API, version 1. A plugin imports this module and nothing else from `multiverse`.

    from multiverse.plugins import api

    def register(mv: api.Plugin):
        mv.dashboard.column("uptime", "Up", 8, lambda row: ...)

`register(mv)` runs once in each process that loads the plugin (`mv.process`:
cli, dashboard, host or helper). It only declares: commands, columns, settings and
the rest are called later, each inside an error boundary, so a failing plugin
loses its own contribution and nothing else. Name dashboard screens and panels
by "module:Class" inside the plugin, so the command line never imports Textual.

The client (`mv.universe()`, `Universe`, `Agent`) is mv2's own operations, the
same functions `mv2` and the dashboard call. What a plugin may do follows its
manifest's `permissions`: a call it did not ask for raises `Error`. That keeps
a plugin's reach readable; it is not a sandbox.

Versioning: VERSION's minor rises when something is added, its major when
something changes or goes. Fields of `record` (an operation's full result)
are not covered.
"""
from collections.abc import Mapping
from contextlib import contextmanager, ExitStack
import copy
import functools
import inspect
from dataclasses import dataclass, field, fields, replace
import math
import os
from pathlib import Path
import time

from . import access as levels, agent_files, harness, loader, manifest, run_records, settings as settings_files
from .harness import Contribution, LaunchInfo, SessionInfo, native_settings_hash
from ..store import exists_replaced, retry_missing, is_file_replaced

VERSION = loader.API_VERSION
DELETE = settings_files.DELETE


def __getattr__(name):
    if name == "normalized":
        from .. import normalized_transcript
        return normalized_transcript
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
BOOTSTRAP_LINES = 2
BOOTSTRAP_CHARACTERS = 300


class Error(ValueError):
    """An operation a plugin asked for could not be done; the message says why. `message_id` (1.23) is the mv2 ID of
    the message when agent.send() raises after saving it, else None."""

    message_id = None


class Gone(Error, OSError):
    """A write was for an agent or a universe that is gone (removed, or moved): nothing of it is made again, so a
    late write never brings it back as an orphan. Stop working for it. Also an OSError, which is what
    agent_state_dir, state_dir and files.lock raised before 1.10, so code that catches that still does."""


class AgentGone(Gone):
    """The agent a write was for is gone: its folder (state/agents/<id>) was removed or moved."""


class UniverseGone(Gone):
    """The universe a write was for is gone: its root was removed or moved."""


class AccessDenied(Error):
    """A call above the access level this plugin has in that universe (none where it is off), or above the
    class its own code declared (effect=, mv.effect) (1.13). Never an OSError: an except OSError written for
    disk errors does not swallow it."""


def _call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except Error:
        raise
    except levels.Denied as error:
        raise AccessDenied(str(error)) from None
    except agent_files.Gone as error:
        raise _gone(error) from error
    except OSError as error:
        raise _os_error(error) from error
    except (ValueError, KeyError, RuntimeError) as error:
        raise Error(str(error)) from error


_OS_ERRORS = {}  # an OSError class -> the api.Error that is also it


def _os_error(error):
    """The api.Error for a filesystem or system failure, which is also the OSError it was (its class, errno and
    file names): what state_dir and agent_state_dir raised in 1.9, so a plugin's except OSError still catches it."""
    kind = type(error)
    twin = _OS_ERRORS.get(kind)
    if twin is None:
        try:
            twin = type(kind.__name__, (kind, Error), {"__module__": __name__})  # OSError first: it parses errno
        except TypeError:  # an OSError class that cannot be combined: the plain one
            twin = _OS_ERRORS.get(OSError) or type("OSError", (OSError, Error), {"__module__": __name__})
            _OS_ERRORS[OSError] = twin
        twin = _OS_ERRORS.setdefault(kind, twin)
    try:
        if error.errno is not None:
            return twin(error.errno, error.strerror, error.filename, None, error.filename2)
        return twin(*error.args)
    except Exception:  # a class with a constructor of its own
        plain = _os_error(OSError(error.errno, error.strerror)) if error.errno is not None else None
        return plain if plain is not None else Error(str(error))


def _effect(value):
    try:
        return levels.check(value, "effect")
    except ValueError as error:
        raise Error(str(error)) from None


def _declared(loaded, effect, label, function):
    """`function`, run under the class its registration declared (an observe column can't send)."""
    @functools.wraps(function)  # its signature too: mv2 reads a settings check's to pass the universe or not
    def declared(*arguments, **keywords):
        with levels.within(effect, f"{loaded.name}'s {label}", declared=True):
            return function(*arguments, **keywords)
    return declared


def _level_here(loaded, root):
    """The access level `loaded` has in universe `root` (None where it is off or not seen there)."""
    try:
        return loader.access_level(root, loader.entry(root, loaded.name))
    except (loader.PluginError, OSError, ValueError):
        return None


def _contribution(loaded, effect, label, function, root_of):
    """A contribution core runs for a person (a command, an action, a helper): refused before it runs when its
    declared class is above the plugin's level in that universe, else run under both."""
    @functools.wraps(function)
    def contributed(*arguments, **keywords):
        root = root_of(arguments, keywords)
        have = _level_here(loaded, root)
        if have is None:
            raise AccessDenied(f"{loaded.name} is off here; its {label} needs {effect}. "
                               f"Turn it on with: mv2 plugins enable {loaded.name}")
        if levels.rank(have) < levels.rank(effect):
            hint = loader.raise_hint(root, loaded.name, effect)
            raise AccessDenied(f"{loaded.name} has {have} access here; its {label} needs {effect}. "
                               f"{hint[0].upper()}{hint[1:]}")
        with levels.within(have, loaded.name), levels.within(effect, f"{loaded.name}'s {label}", declared=True):
            return function(*arguments, **keywords)
    return contributed


def _gone(error):
    return (UniverseGone if isinstance(error, agent_files.UniverseGone) else AgentGone)(str(error))


class _Points:
    """One group of extension points; each method checks the manifest's `extends` first."""

    def __init__(self, loaded):
        self._loaded = loaded

    def _allow(self, point):
        if point not in self._loaded.manifest.extends:
            raise Error(f'{self._loaded.name} registers {point} but its plugin.json does not list it in "extends"')
        return self._loaded.registrations


class Cli(_Points):
    def command(self, name, configure, run, cli_run=None, *, effect="act"):
        """An `mv2 NAME` command, shaped like the tools: configure(parser), run(root, **arguments)
        returning a record, and optionally cli_run(root, **arguments) returning readable text.
        `effect` (1.13) is its class: observe, spend or act (the default). It runs only where the plugin's
        level reaches it, and an API call above it, made inside it, is refused."""
        effect = _effect(effect)
        registrations = self._allow("cli")
        if name not in self._loaded.manifest.commands:
            raise Error(f'{self._loaded.name} registers command {name!r}; declare it in plugin.json "commands"')
        if not callable(configure) or not callable(run) or (cli_run is not None and not callable(cli_run)):
            raise Error("configure, run and cli_run must be functions")
        root_of = lambda arguments, keywords: Path(arguments[0] if arguments else keywords.get("root") or _root(None))
        label = f"command {name}"
        registrations.commands[name] = loader.Command(
            name, configure, _contribution(self._loaded, effect, label, run, root_of),
            _contribution(self._loaded, effect, label, cli_run, root_of) if cli_run is not None else None)


class Bootstrap(_Points):
    def line(self, text):
        """One line appended to every agent's bootstrap in universes where the plugin is on.

        At most 2 lines and 300 characters per plugin: the bootstrap stays short."""
        registrations = self._allow("bootstrap")
        if not isinstance(text, str) or len(text.strip().splitlines()) != 1:
            raise Error("A bootstrap line must be one line of text")
        lines = [*registrations.bootstrap, text.strip()]
        if len(lines) > BOOTSTRAP_LINES or sum(map(len, lines)) > BOOTSTRAP_CHARACTERS:
            raise Error(f"A plugin adds at most {BOOTSTRAP_LINES} bootstrap lines and "
                        f"{BOOTSTRAP_CHARACTERS} characters")
        registrations.bootstrap.append(text.strip())


class Doctor(_Points):
    def check(self, function):
        """function(universe: Universe) -> list of problems as sentences, for `mv2 doctor`. Usable as a decorator."""
        self._allow("doctor").doctor.append(function)
        return function


class Dashboard(_Points):
    def column(self, key, title, width, value, *, compact=False, flexible=False, group=None, fallback=None,
               replaces=None):
        """An agent column views can name as KEY (while unique) or PLUGIN:KEY.

        value(row) -> str for an agent row; group(row) -> str for a subverse row
        (blank without it). `compact` keeps it in narrow tables. The row is a copy of the agent's listing row
        of its own, nested records included, so changing it changes nothing in the dashboard; the keys promised
        for 1.x are listed in docs/develop/plugins.md. value runs on every refresh, off the
        dashboard's event loop and within 2 s, so keep it cheap.

        fallback="KEY" (1.13): a row value(row) gives None for draws that core column's cell instead.
        replaces="KEY" (1.13): the column stands in for that core column wherever a view lists it, where this
        plugin is on (implying fallback=KEY unless another is given). Name, Live, Status and Focus can't be
        replaced: asking is a problem doctor and the Plugins screen show, and the column loads without it."""
        registrations = self._allow("dashboard.column")
        if not isinstance(key, str) or not key.replace("_", "").replace("-", "").isalnum():
            raise Error("A column key is letters, digits, hyphens and underscores")
        if not callable(value) or (group is not None and not callable(group)):
            raise Error("value and group must be functions of the row")
        if not isinstance(width, int) or isinstance(width, bool) or not 1 <= width <= 120:
            raise Error("A column width is 1 to 120")
        for name, given in (("fallback", fallback), ("replaces", replaces)):
            if given is not None and (not isinstance(given, str) or not given):
                raise Error(f"{name} is a core column's key, such as 'context'")
        fallback = loader.CORE_COLUMN_ALIASES.get(fallback, fallback)
        replaces = loader.CORE_COLUMN_ALIASES.get(replaces, replaces)
        if replaces in loader.ATTENTION_COLUMNS:
            registrations.problems.append(
                f"{self._loaded.name}'s column {key} can't replace {replaces.title()}: Name, Live, Status and Focus "
                f"always show core's own")
            replaces = None
        label = f"column {key}"  # drawn on every refresh: observe, so a column can't act
        registrations.columns[key] = loader.Column(
            key, str(title), width, _declared(self._loaded, "observe", label, value), bool(compact), bool(flexible),
            _declared(self._loaded, "observe", label, group) if group is not None else None,
            fallback or replaces, replaces)

    def panel(self, kind, render=None, *, title=None, auto=False):
        """A local view widget type a view names as `kind` (or PLUGIN:kind).

        render(PanelContext) returns Markdown, Table, Artifacts or a list of them
        (API 1.5): plain data the dashboard draws, refreshed with the agent list,
        off its event loop and within 2 s. With auto=True the panel also shows at
        the end of every scope's local view where the plugin is on, unless that
        view's "plugin_panels" leaves it out. `title` defaults to the plugin's name.

        The older form, render="module:Class" (a Panel class with parse and
        compose, which imports the dashboard), still works. Usable as a decorator factory."""
        if render is None:
            return lambda decorated: self.panel(kind, decorated, title=title, auto=auto)
        registrations = self._allow("dashboard.panel")
        if isinstance(render, str):
            registrations.panels[str(kind)] = _reference(render)
            return render
        if not callable(render):
            raise Error('A panel renders with a function of its context, or names "module:Class"')
        registrations.data_panels[str(kind)] = loader.DataPanel(
            str(kind), _declared(self._loaded, "observe", f"panel {kind}", render),
            None if title is None else str(title), bool(auto))
        return render

    def inspector(self, function):
        """function(row) -> a line for the agent inspector, or None. Usable as a decorator."""
        self._allow("dashboard.inspector").inspector.append(_declared(self._loaded, "observe", "inspector line",
                                                                      function))
        return function

    def theme(self, colors):
        """A palette by theme.py name ({"BLUE": "#89b4fa"}), used where plugins.json names this plugin as `theme`."""
        registrations = self._allow("dashboard.theme")
        if not isinstance(colors, dict):
            raise Error("A theme maps color names to #rrggbb values")
        registrations.theme = dict(colors)

    def settings(self, fields=None, *, screen=None):
        """This plugin's settings in the dashboard, opened from the plugin settings screen (P) (API 1.5).

        Without this, the dashboard builds fields from the plugin's settings
        schema. `fields` (a list of Field) chooses and labels them instead, with
        the same look and checks. `screen="module:Class"` is the plugin's own
        screen for settings fields cannot express, built as Class(root=scope,
        backend=app.backend); a string it dismisses with becomes the status line."""
        self._allow("dashboard.settings")
        if (fields is None) == (screen is None):
            raise Error("settings() takes either fields or screen")
        registrations = self._loaded.registrations
        if screen is not None:
            registrations.settings_screen = _reference(screen)
            return
        fields = list(fields)
        if not fields or not all(isinstance(item, Field) for item in fields):
            raise Error("settings(fields=...) takes a list of api.Field")
        if self._loaded.manifest.settings is None:
            raise Error(f'{self._loaded.name} shows settings fields but declares no "settings" in plugin.json')
        registrations.settings_fields = fields

    def action(self, name, function=None, *, effect="act"):
        """A command palette entry, "PLUGIN: name", for something that is not a setting (API 1.5).

        function(context) runs off the screen's event loop and may return a
        status line; context.row is a copy of the selected row (or None),
        context.scope the selected universe's Path. It runs only where the plugin
        is on, and where its level reaches `effect` (1.13; act unless declared).
        Usable as a decorator factory."""
        if function is None:
            return lambda decorated: self.action(name, decorated, effect=effect)
        effect = _effect(effect)
        registrations = self._allow("dashboard.action")
        if not isinstance(name, str) or not name.strip() or not callable(function):
            raise Error("action(name, function) needs a name and a function")
        root_of = lambda arguments, keywords: Path(getattr(arguments[0], "scope", None) or _root(None))
        registrations.actions[name.strip()] = _contribution(self._loaded, effect, f"action {name.strip()}", function,
                                                            root_of)
        return function

    def screen(self, name, reference):
        """A Textual screen by "module:Class", opened from the command palette as "PLUGIN: NAME".

        The dashboard builds it as Class(root=Path, backend=app.backend): `root` is
        the selected universe, where the plugin is on. Then it sets `.row` (1.25):
        a copy of the highlighted agent's row, or None on a group's row, readable
        from compose or on_mount on. A screen does its file and tool work in
        workers, as the dashboard's own screens do."""
        self._allow("dashboard.screen").screens[str(name)] = _reference(reference)


@dataclass(frozen=True)
class Capability:
    """A capability's answer for one session: supported, unavailable or error, why, and how."""
    state: str
    reason: str = ""
    mechanism: str | None = None

    def __post_init__(self):
        if self.state not in ("supported", "unavailable", "error"):
            raise Error("A capability is supported, unavailable or error")


class Launch(_Points):
    def contribute(self, family, function=None):
        """function(LaunchInfo) -> Contribution or None, for every launch of a `family` harness
        (claude, codex, pi or agy) in universes where the plugin is on. From 1.23 the manifest must name that
        harness when it names any (the permission "harness.FAMILY"). It runs in the process that
        launches, within 2 s; it may not set MV2_* variables. Usable as a decorator factory."""
        if function is None:
            return lambda decorated: self.contribute(family, decorated)
        registrations = self._allow("launch")
        if family not in manifest.FAMILIES or not callable(function):
            raise Error(f"contribute(family, function): family is {', '.join(manifest.FAMILIES)}")
        if not self._loaded.manifest.launches(family):
            raise Error(f"contribute({family!r}, ...): the manifest doesn't name {family}; add the permission "
                        f"\"harness.{family}\"")
        registrations.launch.setdefault(family, []).append(function)
        return function


class Capabilities(_Points):
    def add(self, name, function=None):
        """A capability `mv2 capabilities` reports for every agent here: function(SessionInfo) -> Capability.
        Names mv2 answers itself are refused."""
        if function is None:
            return lambda decorated: self.add(name, decorated)
        registrations = self._allow("capabilities")
        if not isinstance(name, str) or not name or not callable(function):
            raise Error("add(name, function) needs a capability name and a function")
        declared = _declared(self._loaded, "observe", f"capability {name}", function)
        registrations.capabilities[name] = lambda info: _capability(declared(info))
        return function


def _capability(answer):
    if not isinstance(answer, Capability):
        raise TypeError("a capability function returns api.Capability")
    return answer.state, answer.reason, answer.mechanism


class Usage(_Points):
    def adjust(self, function):
        """function(SessionInfo, usage) -> usage: change what `mv2 get-usage` and the dashboard report,
        after the harness has measured it. Return the record unchanged when there is nothing to do."""
        self._allow("usage").usage.append(_declared(self._loaded, "observe", "usage adjustment", function))
        return function


class Statusline(_Points):
    def write(self, agent, name, text):
        """Show `text` as status-line item `name` for `agent` (an Agent, or its directory); empty removes it.
        The item must be declared in plugin.json `statusline`."""
        self._allow("statusline")
        if name not in {item.name for item in self._loaded.manifest.statusline}:
            raise Error(f'{self._loaded.name} writes status-line item {name!r}; declare it in plugin.json "statusline"')
        harness.write_item(agent.directory if isinstance(agent, Agent) else agent, name, text)


@dataclass(frozen=True)
class Event:
    """One recorded event, as a handler receives it. `age` is seconds since it happened, when it is read."""
    type: str
    seq: int
    at: str
    universe: "Universe"
    agent: dict | None = None  # {"id", "name"}
    launch: str | None = None
    data: dict = field(default_factory=dict)
    age: float = 0.0


class Events(_Points):
    def on(self, kind, function=None):
        """Run function(Event) in the plugin host for each event of `kind` (a type or a pattern such as
        "agent.*") in universes where the plugin is on. The manifest's `events` must subscribe to it,
        which is what makes mv2 record it. Handlers may see an event more than once (after a restart):
        make them idempotent, and skip old events by `event.age`. Usable as a decorator factory."""
        if function is None:
            return lambda decorated: self.on(kind, decorated)
        registrations = self._allow("events")
        import fnmatch
        if not any(fnmatch.fnmatchcase(kind, pattern) for pattern in self._loaded.manifest.events):
            raise Error(f'{self._loaded.name} handles {kind!r} events; subscribe to them in plugin.json "events"')
        if not callable(function):
            raise Error("on(kind, function) needs a function")
        registrations.handlers.append((kind, function))
        return function

    def emit(self, kind, data=None, universe=None, agent=None):
        """Record a PLUGIN.kind event in a universe's journal, for any plugin that subscribes to it."""
        from . import events
        if not isinstance(kind, str) or not kind or "." in kind:
            raise Error("emit(kind): a short name; it is recorded as PLUGIN.kind")
        events.emit(_root(universe), f"{self._loaded.name}.{kind}",
                    agent={"id": agent.id, "name": agent.name} if isinstance(agent, Agent) else agent, data=data)


@dataclass(frozen=True)
class Field:
    """One setting on a plugin's settings screen: where it lives in the file and how it is edited.

    path: dotted key ("default.budget"). kind: text, int, float, bool or choice
    (`options` its values). A blank field means the setting's default, shown as
    `placeholder`; clearing one removes the key."""
    path: str
    label: str
    kind: str = "text"
    options: tuple = ()
    placeholder: str = ""
    help: str = ""

    def __post_init__(self):
        if self.kind not in ("text", "int", "float", "bool", "choice"):
            raise Error("A field's kind is text, int, float, bool or choice")
        if self.kind == "choice" and not self.options:
            raise Error("A choice field needs its options")
        if not isinstance(self.path, str) or not self.path or self.path.startswith("schema"):
            raise Error("A field's path is a dotted settings key (not schema)")


@dataclass(frozen=True)
class Markdown:
    """A block of Markdown in a plugin panel. Links are not opened automatically."""
    text: str


@dataclass(frozen=True)
class Table:
    """A table in a plugin panel: column titles, and rows of the same length. Cells are literal text."""
    columns: tuple
    rows: tuple = ()


@dataclass(frozen=True)
class Artifact:
    """A file in a plugin panel's Artifacts: a path relative to the universe directory."""
    label: str
    path: str
    description: str = ""


@dataclass(frozen=True)
class Artifacts:
    items: tuple


@dataclass(frozen=True)
class PanelContext:
    """What a panel's render receives. `agents` are the scope tree's agents, empty without agents.read."""
    universe: "Universe"
    widget: dict
    agents: tuple
    plugins: frozenset


def _blocks(result, title):
    """For core (plugins.panel_blocks), not plugins: a render's result as the dashboard's widget objects ({"type": "markdown"|"table"|"artifacts", ...}).
    Raises Error naming what cannot be drawn."""
    items = result if isinstance(result, (list, tuple)) else [result]
    found = []
    for item in items:
        if isinstance(item, Markdown):
            found.append({"type": "markdown", "title": title, "text": str(item.text)})
        elif isinstance(item, Table):
            columns = [str(column) for column in item.columns]
            rows = [[str(cell) for cell in row] for row in item.rows]
            if not columns or any(len(row) != len(columns) for row in rows):
                raise Error("a Table needs columns, and rows of the same length")
            found.append({"type": "table", "title": title, "columns": columns, "rows": rows})
        elif isinstance(item, Artifacts):
            entries = []
            for entry in item.items:
                entry = Artifact(**entry) if isinstance(entry, dict) else entry
                if not isinstance(entry, Artifact):
                    raise Error("Artifacts holds Artifact(label, path, description) items")
                entries.append({"label": str(entry.label), "path": str(entry.path),
                                "description": str(entry.description)})
            found.append({"type": "artifacts", "title": title, "items": entries})
        else:
            raise Error(f"a panel renders Markdown, Table or Artifacts, not {type(item).__name__}")
    return found


def _panel_context(loaded, root, widget, rows, plugins_on):
    """For core (plugins.panel_context), not plugins: the PanelContext a data panel of `loaded` gets at `root`."""
    mv = Plugin(loaded)
    agents = tuple(Agent(dict(row), mv) for row in rows if "id" in row and "name" in row and "universe" in row) \
        if mv.can("agents.read") else ()
    return PanelContext(mv.universe(root), dict(widget or {}), agents, frozenset(plugins_on))


def _set_event():
    import threading
    signal = threading.Event()
    signal.set()
    return signal


@dataclass
class ServiceContext:
    """What a service's start() receives: the universes the host runs for, and an event set when it must stop.
    `caught_up` (1.22) is set once this plugin's handlers have handled every event recorded before the service
    started, in each of its universes: those the host publishes only after it starts, from what agents staged while
    it wasn't running, included. Set at once for a plugin with no handlers; a handler still on an event from before
    holds it until it finishes or is given up on. Wait on it with a bound. A context made by hand is caught up."""
    universes: list
    stopping: object  # threading.Event
    log: object = None
    caught_up: object = field(default_factory=_set_event)  # threading.Event


class Helpers(_Points):
    def command(self, name, *arguments, universe=None):
        """The argv that runs this plugin's helper action `name` (to start a sibling, e.g. a detached worker), with
        the mv2 running this plugin, not whichever the interpreter finds."""
        if name not in self._loaded.registrations.helpers:
            raise Error(f"{self._loaded.name} has no helper action {name!r}")
        scope = ["-u", str(_root(universe))] if universe is not None else []
        return loader.module_command("multiverse.plugins", *scope, "run", self._loaded.name, name, *arguments)

    def action(self, name, function=None, *, effect="act"):
        """`python -m multiverse.plugins run PLUGIN NAME ARGS...` runs function(ARGS) -> exit code.
        Harness extensions call mv2 this way. It runs only where the plugin's level reaches `effect`
        (1.13; act unless declared), in the universe the helper runs for. Usable as a decorator factory."""
        if function is None:
            return lambda decorated: self.action(name, decorated, effect=effect)
        effect = _effect(effect)
        registrations = self._allow("helper")
        if not isinstance(name, str) or not name or not callable(function):
            raise Error("action(name, function) needs a name and a function")
        registrations.helpers[name] = _contribution(self._loaded, effect, f"helper action {name}", function,
                                                    lambda arguments, keywords: _root(None))
        return function


def _reference(value):
    if not isinstance(value, str) or ":" not in value:
        raise Error('Name dashboard code as "module:Class" inside the plugin')
    return value


class Files:
    """mv2's own file protocol, for a plugin's state: whole-file JSON writes and exclusive locks."""

    @staticmethod
    def read_json(path):
        """A JSON file's value; raises Error when it is missing or not JSON."""
        from ..store import read
        return _call(read, path)

    @staticmethod
    def write_json(path, value):
        """Write JSON so a reader sees the old or the new file, never part of one. Its missing parents are made,
        but never an agent's folder (state/agents/<id>) or, for a plugin's state (state/plugins/...), its
        universe's root: AgentGone or UniverseGone for one that is gone, and nothing is made."""
        return _call(agent_files.write_json, path, value)

    @staticmethod
    @contextmanager
    def lock(path):
        """An exclusive lock on `path` while the `with` block runs, across processes (it waits). Its missing
        parents are made, as for write_json: AgentGone or UniverseGone for one that is gone."""
        with ExitStack() as stack:
            try:
                stack.enter_context(agent_files.lock(path))
            except agent_files.Gone as error:
                raise _gone(error) from error
            yield

    @staticmethod
    def ensure_dir(path):
        """Directory `path`, with its missing parents; returns it. Never an agent's folder or, for a plugin's state,
        its universe's root: below one, only while it exists (AgentGone or UniverseGone once it is gone). Use it,
        not a mkdir with parents, for anything under an agent or a plugin's state."""
        return _call(agent_files.ensure_dir, path)

    @staticmethod
    def now():
        """The time now, as mv2 records it (ISO 8601, UTC)."""
        from ..store import now
        return now()


files = Files()


class Text:
    """How mv2 shows text and numbers to people, so a plugin's screens and lines look like the rest (API 1.7)."""

    @staticmethod
    def clean(value):
        """Printable text only: terminal control characters become spaces."""
        from .. import display
        return display.clean(value)

    @staticmethod
    def tokens(value):
        """A token count as mv2 shows it: '82k', '8.2k', '1.0m' or a plain number."""
        from .. import display
        return display.tokens(value)


text = Text()


@dataclass(frozen=True)
class HarnessInfo:
    """A harness configured in a universe, as its launches see it."""
    name: str
    family: str          # claude, codex, pi, or "" for a custom command harness
    executable: str      # what a launch runs (harness.json's executable, else the default)
    unset_env: tuple     # variables a launch removes from its environment
    bridge: bool         # whether launches use mv2's bridge (an auto setting counts as on)
    settings: dict       # harness.json's settings, as written
    home: Path | None = None  # the harness's own data directory, where mv2 knows it (API 1.7):
                              # Claude's CLAUDE_CONFIG_DIR or ~/.claude, Codex's CODEX_HOME or ~/.codex,
                              # Pi's PI_CODING_AGENT_DIR when set; None otherwise. As this process's
                              # environment names it, or, asked for an agent (1.12), as its launches do
    storage: dict | None = None  # asked for an agent (1.12): its recorded storage variables for this harness,
                                 # each name to its value, or to None where the launch had it unset; None when
                                 # not asked for an agent, never launched, or not proven


def _agent_storage(agent, harness, family, keys):
    """(home, storage) of an agent's harness as its launches use them, from its records only.

    storage: the environment that selects the same store as the agent's launches: its storage variables (`keys`)
    as the shared evidence records them (universe.storage: the storage map, or the legacy launch evidence a resume
    adopts), each to its value or to None where the launch had it unset, with what resolves them (see
    _replayable); None when that isn't proven. A value and an absence stay apart even where they name one
    directory: an explicit CLAUDE_CONFIG_DIR moves Claude's login and global config.

    home: the session home core recorded, else
    the storage its next resume would replay (universe.storage, which lifecycle shares: the storage map, or the
    legacy launch evidence a resume adopts; a variable recorded as unset is its default under the launch's HOME,
    which must be recorded too). None (unknown) when a launched agent has no such proof, or a record can't be
    read. Only an agent that was never launched (no launch evidence of any kind: see _never_launched), so
    nothing of it in any store yet, gets this process's environment."""
    if not isinstance(agent, Agent):
        hint = f"mv.universe(universe).agent({agent!r})" if isinstance(agent, str) else "mv.universe(universe).agent(NAME)"
        raise Error(f"agent must be an Agent, not {type(agent).__name__}: pass {hint}")
    if agent.harness != harness:
        raise Error(f"{agent.name} runs harness {agent.harness!r}, not {harness!r}")
    from ..store import read
    try:
        properties = retry_missing(lambda: read(agent.directory / "properties.json"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(properties, dict):
        return None, None
    from ..universe import storage
    recorded = storage.recorded_environment(agent.directory, properties, family, keys)
    values = (_replayable(family, recorded, keys, properties.get("workspace"))
              if recorded is not None and keys and all(key in recorded for key in keys) else None)
    home = properties.get("native_session_home")
    if isinstance(home, str) and home:
        return Path(home), values
    if recorded is not None:
        if values is None:
            return None, None  # a value whose context isn't recorded: its home isn't known either
        return _recorded_home(family, {key: value for key, value in values.items() if value}), values
    if _never_launched(agent.directory, properties):
        return _harness_home(family), None  # nothing of it in any store yet: where this process's would put it
    return None, None


from ..runtime.run_environment import HOME_VARIABLES as _HOME_VARIABLES


def _replayable(family, recorded, keys, workspace):
    """The storage variables `keys` from `recorded`, as an environment that selects the same store wherever it is
    replayed, or None when what resolves them isn't recorded. A relative value is joined, lexically as Claude's
    path.resolve does (no symlink resolution), to the directory it was set from: the agent's recorded workspace,
    where its launches start. An unset (None) or empty home variable stays as recorded and brings the launch's
    proven HOME, under which its default lies. Unset, empty and set stay apart."""
    from ..runtime.run_environment import replayable
    return replayable(family, recorded, keys, workspace)


def _recorded_home(family, recorded):
    """A family's home from recorded launch values alone: its variable, else its default under the recorded
    launch HOME; None when neither is recorded (never this process's HOME or ~)."""
    variable, default = _HOME_VARIABLES.get(family, (None, None))
    if variable and recorded.get(variable):
        return Path(recorded[variable])
    if default and recorded.get("HOME"):
        return Path(recorded["HOME"]) / default
    return None


_LAUNCH_PROPERTIES = ("native_session_id", "native_session_home", "native_storage_environment",
                      "native_service_identity", "native_environment")


def _never_launched(directory, properties):
    """Whether an agent has no launch evidence of any kind: none of the launch properties, a runtime record that
    is missing or empty, no session journal, and no launch records. An older plain launch may have records but no
    bound session, and a damaged runtime is still a launch, so no one of these alone decides it."""
    if any(properties.get(key) not in (None, "", {}) for key in _LAUNCH_PROPERTIES):
        return False
    from ..store import read
    directory = Path(directory)
    try:
        runtime = directory / "runtime.json"
        if exists_replaced(runtime) and retry_missing(lambda: read(runtime)) != {}:
            return False
        try:
            (directory / "sessions.jsonl").stat()
        except FileNotFoundError:
            pass  # Append-only: a missing journal was never replaced.
        else:
            return False
        launches = directory / "launches"
        return not launches.exists() or (launches.is_dir() and not any(launches.iterdir()))
    except (OSError, ValueError):
        return False


def _harness_home(family, environment=None):
    """A harness family's data directory as this process's environment names it (or `environment`), or None."""
    source = os.environ if environment is None else environment
    if family == "claude":
        from ..harnesses.claude import claude_home
        return claude_home(source)
    if family == "codex":
        return Path(source.get("CODEX_HOME") or "~/.codex").expanduser()
    if family == "pi" and source.get("PI_CODING_AGENT_DIR"):
        return Path(source["PI_CODING_AGENT_DIR"]).expanduser()
    if family == "agy":
        from ..harnesses.agy import storage as agy_storage
        return agy_storage.agy_home(source)
    return None


class SettingsAccess:
    """This plugin's `plugin-settings/NAME.json` in a universe."""

    def __init__(self, loaded):
        self._loaded = loaded

    def _universe(self, universe):
        return _root(universe)

    def read(self, universe=None):
        """The settings in effect: (values, problem). values is {} while problem says why they cannot be used."""
        found = settings_files.read(self._universe(universe), self._loaded.manifest,
                                    self._loaded.registrations.settings_check)
        return found.values, found.problem

    def edit(self, changes, universe=None):
        """Change only the named settings ({"default.budget": 60000}, or api.DELETE to remove one)."""
        if self._loaded.manifest.settings is None:
            raise Error(f'{self._loaded.name} declares no "settings" in plugin.json')
        root = self._universe(universe)
        with _acting(self._loaded, "act", root, "editing its settings"):
            found = _call(settings_files.edit, root, self._loaded.manifest, changes,
                          self._loaded.registrations.settings_check)
        return found.values

    def check(self, function):
        """function(settings), or function(settings, universe directory), raises ValueError naming what is
        wrong. It sees the whole file. It may return a list of strings, notes that keep the settings usable and
        that mv2 plugins info and settings show (1.15). Usable as a decorator."""
        self._loaded.registrations.settings_check = _declared(self._loaded, "observe", "settings check", function)
        return function

    def migrate(self, function):
        """function(data, source) brings older settings to this version: on first use, and for `mv2 plugins migrate`.

        `source` is the settings version the file was written for (a number), or
        "legacy" for the pre-plugin file plugin.json names (settings.legacy). It
        returns the new settings (with "schema" set to the current version). For
        "legacy" it may return (settings, on): on (true or false) also sets the
        plugin's switch in that universe's plugins.json, whatever it said before.
        It runs with that universe as the API's. Usable as a decorator."""
        self._loaded.registrations.settings_migrate = _declared(self._loaded, "observe", "settings migration",
                                                                function)
        return function


@contextmanager
def _acting(loaded, level, universe, what):
    """Run an API call of class `level` for `loaded` in `universe`: refused (AccessDenied) above its level
    there or above its own declared class; core's dispatch inside sees the same limit."""
    root = universe.path if isinstance(universe, Universe) else Path(universe)
    with levels.within(_level_here(loaded, root), loaded.name):
        try:
            levels.require(level, what)
        except levels.Denied as error:
            raise AccessDenied(str(error)) from None
        yield


class _Effect:
    """mv.effect(level): the class of the plugin's own functions, as a decorator or a with-block (1.13)."""

    def __init__(self, loaded, level):
        self._loaded, self.level = loaded, _effect(level)
        self._stack = []

    def __call__(self, function):
        label = f"{self._loaded.name}'s {getattr(function, '__name__', 'code')}"
        if inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
            # Its body runs a step at a time, between the caller's own code: a limit held across those pauses
            # would limit the caller too, and one released between them wouldn't limit the body at all.
            raise Error(f"mv.effect can't declare {label}, a generator: declare the function that uses it, or wrap "
                        f"its body in `with mv.effect(...)`")
        if inspect.iscoroutinefunction(function):
            @functools.wraps(function)
            async def awaited(*arguments, **keywords):  # the limit holds until the coroutine's body ends
                with levels.within(self.level, label, declared=True):
                    return await function(*arguments, **keywords)
            return awaited

        @functools.wraps(function)
        def declared(*arguments, **keywords):
            with levels.within(self.level, label, declared=True):
                return function(*arguments, **keywords)
        return declared

    def __enter__(self):
        context = levels.within(self.level, f"{self._loaded.name}'s code", declared=True)
        context.__enter__()
        self._stack.append(context)
        return self

    def __exit__(self, *details):
        return self._stack.pop().__exit__(*details)


def _root(universe):
    if isinstance(universe, Universe):
        return universe.path
    from .. import universe as universes
    return _call(universes.resolve, universe)


class Plugin:
    """What register(mv) receives: this plugin's identity, its extension points and the client."""

    def __init__(self, loaded):
        self._loaded = loaded
        manifest = loaded.manifest
        self.name, self.version, self.directory = manifest.name, manifest.version, manifest.directory
        self.cli, self.bootstrap, self.doctor = Cli(loaded), Bootstrap(loaded), Doctor(loaded)
        self.dashboard = Dashboard(loaded)
        self.settings = SettingsAccess(loaded)
        self.launch, self.capabilities, self.usage = Launch(loaded), Capabilities(loaded), Usage(loaded)
        self.statusline, self.helper = Statusline(loaded), Helpers(loaded)
        self.events = Events(loaded)

    def service(self, start, stop=None):
        """Long-running work in the plugin host: start(ServiceContext) runs in a thread of the plugin's own
        worker process until it returns or context.stopping is set; stop() is called when the host stops it.
        A service that crashes is restarted with backoff, at most 3 times in 5 minutes."""
        if "service" not in self._loaded.manifest.extends:
            raise Error(f'{self.name} registers a service but its plugin.json does not list "service" in "extends"')
        if not callable(start) or (stop is not None and not callable(stop)):
            raise Error("service(start, stop) needs functions")
        self._loaded.registrations.services.append((start, stop))
        return start

    def updated(self, function):
        """function(universe, deadline) runs once per universe (its folder, a pathlib.Path) each time mv2 update runs,
        with the code it just installed (1.28): last in `mv2 plugins migrate --apply`, after the settings migrations, in
        the updated universe and each subverse where the plugin is on and trusted, with that universe as the API's.
        `deadline` is a time.monotonic() value; mv2 stops waiting there, so do one small piece at a time, never wait on
        a lock other work may hold long, and leave what's left for the plugin's next use. Whether there is anything to
        do is the plugin's to decide. What it prints goes to stderr, since updaters read stdout as JSON: a program it
        starts must not write to stdout either. A step that raises or doesn't finish is named by mv2 doctor there until
        it succeeds; mv2 plugins migrate --apply runs it again. Needs "updated" in plugin.json's extends. Usable as a
        decorator."""
        if "updated" not in self._loaded.manifest.extends:
            raise Error(f'{self.name} registers an update step but its plugin.json does not list "updated" in '
                        '"extends"')
        if not callable(function):
            raise Error("updated(function) needs a function")
        self._loaded.registrations.updated = _declared(self._loaded, "observe", "update step", function)
        return function

    def update_done(self, universe=None):
        """Say that what this plugin's update step left in `universe` (default: the API's) is done (1.28), as when
        the plugin finished it at its next use: mv2 doctor stops naming the step there. Raises Error when that
        can't be recorded."""
        from .. import plugins as core_plugins
        problem = core_plugins.update_step_done(_root(universe), self.name)
        if problem is not None:
            raise Error(f"mv2 could not record that {self.name}'s update step is done: {problem}")

    @property
    def process(self):
        """cli, dashboard, host or helper."""
        return loader.process

    def can(self, permission):
        return self._loaded.manifest.permitted(permission)

    def access(self, universe=None):
        """The access level this plugin has in `universe` (1.13): observe, spend or act, or None where it is off.
        Register or offer only what fits it."""
        return _level_here(self._loaded, _root(universe))

    def effect(self, level):
        """Declare the class of the plugin's own code (1.13): `@mv.effect("observe")` on a function, or
        `with mv.effect("observe"):`. An API call above it, made inside, is refused. It follows a context
        variable, not threads the plugin starts itself. An async function stays declared until its body ends,
        across its awaits; a generator can't be declared, since its body runs between the caller's own code
        (wrap its body in `with mv.effect(...)` instead)."""
        return _Effect(self._loaded, level)

    def universe(self, path=None):
        """A universe: `path`, else the one this process works in (MV2_UNIVERSE, else the current directory)."""
        return Universe(_root(path), self)

    def agent_at(self, directory):
        """The agent whose directory (state/agents/<id>) this is, in whichever universe holds it (needs agents.read)."""
        directory = Path(directory).resolve()
        root = directory.parent.parent.parent
        if directory.parent.name != "agents" or not is_file_replaced(root / "universe.json"):
            raise Error(f"{directory} is not an agent's directory")
        return self.universe(root).agent(directory.name)

    def in_agent_session(self, universe=None):
        """Whether this process runs inside an agent's session (1.21): mv2's launch markers, or an agent's own tmux
        pane in that universe's tree (by default the universe this process is in), as core tells an agent from the
        person. For a command that only the person should run, such as one that shows a credential. A guard against
        mistakes, not a sandbox."""
        from ..runtime import agent_identity
        if agent_identity.runs_in_agent():  # a launch marker: no universe needed
            return True
        if universe is None:
            from .. import universe as universes
            try:
                root = universes.resolve()
            except Exception:
                return False  # no universe here: no agent's pane to be in
        else:
            root = _root(universe)
        return agent_identity.runs_in_agent(root=root)

    def current_agent(self):
        """The agent this process runs for (MV2_AGENT_DIR, else MV2_AGENT_ID), or None outside an agent."""
        if os.environ.get("MV2_AGENT_DIR"):
            return self.agent_at(os.environ["MV2_AGENT_DIR"])
        identity = os.environ.get("MV2_AGENT_ID")
        return self.universe().agent(identity) if identity else None

    def harness_info(self, universe, harness, agent=None):
        """HarnessInfo for a harness configured in a universe (its harnesses/NAME/harness.json). With `agent`
        (an Agent of that harness; 1.12), `home` is the one that agent's launches use, from its records, not
        this process's environment, which a dashboard or the plugin host may not share with it."""
        from .. import harnesses
        root = _root(universe)
        # Without an agent it reads the universe's own harness definitions, which a plugin needs to configure
        # itself before it is turned on: outside the classes. For an agent it reads that agent's records: observe.
        with _acting(self._loaded, "observe", root, "harness_info for an agent") if agent is not None else ExitStack():
            adapter = _call(harnesses.load, root, harness)
        spec = getattr(adapter, "spec", {}) or {}
        settings = getattr(adapter, "settings", {}) or {}
        executable = (spec.get("spawn") or [None])[0]
        family = getattr(adapter, "family", "") or ""
        home, recorded = ((_harness_home(family), None) if agent is None
                          else _agent_storage(agent, harness, family, tuple(getattr(adapter, "storage_env", ()))))
        return HarnessInfo(harness, family, executable, tuple(spec.get("unset_env", ())),
                           bool(settings.get("inbox_bridge")), dict(settings), home, recorded)

    def state_dir(self, universe=None):
        """state/plugins/NAME/ of a universe, made on first use while the universe exists; UniverseGone once it
        was removed or moved (its root is never made again)."""
        root = _root(universe)
        return _call(agent_files.ensure_dir, root / "state" / "plugins" / self.name, root=root)

    def agent_state_dir(self, agent):
        """state/agents/<id>/NAME/ of an agent, made on first use while the agent's folder exists; AgentGone once
        it was removed or moved (its folder is never made again). Make what goes below it with
        api.files.ensure_dir, write_json or lock, never a mkdir with parents, which would bring a removed agent
        back as an orphan."""
        return _call(agent_files.ensure_dir, agent.universe.path / "state" / "agents" / agent.id / self.name)

    def log(self, text, universe=None):
        """Append a line to state/plugins/NAME/plugin.log; for a universe that is gone, nothing is written."""
        from ..store import now
        try:
            loader.append_log(self.state_dir(universe) / "plugin.log", f"{now()} {text}")
        except (OSError, ValueError):
            pass

    def _need(self, permission):
        if not self.can(permission):
            raise Error(f'{self.name} did not ask for permission {permission!r} in plugin.json')


class Universe:
    """A universe or subverse, as a plugin sees it."""

    def __init__(self, path, plugin):
        self.path, self._plugin = Path(path), plugin

    def __repr__(self):
        return f"Universe({str(self.path)!r})"

    def __eq__(self, other):
        return isinstance(other, Universe) and other.path.resolve() == self.path.resolve()

    def __hash__(self):
        return hash(self.path.resolve())

    @property
    def _meta(self):
        from ..store import read
        return _call(read, self.path / "universe.json")

    @property
    def id(self):
        return self._meta["id"]

    @property
    def name(self):
        return self._meta["name"]

    @property
    def parent(self):
        from .. import universe as universes
        found = universes.parent(self.path)
        return Universe(found, self._plugin) if found else None

    def subverses(self):
        from .. import universe as universes
        return [Universe(child, self._plugin) for child in universes.children(self.path)]

    def subverse(self, name, *, template=None, workspace=None):
        """Create a nested subverse here (1.24, needs universe.write); returns the new Universe.

        `template=None` copies this universe's definitions (as `mv2 subverse` does without `--template`);
        a template name or path installs that template cleanly. `workspace` overrides the inherited workspace.
        """
        self._plugin._need("universe.write")
        if not isinstance(name, str) or not name:
            raise Error("Subverse name must be a non-empty string")
        if template is not None:
            if isinstance(template, Path):
                template = str(template)
            elif not isinstance(template, str):
                raise Error("template must be a template name, path, or None")
        if workspace is not None:
            if isinstance(workspace, Path):
                workspace = str(workspace)
            elif not isinstance(workspace, str):
                raise Error("workspace must be a path or None")
        from .. import universe as universes
        from ..tools import subverse as subverse_tool
        with _acting(self._plugin._loaded, "act", self, "creating a subverse"):
            with universes.selection(self.path):
                record = _call(subverse_tool.run, self.path, name=name, template=template, workspace=workspace)
        return Universe(Path(record["universe"]), self._plugin)

    def secret(self, key):
        """This plugin's secret `key` here, or the nearest parent universe's (1.20): the value, for this plugin only.

        Only the plugin that declared it in its manifest reads it, while it is on and trusted here. Never log it,
        put it in an error, a record, a settings file or an agent's environment. Raises api.SecretMissing when it
        isn't set, naming how to set it; api.Error for a key it doesn't declare, or while it is off here."""
        from . import loader, secrets
        declared = {secret.key: secret for secret in self._plugin._loaded.manifest.secrets}
        if key not in declared:
            raise Error(f"{self._plugin.name} declares no secret {key!r} in its manifest")
        name = self._plugin.name
        with _acting(self._plugin._loaded, "observe", self, "reading its secret"):
            found = _call(loader.entry, self.path, name)
            if not found.on or found.state not in ("on", "loaded", "unusable"):  # off, untrusted or changed here
                raise Error(f"{name} is not on and trusted in {self.path}, so it can't read its secrets there")
            try:
                value = secrets.read(self.path, name, key)
            except secrets.SecretsError as error:
                raise Error(f"{name}'s {declared[key].label} can't be read: {error}") from None
        if value is None:
            raise SecretMissing(f"{name}'s {declared[key].label} isn't set here: the person sets it with "
                                f"mv2 plugins secret {name} {key}, or with Enter on the Plugins screen")
        return value

    def harness(self, name):
        """A harness configured here (1.13): .info is what mv.harness_info(universe, name) gives, and
        .models() and .check() say which models it takes. An unknown name raises api.Error."""
        return Harness(self, name, self._plugin.harness_info(self, name))

    def agents(self, recursive=False, retired=True):
        """Agents with their state and reported work (needs agents.read); retired=False leaves retired ones out (1.26)."""
        self._plugin._need("agents.read")
        from ..tools import list_agents
        with _acting(self._plugin._loaded, "observe", self, "listing agents"):
            found = [Agent(row, self._plugin) for row in _call(list_agents.run, self.path, recursive=recursive,
                                                               json=True)]
        return [agent for agent in found if retired or not agent.retired]

    def agent(self, reference):
        """One agent by name, unique ID prefix or ID (needs agents.read)."""
        self._plugin._need("agents.read")
        from ..runtime import lifecycle
        from ..universe import agents
        with _acting(self._plugin._loaded, "observe", self, "reading an agent"):
            identity = _call(agents.directory, self.path, reference).name
            # Just this agent's row, built by the listing's own code: no other agent is observed. A record whose
            # own ID is not its directory's is not this agent, so it is never returned as one.
            rows = _call(lifecycle.listing, self.path, only=identity)
        for row in rows:
            if row.get("id") == identity:
                return Agent(row, self._plugin)
        raise Error(f"No agent named {reference} here")

    def agent_by_id(self, id):
        """One Agent by its full ID in this universe (1.22, needs agents.read).

        Reads the recorded name, harness, task and status. An absent status is "unknown". The Agent's live is
        None and its record leaves listing observations unset. Transcript and prompt reads work as on any
        Agent. Use reload() for a listing snapshot. An invalid ID or a missing or damaged record raises api.Error.
        """
        self._plugin._need("agents.read")
        from ..runtime import agent_policy
        from ..universe import agents
        with _acting(self._plugin._loaded, "observe", self, "reading an agent by ID"):
            properties, runtime = _call(agents.saved_by_id, self.path, id)
        status = runtime.get("status")
        # Its own record only (1.26): retired, and its successor as recorded; whom it succeeds needs the others'
        # records, so succeeds stays empty here, and reload() gives it.
        retired = agents.retired(properties)
        return Agent({"id": id, "name": properties["name"], "harness": properties["harness"],
                      "task": properties.get("task") or "", "summary": properties.get("summary") or "",
                      "phase": "retired" if retired else properties.get("phase"),
                      "workspace": properties.get("workspace"),
                      "native_session_id": properties.get("native_session_id"), "universe": str(self.path),
                      "runtime": runtime, "live": None, "retired": properties["retired"] if retired else None,
                      "successor": agent_policy.successor(properties),
                      "status": status if isinstance(status, str) and status else "unknown"}, self._plugin)

    def spawn(self, name, *, harness="codex", task=None, model=None, effort=None, wait=False):
        """Start a new agent (needs agents.control); returns it. `model` and `effort` (1.16) are that agent's own,
        used at each launch, never saved as the person's defaults."""
        self._plugin._need("agents.control")
        from ..tools import spawn
        with _acting(self._plugin._loaded, "act", self, "spawn"):
            _call(spawn.run, self.path, name=name, task=task, harness=harness, model=model, effort=effort, wait=wait)
        return self.agent(name)

    def catalog(self):
        """Skills, commands, workflows and harnesses here: [{kind, name, description, path}]."""
        from ..universe import catalog
        with _acting(self._plugin._loaded, "observe", self, "reading the catalog"):
            return _call(catalog.catalog, self.path)

    def command(self, name, arguments=""):
        """A command, workflow or skill's prompt text with `arguments` appended, as `mv2 command` prints it."""
        from ..universe import catalog
        with _acting(self._plugin._loaded, "observe", self, "reading a command"):
            return _call(catalog.command, self.path, name, arguments)

    def refresh(self, apply=False):
        """The template refresh plan, applied when `apply` (needs universe.write to apply)."""
        if apply:
            self._plugin._need("universe.write")
        from ..tools import refresh
        with _acting(self._plugin._loaded, "act" if apply else "observe", self, "applying a refresh" if apply else "a refresh plan"):
            return _call(refresh.run, self.path, apply=apply, json=True)

    def doctor(self):
        """mv2 doctor's result: {ok, problems} (needs agents.read)."""
        self._plugin._need("agents.read")
        from ..tools import doctor
        with _acting(self._plugin._loaded, "observe", self, "doctor"):
            return _call(doctor.run, self.path)


class SecretMissing(Error):
    """A secret the plugin declared isn't set here or in a parent universe (1.20); the message says how to set it."""


class TranscriptChanged(Error):
    """The transcript changed under a cursor (1.13). `reason`: "replaced" (the agent is on another generation
    now, after a /clear; `resume` is its start), "rewritten" (the bytes before the cursor changed; `resume` is the
    same place found again by the nearest ref, or None), or "diverged" (a row that was read is no longer on the
    history; `resume` is after the last row both histories share, for turns before the first one that changed, or
    None). With None, read again from the start and drop what you had. `generation` is the current one. Later 1.x
    minors may add reasons; treat an unknown one as "replaced"."""

    def __init__(self, message, *, reason, resume=None, generation=None):
        super().__init__(message)
        self.reason, self.resume, self.generation = reason, resume, generation


class TranscriptUnavailable(Error):
    """The transcript can't be read now (1.13). `retry`: True when trying again soon may work, unless `in_turn`
    is true; False when it stays unavailable until something is fixed (the message says what). `in_turn` (1.27):
    True when a normalized read with no explicit end (`before` or `tip`) was refused because the agent is in a
    turn — wait for `turn.ended` rather than polling tightly."""

    def __init__(self, message, *, retry=False, in_turn=False):
        super().__init__(message)
        self.retry = retry
        self.in_turn = bool(in_turn)


@dataclass(frozen=True, kw_only=True)
class Generation:
    """An earlier session this agent was on (a /clear, a fork, a fresh start), from its session lineage (1.13)."""
    generation: str                # token, accepted as generation= while readable
    native_id: str
    reason: str                    # the lineage's reason: "clear", "detected", "missing-conversation", ...
    ended_at: str                  # when the agent left it
    readable: bool | None          # its transcript can still be found; None: can't tell


@dataclass(frozen=True, kw_only=True)
class TranscriptInfo:
    """What `agent.transcript()` says about one generation of an agent's transcript (1.13). Cheap: a stat and the
    index's counts. Keep `end` and `history_version` with what you parsed, and skip work while both are
    unchanged."""
    state: str                     # "supported", "unavailable" or "error"; the rest is empty unless supported
    reason: str = ""
    retry: bool = False            # unavailable only for now (a conversation switch in progress): try again soon (1.19)
    format: str | None = None      # "claude-jsonl"
    version: str | None = None     # the harness version that wrote the newest row, where stored
    native_id: str | None = None
    generation: str | None = None  # opaque token: this native session in its recorded storage
    start: str | None = None       # cursor before the first row
    end: str | None = None         # cursor after the last complete row: unchanged means nothing new
    rows: int | None = None
    bytes: int | None = None
    updated_at: str | None = None
    tip: str | None = None         # the tip the counts below used (None: the newest leaf)
    gap: str | None = None         # ref of a parent the history needs and the harness never stored
    summary: str | None = None     # 1.14: ref of the harness's own compaction summary, when something before it was
    #                                never stored or is gone (then the only record of it; turns it covers can
    #                                still be on the history); else None
    turns: int | None = None
    context_rows: int | None = None
    context_turns: int | None = None
    context_start: str | None = None   # cursor before the first row in context (== start without a compaction)
    history_version: int | None = None  # rises when the history changes other than by growing
    stable_rows: bool = True       # a complete row never changes in place (it may be removed)
    earlier: tuple = ()            # Generation, oldest first


@dataclass(frozen=True, kw_only=True)
class Row:
    """One stored row of a transcript (1.13)."""
    cursor: str                    # the position after this row: after=row.cursor continues from it
    ref: str | None                # the harness's own ID for it (Claude's uuid); some rows have none
    kind: str                      # the stored type: "user", "assistant", "system/compact_boundary", ...
    label: str                     # prompt, mid_turn, tool_result, command, command_output, injected, compaction,
                                   # response or meta; treat a label a later minor adds as meta
    source: str | None = None      # prompt and mid_turn: who (human, plugin, peer, task-notification, ...)
    call_id: str | None = None     # tool_result and a skill's injected instructions: the tool call it answers
    abandoned: bool = False        # off the history for this tip
    in_context: bool = True        # kept by the latest compaction on the history
    stop: str | None = None        # an assistant row's stop reason, where stored
    ends_turn: bool = False        # a native turn-end row (Claude's system/turn_duration, or its
                                   # "[Request interrupted by user…" row)
    at: str | None = None
    size: int = 0                  # stored bytes
    data: dict | None = None       # the row as stored, a fresh copy per call; None over 16 MiB or unreadable
    format: str = ""
    turn: str | None = None        # 1.14: the id of core's turn it belongs to (Turn.id), for a row on the history
                                   # at the read's tip; None for an abandoned row


@dataclass(frozen=True, kw_only=True)
class RowPage:
    """A bounded page of rows, oldest first, or in history order for a history read (1.13)."""
    rows: tuple                    # Row
    next: str                      # cursor to continue after the last row (== `after` when nothing new)
    previous: str                  # cursor before the first row
    at_end: bool                   # nothing complete after `next` right now
    generation: str
    remaining: int | None = None
    tip: str | None = None         # history reads: the tip used
    gap: str | None = None         # history reads: as TranscriptInfo.gap
    summary: str | None = None     # history reads: as TranscriptInfo.summary (1.14)


@dataclass(frozen=True, kw_only=True)
class Turn:
    """Core's grouping of the history into prompt turns and command turns (1.13); it never spans generations."""
    id: str                        # its first row's ref ("@" + that row's cursor when it has none, stable while
                                   # its position survives); "preamble" for rows before the first turn
    kind: str                      # "prompt", "command" or "preamble"
    command: str | None = None     # a command turn's name, "/compact"
    args: str | None = None
    source: str | None = None
    at: str | None = None
    start: str = ""                # cursor before its first row
    end: str = ""                  # cursor after its last row
    rows: int = 0
    in_context: bool = True        # some of its rows are in context
    finished: bool | None = None   # None: can't be told
    preview: str = ""              # the prompt's or command's first 200 characters


@dataclass(frozen=True, kw_only=True)
class TurnPage:
    turns: tuple                   # Turn, oldest first
    next: str
    previous: str
    at_end: bool
    generation: str
    remaining: int | None = None
    tip: str | None = None
    gap: str | None = None
    summary: str | None = None     # as TranscriptInfo.summary (1.14)


class ModelsUnavailable(Error):
    """A harness that doesn't provide its models, or whose models can't be read now (1.13). A settings screen
    catches it and offers a free-form model field instead."""


@dataclass(frozen=True, kw_only=True)
class Model:
    """A model a harness takes, for the provider its launches use (1.13)."""
    id: str                          # the ID the harness sends for this provider
    name: str                        # display name
    family: str | None = None        # "opus", "sonnet", "haiku", "fable"
    aliases: tuple = ()              # names that resolve to it for this provider ("sonnet")
    efforts: tuple = ()              # the efforts it takes, low to high; () when it takes none, or when mv2 doesn't
                                     # know them (an unverified model the person's list names: ModelCheck.verified)
    default_effort: str | None = None   # the person's for it (harness.json), else the harness's, where known
    inputs: tuple = ("text",)        # "text", plus "image" where it takes images; () when mv2 doesn't know
    context_window: int | None = None
    long_context_window: int | None = None   # with the "[1m]" suffix, where the model supports it
    max_output_tokens: int | None = None
    default: bool = False            # the model the harness uses when none is given, where known
    hidden: bool = False


@dataclass(frozen=True, kw_only=True)
class ModelCatalog:
    """A harness's models (1.13).
    The catalog preserves mv2's table order even with `settings.models`, oldest first within each Claude Code family.
    Treat a source, provider, input or effort you don't know as an opaque name: later minors may add them."""
    models: tuple                    # Model; only those offered on `provider`
    free_form: bool                  # the harness also takes model IDs it doesn't list
    source: str                      # "table" (kept by mv2) or "native" (asked of the harness)
    version: str | None = None       # "table": the harness version it was taken from ("2.1.310")
    provider: str | None = None      # Claude: "first-party", "bedrock", "vertex", "foundry", "mantle", ...


@dataclass(frozen=True, kw_only=True)
class ModelCheck:
    """Whether a harness takes a model and effort, without spending anything (1.13)."""
    ok: bool
    model: str | None = None         # the resolved ID, when it resolves
    effort: str | None = None        # the effort a run would use: the given one when the model takes it, the
                                     # model's default_effort when none was given, None when it takes none or, under
                                     # the person's list of models, when that leaves it to the harness
    verified: bool = False           # True when the model is in mv2's table; False when ok only because the harness
                                     # also takes others, or the person's list names this one (reason says so)
    reason: str | None = None        # why not ok, or why ok is unverified


IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
IMAGE_BYTES = 5_000_000            # an image block's largest size: 5 MB, the model API's own limit


@dataclass(frozen=True)
class TextBlock:
    """Text in a Message (1.14)."""
    text: str


@dataclass(frozen=True)
class ImageBlock:
    """An image in a user Message (1.14): its media type (IMAGE_TYPES) and bytes, at most 5 MB."""
    media_type: str
    data: bytes


def _sender_kind(sender):
    """Who sent a message, from the marks mv2 saves with its sender (tools/send.py): mv2 for its own, plugin for a
    plugin's (its command an agent ran included), agent for an agent's or a command run in an agent's session, and
    person only for what the runtime treats as the person's own words."""
    from ..runtime.native import _person
    plugin = sender.get("plugin")
    if sender.get("core") is True and not sender.get("agent_process"):
        return "mv2"
    if isinstance(plugin, str) and manifest.NAME.fullmatch(plugin):
        return "plugin"
    if sender.get("agent_id") or sender.get("agent_process"):
        return "agent"
    return "person" if _person(sender) else "unknown"


def _sender(message):
    """A message's sender as mv2 recorded it, with its `kind`, and `universe` only for an agent's where recorded. One
    mv2 can't read is unknown."""
    sender = message.get("from") if isinstance(message.get("from"), dict) else {}
    kind = _sender_kind(sender)
    universe = sender.get("universe") if kind == "agent" and sender.get("agent_id") else None
    return {**sender, "kind": kind, "universe": universe if isinstance(universe, str) and universe else None}


def _listed(message):
    """One message as inbox() and history() list it."""
    return {**{key: message[key] for key in ("at", "from", "text", "delivery") if key in message},
            "from": _sender(message)}


@dataclass(frozen=True)
class Message:
    """One message a one-shot run builds (1.14): role "user" or "assistant", its blocks in order."""
    role: str
    blocks: tuple                    # TextBlock, ImageBlock (user messages only)


@dataclass(frozen=True, kw_only=True)
class Reply:
    """What a one-shot run answered (1.14)."""
    text: str
    model: str | None = None         # the model that answered
    usage: dict = field(default_factory=dict)  # tokens: input, output, cache_read, cache_write, where reported
    cost_usd: float | None = None    # the harness's own figure, where it reports one
    stop: str | None = None          # the stop reason ("end_turn", "max_tokens", ...)
    lost: tuple = ()                 # what the harness couldn't carry from the messages, one line each


@dataclass(frozen=True, kw_only=True)
class RunOptions:
    """What a one-shot run on a harness supports (1.14). Treat a format you don't know as one you can't pass."""
    supported: bool
    reason: str | None = None        # why not, when not supported
    images: bool = False             # image blocks are kept
    formats: tuple = ()              # native row formats a Row can be passed in ("claude-jsonl")
    transport_retries: tuple | None = None   # (lowest, highest) transport_retries the harness takes
    normalized_schemas: tuple = ()   # normalized schema_version values accepted as Turn items in run_once (1.27)
    normalized_media: bool = False   # whether normalized turns keep media in run_once (1.27)


@dataclass(frozen=True, kw_only=True)
class NormalizationOptions:
    """What transcript normalization a harness supports, per direction (1.27; observe)."""
    read_schema_versions: tuple = ()
    read_catalog_versions: tuple = ()
    write_schema_versions: tuple = ()
    write_catalog_versions: tuple = ()
    reason: str | None = None


@dataclass(frozen=True, kw_only=True)
class TargetProvenance:
    """Verified destination identity for restoring source-harness opaque payloads (1.27)."""
    account: str | None = None
    provider: str | None = None
    model: str | None = None


@dataclass(frozen=True, kw_only=True)
class NormalizedFile:
    """One generated session file, as a path relative to the harness's home and its bytes (1.27)."""
    path: str
    content: bytes


@dataclass(frozen=True, kw_only=True)
class NormalizedSession:
    """Resumable native session built in memory by harness.from_normalized() (1.27)."""
    native_id: str
    files: tuple                     # tuple[NormalizedFile, ...]
    lost: tuple = ()                 # what the target could not carry, one line each


@dataclass(frozen=True, kw_only=True)
class NormalizedTranscriptPage:
    """One bounded, whole-turn page of an agent's normalized transcript (1.27)."""
    transcript: object               # api.normalized.NormalizedTranscript
    next: str
    previous: str
    at_end: bool
    generation: str
    remaining: int | None = None

    @property
    def turns(self):
        return self.transcript.turns

    @property
    def lost(self):
        return self.transcript.lost

    @property
    def schema_version(self):
        return self.transcript.schema_version

    @property
    def catalog_version(self):
        return self.transcript.catalog_version


class RunError(Error):
    """A one-shot run that didn't answer (1.14). `kind`: rate_limit, usage_limit, refused, too_long,
    invalid_request, timeout, cancelled, unavailable or failed; treat one a later minor adds like failed.
    `retry_after` is seconds when the harness says, else None. For cancelled, `confirmed` is False when the stop
    couldn't be proved. The message carries the harness's own error text, never the run's input or reply."""

    def __init__(self, message, *, kind="failed", retry_after=None, confirmed=True):
        super().__init__(message)
        self.kind, self.retry_after, self.confirmed = kind, retry_after, confirmed


class AskError(Error):
    """An agent.ask that wasn't answered (1.22). `code` is the same for every harness, the most specific that's true:
    not_running (no harness runs for the agent: resume it), not_ready (its harness runs but isn't ready to answer
    yet, as just after a start: try again shortly, and stop after a while, since a launch that never gets ready looks
    the same), no_turn_yet (no finished turn to answer from yet, in this launch or in the conversation: ask after the
    next turn), not_settled (a conversation switch is unresolved), unchecked (mv2 can't use this harness version for
    side questions: not checked yet, or too old; an update may fix it), unsupported (the harness, or this launch of
    it, has none); those six ask the model nothing. timeout: asked, with no answer within mv2's wait; it may still
    come. failed: anything else. Read a code a later minor adds like failed. The message is mv2's reason, for people,
    not for matching. An agent that's gone raises api.Error, as any read of it does: that isn't a refusal."""

    def __init__(self, message, *, code="failed"):
        super().__init__(message)
        self.code = code


class Harness:
    """A harness configured in a universe (1.13): mv.universe(root).harness(NAME)."""

    def __init__(self, universe, name, info):
        self._universe, self.name, self.info = universe, name, info

    def __repr__(self):
        return f"Harness({self.name!r} in {str(self._universe.path)!r})"

    def models(self):
        """The models this harness takes, for a launch from this process (observe)."""
        return _from_core(ModelCatalog, self._ask("models"))

    def check(self, model, *, effort=None):
        """Whether this harness takes `model` (an ID or alias) at `effort`, for a launch from this process,
        without spending anything (observe). An effort the model doesn't take is not ok: Claude Code would
        silently use another."""
        if not isinstance(model, str) or not model.strip():
            raise Error("model must be a model ID or alias")
        if effort is not None and (not isinstance(effort, str) or not effort):
            raise Error("effort must be an effort name or None")
        return _from_core(ModelCheck, self._ask("check_model", model, effort=effort))

    def run_options(self):
        """What a one-shot run on this harness supports (1.14; observe): whether it runs at all and why not,
        whether images are kept, the native row formats it takes and the transport_retries it accepts. Not free:
        its first call in a process may start the harness to read its version, so call it from a command, helper
        or service thread, never from capability, usage, column, panel or doctor code."""
        from .. import harnesses
        from ..runtime import runs
        with _acting(self._universe._plugin._loaded, "observe", self._universe, f"reading {self.name}'s run options"):
            adapter = _call(harnesses.load, self._universe.path, self.name)
            environment = _absolute_storage(adapter, _launch_environment(adapter), os.getcwd())
            return _from_core(RunOptions, _call(runs.options, adapter, environment=environment,
                                                root=self._universe.path,
                                                plugin=self._universe._plugin.name))

    def normalization_options(self):
        """What transcript normalization versions this harness supports for reading and writing (1.27; observe,
        needs transcripts.read)."""
        self._universe._plugin._need("transcripts.read")
        from .. import harnesses
        from ..runtime import normalization, transcripts

        def read():
            try:
                adapter = harnesses.load(self._universe.path, self.name)
                environment = _absolute_storage(adapter, _launch_environment(adapter), os.getcwd())
                return normalization.options(adapter, environment=environment)
            except transcripts.Unavailable as error:
                raise TranscriptUnavailable(str(error), retry=bool(getattr(error, "retry", False)),
                                            in_turn=bool(getattr(error, "in_turn", False))) from None
        with _acting(self._universe._plugin._loaded, "observe", self._universe,
                     f"reading {self.name}'s normalization options"):
            return _from_core(NormalizationOptions, _call(read))

    def from_normalized(self, transcript, *, model=None, cwd=None, settings=None, home=None, provenance=None,
                        native_id=None):
        """Build a resumable native session of this harness in memory (1.27; observe, needs transcripts.read).

        Writes nothing to disk and returns files relative to the harness's home. `model` (subject to the person's
        model choices) and `settings` (target-harness-specific overrides) default per target harness; `cwd` (an
        absolute path) defaults to `transcript.cwd`; `home` (the destination harness home, resolved against the
        current directory if relative) defaults to this process's harness home; `provenance` is an optional verified
        api.TargetProvenance; `native_id` sets the session ID instead of generating a fresh one.
        """
        self._universe._plugin._need("transcripts.read")
        from .. import harnesses, normalized_transcript as normalized
        if not isinstance(transcript, normalized.NormalizedTranscript):
            raise Error("transcript must be an api.normalized.NormalizedTranscript")
        if type(transcript.schema_version) is not int or type(transcript.catalog_version) is not int:
            raise Error("transcript schema_version and catalog_version must be integers")
        if (transcript.schema_version == normalized.SCHEMA_VERSION
                and transcript.catalog_version == normalized.CATALOG_VERSION):
            try:
                normalized.transcript_to_data(transcript)
            except (TypeError, ValueError) as error:
                raise Error(str(error)) from None
        from ..harnesses import types
        from ..runtime import normalization, transcripts

        core_provenance = None
        if provenance is not None:
            if not isinstance(provenance, TargetProvenance):
                raise Error("provenance must be an api.TargetProvenance or None")
            core_provenance = types.TargetProvenance(
                account=provenance.account, provider=provenance.provider, model=provenance.model)

        def build():
            try:
                adapter = harnesses.load(self._universe.path, self.name)
                environment = _absolute_storage(adapter, _launch_environment(adapter), os.getcwd())
                return normalization.write_normalized(
                    self._universe.path, adapter, transcript, model=model, cwd=cwd, home=home,
                    settings=settings, environment=environment, provenance=core_provenance,
                    native_id=native_id)
            except transcripts.Unavailable as error:
                raise TranscriptUnavailable(str(error), retry=bool(getattr(error, "retry", False)),
                                            in_turn=bool(getattr(error, "in_turn", False))) from None
        with _acting(self._universe._plugin._loaded, "observe", self._universe,
                     f"writing normalized transcript for {self.name}"):
            return _from_core(NormalizedSession, _call(build))

    def run_once(self, messages=(), *, prompt, system, model, effort=None, agent=None, transport_retries=None,
                 timeout=600, cancel=None):
        """Run the model once, with no tools and no saved conversation, on `messages` then `prompt` (1.14; spend,
        needs models.FAMILY). `messages`: Rows of this harness's format with their bodies (the native passthrough,
        in the order given), Messages it builds, or normalized Turns (1.27) when run_options().normalized_schemas
        includes api.normalized.SCHEMA_VERSION; the last is the model's. `system` replaces the harness's own
        system prompt. A model or effort the harness doesn't take is RunError("invalid_request") before anything
        is sent. `agent`: an Agent of this universe running this harness, whose recorded storage (its login and
        settings) the run uses; its provider routing is this process's. `cancel`: a threading.Event. Each run's
        metadata, never its content, is recorded for `mv2 plugins info`."""
        plugin = self._universe._plugin
        family = getattr(self.info, "family", "") or ""
        if family:
            plugin._need(f"models.{family}")
        request = self._run_request(messages, prompt, system, model, effort, agent, transport_retries, timeout,
                                    cancel)
        from .. import harnesses
        from ..harnesses import types
        from ..runtime import runs
        root = self._universe.path
        with _acting(plugin._loaded, "spend", self._universe, f"running {self.name}"):
            # The folders' identity is taken before the agent's storage is read, and checked after that read and
            # after the options call (which may start the harness), then carried into core: the storage and the
            # run belong to one agent, and one replaced meanwhile is AgentGone, with nothing run.
            scope = _call(runs.capture_scope, root, agent_directory=agent.directory if agent is not None else None)
            adapter = _call(harnesses.load, root, self.name)
            environment = self._run_environment(adapter, agent)
            _call(runs.check_scope, scope)
            options = _call(runs.options, adapter, environment=environment, root=root, plugin=plugin.name,
                            agent_directory=agent.directory if agent is not None else None)
            _call(runs.check_scope, scope)
            self._check_against(options, messages, transport_retries)

            def run():
                try:
                    return runs.run_once(adapter, request, root=root, plugin=plugin.name, environment=environment,
                                         agent_directory=agent.directory if agent is not None else None,
                                         scope=scope, timeout=timeout, cancel=cancel)
                except types.RunFailure as failure:
                    self._record(failure.model or model, agent, failure, failure.kind or "failed")
                    raise RunError(failure.reason, kind=failure.kind or "failed", retry_after=failure.retry_after,
                                   confirmed=failure.confirmed is not False) from None
            reply = _call(run)
        self._record(reply.model or model, agent, reply, "ok")
        return _from_core(Reply, reply)

    def _run_request(self, messages, prompt, system, model, effort, agent, retries, timeout, cancel):
        """The core request for a run, every argument checked first: nothing is sent for a bad one."""
        from ..harnesses import types
        if isinstance(messages, (str, bytes)) or not isinstance(messages, (list, tuple)):
            raise Error("messages must be a list of Rows and Messages")
        converted = []
        for item in messages:
            if isinstance(item, Row):
                if not isinstance(item.data, dict):
                    raise Error("a Row passed to run_once needs its body: read it without bodies=False")
                converted.append(types.RunRow(format=item.format, data=copy.deepcopy(item.data)))
            elif isinstance(item, Message):
                if item.role not in ("user", "assistant"):
                    raise Error('a Message\'s role is "user" or "assistant"')
                if isinstance(item.blocks, (str, bytes)) or not isinstance(item.blocks, (list, tuple)) or not item.blocks:
                    raise Error("a Message needs at least one block")
                blocks = []
                for block in item.blocks:
                    if isinstance(block, TextBlock) and isinstance(block.text, str):
                        blocks.append(types.RunText(text=block.text))
                    elif isinstance(block, ImageBlock) and item.role == "user":
                        if block.media_type not in IMAGE_TYPES or not isinstance(block.data, (bytes, bytearray)):
                            raise Error(f"an image is the bytes of one of {', '.join(IMAGE_TYPES)}")
                        if len(block.data) > IMAGE_BYTES:
                            raise Error("an image is at most 5 MB")
                        blocks.append(types.RunImage(media_type=block.media_type, data=bytes(block.data)))
                    else:
                        raise Error("a Message's blocks are TextBlocks, and ImageBlocks in user messages")
                converted.append(types.RunMessage(role=item.role, blocks=tuple(blocks)))
            else:
                from .. import normalized_transcript as normalized
                if not isinstance(item, normalized.Turn):
                    raise Error("messages must be a list of Rows, Messages and normalized Turns")
                try:
                    normalized.turn_to_data(item)
                except (TypeError, ValueError) as error:
                    raise Error(str(error)) from None
                converted.append(copy.deepcopy(item))
        for name, value in (("prompt", prompt), ("system", system), ("model", model)):
            if not isinstance(value, str) or (name != "system" and not value.strip()):
                raise Error(f"{name} must be text")
        if effort is not None and (not isinstance(effort, str) or not effort):
            raise Error("effort must be an effort name or None")
        if retries is not None and (isinstance(retries, bool) or not isinstance(retries, int)):
            raise Error("transport_retries must be a whole number or None")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 3600:
            raise Error("timeout must be seconds, more than 0 and at most 3600")
        if cancel is not None and not callable(getattr(cancel, "is_set", None)):
            raise Error("cancel must be a threading.Event or None")
        if agent is not None:
            if not isinstance(agent, Agent):
                raise Error(f"agent must be an Agent, not {type(agent).__name__}: "
                            f"pass mv.universe(universe).agent('NAME')")
            if Path(agent.universe.path).resolve() != Path(self._universe.path).resolve():
                raise Error(f"{agent.name} is in another universe: use mv.universe({str(agent.universe.path)!r})"
                            f".harness({self.name!r})")
            if agent.harness != self.name:
                raise Error(f"{agent.name} runs {agent.harness}, not {self.name}")
        return types.RunRequest(messages=tuple(converted), prompt=prompt, system=system, model=model, effort=effort,
                                transport_retries=retries)

    def _run_environment(self, adapter, agent):
        """What the run gets: what a launch from this process would, and for an agent its recorded storage on top
        (a recorded absence removes the variable). Unproven storage is refused, except inside the agent's own
        session, whose inherited environment is the agent's."""
        environment = _launch_environment(adapter)
        if agent is None:
            return _absolute_storage(adapter, environment, os.getcwd())
        storage = self._universe._plugin.harness_info(self._universe, self.name, agent=agent).storage
        if storage is None:
            if not _inside(agent):
                raise RunError(f"mv2 has no record of {agent.name}'s {self.name} storage; resume it once",
                               kind="unavailable")
            workspace = agent.record.get("workspace")
            absolute = _absolute_storage(adapter, environment, workspace if isinstance(workspace, str)
                                         and os.path.isabs(workspace) else None)
            if absolute is None:
                raise RunError(f"{agent.name}'s {self.name} storage is set relative to a workspace mv2 has no "
                               f"record of", kind="unavailable")
            return absolute
        environment.update(storage)  # recorded values come resolved against the agent's workspace
        return environment

    def _check_against(self, options, messages, retries):
        if not options.supported:
            raise RunError(options.reason or f"{self.name} can't run once", kind="unavailable")
        for item in messages:
            if isinstance(item, Row) and item.format not in (options.formats or ()):
                raise Error(f"a Row of format {item.format or 'unknown'!r} can't be passed to {self.name}: "
                            f"build a Message")
            if isinstance(item, Message) and not options.images and any(isinstance(block, ImageBlock)
                                                                         for block in item.blocks):
                raise Error(f"{self.name} keeps no images")
            if not isinstance(item, (Row, Message)):
                from .. import normalized_transcript as normalized
                if isinstance(item, normalized.Turn) and normalized.SCHEMA_VERSION not in (
                        options.normalized_schemas or ()):
                    raise Error(f"{self.name} does not accept normalized turns (schema v{normalized.SCHEMA_VERSION}) "
                                f"in run_once")
        bounds = options.transport_retries
        if retries is not None and bounds and not bounds[0] <= retries <= bounds[1]:
            raise Error(f"transport_retries is {bounds[0]} to {bounds[1]} for {self.name}")

    def _record(self, model, agent, outcome, kind):
        usage = getattr(outcome, "usage", None) or {}
        run_records.record(self._universe.path, self._universe._plugin.name, harness=self.name, model=model,
                           agent=agent.id if agent is not None else None,
                           input_tokens=usage.get("input"), output_tokens=usage.get("output"),
                           cache_read_tokens=usage.get("cache_read"), cache_write_tokens=usage.get("cache_write"),
                           cost_usd=getattr(outcome, "cost_usd", None),
                           duration=round(getattr(outcome, "duration", 0.0) or 0.0, 3), outcome=kind)

    def _ask(self, method, *args, **kwargs):
        """models() or check_model(), through core's model choices: the person's subset of a harness's models
        (harness.json's settings.models), which spawn, resume and run_once use too, limits what a plugin sees."""
        from .. import harnesses
        from ..harnesses import types
        from ..runtime import effects, model_choices
        plugin, root = self._universe._plugin, self._universe.path
        with _acting(plugin._loaded, "observe", self._universe, f"reading {self.name}'s models"):
            adapter = _call(harnesses.load, root, self.name)
            if not callable(getattr(adapter, method, None)):
                later = (": not implemented for this harness yet"
                         if getattr(adapter, "family", "") in ("codex", "pi") else "")
                raise ModelsUnavailable(f"{self.name} does not provide its models{later}")
            _call(effects.require, method, self.name)
            environment = _launch_environment(adapter)
            try:  # an adapter's failure never reaches the plugin as text with a file's content in it
                if method == "models":
                    result = model_choices.catalog(root, adapter, environment=environment)
                else:
                    result = model_choices.check(root, adapter, *args, environment=environment, use_default=True,
                                                 **kwargs)
            except model_choices.ModelChoicesError as error:  # the person's own setting, its file named: shown
                reason = str(error).strip().splitlines()[0][:500] if str(error).strip() else ""
                raise ModelsUnavailable(reason or f"{self.name}'s model choices can't be used") from None
            except Exception:
                raise ModelsUnavailable(f"{self.name}'s models could not be read") from None
        if not isinstance(result, types.ModelCatalog if method == "models" else types.ModelCheck):
            raise ModelsUnavailable(f"{self.name}'s models could not be read")
        return result


def _absolute_storage(adapter, environment, base):
    """`environment` with each relative storage variable of the harness made absolute against `base`, the
    directory it was set from, as Claude's own path resolution joins it (lexically): the run's process starts in
    a directory of its own, where a relative value would name another store. None when one is relative and there
    is no base to resolve it against."""
    from ..runtime.run_environment import absolute_storage
    return absolute_storage(adapter, environment, base)


def _inside(agent):
    """Whether this process runs inside `agent`'s own session."""
    own = os.environ.get("MV2_AGENT_DIR")
    try:
        return bool(own) and Path(own).resolve() == Path(agent.directory).resolve()
    except OSError:
        return False


def _launch_environment(adapter):
    """What a launch of `adapter` from this process gets: this process's environment without mv2's own MV2_*
    variables, with what the harness removes mapped to None and its settings env on top."""
    from ..runtime.run_environment import launch
    return launch(adapter)


def _from_core(kind, value):
    """An API result from core's result of the same shape: core imports no API types, so a field core adds later
    is one line here."""
    known = {item.name for item in fields(kind)}
    values = ({name: value[name] for name in known if name in value} if isinstance(value, dict)
              else {name: getattr(value, name) for name in known if hasattr(value, name)})
    if kind is TranscriptInfo:
        values["earlier"] = tuple(_from_core(Generation, item) for item in values.get("earlier") or ())
    elif kind is RowPage:
        values["rows"] = tuple(_from_core(Row, item) for item in values.get("rows") or ())
    elif kind is TurnPage:
        values["turns"] = tuple(_from_core(Turn, item) for item in values.get("turns") or ())
    elif kind is ModelCatalog:
        values["models"] = tuple(_from_core(Model, item) for item in values.get("models") or ())
    elif kind is Reply:
        values["usage"], values["lost"] = dict(values.get("usage") or {}), tuple(values.get("lost") or ())
    elif kind is CommandList:
        values["commands"] = tuple(_from_core(SlashCommand, item) for item in values.get("commands") or ())
    elif kind is CommandResult:
        values["changed"] = tuple(values.get("changed") or ())
    elif kind is PromptList:
        values["prompts"] = tuple(_from_core(WaitingPrompt, item) for item in values.get("prompts") or ())
    elif kind is WaitingPrompt:
        values["detail"] = copy.deepcopy(dict(values.get("detail") or {}))
        values["choices"] = tuple(_from_core(PromptChoice, item) for item in values.get("choices") or ())
        values["questions"] = tuple(_from_core(PromptQuestion, item) for item in values.get("questions") or ())
        values["display"] = _from_core(PromptDisplay, values["display"]) if values.get("display") else None
        values["request"] = _from_core(PromptRequest, values["request"]) if values.get("request") else None
    elif kind is PromptRequest:
        values["changes"] = tuple(_from_core(PromptChange, item) for item in values.get("changes") or ())
        values["input"] = copy.deepcopy(dict(values["input"])) if values.get("input") is not None else None
        values["cut"] = dict(values.get("cut") or {})
    elif kind is PromptDisplay:
        values["lines"] = tuple(str(line) for line in values.get("lines") or ())
    elif kind is PromptQuestion:
        values["options"] = tuple((str(label), str(description)) for label, description in values.get("options") or ())
    elif kind is PromptResult:
        for key in ("person_answer", "by", "answer"):
            values[key] = copy.deepcopy(dict(values[key])) if values.get(key) else None
    elif kind is RunOptions:
        values["reason"] = values.get("reason") or None
        values["formats"] = tuple(values.get("formats") or ())
        values["normalized_schemas"] = tuple(values.get("normalized_schemas") or ())
    elif kind is NormalizationOptions:
        values["reason"] = values.get("reason") or None
        for key in ("read_schema_versions", "read_catalog_versions", "write_schema_versions", "write_catalog_versions"):
            values[key] = tuple(values.get(key) or ())
    elif kind is NormalizedSession:
        values["files"] = tuple(_from_core(NormalizedFile, item) for item in values.get("files") or ())
        values["lost"] = tuple(values.get("lost") or ())
    return kind(**values)  # a row's data is already a fresh copy: core re-reads each body per call


def _choices(value, what):
    if value is None:
        return None
    if isinstance(value, str) or not all(isinstance(item, str) for item in value):
        raise Error(f"{what} takes a set of names")
    return frozenset(value)


@dataclass(frozen=True, kw_only=True)
class SlashCommand:
    """A command an agent's harness offers (1.16), named without its slash ("compact" for /compact)."""
    name: str
    description: str = ""
    source: str = ""            # builtin, plugin, user or mcp; treat one you don't know like plugin
    plugin: str | None = None   # the plugin that added it, where the harness says
    needs_args: bool = False    # bare, it only opens a screen, so it is refused without arguments
    refused: str | None = None  # why mv2 never runs it (and what to use instead), else None
    changes_settings: bool = False  # it also saves the person's harness defaults: it runs only for the person


@dataclass(frozen=True, kw_only=True)
class CommandList:
    """What an agent's harness offers now (1.16). `state` is ok, or unavailable with `reason`: a stopped agent, a
    launch without mv2's bridge, or a harness that doesn't run its commands for mv2."""
    state: str
    reason: str | None = None
    commands: tuple = ()        # SlashCommand


@dataclass(frozen=True, kw_only=True)
class CommandResult:
    """One run of a harness command (1.16). `state`: ran; queued (the wait ended first: it stays queued and may still
    run, so read it later with agent.slash_result(id), never run it again); refused, failed or lost (the agent stopped
    before it ran), each with `reason`. A run that worked can have a `reason` too: why its output isn't available.
    Treat a state a later minor adds like failed."""
    id: str
    command: str
    args: str = ""
    state: str
    output: str | None = None   # what it printed, at most 64 KiB; None when it printed nothing or it isn't available
    prompted: bool = False      # it expanded into a prompt: the agent's reply is a turn, not this output
    changed: tuple = ()         # what mv2 recorded because of it: "session", "model", "effort"
    reason: str | None = None
    saved_default: bool = False  # it was also saved as the person's own default (a person's /model, say)


@dataclass(frozen=True, kw_only=True)
class PromptChoice:
    """One decision a prompt offers (1.17), in the harness's order. `label` is mv2's wording, not the terminal's.
    `meaning` (1.21) is what it does, the same for every harness: allow, allow_session, allow_always, deny,
    deny_always, stop, dismiss, approve_plan, keep_planning, or other; `short` is its short label ("Allow for
    session"). Both are None from a harness that doesn't map its choices yet: then go by `label`. Two choices may
    share a meaning; `id` is what an answer names."""
    id: str
    label: str
    saves_rule: bool = False      # it also saves a rule to the person's settings: only the person can choose it
    takes_message: bool = False   # it can carry a message (a refusal's reason, say)
    meaning: str | None = None
    short: str | None = None


@dataclass(frozen=True, kw_only=True)
class PromptDisplay:
    """A prompt as any harness's can be shown (1.21): `title`, one short line saying what is asked ("Run a
    command"); `subject`, its main argument or None (the command line, the file, the server and tool); `lines`, up
    to 8 more lines. Plain text, bounded; never a secret or an answer."""
    title: str
    subject: str | None = None
    lines: tuple = ()


@dataclass(frozen=True, kw_only=True)
class PromptQuestion:
    """One question of a question prompt, or one field of a form (1.17)."""
    id: str                       # what answer_prompt's answers are keyed by
    question: str
    header: str = ""
    options: tuple = ()           # (label, description)
    multiple: bool = False        # several labels may be chosen
    free_text: bool = True        # typed text is accepted, besides the labels
    secret: bool = False          # its answer is never shown back, recorded or logged
    required: bool = True
    takes_note: bool = False      # a note may go with the chosen label (1.17, Codex): answer_prompt's notes


@dataclass(frozen=True, kw_only=True)
class PromptChange:
    """One change a permission would make (1.25), in order; several can name one file. `action` is write, edit,
    delete or move. A write's whole new
    `content`; an edit's `old` and `new` (`all`: every occurrence), or a `diff` where the harness gives one; a move's
    destination `to`. None where the harness didn't give it."""
    path: str
    action: str
    content: str | None = None
    old: str | None = None
    new: str | None = None
    all: bool | None = None
    diff: str | None = None
    to: str | None = None


@dataclass(frozen=True, kw_only=True)
class PromptRequest:
    """What a permission would allow (1.25), the same shape for every harness; None where the harness didn't give it.
    `command` is the whole command line and `cwd` its folder; `changes` one PromptChange per change, in order; `url` a
    fetched address, whole; `server` and `tool` an MCP tool's; `input` any other tool's input, as the harness gave it.
    A text is at most 64 KiB and the whole request 256 KiB: `cut` names each field that was cut ("changes[0].content")
    with its whole length in characters. When the harness can't give the request whole enough to fit, or gives
    one core can't accept, it is only cut={"$": N}: "$" is the whole request, N its length or None when unknown.
    Needs transcripts.read, like `detail`."""
    command: str | None = None
    cwd: str | None = None
    changes: tuple = ()           # PromptChange
    url: str | None = None
    server: str | None = None
    tool: str | None = None
    input: dict | None = None
    cut: dict = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class WaitingPrompt:
    """A current prompt (1.17): a permission, a question, a plan to approve or a form (`kind`;
    treat one you don't know as not answerable). `id` names this one request: a later prompt, a new launch or a
    switched conversation never matches it. `requires_waiting` (1.18) is False for a retained question the agent
    asked without stopping (Codex's async questions): mv2 lists it and takes one answer for it, whatever the
    agent's status, until it is answered, the conversation switches or the launch ends, even after the person
    skipped its card in the terminal; this never says the card is still open. Its answer reaches the
    conversation as ordinary input."""
    id: str
    kind: str
    summary: str                  # one line: the command, the file, the first question, the server
    detail: dict = field(default_factory=dict)  # the harness's own (1.21: no stable keys), at most 64 KiB; a copy
    asked_at: str | None = None
    tool: str | None = None
    choices: tuple = ()           # PromptChoice
    questions: tuple = ()         # PromptQuestion
    answerable: bool = True
    reason: str | None = None     # why not answerable, and where to answer it
    subagent: str | None = None
    requires_waiting: bool = True
    display: PromptDisplay | None = None  # (1.21) the same shape for every harness; `detail` is the harness's own
    request: PromptRequest | None = None  # (1.25) what a permission would allow; with `detail`, needs transcripts.read


@dataclass(frozen=True, kw_only=True)
class PromptList:
    """The agent's current prompts (1.17). `state` is ok, or unavailable with `reason` (a harness or launch
    that can't show them). `coverage` is complete, or unknown with `reason`: mv2 can't establish a complete view."""
    state: str
    coverage: str = "unknown"
    reason: str | None = None
    prompts: tuple = ()           # WaitingPrompt


@dataclass(frozen=True, kw_only=True)
class PromptResult:
    """An answer's outcome (1.17). `state`: answered (it took; `saved_rule` marks a choice that saves a rule,
    which the harness writes and may warn about, not proof that it did), sent_first (mv2's answer reached the
    harness first while the prompt was still open, and nothing contradicts it, but the harness doesn't confirm it
    took it: Codex; counts as success, and is never sent again), person (it was answered in its terminal first: by
    the person, or, for a Codex question marked not blocking, possibly by the terminal itself after its countdown;
    `person_answer` holds what was answered where the harness shows it), gone (the prompt closed another way),
    submitted (sent, its outcome not known yet: read it with prompt_result(id), never answer again),
    unknown (sent; which answer took can't be told) or refused (nothing was sent; `reason` says why). Treat a state
    a later minor adds like unknown. Every state but answered says why in `reason` (a retained question's answered
    has one too, below), as a fact where it is known
    and as possibilities where not; `cause` names a known one for code: person, replaced (the agent now waits on
    another prompt, which `reason` names), interrupted, turn_ended, stopped, switched, or a refusal's
    (already_answered, not_offered, person_only, missing_answer, agent_caller, ...); an open set, None when unknown.
    A person's answer with cause choice_pending has no answer details yet. A later prompt_result(id) can fill them in.

    For a retained async question (1.18), answered means the input is confirmed in the conversation's transcript,
    not that a terminal card was still open. Its reason explains that distinction. Submitted or unknown never
    authorizes another send."""
    id: str
    state: str
    reason: str | None = None
    saved_rule: bool = False
    # The person's answer, in `answer`'s shape (from 1.21: choice {id, label, short}, from 1.22 {id, label, short,
    # meaning}; notes in notes, a message only with an offered choice that takes one), at most 64 KiB, never a secret
    # answer. Only with transcripts.read (1.21). Where no offered choice did what the person did, the choice is the
    # harness's own: an id the prompt didn't list, its own label, a meaning always, and core's short label for it
    # (the harness's own for other).
    person_answer: dict | None = None
    cause: str | None = None
    # Who answered (1.21; agents.read): {"kind": "person"} in the terminal, {"kind": "mv2"} (mv2 answer or the
    # dashboard: a person through mv2) or {"kind": "plugin", "name": NAME}; None when no answer is known to have
    # taken (gone, refused, unknown).
    by: dict | None = None
    # That answer in full (1.21; also needs transcripts.read, else None): choice {id, label, short, meaning}
    # (meaning from 1.22: an offered choice's is the one the prompt listed, possibly None, and None in a result kept
    # before 1.22), message,
    # answers {question id: [labels]}, typed {question id: [text]}, notes {question id: text}, truncated. A secret
    # question's entry is {"secret": True} in place of its answer, which mv2 never keeps.
    answer: dict | None = None


@dataclass(frozen=True)
class SendResult:
    ok: bool
    delivery: str
    state: str
    reason: str = ""
    record: dict = field(default_factory=dict)
    # The message's mv2 ID (1.23), for agent.message(id) later, in any process; None when nothing was saved.
    id: str | None = None


_KEEP = object()  # Agent.retire's successor left out: the one on record stays


class Agent:
    """One agent snapshot. `reload()` refreshes it from the listing."""

    def __init__(self, row, plugin):
        self.record, self._plugin = dict(row), plugin
        self.id, self.name = row["id"], row["name"]
        self.harness = row.get("harness")
        self.live = row.get("live", "unknown")  # None on a saved-record lookup
        self.status = row.get("status", "unknown")  # working, waiting, idle, disconnected or unknown
        self.phase, self.summary, self.task = row.get("phase"), row.get("summary", ""), row.get("task", "")
        self.universe = Universe(row["universe"], plugin)
        # 1.26: a retired agent's phase reads "retired" (its own report stays in record); its successor's ID counts
        # only while it is retired; succeeds names the retired agents whose successor it is.
        self.retired = bool(row.get("retired"))
        link = row.get("successor")
        self.successor = link.get("id") if self.retired and isinstance(link, dict) else None
        self.succeeds = tuple(item["id"] for item in row.get("succeeds") or ()
                              if isinstance(item, dict) and item.get("id"))

    def __repr__(self):
        return f"Agent({self.name!r}, live={self.live!r}, status={self.status!r})"

    @property
    def directory(self):
        return self.universe.path / "state" / "agents" / self.id

    def reload(self):
        return self.universe.agent(self.id)

    def session(self):
        """This agent's session as the harness side sees it: native ID, launch, state, native mode, plugins and
        its recorded workspace."""
        family = ""
        try:
            family = self._plugin.harness_info(self.universe, self.harness).family
        except Error:
            pass
        runtime = self.record.get("runtime") or {}
        return SessionInfo(self.universe.path, self.id, self.harness or "", family,
                           self.record.get("native_session_id"), runtime.get("launch_id"),
                           runtime.get("state", "unknown"), runtime.get("native_mode"), runtime.get("plugins"),
                           self.record.get("workspace") or None)

    def terminal(self, lines=30):
        """The last `lines` lines of the agent's terminal, or why there is none (needs agents.read)."""
        self._plugin._need("agents.read")
        from ..tools import inspect
        with _acting(self._plugin._loaded, "observe", self.universe, "reading the terminal"):
            capture = _call(inspect.run, self.universe.path, agent=self.id)
        return "\n".join(inspect.tail(capture, lines)) if isinstance(capture, str) else str(capture)

    def usage(self):
        """The agent's measured usage (needs agents.read), as `mv2 get-usage --json` gives it: `state` (ok,
        unavailable or error), `reason`, and, when `state` is ok, `value` with the token counts and `context`.
        `value` also has `model`, `effort` and `observed_at` (1.19): the model and effort of the main
        conversation's latest recorded turn in this launch, as the harness recorded them, and when that turn was
        recorded. All three are None while this launch has no observation yet or Codex is still verifying a
        large rollout. In an observation the harness admits, `model` or `effort` alone may be None when it
        wasn't recorded (no default or launch value fills it
        in); a turn missing a field its harness requires (Codex's turn context names its model) gives no
        observation at all. After /model they change with the next recorded turn. A stopped agent's current
        launch may still give its last turn."""
        self._plugin._need("agents.read")
        from ..tools import get_usage
        with _acting(self._plugin._loaded, "observe", self.universe, "reading usage"):
            return _call(get_usage.run, self.universe.path, agent=self.id)

    def capabilities(self):
        self._plugin._need("agents.read")
        from ..tools import capabilities
        with _acting(self._plugin._loaded, "observe", self.universe, "reading capabilities"):
            return _call(capabilities.run, self.universe.path, agent=self.id)

    def resume(self, *, model=None, effort=None, wait=False):
        """Resume the agent (needs agents.control). `model` and `effort` (1.16) change its own, from this launch
        on, as `mv2 resume --model --effort` does: the way to change them that a plugin has, since /model and
        /effort run only for the person."""
        self._plugin._need("agents.control")
        from ..tools import resume
        with _acting(self._plugin._loaded, "act", self.universe, "resume"):
            return _call(resume.run, self.universe.path, agent=self.id, model=model, effort=effort, wait=wait,
                         json=True)

    def kill(self):
        self._plugin._need("agents.control")
        from ..tools import kill
        with _acting(self._plugin._loaded, "act", self.universe, "kill"):
            return _call(kill.run, self.universe.path, agent=self.id)

    def rename(self, name):
        """Rename the agent, as mv2 rename does (1.26; act, needs agents.control): its ID and conversation stay, and
        the harness's own session takes the name where it can. Returns core's result; reload() for the new name."""
        self._plugin._need("agents.control")
        from ..tools import rename
        with _acting(self._plugin._loaded, "act", self.universe, "rename an agent"):
            return _call(rename.run, self.universe.path, agent=self.id, name=name)

    def retire(self, successor=_KEEP):
        """Retire the agent, as mv2 retire does (1.26; act, needs agents.control). `successor`, an Agent or an ID in
        this universe, sets or replaces its successor; None clears it; left out, the one on record stays. On a
        retired agent it changes only the successor. Returns core's result."""
        self._plugin._need("agents.control")
        from ..runtime import agent_policy
        from ..tools import retire
        chosen = agent_policy.KEEP if successor is _KEEP else successor.id if isinstance(successor, Agent) else successor
        with _acting(self._plugin._loaded, "act", self.universe, "retire an agent"):
            return _call(retire.run, self.universe.path, agent=self.id, successor=chosen)

    def unretire(self):
        """Make a retired agent active again, as mv2 unretire does (1.26; act, needs agents.control). Its successor
        stays on record, unused until it is retired again. Returns core's result."""
        self._plugin._need("agents.control")
        from ..tools import unretire
        with _acting(self._plugin._loaded, "act", self.universe, "unretire an agent"):
            return _call(unretire.run, self.universe.path, agent=self.id)

    def slash_commands(self):
        """The commands this agent's harness offers now, each with why mv2 refuses it if it does (1.16; observe,
        needs agents.read). Unavailable, with the reason, for a stopped agent or a harness that can't run them."""
        self._plugin._need("agents.read")
        from ..runtime import slash
        with _acting(self._plugin._loaded, "observe", self.universe, "listing an agent's commands"):
            return _from_core(CommandList, _call(slash.commands, self.universe.path, self.id))

    def slash(self, command, args="", *, timeout=600, wait=True):
        """Run the harness's own command, as if the person typed it (1.16; act, needs agents.control): `command`
        named without its slash ("compact", "model"), `args` as the person would type them ("sonnet"). It joins
        the harness's queue and runs once the agent is idle, never mid-turn. Waits up to `timeout` seconds; with
        `wait=False`, or when the wait ends first, the result is queued: read it with slash_result(id), never run
        it again. A command mv2 manages (exit, resume, ...), a bare command that only opens a screen, one that
        changes the person's settings (changes_settings: /model, /effort, ...; use resume(model=, effort=)), or any
        on a focused agent comes back refused, with the reason and what to use instead. Not for column, panel or
        settings-check code, which runs as observe."""
        self._plugin._need("agents.control")
        if not isinstance(command, str) or not command.strip() or not isinstance(args, str):
            raise Error("slash(command, args) takes a command name and its arguments as text")
        if (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0
                or not isinstance(wait, bool)):
            raise Error("slash() takes a number of seconds (0 or more) as timeout and True or False as wait")
        from ..runtime import slash
        caller = {"kind": "plugin", "name": self._plugin.name}  # not a person: refused on a focused agent
        with _acting(self._plugin._loaded, "act", self.universe, f"running {command.strip()}"):
            return _from_core(CommandResult, _call(slash.run, self.universe.path, self.id, command, args,
                                                   timeout=timeout, wait=wait, caller=caller))

    def slash_result(self, id):
        """The result of an earlier slash() run on this agent, by its id, as it stands now (1.16; observe, needs
        agents.read)."""
        self._plugin._need("agents.read")
        if not isinstance(id, str) or not id:
            raise Error("slash_result() takes a run's id")
        from ..runtime import slash
        with _acting(self._plugin._loaded, "observe", self.universe, "reading a command's result"):
            return _from_core(CommandResult, _call(slash.result, self.universe.path, self.id, id))

    def waiting_prompts(self):
        """Current prompts, with the choices this agent's harness offers (1.17; observe, needs
        agents.read): an api.PromptList. Each prompt's `request` and `detail` need transcripts.read too (1.25): without
        it they are None and empty. While its status is waiting, every open one; otherwise only the retained
        questions that don't need it waiting (requires_waiting False, 1.18), often none."""
        self._plugin._need("agents.read")
        from ..runtime import prompts
        with _acting(self._plugin._loaded, "observe", self.universe, "reading what it waits on"):
            listed = _from_core(PromptList, _call(prompts.waiting, self.universe.path, self.id,
                                                  caller=self._prompt_caller()))
        if self._plugin.can("transcripts.read"):
            return listed
        # What a permission would allow, and the harness's own detail, are conversation content (1.25, the user's).
        return replace(listed, prompts=tuple(replace(item, request=None, detail={}) for item in listed.prompts))

    def answer_prompt(self, id, *, choice=None, message=None, answers=None, notes=None, timeout=30, wait=True):
        """Answer a prompt this agent waits on now, through its harness's own answer path, as the person would in
        its terminal (1.17; act, needs prompts.answer, which act carries from 1.25 once a person allowed it in that
        universe, unless the manifest lists it): a permission by `choice` (one of the prompt's choices, with
        an optional `message` where it takes one), a question or a form by `answers` ({question id: label, typed text
        where allowed, or a list of labels where it takes several}), with `notes` ({question id: text}) for a
        question that `takes_note`. Only an open prompt, once, of a waiting agent unless the prompt's
        requires_waiting is False; such a retained question's answer reaches the conversation as ordinary input,
        even if the person skipped its card:
        a second answer, a choice that saves a rule to the person's settings, or a missing answer comes back refused
        and sends nothing. Waits up to `timeout` seconds for the outcome; when the wait ends first it is submitted:
        read it with prompt_result(id), never answer again. A secret answer is never recorded or logged."""
        self._plugin._need("prompts.answer")
        if not isinstance(id, str) or not id:
            raise Error("answer_prompt() takes a prompt's id")
        if (choice is not None and not isinstance(choice, str)) or (message is not None and not isinstance(message, str)):
            raise Error("answer_prompt() takes a choice and a message as text")
        if answers is not None and (not isinstance(answers, Mapping) or not all(
                isinstance(key, str) and (isinstance(value, str) or (isinstance(value, (list, tuple))
                                                                     and all(isinstance(item, str) for item in value)))
                for key, value in answers.items())):
            raise Error("answer_prompt() takes answers as {question id: text, or a list of texts}")
        if notes is not None and (not isinstance(notes, Mapping) or not all(
                isinstance(key, str) and isinstance(value, str) for key, value in notes.items())):
            raise Error("answer_prompt() takes notes as {question id: text}")
        if (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0
                or not isinstance(wait, bool)):
            raise Error("answer_prompt() takes a number of seconds (0 or more) as timeout and True or False as wait")
        from ..runtime import prompts
        from .. import plugins as core_plugins
        with _acting(self._plugin._loaded, "act", self.universe, "answering what it waits on"):
            loaded = self._plugin._loaded
            if not core_plugins.answering_allowed(self.universe.path, loaded.name, loaded.manifest):
                raise AccessDenied(f"{loaded.name}'s act access in {self.universe.path} doesn't cover answering "
                                   f"agents' prompts yet; a person allows it with "
                                   f"{core_plugins.answering_command(self.universe.path, loaded.name)}")
            found = _call(prompts.answer, self.universe.path, self.id, id, choice=choice,
                          message=message, answers=None if answers is None else dict(answers),
                          notes=None if notes is None else dict(notes),
                          timeout=timeout, wait=wait, caller=self._prompt_caller())
        return self._readable(_from_core(PromptResult, found))

    def prompt_result(self, id):
        """The outcome of this prompt on the agent, by id (1.17; observe, needs agents.read).
        Includes a terminal answer the harness can prove, even with no mv2 submission. It never sends an answer."""
        self._plugin._need("agents.read")
        if not isinstance(id, str) or not id:
            raise Error("prompt_result() takes a prompt's id")
        from ..runtime import prompts
        with _acting(self._plugin._loaded, "observe", self.universe, "reading an answer's outcome"):
            return self._readable(_from_core(PromptResult, _call(prompts.result, self.universe.path, self.id, id,
                                                                 caller=self._prompt_caller())))

    def _readable(self, result):
        """Who answered (`by`) needs agents.read; what was answered is conversation content: `answer` and
        `person_answer` need transcripts.read too (1.21). The same on every route a result comes back by."""
        if not self._plugin.can("agents.read"):
            result = replace(result, by=None)
        if not (self._plugin.can("agents.read") and self._plugin.can("transcripts.read")):
            result = replace(result, answer=None, person_answer=None)
        return result

    def _prompt_caller(self):
        return {"kind": "plugin", "name": self._plugin.name}  # never a person: no rule-saving choice

    def send(self, text, delivery="steer", *, as_user=False):
        """Send as this plugin: the agent reads "Message from plugin NAME" (needs messages.send). With `as_user`
        (1.21), it reads the text as the person's own, bare, as if typed, and its inbox lists it as the user's; mv2's
        record and events still name this plugin. For relaying what the person wrote, never your own words.

        steer and follow-up wake a stopped or dormant agent; inbox-only never does. They reach a focused agent too,
        as the person's do (1.20): a focus holds only agents' messages, so one sent inside an agent's session (a
        command of this plugin's that an agent runs) is held as that agent's, and as_user does nothing there.

        `SendResult.id` (1.23) is the message's mv2 ID, for agent.message(id). When this raises after mv2 saved the
        message, the error's `message_id` is it."""
        self._plugin._need("messages.send")
        if type(as_user) is not bool:
            raise Error("send(..., as_user=True or False)")
        from ..tools import send
        sender = {"name": f"plugin {self._plugin.name}", "plugin": self._plugin.name, "agent_id": None}
        saved = []
        with _acting(self._plugin._loaded, "act", self.universe, "send"):
            try:
                record = _call(send.run, self.universe.path, agent=self.id, text=text, sender=sender,
                               delivery=delivery, as_user=as_user, _saved=saved.append)
            except Error as error:
                error.message_id = saved[0] if saved else None
                raise
        native = record.get("native_delivery") or {}
        return SendResult(bool(record.get("ok", True)), record.get("delivery", delivery), str(record.get("state", "")),
                          str(record.get("reason") or native.get("reason") or ""), record,
                          saved[0] if saved else None)

    def ask(self, question):
        """A side question answered from the agent's conversation, never added to it (needs messages.ask). One it
        doesn't answer raises AskError (1.22), whose `code` says why, the same for every harness."""
        self._plugin._need("messages.ask")
        from ..tools import ask
        with _acting(self._plugin._loaded, "spend", self.universe, "ask"):
            result = _call(ask.run, self.universe.path, agent=self.id, question=question)
        if result.get("state") != "ok":
            raise AskError(result.get("reason") or "The agent did not answer", code=result.get("code") or "failed")
        return (result.get("value") or {}).get("answer", "")

    def message(self, id):
        """One message this agent received, by its mv2 ID, as a turn event's `message` names it (1.21; needs
        messages.read): {at, from, delivery, as_user, text, outcome}.

        `outcome` (1.23) is {state, at}: what mv2's saved records say became of it, the same for every harness and
        whoever sent it. `state` is confirmed (seen in the agent's conversation, at `at` when known); waiting (not
        seen there, but an unread copy is in the agent's inbox); read (not seen there, but the agent read its copy
        in the inbox); inbox (sent to the inbox only); dismissed (someone closed it without proof: it may have
        arrived); failed (definitely not delivered, and no copy is waiting); or unknown (mv2 can't tell: never take
        it as not delivered). Only a failed message may be sent again. Treat a state a later minor adds as unknown.
        It reads only what is saved: `mv2 deliver AGENT --check` looks for new proof.

        `text` (1.22) is the message as its sender wrote it, whole, without the sender line mv2 adds when it
        delivers it (as agent.history() gives it). `from` is the
        sender as mv2 records it ({name, agent_id, plugin}), so a message a plugin sent as the person's names that
        plugin. `from` also has
        `kind` (1.22): person, mv2, agent or plugin, or unknown for a sender mv2 can't tell (treat a kind a later
        minor adds as unknown), and `universe`: for an agent, the path of the universe it is in, where recorded,
        else None. A command an agent ran is that agent's (a plugin's, for a plugin's command), unnamed."""
        self._plugin._need("messages.read")
        if not isinstance(id, str) or not id:
            raise Error("message(id) takes a message's ID, as a turn event's data names it")
        from ..universe import mailbox
        with _acting(self._plugin._loaded, "observe", self.universe, "reading a message"):
            if not self.directory.is_dir():
                raise AgentGone(f"{self.name} is gone")
            try:
                found, tracking = _call(mailbox.message_record, self.directory, id)
            except Error:
                if not self.directory.is_dir():  # removed meanwhile: gone, and never made again by this read
                    raise AgentGone(f"{self.name} is gone") from None
                raise
        sender, text = _sender(found), found.get("text")
        return {"at": found.get("at"), "delivery": found.get("delivery"), "as_user": found.get("as_user") is True,
                "text": text if isinstance(text, str) else None,
                "outcome": mailbox.outcome(found, tracking, self.directory),
                "from": {key: sender[key] for key in ("name", "agent_id", "plugin", "kind", "universe")
                         if key in sender}}

    def inbox(self):
        """Unread inbox-only messages, left unread (needs messages.read): [{at, from, text, delivery}]. `from` has the
        sender's `kind` and `universe` (1.23), as agent.message() gives them."""
        self._plugin._need("messages.read")
        from ..universe import mailbox
        with _acting(self._plugin._loaded, "observe", self.universe, "reading the inbox"):
            found = _call(mailbox.inbox, self.directory, limit=None, peek=True)
        return [_listed(message) for message in found["messages"]]

    def _transcript(self, call, what, **arguments):
        """A transcript read (observe, transcripts.read) through core, for this agent's own universe."""
        self._plugin._need("transcripts.read")
        from ..runtime import transcripts
        fn = call if callable(call) else getattr(transcripts, call)

        def read():
            try:
                return fn(self.universe.path, self.directory, **arguments)
            except transcripts.Changed as error:
                raise TranscriptChanged(str(error), reason=error.reason, resume=error.resume,
                                        generation=getattr(error, "generation", None)) from None
            except transcripts.Unavailable as error:
                raise TranscriptUnavailable(str(error), retry=bool(getattr(error, "retry", False)),
                                            in_turn=bool(getattr(error, "in_turn", False))) from None
        with _acting(self._plugin._loaded, "observe", self.universe, what):
            return _call(read)

    def transcript(self, *, generation=None, tip=None):
        """What this agent's transcript holds now (1.13; needs transcripts.read): counts, cursors and the earlier
        generations. Cheap. `tip`: a row ref the history and its counts start from.

        Without `generation`, every read is of the current generation, and a cursor from another raises
        TranscriptChanged("replaced") with `resume` at the current start. With `generation` (a readable token
        from `earlier`), a read is of that generation only, and another's cursor is an api.Error. For an unknown
        or unreadable generation, this method returns state "unavailable" (or "error" for a provider error)
        and reason; row and turn reads raise TranscriptUnavailable (retry false). `retry` (1.19) is true when
        the transcript is unavailable only for now, for the same reasons a row or turn read raises
        TranscriptUnavailable with retry true (a conversation switch in progress): try again soon rather than
        taking it as empty. Malformed generation syntax raises api.Error, including in this method."""
        return _from_core(TranscriptInfo, self._transcript("info", "reading the transcript", generation=generation,
                                                           tip=tip))

    def transcript_rows(self, *, after=None, before=None, limit=200, max_bytes=1 << 20, history=False, labels=None,
                        kinds=None, tip=None, generation=None, bodies=True):
        """A bounded page of rows (1.13; needs transcripts.read), oldest first, or in history order with
        `history=True`. `after`/`before`: a cursor or a row ref; `before` alone gives the newest rows. `labels`
        and `kinds` keep only those rows, and the rest are neither counted nor read. The history read is
        history=True with `tip`: the page says the tip used and the gap, and its rows' refs are the walked
        history. `bodies=False` leaves `data` out and reads no bodies (max_bytes doesn't apply), to walk a whole
        history's refs cheaply. Raises TranscriptChanged when the transcript changed under a cursor; see
        transcript() for `generation`."""
        return _from_core(RowPage, self._transcript(
            "rows", "reading transcript rows", after=after, before=before, limit=limit, max_bytes=max_bytes,
            history=bool(history), labels=_choices(labels, "labels"), kinds=_choices(kinds, "kinds"), tip=tip,
            generation=generation, bodies=bool(bodies)))

    def iter_transcript_rows(self, *, after=None, limit=200, max_bytes=1 << 20, history=False, labels=None,
                             kinds=None, tip=None, generation=None, bodies=True):
        """Every row from `after` on, a bounded page at a time (1.13): each page is read, and access checked,
        as transcript_rows reads it, and it raises what a page raises."""
        cursor = after
        while True:
            page = self.transcript_rows(after=cursor, limit=limit, max_bytes=max_bytes, history=history,
                                        labels=labels, kinds=kinds, tip=tip, generation=generation, bodies=bodies)
            yield from page.rows
            if page.at_end or not page.rows:
                return
            cursor = page.next

    def transcript_turns(self, *, after=None, before=None, limit=50, tip=None, generation=None):
        """Core's turns over the history (1.13; needs transcripts.read), oldest first: prompt turns, command turns
        and a preamble. `after`/`before`: a turn ID or a cursor."""
        return _from_core(TurnPage, self._transcript("turns", "reading transcript turns", after=after,
                                                     before=before, limit=limit, tip=tip, generation=generation))

    def transcript_turn(self, turn_id, *, after=None, limit=200, max_bytes=1 << 20, tip=None, generation=None):
        """A bounded page of one turn's rows (1.13; needs transcripts.read)."""
        if not isinstance(turn_id, str) or not turn_id:
            raise Error("transcript_turn takes a turn's id, from transcript_turns")
        return _from_core(RowPage, self._transcript("turn", "reading a transcript turn", turn_id=turn_id,
                                                    after=after, limit=limit, max_bytes=max_bytes, tip=tip,
                                                    generation=generation))

    def normalized_transcript(self, *, after=None, before=None, limit=50, max_bytes=1 << 20, tip=None,
                              generation=None, include_media=True):
        """A bounded, whole-turn page of this agent's conversation in normalized form (1.27; observe, needs
        transcripts.read). Uses the cursors, tips and generations of transcript_turns and `max_bytes` of
        transcript_rows (a page always holds at least one turn, so a large turn can exceed `max_bytes`).
        `include_media=False` omits media bytes. A read of the current conversation with no explicit end
        (`before` and `tip` both omitted) is refused with TranscriptUnavailable(retry=True, in_turn=True)
        while the agent is in a turn."""
        from ..runtime import normalization
        return _from_core(NormalizedTranscriptPage, self._transcript(
            normalization.read_normalized, "reading normalized transcript", after=after, before=before,
            limit=limit, max_bytes=max_bytes, tip=tip, generation=generation, include_media=bool(include_media)))

    def history(self, last=20):
        """The last `last` messages, read or not, oldest first (needs messages.read): [{at, from, text, delivery,
        unread}]. `unread` (1.20) says whether the agent's inbox would still show it; reading marks nothing read.
        `from` has the sender's `kind` and `universe` (1.23), as agent.message() gives them."""
        self._plugin._need("messages.read")
        if type(last) is not int or last <= 0:
            raise Error("history takes a positive number of messages: last=20")
        from ..universe import mailbox
        with _acting(self._plugin._loaded, "observe", self.universe, "reading message history"):
            found = _call(mailbox.inbox, self.directory, limit=None, all_messages=True, last=last, unread=True)
        return [{**_listed(message), "unread": message["unread"]} for message in found["messages"]]
