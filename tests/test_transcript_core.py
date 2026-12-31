"""Core transcript identity and paging, over metadata without native row parsing."""
from dataclasses import replace
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from multiverse.harnesses.types import (ObservedBinding, RowFact, TranscriptSource, TranscriptView,
                                       TranscriptRowsChanged, TurnCursorProjection, TurnEnded, TurnJoined,
                                       TurnProjection, TurnStarted)
from multiverse.plugins.access import within, Denied
from multiverse.plugins.agent_files import AgentGone
from multiverse.runtime import transcripts as t
from multiverse.store import read, write
from multiverse.universe import agents, sessions
from test_multiverse import BaseTest


class Provider:
    family = 'claude'
    storage_env = ('CLAUDE_CONFIG_DIR',)
    name = 'fixture'

    def __init__(self, home):
        self.home, self.views, self.bodies, self.calls = home, {}, {}, []
        self.observation = None
        self.during_body = None

    def session_home(self, environment):
        return environment.get('CLAUDE_CONFIG_DIR')

    def observed_binding(self, session):
        return self.observation

    def transcript_view(self, session, *, tip=None, reader=None):
        reader.check()
        self.calls.append(('view', session.native_id, session.home))
        return self.views.get((session.native_id, tip), self.views[session.native_id])

    def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
        # Body reads must run after all launch/namespace locks were released.
        directory = Path(session.session_file).parent
        for path in (directory / '.launch.lock', directory.parents[1] / '.sessions.lock'):
            with path.open('a') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(stream, fcntl.LOCK_UN)
        self.calls.append(('bodies', tuple(indexes)))
        if self.during_body:
            self.during_body()
        reader.check()
        return [deepcopy(self.bodies[i]) for i in indexes]

    def transcript_readable(self, session, *, reader=None):
        return session.native_id in self.views


class TranscriptCoreTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.directory = self.root / 'state' / 'agents' / str(uuid4())
        self.native_id = str(uuid4())
        self.home = str(self.work / 'saved-home')
        write(self.directory / 'properties.json', {'id': self.directory.name, 'name': 'fixture', 'harness': 'claude',
              'workspace': str(self.work), 'native_session_id': self.native_id, 'native_session_home': self.home})
        write(self.directory / 'runtime.json', {'launch_id': 'launch', 'state': 'running', 'status': 'idle'})
        self.provider = Provider(self.home)
        self._real_harnesses_load = t.harnesses.load
        self.enterContext(patch.object(t.harnesses, 'load', return_value=self.provider))
        self.set_rows(['prompt', 'response', 'prompt', 'response'])

    def set_rows(self, labels, *, history=None, context_from=0, sizes=None, refs=True, **changes):
        facts = tuple(RowFact(position=f'{i}:original', ref=f'r{i}' if refs else None,
                              kind='fixture', label=label, size=(sizes or [20] * len(labels))[i],
                              at=f'2026-10-25T10:{i:02d}:00Z', preview=f'preview {i}', **changes)
                      for i, label in enumerate(labels))
        self.provider.views[self.native_id] = TranscriptView(source=TranscriptSource(state='supported', home=self.home,
             format='fixture-json', size=sum(r.size for r in facts)), rows=facts,
             history=tuple(range(len(facts))) if history is None else tuple(history), context_from=context_from,
             tip=facts[-1].ref if facts else None, gap=None, history_version=0)
        self.provider.bodies = {i: {'body': [f'body {i}']} for i in range(len(labels))}
        return facts

    def test_turn_event_references_require_the_current_generation_and_same_turn(self):
        """A native observation may otherwise attach rows from another turn or a previously selected conversation."""
        edges = (TurnStarted(turn='r0', ref='r0', kind='prompt', source='person'),
                 TurnJoined(turn='r0', ref='r3', source='harness'),
                 TurnEnded(turn='r2', kind='prompt', ref='r3', state='finished'))
        rows = t.rows(self.root, self.directory, bodies=False)
        self.provider.calls.clear()
        ordered = t.turn_references(self.root, self.directory, 'launch', self.native_id, 0, edges,
                                    deadline=monotonic() + 5)
        self.assertEqual(ordered, (
            t.TurnReference(turn=rows.rows[0].turn, ref=rows.rows[0].cursor, generation=rows.generation, kind='prompt'),
            t.TurnReference(turn=rows.rows[0].turn, kind='prompt'),
            t.TurnReference(turn=rows.rows[3].turn, ref=rows.rows[3].cursor, generation=rows.generation, kind='prompt'),
        ))
        self.assertEqual([call[0] for call in self.provider.calls], ['view'])
        self.assertEqual(t.turn_references(self.root, self.directory, 'launch', self.native_id, 1, edges,
                                           deadline=monotonic() + 5), (t.TurnReference(),) * len(edges))

    def test_turn_projection_uses_public_groups_and_cursors_from_the_same_view(self):
        """An adapter's private position is usable only through core's validated public cursor and turn grouping."""
        self.set_rows(['prompt', 'response', 'prompt', 'response'], refs=False)
        expected = t.rows(self.root, self.directory, bodies=False)
        edge = TurnEnded(turn='native-turn', kind='prompt', ref='native-last-row', state='finished')

        def project(session, view, transition, *, reader):
            self.assertIs(view, self.provider.views[self.native_id])
            self.assertEqual(transition, edge)
            reader.check()
            return TurnProjection(turn_position='2:original', row_position='3:original')

        self.provider.project_turn_event = project
        self.assertEqual(t.turn_references(self.root, self.directory, 'launch', self.native_id, 0, (edge,),
                                           deadline=monotonic() + 5), (
            t.TurnReference(turn=expected.rows[3].turn, ref=expected.rows[3].cursor,
                            generation=expected.generation, kind='prompt'),
        ))

    def test_turn_edges_wait_for_the_reported_row_in_the_same_scope(self):
        """A join or end can arrive before its reported row is visible to transcript readers."""
        for edge, label in ((TurnJoined(turn='r0', ref='r1', source='person'), 'mid_turn'),
                            (TurnEnded(turn='r0', kind='prompt', ref='r1', state='finished'), 'response')):
            with self.subTest(edge=type(edge).__name__):
                self.set_rows(['prompt'])
                with patch.object(t, 'time', wraps=t.time) as clock:
                    clock.sleep.side_effect = lambda _: self.set_rows(['prompt', label])
                    reference, = t.turn_references(self.root, self.directory, 'launch', self.native_id, 0, (edge,),
                                                   deadline=monotonic() + 5)
                clock.sleep.assert_called_once()
                rows = t.rows(self.root, self.directory, bodies=False)
                self.assertEqual(reference, t.TurnReference(turn=rows.rows[1].turn, ref=rows.rows[1].cursor,
                                                             generation=rows.generation, kind='prompt'))

    def test_indexed_turn_projection_matches_public_reader_without_loading_a_view(self):
        """Indexed edges must identify the same rows and turns as both public transcript readers."""
        edges = (TurnStarted(turn='native-turn', ref='native-start', kind='prompt', source='person'),
                 TurnJoined(turn='native-turn', ref='native-join', source='person'),
                 TurnEnded(turn='native-turn', ref='native-end', kind='prompt', state='finished'))
        _, session, _ = t.transcript_snapshot(self.root, self.directory)
        for has_refs in (False, True):
            with self.subTest(has_refs=has_refs):
                self.set_rows(['prompt', 'mid_turn', 'response'], refs=has_refs)
                page = t.rows(self.root, self.directory, bodies=False)
                turn_page = t.turns(self.root, self.directory)
                public_turn, = turn_page.turns
                anchor = page.rows[0]

                def project(selected, transitions, *, reader):
                    self.assertEqual(selected.native_id, self.native_id)
                    self.assertEqual(transitions, edges)
                    reader.check()
                    return tuple(TurnCursorProjection(turn_position='0:original', turn_ref=anchor.ref,
                                                      turn_nearest=anchor.ref, row_position=f'{index}:original',
                                                      row_nearest=row.ref, kind='prompt')
                                 for index, row in enumerate(page.rows))

                self.provider.turn_cursor_projection = project
                self.provider.calls.clear()
                got = t.turn_references(self.root, self.directory, 'launch', self.native_id, 0, edges,
                                        storage=session, deadline=monotonic() + 5)
                self.assertEqual(page.generation, turn_page.generation)
                self.assertEqual([row.turn for row in page.rows], [public_turn.id] * len(edges))
                self.assertEqual(got, tuple(t.TurnReference(turn=public_turn.id, ref=row.cursor,
                                                           generation=page.generation, kind=public_turn.kind)
                                            for row in page.rows))
                self.assertEqual(self.provider.calls, [])

    def test_turn_start_keeps_null_when_the_row_misses_the_deadline(self):
        """A reported start must use the shared deadline even when its row becomes readable on the next attempt."""
        self.set_rows([])
        edge = TurnStarted(turn='r0', ref='r0', kind='prompt', source='person')
        elapsed = 0.0

        def publish_at_deadline(delay):
            nonlocal elapsed
            elapsed += delay
            self.set_rows(['prompt'])

        with patch.object(t, 'time') as clock:
            clock.monotonic.side_effect = lambda: elapsed
            clock.sleep.side_effect = publish_at_deadline
            result = t.turn_references(self.root, self.directory, 'launch', self.native_id, 0, (edge,), deadline=.01)
        clock.sleep.assert_called_once_with(.01)
        self.assertEqual(result, (t.TurnReference(),))
        self.assertEqual([call[0] for call in self.provider.calls], ['view'])

    def test_busy_binding_does_not_cut_the_budget_for_a_stored_turn_row(self):
        """Namespace contention must not turn a readable row into an unresolved event."""
        self.set_rows(['prompt', 'response'])
        page = t.rows(self.root, self.directory, bodies=False)
        edge = TurnEnded(turn='r0', kind='prompt', ref='r1', state='finished')
        real_snapshot = t._snapshot
        real_view = self.provider.transcript_view
        elapsed, attempts = 0.0, 0

        def snapshot(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise t.Retry('Native conversation ownership is updating')
            return real_snapshot(*args, **kwargs)

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        def view(*args, **kwargs):
            advance(.6)
            return real_view(*args, **kwargs)

        with patch.object(t, 'time') as clock, patch.object(t, '_snapshot', side_effect=snapshot), \
                patch.object(self.provider, 'transcript_view', side_effect=view):
            clock.monotonic.side_effect = lambda: elapsed
            clock.sleep.side_effect = advance
            result, = t.turn_references(self.root, self.directory, 'launch', self.native_id, 0, (edge,),
                                        deadline=2, row_wait=.5)
        self.assertEqual(attempts, 2)
        self.assertEqual(result, t.TurnReference(turn=page.rows[1].turn, ref=page.rows[1].cursor,
                                                generation=page.generation, kind='prompt'))

    def test_turn_projection_keeps_partial_proof_only_for_the_current_scope(self):
        """A later edge running out of time must preserve an earlier verified cursor only for the same binding."""
        page = t.rows(self.root, self.directory, bodies=False)
        proved = t.TurnReference(turn=page.rows[0].turn, ref=page.rows[0].cursor,
                                 generation=page.generation, kind='prompt')
        start = TurnStarted(turn='native-turn', ref='input', kind='prompt', source='person')
        end = TurnEnded(turn=start.turn, ref='end', kind='prompt', state='finished')
        properties = self.directory / 'properties.json'
        original = read(properties)
        for change_scope in (False, True):
            with self.subTest(change_scope=change_scope):
                elapsed = 0.0

                def project(session, view, edge, *, reader):
                    nonlocal elapsed
                    if edge is end:
                        if change_scope:
                            write(properties, {**original, 'native_session_home': self.home + '-moved'})
                        elapsed = .5
                    return TurnProjection(turn_position='0:original',
                                          row_position='0:original' if edge is start else '1:original')

                self.provider.project_turn_event = project
                with patch.object(t, 'time') as clock:
                    clock.monotonic.side_effect = lambda: elapsed
                    result = t.turn_references(self.root, self.directory, 'launch', self.native_id, 0,
                                               (start, end), deadline=.5)
                self.assertEqual(result, (t.TurnReference() if change_scope else proved, t.TurnReference()))

    def test_retry_cutoff_keeps_unvisited_proof_only_from_an_identical_view(self):
        """A pending input's retry must retain a proved end unless the transcript view changed."""
        start = TurnStarted(turn='native-turn', ref='unwritten-input', kind='prompt', source='person')
        end = TurnEnded(turn=start.turn, ref='end', kind='prompt', state='finished')
        for change_view in (False, True):
            with self.subTest(change_view=change_view):
                self.set_rows(['prompt', 'response'])
                page = t.rows(self.root, self.directory, bodies=False)
                proved = t.TurnReference(turn=page.rows[1].turn, ref=page.rows[1].cursor,
                                         generation=page.generation, kind='prompt')
                elapsed, ends = 0.0, 0

                def project(session, view, edge, *, reader):
                    nonlocal elapsed, ends
                    if edge is start:
                        return TurnProjection(turn_position='0:original')
                    ends += 1
                    if ends == 2:
                        elapsed = .5
                    return TurnProjection(turn_position='0:original', row_position='1:original')

                def reopen(delay):
                    nonlocal elapsed
                    elapsed += delay
                    self.set_rows(['prompt'] if change_view else ['prompt', 'response'])

                self.provider.project_turn_event = project
                with patch.object(t, 'time') as clock:
                    clock.monotonic.side_effect = lambda: elapsed
                    clock.sleep.side_effect = reopen
                    first, last = t.turn_references(self.root, self.directory, 'launch', self.native_id, 0,
                                                    (start, end), deadline=.5)
                clock.sleep.assert_called_once()
                self.assertEqual(ends, 2)
                self.assertIsNone(first.ref)
                self.assertEqual(last, t.TurnReference() if change_view else proved)

    def test_retry_cutoff_before_provider_can_use_the_prior_view(self):
        """A cutoff before a second native read can retain the first view, but an incomplete second read cannot."""
        self.set_rows(['prompt', 'response'])
        page = t.rows(self.root, self.directory, bodies=False)
        proved = t.TurnReference(turn=page.rows[1].turn, ref=page.rows[1].cursor,
                                 generation=page.generation, kind='prompt')
        start = TurnStarted(turn='r0', ref='unwritten-input', kind='prompt', source='person')
        end = TurnEnded(turn='r0', ref='r1', kind='prompt', state='finished')
        invoke, read_view = t._provider, self.provider.transcript_view
        for read_started in (False, True):
            with self.subTest(read_started=read_started):
                elapsed, reads = 0.0, 0

                def call_provider(snapshot, method, session, *args, **options):
                    nonlocal elapsed
                    if not read_started and reads == 1:
                        elapsed = .5
                    return invoke(snapshot, method, session, *args, **options)

                def load_view(*args, **options):
                    nonlocal elapsed, reads
                    reads += 1
                    if reads == 2:
                        elapsed = .5
                    return read_view(*args, **options)

                def advance(delay):
                    nonlocal elapsed
                    elapsed += delay

                with patch.object(t, 'time') as clock, patch.object(t, '_provider', side_effect=call_provider), \
                        patch.object(self.provider, 'transcript_view', side_effect=load_view):
                    clock.monotonic.side_effect = lambda: elapsed
                    clock.sleep.side_effect = advance
                    first, last = t.turn_references(self.root, self.directory, 'launch', self.native_id, 0,
                                                    (start, end), deadline=.5)
                clock.sleep.assert_called_once()
                self.assertEqual(reads, 2 if read_started else 1)
                self.assertIsNone(first.ref)
                self.assertEqual(last, t.TurnReference() if read_started else proved)

    def test_pages_apply_bounds_before_reading_bodies_and_keep_each_cursor_boundary(self):
        """Filters and reverse pages can otherwise skip or repeat rows while oversized bodies bypass the read cap."""
        self.set_rows(['meta', 'prompt', 'meta', 'response', 'prompt'], sizes=[9000, 1200, 9000, t.MAX_BYTES + 1, 20])
        info = t.info(self.root, self.directory)
        page = t.rows(self.root, self.directory, after=info.start, limit=1, labels={'prompt'})
        self.assertEqual([row.ref for row in page.rows], ['r1'])
        self.assertEqual(self.provider.calls[-1], ('bodies', (1,)))
        self.assertEqual((page.remaining, page.at_end), (1, False))
        last = t.rows(self.root, self.directory, after=page.next, labels={'prompt'})
        self.assertEqual([row.ref for row in last.rows], ['r4'])
        self.assertTrue(last.at_end)
        backwards = t.rows(self.root, self.directory, before=info.end, limit=2)
        self.assertEqual([row.ref for row in backwards.rows], ['r4'])  # huge preceding row comes alone
        previous = t.rows(self.root, self.directory, before=backwards.previous, limit=2)
        self.assertEqual([row.ref for row in previous.rows], ['r3'])
        self.assertIsNone(previous.rows[0].data)
        self.assertNotIn(('bodies', (3,)), self.provider.calls)
        # A row above the page's byte bound but below the hard cap is returned alone, with a body.
        one = t.rows(self.root, self.directory, after='r0', max_bytes=1024)
        self.assertEqual([row.ref for row in one.rows], ['r1'])
        self.assertIsNotNone(one.rows[0].data)
        # Metadata traversal ignores byte bounds, and never asks for any body.
        self.provider.calls.clear()
        metadata = t.rows(self.root, self.directory, bodies=False, max_bytes=1024)
        self.assertEqual(len(metadata.rows), 5)
        self.assertFalse(any(call[0] == 'bodies' for call in self.provider.calls))
        one.rows[0].data['body'].append('caller edit')
        self.assertEqual(t.rows(self.root, self.directory, after='r0', limit=1).rows[0].data, {'body': ['body 1']})
        empty = t.rows(self.root, self.directory, labels={'not-a-label'})
        self.assertEqual((empty.rows, empty.next, empty.at_end), ((), info.end, True))
        for kwargs in ({'limit': 0}, {'limit': 2001}, {'limit': True}, {'max_bytes': 1023},
                       {'max_bytes': t.MAX_BYTES + 1}, {'after': info.start, 'before': info.end}):
            with self.subTest(kwargs), self.assertRaises(ValueError):
                t.rows(self.root, self.directory, **kwargs)

    def test_unchanged_metadata_is_reused_without_reusing_authority_or_bodies(self):
        """Large paged histories otherwise repeat a full analysis per page; caching must not skip current identity,
        changes to a view, or fresh bodies, since those failures can return another generation's data silently."""
        original_view = self.provider.views[self.native_id]
        with patch.object(t, '_validate_view', wraps=t._validate_view) as validate, \
                patch.object(t, '_build_groups', wraps=t._build_groups) as group, \
                patch.object(t, '_snapshot', wraps=t._snapshot) as snapshot:
            first = t.rows(self.root, self.directory, history=True, limit=1)
            second = t.rows(self.root, self.directory, history=True, after=first.next, limit=1)
            third = t.rows(self.root, self.directory, history=True, after=second.next, limit=1)
            self.assertEqual([first.rows[0].turn, second.rows[0].turn, third.rows[0].turn], ['r0', 'r0', 'r2'])
            self.assertEqual((validate.call_count, group.call_count, snapshot.call_count), (1, 1, 3))
            # The provider's fresh body is handed through once, not copied again at each layer.
            body = {'fresh': ['value']}
            with patch.object(self.provider, 'transcript_bodies', return_value=[body]):
                page = t.rows(self.root, self.directory, limit=1)
            self.assertIs(page.rows[0].data, body)
            # A new object is always validated and regrouped, even if its history_version and tip stayed the same.
            self.provider.views[self.native_id] = replace(original_view, rows=tuple(
                replace(row, label='response') if i == 2 else row for i, row in enumerate(original_view.rows)))
            changed = t.rows(self.root, self.directory)
            self.assertEqual([row.turn for row in changed.rows], ['r0'] * 4)
            self.assertEqual((validate.call_count, group.call_count), (2, 2))
            broken = replace(original_view, rows=(original_view.rows[0], original_view.rows[0]))
            self.provider.views[self.native_id] = broken
            with self.assertRaises(t.Unavailable): t.rows(self.root, self.directory)
            self.assertEqual(validate.call_count, 3)
            self.provider.views[self.native_id] = original_view
            # Reusing the exact view still cannot bypass a removed agent's snapshot.
            self.directory.rename(self.directory.with_suffix('.moved'))
            with self.assertRaises(AgentGone): t.rows(self.root, self.directory)
        # The bound retains metadata only, never every old view of a growing file.
        for version in range(t.VIEW_CACHE_SIZE + 2):
            t._analyze(replace(original_view, history_version=version))
        self.assertLessEqual(len(t._VIEW_CACHE), t.VIEW_CACHE_SIZE)

    def test_replaced_rows_stay_in_history_outside_the_models_context(self):
        """A summary can leave holes in context and normalized order can move a replaced row before the boundary."""
        self.set_rows(['prompt', 'response', 'prompt', 'response', 'compaction', 'response', 'response'],
                      history=(0, 4, 2, 1, 3, 5), context_from=1)
        view = self.provider.views[self.native_id]
        self.provider.views[self.native_id] = replace(view, replaced=(4, 1, 3))

        rows = t.rows(self.root, self.directory, history=True, bodies=False).rows
        self.assertEqual([(r.ref, r.in_context) for r in rows],
                         [('r0', False), ('r4', False), ('r2', True), ('r1', False), ('r3', False), ('r5', True)])
        info = t.info(self.root, self.directory)
        self.assertEqual((info.context_rows, info.context_turns), (2, 1))
        turns = t.turns(self.root, self.directory).turns
        self.assertEqual([(turn.id, turn.in_context) for turn in turns], [('r0', False), ('r2', True)])
        page = t.rows(self.root, self.directory, history=True, bodies=False, after=info.context_start)
        self.assertEqual(page.rows[0].ref, 'r2')

        normalized = t._load(self.root, self.directory, for_normalization=True)
        self.assertEqual(normalized.view.context_from, 4)
        self.assertEqual(normalized.analysis.context, {5})

        self.provider.views[self.native_id] = replace(view, replaced=view.history)
        empty = t.info(self.root, self.directory)
        self.assertEqual((empty.context_rows, empty.context_turns), (0, 0))
        self.assertEqual(t.rows(self.root, self.directory, history=True, after=empty.context_start, bodies=False).rows, ())

        for invalid in ((6,), (1, 1), (True,), ('1',)):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(t.Unavailable, 'invalid transcript history'):
                self.provider.views[self.native_id] = replace(view, replaced=invalid)
                t.rows(self.root, self.directory, history=True, bodies=False)

    def test_history_reorders_rows_and_distinguishes_rewrite_from_branch_divergence(self):
        """Compaction history order and a rewound branch must never be confused with raw-file positions."""
        self.set_rows(['prompt', 'response', 'compaction', 'prompt'], history=[2, 0, 3], context_from=1)
        info = t.info(self.root, self.directory)
        page = t.rows(self.root, self.directory, history=True, limit=1)
        self.assertEqual([r.ref for r in page.rows], ['r2'])
        self.assertEqual([r.ref for r in t.rows(self.root, self.directory, history=True, after=page.next).rows], ['r0', 'r3'])
        self.assertEqual([r.ref for r in t.rows(self.root, self.directory, history=True, after=info.context_start).rows], ['r0', 'r3'])
        self.assertEqual((info.context_rows, info.rows), (2, 4))
        raw = t.rows(self.root, self.directory)
        self.assertTrue(raw.rows[1].abandoned)
        self.assertIsNone(raw.rows[1].turn)
        self.assertFalse(raw.rows[2].in_context)
        old = self.provider.views[self.native_id]
        self.provider.views[(self.native_id, 'r3')] = old
        self.provider.views[self.native_id] = replace(old, history=(2, 0, 1), tip='r1', history_version=1)
        with self.assertRaises(t.Changed) as caught:
            t.rows(self.root, self.directory, history=True, after=raw.rows[3].cursor)
        self.assertEqual(caught.exception.reason, 'diverged')
        resumed = t.rows(self.root, self.directory, history=True, after=caught.exception.resume)
        self.assertEqual([r.ref for r in resumed.rows], ['r1'])
        # A raw cursor survives a rewind: the native bytes didn't change.
        self.assertEqual(t.rows(self.root, self.directory, after=raw.rows[3].cursor).rows, ())
        changed_rows = tuple(replace(r, position=r.position + '-rewrite') for r in old.rows)
        self.provider.views[self.native_id] = replace(old, rows=changed_rows)
        with self.assertRaises(t.Changed) as rewritten:
            t.rows(self.root, self.directory, after=raw.rows[1].cursor)
        self.assertEqual(rewritten.exception.reason, 'rewritten')
        self.assertEqual([r.ref for r in t.rows(self.root, self.directory, after=rewritten.exception.resume).rows], ['r2', 'r3'])
        for bad in ('mv2-row-v1:bad', t._pack(t.CURSOR_PREFIX, {'u': 'someone else'}), 'missing ref'):
            with self.subTest(bad), self.assertRaises(ValueError):
                t.rows(self.root, self.directory, after=bad)

    def test_diverged_row_resume_uses_only_the_proved_prefix(self):
        """A missing or reused tip can return the current history, including rows the follower never saw."""
        facts = self.set_rows(['prompt', 'response', 'prompt', 'response'])
        view = self.provider.views[self.native_id]
        for old_ref, replacement_ref, history, expected in (
            ('r1', 'r3', (0, 2, 3), ['r0', 'r2', 'r3']),
            ('r1', 'r1', (0, 2, 3), ['r0', 'r2', 'r1']),
            (None, 'r3', (2, 0, 3), ['r2', 'r0', 'r3']),
        ):
            with self.subTest(old_ref=old_ref, replacement_ref=replacement_ref):
                rows = (facts[0], replace(facts[1], ref=old_ref), facts[2], replace(facts[3], ref=replacement_ref))
                self.provider.views[self.native_id] = replace(view, rows=rows, history=(0, 1), tip=old_ref or 'r0')
                page = t.rows(self.root, self.directory, history=True, bodies=False)
                self.provider.views[self.native_id] = replace(
                    view, rows=rows, history=history, tip=replacement_ref, history_version=1)
                with self.assertRaises(t.Changed) as changed:
                    t.rows(self.root, self.directory, after=page.next, history=True, bodies=False)
                self.assertEqual(changed.exception.reason, 'diverged')
                self.assertIsNone(changed.exception.resume)
                resumed = t.rows(self.root, self.directory, after=changed.exception.resume, history=True, bodies=False)
                self.assertEqual([row.ref for row in resumed.rows], expected)

        rows = (facts[0], facts[1], replace(facts[2], ref=None), facts[3])
        self.provider.views[self.native_id] = replace(view, rows=rows, history=(0, 1, 2), tip='r1')
        page = t.rows(self.root, self.directory, history=True, bodies=False)
        self.provider.views[(self.native_id, 'r1')] = replace(view, rows=rows, history=(0, 1), tip='r1')
        self.provider.views[self.native_id] = replace(view, rows=rows, history=(0, 3), history_version=1)
        with self.assertRaises(t.Changed) as changed:
            t.rows(self.root, self.directory, after=page.next, history=True, bodies=False)
        self.assertEqual(changed.exception.reason, 'diverged')
        resumed = t.rows(self.root, self.directory, after=changed.exception.resume, history=True, bodies=False)
        self.assertEqual([row.ref for row in resumed.rows], ['r3'])

    def test_diverged_row_resume_stops_at_the_cursor_in_the_recorded_home(self):
        """Extra rows returned with an old tip must stay unread, and a foreign home cannot prove the tip."""
        old = self.provider.views[self.native_id]
        page = t.rows(self.root, self.directory, history=True, limit=2, bodies=False)
        self.provider.views[self.native_id] = replace(old, history=(0, 2, 3), history_version=1)
        for home, expected in ((self.home, ['r2', 'r3']),
                               (str(self.work / 'other-home'), ['r0', 'r2', 'r3'])):
            with self.subTest(home=home):
                source = replace(old.source, home=home)
                self.provider.views[(self.native_id, 'r1')] = replace(old, source=source, tip='r1')
                with self.assertRaises(t.Changed) as changed:
                    t.rows(self.root, self.directory, after=page.next, history=True, bodies=False)
                self.assertEqual(changed.exception.reason, 'diverged')
                self.assertEqual(changed.exception.resume is None, home != self.home)
                resumed = t.rows(self.root, self.directory, after=changed.exception.resume, history=True, bodies=False)
                self.assertEqual([row.ref for row in resumed.rows], expected)

    def test_forward_turn_cursor_recovers_before_unseen_prompts_and_a_second_rewind(self):
        """A late command output must not make two unseen prompt turns count as read after a rewind."""
        self.set_rows(['prompt', 'command', 'prompt', 'response', 'prompt', 'response', 'command_output', 'response'])
        view = self.provider.views[self.native_id]
        old = replace(view, history=(0, 1, 2, 3, 4, 5, 6), tip='r6')
        self.provider.views[self.native_id] = old
        self.provider.views[(self.native_id, 'r6')] = old
        first = t.turns(self.root, self.directory, limit=2)
        self.assertEqual([turn.id for turn in first.turns], ['r0', 'r1'])

        self.provider.views[self.native_id] = replace(view, history=(0, 1, 2, 3, 4, 5, 7), history_version=1)
        with self.assertRaises(t.Changed) as lost:
            t.turns(self.root, self.directory, after=first.next)
        self.assertEqual(lost.exception.reason, 'diverged')
        saved = t._unpack(lost.exception.resume, t.CURSOR_PREFIX)
        self.assertEqual((saved['t'], saved['e']), ('r1', 'before'))
        restarted = t.turns(self.root, self.directory, after=lost.exception.resume)
        self.assertEqual([turn.id for turn in restarted.turns], ['r1', 'r2', 'r4'])

        with self.assertRaises(t.Changed) as row:
            t.rows(self.root, self.directory, after=first.next, history=True, bodies=False)
        self.assertEqual(row.exception.reason, 'diverged')
        self.assertIsNotNone(row.exception.resume)

        # Rewind again before the follower uses its turn-page resume.
        self.provider.views[(self.native_id, 'r1')] = replace(view, history=(0, 1), tip='r1')
        self.provider.views[self.native_id] = replace(view, history=(0, 2, 3, 4, 5, 7), history_version=2)
        with self.assertRaises(t.Changed) as again:
            t.turns(self.root, self.directory, after=lost.exception.resume)
        self.assertEqual(again.exception.reason, 'diverged')
        resumed = t.turns(self.root, self.directory, after=again.exception.resume)
        self.assertEqual([turn.id for turn in resumed.turns], ['r2', 'r4'])

        # Reusing the discarded output's ref for a new row cannot hide either intervening prompt.
        reused = replace(old, source=replace(old.source, refs_reused=True))
        self.provider.views[self.native_id] = reused
        first_reused = t.turns(self.root, self.directory, limit=2)
        rows = (*reused.rows[:6], replace(reused.rows[6], ref=None), replace(reused.rows[7], ref='r6'))
        self.provider.views[self.native_id] = replace(
            reused, rows=rows, history=(0, 1, 2, 3, 4, 5, 7), history_version=3)
        with self.assertRaises(t.Changed) as changed_reused:
            t.turns(self.root, self.directory, after=first_reused.next)
        self.assertEqual(changed_reused.exception.reason, 'diverged')
        self.assertIsNone(changed_reused.exception.resume)
        resumed = t.turns(self.root, self.directory, after=changed_reused.exception.resume)
        self.assertEqual([turn.id for turn in resumed.turns], ['r0', 'r1', 'r2', 'r4'])

    def test_reused_refs_restart_when_a_rewind_can_shorten_an_earlier_prompt(self):
        """A discarded command can hide the later rows lost by an earlier prompt turn."""
        facts = self.set_rows(['prompt', 'response', 'command', 'command_output', 'response', 'response',
                               'prompt', 'response', 'prompt', 'response'])
        view = self.provider.views[self.native_id]
        old = replace(view, source=replace(view.source, refs_reused=True), history=tuple(range(8)), tip='r7')
        self.provider.views[self.native_id] = old
        page = t.turns(self.root, self.directory)
        self.assertEqual([(turn.id, turn.rows) for turn in page.turns], [('r0', 4), ('r2', 2), ('r6', 2)])
        self.assertNotIn('l', t._unpack(page.next, t.CURSOR_PREFIX))

        rows = (*facts[:2], *(replace(row, ref=None) for row in facts[2:8]),
                replace(facts[8], ref='r2'), replace(facts[9], ref='r3'))
        self.provider.views[self.native_id] = replace(old, rows=rows, history=(0, 1, 8, 9), tip='r3', history_version=1)
        with self.assertRaises(t.Changed) as cut:
            t.turns(self.root, self.directory, after=page.next)
        self.assertEqual((cut.exception.reason, cut.exception.resume), ('diverged', None))
        resumed = t.turns(self.root, self.directory, after=cut.exception.resume)
        self.assertEqual([(turn.id, turn.rows) for turn in resumed.turns], [('r0', 2), ('r2', 2)])

    def test_reused_refs_cannot_resume_when_a_turn_cursor_row_survives_its_turn(self):
        """A surviving row cannot prove which previous turn owned it once its opener is gone."""
        facts = self.set_rows(['prompt', 'response', 'prompt', 'response'])
        view = self.provider.views[self.native_id]
        old = replace(view, source=replace(view.source, refs_reused=True))
        self.provider.views[self.native_id] = old
        page = t.turns(self.root, self.directory)
        rows = (*facts[:2], replace(facts[2], ref=None), facts[3])
        self.provider.views[self.native_id] = replace(old, rows=rows, history=(0, 1, 3), history_version=1)
        with self.assertRaises(t.Changed) as reshaped:
            t.turns(self.root, self.directory, after=page.next)
        self.assertEqual((reshaped.exception.reason, reshaped.exception.resume), ('diverged', None))

    def test_forward_turn_resume_replays_a_turn_shortened_by_a_rewind(self):
        """A cursor past the cut must replay a shortened turn, without skipping the first new prompt."""
        self.set_rows(['prompt', 'response', 'prompt', 'response', 'response',
                       'prompt', 'response', 'prompt', 'prompt', 'response'])
        view = self.provider.views[self.native_id]
        old = replace(view, history=tuple(range(7)), tip='r6')
        self.provider.views[self.native_id] = old
        self.provider.views[(self.native_id, 'r6')] = old
        self.provider.views[(self.native_id, 'r5')] = replace(view, history=tuple(range(6)), tip='r5')
        saved = t.turns(self.root, self.directory, limit=3)
        self.assertEqual([(turn.id, turn.rows) for turn in saved.turns], [('r0', 2), ('r2', 3), ('r5', 2)])

        for kept, expected in ((4, [('r2', 2), ('r7', 1), ('r8', 2)]), (5, [('r7', 1), ('r8', 2)])):
            with self.subTest(kept=kept):
                self.provider.views[self.native_id] = replace(
                    view, history=(*range(kept), 7, 8, 9), history_version=1)
                with self.assertRaises(t.Changed) as lost:
                    t.turns(self.root, self.directory, after=saved.next)
                self.assertEqual(lost.exception.reason, 'diverged')
                page = t.turns(self.root, self.directory, after=lost.exception.resume)
                self.assertEqual([(turn.id, turn.rows) for turn in page.turns], expected)

    def test_turn_page_detects_a_cut_past_its_own_row(self):
        """A command cursor must notice that the earlier prompt turn lost its later response."""
        self.set_rows(['prompt', 'response', 'command', 'command_output', 'response', 'prompt', 'response'])
        view = self.provider.views[self.native_id]
        old = replace(view, history=tuple(range(5)), tip='r4')
        self.provider.views[(self.native_id, 'r4')] = old
        for reused in (False, True):
            with self.subTest(refs_reused=reused):
                source = replace(old.source, refs_reused=reused)
                self.provider.views[self.native_id] = replace(old, source=source)
                page = t.turns(self.root, self.directory, limit=2)
                cursor = t._unpack(page.next, t.CURSOR_PREFIX)
                self.assertEqual((cursor['p'], cursor['l']), ('3:original', ['4:original', None if reused else 'r4']))
                old_cursor = t._pack(t.CURSOR_PREFIX, {key: value for key, value in cursor.items() if key != 'l'})
                self.assertEqual(t.turns(self.root, self.directory, after=old_cursor).turns, ())
                if not reused:
                    self.provider.views[self.native_id] = replace(
                        view, rows=(*view.rows[:4], replace(view.rows[4], position='4:copied'), *view.rows[5:]))
                    continued = t.turns(self.root, self.directory, after=page.next)
                    self.assertEqual([turn.id for turn in continued.turns], ['r5'])
                self.provider.views[self.native_id] = replace(
                    view, source=source, history=(0, 1, 2, 3, 5, 6), history_version=1)
                with self.assertRaises(t.Changed) as cut:
                    t.turns(self.root, self.directory, after=page.next)
                self.assertEqual(cut.exception.reason, 'diverged')
                if reused:
                    self.assertIsNone(cut.exception.resume)
                else:
                    resumed = t.turns(self.root, self.directory, after=cut.exception.resume)
                    self.assertEqual([(turn.id, turn.rows) for turn in resumed.turns], [('r0', 2), ('r2', 2), ('r5', 2)])
                    self.provider.views[self.native_id] = replace(view, history=(2, 3, 5, 6), history_version=2)
                    with self.assertRaises(t.Changed) as dropped_turn:
                        t.turns(self.root, self.directory, after=page.next)
                    self.assertIsNone(dropped_turn.exception.resume)

                    del self.provider.views[(self.native_id, 'r4')]
                    with self.assertRaises(t.Changed) as unproved:
                        t.turns(self.root, self.directory, after=page.next)
                    self.assertEqual((unproved.exception.reason, unproved.exception.resume), ('diverged', None))
                    # A removed position is different from an old cursor that omitted the position.
                    self.provider.views[self.native_id] = replace(
                        view, rows=(*view.rows[:4], *view.rows[5:]), history=tuple(range(6)))
                    with self.assertRaises(t.Changed) as missing:
                        t.turns(self.root, self.directory, after=page.next)
                    self.assertEqual((missing.exception.reason, missing.exception.resume), ('rewritten', None))

    def test_turn_page_recovers_a_shortened_turn_ending_with_a_ref_less_row(self):
        """A neighboring ref opens the old branch but cannot locate a missing unreferenced row."""
        facts = self.set_rows(['prompt', 'response', 'command', 'command_output', 'response',
                               'meta', 'prompt', 'response'])
        view = replace(self.provider.views[self.native_id],
                       rows=(*facts[:5], replace(facts[5], ref=None), *facts[6:]))
        old = replace(view, history=tuple(range(6)), tip='r4')
        self.provider.views[self.native_id] = old
        self.provider.views[(self.native_id, 'r4')] = old
        page = t.turns(self.root, self.directory, limit=2)
        self.assertEqual(t._unpack(page.next, t.CURSOR_PREFIX)['l'], ['5:original', 'r4', True])

        self.provider.views[self.native_id] = replace(view, history=(0, 1, 2, 3, 6, 7), history_version=1)
        with self.assertRaises(t.Changed) as cut:
            t.turns(self.root, self.directory, after=page.next)
        self.assertEqual(cut.exception.reason, 'diverged')
        resumed = t.turns(self.root, self.directory, after=cut.exception.resume)
        self.assertEqual([(turn.id, turn.rows) for turn in resumed.turns], [('r0', 2), ('r2', 2), ('r6', 2)])

        # A discarded prior ref proves the branch for row paging. Without
        # the last row itself it cannot prove where a turn page ended.
        self.provider.views[(self.native_id, 'r4')] = replace(old, history=tuple(range(5)))
        with self.assertRaises(t.Changed) as truncated:
            t.turns(self.root, self.directory, after=page.next)
        self.assertEqual((truncated.exception.reason, truncated.exception.resume), ('diverged', None))

        # The neighbouring ref survives the cut. A provider may answer with a
        # history that holds it but cannot account for the missing last row.
        fallback = replace(view, history=(0, 1, 2, 3, 4, 6, 7), tip='r4', history_version=1)
        self.provider.views[self.native_id] = fallback
        self.provider.views[(self.native_id, 'r4')] = fallback
        with self.assertRaises(t.Changed) as unproved:
            t.turns(self.root, self.directory, after=page.next)
        self.assertEqual((unproved.exception.reason, unproved.exception.resume), ('diverged', None))

        self.provider.views[self.native_id] = replace(
            view, rows=(*view.rows[:5], *view.rows[6:]), history=tuple(range(7)))
        with self.assertRaises(t.Changed) as missing:
            t.turns(self.root, self.directory, after=page.next)
        self.assertEqual((missing.exception.reason, missing.exception.resume), ('rewritten', None))

    def test_turn_resume_ignores_a_removed_turn_the_follower_never_read(self):
        """An unread prompt removed before a late command output must not force a restart from the beginning."""
        self.set_rows(['prompt', 'command', 'prompt', 'response', 'prompt', 'response',
                       'command_output', 'prompt', 'response'])
        view = self.provider.views[self.native_id]
        old = replace(view, history=tuple(range(7)), tip='r6')
        self.provider.views[self.native_id] = old
        self.provider.views[(self.native_id, 'r6')] = old
        page = t.turns(self.root, self.directory, limit=3)
        self.assertEqual([turn.id for turn in page.turns], ['r0', 'r1', 'r2'])

        self.provider.views[self.native_id] = replace(view, history=(0, 1, 2, 3, 7, 8), history_version=1)
        with self.assertRaises(t.Changed) as cut:
            t.turns(self.root, self.directory, after=page.next)
        self.assertEqual(cut.exception.reason, 'diverged')
        self.assertIsNotNone(cut.exception.resume)
        resumed = t.turns(self.root, self.directory, after=cut.exception.resume)
        self.assertEqual([(turn.id, turn.rows) for turn in resumed.turns], [('r1', 1), ('r2', 2), ('r7', 2)])

    def test_forward_turn_resume_does_not_treat_late_output_as_a_turn_boundary(self):
        """A surviving command output must not make unseen prompt turns count as read."""
        self.set_rows(['prompt', 'response', 'command', 'prompt', 'response', 'prompt', 'command_output', 'response'])
        old = self.provider.views[self.native_id]
        self.provider.views[(self.native_id, 'r2')] = replace(old, history=(0, 1, 2), tip='r2')
        self.provider.views[(self.native_id, 'r6')] = replace(old, history=tuple(range(7)), tip='r6')
        page = t.turns(self.root, self.directory, limit=2)
        self.assertEqual([turn.id for turn in page.turns], ['r0', 'r2'])
        self.provider.views[self.native_id] = replace(old, history=(0, 1, 3, 4, 5, 6, 7), history_version=1)
        with self.assertRaises(t.Changed) as cut:
            t.turns(self.root, self.directory, after=page.next)
        self.assertEqual(cut.exception.reason, 'diverged')
        resumed = t.turns(self.root, self.directory, after=cut.exception.resume)
        self.assertEqual([turn.id for turn in resumed.turns], ['r3', 'r5'])

    def test_turn_cursor_diverges_when_its_row_survives_in_another_turn(self):
        """A follower must see the reshaped turn when the saved turn's opener drops out of history."""
        self.set_rows(['prompt', 'response', 'prompt', 'command', 'command_output', 'response', 'prompt', 'response'])
        first = t.turns(self.root, self.directory, limit=2)
        self.assertEqual([turn.id for turn in first.turns], ['r0', 'r2'])
        old = self.provider.views[self.native_id]
        self.provider.views[self.native_id] = replace(old, history=(0, 1, 3, 4, 5, 6, 7), history_version=1)

        for direction, expected in (
            ('after', [('r0', 3), ('r3', 2), ('r6', 2)]),
            ('before', [('r0', 3), ('r3', 2)]),
        ):
            with self.assertRaises(t.Changed) as caught:
                t.turns(self.root, self.directory, **{direction: first.next})
            self.assertEqual(caught.exception.reason, 'diverged')
            self.assertIsNotNone(caught.exception.resume)
            resumed = t.turns(self.root, self.directory, **{direction: caught.exception.resume})
            self.assertEqual([(turn.id, turn.rows) for turn in resumed.turns], expected)

        # A later command output can join a turn that opened before the containing turn.
        self.set_rows(['prompt', 'command', 'response', 'prompt', 'command_output'])
        first = t.turns(self.root, self.directory, limit=1)
        old = self.provider.views[self.native_id]
        self.provider.views[self.native_id] = replace(old, history=(1, 2, 3, 4), history_version=1)
        with self.assertRaises(t.Changed) as caught:
            t.turns(self.root, self.directory, after=first.next)
        self.assertIsNotNone(caught.exception.resume)
        resumed = t.turns(self.root, self.directory, after=caught.exception.resume)
        self.assertEqual([(turn.id, turn.rows) for turn in resumed.turns], [('r1', 2), ('preamble', 1), ('r3', 1)])

        saved = t._unpack(first.next, t.CURSOR_PREFIX)
        for override in ({'e': 'wrong'}, {'a': str(uuid4())}):
            bad = t._pack(t.CURSOR_PREFIX, {**saved, **override})
            with self.assertRaises(ValueError) as rejected:
                t.turns(self.root, self.directory, after=bad)
            self.assertNotIsInstance(rejected.exception, t.Changed)

    def test_turns_group_only_labels_and_need_native_end_evidence(self):
        """A mid-turn command must not take the prompt's later response or mark that prompt finished from idle status."""
        facts = self.set_rows(['meta', 'prompt', 'response', 'command', 'command_output', 'compaction', 'response'])
        old = self.provider.views[self.native_id]
        facts = tuple(replace(r, command='/compact', args='keep tests') if i == 3 else r for i, r in enumerate(facts))
        self.provider.views[self.native_id] = replace(old, rows=facts)
        info = t.info(self.root, self.directory)
        page = t.turns(self.root, self.directory)
        self.assertEqual([(r.id, r.kind, r.rows, r.finished) for r in page.turns],
                         [('preamble', 'preamble', 1, None), ('r1', 'prompt', 3, False), ('r3', 'command', 3, True)])
        self.assertEqual((page.turns[2].command, page.turns[2].args), ('/compact', 'keep tests'))
        self.assertEqual(info.turns, 3)
        self.assertEqual([row.turn for row in t.rows(self.root, self.directory).rows],
                         ['preamble', 'r1', 'r1', 'r3', 'r3', 'r3', 'r1'])
        self.assertEqual(info.context_start, info.start)
        self.assertEqual([r.id for r in t.turns(self.root, self.directory, before=info.end).turns],
                         ['preamble', 'r1', 'r3'])
        self.assertEqual([r.ref for r in t.turn(self.root, self.directory, 'r1', after=page.turns[1].start).rows],
                         ['r1', 'r2', 'r6'])
        prompt = t.turn(self.root, self.directory, 'r1', limit=2)
        self.assertEqual([r.ref for r in prompt.rows], ['r1', 'r2'])
        self.assertEqual([r.ref for r in t.turn(self.root, self.directory, 'r1', after=prompt.next).rows], ['r6'])
        first = t.turns(self.root, self.directory, limit=2)
        second = t.turns(self.root, self.directory, after=first.next)
        self.assertEqual([r.id for r in second.turns], ['r3'])
        self.assertEqual([r.id for r in t.turns(self.root, self.directory, before=second.previous).turns], ['preamble', 'r1'])
        for at, expected in ((None, None), ('not-time', None), ('2026-10-25T10:06:00', None),
                             ('2026-10-25T10:00:00Z', False), ('2026-10-25T10:06:00Z', True)):
            with self.subTest(at):
                self.provider.views[self.native_id] = replace(old, rows=(*facts[:-1], replace(facts[-1], ends_turn=True, at=at)))
                self.assertEqual(t.turns(self.root, self.directory).turns[1].finished, expected)
        self.set_rows(['prompt', 'response', 'prompt'])
        self.assertEqual([r.finished for r in t.turns(self.root, self.directory).turns], [True, False])
        self.set_rows(['prompt', 'response'], refs=False)
        no_ref = t.turns(self.root, self.directory).turns[0]
        self.assertTrue(no_ref.id.startswith('@' + t.CURSOR_PREFIX))
        self.assertEqual(t.turn(self.root, self.directory, no_ref.id).rows[0].ref, None)
        for labels, history, expected in (
            (['command', 'meta', 'command_output', 'command', 'meta', 'prompt', 'response'], None,
             [('r0', 'command', 2), ('preamble', 'preamble', 2), ('r3', 'command', 1), ('r5', 'prompt', 2)]),
            (['meta', 'prompt', 'command', 'response'], [2, 0, 3, 1],
             [('r2', 'command', 1), ('preamble', 'preamble', 2), ('r1', 'prompt', 1)]),
        ):
            with self.subTest('preamble after the first command', history=history):
                self.set_rows(labels, history=history)
                grouped = t.turns(self.root, self.directory)
                self.assertEqual([(r.id, r.kind, r.rows) for r in grouped.turns], expected)
                first = t.turns(self.root, self.directory, limit=1)
                following = t.turns(self.root, self.directory, after=first.next, limit=1)
                self.assertEqual((first.turns[0].id, following.turns[0].id), (expected[0][0], 'preamble'))
                previous = t.turns(self.root, self.directory, before=following.previous)
                self.assertEqual([r.id for r in previous.turns], [expected[0][0]])

    def test_generations_are_explicit_and_old_cursors_cannot_select_them(self):
        """A /clear can otherwise make an old cursor silently read the previous conversation or the caller's home."""
        original = t.info(self.root, self.directory)
        old_page = t.rows(self.root, self.directory)
        new_id = str(uuid4())
        self.provider.views[new_id] = self.provider.views[self.native_id]
        agents.rebind_session(self.root, self.directory.name, self.native_id, new_id, 'clear', 'launch', home=self.home)
        current = t.info(self.root, self.directory)
        self.assertEqual([(r.native_id, r.reason, r.readable) for r in current.earlier], [(self.native_id, 'clear', True)])
        self.assertEqual(current.earlier[0].generation, original.generation)
        for selected, expected in ((None, current.generation), (original.generation, original.generation)):
            page = t.turns(self.root, self.directory, generation=selected)
            self.assertTrue(all(t._unpack(turn.start, t.CURSOR_PREFIX)['g'] == expected for turn in page.turns))
        with self.assertRaises(t.Changed) as replaced:
            t.rows(self.root, self.directory, after=old_page.next)
        self.assertEqual((replaced.exception.reason, replaced.exception.resume), ('replaced', current.start))
        old = t.rows(self.root, self.directory, generation=original.generation)
        self.assertEqual(old.generation, original.generation)
        duplicate = self.root / 'state' / 'agents' / str(uuid4())
        write(duplicate / 'properties.json', {**read(self.directory / 'properties.json'), 'id': duplicate.name,
              'name': 'conflicting old owner', 'native_session_id': self.native_id})
        with self.assertRaises(t.Unavailable):
            t.rows(self.root, self.directory, generation=original.generation)
        (duplicate / 'properties.json').unlink()
        duplicate.rmdir()
        with self.assertRaisesRegex(ValueError, 'another generation'):
            t.rows(self.root, self.directory, generation=original.generation, after=current.start)
        self.assertEqual(t.info(self.root, self.directory, generation=t._pack(t.GENERATION_PREFIX, {'bad': True})).state,
                         'unavailable')

    def test_snapshot_refuses_busy_changed_damaged_foreign_and_unowned_records(self):
        """A transcript's content must never be exposed under another agent, generation or caller-selected home."""
        original = read(self.directory / 'properties.json')
        token = t.info(self.root, self.directory).start
        foreign = t._unpack(token, t.CURSOR_PREFIX)
        foreign['a'] = str(uuid4())
        with self.assertRaisesRegex(ValueError, 'another agent'):
            t.rows(self.root, self.directory, after=t._pack(t.CURSOR_PREFIX, foreign))
        with (self.directory / '.launch.lock').open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(t.Retry, "agent's launch lock is busy"):
                t.rows(self.root, self.directory)
        with patch.object(t.native, 'session_snapshot',
                          side_effect=ValueError('Launch changed while reading native session identity; retry')):
            with self.assertRaisesRegex(t.Retry, 'transcript is temporarily unavailable'):
                t.rows(self.root, self.directory)
        self.provider.during_body = lambda: write(self.directory / 'runtime.json', {'launch_id': 'new-launch'})
        with self.assertRaises(t.Retry):
            t.rows(self.root, self.directory)
        self.provider.during_body = None
        write(self.directory / 'runtime.json', {'launch_id': 'launch'})
        with (self.root / 'state' / '.sessions.lock').open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(t.Retry):
                t.rows(self.root, self.directory)
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': '/not-recorded', 'MV2_AGENT_DIR': '/another-agent'}):
            write(self.directory / 'properties.json', {k: v for k, v in original.items() if k != 'native_session_home'})
            self.assertEqual(t.info(self.root, self.directory).state, 'unavailable')
            with self.assertRaises(t.Unavailable):
                t.rows(self.root, self.directory)
        with patch.dict(os.environ, {'MV2_AGENT_DIR': str(self.directory)}):
            own = t.info(self.root, self.directory)
            self.assertEqual(own.state, 'supported')
            self.assertNotIn('native_session_home', read(self.directory / 'properties.json'))
        # A storage map proves the same home without borrowing this process's environment.
        write(self.directory / 'properties.json', {**{k: v for k, v in original.items() if k != 'native_session_home'},
              'native_storage_environment': {'CLAUDE_CONFIG_DIR': self.home}})
        with patch.dict(os.environ, {'MV2_AGENT_DIR': '/not-this-agent', 'CLAUDE_CONFIG_DIR': '/not-recorded'}):
            self.assertEqual(t.info(self.root, self.directory).state, 'supported')
        write(self.directory / 'properties.json', original)
        good = self.provider.views[self.native_id]
        self.provider.views[self.native_id] = replace(good, source=replace(good.source, home='/another-home'))
        self.assertEqual(t.info(self.root, self.directory).state, 'unavailable')
        self.provider.views[self.native_id] = good
        self.assertEqual(own.generation, t.info(self.root, self.directory).generation)
        with within('observe', 'fixture'):
            self.assertEqual(t.info(self.root, self.directory).state, 'supported')
        # There is no transport or mutation surface for a provider to use.
        with patch.object(t, 'READ_SECONDS', -1):
            with self.assertRaises(t.Retry):
                t.rows(self.root, self.directory)
        reader = t._snapshot(self.root, self.directory).reader
        self.assertFalse(any(hasattr(reader, name) for name in ('request', 'rpc', 'command', 'write_lines', 'start', 'stop')))
        for name in ('runtime.json', 'sessions.jsonl'):
            path = self.directory / name
            before = path.read_bytes() if path.exists() else None
            path.write_text('{')
            try:
                result = t.info(self.root, self.directory)
                self.assertNotEqual(result.state, 'supported')
                self.assertIn(name, result.reason)
            finally:
                path.write_bytes(before) if before is not None else path.unlink()
        other = self.root / 'state' / 'agents' / str(uuid4())
        write(other / 'properties.json', {**original, 'id': other.name, 'name': 'other'})
        self.assertEqual(t.info(self.root, self.directory).state, 'unavailable')
        (other / 'properties.json').unlink()
        other.rmdir()
        gone = self.directory.with_name(str(uuid4()))
        self.directory.rename(gone)
        with self.assertRaises(AgentGone):
            t.info(self.root, self.directory)

    def test_observed_clear_is_reconciled_before_a_lock_free_read(self):
        """Observe may journal a proved /clear, but no native command or caller storage can choose the new binding."""
        before = t.info(self.root, self.directory)
        new_id = str(uuid4())
        self.provider.views[new_id] = self.provider.views[self.native_id]
        self.provider.observation = ObservedBinding(native_id=new_id, home=self.home, evidence='fixture')
        after = t.info(self.root, self.directory)
        self.assertEqual((after.state, after.native_id), ('supported', new_id))
        self.assertEqual(after.earlier[0].generation, before.generation)
        journal = sessions.journal(self.directory)
        self.assertEqual((len(journal), journal[0]['reason']), (1, 'detected'))
        page = t.rows(self.root, self.directory)
        self.assertEqual(len(page.rows), 4)
        self.assertEqual(len(sessions.journal(self.directory)), 1)

    def test_navigation_fences_current_reads_but_retains_explicit_earlier_history(self):
        """A current cursor must not cross a switch, while an explicitly chosen earlier conversation remains readable."""
        old = t.info(self.root, self.directory)
        new_id = str(uuid4())
        self.provider.views[new_id] = self.provider.views[self.native_id]
        stale = read(self.directory / 'runtime.json')
        agents.update_runtime(self.directory, 'launch', navigation={'state': 'admitted'})
        self.provider.observation = ObservedBinding(native_id=new_id, home=self.home, evidence='fixture')
        from multiverse.runtime import native, navigation
        with self.assertRaises(navigation.Switching):
            native.session_snapshot(self.root, self.directory, read(self.directory / 'properties.json'),
                                    stale, adapter=self.provider)
        self.assertFalse((self.directory / 'sessions.jsonl').exists())
        write(self.directory / 'runtime.json', stale)
        self.provider.observation = None
        agents.rebind_session(self.root, self.directory.name, self.native_id, new_id, 'new', 'launch', home=self.home)
        with self.assertRaises(t.Changed) as changed:
            t.rows(self.root, self.directory, after=old.start)
        self.assertEqual(changed.exception.reason, 'replaced')
        facts = read(self.directory / 'runtime.json')
        agents.update_runtime(self.directory, 'launch', navigation={'state': 'admitted'})
        with self.assertRaises(t.Retry):
            t.rows(self.root, self.directory)
        self.assertEqual(t.info(self.root, self.directory, generation=old.generation).state, 'supported')
        earlier = t.rows(self.root, self.directory, generation=old.generation)
        self.assertEqual(earlier.generation, old.generation)
        self.assertEqual(len(earlier.rows), 4)
        write(self.directory / 'runtime.json', facts)
        def fence_during_body():
            agents.update_runtime(self.directory, 'launch', navigation={'state': 'admitted'})
        self.provider.during_body = fence_during_body
        with self.assertRaises(t.Retry):
            t.rows(self.root, self.directory)
        # Returning to the same ID still invalidates an in-flight current read.
        write(self.directory / 'runtime.json', facts)
        self.provider.during_body = lambda: agents.update_runtime(self.directory, 'launch', session_generation=2)
        with self.assertRaises(t.Retry):
            t.rows(self.root, self.directory)

    def test_a_rewrite_during_body_read_returns_a_safe_resume_without_native_content(self):
        """A page cannot combine old facts with rewritten bodies or leak a provider exception containing transcript text."""
        page = t.rows(self.root, self.directory, limit=1)
        def rewrite():
            old = self.provider.views[self.native_id]
            self.provider.views[self.native_id] = replace(old, rows=tuple(
                replace(r, position=r.position + '-rewrite') for r in old.rows))
            self.provider.during_body = None
            raise TranscriptRowsChanged()
        self.provider.during_body = rewrite
        with self.assertRaises(t.Changed) as caught:
            t.rows(self.root, self.directory, after=page.next)
        self.assertEqual(caught.exception.reason, 'rewritten')
        self.assertEqual([r.ref for r in t.rows(self.root, self.directory, after=caught.exception.resume).rows],
                         ['r1', 'r2', 'r3'])
        self.provider.during_body = rewrite
        with self.assertRaises(t.Changed) as start:
            t.rows(self.root, self.directory)
        self.assertIsNone(start.exception.resume)
        def failure():
            raise RuntimeError('private native content')
        self.provider.during_body = failure
        with self.assertRaises(t.Unavailable) as failed:
            t.rows(self.root, self.directory)
        self.assertNotIn('private native content', str(failed.exception))

    def test_explicit_boundaries_cross_off_history_metadata_without_false_divergence(self):
        """A tail or previous-page cursor must not name an off-history neighbour and reject an unchanged history."""
        self.set_rows(['prompt', 'meta', 'response', 'meta'], history=[0, 2], context_from=1)
        before = t.info(self.root, self.directory)
        tail = t.rows(self.root, self.directory, before=before.end, history=True, limit=1)
        self.assertEqual([r.ref for r in tail.rows], ['r2'])
        earlier = t.rows(self.root, self.directory, before=tail.previous, history=True)
        self.assertEqual([r.ref for r in earlier.rows], ['r0'])
        self.assertEqual([r.ref for r in t.rows(self.root, self.directory, after=before.context_start, history=True).rows], ['r2'])
        # Both raw and history end cursors pin the old prefix, rather than silently following appends.
        self.set_rows(['prompt', 'meta', 'response', 'meta', 'prompt'], history=[0, 2, 4], context_from=1)
        for history in (False, True):
            with self.subTest(history=history):
                page = t.rows(self.root, self.directory, after=before.end, history=history)
                self.assertEqual([r.ref for r in page.rows], ['r4'])
        # Row-side cursors still detect a real divergence when their own row leaves history.
        old = self.provider.views[self.native_id]
        self.provider.views[(self.native_id, 'r2')] = old
        self.provider.views[self.native_id] = replace(old, history=(0, 4), context_from=1)
        with self.assertRaises(t.Changed) as changed:
            t.rows(self.root, self.directory, before=tail.previous, history=True)
        self.assertEqual(changed.exception.reason, 'diverged')

    def test_refs_reused_disables_ref_based_resume_on_rewrite_and_divergence(self):
        """A source that reuses refs after a rewind must return resume=None on both rewrite and divergence rather than guessing by ref."""
        def _make_view(specs, *, history=None, refs_reused=True):
            rows = tuple(
                RowFact(position=pos, size=10, kind=kind, label=label, ref=ref, at=f'2026-12-13T00:00:0{i}Z')
                for i, (pos, kind, label, ref) in enumerate(specs)
            )
            hist = tuple(range(len(rows))) if history is None else tuple(history)
            return TranscriptView(
                source=TranscriptSource(state='supported', home=self.home, format='v', refs_reused=refs_reused),
                rows=rows, history=hist, context_from=0,
                tip=rows[hist[-1]].ref if hist else None, gap=None, history_version=1,
            )

        # 1. _rewrite path: 6 steps, cursor at end, rewind to step-1, 3 new prompts reusing step-2..step-7.
        old_specs = [
            ('A:0', 'user', 'prompt', 'step-0'), ('A:1', 'assistant', 'response', 'step-1'),
            ('A:2', 'user', 'prompt', 'step-2'), ('A:3', 'assistant', 'response', 'step-3'),
            ('A:4', 'user', 'prompt', 'step-4'), ('A:5', 'assistant', 'response', 'step-5'),
        ]
        new_specs = [
            ('A:0', 'user', 'prompt', 'step-0'), ('A:1', 'assistant', 'response', 'step-1'),
            ('B:2', 'user', 'prompt', 'step-2'), ('B:3', 'assistant', 'response', 'step-3'),
            ('B:4', 'user', 'prompt', 'step-4'), ('B:5', 'assistant', 'response', 'step-5'),
            ('B:6', 'user', 'prompt', 'step-6'), ('B:7', 'assistant', 'response', 'step-7'),
        ]
        self.provider.views[self.native_id] = _make_view(old_specs, refs_reused=True)
        self.provider.bodies = [{'text': f'row-{i}'} for i in range(10)]
        at_turns = t.turns(self.root, self.directory).next
        at_rows = t.rows(self.root, self.directory, history=True).next

        self.provider.views[self.native_id] = _make_view(new_specs, refs_reused=True)
        for reader_call in (
            lambda: t.turns(self.root, self.directory, after=at_turns),
            lambda: t.rows(self.root, self.directory, after=at_rows, history=True),
        ):
            with self.assertRaises(t.Changed) as rew:
                reader_call()
            self.assertEqual((rew.exception.reason, rew.exception.resume), ('rewritten', None))
        # Starting over reads all three new prompts; explicit plain ref still resolves on the current view.
        self.assertEqual([turn.id for turn in t.turns(self.root, self.directory).turns],
                         ['step-0', 'step-2', 'step-4', 'step-6'])
        self.assertEqual([turn.id for turn in t.turns(self.root, self.directory, after='step-2').turns],
                         ['step-4', 'step-6'])

        # With refs_reused=False, _rewrite keeps the existing ref-based resume behavior.
        self.provider.views[self.native_id] = _make_view(new_specs, refs_reused=False)
        with self.assertRaises(t.Changed) as stable_rew:
            t.rows(self.root, self.directory, after=at_rows, history=True)
        self.assertEqual(stable_rew.exception.reason, 'rewritten')
        self.assertIsNotNone(stable_rew.exception.resume)

        # 2. _resolve diverged path: saved position stays in rows but leaves history; a reused nearest ref
        #    must NOT trigger a historical-view lookup, resuming from stored order instead.
        combined_specs = [
            ('A:0', 'user', 'prompt', 'step-0'), ('A:1', 'assistant', 'response', 'step-1'),
            ('A:5', 'assistant', 'response', None),
            ('B:2', 'user', 'prompt', 'step-2'), ('B:5', 'assistant', 'response', 'step-5'),
        ]
        # Give the old view A:5 with ref='step-5', then move A:5 off history while new B:5 reuses ref='step-5'.
        old_div_specs = [
            ('A:0', 'user', 'prompt', 'step-0'), ('A:1', 'assistant', 'response', 'step-1'),
            ('A:5', 'assistant', 'response', 'step-5'),
        ]
        self.provider.views[self.native_id] = _make_view(old_div_specs, refs_reused=True)
        cur_old = t.rows(self.root, self.directory, history=True).next
        end_old = t.info(self.root, self.directory).end

        new_div_view = _make_view(combined_specs, history=(0, 1, 3, 4), refs_reused=True)
        self.provider.views[self.native_id] = new_div_view
        self.provider.views[(self.native_id, 'step-5')] = new_div_view  # trap: reused ref points at the NEW branch!
        seen_tips = []
        orig_view = self.provider.transcript_view

        def _spy_view(session, *, tip=None, reader=None):
            if tip is not None:
                seen_tips.append(tip)
            return orig_view(session, tip=tip, reader=reader)

        # 2a. Discarded line at last_kept+1 is 'response' (cut inside step-0, both with replacement turns and
        #     before any replacement rows arrive): restarts before step-0 with no tip lookup.
        with patch.object(self.provider, 'transcript_view', side_effect=_spy_view):
            with self.assertRaises(t.Changed) as div:
                t.rows(self.root, self.directory, after=cur_old, history=True)
        self.assertEqual(div.exception.reason, 'diverged')
        self.assertEqual(seen_tips, [])
        self.assertEqual([r.ref for r in t.rows(self.root, self.directory, after=div.exception.resume, history=True).rows],
                         ['step-0', 'step-1', 'step-2', 'step-5'])
        self.assertEqual([turn.id for turn in t.turns(self.root, self.directory, after=div.exception.resume).turns],
                         ['step-0', 'step-2'])
        self.provider.views[self.native_id] = _make_view(combined_specs[:3], history=(0, 1), refs_reused=True)
        with self.assertRaises(t.Changed) as cut_only_div:
            t.turns(self.root, self.directory, after=cur_old)
        self.assertEqual(cut_only_div.exception.reason, 'diverged')
        self.assertEqual([turn.id for turn in t.turns(self.root, self.directory, after=cut_only_div.exception.resume).turns],
                         ['step-0'])
        # A fresh info().end minted while the raw tail is already off history must NOT raise diverged on the same view,
        # and still reads new turns/rows appended later (keeping raw-row end semantics too).
        fresh_end = t.info(self.root, self.directory).end
        self.assertTrue(t._unpack(fresh_end, t.CURSOR_PREFIX).get('d') is True)
        bad_d = t._pack(t.CURSOR_PREFIX, {**t._unpack(fresh_end, t.CURSOR_PREFIX), 'd': 1})
        with self.assertRaises(ValueError):
            t.rows(self.root, self.directory, after=bad_d, history=True)
        self.assertEqual(t.turns(self.root, self.directory, after=fresh_end).turns, ())
        self.assertEqual(t.rows(self.root, self.directory, after=fresh_end, history=True).rows, ())
        self.assertEqual(t.rows(self.root, self.directory, after=fresh_end, history=False).rows, ())
        self.provider.views[self.native_id] = _make_view(combined_specs[:3], history=(0, 1), refs_reused=False)
        self.assertNotIn('d', t._unpack(t.info(self.root, self.directory).end, t.CURSOR_PREFIX))
        self.provider.views[self.native_id] = new_div_view
        self.assertEqual([turn.id for turn in t.turns(self.root, self.directory, after=fresh_end).turns], ['step-2'])
        self.assertEqual([r.ref for r in t.rows(self.root, self.directory, after=fresh_end, history=True).rows],
                         ['step-2', 'step-5'])
        self.assertEqual([r.ref for r in t.rows(self.root, self.directory, after=fresh_end, history=False).rows],
                         ['step-2', 'step-5'])

        # 2b. Clean cut between turns (discarded line at last_kept+1 is 'prompt'): resumes right after step-1.
        clean_specs = [
            ('A:0', 'user', 'prompt', 'step-0'), ('A:1', 'assistant', 'response', 'step-1'),
            ('A:5', 'user', 'prompt', None),
            ('B:2', 'user', 'prompt', 'step-2'), ('B:5', 'assistant', 'response', 'step-5'),
        ]
        self.provider.views[self.native_id] = _make_view(clean_specs, history=(0, 1, 3, 4), refs_reused=True)
        for cursor in (cur_old, end_old):
            with self.assertRaises(t.Changed) as clean_div:
                t.turns(self.root, self.directory, after=cursor)
            self.assertEqual(clean_div.exception.reason, 'diverged')
            self.assertEqual([turn.id for turn in t.turns(self.root, self.directory, after=clean_div.exception.resume).turns],
                             ['step-2'])
            self.assertEqual([r.ref for r in t.rows(self.root, self.directory, after=clean_div.exception.resume, history=True).rows],
                             ['step-2', 'step-5'])

        # 2c. Retained turn continues past the cut (replacement rows inside step-0): both row/turn cursors and
        #     info().end restart before step-0 so turns() never skips the replacement part.
        cont_specs = [
            ('A:0', 'user', 'prompt', 'step-0'), ('A:1', 'assistant', 'response', 'step-1'),
            ('A:5', 'tool', 'tool_result', None),
            ('B:2', 'tool', 'tool_result', 'step-2'), ('B:3', 'assistant', 'response', 'step-3'),
        ]
        self.provider.views[self.native_id] = _make_view(cont_specs, history=(0, 1, 3, 4), refs_reused=True)
        for cursor in (cur_old, end_old):
            with self.assertRaises(t.Changed) as cont_div:
                t.turns(self.root, self.directory, after=cursor)
            self.assertEqual(cont_div.exception.reason, 'diverged')
            self.assertEqual([turn.id for turn in t.turns(self.root, self.directory, after=cont_div.exception.resume).turns],
                             ['step-0'])
            self.assertEqual([r.ref for r in t.rows(self.root, self.directory, after=cont_div.exception.resume, history=True).rows],
                             ['step-0', 'step-1', 'step-2', 'step-3'])

        # 2d. Unprovable cases (cut before row 0, overlapping command spanning cut, non-monotonic history) give resume=None.
        overlap_specs = [
            ('A:0', 'user', 'prompt', 'step-0'), ('A:1', 'cmd', 'command', 'step-1'),
            ('A:5', 'assistant', 'response', None),
            ('B:2', 'assistant', 'response', 'step-2'),
        ]
        for label, specs, hist in (
            ('before-row-0', [('A:5', 'user', 'prompt', None), ('B:0', 'user', 'prompt', 'step-0')], (1,)),
            ('overlapping-group', overlap_specs, (0, 1, 3)),
            ('non-monotonic-history', clean_specs, (1, 0, 3, 4)),
        ):
            self.provider.views[self.native_id] = _make_view(specs, history=hist, refs_reused=True)
            for cursor in (cur_old, end_old):
                with self.assertRaises(t.Changed) as none_div:
                    t.rows(self.root, self.directory, after=cursor, history=True)
                self.assertEqual((none_div.exception.reason, none_div.exception.resume), ('diverged', None), label)

        # With refs_reused=False, _resolve keeps the existing common-position resume via tip lookup.
        stable_div_view = _make_view(combined_specs, history=(0, 1, 3, 4), refs_reused=False)
        self.provider.views[self.native_id] = stable_div_view
        self.provider.views[(self.native_id, 'step-5')] = _make_view(old_div_specs, refs_reused=False)
        with self.assertRaises(t.Changed) as stable_div:
            t.rows(self.root, self.directory, after=cur_old, history=True)
        self.assertEqual(stable_div.exception.reason, 'diverged')
        self.assertIsNotNone(stable_div.exception.resume)
        self.assertEqual([r.ref for r in t.rows(self.root, self.directory, after=stable_div.exception.resume, history=True).rows],
                         ['step-2', 'step-5'])

    def test_grouping_version_announces_grown_turn_on_upgrade_without_false_alarms(self):
        """A Claude cursor from an older or absent grouping version whose turn gained rows gives diverged once with a resume before that turn across turns() and read_normalized(), while same-version Claude and unversioned Codex/Antigravity cursors stay quiet as running turns grow."""
        from multiverse import harnesses
        from multiverse.harnesses.claude import transcripts as claude_transcripts
        from multiverse.runtime import normalization

        claude_ad = self._real_harnesses_load(self.root, 'claude')
        codex_ad = self._real_harnesses_load(self.root, 'codex')
        agy_ad = self._real_harnesses_load(self.root, 'agy')
        self.assertEqual(getattr(claude_ad, 'grouping_version', None), claude_transcripts.ROW_DERIVATION)
        self.assertIsNone(getattr(codex_ad, 'grouping_version', None))
        self.assertIsNone(getattr(agy_ad, 'grouping_version', None))

        # 1. Real Claude JSONL matching qa-lifecycle's st3.sh: "one"/reply, joined "first of two"+"second of two"/answer, "three"/reply.
        ag = self.root / 'state' / 'agents' / str(uuid4())
        nid = str(uuid4())
        claude_home = self.work / 'real-claude-home'
        write(ag / 'properties.json', {
            'schema': 1, 'id': ag.name, 'name': 'st3-claude', 'harness': 'claude',
            'workspace': str(self.work), 'native_session_id': nid, 'native_session_home': str(claude_home),
        })
        write(ag / 'runtime.json', {'schema': 1, 'launch_id': str(uuid4()), 'state': 'stopped'})
        proj = claude_home / 'projects' / claude_transcripts.project_key(str(self.work))
        proj.mkdir(parents=True)
        jpath = proj / f'{nid}.jsonl'
        records = [
            {'type': 'user', 'uuid': 'u1', 'parentUuid': None, 'promptId': 'p1', 'sessionId': nid, 'cwd': str(self.work),
             'timestamp': '2026-12-31T00:00:01Z', 'message': {'role': 'user', 'content': 'one'}},
            {'type': 'assistant', 'uuid': 'a1', 'parentUuid': 'u1', 'sessionId': nid, 'cwd': str(self.work),
             'timestamp': '2026-12-31T00:00:02Z',
             'message': {'id': 'm1', 'role': 'assistant', 'model': 'claude-sonnet-5-5',
                         'content': [{'type': 'text', 'text': 'reply to one'}], 'stop_reason': 'end_turn'}},
            {'type': 'user', 'uuid': 'u2', 'parentUuid': 'a1', 'promptId': 'p2', 'sessionId': nid, 'cwd': str(self.work),
             'timestamp': '2026-12-31T00:00:03Z', 'message': {'role': 'user', 'content': 'first of two'}},
            {'type': 'user', 'uuid': 'u3', 'parentUuid': 'u2', 'promptId': 'p3', 'sessionId': nid, 'cwd': str(self.work),
             'timestamp': '2026-12-31T00:00:04Z', 'message': {'role': 'user', 'content': 'second of two'}},
            {'type': 'assistant', 'uuid': 'a2', 'parentUuid': 'u3', 'sessionId': nid, 'cwd': str(self.work),
             'timestamp': '2026-12-31T00:00:05Z',
             'message': {'id': 'm2', 'role': 'assistant', 'model': 'claude-sonnet-5-5',
                         'content': [{'type': 'text', 'text': 'one answer to both'}], 'stop_reason': 'end_turn'}},
            {'type': 'user', 'uuid': 'u4', 'parentUuid': 'a2', 'promptId': 'p4', 'sessionId': nid, 'cwd': str(self.work),
             'timestamp': '2026-12-31T00:00:06Z', 'message': {'role': 'user', 'content': 'three'}},
            {'type': 'assistant', 'uuid': 'a3', 'parentUuid': 'u4', 'sessionId': nid, 'cwd': str(self.work),
             'timestamp': '2026-12-31T00:00:07Z',
             'message': {'id': 'm3', 'role': 'assistant', 'model': 'claude-sonnet-5-5',
                         'content': [{'type': 'text', 'text': 'reply to three'}], 'stop_reason': 'end_turn'}},
        ]
        jpath.write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')

        with patch.object(t.harnesses, 'load', return_value=claude_ad):
            loaded = t._load(self.root, ag)
            # Confirm the pin joins u2 + u3 + a2 into one turn (3 turns total: u1, u2, u4).
            all_turns = t.turns(self.root, ag)
            self.assertEqual([item.id for item in all_turns.turns], ['u1', 'u2', 'u4'])
            self.assertEqual(t._unpack(all_turns.next, t.CURSOR_PREFIX).get('v'), claude_transcripts.ROW_DERIVATION)

            def _old_cursor(ref_id, turn_id, *, version=None):
                idx = loaded.refs[ref_id]
                raw = t._unpack(t._cursor(loaded, idx, history=True, side='after', turn=turn_id, edge='after'), t.CURSOR_PREFIX)
                if version is None:
                    raw.pop('v', None)
                else:
                    raw['v'] = version
                return t._pack(t.CURSOR_PREFIX, raw)

            c1 = _old_cursor('a1', 'u1')
            c2 = _old_cursor('u2', 'u2')
            c2_lower = _old_cursor('u2', 'u2', version=claude_transcripts.ROW_DERIVATION - 1)
            c3 = _old_cursor('a2', 'u3')
            c4 = _old_cursor('a3', 'u4')

            for mode in ('turns', 'norm'):
                read_fn = (lambda cur: t.turns(self.root, ag, after=cur)) if mode == 'turns' else (
                    lambda cur: normalization.read_normalized(self.root, ag, after=cur))
                get_ids = (lambda page: [x.id for x in page.turns]) if mode == 'turns' else (
                    lambda page: [x.id for x in page.transcript.turns])

                with self.subTest(mode=mode, case='after-1'):
                    p1 = read_fn(c1)
                    self.assertEqual(get_ids(p1), ['u2', 'u4'])
                    self.assertEqual(t._unpack(p1.next, t.CURSOR_PREFIX).get('v'), claude_transcripts.ROW_DERIVATION)

                for label, cur in (('after-2-no-v', c2), ('after-2-lower-v', c2_lower), ('after-3-lost', c3)):
                    with self.subTest(mode=mode, case=label):
                        with self.assertRaises(t.Changed) as caught:
                            read_fn(cur)
                        self.assertEqual(caught.exception.reason, 'diverged')
                        self.assertIsNotNone(caught.exception.resume)
                        resumed = read_fn(caught.exception.resume)
                        self.assertEqual(get_ids(resumed), ['u2', 'u4'])
                        self.assertEqual(t._unpack(resumed.next, t.CURSOR_PREFIX).get('v'), claude_transcripts.ROW_DERIVATION)
                        if mode == 'norm':
                            joined = resumed.transcript.turns[0]
                            texts = [p.text for e in joined.entries for p in getattr(e.body, 'parts', ()) if hasattr(p, 'text')]
                            self.assertEqual(texts, ['first of two', 'second of two', 'one answer to both'])

                with self.subTest(mode=mode, case='after-4'):
                    p4 = read_fn(c4)
                    self.assertEqual(get_ids(p4), [])

                # An older-version cursor standing BEFORE a turn (e='before') resolves quietly without diverged.
                b2_raw = t._unpack(t._cursor(loaded, loaded.refs['u2'], history=True, side='before', turn='u2', edge='before'), t.CURSOR_PREFIX)
                b2_raw.pop('v', None)
                b2_no_v = t._pack(t.CURSOR_PREFIX, b2_raw)
                b2_low_v = t._pack(t.CURSOR_PREFIX, {**b2_raw, 'v': claude_transcripts.ROW_DERIVATION - 1})
                for label, bcur in (('before-2-no-v', b2_no_v), ('before-2-lower-v', b2_low_v)):
                    with self.subTest(mode=mode, case=label):
                        pb = read_fn(bcur)
                        self.assertEqual(get_ids(pb), ['u2', 'u4'])

            # 2. Same-version Claude cursor on a running turn that grows: NO diverged.
            jpath_run = proj / f'{nid}.jsonl'
            run_recs = [
                {'type': 'user', 'uuid': 'r1', 'parentUuid': None, 'promptId': 'pr1', 'sessionId': nid, 'cwd': str(self.work),
                 'timestamp': '2026-12-31T00:01:01Z', 'message': {'role': 'user', 'content': 'running prompt'}},
            ]
            jpath_run.write_text(''.join(json.dumps(r) + '\n' for r in run_recs), encoding='utf-8')
            p_cur = t.turns(self.root, ag)
            self.assertEqual(t._unpack(p_cur.next, t.CURSOR_PREFIX).get('v'), claude_transcripts.ROW_DERIVATION)
            old_run_cur_data = t._unpack(p_cur.next, t.CURSOR_PREFIX)
            old_run_cur_data.pop('v', None)
            old_run_cur = t._pack(t.CURSOR_PREFIX, old_run_cur_data)

            # Turn grows with first assistant reply.
            run_recs.append({
                'type': 'assistant', 'uuid': 'ra1', 'parentUuid': 'r1', 'sessionId': nid, 'cwd': str(self.work),
                'timestamp': '2026-12-31T00:01:02Z',
                'message': {'id': 'rm1', 'role': 'assistant', 'model': 'claude-sonnet-5-5',
                            'content': [{'type': 'text', 'text': 'first part'}], 'stop_reason': None},
            })
            jpath_run.write_text(''.join(json.dumps(r) + '\n' for r in run_recs), encoding='utf-8')
            # Same-version cursor stays quiet.
            self.assertEqual(t.turns(self.root, ag, after=p_cur.next).turns, ())
            self.assertEqual(normalization.read_normalized(self.root, ag, after=p_cur.next).transcript.turns, ())

            # 3. Old Claude cursor (no 'v') on that running turn: diverged ONCE, then quiet on further growth.
            with self.assertRaises(t.Changed) as once:
                t.turns(self.root, ag, after=old_run_cur)
            self.assertEqual(once.exception.reason, 'diverged')
            resumed_run = t.turns(self.root, ag, after=once.exception.resume)
            self.assertEqual([x.id for x in resumed_run.turns], ['r1'])
            self.assertEqual(t._unpack(resumed_run.next, t.CURSOR_PREFIX).get('v'), claude_transcripts.ROW_DERIVATION)
            run_recs.append({
                'type': 'assistant', 'uuid': 'ra2', 'parentUuid': 'ra1', 'sessionId': nid, 'cwd': str(self.work),
                'timestamp': '2026-12-31T00:01:03Z',
                'message': {'id': 'rm2', 'role': 'assistant', 'model': 'claude-sonnet-5-5',
                            'content': [{'type': 'text', 'text': 'second part'}], 'stop_reason': 'end_turn'},
            })
            jpath_run.write_text(''.join(json.dumps(r) + '\n' for r in run_recs), encoding='utf-8')
            self.assertEqual(t.turns(self.root, ag, after=resumed_run.next).turns, ())

        # 4. Codex and Antigravity (no grouping_version): "none against none" -> NO diverged as a running turn grows.
        for family in ('codex', 'agy'):
            with self.subTest(family=family):
                self.provider.family = family
                self.set_rows(['prompt'])
                first = t.turns(self.root, self.directory)
                self.assertNotIn('v', t._unpack(first.next, t.CURSOR_PREFIX))
                self.set_rows(['prompt', 'response'])
                self.assertEqual(t.turns(self.root, self.directory, after=first.next).turns, ())

        # 5. Malformed 'v' values in cursors are rejected.
        self.set_rows(['prompt', 'response'])
        base_cur = t._unpack(t.turns(self.root, self.directory).next, t.CURSOR_PREFIX)
        for bad_v in (True, -1, '16', 1.5):
            bad = t._pack(t.CURSOR_PREFIX, {**base_cur, 'v': bad_v})
            with self.assertRaises(ValueError):
                t.turns(self.root, self.directory, after=bad)
        raw_row = t._unpack(t.rows(self.root, self.directory).next, t.CURSOR_PREFIX)
        with self.assertRaises(ValueError):
            t.rows(self.root, self.directory, after=t._pack(t.CURSOR_PREFIX, {**raw_row, 'v': 1}))
