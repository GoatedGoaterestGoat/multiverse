"""Trust for plugins a universe carries in its own `plugins/` directory.

A repository can carry `.multiverse/plugins/`, and opening it must not run its
code. The user trusts such a plugin at its current content: its path and a
SHA-256 over every one of its files (only `.git` is left out) go in
`~/.multiverse/trusted-plugins.json`, outside every universe. Any change to the
files, compiled bytecode and `node_modules` included, means trusting it again.

What runs is never the universe's directory itself but a copy of exactly the
trusted bytes, in `~/.multiverse/plugin-cache/<sha256>/`, made by hashing the
files as they are copied: the plugin is imported from it and its Claude
directory loaded from it. The copy leaves out compiled Python bytecode, so a
.pyc planted beside a reviewed .py never runs; and what Claude writes into a
directory it loads (tsconfig.json, types) lands in the copy, never changing the
trusted plugin.
"""
import hashlib
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import tempfile
import time

from ..store import lock, now, read_unblocked, retry_missing, write

FILE = "trusted-plugins.json"
CACHE = "plugin-cache"
FINGERPRINTS = "plugin-fingerprints.json"
UNUSED_DAYS = 14  # a copy nothing trusts and nothing used for this long is removed
STAGING_HOURS = 1  # a copy still being made after this long was left by a process that died  # each trusted directory's fingerprint, by the signature of its files
COMPLETE = ".mv2-complete"
COPY_MEMO = "copy:"  # in plugin-fingerprints.json: a cached copy's own memo, by its path
LISTED = ".mv2-files"  # in a copy: the files it was made with, which must stay exactly as trusted
# Not part of a plugin: version control, and the caches Python and test tools write while a plugin is developed or
# its tests run. None of it runs: mv2 runs a trusted plugin from a copy that leaves these out too, and Python
# compiles that copy's own bytecode. Everything else is part of the plugin, whether it runs from source or not.
SKIPPED = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
SKIPPED_FILES = {".coverage"}
SKIPPED_SUFFIXES = (".pyc", ".pyo")
# Code a reviewer cannot read: trust warns about it.
COMPILED = (".so", ".dylib", ".dll", ".pyd", ".node", ".wasm")


def user_directory():
    return Path.home() / ".multiverse"


def _skipped(relative):
    """Whether a path inside a plugin is not part of it (SKIPPED)."""
    relative = Path(relative)
    return (any(part in SKIPPED for part in relative.parts) or relative.name in SKIPPED_FILES
            or relative.suffix in SKIPPED_SUFFIXES)


def _files(directory):
    """(relative path, path) of every file in a plugin, in a fixed order; ValueError for a symbolic link."""
    directory = Path(directory)
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if _skipped(relative):
            continue
        if path.is_symlink():
            raise ValueError(f"{path}: plugins in a universe may not contain symbolic links")
        if path.is_file():
            yield relative, path


def _add(digest, relative, data):
    digest.update(relative.as_posix().encode() + b"\0" + str(len(data)).encode() + b"\0" + data)


def fingerprint(directory):
    """SHA-256 over every file's relative path and bytes, in a fixed order: everything but what is not part of a
    plugin (SKIPPED: `.git`, bytecode, test caches).

    Raises ValueError for a symbolic link, as templates do: trust covers the
    plugin's own files, never something a link points to.
    """
    digest = hashlib.sha256()
    for relative, path in _files(directory):
        _add(digest, relative, path.read_bytes())
    return "sha256:" + digest.hexdigest()


def fingerprint_with(directory, name="plugin.json"):
    """(fingerprint, the bytes of `name` exactly as hashed, or None): what a fingerprint approves, read in the same
    pass. Reads only the plugin's regular files: writes nothing, takes no lock."""
    digest, kept = hashlib.sha256(), None
    for relative, path in _files(directory):
        data = path.read_bytes()
        if relative.as_posix() == name:
            kept = data
        _add(digest, relative, data)
    return "sha256:" + digest.hexdigest(), kept


def events_of(directory, raw):
    """The sorted event types of plugin.json bytes `raw`, or None when they don't make a manifest."""
    from . import manifest as manifests
    try:
        return sorted(manifests.load_bytes(directory, raw).events)
    except (OSError, ValueError):
        return None


def signature(directory):
    """A digest of every file's path, size, modification and change times, inode and mode (no contents).

    Cheap: one stat per file. It changes whenever a file is added, removed or
    written; the change time cannot be set back by hand. Used to skip hashing a
    directory again, and to tell when a plugin's files changed."""
    digest = hashlib.sha256()
    base = str(Path(directory))
    for top, directories, files in os.walk(base):
        directories[:] = sorted(name for name in directories if name not in SKIPPED)
        for name in sorted(files):
            path = os.path.join(top, name)
            if _skipped(os.path.relpath(path, base)):
                continue
            status = os.lstat(path)
            digest.update(f"{os.path.relpath(path, base)}\0{status.st_size}\0{status.st_mtime_ns}\0"
                          f"{status.st_ctime_ns}\0{status.st_ino}\0{status.st_mode}\n".encode())
    return digest.hexdigest()


def current(directory):
    """The fingerprint of `directory`, hashed again only when its files changed since it was last hashed.

    Safe to trust: what runs is the copy made by cached(), which hashes the
    bytes again as it copies them and keeps nothing that does not match."""
    directory = Path(directory).resolve()
    before = signature(directory)
    record = _fingerprints().get(str(directory))
    if isinstance(record, dict) and record.get("signature") == before and isinstance(record.get("fingerprint"), str):
        return record["fingerprint"]
    value = fingerprint(directory)
    if signature(directory) == before:  # unchanged while it was hashed: worth keeping
        _remember(directory, before, value)
    return value


def _fingerprints():
    try:
        data = retry_missing(lambda: read_unblocked(user_directory() / FINGERPRINTS))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


READ_LIMIT = 4 * 1024 * 1024  # a trust map or memo larger than this isn't read where nothing may wait


def read_regular(path, limit=READ_LIMIT, raw=False):
    """A JSON file (its bytes, with `raw`) read without ever waiting: opened without following a link or blocking
    (a FIFO there is refused, never waited on), only as a regular file of at most `limit` bytes, never retried.
    FileNotFoundError when it's absent; OSError or ValueError for anything else it can't be."""
    import stat as stats
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        status = os.fstat(descriptor)
        if not stats.S_ISREG(status.st_mode) or status.st_size > limit:
            raise OSError(f"{path} isn't a regular file of at most {limit} bytes")
        data = os.read(descriptor, limit + 1)
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise OSError(f"{path} is larger than {limit} bytes")
    return data if raw else json.loads(data)


def pins_now(wait=False):
    """The paths trusted-plugins.json pins ({path: record}), read as _records reads, without waiting unless `wait`
    (a status report or a host page never waits): {} when it isn't there, never written or removed (no pins, as
    every trust writer reads it), None when it is there but can't be read (a link, not a regular file, damaged)."""
    try:
        return _records(strict=True, wait=wait)
    except MapUnreadable:
        return None


def written_before():
    """Whether trusted-plugins.json's writers' lock is there: then a miss may be a gap while it's replaced, worth a
    bounded retry where a wait is allowed. No proof it was written (every trust operation takes that lock), so it
    decides only whether to wait, never what a miss means."""
    return (user_directory() / ".trusted-plugins.lock").exists()


def copy_events(value):
    """The event types of the cached copy made at fingerprint `value`, from the plugin.json bytes inside the hash
    that proves the copy is those bytes (its files as listed when it was made, or for an older copy its own files
    or all of them, as _copy_intact checks); None when there's no complete copy or it doesn't hash to `value`."""
    if not valid_fingerprint(value):
        return None  # no path is made from a damaged pin
    target = cache_directory(value)
    if not (target / COMPLETE).is_file():
        return None
    try:
        listed = read_regular(target / LISTED)
    except FileNotFoundError:
        listed = None
    except (OSError, ValueError):
        return None
    present = _present(target)  # the files in the copy, as _copy_intact lists them: nothing outside it
    if listed is not None:
        if (not isinstance(listed, list) or not all(isinstance(item, str) for item in listed)
                or not set(listed) <= set(present)):
            return None  # a damaged list, or one naming what isn't a file of the copy: nothing read
        candidates = [sorted(listed)]
    else:
        candidates = [[name for name in present if not _bookkeeping(target, Path(name))], present]
    for names in candidates:
        digest, kept = hashlib.sha256(), None
        for name in names:
            path = target / name
            if path.is_symlink() or not path.is_file():
                break
            data = path.read_bytes()
            if name == "plugin.json":
                kept = data
            _add(digest, Path(name), data)
        else:
            if "sha256:" + digest.hexdigest() == value:
                return events_of(target, kept)
    return None


def keep_events(directory, value, events):
    """Keep `events` with the pin of `directory` when it still pins `value` and keeps no types yet (a pin made
    before they were kept): written under the trust lock; True when it wrote."""
    return _complete(Path(directory).resolve(), lambda record: "events" not in record
                     and record.get("fingerprint") == value, events=sorted(events))


def _complete(directory, still, **fields):
    """Add `fields` to the record of `directory` while `still(record)`, decided and written under the trust lock; True
    when it wrote."""
    with lock(user_directory() / ".trusted-plugins.lock"):
        try:
            records = _records(strict=True)
        except MapUnreadable:
            return False
        record = records.get(str(directory))
        if not isinstance(record, dict) or not still(record):
            return False
        records[str(directory)] = {**record, **fields}
        write(user_directory() / FILE, {"schema": 1, "plugins": records})
    return True


def _pin_record(value, events, before, entry):
    record = {"fingerprint": value, "trusted_at": now()}
    if events is not None:
        record["events"] = sorted(events)  # the approved copy's event types: the journal reads them, never hashes
    if places := _with_place(before, entry):
        record["places"] = places
    return record


def places_of(record):
    """{entry of a universe's plugins/: that universe's ID, or None} where a trust record's copy was trusted: the folder
    itself, or a link that leads to it. Kept so that a link or a universe that moved is noticed."""
    record = record if isinstance(record, dict) else {}
    one, places = record.get("place"), record.get("places")  # `place`: one link, as it was written at first
    return {**({one: None} if isinstance(one, str) else {}), **(places if isinstance(places, dict) else {})}


def _with_place(record, entry):
    owner = universe_of(entry)
    linked = str(Path(entry).resolve()) != str(entry)
    return {**places_of(record), **({str(entry): owner} if owner is not None or linked else {})}


def universe_of(entry):
    """The ID of the universe whose plugins/ `entry` is in; None when it is in none, or that can't be told."""
    folder = Path(entry).parent
    try:
        found = read_regular(folder.parent / "universe.json") if folder.name == "plugins" else None
    except (OSError, ValueError, RecursionError):
        return None
    identity = found.get("id") if isinstance(found, dict) else None
    return identity if isinstance(identity, str) and identity else None


def keep_place(entry):
    """Complete the record of the copy at `entry`, in a universe's plugins/, made before records kept places: only while
    its files are exactly those trusted, so it approves nothing. Returns whether it wrote."""
    directory = Path(entry).resolve()
    record = _records().get(str(directory))
    if not isinstance(record, dict) or verify(directory)[0] != "trusted":
        return False
    places = _with_place(record, entry)
    return places != places_of(record) and _complete(directory, lambda now: now == record, places=places)


def _remember(directory, value_signature, value):
    try:
        with lock(user_directory() / ".plugin-fingerprints.lock"):
            records = _fingerprints()
            records[str(directory)] = {"signature": value_signature, "fingerprint": value}
            write(user_directory() / FINGERPRINTS, records)
    except OSError:
        pass  # only a cache: the next process hashes again


def compiled(directory):
    """What a reviewer cannot read: compiled files and node_modules, as relative paths (node_modules once)."""
    found = set()
    for relative, _ in _files(directory):
        if "node_modules" in relative.parts:
            found.add(Path(*relative.parts[:relative.parts.index("node_modules") + 1]).as_posix() + "/")
        elif relative.suffix in COMPILED:
            found.add(relative.as_posix())
    return sorted(found)


FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}")  # what fingerprint() writes, and so the only pin a pin can be


def valid_fingerprint(value):
    """Whether `value` is a fingerprint as fingerprint() writes it: only such a pin approves anything or names a
    cached copy."""
    return isinstance(value, str) and FINGERPRINT.fullmatch(value) is not None


def cache_directory(value):
    return user_directory() / CACHE / value.split(":", 1)[-1]


def cached(directory, value):
    """The copy of the plugin at `directory` whose fingerprint is `value`, made now if needed; its path.

    The bytes are hashed as they are copied, so the copy is exactly what was
    trusted: if the plugin changed meanwhile, nothing is kept and ValueError
    says so. What is not part of a plugin (SKIPPED: bytecode and test caches)
    is neither hashed nor copied, so Python compiles the copy's own; the copy
    is used only once complete."""
    target = cache_directory(value)
    if (target / COMPLETE).is_file():
        if not _copy_intact(target, value):
            # Its trusted files changed after it was made: an edit there is tampering, and never runs.
            raise ValueError(f"the cached copy of this plugin at {target} was edited after it was trusted, so it "
                             f"won't run: remove that folder, and mv2 makes it again from the trusted plugin")
        try:
            os.utime(target / COMPLETE)  # used: kept while anything uses it (prune_cache)
        except OSError:
            pass
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".copy-", dir=target.parent))
    try:
        digest = hashlib.sha256()
        for relative, path in _files(directory):
            data = path.read_bytes()
            _add(digest, relative, data)
            copy = staging / relative
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(data)
            os.chmod(copy, path.stat().st_mode & 0o777)
        if "sha256:" + digest.hexdigest() != value:
            raise ValueError(f"{directory} changed while it was copied; review it, then trust it again")
        (staging / LISTED).write_text(json.dumps([relative.as_posix() for relative, _ in _files(staging)]) + "\n")
        (staging / COMPLETE).write_text(value + "\n")
        try:
            staging.rename(target)
        except OSError:  # another process made the same copy first
            if not (target / COMPLETE).is_file():
                raise
        return target
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _bookkeeping(target, relative):
    """Whether `relative`, a file added to a copy, is what Claude Code writes into a plugin directory it loads, at
    an interactive start (checked on 2.1.327-2.1.328): `tsconfig.json` beside the directory's `.claude-plugin/`, and
    anything under `.claude-plugin/types/`, whose bytes follow the running Claude version. None of it runs."""
    parts = relative.parts
    for index in range(len(parts) - 2):
        if parts[index] == ".claude-plugin" and parts[index + 1] == "types":
            return True
    return relative.name == "tsconfig.json" and (Path(target) / relative.parent / ".claude-plugin").is_dir()


def _digest(target, names):
    digest = hashlib.sha256()
    for name in names:
        path = Path(target) / name
        if path.is_symlink() or not path.is_file():
            return None
        _add(digest, Path(name), path.read_bytes())
    return "sha256:" + digest.hexdigest()


def _present(target):
    """Every file in a copy that Python or Claude could load, as relative names: what _files lists, and bytecode
    too, since Python imports a lone `module.pyc` or `package/__init__.pyc` as it is, wherever it sits. A copy's
    `__pycache__` folders are removed first: mv2 writes none there (loader._keep_bytecode_out), and one that stays
    counts as added. Only folders no import can name (`.git` and test caches) and the copy's own records are left
    out."""
    for folder in sorted(target.rglob("__pycache__"), reverse=True):
        if folder.is_dir() and not folder.is_symlink():
            shutil.rmtree(folder, ignore_errors=True)
    found = []
    for path in sorted(target.rglob("*")):
        relative = path.relative_to(target)
        if relative.as_posix() in (COMPLETE, LISTED) or relative.name in SKIPPED_FILES:
            continue
        if any(part in SKIPPED and part != "__pycache__" for part in relative.parts):
            continue
        if path.is_symlink() or path.is_file():
            found.append(relative.as_posix())
    return sorted(found)


def _copy_intact(target, value):
    """Whether a copy is still exactly what was trusted as `value`: every file it was made with (`.mv2-files`) the
    trusted bytes, and nothing added but Claude's bookkeeping (_bookkeeping), since an added module could run. A
    copy with no list (made before it was kept, or with it removed) must hash to `value` over its files, Claude's
    additions left out or not, and is then given its list. The listed files' stats are kept, so an unchanged copy
    is hashed once."""
    target = Path(target)
    present = _present(target)
    try:
        listed = read_unblocked(target / LISTED)
    except FileNotFoundError:
        listed = None
    except (OSError, ValueError):
        return False
    if listed is None:
        own = [name for name in present if not _bookkeeping(target, Path(name))]
        for names in (own, present):
            if _digest(target, names) == value:
                try:
                    (target / LISTED).write_text(json.dumps(names) + "\n")  # checked now: kept from here on
                except OSError:
                    pass
                return True
        return False
    if not isinstance(listed, list) or not all(isinstance(item, str) for item in listed):
        return False
    if not set(listed) <= set(present):
        return False  # a trusted file is gone
    if any(not _bookkeeping(target, Path(name)) for name in set(present) - set(listed)):
        return False  # something added that could run
    stats = hashlib.sha256()
    for name in sorted(listed):
        status = os.lstat(target / name)
        stats.update(f"{name}\0{status.st_size}\0{status.st_mtime_ns}\0{status.st_ctime_ns}\0"
                     f"{status.st_ino}\0{status.st_mode}\n".encode())
    key = COPY_MEMO + str(target.resolve())
    record = _fingerprints().get(key)
    if isinstance(record, dict) and record.get("signature") == stats.hexdigest():
        return record.get("fingerprint") == value
    found = _digest(target, sorted(listed))
    if found is not None:
        _remember(key, stats.hexdigest(), found)
    return found == value


def used_lately(copy):
    """Whether something used the cached copy at `copy` within UNUSED_DAYS (a launch or load marks the copy it
    uses), as far as can be told: a copy whose times can't be read counts as used. Such a copy may be what a
    running plugin's files are, so nothing removes it yet."""
    try:
        marker = Path(copy) / COMPLETE
        used = marker.stat().st_mtime if marker.is_file() else Path(copy).stat().st_mtime
    except OSError:
        return True
    return time.time() - used < UNUSED_DAYS * 86400


def prune_cache():
    """Remove copies in ~/.multiverse/plugin-cache that no trusted plugin points at and that nothing used for
    UNUSED_DAYS (a launch or load marks the copy it uses), and staging directories a process left behind.
    A copy something still trusts is never removed. Returns the paths removed; never raises."""
    removed = []
    base = user_directory() / CACHE
    try:
        children = list(base.iterdir())
    except OSError:
        return removed
    try:
        records = _records(strict=True)
    except MapUnreadable:
        return removed  # which copies are trusted can't be told: none is removed
    trusted = {record.get("fingerprint") for record in records.values() if isinstance(record, dict)}
    now_ = time.time()
    for path in children:
        try:
            if path.name.startswith(".copy-"):
                if now_ - path.stat().st_mtime < STAGING_HOURS * 3600:
                    continue
            elif "sha256:" + path.name in trusted:
                continue
            elif used_lately(path):
                continue
            shutil.rmtree(path)
            removed.append(path)
        except OSError:
            continue
    return removed


class MapUnreadable(OSError):
    """trusted-plugins.json is there but can't be read: what it approves is unknown, and nothing writes over it."""


def _records(strict=False, wait=True):
    """The pins in trusted-plugins.json ({path: record}), read as read_regular reads (no link followed, a FIFO never
    waited on), with a gap while it's replaced retried (bounded) when `wait`. {} when it isn't there (no pins, even
    if it was written before: a reset). One that is there but can't be read: MapUnreadable with `strict`, which
    every writer passes so it never replaces approvals someone could restore; else {}, so nothing reads as
    trusted."""
    path = user_directory() / FILE
    try:
        data = retry_missing(lambda: read_regular(path), path=path) if wait else read_regular(path)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        if strict:
            raise MapUnreadable(f"{path} can't be read ({error}); fix it, or remove it to start over (each plugin "
                                f"you trusted then needs mv2 plugins trust again)") from None
        return {}
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if isinstance(plugins, dict):
        return plugins
    if strict:
        raise MapUnreadable(f"{path} can't be read (its plugins aren't a map); fix it, or remove it to start over "
                            f"(each plugin you trusted then needs mv2 plugins trust again)")
    return {}


def state(directory):
    """`trusted`, `changed` (trusted at other content) or `untrusted`."""
    return verify(directory)[0]


def verify(directory):
    """(state, fingerprint): the fingerprint is the trusted one when the state is `trusted`, else None."""
    directory = Path(directory).resolve()
    record = _records().get(str(directory))
    if not isinstance(record, dict):
        return "untrusted", None
    try:
        value = current(directory)
    except (OSError, ValueError):
        return "changed", None
    return ("trusted", value) if record.get("fingerprint") == value else ("changed", None)


def when_trusted(path):
    """The manifest of the plugin a person trusted at `path` (as the trust list names it), from mv2's copy of it; None
    when that can't be told."""
    from . import manifest
    try:
        return manifest_now(cache_directory(_records()[str(path)]["fingerprint"]))
    except (KeyError, TypeError, ValueError, OSError, RecursionError, manifest.ManifestError):
        return None


def manifest_now(directory):
    """The manifest in `directory`, read so that a pipe put there is never waited on."""
    from . import manifest
    return manifest.load_bytes(directory, read_regular(Path(directory) / manifest.FILE, raw=True))


def trust(directory, *, exact=False, place=None):
    """Trust the plugin at `directory` as it is now; returns its fingerprint. Raises ValueError when it isn't there, has
    no plugin.json that can be read, or was trusted as another plugin, or with `exact` when it now leads to another
    folder than the one named. `place`: its entry in a universe's plugins/, which may be a link."""
    from . import manifest
    named, directory = directory, Path(directory).resolve()
    if exact and str(directory) != str(named):
        raise ValueError(f"{named} now leads to another folder, {directory}, so nothing was trusted")
    if not directory.is_dir():
        raise ValueError(f"{directory} isn't there, so nothing was trusted")
    try:
        name, was = manifest.load(directory).name, when_trusted(directory)
    except manifest.ManifestError as error:
        raise ValueError(f"{error}, so nothing was trusted") from None
    if was is not None and was.name != name:
        raise ValueError(f"{directory} was trusted as {was.name} and now says {name}, so nothing was trusted: put the "
                         f"name back, or run mv2 plugins prune {shlex.quote(str(directory))} first")
    before = signature(directory)
    value, raw = fingerprint_with(directory)
    if signature(directory) == before:
        _remember(directory, before, value)
    events = events_of(directory, raw)  # of exactly the bytes trusted; no copy made, so an edit after still won't run
    path = user_directory() / FILE
    with lock(user_directory() / ".trusted-plugins.lock"):
        records = _records(strict=True)
        records[str(directory)] = _pin_record(value, events, records.get(str(directory)), place or directory)
        write(path, {"schema": 1, "plugins": records})
    prune_cache()
    return value


def pin(directory, value, events=None):
    """Trust whatever at `directory` has fingerprint `value`, without reading it: the installer pins what the
    person approved before the files arrive there, so they're never there unpinned. `events`: the event types of
    those bytes, when known."""
    directory = Path(directory).resolve()
    with lock(user_directory() / ".trusted-plugins.lock"):
        records = _records(strict=True)
        records[str(directory)] = _pin_record(value, events, records.get(str(directory)), directory)
        write(user_directory() / FILE, {"schema": 1, "plugins": records})


def pin_first(directory, value, events=None):
    """Pin `directory` at fingerprint `value` only if nothing pins it yet, deciding and writing under the trust
    lock; True when it pinned. A trust map that is there but can't be read pins nothing. `events`: the event types
    of those bytes, when known."""
    directory = Path(directory).resolve()
    path = user_directory() / FILE
    with lock(user_directory() / ".trusted-plugins.lock"):
        try:
            records = _records(strict=True)
        except MapUnreadable:
            return False
        if str(directory) in records:
            return False
        records[str(directory)] = _pin_record(value, events, None, directory)
        write(path, {"schema": 1, "plugins": records})
        return True


def forget(directory):
    """Stop trusting the plugin at `directory`; True when it was trusted."""
    directory = Path(directory).resolve()
    with lock(user_directory() / ".trusted-plugins.lock"):
        records = _records(strict=True)
        removed = records.pop(str(directory), None) is not None
        if removed:
            write(user_directory() / FILE, {"schema": 1, "plugins": records})
    prune_cache()
    return removed
