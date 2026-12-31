"""Dashboard data/actions, separate from rendering so the UI can run headlessly."""
from dataclasses import asdict
import os
from pathlib import Path
import threading

from .. import universe
from ..universe import agents
from ..harnesses import load as load_harness
from ..store import read
from ..tools import (ask, get_usage, attach, capabilities, deliver, focus, inbox, inspect, kill, list_agents, move,
                     native_status, remove, resume, send, spawn, stop, subverse, unfocus)
from .. import display, plugins
from ..runtime import lifecycle, model_choices as model_policy, prompts
from . import columns, plugin_panels, theme
from .columns import BLOCKED_ON, COLUMNS, EFFORT, INACTIVE, MARKS, UNREAD
from .panels import error_widget
from .tree import counts, on_user, ordered, within
from .views import view


def harnesses(root):
    """Discover this universe's spawn adapters without loading prompt bodies."""
    available = []
    for path in sorted((root / "harnesses").glob("*/harness.json")):
        try:
            name = universe.slug(path.parent.name)
            load_harness(root, name)
            available.append(name)
        except (OSError, ValueError, AttributeError):
            continue
    return sorted(available, key=lambda name: ({"codex": 0, "claude": 1}.get(name, 2), name))


USAGE_FIELDS = lifecycle.USAGE_FIELDS


def usage_key(row):
    """Which agent a usage reading belongs to."""
    return str(row.get("universe")), row.get("id")


def usage_identity(row):
    """What a usage reading was read for: the agent, its launch and its conversation. A reading applies only to a row
    that still has all of them, so a stale read never shows the next conversation's usage."""
    return (str(row.get("universe")), row.get("id"), (row.get("runtime") or {}).get("launch_id"),
            row.get("native_session_id"), row.get("native_session_home"))


# What an agent's unread inbox count depends on: its messages, its read cursor, what it has marked read, and the
# delivery records the read checks (a damaged one makes it fail, and a repair makes it succeed again).
INBOX_FILES = ("inbox.jsonl", "inbox.cursor", "inbox-read.json", "inbox-state.json", "native-delivery.json",
               "properties.json", "sessions.jsonl")
UNSUBMITTED = "inbox-unsubmitted"  # one record per message that was never submitted, each checked by the read


def _file_stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino, info.st_mode


def inbox_stamp(directory):
    """The stat of each file the count depends on, None for one that is missing, and each unsubmitted record by
    name: a change by any writer, a repair in place or a permission change changes it."""
    try:
        records = sorted((directory / UNSUBMITTED).glob("*.json"))
    except FileNotFoundError:
        records = []
    return (tuple(_file_stamp(directory / name) for name in (*INBOX_FILES, UNSUBMITTED)),
            tuple((path.name, _file_stamp(path)) for path in records))


CHANGE_FILES = ("properties.json", "runtime.json", "focus.json", "inbox.jsonl", "inbox.cursor")


ANSWER_WAIT = 15  # seconds the dashboard waits for an answer's outcome; later, it says how to read it


class LocalBackend:
    demo = False

    def __init__(self):
        # The last usage read per agent, kept with what it was read for: a refresh shows it until the next read lands.
        self._usage, self._usage_lock = {}, threading.Lock()
        self._unread = {}  # agent key -> (inbox_stamp, unread count): read again only once a stamp changes

    def waiting_prompts(self, root, reference):
        """The prompts the agent waits on now, as core lists them: never an answer, never a write."""
        return asdict(prompts.waiting(root, reference))

    def answer_prompt(self, root, reference, prompt_id, values):
        """Answer one prompt as the person, through core, which checks it against a fresh read and sends it once."""
        return asdict(prompts.answer(root, reference, prompt_id, choice=values.get("choice"),
                                     message=values.get("message"), answers=values.get("answers") or None,
                                     notes=values.get("notes") or None, timeout=ANSWER_WAIT))

    def unread_count(self, row, *, _reading=None):
        """The agent's unread inbox count, as the inspector and mv2 inbox count them, or None when its inbox can't be
        read now. Read through the shared inbox peek, which never marks anything read and never blocks on what is in an
        inbox's place (a FIFO is a failed read), and only when one of the files it depends on changed since the last
        read, so a refresh costs a few stat calls per agent. It never waits for the inbox's lock either (a reader may
        hold it while its output is blocked): then the last count shows, and the next refresh reads again. A failed
        read is never kept, so a repair or a permission fix shows on the next one."""
        key = (str(row["universe"]), str(row["id"]))
        cached = self._unread.get(key)
        try:
            if _reading is None:
                directory = Path(row["universe"]) / "state" / "agents" / str(row["id"])
                if not directory.is_dir():  # a folder named other than its id: found the way the read finds it
                    directory = agents.directory(Path(row["universe"]), row["id"], allow_damaged=True)
                stamp = inbox_stamp(directory)
            else:
                stamp = _reading[0]
        except Exception:
            self._unread.pop(key, None)
            return None
        if cached is not None and cached[0] == stamp:
            return cached[1]
        try:
            if _reading is None:
                value = inbox.unread(Path(row["universe"]), row["id"], blocking=False)
            else:
                value = _reading[1]
                if isinstance(value, Exception):
                    raise value
            count = len(value)
        except BlockingIOError:
            return cached[1] if cached is not None else None
        except Exception:  # a damaged inbox shows no count; mv2 doctor says what is wrong with it
            self._unread.pop(key, None)
            return None
        self._unread[key] = (stamp, count)  # the stamp from before the read: a change during it is read next time
        return count

    def unread_counts(self, rows):
        """Cold/changed inboxes share bounded groups of locked observations; cached counts need only their stamps."""
        counts, pending, scopes = [None] * len(rows), [], {}
        for index, row in enumerate(rows):
            key = (str(row['universe']), str(row['id']))
            try:
                directory = Path(row['universe']) / 'state/agents' / str(row['id'])
                if not directory.is_dir():
                    directory = agents.directory(Path(row['universe']), row['id'], allow_damaged=True)
                stamp = inbox_stamp(directory)
            except Exception:
                self._unread.pop(key, None)
                continue
            cached = self._unread.get(key)
            if cached is not None and cached[0] == stamp:
                counts[index] = cached[1]
                continue
            pending.append((index, row, stamp))
            scopes.setdefault(str(row['universe']), []).append(row['id'])
        readings = {}
        for root, references in scopes.items():
            try:
                readings[root] = inbox.unread_many(Path(root), references)
            except Exception as error:
                readings[root] = dict.fromkeys(references, error)
        for index, row, stamp in pending:
            counts[index] = self.unread_count(row, _reading=(stamp, readings[str(row['universe'])][row['id']]))
        return counts

    def change_stamp(self, root):
        """A stat of what a status change writes: each scope's agents folder and each agent's records. Cheap enough
        to take a few times a second (a stat per file, nothing parsed), so the dashboard lists again soon after a
        change instead of on its next timer tick. A change it misses still shows on the timer's listing."""
        def stat(path):  # a record that can't be stat'ed is part of the stamp, never an error: this is only a hint
            try:
                return _file_stamp(path)
            except OSError as error:
                return type(error).__name__
        stamp = []
        for scope in universe.tree(root):
            folder = scope / "state" / "agents"
            try:  # only folders are agents: a stray file here (.DS_Store) is not one
                names = sorted(entry.name for entry in os.scandir(folder) if entry.is_dir(follow_symlinks=False))
            except OSError:
                names = []
            stamp.append((str(folder), stat(folder)))
            stamp.extend(stat(folder / name / record) for name in names for record in CHANGE_FILES)
        return tuple(stamp)

    def snapshot(self, root):
        meta, config = read(root / "universe.json"), view(root)
        # Without usage: reading it parses every Claude transcript (seconds in a new process), so it comes after the
        # agents are shown, from read_usage, in a thread quitting leaves behind. The listing itself, with the records it
        # reconciles, stays here, where quitting waits for it.
        members = lifecycle.listing(root, True, usage=False)
        with self._usage_lock:
            for member in members:
                if isinstance(member.get("damaged"), dict):
                    continue  # nothing to read
                if "identity_error" in member:  # its binding failed: that error is its usage, never an older reading
                    self._usage.pop(usage_key(member), None)
                    member.update(lifecycle.row_usage(member))  # reads nothing for such a row
                    continue
                last = self._usage.get(usage_key(member))
                if last and last[0] == usage_identity(member):
                    member.update(last[1])
                else:
                    member["usage_pending"] = True  # shown as … until read_usage lands
        scopes = list(universe.tree(root))
        styles = {scope: config if scope == root else view(scope) for scope in scopes}
        # Each universe's agents in its own view's order, whichever dashboard shows them.
        members = [agent for scope in scopes for agent in
                   ordered([a for a in members if a["universe"] == str(scope)], styles[scope]["sort"])]
        for member in members:  # a leftover folder is not a damaged agent: say what to do with it, not what failed to read
            if isinstance(member.get("damaged"), dict) and member["damaged"].get("recover") == "remove":
                member["summary"] = "damaged: a leftover folder with no agent records · d moves it to the trash"
        if UNREAD in config["columns"]:  # only where the view shows it: it reads each changed inbox
            readable = [member for member in members if not isinstance(member.get("damaged"), dict)]
            for member, count in zip(readable, self.unread_counts(readable)):
                member[UNREAD] = count
        if any(columns.core_key(key) == "model" or key == "model" for key in config["columns"]):
            effort = EFFORT in config["columns"]  # effort shows only inside the Model cell
            for member in members:
                member["model_label"] = display.model_label(member, effort=effort)
        if INACTIVE in config["columns"] and any(columns.core_key(key) == "status" or key == "status"
                                                 for key in config["columns"]):
            for member in members:  # how long it has been inactive shows only inside the Status cell
                member["status_label"] = display.status_label(member)
        for member in members:  # whatever the view shows: it marks the agent as needing the person, as waiting does
            member["on_user"] = on_user(member)
        if BLOCKED_ON not in config["columns"] or not any(columns.core_key(key) == "summary" or key == "summary"
                                                           for key in config["columns"]):
            # Shown only where the view lists both: otherwise a blocked agent's summary is its own everywhere, the
            # inspector and details included.
            for member in members:
                member.pop(BLOCKED_ON, None)
        replace = config.get("replace", True)
        plugin_columns = (any(key not in COLUMNS and key not in MARKS and not columns.core_key(key)
                              for key in config["columns"])
                          or (replace and columns.replaceable(config["columns"])))
        trouble, on = [], {}
        if plugin_columns:
            # Plugin columns, and those standing in for a core one: resolved and computed here, off the event loop.
            # Each agent row says which plugins its universe has on and carries its plugin cells; rendering only
            # reads them.
            try:
                columns.PLUGIN_COLUMNS = columns.resolve_plugin_columns(scopes, config["columns"], replace=replace)
                on = {str(scope): sorted(plugins.on_here(scope)) for scope in scopes} if columns.PLUGIN_COLUMNS else {}
                for member in members:
                    member["plugins"] = on.get(str(member.get("universe")), [])
                columns.fill_cells(members)
            except Exception as error:  # reading plugins failed: their columns show dashes, the agents still list
                columns.PLUGIN_COLUMNS = {}
                columns.forget_cells()
                trouble.append(f"plugin columns: {type(error).__name__}: {error}")
        else:
            columns.PLUGIN_COLUMNS = {}
            columns.forget_cells()
        # Plugin panels render here, off the event loop, from this scope's agents; the dashboard only draws the result.
        try:
            widgets = plugin_panels.expand(root, config["widgets"], members, config.get("plugin_panels", "auto"))
        except Exception as error:  # the view's own widgets stay; the plugins' say they could not be read
            trouble.append(f"plugin panels: {type(error).__name__}: {error}")
            widgets = [error_widget(widget["title"], "plugin widgets could not be read; see the header")
                       if widget.get("type") == "plugin" else widget for widget in config["widgets"]]
        groups = []
        for scope in scopes:
            group = {"path": str(scope), "parent": str(scope.parent.parent) if scope != root else None,
                     "harnesses": harnesses(scope),
                     **counts([a for a in members if within(a, scope)])}
            try:
                data, style = read(scope / "universe.json"), styles[scope]
                groups.append({**group, "name": style["title"] or data["name"],
                               "description": data.get("description", ""), "accent": style["accent"]})
                if on:
                    groups[-1]["plugins"] = on.get(str(scope), [])
            except (OSError, ValueError, KeyError) as error:
                groups.append({**group, "name": scope.name, "description": str(error),
                               "accent": theme.RED, "error": True})
        if on:
            try:
                columns.fill_cells([g for g in groups if "plugins" in g], group=True)
            except Exception as error:
                trouble.append(f"plugin columns: {type(error).__name__}: {error}")
        return {"root": root, "name": config["title"] or meta["name"],
                "description": meta.get("description", ""), "accent": config["accent"],
                "groups": groups, "counts": counts(members),
                "columns": config["columns"], "widgets": widgets, "agents": members,
                "plugin_trouble": trouble[0] if trouble else None}

    def spawn(self, root, values, confirmation=None):
        """Raises WeakenedLimits for the person to answer; `confirmation` is its fingerprint once they said yes."""
        return spawn.run(root, name=values["name"], task=values.get("task", ""),
                         harness=values.get("harness") or "codex", model=values.get("model") or None,
                         effort=values.get("effort") or None, ask_weaker_limits=True,
                         weaker_limits_confirmation=confirmation)

    def model_choices(self, root, harness):
        """The models (and each one's efforts) spawn takes for `harness` here, narrowed by the universe's harness
        settings, for the new-agent picker; None when the harness has no list, so the model is typed."""
        found = lifecycle.model_choices(root, harness)
        if found is None:
            return None
        try:  # named as the Model column names them: the universe's own name, else mv2's display name
            names, overrides = model_policy.display_names(root, harness)
            # What leaving the model unset records, so its line names it as that agent's Model cell will: a
            # narrowed list records the canonical ID, otherwise settings.model as written (an alias stays one).
            from .. import harnesses as adapters  # the module: 'harnesses' here names the configured-harness lister
            recorded = found["default_model"] if found["narrowed"] else adapters.load(root, harness).default_model
        except (OSError, ValueError):
            names, overrides, recorded = {}, {}, None

        def name(model):
            return overrides.get(model["id"]) or names.get(model["id"]) or model.get("name") or model["id"]
        default = next((m for m in found["models"] if m["id"] == found["default_model"]), None)
        # The Model column's own lookup (the exact spelling's custom name, else mv2's for it trimmed).
        default_label = model_policy.recorded_name(root, {"model": recorded, "harness": harness}, {}) or (
            name(default) if default else None)
        return {"models": [{"id": m["id"], "name": name(m), "efforts": list(m.get("efforts") or ()),
                            "aliases": list(m.get("aliases") or ()), "effort_unset": m["effort_unset"],
                            "verified": m["verified"], "configured_effort": m["configured_effort"]}
                           for m in found["models"]],
                "free_form": found["free_form"], "effort_free_form": found["effort_free_form"],
                "narrowed": found["narrowed"], "unset": found["unset"],
                "default_model": found["default_model"], "default_label": default_label,
                "problems": list(found["problems"])}

    def send(self, root, reference, text, delivery='steer', queue_only=False):
        return send.run(root, agent=reference, text=text, sender={"name": "user", "agent_id": None},
                        delivery=delivery, queue_only=queue_only)

    def focus(self, root, reference, duration=None, turn=False):
        return focus.run(root, agent=reference, duration=duration, turn=turn, as_user=True)

    def unfocus(self, root, reference):
        return unfocus.run(root, agent=reference, as_user=True)

    def ask(self, root, reference, question):
        return ask.run(root, agent=reference, question=question)

    def get_usage(self, root, reference):
        return get_usage.run(root, agent=reference)

    def read_usage(self, rows):
        """Each row's usage read now, as {usage_key: (usage_identity, fields)}, and kept for the next snapshots. Never
        raises: a row whose read fails says so in its usage. Run it where quitting needn't wait for it."""
        found = {}
        for row in rows:
            if isinstance(row.get("damaged"), dict) or "identity_error" in row:
                continue  # nothing to read; the snapshot already shows an identity error
            try:
                fields = {key: row_value for key, row_value in lifecycle.row_usage(row).items() if key in USAGE_FIELDS}
            except Exception as error:
                failed = {"state": "error", "reason": f"{type(error).__name__}: {error}"}
                fields = {"usage": failed, "tokens": display.usage_total(failed), "usage_detail": display.usage_details(failed)}
            found[usage_key(row)] = (usage_identity(row), fields)
        with self._usage_lock:
            self._usage.update(found)
        return found

    def capabilities(self, root, reference, probe=False):
        return capabilities.run(root, agent=reference, probe=probe)

    def deliver(self, root, reference, retry=False, check=False):
        return deliver.run(root, agent=reference, retry=retry, check=check)

    def native_status(self, root, reference, operation="usage"):
        return native_status.run(root, agent=reference, operation=operation)

    def resume(self, root, reference, confirmation=None):
        return resume.run(root, agent=reference, ask_weaker_limits=True, weaker_limits_confirmation=confirmation)

    def set_model(self, root, reference, model, effort):
        """The agent's saved model and effort for its next resume: None keeps a field as saved, "" clears it."""
        from ..tools import set_model
        return set_model.run(root, agent=reference, model=model, effort=effort)

    def rename(self, root, reference, name):
        """mv2 rename: the agent's new name, and whether the harness's own session name followed."""
        from ..tools import rename
        return rename.run(root, agent=reference, name=name)

    def stop(self, root, reference):
        return stop.run(root, agent=reference)

    def kill(self, root, reference):
        return kill.run(root, agent=reference)

    def inspect(self, root, reference):
        return inspect.run(root, agent=reference)

    def unread(self, root, reference):
        """The agent's unread inbox messages, oldest first; reading them here leaves them unread for the agent."""
        return inbox.unread(root, reference)

    def live_pane(self, root, reference, harness):
        """The terminal as the inspector shows it: without the harness's own chrome, where it can say what that is."""
        return inspect.display(root, harness, inspect.run(root, agent=reference))

    def attach(self, root, reference):
        return attach.run(root, agent=reference)

    def move_agent(self, root, reference, destination):
        return move.run(root, target=reference, destination=str(destination))

    def move_subverse(self, path, destination):
        return move.run(universe.parent(path), target=str(path), destination=str(destination), subverse=True)

    def remove_agent(self, root, reference):
        return remove.run(root, target=reference)

    def remove_subverse(self, path):
        return remove.run(universe.parent(path), target=str(path), subverse=True)

    def subverse(self, root, values):
        result = subverse.run(root, name=values["name"], template=values.get("template") or None,
                              workspace=values.get("workspace") or None)
        return Path(result["universe"])
