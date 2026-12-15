"""What Claude's "Summarize from here" replaced, on the history of a Claude session (transcripts.walk)."""
import json
import random
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from multiverse import harnesses
from multiverse.harnesses.claude import transcripts as t
from multiverse.harnesses.types import SessionHandle
from test_multiverse import BaseTest

FIXTURE = Path(__file__).parent / 'fixtures' / 'claude' / 'summarize-from-here.json'


def entries(rows):
    made, offset, chain = [], 0, ''
    for row in rows:
        made.append(t.entry(offset, (json.dumps(row) + '\n').encode(), chain))
        offset, chain = offset + made[-1].size, made[-1].chain
    return made


class Session:
    """A made-up session: its rows as Claude stores them, and the history they mean, as (name, whether the model still has it).
    A name is the row's kind and its place in the file; one that begins with ~ has no ID."""

    def __init__(self, seed):
        self.random, self.rows, self.before, self.view, self.behind = random.Random(seed), [], [], [], set()

    def row(self, kind, parent, **fields):
        self.rows.append({'uuid': f'{kind}{len(self.rows)}', 'parentUuid': parent, **fields})
        return self.rows[-1]['uuid']

    def live(self):
        return [ref for ref, live in self.view if live and ref[0] != '~']

    def turn(self):
        def put(kind, **fields):
            self.view.append((self.row(kind, (self.live() or [None])[-1], **fields), True))
            if self.random.random() < .1:  # Claude's queue and title rows have no ID, and belong to the row before them
                self.view.append((f'~{len(self.rows)}', True))
                self.rows.append({'type': 'queue-operation'})
        said = lambda content: {'type': 'user', 'message': {'role': 'user', 'content': content}}
        put('p', origin={'kind': 'human'}, promptId=f'p{len(self.rows)}', **said('Go on'))
        if self.random.random() < .4:
            call = f't{len(self.rows)}'
            put('c', type='assistant', message={'id': call, 'content': [{'type': 'tool_use', 'id': call, 'name': 'Bash', 'input': {}}]})
            put('r', toolUseResult={}, **said([{'type': 'tool_result', 'tool_use_id': call, 'content': 'ok'}]))
        put('a', type='assistant', message={'id': f'm{len(self.rows)}', 'content': [{'type': 'text', 'text': 'Done'}]})

    def rewind(self, ref):
        self.view = self.view[:[each for each, _ in self.view].index(ref)]

    def compact(self, link, kept, count, first):
        """One of Claude's own: `kept` rows in front of its summary (`first`: "Summarize from here"), or behind it."""
        boundary, summary = f'b{len(self.rows)}', f's{len(self.rows) + 1}'
        keeps = {'preservedMessages': {'anchorUuid': boundary if first else summary, 'uuids': kept}} if kept else {}
        self.row('b', None, type='system', subtype='compact_boundary', logicalParentUuid=link,
                 compactMetadata={**keeps, **({} if count is None else {'messagesSummarized': count})})
        self.row('s', boundary, type='user', isCompactSummary=True, message={'role': 'user', 'content': 'Earlier'})
        refs = [ref for ref, _ in self.view]
        if first and kept:
            cut = next((i for i in range(refs.index(kept[-1]) + 1, len(refs)) if refs[i][0] != '~'), len(refs))
            self.view = [(boundary, True), *self.view[:cut], *((ref, False) for ref in refs[cut:]), (summary, True)]
        else:
            cut = refs.index(kept[0]) if kept else len(refs)
            self.before += refs[:cut]
            self.view = [(boundary, True), (summary, True), *(each for each in self.view[cut:] if each[0][0] not in 'bs' or not each[1])]
        self.behind.add(boundary if first else summary)  # a rewind to right behind one is in the table of cases

    def fork(self):
        """Claude's /branch or --fork-session (2.1.347, as claude-norm-check recorded it): the rows since the last boundary as
        the session has them, under the same IDs. After "Summarize from here" the first kept row hangs on the boundary and
        the summary on the last kept row; after any other compaction that kept rows, the first kept row hangs on the
        summary and the row after the kept ones on the last of them. None where that compaction kept no rows, or rows
        whose fork no one has recorded: an earlier compaction's, or not all of them still live."""
        live = self.live()
        found = {row['uuid']: dict(row) for row in self.rows if row.get('uuid') in live}
        boundary = found.get(live[0], {})
        keeps = (boundary.get('compactMetadata') or {}).get('preservedMessages') or {}
        kept = keeps.get('uuids') or []
        if not kept or any(ref[0] in 'bs' or ref not in found for ref in kept):
            return None
        summary = next(ref for ref in live if found[ref].get('isCompactSummary'))
        if keeps['anchorUuid'] == live[0]:
            found[kept[0]]['parentUuid'], found[summary]['parentUuid'] = live[0], kept[-1]
        else:
            found[kept[0]]['parentUuid'] = summary
            after = live.index(kept[-1]) + 1
            if after < len(live):
                found[live[after]]['parentUuid'] = kept[-1]
        forked = Session(0)
        forked.rows, forked.view = [found[ref] for ref in live], [(ref, True) for ref in live]
        return forked

    def install(self):
        """A plugin's compaction: no row of it is marked as a summary."""
        link, self.before, self.view = self.live()[-1], [*self.before, *(ref for ref, _ in self.view)], []
        boundary = self.row('b', None, type='system', subtype='compact_boundary', logicalParentUuid=link)
        self.view = [(boundary, True), (self.row('k', boundary, type='user', message={'role': 'user', 'content': 'So far'}), True)]

    def step(self):
        live = self.live()
        prompts = [i for i, ref in enumerate(live) if ref[0] == 'p' and not (i and live[i - 1] in self.behind)]
        what = self.random.choice(['turn', 'turn', 'rewind', 'from', 'from', 'up to', 'all', 'unseen rewind', 'install'])
        if what == 'turn' or not prompts:
            return self.turn()
        if what == 'install':
            return self.install()
        at = self.random.choice(prompts)
        if what == 'all':
            if len(self.rows) % 3 == 0:  # a typed /compact a rewind left: the compaction after the next turn isn't its
                self.row('m', live[-1], type='user', promptId=f'p{len(self.rows)}', message={'role': 'user', 'content': '/compact'})
                self.turn()
                live = self.live()
            if len(self.rows) % 2:  # typed: Claude stores the /compact row before the boundary, which links to the row before it
                self.view.append((self.row('m', live[-1], type='user', promptId=f'p{len(self.rows)}',
                                           message={'role': 'user', 'content': '/compact'}), True))
            return self.compact(live[-1], [], None, False)
        if what == 'up to' and at:
            return self.compact(live[at - 1], [ref for ref in live[at:] if ref[0] not in 'bs'], at, False)
        if 'rewind' in what:
            earlier = [i for i in prompts if i < at]
            if not earlier:
                return self.turn()
            self.rewind(live[at])
            if what == 'rewind':
                return self.turn()
            live, at = self.live(), self.random.choice(earlier)  # the next summary comes with nothing sent in between
        self.compact(live[at - 1] if at else None, live[:at], len(live) - at, True)


class ClaudeSummarizedRowsTest(BaseTest):
    def test_live_sessions_keep_every_message_a_summary_replaced(self):
        """Tree compaction turned on later builds from these rows: one that is missing is lost to the model without a warning.
        Recorded from Claude 2.1.346, whose count and links no other test checks."""
        def spans(rows):
            found = []
            for row in rows:
                if found and row == found[-1][1] + 1:
                    found[-1][1] = row
                else:
                    found.append([row, row])
            return ' '.join(f'{first}-{last}' if last > first else str(first) for first, last in found)
        adapter, storage, native = harnesses.load(self.root, 'claude'), self.work / 'claude-config', str(uuid4())
        path = storage / 'projects' / t.project_key(str(self.work.resolve())) / f'{native}.jsonl'
        path.parent.mkdir(parents=True)
        self.addCleanup(t._transcripts.clear)
        for number, (case, session) in enumerate(json.loads(FIXTURE.read_text()).items()):
            with self.subTest(case):
                rows = entries(session['rows'])
                history = t.walk(rows)
                self.assertEqual((spans(history.rows), spans(history.replaced)), (session['history'], session['replaced']))
                # The saved index gives a new process the same view as a cold read, and core is told what was replaced.
                path.write_text(''.join(json.dumps(row) + '\n' for row in session['rows']))
                agent = self.work / f'agent{number}'
                agent.mkdir()
                handle = SessionHandle(str(uuid4()), 'claude', str(self.work), native_id=native, home=str(storage),
                                       session_file=str(agent / 'session.jsonl'))
                t._transcripts.clear()
                cold = adapter.transcript_view(handle)
                self.assertTrue(list((agent / t.ROW_STORE).iterdir()))
                t._transcripts.clear()
                saved = adapter.transcript_view(handle)
                self.assertEqual((cold.history, cold.replaced), (history.rows, history.replaced))
                self.assertEqual((saved.history, saved.replaced, saved.context_from), (cold.history, cold.replaced, cold.context_from))

    def test_many_summaries_of_summaries_take_one_walk_each(self):
        """Each one needs the history before it, which needs those before that. Worked out again every time, twenty of them
        take a million walks, and the agent's transcript can't be read any more."""
        session, real = Session(0), t.walk
        session.turn()
        for _ in range(20):
            session.turn()
            live = session.live()
            at = max(i for i, ref in enumerate(live) if ref[0] == 'p')
            session.compact(live[at - 1], live[:at], len(live) - at, True)
        with patch.object(t, 'walk', side_effect=real) as walk:
            t.walk(entries(session.rows))
        self.assertEqual(walk.call_count, 21)

    def test_a_file_claude_cleaned_up_loses_only_the_rows_that_are_gone(self):
        """Claude can drop the rows before a compaction from a large file. Turns after a plugin's compaction then read as
        rewound once Claude compacted again, and nobody would see that they are missing."""
        cleaned = 0
        for seed in range(1500):
            session = Session(seed)
            session.turn()
            for _ in range(session.random.randint(2, 8)):
                session.step()
            rows, whole = session.rows, entries(session.rows)
            marks = [i for i, row in enumerate(rows) if row.get('subtype') == 'compact_boundary']
            if not marks:
                continue
            first = session.random.choice(marks)  # what Claude keeps from before it: the rows it names
            named = (rows[first].get('compactMetadata') or {}).get('preservedMessages', {}).get('uuids', ())
            left = [i for i, row in enumerate(rows) if i >= first or row.get('uuid') in named]
            here = {rows[i].get('uuid') for i in left}
            if len(left) == len(rows) or any(rows[i].get('parentUuid') not in here | {None} for i in left if i > first):
                continue  # no row is gone, or a later rewind went to one that is: Claude can't do that
            cleaned += 1
            history, after = t.walk(whole), t.walk(entries([rows[i] for i in left]))
            self.assertEqual([left[i] for i in after.rows], [i for i in history.rows if i in left], f'seed {seed}')
        self.assertGreater(cleaned, 300)

    def test_a_damaged_file_never_stops_the_walk(self):
        """Any exception here makes an agent's whole transcript unreadable, and nothing else tries links like these."""
        for seed in range(4000):
            chance = random.Random(seed)
            refs = [f'r{n}' for n in range(chance.randint(3, 16))]
            link = lambda: chance.choice([None, 'lost', *refs])
            rows = []
            for n, ref in enumerate(refs):
                row = {'uuid': ref, 'parentUuid': refs[n - 1] if n and chance.random() < .7 else link()}
                kind = chance.choice(['boundary', 'boundary', 'summary', 'summary', 'prompt', 'prompt', 'reply'])
                if kind == 'boundary':
                    keeps = {'anchorUuid': chance.choice([ref, link()]), 'uuids': chance.sample(refs, 3)}
                    row.update(type='system', subtype='compact_boundary', logicalParentUuid=link(), parentUuid=None,
                               compactMetadata={'messagesSummarized': chance.choice([-1, 0, 2, 99]), 'preservedMessages': keeps})
                elif kind == 'reply':
                    row.update(type='assistant', message={'id': chance.choice('mn'), 'content': []})
                else:
                    row.update(type='user', isCompactSummary=kind == 'summary', origin={'kind': 'human'}, message={'content': 'x'})
                rows.append(row)
            with self.subTest(seed=seed):
                made = entries(rows)
                history = t.walk(made, chance.choice([None, *refs]))
                self.assertLessEqual(set(history.replaced), set(history.rows))
                self.assertEqual(len(set(history.rows)), len(history.rows))

    def test_what_a_compaction_brings_is_fixed_once_its_boundary_is_stored(self):
        """The store keeps the rows a boundary brings when its row is written. A helper that looked past the boundary would
        leave those stale, and nothing would show it."""
        for seed in range(400):
            session = Session(seed)
            session.turn()
            for _ in range(session.random.randint(2, 9)):
                session.step()
            rows = entries(session.rows)
            labelled, order = t.labels(rows), {row.ref: at for at, row in enumerate(rows) if row.ref}
            for at, boundary in enumerate(rows):
                if boundary.kind != 'system/compact_boundary':
                    continue
                stored = rows[:at + 1]
                with self.subTest(seed=seed, boundary=boundary.ref):
                    self.assertEqual(t.summarized_by(stored, at, t.labels(stored)), t.summarized_by(rows, at, labelled))
                    self.assertEqual(t.typed_compact(stored, at, t.labels(stored)), t.typed_compact(rows, at, labelled, order))

    def test_a_fork_after_claudes_own_compaction_reads_as_the_session_has_it(self):
        """Any /branch after one of Claude's own compactions writes this shape. After "Summarize from here" the fork's
        summary was lost and a gap reported, and at a kept row the history ran on past it; nothing else reads a fork."""
        recorded = json.loads((FIXTURE.parent / 'forks-2.1.347.json').read_text())['forks']
        for case, recording in recorded.items():
            with self.subTest(case):
                rows, original = entries(recording['fork']), entries(recording['original'])
                order, both = [row.ref for row in rows], {row.ref for row in original}
                history = t.walk(rows)
                self.assertEqual(([rows[i].ref for i in history.rows], history.gap, history.summary),
                                 (order, None, recording['summary']))
                self.assertEqual(t.in_context(rows, history), set(history.rows))
                # From the summary on, a read at a row both files have gives what the original gives there. Before it
                # they needn't agree: the fork's boundary links on to its last kept row, which the fork stores after it.
                for tip in order[order.index(recording['summary']):]:
                    if tip in both:
                        there = t.walk(original, tip)
                        self.assertEqual([rows[i].ref for i in t.walk(rows, tip).rows],
                                         [original[i].ref for i in there.rows if original[i].ref in order], tip)
        forks = {True: 0, False: 0}  # after "Summarize from here", and after another compaction
        for seed in range(2000):
            session = Session(seed)
            session.turn()
            for _ in range(session.random.randint(2, 9)):
                session.step()
            forked = session.fork()
            if forked is None:
                continue
            forks[forked.rows[0]['compactMetadata']['preservedMessages']['anchorUuid'] == forked.rows[0]['uuid']] += 1
            # The original session, read at the same point, gives the fork's rows and the ones the fork doesn't have.
            rows, original, order = entries(forked.rows), entries(session.rows), forked.live()
            summary = next(ref for ref in order if ref[0] == 's')
            for tip in [None, *order]:
                with self.subTest(seed=seed, tip=tip):
                    history, there = t.walk(rows, tip), t.walk(original, tip)
                    self.assertEqual([rows[i].ref for i in history.rows if rows[i].ref],
                                     [original[i].ref for i in there.rows if original[i].ref in order])
                    if tip is None or order.index(tip) >= order.index(summary):
                        self.assertEqual((history.gap, history.summary), (None, summary))
        self.assertGreater(min(forks.values()), 30)

    def test_made_up_sessions_lose_no_message_but_the_ones_a_rewind_left(self):
        """Summaries of summaries, with rewinds between that the file doesn't always show, break the walk in ways reading it
        doesn't find: sessions like these found eight mistakes in it. The seeds are fixed."""
        for seed in range(2500):
            session = Session(seed)
            session.turn()
            for _ in range(session.random.randint(2, 9)):
                session.step()
            rows = entries(session.rows)
            history = t.walk(rows)
            context = t.in_context(rows, history)
            got = [(rows[i].ref or f'~{i}', i in context) for i in history.rows]
            want = [*((ref, False) for ref in session.before), *session.view]
            self.assertEqual(got, want, f'seed {seed}')

