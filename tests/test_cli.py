"""Default dashboard launch and first-use initialization."""
from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from multiverse import cli, universe
from multiverse.universe import templates
from multiverse.store import read, write
from isolation import isolate
from native_cli import forbidden_python
from test_multiverse import BaseTest


class DefaultDashboardTest(unittest.TestCase):
    def setUp(self):
        isolate(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.enterContext(chdir(self.work))
        self.enterContext(patch.dict(os.environ, {"MV2_UNIVERSE": ""}))
        self.tui = self.enterContext(patch("multiverse.ui.app.start"))

    def launch(self, *args):
        cli.run(cli.parser().parse_args(args))

    def test_bare_mv2_never_initializes_over_or_under_an_existing_universe(self):
        """Bare mv2 never initializes over an existing .multiverse, nests a universe under a parent's, or creates a
        missing -u target; fragile because it is the one command that writes a universe unasked, and a shadowing
        universe looks normal while hiding agents' records."""
        with self.subTest('a parent universe is reused, not rewritten or nested'):
            parent = self.work / "parent"
            root = templates.create(parent / ".multiverse", "existing", workdir=parent)
            before = (root / "universe.json").read_bytes()
            child = parent / "src"
            child.mkdir()
            with chdir(child):
                self.launch()
            self.tui.assert_called_once_with(root)
            self.assertEqual((root / "universe.json").read_bytes(), before)
            self.assertFalse((child / ".multiverse").exists())
            self.tui.reset_mock()
            with self.subTest('an explicit child path must not select its parent'):
                with self.assertRaises(universe.UniverseNotFoundError):
                    self.launch('-u', str(child))
        with self.subTest('a missing selection is not created'):
            missing = self.work / "missing"
            with self.assertRaises(universe.UniverseNotFoundError):
                self.launch("-u", str(missing))
            with patch.dict(os.environ, {"MV2_UNIVERSE": str(missing)}):
                with self.assertRaises(universe.UniverseNotFoundError):
                    self.launch()
            self.assertFalse(missing.exists())
        with self.subTest('existing state that is not a universe is not replaced'):
            root = self.work / ".multiverse"
            root.mkdir()
            sentinel = root / "keep.txt"
            sentinel.write_text("existing data")
            with self.assertRaises(ValueError):
                self.launch()
            write(root / "universe.json", {"schema": 999})
            with self.assertRaisesRegex(ValueError, "Unsupported universe schema"):
                self.launch()
            self.assertEqual(sentinel.read_text(), "existing data")
        self.tui.assert_not_called()


class ExplicitUniverseTest(BaseTest):
    def invoke(self, selected, *command, standalone=False):
        from multiverse.tools import _common, list_agents
        stdout, stderr, code = io.StringIO(), io.StringIO(), 0
        with patch.object(sys, 'argv', ['mv2', '-u', str(selected), *command]), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                if standalone:
                    _common.main(list_agents.configure, list_agents.run)
                else:
                    cli.main()
            except SystemExit as stopped:
                code = stopped.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_explicit_selection_never_runs_in_an_enclosing_universe(self):
        """A mistyped explicit universe must not read, migrate or mutate its otherwise valid parent."""
        self.enterContext(patch.dict(os.environ, {'MV2_UNIVERSE': str(self.root)}))
        folder = self.work / 'ordinary'
        folder.mkdir()
        abandoned = self.root / 'subverses/abandoned'
        (abandoned / 'state/agents').mkdir(parents=True)
        loop = self.work / 'loop'
        loop.symlink_to(loop.name)
        malformed = self.work / 'unsupported'
        write(malformed / 'universe.json', {'schema': 999})
        for index, selected in enumerate((folder, folder / 'missing', abandoned, loop, malformed, '')):
            for standalone in (False, True):
                with self.subTest(selected=selected, standalone=standalone), \
                        patch.object(cli, 'first_use_migration', wraps=cli.first_use_migration) as migration:
                    command = () if standalone else ('list', '--json')
                    code, out, err = self.invoke(selected, *command, standalone=standalone)
                    self.assertEqual(code, 1, (out, err))
                    self.assertIn(str(selected), err)
                    migration.assert_not_called()
            with self.subTest(selected=selected, operation='create'):
                name = 'wrong-target-' + str(index)
                code, out, err = self.invoke(selected, 'subverse', name)
                self.assertEqual(code, 1, (out, err))
                self.assertFalse((self.root / 'subverses' / name).exists())
        with patch('multiverse.plugins.commands') as commands:
            self.assertEqual(cli.plugin_commands(['-u', str(folder), 'echo']), (None, {}))
            commands.assert_not_called()
        child = templates.create(self.root / 'subverses/valid', 'valid', workdir=self.work)
        for selected in (self.root, self.work, child):
            with self.subTest(selected=selected, valid=True):
                self.assertEqual(self.invoke(selected, 'list', '--json')[0], 0)
        # An explicit selection retains the same bounded recovery of a mid-replace marker.
        marker, stat, missing = child / 'universe.json', Path.stat, [2]

        def gap(path, *args, **kwargs):
            if path == marker and missing[0]:
                missing[0] -= 1
                raise FileNotFoundError(2, 'replacement gap', str(path))
            return stat(path, *args, **kwargs)

        with patch.object(Path, 'stat', gap):
            self.assertEqual(self.invoke(child, 'list', '--json')[0], 0)
        self.assertEqual(missing[0], 0)
        # A selection must not silently change between validation and the tool's own fresh read.
        from multiverse.tools import subverse
        for stage in ('migration', 'dispatch'):
            with self.subTest(removed_during=stage):
                selected = templates.create(self.root / 'subverses' / stage, stage, workdir=self.work)
                nested = templates.create(selected / '.multiverse', 'decoy', workdir=self.work)
                module, function = (cli, 'first_use_migration') if stage == 'migration' else (subverse, 'run')
                original = getattr(module, function)

                def removed(*args, **kwargs):
                    (selected / 'universe.json').unlink()
                    return original(*args, **kwargs)

                with patch.object(module, function, side_effect=removed):
                    code, out, err = self.invoke(selected, 'subverse', 'wrong-after-' + stage)
                self.assertEqual(code, 1, (out, err))
                self.assertFalse((self.root / 'subverses' / ('wrong-after-' + stage)).exists())
                self.assertFalse((nested / 'subverses' / ('wrong-after-' + stage)).exists())
                self.assertEqual(universe.resolve(selected / 'state'), nested)  # Selection scope ended.


class CheckoutLauncherTest(BaseTest):
    def _env(self, path_dirs, mv2_python=..., *, extra=None):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith('MV2_') and k != 'PYTHONPATH'}
        env['PATH'] = os.pathsep.join([*(str(d) for d in path_dirs), os.environ.get('PATH', '')])
        if mv2_python is not ...:
            env['MV2_PYTHON'] = str(mv2_python)
        if extra:
            env.update(extra)
        return env

    def _run(self, argv, env, *, cwd=None):
        return subprocess.run(
            argv,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )

    def test_bin_mv2_prefers_mv2_python_and_preserves_arguments(self):
        """A sandboxed agent whose PATH puts an unallowed python3 first fails every bin/mv2 call unless bin/mv2 starts
        directly with an absolute MV2_PYTHON and falls back cleanly while preserving exact argv and symlink resolution."""
        launcher = Path(__file__).resolve().parents[1] / 'bin' / 'mv2'
        self.assertTrue(os.access(launcher, os.X_OK))
        bad_python_dir = forbidden_python(self.work)

        # Wrapper python3 on PATH that proves fallback actually executed PATH python3.
        fallback_dir = self.work / 'fallback-python'
        fallback_dir.mkdir()
        fallback_log = self.work / 'fallback-hits.txt'
        fallback_py = fallback_dir / 'python3'
        fallback_py.write_text(
            '#!/bin/sh\n'
            f'printf "%s\\n" "$0" >> {shlex.quote(str(fallback_log))}\n'
            f'exec {shlex.quote(sys.executable)} "$@"\n'
        )
        fallback_py.chmod(0o700)

        # 1. MV2_PYTHON set to sys.executable: runs real bin/mv2 without touching failing python3 on PATH.
        with self.subTest('MV2_PYTHON set bypasses failing PATH python3'):
            res = self._run(
                [str(launcher), '-u', str(self.root), 'list', '--json'],
                self._env([bad_python_dir], sys.executable),
            )
            self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
            self.assertEqual(json.loads(res.stdout), [])

        # 2. Proof that failing PATH python3 really triggers when MV2_PYTHON is unset.
        with self.subTest('unset MV2_PYTHON hits failing PATH python3'):
            res = self._run(
                [str(launcher), '-u', str(self.root), 'list', '--json'],
                self._env([bad_python_dir]),
            )
            self.assertEqual(res.returncode, 73, (res.stdout, res.stderr))
            self.assertIn('Native fixture used PATH python3', res.stderr)

        # 3. Fallback to PATH python3 when MV2_PYTHON is unset, empty, missing, a folder, non-executable, or relative.
        folder = self.work / 'python-folder'
        folder.mkdir()
        non_exec = self.work / 'non-exec-python'
        non_exec.write_text('#!/bin/sh\nexit 99\n')
        non_exec.chmod(0o600)
        rel_py = self.work / 'py'
        rel_py.write_text('#!/bin/sh\nexit 88\n')
        rel_py.chmod(0o700)
        fallbacks = [
            ('unset', ...),
            ('empty', ''),
            ('missing', self.work / 'missing-python'),
            ('folder', folder),
            ('non-executable', non_exec),
            ('relative-name', 'py'),
            ('relative-path', './py'),
        ]
        for label, value in fallbacks:
            with self.subTest(fallback=label):
                fallback_log.unlink(missing_ok=True)
                res = self._run(
                    [str(launcher), '-u', str(self.root), 'list', '--json'],
                    self._env([fallback_dir], value),
                    cwd=self.work,
                )
                self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
                self.assertEqual(json.loads(res.stdout), [])
                self.assertTrue(fallback_log.is_file(), f'{label} did not fall back to PATH python3')

        # 4. Arguments with spaces, single/double quotes, $, and empty strings survive intact.
        spy_dir = self.work / 'dir with spaces'
        spy_dir.mkdir()
        spy_out = self.work / 'spy-argv.json'
        spy_py = spy_dir / 'spy python'
        spy_py.write_text(
            f'#!{sys.executable}\n'
            'import json, sys\n'
            f'open({str(spy_out)!r}, "w").write(json.dumps(sys.argv[1:]))\n'
        )
        spy_py.chmod(0o700)
        tricky_args = ['two words', "single'quote", 'double"quote', '$MV2_PYTHON', '$(echo nope)', '', 'after-empty', '']
        with self.subTest('tricky arguments preserved verbatim through MV2_PYTHON'):
            res = self._run(
                [str(launcher), *tricky_args],
                self._env([bad_python_dir], spy_py),
            )
            self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
            self.assertEqual(json.loads(spy_out.read_text()), [str(launcher), *tricky_args])

        spy_path_dir = self.work / 'spy-path'
        spy_path_dir.mkdir()
        (spy_path_dir / 'python3').symlink_to(spy_py)
        with self.subTest('tricky arguments preserved verbatim through PATH python3 fallback'):
            spy_out.unlink(missing_ok=True)
            res = self._run(
                [str(launcher), *tricky_args],
                self._env([spy_path_dir]),
            )
            self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
            self.assertEqual(json.loads(spy_out.read_text()), [str(launcher), *tricky_args])

        # Also end-to-end through real mv2 report with tricky summary and empty summary.
        agent_dir = self.root / 'state' / 'agents' / str(uuid4())
        write(agent_dir / 'properties.json', {
            'id': agent_dir.name, 'universe_id': read(self.root / 'universe.json')['id'],
            'name': 'a1', 'phase': 'starting', 'summary': 'init', 'harness': 'claude', 'workspace': str(self.work),
        })
        write(agent_dir / 'runtime.json', {'launch_id': str(uuid4()), 'state': 'stopped', 'status': 'stopped'})
        (agent_dir / '.launch.lock').touch()
        tricky_summary = "two words 'single' \"double\" $MV2_PYTHON $(echo nope)"
        for label, summary in (('tricky', tricky_summary), ('empty', '')):
            with self.subTest(real_mv2_summary=label):
                res = self._run(
                    [str(launcher), '-u', str(self.root), 'report', '--agent', 'a1',
                     '--phase', 'working', '--summary', summary],
                    self._env([bad_python_dir], sys.executable),
                )
                self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
                self.assertEqual(read(agent_dir / 'properties.json').get('summary'), summary)

        # 5. Started by bare name through PATH, through a symlink by path, and through a symlink on PATH.
        link_dir = self.work / 'links'
        link_dir.mkdir()
        named_link = link_dir / 'mv2-link'
        named_link.symlink_to(launcher)
        path_link = link_dir / 'mv2'
        path_link.symlink_to(launcher)
        invocations = [
            ('by name on PATH', ['mv2', '-u', str(self.root), 'list', '--json'], [launcher.parent, bad_python_dir]),
            ('by symlink path', [str(named_link), '-u', str(self.root), 'list', '--json'], [bad_python_dir]),
            ('by symlink name on PATH', ['mv2', '-u', str(self.root), 'list', '--json'], [link_dir, bad_python_dir]),
            ('via python bin/mv2', [sys.executable, str(launcher), '-u', str(self.root), 'list', '--json'], [bad_python_dir]),
        ]
        for label, argv, dirs in invocations:
            with self.subTest(invocation=label):
                res = self._run(argv, self._env(dirs, sys.executable))
                self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
                listed = json.loads(res.stdout)
                self.assertEqual([a['name'] for a in listed], ['a1'])
