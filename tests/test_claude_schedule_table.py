"""Which schedules are pending decides how a timer and its cancel are written, and what Claude starts on resume."""
from datetime import datetime
import unittest

from multiverse.harnesses.claude.normalize.tools import schedule
from multiverse.harnesses.claude.normalize.tools.schedule_table import CRON, LIFE, WAKEUP, ScheduleTable, cron_at

NOW = int(datetime(2026, 3, 4, 10, 20, 30).timestamp() * 1000)
MINUTE = 60_000


class ScheduleTableTest(unittest.TestCase):
    def setUp(self):
        self.table = ScheduleTable()

    def add(self, name, at=NOW, harness='agy', **how):
        return self.table.add(name, harness=harness, at=at, prompt=f'Do {name}.', **how)

    def ended(self, at=NOW):
        return (self.table.row(at) or {}).get('ended', [])

    def test_a_timer_is_a_wakeup_only_when_claude_could_hold_it(self):
        """Claude has one wake-up and a second call replaces it, so two timers written as wake-ups would lose the first."""
        self.assertEqual(self.add('a', delay=300).form, WAKEUP)
        second = self.add('b', delay=300)
        self.assertEqual((second.form, second.cron, second.recurring), (CRON, '26 10 4 3 *', False))
        self.assertIsNone(second.replaces)
        for name in 'ab':
            self.table.fired(name, NOW)
        self.add('every', cron='* * * * *')  # a repeated job is no timer
        for delay, form in ((59, CRON), (60, WAKEUP), (3600, WAKEUP), (3601, CRON)):
            self.assertEqual(self.add('c', delay=delay).form, form, delay)
            self.table.end('c')

    def test_claudes_own_wakeup_replaces_the_pending_one(self):
        """Claude's result doesn't say so, and another harness would keep both timers running."""
        self.add('w1', harness='claude', delay=60)
        self.assertEqual(self.add('w2', harness='claude', delay=60, at=NOW + 5 * MINUTE).replaces, 'w1')
        self.assertIsNone(self.table.fired(None, NOW))  # a job that isn't named
        self.assertEqual(self.table.fired(None, NOW, wakeup=True).schedule_id, 'w2')
        self.assertIsNone(self.add('w3', harness='claude', delay=60).replaces)

    def test_a_cancel_takes_the_form_of_its_schedule(self):
        """A cancel in the wrong form, or with another harness's ID, ends nothing, and Claude arms the job again."""
        self.add('timer', delay=300)
        job = self.add('job', cron='0 * * * *')
        self.add('own', harness='claude', cron='0 * * * *', job_id='ba7d0ab7')
        self.assertEqual(self.table.cancel('timer'), (WAKEUP, {'stop': True}))
        self.assertEqual(self.table.cancel('job'), ('CronDelete', {'id': job.job_id}))
        self.assertEqual(self.table.cancel('own'), ('CronDelete', {'id': 'ba7d0ab7'}))
        self.assertEqual(self.table.cancel('unseen'), ('CronDelete', {'id': 'unseen'}))
        self.assertEqual(self.table.cancel(), (WAKEUP, {'stop': True}))
        self.assertEqual((self.table.pending(NOW), self.table.row(NOW)), ([], None))

    def test_a_restart_ends_what_the_harness_kept_in_its_process(self):
        """Claude's cron jobs come back with the session. Its wake-ups and everything of Antigravity's do not."""
        for harness in ('claude', 'agy'):
            self.add(f'{harness} timer', harness=harness, delay=300 if harness == 'claude' else 4000)
            self.add(f'{harness} job', harness=harness, cron='0 * * * *')
        self.table.restart('claude', NOW)
        self.assertEqual([each.schedule_id for each in self.table.pending(NOW)], ['claude job', 'agy timer', 'agy job'])
        self.table.restart('agy')
        self.assertEqual([each.schedule_id for each in self.table.pending(NOW)], ['claude job'])
        self.add('later', harness='claude', delay=300)
        self.table.restart('claude', NOW - 1000)  # a start that is read of only now, from before this one was made
        self.assertEqual([each.schedule_id for each in self.table.pending(NOW)], ['claude job', 'later'])

    def test_a_job_that_ended_is_named_so_that_claude_does_not_start_it_again(self):
        """On resume Claude arms every job it finds in the transcript. One that ended elsewhere would prompt the new session
        every hour, with nobody having asked for it."""
        ended = self.add('ended', cron='0 * * * *')
        twice = self.add('twice', cron='0 * * * *', firings=2)
        early = self.add('early', delay=7200)
        self.add('pending', cron='0 * * * *')
        self.add('deleted', cron='0 * * * *')
        self.table.end('ended')
        self.table.end('early')
        self.table.cancel('deleted')
        self.table.fired('twice', NOW)
        self.assertEqual(self.ended(), [ended.job_id, early.job_id])
        self.table.fired('twice', NOW)
        self.assertEqual(self.ended(), [ended.job_id, twice.job_id, early.job_id])
        self.assertEqual(self.ended(NOW + LIFE), [])  # Claude counts the 30 days itself
        self.assertEqual(self.table.pending(NOW + LIFE), [])

    def test_a_job_made_before_a_compaction_is_carried_past_it(self):
        """Claude looks for jobs only after the last compaction, and only the last row counts. A job left out of it stops for
        good, and nothing says so."""
        kept = self.add('kept', cron='0 * * * *')
        once = self.add('once', delay=7200)
        self.add('gone', cron='0 * * * *')
        self.table.end('gone')
        self.table.compacted()
        self.add('later', cron='0 * * * *')
        task = {'id': kept.job_id, 'cron': '0 * * * *', 'prompt': 'Do kept.', 'createdAt': NOW, 'recurring': True,
                'maxAgeMs': LIFE}
        row = self.table.row(NOW)
        self.assertEqual((row['tasks'][0], [each['id'] for each in row['tasks']], 'ended' in row),
                         (task, [kept.job_id, once.job_id], False))
        self.table.end('kept')
        self.table.fired('once', NOW)
        self.assertEqual(self.table.row(NOW), {'type': 'session_cron_carry', 'tasks': []})  # takes back the row before
        self.assertIsNone(self.table.row(NOW))

    def test_claudes_own_row_ends_and_adds_jobs(self):
        """In a part of a conversation the row can be the only sign of a job. Its other IDs are a wake-up's, which no call
        names."""
        self.add('ba7d0ab7', harness='claude', cron='0 * * * *', job_id='ba7d0ab7')
        task = {'id': '6ac540d9', 'cron': '*/5 * * * *', 'prompt': 'Look.', 'createdAt': NOW - LIFE // 2, 'recurring': True,
                'maxAgeMs': LIFE}
        self.table.read_row({'type': 'session_cron_carry', 'tasks': [task, {'id': 'half'}], 'ended': ['ba7d0ab7', '792e7518']})
        self.assertEqual([each.schedule_id for each in self.table.pending(NOW)], ['6ac540d9'])
        self.assertEqual(self.table.row(NOW)['tasks'], [task])
        self.assertEqual(self.table.pending(NOW + LIFE), [])
        self.assertEqual(self.table.cancel('6ac540d9'), ('CronDelete', {'id': '6ac540d9'}))

    def test_a_row_of_another_shape_is_passed_over(self):
        """Nothing around the table catches an error, so one odd row would stop the whole conversion."""
        task = {'id': '6ac540d9', 'cron': '*/5 * * * *', 'prompt': 'Look.', 'createdAt': NOW, 'recurring': True}
        odd = [None, 'x', 3, [], {}, ['x'], [None], [[]], [{}], {'id': 'x'}]
        for value in [*odd, *([{**task, field: each}] for field in ('id', 'cron', 'prompt', 'createdAt') for each in odd
                              if not isinstance(each, (int if field == 'createdAt' else str)))]:
            with self.subTest(value=value):
                self.table.read_row({'tasks': value, 'ended': value})
                self.assertIsNone(self.table.row(NOW))
        self.table.read_row({'tasks': [*odd, {**task, 'maxAgeMs': 'x'}], 'ended': odd})
        self.assertEqual(self.table.row(NOW)['tasks'], [{**task, 'maxAgeMs': LIFE}])

    def test_a_cron_expression_has_claudes_words(self):
        """The words are in the result the model is sent, and a job from another harness has none."""
        for cron, words in (('*/5 * * * *', 'Every 5 minutes'), ('0 * * * *', 'Every hour'), ('7 */2 * * *', 'Every 2 hours at :07'),
                            ('5 0 * * *', 'Every day at 12:05 AM'), ('5 13 * * 1-5', 'Weekdays at 1:05 PM'),
                            ('0 9 * * 7', 'Every Sunday at 9:00 AM'), ('17 3 1 1 *', '17 3 1 1 *'), ('x', 'x')):
            self.assertEqual(schedule.human_schedule(cron), words)
        self.assertEqual(cron_at(NOW), '21 10 4 3 *')
        self.assertEqual(cron_at(NOW + 30_000), '21 10 4 3 *')


if __name__ == '__main__':
    unittest.main()
