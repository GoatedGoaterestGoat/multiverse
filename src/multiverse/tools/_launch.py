"""Presentation of a launch refused before the normal result was returned."""
import sys

from ..errors import WeakenedLimits
from ..runtime import lifecycle
from .. import universe
from ..universe import agents


def add_weaker_limits_flag(parser):
    parser.add_argument('--accept-weaker-limits', action='store_true',
                        help='Accept weaker required-plugin limits once. Has no effect on agent, plugin or message launches, including wakes')


def confirm(run, *, json, accept_weaker_limits, **kwargs):
    fingerprint = None
    while True:
        try:
            return run(ask_weaker_limits=True, weaker_limits_confirmation=fingerprint,
                       accept_weaker_limits=accept_weaker_limits, **kwargs)
        except WeakenedLimits as error:
            if json or not (sys.stdin.isatty() and sys.stdout.isatty()):
                raise
            print("Required plugin limits would be weaker.", *error.lines, sep="\n", file=sys.stderr)
            try:
                answer = input("Continue once? [y/N] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = ''
            if answer not in ('y', 'yes'):
                raise ValueError('Launch cancelled.') from None
            fingerprint = error.fingerprint


def failure_record(root, reference, error):
    """Read saved context if available; never mutate it or observe a terminal."""
    record = {'name': reference}
    try:
        root = universe.resolve(root)
        directory = agents.directory(root, reference)
        record = lifecycle.launch_result(root, directory)
    except (OSError, ValueError, TypeError, KeyError):
        pass  # Failure to enrich the result cannot hide the original refusal.
    challenge = ({'code': 'confirmation_required', 'warnings': list(error.lines)}
                 if isinstance(error, WeakenedLimits) else {})
    return {**record, 'ok': False, 'ready': False, 'error': str(error), 'reason': str(error), **challenge}
