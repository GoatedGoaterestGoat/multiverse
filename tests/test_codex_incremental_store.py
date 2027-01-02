"""Offline integration tests for the Codex incremental adapter through runtime.normalized_store."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import multiverse.normalized_transcript as nt
from multiverse import harnesses
from multiverse.harnesses.codex import transcript_state, transcripts as codex_transcripts
from multiverse.harnesses.codex.normalization import calls, cells, display, messages
from multiverse.harnesses.types import (
    NormalizeIncrementalRequest, NormalizeIncrementalResult, NormalizeReadRequest, NormalizedRowRecord, NormalizedTurnMeta,
    NormalizedTurnSlice, SessionHandle,
)
from multiverse.runtime import normalization, normalized_store, normalized_sync, transcripts
from multiverse.store import read as read_json, write as write_json
from multiverse.universe import agents, mailbox
from test_codex_normalization_history import sample as usage_sample
import test_codex_transcript_reading as fixtures
from test_codex_transcript_reading import event, message
from test_multiverse import BaseTest
from test_normalized_store import stored_turn_public_ids


# Test setup clears MV2_* before a case runs. Only explicitly staged copies are eligible.
_ROLLOUT_COPIES = os.environ.get('MV2_CODEX_ROLLOUT_COPIES')


def _prompt(text: str, *, item_id: str, turn_id: str, at: str) -> dict:
    return {**message(text, id=item_id, internal_chat_message_metadata_passthrough={
        'content_item_metadata': [{'provenance': {'type': 'user'}}], 'turn_id': turn_id,
    }), 'timestamp': at}


def _echo(text: str, *, thread_id: str, turn_id: str, item_id: str, client_id: str | None = None) -> dict:
    item = {'type': 'UserMessage', 'id': item_id, 'content': [{'type': 'text', 'text': text}]}
    if client_id is not None:
        item['client_id'] = client_id
    return event('item_completed', thread_id=thread_id, turn_id=turn_id, item=item)


def _usage(native_id: str, turn_id: str, *, tick: dict, turn_total: dict, at: str) -> dict:
    return {'type': 'token_usage_record', 'timestamp': at, 'payload': {
        'thread_id': native_id, 'session_id': native_id, 'turn_id': turn_id, 'root_turn_id': turn_id,
        'response_id': f'resp_{uuid4().hex[:8]}', 'model': 'gpt-6.1-terra',
        'usage': tick, 'turn_token_usage': turn_total, 'thread_token_usage': turn_total,
    }}


class _SeedAdapter:
    name = family = 'claude'
    storage_env = ()
    default_model = None
    settings: dict = {}
    spec: dict = {}

    def __init__(self, result: NormalizeIncrementalResult):
        self._result, self._done = result, False

    def normalize_incremental(self, request, *, reader=None):
        if reader is not None:
            reader.check()
        if self._done:
            return NormalizeIncrementalResult()
        self._done = True
        return self._result


class CodexIncrementalStoreTest(BaseTest):
    segment = fixtures.CodexTranscriptReadingTest.segment
    select_rollout = fixtures.CodexTranscriptReadingTest.select_rollout

    def setUp(self):
        super().setUp()
        self.home, self.native = self.work / 'codex-home', str(uuid4())
        self.path = self.home / 'sessions/2026/12/13' / f'rollout-2026-12-13T10-00-00-{self.native}.jsonl'
        self.path.parent.mkdir(parents=True)
        codex_transcripts._indexes.clear()
        transcript_state._last_selection = None
        self.addCleanup(codex_transcripts._indexes.clear)
        self.addCleanup(setattr, transcript_state, '_last_selection', None)
        self.adapter = harnesses.load(self.root, 'codex')

    def _agent(self, *, harness: str = 'codex', native_id: str | None = None):
        agent_id, nid = str(uuid4()), native_id or self.native
        agent_dir = self.root / 'state' / 'agents' / agent_id
        agent_dir.mkdir(parents=True)
        write_json(agent_dir / 'properties.json', {
            'id': agent_id, 'name': 'worker', 'harness': harness, 'workspace': str(self.work),
            'native_session_id': nid, 'native_session_home': str(self.home),
        })
        write_json(agent_dir / 'runtime.json', {'launch_id': 'launch-1', 'state': 'running', 'status': 'idle'})
        return agent_dir, nid

    def _append(self, path, rows: list[dict]) -> None:
        existing = [json.loads(line) for line in path.read_bytes().splitlines() if line]
        start = existing[-1]['ordinal'] + 1 if existing else 0
        with path.open('ab') as handle:
            handle.write(b''.join(json.dumps(dict(r, ordinal=i), ensure_ascii=False).encode() + b'\n'
                                  for i, r in enumerate(rows, start)))

    def _switch(self, db, native_id: str, rollout_path) -> None:
        db.execute('UPDATE threads SET rollout_path = ? WHERE id = ?', (str(rollout_path), native_id))
        db.commit()
        transcript_state._last_selection = None

    def _write_fork(self, child, parent, *, physical=None):
        header = {'id': child, 'history_mode': 'paginated', 'forked_from_id': parent,
                  'history_base': {'thread_id': physical or parent, 'end_ordinal_exclusive': 26, 'end_byte_offset': 4096}}
        self.path.write_text(json.dumps(dict(type='session_meta', ordinal=26, payload=header)) + '\n')
        self._append(self.path, [event('task_started', turn_id='fork'),
                                 _prompt('child only', item_id='u1', turn_id='fork', at='2026-12-13T10:00:02Z')])

    def test_interrupted_archive_scan_does_not_prove_absence(self):
        """A sibling can disappear before the scan reaches a still-readable archived rollout."""
        directory, child = self._agent()
        path, _ = self.segment([message('retained')])
        archive = self.home / 'archived_sessions'
        archive.mkdir()
        archived = path.rename(archive / path.name)
        sibling = archive / 'disappearing-sibling'
        sibling.touch()
        session = SessionHandle(directory.name, 'codex', str(self.work), native_id=child, home=str(self.home))
        scandir, lstat = os.scandir, Path.lstat

        @contextmanager
        def ordered_scan(root):
            with scandir(root) as entries:
                yield sorted(entries, key=lambda e: e.name) if root == archive else entries

        def remove_sibling(entry):
            if entry == sibling:
                sibling.unlink()
            return lstat(entry)

        with patch.object(os, 'scandir', ordered_scan), patch.object(Path, 'lstat', remove_sibling):
            source = self.adapter.transcript_view(session).source
        self.assertTrue(archived.is_file())
        self.assertEqual((source.state, source.native_absent), ('error', False))
        self.assertEqual(self.adapter.transcript_view(session).source.state, 'supported')

    def test_archived_fallback_requires_absence_not_a_fork(self):
        """A deleted rollout can use the stored generation, but a fork refusal must never expose stale turns."""
        directory, old = self._agent()
        path, _ = self.segment([
            event('task_started', turn_id='t'),
            _prompt('original', item_id='u1', turn_id='t', at='2026-12-13T10:00:02Z'),
            event('task_complete', turn_id='t'),
        ])
        self.select_rollout(path)
        original = normalization.read_normalized(self.root, directory)
        agents.rebind_session(self.root, directory.name, old, str(uuid4()), 'clear', 'launch-1', home=str(self.home))

        def archived():
            return normalization.read_normalized(self.root, directory, generation=original.generation)

        before = path.read_bytes()
        parent = str(uuid4())
        sync = normalized_store.sync_session

        def change_before_view(*args, **kwargs):
            result = sync(*args, **kwargs)
            change()
            return result

        for change, state in [(path.unlink, 'gone'), (lambda: self._write_fork(old, parent), 'unavailable'),
                              (lambda: path.write_bytes(b'invalid header\n'), 'error')]:
            for stage in ('sync', 'view'):
                with self.subTest(state=state, stage=stage):
                    path.write_bytes(before)
                    if stage == 'sync':
                        change()
                    action = sync if stage == 'sync' else change_before_view
                    with patch.object(normalized_store, 'sync_session', side_effect=action):
                        if state == 'gone':
                            turns = archived().transcript.turns
                            self.assertEqual([e.body.parts[0].text for t in turns for e in t.entries
                                              if e.kind == 'prompt'], ['original'])
                            continue
                        with self.assertRaises(transcripts.Unavailable) as refused:
                            archived()
                        self.assertFalse(refused.exception.retry)
                        self.assertEqual(refused.exception.state, state)
                        if state == 'unavailable':
                            self.assertEqual(str(refused.exception), codex_transcripts.FORK_UNAVAILABLE)

    def test_native_fork_refuses_both_reads_without_opening_the_parent(self):
        """A native Codex fork starts at the parent's cut and must never look like a standalone child."""
        agent_dir, child = self._agent()
        parent = str(uuid4())
        parent_path = self.path.with_name(self.path.name.replace(child, parent))
        parent_path.write_bytes(b'not owned by the child')
        self._write_fork(child, parent)
        session = SessionHandle(agent_dir.name, 'codex', str(self.work), native_id=child, home=str(self.home))
        self._assert_fork_refusal(agent_dir, session)

        missing = self.path.with_stem(f'{self.path.stem}_{uuid4()}')
        db = self.select_rollout(missing)
        self.assertEqual(self.adapter.transcript_view(session).source.state, 'error')
        self._switch(db, child, self.path)
        self._write_fork(child, parent, physical=str(uuid4()))
        self.assertEqual(self.adapter.transcript_view(session).source.state, 'error')

    def test_fork_after_parent_revert_requires_matching_cuts(self):
        """A replacement rollout has a different ID from the fork parent, even on healthy storage."""
        agent_dir, child = self._agent()
        parent, physical = str(uuid4()), str(uuid4())
        parent_path = self.path.with_name(self.path.name.replace(child, f'{parent}_{physical}'))
        parent_path.write_bytes(b'not owned by the child')
        session = SessionHandle(agent_dir.name, 'codex', str(self.work), native_id=child, home=str(self.home))

        def write(*, logical=parent, base=physical, cut=21, ordinal=21, size=27391):
            header = {'id': child, 'history_mode': 'paginated', 'forked_from_id': logical,
                      'forked_from_ordinal_exclusive': cut,
                      'history_base': {'thread_id': base, 'end_ordinal_exclusive': 21, 'end_byte_offset': size}}
            self.path.write_text(json.dumps(dict(type='session_meta', ordinal=ordinal, payload=header)) + '\n')

        write()
        self._assert_fork_refusal(agent_dir, session)
        for change in ({'cut': 20}, {'cut': 21.0}, {'ordinal': 20}, {'size': 0}, {'base': child.upper()},
                       {'logical': None}, {'logical': child.upper()}, {'logical': 'invalid'}, {'base': 'invalid'}):
            with self.subTest(change=change):
                write(**change)
                self.assertEqual(self.adapter.transcript_view(session).source.state, 'error')

        write(base=physical.upper())
        cyclic = self.path.rename(self.path.with_stem(f'{self.path.stem}_{physical}'))
        self.select_rollout(cyclic)
        self.assertEqual(self.adapter.transcript_view(session).source.state, 'error')

    def _assert_fork_refusal(self, agent_dir, session):
        with patch.object(codex_transcripts, 'open_rollout', wraps=codex_transcripts.open_rollout) as opened, \
                patch.object(codex_transcripts, '_header', wraps=codex_transcripts._header) as headers:
            view = self.adapter.transcript_view(session)
            self.assertEqual((view.source.state, view.rows), ('unavailable', ()))
            self.assertFalse(view.source.retry)
            self.assertIs(view.source.native_absent, False)
            self.assertEqual(view.source.reason, "This Codex conversation is a fork of another one. mv2 can't read forks yet.")
            self.assertEqual(normalized_sync._sync_agent_once(self.root, agent_dir), 'd')
            for read in (transcripts.turns, normalization.read_normalized):
                with self.assertRaises(transcripts.Unavailable) as refused:
                    read(self.root, agent_dir)
                self.assertFalse(refused.exception.retry)
                self.assertEqual((refused.exception.state, str(refused.exception)), ('unavailable', view.source.reason))
            for call in opened.call_args_list + headers.call_args_list:
                self.assertEqual(call.args[0], self.path)
        self.assertFalse(list((agent_dir / normalized_store.STORE_DIR).glob('*/position.json')))

    def test_incremental_refusal_preserves_native_state_and_retry(self):
        """An invalid base is a stable read error, while an unwritten rollout can still appear."""
        agent_dir, child = self._agent()
        session = SessionHandle(agent_dir.name, 'codex', str(self.work), native_id=child, home=str(self.home))
        for state, retry, worker in [('unavailable', True, 'b'), ('error', False, 'e:Unavailable')]:
            if state == 'error':
                self.segment([message('orphan')], base={'thread_id': str(uuid4()), 'end_ordinal_exclusive': 4,
                                                       'end_byte_offset': 100})
                self.select_rollout(self.path)
            source = self.adapter.transcript_view(session).source
            self.assertEqual((source.state, source.retry), (state, retry))
            self.assertIs(source.native_absent, state == 'unavailable')
            with self.assertRaises(transcripts.Unavailable) as refused:
                normalization.read_normalized(self.root, agent_dir)
            error = refused.exception
            self.assertEqual((error.state, error.retry, str(error)), (state, retry, source.reason))
            self.assertEqual(normalized_sync._sync_agent_once(self.root, agent_dir), worker)

    def test_copied_codex_prompt_reuses_one_stored_row_in_its_local_turn(self):
        """A missing local turn silently falls back to storing the prompt twice."""
        directory, native = self._agent()
        self.segment([event('task_started', turn_id='local'), message('shared', id='p'),
                      event('user_message', message='shared'), event('task_complete', turn_id='local')])
        session = SessionHandle(directory.name, 'codex', str(self.work), native_id=native, home=str(self.home))
        original = self.adapter.normalize_incremental(NormalizeIncrementalRequest(session=session))
        source = replace(session, native_id=str(uuid4()))
        seed = _SeedAdapter(NormalizeIncrementalResult(rows=tuple(
            replace(row, native_id=None, turn_id='source' if row.entries else None) for row in original.rows)))
        seed.name = seed.family = 'codex'
        conv, _ = normalized_store.sync_session(self.root, directory, seed, source)
        copied, _ = normalized_store.sync_session(self.root, directory, self.adapter, session)
        self.assertEqual(copied, conv)
        prompt = original.rows[2].native_row
        log = directory / normalized_store.STORE_DIR / conv / 'log.jsonl'
        records = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([r['native_id'] for r in records if r['op'] == 'row' and r['native_row'] == prompt],
                         [source.native_id])
        self.assertEqual([(r['native_id'], r['turn_id']) for r in records
                          if r['op'] == 'alias' and r['alias_row'] == prompt], [(native, 'local')])

        self.assertEqual([(r['turn_id'], r['public_id'], r['caused_by_row']) for r in records
                          if r['op'] == 'turn' and r['native_id'] == native and r.get('public_id')],
                         [('preamble', 'preamble', original.rows[0].native_row), ('local', 'p', prompt)])

    def _stored_openers(self, agent, native):
        session = SessionHandle(agent.name, 'codex', str(self.work), native_id=native, home=str(self.home))
        normalized_store.sync_session(self.root, agent, self.adapter, session)
        stored = stored_turn_public_ids(self.root, agent, native)
        direct = []
        after = None
        while True:
            page = transcripts.turns(self.root, agent, after=after, limit=200)
            direct.extend(turn.id for turn in page.turns)
            if page.at_end:
                break
            after = page.next
        # A ref-less opener gets an agent- and generation-specific cursor in core.
        refs = [ref for ref in direct if not ref.startswith('@' + transcripts.CURSOR_PREFIX)]
        self.assertEqual(list(stored.values()), refs)
        return list(stored.values())

    def test_public_openers_survive_incremental_recording_pages(self):
        """A task ID can look valid after a file disappears even though no saved turn uses that ID."""
        pages = 0
        for version in ('0.164.0', '0.166.0', '0.167.0'):
            raw = (Path(__file__).parent / f'fixtures/codex/rollout-{version}.jsonl').read_bytes()
            owner = json.loads(raw.splitlines()[0])['payload']['id']
            for step in (1, 7, 200):
                agent, native = self._agent(native_id=str(uuid4()))
                path = self.path.with_name(f'rollout-2026-12-13T10-00-00-{native}.jsonl')
                lines = raw.replace(owner.encode(), native.encode()).splitlines(keepends=True)
                for start in range(0, len(lines), step):
                    with path.open('ab') as stream:
                        stream.writelines(lines[start:start + step])
                    refs = self._stored_openers(agent, native)
                    pages += 1
                after = None
                for i, ref in enumerate(refs):
                    page = transcripts.turns(self.root, agent, after=after, limit=1)
                    self.assertEqual([t.id for t in page.turns], [ref])
                    after = page.next
                    prior = transcripts.turns(self.root, agent, before=ref, limit=3)
                    self.assertEqual([t.id for t in prior.turns], refs[max(0, i - 3):i])
                    tip = transcripts.turns(self.root, agent, tip=ref, limit=200)
                    self.assertEqual([t.id for t in tip.turns], refs[:len(tip.turns)])
                    pages += 3
                path.unlink()
                self.assertEqual(list(stored_turn_public_ids(self.root, agent, native).values()), refs)
        self.assertEqual(pages, 652)

    @unittest.skipUnless(_ROLLOUT_COPIES, 'requires disposable rollout copies')
    def test_saved_turn_ids_on_copied_rollouts(self):
        """A recording alone misses ref-less openers and repeated task IDs after native recovery."""
        import shutil

        copies = Path(_ROLLOUT_COPIES)
        # Each numbered case contains a thread.json selection and its copied rollout files.
        cases = sorted(copies.glob('*/thread.json'))
        self.assertTrue(cases)
        for case in cases:
            with self.subTest(case=case.parent.name):
                info = json.loads(case.read_text())
                self.native = str(UUID(info['id']))
                self.home = self.work / f'copy-{case.parent.name}'
                sessions = self.home / 'sessions'
                sessions.mkdir(parents=True)
                for path in case.parent.glob('rollout-*.jsonl'):
                    shutil.copyfile(path, sessions / path.name)
                if info.get('active'):
                    self.select_rollout(sessions / Path(info['active']).name).close()
                agent, _ = self._agent()
                refs = self._stored_openers(agent, self.native)
                shutil.rmtree(self.home)
                self.assertEqual(list(stored_turn_public_ids(self.root, agent, self.native).values()), refs)

    def test_multipart_group_is_the_physical_row_in_direct_and_stored_reads(self):
        """A cursor can change between reads of the same parts without changing their group."""
        agent, nid = self._agent()
        injected = messages.message('developer', [
            {'type': 'input_text', 'text': 'policy'}, {'type': 'input_text', 'text': 'hook'},
        ], annotations=[
            ('permissions.instructions', {'type': 'harness', 'hook': False}),
            ('hooks.additional_context', {'type': 'harness', 'hook': True}),
        ])
        path, _ = self.segment([{'type': 'response_item', 'payload': injected}])
        self.select_rollout(path)
        session = SessionHandle(agent.name, 'codex', str(self.work), native_id=nid, home=str(self.home))
        view = self.adapter.transcript_view(session)
        stored, = normalization.read_normalized(self.root, agent).transcript.turns
        self.assertEqual([e.group_id for e in stored.entries], [view.row_ids[1]] * 2)
        for cursors in (('public-cursor',), ()):
            group = NormalizedTurnSlice(id='preamble', kind='preamble', row_indexes=(1,), cursors=cursors)
            direct, = self.adapter.to_normalized(NormalizeReadRequest(session=session, view=view, turns=(group,))).turns
            self.assertEqual([e.group_id for e in direct.entries], [e.group_id for e in stored.entries])
            self.assertEqual([e.cursor for e in direct.entries], [next(iter(cursors), None)] * 2)

    def test_empty_preamble_keeps_source_format_across_a_rewind(self):
        """A header can be the only evidence for a preamble before the first prompt and after a cut."""
        agent, _ = self._agent()
        path, base = self.segment([])
        db = self.select_rollout(path)

        def check(*ids):
            page = normalization.read_normalized(self.root, agent).transcript
            self.assertEqual([(t.id, t.source_format) for t in page.turns],
                             [(key, 'codex-jsonl') for key in ('preamble', *ids)])
            self.assertFalse(page.turns[0].entries)

        check()
        self._append(path, [event('task_started', turn_id='t'),
                            _prompt('go', item_id='u', turn_id='t', at='2026-12-13T10:00:02Z')])
        check('u')
        replacement, _ = self.segment([], rollout=str(uuid4()), base=base)
        self._switch(db, self.native, replacement)
        check()
        reset, _ = self.segment([], rollout=str(uuid4()))
        self._switch(db, self.native, reset)
        check()

    def test_setup_after_compaction_stays_in_the_preamble_after_cleanup(self):
        """Only a read without the rollout exposes a setup instruction stored as a prompt of its own."""
        agent, _ = self._agent()
        path, _ = self.segment([
            {'type': 'response_item', 'payload': {'type': 'compaction', 'id': 'c', 'encrypted_content': 'opaque'}},
            {'type': 'turn_context', 'payload': {'turn_id': 'auto-compact-1', 'cwd': '/setup'}},
            message('setup instructions', role='developer', id='setup'),
            event('task_started', turn_id='t'),
            _prompt('go', item_id='t', turn_id='t', at='2026-12-13T10:00:01Z'),
        ])
        original = normalization.native.adapter_hook
        with patch.object(normalization.native, 'adapter_hook',
                          lambda a, name: None if name == 'normalize_incremental' else original(a, name)):
            direct = normalization.read_normalized(self.root, agent).transcript.turns
        self.assertEqual([t.kind for t in direct], ['preamble', 'prompt'])
        self.assertEqual(direct[0].entries[-1].working_dir, '/setup')
        self.assertEqual(normalization.read_normalized(self.root, agent).transcript.turns, direct)
        self._assert_after_cleanup(agent, path, direct)

    def test_auto_compact_context_after_task_start_keeps_prompt_effort(self):
        """Ignoring every auto-compact context silently drops the next prompt's recorded effort."""
        agent, _ = self._agent()
        path, _ = self.segment([
            event('task_started', turn_id='a'),
            _prompt('first', item_id='a', turn_id='a', at='2026-12-13T10:00:01Z'),
            event('task_complete', turn_id='a'),
            event('task_started', turn_id='b'),
            {'type': 'turn_context', 'payload': {'turn_id': 'auto-compact-2', 'model': 'gpt-6-luna', 'effort': 'high'}},
            _prompt('next', item_id='b', turn_id='b', at='2026-12-13T10:00:02Z'),
        ])
        original = normalization.native.adapter_hook
        with patch.object(normalization.native, 'adapter_hook',
                          lambda a, name: None if name == 'normalize_incremental' else original(a, name)):
            direct = normalization.read_normalized(self.root, agent).transcript.turns
        warm = normalization.read_normalized(self.root, agent).transcript.turns
        gone = self._after_cleanup(agent, path)
        for turns in (direct, warm, gone):
            self.assertEqual([t.effort for t in turns], [None, None, 'high'])

    def _after_cleanup(self, agent, path):
        write_json(agent / 'runtime.json', {'launch_id': 'launch-1', 'state': 'stopped', 'status': 'idle'})
        write_json(agent / 'launches/launch-1/cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete', 'errors': [],
            'completed_at': '2026-12-13T10:02:00Z', 'pid': 1})
        path.unlink()
        return normalization.read_normalized(self.root, agent).transcript.turns

    def _assert_after_cleanup(self, agent, path, direct):
        gone = self._after_cleanup(agent, path)

        def without_cursors(turns):
            return [replace(t, entries=tuple(replace(e, cursor=None) for e in t.entries)) for t in turns]

        self.assertEqual(without_cursors(gone), without_cursors(direct))

    def test_setup_before_each_prompt_keeps_its_public_turn_after_cleanup(self):
        """A native task can own the settings of setup that belongs to the preceding public turn."""
        agent, _ = self._agent()

        def setup(task):
            return [event('task_started', turn_id=task),
                    {'type': 'turn_context', 'payload': {'turn_id': task, 'model': task, 'cwd': '/' + task}},
                    message('instructions', role='developer', id='setup-' + task)]

        def finish(task):
            return [_prompt('go', item_id=task, turn_id=task, at='2026-12-13T10:00:01Z'),
                    event('task_complete', turn_id=task)]

        def read():
            return normalization.read_normalized(self.root, agent).transcript.turns

        path, _ = self.segment(setup('a'))
        self.assertEqual(len(read()), 1)
        _, cut = self.segment(setup('a') + finish('a'))
        branch, _ = self.segment(setup('b'), base=cut, rollout=str(uuid4()))
        self.select_rollout(branch)
        self.assertEqual(len(read()), 2)
        self._append(branch, finish('b') + setup('c') + [
            {'type': 'world_state', 'payload': {}},
            event('thread_settings_applied', turn_id='c'),
            message('policy', role='system', id='system'),
            {'type': 'response_item', 'payload': {'type': 'additional_tools', 'id': 'tools', 'tools': []}},
            event('turn_aborted', turn_id='c')])
        original = normalization.native.adapter_hook
        with patch.object(normalization.native, 'adapter_hook',
                          lambda a, name: None if name == 'normalize_incremental' else original(a, name)):
            direct = read()
        self.assertEqual([[e.ref for e in t.entries] for t in direct],
                         [['setup-a'], ['a', 'setup-b'], ['b', 'setup-c', 'system', 'tools']])
        self.assertEqual([t.entries[-1].working_dir for t in direct], ['/a', '/b', '/c'])
        self.assertEqual(read(), direct)
        branch.unlink()
        self._assert_after_cleanup(agent, path, direct)

    def test_promptless_subagent_keeps_setup_order_across_task_starts(self):
        """Another task start must not pull its instructions ahead of unmarked input or a reply."""
        agent, _ = self._agent()
        header = {'type': 'session_meta', 'payload': {
            'id': self.native, 'history_mode': 'paginated', 'source': {'subagent': 'review'}}}
        rows = [header, event('task_started', turn_id='review'),
                message('instructions', role='developer', id='setup'),
                message('<environment_context>workspace</environment_context>', id='unmarked'),
                message('review complete', role='assistant', id='reply'),
                event('task_complete', turn_id='review')]
        self.path.write_text(''.join(json.dumps(dict(row, ordinal=i)) + '\n' for i, row in enumerate(rows)))
        normalization.read_normalized(self.root, agent)
        self._append(self.path, [event('task_started', turn_id='more'),
                                 message('more instructions', role='developer', id='later'),
                                 event('task_complete', turn_id='more')])
        opening, = normalization.read_normalized(self.root, agent).transcript.turns
        refs = ['setup', 'unmarked', 'reply', 'later']
        self.assertEqual((opening.kind, [e.ref for e in opening.entries]), ('preamble', refs))
        gone = self._after_cleanup(agent, self.path)
        self.assertEqual([e.ref for turn in gone for e in turn.entries], refs)
        self.assertEqual([e.ref for e in gone[0].entries], ['setup'])
        # Until a stored entry can move at a later echo, these turns still lack a prompt.
        self.assertEqual([turn.kind for turn in gone[1:]], ['prompt', 'prompt'])
        self.assertFalse(any(e.kind == 'prompt' for turn in gone for e in turn.entries))

    def test_setup_cannot_jump_an_unmarked_input_in_a_later_segment(self):
        """Moving the first and third setup entries together would permute the stored history."""
        agent, _ = self._agent()
        path, cut = self.segment([event('task_started', turn_id='a'),
                                  _prompt('first', item_id='a', turn_id='a', at='2026-12-13T10:00:01Z'),
                                  event('task_complete', turn_id='a')])
        branch, _ = self.segment([event('task_started', turn_id='b'),
                                  message('setup', role='developer', id='first'),
                                  message('unmarked', id='middle')], base=cut, rollout=str(uuid4()))
        self.select_rollout(branch)
        normalization.read_normalized(self.root, agent)
        self._append(branch, [message('more setup', role='developer', id='last'),
                              _prompt('next', item_id='b', turn_id='b', at='2026-12-13T10:00:02Z'),
                              event('task_complete', turn_id='b'),
                              # The public prompt resets the fence for the next task's leading setup.
                              event('task_started', turn_id='c'),
                              message('new setup', role='developer', id='fresh')])
        current = normalization.read_normalized(self.root, agent).transcript.turns
        self.assertEqual([[e.ref for e in t.entries] for t in current],
                         [[], ['a', 'first', 'middle', 'last'], ['b', 'fresh']])
        branch.unlink()
        self.assertEqual([[e.ref for e in t.entries] for t in self._after_cleanup(agent, path)],
                         [[], ['a', 'first'], ['middle', 'last', 'b', 'fresh']])

    def test_quoted_setup_confirmed_by_late_echo_remains_the_prompt(self):
        """A person can quote setup text before the echo identifies it as the prompt."""
        agent, _ = self._agent()
        text = '<environment_context>quoted by a person</environment_context>'
        path, _ = self.segment([event('task_started', turn_id='a'), message(text, id='a')])
        first, = normalization.read_normalized(self.root, agent).transcript.turns
        self.assertEqual([entry.kind for entry in first.entries], ['session_context'])
        self._append(path, [event('user_message', message=text), event('task_complete', turn_id='a')])
        turns = normalization.read_normalized(self.root, agent).transcript.turns
        self.assertEqual([[e.kind for e in t.entries] for t in turns], [[], ['prompt']])
        self._assert_after_cleanup(agent, path, turns)

    def test_instructions_after_start_keep_preamble_provenance(self):
        """A task can start before its instructions without owning the public preamble."""
        agent_dir, _ = self._agent()
        path, _ = self.segment([
            {**event('task_started', turn_id='t'), 'timestamp': '2026-12-13T10:00:01Z'},
            message('session instructions', role='developer'),
            {'type': 'turn_context', 'payload': {'turn_id': 't', 'model': 'gpt-6-luna', 'effort': 'high'}},
        ])
        self.select_rollout(path)
        first, = normalization.read_normalized(self.root, agent_dir).transcript.turns
        self.assertEqual((first.id, first.kind, first.source, first.source_harness, first.source_format),
                         ('preamble', 'preamble', 'harness', 'codex', 'codex-jsonl'))
        self._append(path, [
            _prompt('go', item_id='u1', turn_id='t', at='2026-12-13T10:00:02Z'),
            event('task_complete', turn_id='t'),
        ])
        preamble, prompt = normalization.read_normalized(self.root, agent_dir).transcript.turns
        self.assertEqual((preamble.source, preamble.model, preamble.effort, preamble.started_at, preamble.end_state),
                         ('harness', None, None, None, None))
        self.assertEqual((prompt.source, prompt.model, prompt.effort, prompt.started_at, prompt.end_state),
                         ('person', 'gpt-6-luna', 'high', '2026-12-13T10:00:01Z', 'finished'))

    def test_written_turns_survive_archiving_and_deletion(self):
        """An expanded command becomes a prompt, and the peer message starts a second turn that keeps the steer."""
        agent, source = self._agent(harness='claude')
        start, split, end = (f'2026-12-13T10:00:0{i}Z' for i in range(3))
        usage = nt.TokenUsage(input_tokens=12, output_tokens=3, total_tokens=15)
        seed = NormalizeIncrementalResult(
            turns=(NormalizedTurnMeta(id='source', kind='command', source='person', source_harness='claude',
                                      started_at=start, ended_at=end, end_state='finished',
                                      model='claude-opus-4-6', effort='high', usage=usage),),
            rows=(NormalizedRowRecord(native_row='original', turn_id='source', entries=(
                nt.Entry(ref='first', role='user', at=start, body=nt.UserCommand(
                    name='/review', expansion='Review this diff', model_saw=True)),
                nt.Entry(ref='peer', role='harness', at=split, body=nt.AgentMessage(
                    sender='/root/peer', started_turn=True, content=(nt.TextPart(text='two'),))),
                nt.Entry(ref='steer', role='user', at=end, body=nt.Prompt(parts=(nt.TextPart(text='three'),))),
            )),),
        )

        def read(**bounds):
            return normalization.read_normalized(self.root, agent, **bounds)

        with patch('multiverse.harnesses.load', return_value=_SeedAdapter(seed)):
            original = read().transcript
        written = normalization.write_normalized(
            self.root, self.adapter, original, cwd=str(self.work), model='gpt-6.1-terra',
            home=str(self.home), settings={}, environment={'CODEX_HOME': str(self.home)}, now=start)
        normalized_store.record_written_session(
            agent, source_harness='claude', source_native_id=source, target_harness='codex', write_result=written)
        props = read_json(agent / 'properties.json')
        write_json(agent / 'properties.json', {**props, 'harness': 'codex', 'native_session_id': written.native_id})
        write_json(agent / 'runtime.json', {'launch_id': 'launch-1', 'state': 'stopped', 'status': 'idle'})
        write_json(agent / 'launches/launch-1/cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete', 'errors': [], 'completed_at': end, 'pid': 1})
        with self.assertRaises(transcripts.Unavailable) as unread_err:
            read()  # The writer's links alone cannot prove that the file ever existed (stopped launch -> non-retryable).
        self.assertFalse(unread_err.exception.retry)

        (file,) = written.files
        path = self.home / file.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(file.content)
        native = transcripts.turns(self.root, agent).turns
        ids = [t.id for t in native]
        self.assertEqual([t.kind for t in native], ['preamble', 'prompt', 'prompt'])
        self.assertEqual([(link.turn_ref, link.turn_kind) for link in written.written.rows],
                         [(t.id, t.kind) for t in native for _ in range(t.rows)])
        first = read().transcript.turns
        cursor = read(limit=2).next
        self.assertEqual([t.id for t in first], ids)
        self.assertEqual([(t.started_at, t.usage) for t in first[1:]], [(start, None), (split, usage)])
        self.assertEqual([(t.end_state, t.ended_at) for t in first[1:]], [('finished', None), ('finished', end)])
        self.assertTrue(all(t.model == 'claude-opus-4-6' and t.effort == 'high'
                            and t.source_harness == 'claude' for t in first[1:]))
        for stage in ('present', 'archived', 'gone'):
            with self.subTest(stage=stage):
                if stage == 'archived':
                    archive = self.home / 'archived_sessions'
                    archive.mkdir()
                    path = path.rename(archive / path.name)
                elif stage == 'gone':
                    path.unlink()
                turns = read().transcript.turns
                self.assertEqual([t.kind for t in turns], [t.kind for t in native])
                self.assertEqual([[e.ref for e in t.entries] for t in turns], [[], ['first'], ['peer', 'steer']])
                for after in (cursor, ids[1]):
                    self.assertEqual([t.id for t in read(after=after).transcript.turns], ids[2:])
                self.assertEqual([t.id for t in read(before=ids[2]).transcript.turns], ids[:2])
                with self.assertRaises(ValueError):
                    read(after='source')
                for actual, expected in zip(turns, first, strict=True):
                    with self.subTest(turn=expected.id):
                        self.assertEqual(replace(actual, entries=()), replace(expected, entries=()))

    def test_written_session_appends_without_round_trip_and_rewinds_into_prefix(self):
        """Appending to a written Codex rollout preserves foreign turns without round-trip, joins an open written turn, and rewinds into the written prefix."""
        src_id, pdf = str(uuid4()), b'%PDF-1.4\nfixture\n'
        agent_dir, _ = self._agent(harness='claude', native_id=src_id)
        seed = NormalizeIncrementalResult(
            cwd=str(self.work),
            turns=(
                NormalizedTurnMeta(id='t0', kind='prompt', source='person', source_harness='claude',
                                   started_at='2026-12-13T09:00:00Z', ended_at='2026-12-13T09:00:05Z',
                                   end_state='finished', model='claude-opus-4-6',
                                   usage=nt.TokenUsage(input_tokens=80, output_tokens=19, total_tokens=99)),
                NormalizedTurnMeta(id='t1', kind='prompt', source='person', source_harness='claude',
                                   started_at='2026-12-13T09:01:00Z'),
            ),
            rows=(
                NormalizedRowRecord(native_row='c0', turn_id='t0', entries=(nt.Entry(
                    body=nt.Prompt(parts=(nt.TextPart(text='read pdf'),
                                          nt.FilePart(mime_type='application/pdf', data=pdf, path='/a.pdf'))),
                    role='user', ref='c0'),)),
                NormalizedRowRecord(native_row='c1', turn_id='t0', entries=(
                    nt.Entry(body=nt.Text(parts=(nt.TextPart(text='claude-0'),)), role='assistant', ref='c1'),)),
                NormalizedRowRecord(native_row='c2', turn_id='t1', entries=(
                    nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='open-1'),)), role='user', ref='c2'),)),
            ),
            state={'cursor': 'c2'},
        )
        with patch('multiverse.harnesses.load', return_value=_SeedAdapter(seed)):
            src_page = normalization.read_normalized(self.root, agent_dir)
        write_res = normalization.write_normalized(
            self.root, self.adapter, src_page.transcript, cwd=str(self.work), model='gpt-6.1-terra',
            home=str(self.home), settings={}, environment={'CODEX_HOME': str(self.home)}, now='2026-12-13T10:00:00Z',
        )
        written_id, (written_file,) = write_res.native_id, write_res.files
        lines = written_file.content.splitlines(keepends=True)
        rows = [json.loads(line) for line in lines]
        self.assertEqual(write_res.written.through, f'{written_id}:{len(rows) - 1}')
        self.assertTrue(all(link.native_row.startswith(f'{written_id}:') for link in write_res.written.rows))
        anchors = [r['payload']['id'] for r in rows if r['type'] == 'response_item' and r['payload'].get('role') == 'user']
        self.native, self.path = written_id, self.home / written_file.path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(written_file.content)
        db = self.select_rollout(self.path)
        normalized_store.record_written_session(
            agent_dir, source_harness='claude', source_native_id=src_id, target_harness='codex', write_result=write_res,
        )
        props = read_json(agent_dir / 'properties.json')
        write_json(agent_dir / 'properties.json', {**props, 'harness': 'codex', 'native_session_id': written_id})

        with patch.object(codex_transcripts, 'bodies', side_effect=AssertionError('Re-read written prefix')):
            moved = normalization.read_normalized(self.root, agent_dir)
        self.assertEqual([t.id for t in moved.transcript.turns], ['preamble', *anchors])
        self.assertEqual((moved.transcript.turns[0].kind, moved.transcript.turns[0].source,
                          moved.transcript.turns[0].source_harness, moved.transcript.turns[0].entries),
                         ('preamble', 'harness', 'codex', ()))
        self.assertEqual((moved.transcript.turns[1].source_harness, moved.transcript.turns[1].model,
                          moved.transcript.turns[1].usage.total_tokens,
                          moved.transcript.turns[1].entries[0].body.parts[1].data), ('claude', 'claude-opus-4-6', 99, pdf))

        open_tid = [r['payload']['turn_id'] for r in rows if r['payload'].get('type') == 'task_started'][-1]
        self._append(self.path, [
            message('finished-open-1', role='assistant', id='a-open'),
            _usage(written_id, open_tid, tick=usage_sample(8), turn_total=usage_sample(8), at='2026-12-13T10:02:01Z'),
            event('task_complete', turn_id=open_tid, last_agent_message='finished-open-1'),
            event('task_started', turn_id='codex-t2'),
            {'type': 'turn_context', 'payload': {'turn_id': 'codex-t2', 'cwd': str(self.work), 'model': 'gpt-6-luna', 'effort': 'medium'}},
            _prompt('new on codex', item_id='u2', turn_id='codex-t2', at='2026-12-13T10:03:01Z'),
            _echo('new on codex', thread_id=written_id, turn_id='codex-t2', item_id='e2'),
            message('codex-2', role='assistant', id='a2'), event('task_complete', turn_id='codex-t2'),
        ])
        appended = normalization.read_normalized(self.root, agent_dir)
        self.assertEqual([t.id for t in appended.transcript.turns], ['preamble', *anchors, 'u2'])
        self.assertEqual([e.body.parts[0].text for e in appended.transcript.turns[2].entries], ['open-1', 'finished-open-1'])
        self.assertEqual((appended.transcript.turns[2].end_state, appended.transcript.turns[2].usage.total_tokens,
                          appended.transcript.turns[3].source_harness), ('finished', 9, 'codex'))

        cut_ord = next(i for i, r in enumerate(rows) if r['payload'].get('type') == 'task_complete') + 1
        rew_path, _ = self.segment([
            event('task_started', turn_id='codex-rew'),
            _prompt('rewound branch', item_id='ur', turn_id='codex-rew', at='2026-12-13T10:04:00Z'),
            _echo('rewound branch', thread_id=written_id, turn_id='codex-rew', item_id='er'),
            event('task_complete', turn_id='codex-rew'),
        ], base={'thread_id': written_id, 'end_ordinal_exclusive': cut_ord,
                 'end_byte_offset': sum(len(line) for line in lines[:cut_ord])}, rollout=str(uuid4()))
        self._switch(db, written_id, rew_path)
        rewound = normalization.read_normalized(self.root, agent_dir)
        self.assertEqual([t.id for t in rewound.transcript.turns], ['preamble', anchors[0], 'ur'])
        self.assertEqual((rewound.transcript.turns[1].entries[0].body.parts[1].data,
                          rewound.transcript.turns[2].entries[0].body.parts[0].text), (pdf, 'rewound branch'))

        reset_path, _ = self.segment([
            event('task_started', turn_id='fresh'),
            _prompt('after reset', item_id='uf', turn_id='fresh', at='2026-12-13T10:05:00Z'),
            _echo('after reset', thread_id=written_id, turn_id='fresh', item_id='ef'),
        ], base={'thread_id': written_id, 'end_ordinal_exclusive': 1, 'end_byte_offset': len(lines[0])}, rollout=str(uuid4()))
        self._switch(db, written_id, reset_path)
        reset_turns = normalization.read_normalized(self.root, agent_dir).transcript.turns
        self.assertEqual([t.id for t in reset_turns], ['preamble', 'uf'])
        self.assertEqual((reset_turns[0].entries, reset_turns[1].entries[0].body.parts[0].text), ((), 'after reset'))

    def test_exec_notification_does_not_answer_an_aborted_call(self):
        """A progress notification can be the only output when the user interrupts a script."""
        agent_dir, nid = self._agent()
        call = cells.exec_call('c', 'notify("progress")')
        path, _ = self.segment([
            event('task_started', turn_id='t'),
            _prompt('go', item_id='u', turn_id='t', at='2026-12-13T10:00:02Z'),
            _echo('go', thread_id=nid, turn_id='t', item_id='echo'),
            {'type': 'response_item', 'payload': call},
            {'type': 'response_item', 'payload': dict(calls.tool_output(call, 'progress'), name='exec')},
            event('turn_aborted', turn_id='t'),
        ])
        self.select_rollout(path)
        turn = normalization.read_normalized(self.root, agent_dir).transcript.turns[-1]
        self.assertEqual([e.kind for e in turn.entries], ['prompt', 'tool_call', 'tool_result'])
        self.assertTrue(turn.entries[1].body.unanswered)
        self.assertEqual(turn.entries[2].body.content[0].text, 'progress')

    def test_result_in_later_turn_answers_only_on_the_branch_with_that_result(self):
        """Paging past a call leaves its answer active, but a tip before the answer cuts it off."""
        agent_dir, nid = self._agent()
        call = calls.tool_call('list_agent_models', {}, 'call')
        path, _ = self.segment([
            event('task_started', turn_id='a'),
            _prompt('first', item_id='u1', turn_id='a', at='2026-12-13T10:00:02Z'),
            _echo('first', thread_id=nid, turn_id='a', item_id='e1'),
            {'type': 'response_item', 'payload': call},
            message('waiting', role='assistant', id='a1'), event('task_complete', turn_id='a'),
            event('task_started', turn_id='b'),
            _prompt('next', item_id='u2', turn_id='b', at='2026-12-13T10:01:02Z'),
            _echo('next', thread_id=nid, turn_id='b', item_id='e2'),
            {'type': 'response_item', 'payload': calls.tool_output(call, 'ok')},
            event('task_complete', turn_id='b'),
        ])
        self.select_rollout(path)

        def read(**kwargs):
            return normalization.read_normalized(self.root, agent_dir, **kwargs).transcript.turns

        _, first, second = read()
        self.assertEqual([e.kind for e in first.entries], ['prompt', 'tool_call', 'text'])
        self.assertEqual([e.kind for e in second.entries], ['prompt', 'tool_result'])
        self.assertFalse(first.entries[1].body.unanswered)
        self.assertFalse(read(before='u2')[-1].entries[1].body.unanswered)
        self.assertTrue(read(tip='a1')[-1].entries[1].body.unanswered)

    def test_rewind_tips_keep_only_their_own_result_after_cold_and_warm_sync(self):
        """A fork in the rollout files can leave several answers to one retained call, one per tip."""
        agent, _ = self._agent()
        call = calls.tool_call('list_agent_models', {}, 'call')
        prefix = [
            event('task_started', turn_id='t'),
            _prompt('question', item_id='u', turn_id='t', at='2026-12-13T10:00:01Z'),
            {'type': 'response_item', 'payload': call},
        ]

        def answer(text):
            return [{'type': 'response_item', 'payload': calls.tool_output(call, text)},
                    message(text, role='assistant', id=text), event('task_complete', turn_id='t')]

        path, base = self.segment(prefix)
        self._append(path, answer('old'))
        branch, _ = self.segment(answer('replacement'), rollout=str(uuid4()), base=base)
        db = self.select_rollout(branch)
        original = normalization.native.adapter_hook

        def direct(adapter, name):
            return None if name == 'normalize_incremental' else original(adapter, name)

        def check(tip, expected):
            with self.subTest(tip=tip, expected=expected):
                stored = normalization.read_normalized(self.root, agent, tip=tip).transcript
                with patch.object(normalization.native, 'adapter_hook', direct):
                    one_shot = normalization.read_normalized(self.root, agent, tip=tip).transcript
                turn = stored.turns[-1]
                self.assertEqual([e.body for e in turn.entries], [e.body for e in one_shot.turns[-1].entries])
                self.assertEqual([e.kind for e in turn.entries], ['prompt', 'tool_call', 'tool_result', 'text'])
                self.assertFalse(turn.entries[1].body.unanswered)
                self.assertEqual(turn.entries[2].body.content[0].text, expected)

        check(None, 'replacement')
        check('old', 'old')
        second, _ = self.segment(answer('newest'), rollout=str(uuid4()), base=base)
        second = second.rename(second.with_name(second.name.replace('10-00-00', '10-01-00')))
        self._switch(db, self.native, second)
        check(None, 'newest')
        check('replacement', 'replacement')
        check('old', 'old')
        check(None, 'newest')

    def test_discarded_sibling_does_not_become_the_history_after_cleanup(self):
        """SQLite can select a branch before the final physical file and change it without adding a row."""
        agent, _ = self._agent()
        _, base = self.segment([])
        a, b = sorted((str(uuid4()), str(uuid4())))

        def branch(name, key):
            return self.segment([event('task_started', turn_id=name),
                                 _prompt(name, item_id=name, turn_id=name, at='2026-12-13T10:00:01Z'),
                                 event('task_complete', turn_id=name)], rollout=key, base=base)[0]

        first, last = branch('selected', a), branch('discarded', b)
        db = self.select_rollout(first)

        def read():
            return [t.id for t in normalization.read_normalized(self.root, agent).transcript.turns if t.entries]

        self.assertEqual(read(), ['selected'])
        self._switch(db, self.native, last)
        self.assertEqual(read(), ['discarded'])
        self._switch(db, self.native, first)
        self.assertEqual(read(), ['selected'])
        write_json(agent / 'runtime.json', {'launch_id': 'launch-1', 'state': 'stopped', 'status': 'idle'})
        write_json(agent / 'launches/launch-1/cleanup.json', {
            'schema': 1, 'launch_id': 'launch-1', 'state': 'complete', 'errors': [],
            'completed_at': '2026-12-13T10:02:00Z', 'pid': 1})
        for path in (first, last, self.path):
            path.unlink()
        self.assertEqual(read(), ['selected'])

    def test_delayed_turns_usage_mid_turn_rewind_and_idempotent_catch_up(self):
        """Delayed prompts, held-back scripts, late cross-turn usage, mid-turn rewinds and idempotent catch-up stay consistent with view-backed turn anchors."""
        agent_dir, nid = self._agent()
        cwd, session = str(self.work), SessionHandle(agent_dir.name, 'codex', str(self.work), native_id=nid, home=str(self.home))
        path, _ = self.segment([
            {**event('task_started', turn_id='t1'), 'timestamp': '2026-12-13T10:00:01Z'},
            {'type': 'turn_context', 'payload': {'turn_id': 't1', 'cwd': cwd, 'model': 'gpt-6.1-terra', 'effort': 'low'}},
        ])
        db = self.select_rollout(path)
        conv_id, changed = normalized_store.sync_session(self.root, agent_dir, self.adapter, session)
        self.assertTrue(changed)
        self.assertEqual(self.adapter.transcript_view(session).row_ids, (f'{nid}:0', f'{nid}:1', f'{nid}:2'))

        script_call, script_out = cells.one_call(
            calls.tool_call('exec_command', {'cmd': 'printf hi'}, 'c-sh'),
            {'output': 'hi', 'exit_code': 0, 'wall_time_seconds': 0.1}, wall_time_ms=50,
        )
        parallel, t2_call = calls.tool_call('list_agent_models', {}, 'c-par'), calls.tool_call('list_agent_models', {}, 'c-t2')
        self._append(path, [
            _prompt('go', item_id='u1', turn_id='t1', at='2026-12-13T10:00:02Z'),
            _echo('go', thread_id=nid, turn_id='t1', item_id='e1', client_id='wire-1'),
            {'type': 'response_item', 'payload': script_call},
            event('item_completed', thread_id=nid, turn_id='t1',
                  item=display.command('cmd-1', ['printf', 'hi'], cwd=cwd, output='hi', exit_code=0)),
            {'type': 'response_item', 'payload': parallel},
        ])
        deliveries = {'m1': {'attempts': [{'native_session_id': nid, 'mode': 'follow-up', 'native_message_id': 'wire-1'}]}}
        with patch.object(mailbox, 'delivery_observation_snapshot', return_value=deliveries):
            preamble0, t1 = normalization.read_normalized(self.root, agent_dir).transcript.turns
        self.assertEqual((preamble0.id, preamble0.kind, preamble0.source, preamble0.source_harness, preamble0.entries),
                         ('preamble', 'preamble', 'harness', 'codex', ()))
        self.assertEqual((t1.id, t1.source, t1.model, t1.effort, t1.started_at, t1.end_state),
                         ('u1', 'mv2', 'gpt-6.1-terra', 'low', '2026-12-13T10:00:01Z', None))
        self.assertEqual(([e.kind for e in t1.entries], t1.entries[1].body.unanswered), (['prompt', 'tool_call'], True))

        self._append(path, [
            {'type': 'response_item', 'payload': script_out},
            {'type': 'response_item', 'payload': calls.tool_output(parallel, '{}')},
            message('done-1', role='assistant', id='a1'),
            _usage(nid, 't1', tick=usage_sample(10), turn_total=usage_sample(10), at='2026-12-13T10:00:05Z'),
            {**event('task_complete', turn_id='t1'), 'timestamp': '2026-12-13T10:00:06Z'},
            event('task_started', turn_id='t2'),
            {'type': 'turn_context', 'payload': {'turn_id': 't2', 'cwd': cwd, 'model': 'gpt-6-luna', 'effort': 'medium'}},
            _prompt('next', item_id='u2', turn_id='t2', at='2026-12-13T10:01:01Z'),
            _echo('next', thread_id=nid, turn_id='t2', item_id='e2'),
            _usage(nid, 't1', tick=usage_sample(5), turn_total=usage_sample(15, output_tokens=2, total_tokens=17), at='2026-12-13T10:01:02Z'),
            {'type': 'response_item', 'payload': t2_call},
        ])
        cut_end_ord, cut_end_bytes = len(path.read_bytes().splitlines()), path.stat().st_size
        self._append(path, [
            {'type': 'response_item', 'payload': calls.tool_output(t2_call, '{"v":1}')},
            message('done-2', role='assistant', id='a2'), event('task_complete', turn_id='t2'),
        ])
        with patch.object(mailbox, 'delivery_observation_snapshot', return_value=deliveries):
            done = normalization.read_normalized(self.root, agent_dir)
            earlier = normalization.read_normalized(self.root, agent_dir, tip='a1')
        _, earlier_turn = earlier.transcript.turns
        self.assertEqual((earlier_turn.id, earlier_turn.usage.input_tokens), ('u1', 10))
        _, t1_done, t2_done = done.transcript.turns
        self.assertEqual((t1_done.id, t2_done.id), ('u1', 'u2'))
        self.assertEqual([getattr(e.body, 'tool', e.kind) for e in t1_done.entries],
                         ['prompt', 'run_script', 'other_tool', 'run_script', 'other_tool', 'text'])
        self.assertEqual((t1_done.entries[2].body.unanswered, t1_done.entries[3].body.detail.actions[0].call.tool,
                          t1_done.started_at, t1_done.ended_at, t1_done.end_state, t1_done.usage.total_tokens),
                         (False, 'shell', '2026-12-13T10:00:01Z', '2026-12-13T10:00:06Z', 'finished', 17))
        self.assertEqual((len(t1_done.native.to_json()['usage_records']), t2_done.usage, t2_done.entries[1].body.unanswered),
                         (2, None, False))

        codex_transcripts._indexes.clear()
        with patch.object(mailbox, 'delivery_observation_snapshot', return_value=deliveries), \
                patch.object(codex_transcripts, 'bodies', side_effect=AssertionError('Re-read completed rows')):
            self.assertEqual(normalized_store.sync_session(self.root, agent_dir, self.adapter, session), (conv_id, False))
            self.assertEqual(normalization.read_normalized(self.root, agent_dir).transcript, done.transcript)

        r1_path, _ = self.segment([], base={'thread_id': nid, 'end_ordinal_exclusive': cut_end_ord,
                                            'end_byte_offset': cut_end_bytes}, rollout=str(uuid4()))
        self._switch(db, nid, r1_path)
        with patch.object(mailbox, 'delivery_observation_snapshot', return_value=deliveries):
            _, _, t2_rew = normalization.read_normalized(self.root, agent_dir).transcript.turns
        self.assertEqual((t2_rew.id, [e.kind for e in t2_rew.entries], t2_rew.entries[1].body.unanswered, t2_rew.end_state),
                         ('u2', ['prompt', 'tool_call'], True, None))


if __name__ == '__main__':
    unittest.main()
