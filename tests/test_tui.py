"""Real Textual widgets and events, without a model, socket or terminal."""
import asyncio
import copy
from contextlib import ExitStack, contextmanager
from itertools import product
from pathlib import Path
import sys
from threading import Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
from textual.widgets import DataTable, Input, OptionList, Static, TextArea
from textual import events
from multiverse.ui.tree import agent_key, group_key
from tui_demo import DemoBackend
from multiverse.ui.screens import ChoiceScreen, Details, Form
from multiverse.ui.app import MultiverseApp
from multiverse.ui import theme
from textual.color import Color
from isolation import isolate


class RecordingBackend(DemoBackend):
    demo = False

    def __init__(self):
        super().__init__()
        self.calls = []

    def attach(self, root, reference):
        self.calls.append(("attach", root, reference))

    def stop(self, root, reference):
        self.calls.append(("stop", root, reference))
        return super().stop(root, reference)

    def kill(self, root, reference):
        self.calls.append(('kill', root, reference))
        return super().kill(root, reference)

    def resume(self, root, reference):
        self.calls.append(("resume", root, reference))
        return super().resume(root, reference)


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        isolate(self)
        self.backend = RecordingBackend()
        self.app = MultiverseApp(self.backend.root, self.backend, refresh_interval=0)
        self.review = self.backend.root / "subverses/pr-review"
        self.cad = self.backend.root / "subverses/cad-lab"
        self.verify = self.cad / "subverses/verification"

    async def settle(self, pilot):
        await pilot.pause()
        await self.app.workers.wait_for_complete()
        while self.app.scanning:  # a dropped scan, or an action, ends by starting the next: not seen by the wait above
            await self.app.workers.wait_for_complete()
        await pilot.pause()

    async def until(self, pilot, check, what, timeout=10.0):
        """Wait for `check` on the dashboard's own loop, bounded: a busy machine slows its timers, not their order."""
        deadline = asyncio.get_running_loop().time() + timeout
        while not check():
            if asyncio.get_running_loop().time() > deadline:
                self.fail(f"timed out waiting for {what}")
            await pilot.pause(0.02)

    def inspecting(self, agent):
        return bool(self.app.inspector.row) and self.app.inspector.row["id"] == agent["id"]

    def buffered(self, text):
        # Unlike Pilot.press, send a whole terminal read without yielding between keys.
        for char in text:
            key = {"/": "slash", " ": "space", "\r": "enter"}.get(char, char)
            self.app._driver.send_message(events.Key(key, char))

    def status(self):
        return str(self.app.query_one("#status", Static).render())

    async def test_a_redrawn_list_keeps_its_scroll_position(self):
        """A list taller than the screen keeps its place when a cell changes; it used to jump to the top for a frame."""
        async with self.app.run_test(size=(120, 10)) as pilot:
            await self.settle(pilot)
            table = self.app.query_one("#agents", DataTable)
            await self.until(pilot, lambda: table.max_scroll_y > 2, "a list taller than the screen")
            for case in ("the selection at the bottom", "scrolled away from the selection"):
                with self.subTest(case):
                    table.move_cursor(row=table.row_count - 1 if case == "the selection at the bottom" else 1)
                    await self.until(pilot, lambda: self.app.selected_key == table.coordinate_to_cell_key(
                        (table.cursor_row, 0))[0].value, "the dashboard following the cursor")
                    table.scroll_to(y=table.max_scroll_y, animate=False)
                    await self.until(pilot, lambda: table.scroll_y == table.max_scroll_y, "the list scrolled down")
                    where, selected = table.scroll_y, self.app.selected_key
                    self.app._table_signature = None  # as when an agent's status or summary changes
                    self.app.populate_table()
                    self.assertEqual(table.scroll_y, where, "the frame drawn right after the redraw")
                    await self.settle(pilot)
                    self.assertEqual((table.scroll_y, self.app.selected_key), (where, selected))
            with self.subTest("a scroll the person makes while the list redraws is kept"):
                table.move_cursor(row=table.row_count - 1)
                await self.until(pilot, lambda: self.app.selected_key == table.coordinate_to_cell_key(
                    (table.row_count - 1, 0))[0].value, "the bottom row selected")
                table.scroll_to(y=0, animate=False)
                await self.until(pilot, lambda: table.scroll_y == 0, "the list at its top")
                self.app._table_signature = None
                self.app.populate_table()
                table.scroll_to(y=1, animate=False, immediate=True)  # the wheel, before the next frame
                await self.settle(pilot)
                self.assertEqual(table.scroll_y, 1)
            with self.subTest("an arrow key still brings the selection into view"):
                rows = table.scrollable_content_region.height - 1  # below the header
                self.assertFalse(0 <= table.cursor_row - int(table.scroll_y) < rows)
                await pilot.press("up")
                await self.until(pilot, lambda: 0 <= table.cursor_row - int(table.scroll_y) < rows,
                                 "the selection in view")
            with self.subTest("a selection in view stays in view when a new agent is listed above it"):
                key = table.coordinate_to_cell_key((table.row_count - 1, 0))[0].value
                table.scroll_to(y=0, animate=False)
                await self.until(pilot, lambda: table.scroll_y == 0, "the list at its top")
                table.move_cursor(row=table.row_count - 1)  # the table scrolls just enough: the last visible row
                await self.until(pilot, lambda: self.app.selected_key == key, "the bottom row selected")
                await self.settle(pilot)
                newcomer = copy.deepcopy(self.backend.agents[0])
                newcomer["id"], newcomer["name"] = "00000000-0000-4000-8000-000000000999", "newcomer"
                self.backend.agents.insert(0, newcomer)
                self.app.refresh_snapshot()
                await self.until(pilot, lambda: table.row_count == len(self.app.visible_rows), "the new agent listed")
                await self.settle(pilot)
                self.assertEqual(self.app.selected_key, key)
                rows = table.scrollable_content_region.height - 1  # below the header
                self.assertTrue(0 <= table.cursor_row - int(table.scroll_y) < rows, (table.cursor_row, table.scroll_y))
            with self.subTest("a selection moved elsewhere is brought into view, wherever the list was"):
                table.move_cursor(row=0)
                await self.until(pilot, lambda: self.app.selected_key == table.coordinate_to_cell_key((0, 0))[0].value,
                                 "the top row selected")
                table.scroll_to(y=table.max_scroll_y, animate=False)  # the old selection out of view
                await self.until(pilot, lambda: table.scroll_y == table.max_scroll_y, "the list scrolled down")
                self.app.selected_key = table.coordinate_to_cell_key((1, 0))[0].value  # above the window too
                self.app._table_signature = None
                self.app.populate_table()
                await self.until(pilot, lambda: table.scroll_y == 1, "the new selection in view")

    async def test_n_r_and_m_show_the_notices_a_launch_returned(self):
        """A start that differs from what was saved says so; dropping the notice would look like a normal start."""
        dropped = "Dropped recorded effort 'max'. Haiku takes none. The launch will use its default effort."
        kept = "Kept its recorded CODEX_HOME unset."
        agent = next(row for row in self.backend.agents if row["live"] == "stopped")
        shown = lambda: "\n".join("".join(part.text for part in strip) for strip in
                                  self.app.screen._compositor.render_strips())
        toasts = lambda: list(self.app.screen.query("Toast"))
        said = {"spawn": "Spawn agent complete.", "resume": "Resume agent complete.",
                "send": "Message saved; queued: delivery and an answer may follow"}
        for operation, notices in product(said, ([dropped, kept], [])):
            real, line = getattr(DemoBackend, operation), " · ".join([said[operation], *notices])
            fits = len(line) + 2  # the line has a cell of padding on each side
            answer = lambda *args, **options: {**(real(self.backend, *args, **options) or {}), "notices": notices}
            for width in ((fits, fits - 1) if notices else (60,)):
                # A toast goes after 5 seconds, and a busy machine can take that long to draw it: keep it a minute.
                with self.subTest(operation=operation, notices=len(notices), width=width), \
                        patch.object(MultiverseApp, "NOTIFICATION_TIMEOUT", 60), \
                        patch.object(self.backend, operation, answer):
                    agent["live"] = "stopped" if operation == "resume" else "alive"
                    self.app = MultiverseApp(self.backend.root, self.backend, refresh_interval=0)
                    async with self.app.run_test(size=(width, 30), notifications=True) as pilot:
                        await self.settle(pilot)
                        self.app.selected_key = agent_key(agent)
                        self.app.populate_table()
                        await pilot.press({"spawn": "n", "resume": "r", "send": "m"}[operation])
                        if operation == "spawn":
                            await pilot.press("enter")
                        elif operation == "send":
                            self.app.screen.query_one("#field-text", TextArea).load_text("hello")
                            await pilot.press("ctrl+enter")
                        await self.until(pilot, lambda: said[operation] in self.status(), "the result")
                        self.assertEqual(self.status(), line)
                        if width < fits:  # the one-row line cuts them, so they are also shown whole
                            await self.until(pilot, lambda: toasts() and "unset." in shown(), "the notices, whole")
                        else:
                            await self.settle(pilot)
                            self.assertEqual(toasts(), [])
                            self.assertEqual(kept in shown(), bool(notices))

    async def test_the_header_counts_only_kinds_with_agents_and_no_rate_limits(self):
        """A '0 live', a dangling ' · ' or a returning Claude rate-limit window in the header is easy to miss."""
        async with self.app.run_test(size=(140, 32)) as pilot:
            await self.settle(pilot)
            live = next(agent for agent in self.app.snapshot["agents"] if agent.get("live") == "alive")
            live["usage"] = {"state": "ok", "value": {"rate_limits": [
                {"window": "five_hour", "percent_used": 34}, {"window": "seven_day", "percent_used": 12}]}}
            for counts, shown in (
                    ({"total": 0, "alive": 0, "waiting": 0, "focused": 0, "blocked": 0}, ""),
                    ({"total": 4, "alive": 0, "waiting": 0, "focused": 0, "blocked": 0}, "4 agents"),
                    ({"total": 4, "alive": 2, "waiting": 0, "focused": 0, "blocked": 1},
                     "2 live · 1 blocked · 4 agents"),
                    ({"total": 4, "alive": 3, "waiting": 1, "focused": 1, "blocked": 2},
                     "3 live · 1 waiting · 1 focused · 2 blocked · 4 agents")):
                with self.subTest(shown):
                    self.app.snapshot["counts"] = counts
                    self.app.show_totals()
                    self.assertEqual(str(self.app.query_one("#totals", Static).render()), shown)
            errors = patch.object(self.app.plugin_service, "error_count", return_value=2)
            with self.subTest("no agents, only notes"), errors:
                self.app.snapshot.update(counts={"total": 0, "alive": 0, "waiting": 0, "focused": 0, "blocked": 0},
                                         plugin_trouble=True)
                self.app.show_totals()
                line = self.app.query_one("#totals", Static).render()
                self.assertEqual(str(line), "2 plugin errors · plugins unreadable")
                self.assertEqual([str(line)[span.start:span.end] for span in line.spans
                                  if getattr(span.style, "foreground", None) == Color.parse(theme.PEACH)],
                                 ["plugins unreadable"])

    async def test_message_keeps_original_recipient_during_refresh(self):
        """A message goes to the agent selected when the form opened, even if a refresh reorders the rows before
        submit; a break goes unnoticed because the message lands in another agent's inbox and the form closes
        normally."""
        async with self.app.run_test(size=(120, 32)) as pilot:
            await self.settle(pilot)
            original = self.app.selected["id"]
            await pilot.press("m")
            self.app.screen.query_one("#field-text", TextArea).load_text("What did you verify?\nInclude evidence.")
            self.backend.agents.reverse()
            self.app.refresh_snapshot()
            await self.settle(pilot)
            self.assertIsInstance(self.app.screen, Form)
            await pilot.press("ctrl+enter")
            await self.settle(pilot)
            self.assertEqual(len(self.backend.messages), 1)
            self.assertEqual(self.backend.messages[0]["to"], original)
            self.assertIn("\n", self.backend.messages[0]["text"])

    async def test_focus_toggle_marks_the_agent_and_the_persons_message_still_reaches_it(self):
        """f focuses the selected agent for a chosen length, marks it in the table, header, status line and inspector,
        and m on it still sends a steer, since a focus holds only agents' messages, then f unfocuses it; a break goes
        unnoticed because the person's answer to the question the focus protects would wait in an inbox instead."""
        async with self.app.run_test(size=(140, 32)) as pilot:
            await self.settle(pilot)
            agent = dict(self.app.selected)
            key = agent_key(agent)
            await pilot.press("f", "escape")
            await self.settle(pilot)
            self.assertNotIsInstance(self.app.screen, ChoiceScreen)
            self.assertIsNone(self.app.visible_agents[key].get("focus"))
            await pilot.press("f")
            self.assertIsInstance(self.app.screen, ChoiceScreen)
            choices = self.app.screen.query_one("#choices", OptionList)
            self.assertEqual([str(choices.get_option_at_index(i).prompt) for i in range(choices.option_count)],
                             ["5 minutes", "20 minutes", "1 hour", "Until its next turn ends", "Until unfocused"])
            await pilot.press("down", "enter")
            await self.settle(pilot)
            row = self.app.visible_agents[key]
            self.assertIsNotNone(row["focus"]["until"])
            self.assertIn("◉", self.app.query_one("#agents", DataTable).get_cell(key, "name").plain)
            self.assertIn("1 focused", str(self.app.query_one("#totals", Static).render()))
            self.assertIn(f'Focused {agent["name"]} until', str(self.app.query_one("#status", Static).render()))
            self.assertIn("min left", str(self.app.query_one("#selection", Static).render()))
            await pilot.press("p")
            await self.settle(pilot)
            self.assertIn("f unfocuses", str(self.app.query_one("#inspect-state", Static).render()))
            await pilot.press("p", "m")
            self.assertIn("(focused)", str(self.app.screen.query_one("#dialog-title").render()))
            self.app.screen.query_one("#field-text", TextArea).load_text("Answer when you can")
            await pilot.press("ctrl+enter")
            await self.settle(pilot)
            self.assertEqual(self.backend.messages[-1]["delivery"], "steer")
            status = str(self.app.query_one("#status", Static).render())
            self.assertIn("Message saved", status)
            self.assertNotIn("inbox", status)
            await pilot.press("f")
            await self.settle(pilot)
            self.assertIsNone(self.app.visible_agents[key].get("focus"))
            self.assertIn(f'Unfocused {agent["name"]}', str(self.app.query_one("#status", Static).render()))
            self.assertNotIn("◉", self.app.query_one("#agents", DataTable).get_cell(key, "name").plain)
            # A turn focus is offered only while the harness reports turns; this agent is stopped.
            stopped = next(a for a in self.backend.agents if a["name"] == "training-check")
            self.app.select_key(agent_key(stopped))
            await pilot.press("f")
            choices = self.app.screen.query_one("#choices", OptionList)
            self.assertNotIn("Until its next turn ends",
                             [str(choices.get_option_at_index(i).prompt) for i in range(choices.option_count)])
            await pilot.press("end", "enter")
            await self.settle(pilot)
            self.assertIsNone(self.app.visible_agents[agent_key(stopped)]["focus"]["until"])

    async def test_a_message_sent_as_the_agent_focuses_still_reaches_it_and_a_held_one_says_so(self):
        """A focus that starts while the message form is open doesn't hold the person's message back, and a message
        mv2 does hold (a dashboard run in an agent's shell sends as that agent) is reported saved, not failed; a break
        either keeps the person's answer from the agent or reports a saved message as failed, so it is sent twice."""
        async with self.app.run_test(size=(140, 32)) as pilot:
            await self.settle(pilot)
            agent = dict(self.app.selected)
            await pilot.press("m")
            self.app.screen.query_one("#field-text", TextArea).load_text("Here is the answer")
            self.backend.focus(Path(agent["universe"]), agent["id"])
            await pilot.press("ctrl+enter")
            await self.settle(pilot)
            self.assertNotIsInstance(self.app.screen, Form)
            self.assertEqual([(m["text"], m["delivery"]) for m in self.backend.messages],
                             [("Here is the answer", "steer")])
            self.assertNotIn("inbox", self.status())

            held = {"delivery": "inbox-only", "intended": "steer", "state": "held", "saved": True, "ok": True,
                    "focus": self.backend.find(Path(agent["universe"]), agent["id"])["focus"]}
            with patch.object(self.backend, "send", lambda *args, **kwargs: held):
                await pilot.press("m")
                self.app.screen.query_one("#field-text", TextArea).load_text("From the agent's shell")
                await pilot.press("ctrl+enter")
                await self.settle(pilot)
            self.assertIn("saved to its inbox instead", self.status())
            self.assertNotIn("rror", self.status())

    async def test_a_failing_backend_operation_never_ends_the_dashboard(self):
        """Send, inspect, spawn and attach raising, attach inside Textual's suspend, leave the error on show, the rows
        listed, a spawn draft kept and input working, and a send that is saved but not delivered is not reported as
        complete; fragile because Textual ends the app on an unhandled worker exception and suspend() skips its resume
        when the body raises, these errors happen only in the field (LAB-UI003), and a returned failure, unlike a
        raised one, reads as success unless the status is built from the delivery receipt."""
        resumed = []

        @contextmanager
        def suspend():
            # Match Textual: code after yield is skipped if the body raises.
            yield
            resumed.append(True)

        async with self.app.run_test(size=(120, 32)) as pilot:
            await self.settle(pilot)
            agent = self.app.selected_key
            with self.subTest(operation="send"), \
                    patch.object(self.backend, "send", side_effect=OSError("Inbox is read-only")):
                await pilot.press("m")
                self.app.screen.query_one("#field-text", TextArea).load_text("test")
                await pilot.press("ctrl+enter")
                await self.settle(pilot)
                self.assertIn("read-only", self.status())
                self.assertFalse(self.app.operating)
            undelivered = {"saved": True, "state": "unavailable", "ok": False,
                           "native_delivery": {"state": "unavailable", "reason": "Native bridge is unavailable"}}
            with self.subTest(operation="send, saved but not delivered"), \
                    patch.object(self.backend, "send", return_value=undelivered):
                await pilot.press("m")
                self.app.screen.query_one("#field-text", TextArea).load_text("Keep this saved")
                await pilot.press("ctrl+enter")
                await self.settle(pilot)
                self.assertIn("Native bridge is unavailable", self.status())
                self.assertNotIn("complete", self.status())
                self.assertFalse(self.app.operating)
            with self.subTest(operation="inspect"), \
                    patch.object(self.backend, "inspect", side_effect=OSError("Pane unavailable")):
                await pilot.press("p")
                await self.settle(pilot)
                self.assertIn("Pane unavailable", str(self.app.query_one("#preview", Static).render()))
                self.assertFalse(self.app.operating)
                await pilot.press("p")
            with self.subTest(operation="spawn"), \
                    patch.object(self.backend, "spawn", side_effect=OSError("Harness unavailable")):
                self.app.select_key(group_key(self.review))
                await pilot.press("n", *"queen", "tab", "tab", *"Verify")
                before = dict(self.app.draft.values)
                await pilot.press("enter")
                await self.settle(pilot)
                self.assertEqual(self.app.draft.values, before)
                self.assertIn("Harness unavailable", self.status())
                self.assertFalse(self.app.operating)
                await pilot.press("escape")
                self.assertIsNone(self.app.draft)
            with self.subTest(operation="attach"), patch.object(self.app, "suspend", side_effect=suspend), \
                    patch.object(self.backend, "attach", side_effect=RuntimeError("no current client")):
                self.app.select_key(agent)
                await pilot.press("enter")
                await self.settle(pilot)
                self.assertEqual(resumed, [True])
                self.assertIn("no current client", self.status())
                self.assertFalse(self.app.operating)
            self.assertEqual(len(self.app.screen_stack), 1)
            self.assertEqual(len(self.app.visible_agents), 7)
            self.assertEqual(len(self.backend.agents), 7)
            self.assertEqual(self.backend.calls, [])
            await pilot.press("slash", *"gearbox")
            self.assertEqual([a["name"] for a in self.app.visible_agents.values()], ["verifier"])

    async def test_typed_keys_never_trigger_global_actions(self):
        """Text typed into the filter, a spawn draft or the message editor, in one terminal read or key by key, is never
        read as single-letter bindings (s stop, q quit, m message, n new agent), and a draft survives a refresh;
        fragile because a terminal delivers a burst in one read before focus moves, and a dropped / silently corrupts a
        message."""
        # Every query below that ends with Enter matches it: one that matched nothing would hide the list it focuses.
        self.backend.scopes[self.review]["name"] = "Testing queue names"
        async with self.app.run_test(size=(120, 32)) as pilot:
            await self.settle(pilot)
            search = self.app.query_one("#filter", Input)
            with ExitStack() as stack:
                actions = {name: stack.enter_context(patch.object(self.app, "action_" + name))
                           for name in ("stop", "kill", "spawn", "subverse", "message", "resume", "attach", "quit",
                                        "preview", "details")}
                # Each row: whether the inspector is open first, the terminal reads, then the query and focus.
                for inspector, reads, query, focused in (
                        (True, ["/Testing queue\r"], "Testing queue", "#agents"),  # the live repro's exact batch
                        (True, ["/Testing", " queue names\r"], "Testing queue names", "#agents"),  # after it closed
                        (False, ["/nmsqgpvr", "/q"], "nmsqgpvr/q", "#filter"),
                        # Reopening selects the old query, so new text replaces it.
                        (False, ["/Testing\r", "/ new message stop resume"], " new message stop resume", "#filter")):
                    with self.subTest(reads=reads):
                        await pilot.press("escape")
                        if inspector:
                            MultiverseApp.action_preview(self.app)
                            self.assertIsNotNone(self.app.inspector.row)
                        for read in reads:
                            self.buffered(read)
                            await self.settle(pilot)
                        self.assertEqual(search.value, query)
                        await self.until(pilot, lambda: self.app.focused is self.app.query_one(focused),
                                         f"focus on {focused}")  # Enter moves it back a step after the keys
                        self.assertEqual(len(self.app.screen_stack), 1)
                        self.assertIsNone(self.app.draft)
                with self.subTest("paced keys reopening the search"):
                    await pilot.press("enter", "slash", *"paced names")
                    self.assertEqual(search.value, "paced names")
                    self.assertIs(self.app.focused, search)
                for name, action in actions.items():
                    with self.subTest(action=name):
                        action.assert_not_called()
            self.assertEqual(self.backend.calls, [])
            await pilot.press("escape")
            self.assertFalse(search.display)
            with self.subTest("slashes in the filter, a draft and the message editor"):
                self.app.select_key(agent_key(self.backend.agents[0]))
                await pilot.press("slash", "a", "slash", "b")
                self.assertEqual(search.value, "a/b")
                await pilot.press("escape", "n", "tab", "tab", "a", "slash", "b")
                self.assertEqual(self.app.draft.values["model"], "a/b")
                await pilot.press("escape", "m")
                await pilot.press("a", "slash", "b")
                self.assertEqual(self.app.screen.query_one("#field-text", TextArea).text, "a/b")
                await pilot.press("escape")
            with self.subTest("action letters typed into a spawn draft, then a refresh"):
                self.app.select_key(group_key(self.review))
                await pilot.press("n", *"queen", "tab", "tab", *"Verify", "shift+enter", *"q n m s", "tab", *"model-a")
                before = dict(self.app.draft.values)
                key = self.app.draft.key
                self.backend.agents.reverse()
                self.app.refresh_snapshot()
                await self.settle(pilot)
                self.assertEqual(self.app.draft.values, before)
                self.assertIn("q n m s", "".join(before.values()))
                self.assertEqual(self.app.selected_key, key)
                self.assertEqual(self.app.draft.scope, self.review)
                await pilot.press("escape")
                self.assertIsNone(self.app.draft)
            self.assertEqual(self.backend.calls, [])
            self.assertEqual(len(self.backend.agents), 7)

    async def test_stale_async_results_are_discarded(self):
        """A delayed pane capture of the previous agent, or a delayed scan of the parent after entering a child, is
        dropped; a break goes unnoticed because it shows another agent's terminal under the selected name, or the
        parent's rows under the child's title."""
        entered, release = Event(), Event()
        async with self.app.run_test(size=(140, 32)) as pilot:
            await self.settle(pilot)
            original = dict(self.app.selected)
            reviewer = next(a for a in self.backend.agents if a["name"] == "reviewer")

            def capture(root, reference):
                if reference == original["id"]:
                    entered.set()
                    release.wait(15)  # held until the inspector has moved on; longer than until's bound
                    return "OLD PANE"
                return "NEW PANE"

            with self.subTest("a pane capture of the previous agent"), \
                    patch.object(self.backend, "inspect", side_effect=capture):
                await pilot.press("p")
                await asyncio.to_thread(entered.wait, 1)
                try:
                    self.app.select_key(agent_key(reviewer))
                    # The inspector moves on while the old capture is still held, so it lands late.
                    await self.until(pilot, lambda: self.inspecting(reviewer), "the inspector on the new agent")
                finally:
                    release.set()
                await self.settle(pilot)
                self.assertIn("NEW PANE", str(self.app.query_one("#preview", Static).render()))
                self.assertNotIn("OLD PANE", str(self.app.query_one("#preview", Static).render()))
                await pilot.press("p")
            entered.clear()
            release.clear()
            snapshot = self.backend.snapshot

            def slow(root):
                if root == self.backend.root:
                    entered.set()
                    release.wait(3)
                return snapshot(root)

            with self.subTest("a scan of the parent after entering a child"), \
                    patch.object(self.backend, "snapshot", side_effect=slow):
                self.app.refresh_snapshot()
                await asyncio.to_thread(entered.wait, 1)
                try:
                    self.app.select_key(group_key(self.cad))
                    await pilot.press("enter")
                finally:
                    release.set()
                await self.settle(pilot)
                self.assertEqual(self.app.snapshot["root"], self.cad)
                self.assertEqual(self.app.title, "CAD Lab")

    async def test_inline_harness_selector_keyboard_mouse_and_scoping(self):
        """The inline harness selector takes keyboard and mouse but no typed text, and Enter on it creates the agent in
        the selected group; kept because Enter there once only moved on to the model, and nothing shows that the press
        did not create the agent (b1b6a6e)."""
        self.backend.scopes[self.review]["harnesses"] = ["codex", "claude"]
        async with self.app.run_test(size=(110, 28)) as pilot:
            await self.settle(pilot)
            self.app.select_key(group_key(self.review))
            await pilot.press("n", "tab")
            await pilot.pause()
            menu = self.app.query_one("#draft-menu", OptionList)
            self.assertTrue(menu.display)
            self.assertEqual(menu.option_count, 2)
            self.assertEqual(self.app.draft.values["harness"], "codex")
            await pilot.press(*"garbage", "backspace")
            self.app.query_one("#agents").post_message(events.Paste("pi"))
            await pilot.pause()
            self.assertEqual(self.app.draft.values["harness"], "codex")
            await pilot.press("down")
            self.assertEqual(self.app.draft.values["harness"], "claude")
            await pilot.press("tab")
            await self.settle(pilot)
            self.assertEqual(self.app.draft.active, "model")
            self.assertIn("Model", str(self.app.query_one("#selection", Static).render()))
            self.assertEqual(menu.option_count, 3)  # Claude's demo list now: default and two models
            await pilot.press("shift+tab")
            await pilot.pause()
            self.assertTrue(await pilot.click("#draft-menu", offset=(3, 1)))
            await pilot.pause()
            self.assertEqual(self.app.draft.values["harness"], "codex")
            self.assertEqual(self.app.draft.active, "model")
            created = len(self.backend.agents) + 1
            await pilot.press("shift+tab")
            self.assertEqual(self.app.draft.active, "harness")
            await pilot.press("enter")
            await self.settle(pilot)
            self.assertIsNone(self.app.draft)
            self.assertEqual(len(self.backend.agents), created)
            self.assertEqual(self.backend.agents[-1]["harness"], "codex")
            self.assertEqual(self.backend.agents[-1]["universe"], str(self.review))

    async def test_escape_on_a_kill_or_delete_confirmation_does_nothing(self):
        """Esc on the Kill and Delete confirmations leaves the agent in place and running, and Ctrl+Enter on the same
        confirmation carries the action out; fragile because Esc hands the callback None and a callback that does not
        check for it kills or deletes on cancel, the one slip that loses work, and nothing else notices."""
        async with self.app.run_test(size=(120, 32)) as pilot:
            await self.settle(pilot)
            agents = len(self.backend.agents)
            for key, title, done in (("K", "Kill", lambda: [call[0] for call in self.backend.calls] == ["kill"]),
                                     ("d", "Delete", lambda: len(self.backend.agents) == agents - 1)):
                with self.subTest(title):
                    await pilot.press(key)
                    self.assertIsInstance(self.app.screen, Form)
                    self.assertIn(title, self.app.screen.form_title)
                    await pilot.press("escape")
                    await self.settle(pilot)
                    self.assertEqual(len(self.app.screen_stack), 1)
                    self.assertFalse(done(), f"Esc on the {title} confirmation carried it out")
                    await pilot.press(key, "ctrl+enter")  # the same confirmation does act when it is accepted
                    await self.settle(pilot)
                    self.assertTrue(done(), f"Ctrl+Enter on the {title} confirmation did nothing")

    async def test_the_inspector_counts_unread_inbox_messages_and_i_shows_them(self):
        """The inspector counts the agent's unread inbox messages and keeps the count current while it stays open, shows
        none for an agent without any, and i shows them; a break hides what waits for an agent, and nothing else would
        show it."""
        agent, other = self.backend.agents[0], self.backend.agents[1]
        self.backend.send(Path(agent["universe"]), agent["id"], "Please re-check the second hunk", queue_only=True)
        line = lambda: self.app.query_one("#inspect-inbox", Static)
        async with self.app.run_test(size=(120, 32)) as pilot:
            await self.settle(pilot)
            self.app.select_key(agent_key(agent))
            await pilot.press("p")
            await self.settle(pilot)
            self.assertTrue(line().display)
            self.assertIn("1 unread inbox message", str(line().render()))
            await pilot.press("i")
            await self.settle(pilot)
            self.assertIsInstance(self.app.screen, Details)
            self.assertIn("Please re-check the second hunk", self.app.screen.content)
            await pilot.press("escape")
            self.backend.send(Path(agent["universe"]), agent["id"], "And the third", queue_only=True)
            await pilot.press("f5")
            await self.settle(pilot)
            self.assertIn("2 unread inbox messages", str(line().render()))
            self.backend.messages.clear()  # the agent reads them
            await pilot.press("f5")
            await self.settle(pilot)
            self.assertFalse(line().display)
            self.app.select_key(agent_key(other))
            await self.until(pilot, lambda: self.inspecting(other), "the inspector on the other agent")
            await self.settle(pilot)
            self.assertFalse(line().display)

    async def test_a_dormant_agent_has_no_terminal_box(self):
        """The inspector shows no terminal box for a dormant agent and offers r instead, and the box is back once r
        resumes it; a break shows an observation such as "Pane belongs to a different launch" as if it were the pane."""
        agent = self.backend.agents[0]
        self.backend.stop(Path(agent["universe"]), agent["id"])
        async with self.app.run_test(size=(120, 32)) as pilot:
            await self.settle(pilot)
            self.app.select_key(agent_key(agent))
            await pilot.press("p")
            await self.settle(pilot)
            self.assertEqual(self.app.inspector.row["id"], agent["id"])
            self.assertFalse(self.app.query_one("#pane-scroll").display)
            self.assertIn("r resume", str(self.app.query_one("#inspect-hint", Static).render()))
            await pilot.press("r")
            await self.settle(pilot)
            self.assertEqual(self.app.inspector.row["live"], "alive")
            self.assertTrue(self.app.query_one("#pane-scroll").display)

    async def test_enter_uses_cursor_before_highlight_message_is_dispatched(self):
        """Enter acts on the row under the cursor even before Textual has dispatched the highlight message; kept for
        the lab finding, since a fast key after a move otherwise opens or attaches the previously highlighted row and
        the user types into the wrong agent (LAB-UI003)."""
        async with self.app.run_test(size=(120, 32)) as pilot:
            await self.settle(pilot)
            old_agent = self.app.selected
            table = self.app.query_one("#agents", DataTable)
            index = list(self.app.visible_rows).index(group_key(self.cad))
            # Move and activate in one event-loop turn, as with batched keys.
            table.move_cursor(row=index, animate=False)
            self.assertIs(self.app.selected, old_agent)
            self.app.action_open()
            await self.settle(pilot)
            self.assertEqual(self.app.root, self.cad)
            self.assertEqual(self.backend.calls, [])


if __name__ == "__main__":
    unittest.main()
