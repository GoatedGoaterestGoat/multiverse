"""The texts Claude writes for scheduled prompts and watches (`CronCreate`, `CronDelete`, `CronList`, `ScheduleWakeup`,
`Monitor`, `RemoteTrigger`), both ways.

Claude shows the model a clock time with no date or zone, and keeps the instant in `toolUseResult`. A record holds both:
`next_fire_at` in milliseconds when the row has it, and the time as it was shown.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import re

from ..... import normalized_transcript as nt
from ..context import Step, Task
from ..results import Native
from ..wording import Wording, first
from .schedule_table import WAKEUP, ScheduleTable

_DAY = 86_400_000


def clock(at):
    """An instant as `Jan 1 3:17am`, in local time, as Claude shows a job's next run. Claude rounds to the minute."""
    when = datetime.fromtimestamp((at + 30_000) // 60_000 * 60)
    return f'{when:%b} {when.day} {when.hour % 12 or 12}:{when:%M}{"am" if when.hour < 12 else "pm"}'


_DAYS = ('Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')


def human_schedule(cron):
    """A cron expression in Claude's words, where it has some, or as it is."""
    fields = cron.split()
    if len(fields) != 5:
        return cron
    minute, hour, *days = fields
    every = {name: int(match[1]) for name, text in (('minutes', minute), ('hours', hour))
             if (match := re.fullmatch(r'\*/(\d+)', text))}
    if fields[1:] == ['*'] * 4:
        if minute == '*':
            return 'Every minute'
        if 'minutes' in every and every['minutes'] <= 60:
            return 'Every minute' if every['minutes'] == 1 else f'Every {every["minutes"]} minutes'
    if not minute.isdigit():
        return cron
    if days == ['*'] * 3 and (hour == '*' or every.get('hours', 25) <= 24):
        hours = every.get('hours', 1)
        return ('Every hour' if hours == 1 else f'Every {hours} hours') + (f' at :{int(minute):02}' if int(minute) else '')
    if not hour.isdigit() or days[:2] != ['*', '*']:
        return cron
    at = f'{int(hour) % 12 or 12}:{int(minute):02} {"AM" if int(hour) % 24 < 12 else "PM"}'
    if days[2] == '*':
        return f'Every day at {at}'
    if days[2] == '1-5':
        return f'Weekdays at {at}'
    return f'Every {_DAYS[int(days[2]) % 7]} at {at}' if re.fullmatch(r'\d', days[2]) else cron


# --- CronCreate, CronDelete, CronList ---

_JOB = ('{id:word} ({schedule:line}).{?next_run} Next run: {next_run:line}.{/next_run} '
        '{?durable}Persisted to .claude/scheduled_tasks.json{/durable}'
        '{?session_only}Session-only (not written to disk, dies when Claude exits)'
        "{?no_disk}. This session can't save jobs to disk, because it {no_disk:line}{/no_disk}{/session_only}. ")
CREATED = {
    'one-shot': Wording('Scheduled one-shot task ' + _JOB + 'It will fire once then auto-delete.{?others}\n\n'
                        'Other session-only one-shot tasks that have yet to fire:\n{others}\nIf the new task or a newer '
                        'instruction makes one of these out of date, cancel it with CronDelete. Keep reminders that a '
                        'person asked for, and checks on other work.{/others}'),
    'recurring': Wording('Scheduled recurring job ' + _JOB + 'Auto-expires after {days:int} days. Use CronDelete to cancel '
                         'sooner.'),
}
CANCELLED = Wording('Cancelled job {id:word}.')
NOT_FOUND = Wording("<tool_use_error>No scheduled job with id '{id:line}'</tool_use_error>")
NO_JOBS = 'No scheduled jobs.'
_LISTED = Wording('{id:word} — {schedule:line} ({kind:word}){?session_only} [session-only]{/session_only}'
                  '{?next_run}, next run {next_run:line}{/next_run}: {prompt}')


@dataclass(frozen=True)
class Job:
    """One cron job: what `CronCreate` made, or one row of `CronList`."""
    schedule_id: str
    human_schedule: str
    recurring: bool
    next_run: str | None = None  # the next run as Claude showed it
    next_fire_at: int | None = None
    durable: bool = False  # whether it outlives the session
    expires_after_ms: int | None = None
    cron: str | None = None
    prompt: str | None = None  # Claude shows the list's first 80 characters of it
    no_disk: str | None = None  # why this session could not save the job
    others: str | None = None  # the other one-shot jobs still waiting, as the result lists them


@dataclass(frozen=True)
class JobList:
    jobs: tuple
    text: str | None = None  # the list as Claude wrote it, when its jobs can't be told apart line by line


@dataclass(frozen=True)
class Cancelled:
    """What cancelled a schedule: `CronDelete`, or `ScheduleWakeup` with `stop`."""
    outcome: str  # 'cancelled', 'none_pending', 'not_found'
    schedule_id: str | None = None
    cancelled_count: int | None = None
    edition: str | None = None


def parse_create(call_input, native):
    if native.is_error or native.text is None or (found := first(CREATED, native.text)) is None:
        return None
    kind, fields = found
    if fields['durable'] == fields['session_only']:
        return None
    known = native.structured if isinstance(native.structured, dict) else {}
    days = fields.get('days')
    return Job(fields['id'], fields['schedule'], kind == 'recurring', fields['next_run'], known.get('nextFireAt'),
               fields['durable'], days and days * _DAY, call_input.get('cron'), call_input.get('prompt'),
               fields['no_disk'], fields.get('others'))


def render_create(call_input, record):
    fields = {'id': record.schedule_id, 'schedule': record.human_schedule, 'next_run': _next_run(record),
              'durable': record.durable, 'session_only': not record.durable, 'no_disk': record.no_disk}
    structured = {'id': record.schedule_id, 'humanSchedule': record.human_schedule, 'recurring': record.recurring,
                  'durable': record.durable}
    if record.next_fire_at is not None:
        structured['nextFireAt'] = record.next_fire_at
    if record.recurring:
        expires = record.expires_after_ms or 30 * _DAY
        structured['maxAgeMs'] = expires
        return Native(CREATED['recurring'].render(**fields, days=expires // _DAY), structured=structured)
    return Native(CREATED['one-shot'].render(**fields, others=record.others), structured=structured)


def _next_run(job):
    return job.next_run or (None if job.next_fire_at is None else clock(job.next_fire_at))


def parse_delete(call_input, native):
    if native.text is None:
        return None
    if native.is_error:
        missing = NOT_FOUND.parse(native.text)
        return missing and Cancelled('not_found', missing['id'])
    done = CANCELLED.parse(native.text)
    return done and Cancelled('cancelled', done['id'])


def render_delete(call_input, record):
    if record.outcome == 'not_found':
        text = NOT_FOUND.render(id=record.schedule_id)
        return Native(text, True, f"Error: No scheduled job with id '{record.schedule_id}'")
    return Native(CANCELLED.render(id=record.schedule_id), structured={'id': record.schedule_id})


def parse_jobs(call_input, native):
    if native.is_error or native.text is None:
        return None
    known = native.structured if isinstance(native.structured, dict) else {}
    if native.text == NO_JOBS:
        return JobList(())
    details = {job.get('id'): job for job in known.get('jobs') or ()}
    jobs = []
    for line in native.text.split('\n'):
        if (shown := _LISTED.parse(line)) is None or shown['kind'] not in ('one-shot', 'recurring'):
            break
        more = details.get(shown['id'], {})
        jobs.append(Job(shown['id'], shown['schedule'], shown['kind'] == 'recurring', shown['next_run'],
                        more.get('nextFireAt'), not shown['session_only'], more.get('maxAgeMs'), more.get('cron'),
                        more.get('prompt', shown['prompt'])))
    else:
        record = JobList(tuple(jobs))
        return record if render_jobs(call_input, record).text == native.text else JobList(record.jobs, native.text)
    return None


def render_jobs(call_input, record):
    lines = [_LISTED.render(id=job.schedule_id, schedule=job.human_schedule, session_only=not job.durable,
                            kind='recurring' if job.recurring else 'one-shot', next_run=_next_run(job),
                            prompt=_shown(job.prompt or '')) for job in record.jobs]
    return Native(record.text or '\n'.join(lines) or NO_JOBS, structured={'jobs': [
        {'id': job.schedule_id, 'cron': job.cron, 'humanSchedule': job.human_schedule, 'prompt': job.prompt,
         'recurring': job.recurring, 'durable': job.durable, 'nextFireAt': job.next_fire_at} for job in record.jobs]})


def _shown(prompt):
    """A prompt as the list shows it: on one line, at most 80 characters."""
    line = re.sub(r'\s+', ' ', prompt).strip()
    return line if len(line) <= 80 else line[:79] + '…'


# --- ScheduleWakeup ---

_AFTER_STOP = ("If you armed a Monitor for this loop, TaskStop it now. Then write the loop's outcome for the user as ordinary "
               'visible response text — and end the turn.')
WOKEN = Wording(
    'Next wakeup scheduled for {at:word} (in {seconds:int}s){?clamped_to} (clamped to {clamped_to:int}s from your requested '
    'value){/clamped_to}. {?last_call}When this call is your only tool call, the turn ends when it returns — there is no '
    'post-arm slot for a status update, so write the per-tick update as ordinary response text immediately BEFORE calling '
    'ScheduleWakeup. If you are reading this mid-turn, end the turn now — the harness re-invokes you when the wakeup fires or '
    'a task-notification arrives.{/last_call}{?then_end}If you owe the user a status update this tick, write it now as '
    'ordinary response text; then end the turn — the harness re-invokes you when the wakeup fires or a task-notification '
    'arrives.{/then_end}')
STOPPED = {
    'cancelled': Wording('Loop stopped — cancelled {count:int} pending wakeup(s); no further dynamic-loop wakeups scheduled. '
                         + _AFTER_STOP),
    'none_pending': Wording(
        'Loop stopped — any dynamic loop in this session is ended; there was no pending wakeup to cancel. If you are running '
        'a fixed-interval /loop (a recurring cron), it is NOT stopped by this call — cancel it with CronDelete. '
        + _AFTER_STOP),
    'uncounted': Wording('Loop stopped — no further wakeups scheduled. ' + _AFTER_STOP),
}


@dataclass(frozen=True)
class Wakeup:
    """A wake-up that `ScheduleWakeup` set."""
    at: str  # the time of day, as Claude showed it
    seconds: int  # from the call to the wake-up, which Claude puts off a little
    next_fire_at: int | None = None
    clamped_delay_seconds: int | None = None  # the delay Claude used in place of the one asked for
    last_call: bool = False  # whether the notice is the one for a call that ends its turn


def parse_wakeup(call_input, native):
    if native.is_error or native.text is None:
        return None
    if (found := first(STOPPED, native.text)) is not None:
        outcome, fields = found
        return Cancelled('cancelled' if outcome == 'uncounted' else outcome,
                         cancelled_count=fields.get('count', 0 if outcome == 'none_pending' else None))
    if (fields := WOKEN.parse(native.text)) is None or fields['last_call'] == fields['then_end']:
        return None
    known = native.structured if isinstance(native.structured, dict) else {}
    return Wakeup(fields['at'], fields['seconds'], known.get('scheduledFor'), fields['clamped_to'], fields['last_call'])


def render_wakeup(call_input, record):
    if isinstance(record, Cancelled):
        count = record.cancelled_count
        form = 'uncounted' if count is None else 'cancelled' if count else 'none_pending'
        structured = {'scheduledFor': 0, 'clampedDelaySeconds': 0, 'wasClamped': False, 'stopped': True}
        if count is not None:
            structured['cancelledWakeups'] = count
        return Native(STOPPED[form].render(**({'count': count} if count else {})), structured=structured)
    delay = record.clamped_delay_seconds or call_input.get('delaySeconds')
    return Native(WOKEN.render(at=record.at, seconds=record.seconds, clamped_to=record.clamped_delay_seconds,
                               last_call=record.last_call, then_end=not record.last_call),
                  structured={'scheduledFor': record.next_fire_at, 'clampedDelaySeconds': delay,
                              'wasClamped': record.clamped_delay_seconds is not None})


# --- Monitor ---

MONITOR = Wording(
    'Monitor started (task {task_id:word}, {?expires}expires in {expires:line} unless the source ends first; you get one notice '
    'at expiry — re-arm if you still need the watch{/expires}{?persistent}persistent — runs until TaskStop or session end'
    '{/persistent}{?timeout_ms}timeout {timeout_ms:int}ms{/timeout_ms}{?ends_early}; in this session it is also likely stopped '
    'a few minutes after your reply{/ends_early}). You will be notified on each event. Keep working — do not poll or sleep. '
    'Events may arrive while you are waiting for the user — an event is not their reply.{?sandboxed} This command started in '
    "the sandbox because its permission check relied on the sandbox, although the settings or this call's input exempt it. "
    'Sandbox limits may explain a failure here. Running it again repeats the permission check, which may keep it in the '
    'sandbox again.{/sandboxed}')
_UNITS = {'h': 3_600_000, 'm': 60_000, 's': 1000}


@dataclass(frozen=True)
class Monitoring:
    task_id: str
    timeout_ms: int | None = None  # None for a watch with no limit
    form: str = 'expires'  # how the notice words the limit: 'expires', 'persistent', 'timeout_ms'
    ends_early: bool = False
    sandboxed: bool = False


def duration(ms):
    """Milliseconds as Claude writes them: `20s`, `5m`, `1h 30m`."""
    left, parts = (ms if ms < 60_000 else ms + 500) // 1000 * 1000, []
    for unit, size in _UNITS.items():
        count, left = divmod(left, size)
        if parts or count:
            parts.append(f'{count}{unit}')
    while parts and parts[-1].startswith('0'):
        parts.pop()
    return ' '.join(parts) or '0s'


def milliseconds(text):
    return sum(int(part[:-1]) * _UNITS[part[-1]] for part in text.split(' ')) if re.fullmatch(
        r'\d{1,9}[hms](?: \d{1,9}[hms])*', text) else None


def parse_monitor(call_input, native):
    if native.is_error or native.text is None or (fields := MONITOR.parse(native.text)) is None:
        return None
    forms = [form for form in ('expires', 'persistent', 'timeout_ms') if fields[form] not in (None, False)]
    if len(forms) != 1:
        return None
    known = native.structured if isinstance(native.structured, dict) else {}
    timeout = known.get('timeoutMs', fields['timeout_ms'])
    if forms == ['expires'] and (timeout is None or duration(timeout) != fields['expires']):
        timeout = milliseconds(fields['expires'])
        if timeout is None or duration(timeout) != fields['expires']:
            return None
    return Monitoring(fields['task_id'], timeout, forms[0], fields['ends_early'], fields['sandboxed'])


def render_monitor(call_input, record):
    value = {'expires': lambda: duration(record.timeout_ms), 'persistent': lambda: True,
             'timeout_ms': lambda: record.timeout_ms}[record.form]()
    return Native(MONITOR.render(task_id=record.task_id, ends_early=record.ends_early, sandboxed=record.sandboxed,
                                 **{record.form: value}),
                  structured={'taskId': record.task_id, 'timeoutMs': record.timeout_ms,
                              'persistent': record.form == 'persistent'})


# --- RemoteTrigger ---

REMOTE = Wording('HTTP {status:int}\n{json:line}{?summary}\n{summary}{/summary}')


@dataclass(frozen=True)
class Answer:
    """What claude.ai answered a `RemoteTrigger` call: its JSON, and a line of Claude Code's about it."""
    status: int
    json: str
    summary: str | None = None


def parse_remote(call_input, native):
    if native.is_error or native.text is None or (fields := REMOTE.parse(native.text)) is None:
        return None
    return Answer(**fields)


def render_remote(call_input, record):
    structured = {'status': record.status, 'json': record.json}
    if record.summary is not None:
        structured['summary'] = record.summary
    return Native(REMOTE.render(status=record.status, json=record.json, summary=record.summary), structured=structured)


RESULTS = {'CronCreate': (parse_create, render_create), 'CronDelete': (parse_delete, render_delete),
           'CronList': (parse_jobs, render_jobs), 'ScheduleWakeup': (parse_wakeup, render_wakeup),
           'Monitor': (parse_monitor, render_monitor), 'RemoteTrigger': (parse_remote, render_remote)}


# --- The same as normalized calls and results ---

def instant(at):
    """Milliseconds as the normalized form writes a time."""
    return None if at is None else datetime.fromtimestamp(at / 1000, timezone.utc).isoformat(timespec='milliseconds').replace(
        '+00:00', 'Z')


def millis(text):
    return None if text is None else round(datetime.fromisoformat(text).timestamp() * 1000)


def _wakeup_args(given, ctx):
    """A wake-up takes the place of the one that is pending, which Claude doesn't say."""
    if given.get('stop'):
        return nt.CancelScheduleArgs(all_pending=True)
    return nt.SchedulePromptArgs(prompt=given['prompt'], delay_seconds=round(given['delaySeconds']), reason=given.get('reason'),
                                 quiet=given.get('noop'), replaces=ctx.schedules.held(ctx.at or 0))


def _schedule_call(args, ctx):
    if args.cron is not None:
        given = {'cron': args.cron, 'prompt': args.prompt, 'recurring': args.recurring}
        return 'CronCreate', {key: value for key, value in given.items() if value is not None}
    given = {'delaySeconds': args.delay_seconds, 'reason': args.reason, 'prompt': args.prompt, 'noop': args.quiet}
    return 'ScheduleWakeup', {key: value for key, value in given.items() if value is not None}


def _schedule_out(args, record, ctx):
    if isinstance(record, Job):
        return nt.SchedulePromptDetail(
            outcome='scheduled', schedule_id=record.schedule_id, next_fire_at=instant(record.next_fire_at),
            human_schedule=record.human_schedule, expires_after_ms=record.expires_after_ms), ()
    return nt.SchedulePromptDetail(outcome='scheduled', schedule_id=ctx.call_id, next_fire_at=instant(record.next_fire_at),
                                   clamped_delay_seconds=record.clamped_delay_seconds), ()


def _schedule_back(args, detail, parts, ctx):
    at = millis(detail.next_fire_at)
    if args.cron is not None:
        return Job(detail.schedule_id or ctx.call_id, detail.human_schedule or human_schedule(args.cron),
                   args.recurring is not False, at and clock(at), at, expires_after_ms=detail.expires_after_ms, cron=args.cron,
                   prompt=args.prompt)
    return _wakeup(at, detail.clamped_delay_seconds or args.delay_seconds, detail.clamped_delay_seconds, ctx)


def _wakeup(at, delay, clamped, ctx):
    """A wake-up at an instant, or after a delay where only that is known."""
    if at is None and ctx.at is not None:
        at = ctx.at + delay * 1000
    shown = '00:00:00' if at is None else f'{datetime.fromtimestamp(at // 1000):%H:%M:%S}'
    return Wakeup(shown, delay if None in (at, ctx.at) else round((at - ctx.at) / 1000), at, clamped)


def _cancel_call(args, ctx):
    if args.schedule_id is None:
        return 'ScheduleWakeup', {'stop': True}
    return 'CronDelete', {'id': args.schedule_id}


def _cancel_out(args, record, ctx):
    return nt.CancelScheduleDetail(outcome=record.outcome, cancelled_count=record.cancelled_count), ()


def _cancel_back(args, detail, parts, ctx):
    if args.schedule_id is None:
        return Cancelled(detail.outcome, cancelled_count=detail.cancelled_count)
    return Cancelled('cancelled' if detail.outcome == 'cancelled' else 'not_found', args.schedule_id)


def _list_out(args, record, ctx):
    return nt.ListSchedulesDetail(outcome='ok', schedules=tuple(nt.ScheduleInfo(
        schedule_id=job.schedule_id, cron=job.cron, human_schedule=job.human_schedule, prompt=job.prompt, recurring=job.recurring,
        next_fire_at=instant(job.next_fire_at)) for job in record.jobs)), ()


def _list_back(args, detail, parts, ctx):
    jobs = []
    for each in detail.schedules:
        at, known = millis(each.next_fire_at), ctx.schedules.get(each.schedule_id)
        jobs.append(Job(known.job_id if known is not None and known.job_id else each.schedule_id or '',
                        each.human_schedule or human_schedule(each.cron or ''), each.recurring is not False, at and clock(at), at,
                        cron=each.cron, prompt=each.prompt))
    return JobList(tuple(jobs))


_WATCH = {'description': 'description', 'timeout_ms': 'timeout_ms', 'command': 'command'}


def _monitor_args(given, ctx):
    socket, timeout = given.get('ws') or {}, given.get('timeout_ms')
    return nt.MonitorArgs(
        description=given.get('description'), timeout_ms=None if timeout is None else round(timeout), command=given.get('command'),
        websocket_url=socket.get('url'), websocket_protocols=None if socket.get('protocols') is None else tuple(socket['protocols']))


def _monitor_call(args, ctx):
    given = {'description': args.description, 'timeout_ms': args.timeout_ms, 'command': args.command}
    if args.websocket_url is not None:
        given['ws'] = {'url': args.websocket_url, **(
            {} if args.websocket_protocols is None else {'protocols': list(args.websocket_protocols)})}
    return 'Monitor', {key: value for key, value in given.items() if value is not None}


def _monitor_back(args, detail, parts, ctx):
    timeout = args.timeout_ms if detail.timeout_ms is None else detail.timeout_ms
    return Monitoring(detail.task_id, timeout, 'persistent' if timeout is None else 'expires')


_TRIGGER = {'action': 'action', 'trigger_id': 'trigger_id', 'session_id': 'session_id', 'cursor': 'cursor', 'body': 'body'}


def _remote_out(args, record, ctx):
    return nt.CloudScheduleDetail(outcome='ok', status=record.status), tuple(
        nt.TextPart(text=text) for text in (record.json, record.summary) if text is not None)


def _remote_back(args, detail, parts, ctx):
    return Answer(detail.status, parts[0].text if parts else '', parts[1].text if len(parts) > 1 else None)


ARGS = {
    'ScheduleWakeup': _wakeup_args,
    'CronCreate': lambda given, ctx: nt.SchedulePromptArgs(prompt=given['prompt'], cron=given['cron'], recurring=given.get('recurring')),
    'CronDelete': lambda given, ctx: nt.CancelScheduleArgs(schedule_id=given['id']),
    'CronList': lambda given, ctx: nt.ListSchedulesArgs(), 'Monitor': _monitor_args,
    'RemoteTrigger': lambda given, ctx: nt.CloudScheduleArgs(**{name: given.get(name) for name in _TRIGGER}),
}
CALLS = {
    'schedule_prompt': _schedule_call, 'cancel_schedule': _cancel_call, 'list_schedules': lambda args, ctx: ('CronList', {}),
    'monitor': _monitor_call,
    'cloud_schedule': lambda args, ctx: ('RemoteTrigger', {name: getattr(args, name) for name in _TRIGGER
                                                           if getattr(args, name) is not None}),
}
DETAILS = {
    'schedule_prompt': (_schedule_out, _schedule_back), 'cancel_schedule': (_cancel_out, _cancel_back),
    'list_schedules': (_list_out, _list_back), 'cloud_schedule': (_remote_out, _remote_back),
    'monitor': (lambda args, record, ctx: (nt.MonitorDetail(outcome='started', task_id=record.task_id,
                                                            timeout_ms=record.timeout_ms), ()), _monitor_back),
}


# --- What a call changes, and calls of another harness ---

def _track_schedule(call, result, ctx):
    """Claude's own schedules. Those of another harness are entered where they are written, which decides their form."""
    args, detail = call.arguments, result and result.detail
    if ctx.harness != 'claude' or detail is None or detail.outcome != 'scheduled' or ctx.schedules.get(detail.schedule_id):
        return
    ctx.schedules.add(detail.schedule_id, harness='claude', at=ctx.at or 0, prompt=args.prompt, delay=args.delay_seconds,
                      cron=args.cron, recurring=args.recurring, job_id=detail.schedule_id)


def _track_cancel(call, result, ctx):
    if ctx.harness == 'claude' and result is not None and result.detail is not None and result.detail.outcome == 'cancelled':
        ctx.schedules.cancel(call.arguments.schedule_id)


def _track_monitor(call, result, ctx):
    if result is not None and result.detail is not None and result.detail.task_id:
        args = call.arguments
        ctx.tasks[result.detail.task_id] = Task(call.call_id, 'monitor', args.command or args.websocket_url, ctx.at)


_OVER = ('fired', 'completed', 'cancelled', 'cancelled_early')


def _write_schedule(call, result, native, ctx):
    """A timer or a cron job of Antigravity, which stores how it ended in the result of the call that made it."""
    args, detail = call.arguments, result and result.detail
    for name in ('log_path', 'iterations', 'cancelled_by'):
        if getattr(detail, name, None) is not None:
            ctx.lost('schedule_prompt', name)
    for name, idle in (('end_early_on', 'never'), ('outlive_task', False), ('exact_timing', False)):
        if getattr(args, name) not in (None, idle):
            ctx.lost('schedule_prompt', name)
    if args.max_iterations is not None and (args.cron is None or args.max_iterations > 1):
        ctx.lost('schedule_prompt', 'max_iterations')
    at, name = ctx.at or 0, (detail and detail.schedule_id) or call.call_id
    table = ScheduleTable() if native is not None or detail is None else ctx.schedules  # one that failed was never pending
    made = table.add(name, harness=ctx.harness, at=at, prompt=args.prompt, delay=args.delay_seconds, cron=args.cron,
                     recurring=args.recurring, firings=args.max_iterations)
    if made.form == WAKEUP:
        _, given = _schedule_call(args, ctx)
        record, render = _wakeup(None, args.delay_seconds, None, ctx), render_wakeup
    else:
        given = {'cron': made.cron, 'prompt': args.prompt, 'recurring': made.recurring}
        fires = made.due or millis(detail and detail.next_fire_at)
        record = Job(made.job_id, human_schedule(made.cron), made.recurring, fires and clock(fires), fires, cron=made.cron,
                     prompt=args.prompt)
        render = render_create
    if native is None and detail is not None:
        native = render(given, record)
        if detail.outcome in _OVER:
            ctx.lost('schedule_prompt', 'outcome')
            table.end(name)
    return [Step(made.form, given, native)]


def _write_cancel(call, result, native, ctx):
    tool, given = ctx.schedules.cancel(call.arguments.schedule_id)
    if native is None and result is not None:
        done = result.detail.outcome == 'cancelled'
        if tool == WAKEUP:
            native = render_wakeup(given, Cancelled('cancelled' if done else 'none_pending', cancelled_count=int(done)))
        else:
            native = render_delete(given, Cancelled('cancelled' if done else 'not_found', given['id']))
    return [Step(tool, given, native)]


TRACK = {'schedule_prompt': _track_schedule, 'cancel_schedule': _track_cancel, 'monitor': _track_monitor}
WRITE = {'schedule_prompt': _write_schedule, 'cancel_schedule': _write_cancel}
