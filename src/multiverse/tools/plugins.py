"""List, turn on or off, configure, trust and check plugins."""
import argparse
import json
import os
import shlex
import sys
import time
from pathlib import Path

from .. import plugins, universe
from ..plugins import access as levels, loader, manifest as manifests, settings as settings_files, trust
from ..store import is_file_replaced

ACTIONS = ("list", "info", "enable", "disable", "grant", "settings", "trust", "untrust", "require", "check", "host",
           "events", "install", "update", "remove", "migrate", "new", "packages", "secrets", "secret", "prune")
HOST_ACTIONS = ("status", "start", "stop", "restart")
NAMED = ("info", "enable", "disable", "grant", "settings", "trust", "untrust", "require", "packages", "secrets",
         "secret")


def configure(parser):
    parser.add_argument("plugin_action", nargs="?", default="list", choices=ACTIONS, metavar="ACTION",
                        help="list (default), info, enable, disable, grant, settings, trust, untrust, require, check, "
                             "host, events, install, update, remove, migrate, new, packages, secrets, secret or prune")
    parser.add_argument("name", nargs="?", help="The plugin (for check: its directory; for host: start, stop, restart or status; "
                                               "for new: the new plugin's name; for install: a git URL[@REF][#PATH] "
                                               "or a plugin's folder; for update: NAME[@REF]; for prune: the plugin "
                                               "folders whose records to remove, if any)")
    parser.add_argument("level", nargs="?", metavar="LEVEL", help="grant: observe, spend or act; secret: the KEY")
    # Words past these are refused by run() without repeating them: `secret NAME KEY VALUE` must never echo VALUE.
    parser.add_argument("extra", nargs="*", help=argparse.SUPPRESS, metavar=argparse.SUPPRESS)
    parser.add_argument("--grant", choices=levels.LEVELS, dest="grant",
                        help="enable: the access level to grant it here (otherwise a terminal asks; without one, "
                             "its minimum)")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", dest="assignments",
                        help="settings: change one setting (VALUE is JSON, or else text); repeatable")
    parser.add_argument("--unset", action="append", default=[], metavar="KEY", dest="removals",
                        help="settings: remove one setting, back to its default; repeatable")
    parser.add_argument("--prune", action="store_true", help="events: delete journal segments past retention now")
    # An optional value, so `check --load DIR` works on every Python (3.11's argparse gives DIR no positional).
    parser.add_argument("--load", nargs="?", const=True, default=False, metavar="DIR",
                        help="check: import the plugin even when it is a universe plugin that is not trusted "
                             "(check DIR --load, or check --load DIR)")
    parser.add_argument("--apply", action="store_true", help="migrate: make the changes (otherwise only show them)")
    parser.add_argument("--recursive", action="store_true", help="migrate: this universe and every subverse")
    parser.add_argument("--dir", dest="directory", help="new: where to create it (default: the current directory)")
    parser.add_argument("--install-packages", action="store_true", dest="install_packages",
                        help="enable, packages: install the plugin's Python packages without asking (the person only)")
    parser.add_argument("--clear", action="store_true", dest="clear",
                        help="secret: remove this universe's value (a parent's, if set, is used again)")
    parser.add_argument("--here", action="store_true",
                        help="install, update, remove: in this universe's plugins/, not your personal plugins")
    parser.add_argument("--off", action="store_true",
                        help="require: take it back, so agents here may start without the plugin again")
    parser.add_argument("--yes", action="store_true",
                        help="install, update, prune: go ahead without asking (the person only), after showing what it "
                             "is")
    parser.add_argument("--json", action="store_true", help="Print the full result as JSON")


def reserved():
    from ..cli import ALIASES, COMMANDS
    return {*COMMANDS, *(alias for aliases in ALIASES.values() for alias in aliases)}


def _value(text):
    try:
        return json.loads(text)
    except ValueError:
        return text


def _changes(assignments, removals):
    changes = {}
    for item in assignments:
        key, separator, value = item.partition("=")
        if not separator or not key.strip():
            raise ValueError(f"--set takes KEY=VALUE, not {item!r}")
        changes[key.strip()] = _value(value)
    for key in removals:
        changes[key.strip()] = settings_files.DELETE
    return changes


def run(root=None, *, plugin_action="list", name=None, assignments=(), removals=(), prune=False, apply=False,
        recursive=False, directory=None, load=False, level=None, grant=None, install_packages=False, approved=None,
        clear=False, secret_value=None, extra=(), here=False, yes=False, off=False, json=False):
    """`approved`: the folder name of the package list the person said yes to on a terminal (cli_run).
    `secret_value` comes only from cli_run's hidden prompt or stdin, never from an argument."""
    if plugin_action not in ACTIONS:
        raise ValueError(f"Unknown plugins action {plugin_action!r}; use one of {', '.join(ACTIONS)}")
    if plugin_action == "prune":
        return _prune(root, [word for word in (name, level, *extra) if word], yes)
    if extra:  # never repeated: for secret, it may be the value itself
        if plugin_action == "secret":
            raise ValueError(f"mv2 plugins secret never takes a value as an argument, so nothing was saved and it "
                             f"isn't shown here. Your shell may have kept it in its history: remove it there. Then "
                             f"run mv2 plugins secret {name} {level} and type it, or pipe it in")
        raise ValueError(f"mv2 plugins {plugin_action} was given {len(extra)} more "
                         f"{'word' if len(extra) == 1 else 'words'} than it takes")
    if level is not None and plugin_action not in ("grant", "secret"):
        raise ValueError(f"mv2 plugins {plugin_action} takes one name")
    if clear and plugin_action != "secret":
        raise ValueError("--clear belongs to mv2 plugins secret NAME KEY")
    if grant is not None and plugin_action != "enable":
        raise ValueError("--grant belongs to mv2 plugins enable; to change a grant: mv2 plugins grant NAME LEVEL")
    if (apply or recursive) and plugin_action != "migrate":
        raise ValueError("--apply and --recursive belong to mv2 plugins migrate")
    if off and plugin_action != "require":
        raise ValueError("--off belongs to mv2 plugins require")
    if directory and plugin_action != "new":
        raise ValueError("--dir belongs to mv2 plugins new")
    if install_packages and plugin_action not in ("enable", "packages"):
        raise ValueError("--install-packages belongs to mv2 plugins enable and mv2 plugins packages")
    if plugin_action == "check":
        if isinstance(load, str):  # check --load DIR
            name, load = name or load, True
        if not name:
            raise ValueError("mv2 plugins check takes the plugin's directory")
        return check(Path(name), load=bool(load))
    if plugin_action == "new":
        if not name:
            raise ValueError("mv2 plugins new takes the new plugin's name")
        return scaffold(name, Path(directory or ".").expanduser())
    if plugin_action in ("install", "update", "remove"):
        return _installer(root, plugin_action, name, here, yes)
    root = universe.resolve(root)
    if plugin_action in NAMED and not name:
        raise ValueError(f"mv2 plugins {plugin_action} takes a plugin's name")
    if (assignments or removals) and plugin_action != "settings":
        raise ValueError("--set and --unset belong to mv2 plugins settings")
    if prune and plugin_action != "events":
        raise ValueError("--prune belongs to mv2 plugins events")
    if plugin_action == "host":
        from ..plugins import host
        top = root
        while universe.parent(top) is not None:  # one host per top-level universe tree
            top = universe.parent(top)
        action = name or "status"
        if action not in HOST_ACTIONS:
            raise ValueError(f"mv2 plugins host takes {', '.join(HOST_ACTIONS)}")
        if action == "restart":  # drains and runs this mv2's code in the same pane, whatever code it runs now
            restarted = host.refresh(top, force=True)
            return {"action": action, **restarted, "universe": str(top),
                    **({"ok": False} if restarted["state"] in ("failed", "not_running", "other", "skipped") else {})}
        answer = {"action": action, "universe": str(top), **getattr(host, action)(top)}
        if action == "status" and answer.get("running"):
            # What refresh would restart: a host that records no code (an mv2 from before) or this mv2's older code.
            # Another mv2's host is left alone by refresh: said apart, with no advice to restart it.
            running, current = answer.get("code"), host.code()
            answer["stale"] = running is None or (running["source"] == current["source"] and running != current)
            if running is not None and running["source"] != current["source"]:
                answer["other_source"] = running["source"]
        return answer
    if plugin_action == "migrate":
        scopes = list(universe.tree(root)) if recursive else [root]
        planned, done = [], []
        for scope in scopes:
            if not apply:
                planned.extend({**item, "universe": str(scope)} for item in plugins.migrations(scope))
                continue
            # The lock a first-use conversion holds: planned again under it, so nothing is converted twice.
            from ..store import lock
            with lock(scope / "state" / "plugins" / plugins.MIGRATE_LOCK):
                here = [{**item, "universe": str(scope)} for item in plugins.migrations(scope)]
                planned.extend(here)
                for item in here:
                    if item.get("problem"):
                        continue
                    try:
                        done.append(plugins.migrate(scope, item))
                    except (OSError, ValueError) as error:
                        item["problem"] = str(error)
                        item["unchanged"] = getattr(error, "unchanged", True)
        if apply:
            # Already-shipped updaters invoke this command from the newly updated checkout.
            # Receipt migration is independent: no changes to plugin JSON or exit status.
            try:
                from ..runtime.receipt_migration import after_update, SECONDS
                deadline = time.monotonic() + SECONDS
                for scope in scopes:
                    after_update(scope, deadline=deadline)
            except Exception as error:
                print(f"Receipt migration did not run: {error}", file=sys.stderr)
        transcripts_summary = None
        if apply:
            # Convert file-gone PR #60 normalized/ stores into normalized-2/ BEFORE mv.updated
            # runs, within its own 60 s budget. Never alters exit status or older JSON keys.
            try:
                from ..runtime import store_migration
                tx = store_migration.after_update(
                    scopes, deadline=time.monotonic() + store_migration.SECONDS,
                )
                if tx["converted"] or tx["deferred"] or tx["unconvertible"] or tx["timed_out"] or tx["errors"]:
                    transcripts_summary = tx
            except Exception as error:
                print(f"Transcript store migration did not run: {error}", file=sys.stderr)
        result = {"universe": str(root), "planned": planned, "applied": done, "apply": apply,
                  "not_installed": [{"plugin": name, "file": legacy, "universe": str(scope)}
                                    for scope in scopes for name, legacy in plugins.not_installed(scope)],
                  # Plugins whose act a person hasn't allowed to answer prompts yet (1.25), for mv2 update to say.
                  "answering": [line for scope in scopes for line in plugins.answering_unconfirmed(scope)],
                  **({"transcripts": transcripts_summary} if transcripts_summary is not None else {})}
        from ..plugins import host
        if apply:
            # The step every mv2 update runs with the code it just installed, older updaters too: a plugin host
            # still running the code from before is restarted. It never changes the result's ok or exit status.
            restarted = host.refresh(root)
            if restarted["state"] in ("restarted", "restarting", "failed", "other"):
                result["host"] = restarted
        elif host.older(root):  # what --apply would also do, so a dry run never says there is nothing to do
            result["host"] = {"state": "would_restart", "universe": str(root)}
        if apply and any(item.get("problem") for item in planned):
            result["ok"] = False  # something was not converted: exit 1
        if apply:
            # Each plugin's one-time step (mv.updated, 1.28), the very last thing, in its own time: a step mv2 stops
            # waiting for can't reach the host refresh or anything else here. Its output and what it says go to
            # stderr, never into the result or the exit status that older updaters read.
            try:
                said = plugins.after_update(scopes)
                for line in said:
                    print(line, file=sys.stderr)
                # How they went, for mv2 update to say (1.28): a key older updaters ignore, only when a step ran.
                steps = {state: getattr(said, state, 0) for state in ("done", "failed", "unfinished")}
                if any(steps.values()):
                    result["update_steps"] = steps
            except Exception as error:
                print(f"Plugin update steps did not run: {error}", file=sys.stderr)
        return result
    if plugin_action == "events":
        from ..plugins import events
        removed = [str(path) for path in events.prune(root)] if prune else []
        return {**events.summary(root), "pruned": removed}
    if plugin_action == "list":
        return {"universe": str(root), "plugins": plugins.listing(root, wait=None),
                "problems": plugins.problems(root, reserved())}
    if plugin_action == "info":
        from ..plugins import run_records
        for item in plugins.listing(root, wait=None):
            if item["name"] == name:
                return {"universe": str(root), **item, "runs": run_records.summary(root, name)}
        plugins.entry(root, name)  # raises with the reason
    if plugin_action == "grant":
        if level is None:
            raise ValueError("mv2 plugins grant takes a plugin's name and a level: observe, spend or act")
        return {"universe": str(root), **plugins.set_grant(root, name, level),
                "access": plugins.entry_access(root, name)}
    if plugin_action == "secrets":
        return {"universe": str(root), "name": name, "secrets": plugins.secrets_view(root, name)}
    if plugin_action == "secret":
        if not level:
            raise ValueError(f"mv2 plugins secret takes a plugin and one of its secrets' keys: "
                             f"mv2 plugins secret {name} KEY; mv2 plugins secrets {name} lists them")
        if clear:
            cleared = plugins.clear_secret(root, name, level)
            try:
                left = plugins.secrets_view(root, name)
            except plugins.PluginError:
                left = []  # a plugin no longer here: its secret is cleared all the same
            return {"universe": str(root), "name": name, "key": level, "cleared": cleared, "secrets": left}
        if secret_value is None and plugins.from_agent(root):
            plugins.set_secret(root, name, level, "")  # refuses, saying only the person sets one
        if secret_value is None:
            raise ValueError(f"No value given: mv2 plugins secret {name} {level} asks for it on a terminal, or reads "
                             f"it from stdin; it never takes one as an argument")
        store = plugins.set_secret(root, name, level, secret_value)
        return {"universe": str(root), "name": name, "key": level, "set": True, "store": store,
                "secrets": plugins.secrets_view(root, name)}
    if plugin_action == "packages":
        packages = plugins.packages_state(root, name)
        wanted = install_packages and packages and not packages["installed"] and packages["folder"]
        installed = plugins.install_packages(root, name, approved=approved) if wanted else None
        return {"universe": str(root), "name": name, "packages": packages, "install": installed,
                **({"now": plugins.packages_state(root, name)} if installed else {})}
    if plugin_action == "require":
        return {"universe": str(root), "name": name, "on": not off,
                "required": list(plugins.set_required(root, name, not off)), **plugins.required_here(root)}
    if plugin_action in ("enable", "disable"):
        packages = plugins.packages_state(root, name) if plugin_action == "enable" else None
        installed = None
        if packages and packages["problem"] and not packages["folder"]:
            raise ValueError(packages["problem"])  # a requirements file that can't be read
        if packages and not packages["installed"]:
            if not install_packages:
                raise ValueError(f"{name} needs Python packages that aren't installed: "
                                 + ", ".join(packages["packages"]) + f". Review them with mv2 plugins packages {name}; "
                                 f"to install them and turn it on, run mv2 plugins enable {name} --install-packages")
            # Before it is turned on, so a failure leaves it as it was: off, or on but unable to load.
            try:
                installed = plugins.install_packages(root, name, approved=approved)
            except plugins.PluginError as error:
                if plugins.entry(root, name).on:
                    raise plugins.PluginError(f"{error}. {name} stays on here, but can't load until they install"
                                              ) from None
                raise
        defaulted = False
        if plugin_action == "enable" and grant is None:
            # No terminal asked (cli_run asks on one): its minimum, raised later with mv2 plugins grant.
            wanted = plugins.entry(root, name).manifest
            if wanted is not None and wanted.access.minimum != wanted.access.request and not plugins.from_agent(root):
                grant, defaulted = wanted.access.minimum, True
        result = plugins.set_enabled(root, name, plugin_action == "enable", grant=grant)
        if "forgotten" in result:  # a plugin this universe no longer has
            return {"universe": str(root), **result}
        try:
            found = plugins.entry(root, name)
        except plugins.PluginError:
            if plugin_action == "enable":
                raise
            # Off, and found here only through its record, which turning it off drops: it's off, not missing.
            return {"universe": str(root), **result, "state": "off", "problem": None}
        from ..plugins import host
        top = root
        while universe.parent(top) is not None:
            top = universe.parent(top)
        needs_host = bool(found.manifest and host.NEEDS & found.manifest.extends)
        return {"universe": str(root), **result, "state": found.state, "problem": found.problem,
                **({"packages_installed": installed} if installed else {}),
                "access": plugins.entry_access(root, name), "defaulted": defaulted,
                "permissions": found.manifest.permission_texts() if found.manifest else [],
                "needs_host": needs_host, "host_running": host.running(top) if needs_host else None}
    if plugin_action == "settings":
        changes = _changes(assignments, removals)
        unchecked = plugins.settings_checked(root, name)  # its own check, run before anything is written
        if changes:
            plugins.edit_settings(root, name, changes)
        values, problem, path, notes = plugins.settings_of(root, name)
        return {"universe": str(root), "name": name, "path": str(path), "values": values, "problem": problem,
                "notes": list(notes),
                "changed": sorted(changes), "unchecked": unchecked}
    # This universe's own copy, even when another source has a plugin of that name: while untrusted it hides
    # nothing, so looking the name up would find the other one.
    copy, approved = plugins.universe_copy(root, name), None
    if copy is None:
        found = plugins.entry(root, name)
        from ..plugins import installer, registry
        record = installer.pinned(root).get(str(Path(found.directory).resolve())) if found.directory else None
        # A folder the universe records for this plugin runs at its pinned content in every process, so an edit is
        # approved here: that folder, whichever copy this process finds first.
        recorded = registry.read(root).get(name, {}).get("directory")
        # A folder found by path runs only at its approved content in every universe once one has turned it on, so its
        # edit is approved here too, by the same saved approval.
        if plugin_action == "trust" and record is None and recorded is None and found.directory and not registry.shared(
                found.source, found.directory):
            folder, pins = Path(found.directory).resolve(), trust.pins_now()
            if pins is None:
                raise ValueError(found.problem or f"{trust.user_directory() / trust.FILE} can't be read")
            approved = folder if str(folder) in pins else None
        if (record is None or record["placement"] != "personal") and recorded is None and approved is None:
            if plugin_action == "untrust" and found.directory:
                raise ValueError(f"{name} is a {found.source} plugin, which nothing here trusts by name; to remove "
                                 f"the records mv2 keeps for its folder: mv2 plugins prune "
                                 f"{shlex.quote(str(found.directory))}")
            raise ValueError(f"{name} is a {found.source} plugin; only plugins in a universe's plugins/ need trust")
        if plugin_action == "untrust" and record is not None:
            # An installed plugin is pinned at its content: untrusting it would leave it unpinned, not stopped.
            raise ValueError(f"{name} was installed by mv2 plugins install: turn it off here with mv2 plugins "
                             f"disable {name}, or remove it with mv2 plugins remove {name}")
        if plugins.from_agent(root):
            raise ValueError(f"Only the person trusts a plugin: ask them to run mv2 plugins trust {name}")
        copy = (Path(recorded) if recorded is not None and record is None else
                approved if approved is not None else Path(found.directory).resolve())
        if plugin_action == "trust" and recorded is not None and record is None and not copy.is_dir():
            # Approving a folder that's gone helps nothing; the plugin's own message names what does.
            raise ValueError(f"{name} is on here from {copy}, which isn't there" + (
                f"; to use {found.directory}, a person reviews it, then runs mv2 plugins disable {name} and "
                f"mv2 plugins enable {name}"
                if found.directory and Path(found.directory).resolve() != copy else ""))
    if plugin_action == "trust":
        value = trust.trust(copy, exact=approved is not None,  # the very folder whose approval was checked
                            place=plugins.universe_copy(root, name, place=True))
        after = plugins.entry(root, name)
        overrides = ([source for source, _ in after.shadowed if source != "universe"]
                     if after.source == "universe" and Path(after.directory).resolve() == copy else [])
        return {"name": name, "directory": str(copy), "fingerprint": value, "unreadable": trust.compiled(copy),
                "overrides": overrides, "everywhere": after.source not in (None, "universe")}
    return {"name": name, "directory": str(copy), "forgotten": trust.forget(copy)}


TEMPLATE = '''"""{name}: what it does, in a sentence. See docs/develop/plugins.md for the API."""


def shout(row):
    """An example column value: the agent's name in capitals. Column functions must be quick."""
    return str(row.get("name", "")).upper()


def register(mv):
    # Each call below needs its extension point in plugin.json "extends".
    mv.dashboard.column("shout", "Shout", 12, shout)
'''

TEST = '''"""Run with: python -m unittest discover -s tests (from the plugin directory)"""
from pathlib import Path

from multiverse.plugins.testing import PluginTestCase


class {cls}Test(PluginTestCase):
    plugin = Path(__file__).resolve().parents[1]

    def test_column(self):
        column = self.loaded().registrations.columns["shout"]
        self.assertEqual(column.value({{"name": "worker"}}), "WORKER")
'''


def scaffold(name, parent):
    """A new plugin directory: plugin.json, plugin.py with one example, and a test."""
    manifests.check_name(name)
    if name in manifests.RESERVED_NAMES or name in reserved():
        raise ValueError(f"{name!r} is reserved: mv2 uses it itself; choose another name")
    directory = (parent / name).resolve()
    if directory.exists():
        raise ValueError(f"{directory} already exists")
    (directory / "tests").mkdir(parents=True)
    (directory / "plugin.json").write_text(json.dumps({
        "schema": 1, "name": name, "version": "0.1.0", "description": "",
        "api": ".".join(map(str, loader.API_VERSION)), "module": "plugin", "extends": ["dashboard.column"],
        "permissions": []}, indent=2) + "\n")
    (directory / "plugin.py").write_text(TEMPLATE.format(name=name))
    cls = "".join(part.capitalize() for part in name.split("-"))
    (directory / "tests" / f"test_{name.replace('-', '_')}.py").write_text(TEST.format(cls=cls))
    return {"name": name, "directory": str(directory)}


def _universe_plugin(directory):
    """Whether `directory` is a plugin in some universe's own plugins/ (which runs only once trusted)."""
    return directory.parent.name == "plugins" and is_file_replaced(directory.parent.parent / "universe.json")


def check(directory, load=False):
    """Everything about a plugin directory that can be told without turning it on anywhere.

    A universe's own plugin that is not trusted is checked without importing
    it (manifest, schema and default settings only), unless `load` asks for
    its code; a trusted one is checked from its trusted copy."""
    directory = directory.expanduser().resolve()
    problems, notes = [], []
    try:
        found = manifests.load(directory)
    except manifests.ManifestError as error:
        return {"directory": str(directory), "ok": False, "problems": [str(error)], "notes": []}
    problem = loader.compatible(found)
    if problem:
        problems.append(f"{found.name} {problem}")
    taken = sorted(set(found.commands) & reserved())
    if taken:
        problems.append(f"commands mv2 itself uses: {', '.join(taken)}")
    if found.settings is not None:
        try:
            settings_files.schema_of(found)
            defaults = settings_files.defaults_of(found)
            schema = settings_files.schema_of(found)
            if defaults.get("schema") != found.settings.version:
                problems.append(f"its default settings must have \"schema\": {found.settings.version}")
            elif schema is not None:
                settings_files.validate({k: v for k, v in defaults.items() if k != "schema"}, schema)
        except ValueError as error:
            problems.append(f"settings: {error}")
    registered, state = None, None
    running = directory
    if not problems and _universe_plugin(directory):
        state, value = trust.verify(directory)
        if state != "trusted" and not load:
            notes.append(f"its code was not imported: it is not trusted (run mv2 plugins trust {found.name} after "
                         f"reviewing it, or check it with --load to import it now)")
            return {"directory": str(directory), "ok": True, "problems": [], "notes": notes, "name": found.name}
    if not problems and _universe_plugin(directory) and state == "trusted":
        try:  # trusted: checked from its trusted copy, so nothing is written into the universe's directory
            running = trust.cached(directory, value)
            found = manifests.load(running)
        except (OSError, ValueError, manifests.ManifestError) as error:
            problems.append(f"its trusted copy could not be made: {error}")
    if not problems:
        entry = loader.Entry(found.name, "on", True, "path", running, found)
        try:
            registered = loader.load(entry).registrations
        except loader.PluginError as error:
            problems.append(str(error))
    if registered is not None:
        missing = sorted(set(found.commands) - set(registered.commands))
        if missing:
            problems.append(f"declares commands it does not register: {', '.join(missing)}")
        used = {"cli": registered.commands, "bootstrap": registered.bootstrap, "doctor": registered.doctor,
                "dashboard.column": registered.columns, "dashboard.panel": {**registered.panels, **registered.data_panels},
                "dashboard.inspector": registered.inspector, "dashboard.theme": registered.theme,
                "dashboard.screen": registered.screens,
                "dashboard.settings": registered.settings_screen or registered.settings_fields,
                "dashboard.action": registered.actions,
                "launch": registered.launch or found.harnesses, "capabilities": registered.capabilities,
                "usage": registered.usage, "statusline": found.statusline, "helper": registered.helpers,
                "events": registered.handlers, "service": registered.services}
        unused = sorted(point for point in found.extends if point in used and not used[point])
        if unused:
            notes.append(f"extends but registers nothing for: {', '.join(unused)}")
        for kind, references in (("panel", registered.panels), ("screen", registered.screens)):
            for key, reference in references.items():
                notes.append(f"{kind} {key} is {reference}, imported only by the dashboard")
    return {"directory": str(directory), "name": found.name, "version": found.version,
            "ok": not problems, "problems": problems, "notes": notes}


def cli_run(root=None, *, plugin_action="list", name=None, assignments=(), removals=(), prune=False, apply=False,
            recursive=False, directory=None, load=False, level=None, grant=None, install_packages=False, clear=False,
            extra=(), here=False, yes=False, off=False, json=False):
    secret_value = _read_secret(root, name, level) if (plugin_action == "secret" and not clear and name and level
                                                        and not extra) else None
    approved = None
    if plugin_action in ("enable", "packages") and not install_packages and not json and name:
        asked = _ask_packages(root, name, plugin_action)
        if asked is False:
            raise SystemExit(1)
        install_packages, approved = bool(asked), asked or None  # the yes is for the list shown, and only it
    if plugin_action == "enable" and grant is None and not json and name:
        grant = _ask_grant(root, name)
    if plugin_action in ("install", "update") and not yes and not json and not extra:
        asked = _ask_install(root, plugin_action, name, here)
        if asked is not None:
            return text(plugin_action, asked)
    if plugin_action == "prune" and not yes and not json:
        asked = _ask_prune(root, [word for word in (name, level, *extra) if word])
        if asked is not None:
            return text(plugin_action, asked)
    result = run(root, plugin_action=plugin_action, name=name, assignments=assignments, removals=removals, prune=prune,
                 apply=apply, recursive=recursive, directory=directory, load=load, level=level, grant=grant,
                 install_packages=install_packages, approved=approved, clear=clear, secret_value=secret_value,
                 extra=extra, here=here, yes=yes, off=off)
    if json:
        return result
    if plugin_action in ("install", "update", "prune") and result.get("needs_yes"):
        print(text(plugin_action, result))
        raise SystemExit(1)  # shown, not done: there was no terminal to ask on
    if plugin_action in ("check", "migrate", "host") and result.get("ok") is False:
        print(text(plugin_action, result))
        raise SystemExit(1)  # a failed check, or a migration that did not apply
    return text(plugin_action, result)


def _least(root, name):
    """The least access, recorded for a plugin that was turned on here before it was installed; None otherwise."""
    from ..plugins import config
    found = plugins.entry(root, name) if root is not None else None
    wanted = found.manifest.access if found is not None and found.manifest is not None else None
    if wanted is None or not plugins.unchosen(root, name, wanted.request, wanted.minimum):
        return None
    config.set_grant(root, name, wanted.minimum)
    return wanted.minimum


def _is_on(root, name):
    return root is not None and bool(getattr(plugins.entry(root, name), "on", False))


def _on_with(done):
    """What install says of a plugin that was turned on before, with the access it recorded for it if any; "" for one
    that isn't on."""
    name, level = done["name"], done["granted"]
    if level:
        return f"{name} is on here with {level} access. For more: mv2 plugins grant {name} LEVEL"
    return f"{name} is already on in this universe." if done["on"] else ""


def _installer(root, action, name, here, yes, shown=None, printed=False, grant=None):
    """install, update or remove (the person only). Install and update ask first: run() goes ahead only with
    `yes` (an update whose powers don't change needs none); cli_run asks on a terminal and passes `shown`."""
    if not name:
        raise ValueError(f"mv2 plugins {action} takes " + ("a git URL or a plugin's folder" if action == "install"
                                                          else "a plugin's name"))
    if action == "install" and name in plugins.submodules() and not Path(name).expanduser().is_dir():
        done = plugins.install(name)  # this checkout's own plugin submodule
        return {**done, "granted": _least(_selected(root), name), "on": _is_on(_selected(root), name)}
    selected = universe.resolve(root) if here else _selected(root)
    if action == "remove":
        return {"action": "remove", **plugins.remove_installed(name, selected, here)}
    if shown is None:
        if action == "install":
            shown = plugins.install_preview(name, selected, here)
        else:
            plugin, _, ref = name.partition("@")
            shown = plugins.update_preview(plugin, ref or None, selected, here)
    if action == "update" and shown["update"]["same"]:
        plugins.install_cancel(shown["key"], selected)
        return {"action": action, "preview": shown, "result": None}
    if (action == "install" or shown.get("ask")) and not yes:
        plugins.install_cancel(shown["key"], selected)
        return {"action": action, "preview": shown, "result": None, "needs_yes": True}
    done = plugins.install_confirm(shown["key"], selected, grant)
    return {"action": action, "preview": shown, "result": {**done, "on": _is_on(selected, done["name"])},
            "printed": printed}


def _prune(root, folders, yes, shown=None):
    """mv2 plugins prune (the person only): what it would remove, removed only with `yes` (cli_run asks on a
    terminal and passes the `shown` plan, so only what was shown is removed)."""
    from ..plugins import leftovers
    if plugins.from_agent(_selected(root)):
        raise ValueError("Only the person removes plugin records: ask them to run mv2 plugins prune"
                         + "".join(" " + shlex.quote(folder) for folder in folders))
    plan = shown if shown is not None else leftovers.find(folders)
    if leftovers.empty(plan):
        return {"action": "prune", "plan": plan, "result": None}
    if not yes:
        return {"action": "prune", "plan": plan, "result": None, "needs_yes": True}
    return {"action": "prune", "plan": plan, "result": leftovers.remove(plan)}


def _ask_prune(root, folders):
    """On a terminal, for a person: show what prune would remove and ask. The result (cli_run prints it), or None
    when there's nothing to ask here (no terminal, an agent): run() decides."""
    from ..plugins import leftovers
    if plugins.from_agent(_selected(root)) or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    plan = leftovers.find(folders)
    if leftovers.empty(plan):
        return {"action": "prune", "plan": plan, "result": None}
    print(prune_text(plan))
    try:
        answer = input("Remove them? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""  # no answer is a no
        print()
    if answer not in ("y", "yes"):
        print("Nothing removed.")
        raise SystemExit(1)
    return _prune(root, folders, True, plan)


def _count(number, one, many=None):
    return f"{number} {one if number == 1 else (many or one + 's')}"


def _listed(parts):
    """`parts` with a count above 0, as one phrase: "a, b and c"."""
    shown = [part for number, part in parts if number]
    return ", ".join(shown[:-1]) + (" and " if len(shown) > 1 else "") + shown[-1] if shown else ""


def _caches(plan, gone):
    return _listed([(len(plan["memos"]), _count(len(plan["memos"]), "fingerprint memo")),
                    (len(plan["copies"]), _count(len(plan["copies"]), "cached copy", "cached copies")),
                    (len(plan["environments"]), _count(len(plan["environments"]), "package scan")
                     + (" of a Python" if len(plan["environments"]) == 1 else " of Pythons")
                     + (gone if len(plan["environments"]) != 1 else gone.replace(" are ", " is ")))])


def prune_text(plan):
    """What prune would remove, for the person to say yes to: every trust pin by its folder, the rest counted."""
    lines = []
    if not leftovers_empty(plan):
        where = (" at or under " + ", ".join(_shown(folder) for folder in plan["folders"]) if plan["folders"]
                 else " that are gone")
        lines.append(f"mv2 keeps these records in {_shown(str(trust.user_directory()))} for plugin folders{where}:")
        if plan["pins"]:
            lines.append(f"  Trust for {_count(len(plan['pins']), 'plugin folder')}, which "
                         f"{'would' if len(plan['pins']) == 1 else 'would each'} need mv2 plugins trust again to run:")
            lines.extend(f"    {_shown(item['path'])}" + (" (gone)" if item["gone"] else "") for item in plan["pins"])
        caches = _caches(plan, " under them" if plan["folders"] else " that are gone")
        if caches:
            lines.append(f"  {'Also ' if plan['pins'] else ''}{caches}.")
        lines.append("  The plugin folders and their files, and every other plugin's records, stay as they are.")
    if plan["left"]:
        lines.append("Left as they are:")
        lines.extend(f"  {_shown(item['path'])}: {item['why']}" for item in plan["left"])
    return "\n".join(lines)


def leftovers_empty(plan):
    from ..plugins import leftovers
    return leftovers.empty(plan)


def _ask_install(root, action, name, here):
    """On a terminal, for a person: show what install or update would bring and ask when it must. The result
    (cli_run prints it), or None when there's nothing to ask here (no terminal, an agent): run() decides."""
    if not name or plugins.from_agent(_selected(root)) or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    if action == "install" and name in plugins.submodules() and not Path(name).expanduser().is_dir():
        return None
    selected = universe.resolve(root) if here else _selected(root)
    if action == "install":
        shown = plugins.install_preview(name, selected, here)
    else:
        plugin, _, ref = name.partition("@")
        shown = plugins.update_preview(plugin, ref or None, selected, here)
    if action == "update" and shown["update"]["same"]:
        return _installer(root, action, name, here, False, shown)
    print(preview_text(action, shown))
    if action == "update" and not shown.get("ask"):
        return _installer(root, action, name, here, True, shown, printed=True)
    try:
        answer = input(("Install it? " if action == "install" else "Update it? ") + "[y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""  # no answer is a no
        print()
    if answer not in ("y", "yes"):
        plugins.install_cancel(shown["key"], selected)
        print("Nothing installed." if action == "install" else "Nothing changed.")
        raise SystemExit(1)
    grant, wanted = None, shown["powers"]["access"]
    if action == "install" and plugins.unchosen(selected, shown["name"], wanted["request"], wanted["minimum"]):
        grant = _ask_level(shown["name"], wanted["request"], wanted["minimum"], wanted.get("why"))
        if grant is None:
            plugins.set_enabled(selected, shown["name"], False)
            print(f'{shown["name"]} is off here now.')
    return _installer(root, action, name, here, True, shown, printed=True, grant=grant)


def _short(commit):
    return commit[:12] if commit else "no commit"


def _shown(value):
    """Text from a plugin's source, with control characters written out, so it can't redraw the question."""
    from ..plugins import installer
    return installer.visible(value)


def _from(shown):
    follows = {"tag": f'tag {shown["ref"]}', "branch": f'branch {shown["branch"]}', "commit": "a pinned commit",
               "default": f'the default branch{" " + shown["branch"] if shown.get("branch") else ""}'}
    return (f'{_shown(shown["source"])} at {_short(shown["commit"])} ({_shown(follows.get(shown["follows"], ""))})'
            if shown["kind"] == "git" else f'the folder {_shown(shown["source"])}')


def _powers_lines(powers):
    access = powers["access"]
    lines = [f'  access       asks for {_shown(access["request"])}, works with at least {_shown(access["minimum"])}']
    for key, label in (("permissions", "permissions"), ("extends", "extends")):
        if powers[key]:
            lines.append(f'  {label:<12} {_shown(", ".join(powers[key]))}')
    for family, entries in (powers["harnesses"] or {}).items():
        for entry in entries:  # what it adds to that harness's launches, in full
            bounds = " ".join(f'{side} {".".join(map(str, entry[key]))}' for side, key in
                              (("from", "min_version"), ("up to", "max_version")) if entry.get(key))
            what = (entry.get("path") or ", ".join(f"{key}={value}" for key, value in sorted(entry["fields"].items()))
                    or "an entry")
            lines.append(f'  launches     {family}: {_shown(what)}' + (f" ({_shown(bounds)})" if bounds else "")
                         + ("" if entry.get("needs_bridge", True) else ", without the bridge"))
    if powers["packages"]:
        lines.append(f'  packages     {_shown(", ".join(powers["packages"]))} (installed later, when you say yes to '
                     f'them)')
    return lines


def preview_text(action, shown):
    """What install or update would bring, for the person to judge before saying yes."""
    title = _shown(f'{shown["name"]} {shown["version"] or ""}'.rstrip())
    if action == "install":
        lines = [title + (f': {_shown(shown["description"])}' if shown["description"] else ""),
                 f'  from         {_from(shown)}',
                 f'  into         {shown["target"]} '
                 + ("(personal: any universe can turn it on)" if shown["placement"] == "personal"
                    else "(this universe only)"),
                 *_powers_lines(shown["powers"])]
    else:
        update, before = shown["update"], shown["update"]["from"]
        lines = [f'Update {shown["name"]} from {_shown(before["version"] or "?")} ({_short(before["commit"])}) to '
                 f'{_shown(shown["version"] or "?")} ({_short(shown["commit"])}), from {_from(shown)}']
        if update["edited"]:
            lines.append("  Its installed files were changed since it was installed: this puts back what the source "
                         "has, and asks, since what runs now may differ from what was installed.")
        if update["changes"]:
            lines.append(f'  {len(update["changes"])} new {"commit" if len(update["changes"]) == 1 else "commits"}:')
            lines.extend(f"    {_shown(line)}" for line in update["changes"][:10])
            if len(update["changes"]) > 10:
                lines.append(f'    and {len(update["changes"]) - 10} more')
        elif update["changes"] is not None and shown["commit"] != before["commit"]:
            lines.append("  Not a descendant of the installed commit (another branch, or history rewritten).")
        if update["powers_changed"]:
            lines.append(f'  What it can do changes ({", ".join(update["powers_changed"])}); now:')
            lines.extend(_powers_lines(shown["powers"]))
    runs = shown["runs"]
    python = runs["python"]
    lines.append(f'  runs         {len(python)} Python {"file" if len(python) == 1 else "files"}'
                 + (f': {_shown(", ".join(python[:8]))}' + (f" and {len(python) - 8} more" if len(python) > 8 else "")
                    if python else "")
                 + ("; Claude hooks in claude/" if runs["claude"] else ""))
    if runs["compiled"]:
        lines.append(f'  !            compiled files nobody can read: {_shown(", ".join(runs["compiled"]))}')
    if action == "install":
        if shown.get("on_here"):
            lines.append(f'! This universe\'s plugins.json still turns {shown["name"]} on, from before: it runs here '
                         f'as soon as it\'s installed. With no access granted before, it gets the level you choose, or '
                         f'the least it can work with when nobody can be asked.')
        lines.append("It runs in each universe where it's turned on, with your own permissions. Install it only if "
                     "you trust its source.")
    return "\n".join(lines)


def _selected(root):
    """The universe these words name, for the person-only checks; None when there is none to find."""
    try:
        return universe.resolve(root)
    except (OSError, ValueError, RuntimeError):
        return None


def _read_secret(root, name, key):
    """The value, from a hidden prompt on a terminal or else stdin (one trailing newline dropped); never echoed."""
    if plugins.from_agent(_selected(root)):
        return None  # run() refuses it, naming who can
    if sys.stdin.isatty():
        import getpass
        try:
            label = next((item["label"] for item in plugins.secrets_view(universe.resolve(root), name)
                          if item["key"] == key), key)
        except plugins.PluginError:
            label = key
        import warnings
        try:
            # getpass falls back to reading with the typing shown when it can't hide it, warning first: that
            # warning is turned into a refusal, before anything is read.
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                return getpass.getpass(f"{name}'s {label} (typing is hidden): ") or None
        except getpass.GetPassWarning:
            raise ValueError(f"This terminal can't hide what you type, so nothing was read. Pipe the value in "
                             f"instead: some-command | mv2 plugins secret {name} {key}") from None
        except (EOFError, KeyboardInterrupt):
            print()
            return None
    value = sys.stdin.read()
    return value[:-1] if value.endswith("\n") else value or None


def _ask_packages(root, name, action):
    """On a terminal, for a person, when plugin `name` needs packages that aren't installed: list them and ask.
    The shown list's folder name (yes: install exactly that list), False (they said no: nothing done), or None
    (nothing to ask: no terminal, an agent, none needed)."""
    if plugins.from_agent(_selected(root)) or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    try:
        packages = plugins.packages_state(universe.resolve(root), name)
    except plugins.PluginError:
        return None
    if not packages or packages["installed"] or packages["problem"] and not packages["folder"]:
        return None
    print(packages_prompt(name, packages))
    try:
        answer = input("Install them? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""  # no answer is a no
        print()
    if answer in ("y", "yes"):
        return Path(packages["folder"]).name
    print(f"Nothing installed{'; ' + name + ' stays off' if action == 'enable' else ''}.")
    return False


def packages_prompt(name, packages):
    """The person's view of what installing a plugin's packages means, before they say yes."""
    one = len(packages["packages"]) == 1
    return "\n".join([f"{name} needs {len(packages['packages'])} Python {'package' if one else 'packages'}, "
                      f"{'pinned' if one else 'each pinned'} to one version and hashed:",
                      *(f"  {line}" for line in packages["packages"]),
                      f"They go in a folder of {name}'s own ({packages['folder']}), never into mv2's environment.",
                      f"Installing runs none of their code, but {name} imports them: their code then runs inside mv2 "
                      f"with {name}'s own trust. Say yes only if you trust {name} and these packages."])


def _ask_grant(root, name):
    """On a terminal, for a person: the level to grant, asked from the plugin's request down to its minimum. Granting
    none of them leaves it off (PluginError). None (no terminal, an agent, or nothing to choose): run() decides."""
    if plugins.from_agent(_selected(root)) or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    found = plugins.entry(universe.resolve(root), name)
    if found.manifest is None:
        return None
    wanted = found.manifest.access
    if wanted.request == wanted.minimum:
        return None
    level = _ask_level(name, wanted.request, wanted.minimum, wanted.why)
    if level is None:
        raise plugins.not_granted(found)
    return level


def _ask_level(name, request, minimum, why=None):
    """The level a person picks on a terminal, from `request` down to `minimum`; None when they grant none of them."""
    choices = list(reversed(levels.LEVELS[levels.rank(minimum):levels.rank(request) + 1]))
    print(f"{name} {levels.ASKS[request]} (it asks for {request}; it can work with {minimum})."
          + (f" {why}" if why else ""))
    for number, choice in enumerate(choices, 1):
        print(f"  {number}. {choice}: {levels.MEANING[choice]}")
    print("  n. none: it stays off")
    while True:
        try:
            answer = input(f"Grant which level here? [1-{len(choices)} or n, Enter for {choices[0]}] ").strip().lower()
        except EOFError:
            answer = "n"
        if not answer:
            return choices[0]
        if answer in ("n", "no", "none"):
            return None
        if answer in choices:
            return answer
        if answer.isdigit() and 1 <= int(answer) <= len(choices):
            return choices[int(answer) - 1]
        print(f"Type a number from 1 to {len(choices)}, a level ({', '.join(choices)}), or n.")


def _permission_lines(result):
    """What a plugin may do here: what its access allows, then what that level holds back; what it asks for while
    it is off, where it has no access."""
    access = result.get("access") or {}
    if access.get("allowed") is None:
        return ["It asks to:", *(f"- {text}" for text in result["permissions"])]
    lines = ["It can:", *(f"- {text}" for text in access["allowed"])] if access["allowed"] else []
    if access.get("held_back"):
        lines.append(f'Held back by its {access["level"]} access ({access["raise"]}):')
        lines.extend(f'- {item["text"]} (needs {item["needs"]})' for item in access["held_back"])
    if access.get("answering") is False:  # act carries it from 1.25, once a person allows it here
        answering = f'- {manifests.permission_text("prompts.answer")}'
        lines = [line for line in lines if line != answering]
        lines += [f"Its act doesn't cover answering agents' prompts yet (mv2 plugins grant {result['name']} act):",
                  answering]
    return lines


def _access_line(access):
    level, request, minimum = access.get("level"), access["request"], access["minimum"]
    asks = f"it asks for {request}" + (f", at least {minimum}" if minimum != request else ", and needs it")
    if level is None:
        return f"Access: {asks}; it has none while it is off."
    line = f"Access here: {level} ({asks})"
    caps = {item["by"]: item["level"] for item in access.get("limited_by") or []}
    if "MV2_EFFECTS" in caps:
        line += f"; MV2_EFFECTS caps every plugin in this process at {caps['MV2_EFFECTS']}"
    if "access_ceiling" in caps:
        line += f"; this universe's access_ceiling allows at most {caps['access_ceiling']}"
    return line + "."


def _state(item):
    if item["state"] in ("on", "loaded"):
        return "on"
    if item["state"] == "off":
        return "off"
    return item["state"]


def text(action, result):
    if action == "prune":
        plan, done = result["plan"], result["result"]
        if done is None and leftovers_empty(plan):
            where = (" at or under " + ", ".join(_shown(folder) for folder in plan["folders"]) if plan["folders"]
                     else " for plugin folders that are gone")
            return "\n".join([f"No plugin records to remove{where}.",
                               *(f"Left as it is: {_shown(item['path'])}: {item['why']}" for item in plan["left"])])
        if done is None:
            return prune_text(plan) + ("\nNothing removed: no terminal to ask on. Run it again with --yes to go ahead."
                                       if result.get("needs_yes") else "")
        removed = _listed([(len(done["pins"]), _count(len(done["pins"]), "trust pin")),
                           (len(done["memos"]), _count(len(done["memos"]), "fingerprint memo")),
                           (len(done["copies"]), _count(len(done["copies"]), "cached copy", "cached copies")),
                           (len(done["environments"]), _count(len(done["environments"]), "package scan"))])
        lines = [f"Removed {removed}." if removed else "Nothing removed: each record had changed since it was listed."]
        left = [*(item for item in plan["left"]), *done["left"]]
        if left:
            lines.append("Left as they are:")
            lines.extend(f"  {_shown(item['path'])}: {item['why']}" for item in left)
        return "\n".join(lines)
    if action == "require":
        name, here = result["name"], ", ".join(result["effective"])
        lines = [f"{name} is required in {result['universe']}: no agent starts here, or in a universe below, without "
                 f"it. Agents that are running keep running." if result["on"] else
                 f"{name} is no longer required by {result['universe']}."]
        if result["problem"]:
            lines.append(f"! {result['problem']}")
        elif not result["on"] and name in result["effective"]:
            lines.append("A universe above still requires it, so it is still required here.")
        lines.append(f"Required here now: {here or 'nothing'}.")
        return "\n".join(lines)
    if action == "list":
        rows = result["plugins"]
        if not rows:
            return "No plugins found. See docs/use/plugins.md to install one, or docs/develop/plugins.md to write one."
        width = max(len(item["name"]) for item in rows)
        lines = []
        for item in rows:
            line = f'{item["name"]:{width}}  {_state(item):11}  {item["source"] or "-":8}  {item["version"] or "-":8}  {item["description"]}'
            lines.append(line.rstrip())
            if item.get("required"):
                lines.append("  required: no agent here starts without it")
            if (item.get("access") or {}).get("answering") is False:
                lines.append(f"  its act doesn't cover answering agents' prompts yet: "
                             f"mv2 plugins grant {item['name']} act")
            for override in item.get("overrides", []):
                lines.append(f'  overrides the {override["source"]} {item["name"]} ({override["directory"]})')
            lines += [f'  {shadow["directory"]} is a link to {shadow["leads"]}, which nobody trusted, so it isn\'t used'
                      for shadow in item["shadowed"] if "leads" in shadow]
            if item["problem"]:
                lines.append(f"  ! {item['problem']}")
            for error in item["errors"][-3:]:
                lines.append(f"  ! {error}")
        reported = {item["problem"] for item in rows} | {error for item in rows for error in item["errors"][-3:]}
        lines.extend(f"! {problem}" for problem in result["problems"] if problem not in reported)
        return "\n".join(lines)
    if action == "info":
        lines = [f'{result["name"]} {result["version"] or ""}'.rstrip() + (f': {result["description"]}' if result["description"] else ""),
                 f'{_state(result)} here; {result["source"]} plugin at {result["directory"]}']
        for override in result.get("overrides", []):
            lines.append(f'It overrides the {override["source"]} {result["name"]} at {override["directory"]}.')
        if result.get("install"):
            placed = result["install"]
            lines.append(f'Installed by mv2 plugins install from {placed["source"]}'
                         + (f' at {_short(placed["commit"])}' if placed.get("commit") else "")
                         + f'; updated {placed["updated_at"]}.')
        if result["problem"]:
            lines.append(f'! {result["problem"]}')
        if result.get("access"):
            lines.append(_access_line(result["access"]))
            if result["access"].get("why"):
                lines.append(f'Why: {result["access"]["why"]}')
        if result["permissions"]:
            lines.extend(_permission_lines(result))
            lines.append("Plugins run with your own permissions: these limits guard against mistakes, not a sandbox.")
        runs = result.get("runs")
        if runs is not None:
            failed = ", ".join(f"{kind} {count}" for kind, count in sorted(runs["outcomes"].items()) if kind != "ok")
            lines.append(f'Runs in the last day: {runs["runs"]}' + (f' ({runs["failed"]} failed: {failed})' if failed else "")
                         + f', ${runs["cost_usd"]:.4f}.')
        for command, help_text in result["commands"].items():
            lines.append(f"Command: mv2 {command}: {help_text}")
        if result["settings"]:
            settings = result["settings"]
            lines.append(f'Settings: {settings["path"]} ({settings["source"]})'
                         + (f'; cannot be used: {settings["problem"]}' if settings["problem"] else ""))
            lines.extend(f"  Note: {note}" for note in settings.get("notes") or ())
        for shadow in result["shadowed"]:
            lines.append(f'Shadows its {shadow["source"]} copy at {shadow["directory"]}')
        lines.extend(f"Recent error: {error}" for error in result["errors"])
        return "\n".join(lines)
    if action in ("enable", "disable"):
        if "forgotten" in result:
            return (f'Forgot {result["name"]} in {result["universe"]}: plugins.json no longer turns it on or grants it '
                    f'anything.' if result["forgotten"] else f'{result["name"]} is not here, and plugins.json names '
                    f'it nowhere.')
        if not result["on"]:
            return f'Turned {result["name"]} off in {result["universe"]}.'
        access = result.get("access") or {}
        lines = [f'Turned {result["name"]} on in {result["universe"]}.']
        if access.get("level"):
            lines[0] = (f'Turned {result["name"]} on in {result["universe"]}, with {access["level"]} access: '
                        f'it {levels.MEANING[access["level"]]}.')
            if access["level"] != access["request"]:
                hint = access.get("raise") or f'a person can grant more with: mv2 plugins grant {result["name"]} {access["request"]}'
                lines.append(f'It asks for {access["request"]}. {hint[0].upper()}{hint[1:]}'
                             + (" (no terminal asked, so it has its minimum)" if result.get("defaulted") else ""))
        if result["permissions"]:
            lines.extend(_permission_lines(result))
        if result.get("packages_installed"):
            done = result["packages_installed"]
            lines.append(f"Installed its Python packages in {done['folder']}"
                         + (f"; left out, as mv2 has them: {', '.join(done['skipped'])}." if done["skipped"] else "."))
        lines.extend(f"Installed its default settings: {path}" for path in result["installed"])
        if result["problem"]:
            lines.append(f'! {result["problem"]}')
        if result.get("needs_host") and not result.get("host_running"):
            lines.append("It runs in the plugin host, which is not running: start it with mv2 plugins host start "
                         "(the dashboard starts it too).")
        lines.append("Agents launched from now on use it; restart running agents to use it there.")
        return "\n".join(lines)
    if action == "grant":
        level = result.get("level")
        return (f'Granted {result["name"]} {result["granted"]} access in {result["universe"]}'
                + (f'; it has {level} here now.' if level and level != result["granted"]
                   else "." if level else "; it has none while it is off.")
                + " Agents launched from now on use it; restart running agents to use it there."
                + (f' Its act doesn\'t cover answering agents\' prompts: only a person allows that, with mv2 plugins '
                   f'grant {result["name"]} act.' if (result.get("access") or {}).get("answering") is False else ""))
    if action == "secrets":
        if not result["secrets"]:
            return f"{result['name']} declares no secrets."
        return "\n".join([f"{result['name']}'s secrets in {result['universe']}:",
                          *(f"  {item['key']} ({item['label']}"
                            + (", required" if item["required"] else "") + "): "
                            + ("set" + (f", from {item['from']}" if item.get("inherited") else "") if item["set"]
                               else "not set")
                            for item in result["secrets"])])
    if action == "secret":
        if "cleared" in result:
            if not result["cleared"]:
                return f"{result['name']}'s {result['key']} wasn't set in {result['universe']}; nothing cleared."
            still = next((item for item in result["secrets"] if item["key"] == result["key"]), None)
            return (f"Cleared {result['name']}'s {result['key']} in {result['universe']}."
                    + (f" {still['from']}'s is used now." if still and still["set"] else ""))
        from ..plugins import secrets
        chosen = os.environ.get(secrets.STORE) == "file"
        where = ("the system keychain" if result["store"] == "keychain"
                 else f"a file only you can read ({secrets.STORE}=file)" if chosen
                 else "a file only you can read (no keychain here)")
        return f"Set {result['name']}'s {result['key']} in {result['universe']}, kept in {where}."
    if action == "packages":
        packages, name = result["packages"], result["name"]
        if packages is None:
            return f"{name} declares no Python packages."
        if packages["problem"] and not packages["folder"]:
            return f"! {packages['problem']}"
        lines = [f"{name}'s Python packages, in {packages['folder']}:", *(f"  {line}" for line in packages["packages"])]
        done = result.get("install")
        if done:
            lines.append("Installed." + (f" Left out, as mv2 has them: {', '.join(done['skipped'])}." if done["skipped"]
                                         else ""))
        elif packages["installed"]:
            lines.append("Installed.")
        else:
            lines.append(f"Not installed. To install them: mv2 plugins packages {name} --install-packages "
                         f"(or answer the question on a terminal).")
        return "\n".join(lines)
    if action == "settings":
        lines = [f'{result["name"]} settings: {result["path"]}']
        if result["changed"]:
            lines.append(f'Changed: {", ".join(result["changed"])}')
        if result["problem"]:
            lines.append(f'! Cannot be used, so the plugin is off here until fixed: {result["problem"]}')
        lines.extend(f"Note: {note}" for note in result.get("notes") or ())
        if result.get("unchecked"):
            lines.append(f'! {result["name"]}\'s own settings check did not run ({result["unchecked"]}): '
                         'only its schema was checked.')
        lines.append(json.dumps(result["values"], indent=2, ensure_ascii=False))
        return "\n".join(lines)
    if action == "trust":
        whose = result["name"] if result.get("everywhere") else f'this universe\'s copy of {result["name"]}'
        text = (f'Trusted {whose} ({result["directory"]}) at its current content '
                f'({result["fingerprint"][:19]}…). Any change needs trust again.'
                + (" This counts in every universe that uses this folder." if result.get("everywhere") else "")
                + "".join(f' It now overrides the {source} {result["name"]}.' for source in result.get("overrides", [])))
        if result.get("unreadable"):
            text += ("\n! It ships code you cannot read as source, which runs with your permissions: "
                     + ", ".join(result["unreadable"]) + ". Trust it only if you trust where these came from.")
        return text
    if action == "untrust":
        return f'{result["name"]} is no longer trusted.' if result["forgotten"] else f'{result["name"]} was not trusted.'
    if action == "install" and "action" not in result:  # a checkout submodule
        if not result["installed"]:
            return f'Fetched {result["path"]}, but it holds no plugin.json.'
        return (f'Installed {result["name"]} at {result["path"]}. '
                + (_on_with(result) or f'Turn it on with mv2 plugins enable {result["name"]}.'))
    if action == "remove":
        lines = [f'Removed {result["name"]} from {result["removed"]}.']
        if result["left"]:
            lines.append("Left as they are:")
            lines.extend(f'  {item["what"]}: {item["clear"]}' for item in result["left"])
        return "\n".join(lines)
    if action in ("install", "update"):
        shown, done = result["preview"], result["result"]
        if done is None and action == "update" and shown["update"]["same"]:
            return f'{shown["name"]} is up to date ({_short(shown["commit"])}).'
        if done is None:
            return "\n".join([preview_text(action, shown),
                              f"Nothing {'installed' if action == 'install' else 'changed'}: no terminal to ask on. "
                              f"Run it again with --yes to go ahead."])
        name = done["name"]
        # What it is was shown before the question on a terminal; with --yes, or with no question, it is shown now.
        lines = [] if result.get("printed") else [preview_text(action, shown)]
        lines.append(_shown(f'Installed {name} {done["version"] or ""}'.rstrip()) + f' in {done["target"]}.'
                     if action == "install" else
                     f'Updated {name} to {_shown(done["version"] or "?")} ({_short(done["commit"])}).')
        if action == "install":
            lines.append(_on_with(done) or f"Turn it on in a universe with: mv2 plugins enable {name}")
        if done["packages"]:
            lines.append(f'It needs {len(done["packages"])} Python '
                         f'{"package" if len(done["packages"]) == 1 else "packages"}: mv2 plugins enable {name} asks '
                         f'to install them, or run mv2 plugins packages {name}.')
        return "\n".join(lines)
    if action == "new":
        return "\n".join([f'Created {result["name"]} at {result["directory"]}.',
                          f'Use it here while you work on it: export MV2_PLUGIN_PATH={result["directory"]}',
                          f'Then: mv2 plugins check {result["directory"]}, mv2 plugins enable {result["name"]}, and its tests:',
                          f'  python -m unittest discover -s {Path(result["directory"]) / "tests"}'])
    if action == "migrate":
        waiting = [f'! {plugins.not_installed_message(item["plugin"], item["file"])}'
                   + ("" if item["universe"] == result["universe"] else f' (in {item["universe"]})')
                   for item in result.get("not_installed", [])]
        restarted = result.get("host") or {}
        if restarted:
            waiting.append({"restarted": "Restarted the plugin host: it ran the code from before.",
                            "restarting": f'The plugin host {restarted.get("reason")}.',
                            "other": f'Left the plugin host alone: {restarted.get("reason")}.',
                            "failed": f'! Could not restart the plugin host: {restarted.get("reason")}',
                            "would_restart": "Would restart the plugin host: it runs the code from before an update."}
                           [restarted["state"]])
        steps = result.get("update_steps") or {}
        if any(steps.get(state) for state in ("done", "failed", "unfinished")):
            counts = [f'{steps[state]} {label}' for state, label in
                      (("done", "done"), ("failed", "failed"), ("unfinished", "didn't finish")) if steps.get(state)]
            rest = "; mv2 doctor names the rest." if steps.get("failed") or steps.get("unfinished") else "."
            waiting.append("Ran plugin update steps: " + ", ".join(counts) + rest)
        if not result["planned"]:
            if restarted.get("state") == "would_restart":
                waiting.append("Run with --apply to restart it.")
            return "\n".join(waiting) if waiting else "Nothing to migrate."
        lines = list(waiting)
        applied = {(item["plugin"], item["universe"]) for item in result["applied"]}
        for item in result["planned"]:
            what = (f'{item["from"]} -> {item["to"]}' if item["kind"] == "legacy"
                    else f'{item["to"]} from settings version {item["version"]}')
            if (item["plugin"], item["universe"]) in applied:
                lines.append(f'Migrated {item["plugin"]}: {what}')
            elif item.get("problem"):
                lines.append(f'! {item["plugin"]}: {what}: {item["problem"]}')
            else:
                lines.append(f'Would migrate {item["plugin"]}: {what}')
        if not result["apply"] and any(not item.get("problem") for item in result["planned"]):
            lines.append("Run with --apply to make these changes; old files go to the universe's trash.")
        return "\n".join(lines)
    if action == "host" and result["action"] == "restart":
        return {"restarted": "Restarted the plugin host on this mv2's code.",
                "restarting": f'The plugin host {result.get("reason")}.',
                "not_running": "The plugin host is not running: start it with mv2 plugins host start.",
                "other": f'Left the plugin host alone: {result.get("reason")}.',
                "skipped": f'Left the plugin host alone: {result.get("reason")}.',
                "failed": f'! Could not restart the plugin host: {result.get("reason")}'}[result["state"]]
    if action == "host":
        state = "running" if result["running"] else "not running"
        lines = [f'The plugin host for {result["universe"]} is {state}' + (f' (pid {result["pid"]}).' if result["running"] and result.get("pid") else ".")]
        if result.get("problem"):
            lines.append(f'! {result["problem"]}; the host rewrites it when it starts.')
        if result.get("refused"):
            lines.append(f'! Not stopped: {result["refused"]}.')
        if result.get("stale"):
            lines.append("! It runs the code from before an update: run mv2 plugins host restart to restart it on "
                         "this code.")
        if result.get("other_source"):
            lines.append(f'It runs the mv2 in {result["other_source"]}, not this one.')
        if result.get("needed"):
            lines.append(f'Plugins that need it: {", ".join(result["needed"])}.')
        elif result["action"] in ("start", "status"):
            lines.append("No plugin that is on here needs it (none has event handlers or services).")
        for worker, info in (result.get("workers") or {}).items():
            lines.append(f'- {worker}: {info["state"]}' + (f', restarted {info["restarts"]} times' if info.get("restarts") else ""))
        for worker, reason in (result.get("stopped") or {}).items():
            lines.append(f"! {worker}: {reason}")
        return "\n".join(lines)
    if action == "events":
        if not result["segments"]:
            return f'No event journal in {result["universe"]}: no plugin on here subscribes to events.'
        lines = [f'{result["segments"]} segments, {result["bytes"] / 1024:.0f} KiB, kept {result["retain_days"]:g} days '
                 f'and at most {result["max_mb"]:g} MiB; newest event {result["newest_seq"]}.']
        if result["oldest"]:
            lines.append(f'Oldest kept: {result["oldest"]["seq"]} at {result["oldest"]["at"]}.')
        lines.extend(f"Cursor {name}: {seq}" for name, seq in result["cursors"].items())
        if result["pruned"]:
            lines.append(f'Pruned {len(result["pruned"])} segments.')
        return "\n".join(lines)
    if action == "check":
        unchecked = any(note.startswith("its code was not imported") for note in result["notes"])
        lines = [f'{result.get("name", result["directory"])}: ' + (
            "manifest and settings look right; its code was not checked." if result["ok"] and unchecked
            else "ready." if result["ok"] else "not usable.")]
        lines.extend(f"! {problem}" for problem in result["problems"])
        lines.extend(f"Note: {note}" for note in result["notes"])
        return "\n".join(lines)
    return json.dumps(result, indent=2)


if __name__ == "__main__":
    from ._common import main
    main(configure, run)
