import unittest

from multiverse.plugins.testing import PluginTestCase
from multiverse.store import read, write
from multiverse.ui import tree
from multiverse.ui.views import view
from multiverse.universe import templates

NAME = {"name": "x"}


class SortTests(PluginTestCase, unittest.IsolatedAsyncioTestCase):
    def test_agents_sort_by_each_field_in_turn_then_by_id(self):
        """Every field's order, its reverse, the next field on a tie and the ID last; fragile because a tie that fell
        to the listing's order, or a missing value that a minus sign moved to the top, looks right on most lists."""
        def at(minute, **row):
            return {"status_changed_at": f"2026-12-14T10:{minute:02}:00+00:00", **row}

        # Rows in their expected order; each is given an ID that sorts the other way unless the case names one.
        cases = (
            ("letter case doesn't count", ["name"], [{"name": "alpha"}, {"name": "Beta"}, {"name": "gamma"}]),
            ("a minus sign reverses", ["-name"], [{"name": "gamma"}, {"name": "Beta"}, {"name": "alpha"}]),
            ("status", ["status"], [{**NAME, "status": s} for s in ("waiting", "working", "idle", "disconnected", "unknown", "-")]),
            ("status reversed", ["-status"], [{**NAME, "status": s} for s in ("-", "idle", "working", "waiting")]),
            ("phase", ["phase"], [{**NAME, "phase": p} for p in ("blocked", "working", "starting", "done", "retired")]),
            ("a phase with no place stays last when reversed", ["-phase"],
             [{**NAME, "phase": p} for p in ("done", "starting", "working", "blocked", "retired")]),
            ("last activity: working now, then the latest change, then not known", ["last_activity"],
             [at(1, active_now=True), at(9), at(5), {"status_changed_at": None}]),
            ("last activity reversed", ["-last_activity"], [at(5), at(9), at(1, active_now=True), {}]),
            ("creation time: the newest first, a damaged one last", ["created_at"],
             [{"created_at": "2026-12-14T10:00:00.5+00:00"}, {"created_at": "2026-12-14T10:00:00+00:00"},
              {"created_at": "2026-12-01T10:00:00+00:00"}, {"created_at": 7}]),
            ("creation time reversed, the order without a setting", ["-created_at"],
             [{"created_at": "2026-12-01T10:00:00+00:00"}, {"created_at": "2026-12-14T10:00:00+00:00"}, {}]),
            ("the next field breaks a tie", ["status", "-name"],
             [{"name": "a", "status": "waiting"}, {"name": "c", "status": "idle"}, {"name": "b", "status": "idle"}]),
            ("the ID breaks the last one, also under a reversed field", ["-status"],
             [{**NAME, "id": "1", "status": "idle"}, {**NAME, "id": "2", "status": "idle"}]),
        )
        for what, sort, rows in cases:
            with self.subTest(what):
                rows = [{"id": str(9 - index), **row} for index, row in enumerate(rows)]
                self.assertEqual(tree.ordered(rows[::-1], sort), rows)

    def test_a_views_sort_is_a_field_or_a_list_and_a_mistake_says_so(self):
        """`sort` takes a field or a list. Without it, or with a mistake, the oldest agent comes first, and a mistake
        shows a view error; the bundled templates set the name. Fragile because a misspelled field that was only
        ignored would leave the person wondering why nothing changed."""
        file = self.root / "views" / "default.json"
        for value, expected in (("-status", ["-status"]), (["status", "-name"], ["status", "-name"]), (None, ["-created_at"])):
            with self.subTest(value=value):
                write(file, {} if value is None else {"sort": value})
                self.assertEqual((view(self.root)["sort"], view(self.root)["widgets"]), (expected, []))
        for value in ("activity", "--name", [], ["status", "size"], ["status", 3], {"by": "name"}, False):
            with self.subTest("a mistake", value=value):
                write(file, {"sort": value})
                self.assertEqual(view(self.root)["sort"], ["-created_at"])
                self.assertIn("last_activity", str(view(self.root)["widgets"]))
        file.write_text("{")
        self.assertEqual(view(self.root)["sort"], ["-created_at"])
        for template in ("base", "Silicon23"):
            with self.subTest("a new universe", template=template):
                made = templates.create(self.work / template, template, template, self.work)
                self.assertEqual((view(made)["sort"], view(made)["widgets"]), (["name"], []))

    async def test_each_universe_sorts_its_own_agents_and_the_selection_follows_its_agent(self):
        """The dashboard sorts each universe's agents by that universe's own view, and a refresh that moves the
        selected agent keeps it selected; fragile because the subverse's order would silently follow the parent's,
        and Enter or K would act on whichever agent took the selected row."""
        other = self.subverse("other")

        def named(root, *names):  # against the order of their folders, which is what the list showed before
            made = sorted(self.agent("x", root=root) for _ in names)
            for folder, (name, phase) in zip(made, reversed(names)):
                write(folder / "properties.json", {**read(folder / "properties.json"), "name": name, "phase": phase})
            return {name: folder for folder, (name, _) in zip(made, reversed(names))}

        named(self.root, ("a1", "done"), ("A2", "working"), ("a3", "blocked"))
        folders = named(other, ("b3", "blocked"), ("b1", "working"), ("b2", "working"), ("b0", "done"))
        write(self.root / "views" / "default.json", {"sort": "name"})
        write(other / "views" / "default.json", {"sort": ["phase", "name"]})
        async with self.dashboard(size=(140, 40)) as d:
            names = lambda: [name for row in d.table()[1] if (name := row[0].split()[-1])[:1] in "abA" and len(name) == 2]
            await d.until(lambda: len(names()) == 7, "the agents")
            self.assertEqual(names(), ["a1", "A2", "a3", "b3", "b1", "b2", "b0"])
            d.select("b2")
            await d.settle()
            properties = folders["b2"] / "properties.json"
            write(properties, {**read(properties), "phase": "done"})
            await d.refresh()
            await d.until(lambda: names()[-2:] == ["b0", "b2"], "b2 moved to the end")
            self.assertEqual(d.app.selected["name"], "b2")
            self.assertIn("b2", str(d.app.query_one("#agents").get_row_at(d.app.query_one("#agents").cursor_row)[0]))
            write(other / "views" / "default.json", {"sort": "-name"})
            await d.refresh()
            await d.until(lambda: names() == ["a1", "A2", "a3", "b3", "b2", "b1", "b0"], "the new order, while open")
