"""Plugins at launch: the identity a launch's first preparation sees, and the exit the runner records for them."""
from dataclasses import replace
import contextlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from multiverse.harnesses.types import CommandSpec, ModelCheck
from multiverse.plugins import config, loader
from multiverse.runtime import lifecycle, rpc, runner
from multiverse.store import read, write
from multiverse.universe import agents
from test_native_backends import NativeBackendTest


class PluginLaunchTest(NativeBackendTest):
    """The native backends fixture, with a plugin that subscribes to agent events."""

    def setUp(self):
        home = tempfile.TemporaryDirectory(prefix="mv2-plugin-home-", dir="/tmp")
        self.addCleanup(home.cleanup)
        plugins = Path(home.name) / "plugins" / "watcher"
        plugins.mkdir(parents=True)
        (plugins / "plugin.json").write_text(json.dumps({
            "schema": 1, "name": "watcher", "version": "0.1.0", "api": "1.1", "module": "plugin",
            "extends": ["events", "capabilities"], "events": ["agent.*"]}))
        (plugins / "plugin.py").write_text(  # one capability of its own, and one that claims a core name
            "from multiverse.plugins import api\n"
            "def register(mv):\n"
            "    mv.capabilities.add('watching', lambda info: api.Capability('supported', mechanism='watch'))\n"
            "    mv.capabilities.add('spawn', lambda info: api.Capability('unavailable', 'a plugin may not answer'))\n")
        environment = {key: value for key, value in os.environ.items() if key != "MV2_PLUGINS"}
        environment.update(HOME=home.name, MV2_PLUGIN_PATH=str(plugins.parent))
        self.enterContext(patch.dict(os.environ, environment, clear=True))
        loader.reset()
        self.addCleanup(loader.reset)
        super().setUp()
        config.set_enabled(self.root, "watcher", True)
        # The base template's compaction.json turns the bundled compaction plugin on; these tests are about watcher.
        config.set_enabled(self.root, "compaction", False)

    def contexts(self, **start):
        self.adapter.calls.clear()
        parent = {"MV2_AGENT_ID": "parent-agent", "MV2_LAUNCH_ID": "parent-launch", "MV2_TMUX_SOCKET": "/parent.sock",
                  "MV2_UNIVERSE": "/parent", "MV2_RUN_DIR": str(self.work / "caller-run"),
                  "AMBIENT_SETTING": "kept"}
        expected_run = (agents.runtime(self.directory)['run_directory'] if start.get('resume')
                        else parent['MV2_RUN_DIR'])
        with patch.dict(os.environ, parent), patch.object(lifecycle, "_cli_path", return_value="/opt/mv2/bin/mv2"):
            result = lifecycle.start(self.root, socket_path="/parent.sock", **start)
        self.assertEqual(result['runtime']['run_directory'], expected_run)
        self.addCleanup(shutil.rmtree, Path("/tmp") / ("mv2-native-" + result["runtime"]["launch_id"]), True)
        return result, [call[-1] for call in self.adapter.calls if call[0] in ("spawn", "resume")]

    def expected(self, result):
        directory = agents.directory(self.root, result["id"])
        return {"MV2_UNIVERSE": str(self.root), "MV2_AGENT_ID": result["id"], "MV2_AGENT_DIR": str(directory),
                "MV2_LAUNCH_ID": result["runtime"]["launch_id"], "MV2_CLI": "/opt/mv2/bin/mv2", "MV2_PYTHON": sys.executable}

    def exits(self):
        from multiverse.plugins import events
        return [event for event in events.read(self.root, 0)[0]
                if (event.get("agent") or {}).get("id") == self.result["id"] and event["type"] == "agent.exited"]

    def run_once(self, popen, event=None):
        """The runner's exit code and the agent.exited events it recorded, run once on the agent's launch."""
        write(self.directory / "runtime.json", self.facts)
        write(self.directory / "launches" / self.launch / "request.json", self.request)
        launch, proxy = self.fallback_fixture(False, False)
        before = len(self.exits())
        with patch.object(runner.sys, "argv", ["runner", str(launch)]), \
             patch.object(rpc, "LaunchProxy", return_value=proxy), \
             patch.object(runner, "process_started", return_value=None), \
             patch.object(runner.subprocess, "Popen", **popen), \
             patch("multiverse.terminal.tmux.owned", return_value=(self.backend, "%1")), \
             patch.object(runner, "launch_diagnostic", return_value={}), \
             (patch.object(lifecycle, "_event", event) if event else contextlib.nullcontext()):
            code = runner.main()
        return code, self.exits()[before:]

    def test_first_preparation_sees_the_target_agents_identity(self):
        """The new agent's MV2_AGENT_ID, MV2_LAUNCH_ID, MV2_UNIVERSE and MV2_AGENT_DIR reach the adapter's first
        preparation on spawn, resume and a plain command, not the parent agent's; fragile because that preparation
        runs in the parent's process, which carries the parent's identity."""
        original = self.adapter.command

        def bridge(context):
            return replace(original(context), environment={'MV2_AGENT_ID': 'spoofed-agent', 'PATH': '/wrong'})

        for start in ({"name": "target-spawn", "harness": "service-test"}, {"resume": self.result["id"]}):
            with self.subTest(start=start):
                if "resume" in start:
                    write(self.directory / "runtime.json", {**agents.runtime(self.directory), "state": "stopped"})
                with patch.object(self.adapter, 'supports_launch_effort', True, create=True), \
                        patch.object(self.adapter, 'check_model', return_value=ModelCheck(ok=True), create=True), \
                        patch.object(self.adapter, 'command', side_effect=bridge):
                    result, contexts = self.contexts(**start, model='fixture-model', effort='high')
                first, final = contexts[0], contexts[-1]
                self.assertEqual(len(contexts), 2)  # a service launch is prepared twice, as before
                self.assertEqual(result['effort'], 'high')
                for context in (first, final):
                    self.assertEqual(context.effort, 'high')
                    for key, value in self.expected(result).items():
                        self.assertEqual(context.environment[key], value, key)
                    self.assertTrue(context.environment["PATH"].startswith("/opt/mv2/bin" + os.pathsep))
                # The first preparation also sees the ambient environment; the final one, as before, the child's.
                self.assertEqual(first.environment["AMBIENT_SETTING"], "kept")
                self.assertEqual(final.environment["TEST_NATIVE_HOME"], str(self.work / "storage"))
                self.assertNotIn("TEST_NATIVE_HOME", final.plain_environment)
                self.assertNotIn("MV2_TMUX_SOCKET", first.environment)
                self.assertEqual(final.environment["MV2_TMUX_SOCKET"], self.terminal["socket"])
                request = read(agents.directory(self.root, result["id"]) / "launches" / result["runtime"]["launch_id"]
                               / "request.json")
                for key, value in self.expected(result).items():
                    self.assertEqual(request["env"][key], value, key)
                self.assertEqual(request["env"]["MV2_TMUX_SOCKET"], self.terminal["socket"])
                self.assertEqual(request["env"]["TEST_NATIVE_HOME"], str(self.work / "storage"))
                self.assertTrue(request["env"]["PATH"].startswith("/opt/mv2/bin" + os.pathsep))
        with self.subTest("a plain command is prepared once"):
            def plain(context):
                return CommandSpec((sys.executable, "-c", "pass"))
            with patch.object(self.adapter, "command", side_effect=plain):
                result, contexts = self.contexts(name="target-plain", harness="service-test")
            [only] = contexts
            for key, value in self.expected(result).items():
                self.assertEqual(only.environment[key], value, key)
            self.assertNotIn("MV2_TMUX_SOCKET", only.environment)

    def test_core_capability_keys_win_over_a_plugins(self):
        """A plugin adds capabilities of its own, but one that claims a core name (spawn) never replaces core's
        answer; a break goes unnoticed: a plugin then quietly tells agents and the dashboard that mv2 can't spawn."""
        from multiverse.runtime import native
        found = native.capabilities(self.root, self.result["id"])
        self.assertEqual(found["watching"]["state"], "supported")
        self.assertEqual(found["watching"]["mechanism"], "watch")
        self.assertEqual(found["spawn"]["state"], "supported")  # core's, not the plugin's "unavailable"

    def test_inspect_says_why_a_plugin_was_left_out_of_the_launch(self):
        """Plugin problems and modes must remain visible without changing harness mode or repeating legacy fallback
        text; fragile because older records lack modes and damaged optional entries must not break inspection."""
        from multiverse.tools import inspect
        why = "plugin picky was left out: its settings cannot be used: level must be 1 or 2"
        original = self.adapter.command
        outcome = 'guard: without optional guard'
        for name, fallback, modes, shown in (
            ("plain", None, None, []),
            ("bridged", "bridge note; " + why, None, []),
            ("mode", "harness fallback", [{"plugin": "guard", "mode": "without optional guard"}], [outcome]),
            ("bad-modes", None, {"plugin": "guard", "mode": "not a list"}, []),
            ("mixed-modes", None, [None, "bad", {}, {"plugin": 3, "mode": "bad"},
                                   {"plugin": "guard", "mode": []}, {"plugin": "", "mode": "bad"},
                                   {"plugin": "guard", "mode": ""},
                                   {"plugin": "guard", "mode": "without optional guard"},
                                   {"plugin": "guard", "mode": "without optional guard"}], [outcome]),
        ):
            with self.subTest(name):
                def command(context):
                    made = original(context)
                    mode = {**(made.native_mode or {}), "fallback_reason": fallback} if fallback else made.native_mode
                    return replace(made, native_mode=mode, plugins={
                        "plugins": {"picky": {"version": "1.0.0", "state": "skipped", "reason": why[29:]}},
                        "status_items": [], "problems": [why], **({"modes": modes} if modes is not None else {})})
                with patch.object(self.adapter, "command", side_effect=command):
                    result = lifecycle.start(self.root, name="picky-" + name, harness="service-test")
                self.addCleanup(shutil.rmtree, Path("/tmp") / ("mv2-native-" + result["runtime"]["launch_id"]), True)
                text = inspect.cli_run(self.root, agent=result["id"])
                self.assertEqual(text.count(why), 1, text)
                self.assertIn("Note: " + (fallback or why), text.splitlines())  # plain: its own line
                found = inspect.cli_run(self.root, agent=result["id"], json=True)
                repeated = bool(fallback and why in fallback)
                expected = ([] if repeated else [why]) + shown
                self.assertEqual(found.get("notices", []), expected)
                for line in shown:
                    self.assertEqual(text.count(line), 1)
                    self.assertIn("Note: " + line, text.splitlines())
                    self.assertLess(text.index(why), text.index(line))
                self.assertEqual(found["fallback"], fallback)
                self.assertNotIn("without optional guard", found["mode"])
        with self.subTest("one that only doesn't fit, and a value kept from the harness"):
            def command(context):
                return replace(original(context), plugins={"status_items": [], "plugins": {
                    "walls": {"state": "skipped", "reason": "needs a connection", "informational": True},
                    "tidy": {"state": "loaded", "overridden": [{"key": "effort", "by": "the harness"}, "bad", {}, {"key": 3, "by": "x"},
                                                           {"key": "x"}, {"key": "x", "by": " "}]},
                    "old": {"state": "skipped", "reason": "unmarked"}, "damaged": 3}})
            with patch.object(self.adapter, "command", side_effect=command):
                result = lifecycle.start(self.root, name="picky-misfit", harness="service-test")
            self.addCleanup(shutil.rmtree, Path("/tmp") / ("mv2-native-" + result["runtime"]["launch_id"]), True)
            self.assertEqual(inspect.cli_run(self.root, agent=result["id"], json=True).get("notices"), [
                "plugin tidy: effort kept from the harness",
                "plugin walls is not part of this launch: needs a connection"])

    def test_old_status_items_go_with_the_launch_that_runs(self):
        """A launch clears the status-line items it doesn't declare, once the runner has settled on the connected or
        the plain plan, and never outside the agent's own folder; a break loses a plugin's line, shows an old one as
        if it were current, or deletes somebody else's files, and nothing says so."""
        from dataclasses import replace
        from multiverse.plugins import agent_files
        items = self.directory / agent_files.ITEMS

        def fill():
            items.mkdir(exist_ok=True)
            for name in ("main", "plain", "old"):
                (items / f"{name}.txt").write_text("from an earlier launch\n")

        def left():
            return sorted(path.stem for path in items.glob("*.txt"))

        def record(name):
            return {"plugins": {}, "status_items": [{"name": name, "plugin": "watcher"}, "bad", {"name": 3}]}

        with self.subTest("preparing a launch clears nothing: the runner may still choose the plain plan"):
            fill()
            write(self.directory / "runtime.json", {**agents.runtime(self.directory), "state": "stopped"})
            original = self.adapter.command
            with patch.object(self.adapter, "command", side_effect=lambda context: replace(
                    original(context), plugins=record("main"),
                    fallback=CommandSpec((sys.executable,), plugins=record("plain")))):
                self.contexts(resume=self.result["id"])
            self.assertEqual(left(), ["main", "old", "plain"])
        self.request = read(self.directory / "launches" / self.launch / "request.json")
        self.facts = {**self.facts, "plugins": record("main")}
        fixture = self.fallback_fixture
        for label, connects, kept in (("the connected plan runs", True, ["main"]),
                                      ("the plain plan runs", False, ["plain"]),
                                      ("a newer launch took over", "replaced", ["main", "old", "plain"])):
            with self.subTest(label):
                fill()
                process = Mock(pid=123)
                process.poll.return_value = process.wait.return_value = 0

                def prepared(*arguments):
                    launch, proxy = fixture(*arguments)
                    request = read(launch / "request.json")
                    request["fallback"]["plugins"] = record("plain")
                    write(launch / "request.json", request)
                    if connects:
                        proxy.start.side_effect = None
                    if connects == "replaced":
                        proxy.start.side_effect = lambda: write(self.directory / "runtime.json", {
                            **self.facts, "launch_id": "replacement", "child_start_claimed": True})
                    return launch, proxy

                started = []

                def popen(*arguments, **keywords):
                    started.append(left())  # cleared before the program can write its own
                    return process

                with patch.object(self, "fallback_fixture", side_effect=prepared), \
                        (self.assertRaisesRegex(SystemExit, "^0$") if connects == "replaced"
                         else contextlib.nullcontext()):
                    self.run_once({"side_effect": popen})
                if connects == "replaced":
                    self.assertEqual(started, [])
                    self.assertEqual(left(), kept)
                else:
                    self.assertEqual(started, [kept])
        with self.subTest("damaged records clear nothing"):
            for damaged in (None, {}, [], {"status_items": 3}, {"status_items": None}, {"status_items": "damaged"},
                            {"status_items": {"name": "main"}}):
                with self.subTest(record=damaged):
                    fill()
                    agent_files.remove_stale_items(self.directory, damaged)
                    self.assertEqual(left(), ["main", "old", "plain"])
        with self.subTest("one that can't be removed doesn't keep the rest, and only item files go"):
            fill()
            (items / "folder.txt").mkdir()
            (items / "note.md").write_text("x")
            agent_files.remove_stale_items(self.directory, record("main"))
            self.assertEqual(sorted(path.name for path in items.iterdir()), ["folder.txt", "main.txt", "note.md"])
        shutil.rmtree(items)
        elsewhere = self.work / "elsewhere"
        elsewhere.mkdir()
        with self.subTest("a linked file: the link goes, the file it points to stays"):
            fill()
            (elsewhere / "theirs.txt").write_text("theirs\n")
            (items / "linked.txt").symlink_to(elsewhere / "theirs.txt")
            (items / "dangling.txt").symlink_to(elsewhere / "nothing.txt")
            agent_files.remove_stale_items(self.directory, record("main"))
            self.assertEqual(sorted(path.name for path in items.iterdir()), ["main.txt"])
            self.assertEqual((elsewhere / "theirs.txt").read_text(), "theirs\n")
        with self.subTest("a declared linked file: both stay, and neither changes"):
            (items / "linked.txt").symlink_to(elsewhere / "theirs.txt")
            agent_files.remove_stale_items(self.directory, record("linked"))
            self.assertTrue((items / "linked.txt").is_symlink())
            self.assertEqual((elsewhere / "theirs.txt").read_text(), "theirs\n")
        shutil.rmtree(items)
        for label, link in (("a linked items folder", items), ("a linked agent folder", self.work / "linked-agent")):
            with self.subTest(label):
                target = elsewhere / label.replace(" ", "-")
                inside = target if link == items else target / agent_files.ITEMS
                inside.mkdir(parents=True)
                (inside / "theirs.txt").write_text("theirs\n")
                link.symlink_to(target, target_is_directory=True)
                agent_files.remove_stale_items(self.directory if link == items else link, record("main"))
                self.assertTrue((inside / "theirs.txt").exists())
                link.unlink()
        with self.subTest("nothing there, and nothing made"):
            agent_files.remove_stale_items(self.directory / "gone", record("main"))
            self.assertFalse((self.directory / "gone").exists())

    def test_each_launch_records_one_exit(self):
        """Each launch records exactly one agent.exited with the right state however the runner ends; a break goes
        unnoticed because core never reads the journal, while plugins that react to exits fire twice or never."""
        self.request = read(self.directory / "launches" / self.launch / "request.json")
        process = Mock(pid=123)
        process.poll.return_value = process.wait.return_value = 0
        with self.subTest("the child exits"):
            code, exits = self.run_once({"return_value": process})
            self.assertEqual(code, 0)
            self.assertEqual(len(exits), 1)
            self.assertEqual(exits[0]["data"], {"state": "stopped", "exit_code": 0, "reason": None})
            self.assertEqual(exits[0]["launch"], self.launch)
        with self.subTest("the harness never starts"):
            code, exits = self.run_once({"side_effect": OSError("no such harness")})
            self.assertEqual(code, 1)
            self.assertEqual(len(exits), 1)
            self.assertEqual(exits[0]["data"]["state"], "failed")
            self.assertIsNone(exits[0]["data"]["exit_code"])
            self.assertIn("no such harness", exits[0]["data"]["reason"])
            self.assertEqual(exits[0]["launch"], self.launch)
        with self.subTest("an exception after the exit was recorded"):
            real_event = lifecycle._event

            def then_fail(agent_dir, kind, *args, **kwargs):
                real_event(agent_dir, kind, *args, **kwargs)
                if kind == "agent.exited":
                    raise RuntimeError("cleanup failed after the exit was recorded")
            _, exits = self.run_once({"return_value": process}, then_fail)
            self.assertEqual(len(exits), 1)


def load_tests(test_loader, tests, pattern):
    """Only this module's own tests: the imported fixture's tests run in test_native_backends."""
    suite = unittest.TestSuite()
    for name in test_loader.getTestCaseNames(PluginLaunchTest):
        if name in PluginLaunchTest.__dict__:
            suite.addTest(PluginLaunchTest(name))
    return suite
