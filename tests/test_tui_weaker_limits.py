"""The dashboard asks before it starts an agent whose required plugin's limits something the person set weakens."""
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from textual.widgets import OptionList, Static
from multiverse.display import weakened_limit_lines
from multiverse.errors import WeakenedLimits
from multiverse.plugins.testing import PluginTestCase
from multiverse.runtime import lifecycle
from multiverse.ui.screens import ChoiceScreen

WRITE = {"plugin": "guard", "what": "Extra write access [bold]to /srv[/bold].", "by": "project/settings.json",
         "keep": "Remove the added write entry."}
MODE = {"plugin": "guard", "what": "Permission prompts are skipped.", "by": "--dangerously-skip-permissions",
        "keep": "Remove the flag."}


class WeakerLimitsTests(PluginTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.limits, self.started, self.asked = [WRITE], [], []
        self.enterContext(mock.patch.object(lifecycle, "start", self.start))

    def start(self, root, name=None, task=None, *args, resume=None, ask_weaker_limits=False,
              weaker_limits_confirmation=None, **options):
        """Core's start: it raises until it's given the answer for exactly the limits there are now."""
        self.asked.append(ask_weaker_limits)
        answer = "|".join(row["what"] for row in self.limits)
        if ask_weaker_limits and self.limits and weaker_limits_confirmation != answer:
            raise WeakenedLimits(weakened_limit_lines(self.limits), answer)
        self.started.append(resume or name)
        return {"id": resume or name, "name": name or resume, "universe": str(root)}

    def question(self, d):
        """(title, text, choices, the highlighted choice) of the question in front."""
        choices = d.screen.query_one("#choices", OptionList)
        return (str(d.screen.query_one("#dialog-title").render()),
                str(d.screen.query_one("#dialog-description").render()),
                [str(choices.get_option_at_index(i).prompt) for i in range(choices.option_count)], choices.highlighted)

    async def asks(self, d):
        await d.until(lambda: isinstance(d.screen, ChoiceScreen) and d.screen.query("#choices"), "the question")

    async def answered(self, d):
        await d.until(lambda: len(d.app.screen_stack) == 1 and not d.app.operating, "the dashboard again")
        await d.settle()

    async def test_a_start_with_weaker_limits_is_asked_first(self):
        """n and r ask before a start that weakens a required plugin's limits, Cancel comes first and starts nothing,
        a yes covers only the limits it was shown, and a new agent's row keeps what was typed; kept because a skipped
        or reused yes starts an agent past limits the person chose, and nothing else in the dashboard would show it."""
        self.agent("sleeper", live="dormant")
        for size in ((120, 36), (60, 20)):
            for keys, name in ((("n", *"queen"), "queen"), (("r",), "sleeper")):
                async with self.dashboard(size=size) as d:
                    self.limits, self.started[:] = [WRITE], []
                    d.select("sleeper")
                    await d.press(*keys)
                    if name == "queen":
                        await d.until(lambda: d.app.draft and not d.app.draft.reading(), "the new agent's row")
                        await d.press("enter")
                    for answer in ("escape", "enter"):
                        with self.subTest(size=size, name=name, answer=answer):
                            await self.asks(d)
                            title, text, choices, highlighted = self.question(d)
                            self.assertEqual(title, f"Start {name} with weaker limits?")
                            for part in ("Plugin guard", "[bold]to /srv[/bold]", "project/settings.json",
                                         "Remove the added write entry."):  # a harness's words are never markup
                                self.assertIn(part, text)
                            self.assertEqual((choices, highlighted), (["Cancel", "Start anyway"], 0))
                            strips = d.app.screen._compositor.render_strips()
                            self.assertIn("Start anyway", " ".join(strip.text for strip in strips))
                            await d.press(answer)
                            await self.answered(d)
                            self.assertEqual(self.started, [])
                            self.assertIn(f"{name} wasn't started", d.status)
                            if name == "queen":
                                self.assertEqual(d.app.draft.values["name"], "queen")
                                await d.press("enter")  # the row is still there: Enter asks again
                            else:
                                await d.press("r")
                    with self.subTest(size=size, name=name, then="a yes, after the limits changed"):
                        await self.asks(d)
                        self.limits = [WRITE, MODE]
                        await d.press("down", "enter")
                        await d.until(lambda: "Permission prompts" in self.question(d)[1], "the new limits")
                        self.assertIn("2 limits would be weaker:", self.question(d)[1])
                        self.assertEqual((self.started, self.question(d)[3]), ([], 0))
                        await d.press("down", "enter")
                        await self.answered(d)
                        self.assertEqual(len(self.started), 1)
                        self.assertIsNone(d.app.draft)
        self.assertTrue(all(self.asked))

    async def test_a_long_question_shows_its_title_count_and_choices_in_a_small_terminal(self):
        """At 40x30 and 60x20 a long agent name doesn't cut the title, and many limits leave their count and both
        choices in view; kept because a cut question can be answered without showing what it's about."""
        name = "an-agent-with-a-name-as-long-as-names-get"
        self.agent(name, live="dormant")
        self.limits = [{**MODE, "plugin": f"guard{n}", "what": "Allows more than this plugin does. " * 3}
                       for n in range(8)]
        for size in ((40, 30), (60, 20)):
            with self.subTest(size=size):
                async with self.dashboard(size=size) as d:
                    d.select(name)
                    await d.press("r")
                    await self.asks(d)
                    await d.settle()
                    area = d.screen.query_one("#dialog").region
                    strips = d.app.screen._compositor.render_strips()[area.y:area.bottom]
                    texts = [strip.crop(area.x, area.right).text.strip(" │") for strip in strips]
                    shown = " ".join(" ".join(texts).split())
                    for part in ("with weaker limits?", "8 limits would be weaker:", "Cancel", "Start anyway"):
                        self.assertIn(part, shown)

    async def test_an_agents_weaker_limits_show_in_p_and_v(self):
        """The inspector and the details show the weaker limits a running launch was started with, and skip damaged
        ones; kept because an agent's or a message's start only warns, and this is where a person sees it."""
        native = {"policy": "auto", "mode": "bridge", "fallback_reason": None}
        self.agent("loose", runtime={"native_mode": native, "weakened_limits": [WRITE, MODE]})
        self.agent("damaged", runtime={"native_mode": native, "weakened_limits": ["x", {"plugin": "guard"}, None]})
        self.agent("tight", runtime={"native_mode": native})
        async with self.dashboard(size=(60, 24)) as d:
            for name, shown in (("loose", True), ("damaged", False), ("tight", False)):
                with self.subTest(name=name):
                    d.select(name)
                    if d.app.inspector.row is None:
                        await d.press("p")
                    await d.until(lambda: name in str(d.app.query_one("#inspect-name", Static).render()), name)
                    await d.settle()
                    state = " ".join(str(d.app.query_one("#inspect-state", Static).render()).split())
                    self.assertEqual("Plugin guard has weaker limits." in state, shown, state)
                    await d.press("v")
                    text = " ".join(" ".join(str(widget.render()) for widget in d.screen.query(Static)).split())
                    self.assertEqual("WEAKER LIMITS" in text, shown)
                    for part in ("[bold]to /srv[/bold]", "Remove the flag.") if shown else ():
                        self.assertIn(part, text)
                    await d.close_screen()


if __name__ == "__main__":
    unittest.main()
