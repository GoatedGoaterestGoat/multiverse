"""A universe's `plugins.json`: which plugins are on there, their access, the dashboard theme and event retention.

    {"schema": 1, "enabled": {"compaction": true}, "access": {"compaction": "spend"},
     "access_ceiling": null, "theme": null}

`access` records the level a person granted a plugin here (1.13); a plugin that
is on with none recorded has what its manifest requests (loader.ungranted has the exception). `access_ceiling` caps
every plugin here (observe makes a read-only universe). `required` names the plugins
no agent may start without (1.23, plugins/requirements.py), and is never read here.

It is the only on/off switch for a plugin. A missing file, or a plugin it does
not name, means the plugin's manifest default. There is no inheritance between
a universe and its subverses. An unusable file never stops anything: it reads
as the defaults, with the reason for `mv2 plugins` and `mv2 doctor`.
"""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import stat

from ..store import lock, retry_missing, write
from . import access as levels
from .manifest import check_name

FILE = "plugins.json"
# "keys" chose between plugins' dashboard keys, which are gone; a file that still has it reads as before.
KNOWN_FIELDS = {"schema", "enabled", "theme", "keys", "events", "access", "access_ceiling", "required", "answering"}


@dataclass(frozen=True)
class Config:
    enabled: dict = field(default_factory=dict)
    theme: str | None = None
    problem: str | None = None
    events: dict = field(default_factory=dict)  # journal retention: retain_days, max_mb
    exists: bool = False
    unknown: tuple = ()  # top-level fields a newer mv2 wrote: kept in the file, not used here
    access: dict = field(default_factory=dict)  # plugin name -> the level granted here
    ceiling: str | None = None  # access_ceiling: no plugin here has more
    answering: frozenset = frozenset()  # plugins whose act a person allowed to answer agents' prompts (1.25)
    answering_universe: str | None = None  # the ID of the universe that list is for: a copied one counts nowhere else

    def is_on(self, name, default="off"):
        if self.problem:
            # A plugins.json that is here but can't be used turns every plugin off, never back to its default: a
            # torn file must not turn on a plugin a person turned off, or give back access a person took away.
            return False
        value = self.enabled.get(name)
        return default == "on" if value is None else value


def path(root):
    return Path(root) / FILE


def _text(file):
    """A regular file's text, or that of the one it links to: opened so that a pipe is never waited on."""
    descriptor = os.open(file, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(None, "isn't a regular file")
        with open(descriptor, encoding="utf-8", closefd=False) as opened:
            return opened.read()
    finally:
        os.close(descriptor)


def _raw(root, *, observed=False):
    """The file's JSON object, {} when it is missing; ValueError when it cannot be used."""
    try:
        text = retry_missing(lambda: _text(path(root)), observed=observed)
    except FileNotFoundError:
        if path(root).is_symlink():
            raise ValueError(f"{path(root)}: is a link to a file that isn't there") from None
        return None
    except OSError as error:
        raise ValueError(f"{path(root)}: {error.strerror or error}") from None
    except ValueError as error:  # not UTF-8
        raise ValueError(f"{path(root)}: {error}") from None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{path(root)}: not valid JSON: {error}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path(root)}: must be a JSON object")
    return data


def parse(data, where=FILE):
    """A Config from the file's object; ValueError naming the field otherwise."""
    if data.get("schema", 1) != 1:
        raise ValueError(f"{where}: schema must be 1")
    # Fields a newer mv2 wrote (its plugins still have their switches here) are kept and left alone: refusing the
    # file would turn every plugin to its default. notes() says an update would use them.
    unknown = tuple(sorted(set(data) - KNOWN_FIELDS))
    enabled = data.get("enabled", {})
    if not isinstance(enabled, dict):
        raise ValueError(f"{where}: enabled must map plugin names to true or false")
    for name, value in enabled.items():
        check_name(name, f"enabled: {name!r}")
        if not isinstance(value, bool):
            raise ValueError(f"{where}: enabled.{name} must be true or false")
    theme = data.get("theme")
    if theme is not None:
        check_name(theme, "theme")
    events = data.get("events", {})
    if not isinstance(events, dict) or set(events) - {"retain_days", "max_mb"}:
        raise ValueError(f"{where}: events takes retain_days and max_mb")
    for key, value in events.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 100000:
            raise ValueError(f"{where}: events.{key} must be a positive number")
    access = data.get("access", {})
    if not isinstance(access, dict):
        raise ValueError(f"{where}: access must map plugin names to observe, spend or act")
    for name, value in access.items():
        check_name(name, f"access: {name!r}")
        if value not in levels.LEVELS:
            raise ValueError(f"{where}: access.{name} must be observe, spend or act")
    ceiling = data.get("access_ceiling")
    if ceiling is not None and ceiling not in levels.LEVELS:
        raise ValueError(f"{where}: access_ceiling must be observe, spend, act or null")
    answering = data.get("answering", {"universe": None, "plugins": []})
    if not isinstance(answering, dict) or not isinstance(answering.get("plugins", []), list) or not isinstance(
            answering.get("universe"), (str, type(None))):
        raise ValueError(f'{where}: answering must be {{"universe": ID, "plugins": [names]}}')
    for name in answering.get("plugins", []):
        check_name(name, f"answering: {name!r}")
    return Config(enabled=dict(enabled), theme=theme, events=dict(events), exists=True, unknown=unknown,
                  access=dict(access), ceiling=ceiling, answering=frozenset(answering.get("plugins", [])),
                  answering_universe=answering.get("universe"))


def load(root, *, observed=False):
    """This universe's Config. Never raises: an unusable file reads with `problem` set, and every plugin off
    (is_on); a missing file means the defaults."""
    try:
        data = _raw(root, observed=observed)
        if data is None:
            return Config()
        return parse(data, str(path(root)))
    except ValueError as error:
        return Config(problem=str(error), exists=True)


class WouldRaise(ValueError):
    """A grant write that would raise the grant recorded now, refused where only lowering is allowed."""


def _no_raise(parsed, name, level, held_default):
    """Refuse writing `level` above the grant recorded now (`held_default` where none is): checked in the same
    locked step as the write, so a person's lowering in between is never overwritten."""
    held = parsed.access.get(name, held_default)
    if levels.rank(level) > levels.rank(held):
        raise WouldRaise(f"{name} has {held} access recorded here now")


def identity(root):
    """The ID in this universe's universe.json, or None when it is gone or can't be read."""
    try:
        found = json.loads(_text(Path(root) / "universe.json"))
    except (OSError, ValueError, RecursionError):
        return None
    value = found.get("id") if isinstance(found, dict) else None
    return value if isinstance(value, str) and value else None


def _answering(data, name, value, root):
    """Add `name` to the plugins whose act a person allowed to answer prompts in universe `root` (True), take it out
    (False), or leave the list alone (None). The list names its universe, as "required" does: one copied from another
    universe (a new subverse's, a template's) counts for nobody here, and is replaced. Where the universe can't be told,
    nobody is added."""
    if value is None:
        return
    universe, found = identity(root), data.get("answering")
    names = list(found.get("plugins") or []) if isinstance(found, dict) and found.get("universe") == universe else []
    names = [item for item in names if item != name] + ([name] if value and universe is not None else [])
    if names or found is not None:
        data["answering"] = {"universe": universe, "plugins": sorted(names)}


def set_enabled(root, name, value, grant=None, *, no_raise_from=None, answering=None):
    """Turn a plugin on (True) or off (False) here, and record `grant` with it when given, changing nothing
    else in the file. With `no_raise_from` (the plugin's request, its grant where none is recorded), a grant
    above the one recorded now is refused instead (WouldRaise), in the same locked step. `answering` records
    whether a person allowed its act to answer prompts (_answering)."""
    check_name(name)
    if not isinstance(value, bool):
        raise ValueError("A plugin is turned on with true or off with false")
    if grant is not None:
        levels.check(grant, "grant")
    with lock(Path(root) / "state" / ".plugins.lock"):
        data = _raw(root)
        if data is None:
            data = {"schema": 1, "enabled": {}}
        parsed = parse(data, str(path(root)))  # refuse to rewrite a file that cannot be used
        if grant is not None and no_raise_from is not None:
            _no_raise(parsed, name, grant, no_raise_from)
        data.setdefault("enabled", {})[name] = value
        if grant is not None:
            data.setdefault("access", {})[name] = grant
        _answering(data, name, answering, root)
        write(path(root), data)
    return load(root)


class GrantHeld(ValueError):
    """An agent asked to forget a plugin that still has a grant here."""


def forget(root, name, *, keep_grant=False):
    """Remove plugin `name`'s switch and grant from this universe's plugins.json (a plugin it no longer has),
    changing nothing else; True when there was either. With `keep_grant` (an agent asking), a grant found in the
    file as it is under the lock refuses it (GrantHeld), since only the person removes a grant."""
    check_name(name)
    with lock(Path(root) / "state" / ".plugins.lock"):
        data = _raw(root)
        if data is None:
            return False
        parse(data, str(path(root)))  # refuse to rewrite a file that cannot be used
        if keep_grant and isinstance(data.get("access"), dict) and name in data["access"]:
            raise GrantHeld(name)
        found = False
        for key in ("enabled", "access"):
            if isinstance(data.get(key), dict) and name in data[key]:
                del data[key][name]
                found = True
        listed = data.get("answering")
        if isinstance(listed, dict) and name in (listed.get("plugins") or []):
            listed["plugins"] = [item for item in listed["plugins"] if item != name]
            found = True
        if found:
            write(path(root), data)
    return found


def set_grant(root, name, level, *, no_raise_from=None, answering=None):
    """Record the access level granted to a plugin here, changing nothing else in the file. With `no_raise_from`
    (the plugin's request, its grant where none is recorded), a level above the grant recorded now is refused
    (WouldRaise), compared and written in one locked step."""
    check_name(name)
    levels.check(level, "grant")
    with lock(Path(root) / "state" / ".plugins.lock"):
        data = _raw(root)
        if data is None:
            data = {"schema": 1, "enabled": {}}
        parsed = parse(data, str(path(root)))
        if no_raise_from is not None:
            _no_raise(parsed, name, level, no_raise_from)
        data.setdefault("access", {})[name] = level
        _answering(data, name, answering, root)
        write(path(root), data)
    return load(root)
