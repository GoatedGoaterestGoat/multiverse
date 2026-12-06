"""The Plugins screen: which plugins are on in a scope, and each one's settings.

`PluginsScreen` lists the plugins a scope sees with their state, turns them on
and off (`plugins.json` of that scope), asks which access to grant one that can
work with less than it asks for, and opens their settings. A plugin that
registered its own settings screen gets it; every other plugin gets
`PluginSettingsScreen`, a field screen generated from the JSON Schema its
manifest ships. All plugin work goes through the app's PluginService, off the
event loop, and a failure shows on the screen's error line.
"""
import asyncio
import textwrap
from pathlib import Path

from rich.cells import cell_len
from rich.text import Text
from textual import work
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Label, Static

from .. import store
from ..display import clean, sentence
from ..plugins import access as plugin_access, loader, packages as plugin_packages, requirements
from ..plugins.settings import DELETE
from .columns import COLUMNS
from .plugin_service import universe_name
from ..plugins import installer as plugin_installer
from .screens import ChoiceScreen, Details, Form
from .secrets_screen import SecretsScreen
from .settings import BOOL_OPTIONS, MISSING, NULL, FieldScreen, convert, field, shown

STATES = {"on": "on", "loaded": "on", "off": "off", "failed": "failed to load", "unusable": "unusable",
          "untrusted": "needs trust", "changed": "changed: needs trust", "incompatible": "incompatible",
          "invalid": "invalid", "missing": "missing", "safe-mode": "safe mode"}


def state_text(item):
    return STATES.get(item.get("state"), clean(item.get("state") or "unknown"))


PROVIDES = (("columns", "columns"), ("panels", "widgets"), ("screens", "screens"), ("actions", "palette actions"),
            ("commands", "mv2 commands"), ("statusline", "status-line items"), ("events", "events"),
            ("services", "services"))


def provided(provides):
    """What a plugin adds, as `columns a, b · widgets c`; empty when nothing is known or it adds nothing. A column
    standing in for a core one is said by core's title ("replaces the Context column"), so it is never silent."""
    if not isinstance(provides, dict):
        return ""
    shown = []
    replaced = [clean(COLUMNS[key].title) for key in provides.get("replaces") or () if key in COLUMNS]
    if replaced:
        shown.append(f"replaces the {' and '.join(replaced)} column{'s' if len(replaced) > 1 else ''}")
    for key, label in PROVIDES:
        value = provides.get(key)
        if isinstance(value, (list, tuple)) and value:
            shown.append(f"{label} {', '.join(clean(str(name)) for name in value)}")
        elif isinstance(value, int) and not isinstance(value, bool) and value:
            shown.append(f"{value} {label}")  # a count, e.g. services
    return " · ".join(shown)


FOLLOW = 1.0  # seconds between the open screen's checks for changes made elsewhere (follow)


def follow_seconds():
    """FOLLOW, or 0.1 under the test suite's shorter waits (store.fast_test_timings)."""
    return 0.1 if store.fast_test_timings() else FOLLOW


def file_stamp(path):
    """(modified time, size, inode) of a file, or None when it is missing: a change by any writer changes it."""
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size, info.st_ino


def levels(item):
    """The access levels a person may grant this plugin when turning it on here, highest first: None when there is
    nothing to choose (it needs all it asks for), empty when a cap here leaves less than it needs."""
    found = item.get("access") if isinstance(item.get("access"), dict) else {}
    order = plugin_access.LEVELS
    request, minimum, ceiling = found.get("request"), found.get("minimum"), found.get("ceiling")
    if request not in order or minimum not in order or order.index(request) <= order.index(minimum):
        return None
    top = min(order.index(request), order.index(ceiling)) if ceiling in order else order.index(request)
    return list(reversed(order[order.index(minimum):top + 1]))


def access_line(item):
    """Its access here, or what it asks for while it is off, in mv2 plugins info's words, with what caps it here (the
    process's MV2_EFFECTS, the universe's access_ceiling); None for a plugin that says nothing about access."""
    found = item.get("access") if isinstance(item.get("access"), dict) else {}
    request, minimum, level = found.get("request"), found.get("minimum"), found.get("level")
    if not request:
        return None
    asks = f"it asks for {clean(request)}" + (f", at least {clean(minimum)}" if minimum and minimum != request
                                              else ", and needs it")
    if not level:
        return f"Access: {asks}; it has none while it is off"
    line = f"Access here: {clean(level)} ({asks})"
    caps = {entry.get("by"): entry.get("level") for entry in found.get("limited_by") or () if isinstance(entry, dict)}
    if caps.get("MV2_EFFECTS"):
        line += f"; MV2_EFFECTS caps every plugin in this process at {clean(caps['MV2_EFFECTS'])}"
    if caps.get("access_ceiling"):
        line += f"; this universe's access_ceiling allows at most {clean(caps['access_ceiling'])}"
    return line


def permission_lines(item):
    """What the plugin may do here: what its access level allows, then what that level holds back, each with the
    level it needs. A plugin that is off has no level yet, so its line says what it asks for."""
    texts = lambda values: "; ".join(clean(str(value)) for value in values)
    found = item.get("access") if isinstance(item.get("access"), dict) else {}
    if not item.get("on") or found.get("allowed") is None:  # off (no level), or a listing that doesn't say
        if not item.get("permissions"):
            return []
        return [("Allowed to: " if item.get("on") and "allowed" not in found else "Asks to: ") + texts(item["permissions"])]
    lines = ["Allowed to: " + texts(found["allowed"])] if found["allowed"] else []
    held = [entry for entry in found.get("held_back") or () if isinstance(entry, dict)]
    if held:  # with the one change that would give it what it asks for (a grant, the ceiling or MV2_EFFECTS)
        hint = f" ({clean(str(found['raise']))})" if found.get("raise") else ""
        lines.append(f"Held back by its {clean(str(found.get('level')))} access{hint}: "
                     + "; ".join(f"{clean(str(entry.get('text')))} (needs {clean(str(entry.get('needs')))})" for entry in held))
    return lines


def answering_unconfirmed(item):
    """An on plugin whose act access doesn't yet cover answering agents' prompts here: act carries that from API 1.25,
    but only once a person allows it (a)."""
    found = item.get("access") if isinstance(item.get("access"), dict) else {}
    return bool(item.get("on")) and found.get("answering") is False


def describe(item):
    """The selected plugin in a few lines: what it is, why it is not working and what it last did wrong."""
    lines = [f"{clean(item['name'])} {clean(item.get('version') or '')} · {clean(item.get('source') or '')}".rstrip()]
    # First, where the person looks: a plugin that came with a project must not silently replace one that came with mv2.
    overridden = {str(over.get("directory")) for over in item.get("overrides") or ()}
    for over in item.get("overrides") or ():
        lines.append(f"Overrides the {clean(over.get('source'))} {clean(item['name'])} plugin ({clean(over.get('directory'))})")
    if item.get("required"):  # even when it is off: that is why no agent starts
        lines.append("Required: no agent here starts without it")
    if item.get("description"):
        lines.append(clean(item["description"]))
    record = item.get("install")
    if record:
        commit = f" at {clean(record['commit'])[:12]}" if record.get("commit") else ""
        lines.append(f"Installed from {clean(record.get('source') or '')}{commit} (u updates, d removes)")
    if item.get("problem"):
        lines.append("Problem: " + clean(item["problem"]))
    adds = provided(item.get("provides"))
    if adds:
        lines.append("Adds here: " + adds)
    access = access_line(item)
    if access:
        lines.append(access)
    if answering_unconfirmed(item):
        lines.append("Answering agents' waiting prompts: not yet. Its act access covers that only once you allow it "
                     "(a allows it)")
    lines += permission_lines(item)
    for shadow in item.get("shadowed") or ():
        if str(shadow.get("directory")) in overridden:
            continue
        lines.append(f"Shadows a {clean(shadow.get('source'))} plugin at {clean(shadow.get('directory'))}")
    packages = item.get("packages")
    if packages:
        if packages.get("installed"):
            lines.append(f"Python packages: {len(packages['packages'])}, installed")
        elif packages.get("packages"):
            hint = " (Enter reviews and installs them)" if item["on"] else " (Space asks before installing them)"
            lines.append(f"Python packages: {len(packages['packages'])}, not installed{hint}")
        if packages.get("problem") and not packages.get("packages"):
            lines.append("Python packages: " + clean(packages["problem"]))
    settings = item.get("settings")
    if settings:
        lines.append("Settings: " + clean(settings.get("path") or "") + (" (unusable)" if settings.get("problem") else ""))
        lines += ["Note: " + clean(note) for note in settings.get("notes") or ()]  # its own check's advice (1.15)
    lines += ["Error: " + clean(text) for text in (item.get("errors") or [])[-3:]]
    return "\n".join(lines)


class PluginsScreen(ModalScreen):
    """Plugins in one scope: Space turns one on or off there, Enter opens its settings."""
    DEFAULT_CSS = """
    PluginsScreen .cerror { height: auto; color: $mv-red; }
    """
    BINDINGS = [Binding("escape", "close", "Close"), Binding("space", "toggle", "On / off"),
                Binding("enter", "settings", "Configure"), Binding("i", "install", "Install"),
                Binding("u", "update", "Update"), Binding("d", "remove", "Remove"), Binding("h", "host", "Host"),
                Binding("a", "allow_answering", "Allow answering", show=False)]

    def __init__(self, root, name="", service=None):
        super().__init__()
        self.root, self.scope_name, self.service = Path(root), name or Path(root).name, service
        self.items, self.problems, self.host = [], [], None
        self.changed = self.busy = self.opening = self.installing = False
        self.waiting = None  # why Esc must wait: a fetch or install under way would leave files behind
        self.wanted = None  # (name, placement) to select once a read that has it is drawn: a plugin just installed
        # Rows keys wait on. `held`: the row selected when an install finished and the new row wasn't drawn, until
        # the person moves off it. `stale`: rows whose record is from before an update, each until a read draws the
        # current records (one per update: a second failed reread never lets the first go).
        self.held, self.stale = None, set()
        self.hold_note = None  # (text, "held" or "stale"): the status line last shown about a hold, and whose
        self.width = self.lines = 0  # a row's width when its names were last cut to it, and the lines of all rows
        self.reads = 0  # list reads started: only the latest shows what it read
        self.note = None  # a status line a plugin screen left

    def compose(self):
        with Vertical(id="plugins-dialog"):
            yield Label("Plugins · " + clean(self.scope_name), classes="detail-title", markup=False)
            yield DataTable(id="plugins-table", cursor_type="row", zebra_stripes=False)
            with VerticalScroll(id="plugin-about"):
                yield Static("Reading…", id="plugin-details", markup=False)
            yield Static("", classes="cerror", markup=False)
        yield Footer()

    def on_mount(self):
        self.service = self.service or self.app.plugin_service
        self.query_one("#plugins-table", DataTable).add_columns("Name", "Here", "State", "Version", "Errors")
        self.generation, self.stamp = loader.generation(), self.read_stamp()
        self.secrets_stamp = self.read_secrets_stamp()
        self.load()
        self.set_interval(follow_seconds(), self.follow)

    def on_resize(self):
        self.call_after_refresh(self.refit)  # after the layout, when the table has its new width

    def refit(self):
        """Cut the rows to a new width from the list already read: a row's cut depends only on the list and the width,
        so a resize needs no read, and the rows never keep the old width's cut until the next follow tick."""
        if self.items and self.row_width() != self.width:
            self.fill(read=False)

    def follow(self):
        """Read the list again when a plugin finished loading (or failed to), plugins.json changed from outside
        (a grant, an access_ceiling, a plugin turned on or off), or a secret was set or cleared anywhere (another
        terminal's mv2 plugins secret), since it was read; otherwise refit the rows, should a resize have come before
        the table had its new width. Never while a chooser or a screen of its own is open on top, or a change it
        started is under way: the next tick catches up."""
        if self.busy or self.opening or self.app.screen is not self:
            return
        stamp, secrets_stamp = self.read_stamp(), self.read_secrets_stamp()
        if loader.generation() != self.generation or stamp != self.stamp or secrets_stamp != self.secrets_stamp:
            self.generation, self.stamp, self.secrets_stamp = loader.generation(), stamp, secrets_stamp
            self.load()  # the stamps first, so a slow read isn't started again by the next tick
        else:
            self.refit()

    def row_width(self):
        """The cells a row has: the table's, less the scroll bar where the rows reach the table's half of the dialog
        (reckoned, because it shows only after they are drawn)."""
        table = self.query_one("#plugins-table", DataTable)
        return (table.size.width or 200) - (2 if self.lines + 2 > table.parent.size.height // 2 else 0)

    def read_stamp(self):
        """The stamps of this universe's plugins.json and of those above, whose requirements hold here too."""
        return tuple(file_stamp(universe / "plugins.json") for universe in requirements.chain(self.root))

    def read_secrets_stamp(self):
        """The secret store's stamp (a stat, never a value), or None when it can't be read."""
        try:
            return self.service.secrets_stamp(self.root)
        except Exception:
            return None

    def error(self, message=""):
        self.query_one(".cerror", Static).update(clean(message))

    def hold_error(self, message, owner):
        """A status line about a held row (`owner`: "held" or "stale"): it goes when that hold is let go."""
        self.hold_note = (clean(message), owner)
        self.error(message)

    def release(self, message=""):
        """Let the held row go, and replace the status line about it if it still shows (not one written since)."""
        self.held = None
        self.release_note("held", message)

    def release_note(self, owner, message=""):
        """Replace the status line `owner`'s hold wrote, if it still shows: never another hold's, or a newer line."""
        if (self.hold_note and self.hold_note[1] == owner
                and str(self.query_one(".cerror", Static).render()) == self.hold_note[0]):
            self.error(message)
            self.hold_note = None

    def selected(self):
        table = self.query_one("#plugins-table", DataTable)
        if not table.row_count:
            return None
        name = str(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value)
        return next((item for item in self.items if item["name"] == name), None)

    @work(group="plugins-load", exit_on_error=False)
    async def load(self, keep=None):
        """The list first, then the universe's plugin problems and the host: each shows as soon as it is read, so a
        plugin still loading (whose problems are only known once it has) never keeps the list from showing. Reads
        can overlap (a follow tick, an action's reread): only the latest started shows what it read, so an older
        one finishing last never draws over a newer state."""
        self.reads += 1
        mine = self.reads
        try:
            items = await asyncio.to_thread(self.service.listing, self.root)
            await asyncio.to_thread(self.read_packages, items)
        except Exception as error:
            if mine == self.reads:
                self.query_one("#plugin-details", Static).update("Plugins unavailable.")
                self.error(str(error))
            return
        if mine != self.reads:
            return
        self.items = items
        self.fill(keep)
        try:
            problems = await asyncio.to_thread(self.service.problems, self.root)
            if mine != self.reads:
                return
            self.problems = problems
            self.describe_selected()
            host = await asyncio.to_thread(self.service.host_state, self.root)
            if mine != self.reads:
                return
            self.host = host
            self.describe_selected()
        except Exception as error:
            if mine == self.reads:
                self.error(str(error))

    def read_packages(self, items):
        """Each plugin's Python packages and whether they're installed, for all of them in one call: one call per
        plugin listed every plugin again for each, which was most of a read's time."""
        try:
            found = self.service.packages_states(self.root, [item["name"] for item in items])
        except Exception as error:
            found = {item["name"]: {"packages": [], "installed": False, "folder": None, "problem": str(error)}
                     for item in items}
        for item in items:
            item["packages"] = found.get(item["name"])

    def missing_packages(self, item):
        """The packages state when the plugin declares packages that aren't installed here, else None."""
        found = item.get("packages")
        return found if found and found.get("packages") and not found.get("installed") else None

    @work(group="plugins-packages-ask", exit_on_error=False)
    async def ask_packages(self, item, then):
        """Show what installing the plugin's packages means, the same words the CLI asks with, for the list as it is
        now (read again here, not when the screen opened); Install installs exactly that list off the event loop and
        then runs `then`, Cancel (or Esc) leaves the plugin as it is."""
        name = item["name"]
        try:
            found = await asyncio.to_thread(self.service.packages_state, self.root, name)
            if not (found and found.get("packages") and not found.get("installed")):  # installed meanwhile, or none
                then()
                return
            prompt = await asyncio.to_thread(self.service.packages_prompt, name, found)
        except Exception as error:
            self.busy = False
            self.error(str(error))
            return
        approved = Path(found["folder"]).name  # what the person says yes to: core refuses another list

        def chosen(choice):
            if choice != "install":
                self.busy = False
                self.error(f"{name}'s packages weren't installed" + ("; it stays off." if not item["on"] else "."))
                return
            self.error(f"Installing {name}'s Python packages…")
            self.install(name, then, approved)

        text = "\n".join(clean(line) for line in str(prompt).split("\n"))  # the plugin's names, as plain text
        self.app.push_screen(ChoiceScreen(f"Install {name}'s Python packages", [
            ("install", "Install them"), ("cancel", "Cancel" + (": it stays off" if not item["on"] else ""))],
            description=text), chosen)

    @work(group="plugins-packages", exit_on_error=False)
    async def install(self, name, then, approved):
        self.installing = True
        try:
            await asyncio.to_thread(self.service.install_packages, self.root, name, approved)
        except Exception as error:
            self.installing = self.busy = False
            self.error(str(error))  # core's reason names the plugin and what failed
            self.load()  # the row selected when it redraws: a Down pressed meanwhile is kept
            return
        self.installing, self.changed = False, True
        then()

    def fill(self, keep=None, read=True):
        """Draw the rows of the list last read; `read`: just read, so a hold waiting for a read can go."""
        table = self.query_one("#plugins-table", DataTable)
        if read and self.wanted and any(item["name"] == self.wanted[0]
                                        and (item.get("install") or {}).get("placement") == self.wanted[1]
                                        for item in self.items):
            # whichever read draws it first (a newer one can supersede the install's own), and only that install:
            # a same-name plugin from elsewhere isn't the one just installed
            keep, self.wanted = self.wanted[0], None
            self.release(f"{keep} is listed now, and selected: Space turns it on or off here.")
        if read and self.stale:  # this read has every row's current record
            self.stale.clear()
            self.release_note("stale")
        keep = keep or (self.selected() or {}).get("name")
        table.clear()
        # A narrow terminal cuts a long name, not a state: the details have the whole name. Where that leaves the names
        # too little, "required" goes on a line of its own, and then a long state breaks between its words. 10: Here and
        # the padding; 7: the least room a name keeps before its state breaks.
        for mark, wrap in ((" · required", False), ("\nrequired", False), ("\nrequired", True)):
            states = [state_text(item) + (mark if item.get("required") else "") for item in self.items]
            if wrap:  # with the width the line before reckoned
                fit = max(4, self.width - 10 - 7)
                states = ["\n".join(part for line in state.split("\n")
                                    for part in textwrap.wrap(line, fit, break_long_words=False) or [line])
                          for state in states]
            self.lines = sum(state.count("\n") + 1 for state in states)
            self.width = self.row_width()
            room = self.width - 10 - max((len(line) for state in states for line in state.split("\n")), default=5)
            if room >= 7:
                break
        room = max(4, room)  # the header's own width
        names = [clean(item["name"]) for item in self.items]
        rows = [(name if len(name) <= room else name[:room - 1] + "…", "on" if item["on"] else "off", state,
                 clean(item.get("version") or "—"), str(len(item["errors"])) if item.get("errors") else "")
                for item, name, state in zip(self.items, names, states)]
        # clear() keeps the widest the columns have been. Their new widths are set before a row is added: the table
        # measures a row only later, and cells drawn before that would stay cut to the old width.
        for index, column in enumerate(table.ordered_columns):
            column.content_width = max(cell_len(line) for cell in (str(column.label), *(row[index] for row in rows))
                                       for line in cell.split("\n"))
        for item, row in zip(self.items, rows):  # Text, not str: a plugin's words are never Rich markup
            table.add_row(*map(Text, row), height=row[2].count("\n") + 1, key=item["name"])
        if keep and any(item["name"] == keep for item in self.items):
            table.move_cursor(row=[item["name"] for item in self.items].index(keep), animate=False)
        self.describe_selected()

    def describe_selected(self):
        item = self.selected()
        text = describe(item) if item else "No plugins are installed here."
        if self.host and (self.host["needed"] or self.host["running"] or self.host.get("problem")):
            state = "running" if self.host["running"] else "off (h starts it)" if self.host["needed"] else "off"
            if self.host.get("problem"):
                state += " · status unknown"
            text = f"Plugin host: {state}" + "".join(f"\n  {clean(name)}: {clean(why)}" for name, why in self.host["stopped"].items()) \
                + (f"\n  {clean(self.host['problem'])}" if self.host.get("problem") else "") + "\n\n" + text
        # The universe's problems include each plugin's settings notes, so that one is never only on a screen nobody
        # opened; the selected plugin's own are already its Note lines above, and are not named twice.
        notes = ((item or {}).get("settings") or {}).get("notes") or ()
        problems = [problem for problem in self.problems
                    if not (item and problem.startswith(f"{item['name']}: ") and any(problem.endswith(note) for note in notes))]
        if problems:
            text += "\n\n" + "\n".join("• " + clean(problem) for problem in problems)
        self.query_one("#plugin-details", Static).update(text)

    def held_back(self, item):
        """Whether keys must wait on this row: an install finished while it was selected and the new row wasn't
        drawn, so a key pressed now would act on this one, not the plugin just installed."""
        if item is None or item["name"] not in self.stale and item["name"] != self.held:
            return False
        name, stale = clean(item["name"]), item["name"] in self.stale
        self.hold_error(f"{name} was updated but the list couldn't be read again, so keys don't act on it until it "
                        "is (reopen the screen to try again)." if stale else
                        f"The plugin just installed isn't listed yet, so keys don't act on {name} until you move "
                        "to another row.", "stale" if stale else "held")
        return True

    def on_data_table_row_highlighted(self, event):
        if self.held and (self.selected() or {}).get("name") != self.held:
            self.release()  # the person moved off it
        self.describe_selected()

    def on_data_table_row_selected(self, event):
        self.action_settings()

    def action_close(self):
        if self.installing:  # the install would go on without the screen that turns the plugin on afterwards
            self.error(f"Installing Python packages: wait for it to finish (it gives up after "
                       f"{plugin_packages.INSTALL_SECONDS // 60} minutes).")
            return
        if self.waiting:
            self.error(self.waiting)
            return
        self.dismiss(self.note or self.changed)

    def action_toggle(self):
        item = self.selected()
        if item is None or self.busy or self.held_back(item):
            return
        self.busy = True  # also while the access chooser is open, so a held Space opens one
        self.error("")
        if not item["on"] and self.missing_packages(item):  # asked first: turning it on would only fail to load
            self.ask_packages(item, lambda: self.turn_on(item))
            return
        if item["on"]:
            self.switch(item["name"], False)
        else:
            self.turn_on(item)

    def turn_on(self, item):
        """Turn the plugin on, first asking which access to grant where it can work with less than it asks for. Under a
        cap too, even with one level left: no grant means all it asks for, once the cap is gone, except for a new
        personal install."""
        offered = levels(item)
        if offered is None:
            self.switch(item["name"], True)
            return
        name, why, request = item["name"], item["access"].get("why"), item["access"]["request"]
        if not offered:
            self.left_off(name)
            return
        capped = "" if offered[0] == request else f"It asks for {request}; at most {offered[0]} is allowed here. "

        def chosen(level):
            if level is None:  # Esc: it stays off, and no grant is recorded
                self.left_off(name)
                return
            self.switch(name, True, level)

        rows = [(level, f"{level.capitalize()}: {plugin_access.MEANING[level]}"
                 + (" (what it asks for)" if level == request else "")) for level in offered]
        self.app.push_screen(ChoiceScreen(f"Turn on {name} here", rows, description=clean(
            (f"{sentence(why)} " if why else "") + capped + f"Choose the access {name} gets in this universe; it uses "
            "only what fits. Esc leaves it off.")), chosen)

    @work(group="plugins-toggle", exit_on_error=False)
    async def left_off(self, name):
        """Say why the plugin stays off: its access question was closed without an answer, or a cap leaves no level."""
        try:
            said = await asyncio.to_thread(self.service.not_granted, self.root, name)
        except Exception as error:  # it went away meanwhile, or can't be read
            said = str(error)
        self.busy = False
        self.error(said)

    @work(group="plugins-toggle", exit_on_error=False)
    async def switch(self, name, on, grant=None):
        try:
            if grant is None:
                await asyncio.to_thread(self.service.set_enabled, self.root, name, on)
            else:
                await asyncio.to_thread(self.service.set_enabled, self.root, name, on, grant=grant)
        except Exception as error:
            self.busy = False
            self.error(str(error))
            return
        self.busy = False
        self.changed = True
        self.error("")
        self.load()

    def action_allow_answering(self):
        """Ask before a plugin whose act access doesn't cover answering agents' prompts yet may answer them; Cancel
        comes first and changes nothing."""
        item = self.selected()
        if item is None or self.busy or self.held_back(item) or not answering_unconfirmed(item):
            return
        self.busy = True
        name = item["name"]

        def chosen(choice):
            if choice != "allow":
                self.busy = False
                return
            self.allow_answering(name)

        self.app.push_screen(ChoiceScreen(f"Let {name} answer agents' waiting prompts?", [
            ("cancel", "Cancel"), ("allow", "Allow")], description=clean(
            f"{name} has act access here. act now also covers answering agents' permission prompts and questions, "
            "with your authority, once you allow it.")), chosen)

    @work(group="plugins-toggle", exit_on_error=False)
    async def allow_answering(self, name):
        """Record the person's act, then say what the listing shows: from an agent's terminal core records nothing."""
        try:
            await asyncio.to_thread(self.service.set_grant, self.root, name, "act")
            listed = await asyncio.to_thread(self.service.listing, self.root)
        except Exception as error:
            self.busy = False
            self.error(str(error))
            return
        found = next((item for item in listed if item["name"] == name), None)
        self.busy = False
        self.changed = True
        self.error(f"{name} may answer agents' waiting prompts here now." if found and not answering_unconfirmed(found)
                   else f"{name}'s act still doesn't cover answering agents' prompts here: only a person can allow it, "
                        f"from their own terminal (mv2 plugins grant {name} act).")
        self.load()

    def installed(self, name):
        self.busy = False
        self.error(f"Installed {name}'s Python packages.")
        self.load()

    def action_install(self):
        """Ask for a source, then show what it is, as mv2 plugins install does, before anything is placed."""
        if self.busy:
            return
        self.busy = True

        def entered(values):
            if not values:
                self.busy = False
                return
            self.fetch("install", values["source"])

        self.app.push_screen(Form("Install a plugin", [("source", "Git URL or folder", "", False, True)],
                                  description="A git URL, optionally with @REF (a tag, branch or commit) and #PATH "
                                              "(a folder inside it), or a plugin's folder on this machine. Nothing "
                                              "is installed until you've seen what it is and said yes. It goes in "
                                              "your personal plugins."), entered)

    def installed_record(self, item, action):
        """The row's install record, or None after saying why it can't be updated or removed here."""
        if item is None or self.busy or self.held_back(item):
            return None
        if not item.get("install"):
            self.error(f"{item['name']} wasn't installed with mv2 plugins install, so it can't be {action} here.")
            return None
        return item["install"]

    def action_update(self):
        item = self.selected()
        record = self.installed_record(item, "updated")
        if record is not None:
            self.busy = True
            self.fetch("update", item["name"], record.get("placement"))

    @work(group="plugins-installer", exit_on_error=False)
    async def fetch(self, action, name, placement=None):
        """Fetch off the event loop (git can take minutes), then show what would be placed: install always asks;
        update asks only when what the plugin can do changes, as the CLI does, and otherwise goes ahead and shows
        what changed. Esc waits while fetching, since a fetch the screen no longer waits for leaves its files."""
        self.waiting = (f"Fetching {name}: wait for it to finish (it gives up after "
                        f"{plugin_installer.FETCH_SECONDS // 60} minutes).")
        self.error(f"Fetching {name}…")
        try:
            if action == "install":
                shown = await asyncio.to_thread(self.service.install_preview, self.root, name)
            else:
                shown = await asyncio.to_thread(self.service.update_preview, self.root, name, placement)
            text = await asyncio.to_thread(self.service.preview_text, action, shown)
        except Exception as error:
            self.waiting, self.busy = None, False
            self.error(str(error))  # core's reason, which says nothing was installed or changed
            return
        self.waiting = None
        self.error()  # the fetch is done; what it found is the question
        text = "\n".join(clean(line) for line in str(text).split("\n"))  # the plugin's own words, as plain text
        if action == "update" and shown["update"]["same"]:
            self.discard(shown["key"], f"{name} is up to date.")
            return
        if action == "update" and not shown.get("ask"):  # only its code changes: no question, but say what changed
            self.place(action, shown, text)
            return

        def chosen(choice):
            if choice == "yes":
                self.place(action, shown, None)
            else:
                self.discard(shown["key"], "Nothing installed." if action == "install" else "Nothing changed.")

        verb = "Install" if action == "install" else "Update"
        self.app.push_screen(ChoiceScreen(f"{verb} {shown['name']}?", [
            ("yes", f"{verb} it"), ("no", "Cancel")], description=text), chosen)

    @work(group="plugins-installer", exit_on_error=False)
    async def discard(self, key, message):
        try:
            await asyncio.to_thread(self.service.install_cancel, self.root, key)
        except Exception as error:
            message += f" ({error})"
        self.busy = False
        self.error(message)

    @work(group="plugins-installer", exit_on_error=False)
    async def place(self, action, shown, text):
        """Install or update exactly what was shown; `text` is shown afterwards when nobody was asked."""
        name = shown["name"]
        self.waiting = f"{'Installing' if action == 'install' else 'Updating'} {name}: wait for it to finish."
        self.error(self.waiting.split(":")[0] + "…")
        try:
            result = await asyncio.to_thread(self.service.install_confirm, self.root, shown["key"])
        except Exception as error:
            self.waiting, self.busy = None, False
            self.error(str(error))
            self.load()
            return
        # Keys stay held until the list is read again, so the next one acts on what is there now: Space on the new
        # row, not the one selected before; d with the updated install's record, not the one it replaced.
        self.waiting, self.changed = None, True
        title = f"{clean(name)} {clean(result.get('version') or '')}".rstrip()
        if action == "install":
            where = "your personal plugins" if result.get("placement") == "personal" else "this universe's plugins"
            self.wanted = (name, result.get("placement"))
            self.error(f"Installed {title} in {where}.")
            failed = await self.reread(None)
            if self.wanted is None:  # drawn and selected
                self.error(f"Installed {title} in {where}. It's selected: Space turns it on or off here.")
            else:  # not listed yet (or the read failed): keys wait on the row still selected until the person moves
                self.held = (self.selected() or {}).get("name")
                self.hold_error(f"Installed {title} in {where}, but it isn't listed here yet"
                                + (f" ({clean(failed)})" if failed else "") + ". It's selected once it is.", "held")
        else:
            self.error(f"Updated {title}.")
            failed = await self.reread(name)
            if failed:  # its row still has the replaced install's record, which core would refuse
                self.stale.add(name)
                self.hold_error(f"Updated {title}, but the list couldn't be read again ({clean(failed)}): keys wait "
                                f"on {clean(name)} until it is.", "stale")
        self.busy = False
        self.load()  # its problems and the host, as for any read
        if text is not None:
            self.app.push_screen(Details(f"Updated {name}", text))

    async def reread(self, keep):
        """Read the list now and draw it, keeping `keep` (or the row selected, or self.wanted once it is there)
        selected, superseding any read under way (none starts while busy). Why it couldn't, or None."""
        self.reads += 1
        mine = self.reads
        try:
            items = await asyncio.to_thread(self.service.listing, self.root)
            await asyncio.to_thread(self.read_packages, items)
        except Exception as error:
            return str(error)
        if mine == self.reads:
            self.items = items
            self.fill(keep)
        return None

    def action_remove(self):
        item = self.selected()
        record = self.installed_record(item, "removed")
        if record is None:
            return
        self.busy = True
        name, placement = item["name"], record.get("placement")

        def chosen(choice):
            if choice == "remove":
                self.uninstall(name, placement, record)
            else:
                self.busy = False

        where = "your personal plugins" if placement == "personal" else "this universe's plugins"
        about = (f"Removes {clean(name)} from {where}: what mv2 plugins install placed, its folder, its record and "
                 "its pin. "
                 "It's turned off nowhere, and its settings, grants, secrets and Python packages stay; the next "
                 "screen lists them with how to clear each.")
        self.app.push_screen(ChoiceScreen(f"Remove {name}?", [("remove", "Remove it"), ("cancel", "Cancel")],
                                          description=about), chosen)

    @work(group="plugins-installer", exit_on_error=False)
    async def uninstall(self, name, placement, expected):
        self.waiting = f"Removing {name}: wait for it to finish."
        self.error(f"Removing {name}…")
        try:
            # exactly the install the person saw: another placement, or a record changed since, is refused
            result = await asyncio.to_thread(self.service.remove_installed, self.root, name, placement, expected)
        except Exception as error:
            self.waiting, self.busy = None, False
            self.error(str(error))
            return
        self.waiting, self.busy, self.changed = None, False, True
        self.error(f"Removed {clean(name)}.")
        self.load()
        lines = [f"Removed {clean(str(result.get('removed') or name))}."]
        left = result.get("left") or ()
        if left:
            lines += ["", "Left in place:"] + [f"  {clean(entry.get('what') or '')}: {clean(entry.get('clear') or '')}"
                                               for entry in left]
        self.app.push_screen(Details(f"Removed {name}", "\n".join(lines)))

    def action_host(self):
        """h: start the plugin host when it is off, stop it when it runs (it outlives the dashboard otherwise)."""
        if self.busy:
            return
        if self.host is None:
            self.error("The plugin host's state could not be read.")
        elif self.host["running"]:
            self.run_host(False)
        elif self.host["needed"]:
            self.run_host(True)
        else:
            self.error("No plugin here needs the plugin host.")

    def run_host(self, start):
        self.busy = True
        self.error("Starting the plugin host…" if start else "Stopping the plugin host…")
        self.change_host(start)

    @work(group="plugins-host", exit_on_error=False)
    async def change_host(self, start):
        try:
            await asyncio.to_thread(self.service.start_host if start else self.service.stop_host, self.root)
        except Exception as error:
            self.busy = False
            self.error(f"The plugin host could not {'start' if start else 'stop'}: {error}")
            self.load()
            return
        self.busy = False
        self.changed = True
        self.app.host_user_stopped = not start  # a host stopped here stays stopped until h starts it again
        self.error("")
        self.load()

    def action_settings(self):
        item = self.selected()
        if item is None or self.busy or self.opening or self.held_back(item):  # opening: a held Enter must not
            return  # stack identical screens
        if item["on"] and self.missing_packages(item):  # on but unable to load without them: install first
            self.busy = True
            self.ask_packages(item, lambda: self.installed(item["name"]))
            return
        self.opening = True
        self.configure(item)

    @work(group="plugins-screen", exit_on_error=False)
    async def configure(self, item):
        """Enter: the plugin's settings, its secrets, or a choice of the two when it has both. Its secrets are read
        only now, off the event loop: reading them asks the keychain."""
        try:
            secrets = await asyncio.to_thread(self.service.secrets_view, self.root, item["name"])
        except Exception:
            secrets = []  # the settings still open; a plugin whose manifest can't be read says so there
        self.opening = False
        if not secrets:
            self.open_settings(item)
            return
        if not item.get("settings"):
            self.open_secrets(item, secrets)
            return
        missing = sum(1 for secret in secrets if secret.get("required") and not secret.get("set"))

        def chosen(choice):
            if choice == "secrets":
                self.open_secrets(item, secrets)
            elif choice == "settings":
                self.open_settings(item)

        self.app.push_screen(ChoiceScreen(f"Configure {item['name']}", [
            ("settings", "Settings"),
            ("secrets", f"Secrets ({len(secrets)}" + (f", {missing} required not set)" if missing else ")"))]),
            chosen)

    def open_secrets(self, item, secrets):
        self.app.push_screen(SecretsScreen(self.root, self.service, item["name"], secrets, self.scope_name),
                             self.edited)

    def open_settings(self, item):
        settings = item.get("settings")
        if not settings:
            self.error(f"{item['name']} has no settings.")
            return
        self.error("")
        if settings.get("screen"):
            self.opening = True
            self.open_own_screen(item)
        elif settings.get("fields") is None and settings.get("own_view"):
            self.opening = True
            self.open_own_view(item)  # not loaded here (off, or not yet): learned now, never by the listing
        elif settings.get("fields") is None and settings.get("schema") is None:
            self.error(f"{item['name']}'s settings cannot be edited here: {settings.get('problem') or 'no schema'}")
        else:
            self.app.push_screen(PluginSettingsScreen(self.root, self.service, item, self.scope_name), self.edited)

    @work(group="plugins-screen", exit_on_error=False)
    async def open_own_view(self, item):
        """A plugin's own settings screen or fields, loading it only now (it may be off here), or why not."""
        name = item["name"]
        try:
            view = await asyncio.to_thread(self.service.settings_view, self.root, name)
            if view.get("screen"):
                screen = await asyncio.to_thread(self.service.settings_screen, self.root, name, view["screen"])
                self.app.push_screen(screen(root=self.root, backend=self.app.backend), self.edited)
            elif view.get("loading"):  # its own screen is a moment away: not the form its schema generates instead
                self.error(f"{name} is still loading; press Enter again in a moment.")
            elif view.get("fields") is not None or item["settings"].get("schema") is not None:
                # Its own fields, else the screen built from its schema, as for a plugin that failed to load.
                shown = {**item, "settings": {**item["settings"], "fields": view.get("fields")}}
                self.app.push_screen(PluginSettingsScreen(self.root, self.service, shown, self.scope_name), self.edited)
            else:
                self.error(f"{name}'s settings cannot be edited here: {view.get('problem') or 'no schema'}")
        except Exception as error:
            self.error(f"{name}'s settings screen failed: {error}")
        finally:
            self.opening = False

    @work(group="plugins-screen", exit_on_error=False)
    async def open_own_screen(self, item):
        try:
            screen = await asyncio.to_thread(self.service.settings_screen, self.root, item["name"], item["settings"]["screen"])
            self.app.push_screen(screen(root=self.root, backend=self.app.backend), self.edited)
        except Exception as error:
            self.error(f"{item['name']}'s settings screen failed: {error}")
        finally:
            self.opening = False

    def edited(self, saved):
        if saved:
            self.changed = True
        if isinstance(saved, str) and saved:
            self.note = saved  # shown on the dashboard's status line when this screen closes
        self.load()


def declared_fields(items, values):
    """[Field] for the fields a plugin declared with mv.dashboard.settings(fields): text, int, float, bool or choice."""
    fields = []
    for item in items:
        where = tuple(str(item["path"]).split("."))
        kind, options = item.get("kind", "text"), item.get("options") or ()
        if kind == "bool":
            kind, options = "choice", BOOL_OPTIONS
        elif kind == "choice":
            options = tuple((value, shown(value)) for value in options)
        made = field(".".join(where), where, clean(item.get("label") or ".".join(where)), kind, values,
                     item.get("placeholder", ""), options)
        made.help = clean(item.get("help") or "")
        fields.append(made)
    return fields


def schema_fields(schema, values, path=()):
    """([Field], [names]) for a settings schema: one field per scalar property, objects flattened.

    Properties that need a richer editor (arrays, objects without properties)
    are returned by name, to be edited in the settings file.
    """
    fields, skipped = [], []
    for name, spec in (schema.get("properties") or {}).items():
        where = (*path, name)
        label = clean(spec.get("title") or ".".join(where))
        key = ".".join(where)
        kinds = spec.get("type")
        kinds = kinds if isinstance(kinds, list) else [kinds] if kinds else []
        plain = [kind for kind in kinds if kind != "null"]
        default = spec.get("default", "")
        if spec.get("properties") and plain == ["object"]:
            inner, left = schema_fields(spec, values, where)
            fields += inner
            skipped += left
        elif isinstance(spec.get("enum"), list) and all(isinstance(item, (str, int, float, bool)) or item is None
                                                         for item in spec["enum"]):
            fields.append(field(key, where, label, "choice", values, default,
                                tuple((NULL if item is None else item, shown(item)) for item in spec["enum"])))
        elif plain == ["boolean"]:
            fields.append(field(key, where, label, "choice", values, default, BOOL_OPTIONS))
        elif plain == ["integer"]:
            fields.append(field(key, where, label, "int", values, default))
        elif plain == ["number"]:
            fields.append(field(key, where, label, "float", values, default))
        elif plain == ["string"]:
            fields.append(field(key, where, label, "nullable" if "null" in kinds else "text", values, default))
        else:
            skipped.append(key)
    return fields, skipped


class PluginSettingsScreen(FieldScreen):
    """A plugin's settings in one scope, generated from the schema its manifest ships.

    A blank field means the plugin's default; saving changes only the edited
    keys and writes nothing unless the whole result passes the schema and the
    plugin's own check.
    """

    def __init__(self, root, service, item, scope_name=""):
        super().__init__(root, service)
        self.item = item
        self.service = service
        self.skipped = []
        self.scope_name = scope_name or universe_name(root)

    def compose(self):
        with Vertical(id="plugins-dialog"):
            yield Label(f"Settings · {clean(self.item['name'])} · {clean(self.scope_name)}", classes="detail-title", markup=False)
            yield Static("", id="plugin-settings-problem", markup=False)
            yield Static("", id="plugin-settings-notes", markup=False)
            yield VerticalScroll(id="plugin-settings-body")
            yield Static("", classes="cerror", markup=False)
        yield Footer()

    def on_mount(self):
        settings = self.item["settings"]
        problem = settings.get("problem")
        banner = self.query_one("#plugin-settings-problem", Static)
        banner.display = bool(problem)
        banner.update(f"This settings file cannot be used: {clean(problem)}" if problem else "")
        notes = self.query_one("#plugin-settings-notes", Static)  # advice from its check; the file is still usable
        notes.display = bool(settings.get("notes"))
        notes.update("\n".join("Note: " + clean(note) for note in settings.get("notes") or ()))
        if settings.get("fields") is not None:
            fields, self.skipped = declared_fields(settings["fields"], settings.get("values") or {}), []
        else:
            fields, self.skipped = schema_fields(settings["schema"], settings.get("values") or {})
        body = self.query_one("#plugin-settings-body", VerticalScroll)
        rows = self.field_rows(fields)
        for row, made in zip(rows, fields):
            body.mount(row)
            if made.help:
                body.mount(Static(made.help, classes="fhelp", markup=False))
        if self.skipped:
            body.mount(Static("Edit these in " + clean(settings.get("path") or "the settings file") + ": "
                              + ", ".join(clean(name) for name in self.skipped), classes="cwarn", markup=False))
        if not fields:
            body.mount(Static("This plugin has no settings that can be edited here.", classes="cwarn", markup=False))

    def edits(self):
        """{path: value or DELETE} for the fields that differ from what they started as."""
        changes = {}
        values = self.values()
        for item in self.fields:
            if values[item.key] == item.initial:
                continue
            value = convert(item, values[item.key])
            changes[item.path] = DELETE if value is MISSING else value
        return changes

    def action_save(self):
        if self.saving:
            return
        try:
            changes = self.edits()
        except ValueError as error:
            self.error(str(error))
            return
        if not changes:
            self.dismiss(None)
            return
        self.saving = True
        self.error("Saving…")
        self.persist(changes)

    @work(group="plugins-save", exit_on_error=False)
    async def persist(self, changes):
        try:
            await asyncio.to_thread(self.service.edit_settings, self.root, self.item["name"], changes)
        except Exception as error:
            self.saving = False
            self.error(str(error))
            return
        self.saving = False
        self.dismiss(True)
