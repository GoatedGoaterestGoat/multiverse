"""Fleet observations share missing-file waits without lending absence to action paths."""
from collections import Counter
from contextlib import contextmanager, redirect_stdout
import errno
import io
import sys
import json
import os
import resource
from pathlib import Path
import shutil
import threading
import time
import traceback
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from test_multiverse import BaseTest
from multiverse import store
from multiverse.harnesses.types import ObservedBinding
from multiverse.runtime import lifecycle, native, slash
from multiverse.tools import doctor, inbox as inbox_tool
from multiverse.ui.backend import LocalBackend
from multiverse.universe import agents, mailbox, sessions


class RecordObservationsTest(BaseTest):
    def test_recorded_uninterested_plugins_need_no_switch_file(self):
        """An existing registry without any matching manifest must not wait for optional settings."""
        from multiverse.plugins import config, events, loader, registry

        recorded = {'registry': {'events': ['agent.exit'], 'private': True}}
        visible = [('checkout', self.root / 'other', SimpleNamespace(name='other', events=('agent.ready',),
                                                                     default='off'))]
        with patch.object(registry, 'known', return_value=recorded), \
                patch.object(loader, 'manifest_sources', return_value=visible), \
                patch.object(config, 'load', return_value=config.Config()) as switches:
            self.assertEqual(events.subscribers(self.root, 'turn.ended'), [])
        switches.assert_not_called()
        # A failed discovery falls back to the record alone, and reads the switches only for a recorded match.
        recorded = {'registry': {'events': ['turn.*'], 'private': True}}
        with patch.object(registry, 'known', return_value=recorded), \
                patch.object(loader, 'manifest_sources', side_effect=RuntimeError('unknown home in a plugin path')), \
                patch.object(config, 'load', return_value=config.Config(enabled={'registry': True})) as switches:
            self.assertEqual(events.subscribers(self.root, 'turn.ended'), ['registry'])
        switches.assert_called_once_with(self.root, observed=True)

    def test_related_events_share_one_read_for_possible_subscribers(self):
        """Several event kinds must share the switch read without skipping its replacement retry."""
        from multiverse.plugins import config, events, loader, registry

        recorded = {'status': {'events': ['agent.status'], 'private': True},
                    'turns': {'events': ['turn.*'], 'private': True}}
        path = config.path(self.root)
        opened = os.open
        attempts = []

        def replaced(candidate, *args, **kwargs):
            if candidate == path:
                attempts.append(candidate)
                if len(attempts) == 1:
                    raise FileNotFoundError(errno.ENOENT, 'replacement gap', candidate)
            return opened(candidate, *args, **kwargs)

        store.write(path, {'enabled': {'status': True, 'turns': True}})
        with patch.object(registry, 'known', return_value=recorded), \
                patch.object(loader, 'manifest_sources', return_value=[]), \
                patch.object(os, 'open', replaced), self.clock() as (_, sleeps):
            self.assertEqual(events.subscribers(self.root, ('agent.status', 'turn.ended')), ['status', 'turns'])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(sleeps), 1)

    def test_fleet_counts_fit_a_small_descriptor_budget(self):
        """Retaining one lock per inbox can exhaust descriptors and hide healthy messages in a large fleet."""
        rows = []
        for number in range(70):
            directory, properties, _ = self.agent(f'fd-{number}')
            mailbox.append_message(directory, 'hello', None)
            rows.append({**properties, 'universe': str(self.root)})
        limits = resource.getrlimit(resource.RLIMIT_NOFILE)
        soft = 48 if limits[0] == resource.RLIM_INFINITY else min(48, limits[0])
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, limits[1]))
        try:
            with self.clock():
                sequential = LocalBackend()
                self.assertEqual([sequential.unread_count(row) for row in rows], [1] * 70)
                self.assertEqual(LocalBackend().unread_counts(rows), [1] * 70)
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, limits)

    def test_descriptor_pressure_releases_locks_before_fresh_peeks(self):
        """A resource-error fallback must release its batch locks and recheck a cursor absent in the abandoned batch."""
        directories = [self.agent(f'pressure-{number}')[0] for number in range(3)]
        for directory in directories:
            mailbox.append_message(directory, 'hello', None)
        ledger = directories[0] / 'inbox-state.json'
        store.write(ledger, {})
        original, failed = mailbox.records.open_replaced, []
        def pressure(path, **kwargs):
            if path == ledger and not failed:
                failed.append(path)
                cursor = directories[0] / 'inbox.cursor'
                cursor.write_text(str((directories[0] / 'inbox.jsonl').stat().st_size))
                raise OSError(errno.EMFILE, 'descriptor pressure', str(path))
            return original(path, **kwargs)
        with patch.object(mailbox.records, 'open_replaced', pressure), self.clock():
            readings = mailbox.unread_many(directories)
        for directory in directories:
            self.assertIsInstance(readings[directory], list)
        self.assertEqual([len(readings[directory]) for directory in directories], [0, 1, 1])
        self.assertEqual(len(failed), 1)
        for directory in directories:
            with store.lock(directory / '.inbox.lock', blocking=False):
                pass

    def test_descriptor_pressure_during_lock_collection_releases_the_partial_group(self):
        """A failed lock open must not leave earlier inboxes locked when the batch falls back to ordinary peeks."""
        directories = [self.agent(f'lock-pressure-{number}')[0] for number in range(3)]
        for directory in directories:
            mailbox.append_message(directory, 'hello', None)
        original, failed = mailbox.lock, []
        @contextmanager
        def pressure(path, **kwargs):
            if path == directories[1] / '.inbox.lock' and not failed:
                failed.append(path)
                raise OSError(errno.ENFILE, 'descriptor pressure', str(path))
            with original(path, **kwargs):
                yield
        with patch.object(mailbox, 'lock', pressure), self.clock():
            readings = mailbox.unread_many(directories)
        for directory in directories:
            self.assertIsInstance(readings[directory], list)
            self.assertEqual(len(readings[directory]), 1)
            with store.lock(directory / '.inbox.lock', blocking=False):
                pass
        self.assertEqual(len(failed), 1)

    def test_fleet_unread_counts_share_one_locked_absence_window(self):
        """Cold unread counts must not wait per agent or lend their absence snapshot to a later consuming read."""
        directories, rows = [], []
        for number in range(10):
            directory, properties, _ = self.agent(f'count-{number}')
            directories.append(directory)
            rows.append({**properties, 'universe': str(self.root)})
            if number % 2:
                mailbox.append_message(directory, 'hello', None)
        backend = LocalBackend()
        with self.clock() as (_, sleeps):
            self.assertEqual(backend.unread_counts(rows), [number % 2 for number in range(10)])
            self.assertEqual(len(sleeps), store.MISSING_ATTEMPTS - 1)
        for number, directory in enumerate(directories):
            self.assertFalse((directory / 'inbox.cursor').exists())
            if number % 2 == 0:
                self.assertFalse((directory / '.inbox.lock').exists())
        with self.clock() as (_, sleeps):
            self.assertEqual(backend.unread_counts(rows), [number % 2 for number in range(10)])
            self.assertEqual(sleeps, [])
        with self.clock() as (_, sleeps):
            mailbox.inbox(directories[1], peek=True)
            self.assertEqual(len(sleeps), store.MISSING_ATTEMPTS - 1)

    def test_fleet_peek_recovers_a_cursor_gap_and_keeps_errors_local(self):
        """Batching may neither hide a read cursor during replacement nor let one damaged or locked inbox stop peers."""
        directories = [self.agent(f'peer-{number}')[0] for number in range(3)]
        for directory in directories:
            mailbox.append_message(directory, 'hello', None)
        cursor = directories[0] / 'inbox.cursor'
        cursor.write_text(str((directories[0] / 'inbox.jsonl').stat().st_size))
        (directories[1] / 'inbox-state.json').write_text('[]')
        stat, missed = Path.stat, []
        def gap(path, *args, **kwargs):
            if path == cursor and len(missed) < 2:
                missed.append(path)
                raise FileNotFoundError(2, 'replacing', str(path))
            return stat(path, *args, **kwargs)
        with patch.object(Path, 'stat', gap), self.clock():
            readings = mailbox.unread_many(directories)
        self.assertEqual(readings[directories[0]], [])
        self.assertIsInstance(readings[directories[1]], ValueError)
        self.assertEqual(len(readings[directories[2]]), 1)
        with store.lock(directories[2] / '.inbox.lock'), self.clock():
            self.assertIsInstance(mailbox.unread_many(directories)[directories[2]], BlockingIOError)
        for directory in directories:
            with store.lock(directory / '.inbox.lock', blocking=False):
                pass  # every acquired batch lock is released, including the damaged inbox's
        with patch.object(mailbox, '_inbox_locked', side_effect=KeyboardInterrupt), self.clock():
            with self.assertRaises(KeyboardInterrupt):
                mailbox.unread_many(directories)
        for directory in directories:
            with store.lock(directory / '.inbox.lock', blocking=False):
                pass  # cancellation releases all of them, including inboxes not reached yet

    def test_fleet_count_does_not_cache_a_change_that_followed_its_read(self):
        """A message arriving between a batch read and cache publication must appear on the next refresh."""
        directory, properties, _ = self.agent()
        mailbox.append_message(directory, 'first', None)
        rows = [{**properties, 'universe': str(self.root)}]
        real = inbox_tool.unread_many
        def arriving(root, references):
            value = real(root, references)
            mailbox.append_message(directory, 'second', None)
            return value
        backend = LocalBackend()
        with patch.object(inbox_tool, 'unread_many', arriving):
            self.assertEqual(backend.unread_counts(rows), [1])
        self.assertEqual(backend.unread_counts(rows), [2])

    def setUp(self):
        self.enterContext(patch.dict(os.environ, MV2_TEST_TIMINGS='real'))  # these tests check the retry windows
        super().setUp()
        # A real configured adapter with no executable/native queries; no session is launched.
        shutil.rmtree(self.root / 'harnesses')
        store.write(self.root / 'harnesses' / 'fixture' / 'harness.json',
                    {'schema': 1, 'spawn': ['unused-fixture'], 'resume': ['unused-fixture']})

    def agent(self, name='worker'):
        directory = self.root / 'state' / 'agents' / str(uuid4())
        properties = {'id': directory.name, 'name': name, 'harness': 'fixture', 'workspace': str(self.work),
                      'universe_id': store.read(self.root / 'universe.json')['id'],
                      'native_session_id': str(uuid4()), 'native_session_home': str(self.work)}
        facts = {'launch_id': str(uuid4()), 'state': 'stopped', 'status': 'idle', 'exit_code': 0}
        store.write(directory / 'properties.json', properties)
        store.write(directory / 'runtime.json', facts)
        return directory, properties, facts

    def row(self, properties, facts, target=None):
        return {'schema': 1, 'id': str(uuid4()), 'at': store.now(), 'harness': properties['harness'],
                'launch': facts['launch_id'], 'reason': 'detected', 'home': str(self.work),
                'from': properties['native_session_id'], 'to': target or str(uuid4())}

    @contextmanager
    def clock(self):
        elapsed, sleeps = [0.], []
        self.wait_stacks = []

        def sleep(delay):
            sleeps.append(delay)
            self.wait_stacks.append("".join(traceback.format_stack(limit=12)))
            elapsed[0] += delay

        with patch.object(store, 'time', SimpleNamespace(monotonic=lambda: elapsed[0], sleep=sleep)):
            yield elapsed, sleeps

    def test_one_retry_window_covers_one_twenty_or_two_hundred_absent_records(self):
        """Permanent optional absence must cost one retry window, rather than making fleet refresh time proportional to rows."""
        original = Path.stat
        for count in (1, 20, 200):
            paths = [self.work / 'missing' / str(index) for index in range(count)]
            calls = Counter()

            def stat(path, *args, **kwargs):
                calls[path] += 1
                return original(path, *args, **kwargs)

            with self.subTest(count=count), self.clock() as (_, sleeps), patch.object(Path, 'stat', stat):
                self.assertEqual(store.missing_records(paths + paths), frozenset(paths))
            self.assertEqual(sleeps, [store.MISSING_DELAY] * (store.MISSING_ATTEMPTS - 1))
            self.assertEqual(set(calls.values()), {store.MISSING_ATTEMPTS})

    def test_fast_timings_keep_missing_attempts_without_sleeping(self):
        """Tests can skip sleeps without removing individual or batched replacement retries; unset keeps them."""
        path = self.work / 'absent.json'
        calls = []
        original = Path.stat

        def stat(candidate, *args, **kwargs):
            if candidate == path:
                calls.append(candidate)
            return original(candidate, *args, **kwargs)

        for mode in ('fast', None):  # unset: every person's mv2, which keeps the sleeps
            with self.subTest(mode=mode), patch.dict(os.environ), self.clock() as (_, sleeps), \
                    patch.object(Path, 'stat', stat):
                os.environ.pop('MV2_TEST_TIMINGS', None)
                if mode:
                    os.environ['MV2_TEST_TIMINGS'] = mode
                calls.clear()
                self.assertFalse(store.exists_replaced(path))
                self.assertEqual(len(calls), store.MISSING_ATTEMPTS)
                calls.clear()
                self.assertEqual(store.missing_records([path]), frozenset({path}))
                self.assertEqual(len(calls), store.MISSING_ATTEMPTS)
                self.assertEqual(bool(sleeps), mode is None)

    def test_batch_retries_only_missing_paths_and_preserves_unreadable_evidence(self):
        """A transient gap must recover, while permissions and other stat errors must reach the normal reader instead of becoming absence."""
        transient, absent, denied, wrong_parent, present = [self.work / name for name in
                                                         ('transient', 'absent', 'denied', 'wrong-parent', 'present')]
        for path in (transient, present):
            path.write_text('{}')
        original, calls = Path.stat, Counter()

        def stat(path, *args, **kwargs):
            calls[path] += 1
            number = (errno.ENOENT if path == transient and calls[path] <= 2 or path == absent else
                      errno.EACCES if path == denied else errno.ENOTDIR if path == wrong_parent else None)
            if number:
                raise OSError(number, 'fixture error', str(path))
            return original(path, *args, **kwargs)

        with self.clock(), patch.object(Path, 'stat', stat):
            self.assertEqual(store.missing_records((transient, absent, denied, wrong_parent, present)), frozenset({absent}))
        self.assertEqual(calls[transient], 3)
        self.assertEqual(calls[absent], store.MISSING_ATTEMPTS)
        self.assertTrue(all(calls[path] == 1 for path in (denied, wrong_parent, present)))

    def test_retry_budget_starts_after_the_first_round_and_bounds_later_delays(self):
        """A large initial inventory must not consume the retry budget before any missing path can be checked again."""
        paths = [self.work / str(index) for index in range(20)]
        calls = Counter()
        with self.clock() as (elapsed, sleeps):
            def stat(path, *args, **kwargs):
                calls[path] += 1
                if calls[path] == 1:
                    elapsed[0] += 1
                raise FileNotFoundError(errno.ENOENT, 'missing', str(path))

            with patch.object(Path, 'stat', stat), patch.object(store, 'MISSING_BUDGET', .012):
                self.assertEqual(store.missing_records(paths), frozenset(paths))
            self.assertEqual(len(sleeps), 3)
            self.assertAlmostEqual(sum(sleeps), .012)
            self.assertEqual(set(calls.values()), {4})

    def test_real_fifteen_millisecond_rename_gap_is_not_observed_as_absence(self):
        """The batch must retain protection for a real rename-aside gap, not just mocked ENOENT exceptions."""
        path, aside = self.work / 'record.json', self.work / 'aside.json'
        store.write(path, {'value': 'intact'})
        os.replace(path, aside)
        errors = []

        def restore():
            try:
                os.replace(aside, path)
            except OSError as error:
                errors.append(error)

        worker = threading.Timer(.015, restore)
        worker.start()
        try:
            self.assertEqual(store.missing_records((path, self.work / 'absent.json')),
                             frozenset({self.work / 'absent.json'}))
        finally:
            worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(store.read(path), {'value': 'intact'})

    def test_a_present_ledger_that_later_goes_missing_uses_its_normal_retry(self):
        """Preflight presence cannot shorten retries for an atomically replaced ledger that disappears only at its read."""
        directory, _, _ = self.agent()
        path = directory / 'inbox-state.json'
        state = {'saved': {'submission_state': 'accepted'}}
        store.write(path, state)
        observed = store.missing_records((path, directory / 'slash' / 'pending.json'))
        self.assertNotIn(path, observed)
        original, attempts = store.open_regular, []

        def opening(candidate, *args, **kwargs):
            if candidate == path:
                attempts.append(candidate)
                if len(attempts) <= 2:
                    raise FileNotFoundError(errno.ENOENT, 'replacement gap', str(path))
            return original(candidate, *args, **kwargs)

        with self.clock(), patch.object(store, 'open_regular', opening):
            self.assertEqual(mailbox._ledger(path, observed_missing=observed), state)
        self.assertEqual(len(attempts), 3)
        path.unlink()
        with self.clock():
            self.assertEqual(mailbox._ledger(path, observed_missing=observed), {})

    def test_default_session_readers_do_not_inherit_a_diagnostic_absence(self):
        """A later session claim/recovery must read a newly published lineage even after a diagnostic saw no journal."""
        directory, properties, facts = self.agent()
        path = directory / 'sessions.jsonl'
        with self.clock():
            observed = store.missing_records((path,))
        row = self.row(properties, facts)
        path.write_text(json.dumps(row) + '\n')
        self.assertEqual(sessions.effective(directory, properties, observed_missing=observed), (properties, []))
        current, rows = sessions.effective(directory, properties)
        self.assertEqual(rows, [row])
        self.assertEqual(current['native_session_id'], row['to'])
        recovered, _ = sessions.recover(directory, properties)
        self.assertEqual(recovered['native_session_id'], row['to'])
        self.assertEqual(store.read(directory / 'properties.json')['native_session_id'], row['to'])

    def test_locked_native_recheck_discards_observation_before_lineage_or_slash_writes(self):
        """A late journal or slash index must be reread under the launch lock before diagnostic reconciliation can write."""
        for already_locked in (False, True):
            with self.subTest(already_locked=already_locked):
                directory, properties, facts = self.agent(str(already_locked))
                journal, pending = directory / 'sessions.jsonl', directory / 'slash' / 'pending.json'
                with self.clock():
                    observed = store.missing_records((journal, pending))
                row = self.row(properties, facts)
                adapter = SimpleNamespace(name='fixture', observed_binding=lambda session:
                    ObservedBinding(native_id=row['to'], home=str(self.work), evidence='fixture'))

                def publish():
                    journal.write_text(json.dumps(row) + '\n')
                    store.write(pending, {'ids': [str(uuid4())]})

                @contextmanager
                def snapshot_lock(selected):
                    self.assertEqual(selected, directory)
                    publish()
                    with store.lock(directory / '.launch.lock', create_parent=False):
                        yield

                if already_locked:
                    publish()
                with patch.object(native, '_snapshot_lock', snapshot_lock), \
                        patch.object(sessions, 'effective', wraps=sessions.effective) as effective, \
                        patch.object(slash, 'reconcile', side_effect=lambda root, selected, props, runtime, **kw: props) as reconcile, \
                        patch.object(agents, '_rebind_session', side_effect=AssertionError('Repaired lineage must precede rebind')):
                    current, _ = native.session_snapshot(self.root, directory, properties, facts, adapter=adapter,
                                                          observed_missing=observed, launch_locked=already_locked)
                self.assertEqual(current['native_session_id'], row['to'])
                reconcile.assert_called_once()
                self.assertEqual(reconcile.call_args.args[2]['native_session_id'], row['to'])
                snapshots = [call.kwargs.get('observed_missing', ()) for call in effective.call_args_list]
                self.assertEqual(snapshots[0], () if already_locked else observed)
                self.assertTrue(all(not snapshot for snapshot in snapshots[1:]))

    def test_native_snapshot_without_a_batch_keeps_fresh_optional_checks(self):
        """Fresh control reads must retry replaced slash metadata without waiting for an append-only journal that never existed."""
        directory, properties, facts = self.agent()
        (directory / 'slash').mkdir()
        with self.clock() as (_, sleeps):
            self.assertEqual(native.session_snapshot(self.root, directory, properties, facts,
                                                      adapter=SimpleNamespace(name='fixture')), (properties, facts))
        self.assertEqual(len(sleeps), store.MISSING_ATTEMPTS - 1)

    def test_each_delivery_read_shares_one_window_without_reusing_absence_across_locks(self):
        """Delivery helpers must share optional-file waits, but a later lock must see new cursor and receipt evidence."""
        directory, _, _ = self.agent()
        with self.clock() as (_, sleeps):
            self.assertEqual(mailbox.held(directory, 'no-focus', peek=True), {'messages': []})
            self.assertEqual(sleeps, [store.MISSING_DELAY] * (store.MISSING_ATTEMPTS - 1))
        message = mailbox.append_message(directory, 'fixture input', {}, delivery='follow-up')
        reads = (
            lambda: mailbox.preflight_delivery(directory),
            lambda: mailbox.message_record(directory, message['id']),
            lambda: mailbox.update_message(directory, message['id'], submission_state='pending'),
            lambda: mailbox.acceptance_contexts(directory, None, None, '', current_launch=None),
            lambda: mailbox.dismiss_messages(directory, []),
            lambda: mailbox.held(directory, 'no-focus', peek=True),
        )
        for read in reads:
            with self.subTest(read=reads.index(read)), self.clock() as (_, sleeps):
                read()
                self.assertEqual(sleeps, [store.MISSING_DELAY] * (store.MISSING_ATTEMPTS - 1))
        store.write(directory / 'inbox.cursor', 0)
        store.write(directory / 'inbox-read.json', {})
        with self.clock() as (_, sleeps):
            self.assertEqual(mailbox.held(directory, 'no-focus', peek=True), {'messages': []})
            self.assertEqual(sleeps, [])
        (directory / 'inbox.cursor').unlink()
        (directory / 'inbox-read.json').unlink()
        for name in ('inbox.cursor', 'inbox-state.json', 'native-delivery.json'):
            path = directory / name
            path.write_text('broken')
            with self.subTest(damaged=name), self.assertRaises(ValueError):
                mailbox.message_record(directory, message['id'])
            path.unlink()
        store.write(directory / 'inbox-state.json', {message['id']: {'submission_state': 'accepted'}})
        self.assertEqual(mailbox.message_record(directory, message['id'])[1]['submission_state'], 'accepted')
        with self.clock() as (_, sleeps):
            mailbox.message_record(directory, message['id'])
            self.assertEqual(sleeps, [store.MISSING_DELAY] * (store.MISSING_ATTEMPTS - 1))

    def test_terminal_registry_waits_only_for_locked_authority_and_never_prunes_a_missing_read(self):
        """Optional tmux bookkeeping must wait once per observation, while a replacement gap must never erase live process proof."""
        from multiverse.terminal import recovery
        from multiverse.terminal.tmux import Tmux
        backend = Tmux(str(self.work / 'fixture.sock'))
        socket = recovery.address(backend)
        path = recovery.registry(socket)
        path.parent.mkdir(parents=True)
        with patch.object(recovery, '_probe', return_value=None), \
                patch.object(recovery.os, 'kill', side_effect=AssertionError('No process signal is allowed')):
            for _ in range(2):
                with self.clock() as (_, sleeps):
                    self.assertIsNone(recovery.observe(backend))
                    self.assertEqual(sleeps, [store.MISSING_DELAY] * (store.MISSING_ATTEMPTS - 1))
        proof = {'pid': 12345, 'epoch': 100, 'started': 'Thu Oct 29 20:00:00 2026', 'socket': str(socket)}
        store.write(path, proof)
        original, missed = os.open, []

        def gap(candidate, *args, **kwargs):
            if Path(candidate) == path and len(missed) < 3:
                missed.append(True)
                raise FileNotFoundError(errno.ENOENT, 'fixture replacement gap', str(path))
            return original(candidate, *args, **kwargs)

        with self.clock() as (_, sleeps), patch.object(os, 'open', gap), \
                patch.object(recovery, '_probe', return_value=('panes', {'pid': 12345, 'epoch': 100})), \
                patch.object(recovery, '_state', return_value='live'), \
                patch.object(recovery.os, 'kill', side_effect=AssertionError('No process signal is allowed')):
            self.assertEqual(recovery.observe(backend), ('panes', proof))
            self.assertEqual(len(missed), 3)
            self.assertEqual(sleeps, [store.MISSING_DELAY] * 2)
        missed.clear()
        with self.clock() as (_, sleeps), patch.object(os, 'open', gap), \
                patch.object(recovery, '_state', return_value='live'), \
                patch.object(recovery.os, 'kill', side_effect=AssertionError('No process signal is allowed')):
            # Only cleanup sees a gap; it may prune its lock, never this record.
            with recovery.serialized(socket):
                pass
            self.assertTrue(path.exists(), 'A missed cleanup read erased the saved server identity')
            self.assertEqual(store.read(path), proof)
            self.assertEqual(sleeps, [])

    def test_known_record_helpers_distinguish_missing_parent_from_a_file_gap(self):
        """A missing container needs no per-file wait, but a missing name in an existing container must retain replacement retries."""
        for helper in (store.open_replaced, store.exists_replaced, store.is_file_replaced):
            with self.subTest(helper=helper.__name__):
                path = self.work / helper.__name__ / 'record.json'
                with self.clock() as (_, sleeps):
                    if helper is store.open_replaced:
                        with self.assertRaises(FileNotFoundError):
                            helper(path)
                    else:
                        self.assertFalse(helper(path))
                self.assertEqual(sleeps, [])

                path.parent.mkdir()
                with self.clock() as (_, sleeps):
                    if helper is store.open_replaced:
                        with self.assertRaises(FileNotFoundError):
                            helper(path)
                    else:
                        self.assertFalse(helper(path))
                self.assertEqual(len(sleeps), store.MISSING_ATTEMPTS - 1)

                # Publish after two genuine missing-name attempts, without hiding the parent.
                with self.clock() as (_, sleeps):
                    clock_sleep = store.time.sleep

                    def publish(delay):
                        clock_sleep(delay)
                        if len(sleeps) == 2:
                            store.write(path, {'intact': True})

                    store.time.sleep = publish
                    result = helper(path)
                    if helper is store.open_replaced:
                        with result:
                            self.assertEqual(json.load(result), {'intact': True})
                    else:
                        self.assertTrue(result)
                self.assertEqual(len(sleeps), 2)

    def test_parent_probe_errors_do_not_turn_a_record_gap_into_early_absence(self):
        """Unreadable or malformed parent probes cannot corroborate absence or replace the original reader error."""
        path = self.work / 'record.json'
        original = Path.stat
        for number in (errno.EACCES, errno.ENOTDIR):
            with self.subTest(errno=number):
                error = FileNotFoundError(errno.ENOENT, 'record gap', str(path))

                def stat(candidate, *args, **kwargs):
                    if candidate == path.parent:
                        raise OSError(number, 'parent probe failed', str(candidate))
                    return original(candidate, *args, **kwargs)

                with self.clock() as (_, sleeps), patch.object(Path, 'stat', stat):
                    with self.assertRaises(FileNotFoundError) as caught:
                        store.retry_missing(lambda: (_ for _ in ()).throw(error), path=path)
                self.assertIs(caught.exception, error)
                self.assertEqual(len(sleeps), store.MISSING_ATTEMPTS - 1)

    def test_real_fleet_listing_and_doctor_share_optional_waits(self):
        """Real native snapshot traversal must not reintroduce per-agent retry rounds, independent of scheduler delays."""
        baseline, previous = {}, 0
        for count in (1, 20, 200):
            for index in range(previous, count):
                directory, _, facts = self.agent('worker-' + str(index))
                # Exercise both normal stopped rows and legacy rows without a prepared launch folder.
                if index % 2:
                    store.write(directory / 'runtime.json', {**facts, 'tmux': {
                        'socket': str(self.work / 'private-fixture.sock'), 'session': '$1', 'pane': '%' + str(index)}})
            previous = count
            for name, operation in (('listing', lambda: lifecycle.listing(self.root)),
                                    ('doctor', lambda: doctor.check(self.root))):
                with self.clock() as (_, sleeps), \
                        patch('multiverse.terminal.tmux.Tmux._run', side_effect=AssertionError('No terminal query expected')), \
                        patch('multiverse.terminal.tmux.Tmux.snapshot', return_value=({}, None)), \
                        patch.object(lifecycle, 'missing_records', wraps=store.missing_records) as listing_batch, \
                        patch.object(doctor, 'missing_records', wraps=store.missing_records) as doctor_batch:
                    result = operation()
                waits = list(zip(sleeps, self.wait_stacks))
                measurement = {'sleeps': len(waits), 'delay': round(sum(sleeps), 4)}
                print(f'{count} stopped fixture rows {name}:', json.dumps(measurement, sort_keys=True), flush=True)
                self.assertEqual(len(result), count if name == 'listing' else 0, result)
                self.assertEqual(listing_batch.call_count, 1 if name == 'listing' else 0)
                self.assertEqual(doctor_batch.call_count, 1 if name == 'doctor' else 0)
                batch_sleeps = sum('in missing_records' in stack for _, stack in waits)
                self.assertEqual(batch_sleeps, store.MISSING_ATTEMPTS - 1)
                if name == 'listing':
                    self.assertEqual(len(waits), batch_sleeps)
                # Doctor's constant plugin configuration checks remain fresh authority reads.
                if count == 1:
                    baseline[name] = len(waits)
                self.assertLessEqual(len(waits), baseline[name],
                                     '\n'.join(stack for _, stack in waits[baseline[name]:baseline[name] + 4]))

    def test_diagnostic_paths_follow_only_the_requested_universe_topology(self):
        """Listing metadata must not scan other universes or mistake retained launch artifacts for subverses."""
        from multiverse import cli
        child = self.root / 'subverses' / 'child'
        grandchild = child / 'subverses' / 'nested'
        artifact = child / 'state' / 'agents' / store.uid() / 'launches' / store.uid() / 'artifact'
        for scope in (child, grandchild, artifact):
            store.write(scope / 'universe.json', {'schema': 1, 'id': store.uid(), 'workspace': str(self.work)})
        local = cli._diagnostic_paths(self.root)
        self.assertIn(self.root / 'plugins.json', local)
        self.assertFalse(any(path == child or child in path.parents for path in local))
        recursive = cli._diagnostic_paths(self.root, recursive=True)
        self.assertIn(child / 'plugins.json', recursive)
        self.assertIn(grandchild / 'plugins.json', recursive)
        self.assertFalse(any(path == artifact or artifact in path.parents for path in recursive))
        for index in range(20):
            (self.root / 'subverses' / ('abandoned-' + str(index))).mkdir()
        marker, original, attempts = child / 'universe.json', Path.stat, []

        def stat(path, *args, **kwargs):
            if path == marker:
                attempts.append(path)
                if len(attempts) <= 2:
                    raise FileNotFoundError(errno.ENOENT, 'replacement gap', str(path))
            return original(path, *args, **kwargs)

        with self.clock() as (_, sleeps), patch.object(Path, 'stat', stat):
            recovered = cli._diagnostic_paths(self.root, recursive=True)
        self.assertEqual(len(sleeps), store.MISSING_ATTEMPTS - 1)
        self.assertIn(child / 'plugins.json', recovered)
        self.assertIn(grandchild / 'plugins.json', recovered)
        # Even within an unrelated diagnostic snapshot, a new topology read recovers a newly published marker.
        from multiverse import universe
        attempts.clear()
        with store.observations([marker]), self.clock() as (_, sleeps), patch.object(Path, 'stat', stat):
            self.assertEqual(universe.children(self.root), [child])
        self.assertEqual(len(sleeps), store.MISSING_ATTEMPTS - 1)

    def test_cli_diagnostics_share_one_window_and_never_lend_it_to_authority(self):
        """Diagnostics share absent metadata even on cold plugin loads, while bookkeeping and later authority reads remain fresh."""
        from multiverse import cli
        from multiverse.plugins import config, loader, trust
        from multiverse.universe import records
        for index in range(20):
            self.agent('cli-' + str(index))
        (self.root / 'plugins.json').unlink(missing_ok=True)
        trust.user_directory().mkdir(parents=True, exist_ok=True)
        (trust.user_directory() / loader.LOAD_TIMEOUTS).unlink(missing_ok=True)
        for command in ('list', 'doctor'):
            loader.reset()
            for cold in (True, False):
                with self.subTest(command=command, cold=cold), self.clock() as (_, sleeps), \
                        patch.object(sys, 'argv', ['mv2', '-u', str(self.work), command, '--json']), \
                        patch('multiverse.terminal.tmux.Tmux._run', side_effect=AssertionError('No terminal query')), \
                        patch('multiverse.terminal.tmux.Tmux.snapshot', return_value=({}, None)), redirect_stdout(io.StringIO()):
                    cli.main()
                bookkeeping = sum('in _remember_slow' in stack for stack in self.wait_stacks)
                self.assertEqual(len(sleeps) - bookkeeping, store.MISSING_ATTEMPTS - 1,
                                 "\n".join(stack for stack in self.wait_stacks if 'in _remember_slow' not in stack))
                if command == 'doctor' and cold:
                    self.assertGreater(bookkeeping, 0)  # The real first load still checks its success bookkeeping.
                if not cold:
                    self.assertEqual(bookkeeping, 0)
        path = self.root / 'plugins.json'
        with self.clock():
            missing = store.missing_records([path])
        with store.observations(missing), self.clock() as (_, sleeps):
            self.assertFalse(config.load(self.root, observed=True).exists)
            self.assertEqual(sleeps, [])
            store.write(path, {'schema': 1, 'enabled': {'fixture': False}})
            self.assertTrue(config.load(self.root, observed=True).exists)  # Read first, even in a diagnostic scope.
            path.unlink()
            with self.assertRaises(FileNotFoundError):
                store.retry_missing(path.read_text)  # Default readers never borrow diagnostic absence.
            self.assertEqual(len(sleeps), store.MISSING_ATTEMPTS - 1)
        with self.clock() as (_, sleeps):
            self.assertFalse(config.load(self.root).exists)
        self.assertEqual(len(sleeps), store.MISSING_ATTEMPTS - 1)  # Nothing escapes the operation.
        found = SimpleNamespace(on=True, name='fixture', source='bundled',
                                manifest=SimpleNamespace(default='on', access=SimpleNamespace(request='act')))
        with store.observations([path]), self.clock() as (_, sleeps):
            real_sleep = store.time.sleep
            def revoke(delay):
                real_sleep(delay)
                if len(sleeps) == 2:
                    store.write(path, {'schema': 1, 'enabled': {'fixture': False}})
            store.time.sleep = revoke
            self.assertIsNone(loader.access_level(self.root, found))
        self.assertEqual(len(sleeps), 2)  # Permission/dispatch checks read through a newly published revocation.
        from multiverse.plugins import events
        # No manifest can subscribe in this fixture: an absent switch cannot affect event routing.
        with self.clock() as (_, sleeps):
            self.assertEqual(events.subscribers(self.root, 'message.saved'), [])
        self.assertEqual(sleeps, [])
        directory, _, facts = self.agent('authority')
        runtime = directory / 'runtime.json'
        runtime.unlink()
        with store.observations([runtime]), self.clock() as (_, sleeps):
            real_sleep = store.time.sleep
            def publish(delay):
                real_sleep(delay)
                if len(sleeps) == 2:
                    store.write(runtime, facts)
            store.time.sleep = publish
            self.assertEqual(records.runtime(runtime, required=True), facts)
        self.assertEqual(len(sleeps), 2)

    def test_held_inbox_and_cache_locks_never_block_listing_snapshot_or_doctor(self):
        """A held or stale .inbox.lock (or plugin cache lock) must never hang TUI loading, listing, or doctor."""
        from multiverse.plugins import loader, trust
        from multiverse.tools import doctor

        store.write(self.root / 'harnesses' / 'fixture' / 'harness.json',
                    {'schema': 1, 'spawn': ['unused-fixture'],
                     'resume': ['unused-fixture', '--resume', '{session_id}'],
                     'resume_prompt_args': ['--prompt', '{prompt}']})
        locked, _, _ = self.agent('locked')
        peer, _, _ = self.agent('peer')
        for directory in (locked, peer):
            message = mailbox.append_message(directory, 'hello', None, delivery='follow-up')
            mailbox.update_message(directory, message['id'], submission_state='failed', delivery_method='resume_prompt')

        backend = LocalBackend()
        cache_dir = trust.user_directory()
        cache_dir.mkdir(parents=True, exist_ok=True)
        installed_path = cache_dir / loader.INSTALLED
        timeouts_path = cache_dir / loader.LOAD_TIMEOUTS

        with store.lock(locked / '.inbox.lock'), \
                store.lock(installed_path.with_name(f'.{loader.INSTALLED}.lock')), \
                store.lock(timeouts_path.with_name(f'.{loader.LOAD_TIMEOUTS}.lock')), \
                patch('multiverse.terminal.tmux.Tmux.snapshot', return_value=({}, None)):
            with self.assertRaises(BlockingIOError):
                mailbox.delivery_indicators(locked, 'locked', blocking=False)

            listed = {row['name']: row for _, row in lifecycle.listing_records(self.root, usage=False)}
            self.assertEqual(set(listed), {'locked', 'peer'})
            self.assertIsNone(listed['locked']['delivery_problem'])
            self.assertIsNotNone(listed['peer']['delivery_problem'])

            snapshot = backend.snapshot(self.root)
            self.assertEqual({row['name'] for row in snapshot['agents']}, {'locked', 'peer'})

            with self.assertRaisesRegex(ValueError, 'inbox lock is currently held'):
                backend.unread(self.root, locked.name)

            problem = mailbox.inbox_problem(locked)
            self.assertIsNotNone(problem)
            self.assertIn('.inbox.lock', problem)

            diag = doctor.run(self.root)
            self.assertFalse(diag['ok'])
            self.assertTrue(any('.inbox.lock' in item for item in diag['problems']), diag['problems'])

            # Best-effort plugin cache writers skip rather than hang when their locks are held.
            loader._write_installed(installed_path, {}, sys.executable, [{'signature': [], 'directories': [], 'origins': {}, 'used': 1}])
            loader._remember_slow(self.work, [self.work / 'plugin.json'], home=cache_dir)

        # Once the lock is released, listing and doctor observe the real state again.
        with patch('multiverse.terminal.tmux.Tmux.snapshot', return_value=({}, None)):
            listed = {row['name']: row for _, row in lifecycle.listing_records(self.root, usage=False)}
            self.assertIsNotNone(listed['locked']['delivery_problem'])
            self.assertIsNone(mailbox.inbox_problem(locked))
