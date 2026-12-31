"""Which schedules of a conversation are pending as it goes on, and how each is written into Claude.

Claude has two kinds. `ScheduleWakeup` holds one wake-up, with no ID: a second call replaces the first. `CronCreate` makes
jobs with IDs, and Claude Code arms them again when it resumes the session:

- every job whose call and result come after the last compaction, and every one in `tasks` of the last `session_cron_carry`
  row after it;
- except a job that a `CronDelete` or the row's `ended` names, a recurring one older than its limit, and a one-time one whose
  time has passed.

So a table is kept while walking the conversation. It decides the form of a schedule and of its cancel, reads Claude's own
rows, and makes the row a written session needs. A schedule that is still pending at the end is left to carry on in the new
session, as its history says it does (the user, 2026-12-12). Times are in milliseconds.
"""
from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib

LIFE = 30 * 86_400_000  # how long Claude keeps a recurring job
SHORTEST, LONGEST = 60, 3600  # the delays a wake-up can have, in seconds
WAKEUP, CRON = 'ScheduleWakeup', 'CronCreate'
_TASK = (('id', str), ('cron', str), ('prompt', str), ('createdAt', int))  # what a task of a row must have


def _items(value):
    return value if isinstance(value, list) else ()


def cron_at(at):
    """The cron expression for one firing at the instant `at`, or at the start of the next minute, in local time."""
    when = datetime.fromtimestamp(-(-at // 60_000) * 60)
    return f'{when.minute} {when.hour} {when.day} {when.month} *'


@dataclass
class Schedule:
    """One schedule: `schedule_id` is the conversation's own name for it, `job_id` the ID of Claude's job. The incremental reader
    keeps these fields on disk (`ScheduleTable.saved`), so a renamed or dropped one has to be read under its old name too."""
    schedule_id: str
    harness: str
    form: str  # WAKEUP or CRON
    recurring: bool
    made_at: int
    due: int | None = None  # when it fires, for one that fires once
    cron: str | None = None
    prompt: str = ''
    job_id: str | None = None
    life: int = LIFE
    firings_left: int | None = None
    replaces: str | None = None  # the wake-up this one took the place of
    ended: bool = False
    deleted: bool = False  # a `CronDelete` in the conversation ends it
    in_sight: bool = True  # whether Claude finds its call on resume, or only a row can name it


class ScheduleTable:
    def __init__(self):
        self._all = {}
        self._carried = set()  # the jobs that the last row since the compaction carries
        self._stopped = set()  # the jobs a row of Claude's says ended, as when the person stopped them at exit

    def add(self, schedule_id, *, harness, at, prompt, delay=None, cron=None, recurring=None, firings=None, job_id=None):
        """A schedule made at `at`: after `delay` seconds, or by a `cron` expression, at most `firings` times.

        Claude's own keeps its form. Another harness can hold several timers, so its timer is a wake-up only while no
        other one-time schedule is pending and its delay is one a wake-up can have. Otherwise it is a one-time job."""
        if (delay is None) == (cron is None):
            raise ValueError('a schedule has a delay or a cron expression')
        pending = self.pending(at)
        due = None if delay is None else at + round(delay * 1000)
        if delay is None:
            form, recurring = CRON, (recurring is not False) and firings != 1
        else:
            alone = not any(not each.recurring for each in pending)
            form = WAKEUP if harness == 'claude' or (alone and SHORTEST <= delay <= LONGEST) else CRON
            recurring, cron = False, None if form == WAKEUP else cron_at(due)
        made = Schedule(schedule_id, harness, form, recurring, at, due, cron, prompt, firings_left=firings)
        if form == CRON:
            made.job_id = job_id if harness == 'claude' and job_id else hashlib.sha256(schedule_id.encode()).hexdigest()[:8]
        elif (held := next((each for each in pending if each.form == WAKEUP), None)) is not None:
            made.replaces, held.ended = held.schedule_id, True
        self._all[schedule_id] = made
        return made

    def get(self, schedule_id):
        """The schedule of this name, ended or not, or None."""
        return self._all.get(schedule_id)

    def held(self, at):
        """The name of the wake-up that is pending, or None."""
        return next((each.schedule_id for each in self.pending(at) if each.form == WAKEUP), None)

    def pending(self, at):
        """The schedules that can still fire, oldest first."""
        return [each for each in self._all.values()
                if not each.ended and not (each.recurring and at - each.made_at >= each.life)]

    def saved(self):
        """The schedules that haven't ended, as plain data for `take_up`."""
        return [asdict(each) for each in self._all.values() if not each.ended]

    def take_up(self, schedules):
        """Know the schedules that `saved` gave, whose calls won't be read."""
        self._all.update((each['schedule_id'], Schedule(**each)) for each in schedules)

    def fired(self, schedule_id, at, wakeup=False):
        """A schedule fired. Claude doesn't say which wake-up a firing came from, so with `wakeup` None is the one that is pending.
        A job that isn't named is not known."""
        each = self._all.get(self.held(at) if wakeup and schedule_id is None else schedule_id)
        if each is None:
            return None
        if each.firings_left is not None:
            each.firings_left -= 1
        each.ended = each.ended or not each.recurring or each.firings_left == 0
        return each

    def end(self, schedule_id):
        """A record of the conversation says the schedule ended."""
        if (each := self._all.get(schedule_id)) is not None:
            each.ended = True
        return each

    def restart(self, harness, at=None):
        """The session was restarted, at `at` where that is known. Of what it had before, only Claude's jobs live through that."""
        for each in self._all.values():
            if each.harness == harness and not (harness == 'claude' and each.form == CRON) and (at is None or each.made_at <= at):
                each.ended = True

    def cancel(self, schedule_id=None):
        """`(tool, input)` of the Claude call that cancels a schedule, or with no ID the pending wake-up. One the table doesn't
        know, as in a part of a conversation, is taken for a job."""
        each = self._all.get(schedule_id)
        if schedule_id is None or (each is not None and each.form == WAKEUP):
            for held in self._all.values():
                held.ended = held.ended or held.form == WAKEUP
            return WAKEUP, {'stop': True}
        if each is not None:
            each.ended = each.deleted = True
        return 'CronDelete', {'id': schedule_id if each is None else each.job_id}

    def compacted(self):
        """The conversation was compacted here. Claude no longer finds the calls before this point, nor the rows."""
        self._carried = set()
        for each in self._all.values():
            each.in_sight = False

    def read_row(self, row):
        """Take in a `session_cron_carry` attachment of Claude's. It can end a job, and it can name one whose call is missing,
        as in a part of a conversation. An `ended` ID that no job has is a wake-up's own, which nothing else names. A task or an
        ID of another shape is passed over: no row may stop a conversion."""
        jobs = {each.job_id: each for each in self._all.values() if each.form == CRON}
        for task in _items(row.get('tasks')):
            if isinstance(task, dict) and all(isinstance(task.get(field), kind) for field, kind in _TASK) and task['id'] not in jobs:
                life = task.get('maxAgeMs')
                made = Schedule(task['id'], 'claude', CRON, task.get('recurring') is True, task['createdAt'], None, task['cron'],
                                task['prompt'], task['id'], life if life and isinstance(life, int) else LIFE, in_sight=False)
                self._all[made.schedule_id] = jobs[made.job_id] = made
        for job_id in _items(row.get('ended')):
            if isinstance(job_id, str) and job_id in jobs:
                jobs[job_id].ended = True
                self._stopped.add(job_id)

    def row(self, at):
        """The `session_cron_carry` attachment that a written session needs at this point, or None. It is needed after each
        compaction and at the end: it carries the pending jobs Claude would not find, and names the ended ones it would start.
        Only the last row's `tasks` count, so one that no longer carries a job is needed as well."""
        tasks = [{'id': each.job_id, 'cron': each.cron, 'prompt': each.prompt, 'createdAt': each.made_at,
                  'recurring': each.recurring, **({'maxAgeMs': each.life} if each.recurring else {})}
                 for each in self.pending(at) if each.form == CRON and not each.in_sight]
        ended = [each.job_id for each in self._all.values()
                 if each.form == CRON and each.in_sight and each.ended and not each.deleted
                 and (at - each.made_at < each.life if each.recurring else each.due is None or each.due + 60_000 > at)]
        # One an earlier row carried that a row of Claude's says has ended since is named too, as Claude names one it got back
        # from a row. Nothing says Claude names one whose own deletion or firing is in sight, so those stay as they were.
        ended += [job for job in sorted(self._carried & self._stopped) if job not in ended]
        if not tasks and not ended and not self._carried:
            return None
        self._carried = {task['id'] for task in tasks}
        return {'type': 'session_cron_carry', 'tasks': tasks, **({'ended': ended} if ended else {})}
