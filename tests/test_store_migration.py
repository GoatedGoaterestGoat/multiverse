"""Tests for Form 3a PR #60 normalized/ -> normalized-2/ conversion, mv2 migrate-transcripts, update, and doctor."""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from multiverse import cli, harnesses, normalized_transcript as nt, universe
from multiverse.harnesses.types import (
    NormalizeIncrementalResult,
    NormalizedRowRecord,
    NormalizedTurnMeta,
    RowFact,
    TranscriptSource,
    TranscriptUnavailable,
    TranscriptView,
)
from multiverse.runtime import normalization, normalized_index, normalized_store, store_migration, transcripts
from multiverse.store import read as read_json, write as write_json
from multiverse.tools import doctor, migrate_transcripts, plugins as plugins_tool, update as update_tool
from multiverse.universe import templates


def _dir_content_hashes(root: Path) -> dict[str, tuple[str, str]]:
    """Map every relative path under `root` to its entry kind and full SHA-256 content hash."""
    out: dict[str, tuple[str, str]] = {}
    for p in sorted(root.rglob('*')):
        rel = str(p.relative_to(root))
        if p.is_symlink():
            out[rel] = ('symlink', os.readlink(p))
        elif p.is_dir():
            out[rel] = ('dir', '')
        else:
            out[rel] = ('file', hashlib.sha256(p.read_bytes()).hexdigest())
    return out


def _prompt_entry(text: str, *, ref: str) -> dict:
    return {
        'kind': 'prompt',
        'role': 'user',
        'ref': ref,
        'in_context': True,
        'abandoned': False,
        'body': {'parts': [{'kind': 'text', 'text': text}], 'source': 'person', 'started_turn': True},
    }


def _text_entry(text: str, *, ref: str) -> dict:
    return {
        'kind': 'text',
        'role': 'assistant',
        'ref': ref,
        'in_context': True,
        'abandoned': False,
        'body': {'parts': [{'kind': 'text', 'text': text}]},
    }


def _call_entry(call_id: str, path: str, *, ref: str, unanswered: bool = True) -> dict:
    return {
        'kind': 'tool_call',
        'role': 'assistant',
        'ref': ref,
        'in_context': True,
        'abandoned': False,
        'body': {
            'tool': 'read_file',
            'call_id': call_id,
            'arguments': {'path': path},
            'unanswered': unanswered,
        },
    }


def _result_entry(call_id: str, text: str, *, ref: str) -> dict:
    return nt.entry_to_data(nt.Entry(
        body=nt.ToolResult(
            tool='read_file', call_id=call_id,
            detail=nt.ReadFileDetail(),
            content=(nt.TextPart(text=text),),
        ),
        role='user', ref=ref, in_context=True,
    ))


def _write_v1_conversation(
    agent_dir: Path,
    *,
    harness: str,
    sessions_spec: dict[str, dict],
    log_records: list[dict],
    rewinds: list[dict] | None = None,
    media: dict[str, bytes] | None = None,
    trailing_garbage: bytes = b'',
    conv_id: str | None = None,
) -> str:
    """Write a realistic PR #60 v1 normalized/ conversation folder."""
    cid = conv_id or str(uuid4())
    v1_root = agent_dir / 'normalized'
    conv_dir = v1_root / cid
    conv_dir.mkdir(parents=True, exist_ok=True)
    reg_path = v1_root / 'conversations.json'
    reg = read_json(reg_path) if reg_path.exists() else {'schema': 1, 'sessions': {}}
    for nid in sessions_spec:
        reg['sessions'][f'{harness}:{nid}'] = cid
    write_json(reg_path, reg)

    encoded_lines = [(json.dumps(r, ensure_ascii=True, separators=(',', ':')) + '\n').encode('utf-8') for r in log_records]
    committed = b''.join(encoded_lines)
    (conv_dir / 'log.jsonl').write_bytes(committed + trailing_garbage)

    if media:
        mdir = conv_dir / 'media'
        mdir.mkdir(exist_ok=True)
        for digest, blob in media.items():
            (mdir / digest).write_bytes(blob)

    sessions_pos = {}
    for nid, extra in sessions_spec.items():
        base = {
            'harness': harness,
            'native_id': nid,
            'row_count': extra.get('row_count', 0),
            'turn_count': extra.get('turn_count', 0),
            'first_row': extra.get('first_row'),
            'last_row': extra.get('last_row'),
            'last_row_seq': extra.get('last_row_seq', 0),
            'cwd': extra.get('cwd'),
            'title': extra.get('title'),
            'system': extra.get('system'),
            'gap': extra.get('gap'),
            'summary': extra.get('summary'),
            'lost': list(extra.get('lost', ())),
            'compactions': list(extra.get('compactions', ())),
            'copied_from_sessions': list(extra.get('copied_from_sessions', ())),
            'written_from_session': extra.get('written_from_session'),
            'unresolved': bool(extra.get('unresolved', False)),
        }
        sessions_pos[f'{harness}:{nid}'] = base

    pos = {
        'schema': 1,
        'conv_id': cid,
        'log_gen': 1,
        'log_offset': len(committed),
        'next_seq': max((r.get('seq', 0) for r in log_records), default=0) + 1,
        'last_seq': max((r.get('seq', 0) for r in log_records), default=0),
        'next_row_seq': max((r.get('row_seq', 0) for r in log_records), default=0) + 1,
        'last_row_seq': max((r.get('row_seq', 0) for r in log_records), default=0),
        'schema_version': nt.SCHEMA_VERSION,
        'catalog_version': nt.CATALOG_VERSION,
        'sessions': sessions_pos,
        'rewinds': list(rewinds or ()),
        'applied_cuts': [],
    }
    write_json(conv_dir / 'position.json', pos)
    return cid


class _FakeAdapter:
    """Minimal configurable adapter for testing absent/present/unreadable/returned-file paths."""

    def __init__(self, family: str, *, mode: str = 'absent', view_rows=(), batches=(), refs_reused: bool = False):
        self.name = family
        self.family = family
        self.mode = mode  # 'absent', 'present', 'error', 'not_absent', 'raise', 'returned'
        self.view_rows = list(view_rows)
        self.batches = list(batches)
        self.refs_reused = refs_reused
        self.seen_known_rows: list[set[str]] = []

    def transcript_readable(self, session, *, reader=None):
        if self.mode in ('present', 'returned'):
            return True
        if self.mode == 'absent':
            return False
        return None

    def transcript_view(self, session, *, tip=None, reader=None):
        if self.mode == 'absent':
            return TranscriptView(
                source=TranscriptSource(state='unavailable', home=session.home, format=f'{self.family}-test',
                                        reason=f'{self.family} file is gone', retry=True, native_absent=True),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
        if self.mode == 'error':
            return TranscriptView(
                source=TranscriptSource(state='error', home=session.home, format=f'{self.family}-test',
                                        reason='permission denied / locked db', retry=False, native_absent=False),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
        if self.mode == 'not_absent':
            return TranscriptView(
                source=TranscriptSource(state='unavailable', home=session.home, format=f'{self.family}-test',
                                        reason='storage temporarily unreachable', retry=True, native_absent=False),
                rows=(), history=(), context_from=0, tip=None, gap=None, history_version=0,
            )
        if self.mode == 'raise':
            raise TranscriptUnavailable('database locked', state='error', retry=False, native_absent=False)
        facts = tuple(
            RowFact(position=f'{session.native_id}:{i}', ref=r,
                    kind='user' if l == 'prompt' else 'assistant', label=l)
            for i, (r, l) in enumerate(self.view_rows)
        )
        return TranscriptView(
            source=TranscriptSource(state='supported', home=session.home, format=f'{self.family}-test',
                                    refs_reused=self.refs_reused),
            rows=facts, history=tuple(range(len(facts))), context_from=0,
            tip=self.view_rows[-1][0] if self.view_rows else None, gap=None, history_version=0,
        )

    def normalize_incremental(self, req, *, reader=None):
        if hasattr(req.known_rows, '__iter__'):
            self.seen_known_rows.append(set(req.known_rows))
        if self.mode == 'absent':
            raise TranscriptUnavailable(f'{self.family} file is gone', state='unavailable', retry=True, native_absent=True)
        if self.mode in ('error', 'not_absent', 'raise'):
            raise TranscriptUnavailable('unreadable', state='error', retry=False, native_absent=False)
        if self.batches:
            return self.batches.pop(0)
        return NormalizeIncrementalResult(state={'done': True})


class StoreMigrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='mv2-store-mig-')
        self.work = Path(self._tmp.name)
        self.test_home = self.work / 'home'
        self.test_home.mkdir()
        self._env_patch = patch.dict(os.environ, {'HOME': str(self.test_home)})
        self._env_patch.start()
        self.workspace = self.work / 'ws'
        self.workspace.mkdir()
        self.root = self.work / '.multiverse'
        templates.create(self.root, 'mig-test', workdir=self.workspace)
        self.fake_home = self.work / 'harness-home'
        self.fake_home.mkdir()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def _make_agent(self, *, harness: str = 'claude', state: str = 'stopped', native_id: str | None = None,
                    home: Path | None = None, root: Path | None = None) -> tuple[Path, str]:
        target_root = root or self.root
        agent_id = str(uuid4())
        nid = native_id or str(uuid4())
        ag = target_root / 'state' / 'agents' / agent_id
        ag.mkdir(parents=True, exist_ok=True)
        write_json(ag / 'properties.json', {
            'schema': 1, 'id': agent_id, 'name': f'ag-{agent_id[:6]}', 'harness': harness,
            'workspace': str(self.workspace), 'native_session_id': nid,
            'native_session_home': str(home if home is not None else self.fake_home),
            'created_at': '2026-12-13T00:00:00Z',
        })
        write_json(ag / 'runtime.json', {'schema': 1, 'state': state})
        return ag, nid

    def test_v1_round_trip_all_three_harnesses_with_media_rewinds_compaction_and_paging(self):
        """File-gone v1 stores for Claude, Codex, and Antigravity convert into self-contained unshared v2 conversations preserving turns, entries, updates, compactions, rewinds, media, paging, and rebuild_index parity while leaving normalized/ untouched."""
        for harness in ('claude', 'codex', 'agy'):
            with self.subTest(harness=harness):
                ag, nid = self._make_agent(harness=harness)
                img_bytes = b'\x89PNG\r\n\x1a\nfake-png-bytes'
                img_sha = hashlib.sha256(img_bytes).hexdigest()
                prompt_with_img = {
                    'kind': 'prompt', 'role': 'user', 'ref': 'r1', 'in_context': True, 'abandoned': False,
                    'body': {
                        'parts': [
                            {'kind': 'text', 'text': f'{harness} first prompt'},
                            {'kind': 'image', 'media_ref': img_sha, 'mime_type': 'image/png'},
                        ],
                        'source': 'person', 'started_turn': True,
                    },
                }
                log_recs = [
                    {'op': 'meta', 'native_id': nid, 'native_read': True},
                    {'op': 'turn_ord', 'native_id': nid, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                    {'op': 'row', 'native_id': nid, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                    {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid, 'native_row': 'r1', 'part_index': 0, 'entry': prompt_with_img},
                    {'op': 'row', 'native_id': nid, 'native_row': 'r2', 'row_seq': 2, 'turn_id': None if harness == 'codex' else 'r1', 'boundary_seq': 2, 'seqs': [2]},
                    {'op': 'entry', 'seq': 2, 'row_seq': 2, 'turn_id': 'r1', 'native_id': nid, 'native_row': 'r2', 'part_index': 0, 'entry': _call_entry('c1', 'a.py', ref='r2', unanswered=True)},
                    {'op': 'patch_unanswered', 'native_id': nid, 'native_row': 'r2', 'seq': 2, 'part_index': 0, 'unanswered': False, 'caused_by_row': 'r3', 'caused_by_row_seq': 3},
                    {'op': 'row', 'native_id': nid, 'native_row': 'r3', 'row_seq': 3, 'turn_id': 'r1', 'boundary_seq': 3, 'seqs': [3]},
                    {'op': 'entry', 'seq': 3, 'row_seq': 3, 'turn_id': 'r1', 'native_id': nid, 'native_row': 'r3', 'part_index': 0, 'entry': _result_entry('c1', 'ok', ref='r3')},
                    {'op': 'turn', 'native_id': nid, 'turn_id': 'r1', 'row_seq': 1, 'kind': 'prompt', 'source': 'person', 'model': 'm-1', 'end_state': 'finished'},
                    # Rewound turn r_cut (abandoned via cut rewind)
                    {'op': 'turn_ord', 'native_id': nid, 'ord': 1, 'turn_id': 'r_cut', 'rs': 4},
                    {'op': 'row', 'native_id': nid, 'native_row': 'r_cut', 'row_seq': 4, 'turn_id': 'r_cut', 'boundary_seq': 4, 'seqs': [4]},
                    {'op': 'entry', 'seq': 4, 'row_seq': 4, 'turn_id': 'r_cut', 'native_id': nid, 'native_row': 'r_cut', 'part_index': 0, 'entry': _prompt_entry('rewound away', ref='r_cut')},
                    # Second surviving turn after compaction
                    {'op': 'turn_ord', 'native_id': nid, 'ord': 2, 'turn_id': 'r4', 'rs': 5},
                    {'op': 'row', 'native_id': nid, 'native_row': 'r4', 'row_seq': 5, 'turn_id': 'r4', 'boundary_seq': 5, 'seqs': [5]},
                    {'op': 'entry', 'seq': 5, 'row_seq': 5, 'turn_id': 'r4', 'native_id': nid, 'native_row': 'r4', 'part_index': 0, 'entry': _prompt_entry('second turn', ref='r4')},
                    {'op': 'update', 'native_id': nid, 'native_row': 'r4', 'seq': 5, 'part_index': 0, 'entry': _prompt_entry('second turn updated', ref='r4'), 'caused_by_row': 'r4', 'caused_by_row_seq': 5},
                    {'op': 'turn', 'native_id': nid, 'turn_id': 'r4', 'row_seq': 5, 'kind': 'prompt', 'source': 'person', 'model': 'm-2'},
                ]
                rewinds = [{'mode': 'cut', 'session_native_id': nid, 'cut_row_seq': 3, 'at_row_seq': 4}]
                _write_v1_conversation(
                    ag, harness=harness,
                    sessions_spec={nid: {
                        'row_count': 5, 'turn_count': 3, 'first_row': 'r1', 'last_row': 'r4', 'last_row_seq': 5,
                        'cwd': str(self.workspace), 'title': f'{harness} title',
                        'compactions': [{'native_row': 'r4', 'row_seq': 5, 'seq': 5}],
                    }},
                    log_records=log_recs, rewinds=rewinds, media={img_sha: img_bytes},
                )
                v1_before = _dir_content_hashes(ag / 'normalized')

                ad = _FakeAdapter(harness, mode='absent')
                with patch('multiverse.harnesses.load', return_value=ad):
                    # Dry run writes nothing.
                    dry = store_migration.migrate_scope(self.root, apply=False)
                    self.assertEqual(dry['would_convert'], 1)
                    self.assertFalse((ag / 'normalized-2').exists())
                    self.assertEqual(v1_before, _dir_content_hashes(ag / 'normalized'))
                    # Apply converts cleanly.
                    res = store_migration.migrate_scope(self.root, apply=True)
                    self.assertEqual(res['converted'], 1)
                    self.assertEqual(res['unconvertible'], 0)

                    # normalized/ tree (every entry path and SHA-256 file content) is untouched.
                    self.assertEqual(v1_before, _dir_content_hashes(ag / 'normalized'))

                    # Read whole, paged forward, and paged backward.
                    whole = normalization.read_normalized(self.root, ag)
                    self.assertEqual([(t.id, t.model, t.end_state) for t in whole.transcript.turns],
                                     [('r1', 'm-1', 'finished'), ('r4', 'm-2', None)])
                    self.assertEqual(whole.transcript.title, f'{harness} title')
                    # Image hydrated intact, ToolCall answered, update applied, compaction context respected.
                    t0_prompt = whole.transcript.turns[0].entries[0]
                    self.assertEqual(t0_prompt.body.parts[1].data, img_bytes)
                    self.assertFalse(whole.transcript.turns[0].entries[1].body.unanswered)
                    self.assertFalse(whole.transcript.turns[0].in_context)
                    self.assertTrue(whole.transcript.turns[1].in_context)
                    self.assertEqual(whole.transcript.turns[1].entries[0].body.parts[0].text, 'second turn updated')

                    p1 = normalization.read_normalized(self.root, ag, limit=1)
                    p2 = normalization.read_normalized(self.root, ag, after=p1.next, limit=1)
                    self.assertEqual([t.id for t in p1.transcript.turns], ['r1'])
                    self.assertEqual([t.id for t in p2.transcript.turns], ['r4'])
                    pb1 = normalization.read_normalized(self.root, ag, before=p2.previous, limit=1)
                    self.assertEqual([t.id for t in pb1.transcript.turns], ['r1'])

                    # Verify rebuild_index parity + unshared=True + converted_from_v1 marker.
                    v2_reg = read_json(ag / 'normalized-2' / 'conversations.json')
                    v2_cid = v2_reg['sessions'][f'{harness}:{nid}']
                    v2_pos = read_json(ag / 'normalized-2' / v2_cid / 'position.json')
                    self.assertTrue(v2_pos['sessions'][f'{harness}:{nid}']['unshared'])
                    self.assertEqual(v2_pos['sessions'][f'{harness}:{nid}']['converted_from_v1']['schema'], 1)
                    cfd = os.open(str(ag / 'normalized-2' / v2_cid), os.O_RDONLY)
                    try:
                        idx = normalized_index.rebuild_index(cfd, v2_pos['log_gen'], v2_pos['log_offset'])
                        idx.close()
                    finally:
                        os.close(cfd)
                    rebuilt = normalization.read_normalized(self.root, ag)
                    self.assertEqual([t.id for t in rebuilt.transcript.turns], ['r1', 'r4'])

    def test_unreadable_storage_is_never_treated_as_gone_across_harnesses(self):
        """Unreadable storage (permission error, locked DB, missing home, native_absent=False) skips with a named reason and never converts on any harness."""
        for harness in ('claude', 'codex', 'agy'):
            for bad_mode in ('error', 'not_absent', 'raise', 'missing_home'):
                with self.subTest(harness=harness, mode=bad_mode):
                    home = self.work / f'missing-{uuid4()}' if bad_mode == 'missing_home' else self.fake_home
                    ag, nid = self._make_agent(harness=harness, home=home)
                    _write_v1_conversation(
                        ag, harness=harness,
                        sessions_spec={nid: {'row_count': 1, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r1', 'last_row_seq': 1}},
                        log_records=[
                            {'op': 'turn_ord', 'native_id': nid, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                            {'op': 'row', 'native_id': nid, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                            {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('hi', ref='r1')},
                        ],
                    )
                    ad = _FakeAdapter(harness, mode='absent' if bad_mode == 'missing_home' else bad_mode)
                    try:
                        with patch('multiverse.harnesses.load', return_value=ad):
                            res = store_migration.migrate_scope(self.root, apply=True)
                            self.assertEqual(res['converted'], 0)
                            self.assertEqual(res['unconvertible'], 0)
                            self.assertFalse((ag / 'normalized-2' / 'conversations.json').exists())
                    finally:
                        import shutil
                        shutil.rmtree(ag, ignore_errors=True)

    def test_multi_session_v1_fork_converts_file_gone_fork_self_contained_and_unshared(self):
        """When a v1 conversation holds Session A (file present) and Fork B (file gone), A is skipped to sync freshly from disk while B converts self-contained with its inherited prefix materialized and unshared=True so A never sees B's rows."""
        ag, nid_a = self._make_agent(harness='claude')
        nid_b = str(uuid4())
        log_recs = [
            {'op': 'turn_ord', 'native_id': nid_a, 'ord': 0, 'turn_id': 'p1', 'rs': 1},
            {'op': 'row', 'native_id': nid_a, 'native_row': 'p1', 'row_seq': 1, 'turn_id': 'p1', 'boundary_seq': 1, 'seqs': [1]},
            {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'p1', 'native_id': nid_a, 'native_row': 'p1', 'part_index': 0, 'entry': _prompt_entry('shared prefix', ref='p1')},
            {'op': 'turn', 'native_id': nid_a, 'turn_id': 'p1', 'row_seq': 1, 'kind': 'prompt', 'source': 'person', 'model': 'm-parent'},
            # Fork B aliases p1 from A and adds its own p2
            {'op': 'turn_ord', 'native_id': nid_b, 'ord': 0, 'turn_id': 'p1', 'rs': 1},
            {'op': 'alias', 'native_id': nid_b, 'alias_row': 'p1', 'target_native_id': nid_a, 'target_row': 'p1', 'kind': 'match', 'row_seq': 1, 'turn_id': 'p1', 'native_read': True},
            {'op': 'turn_ord', 'native_id': nid_b, 'ord': 1, 'turn_id': 'p2', 'rs': 2},
            {'op': 'row', 'native_id': nid_b, 'native_row': 'p2', 'row_seq': 2, 'turn_id': 'p2', 'boundary_seq': 2, 'seqs': [2]},
            {'op': 'entry', 'seq': 2, 'row_seq': 2, 'turn_id': 'p2', 'native_id': nid_b, 'native_row': 'p2', 'part_index': 0, 'entry': _prompt_entry('fork own', ref='p2')},
        ]
        _write_v1_conversation(
            ag, harness='claude',
            sessions_spec={
                nid_a: {'row_count': 1, 'turn_count': 1, 'first_row': 'p1', 'last_row': 'p1', 'last_row_seq': 1},
                nid_b: {'row_count': 2, 'turn_count': 2, 'first_row': 'p1', 'last_row': 'p2', 'last_row_seq': 2, 'copied_from_sessions': [nid_a]},
            },
            log_records=log_recs,
        )

        class _SplitAdapter(_FakeAdapter):
            def transcript_readable(self, session, *, reader=None):
                return session.native_id == nid_a

            def transcript_view(self, session, *, tip=None, reader=None):
                self.mode = 'present' if session.native_id == nid_a else 'absent'
                return super().transcript_view(session, tip=tip, reader=reader)

            def normalize_incremental(self, req, *, reader=None):
                self.mode = 'present' if req.session.native_id == nid_a else 'absent'
                return super().normalize_incremental(req, reader=reader)

        ad = _SplitAdapter(
            'claude',
            view_rows=[('p1', 'prompt')],
            batches=[NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='p1', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='p1', turn_id='p1', entries=(nt.entry_from_data(_prompt_entry('fresh A', ref='p1')),)),),
                state={'s': 1},
            )],
        )
        with patch('multiverse.harnesses.load', return_value=ad):
            res = store_migration.migrate_scope(self.root, apply=True)
            self.assertEqual(res['converted'], 1)
            v2_reg = read_json(ag / 'normalized-2' / 'conversations.json')
            self.assertIn(f'claude:{nid_b}', v2_reg['sessions'])
            self.assertNotIn(f'claude:{nid_a}', v2_reg['sessions'])

            # A syncs freshly from disk and MUST NOT see B's converted rows in known_rows!
            page_a = normalization.read_normalized(self.root, ag)
            self.assertEqual(page_a.transcript.turns[0].entries[0].body.parts[0].text, 'fresh A')
            self.assertTrue(all('p1' not in k and 'p2' not in k for k in ad.seen_known_rows), ad.seen_known_rows)

            # B reads self-contained with its inherited prefix p1 + parent turn metadata + own p2!
            props = read_json(ag / 'properties.json')
            write_json(ag / 'properties.json', {**props, 'native_session_id': nid_b})
            page_b = normalization.read_normalized(self.root, ag)
            self.assertEqual([t.id for t in page_b.transcript.turns], ['p1', 'p2'])
            self.assertEqual(page_b.transcript.turns[0].model, 'm-parent')
            self.assertEqual(page_b.transcript.turns[0].entries[0].body.parts[0].text, 'shared prefix')
            self.assertEqual(page_b.transcript.turns[1].entries[0].body.parts[0].text, 'fork own')

    def test_content_preserving_degradation_and_fail_closed_unconvertible_reporting(self):
        """Ambiguous late entries, corrupt media blobs, and trailing uncommitted log bytes degrade cleanly without losing the conversation, while damaged non-content metadata fails closed into unconvertible.json, is reported separately by doctor, and omits the migrate hint on read."""
        # 1. Content-preserving degradation: ambiguous late entry + unambiguous late entry + corrupt media + trailing garbage.
        ag, nid = self._make_agent(harness='claude')
        bad_sha = hashlib.sha256(b'expected-bytes').hexdigest()
        log_recs = [
            {'op': 'turn_ord', 'native_id': nid, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
            {'op': 'row', 'native_id': nid, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 2, 'seqs': [1, 2]},
            {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid, 'native_row': 'r1', 'part_index': 0, 'entry': {
                'kind': 'prompt', 'role': 'user', 'ref': 'r1', 'in_context': True, 'abandoned': False,
                'body': {'parts': [{'kind': 'text', 'text': 'hello'}, {'kind': 'image', 'media_ref': bad_sha, 'mime_type': 'image/png'}], 'source': 'person', 'started_turn': True},
            }},
            {'op': 'entry', 'seq': 2, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid, 'native_row': 'r1', 'part_index': 1, 'entry': _call_entry('call-ok', 'x.py', ref='r1', unanswered=False)},
            # Unambiguous late result on r2 (moves to r2 with result_link)
            {'op': 'row', 'native_id': nid, 'native_row': 'r2', 'row_seq': 2, 'turn_id': 'r1', 'boundary_seq': 0, 'seqs': []},
            {'op': 'entry', 'seq': 3, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid, 'native_row': 'r1', 'part_index': 1000, 'caused_by_row': 'r2', 'caused_by_row_seq': 2, 'entry': _result_entry('call-ok', 'late-ok', ref='r2')},
            # Ambiguous late result (active caused_by_row, no matching call -> kept on r1 without result_link)
            {'op': 'entry', 'seq': 4, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid, 'native_row': 'r1', 'part_index': 1001, 'caused_by_row': 'r2', 'caused_by_row_seq': 2, 'entry': _result_entry('call-unknown', 'late-ambig', ref='r1')},
        ]
        _write_v1_conversation(
            ag, harness='claude',
            sessions_spec={nid: {'row_count': 2, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r2', 'last_row_seq': 2}},
            log_records=log_recs,
            media={bad_sha: b'CORRUPTED-BYTES'},
            trailing_garbage=b'{"op":"row","truncated',
        )
        ad = _FakeAdapter('claude', mode='absent')
        with patch('multiverse.harnesses.load', return_value=ad):
            res = store_migration.migrate_scope(self.root, apply=True)
            self.assertEqual(res['converted'], 1)
            page = normalization.read_normalized(self.root, ag)
            t0 = page.transcript.turns[0]
            self.assertEqual(t0.entries[0].body.parts[1].text, '[image unavailable]')
            self.assertFalse(t0.entries[1].body.unanswered)
            result_texts = [e.body.content[0].text for e in t0.entries if e.kind == 'tool_result']
            self.assertIn('late-ok', result_texts)
            self.assertIn('late-ambig', result_texts)

        # 2. Non-content corruption (damaged position.json) fails closed -> unconvertible.json, doctor separates it, read omits migrate command.
        ag_bad, nid_bad = self._make_agent(harness='claude')
        bad_cid = str(uuid4())
        (ag_bad / 'normalized' / bad_cid).mkdir(parents=True)
        write_json(ag_bad / 'normalized' / 'conversations.json', {'schema': 1, 'sessions': {f'claude:{nid_bad}': bad_cid}})
        (ag_bad / 'normalized' / bad_cid / 'position.json').write_text('{corrupt', encoding='utf-8')
        with patch('multiverse.harnesses.load', return_value=ad):
            res_bad = store_migration.migrate_scope(self.root, apply=True)
            self.assertEqual(res_bad['unconvertible'], 1)
            self.assertTrue((ag_bad / 'normalized-2' / 'unconvertible.json').is_file())
            doc_probs = store_migration.doctor_problems(self.root, self.root)
            self.assertTrue(
                any(
                    ag_bad.name in p
                    and str(ag_bad / 'normalized') in p
                    and 'damaged older transcripts' in p
                    and 'will not convert it as is' in p
                    for p in doc_probs
                ),
                doc_probs,
            )
            with self.assertRaises(transcripts.Unavailable) as ctx:
                normalization.read_normalized(self.root, ag_bad)
            self.assertFalse(ctx.exception.retry)
            self.assertIn('damaged', str(ctx.exception))
            self.assertNotIn('migrate-transcripts', str(ctx.exception))

    def test_returned_native_file_four_coverage_cases_and_cursor_rewritten(self):
        """When a converted session's native file returns: whole or longer retires C_old and raises Changed('rewritten') on old cursors; shorter/cleaned-up or different conversation keeps C_old intact."""
        def _setup_converted():
            ag, nid = self._make_agent(harness='claude')
            _write_v1_conversation(
                ag, harness='claude',
                sessions_spec={nid: {'row_count': 2, 'turn_count': 2, 'first_row': 'r1', 'last_row': 'r2', 'last_row_seq': 2}},
                log_records=[
                    {'op': 'turn_ord', 'native_id': nid, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                    {'op': 'row', 'native_id': nid, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                    {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('first prompt', ref='r1')},
                    {'op': 'turn_ord', 'native_id': nid, 'ord': 1, 'turn_id': 'r2', 'rs': 2},
                    {'op': 'row', 'native_id': nid, 'native_row': 'r2', 'row_seq': 2, 'turn_id': 'r2', 'boundary_seq': 2, 'seqs': [2]},
                    {'op': 'entry', 'seq': 2, 'row_seq': 2, 'turn_id': 'r2', 'native_id': nid, 'native_row': 'r2', 'part_index': 0, 'entry': _prompt_entry('second prompt', ref='r2')},
                ],
            )
            with patch('multiverse.harnesses.load', return_value=_FakeAdapter('claude', mode='absent')):
                store_migration.migrate_scope(self.root, apply=True)
                p_conv = normalization.read_normalized(self.root, ag, limit=1)
            old_cid = read_json(ag / 'normalized-2' / 'conversations.json')['sessions'][f'claude:{nid}']
            return ag, nid, old_cid, p_conv.next, p_conv.transcript.turns[0].entries[0].cursor

        # (a) Whole returned file (regrouped into 1 turn): C_old retired and unlinked, old cursors raise Changed('rewritten').
        ag_a, nid_a, old_a, turn_cur_a, entry_cur_a = _setup_converted()
        ad_whole = _FakeAdapter(
            'claude', mode='returned',
            view_rows=[('r1', 'prompt'), ('r2', 'mid_turn')],
            batches=[NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
                rows=(
                    NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(nt.entry_from_data(_prompt_entry('first prompt', ref='r1')),)),
                    NormalizedRowRecord(native_row='r2', turn_id='r1', entries=(nt.entry_from_data(_prompt_entry('second prompt', ref='r2')),)),
                ),
                state={'s': 1},
            )],
        )
        with patch('multiverse.harnesses.load', return_value=ad_whole):
            page_new = normalization.read_normalized(self.root, ag_a)
            self.assertEqual([t.id for t in page_new.transcript.turns], ['r1'])
            self.assertEqual(len(page_new.transcript.turns[0].entries), 2)
            new_a = read_json(ag_a / 'normalized-2' / 'conversations.json')['sessions'][f'claude:{nid_a}']
            self.assertNotEqual(new_a, old_a)
            self.assertFalse((ag_a / 'normalized-2' / old_a).exists())
            for stale_cur in (turn_cur_a, entry_cur_a):
                with self.assertRaises(transcripts.Changed) as cm:
                    normalization.read_normalized(self.root, ag_a, after=stale_cur)
                self.assertEqual(cm.exception.reason, 'rewritten')
                self.assertIsNone(cm.exception.resume)

        # (b) Longer returned file: retired, new rows read.
        ag_b, nid_b, old_b, _, _ = _setup_converted()
        ad_longer = _FakeAdapter(
            'claude', mode='returned',
            view_rows=[('r1', 'prompt'), ('r2', 'prompt'), ('r3', 'prompt')],
            batches=[NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='r1', kind='prompt', source='person'),
                    NormalizedTurnMeta(id='r2', kind='prompt', source='person'),
                    NormalizedTurnMeta(id='r3', kind='prompt', source='person'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(nt.entry_from_data(_prompt_entry('first prompt', ref='r1')),)),
                    NormalizedRowRecord(native_row='r2', turn_id='r2', entries=(nt.entry_from_data(_prompt_entry('second prompt', ref='r2')),)),
                    NormalizedRowRecord(native_row='r3', turn_id='r3', entries=(nt.entry_from_data(_prompt_entry('third prompt', ref='r3')),)),
                ),
                state={'s': 1},
            )],
        )
        with patch('multiverse.harnesses.load', return_value=ad_longer):
            page_b = normalization.read_normalized(self.root, ag_b)
            self.assertEqual([t.id for t in page_b.transcript.turns], ['r1', 'r2', 'r3'])
            self.assertNotEqual(read_json(ag_b / 'normalized-2' / 'conversations.json')['sessions'][f'claude:{nid_b}'], old_b)

        # (c) Shorter / cleaned-up returned file (missing r1): C_old kept intact, nothing lost!
        ag_c, nid_c, old_c, _, _ = _setup_converted()
        ad_short = _FakeAdapter(
            'claude', mode='returned',
            view_rows=[('r2', 'prompt')],
            batches=[NormalizeIncrementalResult(
                turns=(NormalizedTurnMeta(id='r2', kind='prompt', source='person'),),
                rows=(NormalizedRowRecord(native_row='r2', turn_id='r2', entries=(nt.entry_from_data(_prompt_entry('second prompt', ref='r2')),)),),
                state={'s': 1},
            )],
        )
        with patch('multiverse.harnesses.load', return_value=ad_short):
            page_c = normalization.read_normalized(self.root, ag_c)
            self.assertEqual([t.id for t in page_c.transcript.turns], ['r1', 'r2'])
            self.assertEqual(read_json(ag_c / 'normalized-2' / 'conversations.json')['sessions'][f'claude:{nid_c}'], old_c)

        # (d) Different conversation under the same IDs (r1/r2 exist but different prompt text): C_old kept intact!
        ag_d, nid_d, old_d, _, _ = _setup_converted()
        ad_diff = _FakeAdapter(
            'claude', mode='returned', refs_reused=True,
            view_rows=[('r1', 'prompt'), ('r2', 'prompt')],
            batches=[NormalizeIncrementalResult(
                turns=(
                    NormalizedTurnMeta(id='r1', kind='prompt', source='person'),
                    NormalizedTurnMeta(id='r2', kind='prompt', source='person'),
                ),
                rows=(
                    NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(nt.entry_from_data(_prompt_entry('COMPLETELY DIFFERENT', ref='r1')),)),
                    NormalizedRowRecord(native_row='r2', turn_id='r2', entries=(nt.entry_from_data(_prompt_entry('second prompt', ref='r2')),)),
                ),
                state={'s': 1},
            )],
        )
        with patch('multiverse.harnesses.load', return_value=ad_diff):
            page_d = normalization.read_normalized(self.root, ag_d)
            self.assertEqual([t.entries[0].body.parts[0].text for t in page_d.transcript.turns], ['first prompt', 'second prompt'])
            self.assertEqual(read_json(ag_d / 'normalized-2' / 'conversations.json')['sessions'][f'claude:{nid_d}'], old_d)

    def test_live_agent_safety_locks_and_stale_staging_reaper(self):
        """Busy v1/v2 locks, live in-turn agents, and pending transitions defer safely without marking unconvertible; dead-PID staging dirs are reaped under v2 lock while live-PID staging dirs stay untouched."""
        # 1. Live in-turn agent deferred.
        ag_live, nid_live = self._make_agent(harness='claude', state='running')
        write_json(ag_live / 'runtime.json', {'schema': 1, 'state': 'running', 'in_turn': True, 'pid': os.getpid()})
        _write_v1_conversation(
            ag_live, harness='claude',
            sessions_spec={nid_live: {'row_count': 1, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r1', 'last_row_seq': 1}},
            log_records=[
                {'op': 'turn_ord', 'native_id': nid_live, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                {'op': 'row', 'native_id': nid_live, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid_live, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('live', ref='r1')},
            ],
        )
        # 2. Busy v1 lock deferred + dead vs live staging dirs.
        ag_lock, nid_lock = self._make_agent(harness='claude', state='stopped')
        _write_v1_conversation(
            ag_lock, harness='claude',
            sessions_spec={nid_lock: {'row_count': 1, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r1', 'last_row_seq': 1}},
            log_records=[
                {'op': 'turn_ord', 'native_id': nid_lock, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                {'op': 'row', 'native_id': nid_lock, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid_lock, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('locked', ref='r1')},
            ],
        )
        v1_lock_path = ag_lock / 'normalized' / '.store.lock'
        v1_lock_path.touch()
        ad = _FakeAdapter('claude', mode='absent')
        with open(v1_lock_path, 'r+') as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with patch('multiverse.harnesses.load', return_value=ad):
                    res = store_migration.migrate_scope(self.root, apply=True)
                    self.assertEqual(res['converted'], 0)
                    self.assertEqual(res['deferred'], 2)
                    self.assertEqual(res['unconvertible'], 0)
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

        # Now release lock, plant a dead-PID staging dir and a live-PID staging dir in ag_lock/normalized-2/
        v2_dir = ag_lock / 'normalized-2'
        dead_stage = v2_dir / '.migrate-99999999-dead'
        live_stage = v2_dir / f'.migrate-{os.getpid()}-live'
        dead_stage.mkdir(parents=True)
        live_stage.mkdir(parents=True)
        with patch('multiverse.harnesses.load', return_value=ad):
            res2 = store_migration.migrate_scope(self.root, apply=True)
            self.assertEqual(res2['converted'], 1)
        self.assertFalse(dead_stage.exists())
        self.assertTrue(live_stage.exists())

    def test_update_step_budget_ordering_doctor_and_cli_command(self):
        """mv2 plugins migrate --apply runs store_migration before mv.updated without altering exit status, timeout writes doctor-visible status, and mv2 migrate-transcripts --apply clears doctor cleanly."""
        ag, nid = self._make_agent(harness='claude', state='stopped')
        _write_v1_conversation(
            ag, harness='claude',
            sessions_spec={nid: {'row_count': 1, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r1', 'last_row_seq': 1}},
            log_records=[
                {'op': 'turn_ord', 'native_id': nid, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                {'op': 'row', 'native_id': nid, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('update-test', ref='r1')},
            ],
        )
        ad = _FakeAdapter('claude', mode='absent')
        with patch('multiverse.harnesses.load', return_value=ad):
            # 1. Expired budget during update records incomplete status visible in doctor!
            tx_timeout = store_migration.after_update([self.root], deadline=time.monotonic() - 1.0)
            self.assertTrue(tx_timeout['timed_out'])
            probs_before = store_migration.doctor_problems(self.root, self.root)
            self.assertTrue(any('did not finish during the last update' in p for p in probs_before), probs_before)
            self.assertTrue(any('mv2 migrate-transcripts --apply' in p for p in probs_before), probs_before)

            # 2. plugins migrate --apply runs store_migration BEFORE plugins.after_update (mv.updated).
            order: list[str] = []
            orig_tx = store_migration.after_update

            def _spy_tx(scopes, *, deadline=None):
                order.append('store_migration')
                return orig_tx(scopes, deadline=deadline)

            def _spy_plugins_after(scopes):
                order.append('mv.updated')
                return []

            with patch.object(store_migration, 'after_update', side_effect=_spy_tx), \
                 patch('multiverse.plugins.after_update', side_effect=_spy_plugins_after), \
                 patch('multiverse.runtime.receipt_migration.after_update'):
                mig_res = plugins_tool.run(self.root, plugin_action='migrate', apply=True, recursive=True)
            self.assertEqual(order, ['store_migration', 'mv.updated'])
            self.assertNotIn('ok', mig_res)  # exit 0 preserved
            self.assertEqual(mig_res['transcripts']['converted'], 1)
            # Doctor is now completely clean!
            self.assertEqual(store_migration.doctor_problems(self.root, self.root), [])

            # 3. update.format_output renders one concise summary line for transcripts, and older updaters'
            #    _conversion contract is preserved (exit 0, identical keys without old stores, optional key ignored).
            from types import SimpleNamespace
            clean_res = plugins_tool.run(self.root, plugin_action='migrate', apply=True, recursive=True)
            self.assertNotIn('transcripts', clean_res)
            self.assertNotIn('ok', clean_res)
            parsed_clean = update_tool._conversion(
                self.root, SimpleNamespace(returncode=0, stdout=json.dumps(clean_res), stderr=''),
            )
            self.assertEqual(parsed_clean['state'], 'none')
            self.assertNotIn('transcripts', parsed_clean)

            parsed_with_tx = update_tool._conversion(
                self.root, SimpleNamespace(returncode=0, stdout=json.dumps(mig_res), stderr=''),
            )
            self.assertEqual(parsed_with_tx['state'], 'none')
            self.assertEqual(parsed_with_tx['transcripts']['converted'], 1)

            formatted = update_tool.format_output({
                'ok': True, 'check': False, 'json': False, 'commits': 1,
                'before': 'aaaaaaa', 'after': 'bbbbbbb', 'notes': [],
                'environment': {'state': 'synced'},
                'transcripts': {'converted': 2, 'deferred': 1, 'unconvertible': 0, 'timed_out': False, 'errors': []},
            })
            self.assertIn('converted 2 older stored transcript(s)', formatted)
            self.assertIn('mv2 doctor', formatted)

    def test_security_symlinks_oversized_and_bad_conv_id_refused(self):
        """Symlinked normalized/, symlinked conversations.json, oversized conversations.json, and non-UUID conv_ids are refused without publishing."""
        ad = _FakeAdapter('claude', mode='absent')
        for kind in ('symlink_dir', 'symlink_reg', 'oversized_reg', 'traversal_cid'):
            with self.subTest(kind=kind):
                ag, nid = self._make_agent(harness='claude')
                if kind == 'symlink_dir':
                    outside = self.work / f'outside-{uuid4()}'
                    outside.mkdir()
                    (ag / 'normalized').symlink_to(outside)
                elif kind == 'symlink_reg':
                    (ag / 'normalized').mkdir()
                    outside_f = self.work / f'reg-{uuid4()}.json'
                    write_json(outside_f, {'schema': 1, 'sessions': {f'claude:{nid}': str(uuid4())}})
                    (ag / 'normalized' / 'conversations.json').symlink_to(outside_f)
                elif kind == 'oversized_reg':
                    (ag / 'normalized').mkdir()
                    pad = 'x' * (store_migration._MAX_REGISTRY_BYTES + 64)
                    (ag / 'normalized' / 'conversations.json').write_text(f'{{"schema":1,"sessions":{{}},"pad":"{pad}"}}')
                elif kind == 'traversal_cid':
                    (ag / 'normalized').mkdir()
                    write_json(ag / 'normalized' / 'conversations.json', {'schema': 1, 'sessions': {f'claude:{nid}': '../escape'}})
                with patch('multiverse.harnesses.load', return_value=ad):
                    res = store_migration.migrate_scope(self.root, apply=True)
                    self.assertEqual(res['converted'], 0)
                    ag_entry = next(a for a in res['agents'] if a['agent'] == ag.name)
                    self.assertEqual(len(ag_entry['unconvertible']), 1)
                    self.assertFalse((ag / 'normalized-2' / 'conversations.json').exists())

    def test_store_error_named_commands_are_registered_in_cli_and_help_first_sentence(self):
        """Every `mv2 <cmd>` command named in normalized_store.py and store_migration.py error/doctor texts is registered in cli.COMMANDS, and migrate-transcripts help states it never touches harness files."""
        cmd_re = re.compile(r"(?:(?:run|rerun)\s+|`|;\s+)mv2\s+(?:-u\s+(?:'[^']*'|\S+)\s+)?([a-z][a-z0-9-]*)")

        def _extract(text: str) -> set[str]:
            return set(cmd_re.findall(text))

        # 1. normalized_store._LEGACY_STORE_GONE_MESSAGE
        named = _extract(normalized_store._LEGACY_STORE_GONE_MESSAGE)
        self.assertTrue(named, 'expected _LEGACY_STORE_GONE_MESSAGE to name a command')
        for cmd in named:
            self.assertIn(cmd, cli.COMMANDS, f'Command {cmd!r} named in store error is not in cli.COMMANDS')

        # 2. store_migration.legacy_store_gone_error texts (store-wide stopped & pending)
        ag_err, nid_err = self._make_agent(harness='claude')
        (ag_err / 'normalized').mkdir(parents=True, exist_ok=True)
        (ag_err / 'normalized' / 'conversations.json').write_text('{bad', encoding='utf-8')
        store_migration._record_unconvertible(
            ag_err, '*', v1_conv_id=None, reason='damaged normalized/conversations.json',
            fingerprint=store_migration.legacy_fingerprint(ag_err),
        )
        all_named = set(named)
        for pending in (False, True):
            err_text = str(store_migration.legacy_store_gone_error(ag_err, 'claude', nid_err, pending=pending))
            found = _extract(err_text)
            self.assertTrue(found, f'expected legacy_store_gone_error(pending={pending}) to name a command: {err_text}')
            all_named.update(found)

        # 3. store_migration.doctor_problems texts (damaged agents + >5 overflow + subverse -u)
        sub_root = self.root / 'subverses' / 'cmd-check'
        templates.create(sub_root, 'cmd-check', workdir=self.workspace)
        for idx in range(store_migration._MAX_DOCTOR_UNCONV_DETAILS + 1):
            ag_sub = sub_root / 'state' / 'agents' / f'sub-ag-{idx:02d}'
            (ag_sub / 'normalized').mkdir(parents=True, exist_ok=True)
            (ag_sub / 'normalized' / 'conversations.json').write_text('{bad', encoding='utf-8')
        for scope in (self.root, sub_root):
            probs = store_migration.doctor_problems(self.root, scope)
            self.assertTrue(probs, f'expected doctor_problems for {scope}')
            for p in probs:
                found = _extract(p)
                self.assertTrue(found, f'expected doctor problem to name a command: {p}')
                all_named.update(found)

        for cmd in all_named:
            self.assertIn(cmd, cli.COMMANDS, f'Command {cmd!r} named in store/doctor text is not in cli.COMMANDS')
        self.assertIn('migrate-transcripts', all_named)
        self.assertIn('doctor', all_named)

        first_sentence = (migrate_transcripts.__doc__ or '').strip()
        self.assertIn('mv2 itself stored', first_sentence)
        self.assertIn('never touches', first_sentence)
        # Smoke-test dry-run CLI helper on empty universe.
        empty_root = self.work / 'empty-uni'
        templates.create(empty_root, 'empty-uni', workdir=self.workspace)
        dry = migrate_transcripts.run(empty_root, apply=False, recursive=True)
        self.assertEqual(dry['converted'], 0)
        self.assertEqual(dry['would_convert'], 0)

    def test_already_registered_v2_untouched_and_native_present_skipped_and_recursive_subverse(self):
        """Sessions already in normalized-2 keep their existing conv_id and norm2: cursors; native-present sessions are skipped; --recursive converts eligible subverse agents too."""
        # 1. Already-registered v2 session stays untouched.
        ag_reg, nid_reg = self._make_agent(harness='claude')
        existing_cid = str(uuid4())
        write_json(ag_reg / 'normalized-2' / 'conversations.json', {'schema': 2, 'sessions': {f'claude:{nid_reg}': existing_cid}})
        _write_v1_conversation(
            ag_reg, harness='claude',
            sessions_spec={nid_reg: {'row_count': 1, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r1', 'last_row_seq': 1}},
            log_records=[
                {'op': 'turn_ord', 'native_id': nid_reg, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                {'op': 'row', 'native_id': nid_reg, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid_reg, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('old', ref='r1')},
            ],
        )
        # 2. Subverse agent with file gone converts when recursive=True and is untouched when recursive=False.
        sub_root = self.root / 'subverses' / 'child'
        templates.create(sub_root, 'child', workdir=self.workspace)
        ag_sub, nid_sub = self._make_agent(harness='claude', root=sub_root)
        _write_v1_conversation(
            ag_sub, harness='claude',
            sessions_spec={nid_sub: {'row_count': 1, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r1', 'last_row_seq': 1}},
            log_records=[
                {'op': 'turn_ord', 'native_id': nid_sub, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                {'op': 'row', 'native_id': nid_sub, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid_sub, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('sub-turn-1', ref='r1')},
                {'op': 'turn_ord', 'native_id': nid_sub, 'ord': 1, 'turn_id': 'r2', 'rs': 2},
                {'op': 'row', 'native_id': nid_sub, 'native_row': 'r2', 'row_seq': 2, 'turn_id': 'r2', 'boundary_seq': 2, 'seqs': [2]},
                {'op': 'entry', 'seq': 2, 'row_seq': 2, 'turn_id': 'r2', 'native_id': nid_sub, 'native_row': 'r2', 'part_index': 0, 'entry': _prompt_entry('sub-turn-2', ref='r2')},
            ],
        )
        ad = _FakeAdapter('claude', mode='absent')
        with patch('multiverse.harnesses.load', return_value=ad):
            non_rec = migrate_transcripts.run(self.root, apply=True, recursive=False)
            self.assertEqual(non_rec['converted'], 0)
            self.assertFalse((ag_sub / 'normalized-2' / 'conversations.json').exists())

            rec = migrate_transcripts.run(self.root, apply=True, recursive=True)
            self.assertEqual(rec['converted'], 1)
            # Existing v2 mapping untouched.
            self.assertEqual(read_json(ag_reg / 'normalized-2' / 'conversations.json')['sessions'][f'claude:{nid_reg}'], existing_cid)
            # File-gone regrouped pair kept as two turns in subverse.
            page_sub = normalization.read_normalized(sub_root, ag_sub)
            self.assertEqual([t.id for t in page_sub.transcript.turns], ['r1', 'r2'])

        # 3. Native-present session is skipped (not converted).
        ag_pres, nid_pres = self._make_agent(harness='claude')
        _write_v1_conversation(
            ag_pres, harness='claude',
            sessions_spec={nid_pres: {'row_count': 1, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r1', 'last_row_seq': 1}},
            log_records=[
                {'op': 'turn_ord', 'native_id': nid_pres, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                {'op': 'row', 'native_id': nid_pres, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid_pres, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('present', ref='r1')},
            ],
        )
        with patch('multiverse.harnesses.load', return_value=_FakeAdapter('claude', mode='present', view_rows=[('r1', 'prompt')])):
            res_p = store_migration.migrate_scope(self.root, apply=True)
            self.assertEqual(res_p['converted'], 0)
            self.assertFalse((ag_pres / 'normalized-2' / 'conversations.json').exists())

    def test_deadline_inside_single_conversation_stops_cleanly_and_leaves_no_staging(self):
        """An expired deadline inside a single conversation's replay aborts cleanly, removes staging, keeps normalized/ content hashes unchanged, records incomplete update status for doctor, and succeeds on rerun."""
        ag, nid = self._make_agent(harness='claude')
        log_recs = []
        for i in range(1, 300):
            rname = f'r{i}'
            log_recs.append({'op': 'turn_ord', 'native_id': nid, 'ord': i - 1, 'turn_id': rname, 'rs': i})
            log_recs.append({'op': 'row', 'native_id': nid, 'native_row': rname, 'row_seq': i, 'turn_id': rname, 'boundary_seq': i, 'seqs': [i]})
            log_recs.append({'op': 'entry', 'seq': i, 'row_seq': i, 'turn_id': rname, 'native_id': nid, 'native_row': rname, 'part_index': 0, 'entry': _prompt_entry(f'msg {i}', ref=rname)})
        _write_v1_conversation(
            ag, harness='claude',
            sessions_spec={nid: {'row_count': 299, 'turn_count': 299, 'first_row': 'r1', 'last_row': 'r299', 'last_row_seq': 299}},
            log_records=log_recs,
        )
        v1_before = _dir_content_hashes(ag / 'normalized')

        # Advance the clock only after _convert_v1_to_v2_staged has entered and created its staging folder,
        # so we prove mid-conversation interruption (not between-conversation timeout).
        real_monotonic = time.monotonic
        base = real_monotonic()
        state = {'in_replay': False, 'replay_checks': 0}
        orig_convert = store_migration._convert_v1_to_v2_staged

        def _spy_convert(*args, **kwargs):
            state['in_replay'] = True
            return orig_convert(*args, **kwargs)

        def _expiring_monotonic():
            if state['in_replay']:
                state['replay_checks'] += 1
                if state['replay_checks'] >= 3:
                    return base + 10.0
            return base

        ad = _FakeAdapter('claude', mode='absent')
        with patch('multiverse.harnesses.load', return_value=ad), \
             patch.object(store_migration, '_convert_v1_to_v2_staged', side_effect=_spy_convert), \
             patch.object(store_migration.normalized_index, 'rebuild_index',
                          side_effect=AssertionError('in-loop deadline must stop before rebuild_index')), \
             patch.object(store_migration.time, 'monotonic', side_effect=_expiring_monotonic):
            upd = store_migration.after_update([self.root], deadline=base + 5.0)
        self.assertTrue(state['in_replay'])
        self.assertGreaterEqual(state['replay_checks'], 3)
        self.assertTrue(upd['timed_out'])
        self.assertEqual(upd['converted'], 0)
        self.assertEqual(upd['unconvertible'], 0)
        self.assertFalse((ag / 'normalized-2' / 'unconvertible.json').exists())
        # Staging removed, normalized-2/conversations.json untouched, normalized/ content hashes unchanged.
        self.assertFalse((ag / 'normalized-2' / 'conversations.json').exists())
        leftover = [p.name for p in (ag / 'normalized-2').iterdir()] if (ag / 'normalized-2').exists() else []
        self.assertEqual([n for n in leftover if n.startswith('.migrate-')], [])
        self.assertEqual(v1_before, _dir_content_hashes(ag / 'normalized'))

        # A timeout inside _snapshot_v1_conversation's log-read loop must also report timed_out, never unconvertible.json.
        snap_state = {'in_read_loop': False}
        orig_open_reg = store_migration.normalized_index.open_regular_at

        def _spy_open_reg(dir_fd, name, flags, *args, **kwargs):
            if name == 'log.jsonl':
                snap_state['in_read_loop'] = True
            return orig_open_reg(dir_fd, name, flags, *args, **kwargs)

        def _snap_expiring_monotonic():
            return base + 10.0 if snap_state['in_read_loop'] else base

        with patch('multiverse.harnesses.load', return_value=ad), \
             patch.object(store_migration.normalized_index, 'open_regular_at', side_effect=_spy_open_reg), \
             patch.object(store_migration.time, 'monotonic', side_effect=_snap_expiring_monotonic):
            snap_upd = store_migration.after_update([self.root], deadline=base + 5.0)
        self.assertTrue(snap_state['in_read_loop'])
        self.assertTrue(snap_upd['timed_out'])
        self.assertEqual(snap_upd['converted'], 0)
        self.assertEqual(snap_upd['unconvertible'], 0)
        self.assertFalse((ag / 'normalized-2' / 'unconvertible.json').exists())
        self.assertEqual(v1_before, _dir_content_hashes(ag / 'normalized'))
        # Doctor surfaces the incomplete update pass.
        with patch('multiverse.harnesses.load', return_value=ad):
            probs = store_migration.doctor_problems(self.root, self.root)
            self.assertTrue(any('did not finish during the last update' in p for p in probs), probs)
            # A rerun with normal budget completes cleanly and clears the incomplete marker.
            res = store_migration.migrate_tree(self.root, apply=True)
            self.assertEqual(res['converted'], 1)
            self.assertFalse(res['timed_out'])
            self.assertEqual(v1_before, _dir_content_hashes(ag / 'normalized'))
            self.assertFalse((self.root / store_migration.UPDATE_STATUS_FILE).exists())
            page = normalization.read_normalized(self.root, ag, limit=500)
            self.assertEqual(len(page.transcript.turns), 299)

    def test_repaired_unconvertible_store_invalidates_fingerprint_across_read_doctor_dry_run_and_update(self):
        """Fixing permissions on a damaged v1 log or normalized/ directory invalidates cached unconvertible.json across reads, doctor, dry run, and mv2 update."""
        if os.geteuid() == 0:
            self.skipTest('chmod 000 does not deny root')
        ad = _FakeAdapter('claude', mode='absent')
        for target in ('log_file', 'legacy_dir'):
            with self.subTest(target=target):
                ag, nid = self._make_agent(harness='claude')
                cid = _write_v1_conversation(
                    ag, harness='claude',
                    sessions_spec={nid: {'row_count': 1, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r1', 'last_row_seq': 1}},
                    log_records=[
                        {'op': 'turn_ord', 'native_id': nid, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                        {'op': 'row', 'native_id': nid, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                        {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('repaired prompt', ref='r1')},
                    ],
                )
                broken_path = (ag / 'normalized' / cid / 'log.jsonl') if target == 'log_file' else (ag / 'normalized')
                restore_mode = 0o600 if target == 'log_file' else 0o700
                try:
                    os.chmod(broken_path, 0)
                    with patch('multiverse.harnesses.load', return_value=ad):
                        upd1 = store_migration.after_update([self.root])
                        self.assertEqual(upd1['converted'], 0)
                        self.assertEqual(upd1['unconvertible'], 1)
                        self.assertTrue((ag / 'normalized-2' / 'unconvertible.json').exists())

                    # Repair permissions without changing size, inode, or mtime.
                    os.chmod(broken_path, restore_mode)
                    with patch('multiverse.harnesses.load', return_value=ad):
                        # 1. Read no longer reports stale "damaged" / "Permission denied"; it names migrate-transcripts --apply.
                        with self.assertRaises(transcripts.Unavailable) as err:
                            normalization.read_normalized(self.root, ag)
                        self.assertIn('mv2 migrate-transcripts --apply', str(err.exception))
                        self.assertNotIn('damaged', str(err.exception))

                        # 2. Dry run lists it under would_convert, not unconvertible.
                        dry = store_migration.migrate_scope(self.root, apply=False)
                        ag_dry = next(a for a in dry['agents'] if a['agent'] == ag.name)
                        self.assertEqual(len(ag_dry['would_convert']), 1)
                        self.assertEqual(ag_dry['unconvertible'], [])

                        # 3. Doctor reports it as eligible for migrate-transcripts --apply, not damaged.
                        probs = store_migration.doctor_problems(self.root, self.root)
                        self.assertTrue(any('mv2 migrate-transcripts --apply' in p for p in probs), probs)
                        self.assertFalse(any('damaged older transcripts' in p for p in probs), probs)

                        # 4. Next mv2 update converts it cleanly and clears the stale unconvertible record (including '*').
                        upd2 = store_migration.after_update([self.root])
                        self.assertEqual(upd2['converted'], 1)
                        self.assertEqual(upd2['unconvertible'], 0)
                        unconv_after = read_json(ag / 'normalized-2' / 'unconvertible.json')['sessions']
                        self.assertNotIn(f'claude:{nid}', unconv_after)
                        self.assertNotIn('*', unconv_after)
                        page = normalization.read_normalized(self.root, ag)
                        self.assertEqual([t.id for t in page.transcript.turns], ['r1'])
                finally:
                    try:
                        os.chmod(broken_path, restore_mode)
                    except OSError:
                        pass

        # A session-keyed unconvertible entry recorded with fingerprint=None (e.g. legacy dir briefly unreadable)
        # is also invalidated by _active_unconvertible_entry once normalized/ is readable.
        ag_nf, nid_nf = self._make_agent(harness='claude')
        cid_nf = _write_v1_conversation(
            ag_nf, harness='claude',
            sessions_spec={nid_nf: {'row_count': 1, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r1', 'last_row_seq': 1}},
            log_records=[
                {'op': 'turn_ord', 'native_id': nid_nf, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                {'op': 'row', 'native_id': nid_nf, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': nid_nf, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('ok', ref='r1')},
            ],
        )
        store_migration._record_unconvertible(
            ag_nf, f'claude:{nid_nf}', v1_conv_id=cid_nf, reason='briefly unreadable', fingerprint=None,
        )
        self.assertIsNone(store_migration._active_unconvertible_entry(ag_nf, f'claude:{nid_nf}'))

    def test_damaged_legacy_store_wildcard_reaches_read_stored_without_affecting_healthy_or_absent_stores(self):
        """A wildcard '*' record in unconvertible.json enforces transcripts' four cases: Case 1 per-conversation Unavailable(retry=False), Case 2 store-wide Unavailable(retry=False) when stopped/earlier/non-pending, Case 3 plain Retry on pending fresh launch, Case 4 Retry(retry=True) naming the store on doubtful live pending launch (and reading normally at row 1), while never importing store_migration without a regular unconvertible.json."""
        import multiverse.runtime as mv_runtime
        import shutil
        import sys

        ad = _FakeAdapter('claude', mode='absent')

        # 1. Case 1 (per-conversation proof): old list WAS read and holds this conversation -> Unavailable(retry=False) with per-conversation text.
        ag_c1, nid_c1 = self._make_agent(harness='claude', state='stopped')
        write_json(ag_c1 / 'runtime.json', {'schema': 1, 'launch_id': 'launch-1', 'state': 'stopped'})
        c1_cdir = ag_c1 / 'launches' / 'launch-1'
        c1_cdir.mkdir(parents=True, exist_ok=True)
        write_json(c1_cdir / 'cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
        })
        cid_c1 = str(uuid4())
        write_json(ag_c1 / 'normalized' / 'conversations.json', {'schema': 1, 'sessions': {f'claude:{nid_c1}': cid_c1}})
        (ag_c1 / 'normalized' / cid_c1).mkdir(parents=True, exist_ok=True)
        (ag_c1 / 'normalized' / cid_c1 / 'position.json').write_text('{bad pos', encoding='utf-8')
        with patch('multiverse.harnesses.load', return_value=ad):
            store_migration.after_update([self.root])
            with self.assertRaises(transcripts.Unavailable) as ctx_c1:
                normalization.read_normalized(self.root, ag_c1)
            self.assertNotIsInstance(ctx_c1.exception, transcripts.Retry)
            self.assertFalse(ctx_c1.exception.retry)
            self.assertIn('An earlier version of mv2 stored this conversation', str(ctx_c1.exception))
            self.assertIn('damaged', str(ctx_c1.exception))
            self.assertNotIn('mv2 migrate-transcripts', str(ctx_c1.exception))
        shutil.rmtree(ag_c1, ignore_errors=True)

        # 2. Store-wide '*' damage (corrupt JSON, chmod 000 dir, symlink dir):
        #    - Stopped (Case 2): Unavailable(retry=False) with store-wide text (no false claim about this conversation, no migrate command).
        #    - Live pending without native_fresh_pending (Case 4): Retry(retry=True) naming the damaged store and mv2 doctor; reads normally once row 1 is written.
        #    - Live pending WITH native_fresh_pending (Case 3): plain pushed-head Retry without mentioning the old store.
        for kind in ('corrupt_json', 'unreadable_dir', 'symlink_dir'):
            if kind == 'unreadable_dir' and os.geteuid() == 0:
                continue
            for mode_case in ('stopped', 'running_doubtful', 'running_fresh'):
                with self.subTest(kind=kind, mode_case=mode_case):
                    state = 'stopped' if mode_case == 'stopped' else 'running'
                    ag, nid = self._make_agent(harness='claude', state=state)
                    if mode_case == 'stopped':
                        write_json(ag / 'runtime.json', {'schema': 1, 'launch_id': 'launch-1', 'state': 'stopped'})
                        cdir = ag / 'launches' / 'launch-1'
                        cdir.mkdir(parents=True, exist_ok=True)
                        write_json(cdir / 'cleanup.json', {
                            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
                            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
                        })
                    elif mode_case == 'running_fresh':
                        props = read_json(ag / 'properties.json')
                        write_json(ag / 'properties.json', {**props, 'native_fresh_pending': True})
                    norm_dir = ag / 'normalized'
                    outside = None
                    try:
                        if kind == 'corrupt_json':
                            norm_dir.mkdir(parents=True, exist_ok=True)
                            (norm_dir / 'conversations.json').write_text('{corrupt json', encoding='utf-8')
                        elif kind == 'unreadable_dir':
                            norm_dir.mkdir(parents=True, exist_ok=True)
                            write_json(norm_dir / 'conversations.json', {'schema': 1, 'sessions': {f'claude:{nid}': str(uuid4())}})
                            os.chmod(norm_dir, 0)
                        elif kind == 'symlink_dir':
                            outside = self.work / f'outside-m1-{uuid4()}'
                            outside.mkdir()
                            norm_dir.symlink_to(outside)

                        with patch('multiverse.harnesses.load', return_value=ad):
                            upd = store_migration.after_update([self.root])
                            self.assertGreaterEqual(upd['unconvertible'], 1)
                            self.assertIn('*', read_json(ag / 'normalized-2' / 'unconvertible.json')['sessions'])
                            if mode_case == 'stopped':
                                # Case 2: store-wide Unavailable(retry=False), says only what is known.
                                with self.assertRaises(transcripts.Unavailable) as ctx:
                                    normalization.read_normalized(self.root, ag)
                                self.assertNotIsInstance(ctx.exception, transcripts.Retry)
                                self.assertFalse(ctx.exception.retry)
                                self.assertEqual(ctx.exception.state, 'unavailable')
                                self.assertEqual(
                                    str(ctx.exception),
                                    "mv2 can't read the older transcript store in this universe, so it can't tell whether "
                                    "that store kept this conversation, and the harness has no file for it. "
                                    "`mv2 doctor` says what's wrong with the store.",
                                )
                            elif mode_case == 'running_doubtful':
                                # Case 4: Retry(retry=True) naming the store and doctor; once row 1 arrives, reads normally!
                                with self.assertRaises(transcripts.Retry) as ctx:
                                    normalization.read_normalized(self.root, ag)
                                self.assertTrue(ctx.exception.retry)
                                self.assertEqual(
                                    str(ctx.exception),
                                    "The harness has no file for this conversation yet, and mv2 can't read the older "
                                    "transcript store in this universe to tell whether that store kept it. "
                                    "`mv2 doctor` says what's wrong with the store.",
                                )
                                # Once the first row appears on the live agent, reading succeeds normally.
                                if kind == 'corrupt_json':
                                    ad_live = _FakeAdapter(
                                        'claude', mode='present',
                                        view_rows=[('r1', 'prompt')],
                                        batches=[NormalizeIncrementalResult(
                                            turns=(NormalizedTurnMeta(id='r1', kind='prompt', source='person'),),
                                            rows=(NormalizedRowRecord(native_row='r1', turn_id='r1', entries=(nt.from_data(_prompt_entry('first row', ref='r1'), nt.Entry),)),),
                                            state={'b': 1},
                                        )],
                                    )
                                    with patch('multiverse.harnesses.load', return_value=ad_live):
                                        page_live = normalization.read_normalized(self.root, ag)
                                        self.assertEqual([t.id for t in page_live.transcript.turns], ['r1'])
                            else:
                                # Case 3: pending fresh launch -> plain pushed-head Retry, old store NOT mentioned.
                                with self.assertRaises(transcripts.Retry) as ctx:
                                    normalization.read_normalized(self.root, ag)
                                self.assertTrue(ctx.exception.retry)
                                self.assertNotIn('older transcript store', str(ctx.exception))
                                self.assertNotIn('mv2 doctor', str(ctx.exception))

                        # Removing a chmod-000 normalized/ folder must invalidate the '*' entry (ENOENT != EACCES).
                        if kind == 'unreadable_dir' and mode_case == 'stopped':
                            os.chmod(norm_dir, 0o700)
                            shutil.rmtree(norm_dir)
                            with patch('multiverse.harnesses.load', return_value=ad):
                                with self.assertRaises(transcripts.Unavailable) as after_rm:
                                    normalization.read_normalized(self.root, ag)
                                self.assertNotIn('older transcript store', str(after_rm.exception))
                    finally:
                        if kind == 'unreadable_dir' and norm_dir.exists():
                            try:
                                os.chmod(norm_dir, 0o700)
                            except OSError:
                                pass
                        if norm_dir.is_symlink():
                            norm_dir.unlink()
                        elif norm_dir.exists():
                            shutil.rmtree(norm_dir, ignore_errors=True)
                        shutil.rmtree(ag, ignore_errors=True)

        # 3. Healthy old store that does NOT hold this session -> live absent agent still gets plain Retry(retry=True).
        ag_other, _ = self._make_agent(harness='claude', state='running')
        write_json(ag_other / 'normalized' / 'conversations.json', {
            'schema': 1, 'sessions': {f'claude:{uuid4()}': str(uuid4())},
        })
        with patch('multiverse.harnesses.load', return_value=ad):
            with self.assertRaises(transcripts.Retry) as ctx_other:
                normalization.read_normalized(self.root, ag_other)
            self.assertTrue(ctx_other.exception.retry)
            self.assertNotIn('older transcript store', str(ctx_other.exception))

        # 4. No old store at all AND symlinked unconvertible.json (S_ISREG guard) -> Retry(retry=True) and store_migration is NEVER imported.
        for guard_case in ('no_old_store', 'symlink_unconvertible'):
            with self.subTest(guard_case=guard_case):
                ag_g, _ = self._make_agent(harness='claude', state='running')
                if guard_case == 'symlink_unconvertible':
                    outside_u = self.work / f'outside-u-{uuid4()}.json'
                    write_json(outside_u, {'schema': 1, 'sessions': {'*': {'reason': 'spoofed', 'fingerprint': 'x'}}})
                    (ag_g / 'normalized-2').mkdir(parents=True, exist_ok=True)
                    (ag_g / 'normalized-2' / 'unconvertible.json').symlink_to(outside_u)
                saved_mod = sys.modules.pop('multiverse.runtime.store_migration', None)
                had_attr = hasattr(mv_runtime, 'store_migration')
                if had_attr:
                    delattr(mv_runtime, 'store_migration')
                try:
                    with patch('multiverse.harnesses.load', return_value=ad):
                        with self.assertRaises(transcripts.Retry) as ctx_none:
                            normalization.read_normalized(self.root, ag_g)
                        self.assertTrue(ctx_none.exception.retry)
                        self.assertNotIn('multiverse.runtime.store_migration', sys.modules)
                        self.assertFalse(hasattr(mv_runtime, 'store_migration'))
                finally:
                    if saved_mod is not None:
                        sys.modules['multiverse.runtime.store_migration'] = saved_mod
                        if had_attr:
                            setattr(mv_runtime, 'store_migration', saved_mod)

    def test_session_home_fallback_requires_matching_harness(self):
        """An earlier v1 session without a per-session home claim must not fall back to another harness's native_session_home (which would falsely classify it as absent)."""
        ag_cross, _ = self._make_agent(harness='codex', state='stopped')
        old_claude_nid = str(uuid4())
        _write_v1_conversation(
            ag_cross, harness='claude',
            sessions_spec={old_claude_nid: {'row_count': 1, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r1', 'last_row_seq': 1}},
            log_records=[
                {'op': 'turn_ord', 'native_id': old_claude_nid, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                {'op': 'row', 'native_id': old_claude_nid, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': old_claude_nid, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('cross', ref='r1')},
            ],
        )
        ad_claude = _FakeAdapter('claude', mode='absent')
        ad_codex = _FakeAdapter('codex', mode='absent')

        def _load(_root, name):
            return ad_claude if name == 'claude' else ad_codex

        with patch('multiverse.harnesses.load', side_effect=_load):
            res = store_migration.migrate_scope(self.root, apply=True)
            self.assertEqual(res['converted'], 0)
            self.assertFalse((ag_cross / 'normalized-2' / 'conversations.json').exists())

        # Same harness DOES fall back to properties['native_session_home'] and converts cleanly.
        ag_same, _ = self._make_agent(harness='claude', state='stopped')
        old_same_nid = str(uuid4())
        _write_v1_conversation(
            ag_same, harness='claude',
            sessions_spec={old_same_nid: {'row_count': 1, 'turn_count': 1, 'first_row': 'r1', 'last_row': 'r1', 'last_row_seq': 1}},
            log_records=[
                {'op': 'turn_ord', 'native_id': old_same_nid, 'ord': 0, 'turn_id': 'r1', 'rs': 1},
                {'op': 'row', 'native_id': old_same_nid, 'native_row': 'r1', 'row_seq': 1, 'turn_id': 'r1', 'boundary_seq': 1, 'seqs': [1]},
                {'op': 'entry', 'seq': 1, 'row_seq': 1, 'turn_id': 'r1', 'native_id': old_same_nid, 'native_row': 'r1', 'part_index': 0, 'entry': _prompt_entry('same', ref='r1')},
            ],
        )
        with patch('multiverse.harnesses.load', side_effect=_load):
            res_same = store_migration.migrate_scope(self.root, apply=True)
            self.assertEqual(res_same['converted'], 1)
            self.assertTrue((ag_same / 'normalized-2' / 'conversations.json').exists())

    def test_doctor_names_damaged_agent_folders_up_to_five_with_overflow_and_repair_wording(self):
        """mv2 doctor names each damaged agent, its ID, its normalized/ folder and reason (up to 5, with overflow pointing to mv2 migrate-transcripts) without promising conversion of unrepaired corruption."""
        # 1. Single named agent with store-wide torn conversations.json.
        ag1, _ = self._make_agent(harness='claude')
        props1 = read_json(ag1 / 'properties.json')
        write_json(ag1 / 'properties.json', {**props1, 'name': 'alpha-agent'})
        (ag1 / 'normalized').mkdir(parents=True, exist_ok=True)
        (ag1 / 'normalized' / 'conversations.json').write_text('[1,', encoding='utf-8')
        probs_one = store_migration.doctor_problems(self.root, self.root)
        self.assertEqual(len(probs_one), 1, probs_one)
        line1 = probs_one[0]
        self.assertIn(f'alpha-agent ({ag1.name})', line1)
        self.assertIn(str(ag1 / 'normalized'), line1)
        self.assertIn('damaged normalized/conversations.json', line1)
        self.assertIn('mv2 migrate-transcripts will not convert it as is', line1)
        self.assertIn('if it can be repaired, run mv2 migrate-transcripts --apply', line1)

        # 2. Seven damaged agents (including corrupt properties.json, name==id, symlink properties.json, symlink normalized/,
        #    and an agent with 2 damaged per-session conversations) -> 5 per-agent lines + 1 overflow line.
        extra_ids = []
        native_home = self.work / 'native-home'
        native_home.mkdir(parents=True, exist_ok=True)
        ad_absent = _FakeAdapter('claude', mode='absent')
        for idx in range(6):
            aid = f'00000000-0000-4000-8000-{idx:012d}'
            extra_ids.append(aid)
            ag = self.root / 'state' / 'agents' / aid
            ag.mkdir(parents=True, exist_ok=True)
            if idx == 0:
                (ag / 'properties.json').write_text('{broken', encoding='utf-8')
            elif idx == 2:
                write_json(ag / 'properties.json', {'id': aid, 'name': aid, 'harness': 'claude'})
            elif idx == 3:
                outside_props = self.work / f'outside-props-{idx}.json'
                write_json(outside_props, {'id': aid, 'name': 'escaped-name', 'harness': 'claude'})
                (ag / 'properties.json').symlink_to(outside_props)
            else:
                write_json(ag / 'properties.json', {
                    'id': aid, 'name': f'agent-{idx}', 'harness': 'claude',
                    'native_session_home': str(self.work / 'native-home'),
                })
            if idx == 1:
                outside = self.work / f'outside-doc-{idx}'
                outside.mkdir(parents=True, exist_ok=True)
                (ag / 'normalized').symlink_to(outside)
            elif idx == 4:
                c1, c2 = str(uuid4()), str(uuid4())
                n1, n2 = str(uuid4()), str(uuid4())
                (ag / 'normalized' / c1).mkdir(parents=True)
                (ag / 'normalized' / c2).mkdir(parents=True)
                write_json(ag / 'normalized' / 'conversations.json', {
                    'schema': 1, 'sessions': {f'claude:{n1}': c1, f'claude:{n2}': c2},
                })
                (ag / 'normalized' / c1 / 'position.json').write_text('{corrupt1', encoding='utf-8')
                (ag / 'normalized' / c2 / 'position.json').write_text('{corrupt2', encoding='utf-8')
            else:
                (ag / 'normalized').mkdir(parents=True, exist_ok=True)
                (ag / 'normalized' / 'conversations.json').write_text('{bad', encoding='utf-8')

        with patch('multiverse.harnesses.load', return_value=ad_absent):
            probs_many = store_migration.doctor_problems(self.root, self.root)
        self.assertEqual(len(probs_many), 6, probs_many)  # 5 detail lines + 1 overflow line
        detail_lines, overflow_line = probs_many[:5], probs_many[5]
        # First 5 in sorted agent_dir order are extra_ids[0..4].
        self.assertTrue(detail_lines[0].startswith(f'{extra_ids[0]}: '), detail_lines[0])
        self.assertIn(str(self.root / 'state' / 'agents' / extra_ids[0] / 'normalized'), detail_lines[0])
        self.assertIn(f'agent-1 ({extra_ids[1]})', detail_lines[1])
        self.assertIn('symlink or not a directory', detail_lines[1])
        self.assertTrue(detail_lines[2].startswith(f'{extra_ids[2]}: '), detail_lines[2])
        self.assertTrue(detail_lines[3].startswith(f'{extra_ids[3]}: '), detail_lines[3])
        self.assertNotIn('escaped-name', detail_lines[3])
        self.assertIn(f'agent-4 ({extra_ids[4]})', detail_lines[4])
        self.assertIn('2 conversation(s):', detail_lines[4])
        self.assertIn('2 more agent(s) have damaged older transcripts in normalized/', overflow_line)
        self.assertIn('run mv2 migrate-transcripts to list all', overflow_line)

        # 3. Subverse scope includes -u <scope> on both the repair hint and the overflow dry-run command.
        sub_root = self.root / 'subverses' / 'child-doc'
        templates.create(sub_root, 'child-doc', workdir=self.workspace)
        for idx in range(6):
            ag_s = sub_root / 'state' / 'agents' / f'sub-ag-{idx:02d}'
            (ag_s / 'normalized').mkdir(parents=True, exist_ok=True)
            (ag_s / 'normalized' / 'conversations.json').write_text('{bad', encoding='utf-8')
        sub_probs = store_migration.doctor_problems(self.root, sub_root)
        self.assertEqual(len(sub_probs), 6, sub_probs)
        self.assertIn(f'mv2 -u {sub_root} migrate-transcripts --apply', sub_probs[0])
        self.assertIn(f'run mv2 -u {sub_root} migrate-transcripts to list all', sub_probs[5])

    def test_read_detects_damaged_legacy_store_directly_without_unconvertible_record(self):
        """Before mv2 update or migrate-transcripts ever writes unconvertible.json, a read whose harness file is absent detects a damaged normalized/ store directly (Cases 2/3/4) without importing store_migration, while treating missing normalized/ or empty normalized/ without conversations.json as absent."""
        from contextlib import suppress
        import shutil
        import sys
        import multiverse.runtime as mv_runtime

        ad_pending = _FakeAdapter('claude', mode='absent')
        ad_codex = _FakeAdapter('codex', mode='absent')
        ad_codex.normalize_incremental = lambda req, *, reader=None: (_ for _ in ()).throw(
            TranscriptUnavailable('codex file is gone', retry=False, native_absent=True)
        )
        for kind in ('corrupt_json', 'unreadable_dir', 'symlink_dir', 'symlink_file', 'bad_schema'):
            if kind == 'unreadable_dir' and os.geteuid() == 0:
                continue
            for mode_case in ('stopped', 'running_doubtful', 'running_fresh', 'codex_absent'):
                with self.subTest(kind=kind, mode=mode_case):
                    harness = 'codex' if mode_case == 'codex_absent' else 'claude'
                    state = 'stopped' if mode_case in ('stopped', 'codex_absent') else 'running'
                    ag, _ = self._make_agent(harness=harness, state=state)
                    if mode_case == 'stopped':
                        write_json(ag / 'runtime.json', {'schema': 1, 'launch_id': 'launch-1', 'state': 'stopped'})
                        cdir = ag / 'launches' / 'launch-1'
                        cdir.mkdir(parents=True, exist_ok=True)
                        write_json(cdir / 'cleanup.json', {
                            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
                            'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
                        })
                    elif mode_case == 'running_fresh':
                        props = read_json(ag / 'properties.json')
                        write_json(ag / 'properties.json', {**props, 'native_fresh_pending': True})
                    norm_dir = ag / 'normalized'
                    try:
                        if kind == 'corrupt_json':
                            norm_dir.mkdir(parents=True, exist_ok=True)
                            (norm_dir / 'conversations.json').write_text('[1,', encoding='utf-8')
                        elif kind == 'bad_schema':
                            norm_dir.mkdir(parents=True, exist_ok=True)
                            write_json(norm_dir / 'conversations.json', {'schema': 99, 'sessions': []})
                        elif kind == 'unreadable_dir':
                            norm_dir.mkdir(parents=True, exist_ok=True)
                            (norm_dir / 'conversations.json').write_text('{"schema":1,"sessions":{}}', encoding='utf-8')
                            os.chmod(norm_dir, 0o000)
                        elif kind == 'symlink_dir':
                            outside = self.work / f'outside-win-dir-{uuid4()}'
                            outside.mkdir(parents=True, exist_ok=True)
                            norm_dir.symlink_to(outside)
                        elif kind == 'symlink_file':
                            norm_dir.mkdir(parents=True, exist_ok=True)
                            outside_f = self.work / f'outside-win-file-{uuid4()}.json'
                            write_json(outside_f, {'schema': 1, 'sessions': {}})
                            (norm_dir / 'conversations.json').symlink_to(outside_f)

                        # Crucial: NO unconvertible.json exists yet (pre-update window), and store_migration must NOT be imported.
                        self.assertFalse((ag / 'normalized-2' / 'unconvertible.json').exists())
                        saved_mod = sys.modules.pop('multiverse.runtime.store_migration', None)
                        had_attr = hasattr(mv_runtime, 'store_migration')
                        if had_attr:
                            delattr(mv_runtime, 'store_migration')
                        try:
                            adapter = ad_codex if harness == 'codex' else ad_pending
                            with patch('multiverse.harnesses.load', return_value=adapter):
                                if mode_case in ('stopped', 'codex_absent'):
                                    with self.assertRaises(transcripts.Unavailable) as ctx:
                                        normalization.read_normalized(self.root, ag)
                                    self.assertNotIsInstance(ctx.exception, transcripts.Retry)
                                    self.assertFalse(ctx.exception.retry)
                                    self.assertEqual(
                                        str(ctx.exception),
                                        "mv2 can't read the older transcript store in this universe, so it can't tell whether "
                                        "that store kept this conversation, and the harness has no file for it. "
                                        "`mv2 doctor` says what's wrong with the store.",
                                    )
                                elif mode_case == 'running_doubtful':
                                    with self.assertRaises(transcripts.Retry) as ctx:
                                        normalization.read_normalized(self.root, ag)
                                    self.assertTrue(ctx.exception.retry)
                                    self.assertEqual(
                                        str(ctx.exception),
                                        "The harness has no file for this conversation yet, and mv2 can't read the older "
                                        "transcript store in this universe to tell whether that store kept it. "
                                        "`mv2 doctor` says what's wrong with the store.",
                                    )
                                else:
                                    with self.assertRaises(transcripts.Retry) as ctx:
                                        normalization.read_normalized(self.root, ag)
                                    self.assertTrue(ctx.exception.retry)
                                    self.assertNotIn('older transcript store', str(ctx.exception))
                                    self.assertNotIn('mv2 doctor', str(ctx.exception))
                            self.assertNotIn('multiverse.runtime.store_migration', sys.modules)
                            self.assertFalse(hasattr(mv_runtime, 'store_migration'))
                        finally:
                            if saved_mod is not None:
                                sys.modules['multiverse.runtime.store_migration'] = saved_mod
                                if had_attr:
                                    setattr(mv_runtime, 'store_migration', saved_mod)
                    finally:
                        if kind == 'unreadable_dir' and norm_dir.exists():
                            with suppress(OSError):
                                os.chmod(norm_dir, 0o700)
                        if norm_dir.is_symlink():
                            norm_dir.unlink()
                        elif norm_dir.exists():
                            shutil.rmtree(norm_dir, ignore_errors=True)
                        shutil.rmtree(ag, ignore_errors=True)

        # Empty normalized/ directory without conversations.json is treated as absent (matching _load_v1_registry).
        ag_empty, _ = self._make_agent(harness='claude', state='stopped')
        (ag_empty / 'normalized').mkdir(parents=True, exist_ok=True)
        with patch('multiverse.harnesses.load', return_value=ad_pending):
            with self.assertRaises(transcripts.Unavailable) as ctx_empty:
                normalization.read_normalized(self.root, ag_empty)
            self.assertNotIn('older transcript store', str(ctx_empty.exception))

    def test_legacy_store_probe_pins_schema_malformed_session_entries_and_cross_harness_key(self):
        """_legacy_store_has_session treats wrong schema (with valid sessions dict) and malformed 'harness:id'->nonempty-str entries as damaged, and matches a conversation stored under another harness prefix as found."""
        ad_pending = _FakeAdapter('claude', mode='absent')
        damaged_payloads = (
            ('wrong_schema_valid_sessions', {'schema': 2, 'sessions': {}}),
            ('key_without_colon', {'schema': 1, 'sessions': {'nocolon': 'conv-1'}}),
            ('empty_value', {'schema': 1, 'sessions': {'claude:sid': ''}}),
            ('non_str_value', {'schema': 1, 'sessions': {'claude:sid': 42}}),
        )
        def _stopped_agent():
            ag, nid = self._make_agent(harness='claude', state='stopped')
            write_json(ag / 'runtime.json', {'schema': 1, 'launch_id': 'launch-1', 'state': 'stopped'})
            cdir = ag / 'launches' / 'launch-1'
            cdir.mkdir(parents=True, exist_ok=True)
            write_json(cdir / 'cleanup.json', {
                'schema': 1, 'launch_id': 'launch-1', 'state': 'complete',
                'pid': 1, 'errors': [], 'completed_at': '2026-12-13T00:00:00Z',
            })
            return ag, nid

        for label, payload in damaged_payloads:
            with self.subTest(case=label):
                ag, _ = _stopped_agent()
                (ag / 'normalized').mkdir(parents=True, exist_ok=True)
                write_json(ag / 'normalized' / 'conversations.json', payload)
                with patch('multiverse.harnesses.load', return_value=ad_pending):
                    with self.assertRaises(transcripts.Unavailable) as ctx:
                        normalization.read_normalized(self.root, ag)
                    self.assertFalse(ctx.exception.retry)
                    self.assertIn("can't read the older transcript store", str(ctx.exception))

        # Conversation stored under a different harness prefix ('other:<nid>') still resolves as 'found'.
        ag_cross, nid_cross = _stopped_agent()
        (ag_cross / 'normalized').mkdir(parents=True, exist_ok=True)
        write_json(ag_cross / 'normalized' / 'conversations.json', {
            'schema': 1, 'sessions': {f'other-harness:{nid_cross}': 'conv-legacy-1'},
        })
        with patch('multiverse.harnesses.load', return_value=ad_pending):
            with self.assertRaises(transcripts.Unavailable) as ctx_cross:
                normalization.read_normalized(self.root, ag_cross)
            self.assertFalse(ctx_cross.exception.retry)
            self.assertIn('earlier version', str(ctx_cross.exception))


if __name__ == '__main__':
    unittest.main()
