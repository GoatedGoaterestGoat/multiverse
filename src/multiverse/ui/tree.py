"""The dashboard's rows: a snapshot projected to folder rows, their keys and counts."""
from datetime import datetime
from pathlib import Path

from rich.cells import cell_len

from .. import display
from ..display import clean
from ..universe import focus


def with_usage(agent):
    """Display fields from the agent's native usage reading."""
    reading = agent.get("usage") if isinstance(agent.get("usage"), dict) else {}
    held = agent.get("focus")
    if agent.get("usage_pending"):  # not read yet: the agents show first, their usage when it lands
        shown = {"context": "…", "context_level": None, "cost": "…", "context_line": "Context: reading…"}
    else:
        shown = {"context": display.context_display(reading), "context_level": display.context_level(reading),
                 "cost": display.cost_display(reading), "context_line": display.context_line(reading)}
    return {**agent, **shown,
            "focus_line": ("Focused " + focus.ends(held) + ": agents' messages to it wait in its inbox")
            if held else "Not focused"}


def on_user(row):
    """Whether the agent reported blocked on the person: `user`, never an agent named so."""
    value = row.get("blocked_on")
    return row.get("phase") == "blocked" and isinstance(value, dict) and value.get("kind") == "user"


def header_counts(totals, retired_shown=False, room=None):
    """The header's counts, each only when there are some: '2 live · 2 blocked (1 on user) · 4 agents', or '' for
    none. Retired agents are counted as agents, and named apart: '2 retired hidden' until H shows them, then '2
    retired'. Where they don't fit in `room` cells, the total goes first, then the focused and live counts, so
    what needs the person (the waiting, the blocked, retired agents hidden or shown) isn't the part a narrow
    window cuts."""
    parts = [(key, f"{totals[key]} {word}") for key, word in
             (("alive", "live"), ("waiting", "waiting"), ("focused", "focused"), ("blocked", "blocked"),
              ("total", "agents")) if totals.get(key)]
    parts = [(key, text + (f" ({totals['on_user']} on user)" if key == "blocked" and totals.get("on_user") else ""))
             for key, text in parts]
    if totals.get("retired"):
        parts.append(("retired", f"{totals['retired']} retired" + ("" if retired_shown else " hidden")))
    for key in ("total", "focused", "alive"):
        if room is None or cell_len(" · ".join(text for _, text in parts)) <= room:
            break
        parts = [part for part in parts if part[0] != key]
    return " · ".join(text for _, text in parts)


def within(item, root):
    return Path(item["universe"]).is_relative_to(root)


def counts(items):
    return {"total": len(items), "alive": sum(a.get("live") in ('alive', 'ending') for a in items),
            "blocked": sum(a.get("phase") == "blocked" for a in items),
            "on_user": sum(bool(a.get("on_user")) for a in items),
            "waiting": sum(a.get("status") == "waiting" for a in items),
            "focused": sum(bool(a.get("focus")) for a in items), "retired": sum(bool(a.get("retired")) for a in items),
            "unknown": sum(a.get("live") == "unknown" for a in items)}


def _place(*values):
    """A field's values in their order; one that isn't listed has no place."""
    return lambda value: values.index(value) if value in values else None


def _newest(value):
    """A time's place, the latest first; None when it isn't a timestamp with its time zone."""
    try:
        at = datetime.fromisoformat(value)
        return -at.timestamp() if at.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


_status, _phase = _place("waiting", "working", "idle", "disconnected", "unknown", "-"), _place(
    "blocked", "working", "starting", "done")
# What a view's `sort` can name, and each agent's place by it: None (nothing to sort by) is always last.
SORTS = {
    "name": lambda agent: clean(agent.get("name", "")).casefold(),
    "status": lambda agent: _status(agent.get("status")),
    "phase": lambda agent: _phase(agent.get("phase")),
    "last_activity": lambda agent: (float("-inf") if agent.get("active_now")
                                    else _newest(agent.get("status_changed_at"))),
    "created_at": lambda agent: _newest(agent.get("created_at")),
}


def ordered(agents, sort):
    """Agents by each of `sort`'s fields in turn (`-` before one reverses it), then by ID."""
    agents = sorted(agents, key=lambda agent: agent["id"])
    for field in reversed(sort):  # sorting is stable, so the first field, sorted last, decides
        placed = [(SORTS[field.removeprefix("-")](agent), agent) for agent in agents]
        agents = [agent for place, agent in sorted((pair for pair in placed if pair[0] is not None),
                                                   key=lambda pair: pair[0], reverse=field.startswith("-"))]
        agents += [agent for place, agent in placed if place is None]
    return agents


def group_key(path):
    return "group:" + str(path)


def agent_key(agent):
    return str(Path(agent["universe"])) + ":" + agent["id"]


def hierarchy(data, collapsed=(), search="", retired=False):
    """Project one snapshot to folder rows; search reveals matches and ancestors.

    Folding is presentation only: the snapshot always contains the whole tree.
    A group-name match includes its descendants. Searching never changes folds.
    Retired agents are left out unless `retired` (H): a search doesn't find them either.
    """
    groups = {g["path"]: g for g in data["groups"]}
    children = {path: [] for path in groups}
    members = {path: [] for path in groups}
    for group in groups.values():
        if group["parent"] in children:
            children[group["parent"]].append(group["path"])
    for agent in data["agents"]:
        if retired or not agent.get("retired"):
            members[agent["universe"]].append(agent)
    query = search.strip().casefold()

    def visit(path, depth, ancestor_match=False):
        group = groups[path]
        matched = ancestor_match or query in clean(group["name"]).casefold()
        descendants = []
        for agent in members[path]:
            if matched or query in " ".join(clean(agent.get(k, "")) for k in
                    ("name", "id", "task", "summary", "phase", "live", "status", "harness")).casefold():
                descendants.append({**with_usage(agent), "kind": "agent", "key": agent_key(agent),
                                    "parent_key": group_key(path), "depth": depth + 1, "accent": group["accent"]})
        for child in children[path]:
            descendants.extend(visit(child, depth + 1, matched))
        if query and not matched and not descendants:
            return []
        expanded = bool(query) or path not in collapsed
        row = {**group, "kind": "group", "key": group_key(path), "depth": depth, "expanded": expanded,
               "parent_key": group_key(group["parent"]) if group["parent"] else None}
        return [row, *descendants] if expanded else [row]

    projected = visit(str(data["root"]), 0)
    by_key = {row["key"]: row for row in projected}
    last_child = {row["parent_key"]: row["key"] for row in projected if row["parent_key"]}
    # Build guides from visible siblings so folding and search never leave a
    # continuation line pointing to a hidden branch.
    for row in projected:
        ancestry, node = [], row
        while node["parent_key"]:
            parent = by_key[node["parent_key"]]
            ancestry.append((last_child[parent["key"]] == node["key"], parent["accent"]))
            node = parent
        ancestry.reverse()
        row["guides"] = [("  " if last else "│ ", color) for last, color in ancestry[:-1]]
        if ancestry:
            last, color = ancestry[-1]
            row["guides"].append(("╰─" if last else "├─", color))
    return projected
