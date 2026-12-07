"""PR #20 review 5 follow-ups: a hang record that is shared and cleared, no stale code from a late load, journals
that start again or lose their id, and an older host reading what the new code writes."""
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse import plugins
from multiverse.plugins import events, harness, host, loader, trust
from multiverse.plugins.testing import PluginTestCase
from test_plugin_delivery import Fixture

# Its register() takes whatever the file STEADY_DELAY (outside the plugin, so its files stay the same) says, or
# waits on STEADY_RELEASE when it says "hang".
STEADY = """
import os
import time

def register(mv):
    delay = open(os.environ["STEADY_DELAY"]).read().strip()
    if delay == "hang":
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not os.path.exists(os.environ["STEADY_RELEASE"]):
            time.sleep(0.02)
    else:
        time.sleep(float(delay))
    mv.launch.contribute("claude", lambda info: None)
"""


class HangMarkTest(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.delay, self.release = self.work / "delay", self.work / "release"
        os.environ.update(STEADY_DELAY=str(self.delay), STEADY_RELEASE=str(self.release))
        self.addCleanup(self.release.touch)
        # The brief wait for a plugin that hung before, shorter here so that the loads below can be too.
        self.enterContext(mock.patch.object(loader, "KNOWN_SLOW_WAIT", 0.2))
        self.write_plugin("steady", {"module": "plugin", "extends": ["launch"]}, {"plugin.py": STEADY})
        self.enable("steady")

    def in_a_new_process(self):
        """What one `mv2 spawn` sees: nothing loaded in memory, the record of a hang on disk. (The loads started
        here before go on in their threads, still hanging, as they never would in a process that ended.)"""
        loader.reset()
        return [found.name for found in loader.active(self.root)]

    def test_a_hang_record_is_shared_and_cleared(self):
        """A plugin's hang record makes a new process skip it quickly and refuse launches saying why, and goes on
        load, on a file change or on expiry; a break refuses every launch for good, or makes each wait the whole
        limit again (PR #20 review 4 and 5)."""
        record = trust.user_directory() / loader.LOAD_TIMEOUTS
        self.delay.write_text("hang")
        with mock.patch.object(loader, "LOAD_SECONDS", 0.3), self.assertRaises(loader.PluginError):
            loader.load(self.entry("steady"))  # it hung once: recorded
        directory = str(Path(self.entry("steady").directory).resolve())
        self.assertIn(directory, json.loads(record.read_text())["plugins"])
        with self.subTest("a new process skips it quickly and says why"):
            start = time.monotonic()
            self.assertNotIn("steady", self.in_a_new_process())  # a fresh record: left out, as meant
            self.assertLess(time.monotonic() - start, loader.KNOWN_SLOW_WAIT + 0.4)
        with self.subTest("changed files are waited for in full again"):
            path = Path(directory) / "plugin.py"
            text, status = path.read_text(), path.stat()
            path.write_text(text.replace("time.sleep(0.02)", "time.sleep(0.01)"))
            loader.reset()
            self.assertFalse(loader._known_slow(self.entry("steady")))
            path.write_text(text)
            os.utime(path, ns=(status.st_atime_ns, status.st_mtime_ns))  # the files it hung with, as they were
            loader.reset()
            self.assertTrue(loader._known_slow(self.entry("steady")))
        with self.subTest("an expired record is waited for in full, and its load clears it"):
            self.delay.write_text("0.6")  # from now on it loads in 0.6 s, longer than the short wait
            data = json.loads(record.read_text())
            for item in data["plugins"].values():
                item["until"] = time.time() - 1  # the record is past its time
            record.write_text(json.dumps(data))
            self.assertIn("steady", self.in_a_new_process())  # waited for in full again, and loaded
            self.assertEqual(json.loads(record.read_text())["plugins"], {})  # its load cleared the record

    def test_a_launch_waits_in_full_for_a_plugin_that_hung_before(self):
        """One slow load must not refuse every later launch: a command ends before the load does, so nothing else would
        ever clear the record, and trying again would never help."""
        record = trust.user_directory() / loader.LOAD_TIMEOUTS

        def asked(mode="spawn"):
            return harness.launch_plan(harness.LaunchInfo(self.root, "a", "w", mode, "claude", "claude", (2, 1, 300),
                                                          True))

        def plan(mode="spawn"):
            loader.reset()
            started = time.monotonic()
            try:
                with harness.loaded_for_launch(self.root, "claude"):
                    return asked(mode).plugins["steady"]["state"]
            except harness.BrokenPlugins as refused:
                return refused.broken["steady"]
            finally:
                self.took = time.monotonic() - started
        for mode in ("spawn", "resume"):  # a wake is planned as a resume
            with self.subTest("it loads in 0.6 s now", mode=mode):
                self.delay.write_text("hang")
                loader.reset()
                with mock.patch.object(loader, "LOAD_SECONDS", 0.3), self.assertRaises(loader.PluginError):
                    loader.load(self.entry("steady"))
                self.assertTrue(loader._known_slow(self.entry("steady")))
                self.delay.write_text("0.6")
                self.assertEqual(plan(mode), "loaded")
                self.assertEqual(json.loads(record.read_text())["plugins"], {})
            with self.subTest("it stays too slow", mode=mode):
                self.delay.write_text("hang")
                with mock.patch.object(loader, "LOAD_SECONDS", 0.4):
                    for _ in range(2):  # recorded by the first
                        self.assertIn("took longer than 0.4 s", plan(mode))
                        self.assertLess(self.took, 5)
        with self.subTest("what a launch does before it takes its lock waits in full too, and never fails it"):
            self.delay.write_text("0.6")
            loader.reset()
            self.assertTrue(loader._known_slow(self.entry("steady")))
            with harness.loaded_for_launch(self.root, "claude"):
                self.assertEqual(self.entry("steady").state, "loaded")
            broken = mock.patch.object(loader, "entries", side_effect=OSError("disk"))
            with broken, harness.loaded_for_launch(self.root, "claude"):
                pass
        with self.subTest("one that isn't for this harness, or any on a custom harness, is waited for briefly as before"):
            codexer = self.work / "codexer-delay"  # steady's code, with a delay file of its own
            os.environ["CODEXER_DELAY"] = str(codexer)
            self.write_plugin("codexer", {"api": "1.23", "module": "plugin", "extends": ["launch"],
                                          "permissions": ["harness.codex"]},
                              {"plugin.py": STEADY.replace("STEADY_DELAY", "CODEXER_DELAY").replace(
                                  'mv.launch.contribute("claude", lambda info: None)', "pass")})
            self.enable("codexer")
            for name, family, whole in (("codexer", "claude", False), ("codexer", "codex", True),
                                        ("steady", "custom", False), ("steady", None, False)):
                own = self.delay if name == "steady" else codexer
                self.delay.write_text("hang" if name == "steady" else "0")
                codexer.write_text("hang")
                loader.reset()
                with mock.patch.object(loader, "LOAD_SECONDS", 0.3), self.assertRaises(loader.PluginError):
                    loader.load(self.entry(name))
                loader.reset()
                own.write_text("0.3" if whole else "hang")  # a load the whole wait sees end, or one never ending here
                started = time.monotonic()
                with harness.loaded_for_launch(self.root, family):
                    self.assertEqual(self.entry(name).state == "loaded", whole, (name, family))
                if not whole:  # waited for briefly, not the whole 10 s
                    self.assertLess(time.monotonic() - started, 1.5, (name, family))
                if name == "codexer" and whole:
                    self.enable("codexer", False)
            self.delay.write_text("0")
            loader.reset()
            self.assertIn("steady", [found.name for found in loader.active(self.root, patient="claude")])
        with self.subTest("one that adds startup text and hung before is waited for in full before every launch"):
            texter = self.work / "texter-delay"  # steady's code, adding a startup line instead
            os.environ["TEXTER_DELAY"] = str(texter)
            self.write_plugin("texter", {"api": "1.25", "module": "plugin", "extends": ["bootstrap"]},
                              {"plugin.py": STEADY.replace("STEADY_DELAY", "TEXTER_DELAY").replace(
                                  'mv.launch.contribute("claude", lambda info: None)', 'mv.bootstrap.line("hi")')})
            self.enable("texter")
            texter.write_text("hang")
            loader.reset()
            with mock.patch.object(loader, "LOAD_SECONDS", 0.3), self.assertRaises(loader.PluginError):
                loader.load(self.entry("texter"))
            loader.reset()
            texter.write_text("0.6")  # longer than the brief wait
            harness.check_startup(self.root)  # refuses, still loading, when waited for briefly
            self.assertEqual(self.entry("texter").state, "loaded")
            self.enable("texter", False)
        with self.subTest("one that appears once the lock is taken is never waited for there"):
            later = self.work / "later.release"  # its load ends once the test lets it
            self.addCleanup(later.touch)
            self.write_plugin("later", {"module": "plugin", "extends": ["launch", "bootstrap"]}, {"plugin.py": (
                "import os, time\n\ndef register(mv):\n    until = time.monotonic() + 30\n"
                f"    while time.monotonic() < until and not os.path.exists({str(later)!r}):\n"
                "        time.sleep(0.02)\n")})
            with harness.loaded_for_launch(self.root, "claude"):
                self.enable("later")
                for ask in (lambda: asked(), lambda: plugins.bootstrap_lines(self.root),
                            lambda: harness.status_items(self.root)):
                    started = time.monotonic()
                    try:
                        ask()
                    except harness.BrokenPlugins as refused:
                        self.assertIn("still loading", refused.broken["later"])
                    self.assertLess(time.monotonic() - started, 1.5)
            later.touch()
            self.assertIn("later", [found.name for found in loader.active(self.root)])  # waited for again afterwards
            self.enable("later", False)
        with self.subTest("two slow plugins load side by side, so neither waits behind the other"):
            # Each register() goes on only once the other's has begun: side by side both load at once, while one
            # queued behind the other never sees it begin and runs past its limit. No timing to lose on a busy machine.
            for name, other in (("early", "late"), ("late", "early")):
                self.write_plugin(name, {"module": "plugin", "extends": ["launch"]}, {"plugin.py": (
                    f"import os, time\n\ndef register(mv):\n    open({str(self.work / name)!r}, 'w').close()\n"
                    f"    until = time.monotonic() + 30\n"
                    f"    while time.monotonic() < until and not os.path.exists({str(self.work / other)!r}):\n"
                    "        time.sleep(0.01)\n    mv.launch.contribute('claude', lambda info: None)\n")})
                self.enable(name)
            self.delay.write_text("0")
            loader.reset()
            with harness.loaded_for_launch(self.root, "claude"):
                found = asked().plugins
            self.assertEqual({name: found[name]["state"] for name in ("early", "late")},
                             {"early": "loaded", "late": "loaded"})


STALE_V1 = """
import os
import time
VERSION = "v1"

def register(mv):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not os.path.exists(os.environ["STEADY_RELEASE"]):
        time.sleep(0.02)
    mv.dashboard.column("v1", "V1", 3, lambda row: VERSION)
"""
FRESH_V2 = """
VERSION = "v2"

def register(mv):
    mv.dashboard.column("v2", "V2", 3, lambda row: VERSION)
"""


class StaleLateLoadTest(PluginTestCase):
    def test_a_late_load_never_installs_stale_code(self):
        """A late first load attempt, with or without loader.reset() since, never installs the code it started with
        nor removes a later attempt's sys.modules entries; fragile because both attempts write sys.modules and the
        generation counter, and the plugin silently runs stale code or loses modules (2e26218)."""
        for name, reset in (("edited", False), ("reset", True)):
            with self.subTest(reset=reset):
                release = self.work / f"release-{name}"
                os.environ["STEADY_RELEASE"] = str(release)
                self.addCleanup(release.touch)
                directory = self.write_plugin(name, {"module": "plugin", "extends": ["dashboard.column"]},
                                              {"plugin.py": STALE_V1})  # a developer's plugin (MV2_PLUGIN_PATH)
                self.enable(name)
                with mock.patch.object(loader, "LOAD_SECONDS", 0.3):
                    with self.assertRaises(loader.PluginError):
                        loader.load(self.entry(name))  # v1 is still in its register()
                    if reset:
                        loader.reset()  # PluginTestCase calls it between tests while such threads may still run
                    (Path(directory) / "plugin.py").write_text(FRESH_V2)
                    loaded = loader.load(self.entry(name))
                self.assertEqual((loaded.module.VERSION, sorted(loaded.registrations.columns)), ("v2", ["v2"]))
                release.touch()  # v1's load ends now, late
                time.sleep(0.3)
                now = self.entry(name)
                self.assertEqual(now.state, "loaded")
                self.assertEqual((now.loaded.module.VERSION, sorted(now.loaded.registrations.columns)),
                                 ("v2", ["v2"]))
                self.assertIs(sys.modules.get(loaded.module.__name__), loaded.module,
                              "a late attempt removed a later one's modules")


class JournalTest(Fixture):
    def test_a_lost_journal_id_is_not_a_restarted_journal(self):
        """A missing or unreadable journal id is not taken for a restarted journal, while a really removed journal
        is delivered from its start; fragile because the three look alike on disk, and handlers silently get all
        events again."""
        self.module.HOLD["test"] = threading.Event()  # slow is stuck on event 1, so fast is far ahead of the cursor
        with mock.patch.object(host, "HANDLER_SECONDS", 0.1), mock.patch.object(host, "TIMEOUTS_PER_EVENT", 1000):
            self.emit(self.root, 100)
            self.assertTrue(self.deliver_until(lambda: len(self.seen("fast")) >= 100, seconds=10))
            for damage in ("deleted", "empty"):
                with self.subTest(journal_id=damage):
                    path = events.directory(self.root) / events.ID
                    path.unlink() if damage == "deleted" else path.write_text("")
                    events.emit(self.root, "agent.status", {"id": "a", "name": "w"})
                    for _ in range(3):
                        host._deliver(self.loaded, self.mv, self.root, "pair")
                    fast = self.seen("fast")
                    self.assertEqual(fast, list(range(1, len(fast) + 1)), f"{len(fast) - len(set(fast))} repeated")
            self.assertEqual(self.seen("fast"), list(range(1, 103)))
        with self.subTest("the journal removed while the cursor stays"):
            self.module.HOLD["test"].set()
            self.assertTrue(self.deliver_until(lambda: host._read_cursor(self.root, "pair") == 102))
            shutil.rmtree(events.directory(self.root))  # the journal goes; state/plugins/pair/events.cursor stays
            for index in range(3):
                events.emit(self.root, "agent.status", {"id": "a", "name": "w"}, data={"to": str(index)})
            self.assertTrue(self.deliver_until(lambda: host._read_cursor(self.root, "pair") == 3))
            self.assertEqual(self.seen("fast")[102:], [1, 2, 3])


class OlderHostTest(Fixture):
    """A plugin host started before an update keeps running the code it started with: what the new code writes
    must read as before to it (9d599d3's readers, quoted here), so it keeps its place instead of jumping to the
    journal's end and skipping what it has not delivered."""

    @staticmethod
    def old_cursor(path):
        return int(path.read_text().strip())  # 9d599d3 host._read_cursor; ValueError meant "start at the end"

    @staticmethod
    def old_counter(base):
        return int((base / "seq").read_text().strip() or "1")  # 9d599d3 events._append and _read

    def test_an_older_host_reads_the_new_cursor_and_counter_and_keeps_its_place(self):
        """A host still running pre-update code reads the new cursor and sequence files and keeps its place, also
        once a journal started again; a break goes unnoticed because the old host reads ValueError as start at the
        end and skips events after mv2 update (29a7188)."""
        self.emit(self.root, 5)
        self.assertTrue(self.deliver_until(lambda: host._read_cursor(self.root, "pair") == 5))
        self.assertEqual(self.old_cursor(host._cursor_path(self.root, "pair")), 5)
        self.assertEqual(self.old_counter(events.directory(self.root)), 6)
        # And what an older host writes still reads right to the new code.
        host._cursor_path(self.root, "pair").write_text("3\n")
        self.assertEqual(host._read_cursor(self.root, "pair"), 3)
        (events.directory(self.root) / "seq").write_text("6\n")
        self.assertIsNotNone(events.journal_id(self.root))
        self.assertEqual(events.emit(self.root, "agent.status", {"id": "a", "name": "w"})["seq"], 6)
        with self.subTest("a journal that started again"):
            shutil.rmtree(events.directory(self.root))
            for _ in range(3):
                events.emit(self.root, "agent.status", {"id": "a", "name": "w"})
            journal = events.journal_id(self.root)
            host._cursor_journals.clear()  # a fresh host process: what it last wrote is not remembered
            host._write_cursor(self.root, "pair", 3, journal)
            self.assertEqual(self.old_cursor(host._cursor_path(self.root, "pair")), 3)
            self.assertEqual(host._read_cursor(self.root, "pair", journal), 3)
