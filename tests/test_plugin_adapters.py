"""Harness adapters applying plugin launch plans: Claude and Pi here; Codex in its own tests."""
import json
import os
from pathlib import Path
import shutil
import sys
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse import harnesses
from multiverse.harnesses.types import LaunchContext, LaunchRefused, SessionHandle
from multiverse.plugins import loader, trust
from multiverse.plugins.testing import PluginTestCase
from multiverse.store import read, write

GUARD = """
from multiverse.plugins import api

def register(mv):
    @mv.launch.contribute("claude")
    def claude(info):
        return api.Contribution(environment={"MV2_GUARD": "1"},
                                claude_settings={"hooks": {"PreCompact": [{"hooks": [{"type": "command", "command": "guard"}]}]}},
                                problem=None if info.version >= (2, 1, 335) else "Launched without guard: Claude too old",
                                mode=None if info.version >= (2, 1, 335) else "without guard")
"""


class PluginLaunchTest(PluginTestCase):
    bundled = True  # the bundled typeahead is part of what Claude launches load

    def setUp(self):
        super().setUp()
        self.agent_dir = self.root / "state" / "agents" / str(uuid4())
        self.agent_dir.mkdir(parents=True)
        self.write_plugin("pi-tools", {"permissions": ["harness.pi"], "harnesses": {"pi": [
            {"extension": "pi/tools.ts"}, {"extension": "pi/bridged.ts", "needs_bridge": True}]}})
        self.write_plugin("guard", {"module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"],
                                    "harnesses": {"claude": [{"dir": "claude", "min_version": "2.1.290"}]}},
                          {"plugin.py": GUARD, "claude/commands/hello.md": "Say hello."})  # a Claude folder that exists
        # The base template's compaction.json turns the bundled compaction plugin on; these tests are about
        # typeahead, guard and pi-tools.
        self.enable("compaction", on=False)

    def bridge(self, on):
        path = self.root / "harnesses" / "pi" / "harness.json"
        data = read(path)
        data.setdefault("settings", {})["inbox_bridge"] = on
        write(path, data)

    def spawn(self):
        values = {"name": "worker", "agent_id": self.agent_dir.name, "session_id": "", "bootstrap": "b",
                  "bootstrap_json": '"b"', "task": "--literal task", "agent_dir": str(self.agent_dir),
                  "harness_dir": str(self.root / "harnesses" / "pi"),
                  "session_file": str(self.agent_dir / "session.jsonl"), "bootstrap_file": "/launch/bootstrap.md",
                  "task_file": "/launch/task.md", "workspace": str(self.work), "model": "",
                  "control_socket": "/tmp/owned/rpc.sock"}
        return harnesses.load(self.root, "pi").spawn(LaunchContext("spawn", values, resume_prompt="--hello"))

    def resume(self, prompt=None):
        session_file = self.agent_dir / "session.jsonl"
        native = str(uuid4())
        session_file.write_text(json.dumps({"type": "session", "id": native}) + "\n")
        values = {"name": "worker", "agent_id": self.agent_dir.name, "session_id": native, "bootstrap": "b",
                  "bootstrap_json": '"b"', "task": prompt or "", "agent_dir": str(self.agent_dir),
                  "harness_dir": str(self.root / "harnesses" / "pi"), "session_file": str(session_file),
                  "bootstrap_file": "/launch/bootstrap.md", "task_file": "/launch/task.md", "workspace": str(self.work),
                  "model": "", "control_socket": "/tmp/owned/rpc.sock"}
        session = SessionHandle(self.agent_dir.name, "pi", str(self.work), native_id=native,
                                session_file=str(session_file))
        return harnesses.load(self.root, "pi").resume(session, LaunchContext("resume", values, resume_prompt=prompt))

    def launch(self, bridge=None, version=(2, 1, 336)):
        path = self.root / "harnesses" / "claude" / "harness.json"
        data = read(path)
        data["settings"].pop("inbox_bridge", None)
        if bridge is not None:
            data["settings"]["inbox_bridge"] = bridge
        write(path, data)
        values = {"name": "worker", "agent_id": self.agent_dir.name, "session_id": str(uuid4()), "bootstrap": "b",
                  "bootstrap_json": '"b"', "task": "--literal task", "agent_dir": str(self.agent_dir),
                  "harness_dir": "/h", "session_file": "", "bootstrap_file": "", "task_file": "",
                  "workspace": str(self.work), "model": "", "control_socket": str(self.work / "inbox.sock")}
        with patch("multiverse.harnesses.claude.claude_version", return_value=version) as probe:
            command = harnesses.load(self.root, "claude").spawn(LaunchContext("spawn", values))
        return command, probe

    def test_a_discovery_failure_never_stops_a_launch_and_a_bad_environment_does(self):
        """Claude and Pi launches, bridge on or off, still start, and say so, when plugin discovery raises, and a
        plugin's unusable environment refuses the launch; a break goes unnoticed because suites run with healthy
        plugins, and when it breaks no agent can start, or one starts without its plugins and nothing says so."""
        self.enable("guard")
        self.enable("pi-tools")
        with patch.object(loader, "active", side_effect=RuntimeError("discovery failed")):
            for bridge in (True, False):
                with self.subTest("claude", bridge=bridge):
                    command, _ = self.launch(bridge=bridge)
                    self.assertEqual(command.plugins["error"],
                                     "plugins were left out of this launch: RuntimeError: discovery failed")
                    self.assertEqual(command.plugins["problems"], [command.plugins["error"]])
                    self.assertEqual(command.argv.count("--plugin-dir"), 1 if bridge else 0)
                with self.subTest("pi", bridge=bridge):
                    self.bridge(bridge)
                    command = self.spawn()
                    self.assertNotIn("pi/tools.ts", " ".join(command.argv))
                    self.assertIn("discovery failed", command.plugins["error"])
        with self.subTest("an environment value no process can take"):
            self.write_plugin("nul", {"module": "plugin", "extends": ["launch"]}, {
                "plugin.py": "from multiverse.plugins import api\n"
                             "def register(mv): mv.launch.contribute('pi', lambda info: api.Contribution("
                             "environment={'NUL_VALUE': 'a\\x00b'}))\n"})
            self.enable("nul")
            with self.assertRaisesRegex(LaunchRefused, "Plugin nul .*environment variable 'NUL_VALUE'"):
                self.spawn()

    def test_a_trusted_copy_that_is_gone_refuses_spawn_resume_and_wake(self):
        """Every launch asks the planner, a wake too, while another copy of the plugin is there to be used instead; a
        break starts agents without what the person trusted, and only in one kind of launch."""
        name, entry = "wall", {"permissions": ["harness.pi"], "harnesses": {"pi": [{"extension": "pi/wall.ts"}]}}
        folder = self.write_plugin(name, entry, {"pi/wall.ts": "// own"}, where=self.root / "plugins")
        self.write_plugin(name, entry, {"pi/wall.ts": "// stand-in"}, where=self.home / ".multiverse" / "plugins")
        trust.trust(folder)
        self.enable(name)
        launches = {"spawn": self.spawn, "resume": self.resume, "wake": lambda: self.resume("wake up")}
        for label, launch in launches.items():
            with self.subTest(label, copy="there"):
                self.assertIn("wall.ts", " ".join(launch().argv))
        shutil.rmtree(folder)
        for label, launch in launches.items():
            with self.subTest(label, copy="gone"), self.assertRaisesRegex(LaunchRefused, f"wall.*{folder}, is gone"):
                loader.reset()
                launch()

    def test_pi_plugin_extensions_go_before_the_prompt(self):
        """Pi plugin --extension flags go before -- on spawn, resume and wake, and no plugin leaves argv unchanged;
        fragile because each path builds argv separately, and a prompt like --wake up placed before -- is parsed by
        Pi as a flag."""
        tools = str((self.plugins_dir / "pi-tools" / "pi" / "tools.ts").resolve())
        bridged = str((self.plugins_dir / "pi-tools" / "pi" / "bridged.ts").resolve())
        for on in (False, True):
            with self.subTest("no plugin leaves argv unchanged", bridge=on):
                self.bridge(on)
                command = self.spawn()
                self.enable("pi-tools")
                with_plugin = self.spawn()
                self.enable("pi-tools", on=False)
                self.assertEqual(self.spawn().argv, command.argv)
                self.assertEqual(command.plugins, {"plugins": {}, "status_items": []})
                # Claude's typeahead is on only by default; one a person turned on is noted.
                self.enable("guard")
                loader.reset()
                self.assertEqual(self.spawn().plugins["plugins"], {"guard": {
                    "version": "0.1.0", "state": "skipped", "informational": True,
                    "reason": "it adds only to claude launches"}})
                self.enable("guard", False)
                loader.reset()
                self.assertNotEqual(with_plugin.argv, command.argv)
        self.enable("pi-tools")
        with self.subTest("plain and bridged spawns"):
            self.bridge(False)
            plain = self.spawn()
            self.assertEqual(plain.argv[:3], (plain.argv[0], "--extension", tools))
            self.assertNotIn(bridged, plain.argv)
            self.assertIsNone(plain.control_endpoint)
            self.assertEqual(plain.plugins["plugins"]["pi-tools"], {
                "version": "0.1.0", "state": "loaded", "added": ["pi_extensions"],
                "unfit": ["needs mv2's bridge, which this launch does not use"]})
            self.bridge(True)
            command = self.spawn()
            own = str(harnesses.PACKAGES / "pi" / "extension.ts")
            self.assertEqual(command.argv[1:7], ("--extension", own, "--extension", tools, "--extension", bridged))
            self.assertEqual(command.plugins["plugins"]["pi-tools"], {"version": "0.1.0", "state": "loaded",
                                                                      "added": ["pi_extensions"]})
            if "--" in command.argv:
                self.assertLess(command.argv.index(bridged), command.argv.index("--"))
            self.assertEqual(command.control_endpoint.address, "/tmp/owned/rpc.sock")
        for bridge in (False, True):
            for prompt in (None, "--wake up"):
                with self.subTest("resume and wake", bridge=bridge, prompt=prompt):
                    self.bridge(bridge)
                    command = self.resume(prompt)
                    self.assertIn(tools, command.argv)
                    if "--" in command.argv:
                        self.assertLess(command.argv.index(tools), command.argv.index("--"))
                        self.assertEqual(command.argv[command.argv.index("--") + 1:], (prompt,))

    def test_plain_claude_launches_load_no_plugin_directory_and_probe_no_version(self):
        """Bridged Claude launches get plugin dirs and settings merged beside mv2's own, and a plugin's own problem
        refuses them, while plain launches get none of theirs (only mv2's own grant of the agent's folder) and never
        probe the version; fragile because plain is the fallback for Claudes that cannot take these flags and is
        rarely exercised."""
        self.enable("guard")
        with self.subTest("bridged"):
            command, _ = self.launch()
            directories = [command.argv[index + 1] for index, item in enumerate(command.argv) if item == "--plugin-dir"]
            # In plugin-name order, after the mod.
            self.assertEqual(directories[1:], [str((self.plugins_dir / "guard" / "claude").resolve()),
                                               str(harnesses.PACKAGES.parent / "plugins" / "builtin" / "typeahead"
                                                   / "claude")])
            settings = json.loads(command.argv[command.argv.index("--settings") + 1])
            self.assertEqual(settings["crossSessionInbound"], "accept")
            self.assertEqual(settings["hooks"]["PreCompact"][0]["hooks"][0]["command"], "guard")
            self.assertEqual(command.environment["MV2_GUARD"], "1")
            self.assertEqual(command.environment["CLAUDE_CODE_ENABLE_FUNCTION_HOOKS"], "1")
            self.assertEqual(command.native_mode["mode"], "bridge")
        with self.subTest("a plugin that can't do its job refuses the launch, in its words"):
            with self.assertRaisesRegex(LaunchRefused,
                                        "Plugin guard .*: Launched without guard: Claude too old. Fix it"):
                self.launch(version=(2, 1, 334))
        with self.subTest("plain"):
            command, probe = self.launch(bridge=False)
            probe.assert_not_called()
            self.assertNotIn("--plugin-dir", command.argv)
            settings = json.loads(command.argv[command.argv.index("--settings") + 1])
            # mv2's own grant of the agent's folder (it replaced --add-dir), and nothing of a plugin's or the bridge's.
            self.assertEqual(settings, {"permissions": {"additionalDirectories": [str(self.agent_dir)]}})
            self.assertEqual(sum(item == "--settings" or item.startswith("--settings=") for item in command.argv), 1)
            self.assertEqual(command.plugins["plugins"]["guard"]["state"], "skipped")
            self.assertEqual(command.plugins["plugins"]["typeahead"]["state"], "skipped")
            self.assertNotIn("MV2_GUARD", command.environment)  # all of guard is left out, its contribution too
            old, _ = self.launch(version=(2, 1, 270))  # auto falls back to plain on an old Claude
            self.assertEqual(old.native_mode["mode"], "plain")
            self.assertNotIn("--plugin-dir", old.argv)

    def test_agy_plugin_dirs_and_contributions_stay_before_prompt(self):
        """Antigravity plugin --add-dir entries and launch contributions apply in both bridged and plain launches
        before --prompt-interactive=..., honor needs_bridge and version bounds, and block ANTIGRAVITY_* spoofing."""
        self.write_plugin("agy-pack", {
            "module": "plugin", "extends": ["launch"], "permissions": ["harness.agy"],
            "harnesses": {"agy": [
                {"dir": "agy/common", "min_version": "1.5.20"},
                {"dir": "agy/bridged", "needs_bridge": True},
            ]},
        }, {
            "plugin.py": (
                "from multiverse.plugins import api\n"
                "def register(mv):\n"
                "    @mv.launch.contribute('agy')\n"
                "    def agy(info):\n"
                "        return api.Contribution(environment={'MV2_AGY_PACK': '1', 'MV2_AGY_PACK_BRIDGE': '1' if info.bridge else '0'})\n"
            ),
        })
        self.write_plugin("agy-spoof", {"module": "plugin", "extends": ["launch"]}, {
            "plugin.py": (
                "from multiverse.plugins import api\n"
                "def register(mv):\n"
                "    mv.launch.contribute('agy', lambda info: api.Contribution("
                "environment={'ANTIGRAVITY_CSRF_TOKEN': 'forged'}))\n"
            ),
        })
        self.enable("agy-pack")
        common = str((self.plugins_dir / "agy-pack" / "agy" / "common").resolve())
        bridged = str((self.plugins_dir / "agy-pack" / "agy" / "bridged").resolve())
        launch_dir = self.agent_dir / "launches" / "l1"
        launch_dir.mkdir(parents=True)

        def spawn_agy(bridge, version=(1, 5, 20), environment=None):
            path = self.root / "harnesses" / "agy" / "harness.json"
            data = read(path)
            if bridge is None:
                data.setdefault("settings", {}).pop("inbox_bridge", None)
            else:
                data.setdefault("settings", {})["inbox_bridge"] = bridge
            write(path, data)
            values = {
                "name": "worker", "agent_id": self.agent_dir.name, "session_id": "", "bootstrap": "b",
                "bootstrap_json": '"b"', "task": "do task", "agent_dir": str(self.agent_dir),
                "launch_dir": str(launch_dir), "harness_dir": str(self.root / "harnesses" / "agy"),
                "session_file": "", "bootstrap_file": str(launch_dir / "AGENTS.md"),
                "task_file": "", "workspace": str(self.work), "model": "gemini-4-neon",
                "control_socket": str(self.work / "agy.sock"),
            }
            with patch("multiverse.harnesses.agy.agy_version", return_value=version):
                return harnesses.load(self.root, "agy").spawn(
                    LaunchContext("spawn", values, environment=environment),
                )

        plain = spawn_agy(False)
        self.assertIn(common, plain.argv)
        self.assertNotIn(bridged, plain.argv)
        self.assertEqual(plain.argv[-1], "--prompt-interactive=do task")
        self.assertLess(plain.argv.index(common), len(plain.argv) - 1)
        self.assertEqual(plain.environment["MV2_AGY_PACK"], "1")
        self.assertEqual(plain.environment["MV2_AGY_PACK_BRIDGE"], "0")
        self.enable("agy-spoof")
        with self.assertRaisesRegex(LaunchRefused, "Plugin agy-spoof .*'ANTIGRAVITY_CSRF_TOKEN'"):
            spawn_agy(False)
        self.enable("agy-spoof", False)
        self.assertEqual(plain.plugins["plugins"]["agy-pack"]["unfit"],
                         ["needs mv2's bridge, which this launch does not use"])

        live = spawn_agy(True)
        self.assertIn(common, live.argv)
        self.assertIn(bridged, live.argv)
        self.assertEqual(live.argv[-1], "--prompt-interactive=do task")
        self.assertLess(live.argv.index(bridged), len(live.argv) - 1)
        self.assertEqual(live.environment["MV2_AGY_PACK_BRIDGE"], "1")
        self.assertEqual(live.plugins["plugins"]["agy-pack"]["added"], ["agy_add_dirs", "environment"])

        older_bridged = spawn_agy(True, version=(1, 5, 17))
        self.assertNotIn(common, older_bridged.argv)
        self.assertIn(bridged, older_bridged.argv)

        # Auto fallback to plain (older agy or corrupt personal settings) refuses when a person-enabled
        # plugin has a needs_bridge entry, and succeeds plain (with bridge=False) once that plugin is off.
        with self.assertRaisesRegex(LaunchRefused, "Plugin agy-pack .*live connection.*1\\.4\\.0"):
            spawn_agy(None, version=(1, 4, 0))
        bad_home = self.work / "bad-agy-home"
        bad_settings = bad_home / ".gemini" / "antigravity-cli" / "settings.json"
        bad_settings.parent.mkdir(parents=True)
        bad_settings.write_text("{not valid json")
        with self.assertRaisesRegex(LaunchRefused, "Plugin agy-pack .*live connection.*settings\\.json"):
            spawn_agy(None, environment={"HOME": str(bad_home), "PATH": os.environ["PATH"]})

        self.enable("agy-pack", False)
        self.write_plugin("agy-plain", {
            "module": "plugin", "extends": ["launch"], "permissions": ["harness.agy"],
            "harnesses": {"agy": [{"dir": "agy/common", "min_version": "1.5.20"}]},
        }, {
            "plugin.py": (
                "from multiverse.plugins import api\n"
                "def register(mv):\n"
                "    @mv.launch.contribute('agy')\n"
                "    def agy(info):\n"
                "        return api.Contribution(environment={'MV2_AGY_PLAIN_BRIDGE': '1' if info.bridge else '0'})\n"
            ),
        })
        self.enable("agy-plain")
        plain_common = str((self.plugins_dir / "agy-plain" / "agy" / "common").resolve())
        auto_fallback = spawn_agy(None, version=(1, 4, 0))
        self.assertEqual(auto_fallback.native_mode["mode"], "plain")
        self.assertNotIn(bridged, auto_fallback.argv)
        self.assertNotIn(plain_common, auto_fallback.argv)
        self.assertNotIn("MV2_AGY_PLAIN_BRIDGE", auto_fallback.environment)

        corrupt_fallback = spawn_agy(None, environment={"HOME": str(bad_home), "PATH": os.environ["PATH"]})
        self.assertEqual(corrupt_fallback.native_mode["mode"], "plain")
        self.assertIn(plain_common, corrupt_fallback.argv)
        self.assertNotIn(bridged, corrupt_fallback.argv)
        self.assertEqual(corrupt_fallback.environment["MV2_AGY_PLAIN_BRIDGE"], "0")
