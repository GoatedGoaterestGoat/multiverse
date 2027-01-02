"""Antigravity normalization through the adapter, core and Plugin API."""
import json
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

from multiverse import normalized_transcript as n
from multiverse.harnesses.agy import (
    AgyAdapter, db, norm_formats as fmt, norm_read, proto, transcripts as agy_transcripts,
)
from multiverse.harnesses.claude import ClaudeAdapter
from multiverse.harnesses.codex import CodexAdapter
from multiverse.harnesses.types import (
    NormalizedResultLink, NormalizedTurnSlice, NormalizeIncrementalRequest, NormalizeReadRequest, NormalizeWriteRequest,
    SessionHandle,
    TargetProvenance, TranscriptUnavailable,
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

    def _write_recovery_log(self, *rows):
        path = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps({
            'step_index': index, 'type': kind.name, 'source': 'MODEL',
            'created_at': f'1970-01-01T00:01:{40 + index}Z', **data,
        }) + '\n' for index, kind, data in rows))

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

        # Actual DB rewrites rotate trajectory_id and must still invalidate cursors while the old JSONL is present.
        rows[1] = planner(1, response='rewritten earlier answer')
        self.conversation.write_bytes(db.write_database(replace(META, trajectory_id='rewritten'), [*rows, *db_only]))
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
        self.assertEqual(third.row_order, (f'{ID}:step-3', f'{ID}:step-4'))
        self.assertEqual(third.updates, ())
        self.assertEqual(third.rows[0].result_links, {
            0: NormalizedResultLink(call_row=f'{ID}:step-2', answers=True, in_call_turn=True),
        })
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

    def test_store_fork_matched_result_answers_the_forks_own_call(self):
        """A fork whose batch 1 stored a tool call itself must mark it answered when batch 2 matches the result."""
        shell = call('run_command', {'CommandLine': 'echo ok'})
        shared = [prompt(0, 'run'), planner(1, shell),
                  result(2, shell, fmt.build_shell(fmt.Shell('completed', 'ok', 0)))]
        self._replace_history([*shared, planner(3, response='done')])
        fork_id = 'b41f78c2-2d1a-4f10-8e33-9b81e2c44f01'
        self._replace_history([*shared, prompt(3, 'forked'), planner(4, response='fork reply')],
                              trajectory='fork-trajectory', parents=((ID, 2, FORK),),
                              identity=fork_id, parent_conversation=ID)
        orig_session = self._session(ID)
        fork_session = self._session(fork_id)

        # 1. Original syncs step-0 only; fork joins on step-0 and stores step-1 (the tool call) as its own row.
        normalized_store.sync_session_slice(self.root, self.worker, self.adapter, orig_session,
                                            max_rows=1, max_batches=1)
        normalized_store.sync_session_slice(self.root, self.worker, self.adapter, fork_session,
                                            max_rows=2, max_batches=1)
        # 2. Original finishes syncing through step-2 (the tool result); fork's batch 2 matches step-2 from original.
        normalized_store.sync_session(self.root, self.worker, self.adapter, orig_session)
        normalized_store.sync_session(self.root, self.worker, self.adapter, fork_session)

        props = self.worker / 'properties.json'
        source_props = props.read_text()
        props.write_text(json.dumps({**json.loads(source_props), 'native_session_id': fork_id}))
        fork_direct = self.adapter.to_normalized(NormalizeReadRequest(session=fork_session))
        fork_stored = normalization.read_normalized(self.root, self.worker).transcript
        for doc in (fork_direct, fork_stored):
            tool_call, = _parts(doc, 'tool_call')
            tool_result, = _parts(doc, 'tool_result')
            self.assertFalse(tool_call.unanswered)
            self.assertEqual(tool_result.call_id, tool_call.call_id)
        props.write_text(source_props)
        orig_stored = normalization.read_normalized(self.root, self.worker).transcript
        orig_call, = _parts(orig_stored, 'tool_call')
        self.assertFalse(orig_call.unanswered)

    def test_store_fork_matched_prompt_ends_the_forks_own_turn(self):
        """A matched prompt must still record the end of an earlier open turn that the fork stored itself."""
        shell = call('run_command', {'CommandLine': 'echo open'})
        shared = [
            prompt(0, 'first'),
            planner(1, response='first reply'),
            prompt(2, 'open turn'),
            planner(3, shell),
            prompt(4, 'next prompt'),
        ]
        self._replace_history([*shared, planner(5, response='orig reply')])
        fork_id = 'd93c44b1-71a0-4e92-a2c1-5e641f007812'
        self._replace_history([*shared, planner(5, response='fork reply')],
                              trajectory='fork-turn-end', parents=((ID, 4, FORK),),
                              identity=fork_id, parent_conversation=ID)
        orig_session = self._session(ID)
        fork_session = self._session(fork_id)

        # 1. Original syncs steps 0..1; fork joins on 0..1 and stores its own open turn (steps 2..3).
        normalized_store.sync_session_slice(self.root, self.worker, self.adapter, orig_session,
                                            max_rows=2, max_batches=1)
        normalized_store.sync_session_slice(self.root, self.worker, self.adapter, fork_session,
                                            max_rows=4, max_batches=1)
        # 2. Original finishes through step-4; fork's next slice matches step-4, which closes turn step-2.
        normalized_store.sync_session(self.root, self.worker, self.adapter, orig_session)
        normalized_store.sync_session(self.root, self.worker, self.adapter, fork_session)

        props = self.worker / 'properties.json'
        source_props = props.read_text()
        props.write_text(json.dumps({**json.loads(source_props), 'native_session_id': fork_id}))
        fork_direct = self.adapter.to_normalized(NormalizeReadRequest(session=fork_session))
        fork_stored = normalization.read_normalized(self.root, self.worker).transcript
        self.assertEqual([turn.id for turn in fork_stored.turns], ['step-0', 'step-2', 'step-4'])
        self.assertIsNotNone(fork_direct.turns[1].end_state)
        self.assertEqual((fork_stored.turns[1].end_state, fork_stored.turns[1].ended_at),
                         (fork_direct.turns[1].end_state, fork_direct.turns[1].ended_at))
        (self.home / 'conversations' / f'{fork_id}.db').unlink()
        with patch.object(normalization, '_is_launch_proven_stopped', return_value=True):
            fork_gone = normalization.read_normalized(self.root, self.worker).transcript
        self.assertEqual((fork_gone.turns[1].end_state, fork_gone.turns[1].ended_at),
                         (fork_direct.turns[1].end_state, fork_direct.turns[1].ended_at))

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

        # Control: a stopped written session whose .db was never read must refuse fallback without permanent Retry.
        unread_id = '66f1995d-7ef1-4bb9-9c2d-9f43248f0a11'
        unread = normalization.write_normalized(self.root, self.adapter, foreign,
                                                home=str(self.home), native_id=unread_id)
        self.assertTrue(all(link.turn_ref and link.turn_kind for link in unread.written.rows))
        normalized_store.record_written_session(
            self.worker, source_harness='agy', source_native_id=ID, target_harness='agy', write_result=unread)
        props.write_text(json.dumps({**base_props, 'native_session_id': unread_id}))
        with self.assertRaises(transcripts.Unavailable) as unread_err:
            normalization.read_normalized(self.root, self.worker)
        self.assertFalse(unread_err.exception.retry)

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
        with self.assertRaises(transcripts.Unavailable) as unsynced_err:
            normalization.read_normalized(self.root, self.worker, generation=unsynced_gen)
        self.assertFalse(unsynced_err.exception.retry)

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

    def _seed_clearable_conversation(self):
        task_sender = f'{ID}/task-1'
        times = [f'1970-01-01T00:01:{40 + i:02d}Z' for i in range(7)]
        task_envelope = (
            f'[Message] timestamp={times[2]} sender={task_sender} '
            'priority=MESSAGE_PRIORITY_HIGH content=Task id "task-1" finished with result:\nBackground build passed'
        )
        full_rows = [
            prompt(0, 'first question'),
            planner(1, response='first answer'),
            step(2, STEP.SYSTEM_MESSAGE, ('system_message', {
                'message': task_envelope, 'event_type': 'task_notification',
                'agent_message': {'sender': task_sender, 'content': 'Task id "task-1" finished with result:\nBackground build passed', 'priority': 3},
            }), metadata={'source': proto.CortexStepSource.SYSTEM}),
            planner(3, response='task reply'),
            step(4, STEP.CHECKPOINT, ('checkpoint', {'session_summary': 'compacted summary', 'included_step_index_end': 3}),
                 metadata={'source': proto.CortexStepSource.SYSTEM}),
            prompt(5, 'current question'),
            planner(6, response='current answer'),
        ]
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        jsonl_rows = (
            dict(step_index=0, type='USER_INPUT', source='USER_EXPLICIT', status='DONE', created_at=times[0], content='first question'),
            dict(step_index=1, type='PLANNER_RESPONSE', source='MODEL', status='DONE', created_at=times[1], content='first answer'),
            dict(step_index=2, type='SYSTEM_MESSAGE', source='SYSTEM', status='DONE', created_at=times[2], content=task_envelope),
            dict(step_index=3, type='PLANNER_RESPONSE', source='MODEL', status='DONE', created_at=times[3], content='task reply'),
            dict(step_index=4, type='CHECKPOINT', source='SYSTEM', status='DONE', created_at=times[4], content='compacted summary'),
            dict(step_index=5, type='USER_INPUT', source='USER_EXPLICIT', status='DONE', created_at=times[5], content='current question'),
            dict(step_index=6, type='PLANNER_RESPONSE', source='MODEL', status='DONE', created_at=times[6], content='current answer'),
        )
        log.write_text(''.join(json.dumps(item) + '\n' for item in jsonl_rows))

        def cleared_stub(idx, kind, source=proto.CortexStepSource.MODEL):
            meta = {'created_at': {'seconds': 100 + idx}, 'source': source}
            return db.StepRow.from_step(idx, proto.CortexStep.build(type=kind, status=STATUS.CLEARED, metadata=meta))

        cleared_rows = [
            step(0, STEP.USER_INPUT, ('user_input', {'user_response': 'first question'}),
                 status=STATUS.CLEARED, metadata={'source': proto.CortexStepSource.USER_EXPLICIT}),
            cleared_stub(1, STEP.PLANNER_RESPONSE),
            cleared_stub(2, STEP.SYSTEM_MESSAGE, proto.CortexStepSource.SYSTEM),
            cleared_stub(3, STEP.PLANNER_RESPONSE),
            cleared_stub(4, STEP.CHECKPOINT, proto.CortexStepSource.SYSTEM),
            full_rows[5],
            full_rows[6],
        ]
        return full_rows, cleared_rows

    def test_clearing_old_steps_preserves_stored_turns_entries_and_cursors(self):
        """Antigravity CLEARED eviction must leave already-stored turns, entries and cursors intact."""
        full_rows, cleared_rows = self._seed_clearable_conversation()
        self._replace_history(full_rows)
        before = normalization.read_normalized(self.root, self.worker)
        first_page = normalization.read_normalized(self.root, self.worker, limit=1)
        self.assertEqual([turn.id for turn in before.transcript.turns], ['step-0', 'step-2', 'step-5'])

        self._replace_history(cleared_rows)
        after = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(after.transcript.turns, before.transcript.turns)
        following = normalization.read_normalized(self.root, self.worker, after=first_page.next)
        self.assertEqual([turn.id for turn in following.transcript.turns], ['step-2', 'step-5'])
        self.assertTrue(normalization.read_normalized(self.root, self.worker, after=before.next).at_end)

    def test_first_read_after_clearing_matches_ordinary_turns_and_recovers_log_text(self):
        """A first read after CLEARED eviction matches ordinary turn IDs and recovers stripped text from JSONL."""
        _, cleared_rows = self._seed_clearable_conversation()
        self._replace_history(cleared_rows)
        ordinary = transcripts.turns(self.root, self.worker)
        stored = normalization.read_normalized(self.root, self.worker)
        direct = self.adapter.to_normalized(NormalizeReadRequest(session=self._session()))
        self.assertEqual([turn.id for turn in ordinary.turns], ['step-0', 'step-2', 'step-5'])
        self.assertEqual([turn.id for turn in stored.transcript.turns], [turn.id for turn in ordinary.turns])
        self.assertEqual([turn.id for turn in direct.turns], [turn.id for turn in ordinary.turns])
        self.assertEqual([turn.in_context for turn in stored.transcript.turns], [False, True, True])
        self.assertEqual([entry.in_context for entry in stored.transcript.turns[1].entries], [False, False, True])
        self.assertTrue(all(not entry.abandoned for turn in stored.transcript.turns for entry in turn.entries))
        texts = [body.parts[0].text for body in _parts(stored.transcript, 'text')]
        self.assertEqual(texts, ['first answer', 'task reply', 'current answer'])
        compactions = _parts(stored.transcript, 'compaction')
        self.assertEqual([item.summary for item in compactions], ['compacted summary'])
        self.assertTrue(any('cleared step payload' in item for item in direct.lost))

    def test_cleared_wrapped_task_notice_survives_whole_and_shell_eviction_and_deleted_db(self):
        """Wrapped JSONL task notices recover their prompt and turn ID after whole or shell clearing and DB deletion."""
        intro = (
            'The following is a <SYSTEM_MESSAGE> not actually sent by the user. '
            'It is provided by the system as important information to pay attention to.\n\n<SYSTEM_MESSAGE>\n'
        )
        for shell in (False, True):
            with self.subTest(shell=shell):
                identity = str(uuid4())
                worker = self.agent(f'wrapped-{identity[:8]}', harness='agy', native_id=identity,
                                    native_session_home=str(self.home), native_session_provider='agy')
                _, rows = self._seed_clearable_conversation()
                src_log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
                lines = [json.loads(line) for line in src_log.read_text().splitlines()]
                lines[2]['content'] = f"{intro}{lines[2]['content']}\n</SYSTEM_MESSAGE>"
                dst_log = self.home / 'brain' / identity / '.system_generated' / 'logs' / 'transcript_full.jsonl'
                dst_log.parent.mkdir(parents=True, exist_ok=True)
                dst_log.write_text(''.join(json.dumps(item) + '\n' for item in lines))
                if shell:
                    rows[2] = db.StepRow.from_step(2, proto.CortexStep.build(
                        type=STEP.SYSTEM_MESSAGE, status=STATUS.CLEARED,
                        metadata={'created_at': {'seconds': 102}, 'source': proto.CortexStepSource.SYSTEM},
                        system_message={'agent_message': {'priority': 3}},
                    ))
                self._replace_history(rows, trajectory=identity, identity=identity)
                there = normalization.read_normalized(self.root, worker).transcript.turns
                self.assertEqual([turn.id for turn in there], ['step-0', 'step-2', 'step-5'])
                self.assertEqual(there[1].source, 'task_notice')
                self.assertEqual(there[1].entries[0].kind, 'task_notice')
                (self.home / 'conversations' / f'{identity}.db').unlink()
                with patch.object(normalization, '_is_launch_proven_stopped', return_value=True):
                    gone = normalization.read_normalized(self.root, worker).transcript.turns
                self.assertEqual([(turn.id, turn.source) for turn in gone],
                                 [(turn.id, turn.source) for turn in there])
                self.assertEqual([entry.kind for entry in gone[1].entries],
                                 [entry.kind for entry in there[1].entries])

    def test_cleared_system_shell_carries_event_type_render_info_and_agent_message(self):
        """A cleared system_message shell keeps event_type, render_info and agent_message when recovering log text."""
        intro = (
            'The following is a <SYSTEM_MESSAGE> not actually sent by the user. '
            'It is provided by the system as important information to pay attention to.\n\n<SYSTEM_MESSAGE>\n'
        )
        task_env = (
            '[Message] timestamp=1970-01-01T00:01:42Z sender=foreign-task-7 '
            'priority=MESSAGE_PRIORITY_HIGH content=Build finished'
        )
        cron_env = (
            '[Message] timestamp=1970-01-01T00:01:44Z sender=sched-1 '
            'priority=MESSAGE_PRIORITY_HIGH content=Check CI'
        )
        rows = [
            prompt(0, 'first'),
            planner(1, response='first reply'),
            db.StepRow.from_step(2, proto.CortexStep.build(
                type=STEP.SYSTEM_MESSAGE, status=STATUS.CLEARED,
                metadata={'created_at': {'seconds': 102}, 'source': proto.CortexStepSource.SYSTEM},
                system_message={'event_type': 'task_notification',
                                'agent_message': {'sender': 'foreign-task-7', 'priority': 3}},
            )),
            planner(3, response='task reply'),
            db.StepRow.from_step(4, proto.CortexStep.build(
                type=STEP.SYSTEM_MESSAGE, status=STATUS.CLEARED,
                metadata={'created_at': {'seconds': 104}, 'source': proto.CortexStepSource.SYSTEM},
                system_message={'event_type': 'task_notification', 'render_info': {'title': 'Cron trigger #3'},
                                'agent_message': {'sender': 'sched-1', 'priority': 3}},
            )),
            planner(5, response='cron reply'),
            db.StepRow.from_step(6, proto.CortexStep.build(
                type=STEP.SYSTEM_MESSAGE, status=STATUS.CLEARED,
                metadata={'created_at': {'seconds': 106}, 'source': proto.CortexStepSource.SYSTEM},
                system_message={'event_type': 'agent_message',
                                'agent_message': {'sender': 'worker-peer', 'recipient': 'lead-agent', 'priority': 3}},
            )),
            planner(7, response='peer reply'),
        ]
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(''.join(json.dumps(item) + '\n' for item in (
            dict(step_index=0, type='USER_INPUT', source='USER_EXPLICIT', status='DONE',
                 created_at='1970-01-01T00:01:40Z', content='first'),
            dict(step_index=1, type='PLANNER_RESPONSE', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:41Z', content='first reply'),
            dict(step_index=2, type='SYSTEM_MESSAGE', source='SYSTEM', status='DONE',
                 created_at='1970-01-01T00:01:42Z', content=f'{intro}{task_env}\n</SYSTEM_MESSAGE>'),
            dict(step_index=3, type='PLANNER_RESPONSE', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:43Z', content='task reply'),
            dict(step_index=4, type='SYSTEM_MESSAGE', source='SYSTEM', status='DONE',
                 created_at='1970-01-01T00:01:44Z', content=f'{intro}{cron_env}\n</SYSTEM_MESSAGE>'),
            dict(step_index=5, type='PLANNER_RESPONSE', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:45Z', content='cron reply'),
            dict(step_index=6, type='SYSTEM_MESSAGE', source='SYSTEM', status='DONE',
                 created_at='1970-01-01T00:01:46Z', content=f'{intro}ready to merge\n</SYSTEM_MESSAGE>'),
            dict(step_index=7, type='PLANNER_RESPONSE', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:47Z', content='peer reply'),
        )))
        self._replace_history(rows)
        session = self._session()
        direct = self.adapter.to_normalized(NormalizeReadRequest(session=session))
        stored = normalization.read_normalized(self.root, self.worker).transcript
        for doc in (direct, stored):
            self.assertEqual([turn.id for turn in doc.turns], ['step-0', 'step-2', 'step-4', 'step-6'])
            self.assertEqual([turn.source for turn in doc.turns[1:]], ['task_notice', 'schedule', 'agent'])
            task_entry, cron_entry, peer_entry = (turn.entries[0] for turn in doc.turns[1:])
            self.assertEqual((task_entry.kind, task_entry.body.task_id), ('task_notice', 'foreign-task-7'))
            self.assertEqual((cron_entry.kind, cron_entry.body.kind, cron_entry.body.iteration),
                             ('scheduled_prompt', 'cron', 3))
            self.assertEqual((peer_entry.kind, peer_entry.body.sender, peer_entry.body.recipient),
                             ('agent_message', 'worker-peer', 'lead-agent'))

    def test_checkpoint_at_batch_boundary_persists_compacted_state(self):
        """A CHECKPOINT at the end of a store batch keeps the prior turn closed for a following SDK prompt."""
        rows = [
            prompt(0, 'open turn'),
            step(1, STEP.CHECKPOINT, ('checkpoint', {'session_summary': 'compacted', 'included_step_index_end': 0})),
            prompt(2, 'sdk follow-up', source=proto.CortexStepSource.SYSTEM_SDK),
            planner(3, response='sdk reply'),
        ]
        self._replace_history(rows)
        session = self._session()
        _, _, has_more = normalized_store.sync_session_slice(
            self.root, self.worker, self.adapter, session, max_rows=2, max_batches=1)
        self.assertTrue(has_more)
        there = normalization.read_normalized(self.root, self.worker).transcript.turns
        self.assertEqual([turn.id for turn in there], ['step-0', 'step-2'])
        self.conversation.unlink()
        with patch.object(normalization, '_is_launch_proven_stopped', return_value=True):
            gone = normalization.read_normalized(self.root, self.worker).transcript.turns
        self.assertEqual([turn.id for turn in gone], ['step-0', 'step-2'])

    def test_cleared_planner_recovers_the_original_end_state_before_a_cleared_notice(self):
        """Cold reads recover interrupted or failed cleared replies so a following cleared notice still opens its turn."""
        cases = (
            (STATUS.CANCELED, 'interrupted', None),
            (STATUS.INTERRUPTED, 'interrupted', 'shutdown'),
        )
        for status, expected_end, reason in cases:
            for text in ('partial answer', ''):
                with self.subTest(status=status, text=text):
                    identity = str(uuid4())
                    worker = self.agent(f'cleared-{identity[:8]}', harness='agy', native_id=identity,
                                        native_session_home=str(self.home), native_session_provider='agy')
                    session = self._session(identity, worker)
                    task_sender = f'{identity}/task-1'
                    task_envelope = (
                        f'[Message] timestamp=1970-01-01T00:01:42Z sender={task_sender} '
                        'priority=MESSAGE_PRIORITY_HIGH content=Task id "task-1" finished with result:\ndone'
                    )
                    notice = step(2, STEP.SYSTEM_MESSAGE, ('system_message', {
                        'message': task_envelope, 'event_type': 'task_notification',
                        'agent_message': {'sender': task_sender,
                                          'content': 'Task id "task-1" finished with result:\ndone', 'priority': 3},
                    }), metadata={'source': proto.CortexStepSource.SYSTEM})
                    rows = [prompt(0, 'first'), planner(1, response=text, status=status),
                            notice, planner(3, response='after notice')]
                    self._replace_history(rows, trajectory=identity, identity=identity)
                    request = NormalizeReadRequest(session=session)
                    baseline = self.adapter.to_normalized(request)
                    self.assertEqual([turn.id for turn in baseline.turns], ['step-0', 'step-2'])
                    self.assertEqual((baseline.turns[0].end_state, baseline.turns[0].end_reason), (expected_end, reason))
                    self.assertEqual((baseline.turns[1].source, baseline.turns[1].started_at),
                                     ('task_notice', '1970-01-01T00:01:42Z'))

                    log = self.home / 'brain' / identity / '.system_generated' / 'logs' / 'transcript_full.jsonl'
                    log.parent.mkdir(parents=True)
                    log.write_text(''.join(json.dumps(row) + '\n' for row in (
                        dict(step_index=0, type='USER_INPUT', source='USER_EXPLICIT',
                             created_at='1970-01-01T00:01:40Z', status='DONE', content='first'),
                        dict(step_index=1, type='PLANNER_RESPONSE', source='MODEL',
                             created_at='1970-01-01T00:01:41Z', status=status.name, content=text),
                        dict(step_index=2, type='SYSTEM_MESSAGE', source='SYSTEM',
                             created_at='1970-01-01T00:01:42Z', status='DONE', content=task_envelope),
                        dict(step_index=3, type='PLANNER_RESPONSE', source='MODEL',
                             created_at='1970-01-01T00:01:43Z', status='DONE', content='after notice'),
                    )))
                    rows[1] = db.StepRow.from_step(1, proto.CortexStep.build(
                        type=STEP.PLANNER_RESPONSE, status=STATUS.CLEARED, metadata={'created_at': {'seconds': 101}},
                    ))
                    rows[2] = db.StepRow.from_step(2, proto.CortexStep.build(
                        type=STEP.SYSTEM_MESSAGE, status=STATUS.CLEARED, metadata={'created_at': {'seconds': 102}},
                    ))
                    self._replace_history(rows, trajectory=identity, identity=identity)
                    view = self.adapter.normalization_view(session)
                    self.assertEqual(view.rows[1].turn_end_state, expected_end)
                    self.assertEqual((view.rows[2].label, view.rows[2].source), ('prompt', 'task-notification'))
                    recovered = self.adapter.to_normalized(request)
                    first = normalization.read_normalized(self.root, worker, limit=1)
                    self.assertFalse(first.at_end)
                    second = normalization.read_normalized(self.root, worker, after=first.next, limit=1)
                    for turns in (recovered.turns, first.transcript.turns + second.transcript.turns):
                        self.assertEqual([(turn.id, turn.end_state) for turn in turns],
                                         [('step-0', expected_end), ('step-2', 'finished')])
                        self.assertEqual((turns[0].end_state, turns[0].end_reason, turns[0].ended_at),
                                         (baseline.turns[0].end_state, baseline.turns[0].end_reason,
                                          baseline.turns[0].ended_at))
                        self.assertEqual((turns[1].source, turns[1].started_at),
                                         (baseline.turns[1].source, baseline.turns[1].started_at))
                        self.assertEqual([part.text for entry in turns[0].entries if entry.kind == 'text'
                                          for part in entry.body.parts], [text] if text else [])

        # Cleared ERROR and INVALID replies also recover error end state from the log line on direct read
        # (and via normalization_view once agy/transcripts.py emits stop='error' with auto-retry handling).
        for status in (STATUS.ERROR, STATUS.INVALID):
            with self.subTest(status=status):
                identity = str(uuid4())
                worker = self.agent(f'cleared-err-{identity[:8]}', harness='agy', native_id=identity,
                                    native_session_home=str(self.home), native_session_provider='agy')
                session = self._session(identity, worker)
                log = self.home / 'brain' / identity / '.system_generated' / 'logs' / 'transcript_full.jsonl'
                log.parent.mkdir(parents=True)
                log.write_text(json.dumps(dict(step_index=1, type='PLANNER_RESPONSE', source='MODEL',
                                               created_at='1970-01-01T00:01:41Z', status=status.name, content='')) + '\n')
                self._replace_history([
                    prompt(0, 'first'),
                    db.StepRow.from_step(1, proto.CortexStep.build(
                        type=STEP.PLANNER_RESPONSE, status=STATUS.CLEARED, metadata={'created_at': {'seconds': 101}})),
                ], trajectory=identity, identity=identity)
                self.assertEqual(self.adapter.to_normalized(NormalizeReadRequest(session=session)).turns[0].end_state,
                                 'error')

    def test_cleared_error_before_retained_notice_or_retry(self):
        """A retained task notice opens a turn after a cleared error while an automatic retry stays in the same turn."""
        real_jsonl = agy_transcripts._view_from_jsonl

        def with_error_stop(*args, **kwargs):
            view = real_jsonl(*args, **kwargs)
            rows = tuple(
                replace(row, stop='error', ends_turn=False) if row.ref == 'step-1' else row
                for row in view.rows
            )
            return replace(view, rows=rows)

        for status in (STATUS.ERROR, STATUS.INVALID):
            for notice_follows in (False, True):
                with self.subTest(status=status, notice_follows=notice_follows):
                    identity = str(uuid4())
                    worker = self.agent(f'error-recovery-{identity[:8]}', harness='agy', native_id=identity,
                                        native_session_home=str(self.home), native_session_provider='agy')
                    session = self._session(identity, worker)
                    task_text = (
                        f'[Message] timestamp=1970-01-01T00:01:42Z sender={identity}/task-1 '
                        'priority=MESSAGE_PRIORITY_HIGH content=Task id "task-1" finished with result:\ndone'
                    )
                    failed = db.StepRow.from_step(1, proto.CortexStep.build(
                        type=STEP.PLANNER_RESPONSE, status=STATUS.CLEARED, metadata={'created_at': {'seconds': 101}},
                    ))
                    rows = [prompt(0, 'first'), failed]
                    logged = [(0, 'USER_INPUT', 'USER_EXPLICIT', 'DONE', 'first'),
                              (1, 'PLANNER_RESPONSE', 'MODEL', status.name, '')]
                    if notice_follows:
                        rows.append(system(2, task_text, event='task_notification'))
                        logged.append((2, 'SYSTEM_MESSAGE', 'SYSTEM', 'DONE', task_text))
                    reply = len(rows)
                    rows.append(planner(reply, response='answer'))
                    logged.append((reply, 'PLANNER_RESPONSE', 'MODEL', 'DONE', 'answer'))
                    log = self.home / 'brain' / identity / '.system_generated' / 'logs' / 'transcript_full.jsonl'
                    log.parent.mkdir(parents=True)
                    log.write_text(''.join(json.dumps(dict(step_index=idx, type=kind, source=source, status=state,
                                                           created_at=f'1970-01-01T00:01:{40 + idx}Z', content=content))
                                           + '\n' for idx, kind, source, state, content in logged))
                    self._replace_history(rows, trajectory=identity, identity=identity)

                    expected = ([('step-0', 'error'), ('step-2', 'finished')] if notice_follows
                                else [('step-0', 'finished')])
                    with patch.object(agy_transcripts, '_view_from_jsonl', side_effect=with_error_stop):
                        direct = self.adapter.to_normalized(NormalizeReadRequest(session=session))
                        stored = normalization.read_normalized(self.root, worker)
                    self.assertTrue(stored.at_end)
                    for turns in (direct.turns, stored.transcript.turns):
                        self.assertEqual([(turn.id, turn.end_state) for turn in turns], expected)

    def test_partially_cleared_planner_with_text_and_stripped_tools_keeps_turn_open(self):
        """A cleared reply keeping text without tool calls stays open when the log records tool_calls."""
        shell = call('run_command', {'CommandLine': 'echo working'})
        task_text = (
            f'[Message] timestamp=1970-01-01T00:01:43Z sender={ID}/task-1 '
            'priority=MESSAGE_PRIORITY_HIGH content=Task id "task-1" finished with result:\ndone'
        )
        rows = [
            prompt(0, 'first'),
            planner(1, response='working on it', status=STATUS.CLEARED),
            result(2, shell, fmt.build_shell(fmt.Shell('completed', 'working', 0)), status=STATUS.CLEARED),
            system(3, task_text, event='task_notification'),
            planner(4, response='all done'),
        ]
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(''.join(json.dumps(item) + '\n' for item in (
            dict(step_index=0, type='USER_INPUT', source='USER_EXPLICIT', status='DONE',
                 created_at='1970-01-01T00:01:40Z', content='first'),
            dict(step_index=1, type='PLANNER_RESPONSE', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:41Z', content='working on it',
                 tool_calls=[{'id': shell.get('id'), 'name': 'run_command'}]),
            dict(step_index=2, type='GENERIC', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:42Z', content='working'),
            dict(step_index=3, type='SYSTEM_MESSAGE', source='SYSTEM', status='DONE',
                 created_at='1970-01-01T00:01:43Z', content=task_text),
            dict(step_index=4, type='PLANNER_RESPONSE', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:44Z', content='all done'),
        )))
        self._replace_history(rows)
        session = self._session()
        ordinary = transcripts.turns(self.root, self.worker)
        self.assertEqual([turn.id for turn in ordinary.turns], ['step-0'])
        view = self.adapter.normalization_view(session)
        self.assertFalse(view.rows[1].ends_turn)
        self.assertIsNone(view.rows[1].turn_end_state)
        self.assertEqual(view.rows[3].label, 'meta')
        direct = self.adapter.to_normalized(NormalizeReadRequest(session=session))
        stored = normalization.read_normalized(self.root, self.worker).transcript
        self.conversation.unlink()
        with patch.object(normalization, '_is_launch_proven_stopped', return_value=True):
            gone = normalization.read_normalized(self.root, self.worker).transcript
        for doc in (direct, stored, gone):
            self.assertEqual([turn.id for turn in doc.turns], ['step-0'])
            self.assertEqual(doc.turns[0].end_state, 'finished')

    def test_empty_cleared_result_is_a_zero_entry_history_row(self):
        """Cold store sync keeps the native watermark without inventing an active result."""
        metadata = proto.CortexStepMetadata.build(created_at={'seconds': 101}, source=proto.CortexStepSource.MODEL)
        stub = db.StepRow(1, STEP.GENERIC, STATUS.CLEARED, metadata=metadata.to_bytes())
        self._replace_history([prompt(0, 'question'), stub, planner(2, response='answer')])
        session = self._session()
        batch = self.adapter.normalize_incremental(NormalizeIncrementalRequest(session=session))
        self.assertEqual((batch.rows[1].native_row, batch.rows[1].entries), (f'{ID}:step-1', ()))
        view = self.adapter.normalization_view(session)
        self.assertIn(1, view.history)
        page = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(_parts(page.transcript, 'tool_result'), [])
        self.assertIn('cleared tool result could not be recovered', page.transcript.lost)

    def test_cleared_result_pairing_survives_store_batch_boundaries(self):
        """A split batch must preserve both live-result precedence and ambiguous cleared results."""
        cases = (
            (None, False, ('call',), False),
            (STATUS.DONE, False, ('step-2-call-1', 'call'), False),
            (STATUS.DONE, True, ('step-2-call-1', 'call'), False),
            (STATUS.CLEARED, False, ('step-2-call-1', 'step-3-call-1'), True),
        )
        for following, modified_id, result_ids, unanswered in cases:
            with self.subTest(following=following, modified_id=modified_id):
                identity = str(uuid4())
                worker = self.agent(f'cleared-tools-{identity[:8]}', harness='agy', native_id=identity,
                                    native_session_home=str(self.home), native_session_provider='agy')
                session = self._session(identity, worker)
                shell = call('run_command', {'CommandLine': 'echo result'})
                rows = [prompt(0, 'run'), planner(1, shell), result(2, shell, 'evicted', status=STATUS.CLEARED)]
                if following is not None:
                    native = call('run_command', {'CommandLine': 'echo result'}, id='different-id') if modified_id else shell
                    rows.extend((result(3, native, fmt.build_shell(fmt.Shell('completed', 'result', 0)),
                                        status=following, modified=shell if modified_id else None),
                                 planner(4, response='finished')))
                self._replace_history(rows, trajectory=identity, identity=identity)
                direct = self.adapter.to_normalized(NormalizeReadRequest(session=session))
                _, _, has_more = normalized_store.sync_session_slice(
                    self.root, worker, self.adapter, session, max_rows=3, max_batches=1)
                self.assertEqual(has_more, following is not None)
                cold = normalization.read_normalized(self.root, worker).transcript
                for doc in (direct, cold):
                    tool_call, = _parts(doc, 'tool_call')
                    self.assertEqual((tool_call.call_id, tool_call.unanswered), ('call', unanswered))
                    self.assertEqual(tuple(item.call_id for item in _parts(doc, 'tool_result')), result_ids)

    def test_background_step_completion_keeps_normalized_cursors_valid(self):
        """A background step finishing in place must not move positions or break a cursor after it."""
        shell = call('run_command', {'CommandLine': 'sleep 1'})
        bg = proto.TaskDetails.build(id=f'{ID}/task-bg')
        running_rows = [
            prompt(0, 'start bg'),
            planner(1, shell),
            result(2, shell, f'Tool is running as a background task with task id: {ID}/task-bg',
                   status=STATUS.RUNNING, task_details=bg),
            planner(3, response='started'),
            prompt(4, 'later prompt'),
            planner(5, response='later reply'),
        ]
        self._replace_history(running_rows)
        self.assertFalse(self.adapter.normalization_view(self._session()).source.stable_rows)
        self.assertFalse(self.adapter.transcript_view(self._session()).source.stable_rows)
        first_page = normalization.read_normalized(self.root, self.worker, limit=1)
        ordinary_first = transcripts.turns(self.root, self.worker, limit=1)
        before_end = normalization.read_normalized(self.root, self.worker)
        self.assertEqual([turn.id for turn in before_end.transcript.turns], ['step-0', 'step-4'])

        done_rows = list(running_rows)
        done_rows[2] = result(2, shell, fmt.build_shell(fmt.Shell('completed', 'bg done', 0)), status=STATUS.DONE)
        self._replace_history(done_rows)
        after_first = normalization.read_normalized(self.root, self.worker, after=first_page.next)
        self.assertEqual([turn.id for turn in after_first.transcript.turns], ['step-4'])
        self.assertEqual([turn.id for turn in transcripts.turns(self.root, self.worker, after=ordinary_first.next).turns], ['step-4'])
        self.assertTrue(normalization.read_normalized(self.root, self.worker, after=before_end.next).at_end)
        refreshed = normalization.read_normalized(self.root, self.worker)
        self.assertIn('bg done', _parts(refreshed.transcript, 'tool_result')[0].content[0].text)

    def test_slash_command_opens_a_prompt_turn_while_keeping_user_command_entry(self):
        """Antigravity slash commands like /compact open a prompt turn in all views while preserving UserCommand."""
        slash = step(0, STEP.USER_INPUT, ('user_input', {
            'user_response': '/compact focus on tests',
            'items': [{'item': {'slash_command': {'info': {'name': 'compact'}}}}, {'text': 'focus on tests'}],
        }), metadata={'source': proto.CortexStepSource.USER_EXPLICIT})
        self._replace_history([slash, planner(1, response='compacted')])
        ordinary = transcripts.turns(self.root, self.worker)
        stored = normalization.read_normalized(self.root, self.worker)
        direct = self.adapter.to_normalized(NormalizeReadRequest(session=self._session()))
        self.assertEqual([(t.id, t.kind) for t in ordinary.turns], [('step-0', 'prompt')])
        self.assertEqual([(t.id, t.kind) for t in stored.transcript.turns], [('step-0', 'prompt')])
        self.assertEqual([(t.id, t.kind) for t in direct.turns], [('step-0', 'prompt')])
        self.assertEqual([entry.kind for entry in stored.transcript.turns[0].entries][:2], ['user_command', 'prompt'])

    def test_cleared_tool_calls_recover_across_batch_boundaries_and_convert_to_codex_and_claude(self):
        """Splitting a batch between a cleared planner and its tool steps must match direct reads and avoid orphan results."""
        def cleared_step(idx, kind, *, tool_id=None, tool_name=None):
            meta = {'created_at': {'seconds': 100 + idx}}
            if tool_id is not None or tool_name is not None:
                meta['tool_call'] = proto.ChatToolCall.build(id=tool_id or '', name=tool_name or '')
            return db.StepRow.from_step(idx, proto.CortexStep.build(type=kind, status=STATUS.CLEARED, metadata=meta))

        # Reuse native call_id 'dup' while an earlier live call with 'dup' is still open so step-5 gets a deduplicated
        # normalized call_id distinct from native 'dup', exercising cross-batch native_id restore.
        first_call = call('run_command', {'CommandLine': 'echo first'}, id='dup')
        rows = [
            prompt(0, 'turn one'),
            planner(1, first_call),
            prompt(2, 'turn two'),
            cleared_step(3, STEP.PLANNER_RESPONSE),
            cleared_step(4, STEP.GENERIC, tool_id='dup', tool_name='run_command'),
            cleared_step(5, STEP.GENERIC, tool_id='c-read', tool_name='read_file'),
            planner(6, response='done two'),
        ]
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(''.join(json.dumps(item) + '\n' for item in (
            dict(step_index=3, type='PLANNER_RESPONSE', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:43Z', content='running both',
                 tool_calls=[
                     {'name': 'run_command', 'args': {'CommandLine': 'echo two'}},
                     {'name': 'read_file', 'args': {'Path': '/tmp/notes.txt'}},
                 ]),
            dict(step_index=4, type='GENERIC', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:44Z', content='two'),
            dict(step_index=5, type='GENERIC', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:45Z', content='file text'),
        )))
        self._replace_history(rows)
        session = self._session()
        direct = self.adapter.to_normalized(NormalizeReadRequest(session=session))

        # Sync at batch sizes 1, 2 and 64 so batch boundaries split directly between step-5, step-6 and step-7.
        log_text = log.read_text()
        for batch_size in (1, 2, 64):
            with self.subTest(batch_size=batch_size):
                identity = str(uuid4())
                worker = self.agent(f'worker-b{batch_size}', harness='agy', native_id=identity,
                                    native_session_home=str(self.home), native_session_provider='agy')
                wlog = self.home / 'brain' / identity / '.system_generated' / 'logs' / 'transcript_full.jsonl'
                wlog.parent.mkdir(parents=True, exist_ok=True)
                wlog.write_text(log_text)
                self._replace_history(rows, trajectory=identity, identity=identity)
                s = self._session(identity=identity, directory=worker)
                while normalized_store.sync_session_slice(
                        self.root, worker, self.adapter, s, max_rows=batch_size, max_batches=1)[2]:
                    pass
                stored = normalization.read_normalized(self.root, worker).transcript
                self.assertEqual(
                    [(t.id, [(e.ref, e.kind, getattr(e.body, 'call_id', None), getattr(e.body, 'tool', None),
                              getattr(e.body, 'unanswered', None)) for e in t.entries]) for t in stored.turns],
                    [(t.id, [(e.ref, e.kind, getattr(e.body, 'call_id', None), getattr(e.body, 'tool', None),
                              getattr(e.body, 'unanswered', None)) for e in t.entries]) for t in direct.turns],
                )
        # Recovered calls pair cleanly, so both Codex and Claude writers succeed without orphan-result errors.
        tx = n.NormalizedTranscript(turns=direct.turns, session_id=ID, cwd=str(self.work / 'project'))
        codex_out = CodexAdapter.configured('codex', {}).from_normalized(
            NormalizeWriteRequest(transcript=tx, cwd=str(self.work / 'project')))
        claude_out = ClaudeAdapter.configured('claude', {}).from_normalized(
            NormalizeWriteRequest(transcript=tx, cwd=str(self.work / 'project')))
        self.assertTrue(codex_out.files)
        self.assertTrue(claude_out.files)
        self.assertNotIn('the result of a call that is not in the transcript', claude_out.lost)

    def test_cleared_tool_calls_refuse_when_rewind_cut_is_unconfirmed_in_log(self):
        """An append-only log whose rewind cut is not yet confirmed cannot supply cleared tool calls."""
        def cleared_step(idx, kind, *, tool_id=None, tool_name=None):
            meta = {'created_at': {'seconds': 100 + idx}}
            if tool_id is not None or tool_name is not None:
                meta['tool_call'] = proto.ChatToolCall.build(id=tool_id or '', name=tool_name or '')
            return db.StepRow.from_step(idx, proto.CortexStep.build(type=kind, status=STATUS.CLEARED, metadata=meta))

        rows = [
            prompt(0, 'turn one'),
            cleared_step(1, STEP.PLANNER_RESPONSE),
            cleared_step(2, STEP.GENERIC, tool_id='c-1', tool_name='run_command'),
            planner(3, response='done'),
        ]
        # Log has no repeated step after cut 0, so the DB's rewind at step 0 is unconfirmed for step 1.
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(''.join(json.dumps(item) + '\n' for item in (
            dict(step_index=0, type='USER_INPUT', source='USER_EXPLICIT', status='DONE',
                 created_at='1970-01-01T00:01:40Z', content='turn one'),
            dict(step_index=1, type='PLANNER_RESPONSE', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:41Z', content='old branch',
                 tool_calls=[{'name': 'run_command', 'args': {'CommandLine': 'echo old'}}]),
        )))
        self._replace_history(rows, parents=(('prior-traj', 0, FORK),))
        direct = self.adapter.to_normalized(NormalizeReadRequest(session=self._session()))
        self.assertEqual(_parts(direct, 'tool_call'), [])
        self.assertEqual(len(_parts(direct, 'tool_result')), 1)
        self.assertIn(norm_read._CLEARED_LOST, direct.lost)

    def test_recovered_cleared_call_binds_to_its_proven_step_and_rejects_waiting_targets(self):
        """A recovered call must bind to its exact validated result step and must not prove calls from WAITING steps."""
        cleared_planner = lambda idx: db.StepRow.from_step(idx, proto.CortexStep.build(
            type=STEP.PLANNER_RESPONSE, status=STATUS.CLEARED, metadata={'created_at': {'seconds': 100 + idx}},
        ))
        # (1) An earlier live call with a reused ID must not steal the adjacent DONE result proven for a cleared planner.
        prior = call('run_command', {'CommandLine': 'echo prior'}, id='shared')
        target = call('run_command', {'CommandLine': 'echo target'}, id='shared')
        rows = [
            prompt(0, 'check'), planner(1, prior), cleared_planner(2),
            result(3, target, fmt.build_shell(fmt.Shell('completed', 'target', 0))), planner(4, response='done'),
        ]
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps(dict(
            step_index=2, type='PLANNER_RESPONSE', source='MODEL', status='DONE',
            created_at='1970-01-01T00:01:42Z', tool_calls=[{'name': 'run_command', 'args': {'CommandLine': 'echo target'}}],
        )) + '\n')
        self._replace_history(rows)
        direct = self.adapter.to_normalized(NormalizeReadRequest(session=self._session()))
        direct_calls = {item.arguments.command: item for item in _parts(direct, 'tool_call')}
        self.assertTrue(direct_calls['echo prior'].unanswered)
        self.assertFalse(direct_calls['echo target'].unanswered)
        self.assertEqual(_parts(direct, 'tool_result')[0].call_id, direct_calls['echo target'].call_id)
        # Same result when split across batches (batch 1 stops at cleared planner step-2, batch 2 reads step-3).
        split_id = str(uuid4())
        worker_split = self.agent('worker-target-split', harness='agy', native_id=split_id,
                                  native_session_home=str(self.home), native_session_provider='agy')
        wlog = self.home / 'brain' / split_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        wlog.parent.mkdir(parents=True, exist_ok=True)
        wlog.write_text(log.read_text())
        self._replace_history(rows, trajectory=split_id, identity=split_id)
        split_session = self._session(identity=split_id, directory=worker_split)
        while normalized_store.sync_session_slice(
                self.root, worker_split, self.adapter, split_session, max_rows=2, max_batches=1)[2]:
            pass
        stored = normalization.read_normalized(self.root, worker_split).transcript
        stored_calls = {item.arguments.command: item for item in _parts(stored, 'tool_call')}
        self.assertTrue(stored_calls['echo prior'].unanswered)
        self.assertFalse(stored_calls['echo target'].unanswered)
        self.assertEqual(_parts(stored, 'tool_result')[0].call_id, stored_calls['echo target'].call_id)

        # (2) A WAITING step with task_details is unstable and cannot prove a recovered call on direct or incremental reads.
        waiting_id = str(uuid4())
        worker_wait = self.agent('worker-waiting', harness='agy', native_id=waiting_id,
                                 native_session_home=str(self.home), native_session_provider='agy')
        self._replace_history([
            prompt(0, 'check'), cleared_planner(1),
            result(2, target, '', status=STATUS.WAITING, task_details=proto.TaskDetails.build(id='task-2')),
        ], trajectory=waiting_id, identity=waiting_id)
        wait_log = self.home / 'brain' / waiting_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        wait_log.parent.mkdir(parents=True, exist_ok=True)
        wait_log.write_text(json.dumps(dict(
            step_index=1, type='PLANNER_RESPONSE', source='MODEL', status='DONE',
            created_at='1970-01-01T00:01:41Z', tool_calls=[{'name': 'run_command', 'args': {'CommandLine': 'echo target'}}],
        )) + '\n')
        wait_session = self._session(identity=waiting_id, directory=worker_wait)
        self.assertEqual(_parts(self.adapter.to_normalized(NormalizeReadRequest(session=wait_session)), 'tool_call'), [])
        batch = self.adapter.normalize_incremental(NormalizeIncrementalRequest(session=wait_session, max_rows=2))
        self.assertEqual([e for r in batch.rows for e in r.entries if e.kind == 'tool_call'], [])

        # (3) A RUNNING text-only background step (no task_details) is stable and matches across direct and incremental reads.
        bg_id = str(uuid4())
        worker_bg = self.agent('worker-bg-text', harness='agy', native_id=bg_id,
                               native_session_home=str(self.home), native_session_provider='agy')
        bg_text = fmt.build_background(fmt.Background(f'{bg_id}/task-2', output='running'))
        self._replace_history([
            prompt(0, 'check'), cleared_planner(1),
            result(2, target, bg_text, status=STATUS.RUNNING),
        ], trajectory=bg_id, identity=bg_id)
        bg_log = self.home / 'brain' / bg_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        bg_log.parent.mkdir(parents=True, exist_ok=True)
        bg_log.write_text(wait_log.read_text())
        bg_session = self._session(identity=bg_id, directory=worker_bg)
        bg_direct = self.adapter.to_normalized(NormalizeReadRequest(session=bg_session))
        self.assertEqual([c.arguments.command for c in _parts(bg_direct, 'tool_call')], ['echo target'])
        while normalized_store.sync_session_slice(
                self.root, worker_bg, self.adapter, bg_session, max_rows=2, max_batches=1)[2]:
            pass
        bg_stored = normalization.read_normalized(self.root, worker_bg).transcript
        self.assertEqual([c.arguments.command for c in _parts(bg_stored, 'tool_call')], ['echo target'])

        # (4) A saved target_idx must recheck call_id and tool name when consumed across batches.
        repl_id = str(uuid4())
        worker_repl = self.agent('worker-repl', harness='agy', native_id=repl_id,
                                 native_session_home=str(self.home), native_session_provider='agy')
        old_target = call('run_command', {'CommandLine': 'echo target'}, id='old-target')
        replacement = call('read_file', {'Path': '/tmp/x'}, id='replacement')
        repl_rows = [
            prompt(0, 'check'), cleared_planner(1),
            result(2, old_target, fmt.build_shell(fmt.Shell('completed', 'old', 0))),
        ]
        self._replace_history(repl_rows, trajectory=repl_id, identity=repl_id)
        repl_log = self.home / 'brain' / repl_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        repl_log.parent.mkdir(parents=True, exist_ok=True)
        repl_log.write_text(wait_log.read_text())
        repl_session = self._session(identity=repl_id, directory=worker_repl)
        first_half = self.adapter.normalize_incremental(NormalizeIncrementalRequest(session=repl_session, max_rows=2))
        repl_rows[2] = result(2, replacement, 'file body')
        self._replace_history(repl_rows, trajectory=repl_id, identity=repl_id)
        second_half = self.adapter.normalize_incremental(
            NormalizeIncrementalRequest(session=repl_session, state=first_half.state))
        self.assertEqual(second_half.updates, ())
        self.assertEqual(second_half.rows[0].entries[0].body.call_id, 'replacement')

        # (5) Direct and incremental cleared-log timestamp proof both require created_at (never started_at fallback).
        ts_id = str(uuid4())
        worker_ts = self.agent('worker-ts', harness='agy', native_id=ts_id,
                               native_session_home=str(self.home), native_session_provider='agy')
        started_only = db.StepRow.from_step(1, proto.CortexStep.build(
            type=STEP.PLANNER_RESPONSE, status=STATUS.CLEARED, metadata={'started_at': {'seconds': 101}},
        ))
        self._replace_history([
            prompt(0, 'check'), started_only,
            result(2, old_target, fmt.build_shell(fmt.Shell('completed', 'old', 0))),
        ], trajectory=ts_id, identity=ts_id)
        ts_log = self.home / 'brain' / ts_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        ts_log.parent.mkdir(parents=True, exist_ok=True)
        ts_log.write_text(wait_log.read_text())
        ts_session = self._session(identity=ts_id, directory=worker_ts)
        self.assertEqual(_parts(self.adapter.to_normalized(NormalizeReadRequest(session=ts_session)), 'tool_call'), [])
        ts_inc = self.adapter.normalize_incremental(NormalizeIncrementalRequest(session=ts_session))
        self.assertEqual([e for r in ts_inc.rows for e in r.entries if e.kind == 'tool_call'], [])

    def test_cleared_tool_recovery_refuses_reordered_arguments(self):
        """Two calls to the same tool must agree with their own retained argument evidence."""
        first = call('run_command', {'CommandLine': 'printf A'}, id='a')
        second = call('run_command', {'CommandLine': 'printf B'}, id='b')
        cleared = db.StepRow.from_step(1, proto.CortexStep.build(
            type=STEP.PLANNER_RESPONSE, status=STATUS.CLEARED, metadata={'created_at': {'seconds': 101}},
        ))
        self._replace_history([
            prompt(0, 'check'), cleared, result(2, first, None, status=STATUS.CLEARED),
            result(3, second, None, status=STATUS.CLEARED),
        ])
        session = self._session()
        for commands in (('printf B', 'printf A'), ('printf A', 'printf B')):
            with self.subTest(commands=commands):
                self._write_recovery_log((1, STEP.PLANNER_RESPONSE, {'status': 'DONE', 'tool_calls': [
                    {'name': 'run_command', 'args': {'CommandLine': command}} for command in commands
                ]}), (2, STEP.GENERIC, {'status': 'DONE', 'content': 'A'}),
                    (3, STEP.GENERIC, {'status': 'DONE', 'content': 'B'}))
                expected = [('a', 'printf A'), ('b', 'printf B')] if commands[0] == 'printf A' else []
                direct = self.adapter.to_normalized(NormalizeReadRequest(session=session))
                batch = self.adapter.normalize_incremental(NormalizeIncrementalRequest(session=session, max_rows=2))
                self.assertEqual([(item.call_id, item.arguments.command) for item in _parts(direct, 'tool_call')],
                                 expected)
                self.assertEqual([(entry.body.call_id, entry.body.arguments.command)
                                  for row in batch.rows for entry in row.entries if entry.kind == 'tool_call'],
                                 expected)

    def test_cleared_result_text_specializes_across_batches_and_keeps_background_initial_only(self):
        """A cleared tool output recovered across batches specializes shell to pause and preserves background state."""
        header = 'Created At: 1970-01-01T00:01:42Z\nCompleted At: 1970-01-01T00:01:43Z\n'
        sleep_out = fmt.build_shell(fmt.Shell('completed', '', 0))
        bg_out = fmt.build_background(fmt.Background(f'{ID}/task-bg', output='initial text'))

        def cleared_step(idx, kind, *, tool_id=None, tool_name=None):
            meta = {'created_at': {'seconds': 100 + idx}}
            if tool_id is not None or tool_name is not None:
                meta['tool_call'] = proto.ChatToolCall.build(id=tool_id or '', name=tool_name or '')
            return db.StepRow.from_step(idx, proto.CortexStep.build(type=kind, status=STATUS.CLEARED, metadata=meta))

        rows = [
            prompt(0, 'wait then run'),
            cleared_step(1, STEP.PLANNER_RESPONSE),
            cleared_step(2, STEP.GENERIC, tool_id='c-sleep', tool_name='run_command'),
            cleared_step(3, STEP.GENERIC, tool_id='c-bg', tool_name='run_command'),
            planner(4, response='done'),
        ]
        log_text = ''.join(json.dumps(item) + '\n' for item in (
            dict(step_index=1, type='PLANNER_RESPONSE', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:41Z', tool_calls=[
                     {'name': 'run_command', 'args': {'CommandLine': 'sleep 1'}},
                     {'name': 'run_command', 'args': {'CommandLine': 'bg_cmd'}},
                 ]),
            dict(step_index=2, type='GENERIC', source='MODEL', status='DONE',
                 created_at='1970-01-01T00:01:42Z', content=f'{header}{sleep_out}'),
            dict(step_index=3, type='GENERIC', source='MODEL', status='RUNNING',
                 created_at='1970-01-01T00:01:43Z', content=f'{header}{bg_out}'),
        ))
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(log_text)
        self._replace_history(rows)
        direct = self.adapter.to_normalized(NormalizeReadRequest(session=self._session()))

        for batch_size in (1, 64):
            with self.subTest(batch_size=batch_size):
                identity = str(uuid4())
                worker = self.agent(f'worker-res-{batch_size}', harness='agy', native_id=identity,
                                    native_session_home=str(self.home), native_session_provider='agy')
                wlog = self.home / 'brain' / identity / '.system_generated' / 'logs' / 'transcript_full.jsonl'
                wlog.parent.mkdir(parents=True, exist_ok=True)
                wlog.write_text(log_text)
                self._replace_history(rows, trajectory=identity, identity=identity)
                s = self._session(identity=identity, directory=worker)
                while normalized_store.sync_session_slice(
                        self.root, worker, self.adapter, s, max_rows=batch_size, max_batches=1)[2]:
                    pass
                stored = normalization.read_normalized(self.root, worker).transcript
                self.assertEqual(
                    [(e.ref, e.kind, e.body) for e in stored.turns[0].entries if e.kind.startswith('tool_')],
                    [(e.ref, e.kind, e.body) for e in direct.turns[0].entries if e.kind.startswith('tool_')],
                )
        calls = _parts(direct, 'tool_call')
        results = _parts(direct, 'tool_result')
        self.assertEqual([(c.call_id, c.tool) for c in calls], [('c-sleep', 'pause'), ('c-bg', 'shell')])
        self.assertEqual((results[0].tool, results[0].detail.outcome), ('pause', 'completed'))
        self.assertEqual((results[1].tool, results[1].detail.state, results[1].detail.task_id),
                         ('shell', 'running', f'{ID}/task-bg'))
        self.assertEqual(results[1].content[0].text, 'initial text')
        self.assertIn(norm_read._CLEARED_LOST, direct.lost)

    def test_cleared_result_keeps_log_status_with_retained_text_and_refreshes_cleared_background(self):
        """Retained native output must not hide a verified INTERRUPTED status, and warm background refreshes use cleared_log."""
        # (1) Partially cleared GENERIC row: surviving output text + verified INTERRUPTED status in log.
        native = call('run_command', {'CommandLine': 'echo half'}, id='target')
        self._replace_history([
            prompt(0, 'check'), planner(1, native), result(2, native, 'retained half', status=STATUS.CLEARED),
        ])
        log = self.home / 'brain' / ID / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps(dict(
            step_index=2, type='GENERIC', source='MODEL', status='INTERRUPTED',
            created_at='1970-01-01T00:01:42Z', content='a different log preview',
        )) + '\n')
        found, = _parts(self.adapter.to_normalized(NormalizeReadRequest(session=self._session())), 'tool_result')
        self.assertEqual(found.content[0].text, 'retained half')
        self.assertEqual(found.interruption, n.Interruption(
            kind='cancelled', by='harness', reason='Step was interrupted due to server shutdown'))

        # (2) Prior RUNNING background step cleared before the next sync must refresh using its verified log line.
        bg_id = str(uuid4())
        worker_bg = self.agent('worker-bg-cleared', harness='agy', native_id=bg_id,
                               native_session_home=str(self.home), native_session_provider='agy')
        bg_call = call('run_command', {'CommandLine': 'long_job'}, id='target-bg')
        bg_text = fmt.build_background(fmt.Background(f'{bg_id}/task-2', output='started'))
        rows = [
            prompt(0, 'check'), planner(1, bg_call),
            result(2, bg_call, bg_text, status=STATUS.RUNNING, task_details=proto.TaskDetails.build(id=f'{bg_id}/task-2')),
        ]
        self._replace_history(rows, trajectory=bg_id, identity=bg_id)
        bg_log = self.home / 'brain' / bg_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        bg_log.parent.mkdir(parents=True, exist_ok=True)
        bg_log.write_text(json.dumps(dict(
            step_index=2, type='GENERIC', source='MODEL', status='RUNNING',
            created_at='1970-01-01T00:01:42Z', content=bg_text,
        )) + '\n')
        bg_session = self._session(identity=bg_id, directory=worker_bg)
        first = self.adapter.normalize_incremental(NormalizeIncrementalRequest(session=bg_session))
        rows[2] = result(2, bg_call, None, status=STATUS.CLEARED)
        self._replace_history(rows, trajectory=bg_id, identity=bg_id)
        warm = self.adapter.normalize_incremental(NormalizeIncrementalRequest(session=bg_session, state=first.state))
        cold, = _parts(self.adapter.to_normalized(NormalizeReadRequest(session=bg_session)), 'tool_result')
        refreshed = [u.entry.body for u in warm.updates if u.entry and u.entry.kind == 'tool_result']
        self.assertEqual((cold.detail.state, cold.detail.task_id), ('running', f'{bg_id}/task-2'))
        self.assertEqual([(item.detail.state, item.detail.task_id) for item in refreshed], [('running', f'{bg_id}/task-2')])
        self.assertEqual(refreshed[0].content[0].text, 'started')

    def test_cleared_interruption_still_closes_the_turn_before_a_notice(self):
        """A verified interrupted result keeps the next task notice in its own turn after clearing."""
        native = call('run_command', {'CommandLine': 'long_job'})
        task = (f'[Message] timestamp=1970-01-01T00:01:43Z sender={ID}/task-1 '
                'priority=MESSAGE_PRIORITY_HIGH content=Task id "task-1" finished with result:\ndone')
        rows = [prompt(0, 'check'), planner(1, native), result(2, native, 'partial', status=STATUS.INTERRUPTED),
                system(3, task, event='task_notification'), planner(4, response='answer')]
        request = NormalizeReadRequest(session=self._session())
        self._replace_history(rows)

        def ends(turns):
            return [(turn.id, turn.end_state, turn.end_reason) for turn in turns]

        expected = [('step-0', 'interrupted', 'shutdown'), ('step-3', 'finished', None)]
        self.assertEqual(ends(self.adapter.to_normalized(request).turns), expected)
        rows[2] = result(2, native, None, status=STATUS.CLEARED)
        self._replace_history(rows)
        self._write_recovery_log((2, STEP.GENERIC, {'status': 'INTERRUPTED', 'content': 'partial'}))
        recovered = self.adapter.to_normalized(request)
        stored = normalization.read_normalized(self.root, self.worker).transcript
        for doc in (recovered, stored):
            self.assertEqual(ends(doc.turns), expected)
            tool_result, = _parts(doc, 'tool_result')
            self.assertEqual(tool_result.content, (n.TextPart(text='partial'),))
            self.assertEqual(tool_result.interruption.by, 'harness')

    def test_cleared_result_with_lone_surrogate_remains_serializable(self):
        """Escaped invalid Unicode in a verified log line cannot poison the normalized store."""
        native = call('run_command', {'CommandLine': 'check'})
        self._replace_history([prompt(0, 'check'), planner(1, native),
                               result(2, native, None, status=STATUS.CLEARED)])
        output = fmt.build_shell(fmt.Shell('completed', 'damaged \ud800 bytes', 0))
        self._write_recovery_log((2, STEP.GENERIC, {'status': 'DONE', 'content': output}))
        direct = self.adapter.to_normalized(NormalizeReadRequest(session=self._session()))
        json.dumps(n.transcript_to_data(n.NormalizedTranscript(
            turns=direct.turns, session_id=ID, lost=direct.lost,
        )), ensure_ascii=False).encode('utf-8')
        stored = normalization.read_normalized(self.root, self.worker).transcript
        for doc in (direct, stored):
            tool_result, = _parts(doc, 'tool_result')
            self.assertEqual(tool_result.content, ())
            self.assertIn(norm_read._CLEARED_LOST, doc.lost)

    def test_from_normalized_falls_back_to_transcript_cwd_when_request_cwd_is_none(self):
        """Direct NormalizeWriteRequest callers omitting cwd still record transcript.cwd as workspace URI."""
        tx = n.NormalizedTranscript(
            schema_version=1, catalog_version=1, cwd='/tmp/fallback-workspace',
            turns=(n.Turn(id='t0', kind='prompt', source='person', entries=(
                n.Entry(role='user', body=n.Prompt(parts=(n.TextPart(text='hi'),))),
                n.Entry(role='assistant', body=n.Text(parts=(n.TextPart(text='hello'),))),
            )),),
        )
        from multiverse.harnesses.types import NormalizeWriteRequest
        written = self.adapter.from_normalized(NormalizeWriteRequest(transcript=tx, cwd=None, home=str(self.home)))
        db_bytes = next(item.content for item in written.files if item.path.endswith('.db'))
        back = norm_read.read_normalized_bytes(db_bytes, native_id=written.native_id).transcript
        self.assertEqual(back.cwd, '/tmp/fallback-workspace')

    def test_written_empty_database_reads_as_empty_in_both_views(self):
        """A valid 0-step written database reads as an empty conversation in both views rather than not written yet."""
        source = n.NormalizedTranscript(
            session_id='src-login-only',
            cwd=str(self.work / 'project'),
            turns=(n.Turn(id='t1', source_harness='claude', entries=(
                n.Entry(body=n.UserCommand(name='login', model_saw=True)),
            )),),
        )
        written = self.adapter.from_normalized(NormalizeWriteRequest(
            transcript=source, cwd=str(self.work / 'project'), home=str(self.home),
        ))
        self.assertTrue(written.lost)
        for item in written.files:
            path = self.home / item.path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(item.content)

        worker = self.agent(
            'empty-written', harness='agy', native_id=written.native_id,
            native_session_home=str(self.home), native_session_provider='agy',
        )
        session = self._session(identity=written.native_id, directory=worker)
        ordinary = self.adapter.transcript_view(session)
        norm_view = self.adapter.normalization_view(session)
        self.assertEqual((ordinary.source.state, ordinary.rows, ordinary.history), ('supported', (), ()))
        self.assertEqual((norm_view.source.state, norm_view.rows, norm_view.history), ('supported', (), ()))
        self.assertTrue(self.adapter.transcript_readable(session))
        self.assertEqual(transcripts.turns(self.root, worker).turns, ())
        self.assertEqual(normalization.read_normalized(self.root, worker).transcript.turns, ())

        # A compact transcript.jsonl beside a 0-step database still takes precedence in ordinary view.
        compact = self.home / 'brain' / written.native_id / '.system_generated' / 'logs' / 'transcript.jsonl'
        compact.parent.mkdir(parents=True, exist_ok=True)
        compact.write_text(json.dumps({
            'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
            'content': 'hello',
        }) + '\n')
        with_compact = self.adapter.transcript_view(session)
        self.assertEqual((with_compact.source.state, len(with_compact.rows)), ('supported', 1))
        compact.unlink()

        # Once the database is removed, both views report absence as before.
        (self.home / 'conversations' / f'{written.native_id}.db').unlink()
        missing = self.adapter.transcript_view(session)
        self.assertEqual((missing.source.state, missing.source.retry), ('unavailable', True))
        self.assertIn('not written a transcript', missing.source.reason)
        self.assertFalse(self.adapter.transcript_readable(session))
        with self.assertRaises(transcripts.Retry) as ctx:
            normalization.read_normalized(self.root, worker)
        self.assertTrue(ctx.exception.native_absent)

    def test_entry_place_background_refresh_and_cross_turn_result_links(self):
        """A background task stored while running then finished keeps its link and final result, and a cross-turn result lands in its call's turn."""
        bg = call('run_command', {'CommandLine': 'long_job', 'WaitMsBeforeAsync': 500}, id='bg-1')
        rows = [
            prompt(0, 'start job'),
            planner(1, bg),
            result(2, bg, fmt.build_background(fmt.Background(f'{ID}/task-bg', output='running')),
                   status=STATUS.RUNNING, task_details=proto.TaskDetails.build(id=f'{ID}/task-bg')),
            planner(3, response='started'),
        ]
        self._replace_history(rows)
        self.assertEqual(normalized_sync._sync_agent_once(self.root, self.worker), 'd')
        mid = normalization.read_normalized(self.root, self.worker).transcript
        self.assertFalse(_parts(mid, 'tool_call')[0].unanswered)
        self.assertEqual(_parts(mid, 'tool_result')[0].detail.state, 'running')

        # Finish the background step in place (Rule 4) and add a later prompt plus a cross-turn result.
        later_call = call('run_command', {'CommandLine': 'echo late'}, id='late-1')
        rows[2] = result(2, bg, fmt.build_shell(fmt.Shell('completed', 'all done', 0)), status=STATUS.DONE)
        rows.extend([
            prompt(4, 'turn two'),
            planner(5, later_call),
            prompt(6, 'turn three'),
            result(7, later_call, fmt.build_shell(fmt.Shell('completed', 'late output', 0))),
            planner(8, response='wrapped up'),
        ])
        self._replace_history(rows)
        self.assertEqual(normalized_sync._sync_agent_once(self.root, self.worker), 'd')

        direct = self.adapter.to_normalized(NormalizeReadRequest(session=self._session()))
        stored = normalization.read_normalized(self.root, self.worker).transcript
        self.conversation.unlink()
        with patch.object(normalization, '_is_launch_proven_stopped', return_value=True):
            gone = normalization.read_normalized(self.root, self.worker).transcript
        for doc in (direct, stored, gone):
            self.assertEqual([t.id for t in doc.turns], ['step-0', 'step-4', 'step-6'])
            bg_call, bg_res = [e.body for e in doc.turns[0].entries if e.kind.startswith('tool_')]
            self.assertFalse(bg_call.unanswered)
            self.assertEqual((bg_res.detail.state, bg_res.detail.exit_code, bg_res.content[0].text),
                             ('completed', 0, 'all done'))
            late_entries = [(e.ref, e.kind, getattr(e.body, 'unanswered', None))
                            for e in doc.turns[1].entries if e.kind.startswith('tool_')]
            self.assertEqual(late_entries, [('step-5', 'tool_call', False), ('step-7', 'tool_result', None)])
            self.assertEqual([e.kind for e in doc.turns[2].entries if e.kind == 'tool_result'], [])

    def test_entry_place_alternating_fork_specializes_matched_shell_call(self):
        """A fork storing a shell call first must still receive a pause specialization when the original syncs both rows in one batch."""
        orig_id, fork_id = str(uuid4()), str(uuid4())
        orig = self.agent('orig-spec', harness='agy', native_id=orig_id,
                          native_session_home=str(self.home), native_session_provider='agy')
        fork = self.agent('fork-spec', harness='agy', native_id=fork_id,
                          native_session_home=str(self.home), native_session_provider='agy')
        sleeper = call('run_command', {'CommandLine': 'sleep 2'}, id='s-1')
        rows = [
            prompt(0, 'wait'),
            planner(1, sleeper),
            result(2, sleeper, fmt.build_shell(fmt.Shell('completed', '', 0))),
            planner(3, response='done'),
        ]
        self._replace_history(rows, trajectory=orig_id, identity=orig_id)
        self._replace_history(rows, trajectory=fork_id, identity=fork_id, parents=((orig_id, 3, FORK),))
        orig_session = self._session(identity=orig_id, directory=orig)
        fork_session = self._session(identity=fork_id, directory=fork)

        # Fork stores step-0 and step-1 first (shell, unanswered=True), before step-2 is seen.
        normalized_store.sync_session_slice(self.root, fork, self.adapter, fork_session, max_rows=2, max_batches=1)
        # Original syncs all 4 rows in one batch: matches step-1 and emits step-2 (which specializes step-1 to pause).
        self.assertEqual(normalized_sync._sync_agent_once(self.root, orig), 'd')
        # Fork finishes syncing step-2 and step-3.
        self.assertEqual(normalized_sync._sync_agent_once(self.root, fork), 'd')

        for agent_dir in (orig, fork):
            doc = normalization.read_normalized(self.root, agent_dir).transcript
            self.assertEqual([(c.tool, c.unanswered) for c in _parts(doc, 'tool_call')], [('pause', False)])
            self.assertEqual([(r.tool, r.detail.outcome) for r in _parts(doc, 'tool_result')], [('pause', 'completed')])

    def test_entry_place_same_batch_and_split_specialization_revert_when_pinned(self):
        """A sleep call stores result-independent shell at its row so pinning before the result matches direct reads."""
        native = call('run_command', {'CommandLine': 'sleep 2'}, id='sleep')
        rows = [
            prompt(0, 'wait'), planner(1, native),
            result(2, native, fmt.build_shell(fmt.Shell('completed', '', 0))), planner(3, response='done'),
        ]
        for label, split in (('same_batch', False), ('split_batch', True)):
            with self.subTest(label):
                identity = str(uuid4())
                worker = self.agent(f'pin-{label}', harness='agy', native_id=identity,
                                    native_session_home=str(self.home), native_session_provider='agy')
                self._replace_history(rows, trajectory=identity, identity=identity)
                session = self._session(identity=identity, directory=worker)
                if split:
                    normalized_store.sync_session_slice(self.root, worker, self.adapter, session,
                                                        max_rows=2, max_batches=1)
                self.assertEqual(normalized_sync._sync_agent_once(self.root, worker), 'd')
                unpinned, = _parts(normalization.read_normalized(self.root, worker).transcript, 'tool_call')
                self.assertEqual((unpinned.tool, unpinned.unanswered), ('pause', False))
                direct, = _parts(self.adapter.to_normalized(NormalizeReadRequest(session=session, tip='step-1')),
                                 'tool_call')
                pinned, = _parts(normalization.read_normalized(self.root, worker, tip='step-1').transcript, 'tool_call')
                self.assertEqual((direct.tool, direct.unanswered), ('shell', True))
                self.assertEqual((pinned.tool, pinned.unanswered), ('shell', True))

    def test_entry_place_cross_turn_link_to_matched_call_survives_reused_native_id(self):
        """Batch-independent call_id deduplication keeps a fork's result link matching its parent's stored call ID."""
        parent_id, child_id = str(uuid4()), str(uuid4())
        parent = self.agent('entry-parent', harness='agy', native_id=parent_id,
                            native_session_home=str(self.home), native_session_provider='agy')
        child = self.agent('entry-child', harness='agy', native_id=child_id,
                           native_session_home=str(self.home), native_session_provider='agy')
        first = call('run_command', {'CommandLine': 'echo first'}, id='shared')
        second = call('run_command', {'CommandLine': 'echo second'}, id='shared')
        rows = [
            prompt(0, 'work'), planner(1, first),
            result(2, first, fmt.build_shell(fmt.Shell('completed', 'first', 0))),
            planner(3, second), prompt(4, 'continue'),
            result(5, second, fmt.build_shell(fmt.Shell('completed', 'second', 0))),
            planner(6, response='done'),
        ]
        self._replace_history(rows[:4], trajectory=parent_id, identity=parent_id)
        self._replace_history(rows, trajectory=child_id, identity=child_id, parents=((parent_id, 3, FORK),))
        parent_session = self._session(identity=parent_id, directory=parent)
        normalized_store.sync_session_slice(self.root, parent, self.adapter, parent_session, max_rows=3, max_batches=1)
        normalized_store.sync_session_slice(self.root, parent, self.adapter, parent_session, max_rows=1, max_batches=1)
        self.assertEqual(normalized_sync._sync_agent_once(self.root, child), 'd')
        direct = self.adapter.to_normalized(NormalizeReadRequest(session=self._session(identity=child_id, directory=child)))
        stored = normalization.read_normalized(self.root, child).transcript
        for doc in (direct, stored):
            self.assertEqual([item.content[0].text for item in _parts(doc, 'tool_result')], ['first', 'second'])
            self.assertEqual([item.unanswered for item in _parts(doc, 'tool_call')], [False, False])
        self.assertEqual([item.call_id for item in _parts(stored, 'tool_call')],
                         [item.call_id for item in _parts(direct, 'tool_call')])

    def test_entry_place_file_artifact_arguments_follow_result(self):
        """Artifact arguments learned from a FileEdit result follow that row in either batching mode."""
        path = '/project/a'
        native = call('write_file', {'Path': path, 'Content': 'x'})
        payload = proto.pack_file_edit(proto.FileEdit.build(
            kind=1, path=path, artifact_metadata={'summary': 'Document'},
        ))
        rows = [prompt(0, 'write'), planner(1, native),
                result(2, native, fmt.build_write(True), payload=payload), planner(3, response='done')]
        for split in (False, True):
            with self.subTest(split=split):
                identity = str(uuid4())
                worker = self.agent(f'artifact-{split}', harness='agy', native_id=identity,
                                    native_session_home=str(self.home), native_session_provider='agy')
                session = self._session(identity, worker)
                self._replace_history(rows, trajectory=identity, identity=identity)
                if split:
                    normalized_store.sync_session_slice(self.root, worker, self.adapter, session,
                                                        max_rows=2, max_batches=1)
                self.assertEqual(normalized_sync._sync_agent_once(self.root, worker), 'd')
                direct, = _parts(self.adapter.to_normalized(NormalizeReadRequest(session=session)), 'tool_call')
                stored, = _parts(normalization.read_normalized(self.root, worker).transcript, 'tool_call')
                self.assertEqual(stored.arguments, direct.arguments)
                self.assertEqual(stored.arguments.artifact_metadata.summary, 'Document')
                self.assertFalse(stored.unanswered)
                pinned, = _parts(normalization.read_normalized(self.root, worker, tip='step-1').transcript,
                                 'tool_call')
                self.assertIsNone(pinned.arguments.artifact_metadata)
                self.assertTrue(pinned.unanswered)

    def test_entry_place_reserves_only_allocated_call_ids(self):
        """A result alias reserves nothing and a consumed payload-only call keeps its allocated ID."""
        cases = (
            ('first', 'reused', False, 'reused'),
            ('shared', 'shared', True, 'step-3-call-0-1'),
        )
        for first_id, next_id, payload_only, expected in cases:
            with self.subTest(payload_only=payload_only):
                earlier = call('run_command', {'CommandLine': 'echo first'}, id=first_id)
                later = call('run_command', {'CommandLine': 'echo second'}, id=next_id)
                text = fmt.build_shell(fmt.Shell('completed', 'first', 0))
                if payload_only:
                    earlier_result = result(2, None, text, tool_result_step={
                        'call_id': first_id, 'function_result': {'name': 'run_command'},
                    })
                else:
                    modified = call('run_command', {'CommandLine': 'echo first'}, id='reused')
                    earlier_result = result(2, earlier, text, modified=modified)
                self._replace_history([prompt(0, 'work'), planner(1, earlier), earlier_result, planner(3, later),
                                       result(4, later, fmt.build_shell(fmt.Shell('completed', 'second', 0)))])
                request = NormalizeIncrementalRequest(session=self._session())
                whole = self.adapter.normalize_incremental(request)
                prefix = self.adapter.normalize_incremental(replace(request, max_rows=3))
                self.assertFalse(prefix.state['calls'])
                self.assertEqual(prefix.state['allocated_call_ids'], [first_id])
                state = json.loads(json.dumps(prefix.state))
                old_state = {key: value for key, value in state.items() if key != 'allocated_call_ids'}
                restored = self.adapter.normalize_incremental(replace(request, state=state))
                upgraded = self.adapter.normalize_incremental(replace(request, state=old_state))
                for batch in (whole, restored, upgraded):
                    second, = [entry.body.call_id for row in batch.rows for entry in row.entries
                               if entry.ref == 'step-3' and entry.kind == 'tool_call']
                    self.assertEqual(second, expected)
                if payload_only:
                    old_open = self.adapter.normalize_incremental(replace(request, max_rows=4))
                    state = json.loads(json.dumps(old_open.state))
                    del state['allocated_call_ids']
                    state['calls'][0][3] = first_id
                    final = self.adapter.normalize_incremental(replace(request, state=state))
                    tool_result, = [entry.body for row in final.rows for entry in row.entries
                                    if entry.kind == 'tool_result']
                    self.assertEqual(tool_result.call_id, first_id)

    def test_entry_place_row_order_preserves_interleaved_matched_and_own_rows(self):
        """Interleaved matched and own rows in one batch must emit file-order row_order."""
        parent_id, child_id = str(uuid4()), str(uuid4())
        child = self.agent('order-child', harness='agy', native_id=child_id,
                           native_session_home=str(self.home), native_session_provider='agy')
        rows = [prompt(0, 'one'), planner(1, response='r1'), prompt(2, 'two'), planner(3, response='r2')]
        self._replace_history(rows, trajectory=child_id, identity=child_id, parents=((parent_id, 3, FORK),))
        child_session = self._session(identity=child_id, directory=child)
        # Known rows hold step-0 and step-2, leaving step-1 and step-3 as own rows interleaved between them.
        batch = self.adapter.normalize_incremental(NormalizeIncrementalRequest(
            session=child_session, known_rows=frozenset({f'{parent_id}:step-0', f'{parent_id}:step-2'}),
        ))
        self.assertEqual(batch.matched_rows, (f'{parent_id}:step-0', f'{parent_id}:step-2'))
        self.assertEqual(batch.matched_row_turns, {
            f'{parent_id}:step-0': 'step-0',
            f'{parent_id}:step-2': 'step-2',
        })
        self.assertEqual([r.native_row for r in batch.rows], [f'{parent_id}:step-1', f'{parent_id}:step-3'])
        self.assertEqual(batch.row_order, tuple(f'{parent_id}:step-{i}' for i in range(4)))

    def test_cleared_planner_cut_in_fork_is_not_shared_in_either_sync_order(self):
        """A cleared planner whose tool calls depend on following steps must not be shared across a fork cut before them."""
        def cleared_step(idx, kind, *, tool_id=None, tool_name=None):
            meta = {'created_at': {'seconds': 100 + idx}}
            if tool_id is not None or tool_name is not None:
                meta['tool_call'] = proto.ChatToolCall.build(id=tool_id or '', name=tool_name or '')
            return db.StepRow.from_step(idx, proto.CortexStep.build(type=kind, status=STATUS.CLEARED, metadata=meta))

        log_entry = json.dumps({
            'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
            'created_at': '1970-01-01T00:01:41Z', 'content': 'checking',
            'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'echo hi'}}],
        }) + '\n'

        for first in ('full', 'cut'):
            with self.subTest(first=first):
                root_id, full_id, cut_id = str(uuid4()), str(uuid4()), str(uuid4())
                full_rows = [
                    prompt(0, 'go'),
                    cleared_step(1, STEP.PLANNER_RESPONSE),
                    result(2, call('run_command', {'CommandLine': 'echo hi'}, id='c-rec'), 'hi'),
                ]
                cut_rows = full_rows[:2]
                self._replace_history(full_rows, trajectory=full_id, identity=full_id,
                                      parents=((root_id, 2, FORK),), parent_conversation=root_id)
                self._replace_history(cut_rows, trajectory=cut_id, identity=cut_id,
                                      parents=((root_id, 1, FORK),), parent_conversation=root_id)
                for cid in (full_id, cut_id):
                    log_path = self.home / 'brain' / cid / '.system_generated' / 'logs' / 'transcript_full.jsonl'
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_path.write_text(log_entry)

                first_id, second_id = (full_id, cut_id) if first == 'full' else (cut_id, full_id)
                worker = self.agent(f'cleared-planner-{first}', harness='agy', native_id=first_id,
                                    native_session_home=str(self.home), native_session_provider='agy')
                launch_id = json.loads((worker / 'runtime.json').read_text())['launch_id']
                direct_full = self.adapter.to_normalized(NormalizeReadRequest(
                    session=self._session(identity=full_id, directory=worker),
                ))
                direct_cut = self.adapter.to_normalized(NormalizeReadRequest(
                    session=self._session(identity=cut_id, directory=worker),
                ))
                self.assertEqual([e.kind for e in direct_full.turns[0].entries],
                                 ['prompt', 'text', 'tool_call', 'tool_result'])
                self.assertEqual([e.kind for e in direct_cut.turns[0].entries], ['prompt', 'text'])

                first_gen = normalization.read_normalized(self.root, worker).generation
                agents.rebind_session(self.root, worker.name, first_id, second_id,
                                      'fork', launch_id, home=str(self.home))
                second_gen = normalization.read_normalized(self.root, worker).generation
                full_gen, cut_gen = (first_gen, second_gen) if first == 'full' else (second_gen, first_gen)

                for remove_files in (False, True):
                    if remove_files:
                        agents.rebind_session(self.root, worker.name, second_id, str(uuid4()),
                                              'clear', launch_id, home=str(self.home))
                        for cid in (full_id, cut_id):
                            self.conversation.with_name(f'{cid}.db').unlink(missing_ok=True)
                    got_full = normalization.read_normalized(self.root, worker, generation=full_gen).transcript
                    got_cut = normalization.read_normalized(self.root, worker, generation=cut_gen).transcript
                    self.assertEqual([e.kind for e in got_full.turns[0].entries],
                                     [e.kind for e in direct_full.turns[0].entries])
                    self.assertEqual([e.kind for e in got_cut.turns[0].entries],
                                     [e.kind for e in direct_cut.turns[0].entries])

    def test_cleared_generic_result_with_competing_sibling_is_not_shared_in_either_sync_order(self):
        """A cleared GENERIC result whose pairing depends on later competing headers must not be shared across a fork."""
        native = call('run_command', {'CommandLine': 'echo hi'}, id='c-dup')
        cleared_res = result(2, native, None, status=STATUS.CLEARED)
        live_res = result(3, native, 'final', status=STATUS.DONE)

        for first in ('full', 'cut'):
            with self.subTest(first=first):
                root_id, full_id, cut_id = str(uuid4()), str(uuid4()), str(uuid4())
                full_rows = [prompt(0, 'go'), planner(1, native), cleared_res, live_res]
                cut_rows = full_rows[:3]
                self._replace_history(full_rows, trajectory=full_id, identity=full_id,
                                      parents=((root_id, 3, FORK),), parent_conversation=root_id)
                self._replace_history(cut_rows, trajectory=cut_id, identity=cut_id,
                                      parents=((root_id, 2, FORK),), parent_conversation=root_id)

                first_id, second_id = (full_id, cut_id) if first == 'full' else (cut_id, full_id)
                worker = self.agent(f'cleared-result-{first}', harness='agy', native_id=first_id,
                                    native_session_home=str(self.home), native_session_provider='agy')
                launch_id = json.loads((worker / 'runtime.json').read_text())['launch_id']
                direct_full = self.adapter.to_normalized(NormalizeReadRequest(
                    session=self._session(identity=full_id, directory=worker),
                ))
                direct_cut = self.adapter.to_normalized(NormalizeReadRequest(
                    session=self._session(identity=cut_id, directory=worker),
                ))

                def shape(doc):
                    calls = [(e.body.call_id, e.body.unanswered) for t in doc.turns for e in t.entries
                             if e.kind == 'tool_call']
                    results = [e.body.call_id for t in doc.turns for e in t.entries if e.kind == 'tool_result']
                    return calls, results

                self.assertNotEqual(shape(direct_full), shape(direct_cut))

                first_gen = normalization.read_normalized(self.root, worker).generation
                agents.rebind_session(self.root, worker.name, first_id, second_id,
                                      'fork', launch_id, home=str(self.home))
                second_gen = normalization.read_normalized(self.root, worker).generation
                full_gen, cut_gen = (first_gen, second_gen) if first == 'full' else (second_gen, first_gen)

                for remove_files in (False, True):
                    if remove_files:
                        agents.rebind_session(self.root, worker.name, second_id, str(uuid4()),
                                              'clear', launch_id, home=str(self.home))
                        for cid in (full_id, cut_id):
                            self.conversation.with_name(f'{cid}.db').unlink(missing_ok=True)
                    got_full = normalization.read_normalized(self.root, worker, generation=full_gen).transcript
                    got_cut = normalization.read_normalized(self.root, worker, generation=cut_gen).transcript
                    self.assertEqual(shape(got_full), shape(direct_full))
                    self.assertEqual(shape(got_cut), shape(direct_cut))

    def test_mixed_status_cleared_and_live_fork_steps_stay_isolated_while_ordinary_steps_share(self):
        """A CLEARED row stored first must never be shared into a live DONE sibling fork, while ordinary matched steps stay shared."""
        def cleared_step(idx, kind):
            return db.StepRow.from_step(idx, proto.CortexStep.build(
                type=kind, status=STATUS.CLEARED, metadata={'created_at': {'seconds': 100 + idx}},
            ))

        img = png(1, 1)
        log_text = ''.join(json.dumps(item) + '\n' for item in (
            {'step_index': 1, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'created_at': '1970-01-01T00:01:41Z', 'content': 'second prompt'},
            {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
             'created_at': '1970-01-01T00:01:42Z', 'content': 'full answer'},
        ))

        for first in ('cleared', 'live'):
            with self.subTest(first=first):
                root_id, cleared_id, live_id = str(uuid4()), str(uuid4()), str(uuid4())
                shared_prompt = prompt(0, 'shared start')
                live_rows = [
                    shared_prompt,
                    prompt(1, 'second prompt', media=[{'mime_type': 'image/png', 'inline_data': img}]),
                    planner(2, thinking='private reasoning', response='full answer'),
                ]
                cleared_rows = [
                    shared_prompt,
                    cleared_step(1, STEP.USER_INPUT),
                    cleared_step(2, STEP.PLANNER_RESPONSE),
                ]
                self._replace_history(live_rows, trajectory=live_id, identity=live_id,
                                      parents=((root_id, 2, FORK),), parent_conversation=root_id)
                self._replace_history(cleared_rows, trajectory=cleared_id, identity=cleared_id,
                                      parents=((root_id, 2, FORK),), parent_conversation=root_id)
                for cid in (cleared_id, live_id):
                    log_path = self.home / 'brain' / cid / '.system_generated' / 'logs' / 'transcript_full.jsonl'
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_path.write_text(log_text)

                first_id, second_id = (cleared_id, live_id) if first == 'cleared' else (live_id, cleared_id)
                worker = self.agent(f'mixed-cleared-{first}', harness='agy', native_id=first_id,
                                    native_session_home=str(self.home), native_session_provider='agy')
                launch_id = json.loads((worker / 'runtime.json').read_text())['launch_id']
                direct_live = self.adapter.to_normalized(NormalizeReadRequest(
                    session=self._session(identity=live_id, directory=worker),
                ))
                direct_cleared = self.adapter.to_normalized(NormalizeReadRequest(
                    session=self._session(identity=cleared_id, directory=worker),
                ))

                def sig(doc):
                    return [(t.id, [e.kind for e in t.entries],
                             [len(e.body.parts) for e in t.entries if e.kind == 'prompt'])
                            for t in doc.turns]

                # Live keeps image part + reasoning entry; cleared has neither.
                self.assertNotEqual(sig(direct_live), sig(direct_cleared))
                self.assertIn('thinking', [e.kind for t in direct_live.turns for e in t.entries])
                self.assertNotIn('thinking', [e.kind for t in direct_cleared.turns for e in t.entries])

                first_gen = normalization.read_normalized(self.root, worker).generation
                agents.rebind_session(self.root, worker.name, first_id, second_id,
                                      'fork', launch_id, home=str(self.home))
                second_gen = normalization.read_normalized(self.root, worker).generation
                cleared_gen, live_gen = (first_gen, second_gen) if first == 'cleared' else (second_gen, first_gen)

                # Ordinary non-cleared step-0 must stay SHARED (stored as match alias in second session, not duplicated).
                store_dir = worker / normalized_store.STORE_DIR
                reg = json.loads((store_dir / 'conversations.json').read_text())
                conv_id = reg['sessions'][f'agy:{second_id}']
                log_records = [json.loads(line) for line in (store_dir / conv_id / 'log.jsonl').read_text().splitlines()
                               if line.strip()]
                step0_row = f'{root_id}:step-0'
                self.assertTrue(any(
                    r.get('op') == 'alias' and r.get('kind') == 'match'
                    and r.get('native_id') == second_id and r.get('alias_row') == step0_row
                    for r in log_records
                ))
                self.assertFalse(any(
                    r.get('op') == 'row' and r.get('native_id') == second_id and r.get('native_row') == step0_row
                    for r in log_records
                ))

                for remove_files in (False, True):
                    if remove_files:
                        agents.rebind_session(self.root, worker.name, second_id, str(uuid4()),
                                              'clear', launch_id, home=str(self.home))
                        for cid in (cleared_id, live_id):
                            self.conversation.with_name(f'{cid}.db').unlink(missing_ok=True)
                    got_live = normalization.read_normalized(self.root, worker, generation=live_gen).transcript
                    got_cleared = normalization.read_normalized(self.root, worker, generation=cleared_gen).transcript
                    self.assertEqual(sig(got_live), sig(direct_live))
                    self.assertEqual(sig(got_cleared), sig(direct_cleared))
