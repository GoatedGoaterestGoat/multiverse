"""Compatibility command line; each action lives in tools/<name>.py."""
import argparse
import contextlib
import io
import os
from pathlib import Path
from importlib import import_module
import sys
from types import SimpleNamespace

from . import universe
from .store import observations
from .universe import templates
from .tools._common import add_universe, output

# Built-ins. Plugins that are on in the selected universe add their own commands
# (see plugin_commands); these names, and the aliases, are never theirs.
# Harness integrations report status with `python -m multiverse.tools.runtime_update`;
# it is not a command, so agents report their phase but never set their status.
COMMANDS = ("init", "subverse", "list", "catalog", "command", "spawn", "resume",
            "stop", "kill", "rename", "retire", "unretire", "set-model", "move", "remove", "trash", "attach", "inspect", "send", "inbox", "held", "listen", "focus", "unfocus", "report",
            "session-bind", "capabilities", "deliver", "native-status", "ask", "slash", "answer", "get-usage", "tui", "doctor",
            "refresh", "update", "migrate-transcripts", "plugins")


# Former names that keep working for agents launched with older prompts.
ALIASES = {"report": ["status"]}
RESERVED = frozenset(COMMANDS) | {alias for names in ALIASES.values() for alias in names}


def builtin(action):
    return action is None or action in RESERVED


def tool(action, root=None):
    """The module (or, for a plugin's command, an object shaped like one) that runs `action`."""
    if not builtin(action):
        from . import plugins
        selected = universe.resolve(root, search_parents=root is None)
        with universe.selection(selected):
            command = plugins.command(selected, action, RESERVED, guarded=True)
        return SimpleNamespace(__doc__=None, configure=command.configure, run=command.run,
                               **({"cli_run": command.cli_run} if command.cli_run else {}))
    action = {"status": "report"}.get(action, action)
    name = "list_agents" if action == "list" else action.replace("-", "_")
    return import_module(f".tools.{name}", __package__)


def _selection(argv):
    """(-u value, the action, whether help was asked for before the action), read before the full parser exists.

    argparse reads the global options exactly as the full parser will (every
    spelling and abbreviation of -u/--universe and -h/--help, clustered short
    options), and everything from the action on is left to that command, even
    an argument spelled -u or --universe. Malformed arguments are left for the
    full parser to report.
    """
    early = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    add_universe(early)
    early.add_argument("-h", "--help", action="store_true", dest="wants_help")
    early.add_argument("rest", nargs=argparse.REMAINDER)
    try:
        known, _ = early.parse_known_args(argv)
    except (argparse.ArgumentError, SystemExit):
        return None, None, False
    rest = [item for item in known.rest if item != "--"][:1]
    return known.root, (rest[0] if rest else None), known.wants_help


def plugin_commands(argv):
    """(universe, {command: (plugin, help)}) offered by plugins on in the universe `argv` selects.

    Only manifests are read: no plugin code runs to list commands. No universe,
    or anything going wrong while looking, means no plugin commands; the
    built-in commands never depend on plugins.
    """
    root = _selection(argv)[0]
    try:
        selected = universe.resolve(root, search_parents=root is None)
        from . import plugins
        with universe.selection(selected):
            return selected, plugins.commands(selected, RESERVED)
    except Exception:
        return None, {}


def parser(argv=None):
    """The command line. Given `argv`, it also offers the commands of plugins on in the universe it selects."""
    result = argparse.ArgumentParser(description="Local prompt-led universes. With no command, open the dashboard.")
    add_universe(result)
    commands = result.add_subparsers(dest="action")
    for action in COMMANDS:
        module = tool(action)
        module.configure(commands.add_parser(action, help=module.__doc__, aliases=ALIASES.get(action, [])))
    if argv is not None:
        _, invoked, wants_help = _selection(argv)
        # Plugin commands are looked up only for the top-level help, which lists them, or a name mv2 does not have:
        # a built-in command, or the dashboard with no command, never pays for plugins.
        if wants_help or (invoked is not None and invoked not in RESERVED):
            selected, offered = plugin_commands(argv)
        else:
            selected, offered = None, {}
        for name, (plugin, text) in sorted(offered.items()):
            command = commands.add_parser(name, help=f"{text} (plugin {plugin})")
            # Help asked for before the command is the top-level help: manifests only.
            if name == invoked and not wants_help:
                with universe.selection(selected):
                    tool(name, selected).configure(command)
    return result


def run(args, *, cli=False):
    values = vars(args).copy()
    action = values.pop("action")
    if values['root'] is not None:
        values['root'] = universe.resolve(values['root'], search_parents=False)
    if action is None:
        action = "tui"
        if values["root"] is None and not os.environ.get("MV2_UNIVERSE"):
            try:
                values["root"] = universe.resolve()
            except universe.UniverseNotFoundError:
                cwd = Path.cwd()
                values["root"] = templates.create(cwd / ".multiverse", cwd.name,
                                                 template=str(templates.TEMPLATES / "base"), workdir=cwd)
    with universe.selection(values['root']):
        if not builtin(action):
            values["root"] = universe.resolve(values["root"])
        module = tool(action, values["root"])
        handler = getattr(module, 'cli_run', module.run) if cli else module.run
        return handler(**values)


# Commands that never convert a universe's pre-plugin settings first: init makes a universe, update converts
# with its new code in a process of its own, and plugins is where a person manages and migrates them by hand.
NO_FIRST_USE_MIGRATION = {"init", "update", "plugins"}


def first_use_migration(root):
    """Convert the selected universe's (and its subverses') pre-plugin settings files, once, saying so on
    stderr. Never fails the command: a universe that does not resolve, or a conversion that fails, leaves it
    to run as it would have."""
    try:
        resolved = universe.resolve(root, search_parents=root is None)
    except (OSError, ValueError):
        return
    try:
        from .plugins import migrate_on_first_use
        for line in migrate_on_first_use(resolved):
            print(line, file=sys.stderr)
    except Exception as error:
        print(f"mv2: could not check for settings to convert: {error}", file=sys.stderr)
    return resolved


def _diagnostic_paths(root, *, recursive=False):
    """Optional list/doctor inputs; authority reads do not use this snapshot."""
    from .runtime.lifecycle import observation_paths
    from .plugins import loader, trust
    scopes = universe.tree(root) if recursive else (root,)
    paths = [trust.user_directory() / loader.LOAD_TIMEOUTS]
    for scope in scopes:
        directories = [path for path in (scope / 'state' / 'agents').glob('*') if path.is_dir()]
        paths.extend(observation_paths(directories))
        paths.extend(scope / name for name in ('plugins.json', 'state/plugins/migrate-failed.json',
                                               'state/plugins/host/status.json'))
    return paths


SECRET_REFUSAL = ("mv2: mv2 plugins secret takes only NAME, KEY and --clear (or --json), never a value as an "
                  "argument or option, so nothing was saved and what you typed isn't shown here. Your shell may have "
                  "kept it in its history: remove it there. Then run mv2 plugins secret NAME KEY and type it, or "
                  "pipe it in.")


def _secret_command(argv):
    """Whether these words may run mv2 plugins secret, read before parsing so a parse error repeats none of them.
    Deliberately wide: any `secret` word after `plugins`, wherever options and their values put it, since guessing
    the action's position the way argparse would is what let values through. A plugins command that only names
    `secret` otherwise gets the fixed refusal instead of argparse's message, which costs it nothing that matters."""
    if "plugins" not in argv:
        return False
    return "secret" in argv[argv.index("plugins") + 1:]


def main():
    argv = sys.argv[1:]
    secret = _secret_command(argv)
    try:
        built = parser(argv)
        if secret:
            # Nothing argparse would say about this command is repeated: any word or option value here may be the
            # secret itself (--value=KEY, --clear=KEY, --grant=KEY), so a parse error gives one fixed message.
            said = io.StringIO()
            try:
                with contextlib.redirect_stderr(said):
                    args, unknown = built.parse_known_args(argv)
            except SystemExit as exited:
                if exited.code in (0, None):
                    raise
                args, unknown = None, [None]
        else:
            args, unknown = built.parse_known_args(argv)
    except ValueError as error:  # a plugin's command that cannot load says why
        print(f"mv2: {error}", file=sys.stderr)
        sys.exit(1)
    # mv2 plugins takes stray words as a hidden argument (so they are never repeated for secret): a usage error,
    # exit 2, as argparse gives one.
    stray = list(getattr(args, "extra", None) or []) if args is not None and args.action == "plugins" else []
    if unknown or stray:
        if secret:
            print(SECRET_REFUSAL, file=sys.stderr)
            sys.exit(2)
        built.error(f"unrecognized arguments: {' '.join(unknown + stray)}")
    absent = frozenset()
    diagnostic = (args.action in ('list', 'doctor', 'inspect') or
                  args.action == 'plugins' and args.plugin_action in ('list', 'info'))
    explicit = args.root is not None
    if diagnostic or explicit:
        try:
            recursive = args.action == 'doctor' or getattr(args, 'recursive', False)
            args.root, absent = universe.resolution(
                args.root, observe=(lambda root: _diagnostic_paths(root, recursive=recursive)) if diagnostic else None,
                search_parents=not explicit)
        except (OSError, ValueError, RuntimeError) as error:
            if explicit:
                print(f"mv2: {error}", file=sys.stderr)
                sys.exit(1)
            pass  # The command reports its normal resolution error.
    with universe.selection(args.root):
        try:
            module = tool(args.action or 'tui', args.root)
        except ValueError as error:
            print(f"mv2: {error}", file=sys.stderr)
            sys.exit(1)
        if (args.action or 'tui') not in NO_FIRST_USE_MIGRATION:
            resolved = first_use_migration(args.root)
            if resolved is not None:
                args.root = resolved
        render = None if hasattr(module, 'cli_run') else getattr(module, 'format_output', None)
        with observations(absent):
            output(lambda: run(args, cli=True), render=render)


if __name__ == "__main__":
    main()
