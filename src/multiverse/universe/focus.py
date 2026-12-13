"""An agent's focus: while it lasts, steer and follow-up messages from agents wait in the agent's inbox.

An agent focuses when its answer needs the person's attention, so that steer and
follow-up messages cannot start other work and bury the question. `focus.json` in
the agent directory holds the focus while it lasts:

    {"id": ..., "since": ISO time, "until": ISO time or null, "turns": 1, 2 or null, "by": "agent" or "user"}

`until` ends it at a time. `turns` counts the turn ends still to come: when the
harness status goes to idle from working, or from waiting that began inside a turn,
`turn_ended` counts one, and the last removes the file. A command's dialog opened
while the agent is idle waits outside any turn and doesn't count. With neither, it
lasts until `end`. Readers never remove an expired record; the next `start` or `end`
replaces it.

A steer or follow-up sent during the focus is saved as an inbox-only message that
names the focus (`hold`). `focus-last.json` outlives the focus, however it ends:

    {"id": ..., "since": ISO time, "held": messages held, "report": null, "listener" or "note", "note": ID}

so `mv2 held` finds that focus's messages, and the report lets one of a listener
or the turn-end note tell the agent about them, never both: a listener claims it
once its line printed, the note once it is saved (`note` is its message ID).

Starting a focus and counting a turn end both happen under the agent's runtime
lock, so a turn end saved before a `focus --turn` never counts against it.
`start` also holds the send lock, so a send that found no focus finishes first.
Lock order: send, launch, runtime, focus, inbox. listen and mv2 held hold the focus lock while they
decide, so no focus begins between their check and their read.

The tmux status line reads this file with its own copy of `active`.
"""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
import re
import stat
import subprocess
import sys

from ..harnesses.types import normalize_session_id
from ..store import lock, open_regular, uid, write, retry_missing

FILE = "focus.json"
LAST = "focus-last.json"
# Each running `mv2 listen` holds this shared; the turn-end note waits for a live one to claim the report.
LISTENING = ".listen.lock"
# How long the turn-end note waits for a live listener to claim the report before it sends the note itself.
LISTENER_WAIT = 10
# A day is the longest timed focus: one that outlives its question is forgotten.
LONGEST = 86400
DURATION = re.compile(r"(\d+(?:\.\d+)?)([smhd])")
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
# A focus record is a few short fields; anything larger is damage, not a focus. The tmux bar's limit.
READ_LIMIT = 1024 * 1024


def seconds(value):
    """`5m`, `20m`, `1h`, `1h30m` or `90s` in seconds."""
    text = str(value).strip().lower()
    parts = DURATION.findall(text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        raise ValueError("Give the focus a duration such as 5m, 20m, 1h or 1h30m")
    total = sum(float(number) * UNITS[unit] for number, unit in parts)
    if not 0 < total <= LONGEST:
        raise ValueError("A timed focus lasts more than 0 seconds and at most 1d; leave out --for to focus until unfocused")
    return total


def _time(value):
    stamp = datetime.fromisoformat(value)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def active(record, at=None):
    """Whether a focus record is still in effect. A damaged one is not: it must never block messages.

    In effect means a readable `since`, `by` the agent or the user, `turns` absent or 1 or 2 (all that
    `start` writes), and `until` absent or in the future but no further than the longest focus, which also
    keeps `ends` and `short` in range.
    """
    at = at or datetime.now(timezone.utc)
    try:
        _time(record["since"])
        turns = record.get("turns")
        if record.get("by") not in ("agent", "user") or turns is not None and (type(turns) is not int
                                                                               or turns not in (1, 2)):
            return False
        until = record.get("until")
        return until is None or at < _time(until) <= at + timedelta(seconds=LONGEST)
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        return False


def _read(agent_dir, name=FILE, *, retry=True):
    """The focus record, or None for anything but a small JSON object in a regular file."""
    try:
        # Non-blocking, so a FIFO in its place never hangs a reader. The descriptor is closed here: wrapping
        # a directory's would fail and leak it.
        open_record = lambda: os.open(agent_dir / name, os.O_RDONLY | os.O_NONBLOCK)
        descriptor = retry_missing(open_record) if retry else open_record()
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return None
            with os.fdopen(descriptor, "rb", closefd=False) as source:
                data = source.read(READ_LIMIT + 1)
        finally:
            os.close(descriptor)
        record = json.loads(data) if len(data) <= READ_LIMIT else None
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def current(agent_dir, *, observed_missing=()):
    """The focus in effect, or None; listing may supply its read-only absence snapshot."""
    if agent_dir / FILE in observed_missing:
        return None
    record = _read(agent_dir)
    return record if active(record) else None


def hint(agent_dir):
    """One optimistic polling read; never authorizes output or a focus mutation."""
    record = _read(agent_dir, retry=False)
    return record if active(record) else None


def identity(record):
    """The focus's id; a focus saved before ids existed is known by its `since`."""
    value = record.get("id")
    return value if isinstance(value, str) and value else record.get("since")


def last(agent_dir):
    """The latest focus, in effect or ended: `{"id", "since", "held", "report"}`, or None."""
    record = _read(agent_dir, LAST)
    if record and isinstance(record.get("id"), str) and record["id"]:
        return record
    record = _read(agent_dir)  # a timed focus from before focus-last.json existed
    return {"id": identity(record), "since": record["since"], "held": 0} if record and isinstance(
        record.get("since"), str) else None


class NoTurns(ValueError):
    """The harness is not reporting its status now, so no turn end would ever count."""


def start(agent_dir, *, duration=None, turn=False, by="user"):
    """Focus for `duration` seconds, until the agent's next turn ends, or until `end`.

    The status is read under the runtime lock, so a turn end is counted either
    before this focus exists or against it, never lost in between. An agent
    focusing itself is always mid-turn, and so is one that is working: that turn
    finishes first, so the next turn is the one after it. For one that is waiting on
    the person, or idle, the turn that takes the person's answer is the one that ends
    it. Refocusing keeps the original `since`.
    """
    if duration is not None and turn:
        raise ValueError("Choose a duration or the next turn, not both")
    from .agents import runtime
    # The send lock: a send or retry that found no focus finishes before this one starts.
    # No lock creates a folder, so a removed agent isn't recreated here. The write below still would, if the
    # agent were moved or removed while these are held.
    with (lock(agent_dir / ".send.lock", create_parent=False), lock(agent_dir / ".runtime.lock", create_parent=False),
          lock(agent_dir / ".focus.lock", create_parent=False)):
        status = runtime(agent_dir).get("status")
        if turn and status not in ("working", "waiting", "idle"):
            raise NoTurns(status)
        stamp = datetime.now(timezone.utc)
        previous = current(agent_dir)
        record = {"id": identity(previous) if previous else uid(),
                  "since": previous["since"] if previous else stamp.isoformat(),
                  "until": (stamp + timedelta(seconds=duration)).isoformat() if duration is not None else None,
                  "turns": (2 if by == "agent" or status == "working" else 1) if turn else None, "by": by}
        if not previous or (last(agent_dir) or {}).get("id") != record["id"]:
            write(agent_dir / LAST, {"id": record["id"], "since": record["since"], "held": 0, "report": None})
        write(agent_dir / FILE, record)
    return record


def holds(sender):
    """Whether a focus holds this sender's steer and follow-up: an agent's (its `agent_id` is set, or it was sent
    from an agent's process, `agent_process`), or a sender that can't be read. A person's and a plugin's reach the
    agent as usual, as what is typed in its terminal does."""
    return not isinstance(sender, dict) or bool(sender.get("agent_id")) or sender.get("agent_process") is True


def hold(agent_dir, save):
    """Save a message for the focus in effect with `save(focus_id)`, under the focus lock, and count it.

    Returns (the focus, what `save` returned), or None when no focus is in effect, so the caller delivers
    it as usual. Under the lock, a turn end that ends the focus comes wholly before or after the save.
    """
    with lock(agent_dir / ".focus.lock", create_parent=False):
        record = current(agent_dir)
        if record is None:
            return None
        focus_id = identity(record)
        saved = save(focus_id)
        latest = _read(agent_dir, LAST) or {}
        if latest.get("id") != focus_id:
            latest = {"id": focus_id, "since": record["since"], "held": 0, "report": None}
        held = latest.get("held")
        write(agent_dir / LAST, {**latest, "held": (held if type(held) is int and held > 0 else 0) + 1})
    return record, saved


def locked(agent_dir, *, blocking=True):
    """The focus lock: no focus starts, ends or counts a turn while it is held."""
    return lock(agent_dir / ".focus.lock", create_parent=False, blocking=blocking)


def claim_locked(agent_dir, focus_id, by):
    """Claim telling the agent about `focus_id`'s held messages, once: True for the first claim of the
    latest focus, False after another claim or once a newer focus began. The caller holds the focus lock."""
    latest = _read(agent_dir, LAST)
    if not latest or latest.get("id") != focus_id or latest.get("report") or current(agent_dir):
        return False
    write(agent_dir / LAST, {**latest, "report": by})
    return True


def reconcile_locked(agent_dir, focus_id, *, blocking=True):
    """The latest focus record, with an unclaimed report taken by `focus_id`'s note if one was saved.

    The note is saved and then the report committed to it; a writer that died or failed between the two left a
    saved note, which stays the report: nothing tells the agent again, and nothing sends it again. The caller
    holds the focus lock. `blocking` is the inbox lock's.
    """
    latest = _read(agent_dir, LAST)
    if not latest or latest.get("id") != focus_id or latest.get("report"):
        return latest
    from . import mailbox
    saved = mailbox.focus_note(agent_dir, focus_id, blocking=blocking)
    if saved:
        commit_note(agent_dir, focus_id, saved)
        return _read(agent_dir, LAST)
    return latest


def commit_note(agent_dir, focus_id, message_id):
    """Record that the turn-end note about `focus_id` was saved as message `message_id`. The caller holds the
    focus lock and has checked that nothing claimed the report."""
    write(agent_dir / LAST, {**_read(agent_dir, LAST), "report": "note", "note": message_id})


def began(record):
    """When a focus record began, or None."""
    try:
        return _time(record["since"])
    except (KeyError, TypeError, ValueError):
        return None


def note(count):
    """What the agent is told when its focus ends with held messages it has not read."""
    noun = "message" if count == 1 else "messages"
    return (f"You received {count} steer or follow-up {noun} during your focus. "
            f"Use mv2 held to check only {'that message' if count == 1 else 'those messages'}.")


class Listening:
    """A listener's registration, so the turn-end note waits for its claim; it never stands in for one.

    A shared lock on `.listen.lock`, released by the kernel even when the listener is killed. It never
    waits: `register` takes it when it is free, and the listener tries again on its next poll.
    """
    def __init__(self, path):
        self.handle = open_regular(path, 'a')
        self.registered = False

    def register(self):
        if not self.registered:
            try:
                fcntl.flock(self.handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                self.registered = True
            except BlockingIOError:
                pass  # `listener`'s probe holds it for an instant
        return self.registered

    def __enter__(self):
        self.register()
        return self

    def __exit__(self, *_):
        self.handle.close()


def _listener_lock(agent_dir, launch_id):
    if launch_id is None:
        return agent_dir / LISTENING
    if normalize_session_id(launch_id) != launch_id:
        raise ValueError('Invalid listener launch ID')
    launch = agent_dir / 'launches' / launch_id
    path = launch / LISTENING
    if launch.is_symlink() or path.is_symlink():
        raise ValueError('Invalid listener registration path')
    return path


def listening(agent_dir, *, launch_id=None):
    return Listening(_listener_lock(agent_dir, launch_id))


def listener(agent_dir, *, launch_id=None):
    """Whether a live listener is registered for this agent or the specified launch."""
    try:
        with ExitStack() as probe:
            path = _listener_lock(agent_dir, launch_id)
            if launch_id is not None:
                # Serialize the probes so their temporary shared locks cannot establish a listener.
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                probe.callback(os.close, directory)
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle = probe.enter_context(open_regular(path))
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if launch_id is None:
                    return True
                # A concurrent exclusive probe does not establish a shared listener.
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
            fcntl.flock(handle, fcntl.LOCK_UN)
    except (OSError, ValueError):
        pass
    return False


def end(agent_dir):
    """Remove the focus. Returns the record that was in effect, or None."""
    with lock(agent_dir / ".focus.lock", create_parent=False):
        record = current(agent_dir)
        path = agent_dir / FILE
        if path.is_symlink() or not path.is_dir():  # a directory in its place is no focus, and not ours to remove
            path.unlink(missing_ok=True)
    return record


def turn_ended(agent_dir):
    """Count one turn end for a focus that lasts turns; the last one ends it. Returns the focus it ended, or None.

    Runs under the runtime lock with the status change that ended the turn, which
    has been saved already: failing here must never fail it.
    """
    try:
        if _read(agent_dir) is None:
            return None  # Never create a lock file in an agent directory that was removed.
        with lock(agent_dir / ".focus.lock", create_parent=False):
            record = current(agent_dir)
            turns = record.get("turns") if record else None
            if turns is not None:
                if turns <= 1:
                    (agent_dir / FILE).unlink(missing_ok=True)
                    return record
                write(agent_dir / FILE, {**record, "turns": turns - 1})
    except Exception:
        pass  # The focus stays on; unfocus still ends it.
    return None


def after_turn(agent_dir, record):
    """After a turn end ended `record`, outside the runtime lock: start the note's sender if the focus held
    messages. A separate process, because the status report that ended the turn may come from the
    agent's own harness integration, which must not wait on a message to itself. Never raises."""
    try:
        latest = last(agent_dir)
        if not latest or latest.get("id") != identity(record) or not latest.get("held"):
            return
        _spawn(agent_dir, latest["id"])
    except Exception:
        pass


def _spawn(agent_dir, focus_id):
    from .. import source_environment
    from ..runtime.agent_identity import AGENT_MARKERS
    # The note comes from mv2, not from the agent whose status report got here: no agent's marker or pane.
    environment = {key: value for key, value in os.environ.items()
                   if key not in (*AGENT_MARKERS, "TMUX", "TMUX_PANE")}
    subprocess.Popen([sys.executable, "-m", "multiverse.runtime.focus_note", str(agent_dir), focus_id],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, env=source_environment(environment))


def ends(record, own=False):
    """When the focus ends, as a person would say it: `until 14:20 (18 min left)`."""
    if record.get("until"):
        until = _time(record["until"])
        left = max(0, (until - datetime.now(timezone.utc)).total_seconds())
        local = until.astimezone()
        clock = local.strftime("%H:%M") if left < 12 * 3600 else local.strftime("%b %d %H:%M")
        return f"until {clock} ({remaining(left)} left)"
    if record.get("turns"):
        # An agent focusing itself is mid-turn: "your next turn" read as the current one.
        if own and record["turns"] >= 2:
            return "until the turn after this one ends"
        return f"until {'your' if own else 'its'} next turn ends"
    return "until unfocused"


def remaining(left):
    """`45 s`, `18 min` or `2 h 5 min`."""
    if left < 60:
        return f"{int(left)} s"
    minutes = int(-(-left // 60))
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h" + (f" {minutes % 60} min" if minutes % 60 else "")


def short(record):
    """A focus in a few characters for a table cell: `18m`, `2h05m`, `turn` or `on`."""
    if record.get("until"):
        left = max(0, (_time(record["until"]) - datetime.now(timezone.utc)).total_seconds())
        minutes = int(-(-left // 60))
        return f"{minutes}m" if minutes < 60 else f"{minutes // 60}h{minutes % 60:02d}m"
    return "turn" if record.get("turns") else "on"
