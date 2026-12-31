"""Convert normalized transcripts that mv2 itself stored before this version; never touches a harness's own conversation files."""
from __future__ import annotations

import sys

from .. import universe
from ..runtime import store_migration


def configure(parser):
    parser.add_argument(
        "--apply", action="store_true",
        help="Write converted transcripts into normalized-2/ (default: dry run)",
    )
    parser.add_argument(
        "--recursive", action="store_true",
        help="Include subverses below the selected universe",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Print the full result as JSON",
    )


def run(root=None, *, apply=False, recursive=False, json=False):  # `json`: presentation only
    target = universe.resolve(root)
    return store_migration.migrate_tree(target, apply=apply, recursive=recursive)


def _format_text(result):
    lines = []
    apply = result["apply"]
    converted = result["converted"]
    would = result["would_convert"]
    deferred = result["deferred"]
    unconv = result["unconvertible"]
    if apply:
        if converted:
            lines.append(f"Converted {converted} older stored conversation(s) into normalized-2/ (normalized/ kept untouched).")
        elif not deferred and not unconv:
            lines.append("Nothing to convert.")
    else:
        if would:
            lines.append(f"Would convert {would} older stored conversation(s) into normalized-2/ (dry run; pass --apply to write).")
        elif not deferred and not unconv:
            lines.append("Nothing to convert.")
    for scope in result.get("scopes", ()):
        for agent in scope.get("agents", ()):
            for item in agent.get("would_convert", ()):
                lines.append(f"  would convert {agent['agent']} {item['session']} (from {item['conv_id']})")
            for item in agent.get("converted", ()):
                extra = f" ({len(item['degraded'])} degraded)" if item.get("degraded") else ""
                lines.append(f"  converted {agent['agent']} {item['session']} -> {item['to_conv_id']}{extra}")
            for item in agent.get("deferred", ()):
                lines.append(f"  deferred {agent['agent']} {item['session']}: {item['reason']}")
            for item in agent.get("unconvertible", ()):
                lines.append(f"  unconvertible {agent['agent']} {item['session']}: {item['reason']}")
    if deferred:
        lines.append(f"{deferred} conversation(s) deferred (agent busy or lock held); rerun later.")
    if unconv:
        lines.append(f"{unconv} conversation(s) damaged and could not be converted.")
    if result.get("timed_out"):
        lines.append("Stopped at time budget; rerun mv2 migrate-transcripts --apply to finish.")
    return "\n".join(lines)


def cli_run(root=None, *, apply=False, recursive=False, json=False):
    result = run(root, apply=apply, recursive=recursive, json=json)
    if json:
        return result
    print(_format_text(result))
    if result["unconvertible"] and apply:
        sys.exit(1)


if __name__ == "__main__":
    from ._common import main
    main(configure, run)
