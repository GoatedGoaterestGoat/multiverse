"""Focused tests for core's stored normalized transcript under state/agents/UUID/normalized-2/."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

import multiverse.normalized_transcript as nt
from multiverse.harnesses.types import (
    NormalizeIncrementalRequest,
    NormalizeIncrementalResult,
    NormalizedEntryUpdate,
    NormalizedFile,
    NormalizedResultLink,
    NormalizedRewind,
    NormalizedRowRecord,
    NormalizedTurnMeta,
    NormalizedWriteBoundary,
    NormalizeWriteResult,
    TurnsStored,
    WrittenRowLink,
)
from multiverse.runtime import normalization, normalized_store, transcripts
from multiverse.store import lock, read as read_json, write as write_json
from multiverse.universe import agents
from test_multiverse import BaseTest

# How many random histories the write-and-copy chain test builds: more with the real waits, as the nightly job runs it,
# and MV2_CHAIN_SEEDS=300 for a deep sweep. Read here, as a test's setup clears every MV2_ variable it was started with.
CHAIN_SEEDS = int(os.environ.get('MV2_CHAIN_SEEDS') or (80 if os.environ.get('MV2_TEST_TIMINGS') == 'real' else 20))
# Default 10 random seeds plus all pinned route seeds (19 unique seeds total, ~10 s); 500 with MV2_TEST_TIMINGS=real;
# override with MV2_ISOLATION_SEEDS=N (read at import time before BaseTest.setUp strips MV2_*).
_PINNED_ISOLATION_SEEDS = (
    0,    # Route 2 & growing-original stray preamble (F_pre)
    1,    # Route 5 (post-write A patch_unanswered -> W) & unbound copy-ancestor caused_by_row attack (F_pre)
    2,    # Direct cross-native_id write attack & shareable=False row hidden on cold discovery
    5,    # Omitted matched_row_turns on opener (src_tid == rid) strict own-row replay (zero borrowing)
    6,    # Unbound copy-ancestor caused_by_row attack on shared target (F_pre -> A.c0)
    8,    # Route 4: W late_insert on unmapped retained alias -> A
    9,    # Route 4: W full_update on unmapped retained alias -> A
    10,   # Written session own written turn key & Section 5 retained-cause guard
    12,   # Route 3: W2 3-generation patch_unanswered -> W
    14,   # Unbound write-ancestor caused_by_row attack (W2 -> A.a_priv)
    20,   # Multi-part retained row cross-session cut preservation
    27,   # Route 2: W cause-less full_update -> F_own
    31,   # Unshared copy-ancestor row_aliases hijack attack (C_W grab -> A.a_priv)
    32,   # Route 6: post-write A full_update -> W2 retained alias
    39,   # Route 1: F_own same-name cause after A.rc self-refresh -> A
    66,   # Unregistered physical native_id behind rotation alias write attack
    130,  # Copy of written session first-row written_turns resolution (no split turn)
    134,  # row_aliases session_ord preservation (never resurrects cut rows)
    181,  # Route 7: W late_insert caused by retained rc -> C_W via written_fallbacks
    198,  # Rotating a retained alias preserves kind='rotate' equivalence (no phantom vanished turn)
)
ISOLATION_SEEDS = int(os.environ.get('MV2_ISOLATION_SEEDS') or (500 if os.environ.get('MV2_TEST_TIMINGS') == 'real' else 10))


def _prompt_entry(text: str, *, ref: str | None = None, media: bytes | None = None) -> nt.Entry:
    parts: list[nt.Part] = [nt.TextPart(text=text)]
    if media is not None:
        parts.append(nt.ImagePart(mime_type='image/png', data=media, path='/img/a.png'))
    return nt.Entry(body=nt.Prompt(parts=tuple(parts)), role='user', ref=ref)


def _text_entry(text: str, *, ref: str | None = None, model: str | None = None,
                usage: nt.TokenUsage | None = None) -> nt.Entry:
    return nt.Entry(body=nt.Text(parts=(nt.TextPart(text=text),)), role='assistant', ref=ref, model=model, usage=usage)


class FakeIncrementalAdapter:
    """Scripted IncrementalNormalizerProvider for testing store updates, rewinds, copies and writes."""

    name = 'fake-inc'
    family = 'claude'
    storage_env = ()
    default_model = None
    settings: dict = {}
    spec: dict = {}

    def __init__(self, home: Path, *, family: str = 'claude'):
        self.home = str(home)
        self.family = family
        self.name = f'fake-{family}'
        self.batches: dict[str, list[NormalizeIncrementalResult]] = {}
        self.unavailable_ids: set[str] = set()
        self.seen_requests: list[NormalizeIncrementalRequest] = []

    def queue(self, native_id: str, *results: NormalizeIncrementalResult) -> None:
        self.batches.setdefault(native_id, []).extend(results)

    def normalize_incremental(self, request: NormalizeIncrementalRequest, *, reader=None) -> NormalizeIncrementalResult:
        self.seen_requests.append(request)
        if reader is not None:
            reader.check()
        nid = request.session.native_id
        if nid in self.unavailable_ids:
            raise transcripts.Unavailable(f'native session {nid} cleaned up')
        queue = self.batches.get(nid)
        if queue:
            return queue.pop(0)
        return NormalizeIncrementalResult(state=request.state)


class StoredNormalizedTranscriptTests(BaseTest):
    def _make_agent(self, *, harness: str = 'claude', native_id: str | None = None,
                    runtime_extra: dict | None = None) -> tuple[Path, str]:
        agent_id = str(uuid4())
        native_id = native_id or str(uuid4())
        agent_dir = self.root / 'state' / 'agents' / agent_id
        agent_dir.mkdir(parents=True)
        store = self.work / 'native-home'
        store.mkdir(exist_ok=True)
        write_json(agent_dir / 'properties.json', {
            'id': agent_id,
            'name': 'worker',
            'harness': harness,
            'workspace': str(self.work),
            'native_session_id': native_id,
            'native_session_home': str(store),
        })
        runtime_data = {
            'launch_id': 'launch-1',
            'state': 'running',
            'status': 'idle',
            **(runtime_extra or {}),
        }
        write_json(agent_dir / 'runtime.json', runtime_data)
        return agent_dir, native_id

    def test_store_layout_private_modes_media_dedup_updates_and_codex_script(self):
        """Stored transcripts keep private 0700/0600 files, deduplicate media by SHA-256, fold in-place entry/turn updates at their original position, and complete held-back Codex scripts."""
        agent_dir, nid = self._make_agent(harness='codex')
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='codex')
        png_bytes = b'\x89PNG\r\n\x1a\nfake-image-payload'

        # Batch 1: turn 1 prompt with image + zero-entry placeholder for held-back Codex exec + parallel call.
        adapter.queue(
            nid,
            NormalizeIncrementalResult(
                cwd='/repo',
                title='Build feature',
                turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person', source_harness='codex'),),
                rows=(
                    NormalizedRowRecord(native_row=f'{nid}:1', turn_id='t1',
                                        entries=(_prompt_entry('check', ref=f'{nid}:1', media=png_bytes),)),
                    NormalizedRowRecord(native_row=f'{nid}:2', turn_id='t1', entries=()),  # held-back run_script call
                    NormalizedRowRecord(
                        native_row=f'{nid}:3',
                        turn_id='t1',
                        entries=(nt.Entry(
                            body=nt.ToolCall(call_id='c-parallel', arguments=nt.ReadFileArgs(path='README.md'),
                                             unanswered=True),
                            role='assistant',
                            ref=f'{nid}:3',
                        ),),
                    ),
                ),
                state={'ord': 3},
            ),
            # Batch 2: exec result arrives (inserts held-back call at its original slot before c-parallel!),
            # c-parallel gets answered, duplicate image bytes reuse one media blob, and turn 1 finishes.
            NormalizeIncrementalResult(
                rows=(
                    NormalizedRowRecord(
                        native_row=f'{nid}:4',
                        turn_id='t1',
                        entries=(nt.Entry(
                            body=nt.ToolResult(call_id='c-script', tool='run_script',
                                               content=(nt.TextPart(text='ok'),),
                                               detail=nt.RunScriptDetail(outcome='completed')),
                            role='harness',
                            ref=f'{nid}:4',
                        ),),
                    ),
                    NormalizedRowRecord(
                        native_row=f'{nid}:5',
                        turn_id='t1',
                        entries=(nt.Entry(
                            body=nt.Text(parts=(nt.TextPart(text='all done'),
                                                nt.ImagePart(mime_type='image/png', data=png_bytes))),
                            role='assistant',
                            ref=f'{nid}:5',
                        ),),
                    ),
                ),
                updates=(
                    NormalizedEntryUpdate(
                        native_row=f'{nid}:2',
                        part_index=0,
                        turn_id='t1',
                        entry=nt.Entry(
                            body=nt.ToolCall(call_id='c-script', arguments=nt.RunScriptArgs(source='1+1')),
                            role='assistant',
                            ref=f'{nid}:2',
                        ),
                    ),
                    NormalizedEntryUpdate(
                        native_row=f'{nid}:3',
                        part_index=0,
                        entry=nt.Entry(
                            body=nt.ToolCall(call_id='c-parallel', arguments=nt.ReadFileArgs(path='README.md'),
                                             unanswered=False),
                            role='assistant',
                            ref=f'{nid}:3',
                        ),
                    ),
                ),
                turns=(NormalizedTurnMeta(id='t1', end_state='finished',
                                          usage=nt.TokenUsage(input_tokens=10, output_tokens=20)),),
                state={'ord': 5},
            ),
        )

        with patch('multiverse.harnesses.load', return_value=adapter):
            # A no-change reducer with no turn_batch must return None cleanly (turn_end initialized).
            self.assertIsNone(agents.mutate_runtime(agent_dir, 'launch-1', lambda d: None))
            # mutate_runtime wakes the host without running synchronous sync; run one background slice then read.
            agents.mutate_runtime(
                agent_dir,
                'launch-1',
                lambda d: None,
                turn_batch=(self.root, nid, (TurnsStored(through=f'{nid}:3'),)),
            )
            self.assertTrue(normalized_store.try_sync(self.root, agent_dir))
            # Second batch is caught up automatically on read_normalized.
            page = normalization.read_normalized(self.root, agent_dir)

        self.assertEqual(len(page.transcript.turns), 1)
        turn = page.transcript.turns[0]
        self.assertEqual(turn.end_state, 'finished')
        self.assertEqual(turn.usage, nt.TokenUsage(input_tokens=10, output_tokens=20))
        # Original insertion order preserved: prompt -> held-back c-script -> c-parallel (updated answered) -> script result -> text.
        self.assertEqual(
            [e.ref for e in turn.entries],
            [f'{nid}:1', f'{nid}:2', f'{nid}:3', f'{nid}:4', f'{nid}:5'],
        )
        self.assertFalse(turn.entries[2].body.unanswered)
        # Media bytes restored faithfully and deduplicated to exactly one file under media/.
        self.assertEqual(turn.entries[0].body.parts[1].data, png_bytes)
        self.assertEqual(turn.entries[4].body.parts[1].data, png_bytes)

        norm_root = agent_dir / normalized_store.STORE_DIR
        # A folder also takes the setgid bit of the one it is in, which opens it to nobody.
        self.assertEqual(os.lstat(norm_root).st_mode & 0o777, 0o700)
        reg = read_json(norm_root / 'conversations.json')
        conv_id = reg['sessions'][f'codex:{nid}']
        conv_dir = norm_root / conv_id
        self.assertEqual(os.lstat(conv_dir).st_mode & 0o777, 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(conv_dir / 'log.jsonl').st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(conv_dir / 'position.json').st_mode), 0o600)
        media_files = list((conv_dir / 'media').iterdir())
        self.assertEqual(len(media_files), 1)
        self.assertEqual(stat.S_IMODE(os.lstat(media_files[0]).st_mode), 0o600)

        # include_media=False drops bytes while preserving size_bytes.
        with patch('multiverse.harnesses.load', return_value=adapter):
            no_media = normalization.read_normalized(self.root, agent_dir, include_media=False)
        img_part = no_media.transcript.turns[0].entries[0].body.parts[1]
        self.assertIsNone(img_part.data)
        self.assertEqual(img_part.size_bytes, len(png_bytes))

    def test_in_turn_refuses_reads_without_explicit_end_and_serves_explicit_end(self):
        """While the agent is in a turn, reads with before=None and tip=None are unconditionally refused with retry=True, while reads with explicit before or tip are served."""
        agent_dir, nid = self._make_agent(harness='claude', runtime_extra={'status': 'idle'})
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        adapter.queue(
            nid,
            NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='t1', kind='prompt', source='person', end_state='finished'),
                    NormalizedTurnMeta(id='t2', kind='prompt', source='person'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='u1', turn_id='t1', entries=(_prompt_entry('first', ref='u1'),)),
                    NormalizedRowRecord(native_row='u2', turn_id='t1', entries=(_text_entry('one', ref='u2'),)),
                    NormalizedRowRecord(native_row='u3', turn_id='t2', entries=(_prompt_entry('second', ref='u3'),)),
                ),
                state={'last': 'u3'},
            ),
        )
        with patch('multiverse.harnesses.load', return_value=adapter):
            initial = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in initial.transcript.turns], ['t1', 't2'])

            # Forward paging with limit=1 and cursor continuation, plus entry.cursor minting.
            p1 = normalization.read_normalized(self.root, agent_dir, limit=1)
            self.assertEqual([t.id for t in p1.transcript.turns], ['t1'])
            self.assertTrue(p1.transcript.turns[0].entries[0].cursor.startswith(transcripts.CURSOR_PREFIX))
            self.assertFalse(p1.at_end)
            self.assertEqual(p1.remaining, 1)
            p2 = normalization.read_normalized(self.root, agent_dir, after=p1.next, limit=1)
            self.assertEqual([t.id for t in p2.transcript.turns], ['t2'])
            self.assertTrue(p2.at_end)
            self.assertEqual(p2.remaining, 0)
            p2_via_entry = normalization.read_normalized(
                self.root, agent_dir, after=p1.transcript.turns[0].entries[0].cursor, limit=1)
            self.assertEqual([t.id for t in p2_via_entry.transcript.turns], ['t2'])

            # Move agent into an active turn.
            write_json(agent_dir / 'runtime.json', {'launch_id': 'launch-1', 'state': 'running', 'status': 'working', 'in_turn': True})
            with self.assertRaises(transcripts.Unavailable) as caught:
                normalization.read_normalized(self.root, agent_dir, limit=1)
            self.assertTrue(caught.exception.retry)

            # Explicit tip or explicit before is served even while in a turn.
            by_tip = normalization.read_normalized(self.root, agent_dir, tip='u2')
            self.assertEqual([t.id for t in by_tip.transcript.turns], ['t1'])
            by_before = normalization.read_normalized(self.root, agent_dir, before='t2')
            self.assertEqual([t.id for t in by_before.transcript.turns], ['t1'])

    def test_claude_rewind_zero_entry_target_compaction_kept_and_on_rows(self):
        """Claude rewinds handle zero-entry targets (turn_duration), off_rows into compaction.kept without abandoning the compaction itself, and on_rows returning a branch to history."""
        agent_dir, nid = self._make_agent(harness='claude')
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        kept_a = _prompt_entry('kept-a', ref='u-kept-a')
        kept_b = _text_entry('kept-b', ref='u-kept-b')
        comp = nt.Entry(body=nt.Compaction(summary='sum', kept=(kept_a, kept_b)), role='harness', ref='u-comp')

        adapter.queue(
            nid,
            NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='t1', kind='prompt', source='person'),
                    NormalizedTurnMeta(id='t2', kind='prompt', source='person'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='u-kept-a', turn_id='t1', entries=(kept_a,)),
                    NormalizedRowRecord(native_row='u-kept-b', turn_id='t1', entries=(kept_b,)),
                    NormalizedRowRecord(native_row='u-dur1', turn_id='t1', entries=()),  # zero-entry turn_duration
                    NormalizedRowRecord(native_row='u-comp', turn_id='t1', entries=(comp,)),
                    NormalizedRowRecord(native_row='u-after', turn_id='t2', entries=(_prompt_entry('after', ref='u-after'),)),
                ),
                state={'s': 1},
            ),
            # Rewind via off_rows: cuts u-kept-b and u-after while keeping u-comp itself intact!
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(cut_by_row='u-new', cut_after_row='u-dur1', off_rows=('u-kept-b', 'u-after')),),
                turns=(NormalizedTurnMeta(id='t3', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='u-new', turn_id='t3', entries=(_prompt_entry('branch2', ref='u-new'),)),),
                state={'s': 2},
            ),
            # Two-process return: on_rows restores u-after and u-kept-b!
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(cut_by_row='u-back', on_rows=('u-kept-b', 'u-after'), off_rows=('u-new',)),),
                state={'s': 3},
            ),
        )
        with patch('multiverse.harnesses.load', return_value=adapter):
            p1 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(len(p1.transcript.turns[0].entries), 3)
            self.assertEqual(len(p1.transcript.turns[0].entries[2].body.kept), 2)

            p2 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p2.transcript.turns], ['t1', 't3'])
            # Compaction itself stayed, while kept_b inside compaction.kept was marked abandoned and omitted!
            self.assertEqual([e.ref for e in p2.transcript.turns[0].entries], ['u-kept-a', 'u-comp'])
            self.assertEqual([e.ref for e in p2.transcript.turns[0].entries[1].body.kept], ['u-kept-a'])

            p3 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p3.transcript.turns], ['t1', 't2'])
            self.assertEqual([e.ref for e in p3.transcript.turns[0].entries[2].body.kept], ['u-kept-a', 'u-kept-b'])

    def test_codex_rewind_cross_rollout_ancestor_mid_turn_and_empty_reset(self):
        """Codex rewinds follow history_base across rollouts (including mid-turn cuts, zero-entry targets and empty resets) without duplicating cuts."""
        rollout_a = str(uuid4())
        rollout_b = str(uuid4())
        rollout_c = str(uuid4())
        agent_dir, _ = self._make_agent(harness='codex', native_id=rollout_a)
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='codex')

        adapter.queue(
            rollout_a,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row=f'{rollout_a}:1', turn_id='t1', entries=(_prompt_entry('q1', ref=f'{rollout_a}:1'),)),
                    NormalizedRowRecord(native_row=f'{rollout_a}:2', turn_id='t1', entries=()),  # zero-entry meta
                    NormalizedRowRecord(native_row=f'{rollout_a}:3', turn_id='t1', entries=(_text_entry('a1', ref=f'{rollout_a}:3'),)),
                ),
                state={'r': 'a'},
            ),
        )
        # Rollout B rewinds mid-turn into rollout A at zero-entry row rollout_a:2!
        adapter.queue(
            rollout_b,
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=rollout_a, cut_after_row=f'{rollout_a}:2', cut_by_row=rollout_b),),
                rows=(NormalizedRowRecord(native_row=f'{rollout_b}:3', turn_id='t1', entries=(_text_entry('a1-retry', ref=f'{rollout_b}:3'),)),),
                state={'r': 'b'},
            ),
        )
        # Rollout C performs an empty-history reset referencing ancestor rollout A.
        adapter.queue(
            rollout_c,
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=rollout_a, cut_before_first=True, cut_by_row=rollout_c),),
                turns=(NormalizedTurnMeta(id='t2', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row=f'{rollout_c}:1', turn_id='t2', entries=(_prompt_entry('fresh', ref=f'{rollout_c}:1'),)),),
                state={'r': 'c'},
            ),
        )

        with patch('multiverse.harnesses.load', return_value=adapter):
            p_a = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p_a.transcript.turns[0].entries], [f'{rollout_a}:1', f'{rollout_a}:3'])

            # Switch native_session_id to rollout B (same stored conversation via history_base source_native_id).
            props = read_json(agent_dir / 'properties.json')
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': rollout_b})
            p_b = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p_b.transcript.turns[0].entries], [f'{rollout_a}:1', f'{rollout_b}:3'])

            # Switch to rollout C (empty reset on same stored conversation).
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': rollout_c})
            p_c = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p_c.transcript.turns], ['t2'])
            self.assertEqual([e.ref for e in p_c.transcript.turns[0].entries], [f'{rollout_c}:1'])

        reg = read_json(agent_dir / normalized_store.STORE_DIR / 'conversations.json')
        self.assertEqual(len(reg['conversations']), 1)

    def test_antigravity_rewind_with_rotated_trajectory_and_keep_index(self):
        """Antigravity rewinds cut at parent_references keepIndex across a rotated trajectory_id, keeping earlier entries and abandoning entries after keepIndex."""
        traj_0 = str(uuid4())
        traj_1 = str(uuid4())
        agent_dir, _ = self._make_agent(harness='agy', native_id=traj_0)
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='agy')

        adapter.queue(
            traj_0,
            NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='step-0', kind='prompt', source='person'),
                    NormalizedTurnMeta(id='step-2', kind='prompt', source='person'),
                ),
                rows=(
                    NormalizedRowRecord(native_row=f'{traj_0}:step-0', turn_id='step-0', entries=(_prompt_entry('hi', ref='step-0'),)),
                    NormalizedRowRecord(native_row=f'{traj_0}:step-1', turn_id='step-0', entries=(_text_entry('hello', ref='step-1'),)),
                    NormalizedRowRecord(native_row=f'{traj_0}:step-2', turn_id='step-2', entries=(_prompt_entry('oops', ref='step-2'),)),
                ),
                state={'trajectory_id': traj_0, 'last_step_idx': 2},
            ),
            # Same session native_id, internal trajectory_id rotated after /rewind with keepIndex=1.
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=traj_0, cut_after_row=f'{traj_0}:step-1', cut_by_row=traj_1),),
                turns=(NormalizedTurnMeta(id='step-2-new', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row=f'{traj_1}:step-2', native_id=traj_1, turn_id='step-2-new',
                                        entries=(_prompt_entry('fixed', ref='step-2'),)),
                ),
                state={'trajectory_id': traj_1, 'last_step_idx': 2},
            ),
        )
        with patch('multiverse.harnesses.load', return_value=adapter):
            p1 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p1.transcript.turns], ['step-0', 'step-2'])
            p2 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p2.transcript.turns], ['step-0', 'step-2-new'])
            self.assertEqual(p2.transcript.turns[1].entries[0].body.parts[0].text, 'fixed')

    def test_conversations_copy_fresh_generation_cleanup_and_written_prefix_rewind(self):
        """Fresh sessions start new subfolders (earlier stays readable by generation), copies share one store without re-normalizing, unrecorded cleanup never rewinds, and written prefixes skip re-normalization while supporting rewinds into the written prefix."""
        sess_1 = str(uuid4())
        sess_copy = str(uuid4())
        sess_fresh = str(uuid4())
        sess_written = str(uuid4())
        agent_dir, _ = self._make_agent(harness='claude', native_id=sess_1)
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')

        adapter.queue(
            sess_1,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='u1', turn_id='t1', entries=(_prompt_entry('hello', ref='u1'),)),
                    NormalizedRowRecord(native_row='u2', turn_id='t1', entries=(_text_entry('world', ref='u2'),)),
                ),
                state={'cursor': 'u2'},
            ),
            # Unrecorded cleanup: adapter reports unresolved=True with no rewind -> stored entries stay intact!
            NormalizeIncrementalResult(unresolved=True, state={'cursor': 'u2'}),
        )
        # Copied session (e.g. /branch) shares uuids u1, u2 and adds u3 without re-normalizing u1/u2.
        adapter.queue(
            sess_copy,
            NormalizeIncrementalResult(
                matched_rows=('u1', 'u2'),
                matched_row_turns={'u1': 't1', 'u2': 't1'},
                turns=(NormalizedTurnMeta(id='t2', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='u3', turn_id='t2', entries=(_prompt_entry('branched', ref='u3'),)),),
                state={'cursor': 'u3'},
            ),
        )
        # Fresh conversation (/clear) starts a separate subfolder.
        adapter.queue(
            sess_fresh,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='tf1', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='uf1', turn_id='tf1', entries=(_prompt_entry('cleared', ref='uf1'),)),),
                state={'cursor': 'uf1'},
            ),
        )
        # Written Codex session continues the first conversation; written prefix is skipped, new row joins last written turn, then a rewind cuts into the written prefix!
        adapter.queue(
            sess_written,
            NormalizeIncrementalResult(
                rows=(
                    NormalizedRowRecord(native_row=f'{sess_written}:3', turn_id=f'{sess_written}:2',
                                        entries=(_text_entry('after-move', ref=f'{sess_written}:3'),)),
                ),
                state={'ord': 3},
            ),
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=sess_written, cut_after_row=f'{sess_written}:1',
                                          cut_by_row='rew-written'),),
                state={'ord': 3},
            ),
        )

        with patch('multiverse.harnesses.load', return_value=adapter):
            p1 = normalization.read_normalized(self.root, agent_dir)
            gen_1 = p1.generation
            # Unresolved cleanup keeps stored entries.
            p1_clean = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p1_clean.transcript.turns[0].entries], ['u1', 'u2'])

            # Copied conversation matches u1/u2 and continues the SAME stored transcript.
            props = read_json(agent_dir / 'properties.json')
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': sess_copy})
            p_copy = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p_copy.transcript.turns], ['t1', 't2'])
            self.assertIn('u1', adapter.seen_requests[-1].known_rows)

            # Record a written session continuing the same stored conversation.
            write_res = NormalizeWriteResult(
                native_id=sess_written,
                files=(NormalizedFile(path=f'sessions/{sess_written}.jsonl', content=b'{}\n'),),
                written=NormalizedWriteBoundary(
                    through=f'{sess_written}:2',
                    rows=(
                        WrittenRowLink(native_row=f'{sess_written}:1', turn_index=0, entry_index=0),
                        WrittenRowLink(native_row=f'{sess_written}:2', turn_index=1, entry_index=0),
                    ),
                    state={'ord': 2},
                ),
            )
            conv_written = normalized_store.record_written_session(
                agent_dir,
                source_harness='claude',
                source_native_id=sess_copy,
                target_harness='claude',
                write_result=write_res,
            )
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': sess_written})
            p_w1 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(adapter.seen_requests[-1].written_through, f'{sess_written}:2')
            self.assertEqual(adapter.seen_requests[-1].state, {'ord': 2})
            # Row appended to turn_id=sess_written:2 was mapped back to original stored turn t2!
            self.assertEqual([t.id for t in p_w1.transcript.turns], ['t1', 't2'])
            self.assertEqual([e.ref for e in p_w1.transcript.turns[1].entries], ['u3', f'{sess_written}:3'])

            # Rewind into the written prefix (cut_after_row=sess_written:1 -> original entry u1) abandons u2, u3 and after-move!
            p_w2 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p_w2.transcript.turns], ['t1'])
            self.assertEqual([e.ref for e in p_w2.transcript.turns[0].entries], ['u1'])

            # Fresh conversation via rebind (/clear) creates a second subfolder; earlier generation stays readable even after native session is gone!
            gen_before_clear = p_w2.generation
            agents.rebind_session(self.root, agent_dir.name, sess_written, sess_fresh, 'clear', 'launch-1',
                                  home=props['native_session_home'])
            p_fresh = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p_fresh.transcript.turns], ['tf1'])
            adapter.unavailable_ids.add(sess_written)
            p_old = normalization.read_normalized(self.root, agent_dir, generation=gen_before_clear)
            self.assertEqual([t.id for t in p_old.transcript.turns], ['t1'])
            # A cursor from the previous generation raises Changed('replaced').
            with self.assertRaises(transcripts.Changed) as replaced:
                normalization.read_normalized(self.root, agent_dir, after=p_w2.next)
            self.assertEqual(replaced.exception.reason, 'replaced')

        reg = read_json(agent_dir / normalized_store.STORE_DIR / 'conversations.json')
        self.assertEqual(len(reg['conversations']), 2)
        self.assertEqual(reg['sessions'][f'claude:{sess_1}'], conv_written)
        self.assertEqual(reg['sessions'][f'claude:{sess_copy}'], conv_written)
        self.assertEqual(reg['sessions'][f'claude:{sess_written}'], conv_written)
        self.assertNotEqual(reg['sessions'][f'claude:{sess_fresh}'], conv_written)

    def test_crash_recovery_truncates_torn_tail_and_fails_closed_on_missing_committed_bytes(self):
        """An uncommitted torn tail appended before a crash is ignored on read and truncated before the next commit; missing committed bytes fail closed."""
        agent_dir, nid = self._make_agent(harness='claude')
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        adapter.queue(
            nid,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='u1', turn_id='t1', entries=(_prompt_entry('safe', ref='u1'),)),),
                state={'n': 1},
            ),
            NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='u2', turn_id='t1', entries=(_text_entry('after-crash', ref='u2'),)),),
                state={'n': 2},
            ),
        )
        with patch('multiverse.harnesses.load', return_value=adapter):
            p1 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p1.transcript.turns[0].entries], ['u1'])

            reg = read_json(agent_dir / normalized_store.STORE_DIR / 'conversations.json')
            conv_dir = agent_dir / normalized_store.STORE_DIR / reg['sessions'][f'claude:{nid}']
            log_path = conv_dir / 'log.jsonl'
            # Simulate a crash mid-append (uncommitted torn JSON past position.json's log_offset).
            with log_path.open('ab') as handle:
                handle.write(b'{"op":"entry","broken_torn_line')

            # Next sync recovers by truncating the torn tail and committing u2 cleanly.
            p2 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p2.transcript.turns[0].entries], ['u1', 'u2'])

            # Missing committed bytes (file shorter than committed log_offset) must fail closed.
            log_path.write_bytes(b'{}\n')
            with self.assertRaises(transcripts.Unavailable):
                normalization.read_normalized(self.root, agent_dir)

    def test_concurrent_writer_and_reader_processes_serialize_cleanly(self):
        """Concurrent OS processes syncing and reading the same agent's normalized store serialize on .store.lock without corruption or duplicate entries."""
        agent_dir, nid = self._make_agent(harness='claude')
        src_dir = str(Path(__file__).resolve().parents[1] / 'src')
        script = f"""
import sys
sys.path.insert(0, {src_dir!r})
from pathlib import Path
import multiverse.normalized_transcript as nt
from multiverse.harnesses.types import (
    NormalizeIncrementalResult, NormalizedRowRecord, NormalizedTurnMeta, SessionHandle,
)
from multiverse.runtime import normalized_store

worker_id = int(sys.argv[1])
root = Path({str(self.root)!r})
agent_dir = Path({str(agent_dir)!r})
nid = {nid!r}
session = SessionHandle(agent_id=agent_dir.name, harness='claude', workspace={str(self.work)!r},
                        native_id=nid, home={str(self.work / 'native-home')!r})

class ProcAdapter:
    name = 'claude'
    family = 'claude'
    storage_env = ()
    def normalize_incremental(self, request, *, reader=None):
        seen = (request.state or {{}}).get('seen', [])
        if worker_id in seen:
            return NormalizeIncrementalResult(state=request.state)
        row_id = f'w-{{worker_id}}'
        return NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(
                native_row=row_id,
                turn_id='t1',
                entries=(nt.Entry(body=nt.Text(parts=(nt.TextPart(text=f'from-{{worker_id}}'),)),
                                  role='assistant', ref=row_id),),
            ),),
            state={{'seen': sorted([*seen, worker_id])}},
        )

normalized_store.sync_session(root, agent_dir, ProcAdapter(), session, blocking=True)
"""
        env = {k: v for k, v in os.environ.items() if k not in ('MV2_AGENT_ID', 'MV2_LAUNCH_ID', 'MV2_UNIVERSE')}
        procs = [subprocess.Popen([sys.executable, '-c', script, str(i)], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for i in range(6)]
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, f'worker failed: {err or out}')

        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        with patch('multiverse.harnesses.load', return_value=adapter):
            page = normalization.read_normalized(self.root, agent_dir)
        refs = sorted(e.ref for e in page.transcript.turns[0].entries)
        self.assertEqual(refs, [f'w-{i}' for i in range(6)])

    def test_turn_timestamps_clear_caused_by_revert_compaction_in_context_and_scoping(self):
        """started_at/ended_at fold independently, clear unsets fields, caused_by_row auto-reverts updates/turn patches on rewind, core derives in_context from compactions, preambles stay scoped per native_id, and multi-row written entries follow their first row."""
        sess_a = str(uuid4())
        sess_b = str(uuid4())
        agent_dir, _ = self._make_agent(harness='codex', native_id=sess_a)
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='codex')

        adapter.queue(
            sess_a,
            # Batch 1: preamble + turn t1 with started_at, call A (unanswered=True), result B clearing unanswered (caused_by_row=B), zero-entry C ending turn (caused_by_row=C).
            NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='preamble', kind='preamble', source='harness'),
                    NormalizedTurnMeta(id='t1', kind='prompt', source='task_notice',
                                       started_at='2026-12-13T00:00:00Z'),
                    NormalizedTurnMeta(id='t1', ended_at='2026-12-13T00:00:05Z', end_state='error',
                                       end_reason='api_500', caused_by_row=f'{sess_a}:3'),
                ),
                rows=(
                    NormalizedRowRecord(native_row=f'{sess_a}:0', turn_id='preamble',
                                        entries=(_text_entry('ctx-a', ref=f'{sess_a}:0'),)),
                    NormalizedRowRecord(
                        native_row=f'{sess_a}:1',
                        turn_id='t1',
                        entries=(nt.Entry(
                            body=nt.ToolCall(call_id='call-a', arguments=nt.ReadFileArgs(path='x.py'),
                                             unanswered=True),
                            role='assistant',
                            ref=f'{sess_a}:1',
                        ),),
                    ),
                    NormalizedRowRecord(
                        native_row=f'{sess_a}:2',
                        turn_id='t1',
                        entries=(nt.Entry(
                            body=nt.ToolResult(call_id='call-a', tool='read_file',
                                               content=(nt.TextPart(text='data'),),
                                               detail=nt.ReadFileDetail(outcome='ok')),
                            role='harness',
                            ref=f'{sess_a}:2',
                        ),),
                    ),
                    NormalizedRowRecord(native_row=f'{sess_a}:3', turn_id='t1', entries=()),  # zero-entry turn_end
                ),
                updates=(
                    NormalizedEntryUpdate(
                        native_row=f'{sess_a}:1',
                        part_index=None,  # None counts as 0
                        caused_by_row=f'{sess_a}:2',
                        entry=nt.Entry(
                            body=nt.ToolCall(call_id='call-a', arguments=nt.ReadFileArgs(path='x.py'),
                                             unanswered=False),
                            role='assistant',
                            ref=f'{sess_a}:1',
                        ),
                    ),
                ),
                state={'ord': 3},
            ),
            # Batch 2: reply continues after API error (clear unsets error end fields without losing started_at),
            # plus a compaction entry (empty covers) that marks earlier entries/turns out of context.
            NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='t1', clear=('end_state', 'end_reason', 'ended_at')),
                    NormalizedTurnMeta(id='t2', kind='prompt', source='person', started_at='2026-12-13T00:01:00Z'),
                ),
                rows=(
                    NormalizedRowRecord(
                        native_row=f'{sess_a}:4',
                        turn_id='t2',
                        entries=(nt.Entry(body=nt.Compaction(summary='summary'), role='harness', ref=f'{sess_a}:4'),),
                    ),
                    NormalizedRowRecord(
                        native_row=f'{sess_a}:5',
                        turn_id='t2',
                        entries=(_prompt_entry('after-compact', ref=f'{sess_a}:5'),),
                    ),
                ),
                state={'ord': 5},
            ),
            # Batch 3: rewind back to sess_a:1 -> abandons compaction (restoring in_context=True!) AND
            # abandons sess_a:2 and sess_a:3, auto-reverting call-a back to unanswered=True!
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=sess_a, cut_after_row=f'{sess_a}:1', cut_by_row='rew-1'),),
                state={'ord': 5},
            ),
        )
        # Session B (copied + written continuation) has its own 'preamble', scoped separately from sess_a's 'preamble'.
        adapter.queue(
            sess_b,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='preamble', kind='preamble', source='harness'),),
                rows=(
                    NormalizedRowRecord(native_row=f'{sess_b}:10', turn_id='preamble',
                                        entries=(_text_entry('ctx-b', ref=f'{sess_b}:10'),)),
                ),
                state={'ord': 10},
            ),
            # Rewind taking off only the SECOND written row of a multi-row entry keeps the entry alive!
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=sess_b, off_rows=(f'{sess_b}:w2',), cut_by_row='rew-w2'),),
                state={'ord': 10},
            ),
        )

        with patch('multiverse.harnesses.load', return_value=adapter):
            p1 = normalization.read_normalized(self.root, agent_dir)
            t1 = p1.transcript.turns[1]
            self.assertEqual(t1.started_at, '2026-12-13T00:00:00Z')
            self.assertEqual(t1.ended_at, '2026-12-13T00:00:05Z')
            self.assertEqual(t1.end_state, 'error')
            self.assertFalse(t1.entries[0].body.unanswered)

            p2 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(p2.transcript.turns[1].started_at, '2026-12-13T00:00:00Z')
            self.assertIsNone(p2.transcript.turns[1].end_state)
            self.assertIsNone(p2.transcript.turns[1].ended_at)
            # Compaction in t2 puts preamble and t1 out of context, while t2 stays in_context!
            self.assertFalse(p2.transcript.turns[0].in_context)
            self.assertFalse(p2.transcript.turns[1].in_context)
            self.assertFalse(p2.transcript.turns[1].entries[0].in_context)
            self.assertTrue(p2.transcript.turns[2].in_context)
            self.assertTrue(p2.transcript.turns[2].entries[0].in_context)

            p3 = normalization.read_normalized(self.root, agent_dir)
            # Rewind to sess_a:1 restored in_context=True AND auto-reverted call-a to unanswered=True!
            self.assertEqual([t.id for t in p3.transcript.turns], ['preamble', 't1'])
            self.assertTrue(p3.transcript.turns[1].in_context)
            self.assertTrue(p3.transcript.turns[1].entries[0].in_context)
            self.assertTrue(p3.transcript.turns[1].entries[0].body.unanswered)
            self.assertIsNone(p3.transcript.turns[1].end_state)

            # Written continuation mapping 2 written rows (w1, w2) to the same entry (t1, entry 0).
            write_res = NormalizeWriteResult(
                native_id=sess_b,
                files=(NormalizedFile(path=f'sessions/{sess_b}.jsonl', content=b'{}\n'),),
                written=NormalizedWriteBoundary(
                    through=f'{sess_b}:w2',
                    rows=(
                        WrittenRowLink(native_row=f'{sess_b}:w1', turn_index=1, entry_index=0),
                        WrittenRowLink(native_row=f'{sess_b}:w2', turn_index=1, entry_index=0),
                    ),
                    state={'ord': 2},
                ),
            )
            normalized_store.record_written_session(
                agent_dir,
                source_harness='codex',
                source_native_id=sess_a,
                target_harness='codex',
                write_result=write_res,
            )
            props = read_json(agent_dir / 'properties.json')
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': sess_b})
            p4 = normalization.read_normalized(self.root, agent_dir)
            # sess_b's preamble is scoped separately from sess_a's preamble!
            self.assertEqual(len(p4.transcript.turns), 3)
            self.assertEqual(p4.transcript.turns[0].id, 'preamble')
            self.assertEqual(p4.transcript.turns[2].id, f'{sess_b}:preamble')

            # Dropping only w2 leaves entry 0 alive (it follows its first written row w1).
            p5 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(len(p5.transcript.turns[1].entries), 1)

    def test_adjacent_late_inserts_preserve_native_row_order_across_cuts_tips_and_written_links(self):
        """Adjacent held rows A and B late-inserted after later row X must stay ordered A then B before X, survive cuts after X, work with tip=X, and map monotonic row_seq on written links."""
        sess_a = str(uuid4())
        sess_w = str(uuid4())
        agent_dir, _ = self._make_agent(harness='codex', native_id=sess_a)
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='codex')

        call_a = nt.Entry(body=nt.ToolCall(call_id='ca', arguments=nt.RunScriptArgs(source='a')), role='assistant', ref='rA')
        call_b = nt.Entry(body=nt.ToolCall(call_id='cb', arguments=nt.RunScriptArgs(source='b')), role='assistant', ref='rB')
        adapter.queue(
            sess_a,
            # Batch 1: prompt (row 1), adjacent held rows A (row 2) and B (row 3), later rows X (row 4) and Y (row 5).
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='r0', turn_id='t1', entries=(_prompt_entry('go', ref='r0'),)),
                    NormalizedRowRecord(native_row='rA', turn_id='t1', entries=()),
                    NormalizedRowRecord(native_row='rB', turn_id='t1', entries=()),
                    NormalizedRowRecord(native_row='rX', turn_id='t1', entries=(_text_entry('x', ref='rX'),)),
                    NormalizedRowRecord(native_row='rY', turn_id='t1', entries=(_text_entry('y', ref='rY'),)),
                ),
                state={'s': 1},
            ),
            # Batch 2: late insertions for A then B (both get seq > rX/rY seqs!).
            NormalizeIncrementalResult(
                updates=(
                    NormalizedEntryUpdate(native_row='rA', part_index=0, turn_id='t1', entry=call_a),
                    NormalizedEntryUpdate(native_row='rB', part_index=0, turn_id='t1', entry=call_b),
                ),
                state={'s': 2},
            ),
            # Batch 3: cut after rX -> keeps r0, rA, rB, rX and abandons only rY!
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=sess_a, cut_after_row='rX', cut_by_row='cut-x'),),
                state={'s': 3},
            ),
        )
        # Written continuation over [r0, rA, rB, rX]: cut after written row wB abandons rX, then cut after wA abandons rB.
        adapter.queue(
            sess_w,
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=sess_w, cut_after_row='wB', cut_by_row='cut-wb'),),
                state={'w': 1},
            ),
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=sess_w, cut_after_row='wA', cut_by_row='cut-wa'),),
                state={'w': 2},
            ),
        )

        with patch('multiverse.harnesses.load', return_value=adapter):
            p1 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p1.transcript.turns[0].entries], ['r0', 'rX', 'rY'])

            # After late inserts, order is strictly native row order: r0, rA, rB, rX, rY.
            p2 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p2.transcript.turns[0].entries], ['r0', 'rA', 'rB', 'rX', 'rY'])

            # Explicit tip='rX' includes late-inserted rA and rB and excludes rY.
            p_tip = normalization.read_normalized(self.root, agent_dir, tip='rX')
            self.assertEqual([e.ref for e in p_tip.transcript.turns[0].entries], ['r0', 'rA', 'rB', 'rX'])

            # Cut after rX keeps rA and rB (their row_seq <= rX.row_seq) and abandons only rY.
            p3 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p3.transcript.turns[0].entries], ['r0', 'rA', 'rB', 'rX'])

            # Written prefix over nonmonotonic-seq entries [r0, rA, rB, rX].
            write_res = NormalizeWriteResult(
                native_id=sess_w,
                files=(NormalizedFile(path=f'sessions/{sess_w}.jsonl', content=b'{}\n'),),
                written=NormalizedWriteBoundary(
                    through='wX',
                    rows=(
                        WrittenRowLink(native_row='w0', turn_index=0, entry_index=0),
                        WrittenRowLink(native_row='wA', turn_index=0, entry_index=1),
                        WrittenRowLink(native_row='wB', turn_index=0, entry_index=2),
                        WrittenRowLink(native_row='wX', turn_index=0, entry_index=3),
                    ),
                    state={'w': 0},
                ),
            )
            normalized_store.record_written_session(
                agent_dir,
                source_harness='codex',
                source_native_id=sess_a,
                target_harness='codex',
                write_result=write_res,
            )
            props = read_json(agent_dir / 'properties.json')
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': sess_w})

            pw1 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in pw1.transcript.turns[0].entries], ['r0', 'rA', 'rB'])
            pw2 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in pw2.transcript.turns[0].entries], ['r0', 'rA'])

    def test_path_confinement_rejects_noncanonical_ids_and_symlinked_store_dirs(self):
        """Non-UUID conv_ids, non-SHA256 media_refs and symlinked conversation or media folders fail closed on both reads and writes."""
        agent_dir, nid = self._make_agent(harness='claude')
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        png = b'\x89PNG\r\n\x1a\nconfined'
        adapter.queue(
            nid,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='u1', turn_id='t1',
                                          entries=(_prompt_entry('img', ref='u1', media=png),)),),
                state={'n': 1},
            ),
        )
        with patch('multiverse.harnesses.load', return_value=adapter):
            normalization.read_normalized(self.root, agent_dir)

        norm_root = agent_dir / normalized_store.STORE_DIR
        reg_path = norm_root / 'conversations.json'
        orig_reg = read_json(reg_path)
        conv_id = orig_reg['sessions'][f'claude:{nid}']
        conv_dir = norm_root / conv_id

        # 1. Non-canonical conv_id in conversations.json fails closed.
        bad_reg = {
            'schema': normalized_store.STORE_SCHEMA,
            'sessions': {f'claude:{nid}': '../escape'},
            'conversations': {'../escape': {'created_at': '2026-12-13T00:00:00Z', 'sessions': []}},
        }
        write_json(reg_path, bad_reg)
        with patch('multiverse.harnesses.load', return_value=adapter):
            with self.assertRaises(transcripts.Unavailable):
                normalization.read_normalized(self.root, agent_dir)
        write_json(reg_path, orig_reg)

        # 2. Symlinked media directory fails closed on both reads and writes.
        outside = self.work / 'outside-dir'
        outside.mkdir()
        media_dir = conv_dir / 'media'
        saved_media = self.work / 'saved-media'
        media_dir.rename(saved_media)
        media_dir.symlink_to(outside)
        try:
            with patch('multiverse.harnesses.load', return_value=adapter):
                with self.assertRaises(transcripts.Unavailable):
                    normalization.read_normalized(self.root, agent_dir)
        finally:
            media_dir.unlink()
            saved_media.rename(media_dir)

        # 3. Symlinked conversation directory fails closed on both reads and writes.
        saved_conv = self.work / 'saved-conv'
        conv_dir.rename(saved_conv)
        conv_dir.symlink_to(outside)
        try:
            with patch('multiverse.harnesses.load', return_value=adapter):
                with self.assertRaises(transcripts.Unavailable):
                    normalization.read_normalized(self.root, agent_dir)
        finally:
            conv_dir.unlink()
            saved_conv.rename(conv_dir)

        # 4. Tampered non-SHA256 media_ref in log.jsonl fails closed.
        log_path = conv_dir / 'log.jsonl'
        pos_path = conv_dir / 'position.json'
        log_text = log_path.read_text()
        import hashlib
        real_sha = hashlib.sha256(png).hexdigest()
        tampered = log_text.replace(real_sha, '../../etc/passwd')
        log_path.write_text(tampered)
        pos = read_json(pos_path)
        pos['log_offset'] = len(tampered.encode('utf-8'))
        write_json(pos_path, pos)
        with patch('multiverse.harnesses.load', return_value=adapter):
            with self.assertRaises(transcripts.Unavailable):
                normalization.read_normalized(self.root, agent_dir)

    def test_try_sync_is_bounded_and_launch_times_never_blocks_on_fifo(self):
        """mutate_runtime try_sync processes at most one bounded batch with a deadline reader, explicit read catches up the rest, and a FIFO request.json never blocks _launch_times."""
        agent_dir, nid = self._make_agent(harness='claude')
        # Plant a FIFO under launches/ to prove _launch_times uses nonblocking regular-file reads.
        fifo_dir = agent_dir / 'launches' / 'fifo-launch'
        fifo_dir.mkdir(parents=True)
        os.mkfifo(fifo_dir / 'request.json')
        good_dir = agent_dir / 'launches' / 'good-launch'
        good_dir.mkdir(parents=True)
        write_json(good_dir / 'request.json', {'created_at': '2026-12-13T00:00:00Z'})
        self.assertEqual(normalization._launch_times(agent_dir), ('2026-12-13T00:00:00Z',))

        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        adapter.queue(
            nid,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='u1', turn_id='t1', entries=(_prompt_entry('b1', ref='u1'),)),),
                state={'b': 1},
                has_more=True,
            ),
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t2', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='u2', turn_id='t2', entries=(_prompt_entry('b2', ref='u2'),)),),
                state={'b': 2},
                has_more=True,
            ),
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t3', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='u3', turn_id='t3', entries=(_prompt_entry('b3', ref='u3'),)),),
                state={'b': 3},
                has_more=False,
            ),
        )
        with patch('multiverse.harnesses.load', return_value=adapter):
            agents.mutate_runtime(
                agent_dir, 'launch-1', lambda d: None,
                turn_batch=(self.root, nid, (TurnsStored(through='u3'),)),
            )
            # mutate_runtime never runs synchronous sync on the report path.
            self.assertEqual(len(adapter.seen_requests), 0)
            # Bounded single-slice try_sync stops after 1 batch (max_rows set) and defers the rest.
            self.assertTrue(normalized_store.try_sync(self.root, agent_dir))
            self.assertEqual(len(adapter.seen_requests), 1)
            self.assertEqual(adapter.seen_requests[0].max_rows, normalized_store._TRY_SYNC_MAX_ROWS)

            # Explicit read catches up all remaining batches completely in committed chunks.
            page = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in page.transcript.turns], ['t1', 't2', 't3'])
            self.assertEqual(len(adapter.seen_requests), 3)
            self.assertEqual(adapter.seen_requests[1].max_rows, normalized_store._READ_SYNC_BATCH_ROWS)

    def test_read_stored_hydrates_only_selected_page_turns(self):
        """Paging past earlier turns never reads unselected turns' media blobs from disk."""
        agent_dir, nid = self._make_agent(harness='claude')
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        old_png = b'\x89PNG\r\n\x1a\nold-unselected-turn-media'
        new_png = b'\x89PNG\r\n\x1a\nnew-selected-turn-media'
        adapter.queue(
            nid,
            NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='t1', kind='prompt', source='person'),
                    NormalizedTurnMeta(id='t2', kind='prompt', source='person'),
                    NormalizedTurnMeta(id='t3', kind='prompt', source='person'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='u1', turn_id='t1',
                                        entries=(_prompt_entry('old', ref='u1', media=old_png),)),
                    NormalizedRowRecord(native_row='u2', turn_id='t2',
                                        entries=(_prompt_entry('mid', ref='u2'),)),
                    NormalizedRowRecord(native_row='u3', turn_id='t3',
                                        entries=(_prompt_entry('new', ref='u3', media=new_png),)),
                ),
                state={'s': 3},
            ),
        )
        with patch('multiverse.harnesses.load', return_value=adapter):
            normalization.read_normalized(self.root, agent_dir)

            import hashlib
            old_sha = hashlib.sha256(old_png).hexdigest()
            new_sha = hashlib.sha256(new_png).hexdigest()
            opened_media: list[str] = []
            real_read = normalized_store._read_private_bytes_at

            def spy_read(dir_fd, name, **kwargs):
                if len(name) == 64:
                    opened_media.append(name)
                return real_read(dir_fd, name, **kwargs)

            with patch.object(normalized_store, '_read_private_bytes_at', side_effect=spy_read):
                page = normalization.read_normalized(self.root, agent_dir, after='t1', limit=2)
            self.assertEqual([t.id for t in page.transcript.turns], ['t2', 't3'])
            self.assertEqual(page.transcript.turns[1].entries[0].body.parts[1].data, new_png)
            self.assertNotIn(old_sha, opened_media)
            self.assertIn(new_sha, opened_media)

    def test_background_sync_yields_when_delivery_attribution_is_busy(self):
        """One agent's inbox lock must not stall the background worker's other agents."""
        from multiverse.harnesses.types import SessionHandle

        agent_dir, nid = self._make_agent(harness='claude')
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        session = SessionHandle(
            agent_id=agent_dir.name, harness='claude', workspace=str(self.work),
            native_id=nid, home=str(self.work / 'native-home'),
        )
        with lock(agent_dir / '.inbox.lock'), patch.object(normalization, '_DELIVERY_LOCK_WAIT', 0):
            with self.assertRaises(BlockingIOError):
                normalized_store.sync_session_slice(self.root, agent_dir, adapter, session, blocking=False)
        self.assertEqual(adapter.seen_requests, [])

    def test_deadline_bounds_prep_lock_wait_and_streaming_log_reads(self):
        """An expired reader aborts sync_session before prep scans, a held store lock cannot outwait the reader deadline, and _read_log_records streams bounded chunks with reader checks."""
        import fcntl
        import time
        from multiverse.harnesses.types import SessionHandle

        agent_dir, nid = self._make_agent(harness='claude')
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        adapter.queue(
            nid,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='u1', turn_id='t1', entries=(_prompt_entry('a' * 80, ref='u1'),)),
                    NormalizedRowRecord(native_row='u2', turn_id='t1', entries=(_text_entry('b' * 80, ref='u2'),)),
                ),
                state={'s': 2},
            ),
        )
        session = SessionHandle(
            agent_id=agent_dir.name, harness='claude', workspace=str(self.work),
            native_id=nid, home=str(self.work / 'native-home'),
        )

        # 1. Expired reader aborts before prep (_delivered_ids / _launch_times) or adapter call.
        expired = normalized_store._DeadlineReader(time.monotonic() - 1.0)
        with patch.object(normalization, '_delivered_ids', side_effect=AssertionError('should not scan deliveries')), \
             patch.object(normalization, '_launch_times', side_effect=AssertionError('should not scan launches')):
            with self.assertRaises(transcripts.Unavailable) as caught:
                normalized_store.sync_session(self.root, agent_dir, adapter, session, reader=expired)
            self.assertTrue(caught.exception.retry)
        self.assertEqual(adapter.seen_requests, [])

        # Populate the store cleanly.
        with patch('multiverse.harnesses.load', return_value=adapter):
            normalization.read_normalized(self.root, agent_dir)

        # 2. A held .store.lock polls nonblocking flock against reader.check() and cannot outwait the deadline.
        lock_path = agent_dir / normalized_store.STORE_DIR / '.store.lock'
        holder = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_checks = [0]

            class _LockDeadlineReader:
                def check(self):
                    lock_checks[0] += 1
                    if lock_checks[0] >= 3:
                        raise transcripts._ReadDeadline('lock deadline reached')

            started = time.monotonic()
            with patch.object(normalized_store, '_LOCK_POLL_SECONDS', 0.005):
                with self.assertRaises(transcripts.Unavailable) as caught:
                    with normalized_store._store_lock(
                        agent_dir, create=False, blocking=True, reader=_LockDeadlineReader()
                    ):
                        pass
            self.assertTrue(caught.exception.retry)
            self.assertEqual(lock_checks[0], 3)
            self.assertLess(time.monotonic() - started, 5.0)
        finally:
            fcntl.flock(holder, fcntl.LOCK_UN)
            os.close(holder)

        # 3. Streaming log reads check reader.check() between bounded chunks.
        from multiverse.runtime import normalized_index
        reg = read_json(agent_dir / normalized_store.STORE_DIR / 'conversations.json')
        conv_id = reg['sessions'][f'claude:{nid}']
        checks = [0]

        class _CountingReader:
            def check(self):
                checks[0] += 1
                if checks[0] >= 3:
                    raise transcripts._ReadDeadline('chunk budget exhausted')

        with normalized_store._store_lock(agent_dir, create=False) as store_fd, \
             normalized_store._conv_handle(store_fd, conv_id, create=False) as conv_fd:
            pos = normalized_store._load_position(conv_fd, conv_id)
            with patch.object(normalized_index, '_LOG_CHUNK_BYTES', 32):
                with self.assertRaises(transcripts.Unavailable) as caught:
                    list(normalized_index._stream_log_slice(conv_fd, 0, pos['log_offset'], reader=_CountingReader()))
            self.assertTrue(caught.exception.retry)
            self.assertGreaterEqual(checks[0], 3)

    def test_late_insert_caused_by_row_reverts_and_written_entry_keys_support_unanswered_patch(self):
        """A late-inserted held script reverts when its caused_by_row result is rewound, and record_written_session populates entry_keys so an unanswered-only patch updates the original call without overwriting or duplicating it."""
        sess_a = str(uuid4())
        sess_w = str(uuid4())
        agent_dir, _ = self._make_agent(harness='codex', native_id=sess_a)
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='codex')

        orig_call = nt.Entry(
            body=nt.ToolCall(
                call_id='call-orig',
                arguments=nt.ReadFileArgs(path='README.md'),
                unanswered=True,
                native=nt.OpaquePayload.from_json({'claude_caller': 'direct'}, format='claude-call', harness='claude'),
            ),
            role='assistant',
            ref='r-call',
        )
        script_call = nt.Entry(
            body=nt.ToolCall(call_id='call-exec', arguments=nt.RunScriptArgs(source='work()')),
            role='assistant',
            ref='r-exec',
        )
        script_res = nt.Entry(
            body=nt.ToolResult(call_id='call-exec', tool='run_script',
                               content=(nt.TextPart(text='done'),),
                               detail=nt.RunScriptDetail(outcome='completed')),
            role='harness',
            ref='r-res',
        )
        adapter.queue(
            sess_a,
            # Batch 1: unanswered original call + zero-entry held exec row.
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='r-call', turn_id='t1', entries=(orig_call,)),
                    NormalizedRowRecord(native_row='r-exec', turn_id='t1', entries=()),
                ),
                state={'s': 1},
            ),
            # Batch 2: exec result arrives (r-res), late-inserting r-exec with caused_by_row='r-res'.
            NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='r-res', turn_id='t1', entries=(script_res,)),),
                updates=(
                    NormalizedEntryUpdate(native_row='r-exec', part_index=0, turn_id='t1',
                                          entry=script_call, caused_by_row='r-res'),
                ),
                state={'s': 2},
            ),
            # Batch 3: rewind cuts after r-exec (removing r-res) -> late-inserted r-exec reverts too!
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=sess_a, cut_after_row='r-exec', cut_by_row='cut-res'),),
                state={'s': 3},
            ),
        )
        # Written continuation over [r-call]: a late answer row clears unanswered via unanswered-only patch (preserving Claude native metadata!), and rewinding that answer restores unanswered=True.
        late_answer = nt.Entry(
            body=nt.ToolResult(call_id='call-orig', tool='read_file',
                               content=(nt.TextPart(text='ok'),),
                               detail=nt.ReadFileDetail(outcome='ok')),
            role='harness',
            ref='w-ans',
        )
        adapter.queue(
            sess_w,
            NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(
                    native_row='w-ans', turn_id='w-call', entries=(late_answer,),
                    result_links={0: NormalizedResultLink(call_row='w-call', answers=True)},
                ),),
                state={'w': 1},
            ),
            NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=sess_w, cut_after_row='w-call', cut_by_row='cut-ans'),),
                state={'w': 2},
            ),
        )

        with patch('multiverse.harnesses.load', return_value=adapter):
            p1 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p1.transcript.turns[0].entries], ['r-call'])

            p2 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p2.transcript.turns[0].entries], ['r-call', 'r-exec', 'r-res'])

            # Cutting after r-exec removes r-res AND reverts r-exec because its caused_by_row (r-res) was cut!
            p3 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p3.transcript.turns[0].entries], ['r-call'])

            # Record written session mapping w-call -> orig_call (populating entry_keys).
            write_res = NormalizeWriteResult(
                native_id=sess_w,
                files=(NormalizedFile(path=f'sessions/{sess_w}.jsonl', content=b'{}\n'),),
                written=NormalizedWriteBoundary(
                    through='w-call',
                    rows=(WrittenRowLink(native_row='w-call', turn_index=0, entry_index=0),),
                    state={'w': 0},
                ),
            )
            normalized_store.record_written_session(
                agent_dir,
                source_harness='codex',
                source_native_id=sess_a,
                target_harness='codex',
                write_result=write_res,
            )
            props = read_json(agent_dir / 'properties.json')
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': sess_w})

            pw1 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in pw1.transcript.turns[0].entries], ['r-call', 'w-ans'])
            call_after = pw1.transcript.turns[0].entries[0].body
            self.assertFalse(call_after.unanswered)
            # Original cross-harness native payload was preserved untouched!
            self.assertEqual(call_after.native.to_json(), {'claude_caller': 'direct'})

            # Rewinding the late answer reverts unanswered back to True!
            pw2 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in pw2.transcript.turns[0].entries], ['r-call'])
            self.assertTrue(pw2.transcript.turns[0].entries[0].body.unanswered)

    def test_normalized_turn_cursor_recovers_across_reconstructed_turns(self):
        """Resume must include a reconstructed turn whose later rows overlap a turn-page cursor."""
        from dataclasses import replace
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        directory, native_id = self._make_agent()
        adapter = FakeIncrementalAdapter(self.work / 'native-home')
        layout = (
            ('p0', 'prompt', 'p0'), ('a0', 'response', 'p0'),
            ('p1', 'prompt', 'p1'), ('a1', 'response', 'p1'),
            ('p2', 'prompt', 'p2'), ('c2', 'command', 'c2'), ('o2', 'command_output', 'c2'),
            ('a2', 'response', 'p1'), ('p3', 'prompt', 'p3'),
        )
        facts = tuple(
            RowFact(position=str(i), ref=ref, kind='user' if label in ('prompt', 'command') else 'assistant', label=label)
            for i, (ref, label, _) in enumerate(layout)
        )
        view = TranscriptView(
            source=TranscriptSource(state='supported', home=adapter.home, format='fixture'),
            rows=facts, history=tuple(range(len(facts))), context_from=0,
            tip='p3', gap=None, history_version=0,
        )
        branches = {}
        adapter.transcript_view = lambda *args, tip=None, **kwargs: branches.get(tip, view)
        adapter.queue(native_id, NormalizeIncrementalResult(
            turns=tuple(NormalizedTurnMeta(id=ref, kind=label)
                        for ref, label, _ in layout if label in ('prompt', 'command')),
            rows=tuple(NormalizedRowRecord(
                native_row=ref, turn_id=tid,
                entries=((_prompt_entry if label == 'prompt' else _text_entry)(ref, ref=ref),),
            ) for ref, label, tid in layout),
            state={'stored': True},
        ))
        with patch('multiverse.harnesses.load', return_value=adapter):
            first = normalization.read_normalized(self.root, directory, limit=3)
            self.assertEqual([turn.id for turn in first.transcript.turns], ['p0', 'p1', 'p2'])
            command_page = normalization.read_normalized(self.root, directory, limit=4)
            self.assertEqual(command_page.transcript.turns[-1].id, 'c2')
            # The native preamble is the tail of a reconstructed turn in the stored page.
            view = replace(view, rows=facts[3:], history=(0,), tip='a1', history_version=1)
            branches['p2'] = replace(view, history=(0, 1), tip='p2')
            with self.assertRaises(transcripts.Changed) as tail:
                normalization.read_normalized(self.root, directory, after=first.next)
            self.assertEqual(tail.exception.reason, 'diverged')
            saved = transcripts._unpack(tail.exception.resume, normalized_store.NORM_CURSOR_PREFIX)
            self.assertEqual((saved['t'], saved['e']), ('p1', 'after'))
            self.assertEqual(
                normalization.read_normalized(self.root, directory, after=tail.exception.resume).transcript.turns, ())
            branches.clear()

            # Cleanup reconstructs p1 from its stored opener and the surviving a1 and a2.
            view = replace(view, rows=facts[3:], history=(0, 2, 3, 4, 5), tip='p3', history_version=2)
            for direction, expected in (('after', ['p1', 'c2', 'p3']), ('before', ['p0', 'p1', 'c2'])):
                with self.assertRaises(transcripts.Changed) as caught:
                    normalization.read_normalized(self.root, directory, **{direction: first.next})
                self.assertEqual(caught.exception.reason, 'diverged')
                self.assertIsNotNone(caught.exception.resume)
                resumed = normalization.read_normalized(self.root, directory, **{direction: caught.exception.resume})
                self.assertEqual([turn.id for turn in resumed.transcript.turns], expected)
                retained = next(turn for turn in resumed.transcript.turns if turn.id == 'p1')
                self.assertEqual([entry.ref for entry in retained.entries], ['p1', 'a1', 'a2'])

            # A late command output leaves history, but its opener still proves where to resume.
            # An older reconstructed prompt contains a row after that opener.
            view = replace(view, history=(0, 2, 4, 5), history_version=3)
            with self.assertRaises(transcripts.Changed) as lost:
                normalization.read_normalized(self.root, directory, after=command_page.next)
            self.assertEqual(lost.exception.reason, 'diverged')
            resumed = normalization.read_normalized(self.root, directory, after=lost.exception.resume)
            self.assertEqual([turn.id for turn in resumed.transcript.turns], ['p1', 'c2', 'p3'])

            # The same proof applies if cleanup removes the discarded row from native storage.
            view = replace(view, rows=(*facts[3:6], *facts[7:]), history=(0, 2, 3, 4), history_version=4)
            adapter.queue(native_id, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(off_rows=('o2',)),), state={'stored': True}))
            with self.assertRaises(transcripts.Changed) as cleaned:
                normalization.read_normalized(self.root, directory, after=command_page.next)
            self.assertEqual(cleaned.exception.reason, 'diverged')
            self.assertIsNotNone(cleaned.exception.resume)
            resumed = normalization.read_normalized(self.root, directory, after=cleaned.exception.resume)
            self.assertEqual([turn.id for turn in resumed.transcript.turns], ['p1', 'c2', 'p3'])

            # If cleanup also takes the opener, the store still knows its place.
            view = replace(view, rows=(*facts[3:5], *facts[7:]), history=(0, 2, 3), history_version=5)
            adapter.queue(native_id, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(off_rows=('c2', 'o2')),), state={'stored': True}))

            lookup, check_deadline = normalized_store._fallback_row_lookup, transcripts.ReadExecutor._check_deadline
            expired = False

            def lookup_until_opening(idx, nid, token):
                nonlocal expired
                self.assertFalse(expired, 'Recovery visited another stored row after the read deadline')
                result = lookup(idx, nid, token)
                if token == 'c2':
                    expired = True
                return result

            def check_recovery_deadline(reader):
                if expired:
                    raise transcripts._ReadDeadline('Recovery budget exhausted')
                check_deadline(reader)

            with (patch.object(normalized_store, '_fallback_row_lookup', side_effect=lookup_until_opening),
                  patch.object(transcripts.ReadExecutor, '_check_deadline', check_recovery_deadline),
                  self.assertRaisesRegex(transcripts.Retry, 'Recovery budget exhausted')):
                normalization.read_normalized(self.root, directory, after=command_page.next)

            with self.assertRaises(transcripts.Changed) as no_opener:
                normalization.read_normalized(self.root, directory, after=command_page.next)
            self.assertEqual(no_opener.exception.reason, 'diverged')
            self.assertIsNotNone(no_opener.exception.resume)
            resumed = normalization.read_normalized(self.root, directory, after=no_opener.exception.resume)
            self.assertEqual([turn.id for turn in resumed.transcript.turns], ['p1', 'p3'])

            # An earlier turn restored after the cursor was minted also needs to be read.
            view = replace(view, rows=facts, history=(0, 1, 2, 3, 5, 6, 8), history_version=6)
            adapter.queue(native_id, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(off_rows=('a2',), on_rows=('c2', 'o2')),),
                state={'stored': True},
            ))
            hidden = normalization.read_normalized(self.root, directory, limit=3)
            self.assertEqual([turn.id for turn in hidden.transcript.turns], ['p0', 'p1', 'c2'])
            view = replace(view, rows=(*facts[:5], facts[8]), history=tuple(range(6)), history_version=7)
            adapter.queue(native_id, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(off_rows=('c2', 'o2'), on_rows=('p2',)),),
                state={'stored': True},
            ))
            with self.assertRaises(transcripts.Changed) as restored:
                normalization.read_normalized(self.root, directory, after=hidden.next)
            self.assertEqual(restored.exception.reason, 'diverged')
            self.assertIsNotNone(restored.exception.resume)
            resumed = normalization.read_normalized(self.root, directory, after=restored.exception.resume)
            self.assertEqual([turn.id for turn in resumed.transcript.turns], ['p2', 'p3'])

    def test_view_backed_forward_cursor_detects_rewinds_with_vanished_turns(self):
        """A matching turn ID in a reconstructed page cannot hide a rewind of a row the page gave."""
        from dataclasses import replace
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        layouts = (
            (('old', 'prompt', 'old'), ('p', 'prompt', 'p'), ('a', 'response', 'p'),
             ('cmd', 'command', 'cmd'), ('out', 'command_output', 'cmd'),
             ('late', 'response', 'p'), ('q', 'prompt', 'q')),
            (('old', 'prompt', 'old'), ('p', 'prompt', 'p'), ('cmd', 'command', 'cmd'),
             ('q', 'prompt', 'q'), ('a', 'response', 'q'), ('r', 'prompt', 'r'),
             ('out', 'command_output', 'cmd')),
        )
        for layout, dropped, expected in zip(layouts, ('late', 'cmd'), (['p', 'cmd', 'q'], ['q', 'r'])):
            with self.subTest(dropped=dropped):
                directory, native_id = self._make_agent()
                adapter = FakeIncrementalAdapter(self.work / 'native-home')
                facts = tuple(RowFact(position=f'pos:{i}', ref=ref, kind='fixture', label=label)
                              for i, (ref, label, _) in enumerate(layout))
                old_length = len(facts) - (dropped == 'late')
                old = TranscriptView(
                    source=TranscriptSource(state='supported', home=adapter.home, format='fixture'),
                    rows=facts, history=tuple(range(old_length)), context_from=0,
                    tip=facts[old_length - 1].ref, gap=None, history_version=0,
                )
                old_tips = {fact.ref: replace(old, history=tuple(range(i + 1)), tip=fact.ref)
                            for i, fact in enumerate(facts[:old_length])}
                view = old
                adapter.transcript_view = lambda *args, tip=None, **kwargs: old_tips.get(tip, view)
                adapter.queue(native_id, NormalizeIncrementalResult(
                    turns=tuple(NormalizedTurnMeta(id=ref, kind=label)
                                for ref, label, _ in layout if label in ('prompt', 'command')),
                    rows=tuple(NormalizedRowRecord(
                        native_row=ref, turn_id=tid,
                        entries=((_prompt_entry if label == 'prompt' else _text_entry)(ref, ref=ref),),
                    ) for ref, label, tid in layout),
                    state={'stored': True},
                ))
                with patch('multiverse.harnesses.load', return_value=adapter):
                    page = normalization.read_normalized(self.root, directory, limit=3)
                    self.assertEqual([turn.id for turn in page.transcript.turns], ['old', 'p', 'cmd'])
                    if dropped == 'late':
                        partial_rows = tuple(fact for fact in facts if fact.ref not in ('old', 'cmd', 'q'))
                        view = replace(old, rows=partial_rows, history=tuple(range(len(partial_rows))))
                        partial = normalization.read_normalized(self.root, directory, limit=3)
                        self.assertEqual([turn.id for turn in partial.transcript.turns], ['old', 'p', 'cmd'])
                        partial_cursor = transcripts._unpack(partial.next, normalized_store.NORM_CURSOR_PREFIX)
                        self.assertEqual(partial_cursor['l'], ['pos:5', 'late'])
                        clean_rows = tuple(fact for fact in facts if fact.ref not in ('old', 'late'))
                        view = replace(old, rows=clean_rows, history=tuple(range(len(clean_rows))), tip='q')
                        for cursor in (page.next, partial.next):
                            kept = normalization.read_normalized(self.root, directory, after=cursor)
                            self.assertEqual([turn.id for turn in kept.transcript.turns], ['q'])
                    # Cleanup removes the first turn from the view, forcing combined cursor resolution.
                    view = replace(old, rows=facts[1:],
                                   history=tuple(i for i, fact in enumerate(facts[1:]) if fact.ref != dropped),
                                   tip=facts[-1].ref, history_version=1)
                    adapter.queue(native_id, NormalizeIncrementalResult(
                        rewinds=(NormalizedRewind(off_rows=(dropped,)),), state={'stored': True}))
                    with self.assertRaises(transcripts.Changed) as cut:
                        normalization.read_normalized(self.root, directory, after=page.next)
                    self.assertEqual(cut.exception.reason, 'diverged')
                    self.assertIsNotNone(cut.exception.resume)
                    resumed = normalization.read_normalized(self.root, directory, after=cut.exception.resume)
                    self.assertEqual([turn.id for turn in resumed.transcript.turns], expected)
                    self.assertNotIn(dropped, [entry.ref for turn in resumed.transcript.turns for entry in turn.entries])
                    if dropped == 'late':
                        with self.assertRaises(transcripts.Changed) as partial_cut:
                            normalization.read_normalized(self.root, directory, after=partial.next)
                        self.assertEqual(partial_cut.exception.reason, 'diverged')
                        self.assertIsNotNone(partial_cut.exception.resume)
                        replay = normalization.read_normalized(self.root, directory, after=partial_cut.exception.resume)
                        self.assertEqual([turn.id for turn in replay.transcript.turns], expected)

                        view = replace(view, rows=clean_rows, history=tuple(range(len(clean_rows))))
                        with self.assertRaises(transcripts.Changed) as cleaned_cut:
                            normalization.read_normalized(self.root, directory, after=page.next)
                        self.assertEqual((cleaned_cut.exception.reason, cleaned_cut.exception.resume), ('diverged', None))
                        # A missing native file must not let either cursor bypass the stored rewind check.
                        gone = transcripts.Unavailable('Native file gone', native_absent=True)
                        with (patch.object(adapter, 'normalize_incremental', side_effect=gone),
                              patch.object(adapter, 'transcript_view', side_effect=gone)):
                            for cursor in (page.next, partial.next):
                                with self.assertRaises(transcripts.Changed) as stored_cut:
                                    normalization.read_normalized(self.root, directory, after=cursor)
                                self.assertEqual((stored_cut.exception.reason, stored_cut.exception.resume),
                                                 ('diverged', None))

    def test_view_backed_history_cursors_diverged_tips_gap_summary_compaction_and_aliases(self):
        """View-backed stored reads inherit bidirectional cursors, diverged resume, tip/gap/summary, stored-order compaction in_context, sync-vs-view retry and double-rewind row_aliases."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView
        agent_dir, nid = self._make_agent(harness='claude')

        class ViewAndIncrementalAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home, family='claude')
                self.view_rows: tuple[RowFact, ...] = ()
                self.view_row_ids: tuple[str | None, ...] = ()
                self.view_history: tuple[int, ...] = ()
                self.view_context_from: int = 0
                self.view_tip: str | None = None
                self.view_gap: str | None = None
                self.view_summary: str | None = None
                self.branch_histories: dict[str, tuple[tuple[int, ...], int, str | None]] = {}

            def transcript_view(self, session, *, tip=None, reader=None):
                if tip is not None and tip in self.branch_histories:
                    hist, cfrom, used_tip = self.branch_histories[tip]
                else:
                    hist, cfrom, used_tip = self.view_history, self.view_context_from, self.view_tip
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='view-test', version='1'),
                    rows=self.view_rows,
                    history=hist,
                    context_from=cfrom,
                    tip=used_tip,
                    gap=self.view_gap,
                    summary=self.view_summary,
                    history_version=1,
                    row_ids=self.view_row_ids,
                )

        adapter = ViewAndIncrementalAdapter(self.work / 'native-home')
        comp = nt.Entry(
            body=nt.Compaction(
                trigger='harness',
                summary='S',
                kept=(_prompt_entry('p2', ref='p2'), _text_entry('a2', ref='a2')),
            ),
            role='harness',
            ref='b4',
        )
        # Rows stored in order: p1, a1, p2, a2, b4 (compaction keeping p2 & a2), p3, a3.
        # Ordinary view places kept rows (p2, a2) AFTER b4 with context_from pointing at b4 (index 2 in view_history).
        adapter.view_rows = (
            RowFact(position='pos0', ref='p1', kind='user', label='prompt'),
            RowFact(position='pos1', ref='a1', kind='assistant', label='response', ends_turn=True),
            RowFact(position='pos2', ref='p2', kind='user', label='prompt'),
            RowFact(position='pos3', ref='a2', kind='assistant', label='response', ends_turn=True),
            RowFact(position='pos4', ref='b4', kind='system', label='compaction'),
            RowFact(position='pos5', ref='p3', kind='user', label='prompt'),
            RowFact(position='pos6', ref='a3', kind='assistant', label='response', ends_turn=True),
        )
        adapter.view_row_ids = ('traj0:p1', 'traj0:a1', 'traj0:p2', 'traj0:a2', 'traj0:b4', 'traj0:p3', 'traj0:a3')
        adapter.view_history = (0, 1, 4, 2, 3, 5, 6)
        adapter.view_context_from = 2  # points to row 4 (b4) in view_history
        adapter.view_tip = 'a3'
        adapter.view_gap = 'missing-parent'
        adapter.view_summary = 'b4'
        adapter.branch_histories['a2'] = ((0, 1, 4, 2, 3), 2, 'a2')
        adapter.branch_histories['p3'] = ((0, 1, 4, 2, 3, 5), 2, 'p3')
        adapter.branch_histories['a3'] = ((0, 1, 4, 2, 3, 5, 6), 2, 'a3')

        adapter.queue(
            nid,
            NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='p1', kind='prompt', source='person'),
                    NormalizedTurnMeta(id='p2', kind='prompt', source='person'),
                    NormalizedTurnMeta(id='p3', kind='prompt', source='person'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='traj0:p1', turn_id='p1', entries=(_prompt_entry('p1', ref='p1'),)),
                    NormalizedRowRecord(native_row='traj0:a1', turn_id='p1', entries=(_text_entry('a1', ref='a1'),)),
                    NormalizedRowRecord(native_row='traj0:p2', turn_id='p2', entries=(_prompt_entry('p2', ref='p2'),)),
                    NormalizedRowRecord(native_row='traj0:a2', turn_id='p2', entries=(_text_entry('a2', ref='a2'),)),
                    NormalizedRowRecord(native_row='traj0:b4', turn_id='p2', entries=(comp,)),
                    NormalizedRowRecord(native_row='traj0:p3', turn_id='p3', entries=(_prompt_entry('p3', ref='p3'),)),
                    NormalizedRowRecord(native_row='traj0:a3', turn_id='p3', entries=(_text_entry('a3', ref='a3'),)),
                ),
                state={'v': 1},
            ),
        )

        with patch('multiverse.harnesses.load', return_value=adapter):
            whole = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(whole.transcript.tip, 'a3')
            self.assertEqual(whole.transcript.gap, 'missing-parent')
            self.assertEqual(whole.transcript.summary, 'b4')
            # Stored-order compaction: kept originals p2/a2 stay before b4 with in_context=False; b4/p3/a3 are True.
            ctx_map = [(e.ref, e.in_context) for t in whole.transcript.turns for e in t.entries]
            self.assertEqual(ctx_map, [
                ('p1', False), ('a1', False), ('p2', False), ('a2', False),
                ('b4', True), ('p3', True), ('a3', True),
            ])
            # Paging 1 turn at a time keeps b4 and equals whole read; cursors work both ways with transcript_turns.
            paged_refs = []
            cursor = None
            while True:
                p = normalization.read_normalized(self.root, agent_dir, after=cursor, limit=1)
                paged_refs.extend(e.ref for t in p.transcript.turns for e in t.entries)
                cursor = p.next
                if p.at_end:
                    break
            self.assertEqual(paged_refs, ['p1', 'a1', 'p2', 'a2', 'b4', 'p3', 'a3'])
            turns_after = transcripts.turns(self.root, agent_dir, after=cursor)
            self.assertEqual(turns_after.turns, ())

            # Unknown tip falls back to newest and reports the actual tip used.
            p_unknown = normalization.read_normalized(self.root, agent_dir, tip='no-such-row')
            self.assertEqual(p_unknown.transcript.tip, 'a3')
            # Tip on kept row a2 still includes compaction b4.
            p_kept_tip = normalization.read_normalized(self.root, agent_dir, tip='a2')
            self.assertEqual([e.ref for t in p_kept_tip.transcript.turns for e in t.entries],
                             ['p1', 'a1', 'p2', 'a2', 'b4'])

            # Rewind under cursor raises TranscriptChanged('diverged') with a resume cursor.
            adapter.view_history = (0, 1)
            adapter.view_context_from = 0
            adapter.view_tip = 'a1'
            with self.assertRaises(transcripts.Changed) as caught:
                normalization.read_normalized(self.root, agent_dir, after=whole.next)
            self.assertEqual(caught.exception.reason, 'diverged')
            self.assertIsNotNone(caught.exception.resume)

            # Antigravity-style double-rewind row_aliases resolves rotated row_ids deterministically.
            adapter.view_row_ids = ('traj2:p1', 'traj2:a1', 'traj0:p2', 'traj0:a2', 'traj0:b4', 'traj0:p3', 'traj0:a3')
            adapter.queue(
                nid,
                NormalizeIncrementalResult(
                    row_aliases=(('traj2:p1', 'traj0:p1'), ('traj2:a1', 'traj0:a1')),
                    state={'v': 2},
                ),
            )
            p_alias = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for t in p_alias.transcript.turns for e in t.entries], ['p1', 'a1'])

            # Sync-vs-view gap: a row present in view but never synced raises Retry (never drops entries silently).
            adapter.view_rows = adapter.view_rows[:2] + (RowFact(position='pos7', ref='p_unseen', kind='user', label='prompt'),)
            adapter.view_row_ids = ('traj2:p1', 'traj2:a1', 'traj2:p_unseen')
            adapter.view_history = (0, 1, 2)
            adapter.view_tip = 'p_unseen'
            with self.assertRaises(transcripts.Unavailable) as missing_err:
                normalization.read_normalized(self.root, agent_dir)
            self.assertTrue(missing_err.exception.retry)

            # A zero-entry metadata row in a preamble slice must not borrow a prompt turn's metadata.
            adapter.queue(
                nid,
                NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(cut_after_row='traj0:a1', cut_by_row='cut-meta-test'),),
                    rows=(NormalizedRowRecord(native_row='traj2:meta0', turn_id='p1', entries=()),),
                    state={'v': 3},
                ),
            )
            adapter.view_rows = (
                RowFact(position='posm', ref=None, kind='session_meta', label='meta'),
                adapter.view_rows[0],
                adapter.view_rows[1],
            )
            adapter.view_row_ids = ('traj2:meta0', 'traj2:p1', 'traj2:a1')
            adapter.view_history = (0, 1, 2)
            adapter.view_tip = 'a1'
            p_meta = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p_meta.transcript.turns], ['preamble', 'p1'])
            self.assertEqual(
                (p_meta.transcript.turns[0].kind, p_meta.transcript.turns[0].source,
                 p_meta.transcript.turns[0].source_harness, p_meta.transcript.turns[0].entries,
                 p_meta.transcript.turns[0].model, p_meta.transcript.turns[0].usage),
                ('preamble', 'harness', 'claude', (), None, None),
            )

    def test_fork_isolation_and_multi_entry_written_links(self):
        """A fork's new turns must never appear in the original session (live or by generation), and multiple WrittenRowLinks for one native_row must accumulate without overwriting."""
        sess_a = str(uuid4())
        sess_b = str(uuid4())
        sess_w = str(uuid4())
        agent_dir, _ = self._make_agent(harness='claude', native_id=sess_a)
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')

        think = nt.Entry(body=nt.Thinking(text='plan'), role='assistant', ref='th1')
        reply = _text_entry('answer', ref='a1')
        call1 = nt.Entry(body=nt.ToolCall(call_id='c1', arguments=nt.ReadFileArgs(path='a.py')), role='assistant', ref='c1')
        adapter.queue(
            sess_a,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('hi', ref='p1'),)),
                    NormalizedRowRecord(native_row='a1', turn_id='p1', entries=(think, reply, call1)),
                ),
                state={'a': 1},
            ),
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='p2', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('a-only', ref='p2'),)),),
                state={'a': 2},
            ),
        )
        adapter.queue(
            sess_b,
            NormalizeIncrementalResult(
                matched_rows=('p1', 'a1'),
                matched_row_turns={'p1': 'p1', 'a1': 'p1'},
                turns=(NormalizedTurnMeta(id='fork1', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='fork1', turn_id='fork1', entries=(_prompt_entry('b-only', ref='fork1'),)),),
                state={'b': 1},
            ),
        )

        with patch('multiverse.harnesses.load', return_value=adapter):
            p_a1 = normalization.read_normalized(self.root, agent_dir)
            gen_a = p_a1.generation
            home = read_json(agent_dir / 'properties.json')['native_session_home']
            agents.rebind_session(self.root, agent_dir.name, sess_a, sess_b, 'branch', 'launch-1', home=home)

            # Reading fork B shows shared p1 + fork1.
            p_b = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p_b.transcript.turns], ['p1', 'fork1'])

            # Reading original A by generation while in B must NEVER show fork1.
            p_gen_a = normalization.read_normalized(self.root, agent_dir, generation=gen_a)
            self.assertEqual(p_gen_a.transcript.session_id, sess_a)
            self.assertEqual([t.id for t in p_gen_a.transcript.turns], ['p1', 'p2'])

            # Multiple WrittenRowLinks sharing one native_row (e.g. Antigravity PLANNER_RESPONSE) accumulate all 3 entries.
            write_res = NormalizeWriteResult(
                native_id=sess_w,
                files=(NormalizedFile(path=f'conversations/{sess_w}.db', content=b'db'),),
                written=NormalizedWriteBoundary(
                    through='step-1',
                    rows=(
                        WrittenRowLink(native_row='step-0', turn_index=0, entry_index=0),
                        WrittenRowLink(native_row='step-1', turn_index=0, entry_index=1),
                        WrittenRowLink(native_row='step-1', turn_index=0, entry_index=2),
                        WrittenRowLink(native_row='step-1', turn_index=0, entry_index=3),
                    ),
                    state={'w': 1},
                ),
            )
            normalized_store.record_written_session(
                agent_dir,
                source_harness='claude',
                source_native_id=sess_a,
                target_harness='claude',
                write_result=write_res,
            )
            agents.rebind_session(self.root, agent_dir.name, sess_b, sess_w, 'migrate', 'launch-1', home=home)
            p_w = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p_w.transcript.turns[0].entries], ['p1', 'th1', 'a1', 'c1'])

    def test_index_confinement_log_gen_mismatch_interrupted_commit_and_lock_held_report(self):
        """A linked index.dat is refused, log_gen/unclean index mismatches rebuild cleanly from authoritative log.jsonl, position.json stays compact, and mutate_runtime never waits on the store lock."""
        import fcntl
        import time
        from multiverse.runtime import normalized_index
        agent_dir, nid = self._make_agent()
        adapter = FakeIncrementalAdapter(self.work / 'native-home')
        adapter.queue(
            nid,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='r1', turn_id='t1', entries=(_prompt_entry('one', ref='r1'),)),
                    NormalizedRowRecord(native_row='r2', turn_id='t1', entries=(_text_entry('two', ref='r2'),)),
                ),
                state={'s': 1},
            ),
        )

        with patch('multiverse.harnesses.load', return_value=adapter):
            p1 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p1.transcript.turns[0].entries], ['r1', 'r2'])

        reg = read_json(agent_dir / normalized_store.STORE_DIR / 'conversations.json')
        conv_id = reg['sessions'][f'claude:{nid}']
        conv_dir = agent_dir / normalized_store.STORE_DIR / conv_id
        pos_path = conv_dir / 'position.json'
        idx_path = conv_dir / 'index.dat'
        self.assertLess(pos_path.stat().st_size, 4096)

        # 1. Interrupted commit (clean=0 at bytes 56:60) rebuilds index.dat transparently without altering the transcript.
        orig_header = normalized_index._unpack_header(idx_path.read_bytes()[:normalized_index._HEADER_SIZE])
        self.assertIsNotNone(orig_header)
        self.assertEqual(orig_header['clean'], 1)
        dirty_hdr = normalized_index._pack_header(**{**orig_header, 'clean': 0})
        raw_idx = bytearray(idx_path.read_bytes())
        raw_idx[:normalized_index._HEADER_SIZE] = dirty_hdr
        idx_path.write_bytes(bytes(raw_idx))
        pre_check = normalized_index._unpack_header(idx_path.read_bytes()[:normalized_index._HEADER_SIZE])
        self.assertIsNotNone(pre_check)
        self.assertEqual(pre_check['clean'], 0)
        with patch('multiverse.harnesses.load', return_value=adapter):
            p2 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p2.transcript.turns[0].entries], ['r1', 'r2'])
        post_check = normalized_index._unpack_header(idx_path.read_bytes()[:normalized_index._HEADER_SIZE])
        self.assertEqual(post_check['clean'], 1)

        # 2. Different log_gen at the exact same log_offset triggers clean rebuild.
        wrong_gen_hdr = normalized_index._pack_header(**{**orig_header, 'log_gen': b'\xff' * 16})
        raw_idx = bytearray(idx_path.read_bytes())
        raw_idx[:normalized_index._HEADER_SIZE] = wrong_gen_hdr
        idx_path.write_bytes(bytes(raw_idx))
        with patch('multiverse.harnesses.load', return_value=adapter):
            p3 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p3.transcript.turns[0].entries], ['r1', 'r2'])

        # 3. Symlinked index.dat is rejected immediately by O_NOFOLLOW confinement.
        outside = self.work / 'outside.dat'
        outside.write_bytes(idx_path.read_bytes())
        idx_path.unlink()
        idx_path.symlink_to(outside)
        with patch('multiverse.harnesses.load', return_value=adapter):
            with self.assertRaises(transcripts.Unavailable) as caught:
                normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(caught.exception.state, 'error')
        idx_path.unlink()
        with patch('multiverse.harnesses.load', return_value=adapter):
            # Missing index.dat rebuilds cleanly from log.jsonl.
            p4 = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.ref for e in p4.transcript.turns[0].entries], ['r1', 'r2'])

        # 4. mutate_runtime on turn_end/TurnsStored completes without touching .store.lock even while held exclusively.
        lock_file = agent_dir / normalized_store.STORE_DIR / '.store.lock'
        holder = os.open(lock_file, os.O_RDWR)
        fcntl.flock(holder, fcntl.LOCK_EX)
        try:
            started = time.monotonic()
            with patch.object(normalized_store, '_store_lock',
                              side_effect=AssertionError('mutate_runtime must not touch .store.lock')):
                rt_after = agents.mutate_runtime(
                    agent_dir,
                    'launch-1',
                    lambda cur: {'status': 'idle'},
                    status_observed=True,
                    turn_batch=(self.root, nid, (TurnsStored(through='r2'),)),
                )
            self.assertIsNotNone(rt_after)
            self.assertLess(time.monotonic() - started, 5.0)
        finally:
            fcntl.flock(holder, fcntl.LOCK_UN)
            os.close(holder)

    def test_reviewer_edge_cases_media_shaped_args_failed_sync_copy_crash_unrelated_ids_and_empty_turn_rewind(self):
        """Media-shaped tool arguments stay untouched, failed catch-up raises instead of returning stale data, crashed multi-batch copy sync never duplicates, unrelated conversations with identical row IDs stay separate, empty declared turns abandon on rewind, waiting-in-turn is refused, and duplicate cut_by_row applies once."""
        sess_a = str(uuid4())
        sess_b = str(uuid4())
        sess_copy = str(uuid4())
        agent_dir, _ = self._make_agent(harness='claude', native_id=sess_a)
        adapter = FakeIncrementalAdapter(self.work / 'native-home', family='claude')

        # 1. Tool arguments shaped like media parts (McpCallArgs) must NOT be externalized or mutated.
        tricky_calls = (
            nt.Entry(body=nt.ToolCall(call_id='m1', arguments=nt.McpCallArgs(
                server='s', tool='t', arguments={'kind': 'file', 'data': 'hello, world!'})), role='assistant', ref='1'),
            nt.Entry(body=nt.ToolCall(call_id='m2', arguments=nt.McpCallArgs(
                server='s', tool='t', arguments={'kind': 'image', 'media_ref': 'logo'})), role='assistant', ref='2'),
            nt.Entry(body=nt.ToolCall(call_id='m3', arguments=nt.McpCallArgs(
                server='s', tool='t', arguments={'kind': 'file', 'data': 'hell'})), role='assistant', ref='3'),
        )
        adapter.queue(
            sess_a,
            NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='t1', kind='prompt', source='person'),
                    NormalizedTurnMeta(id='cmd_empty', kind='command', source='person'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='1', turn_id='t1', entries=tricky_calls),
                ),
                state={'a': 1},
            ),
        )
        with patch('multiverse.harnesses.load', return_value=adapter):
            p1 = normalization.read_normalized(self.root, agent_dir)
            got_args = [e.body.arguments.arguments for e in p1.transcript.turns[0].entries]
            self.assertEqual(got_args, [
                {'kind': 'file', 'data': 'hello, world!'},
                {'kind': 'image', 'media_ref': 'logo'},
                {'kind': 'file', 'data': 'hell'},
            ])
            self.assertEqual([t.id for t in p1.transcript.turns], ['t1', 'cmd_empty'])

            # 2. Rewind before empty declared turn abandons cmd_empty; duplicate cut_by_row applies once.
            dup_cut = NormalizedRewind(cut_after_row='1', cut_by_row='cut-once')
            adapter.queue(
                sess_a,
                NormalizeIncrementalResult(rewinds=(dup_cut,), state={'a': 2}),
                NormalizeIncrementalResult(
                    rewinds=(dup_cut,),
                    turns=(NormalizedTurnMeta(id='t2', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='4', turn_id='t2', entries=(_prompt_entry('after-cut', ref='4'),)),),
                    state={'a': 3},
                ),
            )
            p_after_cut = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p_after_cut.transcript.turns], ['t1'])
            p_after_dup = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p_after_dup.transcript.turns], ['t1', 't2'])

            # 3. Waiting on a question inside a turn (status='waiting', in_turn=True) is refused; idle waiting is served.
            rt = read_json(agent_dir / 'runtime.json')
            write_json(agent_dir / 'runtime.json', {**rt, 'status': 'waiting', 'in_turn': True})
            with self.assertRaises(transcripts.Unavailable) as wait_err:
                normalization.read_normalized(self.root, agent_dir)
            self.assertTrue(wait_err.exception.retry)
            self.assertTrue(wait_err.exception.in_turn)
            write_json(agent_dir / 'runtime.json', {**rt, 'status': 'waiting', 'in_turn': False})
            self.assertEqual(len(normalization.read_normalized(self.root, agent_dir).transcript.turns), 2)
            write_json(agent_dir / 'runtime.json', rt)

            # 4. Failed catch-up (reader error / state='error' / current conversation unavailable) raises, never returns stale data.
            def _boom(request, *, reader=None):
                raise RuntimeError('reader crashed')
            with patch.object(adapter, 'normalize_incremental', side_effect=_boom):
                with self.assertRaises(transcripts.Unavailable) as err:
                    normalization.read_normalized(self.root, agent_dir)
                self.assertEqual(err.exception.state, 'error')
                # try_sync swallows even TypeError cleanly.
                self.assertFalse(normalized_store.try_sync(self.root, agent_dir))

            # 5. Unrelated new conversation with the SAME row ID '1' (no matched_rows) starts a separate conversation!
            home = read_json(agent_dir / 'properties.json')['native_session_home']
            agents.rebind_session(self.root, agent_dir.name, sess_a, sess_b, 'clear', 'launch-1', home=home)
            adapter.queue(
                sess_b,
                NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='tb', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='1', turn_id='tb', entries=(_prompt_entry('unrelated', ref='1'),)),),
                    state={'b': 1},
                ),
            )
            p_b = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([e.body.parts[0].text for e in p_b.transcript.turns[0].entries], ['unrelated'])
            reg = read_json(agent_dir / normalized_store.STORE_DIR / 'conversations.json')
            self.assertNotEqual(reg['sessions'][f'claude:{sess_a}'], reg['sessions'][f'claude:{sess_b}'])

            # 6. Split multi-batch copy sync with an ambiguous first batch ('1',) followed by ('4',)
            #    must stay unresolved across batch 1, never guess predecessor sess_b or registry sort order,
            #    and join sess_a cleanly in BOTH UUID sort orders without duplicating entries.
            from multiverse.harnesses.types import SessionHandle
            agents.rebind_session(self.root, agent_dir.name, sess_b, sess_copy, 'branch', 'launch-1', home=home)
            adapter.queue(
                sess_copy,
                # Batch 1 only matches '1' (shared by sess_a and sess_b); batch 2 narrows to sess_a via '4'.
                NormalizeIncrementalResult(matched_rows=('1',), matched_row_turns={'1': 't1'}, state={'c': 1}, has_more=True),
                NormalizeIncrementalResult(
                    matched_rows=('4',),
                    matched_row_turns={'4': 't2'},
                    turns=(NormalizedTurnMeta(id='tc', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='c1', turn_id='tc', entries=(_prompt_entry('branched', ref='c1'),)),),
                    state={'c': 2},
                    has_more=False,
                ),
            )
            session_copy = SessionHandle.from_records(
                read_json(agent_dir / 'properties.json'), read_json(agent_dir / 'runtime.json'), agent_dir)
            # Even with max_batches=1, an ambiguous first batch holds until narrowed so sess_b is never picked.
            _, _, has_more = normalized_store.sync_session_slice(
                self.root, agent_dir, adapter, session_copy, max_batches=1)
            self.assertFalse(has_more)
            p_copy = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p_copy.transcript.turns], ['t1', 't2', 'tc'])
            self.assertEqual(len(p_copy.transcript.turns[0].entries), 3)
            self.assertEqual(len(p_copy.transcript.turns[1].entries), 1)
            self.assertEqual(len(p_copy.transcript.turns[2].entries), 1)

            # Test the reverse registry sort order too: force a new agent where conv_b sorts BEFORE conv_a.
            rev_dir, rev_a = self._make_agent()
            rev_b, rev_c, rev_ambig = str(uuid4()), str(uuid4()), str(uuid4())
            rev_home = read_json(rev_dir / 'properties.json')['native_session_home']
            real_uid = normalized_store.uid
            next_forced: list[str] = []

            def _controlled_uid() -> str:
                return next_forced.pop(0) if next_forced else real_uid()

            with patch.object(normalized_store, 'uid', side_effect=_controlled_uid):
                next_forced.append('ffffffff-ffff-4fff-8fff-ffffffffffff')
                adapter.queue(rev_a, NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),
                           NormalizedTurnMeta(id='t2', kind='prompt', source='person')),
                    rows=(NormalizedRowRecord(native_row='1', turn_id='t1', entries=(_prompt_entry('a1', ref='1'),)),
                          NormalizedRowRecord(native_row='4', turn_id='t2', entries=(_prompt_entry('a4', ref='4'),))),
                    state={'ra': 1},
                ))
                normalization.read_normalized(self.root, rev_dir)
                agents.rebind_session(self.root, rev_dir.name, rev_a, rev_b, 'clear', 'launch-1', home=rev_home)
                next_forced.append('00000000-0000-4000-8000-000000000000')
                adapter.queue(rev_b, NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='tb', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='1', turn_id='tb', entries=(_prompt_entry('b1', ref='1'),)),),
                    state={'rb': 1},
                ))
                normalization.read_normalized(self.root, rev_dir)
                rev_reg = read_json(rev_dir / normalized_store.STORE_DIR / 'conversations.json')
                self.assertEqual(rev_reg['sessions'][f'claude:{rev_a}'], 'ffffffff-ffff-4fff-8fff-ffffffffffff')
                self.assertEqual(rev_reg['sessions'][f'claude:{rev_b}'], '00000000-0000-4000-8000-000000000000')
                agents.rebind_session(self.root, rev_dir.name, rev_b, rev_c, 'branch', 'launch-1', home=rev_home)
                adapter.queue(
                    rev_c,
                    NormalizeIncrementalResult(matched_rows=('1',), matched_row_turns={'1': 't1'}, state={'rc': 1}, has_more=True),
                    NormalizeIncrementalResult(
                        matched_rows=('4',),
                        matched_row_turns={'4': 't2'},
                        turns=(NormalizedTurnMeta(id='tc', kind='prompt', source='person'),),
                        rows=(NormalizedRowRecord(native_row='c1', turn_id='tc', entries=(_prompt_entry('c1', ref='c1'),)),),
                        state={'rc': 2},
                        has_more=False,
                    ),
                )
                p_rev = normalization.read_normalized(self.root, rev_dir)
                self.assertEqual([t.id for t in p_rev.transcript.turns], ['t1', 't2', 'tc'])
                # Ambiguous-only, conflicting-batch, and cap-exhausted copy fallbacks all re-run from
                # pre-copy state with empty known_rows so omitted matched_rows are emitted rather than dropped.
                class _KnownAwareAdapter(FakeIncrementalAdapter):
                    def __init__(self, home_path, *, mode: str):
                        super().__init__(home_path)
                        self.mode = mode
                        self.calls: list[tuple[object, frozenset[str]]] = []

                    def normalize_incremental(self, request, *, reader=None):
                        self.calls.append((request.state, request.known_rows))
                        step = (request.state or {}).get('step', 0)
                        if not request.known_rows:
                            if step == 0:
                                return NormalizeIncrementalResult(
                                    turns=(NormalizedTurnMeta(id='tcopy', kind='prompt', source='person'),
                                           NormalizedTurnMeta(id=f't{self.mode}', kind='prompt', source='person')),
                                    rows=(
                                        NormalizedRowRecord(native_row='1', turn_id='tcopy', entries=(_prompt_entry('copied', ref='1'),)),
                                        NormalizedRowRecord(native_row='n1', turn_id=f't{self.mode}', entries=(_prompt_entry(self.mode, ref='n1'),)),
                                    ),
                                    state={'step': 1},
                                    has_more=False,
                                )
                            return NormalizeIncrementalResult(state=request.state)
                        if self.mode == 'ambig':
                            return NormalizeIncrementalResult(
                                matched_rows=('1',),
                                matched_row_turns={'1': 't1'},
                                turns=(NormalizedTurnMeta(id='tambig', kind='prompt', source='person'),),
                                rows=(NormalizedRowRecord(native_row='n1', turn_id='tambig', entries=(_prompt_entry('ambig', ref='n1'),)),),
                                state={'step': 1},
                                has_more=False,
                            )
                        if self.mode == 'conflict':
                            if step == 0:
                                return NormalizeIncrementalResult(matched_rows=('1',), matched_row_turns={'1': 't1'}, state={'step': 1}, has_more=True)
                            return NormalizeIncrementalResult(
                                matched_rows=('99',),  # row '99' belongs to conv_d, disjoint from {rev_a, rev_b}
                                matched_row_turns={'99': 'td'},
                                turns=(NormalizedTurnMeta(id='tconflict', kind='prompt', source='person'),),
                                rows=(NormalizedRowRecord(native_row='n1', turn_id='tconflict', entries=(_prompt_entry('conflict', ref='n1'),)),),
                                state={'step': 2},
                                has_more=False,
                            )
                        # mode == 'cap': stays ambiguous across batches until _MAX_AMBIGUOUS_COPY_BATCHES trips.
                        return NormalizeIncrementalResult(matched_rows=('1',), matched_row_turns={'1': 't1'}, state={'step': step + 1}, has_more=True)

                # Add a third unrelated conversation rev_d with row '99' for the conflicting-batch test.
                rev_d = str(uuid4())
                agents.rebind_session(self.root, rev_dir.name, rev_c, rev_d, 'clear', 'launch-1', home=rev_home)
                adapter.queue(rev_d, NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='td', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='99', turn_id='td', entries=(_prompt_entry('d99', ref='99'),)),),
                    state={'rd': 1},
                ))
                normalization.read_normalized(self.root, rev_dir)

                prev_sess = rev_d
                for mode in ('ambig', 'conflict', 'cap'):
                    nxt = str(uuid4())
                    agents.rebind_session(self.root, rev_dir.name, prev_sess, nxt, 'branch', 'launch-1', home=rev_home)
                    prev_sess = nxt
                    ka = _KnownAwareAdapter(self.work / 'native-home', mode=mode)
                    cap_ctx = (
                        patch.object(normalized_store, '_MAX_AMBIGUOUS_COPY_BATCHES', 2)
                        if mode == 'cap' else patch.object(normalized_store, '_MAX_AMBIGUOUS_COPY_BATCHES', 64)
                    )
                    with patch('multiverse.harnesses.load', return_value=ka), cap_ctx:
                        p_fresh = normalization.read_normalized(self.root, rev_dir)
                    self.assertEqual([t.id for t in p_fresh.transcript.turns], ['tcopy', f't{mode}'])
                    # Confirmed rerun started from pre-copy state=None with empty known_rows.
                    self.assertIn((None, frozenset()), ka.calls)

            # _candidate_conversations returns exact intersections regardless of dict ordering.
            self.assertEqual(normalized_store._candidate_conversations(
                ('1',), {'1': [('conv-a', sess_a), ('conv-b', sess_b)]}), {'conv-a', 'conv-b'})
            self.assertEqual(normalized_store._candidate_conversations(
                ('1', '4'), {'1': [('conv-b', sess_b), ('conv-a', sess_a)], '4': [('conv-a', sess_a)]}), {'conv-a'})

            # 7b. Stale runtime.json with dead launch PIDs does not refuse default reads forever,
            #     but unavailable process inspection (process_snapshot -> None), a foreign host
            #     (even with an old started_at before local boot), or a foreign Linux [st_dev, st_ino]
            #     PID namespace still treats the launch as unknown and refuses.
            import socket
            from multiverse.runtime import attachments, listen_proof
            rt_dead = {
                'launch_id': 'launch-1', 'state': 'running', 'status': 'working', 'in_turn': True,
                'host': socket.gethostname(),
                'pid': 99999999, 'pid_started': 'Sun Jan  1 00:00:00 2020',
                'runner_pid': 99999998, 'runner_started': 'Sun Jan  1 00:00:00 2020',
            }
            write_json(agent_dir / 'runtime.json', rt_dead)
            p_dead = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual([t.id for t in p_dead.transcript.turns], ['t1', 't2', 'tc'])

            rt_live = {
                'launch_id': 'launch-1', 'state': 'running', 'status': 'working', 'in_turn': True,
                'host': socket.gethostname(),
                'pid': os.getpid(), 'runner_pid': os.getpid(),
            }
            write_json(agent_dir / 'runtime.json', rt_live)
            with patch.object(attachments, 'process_snapshot', return_value=None):
                with self.assertRaises(transcripts.Unavailable) as unk_err:
                    normalization.read_normalized(self.root, agent_dir)
                self.assertTrue(unk_err.exception.retry)
                self.assertTrue(unk_err.exception.in_turn)

            # Foreign hostname refuses BEFORE local boot-time or PID checks.
            rt_foreign_host = {**rt_dead, 'host': 'other-host.invalid', 'started_at': '2020-01-01T00:00:00Z'}
            write_json(agent_dir / 'runtime.json', rt_foreign_host)
            with self.assertRaises(transcripts.Unavailable) as host_err:
                normalization.read_normalized(self.root, agent_dir)
            self.assertTrue(host_err.exception.retry)
            self.assertTrue(host_err.exception.in_turn)

            # Real Linux [st_dev, st_ino] PID namespace shape: mismatch refuses; exact match proves dead.
            rt_ns = {**rt_dead, 'runner_pid_namespace': [4, 902]}
            write_json(agent_dir / 'runtime.json', rt_ns)
            with patch.object(sys, 'platform', 'linux'), \
                 patch.object(listen_proof, 'pid_namespace', return_value=[4, 903]):
                with self.assertRaises(transcripts.Unavailable) as ns_err:
                    normalization.read_normalized(self.root, agent_dir)
                self.assertTrue(ns_err.exception.retry)
                self.assertTrue(ns_err.exception.in_turn)
            with patch.object(sys, 'platform', 'linux'), \
                 patch.object(listen_proof, 'pid_namespace', return_value=[4, 902]):
                p_same_ns = normalization.read_normalized(self.root, agent_dir)
                self.assertEqual([t.id for t in p_same_ns.transcript.turns], ['t1', 't2', 'tc'])
            write_json(agent_dir / 'runtime.json', rt)

            # 7. Reused turn ID (e.g. Antigravity step-2 after rewind) drops pre-cut turn metadata cleanly.
            sess_step = str(uuid4())
            agents.rebind_session(self.root, agent_dir.name, sess_copy, sess_step, 'clear', 'launch-1', home=home)
            adapter.queue(
                sess_step,
                NormalizeIncrementalResult(
                    turns=(
                        NormalizedTurnMeta(id='step-0', kind='prompt', source='person'),
                        NormalizedTurnMeta(id='step-2', kind='prompt', source='person',
                                           started_at='2026-01-01T00:00:01Z', end_state='interrupted'),
                    ),
                    rows=(
                        NormalizedRowRecord(native_row='t0:step-0', turn_id='step-0', entries=(_prompt_entry('a', ref='step-0'),)),
                        NormalizedRowRecord(native_row='t0:step-2', turn_id='step-2', entries=(_prompt_entry('old', ref='step-2'),)),
                    ),
                    state={'s': 1},
                ),
                NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(cut_after_row='t0:step-0', cut_by_row='rot1'),),
                    turns=(NormalizedTurnMeta(id='step-2', kind='prompt', source='person',
                                              started_at='2026-01-01T00:05:00Z'),),
                    rows=(NormalizedRowRecord(native_row='t1:step-2', turn_id='step-2', entries=(_prompt_entry('new', ref='step-2'),)),),
                    state={'s': 2},
                ),
            )
            normalization.read_normalized(self.root, agent_dir)
            p_reused = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(p_reused.transcript.turns[1].started_at, '2026-01-01T00:05:00Z')
            self.assertIsNone(p_reused.transcript.turns[1].end_state)

            # 8. Index deadline checks: stale grow hitting deadline raises Retry (never EBADF), and
            #    live get_all checks the reader deadline before returning entries.
            from multiverse.runtime import normalized_index
            reg2 = read_json(agent_dir / normalized_store.STORE_DIR / 'conversations.json')
            step_cid = reg2['sessions'][f'claude:{sess_step}']
            with normalized_store._store_lock(agent_dir, create=False) as sfd, \
                 normalized_store._conv_handle(sfd, step_cid, create=False) as cfd:
                pos2 = normalized_store._load_position(cfd, step_cid)
                # Live get_all with an expired reader must raise retryable deadline error.
                expired = normalized_store._DeadlineReader(0.0)
                with normalized_index.open_index(cfd, pos2['log_gen'], pos2['log_offset']) as idx_live:
                    idx_live.reader = expired
                    with self.assertRaises(transcripts.Unavailable) as exp_err:
                        idx_live.get_all(normalized_index.row_key(sess_step, 't1:step-2'))
                    self.assertTrue(exp_err.exception.retry)
                # Stale index that needs to grow + deadline firing in rebuild_index must NOT double-close fd (EBADF).
                idx_file = agent_dir / normalized_store.STORE_DIR / step_cid / 'index.dat'
                hdr = normalized_index._unpack_header(idx_file.read_bytes()[:normalized_index._HEADER_SIZE])
                stale_hdr = normalized_index._pack_header(**{**hdr, 'log_offset': 0, 'record_count': hdr['num_buckets'] * 5})
                raw = bytearray(idx_file.read_bytes())
                raw[:normalized_index._HEADER_SIZE] = stale_hdr
                idx_file.write_bytes(bytes(raw))
                with patch.object(normalized_index, 'rebuild_index', side_effect=transcripts._ReadDeadline('out of time')):
                    with self.assertRaises(transcripts.Unavailable) as grow_err:
                        normalized_index.open_index(cfd, pos2['log_gen'], pos2['log_offset'])
                    self.assertTrue(grow_err.exception.retry)
                # Restore clean index.
                normalized_index.rebuild_index(cfd, pos2['log_gen'], pos2['log_offset']).close()

    def test_view_backed_error_cleanup_paging_newest_row_race_tip_kept_and_preamble_guard(self):
        """View state='error' raises instead of falling back, vanished turns paginate with limits and before, newest view row closes sync races, compaction kept follows tip, and zero-entry preambles never borrow prompt metadata."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _ViewedAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[list[str], list[str], dict[str, list[str]]]] = {}
                self.fail_view: Exception | None = None
                self.labels: dict[str, str] = {}

            def set_view(self, nid: str, stored: list[str], history: list[str], tips=None):
                self.views[nid] = (stored, history, tips or {})

            def transcript_view(self, session, *, tip=None, reader=None):
                if self.fail_view is not None:
                    raise self.fail_view
                stored, current, tips = self.views[session.native_id]
                h = tips.get(tip, current)
                idx_map = {r: i for i, r in enumerate(stored)}
                def _label(r: str) -> str:
                    if r in self.labels:
                        return self.labels[r]
                    if r.startswith(('p', 'n')):
                        return 'prompt'
                    if r.startswith('b'):
                        return 'compaction'
                    return 'response'
                ctx_from = next((i for i, r in reversed(list(enumerate(h))) if _label(r) == 'compaction'), 0)
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='f', version='1'),
                    rows=tuple(
                        RowFact(
                            position=f'{session.native_id}-{i}', ref=r, kind='x',
                            label=_label(r), source='human' if _label(r) == 'prompt' else None,
                            at='2026-12-13T00:00:00Z', size=12, preview=r,
                        )
                        for i, r in enumerate(stored)
                    ),
                    history=tuple(idx_map[r] for r in h),
                    context_from=ctx_from,
                    tip=tip if tip in tips else h[-1],
                    gap=None,
                    summary=None,
                    history_version=1,
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

        adapter = _ViewedAdapter(self.work / 'native-home')

        # 1. View state='error' raises instead of hiding behind the store; state='unavailable' falls back.
        agent_dir, nid = self._make_agent()
        adapter.queue(nid, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('hi', ref='p1'),)),
                NormalizedRowRecord(native_row='a1', turn_id='p1', entries=(_text_entry('ok', ref='a1'),)),
            ),
            state={'s': 1},
        ))
        adapter.set_view(nid, ['p1', 'a1'], ['p1', 'a1'])
        with patch('multiverse.harnesses.load', return_value=adapter):
            self.assertEqual([e.ref for t in normalization.read_normalized(self.root, agent_dir).transcript.turns for e in t.entries], ['p1', 'a1'])
            adapter.fail_view = transcripts.Unavailable('Copies of this session disagree', state='error')
            with self.assertRaises(transcripts.Unavailable) as err_view:
                normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(err_view.exception.state, 'error')
            adapter.fail_view = transcripts.Unavailable('Native file gone', state='unavailable', native_absent=True)
            self.assertEqual([e.ref for t in normalization.read_normalized(self.root, agent_dir).transcript.turns for e in t.entries], ['p1', 'a1'])
            adapter.fail_view = None

        # 2. Compaction kept follows tip on view-backed reads (dropped at current tip, restored at pre-rewind tip).
        agent_k, nid_k = self._make_agent()
        kept_entries = (
            _prompt_entry('p2', ref='p2'), _text_entry('a2', ref='a2'),
            _prompt_entry('p3', ref='p3'), _text_entry('a3', ref='a3'),
        )
        comp = nt.Entry(body=nt.Compaction(trigger='harness', summary='S', kept=kept_entries), role='harness', ref='b4')
        adapter.queue(nid_k, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),
                   NormalizedTurnMeta(id='p2', kind='prompt', source='person'),
                   NormalizedTurnMeta(id='p3', kind='prompt', source='person')),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('p1', ref='p1'),)),
                NormalizedRowRecord(native_row='a1', turn_id='p1', entries=(_text_entry('a1', ref='a1'),)),
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('p2', ref='p2'),)),
                NormalizedRowRecord(native_row='a2', turn_id='p2', entries=(_text_entry('a2', ref='a2'),)),
                NormalizedRowRecord(native_row='p3', turn_id='p3', entries=(_prompt_entry('p3', ref='p3'),)),
                NormalizedRowRecord(native_row='a3', turn_id='p3', entries=(_text_entry('a3', ref='a3'),)),
                NormalizedRowRecord(native_row='b4', turn_id='p3', entries=(comp,)),
            ),
            state={'k': 1},
        ))
        old_hist = ['p1', 'a1', 'b4', 'p2', 'a2', 'p3', 'a3']
        adapter.set_view(nid_k, ['p1', 'a1', 'p2', 'a2', 'p3', 'a3', 'b4'], old_hist, {'a3': old_hist})
        with patch('multiverse.harnesses.load', return_value=adapter):
            normalization.read_normalized(self.root, agent_k)
            adapter.queue(nid_k, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(off_rows=('p3', 'a3'), cut_by_row='n1'),),
                turns=(NormalizedTurnMeta(id='n1', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='n1', turn_id='n1', entries=(_prompt_entry('n1', ref='n1'),)),),
                state={'k': 2},
            ))
            adapter.set_view(nid_k, ['p1', 'a1', 'p2', 'a2', 'p3', 'a3', 'b4', 'n1'],
                             ['p1', 'a1', 'b4', 'p2', 'a2', 'n1'], {'a3': old_hist})
            cur_kept = [[k.ref for k in e.body.kept] for t in normalization.read_normalized(self.root, agent_k).transcript.turns
                        for e in t.entries if e.kind == 'compaction']
            tip_kept = [[k.ref for k in e.body.kept] for t in normalization.read_normalized(self.root, agent_k, tip='a3').transcript.turns
                        for e in t.entries if e.kind == 'compaction']
            self.assertEqual(cur_kept, [['p2', 'a2']])
            self.assertEqual(tip_kept, [['p2', 'a2', 'p3', 'a3']])

        # 3. Clean-up vanished turns paginate with limit, max_bytes, after, before, and accurate remaining.
        agent_v, nid_v = self._make_agent()
        total = 40
        v_rows, v_turns, v_names = [], [], []
        for i in range(total):
            v_rows.append(NormalizedRowRecord(native_row=f'p{i}', turn_id=f'p{i}', entries=(_prompt_entry(f'msg {i}', ref=f'p{i}'),)))
            v_rows.append(NormalizedRowRecord(native_row=f'a{i}', turn_id=f'p{i}', entries=(_text_entry(f'rep {i}', ref=f'a{i}'),)))
            v_turns.append(NormalizedTurnMeta(id=f'p{i}', kind='prompt', source='person'))
            v_names.extend([f'p{i}', f'a{i}'])
        adapter.queue(nid_v, NormalizeIncrementalResult(turns=tuple(v_turns), rows=tuple(v_rows), state={'v': 1}))
        adapter.set_view(nid_v, v_names, v_names)
        with patch('multiverse.harnesses.load', return_value=adapter):
            normalization.read_normalized(self.root, agent_v, limit=1)
            # Clean-up leaves only the last 10 turns in the native view (30 vanished turns remain in store).
            left = v_names[-20:]
            adapter.set_view(nid_v, left, left)
            p1 = normalization.read_normalized(self.root, agent_v, limit=5, max_bytes=1024)
            self.assertLessEqual(len(p1.transcript.turns), 5)
            self.assertGreaterEqual(len(p1.transcript.turns), 1)
            self.assertTrue(p1.transcript.partial)
            self.assertEqual(p1.remaining, total - len(p1.transcript.turns))
            # Page forward across the vanished -> view boundary cleanly, including after=start cursor.
            start_cur = transcripts.info(self.root, agent_v).start
            p_from_start = normalization.read_normalized(self.root, agent_v, after=start_cur, limit=total)
            self.assertEqual([t.id for t in p_from_start.transcript.turns], [f'p{i}' for i in range(total)])
            collected = []
            cur = None
            while True:
                pg = normalization.read_normalized(self.root, agent_v, after=cur, limit=7)
                collected.extend(t.id for t in pg.transcript.turns)
                if pg.at_end:
                    break
                cur = pg.next
            self.assertEqual(collected, [f'p{i}' for i in range(total)])
            # Page backward from end across the view -> vanished boundary too.
            back_collected = []
            bcur = normalization.read_normalized(self.root, agent_v, limit=total).next
            while True:
                pb_all = normalization.read_normalized(self.root, agent_v, before=bcur, limit=7)
                back_collected = [t.id for t in pb_all.transcript.turns] + back_collected
                if pb_all.at_end:
                    break
                bcur = pb_all.previous
            self.assertEqual(back_collected, collected)
            # Page backward from the first turn still in the view reaches the vanished turns before it.
            pb = normalization.read_normalized(self.root, agent_v, before='p30', limit=5)
            self.assertEqual([t.id for t in pb.transcript.turns], ['p25', 'p26', 'p27', 'p28', 'p29'])
            self.assertFalse(pb.at_end)
            self.assertEqual(pb.remaining, 25)

        # 4. Newest view row outside the requested page missing from store triggers second sync / Retry.
        agent_r, nid_r = self._make_agent()
        call_entry = nt.Entry(
            body=nt.ToolCall(call_id='c1', arguments=nt.ReadFileArgs(path='x'), unanswered=True),
            role='assistant', ref='a1',
        )
        adapter.queue(nid_r, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),
                   NormalizedTurnMeta(id='p2', kind='prompt', source='person')),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('run', ref='p1'),)),
                NormalizedRowRecord(native_row='a1', turn_id='p1', entries=(call_entry,)),
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('next', ref='p2'),)),
            ),
            state={'r': 1},
        ))
        adapter.set_view(nid_r, ['p1', 'a1', 'p2', 'a5'], ['p1', 'a1', 'p2', 'a5'])
        with patch('multiverse.harnesses.load', return_value=adapter):
            with self.assertRaises(transcripts.Retry):
                normalization.read_normalized(self.root, agent_r, limit=1)

        # 5. Codex zero-entry preamble rows before Turn 1 never borrow Turn 1 prompt metadata or usage.
        agent_pre, nid_pre = self._make_agent()
        adapter.labels['ts0'] = 'meta'
        adapter.queue(nid_pre, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person', model='gpt-6',
                                      usage=nt.TokenUsage(input_tokens=100, output_tokens=20)),),
            rows=(
                NormalizedRowRecord(native_row='ts0', turn_id='p1', entries=()),
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('hello', ref='p1'),)),
                NormalizedRowRecord(native_row='a1', turn_id='p1', entries=(_text_entry('world', ref='a1'),)),
            ),
            state={'pre': 1},
        ))
        adapter.set_view(nid_pre, ['ts0', 'p1', 'a1'], ['ts0', 'p1', 'a1'])
        with patch('multiverse.harnesses.load', return_value=adapter):
            p_pre = normalization.read_normalized(self.root, agent_pre)
            self.assertEqual([t.id for t in p_pre.transcript.turns], ['preamble', 'p1'])
            self.assertEqual(
                (p_pre.transcript.turns[0].kind, p_pre.transcript.turns[0].source,
                 p_pre.transcript.turns[0].source_harness, p_pre.transcript.turns[0].entries,
                 p_pre.transcript.turns[0].model, p_pre.transcript.turns[0].usage),
                ('preamble', 'harness', 'claude', (), None, None),
            )
            self.assertEqual(p_pre.transcript.turns[1].usage.input_tokens, 100)
            # With limit=1, the first page returns the empty preamble (not an empty page with at_end=False).
            p_pre1 = normalization.read_normalized(self.root, agent_pre, limit=1)
            self.assertEqual([t.id for t in p_pre1.transcript.turns], ['preamble'])
            self.assertFalse(p_pre1.at_end)
            p_pre2 = normalization.read_normalized(self.root, agent_pre, after=p_pre1.next, limit=1)
            self.assertEqual([t.id for t in p_pre2.transcript.turns], ['p1'])
            self.assertTrue(p_pre2.at_end)

        # 6. TranscriptRowsChanged during normalize_incremental surfaces as transcripts.Retry (not generic state='error'),
        #    and harnesses.types.TranscriptUnavailable preserves reason, state, and retry without importing runtime.
        from multiverse.harnesses.types import TranscriptRowsChanged, TranscriptUnavailable
        ag_chg, nid_chg = self._make_agent()
        ad_chg = FakeIncrementalAdapter(self.work / 'native-home')
        with patch('multiverse.harnesses.load', return_value=ad_chg):
            with patch.object(ad_chg, 'normalize_incremental', side_effect=TranscriptRowsChanged()):
                with self.assertRaises(transcripts.Retry):
                    normalization.read_normalized(self.root, ag_chg)
            with patch.object(
                ad_chg, 'normalize_incremental',
                side_effect=TranscriptUnavailable('Codex forked rollout is unsupported', state='unavailable', retry=False),
            ):
                with self.assertRaises(transcripts.Unavailable) as unav_err:
                    normalization.read_normalized(self.root, ag_chg)
                self.assertEqual(
                    (str(unav_err.exception), unav_err.exception.state, unav_err.exception.retry),
                    ('Codex forked rollout is unsupported', 'unavailable', False),
                )
            with patch.object(
                ad_chg, 'normalize_incremental',
                side_effect=TranscriptUnavailable('Rollout still writing', state='unavailable', retry=True),
            ):
                with self.assertRaises(transcripts.Retry) as retry_err:
                    normalization.read_normalized(self.root, ag_chg)
                self.assertEqual(str(retry_err.exception), 'Rollout still writing')
            with patch.object(
                ad_chg, 'normalize_incremental',
                side_effect=TranscriptUnavailable('Damaged rollout header', state='error', retry=False),
            ):
                with self.assertRaises(transcripts.Unavailable) as err_err:
                    normalization.read_normalized(self.root, ag_chg)
                self.assertEqual(
                    (str(err_err.exception), err_err.exception.state, err_err.exception.retry),
                    ('Damaged rollout header', 'error', False),
                )

    def test_cross_session_rewind_inherits_surviving_compactions_and_turnless_causing_rows(self):
        """Cross-session rewind inheritance must copy surviving ancestor compactions and alias surviving turn_id=None causing rows."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _CrossRewindAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.context_from: dict[str, int] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))),
                    context_from=self.context_from.get(session.native_id, 0),
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        ag, nid_a = self._make_agent()
        nid_b = str(uuid4())
        props = read_json(ag / 'properties.json')
        ad = _CrossRewindAdapter(self.work / 'native-home')
        ad.views[nid_a] = (
            RowFact(position='0', ref='t1', kind='user', label='prompt'),
            RowFact(position='1', ref='r_end', kind='system', label='meta'),
            RowFact(position='2', ref='c1', kind='system', label='compaction'),
            RowFact(position='3', ref='t2', kind='user', label='prompt'),
            RowFact(position='4', ref='c2', kind='system', label='compaction'),
        )
        ad.context_from[nid_a] = 4
        ad.queue(nid_a, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='t1', kind='prompt', source='person', started_at='2026-12-14T00:00:00Z'),
                NormalizedTurnMeta(id='t1', ended_at='2026-12-14T00:00:05Z', end_state='finished', caused_by_row='r_end'),
                NormalizedTurnMeta(id='t2', kind='prompt', source='person', started_at='2026-12-14T00:01:00Z'),
            ),
            rows=(
                NormalizedRowRecord(native_row='t1', turn_id='t1', entries=(_prompt_entry('one', ref='t1'),)),
                NormalizedRowRecord(native_row='r_end', turn_id=None, entries=()),
                NormalizedRowRecord(native_row='c1', turn_id='t1', entries=(
                    nt.Entry(body=nt.Compaction(trigger='harness', summary='mid'), role='harness', ref='c1'),
                )),
                NormalizedRowRecord(native_row='t2', turn_id='t2', entries=(_prompt_entry('two', ref='t2'),)),
                # Post-cut compaction c2 comes AFTER cut_after_row='c1' and must NOT be inherited onto B
                # (otherwise c1 would flip to in_context=False when B's file is gone).
                NormalizedRowRecord(native_row='c2', turn_id='t2', entries=(
                    nt.Entry(body=nt.Compaction(trigger='harness', summary='after-cut'), role='harness', ref='c2'),
                )),
            ),
            state={'a': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            # Brand-new session B starts with cross-session cut_after_row='c1'.
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_b})
            ad.views[nid_b] = (
                RowFact(position='0', ref='t1', kind='user', label='prompt'),
                RowFact(position='1', ref='r_end', kind='system', label='meta'),
                RowFact(position='2', ref='c1', kind='system', label='compaction'),
                RowFact(position='3', ref='b_new', kind='user', label='prompt'),
            )
            ad.context_from[nid_b] = 2
            ad.queue(nid_b, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=nid_a, cut_after_row='c1'),),
                turns=(NormalizedTurnMeta(id='b_new', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='b_new', turn_id='b_new', entries=(_prompt_entry('branch', ref='b_new'),)),),
                state={'b': 1},
            ))
            b_view = normalization.read_normalized(self.root, ag)
            self.assertEqual([(t.id, t.ended_at, t.end_state) for t in b_view.transcript.turns],
                             [('t1', '2026-12-14T00:00:05Z', 'finished'), ('b_new', None, None)])
            ad.absent.add(nid_b)
            b_store = normalization.read_normalized(self.root, ag)
            self.assertEqual([(t.id, t.ended_at, t.end_state) for t in b_store.transcript.turns],
                             [('t1', '2026-12-14T00:00:05Z', 'finished'), ('b_new', None, None)])
            self.assertEqual([(e.ref, e.in_context) for e in b_store.transcript.turns[0].entries],
                             [('t1', False), ('c1', True)])
            self.assertTrue(b_store.transcript.turns[1].in_context)
            pos_path = next((ag / normalized_store.STORE_DIR).glob('*/position.json'))
            b_pos = read_json(pos_path)['sessions'][f'claude:{nid_b}']
            self.assertEqual([c['native_row'] for c in b_pos['compactions']], ['c1'])

        # Written parent: cross-session cut must also preserve a turnless causing row that answered a written ToolCall (k='w' src_seq).
        ag_w, nid_src = self._make_agent()
        nid_w = str(uuid4())
        nid_f = str(uuid4())
        props_w = read_json(ag_w / 'properties.json')
        ad_w = _CrossRewindAdapter(self.work / 'native-home')
        call_e = nt.Entry(body=nt.ToolCall(call_id='wc1', arguments=nt.ShellArgs(command='id'), unanswered=True), role='assistant', ref='src_tc')
        res_e = nt.Entry(body=nt.ToolResult(call_id='wc1', tool='shell', content=(nt.TextPart(text='uid'),), detail=nt.ShellDetail(state='completed', exit_code=0)), role='harness', ref='w_res')
        ad_w.views[nid_src] = (
            RowFact(position='0', ref='src_p', kind='user', label='prompt'),
            RowFact(position='1', ref='src_tc', kind='assistant', label='tool_call'),
        )
        ad_w.queue(nid_src, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='src_p', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='src_p', turn_id='src_p', entries=(_prompt_entry('go', ref='src_p'),)),
                NormalizedRowRecord(native_row='src_tc', turn_id='src_p', entries=(call_e,)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_w):
            normalization.read_normalized(self.root, ag_w)
            normalized_store.record_written_session(
                ag_w, source_harness='claude', source_native_id=nid_src, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w,
                    files=(NormalizedFile(path=f'sessions/{nid_w}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='w_tc',
                        rows=(
                            WrittenRowLink(native_row='w_p', turn_index=0, entry_index=0, turn_ref='w_p', turn_kind='prompt'),
                            WrittenRowLink(native_row='w_tc', turn_index=0, entry_index=1, turn_ref='w_p', turn_kind='prompt'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            write_json(ag_w / 'properties.json', {**props_w, 'native_session_id': nid_w})
            ad_w.views[nid_w] = (
                RowFact(position='0', ref='w_p', kind='user', label='prompt'),
                RowFact(position='1', ref='w_tc', kind='assistant', label='tool_call'),
                RowFact(position='2', ref='w_meta', kind='system', label='meta'),
                RowFact(position='3', ref='w_res', kind='tool', label='tool_result'),
            )
            call_e_ans = nt.Entry(body=nt.ToolCall(call_id='wc1', arguments=nt.ShellArgs(command='id'), unanswered=False), role='assistant', ref='src_tc')
            ad_w.queue(nid_w, NormalizeIncrementalResult(
                rows=(
                    NormalizedRowRecord(native_row='w_meta', turn_id=None, entries=()),
                    NormalizedRowRecord(native_row='w_res', turn_id='w_p', entries=(res_e,)),
                ),
                updates=(NormalizedEntryUpdate(native_row='w_tc', part_index=0, entry=call_e_ans, caused_by_row='w_meta'),),
                state={'w': 2},
            ))
            w_page = normalization.read_normalized(self.root, ag_w)
            self.assertFalse(next(e for t in w_page.transcript.turns for e in t.entries if e.kind == 'tool_call').body.unanswered)
            write_json(ag_w / 'properties.json', {**props_w, 'native_session_id': nid_f})
            ad_w.absent.add(nid_f)
            ad_w.queue(nid_f, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=nid_w, cut_after_row='w_res'),),
                turns=(NormalizedTurnMeta(id='f_p', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='f_p', turn_id='f_p', entries=(_prompt_entry('fork', ref='f_p'),)),),
                state={'f': 1},
            ))
            f_page = normalization.read_normalized(self.root, ag_w)
            self.assertFalse(next(e for t in f_page.transcript.turns for e in t.entries if e.kind == 'tool_call').body.unanswered)

    def test_large_state_rewinds_compactions_copy_rewinds_meta_tail_recovery_and_zero_entry_end_paging(self):
        """position.json stays bounded with 5 MB state / 3000-row rewinds / 3000-row compactions and refuses oversized writes; copies inherit rewinds and turn metadata without leaking post-fork updates; multi-turn batch metadata survives later rewind; index tail crash recovery restores missing entries; rewound cursor raises Changed('diverged') store-only; and trailing zero-entry row turns terminate paging."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView
        from multiverse.runtime import normalized_index

        # 1. Large adapter state (> 4 MiB), many 3000-row rewinds, and many 3000-row compactions
        #    all keep position.json tiny and readable, and _write_private_json_at refuses oversized writes.
        agent_big, nid_big = self._make_agent()
        ad_big = FakeIncrementalAdapter(self.work / 'native-home')
        big_ids = tuple(f'r-{i}' for i in range(3000))
        ad_big.queue(nid_big, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='t0', kind='prompt', source='person'),),
            rows=tuple(
                NormalizedRowRecord(native_row=r, turn_id='t0', entries=(_text_entry('x', ref=r),) if i < 2 else ())
                for i, r in enumerate(big_ids)
            ),
            state={'blob': 's' * 5_000_000},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_big):
            normalization.read_normalized(self.root, agent_big)
            # Queue 10 large 3000-row rewinds + 10 large 3000-row compactions + updated 5 MB state.
            for k in range(1, 11):
                ad_big.queue(nid_big, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(
                        off_rows=big_ids if k % 2 else (),
                        on_rows=() if k % 2 else big_ids,
                        cut_by_row=f'cut-{k}',
                    ),),
                    rows=(NormalizedRowRecord(
                        native_row=f'comp-{k}', turn_id='t0',
                        entries=(nt.Entry(body=nt.Compaction(trigger='harness', summary='S', covers=big_ids),
                                          role='harness', ref=f'comp-{k}'),),
                    ),),
                    state={'step': k, 'blob': 'y' * 5_000_000},
                ))
                normalization.read_normalized(self.root, agent_big)
            # One more read passes step=10's 5 MB state back from the state file cleanly.
            normalization.read_normalized(self.root, agent_big)
            self.assertEqual(ad_big.seen_requests[-1].state['step'], 10)
            self.assertEqual(len(ad_big.seen_requests[-1].state['blob']), 5_000_000)
            conv_dir = next((agent_big / normalized_store.STORE_DIR).glob('*/position.json')).parent
            self.assertLess((conv_dir / 'position.json').stat().st_size, 65536)
            # Only the current state file remains (superseded state files were unlinked).
            self.assertEqual(len(list(conv_dir.glob('state-*.json'))), 1)
            # Oversized metadata write is refused BEFORE touching disk.
            with normalized_store._dir_handle(conv_dir, create=False) as cfd:
                with self.assertRaises(transcripts.Unavailable) as big_err:
                    normalized_store._write_private_json_at(cfd, 'position.json', {'huge': 'a' * (5 * 1024 * 1024)})
                self.assertEqual(big_err.exception.state, 'error')
            # Existing position.json was untouched and still readable.
            self.assertEqual(len(normalization.read_normalized(self.root, agent_big).transcript.turns), 1)

        # 2. Multi-turn batch metadata survives rewind of later turns (both store-only and view-backed),
        #    and a cursor on a rewound turn raises Changed('diverged') with a valid resume when native is gone.
        agent_m, nid_m = self._make_agent()
        ad_m = FakeIncrementalAdapter(self.work / 'native-home')
        ad_m.queue(nid_m, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='t1', kind='prompt', source='person', model='big', started_at='2026-12-13T00:00:01Z'),
                NormalizedTurnMeta(id='t2', kind='prompt', source='person', model='big', started_at='2026-12-13T00:00:02Z'),
                NormalizedTurnMeta(id='t3', kind='prompt', source='person', model='big', started_at='2026-12-13T00:00:03Z'),
            ),
            rows=(
                NormalizedRowRecord(native_row='r1', turn_id='t1', entries=(_prompt_entry('p1', ref='r1'),)),
                NormalizedRowRecord(native_row='r2', turn_id='t2', entries=(_prompt_entry('p2', ref='r2'),)),
                NormalizedRowRecord(native_row='r3', turn_id='t3', entries=(_prompt_entry('p3', ref='r3'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_m):
            p_before = normalization.read_normalized(self.root, agent_m)
            cursor_on_t3 = p_before.next
            ad_m.queue(nid_m, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(cut_after_row='r2', cut_by_row='x1'),),
                state={'s': 2},
            ))
            p_after = normalization.read_normalized(self.root, agent_m)
            self.assertEqual([(t.id, t.model, t.started_at) for t in p_after.transcript.turns], [
                ('t1', 'big', '2026-12-13T00:00:01Z'),
                ('t2', 'big', '2026-12-13T00:00:02Z'),
            ])
            # Cursor on rewound t3 raises Changed('diverged') with a working resume cursor.
            with self.assertRaises(transcripts.Changed) as div_err:
                normalization.read_normalized(self.root, agent_m, after=cursor_on_t3)
            self.assertEqual(div_err.exception.reason, 'diverged')
            self.assertTrue(div_err.exception.resume)
            p_resumed = normalization.read_normalized(self.root, agent_m, after=div_err.exception.resume)
            self.assertEqual([t.id for t in p_resumed.transcript.turns], [])

        # 3. Copies inherit parent rewinds (even when reader omits cuts on copied rows) AND preserve
        #    turn details (model, started_at) on both store-only and view-backed reads without leaking
        #    post-fork updates from the original.
        class _CopyViewed(FakeIncrementalAdapter):
            view_rows = ()
            def transcript_view(self, session, *, tip=None, reader=None):
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=self.view_rows, history=tuple(range(len(self.view_rows))),
                    context_from=0, tip=self.view_rows[-1].ref, gap=None, summary=None, history_version=1,
                )
            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]
            def transcript_readable(self, session, *, reader=None):
                return True

        for cls in (FakeIncrementalAdapter, _CopyViewed):
            agent_c, nid_orig = self._make_agent()
            ad_c = cls(self.work / 'native-home')
            ad_c.queue(
                nid_orig,
                NormalizeIncrementalResult(
                    turns=(
                        NormalizedTurnMeta(id='t1', kind='prompt', source='person', model='m1', started_at='2026-12-13T00:00:01Z'),
                        NormalizedTurnMeta(id='t2', kind='prompt', source='person', model='m2', started_at='2026-12-13T00:00:02Z'),
                    ),
                    rows=(
                        NormalizedRowRecord(native_row='r1', turn_id='t1', entries=(_prompt_entry('p1', ref='r1'),)),
                        NormalizedRowRecord(native_row='r2', turn_id='t2', entries=(_prompt_entry('p2', ref='r2'),)),
                    ),
                    state={'s': 1},
                ),
                NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(cut_after_row='r1', cut_by_row='r3'),),
                    turns=(NormalizedTurnMeta(id='t3', kind='prompt', source='person', model='m3', started_at='2026-12-13T00:00:03Z'),),
                    rows=(NormalizedRowRecord(native_row='r3', turn_id='t3', entries=(_prompt_entry('p3', ref='r3'),)),),
                    state={'s': 2},
                ),
            )
            if cls is _CopyViewed:
                ad_c.view_rows = (
                    RowFact(position='p1', ref='r1', kind='user', label='prompt'),
                    RowFact(position='p3', ref='r3', kind='user', label='prompt'),
                )
            with patch('multiverse.harnesses.load', return_value=ad_c):
                normalization.read_normalized(self.root, agent_c)
                normalization.read_normalized(self.root, agent_c)
                nid_copy = str(uuid4())
                write_json(agent_c / 'properties.json', {**read_json(agent_c / 'properties.json'), 'native_session_id': nid_copy})
                # Copy matches r1, r2, r3 without re-reporting the cut (as Codex's reader does).
                ad_c.queue(nid_copy, NormalizeIncrementalResult(
                    matched_rows=('r1', 'r2', 'r3'),
                    matched_row_turns={'r1': 't1', 'r2': 't2', 'r3': 't3'},
                    turns=(NormalizedTurnMeta(id='t4', kind='prompt', source='person', model='m4', started_at='2026-12-13T00:00:04Z'),),
                    rows=(NormalizedRowRecord(native_row='r4', turn_id='t4', entries=(_prompt_entry('p4', ref='r4'),)),),
                    state={'c': 1},
                ))
                if cls is _CopyViewed:
                    ad_c.view_rows = (
                        RowFact(position='p1', ref='r1', kind='user', label='prompt'),
                        RowFact(position='p3', ref='r3', kind='user', label='prompt'),
                        RowFact(position='p4', ref='r4', kind='user', label='prompt'),
                    )
                p_copy = normalization.read_normalized(self.root, agent_c)
                self.assertEqual([(t.model, t.started_at, [e.ref for e in t.entries]) for t in p_copy.transcript.turns], [
                    ('m1', '2026-12-13T00:00:01Z', ['r1']),
                    ('m3', '2026-12-13T00:00:03Z', ['r3']),
                    ('m4', '2026-12-13T00:00:04Z', ['r4']),
                ])
                # A post-fork metadata-only patch on the original session must NOT leak into the copy.
                orig_props = {**read_json(agent_c / 'properties.json'), 'native_session_id': nid_orig}
                write_json(agent_c / 'properties.json', orig_props)
                ad_c.queue(nid_orig, NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='t1', model='source-only-after-fork'),),
                    state={'s': 3},
                ))
                if cls is _CopyViewed:
                    ad_c.view_rows = (
                        RowFact(position='p1', ref='r1', kind='user', label='prompt'),
                        RowFact(position='p3', ref='r3', kind='user', label='prompt'),
                    )
                p_orig_after = normalization.read_normalized(self.root, agent_c)
                self.assertEqual(p_orig_after.transcript.turns[0].model, 'source-only-after-fork')
                write_json(agent_c / 'properties.json', {**orig_props, 'native_session_id': nid_copy})
                if cls is _CopyViewed:
                    ad_c.view_rows = (
                        RowFact(position='p1', ref='r1', kind='user', label='prompt'),
                        RowFact(position='p3', ref='r3', kind='user', label='prompt'),
                        RowFact(position='p4', ref='r4', kind='user', label='prompt'),
                    )
                p_copy_after = normalization.read_normalized(self.root, agent_c)
                self.assertEqual(p_copy_after.transcript.turns[0].model, 'm1')

        # 4. Crash between position.json commit and index.dat commit: tail catch-up restores missing entries.
        agent_tail, nid_tail = self._make_agent()
        ad_tail = FakeIncrementalAdapter(self.work / 'native-home')
        ad_tail.queue(
            nid_tail,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='r1', turn_id='t1', entries=(_prompt_entry('one', ref='r1'),)),),
                state={'s': 1},
            ),
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t2', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='r2', turn_id='t2', entries=(_prompt_entry('two', ref='r2'),)),),
                state={'s': 2},
            ),
        )
        with patch('multiverse.harnesses.load', return_value=ad_tail):
            normalization.read_normalized(self.root, agent_tail)
            # Save index.dat from after batch 1, run batch 2 (advancing position.json), then restore old index.dat
            # to simulate a crash between _save_position and idx.append_batch.
            idx_path = next((agent_tail / normalized_store.STORE_DIR).glob('*/index.dat'))
            old_index_bytes = idx_path.read_bytes()
            normalization.read_normalized(self.root, agent_tail)
            idx_path.write_bytes(old_index_bytes)
            p_recovered = normalization.read_normalized(self.root, agent_tail)
            self.assertEqual([t.id for t in p_recovered.transcript.turns], ['t1', 't2'])

        # 5. Store-only paging terminates when the last turn has rows with no entries.
        agent_z, nid_z = self._make_agent()
        ad_z = FakeIncrementalAdapter(self.work / 'native-home')
        ad_z.queue(nid_z, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='t1', kind='prompt'), NormalizedTurnMeta(id='t2', kind='command')),
            rows=(
                NormalizedRowRecord(native_row='u1', turn_id='t1', entries=(_prompt_entry('one', ref='u1'),)),
                NormalizedRowRecord(native_row='u2', turn_id='t2', entries=()),
            ),
            state={'z': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_z):
            p_all = normalization.read_normalized(self.root, agent_z)
            self.assertTrue(p_all.at_end)
            self.assertEqual(p_all.remaining, 0)
            self.assertEqual([t.id for t in p_all.transcript.turns], ['t1'])
            # Paging 1 turn at a time also advances cleanly and terminates.
            cur, pages, seen = None, 0, []
            for _ in range(5):
                pg = normalization.read_normalized(self.root, agent_z, after=cur, limit=1)
                pages += 1
                seen.extend(t.id for t in pg.transcript.turns)
                if pg.at_end:
                    break
                cur = pg.next
            self.assertTrue(pg.at_end)
            self.assertEqual(pages, 2)
            self.assertEqual(seen, ['t1'])

        # 6. Store-only fallback (no adapter view): tip on a row kept by a compaction includes that compaction.
        agent_kt, nid_kt = self._make_agent()
        ad_kt = FakeIncrementalAdapter(self.work / 'native-home')
        kept_items = (_prompt_entry('p2', ref='p2'), _text_entry('a2', ref='a2'))
        comp_kt = nt.Entry(body=nt.Compaction(trigger='harness', summary='S', kept=kept_items), role='harness', ref='b4')
        ad_kt.queue(nid_kt, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt'), NormalizedTurnMeta(id='p2', kind='prompt')),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('p1', ref='p1'),)),
                NormalizedRowRecord(native_row='a1', turn_id='p1', entries=(_text_entry('a1', ref='a1'),)),
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('p2', ref='p2'),)),
                NormalizedRowRecord(native_row='a2', turn_id='p2', entries=(_text_entry('a2', ref='a2'),)),
                NormalizedRowRecord(native_row='b4', turn_id='p2', entries=(comp_kt,)),
            ),
            state={'kt': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_kt):
            p_kt = normalization.read_normalized(self.root, agent_kt, tip='a2')
            self.assertEqual([e.ref for t in p_kt.transcript.turns for e in t.entries], ['p1', 'a1', 'p2', 'a2', 'b4'])

    def test_store_should_fix_and_break_guards(self):
        """Zero-entry turns keep metadata after later cuts; multi-batch copies materialize each turn's details at match time when original grows mid-copy; post-copy original rewinds do not reach copies; duplicate cut_by_row does not wipe intervening turns; old state files unlink only after position.json commits and stay while shared; log-backed covers decide store-only in_context; and uncaused/unmatched source caused_by_row details stay out of copies."""
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView

        class _SimpleViewed(FakeIncrementalAdapter):
            view_rows = ()
            history = None

            def transcript_view(self, session, *, tip=None, reader=None):
                n = len(self.view_rows)
                hist = self.history if self.history is not None else tuple(range(n))
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=self.view_rows, history=hist, context_from=0,
                    tip=self.view_rows[hist[-1]].ref, gap=None, summary=None, history_version=1,
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

        # 1. Should-fix 1: a turn whose row made NO entries (r1) followed by r2, r3 in one batch
        #    keeps its model after a cut after r2 while native storage is readable.
        ag1, nid1 = self._make_agent()
        ad1 = _SimpleViewed(self.work / 'native-home')
        ad1.view_rows = (
            RowFact(position='p1', ref='r1', kind='user', label='prompt'),
            RowFact(position='p2', ref='r2', kind='user', label='prompt'),
            RowFact(position='p3', ref='r3', kind='user', label='prompt'),
        )
        ad1.queue(nid1, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='r1', kind='prompt', model='m-empty'),
                NormalizedTurnMeta(id='r2', kind='prompt', model='m-two'),
                NormalizedTurnMeta(id='r3', kind='prompt', model='m-three'),
            ),
            rows=(
                NormalizedRowRecord(native_row='r1', turn_id='r1', entries=()),
                NormalizedRowRecord(native_row='r2', turn_id='r2', entries=(_prompt_entry('two', ref='r2'),)),
                NormalizedRowRecord(native_row='r3', turn_id='r3', entries=(_prompt_entry('three', ref='r3'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad1):
            normalization.read_normalized(self.root, ag1)
            ad1.queue(nid1, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(cut_after_row='r2', cut_by_row='x-cut'),),
                state={'s': 2},
            ))
            ad1.history = (0, 1)
            p1 = normalization.read_normalized(self.root, ag1)
            self.assertEqual([(t.id, t.model) for t in p1.transcript.turns], [('r1', 'm-empty'), ('r2', 'm-two')])

        # 2. Should-fix 2 + Break 1 + Break 6:
        #    - Multi-batch copy whose original advances mid-copy still inherits later-matched turn details.
        #    - A rewind made in the original AFTER the copy must NOT reach the copy.
        #    - A source turn detail whose caused_by_row the copy does NOT have stays out of the copy.
        ag2, orig = self._make_agent()
        copy = str(uuid4())
        ad2 = FakeIncrementalAdapter(self.work / 'native-home')
        ad2.queue(orig, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='t1', kind='prompt', model='m1', started_at='2026-12-13T00:00:01Z'),
                NormalizedTurnMeta(id='t1', effort='high', caused_by_row='r_only_orig'),
            ),
            rows=(
                NormalizedRowRecord(native_row='r1', turn_id='t1', entries=(_prompt_entry('one', ref='r1'),)),
                NormalizedRowRecord(native_row='r_only_orig', turn_id='t1', entries=(_text_entry('extra', ref='r_only_orig'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            # Copy starts batch 1 matching ONLY r1 (NOT r_only_orig), with has_more=True.
            props2 = read_json(ag2 / 'properties.json')
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': copy})
            ad2.queue(copy, NormalizeIncrementalResult(matched_rows=('r1',), matched_row_turns={'r1': 't1'}, state={'c': 1}, has_more=True))
            copy_sess = SessionHandle.from_records(read_json(ag2 / 'properties.json'), read_json(ag2 / 'runtime.json'), ag2)
            normalized_store.sync_session_slice(self.root, ag2, ad2, copy_sess, max_batches=1)

            # Mid-copy: original catches up with turn t2 (r2 + model='m2', started_at) AND patches
            # already-matched t1 ('source-only-between-copy-batches').
            write_json(ag2 / 'properties.json', props2)
            ad2.queue(orig, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='t1', model='source-only-between-copy-batches'),
                    NormalizedTurnMeta(id='t2', kind='prompt', model='m2', started_at='2026-12-13T00:00:02Z'),
                ),
                rows=(NormalizedRowRecord(native_row='r2', turn_id='t2', entries=(_prompt_entry('two', ref='r2'),)),),
                state={'s': 2},
            ))
            normalization.read_normalized(self.root, ag2)

            # Copy finishes batch 2 matching r2 -> must keep t1's pre-batch-1 model='m1' (never leaking
            # the between-batch source patch), inherit t2's model='m2' and started_at, and exclude
            # t1's effort='high' (caused by r_only_orig which copy didn't match).
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': copy})
            ad2.queue(copy, NormalizeIncrementalResult(matched_rows=('r2',), matched_row_turns={'r2': 't2'}, state={'c': 2}, has_more=False))
            p_copy = normalization.read_normalized(self.root, ag2)
            self.assertEqual([(t.id, t.model, t.effort, t.started_at) for t in p_copy.transcript.turns], [
                ('t1', 'm1', None, '2026-12-13T00:00:01Z'),
                ('t2', 'm2', None, '2026-12-13T00:00:02Z'),
            ])

            # Post-copy rewind in the original cuts r2 off the original -> must NOT reach the copy!
            write_json(ag2 / 'properties.json', props2)
            ad2.queue(orig, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(cut_after_row='r1', cut_by_row='orig-post-cut'),),
                state={'s': 3},
            ))
            p_orig_cut = normalization.read_normalized(self.root, ag2)
            self.assertEqual([t.id for t in p_orig_cut.transcript.turns], ['t1'])
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': copy})
            p_copy_still = normalization.read_normalized(self.root, ag2)
            self.assertEqual([t.id for t in p_copy_still.transcript.turns], ['t1', 't2'])

        # 3. Break 2: duplicate cut_by_row reported a second time by the SAME session after intervening turns
        #    must NOT apply again and wipe out the intervening turn.
        ag3, nid3 = self._make_agent()
        ad3 = FakeIncrementalAdapter(self.work / 'native-home')
        dup_cut = NormalizedRewind(cut_after_row='r1', cut_by_row='same-cut')
        ad3.queue(
            nid3,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t1', kind='prompt'), NormalizedTurnMeta(id='t2', kind='prompt')),
                rows=(
                    NormalizedRowRecord(native_row='r1', turn_id='t1', entries=(_prompt_entry('one', ref='r1'),)),
                    NormalizedRowRecord(native_row='r2', turn_id='t2', entries=(_prompt_entry('drop', ref='r2'),)),
                ),
                state={'s': 1},
            ),
            NormalizeIncrementalResult(
                rewinds=(dup_cut,),
                turns=(NormalizedTurnMeta(id='t_keep', kind='prompt'),),
                rows=(NormalizedRowRecord(native_row='r3', turn_id='t_keep', entries=(_prompt_entry('keep', ref='r3'),)),),
                state={'s': 2},
            ),
            # Re-reporting the exact same cut_by_row in a later batch MUST be ignored, keeping t_keep!
            NormalizeIncrementalResult(rewinds=(dup_cut,), state={'s': 3}),
        )
        with patch('multiverse.harnesses.load', return_value=ad3):
            normalization.read_normalized(self.root, ag3)
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag3).transcript.turns], ['t1', 't_keep'])
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag3).transcript.turns], ['t1', 't_keep'])

        # 4. Break 3 & Break 4: state file crash ordering (old state file unlinked ONLY after position.json
        #    commits) and shared state file retention across two sessions with identical state.
        ag4, nid4a = self._make_agent()
        nid4b = str(uuid4())
        ad4 = FakeIncrementalAdapter(self.work / 'native-home')
        shared_state = {'cursor': 1, 'shared': True}
        ad4.queue(nid4a, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='t1', kind='prompt'),),
            rows=(NormalizedRowRecord(native_row='r1', turn_id='t1', entries=(_prompt_entry('one', ref='r1'),)),),
            state=shared_state,
        ))
        with patch('multiverse.harnesses.load', return_value=ad4):
            normalization.read_normalized(self.root, ag4)
            conv_dir = next((ag4 / normalized_store.STORE_DIR).glob('*/position.json')).parent
            old_state_files = list(conv_dir.glob('state-*.json'))
            self.assertEqual(len(old_state_files), 1)
            shared_file = old_state_files[0]

            # Break 3: crash during _save_position must leave old state file intact so the conversation never locks.
            ad4.queue(nid4a, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t2', kind='prompt'),),
                rows=(NormalizedRowRecord(native_row='r2', turn_id='t2', entries=(_prompt_entry('two', ref='r2'),)),),
                state={'cursor': 2, 'shared': False},
            ))
            with patch.object(normalized_store, '_save_position', side_effect=OSError('simulated crash')):
                with self.assertRaises(OSError):
                    normalization.read_normalized(self.root, ag4)
            self.assertTrue(shared_file.exists(), 'old state file was unlinked before position.json committed')
            # Conversation is still readable and resumes from shared_state.
            ad4.batches[nid4a].clear()
            p4_ok = normalization.read_normalized(self.root, ag4)
            self.assertEqual([t.id for t in p4_ok.transcript.turns], ['t1'])
            self.assertEqual(ad4.seen_requests[-1].state, shared_state)

            # Break 4: a second session in the same conversation sharing the exact same state shares the file;
            # advancing session A must NOT unlink the file while session B still references it.
            props4 = read_json(ag4 / 'properties.json')
            write_json(ag4 / 'properties.json', {**props4, 'native_session_id': nid4b})
            ad4.queue(nid4b, NormalizeIncrementalResult(matched_rows=('r1',), matched_row_turns={'r1': 't1'}, state=shared_state))
            normalization.read_normalized(self.root, ag4)
            # Advance session A to a brand-new state -> shared_file must STAY because nid4b still points to it.
            write_json(ag4 / 'properties.json', props4)
            ad4.queue(nid4a, NormalizeIncrementalResult(state={'cursor': 99}))
            normalization.read_normalized(self.root, ag4)
            self.assertTrue(shared_file.exists(), 'shared state file was unlinked while another session still used it')
            # Session B still loads its state cleanly.
            write_json(ag4 / 'properties.json', {**props4, 'native_session_id': nid4b})
            normalization.read_normalized(self.root, ag4)
            self.assertEqual(ad4.seen_requests[-1].state, shared_state)

        # 5. Break 5: compaction `covers` read back from log.jsonl (not stored inline in position.json)
        #    decides `in_context` when the native file is gone.
        ag5, nid5 = self._make_agent()
        ad5 = FakeIncrementalAdapter(self.work / 'native-home')
        comp_cov = nt.Entry(
            body=nt.Compaction(trigger='harness', summary='partial', covers=('r1',)),
            role='harness', ref='b1',
        )
        ad5.queue(nid5, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='t1', kind='prompt'), NormalizedTurnMeta(id='t2', kind='prompt')),
            rows=(
                NormalizedRowRecord(native_row='r1', turn_id='t1', entries=(_prompt_entry('covered', ref='r1'),)),
                NormalizedRowRecord(native_row='r2', turn_id='t2', entries=(_prompt_entry('uncovered', ref='r2'),)),
                NormalizedRowRecord(native_row='b1', turn_id='t2', entries=(comp_cov,)),
            ),
            state={'c': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad5):
            p5 = normalization.read_normalized(self.root, ag5)
            pos5 = read_json(next((ag5 / normalized_store.STORE_DIR).glob('*/position.json')))
            comp_meta = pos5['sessions'][f'claude:{nid5}']['compactions'][0]
            self.assertNotIn('covers', comp_meta)
            self.assertTrue(comp_meta['has_covers'])
            # r1 is covered -> out of context; r2 is NOT in covers -> stays in context; b1 is in context.
            self.assertEqual(
                [(e.ref, e.in_context) for t in p5.transcript.turns for e in t.entries],
                [('r1', False), ('r2', True), ('b1', True)],
            )

    def test_written_prefix_cuts_follow_written_step_order_and_preamble_starts_from_first_row(self):
        """Rewinds into a reordered written prefix cut by written step order (reverting dropped causes) and view-backed preambles take started_at from their first row when present."""
        def _call(ref: str, cid: str) -> nt.Entry:
            return nt.Entry(
                body=nt.ToolCall(call_id=cid, arguments=nt.ShellArgs(command=cid), unanswered=True),
                role='assistant', ref=ref, group_id='g',
            )

        def _res(ref: str, cid: str) -> nt.Entry:
            return nt.Entry(
                body=nt.ToolResult(
                    call_id=cid, tool='shell',
                    detail=nt.ShellDetail(state='completed', exit_code=0),
                    content=(nt.TextPart(text=f'out {cid}'),),
                ),
                role='harness', ref=ref,
            )

        # 1. Parallel tool results finished out of order in source (r2 before r1), written in call order
        #    (step-2=r1, step-3=r2, step-4=interrupted zero-entry, step-5=p2).
        def _make_written_parallel(cut_step: str | None, *, extra_post: bool = False):
            ag, sa = self._make_agent()
            sb = str(uuid4())
            ad = FakeIncrementalAdapter(self.work / 'native-home')
            ad.queue(sa, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='p1', kind='prompt', source='person', end_state='interrupted'),
                    NormalizedTurnMeta(id='p2', kind='prompt', source='person'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),
                    NormalizedRowRecord(native_row='c1', turn_id='p1', entries=(_call('c1', 'one'),)),
                    NormalizedRowRecord(native_row='c2', turn_id='p1', entries=(_call('c2', 'two'),)),
                    NormalizedRowRecord(native_row='r2', turn_id='p1', entries=(_res('r2', 'two'),)),
                    NormalizedRowRecord(native_row='r1', turn_id='p1', entries=(_res('r1', 'one'),)),
                    NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('more', ref='p2'),)),
                ),
                updates=(
                    NormalizedEntryUpdate(native_row='c2', unanswered=False, caused_by_row='r2'),
                    NormalizedEntryUpdate(native_row='c1', unanswered=False, caused_by_row='r1'),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad):
                normalization.read_normalized(self.root, ag)
                boundary = NormalizedWriteBoundary(
                    through='step-5',
                    rows=(
                        WrittenRowLink(native_row='step-0', turn_index=0, entry_index=0, turn_id='p1'),
                        WrittenRowLink(native_row='step-1', turn_index=0, entry_index=1, turn_id='p1'),
                        WrittenRowLink(native_row='step-1', turn_index=0, entry_index=2, turn_id='p1'),
                        WrittenRowLink(native_row='step-2', turn_index=0, entry_index=4, turn_id='p1'),  # r1 (src_rs=5)
                        WrittenRowLink(native_row='step-3', turn_index=0, entry_index=3, turn_id='p1'),  # r2 (src_rs=4)
                        WrittenRowLink(native_row='step-4', turn_index=0, entry_index=None, turn_id='p1'),
                        WrittenRowLink(native_row='step-5', turn_index=1, entry_index=0, turn_id='p2'),
                    ),
                    state={'w': 1},
                )
                normalized_store.record_written_session(
                    ag, source_harness='claude', source_native_id=sa, target_harness='claude',
                    write_result=NormalizeWriteResult(native_id=sb, files=(), written=boundary),
                )
                props = read_json(ag / 'properties.json')
                write_json(ag / 'properties.json', {**props, 'native_session_id': sb})
                if cut_step is not None:
                    rows = (
                        (NormalizedRowRecord(native_row='step-6', turn_id='p_new', entries=(_prompt_entry('after', ref='p_new'),)),)
                        if extra_post else ()
                    )
                    turns = (NormalizedTurnMeta(id='p_new', kind='prompt', source='person'),) if extra_post else ()
                    ad.queue(sb, NormalizeIncrementalResult(
                        rewinds=(NormalizedRewind(source_native_id=sb, cut_after_row=cut_step, cut_by_row=f'cut-{cut_step}'),),
                        turns=turns, rows=rows, state={'w': 2},
                    ))
                page = normalization.read_normalized(self.root, ag)
                return ag, sb, ad, page

        # Full conversation and store-only tip='step-2' both follow written_ord order (matching the written file).
        ag0, sb0, ad0, p_all = _make_written_parallel(None)
        self.assertEqual([e.ref for t in p_all.transcript.turns for e in t.entries], ['p1', 'c1', 'c2', 'r1', 'r2', 'p2'])
        with patch('multiverse.harnesses.load', return_value=ad0):
            p_tip2 = normalization.read_normalized(self.root, ag0, tip='step-2')
            self.assertEqual([e.ref for t in p_tip2.transcript.turns for e in t.entries], ['p1', 'c1', 'c2', 'r1'])

        # Cut after step-2 (r1) drops r2 + p2, reverts c2.unanswered to True, keeps c1.unanswered=False,
        # and keeps post-write step-6; a deeper second rewind to step-1 drops r1 and step-6 too.
        ag2, sb2, ad2, p_cut2 = _make_written_parallel('step-2', extra_post=True)
        entries2 = [e for t in p_cut2.transcript.turns for e in t.entries]
        self.assertEqual([e.ref for e in entries2], ['p1', 'c1', 'c2', 'r1', 'p_new'])
        by_ref2 = {e.ref: e for e in entries2}
        self.assertFalse(by_ref2['c1'].body.unanswered)
        self.assertTrue(by_ref2['c2'].body.unanswered)
        with patch('multiverse.harnesses.load', return_value=ad2):
            ad2.queue(sb2, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=sb2, cut_after_row='step-1', cut_by_row='cut-deeper'),),
                state={'w': 3},
            ))
            p_deep = normalization.read_normalized(self.root, ag2)
            self.assertEqual([e.ref for t in p_deep.transcript.turns for e in t.entries], ['p1', 'c1', 'c2'])

        # Cut after step-3 (r2) and zero-entry step-4 BOTH keep r1 (even though r1 had higher src_row_seq than r2).
        _, _, _, p_cut3 = _make_written_parallel('step-3')
        self.assertEqual([e.ref for t in p_cut3.transcript.turns for e in t.entries], ['p1', 'c1', 'c2', 'r1', 'r2'])
        _, _, _, p_cut4 = _make_written_parallel('step-4')
        self.assertEqual([e.ref for t in p_cut4.transcript.turns for e in t.entries], ['p1', 'c1', 'c2', 'r1', 'r2'])

        # 2. Result interleaved between two calls of a reply (p1, c1, r1, c2, r2 written as step-1=c1+c2, step-2=r1).
        for cut_step, expected in (('step-1', ['p1', 'c1', 'c2']), ('step-2', ['p1', 'c1', 'c2', 'r1'])):
            ag_i, sa_i = self._make_agent()
            sb_i = str(uuid4())
            ad_i = FakeIncrementalAdapter(self.work / 'native-home')
            ad_i.queue(sa_i, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),
                    NormalizedRowRecord(native_row='c1', turn_id='p1', entries=(_call('c1', 'one'),)),
                    NormalizedRowRecord(native_row='r1', turn_id='p1', entries=(_res('r1', 'one'),)),
                    NormalizedRowRecord(native_row='c2', turn_id='p1', entries=(_call('c2', 'two'),)),
                    NormalizedRowRecord(native_row='r2', turn_id='p1', entries=(_res('r2', 'two'),)),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_i):
                normalization.read_normalized(self.root, ag_i)
                boundary_i = NormalizedWriteBoundary(
                    through='step-3',
                    rows=(
                        WrittenRowLink(native_row='step-0', turn_index=0, entry_index=0, turn_id='p1'),
                        WrittenRowLink(native_row='step-1', turn_index=0, entry_index=1, turn_id='p1'),
                        WrittenRowLink(native_row='step-1', turn_index=0, entry_index=3, turn_id='p1'),
                        WrittenRowLink(native_row='step-2', turn_index=0, entry_index=2, turn_id='p1'),
                        WrittenRowLink(native_row='step-3', turn_index=0, entry_index=4, turn_id='p1'),
                    ),
                    state={'w': 1},
                )
                normalized_store.record_written_session(
                    ag_i, source_harness='claude', source_native_id=sa_i, target_harness='claude',
                    write_result=NormalizeWriteResult(native_id=sb_i, files=(), written=boundary_i),
                )
                props_i = read_json(ag_i / 'properties.json')
                write_json(ag_i / 'properties.json', {**props_i, 'native_session_id': sb_i})
                ad_i.queue(sb_i, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(source_native_id=sb_i, cut_after_row=cut_step, cut_by_row=f'c-{cut_step}'),),
                    state={'w': 2},
                ))
                p_i = normalization.read_normalized(self.root, ag_i)
                self.assertEqual([e.ref for t in p_i.transcript.turns for e in t.entries], expected)

        # 3. View-backed preamble takes started_at from its first row when recorded, and None otherwise.
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _PreambleViewAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path, rows: tuple[RowFact, ...]):
                super().__init__(home)
                self._rows = rows

            def transcript_view(self, session, *, tip=None, reader=None):
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=self._rows, history=tuple(range(len(self._rows))), context_from=0,
                    tip=self._rows[-1].ref, gap=None, summary=None, history_version=1,
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

        for pre_at in ('2026-12-13T00:00:00Z', None):
            ag_p, nid_p = self._make_agent()
            ad_p = _PreambleViewAdapter(
                self.work / 'native-home',
                (
                    RowFact(position='p0', ref='pre0', kind='system', label='context', at=pre_at),
                    RowFact(position='p1', ref='u1', kind='user', label='prompt', at='2026-12-13T00:00:05Z'),
                ),
            )
            ad_p.queue(nid_p, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='preamble', kind='preamble', source='harness'),
                    NormalizedTurnMeta(id='u1', kind='prompt', source='person'),
                ),
                rows=(
                    NormalizedRowRecord(
                        native_row='pre0', turn_id='preamble',
                        entries=(nt.Entry(body=nt.SessionContext(kind='environment', text='env'), role='harness', ref='pre0'),),
                    ),
                    NormalizedRowRecord(native_row='u1', turn_id='u1', entries=(_prompt_entry('hi', ref='u1'),)),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_p):
                pp = normalization.read_normalized(self.root, ag_p)
                self.assertEqual([(t.id, t.kind, t.started_at) for t in pp.transcript.turns], [
                    ('preamble', 'preamble', pre_at),
                    ('u1', 'prompt', '2026-12-13T00:00:05Z'),
                ])

    def test_rotated_row_aliases_hide_post_tip_causes_after_deeper_rewinds(self):
        """After deeper rewinds rotate trajectory row IDs through aliases, reading with an old tip must not treat post-tip answers or turn end facts as active."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _RotatedTipAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.rows: tuple[RowFact, ...] = ()
                self.row_ids: tuple[str, ...] = ()

            def transcript_view(self, session, *, tip=None, reader=None):
                end = len(self.rows)
                if tip is not None:
                    for idx, rf in enumerate(self.rows):
                        if rf.ref == tip:
                            end = idx + 1
                            break
                hist = tuple(range(end))
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=self.rows, row_ids=self.row_ids, history=hist, context_from=0,
                    tip=self.rows[hist[-1]].ref if hist else None, gap=None, summary=None, history_version=1,
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

        ag, nid = self._make_agent()
        ad = _RotatedTipAdapter(self.work / 'native-home')
        ad.rows = (
            RowFact(position='p0', ref='step-0', kind='user', label='prompt'),
            RowFact(position='p1', ref='step-1', kind='assistant', label='tool_call'),
            RowFact(position='p2', ref='step-2', kind='tool', label='tool_result'),
            RowFact(position='p3', ref='step-3', kind='assistant', label='message'),
        )
        ad.row_ids = ('A:step-0', 'A:step-1', 'A:step-2', 'A:step-3')
        call_e = nt.Entry(
            body=nt.ToolCall(call_id='c1', arguments=nt.ShellArgs(command='echo hi'), unanswered=True),
            role='assistant', ref='step-1',
        )
        res_e = nt.Entry(
            body=nt.ToolResult(
                call_id='c1', tool='shell',
                detail=nt.ShellDetail(state='completed', exit_code=0),
                content=(nt.TextPart(text='hi'),),
            ),
            role='harness', ref='step-2',
        )
        ad.queue(nid, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='step-0', kind='prompt', source='person', started_at='2026-12-13T00:00:00Z'),
                NormalizedTurnMeta(id='step-0', end_state='finished', ended_at='2026-12-13T00:00:03Z',
                                   caused_by_row='A:step-3'),
            ),
            rows=(
                NormalizedRowRecord(native_row='A:step-0', turn_id='step-0', entries=(_prompt_entry('go', ref='step-0'),)),
                NormalizedRowRecord(native_row='A:step-1', turn_id='step-0', entries=(call_e,)),
                NormalizedRowRecord(native_row='A:step-2', turn_id='step-0', entries=(res_e,)),
                NormalizedRowRecord(native_row='A:step-3', turn_id='step-0', entries=(_text_entry('done', ref='step-3'),)),
            ),
            updates=(NormalizedEntryUpdate(native_row='A:step-1', unanswered=False, caused_by_row='A:step-2'),),
            state={'t': 'A'},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)

            # Deeper rewinds fold parent references twice: A -> B -> C. View now reports C:step-0..3.
            ad.row_ids = ('B:step-0', 'B:step-1', 'B:step-2', 'B:step-3')
            ad.queue(nid, NormalizeIncrementalResult(
                row_aliases=tuple((f'B:step-{i}', f'A:step-{i}') for i in range(4)),
                state={'t': 'B'},
            ))
            normalization.read_normalized(self.root, ag)

            ad.row_ids = ('C:step-0', 'C:step-1', 'C:step-2', 'C:step-3')
            ad.queue(nid, NormalizeIncrementalResult(
                row_aliases=tuple((f'C:step-{i}', f'B:step-{i}') for i in range(4)),
                state={'t': 'C'},
            ))
            p_full = normalization.read_normalized(self.root, ag)
            self.assertEqual(len(p_full.transcript.turns), 1)
            self.assertEqual((p_full.transcript.turns[0].end_state, p_full.transcript.turns[0].ended_at),
                             ('finished', '2026-12-13T00:00:03Z'))
            self.assertFalse(p_full.transcript.turns[0].entries[1].body.unanswered)

            # Tip at step-1: A:step-2 (aliased to C:step-2) and A:step-3 (C:step-3) are outside history.
            p_tip1 = normalization.read_normalized(self.root, ag, tip='step-1')
            self.assertEqual(len(p_tip1.transcript.turns), 1)
            t1 = p_tip1.transcript.turns[0]
            self.assertEqual([e.ref for e in t1.entries], ['step-0', 'step-1'])
            self.assertTrue(t1.entries[1].body.unanswered)
            self.assertEqual((t1.end_state, t1.ended_at), (None, None))

            # Tip at step-2: A:step-2 is in history (call answered), A:step-3 is outside (turn still open).
            p_tip2 = normalization.read_normalized(self.root, ag, tip='step-2')
            t2 = p_tip2.transcript.turns[0]
            self.assertEqual([e.ref for e in t2.entries], ['step-0', 'step-1', 'step-2'])
            self.assertFalse(t2.entries[1].body.unanswered)
            self.assertEqual((t2.end_state, t2.ended_at), (None, None))

    def test_native_absent_controls_earlier_generation_store_fallback(self):
        """Confirmed native_absent=True allows earlier-generation fallback even on retryable absence, while native_absent=False forbids fallback on present refused conversations."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptUnavailable, TranscriptView
        from multiverse.universe import agents

        class _DispositionAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.view_override: dict[str, TranscriptView] = {}
                self.sync_error: dict[str, Exception] = {}

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.view_override:
                    return self.view_override[session.native_id]
                rows = (RowFact(position='p0', ref='r1', kind='user', label='prompt'),)
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=rows, history=(0,), context_from=0, tip='r1', gap=None, summary=None, history_version=1,
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

            def normalize_incremental(self, request, *, reader=None):
                err = self.sync_error.get(request.session.native_id)
                if err is not None:
                    raise err
                return super().normalize_incremental(request, reader=reader)

        ag, old_nid = self._make_agent()
        new_nid = str(uuid4())
        ad = _DispositionAdapter(self.work / 'native-home')
        ad.queue(old_nid, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('stored old', ref='r1'),)),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            first = normalization.read_normalized(self.root, ag)
            old_gen = first.generation
            self.assertEqual([t.id for t in first.transcript.turns], ['r1'])

            # Current generation with native_absent=True, retry=True must still raise retry=True (no fallback),
            # BOTH when sync throws AND when sync succeeds and the subsequent view reports pending absence.
            ad.sync_error[old_nid] = TranscriptUnavailable('pending rollout', state='unavailable', retry=True, native_absent=True)
            with self.assertRaises(transcripts.Retry):
                normalization.read_normalized(self.root, ag)
            ad.sync_error.pop(old_nid, None)
            ad.view_override[old_nid] = TranscriptView(
                source=TranscriptSource(state='unavailable', home=ad.home, reason='pending view', retry=True, native_absent=True),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
            with self.assertRaises(transcripts.Unavailable) as pending_view_err:
                normalization.read_normalized(self.root, ag)
            self.assertTrue(pending_view_err.exception.retry)
            self.assertEqual(str(pending_view_err.exception), 'pending view')
            ad.view_override.pop(old_nid, None)

            # Switch to a new generation so old_nid is now an earlier generation.
            agents.rebind_session(self.root, ag.name, old_nid, new_nid, 'clear', 'launch-1', home=str(ad.home))

            # 1. Earlier generation with native_absent=True, retry=True (deleted rollout): BOTH sync and view fall back to stored rows,
            #    including via TranscriptRowsChanged -> _rows_changed when the reinspected view raises TranscriptUnavailable.
            ad.sync_error[old_nid] = TranscriptUnavailable('deleted', state='unavailable', retry=True, native_absent=True)
            ad.view_override[old_nid] = TranscriptView(
                source=TranscriptSource(state='unavailable', home=ad.home, reason='deleted', retry=True, native_absent=True),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
            archived = normalization.read_normalized(self.root, ag, generation=old_gen)
            self.assertEqual([t.id for t in archived.transcript.turns], ['r1'])

            from multiverse.harnesses.types import TranscriptRowsChanged
            ad.sync_error[old_nid] = TranscriptRowsChanged()
            with patch.object(
                ad, 'transcript_view',
                side_effect=TranscriptUnavailable('deleted in view', state='unavailable', retry=True, native_absent=True),
            ):
                archived_reinspected = normalization.read_normalized(self.root, ag, generation=old_gen)
            self.assertEqual([t.id for t in archived_reinspected.transcript.turns], ['r1'])
            with patch.object(
                ad, 'transcript_view',
                side_effect=TranscriptUnavailable('forked in view', state='unavailable', retry=False, native_absent=False),
            ):
                with self.assertRaises(transcripts.Unavailable) as reinspect_fork:
                    normalization.read_normalized(self.root, ag, generation=old_gen)
                self.assertEqual(
                    (str(reinspect_fork.exception), reinspect_fork.exception.state, reinspect_fork.exception.retry),
                    ('forked in view', 'unavailable', False),
                )

            # 2. Earlier generation with native_absent=False (present refused fork): sync refuses fallback with adapter reason.
            ad.sync_error[old_nid] = TranscriptUnavailable('forked rollout unsupported', state='unavailable', retry=False, native_absent=False)
            ad.view_override[old_nid] = TranscriptView(
                source=TranscriptSource(state='unavailable', home=ad.home, reason='forked rollout unsupported', retry=False, native_absent=False),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
            with self.assertRaises(transcripts.Unavailable) as fork_err:
                normalization.read_normalized(self.root, ag, generation=old_gen)
            self.assertEqual((str(fork_err.exception), fork_err.exception.state, fork_err.exception.retry),
                             ('forked rollout unsupported', 'unavailable', False))

            # 3. Also enforce native_absent=False on the second (transcripts._load) exception path if sync returned normally.
            ad.sync_error.pop(old_nid, None)
            with self.assertRaises(transcripts.Unavailable) as view_fork_err:
                normalization.read_normalized(self.root, ag, generation=old_gen)
            self.assertEqual(str(view_fork_err.exception), 'forked rollout unsupported')

            # 4. Class 4 (UNREADABLE: state='error', retry=False) raises adapter error on BOTH sync and view paths, never falling back.
            ad.sync_error[old_nid] = TranscriptUnavailable('damaged rollout header', state='error', retry=False)
            ad.view_override[old_nid] = TranscriptView(
                source=TranscriptSource(state='error', home=ad.home, reason='damaged rollout header', retry=False),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
            with self.assertRaises(transcripts.Unavailable) as sync_bad_err:
                normalization.read_normalized(self.root, ag, generation=old_gen)
            self.assertEqual((str(sync_bad_err.exception), sync_bad_err.exception.state, sync_bad_err.exception.retry),
                             ('damaged rollout header', 'error', False))
            ad.sync_error.pop(old_nid, None)
            with self.assertRaises(transcripts.Unavailable) as view_bad_err:
                normalization.read_normalized(self.root, ag, generation=old_gen)
            self.assertEqual((str(view_bad_err.exception), view_bad_err.exception.state, view_bad_err.exception.retry),
                             ('damaged rollout header', 'error', False))

    def test_current_gen_proven_stopped_gone_vs_live_or_unwritten_and_unresolved_direct_fallback(self):
        """Stopped current generation with native-read rows serves store, stopped unread/earlier-unsynced raises non-retryable Unavailable, live/unknown retries, and unresolved falls back to direct read."""
        from multiverse.harnesses.types import (
            NormalizationOptions,
            NormalizeReadResult,
            RowFact,
            SessionHandle,
            TranscriptSource,
            TranscriptUnavailable,
            TranscriptView,
        )

        class _CurrentGoneAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.view_rows: tuple[RowFact, ...] = (RowFact(position='p0', ref='r1', kind='user', label='prompt'),)
                self.view_override: dict[str, TranscriptView] = {}
                self.sync_error: dict[str, Exception] = {}

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.view_override:
                    return self.view_override[session.native_id]
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=self.view_rows, history=tuple(range(len(self.view_rows))), context_from=0,
                    tip=self.view_rows[-1].ref, gap=None, summary=None, history_version=1,
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

            def normalize_incremental(self, request, *, reader=None):
                err = self.sync_error.get(request.session.native_id)
                if err is not None:
                    raise err
                return super().normalize_incremental(request, reader=reader)

        # (b) Current generation, proven stopped + native watermark -> serves stored rows on native_absent=True, retry=True.
        # (c) Current generation, live (current PID) or liveness unknown (no PIDs) -> keeps Retry.
        ag, nid = self._make_agent()
        ad = _CurrentGoneAdapter(self.work / 'native-home')
        ad.queue(nid, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('native-read', ref='r1'),)),),
            state={'s': 1},
        ))
        pending_absent_view = TranscriptView(
            source=TranscriptSource(state='unavailable', home=ad.home, reason='no file', retry=True, native_absent=True),
            rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
        )
        with patch('multiverse.harnesses.load', return_value=ad):
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['r1'])

            ad.sync_error[nid] = TranscriptUnavailable('no file', state='unavailable', retry=True, native_absent=True)
            ad.view_override[nid] = pending_absent_view

            # (c1) Liveness unknown (running or stopped with no recorded PIDs) -> Retry.
            write_json(ag / 'runtime.json', {'launch_id': 'launch-1', 'state': 'running', 'status': 'idle'})
            with self.assertRaises(transcripts.Retry):
                normalization.read_normalized(self.root, ag)
            write_json(ag / 'runtime.json', {'launch_id': 'launch-1', 'state': 'stopped', 'status': 'idle'})
            with self.assertRaises(transcripts.Retry):
                normalization.read_normalized(self.root, ag)

            # (c2) Live agent (running with our own live PID) -> Retry.
            write_json(ag / 'runtime.json', {
                'launch_id': 'launch-1', 'state': 'running', 'status': 'idle', 'pid': os.getpid(),
            })
            with self.assertRaises(transcripts.Retry):
                normalization.read_normalized(self.root, ag)

            # (b) Proven stopped (real exited child PID matching exact launch_id) + committed op='row' -> serves stored rows
            #     on BOTH sync-error and view-error paths.
            import socket
            import subprocess
            dead = subprocess.Popen([sys.executable, '-c', 'pass'])
            dead.wait(timeout=5)
            stopped_rt = {
                'launch_id': 'launch-1', 'state': 'stopped', 'status': 'idle',
                'host': socket.gethostname(), 'pid': dead.pid,
            }
            write_json(ag / 'runtime.json', stopped_rt)
            stopped_page = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.id for t in stopped_page.transcript.turns], ['r1'])
            ad.sync_error.pop(nid, None)
            stopped_view_page = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.id for t in stopped_view_page.transcript.turns], ['r1'])

            # (a) Current generation with confirmed non-retryable absence (native_absent=True, retry=False)
            #     serves stored rows on BOTH sync-error and view-error paths (even while live).
            nonretry_absent_view = TranscriptView(
                source=TranscriptSource(state='unavailable', home=ad.home, reason='cleaned up', retry=False, native_absent=True),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
            ad.sync_error[nid] = TranscriptUnavailable('cleaned up', state='unavailable', retry=False, native_absent=True)
            ad.view_override[nid] = nonretry_absent_view
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['r1'])
            ad.sync_error.pop(nid, None)
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['r1'])

            # Refusal (native_absent=False) must fast-reject BEFORE opening the store lock or index.
            ad.sync_error[nid] = TranscriptUnavailable('forked', state='unavailable', retry=False, native_absent=False)
            with patch.object(normalized_store, '_lookup_stored_session_state', side_effect=AssertionError('must not touch store')):
                with self.assertRaises(transcripts.Unavailable) as fast_refuse:
                    normalization.read_normalized(self.root, ag)
            self.assertEqual(str(fast_refuse.exception), 'forked')

            # View-path terminal/non-absent errors on a live current generation:
            # (1) _PendingTranscript with state='error' or native_absent=False -> Unavailable(retry=False), never Retry;
            # (2) Unavailable(state='unavailable', retry=False, native_absent=None) -> never falls back to the store.
            ad.sync_error.pop(nid, None)
            ad.view_override[nid] = TranscriptView(
                source=TranscriptSource(state='error', home=ad.home, reason='corrupt', retry=True, native_absent=False),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
            with self.assertRaises(transcripts.Unavailable) as err_v1:
                normalization.read_normalized(self.root, ag)
            self.assertEqual((err_v1.exception.state, err_v1.exception.retry), ('error', False))
            ad.view_override[nid] = TranscriptView(
                source=TranscriptSource(state='unavailable', home=ad.home, reason='refused', retry=True, native_absent=False),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
            with self.assertRaises(transcripts.Unavailable) as err_v2:
                normalization.read_normalized(self.root, ag)
            self.assertFalse(err_v2.exception.retry)
            ad.view_override[nid] = TranscriptView(
                source=TranscriptSource(state='unavailable', home=ad.home, reason='unknown', retry=False, native_absent=None),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
            with self.assertRaises(transcripts.Unavailable) as err_v3:
                normalization.read_normalized(self.root, ag)
            self.assertFalse(err_v3.exception.retry)

            # (c3) Changed or missing launch_id -> Retry (never proves a replaced or legacy no-ID launch stopped).
            ad.sync_error[nid] = TranscriptUnavailable('no file', state='unavailable', retry=True, native_absent=True)
            ad.view_override[nid] = pending_absent_view
            snap_l1 = transcripts._snapshot(self.root, ag)
            write_json(ag / 'runtime.json', {**stopped_rt, 'launch_id': 'launch-2'})
            with self.assertRaises(transcripts.Retry):
                normalized_store.read_stored(self.root, ag, snapshot=snap_l1)
            write_json(ag / 'runtime.json', {'state': 'stopped', 'status': 'idle', 'host': socket.gethostname(), 'pid': dead.pid})
            with self.assertRaises(transcripts.Retry):
                normalization.read_normalized(self.root, ag)
            write_json(ag / 'runtime.json', stopped_rt)

            # (d1) Proven stopped, written-only session with BOTH a written_link (r1 -> w:0) AND an unmapped
            # writer alias (r2) -> NO native-read watermark -> refuses store fallback as non-retryable Unavailable
            # (never a permanent Retry on a stopped launch).
            ad.sync_error.pop(nid, None)
            ad.view_override.pop(nid, None)
            ad.view_rows = (
                RowFact(position='p0', ref='r1', kind='user', label='prompt'),
                RowFact(position='p1', ref='r2', kind='user', label='prompt'),
            )
            ad.queue(nid, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='r2', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='r2', turn_id='r2', entries=(_prompt_entry('unmapped', ref='r2'),)),),
                state={'s': 2},
            ))
            normalization.read_normalized(self.root, ag)

            written_nid = str(uuid4())
            boundary = NormalizedWriteBoundary(
                through='w:0',
                rows=(WrittenRowLink(native_row='w:0', turn_index=0, entry_index=0, turn_id='r1'),),
                state={'w': 1},
            )
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid, target_harness='claude',
                write_result=NormalizeWriteResult(native_id=written_nid, files=(), written=boundary),
            )
            props = read_json(ag / 'properties.json')
            write_json(ag / 'properties.json', {**props, 'native_session_id': written_nid})
            ad.sync_error[written_nid] = TranscriptUnavailable('not written', state='unavailable', retry=True, native_absent=True)
            ad.view_override[written_nid] = pending_absent_view
            with self.assertRaises(transcripts.Unavailable) as d1_err:
                normalization.read_normalized(self.root, ag)
            self.assertFalse(d1_err.exception.retry)
            # Also on the view-error path (sync returns empty, _load raises _PendingTranscript):
            # proven stopped without watermark -> Unavailable(retry=False), never permanent Retry.
            ad.sync_error.pop(written_nid, None)
            with self.assertRaises(transcripts.Unavailable) as d1_view_err:
                normalization.read_normalized(self.root, ag)
            self.assertFalse(d1_view_err.exception.retry)
            # Pending view with native_absent=None on a proven-stopped launch -> Unavailable(retry=False),
            # while a transient lock/busy Retry(native_absent=None) from sync_session stays Retry(retry=True).
            ad.view_override[written_nid] = TranscriptView(
                source=TranscriptSource(state='unavailable', home=ad.home, reason='no file', retry=True, native_absent=None),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
            with self.assertRaises(transcripts.Unavailable) as d1_none_err:
                normalization.read_normalized(self.root, ag)
            self.assertFalse(d1_none_err.exception.retry)
            ad.sync_error[written_nid] = TranscriptUnavailable('busy', state='unavailable', retry=True, native_absent=None)
            with self.assertRaises(transcripts.Retry):
                normalization.read_normalized(self.root, ag)
            ad.sync_error[written_nid] = TranscriptUnavailable('not written', state='unavailable', retry=True, native_absent=True)
            ad.view_override[written_nid] = pending_absent_view

            # (d2) Proven stopped, matched-only native copy (rows matched by reading the copy's own file) ->
            # committed native_read=True alias proves the file existed -> GONE and served (including after rebuild).
            copy_nid = str(uuid4())
            write_json(ag / 'properties.json', {**props, 'native_session_id': copy_nid})
            ad.view_rows = (RowFact(position='p0', ref='r1', kind='user', label='prompt'),)
            ad.queue(copy_nid, NormalizeIncrementalResult(matched_rows=('r1',), matched_row_turns={'r1': 'r1'}, state={'c': 1}))
            ad.view_override.pop(copy_nid, None)
            normalization.read_normalized(self.root, ag)
            ad.sync_error[copy_nid] = TranscriptUnavailable('gone copy', state='unavailable', retry=True, native_absent=True)
            ad.view_override[copy_nid] = pending_absent_view
            copy_served = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.id for t in copy_served.transcript.turns], ['r1'])
            # Full index rebuild preserves native_read_key for matched-only copy and keeps written-only unserved (Unavailable, retry=False).
            idx_files = list((ag / normalized_store.STORE_DIR).glob('**/index.dat'))
            self.assertTrue(idx_files)
            for idx_file in idx_files:
                idx_file.unlink()
            copy_rebuilt = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.id for t in copy_rebuilt.transcript.turns], ['r1'])
            write_json(ag / 'properties.json', {**props, 'native_session_id': written_nid})
            with self.assertRaises(transcripts.Unavailable) as d1_rebuilt_err:
                normalization.read_normalized(self.root, ag)
            self.assertFalse(d1_rebuilt_err.exception.retry)

            # (d3) Proven stopped, rewind-inherited-only alias (not marked native_read) -> refuses fallback as Unavailable(retry=False).
            rw_nid = str(uuid4())
            write_json(ag / 'properties.json', {**props, 'native_session_id': rw_nid})
            ad.queue(rw_nid, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(cut_after_row='r1', source_native_id=nid),),
                state={'rw': 1},
            ))
            ad.view_override.pop(rw_nid, None)
            normalization.read_normalized(self.root, ag)
            ad.sync_error[rw_nid] = TranscriptUnavailable('gone rw', state='unavailable', retry=True, native_absent=True)
            ad.view_override[rw_nid] = pending_absent_view
            with self.assertRaises(transcripts.Unavailable) as d3_err:
                normalization.read_normalized(self.root, ag)
            self.assertFalse(d3_err.exception.retry)

            # (d4) Proven stopped current launch with NO stored transcript (existing_conv_id is None) and
            #      earlier generation deleted before any sync (existing_conv_id is None): both raise
            #      Unavailable(retry=False), never a permanent Retry(retry=True).
            never_nid = str(uuid4())
            write_json(ag / 'properties.json', {**props, 'native_session_id': never_nid})
            ad.sync_error[never_nid] = TranscriptUnavailable('never created', state='unavailable', retry=True, native_absent=True)
            ad.view_override[never_nid] = pending_absent_view
            with self.assertRaises(transcripts.Unavailable) as d4_cur_err:
                normalization.read_normalized(self.root, ag)
            self.assertFalse(d4_cur_err.exception.retry)

            earlier_nid = str(uuid4())
            after_nid = str(uuid4())
            write_json(ag / 'properties.json', {**props, 'native_session_id': earlier_nid})
            earlier_gen = transcripts._generation(SessionHandle.from_records(read_json(ag / 'properties.json'), stopped_rt, ag))
            agents.rebind_session(self.root, ag.name, earlier_nid, after_nid, 'clear', 'launch-1', home=str(ad.home))
            ad.sync_error[earlier_nid] = TranscriptUnavailable('deleted early', state='unavailable', retry=True, native_absent=True)
            ad.view_override[earlier_nid] = pending_absent_view
            with self.assertRaises(transcripts.Unavailable) as d4_old_err:
                normalization.read_normalized(self.root, ag, generation=earlier_gen)
            self.assertFalse(d4_old_err.exception.retry)

        # Unresolved fallback: adapter answers unresolved=True -> read_stored serves direct to_normalized on repeated
        # reads without mutating/rebuilding the store; without to_normalized, raises non-retryable state='error'.
        class _UnresolvedDirectAdapter(_CurrentGoneAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.direct_calls = 0

            def normalization_options(self, *, environment=None):
                return NormalizationOptions(
                    read_schema_versions=(nt.SCHEMA_VERSION,),
                    read_catalog_versions=(nt.CATALOG_VERSION,),
                )

            def to_normalized(self, request, *, reader=None):
                self.direct_calls += 1
                return NormalizeReadResult(
                    turns=(nt.Turn(
                        id='direct-1', kind='prompt', source='person',
                        entries=(_prompt_entry('from-direct', ref='d1'),),
                    ),),
                )

        ag_u, nid_u = self._make_agent()
        ad_u = _UnresolvedDirectAdapter(self.work / 'native-home')
        ad_u.queue(nid_u, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('stored', ref='r1'),)),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_u):
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag_u).transcript.turns], ['r1'])
            log_path = next((ag_u / normalized_store.STORE_DIR).glob('*/log.jsonl'))
            size_before = log_path.stat().st_size

            # Native file is replaced with an unlinked row 'd1' and adapter answers unresolved=True on every read.
            ad_u.view_rows = (RowFact(position='pd1', ref='d1', kind='user', label='prompt'),)
            ad_u.queue(
                nid_u,
                NormalizeIncrementalResult(unresolved=True, state={'s': 1}),
                NormalizeIncrementalResult(unresolved=True, state={'s': 1}),
            )
            r1 = normalization.read_normalized(self.root, ag_u)
            r2 = normalization.read_normalized(self.root, ag_u)
            self.assertEqual([t.id for t in r1.transcript.turns], ['direct-1'])
            self.assertEqual([t.id for t in r2.transcript.turns], ['direct-1'])
            self.assertEqual(ad_u.direct_calls, 2)
            # Store log stays intact and is not rebuilt from a guess.
            self.assertEqual(log_path.stat().st_size, size_before)

        # Without a direct to_normalized reader, unresolved raises state='error' with retry=False (never permanent Retry).
        ag_nd, nid_nd = self._make_agent()
        ad_nd = _CurrentGoneAdapter(self.work / 'native-home')
        ad_nd.queue(nid_nd, NormalizeIncrementalResult(unresolved=True, state={'s': 1}))
        with patch('multiverse.harnesses.load', return_value=ad_nd):
            with self.assertRaises(transcripts.Unavailable) as nd_err:
                normalization.read_normalized(self.root, ag_nd)
            self.assertEqual((nd_err.exception.state, nd_err.exception.retry), ('error', False))

    def test_cursor_handoff_between_stored_and_unresolved_direct_reads(self):
        """Paging across a stored <-> unresolved-direct transition returns either the exact next page or TranscriptChanged, never skipped or doubled turns."""
        from multiverse.harnesses.types import (
            NormalizationOptions,
            NormalizeReadResult,
            RowFact,
            TranscriptSource,
            TranscriptView,
        )

        class _HandoffAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.view_rows: tuple[RowFact, ...] = ()
                self.direct_calls = 0

            def transcript_view(self, session, *, tip=None, reader=None):
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=self.view_rows, history=tuple(range(len(self.view_rows))), context_from=0,
                    tip=self.view_rows[-1].ref if self.view_rows else None, gap=None, summary=None, history_version=1,
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

            def normalization_options(self, *, environment=None):
                return NormalizationOptions(
                    read_schema_versions=(nt.SCHEMA_VERSION,),
                    read_catalog_versions=(nt.CATALOG_VERSION,),
                )

            def to_normalized(self, request, *, reader=None):
                self.direct_calls += 1
                turns = tuple(
                    nt.Turn(
                        id=s.id, kind='prompt', source='person',
                        entries=(_prompt_entry(f'direct-{s.id}', ref=s.id),),
                    )
                    for s in request.turns
                )
                return NormalizeReadResult(turns=turns)

        rows_3 = (
            RowFact(position='p1', ref='t1', kind='user', label='prompt'),
            RowFact(position='p2', ref='t2', kind='user', label='prompt'),
            RowFact(position='p3', ref='t3', kind='user', label='prompt'),
        )
        batch_3 = NormalizeIncrementalResult(
            turns=tuple(NormalizedTurnMeta(id=f't{i}', kind='prompt', source='person') for i in (1, 2, 3)),
            rows=tuple(
                NormalizedRowRecord(native_row=f't{i}', turn_id=f't{i}', entries=(_prompt_entry(f'stored-t{i}', ref=f't{i}'),))
                for i in (1, 2, 3)
            ),
            state={'s': 1},
        )

        # 1. Stored page 1 -> session turns unresolved (same positions) -> direct page 2 & 3 continue cleanly.
        ag1, nid1 = self._make_agent()
        ad1 = _HandoffAdapter(self.work / 'native-home')
        ad1.view_rows = rows_3
        ad1.queue(
            nid1,
            batch_3,
            NormalizeIncrementalResult(unresolved=True, state={'s': 1}),
            NormalizeIncrementalResult(unresolved=True, state={'s': 1}),
            NormalizeIncrementalResult(unresolved=True, state={'s': 1}),
        )
        with patch('multiverse.harnesses.load', return_value=ad1):
            p1 = normalization.read_normalized(self.root, ag1, limit=1)
            self.assertEqual([t.id for t in p1.transcript.turns], ['t1'])
            self.assertFalse(p1.at_end)
            self.assertEqual(ad1.direct_calls, 0)

            p2 = normalization.read_normalized(self.root, ag1, after=p1.next, limit=1)
            self.assertEqual([t.id for t in p2.transcript.turns], ['t2'])
            self.assertFalse(p2.at_end)
            self.assertEqual(ad1.direct_calls, 1)

            p3 = normalization.read_normalized(self.root, ag1, after=p2.next, limit=1)
            self.assertEqual([t.id for t in p3.transcript.turns], ['t3'])
            self.assertTrue(p3.at_end)
            self.assertEqual(ad1.direct_calls, 2)

            # 1b. Native file replaced under the stored cursor while unresolved -> TranscriptChanged('rewritten').
            ad1.view_rows = (RowFact(position='new-p1', ref='n1', kind='user', label='prompt'),)
            with self.assertRaises(transcripts.Changed) as rew:
                normalization.read_normalized(self.root, ag1, after=p1.next, limit=1)
            self.assertEqual(rew.exception.reason, 'rewritten')

            # 1c. A store-only NORM_CURSOR_PREFIX cursor handed to an unresolved direct read raises Changed('rewritten', None)
            #     for the current generation, and Changed('replaced', resume) with a direct start cursor that succeeds on follow
            #     for a replaced generation.
            univ_id = read_json(self.root / 'universe.json')['id']
            norm_cur = normalized_store._pack_norm_cursor(univ_id, ag1.name, p1.generation, turn_id='t1', edge='after')
            ad1.queue(nid1, NormalizeIncrementalResult(unresolved=True, state={'s': 1}))
            with self.assertRaises(transcripts.Changed) as norm_rew:
                normalization.read_normalized(self.root, ag1, after=norm_cur, limit=1)
            self.assertEqual((norm_rew.exception.reason, norm_rew.exception.resume), ('rewritten', None))

            old_gen_cur = normalized_store._pack_norm_cursor(univ_id, ag1.name, 'mv2-generation-v1:old', turn_id='t0', edge='after')
            ad1.queue(
                nid1,
                NormalizeIncrementalResult(unresolved=True, state={'s': 1}),
                NormalizeIncrementalResult(unresolved=True, state={'s': 1}),
            )
            with self.assertRaises(transcripts.Changed) as norm_rep:
                normalization.read_normalized(self.root, ag1, after=old_gen_cur, limit=1)
            self.assertEqual(norm_rep.exception.reason, 'replaced')
            resumed = normalization.read_normalized(self.root, ag1, after=norm_rep.exception.resume, limit=1)
            self.assertEqual([t.id for t in resumed.transcript.turns], ['n1'])

            scope = {'u': univ_id, 'a': ag1.name, 'g': p1.generation}
            legacy_cursors = (
                transcripts._pack('mv2-norm-v1:', {**scope, 't': 'n1', 'e': 'after'}),
                transcripts._pack(transcripts.CURSOR_PREFIX, {
                    **scope, 'p': 'norm:1:0', 'r': 'n1', 'h': True, 's': 'after',
                }),
            )
            for cursor in legacy_cursors:
                with self.subTest(cursor=cursor.split(':', 1)[0]):
                    ad1.queue(nid1, NormalizeIncrementalResult(unresolved=True, state={'s': 1}))
                    with self.assertRaises(transcripts.Changed) as legacy:
                        normalization.read_normalized(self.root, ag1, after=cursor)
                    self.assertEqual((legacy.exception.reason, legacy.exception.resume), ('rewritten', None))

            for prefix in ('mv2-norm-v1:', transcripts.CURSOR_PREFIX):
                with self.subTest(replaced_legacy=prefix):
                    prior_scope = {**scope, 'g': 'mv2-generation-v1:old'}
                    legacy_old = transcripts._pack(prefix, (
                        {**prior_scope, 't': 't0', 'e': 'after'} if prefix == 'mv2-norm-v1:' else
                        {**prior_scope, 'p': 'norm:1:0', 'r': 't0', 'h': True, 's': 'after'}
                    ))
                    ad1.queue(nid1, NormalizeIncrementalResult(unresolved=True, state={'s': 1}))
                    with self.assertRaises(transcripts.Changed) as changed:
                        normalization.read_normalized(self.root, ag1, after=legacy_old)
                    self.assertEqual(changed.exception.reason, 'replaced')
                    self.assertIsNotNone(changed.exception.resume)
                    resumed = normalization.read_normalized(self.root, ag1, after=changed.exception.resume)
                    self.assertEqual([t.id for t in resumed.transcript.turns], ['n1'])

        # 2. Reverse direction: direct page 1 (while unresolved) -> session resolves -> stored page 2 & 3 continue cleanly.
        ag2, nid2 = self._make_agent()
        ad2 = _HandoffAdapter(self.work / 'native-home')
        ad2.view_rows = rows_3
        ad2.queue(
            nid2,
            NormalizeIncrementalResult(unresolved=True, state={'s': 0}),
            batch_3,
        )
        with patch('multiverse.harnesses.load', return_value=ad2):
            d1 = normalization.read_normalized(self.root, ag2, limit=1)
            self.assertEqual([t.id for t in d1.transcript.turns], ['t1'])
            self.assertEqual(d1.transcript.turns[0].entries[0].body.parts[0].text, 'direct-t1')
            self.assertEqual(ad2.direct_calls, 1)

            s2 = normalization.read_normalized(self.root, ag2, after=d1.next, limit=1)
            self.assertEqual([t.id for t in s2.transcript.turns], ['t2'])
            self.assertEqual(s2.transcript.turns[0].entries[0].body.parts[0].text, 'stored-t2')
            self.assertFalse(s2.at_end)
            self.assertEqual(ad2.direct_calls, 1)

            s3 = normalization.read_normalized(self.root, ag2, after=s2.next, limit=1)
            self.assertEqual([t.id for t in s3.transcript.turns], ['t3'])
            self.assertEqual(s3.transcript.turns[0].entries[0].body.parts[0].text, 'stored-t3')
            self.assertTrue(s3.at_end)
            self.assertEqual(ad2.direct_calls, 1)

    def test_written_session_shared_names_effective_tip_colliding_turns_copies_and_cum_rseq(self):
        """Written sessions resolve causes by row_seq across shared row names, readable tips, and copies; omit cut zero-entry steps from store-only tip; isolate colliding new turn IDs; index written links for fork matching; and keep monotonic cum_row_seq."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        def _call(ref: str, cid: str) -> nt.Entry:
            return nt.Entry(
                body=nt.ToolCall(call_id=cid, arguments=nt.ShellArgs(command=cid), unanswered=True),
                role='assistant', ref=ref, group_id='g',
            )

        def _res(ref: str, cid: str) -> nt.Entry:
            return nt.Entry(
                body=nt.ToolResult(
                    call_id=cid, tool='shell',
                    detail=nt.ShellDetail(state='completed', exit_code=0),
                    content=(nt.TextPart(text=f'out-{cid}'),),
                ),
                role='harness', ref=ref,
            )

        class _TipViewAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.facts: tuple[RowFact, ...] = ()

            def transcript_view(self, session, *, tip=None, reader=None):
                end = len(self.facts)
                if tip is not None:
                    for idx, f in enumerate(self.facts):
                        if f.ref == tip:
                            end = idx + 1
                            break
                hist = tuple(range(end))
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=self.facts, history=hist, context_from=0,
                    tip=self.facts[hist[-1]].ref if hist else None, gap=None, summary=None, history_version=1,
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

        # 1. Should-fix 1 + 2 + 3 + written-link copy matching:
        #    Source A has step-1 (prompt), step-2 (call), step-3 (result clearing call's unanswered),
        #    written into B as step-2, step-3, step-4, plus zero-entry step-5.
        ag, sa = self._make_agent()
        sb, sc = str(uuid4()), str(uuid4())
        ad_src = FakeIncrementalAdapter(self.work / 'native-home')
        ad_src.queue(sa, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='step-1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='step-1', turn_id='step-1', entries=(_prompt_entry('go', ref='step-1'),)),
                NormalizedRowRecord(native_row='step-2', turn_id='step-1', entries=(_call('step-2', 'c1'),)),
                NormalizedRowRecord(native_row='step-3', turn_id='step-1', entries=(_res('step-3', 'c1'),)),
            ),
            updates=(NormalizedEntryUpdate(native_row='step-2', unanswered=False, caused_by_row='step-3'),),
            state={'a': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_src):
            normalization.read_normalized(self.root, ag)
            boundary = NormalizedWriteBoundary(
                through='step-5',
                rows=(
                    WrittenRowLink(native_row='step-2', turn_index=0, entry_index=0, turn_id='step-1'),
                    WrittenRowLink(native_row='step-3', turn_index=0, entry_index=1, turn_id='step-1'),
                    WrittenRowLink(native_row='step-4', turn_index=0, entry_index=2, turn_id='step-1'),
                    WrittenRowLink(native_row='step-5', turn_index=0, entry_index=None, turn_id='step-1'),
                ),
                state={'w': 1},
            )
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=sa, target_harness='claude',
                write_result=NormalizeWriteResult(native_id=sb, files=(), written=boundary),
            )
            props = read_json(ag / 'properties.json')
            write_json(ag / 'properties.json', {**props, 'native_session_id': sb})

            # Store-only named tip='step-3' with shared names: call at step-3 must be unanswered=True!
            p_store_tip = normalization.read_normalized(self.root, ag, tip='step-3')
            self.assertEqual([e.ref for e in p_store_tip.transcript.turns[0].entries], ['step-1', 'step-2'])
            self.assertTrue(p_store_tip.transcript.turns[0].entries[1].body.unanswered)

        # Readable view named tip='step-3' with shared names: call must STILL be unanswered=True!
        ad_view = _TipViewAdapter(self.work / 'native-home')
        ad_view.facts = (
            RowFact(position='b2', ref='step-2', kind='user', label='prompt'),
            RowFact(position='b3', ref='step-3', kind='assistant', label='tool_call'),
            RowFact(position='b4', ref='step-4', kind='tool', label='tool_result'),
            RowFact(position='b5', ref='step-5', kind='system', label='meta'),
        )
        with patch('multiverse.harnesses.load', return_value=ad_view):
            p_view_tip = normalization.read_normalized(self.root, ag, tip='step-3')
            self.assertEqual([e.ref for e in p_view_tip.transcript.turns[0].entries], ['step-1', 'step-2'])
            self.assertTrue(p_view_tip.transcript.turns[0].entries[1].body.unanswered)

        # Copy C of written session B split across two batches (batch 1 matches ambiguous 'step-2' owned by
        # both A and B; batch 2 narrows with 'step-4' owned only by B): BOTH rows must bind to B, never A.
        write_json(ag / 'properties.json', {**props, 'native_session_id': sc})
        ad_copy = FakeIncrementalAdapter(self.work / 'native-home')
        ad_copy.queue(
            sc,
            NormalizeIncrementalResult(matched_rows=('step-2',), matched_row_turns={'step-2': 'step-1'}, state={'c': 1}, has_more=True),
            NormalizeIncrementalResult(matched_rows=('step-3', 'step-4'), matched_row_turns={'step-3': 'step-1', 'step-4': 'step-1'}, state={'c': 2}, has_more=False),
        )
        with patch('multiverse.harnesses.load', return_value=ad_copy):
            p_copy = normalization.read_normalized(self.root, ag)
            self.assertIn('step-4', ad_copy.seen_requests[0].known_rows)
            self.assertEqual([e.ref for e in p_copy.transcript.turns[0].entries], ['step-1', 'step-2', 'step-3'])
            self.assertFalse(p_copy.transcript.turns[0].entries[1].body.unanswered)
            p_copy_tip = normalization.read_normalized(self.root, ag, tip='step-3')
            self.assertTrue(p_copy_tip.transcript.turns[0].entries[1].body.unanswered)

        # Reversed batch order (batch 1 matches unique 'step-4' owned only by B; batch 2 matches ambiguous
        # 'step-2' owned by both A and B): proven owner B must carry forward so BOTH aliases target B.
        sc_rev = str(uuid4())
        write_json(ag / 'properties.json', {**props, 'native_session_id': sc_rev})
        ad_rev = FakeIncrementalAdapter(self.work / 'native-home')
        ad_rev.queue(
            sc_rev,
            NormalizeIncrementalResult(matched_rows=('step-4',), matched_row_turns={'step-4': 'step-1'}, state={'c': 1}, has_more=True),
            NormalizeIncrementalResult(matched_rows=('step-2', 'step-3'), matched_row_turns={'step-2': 'step-1', 'step-3': 'step-1'}, state={'c': 2}, has_more=False),
        )
        with patch('multiverse.harnesses.load', return_value=ad_rev):
            p_rev = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.ref for e in p_rev.transcript.turns[0].entries], ['step-1', 'step-2', 'step-3'])
            self.assertFalse(p_rev.transcript.turns[0].entries[1].body.unanswered)
            p_rev_tip = normalization.read_normalized(self.root, ag, tip='step-3')
            self.assertTrue(p_rev_tip.transcript.turns[0].entries[1].body.unanswered)
            # Assert stored aliases in log.jsonl for sc_rev all target written session sb (never source sa).
            log_path = next((ag / normalized_store.STORE_DIR).glob('*/log.jsonl'))
            rev_aliases = [
                json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines()
                if line and json.loads(line).get('op') == 'alias' and json.loads(line).get('native_id') == sc_rev
            ]
            self.assertEqual({a['alias_row']: a['target_native_id'] for a in rev_aliases},
                             {'step-2': sb, 'step-3': sb, 'step-4': sb})

        # Copy-of-copy across slice boundaries: step-4 (only B), step-1 (only A), step-2 (both A and B).
        # One sync_session_slice call and three max_batches=1 calls must record identical alias targets (B/A/B).
        from multiverse.harnesses.types import SessionHandle
        for max_b in (None, 1):
            sc_slice = str(uuid4())
            write_json(ag / 'properties.json', {**props, 'native_session_id': sc_slice})
            ad_slice = FakeIncrementalAdapter(self.work / 'native-home')
            ad_slice.queue(
                sc_slice,
                NormalizeIncrementalResult(matched_rows=('step-4',), matched_row_turns={'step-4': 'step-1'}, state={'c': 1}, has_more=True),
                NormalizeIncrementalResult(matched_rows=('step-1',), matched_row_turns={'step-1': 'step-1'}, state={'c': 2}, has_more=True),
                NormalizeIncrementalResult(matched_rows=('step-2',), matched_row_turns={'step-2': 'step-1'}, state={'c': 3}, has_more=False),
            )
            sess_slice = SessionHandle.from_records(
                read_json(ag / 'properties.json'), read_json(ag / 'runtime.json'), ag)
            has_more = True
            while has_more:
                _, _, has_more = normalized_store.sync_session_slice(
                    self.root, ag, ad_slice, sess_slice, max_batches=max_b)
            slice_aliases = [
                json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines()
                if line and json.loads(line).get('op') == 'alias' and json.loads(line).get('native_id') == sc_slice
            ]
            self.assertEqual(
                {a['alias_row']: a['target_native_id'] for a in slice_aliases},
                {'step-4': sb, 'step-1': sa, 'step-2': sb},
                msg=f'max_batches={max_b}',
            )

        # An ambiguous-only copy matching ONLY 'step-2' (shared by A and B) with has_more=False replays fresh
        # with empty known_rows instead of guessing A.
        sc_amb = str(uuid4())
        write_json(ag / 'properties.json', {**props, 'native_session_id': sc_amb})
        ad_amb = FakeIncrementalAdapter(self.work / 'native-home')
        ad_amb.queue(
            sc_amb,
            NormalizeIncrementalResult(matched_rows=('step-2',), matched_row_turns={'step-2': 'step-1'}, state={'c': 1}, has_more=False),
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='fresh-t', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='step-2', turn_id='fresh-t', entries=(_prompt_entry('fresh', ref='fresh-1'),)),),
                state={'c': 2},
            ),
        )
        with patch('multiverse.harnesses.load', return_value=ad_amb):
            p_amb = normalization.read_normalized(self.root, ag)
            self.assertEqual(ad_amb.seen_requests[-1].known_rows, frozenset())
            self.assertEqual([e.ref for e in p_amb.transcript.turns[0].entries], ['fresh-1'])

        # Should-fix 2 + 3 on B (store-only): cut before zero-entry step-5 -> effective_tip is 'step-4' (not 'step-5'),
        # and appending a new turn with colliding turn_id='step-1' stays a SEPARATE turn from carried 'step-1'.
        write_json(ag / 'properties.json', {**props, 'native_session_id': sb})
        ad_src.queue(sb, NormalizeIncrementalResult(
            rewinds=(NormalizedRewind(cut_after_row='step-4', cut_by_row='cut-z'),),
            state={'w': 2},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_src):
            p_cut_z = normalization.read_normalized(self.root, ag)
            self.assertEqual(p_cut_z.transcript.tip, 'step-4')
            ad_src.queue(sb, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='step-1', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='step-6', turn_id='step-1', entries=(_prompt_entry('new', ref='new-1'),)),),
                state={'w': 3},
            ))
            p_collide = normalization.read_normalized(self.root, ag)
            self.assertEqual(len(p_collide.transcript.turns), 2)
            self.assertEqual([e.ref for e in p_collide.transcript.turns[0].entries], ['step-1', 'step-2', 'step-3'])
            self.assertEqual([e.ref for e in p_collide.transcript.turns[1].entries], ['new-1'])

        # 2. Break #46 guard: running_row_seq must use max() across out-of-order written steps so a zero-entry
        #    written step after out-of-order results keeps earlier unmapped entries when cut after that step.
        ag_m, sa_m = self._make_agent()
        sb_m = str(uuid4())
        ad_m = FakeIncrementalAdapter(self.work / 'native-home')
        ad_m.queue(sa_m, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='p1', kind='prompt', source='person'),
                NormalizedTurnMeta(id='p2', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),
                NormalizedRowRecord(native_row='c1', turn_id='p1', entries=(_call('c1', 'one'),)),
                NormalizedRowRecord(native_row='c2', turn_id='p1', entries=(_call('c2', 'two'),)),
                NormalizedRowRecord(native_row='r2', turn_id='p1', entries=(_res('r2', 'two'),)),
                NormalizedRowRecord(native_row='ctx', turn_id='p1',
                                    entries=(nt.Entry(body=nt.SessionContext(kind='environment', text='e'), role='harness', ref='ctx'),)),
                NormalizedRowRecord(native_row='r1', turn_id='p1', entries=(_res('r1', 'one'),)),
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('next', ref='p2'),)),
            ),
            state={'m': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_m):
            normalization.read_normalized(self.root, ag_m)
            # step-2=r1 (src_rs=6), step-3=r2 (src_rs=4), step-4=zero-entry (must get cum_row_seq=6, NOT 4!).
            boundary_m = NormalizedWriteBoundary(
                through='step-5',
                rows=(
                    WrittenRowLink(native_row='step-0', turn_index=0, entry_index=0, turn_id='p1'),
                    WrittenRowLink(native_row='step-1', turn_index=0, entry_index=1, turn_id='p1'),
                    WrittenRowLink(native_row='step-1', turn_index=0, entry_index=2, turn_id='p1'),
                    WrittenRowLink(native_row='step-2', turn_index=0, entry_index=5, turn_id='p1'),  # r1 (rs=6)
                    WrittenRowLink(native_row='step-3', turn_index=0, entry_index=3, turn_id='p1'),  # r2 (rs=4)
                    WrittenRowLink(native_row='step-4', turn_index=0, entry_index=None, turn_id='p1'),
                    WrittenRowLink(native_row='step-5', turn_index=1, entry_index=0, turn_id='p2'),
                ),
                state={'w': 1},
            )
            normalized_store.record_written_session(
                ag_m, source_harness='claude', source_native_id=sa_m, target_harness='claude',
                write_result=NormalizeWriteResult(native_id=sb_m, files=(), written=boundary_m),
            )
            props_m = read_json(ag_m / 'properties.json')
            write_json(ag_m / 'properties.json', {**props_m, 'native_session_id': sb_m})
            # Pin a target-named cause ('step-3' at wo=4, src_rs=4): cutting after step-2 (wo=3, cum_rs=6)
            # must drop an update caused by target name 'step-3' (reverting c2.unanswered to True).
            c2_ans = nt.Entry(body=nt.ToolCall(call_id='two', arguments=nt.ShellArgs(command='two'), unanswered=False), role='assistant', ref='c2')
            ad_m.queue(sb_m, NormalizeIncrementalResult(
                updates=(NormalizedEntryUpdate(native_row='step-1', part_index=1, entry=c2_ans, caused_by_row='step-3'),),
                state={'w': 2},
            ))
            p_m_ans = normalization.read_normalized(self.root, ag_m)
            by_ref_ans = {e.ref: e for t in p_m_ans.transcript.turns for e in t.entries}
            self.assertFalse(by_ref_ans['c2'].body.unanswered)

            ad_m.queue(sb_m, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(cut_after_row='step-4', cut_by_row='cut-m'),),
                state={'w': 3},
            ))
            p_m = normalization.read_normalized(self.root, ag_m)
            self.assertEqual([e.ref for t in p_m.transcript.turns for e in t.entries], ['p1', 'c1', 'c2', 'r1', 'r2', 'ctx'])
            # Now cut deeper at step-2 (wo=3, cum_rs=6): r2 at step-3 (wo=4, src_rs=4) AND its target-named
            # cause 'step-3' must both be dropped, reverting c2.unanswered back to True.
            ad_m.queue(sb_m, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(cut_after_row='step-2', cut_by_row='cut-m2'),),
                state={'w': 4},
            ))
            p_m2 = normalization.read_normalized(self.root, ag_m)
            entries_m2 = [e for t in p_m2.transcript.turns for e in t.entries]
            self.assertEqual([e.ref for e in entries_m2], ['p1', 'c1', 'c2', 'r1', 'ctx'])
            self.assertTrue({e.ref: e for e in entries_m2}['c2'].body.unanswered)

    def test_copy_matching_order_and_split_invariants(self):
        """Copy matching depends only on the matched row set across permutations, batch splits, and slice calls, never guessing owners by list order."""
        import itertools
        import shutil
        from multiverse.harnesses.types import SessionHandle

        class _KnownRowsBatchAdapter(FakeIncrementalAdapter):
            def __init__(
                self, home: Path, batches: tuple[tuple[str, ...], ...],
                first_batch_rewinds: tuple[NormalizedRewind, ...] = (),
            ):
                super().__init__(home)
                self._batches = batches
                self._first_batch_rewinds = first_batch_rewinds

            def normalize_incremental(self, request, *, reader=None):
                self.seen_requests.append(request)
                step = int((request.state or {}).get('step', 0))
                batch = self._batches[step]
                matched = tuple(r for r in batch if r in request.known_rows)
                fresh = tuple(r for r in batch if r not in request.known_rows)
                return NormalizeIncrementalResult(
                    rewinds=self._first_batch_rewinds if step == 0 else (),
                    matched_rows=matched,
                    matched_row_turns={r: ('t-ta' if r in ('t-only', 'ambig_ta') else 'step-1') for r in matched},
                    turns=tuple(NormalizedTurnMeta(id=f'f-{r}', kind='prompt', source='person') for r in fresh),
                    rows=tuple(
                        NormalizedRowRecord(native_row=r, turn_id=f'f-{r}', entries=(_prompt_entry(f'own-{r}', ref=r),))
                        for r in fresh
                    ),
                    state={'step': step + 1},
                    has_more=(step + 1 < len(self._batches)),
                )

        def _sync_copy(
            base_ag: Path, base_props: dict, batches: tuple[tuple[str, ...], ...],
            schedule: tuple[int | None, ...],
            *, first_batch_rewinds: tuple[NormalizedRewind, ...] = (),
        ):
            cid = str(uuid4())
            ag_dir = self.work / f'copy-run-{cid[:8]}'
            shutil.copytree(base_ag, ag_dir)
            write_json(ag_dir / 'properties.json', {**base_props, 'native_session_id': cid})
            ad = _KnownRowsBatchAdapter(self.work / 'native-home', batches, first_batch_rewinds=first_batch_rewinds)
            sess = SessionHandle.from_records(
                read_json(ag_dir / 'properties.json'), read_json(ag_dir / 'runtime.json'), ag_dir)
            idx = 0
            conv_id = None
            has_more = True
            while has_more:
                mb = schedule[min(idx, len(schedule) - 1)]
                conv_id, _, has_more = normalized_store.sync_session_slice(
                    self.root, ag_dir, ad, sess, max_batches=mb)
                idx += 1
            log_path = ag_dir / normalized_store.STORE_DIR / conv_id / 'log.jsonl'
            aliases: dict[str, str] = {}
            own_rows: set[str] = set()
            for line in log_path.read_text(encoding='utf-8').splitlines():
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get('native_id') != cid:
                    continue
                if rec.get('op') == 'alias':
                    aliases[rec['alias_row']] = rec['target_native_id']
                elif rec.get('op') == 'row':
                    own_rows.add(rec['native_row'])
            shutil.rmtree(ag_dir, ignore_errors=True)
            return conv_id, aliases, own_rows, ad.seen_requests

        def _split_seq(seq: tuple[str, ...], sizes: tuple[int, ...]) -> tuple[tuple[str, ...], ...]:
            out: list[tuple[str, ...]] = []
            pos = 0
            for sz in sizes:
                out.append(seq[pos:pos + sz])
                pos += sz
            return tuple(out)

        # Build one conversation with:
        #   - third session T (owns 't-only' and 'ambig_ta', FIRST in log order for 'ambig_ta'!),
        #   - source session A (written from T with written_link 'ambig_ta', plus own rows step-1..3),
        #   - written session B from A (owns written_links step-2, step-3, step-4, step-5 — NOT ambig_ta),
        # plus a second unrelated conversation with an overlapping row 'step-2'.
        ag, st = self._make_agent()
        sa, sb, s_other = str(uuid4()), str(uuid4()), str(uuid4())
        ad_setup = FakeIncrementalAdapter(self.work / 'native-home')
        ad_setup.queue(st, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='t-ta', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='t-only', turn_id='t-ta', entries=(_prompt_entry('t', ref='t-only'),)),
                NormalizedRowRecord(native_row='ambig_ta', turn_id='t-ta', entries=(_text_entry('ta-t', ref='ambig_ta'),)),
            ),
            state={'t': 1},
        ))
        props = read_json(ag / 'properties.json')
        with patch('multiverse.harnesses.load', return_value=ad_setup):
            normalization.read_normalized(self.root, ag)
            # Record A as written from T with written_link 'ambig_ta' so list_all_native_rows reports
            # 'ambig_ta': [T, A] (T first!), then append A's own rows step-1..3.
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=st, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=sa, files=(),
                    written=NormalizedWriteBoundary(
                        through='ambig_ta',
                        rows=(WrittenRowLink(native_row='ambig_ta', turn_index=0, entry_index=1, turn_id='t-ta'),),
                        state={'a': 0},
                    ),
                ),
            )
            write_json(ag / 'properties.json', {**props, 'native_session_id': sa})
            ad_setup.queue(sa, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='step-1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='step-1', turn_id='step-1', entries=(_prompt_entry('a1', ref='step-1'),)),
                    NormalizedRowRecord(native_row='step-2', turn_id='step-1', entries=(_text_entry('a2', ref='step-2'),)),
                    NormalizedRowRecord(native_row='step-3', turn_id='step-1', entries=(_text_entry('a3', ref='step-3'),)),
                ),
                state={'a': 1},
            ))
            normalization.read_normalized(self.root, ag)
            main_conv = normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=sa, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=sb, files=(),
                    written=NormalizedWriteBoundary(
                        through='step-5',
                        rows=(
                            WrittenRowLink(native_row='step-2', turn_index=1, entry_index=0, turn_id='step-1'),
                            WrittenRowLink(native_row='step-3', turn_index=1, entry_index=1, turn_id='step-1'),
                            WrittenRowLink(native_row='step-4', turn_index=1, entry_index=2, turn_id='step-1'),
                            WrittenRowLink(native_row='step-5', turn_index=1, entry_index=None, turn_id='step-1'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            # Second unrelated conversation also owns 'step-2' (multi-conversation ambiguity).
            write_json(ag / 'properties.json', {**props, 'native_session_id': s_other})
            ad_setup.queue(s_other, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='o1', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='step-2', turn_id='o1', entries=(_prompt_entry('other', ref='step-2'),)),),
                state={'o': 1},
            ))
            normalization.read_normalized(self.root, ag)
            # Sanity-check exact owner list order: ambig_ta has [T, A] with T first, step-2 has [A, B].
            with normalized_store._store_lock(ag, create=False) as sfd:
                with normalized_store._conv_handle(sfd, main_conv, create=False) as cfd:
                    pos = normalized_store._load_position(cfd, main_conv)
                    owners_check = normalized_store.normalized_index.list_all_native_rows(cfd, pos['log_offset'])
            self.assertEqual(owners_check['ambig_ta'], [st, sa])
            self.assertEqual(owners_check['step-2'], [sa, sb])
            self.assertEqual(owners_check['step-4'], [sb])
            self.assertEqual(owners_check['step-1'], [sa])

        schedules = ((None,), (1,), (2, 1), (1, None))

        # 1. 3-row copy of B: EVERY permutation (3! = 6) x EVERY split x EVERY call schedule -> identical aliases to B.
        for perm in itertools.permutations(('step-2', 'step-3', 'step-4')):
            for sizes in ((3,), (1, 2), (2, 1), (1, 1, 1)):
                for sched in schedules:
                    cid, aliases, own_rows, _ = _sync_copy(ag, props, _split_seq(perm, sizes), sched)
                    self.assertEqual(cid, main_conv)
                    self.assertEqual(aliases, {'step-2': sb, 'step-3': sb, 'step-4': sb}, msg=(perm, sizes, sched))
                    self.assertEqual(own_rows, set(), msg=(perm, sizes, sched))

        # 2. Larger 4-row copy of B: EVERY permutation (4! = 24) x multiple splits x call schedules -> identical aliases to B.
        for perm in itertools.permutations(('step-2', 'step-3', 'step-4', 'step-5')):
            for sizes in ((4,), (2, 2), (1, 3), (3, 1), (1, 1, 1, 1)):
                for sched in ((None,), (1,), (2, 1)):
                    cid, aliases, own_rows, _ = _sync_copy(ag, props, _split_seq(perm, sizes), sched)
                    self.assertEqual(cid, main_conv)
                    self.assertEqual(aliases, {'step-2': sb, 'step-3': sb, 'step-4': sb, 'step-5': sb},
                                     msg=(perm, sizes, sched))
                    self.assertEqual(own_rows, set(), msg=(perm, sizes, sched))

        # 3. Unproved ambiguous-only copy ({step-2, step-3}): EVERY permutation/split/schedule replays fresh with 0 aliases.
        for perm in itertools.permutations(('step-2', 'step-3')):
            for sizes in ((2,), (1, 1)):
                for sched in ((None,), (1,)):
                    cid, aliases, own_rows, _ = _sync_copy(ag, props, _split_seq(perm, sizes), sched)
                    self.assertNotEqual(cid, main_conv)
                    self.assertEqual(aliases, {}, msg=(perm, sizes, sched))
                    self.assertEqual(own_rows, {'step-2', 'step-3'}, msg=(perm, sizes, sched))

        # 4. Lifecycle's 3-row proved-owner + inherited fixture: step-4 (B), step-1 (A), step-2 (A & B).
        for batches in (
            (('step-4',), ('step-1',), ('step-2',)),
            (('step-4',), ('step-2',), ('step-1',)),
            (('step-4',), ('step-1', 'step-2')),
            (('step-2',), ('step-4',), ('step-1',)),
            (('step-2', 'step-4'), ('step-1',)),
        ):
            for sched in schedules:
                cid, aliases, own_rows, _ = _sync_copy(ag, props, batches, sched)
                self.assertEqual(cid, main_conv)
                self.assertEqual(aliases, {'step-4': sb, 'step-1': sa, 'step-2': sb}, msg=(batches, sched))
                self.assertEqual(own_rows, set(), msg=(batches, sched))

        # 5. Lifecycle's 3-row third-session ambiguity fixture: step-4 (B), step-1 (A), ambig_ta (T first, A second).
        #    - When B is proved (or no single owner is proved), ambig_ta has multiple non-B owners so it is omitted
        #      from known_rows and emitted fresh (never guessed as T by list order or A from copied_from_sessions).
        #    - Across ALL 6 permutations x ALL 4 splits x ALL 4 call schedules (96 runs): T is NEVER chosen, and
        #      one-call, max_batches=1, and mixed schedules produce identical (conv_id, aliases, own_rows).
        for batches in (
            (('step-4',), ('step-1',), ('ambig_ta',)),
            (('step-4',), ('ambig_ta',), ('step-1',)),
            (('step-4',), ('step-1', 'ambig_ta')),
            (('step-4', 'step-1'), ('ambig_ta',)),
        ):
            for sched in schedules:
                cid, aliases, own_rows, reqs = _sync_copy(ag, props, batches, sched)
                self.assertEqual(cid, main_conv)
                self.assertEqual(aliases, {'step-4': sb, 'step-1': sa}, msg=(batches, sched))
                self.assertEqual(own_rows, {'ambig_ta'}, msg=(batches, sched))
                for follow_req in reqs[1:]:
                    self.assertNotIn('ambig_ta', follow_req.known_rows, msg=(batches, sched))
        for perm in itertools.permutations(('step-4', 'step-1', 'ambig_ta')):
            for sizes in ((3,), (1, 2), (2, 1), (1, 1, 1)):
                batches = _split_seq(perm, sizes)
                baseline = None
                for sched in schedules:
                    cid, aliases, own_rows, _ = _sync_copy(ag, props, batches, sched)
                    self.assertNotIn(st, aliases.values(), msg=(perm, sizes, sched))
                    self.assertEqual(set(aliases) | own_rows, {'step-4', 'step-1', 'ambig_ta'}, msg=(perm, sizes, sched))
                    outcome = (cid == main_conv, aliases, own_rows)
                    if baseline is None:
                        baseline = outcome
                    else:
                        self.assertEqual(outcome, baseline, msg=(perm, sizes, sched))

        # 6. Explicit rewind naming B with BOTH step-4 and ambig_ta in the same batch: joining narrows away
        #    ambig_ta, so core replays from pre-copy state with narrowed known_rows instead of dropping ambig_ta.
        explicit_rw = (NormalizedRewind(source_native_id=sb, cut_after_row='step-4', cut_by_row='exp-cut'),)
        for batches, expected_aliases in (
            ((('step-4', 'ambig_ta'),), {'step-4': sb}),
            ((('step-4', 'ambig_ta'), ('step-1',)), {'step-4': sb, 'step-1': sa}),
        ):
            for sched in ((None,), (1,)):
                cid, aliases, own_rows, reqs = _sync_copy(
                    ag, props, batches, sched, first_batch_rewinds=explicit_rw)
                self.assertEqual(cid, main_conv)
                self.assertEqual(aliases, expected_aliases, msg=(batches, sched))
                self.assertEqual(own_rows, {'ambig_ta'}, msg=(batches, sched))
                self.assertIn('ambig_ta', reqs[0].known_rows)
                self.assertNotIn('ambig_ta', reqs[1].known_rows)

        # 7. Pure copy-of-copy (A owns r_a, C1 aliases r_a and owns r_c1): every permutation & split matches A and C1.
        ag_cc, cc_a = self._make_agent()
        cc_b = str(uuid4())
        ad_cc = FakeIncrementalAdapter(self.work / 'native-home')
        ad_cc.queue(cc_a, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r_a', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='r_a', turn_id='r_a', entries=(_prompt_entry('ra', ref='r_a'),)),),
            state={'a': 1},
        ))
        props_cc = read_json(ag_cc / 'properties.json')
        with patch('multiverse.harnesses.load', return_value=ad_cc):
            normalization.read_normalized(self.root, ag_cc)
            write_json(ag_cc / 'properties.json', {**props_cc, 'native_session_id': cc_b})
            ad_cc.queue(cc_b, NormalizeIncrementalResult(
                matched_rows=('r_a',),
                matched_row_turns={'r_a': 'r_a'},
                turns=(NormalizedTurnMeta(id='r_b', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='r_b', turn_id='r_b', entries=(_prompt_entry('rb', ref='r_b'),)),),
                state={'b': 1},
            ))
            normalization.read_normalized(self.root, ag_cc)
        for perm in itertools.permutations(('r_a', 'r_b')):
            for sizes in ((2,), (1, 1)):
                for sched in ((None,), (1,)):
                    _, aliases, own_rows, _ = _sync_copy(ag_cc, props_cc, _split_seq(perm, sizes), sched)
                    self.assertEqual(aliases, {'r_a': cc_a, 'r_b': cc_b}, msg=(perm, sizes, sched))
                    self.assertEqual(own_rows, set(), msg=(perm, sizes, sched))

    def test_vanished_turn_fast_path_recovers_middle_tail_and_legacy_unmapped_turns(self):
        """_find_vanished_turn_specs recovers middle-cleaned turns, tail-cleaned intra-turn order, and legacy unmapped written turns even when first_row survives."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _VanishedFastPathAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.view_override: dict[str, TranscriptView] = {}

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.view_override:
                    return self.view_override[session.native_id]
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))), context_from=0,
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

        ag, nid_m = self._make_agent()
        nid_lw = str(uuid4())
        props = read_json(ag / 'properties.json')
        ad = _VanishedFastPathAdapter(self.work / 'native-home')
        full_m = (
            RowFact(position='0', ref='m1', kind='user', label='prompt'),
            RowFact(position='1', ref='m1_a', kind='assistant', label='reply'),
            RowFact(position='2', ref='m2', kind='user', label='prompt'),
            RowFact(position='3', ref='m3', kind='user', label='prompt'),
        )
        ad.views[nid_m] = full_m
        ad.queue(nid_m, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='m1', kind='prompt', source='person'),
                NormalizedTurnMeta(id='m2', kind='prompt', source='person'),
                NormalizedTurnMeta(id='m3', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='m1', turn_id='m1', entries=(_prompt_entry('1', ref='m1'),)),
                NormalizedRowRecord(native_row='m1_a', turn_id='m1', entries=(_text_entry('1-reply', ref='m1_a'),)),
                NormalizedRowRecord(native_row='m2', turn_id='m2', entries=(_prompt_entry('2', ref='m2'),)),
                NormalizedRowRecord(native_row='m3', turn_id='m3', entries=(_prompt_entry('3', ref='m3'),)),
            ),
            state={'m': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            # (0) Paging an intact session pays _find_vanished_turn_specs once and serves page 2+ from the bounded cache.
            orig_find = normalized_store._find_vanished_turn_specs
            scan_calls = 0

            def _counting_find(*args, **kwargs):
                nonlocal scan_calls
                scan_calls += 1
                return orig_find(*args, **kwargs)

            with patch.object(normalized_store, '_find_vanished_turn_specs', side_effect=_counting_find):
                p1 = normalization.read_normalized(self.root, ag, limit=1)
                p2 = normalization.read_normalized(self.root, ag, after=p1.next, limit=1)
                p3 = normalization.read_normalized(self.root, ag, after=p2.next, limit=1)
                self.assertEqual([t.id for p in (p1, p2, p3) for t in p.transcript.turns], ['m1', 'm2', 'm3'])
                self.assertEqual(scan_calls, 1)
                # (1) Middle turn m2 is removed from the view while first_row (m1) and m3 survive -> cache misses and recovers m2.
                ad.views[nid_m] = (full_m[0], full_m[1], full_m[3])
                self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['m1', 'm2', 'm3'])
                self.assertEqual(scan_calls, 2)
                # (1b) Same middle cleanup with an unseen off-history row keeping len(all_view_row_ids) == row_count:
                #      cache misses on digest change and m2 is STILL recovered.
                ad.view_override[nid_m] = TranscriptView(
                    source=TranscriptSource(state='supported', home=ad.home, format='v', version='1'),
                    rows=(full_m[0], full_m[1], RowFact(position='2', ref='off-history', kind='user', label='prompt'), full_m[3]),
                    history=(0, 1, 3), context_from=0, tip='m3', gap=None, summary=None, history_version=5,
                )
                self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['m1', 'm2', 'm3'])
                self.assertEqual(scan_calls, 3)
                del ad.view_override[nid_m]
                # (1c) Memory bound: intact scan retains only fixed digest overhead (<= 512 B, no view sets),
                #      an oversized cleaned-up result is skipped instead of retained, and total cache bytes stay <= cap.
                normalized_store._clear_vanished_cache()
                ad.views[nid_m] = full_m
                normalization.read_normalized(self.root, ag)
                self.assertLessEqual(normalized_store._VANISHED_CACHE_BYTES, 512)
                ad.views[nid_m] = (full_m[0], full_m[1], full_m[3])
                with patch.object(normalized_store, '_VANISHED_CACHE_MAX_BYTES', 300):
                    before_oversized = scan_calls
                    self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['m1', 'm2', 'm3'])
                    self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['m1', 'm2', 'm3'])
                    self.assertEqual(scan_calls, before_oversized + 2)
                    self.assertLessEqual(normalized_store._VANISHED_CACHE_BYTES, 300)
                # Shared partial spec is counted once and bails out early past the cap; unpaired surrogates never break reads.
                shared_spec = ('t', tuple(f'r{i}' for i in range(10_000)), 1)
                self.assertIsNone(normalized_store._estimate_vanished_cache_bytes(
                    (), tuple((f'p{i}', shared_spec) for i in range(10_000)), limit=1024 * 1024,
                ))
                ad.view_override[nid_m] = TranscriptView(
                    source=TranscriptSource(state='supported', home=ad.home, format='v', version='1'),
                    rows=(full_m[0], full_m[1], RowFact(position='2', ref='bad-\ud800-ref', kind='user', label='prompt'), full_m[3]),
                    history=(0, 1, 3), context_from=0, tip='m3', gap=None, summary=None, history_version=6,
                )
                self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['m1', 'm2', 'm3'])
                del ad.view_override[nid_m]
            # (2) Tail row m1_a of turn m1 is removed while m1 survives -> entry order stays [m1, m1_a], never [m1_a, m1].
            ad.views[nid_m] = (full_m[0], full_m[2], full_m[3])
            p_tail = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.ref for e in p_tail.transcript.turns[0].entries], ['m1', 'm1_a'])
            # (3) Legacy written session (has_turn_refs=False) leaves m1 unmapped and writes only m2->lw2, m3->lw3:
            #     unmapped turn m1 stays visible even while lw2 and lw3 exist in the native view.
            ad.views[nid_m] = full_m
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_m, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_lw,
                    files=(NormalizedFile(path=f'sessions/{nid_lw}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='lw3',
                        rows=(
                            WrittenRowLink(native_row='lw2', turn_index=1, entry_index=0, turn_id='m2'),
                            WrittenRowLink(native_row='lw3', turn_index=2, entry_index=0, turn_id='m3'),
                        ),
                        state={'lw': 1},
                    ),
                ),
            )
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_lw})
            ad.views[nid_lw] = (
                RowFact(position='0', ref='lw2', kind='user', label='prompt'),
                RowFact(position='1', ref='lw3', kind='user', label='prompt'),
            )
            lw_view = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.id for t in lw_view.transcript.turns], ['m1', 'lw2', 'lw3'])
            self.assertEqual([e.ref for t in lw_view.transcript.turns for e in t.entries], ['m1', 'm1_a', 'm2', 'm3'])


    def test_partial_turn_cleanup_preserves_vanished_prefix_entries_and_turn_metadata(self):
        """Clean-up cutting inside a turn keeps vanished prefix entries, turn metadata, in_context split, and paging."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _CleanupViewAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.facts: tuple[RowFact, ...] = ()
                self.ctx_from: int = 0

            def transcript_view(self, session, *, tip=None, reader=None):
                history = tuple(range(len(self.facts)))
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=self.facts, history=history, context_from=self.ctx_from,
                    tip=self.facts[-1].ref if self.facts else None,
                    gap=None, summary=None, history_version=len(self.facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

        call_e = nt.Entry(
            body=nt.ToolCall(call_id='c1', arguments=nt.ShellArgs(command='ls'), unanswered=True),
            role='assistant', ref='c1',
        )
        res_e = nt.Entry(
            body=nt.ToolResult(
                call_id='c1', tool='shell',
                detail=nt.ShellDetail(state='completed', exit_code=0),
                content=(nt.TextPart(text='ok'),),
            ),
            role='harness', ref='r1',
        )
        comp_e = nt.Entry(
            body=nt.Compaction(summary='earlier summary', covers=()),
            role='harness', ref='cs',
        )

        # Case 1: 3 turns [t0, t1, t2]; clean-up removes t0 AND t1's prefix [p1, c1, r1], leaving [cb, cs, a1_post, p2, a2] with context_from=0.
        ag, nid = self._make_agent()
        ad = _CleanupViewAdapter(self.work / 'native-home')
        full_facts = (
            RowFact(position='0', ref='p0', kind='user', label='prompt'),
            RowFact(position='1', ref='a0', kind='assistant', label='reply'),
            RowFact(position='2', ref='p1', kind='user', label='prompt'),
            RowFact(position='3', ref='c1', kind='assistant', label='tool_call'),
            RowFact(position='4', ref='r1', kind='tool', label='tool_result'),
            RowFact(position='5', ref='cb', kind='system', label='compact_boundary'),
            RowFact(position='6', ref='cs', kind='system', label='compaction'),
            RowFact(position='7', ref='a1_post', kind='assistant', label='reply'),
            RowFact(position='8', ref='p2', kind='user', label='prompt'),
            RowFact(position='9', ref='a2', kind='assistant', label='reply'),
        )
        ad.facts = full_facts
        ad.ctx_from = 5
        ad.queue(nid, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='p0', kind='prompt', source='person', started_at='2026-12-13T00:00:00Z'),
                NormalizedTurnMeta(id='p1', kind='prompt', source='person', started_at='2026-12-13T00:01:00Z',
                                   model='claude-sonnet', effort='high'),
                NormalizedTurnMeta(id='p2', kind='prompt', source='person', started_at='2026-12-13T00:02:00Z'),
            ),
            rows=(
                NormalizedRowRecord(native_row='p0', turn_id='p0', entries=(_prompt_entry('first', ref='p0'),)),
                NormalizedRowRecord(native_row='a0', turn_id='p0', entries=(_text_entry('r0', ref='a0'),)),
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('second', ref='p1'),)),
                NormalizedRowRecord(native_row='c1', turn_id='p1', entries=(call_e,)),
                NormalizedRowRecord(native_row='r1', turn_id='p1', entries=(res_e,)),
                NormalizedRowRecord(native_row='cb', turn_id='p1', entries=()),
                NormalizedRowRecord(native_row='cs', turn_id='p1', entries=(comp_e,)),
                NormalizedRowRecord(native_row='a1_post', turn_id='p1', entries=(_text_entry('after comp', ref='a1_post'),)),
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('third', ref='p2'),)),
                NormalizedRowRecord(native_row='a2', turn_id='p2', entries=(_text_entry('r2', ref='a2'),)),
            ),
            updates=(NormalizedEntryUpdate(native_row='c1', unanswered=False, caused_by_row='r1'),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            before_page = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.id for t in before_page.transcript.turns], ['p0', 'p1', 'p2'])

            # Simulate Claude clean-up: rows before cb vanish, so cb is now at index 0 and context_from is 0.
            ad.facts = full_facts[5:]
            ad.ctx_from = 0
            after_page = normalization.read_normalized(self.root, ag)
            turns = after_page.transcript.turns
            self.assertEqual([t.id for t in turns], ['p0', 'p1', 'p2'])
            self.assertFalse(any(t.kind == 'preamble' for t in turns))
            self.assertEqual([e.ref for e in turns[0].entries], ['p0', 'a0'])
            self.assertFalse(turns[0].in_context)
            self.assertEqual((turns[1].kind, turns[1].source, turns[1].started_at, turns[1].model, turns[1].effort),
                             ('prompt', 'person', '2026-12-13T00:01:00Z', 'claude-sonnet', 'high'))
            self.assertEqual([e.ref for e in turns[1].entries], ['p1', 'c1', 'r1', 'cs', 'a1_post'])
            self.assertEqual([e.in_context for e in turns[1].entries], [False, False, False, True, True])
            self.assertFalse(turns[1].entries[1].body.unanswered)
            self.assertTrue(turns[1].in_context)
            self.assertEqual([e.ref for e in turns[2].entries], ['p2', 'a2'])
            self.assertTrue(turns[2].in_context)

            # Forward paging limit=1 across vanished + partially-vanished + normal turns.
            pg1 = normalization.read_normalized(self.root, ag, limit=1)
            pg2 = normalization.read_normalized(self.root, ag, after=pg1.next, limit=1)
            pg3 = normalization.read_normalized(self.root, ag, after=pg2.next, limit=1)
            self.assertEqual([pg1.transcript.turns[0].id, pg2.transcript.turns[0].id, pg3.transcript.turns[0].id],
                             ['p0', 'p1', 'p2'])
            self.assertEqual([e.ref for e in pg2.transcript.turns[0].entries], ['p1', 'c1', 'r1', 'cs', 'a1_post'])
            self.assertTrue(pg3.at_end)

            # Backward paging limit=1 and plain turn-ID cursors targeting the recovered turn ID 'p1'.
            back2 = normalization.read_normalized(self.root, ag, before=pg3.previous, limit=1)
            back1 = normalization.read_normalized(self.root, ag, before=back2.previous, limit=1)
            self.assertEqual([back2.transcript.turns[0].id, back1.transcript.turns[0].id], ['p1', 'p0'])
            self.assertTrue(back1.at_end)
            after_id = normalization.read_normalized(self.root, ag, after='p1', limit=1)
            before_id = normalization.read_normalized(self.root, ag, before='p1', limit=1)
            self.assertEqual(after_id.transcript.turns[0].id, 'p2')
            self.assertEqual(before_id.transcript.turns[0].id, 'p0')

        # Case 2: partially-vanished turn is the ONLY turn (no completely vanished turn before it).
        ag2, nid2 = self._make_agent()
        ad2 = _CleanupViewAdapter(self.work / 'native-home')
        only_facts = (
            RowFact(position='0', ref='p1', kind='user', label='prompt'),
            RowFact(position='1', ref='cb', kind='system', label='compact_boundary'),
            RowFact(position='2', ref='cs', kind='system', label='compaction'),
            RowFact(position='3', ref='a1_post', kind='assistant', label='reply'),
        )
        ad2.facts = only_facts
        ad2.ctx_from = 1
        ad2.queue(nid2, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person', started_at='2026-12-13T00:05:00Z'),),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('only', ref='p1'),)),
                NormalizedRowRecord(native_row='cb', turn_id='p1', entries=()),
                NormalizedRowRecord(native_row='cs', turn_id='p1', entries=(comp_e,)),
                NormalizedRowRecord(native_row='a1_post', turn_id='p1', entries=(_text_entry('done', ref='a1_post'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            ad2.facts = only_facts[1:]
            ad2.ctx_from = 0
            p_only = normalization.read_normalized(self.root, ag2)
            self.assertEqual(len(p_only.transcript.turns), 1)
            t_only = p_only.transcript.turns[0]
            self.assertEqual((t_only.id, t_only.kind, t_only.source), ('p1', 'prompt', 'person'))
            self.assertEqual([e.ref for e in t_only.entries], ['p1', 'cs', 'a1_post'])
            self.assertEqual([e.in_context for e in t_only.entries], [False, True, True])
            # Native info().start and info().end must resolve cleanly even with zero intact 'view' items!
            info2 = transcripts.info(self.root, ag2)
            after_end = normalization.read_normalized(self.root, ag2, after=info2.end)
            self.assertEqual(after_end.transcript.turns, ())
            self.assertTrue(after_end.at_end)
            before_end = normalization.read_normalized(self.root, ag2, before=info2.end)
            self.assertEqual([t.id for t in before_end.transcript.turns], ['p1'])
            after_start = normalization.read_normalized(self.root, ag2, after=info2.start)
            self.assertEqual([t.id for t in after_start.transcript.turns], ['p1'])
            before_start = normalization.read_normalized(self.root, ag2, before=info2.start)
            self.assertEqual(before_start.transcript.turns, ())
            self.assertTrue(before_start.at_end)

        # Case 3 (cleaned_typed.py shape): two stored turns u2 (prompt) and u4 (command) are BOTH partially
        # vanished, with their surviving rows split across the cleaned-up view's preamble AND a command group.
        # Each stored turn must recover its own ID/kind/metadata and rows once (no preamble merge, no duplicate u4).
        ag3, nid3 = self._make_agent()
        ad3 = _CleanupViewAdapter(self.work / 'native-home')
        typed_facts = (
            RowFact(position='0', ref='u0', kind='user', label='prompt'),
            RowFact(position='1', ref='u1', kind='assistant', label='reply'),
            RowFact(position='2', ref='u2', kind='user', label='prompt'),
            RowFact(position='3', ref='u3', kind='assistant', label='reply'),
            RowFact(position='4', ref='u4', kind='user', label='command'),
            RowFact(position='5', ref='u5', kind='system', label='compaction'),
            RowFact(position='6', ref='u7', kind='user', label='command'),
            RowFact(position='7', ref='u8', kind='system', label='output'),
            RowFact(position='8', ref='u10', kind='system', label='context'),
            RowFact(position='9', ref='u11', kind='user', label='prompt'),
            RowFact(position='10', ref='u12', kind='assistant', label='reply'),
        )
        ad3.facts = typed_facts
        ad3.ctx_from = 5
        env_e = nt.Entry(body=nt.SessionContext(kind='environment', text='in /work'), role='harness', ref='u10')
        ad3.queue(nid3, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='u0', kind='prompt', source='person'),
                NormalizedTurnMeta(id='u2', kind='prompt', source='person', model='m2'),
                NormalizedTurnMeta(id='u4', kind='command', source='person'),
                NormalizedTurnMeta(id='u11', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='u0', turn_id='u0', entries=(_prompt_entry('first', ref='u0'),)),
                NormalizedRowRecord(native_row='u1', turn_id='u0', entries=(_text_entry('one', ref='u1'),)),
                NormalizedRowRecord(native_row='u2', turn_id='u2', entries=(_prompt_entry('second', ref='u2'),)),
                NormalizedRowRecord(native_row='u3', turn_id='u2', entries=(_text_entry('two', ref='u3'),)),
                NormalizedRowRecord(native_row='u4', turn_id='u4', entries=(_prompt_entry('/compact', ref='u4'),)),
                NormalizedRowRecord(native_row='u5', turn_id='u4', entries=(nt.Entry(body=nt.Compaction(summary='sum', covers=()), role='harness', ref='u5'),)),
                NormalizedRowRecord(native_row='u7', turn_id='u4', entries=()),
                NormalizedRowRecord(native_row='u8', turn_id='u4', entries=(_text_entry('Compacted', ref='u8'),)),
                NormalizedRowRecord(native_row='u10', turn_id='u2', entries=(env_e,)),
                NormalizedRowRecord(native_row='u11', turn_id='u11', entries=(_prompt_entry('third', ref='u11'),)),
                NormalizedRowRecord(native_row='u12', turn_id='u11', entries=(_text_entry('three', ref='u12'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad3):
            normalization.read_normalized(self.root, ag3)
            # Clean-up drops u0..u4; remaining view groups are preamble [u5], command u7 [u7, u8, u10], prompt u11 [u11, u12]
            # (and also test when u10 sits directly in preamble alongside u5!).
            for cut_facts in (
                typed_facts[5:],
                (typed_facts[5], typed_facts[8], typed_facts[6], typed_facts[7], typed_facts[9], typed_facts[10]),
            ):
                ad3.facts = cut_facts
                ad3.ctx_from = 0
                p_typed = normalization.read_normalized(self.root, ag3)
                t_list = p_typed.transcript.turns
                self.assertEqual([(t.kind, t.id) for t in t_list],
                                 [('prompt', 'u0'), ('prompt', 'u2'), ('command', 'u4'), ('prompt', 'u11')])
                self.assertEqual([e.ref for e in t_list[0].entries], ['u0', 'u1'])
                self.assertFalse(t_list[0].in_context)
                self.assertEqual(t_list[1].model, 'm2')
                self.assertEqual([(e.ref, e.in_context) for e in t_list[1].entries],
                                 [('u2', False), ('u3', False), ('u10', True)])
                self.assertEqual([(e.ref, e.in_context) for e in t_list[2].entries],
                                 [('u4', False), ('u5', True), ('u8', True)])
                self.assertEqual([(e.ref, e.in_context) for e in t_list[3].entries],
                                 [('u11', True), ('u12', True)])

                # Forward and backward limit=1 paging across all 4 turns.
                fwd = []
                cur = None
                while True:
                    pg = normalization.read_normalized(self.root, ag3, after=cur, limit=1)
                    fwd.append(pg.transcript.turns[0].id)
                    if pg.at_end:
                        last_prev = pg.previous
                        break
                    cur = pg.next
                self.assertEqual(fwd, ['u0', 'u2', 'u4', 'u11'])
                bwd = ['u11']
                cur = last_prev
                while True:
                    pg = normalization.read_normalized(self.root, ag3, before=cur, limit=1)
                    bwd.append(pg.transcript.turns[0].id)
                    if pg.at_end:
                        break
                    cur = pg.previous
                self.assertEqual(list(reversed(bwd)), ['u0', 'u2', 'u4', 'u11'])

                # Per transcripts._turn_boundary, a raw row cursor stands after every turn whose first stored row
                # is at or before the cursor's row: u3 (rs=3 < u4's rs=4) advances to [u4, u11], while surviving
                # u10 (rs=8 > u4's rs=4, in overlapping turn u2) stands after u4 too -> [u11], matching pre-cleanup.
                u3_entry = next(e for e in t_list[1].entries if e.ref == 'u3')
                u10_entry = next(e for e in t_list[1].entries if e.ref == 'u10')
                u5_entry = next(e for e in t_list[2].entries if e.ref == 'u5')
                after_u3 = normalization.read_normalized(self.root, ag3, after=u3_entry.cursor)
                self.assertEqual([t.id for t in after_u3.transcript.turns], ['u4', 'u11'])
                before_u3 = normalization.read_normalized(self.root, ag3, before=u3_entry.cursor)
                self.assertEqual([t.id for t in before_u3.transcript.turns], ['u0', 'u2'])
                after_u10 = normalization.read_normalized(self.root, ag3, after=u10_entry.cursor)
                self.assertEqual([t.id for t in after_u10.transcript.turns], ['u11'])
                before_u10 = normalization.read_normalized(self.root, ag3, before=u10_entry.cursor)
                self.assertEqual([t.id for t in before_u10.transcript.turns], ['u0', 'u2', 'u4'])
                after_u5 = normalization.read_normalized(self.root, ag3, after=u5_entry.cursor)
                self.assertEqual([t.id for t in after_u5.transcript.turns], ['u11'])
                info3 = transcripts.info(self.root, ag3)
                after_end3 = normalization.read_normalized(self.root, ag3, after=info3.end)
                self.assertEqual(after_end3.transcript.turns, ())
                self.assertTrue(after_end3.at_end)
                before_end3 = normalization.read_normalized(self.root, ag3, before=info3.end)
                self.assertEqual([t.id for t in before_end3.transcript.turns], ['u0', 'u2', 'u4', 'u11'])

        # Case 4 (standalone /compact shape): a single partially-vanished command turn u4 whose surviving rows
        # are split by the cleaned-up view into preamble [u5] and command u7 [u7, u8] (no second partial turn).
        ag4, nid4 = self._make_agent()
        ad4 = _CleanupViewAdapter(self.work / 'native-home')
        solo_facts = (
            RowFact(position='0', ref='u0', kind='user', label='prompt'),
            RowFact(position='1', ref='u1', kind='assistant', label='reply'),
            RowFact(position='2', ref='u4', kind='user', label='command'),
            RowFact(position='3', ref='u5', kind='system', label='compaction'),
            RowFact(position='4', ref='u7', kind='user', label='command'),
            RowFact(position='5', ref='u8', kind='system', label='output'),
            RowFact(position='6', ref='u11', kind='user', label='prompt'),
            RowFact(position='7', ref='u12', kind='assistant', label='reply'),
        )
        ad4.facts = solo_facts
        ad4.ctx_from = 3
        ad4.queue(nid4, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='u0', kind='prompt', source='person'),
                NormalizedTurnMeta(id='u4', kind='command', source='person'),
                NormalizedTurnMeta(id='u11', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='u0', turn_id='u0', entries=(_prompt_entry('first', ref='u0'),)),
                NormalizedRowRecord(native_row='u1', turn_id='u0', entries=(_text_entry('one', ref='u1'),)),
                NormalizedRowRecord(native_row='u4', turn_id='u4', entries=(_prompt_entry('/compact', ref='u4'),)),
                NormalizedRowRecord(native_row='u5', turn_id='u4', entries=(nt.Entry(body=nt.Compaction(summary='sum', covers=()), role='harness', ref='u5'),)),
                NormalizedRowRecord(native_row='u7', turn_id='u4', entries=()),
                NormalizedRowRecord(native_row='u8', turn_id='u4', entries=(_text_entry('Compacted', ref='u8'),)),
                NormalizedRowRecord(native_row='u11', turn_id='u11', entries=(_prompt_entry('third', ref='u11'),)),
                NormalizedRowRecord(native_row='u12', turn_id='u11', entries=(_text_entry('three', ref='u12'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad4):
            normalization.read_normalized(self.root, ag4)
            ad4.facts = solo_facts[3:]
            ad4.ctx_from = 0
            p_solo = normalization.read_normalized(self.root, ag4)
            s_turns = p_solo.transcript.turns
            self.assertEqual([(t.kind, t.id) for t in s_turns], [('prompt', 'u0'), ('command', 'u4'), ('prompt', 'u11')])
            self.assertEqual([(e.ref, e.in_context) for e in s_turns[1].entries],
                             [('u4', False), ('u5', True), ('u8', True)])
            u5_solo = next(e for e in s_turns[1].entries if e.ref == 'u5')
            u8_solo = next(e for e in s_turns[1].entries if e.ref == 'u8')
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag4, after=u5_solo.cursor).transcript.turns], ['u11'])
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag4, after=u8_solo.cursor).transcript.turns], ['u11'])

    def test_copied_session_does_not_inherit_mode_rows_rewind_via_cut_by_row(self):
        """A copied session whose own branch continues past rows abandoned on its parent must never inherit a parent mode='rows' rewind via cut_by_row."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _RowsRewindAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))), context_from=0,
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        ag, nid_s1 = self._make_agent()
        nid_s2 = str(uuid4())
        props = read_json(ag / 'properties.json')
        ad = _RowsRewindAdapter(self.work / 'native-home')
        ad.views[nid_s1] = (
            RowFact(position='0', ref='r1', kind='user', label='prompt'),
            RowFact(position='1', ref='r2', kind='user', label='prompt'),
            RowFact(position='2', ref='r3', kind='user', label='prompt'),
        )
        ad.queue(nid_s1, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='r1', kind='prompt', source='person'),
                NormalizedTurnMeta(id='r2', kind='prompt', source='person'),
                NormalizedTurnMeta(id='r3', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('1', ref='r1'),)),
                NormalizedRowRecord(native_row='r2', turn_id='r2', entries=(_prompt_entry('2', ref='r2'),)),
                NormalizedRowRecord(native_row='r3', turn_id='r3', entries=(_prompt_entry('3', ref='r3'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            # S1 rewinds to r1->r4 with mode='rows' off_rows=(r2, r3) cut_by_row='r4'.
            ad.views[nid_s1] = (
                RowFact(position='0', ref='r1', kind='user', label='prompt'),
                RowFact(position='3', ref='r4', kind='user', label='prompt'),
            )
            ad.queue(nid_s1, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(off_rows=('r2', 'r3'), cut_by_row='r4'),),
                turns=(NormalizedTurnMeta(id='r4', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='r4', turn_id='r4', entries=(_prompt_entry('4', ref='r4'),)),),
                state={'s': 2},
            ))
            normalization.read_normalized(self.root, ag)

            # Fork S2 copies r1..r4, appends r5 on the r1->r2->r3 branch, and reports only off_rows=('r4',).
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_s2})
            ad.views[nid_s2] = (
                RowFact(position='0', ref='r1', kind='user', label='prompt'),
                RowFact(position='1', ref='r2', kind='user', label='prompt'),
                RowFact(position='2', ref='r3', kind='user', label='prompt'),
                RowFact(position='4', ref='r5', kind='user', label='prompt'),
            )
            ad.queue(nid_s2, NormalizeIncrementalResult(
                matched_rows=('r1', 'r2', 'r3', 'r4'),
                matched_row_turns={'r1': 'r1', 'r2': 'r2', 'r3': 'r3', 'r4': 'r4'},
                rewinds=(NormalizedRewind(off_rows=('r4',), cut_by_row='r5'),),
                turns=(NormalizedTurnMeta(id='r5', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='r5', turn_id='r5', entries=(_prompt_entry('5', ref='r5'),)),),
                state={'f': 1},
            ))
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['r1', 'r2', 'r3', 'r5'])
            ad.absent.add(nid_s2)
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['r1', 'r2', 'r3', 'r5'])

    def test_fork_made_while_tool_running_isolates_entry_updates_both_directions(self):
        """Tool results arriving in one fork do not mark shared calls answered in its sibling fork (view or store)."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _ForkViewAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...] | None] = {}

            def transcript_view(self, session, *, tip=None, reader=None):
                facts = self.views.get(session.native_id)
                if facts is None:
                    return TranscriptView(
                        source=TranscriptSource(
                            state='unavailable', home=self.home, reason='deleted', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))), context_from=0,
                    tip=facts[-1].ref if facts else None,
                    gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return self.views.get(session.native_id) is not None

        def _call(ref: str) -> nt.Entry:
            return nt.Entry(
                body=nt.ToolCall(call_id='call-1', arguments=nt.ShellArgs(command='sleep 1'), unanswered=True),
                role='assistant', ref=ref,
            )

        def _res(ref: str, text: str) -> nt.Entry:
            return nt.Entry(
                body=nt.ToolResult(
                    call_id='call-1', tool='shell',
                    detail=nt.ShellDetail(state='completed', exit_code=0),
                    content=(nt.TextPart(text=text),),
                ),
                role='harness', ref=ref,
            )

        # Direction 1: orig forks copy while c1 is unanswered; orig receives r_orig -> copy MUST stay unanswered=True.
        ag, orig = self._make_agent()
        copy_nid = str(uuid4())
        copy_after = str(uuid4())
        ad = _ForkViewAdapter(self.work / 'native-home')
        f_p1 = RowFact(position='0', ref='p1', kind='user', label='prompt')
        f_c1 = RowFact(position='1', ref='c1', kind='assistant', label='tool_call')
        f_ro = RowFact(position='2', ref='r_orig', kind='tool', label='tool_result')
        ad.views[orig] = (f_p1, f_c1)
        ad.views[copy_nid] = (f_p1, f_c1)
        ad.queue(orig, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),
                NormalizedRowRecord(native_row='c1', turn_id='p1', entries=(_call('c1'),)),
            ),
            state={'s': 1},
        ))
        ad.queue(copy_nid, NormalizeIncrementalResult(matched_rows=('p1', 'c1'), matched_row_turns={'p1': 'p1', 'c1': 'p1'}, state={'c': 1}))
        props = read_json(ag / 'properties.json')
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            write_json(ag / 'properties.json', {**props, 'native_session_id': copy_nid})
            p_copy_init = normalization.read_normalized(self.root, ag)
            self.assertTrue(p_copy_init.transcript.turns[0].entries[1].body.unanswered)

            # Now orig receives r_orig answering c1.
            write_json(ag / 'properties.json', {**props, 'native_session_id': orig})
            ad.views[orig] = (f_p1, f_c1, f_ro)
            ad.queue(orig, NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='r_orig', turn_id='p1', entries=(_res('r_orig', 'from-orig'),)),),
                updates=(NormalizedEntryUpdate(native_row='c1', unanswered=False, caused_by_row='r_orig'),),
                state={'s': 2},
            ))
            p_orig = normalization.read_normalized(self.root, ag)
            self.assertFalse(p_orig.transcript.turns[0].entries[1].body.unanswered)

            # Copy must STILL show c1 as unanswered=True on BOTH view-backed AND store-only reads!
            write_json(ag / 'properties.json', {**props, 'native_session_id': copy_nid})
            p_copy_view = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.ref for e in p_copy_view.transcript.turns[0].entries], ['p1', 'c1'])
            self.assertTrue(p_copy_view.transcript.turns[0].entries[1].body.unanswered)

            ad.views[copy_nid] = None
            p_copy_store = normalization.read_normalized(self.root, ag)
            self.assertTrue(p_copy_store.transcript.turns[0].entries[1].body.unanswered)

            # Written export of copy_nid also keeps c1 unanswered, and a post-write result in orig stays isolated.
            w_nid = str(uuid4())
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=copy_nid, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=w_nid, files=(),
                    written=NormalizedWriteBoundary(
                        through='w-c1',
                        rows=(
                            WrittenRowLink(native_row='w-p1', turn_index=0, entry_index=0, turn_id='p1'),
                            WrittenRowLink(native_row='w-c1', turn_index=0, entry_index=1, turn_id='p1'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            write_json(ag / 'properties.json', {**props, 'native_session_id': w_nid})
            p_w = normalization.read_normalized(self.root, ag)
            self.assertTrue(p_w.transcript.turns[0].entries[1].body.unanswered)

            # Control 1: fork made AFTER r_orig (matching p1, c1, r_orig) DOES see c1 as answered.
            ad.views[copy_after] = (f_p1, f_c1, f_ro)
            ad.queue(copy_after, NormalizeIncrementalResult(matched_rows=('p1', 'c1', 'r_orig'), matched_row_turns={'p1': 'p1', 'c1': 'p1', 'r_orig': 'p1'}, state={'ca': 1}))
            write_json(ag / 'properties.json', {**props, 'native_session_id': copy_after})
            p_after_view = normalization.read_normalized(self.root, ag)
            self.assertFalse(p_after_view.transcript.turns[0].entries[1].body.unanswered)
            ad.views[copy_after] = None
            p_after_store = normalization.read_normalized(self.root, ag)
            self.assertFalse(p_after_store.transcript.turns[0].entries[1].body.unanswered)

            # Control 2: orig itself keeps c1 answered even after r_orig vanishes from its native file.
            write_json(ag / 'properties.json', {**props, 'native_session_id': orig})
            ad.views[orig] = (f_p1, f_c1)
            p_orig_cleaned = normalization.read_normalized(self.root, ag)
            self.assertFalse(p_orig_cleaned.transcript.turns[0].entries[1].body.unanswered)

        # Direction 2: copy receives r_copy while orig still has no result -> orig MUST stay unanswered=True.
        ag2, orig2 = self._make_agent()
        copy2 = str(uuid4())
        ad2 = _ForkViewAdapter(self.work / 'native-home')
        f_rc = RowFact(position='2', ref='r_copy', kind='tool', label='tool_result')
        ad2.views[orig2] = (f_p1, f_c1)
        ad2.views[copy2] = (f_p1, f_c1, f_rc)
        ad2.queue(orig2, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),
                NormalizedRowRecord(native_row='c1', turn_id='p1', entries=(_call('c1'),)),
            ),
            state={'s': 1},
        ))
        ad2.queue(copy2, NormalizeIncrementalResult(
            matched_rows=('p1', 'c1'),
            matched_row_turns={'p1': 'p1', 'c1': 'p1'},
            rows=(NormalizedRowRecord(native_row='r_copy', turn_id='p1', entries=(_res('r_copy', 'from-copy'),)),),
            updates=(NormalizedEntryUpdate(native_row='c1', unanswered=False, caused_by_row='r_copy'),),
            state={'c': 1},
        ))
        props2 = read_json(ag2 / 'properties.json')
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': copy2})
            p_c2 = normalization.read_normalized(self.root, ag2)
            self.assertFalse(p_c2.transcript.turns[0].entries[1].body.unanswered)

            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': orig2})
            p_o2_view = normalization.read_normalized(self.root, ag2)
            self.assertTrue(p_o2_view.transcript.turns[0].entries[1].body.unanswered)
            ad2.views[orig2] = None
            p_o2_store = normalization.read_normalized(self.root, ag2)
            self.assertTrue(p_o2_store.transcript.turns[0].entries[1].body.unanswered)

        # Written session frozen at write time: a tool call answered by a zero-entry source row stays answered
        # (and turn metadata stays frozen) in the written session — across view, store-only, and re-export via
        # _load_session_active_turns_for_write — even after the source rewinds that completion row post-write.
        ag3, orig3 = self._make_agent()
        w3, w3_next = str(uuid4()), str(uuid4())
        ad3 = _ForkViewAdapter(self.work / 'native-home')
        f_rz = RowFact(position='2', ref='r_zero', kind='system', label='meta')
        f_wp1 = RowFact(position='0', ref='w-p1', kind='user', label='prompt')
        f_wc1 = RowFact(position='1', ref='w-c1', kind='assistant', label='tool_call')
        ad3.views[orig3] = (f_p1, f_c1, f_rz)
        ad3.views[w3] = (f_wp1, f_wc1)
        ad3.queue(orig3, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person', model='m-at-write'),),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),
                NormalizedRowRecord(native_row='c1', turn_id='p1', entries=(_call('c1'),)),
                NormalizedRowRecord(native_row='r_zero', turn_id='p1', entries=()),
            ),
            updates=(NormalizedEntryUpdate(native_row='c1', unanswered=False, caused_by_row='r_zero'),),
            state={'s': 1},
        ))
        props3 = read_json(ag3 / 'properties.json')
        with patch('multiverse.harnesses.load', return_value=ad3):
            p_o3_before = normalization.read_normalized(self.root, ag3)
            self.assertFalse(p_o3_before.transcript.turns[0].entries[1].body.unanswered)
            normalized_store.record_written_session(
                ag3, source_harness='claude', source_native_id=orig3, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=w3, files=(),
                    written=NormalizedWriteBoundary(
                        through='w-c1',
                        rows=(
                            WrittenRowLink(native_row='w-p1', turn_index=0, entry_index=0, turn_id='p1'),
                            WrittenRowLink(native_row='w-c1', turn_index=0, entry_index=1, turn_id='p1'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': w3})
            p_w3_before = normalization.read_normalized(self.root, ag3)
            self.assertFalse(p_w3_before.transcript.turns[0].entries[1].body.unanswered)
            self.assertEqual(p_w3_before.transcript.turns[0].model, 'm-at-write')

            # Post-write rewind + turn metadata change on source orig3 must NOT alter written session w3.
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': orig3})
            ad3.views[orig3] = (f_p1, f_c1)
            ad3.queue(orig3, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(cut_after_row='c1', cut_by_row='cut-zero'),),
                turns=(NormalizedTurnMeta(id='p1', model='m-after-write', caused_by_row='c1'),),
                state={'s': 2},
            ))
            p_o3_after = normalization.read_normalized(self.root, ag3)
            self.assertTrue(p_o3_after.transcript.turns[0].entries[1].body.unanswered)
            self.assertEqual(p_o3_after.transcript.turns[0].model, 'm-after-write')

            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': w3})
            p_w3_view = normalization.read_normalized(self.root, ag3)
            self.assertFalse(p_w3_view.transcript.turns[0].entries[1].body.unanswered)
            self.assertEqual(p_w3_view.transcript.turns[0].model, 'm-at-write')
            ad3.views[w3] = None
            p_w3_store = normalization.read_normalized(self.root, ag3)
            self.assertFalse(p_w3_store.transcript.turns[0].entries[1].body.unanswered)
            self.assertEqual(p_w3_store.transcript.turns[0].model, 'm-at-write')

            # Re-exporting w3 via record_written_session (_load_session_active_turns_for_write) ALSO preserves answered.
            normalized_store.record_written_session(
                ag3, source_harness='claude', source_native_id=w3, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=w3_next, files=(),
                    written=NormalizedWriteBoundary(
                        through='w2-c1',
                        rows=(
                            WrittenRowLink(native_row='w2-p1', turn_index=0, entry_index=0, turn_id='p1'),
                            WrittenRowLink(native_row='w2-c1', turn_index=0, entry_index=1, turn_id='p1'),
                        ),
                        state={'w2': 1},
                    ),
                ),
            )
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': w3_next})
            p_w3_next = normalization.read_normalized(self.root, ag3)
            self.assertFalse(p_w3_next.transcript.turns[0].entries[1].body.unanswered)

            # Control: a written session created AFTER orig3's rewind inherits unanswered=True (source as of write).
            w3_post = str(uuid4())
            normalized_store.record_written_session(
                ag3, source_harness='claude', source_native_id=orig3, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=w3_post, files=(),
                    written=NormalizedWriteBoundary(
                        through='wp-c1',
                        rows=(
                            WrittenRowLink(native_row='wp-p1', turn_index=0, entry_index=0, turn_id='p1'),
                            WrittenRowLink(native_row='wp-c1', turn_index=0, entry_index=1, turn_id='p1'),
                        ),
                        state={'wp': 1},
                    ),
                ),
            )
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': w3_post})
            p_w3_post = normalization.read_normalized(self.root, ag3)
            self.assertTrue(p_w3_post.transcript.turns[0].entries[1].body.unanswered)

    def test_reviewer_guards_watermark_launch_id_source_harness_rotate_flag_and_edge_cases(self):
        """Pins sync-path watermark, launch_id stopped proof, cross-harness source_harness, rotate flag fast path, and written/copy/cleanup edge guards."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptUnavailable, TranscriptView

        class _GuardAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path, *, harness_name: str = 'claude'):
                super().__init__(home)
                self.name = harness_name
                self.family = harness_name
                self.views: dict[str, tuple[RowFact, ...] | None] = {}
                self.sync_errors: dict[str, Exception] = {}

            def transcript_view(self, session, *, tip=None, reader=None):
                facts = self.views.get(session.native_id)
                if facts is None:
                    return TranscriptView(
                        source=TranscriptSource(
                            state='unavailable', home=self.home, reason='missing', retry=True, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))), context_from=0,
                    tip=facts[-1].ref if facts else None,
                    gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return self.views.get(session.native_id) is not None

            def normalize_incremental(self, request, *, reader=None):
                err = self.sync_errors.get(request.session.native_id)
                if err is not None:
                    raise err
                return super().normalize_incremental(request, reader=reader)

        # 1. Cross-harness moved conversation (claude -> codex): source_harness comes from the entry's owning
        #    session (not the read session) on view-backed, vanished, AND store-only reads; AND a written-only
        #    stopped session raises Retry when sync_session throws native_absent=True, retry=True (sync-path watermark).
        ag, src_nid = self._make_agent()
        tgt_nid = str(uuid4())
        ad_src = _GuardAdapter(self.work / 'native-home', harness_name='claude')
        ad_tgt = _GuardAdapter(self.work / 'native-home', harness_name='codex')
        ad_src.views[src_nid] = (RowFact(position='0', ref='s1', kind='user', label='prompt'),)
        ad_src.queue(src_nid, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='s1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='s1', turn_id='s1', entries=(_prompt_entry('from claude', ref='s1'),)),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_src):
            normalization.read_normalized(self.root, ag)
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=src_nid, target_harness='codex',
                write_result=NormalizeWriteResult(
                    native_id=tgt_nid, files=(),
                    written=NormalizedWriteBoundary(
                        through='w1',
                        rows=(WrittenRowLink(native_row='w1', turn_index=0, entry_index=0, turn_id='s1'),),
                        state={'w': 0},
                    ),
                ),
            )
        props = read_json(ag / 'properties.json')
        write_json(ag / 'properties.json', {**props, 'harness': 'codex', 'native_session_id': tgt_nid})
        # Sync-path has_watermark guard: target has ONLY written_link (no op='row') and stopped launch ->
        # refuses store fallback as non-retryable Unavailable (never permanent Retry).
        ad_tgt.sync_errors[tgt_nid] = TranscriptUnavailable('not written yet', state='unavailable', retry=True, native_absent=True)
        with patch('multiverse.harnesses.load', return_value=ad_tgt), \
             patch('multiverse.runtime.normalization._launch_proven_dead', return_value=True):
            with self.assertRaises(transcripts.Unavailable) as no_wm_err:
                normalization.read_normalized(self.root, ag)
            self.assertFalse(no_wm_err.exception.retry)
        ad_tgt.sync_errors.pop(tgt_nid, None)

        # Now codex appends its own turn t2 -> carried turn keeps source_harness='claude', new turn has 'codex'
        # across view-backed, vanished (cleaned-up), AND store-only reads!
        f_w1 = RowFact(position='0', ref='w1', kind='user', label='prompt')
        f_c2 = RowFact(position='1', ref='c2', kind='user', label='prompt')
        ad_tgt.views[tgt_nid] = (f_w1, f_c2)
        ad_tgt.queue(tgt_nid, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='c2', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='c2', turn_id='c2', entries=(_prompt_entry('from codex', ref='c2'),)),),
            state={'w': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_tgt):
            p_view = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.source_harness for t in p_view.transcript.turns], ['claude', 'codex'])

            # Clean-up removes w1 -> vanished carried turn STILL reports source_harness='claude',
            # AND since tgt_nid has no rotate aliases, _equivalent_row_ids is never called!
            ad_tgt.views[tgt_nid] = (f_c2,)
            with patch.object(normalized_store, '_equivalent_row_ids', side_effect=AssertionError('unexpected rotate lookup')):
                p_van = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.source_harness for t in p_van.transcript.turns], ['claude', 'codex'])

            # Store-only read (proven stopped, file gone) ALSO reports ['claude', 'codex']!
            ad_tgt.views[tgt_nid] = None
            with patch('multiverse.runtime.normalization._launch_proven_dead', return_value=True):
                p_store = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.source_harness for t in p_store.transcript.turns], ['claude', 'codex'])

            # 2. launch_id mismatch guard in _is_launch_proven_stopped: runtime has a DIFFERENT launch_id
            #    (or empty expected launch_id) with dead PID -> MUST return False (never trust another launch).
            from types import SimpleNamespace
            rt_cur = read_json(ag / 'runtime.json')
            write_json(ag / 'runtime.json', {**rt_cur, 'launch_id': 'different-launch'})
            snap_mismatch = SimpleNamespace(
                session=SimpleNamespace(launch_id='launch-1'),
                reader=SimpleNamespace(check=lambda: None),
            )
            snap_empty = SimpleNamespace(
                session=SimpleNamespace(launch_id=''),
                reader=SimpleNamespace(check=lambda: None),
            )
            with patch('multiverse.runtime.normalization._launch_proven_dead', return_value=True):
                self.assertFalse(normalization._is_launch_proven_stopped(ag, snap_mismatch))
                self.assertFalse(normalization._is_launch_proven_stopped(ag, snap_empty))
                snap_match = SimpleNamespace(
                    session=SimpleNamespace(launch_id='different-launch'),
                    reader=SimpleNamespace(check=lambda: None),
                )
                self.assertTrue(normalization._is_launch_proven_stopped(ag, snap_match))
            write_json(ag / 'runtime.json', rt_cur)

        # 3. Copy of written session (written_from_session is None -> relies on any(wo) in _resolve_tid):
        #    appending a colliding turn_id='s1' stays a separate turn from carried 's1'.
        copy_w = str(uuid4())
        write_json(ag / 'properties.json', {**props, 'harness': 'codex', 'native_session_id': copy_w})
        ad_tgt.views[copy_w] = None
        ad_tgt.queue(copy_w, NormalizeIncrementalResult(
            matched_rows=('w1',),
            matched_row_turns={'w1': 's1'},
            turns=(NormalizedTurnMeta(id='s1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='cw-new', turn_id='s1', entries=(_prompt_entry('new s1', ref='cw-new'),)),),
            state={'cw': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_tgt), \
             patch('multiverse.runtime.normalization._launch_proven_dead', return_value=True):
            p_cw = normalization.read_normalized(self.root, ag)
            self.assertEqual(len(p_cw.transcript.turns), 2)
            self.assertEqual([e.ref for e in p_cw.transcript.turns[0].entries], ['s1'])
            self.assertEqual([e.ref for e in p_cw.transcript.turns[1].entries], ['cw-new'])

        # 4. written_max_row_seq guard + _written_as row_seq match + rotate_alias_key rebuild +
        #    unsorted missing rows in a half cleaned-up turn sorted by (row_seq, part_index, seq).
        ag_e, orig_e = self._make_agent()
        w_e = str(uuid4())
        ad_e = _GuardAdapter(self.work / 'native-home', harness_name='claude')
        call_open = nt.Entry(
            body=nt.ToolCall(call_id='open-1', arguments=nt.ShellArgs(command='ls'), unanswered=True),
            role='assistant', ref='c-open',
        )
        ad_e.views[orig_e] = (
            RowFact(position='0', ref='p1', kind='user', label='prompt'),
            RowFact(position='1', ref='c-open', kind='assistant', label='tool_call'),
        )
        ad_e.queue(orig_e, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),
                NormalizedRowRecord(native_row='c-open', turn_id='p1', entries=(call_open,)),
            ),
            state={'e': 1},
        ))
        props_e = read_json(ag_e / 'properties.json')
        with patch('multiverse.harnesses.load', return_value=ad_e):
            normalization.read_normalized(self.root, ag_e)
            normalized_store.record_written_session(
                ag_e, source_harness='claude', source_native_id=orig_e, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=w_e, files=(),
                    written=NormalizedWriteBoundary(
                        through='w-c',
                        rows=(
                            WrittenRowLink(native_row='w-p', turn_index=0, entry_index=0, turn_id='p1'),
                            WrittenRowLink(native_row='w-c', turn_index=0, entry_index=1, turn_id='p1'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            # Post-write zero-entry completion row in orig_e (row_seq > written_max_row_seq) must NOT answer w_e!
            ad_e.views[orig_e] = (
                RowFact(position='0', ref='p1', kind='user', label='prompt'),
                RowFact(position='1', ref='c-open', kind='assistant', label='tool_call'),
                RowFact(position='2', ref='r-late', kind='system', label='meta'),
            )
            ad_e.queue(orig_e, NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='r-late', turn_id='p1', entries=()),),
                updates=(NormalizedEntryUpdate(native_row='c-open', unanswered=False, caused_by_row='r-late'),),
                state={'e': 2},
            ))
            self.assertFalse(normalization.read_normalized(self.root, ag_e).transcript.turns[0].entries[1].body.unanswered)
            write_json(ag_e / 'properties.json', {**props_e, 'native_session_id': w_e})
            ad_e.views[w_e] = (
                RowFact(position='0', ref='w-p', kind='user', label='prompt'),
                RowFact(position='1', ref='w-c', kind='assistant', label='tool_call'),
            )
            self.assertTrue(normalization.read_normalized(self.root, ag_e).transcript.turns[0].entries[1].body.unanswered)

        # Half cleaned-up turn with out-of-order stored turn_rows (late insert on earlier zero-entry row):
        # entries must come out in (row_seq, part_index, seq) order, not turn_rows insertion order.
        ag_u, nid_u = self._make_agent()
        ad_u = _GuardAdapter(self.work / 'native-home', harness_name='claude')
        u_facts = (
            RowFact(position='0', ref='p1', kind='user', label='prompt'),
            RowFact(position='1', ref='r-early', kind='assistant', label='reply'),
            RowFact(position='2', ref='r-mid', kind='assistant', label='reply'),
            RowFact(position='3', ref='r-surv', kind='assistant', label='reply'),
        )
        ad_u.views[nid_u] = u_facts
        ad_u.queue(
            nid_u,
            NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),
                    NormalizedRowRecord(native_row='r-early', turn_id='p1', entries=()),  # row_seq=2, entry added later!
                    NormalizedRowRecord(native_row='r-mid', turn_id='p1', entries=(_text_entry('mid', ref='r-mid'),)),  # row_seq=3
                    NormalizedRowRecord(native_row='r-surv', turn_id='p1', entries=(_text_entry('surv', ref='r-surv'),)),  # row_seq=4
                ),
                updates=(
                    NormalizedEntryUpdate(native_row='r-early', part_index=0, turn_id='p1',
                                          entry=_text_entry('early', ref='r-early')),
                ),
                state={'u': 1},
            ),
        )
        with patch('multiverse.harnesses.load', return_value=ad_u):
            normalization.read_normalized(self.root, ag_u)
            ad_u.views[nid_u] = (u_facts[3],)
            p_u = normalization.read_normalized(self.root, ag_u)
            self.assertEqual([e.ref for e in p_u.transcript.turns[0].entries], ['p1', 'r-early', 'r-mid', 'r-surv'])

    def test_renamed_host_terminal_runtime_and_complete_cleanup_proves_stopped_for_store_fallback(self):
        """A foreign/renamed hostname still proves stopped for read-only fallback when terminal runtime matches a validated complete cleanup.json."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptUnavailable, TranscriptView

        class _ForeignHostAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.absent = False

            def transcript_view(self, session, *, tip=None, reader=None):
                if self.absent:
                    return TranscriptView(
                        source=TranscriptSource(
                            state='unavailable', home=self.home, reason='gone', retry=True, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = (RowFact(position='0', ref='p1', kind='user', label='prompt'),)
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=(0,), context_from=0, tip='p1', gap=None, summary=None, history_version=1,
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return not self.absent

            def normalize_incremental(self, request, *, reader=None):
                if self.absent:
                    raise TranscriptUnavailable('gone', state='unavailable', retry=True, native_absent=True)
                return super().normalize_incremental(request, reader=reader)

        ag, nid = self._make_agent()
        ad = _ForeignHostAdapter(self.work / 'native-home')
        ad.queue(nid, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('saved', ref='p1'),)),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)

            # Simulate native file cleaned up AND runtime recorded under an older/renamed hostname.
            ad.absent = True
            rt = {
                'launch_id': 'launch-old-host',
                'host': 'renamed-mac.local',
                'state': 'stopped',
                'status': 'idle',
                'runner_pid': 999999,
            }
            write_json(ag / 'runtime.json', rt)
            # Without cleanup.json, foreign host cannot be proven stopped -> Retry (for both 'stopped' and 'dormant').
            self.assertFalse(normalization._launch_proven_dead(rt))
            for no_cleanup_state in ('stopped', 'dormant'):
                write_json(ag / 'runtime.json', {**rt, 'state': no_cleanup_state})
                with self.assertRaises(transcripts.Retry):
                    normalization.read_normalized(self.root, ag)
            write_json(ag / 'runtime.json', rt)

            cleanup_path = ag / 'launches' / 'launch-old-host' / 'cleanup.json'
            cleanup_path.parent.mkdir(parents=True, exist_ok=True)
            # Special file (FIFO) or symlink at cleanup.json must fail non-blocking -> Retry (never hang!).
            if hasattr(os, 'mkfifo'):
                os.mkfifo(cleanup_path)
                try:
                    with self.assertRaises(transcripts.Retry):
                        normalization.read_normalized(self.root, ag)
                finally:
                    cleanup_path.unlink()
            decoy = self.work / 'decoy-cleanup.json'
            good_cleanup = {
                'schema': 1, 'launch_id': 'launch-old-host', 'state': 'complete',
                'pid': 123, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
            }
            write_json(decoy, good_cleanup)
            cleanup_path.symlink_to(decoy)
            try:
                with self.assertRaises(transcripts.Retry):
                    normalization.read_normalized(self.root, ag)
            finally:
                cleanup_path.unlink()

            # Non-complete or mismatched cleanup.json -> still Retry.
            for bad_cleanup in (
                {'schema': 1, 'launch_id': 'launch-old-host', 'state': 'active', 'pid': 123, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z'},
                {'schema': 1, 'launch_id': 'launch-old-host', 'state': 'complete', 'pid': 123, 'errors': ['err'], 'completed_at': '2026-12-13T00:00:00Z'},
                {'schema': 1, 'launch_id': 'launch-old-host', 'state': 'failed', 'pid': 123, 'errors': ['err'], 'completed_at': '2026-12-13T00:00:00Z'},
                {'schema': 1, 'launch_id': 'wrong-launch', 'state': 'complete', 'pid': 123, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z'},
                {'schema': 1, 'launch_id': 'launch-old-host', 'state': 'complete', 'pid': 123, 'errors': [], 'completed_at': ''},
            ):
                write_json(cleanup_path, bad_cleanup)
                with self.assertRaises(transcripts.Retry):
                    normalization.read_normalized(self.root, ag)

            # Valid complete cleanup.json with NON-terminal or damaged unhashable runtime state ('running', []) -> Retry!
            write_json(cleanup_path, good_cleanup)
            for bad_state in ('running', []):
                write_json(ag / 'runtime.json', {**rt, 'state': bad_state})
                with self.assertRaises(transcripts.Retry):
                    normalization.read_normalized(self.root, ag)

            # Terminal runtime ('stopped', 'failed', or recorded 'dormant') + validated complete cleanup.json -> serves store!
            for term_state in ('stopped', 'failed', 'dormant'):
                write_json(ag / 'runtime.json', {**rt, 'state': term_state})
                page = normalization.read_normalized(self.root, ag)
                self.assertEqual([t.id for t in page.transcript.turns], ['p1'])
                # Host check in _launch_proven_dead stays strict for actions.
                self.assertFalse(normalization._launch_proven_dead({**rt, 'state': term_state}))

    def test_cleanup_stored_preamble_and_idless_rows_keep_unique_turn_ids_and_finite_paging(self):
        """ID-less rows after clean-up never keep a duplicate preamble alive and follow the nearest preceding named row."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _CleanupIdlessAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.facts: tuple[RowFact, ...] = ()
                self.ctx_from: int = 0

            def transcript_view(self, session, *, tip=None, reader=None):
                history = tuple(range(len(self.facts)))
                last_ref = next((f.ref for f in reversed(self.facts) if f.ref is not None), None)
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=self.facts, history=history, context_from=self.ctx_from,
                    tip=last_ref, gap=None, summary=None, history_version=len(self.facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

        def _page_forward(ag: Path) -> list[tuple[str, tuple[str | None, ...]]]:
            out: list[tuple[str, tuple[str | None, ...]]] = []
            at = None
            for _ in range(12):
                p = normalization.read_normalized(self.root, ag, **({'after': at} if at else {}), limit=1)
                out.extend((t.id, tuple(e.ref for e in t.entries)) for t in p.transcript.turns)
                at = p.next
                if p.at_end:
                    return out
            self.fail(f'Forward limit=1 paging did not terminate: {out}')

        def _page_backward(ag: Path) -> list[tuple[str, tuple[str | None, ...]]]:
            out: list[tuple[str, tuple[str | None, ...]]] = []
            at = transcripts.info(self.root, ag).end
            for _ in range(12):
                p = normalization.read_normalized(self.root, ag, before=at, limit=1)
                out.extend((t.id, tuple(e.ref for e in t.entries)) for t in reversed(p.transcript.turns))
                at = p.previous
                if p.at_end:
                    return list(reversed(out))
            self.fail(f'Backward limit=1 paging did not terminate: {out}')

        comp_e = nt.Entry(body=nt.Compaction(summary='One task', covers=()), role='harness', ref='cs')
        env_e = nt.Entry(body=nt.SessionContext(kind='environment', text='You are in /work'), role='harness', ref='u0')

        # The three cleaned_preamble.py shapes:
        # 1. context before first prompt, no ID-less title row
        # 2. context before first prompt + ID-less ai-title row after compaction
        # 3. leading command + reply before first prompt + ID-less ai-title row after compaction
        for case_name, leading_command, with_title in (
            ('context_only', False, False),
            ('context_with_title', False, True),
            ('command_with_title', True, True),
        ):
            ag, nid = self._make_agent()
            ad = _CleanupIdlessAdapter(self.work / 'native-home')
            facts: list[RowFact] = []
            rows: list[NormalizedRowRecord] = []
            if leading_command:
                facts.extend([
                    RowFact(position='0', ref='c0', kind='system', label='meta'),
                    RowFact(position='1', ref='c1', kind='user', label='other'),
                    RowFact(position='2', ref='a0', kind='assistant', label='reply'),
                ])
                rows.extend([
                    NormalizedRowRecord(native_row='c0', turn_id='preamble', entries=()),
                    NormalizedRowRecord(native_row='c1', turn_id='preamble', entries=(_prompt_entry('/cost', ref='c1'),)),
                    NormalizedRowRecord(native_row='a0', turn_id='preamble', entries=(_text_entry('Zero', ref='a0'),)),
                ])
            else:
                facts.append(RowFact(position='0', ref='u0', kind='system', label='context'))
                rows.append(NormalizedRowRecord(native_row='u0', turn_id='preamble', entries=(env_e,)))

            base = len(facts)
            facts.extend([
                RowFact(position=str(base), ref='p1', kind='user', label='prompt'),
                RowFact(position=str(base + 1), ref='r1', kind='assistant', label='reply'),
                RowFact(position=str(base + 2), ref='cb', kind='system', label='compact_boundary'),
                RowFact(position=str(base + 3), ref='cs', kind='system', label='compaction'),
            ])
            cut = base + 2
            rows.extend([
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('First', ref='p1'),)),
                NormalizedRowRecord(native_row='r1', turn_id='p1', entries=(_text_entry('One', ref='r1'),)),
                NormalizedRowRecord(native_row='cb', turn_id='p1', entries=()),
                NormalizedRowRecord(native_row='cs', turn_id='p1', entries=(comp_e,)),
            ])
            title_idx_after_cut: int | None = None
            if with_title:
                title_idx_after_cut = len(facts) - cut
                facts.append(RowFact(position=str(len(facts)), ref=None, kind='system', label='ai-title'))
            p2_pos = len(facts)
            facts.extend([
                RowFact(position=str(p2_pos), ref='p2', kind='user', label='prompt'),
                RowFact(position=str(p2_pos + 1), ref='r2', kind='assistant', label='reply'),
            ])
            rows.extend([
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('Second', ref='p2'),)),
                NormalizedRowRecord(native_row='r2', turn_id='p2', entries=(_text_entry('Two', ref='r2'),)),
            ])

            ad.facts = tuple(facts)
            ad.ctx_from = cut
            ad.queue(nid, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='preamble', kind='preamble', source='harness'),
                    NormalizedTurnMeta(id='p1', kind='prompt', source='person'),
                    NormalizedTurnMeta(id='p2', kind='prompt', source='person'),
                ),
                rows=tuple(rows),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad):
                whole_before = normalization.read_normalized(self.root, ag)
                expected = [(t.id, tuple(e.ref for e in t.entries)) for t in whole_before.transcript.turns]
                self.assertEqual([tid for tid, _ in expected], ['preamble', 'p1', 'p2'], msg=case_name)

                # Clean-up removes every row before compact_boundary `cb`.
                ad.facts = tuple(facts[cut:])
                ad.ctx_from = 0
                whole_after = normalization.read_normalized(self.root, ag)
                got = [(t.id, tuple(e.ref for e in t.entries)) for t in whole_after.transcript.turns]
                self.assertEqual(got, expected, msg=case_name)
                self.assertEqual(len({t.id for t in whole_after.transcript.turns}), len(whole_after.transcript.turns))
                self.assertEqual(_page_forward(ag), expected, msg=case_name)
                self.assertEqual(_page_backward(ag), expected, msg=case_name)

                # Native row cursor on the ID-less ai-title row attaches to preceding partial turn p1.
                if title_idx_after_cut is not None:
                    loaded = transcripts._load(self.root, ag, tip=None)
                    title_cursor = transcripts._cursor(loaded, title_idx_after_cut, history=True)
                    after_title = normalization.read_normalized(self.root, ag, after=title_cursor)
                    self.assertEqual([t.id for t in after_title.transcript.turns], ['p2'], msg=case_name)

        # Case 4: BOTH preamble and p1 completely vanished (partial_by_view_row is empty) while an ID-less
        # ai-title row sits alone before p2 (and also when p2 has not arrived yet with info().end).
        ag4, nid4 = self._make_agent()
        ad4 = _CleanupIdlessAdapter(self.work / 'native-home')
        full4 = (
            RowFact(position='0', ref='u0', kind='system', label='context'),
            RowFact(position='1', ref='p1', kind='user', label='prompt'),
            RowFact(position='2', ref='r1', kind='assistant', label='reply'),
            RowFact(position='3', ref=None, kind='system', label='ai-title'),
            RowFact(position='4', ref='p2', kind='user', label='prompt'),
            RowFact(position='5', ref='r2', kind='assistant', label='reply'),
        )
        ad4.facts = full4
        ad4.ctx_from = 0
        ad4.queue(nid4, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='preamble', kind='preamble', source='harness'),
                NormalizedTurnMeta(id='p1', kind='prompt', source='person'),
                NormalizedTurnMeta(id='p2', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='u0', turn_id='preamble', entries=(env_e,)),
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('First', ref='p1'),)),
                NormalizedRowRecord(native_row='r1', turn_id='p1', entries=(_text_entry('One', ref='r1'),)),
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('Second', ref='p2'),)),
                NormalizedRowRecord(native_row='r2', turn_id='p2', entries=(_text_entry('Two', ref='r2'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad4):
            before4 = normalization.read_normalized(self.root, ag4)
            expected4 = [(t.id, tuple(e.ref for e in t.entries)) for t in before4.transcript.turns]

            # Leave only [ai-title, p2, r2]: no duplicate preamble, finite paging both ways.
            ad4.facts = full4[3:]
            after4 = normalization.read_normalized(self.root, ag4)
            self.assertEqual([(t.id, tuple(e.ref for e in t.entries)) for t in after4.transcript.turns], expected4)
            self.assertEqual(_page_forward(ag4), expected4)
            self.assertEqual(_page_backward(ag4), expected4)

            # Leave ONLY [ai-title] (zero surviving named rows): info().end must not replay vanished turns.
            ad4.facts = (full4[3],)
            info4 = transcripts.info(self.root, ag4)
            after_end4 = normalization.read_normalized(self.root, ag4, after=info4.end)
            self.assertEqual(after_end4.transcript.turns, ())
            self.assertTrue(after_end4.at_end)
            before_end4 = normalization.read_normalized(self.root, ag4, before=info4.end)
            self.assertEqual([t.id for t in before_end4.transcript.turns], ['preamble', 'p1', 'p2'])

            # Genuinely empty provider view (rows=(), history=()) with fully vanished stored turns:
            # info().end has p=None, b='end' and must still sit after all vanished turns (not return 0).
            ad4.facts = ()
            info_empty = transcripts.info(self.root, ag4)
            after_empty_end = normalization.read_normalized(self.root, ag4, after=info_empty.end)
            self.assertEqual(after_empty_end.transcript.turns, ())
            self.assertTrue(after_empty_end.at_end)
            before_empty_end = normalization.read_normalized(self.root, ag4, before=info_empty.end)
            self.assertEqual([t.id for t in before_empty_end.transcript.turns], ['preamble', 'p1', 'p2'])
            after_empty_start = normalization.read_normalized(self.root, ag4, after=info_empty.start)
            self.assertEqual([t.id for t in after_empty_start.transcript.turns], ['preamble', 'p1', 'p2'])
            before_empty_start = normalization.read_normalized(self.root, ag4, before=info_empty.start)
            self.assertEqual(before_empty_start.transcript.turns, ())
            self.assertTrue(before_empty_start.at_end)

        # Case 5: vanished turn A starts with a zero-entry anchor row (k=='row') at row_seq 1, turn B has an entry
        # at row_seq 2, and turn A has its entry at row_seq 3. Recovery must preserve order [A, B], not [B, A].
        ag5, nid5 = self._make_agent()
        ad5 = _CleanupIdlessAdapter(self.work / 'native-home')
        full5 = (
            RowFact(position='0', ref='a_anchor', kind='system', label='meta'),
            RowFact(position='1', ref='b1', kind='user', label='prompt'),
            RowFact(position='2', ref='a_entry', kind='assistant', label='reply'),
            RowFact(position='3', ref='c1', kind='user', label='prompt'),
        )
        ad5.facts = full5
        ad5.queue(nid5, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='turn_a', kind='preamble', source='harness'),
                NormalizedTurnMeta(id='b1', kind='prompt', source='person'),
                NormalizedTurnMeta(id='c1', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='a_anchor', turn_id='turn_a', entries=()),
                NormalizedRowRecord(native_row='b1', turn_id='b1', entries=(_prompt_entry('B', ref='b1'),)),
                NormalizedRowRecord(native_row='a_entry', turn_id='turn_a', entries=(_text_entry('A', ref='a_entry'),)),
                NormalizedRowRecord(native_row='c1', turn_id='c1', entries=(_prompt_entry('C', ref='c1'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad5):
            normalization.read_normalized(self.root, ag5)
            # Clean-up removes a_anchor, b1, a_entry, leaving only c1.
            ad5.facts = (full5[3],)
            after5 = normalization.read_normalized(self.root, ag5)
            self.assertEqual([t.id for t in after5.transcript.turns], ['turn_a', 'b1', 'c1'])

    def test_cleaned_entry_cursors_match_pre_cleanup_and_validate_stored_cursors(self):
        """Every entry cursor handed out after clean-up (store-only norm: or overlapping view row) matches pre-cleanup."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _CursorCleanupAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.facts: tuple[RowFact, ...] = ()
                self.ctx_from: int = 0
                self.refs_reused: bool = False

            def transcript_view(self, session, *, tip=None, reader=None):
                history = tuple(range(len(self.facts)))
                last_ref = next((f.ref for f in reversed(self.facts) if f.ref is not None), None)
                return TranscriptView(
                    source=TranscriptSource(
                        state='supported', home=self.home, format='v', version='1',
                        refs_reused=self.refs_reused,
                    ),
                    rows=self.facts, history=history, context_from=self.ctx_from,
                    tip=last_ref, gap=None, summary=None, history_version=len(self.facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

        ag, nid = self._make_agent()
        ad = _CursorCleanupAdapter(self.work / 'native-home')
        # Overlapping turns: command u4 starts inside prompt u2, and u10 (belonging to u2) sits after u4/u5/u8.
        full_facts = (
            RowFact(position='10', ref='u0', kind='user', label='prompt'),
            RowFact(position='20', ref='u1', kind='assistant', label='reply'),
            RowFact(position='30', ref='u2', kind='user', label='prompt'),
            RowFact(position='40', ref='u3', kind='assistant', label='reply'),
            RowFact(position='50', ref='u4', kind='user', label='command'),
            RowFact(position='60', ref='u5', kind='system', label='compaction'),
            RowFact(position='70', ref='u8', kind='system', label='output'),
            RowFact(position='80', ref='u10', kind='system', label='context'),
            RowFact(position='90', ref='u11', kind='user', label='prompt'),
            RowFact(position='100', ref='u12', kind='assistant', label='reply'),
        )
        ad.facts = full_facts
        ad.ctx_from = 5
        env_e = nt.Entry(body=nt.SessionContext(kind='environment', text='in /work'), role='harness', ref='u10')
        ad.queue(nid, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='u0', kind='prompt', source='person'),
                NormalizedTurnMeta(id='u2', kind='prompt', source='person'),
                NormalizedTurnMeta(id='u4', kind='command', source='person'),
                NormalizedTurnMeta(id='u11', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='u0', turn_id='u0', entries=(_prompt_entry('first', ref='u0'),)),
                NormalizedRowRecord(native_row='u1', turn_id='u0', entries=(_text_entry('one', ref='u1'),)),
                NormalizedRowRecord(native_row='u2', turn_id='u2', entries=(_prompt_entry('second', ref='u2'),)),
                NormalizedRowRecord(native_row='u3', turn_id='u2', entries=(_text_entry('two', ref='u3'),)),
                NormalizedRowRecord(native_row='u4', turn_id='u4', entries=(_prompt_entry('/compact', ref='u4'),)),
                NormalizedRowRecord(native_row='u5', turn_id='u4', entries=(nt.Entry(body=nt.Compaction(summary='sum', covers=()), role='harness', ref='u5'),)),
                NormalizedRowRecord(native_row='u8', turn_id='u4', entries=(_text_entry('Compacted', ref='u8'),)),
                NormalizedRowRecord(native_row='u10', turn_id='u2', entries=(env_e,)),
                NormalizedRowRecord(native_row='u11', turn_id='u11', entries=(_prompt_entry('third', ref='u11'),)),
                NormalizedRowRecord(native_row='u12', turn_id='u11', entries=(_text_entry('three', ref='u12'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            pre_page = normalization.read_normalized(self.root, ag)
            pre_answers: dict[tuple[str, str], tuple[list[str], str]] = {}
            for t in pre_page.transcript.turns:
                for e in t.entries:
                    for side in ('after', 'before'):
                        p = normalization.read_normalized(self.root, ag, **{side: e.cursor})
                        pre_answers[(e.ref, side)] = ([x.id for x in p.transcript.turns], e.cursor)

            # Simulate clean-up rewriting file starting at u5 with fresh positions (old offsets gone).
            ad.facts = tuple(
                RowFact(position=str(i), ref=f.ref, kind=f.kind, label=f.label)
                for i, f in enumerate(full_facts[5:])
            )
            ad.ctx_from = 0
            post_page = normalization.read_normalized(self.root, ag)
            stored_only_cursors: dict[str, str] = {}

            # 1. Every entry cursor handed out after clean-up (both store-only norm: and in-file overlapping rows)
            # must match pre-cleanup for BOTH after= and before=.
            for t in post_page.transcript.turns:
                for e in t.entries:
                    if e.ref in ('u0', 'u1', 'u2', 'u3', 'u4'):
                        stored_only_cursors[e.ref] = e.cursor
                    for side in ('after', 'before'):
                        want_ids, old_cursor = pre_answers[(e.ref, side)]
                        got_page = normalization.read_normalized(self.root, ag, **{side: e.cursor})
                        self.assertEqual([x.id for x in got_page.transcript.turns], want_ids, msg=(e.ref, side))

                        # 2. Pre-cleanup cursor for a vanished (only-stored) entry must NOT lose its resume!
                        if e.ref in ('u0', 'u1', 'u2', 'u3', 'u4'):
                            with self.assertRaises(transcripts.Changed) as cm:
                                normalization.read_normalized(self.root, ag, **{side: old_cursor})
                            self.assertEqual(cm.exception.reason, 'rewritten', msg=(e.ref, side))
                            self.assertIsNotNone(cm.exception.resume, msg=(e.ref, side))
                            resumed = normalization.read_normalized(self.root, ag, **{side: cm.exception.resume})
                            self.assertEqual([x.id for x in resumed.transcript.turns], want_ids, msg=(e.ref, side))

            # 3. With refs_reused=True, pre-cleanup cursor must NOT be looked up by ref in the store (resume=None).
            ad.refs_reused = True
            _, old_u2_cur = pre_answers[('u2', 'after')]
            with self.assertRaises(transcripts.Changed) as cm_rr:
                normalization.read_normalized(self.root, ag, after=old_u2_cur)
            self.assertEqual(cm_rr.exception.reason, 'rewritten')
            self.assertIsNone(cm_rr.exception.resume)
            ad.refs_reused = False

            # 4. Page the cleaned-up session forward entry-by-entry using each turn's entry cursors.
            seen_turns: list[str] = []
            cur = None
            for _ in range(10):
                pg = normalization.read_normalized(self.root, ag, **({'after': cur} if cur else {}), limit=1)
                if not pg.transcript.turns:
                    break
                turn_here = pg.transcript.turns[0]
                seen_turns.append(turn_here.id)
                cur = turn_here.entries[0].cursor
                if pg.at_end:
                    break
            self.assertEqual(seen_turns, ['u0', 'u2', 'u4', 'u11'])

            # 5. Validate norm: cursor security checks (foreign agent, wrong generation, explicit generation, malformed).
            u2_norm_cur = stored_only_cursors['u2']
            saved_u2 = transcripts._unpack(u2_norm_cur, transcripts.CURSOR_PREFIX)
            foreign_cur = transcripts._pack(transcripts.CURSOR_PREFIX, {**saved_u2, 'a': 'other-agent'})
            with self.assertRaises(ValueError):
                normalization.read_normalized(self.root, ag, after=foreign_cur)
            wrong_gen_cur = transcripts._pack(transcripts.CURSOR_PREFIX, {**saved_u2, 'g': 'other-gen'})
            with self.assertRaises(transcripts.Changed) as cm_gen:
                normalization.read_normalized(self.root, ag, after=wrong_gen_cur)
            self.assertEqual(cm_gen.exception.reason, 'replaced')
            with self.assertRaises(ValueError):
                normalization.read_normalized(self.root, ag, after=wrong_gen_cur, generation=post_page.generation)
            bad_pos_cur = transcripts._pack(transcripts.CURSOR_PREFIX, {**saved_u2, 'p': 'norm:bad:0'})
            with self.assertRaises(ValueError):
                normalization.read_normalized(self.root, ag, after=bad_pos_cur)

            # 6. A norm: cursor whose row was rewound must raise Changed('diverged') with a working resume.
            ad.facts = tuple(
                RowFact(position=str(i), ref=f.ref, kind=f.kind, label=f.label)
                for i, f in enumerate((full_facts[5], full_facts[6], RowFact(position='99', ref='u13', kind='user', label='prompt')))
            )
            ad.queue(nid, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='u13', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='u13', turn_id='u13', entries=(_prompt_entry('rewound branch', ref='u13'),)),),
                rewinds=(NormalizedRewind(off_rows=('u2', 'u3', 'u10', 'u11', 'u12')),),
                state={'s': 2},
            ))
            with self.assertRaises(transcripts.Changed) as cm_div:
                normalization.read_normalized(self.root, ag, after=u2_norm_cur)
            self.assertEqual(cm_div.exception.reason, 'diverged')
            self.assertIsNotNone(cm_div.exception.resume)
            resumed_div = normalization.read_normalized(self.root, ag, after=cm_div.exception.resume)
            self.assertEqual([t.id for t in resumed_div.transcript.turns], ['u4', 'u13'])

            # 7. Store-only read also accepts raw entry cursor (target_ref lookup unpacks 5-tuple cleanly).
            _, old_u0_cur = pre_answers[('u0', 'after')]
            ad.transcript_view = lambda session, *, tip=None, reader=None: TranscriptView(
                source=TranscriptSource(state='unavailable', home=ad.home, reason='gone', retry=False, native_absent=True),
                rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
            )
            store_after_u0 = normalization.read_normalized(self.root, ag, after=old_u0_cur)
            self.assertEqual([t.id for t in store_after_u0.transcript.turns], ['u4', 'u13'])

    def test_new_conversation_clears_known_rows_for_subsequent_batches_in_same_call(self):
        """Opening a fresh conversation on batch 1 clears known_rows so later batches in the same call never drop shared rows."""
        ag, nid_fork = self._make_agent()
        nid_orig = str(uuid4())
        ad = FakeIncrementalAdapter(self.work / 'native-home')

        # Fork is stored first in the agent's store, owning the shared row `r_shared`.
        ad.queue(nid_fork, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='t_shared', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='r_shared', turn_id='t_shared', entries=(_prompt_entry('shared', ref='r_shared'),)),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            fork_page = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.id for t in fork_page.transcript.turns], ['t_shared'])

        # Switch agent to the original session: syncs across two batches in ONE call; batch 1 has only its own row
        # (matches nothing -> opens a new conversation), and batch 2 encounters `r_shared`.
        props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
        props['native_session_id'] = nid_orig
        write_json(ag / 'properties.json', props)

        orig_seen_known: list[frozenset[str]] = []

        def _orig_incremental(request, *, reader=None):
            if request.session.native_id != nid_orig:
                return NormalizeIncrementalResult(state=request.state)
            orig_seen_known.append(frozenset(request.known_rows))
            if not request.state:
                return NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='t_first', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='r_first', turn_id='t_first', entries=(_prompt_entry('first', ref='r_first'),)),),
                    has_more=True,
                    state={'b': 1},
                )
            if request.state == {'b': 1}:
                if 'r_shared' in request.known_rows:
                    return NormalizeIncrementalResult(matched_rows=('r_shared',), matched_row_turns={'r_shared': 't_shared'}, has_more=False, state={'b': 2})
                return NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='t_shared', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='r_shared', turn_id='t_shared', entries=(_prompt_entry('shared', ref='r_shared'),)),),
                    has_more=False,
                    state={'b': 2},
                )
            return NormalizeIncrementalResult(state=request.state)

        ad.normalize_incremental = _orig_incremental
        with patch('multiverse.harnesses.load', return_value=ad):
            orig_page = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.id for t in orig_page.transcript.turns], ['t_first', 't_shared'])
            self.assertIn('r_shared', orig_seen_known[0])
            self.assertEqual(orig_seen_known[1], frozenset())

    def test_written_session_details_and_reviewer_guard_rows(self):
        """Written-session copies keep source details/causes, prefer meta_tid, rebuild rotate keys, and sync partial rows."""
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView

        class _MultiViewAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                if tip is not None:
                    cut = next((i + 1 for i, f in enumerate(facts) if f.ref == tip), len(facts))
                    history = tuple(range(cut))
                else:
                    history = tuple(range(len(facts)))
                last_ref = facts[history[-1]].ref if history else None
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=history, context_from=0, tip=last_ref,
                    gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        # 1. Should-fix 1 + Test row 1: copy C of written session W (from S) inherits S's turn details
        #    (model, started_at, usage) on view-backed and store-only reads, ignores post-write updates on S,
        #    and resolves _written_as causes across copied_from_sessions when reading C at an older tip.
        ag, nid_s = self._make_agent()
        nid_w = str(uuid4())
        nid_c = str(uuid4())
        ad = _MultiViewAdapter(self.work / 'native-home')
        call_e = nt.Entry(
            body=nt.ToolCall(call_id='c1', arguments=nt.ShellArgs(command='ls'), unanswered=True),
            role='assistant', ref='s_c1',
        )
        res_e = nt.Entry(
            body=nt.ToolResult(
                call_id='c1', tool='shell',
                detail=nt.ShellDetail(state='completed', exit_code=0),
                content=(nt.TextPart(text='ok'),),
            ),
            role='harness', ref='s_r1',
        )
        ad.views[nid_s] = (
            RowFact(position='0', ref='s_p1', kind='user', label='prompt'),
            RowFact(position='1', ref='s_c1', kind='assistant', label='tool_call'),
            RowFact(position='2', ref='s_r1', kind='tool', label='tool_result'),
        )
        ad.queue(nid_s, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(
                id='s_p1', kind='prompt', source='person',
                started_at='2026-12-13T00:00:00Z', model='claude-sonnet',
                usage=nt.TokenUsage(input_tokens=11, output_tokens=7),
            ),),
            rows=(
                NormalizedRowRecord(native_row='s_p1', turn_id='s_p1', entries=(_prompt_entry('go', ref='s_p1'),)),
                NormalizedRowRecord(native_row='s_c1', turn_id='s_p1', entries=(call_e,)),
                NormalizedRowRecord(native_row='s_r1', turn_id='s_p1', entries=(res_e,)),
            ),
            updates=(NormalizedEntryUpdate(native_row='s_c1', unanswered=False, caused_by_row='s_r1'),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)

            # Write W from S (mapping s_p1 -> w_p1, s_c1 -> w_c1, s_r1 -> w_r1).
            write_res = NormalizeWriteResult(
                native_id=nid_w,
                files=(NormalizedFile(path=f'sessions/{nid_w}.jsonl', content=b'{}\n'),),
                written=NormalizedWriteBoundary(
                    through='w_r1',
                    rows=(
                        WrittenRowLink(native_row='w_p1', turn_index=0, entry_index=0),
                        WrittenRowLink(native_row='w_c1', turn_index=0, entry_index=1),
                        WrittenRowLink(native_row='w_r1', turn_index=0, entry_index=2),
                    ),
                    state={'w': 1},
                ),
            )
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_s, target_harness='claude', write_result=write_res,
            )

            # Append a post-write detail update on S: must NOT leak into W or copy C!
            ad.views[nid_s] = (*ad.views[nid_s], RowFact(position='3', ref='s_later', kind='assistant', label='reply'))
            ad.queue(nid_s, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='s_p1', model='post-write-model'),),
                rows=(NormalizedRowRecord(native_row='s_later', turn_id='s_p1', entries=(_text_entry('later', ref='s_later'),)),),
                state={'s': 2},
            ))
            normalization.read_normalized(self.root, ag)

            # Switch to copy C matching W's written rows and adding its own turn c_p2.
            props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_c})
            ad.views[nid_c] = (
                RowFact(position='0', ref='w_p1', kind='user', label='prompt'),
                RowFact(position='1', ref='w_c1', kind='assistant', label='tool_call'),
                RowFact(position='2', ref='w_r1', kind='tool', label='tool_result'),
                RowFact(position='3', ref='c_p2', kind='user', label='prompt'),
            )
            ad.queue(nid_c, NormalizeIncrementalResult(
                matched_rows=('w_p1', 'w_c1', 'w_r1'),
                matched_row_turns={'w_p1': 's_p1', 'w_c1': 's_p1', 'w_r1': 's_p1'},
                turns=(NormalizedTurnMeta(id='c_p2', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='c_p2', turn_id='c_p2', entries=(_prompt_entry('after copy', ref='c_p2'),)),),
                state={'c': 1},
            ))
            # View-backed read on copy C: keeps S's model, started_at, usage (not post-write-model); call is answered.
            c_full = normalization.read_normalized(self.root, ag)
            t1_view = c_full.transcript.turns[0]
            self.assertEqual((t1_view.model, t1_view.started_at), ('claude-sonnet', '2026-12-13T00:00:00Z'))
            self.assertIsNotNone(t1_view.usage)
            self.assertEqual((t1_view.usage.input_tokens, t1_view.usage.output_tokens), (11, 7))
            self.assertFalse(t1_view.entries[1].body.unanswered)

            # Test row 1: reading copy C at tip='w_c1' (before w_r1) must resolve _written_as via copied W -> unanswered=True!
            c_tip = normalization.read_normalized(self.root, ag, tip='w_c1')
            self.assertTrue(c_tip.transcript.turns[0].entries[1].body.unanswered)

            # Store-only read on copy C: also keeps S's turn details!
            ad.absent.add(nid_c)
            c_store = normalization.read_normalized(self.root, ag)
            t1_store = c_store.transcript.turns[0]
            self.assertEqual((t1_store.model, t1_store.started_at), ('claude-sonnet', '2026-12-13T00:00:00Z'))
            self.assertEqual((t1_store.usage.input_tokens, t1_store.usage.output_tokens), (11, 7))

            # Re-export W2 written from native fork C (origin S -> written W -> fork C -> re-export W2):
            # W2 must still inherit S's turn details (model, started_at, usage) on view-backed and store-only reads,
            # while ignoring post-reexport updates on C!
            ad.absent.discard(nid_c)
            nid_w2 = str(uuid4())
            write_res_reexport = NormalizeWriteResult(
                native_id=nid_w2,
                files=(NormalizedFile(path=f'sessions/{nid_w2}.jsonl', content=b'{}\n'),),
                written=NormalizedWriteBoundary(
                    through='re_p2',
                    rows=(
                        WrittenRowLink(native_row='re_p1', turn_index=0, entry_index=0),
                        WrittenRowLink(native_row='re_c1', turn_index=0, entry_index=1),
                        WrittenRowLink(native_row='re_r1', turn_index=0, entry_index=2),
                        WrittenRowLink(native_row='re_p2', turn_index=1, entry_index=0),
                    ),
                    state={'re': 1},
                ),
            )
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_c, target_harness='claude', write_result=write_res_reexport,
            )
            # Post-reexport detail update on C must NOT leak into W2!
            ad.views[nid_c] = (*ad.views[nid_c], RowFact(position='4', ref='c_later', kind='assistant', label='reply'))
            ad.queue(nid_c, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='s_p1', model='post-reexport-model'),),
                rows=(NormalizedRowRecord(native_row='c_later', turn_id='s_p1', entries=(_text_entry('c later', ref='c_later'),)),),
                state={'c': 2},
            ))
            normalization.read_normalized(self.root, ag)

            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w2})
            ad.views[nid_w2] = (
                RowFact(position='0', ref='re_p1', kind='user', label='prompt'),
                RowFact(position='1', ref='re_c1', kind='assistant', label='tool_call'),
                RowFact(position='2', ref='re_r1', kind='tool', label='tool_result'),
                RowFact(position='3', ref='re_p2', kind='user', label='prompt'),
            )
            ad.queue(nid_w2, NormalizeIncrementalResult(state={'re': 1}))
            w2_view = normalization.read_normalized(self.root, ag)
            t1_re_view = w2_view.transcript.turns[0]
            self.assertEqual((t1_re_view.model, t1_re_view.started_at), ('claude-sonnet', '2026-12-13T00:00:00Z'))
            self.assertEqual((t1_re_view.usage.input_tokens, t1_re_view.usage.output_tokens), (11, 7))
            self.assertFalse(t1_re_view.entries[1].body.unanswered)
            ad.absent.add(nid_w2)
            w2_store = normalization.read_normalized(self.root, ag)
            t1_re_store = w2_store.transcript.turns[0]
            self.assertEqual((t1_re_store.model, t1_re_store.started_at), ('claude-sonnet', '2026-12-13T00:00:00Z'))
            self.assertEqual((t1_re_store.usage.input_tokens, t1_re_store.usage.output_tokens), (11, 7))

        # 2. Should-fix 2: written session W whose view turn ID ('step-5') collides with a DIFFERENT source turn
        #    ('step-5', model-five) while its stored meta_tid is 'step-4' (model-four) must pick model-four!
        ag2, nid_s2 = self._make_agent()
        nid_w2 = str(uuid4())
        ad2 = _MultiViewAdapter(self.work / 'native-home')
        ad2.views[nid_s2] = (
            RowFact(position='0', ref='step-4', kind='user', label='prompt'),
            RowFact(position='1', ref='step-5', kind='user', label='prompt'),
        )
        ad2.queue(nid_s2, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='step-4', kind='prompt', source='person', model='model-four'),
                NormalizedTurnMeta(id='step-5', kind='prompt', source='person', model='model-five'),
            ),
            rows=(
                NormalizedRowRecord(native_row='step-4', turn_id='step-4', entries=(_prompt_entry('four', ref='step-4'),)),
                NormalizedRowRecord(native_row='step-5', turn_id='step-5', entries=(_prompt_entry('five', ref='step-5'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            write_res2 = NormalizeWriteResult(
                native_id=nid_w2,
                files=(NormalizedFile(path=f'sessions/{nid_w2}.jsonl', content=b'{}\n'),),
                written=NormalizedWriteBoundary(
                    through='step-6',
                    rows=(
                        WrittenRowLink(native_row='step-5', turn_index=0, entry_index=0),
                        WrittenRowLink(native_row='step-6', turn_index=1, entry_index=0),
                    ),
                    state={'w': 1},
                ),
            )
            normalized_store.record_written_session(
                ag2, source_harness='claude', source_native_id=nid_s2, target_harness='claude', write_result=write_res2,
            )
            props2 = json.loads((ag2 / 'properties.json').read_text(encoding='utf-8'))
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_w2})
            ad2.views[nid_w2] = (
                RowFact(position='0', ref='step-5', kind='user', label='prompt'),
                RowFact(position='1', ref='step-6', kind='user', label='prompt'),
            )
            ad2.queue(nid_w2, NormalizeIncrementalResult(state={'w': 1}))
            w2_page = normalization.read_normalized(self.root, ag2)
            self.assertEqual([t.model for t in w2_page.transcript.turns], ['model-four', 'model-five'])

        # 3. Test row 2: rotate_alias_key survives full rebuild_index so rotated causes still resolve at older tips.
        ag3, nid3 = self._make_agent()
        ad3 = _MultiViewAdapter(self.work / 'native-home')
        ad3.views[nid3] = (
            RowFact(position='0', ref='A:step-1', kind='user', label='prompt'),
            RowFact(position='1', ref='A:step-2', kind='assistant', label='tool_call'),
            RowFact(position='2', ref='A:step-3', kind='tool', label='tool_result'),
        )
        ad3.queue(nid3, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='A:step-1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='A:step-1', turn_id='A:step-1', entries=(_prompt_entry('go', ref='A:step-1'),)),
                NormalizedRowRecord(native_row='A:step-2', turn_id='A:step-1', entries=(call_e,)),
                NormalizedRowRecord(native_row='A:step-3', turn_id='A:step-1', entries=(res_e,)),
            ),
            updates=(NormalizedEntryUpdate(native_row='A:step-2', unanswered=False, caused_by_row='A:step-3'),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad3):
            normalization.read_normalized(self.root, ag3)
            # Rotate row IDs A:step-* -> B:step-* via row_aliases.
            ad3.views[nid3] = (
                RowFact(position='0', ref='B:step-1', kind='user', label='prompt'),
                RowFact(position='1', ref='B:step-2', kind='assistant', label='tool_call'),
                RowFact(position='2', ref='B:step-3', kind='tool', label='tool_result'),
            )
            ad3.queue(nid3, NormalizeIncrementalResult(
                row_aliases=(('B:step-1', 'A:step-1'), ('B:step-2', 'A:step-2'), ('B:step-3', 'A:step-3')),
                state={'s': 2},
            ))
            normalization.read_normalized(self.root, ag3)
            # Remove index.dat to force full rebuild_index on the next read.
            store_dir = ag3 / normalized_store.STORE_DIR
            idx_files = list(store_dir.glob('**/index.dat'))
            self.assertTrue(idx_files)
            for idx_file in idx_files:
                idx_file.unlink()
            # Reading at tip='B:step-2' (before B:step-3) requires rotate_alias_key to match A:step-3 <-> B:step-3.
            rot_tip = normalization.read_normalized(self.root, ag3, tip='B:step-2')
            self.assertTrue(rot_tip.transcript.turns[0].entries[1].body.unanswered)

        # 4. Test row 4: _find_missing_selected_rows checks rows of a 'partial' item even when the view tail is already synced.
        ag4, nid4 = self._make_agent()
        ad4 = _MultiViewAdapter(self.work / 'native-home')
        full4 = (
            RowFact(position='0', ref='p1_a', kind='system', label='context'),
            RowFact(position='1', ref='p1', kind='user', label='prompt'),
            RowFact(position='2', ref='p2', kind='user', label='prompt'),
        )
        ad4.views[nid4] = full4
        ad4.queue(nid4, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='p1', kind='prompt', source='person'),
                NormalizedTurnMeta(id='p2', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='p1_a', turn_id='p1', entries=(_text_entry('pre', ref='p1_a'),)),
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('first', ref='p1'),)),
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('second', ref='p2'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad4):
            normalization.read_normalized(self.root, ag4)
            # Clean-up removes p1_a so turn p1 is a 'partial' item; an unsynced row `a1_mid` appears inside p1
            # BEFORE already-synced tail `p2`. Bypassing read_stored's initial sync forces attempt 0 to detect
            # `a1_mid` via the 'partial' branch of _find_missing_selected_rows.
            ad4.views[nid4] = (
                RowFact(position='0', ref='p1', kind='user', label='prompt'),
                RowFact(position='1', ref='a1_mid', kind='assistant', label='reply'),
                RowFact(position='2', ref='p2', kind='user', label='prompt'),
            )
            ad4.queue(nid4, NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='a1_mid', turn_id='p1', entries=(_text_entry('mid', ref='a1_mid'),)),),
                state={'s': 2},
            ))
            loaded4 = transcripts._load(self.root, ag4, tip=None)
            conv_id4 = next(iter((json.loads((ag4 / normalized_store.STORE_DIR / 'conversations.json').read_text(encoding='utf-8'))['sessions']).values()))
            p4 = normalized_store._read_view_backed(
                loaded4, conv_id4, after=None, before=None, limit=1, max_bytes=transcripts.MAX_BYTES,
                tip=None, include_media=False,
            )
            self.assertEqual(p4.transcript.turns[0].id, 'p1')
            self.assertEqual([e.ref for e in p4.transcript.turns[0].entries], ['p1_a', 'p1', 'a1_mid'])

        # 5. Two-slice fork re-export: per-turn alias cutoffs on an intermediate fork hop must survive into exports.
        ag5, nid_src = self._make_agent()
        nid_fork = str(uuid4())
        nid_exp = str(uuid4())
        ad5 = _MultiViewAdapter(self.work / 'native-home')
        ad5.views[nid_src] = (
            RowFact(position='0', ref='t1', kind='user', label='prompt'),
            RowFact(position='1', ref='t2', kind='user', label='prompt'),
        )
        ad5.queue(nid_src, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='t1', kind='prompt', source='person', model='m1-old'),
                NormalizedTurnMeta(id='t2', kind='prompt', source='person', model='m2-old'),
            ),
            rows=(
                NormalizedRowRecord(native_row='t1', turn_id='t1', entries=(_prompt_entry('one', ref='t1'),)),
                NormalizedRowRecord(native_row='t2', turn_id='t2', entries=(_prompt_entry('two', ref='t2'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad5):
            normalization.read_normalized(self.root, ag5)
            # Fork slice 1 matches ONLY t1 (with has_more=True so copy_matching stays open).
            props5 = json.loads((ag5 / 'properties.json').read_text(encoding='utf-8'))
            write_json(ag5 / 'properties.json', {**props5, 'native_session_id': nid_fork})
            ad5.views[nid_fork] = (
                RowFact(position='0', ref='t1', kind='user', label='prompt'),
                RowFact(position='1', ref='t2', kind='user', label='prompt'),
            )
            ad5.queue(nid_fork, NormalizeIncrementalResult(matched_rows=('t1',), matched_row_turns={'t1': 't1'}, has_more=True, state={'f': 1}))
            fork_sess = SessionHandle.from_records(
                json.loads((ag5 / 'properties.json').read_text(encoding='utf-8')),
                json.loads((ag5 / 'runtime.json').read_text(encoding='utf-8')),
                ag5,
            )
            normalized_store.sync_session_slice(self.root, ag5, ad5, fork_sess, max_batches=1, blocking=True)

            # Source patches BOTH t1 and t2 between fork slice 1 and fork slice 2.
            write_json(ag5 / 'properties.json', {**props5, 'native_session_id': nid_src})
            ad5.queue(nid_src, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='t1', model='m1-new'),
                    NormalizedTurnMeta(id='t2', model='m2-new'),
                ),
                state={'s': 2},
            ))
            normalization.read_normalized(self.root, ag5)

            # Fork slice 2 now matches t2: Fork must read m1-old for t1 and m2-new for t2.
            write_json(ag5 / 'properties.json', {**props5, 'native_session_id': nid_fork})
            ad5.queue(nid_fork, NormalizeIncrementalResult(matched_rows=('t2',), matched_row_turns={'t2': 't2'}, has_more=False, state={'f': 2}))
            fork_page = normalization.read_normalized(self.root, ag5)
            self.assertEqual([t.model for t in fork_page.transcript.turns], ['m1-old', 'm2-new'])

            # Source patches t2 again AFTER fork slice 2 (before export): neither fork nor export may see m2-post.
            write_json(ag5 / 'properties.json', {**props5, 'native_session_id': nid_src})
            ad5.queue(nid_src, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='t2', model='m2-post'),),
                state={'s': 3},
            ))
            normalization.read_normalized(self.root, ag5)

            # Export written from Fork: must preserve [m1-old, m2-new] on BOTH view-backed and store-only reads!
            write_res5 = NormalizeWriteResult(
                native_id=nid_exp,
                files=(NormalizedFile(path=f'sessions/{nid_exp}.jsonl', content=b'{}\n'),),
                written=NormalizedWriteBoundary(
                    through='e2',
                    rows=(
                        WrittenRowLink(native_row='e1', turn_index=0, entry_index=0),
                        WrittenRowLink(native_row='e2', turn_index=1, entry_index=0),
                    ),
                    state={'e': 1},
                ),
            )
            normalized_store.record_written_session(
                ag5, source_harness='claude', source_native_id=nid_fork, target_harness='claude', write_result=write_res5,
            )
            write_json(ag5 / 'properties.json', {**props5, 'native_session_id': nid_exp})
            ad5.views[nid_exp] = (
                RowFact(position='0', ref='e1', kind='user', label='prompt'),
                RowFact(position='1', ref='e2', kind='user', label='prompt'),
            )
            ad5.queue(nid_exp, NormalizeIncrementalResult(state={'e': 1}))
            exp_view = normalization.read_normalized(self.root, ag5)
            self.assertEqual([t.model for t in exp_view.transcript.turns], ['m1-old', 'm2-new'])
            ad5.absent.add(nid_exp)
            exp_store = normalization.read_normalized(self.root, ag5)
            self.assertEqual([t.model for t in exp_store.transcript.turns], ['m1-old', 'm2-new'])

        # 6. Zero-entry end row (e.g. turn_duration) on last written turn: written session W and copy C
        #    both preserve end_state/ended_at/end_reason and zero-entry entry updates, view-backed and at older tips.
        ag6, nid_s6 = self._make_agent()
        nid_w6 = str(uuid4())
        nid_c6 = str(uuid4())
        ad6 = _MultiViewAdapter(self.work / 'native-home')
        ad6.views[nid_s6] = (
            RowFact(position='0', ref='z_p1', kind='user', label='prompt'),
            RowFact(position='1', ref='z_p2', kind='user', label='prompt'),
            RowFact(position='2', ref='z_call', kind='assistant', label='tool_call'),
            RowFact(position='3', ref='z_dur', kind='system', label='turn_duration'),
        )
        z_call_e = nt.Entry(
            body=nt.ToolCall(call_id='zc', arguments=nt.ShellArgs(command='echo hi'), unanswered=True),
            role='assistant', ref='z_call',
        )
        ad6.queue(nid_s6, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='z_p1', kind='prompt', source='person', started_at='2026-12-13T00:00:00Z'),
                NormalizedTurnMeta(id='z_p2', kind='prompt', source='person', started_at='2026-12-13T00:01:00Z'),
                NormalizedTurnMeta(
                    id='z_p2', ended_at='2026-12-13T00:01:05Z', end_state='completed', end_reason='done',
                    caused_by_row='z_dur',
                ),
            ),
            rows=(
                NormalizedRowRecord(native_row='z_p1', turn_id='z_p1', entries=(_prompt_entry('first', ref='z_p1'),)),
                NormalizedRowRecord(native_row='z_p2', turn_id='z_p2', entries=(_prompt_entry('second', ref='z_p2'),)),
                NormalizedRowRecord(native_row='z_call', turn_id='z_p2', entries=(z_call_e,)),
                NormalizedRowRecord(native_row='z_dur', turn_id='z_p2', entries=()),
            ),
            updates=(NormalizedEntryUpdate(native_row='z_call', unanswered=False, caused_by_row='z_dur'),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad6):
            normalization.read_normalized(self.root, ag6)
            # Writer writes z_p1, z_p2, z_call (nothing for zero-entry z_dur!).
            write_res6 = NormalizeWriteResult(
                native_id=nid_w6,
                files=(NormalizedFile(path=f'sessions/{nid_w6}.jsonl', content=b'{}\n'),),
                written=NormalizedWriteBoundary(
                    through='wz_call',
                    rows=(
                        WrittenRowLink(native_row='wz_p1', turn_index=0, entry_index=0),
                        WrittenRowLink(native_row='wz_p2', turn_index=1, entry_index=0),
                        WrittenRowLink(native_row='wz_call', turn_index=1, entry_index=1),
                    ),
                    state={'w': 1},
                ),
            )
            normalized_store.record_written_session(
                ag6, source_harness='claude', source_native_id=nid_s6, target_harness='claude', write_result=write_res6,
            )
            props6 = json.loads((ag6 / 'properties.json').read_text(encoding='utf-8'))
            write_json(ag6 / 'properties.json', {**props6, 'native_session_id': nid_w6})
            w6_facts = (
                RowFact(position='0', ref='wz_p1', kind='user', label='prompt'),
                RowFact(position='1', ref='wz_p2', kind='user', label='prompt'),
                RowFact(position='2', ref='wz_call', kind='assistant', label='tool_call'),
            )
            ad6.views[nid_w6] = w6_facts
            ad6.queue(nid_w6, NormalizeIncrementalResult(state={'w': 1}))
            w6_full = normalization.read_normalized(self.root, ag6)
            w6_before_tip = normalization.read_normalized(self.root, ag6, tip='wz_p1')
            self.assertEqual(
                (w6_full.transcript.turns[1].ended_at, w6_full.transcript.turns[1].end_state, w6_full.transcript.turns[1].end_reason),
                ('2026-12-13T00:01:05Z', 'completed', 'done'),
            )
            self.assertFalse(w6_full.transcript.turns[1].entries[1].body.unanswered)

            # Copy C matches W's written rows (including written_through='wz_call').
            write_json(ag6 / 'properties.json', {**props6, 'native_session_id': nid_c6})
            ad6.views[nid_c6] = w6_facts
            ad6.queue(nid_c6, NormalizeIncrementalResult(
                matched_rows=('wz_p1', 'wz_p2', 'wz_call'),
                matched_row_turns={'wz_p1': 'z_p1', 'wz_p2': 'z_p2', 'wz_call': 'z_p2'},
                has_more=False, state={'c': 1},
            ))
            c6_full = normalization.read_normalized(self.root, ag6)
            self.assertEqual(
                (c6_full.transcript.turns[1].ended_at, c6_full.transcript.turns[1].end_state, c6_full.transcript.turns[1].end_reason),
                ('2026-12-13T00:01:05Z', 'completed', 'done'),
            )
            self.assertFalse(c6_full.transcript.turns[1].entries[1].body.unanswered)
            c6_before_tip = normalization.read_normalized(self.root, ag6, tip='wz_p1')
            self.assertEqual([t.id for t in c6_before_tip.transcript.turns], [t.id for t in w6_before_tip.transcript.turns])
            self.assertEqual(len(c6_before_tip.transcript.turns), 1)

        # 7. Split WrittenRowLinks for one source entry: cause mapping binds to the FIRST written row that owns
        #    the entry (matching seen_written_seqs), so cutting right after the first link keeps the caused patch.
        ag7, nid_s7 = self._make_agent()
        nid_w7 = str(uuid4())
        ad7 = _MultiViewAdapter(self.work / 'native-home')
        ad7.views[nid_s7] = (
            RowFact(position='0', ref='sp1', kind='user', label='prompt'),
            RowFact(position='1', ref='sr1', kind='assistant', label='reply'),
        )
        ad7.queue(nid_s7, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='sp1', kind='prompt', source='person', model='before'),
                NormalizedTurnMeta(id='sp1', model='after', caused_by_row='sr1'),
            ),
            rows=(
                NormalizedRowRecord(native_row='sp1', turn_id='sp1', entries=(_prompt_entry('hi', ref='sp1'),)),
                NormalizedRowRecord(native_row='sr1', turn_id='sp1', entries=(_text_entry('reply', ref='sr1'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad7):
            normalization.read_normalized(self.root, ag7)
            write_res7 = NormalizeWriteResult(
                native_id=nid_w7,
                files=(NormalizedFile(path=f'sessions/{nid_w7}.jsonl', content=b'{}\n'),),
                written=NormalizedWriteBoundary(
                    through='wr1_b',
                    rows=(
                        WrittenRowLink(native_row='wp1', turn_index=0, entry_index=0),
                        WrittenRowLink(native_row='wr1_a', turn_index=0, entry_index=1),
                        WrittenRowLink(native_row='wr1_b', turn_index=0, entry_index=1),
                    ),
                    state={'w': 1},
                ),
            )
            normalized_store.record_written_session(
                ag7, source_harness='claude', source_native_id=nid_s7, target_harness='claude', write_result=write_res7,
            )
            props7 = json.loads((ag7 / 'properties.json').read_text(encoding='utf-8'))
            write_json(ag7 / 'properties.json', {**props7, 'native_session_id': nid_w7})
            # Cut immediately after wr1_a (dropping wr1_b): reply entry stays AND its caused model='after' stays!
            ad7.views[nid_w7] = (
                RowFact(position='0', ref='wp1', kind='user', label='prompt'),
                RowFact(position='1', ref='wr1_a', kind='assistant', label='reply'),
            )
            ad7.queue(nid_w7, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(cut_after_row='wr1_a'),),
                state={'w': 2},
            ))
            w7_cut = normalization.read_normalized(self.root, ag7)
            self.assertEqual([e.ref for e in w7_cut.transcript.turns[0].entries], ['sp1', 'sr1'])
            self.assertEqual(w7_cut.transcript.turns[0].model, 'after')
            # Store-only read after the same cut must agree too.
            ad7.absent.add(nid_w7)
            w7_cut_store = normalization.read_normalized(self.root, ag7)
            self.assertEqual(w7_cut_store.transcript.turns[0].model, 'after')

    def test_written_session_turn_details_invariant_across_random_chains(self):
        """In any chain of writes and copies, a written session equals its source at write time and ignores later ancestor edits."""
        import random
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView

        class _ChainAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                history = tuple(range(len(facts)))
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=history, context_from=0,
                    tip=facts[-1].ref if facts else None,
                    gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        def _details(page):
            return [
                (
                    t.model, t.effort, t.started_at, t.ended_at, t.end_state,
                    (t.usage.input_tokens, t.usage.output_tokens) if t.usage else None,
                )
                for t in page.transcript.turns
            ]

        for seed in range(20):
            rng = random.Random(f'written-chain-{seed}')
            ag, cur_nid = self._make_agent()
            base_props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
            ad = _ChainAdapter(self.work / 'native-home')
            seq_no = 0
            # Track per-session ordered (row_ref, turn_id) and frozen snapshots for every written session.
            sess_rows: dict[str, list[tuple[str, str]]] = {}
            all_sessions: list[str] = [cur_nid]
            written_snapshots: list[tuple[str, list[tuple]]] = []

            # Initial 2-turn origin session.
            ad.views[cur_nid] = (
                RowFact(position='0', ref='o0', kind='user', label='prompt'),
                RowFact(position='1', ref='o1', kind='user', label='prompt'),
            )
            sess_rows[cur_nid] = [('o0', 'o0'), ('o1', 'o1')]
            ad.queue(cur_nid, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(
                        id='o0', kind='prompt', source='person', model=f'm0-{seed}', effort='medium',
                        started_at='2026-12-13T00:00:00Z', ended_at='2026-12-13T00:00:05Z', end_state='completed',
                        usage=nt.TokenUsage(input_tokens=10, output_tokens=3),
                    ),
                    NormalizedTurnMeta(
                        id='o1', kind='prompt', source='person', model=f'm1-{seed}', effort='high',
                        started_at='2026-12-13T00:01:00Z', ended_at='2026-12-13T00:01:05Z', end_state='completed',
                        usage=nt.TokenUsage(input_tokens=20, output_tokens=6),
                    ),
                ),
                rows=(
                    NormalizedRowRecord(native_row='o0', turn_id='o0', entries=(_prompt_entry('zero', ref='o0'),)),
                    NormalizedRowRecord(native_row='o1', turn_id='o1', entries=(_prompt_entry('one', ref='o1'),)),
                ),
                state={'k': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad):
                normalization.read_normalized(self.root, ag)

                for step in range(6):
                    op = 'write' if step == 5 else rng.choice(('write', 'copy_one', 'copy_two_slice', 'patch_and_grow'))
                    if op == 'patch_and_grow':
                        # Patch a turn detail on the current session (using its own native turn/row ID, as a harness does)
                        # and append a new turn.
                        target_row, _ = rng.choice(sess_rows[cur_nid])
                        seq_no += 1
                        new_row = f'g{step}_{seq_no}'
                        ad.views[cur_nid] = (
                            *ad.views[cur_nid],
                            RowFact(position=str(len(ad.views[cur_nid])), ref=new_row, kind='user', label='prompt'),
                        )
                        sess_rows[cur_nid].append((new_row, new_row))
                        ad.queue(cur_nid, NormalizeIncrementalResult(
                            turns=(
                                NormalizedTurnMeta(
                                    id=target_row, model=f'patched-{step}-{seq_no}',
                                    effort=rng.choice(('low', 'medium', 'high')),
                                    ended_at=f'2026-12-13T00:0{step + 2}:00Z',
                                    usage=nt.TokenUsage(input_tokens=10 + seq_no, output_tokens=seq_no),
                                ),
                                NormalizedTurnMeta(
                                    id=new_row, kind='prompt', source='person', model=f'fresh-{step}',
                                    started_at=f'2026-12-13T00:0{step + 2}:10Z', end_state='completed',
                                ),
                            ),
                            rows=(NormalizedRowRecord(native_row=new_row, turn_id=new_row, entries=(_prompt_entry(new_row, ref=new_row),)),),
                            state={'k': seq_no + 10},
                        ))
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': cur_nid})
                        normalization.read_normalized(self.root, ag)

                    elif op == 'copy_one':
                        src_nid = cur_nid
                        new_nid = str(uuid4())
                        rows_to_match = [r for r, _ in sess_rows[src_nid]]
                        ad.views[new_nid] = tuple(
                            RowFact(position=str(i), ref=r, kind='user', label='prompt')
                            for i, r in enumerate(rows_to_match)
                        )
                        sess_rows[new_nid] = list(sess_rows[src_nid])
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': new_nid})
                        ad.queue(new_nid, NormalizeIncrementalResult(
                            matched_rows=tuple(rows_to_match),
                            matched_row_turns={r: tid for r, tid in sess_rows[src_nid]},
                            has_more=False, state={'c': 1},
                        ))
                        normalization.read_normalized(self.root, ag)
                        cur_nid = new_nid
                        all_sessions.append(cur_nid)

                    elif op == 'copy_two_slice' and len(sess_rows[cur_nid]) >= 2:
                        src_nid = cur_nid
                        new_nid = str(uuid4())
                        rows_to_match = [r for r, _ in sess_rows[src_nid]]
                        split = rng.randint(1, len(rows_to_match) - 1)
                        ad.views[new_nid] = tuple(
                            RowFact(position=str(i), ref=r, kind='user', label='prompt')
                            for i, r in enumerate(rows_to_match)
                        )
                        sess_rows[new_nid] = list(sess_rows[src_nid])
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': new_nid})
                        ad.queue(new_nid, NormalizeIncrementalResult(
                            matched_rows=tuple(rows_to_match[:split]),
                            matched_row_turns={r: tid for r, tid in sess_rows[src_nid][:split]},
                            has_more=True, state={'c': 1},
                        ))
                        fork_handle = SessionHandle.from_records(
                            json.loads((ag / 'properties.json').read_text(encoding='utf-8')),
                            json.loads((ag / 'runtime.json').read_text(encoding='utf-8')),
                            ag,
                        )
                        _, _, slice1_more = normalized_store.sync_session_slice(
                            self.root, ag, ad, fork_handle, max_batches=1, blocking=True,
                        )
                        if not slice1_more:
                            # Slice 1 was ambiguous across multiple existing sessions, so sync_session_slice
                            # polled again and hit the empty fake queue before slice 2 was queued.
                            continue
                        # Patch BOTH halves on src_nid between slice 1 and slice 2!
                        seq_no += 1
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': src_nid})
                        ad.queue(src_nid, NormalizeIncrementalResult(
                            turns=tuple(
                                NormalizedTurnMeta(id=r, model=f'mid-{step}-{seq_no}-{tid}')
                                for r, tid in sess_rows[src_nid]
                            ),
                            state={'k': seq_no + 100},
                        ))
                        normalization.read_normalized(self.root, ag)
                        # Finish slice 2 on new_nid.
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': new_nid})
                        ad.queue(new_nid, NormalizeIncrementalResult(
                            matched_rows=tuple(rows_to_match[split:]),
                            matched_row_turns={r: tid for r, tid in sess_rows[src_nid][split:]},
                            has_more=False, state={'c': 2},
                        ))
                        normalization.read_normalized(self.root, ag)
                        cur_nid = new_nid
                        all_sessions.append(cur_nid)

                    else:  # 'write'
                        src_nid = cur_nid
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': src_nid})
                        expected = _details(normalization.read_normalized(self.root, ag))
                        new_nid = str(uuid4())
                        links = []
                        new_facts = []
                        new_row_map = []
                        for t_idx, (_, tid) in enumerate(sess_rows[src_nid]):
                            seq_no += 1
                            w_row = f'w{step}_{t_idx}_{seq_no}'
                            links.append(WrittenRowLink(native_row=w_row, turn_index=t_idx, entry_index=0))
                            new_facts.append(RowFact(position=str(t_idx), ref=w_row, kind='user', label='prompt'))
                            new_row_map.append((w_row, tid))
                        write_res = NormalizeWriteResult(
                            native_id=new_nid,
                            files=(NormalizedFile(path=f'sessions/{new_nid}.jsonl', content=b'{}\n'),),
                            written=NormalizedWriteBoundary(
                                through=new_row_map[-1][0], rows=tuple(links), state={'w': 1},
                            ),
                        )
                        normalized_store.record_written_session(
                            ag, source_harness='claude', source_native_id=src_nid,
                            target_harness='claude', write_result=write_res,
                        )
                        ad.views[new_nid] = tuple(new_facts)
                        sess_rows[new_nid] = new_row_map
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': new_nid})
                        ad.queue(new_nid, NormalizeIncrementalResult(state={'w': 1}))
                        # Invariant part 1: freshly written session's details equal source's details at write time!
                        got_view = _details(normalization.read_normalized(self.root, ag))
                        self.assertEqual(got_view, expected, msg=(seed, step, 'view'))
                        ad.absent.add(new_nid)
                        got_store = _details(normalization.read_normalized(self.root, ag))
                        ad.absent.discard(new_nid)
                        self.assertEqual(got_store, expected, msg=(seed, step, 'store'))
                        written_snapshots.append((new_nid, expected))
                        cur_nid = new_nid
                        all_sessions.append(cur_nid)

                # Invariant part 2: mutate EVERY ancestor session in the chain, then re-read EVERY earlier
                # written session (excluding the mutated one itself) and assert NONE of its details changed!
                if written_snapshots:
                    for anc_idx, anc_nid in enumerate(all_sessions[:-1]):
                        seq_no += 1
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': anc_nid})
                        ad.queue(anc_nid, NormalizeIncrementalResult(
                            turns=tuple(
                                NormalizedTurnMeta(
                                    id=r, model=f'mutated-{anc_idx}-{seq_no}',
                                    effort='low', end_state='failed',
                                )
                                for r, _ in sess_rows[anc_nid]
                            ),
                            state={'mut': seq_no},
                        ))
                        normalization.read_normalized(self.root, ag)
                    last_w_nid, last_expected = written_snapshots[-1]
                    if last_w_nid == all_sessions[-1]:
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': last_w_nid})
                        self.assertEqual(_details(normalization.read_normalized(self.root, ag)), last_expected, msg=(seed, 'post-mut-view'))
                        ad.absent.add(last_w_nid)
                        self.assertEqual(_details(normalization.read_normalized(self.root, ag)), last_expected, msg=(seed, 'post-mut-store'))
                        ad.absent.discard(last_w_nid)

    def test_view_turn_metadata_keeps_first_row_stored_turn_id(self):
        """A view turn whose first entry row matches its own stored turn ID must not let a later row stored under another turn replace its turn metadata."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _FirstRowViewAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.facts: tuple[RowFact, ...] = ()

            def transcript_view(self, session, *, tip=None, reader=None):
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=self.facts, history=tuple(range(len(self.facts))), context_from=0,
                    tip=self.facts[-1].ref if self.facts else None,
                    gap=None, summary=None, history_version=len(self.facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return True

        ag, nid = self._make_agent()
        ad = _FirstRowViewAdapter(self.work / 'native-home')
        ad.facts = (
            RowFact(position='0', ref='fr_t1', kind='user', label='prompt'),
            RowFact(position='1', ref='fr_late', kind='assistant', label='reply'),
        )
        ad.queue(nid, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='fr_t1', kind='prompt', source='person', model='first-model', started_at='2026-12-13T01:00:00Z'),
                NormalizedTurnMeta(id='fr_other', kind='prompt', source='person', model='wrong-later-model', started_at='2026-12-13T09:00:00Z'),
            ),
            rows=(
                NormalizedRowRecord(native_row='fr_t1', turn_id='fr_t1', entries=(_prompt_entry('go', ref='fr_t1'),)),
                NormalizedRowRecord(native_row='fr_late', turn_id='fr_other', entries=(_text_entry('reply', ref='fr_late'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            page = normalization.read_normalized(self.root, ag)
            self.assertEqual(len(page.transcript.turns), 1)
            self.assertEqual(
                (page.transcript.turns[0].model, page.transcript.turns[0].started_at),
                ('first-model', '2026-12-13T01:00:00Z'),
            )

    def test_three_way_partial_slice_fork_and_cleanup_cursor_edge_guards(self):
        """3-way partial-slice forks prove the aliased parent cleanly, norm page cursor edges work reversed, and norm: entry cursors work without vanished turns."""
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView

        # 1. 3-way partial-slice fork (reviewer-II seeds 72/1026 shape):
        #    B stores only p1 (slice 1); C (fork) matches p1 and stores c2 + r3 (answering c2);
        #    B goes on and stores its own c2 (slice 2); D (fork of C: [p1, c2, r3, t4]) is read in
        #    chunk=1 slices and must prove C, keeping [p1, c2 (answered), r3, t4] and p1's model.
        ag, nid_b = self._make_agent()
        nid_c, nid_d, nid_e = str(uuid4()), str(uuid4()), str(uuid4())
        call_c2 = nt.Entry(
            body=nt.ToolCall(call_id='c2', arguments=nt.ShellArgs(command='ls'), unanswered=True),
            role='assistant', ref='c2',
        )
        res_r3 = nt.Entry(
            body=nt.ToolResult(
                call_id='c2', tool='shell',
                detail=nt.ShellDetail(state='completed', exit_code=0),
                content=(nt.TextPart(text='ok'),),
            ),
            role='harness', ref='r3',
        )

        class _ChunkedForkAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.sessions: dict[str, list[str]] = {}

            def normalize_incremental(self, request, *, reader=None):
                rows = self.sessions[request.session.native_id]
                pos = int((request.state or {}).get('n', 0))
                part = rows[pos:pos + 1]
                out_rows, matched, ups, turns = [], [], [], []
                for ref in part:
                    if ref in request.known_rows:
                        matched.append(ref)
                        continue
                    if ref == 'p1':
                        out_rows.append(NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)))
                        turns.append(NormalizedTurnMeta(id='p1', kind='prompt', source='person', model='mp1'))
                    elif ref == 'c2':
                        out_rows.append(NormalizedRowRecord(native_row='c2', turn_id='p1', entries=(call_c2,)))
                    elif ref == 'r3':
                        out_rows.append(NormalizedRowRecord(native_row='r3', turn_id='p1', entries=(res_r3,)))
                        ups.append(NormalizedEntryUpdate(native_row='c2', unanswered=False, caused_by_row='r3'))
                    else:
                        out_rows.append(NormalizedRowRecord(native_row=ref, turn_id='p1', entries=(_text_entry(ref, ref=ref),)))
                return NormalizeIncrementalResult(
                    rows=tuple(out_rows), matched_rows=tuple(matched),
                    matched_row_turns={r: 'p1' for r in matched}, updates=tuple(ups),
                    turns=tuple(turns), state={'n': pos + len(part)}, has_more=pos + len(part) < len(rows),
                )

        ad = _ChunkedForkAdapter(self.work / 'native-home')
        ad.sessions[nid_b] = ['p1', 'c2', 'b_tail']
        ad.sessions[nid_c] = ['p1', 'c2', 'r3', 'c_tail']
        ad.sessions[nid_d] = ['p1', 'c2', 'r3', 'd_tail']
        ad.sessions[nid_e] = ['p1', 'e_tail']
        props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
        with patch('multiverse.harnesses.load', return_value=ad):
            # One slice of B -> stores only p1.
            s_b = SessionHandle.from_records(props, json.loads((ag / 'runtime.json').read_text(encoding='utf-8')), ag)
            normalized_store.sync_session_slice(self.root, ag, ad, s_b, max_batches=1, blocking=True)
            # Read C whole -> aliases p1 to B (native_read=True), stores C:c2 and C:r3.
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_c})
            normalization.read_normalized(self.root, ag)
            # Second slice of B -> stores B:c2 (now c2 has two concrete owners [C, B]).
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_b})
            normalized_store.sync_session_slice(self.root, ag, ad, s_b, max_batches=1, blocking=True)
            # Read D (fork of C) -> must prove C across [p1, c2, r3] so c2 stays before r3 and answered!
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_d})
            d_page = normalization.read_normalized(self.root, ag)
            self.assertEqual(len(d_page.transcript.turns), 1)
            t_d = d_page.transcript.turns[0]
            self.assertEqual(t_d.model, 'mp1')
            self.assertEqual([e.ref for e in t_d.entries], ['p1', 'c2', 'r3', 'd_tail'])
            self.assertFalse(t_d.entries[1].body.unanswered)
            # Fork E matching only p1 still aliases p1 to sole concrete owner B without duplicating p1.
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_e})
            e_page = normalization.read_normalized(self.root, ag)
            self.assertEqual(e_page.transcript.turns[0].model, 'mp1')
            self.assertEqual([e.ref for e in e_page.transcript.turns[0].entries], ['p1', 'e_tail'])

        # 1b. Two-generation fork with source patch between forks (lifecycle repro):
        #     Source has p (model='before-fork'); Fork aliases p + adds fork-only; Source then patches p to
        #     'source-only-after-fork'; Descendant matches p + fork-only (proving Fork) and must inherit
        #     Fork's pre-patch cutoff ('before-fork'), including across index rebuild and a 3rd-gen fork.
        ag_f, nid_src = self._make_agent()
        nid_fk1, nid_fk2, nid_fk3 = str(uuid4()), str(uuid4()), str(uuid4())
        props_f = json.loads((ag_f / 'properties.json').read_text(encoding='utf-8'))
        ad_f = FakeIncrementalAdapter(self.work / 'native-home')
        ad_f.queue(nid_src, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p', kind='prompt', source='person', model='before-fork'),),
            rows=(NormalizedRowRecord(native_row='p', turn_id='p', entries=(_prompt_entry('go', ref='p'),)),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_f):
            normalization.read_normalized(self.root, ag_f)
            # Fork 1 aliases p and adds fork-only.
            write_json(ag_f / 'properties.json', {**props_f, 'native_session_id': nid_fk1})
            ad_f.queue(nid_fk1, NormalizeIncrementalResult(
                matched_rows=('p',),
                matched_row_turns={'p': 'p'},
                turns=(NormalizedTurnMeta(id='fork-only', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='fork-only', turn_id='fork-only', entries=(_prompt_entry('fk1', ref='fork-only'),)),),
                state={'f1': 1},
            ))
            normalization.read_normalized(self.root, ag_f)
            # Source patches p AFTER Fork 1 forked.
            write_json(ag_f / 'properties.json', {**props_f, 'native_session_id': nid_src})
            ad_f.queue(nid_src, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='p', model='source-only-after-fork'),),
                state={'s': 2},
            ))
            self.assertEqual(normalization.read_normalized(self.root, ag_f).transcript.turns[0].model, 'source-only-after-fork')
            # Fork 1 still reads 'before-fork'.
            write_json(ag_f / 'properties.json', {**props_f, 'native_session_id': nid_fk1})
            self.assertEqual(normalization.read_normalized(self.root, ag_f).transcript.turns[0].model, 'before-fork')
            # Descendant Fork 2 matches p and fork-only (proving Fork 1): must read 'before-fork'!
            write_json(ag_f / 'properties.json', {**props_f, 'native_session_id': nid_fk2})
            ad_f.queue(nid_fk2, NormalizeIncrementalResult(
                matched_rows=('p', 'fork-only'),
                matched_row_turns={'p': 'p', 'fork-only': 'fork-only'},
                turns=(NormalizedTurnMeta(id='fk2-only', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='fk2-only', turn_id='fk2-only', entries=(_prompt_entry('fk2', ref='fk2-only'),)),),
                state={'f2': 1},
            ))
            self.assertEqual(normalization.read_normalized(self.root, ag_f).transcript.turns[0].model, 'before-fork')
            # 3rd-gen Fork 3 matching Fork 2 must also preserve 'before-fork', even after index.dat rebuild!
            write_json(ag_f / 'properties.json', {**props_f, 'native_session_id': nid_fk3})
            ad_f.queue(nid_fk3, NormalizeIncrementalResult(
                matched_rows=('p', 'fork-only', 'fk2-only'),
                matched_row_turns={'p': 'p', 'fork-only': 'fork-only', 'fk2-only': 'fk2-only'},
                state={'f3': 1},
            ))
            self.assertEqual(normalization.read_normalized(self.root, ag_f).transcript.turns[0].model, 'before-fork')
            for idx_file in (ag_f / normalized_store.STORE_DIR).glob('**/index.dat'):
                idx_file.unlink()
            self.assertEqual(normalization.read_normalized(self.root, ag_f).transcript.turns[0].model, 'before-fork')
            write_json(ag_f / 'properties.json', {**props_f, 'native_session_id': nid_fk2})
            self.assertEqual(normalization.read_normalized(self.root, ag_f).transcript.turns[0].model, 'before-fork')

        # 1c. Four-session sliced intermediate fork (lifecycle B/C/D repro):
        #     Source owns p2 -> Fork B matches p2 + owns b-only -> Fork C matches b-only in slice 1 ->
        #     B patches p2 -> Fork C matches p2 + owns c-only in slice 2 -> B patches p2 again ->
        #     Fork D matches p2 + c-only (proving C) -> D must read B's patched model visible in C
        #     (never source's original model and never B's post-C patch), even after index.dat rebuild.
        from multiverse.harnesses.types import SessionHandle

        class _ForkViewAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                hist = getattr(self, 'histories', {}).get(session.native_id, tuple(range(len(facts))))
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=hist, context_from=0,
                    tip=facts[hist[-1]].ref if hist else None,
                    gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        ag_s, nid_s = self._make_agent()
        nid_b, nid_c, nid_d, nid_c2 = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
        props_s = json.loads((ag_s / 'properties.json').read_text(encoding='utf-8'))
        ad_s = _ForkViewAdapter(self.work / 'native-home')
        ad_s.views[nid_s] = (RowFact(position='0', ref='p2', kind='user', label='prompt'),)
        ad_s.views[nid_b] = (
            RowFact(position='0', ref='p2', kind='user', label='prompt'),
            RowFact(position='1', ref='b-only', kind='user', label='prompt'),
        )
        ad_s.views[nid_c] = (
            RowFact(position='0', ref='p2', kind='user', label='prompt'),
            RowFact(position='1', ref='b-only', kind='user', label='prompt'),
            RowFact(position='2', ref='c-only', kind='user', label='prompt'),
        )
        ad_s.views[nid_d] = (
            RowFact(position='0', ref='p2', kind='user', label='prompt'),
            RowFact(position='1', ref='c-only', kind='user', label='prompt'),
        )
        ad_s.views[nid_c2] = (
            RowFact(position='0', ref='p2', kind='user', label='prompt'),
            RowFact(position='1', ref='b-only', kind='user', label='prompt'),
            RowFact(position='2', ref='c2-only', kind='user', label='prompt'),
        )
        ad_s.queue(nid_s, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p2', kind='prompt', source='person', model='source-model'),),
            rows=(NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('p2', ref='p2'),)),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_s):
            normalization.read_normalized(self.root, ag_s)
            # Fork B matches p2 and owns b-only.
            write_json(ag_s / 'properties.json', {**props_s, 'native_session_id': nid_b})
            ad_s.queue(nid_b, NormalizeIncrementalResult(
                matched_rows=('p2',),
                matched_row_turns={'p2': 'p2'},
                turns=(NormalizedTurnMeta(id='b-only', kind='prompt', source='person', model='b-own-model'),),
                rows=(NormalizedRowRecord(native_row='b-only', turn_id='b-only', entries=(_prompt_entry('b', ref='b-only'),)),),
                state={'b': 1},
            ))
            normalization.read_normalized(self.root, ag_s)
            # Fork C matches b-only in slice 1 (max_batches=1, proving B before matching p2).
            write_json(ag_s / 'properties.json', {**props_s, 'native_session_id': nid_c})
            ad_s.queue(nid_c, NormalizeIncrementalResult(matched_rows=('b-only',), matched_row_turns={'b-only': 'b-only'}, state={'c': 1}, has_more=True))
            sess_c = SessionHandle.from_records(read_json(ag_s / 'properties.json'), read_json(ag_s / 'runtime.json'), ag_s)
            _, _, has_more_c = normalized_store.sync_session_slice(self.root, ag_s, ad_s, sess_c, max_batches=1)
            self.assertTrue(has_more_c)
            # Between C's slices, B patches p2's model to 'b-patched-model'.
            write_json(ag_s / 'properties.json', {**props_s, 'native_session_id': nid_b})
            ad_s.queue(nid_b, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='p2', model='b-patched-model'),),
                state={'b': 2},
            ))
            self.assertEqual(normalization.read_normalized(self.root, ag_s).transcript.turns[0].model, 'b-patched-model')
            # Fork C matches p2 and adds c-only in slice 2 -> C sees B's patched model on p2!
            write_json(ag_s / 'properties.json', {**props_s, 'native_session_id': nid_c})
            ad_s.queue(nid_c, NormalizeIncrementalResult(
                matched_rows=('p2',),
                matched_row_turns={'p2': 'p2'},
                turns=(NormalizedTurnMeta(id='c-only', kind='prompt', source='person', model='c-own-model'),),
                rows=(NormalizedRowRecord(native_row='c-only', turn_id='c-only', entries=(_prompt_entry('c', ref='c-only'),)),),
                state={'c': 2},
                has_more=False,
            ))
            self.assertEqual(normalization.read_normalized(self.root, ag_s).transcript.turns[0].model, 'b-patched-model')
            # B patches p2 again AFTER C finished; must NOT affect C or D.
            write_json(ag_s / 'properties.json', {**props_s, 'native_session_id': nid_b})
            ad_s.queue(nid_b, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='p2', model='b-after-c'),),
                state={'b': 3},
            ))
            normalization.read_normalized(self.root, ag_s)
            # Fork D matches p2 and c-only (proving C) -> D must read 'b-patched-model'!
            write_json(ag_s / 'properties.json', {**props_s, 'native_session_id': nid_d})
            ad_s.queue(nid_d, NormalizeIncrementalResult(matched_rows=('p2', 'c-only'), matched_row_turns={'p2': 'p2', 'c-only': 'c-only'}, state={'d': 1}))
            self.assertEqual(normalization.read_normalized(self.root, ag_s).transcript.turns[0].model, 'b-patched-model')
            # C patches p2 AFTER D finished -> D must still read 'b-patched-model', even after index.dat rebuild!
            write_json(ag_s / 'properties.json', {**props_s, 'native_session_id': nid_c})
            ad_s.queue(nid_c, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='p2', model='c-after-d'),),
                state={'c': 3},
            ))
            normalization.read_normalized(self.root, ag_s)
            write_json(ag_s / 'properties.json', {**props_s, 'native_session_id': nid_d})
            for idx_file in (ag_s / normalized_store.STORE_DIR).glob('**/index.dat'):
                idx_file.unlink()
            self.assertEqual(normalization.read_normalized(self.root, ag_s).transcript.turns[0].model, 'b-patched-model')
            ad_s.absent.add(nid_d)
            self.assertEqual(normalization.read_normalized(self.root, ag_s).transcript.turns[0].model, 'b-patched-model')
            ad_s.absent.discard(nid_d)
            # Reversed prefix order (C2 matches ambiguous p2 in batch 1, then b-only in batch 2):
            # even with sibling fork C also owning b-only, C2 proves parent B (unique concrete owner in common)
            # and materializes B's current 'b-after-c' (not source-model).
            write_json(ag_s / 'properties.json', {**props_s, 'native_session_id': nid_c2})
            ad_s.queue(
                nid_c2,
                NormalizeIncrementalResult(matched_rows=('p2',), matched_row_turns={'p2': 'p2'}, state={'c2': 1}, has_more=True),
                NormalizeIncrementalResult(
                    matched_rows=('b-only',),
                    matched_row_turns={'b-only': 'b-only'},
                    turns=(NormalizedTurnMeta(id='c2-only', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='c2-only', turn_id='c2-only', entries=(_prompt_entry('c2', ref='c2-only'),)),),
                    state={'c2': 2},
                    has_more=False,
                ),
            )
            self.assertEqual(normalization.read_normalized(self.root, ag_s).transcript.turns[0].model, 'b-after-c')

            # Guard row (reviewer-II): a written turn detail whose cause was written as a step must revert
            # when the written session is rewound past that step (catching mapped=None in record_written_session).
            ag_rw, nid_srw = self._make_agent()
            nid_wrw = str(uuid4())
            props_rw = json.loads((ag_rw / 'properties.json').read_text(encoding='utf-8'))
            ad_rw = _ForkViewAdapter(self.work / 'native-home')
            ad_rw.views[nid_srw] = (
                RowFact(position='0', ref='srw_p', kind='user', label='prompt'),
                RowFact(position='1', ref='srw_r', kind='assistant', label='reply'),
            )
            ad_rw.queue(nid_srw, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='srw_p', kind='prompt', source='person', model='m0'),
                    NormalizedTurnMeta(id='srw_p', end_state='completed', caused_by_row='srw_r'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='srw_p', turn_id='srw_p', entries=(_prompt_entry('hi', ref='srw_p'),)),
                    NormalizedRowRecord(native_row='srw_r', turn_id='srw_p', entries=(_text_entry('ok', ref='srw_r'),)),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_rw):
                normalization.read_normalized(self.root, ag_rw)
                normalized_store.record_written_session(
                    ag_rw, source_harness='claude', source_native_id=nid_srw, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_wrw,
                        files=(NormalizedFile(path=f'sessions/{nid_wrw}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='wrw_r',
                            rows=(
                                WrittenRowLink(native_row='wrw_p', turn_index=0, entry_index=0),
                                WrittenRowLink(native_row='wrw_r', turn_index=0, entry_index=1),
                            ),
                            state={'w': 1},
                        ),
                    ),
                )
                write_json(ag_rw / 'properties.json', {**props_rw, 'native_session_id': nid_wrw})
                ad_rw.views[nid_wrw] = (
                    RowFact(position='0', ref='wrw_p', kind='user', label='prompt'),
                    RowFact(position='1', ref='wrw_r', kind='assistant', label='reply'),
                )
                self.assertEqual(normalization.read_normalized(self.root, ag_rw).transcript.turns[0].end_state, 'completed')
                ad_rw.views[nid_wrw] = (RowFact(position='0', ref='wrw_p', kind='user', label='prompt'),)
                ad_rw.queue(nid_wrw, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(cut_after_row='wrw_p'),),
                    state={'w': 2},
                ))
                self.assertIsNone(normalization.read_normalized(self.root, ag_rw).transcript.turns[0].end_state)

            # Double-written rewind (reviewer-II Form 1 & Form 2):
            # Form 1: A(a1 prompt, a2 call, a3 result, a4 text) -> B(b1..b4) -> rewind B to b2 -> C(c1, c2):
            #         B reads a2 unanswered, so C must ALSO read a2 unanswered (never falling through to A).
            # Form 2: A(out-of-order results a4 answers c2, a5 answers c1) -> B(b1..b5) -> C(c1..c5):
            #         reading C at tip='c4' must show c1 unanswered and c2 answered (both view and store-only).
            ag_dw, nid_da = self._make_agent()
            nid_db, nid_dc, nid_dc_full = str(uuid4()), str(uuid4()), str(uuid4())
            props_dw = json.loads((ag_dw / 'properties.json').read_text(encoding='utf-8'))
            ad_dw = _ForkViewAdapter(self.work / 'native-home')
            ad_dw.views[nid_da] = (
                RowFact(position='0', ref='da1', kind='user', label='prompt'),
                RowFact(position='1', ref='da2', kind='assistant', label='tool_call'),
                RowFact(position='2', ref='da3', kind='assistant', label='tool_call'),
                RowFact(position='3', ref='da4', kind='tool', label='tool_result'),
                RowFact(position='4', ref='da5', kind='tool', label='tool_result'),
            )
            call_1 = nt.Entry(body=nt.ToolCall(call_id='c1', arguments=nt.ShellArgs(command='echo 1'), unanswered=True), role='assistant', ref='da2')
            call_2 = nt.Entry(body=nt.ToolCall(call_id='c2', arguments=nt.ShellArgs(command='echo 2'), unanswered=True), role='assistant', ref='da3')
            res_2 = nt.Entry(body=nt.ToolResult(call_id='c2', tool='shell', content=(nt.TextPart(text='2'),), detail=nt.ShellDetail(state='completed', exit_code=0)), role='harness', ref='da4')
            res_1 = nt.Entry(body=nt.ToolResult(call_id='c1', tool='shell', content=(nt.TextPart(text='1'),), detail=nt.ShellDetail(state='completed', exit_code=0)), role='harness', ref='da5')
            ad_dw.queue(nid_da, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='da1', kind='prompt', source='person', model='ma'),),
                rows=(
                    NormalizedRowRecord(native_row='da1', turn_id='da1', entries=(_prompt_entry('go', ref='da1'),)),
                    NormalizedRowRecord(native_row='da2', turn_id='da1', entries=(call_1,)),
                    NormalizedRowRecord(native_row='da3', turn_id='da1', entries=(call_2,)),
                    NormalizedRowRecord(native_row='da4', turn_id='da1', entries=(res_2,)),
                    NormalizedRowRecord(native_row='da5', turn_id='da1', entries=(res_1,)),
                ),
                updates=(
                    NormalizedEntryUpdate(native_row='da3', unanswered=False, caused_by_row='da4'),
                    NormalizedEntryUpdate(native_row='da2', unanswered=False, caused_by_row='da5'),
                ),
                state={'a': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_dw):
                normalization.read_normalized(self.root, ag_dw)
                # Write B (db1..db5) from A.
                normalized_store.record_written_session(
                    ag_dw, source_harness='claude', source_native_id=nid_da, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_db,
                        files=(NormalizedFile(path=f'sessions/{nid_db}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='db5',
                            rows=tuple(WrittenRowLink(native_row=f'db{i+1}', turn_index=0, entry_index=i) for i in range(5)),
                            state={'b': 1},
                        ),
                    ),
                )
                # Form 2: write C_full (dcf1..dcf5) from full B; read C_full at tip='dcf4' -> c1 unanswered, c2 answered!
                normalized_store.record_written_session(
                    ag_dw, source_harness='claude', source_native_id=nid_db, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_dc_full,
                        files=(NormalizedFile(path=f'sessions/{nid_dc_full}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='dcf5',
                            rows=tuple(WrittenRowLink(native_row=f'dcf{i+1}', turn_index=0, entry_index=i) for i in range(5)),
                            state={'cf': 1},
                        ),
                    ),
                )
                write_json(ag_dw / 'properties.json', {**props_dw, 'native_session_id': nid_dc_full})
                ad_dw.views[nid_dc_full] = tuple(
                    RowFact(position=str(i), ref=f'dcf{i+1}', kind='user' if i == 0 else 'assistant', label='prompt' if i == 0 else 'reply')
                    for i in range(5)
                )
                ad_dw.queue(nid_dc_full, NormalizeIncrementalResult(state={'cf': 1}))
                # Store-only tip='dcf4' (and view-backed tip='dcf4') must know dcf5 is the cause for da2.
                cf_full = normalization.read_normalized(self.root, ag_dw)
                self.assertEqual([cf_full.transcript.turns[0].entries[1].body.unanswered, cf_full.transcript.turns[0].entries[2].body.unanswered], [False, False])
                ad_dw.absent.add(nid_dc_full)
                cf_tip_store = normalization.read_normalized(self.root, ag_dw, tip='dcf4')
                self.assertEqual([cf_tip_store.transcript.turns[0].entries[1].body.unanswered, cf_tip_store.transcript.turns[0].entries[2].body.unanswered], [True, False])
                ad_dw.absent.discard(nid_dc_full)

                # Form 1: rewind B to after db4 (cutting db5, which answered da2/c1), then write C (dc1..dc4) from B!
                write_json(ag_dw / 'properties.json', {**props_dw, 'native_session_id': nid_db})
                ad_dw.views[nid_db] = tuple(
                    RowFact(position=str(i), ref=f'db{i+1}', kind='user' if i == 0 else 'assistant', label='prompt' if i == 0 else 'reply')
                    for i in range(4)
                )
                ad_dw.queue(nid_db, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(cut_after_row='db4'),),
                    state={'b': 2},
                ))
                b_after_rw = normalization.read_normalized(self.root, ag_dw)
                self.assertTrue(b_after_rw.transcript.turns[0].entries[1].body.unanswered)
                self.assertFalse(b_after_rw.transcript.turns[0].entries[2].body.unanswered)
                normalized_store.record_written_session(
                    ag_dw, source_harness='claude', source_native_id=nid_db, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_dc,
                        files=(NormalizedFile(path=f'sessions/{nid_dc}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='dc4',
                            rows=tuple(WrittenRowLink(native_row=f'dc{i+1}', turn_index=0, entry_index=i) for i in range(4)),
                            state={'c': 1},
                        ),
                    ),
                )
                write_json(ag_dw / 'properties.json', {**props_dw, 'native_session_id': nid_dc})
                ad_dw.views[nid_dc] = tuple(
                    RowFact(position=str(i), ref=f'dc{i+1}', kind='user' if i == 0 else 'assistant', label='prompt' if i == 0 else 'reply')
                    for i in range(4)
                )
                ad_dw.queue(nid_dc, NormalizeIncrementalResult(state={'c': 1}))
                c_view = normalization.read_normalized(self.root, ag_dw)
                self.assertTrue(c_view.transcript.turns[0].entries[1].body.unanswered)
                self.assertFalse(c_view.transcript.turns[0].entries[2].body.unanswered)
                ad_dw.absent.add(nid_dc)
                c_store = normalization.read_normalized(self.root, ag_dw)
                self.assertTrue(c_store.transcript.turns[0].entries[1].body.unanswered)
                self.assertFalse(c_store.transcript.turns[0].entries[2].body.unanswered)
                ad_dw.absent.discard(nid_dc)

            # Guard row (transcripts unwritten-cause.patch):
            # A written turn ended by an unwritten zero-entry cause (turn_duration) hangs on the last written
            # row before it, so reading at a mid-turn tip or rewinding before that row clears end_state.
            ag_uc, nid_uc = self._make_agent()
            nid_tr_w = str(uuid4())
            props_uc = json.loads((ag_uc / 'properties.json').read_text(encoding='utf-8'))
            ad_uc = _ForkViewAdapter(self.work / 'native-home')
            ad_uc.views[nid_uc] = (
                RowFact(position='0', ref='uc_p', kind='user', label='prompt'),
                RowFact(position='1', ref='uc_r', kind='assistant', label='reply'),
                RowFact(position='2', ref='uc_dur', kind='system', label='turn_duration'),
            )
            ad_uc.queue(nid_uc, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='uc_p', kind='prompt', source='person', model='m-uc'),
                    NormalizedTurnMeta(id='uc_p', ended_at='2026-12-13T02:00:05Z', end_state='completed', end_reason='done', caused_by_row='uc_dur'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='uc_p', turn_id='uc_p', entries=(_prompt_entry('p', ref='uc_p'),)),
                    NormalizedRowRecord(native_row='uc_r', turn_id='uc_p', entries=(_text_entry('r', ref='uc_r'),)),
                    NormalizedRowRecord(native_row='uc_dur', turn_id='uc_p', entries=()),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_uc):
                normalization.read_normalized(self.root, ag_uc)
                normalized_store.record_written_session(
                    ag_uc, source_harness='claude', source_native_id=nid_uc, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_tr_w,
                        files=(NormalizedFile(path=f'sessions/{nid_tr_w}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='wuc_r',
                            rows=(
                                WrittenRowLink(native_row='wuc_p', turn_index=0, entry_index=0),
                                WrittenRowLink(native_row='wuc_r', turn_index=0, entry_index=1),
                            ),
                            state={'w': 1},
                        ),
                    ),
                )
                write_json(ag_uc / 'properties.json', {**props_uc, 'native_session_id': nid_tr_w})
                ad_uc.views[nid_tr_w] = (
                    RowFact(position='0', ref='wuc_p', kind='user', label='prompt'),
                    RowFact(position='1', ref='wuc_r', kind='assistant', label='reply'),
                )
                ad_uc.queue(nid_tr_w, NormalizeIncrementalResult(state={'w': 1}))
                full_uc = normalization.read_normalized(self.root, ag_uc)
                self.assertEqual(full_uc.transcript.turns[0].end_state, 'completed')
                # Reading at mid-turn tip='wuc_p' (store-only) must NOT show end_state='completed'.
                ad_uc.absent.add(nid_tr_w)
                mid_store_uc = normalization.read_normalized(self.root, ag_uc, tip='wuc_p')
                self.assertIsNone(mid_store_uc.transcript.turns[0].end_state)
                ad_uc.absent.discard(nid_tr_w)
                # Rewinding into the turn (cut_after_row='wuc_p') must also clear end_state.
                ad_uc.views[nid_tr_w] = (RowFact(position='0', ref='wuc_p', kind='user', label='prompt'),)
                ad_uc.queue(nid_tr_w, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(cut_after_row='wuc_p'),),
                    state={'w': 2},
                ))
                rw_uc = normalization.read_normalized(self.root, ag_uc)
                self.assertIsNone(rw_uc.transcript.turns[0].end_state)

        # 2. Cursor edge guard in _resolve_combined_boundary (before=page.next and after=page.previous on
        #    partially cleaned-up turns) AND _is_stored_cursor (norm: entry cursor accepted when no turns vanished).
        class _EdgeViewAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.facts: tuple[RowFact, ...] = ()
                self.absent = False

            def transcript_view(self, session, *, tip=None, reader=None):
                if self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=self.facts, history=tuple(range(len(self.facts))), context_from=0,
                    tip=self.facts[-1].ref if self.facts else None,
                    gap=None, summary=None, history_version=len(self.facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return not self.absent

        ag2, nid2 = self._make_agent()
        ad2 = _EdgeViewAdapter(self.work / 'native-home')
        full2 = (
            RowFact(position='0', ref='t1', kind='user', label='prompt'),
            RowFact(position='1', ref='t2', kind='user', label='prompt'),
            RowFact(position='2', ref='t2_cb', kind='system', label='compact_boundary'),
            RowFact(position='3', ref='t2_cs', kind='system', label='compaction'),
        )
        ad2.facts = full2
        ad2.queue(nid2, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='t1', kind='prompt', source='person'),
                NormalizedTurnMeta(id='t2', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='t1', turn_id='t1', entries=(_prompt_entry('one', ref='t1'),)),
                NormalizedRowRecord(native_row='t2', turn_id='t2', entries=(_prompt_entry('two', ref='t2'),)),
                NormalizedRowRecord(native_row='t2_cb', turn_id='t2', entries=()),
                NormalizedRowRecord(native_row='t2_cs', turn_id='t2', entries=(nt.Entry(body=nt.Compaction(summary='s', covers=()), role='harness', ref='t2_cs'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            # Mint a store-only norm: entry cursor while file is absent, then restore full file (0 vanished turns!):
            # _is_stored_cursor must still route the norm: cursor through _resolve_combined_boundary.
            ad2.absent = True
            store_p = normalization.read_normalized(self.root, ag2)
            t1_norm_cursor = store_p.transcript.turns[0].entries[0].cursor
            ad2.absent = False
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag2, after=t1_norm_cursor).transcript.turns], ['t2'])
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag2, before=t1_norm_cursor).transcript.turns], ['t1'])

            # Clean-up leaves t2 partially vanished (t2_cb, t2_cs) and t1 fully vanished:
            # page.next has edge='after' on t2, page.previous has edge='before' on t1.
            # Reversed direction (before=page.next, after=page.previous) MUST respect the cursor's edge!
            ad2.facts = full2[2:]
            whole2 = normalization.read_normalized(self.root, ag2)
            self.assertEqual([t.id for t in whole2.transcript.turns], ['t1', 't2'])
            back_from_next = normalization.read_normalized(self.root, ag2, before=whole2.next, limit=1)
            self.assertEqual([t.id for t in back_from_next.transcript.turns], ['t2'])
            fwd_from_prev = normalization.read_normalized(self.root, ag2, after=whole2.previous, limit=1)
            self.assertEqual([t.id for t in fwd_from_prev.transcript.turns], ['t1'])

    def test_write_and_copy_chain_parent_snapshot_invariant(self):
        """A session made from another (written or copied, across any slice split and mid-slice or post-hop ancestor mutations) equals its proved parent as read when each inherited turn was matched."""
        import random
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView

        class _ChainIsoAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.context_from: dict[str, int] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                hist = getattr(self, 'histories', {}).get(session.native_id, tuple(range(len(facts))))
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=hist, context_from=self.context_from.get(session.native_id, 0),
                    tip=facts[hist[-1]].ref if hist else None,
                    gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        def _turn_snap(t):
            return (
                t.model, t.effort, t.started_at, t.ended_at, t.end_state,
                (t.usage.input_tokens, t.usage.output_tokens) if t.usage else None,
                tuple((e.ref, getattr(e.body, 'unanswered', None)) for e in t.entries),
            )

        def _snap_by_ref(page) -> dict[str, tuple]:
            return {t.entries[0].ref: _turn_snap(t) for t in page.transcript.turns if t.entries}

        def _build_facts(
            items: list[tuple[str, str]],
            o1_extras: list[str],
            turn_extras: dict[str, list[str]] | None = None,
            comp_rows: set[str] | frozenset[str] = frozenset(),
        ) -> tuple[tuple[RowFact, ...], int]:
            facts = []
            pos = 0
            ctx_from = 0
            for r, ref in items:
                facts.append(RowFact(position=str(pos), ref=r, kind='user', label='prompt'))
                pos += 1
                extras = o1_extras if ref == 'o1' else ((turn_extras or {}).get(ref, ()))
                for er in extras:
                    is_comp = er in comp_rows
                    if is_comp:
                        ctx_from = pos
                    facts.append(RowFact(
                        position=str(pos), ref=er,
                        kind='system' if is_comp else 'assistant',
                        label='compaction' if is_comp else 'reply',
                    ))
                    pos += 1
            return tuple(facts), ctx_from

        def _set_view(
            ad: _ChainIsoAdapter,
            nid: str,
            items: list[tuple[str, str]],
            o1_extras: list[str],
            turn_extras: dict[str, list[str]],
            comp_rows: set[str],
        ) -> None:
            facts, ctx_from = _build_facts(items, o1_extras, turn_extras, comp_rows)
            ad.views[nid] = facts
            ad.context_from[nid] = ctx_from

        def _mutate_ancestors(
            ag: Path,
            base_props: dict,
            ad: _ChainIsoAdapter,
            sess_rows: dict[str, list[tuple[str, str]]],
            sess_call_rows: dict[str, list[str]],
            sess_turn_extras: dict[str, dict[str, list[str]]],
            sess_comp_rows: dict[str, set[str]],
            written_nids: set[str],
            target_ancestors: list[str],
            rng: random.Random,
            tag: str,
            seq_box: list[int],
            *,
            protected_rows: set[str] = frozenset(),
            allow_rewind: bool = True,
        ) -> None:
            for anc_idx, anc_nid in enumerate(target_ancestors):
                anc_items = sess_rows[anc_nid]
                if not anc_items:
                    continue
                seq_box[0] += 1
                seq_no = seq_box[0]
                write_json(ag / 'properties.json', {**base_props, 'native_session_id': anc_nid})
                rewinds_out = ()
                if (allow_rewind and anc_nid not in reordered_match_nids
                        and len(anc_items) >= 3 and anc_items[-1][0] not in protected_rows and rng.random() < 0.45):
                    prev_row, prev_ref = anc_items[-2]
                    prev_extras = sess_call_rows[anc_nid] if prev_ref == 'o1' else sess_turn_extras[anc_nid].get(prev_ref, [])
                    cut_row = prev_extras[-1] if prev_extras else prev_row
                    _, popped_ref = anc_items.pop()
                    sess_turn_extras[anc_nid].pop(popped_ref, None)
                    _set_view(ad, anc_nid, anc_items, sess_call_rows[anc_nid], sess_turn_extras[anc_nid], sess_comp_rows[anc_nid])
                    rewinds_out = (NormalizedRewind(cut_after_row=cut_row),)
                is_written = anc_nid in written_nids
                ad.queue(anc_nid, NormalizeIncrementalResult(
                    rewinds=rewinds_out,
                    turns=tuple(
                        NormalizedTurnMeta(
                            id=(r if is_written else tid), model=f'{tag}-{anc_idx}-{seq_no}',
                            effort=rng.choice(('low', 'medium', 'high')),
                            end_state=rng.choice(('completed', 'failed')),
                        )
                        for r, tid in anc_items
                    ),
                    state={'mut': seq_no},
                ))
                normalization.read_normalized(self.root, ag)

        # CHAIN_SEEDS histories, the same ones every run,
        # across 4-hop write/copy chains with random slice boundaries (one call, max_batches=1, mixed),
        # random match orders (parent-unique-first, natural, shuffled), rewind-then-write (including tool
        # call unanswered state), mid-slice and post-hop ancestor patches/rewinds, and index rebuilds.
        for seed in range(CHAIN_SEEDS):
            rng = random.Random(f'parent-snapshot-sliced-{seed}')
            ag, cur_nid = self._make_agent()
            base_props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
            ad = _ChainIsoAdapter(self.work / 'native-home')
            seq_box = [0]
            # Per-session list of (native_row_ref, stored_turn_id_and_entry_ref).
            # Origin has o0 (prompt) and o1 (prompt + tool_call + tool_result [+ optional compaction]) so
            # rewind-then-write tests turn details, tool-call unanswered state, AND compaction in_context.
            has_origin_comp = (seed % 2 == 0)
            sess_rows: dict[str, list[tuple[str, str]]] = {cur_nid: [('o0', 'o0'), ('o1', 'o1')]}
            # Per-session extra rows attached to o1: [call_row, res_row(, comp_row)] if still active on that session.
            sess_call_rows: dict[str, list[str]] = {
                cur_nid: ['o1_call', 'o1_res', 'o1_comp'] if has_origin_comp else ['o1_call', 'o1_res'],
            }
            sess_turn_extras: dict[str, dict[str, list[str]]] = {cur_nid: {}}
            sess_comp_rows: dict[str, set[str]] = {cur_nid: {'o1_comp'} if has_origin_comp else set()}
            written_nids: set[str] = set()
            legacy_written_nids: set[str] = set()
            reordered_match_nids: set[str] = set()
            dropped_o1_nids: set[str] = set()
            ancestors: list[str] = [cur_nid]
            _set_view(ad, cur_nid, sess_rows[cur_nid], sess_call_rows[cur_nid], sess_turn_extras[cur_nid], sess_comp_rows[cur_nid])
            o1_call_e = nt.Entry(body=nt.ToolCall(call_id='oc', arguments=nt.ShellArgs(command='echo x'), unanswered=True), role='assistant', ref='o1_call')
            o1_res_e = nt.Entry(body=nt.ToolResult(call_id='oc', tool='shell', content=(nt.TextPart(text='x'),), detail=nt.ShellDetail(state='completed', exit_code=0)), role='harness', ref='o1_res')
            o1_comp_e = nt.Entry(body=nt.Compaction(trigger='harness', summary='o1-comp'), role='harness', ref='o1_comp')
            origin_rows = [
                NormalizedRowRecord(native_row='o0', turn_id='o0', entries=(_prompt_entry('zero', ref='o0'),)),
                NormalizedRowRecord(native_row='o1', turn_id='o1', entries=(_prompt_entry('one', ref='o1'),)),
                NormalizedRowRecord(native_row='o1_call', turn_id='o1', entries=(o1_call_e,)),
                NormalizedRowRecord(native_row='o1_res', turn_id='o1', entries=(o1_res_e,)),
            ]
            if has_origin_comp:
                origin_rows.append(NormalizedRowRecord(native_row='o1_comp', turn_id='o1', entries=(o1_comp_e,)))
            ad.queue(cur_nid, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(
                        id='o0', kind='prompt', source='person', model=f'm0-{seed}', effort='medium',
                        started_at='2026-12-13T00:00:00Z', ended_at='2026-12-13T00:00:05Z', end_state='completed',
                        usage=nt.TokenUsage(input_tokens=10, output_tokens=2),
                    ),
                    NormalizedTurnMeta(
                        id='o1', kind='prompt', source='person', model=f'm1-{seed}', effort='high',
                        started_at='2026-12-13T00:01:00Z', ended_at='2026-12-13T00:01:05Z', end_state='completed',
                        usage=nt.TokenUsage(input_tokens=20, output_tokens=4),
                    ),
                ),
                rows=tuple(origin_rows),
                updates=(NormalizedEntryUpdate(native_row='o1_call', unanswered=False, caused_by_row='o1_res'),),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad), patch('os.fsync', lambda _fd: None):
                normalization.read_normalized(self.root, ag)

                for hop in range(4):
                    parent_nid = cur_nid
                    # Optionally rewind parent's o1_res (and o1_comp + any later own turns) BEFORE making the child
                    # (rewind-then-write / rewind-then-copy on BOTH origin AND written/copied parents!)
                    # so a child written from a rewound session never resurrects a rewound tool result or compaction.
                    if (parent_nid not in dropped_o1_nids and parent_nid not in reordered_match_nids
                            and len(sess_call_rows[parent_nid]) >= 2 and rng.random() < 0.35):
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': parent_nid})
                        call_row = sess_call_rows[parent_nid][0]
                        sess_rows[parent_nid] = sess_rows[parent_nid][:2]
                        sess_call_rows[parent_nid] = [call_row]
                        sess_turn_extras[parent_nid] = {}
                        seq_box[0] += 1
                        rw_turns = ()
                        rw_rows = ()
                        # If a copied parent rewound away its only own turn, continue it with a new prompt
                        # (as a real resumed branch does) so later copies can still distinguish it from its origin.
                        if len(ancestors) > 1 and parent_nid not in written_nids:
                            rw_own = f'rw_own_{hop}_{seq_box[0]}'
                            sess_rows[parent_nid].append((rw_own, rw_own))
                            rw_turns = (NormalizedTurnMeta(id=rw_own, kind='prompt', source='person', model=f'rw-{hop}'),)
                            rw_rows = (NormalizedRowRecord(native_row=rw_own, turn_id=rw_own, entries=(_prompt_entry(rw_own, ref=rw_own),)),)
                        _set_view(ad, parent_nid, sess_rows[parent_nid], sess_call_rows[parent_nid], sess_turn_extras[parent_nid], sess_comp_rows[parent_nid])
                        ad.queue(parent_nid, NormalizeIncrementalResult(
                            rewinds=(NormalizedRewind(cut_after_row=call_row),),
                            turns=rw_turns,
                            rows=rw_rows,
                            state={'pre_rw': seq_box[0]},
                        ))
                        normalization.read_normalized(self.root, ag)

                    write_json(ag / 'properties.json', {**base_props, 'native_session_id': parent_nid})
                    parent_page = normalization.read_normalized(self.root, ag)
                    parent_items = list(sess_rows[parent_nid])
                    parent_o1_extras = list(sess_call_rows[parent_nid])
                    parent_turn_extras = {k: list(v) for k, v in sess_turn_extras[parent_nid].items()}
                    parent_comp_rows = set(sess_comp_rows[parent_nid])
                    inherited_n = len(parent_items)
                    child_nid = str(uuid4())
                    seq_box[0] += 1
                    child_own = f'own_{hop}_{seq_box[0]}'
                    add_own_comp = rng.random() < 0.35
                    child_own_comp = f'{child_own}_comp' if add_own_comp else None

                    def _make_own_rows(prior_facts: tuple[RowFact, ...]) -> tuple[NormalizedRowRecord, ...]:
                        recs = [NormalizedRowRecord(native_row=child_own, turn_id=child_own, entries=(_prompt_entry(child_own, ref=child_own),))]
                        if child_own_comp is not None:
                            use_covers = rng.random() < 0.5
                            covers = tuple(f.ref for f in prior_facts if f.ref) if use_covers else ()
                            recs.append(NormalizedRowRecord(
                                native_row=child_own_comp, turn_id=child_own,
                                entries=(nt.Entry(body=nt.Compaction(trigger='harness', summary=f'c-{hop}', covers=covers), role='harness', ref=child_own_comp),),
                            ))
                        return tuple(recs)

                    if rng.random() < 0.4:
                        # Written child from parent, plus one own turn (with optional own compaction) appended to child.
                        p_now = _snap_by_ref(parent_page)
                        expected_by_ref = {ref: p_now[ref] for _, ref in parent_items}
                        ad.absent.add(parent_nid)
                        p_store = normalization.read_normalized(self.root, ag)
                        ad.absent.discard(parent_nid)
                        store_idx_by_ref = {
                            t.entries[0].ref: idx_i
                            for idx_i, t in enumerate(p_store.transcript.turns)
                            if t.entries
                        }
                        use_turn_ref = rng.random() < 0.5
                        if not use_turn_ref:
                            legacy_written_nids.add(child_nid)
                        if parent_nid in reordered_match_nids:
                            reordered_match_nids.add(child_nid)
                        links = []
                        child_items: list[tuple[str, str]] = []
                        child_o1_extras: list[str] = []
                        child_turn_extras: dict[str, list[str]] = {}
                        child_comp_rows: set[str] = set()
                        for t_idx, (_, ref) in enumerate(parent_items):
                            seq_box[0] += 1
                            w_row = f'w_{hop}_{t_idx}_{seq_box[0]}'
                            links.append(WrittenRowLink(
                                native_row=w_row, turn_index=store_idx_by_ref[ref], entry_index=0,
                                **({'turn_ref': w_row} if use_turn_ref else {}),
                            ))
                            child_items.append((w_row, ref))
                            extras_here = parent_o1_extras if ref == 'o1' else parent_turn_extras.get(ref, [])
                            turn_entries_here = p_store.transcript.turns[store_idx_by_ref[ref]].entries
                            # Occasionally omit an o1 extra entry and append a trailing entry_index=None metadata row
                            # (Codex-shaped written turn) so _with_unwritten_entries + intra-turn entry order are exercised.
                            drop_o1_first = (
                                use_turn_ref
                                and ref == 'o1'
                                and parent_nid not in dropped_o1_nids
                                and parent_nid not in reordered_match_nids
                                and len(turn_entries_here) >= 3
                                and len(extras_here) == len(turn_entries_here) - 1
                                and rng.random() < 0.35
                            )
                            if drop_o1_first:
                                dropped_o1_nids.add(child_nid)
                            elif ref == 'o1' and parent_nid in dropped_o1_nids:
                                dropped_o1_nids.add(child_nid)
                            for e_i in range(len(turn_entries_here) - 1):
                                if drop_o1_first and e_i == 0:
                                    continue
                                seq_box[0] += 1
                                we_row = f'we_{hop}_{t_idx}_{e_i}_{seq_box[0]}'
                                links.append(WrittenRowLink(
                                    native_row=we_row, turn_index=store_idx_by_ref[ref], entry_index=e_i + 1,
                                    **({'turn_ref': w_row} if use_turn_ref else {}),
                                ))
                                if ref == 'o1':
                                    child_o1_extras.append(we_row)
                                else:
                                    child_turn_extras.setdefault(ref, []).append(we_row)
                                if turn_entries_here[e_i + 1].kind == 'compaction':
                                    child_comp_rows.add(we_row)
                            if drop_o1_first:
                                seq_box[0] += 1
                                trailing_meta = f'wm_{hop}_{t_idx}_{seq_box[0]}'
                                links.append(WrittenRowLink(
                                    native_row=trailing_meta, turn_index=store_idx_by_ref[ref], entry_index=None,
                                    turn_ref=w_row,
                                ))
                                child_o1_extras.append(trailing_meta)
                        last_written = links[-1].native_row
                        write_res = NormalizeWriteResult(
                            native_id=child_nid,
                            files=(NormalizedFile(path=f'sessions/{child_nid}.jsonl', content=b'{}\n'),),
                            written=NormalizedWriteBoundary(through=last_written, rows=tuple(links), state={'w': 1}),
                        )
                        normalized_store.record_written_session(
                            ag, source_harness='claude', source_native_id=parent_nid,
                            target_harness='claude', write_result=write_res,
                        )
                        written_nids.add(child_nid)
                        child_items.append((child_own, child_own))
                        prior_facts, _ = _build_facts(child_items, child_o1_extras, child_turn_extras, child_comp_rows)
                        if child_own_comp is not None:
                            child_turn_extras[child_own] = [child_own_comp]
                            child_comp_rows.add(child_own_comp)
                        sess_rows[child_nid] = child_items
                        sess_call_rows[child_nid] = child_o1_extras
                        sess_turn_extras[child_nid] = child_turn_extras
                        sess_comp_rows[child_nid] = child_comp_rows
                        _set_view(ad, child_nid, child_items, child_o1_extras, child_turn_extras, child_comp_rows)
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': child_nid})
                        ad.queue(child_nid, NormalizeIncrementalResult(
                            turns=(NormalizedTurnMeta(id=child_own, kind='prompt', source='person', model=f'own-{hop}'),),
                            rows=_make_own_rows(prior_facts),
                            state={'w': 2},
                        ))
                        normalization.read_normalized(self.root, ag)
                    else:
                        # Copied child with random match order, random slice boundaries, and mid-slice mutations.
                        if parent_nid in legacy_written_nids:
                            legacy_written_nids.add(child_nid)
                        if parent_nid in reordered_match_nids:
                            reordered_match_nids.add(child_nid)
                        if parent_nid in dropped_o1_nids:
                            dropped_o1_nids.add(child_nid)
                        child_items = [*parent_items, (child_own, child_own)]
                        child_o1_extras = list(parent_o1_extras)
                        child_turn_extras = {k: list(v) for k, v in parent_turn_extras.items()}
                        child_comp_rows = set(parent_comp_rows)
                        prior_facts, _ = _build_facts(child_items, child_o1_extras, child_turn_extras, child_comp_rows)
                        if child_own_comp is not None:
                            child_turn_extras[child_own] = [child_own_comp]
                            child_comp_rows.add(child_own_comp)
                        sess_rows[child_nid] = child_items
                        sess_call_rows[child_nid] = child_o1_extras
                        sess_turn_extras[child_nid] = child_turn_extras
                        sess_comp_rows[child_nid] = child_comp_rows
                        _set_view(ad, child_nid, child_items, child_o1_extras, child_turn_extras, child_comp_rows)
                        order_mode = rng.choice(('unique_first', 'natural', 'shuffled'))
                        if order_mode != 'natural':
                            reordered_match_nids.add(child_nid)
                        if order_mode == 'unique_first':
                            match_order = [parent_items[-1], *parent_items[:-1]]
                        elif order_mode == 'natural':
                            match_order = list(parent_items)
                        else:
                            match_order = list(parent_items)
                            rng.shuffle(match_order)

                        def _expand_slice(sl: list[tuple[str, str]]) -> tuple[str, ...]:
                            out_r: list[str] = []
                            for r, ref in sl:
                                out_r.append(r)
                                if ref == 'o1':
                                    out_r.extend(parent_o1_extras)
                                elif ref in parent_turn_extras:
                                    out_r.extend(parent_turn_extras[ref])
                            return tuple(out_r)

                        ad.absent.add(parent_nid)
                        parent_store_tids = {
                            t.entries[0].ref: t.id
                            for t in normalization.read_normalized(self.root, ag).transcript.turns
                            if t.entries
                        }
                        ad.absent.discard(parent_nid)

                        def _expand_turns(sl: list[tuple[str, str]]) -> dict[str, str]:
                            out_t: dict[str, str] = {}
                            for r, ref in sl:
                                tid = parent_store_tids.get(ref, r)
                                out_t[r] = tid
                                if ref == 'o1':
                                    for ex in parent_o1_extras:
                                        out_t[ex] = tid
                                elif ref in parent_turn_extras:
                                    for ex in parent_turn_extras[ref]:
                                        out_t[ex] = tid
                            return out_t

                        n_slices = rng.randint(1, min(3, len(match_order)))
                        if n_slices == 1:
                            slices = [match_order]
                        else:
                            cuts = sorted(rng.sample(range(1, len(match_order)), n_slices - 1))
                            slices = [
                                match_order[a:b]
                                for a, b in zip([0, *cuts], [*cuts, len(match_order)])
                            ]
                        sync_mode = rng.choice(('one_call', 'max_batches_1', 'mixed'))
                        proves_on_first = (parent_items[-1] in slices[0]) or len(ancestors) == 1
                        expected_by_ref = {}

                        def _fork_turns_for_slice(sl: list[tuple[str, str]], is_final: bool) -> tuple[NormalizedTurnMeta, ...]:
                            # Simulate a fork reader re-declaring matched written turns (Fix 2 guard:
                            # must never create duplicate empty SESSION:ID turns or overwrite written details).
                            out_t: list[NormalizedTurnMeta] = [
                                NormalizedTurnMeta(id=r, model='reread-from-file', caused_by_row=r)
                                for r, _ in sl
                                if r.startswith('w_')
                            ]
                            if is_final:
                                out_t.append(NormalizedTurnMeta(id=child_own, kind='prompt', source='person', model=f'own-{hop}'))
                            return tuple(out_t)

                        if sync_mode != 'one_call' and len(slices) > 1 and proves_on_first:
                            groups = (
                                [(slices[0], 1), (slices[1:], None)]
                                if sync_mode == 'mixed'
                                else [([sl], 1) for sl in slices]
                            )
                            batch_no = 0
                            for g_idx, (g_slices, max_b) in enumerate(groups):
                                is_last_group = (g_idx == len(groups) - 1)
                                group_batches = [g_slices] if (g_slices and isinstance(g_slices[0], tuple)) else g_slices
                                write_json(ag / 'properties.json', {**base_props, 'native_session_id': parent_nid})
                                p_now = _snap_by_ref(normalization.read_normalized(self.root, ag))
                                for sl in group_batches:
                                    for _, ref in sl:
                                        expected_by_ref[ref] = p_now[ref]
                                write_json(ag / 'properties.json', {**base_props, 'native_session_id': child_nid})
                                for b_i, sl in enumerate(group_batches):
                                    batch_no += 1
                                    is_final = is_last_group and (b_i == len(group_batches) - 1)
                                    ad.queue(child_nid, NormalizeIncrementalResult(
                                        matched_rows=_expand_slice(sl),
                                        matched_row_turns=_expand_turns(sl),
                                        turns=_fork_turns_for_slice(sl, is_final),
                                        rows=_make_own_rows(prior_facts) if is_final else (),
                                        state={'c': batch_no},
                                        has_more=not is_final,
                                    ))
                                child_sess = SessionHandle.from_records(
                                    read_json(ag / 'properties.json'), read_json(ag / 'runtime.json'), ag)
                                _, _, _ = normalized_store.sync_session_slice(self.root, ag, ad, child_sess, max_batches=max_b)
                                if not is_last_group:
                                    # Optionally fork a sibling from parent BETWEEN the steps of child's first storing.
                                    if g_idx == 0 and rng.random() < 0.35:
                                        sib_nid = str(uuid4())
                                        seq_box[0] += 1
                                        sib_own = f'sib_{hop}_{seq_box[0]}'
                                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': parent_nid})
                                        sib_parent_snap = _snap_by_ref(normalization.read_normalized(self.root, ag))
                                        sib_items = [*parent_items, (sib_own, sib_own)]
                                        _set_view(ad, sib_nid, sib_items, parent_o1_extras, parent_turn_extras, parent_comp_rows)
                                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': sib_nid})
                                        ad.queue(sib_nid, NormalizeIncrementalResult(
                                            matched_rows=_expand_slice(parent_items),
                                            matched_row_turns=_expand_turns(parent_items),
                                            turns=(
                                                *_fork_turns_for_slice(parent_items, False),
                                                NormalizedTurnMeta(id=sib_own, kind='prompt', source='person', model=f'sib-{hop}'),
                                            ),
                                            rows=(NormalizedRowRecord(native_row=sib_own, turn_id=sib_own, entries=(_prompt_entry(sib_own, ref=sib_own),)),),
                                            state={'sib': 1},
                                        ))
                                        sib_view = normalization.read_normalized(self.root, ag)
                                        self.assertEqual(
                                            {ref: _snap_by_ref(sib_view)[ref] for _, ref in parent_items},
                                            {ref: sib_parent_snap[ref] for _, ref in parent_items},
                                            msg=(seed, hop, 'mid-first-store-sib-view'),
                                        )
                                        ad.absent.add(sib_nid)
                                        sib_store = normalization.read_normalized(self.root, ag)
                                        if parent_nid in legacy_written_nids:
                                            s_sh = [(t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in sib_store.transcript.turns]
                                            v_sh = [(t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in sib_view.transcript.turns]
                                            if parent_nid in reordered_match_nids:
                                                self.assertEqual(sorted(s_sh, key=str), sorted(v_sh, key=str), msg=(seed, hop, 'mid-first-store-sib-store'))
                                            else:
                                                self.assertEqual(s_sh, v_sh, msg=(seed, hop, 'mid-first-store-sib-store'))
                                        elif parent_nid in reordered_match_nids:
                                            self.assertEqual(
                                                {t.id: (t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in sib_store.transcript.turns},
                                                {t.id: (t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in sib_view.transcript.turns},
                                                msg=(seed, hop, 'mid-first-store-sib-store'),
                                            )
                                        else:
                                            self.assertEqual(
                                                [(t.id, t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in sib_store.transcript.turns],
                                                [(t.id, t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in sib_view.transcript.turns],
                                                msg=(seed, hop, 'mid-first-store-sib-store'),
                                            )
                                        ad.absent.discard(sib_nid)
                                    rem_groups = groups[g_idx + 1:]
                                    remaining_rows: set[str] = set()
                                    for rem_g, _ in rem_groups:
                                        rem_batches = [rem_g] if (rem_g and isinstance(rem_g[0], tuple)) else rem_g
                                        for rem_sl in rem_batches:
                                            for r, _ in rem_sl:
                                                remaining_rows.add(r)
                                    _mutate_ancestors(
                                        ag, base_props, ad, sess_rows, sess_call_rows, sess_turn_extras, sess_comp_rows,
                                        written_nids, ancestors, rng,
                                        f'mid-{hop}-{g_idx}', seq_box,
                                        protected_rows=remaining_rows,
                                        allow_rewind=True,
                                    )
                        else:
                            # Optionally attach a caused turn detail on parent's tail, snapshot parent, then rewind
                            # parent (cut or off_rows) BEFORE child's first read (reviewer-II's fork-before-rewind rule).
                            if len(parent_items) >= 3 and parent_nid not in written_nids and parent_nid not in reordered_match_nids and rng.random() < 0.4:
                                seq_box[0] += 1
                                tail_r, tail_ref = parent_items[-1]
                                write_json(ag / 'properties.json', {**base_props, 'native_session_id': parent_nid})
                                ad.queue(parent_nid, NormalizeIncrementalResult(
                                    turns=(NormalizedTurnMeta(
                                        id=tail_ref, model=f'pre-rw-{hop}-{seq_box[0]}', caused_by_row=tail_r,
                                    ),),
                                    state={'pre_rw': seq_box[0]},
                                ))
                                parent_page = normalization.read_normalized(self.root, ag)
                                p_now = _snap_by_ref(parent_page)
                                for _, ref in parent_items:
                                    expected_by_ref[ref] = p_now[ref]
                                prev_r, prev_ref = parent_items[-2]
                                prev_extras = parent_o1_extras if prev_ref == 'o1' else parent_turn_extras.get(prev_ref, [])
                                cut_r = prev_extras[-1] if prev_extras else prev_r
                                tail_extras = parent_turn_extras.get(tail_ref, [])
                                seq_box[0] += 1
                                rw_obj = (
                                    NormalizedRewind(cut_after_row=cut_r)
                                    if rng.random() < 0.5
                                    else NormalizedRewind(off_rows=(tail_r, *tail_extras))
                                )
                                sess_rows[parent_nid].pop()
                                sess_turn_extras[parent_nid].pop(tail_ref, None)
                                _set_view(ad, parent_nid, sess_rows[parent_nid], sess_call_rows[parent_nid], sess_turn_extras[parent_nid], sess_comp_rows[parent_nid])
                                ad.queue(parent_nid, NormalizeIncrementalResult(
                                    rewinds=(rw_obj,), state={'rw_before_fork_read': seq_box[0]},
                                ))
                                normalization.read_normalized(self.root, ag)
                            else:
                                p_now = _snap_by_ref(parent_page)
                                for _, ref in parent_items:
                                    expected_by_ref[ref] = p_now[ref]
                            write_json(ag / 'properties.json', {**base_props, 'native_session_id': child_nid})
                            for s_idx, sl in enumerate(slices):
                                is_last = (s_idx == len(slices) - 1)
                                ad.queue(child_nid, NormalizeIncrementalResult(
                                    matched_rows=_expand_slice(sl),
                                    matched_row_turns=_expand_turns(sl),
                                    turns=_fork_turns_for_slice(sl, is_last),
                                    rows=_make_own_rows(prior_facts) if is_last else (),
                                    state={'c': s_idx + 1},
                                    has_more=not is_last,
                                ))
                            child_sess = SessionHandle.from_records(
                                read_json(ag / 'properties.json'), read_json(ag / 'runtime.json'), ag)
                            has_more = True
                            while has_more:
                                _, _, has_more = normalized_store.sync_session_slice(
                                    self.root, ag, ad, child_sess,
                                    max_batches=1 if sync_mode == 'max_batches_1' else None,
                                )

                    # Mutate EVERY ancestor AFTER child finished: patch turn details AND optionally rewind!
                    # Keep extras in views when rebuilding ancestor views after rewind.
                    for anc_idx, anc_nid in enumerate(ancestors):
                        anc_items = sess_rows[anc_nid]
                        if not anc_items:
                            continue
                        seq_box[0] += 1
                        seq_no = seq_box[0]
                        write_json(ag / 'properties.json', {**base_props, 'native_session_id': anc_nid})
                        rewinds_out = ()
                        if anc_nid not in reordered_match_nids and len(anc_items) >= 3 and rng.random() < 0.45:
                            prev_row, prev_ref = anc_items[-2]
                            prev_extras = sess_call_rows[anc_nid] if prev_ref == 'o1' else sess_turn_extras[anc_nid].get(prev_ref, [])
                            cut_row = prev_extras[-1] if prev_extras else prev_row
                            _, popped_ref = anc_items.pop()
                            sess_turn_extras[anc_nid].pop(popped_ref, None)
                            _set_view(ad, anc_nid, anc_items, sess_call_rows[anc_nid], sess_turn_extras[anc_nid], sess_comp_rows[anc_nid])
                            rewinds_out = (NormalizedRewind(cut_after_row=cut_row),)
                        is_written = anc_nid in written_nids
                        ad.queue(anc_nid, NormalizeIncrementalResult(
                            rewinds=rewinds_out,
                            turns=tuple(
                                NormalizedTurnMeta(
                                    id=(r if is_written else tid), model=f'post-{hop}-{anc_idx}-{seq_no}',
                                    effort=rng.choice(('low', 'medium', 'high')),
                                    end_state=rng.choice(('completed', 'failed')),
                                )
                                for r, tid in anc_items
                            ),
                            state={'mut': seq_no},
                        ))
                        normalization.read_normalized(self.root, ag)

                    # Periodically unlink index.dat to verify rebuild preserves every materialized detail.
                    if seed % 25 == 0 and hop == 3:
                        for idx_file in (ag / normalized_store.STORE_DIR).glob('**/index.dat'):
                            idx_file.unlink()

                    # Assert child's read of EVERY inherited turn equals parent's read when matched (view & store),
                    # AND assert exact turn counts and in_context parity with and without the file!
                    write_json(ag / 'properties.json', {**base_props, 'native_session_id': child_nid})
                    view_page = normalization.read_normalized(self.root, ag)
                    normalized_store._clear_vanished_cache()
                    uncached_view_page = normalization.read_normalized(self.root, ag)
                    self.assertEqual(
                        [(t.id, t.kind, t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in view_page.transcript.turns],
                        [(t.id, t.kind, t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in uncached_view_page.transcript.turns],
                        msg=(seed, hop, 'cached-vs-uncached'),
                    )
                    self.assertEqual(len(view_page.transcript.turns), len(child_items), msg=(seed, hop, 'view-count'))
                    view_by_ref = _snap_by_ref(view_page)
                    self.assertEqual(
                        {ref: view_by_ref[ref] for _, ref in parent_items},
                        expected_by_ref, msg=(seed, hop, 'view'),
                    )
                    ad.absent.add(child_nid)
                    store_page = normalization.read_normalized(self.root, ag)
                    self.assertEqual(len(store_page.transcript.turns), len(child_items), msg=(seed, hop, 'store-count'))
                    store_by_ref = _snap_by_ref(store_page)
                    self.assertEqual(
                        {ref: store_by_ref[ref] for _, ref in parent_items},
                        expected_by_ref, msg=(seed, hop, 'store'),
                    )
                    if child_nid in legacy_written_nids:
                        if child_nid in reordered_match_nids:
                            store_refs = [tuple(e.ref for e in t.entries) for t in store_page.transcript.turns]
                            view_refs = [tuple(e.ref for e in t.entries) for t in view_page.transcript.turns]
                            self.assertEqual(sorted(store_refs), sorted(view_refs), msg=(seed, hop, 'in_context_and_order'))
                        else:
                            store_shapes = [(t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in store_page.transcript.turns]
                            view_shapes = [(t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in view_page.transcript.turns]
                            self.assertEqual(store_shapes, view_shapes, msg=(seed, hop, 'in_context_and_order'))
                    elif child_nid in reordered_match_nids:
                        # Out-of-file-order synthetic match slices invert session_ord relative to view order;
                        # check turn/entry identity while natural-order slices pin exact in_context and order.
                        self.assertEqual(
                            {t.id: tuple(e.ref for e in t.entries) for t in store_page.transcript.turns},
                            {t.id: tuple(e.ref for e in t.entries) for t in view_page.transcript.turns},
                            msg=(seed, hop, 'in_context_and_order'),
                        )
                    else:
                        self.assertEqual(
                            [(t.id, t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in store_page.transcript.turns],
                            [(t.id, t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in view_page.transcript.turns],
                            msg=(seed, hop, 'in_context_and_order'),
                        )
                    ad.absent.discard(child_nid)

                    cur_nid = child_nid
                    ancestors.append(child_nid)

    def test_copy_materialization_parent_rewind_later_cause_and_unassigned_cause(self):
        """A copy first read after its parent rewound keeps all copied turn details (off_rows and cut), and later-slice cause rows (turn-owned or turn_id=None) materialize onto already-copied turns."""
        from multiverse.harnesses.types import SessionHandle

        # 1. Parent rewinds (both off_rows and cut_after_row) AFTER fork but BEFORE fork's first read.
        for rw_kind in ('off_rows', 'cut'):
            ag, nid_a = self._make_agent()
            nid_b = str(uuid4())
            props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
            ad = FakeIncrementalAdapter(self.work / 'native-home')
            ad.queue(nid_a, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='p1', kind='prompt', source='person', model='m-p1'),
                    NormalizedTurnMeta(id='p3', kind='prompt', source='person', model='m-first', effort='high'),
                    NormalizedTurnMeta(id='p3', model='m-d5', caused_by_row='d5'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('one', ref='p1'),)),
                    NormalizedRowRecord(native_row='t2', turn_id='p1', entries=(_text_entry('r1', ref='t2'),)),
                    NormalizedRowRecord(native_row='p3', turn_id='p3', entries=(_prompt_entry('two', ref='p3'),)),
                    NormalizedRowRecord(native_row='d4', turn_id='p3', entries=(_text_entry('mid', ref='d4'),)),
                    NormalizedRowRecord(native_row='d5', turn_id='p3', entries=(_text_entry('final', ref='d5'),)),
                ),
                state={'a': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad):
                normalization.read_normalized(self.root, ag)
                rw = (
                    NormalizedRewind(off_rows=('p3', 'd4', 'd5'))
                    if rw_kind == 'off_rows'
                    else NormalizedRewind(cut_after_row='t2', cut_by_row='rw-a')
                )
                ad.queue(nid_a, NormalizeIncrementalResult(rewinds=(rw,), state={'a': 2}))
                normalization.read_normalized(self.root, ag)
                write_json(ag / 'properties.json', {**props, 'native_session_id': nid_b})
                ad.queue(nid_b, NormalizeIncrementalResult(
                    matched_rows=('p1', 't2', 'p3', 'd4', 'd5'),
                    matched_row_turns={'p1': 'p1', 't2': 'p1', 'p3': 'p3', 'd4': 'p3', 'd5': 'p3'},
                    state={'b': 1},
                ))
                p_b = normalization.read_normalized(self.root, ag)
                by_id = {t.id: t for t in p_b.transcript.turns}
                self.assertEqual(by_id['p3'].kind, 'prompt', msg=rw_kind)
                self.assertEqual(by_id['p3'].effort, 'high', msg=rw_kind)
                self.assertEqual(by_id['p3'].model, 'm-d5', msg=rw_kind)

        # 2. Cause row matched in a later slice than its turn (cb in newly_matched) AND a turn_id=None
        #    zero-entry cause row matched in a later slice (copied_unassigned_rows loop).
        ag2, nid_p = self._make_agent()
        nid_c = str(uuid4())
        props2 = json.loads((ag2 / 'properties.json').read_text(encoding='utf-8'))
        ad2 = FakeIncrementalAdapter(self.work / 'native-home')
        ad2.queue(nid_p, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='t1', kind='prompt', source='person', model='m1'),),
            rows=(NormalizedRowRecord(native_row='p1', turn_id='t1', entries=(_prompt_entry('go', ref='p1'),)),),
            state={'p': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            # Slice 1: copy matches p1 before d1 and dur1 exist on parent.
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_c})
            ad2.queue(nid_c, NormalizeIncrementalResult(matched_rows=('p1',), matched_row_turns={'p1': 't1'}, state={'c': 1}, has_more=True))
            sess_c = SessionHandle.from_records(read_json(ag2 / 'properties.json'), read_json(ag2 / 'runtime.json'), ag2)
            normalized_store.sync_session_slice(self.root, ag2, ad2, sess_c, max_batches=1)
            # Parent now syncs turn-owned cause d1 (model='m2') and turn_id=None zero-entry cause dur1 (end_state='finished').
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_p})
            ad2.queue(nid_p, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='t1', model='m2', caused_by_row='d1'),
                    NormalizedTurnMeta(id='t1', end_state='finished', ended_at='2026-12-13T00:05:00Z', caused_by_row='dur1'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='d1', turn_id='t1', entries=(_text_entry('ans', ref='d1'),)),
                    NormalizedRowRecord(native_row='dur1', turn_id=None, entries=()),
                ),
                state={'p': 2},
            ))
            normalization.read_normalized(self.root, ag2)
            # Slice 2: copy matches d1 (turn-owned) and dur1 (unassigned, turn_id=None).
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_c})
            ad2.queue(nid_c, NormalizeIncrementalResult(matched_rows=('d1', 'dur1'), matched_row_turns={'d1': 't1', 'dur1': None}, state={'c': 2}))
            p_c = normalization.read_normalized(self.root, ag2)
            self.assertEqual(p_c.transcript.turns[0].model, 'm2')
            self.assertEqual(p_c.transcript.turns[0].end_state, 'finished')
            self.assertEqual(p_c.transcript.turns[0].ended_at, '2026-12-13T00:05:00Z')

    def test_written_turn_ref_rules_and_written_file_read_watermark(self):
        """WrittenRowLink.turn_ref keeps target turn IDs, counts, and details identical across full view, clean-up, store-only, and forks (covering preamble/None, split-entry ownership, split turns, merged turns, and unknown source IDs), and reading a written file proves native-read watermark while never reading it still raises Retry."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptUnavailable, TranscriptView
        from multiverse.runtime.transcripts import Retry

        class _WrittenTurnRefAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.histories: dict[str, tuple[int, ...]] = {}
                self.absent_retry: dict[str, bool] = {}

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent_retry:
                    return TranscriptView(
                        source=TranscriptSource(
                            state='unavailable', home=self.home, reason='gone',
                            retry=self.absent_retry[session.native_id], native_absent=True,
                        ),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                hist = getattr(self, 'histories', {}).get(session.native_id, tuple(range(len(facts))))
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=hist, context_from=0,
                    tip=facts[hist[-1]].ref if hist else None,
                    gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent_retry

            def normalize_incremental(self, request, *, reader=None):
                nid = request.session.native_id
                if nid in self.absent_retry:
                    raise TranscriptUnavailable('gone', retry=self.absent_retry[nid], native_absent=True)
                return super().normalize_incremental(request, reader=reader)

        def _turn_summary(page):
            return [
                (
                    t.id, t.kind, t.source, t.source_harness, t.model, t.effort,
                    t.started_at, t.ended_at, t.end_state, t.end_reason,
                    (
                        t.usage.input_tokens, t.usage.output_tokens,
                        t.usage.cached_input_tokens, t.usage.cache_write_tokens, t.usage.reasoning_tokens,
                    ) if t.usage else None,
                    tuple(e.ref for e in t.entries),
                )
                for t in page.transcript.turns
            ]

        ag, nid_s = self._make_agent()
        nid_w, nid_f = str(uuid4()), str(uuid4())
        props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
        ad = _WrittenTurnRefAdapter(self.work / 'native-home')
        ad.views[nid_s] = (
            RowFact(position='0', ref='x:1', kind='user', label='prompt'),
            RowFact(position='1', ref='x:1r', kind='assistant', label='reply'),
            RowFact(position='2', ref='x:2', kind='user', label='prompt'),
            RowFact(position='3', ref='x:2t', kind='assistant', label='reply'),
            RowFact(position='4', ref='x:2m', kind='user', label='agent_message'),
            RowFact(position='5', ref='x:2r', kind='assistant', label='reply'),
            RowFact(position='6', ref='x:3', kind='user', label='prompt'),
            RowFact(position='7', ref='x:4', kind='user', label='command'),
        )
        agent_msg_e = nt.Entry(
            body=nt.AgentMessage(sender='peer', content=(nt.TextPart(text='update'),)),
            role='user', at='2026-12-13T00:02:10Z', ref='x:2m',
        )
        cmd_e = nt.Entry(
            body=nt.UserCommand(name='status', args='', model_saw=False),
            role='user', at='2026-12-13T00:04:00Z', ref='x:4',
        )
        ad.queue(nid_s, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(
                    id='x:1', kind='prompt', source='person', source_harness='codex',
                    model='m-t1', effort='high', started_at='2026-12-13T00:01:00Z',
                    ended_at='2026-12-13T00:01:05Z', end_state='finished',
                    usage=nt.TokenUsage(input_tokens=10, output_tokens=2),
                ),
                NormalizedTurnMeta(
                    id='x:2', kind='prompt', source='person', source_harness='codex',
                    model='m-t2', effort='medium', started_at='2026-12-13T00:02:00Z',
                    ended_at='2026-12-13T00:02:20Z', end_state='finished', end_reason='done',
                    usage=nt.TokenUsage(input_tokens=30, output_tokens=6),
                ),
                NormalizedTurnMeta(
                    id='x:3', kind='prompt', source='person', source_harness='codex',
                    model='m-t3', effort='low', started_at='2026-12-13T00:03:00Z',
                    ended_at='2026-12-13T00:03:05Z', end_state='finished',
                    usage=nt.TokenUsage(input_tokens=5, output_tokens=1, cached_input_tokens=0),
                ),
                NormalizedTurnMeta(
                    id='x:4', kind='command', source='person', source_harness='codex',
                    model='m-cmd', started_at='2026-12-13T00:04:00Z',
                    ended_at='2026-12-13T00:04:05Z', end_state='error', end_reason='bad',
                    usage=nt.TokenUsage(input_tokens=99, cache_write_tokens=7),
                ),
            ),
            rows=(
                NormalizedRowRecord(native_row='x:1', turn_id='x:1', entries=(_prompt_entry('one', ref='x:1'),)),
                NormalizedRowRecord(native_row='x:1r', turn_id='x:1', entries=(_text_entry('r1', ref='x:1r'),)),
                NormalizedRowRecord(native_row='x:2', turn_id='x:2', entries=(_prompt_entry('two', ref='x:2'),)),
                NormalizedRowRecord(native_row='x:2t', turn_id='x:2', entries=(_text_entry('mid', ref='x:2t'),)),
                NormalizedRowRecord(native_row='x:2m', turn_id='x:2', entries=(agent_msg_e,)),
                NormalizedRowRecord(native_row='x:2r', turn_id='x:2', entries=(_text_entry('r2', ref='x:2r'),)),
                NormalizedRowRecord(native_row='x:3', turn_id='x:3', entries=(_prompt_entry('three', ref='x:3'),)),
                NormalizedRowRecord(native_row='x:4', turn_id='x:4', entries=(cmd_e,)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            # Write W using WrittenRowLink.turn_ref exercising all 6 rules:
            # - Rule 1: w_meta (turn_ref=None -> no turn) + w_pre (turn_ref='preamble', metadata-only preamble)
            # - Rule 3: x:1 prompt linked by w_t1_pre (turn_ref=None), w_t1 (turn_ref='w_t1'), w_t1_dup (turn_ref='w_t2a') -> owned by 'w_t1'
            # - Rule 4: x:2 split into 'w_t2a' (x:2, x:2t) and 'w_t2b' (x:2m, x:2r)
            # - Rule 5: x:3 + x:4 merged into 'w_t3' (x:4 ends later at 00:04:05 -> its end overrides; usage sums counter-by-counter)
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_s, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w,
                    files=(NormalizedFile(path=f'sessions/{nid_w}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='w_t3_cmd',
                        rows=(
                            WrittenRowLink(native_row='w_meta', turn_ref=None),
                            WrittenRowLink(native_row='w_pre', turn_ref='preamble'),
                            WrittenRowLink(native_row='w_pre_ts', turn_index=0, entry_index=None, turn_ref='preamble'),
                            WrittenRowLink(native_row='w_t1_pre', turn_index=0, entry_index=0, turn_ref=None),
                            WrittenRowLink(native_row='w_t1', turn_index=0, entry_index=0, turn_ref='w_t1'),
                            WrittenRowLink(native_row='w_t1_r', turn_index=0, entry_index=1, turn_ref='w_t1'),
                            WrittenRowLink(native_row='w_t1_dup', turn_index=0, entry_index=0, turn_ref='w_t2a'),
                            WrittenRowLink(native_row='w_t2a', turn_index=1, entry_index=0, turn_ref='w_t2a'),
                            WrittenRowLink(native_row='w_t2a_t', turn_index=1, entry_index=1, turn_ref='w_t2a'),
                            WrittenRowLink(native_row='w_t2b', turn_index=1, entry_index=2, turn_ref='w_t2b'),
                            WrittenRowLink(native_row='w_t2b_r', turn_index=1, entry_index=3, turn_ref='w_t2b'),
                            WrittenRowLink(native_row='w_t3', turn_index=2, entry_index=0, turn_ref='w_t3'),
                            WrittenRowLink(native_row='w_t3_cmd', turn_index=3, entry_index=0, turn_ref='w_t3'),
                        ),
                        state={'w': 1},
                        preamble_started_at='2026-12-13T00:00:00Z',
                    ),
                ),
            )
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w})
            full_w_facts = (
                RowFact(position='0', ref='w_pre', kind='system', label='meta', at='2026-12-13T00:00:00Z'),
                RowFact(position='1', ref='w_pre_ts', kind='system', label='meta'),
                RowFact(position='2', ref='w_t1', kind='user', label='prompt'),
                RowFact(position='3', ref='w_t1_r', kind='assistant', label='reply'),
                RowFact(position='4', ref='w_t2a', kind='user', label='prompt'),
                RowFact(position='5', ref='w_t2a_t', kind='assistant', label='reply'),
                RowFact(position='6', ref='w_t2b', kind='user', label='prompt'),
                RowFact(position='7', ref='w_t2b_r', kind='assistant', label='reply'),
                RowFact(position='8', ref='w_t3', kind='user', label='prompt'),
                RowFact(position='9', ref='w_t3_cmd', kind='assistant', label='reply'),
            )
            ad.views[nid_w] = full_w_facts
            # Full view read with empty NormalizeIncrementalResult() (verifying written file without new turns).
            ad.queue(nid_w, NormalizeIncrementalResult())
            p_view = normalization.read_normalized(self.root, ag)
            expected_w = [
                ('preamble', 'preamble', 'harness', 'claude', None, None, '2026-12-13T00:00:00Z', None, None, None, None, ()),
                ('w_t1', 'prompt', 'person', 'codex', 'm-t1', 'high', '2026-12-13T00:01:00Z', '2026-12-13T00:01:05Z', 'finished', None, (10, 2, None, None, None), ('x:1', 'x:1r')),
                ('w_t2a', 'prompt', 'person', 'codex', 'm-t2', 'medium', '2026-12-13T00:02:00Z', None, 'finished', None, None, ('x:2', 'x:2t')),
                ('w_t2b', 'prompt', 'agent', 'codex', 'm-t2', 'medium', '2026-12-13T00:02:10Z', '2026-12-13T00:02:20Z', 'finished', 'done', (30, 6, None, None, None), ('x:2m', 'x:2r')),
                ('w_t3', 'prompt', 'person', 'codex', 'm-t3', 'low', '2026-12-13T00:03:00Z', '2026-12-13T00:04:05Z', 'error', 'bad', (104, 1, 0, 7, None), ('x:3', 'x:4')),
            ]
            self.assertEqual(_turn_summary(p_view), expected_w)
            # Capture turn cursors from the full view read:
            # - cursor_after_t1 points to w_t1_r (which clean-up will remove -> Changed('rewritten') with resume)
            # - cursor_after_t2b points to w_t2b_r (which survives clean-up -> works directly in all three reads)
            first_two_view = normalization.read_normalized(self.root, ag, limit=2)
            self.assertEqual([t.id for t in first_two_view.transcript.turns], ['preamble', 'w_t1'])
            cursor_after_t1 = first_two_view.next
            first_four_view = normalization.read_normalized(self.root, ag, limit=4)
            self.assertEqual([t.id for t in first_four_view.transcript.turns], ['preamble', 'w_t1', 'w_t2a', 'w_t2b'])
            cursor_after_t2b = first_four_view.next

            # Rule 6: source turn ID 'x:1' is unknown in W (view-backed).
            with self.assertRaises(ValueError):
                normalization.read_normalized(self.root, ag, after='x:1')

            # Clean-up read: w_pre, w_pre_ts, w_t1, w_t1_r, w_t2a vanished; w_t2a_t survives (partial!) plus w_t2b..w_t3_cmd.
            ad.views[nid_w] = full_w_facts[5:]
            p_clean = normalization.read_normalized(self.root, ag)
            # Note: metadata-only preamble has no entries so vanished recovery skips empty preambles; all entry turns match.
            self.assertEqual(_turn_summary(p_clean), expected_w[1:])
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag, after='w_t1').transcript.turns], ['w_t2a', 'w_t2b', 'w_t3'])
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag, after=cursor_after_t2b).transcript.turns], ['w_t3'])
            with self.assertRaises(transcripts.Changed) as ch_clean:
                normalization.read_normalized(self.root, ag, after=cursor_after_t1)
            self.assertEqual(ch_clean.exception.reason, 'rewritten')
            self.assertIsNotNone(ch_clean.exception.resume)
            self.assertEqual(
                [t.id for t in normalization.read_normalized(self.root, ag, after=ch_clean.exception.resume).transcript.turns],
                ['w_t2a', 'w_t2b', 'w_t3'],
            )

            # Store-only read (file gone, retry=False): EXACT same 5 turns, IDs, counts, details, and cursor/ID lookups!
            ad.absent_retry[nid_w] = False
            p_store = normalization.read_normalized(self.root, ag)
            self.assertEqual(_turn_summary(p_store), expected_w)
            # Split turn's first part ('w_t2a') finishes only when the next part ('w_t2b') opens:
            # tipping in the middle of 'w_t2a' (before 'w_t2b') leaves its end_state None.
            p_mid_split = normalization.read_normalized(self.root, ag, tip='w_t2a_t')
            self.assertIsNone(next(t for t in p_mid_split.transcript.turns if t.id == 'w_t2a').end_state)
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag, after='w_t1').transcript.turns], ['w_t2a', 'w_t2b', 'w_t3'])
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag, after=cursor_after_t1).transcript.turns], ['w_t2a', 'w_t2b', 'w_t3'])
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag, after=cursor_after_t2b).transcript.turns], ['w_t3'])
            with self.assertRaises(ValueError):
                normalization.read_normalized(self.root, ag, after='x:1')

            # Fork F of W: simulate a real harness reader re-emitting NormalizedTurnMeta for W's written turns
            # (both uncaused and caused by a written row) while matching W's rows, PLUS a new reply row owned by F.
            # Fix 2 (copy-turn-names.patch): F must NOT store duplicate empty F:ID turns or overwrite W's details
            # from written rows, while F's own row ('f_extra') updates the written turn cleanly without scoping.
            ad.absent_retry.pop(nid_w, None)
            ad.views[nid_w] = full_w_facts
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f})
            ad.views[nid_f] = (*full_w_facts, RowFact(position='10', ref='f_extra', kind='assistant', label='reply'))
            ad.queue(nid_f, NormalizeIncrementalResult(
                matched_rows=tuple(f.ref for f in full_w_facts),
                matched_row_turns={
                    'w_pre': 'preamble', 'w_pre_ts': 'preamble',
                    'w_t1': 'w_t1', 'w_t1_r': 'w_t1',
                    'w_t2a': 'w_t2a', 'w_t2a_t': 'w_t2a',
                    'w_t2b': 'w_t2b', 'w_t2b_r': 'w_t2b',
                    'w_t3': 'w_t3', 'w_t3_cmd': 'w_t3',
                },
                turns=(
                    NormalizedTurnMeta(id='w_t1', model='wrong-reread-caused', caused_by_row='w_t1'),
                    NormalizedTurnMeta(id='w_t2a', model='wrong-reread-uncaused'),
                    NormalizedTurnMeta(id='w_t3', effort='high', caused_by_row='f_extra'),
                ),
                rows=(NormalizedRowRecord(native_row='f_extra', turn_id='w_t3', entries=(_text_entry('fork-reply', ref='f_extra'),)),),
                state={'f': 1},
            ))
            expected_f = [
                *expected_w[:-1],
                ('w_t3', 'prompt', 'person', 'codex', 'm-t3', 'high', '2026-12-13T00:03:00Z', '2026-12-13T00:04:05Z', 'error', 'bad', (104, 1, 0, 7, None), ('x:3', 'x:4', 'f_extra')),
            ]
            f_view = normalization.read_normalized(self.root, ag)
            self.assertEqual(len(f_view.transcript.turns), len(expected_f))
            self.assertEqual(_turn_summary(f_view), expected_f)
            ad.absent_retry[nid_f] = False
            f_store = normalization.read_normalized(self.root, ag)
            self.assertEqual(len(f_store.transcript.turns), len(expected_f))
            self.assertEqual(_turn_summary(f_store), expected_f)

            # Source session S keeps its own original turn IDs untouched!
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_s})
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['x:1', 'x:2', 'x:3', 'x:4'])

            # Written-file-read watermark on a launch proven stopped (retry=True absence):
            # - W was read once from its own nonempty view (empty NormalizeIncrementalResult above) -> served after rebuild!
            # - W_synced_empty was synced via sync_session_slice(view=None) BEFORE its file existed (returning an empty
            #   NormalizeIncrementalResult(), as real Codex/Claude do when no file is installed yet) -> MUST still Retry!
            # - W_matched_bit was synced via sync_session_slice(view=None) with explicit written_matched=True -> served!
            # - W_unread was ONLY recorded via record_written_session and NEVER synced/read -> Retry!
            from multiverse.harnesses.types import SessionHandle
            nid_w_unread, nid_w_synced_empty, nid_w_matched_bit = str(uuid4()), str(uuid4()), str(uuid4())
            for w_id, w_row in (
                (nid_w_unread, 'wu_t1'),
                (nid_w_synced_empty, 'wse_t1'),
                (nid_w_matched_bit, 'wmb_t1'),
            ):
                normalized_store.record_written_session(
                    ag, source_harness='claude', source_native_id=nid_s, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=w_id,
                        files=(NormalizedFile(path=f'sessions/{w_id}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through=w_row,
                            rows=(WrittenRowLink(native_row=w_row, turn_index=0, entry_index=0, turn_ref=w_row),),
                            state={'w': 1},
                        ),
                    ),
                )
            # Background sync_session_slice(view=None) BEFORE file exists: adapter returns plain empty result (no proof!).
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w_synced_empty})
            sess_se = SessionHandle.from_records(read_json(ag / 'properties.json'), read_json(ag / 'runtime.json'), ag)
            ad.queue(nid_w_synced_empty, NormalizeIncrementalResult())
            normalized_store.sync_session_slice(self.root, ag, ad, sess_se, view=None)
            _, se_wm, _ = normalized_store._lookup_stored_session_state(ag, 'claude', nid_w_synced_empty)
            self.assertFalse(se_wm)
            # Background sync_session_slice(view=None) WITH explicit written_matched=True: positive proof!
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w_matched_bit})
            sess_mb = SessionHandle.from_records(read_json(ag / 'properties.json'), read_json(ag / 'runtime.json'), ag)
            ad.queue(nid_w_matched_bit, NormalizeIncrementalResult(written_matched=True))
            normalized_store.sync_session_slice(self.root, ag, ad, sess_mb, view=None)
            _, mb_wm, _ = normalized_store._lookup_stored_session_state(ag, 'claude', nid_w_matched_bit)
            self.assertTrue(mb_wm)

            # Mark launch proven stopped (terminal state + dead PID on this host) and force index.dat rebuild.
            rt_data = read_json(ag / 'runtime.json')
            write_json(ag / 'runtime.json', {**rt_data, 'state': 'stopped', 'runner_pid': 999999, 'child_pid': None})
            for idx_file in (ag / normalized_store.STORE_DIR).glob('**/index.dat'):
                idx_file.unlink()
            with patch('multiverse.runtime.normalization._launch_proven_dead', return_value=True):
                # W (verified nonempty view read) -> SERVED after rebuild!
                write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w})
                ad.absent_retry[nid_w] = True
                self.assertEqual(_turn_summary(normalization.read_normalized(self.root, ag)), expected_w)
                # W_matched_bit (explicit written_matched=True) -> SERVED after rebuild!
                write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w_matched_bit})
                ad.absent_retry[nid_w_matched_bit] = True
                self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag).transcript.turns], ['wmb_t1'])
                # W_synced_empty (empty background sync before file existed) -> refuses fallback (Unavailable, retry=False)!
                write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w_synced_empty})
                ad.absent_retry[nid_w_synced_empty] = True
                with self.assertRaises(transcripts.Unavailable) as se_err:
                    normalization.read_normalized(self.root, ag)
                self.assertFalse(se_err.exception.retry)
                # W_unread (never read or synced) -> refuses fallback (Unavailable, retry=False)!
                write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w_unread})
                ad.absent_retry[nid_w_unread] = True
                with self.assertRaises(transcripts.Unavailable) as wu_err:
                    normalization.read_normalized(self.root, ag)
                self.assertFalse(wu_err.exception.retry)

            # Rule 5 reverse-end check: when a merged secondary turn ended EARLIER than the opening turn,
            # the opening turn's own end counts (and the secondary turn's end and usage are dropped).
            ag_m, nid_ms = self._make_agent()
            nid_mw = str(uuid4())
            props_m = json.loads((ag_m / 'properties.json').read_text(encoding='utf-8'))
            ad_m = _WrittenTurnRefAdapter(self.work / 'native-home')
            ad_m.views[nid_ms] = (
                RowFact(position='0', ref='mp1', kind='user', label='prompt'),
                RowFact(position='1', ref='mc1', kind='user', label='command'),
            )
            ad_m.queue(nid_ms, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(
                        id='mp1', kind='prompt', source='person', source_harness='codex',
                        model='m-open', started_at='2026-12-13T00:10:00Z',
                        ended_at='2026-12-13T00:10:30Z', end_state='finished',
                        usage=nt.TokenUsage(input_tokens=12, output_tokens=3),
                    ),
                    NormalizedTurnMeta(
                        id='mc1', kind='command', source='person', source_harness='codex',
                        model='m-sub', started_at='2026-12-13T00:10:05Z',
                        ended_at='2026-12-13T00:10:10Z', end_state='error', end_reason='early',
                        usage=nt.TokenUsage(input_tokens=77, output_tokens=77),
                    ),
                ),
                rows=(
                    NormalizedRowRecord(native_row='mp1', turn_id='mp1', entries=(_prompt_entry('open', ref='mp1'),)),
                    NormalizedRowRecord(native_row='mc1', turn_id='mc1', entries=(nt.Entry(body=nt.UserCommand(name='help', model_saw=False), role='user', ref='mc1'),)),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_m):
                normalization.read_normalized(self.root, ag_m)
                normalized_store.record_written_session(
                    ag_m, source_harness='claude', source_native_id=nid_ms, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_mw,
                        files=(NormalizedFile(path=f'sessions/{nid_mw}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='wm_c1',
                            rows=(
                                WrittenRowLink(native_row='wm_p1', turn_index=0, entry_index=0, turn_ref='wm_p1'),
                                WrittenRowLink(native_row='wm_c1', turn_index=1, entry_index=0, turn_ref='wm_p1'),
                            ),
                            state={'w': 1},
                        ),
                    ),
                )
                write_json(ag_m / 'properties.json', {**props_m, 'native_session_id': nid_mw})
                ad_m.absent_retry[nid_mw] = False
                p_merged = normalization.read_normalized(self.root, ag_m)
                self.assertEqual(_turn_summary(p_merged), [(
                    'wm_p1', 'prompt', 'person', 'codex', 'm-open', None,
                    '2026-12-13T00:10:00Z', '2026-12-13T00:10:30Z', 'finished', None,
                    (89, 80, None, None, None), ('mp1', 'mc1'),
                )])

            # Rule 4 split-to-preamble check (claude-norm-skeleton real-session finding):
            # When a later part of a split source turn is 'preamble', it still starts at its opening entry's timestamp.
            ag_sp, nid_sp = self._make_agent()
            nid_spw = str(uuid4())
            props_sp = json.loads((ag_sp / 'properties.json').read_text(encoding='utf-8'))
            ad_sp = _WrittenTurnRefAdapter(self.work / 'native-home')
            ad_sp.views[nid_sp] = (
                RowFact(position='0', ref='sp_c', kind='user', label='command'),
                RowFact(position='1', ref='sp_n', kind='system', label='meta'),
            )
            ad_sp.queue(nid_sp, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(
                    id='sp_c', kind='command', source='person', source_harness='claude',
                    model='m-sp', started_at='2026-12-13T00:20:00Z',
                    ended_at='2026-12-13T00:20:05Z', end_state='finished',
                ),),
                rows=(
                    NormalizedRowRecord(native_row='sp_c', turn_id='sp_c', entries=(nt.Entry(body=nt.UserCommand(name='compact'), role='user', at='2026-12-13T00:20:00Z', ref='sp_c'),)),
                    NormalizedRowRecord(native_row='sp_n', turn_id='sp_c', entries=(nt.Entry(body=nt.Text(parts=(nt.TextPart(text='hook note'),)), role='harness', at='2026-12-13T00:20:02Z', ref='sp_n'),)),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_sp):
                normalization.read_normalized(self.root, ag_sp)
                normalized_store.record_written_session(
                    ag_sp, source_harness='claude', source_native_id=nid_sp, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_spw,
                        files=(NormalizedFile(path=f'sessions/{nid_spw}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='wsp_n',
                            rows=(
                                WrittenRowLink(native_row='wsp_c', turn_index=0, entry_index=0, turn_ref='wsp_c'),
                                WrittenRowLink(native_row='wsp_n', turn_index=0, entry_index=1, turn_ref='preamble'),
                            ),
                            state={'w': 1},
                        ),
                    ),
                )
                write_json(ag_sp / 'properties.json', {**props_sp, 'native_session_id': nid_spw})
                ad_sp.absent_retry[nid_spw] = False
                sp_store = normalization.read_normalized(self.root, ag_sp)
                self.assertEqual(
                    [(t.id, t.kind, t.started_at) for t in sp_store.transcript.turns],
                    [('wsp_c', 'command', '2026-12-13T00:20:00Z'), ('preamble', 'preamble', '2026-12-13T00:20:02Z')],
                )

            # Fix 1 (unlinked.patch): source entries the writer gives NO link (e.g. a screen-only command at the
            # very start and another after turn 1) stay stored on the first/preceding written row under that row's
            # turn_ref in BOTH view-backed and store-only reads, with zero leaked source turn IDs.
            ag_ul, nid_ul = self._make_agent()
            nid_ulw = str(uuid4())
            props_ul = json.loads((ag_ul / 'properties.json').read_text(encoding='utf-8'))
            ad_ul = _WrittenTurnRefAdapter(self.work / 'native-home')
            ad_ul.views[nid_ul] = (
                RowFact(position='0', ref='ul_c0', kind='user', label='command'),
                RowFact(position='1', ref='ul_p1', kind='user', label='prompt'),
                RowFact(position='2', ref='ul_c1', kind='user', label='command'),
                RowFact(position='3', ref='ul_p2', kind='user', label='prompt'),
            )
            ad_ul.queue(nid_ul, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='ul_c0', kind='command', source='person', source_harness='codex'),
                    NormalizedTurnMeta(id='ul_p1', kind='prompt', source='person', source_harness='codex', model='m-ul1'),
                    NormalizedTurnMeta(id='ul_c1', kind='command', source='person', source_harness='codex'),
                    NormalizedTurnMeta(id='ul_p2', kind='prompt', source='person', source_harness='codex', model='m-ul2'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='ul_c0', turn_id='ul_c0', entries=(nt.Entry(body=nt.UserCommand(name='init', model_saw=False), role='user', ref='ul_c0'),)),
                    NormalizedRowRecord(native_row='ul_p1', turn_id='ul_p1', entries=(_prompt_entry('one', ref='ul_p1'),)),
                    NormalizedRowRecord(native_row='ul_c1', turn_id='ul_c1', entries=(nt.Entry(body=nt.UserCommand(name='mid', model_saw=False), role='user', ref='ul_c1'),)),
                    NormalizedRowRecord(native_row='ul_p2', turn_id='ul_p2', entries=(_prompt_entry('two', ref='ul_p2'),)),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_ul):
                normalization.read_normalized(self.root, ag_ul)
                # Writer writes ONLY ul_p1 (wul_1) and ul_p2 (wul_2), giving ul_c0 and ul_c1 no links.
                normalized_store.record_written_session(
                    ag_ul, source_harness='claude', source_native_id=nid_ul, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_ulw,
                        files=(NormalizedFile(path=f'sessions/{nid_ulw}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='wul_2',
                            rows=(
                                WrittenRowLink(native_row='wul_1', turn_index=1, entry_index=0, turn_ref='wul_1'),
                                WrittenRowLink(native_row='wul_2', turn_index=3, entry_index=0, turn_ref='wul_2'),
                            ),
                            state={'w': 1},
                        ),
                    ),
                )
                write_json(ag_ul / 'properties.json', {**props_ul, 'native_session_id': nid_ulw})
                ad_ul.views[nid_ulw] = (
                    RowFact(position='0', ref='wul_1', kind='user', label='prompt'),
                    RowFact(position='1', ref='wul_2', kind='user', label='prompt'),
                )
                ad_ul.queue(nid_ulw, NormalizeIncrementalResult())
                ul_view = normalization.read_normalized(self.root, ag_ul)
                expected_ul = [
                    ('wul_1', ('ul_c0', 'ul_p1', 'ul_c1')),
                    ('wul_2', ('ul_p2',)),
                ]
                self.assertEqual([(t.id, tuple(e.ref for e in t.entries)) for t in ul_view.transcript.turns], expected_ul)
                ad_ul.absent_retry[nid_ulw] = False
                ul_store = normalization.read_normalized(self.root, ag_ul)
                self.assertEqual([(t.id, tuple(e.ref for e in t.entries)) for t in ul_store.transcript.turns], expected_ul)

            # Transcripts rulings (1) & (2):
            # (1) A command turn at the start written under turn_ref='preamble' forces kind='preamble', source='harness'.
            # (2) Written turn entries order by written_ord (file order), then the session's own later rows, identically
            #     across view-backed, store-only, and fork reads (even when source order differed).
            ag_ord, nid_ord = self._make_agent()
            nid_ordw, nid_ordf = str(uuid4()), str(uuid4())
            props_ord = json.loads((ag_ord / 'properties.json').read_text(encoding='utf-8'))
            ad_ord = _WrittenTurnRefAdapter(self.work / 'native-home')
            ad_ord.views[nid_ord] = (
                RowFact(position='0', ref='oc0', kind='user', label='command'),
                RowFact(position='1', ref='op1', kind='user', label='prompt'),
                RowFact(position='2', ref='oc1', kind='assistant', label='reply'),
                RowFact(position='3', ref='or1', kind='assistant', label='reply'),
                RowFact(position='4', ref='oc2', kind='assistant', label='reply'),
                RowFact(position='5', ref='or2', kind='assistant', label='reply'),
            )
            ad_ord.queue(nid_ord, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='oc0', kind='command', source='person', source_harness='codex'),
                    NormalizedTurnMeta(id='op1', kind='prompt', source='person', source_harness='codex', model='m-ord'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='oc0', turn_id='oc0', entries=(nt.Entry(body=nt.UserCommand(name='status', model_saw=False), role='user', ref='oc0'),)),
                    NormalizedRowRecord(native_row='op1', turn_id='op1', entries=(_prompt_entry('go', ref='op1'),)),
                    NormalizedRowRecord(native_row='oc1', turn_id='op1', entries=(_text_entry('c1', ref='oc1'),)),
                    NormalizedRowRecord(native_row='or1', turn_id='op1', entries=(_text_entry('r1', ref='or1'),)),
                    NormalizedRowRecord(native_row='oc2', turn_id='op1', entries=(_text_entry('c2', ref='oc2'),)),
                    NormalizedRowRecord(native_row='or2', turn_id='op1', entries=(_text_entry('r2', ref='or2'),)),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_ord):
                normalization.read_normalized(self.root, ag_ord)
                # Writer puts oc0 under 'preamble' and groups calls (oc1, oc2) ahead of results (or1, or2).
                normalized_store.record_written_session(
                    ag_ord, source_harness='claude', source_native_id=nid_ord, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_ordw,
                        files=(NormalizedFile(path=f'sessions/{nid_ordw}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='wor2',
                            rows=(
                                WrittenRowLink(native_row='woc0', turn_index=0, entry_index=0, turn_ref='preamble'),
                                WrittenRowLink(native_row='wop1', turn_index=1, entry_index=0, turn_ref='wop1'),
                                WrittenRowLink(native_row='woc1', turn_index=1, entry_index=1, turn_ref='wop1'),
                                WrittenRowLink(native_row='woc2', turn_index=1, entry_index=3, turn_ref='wop1'),
                                WrittenRowLink(native_row='wor1', turn_index=1, entry_index=2, turn_ref='wop1'),
                                WrittenRowLink(native_row='wor2', turn_index=1, entry_index=4, turn_ref='wop1'),
                            ),
                            state={'w': 1},
                        ),
                    ),
                )
                write_json(ag_ord / 'properties.json', {**props_ord, 'native_session_id': nid_ordw})
                ord_facts = (
                    RowFact(position='0', ref='woc0', kind='system', label='meta'),
                    RowFact(position='1', ref='wop1', kind='user', label='prompt'),
                    RowFact(position='2', ref='woc1', kind='assistant', label='reply'),
                    RowFact(position='3', ref='woc2', kind='assistant', label='reply'),
                    RowFact(position='4', ref='wor1', kind='assistant', label='reply'),
                    RowFact(position='5', ref='wor2', kind='assistant', label='reply'),
                    RowFact(position='6', ref='w_own_tail', kind='assistant', label='reply'),
                )
                ad_ord.views[nid_ordw] = ord_facts
                ad_ord.queue(nid_ordw, NormalizeIncrementalResult(
                    rows=(NormalizedRowRecord(native_row='w_own_tail', turn_id='wop1', entries=(_text_entry('tail', ref='w_own_tail'),)),),
                    state={'w': 2},
                ))
                expected_ord = [
                    ('preamble', 'preamble', 'harness', ('oc0',)),
                    ('wop1', 'prompt', 'person', ('op1', 'oc1', 'oc2', 'or1', 'or2', 'w_own_tail')),
                ]
                ord_view = normalization.read_normalized(self.root, ag_ord)
                self.assertEqual([(t.id, t.kind, t.source, tuple(e.ref for e in t.entries)) for t in ord_view.transcript.turns], expected_ord)
                ad_ord.absent_retry[nid_ordw] = False
                ord_store = normalization.read_normalized(self.root, ag_ord)
                self.assertEqual([(t.id, t.kind, t.source, tuple(e.ref for e in t.entries)) for t in ord_store.transcript.turns], expected_ord)
                # Fork of W keeps identical file entry order and preamble kind/source too!
                write_json(ag_ord / 'properties.json', {**props_ord, 'native_session_id': nid_ordf})
                ad_ord.views[nid_ordf] = ord_facts
                ad_ord.queue(nid_ordf, NormalizeIncrementalResult(
                    matched_rows=tuple(f.ref for f in ord_facts),
                    matched_row_turns={
                        'woc0': 'preamble',
                        **{f.ref: 'wop1' for f in ord_facts[1:]},
                    },
                    state={'f': 1},
                ))
                normalization.read_normalized(self.root, ag_ord)
                ad_ord.absent_retry[nid_ordf] = False
                ord_fork_store = normalization.read_normalized(self.root, ag_ord)
                self.assertEqual([(t.id, t.kind, t.source, tuple(e.ref for e in t.entries)) for t in ord_fork_store.transcript.turns], expected_ord)

            # Lifecycle merged-usage rewind check: two source turns with caused usage 10 (at r1) and 20 (at r2)
            # merged into one target turn -> 30 with both replies, 10 after cutting/tipping at r1, and None before both.
            ag_cu, nid_cu = self._make_agent()
            nid_cuw = str(uuid4())
            props_cu = json.loads((ag_cu / 'properties.json').read_text(encoding='utf-8'))
            ad_cu = _WrittenTurnRefAdapter(self.work / 'native-home')
            ad_cu.views[nid_cu] = (
                RowFact(position='0', ref='cu_p1', kind='user', label='prompt'),
                RowFact(position='1', ref='cu_r1', kind='assistant', label='reply'),
                RowFact(position='2', ref='cu_p2', kind='user', label='prompt'),
                RowFact(position='3', ref='cu_r2', kind='assistant', label='reply'),
            )
            ad_cu.queue(nid_cu, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='cu_p1', kind='prompt', source='person', source_harness='codex'),
                    NormalizedTurnMeta(id='cu_p1', usage=nt.TokenUsage(input_tokens=10), caused_by_row='cu_r1'),
                    NormalizedTurnMeta(id='cu_p2', kind='prompt', source='person', source_harness='codex'),
                    NormalizedTurnMeta(id='cu_p2', usage=nt.TokenUsage(input_tokens=20), caused_by_row='cu_r2'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='cu_p1', turn_id='cu_p1', entries=(_prompt_entry('one', ref='cu_p1'),)),
                    NormalizedRowRecord(native_row='cu_r1', turn_id='cu_p1', entries=(_text_entry('a1', ref='cu_r1'),)),
                    NormalizedRowRecord(native_row='cu_p2', turn_id='cu_p2', entries=(_prompt_entry('two', ref='cu_p2'),)),
                    NormalizedRowRecord(native_row='cu_r2', turn_id='cu_p2', entries=(_text_entry('a2', ref='cu_r2'),)),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_cu):
                normalization.read_normalized(self.root, ag_cu)
                normalized_store.record_written_session(
                    ag_cu, source_harness='claude', source_native_id=nid_cu, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_cuw,
                        files=(NormalizedFile(path=f'sessions/{nid_cuw}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='wcu_r2',
                            rows=(
                                WrittenRowLink(native_row='wcu_p1', turn_index=0, entry_index=0, turn_ref='wcu_1'),
                                WrittenRowLink(native_row='wcu_r1', turn_index=0, entry_index=1, turn_ref='wcu_1'),
                                WrittenRowLink(native_row='wcu_p2', turn_index=1, entry_index=0, turn_ref='wcu_1'),
                                WrittenRowLink(native_row='wcu_r2', turn_index=1, entry_index=1, turn_ref='wcu_1'),
                            ),
                            state={'w': 1},
                        ),
                    ),
                )
                write_json(ag_cu / 'properties.json', {**props_cu, 'native_session_id': nid_cuw})
                ad_cu.absent_retry[nid_cuw] = False
                # At end (both replies): 30
                cu_full = normalization.read_normalized(self.root, ag_cu)
                self.assertEqual(cu_full.transcript.turns[0].usage, nt.TokenUsage(input_tokens=30))
                # Tip at first reply (wcu_r1): 10; tip before both replies (wcu_p1): None
                self.assertEqual(
                    normalization.read_normalized(self.root, ag_cu, tip='wcu_r1').transcript.turns[0].usage,
                    nt.TokenUsage(input_tokens=10),
                )
                self.assertIsNone(normalization.read_normalized(self.root, ag_cu, tip='wcu_p1').transcript.turns[0].usage)
                # Non-prefix off_rows removal of ONLY first reply (wcu_r1), preserving wcu_r2 -> 20 (both view & store)!
                cu_full_facts = (
                    RowFact(position='0', ref='wcu_p1', kind='user', label='prompt'),
                    RowFact(position='1', ref='wcu_r1', kind='assistant', label='reply'),
                    RowFact(position='2', ref='wcu_p2', kind='user', label='prompt'),
                    RowFact(position='3', ref='wcu_r2', kind='assistant', label='reply'),
                )
                ad_cu.absent_retry.pop(nid_cuw, None)
                ad_cu.views[nid_cuw] = cu_full_facts
                ad_cu.histories[nid_cuw] = (0, 2, 3)  # view history omits wcu_r1 while keeping wcu_r2
                ad_cu.queue(nid_cuw, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(off_rows=('wcu_r1',)),),
                    state={'w': 2},
                ))
                self.assertEqual(
                    normalization.read_normalized(self.root, ag_cu).transcript.turns[0].usage,
                    nt.TokenUsage(input_tokens=20),
                )
                ad_cu.absent_retry[nid_cuw] = False
                self.assertEqual(
                    normalization.read_normalized(self.root, ag_cu).transcript.turns[0].usage,
                    nt.TokenUsage(input_tokens=20),
                )
                # Revival of wcu_r1 via on_rows -> back to 30; view-only omission without rewind -> still 20!
                ad_cu.absent_retry.pop(nid_cuw, None)
                ad_cu.histories[nid_cuw] = (0, 1, 2, 3)
                ad_cu.queue(nid_cuw, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(on_rows=('wcu_r1',)),),
                    state={'w': 3},
                ))
                self.assertEqual(
                    normalization.read_normalized(self.root, ag_cu).transcript.turns[0].usage,
                    nt.TokenUsage(input_tokens=30),
                )
                ad_cu.histories[nid_cuw] = (0, 2, 3)  # view history keeps only later cause wcu_r2
                self.assertEqual(
                    normalization.read_normalized(self.root, ag_cu).transcript.turns[0].usage,
                    nt.TokenUsage(input_tokens=20),
                )
                ad_cu.histories.pop(nid_cuw, None)
                # Actual cut rewind after first reply (wcu_r1): 10
                ad_cu.views[nid_cuw] = cu_full_facts[:2]
                ad_cu.queue(nid_cuw, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(source_native_id=nid_cuw, cut_after_row='wcu_r1', cut_by_row='cut-1'),),
                    state={'w': 4},
                ))
                self.assertEqual(
                    normalization.read_normalized(self.root, ag_cu).transcript.turns[0].usage,
                    nt.TokenUsage(input_tokens=10),
                )
                # Deeper cut rewind before both replies (wcu_p1): None (0 contributions)
                ad_cu.views[nid_cuw] = cu_full_facts[:1]
                ad_cu.queue(nid_cuw, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(source_native_id=nid_cuw, cut_after_row='wcu_p1', cut_by_row='cut-0'),),
                    state={'w': 5},
                ))
                self.assertIsNone(normalization.read_normalized(self.root, ag_cu).transcript.turns[0].usage)

            # Exhaustive subset check for merged turn of 3 source turns (10, 20, 40):
            # every subset of causing rows removed/revived via off_rows/on_rows AND via view history reports exact sum.
            ag_u3, nid_u3 = self._make_agent()
            nid_u3w = str(uuid4())
            props_u3 = json.loads((ag_u3 / 'properties.json').read_text(encoding='utf-8'))
            ad_u3 = _WrittenTurnRefAdapter(self.work / 'native-home')
            u3_specs = (('u3_p1', 'u3_r1', 'wu3_p1', 'wu3_r1', 10), ('u3_p2', 'u3_r2', 'wu3_p2', 'wu3_r2', 20), ('u3_p3', 'u3_r3', 'wu3_p3', 'wu3_r3', 40))
            ad_u3.views[nid_u3] = tuple(
                RowFact(position=str(i), ref=ref, kind=('user' if i % 2 == 0 else 'assistant'), label=('prompt' if i % 2 == 0 else 'reply'))
                for i, ref in enumerate(r for sp in u3_specs for r in (sp[0], sp[1]))
            )
            ad_u3.queue(nid_u3, NormalizeIncrementalResult(
                turns=tuple(
                    tm
                    for p, r, _, _, tok in u3_specs
                    for tm in (
                        NormalizedTurnMeta(id=p, kind='prompt', source='person', source_harness='codex'),
                        NormalizedTurnMeta(id=p, usage=nt.TokenUsage(input_tokens=tok), caused_by_row=r),
                    )
                ),
                rows=tuple(
                    rr
                    for p, r, _, _, _ in u3_specs
                    for rr in (
                        NormalizedRowRecord(native_row=p, turn_id=p, entries=(_prompt_entry(p, ref=p),)),
                        NormalizedRowRecord(native_row=r, turn_id=p, entries=(_text_entry(r, ref=r),)),
                    )
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_u3):
                normalization.read_normalized(self.root, ag_u3)
                normalized_store.record_written_session(
                    ag_u3, source_harness='claude', source_native_id=nid_u3, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_u3w,
                        files=(NormalizedFile(path=f'sessions/{nid_u3w}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='wu3_r3',
                            rows=tuple(
                                WrittenRowLink(native_row=wrow, turn_index=t_i, entry_index=e_i, turn_ref='wu3_1')
                                for t_i, (_, _, wp, wr, _) in enumerate(u3_specs)
                                for e_i, wrow in enumerate((wp, wr))
                            ),
                            state={'w': 1},
                        ),
                    ),
                )
                write_json(ag_u3 / 'properties.json', {**props_u3, 'native_session_id': nid_u3w})
                u3_facts = tuple(
                    RowFact(position=str(i), ref=ref, kind=('user' if i % 2 == 0 else 'assistant'), label=('prompt' if i % 2 == 0 else 'reply'))
                    for i, ref in enumerate(r for sp in u3_specs for r in (sp[2], sp[3]))
                )
                ad_u3.views[nid_u3w] = u3_facts
                # 1. Check all 2^3 = 8 subsets via view history alone (no rewinds stored):
                for mask in range(8):
                    keep_hist = tuple(
                        idx
                        for t_i in range(3)
                        for idx in ((2 * t_i, 2 * t_i + 1) if (mask & (1 << t_i)) else (2 * t_i,))
                    )
                    ad_u3.histories[nid_u3w] = keep_hist
                    want_tok = sum(u3_specs[t_i][4] for t_i in range(3) if (mask & (1 << t_i)))
                    got_u = normalization.read_normalized(self.root, ag_u3).transcript.turns[0].usage
                    self.assertEqual(got_u, nt.TokenUsage(input_tokens=want_tok) if want_tok else None, msg=('view', mask))
                ad_u3.histories.pop(nid_u3w, None)
                # 2. Check all 8 subsets via off_rows / on_rows rewinds (both view-backed and store-only):
                cur_on = {0, 1, 2}
                st_n = 1
                for mask in (0, 1, 2, 4, 3, 5, 6, 7):
                    target_on = {t_i for t_i in range(3) if (mask & (1 << t_i))}
                    turn_off = tuple(u3_specs[t_i][3] for t_i in sorted(cur_on - target_on))
                    turn_on = tuple(u3_specs[t_i][3] for t_i in sorted(target_on - cur_on))
                    st_n += 1
                    ad_u3.absent_retry.pop(nid_u3w, None)
                    ad_u3.histories[nid_u3w] = tuple(
                        idx
                        for t_i in range(3)
                        for idx in ((2 * t_i, 2 * t_i + 1) if t_i in target_on else (2 * t_i,))
                    )
                    ad_u3.queue(nid_u3w, NormalizeIncrementalResult(
                        rewinds=(NormalizedRewind(off_rows=turn_off, on_rows=turn_on),),
                        state={'w': st_n},
                    ))
                    want_tok = sum(u3_specs[t_i][4] for t_i in target_on)
                    want_u = nt.TokenUsage(input_tokens=want_tok) if want_tok else None
                    self.assertEqual(normalization.read_normalized(self.root, ag_u3).transcript.turns[0].usage, want_u, msg=('rw-view', mask))
                    ad_u3.absent_retry[nid_u3w] = False
                    self.assertEqual(normalization.read_normalized(self.root, ag_u3).transcript.turns[0].usage, want_u, msg=('rw-store', mask))
                    cur_on = target_on

            # cause-twice.patch part 1: a turn finished by the next turn's prompt row keeps that cross-turn
            # cause so reading with the first turn's prompt as tip reports end_state=None.
            ag_ct, nid_ct = self._make_agent()
            nid_ctw = str(uuid4())
            props_ct = json.loads((ag_ct / 'properties.json').read_text(encoding='utf-8'))
            ad_ct = _WrittenTurnRefAdapter(self.work / 'native-home')
            ad_ct.views[nid_ct] = (
                RowFact(position='0', ref='ct_p1', kind='user', label='prompt'),
                RowFact(position='1', ref='ct_r1', kind='assistant', label='reply'),
                RowFact(position='2', ref='ct_p2', kind='user', label='prompt'),
            )
            ad_ct.queue(nid_ct, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='ct_p1', kind='prompt', source='person', source_harness='claude'),
                    NormalizedTurnMeta(id='ct_p1', end_state='finished', caused_by_row='ct_p2'),
                    NormalizedTurnMeta(id='ct_p2', kind='prompt', source='person', source_harness='claude'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='ct_p1', turn_id='ct_p1', entries=(_prompt_entry('first', ref='ct_p1'),)),
                    NormalizedRowRecord(native_row='ct_r1', turn_id='ct_p1', entries=(_text_entry('ans', ref='ct_r1'),)),
                    NormalizedRowRecord(native_row='ct_p2', turn_id='ct_p2', entries=(_prompt_entry('second', ref='ct_p2'),)),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_ct):
                normalization.read_normalized(self.root, ag_ct)
                normalized_store.record_written_session(
                    ag_ct, source_harness='claude', source_native_id=nid_ct, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_ctw,
                        files=(NormalizedFile(path=f'sessions/{nid_ctw}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='wct_p2',
                            rows=(
                                WrittenRowLink(native_row='wct_p1', turn_index=0, entry_index=0, turn_ref='wct_p1'),
                                WrittenRowLink(native_row='wct_r1', turn_index=0, entry_index=1, turn_ref='wct_p1'),
                                WrittenRowLink(native_row='wct_p2', turn_index=1, entry_index=0, turn_ref='wct_p2'),
                            ),
                            state={'w': 1},
                        ),
                    ),
                )
                write_json(ag_ct / 'properties.json', {**props_ct, 'native_session_id': nid_ctw})
                ad_ct.absent_retry[nid_ctw] = False
                ct_full = normalization.read_normalized(self.root, ag_ct)
                self.assertEqual(ct_full.transcript.turns[0].end_state, 'finished')
                ct_tip = normalization.read_normalized(self.root, ag_ct, tip='wct_p1')
                self.assertIsNone(ct_tip.transcript.turns[0].end_state)

            # cause-twice.patch part 2: when a fork matches a shared zero-entry row (e.g. a ! command's caveat row)
            # and both copies later emit the row's entry on that same shared row, the fork returns the entry once.
            ag_dup, nid_da = self._make_agent()
            nid_db = str(uuid4())
            props_dup = json.loads((ag_dup / 'properties.json').read_text(encoding='utf-8'))
            ad_dup = FakeIncrementalAdapter(self.work / 'native-home')
            ad_dup.queue(nid_da, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='r_cav', kind='command', source='person'),),
                rows=(NormalizedRowRecord(native_row='r_cav', turn_id='r_cav', entries=()),),
                state={'a': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad_dup):
                normalization.read_normalized(self.root, ag_dup)
                # Fork B matches r_cav while it still has no entries (creating an alias B:r_cav -> A:r_cav).
                write_json(ag_dup / 'properties.json', {**props_dup, 'native_session_id': nid_db})
                ad_dup.queue(nid_db, NormalizeIncrementalResult(matched_rows=('r_cav',), matched_row_turns={'r_cav': 'r_cav'}, state={'b': 1}))
                normalization.read_normalized(self.root, ag_dup)
                # B emits the command's entry onto r_cav first (while A still has no entries on r_cav),
                # then A also emits the entry onto r_cav (same row_seq, part_index=0, different seq).
                shell_e = nt.Entry(body=nt.UserShell(command='ls'), role='user', ref='r_cav')
                ad_dup.queue(nid_db, NormalizeIncrementalResult(
                    rows=(NormalizedRowRecord(native_row='r_cav', turn_id='r_cav', entries=(shell_e,)),),
                    state={'b': 2},
                ))
                normalization.read_normalized(self.root, ag_dup)
                write_json(ag_dup / 'properties.json', {**props_dup, 'native_session_id': nid_da})
                ad_dup.queue(nid_da, NormalizeIncrementalResult(
                    rows=(NormalizedRowRecord(native_row='r_cav', turn_id='r_cav', entries=(shell_e,)),),
                    state={'a': 2},
                ))
                normalization.read_normalized(self.root, ag_dup)
                write_json(ag_dup / 'properties.json', {**props_dup, 'native_session_id': nid_db})
                p_dup_b = normalization.read_normalized(self.root, ag_dup)
                self.assertEqual([e.ref for t in p_dup_b.transcript.turns for e in t.entries], ['r_cav'])

    def test_with_unwritten_entries_keeps_multipart_written_row_part_index_unshifted(self):
        """Attaching an unwritten entry to a multi-part written row must not shift link_order / by_part for later written parts on that row."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _MultiPartWrittenAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))), context_from=0,
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        ag, nid_src = self._make_agent()
        nid_w = str(uuid4())
        props = read_json(ag / 'properties.json')
        ad = _MultiPartWrittenAdapter(self.work / 'native-home')
        think_e = nt.Entry(body=nt.Thinking(text='sealed'), role='assistant', ref='src_th')
        call_e = nt.Entry(body=nt.ToolCall(call_id='tc1', arguments=nt.ShellArgs(command='id'), unanswered=True), role='assistant', ref='src_tc')
        res_e = nt.Entry(body=nt.ToolResult(call_id='tc1', tool='shell', content=(nt.TextPart(text='uid'),), detail=nt.ShellDetail(state='completed', exit_code=0)), role='harness', ref='step_res')
        ad.views[nid_src] = (
            RowFact(position='0', ref='src_p', kind='user', label='prompt'),
            RowFact(position='1', ref='src_tx', kind='assistant', label='reply'),
            RowFact(position='2', ref='src_th', kind='assistant', label='thinking'),
            RowFact(position='3', ref='src_tc', kind='assistant', label='tool_call'),
        )
        ad.queue(nid_src, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='src_p', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='src_p', turn_id='src_p', entries=(_prompt_entry('go', ref='src_p'),)),
                NormalizedRowRecord(native_row='src_tx', turn_id='src_p', entries=(_text_entry('hi', ref='src_tx'),)),
                NormalizedRowRecord(native_row='src_th', turn_id='src_p', entries=(think_e,)),
                NormalizedRowRecord(native_row='src_tc', turn_id='src_p', entries=(call_e,)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            # Writer writes Text (part 0) and ToolCall (part 1) on the SAME multi-part row 'step-1', leaving Thinking unwritten.
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_src, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w,
                    files=(NormalizedFile(path=f'sessions/{nid_w}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='step-1',
                        rows=(
                            WrittenRowLink(native_row='step-0', turn_index=0, entry_index=0, turn_ref='step-0', turn_kind='prompt'),
                            WrittenRowLink(native_row='step-1', turn_index=0, entry_index=1, turn_ref='step-0', turn_kind='prompt'),
                            WrittenRowLink(native_row='step-1', turn_index=0, entry_index=3, turn_ref='step-0', turn_kind='prompt'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w})
            ad.views[nid_w] = (
                RowFact(position='0', ref='step-0', kind='user', label='prompt'),
                RowFact(position='1', ref='step-1', kind='assistant', label='reply'),
                RowFact(position='2', ref='step-2', kind='tool', label='tool_result'),
            )
            # New tool result answers part_index=1 (ToolCall) on 'step-1'!
            call_e_ans = nt.Entry(body=nt.ToolCall(call_id='tc1', arguments=nt.ShellArgs(command='id'), unanswered=False), role='assistant', ref='src_tc')
            ad.queue(nid_w, NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='step-2', turn_id='step-0', entries=(res_e,)),),
                updates=(NormalizedEntryUpdate(native_row='step-1', part_index=1, entry=call_e_ans, caused_by_row='step-2'),),
                state={'w': 2},
            ))
            w_view = normalization.read_normalized(self.root, ag)
            w_entries = w_view.transcript.turns[0].entries
            self.assertEqual([e.ref for e in w_entries], ['src_p', 'src_tx', 'src_th', 'src_tc', 'step_res'])
            self.assertFalse(next(e for e in w_entries if e.kind == 'tool_call').body.unanswered)
            ad.absent.add(nid_w)
            w_store = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.ref for e in w_store.transcript.turns[0].entries], ['src_p', 'src_tx', 'src_th', 'src_tc', 'step_res'])
            self.assertFalse(next(e for e in w_store.transcript.turns[0].entries if e.kind == 'tool_call').body.unanswered)

    def test_written_unwritten_linear_mixed_merge_split_end_and_nonblocking_watermark(self):
        """_with_unwritten_entries stays linear on large gaps, a written turn merging a source turn with the first part of a split turn finishes on the next part's opening row without ended_at, and _record_written_native_read never stalls or fails a ready page."""
        import errno
        import fcntl
        import time
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        # 1. _with_unwritten_entries: exact placement for pre-first, mid-turn, and multi-gap missing entries,
        #    plus a 20,000-entry / 5,001-missing check confirming linear time (quadratic takes > 6 s vs ~0.02 s).
        n_turns = 5000
        active_turns = [(f't{t}', [None, None, None, None]) for t in range(n_turns)]
        # Link entries 0, 1, 3 of every turn (except turn 0 entry 0 is also missing -> falls behind first link).
        orig_links = [
            WrittenRowLink(native_row=f'r-{t}-{e}', turn_index=t, entry_index=e, turn_ref=f'wt-{t}')
            for t in range(n_turns)
            for e in (0, 1, 3)
            if not (t == 0 and e == 0)
        ]
        boundary_big = NormalizedWriteBoundary(through=f'r-{n_turns - 1}-3', rows=tuple(orig_links), state={'k': 1})
        t0 = time.process_time()
        filled = normalized_store._with_unwritten_entries(boundary_big, active_turns)
        elapsed = time.process_time() - t0
        self.assertLess(elapsed, 2.0)
        self.assertEqual(len(filled.rows), n_turns * 4)
        # Missing (0, 0) attaches behind the first turn_ref link (r-0-1); missing (t, 2) attaches behind r-t-1.
        self.assertEqual((filled.rows[0].native_row, filled.rows[0].turn_index, filled.rows[0].entry_index), ('r-0-1', 0, 1))
        self.assertEqual((filled.rows[1].native_row, filled.rows[1].turn_index, filled.rows[1].entry_index), ('r-0-1', 0, 0))
        self.assertEqual((filled.rows[2].native_row, filled.rows[2].turn_index, filled.rows[2].entry_index), ('r-0-1', 0, 2))
        self.assertEqual((filled.rows[3].native_row, filled.rows[3].turn_index, filled.rows[3].entry_index), ('r-0-3', 0, 3))
        self.assertEqual(
            (filled.rows[-2].native_row, filled.rows[-2].turn_index, filled.rows[-2].entry_index),
            (f'r-{n_turns - 1}-1', n_turns - 1, 2),
        )

        # 2. Mixed merge + split end state: T1 (a1), T2 (a2, a3, a3b with ended_at), T3 (a4) written as
        #    wb1 = [b1=a1, b2=a2], wb3 = [b3=a3, b3b=a3b], wb4 = [b4=a4].
        #    wb1 must finish via b3 (opening row of wb3) with ended_at=None, NOT T2's ended_at.
        class _ViewAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))), context_from=0,
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        ag, nid_s = self._make_agent()
        nid_w = str(uuid4())
        props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
        ad = _ViewAdapter(self.work / 'native-home')
        ad.views[nid_s] = (
            RowFact(position='0', ref='a1', kind='user', label='prompt'),
            RowFact(position='1', ref='a2', kind='user', label='prompt'),
            RowFact(position='2', ref='a3', kind='assistant', label='reply'),
            RowFact(position='3', ref='a3b', kind='assistant', label='reply'),
            RowFact(position='4', ref='a4', kind='user', label='prompt'),
        )
        ad.queue(nid_s, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='a1', kind='prompt', source='person', source_harness='codex',
                                   started_at='2026-12-13T00:01:00Z', ended_at='2026-12-13T00:01:05Z', end_state='finished'),
                NormalizedTurnMeta(id='a2', kind='prompt', source='person', source_harness='codex',
                                   started_at='2026-12-13T00:02:00Z'),
                NormalizedTurnMeta(id='a2', ended_at='2026-12-13T00:02:10Z', end_state='finished', caused_by_row='a3b'),
                NormalizedTurnMeta(id='a4', kind='prompt', source='person', source_harness='codex',
                                   started_at='2026-12-13T00:03:00Z'),
            ),
            rows=(
                NormalizedRowRecord(native_row='a1', turn_id='a1', entries=(_prompt_entry('one', ref='a1'),)),
                NormalizedRowRecord(native_row='a2', turn_id='a2', entries=(_prompt_entry('two', ref='a2'),)),
                NormalizedRowRecord(native_row='a3', turn_id='a2', entries=(_text_entry('part2', ref='a3'),)),
                NormalizedRowRecord(native_row='a3b', turn_id='a2', entries=(_text_entry('part2-end', ref='a3b'),)),
                NormalizedRowRecord(native_row='a4', turn_id='a4', entries=(_prompt_entry('three', ref='a4'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_s, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w,
                    files=(NormalizedFile(path=f'sessions/{nid_w}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='b4',
                        rows=(
                            WrittenRowLink(native_row='b1', turn_index=0, entry_index=0, turn_ref='b1'),
                            WrittenRowLink(native_row='b2', turn_index=1, entry_index=0, turn_ref='b1'),
                            WrittenRowLink(native_row='b3', turn_index=1, entry_index=1, turn_ref='b3'),
                            WrittenRowLink(native_row='b3b', turn_index=1, entry_index=2, turn_ref='b3'),
                            WrittenRowLink(native_row='b4', turn_index=2, entry_index=0, turn_ref='b4'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w})
            ad.absent.add(nid_w)
            p_full = normalization.read_normalized(self.root, ag)
            by_id = {t.id: t for t in p_full.transcript.turns}
            self.assertEqual(by_id['b1'].end_state, 'finished')
            self.assertIsNone(by_id['b1'].ended_at)
            self.assertEqual(by_id['b3'].end_state, 'finished')
            self.assertEqual(by_id['b3'].ended_at, '2026-12-13T00:02:10Z')
            # Before b3 opens (tip='b2'): b1 is not finished yet.
            p_before_b3 = normalization.read_normalized(self.root, ag, tip='b2')
            self.assertIsNone(p_before_b3.transcript.turns[0].end_state)
            # At tip='b3' (T2's last row b3b cut, but next part b3 has begun): b1 is finished without ended_at.
            p_at_b3 = normalization.read_normalized(self.root, ag, tip='b3')
            by_id_b3 = {t.id: t for t in p_at_b3.transcript.turns}
            self.assertEqual(by_id_b3['b1'].end_state, 'finished')
            self.assertIsNone(by_id_b3['b1'].ended_at)
            self.assertIsNone(by_id_b3['b3'].end_state)

            # 3. _record_written_native_read: never blocks on a busy store lock and never fails a ready page on OSError.
            ad.absent.discard(nid_w)
            ad.views[nid_w] = (
                RowFact(position='0', ref='b1', kind='user', label='prompt'),
                RowFact(position='1', ref='b2', kind='assistant', label='reply'),
                RowFact(position='2', ref='b3', kind='user', label='prompt'),
                RowFact(position='3', ref='b3b', kind='assistant', label='reply'),
                RowFact(position='4', ref='b4', kind='user', label='prompt'),
            )
            # 3a. Store becomes busy right after _read_view_backed builds the page:
            #     _record_written_native_read must use blocking=False on .store.lock and watermark stays False.
            lock_fd_box: list[int] = []
            post_rvb_blockings: list[bool] = []
            orig_rvb = normalized_store._read_view_backed
            orig_store_lock = normalized_store._store_lock

            def _rvb_and_lock(*args, **kwargs):
                res = orig_rvb(*args, **kwargs)
                if not lock_fd_box:
                    lfd = os.open(ag / normalized_store.STORE_DIR / '.store.lock', os.O_RDWR | os.O_CREAT, 0o600)
                    fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_fd_box.append(lfd)
                return res

            def _spy_store_lock(*args, **kwargs):
                if lock_fd_box:
                    post_rvb_blockings.append(kwargs.get('blocking', True))
                return orig_store_lock(*args, **kwargs)

            with patch.object(normalized_store, '_read_view_backed', side_effect=_rvb_and_lock), \
                 patch.object(normalized_store, '_store_lock', side_effect=_spy_store_lock):
                try:
                    t_lock = time.monotonic()
                    p_busy = normalization.read_normalized(self.root, ag)
                    self.assertLess(time.monotonic() - t_lock, 5.0)
                    self.assertEqual([t.id for t in p_busy.transcript.turns], ['b1', 'b3', 'b4'])
                finally:
                    for lfd in lock_fd_box:
                        fcntl.flock(lfd, fcntl.LOCK_UN)
                        os.close(lfd)
            self.assertEqual(post_rvb_blockings, [False])
            _, wm_busy, _ = normalized_store._lookup_stored_session_state(ag, 'claude', nid_w)
            self.assertFalse(wm_busy)
            # 3b. Simulate full-disk OSError inside _record_written_native_read: page still returns, watermark stays False.
            with patch.object(
                normalized_store, '_record_written_native_read',
                side_effect=OSError(errno.ENOSPC, 'No space left on device'),
            ):
                p_enospc = normalization.read_normalized(self.root, ag)
                self.assertEqual([t.id for t in p_enospc.transcript.turns], ['b1', 'b3', 'b4'])
                _, wm_enospc, _ = normalized_store._lookup_stored_session_state(ag, 'claude', nid_w)
                self.assertFalse(wm_enospc)
            # 3c. Next clean read succeeds and stamps the watermark.
            p_ok = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.id for t in p_ok.transcript.turns], ['b1', 'b3', 'b4'])
            _, wm_ok, _ = normalized_store._lookup_stored_session_state(ag, 'claude', nid_w)
            self.assertTrue(wm_ok)

    def test_written_turn_kind_for_empty_and_entry_turns_with_and_without_file(self):
        """WrittenRowLink.turn_kind sets every written turn's kind at write time (empty kept-compaction turns and entry-bearing turns alike, overriding source kind and surviving tipped-first-read deletion and index rebuild without file readback)."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _ViewAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.context_from: dict[str, int] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                if tip is not None:
                    cut = next((i + 1 for i, f in enumerate(facts) if f.ref == tip), len(facts))
                    hist = tuple(range(cut))
                else:
                    hist = tuple(range(len(facts)))
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=hist, context_from=self.context_from.get(session.native_id, 0),
                    tip=facts[hist[-1]].ref if hist else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        def _sig(page):
            return [
                (t.id, t.kind, t.source, t.source_harness, t.started_at, tuple(e.ref for e in t.entries))
                for t in page.transcript.turns
            ]

        # 1. Antigravity kept-shell empty turn (turn_kind='prompt' and omitted fallback -> 'prompt').
        for given_kind in ('prompt', None):
            ag, nid_s = self._make_agent()
            nid_w = str(uuid4())
            props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
            ad = _ViewAdapter(self.work / 'native-home')
            kept_msg = nt.Entry(body=nt.UserShell(command='ls'), role='user', at='2026-12-12T00:00:04.000Z', ref='k1')
            comp_e = nt.Entry(
                body=nt.Compaction(summary='Earlier', kept=(kept_msg,)),
                role='harness', at='2026-12-12T00:00:02.000Z', ref='c1',
            )
            ad.views[nid_s] = (
                RowFact(position='0', ref='p1', kind='user', label='prompt'),
                RowFact(position='1', ref='c1', kind='system', label='compaction'),
            )
            ad.queue(nid_s, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person', source_harness='claude', started_at='2026-12-12T00:00:00.000Z'),),
                rows=(
                    NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('start', ref='p1'),)),
                    NormalizedRowRecord(native_row='c1', turn_id='p1', entries=(comp_e,)),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad):
                normalization.read_normalized(self.root, ag)
                normalized_store.record_written_session(
                    ag, source_harness='claude', source_native_id=nid_s, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_w,
                        files=(NormalizedFile(path=f'sessions/{nid_w}.jsonl', content=b'{}\n'),),
                        written=NormalizedWriteBoundary(
                            through='wcp_2',
                            rows=(
                                WrittenRowLink(native_row='wcp_0', turn_index=0, entry_index=0, turn_ref='wcp_0', turn_kind=given_kind),
                                WrittenRowLink(native_row='wcp_1', turn_index=0, entry_index=1, turn_ref='wcp_0', turn_kind=given_kind),
                                WrittenRowLink(native_row='wcp_2', turn_index=0, entry_index=1, kept_index=0, turn_ref='wcp_2', turn_kind=given_kind),
                            ),
                            state={'w': 1},
                        ),
                    ),
                )
                write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w})
                ad.views[nid_w] = (
                    RowFact(position='0', ref='wcp_0', kind='user', label='prompt', at='2026-12-12T00:00:00Z'),
                    RowFact(position='1', ref='wcp_1', kind='system', label='compaction', at='2026-12-12T00:00:02Z'),
                    RowFact(position='2', ref='wcp_2', kind='user', label='prompt', source='human', at='2026-12-12T00:00:04Z'),
                )
                p_view = normalization.read_normalized(self.root, ag)
                first_page = normalization.read_normalized(self.root, ag, limit=1)
                self.assertEqual([t.id for t in first_page.transcript.turns], ['wcp_0'])
                ad.absent.add(nid_w)
                p_store = normalization.read_normalized(self.root, ag)
                self.assertEqual(_sig(p_store), _sig(p_view), msg=given_kind)
                self.assertEqual(
                    _sig(p_store),
                    [
                        ('wcp_0', 'prompt', 'person', 'claude', '2026-12-12T00:00:00.000Z', ('p1', 'c1')),
                        ('wcp_2', 'prompt', 'person', 'claude', '2026-12-12T00:00:04.000Z', ()),
                    ],
                    msg=given_kind,
                )
                self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag, after=first_page.next).transcript.turns], ['wcp_2'])
                self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag, after='wcp_0').transcript.turns], ['wcp_2'])
                self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag, tip='wcp_1').transcript.turns], ['wcp_0'])

        # 2. Claude kept-command empty turn (turn_kind='command') + tipped-first-read before deletion + index rebuild:
        #    Even if the ONLY read while the file existed was tipped at the prompt before the kept command,
        #    store-only fallback after deleting the file and rebuilding index.dat STILL reports ['prompt', 'command'].
        ag_c, nid_cs = self._make_agent()
        nid_cw = str(uuid4())
        props_c = json.loads((ag_c / 'properties.json').read_text(encoding='utf-8'))
        ad_c = _ViewAdapter(self.work / 'native-home')
        kept_cmd = nt.Entry(
            body=nt.UserCommand(name='usage', args='', model_saw=True, output='usage result'),
            role='user', at='2026-12-12T00:00:04.000Z', ref='kc1',
        )
        comp_c = nt.Entry(
            body=nt.Compaction(summary='Earlier', kept=(kept_cmd,)),
            role='harness', at='2026-12-12T00:00:02.000Z', ref='cc1',
        )
        ad_c.views[nid_cs] = (
            RowFact(position='0', ref='cp1', kind='user', label='prompt'),
            RowFact(position='1', ref='cc1', kind='system', label='compaction'),
        )
        ad_c.queue(nid_cs, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='cp1', kind='prompt', source='person', source_harness='claude', started_at='2026-12-12T00:00:00.000Z'),),
            rows=(
                NormalizedRowRecord(native_row='cp1', turn_id='cp1', entries=(_prompt_entry('hi', ref='cp1'),)),
                NormalizedRowRecord(native_row='cc1', turn_id='cp1', entries=(comp_c,)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_c):
            normalization.read_normalized(self.root, ag_c)
            normalized_store.record_written_session(
                ag_c, source_harness='claude', source_native_id=nid_cs, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_cw,
                    files=(NormalizedFile(path=f'sessions/{nid_cw}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='wc_out',
                        rows=(
                            WrittenRowLink(native_row='wc_p0', turn_index=0, entry_index=0, turn_ref='wc_p0', turn_kind='prompt'),
                            WrittenRowLink(native_row='wc_c1', turn_index=0, entry_index=1, turn_ref='wc_p0', turn_kind='prompt'),
                            WrittenRowLink(native_row='wc_cmd', turn_index=0, entry_index=1, kept_index=0, turn_ref='wc_cmd', turn_kind='command'),
                            WrittenRowLink(native_row='wc_out', turn_index=0, entry_index=1, kept_index=0, turn_ref='wc_cmd', turn_kind='command'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            write_json(ag_c / 'properties.json', {**props_c, 'native_session_id': nid_cw})
            ad_c.views[nid_cw] = (
                RowFact(position='0', ref='wc_p0', kind='user', label='prompt', at='2026-12-12T00:00:00.000Z'),
                RowFact(position='1', ref='wc_c1', kind='system', label='compaction', at='2026-12-12T00:00:02.000Z'),
                RowFact(position='2', ref='wc_cmd', kind='user', label='command', at='2026-12-12T00:00:04.000Z'),
                RowFact(position='3', ref='wc_out', kind='user', label='command_output', at='2026-12-12T00:00:04.000Z'),
            )
            # Only read while file exists is tipped at wc_p0 (before wc_cmd) — never views wc_cmd!
            tipped = normalization.read_normalized(self.root, ag_c, tip='wc_p0')
            self.assertEqual([(t.id, t.kind) for t in tipped.transcript.turns], [('wc_p0', 'prompt')])
            # Delete native file and unlink index.dat; store-only read must still report ['prompt', 'command']!
            ad_c.absent.add(nid_cw)
            for idx_file in (ag_c / normalized_store.STORE_DIR).glob('**/index.dat'):
                idx_file.unlink()
            c_store = normalization.read_normalized(self.root, ag_c)
            self.assertEqual(
                _sig(c_store),
                [
                    ('wc_p0', 'prompt', 'person', 'claude', '2026-12-12T00:00:00.000Z', ('cp1', 'cc1')),
                    ('wc_cmd', 'command', 'person', 'claude', '2026-12-12T00:00:04.000Z', ()),
                ],
            )
            # Restore file and confirm full view-backed read matches store-only identically (including in_context=True).
            ad_c.absent.discard(nid_cw)
            c_view = normalization.read_normalized(self.root, ag_c)
            self.assertEqual(_sig(c_view), _sig(c_store))
            self.assertEqual([t.in_context for t in c_view.transcript.turns], [True, True])
            self.assertEqual([t.in_context for t in c_store.transcript.turns], [True, True])
            # Written session continues with a new turn and a second compaction that drops wc_cmd out of context:
            # empty written turn wc_cmd must stay listed with kind='command' and in_context=False with the file,
            # after a clean-up that deletes its rows from the file, and without the file.
            comp_c2 = nt.Entry(
                body=nt.Compaction(trigger='harness', summary='later'),
                role='harness', at='2026-12-12T00:01:02.000Z', ref='wc_c2',
            )
            full_c2_facts = (
                *ad_c.views[nid_cw],
                RowFact(position='4', ref='wc_p2', kind='user', label='prompt', at='2026-12-12T00:01:00.000Z'),
                RowFact(position='5', ref='wc_c2', kind='system', label='compaction', at='2026-12-12T00:01:02.000Z'),
            )
            ad_c.views[nid_cw] = full_c2_facts
            ad_c.context_from[nid_cw] = 5
            ad_c.queue(nid_cw, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='wc_p2', kind='prompt', source='person', source_harness='claude', started_at='2026-12-12T00:01:00.000Z'),),
                rows=(
                    NormalizedRowRecord(native_row='wc_p2', turn_id='wc_p2', entries=(_prompt_entry('go on', ref='wc_p2'),)),
                    NormalizedRowRecord(native_row='wc_c2', turn_id='wc_p2', entries=(comp_c2,)),
                ),
                state={'w': 2},
            ))
            c2_view = normalization.read_normalized(self.root, ag_c)
            expected_c2 = [
                ('wc_p0', 'prompt', False),
                ('wc_cmd', 'command', False),
                ('wc_p2', 'prompt', True),
            ]
            self.assertEqual([(t.id, t.kind, t.in_context) for t in c2_view.transcript.turns], expected_c2)
            # Clean-up removes the written prefix (wc_p0, wc_c1, wc_cmd, wc_out) from the file.
            ad_c.views[nid_cw] = full_c2_facts[4:]
            ad_c.context_from[nid_cw] = 1
            c2_clean = normalization.read_normalized(self.root, ag_c)
            self.assertEqual([(t.id, t.kind, t.in_context) for t in c2_clean.transcript.turns], expected_c2)
            self.assertEqual(_sig(c2_clean), _sig(c2_view))
            # File deleted (store-only): same turns, kinds, and in_context=False on wc_cmd!
            ad_c.absent.add(nid_cw)
            c2_store = normalization.read_normalized(self.root, ag_c)
            self.assertEqual([(t.id, t.kind, t.in_context) for t in c2_store.transcript.turns], expected_c2)
            self.assertEqual(_sig(c2_store), _sig(c2_view))

        # 2b. Omitted turn_kind on a source-less written turn (older/unupdated writer):
        #     native view stays authoritative while the file exists (e.g. Claude 'command'), and
        #     the 'prompt' default applies only in store-only reads when the file is gone.
        ag_om, nid_oms = self._make_agent()
        nid_omw = str(uuid4())
        props_om = json.loads((ag_om / 'properties.json').read_text(encoding='utf-8'))
        ad_om = _ViewAdapter(self.work / 'native-home')
        ad_om.views[nid_oms] = (
            RowFact(position='0', ref='omp1', kind='user', label='prompt'),
            RowFact(position='1', ref='omc1', kind='system', label='compaction'),
        )
        ad_om.queue(nid_oms, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='omp1', kind='prompt', source='person', source_harness='claude', started_at='2026-12-12T00:00:00.000Z'),),
            rows=(
                NormalizedRowRecord(native_row='omp1', turn_id='omp1', entries=(_prompt_entry('hi', ref='omp1'),)),
                NormalizedRowRecord(native_row='omc1', turn_id='omp1', entries=(comp_c,)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_om):
            normalization.read_normalized(self.root, ag_om)
            normalized_store.record_written_session(
                ag_om, source_harness='claude', source_native_id=nid_oms, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_omw,
                    files=(NormalizedFile(path=f'sessions/{nid_omw}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='wom_cmd',
                        rows=(
                            WrittenRowLink(native_row='wom_p0', turn_index=0, entry_index=0, turn_ref='wom_p0'),
                            WrittenRowLink(native_row='wom_c1', turn_index=0, entry_index=1, turn_ref='wom_p0'),
                            WrittenRowLink(native_row='wom_cmd', turn_index=0, entry_index=1, kept_index=0, turn_ref='wom_cmd'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            write_json(ag_om / 'properties.json', {**props_om, 'native_session_id': nid_omw})
            ad_om.views[nid_omw] = (
                RowFact(position='0', ref='wom_p0', kind='user', label='prompt', at='2026-12-12T00:00:00.000Z'),
                RowFact(position='1', ref='wom_c1', kind='system', label='compaction', at='2026-12-12T00:00:02.000Z'),
                RowFact(position='2', ref='wom_cmd', kind='user', label='command', at='2026-12-12T00:00:04.000Z'),
            )
            om_view = normalization.read_normalized(self.root, ag_om)
            self.assertEqual([(t.id, t.kind) for t in om_view.transcript.turns], [('wom_p0', 'prompt'), ('wom_cmd', 'command')])
            ad_om.absent.add(nid_omw)
            om_store = normalization.read_normalized(self.root, ag_om)
            self.assertEqual([(t.id, t.kind) for t in om_store.transcript.turns], [('wom_p0', 'prompt'), ('wom_cmd', 'prompt')])

        # 3. Entry-bearing turn kind override (transcripts Antigravity /compact -> Claude case):
        #    Source turn has kind='prompt' holding UserCommand(name='compact'); written for Claude with
        #    turn_kind='command' -> BOTH view-backed and store-only reads say kind='command'.
        #    Also verify a split turn's second part opened by UserCommand obeys turn_kind='prompt' over entry guess.
        ag_e, nid_es = self._make_agent()
        nid_ew = str(uuid4())
        props_e = json.loads((ag_e / 'properties.json').read_text(encoding='utf-8'))
        ad_e = _ViewAdapter(self.work / 'native-home')
        compact_cmd = nt.Entry(body=nt.UserCommand(name='compact', args='', model_saw=False), role='user', at='2026-12-12T00:01:00.000Z', ref='ec1')
        split_cmd = nt.Entry(body=nt.UserCommand(name='status', args='', model_saw=True), role='user', at='2026-12-12T00:02:05.000Z', ref='es2')
        ad_e.views[nid_es] = (
            RowFact(position='0', ref='ec1', kind='user', label='prompt'),
            RowFact(position='1', ref='es1', kind='user', label='prompt'),
            RowFact(position='2', ref='es2', kind='user', label='prompt'),
        )
        ad_e.queue(nid_es, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='ec1', kind='prompt', source='person', source_harness='agy', started_at='2026-12-12T00:01:00.000Z'),
                NormalizedTurnMeta(id='ec1', kind='prompt', caused_by_row='ec1'),
                NormalizedTurnMeta(id='es1', kind='prompt', source='person', source_harness='agy', started_at='2026-12-12T00:02:00.000Z'),
            ),
            rows=(
                NormalizedRowRecord(native_row='ec1', turn_id='ec1', entries=(compact_cmd,)),
                NormalizedRowRecord(native_row='es1', turn_id='es1', entries=(_prompt_entry('go', ref='es1'),)),
                NormalizedRowRecord(native_row='es2', turn_id='es1', entries=(split_cmd,)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_e):
            normalization.read_normalized(self.root, ag_e)
            normalized_store.record_written_session(
                ag_e, source_harness='claude', source_native_id=nid_es, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_ew,
                    files=(NormalizedFile(path=f'sessions/{nid_ew}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='we_s2',
                        rows=(
                            WrittenRowLink(native_row='we_c1', turn_index=0, entry_index=0, turn_ref='we_c1', turn_kind='command'),
                            WrittenRowLink(native_row='we_s1', turn_index=1, entry_index=0, turn_ref='we_s1', turn_kind='prompt'),
                            WrittenRowLink(native_row='we_s2', turn_index=1, entry_index=1, turn_ref='we_s2', turn_kind='prompt'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            write_json(ag_e / 'properties.json', {**props_e, 'native_session_id': nid_ew})
            ad_e.views[nid_ew] = (
                RowFact(position='0', ref='we_c1', kind='user', label='command', at='2026-12-12T00:01:00.000Z'),
                RowFact(position='1', ref='we_s1', kind='user', label='prompt', at='2026-12-12T00:02:00.000Z'),
                RowFact(position='2', ref='we_s2', kind='user', label='prompt', at='2026-12-12T00:02:05.000Z'),
            )
            e_view = normalization.read_normalized(self.root, ag_e)
            self.assertEqual([(t.id, t.kind) for t in e_view.transcript.turns], [('we_c1', 'command'), ('we_s1', 'prompt'), ('we_s2', 'prompt')])
            ad_e.absent.add(nid_ew)
            e_store = normalization.read_normalized(self.root, ag_e)
            self.assertEqual(_sig(e_store), _sig(e_view))

    def test_written_session_in_context_follows_written_order_and_propagates_to_forks(self):
        """A written session's in_context follows written_ord then own rows (ignoring source row_seq and target-named covers), drops source compactions rewound before writing, and propagates written compactions to forks."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _CtxAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.context_from: dict[str, int] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))),
                    context_from=self.context_from.get(session.native_id, 0),
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        def _ctx_sig(page):
            return [
                (t.id, t.in_context, tuple((e.ref, e.in_context) for e in t.entries))
                for t in page.transcript.turns
            ]

        # 1. Written order vs source row_seq + covers-based own checkpoint + fork inheriting written compaction.
        ag, nid_s = self._make_agent()
        nid_w = str(uuid4())
        nid_f = str(uuid4())
        props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
        ad = _CtxAdapter(self.work / 'native-home')
        kept_cmd = nt.Entry(body=nt.UserCommand(name='status', output='ok', model_saw=True), role='user', at='2026-12-14T00:00:02Z', ref='sk')
        s_comp = nt.Entry(body=nt.Compaction(trigger='harness', summary='mid', kept=(kept_cmd,)), role='harness', at='2026-12-14T00:00:02Z', ref='sc')
        # In source S: p1 (rseq=1), comp (rseq=2), t2 (rseq=3).
        # Writer places t2 BEFORE comp in the written file (written_ord: p1=1, t2=2, comp=3, kept=4)
        # so source row_seq would wrongly mark t2 in_context=True while written order marks t2 False!
        ad.views[nid_s] = (
            RowFact(position='0', ref='sp1', kind='user', label='prompt'),
            RowFact(position='1', ref='sc', kind='system', label='compaction'),
            RowFact(position='2', ref='st2', kind='assistant', label='reply'),
        )
        ad.context_from[nid_s] = 1
        ad.queue(nid_s, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='sp1', kind='prompt', source='person', source_harness='claude'),),
            rows=(
                NormalizedRowRecord(native_row='sp1', turn_id='sp1', entries=(_prompt_entry('hi', ref='sp1'),)),
                NormalizedRowRecord(native_row='sc', turn_id='sp1', entries=(s_comp,)),
                NormalizedRowRecord(native_row='st2', turn_id='sp1', entries=(_text_entry('reordered', ref='st2'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_s, target_harness='agy',
                write_result=NormalizeWriteResult(
                    native_id=nid_w,
                    files=(NormalizedFile(path=f'sessions/{nid_w}.pb', content=b'x'),),
                    written=NormalizedWriteBoundary(
                        through='wk_out',
                        rows=(
                            WrittenRowLink(native_row='wp1', turn_index=0, entry_index=0, turn_ref='wp1', turn_kind='prompt'),
                            WrittenRowLink(native_row='wt2', turn_index=0, entry_index=2, turn_ref='wp1', turn_kind='prompt'),
                            WrittenRowLink(native_row='wc', turn_index=0, entry_index=1, turn_ref='wp1', turn_kind='prompt'),
                            WrittenRowLink(native_row='wk', turn_index=0, entry_index=1, kept_index=0, turn_ref='wk', turn_kind='command'),
                            WrittenRowLink(native_row='wk_out', turn_index=0, entry_index=1, kept_index=0, turn_ref='wk', turn_kind='command'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            ad.family = 'agy'
            write_json(ag / 'properties.json', {**props, 'harness': 'agy', 'native_session_id': nid_w})
            w_prefix_facts = (
                RowFact(position='0', ref='wp1', kind='user', label='prompt'),
                RowFact(position='1', ref='wt2', kind='assistant', label='reply'),
                RowFact(position='2', ref='wc', kind='system', label='compaction'),
                RowFact(position='3', ref='wk', kind='user', label='command'),
                RowFact(position='4', ref='wk_out', kind='user', label='command_output'),
            )
            ad.views[nid_w] = w_prefix_facts
            ad.context_from[nid_w] = 2
            w_view_1 = normalization.read_normalized(self.root, ag)
            expected_w1 = [
                ('wp1', True, (('sp1', False), ('st2', False), ('sc', True))),
                ('wk', True, ()),
            ]
            self.assertEqual(_ctx_sig(w_view_1), expected_w1)
            ad.absent.add(nid_w)
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag)), expected_w1)
            # Store-only read tipped before wk excludes the empty written turn wk.
            self.assertEqual(
                [t.id for t in normalization.read_normalized(self.root, ag, tip='wp1').transcript.turns],
                ['wp1'],
            )
            ad.absent.discard(nid_w)

            # Fork F of written session W inherits W's written compaction (mapped native_row='wc' + written_ord=3),
            # adds own prompt + own compaction, then rewinds own compaction -> store-only must still apply 'wc'!
            write_json(ag / 'properties.json', {**props, 'harness': 'agy', 'native_session_id': nid_f})
            ad.views[nid_f] = (
                *w_prefix_facts,
                RowFact(position='5', ref='fp2', kind='user', label='prompt'),
                RowFact(position='6', ref='fc2', kind='system', label='compaction'),
            )
            ad.context_from[nid_f] = 6
            ad.queue(nid_f, NormalizeIncrementalResult(
                matched_rows=('wp1', 'wt2', 'wc', 'wk', 'wk_out'),
                matched_row_turns={'wp1': 'wp1', 'wt2': 'wp1', 'wc': 'wp1', 'wk': 'wk', 'wk_out': 'wk'},
                turns=(NormalizedTurnMeta(id='fp2', kind='prompt', source='person', source_harness='agy'),),
                rows=(
                    NormalizedRowRecord(native_row='fp2', turn_id='fp2', entries=(_prompt_entry('fork', ref='fp2'),)),
                    NormalizedRowRecord(native_row='fc2', turn_id='fp2', entries=(
                        nt.Entry(body=nt.Compaction(trigger='harness', summary='f-cp', covers=('wp1', 'wt2', 'wc', 'wk', 'wk_out', 'fp2')), role='harness', ref='fc2'),
                    )),
                ),
                state={'f': 1},
            ))
            f_view_cp = normalization.read_normalized(self.root, ag)
            expected_f_cp = [
                ('wp1', False, (('sp1', False), ('st2', False), ('sc', False))),
                ('wk', False, ()),
                ('fp2', True, (('fp2', False), ('fc2', True))),
            ]
            self.assertEqual(_ctx_sig(f_view_cp), expected_f_cp)
            ad.absent.add(nid_f)
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag)), expected_f_cp)
            ad.absent.discard(nid_f)

            # Now rewind F's own compaction fc2 (off_rows): written compaction 'wc' MUST still govern in_context!
            ad.views[nid_f] = (*w_prefix_facts, RowFact(position='5', ref='fp2', kind='user', label='prompt'))
            ad.context_from[nid_f] = 2
            ad.queue(nid_f, NormalizeIncrementalResult(rewinds=(NormalizedRewind(off_rows=('fc2',)),), state={'f': 2}))
            f_view_rw = normalization.read_normalized(self.root, ag)
            expected_f_rw = [
                ('wp1', True, (('sp1', False), ('st2', False), ('sc', True))),
                ('wk', True, ()),
                ('fp2', True, (('fp2', True),)),
            ]
            self.assertEqual(_ctx_sig(f_view_rw), expected_f_rw)
            ad.absent.add(nid_f)
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag)), expected_f_rw)
            ad.absent.discard(nid_f)

            # Back on W: continue past an Antigravity-style covers checkpoint naming only W's steps ('wp1'..'wp2'),
            # NOT source refs ('sp1'/'st2'/'sc'), plus both partial and full clean-ups of the written prefix.
            write_json(ag / 'properties.json', {**props, 'harness': 'agy', 'native_session_id': nid_w})
            w_after_facts = (
                *w_prefix_facts,
                RowFact(position='5', ref='wp2', kind='user', label='prompt'),
                RowFact(position='6', ref='wcp', kind='system', label='compaction'),
                RowFact(position='7', ref='wp3', kind='user', label='prompt'),
            )
            ad.views[nid_w] = w_after_facts
            ad.context_from[nid_w] = 6
            ad.queue(nid_w, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='wp2', kind='prompt', source='person', source_harness='agy'),
                    NormalizedTurnMeta(id='wp3', kind='prompt', source='person', source_harness='agy'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='wp2', turn_id='wp2', entries=(_prompt_entry('own2', ref='wp2'),)),
                    NormalizedRowRecord(native_row='wcp', turn_id='wp2', entries=(
                        nt.Entry(body=nt.Compaction(trigger='harness', summary='agy-cp', covers=('wp1', 'wt2', 'wc', 'wk', 'wk_out', 'wp2')), role='harness', ref='wcp'),
                    )),
                    NormalizedRowRecord(native_row='wp3', turn_id='wp3', entries=(_prompt_entry('own3', ref='wp3'),)),
                ),
                state={'w': 2},
            ))
            w_view_cp = normalization.read_normalized(self.root, ag)
            expected_w_cp = [
                ('wp1', False, (('sp1', False), ('st2', False), ('sc', False))),
                ('wk', False, ()),
                ('wp2', True, (('wp2', False), ('wcp', True))),
                ('wp3', True, (('wp3', True),)),
            ]
            self.assertEqual(_ctx_sig(w_view_cp), expected_w_cp)
            # Partial clean-up drops wp1..wk while leaving wk_out (part of empty turn wk!) out of context.
            ad.views[nid_w] = w_after_facts[4:]
            ad.context_from[nid_w] = 2
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag)), expected_w_cp)
            # Full clean-up drops the entire written prefix while leaving wp2..wp3 in view.
            ad.views[nid_w] = w_after_facts[5:]
            ad.context_from[nid_w] = 1
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag)), expected_w_cp)
            ad.absent.add(nid_w)
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag)), expected_w_cp)

        # 2. Source compaction rewound BEFORE writing must NOT leak into the written session's compactions (seed 1811).
        ag2, nid_s2 = self._make_agent()
        nid_w2 = str(uuid4())
        props2 = json.loads((ag2 / 'properties.json').read_text(encoding='utf-8'))
        ad2 = _CtxAdapter(self.work / 'native-home')
        ad2.views[nid_s2] = (
            RowFact(position='0', ref='r1', kind='user', label='prompt'),
            RowFact(position='1', ref='rc', kind='system', label='compaction'),
        )
        ad2.context_from[nid_s2] = 1
        ad2.queue(nid_s2, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person', source_harness='claude'),),
            rows=(
                NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('keep', ref='r1'),)),
                NormalizedRowRecord(native_row='rc', turn_id='r1', entries=(
                    nt.Entry(body=nt.Compaction(trigger='harness', summary='rewound'), role='harness', ref='rc'),
                )),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            # Rewind rc away in source S2 before writing W2!
            ad2.views[nid_s2] = (RowFact(position='0', ref='r1', kind='user', label='prompt'),)
            ad2.context_from[nid_s2] = 0
            ad2.queue(nid_s2, NormalizeIncrementalResult(rewinds=(NormalizedRewind(cut_after_row='r1'),), state={'s': 2}))
            normalization.read_normalized(self.root, ag2)
            normalized_store.record_written_session(
                ag2, source_harness='claude', source_native_id=nid_s2, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w2,
                    files=(NormalizedFile(path=f'sessions/{nid_w2}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='wr1',
                        rows=(WrittenRowLink(native_row='wr1', turn_index=0, entry_index=0, turn_ref='wr1', turn_kind='prompt'),),
                        state={'w': 1},
                    ),
                ),
            )
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_w2})
            ad2.views[nid_w2] = (RowFact(position='0', ref='wr1', kind='user', label='prompt'),)
            ad2.context_from[nid_w2] = 0
            w2_view = normalization.read_normalized(self.root, ag2)
            expected_w2 = [('wr1', True, (('r1', True),))]
            self.assertEqual(_ctx_sig(w2_view), expected_w2)
            ad2.absent.add(nid_w2)
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag2)), expected_w2)

        # 3. Codex-shaped written turn with interspersed entry_index=None metadata rows and unwritten entries:
        #    unwritten entries stay behind the written row that preceded them (not pushed to trailing metadata rows),
        #    matching source entry order BOTH with the file and without it (reviewer-II SHOULD-FIX 1).
        # 4. Pre-entry empty written turn (first_rseq == 0) survives a cut behind it when the file is gone
        #    (reviewer-II SHOULD-FIX 2), and an unmapped-row tip (tip_row_seq without written_ord) excludes a later
        #    empty written turn.
        ag3, nid_s3 = self._make_agent()
        nid_w3 = str(uuid4())
        props3 = json.loads((ag3 / 'properties.json').read_text(encoding='utf-8'))
        ad3 = _CtxAdapter(self.work / 'native-home')
        ad3.views[nid_s3] = (
            RowFact(position='0', ref='o_e0', kind='user', label='prompt'),
            RowFact(position='1', ref='o_e1', kind='user', label='command'),
            RowFact(position='2', ref='o_e2', kind='assistant', label='reply'),
            RowFact(position='3', ref='o_e3', kind='user', label='command'),
            RowFact(position='4', ref='o_e4', kind='assistant', label='reply'),
            RowFact(position='5', ref='o_t2', kind='user', label='prompt'),
        )
        ad3.queue(nid_s3, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='o_e0', kind='prompt', source='person', source_harness='claude'),
                NormalizedTurnMeta(id='o_t2', kind='prompt', source='person', source_harness='claude'),
            ),
            rows=(
                NormalizedRowRecord(native_row='o_e0', turn_id='o_e0', entries=(_prompt_entry('p0', ref='o_e0'),)),
                NormalizedRowRecord(native_row='o_e1', turn_id='o_e0', entries=(nt.Entry(body=nt.UserCommand(name='cost', model_saw=False), role='user', ref='o_e1'),)),
                NormalizedRowRecord(native_row='o_e2', turn_id='o_e0', entries=(_text_entry('r2', ref='o_e2'),)),
                NormalizedRowRecord(native_row='o_e3', turn_id='o_e0', entries=(nt.Entry(body=nt.UserCommand(name='usage', model_saw=False), role='user', ref='o_e3'),)),
                NormalizedRowRecord(native_row='o_e4', turn_id='o_e0', entries=(_text_entry('r4', ref='o_e4'),)),
                NormalizedRowRecord(native_row='o_t2', turn_id='o_t2', entries=(_prompt_entry('p2', ref='o_t2'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad3):
            normalization.read_normalized(self.root, ag3)
            normalized_store.record_written_session(
                ag3, source_harness='claude', source_native_id=nid_s3, target_harness='codex',
                write_result=NormalizeWriteResult(
                    native_id=nid_w3,
                    files=(NormalizedFile(path=f'sessions/{nid_w3}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='cx_t2',
                        rows=(
                            # Pre-entry empty written turn (first_rseq == 0, before any entry link).
                            WrittenRowLink(native_row='cx_pre_empty', turn_index=None, entry_index=None, turn_ref='cx_pre_empty', turn_kind='command'),
                            # Codex-style metadata rows inside and at the end of turn 0; e1 and e3 have no rows.
                            WrittenRowLink(native_row='cx_p0', turn_index=0, entry_index=0, turn_ref='cx_p0', turn_kind='prompt'),
                            WrittenRowLink(native_row='cx_m0', turn_index=0, entry_index=None, turn_ref='cx_p0', turn_kind='prompt'),
                            WrittenRowLink(native_row='cx_r2', turn_index=0, entry_index=2, turn_ref='cx_p0', turn_kind='prompt'),
                            WrittenRowLink(native_row='cx_m_mid', turn_index=0, entry_index=None, turn_ref='cx_p0', turn_kind='prompt'),
                            WrittenRowLink(native_row='cx_r4', turn_index=0, entry_index=4, turn_ref='cx_p0', turn_kind='prompt'),
                            WrittenRowLink(native_row='cx_m_end', turn_index=0, entry_index=None, turn_ref='cx_p0', turn_kind='prompt'),
                            WrittenRowLink(native_row='cx_t2', turn_index=1, entry_index=0, turn_ref='cx_t2', turn_kind='prompt'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            ad3.family = 'codex'
            write_json(ag3 / 'properties.json', {**props3, 'harness': 'codex', 'native_session_id': nid_w3})
            cx_facts = (
                RowFact(position='0', ref='cx_pre_empty', kind='user', label='command'),
                RowFact(position='1', ref='cx_p0', kind='user', label='prompt'),
                RowFact(position='2', ref='cx_m0', kind='system', label='meta'),
                RowFact(position='3', ref='cx_r2', kind='assistant', label='reply'),
                RowFact(position='4', ref='cx_m_mid', kind='system', label='meta'),
                RowFact(position='5', ref='cx_r4', kind='assistant', label='reply'),
                RowFact(position='6', ref='cx_m_end', kind='system', label='meta'),
                RowFact(position='7', ref='cx_t2', kind='user', label='prompt'),
            )
            ad3.views[nid_w3] = cx_facts
            w3_view = normalization.read_normalized(self.root, ag3)
            expected_order = [
                ('cx_pre_empty', 'command', ()),
                ('cx_p0', 'prompt', ('o_e0', 'o_e1', 'o_e2', 'o_e3', 'o_e4')),
                ('cx_t2', 'prompt', ('o_t2',)),
            ]
            self.assertEqual([(t.id, t.kind, tuple(e.ref for e in t.entries)) for t in w3_view.transcript.turns], expected_order)
            ad3.absent.add(nid_w3)
            w3_store = normalization.read_normalized(self.root, ag3)
            self.assertEqual([(t.id, t.kind, tuple(e.ref for e in t.entries)) for t in w3_store.transcript.turns], expected_order)
            ad3.absent.discard(nid_w3)

            # Cut behind cx_m_end (removing cx_t2): pre-entry empty turn cx_pre_empty (first_rseq == 0) MUST survive!
            ad3.views[nid_w3] = cx_facts[:-1]
            ad3.queue(nid_w3, NormalizeIncrementalResult(rewinds=(NormalizedRewind(cut_after_row='cx_m_end'),), state={'w': 2}))
            w3_cut_view = normalization.read_normalized(self.root, ag3)
            self.assertEqual([(t.id, t.kind, tuple(e.ref for e in t.entries)) for t in w3_cut_view.transcript.turns], expected_order[:-1])
            ad3.absent.add(nid_w3)
            w3_cut_store = normalization.read_normalized(self.root, ag3)
            self.assertEqual([(t.id, t.kind, tuple(e.ref for e in t.entries)) for t in w3_cut_store.transcript.turns], expected_order[:-1])

    def test_store_only_two_own_compactions_and_cleanup_to_written_compaction_in_context(self):
        """Store-only reads pick the latest of multiple own compactions (regardless of order), and clean-up up to a written compaction keeps vanished written entries before it out of context."""
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView

        class _CtxAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.context_from: dict[str, int] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))),
                    context_from=self.context_from.get(session.native_id, 0),
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        def _ctx_sig(page):
            return [
                (t.id, t.in_context, tuple((e.ref, e.in_context) for e in t.entries))
                for t in page.transcript.turns
            ]

        # 1. Two own compactions (c1 then c2) + file gone (and a fork matching c2 before c1):
        #    the later compaction boundary c2 must win over c1 in store-only reads.
        ag, nid_s = self._make_agent()
        nid_f = str(uuid4())
        props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
        ad = _CtxAdapter(self.work / 'native-home')
        s_facts = (
            RowFact(position='0', ref='p1', kind='user', label='prompt'),
            RowFact(position='1', ref='c1', kind='system', label='compaction'),
            RowFact(position='2', ref='p2', kind='user', label='prompt'),
            RowFact(position='3', ref='c2', kind='system', label='compaction'),
            RowFact(position='4', ref='p3', kind='user', label='prompt'),
        )
        ad.views[nid_s] = s_facts
        ad.context_from[nid_s] = 3
        ad.queue(nid_s, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='p1', kind='prompt', source='person', source_harness='claude'),
                NormalizedTurnMeta(id='p2', kind='prompt', source='person', source_harness='claude'),
                NormalizedTurnMeta(id='p3', kind='prompt', source='person', source_harness='claude'),
            ),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('one', ref='p1'),)),
                NormalizedRowRecord(native_row='c1', turn_id='p1', entries=(
                    nt.Entry(body=nt.Compaction(trigger='harness', summary='first'), role='harness', ref='c1'),
                )),
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('two', ref='p2'),)),
                NormalizedRowRecord(native_row='c2', turn_id='p2', entries=(
                    nt.Entry(body=nt.Compaction(trigger='harness', summary='second'), role='harness', ref='c2'),
                )),
                NormalizedRowRecord(native_row='p3', turn_id='p3', entries=(_prompt_entry('three', ref='p3'),)),
            ),
            state={'s': 1},
        ))
        expected_two = [
            ('p1', False, (('p1', False), ('c1', False))),
            ('p2', True, (('p2', False), ('c2', True))),
            ('p3', True, (('p3', True),)),
        ]
        with patch('multiverse.harnesses.load', return_value=ad):
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag)), expected_two)
            ad.absent.add(nid_s)
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag)), expected_two)
            ad.absent.discard(nid_s)

            # Fork matches c2 before c1 so compactions are appended out of order ([c2, c1]); c2 must still win.
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f})
            ad.views[nid_f] = (*s_facts, RowFact(position='5', ref='f4', kind='user', label='prompt'))
            ad.context_from[nid_f] = 3
            ad.queue(nid_f, NormalizeIncrementalResult(
                matched_rows=('p1', 'p2', 'c2', 'c1', 'p3'),
                matched_row_turns={'p1': 'p1', 'c1': 'p1', 'p2': 'p2', 'c2': 'p2', 'p3': 'p3'},
                row_order=('p1', 'c1', 'p2', 'c2', 'p3', 'f4'),
                turns=(NormalizedTurnMeta(id='f4', kind='prompt', source='person', source_harness='claude'),),
                rows=(NormalizedRowRecord(native_row='f4', turn_id='f4', entries=(_prompt_entry('four', ref='f4'),)),),
                state={'f': 1},
            ))
            f_sess = SessionHandle.from_records(read_json(ag / 'properties.json'), read_json(ag / 'runtime.json'), ag)
            normalized_store.sync_session(self.root, ag, ad, f_sess, blocking=True)
            expected_f = [*expected_two, ('f4', True, (('f4', True),))]
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag)), expected_f)
            ad.absent.add(nid_f)
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag)), expected_f)

        # 2. Clean-up up to a compaction that was itself written (surviving view starts at the written compaction
        #    so context_from == 0): vanished written entries before it must stay in_context=False by written_ord.
        ag2, nid_s2 = self._make_agent()
        nid_w2 = str(uuid4())
        props2 = json.loads((ag2 / 'properties.json').read_text(encoding='utf-8'))
        ad2 = _CtxAdapter(self.work / 'native-home')
        ad2.views[nid_s2] = (
            RowFact(position='0', ref='sp1', kind='user', label='prompt'),
            RowFact(position='1', ref='sc', kind='system', label='compaction'),
            RowFact(position='2', ref='st2', kind='assistant', label='reply'),
            RowFact(position='3', ref='sp_after', kind='user', label='prompt'),
        )
        ad2.context_from[nid_s2] = 1
        ad2.queue(nid_s2, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='sp1', kind='prompt', source='person', source_harness='claude'),
                NormalizedTurnMeta(id='sp_after', kind='prompt', source='person', source_harness='claude'),
            ),
            rows=(
                NormalizedRowRecord(native_row='sp1', turn_id='sp1', entries=(_prompt_entry('before', ref='sp1'),)),
                NormalizedRowRecord(native_row='sc', turn_id='sp1', entries=(
                    nt.Entry(body=nt.Compaction(trigger='harness', summary='written-cp'), role='harness', ref='sc'),
                )),
                NormalizedRowRecord(native_row='st2', turn_id='sp1', entries=(_text_entry('reordered', ref='st2'),)),
                NormalizedRowRecord(native_row='sp_after', turn_id='sp_after', entries=(_prompt_entry('after', ref='sp_after'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            normalized_store.record_written_session(
                ag2, source_harness='claude', source_native_id=nid_s2, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w2,
                    files=(NormalizedFile(path=f'sessions/{nid_w2}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='wp_after',
                        rows=(
                            WrittenRowLink(native_row='wp1', turn_index=0, entry_index=0, turn_ref='wp1', turn_kind='prompt'),
                            WrittenRowLink(native_row='wt2', turn_index=0, entry_index=2, turn_ref='wp1', turn_kind='prompt'),
                            WrittenRowLink(native_row='wc', turn_index=0, entry_index=1, turn_ref='wc', turn_kind='prompt'),
                            WrittenRowLink(native_row='wp_after', turn_index=1, entry_index=0, turn_ref='wp_after', turn_kind='prompt'),
                        ),
                        state={'w': 1},
                    ),
                ),
            )
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_w2})
            w2_full = (
                RowFact(position='0', ref='wp1', kind='user', label='prompt'),
                RowFact(position='1', ref='wt2', kind='assistant', label='reply'),
                RowFact(position='2', ref='wc', kind='user', label='prompt'),
                RowFact(position='3', ref='wp_after', kind='user', label='prompt'),
            )
            ad2.views[nid_w2] = w2_full
            ad2.context_from[nid_w2] = 2
            expected_w2 = [
                ('wp1', False, (('sp1', False), ('st2', False))),
                ('wc', True, (('sc', True),)),
                ('wp_after', True, (('sp_after', True),)),
            ]
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag2)), expected_w2)
            # Clean-up drops wp1 and wt2, leaving wc at index 0 (context_from == 0):
            # vanished turn wp1 (entries sp1 and st2) must stay in_context=False via vanished_written_ord!
            ad2.views[nid_w2] = w2_full[2:]
            ad2.context_from[nid_w2] = 0
            self.assertEqual(_ctx_sig(normalization.read_normalized(self.root, ag2)), expected_w2)

    def test_fork_slice_own_row_known_rows_turn_meta_id_first_and_fork_late_entry(self):
        """A fork's own stored row is never offered back as copied in known_rows, a non-written view turn looks up its own turn ID before stored_tid, and a late entry on a shared row from another fork with an unseen cause does not hide this fork's own late entry."""
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView

        class _ForkSliceAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))), context_from=0,
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

            def normalize_incremental(self, request, *, reader=None):
                if hasattr(self, 'live_known_probes'):
                    self.live_known_probes.append((
                        request.session.native_id,
                        'r_call' in request.known_rows,
                        'r_res' in request.known_rows,
                    ))
                return super().normalize_incremental(request, reader=reader)

        # Cause 1: Fork F's first storing takes two slices; slice 1 stores r_call as F's own row while A is only
        # stored up to p1. Then A stores r_call and r_res. On slice 2, known_rows offered to F must NOT include
        # r_call (which F holds itself), must include r_res, and matching r_res answers F's own r_call.
        ag1, nid_a1 = self._make_agent()
        nid_f1 = str(uuid4())
        props1 = json.loads((ag1 / 'properties.json').read_text(encoding='utf-8'))
        ad1 = _ForkSliceAdapter(self.work / 'native-home')
        ad1.live_known_probes = []
        call_e = nt.Entry(body=nt.ToolCall(call_id='c1', arguments=nt.ShellArgs(command='ls'), unanswered=True), role='assistant', ref='r_call')
        res_e = nt.Entry(body=nt.ToolResult(call_id='c1', tool='shell', content=(nt.TextPart(text='ok'),), detail=nt.ShellDetail(state='completed', exit_code=0)), role='harness', ref='r_res')
        ad1.views[nid_a1] = (RowFact(position='0', ref='p1', kind='user', label='prompt'),)
        ad1.queue(nid_a1, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person', source_harness='claude'),),
            rows=(NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),),
            state={'a': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad1):
            normalization.read_normalized(self.root, ag1)

            # Fork F slice 1: matches p1 and stores r_call concretely (has_more=True).
            write_json(ag1 / 'properties.json', {**props1, 'native_session_id': nid_f1})
            ad1.views[nid_f1] = (
                RowFact(position='0', ref='p1', kind='user', label='prompt'),
                RowFact(position='1', ref='r_call', kind='assistant', label='tool_call'),
                RowFact(position='2', ref='r_res', kind='tool', label='tool_result'),
            )
            ad1.queue(nid_f1, NormalizeIncrementalResult(
                matched_rows=('p1',),
                matched_row_turns={'p1': 'p1'},
                rows=(NormalizedRowRecord(native_row='r_call', turn_id='p1', entries=(call_e,)),),
                state={'f': 1},
                has_more=True,
            ))
            f1_sess = SessionHandle.from_records(read_json(ag1 / 'properties.json'), read_json(ag1 / 'runtime.json'), ag1)
            _, _, has_more = normalized_store.sync_session_slice(self.root, ag1, ad1, f1_sess, max_batches=1)
            self.assertTrue(has_more)

            # Original A now catches up and stores its own r_call and r_res.
            write_json(ag1 / 'properties.json', {**props1, 'native_session_id': nid_a1})
            ad1.views[nid_a1] = ad1.views[nid_f1]
            ad1.queue(nid_a1, NormalizeIncrementalResult(
                rows=(
                    NormalizedRowRecord(native_row='r_call', turn_id='p1', entries=(call_e,)),
                    NormalizedRowRecord(native_row='r_res', turn_id='p1', entries=(res_e,)),
                ),
                updates=(NormalizedEntryUpdate(native_row='r_call', unanswered=False, caused_by_row='r_res'),),
                state={'a': 2},
            ))
            normalization.read_normalized(self.root, ag1)

            # Fork F slice 2: r_call must NOT be offered in known_rows; r_res IS offered and answers F's r_call!
            write_json(ag1 / 'properties.json', {**props1, 'native_session_id': nid_f1})
            ad1.queue(nid_f1, NormalizeIncrementalResult(
                matched_rows=('r_res',),
                matched_row_turns={'r_res': 'p1'},
                updates=(NormalizedEntryUpdate(native_row='r_call', unanswered=False, caused_by_row='r_res'),),
                state={'f': 2},
                has_more=False,
            ))
            f1_sess = SessionHandle.from_records(read_json(ag1 / 'properties.json'), read_json(ag1 / 'runtime.json'), ag1)
            _, _, has_more = normalized_store.sync_session_slice(self.root, ag1, ad1, f1_sess, max_batches=1)
            self.assertFalse(has_more)
            self.assertEqual(ad1.live_known_probes[-1], (nid_f1, False, True))

            f1_view = normalization.read_normalized(self.root, ag1)
            f1_calls = [e for t in f1_view.transcript.turns for e in t.entries if e.kind == 'tool_call']
            self.assertEqual([(e.ref, e.body.unanswered) for e in f1_calls], [('r_call', False)])
            ad1.absent.add(nid_f1)
            f1_store = normalization.read_normalized(self.root, ag1)
            f1_store_calls = [e for t in f1_store.transcript.turns for e in t.entries if e.kind == 'tool_call']
            self.assertEqual([(e.ref, e.body.unanswered) for e in f1_store_calls], [('r_call', False)])

        # Cause 2: A message row m2 joined turn p1 in original A (stored under turn_id='p1'), but begins its own
        # turn 'm2' in fork F (with F's own turn metadata). View-backed read of F must look up 'm2' before 'p1'.
        ag2, nid_a2 = self._make_agent()
        nid_f2 = str(uuid4())
        props2 = json.loads((ag2 / 'properties.json').read_text(encoding='utf-8'))
        ad2 = _ForkSliceAdapter(self.work / 'native-home')
        ad2.views[nid_a2] = (
            RowFact(position='0', ref='p1', kind='user', label='prompt', at='2026-12-14T00:00:00Z'),
            RowFact(position='1', ref='m2', kind='user', label='steer', at='2026-12-14T00:01:00Z'),
        )
        ad2.queue(nid_a2, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person', started_at='2026-12-14T00:00:00Z', model='orig-p1'),),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('first', ref='p1'),)),
                NormalizedRowRecord(native_row='m2', turn_id='p1', entries=(_prompt_entry('joined', ref='m2'),)),
            ),
            state={'a': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_f2})
            # In fork F, m2 opens its own prompt turn 'm2' with its own start time and model.
            ad2.views[nid_f2] = (
                RowFact(position='0', ref='p1', kind='user', label='prompt', at='2026-12-14T00:00:00Z'),
                RowFact(position='1', ref='m2', kind='user', label='prompt', at='2026-12-14T00:01:00Z'),
                RowFact(position='2', ref='f_own', kind='assistant', label='reply', at='2026-12-14T00:01:05Z'),
            )
            ad2.queue(nid_f2, NormalizeIncrementalResult(
                matched_rows=('p1', 'm2'),
                matched_row_turns={'p1': 'p1', 'm2': 'm2'},
                turns=(NormalizedTurnMeta(id='m2', kind='prompt', source='person', started_at='2026-12-14T00:01:00Z', model='fork-m2'),),
                rows=(NormalizedRowRecord(native_row='f_own', turn_id='m2', entries=(_text_entry('reply', ref='f_own'),)),),
                state={'f': 1},
            ))
            f2_view = normalization.read_normalized(self.root, ag2)
            self.assertEqual(
                [(t.id, t.started_at, t.model) for t in f2_view.transcript.turns],
                [('p1', '2026-12-14T00:00:00Z', 'orig-p1'), ('m2', '2026-12-14T00:01:00Z', 'fork-m2')],
            )

        # Cause 3: Fork taken between a command's zero-entry caveat row and the command row.
        # Original A adds a late entry onto caveat caused by cmd_a; fork B adds its own late entry onto caveat
        # caused by cmd_b. Because B does not have cmd_a, B's late entry must be inserted as a new entry rather
        # than updating A's hidden entry, so both A and B read their own command entry.
        ag3, nid_a3 = self._make_agent()
        nid_b3 = str(uuid4())
        props3 = json.loads((ag3 / 'properties.json').read_text(encoding='utf-8'))
        ad3 = _ForkSliceAdapter(self.work / 'native-home')
        ad3.views[nid_a3] = (
            RowFact(position='0', ref='p1', kind='user', label='prompt'),
            RowFact(position='1', ref='caveat', kind='user', label='command'),
        )
        ad3.queue(nid_a3, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='p1', kind='prompt', source='person'),
                NormalizedTurnMeta(id='caveat', kind='command', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('hi', ref='p1'),)),
                NormalizedRowRecord(native_row='caveat', turn_id='caveat', entries=()),
            ),
            state={'a': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad3):
            normalization.read_normalized(self.root, ag3)
            # Fork B matches p1 and caveat before either session gets its command row.
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': nid_b3})
            ad3.views[nid_b3] = ad3.views[nid_a3]
            ad3.queue(nid_b3, NormalizeIncrementalResult(matched_rows=('p1', 'caveat'), matched_row_turns={'p1': 'p1', 'caveat': 'caveat'}, state={'b': 1}))
            b3_sess = SessionHandle.from_records(read_json(ag3 / 'properties.json'), read_json(ag3 / 'runtime.json'), ag3)
            normalized_store.sync_session(self.root, ag3, ad3, b3_sess, blocking=True)

            # Original A gets cmd_a which late-inserts part 0 onto shared row 'caveat'.
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': nid_a3})
            ad3.views[nid_a3] = (*ad3.views[nid_a3], RowFact(position='2', ref='cmd_a', kind='user', label='command_output'))
            cmd_entry_a = nt.Entry(body=nt.UserCommand(name='cost', output='from-A', model_saw=True), role='user', ref='cmd_a')
            ad3.queue(nid_a3, NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='cmd_a', turn_id='caveat', entries=()),),
                updates=(NormalizedEntryUpdate(native_row='caveat', part_index=0, entry=cmd_entry_a, caused_by_row='cmd_a'),),
                state={'a': 2},
            ))
            a3_view = normalization.read_normalized(self.root, ag3)
            self.assertEqual([e.body.output for t in a3_view.transcript.turns for e in t.entries if e.kind == 'user_command'], ['from-A'])

            # Fork B gets cmd_b which late-inserts its own part 0 onto shared row 'caveat'.
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': nid_b3})
            ad3.views[nid_b3] = (*ad3.views[nid_b3], RowFact(position='2', ref='cmd_b', kind='user', label='command_output'))
            cmd_entry_b = nt.Entry(body=nt.UserCommand(name='cost', output='from-B', model_saw=True), role='user', ref='cmd_b')
            ad3.queue(nid_b3, NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='cmd_b', turn_id='caveat', entries=()),),
                updates=(NormalizedEntryUpdate(native_row='caveat', part_index=0, entry=cmd_entry_b, caused_by_row='cmd_b'),),
                state={'b': 2},
            ))
            b3_view = normalization.read_normalized(self.root, ag3)
            self.assertEqual([e.body.output for t in b3_view.transcript.turns for e in t.entries if e.kind == 'user_command'], ['from-B'])
            ad3.absent.add(nid_b3)
            b3_store = normalization.read_normalized(self.root, ag3)
            self.assertEqual([e.body.output for t in b3_store.transcript.turns for e in t.entries if e.kind == 'user_command'], ['from-B'])
            # Original A still reads only from-A (view & store).
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': nid_a3})
            a3_again = normalization.read_normalized(self.root, ag3)
            self.assertEqual([e.body.output for t in a3_again.transcript.turns for e in t.entries if e.kind == 'user_command'], ['from-A'])

    def test_row_aliases_flatten_chains_and_preserve_written_ord(self):
        """row_aliases must flatten chains via resolve_concrete beyond _MAX_ALIAS_DEPTH and preserve written_ord on rotated written rows."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _AliasAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))), context_from=0,
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        ag, nid = self._make_agent()
        adapter = _AliasAdapter(self.work / 'native-home')
        adapter.views[nid] = (RowFact(position='0', ref='r0', kind='user', label='prompt'),)
        adapter.queue(nid, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r0', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='r0', turn_id='r0', entries=(_prompt_entry('deep', ref='r0'),)),),
            state={'step': 0},
        ))
        with patch('multiverse.harnesses.load', return_value=adapter):
            normalization.read_normalized(self.root, ag)
            # Rotate r0 -> r1 -> ... -> r10 (exceeding _MAX_ALIAS_DEPTH = 8).
            for step in range(1, 11):
                prev_row = f'r{step - 1}'
                next_row = f'r{step}'
                adapter.views[nid] = (RowFact(position='0', ref=next_row, kind='user', label='prompt'),)
                adapter.queue(nid, NormalizeIncrementalResult(
                    row_aliases=((next_row, prev_row),),
                    state={'step': step},
                ))
                page = normalization.read_normalized(self.root, ag)
                self.assertEqual([e.body.parts[0].text for t in page.transcript.turns for e in t.entries], ['deep'])

            # Without the file, the deep rotated chain still resolves cleanly.
            adapter.absent.add(nid)
            store_page = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.body.parts[0].text for t in store_page.transcript.turns for e in t.entries], ['deep'])

        # Rotating a written row must carry written_ord onto the alias record and turn_rows index entry.
        ag2, nid_s = self._make_agent()
        nid_w = str(uuid4())
        props2 = json.loads((ag2 / 'properties.json').read_text(encoding='utf-8'))
        ad2 = _AliasAdapter(self.work / 'native-home')
        ad2.views[nid_s] = (RowFact(position='0', ref='s1', kind='user', label='prompt'),)
        ad2.queue(nid_s, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='s1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='s1', turn_id='s1', entries=(_prompt_entry('src', ref='s1'),)),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            normalized_store.record_written_session(
                ag2,
                source_harness='claude', source_native_id=nid_s, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w,
                    files=(NormalizedFile(path=f'sessions/{nid_w}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='w1',
                        rows=(WrittenRowLink(native_row='w1', turn_index=0, entry_index=0, turn_id='s1', turn_ref='w1', turn_kind='prompt'),),
                        state={'w': 0},
                    ),
                ),
            )
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_w})
            ad2.views[nid_w] = (
                RowFact(position='0', ref='w1_rot', kind='user', label='prompt'),
                RowFact(position='1', ref='n2', kind='user', label='prompt'),
                RowFact(position='2', ref='ncp', kind='system', label='compaction'),
            )
            ad2.queue(nid_w, NormalizeIncrementalResult(
                written_matched=True,
                row_aliases=(('w1_rot', 'w1'),),
                turns=(NormalizedTurnMeta(id='n2', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='n2', turn_id='n2', entries=(_prompt_entry('native', ref='n2'),)),
                    NormalizedRowRecord(native_row='ncp', turn_id='n2', entries=(
                        nt.Entry(body=nt.Compaction(trigger='harness', summary='own-cp'), role='harness', ref='ncp'),
                    )),
                ),
                state={'w': 1},
            ))
            page_w = normalization.read_normalized(self.root, ag2)
            self.assertEqual([e.body.parts[0].text for t in page_w.transcript.turns for e in t.entries if e.kind == 'prompt'], ['src', 'native'])
            # Verify alias record in log carries written_ord and points directly to w1.
            conv_id = read_json(ag2 / normalized_store.STORE_DIR / 'conversations.json')['sessions'][f'claude:{nid_w}']
            log_lines = [json.loads(line) for line in (ag2 / normalized_store.STORE_DIR / conv_id / 'log.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
            rot_recs = [r for r in log_lines if r.get('op') == 'alias' and r.get('alias_row') == 'w1_rot']
            self.assertEqual(len(rot_recs), 1)
            self.assertEqual(rot_recs[0]['target_row'], 'w1')
            self.assertEqual(rot_recs[0].get('written_ord'), 1)
            # Without the file, w1_rot stays ordered before native turns and out of context behind ncp.
            ad2.absent.add(nid_w)
            store_w = normalization.read_normalized(self.root, ag2)
            self.assertEqual([(t.id, t.in_context) for t in store_w.transcript.turns], [('w1', False), ('n2', True)])

    def test_partial_vanished_turn_computes_entry_in_context_without_and_around_compaction(self):
        """Vanished entries in a partially-cleaned turn must use _vanished_entry_in_context rather than hardcoded False, matching full-view and store-only reads both without compaction and before/after a compaction."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _PartialCtxAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.context_from: dict[str, int] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))), context_from=self.context_from.get(session.native_id, 0),
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        def _sig(page):
            return [(t.id, t.in_context, tuple((e.ref, e.in_context) for e in t.entries)) for t in page.transcript.turns]

        # 1. Partial cleanup with NO compaction: vanished row p1 stays in_context=True.
        ag, nid = self._make_agent()
        ad = _PartialCtxAdapter(self.work / 'native-home')
        full_no_cp = (
            RowFact(position='0', ref='p1', kind='user', label='prompt'),
            RowFact(position='1', ref='r1', kind='assistant', label='reply'),
        )
        ad.views[nid] = full_no_cp
        ad.context_from[nid] = 0
        ad.queue(nid, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('hi', ref='p1'),)),
                NormalizedRowRecord(native_row='r1', turn_id='p1', entries=(_text_entry('ok', ref='r1'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            expected_1 = [('p1', True, (('p1', True), ('r1', True)))]
            self.assertEqual(_sig(normalization.read_normalized(self.root, ag)), expected_1)
            # Clean up p1, leaving r1 in view: p1 must remain in_context=True.
            ad.views[nid] = full_no_cp[1:]
            self.assertEqual(_sig(normalization.read_normalized(self.root, ag)), expected_1)
            ad.absent.add(nid)
            self.assertEqual(_sig(normalization.read_normalized(self.root, ag)), expected_1)

        # 2. Compaction c1 between turn t1 (p1, r1) and turn t2 (p2, m2, r2):
        #    - vanished row p1 BEFORE c1 must be in_context=False;
        #    - vanished middle row m2 AFTER c1 (with view.context_from > 0) must be in_context=True.
        ag2, nid2 = self._make_agent()
        ad2 = _PartialCtxAdapter(self.work / 'native-home')
        full_cp = (
            RowFact(position='0', ref='p1', kind='user', label='prompt'),
            RowFact(position='1', ref='r1', kind='assistant', label='reply'),
            RowFact(position='2', ref='c1', kind='system', label='compaction'),
            RowFact(position='3', ref='p2', kind='user', label='prompt'),
            RowFact(position='4', ref='m2', kind='assistant', label='reply'),
            RowFact(position='5', ref='r2', kind='assistant', label='reply'),
        )
        ad2.views[nid2] = full_cp
        ad2.context_from[nid2] = 2
        ad2.queue(nid2, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='p1', kind='prompt', source='person'),
                NormalizedTurnMeta(id='p2', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('old', ref='p1'),)),
                NormalizedRowRecord(native_row='r1', turn_id='p1', entries=(_text_entry('old-r', ref='r1'),)),
                NormalizedRowRecord(native_row='c1', turn_id='p1', entries=(
                    nt.Entry(body=nt.Compaction(trigger='harness', summary='cp'), role='harness', ref='c1'),
                )),
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('new', ref='p2'),)),
                NormalizedRowRecord(native_row='m2', turn_id='p2', entries=(_text_entry('mid', ref='m2'),)),
                NormalizedRowRecord(native_row='r2', turn_id='p2', entries=(_text_entry('end', ref='r2'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            expected_2 = [
                ('p1', True, (('p1', False), ('r1', False), ('c1', True))),
                ('p2', True, (('p2', True), ('m2', True), ('r2', True))),
            ]
            self.assertEqual(_sig(normalization.read_normalized(self.root, ag2)), expected_2)
            # Clean up p1 (before compaction) AND m2 (middle of post-compaction turn p2).
            ad2.views[nid2] = (full_cp[1], full_cp[2], full_cp[3], full_cp[5])
            ad2.context_from[nid2] = 1
            self.assertEqual(_sig(normalization.read_normalized(self.root, ag2)), expected_2)
            ad2.absent.add(nid2)
            self.assertEqual(_sig(normalization.read_normalized(self.root, ag2)), expected_2)

    def test_kept_index_links_do_not_hide_unwritten_compaction_entry(self):
        """WrittenRowLinks with kept_index != None point inside a compaction's kept list and must not mark the compaction entry itself as written in _with_unwritten_entries or linked_seqs."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _KeptLinkAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))), context_from=0,
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        kept_prompt = _prompt_entry('kept-msg', ref='sk')
        comp_entry = nt.Entry(body=nt.Compaction(trigger='harness', summary=None, kept=(kept_prompt,)), role='harness', ref='sc')

        # 1. turn_ref mode: writer links only sp1 and kept_index=0 (no link for the compaction itself).
        ag, nid_s = self._make_agent()
        nid_w = str(uuid4())
        props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
        ad = _KeptLinkAdapter(self.work / 'native-home')
        ad.views[nid_s] = (
            RowFact(position='0', ref='sp1', kind='user', label='prompt'),
            RowFact(position='1', ref='sc', kind='system', label='compaction'),
        )
        ad.queue(nid_s, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='sp1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='sp1', turn_id='sp1', entries=(_prompt_entry('first', ref='sp1'),)),
                NormalizedRowRecord(native_row='sc', turn_id='sp1', entries=(comp_entry,)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            normalized_store.record_written_session(
                ag,
                source_harness='claude', source_native_id=nid_s, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w,
                    files=(NormalizedFile(path=f'sessions/{nid_w}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='wk',
                        rows=(
                            WrittenRowLink(native_row='wp1', turn_index=0, entry_index=0, turn_ref='wp1', turn_kind='prompt'),
                            WrittenRowLink(native_row='wk', turn_index=0, entry_index=1, kept_index=0, turn_ref='wk', turn_kind='prompt'),
                        ),
                        state={'w': 0},
                    ),
                ),
            )
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w})
            ad.views[nid_w] = (
                RowFact(position='0', ref='wp1', kind='user', label='prompt'),
                RowFact(position='1', ref='wk', kind='user', label='prompt'),
            )
            ad.queue(nid_w, NormalizeIncrementalResult(written_matched=True, state={'w': 1}))
            page_view = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.ref for t in page_view.transcript.turns for e in t.entries], ['sp1', 'sc'])
            ad.absent.add(nid_w)
            page_store = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.ref for t in page_store.transcript.turns for e in t.entries], ['sp1', 'sc'])

        # 2. Legacy mode (no turn_ref): kept_index != None must not add compaction to linked_seqs.
        ag2, nid_s2 = self._make_agent()
        nid_w2 = str(uuid4())
        props2 = json.loads((ag2 / 'properties.json').read_text(encoding='utf-8'))
        ad2 = _KeptLinkAdapter(self.work / 'native-home')
        ad2.views[nid_s2] = ad.views[nid_s]
        ad2.queue(nid_s2, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='sp1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='sp1', turn_id='sp1', entries=(_prompt_entry('first', ref='sp1'),)),
                NormalizedRowRecord(native_row='sc', turn_id='sp1', entries=(comp_entry,)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            normalized_store.record_written_session(
                ag2,
                source_harness='claude', source_native_id=nid_s2, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w2,
                    files=(NormalizedFile(path=f'sessions/{nid_w2}.jsonl', content=b'{}\n'),),
                    written=NormalizedWriteBoundary(
                        through='wk',
                        rows=(
                            WrittenRowLink(native_row='wp1', turn_index=0, entry_index=0, turn_id='sp1'),
                            WrittenRowLink(native_row='wk', turn_index=0, entry_index=1, kept_index=0, turn_id='sp1'),
                        ),
                        state={'w': 0},
                    ),
                ),
            )
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_w2})
            ad2.absent.add(nid_w2)
            page_legacy = normalization.read_normalized(self.root, ag2)
            self.assertEqual([e.ref for t in page_legacy.transcript.turns for e in t.entries], ['sp1', 'sc'])

    def test_own_empty_preamble_preserved_first_across_view_cleanup_and_file_loss(self):
        """A session's own declared preamble (rowless or with named zero-entry rows) must stay listed first with matching in_context across intact view, clean-up, and file loss, while sessions without a preamble record never invent one."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        class _PreambleAdapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home)
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.context_from: dict[str, int] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                facts = self.views.get(session.native_id, ())
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=facts, history=tuple(range(len(facts))), context_from=self.context_from.get(session.native_id, 0),
                    tip=facts[-1].ref if facts else None, gap=None, summary=None, history_version=len(facts),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        def _sig(page):
            return [(t.id, t.kind, t.source, t.started_at, t.in_context, len(t.entries)) for t in page.transcript.turns]

        for named_preamble in (False, True):
            for compacted in (False, True):
                with self.subTest(named_preamble=named_preamble, compacted=compacted):
                    ag, nid = self._make_agent()
                    ad = _PreambleAdapter(self.work / 'native-home')
                    lead_fact = RowFact(
                        position='0', ref='pre0' if named_preamble else None,
                        kind='system', label='meta', at='2026-12-14T00:00:00Z',
                    )
                    base_facts = [
                        lead_fact,
                        RowFact(position='1', ref='p1', kind='user', label='prompt', at='2026-12-14T00:01:00Z'),
                        RowFact(position='2', ref='r1', kind='assistant', label='reply', at='2026-12-14T00:01:05Z'),
                    ]
                    rows_in = [
                        *(
                            [NormalizedRowRecord(native_row='pre0', turn_id='preamble', entries=())]
                            if named_preamble else []
                        ),
                        NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),
                        NormalizedRowRecord(native_row='r1', turn_id='p1', entries=(_text_entry('yes', ref='r1'),)),
                    ]
                    turns_in = [
                        NormalizedTurnMeta(id='preamble', kind='preamble', source='harness',
                                           source_harness='claude', started_at='2026-12-14T00:00:00Z'),
                        NormalizedTurnMeta(id='p1', kind='prompt', source='person',
                                           source_harness='claude', started_at='2026-12-14T00:01:00Z'),
                    ]
                    if compacted:
                        base_facts.extend([
                            RowFact(position='3', ref='cp1', kind='system', label='compaction', at='2026-12-14T00:02:00Z'),
                            # Trailing ID-less row after compaction (Claude 'mode' row) before the next prompt:
                            # after clean-up leaves from cp1 on, groups[0] is [cp1, mode(None)] (owned by p1),
                            # so the stored opening preamble must STILL be recovered!
                            RowFact(position='3b', ref=None, kind='system', label='meta'),
                            RowFact(position='4', ref='p2', kind='user', label='prompt', at='2026-12-14T00:03:00Z'),
                        ])
                        rows_in.extend([
                            NormalizedRowRecord(native_row='cp1', turn_id='p1', entries=(
                                nt.Entry(body=nt.Compaction(trigger='harness', summary='so far'), role='harness', ref='cp1'),
                            )),
                            NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('on', ref='p2'),)),
                        ])
                        turns_in.append(NormalizedTurnMeta(id='p2', kind='prompt', source='person',
                                                           source_harness='claude', started_at='2026-12-14T00:03:00Z'))
                    ad.views[nid] = tuple(base_facts)
                    ad.context_from[nid] = 3 if compacted else 0
                    ad.queue(nid, NormalizeIncrementalResult(turns=tuple(turns_in), rows=tuple(rows_in), state={'s': 1}))
                    with patch('multiverse.harnesses.load', return_value=ad):
                        expected = [
                            ('preamble', 'preamble', 'harness', '2026-12-14T00:00:00Z', not compacted, 0),
                            ('p1', 'prompt', 'person', '2026-12-14T00:01:00Z', True, 3 if compacted else 2),
                            *([('p2', 'prompt', 'person', '2026-12-14T00:03:00Z', True, 1)] if compacted else []),
                        ]
                        self.assertEqual(_sig(normalization.read_normalized(self.root, ag)), expected)
                        # Clean-up removes opening block (and for compacted, leaves from cp1 on).
                        ad.views[nid] = tuple(base_facts[3:] if compacted else base_facts[1:])
                        ad.context_from[nid] = 0
                        self.assertEqual(_sig(normalization.read_normalized(self.root, ag)), expected)
                        if compacted:
                            # Clean-up leaving a leading anonymous row ahead of cp1 ([mode(None), cp1, ...]):
                            # _build_combined_view_turns claims cp1 into p1 and drops the anonymous prefix,
                            # so the stored opening preamble must still be recovered first.
                            ad.views[nid] = (RowFact(position='2b', ref=None, kind='system', label='meta'), *base_facts[3:])
                            self.assertEqual(_sig(normalization.read_normalized(self.root, ag)), expected)
                            ad.views[nid] = tuple(base_facts[3:])
                        # Native file gone: store-only read matches order, started_at, and in_context.
                        ad.absent.add(nid)
                        self.assertEqual(_sig(normalization.read_normalized(self.root, ag)), expected)

                        # Single-sync fork whose named rows are all matched_rows (no new rows) and declares its
                        # own opening preamble must also place 'preamble' first with matching in_context.
                        if not named_preamble:
                            ad.absent.discard(nid)
                            nid_fork = str(uuid4())
                            props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
                            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_fork})
                            ad.views[nid_fork] = tuple(base_facts)
                            ad.context_from[nid_fork] = 3 if compacted else 0
                            matched_ids = tuple(f.ref for f in base_facts if f.ref is not None)
                            ad.queue(nid_fork, NormalizeIncrementalResult(
                                matched_rows=matched_ids,
                                matched_row_turns={r: ('p2' if r == 'p2' else 'p1') for r in matched_ids},
                                turns=(NormalizedTurnMeta(id='preamble', kind='preamble', source='harness',
                                                          source_harness='claude', started_at='2026-12-14T00:00:00Z'),),
                                state={'f': 1},
                            ))
                            self.assertEqual(_sig(normalization.read_normalized(self.root, ag)), expected)
                            ad.views[nid_fork] = tuple(base_facts[3:] if compacted else base_facts[1:])
                            ad.context_from[nid_fork] = 0
                            self.assertEqual(_sig(normalization.read_normalized(self.root, ag)), expected)
                            ad.absent.add(nid_fork)
                            self.assertEqual(_sig(normalization.read_normalized(self.root, ag)), expected)

        # A view whose opening group is already 'preamble' with named rows (Codex rollout shape:
        # session_meta row has turn_id=None, later row belongs to t1, and stored preamble metadata
        # has no started_at and no turn_id='preamble' rows) must NOT treat the rowless stored
        # preamble as vanished and lose the view preamble's started_at.
        ag_cx, nid_cx = self._make_agent()
        ad_cx = _PreambleAdapter(self.work / 'native-home')
        ad_cx.views[nid_cx] = (
            RowFact(position='0', ref='m0', kind='system', label='meta', at='2026-10-26T00:03:42.611Z'),
            RowFact(position='1', ref='r1', kind='other', label='context'),
        )
        ad_cx.queue(nid_cx, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='preamble', kind='preamble', source='harness',
                                      source_harness='codex', source_format='codex-jsonl'),),
            rows=(
                NormalizedRowRecord(native_row='m0', turn_id=None, entries=()),
                NormalizedRowRecord(native_row='r1', turn_id='t1', entries=(_text_entry('ctx', ref='r1'),)),
            ),
            state={'cx': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_cx):
            cx_page = normalization.read_normalized(self.root, ag_cx)
            self.assertEqual(_sig(cx_page), [('preamble', 'preamble', 'harness', '2026-10-26T00:03:42.611Z', True, 1)])

        # A session with NO declared preamble record must never invent one.
        ag_none, nid_none = self._make_agent()
        ad_none = _PreambleAdapter(self.work / 'native-home')
        ad_none.views[nid_none] = (RowFact(position='0', ref='p1', kind='user', label='prompt'),)
        ad_none.queue(nid_none, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('only', ref='p1'),)),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_none):
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag_none).transcript.turns], ['p1'])
            ad_none.absent.add(nid_none)
            self.assertEqual([t.id for t in normalization.read_normalized(self.root, ag_none).transcript.turns], ['p1'])

    def test_entry_place_v2_rules_1_to_7_and_written_remap(self):
        """Entry-place v3 rules 1-7: own-row entries, result links (answers/in_call_turn/rewound-call/before-call), two-row updates with owner tie-break, same-row latest refresh, compaction kept filter, session_ord ordering, and written-session call_row remap."""
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView

        class _V2Adapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home, family='claude')
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.histories: dict[str, tuple[int, ...]] = {}
                self.context_from: dict[str, int] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(
                            state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                rows = self.views[session.native_id]
                hist = self.histories.get(session.native_id, tuple(range(len(rows))))
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=rows, history=hist, context_from=self.context_from.get(session.native_id, 0),
                    tip=rows[hist[-1]].ref if hist else None, gap=None, summary=None, history_version=len(rows),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        def _call(cid: str, *, ref: str, unanswered: bool = True, desc: str = 'run') -> nt.Entry:
            return nt.Entry(
                body=nt.ToolCall(call_id=cid, arguments=nt.RunScriptArgs(source=desc), unanswered=unanswered),
                role='assistant', ref=ref,
            )

        def _res(cid: str, text: str, *, ref: str) -> nt.Entry:
            return nt.Entry(
                body=nt.ToolResult(
                    call_id=cid, tool='run_script',
                    content=(nt.TextPart(text=text),),
                    detail=nt.RunScriptDetail(outcome='completed'),
                ),
                role='harness', ref=ref,
            )

        # 1. Rules 1, 2, 5, 7: in_call_turn=True moves result into call turn keeping own in_context across compaction;
        #    in_call_turn=False (Codex shape) answers call while staying in own turn; answers=False (notify shape)
        #    never answers; two results in one row with sparse parts=(2, 5) drop only the rewound call's result;
        #    result-before-call stands immediately after its call.
        ag, nid = self._make_agent()
        ad = _V2Adapter(self.work / 'native-home')
        facts = (
            RowFact(position='0', ref='p1', kind='user', label='prompt'),
            RowFact(position='1', ref='r_calls', kind='assistant', label='other'),
            RowFact(position='2', ref='r_res_before', kind='user', label='other'),
            RowFact(position='3', ref='r_call_after', kind='assistant', label='other'),
            RowFact(position='4', ref='r_c1', kind='assistant', label='other'),
            RowFact(position='5', ref='r_c2', kind='assistant', label='other'),
            RowFact(position='6', ref='r_comp', kind='system', label='compaction'),
            RowFact(position='7', ref='p2', kind='user', label='prompt'),
            RowFact(position='8', ref='r_late_ict', kind='user', label='other'),
            RowFact(position='9', ref='r_codex_res', kind='user', label='other'),
            RowFact(position='10', ref='r_notify', kind='user', label='other'),
            RowFact(position='11', ref='r_both', kind='user', label='other'),
        )
        ad.views[nid] = facts
        ad.context_from[nid] = 6  # r_comp onward in context
        ad.queue(nid, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='p1', kind='prompt', source='person', source_harness='claude'),
                NormalizedTurnMeta(id='p2', kind='prompt', source='person', source_harness='claude'),
            ),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),
                NormalizedRowRecord(
                    native_row='r_calls', turn_id='p1',
                    parts=(1, 3, 7),
                    entries=(
                        _call('c_ict', ref='r_calls'),
                        _call('c_codex', ref='r_calls'),
                        _call('c_notify', ref='r_calls'),
                    ),
                ),
                NormalizedRowRecord(native_row='r_res_before', turn_id='p1', entries=()),
                NormalizedRowRecord(native_row='r_call_after', turn_id='p1', entries=(_call('c_after', ref='r_call_after'),)),
                NormalizedRowRecord(native_row='r_c1', turn_id='p1', entries=(_call('c1', ref='r_c1'),)),
                NormalizedRowRecord(native_row='r_c2', turn_id='p1', entries=(_call('c2', ref='r_c2'),)),
                NormalizedRowRecord(native_row='r_comp', turn_id='p1', entries=(
                    nt.Entry(body=nt.Compaction(trigger='harness', summary='mid'), role='harness', ref='r_comp'),
                )),
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('second', ref='p2'),)),
                NormalizedRowRecord(
                    native_row='r_late_ict', turn_id='p2',
                    entries=(_res('c_ict', 'ok-ict', ref='r_late_ict'),),
                    result_links={0: NormalizedResultLink(call_row='r_calls', answers=True, in_call_turn=True)},
                ),
                NormalizedRowRecord(
                    native_row='r_codex_res', turn_id='p2',
                    entries=(_res('c_codex', 'ok-codex', ref='r_codex_res'),),
                    result_links={0: NormalizedResultLink(call_row='r_calls', answers=True, in_call_turn=False)},
                ),
                NormalizedRowRecord(
                    native_row='r_notify', turn_id='p2',
                    entries=(_res('c_notify', 'tick', ref='r_notify'),),
                    result_links={0: NormalizedResultLink(call_row='r_calls', answers=False, in_call_turn=False)},
                ),
                NormalizedRowRecord(
                    native_row='r_both', turn_id='p2',
                    parts=(2, 5),
                    entries=(
                        _res('c1', 'out1', ref='r_both'),
                        _res('c2', 'out2', ref='r_both'),
                    ),
                    result_links={
                        2: NormalizedResultLink(call_row='r_c1', answers=True, in_call_turn=True),
                        5: NormalizedResultLink(call_row='r_c2', answers=True, in_call_turn=True),
                    },
                ),
            ),
            updates=(
                # Result stored BEFORE its call: shown when r_call_after arrives, must stand right after c_after.
                NormalizedEntryUpdate(
                    native_row='r_res_before', part_index=0, turn_id='p1',
                    entry=_res('c_after', 'early-res', ref='r_res_before'),
                    caused_by_row='r_call_after',
                    result_link=NormalizedResultLink(call_row='r_call_after', answers=True, in_call_turn=True),
                ),
            ),
            state={'s': 1},
        ))

        def _turn_entries_sig(page):
            out = {}
            for t in page.transcript.turns:
                items = []
                for e in t.entries:
                    if isinstance(e.body, nt.ToolCall):
                        items.append(('call', e.body.call_id, e.body.unanswered, e.in_context))
                    elif isinstance(e.body, nt.ToolResult):
                        items.append(('res', e.body.call_id, e.body.content[0].text, e.in_context))
                    else:
                        items.append((e.kind, e.ref, e.in_context))
                out[t.id] = items
            return out

        with patch('multiverse.harnesses.load', return_value=ad):
            view_sig = _turn_entries_sig(normalization.read_normalized(self.root, ag))
            ad.absent.add(nid)
            store_sig = _turn_entries_sig(normalization.read_normalized(self.root, ag))
            ad.absent.discard(nid)
            self.assertEqual(view_sig, store_sig)
            self.assertEqual(view_sig['p1'], [
                ('prompt', 'p1', False),
                ('call', 'c_ict', False, False),
                ('call', 'c_codex', False, False),      # answered by cross-turn in_call_turn=False result
                ('call', 'c_notify', True, False),      # answers=False never clears unanswered
                ('call', 'c_after', False, False),
                ('res', 'c_after', 'early-res', False), # result-before-call stands immediately AFTER c_after
                ('call', 'c1', False, False),
                ('call', 'c2', False, False),
                ('compaction', 'r_comp', True),
                ('res', 'c_ict', 'ok-ict', True),       # pulled into p1, keeps own row's in_context=True (Rule 7)
                ('res', 'c1', 'out1', True),
                ('res', 'c2', 'out2', True),
            ])
            self.assertEqual(view_sig['p2'], [
                ('prompt', 'p2', True),
                ('res', 'c_codex', 'ok-codex', True),   # stayed in p2 (in_call_turn=False)
                ('res', 'c_notify', 'tick', True),      # stayed in p2
            ])

            # Rewind r_c1 off history (keeping r_both and r_c2 active): c1's result is dropped, c2's stays!
            ad.histories[nid] = (0, 1, 2, 3, 5, 6, 7, 8, 9, 10, 11)
            ad.context_from[nid] = 5  # r_comp is now index 5 in history
            ad.queue(nid, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(off_rows=('r_c1',)),),
                state={'s': 2},
            ))
            rew_view = _turn_entries_sig(normalization.read_normalized(self.root, ag))
            ad.absent.add(nid)
            rew_store = _turn_entries_sig(normalization.read_normalized(self.root, ag))
            ad.absent.discard(nid)
            self.assertEqual(rew_view, rew_store)
            self.assertNotIn(('res', 'c1', 'out1', True), rew_view['p1'])
            self.assertIn(('res', 'c2', 'out2', True), rew_view['p1'])

            # Written session remap: call_row on written_link maps to target written call row, and a post-write
            # result answering a written unanswered call (c_notify) clears unanswered and pulls into call's turn.
            nid_w = str(uuid4())
            write_res = NormalizeWriteResult(
                native_id=nid_w,
                files=(NormalizedFile(path='w.jsonl', content=b'{}'),),
                written=NormalizedWriteBoundary(
                    through='w_end',
                    rows=(
                        WrittenRowLink(native_row='w_p1', turn_index=0, entry_index=0, turn_ref='w_p1', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_calls', turn_index=0, entry_index=1, turn_ref='w_p1', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_calls', turn_index=0, entry_index=2, turn_ref='w_p1', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_calls', turn_index=0, entry_index=3, turn_ref='w_p1', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_c_after', turn_index=0, entry_index=4, turn_ref='w_p1', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_r_after', turn_index=0, entry_index=5, turn_ref='w_p1', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_c2', turn_index=0, entry_index=6, turn_ref='w_p1', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_comp', turn_index=0, entry_index=7, turn_ref='w_p1', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_r_ict', turn_index=0, entry_index=8, turn_ref='w_p1', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_r_c2', turn_index=0, entry_index=9, turn_ref='w_p1', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_p2', turn_index=1, entry_index=0, turn_ref='w_p2', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_r_codex', turn_index=1, entry_index=1, turn_ref='w_p2', turn_kind='prompt'),
                        WrittenRowLink(native_row='w_end', turn_index=1, entry_index=2, turn_ref='w_p2', turn_kind='prompt'),
                    ),
                ),
            )
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid,
                target_harness='claude', write_result=write_res,
            )
            props = json.loads((ag / 'properties.json').read_text(encoding='utf-8'))
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w})
            ad.views[nid_w] = (
                RowFact(position='0', ref='w_p1', kind='user', label='prompt'),
                RowFact(position='1', ref='w_calls', kind='assistant', label='other'),
                RowFact(position='2', ref='w_c_after', kind='assistant', label='other'),
                RowFact(position='3', ref='w_r_after', kind='user', label='other'),
                RowFact(position='4', ref='w_c2', kind='assistant', label='other'),
                RowFact(position='5', ref='w_comp', kind='system', label='compaction'),
                RowFact(position='6', ref='w_r_ict', kind='user', label='other'),
                RowFact(position='7', ref='w_r_c2', kind='user', label='other'),
                RowFact(position='8', ref='w_p2', kind='user', label='prompt'),
                RowFact(position='9', ref='w_r_codex', kind='user', label='other'),
                RowFact(position='10', ref='w_end', kind='user', label='other'),
                RowFact(position='11', ref='w_ans_notify', kind='user', label='other'),
            )
            ad.context_from[nid_w] = 5
            ad.queue(nid_w, NormalizeIncrementalResult(
                    rows=(
                    NormalizedRowRecord(
                        native_row='w_ans_notify', turn_id='w_p2',
                        entries=(_res('c_notify', 'done-after-write', ref='w_ans_notify'),),
                        result_links={0: NormalizedResultLink(call_row='w_calls', answers=True, in_call_turn=True)},
                    ),
                ),
                state={'w': 1},
            ))
            w_view = _turn_entries_sig(normalization.read_normalized(self.root, ag))
            ad.absent.add(nid_w)
            w_store = _turn_entries_sig(normalization.read_normalized(self.root, ag))
            ad.absent.discard(nid_w)
            self.assertEqual(w_view, w_store)
            self.assertIn(('call', 'c_notify', False, False), w_view['w_p1'])
            self.assertIn(('res', 'c_notify', 'done-after-write', True), w_view['w_p1'])
            self.assertIn(('call', 'c_ict', False, False), w_view['w_p1'])

        # 2. Rule 3 (two-row shared updates + differing-content owner tie-break across 3-hop fork chain),
        #    Rule 4 (same-row latest refresh), compaction kept filter, and session_ord store-only order/tip.
        ag2, nid_a = self._make_agent()
        nid_b, nid_c = str(uuid4()), str(uuid4())
        props2 = json.loads((ag2 / 'properties.json').read_text(encoding='utf-8'))
        ad2 = _V2Adapter(self.work / 'native-home')
        # A stores p1, r_call (bare), r_bg (running -> done via Rule 4 same-row refresh).
        ad2.views[nid_a] = (
            RowFact(position='0', ref='p1', kind='user', label='prompt'),
            RowFact(position='1', ref='r_call', kind='assistant', label='other'),
            RowFact(position='2', ref='r_bg', kind='user', label='other'),
        )
        ad2.queue(nid_a, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person', source_harness='claude'),),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('hi', ref='p1'),)),
                NormalizedRowRecord(native_row='r_call', turn_id='p1', entries=(_call('cx', ref='r_call', desc='bare'),)),
                NormalizedRowRecord(native_row='r_bg', turn_id='p1', entries=(_res('bg1', 'running', ref='r_bg'),)),
            ),
            updates=(
                NormalizedEntryUpdate(
                    native_row='r_bg', part_index=0,
                    entry=_res('bg1', 'still-running', ref='r_bg'), caused_by_row='r_bg',
                ),
                NormalizedEntryUpdate(
                    native_row='r_bg', part_index=0,
                    entry=_res('bg1', 'finished', ref='r_bg'), caused_by_row='r_bg',
                ),
            ),
            state={'a': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            page_a0 = normalization.read_normalized(self.root, ag2)
            # Rule 4: latest same-row revision wins ('finished', not 'running').
            self.assertEqual(page_a0.transcript.turns[0].entries[2].body.content[0].text, 'finished')

            # Fork B copies p1, r_call, r_bg; adds r_cause (updating r_call to 'from-B'), r_comp (with kept=[b_bang, synth]),
            # b_bang (B's own row), and r_late_shared (stored by B BEFORE A stores r_mid_a!).
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_b})
            ad2.views[nid_b] = (
                *ad2.views[nid_a],
                RowFact(position='3', ref='r_cause', kind='user', label='other'),
                RowFact(position='4', ref='r_comp', kind='system', label='compaction'),
                RowFact(position='5', ref='b_bang', kind='user', label='other'),
                RowFact(position='6', ref='r_late_shared', kind='assistant', label='other'),
            )
            ad2.queue(nid_b, NormalizeIncrementalResult(
                    matched_rows=('p1', 'r_call', 'r_bg'),
                    matched_row_turns={'p1': 'p1', 'r_call': 'p1', 'r_bg': 'p1'},
                rows=(
                    NormalizedRowRecord(native_row='r_cause', turn_id='p1', entries=()),
                    NormalizedRowRecord(native_row='r_comp', turn_id='p1', entries=(
                        nt.Entry(
                            body=nt.Compaction(
                                trigger='harness', summary='c',
                                kept=(
                                    _prompt_entry('bang', ref='b_bang'),
                                    _prompt_entry('synthetic', ref='synth_not_stored'),
                                ),
                            ),
                            role='harness', ref='r_comp',
                        ),
                    )),
                    NormalizedRowRecord(native_row='b_bang', turn_id='p1', entries=(_text_entry('bang-out', ref='b_bang'),)),
                    NormalizedRowRecord(native_row='r_late_shared', turn_id='p1', entries=(_text_entry('shared-tail', ref='r_late_shared'),)),
                ),
                updates=(
                    NormalizedEntryUpdate(
                        native_row='r_call', part_index=0,
                        entry=_call('cx', ref='r_call', desc='from-B'), caused_by_row='r_cause',
                    ),
                ),
                state={'b': 1},
            ))
            page_b = normalization.read_normalized(self.root, ag2)
            self.assertEqual(page_b.transcript.turns[0].entries[1].body.arguments.source, 'from-B')
            comp_b = next(e for e in page_b.transcript.turns[0].entries if e.kind == 'compaction')
            self.assertEqual([k.ref for k in comp_b.body.kept], ['b_bang', 'synth_not_stored'])

            # Original A now adds r_mid_a (higher global row_seq than B's r_late_shared!), matches r_cause, r_comp,
            # r_late_shared (NOT b_bang!), AND emits a conflicting Rule 3 update on (r_call, 0, r_cause) -> 'from-A'
            # to verify differing-content owner tie-break.
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_a})
            ad2.views[nid_a] = (
                RowFact(position='0', ref='p1', kind='user', label='prompt'),
                RowFact(position='1', ref='r_call', kind='assistant', label='other'),
                RowFact(position='2', ref='r_bg', kind='user', label='other'),
                RowFact(position='3', ref='r_cause', kind='user', label='other'),
                RowFact(position='4', ref='r_comp', kind='system', label='compaction'),
                RowFact(position='5', ref='r_mid_a', kind='assistant', label='other'),
                RowFact(position='6', ref='r_late_shared', kind='assistant', label='other'),
            )
            ad2.queue(nid_a, NormalizeIncrementalResult(
                    matched_rows=('r_cause', 'r_comp'),
                    matched_row_turns={'r_cause': 'p1', 'r_comp': 'p1'},
                rows=(
                    NormalizedRowRecord(native_row='r_mid_a', turn_id='p1', entries=(_text_entry('mid-a', ref='r_mid_a'),)),
                ),
                updates=(
                    NormalizedEntryUpdate(
                        native_row='r_call', part_index=0,
                        entry=_call('cx', ref='r_call', desc='from-A'), caused_by_row='r_cause',
                    ),
                ),
                state={'a': 2},
                has_more=True,
            ), NormalizeIncrementalResult(
                    matched_rows=('r_late_shared',),
                    matched_row_turns={'r_late_shared': 'p1'},
                state={'a': 3},
            ))
            page_a_view = normalization.read_normalized(self.root, ag2)
            ad2.absent.add(nid_a)
            page_a_store = normalization.read_normalized(self.root, ag2)
            page_a_tip = normalization.read_normalized(self.root, ag2, tip='r_mid_a')
            ad2.absent.discard(nid_a)
            # Rule 3 tie-break: A picks 'from-A' (its own update), while B still picks 'from-B'.
            self.assertEqual(page_a_view.transcript.turns[0].entries[1].body.arguments.source, 'from-A')
            self.assertEqual(page_a_store.transcript.turns[0].entries[1].body.arguments.source, 'from-A')
            # Compaction kept filter: A drops B's b_bang (stored in B, not active in A) and keeps synth_not_stored.
            comp_a = next(e for e in page_a_view.transcript.turns[0].entries if e.kind == 'compaction')
            self.assertEqual([k.ref for k in comp_a.body.kept], ['synth_not_stored'])
            comp_a_s = next(e for e in page_a_store.transcript.turns[0].entries if e.kind == 'compaction')
            self.assertEqual([k.ref for k in comp_a_s.body.kept], ['synth_not_stored'])
            # session_ord ordering: store-only puts r_mid_a BEFORE r_late_shared even though r_late_shared has lower row_seq!
            self.assertEqual(
                [e.ref for e in page_a_store.transcript.turns[0].entries],
                ['p1', 'r_call', 'r_bg', 'r_comp', 'r_mid_a', 'r_late_shared'],
            )
            # Store-only tip at r_mid_a must stop at r_mid_a and NOT leak r_late_shared!
            self.assertEqual(
                [e.ref for e in page_a_tip.transcript.turns[0].entries],
                ['p1', 'r_call', 'r_bg', 'r_comp', 'r_mid_a'],
            )

            # Fork C from B (3rd hop: concrete owner of r_call is A, direct copy parent of r_cause is B):
            # C must inherit B's copy of r_cause via from_nid -> reads 'from-B', NOT 'from-A'!
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_c})
            ad2.views[nid_c] = (
                RowFact(position='0', ref='p1', kind='user', label='prompt'),
                RowFact(position='1', ref='r_call', kind='assistant', label='other'),
                RowFact(position='2', ref='r_bg', kind='user', label='other'),
                RowFact(position='3', ref='r_cause', kind='user', label='other'),
                RowFact(position='4', ref='b_bang', kind='user', label='other'),
            )
            ad2.queue(nid_c, NormalizeIncrementalResult(
                    matched_rows=('p1', 'r_call', 'r_bg', 'r_cause', 'b_bang'),
                    matched_row_turns={'p1': 'p1', 'r_call': 'p1', 'r_bg': 'p1', 'r_cause': 'p1', 'b_bang': 'p1'},
                state={'c': 1},
            ))
            page_c = normalization.read_normalized(self.root, ag2)
            self.assertEqual(page_c.transcript.turns[0].entries[1].body.arguments.source, 'from-B')

            # Rule 8 per-compaction exception: a compaction mv2 wrote keeps its source-conversation kept ref
            # (b_bang), while a later native compaction in the SAME written session IS filtered by Rule 8!
            nid_wb = str(uuid4())
            normalized_store.record_written_session(
                ag2, source_harness='claude', source_native_id=nid_b, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_wb,
                    files=(NormalizedFile(path='wb.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='wb_tail',
                        rows=(
                            WrittenRowLink(native_row='wb_p1', turn_index=0, entry_index=0, turn_ref='wb_p1', turn_kind='prompt'),
                            WrittenRowLink(native_row='wb_comp', turn_index=0, entry_index=3, turn_ref='wb_p1', turn_kind='prompt'),
                            WrittenRowLink(native_row='wb_tail', turn_index=0, entry_index=5, turn_ref='wb_p1', turn_kind='prompt'),
                        ),
                    ),
                ),
            )
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_wb})
            ad2.views[nid_wb] = (
                RowFact(position='0', ref='wb_p1', kind='user', label='prompt'),
                RowFact(position='1', ref='wb_comp', kind='system', label='compaction'),
                RowFact(position='2', ref='wb_tail', kind='assistant', label='other'),
                RowFact(position='3', ref='wb_own_comp', kind='system', label='compaction'),
            )
            ad2.queue(nid_wb, NormalizeIncrementalResult(
                    rows=(
                    NormalizedRowRecord(native_row='wb_own_comp', turn_id='wb_p1', entries=(
                        nt.Entry(
                            body=nt.Compaction(
                                trigger='harness', summary='later-native',
                                kept=(
                                    _prompt_entry('from-other', ref='b_bang'),
                                    _prompt_entry('synth2', ref='synth_new'),
                                ),
                            ),
                            role='harness', ref='wb_own_comp',
                        ),
                    )),
                ),
                state={'wb': 1},
            ))
            page_wb = normalization.read_normalized(self.root, ag2)
            with self.subTest('a written link uses the source fork version and ignores post-write source revisions'):
                # Append a post-write in-place revision on B's r_bg; B must see 'post-write-B', while WB
                # stays frozen at write time ('finished' on r_bg and 'from-B' on r_call).
                write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_b})
                ad2.queue(nid_b, NormalizeIncrementalResult(
                    updates=(NormalizedEntryUpdate(
                        native_row='r_bg', part_index=0,
                        entry=_res('bg1', 'post-write-B', ref='r_bg'), caused_by_row='r_bg',
                    ),),
                    state={'b': 2},
                ))
                page_b_after = normalization.read_normalized(self.root, ag2)
                b_bg = next(e for t in page_b_after.transcript.turns for e in t.entries
                            if isinstance(e.body, nt.ToolResult) and e.ref == 'r_bg')
                self.assertEqual(b_bg.body.content[0].text, 'post-write-B')
                write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_wb})
                page_wb = normalization.read_normalized(self.root, ag2)
                written_call = next(e for t in page_wb.transcript.turns for e in t.entries
                                    if isinstance(e.body, nt.ToolCall) and e.body.call_id == 'cx')
                written_bg = next(e for t in page_wb.transcript.turns for e in t.entries
                                  if isinstance(e.body, nt.ToolResult) and e.ref == 'r_bg')
                self.assertEqual(written_call.body.arguments.source, 'from-B')
                self.assertEqual(written_bg.body.content[0].text, 'finished')
            ad2.absent.add(nid_wb)
            page_wb_store = normalization.read_normalized(self.root, ag2)
            ad2.absent.discard(nid_wb)
            written_call_store = next(e for t in page_wb_store.transcript.turns for e in t.entries
                                      if isinstance(e.body, nt.ToolCall) and e.body.call_id == 'cx')
            written_bg_store = next(e for t in page_wb_store.transcript.turns for e in t.entries
                                    if isinstance(e.body, nt.ToolResult) and e.ref == 'r_bg')
            self.assertEqual(written_call_store.body.arguments.source, 'from-B')
            self.assertEqual(written_bg_store.body.content[0].text, 'finished')
            for pg_wb in (page_wb, page_wb_store):
                comps_wb = [e for e in pg_wb.transcript.turns[0].entries if e.kind == 'compaction']
                self.assertEqual(len(comps_wb), 2)
                # Written compaction keeps source ref 'b_bang' and 'synth_not_stored'.
                self.assertEqual([k.ref for k in comps_wb[0].body.kept], ['b_bang', 'synth_not_stored'])
                # Later native compaction in the same written session filters out stored foreign ref 'b_bang'.
                self.assertEqual([k.ref for k in comps_wb[1].body.kept], ['synth_new'])


    def test_v32_store_dir_coexistence_legacy_cursors_row_order_and_lazy_known(self):
        """v3.2 builds normalized-2/ cleanly beside a locked legacy normalized/ dir, rejects legacy v1 stored cursors with rewritten(resume=None) after scope checks, preserves interleaved shared/own batch file order via row_order, orders post-write causes after pre-write source causes, and resolves known_rows lazily without streaming log.jsonl."""
        import fcntl
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView
        from multiverse.runtime import normalized_index

        class _V32Adapter(FakeIncrementalAdapter):
            def __init__(self, home: Path):
                super().__init__(home, family='claude')
                self.views: dict[str, tuple[RowFact, ...]] = {}
                self.histories: dict[str, tuple[int, ...]] = {}
                self.absent: set[str] = set()

            def transcript_view(self, session, *, tip=None, reader=None):
                if session.native_id in self.absent:
                    return TranscriptView(
                        source=TranscriptSource(
                            state='unavailable', home=self.home, reason='gone', retry=False, native_absent=True),
                        rows=(), history=(), context_from=0, tip=None, gap=None, summary=None, history_version=0,
                    )
                rows = self.views[session.native_id]
                hist = self.histories.get(session.native_id, tuple(range(len(rows))))
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=self.home, format='v', version='1'),
                    rows=rows, history=hist, context_from=0,
                    tip=rows[hist[-1]].ref if hist else None, gap=None, summary=None, history_version=len(rows),
                )

            def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
                return [{} for _ in indexes]

            def transcript_readable(self, session, *, reader=None):
                return session.native_id not in self.absent

        # 1. Coexistence with legacy normalized/ while v1 .store.lock is held exclusively, plus legacy cursors.
        ag, nid = self._make_agent()
        legacy_dir = ag / 'normalized'
        legacy_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        legacy_reg_path = legacy_dir / 'conversations.json'
        legacy_payload = {'schema': 1, 'sessions': {f'claude:{nid}': str(uuid4())}, 'conversations': {}}
        write_json(legacy_reg_path, legacy_payload)
        legacy_lock_fd = os.open(legacy_dir / '.store.lock', os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(legacy_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ad = _V32Adapter(self.work / 'native-home')
            ad.views[nid] = (
                RowFact(position='0', ref='r1', kind='user', label='prompt'),
                RowFact(position='1', ref='r2', kind='user', label='prompt'),
            )
            ad.queue(nid, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='r1', kind='prompt', source='person', source_harness='claude'),
                    NormalizedTurnMeta(id='r2', kind='prompt', source='person', source_harness='claude'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('one', ref='r1'),)),
                    NormalizedRowRecord(native_row='r2', turn_id='r2', entries=(_prompt_entry('two', ref='r2'),)),
                ),
                state={'s': 1},
            ))
            with patch('multiverse.harnesses.load', return_value=ad):
                page1 = normalization.read_normalized(self.root, ag, limit=1)
                self.assertEqual([t.id for t in page1.transcript.turns], ['r1'])
                # Legacy normalized/ is completely untouched while normalized-2/ holds the new schema-2 store.
                self.assertEqual(read_json(legacy_reg_path), legacy_payload)
                self.assertEqual(
                    read_json(ag / normalized_store.STORE_DIR / 'conversations.json')['schema'],
                    normalized_store.STORE_SCHEMA,
                )
                # Ordinary native mv2-row-v1 cursor stays readable.
                page2 = normalization.read_normalized(self.root, ag, after=page1.next, limit=1)
                self.assertEqual([t.id for t in page2.transcript.turns], ['r2'])

                # Both legacy v1 stored cursor families validate scope and raise Changed('rewritten', resume=None).
                u_id = read_json(self.root / 'universe.json')['id']
                a_id = ag.name
                gen = page1.generation
                v1_norm_cur = transcripts._pack('mv2-norm-v1:', {'u': u_id, 'a': a_id, 'g': gen, 't': 'r1', 'e': 'after'})
                v1_norm_other_agent = transcripts._pack('mv2-norm-v1:', {'u': u_id, 'a': str(uuid4()), 'g': gen, 't': 'r1', 'e': 'after'})
                v1_norm_other_gen = transcripts._pack('mv2-norm-v1:', {'u': u_id, 'a': a_id, 'g': 'other-gen', 't': 'r1', 'e': 'after'})
                v1_row_cur = transcripts._pack(transcripts.CURSOR_PREFIX, {
                    'u': u_id, 'a': a_id, 'g': gen, 'p': 'norm:1:0', 'r': 'r1', 'h': True, 's': 'after', 't': 'r1', 'e': 'after',
                })
                v1_row_other_agent = transcripts._pack(transcripts.CURSOR_PREFIX, {
                    'u': u_id, 'a': str(uuid4()), 'g': gen, 'p': 'norm:1:0', 'r': 'r1', 'h': True, 's': 'after',
                })
                v1_row_other_gen = transcripts._pack(transcripts.CURSOR_PREFIX, {
                    'u': u_id, 'a': a_id, 'g': 'other-gen', 'p': 'norm:1:0', 'r': 'r1', 'h': True, 's': 'after',
                })
                for absent in (False, True):
                    if absent:
                        ad.absent.add(nid)
                    else:
                        ad.absent.discard(nid)
                    for legacy_cur in (v1_norm_cur, v1_row_cur):
                        with self.assertRaises(transcripts.Changed) as cm:
                            normalization.read_normalized(self.root, ag, after=legacy_cur)
                        self.assertEqual(cm.exception.reason, 'rewritten')
                        self.assertIsNone(cm.exception.resume)
                    for wrong_agent in (v1_norm_other_agent, v1_row_other_agent):
                        with self.assertRaises(ValueError):
                            normalization.read_normalized(self.root, ag, after=wrong_agent)
                    for wrong_gen in (v1_norm_other_gen, v1_row_other_gen):
                        with self.assertRaises(transcripts.Changed) as cm:
                            normalization.read_normalized(self.root, ag, after=wrong_gen)
                        self.assertEqual(cm.exception.reason, 'replaced')
                        with self.assertRaises(ValueError):
                            normalization.read_normalized(self.root, ag, after=wrong_gen, generation=gen)
            # Cold/absent path (native file gone before any v2 store exists): still validates scope and returns rewritten(None).
            ag_cold, nid_cold = self._make_agent()
            ad_cold = _V32Adapter(self.work / 'native-home')
            ad_cold.absent.add(nid_cold)
            cold_u = read_json(self.root / 'universe.json')['id']
            cold_gen = transcripts._generation(SessionHandle.from_records(
                read_json(ag_cold / 'properties.json'), read_json(ag_cold / 'runtime.json'), ag_cold))
            with patch('multiverse.harnesses.load', return_value=ad_cold):
                for legacy_cold in (
                    transcripts._pack('mv2-norm-v1:', {'u': cold_u, 'a': ag_cold.name, 'g': cold_gen, 't': 'r1', 'e': 'after'}),
                    transcripts._pack(transcripts.CURSOR_PREFIX, {
                        'u': cold_u, 'a': ag_cold.name, 'g': cold_gen, 'p': 'norm:1:0', 'r': 'r1', 'h': True, 's': 'after',
                    }),
                ):
                    with self.assertRaises(transcripts.Changed) as cm:
                        normalization.read_normalized(self.root, ag_cold, after=legacy_cold)
                    self.assertEqual((cm.exception.reason, cm.exception.resume), ('rewritten', None))
                with self.assertRaises(ValueError):
                    normalization.read_normalized(
                        self.root, ag_cold,
                        after=transcripts._pack('mv2-norm-v1:', {'u': cold_u, 'a': str(uuid4()), 'g': cold_gen, 't': 'r1', 'e': 'after'}),
                    )

        finally:
            os.close(legacy_lock_fd)

        # 2. Interleaved shared/own/shared batch with row_order=('A', 'X', 'B') + lazy known_rows check.
        ag_m, nid_f = self._make_agent()
        nid_o = str(uuid4())
        props_m = read_json(ag_m / 'properties.json')
        ad_m = _V32Adapter(self.work / 'native-home')
        ad_m.views[nid_f] = (
            RowFact(position='0', ref='A', kind='user', label='prompt'),
            RowFact(position='1', ref='B', kind='user', label='prompt'),
        )
        ad_m.queue(nid_f, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='tA', kind='prompt', source='person', source_harness='claude'),
                NormalizedTurnMeta(id='tB', kind='prompt', source='person', source_harness='claude'),
            ),
            rows=(
                NormalizedRowRecord(native_row='A', turn_id='tA', entries=(_prompt_entry('rowA', ref='A'),)),
                NormalizedRowRecord(native_row='B', turn_id='tB', entries=(_prompt_entry('rowB', ref='B'),)),
            ),
            state={'f': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_m):
            normalization.read_normalized(self.root, ag_m)
            # Original O joins with interleaved A(shared), X(own), B(shared) in ONE batch via row_order.
            write_json(ag_m / 'properties.json', {**props_m, 'native_session_id': nid_o})
            ad_m.views[nid_o] = (
                RowFact(position='0', ref='A', kind='user', label='prompt'),
                RowFact(position='1', ref='X', kind='user', label='prompt'),
                RowFact(position='2', ref='B', kind='user', label='prompt'),
            )
            ad_m.queue(nid_o, NormalizeIncrementalResult(
                matched_rows=('A', 'B'),
                matched_row_turns={'A': 'tA', 'B': 'tB'},
                row_order=('A', 'X', 'B'),
                turns=(NormalizedTurnMeta(id='tX', kind='prompt', source='person', source_harness='claude'),),
                rows=(NormalizedRowRecord(native_row='X', turn_id='tX', entries=(_prompt_entry('rowX', ref='X'),)),),
                state={'o': 1},
            ))
            normalization.read_normalized(self.root, ag_m)
            ad_m.absent.add(nid_o)
            o_store = normalization.read_normalized(self.root, ag_m)
            self.assertEqual([t.id for t in o_store.transcript.turns], ['tA', 'tX', 'tB'])
            self.assertEqual([e.ref for t in o_store.transcript.turns for e in t.entries], ['A', 'X', 'B'])
            o_tip_x = normalization.read_normalized(self.root, ag_m, tip='X')
            self.assertEqual([t.id for t in o_tip_x.transcript.turns], ['tA', 'tX'])
            self.assertEqual([e.ref for t in o_tip_x.transcript.turns for e in t.entries], ['A', 'X'])
            ad_m.absent.discard(nid_o)

            with self.subTest('native cleanup keeps session order'):
                original = ad_m.views[nid_o]
                ad_m.views[nid_o] = original[2:]
                try:
                    cleaned = normalization.read_normalized(self.root, ag_m)
                    self.assertEqual([e.ref for t in cleaned.transcript.turns for e in t.entries], ['A', 'X', 'B'])
                finally:
                    ad_m.views[nid_o] = original

            # Lazy known_rows + last_seen_conv_offset: steady-state sync and post-other-write sync of a
            # 2-session conversation NEVER stream log.jsonl via list_all_native_row_targets.
            ad_m.queue(nid_o, NormalizeIncrementalResult(state={'o': 1}))
            with patch.object(
                normalized_index, 'list_all_native_row_targets',
                side_effect=AssertionError('registered multi-session sync must not scan log.jsonl'),
            ):
                sess_o = SessionHandle.from_records(read_json(ag_m / 'properties.json'), read_json(ag_m / 'runtime.json'), ag_m)
                normalized_store.sync_session_slice(self.root, ag_m, ad_m, sess_o)
                # Fork F appends row C; O's next sync sees C via lazy index lookup, still without log scan.
                write_json(ag_m / 'properties.json', {**props_m, 'native_session_id': nid_f})
                ad_m.views[nid_f] = (*ad_m.views[nid_f], RowFact(position='2', ref='C', kind='user', label='prompt'))
                ad_m.queue(nid_f, NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='tC', kind='prompt', source='person', source_harness='claude'),),
                    rows=(NormalizedRowRecord(native_row='C', turn_id='tC', entries=(_prompt_entry('rowC', ref='C'),)),),
                    state={'f': 2},
                ))
                sess_f = SessionHandle.from_records(read_json(ag_m / 'properties.json'), read_json(ag_m / 'runtime.json'), ag_m)
                normalized_store.sync_session_slice(self.root, ag_m, ad_m, sess_f)
                write_json(ag_m / 'properties.json', {**props_m, 'native_session_id': nid_o})
                seen_c_in_known: list[bool] = []
                orig_ni = ad_m.normalize_incremental

                def _probe_c(req, *, reader=None):
                    seen_c_in_known.append('C' in req.known_rows)
                    return orig_ni(req, reader=reader)

                ad_m.queue(nid_o, NormalizeIncrementalResult(state={'o': 1}))
                with patch.object(ad_m, 'normalize_incremental', side_effect=_probe_c):
                    normalized_store.sync_session_slice(self.root, ag_m, ad_m, sess_o)
                self.assertEqual(seen_c_in_known, [True])

            with self.subTest('cross-session cut after X inherits A and X in session order, dropping B'):
                nid_x = str(uuid4())
                write_json(ag_m / 'properties.json', {**props_m, 'native_session_id': nid_x})
                ad_m.views[nid_x] = (
                    RowFact(position='0', ref='A', kind='user', label='prompt'),
                    RowFact(position='1', ref='X', kind='user', label='prompt'),
                    RowFact(position='2', ref='Z', kind='user', label='prompt'),
                )
                ad_m.queue(nid_x, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(source_native_id=nid_o, cut_after_row='X', cut_by_row='Z'),),
                    turns=(NormalizedTurnMeta(id='tZ', kind='prompt', source='person', source_harness='claude'),),
                    rows=(NormalizedRowRecord(native_row='Z', turn_id='tZ', entries=(_prompt_entry('rowZ', ref='Z'),)),),
                    state={'x': 1},
                ))
                try:
                    normalization.read_normalized(self.root, ag_m)
                    ad_m.absent.add(nid_x)
                    x_cut = normalization.read_normalized(self.root, ag_m)
                    self.assertEqual([e.ref for t in x_cut.transcript.turns for e in t.entries], ['A', 'X', 'Z'])
                finally:
                    ad_m.absent.discard(nid_x)
                    write_json(ag_m / 'properties.json', {**props_m, 'native_session_id': nid_o})

            with self.subTest('cut after X drops B even though B was stored first, and keeps fresh row Y'):
                ad_m.views[nid_o] = (
                    *ad_m.views[nid_o][:2],
                    RowFact(position='2', ref='Y', kind='user', label='prompt'),
                )
                ad_m.queue(nid_o, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(cut_after_row='X'),),
                    turns=(NormalizedTurnMeta(id='tY', kind='prompt', source='person', source_harness='claude'),),
                    rows=(NormalizedRowRecord(native_row='Y', turn_id='tY', entries=(_prompt_entry('rowY', ref='Y'),)),),
                    state={'o': 2},
                ))
                normalization.read_normalized(self.root, ag_m)
                ad_m.absent.add(nid_o)
                cut = normalization.read_normalized(self.root, ag_m)
                self.assertEqual([e.ref for t in cut.transcript.turns for e in t.entries], ['A', 'X', 'Y'])

                ad_m.absent.discard(nid_o)

            with self.subTest('a rewind and a newly matched row in the same batch'):
                write_json(ag_m / 'properties.json', {**props_m, 'native_session_id': nid_f})
                fact_q = RowFact(position='3', ref='Q', kind='user', label='prompt')
                ad_m.views[nid_f] = (*ad_m.views[nid_f], fact_q)
                ad_m.queue(nid_f, NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='tQ', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='Q', turn_id='tQ', entries=(_prompt_entry('rowQ', ref='Q'),)),),
                    state={'f': 3},
                ))
                normalization.read_normalized(self.root, ag_m)
                write_json(ag_m / 'properties.json', {**props_m, 'native_session_id': nid_o})
                ad_m.views[nid_o] = (*ad_m.views[nid_o][:2], RowFact(position='2', ref='Q', kind='user', label='prompt'))
                ad_m.queue(nid_o, NormalizeIncrementalResult(
                    rewinds=(NormalizedRewind(cut_after_row='X', cut_by_row='Q'),),
                    matched_rows=('Q',), matched_row_turns={'Q': 'tQ'}, row_order=('Q',), state={'o': 3},
                ))
                normalization.read_normalized(self.root, ag_m)
                ad_m.absent.add(nid_o)
                cut = normalization.read_normalized(self.root, ag_m)
                self.assertEqual([e.ref for t in cut.transcript.turns for e in t.entries], ['A', 'X', 'Q'])

        # 3. Fork of a written session rewound into a written entry with a Rule 3 update caused by fork's prompt
        #    (probe_turn_ref seed 27 shape): post-write cause r1 beats pre-write source cause u_out in BOTH reads.
        ag_w, nid_src = self._make_agent()
        nid_w, nid_fc = str(uuid4()), str(uuid4())
        props_w = read_json(ag_w / 'properties.json')
        ad_w = _V32Adapter(self.work / 'native-home')
        caveat = nt.Entry(body=nt.SessionContext(kind='command', text='caveat'), role='user', ref='u1')
        cmd_full = nt.Entry(body=nt.UserCommand(name='cost', output='Total: 1'), role='user', ref='u1')
        ad_w.views[nid_src] = (
            RowFact(position='0', ref='u1', kind='user', label='prompt'),
            RowFact(position='1', ref='u_out', kind='user', label='other'),
        )
        ad_w.queue(nid_src, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='u1', kind='command', source='person', source_harness='claude'),),
            rows=(
                NormalizedRowRecord(native_row='u1', turn_id='u1', entries=(caveat,)),
                NormalizedRowRecord(native_row='u_out', turn_id='u1', entries=()),
            ),
            updates=(NormalizedEntryUpdate(native_row='u1', part_index=0, entry=cmd_full, caused_by_row='u_out'),),
            state={'src': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_w):
            normalization.read_normalized(self.root, ag_w)
            normalized_store.record_written_session(
                ag_w, source_harness='claude', source_native_id=nid_src, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w,
                    files=(NormalizedFile(path='w.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='w2',
                        rows=(
                            WrittenRowLink(native_row='w1', turn_index=0, entry_index=0, turn_ref='w1', turn_kind='command'),
                            WrittenRowLink(native_row='w2', turn_index=0, entry_index=None, turn_ref='w1', turn_kind='command'),
                        ),
                    ),
                ),
            )
            write_json(ag_w / 'properties.json', {**props_w, 'native_session_id': nid_fc})
            ad_w.views[nid_fc] = (
                RowFact(position='0', ref='w1', kind='user', label='prompt'),
                RowFact(position='1', ref='w2', kind='user', label='other'),
                RowFact(position='2', ref='r1', kind='user', label='prompt'),
            )
            ad_w.histories[nid_fc] = (0, 2)
            caveat_w = nt.Entry(body=nt.SessionContext(kind='command', text='caveat'), role='user', ref='w1')
            ad_w.queue(nid_fc, NormalizeIncrementalResult(
                matched_rows=('w1', 'w2'),
                matched_row_turns={'w1': 'w1', 'w2': 'w1'},
                row_order=('w1', 'w2', 'r1'),
                rewinds=(NormalizedRewind(off_rows=('w2',)),),
                turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person', source_harness='claude'),),
                rows=(NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('instead', ref='r1'),)),),
                updates=(NormalizedEntryUpdate(native_row='w1', part_index=0, entry=caveat_w, caused_by_row='r1'),),
                state={'fc': 1},
            ))
            fc_view = normalization.read_normalized(self.root, ag_w)
            ad_w.absent.add(nid_fc)
            fc_store = normalization.read_normalized(self.root, ag_w)
            ad_w.absent.discard(nid_fc)
            for pg_fc in (fc_view, fc_store):
                self.assertEqual([t.id for t in pg_fc.transcript.turns], ['w1', 'r1'])
                self.assertEqual(pg_fc.transcript.turns[0].entries[0].kind, 'session_context')

        # 4. Written session reusing a source session's row name for a new own row (types.py scopes row IDs
        #    to native_id): B's own row 'step-2' and its model/entries must never alias onto A's 'step-2'
        #    or inherit A's Rule 3 updates or linked results on 'step-2'.
        ag_rn, nid_ra = self._make_agent()
        nid_rb = str(uuid4())
        props_rn = read_json(ag_rn / 'properties.json')
        ad_rn = _V32Adapter(self.work / 'native-home')
        ad_rn.views[nid_ra] = (
            RowFact(position='0', ref='step-1', kind='user', label='prompt'),
            RowFact(position='1', ref='step-2', kind='assistant', label='other'),
            RowFact(position='2', ref='step-3', kind='user', label='other'),
        )
        ad_rn.queue(nid_ra, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='step-1', kind='prompt', source='person', model='m-src'),),
            rows=(
                NormalizedRowRecord(native_row='step-1', turn_id='step-1', entries=(_prompt_entry('src-1', ref='step-1'),)),
                NormalizedRowRecord(native_row='step-2', turn_id='step-1', entries=(_text_entry('src-2-base', ref='step-2'),)),
                NormalizedRowRecord(native_row='step-3', turn_id='step-1', entries=(_text_entry('src-3', ref='step-3'),)),
            ),
            updates=(
                NormalizedEntryUpdate(
                    native_row='step-2', part_index=0,
                    entry=_text_entry('src-2-updated', ref='step-2'), caused_by_row='step-3',
                ),
            ),
            state={'a': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_rn):
            normalization.read_normalized(self.root, ag_rn)
            normalized_store.record_written_session(
                ag_rn, source_harness='claude', source_native_id=nid_ra, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_rb,
                    files=(NormalizedFile(path='rb.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='step-1',
                        rows=(WrittenRowLink(native_row='step-1', turn_index=0, entry_index=0, turn_ref='step-1', turn_kind='prompt'),),
                    ),
                ),
            )
            write_json(ag_rn / 'properties.json', {**props_rn, 'native_session_id': nid_rb})
            ad_rn.views[nid_rb] = (
                RowFact(position='0', ref='step-1', kind='user', label='prompt'),
                RowFact(position='1', ref='step-2', kind='user', label='prompt'),
                RowFact(position='2', ref='step-3', kind='assistant', label='other'),
            )
            ad_rn.queue(nid_rb, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='step-2', kind='prompt', source='person', model='m-new'),),
                rows=(
                    NormalizedRowRecord(native_row='step-2', turn_id='step-2', entries=(_prompt_entry('newstep-2', ref='step-2'),)),
                    NormalizedRowRecord(native_row='step-3', turn_id='step-2', entries=(_text_entry('newstep-3', ref='step-3'),)),
                ),
                state={'b': 1},
            ))
            rb_view = normalization.read_normalized(self.root, ag_rn)
            ad_rn.absent.add(nid_rb)
            rb_store = normalization.read_normalized(self.root, ag_rn)
            ad_rn.absent.discard(nid_rb)
            for pg_rb in (rb_view, rb_store):
                self.assertEqual([t.id for t in pg_rb.transcript.turns], ['step-1', 'step-2'])
                self.assertEqual(pg_rb.transcript.turns[1].model, 'm-new')
                self.assertEqual([e.body.parts[0].text for e in pg_rb.transcript.turns[1].entries], ['newstep-2', 'newstep-3'])

        # 5. Rule 5 (rewound call drops its linked result even when the result row stays active in its own turn):
        #    reversing `if not is_row_active(call_row): continue` must fail this test.
        ag_r5, nid_r5 = self._make_agent()
        ad_r5 = _V32Adapter(self.work / 'native-home')
        ad_r5.views[nid_r5] = (
            RowFact(position='0', ref='p1', kind='user', label='prompt'),
            RowFact(position='1', ref='r_call', kind='assistant', label='other'),
            RowFact(position='2', ref='r_res', kind='user', label='other'),
        )
        ad_r5.queue(nid_r5, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('ask', ref='p1'),)),
                NormalizedRowRecord(
                    native_row='r_call', turn_id='p1',
                    entries=(nt.Entry(body=nt.ToolCall(call_id='c_drop', arguments=nt.ShellArgs(command='ls'), unanswered=True), role='assistant', ref='r_call'),),
                ),
                NormalizedRowRecord(
                    native_row='r_res', turn_id='p1',
                    entries=(nt.Entry(body=nt.ToolResult(call_id='c_drop', tool='shell', detail=nt.ShellDetail(state='completed', exit_code=0), content=(nt.TextPart(text='out'),)), role='harness', ref='r_res'),),
                    result_links={0: NormalizedResultLink(call_row='r_call', answers=True, in_call_turn=False)},
                ),
            ),
            state={'r5': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_r5):
            normalization.read_normalized(self.root, ag_r5)
            # Rewind r_call via off_rows while r_res stays active in p1: Rule 5 must drop r_res in both reads.
            ad_r5.histories[nid_r5] = (0, 2)
            ad_r5.queue(nid_r5, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(off_rows=('r_call',)),),
                state={'r5': 2},
            ))
            r5_view = normalization.read_normalized(self.root, ag_r5)
            ad_r5.absent.add(nid_r5)
            r5_store = normalization.read_normalized(self.root, ag_r5)
            ad_r5.absent.discard(nid_r5)
            for pg_r5 in (r5_view, r5_store):
                self.assertEqual([e.ref for t in pg_r5.transcript.turns for e in t.entries], ['p1'])

        # 6. Shared multi-result physical row answering an inherited call (c1) and a call first stored by the fork (c2)
        #    (lifecycle's interleaved fork schedule): pause fork after storing c2, let parent store both-results,
        #    resume fork with matched_rows=('both-results',) only; assert known_rows and both results/calls in both turns.
        ag_mr, nid_mp = self._make_agent()
        nid_mc = str(uuid4())
        props_mr = read_json(ag_mr / 'properties.json')
        ad_mr = FakeIncrementalAdapter(self.work / 'native-home')
        c1_rec = NormalizedRowRecord(
            native_row='c1', turn_id='p1',
            entries=(nt.Entry(body=nt.ToolCall(call_id='c1', arguments=nt.ShellArgs(command='pwd'), unanswered=True), role='assistant', ref='c1'),),
        )
        c2_rec = NormalizedRowRecord(
            native_row='c2', turn_id='p2',
            entries=(nt.Entry(body=nt.ToolCall(call_id='c2', arguments=nt.ShellArgs(command='pwd'), unanswered=True), role='assistant', ref='c2'),),
        )
        both_res_rec = NormalizedRowRecord(
            native_row='both-results', turn_id='p2',
            entries=(
                nt.Entry(body=nt.ToolResult(call_id='c1', tool='shell', content=(nt.TextPart(text='c1'),), detail=nt.ShellDetail(state='completed', exit_code=0)), role='harness', ref='both-results', part_index=0),
                nt.Entry(body=nt.ToolResult(call_id='c2', tool='shell', content=(nt.TextPart(text='c2'),), detail=nt.ShellDetail(state='completed', exit_code=0)), role='harness', ref='both-results', part_index=1),
            ),
            parts=(0, 1),
            result_links={
                0: NormalizedResultLink(call_row='c1', answers=True, in_call_turn=True),
                1: NormalizedResultLink(call_row='c2', answers=True, in_call_turn=True),
            },
        )
        ad_mr.queue(nid_mp, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='p1', kind='prompt', source='person'),
                NormalizedTurnMeta(id='p2', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('first', ref='p1'),)),
                c1_rec,
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('second', ref='p2'),)),
            ),
            state={'batch': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_mr):
            normalization.read_normalized(self.root, ag_mr)
            write_json(ag_mr / 'properties.json', {**props_mr, 'native_session_id': nid_mc})
            child_sess = SessionHandle.from_records(
                read_json(ag_mr / 'properties.json'), read_json(ag_mr / 'runtime.json'), ag_mr)
            ad_mr.queue(nid_mc, NormalizeIncrementalResult(
                matched_rows=('p1', 'c1', 'p2'),
                matched_row_turns={'p1': 'p1', 'c1': 'p1', 'p2': 'p2'},
                rows=(c2_rec,), state={'batch': 1}, has_more=True,
            ))
            conv_mr, _, more_mr = normalized_store.sync_session_slice(
                self.root, ag_mr, ad_mr, child_sess, max_batches=1)
            self.assertTrue(more_mr)
            reg_mr = read_json(ag_mr / normalized_store.STORE_DIR / 'conversations.json')
            self.assertEqual(reg_mr['sessions'][f'claude:{nid_mp}'], conv_mr)

            write_json(ag_mr / 'properties.json', props_mr)
            ad_mr.queue(nid_mp, NormalizeIncrementalResult(rows=(c2_rec, both_res_rec), state={'batch': 2}))
            p_mr = normalization.read_normalized(self.root, ag_mr)
            self.assertEqual(
                [(t.id, e.body.call_id, e.ref, e.part_index) for t in p_mr.transcript.turns for e in t.entries if isinstance(e.body, nt.ToolResult)],
                [('p1', 'c1', 'both-results', 0), ('p2', 'c2', 'both-results', 1)],
            )
            self.assertEqual(
                [(t.id, e.body.call_id, e.body.unanswered) for t in p_mr.transcript.turns for e in t.entries if isinstance(e.body, nt.ToolCall)],
                [('p1', 'c1', False), ('p2', 'c2', False)],
            )

            write_json(ag_mr / 'properties.json', {**props_mr, 'native_session_id': nid_mc})
            ad_mr.queue(nid_mc, NormalizeIncrementalResult(matched_rows=('both-results',), matched_row_turns={'both-results': 'p2'}, state={'batch': 2}))
            seen_mr: list[tuple[bool, bool]] = []
            orig_inc = ad_mr.normalize_incremental

            def _observe_mr(request, *, reader=None):
                seen_mr.append(('c2' in request.known_rows, 'both-results' in request.known_rows))
                return orig_inc(request, reader=reader)

            with patch.object(ad_mr, 'normalize_incremental', side_effect=_observe_mr):
                c_mr = normalization.read_normalized(self.root, ag_mr)
            self.assertEqual(seen_mr, [(False, True)])
            self.assertEqual(
                [(t.id, e.body.call_id, e.ref, e.part_index) for t in c_mr.transcript.turns for e in t.entries if isinstance(e.body, nt.ToolResult)],
                [('p1', 'c1', 'both-results', 0), ('p2', 'c2', 'both-results', 1)],
            )
            self.assertEqual(
                [(t.id, e.body.call_id, e.body.unanswered) for t in c_mr.transcript.turns for e in t.entries if isinstance(e.body, nt.ToolCall)],
                [('p1', 'c1', False), ('p2', 'c2', False)],
            )

        # 7. Two distinct caused insertions (part 1 and part 2) in separate slices on the same matched row:
        #    resolve_concrete must keep returning the concrete owner (A) even after slice 1 adds a local k='e'
        #    on B, so both part 1 and part 2 get tnid=A and appear in view-backed and store-only reads.
        ag_2p, nid_2a = self._make_agent()
        nid_2b = str(uuid4())
        props_2p = read_json(ag_2p / 'properties.json')
        ad_2p = _V32Adapter(self.work / 'native-home')
        ad_2p.views[nid_2a] = (
            RowFact(position='0', ref='p1', kind='user', label='prompt'),
            RowFact(position='1', ref='r_shared', kind='assistant', label='other'),
        )
        ad_2p.queue(nid_2a, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('go', ref='p1'),)),
                NormalizedRowRecord(native_row='r_shared', turn_id='p1', entries=()),
            ),
            state={'a': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_2p):
            normalization.read_normalized(self.root, ag_2p)
            write_json(ag_2p / 'properties.json', {**props_2p, 'native_session_id': nid_2b})
            ad_2p.views[nid_2b] = (
                RowFact(position='0', ref='p1', kind='user', label='prompt'),
                RowFact(position='1', ref='r_shared', kind='assistant', label='other'),
                RowFact(position='2', ref='c1', kind='user', label='other'),
            )
            ad_2p.queue(nid_2b, NormalizeIncrementalResult(
                matched_rows=('p1', 'r_shared'),
                matched_row_turns={'p1': 'p1', 'r_shared': 'p1'},
                rows=(NormalizedRowRecord(native_row='c1', turn_id='p1', entries=()),),
                updates=(NormalizedEntryUpdate(
                    native_row='r_shared', part_index=1,
                    entry=_text_entry('late-p1', ref='r_shared'), caused_by_row='c1',
                ),),
                state={'b': 1},
            ))
            normalization.read_normalized(self.root, ag_2p)
            ad_2p.views[nid_2b] = (*ad_2p.views[nid_2b], RowFact(position='3', ref='c2', kind='user', label='other'))
            ad_2p.queue(nid_2b, NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='c2', turn_id='p1', entries=()),),
                updates=(NormalizedEntryUpdate(
                    native_row='r_shared', part_index=2,
                    entry=_text_entry('late-p2', ref='r_shared'), caused_by_row='c2',
                ),),
                state={'b': 2},
            ))
            pg_2p_view = normalization.read_normalized(self.root, ag_2p)
            ad_2p.absent.add(nid_2b)
            pg_2p_store = normalization.read_normalized(self.root, ag_2p)
            ad_2p.absent.discard(nid_2b)
            for pg_2p in (pg_2p_view, pg_2p_store):
                texts = [e.body.parts[0].text for t in pg_2p.transcript.turns for e in t.entries]
                self.assertEqual(texts, ['go', 'late-p1', 'late-p2'])

    def test_written_row_update_cannot_leak_back_to_its_source(self):
        """A written row and its original share an entry sequence; a cause-less update on the written row must not leak back to its source."""
        agent_dir, source_id = self._make_agent()
        written_id = str(uuid4())
        props = read_json(agent_dir / 'properties.json')
        adapter = FakeIncrementalAdapter(self.work / 'native-home')
        adapter.queue(source_id, NormalizeIncrementalResult(
            rows=(NormalizedRowRecord(native_row='source', turn_id='source',
                                      entries=(_prompt_entry('original', ref='source'),)),),
            turns=(NormalizedTurnMeta(id='source', kind='prompt', source='person'),),
            state={'ready': True},
        ))
        with patch('multiverse.harnesses.load', return_value=adapter):
            original = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(original.transcript.turns[0].entries[0].body.parts[0].text, 'original')
            normalized_store.record_written_session(
                agent_dir, source_harness='claude', source_native_id=source_id,
                target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=written_id, files=(NormalizedFile(path='written.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='written',
                        rows=(WrittenRowLink(native_row='written', turn_index=0, entry_index=0),),
                    ),
                ),
            )
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': written_id})
            adapter.queue(written_id, NormalizeIncrementalResult(
                updates=(NormalizedEntryUpdate(native_row='written',
                                               entry=_prompt_entry('written only', ref='written')),),
                state={'ready': True},
            ))
            written = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(written.transcript.turns[0].entries[0].body.parts[0].text, 'written only')
            write_json(agent_dir / 'properties.json', props)
            reread = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(reread.transcript.turns[0].entries[0].body.parts[0].text, 'original')

        # Option (2): unanswered-only patches from a written session (re-export W2) or from a native copy
        # targeting a concrete written row are rejected (Unavailable) and leave W and A unchanged.
        ag2, nid_a = self._make_agent()
        nid_w, nid_w2, nid_copy = str(uuid4()), str(uuid4()), str(uuid4())
        props2 = read_json(ag2 / 'properties.json')
        ad2 = FakeIncrementalAdapter(self.work / 'native-home')
        ad2.queue(nid_a, NormalizeIncrementalResult(
            rows=(
                NormalizedRowRecord(native_row='p0', turn_id='p0', entries=(_prompt_entry('go', ref='p0'),)),
                NormalizedRowRecord(native_row='c0', turn_id='p0', entries=(
                    nt.Entry(ref='c0', body=nt.ToolCall(
                        call_id='call-1', arguments=nt.ReadFileArgs(path='x.py'), unanswered=True,
                    )),
                )),
            ),
            turns=(NormalizedTurnMeta(id='p0', kind='prompt', source='person'),),
            state={'ready': True},
        ))
        with patch('multiverse.harnesses.load', return_value=ad2):
            pg_a = normalization.read_normalized(self.root, ag2)
            self.assertTrue(pg_a.transcript.turns[0].entries[1].body.unanswered)
            normalized_store.record_written_session(
                ag2, source_harness='claude', source_native_id=nid_a, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w, files=(NormalizedFile(path='w.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='wc0',
                        rows=(
                            WrittenRowLink(native_row='wp0', turn_index=0, entry_index=0),
                            WrittenRowLink(native_row='wc0', turn_index=0, entry_index=1),
                        ),
                    ),
                ),
            )
            normalized_store.record_written_session(
                ag2, source_harness='claude', source_native_id=nid_w, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w2, files=(NormalizedFile(path='w2.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='w2c0',
                        rows=(
                            WrittenRowLink(native_row='w2p0', turn_index=0, entry_index=0),
                            WrittenRowLink(native_row='w2c0', turn_index=0, entry_index=1),
                        ),
                    ),
                ),
            )
            # Re-export W2 attempting an unanswered-only patch is rejected; W and A remain unanswered.
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_w2})
            ad2.queue(nid_w2, NormalizeIncrementalResult(
                updates=(NormalizedEntryUpdate(native_row='w2c0', unanswered=False),),
                state={'ready': True},
            ))
            with self.assertRaises(transcripts.Unavailable):
                normalization.read_normalized(self.root, ag2)
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_w})
            pg_w = normalization.read_normalized(self.root, ag2)
            self.assertTrue(pg_w.transcript.turns[0].entries[1].body.unanswered)
            # Native copy of W targeting W's concrete written row with an unanswered-only patch is also rejected.
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_copy})
            ad2.queue(nid_copy, NormalizeIncrementalResult(
                matched_rows=('wp0', 'wc0'),
                matched_row_turns={'wp0': 'p0', 'wc0': 'p0'},
                updates=(NormalizedEntryUpdate(native_row='wc0', unanswered=False),),
                state={'ready': True},
            ))
            with self.assertRaises(transcripts.Unavailable):
                normalization.read_normalized(self.root, ag2)
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_w})
            pg_w2 = normalization.read_normalized(self.root, ag2)
            self.assertTrue(pg_w2.transcript.turns[0].entries[1].body.unanswered)
            write_json(ag2 / 'properties.json', props2)
            pg_a2 = normalization.read_normalized(self.root, ag2)
            self.assertTrue(pg_a2.transcript.turns[0].entries[1].body.unanswered)

    def test_same_name_cause_self_refresh_does_not_leak_across_concrete_records(self):
        """A self-refresh k='u' without row_seq on A's row C must not let B's update caused by distinct concrete B.C leak into A."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView
        ag, nid_a = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        nid_b, nid_d = str(uuid4()), str(uuid4())
        props = read_json(ag / 'properties.json')
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        views: dict[str, TranscriptView | None] = {}

        def _mk_view(nid: str, rows: list[tuple[str, str]]) -> TranscriptView:
            facts = tuple(
                RowFact(position=f'{nid}:{i}', ref=rid, kind='user' if lbl == 'prompt' else 'assistant', label=lbl)
                for i, (rid, lbl) in enumerate(rows)
            )
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=tuple(range(len(facts))), context_from=0,
                tip=rows[-1][0], gap=None, history_version=0,
            )

        def _view(session, *args, **kwargs):
            v = views.get(session.native_id)
            if v is None:
                raise transcripts.Unavailable('gone', native_absent=True)
            return v

        ad.transcript_view = _view

        def _read_both(nid: str) -> tuple[list[str], list[str]]:
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid})
            pv = normalization.read_normalized(self.root, ag)
            saved = views[nid]
            views[nid] = None
            ps = normalization.read_normalized(self.root, ag)
            views[nid] = saved
            return (
                [e.body.parts[0].text for t in pv.transcript.turns for e in t.entries],
                [e.body.parts[0].text for t in ps.transcript.turns for e in t.entries],
            )

        ad.queue(nid_a, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='T', kind='prompt'),),
            rows=(
                NormalizedRowRecord(native_row='T', turn_id='T', entries=(_prompt_entry('base', ref='T'),)),
                NormalizedRowRecord(native_row='C', turn_id='T', entries=(_text_entry('c-A', ref='C'),)),
            ),
            updates=(
                NormalizedEntryUpdate(
                    native_row='C', part_index=0, entry=_text_entry('c-A-ref', ref='C'), caused_by_row='C',
                ),
            ),
            state={'s': 1},
        ))
        views[nid_a] = _mk_view(nid_a, [('T', 'prompt'), ('C', 'reply')])

        ad.queue(nid_b, NormalizeIncrementalResult(
            matched_rows=('T',),
            matched_row_turns={'T': 'T'},
            rows=(NormalizedRowRecord(native_row='C', turn_id='T', entries=(_text_entry('c-B', ref='C'),)),),
            updates=(
                NormalizedEntryUpdate(
                    native_row='T', part_index=0, entry=_prompt_entry('from-B', ref='T'), caused_by_row='C',
                ),
            ),
            state={'s': 1},
        ))
        views[nid_b] = _mk_view(nid_b, [('T', 'prompt'), ('C', 'reply')])

        ad.queue(nid_d, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='D1', kind='prompt'),),
            rewinds=(NormalizedRewind(source_native_id=nid_b, cut_after_row='C', cut_by_row='D1'),),
            rows=(NormalizedRowRecord(native_row='D1', turn_id='D1', entries=(_prompt_entry('d1', ref='D1'),)),),
            state={'s': 1},
        ))
        views[nid_d] = _mk_view(nid_d, [('T', 'prompt'), ('C', 'reply'), ('D1', 'prompt')])

        with patch('multiverse.harnesses.load', return_value=ad):
            self.assertEqual(_read_both(nid_a), (['base', 'c-A-ref'], ['base', 'c-A-ref']))
            self.assertEqual(_read_both(nid_b), (['from-B', 'c-B'], ['from-B', 'c-B']))
            self.assertEqual(_read_both(nid_d), (['from-B', 'c-B', 'd1'], ['from-B', 'c-B', 'd1']))
            # Re-read A after B and D synced: B's update must stay absent from A in both paths.
            self.assertEqual(_read_both(nid_a), (['base', 'c-A-ref'], ['base', 'c-A-ref']))
            # Rewind D dropping only C: D reverts to 'base' while A and B stay intact.
            ad.queue(nid_d, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(off_rows=('C',)),),
                state={'s': 2},
            ))
            views[nid_d] = _mk_view(nid_d, [('T', 'prompt'), ('D1', 'prompt')])
            self.assertEqual(_read_both(nid_d), (['base', 'd1'], ['base', 'd1']))
            self.assertEqual(_read_both(nid_b), (['from-B', 'c-B'], ['from-B', 'c-B']))
            self.assertEqual(_read_both(nid_a), (['base', 'c-A-ref'], ['base', 'c-A-ref']))

    def test_written_unmapped_alias_cannot_change_the_source(self):
        """A retained source entry belongs to the source even when a write exposes it by alias."""
        agent_dir, source_id = self._make_agent()
        written_id, copy_id = str(uuid4()), str(uuid4())
        props = read_json(agent_dir / 'properties.json')
        adapter = FakeIncrementalAdapter(self.work / 'native-home')
        adapter.queue(source_id, NormalizeIncrementalResult(
            rows=(NormalizedRowRecord(native_row='source', turn_id='source',
                                      entries=(_prompt_entry('original', ref='source'),)),),
            turns=(NormalizedTurnMeta(id='source', kind='prompt', source='person'),),
            state={'ready': True},
        ))
        with patch('multiverse.harnesses.load', return_value=adapter):
            original = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(original.transcript.turns[0].entries[0].body.parts[0].text, 'original')
            normalized_store.record_written_session(
                agent_dir, source_harness='claude', source_native_id=source_id,
                target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=written_id, files=(NormalizedFile(path='written.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='written',
                        rows=(WrittenRowLink(native_row='written', turn_index=0, entry_index=None),),
                    ),
                ),
            )
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': written_id})
            adapter.queue(written_id, NormalizeIncrementalResult(
                updates=(NormalizedEntryUpdate(native_row='source',
                                               entry=_prompt_entry('written only', ref='source')),),
                state={'ready': True},
            ))
            with self.assertRaises(transcripts.Unavailable):
                normalization.read_normalized(self.root, agent_dir)
            # Native copy inheriting the retained alias from the written session is also refused.
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': copy_id})
            adapter.queue(copy_id, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=written_id, cut_after_row='source', cut_by_row='c1'),),
                rows=(NormalizedRowRecord(native_row='c1', turn_id='c1', entries=(_prompt_entry('fork', ref='c1'),)),),
                updates=(NormalizedEntryUpdate(native_row='source',
                                               entry=_prompt_entry('copy of written', ref='source')),),
                state={'ready': True},
            ))
            with self.assertRaises(transcripts.Unavailable):
                normalization.read_normalized(self.root, agent_dir)
            write_json(agent_dir / 'properties.json', props)
            reread = normalization.read_normalized(self.root, agent_dir)
            self.assertEqual(reread.transcript.turns[0].entries[0].body.parts[0].text, 'original')

    def test_cross_session_isolation_invariant(self):
        """A submission changes only its session's read, plus another session's read where that session proves the same active concrete entry row and active concrete cause; turn details stay session-local."""
        import random
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        def _sem_snapshot(page):
            """Return deterministic semantic snapshot: per-turn (id, meta, entries)."""
            turns_out = []
            for t in page.transcript.turns:
                meta = (t.kind, t.source, t.source_format, t.model, t.effort, t.end_state, t.ended_at)
                entries = []
                for e in t.entries:
                    b = e.body
                    if isinstance(b, nt.ToolCall):
                        val = ('tool_call', b.call_id, bool(b.unanswered))
                    elif isinstance(b, nt.ToolResult):
                        val = ('tool_result', b.call_id, ''.join(p.text for p in b.content if isinstance(p, nt.TextPart)))
                    elif hasattr(b, 'parts'):
                        val = (e.kind, ''.join(p.text for p in b.parts if isinstance(p, nt.TextPart)))
                    else:
                        val = (e.kind, repr(b))
                    entries.append((e.ref, e.part_index, val))
                turns_out.append((t.id, meta, tuple(entries)))
            return tuple(turns_out)

        seeds_to_run = sorted(set(range(ISOLATION_SEEDS)) | set(_PINNED_ISOLATION_SEEDS))
        for seed in seeds_to_run:
            rng = random.Random(f'cross-session-isolation-{seed}')
            ag, nid_a = self._make_agent(runtime_extra={'state': 'stopped'})
            cdir = ag / 'launches' / 'launch-1'
            cdir.mkdir(parents=True, exist_ok=True)
            write_json(cdir / 'cleanup.json', {
                'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
                'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
            })
            props = read_json(ag / 'properties.json')
            ad = FakeIncrementalAdapter(self.work / 'native-home')
            # views[nid] = list of (row_id, label, active)
            views: dict[str, list[tuple[str, str, bool]]] = {}
            force_absent: set[str] = set()

            def _view_fn(session, *args, **kwargs):
                nid = session.native_id
                if nid in force_absent or nid not in views:
                    raise transcripts.Unavailable('gone', native_absent=True)
                rows_spec = views[nid]
                facts = tuple(
                    RowFact(
                        position=f'{nid}:{i}', ref=rid,
                        kind='user' if lbl == 'prompt' else ('tool' if lbl == 'tool_result' else 'assistant'),
                        label=lbl,
                    )
                    for i, (rid, lbl, _) in enumerate(rows_spec)
                )
                hist = tuple(i for i, (_, _, act) in enumerate(rows_spec) if act)
                tip = rows_spec[hist[-1]][0] if hist else None
                return TranscriptView(
                    source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                    rows=facts, history=hist, context_from=0, tip=tip, gap=None, history_version=0,
                )

            ad.transcript_view = _view_fn

            # Oracle state per session:
            # oracle_rows[nid][row_name] = {'conc': (owner_nid, owner_row), 'access': 'own'|'shared'|'retained',
            #                               'is_w': bool, 'active': bool, 'kind': 'prompt'|'call'|'text'|'res',
            #                               'ref': str, 'call_id': str|None, 'turn_id': str}
            oracle_rows: dict[str, dict[str, dict]] = {}
            is_written_sess: dict[str, bool] = {}
            sess_labels: dict[str, str] = {}
            sessions: list[str] = []
            step_counter = [0]

            def _read_pair(nid: str):
                write_json(ag / 'properties.json', {**props, 'native_session_id': nid})
                pv = _sem_snapshot(normalization.read_normalized(self.root, ag))
                force_absent.add(nid)
                try:
                    ps = _sem_snapshot(normalization.read_normalized(self.root, ag))
                finally:
                    force_absent.discard(nid)
                return pv, ps

            # 1. Seed source session A: prompt 'p0', open tool_call 'c0', text/cause 'rc' (optional self-refresh,
            #    optional multi-part entry on 'rc', and optional unregistered physical native_id 'phys0').
            sessions.append(nid_a)
            sess_labels[nid_a] = 'A'
            is_written_sess[nid_a] = False
            a_multi_part = rng.random() < 0.5
            a_phys_nid: str | None = str(uuid4()) if rng.random() < 0.5 else None
            oracle_rows[nid_a] = {
                'p0': {'conc': (nid_a, 'p0'), 'access': 'own', 'is_w': False, 'active': True, 'kind': 'prompt', 'ref': 'p0', 'call_id': None, 'turn_id': 'p0'},
                'c0': {'conc': (nid_a, 'c0'), 'access': 'own', 'is_w': False, 'active': True, 'kind': 'call', 'ref': 'c0', 'call_id': 'call-0', 'turn_id': 'p0'},
                'rc': {'conc': (nid_a, 'rc'), 'access': 'own', 'is_w': False, 'active': True, 'kind': 'text', 'ref': 'rc', 'call_id': None, 'turn_id': 'p0'},
            }
            views[nid_a] = [('p0', 'prompt', True), ('c0', 'tool_call', True), ('rc', 'reply', True)]
            rc_entries = (
                (_text_entry('rc-a', ref='rc'), _text_entry('rc-a2', ref='rc'))
                if a_multi_part else (_text_entry('rc-a', ref='rc'),)
            )
            a_rows = [
                NormalizedRowRecord(native_row='p0', turn_id='p0', entries=(_prompt_entry('a-prompt', ref='p0'),)),
                NormalizedRowRecord(native_row='c0', turn_id='p0', entries=(
                    nt.Entry(ref='c0', body=nt.ToolCall(
                        call_id='call-0', arguments=nt.ReadFileArgs(path='f.py'), unanswered=True,
                    )),
                )),
                NormalizedRowRecord(native_row='rc', turn_id='p0', entries=rc_entries),
            ]
            if a_phys_nid is not None:
                a_rows.append(NormalizedRowRecord(
                    native_id=a_phys_nid, native_row='phys0', turn_id='p0',
                    entries=(_text_entry('phys-a', ref='phys0'),),
                ))
                oracle_rows[nid_a]['phys0'] = {
                    'conc': (a_phys_nid, 'phys0'), 'access': 'own', 'is_w': False, 'active': True,
                    'kind': 'text', 'ref': 'phys0', 'call_id': None, 'turn_id': 'p0',
                }
                views[nid_a].append(('phys0', 'reply', True))
            a_upds = []
            if rng.random() < 0.7:
                # Self-refresh on A.rc (adds k='u' without 'rs' under row_key(A, 'rc') — Route 1 trigger).
                a_upds.append(NormalizedEntryUpdate(
                    native_row='rc', part_index=0, entry=_text_entry('rc-ref', ref='rc'), caused_by_row='rc',
                ))
            ad.queue(nid_a, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(
                        id='p0', kind='prompt', source='person', source_format='claude-jsonl',
                        model='m-a', caused_by_row='p0',
                    ),
                    NormalizedTurnMeta(
                        id='p0', end_state='finished', ended_at='2026-12-13T00:00:05Z',
                        caused_by_row='c0',
                    ),
                ),
                rows=tuple(a_rows),
                updates=tuple(a_upds),
                state={'s': 1},
            ))

            with patch('multiverse.harnesses.load', return_value=ad):
                _read_pair(nid_a)

                # 1b. Optional kept-nothing fork F_pre declaring an opening 'preamble' block while A grows and matches it.
                if rng.random() < 0.6:
                    nid_fp = str(uuid4())
                    sessions.append(nid_fp)
                    sess_labels[nid_fp] = 'F_pre'
                    is_written_sess[nid_fp] = False
                    oracle_rows[nid_fp] = {
                        'c0': {'conc': (nid_a, 'c0'), 'access': 'shared', 'is_w': False, 'active': True, 'kind': 'call', 'ref': 'c0', 'call_id': 'call-0', 'turn_id': 'preamble'},
                        'sum0': {'conc': (nid_fp, 'sum0'), 'access': 'own', 'is_w': False, 'active': True, 'kind': 'text', 'ref': 'sum0', 'call_id': None, 'turn_id': 'preamble'},
                    }
                    views[nid_fp] = [('c0', 'tool_call', True), ('sum0', 'reply', True)]
                    write_json(ag / 'properties.json', {**props, 'native_session_id': nid_fp})
                    ad.queue(nid_fp, NormalizeIncrementalResult(
                        matched_rows=('c0',),
                        matched_row_turns={'c0': 'preamble'},
                        row_order=('c0', 'sum0'),
                        turns=(NormalizedTurnMeta(id='preamble', kind='preamble', source='harness'),),
                        rows=(NormalizedRowRecord(native_row='sum0', turn_id='preamble', entries=()),),
                        state={'s': 1},
                    ))
                    fp_v, fp_s = _read_pair(nid_fp)
                    self.assertEqual(
                        [tid for tid, _, _ in fp_s], ['preamble'],
                        f'seed={seed} F_pre store-only read borrowed parent turn for matched c0',
                    )
                    # Now original A grows and matches F_pre's 'sum0' (followed by new prompt 'p1'): A must NOT gain a stray 'preamble' turn!
                    oracle_rows[nid_a]['sum0'] = {
                        'conc': (nid_fp, 'sum0'), 'access': 'shared', 'is_w': False, 'active': True,
                        'kind': 'text', 'ref': 'sum0', 'call_id': None, 'turn_id': 'p0',
                    }
                    oracle_rows[nid_a]['p1'] = {
                        'conc': (nid_a, 'p1'), 'access': 'own', 'is_w': False, 'active': True,
                        'kind': 'prompt', 'ref': 'p1', 'call_id': None, 'turn_id': 'p1',
                    }
                    views[nid_a].extend([('sum0', 'reply', True), ('p1', 'prompt', True)])
                    ad.queue(nid_a, NormalizeIncrementalResult(
                        matched_rows=('sum0',),
                        matched_row_turns={'sum0': 'p0'},
                        row_order=('sum0', 'p1'),
                        turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
                        rows=(NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('a-p1', ref='p1'),)),),
                        state={'s': 2},
                    ))
                    a_v_grow, a_s_grow = _read_pair(nid_a)
                    self.assertEqual(
                        [tid for tid, _, _ in a_v_grow], ['p0', 'p1'],
                        f'seed={seed} growing original A view read gained stray turn from F_pre preamble',
                    )
                    self.assertEqual(
                        [tid for tid, _, _ in a_s_grow], ['p0', 'p1'],
                        f'seed={seed} growing original A store-only read gained stray turn from F_pre preamble',
                    )

                # 1c. Optional shareable=False row 'unsh_r' on A (optionally under alternate physical native_id):
                #     exercised on cold discovery (1d / F_own) and lazy discovery (F_pre).
                a_has_unsh = rng.random() < 0.6
                if a_has_unsh:
                    write_json(ag / 'properties.json', {**props, 'native_session_id': nid_a})
                    ad.queue(nid_a, NormalizeIncrementalResult(
                        turns=(NormalizedTurnMeta(id='p_unsh', kind='prompt', source='person'),),
                        rows=(NormalizedRowRecord(
                            native_id=a_phys_nid, native_row='unsh_r', turn_id='p_unsh',
                            entries=(_text_entry('unsh-a', ref='unsh_r'),), shareable=False,
                        ),),
                        state={'s': 3},
                    ))
                    oracle_rows[nid_a]['unsh_r'] = {
                        'conc': (a_phys_nid or nid_a, 'unsh_r'), 'access': 'own', 'is_w': False, 'active': True,
                        'kind': 'text', 'ref': 'unsh_r', 'call_id': None, 'turn_id': 'p_unsh',
                    }
                    views[nid_a].append(('unsh_r', 'prompt', True))
                    _read_pair(nid_a)

                # 1d. Optional omitted matched_row_turns check on opener row (src_tid == rid):
                #     fork omitting matched_row_turns for 'p0' MUST replay as own (never borrow 'p0' when fork uses 'preamble').
                if rng.random() < 0.5:
                    nid_om = str(uuid4())
                    views[nid_om] = [('p0', 'reply', True)]
                    om_seen: list[bool] = []
                    prev_inc = ad.normalize_incremental

                    def _om_inc(req, *, reader=None, _nid=nid_om, _prev=prev_inc):
                        if req.session.native_id != _nid:
                            return _prev(req, reader=reader)
                        if req.state:
                            return NormalizeIncrementalResult(state=req.state)
                        if a_has_unsh:
                            self.assertNotIn('unsh_r', req.known_rows, f'seed={seed} cold known_rows exposed shareable=False row')
                        om_seen.append('p0' in req.known_rows)
                        if 'p0' in req.known_rows:
                            return NormalizeIncrementalResult(matched_rows=('p0',), state={'om': 1})
                        return NormalizeIncrementalResult(
                            turns=(NormalizedTurnMeta(id='preamble', kind='preamble', source='harness'),),
                            rows=(NormalizedRowRecord(native_row='p0', turn_id='preamble', entries=(_text_entry('om-pre', ref='p0'),)),),
                            state={'om': 1},
                        )

                    ad.normalize_incremental = _om_inc
                    try:
                        _, om_s = _read_pair(nid_om)
                    finally:
                        ad.normalize_incremental = prev_inc
                    self.assertEqual(om_seen, [True, False], f'seed={seed} omitted matched_row_turns did not replay')
                    self.assertEqual([tid for tid, _, _ in om_s], ['preamble'], f'seed={seed} omitted matched_row_turns borrowed src_tid')

                # 2. Randomly build family members derived from A: W (written), W2 (re-export), F_shared, F_own, C_W.
                reuse_names = rng.random() < 0.4
                leave_unmapped = rng.random() < 0.65

                # 2a. Fork F_own matching A's p0 & c0 while emitting its OWN concrete same-name row 'rc' (Route 1 trigger).
                if rng.random() < 0.7:
                    nid_fo = str(uuid4())
                    sessions.append(nid_fo)
                    sess_labels[nid_fo] = 'F_own'
                    is_written_sess[nid_fo] = False
                    oracle_rows[nid_fo] = {
                        'p0': {'conc': (nid_a, 'p0'), 'access': 'shared', 'is_w': False, 'active': True, 'kind': 'prompt', 'ref': 'p0', 'call_id': None, 'turn_id': 'p0'},
                        'c0': {'conc': (nid_a, 'c0'), 'access': 'shared', 'is_w': False, 'active': True, 'kind': 'call', 'ref': 'c0', 'call_id': 'call-0', 'turn_id': 'p0'},
                        'rc': {'conc': (nid_fo, 'rc'), 'access': 'own', 'is_w': False, 'active': True, 'kind': 'text', 'ref': 'rc', 'call_id': None, 'turn_id': 'p0'},
                    }
                    views[nid_fo] = [('p0', 'prompt', True), ('c0', 'tool_call', True), ('rc', 'reply', True)]
                    write_json(ag / 'properties.json', {**props, 'native_session_id': nid_fo})
                    ad.queue(nid_fo, NormalizeIncrementalResult(
                        matched_rows=('p0', 'c0'),
                        matched_row_turns={'p0': 'p0', 'c0': 'p0'},
                        rows=(NormalizedRowRecord(native_row='rc', turn_id='p0', entries=(_text_entry('rc-fo', ref='rc'),)),),
                        state={'s': 1},
                    ))
                    _read_pair(nid_fo)

                # 2b. Written session W from A.
                nid_w = str(uuid4())
                sessions.append(nid_w)
                sess_labels[nid_w] = 'W'
                is_written_sess[nid_w] = True
                w_p0 = 'p0' if reuse_names else 'wp0'
                w_c0 = 'c0' if reuse_names else 'wc0'
                w_links = []
                oracle_rows[nid_w] = {}
                w_view = []
                if leave_unmapped and rng.random() < 0.5:
                    # Leave p0 unmapped (entry_index=None) -> W exposes 'p0' as a retained source alias (Route 4 trigger).
                    w_turn_key = 'w_unmapped_p'
                    w_links.append(WrittenRowLink(native_row=w_turn_key, turn_index=0, entry_index=None))
                    oracle_rows[nid_w]['p0'] = {
                        'conc': (nid_a, 'p0'), 'access': 'retained', 'is_w': False, 'active': True,
                        'kind': 'prompt', 'ref': 'p0', 'call_id': None, 'turn_id': w_turn_key, 'stored_tid': 'p0',
                    }
                    w_view.append((w_turn_key, 'prompt', True))
                else:
                    w_turn_key = w_p0
                    w_links.append(WrittenRowLink(native_row=w_p0, turn_index=0, entry_index=0))
                    oracle_rows[nid_w][w_p0] = {
                        'conc': (nid_w, w_p0), 'access': 'own', 'is_w': True, 'active': True,
                        'kind': 'prompt', 'ref': 'p0', 'call_id': None, 'turn_id': w_turn_key, 'stored_tid': 'p0',
                    }
                    w_view.append((w_p0, 'prompt', True))
                w_links.append(WrittenRowLink(native_row=w_c0, turn_index=0, entry_index=1))
                oracle_rows[nid_w][w_c0] = {
                    'conc': (nid_w, w_c0), 'access': 'own', 'is_w': True, 'active': True,
                    'kind': 'call', 'ref': 'c0', 'call_id': 'call-0', 'turn_id': w_turn_key, 'stored_tid': 'p0',
                }
                w_view.append((w_c0, 'tool_call', True))
                if leave_unmapped:
                    # Also leave 'rc' (entry_index=2) unmapped -> retained source alias!
                    w_rc_name = 'rc'
                    oracle_rows[nid_w]['rc'] = {
                        'conc': (nid_a, 'rc'), 'access': 'retained', 'is_w': False, 'active': True,
                        'kind': 'text', 'ref': 'rc', 'call_id': None, 'turn_id': w_turn_key, 'stored_tid': 'p0',
                    }
                else:
                    w_rc_name = 'rc' if reuse_names else 'wrc'
                    w_links.append(WrittenRowLink(native_row=w_rc_name, turn_index=0, entry_index=2))
                    oracle_rows[nid_w][w_rc_name] = {
                        'conc': (nid_w, w_rc_name), 'access': 'own', 'is_w': True, 'active': True,
                        'kind': 'text', 'ref': 'rc', 'call_id': None, 'turn_id': w_turn_key, 'stored_tid': 'p0',
                    }
                    w_view.append((w_rc_name, 'reply', True))
                normalized_store.record_written_session(
                    ag, source_harness='claude', source_native_id=nid_a, target_harness='claude',
                    write_result=NormalizeWriteResult(
                        native_id=nid_w, files=(NormalizedFile(path='w.jsonl', content=b'{}'),),
                        written=NormalizedWriteBoundary(through=w_links[-1].native_row, rows=tuple(w_links)),
                    ),
                )
                views[nid_w] = w_view
                _read_pair(nid_w)

                # 2c. Optional re-exported written session W2 from W (Route 3 trigger).
                if rng.random() < 0.7:
                    nid_w2 = str(uuid4())
                    sessions.append(nid_w2)
                    sess_labels[nid_w2] = 'W2'
                    is_written_sess[nid_w2] = True
                    w2_links = (
                        WrittenRowLink(native_row='w2p0', turn_index=0, entry_index=0),
                        WrittenRowLink(native_row='w2c0', turn_index=0, entry_index=1),
                    )
                    normalized_store.record_written_session(
                        ag, source_harness='claude', source_native_id=nid_w, target_harness='claude',
                        write_result=NormalizeWriteResult(
                            native_id=nid_w2, files=(NormalizedFile(path='w2.jsonl', content=b'{}'),),
                            written=NormalizedWriteBoundary(through='w2c0', rows=w2_links),
                        ),
                    )
                    oracle_rows[nid_w2] = {
                        'w2p0': {'conc': (nid_w2, 'w2p0'), 'access': 'own', 'is_w': True, 'active': True, 'kind': 'prompt', 'ref': 'p0', 'call_id': None, 'turn_id': 'w2p0', 'stored_tid': 'p0'},
                        'w2c0': {'conc': (nid_w2, 'w2c0'), 'access': 'own', 'is_w': True, 'active': True, 'kind': 'call', 'ref': 'c0', 'call_id': 'call-0', 'turn_id': 'w2p0', 'stored_tid': 'p0'},
                        w_rc_name: {'conc': oracle_rows[nid_w][w_rc_name]['conc'], 'access': 'retained', 'is_w': False, 'active': True, 'kind': 'text', 'ref': 'rc', 'call_id': None, 'turn_id': 'w2p0', 'stored_tid': 'p0'},
                    }
                    views[nid_w2] = [('w2p0', 'prompt', True), ('w2c0', 'tool_call', True)]
                    _read_pair(nid_w2)

                # 2d. Optional native copy C_W of W (matching W's written rows, or cross-session cut from W).
                if rng.random() < 0.65:
                    nid_cw = str(uuid4())
                    sessions.append(nid_cw)
                    sess_labels[nid_cw] = 'C_W'
                    is_written_sess[nid_cw] = False
                    use_cut = True if reuse_names else (rng.random() < 0.5)
                    write_json(ag / 'properties.json', {**props, 'native_session_id': nid_cw})
                    if use_cut:
                        # Cross-session cut from W inherits W's mapped written links AND any retained aliases before/at the cut!
                        cut_includes_rc = leave_unmapped and a_multi_part and rng.random() < 0.5
                        cut_row = 'rc' if cut_includes_rc else w_links[-1].native_row
                        oracle_rows[nid_cw] = {}
                        for rname, rmeta in oracle_rows[nid_w].items():
                            if leave_unmapped and not cut_includes_rc and rname == 'rc':
                                continue
                            oracle_rows[nid_cw][rname] = {
                                **rmeta,
                                'access': 'retained' if rmeta['access'] == 'retained' else 'shared',
                            }
                        oracle_rows[nid_cw]['cw_p'] = {
                            'conc': (nid_cw, 'cw_p'), 'access': 'own', 'is_w': False, 'active': True,
                            'kind': 'prompt', 'ref': 'cw_p', 'call_id': None, 'turn_id': 'cw_p',
                        }
                        views[nid_cw] = [*views[nid_w], *( [('rc', 'reply', True)] if cut_includes_rc else [] ), ('cw_p', 'prompt', True)]
                        ad.queue(nid_cw, NormalizeIncrementalResult(
                            turns=(NormalizedTurnMeta(id='cw_p', kind='prompt', source='person'),),
                            rewinds=(NormalizedRewind(source_native_id=nid_w, cut_after_row=cut_row, cut_by_row='cw_p'),),
                            rows=(NormalizedRowRecord(native_row='cw_p', turn_id='cw_p', entries=(_prompt_entry('cw', ref='cw_p'),)),),
                            state={'s': 1},
                        ))
                    else:
                        # Direct matched_rows copy of W's own written links.
                        w_own_names = [rn for rn, rm in oracle_rows[nid_w].items() if rm['access'] == 'own']
                        oracle_rows[nid_cw] = {
                            rn: {**oracle_rows[nid_w][rn], 'access': 'shared'}
                            for rn in w_own_names
                        }
                        views[nid_cw] = [(rn, 'prompt' if oracle_rows[nid_w][rn]['kind'] == 'prompt' else ('tool_call' if oracle_rows[nid_w][rn]['kind'] == 'call' else 'reply'), True) for rn in w_own_names]
                        ad.queue(nid_cw, NormalizeIncrementalResult(
                            matched_rows=tuple(w_own_names),
                            matched_row_turns={rn: oracle_rows[nid_w][rn]['turn_id'] for rn in w_own_names},
                            state={'s': 1},
                        ))
                    cw_v, cw_s = _read_pair(nid_cw)
                    if use_cut and cut_includes_rc:
                        self.assertEqual(
                            len([e for _, _, es in cw_v for e in es if e[0] == 'rc']), 2,
                            f'seed={seed} C_W view read dropped part of multi-part retained row rc',
                        )
                        self.assertEqual(
                            len([e for _, _, es in cw_s for e in es if e[0] == 'rc']), 2,
                            f'seed={seed} C_W store-only read dropped part of multi-part retained row rc',
                        )

                # 2e. Append unshared private row 'a_priv' on A AFTER all copies & writes (unbound in F_pre/F_own/W/W2/C_W),
                #     enabling copy-ancestor and write-ancestor unbound caused_by_row and row_aliases attacks.
                write_json(ag / 'properties.json', {**props, 'native_session_id': nid_a})
                ad.queue(nid_a, NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='p_priv', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='a_priv', turn_id='p_priv', entries=(_text_entry('priv-a', ref='a_priv'),)),),
                    state={'s': 4},
                ))
                oracle_rows[nid_a]['a_priv'] = {
                    'conc': (nid_a, 'a_priv'), 'access': 'own', 'is_w': False, 'active': True,
                    'kind': 'text', 'ref': 'a_priv', 'call_id': None, 'turn_id': 'p_priv',
                }
                views[nid_a].append(('a_priv', 'prompt', True))
                _read_pair(nid_a)

                # 2f. Optional split + multi-link written session W_sp and fork F_sp: checks own-session turn details
                #     on both multi-link written rows (multiple src_row_seqs on one written row) and renamed cross-turn
                #     end_state='finished' causes (single-batch or two-batch split).
                if rng.random() < 0.65:
                    nid_wsp, nid_fsp = str(uuid4()), str(uuid4())
                    wsp_links = (
                        WrittenRowLink(native_row='ws1', turn_index=0, entry_index=0, turn_ref='ws1', turn_kind='prompt'),
                        WrittenRowLink(native_row='ws2', turn_index=0, entry_index=2, turn_ref='ws2', turn_kind='prompt'),
                    )
                    normalized_store.record_written_session(
                        ag, source_harness='claude', source_native_id=nid_a, target_harness='claude',
                        write_result=NormalizeWriteResult(
                            native_id=nid_wsp, files=(NormalizedFile(path='wsp.jsonl', content=b'{}'),),
                            written=NormalizedWriteBoundary(through='ws2', rows=wsp_links),
                        ),
                    )
                    views[nid_wsp] = [('ws1', 'prompt', True), ('ws2', 'prompt', True)]
                    wsp_v, wsp_s = _read_pair(nid_wsp)
                    self.assertEqual(wsp_v, wsp_s, f'seed={seed} W_sp view vs store-only diverged')
                    rename_fsp = rng.random() < 0.5
                    split_fsp = rng.random() < 0.5
                    t1_id = 'loc_ws1' if rename_fsp else 'ws1'
                    t2_id = 'loc_ws2' if rename_fsp else 'ws2'
                    views[nid_fsp] = [('ws1', 'prompt', True), ('ws2', 'prompt', True)]
                    write_json(ag / 'properties.json', {**props, 'native_session_id': nid_fsp})
                    if split_fsp:
                        ad.queue(
                            nid_fsp,
                            NormalizeIncrementalResult(
                                matched_rows=('ws1',), matched_row_turns={'ws1': t1_id},
                                state={'fsp': 1}, has_more=True,
                            ),
                            NormalizeIncrementalResult(
                                matched_rows=('ws2',), matched_row_turns={'ws2': t2_id},
                                state={'fsp': 2}, has_more=False,
                            ),
                        )
                    else:
                        ad.queue(nid_fsp, NormalizeIncrementalResult(
                            matched_rows=('ws1', 'ws2'),
                            matched_row_turns={'ws1': t1_id, 'ws2': t2_id},
                            state={'fsp': 1},
                        ))
                    fsp_v, fsp_s = _read_pair(nid_fsp)
                    self.assertEqual(
                        [m for _, m, _ in fsp_v], [m for _, m, _ in wsp_v],
                        f'seed={seed} F_sp (rename={rename_fsp}, split={split_fsp}) view read lost written turn details',
                    )
                    self.assertEqual(
                        [m for _, m, _ in fsp_s], [m for _, m, _ in wsp_s],
                        f'seed={seed} F_sp (rename={rename_fsp}, split={split_fsp}) store-only read lost written turn details',
                    )
                    # Tightness attack on BOTH copies of _is_cause_known_to_session's multi-link written alias check:
                    # F_sp adds own sp_sh + sp_call; sibling F_sp_atk matches them, creates its OWN row named 'ws2'
                    # (different row_seq from W_sp's k='w' src_rs!), and submits full update + legacy unanswered=False
                    # caused by its own 'ws2'. Neither F_sp (direct loop) nor W_sp2 written from F_sp (written_fallbacks
                    # loop) may accept that mismatched-src_rs cause!
                    if rng.random() < 0.5:
                        nid_fsp_atk, nid_wsp2 = str(uuid4()), str(uuid4())
                        sp_call_e = nt.Entry(
                            body=nt.ToolCall(call_id='sp-call', arguments=nt.ReadFileArgs(path='sp.py'), unanswered=True),
                            role='assistant', ref='sp_call',
                        )
                        views[nid_fsp].extend([('sp_sh', 'reply', True), ('sp_call', 'tool_call', True)])
                        ad.queue(nid_fsp, NormalizeIncrementalResult(
                            rows=(
                                NormalizedRowRecord(native_row='sp_sh', turn_id=t2_id, entries=(_text_entry('sp-orig', ref='sp_sh'),)),
                                NormalizedRowRecord(native_row='sp_call', turn_id=t2_id, entries=(sp_call_e,)),
                            ),
                            state={'fsp': 3},
                        ))
                        fsp_before_atk = _read_pair(nid_fsp)
                        views[nid_fsp_atk] = [('sp_sh', 'prompt', True), ('sp_call', 'tool_call', True), ('ws2', 'reply', True)]
                        ad.queue(nid_fsp_atk, NormalizeIncrementalResult(
                            matched_rows=('sp_sh', 'sp_call'),
                            matched_row_turns={'sp_sh': 'sp_sh', 'sp_call': 'sp_sh'},
                            turns=(NormalizedTurnMeta(id='sp_sh', kind='prompt', source='person'),),
                            rows=(NormalizedRowRecord(native_row='ws2', turn_id='sp_sh', entries=(_text_entry('atk-ws2', ref='ws2'),)),),
                            updates=(
                                NormalizedEntryUpdate(
                                    native_row='sp_sh', part_index=0,
                                    entry=_text_entry('sp-hijack', ref='sp_sh'), caused_by_row='ws2',
                                ),
                                NormalizedEntryUpdate(native_row='sp_call', unanswered=False, caused_by_row='ws2'),
                            ),
                            state={'atk': 1},
                        ))
                        _read_pair(nid_fsp_atk)
                        self.assertEqual(
                            _read_pair(nid_fsp), fsp_before_atk,
                            f'seed={seed} F_sp accepted mismatched-src_rs cause on multi-link written alias ws2',
                        )
                        # Locate exact (turn_index, entry_index) of sp_sh and sp_call in F_sp's read (not ws2).
                        sh_ti, sh_idx = next(
                            (ti, ei) for ti, (_, _, es) in enumerate(fsp_before_atk[0])
                            for ei, e in enumerate(es) if e[0] == 'sp_sh'
                        )
                        ca_ti, ca_idx = next(
                            (ti, ei) for ti, (_, _, es) in enumerate(fsp_before_atk[0])
                            for ei, e in enumerate(es) if e[0] == 'sp_call'
                        )
                        normalized_store.record_written_session(
                            ag, source_harness='claude', source_native_id=nid_fsp, target_harness='claude',
                            write_result=NormalizeWriteResult(
                                native_id=nid_wsp2, files=(NormalizedFile(path='wsp2.jsonl', content=b'{}'),),
                                written=NormalizedWriteBoundary(
                                    through='wsp2_call',
                                    rows=(
                                        WrittenRowLink(native_row='wsp2_sh', turn_index=sh_ti, entry_index=sh_idx, turn_ref='wsp2_sh', turn_kind='prompt'),
                                        WrittenRowLink(native_row='wsp2_call', turn_index=ca_ti, entry_index=ca_idx, turn_ref='wsp2_sh', turn_kind='prompt'),
                                    ),
                                ),
                            ),
                        )
                        views[nid_wsp2] = [('wsp2_sh', 'prompt', True), ('wsp2_call', 'tool_call', True)]
                        wsp2_v, wsp2_s = _read_pair(nid_wsp2)
                        for mode_n, snap_w in (('view', wsp2_v), ('store', wsp2_s)):
                            call_rows = [e for _, _, es in snap_w for e in es if e[0] == 'sp_call']
                            self.assertTrue(
                                call_rows and call_rows[0][2] == ('tool_call', 'sp-call', True),
                                f'seed={seed} W_sp2 {mode_n} accepted mismatched-src_rs cause via written_fallbacks: {call_rows}',
                            )

                # 3. Execute 6 random legal API operations across sessions; verify passive sessions before/after EVERY step!
                last_snaps = {nid: _read_pair(nid) for nid in sessions}
                for _ in range(6):
                    step_counter[0] += 1
                    st = step_counter[0]

                    actor = rng.choice(sessions)
                    actor_rows = oracle_rows[actor]
                    active_names = [rn for rn, rm in actor_rows.items() if rm['active']]
                    if not active_names:
                        continue
                    op_kind = rng.choice((
                        'full_update', 'full_update', 'full_update',
                        'late_insert', 'patch_unanswered', 'patch_unanswered',
                        'new_row', 'turn_meta', 'rotate', 'rewind', 'cross_nid_attack',
                        'ancestor_cause_attack', 'ancestor_rotate_attack',
                    ))
                    write_json(ag / 'properties.json', {**props, 'native_session_id': actor})

                    # Track what concrete target + concrete cause this op touches if accepted.
                    touched_conc: tuple[str, str] | None = None
                    touched_cause_conc: tuple[str, str] | None = None
                    touched_cause_none = False
                    expect_refused = False
                    step_detail = f'actor={sess_labels[actor]} op={op_kind}'
                    view_snapshot_backup = list(views[actor])
                    oracle_backup = {k: dict(v) for k, v in actor_rows.items()}

                    if op_kind == 'full_update':
                        tgt = rng.choice(active_names)
                        tmeta = actor_rows[tgt]
                        cause_choice = rng.choice(('none', 'same', 'other'))
                        cb = None if cause_choice == 'none' else (tgt if cause_choice == 'same' else rng.choice(active_names))
                        step_detail += f' tgt={tgt}({tmeta["access"]}) cb={cb}'
                        if tmeta['kind'] == 'call':
                            new_e = nt.Entry(ref=tmeta['ref'], body=nt.ToolCall(
                                call_id=tmeta['call_id'], arguments=nt.ReadFileArgs(path=f's{st}.py'), unanswered=False,
                            ))
                        elif tmeta['kind'] == 'prompt':
                            new_e = _prompt_entry(f'upd-{st}', ref=tmeta['ref'])
                        else:
                            new_e = _text_entry(f'upd-{st}', ref=tmeta['ref'])
                        ad.queue(actor, NormalizeIncrementalResult(
                            updates=(NormalizedEntryUpdate(native_row=tgt, part_index=0, entry=new_e, caused_by_row=cb),),
                            state={'s': st + 10},
                        ))
                        if tmeta['access'] == 'retained':
                            expect_refused = True
                        else:
                            touched_conc = tmeta['conc']
                            if cb is None:
                                touched_cause_none = True
                            else:
                                touched_cause_conc = actor_rows[cb]['conc']

                    elif op_kind == 'late_insert':
                        tgt = rng.choice(active_names)
                        tmeta = actor_rows[tgt]
                        cb = rng.choice([None, *active_names])
                        step_detail += f' tgt={tgt}({tmeta["access"]}) cb={cb}'
                        new_e = _text_entry(f'late-{st}', ref=tmeta['ref'])
                        ad.queue(actor, NormalizeIncrementalResult(
                            updates=(NormalizedEntryUpdate(native_row=tgt, part_index=1, entry=new_e, caused_by_row=cb),),
                            state={'s': st + 10},
                        ))
                        if tmeta['access'] == 'retained':
                            expect_refused = True
                        else:
                            touched_conc = tmeta['conc']
                            if cb is None:
                                touched_cause_none = True
                            else:
                                touched_cause_conc = actor_rows[cb]['conc']

                    elif op_kind == 'patch_unanswered':
                        calls = [rn for rn in active_names if actor_rows[rn]['kind'] == 'call']
                        if not calls:
                            continue
                        tgt = rng.choice(calls)
                        tmeta = actor_rows[tgt]
                        cb = rng.choice([None, *active_names])
                        step_detail += f' tgt={tgt}({tmeta["access"]}) cb={cb}'
                        ad.queue(actor, NormalizeIncrementalResult(
                            updates=(NormalizedEntryUpdate(native_row=tgt, part_index=0, unanswered=False, caused_by_row=cb),),
                            state={'s': st + 10},
                        ))
                        if is_written_sess[actor] or tmeta['access'] == 'retained' or tmeta['is_w']:
                            expect_refused = True
                        else:
                            touched_conc = tmeta['conc']
                            if cb is None:
                                touched_cause_none = True
                            else:
                                touched_cause_conc = actor_rows[cb]['conc']

                    elif op_kind == 'new_row':
                        rname = f'own_{st}'
                        first_turn = actor_rows[active_names[0]]['turn_id']
                        # Optionally emit a ToolResult linking to a call row in actor!
                        calls = [rn for rn in active_names if actor_rows[rn]['kind'] == 'call']
                        if calls and rng.random() < 0.5:
                            ctgt = rng.choice(calls)
                            res_e = nt.Entry(
                                body=nt.ToolResult(
                                    call_id=actor_rows[ctgt]['call_id'], tool='read_file',
                                    content=(nt.TextPart(text=f'res-{st}'),),
                                    detail=nt.ReadFileDetail(outcome='ok'),
                                ),
                                role='harness', ref=rname,
                            )
                            ad.queue(actor, NormalizeIncrementalResult(
                                rows=(NormalizedRowRecord(
                                    native_row=rname, turn_id=first_turn, entries=(res_e,),
                                    result_links={0: NormalizedResultLink(call_row=ctgt, answers=True)},
                                ),),
                                state={'s': st + 10},
                            ))
                            actor_rows[rname] = {
                                'conc': (actor, rname), 'access': 'own', 'is_w': False, 'active': True,
                                'kind': 'res', 'ref': rname, 'call_id': actor_rows[ctgt]['call_id'], 'turn_id': first_turn,
                            }
                            views[actor].append((rname, 'tool_result', True))
                        else:
                            ad.queue(actor, NormalizeIncrementalResult(
                                rows=(NormalizedRowRecord(
                                    native_row=rname, turn_id=first_turn, entries=(_text_entry(f'own-{st}', ref=rname),),
                                ),),
                                state={'s': st + 10},
                            ))
                            actor_rows[rname] = {
                                'conc': (actor, rname), 'access': 'own', 'is_w': False, 'active': True,
                                'kind': 'text', 'ref': rname, 'call_id': None, 'turn_id': first_turn,
                            }
                            views[actor].append((rname, 'reply', True))

                    elif op_kind == 'turn_meta':
                        first_turn = actor_rows[active_names[0]]['turn_id']
                        valid_cbs = [rn for rn in active_names if not actor_rows[rn].get('no_row_rec')]
                        cb = rng.choice([None, *valid_cbs])
                        ad.queue(actor, NormalizeIncrementalResult(
                            turns=(NormalizedTurnMeta(id=first_turn, model=f'm-{st}', caused_by_row=cb),),
                            state={'s': st + 10},
                        ))

                    elif op_kind == 'rotate':
                        tgt = rng.choice(active_names)
                        alias_name = f'rot_{st}'
                        ad.queue(actor, NormalizeIncrementalResult(
                            row_aliases=((alias_name, tgt),),
                            state={'s': st + 10},
                        ))
                        actor_rows[alias_name] = dict(actor_rows[tgt])

                    elif op_kind == 'rewind':
                        in_view = [r[0] for r in views[actor][1:] if r[2] and r[0] in actor_rows and actor_rows[r[0]]['active']]
                        if not in_view:
                            continue
                        if rng.random() < 0.35 and len(views[actor]) >= 2 and views[actor][-1][2] and views[actor][-1][0] in in_view:
                            # In-session cut_after_row cutting the last active row of actor.
                            cut_tgt = views[actor][-1][0]
                            keep_row = views[actor][-2][0]
                            if keep_row in actor_rows and actor_rows[keep_row]['active'] and not actor_rows[cut_tgt]['is_w']:
                                new_cut_by = f'cb_{st}'
                                first_turn = actor_rows[active_names[0]]['turn_id']
                                tgt_conc = actor_rows[cut_tgt]['conc']
                                ad.queue(actor, NormalizeIncrementalResult(
                                    rewinds=(NormalizedRewind(cut_after_row=keep_row, cut_by_row=new_cut_by),),
                                    rows=(NormalizedRowRecord(
                                        native_row=new_cut_by, turn_id=first_turn,
                                        entries=(_text_entry(f'after-cut-{st}', ref=new_cut_by),),
                                    ),),
                                    state={'s': st + 10},
                                ))
                                for rn, rm in actor_rows.items():
                                    if rm['conc'] == tgt_conc:
                                        rm['active'] = False
                                actor_rows[new_cut_by] = {
                                    'conc': (actor, new_cut_by), 'access': 'own', 'is_w': False, 'active': True,
                                    'kind': 'text', 'ref': new_cut_by, 'call_id': None, 'turn_id': first_turn,
                                }
                                views[actor] = [(r[0], r[1], False if r[0] == cut_tgt else r[2]) for r in views[actor]]
                                views[actor].append((new_cut_by, 'reply', True))
                            else:
                                continue
                        else:
                            tgt = rng.choice(in_view)
                            tgt_conc = actor_rows[tgt]['conc']
                            ad.queue(actor, NormalizeIncrementalResult(
                                rewinds=(NormalizedRewind(off_rows=(tgt,)),),
                                state={'s': st + 10},
                            ))
                            for rn, rm in actor_rows.items():
                                if rm['conc'] == tgt_conc:
                                    rm['active'] = False
                            views[actor] = [(r[0], r[1], False if r[0] == tgt else r[2]) for r in views[actor]]

                    elif op_kind == 'cross_nid_attack':
                        others = [o for o in sessions if o != actor]
                        if not others:
                            continue
                        victim = rng.choice(others)
                        if victim == nid_a and a_phys_nid is not None and rng.random() < 0.5:
                            target_nid_atk, vtgt = a_phys_nid, 'phys0'
                            step_detail += ' tgt=phys0(unreg_phys)'
                        else:
                            v_rows = [rn for rn, rm in oracle_rows[victim].items() if rm['active']]
                            if not v_rows:
                                continue
                            vtgt = rng.choice(v_rows)
                            target_nid_atk = victim
                            step_detail += f' tgt={vtgt}({sess_labels[victim]})'
                        ad.queue(actor, NormalizeIncrementalResult(
                            updates=(NormalizedEntryUpdate(
                                native_id=target_nid_atk, native_row=vtgt, part_index=0,
                                entry=_text_entry(f'attack-{st}', ref=vtgt),
                            ),),
                            state={'s': st + 10},
                        ))
                        expect_refused = True

                    elif op_kind == 'ancestor_cause_attack':
                        if actor == nid_a or 'a_priv' in actor_rows:
                            continue
                        tgt = rng.choice(active_names)
                        tmeta = actor_rows[tgt]
                        use_patch_atk = (tmeta['kind'] == 'call' and rng.random() < 0.5)
                        step_detail += f' tgt={tgt}({tmeta["access"]}) unbound_cb=a_priv patch={use_patch_atk}'
                        if use_patch_atk:
                            upd_atk = NormalizedEntryUpdate(
                                native_row=tgt, part_index=0, unanswered=False, caused_by_row='a_priv',
                            )
                        else:
                            new_e = (
                                nt.Entry(ref=tmeta['ref'], body=nt.ToolCall(
                                    call_id=tmeta['call_id'], arguments=nt.ReadFileArgs(path=f'hk{st}.py'), unanswered=False,
                                ))
                                if tmeta['kind'] == 'call'
                                else (_prompt_entry(f'hk-{st}', ref=tmeta['ref']) if tmeta['kind'] == 'prompt' else _text_entry(f'hk-{st}', ref=tmeta['ref']))
                            )
                            upd_atk = NormalizedEntryUpdate(
                                native_row=tgt, part_index=0, entry=new_e, caused_by_row='a_priv',
                            )
                        ad.queue(actor, NormalizeIncrementalResult(updates=(upd_atk,), state={'s': st + 10}))
                        expect_refused = True

                    elif op_kind == 'ancestor_rotate_attack':
                        if actor == nid_a or 'a_priv' in actor_rows:
                            continue
                        grab = f'grab_{st}'
                        step_detail += f' grab={grab}->a_priv'
                        ad.queue(actor, NormalizeIncrementalResult(
                            row_aliases=((grab, 'a_priv'),),
                            updates=(NormalizedEntryUpdate(
                                native_row=grab, part_index=0, entry=_text_entry(f'hijack-{st}', ref='a_priv'),
                            ),),
                            state={'s': st + 10},
                        ))
                        actor_rows[grab] = {
                            'conc': (actor, grab), 'access': 'own', 'is_w': False, 'active': True,
                            'kind': 'text', 'ref': 'a_priv', 'call_id': None, 'turn_id': 'preamble',
                            'no_row_rec': True,
                        }
                        views[actor].append((grab, 'reply', True))

                    refused = False
                    actor_after = None
                    try:
                        actor_after = _read_pair(actor)
                    except transcripts.Unavailable:
                        refused = True
                        views[actor] = view_snapshot_backup
                        oracle_rows[actor] = oracle_backup
                    if expect_refused:
                        self.assertTrue(refused, f'seed={seed} step={st} {step_detail} expected refusal')
                    else:
                        self.assertFalse(refused, f'seed={seed} step={st} {step_detail} unexpectedly refused')
                        # Own-session check: actor's own turn details stay intact; written turns ignore
                        # non-post-write causes (None, written, retained, or rotated aliases to them) and
                        # accept post-write own causes.
                        if op_kind == 'turn_meta':
                            first_meta = actor_rows[active_names[0]]
                            expected_tid = first_meta.get('stored_tid', first_turn)
                            is_written_turn = first_meta['is_w'] or first_meta['access'] == 'retained'
                            cause_is_post_write = (
                                cb is not None
                                and not actor_rows[cb]['is_w']
                                and actor_rows[cb]['access'] != 'retained'
                            )
                            a_models_v = {tid: meta[3] for tid, meta, _ in actor_after[0]}
                            a_models_s = {tid: meta[3] for tid, meta, _ in actor_after[1]}
                            b_models_v = {tid: meta[3] for tid, meta, _ in last_snaps[actor][0]}
                            b_models_s = {tid: meta[3] for tid, meta, _ in last_snaps[actor][1]}
                            v_tid = expected_tid if expected_tid in a_models_v else (first_turn if first_turn in a_models_v else None)
                            s_tid = expected_tid if expected_tid in a_models_s else (first_turn if first_turn in a_models_s else None)
                            if is_written_turn and not cause_is_post_write:
                                if v_tid is not None and v_tid in b_models_v:
                                    self.assertEqual(
                                        a_models_v[v_tid], b_models_v[v_tid],
                                        f'seed={seed} step={st} {step_detail} view overwrote written turn via non-post-write cause {cb}',
                                    )
                                if s_tid is not None and s_tid in b_models_s:
                                    self.assertEqual(
                                        a_models_s[s_tid], b_models_s[s_tid],
                                        f'seed={seed} step={st} {step_detail} store-only overwrote written turn via non-post-write cause {cb}',
                                    )
                            else:
                                if v_tid is not None:
                                    self.assertEqual(
                                        a_models_v[v_tid], f'm-{st}',
                                        f'seed={seed} step={st} {step_detail} actor view missed own turn_meta',
                                    )
                                if s_tid is not None:
                                    self.assertEqual(
                                        a_models_s[s_tid], f'm-{st}',
                                        f'seed={seed} step={st} {step_detail} actor store-only missed own turn_meta',
                                    )
                        elif op_kind not in ('rewind', 'ancestor_rotate_attack'):
                            bef_v_tids = {tid for tid, _, _ in last_snaps[actor][0]}
                            bef_s_tids = {tid for tid, _, _ in last_snaps[actor][1]}
                            self.assertEqual(
                                [(tid, meta) for tid, meta, _ in actor_after[0] if tid in bef_v_tids],
                                [(tid, meta) for tid, meta, _ in last_snaps[actor][0]],
                                f'seed={seed} step={st} {step_detail} altered actor view turn details',
                            )
                            self.assertEqual(
                                [(tid, meta) for tid, meta, _ in actor_after[1] if tid in bef_s_tids],
                                [(tid, meta) for tid, meta, _ in last_snaps[actor][1]],
                                f'seed={seed} step={st} {step_detail} altered actor store-only turn details',
                            )
                        last_snaps[actor] = actor_after

                    # Verify the invariant for EVERY session O != actor (and for actor too if refused!).
                    check_sessions = sessions if refused else [o for o in sessions if o != actor]
                    for other in check_sessions:
                        after_v, after_s = _read_pair(other)
                        bef_v, bef_s = last_snaps[other]
                        # Determine whether oracle allows ANY entry change in `other`.
                        allowed_refs: set[str] = set()
                        if not refused and touched_conc is not None:
                            cause_active_in_other = touched_cause_none or any(
                                rm['active'] and rm['conc'] == touched_cause_conc
                                for rm in oracle_rows[other].values()
                            )
                            if cause_active_in_other:
                                for rm in oracle_rows[other].values():
                                    if rm['active'] and rm['access'] != 'retained' and rm['conc'] == touched_conc:
                                        allowed_refs.add(rm['ref'])
                        if not allowed_refs:
                            self.assertEqual(
                                after_v, bef_v,
                                f'seed={seed} step={st} {step_detail} leaked into passive view read of {sess_labels[other]}',
                            )
                            self.assertEqual(
                                after_s, bef_s,
                                f'seed={seed} step={st} {step_detail} leaked into passive store-only read of {sess_labels[other]}',
                            )
                        else:
                            # Even when an entry is truly shared, turn count/IDs/metadata and all non-shared entries stay identical!
                            for mode_name, bef_snap, aft_snap in (('view', bef_v, after_v), ('store', bef_s, after_s)):
                                self.assertEqual(
                                    [(tid, meta) for tid, meta, _ in aft_snap],
                                    [(tid, meta) for tid, meta, _ in bef_snap],
                                    f'seed={seed} step={st} {step_detail} changed turn meta in {mode_name} of {sess_labels[other]}',
                                )
                                for (_, _, b_es), (_, _, a_es) in zip(bef_snap, aft_snap):
                                    self.assertEqual(
                                        [e for e in a_es if e[0] not in allowed_refs],
                                        [e for e in b_es if e[0] not in allowed_refs],
                                        f'seed={seed} step={st} {step_detail} changed unshared entry in {mode_name} of {sess_labels[other]}',
                                    )
                        last_snaps[other] = (after_v, after_s)

                # 4. Persisted vs rebuilt index parity: unlink every index.dat and assert every session's
                #    view-backed and store-only reads stay identical after rebuild_index.
                before_rebuild = {nid: _read_pair(nid) for nid in sessions}
                for idx_file in (ag / normalized_store.STORE_DIR).glob('**/index.dat'):
                    idx_file.unlink()
                for nid in sessions:
                    self.assertEqual(
                        _read_pair(nid), before_rebuild[nid],
                        f'seed={seed} rebuild_index parity diverged for {sess_labels[nid]}',
                    )

                # 5. Lazy known_rows unshared-alias owner check (line 1054): an unshared session U_al
                #    holding a public alias to shareable 'laz_r' on A must NOT disambiguate 'laz_r'
                #    (against shareable C_amb) for a multi-slice copy F_lazy whose copy_owner is U_al.
                if seed % 3 == 0:
                    from multiverse.harnesses.types import SessionHandle
                    from multiverse.universe import records

                    nid_ual, nid_amb, nid_flz = str(uuid4()), str(uuid4()), str(uuid4())
                    views[nid_a].extend([('laz_anc', 'prompt', True), ('laz_r', 'reply', True)])
                    write_json(ag / 'properties.json', {**props, 'native_session_id': nid_a})
                    ad.queue(nid_a, NormalizeIncrementalResult(
                        turns=(NormalizedTurnMeta(id='laz_anc', kind='prompt', source='person'),),
                        rows=(
                            NormalizedRowRecord(native_row='laz_anc', turn_id='laz_anc', entries=(_prompt_entry('a-anc', ref='laz_anc'),)),
                            NormalizedRowRecord(native_row='laz_r', turn_id='laz_anc', entries=(_text_entry('a-laz', ref='laz_r'),)),
                        ),
                        state={'s': 990},
                    ))
                    normalization.read_normalized(self.root, ag)
                    views[nid_ual] = [('laz_r', 'reply', True), ('ual_own', 'prompt', True)]
                    write_json(ag / 'properties.json', {**props, 'native_session_id': nid_ual})
                    ad.queue(nid_ual, NormalizeIncrementalResult(
                        matched_rows=('laz_r',), matched_row_turns={'laz_r': 'laz_anc'},
                        turns=(NormalizedTurnMeta(id='ual_own', kind='prompt', source='person'),),
                        rows=(NormalizedRowRecord(native_row='ual_own', turn_id='ual_own', entries=(_prompt_entry('u-own', ref='ual_own'),)),),
                        state={'s': 1},
                    ))
                    normalization.read_normalized(self.root, ag)
                    views[nid_amb] = [('laz_anc', 'prompt', True), ('laz_r', 'reply', True)]
                    write_json(ag / 'properties.json', {**props, 'native_session_id': nid_amb})
                    ad.queue(nid_amb, NormalizeIncrementalResult(
                        matched_rows=('laz_anc',), matched_row_turns={'laz_anc': 'laz_anc'},
                        rows=(NormalizedRowRecord(native_row='laz_r', turn_id='laz_anc', entries=(_text_entry('amb-laz', ref='laz_r'),)),),
                        state={'s': 1},
                    ))
                    normalization.read_normalized(self.root, ag)
                    views[nid_flz] = [('ual_own', 'prompt', True), ('laz_r', 'reply', True)]
                    write_json(ag / 'properties.json', {**props, 'native_session_id': nid_flz})
                    sess_flz = SessionHandle.from_records(
                        records.properties(ag / 'properties.json'), records.runtime(ag / 'runtime.json'), ag,
                    )
                    ad.queue(nid_flz, NormalizeIncrementalResult(
                        matched_rows=('ual_own',), matched_row_turns={'ual_own': 'ual_own'},
                        state={'s': 1}, has_more=True,
                    ))
                    normalized_store.sync_session_slice(self.root, ag, ad, sess_flz, max_batches=1)
                    write_json(ag / 'properties.json', {**props, 'native_session_id': nid_ual})
                    sess_ual = SessionHandle.from_records(
                        records.properties(ag / 'properties.json'), records.runtime(ag / 'runtime.json'), ag,
                    )
                    ad.queue(nid_ual, NormalizeIncrementalResult(unshared=True))
                    normalized_store.sync_session_slice(self.root, ag, ad, sess_ual, max_batches=1)
                    flz_saw_laz: list[bool] = []
                    prev_inc_laz = ad.normalize_incremental

                    def _laz_spy(req, *, reader=None, _nid=nid_flz, _prev=prev_inc_laz):
                        if req.session.native_id == _nid:
                            flz_saw_laz.append('laz_r' in req.known_rows)
                        return _prev(req, reader=reader)

                    ad.normalize_incremental = _laz_spy
                    try:
                        write_json(ag / 'properties.json', {**props, 'native_session_id': nid_flz})
                        ad.queue(nid_flz, NormalizeIncrementalResult(
                            rows=(NormalizedRowRecord(native_row='laz_r', turn_id='ual_own', entries=(_text_entry('flz-laz', ref='laz_r'),)),),
                            state={'s': 2}, has_more=False,
                        ))
                        normalized_store.sync_session_slice(self.root, ag, ad, sess_flz, max_batches=1)
                    finally:
                        ad.normalize_incremental = prev_inc_laz
                    self.assertEqual(flz_saw_laz, [False],
                                     f'seed={seed} lazy known_rows let unshared U_al disambiguate shareable laz_r: {flz_saw_laz}')

    def test_unregistered_physical_row_id_cannot_be_written_by_another_session(self):
        """The physical namespace behind a rotation alias still belongs to its session."""
        agent_dir, owner_id = self._make_agent()
        physical_id, other_id = str(uuid4()), str(uuid4())
        props = read_json(agent_dir / 'properties.json')
        adapter = FakeIncrementalAdapter(self.work / 'native-home')
        adapter.queue(owner_id, NormalizeIncrementalResult(
            rows=(
                NormalizedRowRecord(native_row='p', turn_id='p', entries=(_prompt_entry('base', ref='p'),)),
                NormalizedRowRecord(native_id=physical_id, native_row='t', turn_id='p',
                                    entries=(_text_entry('original', ref='t'),)),
            ),
            turns=(NormalizedTurnMeta(id='p', kind='prompt', source='person'),),
            state={'ready': True},
        ))

        def texts() -> list[str]:
            page = normalization.read_normalized(self.root, agent_dir)
            return [e.body.parts[0].text for t in page.transcript.turns for e in t.entries]

        with patch('multiverse.harnesses.load', return_value=adapter):
            self.assertEqual(texts(), ['base', 'original'])
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': other_id})
            adapter.queue(other_id, NormalizeIncrementalResult(matched_rows=('p',), matched_row_turns={'p': 'p'}, state={'ready': True}))
            self.assertEqual(texts(), ['base'])
            adapter.queue(other_id, NormalizeIncrementalResult(
                updates=(NormalizedEntryUpdate(native_id=physical_id, native_row='t',
                                               entry=_text_entry('other update', ref='t')),),
                state={'ready': True},
            ))
            with self.assertRaises(transcripts.Unavailable):
                texts()
            write_json(agent_dir / 'properties.json', props)
            self.assertEqual(texts(), ['base', 'original'])

    def test_copy_of_retained_row_preserves_all_parts(self):
        """Inheriting a written prefix cannot drop a part of a retained source row."""
        agent_dir, original = self._make_agent()
        written, child = str(uuid4()), str(uuid4())
        props = read_json(agent_dir / 'properties.json')
        adapter = FakeIncrementalAdapter(self.work / 'native-home')
        adapter.queue(original, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='p', turn_id='p', entries=(_prompt_entry('prompt', ref='p'),)),
                NormalizedRowRecord(native_row='r', turn_id='p',
                                    entries=(_text_entry('first', ref='r'), _text_entry('second', ref='r'))),
            ),
            state={'ready': True},
        ))

        def texts() -> list[str]:
            page = normalization.read_normalized(self.root, agent_dir)
            return [e.body.parts[0].text for t in page.transcript.turns for e in t.entries]

        with patch('multiverse.harnesses.load', return_value=adapter):
            self.assertEqual(texts(), ['prompt', 'first', 'second'])
            normalized_store.record_written_session(
                agent_dir, source_harness='claude', source_native_id=original, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=written, files=(NormalizedFile(path='written.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='wp', rows=(WrittenRowLink(native_row='wp', turn_index=0, entry_index=0),),
                    ),
                ),
            )
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': written})
            self.assertEqual(texts(), ['prompt', 'first', 'second'])
            write_json(agent_dir / 'properties.json', {**props, 'native_session_id': child})
            adapter.queue(child, NormalizeIncrementalResult(
                rewinds=(NormalizedRewind(source_native_id=written, cut_after_row='r'),),
                state={'ready': True},
            ))
            self.assertEqual(texts(), ['prompt', 'first', 'second'])

    def test_growing_original_matching_fork_preamble_row_keeps_own_turn_without_file(self):
        """Per-match local turn placement keeps both original and fork in their own turns without files, and omitted unproved matches replay as the session's own."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        # Part 1: Explicit matched_row_turns — both O and F share u4/u5/u6 and keep their own turns without files,
        # plus matched_row_turns={row: None} creates no empty turn.
        ag, nid_o = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props = read_json(ag / 'properties.json')
        nid_f = str(uuid4())
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        views: dict[str, list[tuple[str, str]]] = {
            nid_o: [('u0', 'prompt'), ('u2', 'prompt'), ('u4', 'compaction')],
            nid_f: [('u4', 'compaction'), ('u5', 'reply'), ('u6', 'reply'), ('z0', 'reply')],
        }
        force_absent: set[str] = set()

        def _view_fn(session, *args, **kwargs):
            if session.native_id in force_absent:
                raise transcripts.Unavailable('gone', native_absent=True)
            spec = views[session.native_id]
            facts = tuple(
                RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                for i, (r, l) in enumerate(spec)
            )
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        ad.transcript_view = _view_fn
        ad.queue(nid_o, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='u0', kind='prompt', source='person'),
                NormalizedTurnMeta(id='u2', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='u0', turn_id='u0', entries=(_prompt_entry('p0', ref='u0'),)),
                NormalizedRowRecord(native_row='u2', turn_id='u2', entries=(_prompt_entry('p2', ref='u2'),)),
                NormalizedRowRecord(native_row='u4', turn_id='u2', entries=(_text_entry('comp', ref='u4'),)),
            ),
            state={'s': 1},
        ))
        ad.queue(nid_f, NormalizeIncrementalResult(
            matched_rows=('u4',),
            matched_row_turns={'u4': 'preamble'},
            row_order=('u4', 'u5', 'u6', 'z0'),
            turns=(NormalizedTurnMeta(id='preamble', kind='preamble', source='harness'),),
            rows=(
                NormalizedRowRecord(native_row='u5', turn_id='preamble', entries=()),
                NormalizedRowRecord(native_row='u6', turn_id='preamble', entries=()),
                NormalizedRowRecord(native_row='z0', turn_id=None, entries=()),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f})
            normalization.read_normalized(self.root, ag)
            # Original O grows to u5, u6 (in O's u2), z0 (turn_id=None — outside any turn), and u7 (new prompt turn).
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_o})
            views[nid_o].extend([('u5', 'reply'), ('u6', 'reply'), ('z0', 'reply'), ('u7', 'prompt')])
            ad.queue(nid_o, NormalizeIncrementalResult(
                matched_rows=('u5', 'u6', 'z0'),
                matched_row_turns={'u5': 'u2', 'u6': 'u2', 'z0': None},
                row_order=('u5', 'u6', 'z0', 'u7'),
                turns=(NormalizedTurnMeta(id='u7', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='u7', turn_id='u7', entries=(_prompt_entry('p7', ref='u7'),)),),
                state={'s': 2},
            ))
            page_o_view = normalization.read_normalized(self.root, ag)
            self.assertEqual([(t.id, len(t.entries)) for t in page_o_view.transcript.turns], [('u0', 1), ('u2', 2), ('u7', 1)])
            force_absent.add(nid_o)
            page_o_store = normalization.read_normalized(self.root, ag)
            self.assertEqual([(t.id, len(t.entries)) for t in page_o_store.transcript.turns], [('u0', 1), ('u2', 2), ('u7', 1)])
            force_absent.clear()
            # Fork F places shared u4 in F's own preamble with NO borrowed 'u2' turn when its file is gone!
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f})
            force_absent.add(nid_f)
            page_f_store = normalization.read_normalized(self.root, ag)
            self.assertEqual([(t.id, len(t.entries)) for t in page_f_store.transcript.turns], [('preamble', 1)])

        # Part 2: Fallback when matched_row_turns is OMITTED — core replays unproved matches with those rows excluded
        # from known_rows so the adapter emits them as the session's own, never borrowing another session's turn!
        ag2, nid_o2 = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir2 = ag2 / 'launches' / 'launch-1'
        cdir2.mkdir(parents=True, exist_ok=True)
        write_json(cdir2 / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props2 = read_json(ag2 / 'properties.json')
        nid_f2 = str(uuid4())
        ad2 = FakeIncrementalAdapter(self.work / 'native-home')
        views2: dict[str, list[tuple[str, str]]] = {
            nid_o2: [('u0', 'prompt'), ('u2', 'prompt'), ('u4', 'compaction')],
            nid_f2: [('u4', 'compaction'), ('u5', 'reply')],
        }
        absent2: set[str] = set()
        replay_counts = {'f2': 0, 'o2_b2': 0}

        def _view_fn2(session, *args, **kwargs):
            if session.native_id in absent2:
                raise transcripts.Unavailable('gone', native_absent=True)
            spec = views2[session.native_id]
            facts = tuple(
                RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                for i, (r, l) in enumerate(spec)
            )
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad2.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        def _dyn_inc(req, *, reader=None):
            nid = req.session.native_id
            st = req.state or {}
            if nid == nid_o2 and not st:
                return NormalizeIncrementalResult(
                    turns=(
                        NormalizedTurnMeta(id='u0', kind='prompt', source='person'),
                        NormalizedTurnMeta(id='u2', kind='prompt', source='person'),
                    ),
                    rows=(
                        NormalizedRowRecord(native_row='u0', turn_id='u0', entries=(_prompt_entry('p0', ref='u0'),)),
                        NormalizedRowRecord(native_row='u2', turn_id='u2', entries=(_prompt_entry('p2', ref='u2'),)),
                        NormalizedRowRecord(native_row='u4', turn_id='u2', entries=(_text_entry('comp', ref='u4'),)),
                    ),
                    state={'step': 1},
                )
            if nid == nid_f2 and not st:
                replay_counts['f2'] += 1
                # Legacy adapter omitting matched_row_turns: matches u4 only if core advertises it in known_rows.
                if 'u4' in req.known_rows:
                    return NormalizeIncrementalResult(
                        matched_rows=('u4',),
                        row_order=('u4', 'u5'),
                        turns=(NormalizedTurnMeta(id='preamble', kind='preamble', source='harness'),),
                        rows=(NormalizedRowRecord(native_row='u5', turn_id='preamble', entries=()),),
                        state={'step': 1},
                    )
                return NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='preamble', kind='preamble', source='harness'),),
                    rows=(
                        NormalizedRowRecord(native_row='u4', turn_id='preamble', entries=(_text_entry('comp', ref='u4'),)),
                        NormalizedRowRecord(native_row='u5', turn_id='preamble', entries=()),
                    ),
                    state={'step': 1},
                )
            if nid == nid_o2 and st.get('step') == 1 and len(views2[nid_o2]) > 3:
                replay_counts['o2_b2'] += 1
                if 'u5' in req.known_rows:
                    return NormalizeIncrementalResult(
                        matched_rows=('u5',),
                        row_order=('u5', 'u7'),
                        turns=(NormalizedTurnMeta(id='u7', kind='prompt', source='person'),),
                        rows=(NormalizedRowRecord(native_row='u7', turn_id='u7', entries=(_prompt_entry('p7', ref='u7'),)),),
                        state={'step': 2},
                    )
                return NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='u7', kind='prompt', source='person'),),
                    rows=(
                        NormalizedRowRecord(native_row='u5', turn_id='u2', entries=()),
                        NormalizedRowRecord(native_row='u7', turn_id='u7', entries=(_prompt_entry('p7', ref='u7'),)),
                    ),
                    state={'step': 2},
                )
            return NormalizeIncrementalResult(state=st)

        ad2.transcript_view = _view_fn2
        ad2.normalize_incremental = _dyn_inc
        with patch('multiverse.harnesses.load', return_value=ad2):
            normalization.read_normalized(self.root, ag2)
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_f2})
            normalization.read_normalized(self.root, ag2)
            # Fork F2 replayed with u4 excluded from known_rows and stored u4 in its own preamble!
            self.assertEqual(replay_counts['f2'], 2)
            absent2.add(nid_f2)
            page_f2_store = normalization.read_normalized(self.root, ag2)
            self.assertEqual([(t.id, len(t.entries)) for t in page_f2_store.transcript.turns], [('preamble', 1)])
            absent2.clear()
            # Original O2 grows; since F2 stored u5 in preamble in its own conversation, O2 keeps u0, u2, u7!
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_o2})
            views2[nid_o2].extend([('u5', 'reply'), ('u7', 'prompt')])
            normalization.read_normalized(self.root, ag2)
            absent2.add(nid_o2)
            page_o2_store = normalization.read_normalized(self.root, ag2)
            self.assertEqual([(t.id, len(t.entries)) for t in page_o2_store.transcript.turns], [('u0', 1), ('u2', 2), ('u7', 1)])
            absent2.clear()

        # Part 3: A broken adapter that ignores known_rows exclusion on replay fails closed with Unavailable (no loop).
        ag3, nid_o3 = self._make_agent(runtime_extra={'state': 'stopped'})
        props3 = read_json(ag3 / 'properties.json')
        nid_f3 = str(uuid4())
        ad3 = FakeIncrementalAdapter(self.work / 'native-home')
        views3 = {nid_o3: [('u0', 'prompt'), ('u2', 'prompt'), ('u4', 'compaction')], nid_f3: [('u4', 'compaction')]}

        def _view_fn3(session, *args, **kwargs):
            spec = views3[session.native_id]
            facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                          for i, (r, l) in enumerate(spec))
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad3.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        def _broken_inc(req, *, reader=None):
            if req.session.native_id == nid_o3:
                return NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='u0', kind='prompt', source='person'),
                           NormalizedTurnMeta(id='u2', kind='prompt', source='person')),
                    rows=(NormalizedRowRecord(native_row='u0', turn_id='u0', entries=(_prompt_entry('p0', ref='u0'),)),
                          NormalizedRowRecord(native_row='u2', turn_id='u2', entries=(_prompt_entry('p2', ref='u2'),)),
                          NormalizedRowRecord(native_row='u4', turn_id='u2', entries=(_text_entry('comp', ref='u4'),))),
                    state={'s': 1},
                )
            return NormalizeIncrementalResult(matched_rows=('u4',), state={'s': 1})

        ad3.transcript_view = _view_fn3
        ad3.normalize_incremental = _broken_inc
        with patch('multiverse.harnesses.load', return_value=ad3):
            normalization.read_normalized(self.root, ag3)
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': nid_f3})
            with self.assertRaises(transcripts.Unavailable):
                normalization.read_normalized(self.root, ag3)

        # Part 3b: Strict no-borrowing when matched_row_turns omits an opener row (src_tid == rid) whose
        # fork places it in 'preamble' (replays as own), AND explicit None on an entry-bearing off-history
        # matched row is accepted without inventing a turn.
        ag3b, nid_o3b = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir3b = ag3b / 'launches' / 'launch-1'
        cdir3b.mkdir(parents=True, exist_ok=True)
        write_json(cdir3b / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props3b = read_json(ag3b / 'properties.json')
        nid_f3b, nid_f3c = str(uuid4()), str(uuid4())
        ad3b = FakeIncrementalAdapter(self.work / 'native-home')
        absent3b: set[str] = set()
        views3b = {
            nid_o3b: [('u1', 'prompt'), ('r_off', 'reply')],
            nid_f3b: [('u1', 'reply')],
            nid_f3c: [('u1', 'prompt')],
        }
        f3b_calls = [0]

        def _view_fn3b(session, *args, **kwargs):
            if session.native_id in absent3b:
                raise transcripts.Unavailable('gone', native_absent=True)
            spec = views3b[session.native_id]
            facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                          for i, (r, l) in enumerate(spec))
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad3b.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        def _strict_omitted_inc(req, *, reader=None):
            if req.session.native_id == nid_o3b:
                return NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='u1', kind='prompt', source='person'),),
                    rows=(
                        NormalizedRowRecord(native_row='u1', turn_id='u1', entries=(_prompt_entry('u1', ref='u1'),)),
                        NormalizedRowRecord(native_row='r_off', turn_id='u1', entries=(_text_entry('off', ref='r_off'),)),
                    ),
                    state={'s': 1},
                )
            if req.session.native_id == nid_f3c:
                # Explicit None on an off-history entry-bearing row stands on no turn (no stray turn).
                return NormalizeIncrementalResult(
                    matched_rows=('u1', 'r_off'),
                    matched_row_turns={'u1': 'u1', 'r_off': None},
                    rewinds=(NormalizedRewind(off_rows=('r_off',)),),
                    state={'s': 1},
                )
            f3b_calls[0] += 1
            if 'u1' in req.known_rows:
                # Omitted matched_row_turns on opener row u1 (src_tid == rid): must NOT borrow 'u1'!
                return NormalizeIncrementalResult(matched_rows=('u1',), state={'s': 1})
            return NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='preamble', kind='preamble', source='harness'),),
                rows=(NormalizedRowRecord(native_row='u1', turn_id='preamble', entries=(_text_entry('u1-pre', ref='u1'),)),),
                state={'s': 1},
            )

        ad3b.transcript_view = _view_fn3b
        ad3b.normalize_incremental = _strict_omitted_inc
        with patch('multiverse.harnesses.load', return_value=ad3b):
            normalization.read_normalized(self.root, ag3b)
            write_json(ag3b / 'properties.json', {**props3b, 'native_session_id': nid_f3b})
            normalization.read_normalized(self.root, ag3b)
            self.assertEqual(f3b_calls[0], 2)
            absent3b.add(nid_f3b)
            page_f3b = normalization.read_normalized(self.root, ag3b)
            self.assertEqual([t.id for t in page_f3b.transcript.turns], ['preamble'])
            write_json(ag3b / 'properties.json', {**props3b, 'native_session_id': nid_f3c})
            normalization.read_normalized(self.root, ag3b)
            absent3b.add(nid_f3c)
            page_f3c = normalization.read_normalized(self.root, ag3b)
            self.assertEqual([(t.id, [e.ref for e in t.entries]) for t in page_f3c.transcript.turns], [('u1', ['u1'])])

        # Part 4: Fork of a written session renaming a matched written turn to local key 't_local' while mapping
        # pre-prompt metadata row to 'preamble': source written turn details & causal revisions clone onto 't_local'
        # only, never leaking into 'preamble'.
        ag4, nid_s4 = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir4 = ag4 / 'launches' / 'launch-1'
        cdir4.mkdir(parents=True, exist_ok=True)
        write_json(cdir4 / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props4 = read_json(ag4 / 'properties.json')
        nid_w4, nid_f4 = str(uuid4()), str(uuid4())
        ad4 = FakeIncrementalAdapter(self.work / 'native-home')
        ad4.queue(nid_s4, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='src-t1', kind='prompt', source='person', model='m-orig', caused_by_row='s_p1'),
                NormalizedTurnMeta(id='src-t1', end_state='finished', caused_by_row='s_r1'),
            ),
            rows=(
                NormalizedRowRecord(native_row='s_p1', turn_id='src-t1', entries=(_prompt_entry('hi', ref='s_p1'),)),
                NormalizedRowRecord(native_row='s_r1', turn_id='src-t1', entries=(_text_entry('ok', ref='s_r1'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad4):
            normalization.read_normalized(self.root, ag4)
            normalized_store.record_written_session(
                ag4, source_harness='claude', source_native_id=nid_s4, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w4, files=(NormalizedFile(path='w4.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='w_r1',
                        rows=(
                            WrittenRowLink(native_row='w_meta', turn_index=0, entry_index=None, turn_ref='w_t1', turn_kind='prompt'),
                            WrittenRowLink(native_row='w_p1', turn_index=0, entry_index=0, turn_ref='w_t1', turn_kind='prompt'),
                            WrittenRowLink(native_row='w_r1', turn_index=0, entry_index=1, turn_ref='w_t1', turn_kind='prompt'),
                        ),
                    ),
                ),
            )
            write_json(ag4 / 'properties.json', {**props4, 'native_session_id': nid_w4})
            normalization.read_normalized(self.root, ag4)
            write_json(ag4 / 'properties.json', {**props4, 'native_session_id': nid_f4})
            ad4.queue(nid_f4, NormalizeIncrementalResult(
                matched_rows=('w_meta', 'w_p1', 'w_r1'),
                matched_row_turns={'w_meta': 'preamble', 'w_p1': 't_local', 'w_r1': 't_local'},
                row_order=('w_meta', 'w_p1', 'w_r1'),
                state={'f': 1},
            ))
            page_f4 = normalization.read_normalized(self.root, ag4)
            self.assertEqual([t.id for t in page_f4.transcript.turns], ['t_local'])
            self.assertEqual(page_f4.transcript.turns[0].model, 'm-orig')
            self.assertEqual(page_f4.transcript.turns[0].end_state, 'finished')
            self.assertEqual([e.ref for e in page_f4.transcript.turns[0].entries], ['s_p1', 's_r1'])

    def test_ancestry_cause_and_row_alias_hijacks_are_blocked(self):
        """A fork cannot hijack an ancestor's unshared row via caused_by_row or row_aliases."""
        ag, nid_a = self._make_agent()
        nid_b = str(uuid4())
        props = read_json(ag / 'properties.json')
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        ad.queue(nid_a, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p0', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='p0', turn_id='p0', entries=(_prompt_entry('prompt', ref='p0'),)),
                NormalizedRowRecord(native_row='c0', turn_id='p0', entries=(_text_entry('orig-c0', ref='c0'),)),
                NormalizedRowRecord(native_row='a_only', turn_id='p0', entries=(_text_entry('only-in-a', ref='a_only'),)),
            ),
            state={'s': 1},
        ))

        def _texts() -> list[str]:
            page = normalization.read_normalized(self.root, ag)
            return [e.body.parts[0].text for t in page.transcript.turns for e in t.entries if hasattr(e.body, 'parts')]

        with patch('multiverse.harnesses.load', return_value=ad):
            self.assertEqual(_texts(), ['prompt', 'orig-c0', 'only-in-a'])
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_b})
            ad.queue(nid_b, NormalizeIncrementalResult(
                matched_rows=('p0', 'c0'),
                matched_row_turns={'p0': 'p0', 'c0': 'p0'},
                state={'s': 1},
            ))
            self.assertEqual(_texts(), ['prompt', 'orig-c0'])
            # 1. Unbound-ancestor caused_by_row hijack must be refused and leave A untouched.
            ad.queue(nid_b, NormalizeIncrementalResult(
                updates=(NormalizedEntryUpdate(
                    native_row='c0', part_index=0, caused_by_row='a_only',
                    entry=_text_entry('hijacked-by-b', ref='c0'),
                ),),
                state={'s': 2},
            ))
            with self.assertRaises(transcripts.Unavailable):
                _texts()
            write_json(ag / 'properties.json', props)
            self.assertEqual(_texts(), ['prompt', 'orig-c0', 'only-in-a'])

            # 2. Unshared-ancestor row_aliases hijack must never bind A.a_only or mutate A.
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_b})
            ad.queue(nid_b, NormalizeIncrementalResult(
                row_aliases=(('grab', 'a_only'),),
                updates=(NormalizedEntryUpdate(
                    native_row='grab', part_index=0,
                    entry=_text_entry('hijacked-a-only', ref='a_only'),
                ),),
                state={'s': 3},
            ))
            _texts()
            write_json(ag / 'properties.json', props)
            self.assertEqual(_texts(), ['prompt', 'orig-c0', 'only-in-a'])

    def test_unshareable_row_excluded_from_known_rows_in_both_orders_cold_and_lazy(self):
        """A row stored with shareable=False is never offered to other sessions on cold or lazy paths (including rotated physical IDs and after rebuild_index) in either sync order."""
        ag, nid_a = self._make_agent()
        phys_a = str(uuid4())
        nid_b, nid_c, nid_d = str(uuid4()), str(uuid4()), str(uuid4())
        props = read_json(ag / 'properties.json')
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        probes: dict[str, dict[str, bool]] = {}
        orig_inc = ad.normalize_incremental

        def _spy(req, *, reader=None):
            nid = req.session.native_id
            probes[nid] = {
                'p0': 'p0' in req.known_rows,
                'cleared': 'cleared' in req.known_rows,
                'cleared_phys': 'cleared_phys' in req.known_rows,
                'rev_step': 'rev_step' in req.known_rows,
            }
            return orig_inc(req, reader=reader)

        ad.normalize_incremental = _spy

        def _texts() -> list[str]:
            page = normalization.read_normalized(self.root, ag)
            return [e.body.parts[0].text for t in page.transcript.turns for e in t.entries if hasattr(e.body, 'parts')]

        # Order 1: A stores shareable p0 + unshareable cleared & cleared_phys FIRST.
        ad.queue(nid_a, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p0', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='p0', turn_id='p0', entries=(_prompt_entry('p0', ref='p0'),)),
                NormalizedRowRecord(native_row='cleared', turn_id='p0', entries=(_text_entry('a-cleared', ref='cleared'),), shareable=False),
                NormalizedRowRecord(native_id=phys_a, native_row='cleared_phys', turn_id='p0', entries=(_text_entry('a-cleared-phys', ref='cleared_phys'),), shareable=False),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            self.assertEqual(_texts(), ['p0', 'a-cleared', 'a-cleared-phys'])
            # Cold sibling B matches p0, must NOT see cleared or cleared_phys, and stores its own shareable 'cleared' + 'rev_step'.
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_b})
            ad.queue(nid_b, NormalizeIncrementalResult(
                matched_rows=('p0',),
                matched_row_turns={'p0': 'p0'},
                rows=(
                    NormalizedRowRecord(native_row='cleared', turn_id='p0', entries=(_text_entry('b-live', ref='cleared'),)),
                    NormalizedRowRecord(native_row='rev_step', turn_id='p0', entries=(_text_entry('b-rev-live', ref='rev_step'),)),
                ),
                state={'s': 1},
            ))
            self.assertEqual(_texts(), ['p0', 'b-live', 'b-rev-live'])
            self.assertEqual(probes[nid_b], {'p0': True, 'cleared': False, 'cleared_phys': False, 'rev_step': False})

            # Order 2: A syncs 'rev_step' SECOND with shareable=False (degraded copy) while C is registered in conv (lazy path).
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_c})
            ad.queue(nid_c, NormalizeIncrementalResult(matched_rows=('p0',), matched_row_turns={'p0': 'p0'}, state={'s': 1}))
            self.assertEqual(_texts(), ['p0'])
            write_json(ag / 'properties.json', props)
            ad.queue(nid_a, NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='rev_step', turn_id='p0', entries=(_text_entry('a-rev-cleared', ref='rev_step'),), shareable=False),),
                state={'s': 2},
            ))
            self.assertEqual(_texts(), ['p0', 'a-cleared', 'a-cleared-phys', 'a-rev-cleared'])

            # Rebuild index.dat and verify BOTH lazy path (C) and cold path (D) still hide A's unshareable rows and offer B's shareable ones!
            for idx_file in (ag / normalized_store.STORE_DIR).glob('**/index.dat'):
                idx_file.unlink()
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_c})
            ad.queue(nid_c, NormalizeIncrementalResult(
                matched_rows=('cleared', 'rev_step'),
                matched_row_turns={'cleared': 'p0', 'rev_step': 'p0'},
                state={'s': 2},
            ))
            self.assertEqual(_texts(), ['p0', 'b-live', 'b-rev-live'])
            self.assertEqual(probes[nid_c], {'p0': True, 'cleared': True, 'cleared_phys': False, 'rev_step': True})

            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_d})
            ad.queue(nid_d, NormalizeIncrementalResult(
                matched_rows=('p0', 'cleared', 'rev_step'),
                matched_row_turns={'p0': 'p0', 'cleared': 'p0', 'rev_step': 'p0'},
                state={'s': 1},
            ))
            self.assertEqual(_texts(), ['p0', 'b-live', 'b-rev-live'])
            self.assertEqual(probes[nid_d], {'p0': True, 'cleared': True, 'cleared_phys': False, 'rev_step': True})

    def test_fork_of_multi_link_written_row_keeps_caused_turn_details(self):
        """A fork of a session mv2 wrote into claude, codex or antigravity keeps all caused turn details on multi-link written rows (view-backed, store-only, rebuilt index, and rewound-then-gone), ignores fork facts caused by written rows, and applies updates from post-write rows."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        usage_src = nt.TokenUsage(input_tokens=12, output_tokens=7)
        for target_harness in ('claude', 'codex', 'antigravity'):
            with self.subTest(target_harness=target_harness):
                ag, nid_src = self._make_agent(runtime_extra={'state': 'stopped'})
                cdir = ag / 'launches' / 'launch-1'
                cdir.mkdir(parents=True, exist_ok=True)
                write_json(cdir / 'cleanup.json', {
                    'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
                    'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
                })
                props = read_json(ag / 'properties.json')
                nid_w, nid_f, nid_f_cut = str(uuid4()), str(uuid4()), str(uuid4())
                ad_src = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
                ad_tgt = ad_src if target_harness == 'claude' else FakeIncrementalAdapter(self.work / 'native-home', family=target_harness)
                absent: set[str] = set()
                views = {
                    nid_src: [('s1', 'prompt'), ('s2', 'reply'), ('s3', 'reply'), ('s4', 'reply')],
                    nid_w: [('w1', 'prompt'), ('w2', 'reply')],
                    nid_f: [('w1', 'prompt'), ('w2', 'reply')],
                    nid_f_cut: [('w1', 'prompt')],
                }

                def _view(session, *args, **kwargs):
                    if session.native_id in absent:
                        raise transcripts.Unavailable('gone', native_absent=True)
                    spec = views[session.native_id]
                    facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                                  for i, (r, l) in enumerate(spec))
                    return TranscriptView(
                        source=TranscriptSource(state='supported', home=str(ad_tgt.home), format='fixture'),
                        rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
                    )

                ad_src.transcript_view = _view
                ad_tgt.transcript_view = _view
                ad_src.queue(nid_src, NormalizeIncrementalResult(
                    turns=(
                        NormalizedTurnMeta(
                            id='s1', kind='prompt', source='person', source_format='claude-jsonl',
                            started_at='2026-12-12T00:00:01.000Z',
                            model='m-src', effort='high', caused_by_row='s1',
                        ),
                        NormalizedTurnMeta(
                            id='s1', end_state='finished', end_reason='end_turn',
                            ended_at='2026-12-12T00:00:17.000Z', usage=usage_src,
                            caused_by_row='s3',
                        ),
                    ),
                    rows=(
                        NormalizedRowRecord(native_row='s1', turn_id='s1', entries=(_prompt_entry('go', ref='s1'),)),
                        NormalizedRowRecord(native_row='s2', turn_id='s1', entries=(_text_entry('unlinked-1', ref='s2'),)),
                        NormalizedRowRecord(native_row='s3', turn_id='s1', entries=(_text_entry('ans', ref='s3'),)),
                        NormalizedRowRecord(native_row='s4', turn_id='s1', entries=(_text_entry('unlinked-2', ref='s4'),)),
                    ),
                    state={'s': 1},
                ))

                def _load_harness(_root, name):
                    return ad_src if name == 'claude' else ad_tgt

                def _turn_meta(nid: str, harness: str = target_harness):
                    write_json(ag / 'properties.json', {**props, 'harness': harness, 'native_session_id': nid})
                    pv = normalization.read_normalized(self.root, ag)
                    absent.add(nid)
                    try:
                        ps = normalization.read_normalized(self.root, ag)
                    finally:
                        absent.discard(nid)
                    snap = lambda page: [
                        (t.id, t.source, t.source_format, t.started_at, t.model, t.effort,
                         t.usage, t.end_state, t.end_reason, t.ended_at)
                        for t in page.transcript.turns
                    ]
                    return snap(pv), snap(ps)

                with patch('multiverse.harnesses.load', side_effect=_load_harness):
                    normalization.read_normalized(self.root, ag)
                    # Link s1 -> w1 (unlinked s2 attaches onto w1 -> src_rs 1 and 2) and s3 -> w2 (unlinked s4 attaches onto w2 -> src_rs 3 and 4).
                    normalized_store.record_written_session(
                        ag, source_harness='claude', source_native_id=nid_src, target_harness=target_harness,
                        write_result=NormalizeWriteResult(
                            native_id=nid_w, files=(NormalizedFile(path='w.jsonl', content=b'{}'),),
                            written=NormalizedWriteBoundary(
                                through='w2',
                                rows=(
                                    WrittenRowLink(native_row='w1', turn_index=0, entry_index=0, turn_ref='w1', turn_kind='prompt'),
                                    WrittenRowLink(native_row='w2', turn_index=0, entry_index=2, turn_ref='w1', turn_kind='prompt'),
                                ),
                            ),
                        ),
                    )
                    expected = [(
                        'w1', 'person', 'claude-jsonl', '2026-12-12T00:00:01.000Z', 'm-src', 'high',
                        usage_src, 'finished', 'end_turn', '2026-12-12T00:00:17.000Z',
                    )]
                    self.assertEqual(_turn_meta(nid_w), (expected, expected))

                    # Fork matching w1 and w2 keeps original started_at/ended_at/model/effort/usage/source/source_format
                    # even when the fork reader re-emits different times or details caused by a written row.
                    ad_tgt.queue(nid_f, NormalizeIncrementalResult(
                        matched_rows=('w1', 'w2'),
                        matched_row_turns={'w1': 'w1', 'w2': 'w1'},
                        turns=(NormalizedTurnMeta(
                            id='w1', source='human', started_at='2026-12-14T00:00:00.000Z',
                            ended_at='2026-12-14T00:00:99.000Z', model='m-fork-ignored',
                            caused_by_row='w1',
                        ),),
                        state={'f': 1},
                    ))
                    self.assertEqual(_turn_meta(nid_f), (expected, expected))
                    for idx_file in (ag / normalized_store.STORE_DIR).glob('**/index.dat'):
                        idx_file.unlink()
                    self.assertEqual(_turn_meta(nid_f), (expected, expected))

                    # Fork cut before w2 (matching only w1) shows no end_state/end_reason/ended_at/usage while keeping started_at/source/model/effort.
                    ad_tgt.queue(nid_f_cut, NormalizeIncrementalResult(
                        matched_rows=('w1',),
                        matched_row_turns={'w1': 'w1'},
                        state={'fc': 1},
                    ))
                    cut_expected = [(
                        'w1', 'person', 'claude-jsonl', '2026-12-12T00:00:01.000Z', 'm-src', 'high',
                        None, None, None, None,
                    )]
                    self.assertEqual(_turn_meta(nid_f_cut), (cut_expected, cut_expected))

                    # Rewinding w2 in F reverts end_state/end_reason/ended_at/usage in F while keeping source/started_at/model/effort (view & store-only) and leaving W untouched.
                    views[nid_f] = [('w1', 'prompt')]
                    ad_tgt.queue(nid_f, NormalizeIncrementalResult(
                        rewinds=(NormalizedRewind(off_rows=('w2',)),),
                        state={'f': 2},
                    ))
                    self.assertEqual(_turn_meta(nid_f), (cut_expected, cut_expected))
                    self.assertEqual(_turn_meta(nid_w), (expected, expected))

                    # Only a row stored AFTER the written part changes the written turn in F (while W stays untouched).
                    views[nid_f] = [('w1', 'prompt'), ('f_post', 'reply')]
                    ad_tgt.queue(nid_f, NormalizeIncrementalResult(
                        turns=(NormalizedTurnMeta(
                            id='w1', end_state='interrupted', ended_at='2026-12-14T01:00:00.000Z',
                            caused_by_row='f_post',
                        ),),
                        rows=(NormalizedRowRecord(
                            native_row='f_post', turn_id='w1', entries=(_text_entry('after-rewind', ref='f_post'),),
                        ),),
                        state={'f': 3},
                    ))
                    post_expected = [(
                        'w1', 'person', 'claude-jsonl', '2026-12-12T00:00:01.000Z', 'm-src', 'high',
                        None, 'interrupted', None, '2026-12-14T01:00:00.000Z',
                    )]
                    self.assertEqual(_turn_meta(nid_f), (post_expected, post_expected))
                    self.assertEqual(_turn_meta(nid_w), (expected, expected))

    def test_fork_of_split_written_turn_keeps_cross_turn_finished_on_renamed_and_split_batches(self):
        """A fork of a split written turn preserves end_state='finished' caused by the next turn's opener across renamed local turns (src_tid != dest_tid) and multi-batch matching."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        ag, nid_src = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props = read_json(ag / 'properties.json')
        nid_w, nid_f1, nid_f2 = str(uuid4()), str(uuid4()), str(uuid4())
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        absent: set[str] = set()
        views = {
            nid_src: [('s1', 'prompt'), ('s2', 'reply'), ('s3', 'reply')],
            nid_w: [('w1', 'prompt'), ('w2', 'prompt'), ('w3', 'reply')],
            nid_f1: [('w1', 'prompt'), ('w2', 'prompt'), ('w3', 'reply')],
            nid_f2: [('w1', 'prompt'), ('w2', 'prompt'), ('w3', 'reply')],
        }

        def _view(session, *args, **kwargs):
            if session.native_id in absent:
                raise transcripts.Unavailable('gone', native_absent=True)
            spec = views[session.native_id]
            facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                          for i, (r, l) in enumerate(spec))
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        ad.transcript_view = _view
        ad.queue(nid_src, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(
                    id='s1', kind='command', source='person', source_harness='claude',
                    model='claude-opus-4-6', effort='high',
                    started_at='2026-12-13T10:00:00Z', ended_at='2026-12-13T10:00:02Z',
                    end_state='finished', caused_by_row='s1',
                ),
            ),
            rows=(
                NormalizedRowRecord(native_row='s1', turn_id='s1', entries=(_prompt_entry('one', ref='s1'),)),
                NormalizedRowRecord(native_row='s2', turn_id='s1', entries=(_text_entry('two', ref='s2'),)),
                NormalizedRowRecord(native_row='s3', turn_id='s1', entries=(_text_entry('three', ref='s3'),)),
            ),
            state={'s': 1},
        ))

        def _read_states(nid: str):
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid})
            pv = normalization.read_normalized(self.root, ag)
            absent.add(nid)
            try:
                ps = normalization.read_normalized(self.root, ag)
            finally:
                absent.discard(nid)
            return (
                [(t.id, t.model, t.effort, t.end_state) for t in pv.transcript.turns],
                [(t.id, t.model, t.effort, t.end_state) for t in ps.transcript.turns],
            )

        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_src, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w, files=(NormalizedFile(path='w.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='w3',
                        rows=(
                            WrittenRowLink(native_row='w1', turn_index=0, entry_index=0, turn_ref='w1', turn_kind='prompt'),
                            WrittenRowLink(native_row='w2', turn_index=0, entry_index=1, turn_ref='w2', turn_kind='prompt'),
                            WrittenRowLink(native_row='w3', turn_index=0, entry_index=2, turn_ref='w2', turn_kind='prompt'),
                        ),
                    ),
                ),
            )
            w_exp = [('w1', 'claude-opus-4-6', 'high', 'finished'), ('w2', 'claude-opus-4-6', 'high', 'finished')]
            self.assertEqual(_read_states(nid_w), (w_exp, w_exp))

            # 1. Single-batch renamed fork (exact Codex shape: w_t1 -> local_t1, w_t2 -> local_t2).
            ad.queue(nid_f1, NormalizeIncrementalResult(
                matched_rows=('w1', 'w2', 'w3'),
                matched_row_turns={'w1': 'local_t1', 'w2': 'local_t2', 'w3': 'local_t2'},
                state={'f1': 1},
            ))
            f_view_exp = [('w1', 'claude-opus-4-6', 'high', 'finished'), ('w2', 'claude-opus-4-6', 'high', 'finished')]
            f_store_exp = [('local_t1', 'claude-opus-4-6', 'high', 'finished'), ('local_t2', 'claude-opus-4-6', 'high', 'finished')]
            self.assertEqual(_read_states(nid_f1), (f_view_exp, f_store_exp))

            # 2. Multi-batch split fork: batch 1 matches w1 (local_t1), batch 2 matches w2 & w3 (local_t2).
            ad.queue(
                nid_f2,
                NormalizeIncrementalResult(
                    matched_rows=('w1',), matched_row_turns={'w1': 'local_t1'},
                    state={'f2': 1}, has_more=True,
                ),
                NormalizeIncrementalResult(
                    matched_rows=('w2', 'w3'), matched_row_turns={'w2': 'local_t2', 'w3': 'local_t2'},
                    state={'f2': 2}, has_more=False,
                ),
            )
            self.assertEqual(_read_states(nid_f2), (f_view_exp, f_store_exp))
            for idx_file in (ag / normalized_store.STORE_DIR).glob('**/index.dat'):
                idx_file.unlink()
            self.assertEqual(_read_states(nid_f1), (f_view_exp, f_store_exp))
            self.assertEqual(_read_states(nid_f2), (f_view_exp, f_store_exp))

    def test_omitted_matched_row_turns_empty_or_partial_replay_fails_closed(self):
        """When omitted matched_row_turns triggers _FilteredKnownRows replay on the same view, an empty or partial reply fails closed with Unavailable(state='error') naming harness and missing count rather than committing nothing or looping on Retry."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        ag, nid_a = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props = read_json(ag / 'properties.json')
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        views: dict[str, list[tuple[str, str]]] = {
            nid_a: [('r1', 'prompt'), ('r2', 'reply')],
        }

        def _view(session, *args, **kwargs):
            spec = views[session.native_id]
            facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                          for i, (r, l) in enumerate(spec))
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        ad.transcript_view = _view
        ad.queue(nid_a, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('one', ref='r1'),)),
                NormalizedRowRecord(native_row='r2', turn_id='r1', entries=(_text_entry('two', ref='r2'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)

            # 1. Empty replay answer (one-shot fake queue shape from test_review_turn_ref_sim):
            #    must fail closed with Unavailable(state='error') naming harness and missing count (1).
            nid_empty = str(uuid4())
            views[nid_empty] = [('r1', 'prompt')]
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_empty})
            ad.queue(nid_empty, NormalizeIncrementalResult(matched_rows=('r1',), state={'e': 1}))
            with self.assertRaises(transcripts.Unavailable) as ctx1:
                normalization.read_normalized(self.root, ag)
            self.assertEqual(ctx1.exception.state, 'error')
            self.assertIn('claude', str(ctx1.exception).lower())
            self.assertIn('1', str(ctx1.exception))

            # 2. Partial replay answer: omits matched_row_turns for ('r1', 'r2'), then on replay returns
            #    only 'r1' with has_more=False -> must fail closed naming harness and missing count (1).
            nid_part = str(uuid4())
            views[nid_part] = [('r1', 'prompt'), ('r2', 'reply')]
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_part})
            ad.queue(
                nid_part,
                NormalizeIncrementalResult(matched_rows=('r1', 'r2'), state={'p': 1}),
                NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('own-1', ref='r1'),)),),
                    state={'p': 2}, has_more=False,
                ),
            )
            with self.assertRaises(transcripts.Unavailable) as ctx2:
                normalization.read_normalized(self.root, ag)
            self.assertEqual(ctx2.exception.state, 'error')
            self.assertIn('claude', str(ctx2.exception).lower())
            self.assertIn('1', str(ctx2.exception))

            # 3. Valid multi-batch replay: emits 'r1' (has_more=True) then 'r2' (has_more=False) -> succeeds.
            nid_ok = str(uuid4())
            views[nid_ok] = [('r1', 'prompt'), ('r2', 'reply')]
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_ok})
            ad.queue(
                nid_ok,
                NormalizeIncrementalResult(matched_rows=('r1', 'r2'), state={'o': 1}),
                NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
                    rows=(NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('ok-1', ref='r1'),)),),
                    state={'o': 1}, has_more=True,
                ),
                NormalizeIncrementalResult(
                    rows=(NormalizedRowRecord(native_row='r2', turn_id='r1', entries=(_text_entry('ok-2', ref='r2'),)),),
                    state={'o': 2}, has_more=False,
                ),
            )
            page_ok = normalization.read_normalized(self.root, ag)
            self.assertEqual(
                [e.body.parts[0].text for t in page_ok.transcript.turns for e in t.entries],
                ['ok-1', 'ok-2'],
            )

    def test_copy_of_written_session_cannot_overwrite_written_turn_via_retained_cause(self):
        """A retained source alias counts as part of the written prefix: neither a written session nor a copy of it may overwrite a written turn's details via a retained cause, while a post-write own row still updates the turn."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        ag, nid_src = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props = read_json(ag / 'properties.json')
        nid_w, nid_cw = str(uuid4()), str(uuid4())
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        absent: set[str] = set()
        views: dict[str, list[tuple[str, str]]] = {
            nid_src: [('p0', 'prompt'), ('c0', 'reply'), ('rc', 'reply')],
            nid_w: [('wp0', 'prompt'), ('wc0', 'reply')],
            nid_cw: [('wp0', 'prompt'), ('wc0', 'reply'), ('rc', 'reply'), ('cw_p', 'prompt')],
        }

        def _view(session, *args, **kwargs):
            if session.native_id in absent:
                raise transcripts.Unavailable('gone', native_absent=True)
            spec = views[session.native_id]
            facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                          for i, (r, l) in enumerate(spec))
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        ad.transcript_view = _view
        ad.queue(nid_src, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p0', kind='prompt', source='person', model='m-orig', caused_by_row='p0'),),
            rows=(
                NormalizedRowRecord(native_row='p0', turn_id='p0', entries=(_prompt_entry('go', ref='p0'),)),
                NormalizedRowRecord(native_row='c0', turn_id='p0', entries=(_text_entry('mid', ref='c0'),)),
                NormalizedRowRecord(native_row='rc', turn_id='p0', entries=(_text_entry('ret', ref='rc'),)),
            ),
            state={'s': 1},
        ))

        def _models(nid: str):
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid})
            pv = normalization.read_normalized(self.root, ag)
            absent.add(nid)
            try:
                ps = normalization.read_normalized(self.root, ag)
            finally:
                absent.discard(nid)
            return (
                [(t.id, t.model) for t in pv.transcript.turns],
                [(t.id, t.model) for t in ps.transcript.turns],
            )

        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            # Link p0 -> wp0, c0 -> wc0, leaving rc unmapped (retained source alias with written_ord=None).
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_src, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w, files=(NormalizedFile(path='w.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='wc0',
                        rows=(
                            WrittenRowLink(native_row='wp0', turn_index=0, entry_index=0),
                            WrittenRowLink(native_row='wc0', turn_index=0, entry_index=1),
                        ),
                    ),
                ),
            )
            self.assertEqual(_models(nid_w), ([('p0', 'm-orig')], [('p0', 'm-orig')]))

            # Copy C_W inherits W through retained 'rc' and opens post-write turn 'cw_p'.
            ad.queue(nid_cw, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='cw_p', kind='prompt', source='person', model='m-cw'),),
                rewinds=(NormalizedRewind(source_native_id=nid_w, cut_after_row='rc', cut_by_row='cw_p'),),
                rows=(NormalizedRowRecord(native_row='cw_p', turn_id='cw_p', entries=(_prompt_entry('cw', ref='cw_p'),)),),
                state={'c': 1},
            ))
            self.assertEqual(
                _models(nid_cw),
                ([('wp0', 'm-orig'), ('cw_p', 'm-cw')], [('p0', 'm-orig'), ('cw_p', 'm-cw')]),
            )

            # 1. C_W submits turn_meta on written turn 'wp0' caused by retained 'rc': MUST be ignored!
            ad.queue(nid_cw, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='wp0', model='m-from-retained', caused_by_row='rc'),),
                state={'c': 2},
            ))
            self.assertEqual(
                _models(nid_cw),
                ([('wp0', 'm-orig'), ('cw_p', 'm-cw')], [('p0', 'm-orig'), ('cw_p', 'm-cw')]),
            )

            # 2. W itself submits turn_meta on written turn 'wp0' caused by retained 'rc' or written 'wp0': MUST be ignored!
            ad.queue(nid_w, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='wp0', model='m-w-ret', caused_by_row='rc'),
                    NormalizedTurnMeta(id='wp0', model='m-w-wr', caused_by_row='wp0'),
                ),
                state={'w': 2},
            ))
            self.assertEqual(_models(nid_w), ([('p0', 'm-orig')], [('p0', 'm-orig')]))

            # 3. Post-write own row on C_W (and on W) DOES update the written turn!
            views[nid_cw].append(('cw_post', 'reply'))
            ad.queue(nid_cw, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='wp0', model='m-post-cw', caused_by_row='cw_post'),),
                rows=(NormalizedRowRecord(native_row='cw_post', turn_id='wp0', entries=(_text_entry('post-cw', ref='cw_post'),)),),
                state={'c': 3},
            ))
            self.assertEqual(
                _models(nid_cw),
                ([('wp0', 'm-post-cw'), ('cw_p', 'm-cw')], [('p0', 'm-post-cw'), ('cw_p', 'm-cw')]),
            )
            self.assertEqual(_models(nid_w), ([('p0', 'm-orig')], [('p0', 'm-orig')]))

            # 4. A matched_rows copy of W (first batch before copied_from_sessions existed) must resolve
            #    the very first matched row through W's written_turns into single turn 'p0' (never splitting ['wp0', 'p0']).
            nid_cw_m = str(uuid4())
            views[nid_cw_m] = [('wp0', 'prompt'), ('wc0', 'reply')]
            ad.queue(nid_cw_m, NormalizeIncrementalResult(
                matched_rows=('wp0', 'wc0'),
                matched_row_turns={'wp0': 'wp0', 'wc0': 'wp0'},
                state={'cm': 1},
            ))
            self.assertEqual(_models(nid_cw_m), ([('wp0', 'm-orig')], [('p0', 'm-orig')]))

            views[nid_w].append(('w_post', 'reply'))
            ad.queue(nid_w, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='wp0', model='m-post-w', caused_by_row='w_post'),),
                rows=(NormalizedRowRecord(native_row='w_post', turn_id='wp0', entries=(_text_entry('post-w', ref='w_post'),)),),
                state={'w': 3},
            ))
            self.assertEqual(_models(nid_w), ([('p0', 'm-post-w')], [('p0', 'm-post-w')]))

    def test_written_row_alias_cause_proof_rejects_mismatched_src_row_seq(self):
        """Both copies of _is_cause_known_to_session's multi-link written alias check (direct and written_fallbacks) prove ONLY a cause whose cb_rseq matches a k='w' src_rs on that exact written row."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        ag, nid_src = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props = read_json(ag / 'properties.json')
        nid_w, nid_f1, nid_f2, nid_w2 = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        absent: set[str] = set()
        views: dict[str, list[tuple[str, str]]] = {
            nid_src: [('s1', 'prompt'), ('s2', 'reply'), ('s3', 'reply')],
            nid_w: [('w1', 'prompt'), ('w2', 'reply')],
            nid_f1: [('w1', 'prompt'), ('w2', 'reply'), ('shared_r', 'reply'), ('shared_c', 'tool_call')],
            nid_f2: [('shared_r', 'prompt'), ('shared_c', 'tool_call'), ('w2', 'reply')],
            nid_w2: [('w2_sh', 'prompt'), ('w2_call', 'tool_call')],
        }

        def _view(session, *args, **kwargs):
            if session.native_id in absent:
                raise transcripts.Unavailable('gone', native_absent=True)
            spec = views[session.native_id]
            facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                          for i, (r, l) in enumerate(spec))
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        ad.transcript_view = _view
        call_entry = nt.Entry(
            body=nt.ToolCall(call_id='call-tight', arguments=nt.ReadFileArgs(path='a.py'), unanswered=True),
            role='assistant', ref='shared_c',
        )
        ad.queue(nid_src, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='s1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='s1', turn_id='s1', entries=(_prompt_entry('src-1', ref='s1'),)),
                NormalizedRowRecord(native_row='s2', turn_id='s1', entries=(_text_entry('src-2', ref='s2'),)),
                NormalizedRowRecord(native_row='s3', turn_id='s1', entries=(_text_entry('src-3', ref='s3'),)),
            ),
            state={'s': 1},
        ))

        def _read_entries(nid: str):
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid})
            pv = normalization.read_normalized(self.root, ag)
            absent.add(nid)
            try:
                ps = normalization.read_normalized(self.root, ag)
            finally:
                absent.discard(nid)
            snap = lambda p: [
                (e.ref, e.body.parts[0].text if isinstance(e.body, nt.Text) else (e.body.unanswered if isinstance(e.body, nt.ToolCall) else type(e.body).__name__))
                for t in p.transcript.turns for e in t.entries
            ]
            return snap(pv), snap(ps)

        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            # W writes s1 -> w1 and multi-link s2 (+ unlinked s3) -> w2 (k='w' with src_rs 2 and 3).
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_src, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w, files=(NormalizedFile(path='w.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='w2',
                        rows=(
                            WrittenRowLink(native_row='w1', turn_index=0, entry_index=0, turn_ref='w1', turn_kind='prompt'),
                            WrittenRowLink(native_row='w2', turn_index=0, entry_index=1, turn_ref='w1', turn_kind='prompt'),
                        ),
                    ),
                ),
            )
            _read_entries(nid_w)

            # F1 matches w1 & w2 from W (holding non-retained alias w2 -> (W, w2) with src_rs in {2, 3}),
            # and adds its own shared_r and unanswered ToolCall shared_c.
            ad.queue(nid_f1, NormalizeIncrementalResult(
                matched_rows=('w1', 'w2'),
                matched_row_turns={'w1': 'w1', 'w2': 'w1'},
                rows=(
                    NormalizedRowRecord(native_row='shared_r', turn_id='w1', entries=(_text_entry('orig-text', ref='shared_r'),)),
                    NormalizedRowRecord(native_row='shared_c', turn_id='w1', entries=(call_entry,)),
                ),
                state={'f1': 1},
            ))
            f1_before = _read_entries(nid_f1)
            self.assertIn(('shared_r', 'orig-text'), f1_before[0])
            self.assertIn(('shared_c', True), f1_before[0])

            # F2 matches shared_r and shared_c from F1, creates its OWN concrete row ALSO named 'w2' (different row_seq!),
            # and posts BOTH a full update on shared_r AND a legacy unanswered=False patch on shared_c caused by F2's 'w2'.
            ad.queue(nid_f2, NormalizeIncrementalResult(
                matched_rows=('shared_r', 'shared_c'),
                matched_row_turns={'shared_r': 'shared_r', 'shared_c': 'shared_r'},
                turns=(NormalizedTurnMeta(id='shared_r', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='w2', turn_id='shared_r', entries=(_text_entry('f2-own-w2', ref='w2'),)),),
                updates=(
                    NormalizedEntryUpdate(
                        native_row='shared_r', part_index=0,
                        entry=_text_entry('hijacked-by-f2', ref='shared_r'),
                        caused_by_row='w2',
                    ),
                    NormalizedEntryUpdate(
                        native_row='shared_c', unanswered=False, caused_by_row='w2',
                    ),
                ),
                state={'f2': 1},
            ))
            f2_after = _read_entries(nid_f2)
            self.assertIn(('shared_r', 'hijacked-by-f2'), f2_after[0])
            self.assertIn(('shared_c', False), f2_after[0])

            # Copy 1 check (direct _is_cause_known_to_session loop): F1's alias w2 -> (W, w2) has src_rs in {2, 3},
            # NOT F2's row_seq! So F1 MUST keep 'orig-text' and unanswered=True on view-backed and store-only reads!
            self.assertEqual(_read_entries(nid_f1), f1_before)

            # Copy 2 check (written_fallbacks loop in _is_cause_known_to_session): write W2 from F1 linking ONLY
            # shared_r -> w2_sh and shared_c -> w2_call (NOT linking w2, so W2 checks written_fallbacks=[F1] for 'w2').
            # F2's pre-write legacy unanswered=False patch has cb_rseq != {2, 3}, so W2 MUST keep shared_c unanswered=True!
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_f1, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w2, files=(NormalizedFile(path='w2.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='w2_call',
                        rows=(
                            WrittenRowLink(native_row='w2_sh', turn_index=0, entry_index=3, turn_ref='w2_sh', turn_kind='prompt'),
                            WrittenRowLink(native_row='w2_call', turn_index=0, entry_index=4, turn_ref='w2_sh', turn_kind='prompt'),
                        ),
                    ),
                ),
            )
            w2_v, w2_s = _read_entries(nid_w2)
            self.assertIn(('shared_r', 'orig-text'), w2_v)
            self.assertIn(('shared_c', True), w2_v)
            self.assertIn(('shared_r', 'orig-text'), w2_s)
            self.assertIn(('shared_c', True), w2_s)

    def test_pending_copied_causes_restart_growing_source_and_turnless_cause(self):
        """O(1) pending_copied_causes survives a process restart in position.json, and both remaining revisit paths (source growing after batch 1 and turn_id=None causes closing earlier turns) materialize copied turn details."""
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView
        from multiverse.universe import records

        ag, nid_src = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props = read_json(ag / 'properties.json')
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        absent: set[str] = set()
        views: dict[str, list[tuple[str, str]]] = {}

        def _view(session, *args, **kwargs):
            if session.native_id in absent:
                raise transcripts.Unavailable('gone', native_absent=True)
            spec = views[session.native_id]
            facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                          for i, (r, l) in enumerate(spec))
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        ad.transcript_view = _view

        def _end_states(nid: str):
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid})
            pv = normalization.read_normalized(self.root, ag)
            absent.add(nid)
            try:
                ps = normalization.read_normalized(self.root, ag)
            finally:
                absent.discard(nid)
            return (
                [(t.id, t.end_state) for t in pv.transcript.turns],
                [(t.id, t.end_state) for t in ps.transcript.turns],
            )

        # 1. Restart persistence: split written fork stops after batch 1 (max_batches=1), persists
        #    pending_copied_causes in position.json, and resolves + prunes it on a fresh batch 2.
        nid_w, nid_f_split = str(uuid4()), str(uuid4())
        views[nid_src] = [('s1', 'prompt'), ('s2', 'reply'), ('s3', 'reply')]
        views[nid_w] = [('w1', 'prompt'), ('w2', 'prompt'), ('w3', 'reply')]
        views[nid_f_split] = [('w1', 'prompt'), ('w2', 'prompt'), ('w3', 'reply')]
        ad.queue(nid_src, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='s1', kind='prompt', source='person', end_state='finished', caused_by_row='s1'),),
            rows=(
                NormalizedRowRecord(native_row='s1', turn_id='s1', entries=(_prompt_entry('one', ref='s1'),)),
                NormalizedRowRecord(native_row='s2', turn_id='s1', entries=(_text_entry('two', ref='s2'),)),
                NormalizedRowRecord(native_row='s3', turn_id='s1', entries=(_text_entry('three', ref='s3'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            normalized_store.record_written_session(
                ag, source_harness='claude', source_native_id=nid_src, target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w, files=(NormalizedFile(path='w.jsonl', content=b'{}'),),
                    written=NormalizedWriteBoundary(
                        through='w3',
                        rows=(
                            WrittenRowLink(native_row='w1', turn_index=0, entry_index=0, turn_ref='w1', turn_kind='prompt'),
                            WrittenRowLink(native_row='w2', turn_index=0, entry_index=1, turn_ref='w2', turn_kind='prompt'),
                            WrittenRowLink(native_row='w3', turn_index=0, entry_index=2, turn_ref='w2', turn_kind='prompt'),
                        ),
                    ),
                ),
            )
            _end_states(nid_w)
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f_split})
            sess_f = SessionHandle.from_records(
                records.properties(ag / 'properties.json'), records.runtime(ag / 'runtime.json'), ag,
            )
            ad.queue(nid_f_split, NormalizeIncrementalResult(
                matched_rows=('w1',), matched_row_turns={'w1': 'loc_1'}, state={'f': 1}, has_more=True,
            ))
            _, _, more = normalized_store.sync_session_slice(self.root, ag, ad, sess_f, max_batches=1)
            self.assertTrue(more)
            pos_path = next((ag / normalized_store.STORE_DIR).glob('*/position.json'))
            pos1 = read_json(pos_path)
            self.assertIn('w2', pos1['sessions'][f'claude:{nid_f_split}'].get('pending_copied_causes', {}))
            # Simulate process restart: reload session handle fresh and run batch 2.
            ad.queue(nid_f_split, NormalizeIncrementalResult(
                matched_rows=('w2', 'w3'), matched_row_turns={'w2': 'loc_2', 'w3': 'loc_2'},
                state={'f': 2}, has_more=False,
            ))
            self.assertEqual(
                _end_states(nid_f_split),
                ([('w1', 'finished'), ('w2', 'finished')], [('loc_1', 'finished'), ('loc_2', 'finished')]),
            )
            pos2 = read_json(pos_path)
            self.assertNotIn('pending_copied_causes', pos2['sessions'][f'claude:{nid_f_split}'])

        # 2. Growing source after batch 1 (hits pre_batch_turn_count - 1 check):
        #    O stores p1 with no end_state yet; F copies p1 (pending_copied_causes empty);
        #    then O grows with p2 closing p1 (cb='p2'); then F matches p2 -> F's p1 becomes finished.
        ag2, nid_o2 = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir2 = ag2 / 'launches' / 'launch-1'
        cdir2.mkdir(parents=True, exist_ok=True)
        write_json(cdir2 / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props2 = read_json(ag2 / 'properties.json')
        nid_f2 = str(uuid4())
        views[nid_o2] = [('p1', 'prompt')]
        views[nid_f2] = [('p1', 'prompt')]
        ad.queue(nid_o2, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person', caused_by_row='p1'),),
            rows=(NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('one', ref='p1'),)),),
            state={'o': 1},
        ))
        ad.queue(nid_f2, NormalizeIncrementalResult(
            matched_rows=('p1',), matched_row_turns={'p1': 'p1'}, state={'f': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag2)
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_f2})
            normalization.read_normalized(self.root, ag2)
            # Now O grows with p2 closing p1.
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_o2})
            views[nid_o2].append(('p2', 'prompt'))
            ad.queue(nid_o2, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='p1', end_state='finished', caused_by_row='p2'),
                    NormalizedTurnMeta(id='p2', kind='prompt', source='person', caused_by_row='p2'),
                ),
                rows=(NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('two', ref='p2'),)),),
                state={'o': 2},
            ))
            normalization.read_normalized(self.root, ag2)
            # F catches up and matches p2: F's p1 must materialize end_state='finished'.
            write_json(ag2 / 'properties.json', {**props2, 'native_session_id': nid_f2})
            views[nid_f2].append(('p2', 'prompt'))
            ad.queue(nid_f2, NormalizeIncrementalResult(
                matched_rows=('p2',), matched_row_turns={'p2': 'p2'}, state={'f': 2},
            ))
            pv2 = normalization.read_normalized(self.root, ag2)
            absent.add(nid_f2)
            try:
                ps2 = normalization.read_normalized(self.root, ag2)
            finally:
                absent.discard(nid_f2)
            self.assertEqual([(t.id, t.end_state) for t in pv2.transcript.turns], [('p1', 'finished'), ('p2', None)])
            self.assertEqual([(t.id, t.end_state) for t in ps2.transcript.turns], [('p1', 'finished'), ('p2', None)])

        # 3. turn_id=None cause closing an EARLIER turn (NOT pre_batch_turn_count - 1; hits copied_unassigned_rows scan):
        #    O stores p1 and p2 (neither finished); F copies p1 and p2; then O adds turnless 'tc1' closing p1;
        #    then F matches 'tc1' with matched_row_turns={'tc1': None} -> F's p1 becomes finished.
        ag3, nid_o3 = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir3 = ag3 / 'launches' / 'launch-1'
        cdir3.mkdir(parents=True, exist_ok=True)
        write_json(cdir3 / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props3 = read_json(ag3 / 'properties.json')
        nid_f3 = str(uuid4())
        views[nid_o3] = [('p1', 'prompt'), ('p2', 'prompt')]
        views[nid_f3] = [('p1', 'prompt'), ('p2', 'prompt')]
        ad.queue(nid_o3, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='p1', kind='prompt', source='person', caused_by_row='p1'),
                NormalizedTurnMeta(id='p2', kind='prompt', source='person', caused_by_row='p2'),
            ),
            rows=(
                NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(_prompt_entry('one', ref='p1'),)),
                NormalizedRowRecord(native_row='p2', turn_id='p2', entries=(_prompt_entry('two', ref='p2'),)),
            ),
            state={'o': 1},
        ))
        ad.queue(nid_f3, NormalizeIncrementalResult(
            matched_rows=('p1', 'p2'), matched_row_turns={'p1': 'p1', 'p2': 'p2'}, state={'f': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag3)
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': nid_f3})
            normalization.read_normalized(self.root, ag3)
            # O adds a turnless row tc1 closing the EARLIER turn p1 (with p2 in between).
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': nid_o3})
            views[nid_o3].append(('tc1', 'reply'))
            ad.queue(nid_o3, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='p1', end_state='finished', caused_by_row='tc1'),),
                rows=(NormalizedRowRecord(native_row='tc1', turn_id=None, entries=()),),
                state={'o': 2},
            ))
            normalization.read_normalized(self.root, ag3)
            # F matches tc1 with explicit None turn: must close p1 via copied_unassigned_rows scan.
            write_json(ag3 / 'properties.json', {**props3, 'native_session_id': nid_f3})
            views[nid_f3].append(('tc1', 'reply'))
            ad.queue(nid_f3, NormalizeIncrementalResult(
                matched_rows=('tc1',), matched_row_turns={'tc1': None}, state={'f': 2},
            ))
            pv3 = normalization.read_normalized(self.root, ag3)
            absent.add(nid_f3)
            try:
                ps3 = normalization.read_normalized(self.root, ag3)
            finally:
                absent.discard(nid_f3)
            self.assertEqual([(t.id, t.end_state) for t in pv3.transcript.turns], [('p1', 'finished'), ('p2', None)])
            self.assertEqual([(t.id, t.end_state) for t in ps3.transcript.turns], [('p1', 'finished'), ('p2', None)])

    def test_legacy_normalized_store_missing_native_file_error_across_harnesses_and_edge_cases(self):
        """When normalized-2 has nothing for a session and its native file is gone, a bounded fail-silent O_NOFOLLOW lookup in legacy normalized/conversations.json turns an old-store read into a non-retryable error on all three harnesses (including a running agent), keeps Retry for a fresh session after /clear, and falls back silently on a damaged, oversized, or symlinked registry."""
        from multiverse.harnesses.types import TranscriptUnavailable

        # 1. All three harnesses (claude, codex, antigravity), stopped or absent: old session in normalized/ -> non-retryable error.
        for harness, retry_flag in (('claude', True), ('codex', False), ('antigravity', False)):
            with self.subTest(harness=harness):
                ag, nid = self._make_agent(harness=harness, runtime_extra={'state': 'stopped'})
                cdir = ag / 'launches' / 'launch-1'
                cdir.mkdir(parents=True, exist_ok=True)
                write_json(cdir / 'cleanup.json', {
                    'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
                    'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
                })
                write_json(ag / 'normalized' / 'conversations.json', {
                    'schema': 1, 'sessions': {f'{harness}:{nid}': 'old-conv-1'},
                })
                ad = FakeIncrementalAdapter(self.work / 'native-home', family=harness)
                ad.normalize_incremental = lambda req, *, reader=None, _r=retry_flag: (_ for _ in ()).throw(
                    TranscriptUnavailable('missing native file', retry=_r, native_absent=True)
                )
                with patch('multiverse.harnesses.load', return_value=ad):
                    with self.assertRaises(transcripts.Unavailable) as ctx:
                        normalization.read_normalized(self.root, ag)
                self.assertFalse(ctx.exception.retry)
                self.assertEqual(ctx.exception.state, 'unavailable')
                self.assertIn('An earlier version of mv2 stored this conversation', str(ctx.exception))
                self.assertIn('mv2 migrate-transcripts --apply', str(ctx.exception))

        # 2. Running agent whose file is gone AND session IS in legacy normalized/conversations.json -> non-retryable error (never permanent Retry).
        ag_run, nid_run = self._make_agent(harness='claude', runtime_extra={'state': 'running'})
        write_json(ag_run / 'normalized' / 'conversations.json', {
            'schema': 1, 'sessions': {f'claude:{nid_run}': 'old-conv-run'},
        })
        ad_run = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        ad_run.normalize_incremental = lambda req, *, reader=None: (_ for _ in ()).throw(
            TranscriptUnavailable('not written yet', retry=True, native_absent=True)
        )
        with patch('multiverse.harnesses.load', return_value=ad_run):
            with self.assertRaises(transcripts.Unavailable) as ctx_run:
                normalization.read_normalized(self.root, ag_run)
        self.assertFalse(ctx_run.exception.retry)
        self.assertIn('An earlier version of mv2 stored this conversation', str(ctx_run.exception))

        # 3. Fresh live session after /clear: legacy normalized/conversations.json holds OLD session ID, NOT the new live one -> keeps Retry!
        ag_clr, nid_old = self._make_agent(harness='claude', runtime_extra={'state': 'running'})
        nid_fresh = str(uuid4())
        write_json(ag_clr / 'normalized' / 'conversations.json', {
            'schema': 1, 'sessions': {f'claude:{nid_old}': 'old-conv-before-clear'},
        })
        props_clr = read_json(ag_clr / 'properties.json')
        write_json(ag_clr / 'properties.json', {**props_clr, 'native_session_id': nid_fresh})
        ad_clr = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        ad_clr.normalize_incremental = lambda req, *, reader=None: (_ for _ in ()).throw(
            TranscriptUnavailable('not written yet', retry=True, native_absent=True)
        )
        with patch('multiverse.harnesses.load', return_value=ad_clr):
            with self.assertRaises(transcripts.Retry) as ctx_clr:
                normalization.read_normalized(self.root, ag_clr)
        self.assertTrue(ctx_clr.exception.retry)

        # 4. Damaged JSON, oversized (> 1 MiB), symlinked file/dir, FIFO, and suffix-only key collision -> fail-silent fallback to Retry.
        for kind in ('malformed', 'oversized', 'symlink_file', 'symlink_dir', 'fifo', 'suffix_mismatch'):
            if kind == 'fifo' and not hasattr(os, 'mkfifo'):
                continue
            with self.subTest(bad_registry=kind):
                ag_b, nid_b = self._make_agent(harness='claude', runtime_extra={'state': 'running'})
                norm_dir = ag_b / 'normalized'
                if kind == 'malformed':
                    norm_dir.mkdir(parents=True, exist_ok=True)
                    (norm_dir / 'conversations.json').write_text('{not valid json', encoding='utf-8')
                elif kind == 'oversized':
                    norm_dir.mkdir(parents=True, exist_ok=True)
                    pad = ' ' * (normalized_store._MAX_LEGACY_REGISTRY_BYTES + 64)
                    (norm_dir / 'conversations.json').write_text(
                        f'{{"schema": 1, "sessions": {{"claude:{nid_b}": "c1"}}, "pad": "{pad}"}}',
                        encoding='utf-8',
                    )
                elif kind == 'symlink_file':
                    norm_dir.mkdir(parents=True, exist_ok=True)
                    outside = self.work / f'outside-{nid_b}.json'
                    write_json(outside, {'schema': 1, 'sessions': {f'claude:{nid_b}': 'c1'}})
                    (norm_dir / 'conversations.json').symlink_to(outside)
                elif kind == 'symlink_dir':
                    outside_dir = self.work / f'outside-dir-{nid_b}'
                    write_json(outside_dir / 'conversations.json', {'schema': 1, 'sessions': {f'claude:{nid_b}': 'c1'}})
                    norm_dir.symlink_to(outside_dir)
                elif kind == 'fifo':
                    norm_dir.mkdir(parents=True, exist_ok=True)
                    os.mkfifo(norm_dir / 'conversations.json')
                elif kind == 'suffix_mismatch':
                    write_json(norm_dir / 'conversations.json', {
                        'schema': 1,
                        'sessions': {
                            f'claude:prefix-{nid_b}': 'c1',
                            f'claude:prefix:{nid_b}': 'c2',
                        },
                    })
                ad_b = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
                ad_b.normalize_incremental = lambda req, *, reader=None: (_ for _ in ()).throw(
                    TranscriptUnavailable('not written yet', retry=True, native_absent=True)
                )
                with patch('multiverse.harnesses.load', return_value=ad_b):
                    with self.assertRaises(transcripts.Retry) as ctx_b:
                        normalization.read_normalized(self.root, ag_b)
                self.assertTrue(ctx_b.exception.retry)

    def test_view_backed_read_honors_turn_aliases_without_merging_retained_prefix(self):
        """A post-write turn whose native ID collides with a retained prefix turn (0-step Antigravity->Antigravity, or Claude/Codex) must stay separate with its own end_state in both view-backed and store-only reads and paginate across file deletion."""
        from dataclasses import replace as dc_replace
        from multiverse.harnesses.agy import AgyAdapter, db as agy_db, proto as agy_proto
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        # 1. Real 0-step Antigravity -> Antigravity .db collision + both-direction cursors across .db deletion.
        agy_home = self.work.resolve() / 'agy-collision-home'
        agy_home.mkdir(parents=True, exist_ok=True)
        agy_adapter = AgyAdapter.configured('agy', {})
        conv_src, traj_src = str(uuid4()), str(uuid4())
        step_type = agy_proto.CortexStepType
        step_status = agy_proto.CortexStepStatus
        slash_step = agy_db.StepRow.from_step(
            0,
            agy_proto.CortexStep.build(
                type=step_type.USER_INPUT,
                status=step_status.DONE,
                metadata={
                    'created_at': {'seconds': 100},
                    'source': agy_proto.CortexStepSource.USER_EXPLICIT,
                },
                user_input={
                    'user_response': '/goal',
                    'items': [{'item': {'slash_command': {'info': {'name': 'goal'}}}}],
                },
            ),
        )
        meta_base = agy_db.TrajectoryMeta(traj_src, conv_src, trajectory_type=4)
        src_db = agy_home / 'conversations' / f'{conv_src}.db'
        src_db.parent.mkdir(parents=True, exist_ok=True)
        src_db.write_bytes(agy_db.write_database(meta_base, [slash_step]))

        ag_agy, _ = self._make_agent(harness='agy', runtime_extra={'state': 'stopped'})
        props_agy = read_json(ag_agy / 'properties.json')
        write_json(ag_agy / 'properties.json', {
            **props_agy,
            'native_session_id': conv_src,
            'native_session_home': str(agy_home),
            'native_session_provider': 'agy',
        })
        cdir_agy = ag_agy / 'launches' / 'launch-1'
        cdir_agy.mkdir(parents=True, exist_ok=True)
        write_json(cdir_agy / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })

        src_page = normalization.read_normalized(self.root, ag_agy)
        self.assertEqual([t.id for t in src_page.transcript.turns], ['step-0'])
        built = normalization.write_normalized(self.root, agy_adapter, src_page.transcript, home=str(agy_home))
        self.assertEqual(built.written.rows if built.written else (), ())
        conv_w = built.native_id
        for f in built.files:
            dest = agy_home / f.path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(f.content)
        normalized_store.record_written_session(
            ag_agy, source_harness='agy', source_native_id=conv_src, target_harness='agy', write_result=built,
        )
        with agy_db.open_database(agy_home, conv_w) as snap:
            traj_w = snap.trajectory_meta().trajectory_id
        write_json(ag_agy / 'properties.json', {
            **read_json(ag_agy / 'properties.json'),
            'native_session_id': conv_w,
        })
        w_rows = [
            agy_db.StepRow.from_step(
                0,
                agy_proto.CortexStep.build(
                    type=step_type.USER_INPUT,
                    status=step_status.DONE,
                    metadata={'created_at': {'seconds': 200}, 'source': agy_proto.CortexStepSource.USER_EXPLICIT},
                    user_input={'user_response': 'after write', 'items': [{'text': 'after write'}]},
                ),
            ),
            agy_db.StepRow.from_step(
                1,
                agy_proto.CortexStep.build(
                    type=step_type.PLANNER_RESPONSE,
                    status=step_status.DONE,
                    metadata={'created_at': {'seconds': 201}, 'source': agy_proto.CortexStepSource.MODEL},
                    planner_response={'response': 'done after write'},
                ),
            ),
        ]
        (agy_home / 'conversations' / f'{conv_w}.db').write_bytes(
            agy_db.write_database(dc_replace(meta_base, trajectory_id=traj_w, cascade_id=conv_w), w_rows),
        )

        view_page = normalization.read_normalized(self.root, ag_agy)
        expected_ids = [('step-0', None), (f'{conv_w}:step-0', 'finished')]
        self.assertEqual([(t.id, t.end_state) for t in view_page.transcript.turns], expected_ids)

        # Capture cursors for both turns in both directions while .db is present.
        p1_fwd = normalization.read_normalized(self.root, ag_agy, limit=1)
        self.assertEqual([t.id for t in p1_fwd.transcript.turns], ['step-0'])
        self.assertIsNotNone(p1_fwd.next)
        p2_fwd = normalization.read_normalized(self.root, ag_agy, after=p1_fwd.next, limit=1)
        self.assertEqual([(t.id, t.end_state) for t in p2_fwd.transcript.turns], [(f'{conv_w}:step-0', 'finished')])
        self.assertIsNotNone(p2_fwd.previous)
        self.assertIsNotNone(p2_fwd.next)
        p1_bwd = normalization.read_normalized(self.root, ag_agy, before=p2_fwd.previous, limit=1)
        self.assertEqual([t.id for t in p1_bwd.transcript.turns], ['step-0'])

        # Remove .db: store-only read matches view-backed, and both cursors paginate cleanly in both directions.
        (agy_home / 'conversations' / f'{conv_w}.db').unlink()
        gone_page = normalization.read_normalized(self.root, ag_agy)
        self.assertEqual([(t.id, t.end_state) for t in gone_page.transcript.turns], expected_ids)
        self.assertEqual(
            [(t.id, t.end_state) for t in normalization.read_normalized(self.root, ag_agy, after=p1_fwd.next, limit=1).transcript.turns],
            [(f'{conv_w}:step-0', 'finished')],
        )
        self.assertEqual(
            [t.id for t in normalization.read_normalized(self.root, ag_agy, before=p2_fwd.previous, limit=1).transcript.turns],
            ['step-0'],
        )
        self.assertEqual(
            [t.id for t in normalization.read_normalized(self.root, ag_agy, after=p2_fwd.next, limit=1).transcript.turns],
            [],
        )
        self.assertEqual(
            [(t.id, t.end_state) for t in normalization.read_normalized(self.root, ag_agy, before=p2_fwd.next, limit=1).transcript.turns],
            [(f'{conv_w}:step-0', 'finished')],
        )

        # 2. Claude and Codex: retained prefix turn vs post-write turn with colliding ID (including preamble on Claude).
        for harness, colliding_tid, kind in (
            ('claude', 'u1', 'prompt'),
            ('claude', 'preamble', 'preamble'),
            ('codex', 't1', 'prompt'),
        ):
            with self.subTest(harness=harness, colliding_tid=colliding_tid):
                ag, nid_src = self._make_agent(harness=harness, runtime_extra={'state': 'stopped'})
                cdir = ag / 'launches' / 'launch-1'
                cdir.mkdir(parents=True, exist_ok=True)
                write_json(cdir / 'cleanup.json', {
                    'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
                    'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
                })
                nid_w = str(uuid4())
                ad = FakeIncrementalAdapter(self.work / 'native-home', family=harness)
                src_row = 'src-r0'
                w_row = colliding_tid if kind == 'prompt' else 'w-pre-0'
                views: dict[str, list[tuple[str, str]]] = {
                    nid_src: [(src_row, 'prompt' if kind == 'prompt' else 'assistant')],
                    nid_w: [(w_row, 'prompt' if kind == 'prompt' else 'assistant')],
                }
                absent: set[str] = set()

                def _make_view(session, *args, _views=views, _absent=absent, _ad=ad, **kwargs):
                    if session.native_id in _absent:
                        raise transcripts.Unavailable('gone', native_absent=True)
                    spec = _views[session.native_id]
                    facts = tuple(
                        RowFact(
                            position=f'{session.native_id}:{i}',
                            ref=r,
                            kind='user' if l == 'prompt' else 'assistant',
                            label=l,
                        )
                        for i, (r, l) in enumerate(spec)
                    )
                    return TranscriptView(
                        source=TranscriptSource(state='supported', home=str(_ad.home), format='fixture'),
                        rows=facts,
                        history=tuple(range(len(spec))),
                        context_from=0,
                        tip=spec[-1][0],
                        gap=None,
                        history_version=0,
                    )

                ad.transcript_view = _make_view
                ad.queue(nid_src, NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id=colliding_tid, kind=kind, source='person' if kind == 'prompt' else 'harness'),),
                    rows=(NormalizedRowRecord(
                        native_row=src_row,
                        turn_id=colliding_tid,
                        entries=(_prompt_entry('carried', ref=src_row) if kind == 'prompt' else _text_entry('carried-pre', ref=src_row),),
                    ),),
                    state={'b': 1},
                ))
                with patch('multiverse.harnesses.load', return_value=ad):
                    normalization.read_normalized(self.root, ag)
                    normalized_store.record_written_session(
                        ag,
                        source_harness=harness,
                        source_native_id=nid_src,
                        target_harness=harness,
                        write_result=NormalizeWriteResult(
                            native_id=nid_w,
                            files=(),
                            written=NormalizedWriteBoundary(rows=()),
                        ),
                    )
                    props = read_json(ag / 'properties.json')
                    write_json(ag / 'properties.json', {**props, 'native_session_id': nid_w})
                    ad.queue(nid_w, NormalizeIncrementalResult(
                        turns=(NormalizedTurnMeta(
                            id=colliding_tid,
                            kind=kind,
                            source='person' if kind == 'prompt' else 'harness',
                            end_state='finished',
                            caused_by_row=w_row,
                        ),),
                        rows=(NormalizedRowRecord(
                            native_row=w_row,
                            turn_id=colliding_tid,
                            entries=(_prompt_entry('own', ref=w_row) if kind == 'prompt' else _text_entry('own-pre', ref=w_row),),
                        ),),
                        state={'b': 1},
                    ))
                    p_view = normalization.read_normalized(self.root, ag)
                    absent.add(nid_w)
                    p_gone = normalization.read_normalized(self.root, ag)
                expected = [(colliding_tid, None), (f'{nid_w}:{colliding_tid}', 'finished')]
                self.assertEqual([(t.id, t.end_state) for t in p_view.transcript.turns], expected)
                self.assertEqual([(t.id, t.end_state) for t in p_gone.transcript.turns], expected)

        # 3. Mixed-group guard: a view group holding one row stored under turn_item.id ('w0') and one under aliased_tid stays unremapped.
        ag_m, nid_m_src = self._make_agent(harness='claude', runtime_extra={'state': 'stopped'})
        cdir_m = ag_m / 'launches' / 'launch-1'
        cdir_m.mkdir(parents=True, exist_ok=True)
        write_json(cdir_m / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        nid_m_w = str(uuid4())
        ad_m = FakeIncrementalAdapter(self.work / 'native-home', family='claude')
        views_m: dict[str, list[tuple[str, str]]] = {
            nid_m_src: [('w0', 'prompt')],
            nid_m_w: [('w0', 'prompt'), ('w1', 'reply')],
        }

        def _view_m(session, *args, **kwargs):
            spec = views_m[session.native_id]
            facts = tuple(
                RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                for i, (r, l) in enumerate(spec)
            )
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad_m.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        ad_m.transcript_view = _view_m
        ad_m.queue(nid_m_src, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='w0', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='w0', turn_id='w0', entries=(_prompt_entry('src-0', ref='w0'),)),),
            state={'b': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad_m):
            normalization.read_normalized(self.root, ag_m)
            normalized_store.record_written_session(
                ag_m,
                source_harness='claude',
                source_native_id=nid_m_src,
                target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_m_w,
                    files=(),
                    written=NormalizedWriteBoundary(
                        through='w0',
                        rows=(WrittenRowLink(native_row='w0', turn_index=0, entry_index=0, turn_id='w0', turn_ref='w0', turn_kind='prompt'),),
                    ),
                ),
            )
            write_json(ag_m / 'properties.json', {**read_json(ag_m / 'properties.json'), 'native_session_id': nid_m_w})
            # Inject turn_aliases['w0'] -> f'{nid_m_w}:w0' and remove 'w0' from written_turns so w1 stores under aliased_tid while w0 stays under 'w0'.
            pos_path = next((ag_m / 'normalized-2').rglob('position.json'))
            pos_data = read_json(pos_path)
            s_entry = pos_data['sessions'][f'claude:{nid_m_w}']
            s_entry['written_turns'] = {}
            s_entry['turn_aliases'] = {'w0': f'{nid_m_w}:w0'}
            write_json(pos_path, pos_data)
            ad_m.queue(nid_m_w, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='w0', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='w1', turn_id='w0', entries=(_text_entry('post-1', ref='w1'),)),),
                state={'b': 1},
            ))
            p_mixed = normalization.read_normalized(self.root, ag_m)
        # Mixed group holds w0 (t='w0') and w1 (t=f'{nid_m_w}:w0') and must stay unremapped ('w0').
        self.assertEqual([t.id for t in p_mixed.transcript.turns], ['w0'])


    def test_unshared_session_excluded_from_known_rows_and_sticky_across_batches(self):
        """A session declaring unshared=True stays private across batches and is excluded from later sessions' known_rows."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        ag, nid_fork = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props = read_json(ag / 'properties.json')
        nid_orig = str(uuid4())
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        seen_known: list[tuple[str, bool, bool, bool]] = []
        orig_inc = ad.normalize_incremental

        def _spy_inc(req, *, reader=None):
            seen_known.append((
                req.session.native_id,
                bool(req.known_rows),
                'r1' in req.known_rows,
                'r2' in req.known_rows,
            ))
            return orig_inc(req, reader=reader)

        ad.normalize_incremental = _spy_inc
        views: dict[str, list[tuple[str, str]]] = {
            nid_fork: [('r1', 'prompt'), ('r2', 'reply')],
            nid_orig: [('r1', 'prompt'), ('r2', 'reply')],
        }
        force_absent: set[str] = set()

        def _view_fn(session, *args, **kwargs):
            if session.native_id in force_absent:
                raise transcripts.Unavailable('gone', native_absent=True)
            spec = views[session.native_id]
            facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                          for i, (r, l) in enumerate(spec))
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        ad.transcript_view = _view_fn
        # Fork stored FIRST in two batches: batch 1 sets unshared=True, batch 2 omits unshared (sticky).
        ad.queue(nid_fork, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('fork-r1', ref='r1'),)),),
            state={'b': 1}, has_more=True, unshared=True,
        ))
        ad.queue(nid_fork, NormalizeIncrementalResult(
            rows=(NormalizedRowRecord(native_row='r2', turn_id='r1', entries=(_text_entry('fork-r2', ref='r2'),)),),
            state={'b': 2}, has_more=False,
        ))
        # Original stored SECOND: must NOT see fork's r1 or r2 in known_rows, and stores its own entries.
        ad.queue(nid_orig, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('orig-r1', ref='r1'),)),
                NormalizedRowRecord(native_row='r2', turn_id='r1', entries=(_text_entry('orig-r2', ref='r2'),)),
            ),
            state={'b': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            page_f = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.body.parts[0].text for e in page_f.transcript.turns[0].entries], ['fork-r1', 'fork-r2'])
            # Original stored second must read its own rows both view-backed and store-only.
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_orig})
            page_o = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.body.parts[0].text for e in page_o.transcript.turns[0].entries], ['orig-r1', 'orig-r2'])
            force_absent.add(nid_orig)
            page_o_store = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.body.parts[0].text for e in page_o_store.transcript.turns[0].entries], ['orig-r1', 'orig-r2'])
            force_absent.clear()
            # Follow-up sync on fork after original is stored must still see empty known_rows (sticky unshared).
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_fork})
            ad.queue(nid_fork, NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='r3', turn_id='r1', entries=(_text_entry('fork-r3', ref='r3'),)),),
                state={'b': 3},
            ))
            views[nid_fork].append(('r3', 'reply'))
            page_f2 = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.body.parts[0].text for e in page_f2.transcript.turns[0].entries], ['fork-r1', 'fork-r2', 'fork-r3'])
        # Batch 2 and 3 of fork received empty known_rows; original's sync saw neither r1 nor r2.
        fork_calls = [c for c in seen_known if c[0] == nid_fork]
        self.assertTrue(all(not c[1] for c in fork_calls), fork_calls)
        orig_calls = [c for c in seen_known if c[0] == nid_orig]
        self.assertTrue(all(not c[2] and not c[3] for c in orig_calls), orig_calls)

    def test_unshared_flag_only_cleanup_batch_hides_public_aliases_on_cold_and_lazy_paths(self):
        """A flag-only unshared=True batch persists on an already-stored original, keeps old rows/aliases readable, and hides both owner and public aliases from cold and lazy known_rows."""
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView
        from multiverse.universe import records

        ag, nid_a = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props = read_json(ag / 'properties.json')
        phys_a = str(uuid4())
        nid_f1, nid_f2, nid_f3 = str(uuid4()), str(uuid4()), str(uuid4())
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        views: dict[str, list[tuple[str, str]]] = {
            nid_a: [('r1', 'prompt'), ('r2', 'reply'), ('phys_r', 'reply')],
            nid_f1: [('r1', 'prompt'), ('r2', 'reply'), ('phys_r', 'reply'), ('f1_own', 'prompt')],
            nid_f3: [('r1', 'prompt')],
            nid_f2: [('r1', 'prompt'), ('r2', 'reply')],
        }
        force_absent: set[str] = set()
        probes: dict[str, dict[str, bool]] = {}
        orig_inc = ad.normalize_incremental

        def _spy_inc(req, *, reader=None):
            nid = req.session.native_id
            if nid in (nid_f2, nid_f3):
                probes[nid] = {
                    'r1': 'r1' in req.known_rows,
                    'r2': 'r2' in req.known_rows,
                    'phys_r': 'phys_r' in req.known_rows,
                    'f1_own': 'f1_own' in req.known_rows,
                    'f1_own2': 'f1_own2' in req.known_rows,
                }
            return orig_inc(req, reader=reader)

        ad.normalize_incremental = _spy_inc

        def _view_fn(session, *args, **kwargs):
            if session.native_id in force_absent:
                raise transcripts.Unavailable('gone', native_absent=True)
            spec = views[session.native_id]
            facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                          for i, (r, l) in enumerate(spec))
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        ad.transcript_view = _view_fn
        # 1. Original A stored publicly (including rotated physical ID phys_a); F1 matches r1/r2/phys_r and adds f1_own; F3 joins conv matching r1.
        ad.queue(nid_a, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('a-r1', ref='r1'),)),
                NormalizedRowRecord(native_row='r2', turn_id='r1', entries=(_text_entry('a-r2', ref='r2'),)),
                NormalizedRowRecord(native_id=phys_a, native_row='phys_r', turn_id='r1', entries=(_text_entry('a-phys', ref='phys_r'),)),
            ),
            state={'s': 1},
        ))
        ad.queue(nid_f1, NormalizeIncrementalResult(
            matched_rows=('r1', 'r2', 'phys_r'),
            matched_row_turns={'r1': 'r1', 'r2': 'r1', 'phys_r': 'r1'},
            turns=(NormalizedTurnMeta(id='f1_own', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='f1_own', turn_id='f1_own', entries=(_prompt_entry('f1-own', ref='f1_own'),)),),
            state={'s': 1},
        ))
        ad.queue(nid_f3, NormalizeIncrementalResult(
            matched_rows=('r1',),
            matched_row_turns={'r1': 'r1'},
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f1})
            page_f1_before = normalization.read_normalized(self.root, ag)
            f1_turn1_cursor = page_f1_before.transcript.turns[0].entries[0].cursor
            f1_turn2_cursor = page_f1_before.transcript.turns[1].entries[0].cursor
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f3})
            normalization.read_normalized(self.root, ag)

            # 2. A undergoes cleanup and emits a FLAG-ONLY batch (unshared=True, no rows/state changes).
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_a})
            ad.queue(nid_a, NormalizeIncrementalResult(unshared=True))
            sess_a = SessionHandle.from_records(
                records.properties(ag / 'properties.json'), records.runtime(ag / 'runtime.json'), ag,
            )
            _, flag_changed, _ = normalized_store.sync_session_slice(self.root, ag, ad, sess_a)
            self.assertTrue(flag_changed)

            # 3. A's old rows and F1's existing aliases and cursors remain readable (view-backed and store-only).
            page_a_after = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.body.parts[0].text for e in page_a_after.transcript.turns[0].entries], ['a-r1', 'a-r2', 'a-phys'])
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f1})
            page_f1_after = normalization.read_normalized(self.root, ag, after=f1_turn1_cursor)
            self.assertEqual([e.body.parts[0].text for e in page_f1_after.transcript.turns[0].entries], ['f1-own'])
            page_f1_before_t2 = normalization.read_normalized(self.root, ag, before=f1_turn2_cursor)
            self.assertEqual([e.body.parts[0].text for e in page_f1_before_t2.transcript.turns[0].entries], ['a-r1', 'a-r2', 'a-phys'])
            force_absent.add(nid_f1)
            page_f1_store = normalization.read_normalized(self.root, ag)
            self.assertEqual(
                [[e.body.parts[0].text for e in t.entries] for t in page_f1_store.transcript.turns],
                [['a-r1', 'a-r2', 'a-phys'], ['f1-own']],
            )
            force_absent.clear()

            # 4. Brand-new copy F2 (cold _all_known_rows path): must see F1's own row, NOT A's r1/r2/phys_r via A, phys_a, or F1's alias.
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f2})
            ad.queue(nid_f2, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('f2-r1', ref='r1'),)),
                    NormalizedRowRecord(native_row='r2', turn_id='r1', entries=(_text_entry('f2-r2', ref='r2'),)),
                ),
                state={'s': 1},
            ))
            normalization.read_normalized(self.root, ag)
            self.assertEqual(probes[nid_f2], {'r1': False, 'r2': False, 'phys_r': False, 'f1_own': True, 'f1_own2': False})

            # 5. Advance conv log via F1 so already-registered F3 opens lazy _LazyConvKnownRows: must hide A and F1's aliases (including rotated phys_a)!
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f1})
            views[nid_f1].append(('f1_own2', 'reply'))
            ad.queue(nid_f1, NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='f1_own2', turn_id='f1_own', entries=(_text_entry('f1-own2', ref='f1_own2'),)),),
                state={'s': 2},
            ))
            normalization.read_normalized(self.root, ag)
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f3})
            views[nid_f3].append(('r2', 'reply'))
            ad.queue(nid_f3, NormalizeIncrementalResult(
                rows=(NormalizedRowRecord(native_row='r2', turn_id='r1', entries=(_text_entry('f3-r2', ref='r2'),)),),
                state={'s': 2},
            ))
            normalization.read_normalized(self.root, ag)
            self.assertEqual(probes[nid_f3], {'r1': False, 'r2': False, 'phys_r': False, 'f1_own': True, 'f1_own2': True})

    def test_unshared_contradictory_result_keeps_matched_rows_and_clears_later_known_rows(self):
        """A result returning both matched_rows and unshared=True still aliases its matched rows (omitted bodies stay readable) and clears known_rows on later batches."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        ag, nid_a = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props = read_json(ag / 'properties.json')
        nid_b, nid_c = str(uuid4()), str(uuid4())
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        views: dict[str, list[tuple[str, str]]] = {
            nid_a: [('r1', 'prompt')],
            nid_b: [('r1', 'prompt'), ('b2', 'reply')],
            nid_c: [('b2', 'prompt')],
        }
        b_batch_known: list[bool] = []
        c_sees_b2: list[bool] = []
        orig_inc = ad.normalize_incremental

        def _spy_inc(req, *, reader=None):
            if req.session.native_id == nid_b:
                b_batch_known.append(bool(req.known_rows))
            elif req.session.native_id == nid_c:
                c_sees_b2.append('b2' in req.known_rows)
            return orig_inc(req, reader=reader)

        ad.normalize_incremental = _spy_inc

        def _view_fn(session, *args, **kwargs):
            spec = views[session.native_id]
            facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                          for i, (r, l) in enumerate(spec))
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        ad.transcript_view = _view_fn
        ad.queue(nid_a, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('a-r1', ref='r1'),)),),
            state={'s': 1},
        ))
        ad.queue(nid_b, NormalizeIncrementalResult(
            matched_rows=('r1',),
            matched_row_turns={'r1': 'r1'},
            state={'s': 1}, has_more=True, unshared=True,
        ))
        ad.queue(nid_b, NormalizeIncrementalResult(
            rows=(NormalizedRowRecord(native_row='b2', turn_id='r1', entries=(_text_entry('b-r2', ref='b2'),)),),
            state={'s': 2}, has_more=False,
        ))
        ad.queue(nid_c, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='b2', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='b2', turn_id='b2', entries=(_prompt_entry('c-b2', ref='b2'),)),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_b})
            page_b = normalization.read_normalized(self.root, ag)
            self.assertEqual([e.body.parts[0].text for e in page_b.transcript.turns[0].entries], ['a-r1', 'b-r2'])
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_c})
            normalization.read_normalized(self.root, ag)
        # Batch 1 of B had known_rows (from A); batch 2 of B had empty known_rows; C did not see B's b2.
        self.assertEqual(b_batch_known, [True, False])
        self.assertEqual(c_sees_b2, [False])

    def test_unshared_initial_batch_hides_owned_physical_native_id(self):
        """An unshared session's alternate physical native_id row is never offered in another session's known_rows."""
        ag, nid_a = self._make_agent()
        phys_id, nid_b = str(uuid4()), str(uuid4())
        props = read_json(ag / 'properties.json')
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        seen_known: list[bool] = []

        def _inc(req, *, reader=None):
            if req.session.native_id == nid_a:
                return NormalizeIncrementalResult(
                    turns=(NormalizedTurnMeta(id='p0', kind='prompt', source='person'),),
                    rows=(
                        NormalizedRowRecord(native_row='p0', turn_id='p0', entries=(_prompt_entry('p0', ref='p0'),)),
                        NormalizedRowRecord(native_id=phys_id, native_row='phys0', turn_id='p0',
                                            entries=(_text_entry('phys', ref='phys0'),)),
                    ),
                    unshared=True,
                    state={'s': 1},
                )
            seen_known.append('phys0' in req.known_rows)
            return NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='b0', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='b0', turn_id='b0', entries=(_prompt_entry('b0', ref='b0'),)),),
                state={'s': 1},
            )

        ad.normalize_incremental = _inc
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_b})
            normalization.read_normalized(self.root, ag)
            self.assertEqual(seen_known, [False])

    def test_unshared_session_alias_to_shareable_target_cannot_disambiguate_on_lazy_path(self):
        """An unshared session holding a public alias to a shareable target is skipped in _LazyConvKnownRows.resolve so it neither disambiguates ambiguous rows nor becomes from_nid."""
        from multiverse.harnesses.types import RowFact, SessionHandle, TranscriptSource, TranscriptView
        from multiverse.universe import records

        ag, nid_a = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        props = read_json(ag / 'properties.json')
        nid_u, nid_c, nid_f = str(uuid4()), str(uuid4()), str(uuid4())
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        views: dict[str, list[tuple[str, str]]] = {
            nid_a: [('a_anchor', 'prompt'), ('r1', 'reply'), ('r2', 'reply')],
            nid_u: [('r1', 'reply'), ('r2', 'reply'), ('u_own', 'prompt')],
            nid_c: [('a_anchor', 'prompt'), ('r1', 'reply')],
            nid_f: [('u_own', 'prompt'), ('r1', 'reply'), ('r2', 'reply')],
        }

        def _view_fn(session, *args, **kwargs):
            spec = views[session.native_id]
            facts = tuple(RowFact(position=f'{session.native_id}:{i}', ref=r, kind='user' if l == 'prompt' else 'assistant', label=l)
                          for i, (r, l) in enumerate(spec))
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=tuple(range(len(spec))), context_from=0, tip=spec[-1][0], gap=None, history_version=0,
            )

        ad.transcript_view = _view_fn
        probes: dict[str, dict[str, Any]] = {}
        orig_inc = ad.normalize_incremental

        def _spy_inc(req, *, reader=None):
            nid = req.session.native_id
            if nid == nid_f and req.known_rows:
                probes[nid] = {
                    'is_lazy': isinstance(req.known_rows, normalized_store._LazyConvKnownRows),
                    'r1': 'r1' in req.known_rows,
                    'r2': 'r2' in req.known_rows,
                    'r2_owners': req.known_rows.owners_for(('r2',)) if hasattr(req.known_rows, 'owners_for') else None,
                }
            return orig_inc(req, reader=reader)

        ad.normalize_incremental = _spy_inc
        ad.queue(nid_a, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='a_anchor', kind='prompt', source='person'),),
            rows=(
                NormalizedRowRecord(native_row='a_anchor', turn_id='a_anchor', entries=(_prompt_entry('a-anchor', ref='a_anchor'),)),
                NormalizedRowRecord(native_row='r1', turn_id='a_anchor', entries=(_text_entry('a-r1', ref='r1'),)),
                NormalizedRowRecord(native_row='r2', turn_id='a_anchor', entries=(_text_entry('a-r2', ref='r2'),)),
            ),
            state={'s': 1},
        ))
        ad.queue(nid_u, NormalizeIncrementalResult(
            matched_rows=('r1', 'r2'), matched_row_turns={'r1': 'a_anchor', 'r2': 'a_anchor'},
            turns=(NormalizedTurnMeta(id='u_own', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='u_own', turn_id='u_own', entries=(_prompt_entry('u-own', ref='u_own'),)),),
            state={'s': 1},
        ))
        ad.queue(nid_c, NormalizeIncrementalResult(
            matched_rows=('a_anchor',), matched_row_turns={'a_anchor': 'a_anchor'},
            rows=(NormalizedRowRecord(native_row='r1', turn_id='a_anchor', entries=(_text_entry('c-r1', ref='r1'),)),),
            state={'s': 1},
        ))
        # F joins via u_own with has_more=True so copy_matching=True and copy_owner=U remain active for batch 2.
        ad.queue(nid_f, NormalizeIncrementalResult(
            matched_rows=('u_own',), matched_row_turns={'u_own': 'u_own'},
            state={'s': 1}, has_more=True,
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            for nid in (nid_a, nid_u, nid_c):
                write_json(ag / 'properties.json', {**props, 'native_session_id': nid})
                normalization.read_normalized(self.root, ag)

            # Slice 1 of F (max_batches=1 leaves copy_matching=True, copy_owner=U).
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f})
            sess_f = SessionHandle.from_records(
                records.properties(ag / 'properties.json'), records.runtime(ag / 'runtime.json'), ag,
            )
            _, _, has_more = normalized_store.sync_session_slice(self.root, ag, ad, sess_f, max_batches=1)
            self.assertTrue(has_more)

            # U becomes unshared (flag-only batch) between F's slices.
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_u})
            ad.queue(nid_u, NormalizeIncrementalResult(unshared=True))
            sess_u = SessionHandle.from_records(
                records.properties(ag / 'properties.json'), records.runtime(ag / 'runtime.json'), ag,
            )
            _, u_changed, _ = normalized_store.sync_session_slice(self.root, ag, ad, sess_u, max_batches=1)
            self.assertTrue(u_changed)

            # Slice 2 of F opens _LazyConvKnownRows with proved_owner=U:
            # U is unshared, so r1 MUST stay ambiguous (False) and r2 MUST bind to A (never unshared U).
            probes.clear()
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_f})
            ad.queue(nid_f, NormalizeIncrementalResult(
                matched_rows=('r2',), matched_row_turns={'r2': 'u_own'},
                rows=(NormalizedRowRecord(native_row='r1', turn_id='u_own', entries=(_text_entry('f-r1', ref='r1'),)),),
                state={'s': 2}, has_more=False,
            ))
            normalized_store.sync_session_slice(self.root, ag, ad, sess_f, max_batches=1)
            self.assertTrue(probes[nid_f]['is_lazy'])
            self.assertFalse(probes[nid_f]['r1'], 'unshared U must not disambiguate r1 on lazy path')
            self.assertTrue(probes[nid_f]['r2'])
            self.assertEqual([nid for _, nid in probes[nid_f]['r2_owners']['r2']], [nid_a])

    def test_written_row_cannot_overwrite_written_turn_model_or_usage_while_post_write_reply_can(self):
        """A written row offering model, effort, or usage for a written turn must be refused by the store guard, while a later post-write reply row in that same turn updates them in both view-backed and store-only reads."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        ag, nid_s = self._make_agent(harness='codex', runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        nid_w = str(uuid4())
        home = self.work / 'native-home'
        ad_s = FakeIncrementalAdapter(home, family='codex')
        ad_w = FakeIncrementalAdapter(home, family='claude')
        views: dict[str, list[tuple[str, str]]] = {
            nid_s: [('s0', 'prompt'), ('s1', 'reply')],
            nid_w: [('w0', 'prompt'), ('w1', 'reply')],
        }
        absent: set[str] = set()

        def _make_view(session, *args, **kwargs):
            if session.native_id in absent:
                raise transcripts.Unavailable('gone', native_absent=True)
            spec = views[session.native_id]
            facts = tuple(
                RowFact(
                    position=f'{session.native_id}:{i}',
                    ref=r,
                    kind='user' if l == 'prompt' else 'assistant',
                    label=l,
                )
                for i, (r, l) in enumerate(spec)
            )
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(home), format='fixture'),
                rows=facts,
                history=tuple(range(len(spec))),
                context_from=0,
                tip=spec[-1][0],
                gap=None,
                history_version=0,
            )

        ad_s.transcript_view = _make_view
        ad_w.transcript_view = _make_view
        orig_usage = nt.TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)
        ad_s.queue(nid_s, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(
                id='s0', kind='prompt', source='person',
                source_harness='codex', source_format='codex-jsonl',
                model='gpt-6', effort='high', usage=orig_usage, caused_by_row='s1',
            ),),
            rows=(
                NormalizedRowRecord(native_row='s0', turn_id='s0', entries=(_prompt_entry('start', ref='s0'),)),
                NormalizedRowRecord(native_row='s1', turn_id='s0', entries=(_text_entry('src reply', ref='s1'),)),
            ),
            state={'b': 1},
        ))

        def _load_adapter(_root, name):
            return ad_s if name == 'codex' else ad_w

        with patch('multiverse.harnesses.load', side_effect=_load_adapter):
            normalization.read_normalized(self.root, ag)
            normalized_store.record_written_session(
                ag,
                source_harness='codex',
                source_native_id=nid_s,
                target_harness='claude',
                write_result=NormalizeWriteResult(
                    native_id=nid_w,
                    files=(),
                    written=NormalizedWriteBoundary(
                        through='w1',
                        rows=(
                            WrittenRowLink(native_row='w0', turn_index=0, entry_index=0, turn_id='s0', turn_ref='w0', turn_kind='prompt'),
                            WrittenRowLink(native_row='w1', turn_index=0, entry_index=1, turn_id='s0', turn_ref='w0', turn_kind='prompt'),
                        ),
                    ),
                ),
            )
            props = read_json(ag / 'properties.json')
            write_json(ag / 'properties.json', {
                **props, 'harness': 'claude', 'native_session_id': nid_w, 'native_session_provider': 'claude',
            })

            # 1. Written row w1 (and cause-less metadata) offering model/effort/usage/end_state for written turn w0 must be refused.
            bad_usage = nt.TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2)
            ad_w.queue(nid_w, NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(
                        id='w0', model='wrong-written-model', effort='low', usage=bad_usage,
                        end_state='interrupted', caused_by_row='w1',
                    ),
                    NormalizedTurnMeta(
                        id='w0', model='wrong-causeless-model', effort='minimal', usage=bad_usage,
                        caused_by_row=None,
                    ),
                ),
                written_matched=True,
                state={'b': 1},
            ))
            p_view_1 = normalization.read_normalized(self.root, ag)
            absent.add(nid_w)
            p_gone_1 = normalization.read_normalized(self.root, ag)
            absent.discard(nid_w)
            for label, page in (('view-before', p_view_1), ('gone-before', p_gone_1)):
                with self.subTest(stage=label):
                    self.assertEqual(len(page.transcript.turns), 1)
                    t = page.transcript.turns[0]
                    self.assertEqual(t.model, 'gpt-6')
                    self.assertEqual(t.effort, 'high')
                    self.assertEqual(t.usage, orig_usage)
                    self.assertIsNone(t.end_state)
                    self.assertEqual(t.source_harness, 'codex')
                    self.assertEqual(t.source_format, 'codex-jsonl')

            # 2. A post-write reply row w2 joining written turn w0 updates model/effort/usage/end_state while keeping opener source metadata.
            later_usage = nt.TokenUsage(input_tokens=3, output_tokens=4, total_tokens=7)
            views[nid_w].append(('w2', 'reply'))
            ad_w.queue(nid_w, NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(
                    id='w0', model='claude-haiku-5-5', effort='medium', usage=later_usage,
                    end_state='finished', caused_by_row='w2',
                ),),
                rows=(NormalizedRowRecord(native_row='w2', turn_id='w0', entries=(_text_entry('later reply', ref='w2'),)),),
                written_matched=True,
                state={'b': 2},
            ))
            p_view_2 = normalization.read_normalized(self.root, ag)
            absent.add(nid_w)
            p_gone_2 = normalization.read_normalized(self.root, ag)
            for label, page in (('view-after', p_view_2), ('gone-after', p_gone_2)):
                with self.subTest(stage=label):
                    self.assertEqual(len(page.transcript.turns), 1)
                    t = page.transcript.turns[0]
                    self.assertEqual(t.model, 'claude-haiku-5-5')
                    self.assertEqual(t.effort, 'medium')
                    self.assertEqual(t.usage, later_usage)
                    self.assertEqual(t.end_state, 'finished')
                    self.assertEqual(t.source_harness, 'codex')
                    self.assertEqual(t.source_format, 'codex-jsonl')

    def test_converted_store_hook_is_unreachable_and_cursors_unchanged_without_old_store(self):
        """Without a legacy normalized/ store or converted_from_v1 session, store_migration is never imported and ordinary view-backed and store-only cursors remain byte-for-byte identical to the parent schema."""
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptView

        sys.modules.pop('multiverse.runtime.store_migration', None)
        ag, nid = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        absent = [False]

        def _view(session, *args, **kwargs):
            if absent[0]:
                raise transcripts.Unavailable('gone', native_absent=True)
            facts = (
                RowFact(position='0', ref='r1', kind='user', label='prompt'),
                RowFact(position='1', ref='r2', kind='user', label='prompt'),
            )
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=(0, 1), context_from=0, tip='r2', gap=None, history_version=0,
            )

        ad.transcript_view = _view
        ad.queue(nid, NormalizeIncrementalResult(
            turns=(
                NormalizedTurnMeta(id='r1', kind='prompt', source='person'),
                NormalizedTurnMeta(id='r2', kind='prompt', source='person'),
            ),
            rows=(
                NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('one', ref='r1'),)),
                NormalizedRowRecord(native_row='r2', turn_id='r2', entries=(_prompt_entry('two', ref='r2'),)),
            ),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            pv1 = normalization.read_normalized(self.root, ag, limit=1)
            pv2 = normalization.read_normalized(self.root, ag, after=pv1.next, limit=1)
            self.assertEqual([t.id for t in pv2.transcript.turns], ['r2'])
            absent[0] = True
            ps1 = normalization.read_normalized(self.root, ag, limit=1)
            ps2 = normalization.read_normalized(self.root, ag, after=ps1.next, limit=1)
            self.assertEqual([t.id for t in ps2.transcript.turns], ['r2'])

        self.assertNotIn('multiverse.runtime.store_migration', sys.modules)
        # Ordinary view-backed and store-only cursors carry exact parent keys (no cv, c, or norm2c:).
        v_cur = transcripts._unpack(pv1.next, transcripts.CURSOR_PREFIX)
        self.assertNotIn('cv', v_cur)
        self.assertNotIn('c', v_cur)
        s_turn_cur = transcripts._unpack(ps1.next, normalized_store.NORM_CURSOR_PREFIX)
        self.assertEqual(set(s_turn_cur), {'u', 'a', 'g', 't', 'e'})
        s_entry_cur = transcripts._unpack(ps1.transcript.turns[0].entries[0].cursor, transcripts.CURSOR_PREFIX)
        self.assertTrue(s_entry_cur['p'].startswith('norm2:'))
        self.assertNotIn('cv', s_entry_cur)
        self.assertNotIn('c', s_entry_cur)

    def test_converted_store_hook_delegates_retirement_cursor_invalidation_and_unconvertible_error(self):
        """Guarded hooks in normalized_store delegate converted_from_v1 sync, converted cursor rewritten checks, and legacy unconvertible errors to store_migration."""
        from types import ModuleType
        from multiverse.harnesses.types import RowFact, TranscriptSource, TranscriptUnavailable, TranscriptView

        ag, nid = self._make_agent(runtime_extra={'state': 'stopped'})
        cdir = ag / 'launches' / 'launch-1'
        cdir.mkdir(parents=True, exist_ok=True)
        write_json(cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        ad = FakeIncrementalAdapter(self.work / 'native-home')
        view_calls = [0]

        def _view(session, *args, **kwargs):
            view_calls[0] += 1
            facts = (RowFact(position='0', ref='r1', kind='user', label='prompt'),)
            return TranscriptView(
                source=TranscriptSource(state='supported', home=str(ad.home), format='fixture'),
                rows=facts, history=(0,), context_from=0, tip='r1', gap=None, history_version=0,
            )

        ad.transcript_view = _view
        ad.queue(nid, NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
            rows=(NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(_prompt_entry('orig', ref='r1'),)),),
            state={'s': 1},
        ))
        with patch('multiverse.harnesses.load', return_value=ad):
            normalization.read_normalized(self.root, ag)

        # Mark stored session as converted_from_v1.
        reg = read_json(ag / 'normalized-2' / 'conversations.json')
        cid = reg['sessions'][f'claude:{nid}']
        pos_path = ag / 'normalized-2' / cid / 'position.json'
        pos = read_json(pos_path)
        pos['sessions'][f'claude:{nid}']['converted_from_v1'] = {'schema': 1, 'conv_id': 'v1-old', 'at': '2026-12-31T00:00:00Z'}
        write_json(pos_path, pos)

        stub = ModuleType('multiverse.runtime.store_migration')
        cleaned: list[str] = []
        swap_mode = [False]

        def _try_retire(store_fd, registry, adapter, session, old_cid, old_conv_fd, old_pos, **kwargs):
            if swap_mode[0]:
                # Simulate retirement by clearing converted_from_v1 in-place and reporting swap.
                return old_cid, True
            return old_cid, False

        stub.try_retire_converted_session = _try_retire
        stub.cleanup_unreferenced_conv = lambda store_fd, registry, old_cid: cleaned.append(old_cid)
        stub.legacy_store_gone_error = lambda d, h, n: transcripts.Unavailable('custom damaged error', state='unavailable', retry=False, native_absent=True)

        with patch.dict(sys.modules, {'multiverse.runtime.store_migration': stub}), \
             patch('multiverse.harnesses.load', return_value=ad):
            # 1. Unswapped converted session bypasses transcript_view and mints converted cursors (c=1, cv=cid, norm2c:).
            view_calls[0] = 0
            p_conv = normalization.read_normalized(self.root, ag)
            self.assertEqual(view_calls[0], 0)
            turn_cur = p_conv.next
            entry_cur = p_conv.transcript.turns[0].entries[0].cursor
            t_data = transcripts._unpack(turn_cur, normalized_store.NORM_CURSOR_PREFIX)
            e_data = transcripts._unpack(entry_cur, transcripts.CURSOR_PREFIX)
            self.assertEqual((t_data.get('c'), t_data.get('cv')), (1, cid))
            self.assertTrue(e_data['p'].startswith('norm2c:'))
            self.assertEqual((e_data.get('c'), e_data.get('cv')), (1, cid))

            # 2. Simulate swap -> cleanup called; once converted_from_v1 is cleared, converted cursors raise Changed('rewritten', None).
            swap_mode[0] = True
            pos['sessions'][f'claude:{nid}'].pop('converted_from_v1')
            # Trigger swap while flag is still in pos, then clear it for subsequent reads.
            pos['sessions'][f'claude:{nid}']['converted_from_v1'] = {'schema': 1, 'conv_id': 'v1-old', 'at': '2026-12-31T00:00:00Z'}
            write_json(pos_path, pos)
            normalized_store.sync_session(self.root, ag, ad, normalized_store.SessionHandle.from_records(
                read_json(ag / 'properties.json'), read_json(ag / 'runtime.json'), ag))
            self.assertEqual(cleaned, [cid])
            pos['sessions'][f'claude:{nid}'].pop('converted_from_v1')
            write_json(pos_path, pos)
            for stale in (turn_cur, entry_cur):
                with self.assertRaises(transcripts.Changed) as cm:
                    normalization.read_normalized(self.root, ag, after=stale)
                self.assertEqual(cm.exception.reason, 'rewritten')
                self.assertIsNone(cm.exception.resume)

        # 3. Legacy missing-file error delegates to store_migration.legacy_store_gone_error when available.
        ag2, nid2 = self._make_agent(runtime_extra={'state': 'stopped'})
        write_json(ag2 / 'normalized' / 'conversations.json', {'schema': 1, 'sessions': {f'claude:{nid2}': 'old-c'}})
        ad2 = FakeIncrementalAdapter(self.work / 'native-home')
        ad2.normalize_incremental = lambda req, *, reader=None: (_ for _ in ()).throw(
            TranscriptUnavailable('gone', retry=True, native_absent=True)
        )
        with patch.dict(sys.modules, {'multiverse.runtime.store_migration': stub}), \
             patch('multiverse.harnesses.load', return_value=ad2):
            with self.assertRaises(transcripts.Unavailable) as ctx:
                normalization.read_normalized(self.root, ag2)
            self.assertEqual(str(ctx.exception), 'custom damaged error')


if __name__ == '__main__':
    unittest.main()
