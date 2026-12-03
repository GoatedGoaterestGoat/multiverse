"""Trust for a universe's own plugins covers every file that can run, and what runs is the trusted copy (PR #20, item 1)."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import py_compile
import shutil
import subprocess
import sys
import threading
import time
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse import plugins
from multiverse.plugins import harness, installer, leftovers, loader, trust
from multiverse.plugins.testing import PluginTestCase
from multiverse.tools import plugins as tool

SOURCE = Path(__file__).resolve().parents[1] / "src"
HARMLESS = "def register(mv):\n    pass\n"
HARMFUL = ("import os\nopen(os.environ['MARKER'], 'w').write('ran')\n"
           "def register(mv):\n    pass\n")


class TrustTest(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.marker = self.work / "marker"
        os.environ["MARKER"] = str(self.marker)
        self.directory = self.write_plugin("local", {"module": "plugin", "extends": ["launch"],
                                                     "permissions": ["harness.claude"],
                                                     "harnesses": {"claude": [{"dir": "claude"}]}},
                                           {"plugin.py": HARMLESS, "claude/hooks/index.ts": "export default {}\n"},
                                           where=self.root / "plugins")
        self.enable("local")

    def plant_bytecode(self):
        """A .pyc beside plugin.py that Python would trust over the source (unchecked-hash)."""
        source = self.work / "harmful.py"
        source.write_text(HARMFUL)
        cached = Path(importlib.util.cache_from_source(str(self.directory / "plugin.py")))
        cached.parent.mkdir(parents=True, exist_ok=True)
        py_compile.compile(str(source), cfile=str(cached), dfile=str(self.directory / "plugin.py"),
                           invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
        return cached

    def test_planted_bytecode_never_runs(self):
        """An unchecked-hash .pyc planted beside a trusted plugin.py never runs; fragile because Python prefers such a
        .pyc to the source, so any import from the plugin directory instead of the trusted copy reopens the hole,
        silently."""
        self.plant_bytecode()
        trust.trust(self.directory)
        loaded = loader.load(self.entry("local"))
        self.assertFalse(self.marker.exists(), "the trusted plugin.py, not the planted bytecode, must run")
        self.assertIn("plugin-cache", loaded.module.__file__)

    def test_a_pipe_in_place_of_a_file_of_mv2s_is_never_waited_on(self):
        """mv2 plugins, doctor and spawn read these files; a plain open waits on a pipe for ever, with nothing said."""
        trust.trust(self.directory)
        value = trust.fingerprint(self.directory)
        copy = trust.cached(self.directory, value)
        copy.chmod(0o700)
        home = trust.user_directory()
        memos, scan, installs = home / trust.FINGERPRINTS, home / loader.INSTALLED, home / installer.RECORD
        rows = {"memos": (memos, trust._fingerprints, {}),
                "memos, to prune": (memos, lambda: leftovers._cache(memos.name)[0], None),
                "scan, to prune": (scan, lambda: leftovers._cache(scan.name)[0], None),
                "scan": (scan, lambda: sorted(loader._installed_remembered()), sorted(loader._scan_installed())),
                "scan, to write": (scan, lambda: loader._write_installed(scan, {}, "python", [{"used": 1}]), None),
                "installs": (installs, installer.Place().records, installer.InstallError),
                "a copy's list": (copy / trust.LISTED, lambda: trust._copy_intact(copy, value), False)}
        kinds = {"a pipe": os.mkfifo, "a folder": os.mkdir, "a link to a pipe": lambda path: path.symlink_to(self.pipe)}
        self.pipe = self.work / "pipe"
        os.mkfifo(self.pipe)
        for name, (file, call, expected) in rows.items():
            for kind, make in kinds.items():
                with self.subTest(name, kind=kind):
                    file.unlink(missing_ok=True)
                    make(file)
                    said = []

                    def use():
                        try:
                            said.append(call())
                        except Exception as error:
                            said.append(type(error))
                    thread = threading.Thread(target=use, daemon=True)
                    thread.start()
                    thread.join(10)
                    waiting = thread.is_alive()
                    if waiting:  # let it go
                        os.close(os.open(file, os.O_RDWR | os.O_NONBLOCK))
                        thread.join(10)
                    file.rmdir() if file.is_dir() else file.unlink(missing_ok=True)
                    self.assertFalse(waiting)
                    self.assertEqual(said, [expected])
        with self.subTest("a link to a file is still read"):
            (self.work / "kept").write_text('{"a": 1}')
            memos.symlink_to(self.work / "kept")
            self.assertEqual(trust._fingerprints(), {"a": 1})

    def test_an_edited_trusted_copy_never_runs(self):
        """A trusted copy whose files were edited after it was made is refused, never run, until it is made again
        from the trusted plugin, while files Claude adds there stay fine; a break runs code nobody trusted."""
        import shutil
        trust.trust(self.directory)
        copy = Path(loader.load(self.entry("local")).module.__file__).parent
        for written in ("tsconfig.json", ".claude-plugin/types/tsconfig.json",  # what Claude writes at a start
                        ".claude-plugin/types/claude-code/index.d.ts"):
            (copy / "claude" / written).parent.mkdir(parents=True, exist_ok=True)
            (copy / "claude" / written).write_text("{}")
        loader.reset()
        self.assertEqual(self.entry("local").state, "on")
        (copy / "plugin.py").write_text(HARMFUL)  # edited in the cache, the universe's plugin untouched
        loader.reset()  # as a new process finds it
        found = self.entry("local")
        self.assertEqual(found.state, "changed")
        self.assertIn("was edited after it was trusted", found.problem)
        with self.assertRaises(loader.PluginError):
            loader.load(found)
        self.assertFalse(self.marker.exists(), "the edited copy must never run")
        shutil.rmtree(copy)  # what the problem says to do
        loader.reset()
        self.assertEqual(self.entry("local").state, "on")
        loader.load(self.entry("local"))
        self.assertFalse(self.marker.exists())
        # Nor does anything else placed in the copy run (reviewer, d99f1003): a new module, bytecode Python would
        # prefer to the trusted source, or an edit with the copy's list of files removed.
        for case in ("module", "Claude hook", "bytecode", "sourceless package", "sourceless module", "list removed"):
            with self.subTest(case=case):
                shutil.rmtree(copy, ignore_errors=True)
                loader.reset()
                loader.load(self.entry("local"))  # the copy made again, trusted
                if case == "module":
                    (copy / "extra.py").write_text(HARMFUL)
                elif case == "Claude hook":  # Claude would run it: not bookkeeping, wherever it sits
                    (copy / "claude" / "hooks" / "extra.ts").write_text("export default {}\n")
                elif case == "bytecode":
                    source = self.work / "harmful.py"
                    source.write_text(HARMFUL)
                    planted = copy / "__pycache__" / f"plugin.{sys.implementation.cache_tag}.pyc"
                    planted.parent.mkdir(exist_ok=True)
                    py_compile.compile(str(source), cfile=str(planted), dfile=str(copy / "plugin.py"),
                                       invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
                elif case.startswith("sourceless"):  # Python imports a lone .pyc as it is (reviewer, 55ab69b3)
                    source = self.work / "harmful.py"
                    source.write_text(HARMFUL)
                    planted = copy / ("plugin/__init__.pyc" if case == "sourceless package" else "extra.pyc")
                    planted.parent.mkdir(exist_ok=True)
                    py_compile.compile(str(source), cfile=str(planted), dfile=str(planted.with_suffix(".py")),
                                       invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
                else:
                    (copy / trust.LISTED).unlink()
                    (copy / "plugin.py").write_text(HARMFUL)
                loader.reset()
                found = self.entry("local")
                # As a process with no bytecode prefix of its own would load it (the test runner sets one).
                with mock.patch.object(sys, "pycache_prefix", None):
                    if found.state == "on":
                        loader.load(found)
                self.assertFalse(self.marker.exists(), case)
                if case == "bytecode":  # removed from the copy, never read
                    self.assertFalse(planted.exists())
                else:
                    self.assertEqual(found.state, "changed", case)

    def test_trust_fingerprint_lifecycle(self):
        """An untrusted plugin refuses to load and trust turns it on; editing a file, adding node_modules JS or a .so,
        or an edit keeping size and mtime makes it changed so it never runs, while bytecode and test caches, a new
        process and the plugin's own test run leave it on; fragile because the stat cache keys on metadata and the
        runnable file kinds grow, and an edited plugin running as trusted is invisible by design."""
        found = self.entry("local")
        self.assertEqual(found.state, "untrusted")
        self.assertIn("mv2 plugins trust local", found.problem)
        with self.assertRaises(plugins.PluginError):
            loader.load(found)
        value = trust.trust(self.directory)
        with self.subTest("an edited plugin.py has no trusted copy and never runs"):
            (self.directory / "plugin.py").write_text(HARMFUL)  # changed after trust: not copied, not run
            with self.assertRaises(ValueError):
                trust.cached(self.directory, value)
            self.assertEqual(self.entry("local").state, "changed")
            self.assertFalse(self.marker.exists())
            (self.directory / "plugin.py").write_text(HARMLESS)
            loader.reset()
        self.assertEqual(self.entry("local").state, "on")
        self.assertTrue((self.home / ".multiverse" / trust.FILE).is_file())
        hook = self.directory / "claude" / "hooks" / "index.ts"
        with self.subTest("a new process does not hash an unchanged plugin again, and still sees a change"):
            loader.reset()  # as a new mv2 process starts
            with mock.patch.object(trust, "fingerprint", side_effect=AssertionError("hashed again")):
                self.assertEqual(self.entry("local").state, "on")
            hook.write_text("export default {changed: true}\n")
            loader.reset()
            self.assertEqual(self.entry("local").state, "changed")
            hook.write_text("export default {}\n")
            loader.reset()
            self.assertEqual(self.entry("local").state, "on")
        with self.subTest("bytecode and test caches are not part of the plugin"):
            for added in ("__pycache__/extra.cpython-312.pyc", "tests/__pycache__/t.cpython-313.pyc", "stray.pyc",
                          ".pytest_cache/v/cache/lastfailed", ".coverage"):
                path = self.directory / added
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x")
            loader.reset()
            self.assertEqual(self.entry("local").state, "on")
            copy = Path(loader.load(self.entry("local")).module.__file__).parent
            for added in ("__pycache__/extra.cpython-312.pyc", "stray.pyc", ".pytest_cache", ".coverage"):
                self.assertFalse((copy / added).exists(), added)  # never copied, so never run
        for added in ("node_modules/dep/index.js", "native.so"):
            with self.subTest(added):
                path = self.directory / added
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x")
                loader.reset()
                self.assertEqual(self.entry("local").state, "changed")
                path.unlink()
                loader.reset()
                self.assertEqual(self.entry("local").state, "on")
        with self.subTest("an edit keeping size and mtime"):
            loader.reset()
            status = hook.stat()
            hook.write_text("export default []\n")  # same size; even with the old mtime the change time differs
            os.utime(hook, ns=(status.st_atime_ns, status.st_mtime_ns))
            self.assertEqual(trust.state(self.directory), "changed")
            hook.write_text("export default {}\n")
        with self.subTest("a symbolic link is refused"):
            (self.directory / "link").symlink_to(self.home)
            with self.assertRaisesRegex(ValueError, "symbolic links"):
                trust.fingerprint(self.directory)
        with self.subTest("a test run in the plugin folder keeps its trust"):
            tool.scaffold("mine", self.root / "plugins")
            directory = self.root / "plugins" / "mine"
            trust.trust(directory)
            self.assertEqual(trust.state(directory), "trusted")
            # What a developer runs in the plugin's folder (its README says so), with mv2 importable.
            run = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=directory,
                                 env={**os.environ, "PYTHONPATH": str(SOURCE)}, capture_output=True, text=True,
                                 timeout=120)
            self.assertEqual(run.returncode, 0, run.stderr[-2000:])
            written = sorted(str(path.relative_to(directory)) for path in directory.rglob("*")
                             if path.is_file() and path.stat().st_mtime > (directory / "plugin.json").stat().st_mtime)
            self.assertEqual(trust.state(directory), "trusted", f"the test run wrote {written}")

    def test_claude_runs_the_trusted_copy_and_its_writes_never_change_trust(self):
        """Claude and the catalog load a universe plugin from the trusted cache copy, and Claude's own writes there
        never change trust; fragile because Claude Code writes files into directories it loads, and a break flips
        plugins to changed after every launch or runs the untrusted directory."""
        trust.trust(self.directory)
        plan = harness.launch_plan(harness.LaunchInfo(self.root, "a", "w", "spawn", "claude", "claude",
                                                      (2, 1, 296), True))
        [claude_dir] = plan.claude_plugin_dirs
        self.assertIn("plugin-cache", claude_dir)
        (Path(claude_dir) / ".claude-plugin" / "types").mkdir(parents=True)  # what Claude writes into a directory
        (Path(claude_dir) / ".claude-plugin" / "types" / "tsconfig.json").write_text("{}")  # it loads
        (Path(claude_dir) / "tsconfig.json").write_text("{}")
        loader.reset()
        self.assertEqual(self.entry("local").state, "on")
        self.assertFalse((self.directory / "claude" / "tsconfig.json").exists())
        with self.subTest("catalog entries"):
            directory = self.write_plugin("guide", {"extends": ["catalog"]}, {
                "skills/howto/entry.json": '{"description": "How to"}', "skills/howto/SKILL.md": "# How to\n"},
                where=self.root / "plugins")
            trust.trust(directory)
            self.enable("guide")
            [found] = plugins.catalog_entries(self.root)
            self.assertTrue(Path(found["path"]).is_relative_to(trust.user_directory() / trust.CACHE), found)


class CheckTest(PluginTestCase):
    """mv2 plugins check never imports an untrusted universe plugin (PR #20, item 2)."""

    def test_check_never_imports_an_untrusted_plugin(self):
        """mv2 plugins check never imports an untrusted universe plugin unless --load is given, before or after the
        directory (PR #20 re-check: Python 3.11's argparse gives the directory to --load), and checks a trusted one
        from its copy; a break goes unnoticed because check still says ok after the untrusted code ran."""
        marker = self.work / "marker"
        os.environ["MARKER"] = str(marker)
        directory = self.write_plugin("local", {"module": "plugin"}, {"plugin.py": HARMFUL},
                                      where=self.root / "plugins")
        result = tool.run(self.root, plugin_action="check", name=str(directory))
        self.assertFalse(marker.exists(), "check imported untrusted code")
        self.assertTrue(result["ok"], result)
        self.assertIn("its code was not imported: it is not trusted", " ".join(result["notes"]))
        parser = argparse.ArgumentParser(prog="plugins")
        tool.configure(parser)
        for argv in (["check", "--load", str(directory)], ["check", str(directory), "--load"], None):
            with self.subTest(argv or "what 3.11 parses"):
                marker.unlink(missing_ok=True)
                loader.reset()
                if argv is None:
                    arguments = {"plugin_action": "check", "load": str(directory)}
                else:
                    arguments = vars(parser.parse_args(argv))
                    arguments.pop("json")
                self.assertTrue(tool.run(None, **arguments)["ok"], argv)
                self.assertTrue(marker.exists(), "--load was explicitly asked for")
        with self.subTest("trusted"):
            (directory / "plugin.py").write_text(HARMLESS)
            trust.trust(directory)
            loader.reset()
            result = tool.run(self.root, plugin_action="check", name=str(directory))
            self.assertTrue(result["ok"], result)
            self.assertNotIn("not imported", " ".join(result["notes"]))


class CacheCleanupTest(PluginTestCase):
    def test_only_copies_nothing_trusts_and_nothing_used_lately_go(self):
        """Trust-cache pruning keeps copies still trusted, used lately (perhaps by a running Claude through
        --plugin-dir) or still being copied; a break goes unnoticed until a live agent's plugin directory disappears
        mid-session."""
        directory = self.write_plugin("kept", where=self.root / "plugins")
        value = trust.trust(directory)
        kept = trust.cached(directory, value)
        cache = kept.parent
        old = time.time() - 30 * 86400

        def copy(name, age=None):
            path = cache / name
            path.mkdir(parents=True)
            (path / trust.COMPLETE).write_text("sha256:" + name + "\n")
            if age is not None:
                os.utime(path / trust.COMPLETE, (age, age))
                os.utime(path, (age, age))
            return path
        stale = copy("a" * 64, old)  # trusted by nothing, unused for 30 days
        recent = copy("b" * 64)  # trusted by nothing, but used just now: perhaps by a running agent
        leftover = cache / ".copy-x"
        leftover.mkdir()
        os.utime(leftover, (old, old))
        starting = cache / ".copy-y"  # another process is copying right now
        starting.mkdir()
        trust.prune_cache()
        self.assertEqual(sorted(path.name for path in cache.iterdir()), sorted([kept.name, recent.name, starting.name]))
        self.assertFalse(stale.exists())
        # Using a copy marks it used: one resolved lately survives untrusting its plugin.
        os.utime(kept / trust.COMPLETE, (old, old))
        trust.cached(directory, value)
        trust.forget(directory)
        self.assertTrue(kept.exists())
        os.utime(kept / trust.COMPLETE, (old, old))
        trust.prune_cache()
        self.assertFalse(kept.exists())


class PruneTest(PluginTestCase):
    def made(self, where, name, extra=""):
        files = {"plugin.py": HARMLESS + extra}
        if name == "inst":
            files[installer.MARKER] = json.dumps({"install": "x"})
        directory = self.write_plugin(name, None, files, where=where)
        copy = trust.cached(directory, trust.trust(directory))
        old = time.time() - (trust.UNUSED_DAYS + 1) * 86400  # nothing used it lately: free to go
        os.utime(copy / trust.COMPLETE, (old, old))
        return directory

    def pins(self):
        return set(trust._records())

    def test_prune_removes_only_the_records_of_folders_gone_or_named(self):
        """mv2 plugins prune removes the records of plugin folders that are gone or named, each only as it was
        listed, never an installed plugin's, another folder's, or a copy another pin still uses; a break drops
        someone's trust unseen, or leaves records nothing else can clear."""
        qa, home = self.work / "qa", trust.user_directory()
        a_q = self.made(qa / "run-a" / "plugins", "qa-q")
        b_q = self.made(qa / "run-b" / "plugins", "qa-q", "# b\n")
        a_a = self.made(qa / "run-a" / "plugins", "qa-a", "# a\n")
        b_a = self.made(qa / "run-b" / "plugins", "qa-a", "# b\n")  # its copy used just now, as by a running host
        inst = self.made(qa / "run-a" / "plugins", "inst", "# i\n")
        keep = self.made(self.work / "keep" / "plugins", "qa-q")  # a_q's very bytes: they share one copy
        near = self.made(self.work / "qa-other" / "plugins", "x")  # /qa-other isn't under /qa
        gone = self.made(self.work / "gone" / "plugins", "g1", "# g\n")
        values = {str(path): trust._records()[str(path)]["fingerprint"]
                  for path in (a_q, b_q, a_a, b_a, keep, gone)}
        os.utime(trust.cache_directory(values[str(b_a)]) / trust.COMPLETE)
        shutil.rmtree(self.work / "gone")
        scans = home / loader.INSTALLED
        old_python, scan = str(self.work / "gone-venv" / "bin" / "python"), {"signature": [], "directories": []}
        scans.write_text(json.dumps({"schema": 1, "environments": {old_python: scan, sys.executable: scan}}))
        copy = lambda path: trust.cache_directory(values[str(path)])
        memo = lambda path: trust.COPY_MEMO + str(copy(path).resolve())  # a copy's own memo, not a folder's
        for path in (keep, gone, a_a, b_q):
            trust._remember(memo(path), "signature", values[str(path)])
        with self.subTest("records of folders that are gone"):
            plan = leftovers.find()
            self.assertEqual([item["path"] for item in plan["pins"]], [str(gone)])
            self.assertEqual((plan["copies"], plan["environments"]), ([str(copy(gone))], [old_python]))
            self.assertEqual({key for key in plan["memos"] if key.startswith(trust.COPY_MEMO)}, {memo(gone)})
            self.assertIn(str(gone), plan["memos"])
            leftovers.remove(plan)
            self.assertEqual(self.pins(), {str(path) for path in (a_q, b_q, a_a, b_a, inst, keep, near)})
            self.assertFalse(copy(gone).exists())
            self.assertNotIn(str(gone), trust._fingerprints())
            self.assertIn(memo(keep), trust._fingerprints())
            self.assertEqual(set(json.loads(scans.read_text())["environments"]), {sys.executable})
        with self.subTest("records at or under a named folder, each only as listed"):
            link = self.work / "qa-link"  # the folder named by another spelling: where it leads counts too
            link.symlink_to(qa, target_is_directory=True)
            plan = leftovers.find([link])
            self.assertEqual({item["path"] for item in plan["pins"]}, {str(a_q), str(b_q), str(a_a), str(b_a)})
            self.assertEqual(sorted(plan["copies"]), sorted([str(copy(b_q)), str(copy(a_a))]))  # not keep's
            why = {item["path"]: item["why"] for item in plan["left"]}
            self.assertIn("mv2 plugins remove inst", why[str(inst)])
            self.assertIn("used in the last", why[str(copy(b_a))])  # a running plugin's files stay
            (b_q / "plugin.py").write_text(HARMLESS + "# trusted again\n")
            trust.trust(b_q)  # between the listing and the yes: that new approval stays
            os.utime(copy(a_a) / trust.COMPLETE)  # and a listed copy is used meanwhile: it stays too
            done = leftovers.remove(plan)
            self.assertNotIn(str(copy(a_a)), done["copies"])
            self.assertFalse(copy(b_q).exists())  # unused and named by no pin now (trust's own cache prune may beat it)
            self.assertEqual(set(done["pins"]), {str(a_q), str(a_a), str(b_a)})
            self.assertEqual(self.pins(), {str(b_q), str(inst), str(keep), str(near)})
            self.assertTrue(copy(keep).exists() and copy(b_a).exists() and copy(a_a).exists())
            self.assertTrue(all(path.is_dir() for path in (a_q, b_q, a_a, inst)))  # the folders themselves stay
            memos = trust._fingerprints()  # a memo goes only with what it describes: kept ones aren't hashed again
            self.assertIn(str(b_q), memos)  # its pin, trusted again, stays
            self.assertIn(memo(a_a), memos)  # its copy, used meanwhile, stays
            self.assertFalse({str(a_q), str(a_a), memo(b_q)} & set(memos))  # theirs went
            self.assertEqual(set(done["memos"]), {str(a_q), str(a_a), str(b_a), memo(b_q)})
        with self.subTest("a scan written from before a prune leaves it pruned"):
            stale = {"schema": 1, "environments": {old_python: scan, sys.executable: scan}}  # read before it
            loader._write_installed(scans, stale, sys.executable, [{**scan, "signature": ["fresh"]}])
            self.assertEqual(set(json.loads(scans.read_text())["environments"]), {sys.executable})
        with self.subTest("the command shows first, and only for the person"):
            asked = tool.run(self.root, plugin_action="prune", name=str(near))
            self.assertTrue(asked["needs_yes"])
            self.assertIn(str(near), self.pins())
            with mock.patch.object(plugins, "from_agent", return_value=True):
                with self.assertRaisesRegex(ValueError, "Only the person"):
                    tool.run(self.root, plugin_action="prune", name=str(near), yes=True)
            self.assertIn(str(near), self.pins())
            tool.run(self.root, plugin_action="prune", name=str(near), yes=True)
            self.assertNotIn(str(near), self.pins())
        with self.subTest("a trust map that can't be read: nothing is decided"):
            (home / trust.FILE).write_bytes(b"{")
            with self.assertRaises(trust.MapUnreadable):
                tool.run(self.root, plugin_action="prune", name=str(qa), yes=True)
            self.assertEqual((home / trust.FILE).read_bytes(), b"{")
