"""Antigravity normalization through the adapter, core and Plugin API."""
import json

from multiverse import normalized_transcript as n
from multiverse.harnesses.agy import AgyAdapter, db, norm_formats as fmt, norm_read, proto
from multiverse.harnesses.types import NormalizeReadRequest, NormalizedTurnSlice, SessionHandle, TargetProvenance
from multiverse.plugins import api, loader
from multiverse.plugins.testing import PluginTestCase
from multiverse.runtime import normalization, transcripts

from test_agy_norm_read import ID, META, STATUS, STEP, call, planner, prompt, result, step
from test_agy_norm_write import png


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

    def test_explicit_tip_at_the_jsonl_tail_excludes_later_db_steps(self):
        """The latest logged ref is still a hard boundary when the caller explicitly pins it."""
        self._seed_turns()
        current = normalization.read_normalized(self.root, self.worker)
        self.assertEqual(current.transcript.tip, 'step-7')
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
            *rows, prompt(9, 'next question'), planner(10, response='next answer'), prompt(11, 'still waiting'),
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
