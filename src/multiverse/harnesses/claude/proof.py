"""Which plugins a finished, connected Claude command holds in full (CommandSpec.proved_plugins).

It reads the command itself, never the record of what was planned. Anything unclear counts as missing, because a
required plugin that isn't proved stops the launch.
"""
import json
from pathlib import Path

from . import native_settings

OWN = ('--plugin-dir', '--messaging-socket-path', '--settings')  # mv2's own flags, which come first
JOINED = native_settings.Additive(native_settings.PLUGIN_LISTS)
# The lists that Claude's docs say add up across its files. Others may replace each other, as a managed availableModels does.
ADDED_UP = native_settings.Additive((
    ('hooks', '*'), *(('permissions', key) for key in ('allow', 'ask', 'deny', 'additionalDirectories')),
    *(('sandbox', 'filesystem', key) for key in native_settings.PATH_LISTS)))


def proved(argv, environment, offers, unchecked=(), in_force=None):
    """The names of the plugins whose whole offer is in this command."""
    return explain(argv, environment, offers, unchecked, in_force)[0]


def explain(argv, environment, offers, unchecked=(), in_force=None, unreadable=lambda: None):
    """The names of the plugins whose whole offer is in this command, and why each other one isn't: {name: reason}.

    While Claude has not checked some settings, one bad value may take all of them away, so no plugin's are proved.
    `in_force` gives what Claude's own settings files switch off, or None when they can't be read. No reason holds a
    value."""
    given, rest = {flag: [] for flag in OWN}, list(argv[1:])
    while len(rest) > 1 and rest[0] in OWN:
        given[rest[0]].append(rest[1])
        del rest[:2]
    flags = rest[:rest.index('--')] if '--' in rest else rest
    # Claude keeps only its last --settings, so a later one would take mv2's away.
    again = len(given['--settings']) > 1 or any(word.split('=')[0] == '--settings' for word in flags)
    settings = json.loads(given['--settings'][0]) if given['--settings'] and not again else {}
    running, off = _running(given['--plugin-dir']), in_force(settings) if in_force else {}
    named = [(_plugin_name(Path(d)), o.name) for o in offers for d in o.claude_plugin_dirs]
    why = {}
    for offer in offers:
        if again:
            why[offer.name] = 'a later --settings would replace mv2\'s'
        elif off is None:
            why[offer.name] = f"{unreadable() or 'one of Claude' + chr(39) + 's settings files'} cannot be read, and it may switch the plugin off"
        elif unchecked and offer.claude_settings:
            cause = sorted(set(unchecked.values()))[0]
            why[offer.name] = f'Claude could not check the settings of this launch ({cause}){native_settings.advice(cause)}'
        else:
            why[offer.name] = _missing(offer, settings, environment, running, off, named)
    return tuple(sorted(name for name, reason in why.items() if reason is None)), {n: r for n, r in why.items() if r}


def _missing(offer, settings, environment, running, off, named=()):
    """Why this offer isn't all in the command, or None when it is."""
    by = off.get('by', {})
    if not offer.whole:
        return next((part for part in (*offer.problems, *offer.unfit) if part), None) or (
            'mv2 or the harness already sets part of it' if offer.overridden else 'it adds nothing to this launch')
    # disableAllHooks turns off a custom status line and @ file suggestions too (Claude's docs).
    if off.get('hooks_off') and (offer.claude_plugin_dirs or {'hooks', 'statusLine', 'fileSuggestion'} & set(offer.claude_settings)):
        return f"disableAllHooks in {by.get('hooks_off')} turns off its hooks. Remove it there"
    if off.get('managed_only') and (offer.claude_plugin_dirs or offer.claude_settings):
        return 'the managed settings allow only their own hooks, rules or sandbox entries'
    if any(_differs(content, offer.claude_settings) for content in off.get('managed', ())):
        return 'the managed settings change one of its settings'
    names = {_plugin_name(Path(directory)) for directory in offer.claude_plugin_dirs}
    # The launch's checks refuse such plugins already; the proof reads the finished command, so it looks again.
    if shared := sorted({other for name, other in named if name in names - {None} and other != offer.name}):
        commands = ' and '.join(f'mv2 plugins disable {name}' for name in shared)
        return (f'it shares its name in Claude with {" and ".join(shared)}, which may run only one. '
                f'Rename one, or {commands}')
    for key, value in off.get('plugins', {}).items():
        if value is False and key.partition('@')[0] in names:
            return f"enabledPlugins in {by.get(('plugins', key))} turns off {key}. Remove it there"
    inside = {**settings.get('env', {}), **off.get('env', {})}  # Claude sets these over the variables it starts with
    for key, value in offer.environment.items():
        if environment.get(key) != value:
            return f'its variable {key} is not in the launch'
        if inside.get(key, value) != value:
            return f"{by.get(('env', key), 'the settings')} changes its variable {key}"
    if not _holds(settings, offer.claude_settings):
        return 'part of its Claude settings is not in the launch'
    if not all(directory in running for directory in offer.claude_plugin_dirs):
        return 'one of its Claude folders is not in the launch, or another plugin has its name in Claude'
    return None


def _holds(whole, part, path=()):
    """Whether these settings are in Claude's: every key, and every entry of a list plugins may add to."""
    if isinstance(part, dict):
        return isinstance(whole, dict) and all(key in whole and _holds(whole[key], value, (*path, key))
                                               for key, value in part.items())
    if isinstance(part, list) and path in JOINED:
        return isinstance(whole, list) and {_exact(item) for item in part} <= {_exact(item) for item in whole}
    return _exact(whole) == _exact(part)


def _differs(managed, part, path=()):
    """Whether the managed file, which wins, sets one of these settings differently."""
    if isinstance(managed, dict) and isinstance(part, dict):
        return any(key in managed and _differs(managed[key], value, (*path, key)) for key, value in part.items())
    if isinstance(managed, list) and isinstance(part, list) and path in ADDED_UP:
        return False
    return _exact(managed) != _exact(part)


def _exact(value):
    return json.dumps(value, sort_keys=True)  # 1 and true differ


def _running(directories):
    """The plugin folders Claude runs. It runs only the first of two plugins with one name."""
    found = {}
    for directory in directories:
        name = _plugin_name(Path(directory))
        if name is not None:
            found.setdefault(name, directory)
    return set(found.values())


def _plugin_name(directory):
    """The name Claude gives a plugin folder, or None if it can't load it. Without a manifest, it is the folder's name."""
    try:
        manifest = json.loads(native_settings.text(directory / '.claude-plugin/plugin.json'))
        name = manifest.get('name')
    except FileNotFoundError:
        return directory.name if directory.is_dir() else None
    except (OSError, ValueError, RecursionError, AttributeError):
        return None
    return name if isinstance(name, str) and name else None
