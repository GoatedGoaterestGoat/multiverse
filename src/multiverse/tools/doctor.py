"""Check local definitions and report uncertain agent state."""
import sys
from collections import Counter
from pathlib import Path

from ..runtime import lifecycle, model_choices
from ..runtime.run_environment import launch as launch_environment
from .. import harnesses, universe
from ..store import missing_records
from ..universe import agents, catalog
from ..universe.mailbox import inbox_problem

def configure(parser):
    parser.add_argument("--json", action="store_true", help="Print the full result as JSON")


def one_line(text):
    return " | ".join(line.strip() for line in str(text).splitlines() if line.strip()).rstrip(".")


def _orphan_advice(directory, ambiguous):
    """A diagnostic identity conflict must not suggest an unusable or misleading remove command."""
    if not ambiguous:
        return f"remove it with mv2 remove {directory.name}"
    return ("its recovery address is ambiguous or unavailable; inspect or move aside this exact folder by its full path, "
            "not an agent ID prefix")


def check(root, notes=None):
    """Each problem twice: as recorded (what --json and callers get) and as a sentence."""
    found = []
    scopes = list(universe.tree(root))
    directories = []
    for scope in scopes:
        try:
            directories.extend(path.parent for path in agents.record_paths(scope))
        except OSError:
            pass  # The normal per-scope listing reports unreadable agent directories below.
    observed_missing = missing_records(lifecycle.observation_paths(directories), observed=True)
    for scope in scopes:
        try:
            if not universe.workspace(scope).is_dir():
                found.append((f"Missing workspace: {scope}", f"The workspace of {scope} does not exist."))
            entries = catalog.catalog(scope, on_error=lambda error: found.append((str(error), str(error))))
            for entry in entries:
                if entry['kind'] == 'harnesses' and not entry.get('plugin'):
                    try:
                        adapter = harnesses.load(scope, entry['name'])
                        model_choices.validate_settings(scope, adapter, environment=launch_environment(adapter))
                    except (OSError, ValueError, TypeError) as error:
                        problem = str(error)
                        found.append((problem, problem))
            listed = lifecycle.listing_records(scope, observed_missing=observed_missing)
            addresses = Counter(item.get('id', directory.name) for directory, item in listed)
            # Damaged rows use the physical folder as their ID. Unless properties are known missing,
            # they may hide another stored ID; avoid claiming an unambiguous removal address.
            unknown_addresses = any(item.get('damaged') and item['damaged'].get('recover') != 'remove'
                                    for _, item in listed)
            for directory, item in listed:
                damage = item.get('damaged')
                if damage:
                    try:
                        orphan = agents.orphaned(directory)
                    except OSError:
                        orphan = False  # Keep the named unreadable-record diagnostic.
                    problem = (f"{scope}: {item['name']}: leftover folder {directory}; no core records remain; "
                               f"{_orphan_advice(directory, unknown_addresses or addresses[directory.name] > 1)}" if orphan else
                               f"{scope}: {item['name']}: {damage['file']}: {damage['reason']}")
                    found.append((problem, problem))
                    continue  # No inbox or process action on damaged records.
                workdir = item.get('workspace')
                if isinstance(workdir, str) and workdir and not Path(workdir).is_dir():
                    problem = f"{item['name']}: missing workspace folder: {workdir}"
                    found.append((problem, problem))
                runtime = item.get("runtime", {})
                for field in ('restart_required', 'delivery_problem'):
                    if issue := item.get(field):
                        problem = f"{item['name']}: {issue}"
                        found.append((problem, problem))
                failed = bool(item.get("launch_error")) or (runtime.get("state") == "failed" and runtime.get("exit_code") not in (-15, 143))
                recovery = runtime.get('auto_recovery') or {}
                connection_error = item.get('connection_error')
                preparing = runtime.get('preparing') is True and runtime.get('state') == 'starting'
                if ((item["live"] == "unknown" and not preparing) or failed or connection_error
                        or recovery.get('state') in ('failed', 'skipped')):
                    reason = (runtime.get('native_refusal') or {}).get('message') or connection_error or item.get("reason") or recovery.get('reason') or runtime.get("error", "Launch failed")
                    found.append((f'{item["name"]}: {reason}', f"{item['name']}'s " +
                                  ("last launch failed: " if failed else "connection was lost: " if connection_error
                                   else "automatic reconnect failed: " if recovery.get('state') in ('failed', 'skipped')
                                   else "state is unknown: ") + one_line(reason) + "."))
                elif item.get('recovery_note') and notes is not None:
                    notes.append(f"{item['name']} reconnected automatically.")
                if problem := inbox_problem(directory, observed_missing=observed_missing):
                    found.append((f"{scope}: {item['name']}: {problem}", f"{scope}: {item['name']}: {problem}"))
        except (OSError, ValueError, KeyError) as error:
            found.append((f"{scope}: {error}", f"{scope}: {error}"))
        from ..runtime.runs import leftovers
        found.extend((problem, problem) for problem in leftovers(scope))
        found.extend((problem, problem) for problem in _plugins(scope))
        if notes is not None:
            notes.extend(_plugin_notes(scope))
    found.extend((problem, problem) for problem in _plugin_host(root))
    return found


def run(root=None, json=False):  # `json`: presentation only
    root = universe.resolve(root)
    notes = []
    problems = [recorded for recorded, _ in check(root, notes)]
    return {"ok": not problems, "problems": problems, "scope": str(root), **({'notes': notes} if notes else {})}


def sentences(found):
    """`No problems.`, `1 problem: ...`, or a short list."""
    texts = [text if text.endswith((".", "!", "?")) else text + "." for _, text in found]
    if not texts:
        return "No problems."
    if len(texts) == 1:
        return f"1 problem: {texts[0]}"
    return f"{len(texts)} problems:\n" + "\n".join(f"- {text}" for text in texts)


def cli_run(root=None, *, json=False):
    if json:
        return run(root)
    notes = []
    found = check(universe.resolve(root), notes)
    print(sentences(found))
    for note in notes:
        print('Note: ' + note)
    if found:
        sys.exit(1)


def _plugins(scope):
    """Plugins that are on here but not working, then what the plugins' own checks find, each prefixed "plugin"."""
    try:
        from .. import plugins
        from ..cli import RESERVED
        from ..plugins import api
        found = plugins.problems(scope, RESERVED)
        found += plugins.doctor(scope, lambda loaded: api.Universe(scope, api.Plugin(loaded)))
    except Exception as error:  # the rest of doctor must still run
        found = [f"the plugins could not be checked: {type(error).__name__}: {error}"]
    return [f"Plugin {problem}" if not problem.startswith("plugins.json") else problem for problem in found]


def _plugin_host(root):
    """The plugin host of the tree `root` is in, when it runs this mv2's code from before an update, as
    mv2 plugins host says: its workers keep the old code, and work this code stages for it can wait until it
    restarts. Once per check, since a tree has one host."""
    try:
        from ..plugins import host
        if host.older(root):
            return ["The plugin host runs the code from before an update: run mv2 plugins host restart to restart "
                    "it on this mv2's code"]
    except Exception:  # the rest of doctor must still run
        pass
    return []


def _plugin_notes(scope):
    """What doctor says about plugins without counting it a problem (a known optional plugin not installed)."""
    try:
        from .. import plugins
        return [f"Plugin {note}" for note in plugins.notes(scope)]
    except Exception:  # a note is never worth failing doctor over
        return []


if __name__ == "__main__":
    from ._common import main
    main(configure, run)
