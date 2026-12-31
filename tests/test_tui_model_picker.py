"""n picks a model, and an effort where the model takes one, from the harness's list."""
import asyncio
from pathlib import Path
import sys
from threading import Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
from textual import events
from textual.widgets import OptionList, Static

from multiverse.plugins.testing import PluginTestCase
from multiverse.runtime import model_choices
from multiverse.store import read, write
from multiverse.ui.app import MultiverseApp
from multiverse.ui.tree import agent_key, group_key
from isolation import isolate
from tui_demo import DemoBackend


class PickerCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        isolate(self)
        self.backend = DemoBackend()
        self.app = MultiverseApp(self.backend.root, self.backend, refresh_interval=0)
        self.review = self.backend.root / "subverses/pr-review"

    async def settle(self, pilot):
        for _ in range(3):
            await pilot.pause()
            await self.app.workers.wait_for_complete()
        while self.app.scanning:  # a dropped scan, or an action, ends by starting the next: not seen by the wait above
            await self.app.workers.wait_for_complete()
        await pilot.pause()

    async def until(self, pilot, check, what, timeout=10.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while not check():
            if asyncio.get_running_loop().time() > deadline:
                self.fail(f"timed out waiting for {what}")
            await pilot.pause(0.02)

    def menu(self):
        menu = self.app.query_one("#draft-menu", OptionList)
        return [str(menu.get_option_at_index(i).prompt) for i in range(menu.option_count)] if menu.display else []

    def selection(self):
        return str(self.app.query_one("#selection", Static).render())

    async def draft(self, pilot, harness):
        """A fresh n in the review group, its harness set to `harness`, the model field focused once its list is read."""
        await self.start(pilot, harness)
        await pilot.press("tab")
        await self.until(pilot, lambda: not self.app.draft.reading(), "the harness's model list")
        await self.settle(pilot)

    async def start(self, pilot, harness):
        if self.app.draft:
            await pilot.press("escape")
        self.app.select_key(group_key(self.review))
        await pilot.press("n", "tab")
        for _ in self.app.draft.harnesses:
            if self.app.draft.values["harness"] == harness:
                break
            await pilot.press("down")
        self.assertEqual(self.app.draft.values["harness"], harness)


class ModelPickerTests(PickerCase):
    async def test_n_offers_the_harness_list_and_sends_exactly_what_was_picked(self):
        """With a model list, n's model is picked from it (neither typed nor pasted), an Effort field appears only for a model that takes one,
        what is created is exactly the picked model and effort, a harness or model change clears what no longer
        applies, there is no default where core won't allow one, with default the effort follows the model the settings
        configure, a model can be typed beside the list only where core takes unlisted
        IDs, a harness without a list (or whose list can't be read) takes a typed model, and nothing is created
        while the list is being read; fragile because what the picker shows and what spawn gets are kept apart, so
        an effort left from another model or a model from another harness would be sent where the person can't see
        it."""
        async with self.app.run_test(size=(120, 30)) as pilot:
            await self.settle(pilot)
            with self.subTest("the list, with the harness default first, and typing ignored"):
                await self.draft(pilot, "claude")
                self.assertEqual(self.menu(), ["default", "Opus 5.5 (claude-opus-5-5)", "Haiku 4.5 (claude-haiku-4-5)"])
                await pilot.press(*"gpt-5")
                self.app.query_one("#agents").post_message(events.Paste("gpt-5"))
                await pilot.pause()
                self.assertEqual(self.app.draft.values["model"], "")
                self.assertNotIn("effort", self.app.draft.fields)
            with self.subTest("a model that takes efforts adds the Effort field, with its own list"):
                await pilot.press("down")
                self.assertEqual(self.app.draft.values["model"], "claude-opus-5-5")
                self.assertIn("Model: Opus 5.5 (claude-opus-5-5) ▾", self.selection())
                self.assertEqual(self.menu()[0], "default")  # no configured model: a pick names no default
                self.app.query_one("#agents").post_message(events.Paste("stray"))  # never throws the pick away
                await pilot.pause()
                self.assertEqual(self.app.draft.values["model"], "claude-opus-5-5")
                await pilot.press("tab")
                await self.settle(pilot)
                self.assertEqual(self.app.draft.active, "effort")
                self.assertEqual(self.menu(), ["default", "low", "medium", "high", "xhigh"])
                await pilot.press("down", "down")
                self.assertEqual(self.app.draft.values["effort"], "medium")
            with self.subTest("a model that takes none drops the effort, and a harness change drops both"):
                await self.draft(pilot, "claude")
                await pilot.press("down", "tab", "down")  # Opus, effort low
                self.assertEqual(self.app.draft.values["effort"], "low")
                await pilot.press("shift+tab", "down")
                self.assertEqual(self.app.draft.values["model"], "claude-haiku-4-5")
                self.assertEqual(self.app.draft.values["effort"], "")
                self.assertNotIn("effort", self.app.draft.fields)
                await pilot.press("up")  # back to Opus: the effort starts from default again
                self.assertEqual(self.app.draft.values["effort"], "")
                await pilot.press("tab", "down", "shift+tab", "shift+tab", "up")  # effort low, then harness: to codex
                self.assertEqual(self.app.draft.values["harness"], "codex")
                self.assertEqual((self.app.draft.values["model"], self.app.draft.values["effort"]), ("", ""))
            with self.subTest("Enter creates exactly the picked model and effort"):
                await self.draft(pilot, "claude")
                await pilot.press("down", "tab", "down", "down", "down", "enter")
                await self.settle(pilot)
                self.assertIsNone(self.app.draft)
                created = self.backend.agents[-1]
                self.assertEqual((created["harness"], created["model"], created["effort"]),
                                 ("claude", "claude-opus-5-5", "high"))
            with self.subTest("where core won't let the model or effort be left unset, there's no default and Enter waits"):
                real = self.backend.model_choices
                self.backend.model_choices = lambda root, harness: {**real(root, harness), "unset": False, "models": [
                    {**model, "effort_unset": False} for model in real(root, harness)["models"]]}
                try:
                    agents = len(self.backend.agents)
                    await self.draft(pilot, "claude")
                    self.assertEqual(self.menu(), ["Opus 5.5 (claude-opus-5-5)", "Haiku 4.5 (claude-haiku-4-5)"])
                    self.assertIn("choose a model", self.selection())
                    await pilot.press("up")  # nothing chosen yet: the first step back is the last choice
                    self.assertEqual(self.app.draft.values["model"], "claude-haiku-4-5")
                    await pilot.press("escape")
                    await self.draft(pilot, "claude")
                    await pilot.press("enter")
                    await self.settle(pilot)
                    self.assertEqual(len(self.backend.agents), agents)
                    self.assertIn("Choose a model", str(self.app.query_one("#status", Static).render()))
                    await pilot.press("down", "tab")  # Opus: its effort must be chosen too
                    await self.settle(pilot)
                    self.assertEqual(self.menu(), ["low", "medium", "high", "xhigh"])
                    await pilot.press("enter")
                    await self.settle(pilot)
                    self.assertEqual(len(self.backend.agents), agents)
                    await pilot.press("down", "enter")
                    await self.settle(pilot)
                    self.assertEqual((self.backend.agents[-1]["model"], self.backend.agents[-1]["effort"]),
                                     ("claude-opus-5-5", "low"))
                finally:
                    self.backend.model_choices = real
            with self.subTest("a model the settings configure: default stays unset, and its effort follows it"):
                real = self.backend.model_choices
                self.backend.model_choices = lambda root, harness: {
                    **real(root, harness), "default_model": "claude-opus-5-5",
                    "models": [{**model, "effort_unset": model["id"] != "claude-opus-5-5"}
                               for model in real(root, harness)["models"]]}
                try:
                    agents = len(self.backend.agents)
                    await self.draft(pilot, "claude")
                    self.assertEqual(self.menu()[0], "default (Opus 5.5)")
                    self.assertIn("effort", self.app.draft.fields)  # Opus's, though the model is left unset
                    await pilot.press("tab")
                    await self.settle(pilot)
                    self.assertEqual(self.menu(), ["low", "medium", "high", "xhigh"])  # its effort must be chosen
                    await pilot.press("enter")
                    await self.settle(pilot)
                    self.assertEqual(len(self.backend.agents), agents)
                    self.assertIn("Choose an effort", str(self.app.query_one("#status", Static).render()))
                    await pilot.press("down", "enter")
                    await self.settle(pilot)
                    self.assertEqual((self.backend.agents[-1]["model"], self.backend.agents[-1]["effort"]), (None, "low"))
                    await self.draft(pilot, "claude")
                    await pilot.press("down", "down")  # Haiku picked: no effort, and none carried over
                    self.assertNotIn("effort", self.app.draft.fields)
                    self.assertEqual(self.menu()[0], "default (Opus 5.5)")  # what unset launches, not the pick
                finally:
                    self.backend.model_choices = real
            with self.subTest("with no subset, a model can also be typed beside the list"):
                real = self.backend.model_choices
                self.backend.model_choices = lambda root, harness: {**real(root, harness), "free_form": True}
                try:
                    agents = len(self.backend.agents)
                    await self.draft(pilot, "claude")
                    self.assertIn("or type a model ID", self.selection())
                    await pilot.press("down", "tab", "down", "shift+tab")  # Opus, effort low, back to the model
                    await pilot.press(*"claude-next-x", "backspace", "backspace")
                    self.assertEqual(self.app.draft.values["model"], "claude-next")
                    self.assertEqual(self.app.draft.values["effort"], "")  # a typed model has no effort list
                    self.assertNotIn("effort", self.app.draft.fields)
                    await pilot.press("down")  # the list again
                    self.assertEqual(self.app.draft.values["model"], "")
                    await pilot.press("down")
                    self.assertEqual(self.app.draft.values["model"], "claude-opus-5-5")
                    self.app.query_one("#agents").post_message(events.Paste("claude-pasted"))
                    await pilot.pause()
                    self.assertEqual(self.app.draft.values["model"], "claude-pasted")
                    await pilot.press("enter")
                    await self.settle(pilot)
                    self.assertEqual(len(self.backend.agents), agents + 1)
                    self.assertEqual((self.backend.agents[-1]["model"], self.backend.agents[-1]["effort"]),
                                     ("claude-pasted", None))
                finally:
                    self.backend.model_choices = real
            with self.subTest("an effort can be typed too: for a model picked or typed, never for one that takes none"):
                real = self.backend.model_choices
                self.backend.model_choices = lambda root, harness: {
                    **real(root, harness), "free_form": True, "effort_free_form": True,
                    "models": [{**model, "configured_effort": "high" if model["efforts"] else None}
                               for model in real(root, harness)["models"]]}
                try:
                    await self.draft(pilot, "claude")
                    self.assertNotIn("effort", self.app.draft.fields)  # no model is named, so core takes no effort
                    await pilot.press("down", "tab")
                    await self.settle(pilot)
                    self.assertEqual(self.menu(), ["default (high)", "low", "medium", "high", "xhigh"])  # only offers
                    self.assertIn("or type an effort", self.selection())
                    await pilot.press(*"ultra")
                    self.assertEqual(self.app.draft.values["effort"], "ultra")
                    self.assertIn("Effort: ultra", self.selection())
                    self.assertNotIn("▾", self.selection())  # text being typed, not a pick
                    await pilot.press("shift+tab", "down")  # Haiku takes none
                    self.assertNotIn("effort", self.app.draft.fields)
                    self.assertEqual(self.app.draft.values["effort"], "")
                    await pilot.press("up", "tab", *"ultra", "shift+tab", *"opus")  # typed by its alias: Opus's efforts
                    self.assertEqual(self.app.draft.efforts(), ("low", "medium", "high", "xhigh"))
                    await pilot.press("ctrl+u", *"claude-next")  # no list for it: the effort is only typed
                    self.assertIn("effort", self.app.draft.fields)
                    await pilot.press("tab", "ctrl+u")
                    await self.settle(pilot)
                    self.assertEqual(self.menu(), [])
                    self.assertIn("type an effort", self.selection())
                    self.app.query_one("#agents").post_message(events.Paste("max"))
                    await pilot.pause()
                    await pilot.press("enter")
                    await self.settle(pilot)
                    self.assertEqual((self.backend.agents[-1]["model"], self.backend.agents[-1]["effort"]),
                                     ("claude-next", "max"))
                    await self.draft(pilot, "claude")
                    await pilot.press(*"claude-next", "tab", *"ultra", "shift+tab", "down", "down")  # then Opus
                    self.assertEqual(self.app.draft.values["model"], "claude-opus-5-5")
                    self.assertEqual(self.app.draft.values["effort"], "")  # typed for the other model
                finally:
                    self.backend.model_choices = real
            with self.subTest("a harness with no list takes a typed model"):
                await self.draft(pilot, "pi")
                await pilot.press(*"local-model")
                self.assertEqual(self.app.draft.values["model"], "local-model")
                self.assertEqual(self.menu(), [])
            with self.subTest("a list that can't be read: the model is typed, and the line says why"):
                real = self.backend.model_choices
                self.backend.model_choices = lambda root, harness: (_ for _ in ()).throw(OSError("no table"))
                try:
                    await self.draft(pilot, "claude")
                    await pilot.press(*"claude-x")
                    self.assertEqual(self.app.draft.values["model"], "claude-x")
                    self.assertIn("couldn't read its models: no table", self.selection())
                finally:
                    self.backend.model_choices = real
            with self.subTest("nothing is created while the list is being read"):
                gate, agents = Event(), len(self.backend.agents)
                self.backend.model_choices = lambda root, harness: gate.wait(10) and real(root, harness)
                try:
                    await self.start(pilot, "claude")
                    await pilot.press("tab", *"typed", "enter")
                    await pilot.pause()
                    self.assertIsNotNone(self.app.draft)
                    self.assertEqual(self.app.draft.values["model"], "")
                    self.assertEqual(len(self.backend.agents), agents)
                    self.assertIn("reading claude's models", self.selection())
                finally:
                    gate.set()
                    self.backend.model_choices = real
                await self.until(pilot, lambda: not self.app.draft.reading(), "the held list")
                await pilot.press("escape")


    async def test_a_failed_start_is_readable_over_the_open_menu(self):
        """The menu never covers the reason a start failed, and a reason too long for the screen opens whole in a
        dialog; a break goes unnoticed because the reason is still in a wide terminal, and only a person with a narrow
        one can't read it (BUG-DASHBOARD-031)."""
        short = " ".join(f"word{number:02d}" for number in range(40))  # about as many rows as a real refusal
        long = " ".join(f"word{number:03d}" for number in range(160))  # taller than a toast at 40x30, not at 120x36
        for field, presses, size, reopen, reason in (
                ("harness", (), (40, 30), "key", short), ("model", ("tab",), (40, 30), "key", short),
                ("model", ("tab",), (40, 30), "paste", short), ("model", ("tab",), (120, 36), "click", long),
                ("harness", (), (40, 30), "dialog", long)):
            with self.subTest(field=field, size=size, reopen=reopen, words=len(reason.split())):
                self.app = MultiverseApp(self.backend.root, self.backend, refresh_interval=0)
                async with self.app.run_test(size=size, notifications=True) as pilot:
                    await self.settle(pilot)
                    await self.start(pilot, "claude")
                    await pilot.press(*presses)
                    await self.until(pilot, lambda: not self.app.draft.reading() and self.menu(), "the menu")

                    def shown():  # what the toast draws
                        found = self.app.screen.query("Toast")
                        if not found:
                            return ""
                        toast = found.first().region
                        strips = self.app.screen._compositor.render_strips()[max(0, toast.y):toast.bottom]
                        drawn = [strip.crop(toast.x + 1, toast.right).text for strip in strips]
                        return " ".join(" ".join(drawn).split())

                    def drawn():
                        return " ".join(" ".join(strip.text for strip in
                                                 self.app.screen._compositor.render_strips()).split())

                    # A toast goes after 5 seconds, and a busy machine can take that long to draw it: keep it a minute.
                    with patch.object(self.backend, "spawn", side_effect=OSError(reason)), \
                            patch.object(MultiverseApp, "NOTIFICATION_TIMEOUT", 60), \
                            patch.object(self.app, "notify", wraps=self.app.notify) as notify:
                        await pilot.press("enter")
                        if reopen == "dialog":
                            await self.until(pilot, lambda: "word000" in drawn(), "the reason's start in a dialog")
                            await pilot.press("end")
                            await self.until(pilot, lambda: "word159" in drawn(), "the reason's end, scrolled to")
                            self.assertEqual(str(self.app.screen.query_one(".detail-title").render()),
                                             "Spawn agent failed")
                            self.assertEqual(notify.call_count, 0)
                            await pilot.press("enter")
                            await self.until(pilot, lambda: len(self.app.screen_stack) == 1, "the dialog closed")
                            fits = " ".join(["a" * 16] * 23)  # 23 rows in a toast at 40x30: room for a 1-row title only
                            self.assertTrue(self.app.toast_fits("Spawn agent", fits))
                            self.assertFalse(self.app.toast_fits("y" * 40, fits))  # its title takes 3 rows
                        else:
                            await self.until(pilot, lambda: reason in shown(), "the whole reason drawn")
                            self.assertEqual((notify.call_args.kwargs["title"], notify.call_args.kwargs["severity"]),
                                             ("Spawn agent", "error"))
                    self.assertEqual(self.app.draft.active, field)
                    self.assertEqual(self.menu(), [])
                    if reopen in ("key", "dialog"):
                        await pilot.press("down")
                    elif reopen == "paste":
                        self.app.query_one("#agents").post_message(events.Paste("opus"))
                    else:
                        table = self.app.query_one("#agents")
                        x = table.ordered_columns[0].width + table.cell_padding * 2 + 1
                        row = list(table.rows).index(self.app.draft.key)
                        await pilot.click("#agents", offset=(x, table.header_height + row - int(table.scroll_y)))
                    await self.until(pilot, self.menu, "the menu again")


class SetModelTests(PickerCase):
    async def test_e_saves_the_model_and_effort_picked_in_the_agents_own_row(self):
        """e edits a running or stopped agent's saved model and effort with the new-agent picker, starting from the
        saved choice; fragile because it reuses n's draft machinery, where a slip would save to the wrong agent, add
        a row, drop the saved effort, or write without a change."""
        agent = next(a for a in self.backend.agents if a["name"] == "reviewer")  # claude, running
        agent.update(model="opus", effort="high")  # an alias, read into the first snapshot
        calls = []
        real = self.backend.set_model
        self.backend.set_model = lambda *args: calls.append(args) or real(*args)
        async with self.app.run_test(size=(140, 36)) as pilot:
            await self.settle(pilot)

            async def edit():
                self.app.select_key(agent_key(agent))
                await self.settle(pilot)
                await pilot.press("e")
                await self.until(pilot, lambda: self.app.draft and not self.app.draft.reading(), "claude's models")
                await self.settle(pilot)

            with self.subTest("its own row, its harness's list, the saved alias picked as its ID, and a running note"):
                rows = len(self.app.query_one("#agents").rows)
                await edit()
                self.assertEqual(self.app.draft.key, agent_key(agent))
                self.assertEqual(len(self.app.query_one("#agents").rows), rows)
                self.assertEqual(self.menu(), ["default", "Opus 5.5 (claude-opus-5-5)", "Haiku 4.5 (claude-haiku-4-5)"])
                self.assertEqual((self.app.draft.values["model"], self.app.draft.values["effort"]),
                                 ("claude-opus-5-5", "high"))
                self.assertIn("keeps its model until it's stopped and resumed",
                              str(self.app.query_one("#status").render()))
            with self.subTest("Enter with nothing changed saves nothing"):
                await pilot.press("enter")
                await self.settle(pilot)
                self.assertIsNone(self.app.draft)
                self.assertEqual(calls, [])
                self.assertIn("unchanged", str(self.app.query_one("#status").render()))
            with self.subTest("Tab moves to Effort; Enter saves exactly the pick, for that agent"):
                await edit()
                await pilot.press("tab", "down", "enter")  # effort high -> xhigh
                await self.settle(pilot)
                self.assertEqual(calls[-1][1:], (agent["id"], "claude-opus-5-5", "xhigh"))
                self.assertEqual((agent["model"], agent["effort"]), ("claude-opus-5-5", "xhigh"))
                self.assertIn("keeps its current model", str(self.app.query_one("#status").render()))
            with self.subTest("a model taking no effort sends none, so core keeps or drops the saved one"):
                await edit()
                await pilot.press("down", "enter")  # Haiku 4.5, no efforts
                await self.settle(pilot)
                self.assertEqual(calls[-1][1:], (agent["id"], "claude-haiku-4-5", None))
            with self.subTest("Esc cancels, saving nothing"):
                before = len(calls)
                await edit()
                await pilot.press("up", "escape")
                await self.settle(pilot)
                self.assertIsNone(self.app.draft)
                self.assertEqual(len(calls), before)
                self.assertEqual(agent["model"], "claude-haiku-4-5")
            with self.subTest("a click on its name keeps a field the editor has, so Tab still moves"):
                await edit()
                table = self.app.query_one("#agents")
                row = list(table.rows).index(agent_key(agent))
                await pilot.click("#agents", offset=(3, table.header_height + row - int(table.scroll_y)))
                await self.settle(pilot)
                self.assertIn(self.app.draft.active, self.app.draft.fields)
                await pilot.press("tab")
                self.assertIn(self.app.draft.active, self.app.draft.fields)
                await pilot.press("escape")
                await self.settle(pilot)
            with self.subTest("the agent leaving the list ends the editor, saving nothing, and nothing raises"):
                before, errors = len(calls), []
                await edit()
                with patch.object(self.app, "_handle_exception", side_effect=errors.append):
                    self.backend.agents.remove(agent)
                    self.app.refresh_snapshot()
                    await self.settle(pilot)
                self.assertEqual(errors, [])
                self.assertIsNone(self.app.draft)
                self.assertIn("no longer listed", str(self.app.query_one("#status").render()))
                self.assertEqual(len(calls), before)


class RenameTests(PickerCase):
    async def test_r_renames_the_agent_in_its_own_row(self):
        """R edits the selected agent's name in its row and sends exactly the new name; fragile because it reuses n's
        draft machinery, where a slip would rename the wrong agent, add a row, or call core for an unchanged name, and
        a refusal that dropped the field would lose what the person typed."""
        reviewer = next(a for a in self.backend.agents if a["name"] == "reviewer")  # running, in pr-review
        verifier = next(a for a in self.backend.agents if a["name"] == "verifier")  # stopped
        calls = []
        real = self.backend.rename
        self.backend.rename = lambda *args: calls.append(args) or real(*args)
        status = lambda: str(self.app.query_one("#status").render())
        async with self.app.run_test(size=(140, 36)) as pilot:
            await self.settle(pilot)

            async def edit(agent, *keys):
                self.app.select_key(agent_key(agent))
                await self.settle(pilot)
                await pilot.press("R")
                await self.until(pilot, lambda: self.app.draft is not None, "the name field")
                await pilot.press(*keys)
                await self.settle(pilot)

            with self.subTest("Enter sends the typed name, and the selection follows the agent"):
                await edit(reviewer, *"critic", "enter")
                await self.until(pilot, lambda: self.app.draft is None and "critic" in status(), "the rename")
                self.assertEqual(calls, [(Path(reviewer["universe"]), reviewer["id"], "critic")])
                self.assertEqual(status(), "Renamed reviewer to critic. Renamed the harness session too.")
                self.assertEqual(self.app.selected_key, agent_key(reviewer))
                self.assertEqual(len(self.app.visible_agents), len(self.backend.agents))  # no row added
            with self.subTest("a stopped agent's session takes the name at its next resume"):
                await edit(verifier, *"checker", "enter")
                await self.until(pilot, lambda: "checker" in status(), "the rename")
                self.assertIn("takes the new name at its next resume", status())
            for case, keys, said in (("an unchanged Enter calls nothing", ("enter",), "critic keeps its name."),
                                     ("Esc calls nothing", ("x", "escape"), ""),
                                     ("an empty name is refused here", ("ctrl+u", "enter"), "Type the new name.")):
                with self.subTest(case):
                    before = len(calls)
                    await edit(reviewer, *keys)
                    self.assertEqual(len(calls), before)
                    self.assertEqual(status(), said)
                    await pilot.press("escape")
                    await self.settle(pilot)
            with self.subTest("core's refusal keeps the field and what was typed"):
                await edit(reviewer, *"pr-writer", "enter")
                await self.until(pilot, lambda: "is taken" in status(), "the refusal")
                self.assertEqual(self.app.draft.values["name"], "pr-writer")
                self.assertEqual(reviewer["name"], "critic")
                await pilot.press("escape")
                await self.settle(pilot)
            with self.subTest("the agent leaving the list ends the edit, renaming nothing"):
                before = len(calls)
                await edit(reviewer, *"gone")
                self.backend.agents.remove(reviewer)
                self.app.refresh_snapshot()
                await self.settle(pilot)
                self.assertIsNone(self.app.draft)
                self.assertEqual(status(), "critic is no longer listed here, so it wasn't renamed.")
                self.assertEqual(len(calls), before)


class NarrowedSettingsTests(PluginTestCase, unittest.IsolatedAsyncioTestCase):
    async def test_n_offers_what_the_universes_harness_settings_allow(self):
        """On a real universe, n's model list is exactly the harness settings' subset, in table order, with no
        default where the subset can't prove the harness's own choice allowed (and one, with its effort, where the
        settings configure a model in it), each model's efforts as narrowed, and
        a stale entry said on the line; fragile because the list comes from core across two modules and a real
        settings file, so a drift would offer a model spawn then refuses, or hide one the person allowed."""
        settings = self.root / "harnesses" / "claude" / "harness.json"
        base = read(settings)
        write(settings, {**base, "settings": {"models": {"sonnet": {"efforts": ["low", "medium"]}, "haiku": {}}}})
        async with self.dashboard(size=(130, 30)) as d:
            created = []
            d.app.backend.spawn = lambda root, values: created.append(dict(values)) or {"id": "new", "name": values["name"]}

            def menu():
                widget = d.app.query_one("#draft-menu", OptionList)
                return [str(widget.get_option_at_index(i).prompt) for i in range(widget.option_count)] if widget.display else []

            def drawn():
                return "\n".join("".join(part.text for part in strip)
                                 for strip in d.app.screen._compositor.render_strips())

            async def draft():
                if d.app.draft:
                    await d.press("escape")
                d.app.select_key(group_key(self.root))
                await d.press("n", "tab")
                for _ in d.app.draft.harnesses:
                    if d.app.draft.values["harness"] == "claude":
                        break
                    await d.press("down")
                await d.press("tab")
                await d.until(lambda: not d.app.draft.reading(), "claude's models")
                await d.settle()

            with self.subTest("the subset, in table order, an alias resolved, and no default for the model"):
                await draft()
                self.assertEqual(menu(), ["Haiku 5.5 (claude-haiku-5-5)", "Sonnet 5.5 (claude-sonnet-5-5)"])
                self.assertIn("narrowed in this universe's harness settings", str(d.app.query_one("#selection").render()))
                await d.press("enter")  # none picked, and the settings name no default
                await d.settle()
                self.assertIn("Choose or type a model: this harness's settings name no default one",
                              str(d.app.query_one("#status").render()))
            with self.subTest("a person types a model and effort the subset doesn't offer; the lists stay the offers"):
                await d.press(*"claude-opus-5-5", "tab", *"max")
                await d.settle()
                self.assertEqual(menu(), [])  # no efforts are offered for it
                await d.press("enter")
                await d.settle()
                self.assertEqual({k: created[-1][k] for k in ("model", "effort")},
                                 {"model": "claude-opus-5-5", "effort": "max"})
            with self.subTest("in a dashboard an agent runs, only the offers are taken"):
                with patch.object(model_choices, "operator_choice", return_value=False):
                    await draft()
                await d.press(*"claude-opus-5-5")
                self.assertEqual(d.app.draft.values["model"], "")
                await d.press("down", "down", "tab", *"max")  # Sonnet
                self.assertEqual((d.app.draft.values["model"], d.app.draft.values["effort"]), ("claude-sonnet-5-5", ""))
            with self.subTest("each model's efforts as narrowed, or all of them with {}; default is always there"):
                await draft()
                await d.press("down", "down", "tab")  # Sonnet
                await d.settle()
                self.assertEqual(menu(), ["default", "low", "medium"])
                await d.press("shift+tab", "up", "tab")  # Haiku
                await d.settle()
                self.assertEqual(menu(), ["default", "low", "medium", "high", "xhigh", "max"])
                await d.press(*"ultra", "shift+tab", "down")  # typed for Haiku, so Sonnet drops it
                self.assertEqual((d.app.draft.values["model"], d.app.draft.values["effort"]), ("claude-sonnet-5-5", ""))
                await d.press("up", "tab")
            with self.subTest("Enter sends exactly the picked model and effort to spawn"):
                await d.press("shift+tab", "down", "tab", "down", "down", "enter")  # Sonnet, medium
                await d.settle()
                self.assertEqual({k: created[-1][k] for k in ("harness", "model", "effort")},
                                 {"harness": "claude", "model": "claude-sonnet-5-5", "effort": "medium"})
            with self.subTest("settings.model in the subset: default leaves it unset, its effort follows it"):
                write(settings, {**base, "settings": {"model": "sonnet", "models": {"sonnet": {"efforts": ["low"]}},
                                                      "model_names": {"claude-sonnet-5-5": "Sonnet (team)"}}})
                await draft()  # named as the Model column names it: the universe's own name, else mv2's
                self.assertEqual(menu(), ["default (Sonnet (team))", "Sonnet (team) (claude-sonnet-5-5)"])
                await d.press("tab")
                await d.settle()
                self.assertEqual(menu(), ["default", "low"])
                await d.press("down", "enter")
                await d.settle()
                self.assertEqual({k: created[-1][k] for k in ("model", "effort")}, {"model": "", "effort": "low"})
            with self.subTest("unnarrowed, default names the spelling a launch records, as the Model column will"):
                write(settings, {**base, "settings": {"model": "sonnet",
                                                      "model_names": {"claude-sonnet-5-5": "Sonnet (team)"}}})
                await draft()  # records 'sonnet', which only the ID's custom name doesn't cover
                found = menu()
                self.assertEqual(found[0], "default (Sonnet 5.5)")
                self.assertIn("Sonnet (team) (claude-sonnet-5-5)", found)
                # The same lookup as the Model column: the exact spelling's own name, else mv2's for it trimmed.
                for spelling, names, expected in ((" sonnet ", {"claude-sonnet-5-5": "Sonnet (team)"}, "Sonnet 5.5"),
                                                  (" sonnet ", {" sonnet ": "Spaced"}, "Spaced")):
                    write(settings, {**base, "settings": {"model": spelling, "model_names": names}})
                    await draft()
                    self.assertEqual(menu()[0], f"default ({expected})", (spelling, names))
            with self.subTest("a configured ID outside the table is selectable and marked unverified"):
                write(settings, {**base, "settings": {"model": "claude-private", "models": {
                    "claude-private": {"efforts": ["low", "medium"]}, "haiku": {}},
                    "model_names": {"claude-private": "Team model"}}})
                await draft()
                self.assertEqual(menu(), ["default (Team model · unverified)", "Haiku 5.5 (claude-haiku-5-5)",
                                          "Team model · unverified (claude-private)"])
                self.assertIn("Team model · unverified (claude-private)", drawn())  # the longest, with no row cut off
                await d.press("up", "tab")
                await d.settle()
                self.assertEqual(menu(), ["default", "low", "medium"])
                await d.press("down", "enter")
                await d.settle()
                self.assertEqual({k: created[-1][k] for k in ("model", "effort")},
                                 {"model": "claude-private", "effort": "low"})
            with self.subTest("a long unlisted ID wraps, and the list still shows its mark and every option"):
                long = "claude-sonnet-6-20270115-preview"
                exact = "claude-private-20270115"  # with its mark, as wide as the list at 40 columns with no bar
                write(settings, {**base, "settings": {"models": {"haiku": {}, long: {}, exact: {}},
                                                      "model_names": {long: "Sonnet 6 preview"}}})
                await d.pilot.resize_terminal(40, 30)
                await draft()
                for shown in ("Sonnet 6 preview · unverified", f"({long})", f"{exact} · unverified"):
                    self.assertIn(shown, drawn())
                self.assertLessEqual(d.app.query_one("#draft-menu", OptionList).region.right, d.app.size.width)
                await d.pilot.resize_terminal(130, 30)
            with self.subTest("a stale effort: no list, and the line names the settings file"):
                write(settings, {**base, "settings": {"models": {"haiku": {"efforts": ["missing-effort"]}}}})
                await draft()
                self.assertEqual(menu(), [])
                line = str(d.app.query_one("#selection").render())
                self.assertIn("couldn't read its models", line)
                self.assertIn("harness.json", line)


if __name__ == "__main__":
    unittest.main()


class SetModelSettingsTests(PluginTestCase, unittest.IsolatedAsyncioTestCase):
    async def test_e_offers_the_subset_and_saves_through_core(self):
        """On a real universe with a model subset, e picks a saved alias as its listed ID, lets a person keep or type
        a model and effort outside the subset, makes an agent choose again from it, and saves through core's set-model
        to the record; fragile because the saved spelling, the subset and the record meet across core and the
        dashboard."""
        settings = self.root / "harnesses" / "claude" / "harness.json"
        subset = {"sonnet": {"efforts": ["low", "medium"]}, "haiku": {}}
        write(settings, {**read(settings), "settings": {"models": subset}})
        aliased = self.agent("aliased", model="sonnet", effort="low")
        outside = self.agent("outside", model="claude-opus-5-5", effort="xhigh")
        async with self.dashboard(size=(130, 30)) as d:
            def menu():
                widget = d.app.query_one("#draft-menu", OptionList)
                if not widget.display:
                    return []
                return [str(widget.get_option_at_index(i).prompt) for i in range(widget.option_count)]

            def saved(directory):
                found = read(directory / "properties.json")
                return found.get("model"), found.get("effort")

            async def edit(name):
                d.select(name)
                await d.press("e")
                await d.until(lambda: d.app.draft and not d.app.draft.reading(), "claude's models")
                await d.settle()

            with self.subTest("a saved alias is picked as its listed ID, with its effort"):
                await edit("aliased")
                self.assertEqual(menu(), ["Haiku 5.5 (claude-haiku-5-5)", "Sonnet 5.5 (claude-sonnet-5-5)"])
                picked = (d.app.draft.values["model"], d.app.draft.values["effort"])
                self.assertEqual(picked, ("claude-sonnet-5-5", "low"))
            with self.subTest("Tab to Effort and Enter saves the pick to the record"):
                await d.press("tab", "down", "enter")  # medium
                await d.settle()
                self.assertIsNone(d.app.draft)
                self.assertEqual(saved(aliased), ("claude-sonnet-5-5", "medium"))
            with self.subTest("a person keeps a saved choice outside the subset, or types another, through core"):
                await edit("outside")
                kept = (d.app.draft.values["model"], d.app.draft.values["effort"])
                self.assertEqual(kept, ("claude-opus-5-5", "xhigh"))
                await d.press("enter")
                await d.settle()
                self.assertIn("unchanged", str(d.app.query_one("#status").render()))
                await edit("outside")
                await d.press("tab", *"max", "enter")
                await d.settle()
                self.assertEqual(saved(outside), ("claude-opus-5-5", "max"))
                await edit("aliased")
                await d.press(*"claude-next", "tab", "ctrl+u", *"ultra", "enter")
                await d.settle()
                self.assertIsNone(d.app.draft, str(d.app.query_one("#status").render()))
                self.assertEqual(saved(aliased), ("claude-next", "ultra"))
            with self.subTest("an effort the model doesn't take: core refuses, and what was typed stays"):
                await edit("outside")
                await d.press("tab", "ctrl+u", *"ultra", "enter")
                await d.settle()
                self.assertEqual(d.app.draft.values["effort"], "ultra")
                self.assertEqual(saved(outside), ("claude-opus-5-5", "max"))
                await d.press("escape")
            with self.subTest("for an agent a saved model outside the subset is named, nothing is picked, Enter asks"):
                write(outside / "properties.json", {**read(outside / "properties.json"), "effort": "xhigh"})
                with patch.object(model_choices, "operator_choice", return_value=False):
                    await edit("outside")
                self.assertEqual(d.app.draft.values["model"], "")
                self.assertIn("claude-opus-5-5: not allowed here", str(d.app.query_one("#selection").render()))
                await d.press("enter")
                await d.settle()
                self.assertIsNotNone(d.app.draft)
                self.assertIn("isn't allowed here any more", str(d.app.query_one("#status").render()))
                self.assertEqual(saved(outside), ("claude-opus-5-5", "xhigh"))
            with self.subTest("choosing one saves it; a model with no efforts listed leaves the effort to core"):
                await d.press("down", "enter")  # Haiku: {} lists no efforts of its own here
                await d.settle()
                self.assertIsNone(d.app.draft)
                self.assertEqual(saved(outside)[0], "claude-haiku-5-5")
