"""The harness side of plugins: what launch plans may contribute, usage adjustments and version bounds."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
import unittest
from unittest import mock
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse import harnesses
from multiverse.harnesses.base import PARENT_AGY, PARENT_CLAUDE
from multiverse.harnesses.types import LaunchContext, LaunchRefused, NativeResult
from multiverse.plugins import api, harness, loader, manifest, requirements
from multiverse.plugins.testing import PluginTestCase
from multiverse.runtime import native
from multiverse.store import read

GUARD = """
from multiverse.plugins import api

def register(mv):
    @mv.launch.contribute("claude")
    def claude(info):
        return api.Contribution(environment={"GUARD_ON": "1"},
                                claude_settings={"hooks": {"PreCompact": [{"hooks": [{"type": "command", "command": "guard"}]}]}})
"""


class LaunchPlanTest(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.write_plugin("guard", {
            "module": "plugin", "extends": ["launch", "statusline"], "permissions": ["harness.claude", "harness.pi"],
            "harnesses": {"claude": [{"dir": "claude", "min_version": "2.1.290"}], "pi": [{"extension": "pi/x.ts"}]},
            "statusline": {"trees": {"claude": True, "tmux": False}}}, {"plugin.py": GUARD})
        self.enable("guard")

    def test_an_item_named_focus_is_not_shown_and_the_plugin_stays_valid(self):
        """A plugin's status-line item named focus, a name core took after API 1.8, is left out and doctor says why,
        while the plugin stays valid; a break turns a 1.x plugin that loaded before into an invalid one, with no
        commands, screens or launch additions."""
        self.write_plugin("moods", {"extends": ["statusline"],
                                    "statusline": {"focus": {"claude": True, "tmux": True}, "mood": {}}})
        self.enable("moods")
        found = {entry.name: entry for entry in loader.entries(self.root)}
        self.assertTrue(found["moods"].usable, found["moods"].problem)
        names = [item["name"] for item in harness.declared_items(self.root, loader.active(self.root))]
        self.assertIn("mood", names)
        self.assertNotIn("focus", names)
        self.assertIn("moods's status-line item 'focus' is not shown: mv2 draws that item itself now; rename it",
                      harness.item_conflicts(self.root))

    def info(self, **changes):
        values = dict(universe=self.root, agent_id="a", agent_name="worker", mode="spawn", family="claude",
                      harness="claude", version=(2, 1, 296), bridge=True)
        values.update(changes)
        return harness.LaunchInfo(**values)

    def spawn_pi(self):
        """A Pi launch of a new agent here, as the Pi adapter builds it."""
        agent_dir = self.root / "state" / "agents" / str(uuid4())
        agent_dir.mkdir(parents=True)
        values = {"name": "worker", "agent_id": agent_dir.name, "session_id": "", "bootstrap": "b",
                  "bootstrap_json": '"b"', "task": "--literal task", "agent_dir": str(agent_dir),
                  "harness_dir": str(self.root / "harnesses" / "pi"), "session_file": str(agent_dir / "session.jsonl"),
                  "bootstrap_file": "/launch/bootstrap.md", "task_file": "/launch/task.md", "workspace": str(self.work),
                  "model": "", "control_socket": "/tmp/owned/rpc.sock"}
        return harnesses.load(self.root, "pi").spawn(LaunchContext("spawn", values, resume_prompt="--hello"))

    def test_a_plugin_item_the_template_does_not_name_shows_by_its_default(self):
        """The base template's statusline.json names only core items, so a plugin's status item shows on the Claude
        line by its manifest's default wherever the plugin takes part (the mod shows an item the file doesn't name):
        a core template naming one would keep a plugin's item on, or off, after the plugin changed or went, unnoticed."""
        import multiverse
        template = json.loads((Path(multiverse.__file__).parent / "templates" / "base" / "statusline.json").read_text())
        self.assertLessEqual(set(template["items"]) | set(template["tmux"]["items"]),
                             manifest.CORE_ITEMS | manifest.LATER_CORE_ITEMS)
        self.write_plugin("noted", {"module": "plugin", "extends": ["statusline"],
                                    "statusline": {"noted": {"claude": True, "tmux": False}}},
                          {"plugin.py": "def register(mv): pass\n"})
        self.enable("noted")
        self.assertIn({"name": "noted", "plugin": "noted", "claude": True, "tmux": False},
                      harness.launch_plan(self.info()).status_items)

    def test_a_plugin_may_set_only_its_own_mv2_variables(self):
        """No plugin can set an identity or home variable (MV2_AGENT_ID, MV2_IDENTITY_MODE, CODEX_HOME,
        CLAUDE_CONFIG_DIR, HOME, PATH) or replace the adapter's or another plugin's environment and settings, and its
        hooks are appended to mv2's; a break goes unnoticed because launches start with a wrong identity or without
        mv2's hooks (1e1d810)."""
        with self.subTest("the variables a plugin may set"):
            self.assertTrue(harness.may_set("compaction", "MV2_COMPACTION"))
            self.assertTrue(harness.may_set("cost-item", "MV2_COST_ITEM_FORMAT"))
            self.assertTrue(harness.may_set("compaction", "CLAUDE_CODE_SOMETHING"))
            for plugin, key in (("compaction", "MV2_COMPACTIONS"), ("compaction", "MV2_AGENT_ID"),
                                ("agent", "MV2_AGENT_ID"), ("plugins", "MV2_PLUGINS"), ("x", "BAD-NAME"), ("x", ""),
                                ("x", "HOME"), ("x", "PATH"), ("x", "CODEX_HOME"), ("x", "CODEX_SQLITE_HOME"),
                                ("x", "CLAUDE_CONFIG_DIR"), ("source", "MV2_SOURCE"), ("run", "MV2_RUN_DIR"),
                                ("x", "ANTIGRAVITY_GEMINI_DIR"),
                                *(("x", key) for key in PARENT_AGY),
                                # mv2's own switches, even in a plugin's own namespace, and what mv2 removes because
                                # it belongs to the session that started it.
                                ("effects", "MV2_EFFECTS"), ("secret", "MV2_SECRET_STORE"), ("first", "MV2_FIRST_TASK"),
                                *(("x", key) for key in PARENT_CLAUDE),
                                # The adapter's declared shared-agent authority: never a plugin's, even one named so.
                                ("identity", "MV2_IDENTITY_MODE"), ("x", "MV2_IDENTITY_MODE")):
                with self.subTest(plugin=plugin, key=key):
                    self.assertFalse(harness.may_set(plugin, key))
        with self.subTest("hooks are appended to mv2's"):
            plan = harness.launch_plan(self.info(), base_settings={"hooks": {"PreCompact": [0]}})
            self.assertEqual([item if item == 0 else "guard" for item in plan.claude_settings["hooks"]["PreCompact"]],
                             [0, "guard"])
        with self.subTest("the adapter's own settings and environment never change"):
            plan = harness.launch_plan(self.info(), base_settings={"crossSessionInbound": "accept",
                                                                   "hooks": {"Stop": [0]}},
                                       base_environment={"GUARD_ON": "0"})
            self.assertEqual(plan.environment, {"GUARD_ON": "0"})
            self.assertEqual(plan.claude_settings, {"crossSessionInbound": "accept", "hooks": {"Stop": [0]}})
            self.assertEqual(plan.plugins["guard"]["reason"], "the harness already sets GUARD_ON")
            plain = harness.launch_plan(self.info(bridge=False))
            self.assertEqual(plain.plugins["guard"]["state"], "skipped")
            self.assertEqual(harness.status_items(self.root), {"plugins": {}, "status_items": [
                {"name": "trees", "plugin": "guard", "claude": True, "tmux": False}]})
        with self.subTest("another plugin's variable and core variables leave the plugin out"):
            self.write_plugin("rival", {"module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"]}, {
                "plugin.py": "from multiverse.plugins import api\n"
                             "def register(mv): mv.launch.contribute('claude', lambda info: api.Contribution("
                             "environment={'GUARD_ON': '2'}))\n"})
            self.write_plugin("thief", {"module": "plugin", "extends": ["launch"]}, {
                "plugin.py": "from multiverse.plugins import api\n"
                             "def register(mv): mv.launch.contribute('claude', lambda info: api.Contribution("
                             "environment={'MV2_AGENT_ID': 'someone'}))\n"})
            for name in ("rival", "thief"):
                self.enable(name)
            plan = harness.launch_plan(self.info())
            self.assertEqual((plan.environment, plan.claude_settings, plan.claude_plugin_dirs), ({}, {}, []))
            # A plugin left out is a problem of the launch too, where the inspector shows it.
            self.assertEqual(sorted(problem.split(":")[0] for problem in plan.problems),
                             ["plugin guard was left out", "plugin rival was left out", "plugin thief was left out"])
            self.assertEqual(plan.plugins["rival"]["reason"],
                             "it and guard set GUARD_ON differently, so both were left out")
            self.assertEqual(plan.plugins["thief"]["reason"], "it may not set the environment variable 'MV2_AGENT_ID'")

    def test_malformed_contributions_leave_only_that_plugin_out(self):
        """In one launch plan a plugin whose import fails, whose contributor raises, whose fields are malformed or
        whose settings its own check refuses loses only itself, saying why, and one that failed to load is tried again
        once its files change; a break goes unnoticed because tests use healthy plugins, and it blocks every launch
        or launches a plugin with settings it refuses."""
        with self.subTest("a contributor that raises or returns malformed fields"):
            cases = {"noenv": "environment=None", "badsettings": "claude_settings=[]",
                     "object": "claude_settings={'x': object()}", "blank": "problem='  '", "number": "mode=3"}
            for name, fields in cases.items():
                self.write_plugin(name, {"module": "plugin", "extends": ["launch"]}, {
                    "plugin.py": "from multiverse.plugins import api\n"
                                 f"def register(mv): mv.launch.contribute('claude', lambda info: "
                                 f"api.Contribution({fields}))\n"})
                self.enable(name)
            self.write_plugin("slowpoke", {"module": "plugin", "extends": ["launch"]}, {
                "plugin.py": "def register(mv): mv.launch.contribute('claude', lambda info: 1 / 0)\n"})
            self.enable("slowpoke")
            plan = harness.launch_plan(self.info())
            self.assertEqual(plan.environment, {"GUARD_ON": "1"})
            self.assertEqual({name: plan.plugins[name]["state"] for name in (*cases, "slowpoke")},
                             {name: "skipped" for name in (*cases, "slowpoke")})
            self.assertIn("environment must be a dict", plan.plugins["noenv"]["reason"])
            self.assertIn("claude_settings must be JSON", plan.plugins["object"]["reason"])
            self.assertIn("ZeroDivisionError", plan.plugins["slowpoke"]["reason"])
            self.assertIn("plugin slowpoke was left out", [problem.split(":")[0] for problem in plan.problems])
        with self.subTest("an import that fails is said, and tried again once its files change"):
            directory = self.write_plugin("brittle", {
                "module": "plugin", "extends": ["launch", "statusline"], "permissions": ["harness.claude"],
                "harnesses": {"claude": [{"dir": "claude"}]}, "statusline": {"brittle": {"claude": True}}},
                {"plugin.py": "raise SystemExit(2)\n"})
            self.enable("brittle")
            plan = harness.launch_plan(self.info())
            self.assertEqual(plan.plugins["brittle"]["state"], "skipped")
            self.assertIn("plugin brittle was left out: it failed to load: SystemExit: 2", plan.problems)
            self.assertNotIn("brittle", [item["name"] for item in plan.status_items])
            (directory / "plugin.py").write_text("def register(mv): pass\n")  # fixed: no restart needed
            plan = harness.launch_plan(self.info())
            self.assertEqual(plan.plugins["brittle"]["state"], "loaded")
            self.assertIn("brittle", [item["name"] for item in plan.status_items])
        with self.subTest("settings its own check refuses, in a fresh process: left out of Claude launches"):
            self.write_plugin("picky", {
                "module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"],
                "harnesses": {"claude": [{"dir": "claude"}]}, "settings": {"version": 1}}, {"plugin.py": (
                    "def register(mv):\n"
                    "    def check(settings):\n"
                    "        if settings.get('level') not in (None, 1, 2):\n"
                    "            raise ValueError('level must be 1 or 2')\n"
                    "    mv.settings.check(check)\n")})
            self.enable("picky")
            (self.root / "plugin-settings").mkdir(exist_ok=True)
            (self.root / "plugin-settings" / "picky.json").write_text('{"schema": 1, "level": 9}')
            loader.reset()  # its check runs only once its code is loaded, as the launch loads it
            plan = harness.launch_plan(self.info())
            self.assertNotIn(str((self.plugins_dir / "picky" / "claude").resolve()), plan.claude_plugin_dirs)
            self.assertEqual(plan.plugins["picky"]["state"], "skipped")
            self.assertTrue(any(problem.startswith("plugin picky was left out: its settings cannot be used")
                                and "level must be 1 or 2" in problem for problem in plan.problems), plan.problems)
            self.assertEqual(plan.record()["problems"], plan.problems)  # recorded, so inspect can say it

    def test_a_plugins_outcome_is_recorded_as_its_own(self):
        """A contribution's problem and mode reach the launch's plugins record under the plugin's name, in its entry
        and in the launch's lists: the harness's own mode no longer carries them, so a break would make a launch
        that runs without a plugin's guard look normal in mv2 inspect and the inspector."""
        self.write_plugin("warden", {"module": "plugin", "extends": ["launch"]}, {
            "plugin.py": "from multiverse.plugins import api\n"
                         "def register(mv): mv.launch.contribute('claude', lambda info: "
                         "api.Contribution(problem='Launched without the guard: off here', mode='without the guard'))\n"})
        self.enable("warden")
        record = harness.launch_plan(self.info()).record()
        self.assertEqual({key: record["plugins"]["warden"].get(key) for key in ("state", "problem", "mode")},
                         {"state": "loaded", "problem": "Launched without the guard: off here",
                          "mode": "without the guard"})
        self.assertIn("Launched without the guard: off here", record["problems"])
        self.assertEqual(record["modes"], [{"plugin": "warden", "mode": "without the guard"}])

    def test_usage_adjusters_never_change_what_they_were_given(self):
        """Plugin usage adjusters get a copy, adjust only ok results, never change core's measured context (1.13:
        changes to it are dropped, the rest applies), and mutation or exceptions never corrupt measured usage; a
        break goes unnoticed because the Context numbers are just slightly wrong."""
        for name, body in (("amutate", "usage['context']['tokens'] = 999; raise RuntimeError('half done')"),
                           ("bjunk", "return ['not', 'usage']"),
                           ("cset", "return {**usage, 'context': {'tokens': 1, 'estimated': True}, 'note': 'kept'}"),
                           ("dnone", "return None")):
            self.write_plugin(name, {"module": "plugin", "extends": ["usage"]}, {
                "plugin.py": f"def adjust(info, usage):\n    {body}\ndef register(mv): mv.usage.adjust(adjust)\n"})
            self.enable(name)
        self.enable("guard", on=False)
        measured = {"context": {"tokens": 5}}
        adjusted = {"context": {"tokens": 5}, "note": "kept"}  # core's context as measured; the rest applies
        with self.subTest("each adjuster gets a copy, and core's context stays as measured"):
            info = harness.SessionInfo(self.root, "a", "claude", "claude")
            self.assertEqual(harness.adjust_usage(info, measured), adjusted)
            self.assertEqual(measured, {"context": {"tokens": 5}})
            self.assertEqual(harness.adjust_usage(info, {"cost": 2}), {"cost": 2, "note": "kept"})  # none added
            errors = loader.errors()
            self.assertIn("usage: RuntimeError: half done", errors["amutate"])
            self.assertIn("usage: TypeError: a usage adjustment returns the usage record (a dict) or None",
                          errors["bjunk"])
            self.enable("cset", on=False)
            self.assertIs(harness.adjust_usage(info, measured), measured)
            self.enable("cset")
        with self.subTest("only an ok measurement is adjusted, and a plugin failure leaves it as measured"):
            directory = self.agent("worker")
            properties, facts = read(directory / "properties.json"), read(directory / "runtime.json")

            def snapshot(result):
                with mock.patch("multiverse.harnesses.claude.ClaudeAdapter.get_usage", return_value=result):
                    return native.usage_snapshot(self.root, properties, facts, reconciled=True)
            self.assertEqual(snapshot(NativeResult("ok", value=measured))["value"],
                             {**adjusted, "model": None, "effort": None, "observed_at": None})
            for state in ("unavailable", "error"):
                result = NativeResult(state, "not measured", value=measured)
                self.assertEqual(snapshot(result), result.to_dict())
            with mock.patch.object(loader, "active", side_effect=RuntimeError("plugins broke")):
                self.assertEqual(snapshot(NativeResult("ok", value=measured))["value"],
                                 {**measured, "model": None, "effort": None, "observed_at": None})

    def test_version_of_follows_an_executable_replaced_in_place(self):
        """The harness version cache is keyed on the executable's mtime, and Pi's version bounds ask the launched
        executable once and only when a plugin has something for Pi; fragile because Claude and Codex update
        themselves in place, and after an update version-gated plugin parts go to a version that cannot take them."""
        with self.subTest("an executable replaced in place is asked again"):
            tool = self.work / "tools" / "fake-pi"
            tool.parent.mkdir()

            def install(script):
                tool.write_text("#!/bin/sh\n" + script + "\n")
                tool.chmod(0o755)
            install("echo 'pi 0.84.3'")
            self.assertEqual(harness.version_of(str(tool)), (0, 84, 3))
            install("echo 'pi 0.85.0 (new build)'")
            os.utime(tool, ns=(time.time_ns(), time.time_ns() + 10**9))
            self.assertEqual(harness.version_of(str(tool)), (0, 85, 0))
            install("echo 'pi 9.9.9'; exit 3")
            os.utime(tool, ns=(time.time_ns(), time.time_ns() + 2 * 10**9))
            self.assertIsNone(harness.version_of(str(tool)))
            install("echo 'no version here'")
            os.utime(tool, ns=(time.time_ns(), time.time_ns() + 3 * 10**9))
            self.assertIsNone(harness.version_of(str(tool)))
            self.assertIsNone(harness.version_of(str(self.work / "missing")))
        with self.subTest("Pi's bounds ask the selected executable once"):
            self.enable("guard", on=False)
            self.write_plugin("pi-new", {"permissions": ["harness.pi"], "harnesses": {"pi": [
                {"extension": "pi/new.ts", "min_version": "0.84.0", "max_version": "0.90.0"}]}})
            self.enable("pi-new")
            new = str((self.plugins_dir / "pi-new" / "pi" / "new.ts").resolve())
            for version, expected in (((0, 84, 3), True), ((0, 83, 9), False), ((0, 91, 0), False), (None, False)):
                with self.subTest(version=version), \
                     mock.patch("multiverse.plugins.harness.version_of", return_value=version) as probe:
                    command = self.spawn_pi()
                    self.assertEqual(new in command.argv, expected)
                    probe.assert_called_once_with(command.argv[0])
            self.enable("pi-new", on=False)
            with mock.patch("multiverse.plugins.harness.version_of") as probe:
                self.spawn_pi()
                probe.assert_not_called()  # nothing here asks about Pi: no probe


class SessionWorkspaceTest(PluginTestCase):
    def test_both_session_entry_points_give_the_recorded_workspace(self):
        """SessionInfo.workspace is the agent's recorded workspace from both entry points (the core session handle
        and Agent.session()); a break goes unnoticed, because only GOAT's transcript search reads it, and one that
        is missing or another agent's makes that search fail closed or skip the wrong unreadable folder."""
        from multiverse.harnesses.types import SessionHandle
        from multiverse.plugins import api
        self.write_plugin("reader", {"module": "plugin", "permissions": ["agents.read"]},
                          {"plugin.py": "def register(mv):\n    pass\n"})
        self.enable("reader")
        directory = self.agent("worker")
        properties, facts = read(directory / "properties.json"), read(directory / "runtime.json")
        handle = SessionHandle.from_records(properties, facts, directory)
        mv = api.Plugin(loader.load(self.entry("reader")))
        for entry, info in (("core handle", harness.session_info(handle, "claude", facts)),
                            ("Agent.session()", mv.universe(self.root).agent("worker").session())):
            with self.subTest(entry):
                self.assertEqual(info.workspace, properties["workspace"])
                self.assertEqual(info.workspace, handle.workspace)


class ImportTest(unittest.TestCase):
    def test_the_plugin_api_loads_no_harness(self):
        """The first plugin a process loads imports the plugin API, inside that plugin's load limit: a break imports
        every harness there too, which only shows as a slow first load (or a timeout) on a busy machine."""
        code = ("import sys, multiverse.plugins.api\n"
                "print([name for name in sys.modules if name.startswith('multiverse.harnesses')])")
        found = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                               env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")})
        self.assertEqual((found.stdout.strip(), found.stderr), ("[]", ""))


class ResolveTest(PluginTestCase):
    """How one launch's plugins are put together, through a stand-in adapter's checks."""

    def adds(self, name, *, environment=None, settings=None):
        """A plugin that adds these to a Claude launch and counts how often it is asked, in its own file."""
        # Python reuses bytecode of a file with the same size and second: each version has its own size.
        self.versions = getattr(self, "versions", 0) + 1
        self.write_plugin(name, {"module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"]}, {
            "plugin.py": "#" * self.versions + "\nfrom pathlib import Path\nfrom multiverse.plugins import api\n"
                         f"ASKED = Path({str(self.work / (name + '.asked'))!r})\n"
                         "def register(mv):\n"
                         "    @mv.launch.contribute('claude')\n"
                         "    def claude(info):\n"
                         "        ASKED.open('a').write(f'{info.bridge} ')\n"
                         f"        return api.Contribution(environment={environment or {}!r}, "
                         f"claude_settings={settings or {}!r})\n"})
        self.enable(name)

    def plan(self, checks=None, **values):
        info = harness.LaunchInfo(self.root, "a", "worker", "spawn", "claude", "claude", (2, 1, 334),
                                  values.pop("bridge", True))
        return harness.launch_plan(info, checks=checks, **values)

    def out(self, plan):
        return {name: detail["reason"] for name, detail in plan.plugins.items() if detail["state"] == "skipped"}

    def test_plugins_that_disagree_are_both_left_out_whatever_their_names(self):
        """Two plugins that want different values in one launch are both left out whole, with the key and never a
        value in the reason, in either name order, and one mv2 or the harness already refused takes no good plugin
        with it; a break silently makes the alphabet, or a refused plugin, decide which plugins an agent runs with."""
        for first, second in (("alpha", "beta"), ("beta", "alpha")):
            with self.subTest("either order", first=first):
                self.adds(first, environment={"SHARED": "secret-one"}, settings={"statusLine": "secret-a"})
                self.adds(second, environment={"SHARED": "secret-two"}, settings={"statusLine": "secret-b"})
                self.adds("other", environment={"OTHER": "1"})
                loader.reset()
                plan = self.plan()
                self.assertEqual((plan.environment, plan.claude_settings), ({"OTHER": "1"}, {}))
                self.assertEqual(self.out(plan)["alpha"],
                                 "it and beta set SHARED, statusLine differently, so both were left out")
                self.assertEqual(plan.omitted, {"alpha", "beta"})
                self.assertNotIn("secret", json.dumps(plan.record()))
        with self.subTest("one the harness refuses takes no good plugin with it"):
            plan = self.plan(base_environment={"SHARED": "secret-one"})
            # The last round gave beta secret-one, the base's value, and alpha secret-two.
            self.assertEqual(self.out(plan), {"alpha": "the harness already sets SHARED"})
            self.assertEqual(plan.claude_settings, {"statusLine": "secret-a"})
        with self.subTest("equal values agree, with mv2 and with each other"):
            for name in ("alpha", "beta"):
                self.adds(name, environment={"SHARED": "1"}, settings={"statusLine": "x", "list": [1]})
            loader.reset()
            plan = self.plan(base_settings={"statusLine": "x"}, base_environment={"SHARED": "1"})
            self.assertEqual(self.out(plan), {})
            self.assertEqual(plan.claude_settings, {"statusLine": "x", "list": [1]})
        with self.subTest("a list mv2 doesn't know to be joinable must agree"):
            self.adds("beta", settings={"list": [2]})
            loader.reset()
            self.assertEqual(sorted(self.out(self.plan())), ["alpha", "beta"])

    def test_a_plugin_cannot_reach_what_mv2_or_the_harness_decides_through_claude_settings(self):
        """Claude's settings can set variables for the session, so a plugin's env there obeys the same rules as its
        environment, and what the harness definition removes stays removed; a break lets a plugin give an agent
        another identity or bring back a removed variable, and nothing shows it."""
        rows = {"mv2's identity": ({"settings": {"env": {"MV2_AGENT_ID": "x"}}}, {},
                                   "its Claude settings may not set the environment variable 'MV2_AGENT_ID'"),
                "a parent session's marker": ({"settings": {"env": {"CLAUDE_CODE_CHILD_SESSION": "1"}}}, {},
                                              "its Claude settings may not set the environment variable "
                                              "'CLAUDE_CODE_CHILD_SESSION'"),
                "not an object": ({"settings": {"env": [1]}}, {}, "its Claude settings' env must be an object"),
                "the harness's own, another value": ({"settings": {"env": {"TOOL": "2"}}},
                                                     {"base_environment": {"TOOL": "1"}},
                                                     "the harness already sets TOOL"),
                "removed by the harness": ({"environment": {"TOOL": "1"}}, {"reserved": {"TOOL"}},
                                           "the harness removes TOOL"),
                "removed, through the settings": ({"settings": {"env": {"TOOL": "1"}}}, {"reserved": {"TOOL"}},
                                                  "the harness removes TOOL"),
                "the base's own settings, through the environment": (
                    {"environment": {"TOOL": "2"}}, {"base_settings": {"env": {"TOOL": "1"}}},
                    "the harness already sets TOOL"),
                "its own two ways": ({"environment": {"TOOL": "1"}, "settings": {"env": {"TOOL": "2"}}}, {},
                                     "its own launch contributions set TOOL differently"),
                "a setting mv2 sets": ({"settings": {"crossSessionInbound": "ask"}},
                                       {"base_settings": {"crossSessionInbound": "accept"}},
                                       "mv2 or the harness already sets crossSessionInbound differently")}
        for label, (contribution, values, reason) in rows.items():
            with self.subTest(label):
                self.adds("probe", **contribution)
                loader.reset()
                checks = harness.LaunchChecks()
                checks.reserved = frozenset(values.pop("reserved", ()))
                plan = self.plan(checks, **values)
                self.assertEqual(self.out(plan), {"probe": reason})
                self.assertEqual(plan.claude_settings, values.get("base_settings", {}))
        with self.subTest("one that disagrees with itself takes no good plugin with it"):
            self.adds("probe", environment={"TOOL": "1"}, settings={"env": {"TOOL": "2"}})
            self.adds("calm", environment={"TOOL": "1"})
            loader.reset()
            plan = self.plan()
            self.assertEqual((sorted(self.out(plan)), plan.environment), (["probe"], {"TOOL": "1"}))
            self.adds("calm")
        with self.subTest("two plugins' values for one variable, one through the settings"):
            self.adds("probe", settings={"env": {"TOOL": "1"}})
            self.adds("rival", environment={"TOOL": "2"})
            loader.reset()
            self.assertEqual(sorted(self.out(self.plan())), ["probe", "rival"])

    def answers(self, name, body):
        """A plugin whose contribution to a Claude launch is this code."""
        self.versions = getattr(self, "versions", 0) + 1
        self.write_plugin(name, {"module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"]}, {
            "plugin.py": "#" * self.versions + "\nfrom multiverse.plugins import api\n"
                         "def register(mv):\n    @mv.launch.contribute('claude')\n    def claude(info):\n"
                         + "".join(f"        {line}\n" for line in body.splitlines())})
        self.enable(name)

    def test_an_unusable_answer_costs_only_its_own_plugin(self):
        """Whatever one plugin answers, the launch goes on with the other plugins, and nothing that could stop the
        program from starting, or that isn't plain JSON, gets into the plan; a break leaves every plugin out, such as
        a sandbox, or keeps the agent from starting, because of one plugin's odd value."""
        settings = "return api.Contribution(claude_settings={})".format
        environment = "return api.Contribution(environment={})".format
        deep = "value = 1\nfor _ in range({}):\n    value = {{'x': value}}\nreturn api.Contribution(claude_settings=value)"
        base = {"base_settings": {"hooks": {"Stop": [{"b": 1}]}, "1": "y", 1: "y"}}
        rows = {"a list with mixed keys, beside another plugin's": (
                    settings({"hooks": {"Stop": [{1: 1, "a": 2}]}}), {}, "claude_settings must be JSON"),
                "a list with mixed keys, beside the base's": (
                    settings({"hooks": {"Stop": [{1: 1, "a": 2}]}}), base, "claude_settings must be JSON"),
                "a number as a key the base has": (settings({1: "x"}), base, "claude_settings must be JSON"),
                "nesting past Python's limit": (deep.format(100000), {}, "claude_settings must be JSON"),
                "nesting past mv2's": (deep.format(65), {}, "claude_settings must be JSON"),
                "a value that isn't JSON": (settings("{'x': object()}"), {}, "claude_settings must be JSON"),
                "a set": (settings("{'x': {1}}"), {}, "claude_settings must be JSON"),
                "not a number": (settings("{'x': float('nan')}"), {}, "claude_settings must be JSON"),
                "infinity": (settings("{'x': float('inf')}"), {}, "claude_settings must be JSON"),
                "itself": ("loop = {}\nloop['x'] = loop\nreturn api.Contribution(claude_settings=loop)", {},
                           "claude_settings must be JSON"),
                "settings text that isn't valid": (settings("{'x': '\\ud800'}"), {}, "claude_settings must be JSON"),
                "a settings key that isn't valid": (settings("{'\\ud800': 1}"), {}, "claude_settings must be JSON"),
                "settings too large to start with": (settings("{'x': 'a' * 40000}"), {},
                                                     "claude_settings must be at most 32 KiB"),
                "a list too long to start with": (settings("{'x': [1] * 40000}"), {},
                                                  "claude_settings must be at most 32 KiB"),
                "a small answer that repeats itself": (
                    "value = [1]\nfor _ in range(50):\n    value = [value, value]\n"
                    "return api.Contribution(claude_settings={'x': value})", {},
                    "claude_settings must be at most 32 KiB"),
                "a variable that isn't valid": (environment("{'BAD': '\\ud800'}"), {},
                                                "it may not set the environment variable 'BAD'"),
                "variables too large to start with": (environment("{'BAD': 'a' * 40000}"), {},
                                                      "environment must be at most 32 KiB"),
                "a problem that can't be shown": ("return api.Contribution(problem='\\ud800')", {},
                                                  "problem must be text or None"),
                "leaving": ("raise SystemExit(3)", {}, "its launch contribution failed: SystemExit")}
        for label, (body, values, reason) in rows.items():
            with self.subTest(label):
                self.answers("bad", body)
                self.adds("good", environment={"GOOD": "1"}, settings={"hooks": {"Stop": [{"a": 1}]}})
                loader.reset()
                plan = self.plan(**values)
                self.assertIsNone(plan.error)
                self.assertEqual(plan.plugins["good"].get("added"), ["claude_settings", "environment"])
                self.assertEqual(plan.plugins["bad"]["state"], "skipped")
                self.assertIn(reason, plan.plugins["bad"]["reason"])
                self.assertEqual(plan.environment, {"GOOD": "1"})
                json.dumps(plan.claude_settings, allow_nan=False).encode()
        with self.subTest("the largest answer that is taken"):
            self.answers("bad", deep.format(60) + "\n")
            loader.reset()
            self.assertEqual(self.out(self.plan()), {})
        with self.subTest("an error in mv2's own look at one answer"):
            self.answers("bad", "return None")
            loader.reset()
            real = harness._against_base

            def look(offer, *arguments):
                if offer.name == "bad":
                    raise KeyError("secret")
                return real(offer, *arguments)
            with mock.patch.object(harness, "_against_base", look):
                plan = self.plan()
            self.assertEqual(self.out(plan), {"bad": "its launch contribution could not be checked: KeyError"})
            self.assertEqual(plan.environment, {"GOOD": "1"})
        with self.subTest("a kept answer the plugin changes afterwards"):
            self.answers("bad", "global kept\nkept = {'x': [1]}\n"
                                "mine = {'S': '1'}\nkept['later'] = lambda: kept['x'].append(2)\n"
                                "found = api.Contribution(environment=mine, claude_settings={'x': kept['x']})\n"
                                "import threading\nclaude.change = lambda: (kept['x'].append(2), mine.update(S='2'))\n"
                                "api.Contribution.changes = [claude.change]\nreturn found")
            loader.reset()
            answers = {}
            self.addCleanup(lambda: delattr(api.Contribution, "changes"))
            first = self.plan(answers=answers)
            api.Contribution.changes[0]()
            again = self.plan(answers=answers)
            self.assertEqual((first.claude_settings["x"], again.claude_settings["x"]), ([1], [1]))
            self.assertEqual(again.environment["S"], "1")
        with self.subTest("a plugin's own error text stays out: it can hold a secret"):
            self.answers("bad", "raise ValueError('token=hunter2')")
            loader.reset()
            record = json.dumps(self.plan().record())
            self.assertIn("its launch contribution failed: ValueError", record)
            self.assertNotIn("hunter2", record)

    def test_a_check_that_could_not_finish_is_the_adapters_call(self):
        """When the native check can't finish, the adapter refuses the launch or keeps its plugins, and what it says is
        the launch's problem, never a plugin's; a break leaves the plugins out, so the agent starts without the limits
        they set. Any other error in a check still costs only the plugin it is about."""
        class Checks(harness.LaunchChecks):
            raises, asked = None, 0

            def validate(self, offers):
                if not offers:
                    return None
                self.asked += 1
                if self.raises:
                    raise self.raises
                self.problems.append("the settings could not be checked")
                return None

        self.adds("alpha", settings={"limit": "a"})
        self.adds("beta", settings={"hooks": {}})
        loader.reset()
        with self.subTest("refused, and never swallowed into no plugins"):
            checks = Checks()
            checks.raises = harness.Unproved("the settings could not be checked; try again")
            with self.assertRaisesRegex(LaunchRefused, "^the settings could not be checked; try again$"):
                self.plan(checks)
            self.assertEqual(checks.asked, 1)  # not asked again, plugin by plugin
            context = mock.Mock(values={"agent_dir": str(self.root / "state" / "agents" / "a"), "agent_id": "a",
                                        "name": "worker"}, mode="spawn", plugin_answers={})
            with self.assertRaises(LaunchRefused):
                harness.plan_for(context, "claude", "claude", (2, 1, 334), True, checks=checks)
        with self.subTest("kept: the launch says so, and no plugin is blamed"):
            plan = self.plan(Checks())
            self.assertEqual((self.out(plan), plan.problems), ({}, ["the settings could not be checked"]))
            self.assertEqual([item for item in plan.plugins.values() if "problem" in item], [])
            self.assertEqual(plan.record()["problems"], ["the settings could not be checked"])
        with self.subTest("said once, however often it was asked"):
            checks = Checks()
            checks.problems.append("the settings could not be checked")
            self.assertEqual(self.plan(checks).problems, ["the settings could not be checked"])
        with self.subTest("one launch's problems are not the next one's"):
            self.assertEqual(Checks().problems, [])

        class Base(Checks):
            def validate(self, offers):
                if not offers:
                    self.problems.append("the person's settings could not be checked")
                return None

        said = ["the person's settings could not be checked"]
        with self.subTest("said of the base: kept beside plugins, and said once"):
            self.assertEqual(self.plan(Base()).problems, said)
        with self.subTest("kept with plugins off"), mock.patch.dict(os.environ, {loader.SAFE_MODE: "off"}):
            plan = self.plan(Base())
            self.assertEqual((plan.plugins, plan.record()["problems"]), ({}, said))
        with self.subTest("kept when finding the plugins fails"), mock.patch.object(
                loader, "active", side_effect=OSError("no disk")):
            plan = self.plan(Base())
            self.assertEqual((plan.record()["problems"], "plugins were left out" in plan.error), (said, True))

        class Both(Base):
            def validate(self, offers):
                if offers:
                    self.problems.append("the plugins' settings could not be checked")
                return super().validate(offers)

        with self.subTest("finding them fails late: only what was said of the base, as no plugin is in it"), \
                mock.patch.object(harness, "declared_items", side_effect=OSError("no disk")):
            plan = self.plan(Both())
            self.assertEqual((plan.record()["problems"], plan.plugins), (said, {}))

        class Passed(Base):
            """The check of the plugins holds the base too, so it clears what was said of it."""
            refuses = None

            def validate(self, offers):
                if offers:
                    self.problems[:] = ["the plugins' settings could not be checked"] if self.refuses else []
                    return self.refuses
                return super().validate(offers)

            def leaving_out(self, reasons):
                self.problems[:] = [problem for problem in self.problems if problem in said]

        with self.subTest("what a later check cleared is not said"):
            self.assertEqual(self.plan(Passed()).problems, [])
        with self.subTest("nor what the adapter drops with the plugins left out"):
            checks = Passed()
            checks.refuses = "no"
            plan = self.plan(checks)
            self.assertEqual((set(self.out(plan)), [text for text in plan.problems if "left out" not in text]),
                             ({"alpha", "beta"}, []))
        with self.subTest("said of the base first, then why plugins are left out"):
            self.adds("broken", settings={"limit": "b"})
            problems = self.plan(Base()).problems
            self.assertEqual((problems[0], len(problems) > 1), (said[0], True))
            self.enable("broken", False)
        with self.subTest("any other refusal a check raises costs only the plugins, as before"):
            checks = Checks()
            checks.raises = LaunchRefused("a plugin can't stop a launch this way")
            self.assertEqual(set(self.out(self.plan(checks))), {"alpha", "beta"})

    def test_the_adapter_is_asked_before_the_native_check_leaves_plugins_out(self):
        """Two plugins the program refuses only together are left out with no further check, so this is the adapter's
        one chance to refuse instead; a break starts the agent without the limits one of them set."""
        class Checks(harness.LaunchChecks):
            def __init__(self, answers, raises=None):
                self.answers, self.raises, self.told = answers, raises, []

            def validate(self, offers):
                answer = self.answers.get(tuple(offer.name for offer in offers))
                if isinstance(answer, Exception):
                    raise answer
                return answer

            def leaving_out(self, reasons):
                self.told.append(dict(reasons))
                if self.raises:
                    raise self.raises

        for name in ("alpha", "beta", "gamma"):
            self.adds(name, settings={name: 1})
        loader.reset()
        every, together = ("alpha", "beta", "gamma"), "the harness does not take the settings of {} together"
        three, two = together.format("alpha, beta, gamma"), together.format("beta, gamma")
        late = "its settings could not be checked in time"
        for label, answers, out in (
                ("one refused alone", {every: "no", ("alpha",): "bad"}, {"alpha": "bad"}),
                ("refused only together", {every: "no"}, dict.fromkeys(every, three)),
                ("one alone, the rest together", {every: "no", ("alpha",): "bad", ("beta", "gamma"): "no"},
                 {"alpha": "bad", "beta": two, "gamma": two}),
                ("out of time", {every: harness.OutOfTime()}, dict.fromkeys(every, late))):
            with self.subTest(label):
                checks = Checks(answers)
                plan = self.plan(checks)
                self.assertEqual((checks.told, self.out(plan)), ([out], out))
            with self.subTest("the adapter refuses instead: " + label):
                with self.assertRaisesRegex(LaunchRefused, "^alpha sets limits$"):
                    self.plan(Checks(answers, harness.Unproved("alpha sets limits")))
            with self.subTest("the adapter can't tell, so nothing is lost: " + label):
                with self.assertRaisesRegex(LaunchRefused, "could not be told: KeyError"):
                    self.plan(Checks(answers, KeyError("secret")))
        with self.subTest("not asked when nothing is left out"):
            checks = Checks({})
            self.assertEqual((self.out(self.plan(checks)), checks.told), ({}, []))

    def test_a_plugin_whose_load_ends_as_the_launch_is_planned_is_never_left_out_in_silence(self):
        """A launch stops waiting for a slow plugin, then asks which ones it is missing; a load that ended in between was
        neither in the launch nor missing, so its sandbox, say, was gone and nothing said so. It takes a busy machine."""
        real, active = loader.loading, loader.active
        still = "it is still loading: its import or register() has not finished"
        late = "its load ended too late for this launch"

        def ended(found):
            until = time.monotonic() + 20
            while real(found) and time.monotonic() < until:
                time.sleep(0.01)
            return real(found)

        def gave_up(root, wait=None):
            return active(root, wait=0)

        def ended_since(root, wait=None):
            found = gave_up(root)
            for entry in loader.entries(root):
                ended(entry)
            return found

        fails, loads = "raise RuntimeError('broken')", "def register(mv): pass"
        for label, ending, stops, asked, reason in (
                ("still loading", loads, gave_up, real, still),
                ("fails as it is asked about", fails, gave_up, ended, late),
                ("loads as it is asked about", loads, gave_up, ended, late),
                ("failed just before", fails, ended_since, real, "it failed to load: RuntimeError: broken"),
                ("loaded just before", loads, ended_since, real, late)):
            for extends, told in ((["launch"], reason), (["dashboard.action"], None)):
                with self.subTest(label, extends=extends):
                    name = label.replace(" ", "-") + "-" + extends[0].split(".")[0]
                    self.write_plugin(name, {"module": "plugin", "extends": extends, "permissions": ["harness.claude"]},
                                      {"plugin.py": "import time\ntime.sleep(0.7)\n" + ending + "\n"})
                    self.enable(name)
                    with mock.patch.object(loader, "active", stops), mock.patch.object(loader, "loading", asked):
                        plan = self.plan()
                    self.assertEqual(self.out(plan).get(name), told)
                    self.assertEqual([text for text in plan.problems if name in text],
                                     [f"plugin {name} was left out: {told}"] if told else [])
                    for entry in loader.entries(self.root):
                        ended(entry)
                    self.enable(name, False)

    def test_an_entry_a_plain_launch_never_takes_says_it_needs_the_bridge(self):
        """A plain Claude launch asks for no version and loads no plugin folder; a break there tells a person that a
        readable version could not be read, or loads a folder that has no mod to work with."""
        bridge, unread = "needs mv2's bridge, which this launch does not use", "the harness version could not be read"
        old = "needs claude 2.1.292 or newer; this is 2.1.1"
        bounds, folder = {"min_version": "2.1.292"}, {"dir": "x"}
        for label, family, entry, plain, connected, older in (
                ("as typeahead's", "claude", {**folder, **bounds, "needs_bridge": True}, bridge, unread, old),
                ("by default", "claude", {**folder, **bounds}, bridge, unread, old),
                ("told it needs none", "claude", {**folder, **bounds, "needs_bridge": False}, bridge, unread, old),
                ("told so, at any version", "claude", {**folder, "needs_bridge": False}, bridge, None, None),
                ("another harness's, with bounds", "pi", {"extension": "x/f", **bounds, "needs_bridge": True},
                 bridge, unread, old.replace("claude", "pi")),
                ("another harness's that needs none", "pi", {"extension": "x/f"}, None, None, None)):
            self.write_plugin("guard", {"permissions": [f"harness.{family}"], "harnesses": {family: [entry]}},
                              {"x/f": ""})
            self.enable("guard")
            loader.reset()
            for kind, version, connects, reason in (
                    ("plain", None, False, plain), ("connected, not readable", None, True, connected),
                    ("connected, older", (2, 1, 1), True, older), ("connected", (2, 1, 334), True, None)):
                with self.subTest(label, family=family, launch=kind):
                    plan = harness.launch_plan(harness.LaunchInfo(
                        self.root, "a", "worker", "spawn", family, family, version, connects))
                    self.assertEqual((self.out(plan).get("guard"), bool(plan.claude_plugin_dirs or plan.pi_extensions)),
                                     (reason, reason is None))

    def test_a_refusal_that_says_to_turn_off_a_required_plugin_says_what_else_it_takes(self):
        """Turning off a required plugin leaves every launch refused, so a refusal that suggests it names the other
        command too, for the universe that requires it; a break sends a person from one refusal to the next."""
        class Checks(harness.LaunchChecks):
            def limits(self, offer):
                return offer.name == "alpha"

            def loosens(self, limiting, other):
                return ["open"]

        class Unsure(harness.LaunchChecks):
            def validate(self, offers):
                if offers:
                    raise harness.Unproved("plugin alpha sets limits. Turn it off with mv2 plugins disable NAME")

        class Other(harness.LaunchChecks):
            def validate(self, offers):
                if offers:
                    raise harness.Unproved("plugin alpha sets limits. Try again")

        self.adds("alpha", settings={"limit": 1})
        self.adds("beta", settings={"open": 1})
        loader.reset()

        def refusal(checks, root=None):
            with self.assertRaises(LaunchRefused) as caught:
                info = harness.LaunchInfo(root or self.root, "a", "w", "spawn", "claude", "claude", (2, 1, 334), True)
                harness.launch_plan(info, checks=checks)
            return caught.exception

        before = [str(refusal(checks)) for checks in (Checks(), Unsure(), Other())]
        self.assertFalse([text for text in before if "required" in text])
        requirements.change(self.root, "alpha", True)
        at = shlex.quote(str(self.root))
        hint = (f" alpha is required here, so turning it off is not enough: run mv2 -u {at} plugins require alpha --off "
                "too")
        for checks, text, added in ((Checks(), before[0], hint), (Unsure(), before[1], hint), (Other(), before[2], "")):
            with self.subTest(type(checks).__name__):
                error = refusal(checks)
                self.assertEqual(str(error), text + ("." if added else "") + added)
                self.assertIs(type(error), harness.Loosened if isinstance(checks, Checks) else harness.Unproved)
        with self.subTest("a required plugin the refusal doesn't name is not brought up"):
            requirements.change(self.root, "beta", True)
            self.assertEqual(str(refusal(Unsure())), before[1] + "." + hint)
            requirements.change(self.root, "beta", False)
        with self.subTest("an adapter that says it already is not repeated"):
            class Said(harness.LaunchChecks):
                def validate(self, offers):
                    if offers:
                        raise harness.Unproved(f"alpha sets limits: mv2 plugins disable alpha.{hint}")

            self.assertEqual(str(refusal(Said())).count("alpha is required here"), 1)
        with self.subTest("a failed plan too"), mock.patch.object(harness, "declared_items", side_effect=OSError("x")):
            class Late(harness.LaunchChecks):
                def protects(self, offer):
                    return offer.name == "alpha"

            self.assertTrue(str(refusal(Late())).endswith(hint))
        with self.subTest("lists that can't be told change nothing"), mock.patch.object(
                requirements, "required_by", side_effect=LaunchRefused("damaged")):
            self.assertEqual(str(refusal(Unsure())), before[1])

    def test_a_failed_plan_never_starts_without_limits_a_plugin_had_answered(self):
        """When planning itself fails, the launch starts with no plugin; a break there drops a sandbox that a plugin set,
        and the agent looks like any other."""
        class Checks(harness.LaunchChecks):
            def protects(self, offer):
                if "odd" in offer.claude_settings:
                    raise KeyError("secret")
                return "guard" in offer.claude_settings

        class Limits(harness.LaunchChecks):
            def limits(self, offer):
                return "guard" in offer.claude_settings

        def late():
            return mock.patch.object(harness, "declared_items", side_effect=OSError("secret"))

        def early():
            return mock.patch.object(loader, "active", side_effect=OSError("secret"))

        def agent(info):
            context = mock.Mock(values={"agent_dir": str(self.root / "state" / "agents" / "a"), "agent_id": "a",
                                        "name": "worker"}, mode="spawn", plugin_answers=info)
            return harness.plan_for(context, "claude", "claude", (2, 1, 334), True, checks=Checks())

        self.adds("alpha", settings={"guard": 1})
        self.adds("beta", settings={"hooks": {}})
        loader.reset()
        refused = "could not be planned .OSError., and the limits that alpha sets .*run mv2 plugins disable alpha$"
        answers = {}
        self.plan(Checks(), answers=answers)
        for label, failing, kept, checks in (
                ("after it answered", late, {}, Checks()), ("the default, for limits()", late, {}, Limits()),
                ("it answered in an earlier pass", early, dict(answers), Checks())):
            with self.subTest("refused: " + label), failing(), self.assertRaisesRegex(LaunchRefused, refused) as raised:
                self.plan(checks, answers=kept)
            self.assertNotIn("secret", str(raised.exception))
        with self.subTest("refused through the adapter's door"), late(), self.assertRaises(LaunchRefused):
            agent({})
        with self.subTest("refused when even the agent can't be told"), mock.patch.object(
                harness, "LaunchInfo", side_effect=OSError("secret")), self.assertRaises(LaunchRefused):
            agent(dict(answers))
        for label, failing, kept, values in (
                ("before any answer", early, {}, {}),
                ("a plain launch takes no Claude settings", late, {}, {"bridge": False}),
                ("only the connected launch had answers", early, dict(answers), {"bridge": False})):
            with self.subTest("starts, and says why: " + label), failing():
                plan = self.plan(Checks(), answers=kept, **values)
                self.assertEqual((plan.plugins, "plugins were left out" in plan.error), ({}, True))
        self.adds("beta", settings={"guard": 1, "statusLine": "b"})
        loader.reset()
        with self.subTest("every one is named"), late(), self.assertRaisesRegex(
                LaunchRefused, "alpha and beta set for .*run mv2 plugins disable alpha and mv2 plugins disable beta$"):
            self.plan(Checks())
        self.adds("beta", settings={"hooks": {}})
        self.adds("alpha", settings={"odd": 1})
        loader.reset()
        with self.subTest("refused when it can't be told"), late(), self.assertRaisesRegex(
                LaunchRefused, "that alpha sets"):
            self.plan(Checks())
        self.write_plugin("alpha", {"module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"]}, {
            "plugin.py": "from multiverse.plugins import api\n\n\ndef register(mv):\n"
                         "    @mv.launch.contribute('claude')\n    def good(info):\n"
                         "        return api.Contribution(claude_settings={'guard': 1})\n\n"
                         "    @mv.launch.contribute('claude')\n    def bad(info):\n"
                         "        return 'a second answer that is no good, after one that set limits'\n"})
        self.enable("alpha")
        loader.reset()
        with self.subTest("starts: one of its answers was no good, so it took no part"), late():
            self.assertIn("plugins were left out", self.plan(Checks()).error)
        self.enable("alpha", False)
        with self.subTest("starts: nobody set limits"), late():
            self.assertIn("plugins were left out", self.plan(Checks()).error)

    def test_the_plan_keeps_each_accepted_plugins_whole_offer(self):
        """The plan has what each plugin in it offered, and whether that was all it wanted, so an adapter can prove a
        required plugin against the command itself; a break proves one that is only partly there, or left out."""
        self.adds("whole", environment={"WHOLE": "1"}, settings={"hooks": {"Stop": []}})
        self.adds("clash", environment={"WHOLE": "2"})
        self.adds("other", environment={"OTHER": "1"})
        self.enable("clash", False)
        self.write_plugin("parts", {"module": "plugin", "permissions": ["harness.claude"], "extends": ["launch"],
                                    "harnesses": {"claude": [{"dir": "new", "min_version": "9.0.0"}, {"dir": "now"}]}},
                          {"plugin.py": "def register(mv): pass\n", "new/x": "", "now/x": ""})
        self.enable("parts")
        loader.reset()
        plan = self.plan()
        self.assertEqual(set(plan.offers), {"whole", "other", "parts"})
        self.assertEqual((plan.offers["whole"].environment, plan.offers["whole"].claude_settings),
                         ({"WHOLE": "1"}, {"hooks": {"Stop": []}}))
        self.assertEqual({name: offer.whole for name, offer in plan.offers.items()},
                         {"whole": True, "other": True, "parts": False})
        self.assertNotIn("offers", plan.record())  # values never reach the launch record
        for part in ({"unfit": ("a version",)}, {"problems": ("it can't",)}, {"overridden": ({"key": "k", "by": "x"},)}):
            self.assertFalse(harness.Offer("a", environment={"A": "1"}, **part).whole, part)
        self.assertFalse(harness.Offer("a").whole)  # it offered nothing
        with self.subTest("left out: no offer"):
            self.enable("clash")
            loader.reset()
            self.assertEqual(set(self.plan().offers), {"other", "parts"})

    def test_a_plugin_that_would_loosen_what_another_limits_refuses_the_launch(self):
        """When one plugin limits what an agent may do and another would loosen that, mv2 refuses the launch and names
        both, in any name order, before plugins that disagree are left out; a break starts the agent with the limits
        loosened, or with none (the user's decision of 2026-12-02)."""
        class Checks(harness.LaunchChecks):
            error, unreadable, asked = None, None, ()

            def check(self, offer):
                if offer.claude_settings.get("bad"):
                    raise harness.Omit("the base refuses it")
                return offer

            def limits(self, offer):
                if offer.name == self.unreadable:
                    raise KeyError("secret")
                return "limit" in offer.claude_settings

            def loosens(self, limiting, other):
                self.asked += ((limiting.name, other.name),)
                if self.error:
                    raise self.error
                return [key for key in ("open", "limit")
                        if other.claude_settings.get(key) not in (None, limiting.claude_settings.get(key))]

        def put(**settings):
            for name in ("alpha", "beta", "other"):
                self.enable(name, False)
            for name, value in settings.items():
                self.adds(name, settings=value)
            loader.reset()

        for name in ("alpha", "beta", "other"):
            self.adds(name)
        for limiting, loose in (("alpha", "beta"), ("beta", "alpha")):
            for label, value, key in (("another setting", {"open": "everything"}, "open"),
                                      ("the same setting", {"limit": "none"}, "limit")):
                with self.subTest(label, limiting=limiting):
                    put(**{limiting: {"limit": "secret"}, loose: value, "other": {"hooks": {}}})
                    with self.assertRaises(LaunchRefused) as caught:
                        self.plan(Checks())
                    names = (loose, limiting) if key == "open" else ("alpha", "beta")  # the same setting: each way
                    said = {str(caught.exception).replace(a, "X").replace(b, "Y") for a, b in (names, names[::-1])}
                    self.assertIn((
                        f"Plugin X would loosen the limits plugin Y sets for this agent ({key}), so it was not "
                        "started. Turn one of them off: mv2 plugins disable X, or mv2 plugins disable Y"), said)
                    if key == "open":
                        self.assertTrue(str(caught.exception).startswith(f"Plugin {loose} "))
                    context = mock.Mock(values={"agent_dir": str(self.root / "state" / "agents" / "a"), "agent_id": "a",
                                                "name": "worker"}, mode="spawn", plugin_answers={})
                    with self.assertRaises(LaunchRefused):  # as the adapters ask: never swallowed into no plugins
                        harness.plan_for(context, "claude", "claude", (2, 1, 334), True, checks=Checks())
        for label, settings in (("equal", {"alpha": {"limit": "a"}, "beta": {"limit": "a"}}),
                                ("no limits", {"alpha": {"open": "a"}, "beta": {"other": "b"}}),
                                ("one plugin alone", {"alpha": {"limit": "a", "open": "b"}}),
                                ("one left out anyway", {"alpha": {"limit": "a"}, "beta": {"open": "b", "bad": True}})):
            with self.subTest("started", label=label):
                put(**settings)
                self.assertEqual(set(self.out(self.plan(Checks()))), {"beta"} if "anyway" in label else set())
        for limiting, other in (("alpha", "beta"), ("beta", "alpha")):
            with self.subTest("an error where one sets limits: refused, saying so", limiting=limiting):
                put(**{limiting: {"limit": "a"}, other: {"open": "b"}})
                checks = Checks()
                checks.error = KeyError("secret")
                with self.assertRaises(LaunchRefused) as caught:
                    self.plan(checks)
                self.assertEqual(str(caught.exception), (
                    f"mv2 could not check whether plugin {other} would loosen the limits plugin {limiting} sets for "
                    f"this agent (KeyError), so it was not started. Turn one of them off: mv2 plugins disable {other}, "
                    f"or mv2 plugins disable {limiting}"))
                self.assertEqual(checks.asked, ((limiting, other),))
        with self.subTest("an error where neither sets limits: nothing is asked, and nothing refused"):
            put(alpha={"open": "a"}, beta={"other": "b"})
            checks = Checks()
            checks.error = KeyError("secret")
            self.assertEqual((self.out(self.plan(checks)), checks.asked), ({}, ()))
        with self.subTest("a plugin whose limits can't be told is left out alone, as one that can't be checked"):
            put(alpha={"open": "a"}, beta={"other": "b"})
            checks = Checks()
            checks.unreadable = "alpha"
            self.assertEqual(self.out(self.plan(checks)),
                             {"alpha": "its launch contribution could not be checked: KeyError"})
            checks.unreadable, checks.error = None, KeyError("secret")
        with self.subTest("one plugin alone is never compared"):
            put(alpha={"limit": "a"})
            self.assertEqual(self.out(self.plan(checks)), {})

    def test_plugins_that_add_too_much_together_refuse_the_launch(self):
        """When the plugins of one launch together add more than a program can safely be started with, mv2 refuses
        the launch and says which plugins and what to do, in any name order, before the adapter's own check, while a
        plugin left out anyway doesn't count; a break starts nothing with an error about arguments, or refuses
        launches that were fine (the user's decision of 2026-12-02)."""
        def add(name, settings=0, variables=0):
            self.adds(name, settings={name: "s" * settings} if settings else None,
                      environment={name.upper(): "v" * variables} if variables else None)

        class Checks(harness.LaunchChecks):
            seen = ()

            def validate(self, offers):
                self.seen += (tuple(offer.name for offer in offers),)

        for name in ("a", "b", "c", "d"):
            add(name, settings=30000)
        rows = {"settings": (lambda: [add(name, settings=30000) for name in "abcd"],
                             r"add 118 KiB of settings .* 96 KiB .*: "
                             r"a \(30 KiB\), b \(30 KiB\), c \(30 KiB\), d \(30 KiB\)"),
                "variables": (lambda: [add(name, variables=30000) for name in "abcd"],
                              r"add 118 KiB of variables .* 96 KiB .*: a \(30 KiB\)")}
        for label, (make, message) in rows.items():
            with self.subTest(label):
                make()
                loader.reset()
                checks = Checks()
                with self.assertRaisesRegex(LaunchRefused, message) as caught:
                    self.plan(checks)
                self.assertIn("mv2 plugins disable NAME", str(caught.exception))
                self.assertNotIn("sss", str(caught.exception))
                self.assertEqual(checks.seen, ((),))  # what mv2 and the person set, and no plugin's
        with self.subTest("each kind has its own total"):
            for name in "ab":
                add(name, settings=30000)
            for name in "cd":
                add(name, variables=30000)
            loader.reset()
            self.assertEqual(self.out(self.plan()), {})
        with self.subTest("just under the total"):
            for name in "abc":
                add(name, settings=32000)
            add("d")
            loader.reset()
            self.assertEqual(self.out(self.plan()), {})
        for label, kind, one in (("variables", "environment", lambda n: {f"V{n}": "v" * 30000}),
                                 ("settings", "claude_settings", lambda n: {f"s{n}": "s" * 30000})):
            with self.subTest("one plugin answering in parts is held to its own limit, and costs only itself", of=label):
                for name in "abd":
                    add(name)
                add("c", variables=100)
                self.versions += 1
                self.write_plugin("a", {"module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"]}, {
                    "plugin.py": "#" * self.versions + "\nfrom multiverse.plugins import api\ndef register(mv):\n"
                                 + "".join(f"    mv.launch.contribute('claude', lambda info: "
                                           f"api.Contribution({kind}={one(n)!r}))\n" for n in range(4))})
                loader.reset()
                plan = self.plan()
                self.assertEqual(self.out(plan), {"a": f"its contribution's {kind} must be at most 32 KiB"})
                self.assertEqual(plan.environment, {"C": "v" * 100})
        with self.subTest("equal values count once, and not at all when mv2 or the harness already sets them"):
            same = {"environment": {"SAME": "v" * 30000}, "settings": {"same": "s" * 30000, "hooks": {"Stop": ["h"]}}}
            for name in "abcd":
                self.adds(name, **same)
            loader.reset()
            plan = self.plan()
            self.assertEqual((self.out(plan), plan.environment), ({}, same["environment"]))
            for name in "abcd":
                self.adds(name, settings={name: "s" * 30000}, environment={name.upper(): "v" * 30000})
            loader.reset()
            base = {"base_settings": {name: "s" * 30000 for name in "abcd"},
                    "base_environment": {name.upper(): "v" * 30000 for name in "abcd"}}
            self.assertEqual(self.out(self.plan(**base)), {})
        with self.subTest("what mv2 and the harness set doesn't count against the plugins"):
            for name in "abcd":
                add(name, settings=20000, variables=20000)
            loader.reset()
            # Over the plugins' total with the base, and still one argument on Linux.
            self.assertEqual(self.out(self.plan(base_settings={"mine": "s" * 40000},
                                                base_environment={"MINE": "v" * 40000})), {})
        with self.subTest("plugins left out because they disagree don't count"):
            for name in "abcd":
                add(name, settings=30000)
            for name in "cd":
                self.adds(name, settings={name: "s" * 30000, "both": name})
            loader.reset()
            self.assertEqual(sorted(self.out(self.plan())), ["c", "d"])
        for label, kind, key, body in (("settings", "claude_settings", "x", 32 * 1024 - len('{"x": ""}')),
                                       ("variables", "environment", "X", 32 * 1024 - 1)):
            for more, out in ((0, {}), (1, {"a": f"its contribution's {kind} must be at most 32 KiB"})):
                with self.subTest("one plugin's limit, to the byte", of=label, more=more):
                    for name in "bcd":
                        add(name)
                    self.adds("a", **{"settings" if kind == "claude_settings" else kind: {key: "v" * (body + more)}})
                    loader.reset()
                    self.assertEqual(self.out(self.plan()), out)
            # Three keys of 32,000 and a fourth that fills the rest, beside what JSON or the names take.
            for more in (0, 1):
                with self.subTest("the total, to the byte", of=label, more=more):
                    for name in "abc":
                        add(name, **{label: 32000})
                    add("d", **{label: 96 * 1024 - 96000 - (34 if label == "settings" else 4) + more})
                    loader.reset()
                    if more:
                        with self.assertRaisesRegex(LaunchRefused, f"add 97 KiB of {label}"):
                            self.plan()
                    else:
                        self.assertEqual(self.out(self.plan()), {})
        with self.subTest("a plugin left out anyway doesn't count"):
            for name in "abcd":
                add(name, settings=30000)
            self.adds("d", settings={"d": "s" * 30000, "mine": 2})
            loader.reset()
            self.assertEqual(self.out(self.plan(base_settings={"mine": 1})),
                             {"d": "mv2 or the harness already sets mine differently"})
        with self.subTest("a plain launch takes no Claude settings, so none count"):
            add("d", settings=30000)
            loader.reset()
            self.assertEqual(sorted(self.out(self.plan(bridge=False))), ["a", "b", "c", "d"])
        with self.subTest("with every plugin off the launch goes on"), \
                mock.patch.dict(os.environ, {"MV2_PLUGINS": "off"}):
            self.assertIsNone(self.plan().error)
        with self.subTest("a refusal an adapter's check raises about one plugin stays that plugin's"):
            class Refusing(harness.LaunchChecks):
                def check(self, offer):
                    raise LaunchRefused("no")
            for name in "abcd":
                add(name)
            loader.reset()
            self.assertEqual(set(self.out(self.plan(Refusing())).values()),
                             {"its launch contribution could not be checked: LaunchRefused"})

    def test_settings_too_long_to_start_with_refuse_the_launch_with_their_sizes(self):
        """All Claude settings of a launch are one argument. When the person's, mv2's and the plugins' together are
        longer than this system starts a program with, mv2 refuses and gives the sizes and the fix, the person's
        alone included and before any native check; a break shows a raw "Argument list too long"."""
        class Checks(harness.LaunchChecks):
            seen = 0

            def validate(self, offers):
                self.seen += 1

        def base(length):  # settings whose JSON is exactly this long
            return {"base_settings": {"mine": "m" * (length - len('{"mine": ""}'))}}

        limit = harness.ARGUMENT_BYTES
        self.adds("a", settings={"a": "s" * 30000})
        for label, platform, expected in (("Linux", "linux", 128 * 1024 - 1), ("macOS", "darwin", 512 * 1024)):
            with self.subTest("the system's own limit", system=label):
                self.assertEqual(harness._argument_bytes(platform), expected)
        self.assertEqual(limit, harness._argument_bytes(sys.platform))
        added = len(', "a": ""') + 30000
        rows = {"the person's alone, just short enough": (limit, True, False),
                "the person's alone, too long": (limit + 1, True, True),
                "with a plugin's, just short enough": (limit - added, False, False),
                "with a plugin's, too long": (limit - added + 1, False, True)}
        for label, (length, off, refused) in rows.items():
            with self.subTest(label), mock.patch.dict(os.environ, {"MV2_PLUGINS": "off"} if off else {}):
                loader.reset()
                checks = Checks()
                if not refused:
                    self.assertEqual(self.out(self.plan(checks, **base(length))), {})
                    continue
                with self.assertRaises(LaunchRefused) as caught:
                    self.plan(checks, **base(length))
                said = str(caught.exception)
                self.assertIn(f"more than the {limit // 1024} KiB this system can start a program with", said)
                self.assertIn(f"{-(-length // 1024)} KiB from mv2 and the harness definition", said)
                self.assertIn("Make the harness definition's settings smaller", said)
                self.assertEqual("a (30 KiB)" in said, not off)
                self.assertEqual("mv2 plugins disable NAME" in said, not off)
                self.assertNotIn("mmm", said)
                self.assertEqual(checks.seen, 0 if off else 1)  # no native check of settings that can't be passed
        with self.subTest("settings no launch passes as an argument"):
            info = harness.LaunchInfo(self.root, "a", "worker", "spawn", "pi", "pi", None, True)
            self.assertIsNone(harness.launch_plan(info, base(limit + 1)["base_settings"]).error)

    def test_an_adapters_checks_filter_first_and_a_bad_settings_plugin_costs_only_itself(self):
        """The adapter's checks see each plugin against what mv2 and the person set before plugins are compared; the
        person's settings are proved before any plugin's and refuse the launch when bad or out of time, while a
        plugin's bad or unchecked settings leave only plugins out; a break starts an agent with settings the harness
        drops whole, lets a plugin stop a launch, or loses good plugins to one bad one."""
        class Checks(harness.LaunchChecks):
            def __init__(self, bad=(), never=(), slow=None, base=None):
                self.bad, self.never, self.slow, self.base, self.seen = bad, never, slow, base, []

            def check(self, offer):
                if offer.name in self.never:
                    raise harness.Omit("not here")
                return offer

            def validate(self, offers):
                names = tuple(offer.name for offer in offers)
                self.seen.append(names)
                if not names:
                    if self.base is harness.OutOfTime:
                        raise harness.OutOfTime
                    return self.base
                if self.slow is not None and len(self.seen) > self.slow:
                    raise harness.OutOfTime
                if any(set(group) <= set(names) for group in self.bad):
                    return "Claude does not take these settings"

        for name in ("one", "two", "three"):
            self.adds(name, settings={name: 1})
        self.adds("plain", environment={"PLAIN": "1"})
        self.adds("clash", settings={"one": 2})
        late = "its settings could not be checked in time"
        bad = "Claude does not take these settings"
        together = "the harness does not take the settings of {} together"
        rows = {
            "the adapter's check comes before the comparison": (Checks(never=("clash",)), {"clash": "not here"}),
            "one bad plugin costs only itself": (Checks(bad=[("two",)], never=("clash",)),
                                                 {"clash": "not here", "two": bad}),
            "bad only together": (Checks(bad=[("one", "two")], never=("clash", "three")),
                                  {"clash": "not here", "three": "not here",
                                   "one": together.format("one, two"), "two": together.format("one, two")}),
            "one bad and the rest bad together": (Checks(bad=[("three",), ("one", "two")], never=("clash",)),
                                                  {"clash": "not here", "three": bad,
                                                   "one": together.format("one, two"),
                                                   "two": together.format("one, two")}),
            "out of time at once": (Checks(slow=1, never=("clash",)),
                                    {"clash": "not here", "one": late, "two": late, "three": late}),
            "out of time while finding the bad one": (Checks(bad=[("one",)], slow=3, never=("clash",)),
                                                      {"clash": "not here", "one": bad, "two": late, "three": late}
                                                      )}
        for label, (checks, expected) in rows.items():
            with self.subTest(label):
                loader.reset()
                plan = self.plan(checks)
                self.assertEqual(self.out(plan), expected)
                self.assertEqual(checks.seen[0], ())  # what the person set, first
                self.assertEqual(plan.environment, {"PLAIN": "1"})  # a plugin with no settings is not touched
                self.assertEqual(plan.claude_settings,
                                 {name: 1 for name in ("one", "two", "three") if name not in expected})
                self.assertEqual({name for name, detail in plan.plugins.items() if "added" in detail},
                                 {"plain", "one", "two", "three"} - set(expected))
        for label, base, message in (("bad", "settings.native_settings: fix it", "fix it"),
                                     ("out of time", harness.OutOfTime, "try again")):
            for off in (False, True):  # the person's settings are checked even with every plugin off
                with self.subTest("the person's own settings refuse the launch", base=label, off=off), \
                        mock.patch.dict(os.environ, {"MV2_PLUGINS": "off"} if off else {}), \
                        self.assertRaisesRegex(LaunchRefused, message):
                    self.plan(Checks(base=base))
        with self.subTest("an adapter's own bug leaves the plugin out, not the launch"):
            class Broken(harness.LaunchChecks):
                def check(self, offer):
                    raise KeyError("secret")
            loader.reset()
            plan = self.plan(Broken())
            self.assertEqual(set(self.out(plan).values()), {"its launch contribution could not be checked: KeyError"})

    def test_a_plugin_is_asked_once_per_mode_however_often_the_launch_is_prepared(self):
        """One launch asks each plugin once per mode and reuses the answer when it is prepared again, failures
        included; a break makes a plugin hand out a second one-time token, or run its work twice, on every launch
        through a service or with a fallback."""
        self.adds("tokens", environment={"TOKEN": "1"})
        answers = {}
        for bridge in (False, True, True, False):
            self.assertEqual(self.plan(bridge=bridge, answers=answers).environment, {"TOKEN": "1"})
        self.assertEqual((self.work / "tokens.asked").read_text().split(), ["False", "True"])
        self.write_plugin("broken", {"module": "plugin", "extends": ["launch"]}, {
            "plugin.py": "from pathlib import Path\n"
                         f"ASKED = Path({str(self.work / 'broken.asked')!r})\n"
                         "def register(mv):\n"
                         "    @mv.launch.contribute('claude')\n"
                         "    def claude(info):\n"
                         "        ASKED.open('a').write('x ')\n"
                         "        raise ValueError('no')\n"})
        self.enable("broken")
        for _ in range(2):
            self.assertIn("its launch contribution failed", self.out(self.plan(answers=answers))["broken"])
        self.assertEqual((self.work / "broken.asked").read_text().split(), ["x"])
        with self.subTest("planning changes no file: the plan may be one that never runs"):
            item = harness.item_path(self.root / "state" / "agents" / "a", "old")
            item.parent.mkdir(parents=True)
            item.write_text("x\n")
            self.plan(answers=answers)
            self.assertTrue(item.exists())

    def test_the_record_says_what_really_applied(self):
        """A launch's record names what each plugin really added, marks one that only doesn't fit as informational
        rather than a problem, keeps an overridden item apart, and gives the person's native settings as a hash;
        a plugin such as SecondBrain's decides from it whether its sandbox holds, so a wrong entry reads as safe."""
        self.adds("walls", environment={"WALLS": "1"}, settings={"sandbox": {"enabled": True}})

        class Checks(harness.LaunchChecks):
            def check(self, offer):
                from dataclasses import replace
                return replace(offer, environment={}, overridden=({"key": "WALLS", "by": "the harness"},))

        mine = {"b": [1, {"é": True}], "a": {"z": None}}
        plan = self.plan(Checks(), native_settings=mine)
        record = plan.record()
        self.assertEqual(record["plugins"]["walls"]["added"], ["claude_settings"])
        self.assertEqual(record["plugins"]["walls"]["overridden"], [{"key": "WALLS", "by": "the harness"}])
        self.assertEqual(record["native_settings"], {"applied": True, "sha256": api.native_settings_hash(mine)})
        # The documented form, so another program can compute it: sorted keys, no spaces, ASCII.
        import hashlib
        self.assertEqual(api.native_settings_hash(mine),
                         hashlib.sha256(b'{"a":{"z":null},"b":[1,{"\\u00e9":true}]}').hexdigest())
        self.assertEqual(len(api.native_settings_hash({"x": "\ud800"})), 64)  # odd text has a hash too
        merged = self.plan(Checks(), native_settings=mine, base_settings={"crossSessionInbound": "accept", **mine})
        self.assertEqual(merged.record()["native_settings"], record["native_settings"])  # the person's alone
        with mock.patch.dict(os.environ, {"MV2_PLUGINS": "off"}):
            self.assertEqual(self.plan(native_settings=mine).record()["native_settings"], record["native_settings"])
        self.assertNotIn("native_settings", self.plan().record())
        plain = self.plan(bridge=False)
        self.assertEqual((plain.plugins["walls"].get("informational"), plain.problems, plain.omitted),
                         (True, [], set()))
        self.write_plugin("walls", {"module": "plugin", "extends": ["launch", "statusline"],
                                    "permissions": ["harness.claude"], "statusline": {"walls": {"claude": True}}},
                          {"plugin.py": (self.plugins_dir / "walls" / "plugin.py").read_text() + "\n# again\n"})
        loader.reset()
        self.assertEqual([item["name"] for item in self.plan().status_items], ["walls"])
        refused = self.plan(base_environment={"WALLS": "0"})
        self.assertEqual(refused.status_items, [])  # one left out shows no line
        self.assertNotIn("informational", refused.plugins["walls"])
        self.assertNotIn("added", refused.plugins["walls"])
        self.assertEqual(refused.omitted, {"walls"})
        session = harness.SessionInfo(self.root, "a", "claude", "claude", plugins=record)
        self.assertEqual(session.native_settings, record["native_settings"])
        for damaged in (None, {}, {"native_settings": {"applied": "yes", "sha256": "x"}},
                        {"native_settings": {"applied": True, "sha256": 3}}):
            self.assertIsNone(harness.SessionInfo(self.root, "a", "claude", "claude", plugins=damaged).native_settings)
