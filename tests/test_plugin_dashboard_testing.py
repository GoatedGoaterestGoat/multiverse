"""multiverse.plugins.dashboard_testing: what a plugin's dashboard tests may rely on, tried with a small plugin."""
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse.plugins.testing import PluginTestCase

PLUGIN = '''
def register(mv):
    mv.dashboard.screen("board", "screens:Board")
    mv.dashboard.screen("owned", "screens:Owned")
    mv.dashboard.screen("built", "screens:Built")
    mv.dashboard.action("Say hello", lambda context: f"hello {context.row['name'] if context.row else '-'}")
'''
SLOW = '''
import os
import time
from pathlib import Path

def register(mv):
    # Still loading until the test lets it go, however long the dashboard took to start: a fixed sleep was outlasted
    # on a loaded machine, so the case under test (an action not offered yet) didn't happen.
    gate = Path(os.environ["SLOWPOKE_GATE"])
    deadline = time.monotonic() + 60
    while not gate.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    mv.dashboard.action("Say hello", lambda context: "hello from slowpoke")
'''
SCREENS = '''
from multiverse.plugins.ui import FieldScreen
from textual.widgets import Static

class Board(FieldScreen):
    def compose(self):
        yield Static("board", id="board")
        yield Static("", classes="cerror")
    def action_save(self):
        self.dismiss("board closed")

class Owned(Board):
    row = property(lambda self: "its own")  # a name of its own, from before 1.25

class Built(Board):
    def __init__(self, *arguments, **options):
        super().__init__(*arguments, **options)
        self.row = "set when built"
'''


class DashboardTestingTests(PluginTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.write_plugin("greeter", {"module": "plugin", "api": "1.9",
                                      "extends": ["dashboard.screen", "dashboard.action"]},
                          {"plugin.py": PLUGIN, "screens.py": SCREENS})
        self.enable("greeter")
        self.agent("worker", runtime={"status": "working"})
        self.agent("builder")

    async def test_leaving_the_dashboard_waits_for_the_scan_an_action_started(self):
        """An action ends by starting a scan, and leaving the dashboard waits for that scan too; fragile because
        waiting for the workers that exist misses the one the last of them starts, and its thread, still running when
        the test's cleanups put the real HOME back, writes mv2's state into the user's home, which happened only in
        full runs (the home guard's 'a test wrote mv2's real state')."""
        from multiverse.ui.backend import LocalBackend
        armed, finished, real = [], threading.Event(), LocalBackend.snapshot

        def snapshot(backend, *args, **kwargs):
            if not armed:
                return real(backend, *args, **kwargs)
            time.sleep(0.4)
            try:
                return real(backend, *args, **kwargs)
            finally:
                finished.set()

        with mock.patch.object(LocalBackend, "snapshot", snapshot):
            async with self.dashboard() as d:
                armed.append(True)
                d.app.submit_operation("An action", lambda: None)
                await d.until(lambda: not d.app.operating, "the action to end")
            self.assertTrue(finished.is_set(), "the dashboard was left while the scan the action started still ran")

    async def test_a_plugin_slower_than_the_first_refresh_is_still_offered_and_run(self):
        """A plugin whose register() outlasts the dashboard's half-second wait for plugins still has its palette
        entry found and run by d.run_action (and d.until, which it waits with); fragile because ready() returns once the first refresh is
        drawn and the dashboard reads the palette again only on a refresh this driver does not schedule, so on a
        loaded machine a plugin's action is missing and its test fails now and then (a macOS full-run flake)."""
        self.write_plugin("slowpoke", {"module": "plugin", "api": "1.9", "extends": ["dashboard.action"]},
                          {"plugin.py": SLOW})
        self.enable("slowpoke")
        gate = self.work / "slowpoke-gate"
        with mock.patch.dict("os.environ", {"SLOWPOKE_GATE": str(gate)}):
            async with self.dashboard() as d:
                self.assertNotIn("slowpoke: Say hello", d.palette())  # still loading: the case this test is about
                gate.touch()  # it finishes loading only now, after the first refresh was drawn
                await d.run_action("slowpoke: Say hello")  # as the flaky tests did: right after the first refresh
                self.assertIn("hello from slowpoke", d.status)

    async def test_a_plugin_screen_is_told_the_highlighted_agent(self):
        """A plugin's screen gets a copy of the highlighted agent's row as screen.row (1.25), and None on a group's
        row, unless it has a row of its own; fragile because without it a plugin reads the dashboard's own state
        (redteam read app.selected), a row that isn't a copy lets a screen change what the dashboard shows, and
        setting it over a screen's own read-only row keeps that screen from opening."""
        self.subverse("child")
        self.enable("greeter", root=self.root / "subverses" / "child")
        async with self.dashboard() as d:
            d.select("worker")
            await d.run_action("greeter: board")
            self.assertEqual(d.screen.row["name"], "worker")
            d.screen.row["name"] = "changed"
            await d.close_screen()
            self.assertEqual(d.app.selected["name"], "worker")
            d.select("child")
            await d.run_action("greeter: board")
            self.assertIsNone(d.screen.row)
            await d.close_screen()
            d.select("worker")
            for title, own in (("owned", "its own"), ("built", "set when built")):  # one with a row of its own keeps it
                await d.run_action(f"greeter: {title}")
                self.assertEqual(d.screen.row, own)
                await d.close_screen()

    async def test_the_plugin_host_is_never_started_by_a_test(self):
        """The published dashboard test helper enters on the universe's agents, offers the plugins' palette
        entries, refreshes and opens the Plugins screen without ever starting the plugin host; a break goes unnoticed
        because tests using the helper pass either way, while a helper that starts the host leaks tmux sessions from
        plugin authors' runs."""
        from unittest import mock
        from multiverse.plugins import host
        with mock.patch.object(host, "start") as start:
            async with self.dashboard() as d:
                headers, rows = d.table()
                self.assertEqual(sorted(row[0].strip(" ├─╰│▾▸") for row in rows
                                        if "worker" in row[0] or "builder" in row[0]), ["builder", "worker"])
                self.assertIn("2 agents", d.header)
                await d.until(lambda: {"greeter: Say hello", "greeter: board"} <= set(d.palette()), "the palette entries")
                self.assertEqual(d.root, self.root)
                self.assertNotIn("host off", d.header)
                self.agent("third")
                await d.refresh()
                self.assertIn("3 agents", d.header)
                await d.open_plugins()
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
