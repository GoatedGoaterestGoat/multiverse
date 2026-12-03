"""What a plugin may add to a Claude launch.

Loaded when a launch is prepared: the plugin planner imports the adapters, so it isn't complete while they load.
"""
from ...plugins import harness as plugins
from ..launch_config import merge_native_settings
from ..types import LaunchRefused
from . import models, native_settings


class LaunchChecks(plugins.LaunchChecks):
    """What a plugin may add to a Claude launch. One per prepared mode."""
    additive = native_settings.PLUGIN_LISTS

    def __init__(self, *, reserved, policy, definition, where, candidate, prove, environment, model, unreadable=lambda: None, required=None):
        self.unreadable, self.required = unreadable, required or {}
        self.reserved, self.policy = frozenset(reserved), policy
        self.definition, self.person = definition, bool(definition)  # the person's own settings in this launch
        self.environment, self.model = environment, model
        self.where, self.candidate, self.prove = where, candidate, prove
        self.lost = []  # why the agent would start without a plugin's limits
        self.alone = {}  # what Claude answered about one plugin after several crashed together
        self.seen, self.unchecked = {}, {}  # offers by name; why Claude could not check some (None: the person's)

    def check(self, offer):
        settings, where = offer.claude_settings, 'its Claude settings'
        try:
            native_settings.shape(where, settings)
        except LaunchRefused as error:
            raise plugins.Omit(str(error)) from None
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
            key = native_settings.widening(settings, policy or {}) if policy is None or policy['supplied'] else None
            if key and policy is None:
                path = self.unreadable()
                reason = f'the sandbox set here cannot be read from {path}' if path else "the sandbox set here cannot be read from Claude's settings files"
                if limit := native_settings.limit(settings):
                    self.lost.append(native_settings.without(offer.name, limit, reason, self.required.get(offer.name, ())))
                raise plugins.Omit(f'it sets {key}, and {reason}')
            if key:
                raise plugins.Omit(f'it would loosen the sandbox set here ({key})')
        return offer

    def _with(self, offer):
        """The sandbox and permissions in force with this plugin's, over the person's own."""
        return native_settings.layer(self.policy() or {}, offer.claude_settings)

    def limits(self, offer):
        # With the person's own sandbox on, check() already left out whatever would loosen it.
        return (offer.claude_settings.get('sandbox') or {}).get('enabled') is True

    def protects(self, offer):
        return bool(native_settings.limit(offer.claude_settings))

    def loosens(self, limiting, other):
        return native_settings.opens(other.claude_settings, self._with(limiting))

    def validate(self, offers):
        if not offers and not self.person:
            return None  # only mv2's own settings, which are checked with each Claude version
        self.seen.update((offer.name, offer) for offer in offers)
        names = [offer.name for offer in offers]
        what = f'plugin{"s" if len(names) > 1 else ""} {", ".join(names)}' if names else self.where
        reason, why = self._answer(offers)
        if why and len(offers) > 1 and native_settings.EMPTY_HOME in why:
            # Several crash together: core asks for each, and leaves out those that crash alone. If none does, the crash
            # points to no plugin.
            for offer in offers:
                if offer.name not in self.alone:
                    self.alone[offer.name] = self._answer([offer])
            if any(self.alone[offer.name][0] for offer in offers):
                reason, why = f'Claude fails with their settings ({why})', None
        if why:
            limit = self._limit()  # of any plugin here: leaving plugins out could take another one's limits along
            if limit:
                raise plugins.Unproved(native_settings.unproved(what, why, *limit))
            self.unchecked.update(dict.fromkeys(names or [None], why))
        elif not reason:
            for name in (*names, None):
                self.unchecked.pop(name, None)
        return reason if offers or not reason else f'{self.where}: {reason}'

    def keep_limits(self):
        """Refuse a launch that would start without a plugin's limits. Core turns an error of check() into a plugin left
        out, so this is asked after planning. Raises LaunchRefused."""
        if self.lost:
            raise LaunchRefused(self.lost[0])

    def leaving_out(self, reasons):
        """Refuse a launch in which Claude's answer would leave out a plugin that sets limits. Raises Unproved."""
        for name, reason in sorted(reasons.items()):
            self.unchecked.pop(name, None)
            key = native_settings.limit(self.seen[name].claude_settings)
            if key:
                raise plugins.Unproved(native_settings.without(name, key, reason))

    def _answer(self, offers):
        if len(offers) == 1 and offers[0].name in self.alone:
            return self.alone[offers[0].name]  # asked again, a crash that comes and goes would get another try
        return native_settings.verdict(self.prove, self._together(offers), self.candidate if len(offers) == 1 else None)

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
        """What could not be checked, for the launch's problems."""
        groups = {}
        for name, why in sorted(self.unchecked.items(), key=lambda item: item[0] or ''):
            groups.setdefault((name is None, why), []).append(name)
        return [f'the Claude settings of {self.where if person else "plugin" + "s" * (len(names) > 1) + " " + ", ".join(names)} '
                f'were not checked: {why}' for (person, why), names in groups.items()]
