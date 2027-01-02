"""Claude's rows go into the stored normalized transcript as they come, and a written session goes on in the one it is from."""
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from multiverse import harnesses, normalized_transcript as nt
from multiverse.harnesses.claude import transcripts as t
from multiverse.harnesses.claude.normalize import entries, incremental, media, reader, writer
from multiverse.harnesses.claude.normalize.tools import schedule
from multiverse.harnesses.types import (
    NormalizedRowRecord, NormalizedTurnMeta, NormalizeIncrementalResult, NormalizeWriteRequest, SessionHandle)
from multiverse.runtime import normalization, normalized_store, transcripts as core
from multiverse.store import read as read_json, write
from test_claude_normalize_session import HUMAN, Stored, at, call, session, text
from test_claude_normalizer import ClaudeNormalizerTest, counted


def plain(turns):
    """Turns as data, without what only core knows of them: every turn, as counted() counts them."""
    def bare(value):
        if isinstance(value, dict):
            return {key: bare(each) for key, each in value.items() if key not in ('cursor', 'in_context', 'size_bytes')}
        return list(map(bare, value)) if isinstance(value, (list, tuple)) else value
    return {turn.id: bare(nt.to_data(turn)) for turn in counted(turns)}


def wake(source, reply, id):
    """Claude asks to be woken up."""
    parent = source.say(reply, call(id, 'ScheduleWakeup', delaySeconds=60, prompt='Look', reason='to see'))
    said = schedule.RESULTS['ScheduleWakeup'][1]({}, schedule.Wakeup('01:03:00', 60, 1797037380000))
    source.result(id, said.content, parent, said.structured)


def skill(source, id, parent):
    """The result of a skill call, and the row after it that has the skill's text. Returns that one."""
    source.result(id, 'Launching skill: tidy', parent, {'success': True, 'commandName': 'tidy'})
    return source.hidden([text('How it is done')], isMeta=True, sourceToolUseID=id, turnCompanion=True)


def said(number, body, role='assistant'):
    """An entry that another harness stored."""
    return nt.Entry(body=body, role=role, ref=f'x:{number}', at=at(number), native=nt.OpaquePayload(
        format='codex-row', data=b'%d' % number, harness='codex'))


def part(words):
    return (nt.TextPart(text=words),)


class Codex:
    """Another harness, with a conversation of these turns."""
    name = family = 'codex'
    storage_env = ()

    def __init__(self, turns):
        self.turns = turns

    def normalize_incremental(self, request, *, reader=None):
        facts = ('kind', 'source', 'source_harness', 'started_at', 'ended_at', 'end_state', 'model', 'usage')
        return NormalizeIncrementalResult(state={'all': True}, rows=tuple(
            NormalizedRowRecord(native_row=entry.ref, turn_id=turn.id, entries=(entry,)) for turn in self.turns
            for entry in turn.entries), turns=tuple(
                NormalizedTurnMeta(id=turn.id, **{name: getattr(turn, name) for name in facts}) for turn in self.turns))


class Versioned(Stored):
    """Rows that name the version of Claude that stored them."""
    def __init__(self, version):
        super().__init__()
        self.version = version

    def add(self, kind, parent=None, **fields):
        named = (row['uuid'] for row in reversed(self.rows) if 'uuid' in row)
        return super().add(kind, parent or next(named, None), version=self.version, **fields)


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

    def written(self, turns, **settings):
        """A conversation of another harness, stored and written for Claude: the session's rows, and what the writer said."""
        self.agent.mkdir(parents=True)
        normalized_store.sync_session(self.root, self.agent, Codex(turns), SessionHandle(
            self.agent.name, 'codex', str(self.work), native_id='x', home=str(self.work)))
        made = harnesses.load(self.root, 'claude').from_normalized(NormalizeWriteRequest(
            transcript=nt.NormalizedTranscript(turns=turns), cwd=str(self.work), native_id=self.native, settings=settings or None))
        normalized_store.record_written_session(
            self.agent, source_harness='codex', source_native_id='x', target_harness='claude', write_result=made)
        source = Stored()
        source.rows = [json.loads(line) for line in made.files[0].content.splitlines()]
        return source, made

    def without_the_file(self):
        """The stored turns when Claude's file is deleted, as it is after 30 days."""
        self.path.unlink()
        t._transcripts.clear()
        with patch.object(normalization, '_is_launch_proven_stopped', return_value=True):  # no process of it runs
            return self.read().turns

    def test_a_fork_that_opens_with_a_compaction_that_kept_rows_shares_nothing(self):
        """Claude writes a fork after one of its own compactions that kept messages from the boundary on, and reads that boundary
        and the summary it moved otherwise than the original does. Shared by ID, the original read the fork's entries: a second
        compaction in its turn (seed 13 of reviewer-II's kept-fork probe), or without its file a stray opening turn (seed 280),
        also where the fork was stored first and the original went on after it."""
        cases = json.loads((Path(__file__).parent / 'fixtures' / 'claude' / 'kept-fork-seeds.json').read_text())
        for seed, case in cases.items():
            def replay(sessions, first=''):
                self.renew(); folder, natives, reads = self.path.parent, {name: str(uuid4()) for name in case['rows']}, {}
                def use(name, count=None):
                    self.native, self.path = natives[name], folder / f'{natives[name]}.jsonl'
                    source = Stored(); source.rows = [{**row, 'sessionId': self.native} for row in case['rows'][name][:count]]
                    self.stored(source); t._transcripts.clear(); return source
                for name in first:  # each stored whole, in this order
                    use(name); self.sync()
                for name, count, most in case['steps']:  # the others as the probe stored them
                    if name in sessions and name not in first:
                        use(name, count); self.sync(max_rows=most, **({'max_batches': 1} if most else {}))
                for name in sessions:
                    source = use(name)
                    reads[name] = plain(self.read().turns), plain(reader.read(source.lines()).turns)
                for name in sessions:
                    use(name); reads[name] += (plain(self.without_the_file()),)
                return reads
            alone = replay('A')
            # The probe's order; both stored whole, the fork first; the fork stored whole first and the original going on after it.
            for first in ('', 'BA', 'B'):
                with self.subTest(seed=seed, first=first):
                    both = replay('AB', first)
                    self.assertEqual((both['A'][0], both['A'][2]), (alone['A'][0], alone['A'][2]))
                    self.assertEqual(both['B'][0], both['B'][1])  # the fork is stored as its own: as its direct read gives it

    def test_a_session_that_comes_to_open_with_a_kept_compaction_is_not_offered_to_others(self):
        """After Claude's clean-up an original can open with an earlier boundary that kept rows, when a later compaction kept that
        boundary but not the rows it kept (Claude leaves a boundary's kept rows in front of it, so never the last one). From then
        on it shares nothing, its fork too, and a copy made before the clean-up must not be offered its rows, though its file
        has the same IDs: if it were, each would read the other's entries, which only rows of the same line may share."""
        case = json.loads((Path(__file__).parent / 'fixtures' / 'claude' / 'cleaned-original-seeds.json').read_text())['122']
        opens = next(row['uuid'] for row in case['after'] if row.get('uuid'))
        cut = next(n for n, row in enumerate(case['before']) if row.get('uuid') == opens)
        files = {**case, 'cut': [row for row in case['before'][:cut] if not row.get('uuid')] + case['before'][cut:],
                 'copy': case['before']}  # a plain cut: only rows without an ID before that boundary
        who, refs = {'before': 'A', 'after': 'A', 'cut': 'A', 'fork': 'B', 'copy': 'C'}, {r['uuid'] for r in case['before'] if r.get('uuid')}
        claude, done = type(harnesses.load(self.root, 'claude')), {}

        def replay(plan, most=None):
            self.renew(); folder, natives, offered, said, now = self.path.parent, {name: str(uuid4()) for name in 'ABC'}, {}, {}, []
            real = claude.normalize_incremental
            def use(name):
                self.native, self.path = natives[who[name]], folder / f'{natives[who[name]]}.jsonl'
                source = Stored(); source.rows = [{**row, 'sessionId': self.native} for row in files[name]]
                self.stored(source); t._transcripts.clear(); now.append(who[name]); return source
            def spy(adapter, request, **options):  # what the store offers this session as rows another one stored
                offered.setdefault(now[-1], set()).update(ref for ref in refs if ref in request.known_rows)
                result = real(adapter, request, **options)
                said.setdefault(now[-1], []).append(result)
                return result
            with patch.object(claude, 'normalize_incremental', spy):
                for name in plan:
                    use(name)
                    for _ in range(len(files[name]) + 1):
                        if not self.sync(**({'max_rows': most, 'max_batches': 1} if most else {}))[1] or not most:
                            break
                last = {who[name]: name for name in plan}
                reads = {}
                for each in last:
                    use(last[each]); reads[each] = [plain(self.read().turns)]
                for each in last:
                    use(last[each]); reads[each].append(plain(self.without_the_file()))
            return reads, offered, said

        def alone(plan, each, most):
            key = (tuple(name for name in plan if who[name] == each), most)
            if key not in done:
                done[key] = replay(*key)[0][each]
            return done[key]

        plans = [(('before', 'after', 'fork'), None), (('before', 'fork', 'after'), None), (('after', 'fork'), None),
                 (('fork', 'after'), None), (('after', 'fork'), 2), (('fork', 'after'), 2), (('before', 'cut', 'copy'), None)]
        for plan, most in plans:
            with self.subTest(plan='>'.join(plan), most=most):
                reads, offered, said = replay(plan, most)
                for each in reads:
                    self.assertEqual(reads[each], alone(plan, each, most), each)
                self.assertEqual(offered.get('C', set()), set())  # a copy made before the cut is offered none of the original's rows
                if 'cut' in plan:  # read again with nothing new, the cut original still says it shares nothing
                    self.assertEqual((said['A'][-1].unshared, said['A'][-1].rows), (True, ()))

    def test_a_fork_after_a_compaction_that_kept_nothing_reads_as_its_own_file(self):
        """A fork after a compaction that kept nothing has the original's rows. Shared by ID, the session that stored one first
        gave it its turn, and without its file the original listed the fork's opening block (u0, u2, preamble, u7), and the fork
        had its compaction in the original's turn. Each stores them as its own, so each reads as its own file."""
        made = json.loads((Path(__file__).parent / 'fixtures' / 'claude' / 'cgoat-fork.json').read_text())
        def listed(turns):
            return [(each.id, each.kind, len(each.entries)) for each in turns]
        def replay(order):
            self.renew(); folder, natives, files, reads = self.path.parent, {name: str(uuid4()) for name in made}, dict(made), {}
            def use(name, count=None):
                self.native, self.path = natives[name], folder / f'{natives[name]}.jsonl'
                source = Stored(); source.rows = [{**row, 'sessionId': self.native} for row in files[name][:count]]
                self.stored(source); t._transcripts.clear(); return source
            for name, count in order:  # each file as it grows
                use(name, count); self.sync()
            fork = Stored(); fork.rows = [dict(row) for row in made['F']]  # the fork, rewound to u5, goes on there
            fork.prompt('Again', **HUMAN); fork.rows[-1].update(uuid='zF1', parentUuid='u5')
            fork.say('m9', text('More'), parent='zF1'); fork.rows[-1].update(uuid='zF2', parentUuid='zF1')
            files['F'] = fork.rows; use('F'); self.sync()
            for name in made:
                source = use(name); reads[name] = listed(self.read().turns), listed(reader.read(source.lines()).turns)
            for name in made:
                use(name); reads[name] += (listed(self.without_the_file()),)
            return reads
        for order in ((('O', 5), ('F', 3), ('O', None), ('F', None)), (('F', 3), ('O', 5), ('F', None), ('O', None))):
            reads = replay(order)
            for name in made:
                with self.subTest(first=order[0][0], session=name):
                    self.assertEqual(reads[name][0], reads[name][1])  # stored, with the file
                    self.assertEqual(reads[name][2], reads[name][1])  # stored, without it

    def test_a_fork_with_no_response_has_it_in_the_commands_turn(self):
        """Claude's "No response requested." after a command belongs to the command's turn, which the labels don't give. A fork
        has the row too, and by the labels' turn the original and the fork would place it otherwise, so a stored read would not
        be the direct one. Both stored, in both orders, with and without the file."""
        original = Stored()
        original.prompt('One', **HUMAN)
        original.say('m1', text('Done one'))
        original.add('system', subtype='turn_duration', durationMs=5)
        original.hidden(entries.CAVEAT.render(), isMeta=True)
        original.hidden(entries.render_command(entries.Command('model')))
        original.hidden(entries.render_command_output(entries.CommandOutput('Set model')))
        original.say('mx', text(entries.NO_RESPONSE))
        original.rows[-1]['message']['model'] = '<synthetic>'
        shared = len(original.rows)
        original.prompt('Two', **HUMAN)
        original.say('m2', text('Done two'))
        fork = Stored()
        fork.rows = [dict(row) for row in original.rows[:shared]]
        fork.prompt('Again', **HUMAN)
        fork.rows[-1]['uuid'] = 'zF1'
        fork.say('m9', text('More'))
        fork.rows[-1].update(uuid='zF2', parentUuid='zF1')
        made = {'O': original.rows, 'F': fork.rows}
        def replay(order):
            self.renew(); folder, natives, reads = self.path.parent, {name: str(uuid4()) for name in made}, {}
            def use(name):
                self.native, self.path = natives[name], folder / f'{natives[name]}.jsonl'
                source = Stored(); source.rows = [{**row, 'sessionId': self.native} for row in made[name]]
                self.stored(source); t._transcripts.clear(); return source
            for name in order:
                use(name); self.sync()
            for name in order:
                source = use(name); reads[name] = plain(self.read().turns), plain(reader.read(source.lines()).turns)
            with patch.object(normalization, '_is_launch_proven_stopped', return_value=True):
                for name in order:
                    use(name); reads[name] += (plain(self.without_the_file()),)
            return reads
        for order in ('OF', 'FO'):
            reads = replay(order)
            for name in order:
                with self.subTest(first=order[0], session=name):
                    self.assertEqual(reads[name][0], reads[name][1])  # stored, with the file
                    self.assertEqual(reads[name][2], reads[name][1])  # stored, without it

    def test_a_copy_reads_a_branch_that_a_rewind_left_as_its_own(self):
        """A copy has the rows of a branch that a rewind left before either session was stored. Each session stores them as its
        own and reads them on that branch, in both orders, at its end and at a point on the branch; none tells the store it
        shares one, and a Claude session's sync asks the store for no known rows (ClaudeAdapter.shares_rows): that look-up costs
        a fork's first sync and changes no read, so only this sees it. It was a shared row's turn that went wrong here."""
        source = Stored()
        source.prompt('One', **HUMAN); said = source.say('m1', text('Said one'))
        source.prompt('Two', **HUMAN); left = source.say('m2', text('Said two'))
        source.prompt('Three', parent=said, **HUMAN); source.say('m3', text('Said three'))
        claude, given = type(harnesses.load(self.root, 'claude')), {}
        real, looked = claude.normalize_incremental, []
        real_known = normalized_store._all_known_rows
        def known(*args, **options):
            looked.append(1)
            return real_known(*args, **options)
        def spy(adapter, request, **options):
            result = real(adapter, request, **options)
            given.setdefault(request.session.native_id, []).append((result.unshared, result.matched_rows))
            return result
        for order in (('original', 'copy'), ('copy', 'original')):
            with self.subTest(first=order[0]), patch.object(claude, 'normalize_incremental', spy), \
                    patch.object(normalized_store, '_all_known_rows', known):
                self.renew(); given.clear(); looked.clear(); folder, natives = self.path.parent, {name: str(uuid4()) for name in order}
                def use(name):
                    self.native, self.path = natives[name], folder / f'{natives[name]}.jsonl'
                    copy = Stored(); copy.rows = [{**row, 'sessionId': self.native} for row in source.rows]
                    self.stored(copy); t._transcripts.clear(); return copy
                for name in order:
                    use(name); self.sync()
                for name in order:
                    self.assertEqual(set(given[natives[name]]), {(True, ())})
                self.assertEqual(looked, [])
                for name in order:
                    copy = use(name)
                    self.same(copy)
                    self.same(copy, tip=left)  # a point on the branch the rewind left
                    self.assertEqual(plain(self.without_the_file()), plain(reader.read(copy.lines()).turns))

    def test_the_opening_block_is_the_same_in_every_read(self):
        """Nearly every session of Claude begins with rows of its own that have no entry. A follower of turns sees another first
        turn, and other numbers, if one kind of read leaves that block out or says something else of it."""
        def listed(turns=None):
            return [(each.id, each.kind, each.source, each.source_harness, each.source_format, each.started_at, each.in_context,
                     len(each.entries)) for each in turns or self.read().turns]

        def opened(compacted, **first):
            source = Stored()
            source.rows += [{**first, 'sessionId': 'old'}, {'type': 'permission-mode', 'permissionMode': 'plan', 'sessionId': 'old'}]
            source.prompt('Go', **HUMAN)
            source.rows[-1]['parentUuid'] = first.get('uuid')
            source.say('m1', text('Yes'))
            begins = len(source.rows)
            if compacted:
                source.compact()
                source.hidden(entries.render_compaction(entries.Summary('So far', True)), isCompactSummary=True)
                source.prompt('On', **HUMAN)
                source.say('m2', text('Done'))
            return source, begins
        own = ({'type': 'mode', 'mode': 'normal'}, {'type': 'queue-operation', 'operation': 'enqueue', 'timestamp': at(0)},
               {'type': 'system', 'subtype': 'informational', 'content': 'Hi', 'uuid': 'hi', 'timestamp': at(0)})
        # The first time, Claude can have only just started.
        for compacted, forked, steps, first in product((False, True), (False, True), ((), (1, 3)), own):
            with self.subTest(compacted=compacted, forked=forked, steps=steps, first=first['type']):
                self.renew()
                source, begins = opened(compacted, **first)
                if forked:  # all its named rows are stored already, for the session it was forked from
                    self.stored(source)
                    self.sync()
                    self.native = str(uuid4())
                    self.path = self.path.with_name(f'{self.native}.jsonl')
                for count in (*steps, len(source.rows)):
                    self.stored(source, end=count)
                    self.sync()
                with patch.object(type(harnesses.load(self.root, 'claude')), 'normalize_incremental', None):
                    direct = listed()
                self.assertEqual(direct[0], ('preamble', 'preamble', 'harness', 'claude', reader.FORMAT, first.get('timestamp'),
                                             not compacted, 0))
                self.assertEqual(listed(), direct)
                # Claude's clean-up leaves what comes from the boundary on. It writes some rows again behind that one, and a row
                # of a kind that adds up stays in front of it. Neither has an ID.
                again, kept = {'type': 'mode', 'mode': 'normal', 'sessionId': 'old'}, {'type': 'data-flow-records', 'sessionId': 'old'}
                for front in ((), (kept,)) if compacted else ():
                    boundary, *rest = source.rows[begins:]
                    left = Stored()
                    left.rows = [*front, boundary, again, *rest]
                    self.stored(left)
                    t._transcripts.clear()
                    self.assertEqual(listed(), direct)
                self.assertEqual(listed(self.without_the_file()), direct)

    def test_a_written_session_has_no_second_opening_block(self):
        """What mv2 wrote can begin with a row that only the screen shows. The writer has told of that block already, under the
        name it has in the new session. Told again by the reader, it was listed twice once the file was gone."""
        source, _ = self.written((
            nt.Turn(id='x:0', kind='preamble', source_harness='codex', started_at=at(0), entries=(said(0, nt.Thinking(text='Hm')),)),
            nt.Turn(id='x:1', kind='prompt', source_harness='codex', started_at=at(1), entries=(
                said(1, nt.Prompt(parts=part('Go'), source='person', started_turn=True), 'user'), said(2, nt.Text(parts=part('Yes')))))))
        self.stored(source)
        kinds = [(each.kind, len(each.entries)) for each in self.read().turns]
        self.assertEqual(kinds, [('preamble', 1), ('prompt', 2)])
        self.assertEqual([(each.kind, len(each.entries)) for each in self.without_the_file()], kinds)

    def test_without_a_file_the_read_says_so_and_stores_nothing(self):
        """An agent that hasn't talked yet has no file, and an old session's can be deleted. Taken for "nothing new", an empty
        conversation was stored, and the read gave no turns instead of saying that there is nothing to read."""
        def recorded(**changes):
            write(self.agent / 'properties.json', {
                'id': self.agent.name, 'name': 'worker', 'harness': 'claude', 'workspace': str(self.work),
                'native_session_id': self.native, 'native_session_home': str(self.storage), **changes})

        def earlier(native):  # `native` was the session before this one, until a /clear
            self.stored(session())
            (self.agent / 'sessions.jsonl').write_text(json.dumps({
                'schema': 1, 'id': str(uuid4()), 'at': at(1), 'harness': 'claude', 'home': str(self.storage), 'launch': 'launch',
                'from': native, 'to': self.native, 'reason': 'clear'}) + '\n')
            return core.info(self.root, self.agent).earlier[0].generation
        for case, prepare, stopped in (
                ('never written, and it runs', recorded, False), ('never written, and it was stopped', recorded, True),
                ('an earlier session', lambda: earlier(str(uuid4())), True),
                ('no known home', lambda: recorded(native_session_home=None), True)):
            with self.subTest(case), patch.object(normalization, '_is_launch_proven_stopped', return_value=stopped):
                self.renew()
                generation = prepare()
                said = []
                for read in (core.turns, normalization.read_normalized):
                    with self.assertRaises(core.Unavailable) as raised:
                        read(self.root, self.agent, limit=5, generation=generation)
                    said.append((str(raised.exception), raised.exception.state))
                self.assertEqual(said[1], said[0])
                self.assertFalse((self.agent / normalized_store.STORE_DIR / 'conversations.json').exists())
        # One that was stored still answers.
        self.renew()
        self.stored(session())
        whole, native, path = plain(self.read().turns), self.native, self.path
        self.native = str(uuid4())
        self.path = path.with_name(f'{self.native}.jsonl')
        generation = earlier(native)
        path.unlink()
        self.assertEqual(plain(self.read(generation=generation).turns), whole)
        # But not for an agent that runs, whose file can come back, nor when nobody knows where the file would be.
        self.renew()
        self.stored(session())
        self.read()
        self.path.unlink()
        for changes, stopped, retry, reads in (
                ({}, False, True, (self.read, self.sync)), ({'native_session_home': None}, True, False, (self.read,))):
            recorded(**changes)
            for read in reads:  # the background sync would give up for good
                with self.subTest(retry=retry), patch.object(normalization, '_is_launch_proven_stopped', return_value=stopped):
                    with self.assertRaises(core.Unavailable) as raised:
                        read()
                    self.assertIs(raised.exception.retry, retry)

    def test_a_wakeup_claude_fired_while_another_turn_replied_is_stored_as_it_reads(self):
        """The /loop command hangs on a fire row Claude stored back inside the turn before it: a run that starts at the
        command must read that row too, or the stored read lost the firing the whole read has (22cf6a98's shape). Stored one
        row a sync, the store keeps the opening turn it was told while the file ended at the fire row: a known limit, pinned
        exactly so that its fix turns this red."""
        s = Stored()
        s.prompt('Go', **HUMAN)
        s.say('m1', text('Working'))
        fire = s.add('system', subtype='scheduled_task_fire', content='Claude resuming /loop wakeup (Dec 30 5:23pm)', isMeta=False,
                     taskId='t9', taskKind='loop', cronKind='loop', prompt='Look', timestamp='2026-12-30T17:23:00Z')
        s.say('m1', text('Still working'), parent='u1')
        s.rows[int(fire[1:])]['parentUuid'] = s.add('system', subtype='turn_duration', durationMs=5)
        s.prompts += 1
        s.add('user', fire, promptId=f'p{s.prompts}', scheduledTaskId='t9', wakeupSource='loop_wakeup', turnOrigin='scheduled',
              message={'role': 'user', 'content': '<command-message>loop</command-message>\n<command-name>/loop</command-name>\n'
                                                  '<command-args>Look</command-args>'})
        s.hidden([{'type': 'text', 'text': '# /loop: Look'}], isMeta=True, turnCompanion=True, wakeupSource='loop_wakeup')
        s.say('m2', text('Looked'))
        self.renew()
        whole, s.rows = s.rows, []
        for stop in range(1, len(whole) + 1):
            s.rows = whole[:stop]
            self.stored(s)
            self.sync(max_rows=1)
        self.same(s)
        direct = plain(reader.read(s.lines()).turns)
        self.assertIn('scheduled_prompt', [entry.kind for turn in reader.read(s.lines()).turns for entry in turn.entries])
        gone = plain(self.without_the_file())
        self.assertEqual(list(gone), ['u0', 'preamble', 'u5'])  # the Limits line's extra empty preamble, once the file is gone
        stray = gone.pop('preamble')
        self.assertEqual((stray['kind'], stray['entries']), ('preamble', []))
        self.assertEqual(gone, direct)

    def test_a_turn_end_stored_before_its_parent_gives_the_opening_turn_its_end(self):
        """The known limit with a turn end: Claude stores it before the reply row it hangs on (2f0f6c0a), and a sync that ends
        there tells its end as the opening turn's. The turn it ends reads unfinished, with the file too. Without the file a
        history with no opening turn lists an extra one between two others, empty and finished at the turn end's time."""
        for opening in (True, False):
            with self.subTest(opening=opening):
                s = Stored()
                if opening:
                    s.add('system', subtype='informational', content='Hi')
                s.prompt('Go', **HUMAN)
                s.say('m1', text('Working'))
                end = s.add('system', subtype='turn_duration', durationMs=5)
                s.say('m1', text('Done'), parent=s.rows[-2]['uuid'])
                s.rows[int(end[1:])]['parentUuid'] = s.rows[-1]['uuid']
                s.prompt('On', **HUMAN)
                s.rows[-1]['parentUuid'] = end
                s.say('m2', text('Yes'))
                self.renew()
                self.stored(s, end=int(end[1:]) + 1)
                self.sync()
                self.stored(s)
                self.sync()
                ends = lambda turns: [(turn.id, len(turn.entries), turn.started_at, turn.ended_at, turn.end_state) for turn in turns]
                with patch.object(type(harnesses.load(self.root, 'claude')), 'normalize_incremental', None):
                    direct = ends(self.read().turns)
                ended, first = s.rows[int(end[1:])]['timestamp'], 'u1' if opening else 'u0'
                self.assertIn((first, ended, 'finished'), [(turn[0], *turn[3:]) for turn in direct])
                taken = ('preamble', 0, ended, ended, 'finished')
                limit = [(*turn[:3], None, None) if turn[0] == first else taken if turn[0] == 'preamble' else turn for turn in direct]
                self.assertEqual(ends(self.read().turns), limit)
                if not opening:
                    limit.insert(1, taken)
                self.assertEqual(ends(self.without_the_file()), limit)  # every turn, the extra one too

    def test_an_attachment_stored_before_its_parent_stands_in_the_opening_turn(self):
        """The known limit with an attachment, its likely real form: Claude stores one up to hundreds of rows before the row it
        hangs on (a707ccb7). A sync that ends between them reads it as the opening turn's: that turn takes its time, with the
        file too, and without the file its entry stands there, once, and not in its own turn."""
        for opening in (True, False):
            with self.subTest(opening=opening):
                s = Stored()
                if opening:
                    s.add('system', subtype='informational', content='Hi')
                s.prompt('Go', **HUMAN)
                s.say('m1', text('Working'))
                late = s.add('attachment', attachment={'type': 'date_change', 'newDate': '2026-12-31'})
                s.say('m1', text('Done'), parent=s.rows[-2]['uuid'])
                s.rows[int(late[1:])]['parentUuid'] = s.rows[-1]['uuid']
                s.prompt('On', **HUMAN)
                s.rows[-1]['parentUuid'] = late
                s.say('m2', text('Yes'))
                self.renew()
                self.stored(s, end=int(late[1:]) + 1)
                self.sync()
                self.stored(s)
                self.sync()
                listed = lambda turns: [(turn.id, [entry.kind for entry in turn.entries], turn.started_at) for turn in turns]
                with patch.object(type(harnesses.load(self.root, 'claude')), 'normalize_incremental', None):
                    direct = listed(self.read().turns)
                first, at = 'u1' if opening else 'u0', s.rows[int(late[1:])]['timestamp']
                mine = [turn for turn in direct if turn[0] == first][0]
                self.assertIn('session_context', mine[1])
                moved = [('preamble', kinds, at) if opening and name == 'preamble' else (name, kinds, started)
                         for name, kinds, started in direct]
                self.assertEqual(listed(self.read().turns), moved)
                without = [kind for kind in mine[1] if kind != 'session_context']
                gone = [(first, without, mine[2]) if turn[0] == first else
                        ('preamble', ['session_context'], at) if turn[0] == 'preamble' else turn for turn in moved]
                if not opening:
                    gone.insert(1, ('preamble', ['session_context'], None))
                read = listed(self.without_the_file())  # the extra preamble's own time is no part of the limit
                self.assertEqual([(name, kinds, None if name == 'preamble' and not opening else started) for name, kinds, started in read], gone)

    def late_command(self):
        """0787ab35's form: a local command's turn, its caveat its one entry, then an attachment Claude stored two rows before the
        prompt it hangs on. One sync ends at the attachment, then the rest. The turns of the direct read and the stored one."""
        s = Stored()
        s.add('system', subtype='informational', content='Hi')
        s.prompt('Go', **HUMAN)
        s.say('m1', text('Yes'))
        caveat = s.prompt(entries.CAVEAT.render(), isMeta=True)
        late = s.add('attachment', attachment={'type': 'date_change', 'newDate': '2026-12-31'})
        s.rows.append({'type': 'last-prompt', 'sessionId': 'old'})
        s.rows[int(late[1:])]['parentUuid'] = s.prompt('On', **HUMAN)
        s.rows[-1]['parentUuid'] = caveat
        s.add('attachment', attachment={'type': 'date_change', 'newDate': '2027-01-01'})
        s.rows[-1]['parentUuid'] = late  # as Claude chains the attachments of a prompt, the reply under the last
        s.say('m2', text('Done'))
        self.renew()
        self.stored(s, end=int(late[1:]) + 1)
        self.sync()
        self.stored(s)
        self.sync()
        with patch.object(type(harnesses.load(self.root, 'claude')), 'normalize_incremental', None):
            direct = self.read().turns
        return caveat, late, direct, self.read().turns

    def test_a_command_turn_before_a_late_attachment_is_lost_without_the_file(self):
        """The known limit's worst real form (0787ab35): a sync that ends at the attachment puts the command turn off the history
        it reads. With the file the stored read lists that turn with no entry; without the file it leaves the turn out."""
        listed = lambda turns: [(turn.id, turn.kind, [entry.kind for entry in turn.entries]) for turn in turns]
        caveat, _, *reads = self.late_command()
        direct, stored, gone = map(listed, (*reads, self.without_the_file()))
        self.assertIn((caveat, 'command', ['session_context']), direct)
        self.assertEqual(stored, [(caveat, 'command', []) if turn[0] == caveat else turn for turn in direct])
        self.assertNotIn(caveat, [turn[0] for turn in gone])

    def test_a_late_attachments_native_differs_with_the_file(self):
        """The known limit's with-file difference in an entry (0787ab35): the stored entry was read without the row it follows,
        and its native doesn't name that row. Nothing else of the entry differs."""
        caveat, late, direct, stored = self.late_command()
        direct, stored = (next(entry for turn in turns for entry in turn.entries if entry.ref == late) for turns in (direct, stored))
        self.assertEqual(json.loads(direct.native.data), {**json.loads(stored.native.data), 'after': caveat})
        self.assertNotIn('after', json.loads(stored.native.data))
        self.assertEqual(replace(stored, native=None), replace(direct, native=None))

    def test_a_fire_row_stored_before_its_parent_moves_the_opening_turns_time(self):
        """The known limit's other form: where the file opens with a row of its own, a sync that ends at such a fire row tells the
        opening turn again, with the fire row's time, and the stored read keeps that time, with the file too."""
        s = Stored()
        s.add('system', subtype='informational', content='Hi')
        s.prompt('Go', **HUMAN)
        s.say('m1', text('Working'))
        fire = s.add('system', subtype='scheduled_task_fire', content='Claude resuming /loop wakeup (Dec 30 5:23pm)', isMeta=False,
                     taskId='t9', taskKind='loop', cronKind='loop', prompt='Look', timestamp='2026-12-30T17:23:00Z')
        s.say('m1', text('Still working'), parent='u2')
        s.rows[int(fire[1:])]['parentUuid'] = s.add('system', subtype='turn_duration', durationMs=5)
        self.renew()
        for stop in range(1, len(s.rows) + 1):
            self.stored(s, end=stop)
            self.sync(max_rows=1)
        with patch.object(type(harnesses.load(self.root, 'claude')), 'normalize_incremental', None):
            direct = self.read().turns
        stored = self.read().turns
        self.assertEqual([turn.id for turn in stored], [turn.id for turn in direct])
        self.assertEqual((direct[0].id, direct[0].started_at), ('preamble', s.rows[0]['timestamp']))
        self.assertEqual(stored[0].started_at, '2026-12-30T17:23:00Z')

    def test_each_row_says_where_it_stands_from_itself_and_the_rows_before_it(self):
        """A read at an earlier point without the file has only these fields: one the reader doesn't tell is gone with the file."""
        s = Stored()
        s.prompt('One', **HUMAN)
        s.say('m1', text('Said'))
        s.say('m1', text('more'))  # the second block of one reply
        s.prompt('Two', **HUMAN)
        boundary = f'u{len(s.rows)}'
        s.add('system', subtype='compact_boundary', parentUuid=None, logicalParentUuid='u3', compactMetadata={
            'trigger': 'manual', 'preTokens': 9, 'messagesSummarized': 1,
            'preservedMessages': {'anchorUuid': boundary, 'uuids': ['u0', 'u1', 'u2']}})
        s.attach('date', 'Today')
        s.add('user', isCompactSummary=True, message={'role': 'user', 'content': 'This session continues.'})
        s.prompt('Three', **HUMAN)
        s.say('m2', text('Done'))
        s.prompt('/compact')  # typed, then answered by an automatic compaction (u10)
        s.add('system', subtype='compact_boundary', parentUuid=None, logicalParentUuid='u12',  # a row Claude stores later
              compactMetadata={'trigger': 'auto', 'preTokens': 9})
        s.add('user', isCompactSummary=True, message={'role': 'user', 'content': 'This session continues.'})
        s.prompt('Four', **HUMAN)
        s.say('m3', call('c1'))
        s.say('m4', call('c1'), parent='u12')  # the same ID again, on another branch: the walk takes the call above the result
        s.add('user', parent='u13', message={'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c1', 'content': 'ok'}]})
        s.compact()  # Claude's own, keeping the result and not its call (in a plugin's install such a result has no record to link it)
        s.rows[-1]['compactMetadata']['preservedMessages'] = {'uuids': ['u15'], 'anchorUuid': None}
        s.rows[-1]['logicalParentUuid'] = 'u15'
        s.hidden(entries.render_compaction(entries.Summary('It went on', True)), isCompactSummary=True)
        s.say('m5', call('c2'))  # parallel calls: Claude writes each in a row of its own, so the first one's result hangs on
        s.say('m5', call('c3'))  # the second's row, whose call it doesn't answer
        s.add('user', message={'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c2', 'content': 'ok'}]})
        s.add('user', message={'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c3', 'content': 'ok'}]})
        s.add('user', parent='u23', message={'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c9', 'content': 'ok'}]})
        s.say('m6', call('c9'), parent='u21')  # u23: its call, stored after it; a later row says nothing of an earlier one's line
        told, real = {}, incremental.normalize

        def spy(*args, **kwargs):
            result = real(*args, **kwargs)
            told.update({record.native_row: record.line for record in result.rows})
            return result
        for step, rows in ((1, 2), (100, None)):  # the same however the rows come in
            with self.subTest(step=step, batch=rows), patch.object(incremental, 'normalize', spy):
                self.renew()
                told.clear()
                whole, source = s.rows, Stored()
                for stop in range(step, len(whole) + step, step):
                    source.rows = whole[:stop]
                    if source.rows[-1].get('subtype') != 'compact_boundary':  # Claude writes what follows it at once
                        self.stored(source)
                        self.sync(max_rows=rows)
                self.assertEqual({line['version'] for line in told.values()}, {incremental.LINE})
                self.assertEqual((told['u2']['link'], told['u2']['reply'], told['u1']['reply'], told['u0']['reply']), ('u1', 'u1', 'u1', None))
                self.assertEqual({name: told[boundary][name] for name in ('link', 'kept', 'kept_first', 'from_here', 'typed', 'replaced')},
                                 {'link': 'u3', 'kept': ['u0', 'u1', 'u2'], 'kept_first': True, 'from_here': True, 'typed': None,
                                  'replaced': ['u3']})
                self.assertEqual((told['u6'].get('summary_of'), told['u5'].get('summary_of'), 'kept' in told['u3']), (boundary, None, False))
                self.assertEqual((told['u10']['typed'], told['u10']['link'], told['u11']['summary_of']), ('u9', 'u12', 'u10'))
                self.assertEqual((told['u15'].get('call_rows'), 'call_rows' in told['u13']), (['u13'], False))
                self.assertEqual([told[ref].get('call_rows') for ref in ('u20', 'u21', 'u22')], [['u18'], ['u19'], None])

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

    def test_a_fired_wakeup_is_one_wherever_a_sync_stops(self):
        """Claude stores a /loop wake-up whose prompt is the /loop command as the row that says it fired, the command, and
        its hidden prompt: a sync that stopped before that prompt lost the scheduled prompt from the store for good."""
        source = Stored()
        source.prompt('Look every minute', **HUMAN)
        wake(source, 'm1', 'w1')
        source.say('m2', text('Waiting'))
        source.add('system', subtype='turn_duration', durationMs=5)
        fire = source.add('system', subtype='scheduled_task_fire', content='Claude resuming /loop wakeup (Dec 30 5:23pm)',
                          isMeta=False, taskId='t9', taskKind='loop', cronKind='loop', prompt='/loop Look')
        source.rows.append({'type': 'file-history-snapshot', 'messageId': 'f1', 'snapshot': {}})  # a row with no name
        source.prompts += 1
        source.add('user', fire, promptId=f'p{source.prompts}', scheduledTaskId='t9', wakeupSource='loop_wakeup',
                   turnOrigin='scheduled', message={'role': 'user', 'content': '<command-message>loop</command-message>\n'
                                                    '<command-name>/loop</command-name>\n<command-args>Look</command-args>'})
        source.hidden([{'type': 'text', 'text': '# /loop: Look'}], isMeta=True, turnCompanion=True, wakeupSource='loop_wakeup')
        source.say('m3', text('Looked'))
        whole = source.rows
        fired = [entry.body for turn in reader.read(source.lines()).turns for entry in turn.entries
                 if isinstance(entry.body, nt.ScheduledPrompt)]
        self.assertEqual(len(fired), 1)
        for cut in range(1, len(whole)):
            with self.subTest(cut=cut):
                self.renew()
                source.rows = whole[:cut]
                self.stored(source)
                self.sync()
                source.rows = whole
                self.stored(source)
                t._transcripts.clear()
                self.sync()
                self.same(source)

    def test_a_turn_that_got_no_reply_is_told_to_the_store_wherever_a_sync_stops(self):
        """Claude's "No response requested." places no entry, so the store never heard of it; and after a command, whose
        output it hangs on, it went to the turn before the command. It belongs to the turn its row hangs in, and the store
        has it as the direct read does: stored whole, in slices cut before and after it, and read without the file."""
        source = Stored()
        source.prompt('One', **HUMAN)
        source.say('m1', text('Done one'))
        source.add('system', subtype='turn_duration', durationMs=5)
        source.hidden(entries.CAVEAT.render(), isMeta=True)
        source.hidden(entries.render_command(entries.Command('model')))
        source.hidden(entries.render_command_output(entries.CommandOutput('Set model')))
        source.say('mx', text(entries.NO_RESPONSE))
        source.rows[-1]['message']['model'] = '<synthetic>'
        source.prompt('Two', **HUMAN)
        source.say('m2', text('Done two'))
        whole = source.rows
        direct = reader.read(source.lines())
        self.assertEqual([sorted(writer.kept(turn.native)) for turn in direct.turns], [['ended'], ['unanswered'], []])
        for cut in range(1, len(whole) + 1):
            with self.subTest(cut=cut):
                self.renew()
                source.rows = whole[:cut]
                self.stored(source)
                self.sync()
                source.rows = whole
                self.stored(source)
                t._transcripts.clear()
                self.sync()
                self.same(source)
        with patch.object(normalization, '_is_launch_proven_stopped', return_value=True):
            self.path.unlink()
            t._transcripts.clear()
            self.same(source)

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
        log = next(self.agent.glob(f'{normalized_store.STORE_DIR}/**/log.jsonl')).read_text().splitlines()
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
            source.say('m3', text('Nothing'))  # answered: a firing under an unanswered prompt would join its turn
            yield
            source.add('system', subtype='scheduled_task_fire', taskKind='loop', cronKind='loop', prompt='Look')
            source.hidden('Look', isMeta=True, scheduledTaskId='timer-1', wakeupSource='schedule_wakeup')

        def stopped_later(source):
            source.prompt('Build', **HUMAN)
            wake(source, 'm1', 'w')
            boundary = compacted(source)
            yield
            yield boundary
            source.rows.append({'type': 'cost-state', 'sessionId': 'old', 'totalCostUSD': 1})
            yield
            source.prompt('And test', **HUMAN)
            source.rows[-1]['parentUuid'] = source.rows[-3]['uuid']
            yield
            wake(source, 'm2', 'w2')  # not in place of the first, which ended with the Claude that asked for it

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
                (twice, ['prompt', 'command', 'prompt', 'prompt'], ['w']), (before_any_prompt, ['command', 'preamble', 'prompt'], []),
                (a_turn_later, ['prompt'] * 5, ['w2']), (stopped_later, ['prompt'] * 3, []), (on_branches, ['prompt'] * 3, [])):
            for batch in (None, 1):
                with self.subTest(story=story.__name__, batch=batch):
                    self.renew()
                    source, begins = Stored(), 0
                    for boundary in story(source):
                        begins = next((n for n, row in enumerate(source.rows) if boundary and row.get('uuid') == boundary), begins)
                        self.stored(source, begins)
                        t._transcripts.clear()
                        self.sync(max_rows=batch)
                    source.say('m8', text('Done'))  # what the story's last prompt asked is answered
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
        turn, scheduled = self.read().turns  # the firing is a turn of its own
        self.assertEqual([entry.kind for entry in turn.entries], ['prompt', 'tool_call', 'tool_result', 'compaction', 'text'])
        self.assertEqual([entry.kind for entry in scheduled.entries], ['scheduled_prompt'])
        self.assertIsNone(scheduled.entries[-1].body.schedule_id)  # nothing pending was known

    def test_what_mv2_delivered_right_after_an_interruption_is_a_prompt(self):
        """After Esc, Claude stores mv2's message as one from an unnamed session. Read as an agent's, the person's own words
        reach another harness's model as a task from an unknown agent. Only the ID says that mv2 sent it."""
        source, peer = Stored(), {'kind': 'peer', 'from': 'unknown', 'verifiedPeerPid': 1}
        marks = {'isMeta': True, 'promptSource': 'system', 'turnOrigin': 'peer'}
        source.prompt('Start', **HUMAN)
        source.result('a', 'A', source.say('m1', call('a', x=1)))
        source.add('attachment', attachment={'type': 'queued_command', 'prompt': 'Faster', 'origin': {**peer, 'msg_id': 'sent-1'}})
        source.hidden('[Request interrupted by user]')
        source.prompt('Look again', origin={**peer, 'msg_id': 'sent-2'}, **marks)
        source.say('m2', text('Yes'))
        source.prompt('Hello', origin={**peer, 'msg_id': 'not-ours'}, **marks)
        source.say('m3', text('Hi'))  # answered apart: with no reply between, the two would be one turn
        source.prompt('Damaged', origin={**peer, 'msg_id': ['sent-2']}, **marks)
        self.stored(source)
        direct = patch.object(normalized_store, 'read_stored', normalization._read_direct)
        with patch.object(normalization, '_delivered_ids', return_value=frozenset(('sent-1', 'sent-2'))):
            found = [self.read().turns]
            with direct:
                found.append(self.read().turns)
        for turns in found:
            self.assertEqual([(turn.source, [(entry.kind, getattr(entry.body, 'source', None)) for entry in turn.entries
                                             if entry.kind in ('prompt', 'agent_message')]) for turn in turns], [
                ('person', [('prompt', 'person'), ('prompt', 'mv2')]), ('mv2', [('prompt', 'mv2')]),
                *[('agent', [('agent_message', None)])] * 2])

    def test_what_mv2_delivered_in_claudes_own_frame_is_a_prompt(self):
        """Claude 2.1.280 to 2.1.310 stored a message that came by its peer channel in its own words, "Another Claude session
        sent a message", also when mv2 had sent it. The turn said mv2 and its entry an unknown agent's message."""
        source, peer = Stored(), {'kind': 'peer', 'from': 'unknown', 'verifiedPeerPid': 1}
        marks = {'isMeta': True, 'promptSource': 'system', 'turnOrigin': 'peer'}
        framed = lambda body, **busy: entries.AROUND['other_session'].render(body=body, **busy)
        source.version = '2.1.310'
        source.prompt(framed('Message from lead:\nLook here'), origin={**peer, 'msg_id': 'sent-3'}, **marks)
        source.say('m1', text('Looked'))
        source.prompt(framed('Message from lead:\nAnd there', busy=True), origin={**peer, 'msg_id': 'sent-4'}, **marks)
        source.say('m2', text('There'))
        source.prompt(framed('Hello from a probe'), origin={**peer, 'msg_id': 'not-ours'}, **marks)
        source.say('m3', text('Hi'))
        self.stored(source)
        direct = patch.object(normalized_store, 'read_stored', normalization._read_direct)
        with patch.object(normalization, '_delivered_ids', return_value=frozenset(('sent-3', 'sent-4'))):
            found = [self.read()]
            with direct:
                found.append(self.read())
        for read in found:
            said = [(turn.source, [(entry.kind, getattr(entry.body, 'source', None), media.to_texts(
                entry.body.parts if entry.kind == 'prompt' else entry.body.content, None)) for entry in turn.entries
                if entry.kind in ('prompt', 'agent_message')]) for turn in read.turns]
            self.assertEqual(said, [
                ('mv2', [('prompt', 'mv2', ['Message from lead:\nLook here'])]),
                ('mv2', [('prompt', 'mv2', ['Message from lead:\nAnd there'])]),
                ('agent', [('agent_message', None, ['Hello from a probe'])])])
            # Written back as Claude's own, the model is given Claude's words around each message again.
            given = lambda made: [row['message']['content'] for row in made if row['type'] == 'user']
            self.assertEqual(given(writer.write(read, cwd='/new')[0]), given(source.rows))

    def test_what_mv2_delivered_with_an_envelope_in_claudes_words_stays_a_message(self):
        """Only Claude's bare words come off a message mv2 delivered. An envelope inside them is what the sender wrote, and
        unwrapping it as well would drop the sender's own frame."""
        source, peer = Stored(), {'kind': 'peer', 'from': 'unknown', 'verifiedPeerPid': 1}
        marks = {'isMeta': True, 'promptSource': 'system', 'turnOrigin': 'peer'}
        source.version = '2.1.310'
        source.prompt(entries.render_message(entries.AgentMessage('Message from lead:\nLook here', 'other_session',
                                                                  sender='lead', values={'around': 'other_session'})),
                      origin={**peer, 'msg_id': 'sent-5'}, **marks)
        source.say('m1', text('Looked'))
        self.stored(source)
        direct = patch.object(normalized_store, 'read_stored', normalization._read_direct)
        with patch.object(normalization, '_delivered_ids', return_value=frozenset(('sent-5',))):
            found = [self.read()]
            with direct:
                found.append(self.read())
        for read in found:
            said = [(turn.source, [(entry.kind, getattr(entry.body, 'sender', None), media.to_texts(
                entry.body.parts if entry.kind == 'prompt' else entry.body.content, None))
                for entry in turn.entries if entry.kind in ('prompt', 'agent_message')])
                    for turn in read.turns]
            self.assertEqual(said, [('mv2', [('agent_message', 'lead', ['Message from lead:\nLook here'])])])
            given = lambda made: [row['message']['content'] for row in made if row['type'] == 'user']
            self.assertEqual(given(writer.write(read, cwd='/new')[0]), given(source.rows))

    def test_a_wakeup_does_not_live_through_a_restart(self):
        """The next wake-up would be told as replacing one that was long gone. Claude's last row before a restart has no name, and
        a sync mostly ends with it, so it is easily missed later."""
        def stopped(source):
            source.rows.append({'type': 'cost-state', 'sessionId': 'old', 'totalCostUSD': 1})

        def updated(source):
            source.version = '2.1.346'

        def unfinished(source):
            source.prompt(entries.render_notice(entries.TaskNotice('b1', 'unfinished_at_restart', 'shell', 'make')),
                          origin={'kind': 'task-notification'})

        def launched(source):
            path = self.agent / 'launches' / 'second' / 'request.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({'started_at': at(len(source.rows))}))

        def older(source):  # one row of an older Claude, and then the newer one goes on
            source.version = '2.1.9'
            source.say('old', text('Late'))
            source.version = '2.1.340'

        for restart, replaced in ((None, 'w'), (older, 'w'), (stopped, None), (updated, None), (unfinished, None), (launched, None)):
            for batch in (None, 1):
                with self.subTest(restart=restart and restart.__name__, batch=batch):
                    self.renew()
                    source = Versioned('2.1.340')
                    source.prompt('Go', **HUMAN)
                    wake(source, 'm1', 'w')
                    steps = [restart, lambda s: s.prompt('On', **HUMAN), lambda s: wake(s, 'm2', 'w2'), lambda s: s.say('m3', text('Done'))]
                    for step in filter(None, steps):
                        self.stored(source)
                        t._transcripts.clear()
                        self.sync(max_rows=batch)
                        step(source)
                    self.stored(source)
                    self.sync(max_rows=batch)
                    found = self.read().turns
                    self.assertEqual([entry.body.arguments.replaces for turn in found for entry in turn.entries
                                      if entry.kind == 'tool_call'], [None, replaced])
                    times = normalization._launch_times(self.agent)
                    self.assertEqual(plain(found), plain(reader.read(source.lines(), launches=times).turns))

    def test_a_copy_of_a_conversation_stores_what_it_copied_as_its_own(self):
        """Claude copies the rows since the last compaction under their names when it forks, and the copy can start inside a
        turn whose prompt it doesn't have. Each session stores them as its own and reads them as its file gives them, with the
        same turn IDs and entry refs as its direct read, and the original isn't changed by the copy."""
        source = Stored()
        source.prompt('Start', **HUMAN)
        source.say('m1', text('Working'))
        source.compact()
        source.add('user', message={'role': 'user', 'content': 'What happened'})
        added = skill(source, 'a', source.say('m2', call('a', 'Skill', skill='tidy')))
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
        self.assertEqual(len(read_json(self.agent / normalized_store.STORE_DIR / 'conversations.json')['conversations']), 2)
        logs = [path.read_text().splitlines() for path in self.agent.glob(f'{normalized_store.STORE_DIR}/**/log.jsonl')]
        self.assertEqual([sum(f'"caused_by_row":"{added}"' in line for line in log) for log in logs], [1, 1])  # once each
        self.assertFalse([line for log in logs for line in log if '"unanswered":false' in line])  # a read finds out which calls are answered

    def test_a_fork_stored_in_any_order_reads_as_its_own_file(self):
        """A conversation and its fork are stored in turns, a few rows at a time, and each row is told by the one that comes to
        it first. Where that depended on anything but the row, one of them missed a result, had it twice, or kept a call or a
        result as it was before a later row changed it."""
        def left(source, asked):
            source.prompt('Typed and left', **HUMAN)
            source.say('m2', text('Done'), parent=source.result('a', 'A', asked))

        def typed(source, asked):
            kept = source.prompt('Typed', **HUMAN)
            source.result('a', 'A', asked)
            source.say('m2', text('Done'), parent=kept)

        def between(source, asked):
            first = source.result('a', 'A', source.say('m1', call('b', x=2), parent=asked))
            source.prompt('Typed and left', **HUMAN)
            source.say('m2', text('Done'), parent=source.result('b', 'B', first))

        def together(source, asked):
            both = source.result('a', 'A', source.say('m1', call('b', 'Skill', skill='tidy'), parent=asked))
            source.rows[-1]['message']['content'].append({'type': 'tool_result', 'tool_use_id': 'b', 'content': 'Launching skill: tidy'})
            source.hidden([text('How it is done')], isMeta=True, sourceToolUseID='b', turnCompanion=True, parentUuid=both)

        def changed(source, asked):
            made = source.say('m1', call('b', 'Edit', file_path='/work/b', old_string='', new_string='x'), parent=asked)
            source.say('m1', call('c', 'Skill', skill='tidy'))
            source.result('b', 'File created successfully at: /work/b', made, {
                'type': 'create', 'filePath': '/work/b', 'content': 'x', 'structuredPatch': [], 'originalFile': None})
            skill(source, 'c', source.rows[-2]['uuid'])

        def early(source, asked):  # its row is stored before that of its call
            source.result('a', 'A', asked)
            source.result('b', 'B', f'u{len(source.rows) + 1}')
            source.say('m2', call('b', x=2), parent=asked)
        for shape in (left, typed, between, together, changed, early):
            source = Stored()
            source.prompt('Start', **HUMAN)
            shape(source, source.say('m1', call('a', x=1)))
            whole = source.rows
            copied = [whole[i] for i in sorted(t.walk([t.entry(0, line) for line in source.lines()]).rows)]
            # One of them up to a row from the call on, then the other up to such a row. Then each is read, which stores the rest.
            for first, second in ((whole, copied), (copied, whole)):
                for rows in product(range(2, len(first)), range(2, len(second) + 1)):
                    with self.subTest(shape.__name__, fork_first=first is copied, rows=rows):
                        self.renew()
                        sessions = [(self.native, self.path, first)]
                        sessions.append((native := str(uuid4()), self.path.with_name(f'{native}.jsonl'), second))
                        for (self.native, self.path, source.rows), count in zip(sessions, rows):
                            self.stored(source)
                            self.sync(max_rows=count, max_batches=1)
                        for self.native, self.path, source.rows in sessions:
                            self.stored(source)
                            self.same(source)
                        self.assertEqual(plain(self.without_the_file()), plain(reader.read(source.lines()).turns))

    def test_a_row_that_a_fork_left_out_keeps_its_place(self):
        """Claude's forks copy all that is in context today. If one leaves a row out and is stored first, the original tells of
        shared rows on both sides of its own. Once its file is gone, only the order that the reader gave says which came first."""
        source = Stored()
        source.prompt('Start', **HUMAN)
        source.say('m1', text('One'))
        only = source.say('m2', text('Two'))
        source.say('m3', text('Three'))
        original, whole = (self.native, self.path), source.rows
        self.native = str(uuid4())
        self.path = self.path.with_name(f'{self.native}.jsonl')
        source.rows = [{**row, 'parentUuid': 'u1'} if row['parentUuid'] == only else row for row in whole if row['uuid'] != only]
        self.stored(source)
        self.same(source)
        (self.native, self.path), source.rows = original, whole
        self.stored(source)
        self.sync()
        self.assertEqual(plain(self.without_the_file()), plain(reader.read(source.lines()).turns))

    def test_a_call_that_a_copy_stored_itself_is_answered_by_a_row_it_shares(self):
        """A copy is stored in slices, and the original can be stored past one of them in between. Then the copy has a call of
        its own whose result is the original's, and the call would stay unanswered for good."""
        source = Stored()
        source.prompt('Start', **HUMAN)
        source.say('m1', text('Working'))
        self.stored(source)
        self.same(source)
        source.result('a', 'A', source.say('m2', call('a', x=1)))
        source.say('m3', text('Done'))
        original, copy = [(native, self.path.with_name(f'{native}.jsonl')) for native in (self.native, str(uuid4()))]
        for (self.native, self.path), slices in ((copy, 1), (original, None), (copy, None)):
            self.stored(source)
            self.sync(max_rows=3, max_batches=slices)
            if slices is None:
                self.same(source)

    def test_a_written_session_goes_on_in_the_conversation_it_is_from(self):
        """What Claude has no form for is lost for good when the written rows are read back: the other harness's sealed
        reasoning, and how it stored a call. New rows and a rewind into the written part have to find the entries."""
        sealed = nt.OpaquePayload(format='codex-reasoning', data=b'sealed', harness='codex')
        talk = ((said(0, nt.SessionContext(kind='environment', text='Elsewhere'), 'harness'),
                 said(1, nt.Prompt(parts=part('Build'), source='person', started_turn=True), 'user'),
                 said(2, nt.Thinking(opaque=sealed, redacted=True)),
                 said(3, nt.ToolCall(call_id='c', arguments=nt.ShellArgs(command='make'))),
                 said(4, nt.ToolResult(call_id='c', content=part('built'), detail=nt.ShellDetail(
                     state='completed', exit_code=0)), 'harness'),
                 said(5, nt.Text(parts=part('Built')))),
                (said(6, nt.Prompt(parts=part('Test'), source='mv2', started_turn=True), 'user'), said(7, nt.Text(parts=part('Tested')))),
                (said(8, nt.UserCommand(name='cost', model_saw=True), 'user'),))
        turns = tuple(nt.Turn(id=f'x:{number}', kind=kind, source='person', source_harness='codex', started_at=turn[0].at,
                              ended_at=end, end_state=end and 'finished', model='gpt-6', entries=turn)
                      for number, turn, end, kind in zip((1, 6, 8), talk, (at(5), None, None), ('prompt', 'prompt', 'command')))

        source, made = self.written(turns)
        self.assertEqual(made.written.rows[-1].native_row, made.written.through)
        self.assertEqual({link.native_row for link in made.written.rows}, {row['uuid'] for row in source.rows})

        def stored():
            self.stored(source)
            return [[(entry.kind, replace(entry, cursor=None, in_context=True)) for entry in turn.entries] for turn in self.read().turns]
        whole = [[(entry.kind, entry) for entry in turn] for turn in talk]
        self.assertEqual(stored(), whole)
        # What the command said comes late, and then a reply. The command stays as the other harness stored it.
        source.hidden(entries.render_command_output(entries.CommandOutput('Total: 1')))
        source.rows[-1] |= {name: source.rows[-2][was] for name, was in (('parentUuid', 'uuid'), ('promptId', 'promptId'))}
        source.say('m0', text('Right'), parent=source.rows[-1]['uuid'])
        whole[1].append(stored()[1][-1])
        source.prompt('More', **HUMAN)
        source.rows[-1]['parentUuid'] = source.rows[-2]['uuid']
        source.say('m1', text('More done'))
        self.assertEqual([[kind for kind, _ in turn] for turn in stored()[3:]], [['prompt', 'text']])
        self.assertEqual(stored()[:3], whole)
        # Claude's reply went on in the second turn, so that turn has its model now; the others keep the other harness's.
        self.assertEqual([(turn.source_harness, turn.model, turn.ended_at, turn.end_state) for turn in self.read().turns], [
            ('codex', 'gpt-6', at(5), 'finished'), ('codex', 'claude-haiku-5-5', None, 'finished'),
            ('codex', 'gpt-6', at(len(source.rows) - 4), 'finished'), ('claude', 'claude-haiku-5-5', None, None)])
        test = next(row for row in source.rows if row['type'] == 'user' and 'Test' in json.dumps(row['message']))
        source.prompt('Test more', **HUMAN)
        source.rows[-1]['parentUuid'] = test['parentUuid']
        found = stored()
        self.assertEqual((found[0], [kind for kind, _ in found[1]], len(found)), (whole[0], ['prompt'], 2))

    def test_a_reply_after_the_written_part_tells_the_written_turn_its_model_and_usage(self):
        """A reply of Claude's after the written part can go on in a turn mv2 wrote, as when the conversation goes on from a
        turn that had no end. The direct read then gives the turn that reply's model and effort, and the usage of the turn's
        rows: the written replies' and the new one's. The written session's own stored read said only the end. A converted
        turn WITH its reply from the other harness, that Claude then goes on in, reads Claude's model and the new reply's
        usage alone, as the file does; the converted reply keeps its own model and usage on its entry."""
        claude = Stored()
        claude.prompt('Build', **HUMAN)
        claude.say('m1', text('Built'))
        source_usage = nt.TokenUsage(input_tokens=100, output_tokens=10)

        def converted(harness, source='person'):
            reply = replace(said(1, nt.Text(parts=part('Built'))), model='gpt-6', effort='medium', usage=source_usage)
            talk = (said(0, nt.Prompt(parts=part('Build'), source=source, started_turn=True), 'user'), reply)
            return (nt.Turn(id='x:0', kind='prompt', source=source, source_harness=harness, started_at=at(0), model='gpt-6',
                            effort='medium', usage=source_usage, entries=talk),)
        # mv2's message is read back as the person's where no delivery names it: what opened the turn must stay mv2's.
        sources = {'codex': converted('codex'), 'agy': converted('agy'), 'codex from mv2': converted('codex', 'mv2'),
                   'claude': reader.read(claude.lines()).turns}

        def facts(turns):
            turn, = counted(turns)  # the one turn, which the reply goes on in
            return turn.model, turn.effort, turn.usage, turn.source_harness

        def opener(turns):
            turn, = counted(turns)
            return turn.kind, turn.source, turn.source_harness, turn.source_format, turn.started_at

        def reply_entry(turns):
            turn, = counted(turns)
            return next((entry.model, entry.effort, entry.usage) for entry in turn.entries if entry.kind == 'text')

        for harness, turns in sources.items():
            with self.subTest(source=harness):
                self.renew()
                source, _ = self.written(turns)
                self.stored(source)
                self.assertEqual(facts(self.read().turns)[3], harness.split()[0])
                opened = opener(self.read().turns)
                source.say('m0', text('And more'), parent=source.rows[-1]['uuid'])  # Claude goes on in the written turn
                told, made = [], incremental.NormalizedTurnMeta
                with patch.object(incremental, 'NormalizedTurnMeta', lambda **meta: told.append(meta) or made(**meta)):
                    self.stored(source)
                    stored = self.read().turns
                # The store keeps a written turn's opening anyway; the reader doesn't tell it to change it either.
                self.assertTrue(told)
                self.assertFalse([meta for meta in told if meta.get('id') != 'preamble' and set(meta) & {
                    'kind', 'source', 'started_at', 'source_harness', 'source_format'}])
                whole = facts(reader.read(source.lines()).turns)
                self.assertEqual(whole[:2], ('claude-haiku-5-5', 'high'))
                # Claude's own written reply kept its usage, so the turn has both replies'; another harness's had none here.
                self.assertEqual(whole[2].output_tokens, 6 if harness == 'claude' else 3)
                self.assertEqual(facts(stored)[:3], whole[:3])
                self.assertEqual(facts(stored)[3], harness.split()[0])  # what opened the turn stays as written
                if harness != 'claude':  # the other harness's reply keeps its own facts on its entry
                    self.assertEqual(reply_entry(stored), ('gpt-6', 'medium', source_usage))
                self.assertEqual(opener(stored), opened)  # what opened the turn: its kind, source, format and start
                gone = self.without_the_file()
                self.assertEqual(facts(gone)[:3], whole[:3])
                self.assertEqual(opener(gone), opened)
                if harness != 'claude':
                    self.assertEqual(reply_entry(gone), ('gpt-6', 'medium', source_usage))

    def test_a_turn_claude_answered_two_prompts_in_stays_one_in_a_written_session(self):
        """The stored read of a written session takes each row's turn from Claude's labels of the written file. Without
        the turnPosition Claude gives such a pair, the stored read and the direct one split the turn alike."""
        source, queued = Stored(), {**HUMAN, 'promptSource': 'queued'}
        for word in ('ALPHA', 'BETA'):
            source.prompt(f'Say {word}.', turnPosition={'promptIndex': 1, 'turnIndex': 1}, **queued)
        source.say('m1', text('ALPHA BETA'))
        source.add('system', subtype='turn_duration', durationMs=5)
        source.prompt('And GAMMA?', turnPosition={'promptIndex': 2, 'turnIndex': 2}, **HUMAN)
        source.say('m2', text('GAMMA'))
        turns = reader.read(source.lines()).turns
        self.assertEqual(len(turns), 2)
        written, _ = self.written(turns, version='2.1.358')
        self.stored(written)
        self.assertEqual([len(turn.entries) for turn in self.read().turns],
                         [len(turn.entries) for turn in reader.read(written.lines()).turns])
        self.assertEqual(len(self.read().turns), 2)
        self.assertEqual(len(self.without_the_file()), 2)

    def test_a_written_turn_is_the_same_with_claudes_file_after_a_clean_up_and_without_it(self):
        """A plugin keeps the ID of a turn. The file can lose its first rows, and Claude deletes it after 30 days. Claude also
        begins turns elsewhere than the other harness did, and only its file would show that."""
        def turn(*entries, **facts):
            return nt.Turn(id=entries[0].ref, kind=facts.pop('kind', 'prompt'), source='person', source_harness='codex', model='gpt-6',
                           started_at=entries[0].at, ended_at=entries[-1].at, end_state='finished', entries=entries, **facts)

        def used(tokens):
            return nt.TokenUsage(input_tokens=tokens, output_tokens=1, total_tokens=tokens + 1)

        def prompt(words, started=True):
            return nt.Prompt(parts=part(words), source='person', started_turn=started)
        turns = (
            # Claude's file has no row for another harness's context, so this turn has none of its own.
            turn(said(0, nt.SessionContext(kind='environment', text='Elsewhere'), 'harness'), kind='preamble'),
            # A message after a text can't join a turn in Claude, so this one is two turns there.
            turn(said(1, prompt('Build'), 'user'), said(2, nt.Text(parts=part('On it'))), said(3, prompt('And test', False), 'user'),
                 said(4, nt.Text(parts=part('Both done'))), usage=used(10)),
            turn(said(5, nt.TaskNotice(task_id='t', status='completed', summary='It ran', started_turn=True), 'harness'),
                 said(6, nt.ToolCall(call_id='c', arguments=nt.ShellArgs(command='ls'))),
                 said(7, nt.ToolResult(call_id='c', content=part('a'), detail=nt.ShellDetail(state='completed', exit_code=0)), 'harness'),
                 said(8, prompt('Hurry', False), 'user'), said(9, nt.Text(parts=part('Yes'))), usage=used(20)),
            # A command that only the screen showed begins no turn in Claude, so this one is part of the turn before.
            turn(said(10, nt.UserCommand(name='cost', model_saw=False), 'user'), kind='command'),
            turn(said(11, prompt('Thanks'), 'user'), said(12, nt.Text(parts=part('Good'))), usage=used(30)),
            # Antigravity stores this one as a prompt's turn. The command its compaction kept begins a turn in Claude that
            # has no entry of its own.
            turn(said(13, nt.UserCommand(name='compact', model_saw=True), 'user'), said(14, nt.Compaction(
                trigger='person', summary='Before', kept=(said(15, prompt('Kept'), 'user'), said(16, nt.UserCommand(
                    name='cost', output='Total: 1', model_saw=True), 'user'))), 'harness')))
        source, made = self.written(turns)

        def read(**options):
            return [(found.id, {name: getattr(found, name) for name in (
                        'kind', 'source', 'source_harness', 'started_at', 'ended_at', 'end_state', 'model', 'usage', 'in_context')},
                     [(entry.kind, replace(entry, cursor=None)) for entry in found.entries]) for found in self.read(**options).turns]

        def going_on(cursor):
            try:
                return read(after=cursor)
            except core.Changed as changed:  # Claude rewrote its file, as in any session, and this is where to go on
                return read(after=changed.resume)
        self.stored(source)
        ordinary = [(found.id, found.kind) for found in core.turns(self.root, self.agent, limit=200).turns]
        self.assertEqual([kind for _, kind in ordinary], [*['prompt'] * 4, 'command', 'command'])
        self.assertEqual([(name, facts['kind']) for name, facts, _ in read()], ordinary)
        # Each row says the kind of its turn, not what it is itself.
        self.assertEqual(sorted({(link.turn_ref, link.turn_kind) for link in made.written.rows}), sorted(ordinary))
        self.assertEqual([([entry.ref for _, entry in entries], facts['started_at'], facts['ended_at'], facts['usage'])
                          for _, facts, entries in read()], [
            (['x:0', 'x:1', 'x:2'], at(1), None, None), (['x:3', 'x:4'], at(3), at(4), used(10)),
            (['x:5', 'x:6', 'x:7', 'x:8', 'x:9', 'x:10'], at(5), at(10), used(20)), (['x:11', 'x:12'], at(11), at(12), used(30)),
            (['x:13', 'x:14'], at(13), at(14), None), ([], at(16), None, None)])
        source.prompt('Go on', **HUMAN)
        source.rows[-1]['parentUuid'] = source.rows[-2]['uuid']
        source.say('m1', text('More'))
        boundary = len(source.rows)
        source.compact()
        source.hidden(entries.render_compaction(entries.Summary('All of it', True)), isCompactSummary=True)
        source.prompt('Last', **HUMAN)
        source.say('m2', text('Bye'))
        self.stored(source)
        whole = read()
        page = normalization.read_normalized(self.root, self.agent, limit=2, max_bytes=core.MAX_BYTES).next
        self.assertEqual((len(whole), whole[0][0]), (8, source.rows[0]['uuid']))
        for how in ('with the file', 'after a clean-up', 'without the file'):
            with self.subTest(how):
                if how == 'after a clean-up':
                    self.stored(source, boundary)
                    t._transcripts.clear()
                with patch.object(normalization, '_is_launch_proven_stopped', return_value=True):  # no process of it runs
                    if how == 'without the file':
                        self.path.unlink()
                        t._transcripts.clear()
                    self.assertEqual(read(), whole)
                    self.assertEqual(going_on(page), whole[2:])
                    self.assertEqual(read(after=whole[1][0]), whole[2:])
                    with self.assertRaises(ValueError):
                        read(after='x:5')  # its name in the other harness's session

    def test_a_written_session_that_only_the_background_saw_is_read_without_its_file(self):
        """The store answers for a deleted file only when it saw that file. The background sync reads a written session before
        Claude adds a row, and if it doesn't say so, the conversation can't be read once the file is gone."""
        turns = (nt.Turn(id='x:0', kind='prompt', source='person', source_harness='codex', started_at=at(0), entries=(
            said(0, nt.Prompt(parts=part('Build'), source='person', started_turn=True), 'user'), said(1, nt.Text(parts=part('Built'))))),)
        source, _ = self.written(turns)
        with self.assertRaises(core.Unavailable):  # before the file is there: that is no proof
            self.read()
        self.stored(source)
        self.sync()
        self.assertEqual([[entry.ref for entry in turn.entries] for turn in self.without_the_file()], [['x:0', 'x:1']])

    def test_a_written_session_cannot_be_written_back_under_its_own_session_id(self):
        """A Claude session converted from Codex still reports source_harness='codex' on its turns; writing it back under its own Claude session_id must still be refused so it cannot overwrite the source file."""
        talk = (
            said(1, nt.Prompt(parts=part('Build'), source='person', started_turn=True), 'user'),
            said(5, nt.Text(parts=part('Built'))),
        )
        source, _ = self.written((nt.Turn(
            id='x:1', kind='prompt', source='person', source_harness='codex',
            started_at=talk[0].at, ended_at=at(5), end_state='finished', model='gpt-6', entries=talk,
        ),))
        self.stored(source)
        whole = normalization.read_normalized(self.root, self.agent).transcript
        self.assertEqual(whole.session_id, self.native)
        self.assertEqual({turn.source_harness for turn in whole.turns}, {'codex'})
        with self.assertRaisesRegex(ValueError, 'native_id must differ'):
            normalization.write_normalized(
                self.root, harnesses.load(self.root, 'claude'), whole,
                cwd=str(self.work), native_id=self.native, home=str(self.storage),
            )

    def test_each_written_row_names_the_entry_it_is_from(self):
        """A rewind into a written session goes to one of its rows. Tied to another entry, it would cut the stored
        conversation at the wrong place, with nothing to show for it."""
        source = session()
        self.stored(source)
        turns = self.read().turns
        made = harnesses.load(self.root, 'claude').from_normalized(NormalizeWriteRequest(
            transcript=nt.NormalizedTranscript(turns=turns), cwd=str(self.work)))
        rows = {row['uuid']: row for line in made.files[0].content.splitlines() if 'uuid' in (row := json.loads(line))}
        self.assertEqual([link.native_row for link in made.written.rows], list(rows))
        kinds = {'tool_use': 'tool_call', 'tool_result': 'tool_result', 'thinking': 'thinking', 'text': 'text'}
        for link in made.written.rows:
            row, turn = rows[link.native_row], turns[link.turn_index]
            entry = None if link.entry_index is None else turn.entries[link.entry_index]
            if link.kept_index is not None:
                entry = entry.body.kept[link.kept_index]
            content = (row.get('message') or {}).get('content')
            block = content[0] if isinstance(content, list) else {}
            with self.subTest(row=row['type'], content=str(content)[:60]):
                if entry is None:  # it says how the turn ended
                    self.assertTrue(row.get('subtype') == 'turn_duration' or row.get('isApiErrorMessage')
                                    or 'interrupted by user' in str(content))
                elif row['type'] == 'assistant' or block.get('type') == 'tool_result':
                    self.assertEqual(entry.kind, kinds[block['type']])
                    self.assertEqual(getattr(entry.body, 'call_id', None), block.get('id') or block.get('tool_use_id'))
                elif row['type'] == 'user' and isinstance(content, str) and not content.startswith('<'):
                    self.assertIn(entry.body.parts[0].text, content)


del ClaudeNormalizerTest
