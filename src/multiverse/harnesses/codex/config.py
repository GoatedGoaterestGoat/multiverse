"""Read the selected Codex config without opening credential data."""
import os
from pathlib import Path
import stat
import tomllib


MAX_CONFIG_BYTES = 1 << 20


def read_config(home: Path, *, require_login=False):
    credentials = set()
    for name in ('auth.json', 'auth.lock'):
        path = home / name
        try:
            info = path.stat()
        except FileNotFoundError:
            if require_login and name == 'auth.json':
                raise
            # A dangling credential link cannot establish a safe inode to exclude.
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise ValueError('Dangling Codex credential link') from None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Invalid Codex credential file')
        credentials.add((info.st_dev, info.st_ino))

    try:
        descriptor = os.open(home / 'config.toml', os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}
    try:
        # Read the validated descriptor. A FIFO must not block preflight.
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) in credentials:
            raise ValueError('Invalid Codex configuration file')
        raw = bytearray()
        while len(raw) <= MAX_CONFIG_BYTES:
            block = os.read(descriptor, MAX_CONFIG_BYTES + 1 - len(raw))
            if not block:
                break
            raw.extend(block)
    finally:
        os.close(descriptor)
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError('Codex configuration exceeds 1 MiB')
    return tomllib.loads(raw.decode())
