"""Single-agent plugin lookups, with and without observing the running agent."""
import contextlib
from pathlib import Path
import sys
import shutil
from unittest import mock
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse.plugins import api, loader
from multiverse.plugins.testing import ClaudeRows, PluginTestCase
from multiverse.runtime import lifecycle
from multiverse.store import read, write
from multiverse.universe import agents, records


class OneAgentListingTest(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.first = self.agent("first")
        self.second = self.agent("second", harness="codex")
        self.third = self.agent("third")

    @contextlib.contextmanager
    def observed(self):
        """Patch observe and usage_snapshot to record which agents they ran for."""
        seen = []
        observe, usage = lifecycle.observe, lifecycle.native.usage_snapshot

        def observing(properties, facts, snapshots=None):
            seen.append(("observe", properties["id"]))
            return observe(properties, facts, snapshots)

        def measuring(scope, properties, facts, **options):
            seen.append(("usage", properties["id"]))
            return usage(scope, properties, facts, **options)
        with mock.patch.object(lifecycle, "observe", observing), \
             mock.patch.object(lifecycle.native, "usage_snapshot", measuring):
            yield seen

    def test_one_agent_lookup_validates_the_name_and_matches_the_listing(self):
        """The one-agent lookup plugins use accepts only a single directory name (no .., / or absolute path), keeps
        the full listing's damage and identity checks, and builds the same row; fragile because it is a second path
        that takes untrusted input to the filesystem, and a break gives plugins the wrong agent while the dashboard's
        listing still works."""
        with self.subTest("the selected agent alone, with the same row"):
            full = {row["id"]: row for row in lifecycle.listing(self.root)}
            with self.observed() as seen:
                [row] = lifecycle.listing(self.root, only=self.second.name)
            self.assertEqual(row, full[self.second.name])
            self.assertEqual(seen, [("observe", self.second.name), ("usage", self.second.name)])
        with self.subTest("api.Universe.agent observes only the agent it returns"):
            self.write_plugin("reader", {"permissions": ["agents.read"]})
            self.enable("reader")
            universe = api.Plugin(loader.load(self.entry("reader"))).universe(self.root)
            with self.observed() as seen:
                self.assertEqual(universe.agent("second").id, self.second.name)
                self.assertEqual(universe.agent(self.third.name[:8]).name, "third")
            self.assertEqual({identity for _, identity in seen}, {self.second.name, self.third.name})
            with self.assertRaisesRegex(api.Error, "No agent named ghost"):
                universe.agent("ghost")
            # A record whose own ID names another agent is never returned as that agent.
            data = (self.first / "properties.json").read_text().replace(self.first.name, self.second.name)
            (self.first / "properties.json").write_text(data)
            with self.assertRaisesRegex(api.Error, "No agent named first here"):
                universe.agent("first")
            self.agent("second")  # a name now shared by two agents
            with self.assertRaisesRegex(api.Error, "Expected one agent matching 'second'"):
                universe.agent("second")
        with self.subTest("only is one directory name"):
            for value in ("", ".", "..", "../x", "a/b", "/abs", "a\\b", 3):
                with self.subTest(value):
                    with self.assertRaisesRegex(ValueError, "Not an agent ID"):
                        lifecycle.listing(self.root, only=value)
        with self.subTest("absent, removed and malformed targets"):
            self.assertEqual(lifecycle.listing(self.root, only="0" * 8 + "-0000-0000-0000-" + "0" * 12), [])
            shutil.rmtree(self.third)
            self.assertEqual(lifecycle.listing(self.root, only=self.third.name), [])
            (self.first / "properties.json").write_text("{not json")
            full = {row["id"]: row for row in lifecycle.listing(self.root)}
            self.assertEqual(lifecycle.listing(self.root, only=self.first.name), [full[self.first.name]])
            self.assertEqual(full[self.first.name]["live"], "unknown")  # today's error row
        with self.subTest("missing properties in an existing folder is damaged, not removed"):
            fourth = self.agent("fourth")
            (fourth / "properties.json").unlink()
            [row] = lifecycle.listing(self.root, only=fourth.name)
            self.assertEqual(row["id"], fourth.name)
            self.assertIn("properties.json", row["damaged"]["file"])
            self.assertIn("No such file", row["damaged"]["reason"])
            self.assertIn(row, lifecycle.listing(self.root))


class AgentByIdTest(PluginTestCase):
    def reader(self, permissions=("agents.read", "transcripts.read")):
        self.write_plugin("reader", {"permissions": list(permissions)})
        self.enable("reader")
        return api.Plugin(self.loaded("reader")).universe(self.root)

    def test_exact_lookup_reads_only_the_agents_records_and_returns_a_usable_agent(self):
        """A listing or peer lookup here would quietly bring back per-event terminal and transcript work."""
        universe = self.reader()
        directory = self.agent("worker", task="Check the tests", runtime={"status": "waiting"},
                               active_now=False, delivery_problem="stale listing data")
        self.agent("peer")
        rows = ClaudeRows()
        rows.prompt("Check the tests")
        self.transcript(directory, rows.rows)
        with mock.patch.object(lifecycle, "listing", side_effect=AssertionError("listing used")), \
                mock.patch.object(agents, "record_paths", side_effect=AssertionError("peer lookup used")), \
                mock.patch.object(records, "properties", wraps=records.properties) as properties, \
                mock.patch.object(records, "runtime", wraps=records.runtime) as runtime:
            agent = universe.agent_by_id(directory.name)
            properties.assert_called_once_with(directory / "properties.json")
            runtime.assert_called_once_with(directory / "runtime.json", required=False)
        self.assertIsInstance(agent, api.Agent)
        self.assertEqual((agent.id, agent.directory, agent.universe), (directory.name, directory, universe))
        self.assertEqual((agent.name, agent.harness, agent.task, agent.status, agent.live),
                         ("worker", "claude", "Check the tests", "waiting", None))
        self.assertIsNone(agent.record.get("active_now"))
        self.assertIsNone(agent.record.get("delivery_problem"))
        self.assertEqual([row.preview for row in agent.transcript_turns().turns], ["Check the tests"])
        self.fake_prompts([api.WaitingPrompt(id="permit", kind="permission", summary="Proceed?",
                                           choices=(api.PromptChoice(id="allow", label="Allow once"),))])
        self.assertEqual([prompt.id for prompt in agent.waiting_prompts().prompts], ["permit"])
        with mock.patch.object(lifecycle, "listing", wraps=lifecycle.listing) as listing:
            self.assertEqual(agent.reload().id, agent.id)
        listing.assert_called_once_with(self.root, only=agent.id)

    def test_exact_lookup_refuses_bad_ids_and_never_follows_a_different_agents_record(self):
        """The direct ID path must keep the universe and record identity checks when there is no list row."""
        universe = self.reader()
        root_agent = self.agent("root-worker", harness="codex", task=None)
        child = self.subverse("nested")
        self.enable("reader", root=child)
        child_agent = self.agent("nested-worker", root=child)
        sibling = self.agent(root_agent.name)  # a legacy name identical to another agent's ID
        with self.assertRaisesRegex(api.Error, "No agent with ID .* here"):
            universe.agent_by_id(child_agent.name)
        event = api.Event(type="agent.status", seq=1, at="", universe=universe.subverses()[0],
                          agent={"id": child_agent.name, "name": "nested-worker"})
        self.assertEqual(event.universe.agent_by_id(event.agent["id"]).directory, child_agent)
        for invalid in ("root-worker", root_agent.name[:8], root_agent.name.replace("-", ""),
                        "../" + root_agent.name, None):
            with self.subTest(id=invalid):
                with self.assertRaisesRegex(api.Error, "full canonical UUID"):
                    universe.agent_by_id(invalid)
        (root_agent / "runtime.json").unlink()
        saved = universe.agent_by_id(root_agent.name)
        self.assertEqual((saved.name, saved.harness, saved.task, saved.status),
                         ("root-worker", "codex", "", "unknown"))
        (root_agent / "runtime.json").write_text("{partial")
        with self.assertRaisesRegex(api.Error, "runtime.json"):
            universe.agent_by_id(root_agent.name)
        path = root_agent / "properties.json"
        write(path, {**read(path), "id": sibling.name})
        with self.assertRaisesRegex(api.Error, "properties.json: does not identify agent"):
            universe.agent_by_id(root_agent.name)
        link = root_agent.with_name(child_agent.name)
        link.symlink_to(child_agent, target_is_directory=True)
        with self.assertRaisesRegex(api.Error, "No agent with ID .* here"):
            universe.agent_by_id(child_agent.name)

    def test_exact_lookup_checks_permission_and_access_before_reading_records(self):
        """A direct agent lookup must keep both plugin access gates."""
        universe = self.reader(permissions=("transcripts.read",))
        with mock.patch.object(agents, "saved_by_id") as lookup:
            with self.assertRaisesRegex(api.Error, "did not ask for permission 'agents.read'"):
                universe.agent_by_id(str(uuid4()))
            lookup.assert_not_called()
        self.write_plugin("agent-reader", {"permissions": ["agents.read"]})
        self.enable("agent-reader")
        off = api.Plugin(self.loaded("agent-reader")).universe(self.root)
        self.enable("agent-reader", False)
        with mock.patch.object(agents, "saved_by_id") as lookup:
            with self.assertRaisesRegex(api.AccessDenied, "reading an agent by ID needs observe"):
                off.agent_by_id(str(uuid4()))
            lookup.assert_not_called()
