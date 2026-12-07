import contextlib
import io
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from textual.widgets import Static

from multiverse import cli
from multiverse.plugins.testing import PluginTestCase
from multiverse.store import read, write
from multiverse.ui import theme
from multiverse.ui.screens import Details


class RetiredAgentsTests(PluginTestCase, unittest.IsolatedAsyncioTestCase):
    async def test_retired_agents_are_hidden_until_asked_for_and_name_their_successor(self):
        """mv2 list and the dashboard leave retired agents out until --retired or H, say how many they left out, and
        name the successor by its current name; fragile because a retired agent shown by default, or one hidden
        with no count, misleads the person about who is still working, and the footer must never reach --json or a
        single column that scripts read."""
        old, new, plain = self.agent("old"), self.agent("new"), self.agent("plain")
        retired_at = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        new_id = read(new / "properties.json")["id"]
        write(old / "properties.json", {**read(old / "properties.json"), "retired": {"at": retired_at},
                                        "successor": {"id": new_id, "name": "fresh"}})
        write(new / "properties.json", {**read(new / "properties.json"),
                                        "renamed_from": [{"name": "fresh", "at": retired_at}]})

        def listed(*options):
            out = io.StringIO()
            with mock.patch.object(sys, "argv", ["mv2", "-u", str(self.root), "list", *options]), \
                    contextlib.redirect_stdout(out):
                cli.main()
            return out.getvalue()

        footer = "1 retired agent not shown (--retired shows them)"
        with self.subTest("mv2 list leaves it out and says so on its last line"):
            text = listed()
            self.assertNotIn("old", text.split())
            self.assertEqual(text.strip().splitlines()[-1], footer)
        with self.subTest("--retired lists it, phase retired, with no footer"):
            text = listed("--retired", "--columns", "name,phase")
            self.assertIn(("old", "retired"), [tuple(line.split()) for line in text.splitlines()])
            self.assertNotIn("not shown", text)
        for options in (("--json",), ("--columns", "name"), ("--json", "--columns", "name")):
            with self.subTest("a script's output holds no footer", options=options):
                text = listed(*options)
                self.assertNotIn("not shown", text)
                self.assertNotIn("old", [row["name"] for row in json.loads(text)] if "--json" in options else text.split())
        with self.subTest("--json --retired keeps its record"):
            rows = json.loads(listed("--json", "--retired"))
            self.assertEqual(next(row for row in rows if row["name"] == "old")["retired"], {"at": retired_at})
        with self.subTest("--json --columns with the retirement fields, as the typeahead reads them"):
            rows = {row["name"]: row for row in json.loads(
                listed("--json", "--retired", "--columns", "name,id,retired,successor,succeeds"))}
            old_id = read(old / "properties.json")["id"]
            self.assertEqual(rows["old"], {"name": "old", "id": old_id, "retired": {"at": retired_at},
                                           "successor": {"id": new_id, "name": "new"}, "succeeds": []})
            self.assertEqual(rows["new"]["succeeds"], [{"id": old_id, "name": "old"}])

        async with self.dashboard(size=(140, 40)) as d:
            totals = lambda: str(d.app.query_one("#totals", Static).render())
            names = lambda: [row[0].split()[-1] for row in d.table()[1]]
            with self.subTest("hidden each time the dashboard opens, with a count in the header"):
                await d.until(lambda: "plain" in names(), "the agents")
                self.assertNotIn("old", names())
                self.assertIn("1 retired hidden", totals())
                d.app.query_one("#filter").value = "old"  # a search doesn't find it either
                await d.settle()
                self.assertNotIn("old", names())
                d.app.query_one("#filter").value = ""
            with self.subTest("H shows it, dimmed, phase retired"):
                await d.press("H")
                await d.until(lambda: "old" in names(), "the retired agent")
                self.assertIn("1 retired", totals())
                self.assertNotIn("hidden", totals())
                row = next(row for row in d.table()[1] if row[0].split()[-1] == "old")
                self.assertIn("retired", row)
                cell = d.app.query_one("#agents").get_row(
                    next(key for key, found in d.app.visible_rows.items() if found.get("name") == "old"))[0]
                self.assertIn(theme.OVERLAY1.lower(), str(cell.style).lower())
            with self.subTest("the inspector names the successor by its current name, and the successor whose it is"):
                d.select("old")
                await d.press("p")
                state = d.app.query_one("#inspect-state", Static)
                await d.until(lambda: "Retired 5m ago. Its work has been handed over to new." in str(state.render()),
                              "the retirement line")
                d.select("new")
                await d.until(lambda: "Successor of old." in str(state.render()), "the successor's line")
                await d.press("p")
            with self.subTest("v lists the retirement, the predecessor and the former names"):
                for name, parts in (("old", ("RETIRED", f"Since {retired_at}. Its work has been handed over to new.")),
                                    ("new", ("SUCCESSOR OF\nold", "FORMER NAMES\nfresh"))):
                    d.select(name)
                    await d.press("v")
                    await d.until(lambda: isinstance(d.app.screen, Details), "the details")
                    shown = str(d.app.screen.query_one("#full-details Static", Static).render())
                    for part in parts:
                        self.assertIn(part, shown)
                    await d.press("escape")
                    await d.until(lambda: not isinstance(d.app.screen, Details), "the list again")
            with self.subTest("H again hides it"):
                await d.press("H")
                await d.until(lambda: "old" not in names(), "the retired agent hidden")
                self.assertIn("1 retired hidden", totals())
            with self.subTest("a narrow header drops the total before the retired count"):
                masthead = lambda: d.app.screen._compositor.render_strips()[0].text
                await d.pilot.resize_terminal(28, 40)  # '3 agents · 1 retired hidden' would be cut
                await d.until(lambda: masthead().rstrip().endswith("1 retired hidden"), "hidden, in full")
                await d.press("H")
                await d.until(lambda: masthead().rstrip().endswith("3 agents · 1 retired"), "shown, in full")
                await d.press("H")
                await d.pilot.resize_terminal(40, 40)  # a note after the counts keeps its room
                with mock.patch.object(d.app.plugin_service, "error_count", return_value=1):
                    d.app.show_totals()
                    await d.until(lambda: masthead().rstrip().endswith("1 retired hidden · 1 plugin error"),
                                  "the counts and the note, in full")
                await d.pilot.resize_terminal(140, 40)
        async with self.dashboard(size=(140, 40)) as d:
            with self.subTest("not remembered: a new dashboard hides it again"):
                await d.until(lambda: "plain" in [row[0].split()[-1] for row in d.table()[1]], "the agents")
                self.assertNotIn("old", [row[0].split()[-1] for row in d.table()[1]])


if __name__ == "__main__":
    unittest.main()
