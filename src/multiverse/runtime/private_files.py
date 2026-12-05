"""A launch's private file: text that other users of the computer could read on a program's command line.

It is in the run folder, where no sandbox writes by default, and stays while its launch runs, because the program may
read it again.
"""
from contextlib import suppress
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import re

from ..errors import LaunchRefused
from ..store import open_regular
from . import launch_files, paths


def folder(run_root, family):
    """No family can name another folder."""
    return Path(run_root) / Path(f'{family}-settings').name


def keep(run_root, launch_id, family, command):
    """The command's words with its private flag's value in a file, and what the runner checks before it starts."""
    home = paths.prepare(folder(run_root, family))
    at = command.argv.index(command.private_flag) + 1
    path, text = home / f'{launch_id}.json', command.argv[at]
    launch_files.write_files(home, {path.name: text})
    facts = os.stat(path, follow_symlinks=False)
    return ((*command.argv[:at], str(path), *command.argv[at + 1:]),
            {'family': family, 'flag': command.private_flag, 'sha256': sha256(text.encode()).hexdigest(), 'file': [facts.st_dev, facts.st_ino]})


def check(held, run_root, launch_id, argv):
    """This launch's file, open and locked for as long as the launch runs. Raises LaunchRefused unless it is what mv2
    wrote and the only settings that these words give the program."""
    path, handle, directory = folder(run_root, held['family']) / f'{launch_id}.json', None, None
    words = argv[:argv.index('--')] if '--' in argv else argv  # a task may name the flag
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)  # never in a linked folder
        handle = open_regular(path.name, follow=False, dir_fd=directory)
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)  # before it is read
        digest = sha256(handle.read()).hexdigest()
        facts = os.fstat(handle.fileno())  # the file mv2 wrote, which only this user may read
        same = all(map(os.path.samestat, (os.fstat(directory), facts), map(os.lstat, (path.parent, path))))
        same = same and [facts.st_dev, facts.st_ino] == held.get('file') and not facts.st_mode & 0o077
        why = None if same and digest == held['sha256'] else 'was changed after mv2 wrote it'
    except OSError as error:
        why = f'cannot be read and locked ({error.strerror})'
    if directory is not None:
        os.close(directory)
    if (held['flag'], str(path)) not in zip(words, words[1:]) or [word.split('=')[0] for word in words].count(held['flag']) != 1:
        why = 'is not the one on its command line'
    if why is None:
        return handle
    if handle:
        handle.close()
    raise LaunchRefused(f"This launch's private file {path} {why}, so the agent was not started. Start it again.")


def remove(run_root, family, launch_id, *, file_identity=None):
    """Remove this launch's file unless another process holds it: through its folder, never a link, and only the file
    it locked. If given, the recorded file identity must also agree. A launch ID that could name another place does
    nothing."""
    name = f'{launch_id}.json'
    with suppress(OSError):
        directory = os.open(folder(run_root, family), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with open_regular(name, follow=False, dir_fd=directory) as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                facts = os.fstat(handle.fileno())
                if (re.fullmatch(r'[0-9a-f-]{36}\.json', name)
                        and file_identity in (None, [facts.st_dev, facts.st_ino])
                        and os.path.samestat(facts, os.stat(name, dir_fd=directory, follow_symlinks=False))):
                    os.unlink(name, dir_fd=directory)
        finally:
            os.close(directory)
