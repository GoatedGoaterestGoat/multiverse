"""The file that holds a launch's private text: who may read it, when it is refused, and when it goes."""
import fcntl
import os
from pathlib import Path
import shutil
import socket
import sys
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from multiverse.harnesses.types import CommandSpec, LaunchRefused
from multiverse.runtime import launch_files, private_files
from multiverse.store import read, write
from multiverse.tools import remove as remove_tool
from multiverse.universe import relocate
from test_multiverse import BaseTest

SECRET = '{"env": {"TOKEN": "sk-secret"}}'


class PrivateFilesTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.run_root = self.work / 'private-run'
        self.run_root.mkdir(mode=0o700)
        self.home = private_files.folder(self.run_root, 'claude')

    def keep(self, text=SECRET, launch=None):
        command = CommandSpec(('claude', '--settings', text, '--name', 'x'), private_flag='--settings')
        return private_files.keep(self.run_root, launch or str(uuid4()), 'claude', command)

    def check(self, argv, held, launch):
        return private_files.check(held, self.run_root, launch, argv)

    def test_a_file_that_is_not_what_mv2_wrote_never_starts_the_program(self):
        """A changed file could drop every limit in it, and nothing would show it."""
        def link(path): path.rename(path.with_suffix('.moved')); path.symlink_to(path.with_suffix('.moved'))
        def pipe(path): path.unlink(); os.mkfifo(path)
        def folder(path): path.unlink(); path.mkdir()
        def unreadable(path): path.chmod(0)
        nothing = lambda path: None
        another = ('claude', '--settings', '/another')
        rows = [('changed', lambda path: path.write_text(SECRET + ' '), {}), ('emptied', lambda path: path.write_text(''), {}),
                ('a link to the same text', link, {}), ('a pipe', pipe, {}), ('a folder', folder, {}), ('missing', Path.unlink, {}),
                *((('unreadable', unreadable, {}),) if os.geteuid() else ()),
                ('another file on the command line', nothing, {'argv': another}), ('no file on the command line', nothing, {'argv': ('claude',)}),
                ('a later --settings', nothing, {'more': ('--settings', '/different.json')}), ('a later --settings=', nothing, {'more': ('--settings=/different.json',)}),
                ('its folder is a link', lambda path: (self.home.rename(self.work / 'real-home'), self.home.symlink_to(self.work / 'real-home')), {}),
                ('replaced with the same text', lambda path: (shutil.copy(path, path.with_suffix('.copy')), path.with_suffix('.copy').replace(path)), {}),
                ('others may read it', lambda path: path.chmod(0o644), {}), ('its group may read it', lambda path: path.chmod(0o640), {}),
                ('it is another flag', nothing, {'flag': '--other'}), ("the record is another launch's", nothing, {'sha256': '0' * 64}),
                ("another launch's file", nothing, {'launch': None})]
        for label, change, wrong in rows:
            with self.subTest(label):
                launch, neighbor = str(uuid4()), str(uuid4())
                argv, held = self.keep(launch=launch)
                self.keep(SECRET + '  ', neighbor)
                change(self.home / f'{launch}.json')
                held = {**held, **{key: value for key, value in wrong.items() if key in held}}
                with self.assertRaisesRegex(LaunchRefused, r'so the agent was not started\. Start it again\.$') as found:
                    self.check(wrong.get('argv', (*argv, *wrong.get('more', ()))), held, neighbor if 'launch' in wrong else launch)
                self.assertNotIn('sk-secret', str(found.exception))
                if self.home.is_symlink():
                    self.home.unlink()
                    (self.work / 'real-home').rename(self.home)
                private_files.remove(self.run_root, held['family'], launch)
                self.assertTrue((self.home / f'{neighbor}.json').exists())
        launch = str(uuid4())
        argv, held = self.keep(launch=launch)
        with self.subTest('it cannot be locked'), (self.home / f'{launch}.json').open('rb') as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            with self.assertRaisesRegex(LaunchRefused, 'cannot be read and locked'):
                self.check(argv, held, launch)
            fcntl.flock(other, fcntl.LOCK_UN)
            with patch.object(private_files.fcntl, 'flock', side_effect=OSError(45, 'not supported')), self.assertRaises(LaunchRefused):
                self.check(argv, held, launch)
        with self.subTest('it is locked before it is read'):
            order = []
            real = private_files.open_regular
            def opened(*args, **options):
                handle = real(*args, **options)
                class Seen:
                    def read(self): order.append('read'); return handle.read()
                    def fileno(self): return handle.fileno()
                    def close(self): order.append('close'); handle.close()
                return Seen()
            with patch.object(private_files, 'open_regular', opened), patch.object(private_files.fcntl, 'flock', side_effect=lambda *_: order.append('lock')):
                self.check(argv, held, launch)
                self.assertEqual(order, ['lock', 'read'])
                with self.assertRaises(LaunchRefused):
                    self.check(argv, {**held, 'sha256': ''}, launch)
                self.assertEqual(order[2:], ['lock', 'read', 'close'])
        for label, swap in (('its folder becomes a link as the file is opened', lambda: (self.home.rename(self.work / 'held-home'), self.home.symlink_to(self.work / 'held-home'))),
                            ('its file is replaced as it is opened', lambda: (shutil.copy(self.home / f'{launch}.json', self.home / 'copy'),
                                                                               (self.home / 'copy').replace(self.home / f'{launch}.json')))):
            with self.subTest(label):
                real = private_files.open_regular
                def opened(*args, **options):
                    handle = real(*args, **options)
                    swap()
                    return handle
                with patch.object(private_files, 'open_regular', opened), self.assertRaisesRegex(LaunchRefused, 'so the agent was not started'):
                    self.check(argv, held, launch)
                if self.home.is_symlink():
                    self.home.unlink()
                    (self.work / 'held-home').rename(self.home)
                argv, held = self.keep(launch=launch)
        with self.subTest('a task that mentions the flag'):
            self.check((*argv, '--', '--settings=/x and more'), held, launch).close()
        with self.check(argv, held, launch) as handle:
            self.assertFalse(os.get_inheritable(handle.fileno()))  # the program's own commands could read it there
        with self.subTest('a family that names another folder'):
            outside = self.work / 'x-settings' / f'{launch}.json'
            outside.parent.mkdir()
            outside.write_text(SECRET)
            spelled = str(self.run_root / '../x-settings' / f'{launch}.json')
            with self.assertRaises(LaunchRefused):
                self.check(('claude', '--settings', spelled), {**held, 'family': '../x'}, launch)
            private_files.remove(self.run_root, '../x', launch)
            self.assertTrue(outside.exists())

    def test_only_this_user_can_read_it_and_it_is_never_half_written(self):
        """Other users of the computer could read the secret again, or an empty file could start Claude without limits."""
        launches = [str(uuid4()), str(uuid4())]
        kept = [self.keep(SECRET + ' ' * number, launch) for number, launch in enumerate(launches)]
        for number, (argv, held) in enumerate(kept):
            path = self.home / f'{launches[number]}.json'
            self.assertEqual(argv, ('claude', '--settings', str(path), '--name', 'x'))
            self.assertEqual((path.read_text(), path.stat().st_mode & 0o777), (SECRET + ' ' * number, 0o600))
        self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
        before = sorted(os.listdir(self.home))
        for label, target in (('the write', 'os.fsync'), ('the rename', 'os.replace')):
            with self.subTest(f'{label} fails'), patch(f'multiverse.runtime.launch_files.{target}', side_effect=OSError('full')):
                with self.assertRaises(OSError):
                    self.keep('other', launches[0])
                with self.assertRaises(OSError):
                    self.keep('other')
            self.assertEqual(sorted(os.listdir(self.home)), before)
            self.assertEqual((self.home / f'{launches[0]}.json').read_text(), SECRET)
        with self.subTest('a file that is a link'):
            aim = self.work / 'aim'
            aim.write_text('mine')
            launch = str(uuid4())
            (self.home / f'{launch}.json').symlink_to(aim)
            with self.assertRaises((OSError, ValueError)):
                self.keep('other', launch)
            self.assertEqual(aim.read_text(), 'mine')
        for label, replace in (('is a link', lambda elsewhere: self.home.symlink_to(elsewhere)), ('others may read', lambda _: self.home.mkdir() or self.home.chmod(0o755))):
            with self.subTest(f'a folder that {label}'):
                self.home.rename(self.work / f'moved-{uuid4()}')
                elsewhere = self.work / f'elsewhere-{uuid4()}'
                elsewhere.mkdir(mode=0o700)
                replace(elsewhere)
                with self.assertRaises((OSError, ValueError)):
                    self.keep()
                self.assertEqual((os.listdir(elsewhere), [name for name in os.listdir(self.home) if name.endswith('.json')]), ([], []))
                self.home.unlink() if self.home.is_symlink() else self.home.rmdir()
                self.home.mkdir(mode=0o700)

    def test_only_the_file_of_a_launch_that_ended_is_removed(self):
        """A running agent needs its file at /restart, and nothing else in there may go. mv2 remove takes what a crashed
        launch left, which would otherwise stay with its secret for good."""
        ended, live = str(uuid4()), str(uuid4())
        self.keep(launch=live)
        left = lambda: {path.name for path in self.home.iterdir()}
        argv, held = self.keep(launch=ended)
        for label, lock in (('a runner holds it', fcntl.LOCK_SH), ('another process holds it', fcntl.LOCK_EX)):
            with self.subTest(label), (self.home / f'{ended}.json').open('rb') as other:
                fcntl.flock(other, lock)
                private_files.remove(self.run_root, 'claude', ended)
                self.assertEqual(left(), {f'{ended}.json', f'{live}.json'})
        with self.subTest('the recorded file was replaced before cleanup'):
            path = self.home / f'{ended}.json'
            original = path.with_suffix('.original')
            path.rename(original)
            path.write_text('replacement')
            private_files.remove(self.run_root, 'claude', ended, file_identity=held['file'])
            self.assertEqual(path.read_text(), 'replacement')
            original.replace(path)
        private_files.remove(self.run_root, 'claude', ended, file_identity=held['file'])
        self.assertEqual(left(), {f'{live}.json'})
        for label, launch, family in (('gone already', ended, 'claude'), ('no launch', None, 'claude'), ('another family', live, 'other'),
                                      ('a path', f'../claude-settings/{live}', 'claude')):
            with self.subTest(label):
                private_files.remove(self.run_root, family, launch)
                self.assertEqual(left(), {f'{live}.json'})
        aim = self.work / 'aim.json'
        aim.write_text('mine')
        for label, make in (('a link', lambda path: path.symlink_to(aim)), ('a pipe', os.mkfifo), ('a folder', Path.mkdir)):
            with self.subTest(label):
                launch = str(uuid4())
                make(self.home / f'{launch}.json')
                private_files.remove(self.run_root, 'claude', launch)
                self.assertIn(f'{launch}.json', left())
                self.assertTrue(aim.exists())
        with self.subTest('its folder is a link'):
            elsewhere = self.work / 'elsewhere'
            self.home.rename(elsewhere)
            self.home.symlink_to(elsewhere)
            private_files.remove(self.run_root, 'claude', live)
            self.assertTrue((elsewhere / f'{live}.json').exists())
            self.home.unlink()
            elsewhere.rename(self.home)
        for label, swap in (('its folder is swapped once the file is locked', lambda: (self.home.rename(self.work / 'swapped'), self.home.mkdir(mode=0o700))),
                            ('its name is given to another file once it is locked', lambda: None)):
            with self.subTest(label):
                launch = str(uuid4())
                self.keep(launch=launch)
                real = fcntl.flock
                def swapped(handle, how):
                    real(handle, how)
                    swap()
                    (self.home / f'{launch}.json.new').write_text('another')
                    (self.home / f'{launch}.json.new').rename(self.home / f'{launch}.json')
                with patch.object(private_files.fcntl, 'flock', swapped):
                    private_files.remove(self.run_root, 'claude', launch)
                self.assertEqual((self.home / f'{launch}.json').read_text(), 'another')
                if 'swapped' in label:
                    self.assertFalse((self.work / 'swapped' / f'{launch}.json').exists())  # the file it locked is gone

        def agent(name, host, latest_env=None):
            """A stopped agent with an older launch's file and its latest launch's, both left as by a crash."""
            agent_id = str(uuid4())
            directory = self.root / 'state' / 'agents' / agent_id
            write(directory / 'properties.json', {'id': agent_id, 'name': name, 'harness': 'claude',
                                                  'universe_id': read(self.root / 'universe.json')['id'], 'workspace': str(self.work)})
            launches = [str(uuid4()), str(uuid4())]
            for launch in launches:
                _, held = self.keep(launch=launch)
                env = {'MV2_AGENT_ID': agent_id, 'MV2_LAUNCH_ID': launch, 'MV2_RUN_DIR': str(self.run_root)}
                launch_files.ensure_launch_dir(directory, launch)
                launch_files.write_request(directory, launch, {'private_file': held, 'env': {**env, **(latest_env or {})} if launch == launches[-1] else env})
            write(directory / 'runtime.json', {'launch_id': launches[-1], 'state': 'stopped', 'host': host, 'run_directory': str(self.run_root)})
            return [self.home / f'{launch}.json' for launch in launches]
        stopped = patch.object(relocate, 'observe', lambda *args, **kwargs: {'live': 'stopped', 'reason': ''})
        here = socket.gethostname()
        # Only the latest launch's file goes, from this computer, with its request as runtime.json proves it; an older
        # launch's is named, never removed.
        for label, host, latest_env, hold, removed in (
                ('here', here, None, False, True), ('on another computer', 'another', None, False, False),
                ('no host recorded', None, None, False, False), ('held', here, None, True, False),
                ("saved as another agent's", here, {'MV2_AGENT_ID': str(uuid4())}, False, False),
                ("saved as another launch's", here, {'MV2_LAUNCH_ID': str(uuid4())}, False, False),
                ('another run folder', here, {'MV2_RUN_DIR': str(self.work / 'elsewhere')}, False, False)):
            with self.subTest(f'mv2 remove: {label}'), stopped:
                name = label.replace(' ', '-').replace("'", '')
                older, latest = agent(name, host, latest_env)
                with latest.open('rb') as other:
                    if hold:
                        fcntl.flock(other, fcntl.LOCK_SH)
                    reply = remove_tool.cli_run(self.root, target=name)
                self.assertEqual((older.exists(), latest.exists()), (True, not removed))
                self.assertEqual([f'Left {path}' in reply for path in (older, latest)], [True, not removed], reply)
                for path in (older, latest):
                    path.unlink(missing_ok=True)
        with self.subTest('mv2 remove: another file now has the name'), stopped:
            older, latest = agent('replaced', here)
            swap = latest.with_name('swap')
            swap.write_text('another')  # made while the original is there, so it never takes its inode
            swap.replace(latest)
            record = relocate.remove_agent(self.root, 'replaced')
            self.assertEqual((latest.read_text(), record['left']), ('another', [str(path) for path in sorted((older, latest), key=lambda path: path.stem)]))
            for path in (older, latest):
                path.unlink()
        with self.subTest('mv2 remove: a failure there never stops the removal, and is said'), stopped:
            files = agent('failing', here)
            with patch.object(private_files, 'remove_launches', side_effect=OSError('no')):
                record = relocate.remove_agent(self.root, 'failing')
            self.assertEqual(list((self.root / 'state' / 'agents').iterdir()), [])
            self.assertEqual(record['left'], ["the private files of its launches, which could not be checked (OSError)"])
            for path in files:
                path.unlink()
