"""Plugins a person requires: no agent here starts unless each is proved to be in its launch (1.23).

The list is kept twice, and only a person changes it (`mv2 plugins require NAME`, `--off`):

- the universe's plugins.json: `"required": {"universe": ID, "plugins": ["NAME"]}`;
- ~/.multiverse/required-plugins/ID.HASH.json, HASH of the universe's folder: `{"schema": 1, "universe": ID, "path":
  FOLDER, "required": ["NAME"]}`. The file's name says which universe it covers, even when its content is damaged.

A launch needs what its universe and every universe above it require. Where the two lists of one differ, or one can't
be read, nothing shows what is required, so every launch there is refused (the user's decision of 2026-12-02). When the
folder itself can't be read, every launch is, since nothing shows which universes it covers. A file there whose name
names no universe is ignored, and doctor says so. The ID in plugins.json tells a universe's own list from its parent's,
which a new subverse copies.

A universe's own copy is named for both its ID and its folder, and then only that one counts, even when it names
nothing. Without one, every copy named for its ID (it was moved, or is a copy of another) or for its folder (its
universe.json is gone or changed) counts. A person's change writes only the universe's own copy, never another's.

The copies in HOME count, and so do those in the account's own home (from the password database), each folder by itself:
starting mv2 with another HOME hides none. A change writes in HOME only.

Reads files only: it loads no plugin and no harness, and MV2_PLUGINS=off changes nothing.
"""
import errno
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex

from ..errors import LaunchRefused
from ..store import lock, write
from . import config, trust
from .manifest import NAME

FOLDER = "required-plugins"  # in ~/.multiverse: one file per universe
FIELD = "required"  # in a universe's plugins.json
ID = re.compile(r"[0-9a-fA-F-]{36}")
FILE = re.compile(rf"({ID.pattern})\.([0-9a-f]{{16}})\.json")


def _names(value, empty=False):
    """A list of plugin names, sorted; ValueError for anything else, and for an empty one unless `empty`."""
    if (not isinstance(value, list) or not value and not empty
            or any(not isinstance(name, str) or not NAME.fullmatch(name) for name in value)):
        raise ValueError("not a list of plugin names")
    return tuple(sorted(set(value)))


def _folder():
    return trust.user_directory() / FOLDER


def _password_home():
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:  # some containers have no entry: HOME alone then
        return None


def _account_home():
    """The account's own home, whatever HOME says; None when it can't be told. A test replaces it."""
    return _password_home()


def _folders():
    """The folders whose copies count: HOME's, and the account's own when that is another one."""
    found, home = [_folder()], _account_home()
    if home is not None:
        other = home / ".multiverse" / FOLDER
        if os.path.realpath(other.parent) != os.path.realpath(found[0].parent):
            found.append(other)
    return found


def _file(root, identity):
    return f"{identity}.{_mark(root)}.json"


def _mark(root):
    return hashlib.sha256(os.fsencode(str(root))).hexdigest()[:16]


def _shut(path):
    """The folder that keeps this account from reaching `path`, when it is the account's own; else None."""
    for way in (path, Path(os.path.realpath(path))):  # and where its links lead
        for folder in reversed(way.parents):  # from the top: the first that can't be searched can still be looked up
            try:
                if not os.access(folder, os.X_OK):
                    if os.stat(folder).st_uid == os.getuid():
                        return folder
                    break
            except OSError:
                break  # a link to a folder that can't be reached: the other way finds it
    return None


def _closed(folder):
    return (f"mv2 can't look inside {folder}, your own folder, so it can't tell which plugins agents must start with, "
            f"and no agent can start. To fix it, run chmod u+rx {shlex.quote(str(folder))}")


def _read_folder(path):
    """The files in one folder of copies, none when it isn't there or its home can't be reached."""
    try:
        folder = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            return [path / name for name in sorted(os.listdir(folder))]
        finally:
            os.close(folder)
    except FileNotFoundError:
        return []
    except OSError as error:
        if path != _folder():
            try:
                os.lstat(path)
            except NotADirectoryError:
                return []  # an account home that isn't a folder holds no copies
            except OSError as reached:
                # Nor does one this account can't search, unless it shut the folder itself, which would hide what is in
                # it. A sandbox's refusal (EPERM) proves nothing.
                shut = _shut(path) if reached.errno == errno.EACCES else None
                if shut is not None:
                    raise LaunchRefused(_closed(shut)) from None
                if reached.errno in (errno.ENOENT, errno.EACCES):
                    return []
        raise LaunchRefused(f"{path} says which plugins agents must start with, and it can't be read ({error}), so no "
                            f"agent can start. A person fixes it, or removes it and then runs mv2 plugins require "
                            f"again for each required plugin") from None


def _copies():
    """The files that may be copies, in every folder that counts. LaunchRefused when one can't be read."""
    return [file for folder in _folders() for file in _read_folder(folder)]


def _matching(copies, root, identity):
    """{file: the ID in its name} of the copies that count for one universe: in each folder its own, or else those
    named for its ID or for its folder."""
    found = {}
    for folder in dict.fromkeys(file.parent for file in copies):
        named = {file: match[1] for file, match in ((file, FILE.fullmatch(file.name)) for file in copies)
                 if file.parent == folder and match and (match[1] == identity or match[2] == _mark(root))}
        own = folder / _file(root, identity)
        found.update({own: identity} if own in named else named)
    return found


def _kept(file):
    """The plugins one copy requires; ValueError when it can't be read."""
    try:
        data = trust.read_regular(file)
    except (OSError, RecursionError) as error:
        raise ValueError(str(error)) from None
    if not isinstance(data, dict) or data.get("schema") != 1 or data.get("universe") != FILE.fullmatch(file.name)[1]:
        raise ValueError("not a list this mv2 reads")
    return _names(data.get("required"), empty=True)


def unknown_files():
    """The files among the copies whose names name no universe: ignored by launches."""
    try:
        return [str(file) for file in _copies() if not FILE.fullmatch(file.name) and not file.name.startswith(".")]
    except LaunchRefused:
        return []


def _identity(root):
    """The universe's ID, or None when its universe.json is gone or can't be read."""
    try:
        found = trust.read_regular(Path(root) / "universe.json")
    except (OSError, ValueError, RecursionError):
        return None
    identity = found.get("id") if isinstance(found, dict) else None
    return identity if isinstance(identity, str) and identity else None


class Damaged(ValueError):
    """A list of required plugins in plugins.json that is there but can't be read."""


def _listed(root):
    """(universe ID, names) from plugins.json, None when it has no list. ValueError when it can't be read."""
    path = config.path(root)
    try:
        raw = trust.read_regular(path, raw=True)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ValueError(str(error)) from None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("it isn't a JSON object")
    except (ValueError, RecursionError) as error:
        if f'"{FIELD}"'.encode() in raw:
            raise Damaged(str(error)) from None
        raise ValueError(str(error)) from None
    if FIELD not in data:
        return None
    value = data[FIELD]
    try:
        if not isinstance(value, dict) or not isinstance(value.get("universe"), str):
            raise ValueError("it isn't a list this mv2 reads")
        return value["universe"], _names(value.get("plugins"))
    except ValueError as error:
        raise Damaged(f"{FIELD}: {error}") from None


def chain(root):
    """This universe and each one above it, by folder: a universe.json that is gone never cuts the chain."""
    found = [Path(root).resolve()]
    while found[-1].parent.name == "subverses":
        found.append(found[-1].parent.parent)
    return found


def damaged(root):
    """[what is wrong, naming the file] of the plugins.json of this universe and of those above it that can't be used:
    nobody can tell which plugins are on there, or required. A missing file is none."""
    return [f"{config.path(folder)} can't be used ({problem.removeprefix(f'{config.path(folder)}: ')})"
            for folder in chain(root) if (problem := config.load(folder, observed=True).problem)]


def unusable(root, off=None):
    """Why no agent may start in `root` while a plugins.json, its own or one above it, can't be used; None when all can,
    or the launch is made with MV2_PLUGINS=off, which starts agents without plugins (the user's decision of 2026-12-02).
    `off`: whether it was, where that was decided elsewhere; by default, this process decides."""
    from . import loader
    if (loader.safe_mode() if off is None else off) or not (found := damaged(root)):
        return None
    return (f"{'. '.join(found)}. mv2 can't tell which plugins agents need, so the agent was not started. Fix the file, "
            "or move it away to start over, which turns off the plugins it listed")


def required_for(root, off=None):
    """The plugins every launch in this universe must have, sorted. Core asks before any harness starts. LaunchRefused as
    for required_by(), and when no agent may start there at all (unusable())."""
    if why := unusable(root, off):
        raise LaunchRefused(why)
    return tuple(sorted(required_by(root)))


def required_by(root):
    """{plugin every launch in this universe must have: the universes that require it, this one first}. LaunchRefused,
    with the file and the fix, when the two lists of it or of a universe above it differ or can't be read."""
    copies, universes = _copies(), chain(root)
    identities = [_identity(folder) for folder in universes]
    required = {}
    for position, folder in enumerate(universes):
        entries = _matching(copies, folder, identities[position])
        names = set()
        for file in entries:
            try:
                names.update(_kept(file))
            except ValueError as error:
                raise LaunchRefused(f"{file} says which plugins agents in {folder} must start with, and it "
                                    f"can't be read ({error}), so none can start there. A person settles it with "
                                    f"{_settle(folder, file)}, or with --off to take one back") from None
        for name in names:
            required.setdefault(name, []).append(folder)
        try:
            listed = _listed(folder)
        except (ValueError, RecursionError) as error:
            if not names and not isinstance(error, Damaged):
                continue  # nothing is required of it: its own damaged file reads as before
            raise LaunchRefused(_differ(folder, names, f"can't be read ({error})", entries)) from None
        if listed is None:
            if names:
                raise LaunchRefused(_differ(folder, names, "has no such list", entries))
            continue
        owner, own = listed
        if not names and owner in [known for known in identities[position + 1:] if known]:
            continue  # its parent's list, copied when this subverse was made
        if set(own) != names or owner not in entries.values():
            other = " for another universe" if entries and owner not in entries.values() else ""
            raise LaunchRefused(_differ(folder, names, f"lists {', '.join(own)}{other}", entries))
    return required


def _settle(folder, file):
    """The command that settles one copy: with its own HOME when that isn't this one, since it writes in HOME only."""
    home = "" if file.parent == _folder() else f"HOME={shlex.quote(str(file.parent.parent.parent))} "
    return f"{home}mv2 -u {shlex.quote(str(folder))} plugins require NAME"


def _asks(file):
    try:
        return bool(_kept(file))
    except ValueError:
        return True


def _differ(folder, names, listed, entries):
    identity = _identity(folder)
    # The copy that asks for something, when there is one: an empty one in another HOME isn't what stops the launch.
    copy = next((file for file in entries if names and _asks(file)), next(iter(entries), None)) or (
        _folder() / _file(folder, identity or "ID"))
    kept = (f"requires {', '.join(sorted(names))}" if names else "requires nothing") if entries else "isn't there"
    earlier = (" The first may be from a universe that was in this folder before."
               if entries and identity and identity not in entries.values() else "")
    return (f"The two lists of required plugins differ, so no agent can start in {folder}: {copy} {kept}, and "
            f"{config.path(folder)} {listed}.{earlier} A person settles it with {_settle(folder, copy)}, or with "
            f"--off to take one back")


def change(root, name, on):
    """Require a plugin here, or take it back, in both lists; returns the names required here then. Adding writes the
    copy first, and taking back writes it last: a crash between the two refuses launches and never forgets one. Lists
    that differ, or a copy that can't be read, are settled with every name that can be, but the one taken back."""
    folder = Path(root).resolve()
    identity = _identity(folder)
    if identity is None or not ID.fullmatch(identity):
        raise ValueError(f"{folder / 'universe.json'} can't be read, so nothing was changed")
    where = _folder()
    where.parent.mkdir(parents=True, exist_ok=True)
    with lock(where.with_name(f".{FOLDER}.lock")), lock(folder / "state" / ".plugins.lock"):
        try:
            copies = _copies()
        except LaunchRefused as error:
            raise ValueError(str(error)) from None
        entries = _matching(copies, folder, identity)
        data = config._raw(folder)
        if data is None:
            data = {"schema": 1, "enabled": {}}
        config.parse(data, str(config.path(folder)))  # refuse to rewrite a file that can't be used
        names = set()
        for entry in entries:
            try:
                names.update(_kept(entry))
            except ValueError:
                pass  # damaged: replaced below by what plugins.json lists
        try:
            owner, own = _listed(folder) or (None, ())
        except ValueError:
            owner, own = None, ()  # damaged: replaced below by what the copy requires
        if owner == identity or owner in entries.values():
            names |= set(own)  # its own list; another universe's, copied here, is not
        names = tuple(sorted(names | {name} if on else names - {name}))
        if names:
            data[FIELD] = {"universe": identity, "plugins": list(names)}
        else:
            data.pop(FIELD, None)

        own_copy = where / _file(folder, identity)
        others = [file for file in copies if file.parent == where and file != own_copy
                  and _matching([file], folder, identity)]

        def copy():  # its own, never another's: naming nothing, it keeps one for its ID or folder from counting here
            where.mkdir(exist_ok=True)
            if names or others:
                write(own_copy, {"schema": 1, "universe": identity, "path": str(folder), "required": list(names)})
            else:
                own_copy.unlink(missing_ok=True)
        steps = [copy, lambda: write(config.path(folder), data)]
        for step in steps if on else reversed(steps):
            try:
                step()
            except OSError as error:
                raise ValueError(f"The list of required plugins was not changed in both places ({error}), so no agent "
                                 f"can start here until the same command is run again") from None
    return names
