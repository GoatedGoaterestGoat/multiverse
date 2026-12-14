"""Focused tests for core's stored normalized transcript under state/agents/UUID/normalized/."""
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
    NormalizedRewind,
    NormalizedRowRecord,
    NormalizedTurnMeta,
    NormalizedWriteBoundary,
    NormalizeWriteResult,
    TurnsStored,
    WrittenRowLink,
)
from multiverse.runtime import normalization, normalized_store, transcripts
from multiverse.store import read as read_json, write as write_json
from multiverse.universe import agents
from test_multiverse import BaseTest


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

        norm_root = agent_dir / 'normalized'
        self.assertEqual(stat.S_IMODE(os.lstat(norm_root).st_mode), 0o700)
        reg = read_json(norm_root / 'conversations.json')
        conv_id = reg['sessions'][f'codex:{nid}']
        conv_dir = norm_root / conv_id
        self.assertEqual(stat.S_IMODE(os.lstat(conv_dir).st_mode), 0o700)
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

        reg = read_json(agent_dir / 'normalized' / 'conversations.json')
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

        reg = read_json(agent_dir / 'normalized' / 'conversations.json')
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

            reg = read_json(agent_dir / 'normalized' / 'conversations.json')
            conv_dir = agent_dir / 'normalized' / reg['sessions'][f'claude:{nid}']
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

        norm_root = agent_dir / 'normalized'
        reg_path = norm_root / 'conversations.json'
        orig_reg = read_json(reg_path)
        conv_id = orig_reg['sessions'][f'claude:{nid}']
        conv_dir = norm_root / conv_id

        # 1. Non-canonical conv_id in conversations.json fails closed.
        bad_reg = {
            'schema': 1,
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

        # 2. A held .store.lock cannot outwait the reader deadline.
        lock_path = agent_dir / 'normalized' / '.store.lock'
        holder = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            short_reader = normalized_store._DeadlineReader(time.monotonic() + 0.05)
            started = time.monotonic()
            with self.assertRaises(transcripts.Unavailable) as caught:
                with normalized_store._store_lock(agent_dir, create=False, blocking=True, reader=short_reader):
                    pass
            self.assertTrue(caught.exception.retry)
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            fcntl.flock(holder, fcntl.LOCK_UN)
            os.close(holder)

        # 3. Streaming log reads check reader.check() between bounded chunks.
        from multiverse.runtime import normalized_index
        reg = read_json(agent_dir / 'normalized' / 'conversations.json')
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
                rows=(NormalizedRowRecord(native_row='w-ans', turn_id='w-call', entries=(late_answer,)),),
                updates=(
                    NormalizedEntryUpdate(native_row='w-call', part_index=0, entry=None,
                                          unanswered=False, caused_by_row='w-ans'),
                ),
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

        reg = read_json(agent_dir / 'normalized' / 'conversations.json')
        conv_id = reg['sessions'][f'claude:{nid}']
        conv_dir = agent_dir / 'normalized' / conv_id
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

        # 4. mutate_runtime on turn_end/TurnsStored completes immediately even while .store.lock is held exclusively.
        lock_file = agent_dir / 'normalized' / '.store.lock'
        holder = os.open(lock_file, os.O_RDWR)
        fcntl.flock(holder, fcntl.LOCK_EX)
        try:
            started = time.monotonic()
            rt_after = agents.mutate_runtime(
                agent_dir,
                'launch-1',
                lambda cur: {'status': 'idle'},
                status_observed=True,
                turn_batch=(self.root, nid, (TurnsStored(through='r2'),)),
            )
            self.assertIsNotNone(rt_after)
            self.assertLess(time.monotonic() - started, 0.5)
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
            reg = read_json(agent_dir / 'normalized' / 'conversations.json')
            self.assertNotEqual(reg['sessions'][f'claude:{sess_a}'], reg['sessions'][f'claude:{sess_b}'])

            # 6. Split multi-batch copy sync with an ambiguous first batch ('1',) followed by ('4',)
            #    must stay unresolved across batch 1, never guess predecessor sess_b or registry sort order,
            #    and join sess_a cleanly in BOTH UUID sort orders without duplicating entries.
            from multiverse.harnesses.types import SessionHandle
            agents.rebind_session(self.root, agent_dir.name, sess_b, sess_copy, 'branch', 'launch-1', home=home)
            adapter.queue(
                sess_copy,
                # Batch 1 only matches '1' (shared by sess_a and sess_b); batch 2 narrows to sess_a via '4'.
                NormalizeIncrementalResult(matched_rows=('1',), state={'c': 1}, has_more=True),
                NormalizeIncrementalResult(
                    matched_rows=('4',),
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
                rev_reg = read_json(rev_dir / 'normalized' / 'conversations.json')
                self.assertEqual(rev_reg['sessions'][f'claude:{rev_a}'], 'ffffffff-ffff-4fff-8fff-ffffffffffff')
                self.assertEqual(rev_reg['sessions'][f'claude:{rev_b}'], '00000000-0000-4000-8000-000000000000')
                agents.rebind_session(self.root, rev_dir.name, rev_b, rev_c, 'branch', 'launch-1', home=rev_home)
                adapter.queue(
                    rev_c,
                    NormalizeIncrementalResult(matched_rows=('1',), state={'rc': 1}, has_more=True),
                    NormalizeIncrementalResult(
                        matched_rows=('4',),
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
                                turns=(NormalizedTurnMeta(id='tambig', kind='prompt', source='person'),),
                                rows=(NormalizedRowRecord(native_row='n1', turn_id='tambig', entries=(_prompt_entry('ambig', ref='n1'),)),),
                                state={'step': 1},
                                has_more=False,
                            )
                        if self.mode == 'conflict':
                            if step == 0:
                                return NormalizeIncrementalResult(matched_rows=('1',), state={'step': 1}, has_more=True)
                            return NormalizeIncrementalResult(
                                matched_rows=('99',),  # row '99' belongs to conv_d, disjoint from {rev_a, rev_b}
                                turns=(NormalizedTurnMeta(id='tconflict', kind='prompt', source='person'),),
                                rows=(NormalizedRowRecord(native_row='n1', turn_id='tconflict', entries=(_prompt_entry('conflict', ref='n1'),)),),
                                state={'step': 2},
                                has_more=False,
                            )
                        # mode == 'cap': stays ambiguous across batches until _MAX_AMBIGUOUS_COPY_BATCHES trips.
                        return NormalizeIncrementalResult(matched_rows=('1',), state={'step': step + 1}, has_more=True)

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
            reg2 = read_json(agent_dir / 'normalized' / 'conversations.json')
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
                idx_file = agent_dir / 'normalized' / step_cid / 'index.dat'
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
            adapter.fail_view = transcripts.Unavailable('Native file gone', state='unavailable')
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
            conv_dir = next((agent_big / 'normalized').glob('*/position.json')).parent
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
            idx_path = next((agent_tail / 'normalized').glob('*/index.dat'))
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
        """Zero-entry turns keep metadata after later cuts; multi-batch copies advance copied_source_offsets when original grows mid-copy; post-copy original rewinds do not reach copies; duplicate cut_by_row does not wipe intervening turns; old state files unlink only after position.json commits and stay while shared; log-backed covers decide store-only in_context; and uncaused/unmatched source caused_by_row details stay out of copies."""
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
            ad2.queue(copy, NormalizeIncrementalResult(matched_rows=('r1',), state={'c': 1}, has_more=True))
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
            ad2.queue(copy, NormalizeIncrementalResult(matched_rows=('r2',), state={'c': 2}, has_more=False))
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
            conv_dir = next((ag4 / 'normalized').glob('*/position.json')).parent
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
            ad4.queue(nid4b, NormalizeIncrementalResult(matched_rows=('r1',), state=shared_state))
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
            pos5 = read_json(next((ag5 / 'normalized').glob('*/position.json')))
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

        # Full conversation preserves exact source order, and store-only tip='step-2' follows written order.
        ag0, sb0, ad0, p_all = _make_written_parallel(None)
        self.assertEqual([e.ref for t in p_all.transcript.turns for e in t.entries], ['p1', 'c1', 'c2', 'r2', 'r1', 'p2'])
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
        self.assertEqual([e.ref for t in p_cut3.transcript.turns for e in t.entries], ['p1', 'c1', 'c2', 'r2', 'r1'])
        _, _, _, p_cut4 = _make_written_parallel('step-4')
        self.assertEqual([e.ref for t in p_cut4.transcript.turns for e in t.entries], ['p1', 'c1', 'c2', 'r2', 'r1'])

        # 2. Result interleaved between two calls of a reply (p1, c1, r1, c2, r2 written as step-1=c1+c2, step-2=r1).
        for cut_step, expected in (('step-1', ['p1', 'c1', 'c2']), ('step-2', ['p1', 'c1', 'r1', 'c2'])):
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


if __name__ == '__main__':
    unittest.main()
