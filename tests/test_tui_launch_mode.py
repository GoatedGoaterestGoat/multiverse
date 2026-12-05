"""An agent that did not launch the way it was asked to shows why, in the inspector and in the details."""
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from rich.console import Console
from rich.text import Text
from textual.widgets import Static
from multiverse.plugins.testing import PluginTestCase
from multiverse.runtime import lifecycle
from multiverse.ui.inspector import plugin_outcomes
from multiverse.ui.screens import Details

REASON = "Claude Code 2.1.100 is older than 2.1.280, which the multiverse mod needs"


def visible_lines(widget):
    """The text lines the widget really shows: wrapped at its width, cut at its height."""
    lines = Text(str(widget.render())).wrap(Console(width=widget.size.width), widget.size.width)
    return [line.plain for line in lines][:widget.size.height]


class LaunchModeTests(PluginTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.agent("old", runtime={"native_mode": {"policy": "auto", "mode": "plain", "fallback_reason": REASON}})
        self.agent("fine", runtime={"native_mode": {"policy": "auto", "mode": "bridge", "fallback_reason": None}})

    async def inspect(self, d, name):
        """The inspector's state block on `name`, opening the inspector the first time."""
        d.select(name)
        if d.app.inspector.row is None:
            await d.press("p")
        state = d.app.query_one("#inspect-state", Static)
        await d.until(lambda: name in str(d.app.query_one("#inspect-name", Static).render())
                      and any(text in str(state.render()) for text in ("Mode:", "v shows the rest")),
                      f"the inspector on {name}")
        return " ".join(" ".join(visible_lines(state)).split())

    async def test_the_inspector_names_the_launch_mode_fallback_and_left_out_plugins(self):
        """The inspector and the details show the launch mode, why it fell back to plain, and on one Plugins: line
        which plugins the launch left out and why and what each plugin's own outcome was, in the smallest layout,
        never repeating what a launch recorded before that change put in its fallback reason; kept because these
        were cut off or missing until fixed, and nothing else shows an agent why it is launch-only or reduced
        (f7e6b38, e799872)."""
        why = "its settings cannot be used: k must be a whole number of at least 0"
        self.agent("bridged", runtime={  # recorded before plugin outcomes left the harness's fallback reason
            "native_mode": {"policy": "auto", "mode": "bridge", "fallback_reason": f"plugin compaction was left out: {why}"},
            "plugins": {"plugins": {"compaction": {"version": "1", "state": "skipped", "reason": why}}, "status_items": []}})
        self.agent("newer", runtime={  # the same launch now: the outcome is only in the plugin record
            "native_mode": {"policy": "auto", "mode": "bridge", "fallback_reason": None},
            "plugins": {"plugins": {"compaction": {"version": "1", "state": "skipped", "reason": why}}, "status_items": []}})
        self.agent("unowned", runtime={  # a problem of no plugin entry (a known plugin not installed), and one that is
            "native_mode": {"policy": "auto", "mode": "bridge", "fallback_reason": None},
            "plugins": {"plugins": {"compaction": {"version": "1", "state": "skipped", "reason": why}}, "status_items": [],
                        "problems": [why, "compaction.json is here but the compaction plugin isn't installed"]}})
        self.agent("reduced", runtime={  # a plugin that loaded but launched with less: a mode outcome only
            "native_mode": {"policy": "auto", "mode": "bridge", "fallback_reason": None},
            "plugins": {"plugins": {"compaction": {"version": "1", "state": "loaded", "mode": "without its hook"}},
                        "status_items": [], "modes": [{"plugin": "compaction", "mode": "without its hook"}]}})
        self.agent("misfit", runtime={  # one that only doesn't fit is no problem; one value kept from the harness
            "native_mode": {"policy": "auto", "mode": "plain", "fallback_reason": None},
            "plugins": {"plugins": {"walls": {"version": "1", "state": "skipped", "reason": "needs a connection",
                                              "informational": True},
                                    "tidy": {"version": "1", "state": "loaded",
                                             "overridden": [{"key": "effort", "by": "the harness"}, "bad", {}, {"key": 3, "by": "x"},
                                                             {"key": "x"}, {"key": "x", "by": " "}]}},
                        "status_items": []}})
        self.agent("crowded", runtime={  # a problem after a plugin whose kept values fill the line
            "native_mode": {"policy": "auto", "mode": "bridge", "fallback_reason": None},
            "plugins": {"plugins": {
                "alpha": {"version": "1", "state": "loaded", "overridden": [
                    {"key": key, "by": "the harness definition"}
                    for key in ("model_reasoning_effort", "sandbox_mode", "approval_policy", "web_search", "notify")]},
                "zeta": {"version": "1", "state": "skipped", "reason": "it and beta set permissions.ask differently"}},
                "status_items": []}})
        self.agent("other", harness="codex", runtime={
            "native_mode": {"policy": "auto", "mode": "plain", "fallback_reason": None},
            "plugins": {"plugins": {"tidy": {"version": "2", "state": "skipped", "reason": "needs Codex 0.170"},
                                    "fine": {"version": "1", "state": "loaded"}},
                        "status_items": [], "error": "plugins were left out of this launch: RuntimeError: boom"}})
        async with self.dashboard(size=(60, 20)) as d:
            for name, shown, hidden in (
                    ("old", ["Fallback: Claude Code 2.1.100 is older", "which the multiverse mod needs"], []),
                    ("bridged", ["Fallback: plugin compaction was left out: its settings cannot be used"], ["Plugins:"]),
                    ("newer", ["Plugins: compaction left out: its settings cannot be used"], ["Fallback"]),
                    ("reduced", ["Plugins: compaction: without its hook"], ["Fallback", "left out"]),
                    ("unowned", ["Plugins: compaction left out: its settings cannot be used: k must be a whole number of "
                                 "at least 0 · compaction.json is here but the compaction plugin isn't installed"], []),
                    ("misfit", ["Plugins: tidy: effort kept from the harness · "
                                "walls is not part of this launch: needs a connection"], ["left out"]),
                    ("crowded", ["Plugins: zeta left out: it and beta set permissions.ask differently · alpha:"], []),
                    # A plugin that loaded is not a problem.
                    ("other", ["Plugins: tidy left out: needs Codex 0.170 · plugins were left out of this launch: "
                               "RuntimeError: boom"], ["fine"]),
                    ("fine", ["Mode: bridge (auto)"], ["Fallback"])):
                with self.subTest(inspector=name):
                    state = await self.inspect(d, name)
                    for text in shown:
                        self.assertIn(text, state)
                    for text in hidden:
                        self.assertNotIn(text, state)
            self.assertEqual([plugin_outcomes({"runtime": {"plugins": {"plugins": {"walls": {
                "state": "skipped", "reason": "no", **marked}}}}})[1] for marked in ({}, {"informational": True})],
                [True, False])
            for name, shown, hidden in (("old", ["plain (auto)", "FALLBACK", REASON], ["PLUGINS"]),
                                        ("reduced", ["bridge (auto)", "PLUGINS", "compaction: without its hook"],
                                         ["FALLBACK"]),
                                        ("fine", ["bridge (auto)"], ["FALLBACK", "PLUGINS"])):
                with self.subTest(details=name):
                    d.select(name)
                    await d.press("v")
                    self.assertIsInstance(d.screen, Details)
                    text = " ".join(" ".join(str(widget.render()) for widget in d.screen.query(Static)).split())
                    self.assertIn("LAUNCH MODE", text)
                    for part in shown:
                        self.assertIn(part, text)
                    for part in hidden:
                        self.assertNotIn(part, text)
                    await d.close_screen()

    def frame(self, d):
        """What the terminal shows of the inspector, as one line of words: a widget's text alone doesn't say what is
        cut off."""
        area = d.app.query_one("#inspector").region
        strips = d.app.screen._compositor.render_strips()[area.y:area.bottom]
        return " ".join(" ".join(strip.crop(area.x, area.right).text.strip(" │") for strip in strips).split())

    async def test_a_refused_launch_stays_in_the_inspector_and_the_details(self):
        """The inspector and v name a resume mv2 refused, and why, in every layout; kept because it showed nowhere once
        its toast was gone, and an agent that won't start looks like any other dormant one (BUG-DASHBOARD-030)."""
        native = {"policy": "auto", "mode": "plain", "fallback_reason": None}
        refusal = {"at": "2026-12-02T18:11:31.374650+00:00",
                   "reason": "Could not verify required launch plugins guard. Use connected Claude with those plugins "
                             "enabled and compatible. REFUSAL-END"}
        self.agent("refused", runtime={"native_mode": native, "required_plugin_refusal": refusal})
        for name, broken in enumerate(({"at": refusal["at"]}, {**refusal, "reason": " "}, "refused", None)):
            self.agent(f"damaged{name}", runtime={"native_mode": native, "required_plugin_refusal": broken})
        for size in ((180, 46), (80, 32), (60, 20), (40, 30)):
            async with self.dashboard(size=size) as d:
                for name in ("refused", *(f"damaged{n}" for n in range(4))):
                    with self.subTest(agent=name, size=size):
                        await self.inspect(d, name)
                        frame, shown = self.frame(d), name == "refused"
                        self.assertEqual("Launch refused" in frame, shown, frame)
                        self.assertEqual("required launch plugins guard" in frame, shown, frame)
                        await d.press("v")
                        text = " ".join(" ".join(str(widget.render()) for widget in d.screen.query(Static)).split())
                        for part in ("LAUNCH REFUSED", refusal["at"], "REFUSAL-END"):
                            self.assertEqual(part in text, shown, part)
                        await d.close_screen()

    async def test_a_long_reason_shows_in_small_terminals_or_says_where_the_rest_is(self):
        """A long launch reason shows whole, or ends by pointing to v, which has all of it, at 80x32, 60x20 and 40x30;
        kept because a cut took the reason itself, with nothing to say there was more (BUG-DASHBOARD-028)."""
        native = {"policy": "auto", "mode": "plain", "fallback_reason": None}
        note = (f"the Claude settings of {self.root}/harnesses/claude/harness.json: settings.native_settings were not "
                "checked: it exited with 126 in an empty home folder")
        self.agent("noted", runtime={"native_mode": native, "plugins": {"plugins": {}, "problems": [note]}})
        self.agent("crowded", runtime={"native_mode": native, "plugins": {"plugins": {}, "problems": [
            note, *(f"plugin number{n} was left out: " + "its settings here cannot be used " * 3 for n in range(6)),
            "LAST-PROBLEM"]}})
        for size in ((180, 46), (80, 32), (60, 20), (40, 30)):
            async with self.dashboard(size=size) as d:
                for name, shown, hidden in (
                        ("noted", "126 in an empty home folder", ("v shows the rest", str(self.root))),
                        ("crowded", "v shows the rest", ("LAST-PROBLEM",))):
                    with self.subTest(agent=name, size=size):
                        await self.inspect(d, name)
                        frame = self.frame(d)
                        self.assertIn(shown, frame)
                        for text in hidden:
                            self.assertNotIn(text, frame)
                        await d.press("v")
                        text = " ".join(" ".join(str(widget.render()) for widget in d.screen.query(Static)).split())
                        self.assertIn("126 in an empty home folder", text)
                        self.assertEqual("LAST-PROBLEM" in text, name == "crowded")
                        await d.close_screen()

    async def test_v_has_every_problem_the_inspector_can_cut(self):
        """Each thing that is wrong is whole in v; kept because the inspector points there when it cuts one, and v
        left out some (a lost connection, a needed restart, a paused queue, what to do about a damaged record)."""
        native = {"policy": "auto", "mode": "plain", "fallback_reason": "why " * 60 + "FALLBACK-END"}
        long = "much too long to fit " * 12
        facts = {"launch_error": long + "ERROR-END", "restart_required": long + "RESTART-END",
                 "runtime": {"native_mode": native, "native_relay": {"state": "lost", "reason": "Native relay lost",
                                                                     "detail": long + "RELAY-END"},
                             "plugins": {"plugins": {}, "problems": [long + "PLUGIN-END"]},
                             "required_plugin_refusal": {"at": "2026-12-02T18:11:31+00:00",
                                                         "reason": long + "REFUSED-END"}}}
        self.agent("everything", runtime=facts["runtime"])
        hurt = self.agent("hurt", runtime={"native_mode": native})
        (hurt / "runtime.json").write_text("[]")
        listing = lifecycle.listing

        def listed(*args, **options):
            rows = listing(*args, **options)
            for row in rows:
                if row["name"] == "everything":
                    row.update(facts)
            return rows

        with mock.patch.object(lifecycle, "listing", listed), \
                mock.patch("multiverse.ui.inspector.paused_queue_line", lambda row: long + "PAUSED-END"):
            async with self.dashboard(size=(40, 30)) as d:
                for name, ends in (("everything", ("ERROR-END", "REFUSED-END", "RELAY-END", "RESTART-END", "PAUSED-END",
                                                   "FALLBACK-END", "PLUGIN-END")),
                                   ("hurt", ("runtime.json", "Fix or restore the file and refresh (F5)"))):
                    with self.subTest(agent=name):
                        d.select(name)
                        if d.app.inspector.row is None:
                            await d.press("p")
                        await d.until(lambda: name in str(d.app.query_one("#inspect-name", Static).render()), name)
                        await d.settle()
                        self.assertIn("v shows the rest", self.frame(d))
                        await d.press("v")
                        text = " ".join(" ".join(str(widget.render()) for widget in d.screen.query(Static)).split())
                        for end in ends:
                            self.assertIn(end, text)
                        await d.close_screen()

    async def test_the_state_block_refits_when_the_terminal_is_resized(self):
        """Narrowing cuts a long reason again with its pointer, and widening shows it whole; kept because a block
        fitted once would keep the old cut, with no pointer, until the next refresh."""
        reason = "Could not verify required launch plugins guard. " + "Use connected Claude. " * 6 + "REFUSAL-END"
        self.agent("refused", runtime={"native_mode": {"policy": "auto", "mode": "plain", "fallback_reason": None},
                                       "required_plugin_refusal": {"at": "2026-12-02T18:11:31+00:00",
                                                                   "reason": reason}})
        async with self.dashboard(size=(180, 46)) as d:
            await self.inspect(d, "refused")
            self.assertIn("REFUSAL-END", self.frame(d))
            for size, whole in (((40, 30), False), ((180, 46), True), ((100, 32), True), ((40, 30), False),
                                ((80, 32), True), ((40, 20), False), ((119, 30), True)):
                await d.pilot.resize_terminal(*size)
                await d.settle()
                with self.subTest(size=size):
                    frame = self.frame(d)
                    self.assertEqual(("REFUSAL-END" in frame, "v shows the rest" in frame), (whole, not whole), frame)

if __name__ == "__main__":
    unittest.main()
