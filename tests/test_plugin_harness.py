"""The harness side of plugins: what launch plans may contribute, usage adjustments and version bounds."""
import json
import os
from pathlib import Path
import shlex
import shutil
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
from multiverse import plugins
from multiverse.plugins import api, config, harness, loader, manifest, requirements, trust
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


def wrong(make):
    """What refuses a launch, {name, or the names that can't be together: why}; {} when it is planned."""
    try:
        make()
    except harness.BrokenPlugins as error:
        return {**error.broken, **dict(error.clashes)}
    return {}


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
            self.assertEqual(wrong(lambda: harness.launch_plan(self.info(), base_environment={"GUARD_ON": "0"})),
                             {"guard": "the harness already sets GUARD_ON"})
            plan = harness.launch_plan(self.info(), base_settings={"crossSessionInbound": "accept"},
                                       base_environment={"GUARD_ON": "1", "OTHER": "2"})
            self.assertEqual((plan.environment, plan.claude_settings["crossSessionInbound"]),
                             ({"GUARD_ON": "1", "OTHER": "2"}, "accept"))
            plain = harness.launch_plan(self.info(bridge=False))
            self.assertEqual(plain.plugins["guard"]["state"], "skipped")
            self.assertEqual(harness.status_items(self.root), {"plugins": {}, "status_items": [
                {"name": "trees", "plugin": "guard", "claude": True, "tmux": False}]})
        with self.subTest("another plugin's variable and core variables refuse the launch"):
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
            self.assertEqual(wrong(lambda: harness.launch_plan(self.info())),
                             {("guard", "rival"): "they set GUARD_ON differently",
                              "thief": "it may not set the environment variable 'MV2_AGENT_ID'"})

    def test_a_broken_enabled_plugin_refuses_the_launch_and_is_named(self):
        """A plugin whose import fails, whose contributor raises, whose fields are malformed or whose settings its own
        check refuses refuses the launch, which names every such plugin and no healthy one, and one that failed to
        load is tried again once its files change; a break goes unnoticed because tests use healthy plugins, and it
        starts an agent without a plugin that is on (the user's decision of 2026-12-02)."""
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
            found = wrong(lambda: harness.launch_plan(self.info()))
            self.assertEqual(set(found), {*cases, "slowpoke"})  # and not guard, which is fine
            self.assertIn("environment must be a dict", found["noenv"])
            self.assertIn("claude_settings must be JSON", found["object"])
            self.assertIn("ZeroDivisionError", found["slowpoke"])
            for name in (*cases, "slowpoke"):
                self.enable(name, False)
        with self.subTest("an import that fails is said, and tried again once its files change"):
            directory = self.write_plugin("brittle", {
                "module": "plugin", "extends": ["launch", "statusline"], "permissions": ["harness.claude"],
                "harnesses": {"claude": [{"dir": "claude"}]}, "statusline": {"brittle": {"claude": True}}},
                {"plugin.py": "raise SystemExit(2)\n"})
            self.enable("brittle")
            self.assertEqual(wrong(lambda: harness.launch_plan(self.info())),
                             {"brittle": "it failed to load: SystemExit: 2"})
            (directory / "plugin.py").write_text("def register(mv): pass\n")  # fixed: no restart needed
            plan = harness.launch_plan(self.info())
            self.assertEqual(plan.plugins["brittle"]["state"], "loaded")
            self.assertIn("brittle", [item["name"] for item in plan.status_items])
        with self.subTest("settings its own check refuses, in a fresh process"):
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
            [(name, why)] = wrong(lambda: harness.launch_plan(self.info())).items()
            self.assertEqual((name, why[:29], "level must be 1 or 2" in why),
                             ("picky", "its settings cannot be used: "[:29], True))
            self.assertEqual(wrong(lambda: harness.launch_plan(harness.LaunchInfo(
                self.root, "a", "worker", "spawn", "codex", "codex", (0, 173, 0), True))), {})  # nothing for Codex

    def test_a_plugins_outcome_is_recorded_as_its_own(self):
        """A contribution's mode reaches the launch's plugins record under the plugin's name, in its entry and in the
        launch's list, and its problem refuses the launch in the plugin's words; a break starts an agent without a
        plugin's guard, or makes a launch in another mode look normal."""
        for fields, found in (("mode='without the guard'", {}),
                              ("mode='without the guard', problem='The guard is off here'",
                               {"warden": "The guard is off here"})):
            with self.subTest(fields):
                self.write_plugin("warden", {"module": "plugin", "extends": ["launch"]}, {
                    "plugin.py": "from multiverse.plugins import api\n"
                                 "def register(mv): mv.launch.contribute('claude', lambda info: "
                                 f"api.Contribution({fields}))\n"})
                self.enable("warden")
                loader.reset()
                self.assertEqual(wrong(lambda: harness.launch_plan(self.info())), found)
                if not found:
                    record = harness.launch_plan(self.info()).record()
                    self.assertEqual(record["plugins"]["warden"].get("mode"), "without the guard")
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
                    if version is None:  # mv2 can't tell whether it fits: refused
                        with self.assertRaisesRegex(LaunchRefused, "could not read the version of .*pi-new"):
                            self.spawn_pi()
                        probe.assert_called_once()
                        continue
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
        self.write_plugin(name, {"module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"],
                                 "api": "1.13", "access": {"request": "act", "minimum": "observe"}}, {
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

    def wrong(self, checks=None, **values):
        return wrong(lambda: self.plan(checks, **values))

    def test_plugins_that_disagree_refuse_the_launch_whatever_their_names(self):
        """Two plugins that want different values in one launch refuse it, naming both, with the key and never a
        value, in either name order, and one mv2 or the harness already refuses is never compared; a break silently
        makes the alphabet decide which plugins an agent runs with (the user's decision of 2026-12-02)."""
        for first, second in (("alpha", "beta"), ("beta", "alpha")):
            with self.subTest("either order", first=first):
                self.adds(first, environment={"SHARED": "secret-one"}, settings={"statusLine": "secret-a"})
                self.adds(second, environment={"SHARED": "secret-two"}, settings={"statusLine": "secret-b"})
                self.adds("other", environment={"OTHER": "1"})
                loader.reset()
                with self.assertRaises(LaunchRefused) as caught:
                    self.plan()
                at = f"mv2 -u {shlex.quote(str(self.root))} plugins disable"
                self.assertEqual(str(caught.exception), (
                    "Plugins alpha and beta can't be in this launch together, so the agent was not started: they set "
                    f"SHARED, statusLine differently. Change one of them, or run {at} alpha or {at} beta, before "
                    "starting the agent"))
        with self.subTest("one the harness refuses is named for that, and not compared"):
            # The last round gave beta secret-one, the base's value, and alpha secret-two.
            self.assertEqual(self.wrong(base_environment={"SHARED": "secret-one"}),
                             {"alpha": "the harness already sets SHARED"})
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
            self.assertEqual(self.wrong(), {("alpha", "beta"): "they set list differently"})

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
                self.assertEqual(self.wrong(checks, **values), {"probe": reason})
        with self.subTest("one that disagrees with itself is not compared with a good one"):
            self.adds("probe", environment={"TOOL": "1"}, settings={"env": {"TOOL": "2"}})
            self.adds("calm", environment={"TOOL": "1"})
            loader.reset()
            self.assertEqual(sorted(self.wrong()), ["probe"])
            self.adds("calm")
        with self.subTest("two plugins' values for one variable, one through the settings"):
            self.adds("probe", settings={"env": {"TOOL": "1"}})
            self.adds("rival", environment={"TOOL": "2"})
            loader.reset()
            self.assertEqual(self.wrong(), {("probe", "rival"): "they set TOOL differently"})

    def answers(self, name, body):
        """A plugin whose contribution to a Claude launch is this code."""
        self.versions = getattr(self, "versions", 0) + 1
        self.write_plugin(name, {"module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"]}, {
            "plugin.py": "#" * self.versions + "\nfrom multiverse.plugins import api\n"
                         "def register(mv):\n    @mv.launch.contribute('claude')\n    def claude(info):\n"
                         + "".join(f"        {line}\n" for line in body.splitlines())})
        self.enable(name)

    def test_an_unusable_answer_names_only_its_own_plugin(self):
        """Whatever one plugin answers, only that plugin is named, and nothing that could stop the program from
        starting, or that isn't plain JSON, gets into a plan; a break blames a good plugin, or starts the agent with
        every plugin gone, such as a sandbox, because of one plugin's odd value."""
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
                found = self.wrong(**values)
                self.assertEqual(set(found), {"bad"})
                self.assertIn(reason, found["bad"])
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
                self.assertEqual(self.wrong(), {"bad": "its launch contribution could not be checked: KeyError"})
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
            with self.assertRaisesRegex(LaunchRefused, "its launch contribution failed: ValueError") as caught:
                self.plan()
            self.assertNotIn("hunter2", str(caught.exception))

    def test_a_check_that_could_not_finish_is_the_adapters_call(self):
        """When the native check can't finish, the adapter refuses the launch or keeps its plugins, and what it says is
        the launch's problem, never a plugin's; a break leaves the plugins out, so the agent starts without the limits
        they set. Any other error in a check refuses too, and names the plugins it is about."""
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
            self.assertEqual((plan.plugins, plan.record()["problems"]),
                             ({}, [*said, "MV2_PLUGINS=off: no plugin is in this launch"]))
        with self.subTest("kept when finding the plugins fails"), mock.patch.object(
                loader, "active", side_effect=OSError("no disk")):
            plan = self.plan(Base())
            self.assertIn("plugins were left out", plan.error)
            self.assertEqual(plan.record()["problems"], [*said, plan.error])  # where mv2 inspect and the inspector look

        class Both(Base):
            def validate(self, offers):
                if offers:
                    self.problems.append("the plugins' settings could not be checked")
                return super().validate(offers)

        with self.subTest("finding them fails late: only what was said of the base, as no plugin is in it"), \
                mock.patch.object(harness, "declared_items", side_effect=OSError("no disk")):
            plan = self.plan(Both())
            self.assertEqual((plan.record()["problems"], plan.plugins), ([*said, plan.error], {}))

        class Passed(Base):
            """The check of the plugins holds the base too, so it clears what was said of it."""
            def validate(self, offers):
                if offers:
                    self.problems.clear()
                    return None
                return super().validate(offers)

        with self.subTest("what a later check cleared is not said"):
            self.assertEqual(self.plan(Passed()).problems, [])
        with self.subTest("said of the base first, then why a plugin is left out"):
            config.set_grant(self.root, "beta", "observe")
            problems = self.plan(Base()).problems
            self.assertEqual((problems[0], len(problems)), (said[0], 2))
            config.set_grant(self.root, "beta", "act")
        with self.subTest("any other refusal a check raises names the plugins it is about"):
            checks = Checks()
            checks.raises = LaunchRefused("an adapter's own words")
            self.assertEqual(self.wrong(checks), dict.fromkeys(
                ("alpha", "beta"), "the settings check failed: LaunchRefused"))

    def test_one_refusal_names_all_that_is_wrong_with_what_to_do(self):
        """Every step looks at what is left after the ones before it, so one refusal names every plugin that can't be
        in the launch, why, and the commands; a break sends a person from one refusal to the next, or names a plugin
        that is fine (the user's decision of 2026-12-02)."""
        class Checks(harness.LaunchChecks):
            def limits(self, offer):
                return "limit" in offer.claude_settings

            def loosens(self, limiting, other):
                return ["open"] if "open" in other.claude_settings else []

            def validate(self, offers):
                names = {offer.name for offer in offers}
                return "refused by name" if "native" in names else None

        self.adds("fine", environment={"FINE": "1"})
        at = f"mv2 -u {shlex.quote(str(self.root))} plugins disable"
        start = "so the agent was not started"
        self.answers("late", "raise ValueError('secret')")
        loader.reset()
        with self.subTest("one"), self.assertRaises(LaunchRefused) as caught:
            self.plan(Checks())
        self.assertEqual(str(caught.exception), f"Plugin late can't be in this launch, {start}: its launch contribution "
                         f"failed: ValueError (see its errors.log). Fix it, or run {at} late, before starting the agent")
        self.adds("native", settings={"native": 1})
        for name in ("one", "two"):
            self.adds(name, environment={"SHARED": name})
        loader.reset()
        with self.subTest("several, of every kind"), self.assertRaises(LaunchRefused) as caught:
            self.plan(Checks())
        self.assertEqual(str(caught.exception), f"Plugins late and native can't be in this launch, {start}. late: its "
                         "launch contribution failed: ValueError (see its errors.log). native: refused by name. Fix "
                         f"each, or turn it off, before starting the agent: {at} late; {at} native. Plugins one and two "
                         f"can't be in this launch together, {start}: they set SHARED differently. Change one of them, "
                         f"or run {at} one or {at} two, before starting the agent")
        with self.subTest("beside a refusal of another kind"):
            self.adds("box", settings={"limit": 1})
            self.adds("loose", settings={"open": 1})
            loader.reset()
            with self.assertRaises(harness.BrokenPlugins) as caught:
                self.plan(Checks())
            self.assertEqual(caught.exception.broken,
                             {"late": "its launch contribution failed: ValueError (see its errors.log)"})
            self.assertIn("loose may loosen the limits plugin box", str(caught.exception))
        with self.subTest("when planning fails after one is known"), mock.patch.object(
                harness, "_limits_hold", side_effect=OSError("secret")):
            self.assertEqual(set(self.wrong(Checks())), {"late"})
        with self.subTest("outside a universe the command needs no universe"):
            plan = harness.LaunchPlan(broken={"typeahead": "it failed"})
            with self.assertRaisesRegex(LaunchRefused, "or run mv2 plugins disable typeahead, before"):
                harness.refuse_broken(plan, None)

    def test_a_plugin_whose_load_ends_as_the_launch_is_planned_refuses_it(self):
        """A launch stops waiting for a slow plugin, then asks which ones it is missing; a load that ended in between was
        neither in the launch nor missing, so its sandbox, say, was gone and nothing said so. It takes a busy machine."""
        real, active = loader.loading, loader.active
        still = "it is still loading: its import or register() has not finished; try again"
        late = "its load ended too late for this launch; try again"

        def ended(found):
            (self.work / f"{found.name}.release").touch()  # its load ends now
            until = time.monotonic() + 20
            while real(found) and time.monotonic() < until:
                time.sleep(0.01)
            return real(found)

        def gave_up(root, wait=None, patient=None):
            return active(root, wait=0)

        def ended_since(root, wait=None, patient=None):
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
                    release = self.work / f"{name}.release"  # its load goes on until the test ends it
                    held = (f"until = time.monotonic() + 30\nwhile time.monotonic() < until and "
                            f"not os.path.exists({str(release)!r}):\n    time.sleep(0.01)\n")
                    self.write_plugin(name, {"module": "plugin", "extends": extends, "permissions": ["harness.claude"]},
                                      {"plugin.py": "import os, time\n" + held + ending + "\n"})
                    self.enable(name)
                    with mock.patch.object(loader, "active", stops), mock.patch.object(loader, "loading", asked):
                        self.assertEqual(self.wrong(), {name: told} if told else {})
                    for entry in loader.entries(self.root):
                        ended(entry)
                    self.enable(name, False)

    def test_an_enabled_plugin_that_never_got_to_load_refuses_the_launches_it_may_be_in(self):
        """A plugin that is on but not installed, edited since it was trusted, not trusted, invalid, too new or broken
        is in no launch and no code of it runs, so only its manifest says which launches miss it, and whether it adds
        startup text to every agent (check_startup, 1.25); a break starts an agent without it and nothing says so, or
        stops agents of a harness it never touches."""
        launches = {"api": "1.23", "module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"]}
        body = {"plugin.py": "def register(mv): pass\n"}

        def edited(listed=True):
            path = self.write_plugin("guard", {**launches, "version": "1.0.0" if listed else "2.0.0"}, body)
            self.enable("guard")
            trust.trust(path)
            if listed:  # as mv2 plugins trust does, which makes mv2's copy
                plugins.entries(self.root)
            (path / "plugin.py").write_text("def register(mv): print('edited')\n")

        def untrusted(manifest=launches):  # as a cloned project brings it
            self.write_plugin("guard", manifest, body, where=self.root / "plugins")
            config.set_enabled(self.root, "guard", True)

        def invalid():
            (self.write_plugin("guard", launches, body) / "plugin.json").write_text("{")
            self.enable("guard")

        def made(manifest, files=body):
            def make():
                self.write_plugin("guard", manifest, files)
                self.enable("guard")
            return make

        def on_only(name):
            return lambda: config.set_enabled(self.root, name, True)

        broken, failed = {"plugin.py": "raise RuntimeError('x')\n"}, "it failed to load: RuntimeError: x"
        both = ("claude", "codex")
        texts = {"module": "plugin", "extends": ["bootstrap"]}
        # Those whose startup text every agent here would miss: told by the manifest, or not told, so counted.
        startup = {"not installed, mv2 doesn't know it", "edited, and mv2 has no copy of what was trusted", "invalid",
                   "broken, adds startup text", "not trusted, adds startup text"}
        for label, make, name, why, families, *more in (
                ("not installed, mv2 doesn't know it", on_only("guard"), "guard",
                 "it is on here but isn't installed", both),
                ("not installed, known to be Claude's", on_only("compaction"), "compaction",
                 "it is on here but isn't installed; run mv2 plugins install compaction", ("claude",)),
                ("edited", edited, "guard", "changed since it was trusted; review it, then run mv2 plugins trust guard",
                 ("claude",)),
                ("edited, and mv2 has no copy of what was trusted", lambda: edited(listed=False), "guard",
                 "changed since it was trusted; review it, then run mv2 plugins trust guard", both),
                ("not trusted", untrusted, "guard", "run mv2 plugins trust guard", ("claude",)),
                ("invalid", invalid, "guard", "plugin.json", both),
                ("too new", made({**launches, "api": "1.99"}), "guard", "needs plugin API 1.99; this mv2 has "
                 + ".".join(map(str, loader.API_VERSION)) + "; update mv2", ("claude",)),
                ("another major", made({**launches, "api": "2.0"}), "guard", "update mv2", ("claude",)),
                ("broken, names Claude", made(launches, broken), "guard", failed, ("claude",)),
                ("broken, older: its code may add to any", made({**launches, "api": "1.22"}, broken), "guard", failed,
                 both, "codex", "It names only claude, but it is written for plugin API 1.22, older than 1.23, so mv2 "
                                "can't tell which harnesses its code adds to and counts it for every one; update it"),
                ("broken, names no harness", made({"module": "plugin", "extends": ["launch"]}, broken), "guard",
                 failed, both),
                ("broken, adds to no launch", made({"module": "plugin", "extends": ["dashboard.action"]}, broken),
                 "guard", None, ()),
                ("broken, adds startup text", made(texts, broken), "guard", failed, ()),
                ("not trusted, adds startup text", lambda: untrusted(texts), "guard", "run mv2 plugins trust guard", ())):
            more_family, more = more or (None, None)
            with self.subTest(label):
                make()
                loader.reset()
                for family in both:
                    found = wrong(lambda: harness.launch_plan(harness.LaunchInfo(
                        self.root, "a", "w", "spawn", family, family, (2, 1, 334), True)))
                    self.assertEqual(set(found), {name} if family in families else set(), family)
                    if found:
                        self.assertIn(why, found[name])
                        self.assertEqual(bool(more) and more in found[name], family == more_family)
                        self.assertEqual("counts it for every one" in found[name], family == more_family)
                found = wrong(lambda: harness.check_startup(self.root))
                self.assertEqual(set(found), {name} if label in startup else set(), "startup text")
                if found and why:
                    self.assertIn(why, found[name])
                    self.assertTrue(found[name].startswith("it adds startup text to every agent"), found[name])
                config.set_enabled(self.root, name, False)
                for folder in (self.plugins_dir, self.root / "plugins"):
                    trust.forget(folder / "guard")
                    shutil.rmtree(folder / "guard", ignore_errors=True)
                loader.reset()

    def test_code_adds_only_to_the_harnesses_its_manifest_names(self):
        """Which launches a broken plugin belongs in is told by its manifest alone, so from 1.23 its code may add to no
        other harness; a break starts an agent without a broken plugin that would have been in it."""
        for api_version, permissions, works in (("1.23", ["harness.codex"], False), ("1.23", ["harness.claude"], True),
                                                ("1.23", [], True), ("1.23", ["agents.read"], True),
                                                ("1.22", ["harness.codex"], True)):
            with self.subTest(api=api_version, permissions=permissions):
                self.versions = getattr(self, "versions", 0) + 1
                self.write_plugin("guard", {"api": api_version, "module": "plugin", "extends": ["launch"],
                                            "permissions": permissions}, {
                    "plugin.py": "#" * self.versions + "\nfrom multiverse.plugins import api\ndef register(mv):\n"
                                 "    mv.launch.contribute('claude', lambda info: "
                                 "api.Contribution(environment={'A': '1'}))\n"})
                self.enable("guard")
                loader.reset()
                if works:
                    self.assertEqual(self.plan().environment, {"A": "1"})
                else:
                    with self.assertRaisesRegex(loader.PluginError, "claude.*doesn't name.*harness.claude"):
                        loader.load(self.entry("guard"))

    def test_a_plugin_held_below_its_least_access_refuses_and_says_how_to_grant_it(self):
        """A plugin that is on with less access than it can work with refuses the launches it would be in, and says what
        holds it back; one that can work with what it has is only held back; a break starts an agent whose plugin is
        on and does nothing (the user's decision of 2026-12-02)."""
        def put(minimum, **settings):
            self.write_plugin("guard", {"api": "1.13", "module": "plugin", "extends": ["launch"],
                                        "permissions": ["harness.claude"],
                                        "access": {"request": "act", "minimum": minimum, "why": "it guards"}},
                              {"plugin.py": "def register(mv):\n"
                                            "    mv.launch.contribute('claude', lambda info: None)\n"})
            (self.root / "plugins.json").write_text(json.dumps({"schema": 1, "enabled": {"guard": True}, **settings}))
            loader.reset()

        for label, settings, environment, hint in (
                ("its grant", {"access": {"guard": "observe"}}, {}, "mv2 plugins grant guard spend"),
                ("the universe's ceiling", {"access_ceiling": "observe"}, {}, "access_ceiling"),
                ("this process", {}, {"MV2_EFFECTS": "observe"}, "MV2_EFFECTS=observe")):
            with self.subTest("below its least: " + label), mock.patch.dict(os.environ, environment):
                put("spend", **settings)
                [(name, why)] = self.wrong().items()
                self.assertEqual((name, why.split(" (")[0]),
                                 ("guard", "it has observe access here and needs at least spend"))
                self.assertIn(hint, why)
        with self.subTest("it can work with what it has: held back, and the agent starts"):
            put("observe", access={"guard": "observe"})
            self.assertIn("it has observe access here; launch contributions need act", self.out(self.plan())["guard"])

    def test_a_damaged_plugins_json_refuses_every_launch_there_and_below(self):
        """Nobody can tell which plugins are on, or required, from a plugins.json that can't be used, so no agent starts
        there or in a universe below it; a break starts agents with every plugin off, and nothing looks wrong (the
        user's decision of 2026-12-02). A missing file is no damage: it means the defaults."""
        self.adds("guard", environment={"GUARD": "1"})
        below = self.subverse("below")
        file = self.root / "plugins.json"
        good = file.read_text()

        def launch(root, family="claude"):
            return harness.launch_plan(harness.LaunchInfo(root, "a", "w", "spawn", family, family, (2, 1, 334), True))

        def unreadable():
            file.write_text(good)
            file.chmod(0)

        def folder():
            file.unlink(missing_ok=True)
            file.mkdir()

        def link(target=self.work / "not-there"):
            file.unlink(missing_ok=True)
            file.symlink_to(target)

        def pipe():
            file.unlink(missing_ok=True)
            os.mkfifo(file)

        damage = {"cut off": (lambda: file.write_text(good[:-4]), "not valid JSON"),
                  "empty": (lambda: file.write_text(""), "not valid JSON"),
                  "not text": (lambda: file.write_bytes(b"\xff\xfe{"), "decode"),
                  "not an object": (lambda: file.write_text("[]"), "must be a JSON object"),
                  "a bad switch": (lambda: file.write_text('{"enabled": {"guard": "yes"}}'), "must be true or false"),
                  "too deep to read": (lambda: file.write_text('{"a":' * 100000), "not valid JSON"),
                  "not allowed to read it": (unreadable, "Permission denied"),
                  "a folder": (folder, "isn't a regular file"),
                  "a link to a file that isn't there": (link, "is a link to a file that isn't there"),
                  "a link to a folder": (lambda: link(self.root), "isn't a regular file"),
                  "a named pipe, which would be waited on": (pipe, "isn't a regular file")}
        for label, (make, why) in damage.items():
            make()
            loader.reset()
            for where, root in (("there", self.root), ("below", below)):
                for family in ("claude", "codex", "pi", "agy"):
                    with self.subTest(label, where=where, family=family), self.assertRaises(LaunchRefused) as caught:
                        launch(root, family)
                    text = str(caught.exception)
                    self.assertEqual((text.count(str(file)), why in text), (1, True), text)
                    self.assertIn("so the agent was not started", text)
                    self.assertIn("Fix the file, or move it away to start over, which turns off the plugins it listed",
                                  text)
            with self.subTest(label, who="doctor names the file, here and below"):
                for root in (self.root, below):
                    told = [problem for problem in plugins.problems(root) if str(file) in problem]
                    self.assertEqual((len(told), "no agent can start" in told[0]), (1, True), told)
            with self.subTest(label, who="mv2 plugins still lists, and never overwrites what it can't read"):
                plugins.listing(self.root)
                with self.assertRaises((ValueError, OSError)):
                    config.set_enabled(self.root, "guard", True)
            with self.subTest(label, who="every plugin off is a way to start"), \
                    mock.patch.dict(os.environ, {loader.SAFE_MODE: "off"}):
                self.assertEqual((launch(self.root).plugins, launch(below).plugins), ({}, {}))
            self.assertTrue(os.path.lexists(file))  # left as it was
            if file.is_dir() and not file.is_symlink():
                file.rmdir()
            else:
                if not file.is_symlink():
                    file.chmod(0o600)
                file.unlink()
        loader.reset()
        with self.subTest("a link to a file that is there is read as that file"):
            elsewhere = self.work / "switches.json"
            elsewhere.write_text(good)
            link(elsewhere)
            self.assertEqual(launch(self.root).environment, {"GUARD": "1"})
            with self.subTest("and the listing notices when that file goes"):
                self.assertTrue(plugins.entry(self.root, "guard").on)
                elsewhere.unlink()
                self.assertFalse(plugins.entry(self.root, "guard").on)
            file.unlink()
        with self.subTest("a missing file means the defaults, and commands work again"):
            for root in (self.root, below):
                launch(root)
            config.set_enabled(self.root, "guard", True)
            loader.reset()
            self.assertEqual(launch(self.root).environment, {"GUARD": "1"})
        with self.subTest("a universe is not stopped by one below it"):
            (below / "plugins.json").write_text("{")
            self.assertEqual(launch(self.root).environment, {"GUARD": "1"})
            with self.assertRaises(LaunchRefused):
                launch(below)

    def test_a_lost_connection_refuses_only_for_a_plugin_a_person_turned_on_and_that_needs_it(self):
        """When nobody turned the live connection off and a launch can't have it, a plugin that a person turned on, or
        requires, and that wants to be in it, refuses the launch; a break starts an agent without its sandbox or its
        compaction, or stops every agent whose connection fails over a plugin nobody chose (typeahead)."""
        lost = "this Claude Code is too old"

        class Checks(harness.LaunchChecks):
            connection_lost = lost

        why = f"it needs mv2's live connection, which this launch can't have: {lost}"
        folder = {"harnesses": {"claude": [{"dir": "x"}]}}
        bounded = {"harnesses": {"claude": [{"dir": "x", "min_version": "2.1.292"}]}}
        none = "return None"
        settings = "return api.Contribution(claude_settings={'x': 1}) if info.bridge else None"
        large = "return api.Contribution(claude_settings={'x': 'a' * 40000}) if info.bridge else None"
        variables = "return api.Contribution(environment={'A': '1'})"
        for label, extra, code, version, found in (
                ("a folder", folder, None, None, why),
                ("settings, only when connected", {}, settings, None, why),
                ("settings, always", {}, "return api.Contribution(claude_settings={'x': 1})", None, why),
                ("variables, which a plain launch takes", {}, variables, None, None),
                ("variables, only when connected", {}, variables + " if info.bridge else None", None, why),
                ("a variable more when connected", {}, "return api.Contribution(environment={'A': '1', 'B': '1'} "
                                                       "if info.bridge else {'A': '1'})", None, why),
                ("a variable that differs: it knows both", {}, "return api.Contribution(environment={'A': "
                                                               "str(info.bridge)})", None, None),
                ("a folder, and its code doesn't want to be in it", folder, none, None, None),
                ("a folder, and its code wants to", folder, "return api.Contribution(mode='x')", None, why),
                ("its code fails", folder, "raise ValueError('secret')", None,
                 "its launch contribution failed: ValueError (see its errors.log)"),
                ("it can't do its job", folder, "return api.Contribution(problem='off')", None, "off"),
                ("an answer too large", {}, large, None,
                 "its contribution's claude_settings must be at most 32 KiB"),
                ("a version nobody asked for", bounded, None, None, why),
                ("a version it fits", bounded, None, (2, 1, 334), why),
                ("a version it doesn't fit", bounded, None, (2, 1, 1), None)):
            with self.subTest(label):
                self.versions = getattr(self, "versions", 0) + 1
                self.write_plugin("guard", {
                    "permissions": ["harness.claude"], **extra,
                    **({"module": "plugin", "extends": ["launch"]} if code else {})},
                    {"x/f": "", "plugin.py": "#" * self.versions + "\nfrom multiverse.plugins import api\n"
                     f"def register(mv):\n    @mv.launch.contribute('claude')\n    def add(info):\n        {code}\n"})
                self.enable("guard")
                loader.reset()

                def plan(checks):
                    return harness.launch_plan(harness.LaunchInfo(
                        self.root, "a", "w", "spawn", "claude", "claude", version, False), checks=checks)

                self.assertEqual(wrong(lambda: plan(Checks())), {"guard": found} if found else {})
                if code is None or "raise" not in code and "problem" not in code and "40000" not in code:
                    self.assertEqual(wrong(lambda: plan(harness.LaunchChecks())), {})  # the person chose plain
                if label.startswith("settings, only"):  # what it would add when connected is used for nothing else
                    self.assertEqual(plan(harness.LaunchChecks()).claude_settings, {})
                if found == why:  # the person chose plain: the launch itself says what it misses
                    [said] = plan(harness.LaunchChecks()).record()["problems"]
                    self.assertTrue(said.startswith("plugin guard "), said)
                    self.assertIn("connection" if "always" not in label and extra == {} else "", said)
                elif found is None and version is None:
                    self.assertEqual(plan(harness.LaunchChecks()).problems, [])
        with self.subTest("what a person can do is one list"):
            class Fixes(Checks):
                connection_fixes = ("update Claude Code", "set settings.inbox_bridge to false to start without it")

            needs = "return api.Contribution(claude_settings={'x': 1}) if info.bridge else None"
            self.answers("guard", needs)
            loader.reset()
            start = "so the agent was not started: "
            one = ("Do one of these before starting the agent: update Claude Code; set settings.inbox_bridge to false to "
                   "start without it; ")
            at = f"mv2 -u {shlex.quote(str(self.root))} plugins disable"

            def refusal(checks):
                with self.assertRaises(LaunchRefused) as caught:
                    self.plan(checks, bridge=False)
                return str(caught.exception)
            self.assertEqual(refusal(Fixes()), f"Plugin guard can't be in this launch, {start}{why}. {one}run {at} guard")
            self.assertTrue(refusal(Checks()).endswith(f"{why}. Fix it, or run {at} guard, before starting the agent"))
            self.answers("second", needs)
            loader.reset()
            both = refusal(Fixes())
            self.assertEqual(both.count(lost), 1, both)
            they = why.replace("it needs", "they need")
            self.assertEqual(both, f"Plugins guard and second can't be in this launch, {start}{they}. "
                                   f"{one}turn them off with {at} guard and {at} second")
            self.answers("third", "raise ValueError('secret')")
            loader.reset()
            mixed = refusal(Fixes())
            self.assertIn(one, mixed)
            self.assertIn("Plugin third can't be in this launch", mixed)
            for name in ("second", "third"):
                self.enable(name, False)
            loader.reset()
        with self.subTest("a person turned it off with a flag: the note names the flag and the plugin"):
            class Off(harness.LaunchChecks):
                connection_off = "--safe-mode in harness.json's args"

            for code, start in (("return api.Contribution(environment={'A': '1'}) if info.bridge else None",
                                 "plugin guard is not all in this launch: it needs mv2's live connection"),
                                ("return api.Contribution(claude_settings={'x': 1})", "plugin guard was left out: ")):
                self.answers("guard", code)
                loader.reset()
                [said] = self.plan(Off(), bridge=False).problems
                self.assertTrue(said.startswith(start) and said.endswith("(turned off by --safe-mode in harness.json's "
                                                                         "args)"), said)
        with self.subTest("a harness that usually has no connection: nothing is said of what it would add"):
            class Usual(harness.LaunchChecks):
                connection_usual = False

            for code, informational in (
                    ("return api.Contribution(environment={'A': '1'}) if info.bridge else None", None),
                    ("return api.Contribution(claude_settings={'x': 1})", True)):
                self.answers("guard", code)
                loader.reset()
                plan = self.plan(Usual(), bridge=False)
                self.assertEqual((plan.problems, plan.plugins["guard"].get("informational")), ([], informational))
                self.assertEqual(len(self.plan(bridge=False).problems), 1)

            class LostAnyway(Usual):
                connection_lost = lost

            class OffAnyway(Usual):
                connection_off = "inbox_bridge false in harness.json"

            with self.subTest("and yet said, when a person turned it off by name"):
                [said] = self.plan(OffAnyway(), bridge=False).problems
                self.assertTrue(said.endswith("(turned off by inbox_bridge false in harness.json)"), said)
            with self.subTest("and yet lost, when a person asked for it"):
                self.assertEqual(self.wrong(LostAnyway(), bridge=False), {"guard": why})
        with self.subTest("what it answers as if connected is never the connected launch's answer"):
            self.answers("guard", "return api.Contribution(environment={'SEEN': str(info.version)}) if info.bridge "
                                  "else None")
            loader.reset()
            answers, plain = {}, harness.LaunchInfo(self.root, "a", "w", "spawn", "claude", "claude", None, False)
            for checks in (Checks(), harness.LaunchChecks()):  # nobody asks a plain Claude for its version
                wrong(lambda: harness.launch_plan(plain, checks=checks, answers=answers))
            self.assertEqual(self.plan(answers=answers).environment, {"SEEN": "(2, 1, 334)"})
        with self.subTest("it is told the version when the adapter knows it"):
            class Known(Checks):
                def connected_version(self):
                    return (2, 1, 1)

            self.answers("guard", "return api.Contribution(environment={'A': '1'}) if info.bridge and info.version "
                                  "and info.version >= (2, 1, 300) else None")
            loader.reset()
            plain = harness.LaunchInfo(self.root, "a", "w", "spawn", "claude", "claude", None, False)
            self.assertEqual(wrong(lambda: harness.launch_plan(plain, checks=Known())), {})
            Known.connected_version = lambda self: (2, 1, 334)
            self.assertEqual(wrong(lambda: harness.launch_plan(plain, checks=Known())), {"guard": why})
        with self.subTest("a connected launch has lost nothing"):
            self.assertEqual(self.wrong(Checks()), {})
        self.enable("guard", False)
        with mock.patch.object(config, "load", return_value=config.Config()):
            for label, required, chose in (("on only by default", {}, False), ("on by default, and required",
                                                                              {"typeahead": [self.root]}, True)):
                with self.subTest(label), mock.patch.object(requirements, "required_by", return_value=required):
                    self.assertIs(harness._person_chose(self.root, "typeahead"), chose)
            with self.subTest("who requires what can't be told"), mock.patch.object(
                    requirements, "required_by", side_effect=LaunchRefused("damaged")):
                self.assertTrue(harness._person_chose(self.root, "typeahead"))
        loader.reset()
        unread = harness.LaunchInfo(self.root, "a", "w", "spawn", "claude", "claude", None, True)
        with mock.patch.object(loader, "BUNDLED", Path(loader.__file__).parent / "builtin"):
            loader.reset()
            with self.subTest("the bundled typeahead, on by default: a note, and the agent starts"):
                for checks in (Checks(), harness.LaunchChecks()):
                    plan = self.plan(checks, bridge=False)
                    self.assertEqual((plan.plugins["typeahead"]["informational"], plan.problems), (True, []))
            with self.subTest("the same when the version can't be read"):
                plan = harness.launch_plan(unread)
                self.assertEqual((plan.plugins["typeahead"]["reason"], plan.plugins["typeahead"]["informational"],
                                  plan.problems, plan.claude_plugin_dirs),
                                 ("the harness version could not be read", True, [
                                     "plugin typeahead is not part of this launch: the harness version could not be "
                                     "read"], []))
            with self.subTest("turned on by a person: refused"):
                config.set_enabled(self.root, "typeahead", True)
                loader.reset()
                self.assertEqual(self.wrong(Checks(), bridge=False), {"typeahead": why})
            with self.subTest("turned on by a person, and the version can't be read: named before the plugin"):
                with self.assertRaises(harness.BrokenPlugins) as caught:
                    harness.launch_plan(unread)
                self.assertEqual(str(caught.exception), (
                    "mv2 could not read the version of the claude harness, so it can't tell whether plugin typeahead "
                    "fits, and the agent was not started. Check that its program answers --version and try again, or run "
                    f"mv2 -u {shlex.quote(str(self.root))} plugins disable typeahead, before starting the agent"))
                self.assertEqual(set(caught.exception.broken), {"typeahead"})
            with self.subTest("beside another broken plugin: each in its own words"):
                self.answers("bad", "raise ValueError('secret')")
                loader.reset()
                with self.assertRaisesRegex(LaunchRefused, "^mv2 could not read .*Plugin bad can't be in this launch"):
                    harness.launch_plan(unread)
            with self.subTest("no plugin depends on the version"):
                self.enable("bad", False)
                config.set_enabled(self.root, "typeahead", False)
                loader.reset()
                self.assertEqual(wrong(lambda: harness.launch_plan(unread)), {})

    def test_an_entry_a_plain_launch_never_takes_says_it_needs_the_bridge(self):
        """A plain Claude launch asks for no version and loads no plugin folder; a break there tells a person that a
        readable version could not be read, or loads a folder that has no mod to work with."""
        bridge = "needs mv2's bridge, which this launch does not use"
        unread = "the harness version could not be read"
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
                    def make():
                        return harness.launch_plan(harness.LaunchInfo(
                            self.root, "a", "worker", "spawn", family, family, version, connects))
                    if reason == unread:  # an enabled plugin that may fit: refused
                        self.assertEqual(wrong(make), {"guard": unread})
                        continue
                    plan = make()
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
        with self.subTest("a required plugin that is broken"):
            self.answers("alpha", "raise ValueError('secret')")
            loader.reset()
            error = refusal(harness.LaunchChecks())
            self.assertTrue(str(error).endswith(hint), str(error))
            self.assertEqual(set(error.broken), {"alpha"})
            self.adds("alpha", settings={"limit": 1})
            loader.reset()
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
        with self.subTest("one of its answers was no good: refused for that"), late():
            self.assertEqual(set(self.wrong(Checks())), {"alpha"})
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
        with self.subTest("held back by its access: no offer"):
            config.set_grant(self.root, "whole", "observe")
            loader.reset()
            plan = self.plan()
            self.assertEqual((set(plan.offers), plan.omitted), ({"other", "parts"}, {"whole"}))
            self.assertIn("plugin whole was left out: it has observe access here", plan.problems[0])

    def test_a_plugin_that_would_loosen_what_another_limits_refuses_the_launch(self):
        """When one plugin limits what an agent may do and another would loosen that, mv2 refuses the launch and names
        both, in any name order, whatever else they disagree on; a break starts the agent with the limits loosened
        (the user's decision of 2026-12-02)."""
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
                        f"Plugin X may loosen the limits plugin Y sets for this agent ({key}), so it was not "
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
                                ("one refused anyway", {"alpha": {"limit": "a"}, "beta": {"open": "b", "bad": True}})):
            with self.subTest("not refused for loosening", label=label):
                put(**settings)
                self.assertEqual(self.wrong(Checks()), {"beta": "the base refuses it"} if "anyway" in label else {})
        for limiting, other in (("alpha", "beta"), ("beta", "alpha")):
            with self.subTest("an error where one sets limits: refused, saying so", limiting=limiting):
                put(**{limiting: {"limit": "a"}, other: {"open": "b"}})
                checks = Checks()
                checks.error = KeyError("secret")
                with self.assertRaises(LaunchRefused) as caught:
                    self.plan(checks)
                self.assertEqual(str(caught.exception), (
                    f"mv2 could not check whether plugin {other} may loosen the limits plugin {limiting} sets for "
                    f"this agent (KeyError), so it was not started. Turn one of them off: mv2 plugins disable {other}, "
                    f"or mv2 plugins disable {limiting}"))
                self.assertEqual(checks.asked, ((limiting, other),))
        with self.subTest("an error where neither sets limits: nothing is asked, and nothing refused"):
            put(alpha={"open": "a"}, beta={"other": "b"})
            checks = Checks()
            checks.error = KeyError("secret")
            self.assertEqual((self.out(self.plan(checks)), checks.asked), ({}, ()))
        with self.subTest("a plugin whose limits can't be told is named alone, as one that can't be checked"):
            put(alpha={"open": "a"}, beta={"other": "b"})
            checks = Checks()
            checks.unreadable = "alpha"
            self.assertEqual(self.wrong(checks), {"alpha": "its launch contribution could not be checked: KeyError"})
            checks.unreadable, checks.error = None, KeyError("secret")
        with self.subTest("one plugin alone is never compared"):
            put(alpha={"limit": "a"})
            self.assertEqual(self.out(self.plan(checks)), {})

    def test_plugins_that_add_too_much_together_refuse_the_launch(self):
        """When the plugins of one launch together add more than a program can safely be started with, mv2 refuses
        the launch and says which plugins and what to do, in any name order, before the adapter's own check, while a
        plugin refused anyway doesn't count; a break starts nothing with an error about arguments, or refuses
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
            with self.subTest("one plugin answering in parts is held to its own limit, and named alone", of=label):
                for name in "abd":
                    add(name)
                add("c", variables=100)
                self.versions += 1
                self.write_plugin("a", {"module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"]}, {
                    "plugin.py": "#" * self.versions + "\nfrom multiverse.plugins import api\ndef register(mv):\n"
                                 + "".join(f"    mv.launch.contribute('claude', lambda info: "
                                           f"api.Contribution({kind}={one(n)!r}))\n" for n in range(4))})
                loader.reset()
                self.assertEqual(self.wrong(), {"a": f"its contribution's {kind} must be at most 32 KiB"})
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
        with self.subTest("plugins that disagree don't count toward the total"):
            for name in "abcd":
                add(name, settings=30000)
            for name in "cd":
                self.adds(name, settings={name: "s" * 30000, "both": name})
            loader.reset()
            self.assertEqual(self.wrong(), {("c", "d"): "they set both differently"})
        for label, kind, key, body in (("settings", "claude_settings", "x", 32 * 1024 - len('{"x": ""}')),
                                       ("variables", "environment", "X", 32 * 1024 - 1)):
            for more, out in ((0, {}), (1, {"a": f"its contribution's {kind} must be at most 32 KiB"})):
                with self.subTest("one plugin's limit, to the byte", of=label, more=more):
                    for name in "bcd":
                        add(name)
                    self.adds("a", **{"settings" if kind == "claude_settings" else kind: {key: "v" * (body + more)}})
                    loader.reset()
                    self.assertEqual(self.wrong(), out)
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
        with self.subTest("a plugin refused anyway doesn't count"):
            for name in "abcd":
                add(name, settings=30000)
            self.adds("d", settings={"d": "s" * 30000, "mine": 2})
            loader.reset()
            self.assertEqual(self.wrong(base_settings={"mine": 1}),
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
            self.assertEqual(set(self.wrong(Refusing()).values()),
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

    def test_an_adapters_checks_filter_first_and_bad_settings_name_only_their_own_plugin(self):
        """The adapter's checks see each plugin against what mv2 and the person set before plugins are compared; the
        person's settings are proved before any plugin's and refuse the launch when bad or out of time, and a plugin's
        bad or unchecked settings refuse it naming that plugin; a break starts an agent with settings the harness
        drops whole, or blames a plugin that is fine."""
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
        late = "its settings could not be checked in time; try again"
        bad = "Claude does not take these settings"
        together = "the harness does not take their settings together"
        rows = {
            "the adapter's check comes before the comparison": (Checks(never=("clash",)), {"clash": "not here"}),
            "one bad plugin costs only itself": (Checks(bad=[("two",)], never=("clash",)),
                                                 {"clash": "not here", "two": bad}),
            "bad only together": (Checks(bad=[("one", "two")], never=("clash", "three")),
                                  {"clash": "not here", "three": "not here", ("one", "two"): together}),
            "one bad and the rest bad together": (Checks(bad=[("three",), ("one", "two")], never=("clash",)),
                                                  {"clash": "not here", "three": bad, ("one", "two"): together}),
            "out of time at once": (Checks(slow=1, never=("clash",)),
                                    {"clash": "not here", "one": late, "two": late, "three": late}),
            "out of time while finding the bad one": (Checks(bad=[("one",)], slow=3, never=("clash",)),
                                                      {"clash": "not here", "one": bad, "two": late, "three": late}
                                                      )}
        for label, (checks, expected) in rows.items():
            with self.subTest(label):
                loader.reset()
                self.assertEqual(self.wrong(checks), expected)
                self.assertEqual(checks.seen[0], ())  # what the person set, first
        for label, base, message in (("bad", "settings.native_settings: fix it", "fix it"),
                                     ("out of time", harness.OutOfTime, "try again")):
            for off in (False, True):  # the person's settings are checked even with every plugin off
                with self.subTest("the person's own settings refuse the launch", base=label, off=off), \
                        mock.patch.dict(os.environ, {"MV2_PLUGINS": "off"} if off else {}), \
                        self.assertRaisesRegex(LaunchRefused, message):
                    self.plan(Checks(base=base))
        with self.subTest("an adapter's own bug refuses too, without its words"):
            class Broken(harness.LaunchChecks):
                def check(self, offer):
                    raise KeyError("secret")
            loader.reset()
            self.assertEqual(set(self.wrong(Broken()).values()),
                             {"its launch contribution could not be checked: KeyError"})

    def test_a_plugin_is_asked_once_per_mode_however_often_the_launch_is_prepared(self):
        """One launch asks each plugin once per mode and reuses the answer when it is prepared again, failures
        included; a break makes a plugin hand out a second one-time token, or run its work twice, on every launch
        through a service or with a fallback."""
        self.adds("tokens", environment={"TOKEN": "1"})
        answers = {}
        for bridge in (False, True, True, False):
            self.assertEqual(self.plan(bridge=bridge, answers=answers).environment, {"TOKEN": "1"})
        # Once for each mode, and once as if connected, for the plain launch to say what it misses.
        self.assertEqual(sorted((self.work / "tokens.asked").read_text().split()), ["False", "True", "True"])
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
            self.assertIn("its launch contribution failed", self.wrong(answers=answers)["broken"])
        self.assertEqual((self.work / "broken.asked").read_text().split(), ["x"])
        self.enable("broken", False)
        with self.subTest("planning changes no file: the plan may be one that never runs"):
            item = harness.item_path(self.root / "state" / "agents" / "a", "old")
            item.parent.mkdir(parents=True)
            item.write_text("x\n")
            self.plan(answers=answers)
            self.assertTrue(item.exists())

    def test_a_plugin_whose_settings_cannot_be_used_still_answers_its_capabilities(self):
        """A plugin with a damaged settings file isn't loaded, so nothing asks it. A break drops its line from mv2
        capabilities, and an agent that checks whether its compaction works is told nothing instead of why not."""
        for name, capability in (("guard", "guard"), ("other", "watching")):
            self.write_plugin(name, {"module": "plugin", "extends": ["capabilities"], "settings": {"version": 1}}, {
                "plugin.py": "from multiverse.plugins import api\ndef register(mv):\n"
                             f"    mv.capabilities.add('{capability}', lambda info: api.Capability('supported', 'fine'))\n"})
            self.enable(name)
        self.write_plugin("panel", {"module": "plugin", "extends": ["dashboard.action"], "settings": {"version": 1}},
                          {"plugin.py": "def register(mv): pass\n"})
        self.enable("panel")
        session = harness.SessionInfo(self.root, "a", "claude", "claude")

        def answers(taken=()):
            return {name: (state, why) for name, (state, why, _) in harness.capabilities(session, taken).items()}

        fine = {"guard": ("supported", "fine"), "watching": ("supported", "fine")}
        self.assertEqual(answers(), fine)
        folder = self.root / "plugin-settings"
        folder.mkdir(exist_ok=True)
        for text, why in (("[]", "must be a JSON object"), ("{", "not valid JSON"), ('{"schema": 99}', "schema")):
            for fresh, names in ((False, ("guard", "watching")), (True, ("guard", "other"))):  # not loaded: its own name
                with self.subTest(text, fresh_process=fresh):
                    for name in ("guard", "other", "panel"):
                        (folder / f"{name}.json").unlink(missing_ok=True)
                    loader.reset()
                    self.assertEqual(answers(), fine)  # loaded
                    for name in ("guard", "other", "panel"):
                        (folder / f"{name}.json").write_text(text)
                    if fresh:
                        loader.reset()
                    found = answers()
                    self.assertEqual(set(found), set(names))
                    for state, said in found.values():
                        self.assertEqual((state, "settings" in said, why in said), ("error", True, True), said)
                    self.assertNotIn("guard", answers(taken={"guard"}))  # core's names stay core's
        with self.subTest("an error only for the harnesses it names; unavailable for the rest"):
            self.write_plugin("guard", {"module": "plugin", "extends": ["capabilities"], "settings": {"version": 1},
                                        "permissions": ["harness.claude"]}, {"plugin.py": "def register(mv): pass\n"})
            for family, state in (("claude", "error"), ("codex", "unavailable")):
                loader.reset()
                other = harness.SessionInfo(self.root, "a", family, family)
                said = harness.capabilities(other, ())["guard"]
                self.assertEqual(said[0], state, family)
                self.assertEqual(said[1] == "guard is not for this harness", state == "unavailable", said)
        self.enable("guard", False)
        loader.reset()
        self.assertNotIn("guard", answers())  # off: it answers nothing, as when its settings are fine

    def test_plugins_off_is_said_where_plugins_would_add_to_a_custom_harness(self):
        """Under MV2_PLUGINS=off a custom harness's launch loses the plugins' status items and startup text, and only
        its record's problems reach spawn, resume and inspect: a break drops them with no word."""
        self.write_plugin("lined", {"module": "plugin", "extends": ["statusline"],
                                    "statusline": {"lined": {"claude": True, "tmux": True}}},
                          {"plugin.py": "def register(mv): pass\n"})
        self.write_plugin("texter", {"module": "plugin", "extends": ["bootstrap"]},
                          {"plugin.py": "def register(mv):\n    mv.bootstrap.line('hi')\n"})
        self.write_plugin("quiet", {"module": "plugin", "extends": ["dashboard.action"]},
                          {"plugin.py": "def register(mv): pass\n"})
        note = "MV2_PLUGINS=off: no plugin is in this launch"
        for on, said in ((("lined",), True), (("texter",), True), (("quiet",), False), ((), False)):
            with self.subTest(on=on):
                for name in ("lined", "texter", "quiet"):
                    self.enable(name, name in on)
                with mock.patch.dict(os.environ, {"MV2_PLUGINS": "off"}):
                    record = harness.status_items(self.root)
                self.assertEqual(record.get("problems", []), [note] if said else [])
                self.assertEqual(record["status_items"], [])
                self.assertNotIn("problems", harness.status_items(self.root))  # plugins on: nothing to say

    def test_a_launch_says_which_plugins_do_not_fit_the_version(self):
        """A plugin a person turned on that is for another version, and typeahead where the version can't be read, are
        left out of a launch that starts. Only the launch's problems reach spawn, resume and a waking send, so a break
        is noticed only by somebody who runs mv2 inspect."""
        from multiverse.display import notice_lines
        from multiverse.tools import inspect

        def plan(family, version, bridge=True):
            return harness.launch_plan(
                harness.LaunchInfo(self.root, "a", "worker", "spawn", family, family, version, bridge))

        def said(found):
            """What a launch prints, and what mv2 inspect prints: each reason once."""
            record = found.record()
            problems = record.get("problems", [])
            return problems, notice_lines(problems, inspect._plugin_facts(record))

        for family, entry in (("claude", {"dir": "x"}), ("codex", {"config": {"model_verbosity": "low"}}),
                              ("pi", {"extension": "x/f"}), ("agy", {"dir": "x"})):
            self.write_plugin("guard", {"permissions": [f"harness.{family}"],
                                        "harnesses": {family: [{**entry, "min_version": "9.0.0"}]}}, {"x/f": ""})
            self.enable("guard")
            loader.reset()
            note = f"plugin guard is not part of this launch: needs {family} 9.0.0 or newer; this is 8.0.0"
            with self.subTest("for another version", family=family):
                found = plan(family, (8, 0, 0))
                self.assertEqual(said(found), ([note], [note]))
                self.assertEqual((found.plugins["guard"]["informational"], found.omitted), (True, set()))
                self.assertEqual(said(plan(family, (9, 0, 0))), ([], []))
            with self.subTest("one entry of two fits", family=family):
                self.write_plugin("guard", {"permissions": [f"harness.{family}"], "harnesses": {family: [
                    {**entry, "min_version": "9.0.0"}, entry]}}, {"x/f": ""})
                loader.reset()
                self.assertEqual(said(plan(family, (8, 0, 0)))[0], [])
        with self.subTest("only the connection is missing, where a launch usually has none"):
            self.write_plugin("guard", {"permissions": ["harness.pi"], "harnesses": {"pi": [
                {"extension": "x/f", "needs_bridge": True}]}}, {"x/f": ""})
            loader.reset()

            class Usual(harness.LaunchChecks):
                connection_usual = False
            found = harness.launch_plan(harness.LaunchInfo(self.root, "a", "w", "spawn", "pi", "pi", (8, 0, 0), False),
                                        checks=Usual())
            self.assertEqual((found.problems, found.plugins["guard"]["informational"]), ([], True))
        with self.subTest("the connection a person turned off, and another version: said once"):
            self.write_plugin("guard", {"permissions": ["harness.pi"], "harnesses": {"pi": [
                {"extension": "x/f", "needs_bridge": True}, {"extension": "x/f", "min_version": "9.0.0"}]}}, {"x/f": ""})
            loader.reset()
            [problem] = plan("pi", (8, 0, 0), False).problems
            self.assertTrue(problem.startswith("plugin guard was left out: "), problem)
        bridge = "needs mv2's bridge, which this launch does not use"
        for label, values in (("a person turned it off", {"connection_off": "--safe-mode in args"}),
                              ("it can't be made", {"connection_lost": "too old"}), ("nobody said why", {})):
            with self.subTest("another version, and no connection either: both are said, once", connection=label):
                class Plain(harness.LaunchChecks):
                    def connected_version(self):
                        return (8, 0, 0)
                for key, value in values.items():
                    setattr(Plain, key, value)
                self.write_plugin("guard", {"permissions": ["harness.claude"], "harnesses": {"claude": [
                    {"dir": "x", "min_version": "9.0.0"}]}}, {"x/f": ""})
                loader.reset()
                found = harness.launch_plan(
                    harness.LaunchInfo(self.root, "a", "w", "spawn", "claude", "claude", None, False), checks=Plain())
                note = f"plugin guard is not part of this launch: needs claude 9.0.0 or newer; this is 8.0.0; {bridge}"
                self.assertEqual(said(found), ([note], [note]))
        with self.subTest("another version, where a launch usually has no connection"):
            self.write_plugin("guard", {"permissions": ["harness.pi"], "harnesses": {"pi": [
                {"extension": "x/f", "needs_bridge": True, "min_version": "9.0.0"}]}}, {"x/f": ""})
            loader.reset()
            found = harness.launch_plan(harness.LaunchInfo(self.root, "a", "w", "spawn", "pi", "pi", (8, 0, 0), False),
                                        checks=Usual())
            note = f"plugin guard is not part of this launch: needs pi 9.0.0 or newer; this is 8.0.0; {bridge}"
            self.assertEqual(said(found), ([note], [note]))
        self.enable("guard", False)
        with mock.patch.object(loader, "BUNDLED", Path(loader.__file__).parent / "builtin"):
            loader.reset()
            with self.subTest("typeahead, on only by default, and a version that can't be read"):
                note = "plugin typeahead is not part of this launch: the harness version could not be read"
                found = plan("claude", None)
                self.assertEqual(said(found), ([note], [note]))
                self.assertTrue(found.plugins["typeahead"]["informational"])
            with self.subTest("typeahead, on only by default, and an older version"):
                self.assertEqual(plan("claude", (2, 1, 1)).problems, [])
            with self.subTest("typeahead, turned on by a person, and an older version"):
                config.set_enabled(self.root, "typeahead", True)
                self.assertEqual(len(plan("claude", (2, 1, 1)).problems), 1)
        loader.reset()

    def test_a_launch_says_which_enabled_plugins_are_not_for_it(self):
        """Two launches start without a plugin that is on: one for another harness, and any with MV2_PLUGINS=off. Nothing
        else fails there, so a break leaves a person sure that the plugin is in it; a note that marks the plugin as
        skipped takes its status line away from the agents it isn't for."""
        from multiverse.tools import inspect
        families = ("claude", "codex", "pi", "agy")

        def plan(family, **values):
            return harness.launch_plan(
                harness.LaunchInfo(self.root, "a", "worker", "spawn", family, family, (9, 9), True), **values)

        def add(name, family, on=True, **manifest):
            code = (f"    @mv.launch.contribute('{family}')\n    def add(info):\n        return None\n" if family
                    else "    pass\n")
            self.write_plugin(name, {"module": "plugin", "api": "1.23", **manifest}, {
                "plugin.py": "def register(mv):\n" + code})
            if on:
                self.enable(name)

        for family in families:
            add(f"only-{family}", family, extends=["launch", "statusline"], permissions=[f"harness.{family}"],
                statusline={f"line-{family}": {"tmux": True}})
        add("panel", None, extends=["dashboard.action"])  # it has no part in any launch
        add("turned-off", "claude", on=False, extends=["launch"], permissions=["harness.claude"])
        plugins.set_required(self.root, "turned-off", True)  # core refuses for it, whatever is recorded
        self.write_plugin("folder", {"permissions": ["harness.claude"], "harnesses": {"claude": [{"dir": "x"}]}},
                          {"x/f": ""})
        self.enable("folder")
        self.write_plugin("broken", {"module": "plugin", "api": "1.23", "extends": ["launch"],
                                     "permissions": ["harness.claude"]}, {"plugin.py": "raise RuntimeError('broken')\n"})
        for family in families:
            self.enable("broken", family != "claude")  # on, it refuses the launches it is for
            loader.reset()
            found = plan(family)
            others = sorted([f"only-{other}" for other in families if other != family]
                            + (["folder", "broken"] if family != "claude" else []))
            with self.subTest("for another harness: in mv2 inspect, and nowhere else", family=family):
                record = found.record()
                facts = [line for line in inspect._plugin_facts(record) if "it adds only to" in line]
                its = {name: name.removeprefix("only-") if name.startswith("only-") else "claude" for name in others}
                self.assertEqual(facts, [f"plugin {name} is not part of this launch: it adds only to {its[name]} launches"
                                         for name in others])
                self.assertEqual((record.get("problems"), found.omitted), (None, set()))
                self.assertEqual(set(found.plugins) & set(others), set())  # adapters drop what a skipped one shows
                json.dumps(record)
            with self.subTest("its status line stays", family=family):
                self.assertEqual(sorted(item["name"] for item in found.status_items),
                                 sorted(f"line-{each}" for each in families))
            with self.subTest("MV2_PLUGINS=off: where the launch's own problems are", family=family), \
                    mock.patch.dict(os.environ, {"MV2_PLUGINS": "off"}):
                class Says(harness.LaunchChecks):
                    problems = ["the person's settings were not checked"]
                loader.reset()
                off = plan(family, checks=Says())
                self.assertEqual(off.problems, ["the person's settings were not checked",
                                                "MV2_PLUGINS=off: no plugin is in this launch"])
                self.assertEqual((off.record()["plugins"], off.error), ({}, None))
                (self.root / "plugins.json").rename(self.root / "kept")
                (self.root / "plugins.json").write_text("{")  # a damaged file still starts, and says it too
                loader.reset()
                self.assertEqual(plan(family).problems, ["MV2_PLUGINS=off: no plugin is in this launch"])
                (self.root / "kept").replace(self.root / "plugins.json")
            loader.reset()
        with self.subTest("a note that can't be written costs no plugin, and no launch"), mock.patch.object(
                harness, "_person_chose", side_effect=OSError("no disk")):
            loader.reset()
            found = plan("codex")
            self.assertEqual((found.error, found.elsewhere, found.plugins["only-codex"]["state"]), (None, {}, "loaded"))
        with self.subTest("never one for this harness, such as one turned on while the launch is planned"):
            real = harness.declared_items

            def turned_on(*args):
                add("late", "claude", extends=["launch"], permissions=["harness.claude"])
                loader.reset()
                loader.active(self.root)
                return real(*args)
            self.enable("broken", False)
            loader.reset()
            with mock.patch.object(harness, "declared_items", turned_on):
                self.assertNotIn("late", plan("claude").record()["plugins"])
            loader.reset()
            self.assertIn("late", plan("codex").record()["plugins"])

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
        self.assertEqual((plain.plugins["walls"].get("informational"), plain.omitted), (None, {"walls"}))
        self.assertIn("plugin walls was left out: it sets Claude settings", plain.problems[0])
        self.write_plugin("walls", {"module": "plugin", "extends": ["launch", "statusline"], "api": "1.13",
                                    "access": {"request": "act", "minimum": "observe"},
                                    "permissions": ["harness.claude"], "statusline": {"walls": {"claude": True}}},
                          {"plugin.py": (self.plugins_dir / "walls" / "plugin.py").read_text() + "\n# again\n"})
        loader.reset()
        self.assertEqual([item["name"] for item in self.plan().status_items], ["walls"])
        config.set_grant(self.root, "walls", "observe")
        held = self.plan()
        self.assertEqual(held.status_items, [])  # one left out shows no line
        self.assertNotIn("informational", held.plugins["walls"])
        self.assertNotIn("added", held.plugins["walls"])
        self.assertEqual(held.omitted, {"walls"})
        session = harness.SessionInfo(self.root, "a", "claude", "claude", plugins=record)
        self.assertEqual(session.native_settings, record["native_settings"])
        for damaged in (None, {}, {"native_settings": {"applied": "yes", "sha256": "x"}},
                        {"native_settings": {"applied": True, "sha256": 3}}):
            self.assertIsNone(harness.SessionInfo(self.root, "a", "claude", "claude", plugins=damaged).native_settings)

    def test_refuse_broken_names_refresh_only_when_template_would_update_named_files(self):
        """A launch refused over template-managed files names mv2 refresh --apply only for files refresh would really
        rewrite (not locally kept/conflicting files, missing root, unnamed files, or unread/lost/clashes), and keeps
        plugins disable intact so required-plugin hints still attach."""
        import shlex
        from multiverse.plugins import requirements
        from multiverse.store import write
        from multiverse.universe import templates

        tpl = self.work / "ref-tpl"
        write(tpl / "universe.json", {"schema": 1, "name": "ref-tpl", "workspace": ".."})
        write(tpl / "harnesses" / "claude" / "harness.json", {"schema": 2, "adapter": "claude", "settings": {}})
        write(tpl / "plugin-settings" / "compaction.json", {"schema": 2, "harnesses": {"claude": {"default": {"budget": 1}}}})
        scope = templates.create(self.work / "ref-proj" / ".multiverse", "ref-proj", str(tpl), self.work / "ref-proj")
        # Update both files in the template while leaving the universe untouched.
        write(tpl / "harnesses" / "claude" / "harness.json",
              {"schema": 2, "adapter": "claude", "settings": {"model": "claude-opus-5-5"}})
        write(tpl / "plugin-settings" / "compaction.json",
              {"schema": 2, "harnesses": {"claude": {"builder": {"model": "claude-sonnet-5-5"}, "default": {"budget": 1}}}})
        refresh_cmd = f"mv2 -u {shlex.quote(str(scope))} refresh --apply"
        disable_cmd = f"mv2 -u {shlex.quote(str(scope))} plugins disable compaction"
        claude_path = scope / "harnesses" / "claude" / "harness.json"
        comp_path = scope / "plugin-settings" / "compaction.json"

        with self.subTest("single broken plugin naming one updated file"):
            plan = harness.LaunchPlan(broken={"compaction": f"Model 'sonnet' is not allowed by {claude_path}"})
            with self.assertRaises(harness.BrokenPlugins) as caught:
                harness.refuse_broken(plan, scope)
            msg = str(caught.exception)
            self.assertIn(f"Fix it: {refresh_cmd} updates harnesses/claude/harness.json from the template; "
                          f"or run {disable_cmd}, before starting the agent", msg)

        with self.subTest("single broken plugin naming both updated files and required-plugin notice preserved"):
            reason = f"{comp_path}: harnesses.claude.builder: Model 'sonnet' is not allowed by {claude_path}"
            plan = harness.LaunchPlan(broken={"compaction": reason})
            with mock.patch.object(requirements, "required_by", return_value={"compaction": [scope]}):
                with self.assertRaises(harness.BrokenPlugins) as caught:
                    harness.refuse_broken(plan, scope)
            msg = str(caught.exception)
            self.assertIn(f"Fix it: {refresh_cmd} updates plugin-settings/compaction.json and "
                          f"harnesses/claude/harness.json from the template; or run {disable_cmd}, before starting", msg)
            self.assertIn("compaction is required here", msg)

        with self.subTest("two broken plugins produce one Fix each line"):
            plan = harness.LaunchPlan(broken={
                "alpha": f"{comp_path}: bad model",
                "beta": f"disallowed by {claude_path}",
            })
            with self.assertRaises(harness.BrokenPlugins) as caught:
                harness.refuse_broken(plan, scope)
            msg = str(caught.exception)
            self.assertIn(f"Fix each: {refresh_cmd} updates plugin-settings/compaction.json and "
                          f"harnesses/claude/harness.json from the template; or turn it off, before starting", msg)

        with self.subTest("unnamed file, other universe path, or root=None never hint refresh"):
            for target_root, reason in (
                (scope, "model 'sonnet' is not allowed"),
                (scope, f"Model 'sonnet' is not allowed by {self.work / 'other' / 'harnesses/claude/harness.json'}"),
                (None, f"Model 'sonnet' is not allowed by {claude_path}"),
            ):
                plan = harness.LaunchPlan(broken={"compaction": reason})
                with self.assertRaises(harness.BrokenPlugins) as caught:
                    harness.refuse_broken(plan, target_root)
                self.assertNotIn("refresh --apply", str(caught.exception))
                self.assertIn("Fix it, or run ", str(caught.exception))

        with self.subTest("unread, lost and clashes never hint refresh"):
            for plan in (
                harness.LaunchPlan(broken={"compaction": f"failed at {claude_path}"}, unread={"compaction": "claude"}),
                harness.LaunchPlan(broken={"compaction": f"it needs {claude_path}"},
                                   lost={"compaction": ["re-trust compaction"]}),
                harness.LaunchPlan(clashes=[(("alpha", "beta"), f"both touch {claude_path}")]),
            ):
                with self.assertRaises(harness.BrokenPlugins) as caught:
                    harness.refuse_broken(plan, scope)
                self.assertNotIn("refresh --apply", str(caught.exception))

        with self.subTest("locally edited conflicting file is omitted from refresh hint"):
            write(comp_path, {"schema": 2, "harnesses": {"claude": {
                "builder": {"model": "claude-opus-5-5"}, "default": {"budget": 999}}}})
            plan_only_comp = harness.LaunchPlan(broken={"compaction": f"{comp_path}: bad setting"})
            with self.assertRaises(harness.BrokenPlugins) as caught:
                harness.refuse_broken(plan_only_comp, scope)
            self.assertNotIn("refresh --apply", str(caught.exception))
            self.assertIn("Fix it, or run ", str(caught.exception))
            plan_both = harness.LaunchPlan(broken={"compaction": f"{comp_path}: disallowed by {claude_path}"})
            with self.assertRaises(harness.BrokenPlugins) as caught:
                harness.refuse_broken(plan_both, scope)
            msg = str(caught.exception)
            self.assertIn(f"Fix it: {refresh_cmd} updates harnesses/claude/harness.json from the template; or run ", msg)
            self.assertNotIn("plugin-settings/compaction.json and", msg)
