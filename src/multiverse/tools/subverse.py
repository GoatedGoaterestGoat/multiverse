"""Create a nested, independent universe."""
import shlex

from .. import universe
from ..universe import inheritance, templates
from ..store import read

def configure(parser):
    parser.add_argument("name")
    parser.add_argument("--template", help="Use a clean template instead of copying the parent's definitions")
    parser.add_argument("--workspace")
    parser.add_argument("--json", action="store_true", help="Print the subverse's record as JSON")


def cli_run(root=None, *, name, template=None, workspace=None, json=False):
    record = run(root, name=name, template=template, workspace=workspace)
    if json:
        return record
    line = f"Created subverse {record.get('name') or name} in {record.get('universe')}."
    return '\n'.join([line, *record.get('notices', ())])


def run(root=None, *, name, template=None, workspace=None, json=False):  # `json`: presentation only
    root = universe.resolve(root)
    universe.slug(name)
    destination = root / "subverses" / name
    workdir = workspace or universe.workspace(root)
    child = (inheritance.create(root, destination, name, workdir) if template is None else
             templates.create(destination, name, template, workdir))
    record = {"universe": str(child), **read(child / "universe.json")}
    if template is None:
        from ..plugins.config import load
        if notice := _local_plugin_notice(root, child):
            record["notices"] = [notice]
        if problem := load(child, observed=True).problem:
            record.setdefault("notices", []).append(
                f"Copied a damaged plugins.json. {problem}. Repair the file before starting agents in this subverse.")
    return record


def _local_plugin_notice(root, child):
    """Warn about missing copies without loading plugins or changing the child's switches."""
    from ..plugins import required_here
    from ..plugins.config import load
    from ..plugins.loader import declared

    visible = {}
    try:
        for found in declared(root):
            visible.setdefault(found.name, found)
        names = [name for name, found in visible.items() if found.on and found.source == "universe"
                 and not (child / "plugins" / found.directory.name / "plugin.json").is_file()]
        # A damaged manifest is absent from declared(). The copied switch and a same-named local directory
        # or link still identify the omitted copy.
        for name, on in load(child, observed=True).enabled.items():
            parent_copy = root / "plugins" / name
            if (on and name not in visible and (parent_copy.is_symlink() or parent_copy.is_dir())
                    and not (child / "plugins" / name / "plugin.json").is_file()):
                names.append(name)
        names.sort()
    except (OSError, ValueError):
        return None  # Discovering the warning must not fail a successful creation.
    if not names:
        return None
    notice = (f"Enabled parent-local plugins were not copied: {', '.join(names)}. "
              f"Run mv2 -u {shlex.quote(str(child))} plugins list to review the copied switches and available plugins.")
    try:
        required = set(required_here(child)['effective'])
    except (OSError, ValueError):
        return notice
    if omitted := [name for name in names if name in required]:
        notice += f" Required here: {', '.join(omitted)}. Every agent in this subverse needs them to start."
    return notice


if __name__ == "__main__":
    from ._common import main
    main(configure, run)
