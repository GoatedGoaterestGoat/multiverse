"""Focused core tests for normalized transcript reads, writes and one-shot run input checks."""
from dataclasses import dataclass, field
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import multiverse.normalized_transcript as nt
from multiverse.harnesses.types import (
    ModelCatalog,
    ModelCheck,
    ModelInfo,
    NormalizationOptions,
    NormalizedFile,
    NormalizeReadRequest,
    NormalizeReadResult,
    NormalizeWriteRequest,
    NormalizeWriteResult,
    RowFact,
    RunFailure,
    RunOptions,
    RunRequest,
    TargetProvenance,
    TranscriptRowsChanged,
    TranscriptSource,
    TranscriptView,
)
from multiverse.runtime import normalization, runs, transcripts
from uuid import uuid4
from multiverse.store import lock, write as write_json
from multiverse.universe import mailbox, records
from test_multiverse import BaseTest


class FakeNormalizerAdapter:
    name = 'fake-norm'
    family = 'claude'
    storage_env = ()
    default_model = None
    settings: dict = {}
    spec: dict = {}

    def __init__(self, home: Path, *, options=None, fail_read_version=False, duplicate_files=False):
        self.home = str(home)
        self._options = options or NormalizationOptions(
            read_schema_versions=(1,),
            read_catalog_versions=(1,),
            write_schema_versions=(1,),
            write_catalog_versions=(1,),
        )
        self._fail_read_version = fail_read_version
        self._duplicate_files = duplicate_files
        self.seen_reads: list[NormalizeReadRequest] = []
        self.seen_writes: list[NormalizeWriteRequest] = []
        self.rows = (
            RowFact(position='p0', ref='r0', kind='user', label='prompt', source='human', at='2026-12-12T00:00:00Z', size=100, preview='hi'),
            RowFact(position='p1', ref='r1', kind='assistant', label='response', at='2026-12-12T00:00:01Z', size=120, ends_turn=True, turn_end_state='finished'),
            RowFact(position='p2', ref='r2', kind='user', label='prompt', source='plugin', at='2026-12-12T00:01:00Z', size=150, preview='second'),
            RowFact(position='p3', ref='r3', kind='assistant', label='response', at='2026-12-12T00:01:01Z', size=160, ends_turn=True, turn_end_state='finished'),
            RowFact(position='p4', ref='r4', kind='user', label='prompt', source='human', at='2026-12-12T00:02:00Z', size=180, preview='third'),
            RowFact(position='p5', ref='r5', kind='assistant', label='response', at='2026-12-12T00:02:01Z', size=190, ends_turn=True, turn_end_state='finished'),
        )

    def transcript_view(self, session, *, tip=None, reader=None):
        return TranscriptView(
            source=TranscriptSource(state='supported', home=self.home, format='fake-jsonl', version='1'),
            rows=self.rows,
            history=tuple(range(len(self.rows))),
            context_from=2,
            tip='r5',
            gap=None,
            history_version=1,
            summary='r2',
        )

    def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
        return [{'idx': i} for i in indexes]

    def transcript_readable(self, session, *, reader=None):
        return True

    def normalization_options(self, *, environment):
        return self._options

    def to_normalized(self, request: NormalizeReadRequest, *, reader=None) -> NormalizeReadResult:
        self.seen_reads.append(request)
        if reader is not None:
            reader.check()
        selected = request.turns
        truncated = False
        if request.max_bytes < 4096 and len(selected) > 1:
            selected = selected[-1:] if request.from_end else selected[:1]
            truncated = True
        turns = tuple(
            nt.Turn(
                id=s.id,
                kind=s.kind,
                source='mv2' if s.id == 'r2' else 'person',
                source_harness='fake-norm',
                source_format='fake-jsonl',
                in_context=s.in_context,
                entries=(nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text=f'turn-{s.id}'),)), role='user', ref=s.refs[0]),),
            )
            for s in selected
        )
        return NormalizeReadResult(
            turns=turns,
            schema_version=99 if self._fail_read_version else 1,
            catalog_version=1,
            cwd='/resolved/cwd',
            title='Demo',
            system='Be brief',
            lost=('dropped demo meta',),
            truncated_turns=truncated,
        )

    def from_normalized(self, request: NormalizeWriteRequest) -> NormalizeWriteResult:
        self.seen_writes.append(request)
        files = (
            (NormalizedFile(path='sess.jsonl', content=b'a'), NormalizedFile(path='sess.jsonl', content=b'b'))
            if self._duplicate_files
            else (NormalizedFile(path=f"sessions/{request.native_id or 'new-1'}.jsonl", content=b'{}\n'),)
        )
        return NormalizeWriteResult(
            native_id=request.native_id or 'new-1',
            files=files,
            lost=('dropped audio',),
        )

    def models(self, *, environment):
        return ModelCatalog(
            models=(
                ModelInfo(id='model-a', name='Model A', default=False),
                ModelInfo(id='model-default', name='Model Default', default=True),
            ),
            free_form=True,
            source='table',
        )

    def check_model(self, model, *, effort=None, environment):
        return ModelCheck(ok=True, model=model, effort=effort, verified=True)


class PlainAdapter(FakeNormalizerAdapter):
    """Adapter without NormalizerProvider hooks."""
    normalization_options = None
    to_normalized = None
    from_normalized = None


class NormalizationCoreTests(BaseTest):
    def _make_agent(self, native_id=None):
        native_id = native_id or str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / str(uuid4())
        store = self.work / 'store'
        store.mkdir(exist_ok=True)
        write_json(agent_dir / 'properties.json', {
            'id': agent_dir.name,
            'name': 'worker',
            'harness': 'claude',
            'workspace': str(self.work),
            'native_session_id': native_id,
            'native_session_home': str(store),
        })
        write_json(agent_dir / 'runtime.json', {'launch_id': 'launch-1', 'state': 'running', 'status': 'idle'})
        return agent_dir, native_id

    def test_normalized_read_attributes_deliveries_from_a_growing_inbox(self):
        """An inbox ledger over the receipt read limit still identifies delivered prompts."""
        agent_dir, native_id = self._make_agent()
        delivered = mailbox.append_message(agent_dir, 'hello', {'name': 'sender'}, 'follow-up')
        held = mailbox.append_message(agent_dir, 'held', {'name': 'sender'})
        ledger = agent_dir / 'inbox-state.json'
        attempt = {'native_session_id': native_id, 'mode': 'follow-up', 'state': 'ok'}
        write_json(ledger, {
            delivered['id']: {'attempts': [{**attempt, 'native_message_id': 'wire-delivered'}],
                              'padding': 'x' * records.MAX_BYTES},
            held['id']: {'attempts': [{**attempt, 'native_message_id': 'wire-inbox-only'}]},
            'unsaved': {'attempts': [{**attempt, 'native_message_id': 'wire-unsaved'}]},
        })
        self.assertGreater(ledger.stat().st_size, records.MAX_BYTES)
        with self.assertRaisesRegex(ValueError, 'larger than'):
            mailbox.delivery_observation_snapshot(agent_dir)
        adapter = FakeNormalizerAdapter(self.work / 'store')
        with patch('multiverse.harnesses.load', return_value=adapter):
            normalization.read_normalized(self.root, agent_dir)
        self.assertEqual(adapter.seen_reads[-1].delivered_ids, frozenset({'wire-delivered'}))

    def test_normalized_read_retries_when_delivery_attribution_is_busy(self):
        """A held inbox lock must defer attribution before the adapter reads any rows."""
        agent_dir, _ = self._make_agent()
        adapter = FakeNormalizerAdapter(self.work / 'store')
        with patch('multiverse.harnesses.load', return_value=adapter), \
             lock(agent_dir / '.inbox.lock'), patch.object(normalization, '_DELIVERY_LOCK_WAIT', 0):
            with self.assertRaisesRegex(transcripts.Retry, 'inbox delivery record is busy'):
                normalization.read_normalized(self.root, agent_dir)
        self.assertEqual(adapter.seen_reads, [])

    def test_read_normalized_pages_whole_turns_respects_max_bytes_and_scopes_deliveries(self):
        """Whole-turn paging, max_bytes truncation (forward and before), envelope fields and scoped delivered_ids must align with transcript_turns."""
        agent_dir, native_id = self._make_agent()
        # Seed launch records and delivery ledger spanning two native sessions.
        launch_dir = agent_dir / 'launches' / 'launch-1'
        launch_dir.mkdir(parents=True)
        write_json(launch_dir / 'request.json', {'created_at': '2026-12-12T00:00:30Z'})
        fake_snapshot = {
            'msg-this': {'attempts': [{'native_session_id': native_id, 'mode': 'follow-up', 'native_message_id': 'wire-1'}]},
            'msg-other': {'attempts': [{'native_session_id': str(uuid4()), 'mode': 'steer', 'native_message_id': 'wire-other'}]},
        }
        adapter = FakeNormalizerAdapter(self.work / 'store')
        with patch('multiverse.harnesses.load', return_value=adapter), \
             patch.object(mailbox, 'delivery_observation_snapshot', return_value=fake_snapshot):
            # Forward page truncated by max_bytes returns 1 turn out of 2 requested and advances next cursor cleanly.
            p1 = normalization.read_normalized(self.root, agent_dir, limit=2, max_bytes=2048)
            self.assertEqual([t.id for t in p1.transcript.turns], ['r0'])
            self.assertTrue(p1.transcript.partial)
            self.assertEqual(p1.remaining, 2)
            self.assertFalse(p1.at_end)
            self.assertEqual(p1.transcript.session_id, native_id)
            self.assertEqual(p1.transcript.title, 'Demo')
            self.assertEqual(p1.transcript.cwd, '/resolved/cwd')
            self.assertEqual(p1.transcript.lost, ('dropped demo meta',))
            self.assertEqual(adapter.seen_reads[-1].delivered_ids, frozenset({'wire-1'}))
            self.assertEqual(adapter.seen_reads[-1].launch_times, ('2026-12-12T00:00:30Z',))
            self.assertEqual(len(adapter.seen_reads[-1].turns[0].cursors), len(adapter.seen_reads[-1].turns[0].row_indexes))
            self.assertTrue(all(c.startswith('mv2-row-v1:') for c in adapter.seen_reads[-1].turns[0].cursors))

            # Continue forward with full byte budget -> remaining 2 turns.
            p2 = normalization.read_normalized(self.root, agent_dir, after=p1.next, limit=5)
            self.assertEqual([t.id for t in p2.transcript.turns], ['r2', 'r4'])
            self.assertTrue(p2.at_end)
            self.assertEqual(p2.remaining, 0)

            # Backwards page (`before`) truncated by max_bytes keeps the newest turn in the window.
            pb = normalization.read_normalized(self.root, agent_dir, before='r4', limit=2, max_bytes=2048)
            self.assertEqual([t.id for t in pb.transcript.turns], ['r2'])
            self.assertEqual(pb.remaining, 1)

    def test_unavailable_and_version_checks_fail_closed(self):
        """Missing NormalizerProvider, version mismatches and invalid adapter outputs must fail closed with Unavailable."""
        agent_dir, _ = self._make_agent()
        plain = PlainAdapter(self.work / 'store')
        with patch('multiverse.harnesses.load', return_value=plain):
            with self.assertRaises(transcripts.Unavailable):
                normalization.read_normalized(self.root, agent_dir)
            with self.assertRaises(transcripts.Unavailable):
                normalization.write_normalized(self.root, plain, nt.NormalizedTranscript())

        bad_ver = FakeNormalizerAdapter(self.work / 'store', fail_read_version=True)
        with patch('multiverse.harnesses.load', return_value=bad_ver):
            with self.assertRaises(transcripts.Unavailable):
                normalization.read_normalized(self.root, agent_dir)

        dup = FakeNormalizerAdapter(self.work / 'store', duplicate_files=True)
        with self.assertRaises(transcripts.Unavailable):
            normalization.write_normalized(self.root, dup, nt.NormalizedTranscript())

        wrong_schema = nt.NormalizedTranscript(schema_version=99)
        ok_adapter = FakeNormalizerAdapter(self.work / 'store')
        with self.assertRaises(transcripts.Unavailable):
            normalization.write_normalized(self.root, ok_adapter, wrong_schema)

    def test_options_and_write_translate_adapter_transcript_unavailable(self):
        """options() and write_normalized() must translate types.TranscriptUnavailable before ValueError/Exception so callers see Unavailable/Retry instead of raw ValueError or generic error."""
        from multiverse.harnesses.types import TranscriptUnavailable as AdapterUnavailable

        adapter = FakeNormalizerAdapter(self.work / 'store')
        with patch.object(adapter, 'normalization_options',
                          side_effect=AdapterUnavailable('probe missing', state='unavailable', retry=False, native_absent=True)):
            with self.assertRaises(transcripts.Unavailable) as err:
                normalization.options(adapter)
            self.assertNotIsInstance(err.exception, transcripts.Retry)
            self.assertEqual(str(err.exception), 'probe missing')
            self.assertEqual(err.exception.state, 'unavailable')
            self.assertIs(err.exception.native_absent, True)

        with patch.object(adapter, 'normalization_options',
                          side_effect=AdapterUnavailable('probe busy', state='unavailable', retry=True)):
            with self.assertRaises(transcripts.Retry) as err:
                normalization.options(adapter)
            self.assertEqual(str(err.exception), 'probe busy')

        transcript = nt.NormalizedTranscript(cwd='/src/project')
        with patch.object(adapter, 'from_normalized',
                          side_effect=AdapterUnavailable('target home unavailable', state='unavailable', retry=False)):
            with self.assertRaises(transcripts.Unavailable) as err:
                normalization.write_normalized(self.root, adapter, transcript)
            self.assertNotIsInstance(err.exception, transcripts.Retry)
            self.assertEqual(str(err.exception), 'target home unavailable')
            self.assertEqual(err.exception.state, 'unavailable')

        with patch.object(adapter, 'from_normalized',
                          side_effect=AdapterUnavailable('target db locked', state='unavailable', retry=True)):
            with self.assertRaises(transcripts.Retry) as err:
                normalization.write_normalized(self.root, adapter, transcript)
            self.assertEqual(str(err.exception), 'target db locked')

        with patch.object(adapter, 'from_normalized', side_effect=ValueError('bad model arg')):
            with self.assertRaises(ValueError) as err:
                normalization.write_normalized(self.root, adapter, transcript)
            self.assertNotIsInstance(err.exception, transcripts.Unavailable)

    def test_write_normalized_refuses_reusing_source_session_id(self):
        """write_normalized must fail closed whenever native_id equals transcript.session_id (including UUID case/whitespace variants, moved-session transcripts whose turns have another origin, and empty/unknown-origin transcripts)."""
        src_id = '11111111-1111-4111-8111-111111111111'
        fresh_id = '22222222-2222-4222-8222-222222222222'
        adapter = FakeNormalizerAdapter(self.work / 'store')
        adapter.family = 'claude'

        same_tr = nt.NormalizedTranscript(
            session_id=src_id,
            cwd='/src/project',
            turns=(nt.Turn(id='t1', source_harness='claude'),),
        )
        # Same harness + exact or case/whitespace-equivalent UUID -> refused before calling adapter.
        for bad_id in (src_id, src_id.upper(), f' {src_id.upper()} '):
            with self.assertRaisesRegex(ValueError, 'native_id must differ'):
                normalization.write_normalized(self.root, adapter, same_tr, native_id=bad_id)

        # Moved session (e.g. a Codex session written from Claude whose turns all carry source_harness='claude'),
        # empty transcript (turns=()), and unknown-origin transcript (source_harness=None) -> all refused!
        adapter.family = 'codex'
        for tr_case in (
            nt.NormalizedTranscript(session_id=src_id, cwd='/src/project', turns=(nt.Turn(id='t1', source_harness='claude'),)),
            nt.NormalizedTranscript(session_id=src_id, cwd='/src/project', turns=()),
            nt.NormalizedTranscript(session_id=src_id, cwd='/src/project', turns=(nt.Turn(id='t1', source_harness=None),)),
        ):
            with self.assertRaisesRegex(ValueError, 'native_id must differ'):
                normalization.write_normalized(self.root, adapter, tr_case, native_id=src_id)
        self.assertEqual(adapter.seen_writes, [])

        # Fresh ID or omitted ID -> allowed.
        adapter.family = 'claude'
        res_fresh = normalization.write_normalized(self.root, adapter, same_tr, native_id=fresh_id)
        self.assertEqual(res_fresh.native_id, fresh_id)
        res_auto = normalization.write_normalized(self.root, adapter, same_tr)
        self.assertNotEqual(res_auto.native_id, src_id)

        # Adapter returning the source session_id on its own -> refused as error.
        reused = NormalizeWriteResult(native_id=src_id, files=(NormalizedFile(path='a.jsonl', content=b'{}'),))
        with patch.object(adapter, 'from_normalized', return_value=reused):
            with self.assertRaises(transcripts.Unavailable) as err:
                normalization.write_normalized(self.root, adapter, same_tr)
            self.assertEqual(err.exception.state, 'error')

    def test_write_normalized_resolves_target_defaults_and_scrubs_environment(self):
        """write_normalized must preserve model=None when unconfigured so adapter config/profile wins, overlay storage_env from home, default cwd from transcript and scrub MV2_* env."""
        adapter = FakeNormalizerAdapter(self.work / 'store')
        adapter.storage_env = ('CODEX_HOME',)
        transcript = nt.NormalizedTranscript(cwd='/src/project')
        prov = TargetProvenance(account='acct-1', provider='openai', model='model-default')
        res = normalization.write_normalized(
            self.root,
            adapter,
            transcript,
            home='/custom/home',
            environment={'PATH': '/usr/bin', 'MV2_AGENT_ID': 'secret', 'CODEX_THREAD_ID': 'old'},
            provenance=prov,
            native_id='fixed-id',
            now='2026-12-12T00:00:00Z',
        )
        self.assertEqual(res.native_id, 'fixed-id')
        self.assertEqual(res.files[0].path, 'sessions/fixed-id.jsonl')
        seen = adapter.seen_writes[-1]
        self.assertIsNone(seen.model)
        self.assertEqual(seen.cwd, '/src/project')
        self.assertEqual(seen.home, '/custom/home')
        self.assertEqual(seen.environment['CODEX_HOME'], '/custom/home')
        self.assertEqual(seen.provenance, prov)
        self.assertNotIn('MV2_AGENT_ID', seen.environment)
        self.assertNotIn('CODEX_THREAD_ID', seen.environment)
        self.assertEqual(seen.environment['PATH'], '/usr/bin')

        # Configured adapter.default_model is supplied when caller omits model, unless settings sets model/profile.
        adapter.default_model = 'configured-model'
        normalization.write_normalized(self.root, adapter, transcript)
        self.assertEqual(adapter.seen_writes[-1].model, 'configured-model')
        normalization.write_normalized(self.root, adapter, transcript, settings={'profile': 'fast'})
        self.assertIsNone(adapter.seen_writes[-1].model)

        # Relative cwd is rejected; relative home is resolved consistently on both request.home and environment.
        with self.assertRaises(ValueError):
            normalization.write_normalized(self.root, adapter, transcript, cwd='relative/dir')
        normalization.write_normalized(self.root, adapter, transcript, home='relative-home')
        rel_seen = adapter.seen_writes[-1]
        expected_home = os.path.normpath(os.path.join(os.getcwd(), 'relative-home'))
        self.assertEqual(rel_seen.home, expected_home)
        self.assertEqual(rel_seen.environment['CODEX_HOME'], expected_home)

        # Restricted settings.models policy cannot be bypassed via settings['model'], settings['profile'] or model=None.
        adapter.default_model = None
        adapter.settings = {'models': {'model-a': {}}}
        with self.assertRaises(ValueError):
            normalization.write_normalized(self.root, adapter, transcript)
        with self.assertRaises(ValueError):
            normalization.write_normalized(self.root, adapter, transcript, settings={'model': 'model-default'})
        with self.assertRaises(ValueError):
            normalization.write_normalized(
                self.root, adapter, transcript,
                settings={'profile': 'p1', 'profiles': {'p1': {'model': 'model-default'}}},
            )
        with self.assertRaises(ValueError):
            normalization.write_normalized(self.root, adapter, transcript, settings={'profile': 'opaque-profile'})
        normalization.write_normalized(
            self.root, adapter, transcript,
            settings={'profile': 'p2', 'profiles': {'p2': {'model': 'model-a'}}},
        )
        self.assertEqual(adapter.seen_writes[-1].model, 'model-a')

    def test_run_once_request_validates_normalized_turns_and_size_limit(self):
        """runs._request must accept NormalizedTurn only when normalized_schemas allows schema v1 and enforce the 32 MiB cap."""
        turn = nt.Turn(id='t1', entries=(nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='hi'),)), role='user'),))
        req = RunRequest(messages=(turn,), prompt='next', system='sys', model='m1')

        accepted = runs._request(req, RunOptions(supported=True, normalized_schemas=(1,)))
        self.assertEqual(len(accepted.messages), 1)

        with self.assertRaises(RunFailure) as refused:
            runs._request(req, RunOptions(supported=True, normalized_schemas=()))
        self.assertEqual(refused.exception.kind, 'invalid_request')

        with self.assertRaises(RunFailure) as bad_turn:
            runs._request(
                RunRequest(messages=(nt.Turn(id='t-bad', entries=('x',)),), prompt='next', system='sys', model='m1'),
                RunOptions(supported=True, normalized_schemas=(1,)),
            )
        self.assertEqual(bad_turn.exception.kind, 'invalid_request')

        huge_turn = nt.Turn(
            id='t-big',
            entries=(nt.Entry(body=nt.Prompt(parts=(nt.ImagePart(mime_type='image/png', data=b'x' * (runs.INPUT_BYTES + 1)),)), role='user'),),
        )
        with self.assertRaises(RunFailure) as too_long:
            runs._request(RunRequest(messages=(huge_turn,), prompt='next', system='sys', model='m1'),
                          RunOptions(supported=True, normalized_schemas=(1,)))
        self.assertEqual(too_long.exception.kind, 'too_long')

    def test_normalization_view_aliases_and_explicit_tip_forwarding(self):
        """normalization_view supplies a richer view for normalized reads, resolves transcript_view cursors via position_aliases, forwards explicit tip and rejects invalid aliases."""
        agent_dir, _ = self._make_agent()

        class RichViewAdapter(FakeNormalizerAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.seen_view_tips: list[str | None] = []
                self.fail_once = False

            def transcript_view(self, session, *, tip=None, reader=None):
                # Ordinary view lags behind normalization_view (only first turn) with different position tokens.
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='lagging-jsonl', version='1'),
                    rows=self.rows[:2],
                    history=(0, 1),
                    context_from=0,
                    tip='r1',
                    gap=None,
                    history_version=1,
                )

            def normalization_view(self, session, *, tip=None, reader=None):
                self.seen_view_tips.append(tip)
                db_rows = tuple(
                    RowFact(
                        position=f'db-{i}',
                        ref=r.ref,
                        kind=r.kind,
                        label=r.label,
                        source=r.source,
                        at=r.at,
                        size=r.size,
                        ends_turn=r.ends_turn,
                        turn_end_state=r.turn_end_state,
                    )
                    for i, r in enumerate(self.rows)
                )
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='rich-db', version='1'),
                    rows=db_rows,
                    history=tuple(range(len(db_rows))),
                    context_from=0,
                    tip='r5',
                    gap=None,
                    history_version=1,
                    position_aliases=(('p0', 0), ('p1', 1)),
                )

            def to_normalized(self, request: NormalizeReadRequest, *, reader=None) -> NormalizeReadResult:
                if self.fail_once:
                    self.fail_once = False
                    raise TranscriptRowsChanged()
                return super().to_normalized(request, reader=reader)

        adapter = RichViewAdapter(self.work / 'store')
        with patch('multiverse.harnesses.load', return_value=adapter):
            # Ordinary transcript_turns uses transcript_view (1 turn); its cursor still works on read_normalized via alias.
            ordinary = transcripts.turns(self.root, agent_dir)
            self.assertEqual([t.id for t in ordinary.turns], ['r0'])
            page = normalization.read_normalized(self.root, agent_dir, after=ordinary.next, tip='r5')
            self.assertEqual([t.id for t in page.transcript.turns], ['r2', 'r4'])
            self.assertEqual(adapter.seen_reads[-1].tip, 'r5')
            self.assertEqual(adapter.seen_view_tips[-1], 'r5')

            # Explicit tip is preserved on TranscriptRowsChanged reload through normalization_view.
            adapter.fail_once = True
            with self.assertRaises(transcripts.Changed):
                normalization.read_normalized(self.root, agent_dir, tip='r5')
            self.assertEqual(adapter.seen_view_tips[-2:], ['r5', 'r5'])

        # Invalid position_aliases fail closed with Unavailable.
        for bad_aliases in (
            [('p0', 0)],                 # not a tuple
            (('p0',),),                  # wrong tuple arity
            (('', 0),),                  # empty position token
            (('p0', 0), ('p0', 1)),      # duplicate alias
            (('db-0', 0),),              # collides with row.position
            (('p0', True),),             # bool instead of int
            (('p0', 99),),               # out-of-range index
        ):
            with self.subTest(bad_aliases=bad_aliases):
                bad_view = TranscriptView(
                    source=TranscriptSource(state='supported', home=str(self.work / 'store'), format='rich-db'),
                    rows=(RowFact(position='db-0', ref='r0', kind='user', label='prompt'),),
                    history=(0,),
                    context_from=0,
                    tip='r0',
                    gap=None,
                    history_version=1,
                    position_aliases=bad_aliases,  # type: ignore[arg-type]
                )
                with self.assertRaises(transcripts.Unavailable):
                    transcripts._validate_view(bad_view)

        # Invalid row_ids also fail closed with Unavailable.
        for bad_row_ids in (
            ['r0'],                      # not a tuple
            ('r0', 'r1'),                # length mismatch
            ('',),                       # empty string
            ('dup', 'dup'),              # duplicate ID (tested on 2-row view below)
        ):
            rows_n = (
                RowFact(position='db-0', ref='r0', kind='user', label='prompt'),
                RowFact(position='db-1', ref='r1', kind='assistant', label='response'),
            ) if bad_row_ids == ('dup', 'dup') else (
                RowFact(position='db-0', ref='r0', kind='user', label='prompt'),
            )
            bad_view = TranscriptView(
                source=TranscriptSource(state='supported', home=str(self.work / 'store'), format='rich-db'),
                rows=rows_n,
                history=tuple(range(len(rows_n))),
                context_from=0,
                tip='r0',
                gap=None,
                history_version=1,
                row_ids=bad_row_ids,  # type: ignore[arg-type]
            )
            with self.assertRaises(transcripts.Unavailable):
                transcripts._validate_view(bad_view)

    def test_stateless_in_turn_refusal_earlier_generation_and_second_view_diverged_resume(self):
        """Stateless normalized reads refuse an active turn without an explicit end (while serving finished earlier generations), preserve resume on normalization_view rewinds, and sort compaction kept rows in stored order."""
        from multiverse.universe import agents
        agent_dir, nid = self._make_agent()
        second_nid = str(uuid4())

        class RewindViewAdapter(FakeNormalizerAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.rewound = False
                self.compaction_mode = False

            def transcript_view(self, session, *, tip=None, reader=None):
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='jsonl', version='1'),
                    rows=self.rows,
                    history=(0, 1) if self.rewound else tuple(range(len(self.rows))),
                    context_from=0,
                    tip='r1' if self.rewound else 'r5',
                    gap=None,
                    history_version=1,
                )

            def normalization_view(self, session, *, tip=None, reader=None):
                if self.compaction_mode:
                    rows = (
                        RowFact(position='db-0', ref='p1', kind='user', label='prompt'),
                        RowFact(position='db-1', ref='a1', kind='assistant', label='response', ends_turn=True),
                        RowFact(position='db-2', ref='p2', kind='user', label='prompt'),
                        RowFact(position='db-3', ref='a2', kind='assistant', label='response', ends_turn=True),
                        RowFact(position='db-4', ref='b4', kind='system', label='compaction'),
                        RowFact(position='db-5', ref='p3', kind='user', label='prompt'),
                        RowFact(position='db-6', ref='a3', kind='assistant', label='response', ends_turn=True),
                    )
                    # Ordinary view order places kept p2/a2 after b4; context_from=2 points to b4 (row index 4).
                    return TranscriptView(
                        source=TranscriptSource(state='supported', home=self.home, format='rich-db', version='1'),
                        rows=rows,
                        history=(0, 1, 4, 2, 3, 5, 6),
                        context_from=2,
                        tip='a3',
                        gap=None,
                        history_version=1,
                    )
                db_rows = tuple(
                    RowFact(position=f'db-{i}', ref=r.ref, kind=r.kind, label=r.label,
                            source=r.source, at=r.at, size=r.size, ends_turn=r.ends_turn)
                    for i, r in enumerate(self.rows)
                )
                if tip == 'r4':
                    hist = tuple(range(5))
                else:
                    hist = tuple(range(len(db_rows))) if tip == 'r5' or not self.rewound else (0, 1)
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='rich-db', version='1'),
                    rows=db_rows,
                    history=hist,
                    context_from=0,
                    tip=db_rows[hist[-1]].ref,
                    gap=None,
                    history_version=1,
                    position_aliases=tuple((r.position, i) for i, r in enumerate(self.rows)),
                )

        adapter = RewindViewAdapter(self.work / 'store')
        with patch('multiverse.harnesses.load', return_value=adapter):
            p_full = normalization.read_normalized(self.root, agent_dir)
            gen_first = p_full.generation

            # 1. Rewind on normalization_view raises diverged WITH a valid resume cursor.
            adapter.rewound = True
            with self.assertRaises(transcripts.Changed) as div:
                normalization.read_normalized(self.root, agent_dir, after=p_full.next)
            self.assertEqual(div.exception.reason, 'diverged')
            self.assertIsNotNone(div.exception.resume)
            resumed = normalization.read_normalized(self.root, agent_dir, after=div.exception.resume)
            self.assertEqual(resumed.transcript.turns, ())
            adapter.rewound = False

            # 2. Stateless read refuses current conversation during an active turn (in_turn=True),
            #    while serving explicit tip/before AND serving an explicit finished earlier generation.
            agents.rebind_session(self.root, agent_dir.name, nid, second_nid, 'clear', 'launch-1', home=adapter.home)
            write_json(agent_dir / 'runtime.json', {'launch_id': 'launch-1', 'state': 'running', 'status': 'working', 'in_turn': True})
            with self.assertRaises(transcripts.Unavailable) as busy:
                normalization.read_normalized(self.root, agent_dir)
            self.assertTrue(busy.exception.retry)
            self.assertTrue(busy.exception.in_turn)
            # Explicit tip is served even during a turn.
            self.assertEqual(len(normalization.read_normalized(self.root, agent_dir, tip='r1').transcript.turns), 3)
            # Explicit finished earlier generation is served even while the current conversation is in a turn.
            earlier = normalization.read_normalized(self.root, agent_dir, generation=gen_first)
            self.assertEqual(earlier.generation, gen_first)

            # 3. Stored-order compaction on stateless paged reads keeps b4 in its page and marks kept originals out of context.
            write_json(agent_dir / 'runtime.json', {'launch_id': 'launch-1', 'state': 'running', 'status': 'idle'})
            adapter.compaction_mode = True
            loaded = transcripts._load(self.root, agent_dir, for_normalization=True)
            self.assertEqual(loaded.view.history, (0, 1, 2, 3, 4, 5, 6))
            self.assertEqual(loaded.view.context_from, 4)
            groups = transcripts._groups(loaded)
            self.assertEqual([(t.id, t.in_context, idxs) for t, idxs in groups], [
                ('p1', False, (0, 1)),
                ('p2', True, (2, 3, 4)),
                ('p3', True, (5, 6)),
            ])

    def test_backwards_read_truncated_on_max_bytes_uses_last_turns_for_cursors(self):
        """A backwards (before=) read truncated on max_bytes must build cursors and remaining from the newest fitting turns, not the oldest."""
        agent_dir, _ = self._make_agent()

        class TruncatingBackwardsAdapter(FakeNormalizerAdapter):
            def to_normalized(self, request: NormalizeReadRequest, *, reader=None) -> NormalizeReadResult:
                full = super().to_normalized(request, reader=reader)
                if request.from_end and len(full.turns) > 1:
                    # Simulate hitting max_bytes after keeping only the newest 1 turn.
                    return NormalizeReadResult(turns=(full.turns[-1],), truncated_turns=True, cwd=full.cwd)
                return full

        adapter = TruncatingBackwardsAdapter(self.work / 'store')
        with patch('multiverse.harnesses.load', return_value=adapter):
            page = normalization.read_normalized(self.root, agent_dir, before='r4', limit=2)
            self.assertEqual([t.id for t in page.transcript.turns], ['r2'])
            self.assertEqual(page.remaining, 1)
            self.assertFalse(page.at_end)
            # Walking further backwards with page.previous must return turn r0 (not repeat or skip).
            prev_page = normalization.read_normalized(self.root, agent_dir, before=page.previous, limit=2)
            self.assertEqual([t.id for t in prev_page.transcript.turns], ['r0'])
            self.assertTrue(prev_page.at_end)

    def test_launch_times_reads_started_at_and_ignores_legacy_requests_without_timestamp(self):
        """_launch_times reads started_at from request.json and must not fall back to mtime for old requests without a timestamp."""
        agent_dir, _ = self._make_agent()
        l1 = agent_dir / 'launches' / 'launch-with-time'
        l2 = agent_dir / 'launches' / 'launch-legacy-no-time'
        l1.mkdir(parents=True)
        l2.mkdir(parents=True)
        write_json(l1 / 'request.json', {'argv': ['claude'], 'started_at': '2026-06-01T12:00:00Z'})
        write_json(l2 / 'request.json', {'argv': ['claude']})
        self.assertEqual(normalization._launch_times(agent_dir), ('2026-06-01T12:00:00Z',))


if __name__ == '__main__':
    unittest.main()
