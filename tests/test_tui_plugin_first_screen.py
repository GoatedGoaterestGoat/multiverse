"""The first screen never waits for a plugin: not for one whose register() hangs, nor for the theme plugin's.

A slow plugin's register() waits on a gate file the test opens, so the tests depend on what is on screen while the
plugin is still loading, not on how fast a busy machine draws it. How long the dashboard waits for a plugin is measured
on the waits it asks for (Waits), never on a clock around the screen, which a busy machine stretches."""
import asyncio
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse import plugins
from multiverse.plugins import loader
from multiverse.plugins.testing import PluginTestCase
from multiverse.store import write

PATIENCE = 60.0    # how long the test waits for what must come: each wait ends as soon as it is there
HUNG_LOAD = 600.0  # LOAD_SECONDS here: longer than the test's waits together (9 of PATIENCE at most), so a load held
                   # at its gate is still loading at the end
LONGEST_REFRESH = 1.0  # the most loader.REFRESH_WAIT may become without the first screen feeling slow

GATED = '''
import os, time
from pathlib import Path

def wait_for_gate(name):
    gate, deadline = Path(os.environ[name]), time.monotonic() + 700  # past HUNG_LOAD: the gate never ends it first
    while not gate.exists() and time.monotonic() < deadline:   # hangs until the test opens the gate
        time.sleep(0.05)
'''
SLOW = GATED + '''
def shout(row):
    return row["name"].upper()

def register(mv):
    wait_for_gate("MV2_TEST_SLOW_GATE")
    mv.dashboard.column("shout", "Shout", 10, shout, compact=True)
'''
FAST = '''
def shout(row):
    return row["name"].upper()

def register(mv):
    mv.dashboard.column("fast", "Fast", 10, shout, compact=True)
'''
LATE = GATED + '''
def register(mv):
    wait_for_gate("MV2_TEST_LATE_GATE")   # slow, but it does load
    mv.dashboard.action("Late action", lambda context: "done late")
'''
STUCK = GATED + '''
def register(mv):
    wait_for_gate("MV2_TEST_STUCK_GATE")   # still loading when the dashboard quits
    mv.dashboard.theme({"accent": "#445566"})
'''
LOOK = "def register(mv):\n    mv.dashboard.theme({'accent': '#112233'})\n"


class Waits:
    """Records which unfinished plugin loads were looked at (`asked`), and every wait for one that could last past
    `limit` seconds after that load started (`too_long`). Such a wait is cut to what is allowed, so a test that fails
    for it ends soon. Speed plays no part: the caller works out its wait after this hands it the load, so what is
    allowed here is never less than what a right caller asks for, however slow the machine.

    It sees the waits asked of a load's own event, and, in `slept`, what mv2's code asks time.sleep for outside the
    plugins' own threads (a loop that polls for a load). It doesn't see a wait of another kind, such as a join."""

    def __init__(self, limit):
        self.limit, self.asked, self.too_long, self.slept = limit, [], [], []
        self.start_loading, self.sleep = loader._start_loading, time.sleep

    def sleeping(self, seconds):
        caller = sys._getframe(1)
        module = caller.f_globals.get("__name__", "")
        if module.startswith("multiverse.") and module != "multiverse.store" \
                and not threading.current_thread().name.startswith("plugin "):  # store: a file's few short retries
            self.slept.append((seconds, f"{module}:{caller.f_lineno}"))
        self.sleep(seconds)

    def slept_too_long(self):
        """Where mv2 slept, if it asked for more than `limit` in all."""
        return sorted({where for _, where in self.slept}) if sum(s for s, _ in self.slept) > self.limit else []

    def starting(self, found, directory, files):
        done, started = self.start_loading(found, directory, files)
        allowed = max(0.0, started + self.limit - time.monotonic())

        def wait(timeout=None):
            if not done.is_set():
                self.asked.append(found.name)
            if timeout is None or timeout > allowed + 0.001:
                if not done.is_set():
                    self.too_long.append(f"{found.name}: {timeout} s, {allowed:.2f} s allowed, "
                                         f"in {threading.current_thread().name}")
                timeout = allowed
            return done.wait(timeout)
        return SimpleNamespace(wait=wait, is_set=done.is_set), started

    def __enter__(self):
        self.patches = [mock.patch.object(loader, "_start_loading", self.starting),
                        mock.patch.object(time, "sleep", self.sleeping)]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *exception):
        for patch in self.patches:
            patch.stop()


class FirstScreenTests(PluginTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(loader, "LOAD_SECONDS", HUNG_LOAD))
        self.gates = {name: self.root / f"{name.lower()}.open" for name in ("SLOW", "LATE", "STUCK")}
        self.enterContext(mock.patch.dict(os.environ, {f"MV2_TEST_{name}_GATE": str(path) for name, path in self.gates.items()}))
        for path in self.gates.values():
            self.addCleanup(path.touch)  # no load thread is left hanging after the test
        self.write_plugin("slow", {"module": "plugin", "extends": ["dashboard.column"]}, {"plugin.py": SLOW})
        self.write_plugin("quick", {"module": "plugin", "extends": ["dashboard.column"]}, {"plugin.py": FAST})
        self.write_plugin("late", {"module": "plugin", "extends": ["dashboard.action"]}, {"plugin.py": LATE})
        self.write_plugin("stuck", {"module": "plugin", "extends": ["dashboard.theme"]}, {"plugin.py": STUCK})
        self.write_plugin("look", {"module": "plugin", "extends": ["dashboard.theme"]}, {"plugin.py": LOOK})
        for name in ("slow", "quick", "late", "stuck", "look"):
            self.enable(name)
        self.agent("worker")
        write(self.root / "views" / "default.json", {
            "title": "T", "accent": "#89b4fa", "columns": ["name", "slow:shout", "quick:fast"],
            "widgets": [{"type": "slow:thing", "title": "Slow"},
                        {"type": "markdown", "title": "Fine", "text": "right here"}]})

    def open_gate(self, name):
        self.gates[name].touch()

    def loading(self, name):
        """Whether the plugin's load is still under way (its register() waiting on its gate)."""
        return next(item["state"] for item in plugins.listing(self.root) if item["name"] == name) == "loading"

    def choose_theme(self, name):
        data = json.loads((self.root / "plugins.json").read_text())
        data.pop("theme", None)
        (self.root / "plugins.json").write_text(json.dumps({**data, **({"theme": name} if name else {})}))

    async def test_the_first_screen_never_waits_for_a_plugin_load(self):
        """With hung register() calls, the theme plugin's among them, the theme is decided and the first screen and
        its rows appear without waiting for one past the refresh's short wait, a widget says still loading, its
        column, palette entry and widget appear later, and q quits while one still loads; fragile because any new
        plugin call on the first refresh blocks it again, and ordinary plugins load instantly in development."""
        with self.subTest("a theme plugin that hangs"):
            self.choose_theme("stuck")
            with mock.patch.object(loader, "SYNCHRONOUS_BUDGET", 0.3), Waits(0.3) as waits:
                self.assertIsNone(plugins.theme_colors(self.root))  # the dashboard keeps its own colors
            self.assertEqual((waits.asked, waits.too_long), (["stuck"], []))
        with self.subTest("a theme beside a plugin still loading"):
            self.choose_theme("look")
            with mock.patch.object(loader, "SYNCHRONOUS_BUDGET", PATIENCE), Waits(PATIENCE) as waits:
                loaded, colors = plugins.theme_colors(self.root)
            self.assertLessEqual(set(waits.asked), {"look"}, "the theme waited for another plugin")
            self.assertEqual((loaded.name, colors), ("look", {"accent": "#112233"}))
        self.choose_theme(None)
        self.assertLessEqual(loader.REFRESH_WAIT, LONGEST_REFRESH)
        waits = self.enterContext(Waits(loader.REFRESH_WAIT))
        async with self.dashboard() as d:
            titles = lambda: [name for name, _, _ in d.app.plugin_palette()]
            shown = lambda: " ".join(d.local_view())
            with self.subTest("the first screen"):
                self.assertTrue(self.loading("slow"), "the first screen came only after the hung plugin's load ended")
                self.assertTrue(self.loading("late"), "the first screen came only after the slow plugin had loaded")
                self.assertEqual(waits.too_long, [], "the first screen waited too long for a plugin")
                self.assertEqual(waits.slept_too_long(), [], "the first screen slept too long")
                self.assertIn("slow", waits.asked)  # it did look for the hung plugin, so its waits were measured
                self.assertTrue(d.app.visible_rows)
                await d.until(lambda: "right here" in d.local_view(), "the other widget", timeout=PATIENCE)
                self.assertIn("still loading", shown())  # drawn while the plugin's load was still going
                self.assertNotIn("late: Late action", titles())
            with self.subTest("a plugin that loaded quickly"):
                # It shows up on a later refresh; the hung one is left out meanwhile.
                await d.until(lambda: "WORKER" in " ".join(str(c) for r in d.table() for c in r),
                              "the quick plugin's column", timeout=PATIENCE)
            with self.subTest("the Plugins screen while plugins still load"):
                # Not d.until: it waits for every worker. The list comes first and the problems line follows.
                started = time.monotonic()
                d.app.action_plugins()
                while not getattr(d.screen, "items", None):
                    self.assertLess(time.monotonic() - started, PATIENCE,
                                    "the Plugins screen sat on 'Reading…' while plugins loaded")
                    await asyncio.sleep(0.05)
                self.assertTrue(self.loading("slow"), "the Plugins screen came only after a hung load ended")
                names = [item["name"] for item in d.screen.items]
                self.assertTrue({"slow", "late", "quick"} <= set(names), names)
                details = d.screen.query_one("#plugin-details")
                while "still loading" not in str(details.render()):
                    self.assertLess(time.monotonic() - started, PATIENCE,
                                    "the problems line did not say a plugin is still loading")
                    await asyncio.sleep(0.05)
                main = d.app.screen_stack[0]
                await d.pilot.press("escape")
                deadline = time.monotonic() + PATIENCE
                while d.app.screen is not main and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                self.assertIs(d.app.screen, main)
                self.assertEqual(waits.too_long, [], "the Plugins screen waited too long for a plugin")
            with self.subTest("a slow plugin's palette entry"):
                self.open_gate("LATE")
                deadline = time.monotonic() + PATIENCE
                while "late: Late action" not in titles():  # each refresh looks at what has loaded by now
                    self.assertLess(time.monotonic(), deadline, "the late plugin's palette entry never appeared")
                    await d.refresh()
                    await asyncio.sleep(0.2)
            with self.subTest("a slow plugin's widget"):
                # Once its load ends the widget says what is really wrong (this plugin has no such widget type).
                self.open_gate("SLOW")
                deadline = time.monotonic() + PATIENCE
                while "still loading" in shown():
                    self.assertLess(time.monotonic(), deadline, "the widget kept saying 'still loading'")
                    await d.refresh()
                    await asyncio.sleep(0.2)
                self.assertIn("unknown widget type", shown())
            with self.subTest("q while a plugin still loads"):
                stuck = next(item for item in plugins.listing(self.root) if item["name"] == "stuck")
                threads = [thread.name for thread in threading.enumerate() if thread.name.startswith("plugin stuck")]
                # Its gate never opens, so its load can't have ended: if it reads otherwise, say what the listing
                # and the load threads show, which tells a load that ended from a listing that misreads one.
                self.assertEqual(stuck["state"], "loading", f"stuck reads {stuck['state']!r}, problem "
                                 f"{stuck.get('problem')!r}, errors {stuck.get('errors')!r}, load threads {threads}")
                await d.pilot.press("q")
                deadline = time.monotonic() + PATIENCE
                while d.app.is_running and time.monotonic() < deadline:  # not d.until: that waits for every worker
                    await asyncio.sleep(0.05)
                self.assertFalse(d.app.is_running, "q did not quit while a plugin was still loading")
                loads = [thread for thread in threading.enumerate() if thread.name.startswith("plugin stuck")]
                self.assertTrue(loads)
                self.assertTrue(all(thread.daemon for thread in loads), "a load would keep the process from exiting")

if __name__ == "__main__":
    unittest.main()
