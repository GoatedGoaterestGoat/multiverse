"""Check local definitions and report uncertain agent state."""
import shlex
import sys
from collections import Counter, defaultdict
from pathlib import Path

from ..harnesses.launch_config import validation_environment
from ..harnesses.types import LaunchCheck, SessionHandle
from ..runtime import lifecycle, model_choices, native
from ..runtime.run_environment import launch as launch_environment
from .. import harnesses, universe
from ..store import missing_records
from ..universe import agents, catalog, templates
from ..universe import storage as storage_records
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


def _with_refresh_hint(root, scope, problem, plans):
    """Append a refresh hint to `problem` only when `mv2 refresh --apply` would really update a file it names."""
    if scope not in plans:
        try:
            plans[scope] = templates.refresh_plan(scope)
        except Exception:
            plans[scope] = None
    plan = plans[scope]
    if plan is None:
        return problem
    files = templates.refresh_fixes(scope, problem, plan=plan)
    if not files:
        return problem
    cmd = "mv2 refresh --apply" if Path(scope) == Path(root) else f"mv2 -u {shlex.quote(str(scope))} refresh --apply"
    return f"{problem.rstrip('.')}; {cmd} updates {templates.join_paths(files)} from the template"


def check(root, notes=None):
    """Each problem twice: as recorded (what --json and callers get) and as a sentence."""
    found = []
    delivery_advice = []
    scopes = list(universe.tree(root))
    directories = []
    for scope in scopes:
        try:
            directories.extend(path.parent for path in agents.record_paths(scope))
        except OSError:
            pass  # The normal per-scope listing reports unreadable agent directories below.
    observed_missing = missing_records(lifecycle.observation_paths(directories), observed=True)
    launch_checks = {}
    refresh_plans = {}
    idle, used, unsure = {}, set(), False
    for scope in scopes:
        try:
            workspace = universe.workspace(scope)
            if not workspace.is_dir():
                found.append((f"Missing workspace: {scope}", f"The workspace of {scope} does not exist."))
            entries = catalog.catalog(
                scope,
                on_error=lambda error, s=scope: found.append(
                    (hint := _with_refresh_hint(root, s, str(error), refresh_plans), hint)))
            try:
                listed = lifecycle.listing_records(scope, observed_missing=observed_missing)
            except (OSError, ValueError, KeyError) as error:
                found.append((f"{scope}: {error}", f"{scope}: {error}"))
                listed, unsure = [], True  # Definitions can still be checked without a saved target.
            by_harness = defaultdict(list)
            for directory, item in listed:
                if not item.get('damaged') and isinstance(item.get('harness'), str):
                    by_harness[item['harness']].append((directory, item))
            from ..plugins import required_here
            required = required_here(scope)['effective']
            if required and notes is not None:
                note = 'Doctor reports known blockers for required plugins. Proof is checked at launch.'
                if note not in notes:
                    notes.append(note)
            unused = []  # harnesses no agent uses here that cannot verify a required plugin
            for entry in entries:
                if entry['kind'] == 'harnesses' and not entry.get('plugin'):
                    for problem in _harness_problems(scope, entry, workspace, by_harness[entry['name']], launch_checks,
                                                     required=required, unused=unused, notes=notes):
                        problem = _with_refresh_hint(root, scope, problem, refresh_plans)
                        if (problem, problem) not in found:
                            found.append((problem, problem))
            for name in unused:
                idle.setdefault(tuple(required), {}).setdefault(name, []).append(str(scope))
            used.update(name for name, agents_here in by_harness.items() if agents_here)
            unsure = unsure or any(item.get('damaged') for _, item in listed)  # its harness may not be known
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
                for field, problems in (('restart_required', found), ('delivery_problem', delivery_advice)):
                    if issue := item.get(field):
                        problem = f"{item['name']}: {issue}"
                        problems.append((problem, problem))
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
        try:
            from ..runtime import store_migration
            found.extend((problem, problem) for problem in store_migration.doctor_problems(root, scope))
        except Exception as error:
            found.append((f"{scope}: older transcript stores could not be checked: {type(error).__name__}: {error}",
                          f"{scope}: older transcript stores could not be checked: {type(error).__name__}: {error}"))
        # What holds for the whole tree, such as lists of required plugins that differ, is said once.
        for problem in _plugins(scope):
            problem = _with_refresh_hint(root, scope, problem, refresh_plans)
            if (problem, problem) not in found:
                found.append((problem, problem))
        if notes is not None:
            notes.extend(_plugin_notes(scope))
    for required, names in idle.items():  # information, said once for the whole tree
        if notes is not None:
            # Agents of another universe use a definition of their own: there, the name alone would be unclear.
            names = [f'{name} in {", ".join(where)}' if name in used else name for name, where in sorted(names.items())]
            notes.append(f'Harnesses that cannot verify required launch plugins {", ".join(required)}: '
                         f'{", ".join(names)}. ' + ('' if unsure else 'Doctor found no agent using them. ')
                         + 'Use connected Claude.')
    found.extend((problem, problem) for problem in _plugin_host(root))
    return found + delivery_advice


def _harness_problems(scope, entry, workspace, saved, cache, *, unused, required=(), notes=None):
    name = entry['name']
    definition = Path(entry['path']) / 'harness.json'
    try:
        adapter = harnesses.load(scope, name)
        environment = launch_environment(adapter)
        unverified = model_choices.validate_settings(scope, adapter, environment=environment)
    except (OSError, ValueError, TypeError) as error:
        return [str(error)]
    if unverified and notes is not None:
        names = ', '.join(map(repr, unverified))
        notes.append(f'{definition}: settings.models lists unverified IDs ({names}). '
                     'Check their spelling. The harness decides whether it can use them.')

    queue_wake_label = 'delivering a queued message by waking'
    cases = [('spawn', False, 'spawn'), ('spawn', True, 'spawn with task')]
    if 'resume' in getattr(adapter, 'spec', {}):
        cases.append(('resume', False, 'resume'))
        if getattr(adapter, 'resume_prompt_args', None) is not None:
            cases.append(('wake', True, 'wake'))
        if (getattr(adapter, 'delivery_attempt_ids', False) is True
                and getattr(adapter, 'bridge_policy', None) != 'plain'
                and (getattr(adapter, 'settings', None) or {}).get('inbox_bridge') is not False):
            cases.append(('queue-wake', True, queue_wake_label))

    problems = defaultdict(dict)
    plugin_check = native.adapter_hook(adapter, 'required_plugin_problem') if required else None

    def inspect(check, label, *, explicit_model=None, explicit_effort=None):
        try:
            before = check.model, check.effort
            check = lifecycle.select_launch_options(adapter, check,
                                                    explicit_model=explicit_model, explicit_effort=explicit_effort)
            if model_choices.restricted(adapter) and before != (check.model, check.effort):
                checked = model_choices.check(scope, adapter, check.model, effort=check.effort,
                                              environment=check.environment, allow_model=bool(explicit_model),
                                              allow_effort=bool(explicit_effort or explicit_model))
                if not checked.ok:
                    raise ValueError(checked.reason)
            lifecycle.validate_launch_inputs(adapter, check)
        except (OSError, ValueError, TypeError) as error:
            problems[str(error)][label] = None
            return
        try:
            if plugin_check and (reason := plugin_check(check)):
                problems[f'{definition}: {reason.rstrip(".")}'][label] = None
        except Exception as error:  # A diagnostic hook must not stop the rest of doctor.
            problems[f'{definition}: Could not check required plugins ({type(error).__name__})'][label] = None

    effective = validation_environment(adapter, environment)
    default_model = getattr(adapter, 'default_model', None)
    for operation, has_task, label in cases:
        mode = 'spawn' if operation == 'spawn' else 'resume'
        inspect(LaunchCheck(operation=operation, mode=mode, definition=definition, workspace=workspace,
                            storage_keys=None if mode == 'spawn' else (),
                            environment=effective, has_task=has_task, model=default_model,
                            values={'workspace': str(workspace), 'model': default_model or ''}, cache=cache), label)
    # Adapters with a read-only check may also need the recorded target to decide.
    if plugin_check or any(native.adapter_hook(adapter, hook) is not None
                           for hook in ('validate_launch', 'select_launch_options')):
        declared = lifecycle.launch_storage_keys(adapter)
        for directory, item in saved:
            try:
                session = SessionHandle.from_records(item, item['runtime'], directory)
                mode = 'spawn' if agents.sessions.pending_fresh(directory, item) else 'resume'
                saved_values = item.get('native_storage_environment')
                request = ({} if isinstance(saved_values, dict) and all(key in saved_values for key in declared)
                           else storage_records.launch_request(directory, item['runtime']))
                recorded = storage_records.snapshot_environment(item, request, declared)
                if recorded is None:
                    recorded = storage_records.request_environment(request, declared)
                storage_keys = tuple(key for key in recorded if key != 'HOME')
                effective = validation_environment(adapter, environment, recorded)
            except (OSError, ValueError, TypeError, KeyError):
                continue  # This agent's existing record diagnostics cover damaged authority.
            explicit_model, explicit_effort = item.get('model'), item.get('effort')
            model = explicit_model or default_model
            values = {'name': item['name'], 'workspace': session.workspace, 'agent_id': session.agent_id,
                      'session_id': session.native_id or '', 'session_file': session.session_file, 'model': model or ''}
            for operation, has_task, label in cases:
                if operation != 'spawn':
                    inspect(LaunchCheck(operation=operation, mode=mode, definition=definition,
                                        workspace=Path(session.workspace), environment=effective, has_task=has_task,
                                        session=session if mode == 'resume' else None, storage_keys=storage_keys,
                                        model=model, effort=explicit_effort, values=values, cache=cache),
                            f"{label} {item['name']}", explicit_model=explicit_model, explicit_effort=explicit_effort)

    found = []
    for reason, modes in problems.items():
        if queue_wake_label in modes:
            modes = [label for label in modes if not label.startswith(queue_wake_label + ' ')]
        found.append(f'{reason} ({", ".join(modes)})')
    if required and plugin_check is None and getattr(adapter, 'family', None) != 'claude' and not saved:
        unused.append(name)
    elif required and plugin_check is None and getattr(adapter, 'family', None) != 'claude':
        found.append(f'{definition}: This harness cannot verify required launch plugins {", ".join(required)}. '
                     'Use connected Claude.')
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
