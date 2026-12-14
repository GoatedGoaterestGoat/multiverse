"""Claude's rows go into the stored normalized transcript as they come."""
from unittest.mock import patch
from uuid import uuid4

from multiverse import harnesses, normalized_transcript as nt
from multiverse.harnesses.claude import transcripts as t
from multiverse.harnesses.claude.normalize import entries, incremental, reader
from multiverse.harnesses.claude.normalize.tools import schedule
from multiverse.harnesses.types import SessionHandle
from multiverse.runtime import normalization, normalized_store, transcripts as core
from multiverse.store import read as read_json
from test_claude_normalize_session import HUMAN, Stored, call, session, text
from test_claude_normalizer import ClaudeNormalizerTest


def plain(turns):
    """Turns as data, without what only core knows of them."""
    def bare(value):
        if isinstance(value, dict):
            return {key: bare(each) for key, each in value.items() if key not in ('cursor', 'in_context', 'size_bytes')}
        return list(map(bare, value)) if isinstance(value, (list, tuple)) else value
    return {turn.id: bare(nt.to_data(turn)) for turn in turns if turn.entries}


def wake(source, reply, id):
    """Claude asks to be woken up."""
    parent = source.say(reply, call(id, 'ScheduleWakeup', delaySeconds=60, prompt='Look', reason='to see'))
    said = schedule.RESULTS['ScheduleWakeup'][1]({}, schedule.Wakeup('01:03:00', 60, 1797037380000))
    source.result(id, said.content, parent, said.structured)


def branched():
    """A conversation with what later rows say of earlier ones, across turns and on branches, and the ends of the branches."""
    s, ends = Stored(), []
    s.prompt('Start', **HUMAN)
    wake(s, 'm1', 'w')
    s.say('m2', text('Waiting'))
    heading = s.prompt(entries.CAVEAT.render(), isMeta=True)
    s.hidden(entries.render_command(entries.Command('cost')))
    ends.append(s.hidden(entries.render_command_output(entries.CommandOutput('Total: 1'))))
    s.prompt('Instead', **HUMAN)  # a rewind to the heading, which has no command here
    s.rows[-1]['parentUuid'] = heading
    ends.append(s.say('m3', text('API Error'), isApiErrorMessage=True))
    s.prompt('Or this', **HUMAN)  # nor here
    s.rows[-1]['parentUuid'] = heading
    s.say('m4', text('API Error'), isApiErrorMessage=True)
    s.say('m5', text('It works after all'))
    first, second = s.say('m6', call('a', x=1)), s.say('m6', call('b', x=2))
    before = s.result('a', 'A', first)
    ends.append(s.prompt('Meanwhile', **HUMAN))
    s.result('b', 'B', second)  # after a prompt that was taken back
    ends.append(s.add('system', subtype='turn_duration', parent=before, durationMs=5))
    s.prompt('Another', **HUMAN)
    late = s.say('m7', call('c', x=3)), s.say('m7', call('d', 'Skill', skill='tidy')), s.say('m7', call('never', x=4))
    prompt = s.prompt('While they run', **HUMAN)
    s.result('c', 'C', late[0])
    s.result('d', 'Launching skill: tidy', late[1], {'success': True, 'commandName': 'tidy'})
    s.hidden([text('Tidy up like this')], isMeta=True, sourceToolUseID='d', turnCompanion=True)
    s.say('m8', text('Done'), parent=prompt)
    s.add('system', subtype='scheduled_task_fire', taskKind='loop', cronKind='loop', prompt='Look')
    s.attach('date', 'It is the 12th')
    ends.append(s.hidden('Look', isMeta=True, scheduledTaskId='timer-1', wakeupSource='schedule_wakeup'))
    s.say('m9', text('I look'))
    s.rows.append({'type': 'ai-title', 'aiTitle': 'Looking', 'sessionId': 'old'})
    s.compact()
    s.rows[-1]['parentUuid'], s.rows[-1]['logicalParentUuid'] = None, s.rows[-3]['uuid']
    s.add('user', message={'role': 'user', 'content': 'What happened'})
    again = s.say('k1', call('w', x=1), copied=True)  # kept under the ID it had
    s.result('w', 'A', again, None)
    s.prompt('Again', **HUMAN)
    s.add('system', subtype='local_command', content='<local-command-stdout>Late</local-command-stdout>')  # of the heading
    wake(s, 'again', 'w2')
    s.prompt('Go on', **HUMAN)
    s.say('m10', text('Yes'))
    s.compact()
    kept = [row['uuid'] for row in s.rows[-3:-1]]
    s.rows[-1]['compactMetadata']['preservedMessages'] = {'uuids': kept, 'anchorUuid': None}
    s.rows[-1]['logicalParentUuid'] = s.rows[-4]['uuid']
    s.hidden(entries.render_compaction(entries.Summary('It went on', True)), isCompactSummary=True)
    s.prompt('Last', **HUMAN)
    bye = s.say('m11', text('Bye'))
    s.compact()
    ends.append(s.add('user', message={'role': 'user', 'content': 'A compaction that was taken back'}))
    s.prompt('<bash-input>ls</bash-input>')
    s.rows[-1]['parentUuid'] = bye
    s.hidden('<bash-stdout>a</bash-stdout><bash-stderr></bash-stderr>')
    return s, ends


class ClaudeIncrementalTest(ClaudeNormalizerTest):
    def handle(self):
        return SessionHandle(self.agent.name, 'claude', str(self.work), native_id=self.native, home=str(self.storage))

    def sync(self, **options):
        return normalized_store.sync_session(self.root, self.agent, harnesses.load(self.root, 'claude'), self.handle(), **options)

    def read(self, **options):
        return normalization.read_normalized(self.root, self.agent, limit=200, max_bytes=core.MAX_BYTES, **options).transcript

    def same(self, source, **options):
        found, whole = self.read(**options), reader.read(source.lines(), **options)
        self.assertEqual(plain(found.turns), plain(whole.turns))
        of_all = () if options else ('cwd', 'title', 'system', 'gap')
        self.assertEqual([getattr(found, name) for name in ('tip', *of_all)], [getattr(whole, name) for name in ('tip', *of_all)])

    def without_the_file(self):
        """The stored turns when Claude's file is deleted, as it is after 30 days."""
        self.path.unlink()
        t._transcripts.clear()
        with patch.object(normalization, '_is_launch_proven_stopped', return_value=True):  # no process of it runs
            return self.read().turns

    def test_a_growing_transcript_reads_as_the_whole_one(self):
        """A row is read once, and later ones change what it was: wrong here, it stays wrong in the store for good. Where a
        rewind has left a row, what it changed must not show, and on its own branch it must."""
        (branches, ends), plainer = branched(), session()
        for source, step, rows in ((branches, 1, 1), (branches, 5, 3), (branches, 100, 2), (branches, 100, None),
                                   (plainer, 1, None), (plainer, 100, 1)):
            with self.subTest(rows=len(source.rows), step=step, batch=rows):
                self.renew()
                whole, source.rows = source.rows, []
                for stop in range(step, len(whole) + step, step):
                    source.rows = whole[:stop]
                    if source.rows[-1].get('subtype') == 'compact_boundary':  # Claude writes what follows it at once
                        continue
                    self.stored(source)
                    if stop % 2:
                        t._transcripts.clear()  # as another process reads it
                    self.sync(max_rows=rows)
                self.same(source)
                for tip in ends if source is branches else ():
                    self.same(source, tip=tip)
                self.assertEqual(plain(self.without_the_file()), plain(reader.read(source.lines()).turns))
        said = [entry.body for turn in reader.read(branches.lines()).turns for entry in turn.entries]
        calls = {body.call_id: body for body in said if isinstance(body, nt.ToolCall)}
        self.assertEqual([name for name, body in calls.items() if body.unanswered], ['never'])
        self.assertEqual([body.schedule_id for body in said if isinstance(body, nt.ScheduledPrompt)], ['w'])
        self.assertIsNone(calls['w2'].arguments.replaces)  # the first wake-up was over
        self.assertEqual([body.output for body in said if isinstance(body, nt.UserShell)], ['a'])

    def test_a_sync_reads_the_new_rows_and_the_turn_they_go_on_from(self):
        """It runs after every turn. Read whole each time, a long conversation would take seconds of it, and nobody would
        see why."""
        source = Stored()
        for number in range(40):
            source.prompt(f'Task {number}', **HUMAN)
            source.say(f'm{number}', text('Done'))
        self.stored(source)
        self.sync()
        source.prompt('Next', **HUMAN)
        source.say('mx', text('Yes'))
        self.stored(source)
        with patch('multiverse.harnesses.claude._stored_line', wraps=harnesses.claude._stored_line) as load:
            self.sync()
            self.assertEqual(load.call_count, 4)
            self.assertFalse(self.sync()[1])
            self.assertEqual(load.call_count, 4)
        source.compact()
        source.add('user', message={'role': 'user', 'content': 'What happened'})
        for number in range(20):
            source.say(f'k{number}', text('Done'), copied=True)
        self.stored(source)
        self.sync(max_rows=2)
        self.same(source)
        log = next(self.agent.glob('normalized/**/log.jsonl')).read_text().splitlines()
        self.assertEqual(sum('"kind":"compaction"' in line for line in log), 1)  # not once more for each kept row

    def test_rows_that_were_off_the_history_before_the_first_sync(self):
        """Their own history is worked out from the present one. Taken for too much the same, what such a row says is told of
        another turn."""
        source = Stored()
        source.prompt('Build', **HUMAN)
        asked = source.say('m1', call('a', x=1))
        typed = source.prompt('And test', **HUMAN)  # while the call runs, so it stands before the result and is no part of its branch
        source.result('a', 'A', asked)
        stop = source.hidden('[Request interrupted by user for tool use]')
        source.say('m2', text('Both done'), parent=typed)
        self.stored(source)
        self.same(source, tip=stop)
        self.same(source)
        self.renew()
        source = Stored()
        source.prompt('Build', **HUMAN)
        source.rows[0]['parentUuid'] = 'lost'  # so the history begins with the summary
        source.say('m1', text('Built'))
        source.compact()
        source.hidden(entries.render_compaction(entries.Summary('It was built', False)), isCompactSummary=True)
        source.prompt('Test', **HUMAN)
        self.stored(source)
        self.same(source)

    def test_what_claudes_own_compaction_kept(self):
        """Claude names the rows it kept and doesn't store them again. They are listed in the compaction, so a rewind that
        leaves one of them has to take it off that list too, also an interruption, which is no entry of its own."""
        for early in (True, False):
            with self.subTest(early=early):
                self.renew()
                source = Stored()
                source.prompt('One', **HUMAN)
                source.say('m1', text('Said one'))
                kept = [source.prompt('Two', **HUMAN), source.say('m2', text('Said two')), source.prompt('Three', **HUMAN),
                        source.hidden('[Request interrupted by user]'), source.prompt('Four', **HUMAN),
                        source.say('m4', text('Said four')), source.say('m5', text('And more'))]
                source.prompt('Never mind', **HUMAN)  # taken back
                source.compact()
                source.rows[-1] |= {'logicalParentUuid': 'u1', 'compactMetadata': {'trigger': 'manual', 'preservedMessages': {
                    'uuids': kept, 'anchorUuid': f'u{len(source.rows)}'}}}
                if early:  # before Claude stored the summary
                    self.stored(source)
                    self.sync()
                source.hidden(entries.render_compaction(entries.Summary('One was said', True)), isCompactSummary=True)
                source.prompt('Five', **HUMAN)
                source.rows[-1]['parentUuid'] = kept[-1]
                self.stored(source)
                self.same(source)
                self.same(source, tip=kept[-2])  # the compaction is in front of it, and what came after it isn't there
                source.prompt('Instead of three', **HUMAN)
                source.rows[-1]['parentUuid'] = kept[1]
                self.stored(source)
                self.same(source)
                self.assertEqual([[each.ref for each in entry.body.kept] for turn in self.read().turns for entry in turn.entries
                                  if entry.kind == 'compaction'], [kept[:2]])
        # "Summarize from here" twice: the second time at the first message that the first one kept, so that one's boundary
        # is all that is left, and belongs to no prompt any more.
        self.renew()
        source = Stored()
        kept = [source.prompt('One', **HUMAN), source.say('m1', text('Said one'))]
        source.prompt('Two', **HUMAN)
        source.say('m2', text('Said two'))
        for number in range(2):
            boundary = source.compact()
            source.rows[-1] |= {'logicalParentUuid': kept[-1], 'compactMetadata': {'trigger': 'manual', 'preservedMessages': {
                'uuids': kept, 'anchorUuid': boundary}}}
            source.hidden(entries.render_compaction(entries.Summary('It was said', True)), isCompactSummary=True)
            kept = [boundary]
            self.stored(source)
            self.sync()
        source.prompt('Three', **HUMAN)
        source.say('m3', text('Said three'))
        self.stored(source)
        self.same(source)

    def test_rows_that_claude_removes(self):
        """Claude takes the rows of a reply it gives up out of the file, and its clean-up those from before a compaction. The
        first were never said. The others were, and the store has the only copy."""
        source = Stored()
        for number in range(3):
            source.prompt(f'Task {number}', **HUMAN)
            source.say(f'm{number}', text(f'Done {number}'))
        given_up = source.say('m3', text('Half an ans'))
        self.stored(source)
        self.sync()
        source.rows.pop()
        source.rows.append({**source.rows[-1], 'uuid': 'again', 'parentUuid': 'u5', 'message': {
            **source.rows[-1]['message'], 'id': 'm4', 'content': [text('An answer')]}})
        source.compact()
        source.hidden(entries.render_compaction(entries.Summary('Three tasks', False)), isCompactSummary=True)
        source.prompt('Go on', **HUMAN)
        source.rows[-3]['parentUuid'], source.rows[-3]['logicalParentUuid'] = None, 'again'
        self.stored(source)
        self.same(source)
        before = plain(self.read().turns)
        boundary = next(place for place, row in enumerate(source.rows) if row.get('subtype') == 'compact_boundary')
        del source.rows[:boundary]
        source.say('m5', text('Going on'))
        source.rows[-1] |= {'uuid': 'on', 'parentUuid': source.rows[-2]['uuid']}
        self.stored(source)
        found = self.read().turns
        self.assertEqual([plain(found).get(turn) for turn in ('u0', 'u2')], [before[turn] for turn in ('u0', 'u2')])
        self.assertEqual([turn.id for turn in found][-1], 'u9')
        for turns in (found, self.without_the_file()):
            self.assertNotIn(given_up, [entry.ref for turn in turns for entry in turn.entries])

    def test_a_turn_goes_on_after_a_clean_up(self):
        """Claude can drop the rows from before a compaction while the turn it fell in still runs. Read from what is left, the
        rest of that turn would belong to no prompt, and its token count would start again from nothing."""
        def compacted(source):
            boundary = source.compact()
            source.hidden(entries.render_compaction(entries.Summary('Some tasks', True)), isCompactSummary=True)
            return boundary

        # Each yields the compaction that Claude cleans up to, or None for a sync without a clean-up.
        def twice(source):
            source.prompt('Build', **HUMAN)
            wake(source, 'm1', 'w')
            boundary = compacted(source)
            yield
            yield boundary
            source.say('m2', text('Still building'))
            source.prompt('/compact', origin=None)
            boundary = compacted(source)
            source.hidden(entries.CAVEAT.render(), isMeta=True)
            source.hidden(entries.render_command(entries.Command('compact')))
            yield
            yield boundary  # with more of the command to come
            source.hidden(entries.render_command_output(entries.CommandOutput('Compacted')))
            source.attach('environment', 'You are in /work')
            source.say('m3', text('Built'))
            source.add('system', subtype='turn_duration', durationMs=5)
            source.add('system', subtype='scheduled_task_fire', taskKind='loop', cronKind='loop', prompt='Look')
            source.hidden('Look', isMeta=True, scheduledTaskId='timer-1', wakeupSource='schedule_wakeup')

        def before_any_prompt(source):
            source.hidden(entries.CAVEAT.render(), isMeta=True)
            source.hidden(entries.render_command(entries.Command('init')))
            source.say('m1', text('One'))
            boundary = compacted(source)
            yield
            yield boundary
            source.say('m2', text('Two'))
            compacted(source)  # in the command's turn, after the replies that no prompt asked for

        def a_turn_later(source):
            source.prompt('Build', **HUMAN)
            wake(source, 'm1', 'w')
            boundary = compacted(source)
            yield
            yield boundary
            source.prompt('And test', **HUMAN)
            yield
            wake(source, 'm2', 'w2')  # in place of the first
            source.prompt('What else', **HUMAN)
            yield
            source.add('system', subtype='scheduled_task_fire', taskKind='loop', cronKind='loop', prompt='Look')
            source.hidden('Look', isMeta=True, scheduledTaskId='timer-1', wakeupSource='schedule_wakeup')

        def on_branches(source):
            source.prompt('Build', **HUMAN)
            source.say('m1', text('One'))
            boundary = compacted(source)
            back = source.say('m2', text('Two'))
            compacted(source)
            yield
            source.prompt('Instead', **HUMAN)  # a rewind to before the second compaction, and the clean-up with it
            source.rows[-1]['parentUuid'] = back
            yield boundary
            for number in range(5):
                compacted(source)
            yield
            source.say('m3', text('Three'), parent=back)  # on a branch that the next prompt leaves again
            source.prompt('Or this', **HUMAN)
            source.rows[-1]['parentUuid'] = back

        for story, turns, fired in (
                (twice, ['prompt', 'command', 'prompt'], ['w']), (before_any_prompt, ['command', 'preamble', 'prompt'], []),
                (a_turn_later, ['prompt'] * 4, ['w2']), (on_branches, ['prompt'] * 3, [])):
            for batch in (None, 1):
                with self.subTest(story=story.__name__, batch=batch):
                    self.renew()
                    source, begins = Stored(), 0
                    for boundary in story(source):
                        begins = next((n for n, row in enumerate(source.rows) if row['uuid'] == boundary), begins)
                        self.stored(source, begins)
                        t._transcripts.clear()
                        self.sync(max_rows=batch)
                    source.prompt('Thanks', **HUMAN)
                    source.say('m9', text('Good'))
                    tips = [None, *(row['uuid'] for row in source.rows[begins:] if row['type'] == 'assistant')]
                    self.stored(source, begins)
                    t._transcripts.clear()
                    self.sync(max_rows=batch)
                    found = [plain(self.read(tip=tip).turns) for tip in tips]
                    self.renew()
                    self.stored(source)
                    whole = [plain(self.read(tip=tip).turns) for tip in tips]
                    self.assertEqual([turn['kind'] for turn in whole[0].values()], turns)
                    self.assertEqual(found, whole)
                    self.assertEqual([entry['body']['schedule_id'] for turn in found[0].values() for entry in turn['entries']
                                      if entry['kind'] == 'scheduled_prompt'], fired)

    def test_a_state_saved_before_it_held_the_schedules(self):
        """The state is kept on disk, and one from an older mv2 stays there. Refused, it would stop the sync of its
        conversation for good, just when Claude has dropped the rows that the store alone still has."""
        source, opened = Stored(), incremental._Run._open_at
        source.prompt('Build', **HUMAN)
        wake(source, 'm1', 'w')
        boundary = len(source.rows)
        source.compact()
        source.hidden(entries.render_compaction(entries.Summary('It was built', True)), isCompactSummary=True)
        self.stored(source)
        with patch.object(incremental._Run, '_open_at', lambda *args: {
                name: value for name, value in opened(*args).items() if name != 'schedules'}):
            self.sync()
        source.say('m2', text('Still building'))
        source.add('system', subtype='scheduled_task_fire', taskKind='loop', cronKind='loop', prompt='Look')
        source.hidden('Look', isMeta=True, scheduledTaskId='timer-1', wakeupSource='schedule_wakeup')
        self.stored(source, boundary)
        t._transcripts.clear()
        turn, = self.read().turns
        self.assertEqual([entry.kind for entry in turn.entries], [
            'prompt', 'tool_call', 'tool_result', 'compaction', 'text', 'scheduled_prompt'])
        self.assertIsNone(turn.entries[-1].body.schedule_id)  # nothing pending was known

    def test_a_copy_of_a_conversation_shares_what_is_stored(self):
        """Claude copies the rows since the last compaction under their names when it forks. Normalized again, they would be
        there twice, and the copy can start inside a turn whose prompt it doesn't have."""
        source = Stored()
        source.prompt('Start', **HUMAN)
        source.say('m1', text('Working'))
        source.compact()
        source.add('user', message={'role': 'user', 'content': 'What happened'})
        answered = source.result('a', 'A', source.say('m2', call('a', x=1)))
        source.say('m3', text('Still working'))
        self.stored(source)
        self.same(source)
        original, path, rows = self.native, self.path, list(source.rows)
        self.native = str(uuid4())
        self.path = path.with_name(f'{self.native}.jsonl')
        source.rows = [{**row, 'sessionId': self.native} for row in rows[2:]]
        source.prompt('On the copy', **HUMAN)
        source.rows[-1] |= {'uuid': 'fork', 'parentUuid': rows[-1]['uuid']}
        self.stored(source)
        self.same(source)
        self.native, self.path = original, path
        source.rows = [*rows, {**source.rows[-1], 'uuid': 'on', 'sessionId': 'old'}]
        self.stored(source)
        self.same(source)
        self.assertEqual(len(read_json(self.agent / 'normalized' / 'conversations.json')['conversations']), 1)
        log = next(self.agent.glob('normalized/**/log.jsonl')).read_text().splitlines()
        self.assertEqual(sum(f'"caused_by_row":"{answered}"' in line for line in log), 1)  # the copy doesn't tell it again


del ClaudeNormalizerTest
