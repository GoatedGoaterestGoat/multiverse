"""The harness side of plugins: what a launch adds, capabilities, usage and status-line items.

Core builds a launch's LaunchPlan here, before the adapter makes its command;
the adapter applies the parts its harness understands (Claude plugin
directories and settings, Pi extensions, Codex entries) and returns the
plan's record, which lifecycle stores as runtime.json `plugins`. Nothing a
plugin returns is an argv fragment: each family has fixed fields, merged by
fixed rules. An enabled plugin that should be in the launch and can't be
refuses it; one that does not fit this harness's version stays out with the
reason. What mv2 and the harness definition set always stays; two plugins that
want different values refuse the launch, so a plugin's name never decides.
"""
from contextlib import contextmanager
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

from . import access as levels, agent_files, loader
from .manifest import FAMILIES, LATER_CORE_ITEMS, NAMED_LAUNCHES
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
    problem: str | None = None  # the plugin cannot do its job in this launch, which is refused with this reason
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
    # Those a person turned on whose launch parts are all for other harnesses: name -> what is recorded. Apart from
    # `plugins`, since nothing of theirs is left out of this launch: their status lines, say, stay.
    elsewhere: dict = field(default_factory=dict)
    # The plugins the launch goes on without though something holds them back, whose bootstrap lines go too
    # (with_bootstrap).
    omitted: set = field(default_factory=set)
    # What refuses the launch: name -> why this plugin can't be in it, and (names, why) of those that can't be in it
    # together. Never recorded: a plan with any is never returned.
    broken: dict = field(default_factory=dict)
    clashes: list = field(default_factory=list)
    unread: dict = field(default_factory=dict)  # those of `broken` that only this harness's unreadable version keeps out
    lost: dict = field(default_factory=dict)  # those of `broken` that only the lost connection keeps out -> what to do
    # name -> the Offer of each plugin in this plan, for an adapter that proves it against its command. Never recorded.
    offers: dict = field(default_factory=dict)
    # The person's own settings.native_settings this plan uses: {"applied": True, "sha256": ...}, never the values.
    native_settings: dict | None = None

    def record(self):
        """runtime.json's `plugins`: what each plugin added to this launch, or why it added nothing, and the
        launch's plugin problems (a plugin its access here holds back, say) and mode outcomes, which mv2 inspect and the
        inspector show as the plugins'. The harness's own native_mode never carries them."""
        return {"plugins": {**self.elsewhere, **self.plugins}, "status_items": self.status_items,
                **({"problems": list(self.problems)} if self.problems else {}),
                **({"modes": [dict(item) for item in self.modes]} if self.modes else {}),
                **({"native_settings": dict(self.native_settings)} if self.native_settings else {}),
                **({"error": self.error} if self.error else {})}

    def skip(self, name, reason, failure=True, starts=False):
        """A plugin that isn't in this launch. With a failure the launch is refused (the user's decision of
        2026-12-02), or, when it `starts` all the same, has this as a problem. A plugin that only doesn't fit it (a
        version, a plain launch) is recorded as informational."""
        entry = self.plugins.setdefault(name, {})
        entry.update(state="skipped", reason=reason)
        if not failure:
            entry["informational"] = True
        elif starts:
            # Shown where the launch's own problems are, not only in runtime.json.
            self.omitted.add(name)
            self.problems.append(f"plugin {name} was left out: {reason}")
        else:
            self.broken[name] = reason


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
    """A plugin that isn't in one launch. `failure`: something is wrong with it (it raised, timed out, returned
    something unusable, conflicted), which refuses the launch unless it `starts` all the same; otherwise it doesn't
    fit this launch (version, bridge, a plain launch)."""
    def __init__(self, reason, failure=True, starts=False):
        super().__init__(reason)
        self.failure, self.starts = failure, starts


class Unread(Omit):
    """The harness's version could not be read, so nobody can tell whether the plugin fits."""


class Lost(Omit):
    """It needs the live connection, which this launch can't have."""


class Misfit(Omit):
    """Nothing of the plugin is for this version of the harness, or mv2 can't read which version it is."""


class BrokenPlugins(LaunchRefused):
    """Enabled plugins that should be in this launch can't be. `broken`: {name: why}; `clashes`: [(names, why)] of
    those that can't be in it together."""
    def __init__(self, text, broken=(), clashes=()):
        super().__init__(text)
        self.broken, self.clashes = dict(broken), list(clashes)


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
    # Why this plain launch has no live connection, when nobody turned it off: a plugin that a person turned on, or
    # requires, and that needs it then refuses the launch. None in a connected launch, or when the person chose plain.
    connection_lost = None
    # What a person can do about that, each as a command without a full stop ("update Claude Code").
    connection_fixes = ()
    connection_off = None  # what of the person's turned it off, such as a flag, for the note about what it costs
    # Whether a launch of this harness usually has the live connection. Where it usually has none, what plugins would
    # add to a connected launch is no problem of a plain one, unless `connection_off` says that a person turned it off.
    connection_usual = True

    def connected_version(self):
        """The version a connected launch would have, for what plugins would add to one; None when nobody asked."""
        return None

    @property
    def problems(self):
        """What a check says of this launch itself, such as that it could not finish: a list the plan's problems get,
        never a plugin's."""
        return self.__dict__.setdefault("_problems", [])

    def check(self, offer):
        """The offer, or a copy without the items mv2 or the harness definition overrides (listed in `overridden`).
        Raises Omit when the plugin can't be in this launch, which is then refused (with failure=False: when it
        doesn't fit it, and the launch goes on)."""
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
        first: that is what mv2 and the person set. A reason, or OutOfTime, refuses the launch and names the
        plugins it was about; so does anything else it raises. Unproved refuses with its own words."""
        return None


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

    An enabled plugin that should be in the launch and can't be refuses it
    (BrokenPlugins), naming each such plugin, why, and what to do.

    `base_settings` and `base_environment` are what mv2, the adapter and the
    harness definition set: they never change, and a plugin that would change
    them can't be in the launch. Equal values agree. Two plugins that want
    different values can't be in it together. `claude_settings` and `environment` in the plan
    are the merged result, base included; a plugin's entries in a list that
    may be joined come after the base's, in plugin-name order. Plugins' Claude
    settings reach only a bridged launch (a plain one passes only the
    adapter's own --settings); a plugin that sets them in a plain launch is
    recorded as skipped.

    Each manifest entry fits the launch (harness version, bridge) on its own,
    and one that does not is recorded as `unfit`. A plugin none of whose
    entries for this harness fit isn't in it at all, contributions included.

    `checks` is the adapter's LaunchChecks. `answers` keeps what each plugin
    answered, per mode: preparing a launch again asks no plugin twice.
    `native_settings` is the harness definition's own object, recorded by hash.
    LaunchRefused also means the adapter's checks refuse what mv2 and the
    person set, that one plugin would loosen the limits another sets for the
    agent, that a check could not finish and limits could be lost (Unproved),
    or that there is too much to start a program with: from the plugins
    together, or in all Claude settings. When finding or planning the plugins
    itself fails, the launch goes on without them and says so (`error`), unless
    one is known to be broken or to set limits.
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
        plan.problems.append(f"{loader.SAFE_MODE}=off: no plugin is in this launch")
        return plan
    check_switches(getattr(info, "universe", None))
    try:
        if isinstance(info, Exception):  # plan_for could not tell which agent this is
            raise info
        return _launch_plan(info, plan, checks, answers)
    except BrokenPlugins:
        raise
    except (TooMuch, Loosened, Unproved) as error:
        raise _off_is_not_enough(error, getattr(info, "universe", None)) from None
    except Exception as error:  # discovery itself failed: the launch goes on as the adapter made it, and says so
        root = getattr(info, "universe", None)
        try:
            refuse_broken(plan, root)
            _limits_not_lost(info, checks, answers, error)
        except BrokenPlugins:
            raise
        except Unproved as refusal:
            raise _off_is_not_enough(refusal, root) from None
        plan = empty()
        plan.error = f"plugins were left out of this launch: {type(error).__name__}: {error}"
        plan.problems.append(plan.error)
        return plan


def check_switches(root):
    """Refuse a launch in universe `root` when its plugins.json, or one above it, is there and can't be used (the user's
    decision of 2026-12-02). For any harness, and before anything of a launch is prepared. Raises BrokenPlugins."""
    from . import requirements
    if root is not None and (why := requirements.unusable(root)):
        raise BrokenPlugins(why)


def check_startup(root):
    """Refuse a launch in universe `root` when an enabled plugin that adds startup text to every agent (bootstrap)
    can't be used: the user's decision of 2026-12-06, for every harness, custom ones too, since startup text goes to
    all. Each load is waited for in full first. Nothing under MV2_PLUGINS=off. Raises BrokenPlugins."""
    if root is None or loader.safe_mode():
        return
    adds = [entry for entry in loader.entries(root) if entry.on and _adds_startup(entry)]
    if not adds:
        return  # no plugin's startup text to miss: nothing loaded for it
    try:
        loaded = {found.name for found in loader.active(root, patient=True)}
    except Exception:
        return  # finding the plugins failed: the launch's plan says so, as for every launch
    plan = LaunchPlan()
    for name, found in _unusable(root, None, loaded, startup=True).items():
        if found is not None:
            plan.broken[name] = f"it adds startup text to every agent, and {found[1]}"
    refuse_broken(plan, root)


def _adds_startup(entry):
    """Whether this plugin adds startup text to every agent: told by the manifest a person trusted, so an edit can't
    take it out, or else its own; with neither, counted, unless mv2 knows the plugin."""
    from . import KNOWN
    manifest = entry.as_trusted[0] if entry.as_trusted else entry.manifest
    return "bootstrap" in manifest.extends if manifest is not None else entry.name not in KNOWN


def refuse_broken(plan, root, *, also=None):
    """Refuse a launch that an enabled plugin should be in and can't be, naming every one, why, and the way out. `also`:
    another refusal of this launch. Raises BrokenPlugins."""
    if not plan.broken and not plan.clashes:
        return
    disable = f"mv2 {f'-u {shlex.quote(str(root))} ' if root is not None else ''}plugins disable"

    def off(names, join, when=", before starting the agent"):
        return join.join(f"{disable} {name}" for name in names) + when

    def each_off(names):
        return "turn it off, before starting the agent: " + "; ".join(f"{disable} {name}" for name in names)

    said, refused = [], "so the agent was not started"
    if unread := sorted(plan.unread):
        fits = f"plugin {unread[0]} fits" if len(unread) == 1 else f"plugins {' and '.join(unread)} fit"
        said.append(f"mv2 could not read the version of the {plan.unread[unread[0]]} harness, so it can't tell whether "
                    f"{fits}, and the agent was not started. Check that its program answers --version and try again, or "
                    + ("run " + off(unread, "") if len(unread) == 1 else "for each, " + each_off(unread)))
    if lost := sorted(plan.lost):
        why = plan.broken[lost[0]].rstrip(".")
        last = "run " + off(lost, "", "") if len(lost) == 1 else "turn them off with " + off(lost, " and ", "")
        who = f"Plugin {lost[0]}" if len(lost) == 1 else f"Plugins {' and '.join(lost)}"
        why = why if len(lost) == 1 else why.replace("it needs", "they need", 1)
        said.append(f"{who} can't be in this launch, {refused}: {why}. Do one of these before starting the agent: "
                    + "; ".join([*plan.lost[lost[0]], last]))
    names = sorted(set(plan.broken) - set(plan.unread) - set(plan.lost))
    reasons = [plan.broken[name].rstrip(".") for name in names]
    if names and root is not None:
        from ..universe import templates
        refresh = f"mv2 -u {shlex.quote(str(root))} refresh --apply"
    else:
        templates, refresh = None, ""
    if len(names) == 1:
        files = templates.refresh_fixes(root, reasons[0]) if templates is not None else []
        lead = (f"Fix it: {refresh} updates {templates.join_paths(files)} from the template; or run "
                if files else "Fix it, or run ")
        said.append(f"Plugin {names[0]} can't be in this launch, {refused}: {reasons[0]}. {lead}"
                    + off(names, " and "))
    elif names:
        each = ". ".join(f"{name}: {reason}" for name, reason in zip(names, reasons))
        files = templates.refresh_fixes(root, "\n".join(reasons)) if templates is not None else []
        lead = (f"Fix each: {refresh} updates {templates.join_paths(files)} from the template; or "
                if files else "Fix each, or ")
        said.append(f"Plugins {' and '.join(names)} can't be in this launch, {refused}. {each}. {lead}"
                    + each_off(names))
    said += [f"Plugins {' and '.join(group)} can't be in this launch together, {refused}: {why}. Change one of them, "
             "or run " + off(group, " or ") for group, why in plan.clashes]
    error = BrokenPlugins(". ".join([*said, *([str(also)] if also else [])]), plan.broken, plan.clashes)
    raise _off_is_not_enough(error, root) from None


def _off_is_not_enough(error, root):
    """This refusal, saying also what it takes when it suggests turning off a plugin that is required here."""
    from . import requirements
    text = str(error)
    if "plugins disable" not in text or root is None:
        return error
    try:
        required = requirements.required_by(root)
    except LaunchRefused:
        return error
    hints = [f"{name} is required here, so turning it off is not enough: run "
             + " and ".join(f"mv2 -u {shlex.quote(str(where))} plugins require {name} --off" for where in universes)
             + " too" for name, universes in sorted(required.items())
             if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text) and f"{name} is required here" not in text]
    if hints:
        error.args = (". ".join([text.rstrip("."), *hints]),)
    return error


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


@contextmanager
def loaded_for_launch(root, family):
    """Load the plugins on here, those that may be in this launch waited for in full, before it takes its lock; inside,
    one that appears since is waited for briefly, so nothing holds it for a load. What fails is the plan's to report."""
    try:
        loader.active(root, patient=family if family in FAMILIES else None)
    except Exception:
        pass
    token = loader.in_launch.set(True)
    try:
        yield
    finally:
        loader.in_launch.reset(token)


def _unusable(root, family, taking_part, *, startup=False):
    """{name: (version, why) or None} of the plugins on here that cannot take part: not installed, not trusted as they
    are, settings that cannot be used, code that failed to load, or that had not loaded when the launch stopped waiting
    (`taking_part` names those that had). (version, why) for those that would have added to a `family` launch, or with
    `startup`, those that add startup text to every agent; None for the rest. One with no code loaded is told by its
    manifest; one with no manifest counts for every harness, unless mv2 knows which it is for."""
    from . import KNOWN
    found = {}
    for entry in loader.entries(root):
        # An edit can't take a plugin out of the launches it was trusted for.
        manifest, problem = entry.as_trusted[0] if entry.as_trusted else entry.manifest, entry.problem or ""
        if not entry.on or entry.state == "safe-mode" or (entry.usable and entry.name in taking_part):
            continue
        if startup:
            contributes = _adds_startup(entry)
        elif manifest is None:
            contributes = family in KNOWN[entry.name]["families"] if entry.name in KNOWN else True
        elif entry.state == "unusable" and entry.loaded is not None:
            contributes = manifest.harnesses.get(family) or entry.loaded.registrations.launch.get(family)
        else:
            contributes = manifest.launches(family)
        if entry.usable:
            # Not loaded after what this launch waits. Its load may have ended since, either way.
            why = ("it is still loading: its import or register() has not finished" if loader.loading(entry)
                   else "its load ended too late for this launch") + "; try again"
        elif entry.state == "failed":
            why = "it failed to load: " + problem.split(" failed to load: ", 1)[-1]
        elif entry.state == "unusable" and loader.UNUSABLE in problem:
            why = loader.UNUSABLE + problem.split(loader.UNUSABLE, 1)[-1]
        elif entry.state == "missing":
            why = "it is on here but isn't installed" + (
                f"; run mv2 plugins install {entry.name}" if entry.name in KNOWN else "")
        else:
            why = problem or f"it is {entry.state}"
        if contributes and not startup and manifest is not None and manifest.named and family not in manifest.named and (
                entry.loaded is None):
            api, since = (".".join(map(str, version)) for version in (manifest.api, NAMED_LAUNCHES))
            why = (f"{why.rstrip('.')}. It names only {', '.join(sorted(manifest.named))}, but it is written for plugin "
                   f"API {api}, older than {since}, so mv2 can't tell which harnesses its code adds to and counts it for "
                   "every one; update it")
        found[entry.name] = (manifest.version if manifest is not None else None, why) if contributes else None
    return found


def _person_chose(root, name):
    """Whether a person turned this plugin on here, or requires it, rather than it being on only by default."""
    from . import config, requirements
    if root is None:
        return False
    if config.load(root, observed=True).enabled.get(name):
        return True
    try:
        return name in requirements.required_by(root)
    except LaunchRefused:  # can't be told
        return True


def _misses_connection(loaded, info, checks, answers, additive):
    """Whether this launch is plain, and this plugin, which a person turned on, would be in it, or more of it, only with
    the live connection. Raises Omit when nobody turned the connection off. The plugin is asked as if connected, under
    the same limits, and that answer is kept and used for nothing else: handlers that all return None don't want to be in
    it."""
    told = checks.connection_lost or checks.connection_off or checks.connection_usual
    if info.bridge or not told or not _person_chose(info.universe, loaded.name):
        return False
    version, family = info.version, info.family
    if version is None:
        version = checks.connected_version()
    connected = replace(info, bridge=True, version=version)
    try:
        offer = _offer(loaded, connected, answers, additive, as_if=True)
    except Omit as omit:
        if omit.failure and not omit.starts and checks.connection_lost:
            raise
        if isinstance(omit, Misfit):  # it isn't for this version either, which is said, with what plain says
            try:
                _offer(loaded, info, answers, additive)
            except Omit as plain:
                raise Misfit("; ".join(dict.fromkeys(f"{omit}; {plain}".split("; "))), failure=False) from None
        return False  # it isn't in a connected launch either
    if loaded.registrations.launch.get(family) and not _answer(loaded, connected, answers, as_if=True):
        return False
    needed = [entry for entry in loaded.manifest.harnesses.get(family, ())
              if (family == "claude" or entry.needs_bridge and family != "codex")
              and (version is None or entry.fits(version) is None)]
    if not needed and not offer.claude_settings:
        # Only its variables are left. One it sets here too may differ: it knows both kinds of launch.
        plain = {key for item in _answer(loaded, info, answers) for key in item.environment}
        if set(offer.environment) <= plain:
            return False
    if checks.connection_lost:
        raise Lost(f"it needs mv2's live connection, which this launch can't have: {checks.connection_lost}")
    return True


def _launch_plan(info, plan, checks, answers):
    from . import KNOWN, not_installed, not_installed_message
    base = list(plan.problems)  # said of the base, which a later check may clear
    active = loader.active(info.universe)
    # A plugin's own settings check runs once its code is loaded, which active() has just done: one whose settings
    # cannot be used here refuses the launch, as any plugin that is on and can't be used.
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
        misses, off = False, f" (turned off by {checks.connection_off})" if checks.connection_off else ""
        try:
            misses = _misses_connection(loaded, info, checks, answers, additive)
            offer = _offer(loaded, info, answers, additive)
            _against_base(offer, plan, checks, additive)
            offers.append(checks.check(offer))
            if misses:
                plan.problems.append(f"plugin {loaded.name} is not all in this launch: it needs mv2's live connection, "
                                     f"which this launch doesn't use{off}")
        except Omit as omit:
            # What a person turned on and misses only for the connection that a person turned off is said, too.
            plan.skip(loaded.name, str(omit) + (off if misses and not omit.failure else ""), omit.failure or misses,
                      omit.starts or not omit.failure)
            if isinstance(omit, Unread):
                plan.unread[loaded.name] = info.harness
            if isinstance(omit, Lost) and checks.connection_fixes:
                plan.lost[loaded.name] = tuple(checks.connection_fixes)
            if isinstance(omit, Misfit) and not misses and (
                    info.version is None or _person_chose(info.universe, loaded.name)):
                # In mv2 inspect's words, which then says it once.
                plan.problems.append(f"plugin {loaded.name} is not part of this launch: {omit}")
        except Exception as error:  # whatever one plugin answers, the others are still looked at
            plan.skip(loaded.name, f"its launch contribution could not be checked: {type(error).__name__}")
    # Every step runs on those that are left, so that one refusal names all that is wrong.
    try:
        offers = _limits_hold(offers, plan, checks)
        offers = _agreeing(offers, plan, checks, additive)
        _fits(offers, plan, additive, info.family)
        offers = _validated(offers, plan, checks)
    except (TooMuch, Loosened, Unproved) as error:
        refuse_broken(plan, info.universe, also=error)
        raise
    refuse_broken(plan, info.universe)
    for offer in offers:
        _apply(offer, plan, additive)
    said = list(dict.fromkeys(checks.problems))
    plan.problems[:] = [problem for problem in plan.problems if problem not in base or problem in said]
    plan.problems.extend(problem for problem in said if problem not in plan.problems)
    # A known plugin's old settings wait while it is not installed: the launch says so rather than run quietly
    # without it.
    for name, legacy in not_installed(info.universe) if isinstance(info.universe, (str, Path)) else ():
        if info.family in KNOWN[name]["families"]:
            plan.problems.append(not_installed_message(name, legacy))
    # Status-line items only of the plugins that take part in this launch: one that stays out shows none, and an item
    # file an earlier launch left behind is removed, so the line never shows what nobody updates.
    taking_part = [loaded for loaded in active if plan.plugins.get(loaded.name, {}).get("state") != "skipped"]
    plan.status_items = declared_items(info.universe, taking_part)
    try:
        plan.elsewhere = _elsewhere(info, plan)
    except Exception:  # only a note: never worth a plugin or a launch
        pass
    return plan


def _elsewhere(info, plan):
    """What to record of each plugin a person turned on that adds to launches, but to no launch of this harness."""
    found = {}
    for entry in loader.entries(info.universe):
        if not entry.on or entry.manifest is None or entry.name in plan.plugins:
            continue
        families = set(entry.manifest.harnesses)
        if entry.loaded is not None:
            families.update(family for family, handlers in entry.loaded.registrations.launch.items() if handlers)
        elif "launch" in entry.manifest.extends:
            families |= entry.manifest.named
        if families and info.family not in families and _person_chose(info.universe, entry.name):
            found[entry.name] = {"version": entry.manifest.version, "state": "skipped", "informational": True,
                                 "reason": f"it adds only to {', '.join(sorted(families))} launches"}
    return found


def _offer(loaded, info, answers, additive, as_if=False):
    """One plugin's Offer for this launch, or, `as_if`, for the connected launch this one isn't, where a version nobody
    asked for fits. Raises Omit."""
    manifest, added, unfit, omit = loaded.manifest, {}, [], Omit
    for entry in manifest.harnesses.get(info.family, ()):
        # Each entry fits this launch or not on its own: a plugin may ship one per version or mode.
        # The bridge first: a plain Claude launch loads no plugin folder, and asks for no version.
        if not info.bridge and (info.family == "claude" or entry.needs_bridge and info.family != "codex"):
            reason = "needs mv2's bridge, which this launch does not use"
            if info.version is not None and (older := entry.fits(info.version)):
                reason, omit = f"{older}; {reason}", Misfit
        else:
            reason = None if as_if and info.version is None else entry.fits(info.version)
            if reason is not None:
                if info.version is None and _person_chose(info.universe, loaded.name):
                    raise Unread(reason)
                omit = Misfit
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
        raise omit("; ".join(dict.fromkeys(unfit)), failure=False)
    # Launch contributions and harness extensions act (1.13): a plugin granted less here is left out, visibly.
    try:
        level = loader.access_level(info.universe, loader.entry(info.universe, loaded.name))
    except loader.PluginError:
        level = None
    if level is not None and levels.rank(level) < levels.rank(manifest.access.minimum):
        least = manifest.access.minimum
        raise Omit(f"it has {level} access here and needs at least {least} "
                   f"({loader.raise_hint(info.universe, loaded.name, least)})")
    if level != "act":
        raise Omit(f"it has {level or 'no'} access here; launch contributions need act"
                   + (f" ({loader.raise_hint(info.universe, loaded.name, 'act')})" if level else ""), starts=True)
    environment, settings, contributions = {}, {}, _answer(loaded, info, answers, as_if)
    if own := [item.problem for item in contributions if item.problem]:
        raise Omit("; ".join(own))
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
                 modes=tuple(item.mode for item in contributions if item.mode),
                 **{kind: tuple(values) for kind, values in added.items()})


def _answer(loaded, info, answers, as_if=False):
    """What a plugin's contributors return for this launch's mode, asked once and kept. What they return `as_if` the
    launch were connected is kept by itself: a connected launch, prepared later, asks again. Raises Omit."""
    key = (info.family, "as if connected" if as_if else bool(info.bridge), loaded.name)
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
    """Refuse an offer that would change what mv2 or the harness definition sets or removes. Raises Omit."""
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
    decision of 2026-12-02). So is one where that can't be checked; a plugin whose own limits can't be told is one
    that can't be checked. Without a plugin that sets limits nothing is refused here. Raises Loosened."""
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
            would = f"plugin {other.name} may loosen the limits plugin {one.name} sets for this agent"
            try:
                keys = ", ".join(dict.fromkeys(checks.loosens(one, other)))
            except Exception as error:
                raise Loosened(f"mv2 could not check whether {would} ({type(error).__name__}), {off}") from None
            if keys:
                raise Loosened(f"P{would[1:]} ({keys}), {off}")
    return kept


def _agreeing(offers, plan, checks, additive):
    """The offers that agree with every other. Each pair that disagrees refuses the launch, whatever their names."""
    against = set()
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
            against |= {one.name, other.name}
            plan.clashes.append(((one.name, other.name), f"they set {', '.join(dict.fromkeys(keys))} differently"))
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
                plan.clashes.append((tuple(offer.name for offer in rest), "the harness does not take their settings "
                                                                          "together"))
    except OutOfTime:
        # One that passed alone is not proved beside the others, and picking one would make its name decide.
        out.update((offer.name, "its settings could not be checked in time; try again") for offer in asked
                   if offer.name not in out)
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
# own limit refuses the launch, and so do all of them together over the total, of settings or of variables.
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
    for entry in loader.entries(info.universe):
        if entry.on and entry.state == "unusable" and "capabilities" in entry.manifest.extends:
            # One that isn't loaded can't say what its capabilities are called: it answers by its own name. Its error
            # is for the harnesses it names; the rest are told it isn't for them, as it would say itself.
            ours = not entry.manifest.named or info.family in entry.manifest.named
            answer = (("error", entry.problem.removeprefix(f"{entry.name}: "), None) if ours
                      else ("unavailable", f"{entry.name} is not for this harness", None))
            for name in entry.loaded.registrations.capabilities if entry.loaded is not None else (entry.name,):
                if name not in taken:
                    result.setdefault(name, answer)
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
    """The runtime.json `plugins` record of a launch whose adapter applies no plugins: its status-line items only. Under
    MV2_PLUGINS=off, its problems say so where a plugin on here would add status items or startup text."""
    if not loader.safe_mode():
        return {"plugins": {}, "status_items": declared_items(root, loader.active(root))}
    adds = root is not None and any(found.on and (found.manifest.statusline or "bootstrap" in found.manifest.extends)
                                    for found in loader.declared(root) if found.manifest is not None)
    return {"plugins": {}, "status_items": [],
            **({"problems": [f"{loader.SAFE_MODE}=off: no plugin is in this launch"]} if adds else {})}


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
