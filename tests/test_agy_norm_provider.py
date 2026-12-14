"""Antigravity normalization through the adapter, core and Plugin API."""
import json
from dataclasses import replace
from unittest.mock import patch

from multiverse import normalized_transcript as n
from multiverse.harnesses.agy import AgyAdapter, db, norm_formats as fmt, norm_read, proto
from multiverse.harnesses.types import (
    NormalizedTurnSlice, NormalizeIncrementalRequest, NormalizeReadRequest, SessionHandle, TargetProvenance,
    TranscriptUnavailable,
)
from multiverse.plugins import api, loader
from multiverse.plugins.testing import PluginTestCase
from multiverse.runtime import normalization, normalized_store, normalized_sync, transcripts
from multiverse.universe import agents

from test_agy_norm_read import ID, META, STATUS, STEP, call, planner, prompt, result, step, system
from test_agy_norm_write import png


FORK = proto.CortexTrajectoryReferenceType.FORK


def _parts(transcript, kind):
    return [entry.body for turn in transcript.turns for entry in turn.entries if entry.kind == kind]


class AgyProviderTests(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.home = self.work.resolve() / 'agy-storage'
        self.conversation = self.home / 'conversations' / f'{ID}.db'
        self.conversation.parent.mkdir(parents=True)
        self.worker = self.agent('worker', harness='agy', native_id=ID, native_session_home=str(self.home),
                                 native_session_provider='agy')
        self.adapter = AgyAdapter.configured('agy', {})

    def _session(self, identity=ID, directory=None):
        directory = directory or self.worker
        props = json.loads((directory / 'properties.json').read_text())
        return SessionHandle(props['id'], 'agy', str(self.work / 'project'), native_id=identity, home=str(self.home))

    def _replace_history(self, rows, *, trajectory=ID, parents=(), identity=ID, parent_conversation=None):
        refs = [db.IndexedBlob(i, proto.CortexTrajectoryReference.build(
            trajectory_id=parent, step_index=keep, reference_type=kind,
            conversation_id=identity if parent_conversation is None else parent_conversation or None,
        ).to_bytes()) for i, (parent, keep, kind) in enumerate(parents)]
        path = self.conversation.with_name(f'{identity}.db')
        path.write_bytes(db.write_database(replace(META, trajectory_id=trajectory, cascade_id=identity),
                                           rows, parent_references=refs))

    def _seed_turns(self, *, logged=True):
        rows, facts = [], []
        image = png(1, 1)
        for number in range(3):
            idx = number * 3
            text = f'question {number}'
            answer = f'answer {number} ' + 'a' * 1100
            media = [{'mime_type': 'image/png', 'inline_data': image}] if number == 0 else []
            rows.extend((prompt(idx, text, media=media), planner(idx + 1, response=answer),
                         step(idx + 2, STEP.DIRECTORY_RULES, ('directory_rules', {'content': f'rules {number}'}))))
            facts.extend((dict(step_index=idx, source='USER_EXPLICIT', type='USER_INPUT', status='DONE', content=text),
                          dict(step_index=idx + 1, source='MODEL', type='PLANNER_RESPONSE', status='DONE', content=answer)))
        self.conversation.write_bytes(db.write_database(META, rows))
        if logged:
            logs = self.home / 'brain' / ID / '.system_generated' / 'logs'
            logs.mkdir(parents=True)
            (logs / 'transcript_full.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in facts))
        return image

    def test_core_paging_uses_db_ranges_and_omits_media_by_request(self):
        """Core cursors must bound DB turns in both directions, including steps absent from the JSONL."""
        image = self._seed_turns()
        options = normalization.options(self.adapter, environment={})
        self.assertEqual((options.read_schema_versions, options.read_catalog_versions,
                          options.write_schema_versions, options.write_catalog_versions), ((1,), (1,), (1,), (1,)))
        whole = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([turn.id for turn in whole.transcript.turns], ['step-0', 'step-3', 'step-6'])
        self.assertEqual(whole.transcript.generation, whole.generation)
        self.assertEqual(whole.transcript.cwd, str(self.work / 'project'))
        self.assertEqual(_parts(whole.transcript, 'prompt')[0].parts[-1].data, image)

        budget = max(len(json.dumps(n.turn_to_data(turn))) for turn in whole.transcript.turns) + 400
        first = normalization.read_normalized(self.root, self.worker, max_bytes=budget)
        self.assertEqual([entry.ref for entry in first.transcript.turns[0].entries], ['step-0', 'step-1', 'step-2'])
        self.assertEqual((len(first.transcript.turns), first.remaining), (1, 2))
        second = normalization.read_normalized(self.root, self.worker, after=first.next, limit=1)
        self.assertEqual([entry.ref for entry in second.transcript.turns[0].entries], ['step-3', 'step-4', 'step-5'])
        back = normalization.read_normalized(self.root, self.worker, before=whole.next, max_bytes=budget)
        self.assertEqual(([turn.id for turn in back.transcript.turns], back.remaining), (['step-6'], 2))
        older = normalization.read_normalized(self.root, self.worker, before=back.previous, max_bytes=budget)
        self.assertEqual([turn.id for turn in older.transcript.turns], ['step-3'])
        empty = normalization.read_normalized(self.root, self.worker, after=whole.next)
        self.assertEqual(empty.transcript.turns, ())
        historical = normalization.read_normalized(self.root, self.worker, tip='step-1')
        self.assertEqual([entry.ref for entry in historical.transcript.turns[0].entries], ['step-0', 'step-1'])

        no_media = normalization.read_normalized(self.root, self.worker, limit=1, include_media=False)
        first_entry = no_media.transcript.turns[0].entries[0]
        self.assertIsNone(first_entry.body.parts[-1].data)
        self.assertIsNone(first_entry.native)

    def test_core_paginates_db_only_conversations(self):
        """A missing JSONL log falls back to the DB for ordinary turns while normalized cursors use DB steps."""
        self._seed_turns(logged=False)
        ordinary = transcripts.turns(self.root, self.worker)
        self.assertEqual([turn.id for turn in ordinary.turns], ['step-0', 'step-3', 'step-6'])
        first = normalization.read_normalized(self.root, self.worker, limit=1)
        self.assertEqual(([turn.id for turn in first.transcript.turns], first.remaining), (['step-0'], 2))
        second = normalization.read_normalized(self.root, self.worker, after=first.next, limit=1)
        self.assertEqual([entry.ref for entry in second.transcript.turns[0].entries], ['step-3', 'step-4', 'step-5'])
        back = normalization.read_normalized(self.root, self.worker, before=second.previous, limit=1)
        self.assertEqual([turn.id for turn in back.transcript.turns], ['step-0'])
        self.assertFalse((self.home / 'brain').exists())

    def test_agy_view_sets_refs_reused_and_suppresses_rewind_resume(self):
        """Antigravity's view sets refs_reused=True so a rewind reusing step numbers never resumes at the wrong row."""
        self._seed_turns(logged=False)
        first = transcripts.turns(self.root, self.worker)
        self.assertEqual([t.id for t in first.turns], ['step-0', 'step-3', 'step-6'])
        rewound = [
            prompt(0, 'question 0'),
            planner(1, response='answer 0'),
            prompt(2, 'rewound one'),
            planner(3, response='rewound reply one'),
            prompt(4, 'rewound two'),
            planner(5, response='rewound reply two'),
        ]
        self.conversation.write_bytes(db.write_database(META, rewound))
        with self.assertRaises(transcripts.Changed) as err:
            transcripts.turns(self.root, self.worker, after=first.next)
        self.assertEqual(err.exception.reason, 'rewritten')
        self.assertIsNone(err.exception.resume)

    def test_view_cache_only_decodes_routing_steps_and_reuses_the_unpinned_index(self):
        """Paging an unchanged DB and JSONL must reuse their view without hashing steps or rereading the log."""
        self._seed_turns()
        original_decode = db.StepRow.decode_payload
        decoded = []

        def routing_only(row):
            self.assertIn(row.step_type, (STEP.USER_INPUT, STEP.SYSTEM_MESSAGE))
            decoded.append(row.idx)
            return original_decode(row)

        log_path = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        with patch.object(db.StepRow, 'decode_payload', routing_only):
            full = self.adapter.normalization_view(self._session())
            self.assertEqual(decoded, [0, 3, 6])
            with patch.object(db, 'open_database', side_effect=AssertionError('cached view reopened SQLite')):
                self.assertIs(self.adapter.normalization_view(self._session()), full)
                pinned = self.adapter.normalization_view(self._session(), tip='step-4')
                self.assertIs(pinned.rows, full.rows)
                self.assertIs(pinned.position_aliases, full.position_aliases)
                self.assertEqual((pinned.tip, pinned.history), ('step-4', tuple(range(5))))
            with log_path.open('a') as log:
                log.write(json.dumps(dict(step_index=8, type='DIRECTORY_RULES', status='DONE')) + '\n')
            caught_up = self.adapter.normalization_view(self._session())
            self.assertGreater(len(caught_up.position_aliases), len(full.position_aliases))
            self.assertEqual(caught_up.rows[8].position, full.rows[8].position)

    def test_db_zero_entry_turn_boundary_resolves_both_cursor_directions(self):
        """A native cursor on an invisible step must still delimit the same stored turn."""
        rows = [prompt(0, 'first'), planner(1, response='answer'),
                step(2, STEP.EPHEMERAL_MESSAGE, ('ephemeral_message', {})),
                prompt(3, 'second'), planner(4, response='answer two')]
        self._replace_history(rows)
        ordinary = transcripts.turns(self.root, self.worker, limit=1)
        normalized = normalization.read_normalized(self.root, self.worker, after=ordinary.next)
        self.assertEqual([turn.id for turn in normalized.transcript.turns], ['step-3'])
        first = normalization.read_normalized(self.root, self.worker, limit=1)
        self.assertEqual([entry.ref for entry in first.transcript.turns[0].entries], ['step-0', 'step-1'])
        following = transcripts.turns(self.root, self.worker, after=first.next)
        self.assertEqual([turn.id for turn in following.turns], ['step-3'])
        view = self.adapter.normalization_view(self._session())
        self.assertEqual((view.rows[2].label, view.row_ids[2]), ('meta', f'{ID}:step-2'))
        self.assertIn(2, view.history)

    def test_view_open_turn_routing_uses_planner_wire_markers(self):
        """SDK steers remain in open tool turns while idle agent deliveries open their own turn."""
        shell = call('run_command', {'CommandLine': 'echo hello'})
        rows = [prompt(0, 'first'), planner(1, shell, thinking='internal reasoning'),
                prompt(2, 'steer', source=proto.CortexStepSource.SYSTEM_SDK),
                result(3, shell, fmt.build_shell(fmt.Shell('completed', 'hello', 0))),
                planner(4, response='finished'),
                system(5, 'hello', 'agent_message', agent_message={'sender': 'worker', 'content': 'hello'}),
                planner(6, response='answered')]
        self._replace_history(rows)
        page = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([turn.id for turn in page.transcript.turns], ['step-0', 'step-5'])
        self.assertEqual([entry.ref for entry in page.transcript.turns[0].entries if entry.kind == 'prompt'],
                         ['step-0', 'step-2'])

    def test_explicit_tip_at_the_jsonl_tail_excludes_later_db_steps(self):
        """The latest logged ref is still a hard boundary when the caller explicitly pins it."""
        self._seed_turns()
        current = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(current.transcript.tip, 'step-8')
        self.assertEqual(current.transcript.turns[-1].entries[-1].ref, 'step-8')
        pinned = normalization.read_normalized(self.root, self.worker, tip='step-7')
        self.assertEqual(pinned.transcript.tip, 'step-7')
        self.assertEqual([entry.ref for entry in pinned.transcript.turns[-1].entries], ['step-6', 'step-7'])

    def test_core_pages_completed_turns_ahead_of_the_jsonl_tail(self):
        """A cursor issued before the JSONL fell behind must reach complete DB-only turns."""
        self._seed_turns()
        logged = normalization.read_normalized(self.root, self.worker)
        with db.open_bytes(self.conversation.read_bytes()) as snapshot:
            rows = list(snapshot.steps())
        self.conversation.write_bytes(db.write_database(META, (
            *rows, prompt(9, 'next question'), planner(10, response='next answer'),
            step(11, STEP.USER_INPUT, ('user_input', {'user_response': 'still waiting'}), status=STATUS.PENDING),
        )))

        ordinary = transcripts.turns(self.root, self.worker)
        self.assertEqual([turn.id for turn in ordinary.turns], ['step-0', 'step-3', 'step-6'])
        page = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([turn.id for turn in page.transcript.turns], ['step-0', 'step-3', 'step-6', 'step-9'])
        self.assertEqual([entry.ref for entry in page.transcript.turns[-2].entries], ['step-6', 'step-7', 'step-8'])
        self.assertEqual(page.transcript.tip, 'step-10')
        self.assertTrue(page.at_end)

        suffix = normalization.read_normalized(self.root, self.worker, after=logged.next, limit=1)
        self.assertEqual([entry.ref for entry in suffix.transcript.turns[0].entries], ['step-9', 'step-10'])
        self.assertEqual(_parts(suffix.transcript, 'text')[0].parts[0].text, 'next answer')
        back = normalization.read_normalized(self.root, self.worker, before=suffix.previous, limit=1)
        self.assertEqual([turn.id for turn in back.transcript.turns], ['step-6'])
        pinned = normalization.read_normalized(self.root, self.worker, tip='step-7')
        self.assertEqual([entry.ref for entry in pinned.transcript.turns[-1].entries], ['step-6', 'step-7'])

    def test_normalized_cursors_survive_jsonl_catch_up_and_lag(self):
        """Matching JSONL entries cannot invalidate a DB cursor, while a real DB prefix rewrite still does."""
        self._seed_turns()
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        before = log.read_text()
        with db.open_bytes(self.conversation.read_bytes()) as snapshot:
            rows = list(snapshot.steps())
        db_only = (prompt(9, 'next question'), planner(10, response='next answer'))
        data = db.write_database(META, [*rows, *db_only])
        self.conversation.write_bytes(data)

        ordinary = transcripts.turns(self.root, self.worker)
        suffix = normalization.read_normalized(self.root, self.worker, after=ordinary.next)
        self.assertEqual([turn.id for turn in suffix.transcript.turns], ['step-9'])
        facts = (
            dict(step_index=9, source='USER_EXPLICIT', type='USER_INPUT', status='DONE', content='next question'),
            dict(step_index=10, source='MODEL', type='PLANNER_RESPONSE', status='DONE', content='next answer'),
        )
        log.write_text(before + ''.join(json.dumps(row) + '\n' for row in facts))
        self.assertEqual(self.conversation.read_bytes(), data)
        caught_up = normalization.read_normalized(self.root, self.worker, after=ordinary.next)
        self.assertEqual((caught_up.next, caught_up.previous), (suffix.next, suffix.previous))
        self.assertTrue(normalization.read_normalized(self.root, self.worker, after=suffix.next).at_end)

        # Return the same step to the DB-backed suffix without altering DB history.
        log.write_text(before)
        self.assertTrue(normalization.read_normalized(self.root, self.worker, after=caught_up.next).at_end)
        previous = normalization.read_normalized(self.root, self.worker, before=caught_up.previous, limit=1)
        self.assertEqual([turn.id for turn in previous.transcript.turns], ['step-6'])

        # Actual DB rewrites must still invalidate cursors, even while the old JSONL is present.
        rows[1] = planner(1, response='rewritten earlier answer')
        self.conversation.write_bytes(db.write_database(META, [*rows, *db_only]))
        with self.assertRaises(transcripts.Changed) as changed:
            normalization.read_normalized(self.root, self.worker, after=caught_up.next)
        self.assertEqual(changed.exception.reason, 'rewritten')

    def test_plugin_api_reads_and_builds_an_antigravity_session(self):
        """Plugin API 1.27 must use the real Antigravity hooks while leaving the target home untouched."""
        self._seed_turns(logged=False)
        self.write_plugin('norm', {'module': 'plugin', 'api': '1.27', 'permissions': ['agents.read', 'transcripts.read']},
                          {'plugin.py': 'def register(mv): pass\n'})
        self.enable('norm')
        universe = api.Plugin(loader.load(self.entry('norm'))).universe(self.root)
        page = universe.agent('worker').normalized_transcript(limit=1, include_media=False)
        self.assertEqual([turn.id for turn in page.turns], ['step-0'])
        target = self.work / 'plugin-destination'
        harness = universe.harness('agy')
        self.assertEqual(harness.normalization_options().write_schema_versions, (1,))
        built = harness.from_normalized(page.transcript, home=str(target),
                                        provenance=api.TargetProvenance(model='gemini-4-neon'))
        self.assertFalse(target.exists())
        self.assertEqual(built.files[0].path, f'conversations/{built.native_id}.db')
        with db.open_bytes(built.files[0].content) as snapshot:
            self.assertEqual(snapshot.trajectory_meta().cascade_id, built.native_id)

    def test_same_harness_core_write_preserves_native_model_and_tool_data(self):
        """Signed thinking, offloaded media, an active goal and tool outcomes must survive a native rebuild."""
        image = png(1, 1)
        goal = {'item': {'slash_command': {'info': {'name': 'goal', 'model_facing_text': fmt.GOAL_EXPANSION}}}}
        shell = call('run_command', {'CommandLine': 'build', 'WaitMsBeforeAsync': 1000}, 'background')
        denied = call('run_command', {'CommandLine': 'another command'}, 'rejected')
        task_id = fmt.task_id(ID, 2)
        rejected = fmt.build_interruption(fmt.Interruption('rejected', by='user', started=False),
                                          'run_command', target='another command')
        rows = (
            prompt(0, '/goal Finish it', items=[goal, {'text': 'Finish it'}],
                   media=[{'mime_type': 'image/png', 'inline_data': image}]),
            planner(1, shell, denied, response='working', thinking='plan', thinking_signature=b'fixture-signature',
                    metadata={'generator_model': 1532, 'model_usage': {'api_provider': 24}}),
            result(2, shell, fmt.build_background(fmt.Background(task_id)), status=STATUS.RUNNING,
                   task_details={'id': task_id}),
            result(3, denied, rejected.result, status=rejected.status, error=rejected.error),
        )
        gen = proto.CortexStepGeneratorMetadata.build(chat_model={'response_model': 'gemini-4-neon-high'},
                                                     step_indices=(1,)).to_bytes()
        self.conversation.write_bytes(db.write_database(META, rows, gen_metadata=(db.GenMetadata(0, gen),)))
        session = SessionHandle(self.worker.name, 'agy', str(self.work), native_id=ID, home=str(self.home))
        selected = self.adapter.to_normalized(NormalizeReadRequest(
            session=session, turns=(NormalizedTurnSlice(id='core-turn', kind='command', refs=('step-0', 'step-3'),
                                                       in_context=False),), account='fixture-account',
        ))
        self.assertEqual(len(selected.turns), 1)
        self.assertEqual((selected.turns[0].id, selected.turns[0].in_context), ('core-turn', False))
        self.assertTrue(all(not entry.in_context for entry in selected.turns[0].entries))
        original = self.adapter.to_normalized(NormalizeReadRequest(session=session, account='fixture-account'))
        target = self.work / 'target-agy-home'
        built = normalization.write_normalized(
            self.root, self.adapter, n.NormalizedTranscript(turns=original.turns, cwd=original.cwd), home=str(target),
            provenance=TargetProvenance(account='fixture-account', provider='google_gemini', model='gemini-4-neon'),
        )
        files = {item.path: item.content for item in built.files}
        restored = norm_read.read_normalized_bytes(files[f'conversations/{built.native_id}.db'], media_files=files)
        signature, = _parts(restored.transcript, 'thinking')
        self.assertEqual(proto.CortexStepPlannerResponse.parse(signature.opaque.data).get('thinking_signature'),
                         b'fixture-signature')
        rebuilt_prompt, = _parts(restored.transcript, 'prompt')
        self.assertEqual(rebuilt_prompt.parts[-1].data, image)
        self.assertTrue(rebuilt_prompt.parts[-1].path.startswith(target.as_uri() + '/brain/'))
        self.assertEqual(_parts(restored.transcript, 'user_command')[0].name, 'goal')
        running, aborted = _parts(restored.transcript, 'tool_result')
        self.assertEqual(running.detail.state, 'running')
        self.assertEqual(aborted.interruption.kind, 'rejected')
        self.assertFalse(target.exists())

    def test_foreign_turns_write_to_readable_antigravity_steps(self):
        """Claude and Codex shell pairs and prompts survive the Antigravity codec."""
        for source in ('claude', 'codex'):
            with self.subTest(source=source):
                turn = n.Turn(id=source, source_harness=source, entries=(
                    n.Entry(role='user', body=n.Prompt(source='person', parts=(n.TextPart(text='run it'),))),
                    n.Entry(role='assistant', body=n.ToolCall(call_id='shell', arguments=n.ShellArgs(command='exit 7'))),
                    n.Entry(role='harness', body=n.ToolResult(call_id='shell',
                            detail=n.ShellDetail(state='completed', exit_code=7), content=(n.TextPart(text='output'),))),
                    n.Entry(role='assistant', body=n.Text(parts=(n.TextPart(text='done'),))),
                ))
                built = normalization.write_normalized(self.root, self.adapter, n.NormalizedTranscript(turns=(turn,)),
                                                      environment={'HOME': str(self.work)})
                page = norm_read.read_normalized_bytes(built.files[0].content)
                self.assertEqual(_parts(page.transcript, 'prompt')[0].parts[0].text, 'run it')
                ran, = _parts(page.transcript, 'tool_result')
                self.assertEqual((ran.detail.state, ran.detail.exit_code, ran.content[0].text), ('completed', 7, 'output'))
                self.assertEqual(_parts(page.transcript, 'text')[-1].parts[0].text, 'done')

    def test_provider_forwards_writer_id_and_clock(self):
        """The supplied ID and clock must survive through core into the DB written in memory."""
        now = '2026-12-13T00:00:00.123Z'
        entry = n.Entry(role='user', body=n.Prompt(source='person', parts=(n.TextPart(text='hello'),)))
        transcript = n.NormalizedTranscript(turns=(n.Turn(entries=(entry,)),))
        built = normalization.write_normalized(self.root, self.adapter, transcript, home=str(self.home),
                                              native_id=ID, now=now, provenance=TargetProvenance(provider='fixture'))
        self.assertEqual(built.native_id, ID)
        file, = built.files
        self.assertEqual(file.path, f'conversations/{ID}.db')
        with db.open_bytes(file.content) as snapshot:
            self.assertEqual(snapshot.trajectory_meta().cascade_id, ID)
        restored = norm_read.read_normalized_bytes(file.content)
        self.assertEqual(restored.transcript.turns[0].entries[0].at, now)
        self.assertFalse(self.conversation.exists())

    def test_incremental_batches_resume_at_exact_row_and_hold_foreground(self):
        """A stable batch records empty rows and settles tools without replaying a synced prefix."""
        shell = call('run_command', {'CommandLine': 'echo done'})
        rows = [prompt(0, 'start'), step(1, STEP.EPHEMERAL_MESSAGE, ('ephemeral_message', {})),
                planner(2, shell, thinking='reason', response='checking'),
                result(3, shell, '', status=STATUS.RUNNING), planner(4, response='finished')]
        self._replace_history(rows)
        request = NormalizeIncrementalRequest(session=self._session(), max_rows=2)
        seen = []
        query = db.Database.steps

        def track(snapshot, start_idx=0, limit=None, *, reader=None):
            seen.append((start_idx, limit))
            yield from query(snapshot, start_idx, limit, reader=reader)

        with patch.object(db.Database, 'steps', track):
            first = self.adapter.normalize_incremental(request)
            self.assertTrue(first.has_more)
            self.assertEqual(tuple(len(row.entries) for row in first.rows), (1, 0))
            second = self.adapter.normalize_incremental(replace(request, state=first.state))
            self.assertFalse(second.has_more)
            self.assertEqual(tuple(len(row.entries) for row in second.rows), (3,))
            self.assertTrue(second.rows[0].entries[2].body.unanswered)
            rows[3] = result(3, shell, fmt.build_shell(fmt.Shell('completed', 'done', 0)))
            self._replace_history(rows)
            third = self.adapter.normalize_incremental(replace(request, state=second.state))
        self.assertEqual(seen, [(0, 3), (2, 3), (3, 3)])
        self.assertEqual([item.native_row for item in third.rows], [f'{ID}:step-3', f'{ID}:step-4'])
        self.assertEqual((third.updates[0].native_row, third.updates[0].part_index,
                          third.updates[0].unanswered, third.updates[0].caused_by_row),
                         (f'{ID}:step-2', 2, False, f'{ID}:step-3'))
        self.assertEqual(third.state['ranges'], [[ID, 4]])
        self.assertEqual(json.loads(json.dumps(third.state)), third.state)

    def test_store_reads_background_completion_and_respects_a_pin(self):
        """A completed background sleep stays a shell pair, and an earlier pin still sees an unanswered call."""
        shell = call('run_command', {'CommandLine': 'sleep 2', 'WaitMsBeforeAsync': 500})
        rows = [prompt(0, 'launch'), planner(1, shell),
                result(2, shell, fmt.build_background(fmt.Background('test-task')), status=STATUS.RUNNING)]
        self._replace_history(rows)
        self.assertEqual(normalized_sync._sync_agent_once(self.root, self.worker), 'd')
        before = normalization.read_normalized(self.root, self.worker)
        self.assertFalse(_parts(before.transcript, 'tool_call')[0].unanswered)
        self.assertEqual([_parts(before.transcript, kind)[0].tool for kind in ('tool_call', 'tool_result')],
                         ['shell', 'shell'])
        self.assertEqual(_parts(before.transcript, 'tool_result')[0].detail.state, 'running')
        pinned = normalization.read_normalized(self.root, self.worker, tip='step-1')
        self.assertTrue(_parts(pinned.transcript, 'tool_call')[0].unanswered)
        self.assertEqual(_parts(pinned.transcript, 'tool_result'), [])
        rows[2] = result(2, shell, fmt.build_shell(fmt.Shell('completed', exit_code=0)))
        self._replace_history([*rows, planner(3, response='done')])
        self.assertEqual(normalized_sync._sync_agent_once(self.root, self.worker), 'd')
        after = normalization.read_normalized(self.root, self.worker, tip='unknown')
        self.assertEqual(after.transcript.tip, 'step-3')
        answered, = _parts(after.transcript, 'tool_call')
        completed, = _parts(after.transcript, 'tool_result')
        self.assertEqual((answered.tool, completed.tool), ('shell', 'shell'))
        self.assertEqual(answered.arguments.wait_ms_before_async, 500)
        self.assertFalse(answered.unanswered)
        self.assertEqual((completed.detail.state, completed.detail.exit_code), ('completed', 0))
        pinned = normalization.read_normalized(self.root, self.worker, tip='step-1')
        self.assertEqual(_parts(pinned.transcript, 'tool_call')[0].tool, 'shell')
        self.assertTrue(_parts(pinned.transcript, 'tool_call')[0].unanswered)
        self.assertEqual(_parts(pinned.transcript, 'tool_result'), [])
        self.assertEqual(after.transcript.turns[0].end_state, 'finished')
        self.assertEqual([entry.ref for entry in after.transcript.turns[0].entries],
                         ['step-0', 'step-1', 'step-2', 'step-3'])
        _, did_change, has_more = normalized_store.sync_session_slice(
            self.root, self.worker, self.adapter, self._session(), max_rows=2, max_batches=1)
        self.assertEqual((did_change, has_more), (False, False))

    def test_late_result_can_specialize_a_previously_stored_call(self):
        """Batch boundaries must not leave a stored shell call paired with a pause result."""
        sleeper = call('run_command', {'CommandLine': 'sleep 2'})
        rows = [prompt(0, 'wait'), planner(1, sleeper)]
        self._replace_history(rows)
        first = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(_parts(first.transcript, 'tool_call')[0].tool, 'shell')
        self._replace_history([*rows, result(2, sleeper, fmt.build_shell(fmt.Shell('completed', exit_code=0)))])
        second = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([_parts(second.transcript, kind)[0].tool for kind in ('tool_call', 'tool_result')],
                         ['pause', 'pause'])
        self.assertFalse(_parts(second.transcript, 'tool_call')[0].unanswered)
        pinned = normalization.read_normalized(self.root, self.worker, tip='step-1')
        self.assertEqual(_parts(pinned.transcript, 'tool_call')[0].tool, 'shell')

    def test_view_includes_unlogged_result_and_system_note(self):
        """Whole-turn pages must include interior DB-only tool results and system notes with their owning turns."""
        self._seed_turns()
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        shell = call('run_command', {'CommandLine': 'echo late'})
        self._replace_history([
            prompt(0, 'first'), planner(1, shell),
            result(2, shell, fmt.build_shell(fmt.Shell('completed', 'late', 0))),
            system(3, 'local settings updated'), prompt(4, 'second'), planner(5, response='second answer'),
        ])
        log.write_text(''.join(json.dumps(row) + '\n' for row in (
            dict(step_index=0, type='USER_INPUT', source='USER_EXPLICIT', status='DONE', content='first'),
            dict(step_index=1, type='PLANNER_RESPONSE', source='MODEL', status='DONE', tool_calls=[{}]),
            dict(step_index=4, type='USER_INPUT', source='USER_EXPLICIT', status='DONE', content='second'),
            dict(step_index=5, type='PLANNER_RESPONSE', source='MODEL', status='DONE', content='second answer'),
        )))
        first = normalization.read_normalized(self.root, self.worker, limit=1)
        self.assertEqual([entry.ref for entry in first.transcript.turns[0].entries], ['step-0', 'step-1', 'step-2', 'step-3'])
        second = normalization.read_normalized(self.root, self.worker, after=first.next)
        self.assertEqual([entry.ref for entry in second.transcript.turns[0].entries], ['step-4', 'step-5'])
        pinned = normalization.read_normalized(self.root, self.worker, tip='step-1')
        self.assertTrue(_parts(pinned.transcript, 'tool_call')[0].unanswered)

    def test_store_rejects_a_rewind_with_no_shared_trajectory(self):
        """A replacement's unrelated prune must not cut or alias the core store's existing history."""
        rows = [prompt(0, 'original'), planner(1, response='original reply')]
        self._replace_history(rows)
        initial = normalization.read_normalized(self.root, self.worker)
        request = NormalizeIncrementalRequest(session=self._session())
        saved = self.adapter.normalize_incremental(request).state
        self._replace_history([prompt(0, 'other'), planner(1, response='other reply')], trajectory='replacement',
                              parents=(('unrelated', 0, FORK),))
        batch = self.adapter.normalize_incremental(replace(request, state=saved))
        self.assertTrue(batch.unresolved)
        self.assertIsNone(batch.state)
        self.assertEqual((batch.rewinds, batch.row_aliases, batch.rows), ((), (), ()))
        fallback = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([body.parts[0].text for body in _parts(fallback.transcript, 'text')], ['other reply'])

        self._replace_history(rows)
        restored = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(restored.transcript, initial.transcript)

    def test_foreign_fork_cannot_prove_an_in_place_rewind(self):
        """A fork reference attributed to the source conversation must never cut the copied history."""
        foreign = 'a89b49a3-6f2a-4bc4-8ab0-6aedf54a5030'
        ancestor, branch = 'ancestor-trajectory', 'branch-trajectory'
        rows = [prompt(0, 'copied prompt'), planner(1, response='copied answer'),
                prompt(2, 'branch prompt'), planner(3, response='branch answer')]
        self._replace_history(rows, trajectory=branch, parents=((ancestor, 1, FORK),),
                              parent_conversation=foreign)
        request = NormalizeIncrementalRequest(session=self._session())
        initial = self.adapter.normalize_incremental(request)
        self.assertEqual(initial.state['ranges'], [[ancestor, 1], [branch, 3]])
        request = replace(request, state=initial.state)
        replacement = [rows[0], planner(1, response='replacement answer')]

        for ref in (ancestor, branch):
            with self.subTest(foreign_reference=ref):
                self._replace_history(replacement, trajectory='replacement', parents=((ref, 0, FORK),),
                                      parent_conversation=foreign)
                rejected = self.adapter.normalize_incremental(request)
                self.assertTrue(rejected.unresolved)
                self.assertIsNone(rejected.state)
                self.assertEqual((rejected.rewinds, rejected.row_aliases, rejected.rows), ((), (), ()))

        for conversation in (ID, ''):
            with self.subTest(conversation=conversation):
                self._replace_history(replacement, trajectory='replacement', parents=((ancestor, 0, FORK),),
                                      parent_conversation=conversation)
                accepted = self.adapter.normalize_incremental(request)
                self.assertFalse(accepted.unresolved)
                self.assertEqual([rewind.cut_after_row for rewind in accepted.rewinds], [f'{ancestor}:step-0'])
                self.assertEqual([row.native_row for row in accepted.rows], ['replacement:step-1'])

    def test_rewind_reused_step_refs_gives_rewritten_without_resume(self):
        """Reused step numbers after a rewind must never mint a resume cursor past new prompts."""
        base = [prompt(0, 'a'), planner(1, response='A'), prompt(2, 'b'), planner(3, response='B'),
                prompt(4, 'c'), planner(5, response='C')]
        self._replace_history(base)
        before = normalization.read_normalized(self.root, self.worker)
        self._replace_history([
            *base[:2], prompt(2, 'n1'), planner(3, response='N1'),
            prompt(4, 'n2'), planner(5, response='N2'), prompt(6, 'n3'),
        ], trajectory='rewound-reused', parents=((ID, 1, FORK),))
        with self.assertRaises(transcripts.Changed) as changed:
            normalization.read_normalized(self.root, self.worker, after=before.next)
        self.assertEqual(changed.exception.reason, 'rewritten')
        self.assertIsNone(changed.exception.resume)
        restarted = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([body.parts[0].text for body in _parts(restarted.transcript, 'prompt')],
                         ['a', 'n1', 'n2', 'n3'])

    def test_store_rewinds_mid_turn_twice_and_then_resets(self):
        """Repeated deeper native rewinds must preserve the latest shared prefix through a final reset."""
        one, two, three, four = ('trajectory-one', 'trajectory-two', 'trajectory-three', 'trajectory-four')
        rows = [prompt(0, 'keep'), planner(1, response='first reply'), prompt(2, 'discard'),
                planner(3, response='old branch')]
        self._replace_history(rows)
        old = normalization.read_normalized(self.root, self.worker)
        old_prefix = normalization.read_normalized(self.root, self.worker, limit=1)
        self._replace_history([*rows[:3], planner(3, response='rewritten')], trajectory=one,
                              parents=((ID, 2, FORK),))
        changed = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(_parts(changed.transcript, 'text')[-1].parts[0].text, 'rewritten')
        retained = normalization.read_normalized(self.root, self.worker, after=old_prefix.next)
        self.assertEqual([turn.id for turn in retained.transcript.turns], ['step-2'])
        self._replace_history([*rows[:2], prompt(2, 'new turn'), planner(3, response='new branch')],
                              trajectory=two, parents=((ID, 1, FORK),))
        deep = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(_parts(deep.transcript, 'prompt')[0].parts[0].text, 'keep')
        self.assertEqual([part.parts[0].text for part in _parts(deep.transcript, 'text')],
                         ['first reply', 'new branch'])
        with self.assertRaises(transcripts.Changed) as displaced:
            normalization.read_normalized(self.root, self.worker, after=old.next)
        self.assertEqual(displaced.exception.reason, 'rewritten')
        self.assertIsNone(displaced.exception.resume)
        self._replace_history([rows[0], planner(1, response='collapsed again')], trajectory=three,
                              parents=((ID, 0, FORK),))
        collapsed = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(_parts(collapsed.transcript, 'prompt')[0].parts[0].text, 'keep')
        self.assertEqual(_parts(collapsed.transcript, 'text')[0].parts[0].text, 'collapsed again')
        self._replace_history([prompt(0, 'reset'), planner(1, response='clean')], trajectory=four,
                              parents=((three, -1, FORK),))
        reset = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([body.parts[0].text for body in _parts(reset.transcript, 'prompt')], ['reset'])

    def test_store_deeper_fork_rewind_matches_direct_reads_at_old_tips(self):
        """An Antigravity FORK that adopts the earlier ancestor must sync a deeper cut across pins."""
        ancestor, first_branch, second_branch = 'ancestor-trajectory', 'first-rewind', 'second-rewind'
        rows = [prompt(0, 'kept'), planner(1, response='kept answer'),
                prompt(2, 'discard later'), planner(3, response='discard later answer'),
                prompt(4, 'discard first'), planner(5, response='discard first answer')]
        self._replace_history(rows, trajectory=ancestor)
        normalization.read_normalized(self.root, self.worker)
        first_rows = [*rows[:4], prompt(4, 'first rewind answer starts here'), planner(5, response='first rewind')]
        self._replace_history(first_rows, trajectory=first_branch, parents=((ancestor, 3, FORK),))
        first = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(_parts(first.transcript, 'text')[-1].parts[0].text, 'first rewind')

        second_rows = [*rows[:2], prompt(2, 'replacement'), planner(3, response='replacement answer'),
                       prompt(4, 'new turn'), planner(5, response='new answer')]
        self._replace_history(second_rows, trajectory=second_branch, parents=((ancestor, 1, FORK),))
        for tip in (None, 'step-0', 'step-1', 'step-3'):
            with self.subTest(tip=tip):
                stored = normalization.read_normalized(self.root, self.worker, tip=tip)
                direct = self.adapter.to_normalized(NormalizeReadRequest(session=self._session(), tip=tip))
                # Stored cursors carry a core generation. The direct reader's cursors are native refs.
                stored_turns = tuple(replace(turn, entries=tuple(replace(entry, cursor=entry.ref)
                                                                 for entry in turn.entries))
                                     for turn in stored.transcript.turns)
                self.assertEqual(stored_turns, direct.turns)
                self.assertEqual(stored.transcript.tip, tip or 'step-5')

    def test_view_does_not_alias_replaced_steps_in_append_only_jsonl(self):
        """Discarded JSONL positions and previews must stay detached from reused native indexes."""
        def lines(steps):
            return ''.join(json.dumps(dict(step_index=index, type=kind, source=source,
                                           status='DONE', content=content)) + '\n'
                           for index, kind, source, content in steps)

        old_lines = lines((
            (0, 'USER_INPUT', 'USER_EXPLICIT', 'kept prompt'),
            (1, 'PLANNER_RESPONSE', 'MODEL', 'kept answer'),
            (2, 'USER_INPUT', 'USER_EXPLICIT', 'discarded prompt'),
            (3, 'PLANNER_RESPONSE', 'MODEL', 'discarded answer'),
        ))
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True)
        log.write_text(old_lines)
        original = [prompt(0, 'kept prompt'), planner(1, response='kept answer'),
                    prompt(2, 'discarded prompt'), planner(3, response='discarded answer')]
        self._replace_history(original)
        session = self._session()
        old = self.adapter.transcript_view(session)
        old_cursor = transcripts.turns(self.root, self.worker).next
        stale = {row.position for row in old.rows[2:]}
        initial = self.adapter.normalization_view(session)
        self.assertTrue(stale <= dict(initial.position_aliases).keys())
        normalization.read_normalized(self.root, self.worker)

        parents = ((ID, 1, FORK),)
        replacement = [*original[:2], prompt(2, 'replacement prompt'), planner(3, response='replacement answer'),
                       prompt(4, 'follow-up prompt'), planner(5, response='follow-up answer')]
        self._replace_history(replacement, trajectory='rewound', parents=parents)
        before = self.adapter.normalization_view(session)
        self.assertTrue(stale.isdisjoint(dict(before.position_aliases)))
        self.assertEqual([row.preview for row in before.rows], ['kept prompt', '', '', '', '', ''])
        self.assertEqual(dict(before.position_aliases)[old.rows[0].position], 0)
        with self.assertRaises(transcripts.Changed) as changed:
            normalization.read_normalized(self.root, self.worker, after=old_cursor)
        self.assertEqual(changed.exception.reason, 'rewritten')
        self.assertIsNone(changed.exception.resume)
        current = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([body.parts[0].text for body in _parts(current.transcript, 'prompt')],
                         ['kept prompt', 'replacement prompt', 'follow-up prompt'])

        with log.open('a') as appended:
            appended.write(lines((
                (2, 'USER_INPUT', 'USER_EXPLICIT', 'replacement prompt'),
                (3, 'PLANNER_RESPONSE', 'MODEL', 'replacement answer'),
            )))
        ordinary = self.adapter.transcript_view(session)
        self.assertEqual([row.ref for row in ordinary.rows], ['step-0', 'step-1', None, None, 'step-2', 'step-3'])
        after = self.adapter.normalization_view(session)
        aliases = dict(after.position_aliases)
        self.assertTrue(stale.isdisjoint(aliases))
        self.assertEqual(aliases[ordinary.rows[4].position], 2)
        self.assertEqual(aliases[ordinary.rows[5].position], 3)
        self.assertEqual(after.rows[2].preview, 'replacement prompt')
        self.assertEqual(after.rows[2].position, before.rows[2].position)
        active_cursor = transcripts.turns(self.root, self.worker).next
        active = normalization.read_normalized(self.root, self.worker, after=active_cursor)
        self.assertEqual([turn.id for turn in active.transcript.turns], ['step-4'])

        with log.open('a') as appended:
            appended.write(lines((
                (4, 'USER_INPUT', 'USER_EXPLICIT', 'follow-up prompt'),
                (5, 'PLANNER_RESPONSE', 'MODEL', 'follow-up answer'),
            )))
        ordinary_page = transcripts.turns(self.root, self.worker, limit=2)
        self.assertEqual([turn.id for turn in ordinary_page.turns], ['step-0', 'step-2'])
        resumed = normalization.read_normalized(self.root, self.worker, after=ordinary_page.next)
        self.assertEqual([turn.id for turn in resumed.transcript.turns], ['step-4'])
        self.assertEqual(_parts(resumed.transcript, 'text')[-1].parts[0].text, 'follow-up answer')

    def test_an_earlier_jsonl_rewind_cannot_confirm_a_later_cut(self):
        """A caught-up first branch must not lend cursor aliases to a second rewind whose log has lagged."""
        rows = [prompt(0, 'retained'), planner(1, response='retained answer'),
                prompt(2, 'first replacement'), planner(3, response='first replacement answer'),
                prompt(4, 'before second cut'), planner(5, response='discarded again')]
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True)

        def append_turn(index, question, answer):
            with log.open('a') as handle:
                for idx, kind, source, content in (
                    (index, 'USER_INPUT', 'USER_EXPLICIT', question),
                    (index + 1, 'PLANNER_RESPONSE', 'MODEL', answer),
                ):
                    handle.write(json.dumps(dict(step_index=idx, type=kind, source=source,
                                                 status='DONE', content=content)) + '\n')

        append_turn(0, 'retained', 'retained answer')
        append_turn(2, 'original', 'original answer')
        append_turn(2, 'first replacement', 'first replacement answer')
        append_turn(4, 'before second cut', 'discarded again')
        self._replace_history(rows, trajectory='first-rewind', parents=((ID, 1, FORK),))
        session = self._session()
        original = self.adapter.transcript_view(session)
        normalization.read_normalized(self.root, self.worker)
        saved = transcripts.turns(self.root, self.worker).next

        rows[4:] = [prompt(4, 'after second cut'), planner(5, response='second replacement answer')]
        self._replace_history(rows, trajectory='second-rewind', parents=((ID, 1, FORK), ('first-rewind', 3, FORK)))
        lagging = self.adapter.normalization_view(session)
        aliases = dict(lagging.position_aliases)
        self.assertEqual(aliases[original.rows[4].position], 2)
        self.assertTrue(all(row.position not in aliases for row in original.rows[6:]))
        self.assertEqual(lagging.rows[4].preview, '')
        with self.assertRaises(transcripts.Changed):
            normalization.read_normalized(self.root, self.worker, after=saved)

        append_turn(4, 'after second cut', 'second replacement answer')
        caught_up = self.adapter.normalization_view(session)
        active = self.adapter.transcript_view(session)
        self.assertEqual(dict(caught_up.position_aliases)[active.rows[-1].position], 5)
        self.assertEqual(caught_up.rows[4].preview, 'after second cut')

    def test_shallower_rewind_repeats_cannot_confirm_a_later_deeper_cut(self):
        """Extra discarded repeats from an earlier shallower rewind must not confirm a lagging deeper cut."""
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True)

        def append_turn(index, question, answer):
            with log.open('a') as handle:
                for idx, kind, source, content in (
                    (index, 'USER_INPUT', 'USER_EXPLICIT', question),
                    (index + 1, 'PLANNER_RESPONSE', 'MODEL', answer),
                ):
                    handle.write(json.dumps(dict(step_index=idx, type=kind, source=source,
                                                 status='DONE', content=content)) + '\n')

        append_turn(0, 'retained', 'retained answer')
        append_turn(2, 'orig 2', 'orig 3')
        append_turn(4, 'orig 4', 'orig 5')
        append_turn(4, 'shallow 4', 'shallow 5')
        append_turn(2, 'deeper 2', 'deeper 3')
        append_turn(4, 'deeper 4', 'deeper 5')
        prefix = [prompt(0, 'retained'), planner(1, response='retained answer')]
        first_deeper = [*prefix, prompt(2, 'deeper 2'), planner(3, response='deeper 3'),
                        prompt(4, 'deeper 4'), planner(5, response='deeper 5')]
        self._replace_history(first_deeper, trajectory='deeper-1', parents=((ID, 1, FORK),))
        session = self._session()
        before = self.adapter.transcript_view(session)
        normalization.read_normalized(self.root, self.worker)
        saved = transcripts.turns(self.root, self.worker).next

        second_deeper = [*prefix, prompt(2, 'second deeper'), planner(3, response='second deeper reply'),
                         prompt(4, 'second deeper 4'), planner(5, response='second deeper 5')]
        self._replace_history(second_deeper, trajectory='deeper-2',
                              parents=((ID, 1, FORK), ('deeper-1', 1, FORK)))
        lagging = self.adapter.normalization_view(session)
        aliases = dict(lagging.position_aliases)
        self.assertTrue(all(row.position not in aliases for row in before.rows[-4:]))
        self.assertEqual(lagging.rows[2].preview, '')
        with self.assertRaises(transcripts.Changed):
            normalization.read_normalized(self.root, self.worker, after=saved)

        append_turn(2, 'second deeper', 'second deeper reply')
        append_turn(4, 'second deeper 4', 'second deeper 5')
        caught_up = self.adapter.normalization_view(session)
        active = self.adapter.transcript_view(session)
        self.assertEqual(dict(caught_up.position_aliases)[active.rows[-1].position], 5)
        self.assertEqual(caught_up.rows[2].preview, 'second deeper')

    def test_store_fork_reuses_prefix_and_return_keeps_original_history(self):
        """A proved fork must share its stored history while keeping the two continuations separate."""
        rows = [prompt(0, 'shared'), planner(1, response='shared reply')]
        self._replace_history(rows)
        normalization.read_normalized(self.root, self.worker)
        fork_id = 'a89b49a3-6f2a-4bc4-8ab0-6aedf54a5030'
        self._replace_history([*rows, prompt(2, 'fork'), planner(3, response='fork reply')], trajectory='fork-trajectory',
                              parents=((ID, 1, FORK),), identity=fork_id, parent_conversation=ID)
        target = self._session(fork_id)
        request = NormalizeIncrementalRequest(session=target, known_rows=frozenset(
            (f'{ID}:step-0', f'{ID}:step-1')))
        batch = self.adapter.normalize_incremental(request)
        self.assertEqual(batch.matched_rows, (f'{ID}:step-0', f'{ID}:step-1'))
        self.assertEqual([row.native_row for row in batch.rows], ['fork-trajectory:step-2', 'fork-trajectory:step-3'])
        props = self.worker / 'properties.json'
        source_props = props.read_text()
        props.write_text(json.dumps({**json.loads(source_props), 'native_session_id': fork_id}))
        branch = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([body.parts[0].text for body in _parts(branch.transcript, 'prompt')], ['shared', 'fork'])
        props.write_text(source_props)
        self._replace_history([*rows, prompt(2, 'original'), planner(3, response='original reply')])
        original = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([body.parts[0].text for body in _parts(original.transcript, 'prompt')], ['shared', 'original'])

    def test_store_checkpoint_context_and_ordinary_cursors(self):
        """Native positions and the checkpoint context boundary must survive store-backed pagination."""
        rows = [prompt(0, 'old'), planner(1, response='old answer'),
                prompt(2, 'latest'), planner(3, response='latest answer'),
                step(4, STEP.CHECKPOINT, ('checkpoint', {'session_summary': 'summary',
                                                        'included_step_index_end': 4, 'user_requests': ['old', 'latest']})),
                prompt(5, 'new context'), planner(6, response='new answer')]
        self._replace_history(rows)
        first = normalization.read_normalized(self.root, self.worker, limit=1)
        ordinary = transcripts.turns(self.root, self.worker, after=first.next, limit=1)
        self.assertEqual([turn.id for turn in ordinary.turns], ['step-2'])
        last = normalization.read_normalized(self.root, self.worker, after=ordinary.next)
        self.assertEqual([turn.id for turn in last.transcript.turns], ['step-5'])
        pin = normalization.read_normalized(self.root, self.worker, tip='step-4')
        self.assertEqual(pin.transcript.tip, 'step-4')
        self.assertEqual([turn.in_context for turn in pin.transcript.turns], [False, True])
        self.assertEqual([entry.in_context for entry in pin.transcript.turns[-1].entries], [False, False, True])
        checkpoint = _parts(pin.transcript, 'compaction')[0]
        self.assertEqual(checkpoint.covers, ('step-0', 'step-1', 'step-2', 'step-3'))
        self.assertEqual([item.body.parts[0].text for item in checkpoint.kept], ['old', 'latest'])
        self._replace_history([*rows[:4], prompt(4, 'after prune'), planner(5, response='answer')],
                              trajectory='pruned-checkpoint', parents=((ID, 3, FORK),))
        after_prune = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(_parts(after_prune.transcript, 'compaction'), [])
        self.assertTrue(all(turn.in_context for turn in after_prune.transcript.turns))

    def test_store_refuses_an_unpinned_read_during_foreground_work(self):
        """A live foreground result stops sync, while explicit before and tip still serve the stable prefix."""
        shell = call('run_command', {'CommandLine': 'echo wait'})
        rows = [prompt(0, 'first'), planner(1, response='reply'), prompt(2, 'second'), planner(3, shell),
                result(4, shell, '', status=STATUS.RUNNING), planner(5, response='too early')]
        self._replace_history(rows)
        first, _, has_more = normalized_store.sync_session_slice(
            self.root, self.worker, self.adapter, self._session(), max_rows=2, max_batches=1)
        self.assertTrue(has_more)
        second, _, has_more = normalized_store.sync_session_slice(
            self.root, self.worker, self.adapter, self._session(), max_rows=2, max_batches=1)
        self.assertEqual(second, first)
        self.assertFalse(has_more)
        before = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(before.transcript.tip, 'step-3')
        (self.worker / 'runtime.json').write_text(json.dumps(
            {'launch_id': 'launch-1', 'state': 'running', 'status': 'working', 'in_turn': True}))
        with self.assertRaises(transcripts.Unavailable) as active:
            normalization.read_normalized(self.root, self.worker)
        self.assertTrue(active.exception.in_turn)
        pinned = normalization.read_normalized(self.root, self.worker, tip='step-1')
        older = normalization.read_normalized(self.root, self.worker, before=before.next, limit=1)
        self.assertEqual([turn.id for turn in pinned.transcript.turns], ['step-0'])
        self.assertEqual([turn.id for turn in older.transcript.turns], ['step-2'])

    def test_store_skips_a_written_prefix_then_rewinds_into_it(self):
        """Written row IDs bridge source entries and a native rewind without reimporting the written prefix."""
        old_rows = [prompt(0, 'written prompt'), planner(1, response='written answer')]
        self._replace_history(old_rows)
        source = normalization.read_normalized(self.root, self.worker)
        writer_id = 'bd724770-80a0-4c58-80a5-8bab5445bdac'
        built = normalization.write_normalized(self.root, self.adapter, source.transcript,
                                               home=str(self.home), native_id=writer_id)
        self.assertIsNotNone(built.written)
        written_traj = built.written.state['trajectory_id']
        normalized_store.record_written_session(
            self.worker, source_harness='agy', source_native_id=ID, target_harness='agy', write_result=built)
        with db.open_bytes(built.files[0].content) as written_db:
            written_steps = list(written_db.steps())
        self._replace_history([*written_steps, prompt(2, 'new prompt'), planner(3, response='new answer')],
                              trajectory=written_traj, identity=writer_id)
        props = self.worker / 'properties.json'
        props.write_text(json.dumps({**json.loads(props.read_text()), 'native_session_id': writer_id}))
        initial = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([body.parts[0].text for body in _parts(initial.transcript, 'text')],
                         ['written answer', 'new answer'])
        self._replace_history([written_steps[0], planner(1, response='retained turn, replacement answer')],
                              trajectory='written-rewind', parents=((written_traj, 0, FORK),), identity=writer_id)
        rewound = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([body.parts[0].text for body in _parts(rewound.transcript, 'prompt')], ['written prompt'])
        self.assertEqual([body.parts[0].text for body in _parts(rewound.transcript, 'text')],
                         ['retained turn, replacement answer'])

    def test_written_boundary_requires_the_exact_step(self):
        """A later index must not establish durable native-read proof for a missing written step."""
        rows = [row for idx in range(0, 6, 2) for row in
                (prompt(idx, f'question {idx}'), planner(idx + 1, response=f'answer {idx}'))]
        self._replace_history(rows)
        source = normalization.read_normalized(self.root, self.worker)
        writer_id = 'c93b2caf-13fb-4b52-980d-0ae8d03800e7'
        built = normalization.write_normalized(self.root, self.adapter, source.transcript,
                                               home=str(self.home), native_id=writer_id)
        with db.open_bytes(built.files[0].content) as written:
            trajectory = written.trajectory_meta().trajectory_id
            steps = list(written.steps())
        self.assertEqual(built.written.through, f'{trajectory}:step-5')
        normalized_store.record_written_session(
            self.worker, source_harness='agy', source_native_id=ID, target_harness='agy', write_result=built)
        self._replace_history([*steps[:5], prompt(6, 'later without the boundary')],
                              trajectory=trajectory, identity=writer_id)
        props = self.worker / 'properties.json'
        props.write_text(json.dumps({**json.loads(props.read_text()), 'native_session_id': writer_id}))
        request = NormalizeIncrementalRequest(session=self._session(writer_id), written_through=built.written.through,
                                              state=built.written.state)
        result = self.adapter.normalize_incremental(request)
        self.assertFalse(result.written_matched)
        self.assertTrue(result.unresolved)
        self.assertEqual(result.rows, ())
        direct = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(_parts(direct.transcript, 'prompt')[-1].parts[0].text, 'later without the boundary')
        self.assertFalse(normalized_store._lookup_stored_session_state(self.worker, 'agy', writer_id, None)[1])

        # The same original writer state may instead be proved by a native cut.
        self._replace_history([steps[0], planner(1, response='rewound before the boundary')],
                              trajectory='rewound-written', parents=((trajectory, 0, FORK),), identity=writer_id)
        rewound = self.adapter.normalize_incremental(request)
        self.assertTrue(rewound.written_matched)
        self.assertFalse(rewound.unresolved)
        self.assertEqual([cut.cut_after_row for cut in rewound.rewinds], [f'{trajectory}:step-0'])

    def test_written_session_keeps_native_turn_ids_and_details_when_db_is_removed(self):
        """A written Antigravity session keeps its own turn IDs, details and cursors after the .db is removed."""
        shell = call('run_command', {'CommandLine': 'echo ok'})
        source_rows = [
            step(0, STEP.DIRECTORY_RULES, ('directory_rules', {'content': 'rules one'})),
            step(1, STEP.DIRECTORY_RULES, ('directory_rules', {'content': 'rules two'})),
            prompt(2, 'first written'),
            planner(3, shell),
            result(4, shell, 'ok'),
            planner(5, response='first reply'),
            prompt(6, 'second written'),
            planner(7, response='second reply'),
            prompt(8, 'third written'),
            planner(9, response='third reply'),
        ]
        self._replace_history(source_rows)
        source = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([turn.id for turn in source.transcript.turns], ['preamble', 'step-2', 'step-6', 'step-8'])
        # Drop the non-portable SessionContext preamble by converting as a foreign transcript so written IDs shift,
        # and mark the first prompt turn kind='command' to verify turn_kind overrides the source turn's kind.
        foreign = replace(source.transcript, turns=tuple(
            replace(turn, source_harness='claude', kind='command' if turn.id == 'step-2' else turn.kind)
            for turn in source.transcript.turns))

        props = self.worker / 'properties.json'
        base_props = json.loads(props.read_text())
        launch_id = base_props.get('launch_id') or 'launch-written'
        base_props['launch_id'] = launch_id
        (self.worker / 'runtime.json').write_text(json.dumps({'launch_id': launch_id, 'state': 'stopped'}))
        cleanup = self.worker / 'launches' / launch_id / 'cleanup.json'
        cleanup.parent.mkdir(parents=True, exist_ok=True)
        cleanup.write_text(json.dumps({
            'schema': 1, 'launch_id': launch_id, 'state': 'complete', 'errors': [],
            'completed_at': '2026-12-13T10:00:00Z', 'pid': 1,
        }))

        # Control: a written session whose .db was never read must still ask to Retry when absent.
        unread_id = '66f1995d-7ef1-4bb9-9c2d-9f43248f0a11'
        unread = normalization.write_normalized(self.root, self.adapter, foreign,
                                                home=str(self.home), native_id=unread_id)
        self.assertTrue(all(link.turn_ref and link.turn_kind for link in unread.written.rows))
        normalized_store.record_written_session(
            self.worker, source_harness='agy', source_native_id=ID, target_harness='agy', write_result=unread)
        props.write_text(json.dumps({**base_props, 'native_session_id': unread_id}))
        with self.assertRaises(transcripts.Retry):
            normalization.read_normalized(self.root, self.worker)

        # Install the written .db, read it with the file, then remove the .db and read again.
        writer_id = '9a09f65b-1f27-4ad1-a1f6-7c655c5f9b22'
        built = normalization.write_normalized(self.root, self.adapter, foreign,
                                               home=str(self.home), native_id=writer_id)
        normalized_store.record_written_session(
            self.worker, source_harness='agy', source_native_id=ID, target_harness='agy', write_result=built)
        written_files = []
        for item in built.files:
            target = self.home / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(item.content)
            written_files.append(target)
        props.write_text(json.dumps({**base_props, 'native_session_id': writer_id}))

        def summary(doc):
            return [
                (
                    turn.id, turn.kind, turn.source, turn.started_at, turn.ended_at,
                    turn.end_state, turn.end_reason, turn.model, turn.effort,
                    turn.usage, turn.source_harness, turn.source_format,
                    [(entry.ref, entry.kind, entry.body) for entry in turn.entries],
                )
                for turn in doc.turns
            ]

        with_file = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([(turn.id, turn.kind) for turn in with_file.transcript.turns],
                         [('step-0', 'prompt'), ('step-4', 'prompt'), ('step-6', 'prompt')])
        first_page = normalization.read_normalized(self.root, self.worker, limit=1)
        self.assertEqual([turn.id for turn in first_page.transcript.turns], ['step-0'])
        with self.assertRaises(ValueError):
            normalization.read_normalized(self.root, self.worker, after='step-8')

        log = self.home / 'brain' / writer_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True)
        log.write_text(''.join(json.dumps(row) + '\n' for row in (
            dict(step_index=0, type='USER_INPUT', source='USER_EXPLICIT', status='DONE', content='first written'),
            dict(step_index=3, type='PLANNER_RESPONSE', source='MODEL', status='DONE', content='first reply'),
        )))
        for path in written_files:
            path.unlink()

        session = self._session(writer_id)
        self.assertEqual(self.adapter.transcript_view(session).source.state, 'supported')
        self.assertEqual([turn.id for turn in transcripts.turns(self.root, self.worker).turns], ['step-0'])
        absent = self.adapter.normalization_view(session).source
        self.assertEqual(absent.state, 'unavailable')
        self.assertIs(absent.native_absent, True)
        without_file = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(summary(without_file.transcript), summary(with_file.transcript))
        after_cursor = normalization.read_normalized(self.root, self.worker, after=first_page.next)
        self.assertEqual([turn.id for turn in after_cursor.transcript.turns], ['step-4', 'step-6'])
        after_id = normalization.read_normalized(self.root, self.worker, after=with_file.transcript.turns[0].id)
        self.assertEqual([turn.id for turn in after_id.transcript.turns], ['step-4', 'step-6'])
        with self.assertRaises(ValueError):
            normalization.read_normalized(self.root, self.worker, after='step-8')

        # A compaction kept message that opens a target turn also carries turn_ref and turn_kind on its link.
        kept_peer = n.Entry(body=n.AgentMessage(sender='66f1995d-7ef1-4bb9-9c2d-9f43248f0a11',
                                                content=(n.TextPart(text='kept peer'),)),
                            role='user', ref='k-msg', at='2026-12-13T10:00:02Z')
        kept_source = n.NormalizedTranscript(turns=(
            n.Turn(id='comp-1', kind='prompt', source='person', source_harness='claude', entries=(
                n.Entry(body=n.Prompt(parts=(n.TextPart(text='earlier'),), source='person'), role='user', ref='p1',
                        at='2026-12-13T10:00:01Z'),
                n.Entry(body=n.Compaction(summary='compacted', kept=(kept_peer,)),
                        role='harness', ref='k1', at='2026-12-13T10:00:02Z'),
            )),
        ))
        kept_written = normalization.write_normalized(self.root, self.adapter, kept_source, home=str(self.home))
        self.assertTrue(all(link.turn_ref and link.turn_kind for link in kept_written.written.rows))
        self.assertEqual(
            [(link.native_row.split(':', 1)[1], link.turn_ref, link.turn_kind) for link in kept_written.written.rows],
            [('step-0', 'step-0', 'prompt'), ('step-1', 'step-0', 'prompt'), ('step-2', 'step-2', 'prompt')],
        )

    def test_deleted_db_serves_earlier_and_stopped_current_but_retries_live(self):
        """A deleted Antigravity .db serves stored earlier and stopped current generations, and asks to Retry while live."""
        self._replace_history([prompt(0, 'stored prompt'), planner(1, response='stored reply')])
        baseline = normalization.read_normalized(self.root, self.worker)
        old_gen = baseline.generation
        self.assertEqual([turn.id for turn in baseline.transcript.turns], ['step-0'])

        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps(dict(step_index=0, type='USER_INPUT', source='USER_EXPLICIT',
                                       status='DONE', content='stored prompt')) + '\n')
        self.conversation.unlink()

        session = self._session()
        with self.assertRaises(TranscriptUnavailable) as missing:
            self.adapter.normalize_incremental(NormalizeIncrementalRequest(session=session))
        self.assertEqual((missing.exception.state, missing.exception.retry, missing.exception.native_absent),
                         ('unavailable', True, True))
        absent_view = self.adapter.normalization_view(session).source
        self.assertEqual((absent_view.state, absent_view.retry, absent_view.native_absent),
                         ('unavailable', True, True))

        # Live current launch: must Retry rather than falling back to the store.
        props = self.worker / 'properties.json'
        base_props = json.loads(props.read_text())
        launch_id = base_props.get('launch_id') or 'launch-live'
        props.write_text(json.dumps({**base_props, 'launch_id': launch_id}))
        (self.worker / 'runtime.json').write_text(json.dumps({'launch_id': launch_id, 'state': 'running'}))
        with self.assertRaises(transcripts.Retry) as live_err:
            normalization.read_normalized(self.root, self.worker)
        self.assertIs(live_err.exception.native_absent, True)

        # Current launch proven stopped: serves the stored conversation.
        (self.worker / 'runtime.json').write_text(json.dumps({'launch_id': launch_id, 'state': 'stopped'}))
        cleanup = self.worker / 'launches' / launch_id / 'cleanup.json'
        cleanup.parent.mkdir(parents=True, exist_ok=True)
        cleanup.write_text(json.dumps({
            'schema': 1, 'launch_id': launch_id, 'state': 'complete', 'errors': [],
            'completed_at': '2026-12-13T10:00:00Z', 'pid': 1,
        }))
        def summary(doc):
            return [
                (turn.id, turn.kind, turn.source, turn.started_at, turn.ended_at, turn.end_state, turn.end_reason,
                 [(entry.ref, entry.kind, entry.body) for entry in turn.entries])
                for turn in doc.turns
            ]

        stopped = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(summary(stopped.transcript), summary(baseline.transcript))

        # Rebind to a new live generation: the deleted earlier generation is served from the store,
        # while an unsynced earlier generation whose .db is absent still asks to Retry.
        unsynced_id = '3b590b8a-97f8-4f38-87c1-3d5b2d71d111'
        current_id = '7d9a3e40-8a5c-414b-a1fa-b23cc5cf9222'
        live_launch = 'launch-next-live'
        props.write_text(json.dumps({**base_props, 'launch_id': live_launch}))
        (self.worker / 'runtime.json').write_text(json.dumps({'launch_id': live_launch, 'state': 'running'}))
        agents.rebind_session(self.root, self.worker.name, ID, unsynced_id, 'clear', live_launch, home=str(self.home))
        agents.rebind_session(self.root, self.worker.name, unsynced_id, current_id, 'clear', live_launch,
                              home=str(self.home))
        earlier = normalization.read_normalized(self.root, self.worker, generation=old_gen)
        self.assertEqual(summary(earlier.transcript), summary(baseline.transcript))
        unsynced_gen = transcripts._generation(self._session(unsynced_id))
        with self.assertRaises(transcripts.Retry):
            normalization.read_normalized(self.root, self.worker, generation=unsynced_gen)

        # Control: a present corrupt .db is not absent and must fail closed instead of serving the store.
        self.conversation.write_bytes(b'not a sqlite database')
        with self.assertRaises(transcripts.Unavailable) as corrupt_err:
            normalization.read_normalized(self.root, self.worker, generation=old_gen)
        self.assertEqual(corrupt_err.exception.state, 'error')
        self.assertFalse(corrupt_err.exception.retry)

    def test_checkpoint_closes_the_prior_turn_for_sdk_prompts(self):
        """A CHECKPOINT closes an open turn so a following SYSTEM_SDK prompt opens its own turn in all views."""
        shell = call('run_command', {'CommandLine': 'echo hi'})
        rows = [
            prompt(0, 'open turn'),
            step(1, STEP.CHECKPOINT, ('checkpoint', {'session_summary': 'compacted', 'included_step_index_end': 0})),
            planner(2, shell),
            result(3, shell, 'hi'),
            prompt(4, 'sdk follow-up', source=proto.CortexStepSource.SYSTEM_SDK),
            planner(5, response='sdk reply'),
        ]
        self._replace_history(rows)
        session = self._session()
        ordinary = transcripts.turns(self.root, self.worker)
        self.assertEqual([turn.id for turn in ordinary.turns], ['step-0', 'step-4'])
        stored = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([turn.id for turn in stored.transcript.turns], ['step-0', 'step-4'])
        direct = self.adapter.to_normalized(NormalizeReadRequest(session=session))
        self.assertEqual([turn.id for turn in direct.turns], ['step-0', 'step-4'])
        written = normalization.write_normalized(self.root, self.adapter, stored.transcript, home=str(self.home))
        turn_refs = {link.native_row.split(':', 1)[1]: link.turn_ref for link in written.written.rows}
        self.assertEqual(turn_refs['step-0'], 'step-0')
        self.assertEqual(turn_refs['step-4'], 'step-4')
