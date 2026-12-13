"""What a plugin may add to a Claude launch.

Loaded when a launch is prepared: the plugin planner imports the adapters, so it isn't complete while they load.
"""
from pathlib import Path
import sys
from ...plugins import harness as plugins
from ..launch_config import merge_native_settings
from ..types import LaunchRefused
from . import models, native_settings, proof


def _few(found):
    """The first three things that may open a sandbox, and how many more there are."""
    names = list(dict.fromkeys(what for _, what in found))
    return names[:3] + ([f'and {len(names) - 3} more'] if len(names) > 3 else [])


def _shared(name, directory, other):
    """Why a plugin's Claude folder can't be in a launch beside another with its name: Claude runs only one of them.
    `other` has it already: mv2's mod (None), another plugin (its name) or another folder of this plugin (a Path)."""
    beside = ("mv2's own mod" if other is None else f'its folder {other}' if isinstance(other, Path)
              else f"plugin {other}'s")
    how = 'Rename it' if other is None else 'Rename one'
    rest = ', or turn one of them off' if isinstance(other, str) else ''
    return (f'its Claude folder {directory} has the name {name} in Claude, as {beside} does, and Claude runs only one '
            f"of them. {how} (the name in its .claude-plugin/plugin.json, or its folder's when it has none){rest}")


class LaunchChecks(plugins.LaunchChecks):
    """What a plugin may add to a Claude launch. One per prepared mode."""
    additive = native_settings.PLUGIN_LISTS

    def __init__(self, *, reserved, policy, definition, where, candidate, prove, environment, model, unreadable=lambda: None,
                 connection_lost=None, connection_fixes=(), connection_off=None, version=None,
                 mod=None, required=frozenset()):
        self.unreadable, self.connection_lost, self.version = unreadable, connection_lost, version
        self.required = frozenset(required)  # the plugins required where this launch runs
        self.notes = []  # what this launch is told of the plugins it takes
        self.connection_fixes = tuple(connection_fixes)
        self.connection_off = connection_off  # what the person turned it off with
        self.reserved, self.policy = frozenset(reserved), policy
        self.definition, self.person = definition, bool(definition)  # the person's own settings in this launch
        self.environment, self.model = environment, model
        self.where, self.candidate, self.prove = where, candidate, prove
        self.seen, self.unchecked = {}, {}  # offers by name; why Claude could not check some (None: the person's)
        # The plugin each name in Claude belongs to, so far: None for mv2's mod, which a connected launch passes first.
        self.names = {proof._plugin_name(Path(mod)): None} if mod else {}

    def connected_version(self):
        return self.version

    def check(self, offer):
        settings, where = offer.claude_settings, 'its Claude settings'
        try:
            native_settings.shape(where, settings)
        except LaunchRefused as error:
            raise plugins.Omit(str(error)) from None
        for directory in map(Path, offer.claude_plugin_dirs):  # Claude would get a folder it can't load
            if not directory.is_dir():
                raise plugins.Omit(f'its Claude folder {directory} is missing, or is not a folder')
            if proof._plugin_name(directory) is None:
                raise plugins.Omit(f'{directory / ".claude-plugin/plugin.json"} cannot be read, or names no plugin')
        names = {}  # check() sees each plugin once, so a name taken already is another's, or the mod's
        for directory in map(Path, offer.claude_plugin_dirs):
            name = proof._plugin_name(directory)
            if name in names or name in self.names:
                raise plugins.Omit(_shared(name, directory, names[name] if name in names else self.names[name]))
            names[name] = directory
        for reason in native_settings.no_connection(settings, where):
            raise plugins.Omit(reason)
        for key in native_settings.SWITCHES:
            if native_settings.on(offer.environment.get(key, '')):
                raise plugins.Omit(f'it sets {key}, which turns off the multiverse mod')
        added = {**offer.environment, **{key: str(value) for key, value in settings.get('env', {}).items()}}
        if self.model and models.provider({**self.environment, **added}) != models.provider(self.environment):
            raise plugins.Omit("it would change the provider of this launch's model")
        if key := native_settings.takes_back(settings):
            raise plugins.Omit(f'its {key} has a rule that could take another back')
        if 'sandbox' in settings or 'permissions' in settings:
            policy = self.policy()
            if policy is None and (key := native_settings.widening(settings, {})):  # what isn't known may be open to it
                path = self.unreadable()
                raise plugins.Omit(f'it sets {key}, and the sandbox set here cannot be read from '
                                   + (path or "Claude's settings files"))
            if policy and policy['supplied'] and (found := native_settings.opening(settings, policy)):
                raise plugins.Omit(f'it may open the sandbox set here ({", ".join(_few(found))}). mv2 accepts beside a sandbox only what is '
                                   'known to keep it closed')
        self.names.update(dict.fromkeys(names, offer.name))  # only an accepted offer's names count against later ones
        # Claude runs commands without a sandbox it can't start on Linux: bwrap or socat is missing or, from 2.1.337 to
        # 2.1.345, moved until `claude accept-program`. mv2's check can't see that; only failIfUnavailable makes Claude
        # refuse instead.
        if (sys.platform.startswith('linux') and offer.name in self.required and (offer.claude_settings.get('sandbox') or {}).get('enabled') is True
                and (self._with(offer).get('sandbox') or {}).get('failIfUnavailable') is not True):
            self.notes.append(f'plugin {offer.name} turns on a sandbox without failIfUnavailable, so on Linux Claude runs '
                              "commands outside it if bwrap or socat is missing or can't be used. Set sandbox.failIfUnavailable "
                              "to true, in the plugin's settings or this harness definition's native_settings")
        return offer

    def _with(self, offer):
        """The sandbox and permissions in force with this plugin's, over the person's own."""
        return native_settings.layer(self.policy() or {}, offer.claude_settings)

    def limits(self, offer):
        # With the person's own sandbox on, check() already refuses whatever would loosen it.
        return (offer.claude_settings.get('sandbox') or {}).get('enabled') is True

    def protects(self, offer):
        return bool(native_settings.limit(offer.claude_settings))

    def loosens(self, limiting, other):
        return _few(native_settings.opening(other.claude_settings, self._with(limiting)))

    def validate(self, offers):
        if not offers and not self.person:
            return None  # only mv2's own settings, which are checked with each Claude version
        self.seen.update((offer.name, offer) for offer in offers)
        names = [offer.name for offer in offers]
        what = f'plugin{"s" if len(names) > 1 else ""} {", ".join(names)}' if names else self.where
        reason, why = native_settings.verdict(self.prove, self._together(offers), self.candidate if offers else None)
        if why:
            limit = self._limit()  # of any plugin here: Claude could drop them all for one bad value
            if limit:
                raise plugins.Unproved(native_settings.unproved(what, why, *limit))
            self.unchecked.update(dict.fromkeys(names or [None], why))
        elif not reason:
            for name in (*names, None):
                self.unchecked.pop(name, None)
        return reason if offers or not reason else f'{self.where}: {reason}'

    def _together(self, offers):
        settings = self.candidate
        for offer in offers:
            settings = merge_native_settings(settings, offer.claude_settings,
                                             additive=native_settings.Additive(self.additive))
        return settings

    def _limit(self):
        """Who sets the first limit in this launch's settings, and its key, or None."""
        found = [(self.where, native_settings.limit(self.definition, any_hook=True))]
        found += [(f'plugin {offer.name}', native_settings.limit(offer.claude_settings)) for offer in self.seen.values()]
        return next(((who, key) for who, key in found if key), None)

    @property
    def problems(self):
        """What could not be checked, and the notes on the plugins it takes, for the launch's problems."""
        groups = {}
        for name, why in sorted(self.unchecked.items(), key=lambda item: item[0] or ''):
            groups.setdefault((name is None, why), []).append(name)
        return [f'the Claude settings of {self.where if person else "plugin" + "s" * (len(names) > 1) + " " + ", ".join(names)} '
                f'were not checked: {why}' for (person, why), names in groups.items()] + list(dict.fromkeys(self.notes))
