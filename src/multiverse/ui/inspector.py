"""A transient, read-only inspector; terminal capture never blocks the UI."""
import asyncio
from datetime import datetime
from pathlib import Path

from rich.cells import cell_len
from rich.console import Console
from rich.text import Text
from textual import work
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from ..display import (age, clean, launch_refusal, live_label, paused_queue_line, phase_label, summary_label,
                       weakened_limit_lines)
from .columns import summary_text
from . import theme
from .plugin_service import in_daemon
from .prompt_screen import outcome_shown, prompt_line
from .tree import within

# The most of an answer's outcome the inspector's few lines show; v shows all of it.
LAST_ANSWER_SHOWN = 240


PLUGIN_FACTS_TIMEOUT = 5.0


class Inspector(Vertical):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.row = None
        self.identity = None
        self.generation = 0
        self.capturing = False
        self.requested = None
        self.follow_next = False
        self.reading_plugins = False
        self.plugin_revision = None
        self.reading_inbox = False
        self.inbox_revision = None
        self.reading_prompts = False
        self.prompts_revision = None

    def compose(self):
        yield Static("", id="inspect-name", markup=False)
        yield Static("", id="inspect-meta", markup=False)
        yield Static("", id="inspect-state", markup=False)
        yield Static("", id="inspect-inbox", markup=False)
        yield Static("", id="inspect-prompt", markup=False)
        yield Static("", id="inspect-plugins", markup=False)
        yield Static("CURRENT WORK", id="inspect-label")
        yield Static("", id="inspect-work", markup=False)
        yield Static("", id="inspect-group", markup=False)
        with VerticalScroll(id="pane-scroll"):
            yield Static("", id="preview", markup=False)
        yield Static("", id="inspect-hint", markup=False)

    def show(self, row):
        self.app.add_class("inspecting")
        self.update_row(row)

    def close(self):
        self.generation += 1
        self.row = self.identity = None
        self.app.remove_class("inspecting")

    def update_row(self, row):
        if not row:
            self.close()
            return
        group = row["kind"] == "group"
        current = (row["key"], row.get("live"), row.get("runtime", {}).get("launch_id"))
        changed = current != self.identity
        if changed:
            self.generation += 1
            self.identity = current
            self.follow_next = True
            self.query_one("#preview", Static).update("Reading terminal…")
            self.query_one("#pane-scroll").border_title = "LIVE PANE"
        self.row = dict(row)
        accent = row["accent"]
        self.query_one("#inspect-name", Static).update(Text(clean(row["name"]), style=f"bold {accent}"))
        self.query_one("#inspect-meta", Static).update(self.app.scope_trail(row))
        dormant = not group and row.get("live") == "dormant"  # no terminal to show; v says why
        self.query_one("#inspect-hint", Static).update(
            ("r resume · " if dormant else "") + "v full details · p / Esc close")
        self.query_one("#inspect-label", Static).update("PURPOSE" if group else "CURRENT WORK")
        self.query_one("#inspect-work", Static).update(
            Text(clean(row.get("description", "No description yet."))) if group
            else summary_text(row, empty="") if summary_label(row)
            else Text(clean(row.get("task") or "No work reported yet.")))
        self.query_one("#inspect-group").display = group
        self.query_one("#pane-scroll").display = not group and not dormant
        if group:
            state = f'{row["alive"]}/{row["total"]} live · {row["waiting"]} waiting · {row["blocked"]} blocked'
            members = [a for a in self.app.snapshot["agents"] if within(a, Path(row["path"]))]
            self.query_one("#inspect-group", Static).update(active_work(members, accent))
        else:
            state = None
            live = row.get("live", "unknown")
            if live != "alive":
                self.query_one("#pane-scroll").border_title = "TERMINAL · " + live.upper()
                message = ('Native work is ending.' if live == 'ending' else
                           'Native process stopped; tmux wrapper remains. Resume with r.' if live == 'stopped' else
                           'Terminal state is unknown.')
                if row.get('launch_error'):
                    self.query_one('#pane-scroll').border_title = 'SAVED LAUNCH OUTPUT'
                self.query_one("#preview", Static).update(Text('\n'.join(
                    clean(line) for line in (row.get('reason') or message).splitlines())))
        self.show_state(state)
        if changed:
            self.plugin_revision = self.inbox_revision = self.prompts_revision = None
            self.show_plugin_lines([])
            self.show_unread(0)
            self.show_prompts(None)
        self.plugin_facts_if_needed()
        self.inbox_if_needed()
        self.prompts_if_needed()
        self.capture_if_needed()

    def show_state(self, text=None):
        """The state block: a folder's counts as given, or the agent's facts, fitted to the rows they have. (A resize
        fills the table again, and with it this block: see AgentTable.on_resize.)"""
        widget, tall = self.query_one("#inspect-state", Static), False
        if text is None:
            width = widget.content_size.width or self.content_size.width or self.app.size.width - 2
            rows = (5, 7) if self.app.has_class("drawer") else (10, 10) if self.app.has_class("short") else (10, 16)
            text, tall = fitted_state(self.row, width, *rows)
        widget.set_class(tall, "tall")
        widget.update(text)

    def show_plugin_lines(self, lines):
        widget = self.query_one("#inspect-plugins", Static)
        widget.display = bool(lines)
        widget.update(Text("\n".join(f"{clean(plugin)}: {clean(text)}" for plugin, text in lines), style=theme.SUBTEXT0))

    def plugin_facts_if_needed(self):
        """Plugin lines for an agent, read off the event loop once per scan; core facts show at once."""
        row = self.row
        revision = (self.generation, self.app.scan_count)
        if row and row["kind"] == "agent" and not self.reading_plugins and revision != self.plugin_revision:
            self.plugin_revision = revision
            self.reading_plugins = True
            self.read_plugin_facts(dict(row), self.generation)

    @work(group="plugin-facts", exit_on_error=False)
    async def read_plugin_facts(self, row, generation):
        try:
            lines = await asyncio.wait_for(
                in_daemon(self.app.plugin_service.facts, Path(row["universe"]), row), PLUGIN_FACTS_TIMEOUT)
        except Exception:  # a hung or failing plugin never reaches the inspector
            lines = [("plugins", "unavailable")]
        finally:
            self.reading_plugins = False
        if self.row and generation == self.generation:
            self.show_plugin_lines(lines)
        elif self.row:
            self.plugin_facts_if_needed()

    def show_unread(self, count):
        widget = self.query_one("#inspect-inbox", Static)
        widget.display = count > 0
        plural = "" if count == 1 else "s"
        widget.update(Text(f"✉ {count} unread inbox message{plural} · i shows them", style=theme.PEACH))

    def inbox_if_needed(self):
        """The agent's unread inbox count, read off the event loop once per scan, whatever its terminal's state."""
        row = self.row
        revision = (self.generation, self.app.scan_count)
        if (row and row["kind"] == "agent" and not self.reading_inbox and revision != self.inbox_revision
                and callable(getattr(self.app.backend, "unread", None))):
            self.inbox_revision = revision
            self.reading_inbox = True
            self.read_inbox(dict(row), self.generation)

    @work(group="inbox", exit_on_error=False)
    async def read_inbox(self, row, generation):
        try:
            count = len(await asyncio.to_thread(self.app.backend.unread, Path(row["universe"]), row["id"]))
        except Exception:  # an unreadable inbox shows no count; mv2 doctor says what is wrong with it
            count = 0
        finally:
            self.reading_inbox = False
        if self.row and generation == self.generation:
            self.show_unread(count)
        elif self.row:
            self.inbox_if_needed()

    def on_resize(self, event):
        """Fit the last answer's outcome to the new width and rows: it was cut for the old ones."""
        if self.row and hasattr(self, "prompts_found"):
            self.call_after_refresh(lambda: self.row and self.show_prompts(self.prompts_found))

    def show_prompts(self, found):
        """The prompt the agent waits on, or the questions it has open while it works (`found`: core's listing, None
        for no line), and the outcome of the last answer sent from here, which shows until another one is sent.

        For an agent that isn't waiting the line shows only what core lists, with its coverage note where some are
        listed; an empty listing or a failed read says nothing there, since most agents have no open questions."""
        self.prompts_found = found  # drawn again, as is, when the inspector's size changes (on_resize)
        widget = self.query_one("#inspect-prompt", Static)
        text = Text()
        waiting = bool(self.row) and self.row.get("status") == "waiting"
        if isinstance(found, dict) and found.get("state") == "ok":
            prompts = found.get("prompts") or []
            if prompts:
                first = prompts[0]
                many = f"{len(prompts)} prompts, first " if waiting else f"{len(prompts)}, first "
                text.append(("⏸ Waiting on: " if waiting else "Open questions: ")
                            + (many if len(prompts) > 1 else "") + prompt_line(first), style=theme.PEACH)
                answerable = any(item.get("answerable", True) for item in prompts)
                text.append(" · a answers it" if answerable else
                            " · " + clean(first.get("reason") or "answer it in the terminal"), style=theme.SUBTEXT0)
            if found.get("coverage") != "complete" and (waiting or prompts):
                text.append(("\n" if prompts else "")
                            + ("mv2 may not see every prompt it waits on: " if waiting else
                               "mv2 may not see every open question: ")
                            + clean(found.get("reason") or "coverage unknown"), style=theme.OVERLAY1)
        elif isinstance(found, dict) and waiting:  # the read failed: why, quietly
            text.append("Prompts: " + clean(found.get("reason") or found.get("state") or "unavailable"),
                        style=theme.OVERLAY1)
        last = (self.app.prompt_outcomes.get(self.row["id"]) if self.row and self.row.get("kind") == "agent"
                and hasattr(self.app, "prompt_outcomes") else None)
        if last:
            said, ok = last
            # The rows left under the prompt lines (the box is capped: 8 rows beside the list, 3 under it), less
            # some for word wrapping: what doesn't fit there is cut, led by the pointer, so no clipping hides it.
            width = widget.content_size.width or 80
            cap = widget.styles.max_height
            used = sum(max(1, -(-cell_len(part) // width)) for part in text.plain.split("\n")) if text.plain else 0
            rows = max(1, (int(cap.value) if cap is not None else 8) - used)
            room = rows * (width - 8) - len("Last answer: ")
            shown = said if cell_len(said) <= room else outcome_shown(said, max(1, min(LAST_ANSWER_SHOWN, room)))
            text.append(("\n" if text.plain else "") + "Last answer: " + shown,
                        style=theme.SUBTEXT0 if ok else theme.RED)
        widget.display = bool(text.plain)
        widget.update(text)

    def prompts_if_needed(self):
        """What the selected agent waits on, or the questions it has open while it works, read off the event loop
        once per scan: core says which there are (Codex asks some without stopping), so every agent is read."""
        row = self.row
        revision = (self.generation, self.app.scan_count)
        if not (row and row["kind"] == "agent" and callable(getattr(self.app.backend, "waiting_prompts", None))):
            return
        if isinstance(row.get("damaged"), dict):
            self.prompts_revision = revision
            self.show_prompts(None)
            return
        if not self.reading_prompts and revision != self.prompts_revision:
            self.prompts_revision = revision
            self.reading_prompts = True
            self.read_prompts(dict(row), self.generation)

    @work(group="prompts", exit_on_error=False)
    async def read_prompts(self, row, generation):
        try:
            found = await asyncio.to_thread(self.app.backend.waiting_prompts, Path(row["universe"]), row["id"])
        except Exception as error:  # the agent stopped meanwhile, or the harness can't say: the line says why
            found = {"state": "unavailable", "reason": str(error)}
        finally:
            self.reading_prompts = False
        if self.row and generation == self.generation:
            self.show_prompts(found)
        elif self.row:
            self.prompts_if_needed()

    def capture_if_needed(self):
        row = self.row
        revision = (self.generation, self.app.scan_count)
        if (row and row["kind"] == "agent" and row.get("live") == "alive"
                and not self.capturing and revision != self.requested and self.app.ready()):
            self.requested = revision
            self.capturing = True
            self.capture(dict(row), self.generation)

    @work(group="preview", exit_on_error=False)
    async def capture(self, row, generation):
        error = False
        try:
            live_pane = getattr(self.app.backend, "live_pane", None)
            if live_pane:
                output = await asyncio.to_thread(live_pane, Path(row["universe"]), row["id"], row.get("harness"))
            else:  # a backend without it shows the terminal as it is
                output = await asyncio.to_thread(self.app.backend.inspect, Path(row["universe"]), row["id"])
        except Exception as exc:
            output, error = f"Preview unavailable: {exc}", True
        finally:
            self.capturing = False
        # A delayed result may belong to another hover target or an old launch.
        if self.row and generation == self.generation:
            scroll = self.query_one("#pane-scroll", VerticalScroll)
            follow = self.follow_next or scroll.scroll_y >= scroll.max_scroll_y - 1
            self.follow_next = False
            lines = str(output).rstrip().splitlines()[-100:]
            text = "\n".join(clean(line) for line in lines) or "Terminal has no output yet."
            self.query_one("#preview", Static).update(Text(text, no_wrap=True, overflow="ellipsis"))
            stamp = "UNAVAILABLE" if error else datetime.now().strftime("%H:%M:%S")
            self.query_one("#pane-scroll").border_title = "LIVE PANE · " + stamp
            if follow:
                scroll.call_after_refresh(scroll.scroll_end, animate=False)
        elif self.row:
            self.capture_if_needed()


def active_work(members, accent):
    """A group's agents that need attention first: waiting, then blocked; at most four."""
    members = sorted(members, key=lambda a: (a.get("status") != "waiting", a.get("phase") != "blocked"))
    work = Text("ACTIVE WORK\n", style=theme.OVERLAY1)
    for agent in members[:4]:
        work.append("\n" + clean(agent["name"]) + "\n", style=accent)
        if summary_label(agent):
            work.append_text(summary_text(agent, empty=""))
            work.append("\n")
        else:
            work.append(clean(agent.get("task", "—")) + "\n", style=theme.SUBTEXT0)
    if not members:
        work.append("\nNo agents yet. Select this group and press n.")
    return work


# The agent state block is these facts, in order. Each appends its lines to the
# block, whose base style colors any text appended without one.

def identity(state, row):
    state.append(clean(row.get("harness", "unknown")))
    if row.get("model"):
        state.append(" / " + clean(row["model"]))
    live = live_label(row) if "live" in row else "unknown"
    state.append(f" · {live}", style=theme.GREEN if live == "alive" else theme.BLUE if live == "starting" else theme.YELLOW)


def damage(state, row):
    """A row whose record cannot be read says which file and why; its other facts are unknown."""
    found = row.get("damaged")
    if not isinstance(found, dict):
        return
    if found.get("recover") == "remove":  # nothing here is an agent: there is nothing to repair, only a folder to remove
        folder = Path(found.get("file", ""))
        folder = folder.parent if folder.name == "properties.json" else folder  # older listings name the missing file
        state.append("\nLeftover folder: " + clean(str(folder)), style=f"bold {theme.YELLOW}")
        state.append("\nNo agent records, only leftover files. Press d to move it to the trash; mv2 first checks that "
                     "no terminal is running for it. The other agents are not affected.", style=theme.SUBTEXT0)
        return
    state.append("\nDamaged: " + clean(found.get("file", "")), style=f"bold {theme.RED}")
    state.append("\n" + clean(found.get("reason", "")), style=theme.YELLOW)
    if found.get("recover") == "kill":  # a terminal may still be running behind the lost record
        state.append("\nPress K to find and stop its terminal. Then fix or restore the file and refresh (F5).", style=theme.SUBTEXT0)
    else:
        state.append("\nFix or restore the file and refresh (F5). The other agents are not affected.", style=theme.SUBTEXT0)


def progress(state, row):
    state.append("\nStatus: " + clean(row.get("status", "unknown")), style=theme.SUBTEXT0)
    state.append(" · Reported: " + clean(phase_label(row) or "unknown"), style=theme.SUBTEXT0)


def focused(state, row):
    if row.get("focus"):
        state.append("\n◉ " + clean(row.get("focus_line", "Focused")) + " · f unfocuses", style=theme.MAUVE)


def context(state, row):
    state.append("\n" + clean(row.get("context_line", "Context: N/A")), style=theme.SUBTEXT0)


def native_mode(state, row):
    selection = row.get('runtime', {}).get('native_mode')
    if selection:
        state.append(f'\nMode: {clean(selection["mode"])} ({clean(selection["policy"])})', style=theme.SUBTEXT0)


def fallback(state, row):
    """Why the launch is not what was asked for (a Claude Code too old for the mod, a relay that was unavailable)."""
    selection = row.get('runtime', {}).get('native_mode')
    if selection and selection.get('fallback_reason'):
        state.append('\nFallback: ' + clean(selection['fallback_reason']), style=theme.YELLOW)


def plugin_outcomes(row):
    """(text, whether any is a problem): from the launch's plugin record, any harness. Problems come first, so a short
    terminal never cuts one for a routine part: each plugin left out and why and each plugin's problem, in name
    order, then the record's problems no plugin entry says (a known plugin that is not installed has no entry), then
    its own error. After them, in name order, the plugins that only don't fit this launch, the mode outcomes and the
    single values the harness kept. What the harness's fallback reason already says, as it did for launches recorded
    before plugin outcomes left it, is not repeated."""
    record = (row.get("runtime") or {}).get("plugins")
    if not isinstance(record, dict):
        return "", False
    said = str(((row.get("runtime") or {}).get("native_mode") or {}).get("fallback_reason") or "")
    problems, routine, entries = [], [], []
    found = record.get("plugins") if isinstance(record.get("plugins"), dict) else {}
    for name, detail in sorted(found.items()):
        if not isinstance(detail, dict):
            continue
        entries += [str(detail[key]) for key in ("reason", "problem") if detail.get(key)]
        if detail.get("state") == "skipped":
            reason = str(detail.get("reason") or "no reason given")
            if reason not in said:
                if detail.get("informational") is True:  # one that only doesn't fit is no problem
                    routine.append(f"{name} is not part of this launch: {reason}")
                else:
                    problems.append(f"{name} left out: {reason}")
            continue
        if detail.get("problem") and str(detail["problem"]) not in said:
            problems.append(f"{name}: {detail['problem']}")
        if detail.get("mode"):
            routine.append(f"{name}: {detail['mode']}")
        for item in detail.get("overridden") if isinstance(detail.get("overridden"), list) else ():
            if isinstance(item, dict) and all(isinstance(item.get(part), str) and item[part].strip()
                                              for part in ("key", "by")):
                routine.append(f"{name}: {item['key']} kept from {item['by']}")
    for problem in record.get("problems") if isinstance(record.get("problems"), list) else ():
        if problem and not any(str(problem) in text or text in str(problem) for text in entries) and str(problem) not in said:
            problems.append(str(problem))
    if record.get("error") and str(record["error"]) not in said:
        problems.append(str(record["error"]))
    return " · ".join(clean(part) for part in (*problems, *routine)), bool(problems)


def plugins_line(state, row):
    """One line for what the launch's plugins came to, in yellow when any of it is a problem."""
    text, trouble = plugin_outcomes(row)
    if text:
        for folder in {str(row.get("universe") or ""), str(Path(row.get("universe") or ".").resolve())}:
            if len(folder) > 1:  # a path in this universe reads from its folder: a short terminal has no room for more
                text = text.replace(folder + "/", "")
        state.append("\nPlugins: " + text, style=theme.YELLOW if trouble else theme.SUBTEXT0)


def launch_error(state, row):
    if row.get('launch_error'):
        state.append('\n' + clean(row['launch_error'].splitlines()[0]), style=f'bold {theme.RED}')


def launch_refused(state, row):
    """A resume mv2 refused because a required plugin could not be proved: mv2 inspect's reason, with its age."""
    if found := launch_refusal(row):
        ago = age(found["at"])
        state.append("\nLaunch refused" + (f" {ago} ago: " if ago else ": ") + clean(found["reason"]),
                     style=f"bold {theme.RED}")


def weaker_limits(state, row):
    """What weakens a required plugin's limits in the agent's last launch, in mv2 inspect's words."""
    for line in weakened_limit_lines((row.get("runtime") or {}).get("weakened_limits")):
        state.append("\n" + line, style=theme.YELLOW)


def relay_loss(state, row):
    relay = row.get('runtime', {}).get('native_relay') or {}
    if relay.get('state') == 'lost':
        state.append('\n' + clean(relay.get('reason', 'Native relay lost')), style=f'bold {theme.RED}')
        state.append('\n' + clean(relay.get('detail', '')), style=theme.YELLOW)


def paused(state, row):
    """A native queue paused with accepted messages still behind it, in mv2 inspect's words: read from core's listing
    row, never from the harness, and nothing for a pause with nothing queued."""
    line = paused_queue_line(row)
    if line:
        state.append("\n" + clean(line), style=theme.YELLOW)


def restart_required(state, row):
    if line := row.get('restart_required'):
        state.append('\n' + clean(line), style=theme.YELLOW)


def versions(state, row):
    found = row.get('runtime', {}).get('native_versions')
    if found:
        mismatch = found['cli'] != found['daemon']
        state.append(f'\nVersions: CLI {clean(found["cli"])} / daemon {clean(found["daemon"])}'
                     + (' (different)' if mismatch else ''), style=theme.YELLOW if mismatch else theme.SUBTEXT0)


def retirement(state, row):
    """Retired, how long ago and to whom its work went; or whose successor it is. From the listing, which names
    the successor and the predecessors by their current names."""
    if row.get("retired"):
        found = row["retired"] if isinstance(row["retired"], dict) else {}
        ago = age(found.get("at"))
        line = "Retired" + (f" {ago} ago." if ago else ".")
        if successor := successor_name(row):
            line += f" Its work has been handed over to {clean(successor)}."
        state.append("\n" + line, style=theme.OVERLAY1)
    for name in predecessors(row):
        state.append(f"\nSuccessor of {clean(name)}.", style=theme.SUBTEXT0)


def successor_name(row):
    """A retired agent's successor by its current name (the listing's `successor`, {id, name}), or None."""
    link = row.get("successor") if row.get("retired") else None
    return (link.get("name") or link.get("id")) if isinstance(link, dict) else None


def predecessors(row):
    """The names of the agents whose successor this one is: the listing's `succeeds`, [{id, name}]."""
    return [entry["name"] for entry in row.get("succeeds") or () if isinstance(entry, dict)
            and isinstance(entry.get("name"), str) and entry["name"]]


def retirement_fields(row):
    """v's RETIRED, SUCCESSOR OF and FORMER NAMES, each empty where it doesn't apply."""
    found = row.get("retired") if isinstance(row.get("retired"), dict) else None
    text = ""
    if row.get("retired"):
        text = f"Since {clean((found or {}).get('at') or 'an unknown time')}." + (
            f" Its work has been handed over to {clean(successor_name(row))}." if successor_name(row) else "")
    former = [entry.get("name") if isinstance(entry, dict) else entry for entry in row.get("renamed_from") or ()
              if isinstance(entry, (dict, str))]
    return {"retirement": text, "predecessors": ", ".join(clean(name) for name in predecessors(row)),
            "former_names": ", ".join(clean(name) for name in former if isinstance(name, str) and name)}


# What is wrong comes right after who the agent is: the block is short, and a cut must take the routine lines.
WRONG_FACTS = (identity, damage, launch_error, launch_refused, weaker_limits, relay_loss, restart_required, paused,
               fallback, plugins_line)
AGENT_FACTS = (*WRONG_FACTS, retirement, progress, focused, context, native_mode, versions)
CUT = " … v shows the rest"


def agent_state(row, facts=AGENT_FACTS):
    state = Text(style=theme.SUBTEXT0)
    for fact in facts:
        fact(state, row)
    return state


def attention(row):
    """What is wrong, in full, for `v`: the facts it doesn't list under a heading of their own."""
    return agent_state(row, (damage, launch_error, relay_loss, restart_required, paused)).plain.strip()


def fitted_state(row, width, rows, trouble_rows):
    """(the agent's state block, whether it needs the taller size). What is wrong gets up to `trouble_rows` rows, and,
    when it still doesn't fit, its last row ends with a pointer to v, so no cut hides that there is more. Routine
    facts after it are cut silently, as before: v lists them too."""
    wrong, width = agent_state(row, WRONG_FACTS), max(1, width)
    lines = wrong.wrap(Console(width=width), width)
    if len(lines) <= trouble_rows:
        return agent_state(row), len(lines) > rows
    kept = [line.copy() for line in lines[:trouble_rows]]
    for line in kept:
        line.rstrip()
    kept[-1].truncate(max(0, width - cell_len(CUT)))
    kept[-1].rstrip()
    kept[-1].append(CUT[:width], style=theme.OVERLAY1)
    return Text("\n", style=theme.SUBTEXT0).join(kept), True
