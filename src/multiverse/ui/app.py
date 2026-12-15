"""The dashboard app: layout, key bindings, refreshing from the backend and moving between scopes.

The table (fleet.py), tree editing (editing.py) and agent commands (commands.py)
are mixins of MultiverseApp. Their key actions stay app actions, so bindings and
check_action see them; Textual @on handlers must stay on this class.
"""
import asyncio
from contextlib import asynccontextmanager
import copy
import functools
import gc
from pathlib import Path
import sys
import threading
import time
import weakref

from rich.cells import cell_len
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult, SystemCommand
from textual.binding import Binding
from textual.command import DiscoveryHit, Hit, Provider
from textual.containers import Horizontal
from textual.content import Content
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Input, OptionList, Static, TextArea
from textual.css.query import NoMatches
from textual.worker import WorkerFailed

from .. import store
from ..display import clean, launch_refusal, model_label, phase_label, summary_label, weakened_limit_lines
from ..plugins import loader
from . import columns, theme
from .backend import LocalBackend, usage_identity, usage_key
from .commands import AgentCommands
from .editing import TreeEditing
from .fleet import FleetView
from .idle import quick_idle
from .inspector import Inspector, attention, plugin_outcomes, retirement_fields
from .panels import LocalView
from .stale import CodeWatch
from .plugin_service import PluginService, error_text, in_daemon, plugin_of, universe_name
from .columns_screen import ColumnsScreen
from .views import plugin_column_choices, view_file
from .plugins_screen import PluginsScreen
from .screens import KEYS, Details
from .tree import group_key, header_counts
from .widgets import AgentTable, Breadcrumb, DraftMenu, Fleet


HOST_REFRESH = 15.0  # seconds between reads of the plugin host's state
CHANGE_CHECK = 0.25  # seconds between checks of the agents' record stamps; a change lists again at once
# Seconds a change-triggered listing waits after the last listing ended, so busy agents can't keep one running
# back to back. In a working universe a record changes about once a second.
CHANGE_GAP = 0.1
INSPECT_DELAY = 0.12  # seconds after the selection settles before an open inspector shows the new agent
def inspect_delay():
    """INSPECT_DELAY, or 0.01 under the test suite's shorter waits (store.fast_test_timings)."""
    return 0.01 if store.fast_test_timings() else INSPECT_DELAY


# How long the refresh timer waits for the dashboard's first usage read, which parses every Claude transcript
# (seconds); a read that hangs can't hold the listing back for longer.
FIRST_USAGE_PATIENCE = 10.0

class PluginCommands(Provider):
    """The command palette's plugin entries. A plugin's title is text, so it is shown as Text: Textual's own
    provider would read `[/x]` in it as markup."""

    async def discover(self):
        for title, help_text, callback in self.app.plugin_palette():
            yield DiscoveryHit(Text(title), callback, text=title, help=help_text)

    async def search(self, query):
        matcher = self.matcher(query)
        for title, help_text, callback in self.app.plugin_palette():
            score, offsets = matcher.fuzzy_search.match(matcher.query, title)
            if score > 0:
                # Content(title), not matcher.highlight(title): that reads the title as markup.
                shown = Content(title)
                for offset in offsets:
                    if not title[offset].isspace():
                        shown = shown.stylize(matcher.match_style, offset, offset + 1)
                yield Hit(score, shown, callback, text=title, help=help_text)


def callback_of(callback, inside):
    """Whether `callback` is code of the module `inside(module)` names: a method of its object, or its function."""
    while isinstance(callback, functools.partial):
        callback = callback.func
    owner = getattr(callback, "__self__", None)
    return inside(type(owner).__module__ if owner is not None else getattr(callback, "__module__", None) or "")


class ContainsPluginErrors:
    """For the app and its main screen, whose message loops are the dashboard. A plugin's failure that escapes one of
    their message handlers (a plugin widget's render() raising, or its text reading as broken markup, while Textual
    updates or lays out the screen; a callback a plugin's widget asked them to run) is that plugin's and is contained
    here. Otherwise Textual ends that message loop after reporting the error, and with it the dashboard: the main
    screen's widgets are torn down, or the app quits. Textual guards a layout refresh this way, but not an update or a
    callback. Anything not a plugin's still raises."""

    async def _dispatch_message(self, message):
        try:
            return await super()._dispatch_message(message)
        except Exception as error:
            if plugin_of(error) is None:
                raise
            self.app._handle_exception(error)


class MainScreen(ContainsPluginErrors, Screen):
    """The dashboard's own screen."""


class MultiverseApp(FleetView, TreeEditing, AgentCommands, ContainsPluginErrors, App):
    CSS_PATH = "app.tcss"
    COMMANDS = App.COMMANDS | {PluginCommands}
    TITLE = "Multiverse"
    BINDINGS = [
        Binding("enter", "open", "Open"), Binding("slash", "filter", "Find", priority=True),
        Binding("backspace", "back", "Back"),
        Binding("n", "spawn", "New agent"), Binding("g", "subverse", "New subverse"),
        Binding("m", "message", "Message"), Binding("f", "toggle_focus", "Focus", show=False), Binding("p", "preview", "Inspector"),
        Binding("x", "cut", "Move"), Binding("K", "kill", "Kill"),
        Binding("question_mark", "help", "Keys"), Binding("q", "quit", "Quit"),
        Binding("escape", "clear_filter", "Clear search", show=False),
        Binding("v", "details", "Details", show=False), Binding("i", "inbox", "Inbox", show=False),
        Binding("a", "answer", "Answer", show=False),
        Binding("d", "remove", "Delete", show=False), Binding("s", "stop", "Kill", show=False),
        Binding("r", "resume", "Resume", show=False), Binding("P", "plugins", "Plugins", show=False),
        Binding("C", "columns", "Columns", show=False), Binding("e", "set_model", "Model", show=False),
        Binding("H", "toggle_retired", "Retired", show=False), Binding("R", "rename", "Rename", show=False),
        Binding("f5", "refresh", "Refresh", show=False),
    ]

    def __init__(self, root, backend=None, *, refresh_interval=1.5, plugin_service=None, code_root=None):
        super().__init__()
        self.code_watch = CodeWatch(code_root)  # notices mv2's own code changing under this long-running process
        self.plugin_service = plugin_service or PluginService()
        self.plugin_actions, self.plugin_screens = {}, {}
        self.registry_generation = None  # loader.generation() when the palette was last read
        self.doomed = weakref.WeakSet()  # failed plugins' screens still under another screen: closed once on top
        self.host = None  # the plugin host: {needed, running, stopped, ...}; None until read
        self.host_failed = False
        self.host_user_stopped = False  # stopped from the Plugins screen with h: do not start it again until h does
        self.root = Path(root)
        self.home = self.root  # where the dashboard was opened: the navigation boundary and where plugin screens come from
        self.backend = backend or LocalBackend()
        self.theme = "catppuccin-mocha"
        self.refresh_interval = refresh_interval
        self.snapshot = None
        self.selected = None  # Agent only; group selection lives in selected_key.
        self.selected_key = None
        self.visible_rows = {}
        self.visible_agents = {}
        self.collapsed = set()
        self.retired_shown = False  # H; not remembered: retired agents are hidden each time the dashboard opens
        self.scanning = self.operating = self.operating_plugin = False
        self.inspector_timer = None
        self.inspector = None
        self.draft = None
        self.moving = None  # The row being moved while a destination is chosen.
        self._menu_options = None
        self.scan_count = 0
        self.usage_reading = False  # a usage read is running in its daemon thread
        self.prompt_outcomes = {}  # agent id -> (what the last answer sent from here came to, whether it took)
        self.first_usage_started, self.first_usage_done = None, False  # the dashboard's first read: cold, seconds long
        self.change_stamp, self.scan_ended = None, 0.0  # the records' stamp taken before the last listing read them
        self.stamping = False  # a change check's stat runs in its thread: the next tick waits for it, never restarts it
        self._table_signature = None
        self.history = []
        self._restore_scroll = None
        self._scope_generation = 0

    def compose(self) -> ComposeResult:
        with Horizontal(id="masthead"):
            yield Static("◈ MULTIVERSE" + (" / DEMO" if self.backend.demo else ""), id="brand")
            yield Static("", id="totals", markup=False)
        yield Breadcrumb("", id="breadcrumb", markup=False)
        yield Input(placeholder="/ Find agents, tasks, status or groups · Esc clears", id="filter")
        with Horizontal(id="body"):
            with Fleet(id="fleet"):
                yield AgentTable(id="agents", cursor_type="row", show_row_labels=False)
                yield Static("Loading universe…", id="empty", markup=False)
            yield LocalView(id="local-view")
            self.inspector = Inspector(id="inspector")
            yield self.inspector
        yield Static("", id="selection", markup=False)
        yield Static("", id="status", markup=False)
        yield Footer()
        yield DraftMenu(id="draft-menu")

    def get_default_screen(self):
        return MainScreen(id="_default")

    @asynccontextmanager
    async def run_test(self, **options):
        """Textual's test driver, with a quicker idle check under the test suite's shorter waits."""
        with quick_idle():
            async with super().run_test(**options) as pilot:
                yield pilot

    def get_css_variables(self):
        # app.tcss names colors as $mv-NAME; theme.py holds their values.
        return {**super().get_css_variables(), **theme.css_variables()}

    def on_mount(self):
        self.apply_size(self.size.width, self.size.height)
        self.refresh_snapshot()
        self.load_plugin_registry()
        self.check_host()
        if self.refresh_interval:
            self.set_interval(self.refresh_interval, self.timed_refresh)
            self.set_interval(HOST_REFRESH, lambda: self.check_host(start=False))
            if getattr(self.backend, "change_stamp", None):
                self.set_interval(CHANGE_CHECK, self.check_changes)
        self.query_one("#agents", DataTable).focus()

    def apply_size(self, width, height):
        self.set_class(width < 110, "compact")
        self.set_class(height < 28, "short")
        self.set_class(width < 68, "narrow")
        self.set_class(width < 120, "drawer")

    def on_resize(self, event):
        self.apply_size(event.size.width, event.size.height)
        self.call_after_refresh(self.show_totals)  # its counts fit the new width

    def set_status(self, message, error=False):
        status = self.query_one("#status", Static)
        status.update(clean(message) if isinstance(message, str) else message)  # or a renderable fitting itself
        status.display = bool(message)
        status.set_class(error, "error")

    def ready(self):
        return len(self.screen_stack) == 1 and not self.operating and self.draft is None and self.moving is None

    def navigable(self):
        """Moving through the tree stays possible while a move destination is chosen."""
        return self.ready() or (self.moving is not None and len(self.screen_stack) == 1 and not self.operating)

    def check_action(self, action, parameters):
        if action in ('kill', 'stop', 'resume'):
            if self.ready() and self.selected and isinstance(self.selected.get('damaged'), dict):
                return True  # the action itself says why a damaged record cannot be acted on (or goes on, if kill can recover it)
            eligible = ('stopped', 'dormant') if action == 'resume' else ('alive', 'ending', 'stopped', 'dormant')
            return bool(self.ready() and self.selected and self.selected.get('live') in eligible)
        if action == "toggle_focus":
            return bool(self.ready() and self.selected)
        if action == "filter":
            # Handle the opening slash before buffered keys are forwarded to
            # the old widget, but leave literal slashes in editors and drafts.
            return self.ready() and not isinstance(self.focused, (Input, TextArea))
        return True

    def refresh_snapshot(self):
        if self.registry_generation is not None and loader.generation() != self.registry_generation:
            self.load_plugin_registry()  # a plugin finished loading (or failed to) since: its palette entries
        if not self.scanning:
            self.scanning = True
            self.scan()

    @work(group="scan", exit_on_error=False)
    async def scan(self):
        root, generation = self.root, self._scope_generation
        try:
            if getattr(self.backend, "change_stamp", None):
                # Taken before the listing reads the records: a write during the listing lists once more. Only a
                # hint: if it fails, the listing still runs and the timer stays the only trigger.
                try:
                    self.change_stamp = await asyncio.to_thread(self.backend.change_stamp, root)
                except Exception:
                    self.change_stamp = None
            snapshot = await asyncio.to_thread(self.backend.snapshot, root)
            if generation != self._scope_generation:
                return
            self.snapshot = snapshot
            self.scan_count += 1
            await asyncio.to_thread(self.code_watch.check)
            self.title = clean(snapshot["name"])
            self.query_one("#brand", Static).update(Text("◈ " + self.title + (" / DEMO" if self.backend.demo else ""),
                                                        style=snapshot["accent"]))
            trail = [entry["name"] for entry in self.history] + [self.title]
            breadcrumb = self.query_one("#breadcrumb", Breadcrumb)
            breadcrumb.display = bool(self.history)
            breadcrumb.update("‹ Back · " + " / ".join(trail))
            self.show_totals()
            try:
                await self.query_one("#local-view", LocalView).show_view(root, snapshot.get("widgets", []))
            except Exception as error:
                # The side panel must never keep the agent table from filling.
                self.set_status(f"Could not show this view's widgets: {error}", error=True)
            if generation != self._scope_generation:
                return
            self.populate_table()
            self.read_usage()
            if self._restore_scroll is not None:
                scroll = self._restore_scroll
                self._restore_scroll = None
                self.call_after_refresh(self.restore_scroll, scroll)
        except Exception as error:
            self.set_status(f"Could not refresh: {self.code_watch.explain(error)}", error=True)
        finally:
            self.scanning = False
            self.scan_ended = time.monotonic()
            if generation != self._scope_generation:
                self.refresh_snapshot()

    @work(group="changes", exit_on_error=False)
    async def check_changes(self):
        """List again as soon as an agent's records change: a status after a stop or resume shows within a tick
        instead of on the timer's next listing. It runs while the first usage read holds the timer back, and waits
        CHANGE_GAP after the last listing, so a fleet of busy agents can't keep a listing running. A check whose
        stat is still running makes the next tick skip: cancelling it would leave its thread running anyway."""
        if (self.stamping or self.scanning or self.change_stamp is None
                or time.monotonic() - self.scan_ended < CHANGE_GAP):
            return
        root, before = self.root, self.change_stamp
        self.stamping = True
        try:
            now = await asyncio.to_thread(self.backend.change_stamp, root)
        except Exception:
            return  # the timer's listing still runs and says what failed
        finally:
            self.stamping = False
        if root == self.root and now != before and not self.scanning:
            self.refresh_snapshot()

    def timed_refresh(self):
        """The refresh timer's tick. While the first usage read runs, for at most FIRST_USAGE_PATIENCE, it starts no
        listing: one would compete with that read for the interpreter, and quitting waits for a listing in flight.
        F5 and a change of scope refresh at once regardless."""
        if (not self.first_usage_done and self.first_usage_started is not None
                and time.monotonic() - self.first_usage_started < FIRST_USAGE_PATIENCE):
            return
        self.refresh_snapshot()

    def read_usage(self):
        """Read the shown agents' usage in a daemon thread and fill their cells when it lands. A refresh never waits
        for it and quitting leaves it behind: in a new process it parses every Claude transcript, for seconds. One
        read at a time; a refresh while one runs keeps the last values."""
        reader = getattr(self.backend, "read_usage", None)
        if reader is None or self.usage_reading or not self.snapshot:
            return
        rows = [copy.deepcopy(row) for row in self.snapshot["agents"] if not isinstance(row.get("damaged"), dict)]
        if not rows:
            return
        self.usage_reading = True
        if self.first_usage_started is None:
            self.first_usage_started = time.monotonic()

        def run():
            try:
                found = reader(rows)
            except Exception:
                found = {}
            try:
                self.call_from_thread(self.apply_usage, found)
            except Exception:
                pass  # the dashboard has closed meanwhile

        threading.Thread(target=run, name="mv2-usage", daemon=True).start()

    def apply_usage(self, found):
        """Put a usage read into the rows that still show what it was read for."""
        self.usage_reading = False
        self.first_usage_done = True
        changed = False
        for member in (self.snapshot or {}).get("agents", []):
            reading = found.get(usage_key(member))
            if reading and reading[0] == usage_identity(member) and "identity_error" not in member:
                member.update(reading[1])
                member.pop("usage_pending", None)
                if "model_label" in member:  # a running agent's Model cell follows what its session reports
                    member["model_label"] = model_label(member, effort=columns.EFFORT in self.snapshot.get("columns", ()))
                changed = True
        if changed:
            self.populate_table()
            self.show_totals()

    def show_totals(self):
        """The header counts: agents, plugin errors and a plugin host that is needed but off."""
        if not self.snapshot:
            return
        totals = self.snapshot["counts"]
        failures = self.plugin_service.error_count() + len((self.host or {}).get("stopped") or ())
        parts = [(f'{failures} plugin error{"s" if failures != 1 else ""}' if failures else '', None)]
        if self.host and self.host.get("needed") and not self.host.get("running"):
            parts.append(("host off", theme.PEACH))
        if self.snapshot.get("plugin_trouble"):  # the plugin system itself failed while reading; the agents are unaffected
            parts.append(("plugins unreadable", theme.PEACH))
        if self.code_watch.stale:  # what is running is no longer what is on disk
            parts.append(("mv2 changed: reopen", theme.PEACH))
        notes = sum(cell_len(text) + 3 for text, _ in parts if text)
        # the masthead's padding and the brand's ◈ take 3 cells; the notes after the counts keep theirs
        parts.insert(0, (header_counts(totals, self.retired_shown, room=self.size.width - 3 - notes), None))
        line = Text()
        for text, style in (part for part in parts if part[0]):
            line.append((" · " if line else "") + text)
            if style:
                line.stylize(style, len(line) - len(text))
        self.query_one("#totals", Static).update(line)

    @work(group="plugin-host", exclusive=True, exit_on_error=False)
    async def check_host(self, start=True):
        """Read the plugin host's state and, when plugins need it and it is not running, start it (once per change)."""
        if self.backend.demo:
            return
        root = self.root
        try:
            state = await asyncio.to_thread(self.plugin_service.host_state, root)
            if (state and start and state["needed"] and not state["running"] and not self.host_failed
                    and not self.host_user_stopped):
                self.set_status("Starting the plugin host…")
                try:
                    await asyncio.to_thread(self.plugin_service.start_host, root)
                    self.set_status("")
                except Exception as error:
                    self.host_failed = True  # not retried until something changes
                    self.set_status(f"The plugin host could not start: {error}", error=True)
                state = await asyncio.to_thread(self.plugin_service.host_state, root)
        except Exception as error:
            self.set_status(f"The plugin host could not be checked: {error}", error=True)
            return
        self.host = state
        self.show_totals()

    def restore_scroll(self, scroll):
        self.query_one("#agents", DataTable).scroll_to(x=scroll[0], y=scroll[1], animate=False)
        self.query_one("#local-view", LocalView).scroll_to(y=scroll[2], animate=False)

    @on(OptionList.OptionSelected, "#draft-menu")
    def choose_option(self, event):
        """A click in the draft's menu picks that harness, model or effort; a harness moves on to the model."""
        event.stop()
        options = self.draft.options() if self.draft and not self.operating else None
        if options and event.option_index < len(options):
            field = self.draft.active
            self.draft.choose(field, options[event.option_index])
            if field == "harness":
                self.draft.focus("model")
            self.populate_table()
            self.query_one("#agents", DataTable).focus()

    def models_if_needed(self):
        """Read the draft's harness's model list off the event loop, once per harness; a backend without lists types."""
        draft = self.draft
        harness = draft.values.get("harness") if draft is not None and hasattr(draft, "choices") else None
        if not harness or harness in draft.choices or harness in draft.asking:
            return
        if not callable(getattr(self.backend, "model_choices", None)):
            draft.choices[harness] = None
            return
        draft.asking.add(harness)
        self.read_models(draft, harness)

    @work(group="model-choices", exit_on_error=False)
    async def read_models(self, draft, harness):
        try:
            found = await asyncio.to_thread(self.backend.model_choices, draft.scope, harness)
        except Exception as error:  # the dashboard stays up; the model is typed and spawn checks it
            found = {"error": str(error) or type(error).__name__}
        finally:
            draft.asking.discard(harness)
        if self.draft is draft:
            draft.choices[harness] = found
            draft.settle()
            self.populate_table()

    @on(DataTable.RowHighlighted, "#agents")
    def highlight(self, event):
        key = str(event.row_key.value)
        if self.draft:
            return
        if key in self.visible_rows:
            self.show_selection(key)
            if self.inspector.row:
                self.queue_inspector(key)

    def action_open(self):
        if self.moving:
            if self.navigable() and self.select_cursor():
                self.place()
            return
        if self.ready() and self.select_cursor():
            if self.selected:
                self.action_attach()
            elif (row := self.visible_rows.get(self.selected_key)) and row["kind"] == "group":
                self.enter_scope(Path(row["path"]))

    def enter_scope(self, root):
        if not self.ready() or root == self.root or not self.snapshot:
            return
        table = self.query_one("#agents", DataTable)
        search = self.query_one("#filter", Input)
        self.history.append({"root": self.root, "name": self.snapshot["name"], "selected_key": self.selected_key,
                             "collapsed": set(self.collapsed), "search": search.value, "search_visible": search.display,
                             "scroll": (table.scroll_x, table.scroll_y, self.query_one("#local-view").scroll_y)})
        self.switch_scope(root)

    def action_back(self, from_mouse=False):
        if self.ready() and self.history and (from_mouse or not isinstance(self.focused, (Input, TextArea))):
            context = self.history.pop()
            self.switch_scope(context["root"], context)

    def switch_scope(self, root, context=None):
        self.hide_inspector()
        self.root = root
        self._scope_generation += 1
        self.snapshot = self.selected = None
        self.visible_rows, self.visible_agents = {}, {}
        self.collapsed = set(context["collapsed"]) if context else set()
        self.selected_key = context["selected_key"] if context else group_key(root)
        self._table_signature = None
        self._restore_scroll = context["scroll"] if context else (0, 0, 0)
        search = self.query_one("#filter", Input)
        search.value = context["search"] if context else ""
        search.display = context["search_visible"] if context else False
        self.query_one("#agents", DataTable).clear(columns=True)
        self.query_one("#local-view").remove_class("populated")
        self.query_one("#empty", Static).update("Loading universe…")
        self.query_one("#empty").display = True
        self.set_status("")
        self.refresh_snapshot()

    def action_fold(self):
        if not self.navigable():
            return
        row = self.visible_rows.get(self.selected_key)
        if row and row["kind"] == "group":
            if self.query_one("#filter", Input).value.strip():
                self.set_status("Search reveals matching groups. Esc clears search before folding.")
                return
            if row["path"] in self.collapsed:
                self.collapsed.remove(row["path"])
            else:
                self.collapsed.add(row["path"])
            self.populate_table()

    def action_tree_left(self):
        if not self.navigable():
            return
        row = self.visible_rows.get(self.selected_key)
        if row and row["kind"] == "group" and row["expanded"] and not self.query_one("#filter", Input).value:
            self.action_fold()
        elif row and row["parent_key"]:
            self.select_key(row["parent_key"])

    def action_tree_right(self):
        if not self.navigable():
            return
        row = self.visible_rows.get(self.selected_key)
        if row and row["kind"] == "group":
            if not row["expanded"]:
                self.action_fold()
            else:
                child = next((r for r in self.visible_rows.values() if r["parent_key"] == row["key"]), None)
                if child:
                    self.select_key(child["key"])

    @on(Input.Changed, "#filter")
    def filter_changed(self):
        self.populate_table()

    @on(Input.Submitted, "#filter")
    def filter_submitted(self):
        self.query_one("#agents", DataTable).focus()

    def action_filter(self):
        if self.ready():
            self.hide_inspector(restore_focus=False)
            search = self.query_one("#filter", Input)
            search.display = True
            # Widget.focus() is deferred; the rest of a terminal input batch
            # must see this focus immediately, without a queued table refocus.
            self.screen.set_focus(search)

    def action_clear_filter(self):
        if self.draft:
            self.cancel_draft()
            return
        if self.moving and not self.operating:
            self.cancel_move()
            return
        self.hide_inspector()
        self.query_one("#filter", Input).value = ""
        self.query_one("#filter").display = False
        self.set_status("")
        self.query_one("#agents", DataTable).focus()

    def action_refresh(self):
        """Read everything again, plugins too: a plugin repaired on disk loads again here, and its palette entries show."""
        columns.reset_plugin_caches()
        self.load_plugin_registry()
        self.refresh_snapshot()

    def action_help(self):
        if self.ready():
            self.push_screen(Details("Keyboard & mouse", KEYS + self.plugin_help()))

    @work(group="plugin-registry", exclusive=True, exit_on_error=False)
    async def load_plugin_registry(self):
        """Find the palette actions and screens of the plugins on in this tree, off the event loop."""
        # From the opened root, not the portal being shown: the palette stays the same as you move between
        # subverses, and each entry says "<plugin> is off in <scope>" where it is off.
        self.registry_generation = loader.generation()
        try:
            registry = await asyncio.to_thread(self.plugin_service.registry, self.home)
        except Exception as error:
            self.set_status(f"Plugins could not be read: {error}", error=True)
            return
        self.plugin_actions = registry["actions"]
        self.plugin_screens = registry["screens"]

    def plugin_help(self):
        """The `?` help lines for what plugins add to the command palette; empty without plugins."""
        lines = [f"{'Ctrl+p':<14} {plugin}: {name}" for plugin, name in sorted(self.plugin_actions)]
        lines += [f"{'Ctrl+p':<14} {plugin}: {name} (screen)" for plugin, name in sorted(self.plugin_screens)]
        return "\n\nPLUGINS (command palette)\n" + "\n".join(lines) if lines else ""

    def run_plugin_action(self, key):
        entry = self.plugin_actions.get(key)
        if entry is None or not self.ready():
            return
        scope, row = self.target_scope(), self.visible_rows.get(self.selected_key)
        row = dict(row) if row else None
        self.submit_operation(f"{entry[0]}: {entry[1]}", self.plugin_service.run_action, scope, entry, row,
                              after=lambda text: self.set_status(text) if text else None, plugin=True)

    async def run_action(self, action, default_namespace=None, namespaces=None):
        """Run an action (a key binding, a button). One a plugin's screen or widget raises is that plugin's
        failure: it is contained here, because an exception that reaches the app's message loop ends the loop
        and with it the dashboard, with no message."""
        try:
            return await super().run_action(action, default_namespace, namespaces)
        except Exception as error:
            if plugin_of(error) is None:
                raise
            self._handle_exception(error)
            return True

    def _handle_exception(self, error):
        """An exception that came out of a plugin's code on the event loop (its screen composing, mounting or
        handling a key, a worker or a widget it made, one that cannot render) is that plugin's failure, not the
        dashboard's: record it, close the plugin's screen, take its failing widgets out and say so. Anything else
        ends the app as Textual does."""
        found = plugin_of(error)
        if found is None:
            return super()._handle_exception(error)
        name, loaded, package = found
        self._close_dead_pump(sys._getframe(1), package)
        error = getattr(error, "error", error) if isinstance(error, WorkerFailed) else error  # say what the worker raised
        if loaded is not None:
            self.plugin_service.record(loaded, "screen or widget", error, self.home)
        message = f"{name}: its screen or widget failed: {error_text(error)}"
        self.call_later(self.close_plugin_screens, package, message)  # off this call: the failing widget is still unwinding

    def _close_dead_pump(self, caller, package):
        """Textual reports a widget's failure from inside its message loop and then ends that loop, but the widget still
        takes messages that nobody will ever read; anything that waits for every widget to settle (Textual's test pilot,
        this dashboard's own driver) would wait on it forever until it is taken out. Mark it closing at once, so
        nothing is queued for it. Only when the report comes from where the loop really ends (its start-up, or a
        message it could not handle), never from a timer or a worker, after which the widget lives on; and only for
        the failing plugin's own widget or screen, never one of the dashboard's."""
        if caller.f_code.co_name not in ("_pre_process", "_process_messages_loop"):
            return
        pump = caller.f_locals.get("self")
        if pump is None or pump is self or not hasattr(pump, "_closing"):
            return
        owners = getattr(pump, "ancestors_with_self", [pump])
        if any(type(node).__module__ == package or type(node).__module__.startswith(package + ".")
               or getattr(node, "mv_plugin_package", None) == package for node in owners):
            pump._closing = True

    @staticmethod
    async def _drain(pump, skip=lambda callback: False):
        """Run the callbacks still queued for a widget whose message loop has ended, as its loop would have: a wait
        for every widget to settle (one began before it died) gets its answer. Other messages for it are dropped, and
        so are the callbacks `skip` names. Textual's loop may already have taken the next one out of the queue, to see
        whether it could merge it with the one that failed: that one comes first."""
        from textual import events
        from textual._callback import invoke
        queue = pump._message_queue
        pending, pump._pending_message = getattr(pump, "_pending_message", None), None
        while pending is not None or not queue.empty():
            message = pending if pending is not None else queue.get_nowait()
            pending = None
            if isinstance(message, events.Callback) and not skip(message.callback):
                try:
                    await invoke(message.callback)
                except Exception:
                    pass

    async def close_plugin_screens(self, package, message=""):
        """Close the failing plugin's screens, and only its, leaving every other screen and its unsaved input alone,
        wherever it is in the stack. Textual closes only the top screen: the failing plugin's screens on top close now;
        one under another screen (a plugin's opened from the palette over it, or one it opened itself) stops running
        at once, none of its own code running any more (its handlers, such as the one for being shown again, and its
        watchers), and closes as soon as it is on top again, so it is never shown in the meantime. Then take the plugin's
        widgets out of every screen that stays.

        A widget whose message loop ended with the failure is left attached by Textual with nobody to process its
        messages, and one that cannot render fails every layout; either keeps the screen from ever settling. Where a
        plugin's widgets were part of the local view, one line says what happened in their place. The status line says
        so last, once all of that is done: a failure shown there is already contained."""
        try:
            await self._close_plugin_screens(package, message)
        finally:
            try:
                self.set_status(message, error=True)
            except NoMatches:  # the dashboard is closing: there is no status line left to say it on
                pass

    async def _close_plugin_screens(self, package, message):
        def inside(module):
            return module == package or module.startswith(package + ".")

        def theirs(node):
            return inside(type(node).__module__) or getattr(node, "mv_plugin_package", None) == package


        silenced = []
        for screen in self.screen_stack[1:]:  # all of its screens, before any is popped: popping one runs its watchers too
            if theirs(screen):
                for node in (screen, *screen.walk_children(with_self=False)):  # nothing of it runs from here on
                    for timer in list(getattr(node, "_timers", ())):
                        timer.stop()
                    self.workers.cancel_node(node)
                    self.silence(node, inside)
                    silenced.append(node)
                    if not node.is_running:  # its loop ended with the failure: answer what was queued behind it
                        await self._drain(node, skip=lambda callback: callback_of(callback, inside))
        self.unwatch(silenced)
        while len(self.screen_stack) > 1 and theirs(self.screen):
            await self.pop_screen()
        for screen in self.screen_stack[1:]:
            if theirs(screen):
                self.doomed.add(screen)
        views = []
        for screen in self.screen_stack:
            for widget in list(screen.walk_children(with_self=False)):
                if not widget.is_attached:
                    continue
                task = getattr(widget, "_task", None)
                ours = theirs(widget)
                if ours and isinstance(widget.parent, LocalView) and widget.parent not in views:
                    views.append(widget.parent)
                if task is not None and task.done() and not widget.is_running:
                    widget._closing = True
                    await self._drain(widget)
                    try:
                        await widget._message_loop_exit()  # what a widget's loop does when it ends: unmount and detach
                    except Exception:
                        pass
                elif ours:
                    await widget.remove()
        for view in views:
            await view.mount(Static(message, markup=False, classes="view-error"))

    @staticmethod
    def silence(node, inside):
        """Stop the failed plugin's own code running on `node`: its handlers, such as the one for the screen being
        shown again, which may open screens or start work, and the callbacks it queued. `inside(module)` says whether
        a module is the plugin's. Textual's own handlers and callbacks stay, so the node still answers Textual's waits
        and is removed as usual; taking every message away would leave it never removed."""
        handlers, dispatch = node._get_dispatch_methods, node._dispatch_message

        def not_theirs(method_name, message):
            for owner, handler in handlers(method_name, message):
                if not inside(owner.__module__):
                    yield owner, handler

        async def without_their_callbacks(message):
            if isinstance(message, events.Callback) and callback_of(message.callback, inside):
                return
            await dispatch(message)

        node._get_dispatch_methods = not_theirs
        node._dispatch_message = without_their_callbacks
        # A reactive's watcher is not a message: Textual looks watch_NAME up on the object each time the reactive
        # changes, and the screen's own stack_updates changes whenever the screen above it opens or closes.
        for owner in type(node).__mro__:
            if inside(owner.__module__):
                for name, value in vars(owner).items():
                    if name.startswith(("watch_", "_watch_")) and callable(value):
                        setattr(node, name, lambda: None)  # called with no arguments, whatever the watcher took

    def unwatch(self, nodes):
        """Take the watchers `nodes` registered on other objects (`self.watch(other, "name", callback)`) off them:
        Textual keeps those on the watched object, the app or another widget, and runs them until the node closes."""
        ours = {id(node) for node in nodes}
        for holder in (self, *(widget for screen in self.screen_stack for widget in screen.walk_children(with_self=True))):
            for entries in (getattr(holder, "__watchers", None) or {}).values():
                entries[:] = [(node, callback) for node, callback in entries if id(node) not in ours]

    def pop_screen(self):
        """Close the top screen, and then any failed plugin's screen that this leaves on top (close_plugin_screens)."""
        done = super().pop_screen()
        if len(self.screen_stack) > 1 and self.screen in self.doomed:
            self.call_later(self.close_doomed)
        return done

    async def close_doomed(self):
        while len(self.screen_stack) > 1 and self.screen in self.doomed:
            self.doomed.discard(self.screen)
            await self.pop_screen()

    def get_system_commands(self, screen):
        yield from super().get_system_commands(screen)
        yield SystemCommand("Plugins", "Turn plugins on or off and edit their settings", self.action_plugins)
        yield SystemCommand("Columns", "Choose and order the agent list's columns", self.action_columns)
        yield SystemCommand("Model", "Choose the selected agent's model and effort for its next resume",
                            self.action_set_model)
        yield SystemCommand("Rename", "Rename the selected agent in its row", self.action_rename)
        yield SystemCommand("Retired agents", "Show or hide retired agents until the dashboard quits",
                            self.action_toggle_retired)

    def action_toggle_retired(self):
        """H: retired agents are listed or not; the choice lasts until the dashboard quits."""
        if not self.navigable():
            return
        self.retired_shown = not self.retired_shown
        count = ((self.snapshot or {}).get("counts") or {}).get("retired", 0)
        self.set_status(f"Retired agents {'shown' if self.retired_shown else 'hidden'} ({count} here)."
                        if count else f"Retired agents {'shown' if self.retired_shown else 'hidden'}: none here.")
        self.populate_table()
        self.show_totals()

    def plugin_palette(self):
        """[(title, help, callback)] of what plugins add to the command palette, in a stable order.

        The titles are plugin text: PluginCommands shows them as Text, never as markup."""
        entries = []
        for key in sorted(self.plugin_actions):
            plugin, name = key
            entries.append((f"{plugin}: {name}", f"{plugin}: run for the selected row or group",
                            lambda key=key: self.run_plugin_action(key)))
        for (plugin, name), (loaded, reference) in sorted(self.plugin_screens.items()):
            entries.append((f"{plugin}: {name}", f"{plugin}: open its screen",
                            lambda plugin=plugin, loaded=loaded, reference=reference, title=f"{plugin}: {name}":
                            self.open_plugin_screen(plugin, loaded, reference, title)))
        return entries

    def action_plugins(self):
        if self.ready():
            root = self.target_scope()
            self.load_plugin_registry()  # a plugin repaired since the last look loads again
            self.push_screen(PluginsScreen(root, self.scope_name(root), self.plugin_service), self.plugins_changed)

    @work(group="columns-screen", exclusive=True, exit_on_error=False)
    async def action_columns(self):
        """The Columns screen for the listed universe's view, the file its columns come from; the plugin columns it
        offers are read off the event loop first, since loading plugins can wait."""
        if not self.ready():
            return
        root = self.root
        offered = await asyncio.to_thread(plugin_column_choices, root)
        self.push_screen(ColumnsScreen(root, self.scope_name(root), offered), self.columns_changed)

    def columns_changed(self, saved):
        if saved:
            self.set_status(f"Columns saved to {view_file(self.root)}")
            columns.reset_plugin_caches()  # the plugin columns to resolve may have changed
            self.refresh_snapshot()

    def plugins_changed(self, changed):
        if isinstance(changed, str) and changed:  # a plugin screen left a status line
            self.set_status(changed)
        if changed:
            columns.reset_plugin_caches()  # resolved plugin columns and panels may be out of date
            self.host_failed = False
            self.check_host()
            self.refresh_snapshot()
            self.load_plugin_registry()

    @work(group="plugin-screen", exit_on_error=False)
    async def open_plugin_screen(self, plugin, loaded, reference, title=None):
        """Open a plugin's screen from the palette, over whatever screen is open (the Plugins screen, another plugin's).
        Only an operation, a draft or a move under way keeps it from opening, and the status line says so."""
        if self.operating or self.draft is not None or self.moving is not None:
            what = "an operation" if self.operating else "a draft" if self.draft is not None else "a move"
            self.set_status(f"{title or plugin}: not opened while {what} is under way; finish it first", error=True)
            return
        root = self.target_scope()
        try:
            screen = await in_daemon(self.plugin_service.screen_class, loaded, reference)  # imports the plugin's module
            if plugin not in await asyncio.to_thread(self.plugin_service.on_here, root):
                self.set_status(f"{plugin} is off in {universe_name(root)}: turn it on from the Plugins screen (P)", error=True)
                return
            opened = screen(root=root, backend=self.backend)
            # The highlighted agent's row, a copy (1.25): None on a group's row or with no agent highlighted. A screen
            # written before 1.25 that has a row of its own, in its class or set when it was built, keeps it.
            if getattr(opened, "row", None) is None:
                opened.row = columns.plugin_row(self.selected) if self.selected else None
            self.push_screen(opened, self.plugin_screen_closed)
        except Exception as error:
            await asyncio.to_thread(self.plugin_service.record, loaded, f"screen {reference}", error, root)
            self.set_status(f"{plugin}: screen failed: {error_text(error, kind=False)}", error=True)

    def plugin_screen_closed(self, result):
        """A plugin screen may leave a status line by dismissing with text."""
        if isinstance(result, str) and result:
            self.set_status(result)

    def action_details(self):
        if self.ready() and (row := self.visible_rows.get(self.selected_key)):
            fields = (("summary", "CURRENT WORK"), ("task", "INITIAL PROMPT"), ("phase", "REPORTED PHASE"),
                      ("live", "TERMINAL"), ("status", "HARNESS STATUS"), ("focus_line", "FOCUS"),
                      ("retirement", "RETIRED"), ("predecessors", "SUCCESSOR OF"), ("former_names", "FORMER NAMES"),
                      ("attention", "NEEDS ATTENTION"), ("launch_refused", "LAUNCH REFUSED"),
                      ("weaker_limits", "WEAKER LIMITS"), ("launch_mode", "LAUNCH MODE"),
                      ("fallback_reason", "FALLBACK"), ("plugin_outcomes", "PLUGINS"),
                      ("reason", "OBSERVATION"), ("last_answer", "LAST ANSWER"),
                      ("usage_detail", "NATIVE SESSION USAGE"), ("universe", "UNIVERSE"), ("id", "AGENT ID")) if self.selected else (
                          ("description", "DESCRIPTION"), ("path", "CONFIGURATION & STATE"), ("total", "AGENTS INCLUDING SUBVERSES"))
            mode = (row.get("runtime") or {}).get("native_mode") if self.selected else None
            refused = launch_refusal(row) if self.selected else None
            row = {**row, "launch_mode": f"{mode['mode']} ({mode['policy']})" if mode else "",
                   **({"phase": phase_label(row) or "—", "summary": summary_label(row) or "—"} if self.selected else {}),
                   "fallback_reason": (mode or {}).get("fallback_reason") or "",
                   "attention": attention(row) if self.selected else "",
                   **(retirement_fields(row) if self.selected else {}),
                   "launch_refused": f"{refused['at']}: {refused['reason']}" if refused else "",
                   "weaker_limits": "\n".join(weakened_limit_lines((row.get("runtime") or {}).get("weakened_limits")))
                   if self.selected else "",
                   "plugin_outcomes": plugin_outcomes(row)[0] if self.selected else "",
                   # the whole outcome of the last answer sent from here, which the inspector may cut short
                   "last_answer": (self.prompt_outcomes.get(row.get("id")) or ("",))[0] if self.selected else ""}
            content = "\n\n".join(f"{label}\n{row.get(key, '—')}" for key, label in fields
                                    if key not in ("task", "attention", "launch_refused", "weaker_limits", "retirement",
                                                   "predecessors", "former_names",
                                                   "launch_mode", "fallback_reason", "plugin_outcomes", "last_answer")
                                    or row.get(key))
            self.push_screen(Details(row["name"], content))

    def action_preview(self):
        if self.ready():
            if self.inspector.row:
                self.hide_inspector()
            else:
                self.cancel_inspector_timer()
                self.open_inspector(self.selected_key)

    def cancel_inspector_timer(self):
        if self.inspector_timer:
            self.inspector_timer.stop()
            self.inspector_timer = None

    def queue_inspector(self, key):
        """Retarget an already open inspector after the selection settles."""
        if self.ready():
            self.cancel_inspector_timer()
            self.inspector_timer = self.set_timer(inspect_delay(), lambda: self.open_inspector(key))

    def open_inspector(self, key):
        self.inspector_timer = None
        if self.ready() and (row := self.visible_rows.get(key)):
            self.inspector.show(row)

    def hide_inspector(self, *, restore_focus=True):
        self.cancel_inspector_timer()
        self.inspector.close()
        if restore_focus:
            self.query_one("#agents", DataTable).focus()

    def target_scope(self):
        row = self.visible_rows.get(self.selected_key)
        return Path(row["universe"] if row["kind"] == "agent" else row["path"]) if row else self.root

    def scope_name(self, root):
        return next((g["name"] for g in (self.snapshot or {}).get("groups", []) if g["path"] == str(root)), root.name)

    def action_quit(self):
        if len(self.screen_stack) > 1:
            self.screen.dismiss(None)
        elif self.draft and not self.operating:
            self.cancel_draft()
        elif self.moving and not self.operating:
            self.cancel_move()
        elif not self.operating or self.operating_plugin:
            self.exit()  # a plugin's action that has not returned is left behind in its daemon thread
        else:
            self.set_status("An action is still running. You can quit when it finishes.")


def start(root, backend=None):
    MultiverseApp(root, backend).run()
    # Leave the heap to the operating system: freeing the transcript index object by object took up to 0.65 s after q.
    gc.freeze()
