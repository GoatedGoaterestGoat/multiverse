"""Read Codex's committed rollout selection without opening live SQLite sidecars."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory
import time


MAX_STATE_BYTES = 512 << 20
MAX_STATE_SECONDS = 5


# Repeated view and body checks need only the selected name, never database contents.
_last_selection = None


def _stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError('Invalid Codex state file')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _files(db):
    if _stamp(Path(str(db) + '-journal')) is not None:
        raise OSError('Cannot read Codex state during recovery')
    return _stamp(db), _stamp(Path(str(db) + '-wal'))


def _copy(source, target, size, check):
    check()
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise OSError('Invalid Codex state file')
        with target.open('xb') as dest:
            while size:
                check()
                block = src.read(min(size, 1 << 20))
                if not block:
                    raise OSError('Truncated Codex state file')
                dest.write(block)
                size -= len(block)


def _query(path, native_id, check, stop, *, immutable):
    check()
    uri = path.as_uri() + ('?mode=ro&immutable=1' if immutable else '?mode=ro')
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as connection:
        check()
        connection.set_progress_handler(lambda: time.monotonic() >= stop, 1000)
        connection.execute('PRAGMA trusted_schema=OFF')
        row = connection.execute('SELECT rollout_path FROM threads WHERE id = ?', (native_id,)).fetchone()
    check()
    if row is None:
        return None
    if not isinstance(row[0], str) or not row[0].endswith(('.jsonl', '.jsonl.zst')):
        raise OSError('Invalid Codex rollout selection')
    return row[0].removesuffix('.zst')


def _read(db, native_id, stamps, check, stop):
    main, wal = stamps
    if main is None:
        if wal is not None:
            raise OSError('Missing Codex state database')
        return None
    if wal is None or not wal[2]:
        return _query(db, native_id, check, stop, immutable=True)
    # immutable ignores WAL commits. Even mode=ro can create -wal and -shm if
    # the last writer exits between a stat and sqlite3_open. Let SQLite rebuild
    # the WAL index only in a private directory, using a stable pair of files.
    with TemporaryDirectory(prefix='mv2-codex-state-') as directory:
        private = Path(directory) / db.name
        _copy(db, private, main[2], check)
        _copy(Path(str(db) + '-wal'), Path(str(private) + '-wal'), wal[2], check)
        return _query(private, native_id, check, stop, immutable=False)


def selected(session, home, check_reader, *, deadline):
    """Use the recorded service's database home, never the reader's environment."""
    global _last_selection
    stop = min(deadline, time.monotonic() + MAX_STATE_SECONDS)

    def check():
        check_reader()
        if time.monotonic() >= stop:
            raise TimeoutError('Codex state read exceeded its deadline')

    check()
    service = session.service
    scope = service.identity.scope if service and service.identity.provider == 'codex' else {}
    directory = scope.get('CODEX_SQLITE_HOME') if scope.get('CODEX_HOME') == home else None
    if directory is not None and (not isinstance(directory, str) or not directory or '\0' in directory):
        raise OSError('Invalid Codex database home')
    db = Path(directory or home) / 'state_5.sqlite'
    if not db.is_absolute():
        raise OSError('Invalid Codex database home')
    remaining = MAX_STATE_BYTES
    for _ in range(2):
        check()
        before = _files(db)
        remaining -= sum(stamp[2] for stamp in before if stamp)
        if remaining < 0:
            raise OSError('Codex state snapshot exceeds its byte limit')
        key = db, session.native_id, before
        cached = _last_selection
        if cached and cached[0] == key:
            return cached[1]
        try:
            result = _read(db, session.native_id, before, check, stop)
        except (sqlite3.Error, OSError) as error:
            check()  # Preserve the caller's deadline exception on SQLite interrupt.
            if before != _files(db):
                continue
            raise OSError('Cannot read Codex state') from error
        check()
        if before == _files(db):
            _last_selection = key, result
            return result
    raise OSError('Codex state changed during the read')
