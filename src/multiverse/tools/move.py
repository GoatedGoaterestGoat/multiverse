"""Move a stopped agent, or a subverse whose agents are all stopped, to another universe."""
from pathlib import Path
import shlex

from ..universe import relocate
from .. import universe


def configure(parser):
    parser.add_argument("target", help="Agent name/UUID, or with --subverse a subverse path or name")
    parser.add_argument("destination", help="Universe directory, or a subverse path such as cad-lab/verification")
    parser.add_argument("--subverse", action="store_true", help="Move a subverse instead of an agent")
    parser.add_argument("--json", action="store_true", help="Print the moved record as JSON")


def cli_run(root=None, *, target, destination, subverse=False, json=False):
    record = run(root, target=target, destination=destination, subverse=subverse)
    if json:
        return record
    where = record.get("universe")
    if subverse:
        again = _trust_again(where)
        return f"Moved subverse {record.get('name') or target} to {where}." + (
            f" Review the plugins you trusted there, then trust them again: {'; '.join(again)}" if again else "")
    from ..store import read
    try:
        name = read(Path(where) / "universe.json").get("name")
    except (OSError, ValueError, TypeError):
        name = None
    return f"Moved {record.get('name') or target} to {name} ({where})." if name else f"Moved {record.get('name') or target} to {where}."


def _trust_again(where):
    """The commands that trust the plugins of a universe that moved, and of those in it, again, for copies that are there
    to review."""
    try:
        from ..plugins import loader
        return [f"mv2 -u {shlex.quote(str(scope))} plugins trust {found.name}"
                for scope in universe.tree(Path(where)) for found in loader.entries(scope)
                if found.on and found.state == "changed" and loader.reviewable(found.directory, found.name)]
    except Exception:  # it moved: whatever the listing meets, that is said
        return []


def run(root=None, *, target, destination, subverse=False, json=False):  # `json`: presentation only
    # Relative names resolve from the chosen universe, for targets and destinations alike.
    root = universe.resolve(root)
    destination = relocate.exact(destination, root)
    if subverse:
        return relocate.move_subverse(relocate.exact(target, root), destination)
    return relocate.move_agent(root, target, destination)


if __name__ == "__main__":
    from ._common import main
    main(configure, run)
