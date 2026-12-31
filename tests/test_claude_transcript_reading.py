"""Reading a Claude session's transcript: labels, history, positions and copies (harnesses/claude/transcripts.py)."""
import hashlib
import json
import os
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from multiverse import harnesses
from multiverse.harnesses import claude
from multiverse.harnesses.claude import NO_STORAGE, transcripts as t
from multiverse.harnesses.types import SessionHandle, TranscriptRowsChanged
from multiverse.plugins import events
from multiverse.runtime import prompt_events, transcripts as core
from multiverse.store import read, write
from multiverse.tools import runtime_update
from multiverse.universe import agents
from test_multiverse import BaseTest


class ClaudeTranscriptReadingTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.storage = self.work / 'claude-config'
        self.environment = {'CLAUDE_CONFIG_DIR': str(self.storage)}
        self.native = str(uuid4())
        self.project = self.storage / 'projects' / t.project_key(os.path.realpath(self.work))
        self.project.mkdir(parents=True)
        self.path = self.project / f'{self.native}.jsonl'
        t._transcripts.clear()
        t._usage.clear()
        self.addCleanup(t._transcripts.clear)
        self.addCleanup(t._usage.clear)

    def adapter(self):
        return harnesses.load(self.root, 'claude')

    def session(self):
        agent = self.work / 'agent'
        agent.mkdir(exist_ok=True)
        return SessionHandle(str(uuid4()), 'claude', str(self.work), native_id=self.native, home=str(self.storage),
                             session_file=str(agent / 'session.jsonl'))

    def write(self, rows, path=None):
        self.store(''.join(json.dumps(row) + '\n' for row in rows).encode(), path or self.path)

    def store(self, data, path):
        """Write a transcript so that it is later than the one it replaces. A file system's clock can tick as slowly as
        every 4 ms (Linux before 6.13), and a rewrite of the same size within a tick would look unchanged."""
        before = path.stat().st_mtime_ns if path.exists() else 0
        path.write_bytes(data)
        status = path.stat()
        if status.st_mtime_ns <= before:
            os.utime(path, ns=(status.st_atime_ns, before + 1_000_000))

    def read(self, tip=None):
        index = t.newest_copy(self.native, self.environment, (str(self.work),))
        return index, t.analyse(index, tip)

    def test_a_new_process_takes_over_the_saved_row_index_only_when_it_proves_and_it_keeps_no_row_text(self):
        """A new process (the dashboard, the plugin host) otherwise parses a large transcript from its start: tens of
        seconds under load. Taking over a saved index must give exactly a cold read's view, parse only what Claude
        wrote since, fall back on any change or damage, and keep no row text, or a read trusts stale or forged-by-
        accident rows, or the agent's folder holds the conversation."""
        rows, parent = [], None

        def add(row):
            nonlocal parent
            row = {'uuid': f'00000000-0000-4000-8000-{len(rows):012d}', 'parentUuid': parent, 'sessionId': self.native,
                   'timestamp': f'2026-11-20T10:00:{len(rows):02d}Z', **row}
            rows.append(row)
            parent = row['uuid']
        for n in range(4):
            add({'type': 'user', 'origin': {'kind': 'composer'}, 'promptId': f'p{n}',
                 'message': {'role': 'user', 'content': f'SECRET-PROMPT-{n} please look at the build'}})
            add({'type': 'assistant', 'message': {'role': 'assistant', 'id': f'm{n}', 'model': 'claude-haiku',
                 'content': [{'type': 'text', 'text': f'SECRET-ANSWER-{n}'}],
                 'usage': {'input_tokens': 3, 'unrecognized': 'SECRET-USAGE'}}})  # usage can carry other keys
        add({'type': 'system', 'subtype': 'local_command',
             'content': '<command-name>/context</command-name>\n<command-args>SECRET-ARGS</command-args>'})
        add({'type': 'system', 'subtype': 'local_command', 'content': '<local-command-stdout>SECRET-OUTPUT</local-command-stdout>'})
        # A local command stored as user rows (Claude 2.1.332): its echo is command_output and still names it.
        add({'type': 'user', 'isMeta': True, 'promptId': 'p8',
             'message': {'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'}})
        add({'type': 'user', 'promptId': 'p8', 'message': {'role': 'user',
             'content': '<command-name>/reload-plugins</command-name>\n<command-args>SECRET-RELOAD</command-args>'}})
        add({'type': 'system', 'subtype': 'local_command', 'content': '<local-command-stdout>SECRET-OUTPUT</local-command-stdout>'})
        self.write(rows)
        adapter, store = self.adapter(), Path(self.session().session_file).parent / t.ROW_STORE

        def cold():
            t._transcripts.clear()
            shutil.rmtree(store, ignore_errors=True)
            view = adapter.transcript_view(self.session())
            shutil.rmtree(store, ignore_errors=True)
            return view

        def parsed_reading():  # a new process's view, and how many rows it parsed
            t._transcripts.clear()
            real, parsed = t.entry, []
            with patch.object(t, 'entry', lambda *a, **k: parsed.append(1) or real(*a, **k)):
                view = adapter.transcript_view(self.session())
            return view, len(parsed)

        def saved():
            t._transcripts.clear()
            shutil.rmtree(store, ignore_errors=True)
            adapter.transcript_view(self.session())
            files = list(store.iterdir())
            self.assertEqual([file.suffix for file in files], ['.idx'])  # one file, no temporary left behind
            return files[0]

        whole = cold()
        file = saved()
        data = file.read_bytes()
        for secret in (b'SECRET-PROMPT', b'SECRET-ANSWER', b'SECRET-ARGS', b'SECRET-RELOAD', b'SECRET-OUTPUT', b'SECRET-USAGE',
                       b'please look'):
            self.assertNotIn(secret, data)  # no row text: marks, ids and positions only
        view, count = parsed_reading()
        with self.subTest('an unchanged take-over parses no row and gives the cold view'):
            self.assertEqual(count, 0)
            self.assertEqual((view.rows, view.history), (whole.rows, whole.history))
            self.assertTrue(any(fact.preview.startswith('SECRET-PROMPT') for fact in view.rows))  # read from the transcript
            named = [(fact.command, fact.args) for fact in view.rows]
            self.assertIn(('/context', 'SECRET-ARGS'), named)
            self.assertIn(('/reload-plugins', 'SECRET-RELOAD'), named)  # from the echo row, read from the transcript

        with self.subTest('an append parses only its rows'):
            saved()
            add({'type': 'user', 'origin': {'kind': 'composer'}, 'promptId': 'p9', 'message': {'role': 'user', 'content': 'next'}})
            self.write(rows)
            view, count = parsed_reading()
            self.assertEqual(count, 1)
            self.assertEqual((view.rows, view.history), (cold().rows, cold().history))

        def changed(change):  # each kind of change or damage: the next process reads every row, and sees the cold view
            file = saved()
            change(file)
            view, count = parsed_reading()
            self.assertEqual(count, len(rows))
            self.assertEqual((view.rows, view.history), (cold().rows, cold().history))

        def section(file):  # a byte changed inside the first section, its checksum unchanged
            data = bytearray(file.read_bytes())
            data[data.index(b'\n') + 2] ^= 1
            file.write_bytes(bytes(data))

        def header(**values):
            def change(file):
                data = file.read_bytes()
                end = data.index(b'\n')
                file.write_bytes(json.dumps({**json.loads(data[:end]), **values}).encode() + data[end:])
            return change

        def rewritten(file):  # the same length, an earlier row's bytes changed
            text = self.path.read_bytes()
            self.path.write_bytes(text.replace(b'SECRET-ANSWER-1', b'SECRET-ANSWER-X', 1))

        def replaced(file):  # the same bytes in a new file at the same path: another inode
            text, before = self.path.read_bytes(), self.path.stat().st_ino
            fresh = self.path.with_name(self.path.name + '.new')
            fresh.write_bytes(text)  # made while the original exists, so it can't take the original's inode
            os.replace(fresh, self.path)
            self.assertNotEqual(self.path.stat().st_ino, before)

        def shorter(file):
            self.write(rows[:3])
            rows[3:] = []

        def foreign(file):  # a file saved for another transcript, named as this one's
            data = file.read_bytes()
            end = data.index(b'\n')
            file.write_bytes(json.dumps({**json.loads(data[:end]), 'path': str(self.path) + 'x'}).encode() + data[end:])

        for name, change in (('a damaged section', section), ('another reader version', header(derivation=t.ROW_DERIVATION + 1)),
                             ('another schema', header(schema=t.ROW_SCHEMA + 1)), ('a file for another transcript', foreign),
                             ('garbage', lambda file: file.write_bytes(b'not an index')),
                             ('a same-length rewrite', rewritten), ('another inode', replaced)):
            with self.subTest(f'{name} means a cold read'):
                changed(change)
        with self.subTest('a file past the size bound means a cold read'):
            file = saved()
            with patch.object(t, 'ROW_STORE_BYTES', 64):
                view, count = parsed_reading()
            self.assertEqual(count, len(rows))
        with self.subTest('a shorter file means a cold read'):
            changed(shorter)

        with self.subTest('it is written at most every ROW_SAVE_INTERVAL, and never by a read with little time left'):
            file = saved()
            written = file.stat().st_mtime_ns
            add({'type': 'user', 'origin': {'kind': 'composer'}, 'promptId': 'pa', 'message': {'role': 'user', 'content': 'more'}})
            self.write(rows)
            adapter.transcript_view(self.session())  # the same process, within the interval: not written again
            self.assertEqual(file.stat().st_mtime_ns, written)
            t._transcripts.clear()
            shutil.rmtree(store, ignore_errors=True)

            class Short:  # a turn event's read: 0.5 s
                deadline = time.monotonic() + .5

                def check(self):
                    pass
            adapter.transcript_view(self.session(), reader=Short())
            self.assertFalse(store.exists())

        with self.subTest('a read that finished too late to write leaves it to the next process, which writes it once'):
            # A big transcript's full read can end close to its deadline; the host's worker then builds the index.
            expected = cold()
            t._transcripts.clear()
            self.assertTrue(adapter.transcript_index(self.session()))
            row_file = next(store.iterdir())
            written = row_file.stat().st_mtime_ns
            view, count = parsed_reading()  # a new process takes it over
            self.assertEqual(count, 0)
            self.assertEqual((view.rows, view.history), (expected.rows, expected.history))
            self.assertTrue(adapter.transcript_index(self.session()))  # current already: not written again
            self.assertEqual(row_file.stat().st_mtime_ns, written)

        class Clocked:  # a read's deadline on the adapter's clock, which a stand-in moves
            def __init__(self, deadline, now):
                self.deadline, self.now = deadline, now

            def check(self):
                if self.now[0] >= self.deadline:
                    raise TimeoutError('deadline')

        with self.subTest("an optional save stops at the read's deadline, writing nothing, and the view stands"):
            expected = cold()
            t._transcripts.clear()
            shutil.rmtree(store, ignore_errors=True)
            now, serialize = [0.0], t.Transcript.row_sections

            def slow(index, analysis):  # serializing takes the rest of the read's time
                result = serialize(index, analysis)
                now[0] = 5.0
                return result
            with patch.object(claude, 'time', SimpleNamespace(monotonic=lambda: now[0])), \
                    patch.object(t.Transcript, 'row_sections', slow):
                view = adapter.transcript_view(self.session(), reader=Clocked(3.0, now))
            self.assertFalse(store.exists() and any(store.iterdir()))
            self.assertEqual(view.rows, expected.rows)

        with self.subTest('a short read with a stale saved index still reads the transcript as it is now'):
            saved()  # an index of the transcript as it was
            add({'type': 'user', 'origin': {'kind': 'composer'}, 'promptId': 'pz', 'message': {'role': 'user', 'content': 'fresh'}})
            self.write(rows)
            t._transcripts.clear()
            now, loaded = [0.0], []
            real = t._load_rows
            with patch.object(claude, 'time', SimpleNamespace(monotonic=lambda: now[0])), \
                    patch.object(t, '_load_rows', lambda *a: loaded.append(1) or real(*a)):
                view = adapter.transcript_view(self.session(), reader=Clocked(0.5, now))
            self.assertEqual(loaded, [])  # a 0.5 s read neither loads nor saves the optional index
            self.assertEqual(view.rows[-1].preview, 'fresh')

        with self.subTest('after a same-length rewrite, transcript_index writes the index of the new bytes'):
            file = saved()
            before = file.read_bytes()
            text = self.path.read_bytes()
            self.assertIn(b'fresh', text)
            self.store(text.replace(b'fresh', b'FRESH', 1), self.path)  # the same length, an earlier row's bytes
            self.assertTrue(adapter.transcript_index(self.session()))  # the same process: its earlier save covers other bytes
            self.assertNotEqual(file.read_bytes(), before)

        with self.subTest('a linked index folder receives no index'):
            t._transcripts.clear()
            shutil.rmtree(store, ignore_errors=True)
            elsewhere = self.work / 'elsewhere'
            elsewhere.mkdir()
            store.symlink_to(elsewhere, target_is_directory=True)
            self.assertEqual(adapter.transcript_view(self.session()).rows, cold().rows)
            self.assertEqual(list(elsewhere.iterdir()), [])
            store.unlink()

        with self.subTest('a deadline during the write leaves no index and no temporary file'):
            class Cut(Exception):
                pass
            t._transcripts.clear()
            shutil.rmtree(store, ignore_errors=True)
            writing, real = [], t.secrets.token_hex

            def started(*args, **kwargs):  # the deadline passes as the temporary file is named, right before it exists
                writing.append(1)
                return real(*args, **kwargs)

            class Lapsing:
                deadline = 0

                def check(self):
                    if writing:
                        raise Cut()
            with patch.object(t.secrets, 'token_hex', started), self.assertRaises(Cut):
                adapter.transcript_index(self.session(), reader=Lapsing())
            self.assertEqual(list(store.iterdir()) if store.exists() else [], [])

        with self.subTest('a FIFO named like the index never blocks the read, which reads the transcript instead'):
            expected = cold()
            t._transcripts.clear()
            store.mkdir()
            fifo = t.row_file(store, self.path)
            os.mkfifo(fifo)
            done = []
            worker = threading.Thread(target=lambda: done.append(adapter.transcript_view(self.session())), daemon=True)
            worker.start()
            worker.join(5)
            blocked = worker.is_alive()
            if blocked:  # free it before failing
                os.close(os.open(fifo, os.O_RDWR | os.O_NONBLOCK))
                worker.join(5)
            self.assertFalse(blocked, 'a FIFO at the index path blocked the read')
            self.assertEqual(len(done), 1)
            self.assertEqual(done[0].rows, expected.rows)

        with self.subTest("an optional save past its deadline starts no later section's projection"):
            expected = cold()
            t._transcripts.clear()
            now, projected, real = [0.0], [], t._saved_field

            def project(name, value):  # the first projection takes the rest of the read's time
                projected.append(name)
                now[0] = 5.0
                return real(name, value)
            with patch.object(claude, 'time', SimpleNamespace(monotonic=lambda: now[0])), \
                    patch.object(t, '_saved_field', project):
                view = adapter.transcript_view(self.session(), reader=Clocked(3.0, now))
            self.assertEqual(set(projected), {t._ROW_FIELDS[0]})
            self.assertFalse(store.exists() and any(store.iterdir()))
            self.assertEqual(view.rows, expected.rows)

        with self.subTest('a take-over cut while it accounts the rows publishes nothing and keeps them for its retry'):
            file = saved()
            fresh = t.Transcript(self.path, rows=True)
            self.assertTrue(fresh.adopt_rows(file.read_bytes()))
            pending, accounted, real = fresh.saved_rows, [], t._account

            class Cut(Exception):
                pass

            def account(*args):
                accounted.append(1)
                return real(*args)

            def check():
                if accounted:
                    raise Cut()
            with patch.object(t, '_account', account), t.open_regular(self.path) as handle, self.assertRaises(Cut):
                fresh._take_rows(handle, os.fstat(handle.fileno()), check)
            self.assertEqual(len(accounted), 1)
            self.assertIs(fresh.saved_rows, pending)
            self.assertEqual((fresh.offset, fresh.entries, fresh.responses), (0, [], {}))
            with t.open_regular(self.path) as handle:
                self.assertTrue(fresh._take_rows(handle, os.fstat(handle.fileno()), None))
            self.assertEqual(fresh.offset, self.path.stat().st_size)

        with self.subTest('a read that overtakes a save leaves it marking only what it wrote'):
            t._transcripts.clear()
            shutil.rmtree(store, ignore_errors=True)
            real = t.os.replace
            later = {'type': 'system', 'subtype': 'turn_duration', 'durationMs': 1, 'uuid': str(uuid4()),
                     'sessionId': self.native, 'timestamp': '2026-11-20T10:59:00Z'}

            def publish(source, target, **kwargs):  # as the save moves its file in, Claude appends and a read takes it
                if str(target).endswith('.idx') and later is not None:
                    self.path.write_bytes(self.path.read_bytes() + (json.dumps(later) + '\n').encode())
                    t._transcripts[self.path].read(prove=True)
                return real(source, target, **kwargs)
            with patch.object(t.os, 'replace', publish):
                adapter.transcript_view(self.session())
            later = None
            self.assertTrue(adapter.transcript_index(self.session()))
            header = json.loads(next(store.iterdir()).read_bytes().split(b'\n', 1)[0])
            self.assertEqual(header['offset'], self.path.stat().st_size)

        def rewrite(old, new):  # the same length, so only the bytes say it changed
            data = self.path.read_bytes()
            self.assertIn(old, data)
            self.store(data.replace(old, new, 1), self.path)

        with self.subTest('a save a rewrite overtook never replaces what the newer save published'):
            t._transcripts.clear()
            shutil.rmtree(store, ignore_errors=True)
            real, overtaken = t.secrets.token_hex, []

            def naming(*args, **kwargs):  # as the first save names its file, the transcript changes and is saved again
                if not overtaken:
                    overtaken.append(1)
                    rewrite(b'SECRET-PROMPT-0', b'SECRET-PROMPT-X')
                    self.assertTrue(adapter.transcript_index(self.session()))
                return real(*args, **kwargs)
            with patch.object(t.secrets, 'token_hex', naming):
                adapter.transcript_view(self.session())
            self.assertEqual(overtaken, [1])
            data, file = self.path.read_bytes(), next(store.iterdir())
            header = json.loads(file.read_bytes().split(b'\n', 1)[0])
            self.assertEqual((header['offset'], header['prefix']), (len(data), hashlib.sha256(data).hexdigest()))
            written = file.read_bytes()
            self.assertTrue(adapter.transcript_index(self.session()))
            self.assertEqual(file.read_bytes(), written)

        with self.subTest('an analysis of rows a rewrite replaced is never saved with the new rows'):
            t._transcripts.clear()
            shutil.rmtree(store, ignore_errors=True)
            index = t.newest_copy(self.native, self.environment, (str(self.work),))
            analysis = t.analyse(index)
            rewrite(b'SECRET-ANSWER-0', b'SECRET-ANSWER-Y')
            index.read(prove=True)
            self.assertEqual(len(index.entries), analysis.count)  # the same count, other rows
            self.assertFalse(t.save_rows(index, analysis, store))
            self.assertFalse(store.exists() and any(store.iterdir()))

        with self.subTest("a save waiting on the index lock stops at the read's deadline, and the view stands"):
            expected = cold()
            t._transcripts.clear()
            now, real = [0.0], t.secrets.token_hex
            holding, released = threading.Event(), threading.Event()

            def holder():  # another read holds the lock; while it does, the read's deadline passes
                with t._transcripts_lock:
                    holding.set()
                    time.sleep(0.3)
                    now[0] = 5.0
                    time.sleep(3)
                released.set()

            def naming(*args, **kwargs):
                if not holding.is_set():
                    threading.Thread(target=holder, daemon=True).start()
                    holding.wait(5)
                return real(*args, **kwargs)
            with patch.object(claude, 'time', SimpleNamespace(monotonic=lambda: now[0])), \
                    patch.object(t.secrets, 'token_hex', naming):
                view = adapter.transcript_view(self.session(), reader=Clocked(3.0, now))
            self.assertFalse(released.is_set(), 'the view waited on the lock past its deadline')
            released.wait(5)
            self.assertFalse(store.exists() and any(store.iterdir()))
            self.assertEqual(view.rows, expected.rows)

        with self.subTest('a save whose lock acquire crosses the deadline stops there, and publishes nothing'):
            expected = cold()
            t._transcripts.clear()
            now, real, started = [0.0], t.secrets.token_hex, threading.Event()

            def holder():  # another read holds the lock and lets go right as the deadline passes
                with t._transcripts_lock:
                    started.set()
                    time.sleep(0.3)
                    now[0] = 5.0

            def naming(*args, **kwargs):
                if not started.is_set():
                    threading.Thread(target=holder, daemon=True).start()
                    started.wait(5)
                return real(*args, **kwargs)
            with patch.object(claude, 'time', SimpleNamespace(monotonic=lambda: now[0])), \
                    patch.object(t.secrets, 'token_hex', naming):
                view = adapter.transcript_view(self.session(), reader=Clocked(3.0, now))
            self.assertFalse(store.exists() and any(store.iterdir()))
            self.assertEqual(view.rows, expected.rows)

        with self.subTest("an evicted index's save never replaces its successor's file"):
            t._transcripts.clear()
            shutil.rmtree(store, ignore_errors=True)
            real, evicted = t.secrets.token_hex, []

            def naming(*args, **kwargs):  # mid-save, the index is evicted, the transcript changes, a successor saves
                if not evicted:
                    evicted.append(t._transcripts.pop(self.path))
                    rewrite(b'SECRET-PROMPT-X', b'SECRET-PROMPT-Z')
                    self.assertTrue(adapter.transcript_index(self.session()))
                return real(*args, **kwargs)
            with patch.object(t.secrets, 'token_hex', naming):
                adapter.transcript_view(self.session())
            self.assertEqual(len(evicted), 1)
            data, file = self.path.read_bytes(), next(store.iterdir())
            header = json.loads(file.read_bytes().split(b'\n', 1)[0])
            self.assertEqual((header['offset'], header['prefix']), (len(data), hashlib.sha256(data).hexdigest()))

    def test_a_new_process_joins_a_prompt_to_one_in_the_saved_index(self):
        """Taking over the saved index between two prompts Claude answers in one turn: the first prompt's position
        comes back from the index, the second's from its fresh row, and a difference in shape would make them two
        turns with nothing to show it."""
        said = lambda ref, parent, prompt: {'type': 'user', 'uuid': ref, 'parentUuid': parent, 'sessionId': self.native,
                                            'promptId': prompt, 'origin': {'kind': 'human'},
                                            'turnPosition': {'promptIndex': 4, 'turnIndex': 5},
                                            'message': {'role': 'user', 'content': 'Go on.'}}
        rows = [said('q1', None, 'pa'), {'type': 'attachment', 'uuid': 'q2', 'parentUuid': 'q1', 'sessionId': self.native,
                                          'attachment': {'type': 'total_tokens_reminder'}}]
        self.write(rows)
        adapter, store = self.adapter(), Path(self.session().session_file).parent / t.ROW_STORE
        t._transcripts.clear()
        adapter.transcript_view(self.session())
        self.assertTrue(list(store.iterdir()))
        self.write([*rows, said('q3', 'q2', 'pb')])
        t._transcripts.clear()
        real, parsed = t.entry, []
        with patch.object(t, 'entry', lambda *a, **k: parsed.append(1) or real(*a, **k)):
            view = adapter.transcript_view(self.session())
        self.assertEqual(len(parsed), 1)  # the index was taken over: only the new row was parsed
        self.assertEqual([row.label for row in view.rows], ['prompt', 'injected', 'mid_turn'])

    def test_a_turn_that_leaves_the_history_after_summarize_from_here_raises_history_version(self):
        """"Summarize up to here", then "Summarize from here" at the message right behind its summary: the turn the
        first compaction kept leaves the history, and a follower's cursor past it isn't told (a stated limit in the
        plugin guide). history_version rising is what the guide offers instead, so it must rise here.
        claude-norm-check's session 79, made-up."""
        def said(ref, parent, prompt, **more):
            return {'type': 'user', 'uuid': ref, 'parentUuid': parent, 'sessionId': self.native, 'promptId': prompt,
                    'message': {'role': 'user', 'content': 'Text.'}, **more}

        def boundary(ref, logical, kept, anchor, **more):
            return {'type': 'system', 'subtype': 'compact_boundary', 'uuid': ref, 'parentUuid': None, 'sessionId': self.native,
                    'logicalParentUuid': logical, 'compactMetadata': {'trigger': 'manual', 'preTokens': 9, **more,
                    'preservedMessages': {'anchorUuid': anchor, 'uuids': kept, 'allUuids': kept}}}
        summary = {'isCompactSummary': True, 'isVisibleInTranscriptOnly': True}
        rows = [said('u8', None, 'p3', origin={'kind': 'plugin'}),
                boundary('u60', 'u8', ['u8'], 'u61'), said('u61', 'u60', 'p5', **summary),
                said('u63', 'u61', 'p6', origin={'kind': 'human'}),
                boundary('u78', 'u61', ['u60', 'u61'], 'u78', messagesSummarized=1), said('u79', 'u78', 'p6', **summary)]
        self.write(rows[:4])
        index, before = self.read()
        refs = lambda analysis: [index.entries[i].ref for i in analysis.history.rows]
        self.assertIn('u8', refs(before))
        self.write(rows)
        index, after = self.read()
        self.assertNotIn('u8', refs(after))  # neither kept nor replaced by the second compaction
        self.assertGreater(after.version, before.version)

    def test_a_scheduled_firing_opens_its_own_turn_in_claudes_recordings(self):
        """A scheduled task's prompt is hidden, or a /loop command message, and hangs on the fire row: read as anything
        else, the firing joins the turn before it, and a plugin following turns is never told a scheduled turn began.
        Claude Code 2.1.347 and 2.1.358, made-up sessions, structure only."""
        cases = json.loads((Path(__file__).parent / 'fixtures' / 'claude' / 'scheduled-fires-2.1.358.json').read_text())
        for name, case in cases.items():
            with self.subTest(name):
                self.write(case['rows'])
                _, analysis = self.read()
                fired = [i for i, row in enumerate(case['rows']) if row.get('parentUuid') == case['fire'] and row['type'] == 'user']
                self.assertEqual([analysis.labels[i] for i in fired], [('prompt', 'schedule')])
                before = analysis.history.rows[:analysis.history.rows.index(fired[0])]
                self.assertIn('response', [analysis.labels[i][0] for i in before])  # a reply of the turn before, which it leaves
                self.assertEqual(sum(1 for label in analysis.labels if label[1] == 'schedule'), 1)

    @staticmethod
    def kept_firing():
        """A boundary that keeps a /loop wake-up's command, prompt and reply, written after it with the firing between."""
        return [{'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'c1', 'logicalParentUuid': 'c0',
                 'compactMetadata': {'preservedMessages': {'uuids': ['c2', 'c4', 'c5']}}},
                {'type': 'user', 'uuid': 'c2', 'parentUuid': 'c1', 'promptId': 'pc2',
                 'message': {'role': 'user', 'content': '<command-message>loop</command-message>'}},
                {'type': 'system', 'subtype': 'scheduled_task_fire', 'uuid': 'c3', 'parentUuid': 'c2', 'content': 'Running scheduled task'},
                {'type': 'user', 'uuid': 'c4', 'parentUuid': 'c3', 'promptId': 'pc4', 'isMeta': True,
                 'message': {'role': 'user', 'content': 'Look'}}]

    def test_a_new_process_takes_over_between_a_boundary_and_a_kept_firing(self):
        """The rows a boundary keeps come back from the saved index, or a kept firing's prompt written after it opens a
        turn of its own, with nothing in it."""
        rows = [{**row, 'sessionId': self.native} for row in self.kept_firing()]
        self.write(rows[:3])
        adapter, store = self.adapter(), Path(self.session().session_file).parent / t.ROW_STORE
        t._transcripts.clear()
        adapter.transcript_view(self.session())
        self.assertTrue(list(store.iterdir()))
        self.write(rows)
        t._transcripts.clear()
        real, parsed = t.entry, []
        with patch.object(t, 'entry', lambda *a, **k: parsed.append(1) or real(*a, **k)):
            view = adapter.transcript_view(self.session())
        self.assertEqual(len(parsed), 1)  # the index was taken over: only the new row was parsed
        self.assertEqual((view.rows[-1].label, view.rows[-1].source), ('injected', None))

    def test_prompts_claude_answered_together_are_one_turn_also_where_it_numbers_none(self):
        """After a plugin's compaction Claude numbers no turn, so only how the rows hang shows that two prompts went in one
        request. Read apart, the first is a turn that ends with no reply, as every queued pair of mv2's messages did.
        claude-norm-skeleton's made-up 2.1.358 session, structure only: a pair before the compaction, three after it."""
        recorded = json.loads((Path(__file__).parent / 'fixtures' / 'claude' / 'joined-after-plugin-compaction-2.1.358.json').read_text())
        self.write(recorded['rows'])
        index, analysis = self.read()
        labels = {item.ref: label for item, label in zip(index.entries, analysis.labels)}
        self.assertEqual([(labels[first], labels[second]) for first, second in recorded['pairs']],
                         [(('prompt', 'human'), ('mid_turn', 'human'))] * 4)
        numbered = [row.get('turnPosition') is not None for row in recorded['rows'] if row.get('uuid') in recorded['pairs'][1]]
        self.assertEqual(numbered, [False, False])  # the pairs after the compaction carry no position

    def test_a_new_process_takes_a_firing_over_in_the_saved_index(self):
        """Taking over the saved index between a fire row and its prompt: the fire row's ref comes back from the index,
        or the prompt reads as a hidden row in the turn before."""
        rows = [{'type': 'user', 'uuid': 'q1', 'sessionId': self.native, 'promptId': 'pa', 'origin': {'kind': 'human'},
                 'message': {'role': 'user', 'content': 'Go on.'}},
                {'type': 'assistant', 'uuid': 'q1r', 'parentUuid': 'q1', 'sessionId': self.native,
                 'message': {'role': 'assistant', 'id': 'mq', 'content': [], 'stop_reason': 'end_turn',
                             'usage': {'input_tokens': 1, 'output_tokens': 1}}},
                {'type': 'system', 'subtype': 'scheduled_task_fire', 'uuid': 'q2', 'parentUuid': 'q1r', 'sessionId': self.native,
                 'content': 'Running scheduled task'}]
        self.write(rows)
        adapter, store = self.adapter(), Path(self.session().session_file).parent / t.ROW_STORE
        t._transcripts.clear()
        adapter.transcript_view(self.session())
        self.assertTrue(list(store.iterdir()))
        self.write([*rows, {'type': 'user', 'uuid': 'q3', 'parentUuid': 'q2', 'sessionId': self.native, 'promptId': 'pb',
                            'isMeta': True, 'message': {'role': 'user', 'content': 'Look'}}])
        t._transcripts.clear()
        real, parsed = t.entry, []
        with patch.object(t, 'entry', lambda *a, **k: parsed.append(1) or real(*a, **k)):
            view = adapter.transcript_view(self.session())
        self.assertEqual(len(parsed), 1)  # the index was taken over: only the new row was parsed
        self.assertEqual([(row.label, row.source) for row in view.rows], [('prompt', 'human'), ('response', None), ('meta', None),
                                                                        ('prompt', 'schedule')])

    def test_a_read_past_its_deadline_starts_no_further_step_keeps_nothing_and_its_retry_reads_it_all(self):
        """A turn event's read has 0.5 s and a cold index of a large transcript takes tens of seconds: one deadline must
        stop every step that can block or grow, wherever the time runs out, and leave nothing partial behind, or a
        report overruns its 10 s kill or a later read trusts half a transcript."""
        import contextlib

        class Cut(Exception):
            pass

        rows, parent = [], None
        for n in range(600):
            kind = 'user' if n % 2 == 0 else 'assistant'
            rows.append({'type': kind, 'uuid': f'00000000-0000-4000-8000-{n:012d}', 'parentUuid': parent,
                         'sessionId': self.native, 'message': {'role': kind, 'content': f'row {n}'}})
            parent = rows[-1]['uuid']
        self.write(rows)
        other = self.project.with_name(self.project.name + '-other')  # two project folders: the scan loops
        other.mkdir()
        self.addCleanup(other.rmdir)
        adapter = self.adapter()
        t._transcripts.clear()
        fresh = adapter.transcript_view(self.session())
        clock, log = [0.0], []
        state = {'slow': None, 'when': None}  # the step made slow, and on which call

        class Reader:  # core's reader: one deadline, with room to load the saved index (ROW_SAVE_MARGIN)
            deadline = 3.0

            def check(self):
                if clock[0] >= self.deadline:
                    raise Cut()

        def timed(name, call):  # a step: logs when it starts; the slow one takes the rest of the budget
            def run(*args, **kwargs):
                log.append((name, clock[0]))
                calls = sum(1 for each, _ in log if each == name)  # this call's number
                late = name == state['slow'] and clock[0] < Reader.deadline
                if late and state['when'] == 'start' and calls == 1:
                    clock[0] = Reader.deadline + 1
                try:
                    return call(*args, **kwargs)
                finally:
                    if late and state['when'] == calls:
                        clock[0] = Reader.deadline + 1  # at the end of that call (even one that raised): nothing after it may start
            return run

        real_scandir, real_open = os.scandir, t.open_regular

        def listing(path):
            opened = timed('opening the listing', real_scandir)(path)

            class Taken:
                def __iter__(self):
                    for item in opened:
                        timed('taking an entry', lambda: None)()
                        yield item

                def close(self):
                    opened.close()
            return Taken()

        @contextlib.contextmanager
        def opening(path):
            with timed('opening the transcript', real_open)(path) as handle:
                class Reading:
                    def __getattr__(self, name):
                        return getattr(handle, name)

                    def read(self, *args):
                        return timed('reading a chunk', handle.read)(*args)
                yield Reading()

        steps = {'finding the project keys': (t, 'project_keys'), 'opening the listing': None, 'taking an entry': None,
                 'checking a project folder': (t, 'holds_name'), 'opening the transcript': None,
                 'reading a chunk': None, 'parsing a row': (t, 'entry'), 'labelling': (t, 'labels'),
                 'the history walk': (t, 'walk'), 'the history membership': (t, '_on_history'),
                 'the context': (t, 'in_context'), 'the history refs': (t, '_history_refs'),
                 "the view's start of context": (t, 'context_from'), 'a view fact': (claude, '_fact')}
        view_steps = {"the view's start of context", 'a view fact'}

        store = Path(self.session().session_file).parent / t.ROW_STORE
        kept_index = {}  # the saved row index a take-over pass starts each read from

        def read(reader, bodies=None):
            t._transcripts.clear()
            shutil.rmtree(store, ignore_errors=True)  # a cold read, or one from exactly the saved index below
            if kept_index:
                store.mkdir()
                for name, data in kept_index.items():
                    (store / name).write_bytes(data)
            clock[0], log[:] = 0.0, []
            patches = [patch.object(claude, 'time', SimpleNamespace(monotonic=lambda: clock[0])),
                       patch.object(t.os, 'scandir', listing), patch.object(t, 'open_regular', opening),
                       patch.object(t, 'ROW_SAVE_INTERVAL', 0)]
            patches += [patch.object(module, name, timed(step, getattr(module, name)))
                        for step, (module, name) in ((s, w) for s, w in steps.items() if w)]
            with contextlib.ExitStack() as stack:
                for each in patches:
                    stack.enter_context(each)
                if bodies is not None:  # the body read: its own index refresh, then the body file
                    return adapter.transcript_bodies(self.session(), fresh, bodies, max_bytes=1 << 20, reader=reader)
                return adapter.transcript_view(self.session(), reader=reader)

        def boundaries():
            # Every boundary between two steps in a whole read: each distinct pair of steps one after the other,
            # at its first occurrence, as (the earlier step, its call number then). The time runs out at that end.
            seen, calls, out = set(), {}, [(name, 'start') for name in dict.fromkeys(name for name, _ in log)]
            for (before, _), (after, _) in zip(log, log[1:]):
                calls[before] = calls.get(before, 0) + 1
                if (before, after) not in seen:
                    seen.add((before, after))
                    out.append((before, calls[before]))
            return out

        def boundary_table(reading):
            for slow, when in boundaries():
                with self.subTest(read=reading, slow=slow, when=when):
                    state.update(slow=slow, when=when)
                    with self.assertRaises(Cut):
                        read(Reader())
                    state.update(slow=None)
                    self.assertIn(slow, [name for name, _ in log])
                    self.assertEqual([name for name, at in log if at >= Reader.deadline], [])  # nothing started after
                    kept = t._transcripts.get(self.path)
                    if kept is not None:  # no view, no part of a read, and an analysis only if it finished in time
                        self.assertEqual(kept.views, {})
                        self.assertIn(kept.offset, (0, self.path.stat().st_size))
                        if slow not in view_steps:
                            self.assertIsNone(getattr(kept, 'analysis', None))
                    self.assertFalse(store.exists() and not kept_index)  # a bounded read never saves the row index
                    view = read(None)
                    self.assertEqual((view.rows, view.history), (fresh.rows, fresh.history))

        read(None)  # a dry run: the order the steps run in
        self.assertEqual({name for name, _ in log}, set(steps))  # every step runs in a whole read
        boundary_table('cold')
        read(None)  # an unbounded read saves the row index: the take-over pass starts each read from that copy
        kept_index.update({file.name: file.read_bytes() for file in store.iterdir()})
        self.assertTrue(kept_index)
        steps.update({'loading the saved row index': (t, '_load_rows'), 'taking the saved rows': (t.Transcript, 'adopt_rows')})
        read(None)
        self.assertNotIn('parsing a row', {name for name, _ in log})  # an unchanged take-over parses no row
        self.assertTrue({'loading the saved row index', 'taking the saved rows'} <= {name for name, _ in log})
        boundary_table('take-over')
        kept_index.clear()

        everything = list(range(len(fresh.rows)))
        read(None, everything)
        for slow, when in boundaries():
            with self.subTest(bodies=slow, when=when):
                # A body read keeps nothing, so one whose last step ends past the deadline may return; but no
                # step starts after it.
                state.update(slow=slow, when=when)
                try:
                    read(Reader(), everything)
                except Cut:
                    pass
                state.update(slow=None)
                self.assertEqual([name for name, at in log if at >= Reader.deadline], [])
                self.assertEqual(len(read(None, everything)), len(fresh.rows))

        with self.subTest(case='a read past its deadline never waits on another read holding the index lock'):
            import threading
            t._transcripts.clear()
            clock[0], outcome = 0.0, []

            def waiting():
                try:
                    with patch.object(claude, 'time', SimpleNamespace(monotonic=lambda: clock[0])):
                        adapter.transcript_view(self.session(), reader=Reader())
                except Cut:
                    outcome.append('cut')
            with t._transcripts_lock:
                worker = threading.Thread(target=waiting)
                worker.start()
                time.sleep(.1)  # it reaches the lock and waits
                clock[0] = Reader.deadline + 1  # the deadline passes while it waits
                worker.join(5)
                self.assertFalse(worker.is_alive())  # it gave up without the lock being released
            self.assertEqual(outcome, ['cut'])

        with self.subTest(case='a read cut off after half was read keeps exactly that half'):
            class Halfway:
                calls = 0
                deadline = 0

                def check(self):
                    Halfway.calls += 1
                    if Halfway.calls > 40:  # inside the second half's rows
                        raise Cut()
            t._transcripts.clear()
            self.write(rows[:300])
            index = t._index(self.path, rows=True).read(prove=True)
            half = (len(index.entries), index.offset, index.prefix.hexdigest(), index.chain)
            self.write(rows)
            with self.assertRaises(Cut):
                index.read(check=Halfway().check)
            self.assertEqual((len(index.entries), index.offset, index.prefix.hexdigest(), index.chain), half)
            self.assertEqual([e.ref for e in index.read().entries], [e.ref for e in t.Transcript(self.path, True).read().entries])

        with self.subTest(case='a deadline that is an OSError, raised mid-discovery, comes out as itself'):
            class Expiring:
                calls = 0
                deadline = 0

                def check(self):
                    Expiring.calls += 1
                    if Expiring.calls > 1:  # the first check is transcript_view's own, at its start
                        raise TimeoutError('deadline')
            t._transcripts.clear()
            with self.assertRaises(TimeoutError):
                adapter.transcript_view(self.session(), reader=Expiring())

    def test_fresh_task_start_waits_for_its_transcript_row(self):
        """The launch-task start can arrive before the transcript exists or its first row can be read."""
        agent = self.root / 'state' / 'agents' / str(uuid4())
        launch, row_ref = str(uuid4()), str(uuid4())
        write(agent / 'properties.json', {'id': agent.name, 'name': 'worker', 'harness': 'claude',
              'workspace': str(self.work), 'native_session_id': self.native, 'native_session_home': str(self.storage)})
        write(agent / 'runtime.json', {'launch_id': launch, 'state': 'starting'})
        write(agent / 'launches' / launch / 'request.json', {'task_launch': True})
        edge = {'type': 'started', 'turn': row_ref, 'ref': row_ref, 'kind': 'prompt',
                'source': 'person', 'first_task': True}
        start = time.monotonic()
        elapsed = 0.0

        def make_row_visible(delay):
            nonlocal elapsed
            self.assertEqual(read(agent / 'runtime.json')['status'], 'working')
            elapsed += delay
            if self.path.exists():
                self.write([{'type': 'user', 'uuid': row_ref, 'sessionId': self.native,
                             'origin': {'kind': 'human'}, 'message': {'role': 'user', 'content': 'Launch task'}}])
            else:
                self.path.touch()

        with patch.object(core, 'time') as clock, \
                patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', return_value='retry'), \
                patch.object(runtime_update, 'callback', return_value=(self.root, agent, launch)):
            clock.monotonic.side_effect = lambda: start + elapsed
            clock.sleep.side_effect = make_row_visible
            runtime_update.run(status='working', turn_session_id=self.native, turn_events_json=json.dumps([edge]))
            clock.sleep.assert_not_called()
            self.assertFalse(self.path.exists())
            prompt_events.publish(agent, resolve_turns=True)

        event, status = read(agent / 'prompts' / 'journal' / 'events.json')['pending']
        self.assertEqual(status['kind'], 'agent.status')
        self.assertEqual(event['kind'], 'turn.started')
        self.assertTrue(event['data']['resolved'])
        self.assertEqual((event['data']['source'], event['data']['message'], event['data']['first_task']),
                         ('mv2', None, True))
        self.assertEqual(clock.sleep.call_count, 2)
        page = core.rows(self.root, agent, bodies=False)
        [row] = page.rows
        self.assertEqual((event['data']['turn'], event['data']['ref'], event['data']['generation']),
                         (row.turn, row.cursor, page.generation))

    def test_deferred_turn_reads_its_earlier_conversation_after_a_switch(self):
        """A delayed edge follows its admitted transcript, even after a new conversation owns runtime.json."""
        agent, launch, new_native = self.root / 'state' / 'agents' / str(uuid4()), str(uuid4()), str(uuid4())
        row_id = str(uuid4())
        write(agent / 'properties.json', {'id': agent.name, 'name': 'worker', 'harness': 'claude',
              'workspace': str(self.work), 'native_session_id': self.native, 'native_session_home': str(self.storage)})
        write(agent / 'runtime.json', {'launch_id': launch, 'state': 'running', 'status': 'working'})
        old_row = {'type': 'user', 'uuid': row_id, 'sessionId': self.native, 'origin': {'kind': 'human'},
                   'message': {'role': 'user', 'content': 'Earlier conversation'}}
        self.write([old_row])
        self.write([{**old_row, 'sessionId': new_native, 'uuid': str(uuid4())}], self.path.with_stem(new_native))
        earlier = core.rows(self.root, agent, bodies=False)
        edge = {'type': 'started', 'turn': row_id, 'ref': row_id, 'kind': 'prompt', 'source': 'person'}
        published = []

        def capture(directory, row):
            published.append(row)
            return 'unsubscribed'

        with patch.object(events, 'subscribers', return_value=['fixture']), \
                patch.object(prompt_events, '_journal_event', side_effect=capture), \
                patch.object(runtime_update, 'callback', return_value=(self.root, agent, launch)):
            runtime_update.run(turn_session_id=self.native, turn_events_json=json.dumps([edge]))
            agents.rebind_session(self.root, agent.name, self.native, new_native, 'clear', launch,
                                  home=str(self.storage))
            self.assertEqual(published, [])
            prompt_events.publish(agent, resolve_turns=True)
            prompt_events.publish(agent, resolve_turns=True)
        self.assertEqual([row['kind'] for row in published], ['turn.started', 'turn.ended', 'agent.session'])
        self.assertEqual((published[0]['data']['ref'], published[0]['data']['generation']),
                         (earlier.rows[0].cursor, earlier.generation))
        self.assertTrue(published[0]['data']['resolved'])
        self.assertFalse(published[1]['data']['resolved'])

    def test_each_row_is_labelled_by_claudes_own_fields(self):
        """Labels decide what a plugin counts as a prompt or a turn's end; fragile because Claude marks them only by
        loose fields (origin, promptId, attachment types, a compaction's span, a parent link), and a wrong rule turns a
        compaction's hundreds of stored rows into mid-turn messages, an interrupted turn into one that never ends, a
        local command's report into the turn before it, or a local command Claude stores as user rows (Claude Code
        2.1.332), typed or run by mv2, into prompt turns."""
        rows = [
            ('typed prompt', {'type': 'user', 'uuid': 'u1', 'promptId': 'p1', 'origin': {'kind': 'human'},
                              'message': {'role': 'user', 'content': 'Fix the bug.'}}, ('prompt', 'human')),
            ('response', {'type': 'assistant', 'uuid': 'a1', 'parentUuid': 'u1', 'message': {'id': 'm1', 'stop_reason': 'tool_use',
                          'content': [{'type': 'tool_use', 'id': 'c1', 'name': 'Bash', 'input': {}}],
                          'usage': {'input_tokens': 5, 'output_tokens': 7}}}, ('response', None)),
            ('tool result', {'type': 'user', 'uuid': 'r1', 'parentUuid': 'a1', 'promptId': 'p1', 'toolUseResult': {},
                             'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c1'}]}},
             ('tool_result', None)),
            ('mid-turn steer', {'type': 'attachment', 'uuid': 'q1', 'parentUuid': 'r1', 'attachment': {
                'type': 'queued_command', 'commandMode': 'prompt', 'prompt': 'Message from lead:\nRebase.',
                'origin': {'kind': 'peer'}}}, ('mid_turn', 'peer')),
            # The mod's steer since Claude Code 2.1.333 ($.prompt.submit with wait: false): the same queued command, with
            # the plugin's origin. It stays in the running turn, as GOAT reads it.
            ('mid-turn steer typed in', {'type': 'attachment', 'uuid': 'q0', 'parentUuid': 'q1', 'attachment': {
                'type': 'queued_command', 'commandMode': 'prompt', 'prompt': 'Message from lead:\nTest too.', 'sentAs': 'system',
                'origin': {'kind': 'plugin', 'name': 'multiverse', 'asUser': True}}}, ('mid_turn', 'plugin')),
            ('merged background notice', {'type': 'attachment', 'uuid': 'q2', 'parentUuid': 'q0', 'attachment': {
                'type': 'queued_command', 'commandMode': 'task-notification', 'prompt': 'done'}}, ('injected', None)),
            ('reminder', {'type': 'attachment', 'uuid': 'x1', 'parentUuid': 'q2', 'attachment': {'type': 'date'}}, ('injected', None)),
            ('skill instructions', {'type': 'user', 'uuid': 'k1', 'parentUuid': 'x1', 'promptId': 'p1', 'isMeta': True,
                                    'turnCompanion': True, 'sourceToolUseID': 'c1',
                                    'message': {'role': 'user', 'content': 'Base directory for this skill'}}, ('injected', None)),
            ('interruption', {'type': 'user', 'uuid': 'i1', 'parentUuid': 'k1', 'promptId': 'p1',
                              'message': {'role': 'user', 'content': [{'type': 'text', 'text': '[Request interrupted by user]'}]}},
             ('injected', None)),
            ('turn end', {'type': 'system', 'subtype': 'turn_duration', 'uuid': 'd1', 'parentUuid': 'i1'}, ('meta', None)),
            ('typed command', {'type': 'user', 'uuid': 'c2', 'parentUuid': 'd1', 'promptId': 'p2',
                               'message': {'role': 'user', 'content': '/compact'}}, ('command', None)),
            ('its echo', {'type': 'user', 'uuid': 'c3', 'parentUuid': 'c2', 'promptId': 'p2',
                          'message': {'role': 'user', 'content': '<command-name>/compact</command-name>'}}, ('command_output', None)),
            # Claude Code 2.1.288 to 2.1.318: the typed /compact row (above) is stored before the boundary, and its caveat,
            # name row and output in the span carry its promptId: they are its output, one turn with it.
            ('boundary', {'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'b1', 'logicalParentUuid': 'd1'},
             ('compaction', None)),
            ('a stored row', {'type': 'user', 'uuid': 's1', 'parentUuid': 'b1', 'promptId': 'p2',
                              'message': {'role': 'user', 'content': 'Fix the bug.'}}, ('compaction', None)),
            ('a stored response', {'type': 'assistant', 'uuid': 's2', 'parentUuid': 's1', 'message': {
                'id': 'm9', 'model': '<synthetic>', 'usage': {'input_tokens': 0, 'output_tokens': 0}, 'content': []}},
             ('compaction', None)),
            ('a stored tool result', {'type': 'user', 'uuid': 's3', 'parentUuid': 's2', 'promptId': 'p2',
                                      'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c9'}]}},
             ('compaction', None)),
            # What a compaction installed, a command run and its output with no caveat, is part of it: read as a
            # command, it was a turn again after every compaction and swallowed the real /compact's row.
            ('a command the first compaction installed', {'type': 'user', 'uuid': 'i1', 'parentUuid': 's3', 'promptId': 'p2',
                                                          'message': {'role': 'user', 'content': '<command-name>/multiverse</command-name>'}},
             ('compaction', None)),
            ('its installed output, under the same promptId', {'type': 'user', 'uuid': 'i2', 'parentUuid': 'i1', 'promptId': 'p2',
                                                                'message': {'role': 'user', 'content': '<local-command-stdout>1 unread</local-command-stdout>'}},
             ('compaction', None)),
            ("the typed /compact's caveat", {'type': 'user', 'uuid': 'v0', 'parentUuid': 'i2', 'promptId': 'p2', 'isMeta': True,
                                              'message': {'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'}}, ('command_output', None)),
            ("the typed /compact's name row", {'type': 'user', 'uuid': 'v1', 'parentUuid': 'v0', 'promptId': 'p2',
                                               'message': {'role': 'user', 'content': '<command-name>/compact</command-name>'}},
             ('command_output', None)),
            ("the typed /compact's output", {'type': 'user', 'uuid': 'o1', 'parentUuid': 'v1', 'promptId': 'p2',
                                              'message': {'role': 'user', 'content': '<local-command-stdout>Compacted</local-command-stdout>'}},
             ('command_output', None)),
            # Claude Code 2.1.322 on: nothing of the /compact is stored before the boundary, so Claude's own caveat in
            # the span opens its turn, as a caveat does anywhere: its name row and output are its output, and an older
            # command turn gains nothing (qa-claude's Q-4).
            ('a second boundary', {'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'b3', 'logicalParentUuid': 'o1'},
             ('compaction', None)),
            ('a command the second compaction installed', {'type': 'user', 'uuid': 'k1', 'parentUuid': 'b3', 'promptId': 'p11',
                                                           'message': {'role': 'user', 'content': '<command-name>/multiverse</command-name>'}},
             ('compaction', None)),
            ('its installed output', {'type': 'user', 'uuid': 'k2', 'parentUuid': 'k1', 'promptId': 'p11',
                                      'message': {'role': 'user', 'content': '<local-command-stdout>1 unread</local-command-stdout>'}},
             ('compaction', None)),
            ("Claude's caveat for its /compact", {'type': 'user', 'uuid': 'k3', 'parentUuid': 'k2', 'promptId': 'p11', 'isMeta': True,
                                                  'message': {'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'}}, ('command', None)),
            ('its /compact, under it', {'type': 'user', 'uuid': 'k4', 'parentUuid': 'k3', 'promptId': 'p11',
                                        'message': {'role': 'user', 'content': '<command-name>/compact</command-name>'}},
             ('command_output', None)),
            ("the /compact's stdout", {'type': 'user', 'uuid': 'k5', 'parentUuid': 'k4', 'promptId': 'p11',
                                       'message': {'role': 'user', 'content': '<local-command-stdout>Compacted</local-command-stdout>'}},
             ('command_output', None)),
            # A manual compaction's span ends with its /compact's output, the last row Claude writes for it: a command
            # typed next is outside it, its own turn from its caveat, as anywhere else.
            ('a command typed right after', {'type': 'user', 'uuid': 'k6', 'parentUuid': 'k5', 'promptId': 'p10', 'isMeta': True,
                                             'message': {'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'}}, ('command', None)),
            ('the typed command\'s name', {'type': 'user', 'uuid': 'k7', 'parentUuid': 'k6', 'promptId': 'p10',
                          'message': {'role': 'user', 'content': '<command-name>/reload-plugins</command-name>'}}, ('command_output', None)),
            ('the typed command\'s output', {'type': 'system', 'subtype': 'local_command', 'uuid': 'k8', 'parentUuid': 'k7',
                            'content': '<local-command-stdout>Reloaded</local-command-stdout>'}, ('command_output', None)),
            # Claude Code 2.1.316 as stored: the typed /compact row, the boundary, the summary, then its caveat, name row and
            # output, all under the typed row's promptId: one turn, the typed row's.
            ('a typed /compact, 2.1.316', {'type': 'user', 'uuid': 'm1', 'parentUuid': 'k8', 'promptId': 'p12',
                                           'message': {'role': 'user', 'content': '/compact'}}, ('command', None)),
            ('its boundary, 2.1.316', {'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'b4', 'logicalParentUuid': 'k8'},
             ('compaction', None)),
            ('its summary, 2.1.316', {'type': 'user', 'uuid': 'm2', 'parentUuid': 'b4', 'promptId': 'p12', 'isCompactSummary': True,
                                      'message': {'role': 'user', 'content': 'This session is being continued.'}}, ('compaction', None)),
            ('its caveat, 2.1.316', {'type': 'user', 'uuid': 'm3', 'parentUuid': 'm2', 'promptId': 'p12', 'isMeta': True, 'message': {'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'}},
             ('command_output', None)),
            ('its name row, 2.1.316', {'type': 'user', 'uuid': 'm4', 'parentUuid': 'm3', 'promptId': 'p12',
                                       'message': {'role': 'user', 'content': '<command-name>/compact</command-name>'}},
             ('command_output', None)),
            ('its output, 2.1.316', {'type': 'user', 'uuid': 'm5', 'parentUuid': 'm4', 'promptId': 'p12',
                                     'message': {'role': 'user', 'content': '<local-command-stdout>Compacted</local-command-stdout>'}},
             ('command_output', None)),
            ('the next real prompt ends the span', {'type': 'user', 'uuid': 'u2', 'parentUuid': 'o1', 'promptId': 'p3',
                                                    'origin': {'kind': 'plugin'}, 'message': {'role': 'user', 'content': 'Next.'}},
             ('prompt', 'plugin')),
            ('a later row of that turn', {'type': 'user', 'uuid': 'u3', 'parentUuid': 'u2', 'promptId': 'p3',
                                          'message': {'role': 'user', 'content': 'Also this.'}}, ('injected', None)),
            ('a local command', {'type': 'system', 'subtype': 'local_command', 'uuid': 'l1', 'parentUuid': None,
                                 'content': '<command-name>/context</command-name>'}, ('command', None)),
            ("/context's stdout", {'type': 'system', 'subtype': 'local_command', 'uuid': 'l2', 'parentUuid': 'l1',
                            'content': '<local-command-stdout>Context usage</local-command-stdout>'}, ('command_output', None)),
            # /context's report for the model: a meta row under the command's output, so it is the command's too.
            ('its report', {'type': 'user', 'uuid': 'l3', 'parentUuid': 'l2', 'promptId': 'p4', 'isMeta': True,
                            'message': {'role': 'user', 'content': '## Context Usage'}}, ('command_output', None)),
            # A command a plugin runs leaves Claude's note to the model hidden, with the plugin's origin, under the
            # command's output (a rename through mv2, Claude Code 2.1.337): the command's too, never a prompt turn.
            ('a command a plugin ran', {'type': 'system', 'subtype': 'local_command', 'uuid': 'n1', 'parentUuid': 'l3',
                                        'content': '<command-name>/rename</command-name>\n<command-args>new-name</command-args>'},
             ('command', None)),
            ('its output', {'type': 'system', 'subtype': 'local_command', 'uuid': 'n2', 'parentUuid': 'n1',
                            'content': '<local-command-stdout>Session renamed to: new-name</local-command-stdout>'}, ('command_output', None)),
            ("Claude's note to the model, hidden, with the plugin's origin", {
                'type': 'user', 'uuid': 'n3', 'parentUuid': 'n2', 'promptId': 'p13', 'isMeta': True, 'origin': {'kind': 'plugin', 'name': 'multiverse'},
                'message': {'role': 'user', 'content': '<system-reminder>\nThe user named this session "new-name".\n</system-reminder>'}},
             ('command_output', None)),
            ("a plugin's prompt that isn't hidden stays a prompt", {'type': 'user', 'uuid': 'n4', 'parentUuid': 'n2', 'promptId': 'p14',
                                                                    'origin': {'kind': 'plugin'}, 'message': {'role': 'user', 'content': 'Next.'}},
             ('prompt', 'plugin')),
            ('a meta row under anything else', {'type': 'user', 'uuid': 'l4', 'parentUuid': 'u3', 'promptId': 'p3', 'isMeta': True,
                                                'message': {'role': 'user', 'content': 'A reminder'}}, ('injected', None)),
            ('a typed local command, its caveat first', {'type': 'user', 'uuid': 'v1', 'parentUuid': 'l4', 'promptId': 'p5', 'isMeta': True,
                                                         'message': {'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'}},
             ('command', None)),
            ('its name', {'type': 'user', 'uuid': 'v2', 'parentUuid': 'v1', 'promptId': 'p5',
                          'message': {'role': 'user', 'content': '<command-name>/reload-plugins</command-name>'}}, ('command_output', None)),
            ('its output', {'type': 'system', 'subtype': 'local_command', 'uuid': 'v3', 'parentUuid': 'v2',
                            'content': '<local-command-stdout>Reloaded</local-command-stdout>'}, ('command_output', None)),
            ('one mv2 ran, its caveat stamped', {'type': 'user', 'uuid': 'v4', 'parentUuid': 'v3', 'promptId': 'p6', 'isMeta': True,
                                                 'origin': {'kind': 'plugin'},
                                                 'message': {'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'}},
             ('command', None)),
            ('its stamped name', {'type': 'user', 'uuid': 'v5', 'parentUuid': 'v4', 'promptId': 'p6', 'origin': {'kind': 'plugin'},
                                  'message': {'role': 'user', 'content': '<command-name>/reload-plugins</command-name>'}},
             ('command_output', None)),
            ('its output too', {'type': 'system', 'subtype': 'local_command', 'uuid': 'v6', 'parentUuid': 'v5',
                                'content': '<local-command-stdout>Reloaded</local-command-stdout>'}, ('command_output', None)),
            ("a skill's name, no caveat before it", {'type': 'user', 'uuid': 'v7', 'parentUuid': 'v6', 'promptId': 'p7',
                                                     'origin': {'kind': 'human'},
                                                     'message': {'role': 'user', 'content': '<command-name>/humanizer</command-name>'}},
             ('prompt', 'human')),
            # /clear's own rows in the conversation it starts (2.1.332): the caveat has no promptId and the name row
            # another (or none), so only the link pairs them; split, the name row opened a second command turn.
            ('a /clear, its caveat without a promptId', {'type': 'user', 'uuid': 'w1', 'parentUuid': None, 'isMeta': True,
                                                         'message': {'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'}},
             ('command', None)),
            ('its name, under another promptId', {'type': 'user', 'uuid': 'w2', 'parentUuid': 'w1', 'promptId': 'p8',
                                                  'message': {'role': 'user', 'content': '<command-name>/clear</command-name>'}},
             ('command_output', None)),
            ('its output, a third time', {'type': 'system', 'subtype': 'local_command', 'uuid': 'w3', 'parentUuid': 'w2',
                                          'content': '<local-command-stdout></local-command-stdout>'}, ('command_output', None)),
            ('another, with no promptIds at all', {'type': 'user', 'uuid': 'w4', 'parentUuid': 'w3', 'isMeta': True,
                                                   'message': {'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'}},
             ('command', None)),
            ('its name, no promptId', {'type': 'user', 'uuid': 'w5', 'parentUuid': 'w4',
                                       'message': {'role': 'user', 'content': '<command-name>/clear</command-name>'}},
             ('command_output', None)),
            # A caveat recorded before a boundary pairs with nothing the compaction stored after it, by promptId or link.
            ('a caveat, then a compaction', {'type': 'user', 'uuid': 'y1', 'parentUuid': 'w5', 'promptId': 'p9', 'isMeta': True,
                                             'message': {'role': 'user', 'content': '<local-command-caveat>Caveat</local-command-caveat>'}},
             ('command', None)),
            ('its boundary', {'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'b2', 'logicalParentUuid': 'y1'},
             ('compaction', None)),
            ('a name row it stored that could pair with that caveat', {'type': 'user', 'uuid': 'y2', 'parentUuid': 'y1', 'promptId': 'p9',
                                                                      'message': {'role': 'user', 'content': '<command-name>/reload-plugins</command-name>'}},
             ('compaction', None)),
            # A firing right after those stored rows, the compaction's span still open: still a prompt of its own.
            ('a firing after them', {'type': 'system', 'subtype': 'scheduled_task_fire', 'uuid': 'y3', 'parentUuid': 'y2',
                                     'content': 'Running scheduled task'}, ('meta', None)),
            ('its hidden prompt', {'type': 'user', 'uuid': 'y4', 'parentUuid': 'y3', 'promptId': 'py4', 'isMeta': True,
                                   'message': {'role': 'user', 'content': 'Look at the build.'}}, ('prompt', 'schedule')),
            ('a title', {'type': 'ai-title', 'aiTitle': 'x'}, ('meta', None)),
            # Prompts Claude answers in one turn (2.1.358, two typed during /compact): the same turnPosition, and the
            # second hangs on the first through injected and meta rows only. The second joins the first's turn.
            ('a prompt queued during /compact', {'type': 'user', 'uuid': 'j1', 'parentUuid': 'y2', 'promptId': 'pj1', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 4, 'turnIndex': 5}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('its reminder', {'type': 'attachment', 'uuid': 'j2', 'parentUuid': 'j1', 'attachment': {'type': 'total_tokens_reminder'}},
             ('injected', None)),
            ('a queue row between', {'type': 'queue-operation'}, ('meta', None)),
            ('one queued with it', {'type': 'user', 'uuid': 'j3', 'parentUuid': 'j2', 'promptId': 'pj3', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 4, 'turnIndex': 5}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('mid_turn', 'human')),
            ('the one reply', {'type': 'assistant', 'uuid': 'j4', 'parentUuid': 'j3', 'message': {'id': 'm9', 'content': [],
                              'stop_reason': 'end_turn', 'usage': {'input_tokens': 1, 'output_tokens': 1}}}, ('response', None)),
            ('its end', {'type': 'system', 'subtype': 'turn_duration', 'uuid': 'j5', 'parentUuid': 'j4'}, ('meta', None)),
            # 2.1.347 answered each: the next one has its own position, after the reply.
            ('the next, answered on its own', {'type': 'user', 'uuid': 'j6', 'parentUuid': 'j5', 'promptId': 'pj6', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 5, 'turnIndex': 6}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            # The same position, but an interruption, a turn end or no link at all (a rewind) between keeps them apart.
            ('a prompt, then an Esc', {'type': 'user', 'uuid': 'j7', 'parentUuid': 'j6', 'promptId': 'pj7', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 6, 'turnIndex': 7}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('the interruption', {'type': 'user', 'uuid': 'j8', 'parentUuid': 'j7', 'message': {'role': 'user', 'content': [
                {'type': 'text', 'text': '[Request interrupted by user]'}]}}, ('injected', None)),
            ('the same position under it', {'type': 'user', 'uuid': 'j9', 'parentUuid': 'j8', 'promptId': 'pj9', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 6, 'turnIndex': 7}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('a prompt that ended with no reply', {'type': 'user', 'uuid': 'j10', 'parentUuid': 'j9', 'promptId': 'pj10', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 7, 'turnIndex': 8}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('its end, with no reply', {'type': 'system', 'subtype': 'turn_duration', 'uuid': 'j11', 'parentUuid': 'j10'}, ('meta', None)),
            ('the same position after that end', {'type': 'user', 'uuid': 'j12', 'parentUuid': 'j11', 'promptId': 'pj12', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 7, 'turnIndex': 8}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('a prompt rewound', {'type': 'user', 'uuid': 'j13', 'parentUuid': 'j12', 'promptId': 'pj13', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 8, 'turnIndex': 9}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('another in its place, the same position', {'type': 'user', 'uuid': 'j14', 'parentUuid': 'j12', 'promptId': 'pj14', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 8, 'turnIndex': 9}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            # Background tasks' notices delivered together (2.1.310): one turn too.
            ('a task notice', {'type': 'user', 'uuid': 'j15', 'parentUuid': 'j14', 'promptId': 'pj15', 'origin': {'kind': 'task-notification'}, 'turnPosition': {'promptIndex': 9, 'turnIndex': 10}, 'message': {'role': 'user', 'content': 'done'}}, ('prompt', 'task-notification')),
            ('another, delivered with it', {'type': 'user', 'uuid': 'j16', 'parentUuid': 'j15', 'promptId': 'pj16', 'origin': {'kind': 'task-notification'}, 'turnPosition': {'promptIndex': 9, 'turnIndex': 10}, 'message': {'role': 'user', 'content': 'done'}}, ('mid_turn', 'task-notification')),
            ('a third', {'type': 'user', 'uuid': 'j17', 'parentUuid': 'j16', 'promptId': 'pj17', 'origin': {'kind': 'task-notification'}, 'turnPosition': {'promptIndex': 9, 'turnIndex': 10}, 'message': {'role': 'user', 'content': 'done'}}, ('mid_turn', 'task-notification')),
            # Linked the same way but with a position of its own: answered on its own. With none (after a plugin's
            # compaction, or Claude before 2.1.285), how it hangs decides: one turn.
            ('a prompt', {'type': 'user', 'uuid': 'j18', 'parentUuid': 'j17', 'promptId': 'pj18', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 10, 'turnIndex': 11}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('one under it, its own position', {'type': 'user', 'uuid': 'j19', 'parentUuid': 'j18', 'promptId': 'pj19', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 11, 'turnIndex': 12}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('one under that, with no position', {'type': 'user', 'uuid': 'j20', 'parentUuid': 'j19', 'promptId': 'pj20', 'origin': {'kind': 'human'}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('mid_turn', 'human')),
            # The same position, but hanging on the first prompt through its reply: answered on its own.
            ('a prompt answered', {'type': 'user', 'uuid': 'j21', 'parentUuid': 'j20', 'promptId': 'pj21', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 12, 'turnIndex': 13}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('its reply', {'type': 'assistant', 'uuid': 'j22', 'parentUuid': 'j21', 'message': {'id': 'm10', 'content': [],
                          'stop_reason': 'end_turn', 'usage': {'input_tokens': 1, 'output_tokens': 1}}}, ('response', None)),
            ('the same position under that reply', {'type': 'user', 'uuid': 'j23', 'parentUuid': 'j22', 'promptId': 'pj23', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 12, 'turnIndex': 13}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('its reply too', {'type': 'assistant', 'uuid': 'j24', 'parentUuid': 'j23', 'message': {'id': 'm12', 'content': [],
                              'stop_reason': 'end_turn', 'usage': {'input_tokens': 1, 'output_tokens': 1}}}, ('response', None)),
            # A scheduled task's firing: its prompt hangs on the fire row, and Claude answers it in a turn of its own.
            ('a fire row', {'type': 'system', 'subtype': 'scheduled_task_fire', 'uuid': 'f1', 'parentUuid': 'j24', 'content': 'Running scheduled task'}, ('meta', None)),
            ('its prompt, hidden, no position (2.1.299 to 2.1.347)', {'type': 'user', 'uuid': 'f2', 'parentUuid': 'f1', 'promptId': 'pf2', 'isMeta': True, 'message': {'role': 'user', 'content': 'Look at the build.'}}, ('prompt', 'schedule')),
            ('the reply to it', {'type': 'assistant', 'uuid': 'f3', 'parentUuid': 'f2', 'message': {'id': 'm11', 'content': [], 'stop_reason': 'end_turn', 'usage': {'input_tokens': 1, 'output_tokens': 1}}}, ('response', None)),
            ('another firing', {'type': 'system', 'subtype': 'scheduled_task_fire', 'uuid': 'f4', 'parentUuid': 'f3', 'content': 'Running scheduled task'}, ('meta', None)),
            ('its prompt, hidden, a position of its own (2.1.358)', {'type': 'user', 'uuid': 'f5', 'parentUuid': 'f4', 'promptId': 'pf5', 'isMeta': True, 'turnPosition': {'promptIndex': 14, 'turnIndex': 15}, 'message': {'role': 'user', 'content': 'Look at the build.'}}, ('prompt', 'schedule')),
            ('a firing whose prompt is a visible /loop command message (2.1.347)', {'type': 'system', 'subtype': 'scheduled_task_fire', 'uuid': 'f6', 'parentUuid': 'f5', 'content': 'Running scheduled task'}, ('meta', None)),
            ('that message', {'type': 'user', 'uuid': 'f7', 'parentUuid': 'f6', 'promptId': 'pf7', 'turnPosition': {'promptIndex': 15, 'turnIndex': 16},
                              'message': {'role': 'user', 'content': '<command-message>loop</command-message>'}}, ('prompt', 'schedule')),
            ('a firing into the running turn', {'type': 'system', 'subtype': 'scheduled_task_fire', 'uuid': 'f8', 'parentUuid': 'f7', 'content': 'Running scheduled task'}, ('meta', None)),
            ('its prompt, with that turn\'s position', {'type': 'user', 'uuid': 'f9', 'parentUuid': 'f8', 'promptId': 'pf9', 'isMeta': True, 'turnPosition': {'promptIndex': 15, 'turnIndex': 16}, 'message': {'role': 'user', 'content': 'Look at the build.'}}, ('mid_turn', 'schedule')),
            ('a firing no prompt hangs on', {'type': 'system', 'subtype': 'scheduled_task_fire', 'uuid': 'f10', 'parentUuid': 'f9', 'content': 'Running scheduled task'}, ('meta', None)),
            ('a hidden row under something else', {'type': 'user', 'uuid': 'f11', 'parentUuid': 'f9', 'promptId': 'pf11', 'isMeta': True, 'message': {'role': 'user', 'content': 'Look at the build.'}}, ('injected', None)),
            ('a typed prompt under it, not under the fire row', {'type': 'user', 'uuid': 'f12', 'parentUuid': 'f11', 'promptId': 'pf12', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 16, 'turnIndex': 17}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            # After a plugin's compaction Claude numbers no turn (2.1.358), and before 2.1.285 it never did. A prompt that
            # hangs on the one before through injected and meta rows only was stored before any answer: both went in one
            # request, and one reply answers them. mv2's messages delivered together are most of these.
            ('the answer to it', {'type': 'assistant', 'uuid': 's0', 'parentUuid': 'f12', 'message': {'id': 'm13', 'content': [], 'stop_reason': 'end_turn', 'usage': {'input_tokens': 1, 'output_tokens': 1}}}, ('response', None)),
            ('and its end', {'type': 'system', 'subtype': 'turn_duration', 'uuid': 's1', 'parentUuid': 's0'}, ('meta', None)),
            ('an mv2 message, no position', {'type': 'user', 'uuid': 's2', 'parentUuid': 's1', 'promptId': 'ps2', 'origin': {'kind': 'plugin'}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'plugin')),
            ('a reminder under it', {'type': 'attachment', 'uuid': 's3', 'parentUuid': 's2', 'attachment': {'type': 'total_tokens_reminder'}}, ('injected', None)),
            ('another delivered with it', {'type': 'user', 'uuid': 's4', 'parentUuid': 's3', 'promptId': 'ps4', 'origin': {'kind': 'plugin'}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('mid_turn', 'plugin')),
            ('the reply to both', {'type': 'assistant', 'uuid': 's5', 'parentUuid': 's4', 'message': {'id': 'm14', 'content': [], 'stop_reason': 'end_turn', 'usage': {'input_tokens': 1, 'output_tokens': 1}}}, ('response', None)),
            ('the end of both', {'type': 'system', 'subtype': 'turn_duration', 'uuid': 's6', 'parentUuid': 's5'}, ('meta', None)),
            ('a prompt from before 2.1.285', {'type': 'user', 'uuid': 's7', 'parentUuid': 's6', 'promptId': 'ps7', 'version': '2.1.280', 'origin': {'kind': 'human'}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('one queued under it', {'type': 'user', 'uuid': 's8', 'parentUuid': 's7', 'promptId': 'ps8', 'version': '2.1.280', 'origin': {'kind': 'human'}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('mid_turn', 'human')),
            ('the reply to those', {'type': 'assistant', 'uuid': 's9', 'parentUuid': 's8', 'message': {'id': 'm15', 'content': [], 'stop_reason': 'end_turn', 'usage': {'input_tokens': 1, 'output_tokens': 1}}}, ('response', None)),
            ('the end of those', {'type': 'system', 'subtype': 'turn_duration', 'uuid': 's10', 'parentUuid': 's9'}, ('meta', None)),
            # A background task's notice Claude didn't answer before the person typed (2.1.306 to 2.1.335): one turn that
            # opens with the notice, the person's prompt in it with its own source.
            ('a notice, unanswered', {'type': 'user', 'uuid': 's11', 'parentUuid': 's10', 'promptId': 'ps11', 'version': '2.1.330', 'origin': {'kind': 'task-notification'}, 'message': {'role': 'user', 'content': '<task-notification>'}}, ('prompt', 'task-notification')),
            ('a prompt typed under it', {'type': 'user', 'uuid': 's12', 'parentUuid': 's11', 'promptId': 'ps12', 'version': '2.1.330', 'origin': {'kind': 'human'}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('mid_turn', 'human')),
            ('the one answer', {'type': 'assistant', 'uuid': 's13', 'parentUuid': 's12', 'message': {'id': 'm16', 'content': [], 'stop_reason': 'end_turn', 'usage': {'input_tokens': 1, 'output_tokens': 1}}}, ('response', None)),
            # A session a newer Claude went on with: the joined prompt has a position, and one under it with another is apart.
            ('an unnumbered prompt', {'type': 'user', 'uuid': 's14', 'parentUuid': 's13', 'promptId': 'ps14', 'origin': {'kind': 'human'}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
            ('one numbered under it', {'type': 'user', 'uuid': 's15', 'parentUuid': 's14', 'promptId': 'ps15', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 20, 'turnIndex': 21}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('mid_turn', 'human')),
            ('one under that with another position', {'type': 'user', 'uuid': 's16', 'parentUuid': 's15', 'promptId': 'ps16', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 21, 'turnIndex': 22}, 'message': {'role': 'user', 'content': 'Go on.'}}, ('prompt', 'human')),
        ]
        self.write([row for _, row, _ in rows])
        index, analysis = self.read()
        for (name, _, expected), got in zip(rows, analysis.labels):
            with self.subTest(name):
                self.assertEqual(got, expected)
        ends = [name for (name, _, _), item in zip(rows, index.entries) if t.ends_turn(item)]
        # an Esc usually writes no turn_duration
        self.assertEqual(ends, ['interruption', 'turn end', 'its end', 'the interruption', 'its end, with no reply', 'and its end',
                               'the end of both', 'the end of those'])
        # Claude carries a turn's position across a compaction: a file cleaned up to the boundary labels as the whole does.
        cut = next(i for i, (name, _, _) in enumerate(rows) if name == 'its boundary')
        self.assertEqual(t.labels(index.entries[cut:]), list(analysis.labels[cut:]))
        across = [{'type': 'user', 'uuid': 'k1', 'promptId': 'k', 'origin': {'kind': 'human'}, 'turnPosition': {'promptIndex': 3, 'turnIndex': 4},
                   'message': {'role': 'user', 'content': 'Before'}},
                  {'type': 'system', 'subtype': 'scheduled_task_fire', 'uuid': 'k0', 'parentUuid': 'k1', 'content': 'Running scheduled task'},
                  {'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'k2', 'logicalParentUuid': 'k1'},
                  {'type': 'user', 'uuid': 'k3', 'parentUuid': 'k1', 'promptId': 'l', 'origin': {'kind': 'human'},
                   'turnPosition': {'promptIndex': 3, 'turnIndex': 4}, 'message': {'role': 'user', 'content': 'After'}},
                  {'type': 'user', 'uuid': 'k4', 'parentUuid': 'k0', 'promptId': 'm', 'isMeta': True, 'message': {'role': 'user', 'content': 'Look'}}]
        entries = [t.entry(0, (json.dumps(row) + '\n').encode()) for row in across]
        # A prompt hanging on one from before the boundary (a rewind across the compaction leaves it so) joins it by its
        # link, as Claude sends both; a firing before the boundary gives nothing after it its prompt.
        self.assertEqual(t.labels(entries)[3:], [('mid_turn', 'human'), ('injected', None)])
        # A rewind onto a prompt nobody answered: the original holds the branch it left in between, its fork only the
        # history. The links decide alike in both, whatever file order last opened, with Claude's positions or none.
        for numbered in (True, False):
            at = lambda n: {'turnPosition': {'promptIndex': n, 'turnIndex': n}} if numbered else {}
            said = lambda ref, parent, n: {'type': 'user', 'uuid': ref, 'parentUuid': parent, 'promptId': 'p' + ref,
                                           'origin': {'kind': 'human'}, 'message': {'role': 'user', 'content': 'Go'}, **at(n)}
            original = [said('r0', None, 1), {'type': 'attachment', 'uuid': 'r1', 'parentUuid': 'r0', 'attachment': {'type': 'total_tokens_reminder'}},
                        said('r2', 'r1', 2), {'type': 'assistant', 'uuid': 'r3', 'parentUuid': 'r2', 'message': {
                            'id': 'mr', 'content': [], 'stop_reason': 'end_turn', 'usage': {'input_tokens': 1, 'output_tokens': 1}}},
                        said('r4', 'r1', 1)]
            read = lambda rows: t.labels([t.entry(0, (json.dumps(row) + '\n').encode()) for row in rows])[-1]
            with self.subTest(numbered=numbered):
                self.assertEqual((read(original), read([original[0], original[1], original[4]])), (('mid_turn', 'human'),) * 2)
        # The rows a boundary keeps, written after it (Claude's fork, mv2's writer): a kept firing's prompt is a copy,
        # a hidden row as before the firing rule, not a firing that opens a turn.
        entries = [t.entry(0, (json.dumps(row) + '\n').encode()) for row in self.kept_firing()]
        self.assertEqual(t.labels(entries)[3], ('injected', None))
        # A real firing after such a boundary, its prompt in no kept list, is still a turn of its own.
        later = [{'type': 'assistant', 'uuid': 'c5', 'parentUuid': 'c4', 'message': {'id': 'mc', 'content': [], 'stop_reason': 'end_turn',
                                                                                    'usage': {'input_tokens': 1, 'output_tokens': 1}}},
                 {'type': 'system', 'subtype': 'scheduled_task_fire', 'uuid': 'c6', 'parentUuid': 'c5', 'content': 'Running scheduled task'},
                 {'type': 'user', 'uuid': 'c7', 'parentUuid': 'c6', 'promptId': 'pc7', 'isMeta': True, 'message': {'role': 'user', 'content': 'Look'}}]
        entries = [t.entry(0, (json.dumps(row) + '\n').encode()) for row in [*self.kept_firing(), *later]]
        self.assertEqual(t.labels(entries)[-1], ('prompt', 'schedule'))
        # A ! command's input ends a span where the boundary names its kept rows, unless it is one of them; the
        # compaction's own rows after the kept ones (re-injected context) stay in the span. A boundary that names none,
        # a tree compaction's install, keeps its copies of earlier ! inputs.
        shell = lambda ref, parent: {'type': 'user', 'uuid': ref, 'parentUuid': parent, 'promptId': 'p' + ref,
                                     'message': {'role': 'user', 'content': '<bash-input>ls</bash-input>'}}
        CAVEAT = '<local-command-caveat>Caveat: the messages below were generated by the user while running local commands.</local-command-caveat>'
        caveat = lambda ref, parent: {'type': 'user', 'uuid': ref, 'parentUuid': parent, 'promptId': 'p' + ref, 'isMeta': True,
                                      'message': {'role': 'user', 'content': CAVEAT}}
        named = lambda ref, kept: {'type': 'system', 'subtype': 'compact_boundary', 'uuid': ref, 'logicalParentUuid': 'n0',
                                   **({'compactMetadata': {'preservedMessages': {'uuids': kept}}} if kept else {})}
        cases = {
            'after the kept rows and the context it re-injects': (
                [named('n1', ['n2', 'n3']), {'type': 'user', 'uuid': 'n2', 'parentUuid': 'n1', 'promptId': 'pn2',
                                              'message': {'role': 'user', 'content': 'Look'}},
                 {'type': 'assistant', 'uuid': 'n3', 'parentUuid': 'n2', 'message': {'id': 'mn', 'content': []}},
                 {'type': 'attachment', 'uuid': 'n4', 'parentUuid': 'n3', 'attachment': {'type': 'environment'}},
                 {'type': 'user', 'uuid': 'n6', 'parentUuid': 'n4', 'promptId': 'pn6', 'message': {'role': 'user', 'content': 'x'}},
                 shell('n5', 'n6')], ['compaction', 'compaction', 'compaction', 'injected', 'compaction', 'prompt']),
            'a kept copy of one': ([named('n1', ['n2']), shell('n2', 'n1')], ['compaction', 'compaction']),
            'a tree compaction\'s installed copy of one': ([named('n1', None), shell('n2', 'n1')], ['compaction', 'compaction']),
            # A ! command typed after a typed /compact a plugin answered hangs on the echo's caveat; in a fork the echo's
            # name and output rows, which end the span in file order, are off the history (0787ab35, history only).
            'on the caveat of the compaction\'s own /compact, in a fork': (
                [named('n1', None), {'type': 'user', 'uuid': 'n2', 'parentUuid': 'n1', 'message': {'role': 'user', 'content': 'Summary'}},
                 caveat('n3', 'n2'), shell('n4', 'n3')], ['compaction', 'compaction', 'command', 'prompt']),
            'an installed copy of one on a copied caveat': (
                [named('n1', None), {'type': 'user', 'uuid': 'n2', 'parentUuid': 'n1', 'promptId': 'pn2',
                                     'message': {'role': 'user', 'content': CAVEAT}}, shell('n3', 'n2')],
                [None, None, 'compaction']),
            'one that hangs elsewhere after such a caveat': (
                [named('n1', None), caveat('n2', 'n1'), shell('n3', 'n1')], [None, None, 'compaction']),
            'a kept copy of one on a kept caveat': (
                [named('n1', ['n2', 'n3']), caveat('n2', 'n1'), shell('n3', 'n2')], [None, None, 'compaction']),
        }
        for name, (rows, expected) in cases.items():
            with self.subTest(name):
                entries = [t.entry(0, (json.dumps(row) + '\n').encode()) for row in rows]
                # None: a row the case doesn't decide (only the ! input's label is the point there)
                self.assertEqual([want and label for (label, _), want in zip(t.labels(entries), expected)], expected)

    def test_the_history_follows_claudes_links(self):
        """The history decides which rows a plugin reads as the conversation; fragile because Claude's links are
        loose: a rewind leaves a branch behind, parallel results branch off their own calls, a boundary links past the
        typed /compact row, and a gap behind Claude's own compaction must start at its summary, not be reported: its
        summary may sit under the turn's attachment rows, and an automatic compaction's boundary links forward."""
        def user(uuid, parent, text, **more):
            return {'type': 'user', 'uuid': uuid, 'parentUuid': parent, 'message': {'role': 'user', 'content': text}, **more}
        call = lambda uuid, parent, ids, mid: {'type': 'assistant', 'uuid': uuid, 'parentUuid': parent, 'message': {
            'id': mid, 'content': [{'type': 'tool_use', 'id': i} for i in ids], 'usage': {'output_tokens': 1}}}
        result = lambda uuid, parent, answers: {'type': 'user', 'uuid': uuid, 'parentUuid': parent, 'toolUseResult': {},
                                                'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': answers}]}}
        rows = [user('u1', None, 'Start', origin={'kind': 'human'}, promptId='p1', timestamp='2026-10-25T10:00:00Z'),
                call('a1', 'u1', ['c1', 'c2'], 'm1'),
                result('r1', 'a1', 'c1'), result('r2', 'a1', 'c2'),             # parallel: r1 branches off its own call
                user('old', 'r2', 'Abandoned branch', origin={'kind': 'human'}, promptId='p2', timestamp='2026-10-25T10:01:00Z'),
                user('new', 'r2', 'Rewound to here', origin={'kind': 'human'}, promptId='p3', timestamp='2026-10-25T10:02:00Z'),
                user('typed', 'new', '/compact', promptId='p4', timestamp='2026-10-25T10:03:00Z'),
                {'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'b1', 'logicalParentUuid': 'new',
                 'timestamp': '2026-10-25T10:04:00Z'},
                user('after', 'b1', 'Next', origin={'kind': 'human'}, promptId='p5', timestamp='2026-10-25T10:05:00Z')]
        rows.insert(5, {'type': 'api-request', 'note': 'for the abandoned branch'})  # right after 'old'
        rows.append({'type': 'last-prompt', 'note': 'after the newest row'})
        self.write(rows)
        index, analysis = self.read()
        refs = [index.entries[i].ref for i in analysis.history.rows]
        # A row without a ref follows the branch of the row before it: the one after 'old' is abandoned with it.
        self.assertEqual(refs, ['u1', 'a1', 'r1', 'r2', 'new', 'typed', 'b1', 'after', None])
        self.assertEqual(index.entries[analysis.history.rows[-1]].kind, 'last-prompt')
        self.assertEqual((analysis.history.tip, analysis.history.gap), ('after', None))
        # A tip names the branch only the live session knows is current, right after a rewind.
        _, tipped = self.read(tip='old')
        self.assertEqual([index.entries[i].kind for i in tipped.history.rows][-2:], ['user', 'api-request'])  # 'old', then its row
        # Claude's own compaction (GitHub issue #40): its summary is under the boundary, or under the attachment
        # rows a compaction run as a turn starts stores between them (seen on 2.1.319 and 2.1.322), never under a
        # message row; an automatic compaction's boundary links to a row stored after its summary, which a read can
        # catch as the newest row (the reviewer's prefix of a real 2.1.322 transcript).
        boundary = lambda logical: {'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'b2', 'logicalParentUuid': logical,
                                    'compactMetadata': {'preservedMessages': {'uuids': ['kept']}}}
        attach = lambda uuid, parent, kind, **more: {'type': 'attachment', 'uuid': uuid, 'parentUuid': parent,
                                                     'attachment': {'type': kind, **more}}
        between = [attach('i1', 'b2', 'instructions'), attach('i2', 'i1', 'session_context'), attach('i3', 'i2', 'date')]
        summary = lambda parent: user('summary', parent, 'Summary of earlier work', isCompactSummary=True)
        later = lambda parent: user('later', parent, 'Go on', origin={'kind': 'human'}, promptId='p9')
        cases = [  # (case, rows, the history's refs, gap, summary)
            ('a gap behind it, the summary under the boundary',
             [user('kept', 'missing', 'Kept verbatim'), boundary('kept'), summary('b2'), later('summary')],
             ['b2', 'summary', 'kept', 'later'], None, 'summary'),
            ('a gap behind it, attachment rows between',
             [user('kept', 'missing', 'Kept verbatim'), boundary('kept'), *between, summary('i3'), later('summary')],
             ['b2', 'i1', 'i2', 'i3', 'summary', 'kept', 'later'], None, 'summary'),
            ('no gap: the boundary links to a row after its summary',
             [user('start', None, 'Read it', origin={'kind': 'human'}, promptId='p1'), user('kept', 'start', 'Kept verbatim'),
              boundary('tail'), *between, summary('i3'), attach('tail', 'summary', 'total_tokens_reminder'), later('tail')],
             ['b2', 'i1', 'i2', 'i3', 'summary', 'kept', 'tail', 'later'], None, 'summary'),
            ('read before a row hangs off the one the boundary links to: still the newest',
             [user('start', None, 'Read it', origin={'kind': 'human'}, promptId='p1'), user('kept', 'start', 'Kept verbatim'),
              boundary('tail'), *between, summary('i3'), attach('tail', 'summary', 'total_tokens_reminder')],
             ['b2', 'i1', 'i2', 'i3', 'summary', 'kept', 'tail'], None, 'summary'),
            ('no gap: the history goes on across it',
             [user('start', None, 'Read it', origin={'kind': 'human'}, promptId='p1'), boundary('start'), *between,
              summary('i3'), later('summary')],
             ['start', 'b2', 'i1', 'i2', 'i3', 'summary', 'later'], None, None),
            ('a message row between: not its summary, the gap is reported',
             [user('kept', 'missing', 'Kept verbatim'), boundary('kept'),
              user('typed', 'b2', 'Something else', origin={'kind': 'human'}, promptId='p2'), summary('typed'), later('summary')],
             ['kept', 'b2', 'typed', 'summary', 'later'], 'missing', None)]
        for case, rows, refs, gap, named in cases:
            with self.subTest(case):
                self.write(rows)
                index, analysis = self.read()
                self.assertEqual([index.entries[i].ref for i in analysis.history.rows], refs)
                self.assertEqual((analysis.history.gap, analysis.history.summary), (gap, named))
        # An idle or automatic compaction keeps the end of the last turn (preservedMessages, Claude 2.1.323): the kept
        # rows keep their old parents before the boundary, and the live session holds them after Claude's summary.
        # GOAT reads from the live session's last message, the kept reply; read from its old parents, the boundary
        # and the summary were missing, and GOAT refused every tree compaction of the session (compaction, 2026-11-13).
        keeps = lambda uuid, logical, kept: {'type': 'system', 'subtype': 'compact_boundary', 'uuid': uuid,
                                             'logicalParentUuid': logical,
                                             'compactMetadata': {'preservedMessages': {'uuids': kept, 'allUuids': kept}}}
        note = lambda uuid, parent: user(uuid, parent, 'Summary of earlier work', isCompactSummary=True)
        start = [user('start', None, 'Read it', origin={'kind': 'human'}, promptId='p1'),
                 call('k1', 'start', [], 'm1'), call('k2', 'k1', [], 'm2')]
        idle = [*start, keeps('b4', 'k2', ['k1', 'k2']), note('s4', 'b4'), attach('i4', 's4', 'date'),
                user('rewound', 'i4', 'A turn the live session no longer holds', origin={'kind': 'human'}, promptId='p2')]
        tipped = [  # (case, rows, tip, the history's refs)
            ('a kept tip reads from the summary: the boundary, the summary and the kept rows, nothing stored after',
             idle, 'k2', ['start', 'b4', 's4', 'k1', 'k2']),
            ('the newest read has the kept rows right after the summary too',
             idle, None, ['start', 'b4', 's4', 'k1', 'k2', 'i4', 'rewound']),
            ('kept by two compactions in a row: both are on the history, and the rows follow the later one',
             [*start, keeps('b4', 'k2', ['k1', 'k2']), note('s4', 'b4'), keeps('b5', 'k2', ['k1', 'k2']), note('s5', 'b5')],
             'k2', ['start', 'b4', 's4', 'b5', 's5', 'k1', 'k2']),
            # A response's other block and a parallel result join after the walk; they must follow the summary too.
            ('kept blocks and parallel results the walk adds later come after the summary too',
             [user('start', None, 'Read it', origin={'kind': 'human'}, promptId='p1'), call('a1', 'start', ['c1'], 'm1'),
              call('a2', 'a1', ['c2'], 'm1'), result('r1', 'a2', 'c1'), result('r2', 'a1', 'c2'), call('k2', 'r2', [], 'm2'),
              keeps('b4', 'k2', ['a1', 'a2', 'r1', 'r2', 'k2']), note('s4', 'b4')],
             'k2', ['start', 'b4', 's4', 'a1', 'a2', 'r1', 'r2', 'k2']),
            ('a row two walked compactions kept follows the later summary',
             [*start[:2], keeps('b4', 'k1', ['k1']), note('s4', 'b4'), user('meta', 's4', 'Context', isMeta=True),
              keeps('b5', 'meta', ['k1']), note('s5', 'b5')],
             'k1', ['start', 'b4', 's4', 'meta', 'b5', 's5', 'k1']),
            ('a kept row off the old parent chain is on the history too: the live session holds it',
             [user('start', None, 'Read it', origin={'kind': 'human'}, promptId='p1'), call('k1', 'start', [], 'm1'),
              call('k2', 'start', [], 'm2'), keeps('b4', 'k2', ['k1', 'k2']), note('s4', 'b4')],
             'k2', ['start', 'b4', 's4', 'k1', 'k2']),
            ('a boundary without Claude\'s summary leaves the tip read as before',
             [*start, keeps('b4', 'k2', ['k1', 'k2']), user('s4', 'b4', 'Not a summary', origin={'kind': 'human'}, promptId='p3')],
             'k2', ['start', 'k1', 'k2'])]
        for case, rows, tip, refs in tipped:
            with self.subTest(case):
                self.write(rows)
                index, analysis = self.read(tip=tip)
                self.assertEqual([index.entries[i].ref for i in analysis.history.rows], refs)
                self.assertEqual((analysis.history.tip, analysis.history.gap), (tip or refs[-1], None))
        # "Summarize up to here" and "Summarize from here" in the rewind list (2.1.346, live): the first keeps the rows
        # from a prompt on, behind its summary; the second those before it, in front of the summary (its boundary is their
        # anchor). A rewind to a kept prompt hangs the next row on the kept row before it, whose old parents lead past the
        # boundary, and drops the kept rows after that.
        person = lambda uuid, parent: user(uuid, parent, uuid, origin={'kind': 'human'}, promptId=uuid)
        talk = [person('p1', None), call('a1', 'p1', [], 'm1'), person('p2', 'a1'), call('a2', 'p2', [], 'm2'),
                person('p3', 'a2'), call('a3', 'p3', [], 'm3')]
        upto = [*talk, keeps('b4', 'a1', ['p2', 'a2', 'p3', 'a3']), note('s4', 'b4')]
        first = keeps('b4', 'a2', ['p1', 'a1', 'p2', 'a2'])
        first['compactMetadata']['preservedMessages']['anchorUuid'] = 'b4'
        since = [*talk, first, note('s4', 'b4')]
        since5 = lambda link, kept, *count: [  # Claude names the earlier boundary as well
            {**keeps('b5', link, kept), 'compactMetadata': {'preservedMessages': {'anchorUuid': 'b5', 'uuids': kept},
                                                            **{'messagesSummarized': each for each in count}}},
            note('s5', 'b5')]
        typed = lambda uuid, parent: user(uuid, parent, '/compact', promptId=uuid)  # as 2.1.288 to 2.1.318 stored it
        kept4 = [*upto, person('n1', 's4'), call('x1', 'n1', [], 'm4')]  # a rewind to the first prompt that b4 kept
        rewinds = [  # (case, rows, the history's refs: a ~ marks those a later summary replaced, which the model has no more)
            ('a rewind to a later kept prompt: the summary, the kept rows before it and the new prompt',
             [*upto, person('new', 'a2')], ['p1', 'a1', 'b4', 's4', 'p2', 'a2', 'new']),
            ('a prompt after the last kept row keeps them all',
             [*upto, person('new', 'a3')], ['p1', 'a1', 'b4', 's4', 'p2', 'a2', 'p3', 'a3', 'new']),
            ('a rewind past a later compaction that kept none of them',
             [*upto, person('p4', 's4'), keeps('b5', 'p4', ['p4']), note('s5', 'b5'), person('new', 'a2')],
             ['p1', 'a1', 'b4', 's4', 'p2', 'a2', 'new']),
            ('kept rows whose anchor is the boundary come before the summary',
             [*since, person('new', 's4')], ['b4', 'p1', 'a1', 'p2', 'a2', 'p3~', 'a3~', 's4', 'new']),
            ('a rewind to one of those: the summary after them is gone too',
             [*since, person('new', 'a1')], ['b4', 'p1', 'a1', 'new']),
            ('summarized up to here twice: the later boundary links to a row the first one kept',
             [*upto, keeps('b5', 'a2', ['p3', 'a3']), note('s5', 'b5'), person('new', 'a3')],
             ['p1', 'a1', 'b4', 's4', 'p2', 'a2', 'b5', 's5', 'p3', 'a3', 'new']),
            ('rows a rewind dropped stay out, though an earlier compaction kept them too',
             [*upto, keeps('b5', 'a3', ['a2', 'p3', 'a3']), note('s5', 'b5'), person('new', 'a2')],
             ['p1', 'a1', 'b4', 's4', 'p2', 'b5', 's5', 'a2', 'new']),
            ('a rewind to right behind a summary that "from here" kept, with the rows that summary\'s compaction kept',
             [*upto, *since5('a2', ['b4', 's4', 'p2', 'a2']), person('new', 's4')], ['p1', 'a1', 'b5', 'b4', 's4', 'new']),
            ('"from here" after another compaction keeps that one\'s summary in front',
             [*upto, *since5('a2', ['b4', 's4', 'p2', 'a2']), person('new', 's5')],
             ['p1', 'a1', 'b5', 'b4', 's4', 'p2', 'a2', 'p3~', 'a3~', 's5', 'new']),
            ('"from here" at the first prompt that "up to here" kept',
             [*upto, *since5('s4', ['b4', 's4']), person('new', 's5')],
             ['p1', 'a1', 'b5', 'b4', 's4', 'p2~', 'a2~', 'p3~', 'a3~', 's5', 'new']),
            ('the same at the first prompt that another "from here" kept',
             [*since, *since5('b4', ['b4']), person('new', 's5')],
             ['b5', 'b4', 'p1~', 'a1~', 'p2~', 'a2~', 'p3~', 'a3~', 's4~', 's5', 'new']),
            ('a rewind to the first kept prompt, then "from here": the rows it names were left, and not the kept ones',
             [*kept4, person('n2', 'x1'), *since5('x1', ['b4', 's4', 'n1', 'x1']), person('new', 's5')],
             ['p1', 'a1', 'b5', 'b4', 's4', 'n1', 'x1', 'n2~', 's5', 'new']),
            ('"from here" right there: the count tells the new rows from the kept ones that a resume brings back',
             [*kept4, *since5('s4', ['b4', 's4'], 2), person('new', 's5')],
             ['p1', 'a1', 'b5', 'b4', 's4', 'n1~', 'x1~', 's5', 'new']),
            ('the same after a resume', [*kept4, *since5('s4', ['b4', 's4'], 6), person('new', 's5')],
             ['p1', 'a1', 'b5', 'b4', 's4', 'p2~', 'a2~', 'p3~', 'a3~', 'n1~', 'x1~', 's5', 'new']),
            ('a count too high there never takes a part of the new rows for the rest of the kept ones',
             [*kept4, person('n2', 'x1'), call('x2', 'n2', [], 'm5'), *since5('s4', ['b4', 's4'], 6), person('new', 's5')],
             ['p1', 'a1', 'b5', 'b4', 's4', 'n1~', 'x1~', 'n2~', 'x2~', 's5', 'new']),
            ('"from here" twice, the second one earlier: the first summary and what it replaced go with the rest',
             [*since, person('p4', 's4'), call('a4', 'p4', [], 'm4'), *since5('a1', ['b4', 'p1', 'a1'], 5), person('new', 's5')],
             ['b5', 'b4', 'p1', 'a1', 'p2~', 'a2~', 'p3~', 'a3~', 's4~', 'p4~', 'a4~', 's5', 'new']),
            ('"up to here" at a prompt that "from here" kept leaves its summary out, and the rows it replaced stay',
             [*since, person('p4', 's4'), call('a4', 'p4', [], 'm4'), keeps('b5', 'a1', ['p2', 'a2', 'p4', 'a4']),
              note('s5', 'b5'), person('new', 'a4')],
             ['b4', 'p1', 'a1', 'b5', 's5', 'p2', 'a2', 'p3~', 'a3~', 'p4', 'a4', 'new']),
            ('the same after two of them, where the second one kept the first summary',
             [*since, person('p4', 's4'), call('a4', 'p4', [], 'm4'), *since5('s4', ['b4', 'p1', 'a1', 'p2', 'a2', 's4']),
              person('p5', 's5'), keeps('b6', 'a1', ['p2', 'a2', 'p5']), note('s6', 'b6'), person('new', 'p5')],
             ['b5', 'b4', 'p1', 'a1', 'b6', 's6', 'p2', 'a2', 'p3~', 'a3~', 'p4~', 'a4~', 'p5', 'new']),
            ('a count that is no number counts as none', [*talk, *since5('a1', ['p1', 'a1'], 'two'), person('new', 's5')],
             ['b5', 'p1', 'a1', 'p2~', 'a2~', 'p3~', 'a3~', 's5', 'new']),
            ('the count is lower than the rows: the newest ones were rewound, and nothing was sent after that',
             [*talk, *since5('a1', ['p1', 'a1'], 2), person('new', 's5')], ['b5', 'p1', 'a1', 'p2~', 'a2~', 's5', 'new']),
            ('a rewind like that to a message sent in the middle of a turn',
             [*talk[:4], attach('q1', 'a2', 'queued_command', commandMode='prompt'), call('a3', 'q1', [], 'm3'),
              *since5('a1', ['p1', 'a1'], 2), person('new', 's5')], ['b5', 'p1', 'a1', 'p2~', 'a2~', 's5', 'new']),
            ('a /compact that failed was rewound too, and is no row of this summary',
             [*talk[:4], typed('c1', 'a2'), *since5('a1', ['p1', 'a1'], 2), person('new', 's5')],
             ['b5', 'p1', 'a1', 'p2~', 'a2~', 's5', 'new']),
            ('a prompt typed while a tool ran is stored before its result, which "from here" at that prompt kept',
             [person('p1', None), call('a1', 'p1', ['c1'], 'm1'), person('p2', 'a1'), result('r1', 'a1', 'c1'), call('a2', 'p2', [], 'm2'),
              *since5('r1', ['p1', 'a1', 'r1'], 2), person('new', 's5')], ['b5', 'p1', 'a1', 'r1', 'p2~', 'a2~', 's5', 'new']),
            ('that prompt rewound, and nothing sent after it: the result is still one of the replaced rows',
             [*talk[:2], person('p2', 'a1'), call('a2', 'p2', ['c1'], 'm2'), person('p3', 'a2'), person('p4', 'p3'), result('r1', 'a2', 'c1'),
              call('a3', 'p4', [], 'm3'), *since5('a1', ['p1', 'a1'], 3), person('new', 's5')],
             ['b5', 'p1', 'a1', 'p2~', 'a2~', 'r1~', 's5', 'new']),
            ('a count that is too high: Claude counts progress it never stores',
             [*talk, *since5('a1', ['p1', 'a1'], 7), person('new', 's5')],
             ['b5', 'p1', 'a1', 'p2~', 'a2~', 'p3~', 'a3~', 's5', 'new']),
            ('"from here" at the first message keeps no row, and its boundary links to none',
             [*talk, {**keeps('b4', None, []), 'compactMetadata': {'messagesSummarized': 6}}, note('s4', 'b4'), person('new', 's4')],
             ['p1', 'a1', 'p2', 'a2', 'p3', 'a3', 'b4', 's4', 'new']),
            ('a rewind to the first prompt "from here" kept: a resume brings the kept rows back, behind their boundary',
             [*since, person('new', 'b4')], ['b4', 'p1', 'a1', 'p2', 'a2', 'new']),
            ('an old typed /compact row stays with the boundary that answered it, which a rewind left',
             [*talk[:2], typed('c1', 'a1'), keeps('b4', 'a1', []), note('s4', 'b4'), keeps('b5', 'a1', []), note('s5', 'b5'),
              person('new', 's5')], ['p1', 'a1', 'b5', 's5', 'new']),
            ('a compaction right behind a summary that its kept rows come before: they were all left',
             [*since, keeps('b5', 's4', []), note('s5', 'b5'), person('new', 's5')],
             ['b4', 'p1', 'a1', 'p2', 'a2', 'p3~', 'a3~', 's4', 'b5', 's5', 'new']),
            ('up to the same prompt twice, with a rewind between: the row it dropped stays out',
             [*upto, person('n1', 'a2'), call('x1', 'n1', [], 'm4'), keeps('b5', 's4', ['p2', 'a2', 'n1', 'x1']),
              note('s5', 'b5'), person('new', 'x1')],
             ['p1', 'a1', 'b4', 's4', 'b5', 's5', 'p2', 'a2', 'n1', 'x1', 'new'])]
        for case, rows, refs in rewinds:
            with self.subTest(case):
                self.write(rows)
                index, analysis = self.read()
                replaced = {index.entries[i].ref for i in analysis.history.replaced}
                self.assertEqual([index.entries[i].ref + '~' * (index.entries[i].ref in replaced) for i in analysis.history.rows], refs)
                self.assertEqual((analysis.history.tip, analysis.history.gap), ('new', None))
                # In context from the latest boundary on, also where an older one that it kept comes after it.
                boundaries = [ref for ref in refs if ref.startswith('b')]
                begins = refs.index(max(boundaries)) if boundaries else 0
                self.assertEqual([index.entries[i].ref for i in analysis.history.rows if i in analysis.context],
                                 [ref for ref in refs[begins:] if not ref.endswith('~')])
                self.assertEqual(t.context_from(index.entries, analysis.history), begins)  # what core is told
        # With the oldest rows lost, a compaction whose summary the rewind dropped can't start the history for them.
        lost = [person('p1', 'lost'), *since[1:], person('new', 'a1')]
        for case, rows, refs, gap, named in [
            ('its boundary is no start: the gap is named', lost, ['b4', 'p1', 'a1', 'new'], 'lost', None),
            ('with its summary it is one, though the rows that replaced are there too: a gap would stop tree compaction for good',
             [*lost[:-1], person('new', 's4')], ['b4', 'p1', 'a1', 'p2', 'a2', 'p3', 'a3', 's4', 'new'], None, 's4'),
            ('a later one whose summary stands for them: what is left before it stays, since no rewind took it off',
             [*lost, call('x1', 'new', [], 'm4'), keeps('b5', 'x1', []), note('s5', 'b5'), person('last', 's5')],
             ['b4', 'p1', 'a1', 'new', 'x1', 'b5', 's5', 'last'], None, 's5'),
            ('the same with its parallel calls and their results, which the links pass by',
             [person('p1', 'lost'), call('a1', 'p1', ['c1'], 'm1'), call('a2', 'a1', ['c2'], 'm1'), result('r1', 'a1', 'c1'),
              result('r2', 'a2', 'c2'), person('p2', 'r1'), keeps('b5', 'p2', []), note('s5', 'b5'), person('last', 's5')],
             ['p1', 'a1', 'a2', 'r1', 'r2', 'p2', 'b5', 's5', 'last'], None, 's5'),
            ('two of Claude\'s own: the oldest one\'s summary is named, which stands for the missing rows alone',
             [keeps('b4', 'lost', []), note('s4', 'b4'), person('p2', 's4'), keeps('b5', 'p2', []), note('s5', 'b5'),
              person('last', 's5')], ['b4', 's4', 'p2', 'b5', 's5', 'last'], None, 's4')]:
            with self.subTest(case):
                self.write(rows)
                index, analysis = self.read()
                self.assertEqual([index.entries[i].ref for i in analysis.history.rows], refs)
                self.assertEqual((analysis.history.gap, analysis.history.summary), (gap, named))
        # A compaction that stores rows again, as GOAT's does, keeps their calls' IDs. Matched by the ID alone, its results
        # joined the history after a rewind to before it, as second results of calls made there.
        copy = {key: value for key, value in result('kr', 'k1', 'c1').items() if key != 'toolUseResult'}
        talk = [person('p1', None), call('a1', 'p1', ['c1', 'c2'], 'm1'), result('r1', 'a1', 'c1'), result('r2', 'r1', 'c2')]
        again = [*talk, keeps('b4', 'r2', []), user('k0', 'b4', 'What happened'), call('k1', 'k0', ['c1'], 'k'), copy]
        for case, rows, tip, refs in [
            ('a rewind to before the copies', [*again, person('new', 'r2')], None, ['p1', 'a1', 'r1', 'r2', 'new']),
            ('a tip there', again, 'r2', ['p1', 'a1', 'r1', 'r2']),
            ('with the copies, each has its own', again, None, ['p1', 'a1', 'r1', 'r2', 'b4', 'k0', 'k1', 'kr']),
            ('a result under another result, as a few stored sessions have them', again, 'a1', ['p1', 'a1', 'r1', 'r2']),
            ('a hook\'s row between a call and its result, on a branch beside the history',
             [*talk[:3], attach('h1', 'a1', 'hook_success'), result('r2', 'h1', 'c2'), person('new', 'r1')], None,
             ['p1', 'a1', 'r1', 'r2', 'new']),
            ('a result whose own row above it was never stored',
             [*talk[:2], result('r1', 'lost', 'c1'), person('new', 'a1')], None, ['p1', 'a1', 'r1', 'new']),
            ('the same on an abandoned branch, for a call nobody on the history made',
             [*talk, result('x', 'lost', 'c9'), person('new', 'r2')], None, ['p1', 'a1', 'r1', 'r2', 'new']),
            ('a result that is its own parent', [*talk, result('x', 'x', 'c1'), person('new', 'r2')], None, ['p1', 'a1', 'r1', 'r2', 'new'])]:
            with self.subTest(case):
                self.write(rows)
                index, analysis = self.read(tip=tip)
                self.assertEqual([index.entries[i].ref for i in analysis.history.rows], refs)
        with self.subTest('right after a rewind to a kept prompt, the tip is the kept row before it'):
            self.write(upto)
            index, analysis = self.read(tip='a2')
            self.assertEqual([index.entries[i].ref for i in analysis.history.rows], ['p1', 'a1', 'b4', 's4', 'p2', 'a2'])
        with self.subTest('a compaction that puts rows before ones already read raises the history version'):
            # Its boundary and summary come before the rows it kept: a reader taking the history as grown at its end
            # would skip them.
            self.write(start)
            _, before = self.read()
            with self.path.open('a') as handle:
                handle.write(''.join(json.dumps(row) + '\n' for row in (keeps('b4', 'k2', ['k1', 'k2']), note('s4', 'b4'))))
            index, after = self.read()
            self.assertEqual([index.entries[i].ref for i in after.history.rows], ['start', 'b4', 's4', 'k1', 'k2'])
            self.assertGreater(after.version, before.version)
            with self.path.open('a') as handle:
                handle.write(json.dumps(user('next', 's4', 'Go on', origin={'kind': 'human'}, promptId='p5')) + '\n')  # Claude chains on from the summary
            _, grown = self.read()
            self.assertEqual(grown.version, after.version)  # growing at the end keeps it
        with self.subTest("the newest leaf is the last stored, though an install's rows carry older timestamps"):
            # Read right after a tree compaction installed its rows, before Claude stores the next one: Claude's own
            # note from just before the boundary is a dead branch with a newer timestamp.
            self.write([user('start', None, 'Start', origin={'kind': 'human'}, promptId='p1', timestamp='2026-11-11T10:00:00Z'),
                        {'type': 'system', 'subtype': 'informational', 'uuid': 'note', 'parentUuid': 'start',
                         'timestamp': '2026-11-11T10:00:05Z'},
                        {'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'b3', 'logicalParentUuid': 'start',
                         'timestamp': '2026-11-11T10:00:05Z'},
                        user('installed', 'b3', 'Installed turn', timestamp='2026-11-11T10:00:04Z')])
            index, analysis = self.read()
            self.assertEqual([index.entries[i].ref for i in analysis.history.rows], ['start', 'b3', 'installed'])
        with self.subTest('a gap with no compaction is reported'):
            self.write([user('orphan', 'never-stored', 'After a failed write', origin={'kind': 'human'}, promptId='p1')])
            _, analysis = self.read()
            self.assertEqual(analysis.history.gap, 'never-stored')

    def test_pages_of_an_unchanged_transcript_share_one_view_and_check_only_the_deadline(self):
        """A read takes many pages of one transcript; fragile because a view kept across pages must never outlive a
        change to the file, and checking only the deadline inside a page must still stop a page that ran out of time."""
        user = lambda uuid, parent: {'type': 'user', 'uuid': uuid, 'parentUuid': parent,
                                     'message': {'role': 'user', 'content': 'x' * 40}}
        self.write([user(f'u{n}', f'u{n - 1}' if n else None) for n in range(20)])
        adapter, session = self.adapter(), self.session()
        view = adapter.transcript_view(session)
        self.assertIs(adapter.transcript_view(session), view)  # an unchanged transcript: the same view
        self.assertIsNot(adapter.transcript_view(session, tip='u5'), view)  # another tip: a view of its own
        with open(self.path, 'ab') as handle:
            handle.write((json.dumps(user('u20', 'u19')) + '\n').encode())
        grown = adapter.transcript_view(session)
        self.assertEqual((len(grown.rows), grown.tip), (21, 'u20'))
        text = self.path.read_bytes()
        self.path.write_bytes(text.replace(b'"u3"', b'"v3"', 1))  # same length, before the end: Claude rewrote it
        os.utime(self.path, ns=(self.path.stat().st_atime_ns, self.path.stat().st_mtime_ns + 1000))
        rewritten = adapter.transcript_view(session)
        self.assertIsNot(rewritten, grown)
        self.assertEqual(rewritten.rows[3].ref, 'v3')

        class Reader:
            def __init__(self, deadline):
                self.deadline, self.checks = deadline, 0

            def check(self):
                self.checks += 1
                if time.monotonic() >= self.deadline:
                    raise TimeoutError('deadline')
        reader = Reader(time.monotonic() + 60)
        adapter.transcript_bodies(session, rewritten, list(range(21)), max_bytes=1 << 20, reader=reader)
        self.assertEqual(reader.checks, 1)  # once before the page, not once per row
        clock = [0.0]

        def tick():  # time passes as the page reads its rows: the deadline runs out partway
            clock[0] += 1
            return clock[0]

        late = Reader(5)
        with patch.object(time, 'monotonic', tick), self.assertRaises(TimeoutError):
            adapter.transcript_bodies(session, rewritten, list(range(21)), max_bytes=1 << 20, reader=late)
        self.assertLess(clock[0], 21)  # stopped inside the page, not after it

    def test_a_position_finds_a_rewrite_and_usage_starts_over(self):
        """A cursor must notice when Claude rewrites the file in place; fragile because truncating at a tombstoned
        row keeps the inode, and a file that grows back past the old offset would otherwise read shifted rows as new,
        and usage would keep a removed response's tokens (reset on a same-inode rewrite from this commit on)."""
        response = lambda uuid, mid, tokens: {'type': 'assistant', 'uuid': uuid, 'message': {
            'id': mid, 'usage': {'input_tokens': tokens}}}
        first = [response('a', 'm1', 10), response('b', 'm2', 20), response('c', 'm3', 30)]
        self.write(first)
        index, analysis = self.read()
        before, version = [t.position_of(item) for item in index.entries], analysis.version
        self.assertEqual(sorted(index.responses), ['m1', 'm2', 'm3'])
        view = self.adapter().transcript_view(self.session())
        inode = self.path.stat().st_ino
        with open(self.path, 'r+b') as handle:  # tombstone m2: the rest moves up in place, then the file grows back
            handle.truncate(0)
            handle.write(''.join(json.dumps(row) + '\n' for row in [first[0], first[2], response('d', 'm4', 400000)]).encode())
        self.assertEqual(self.path.stat().st_ino, inode)
        index, analysis = self.read()
        self.assertEqual((index.rewrites, sorted(index.responses)), (1, ['m1', 'm3', 'm4']))
        self.assertEqual(t.position_of(index.entries[0]), before[0])  # rows before the change keep their position
        self.assertNotEqual(t.position_of(index.entries[1]), before[2])  # 'c' moved up: its position changed
        self.assertGreater(analysis.version, version)  # the history changed other than by growing
        with self.assertRaises(TranscriptRowsChanged):  # a body from the old view is refused, never mixed in
            self.adapter().transcript_bodies(self.session(), view, [1], max_bytes=1 << 20)
        with self.subTest('an equal-length rewrite of an earlier row'):
            view = self.adapter().transcript_view(self.session())
            before = [fact.position for fact in view.rows]
            text = self.path.read_bytes()
            changed = text.replace(b'"input_tokens": 10}', b'"input_tokens": 11}', 1)  # same length, same offsets
            self.assertEqual((len(changed), changed != text), (len(text), True))
            status = self.path.stat()
            self.path.write_bytes(changed)
            os.utime(self.path, ns=(status.st_atime_ns, status.st_mtime_ns + 1000))
            index, _ = self.read()
            after = [t.position_of(item) for item in index.entries]
            self.assertEqual(index.rewrites, 2)
            self.assertNotEqual(after[1:], before[1:])  # every later row's position changes: its offset didn't
            with self.assertRaises(TranscriptRowsChanged):
                self.adapter().transcript_bodies(self.session(), view, [2], max_bytes=1 << 20)
        with self.subTest('an append changes no earlier position'):
            index, _ = self.read()
            kept = [t.position_of(item) for item in index.entries]
            with open(self.path, 'ab') as handle:
                handle.write((json.dumps(response('e', 'm5', 5)) + '\n').encode())
            index, _ = self.read()
            self.assertEqual(([t.position_of(item) for item in index.entries][:len(kept)], index.rewrites), (kept, 2))

    def test_usage_checks_a_tail_and_a_transcript_read_proves_the_rest(self):
        """Usage reads the shared index on every listing; fragile because proving the whole prefix on every change
        there costs a full read and goes unnoticed, while an earlier same-length edit must still be seen: by usage
        when the change added no bytes or a minute has passed, and at once by a transcript read."""
        # The index's clock is the test's, in whole seconds: a test step never becomes due by itself on a slow
        # machine, and `proven_at + PROOF_INTERVAL` is exact (on the real clock, just below a power of two, the sum
        # rounds and comes out a hair short of due).
        clock = [1000.0]
        patcher = patch.object(t, 'monotonic', lambda: clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        rows = [{'type': 'assistant', 'uuid': f'u{n}', 'message': {'id': f'm{n}', 'usage': {'input_tokens': n},
                 'content': 'x' * 500}} for n in range(400)]  # well over TAIL
        self.write(rows)
        index = t._transcripts[self.path] = t.Transcript(self.path).read()  # usage and the reads share this proof
        self.assertGreater(index.offset, 2 * t.TAIL)
        with patch.object(t.Transcript, '_intact', side_effect=AssertionError('usage proved the whole prefix')):
            with open(self.path, 'ab') as handle:
                handle.write((json.dumps(rows[0] | {'uuid': 'more'}) + '\n').encode())
            index.read()
        self.assertEqual((index.rewrites, len(index.entries)), (0, 401))
        with self.subTest('a rewrite inside the tail starts usage over'):
            text = self.path.read_bytes()
            self.path.write_bytes(text[:-10] + b'y' * 9 + b'\n')  # same size, new modification time
            os.utime(self.path, ns=(self.path.stat().st_atime_ns, self.path.stat().st_mtime_ns + 1000))
            self.assertEqual(index.read().rewrites, 1)
        with self.subTest('a change that adds no bytes is proved in full, even by usage'):
            self.read()
            text = self.path.read_bytes()
            changed = text.replace(b'"input_tokens": 3}', b'"input_tokens": 4}', 1)  # same length, before the tail
            self.assertEqual((len(changed), changed != text), (len(text), True))
            self.path.write_bytes(changed)
            os.utime(self.path, ns=(self.path.stat().st_atime_ns, self.path.stat().st_mtime_ns + 2000))
            self.assertEqual((index.read().rewrites, index.responses['m3']['input_tokens']), (2, 4))
        with self.subTest('a growing file: a transcript read proves it at once, usage within a minute'):
            self.read()
            text = self.path.read_bytes()
            self.path.write_bytes(text.replace(b'"input_tokens": 5}', b'"input_tokens": 6}', 1)
                                  + (json.dumps(rows[0] | {'uuid': 'grown'}) + '\n').encode())
            index.read()  # the edit is before the tail, and the file grew: the tail check alone, for now
            self.assertEqual(index.rewrites, 2)
            self.assertEqual(self.read()[0].rewrites, 3)  # the transcript read, through newest_copy
            text = self.path.read_bytes()
            self.path.write_bytes(text.replace(b'"input_tokens": 7}', b'"input_tokens": 8}', 1)
                                  + (json.dumps(rows[0] | {'uuid': 'grown again'}) + '\n').encode())
            clock[0] = index.proven_at + t.PROOF_INTERVAL
            self.assertEqual((index.read().rewrites, index.responses['m7']['input_tokens']), (4, 8))
        with self.subTest('a file that went quiet after a tail-only read is still proved once due'):
            text = self.path.read_bytes()
            self.path.write_bytes(text.replace(b'"input_tokens": 9}', b'"input_tokens": 1}', 1)
                                  + (json.dumps(rows[0] | {'uuid': 'last'}) + '\n').encode())
            index.read()  # tail only, and then the file stops changing
            self.assertEqual(index.responses['m9']['input_tokens'], 9)
            clock[0] = index.proven_at + 2 * t.PROOF_INTERVAL
            self.assertEqual((index.read().rewrites, index.responses['m9']['input_tokens']), (5, 1))
        with self.subTest('a fully proved, unchanged file still costs no read'):
            clock[0] = index.proven_at + 10 * t.PROOF_INTERVAL
            with patch.object(t.Transcript, '_intact', side_effect=AssertionError('proved an unchanged file')):
                index.read()

    def test_a_damaged_field_never_breaks_usage_or_the_index(self):
        """Usage reads every row through the shared index; fragile because one malformed field on an unrelated row
        made the whole read fail, and the half-updated index then counted rows twice once the file was fixed."""
        response = lambda uuid, mid, tokens: {'type': 'assistant', 'uuid': uuid, 'message': {
            'id': mid, 'usage': {'input_tokens': tokens}}}
        boundary = {'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'b'}
        for name, damaged in [('a list where a map belongs', boundary | {'compactMetadata': {'preservedMessages': ['x']}}),
                              ('a string there', boundary | {'compactMetadata': {'preservedMessages': 'x'}}),
                              ('compactMetadata a list', boundary | {'compactMetadata': ['x']})]:
            with self.subTest(name):
                self.write([response('a', 'm1', 15), damaged, response('c', 'm2', 5)])
                index = t.Transcript(self.path).read()
                self.assertEqual({key: value['input_tokens'] for key, value in index.responses.items()}, {'m1': 15, 'm2': 5})
                self.assertEqual((len(index.entries), index.entries[1].kind, index.entries[1].preserved),
                                 (3, 'system/compact_boundary', ()))  # still a boundary, with nothing preserved
        with self.subTest('any other shape the parser does not expect makes that row unreadable'):
            self.write([response('a', 'm1', 15), boundary, response('c', 'm2', 5)])
            real_fields = t._fields
            odd = lambda offset, line, digest, chain, row: (real_fields(offset, line, digest, chain, row)
                                                           if row.get('uuid') != 'b' else row['missing'])
            with patch.object(t, '_fields', odd):
                index = t.Transcript(self.path).read()
            self.assertEqual(([item.kind for item in index.entries], sorted(index.responses)),
                             (['assistant', 'unreadable', 'assistant'], ['m1', 'm2']))
        with self.subTest('a parse that fails midway commits nothing, so a reread never counts a row twice'):
            self.write([response('a', 'm1', 15), response('c', 'm2', 5)])
            index, real, calls = t.Transcript(self.path), t.entry, []

            def flaky(*args):
                calls.append(args)
                if len(calls) == 2:
                    raise RuntimeError('unexpected')
                return real(*args)
            with patch.object(t, 'entry', flaky), self.assertRaises(RuntimeError):
                index.read()
            self.assertEqual((index.offset, index.entries, index.responses), (0, [], {}))
            offsets = [item.offset for item in index.read().entries]
            self.assertEqual((len(offsets), len(set(offsets))), (2, 2))

    def test_older_copies_must_be_part_of_the_newest(self):
        """The reads take the newest copy only while older copies hold a uuid prefix of its rows; fragile because
        Claude moves a transcript by renaming it, so a second copy is an anomaly, and reading past one that disagrees
        would show a conversation that isn't the session's."""
        rows = [{'type': 'user', 'uuid': f'u{n}', 'message': {'role': 'user', 'content': str(n)}} for n in range(3)]
        other = self.storage / 'projects' / (t.project_key(os.path.realpath(self.work)) + '-old')
        other.mkdir()
        older = other / self.path.name
        self.write(rows[:2], older)
        self.write(rows)
        os.utime(older, (1, 1))
        self.assertEqual(t.newest_copy(self.native, self.environment, (str(self.work),)).path, self.path)
        self.write([rows[0], {'type': 'user', 'uuid': 'elsewhere'}], older)
        os.utime(older, (1, 1))
        t._transcripts.clear()
        with self.assertRaises(t.CantTell) as raised:
            t.newest_copy(self.native, self.environment, (str(self.work),))
        self.assertIn(str(older), str(raised.exception))

    def test_the_provider_gives_facts_and_bodies_from_recorded_storage_only(self):
        """Core builds cursors, turns and pages from the view and asks for bodies by index; fragile because the facts it
        can't derive itself (a command's name and args, a result's call, the context start as a history index) must be
        right, and storage must come from the agent's record or its own session, never from the reading process."""
        rows = [{'type': 'user', 'uuid': 'u1', 'promptId': 'p1', 'origin': {'kind': 'human'}, 'message': {'role': 'user', 'content': 'Go.'}},
                {'type': 'user', 'uuid': 'z1', 'parentUuid': 'u1', 'promptId': 'pz', 'origin': {'kind': 'human'},
                 'message': {'role': 'user', 'content': 'A branch a rewind left behind'}},
                {'type': 'assistant', 'uuid': 'a1', 'parentUuid': 'u1', 'message': {'id': 'm1', 'stop_reason': 'tool_use',
                 'content': [{'type': 'tool_use', 'id': 'c1'}], 'usage': {'output_tokens': 3}}},
                {'type': 'user', 'uuid': 'r1', 'parentUuid': 'a1', 'promptId': 'p1', 'toolUseResult': {},
                 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c1'}]}},
                {'type': 'user', 'uuid': 'k1', 'parentUuid': 'r1', 'promptId': 'p2', 'message': {'role': 'user', 'content': '/compact keep the tests'}},
                {'type': 'system', 'subtype': 'compact_boundary', 'uuid': 'b1', 'logicalParentUuid': 'r1'},
                {'type': 'user', 'uuid': 'u2', 'parentUuid': 'b1', 'promptId': 'p3', 'origin': {'kind': 'plugin'},
                 'message': {'role': 'user', 'content': 'x' * 300}},
                ['not', 'an', 'object']]
        self.write(rows)
        view = self.adapter().transcript_view(self.session())
        self.assertEqual((view.source.state, view.source.home, view.source.format), ('supported', str(self.storage), 'claude-jsonl'))
        facts = {fact.ref: fact for fact in view.rows}
        self.assertEqual((facts['k1'].label, facts['k1'].command, facts['k1'].args), ('command', '/compact', 'keep the tests'))
        self.assertEqual((facts['r1'].call_id, facts['a1'].stop, facts['u1'].preview), ('c1', 'tool_use', 'Go.'))
        self.assertEqual(len(facts['u2'].preview), 200)
        self.assertEqual(view.rows[-1].kind, 'unreadable')
        history = [view.rows[i].ref for i in view.history]
        self.assertEqual(history, ['u1', 'a1', 'r1', 'k1', 'b1', 'u2', None])  # the unreadable row follows u2
        self.assertEqual(history[view.context_from], 'b1')  # an index into the history, at the latest boundary
        bodies = self.adapter().transcript_bodies(self.session(), view, [0, 6, 7], max_bytes=200)
        self.assertEqual((bodies[0]['uuid'], bodies[1], bodies[2]), ('u1', None, None))  # over the cap; not an object
        again = self.adapter().transcript_bodies(self.session(), view, [0], max_bytes=1 << 20)[0]
        again['uuid'] = 'changed'
        self.assertEqual(self.adapter().transcript_bodies(self.session(), view, [0], max_bytes=1 << 20)[0]['uuid'], 'u1')
        with self.subTest('storage'):
            from dataclasses import replace
            unrecorded = replace(self.session(), home=None)
            outside = self.adapter().transcript_view(unrecorded).source  # never this process's own storage
            self.assertEqual((outside.state, outside.reason), ('unavailable', NO_STORAGE))
            agent = Path(unrecorded.session_file).parent
            with patch.dict(os.environ, {'MV2_AGENT_DIR': str(agent), 'CLAUDE_CONFIG_DIR': 'claude-config'}):
                own = self.adapter().transcript_view(unrecorded)  # inside its own session: the launch's environment
            self.assertEqual((own.source.state, own.source.home), ('supported', os.path.realpath(self.storage)))
            self.assertIs(self.adapter().transcript_readable(self.session()), True)
            self.assertIs(self.adapter().transcript_readable(replace(self.session(), native_id=str(uuid4()))), False)
        with self.subTest("core's check runs between the steps of a read"):
            class Expired(Exception):
                pass
            class Reader:
                deadline, calls = 0.0, 0
                def check(self):
                    self.calls += 1
                    if self.calls > 1:
                        raise Expired()
            with self.assertRaises(Expired):  # the first check passes; the one after indexing stops the read
                self.adapter().transcript_view(self.session(), reader=Reader())
