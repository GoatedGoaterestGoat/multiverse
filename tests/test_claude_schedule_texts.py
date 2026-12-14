"""Claude's results for scheduled prompts and watches must read into their parts and build back unchanged."""
import unittest

from claude_texts import check
from multiverse.harnesses.claude.normalize.results import Native
from multiverse.harnesses.claude.normalize.tools import schedule
from multiverse.harnesses.claude.normalize.tools.schedule import Answer, Cancelled, Job, JobList, Monitoring, Wakeup

MINUTE = 60_000


class ScheduleTextTest(unittest.TestCase):
    def test_every_result_goes_both_ways(self):
        """A schedule's ID and kind are what a later cancel is matched by, so a lost one leaves a job that nothing ends."""
        cron = {'cron': '17 3 1 1 *', 'prompt': 'Check the build.'}
        once = Job('ba7d', '17 3 1 1 *', False, 'Jan 1 3:17am', 1798773420000, cron='17 3 1 1 *', prompt='Check the build.')
        for name, call_input, record in (
            ('CronCreate', cron, once),
            ('CronCreate', cron, Job('6ac5', 'Every 5 minutes', True, expires_after_ms=30 * 24 * 60 * MINUTE, durable=True,
                                     cron='17 3 1 1 *', prompt='Check the build.')),
            ('CronCreate', cron, Job('ba7d', '17 3 1 1 *', False, cron='17 3 1 1 *', prompt='Check the build.',
                                     no_disk='is a test', others='c1 — Every hour: One.\nc2 — Every day: Two.')),
            ('CronDelete', {'id': 'ba7d'}, Cancelled('cancelled', 'ba7d')),
            ('CronDelete', {'id': 'none'}, Cancelled('not_found', 'none')),
            ('CronList', {}, JobList(())),
            ('CronList', {}, JobList((once, Job('6ac5', 'Every hour', True, cron='0 * * * *', prompt='x' * 200,
                                                durable=True)))),
            ('ScheduleWakeup', {}, Wakeup('15:20:00', 103, 1798773420000, 60)),
            ('ScheduleWakeup', {}, Wakeup('15:20:00', 103, 1798773420000, last_call=True)),
            ('ScheduleWakeup', {'stop': True}, Cancelled('cancelled', cancelled_count=1)),
            ('ScheduleWakeup', {'stop': True}, Cancelled('none_pending', cancelled_count=0)),
            ('Monitor', {}, Monitoring('b1', 90 * 1000)),
            ('Monitor', {}, Monitoring('b1', form='persistent', ends_early=True, sandboxed=True)),
            ('Monitor', {}, Monitoring('b1', 2500, 'timeout_ms')),
            ('RemoteTrigger', {}, Answer(200, '{"a":1}', 'One task.')),
        ):
            parse, render = schedule.RESULTS[name]
            with self.subTest(name, record=record):
                check(self, parse, render, call_input, record)

    def test_a_result_copied_without_its_record_still_reads(self):
        """A compaction stores results again without `toolUseResult`. What the text says must be enough."""
        native = schedule.render_monitor({}, Monitoring('b1', 30 * MINUTE))
        self.assertEqual(schedule.parse_monitor({}, Native(native.content)), Monitoring('b1', 30 * MINUTE))
        jobs = schedule.render_jobs({}, JobList((Job('a1', 'Every hour', True, prompt='a\n  b'),)))
        self.assertEqual(schedule.parse_jobs({}, Native(jobs.content)).jobs[0].prompt, 'a b')

    def test_durations_are_written_as_claude_writes_them(self):
        """Claude rounds to the second and leaves out a trailing zero but not one in the middle."""
        for ms, text in ((999, '0s'), (59_999, '59s'), (MINUTE, '1m'), (90_000, '1m 30s'), (119_700, '2m'),
                         (60 * MINUTE, '1h'), (60 * MINUTE + 5000, '1h 0m 5s')):
            self.assertEqual(schedule.duration(ms), text)


if __name__ == '__main__':
    unittest.main()
