"""Agent table columns: a title, a width and how each cell renders.

A view's `columns` list names keys of COLUMNS. A column renders agent rows and
group (subverse) rows separately; add one by registering a Column, or a
subclass that overrides `agent` or `group_value`, under a new key.

Plugins add columns too (`mv.dashboard.column`). COLUMNS stays core only;
`lookup` also finds the plugin columns the current view named, and a plugin
column standing in for a core one (`replaces=`) where the view lists that core
key. The backend resolves them into PLUGIN_COLUMNS and computes their cells
(`plugin_cells`) off the event loop, so rendering only reads what a row already
carries. `core:KEY` in a view is always core's own column.
"""
import copy
from dataclasses import dataclass, field
import threading

from rich.cells import cell_len, set_cell_size
from rich.text import Text

from ..display import clean, live_label, model_label, model_parts, phase_label, summary_parts
from ..plugins.loader import ATTENTION_COLUMNS
from ..universe import focus
from . import theme

# Below this table width, columns that are not `compact` are hidden.
COMPACT_WIDTH = 110
# A view key that is not a column of its own: listed in a view's `columns`, it adds the agent's unread inbox count
# to the name cell (the backend reads it only then).
UNREAD = "unread"
# Another such key: listed in a view, a blocked agent's summary says what it waits on, `Waiting for user: …`.
# A view without the Summary column shows neither.
BLOCKED_ON = "blocked_on"
# Another: listed with "model", an agent's Model cell adds its effort, `Opus 5.5 (xhigh)`. Without "model" it shows
# nowhere.
EFFORT = "effort"
# Another: listed with "status", an agent that isn't working says how long it has been inactive, `idle (3m)`: since its
# status last changed. Without "status" it shows nowhere.
INACTIVE = "inactive"
MARKS = frozenset({UNREAD, BLOCKED_ON, EFFORT, INACTIVE})
# The widest a Status cell grows to say how long an agent has been inactive.
STATUS_WIDE = 16
# The widest a Phase cell grows to say what an agent is blocked on; a longer name is shortened inside it.
PHASE_WIDE = 24
# The widest a Model cell grows for a long name and its effort; a longer name is shortened, its effort kept whole.
MODEL_WIDE = 32
# Columns no plugin column stands in for: they say whether an agent needs the person or is held.
ATTENTION = frozenset(ATTENTION_COLUMNS)

# Words that carry their own color wherever an agent cell shows them.
STATE_COLORS = {"alive": theme.GREEN, "ending": theme.PEACH, "stopped": theme.OVERLAY1, "dormant": theme.OVERLAY1,
                "unknown": theme.YELLOW, "blocked": theme.YELLOW, "done": theme.TEAL, "working": theme.BLUE,
                "waiting": theme.PEACH, "disconnected": f"bold {theme.RED}", "starting": theme.BLUE}


@dataclass(frozen=True)
class Column:
    key: str
    title: str
    width: int
    compact: bool = True    # still shown in a narrow table
    flexible: bool = False  # takes the width the other columns leave; the first one registered wins

    def render(self, row):
        return self.group(row) if row["kind"] == "group" else self.agent(row)

    def agent(self, row):
        value = clean(row.get(self.key, "—"))
        return Text(value, style=STATE_COLORS.get(value, theme.SUBTEXT0))

    def group(self, row):
        return Text(self.group_value(row), style=f'{row["accent"]} on {theme.BASE}')

    def group_value(self, row):
        return ""


class NameColumn(Column):
    """Tree guides in each ancestor's accent, a fold arrow on groups, a dot on agents waiting for input, a warning
    on damaged ones, a ring on focused agents, and the unread inbox count where the view turns it on.

    Given the cell's `width`, a name too long for it is shortened, never the marks after it: a damaged agent's
    name is its whole ID, and a clipped cell would hide the only sign that it needs attention. `extra` adds marks
    of the dashboard's own, such as one for the row being moved."""
    def render(self, row, width=None, extra=()):
        group = row["kind"] == "group"
        color = theme.OVERLAY1 if not group and row.get("retired") else row["accent"]  # a retired agent is dimmed
        label = Text(style=f"bold {color} on {theme.BASE}" if group else color)
        for guide, accent in row["guides"]:
            label.append(guide, style=f"not bold {accent}")
        label.append(("▾ " if row["expanded"] else "▸ ") if group else "  ")
        marks = []
        if not group and (row.get("status") == "waiting" or row.get("on_user")):  # one mark: it needs the person
            marks.append((" ●", f"bold {theme.PEACH}"))
        if not group and row.get("damaged"):
            marks.append((" ⚠", f"bold {theme.RED}"))
        if not group and row.get("focus"):
            marks.append((" ◉", f"bold {theme.MAUVE}"))
        unread = row.get(UNREAD)
        if not group and isinstance(unread, int) and not isinstance(unread, bool) and unread > 0:
            marks.append((f" ✉{unread}", theme.PEACH))
        marks.extend(extra)
        name = clean(row["name"])
        if width is not None:
            fixed = sum(cell_len(text) for text, _ in marks)
            room = width - label.cell_len - fixed
            if cell_len(name) > room and room < 2:
                # A deep tree's guides leave the name no room: they give way first, from the left, until it has at
                # least one cell and its ellipsis (or all of a name that short).
                label = label[min(len(label.plain), min(cell_len(name), 2) - room):]
                room = width - label.cell_len - fixed
            if cell_len(name) > room:
                name = set_cell_size(name, room - 1).rstrip() + "…" if room >= 2 else "…"[:max(0, room)]
        label.append(name)
        for text, style in marks:
            label.append(text, style=style)
        return label


class LiveColumn(Column):
    def agent(self, row):
        value = clean(live_label(row)) if "live" in row else "—"  # an agent still being prepared reads `starting`
        return Text(value, style=STATE_COLORS.get(value, theme.SUBTEXT0))

    def group_value(self, row):
        return f'{row["alive"]}/{row["total"]}'


class StatusColumn(Column):
    """The harness's status, with how long the agent has been inactive where the view lists `inactive`: `idle (3m)`.

    Given the cell's `width`, a cell too narrow for the time says only the status."""
    def render(self, row, width=None):
        if row["kind"] != "agent" or not row.get("status_label"):
            return super().render(row)
        status = clean(row.get("status") or "—")
        value = clean(row["status_label"])
        if width is not None and cell_len(value) > width:
            value = status
        style = f"bold reverse {theme.PEACH}" if status == "waiting" else STATE_COLORS.get(status, theme.SUBTEXT0)
        return Text(value, style=style)

    def agent(self, row):
        text = super().agent(row)
        if text.plain == "waiting":
            text.style = f"bold reverse {theme.PEACH}"
        return text


class FocusColumn(Column):
    """How long a focus lasts: `18m`, `turn` or `on`; a group counts its focused agents."""
    def agent(self, row):
        held = row.get("focus")
        return Text(focus.short(held), style=f"bold {theme.MAUVE}") if held else Text("—", style=theme.OVERLAY1)

    def group_value(self, row):
        return f'{row["focused"]} ◉' if row.get("focused") else ""


class ModelColumn(Column):
    """The agent's model by its display name, with its effort where the view also lists `effort`; `-` unknown.

    Given the cell's `width`, a name too long for it is shortened, never the effort after it: the effort is what the
    person chose, and a clipped cell would show a different one, or none."""
    @staticmethod
    def label(row):
        return row.get("model_label") or model_label(row, effort=False)

    def agent(self, row):
        """The whole label: what a plugin column standing in for Model shows where it has no value of its own."""
        return self.styled(self.label(row))

    @staticmethod
    def styled(value):
        return Text(value, style=theme.OVERLAY1 if value == "-" else theme.SUBTEXT0)

    def render(self, row, width=None):
        if row["kind"] == "group" or width is None:
            return super().render(row)
        value = self.label(row)
        if cell_len(value) > width:
            effort = model_parts(row)[1] or ""
            suffix = f" ({effort})" if effort and value.endswith(f" ({effort})") else ""
            room = width - cell_len(suffix)
            if suffix and room >= 2:
                value = set_cell_size(value[:-len(suffix)], room - 1).rstrip() + "…" + suffix
            else:
                value = set_cell_size(value, max(0, width - 1)).rstrip() + "…"
        return self.styled(value)


class PhaseColumn(Column):
    """The reported phase and how long ago it was reported: `working (10m)`, `blocked (50m)`.

    Given the cell's `width`, a cell too narrow for the time since the last report says only the phase."""
    def render(self, row, width=None):
        if row["kind"] == "group":
            return self.group(row)
        value = clean(phase_label(row) or "—")
        if width is not None and cell_len(value) > width:
            value = clean(row.get("phase") or "—")
        if row.get("on_user"):  # blocked on the person: as prominent as waiting, in blocked's own colour
            return Text(value, style=f"bold reverse {theme.YELLOW}")
        return Text(value, style=STATE_COLORS.get(value.partition(" ")[0], theme.SUBTEXT0))


class ContextColumn(Column):
    LEVELS = {"warn": theme.YELLOW, "high": f"bold {theme.RED}"}

    def agent(self, row):
        text = super().agent(row)
        if row.get("context_level"):
            text.style = self.LEVELS[row["context_level"]]
        return text


def summary_text(row, empty="—"):
    """The summary as drawn: what a blocked agent waits on in its own colour, so it stands out from the rest."""
    lead, summary = (clean(part) if part else part for part in summary_parts(row))
    text = Text(style=theme.SUBTEXT0)
    if lead:
        text.append(lead, style=f"bold {theme.YELLOW}")
        if summary:
            text.append(": ")
    text.append(summary or ("" if lead else empty))
    return text


class SummaryColumn(Column):
    """What the agent last reported working on, led by what a blocked one waits on where the view lists
    `blocked_on`: `Waiting for user: decide the model list`."""
    def agent(self, row):
        return summary_text(row)

    def group_value(self, row):
        return ((f'{row["waiting"]} waiting · ' if row["waiting"] else "")
                + (f'{row["blocked"]} blocked' + (f' ({row["on_user"]} on user)' if row.get("on_user") else "") + " · "
                   if row["blocked"] else "") + clean(row["description"]))


class TaskColumn(Column):
    def group_value(self, row):
        return clean(row["description"])


COLUMNS = {column.key: column for column in (
    NameColumn("name", "Universe / agent", 26),
    Column("harness", "Harness", 7, compact=False),
    ModelColumn("model", "Model", 18, compact=False),
    LiveColumn("live", "Live", 7),
    ContextColumn("context", "Context", 10, compact=False),
    Column("cost", "Cost", 7, compact=False),
    StatusColumn("status", "Status", 9, compact=False),
    FocusColumn("focus", "Focus", 6, compact=False),
    PhaseColumn("phase", "Phase", 8),
    SummaryColumn("summary", "Working on", 48, flexible=True),
    Column("id", "ID", 12, compact=False),
    Column("universe", "Universe", 24),
    TaskColumn("task", "Task", 48, flexible=True),
    Column("updated_at", "Updated", 26, compact=False),
)}


@dataclass(frozen=True)
class PluginColumn(Column):
    """A plugin's column. Rows carry its cells in `plugin_cells`, computed by `fill_cells` off the event loop.

    A row with no value (the plugin gave None, or is off in that row's universe) shows `—`, or the cell of the
    core column `fallback` names. A row that made it raise shows `—` either way (a failure counts as the plugin's
    error), and one still being computed shows `…`.
    """
    plugin: str = ""
    loaded: object = field(default=None, compare=False, repr=False)
    spec: object = field(default=None, compare=False, repr=False)
    fallback: str = ""

    def agent(self, row):
        value = (row.get("plugin_cells") or {}).get(self.key)
        if value is None and self.fallback in COLUMNS:
            return COLUMNS[self.fallback].agent(row)
        return Text("—" if value is None else value, style=theme.SUBTEXT0)

    def render(self, row, width=None):
        """Given the cell's `width`, a row with no value of its own falls back to core's Model shortened to that
        width, so its effort shows whole; the plugin's own values, and its width, are left as they are."""
        if (row["kind"] != "group" and width is not None and self.fallback == "model"
                and (row.get("plugin_cells") or {}).get(self.key) is None):
            return COLUMNS["model"].render(row, width)
        return super().render(row)

    def group_value(self, row):
        value = (row.get("plugin_cells") or {}).get(self.key)
        if value is None and self.fallback in COLUMNS:
            return COLUMNS[self.fallback].group_value(row)
        return value or ""


@dataclass(frozen=True)
class MissingColumn(Column):
    """A plugin column the view names that no plugin on here provides (or two do): `—` throughout."""

    def agent(self, row):
        return Text("—", style=theme.SUBTEXT0)


# Plugin columns the current view names, by the key it names them with, and those standing in for a core
# column, by that core key; replaced whole by the backend.
PLUGIN_COLUMNS = {}
FAILED = "—"  # a row whose value raised: kept apart from no value, which a fallback column fills in


_runs = {}  # (id(loaded), key, group) -> {"run": a Run still going or None, "last": {row key: text}, "slow": bool}


class Run:
    """One pass of a plugin column over its rows, filled row by row so a pass that outlives its budget still counts."""

    def __init__(self):
        self.partial = {}  # row key -> text or None (the plugin had no value), as each row is answered
        self.finished = threading.Event()


def plugin_row(row):
    """A dashboard row of its own for plugin code: nested records copied too, so a plugin that changes what it was
    given can never change core's row (its usage, its damage record, the Name cell's markers); other plugins' cells
    left out."""
    return copy.deepcopy({key: value for key, value in row.items() if key != "plugin_cells"})


def row_key(row, group):
    return str(row.get("path") if group else row.get("id") or row.get("name"))


def fill_cells(rows, group=False):
    """Give each row its `plugin_cells`: {column key: text} for the plugin columns the view names.

    One call per column for all `rows`, inside one time budget (`loader.guarded`), so a slow column costs
    one budget per refresh however many rows there are. Only rows whose universe has the plugin on are
    given to it. The rows it answered before the budget ran out are shown; the pass goes on in its thread,
    later refreshes read what it has by then (and start no second pass meanwhile), and a column that has
    been slow waits only a moment for the next pass. A row not answered yet shows `…`; one the plugin has
    no value for shows `—`; a row that makes it raise costs one recorded error.
    """
    from ..plugins import loader
    used = set()
    for key, column in PLUGIN_COLUMNS.items():
        if not isinstance(column, PluginColumn):
            continue
        function = column.spec.group if group else column.spec.value
        wanted = [row for row in rows if column.plugin in row.get("plugins", ())]
        if function is None or not wanted:
            continue
        used.add((id(column.loaded), key, group))
        what = f"column {column.spec.key}" + (" (subverses)" if group else "")
        where = wanted[0].get("path") if group else wanted[0].get("universe")
        entry = _runs.setdefault((id(column.loaded), key, group), {"run": None, "last": {}, "slow": False})
        run, waiting = entry["run"], False
        if run is not None and run.finished.is_set():  # a pass that ran long has landed: it is the latest full answer
            entry["last"], entry["run"], run = dict(run.partial), None, None
        if run is None:
            run = Run()
            # Copied here, before the pass starts: it may outlive this refresh, while core's rows go on being used.
            given = [(row_key(row, group), plugin_row(row)) for row in wanted]

            def answer(rows=given, function=function, what=what, where=where, run=run):
                failure = None
                try:
                    for key_of_row, row in rows:
                        try:
                            value = function(row)
                        except Exception as error:  # one row's trouble is not the others'
                            failure, value = failure or error, FAILED
                        run.partial[key_of_row] = None if value is None else clean(str(value))
                    if failure is not None:
                        loader.record(column.loaded, what, failure, where)
                finally:
                    run.finished.set()

            budget = 0.2 if entry["slow"] else loader.SYNCHRONOUS_BUDGET
            outcome = loader.guarded(column.loaded, what, answer, root=where, timeout=budget)
            if outcome.state == "busy":  # nothing started: an earlier pass (one from before the plugin went off,
                waiting = True             # say) still holds the plugin's call; its rows are on their way, not missing
            elif run.finished.is_set():
                entry["slow"] = False
                entry["last"], entry["run"] = dict(run.partial), None
            else:
                entry["slow"], entry["run"] = True, run
        current = entry["run"].partial if entry["run"] is not None else {}
        for row in wanted:
            rk = row_key(row, group)
            value = current[rk] if rk in current else entry["last"].get(rk, "…" if entry["run"] is not None or waiting else None)
            if value is not None:
                row.setdefault("plugin_cells", {})[key] = value
    # A column this pass did not use (its plugin went off, or the view stopped naming it) forgets its answers,
    # so turning it back on starts empty instead of showing what it said before.
    for stale in [name for name in _runs if name[2] == group and name not in used]:
        del _runs[stale]


def forget_cells():
    """Forget every plugin column's remembered answers (a pass still running in its thread is simply let go)."""
    _runs.clear()


def reset_plugin_caches():
    """Forget resolved plugin columns and panels, after a plugin or its settings change."""
    global PLUGIN_COLUMNS
    PLUGIN_COLUMNS = {}
    forget_cells()
    from . import panels
    panels._plugin_panels.clear()


def core_key(key):
    """The core column a view's `core:KEY` names, or None."""
    name = key[5:] if key.startswith("core:") else None
    return name if name in COLUMNS else None


def lookup(key):
    """The column a view's key names: `core:KEY` is core's own; otherwise a plugin column the view names or one
    standing in for a core column, then core, then a column no plugin here provides."""
    if core_key(key):
        return COLUMNS[core_key(key)]
    return PLUGIN_COLUMNS.get(key) or COLUMNS.get(key) or MissingColumn(key, key.rpartition(":")[2][:12], 8)


def replaceable(keys):
    """Whether a view listing `keys` has a core column a plugin column could stand in for."""
    return any(key in COLUMNS and key not in ATTENTION for key in keys)


def resolve_plugin_columns(scopes, keys, replace=True):
    """PluginColumn (or MissingColumn) for each non-core key, and each core key a plugin column stands in for,
    from the plugins on in `scopes`.

    `plugin:key` comes from that plugin wherever in the tree it is on; a short
    key from the one plugin on in the first scope that registers it. Two
    plugins with one short key make it a MissingColumn. A core key the view
    lists is drawn as the one plugin column on in the tree that replaces it,
    unless `replace` is false or the view names that plugin column itself; two
    plugins replacing it means neither does (the Plugins screen says so). Name,
    Live, Status and Focus are never stood in for.
    """
    from .. import plugins
    wanted = [key for key in keys if key not in COLUMNS and key not in MARKS and not core_key(key)]
    found = {}
    if not wanted and not (replace and replaceable(keys)):
        return found
    offered = [plugins.dashboard_columns(scope) for scope in scopes]
    for key in wanted:
        owner = next((columns[key] for columns in offered if key in columns), None)
        if owner is None and ":" not in key:
            claimed = {loaded.name for columns in offered for name, (loaded, _) in columns.items()
                       if name.endswith(":" + key)}
            if len(claimed) > 1:
                found[key] = MissingColumn(key, key[:12], 8)
                continue
        if owner is None:
            found[key] = MissingColumn(key, key.rpartition(":")[2][:12], 8)
            continue
        loaded, spec = owner
        found[key] = PluginColumn(key, spec.title, spec.width, spec.compact, spec.flexible,
                                  plugin=loaded.name, loaded=loaded, spec=spec, fallback=spec.fallback or "")
    if replace:
        standing = {}  # core key -> {plugin: (Loaded, its Column, its qualified key)}
        for columns in offered:
            for name, (loaded, spec) in columns.items():
                if ":" in name and spec.replaces in COLUMNS and spec.replaces not in ATTENTION:
                    standing.setdefault(spec.replaces, {})[loaded.name] = (loaded, spec, name)
        for target, owners in standing.items():
            if target not in keys or len(owners) != 1:
                continue
            loaded, spec, qualified = next(iter(owners.values()))
            if qualified in keys or (spec.key not in COLUMNS and spec.key in keys):
                continue  # the view places that column itself, so core's stays where it is
            found[target] = PluginColumn(target, spec.title, spec.width, spec.compact, spec.flexible,
                                         plugin=loaded.name, loaded=loaded, spec=spec,
                                         fallback=spec.fallback or target)
    return found
