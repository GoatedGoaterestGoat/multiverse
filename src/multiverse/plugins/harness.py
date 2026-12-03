"""The harness side of plugins: what a launch adds, capabilities, usage and status-line items.

Core builds a launch's LaunchPlan here, before the adapter makes its command;
the adapter applies the parts its harness understands (Claude plugin
directories and settings, Pi extensions, Codex entries) and returns the
plan's record, which lifecycle stores as runtime.json `plugins`. Nothing a
plugin returns is an argv fragment: each family has fixed fields, merged by
fixed rules. A plugin that fails, conflicts or does not fit this harness's
version is left out of that launch with the reason, and the launch goes on.
What mv2 and the harness definition set always stays; two plugins that want
different values are both left out, so a plugin's name never decides.
"""
from dataclasses import dataclass, field, replace
import hashlib
from itertools import combinations
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

from . import agent_files, loader
from .manifest import LATER_CORE_ITEMS
from ..errors import LaunchRefused
from ..store import is_file_replaced

# Core's own variables: the launch's identity and mv2's switches. A plugin may set MV2_<ITS NAME> and
# MV2_<ITS NAME>_* (its name upper-cased, hyphens as underscores) and nothing else under MV2_.
CORE_ENVIRONMENT = frozenset({"MV2_UNIVERSE", "MV2_AGENT_ID", "MV2_AGENT_DIR", "MV2_LAUNCH_ID", "MV2_CONTROL_SOCKET",
                              "MV2_CLI", "MV2_PYTHON", "MV2_SOURCE", "MV2_RUN_DIR", "MV2_TMUX_SOCKET", "MV2_PLUGINS", "MV2_PLUGIN_PATH",
                              # The shared-agent authority an adapter declares: a plugin never overrides it.
                              "MV2_IDENTITY_MODE", "MV2_FIRST_TASK", "MV2_SHELL_CALLBACK",
                              # mv2's own switches: reserved even when a plugin's name would match (1.23).
                              "MV2_EFFECTS", "MV2_SECRET_STORE",
                              # Where a session's account, history and executables come from: core and the
                              # user decide these, never a plugin.
                              "HOME", "PATH", "CODEX_HOME", "CODEX_SQLITE_HOME", "CLAUDE_CONFIG_DIR",
                              "PI_CODING_AGENT_DIR", "ANTIGRAVITY_APP_DATA_DIR", "ANTIGRAVITY_GEMINI_DIR",
                              "ANTIGRAVITY_AGENTAPI_EXE",
                              # Markers and session credentials of the session that started mv2, which adapters unset on purpose.
                              "CODEX_THREAD_ID", "CLAUDECODE",
                              "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_CSRF_TOKEN",
                              "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_LS_VERSION", "ANTIGRAVITY_PROJECT_ID",
                              "ANTIGRAVITY_SOURCE_METADATA", "ANTIGRAVITY_TRAJECTORY_ID"})


def may_set(plugin, key):
    """Whether a plugin may set environment variable `key` in a launch. Core's own, and what mv2 removes because it
    belongs to the session that started mv2 (1.23: every such name), are never a plugin's."""
    from ..harnesses.launch_config import SCRUBBED_ENV
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or key in CORE_ENVIRONMENT \
            or key in SCRUBBED_ENV:
        return False
    if not key.startswith("MV2_"):
        return True
    own = "MV2_" + plugin.upper().replace("-", "_")
    return key == own or key.startswith(own + "_")
ITEMS = agent_files.ITEMS
ITEM_LENGTH = 200


@dataclass(frozen=True)
class LaunchInfo:
    """What a launch contribution is told about the launch."""
    universe: Path | None  # None for an agent outside a universe: only bundled defaults apply
    agent_id: str
    agent_name: str
    mode: str          # spawn or resume (a wake is a resume with a prompt)
    family: str        # claude, codex, pi or agy
    harness: str       # the harness's name in this universe
    # The harness executable's (major, minor, patch), when it could be read. An adapter may pass a function
    # instead: launch_plan calls it only when a plugin here has an entry or contribution for this harness.
    version: object = None
    bridge: bool = False           # whether the launch uses mv2's bridge (the Claude mod, Pi's extension, Codex's relay)


@dataclass(frozen=True)
class Contribution:
    """What a plugin adds to one launch. Every field is optional."""
    environment: dict = field(default_factory=dict)
    claude_settings: dict = field(default_factory=dict)
    # Both are the plugin's outcome, shown as the plugin's (the launch's plugins record, mv2 inspect, the inspector's
    # Plugins line), never in the harness's own mode or fallback reason.
    problem: str | None = None  # the plugin cannot do its job in this launch
    mode: str | None = None     # how the launch runs for this plugin, e.g. "without compaction"


@dataclass
class LaunchPlan:
    """Everything the plugins on in a universe add to one launch, merged, plus what to record."""
    environment: dict = field(default_factory=dict)
    claude_plugin_dirs: list = field(default_factory=list)
    claude_settings: dict = field(default_factory=dict)
    pi_extensions: list = field(default_factory=list)
    agy_add_dirs: list = field(default_factory=list)
    codex: list = field(default_factory=list)  # (plugin name, plugin directory, HarnessEntry)
    problems: list = field(default_factory=list)
    modes: list = field(default_factory=list)  # {"plugin", "mode"}: each plugin's mode outcome
    status_items: list = field(default_factory=list)  # {"name", "plugin", "claude", "tmux"}
    plugins: dict = field(default_factory=dict)  # name -> {"version", "state", "reason"?, "informational"?, "added"?}
    error: str | None = None  # why no plugin could be considered at all
    # The plugins left out because they broke or conflicted, whose bootstrap lines go too (with_bootstrap).
    omitted: set = field(default_factory=set)
    # name -> the Offer of each plugin in this plan, for an adapter that proves it against its command. Never recorded.
    offers: dict = field(default_factory=dict)
    # The person's own settings.native_settings this plan uses: {"applied": True, "sha256": ...}, never the values.
    native_settings: dict | None = None

    def record(self):
        """runtime.json's `plugins`: what each plugin added to this launch, or why it added nothing, and the
        launch's plugin problems (a plugin left out because it broke) and mode outcomes, which mv2 inspect and the
        inspector show as the plugins'. The harness's own native_mode never carries them."""
        return {"plugins": self.plugins, "status_items": self.status_items,
                **({"problems": list(self.problems)} if self.problems else {}),
                **({"modes": [dict(item) for item in self.modes]} if self.modes else {}),
                **({"native_settings": dict(self.native_settings)} if self.native_settings else {}),
                **({"error": self.error} if self.error else {})}

    def skip(self, name, reason, failure=True):
        """Leave a plugin out of this launch. A failure is a problem of the launch; a plugin that only doesn't fit
        it (a version, a plain launch) is recorded as informational."""
        entry = self.plugins.setdefault(name, {})
        entry.update(state="skipped", reason=reason)
        if failure:
            # Shown where the launch's own problems are, not only in runtime.json: a session that runs without a
            # plugin it relies on says so.
            self.omitted.add(name)
            self.problems.append(f"plugin {name} was left out: {reason}")
        else:
            entry["informational"] = True


def native_settings_hash(settings):
    """The SHA-256 a launch records for a harness definition's settings.native_settings (1.23), as lowercase hex, so
    a plugin can tell whether the settings it knows are the ones that launch used. It is taken over the object as
    written, before any plugin's additions, as JSON with sorted keys, no spaces, and other than ASCII as \\uXXXX."""
    text = json.dumps(settings, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Offer:
    """What one plugin would add to this launch, all of it or nothing."""
    name: str
    version: str | None = None
    environment: dict = field(default_factory=dict)
    claude_settings: dict = field(default_factory=dict)
    claude_plugin_dirs: tuple = ()
    pi_extensions: tuple = ()
    agy_add_dirs: tuple = ()
    codex: tuple = ()           # (plugin name, plugin directory, HarnessEntry)
    unfit: tuple = ()           # why an entry of it does not fit this launch
    problems: tuple = ()
    modes: tuple = ()
    # Single items left out because mv2 or the harness definition sets them: {"key", "by"}. The rest still applies.
    overridden: tuple = ()

    @property
    def whole(self):
        """Whether it offers something, and everything the plugin wanted for this launch: no entry that doesn't fit,
        no item overridden, and no problem of its own."""
        adds = (self.environment, self.claude_settings, self.claude_plugin_dirs, self.pi_extensions, self.agy_add_dirs,
                self.codex)
        return any(adds) and not (self.unfit or self.overridden or self.problems)


class Omit(Exception):
    """A plugin left out of one launch. `failure`: it broke (raised, timed out, returned something unusable,
    conflicted), rather than not fitting this launch (version, bridge, a plain launch)."""
    def __init__(self, reason, failure=True):
        super().__init__(reason)
        self.failure = failure


class TooMuch(LaunchRefused):
    """The plugins of one launch together add more than a program can safely be started with."""


class Loosened(LaunchRefused):
    """One plugin of a launch would loosen the limits another sets for the agent."""


class Unproved(LaunchRefused):
    """An adapter's settings check could not finish, and starting anyway could lose limits that were set."""


class OutOfTime(Exception):
    """An adapter's settings check used up the time this launch has for it."""


class LaunchChecks:
    """What an adapter checks about the plugins of one launch; each default passes everything. One per prepared mode.

    `additive` names the native settings paths whose lists may be joined ("*" stands for one key), `reserved` the
    environment variables the harness definition removes or this mode owns. Other lists and values must agree.
    """
    additive = ()
    reserved = frozenset()

    @property
    def problems(self):
        """What a check says of this launch itself, such as that it could not finish: a list the plan's problems get,
        never a plugin's."""
        return self.__dict__.setdefault("_problems", [])

    def check(self, offer):
        """The offer, or a copy without the items mv2 or the harness definition overrides (listed in `overridden`).
        Raises Omit to leave the plugin out."""
        return offer

    def compare(self, one, other):
        """The keys two offers disagree on, beyond the environment and Claude settings, which core compares."""
        return ()

    def limits(self, offer):
        """Whether this offer limits what the agent may do (a sandbox, say), so no other plugin may loosen that."""
        return False

    def protects(self, offer):
        """Whether this offer sets anything that must not be lost when planning fails: any limit, not only those
        another plugin could loosen. An error counts as yes."""
        return self.limits(offer)

    def loosens(self, limiting, other):
        """The keys `other` sets that would loosen the limits `limiting` sets for the agent, over what mv2 and the
        person set. Any refuses the launch, naming both plugins, and so does an error. Asked of each other offer
        when limits(limiting)."""
        return ()

    def needs_validation(self, offer):
        """Whether validate() must see this offer."""
        return bool(offer.claude_settings)

    def validate(self, offers):
        """Why the native program would not take the base settings with these offers, or None. Called with no offer
        first: that is what mv2 and the person set. Raises OutOfTime, which leaves out the plugins it was about, or
        Unproved, which refuses the launch; nothing else it raises does."""
        return None

    def leaving_out(self, reasons):
        """Called once, when validate() is why plugins are about to be left out: {name: reason} of them all. Raises
        Unproved to refuse the launch instead, as when one of them sets limits; any other error refuses it too."""


# The lists in Claude Code's settings that mv2 joins; a plugin's other lists must agree. Until an adapter gives its
# own checks.
CLAUDE_LISTS = (("hooks", "*"), ("permissions", "allow"), ("permissions", "ask"), ("permissions", "deny"),
                ("permissions", "additionalDirectories"))


class _Paths(tuple):
    """Settings paths for merge_native_settings, where "*" in one stands for any key."""
    def __contains__(self, path):
        return any(len(known) == len(path) and all(a in ("*", b) for a, b in zip(known, path)) for known in self)


def _same(one, other):
    return json.dumps(one, sort_keys=True) == json.dumps(other, sort_keys=True)


def _disagreements(one, other, additive, path=()):
    """The dotted paths two settings objects set to values that cannot both hold."""
    found = []
    for key in sorted(set(one) & set(other)):
        here = (*path, key)
        if isinstance(one[key], dict) and isinstance(other[key], dict):
            found += _disagreements(one[key], other[key], additive, here)
        elif not _same(one[key], other[key]) and not (
                here in additive and isinstance(one[key], list) and isinstance(other[key], list)):
            found.append(".".join(here))
    return found


def _native_environment(settings):
    """The variables a Claude settings object sets for the session and its tools."""
    value = settings.get("env")
    return value if isinstance(value, dict) else {}


def launch_plan(info, base_settings=None, base_environment=None, *, checks=None, answers=None, native_settings=None):
    """The LaunchPlan of the plugins on in `info.universe` for this launch.

    `base_settings` and `base_environment` are what mv2, the adapter and the
    harness definition set: they never change, and a plugin that would change
    them is left out. Equal values agree. Two plugins that want different
    values are both left out. `claude_settings` and `environment` in the plan
    are the merged result, base included; a plugin's entries in a list that
    may be joined come after the base's, in plugin-name order. Plugins' Claude
    settings reach only a bridged launch (a plain one passes only the
    adapter's own --settings); a plugin that sets them in a plain launch is
    recorded as skipped.

    Each manifest entry fits the launch (harness version, bridge) on its own,
    and one that does not is recorded as `unfit`. A plugin none of whose
    entries for this harness fit is left out entirely, contributions included.

    `checks` is the adapter's LaunchChecks. `answers` keeps what each plugin
    answered, per mode: preparing a launch again asks no plugin twice.
    `native_settings` is the harness definition's own object, recorded by hash.
    LaunchRefused means the adapter's checks refuse what mv2 and the person
    set, that one plugin would loosen the limits another sets for the agent,
    that a check could not finish and limits could be lost (Unproved), or that
    there is too much to start a program with: from the plugins
    together, or in all Claude settings. No single plugin can make this raise
    on its own, except that one which sets limits can be what Unproved protects.
    """
    checks = checks or LaunchChecks()
    answers = {} if answers is None else answers
    said = []  # what the checks say of the base alone

    def empty():
        plan = LaunchPlan(problems=list(said), environment=dict(base_environment or {}),
                          claude_settings=dict(base_settings or {}))
        if native_settings:
            plan.native_settings = {"applied": True, "sha256": native_settings_hash(native_settings)}
        return plan

    if getattr(info, "family", None) == "claude":
        _base_fits(base_settings or {})
    # What the person set is proved first, so no plugin's check can use up its time.
    try:
        reason = checks.validate(())
    except OutOfTime:
        raise LaunchRefused("the harness settings could not be checked in time; try again") from None
    if reason:
        raise LaunchRefused(reason)
    said += dict.fromkeys(checks.problems)
    plan = empty()
    if loader.safe_mode():
        return plan
    try:
        if isinstance(info, Exception):  # plan_for could not tell which agent this is
            raise info
        return _launch_plan(info, plan, checks, answers)
    except (TooMuch, Loosened, Unproved) as error:
        raise _off_is_not_enough(error, info) from None
    except Exception as error:  # discovery itself failed: the launch goes on as the adapter made it
        try:
            _limits_not_lost(info, checks, answers, error)
        except Unproved as refusal:
            raise _off_is_not_enough(refusal, info) from None
        plan = empty()
        plan.error = f"plugins were left out of this launch: {type(error).__name__}: {error}"
        return plan


def _off_is_not_enough(error, info):
    """This refusal, saying also what it takes when it suggests turning off a plugin that is required here."""
    from . import requirements
    text = str(error)
    if "mv2 plugins disable" not in text or isinstance(info, Exception):
        return error
    try:
        required = requirements.required_by(info.universe)
    except LaunchRefused:
        return error
    hints = [f"{name} is required here, so turning it off is not enough: run "
             + " and ".join(f"mv2 -u {shlex.quote(str(where))} plugins require {name} --off" for where in universes)
             + " too" for name, universes in sorted(required.items())
             if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text) and f"{name} is required here" not in text]
    return type(error)(". ".join([text.rstrip("."), *hints])) if hints else error


def _limits_not_lost(info, checks, answers, error):
    """Planning failed with `error`, so no plugin takes part. Raises Unproved when one that had answered for this kind
    of launch sets limits."""
    names = set()
    for (family, bridge, name), (contributions, failed) in answers.items():
        ours = isinstance(info, Exception) or (family, bridge) == (info.family, bool(info.bridge))
        if not ours or failed or (family == "claude" and not bridge):  # a plain Claude launch takes no settings
            continue
        try:
            if any(checks.protects(Offer(name, environment=dict(found.environment),
                                         claude_settings=dict(found.claude_settings))) for found in contributions):
                names.add(name)
        except Exception:  # can't be told
            names.add(name)
    if names:
        raise Unproved(f"The plugins of this launch could not be planned ({type(error).__name__}), and the limits that "
                       f"{' and '.join(sorted(names))} set{'s' * (len(names) == 1)} for the agent would be lost. Try "
                       "again. To start without those limits, run "
                       + " and ".join(f"mv2 plugins disable {name}" for name in sorted(names)))


def _unusable(root, family, taking_part):
    """{name: (version, why) or None} of the plugins on here that cannot take part: settings that cannot be used, code
    that failed to load, or code that had not loaded when the launch stopped waiting (`taking_part` names those that
    had). (version, why) for those that would have added to a `family` launch (one with no code loaded counts when it
    extends `launch` or ships something for that harness), None for the rest."""
    found = {}
    for entry in loader.entries(root):
        if entry.usable and entry.state != "unusable" and entry.manifest is not None and entry.name not in taking_part:
            # Not loaded after what this launch waits (a plugin that hung before is waited for briefly). Its load may
            # have ended since, either way.
            contributes = entry.manifest.harnesses.get(family) or "launch" in entry.manifest.extends
            why = ("it is still loading: its import or register() has not finished" if loader.loading(entry)
                   else "its load ended too late for this launch")
            found[entry.name] = (entry.manifest.version, why) if contributes else None
            continue
        if not entry.on or entry.state not in ("unusable", "failed") or entry.manifest is None:
            continue
        if entry.state == "unusable":
            contributes = entry.manifest.harnesses.get(family) or (
                entry.loaded is not None and entry.loaded.registrations.launch.get(family))
            why = loader.UNUSABLE + (entry.problem or "").split(loader.UNUSABLE, 1)[-1]
        else:
            contributes = entry.manifest.harnesses.get(family) or "launch" in entry.manifest.extends
            why = "it failed to load: " + (entry.problem or "").split(" failed to load: ", 1)[-1]
        found[entry.name] = (entry.manifest.version, why) if contributes else None
    return found


def _launch_plan(info, plan, checks, answers):
    base = list(plan.problems)  # said of the base, which a later check may clear
    active = loader.active(info.universe)
    # A plugin's own settings check runs once its code is loaded, which active() has just done: one whose settings
    # cannot be used here is left out of the launch, and the launch says why, as for a plugin that broke.
    unusable = _unusable(info.universe, info.family, {loaded.name for loaded in active})
    active = [loaded for loaded in active if loaded.name not in unusable]
    for name, (version, why) in sorted((name, found) for name, found in unusable.items() if found):
        plan.plugins[name] = {"version": version}
        plan.skip(name, why)
    if callable(info.version):
        wanted = any(loaded.manifest.harnesses.get(info.family) or loaded.registrations.launch.get(info.family)
                     for loaded in active)
        try:
            version = info.version() if wanted else None
        except Exception:
            version = None
        info = replace(info, version=version)
    additive = _Paths(checks.additive or (CLAUDE_LISTS if info.family == "claude" else ()))
    offers = []
    for loaded in sorted(active, key=lambda item: item.name):
        if not loaded.manifest.harnesses.get(info.family) and not loaded.registrations.launch.get(info.family):
            continue
        plan.plugins.setdefault(loaded.name, {"version": loaded.manifest.version, "state": "loaded"})
        try:
            offer = _offer(loaded, info, answers, additive)
            _against_base(offer, plan, checks, additive)
            offers.append(checks.check(offer))
        except Omit as omit:
            plan.skip(loaded.name, str(omit), omit.failure)
        except Exception as error:  # whatever one plugin answers, the others keep their place
            plan.skip(loaded.name, f"its launch contribution could not be checked: {type(error).__name__}")
    # Before plugins that disagree are left out: that could take the limits with them.
    offers = _limits_hold(offers, plan, checks)
    offers = _agreeing(offers, plan, checks, additive)
    _fits(offers, plan, additive, info.family)
    for offer in _validated(offers, plan, checks):
        _apply(offer, plan, additive)
    said = list(dict.fromkeys(checks.problems))
    plan.problems[:] = [problem for problem in plan.problems if problem not in base or problem in said]
    plan.problems.extend(problem for problem in said if problem not in plan.problems)
    # A known plugin's old settings wait while it is not installed: the launch says so rather than run quietly
    # without it.
    from . import KNOWN, not_installed, not_installed_message
    for name, legacy in not_installed(info.universe) if isinstance(info.universe, (str, Path)) else ():
        if info.family in KNOWN[name]["families"]:
            plan.problems.append(not_installed_message(name, legacy))
    # Status-line items only of the plugins that take part in this launch: one left out shows none, and an item
    # file an earlier launch left behind is removed, so the line never shows what nobody updates.
    taking_part = [loaded for loaded in active if plan.plugins.get(loaded.name, {}).get("state") != "skipped"]
    plan.status_items = declared_items(info.universe, taking_part)
    return plan


def _offer(loaded, info, answers, additive):
    """One plugin's Offer for this launch. Raises Omit."""
    manifest, added, unfit = loaded.manifest, {}, []
    for entry in manifest.harnesses.get(info.family, ()):
        # Each entry fits this launch or not on its own: a plugin may ship one per version or mode.
        # The bridge first: a plain Claude launch loads no plugin folder, and asks for no version.
        if not info.bridge and (info.family == "claude" or entry.needs_bridge and info.family != "codex"):
            reason = "needs mv2's bridge, which this launch does not use"
        else:
            reason = entry.fits(info.version)
        if reason is not None:
            unfit.append(reason)
        elif info.family == "codex":
            added.setdefault("codex", []).append((loaded.name, Path(manifest.directory), entry))
        else:
            kind = {"claude": "claude_plugin_dirs", "pi": "pi_extensions", "agy": "agy_add_dirs"}[info.family]
            added.setdefault(kind, []).append(str(Path(manifest.directory, entry.path).resolve()))
    if unfit and not added:
        # Nothing of it fits this launch: its contributions stay out too, so a guard never
        # comes without the hook it guards.
        raise Omit("; ".join(dict.fromkeys(unfit)), failure=False)
    # Launch contributions and harness extensions act (1.13): a plugin granted less here is left out,
    # visibly, as one that broke.
    try:
        level = loader.access_level(info.universe, loader.entry(info.universe, loaded.name))
    except loader.PluginError:
        level = None
    if level != "act":
        raise Omit(f"it has {level or 'no'} access here; launch contributions need act"
                   + (f" ({loader.raise_hint(info.universe, loaded.name, 'act')})" if level else ""))
    environment, settings, contributions = {}, {}, _answer(loaded, info, answers)
    for contribution in contributions:
        for key, value in contribution.environment.items():
            if not may_set(loaded.name, key) or not _startable(value):
                raise Omit(f"it may not set the environment variable {key!r}")
            if environment.get(key, value) != value:
                raise Omit(f"its own launch contributions set {key} differently")
            environment[key] = value
        if contribution.claude_settings:
            if info.family != "claude" or not info.bridge:
                raise Omit("it sets Claude settings, which only a bridged Claude launch takes",
                           failure=info.family != "claude")
            settings = _merged(settings, contribution.claude_settings, additive,
                               "its own launch contributions set {} differently")
    for key, value in _native_environment(settings).items():
        if environment.get(key, value) != value:
            raise Omit(f"its own launch contributions set {key} differently")
    _within_own_limit(environment, settings)  # all its answers together: several handlers get no more than one
    return Offer(loaded.name, manifest.version, environment, settings, unfit=tuple(dict.fromkeys(unfit)),
                 problems=tuple(item.problem for item in contributions if item.problem),
                 modes=tuple(item.mode for item in contributions if item.mode),
                 **{kind: tuple(values) for kind, values in added.items()})


def _answer(loaded, info, answers):
    """What a plugin's contributors return for this launch's mode, asked once and kept. Raises Omit."""
    key = (info.family, bool(info.bridge), loaded.name)
    if key not in answers:
        contributions, failed = [], None
        what = f"launch {info.family}"
        for function in loaded.registrations.launch.get(info.family, []):
            outcome = loader.guarded(loaded, what, function, info, root=info.universe,
                                     timeout=loader.SYNCHRONOUS_BUDGET)
            result = outcome.value
            try:
                if outcome.state != "ok":
                    # Its own error text can hold a secret, and launch records are read by other agents: only the
                    # kind goes here. The text is in its errors.log.
                    kind = {"timeout": f"it took longer than {loader.SYNCHRONOUS_BUDGET:g} s",
                            "busy": "an earlier call is still running"}.get(outcome.state) or (
                        (outcome.error or "").removeprefix(what + ": ").split(":")[0] or "unknown")
                    raise Omit(f"its launch contribution failed: {kind} (see its errors.log)")
                if result is not None and not isinstance(result, Contribution):
                    raise Omit("its launch contribution must return api.Contribution or None")
                if result is not None:
                    contributions.append(_check_contribution(result))
            except Omit as omit:
                failed = str(omit)
                break
            except Exception as error:
                failed = f"its launch contribution could not be checked: {type(error).__name__}"
                break
        answers[key] = (contributions, failed)
    contributions, failed = answers[key]
    if failed:
        raise Omit(failed)
    return contributions


def _merged(base, extra, additive, reason):
    """`base` with a settings object added. Raises Omit naming the first key they set differently, never a value."""
    from ..harnesses.launch_config import merge_native_settings
    clash = _disagreements(base, extra, additive)
    if clash:
        raise Omit(reason.format(clash[0]))
    return merge_native_settings(base, extra, additive=additive)


def _against_base(offer, plan, checks, additive):
    """Leave out an offer that would change what mv2 or the harness definition sets or removes. Raises Omit."""
    native = _native_environment(offer.claude_settings)
    if "env" in offer.claude_settings and not isinstance(offer.claude_settings["env"], dict):
        raise Omit("its Claude settings' env must be an object")
    for key, value in native.items():
        # Claude gives these to the session and its tools: the same variables stay out of a plugin's reach here.
        if not may_set(offer.name, key) or not _startable(value):
            raise Omit(f"its Claude settings may not set the environment variable {key!r}")
    theirs = _native_environment(plan.claude_settings)
    for key, value in (*offer.environment.items(), *native.items()):
        if key in checks.reserved:
            raise Omit(f"the harness removes {key}")
        # Both ways to set a variable reach the session, so each is held against both.
        if plan.environment.get(key, value) != value or theirs.get(key, value) != value:
            raise Omit(f"the harness already sets {key}")
    _merged(plan.claude_settings, offer.claude_settings, additive, "mv2 or the harness already sets {} differently")


def _limits_hold(offers, plan, checks):
    """The offers, after refusing a launch in which one plugin would loosen the limits another sets (the user's
    decision of 2026-12-02). So is one where that can't be checked; a plugin whose own limits can't be told is left
    out, as one that can't be checked. Without a plugin that sets limits nothing is refused. Raises Loosened."""
    limiting, kept = [], []
    for offer in offers:
        try:
            limits = checks.limits(offer)
        except Exception as error:
            plan.skip(offer.name, f"its launch contribution could not be checked: {type(error).__name__}")
            continue
        kept.append(offer)
        if limits:
            limiting.append(offer)
    for one in limiting:
        for other in kept:
            if other is one:
                continue
            off = (f"so it was not started. Turn one of them off: mv2 plugins disable {other.name}, or mv2 plugins "
                   f"disable {one.name}")
            would = f"plugin {other.name} would loosen the limits plugin {one.name} sets for this agent"
            try:
                keys = ", ".join(dict.fromkeys(checks.loosens(one, other)))
            except Exception as error:
                raise Loosened(f"mv2 could not check whether {would} ({type(error).__name__}), {off}") from None
            if keys:
                raise Loosened(f"P{would[1:]} ({keys}), {off}")
    return kept


def _agreeing(offers, plan, checks, additive):
    """The offers that agree with every other: both of each pair that disagree are left out, whatever their names."""
    against = {}  # name -> {other name: keys}
    for one, other in combinations(offers, 2):
        keys = []
        try:
            mine = {**_native_environment(one.claude_settings), **one.environment}
            theirs = {**_native_environment(other.claude_settings), **other.environment}
            keys += [key for key in sorted(set(mine) & set(theirs)) if mine[key] != theirs[key]]
            keys += [key for key in _disagreements(one.claude_settings, other.claude_settings, additive) if not (
                key.startswith("env.") and key[4:] in keys)]
            keys += checks.compare(one, other)
        except Exception as error:
            keys.append(f"something that could not be compared ({type(error).__name__})")
        if keys:
            against.setdefault(one.name, {})[other.name] = keys
            against.setdefault(other.name, {})[one.name] = keys
    for name, others in against.items():
        plan.skip(name, "; ".join(f"it and {other} set {', '.join(dict.fromkeys(keys))} differently, so both were "
                                  "left out" for other, keys in sorted(others.items())))
    return [offer for offer in offers if offer.name not in against]


def _kib(size):
    return f"{-(-size // 1024)} KiB"


def _base_fits(settings):
    """Refuse a launch whose own settings, before any plugin's, are longer than one argument may be. Raises TooMuch."""
    size = len(json.dumps(settings))
    if size > ARGUMENT_BYTES:
        raise TooMuch(f"The Claude settings of this launch are {_kib(size)}, more than the "
                      f"{ARGUMENT_BYTES // 1024} KiB this system can start a program with: {_kib(size)} from mv2 and the harness definition. Make "
                      "the harness definition's settings smaller")


def _fits(offers, plan, additive, family):
    """Refuse a launch whose plugins together add too much (the user's decision of 2026-12-02): what would really be
    in it beyond the base, so a value several plugins agree on counts once. Also one whose whole Claude settings,
    the base's included, are longer than one argument may be. Before the adapter's own check, which starts the
    program with the same settings. Raises TooMuch."""
    settings, environment = plan.claude_settings, {}
    for offer in offers:
        settings = _merged(settings, offer.claude_settings, additive, "{}")
        environment.update((key, value) for key, value in offer.environment.items() if key not in plan.environment)
    base, whole = len(json.dumps(plan.claude_settings)), len(json.dumps(settings))

    def each(own):
        return ", ".join(f"{offer.name} ({_kib(own(offer))})" for offer in offers if own(offer))

    def own_settings(offer):
        return len(json.dumps(offer.claude_settings)) if offer.claude_settings else 0

    for what, added, own in (("settings", whole - base, own_settings),
                             ("variables", _environment_bytes(environment),
                              lambda offer: _environment_bytes(offer.environment))):
        if added > TOTAL_BYTES:
            raise TooMuch(f"The plugins here add {_kib(added)} of {what} to this launch, more than the "
                          f"{TOTAL_BYTES // 1024} KiB that is safe to start a program with: {each(own)}. Turn one off "
                          "with mv2 plugins disable NAME")
    if family == "claude" and whole > ARGUMENT_BYTES:
        raise TooMuch(f"The Claude settings of this launch are {_kib(whole)}, more than the "
                      f"{ARGUMENT_BYTES // 1024} KiB this system can start a program with: {_kib(base)} from mv2 and the harness definition, and "
                      f"{_kib(whole - base)} from plugins: {each(own_settings)}. Make the harness definition's settings "
                      "smaller, or turn a plugin off with mv2 plugins disable NAME")


def _validated(offers, plan, checks):
    """The offers the native program takes together. A bad one is found by itself, so it costs only itself."""
    asked = [offer for offer in offers if checks.needs_validation(offer)]
    if not asked:
        return offers
    out = {}  # name -> reason

    def refused(group):
        try:
            return checks.validate(tuple(group))
        except (OutOfTime, Unproved):
            raise
        except Exception as error:
            return f"the settings check failed: {type(error).__name__}"

    try:
        together = refused(asked)
        if together:
            for offer in asked if len(asked) > 1 else ():
                reason = refused([offer])
                if reason:
                    out[offer.name] = reason
            rest = [offer for offer in asked if offer.name not in out]
            if len(asked) == 1:
                out[asked[0].name] = together
            elif len(rest) > 1 and (not out or refused(rest)):
                names = ", ".join(offer.name for offer in rest)
                out.update((offer.name, f"the harness does not take the settings of {names} together")
                           for offer in rest)
    except OutOfTime:
        # One that passed alone is not proved beside the others, and picking one would make its name decide.
        out.update((offer.name, "its settings could not be checked in time") for offer in asked
                   if offer.name not in out)
    if out:
        try:
            checks.leaving_out(dict(sorted(out.items())))
        except Unproved:
            raise
        except Exception as error:  # limits could be lost, so it refuses
            raise Unproved(f"Whether the launch can go on without {', '.join(sorted(out))} could not be told: "
                           f"{type(error).__name__}") from None
    for name, reason in sorted(out.items()):
        plan.skip(name, reason)
    return [offer for offer in offers if offer.name not in out]


def _apply(offer, plan, additive):
    """Add an accepted offer to the plan. `added` names only what is really in it."""
    record = plan.plugins[offer.name]
    plan.offers[offer.name] = offer
    if offer.unfit:
        record["unfit"] = list(offer.unfit)
    added = [kind for kind in ("claude_plugin_dirs", "pi_extensions", "agy_add_dirs", "codex") if getattr(offer, kind)]
    for kind in added:
        getattr(plan, kind).extend(getattr(offer, kind))
    plan.environment.update(offer.environment)
    plan.claude_settings = _merged(plan.claude_settings, offer.claude_settings, additive, "{}")
    plan.problems.extend(offer.problems)
    plan.modes.extend({"plugin": offer.name, "mode": mode} for mode in offer.modes)
    record["added"] = sorted([*added, *(["environment"] if offer.environment else []),
                              *(["claude_settings"] if offer.claude_settings else [])])
    if offer.overridden:
        record["overridden"] = [dict(item) for item in offer.overridden]
    if offer.problems:
        record["problem"] = "; ".join(offer.problems)
    if offer.modes:
        record["mode"] = " ".join(offer.modes)


_versions = {}


def version_of(executable):
    """(major, minor, patch) from `EXECUTABLE --version`; None when it cannot be told.

    Asked again only when the binary changes (its resolved path, time or size),
    so an update in place is seen by a long-running dashboard. A probe that
    fails is not kept: the next launch asks again."""
    path = shutil.which(executable)
    if path is None:
        return None
    try:
        real = os.path.realpath(path)
        status = os.stat(real)
    except OSError:
        return None
    key = (real, status.st_mtime_ns, status.st_size)
    if key not in _versions:
        try:
            result = subprocess.run([path, "--version"], stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        found = re.search(r"(\d+)\.(\d+)\.(\d+)", result.stdout) if result.returncode == 0 else None
        if found is None:
            return None
        _versions[key] = tuple(int(part) for part in found.groups())
    return _versions[key]


def universe_of(agent_dir):
    """The universe an agent directory belongs to, or None outside one."""
    if not agent_dir:
        return None
    directory = Path(agent_dir)
    root = directory.parent.parent.parent
    if directory.parent.name != "agents" or not is_file_replaced(root / "universe.json"):
        return None
    return root


def plan_for(context, family, harness, version=None, bridge=False, base_settings=None, base_environment=None, *,
             checks=None, native_settings=None):
    """launch_plan for an adapter's LaunchContext, with the answers its plugins gave earlier in the same launch.

    An agent outside a universe gets the bundled plugins that are on by default."""
    try:
        root = universe_of(context.values.get("agent_dir"))
        info = LaunchInfo(root, context.values.get("agent_id", ""), context.values.get("name", ""), context.mode,
                          family, harness, version, bridge)
    except Exception as error:
        info = error
    return launch_plan(info, base_settings, base_environment, checks=checks,
                       answers=getattr(context, "plugin_answers", None), native_settings=native_settings)


# What plugins may add to a launch (the user's decision of 2026-12-02): a program can't be started with too much
# (Linux: 128 KiB for one argument, and all Claude settings are one; macOS: about 1 MiB in all). A plugin over its
# own limit is left out. All of them over the total, of settings or of variables, refuse the launch.
ANSWER_BYTES = 32 * 1024
TOTAL_BYTES = 96 * 1024


def _argument_bytes(platform):
    """The longest text this system certainly starts a program with as one argument. Linux takes 128 KiB with the
    byte that ends it; macOS takes 512 KiB, and about 1 MiB of everything together."""
    return 128 * 1024 - 1 if platform.startswith("linux") else 512 * 1024


ARGUMENT_BYTES = _argument_bytes(sys.platform)
ANSWER_DEPTH = 64  # settings nested deeper are refused, before Python's own limit is near


def _encodes(text):
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


def _startable(value):
    """Whether a program can be started with this variable value."""
    return isinstance(value, str) and "\0" not in value and _encodes(value)


def _environment_bytes(environment):
    return sum(len(text.encode(errors="surrogatepass")) for item in environment.items() for text in item
               if isinstance(text, str))


def _within_own_limit(environment, settings):
    """Raises Omit when one plugin's variables or settings are over its limit."""
    if _environment_bytes(environment) > ANSWER_BYTES:
        raise Omit("its contribution's environment must be at most 32 KiB")
    if len(json.dumps(settings)) > ANSWER_BYTES:
        raise Omit("its contribution's claude_settings must be at most 32 KiB")


def _json_copy(value):
    """A plain copy of a JSON object a plugin returned. Raises ValueError for anything JSON can't say, OverflowError
    for too much of it."""
    left, waiting = ANSWER_BYTES, [(value, 1)]
    while waiting:  # by hand: a plugin's own nesting, loops and repeats must not decide how far this goes
        item, depth = waiting.pop()
        left -= 1
        if left < 0:
            raise OverflowError
        if depth > ANSWER_DEPTH:
            raise ValueError("too deep")
        if isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                raise ValueError("a key that isn't text")
            waiting += [(key, depth) for key in item] + [(found, depth + 1) for found in item.values()]
        elif isinstance(item, (list, tuple)):
            waiting += [(found, depth + 1) for found in item]
        elif isinstance(item, str) and not _encodes(item):
            raise ValueError("text that isn't valid")
    return json.loads(json.dumps(value, allow_nan=False))


def _check_contribution(contribution):
    """A plain copy of a Contribution, so nothing the plugin does later changes the kept answer. Raises Omit naming
    the first field that cannot be used."""
    environment, settings = contribution.environment, contribution.claude_settings
    if not isinstance(environment, dict):
        raise Omit("its contribution's environment must be a dict of strings")
    if not isinstance(settings, dict):
        raise Omit("its contribution's claude_settings must be a dict")
    environment = dict(environment)
    try:
        settings = _json_copy(settings)
        _within_own_limit(environment, settings)
    except OverflowError:
        raise Omit("its contribution's claude_settings must be at most 32 KiB") from None
    except (TypeError, ValueError, RecursionError):
        raise Omit("its contribution's claude_settings must be JSON") from None
    shown = {}
    for name in ("problem", "mode"):
        value = getattr(contribution, name)
        if value is not None and (not isinstance(value, str) or not value.strip() or not _encodes(value)):
            raise Omit(f"its contribution's {name} must be text or None")
        shown[name] = value
    return Contribution(environment, settings, **shown)


_FAILED = object()


@dataclass(frozen=True)
class SessionInfo:
    """The session a capability or usage contribution is asked about."""
    universe: Path
    agent_id: str
    harness: str
    family: str
    native_id: str | None = None
    launch_id: str | None = None
    state: str = "unknown"
    native_mode: dict | None = None
    plugins: dict | None = None  # this launch's runtime.json `plugins` record
    # The agent's current workspace as properties.json records it (saved on every launch; the core
    # SessionHandle's), or None when none is recorded (1.11).
    workspace: str | None = None

    @property
    def native_settings(self):
        """What this launch used of its harness definition's settings.native_settings (1.23): {"applied": True,
        "sha256": HASH}, to compare with api.native_settings_hash() of the object you know, or None. It says which
        settings mv2 gave the harness, never their values, and not what the harness then decided."""
        found = self.plugins.get("native_settings") if isinstance(self.plugins, dict) else None
        if not isinstance(found, dict) or found.get("applied") is not True or not isinstance(found.get("sha256"), str):
            return None
        return {"applied": True, "sha256": found["sha256"]}

    @property
    def directory(self):
        return self.universe / "state" / "agents" / self.agent_id


def session_info(session, family, runtime=None):
    """SessionInfo for a core SessionHandle (its session_file lies in the agent's directory)."""
    directory = Path(session.session_file).parent
    return SessionInfo(directory.parent.parent.parent, session.agent_id, session.harness, family or "",
                       session.native_id, session.launch_id, session.state,
                       dict(session.native_mode) if session.native_mode else None,
                       (runtime or {}).get("plugins"), session.workspace or None)


def capabilities(info, taken):
    """{name: (state, reason, mechanism)} plugins on here add; names in `taken` (core's) are refused."""
    result = {}
    for loaded in loader.active(info.universe):
        for name, function in loaded.registrations.capabilities.items():
            if name in taken or name in result:
                loader.record(loaded, f"capability {name}", ValueError("another owner already answers it"), info.universe)
                continue
            answer = loader.guard(loaded, f"capability {name}", function, info, root=info.universe,
                                  default=None, timeout=loader.SYNCHRONOUS_BUDGET)
            if answer is None:
                answer = ("error", f"plugin {loaded.name} could not answer", None)
            result[name] = answer
    return result


def declared_items(root, active):
    """The status-line items of the plugins on here: [{"name", "plugin", "claude", "tmux"}].

    An item named after a plugin belongs to that plugin alone (compaction's
    `compaction`), a name two plugins declare is shown for neither, and one core
    took after 1.8 (LATER_CORE_ITEMS) is core's; all are in item_conflicts(), for doctor."""
    names = {found.name for found in loader.entries(root)} if root is not None else {loaded.name for loaded in active}
    owners = {}
    for loaded in active:
        for item in loaded.manifest.statusline:
            if item.name in LATER_CORE_ITEMS or item.name in names and item.name != loaded.name:
                continue
            owners.setdefault(item.name, []).append((loaded, item))
    return [{"name": item.name, "plugin": loaded.name, "claude": item.claude, "tmux": item.tmux}
            for found in owners.values() if len(found) == 1 for loaded, item in found]


def item_conflicts(root):
    """Sentences for status-line items that are not shown because of their name. Manifests only: no plugin code."""
    found_here = loader.entries(root)
    names = {found.name for found in found_here}
    problems, owners = [], {}
    for loaded in (found for found in found_here if found.usable):
        for item in loaded.manifest.statusline:
            if item.name in LATER_CORE_ITEMS:
                problems.append(f"{loaded.name}'s status-line item {item.name!r} is not shown: "
                                f"mv2 draws that item itself now; rename it")
            elif item.name in names and item.name != loaded.name:
                problems.append(f"{loaded.name}'s status-line item {item.name!r} is not shown: "
                                f"that name belongs to the {item.name} plugin")
            else:
                owners.setdefault(item.name, []).append(loaded.name)
    problems.extend(f"{' and '.join(plugins)} both declare the status-line item {name!r}; neither is shown"
                    for name, plugins in sorted(owners.items()) if len(plugins) > 1)
    return problems


def status_items(root):
    """The runtime.json `plugins` record of a launch whose adapter applies no plugins: its status-line items only."""
    items = [] if loader.safe_mode() else declared_items(root, loader.active(root))
    return {"plugins": {}, "status_items": items}


def adjust_usage(info, value):
    """`value` (a usage record) after every plugin's adjustment here, in plugin-name order.

    Each adjuster gets its own deep copy, so one that fails, runs out of time
    or returns something unusable (not a JSON object) changes nothing: the
    value stays as the adapter measured it or the last good adjustment left
    it, and the failure is recorded against the plugin. None means no change.

    `context` is core's measured reading and stays exactly as measured (1.13):
    an adjuster's changes to it are dropped, and what else it returns applies.
    A plugin shows an estimate of its own in a column of its own, never in place
    of what mv2 measured.
    """
    if not any(found.on and "usage" in found.manifest.extends for found in loader.declared(info.universe)):
        return value  # no plugin here adjusts usage: no trust check or import for every listed agent
    try:
        current = json.loads(json.dumps(value))
    except (TypeError, ValueError):
        return value
    changed = False
    for loaded in loader.active(info.universe):
        for function in loaded.registrations.usage:
            adjusted = loader.guard(loaded, "usage", function, info, json.loads(json.dumps(current)),
                                    root=info.universe, default=_FAILED, timeout=loader.SYNCHRONOUS_BUDGET)
            if adjusted is _FAILED or adjusted is None:
                continue
            try:
                if not isinstance(adjusted, dict):
                    raise TypeError("a usage adjustment returns the usage record (a dict) or None")
                current = json.loads(json.dumps(adjusted))
                changed = True
            except (TypeError, ValueError) as error:
                loader.record(loaded, "usage", error, info.universe)
    if not changed:
        return value
    if isinstance(value, dict) and "context" in value:
        current["context"] = json.loads(json.dumps(value["context"]))
    else:
        current.pop("context", None)
    return value if current == value else current


def item_path(agent_dir, name):
    return Path(agent_dir) / ITEMS / f"{name}.txt"


def write_item(agent_dir, name, text):
    """Write one status-line item for an agent; empty text removes it. One line, at most 200 characters."""
    path = item_path(agent_dir, name)
    text = " ".join(str(text or "").split())[:ITEM_LENGTH]
    if not text:
        path.unlink(missing_ok=True)
        return
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        agent_files.ensure_dir(path.parent)  # never the agent's folder: a removed agent gets nothing written
        temporary.write_text(text + "\n")
        temporary.replace(path)
    except FileNotFoundError:
        return


def as_json(plan):
    return json.dumps(plan.record())
