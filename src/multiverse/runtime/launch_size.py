"""Native exec size checks without echoing arguments or environment values."""
import os
import struct
import sys

from ..errors import LaunchRefused


def limits():
    entry = 32 * os.sysconf('SC_PAGESIZE') if sys.platform.startswith('linux') else None
    return entry, os.sysconf('SC_ARG_MAX')


def refusal(limit, scope):
    return LaunchRefused(
        f'The launch exceeds the {limit:,}-byte {scope} limit. Shorten its arguments or environment. '
        'For a long task, put the text in an accessible file and give a short task pointing to it.')


def require_fits(argv, environment):
    entry, total = limits()
    sizes = [len(os.fsencode(arg)) + 1 for arg in argv]
    sizes.extend(len(os.fsencode(key)) + len(os.fsencode(value)) + 2 for key, value in environment.items())
    if entry is not None and any(size > entry for size in sizes):
        raise refusal(entry, 'per-argument or environment-entry')
    pointers = len(sizes) * struct.calcsize('P') if entry is not None else 0
    if total > 0 and sum(sizes) + pointers > total:
        raise refusal(total, 'combined command-line and environment')
