"""A wait and a look at the clock, which Claude has no tool for and does in `Bash`.

Only these exact commands are read as `pause` and `current_time`, and only once their result is there. Joined to anything
else, with another unit, in the background, refused, or failed, they are ordinary shell calls. A wait that was stopped
while it ran is an interrupted `pause`.
"""
from decimal import Decimal
import re

from ..... import normalized_transcript as nt
from ..results import Interruption, text_of
from .shell import STOPPED, ShellResult

TIME_COMMAND = "date -u '+%Y-%m-%d %H:%M:%S UTC'"
_TIME = re.compile(r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d( UTC)?')
_SLEEP = re.compile(r'sleep (\d+(?:\.\d{1,3})?)')


def _sleep(duration_ms):
    """The command for a wait: seconds, as short as they can be written."""
    seconds = Decimal(duration_ms) / 1000
    return f'sleep {seconds:f}'.rstrip('0').rstrip('.') if seconds % 1 else f'sleep {int(seconds)}'


def _settle(given, record, ctx):
    """The arguments of a wait or a look at the clock, or None for an ordinary command."""
    command, ran = given['command'], isinstance(record, ShellResult) and not (
        record.exit_code and not record.interrupted or record.background or record.killed or record.timed_out_after)
    if command == TIME_COMMAND:
        return nt.CurrentTimeArgs() if ran and (shown := _TIME.fullmatch(record.output)) and shown[1] else None
    waited = _SLEEP.fullmatch(command)
    stopped = isinstance(record, Interruption) and record.kind == 'cancelled' and record.started
    if waited is None or not (stopped or ran and not record.output):
        return None
    duration = int(Decimal(waited[1]) * 1000)
    return nt.PauseArgs(duration_ms=duration) if _sleep(duration) == command else None


def _paused(args, record, ctx):
    if record.interrupted:
        return nt.PauseDetail(outcome='interrupted'), ()
    return nt.PauseDetail(outcome='completed', duration_ms=args.duration_ms), ()


def _pause_record(args, detail, parts, ctx):
    if detail.outcome == 'completed':
        return ShellResult(exit_code=0)
    if ctx.harness == 'claude':  # in Claude's older words; an interruption has a record of its own
        return ShellResult(interrupted=True)
    if detail.duration_ms is not None:
        ctx.lost('pause', 'duration_ms')
    return STOPPED


def _time_record(args, detail, parts, ctx):
    """The line the command prints. The normalized time ends in ' UTC' as well, but a record made otherwise may lack it."""
    time = detail.time or text_of(parts) or ''
    found = _TIME.fullmatch(time)
    return ShellResult(f'{time} UTC' if found and not found[1] else time, exit_code=0)


SETTLE = {'Bash': _settle}
CALLS = {'pause': lambda args, ctx: ('Bash', {'command': _sleep(args.duration_ms)}),
         'current_time': lambda args, ctx: ('Bash', {'command': TIME_COMMAND})}
DETAILS = {'pause': (_paused, _pause_record),
           'current_time': (lambda args, record, ctx: (nt.CurrentTimeDetail(outcome='ok', time=record.output), ()), _time_record)}
