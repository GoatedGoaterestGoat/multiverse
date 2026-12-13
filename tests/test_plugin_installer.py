"""mv2 plugins install, update and remove: plugins fetched from local git repositories and folders (never the
network), shown before they're placed, pinned at their content, and removed only where the installer put them."""
import contextlib
import json
import os
import shlex
import shutil
import time
from pathlib import Path
import subprocess
import sys
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse import plugins
from multiverse.plugins import config, installer, loader, trust
from multiverse.plugins.testing import PluginTestCase
from multiverse.store import read
from multiverse.tools import plugins as tool

CODE = "def register(mv):\n    pass\n"


class InstallerTest(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.repository = self.work / "notes-repo"
        self.git("init", "--quiet", "--initial-branch=main", str(self.repository), cwd=self.work)
        self.commit({"plugins/notes/plugin.json": self.manifest(), "plugins/notes/plugin.py": CODE,
                     "README.md": "tools\n"}, "first")
        self.git("tag", "v1.0")
        self.url = self.repository.resolve().as_uri()

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                              cwd=cwd or self.repository, check=True, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL).stdout.strip()

    def manifest(self, version="1.0.0", **fields):
        return json.dumps({"schema": 1, "name": "notes", "version": version, "api": "1.0", "module": "plugin",
                           **fields})

    def commit(self, files, message):
        for relative, text in files.items():
            path = self.repository / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", message)
        return self.git("rev-parse", "HEAD")

    def staging(self):
        base = trust.user_directory() / installer.STAGING
        return sorted(child.name for child in base.iterdir()) if base.is_dir() else []

    def state(self, name="notes"):
        loader.reset()
        return plugins.entry(self.root, name).state

    def test_an_install_runs_only_what_the_person_saw_and_pins_it(self):
        """A plugin is placed only after a preview, from exactly its files, and changed files never run; else unseen code runs."""
        source = f"{self.url}@v1.0#plugins/notes"
        with mock.patch.dict(os.environ, {"MV2_AGENT_ID": "x"}), self.assertRaisesRegex(plugins.PluginError,
                                                                                       "Only the person"):
            plugins.install_preview(source)
        shown = plugins.install_preview(source)
        self.assertEqual((shown["name"], shown["follows"], shown["ref"], shown["path"], shown["placement"]),
                         ("notes", "tag", "v1.0", "plugins/notes", "personal"))
        self.assertEqual(shown["runs"]["python"], ["plugin.py"])
        target = trust.user_directory() / "plugins" / "notes"
        self.assertFalse(target.exists())  # nothing placed before the yes
        with self.subTest("the staged files changed after they were shown"):
            (trust.user_directory() / installer.STAGING / shown["key"] / "plugin" / "plugin.py").write_text("x = 1\n")
            with self.assertRaisesRegex(plugins.PluginError, "changed after they were shown"):
                plugins.install_confirm(shown["key"])
            self.assertFalse(target.exists())
        result = tool.run(self.root, plugin_action="install", name=source)
        self.assertEqual((result["result"], result.get("needs_yes")), (None, True))  # no terminal: no yes
        result = tool.run(self.root, plugin_action="install", name=source, yes=True)["result"]
        self.assertEqual((result["name"], Path(result["target"])), ("notes", target))
        self.assertEqual(self.staging(), [])
        self.assertEqual(trust._records()[str(target.resolve())].get("events"),
                         sorted(json.loads((target / "plugin.json").read_text()).get("events", [])))  # for the journal
        self.enable("notes")
        self.assertEqual(self.state(), "on")
        listed = {item["name"]: item for item in plugins.listing(self.root, wait=0)}["notes"]
        self.assertEqual((listed["install"]["source"], listed["install"]["follows"]), (source, "tag"))
        self.assertNotEqual(Path(loader.load(plugins.entry(self.root, "notes")).manifest.directory).resolve(),
                            target.resolve())  # it runs from a copy of exactly the pinned bytes
        (target / "plugin.py").write_text(CODE + "# edited\n")
        self.assertEqual(self.state(), "changed")
        alias = {"MV2_PLUGIN_PATH": os.pathsep.join([str(target), os.environ["MV2_PLUGIN_PATH"]])}
        with mock.patch.dict(os.environ, alias):  # found through a path naming it, and listed there
            plugins.listing(self.root, wait=0)
            self.assertEqual(trust.state(target), "changed")  # approves no edit: only the person's trust does
        with self.assertRaisesRegex(ValueError, "mv2 plugins remove"):
            tool.run(self.root, plugin_action="untrust", name="notes")  # would unpin it, not stop it
        tool.run(self.root, plugin_action="trust", name="notes")  # the person approves the edit
        self.assertEqual(self.state(), "on")
        with self.subTest("a folder"):
            folder = self.write_plugin("jot", {"module": "plugin"}, {"plugin.py": CODE}, where=self.work / "src")
            done = tool.run(self.root, plugin_action="install", name=str(folder), yes=True)["result"]
            self.assertEqual((done["name"], done["commit"]), ("jot", None))

    def test_the_install_command_a_refusal_names_works_without_a_checkout(self):
        """A refused launch names one install command. In a pip-installed mv2, with no submodules, it must work too."""
        shipped = read(Path(plugins.__file__).with_name("known.json"))["plugins"]
        modules = (Path(__file__).resolve().parents[1] / ".gitmodules").read_text()
        for name, known in shipped.items():
            self.assertIn(f"path = plugins/{name}\n\turl = {known['url']}\n", modules)  # what a checkout fetches
        self.commit({"plugin.json": self.manifest(), "plugin.py": CODE}, "at the top")
        listed = {"notes": {"families": ("claude",), "legacy": "notes.json", "url": self.url}}
        config.set_enabled(self.root, "notes", True)
        with mock.patch.object(loader, "CHECKOUT", None), mock.patch.object(plugins, "KNOWN", listed):
            [problem] = [line for line in plugins.problems(self.root) if "notes" in line]
            command = "mv2 plugins install notes"
            self.assertIn(command, problem)
            done = tool.run(self.root, plugin_action="install", name=command.split()[-1], yes=True)
            self.assertEqual((done["result"]["name"], self.state()), ("notes", "on"))
            self.assertIn("notes is already on in this universe.", tool.text("install", done))
            self.assertEqual(plugins.problems(self.root), [])
            with self.subTest("at a ref"):
                shown = installer.parse("notes@v1.0#plugins/notes")
                self.assertEqual(shown.text(), f"{self.url}@v1.0#plugins/notes")
            with self.subTest("a folder of that name here is that folder"), contextlib.chdir(self.work):
                (self.work / "notes").mkdir()
                self.assertEqual(installer.parse("notes").kind, "folder")
            with self.subTest("an unknown name"), self.assertRaisesRegex(installer.InstallError, "neither a folder"):
                installer.parse("unheard-of")

    def test_an_update_asks_only_when_what_it_can_do_changes(self):
        """An update asks only when what the plugin can do changes; a wrong rule slips new powers past the person."""
        tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", yes=True)
        two = self.commit({"plugins/notes/plugin.py": CODE + "# two\n"}, "code only")
        shown = plugins.update_preview("notes")
        self.assertEqual((shown["ask"], shown["commit"], len(shown["update"]["changes"])), (False, two, 1))
        plugins.install_cancel(shown["key"])
        updated = tool.run(self.root, plugin_action="update", name="notes")
        self.assertEqual(updated["result"]["commit"], two)
        self.assertIn("code only", tool.text("update", updated))  # the commits it brought, though nothing asked
        self.assertTrue(tool.run(self.root, plugin_action="update", name="notes")["preview"]["update"]["same"])
        self.commit({"plugins/notes/plugin.json": self.manifest("2.0.0", permissions=["agents.read"])}, "reads agents")
        asked = tool.run(self.root, plugin_action="update", name="notes")
        self.assertEqual((asked["result"], asked["preview"]["update"]["powers_changed"]), (None, ["permissions"]))
        self.assertEqual(installer.Place().records()["notes"]["commit"], two)  # nothing changed without the yes
        self.assertEqual(tool.run(self.root, plugin_action="update", name="notes", yes=True)["result"]["version"],
                         "2.0.0")
        with self.subTest("a tag install follows the newest tag"):
            tool.run(self.root, plugin_action="remove", name="notes")
            tool.run(self.root, plugin_action="install", name=f"{self.url}@v1.0#plugins/notes", yes=True)
            self.git("tag", "v1.10")
            newest = plugins.update_preview("notes")
            plugins.install_cancel(newest["key"])
            self.assertEqual(newest["ref"], "v1.10")
        with self.subTest("a commit install names where to go"):
            tool.run(self.root, plugin_action="remove", name="notes")
            tool.run(self.root, plugin_action="install", name=f"{self.url}@{two[:10]}#plugins/notes", yes=True)
            with self.assertRaisesRegex(plugins.PluginError, "pinned to commit"):
                plugins.update_preview("notes")
        with self.subTest("a version this mv2 can't load is never taken, and the one that works stays"):
            tool.run(self.root, plugin_action="remove", name="notes")
            tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", yes=True)
            self.enable("notes")
            kept = installer.Place().records()["notes"]["commit"]
            self.commit({"plugins/notes/plugin.json": self.manifest("3.0.0", api="1.99")}, "needs a newer mv2")
            why = "notes 3.0.0 needs plugin API 1.99; this mv2 has .*; update mv2"
            with self.assertRaisesRegex(plugins.PluginError, f"notes was not updated: {why}"):
                tool.run(self.root, plugin_action="update", name="notes", yes=True)
            self.assertEqual((installer.Place().records()["notes"]["commit"], self.state()), (kept, "on"))
            tool.run(self.root, plugin_action="remove", name="notes")
            with self.assertRaisesRegex(plugins.PluginError, f"Nothing was installed: {why}"):
                tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", yes=True)
        self.assertEqual(self.staging(), [])

    def test_a_failed_install_leaves_nothing_behind(self):
        """Each failed fetch installs nothing and leaves nothing staged; a half-placed plugin could load unseen code."""
        self.commit({"links/notes/plugin.json": self.manifest(), "links/notes/plugin.py": CODE}, "links")
        os.symlink("/etc/hosts", self.repository / "links/notes/hosts")
        self.commit({}, "a link")
        hand = self.write_plugin("jot", {}, {}, where=trust.user_directory() / "plugins")
        self.write_plugin("pathy", {}, {})  # on MV2_PLUGIN_PATH
        for case, source, message in (
                ("no repository", (self.work / "nothing").as_uri(), "git could not fetch"),
                ("no such ref", f"{self.url}@v9#plugins/notes", "no tag, branch or commit named v9"),
                ("no such folder", f"{self.url}#plugins/gone", "no folder plugins/gone"),
                ("not a plugin", self.url, "isn't a plugin"),
                ("a link inside", f"{self.url}#links/notes", "symbolic link"),
                ("outside the repository", f"{self.url}#../x", "inside the repository"),
                ("a command URL", "ext::sh -c touch% /tmp/pwned", "neither a folder here nor a git URL"),
                ("an option", "--upload-pack=touch /tmp/pwned", "not a git URL or a folder"),
                ("a folder there already", str(self.write_plugin("jot", {}, {}, where=self.work / "other")),
                 "already there and wasn't installed"),
                ("a name another source has", str(self.write_plugin("pathy", {}, {}, where=self.work / "other")),
                 "a path plugin named pathy is already at")):
            with self.subTest(case):
                with self.assertRaisesRegex(plugins.PluginError, message):
                    plugins.install_preview(source)
                self.assertEqual(self.staging(), [])
                self.assertEqual(installer.Place().records(), {})
        self.assertTrue((hand / "plugin.json").is_file())  # a plugin placed by hand is left alone

    def test_remove_takes_only_what_the_installer_placed_and_says_what_is_left(self):
        """Remove takes only the installer's folder, record and pin and lists what stays; a wrong one deletes a hand-placed plugin."""
        self.write_plugin("jot", {}, {}, where=trust.user_directory() / "plugins")
        with self.assertRaisesRegex(plugins.PluginError, "wasn't installed by mv2 plugins install"):
            plugins.remove_installed("jot", self.root)
        self.commit({"plugins/notes/plugin.json": self.manifest(
            secrets={"token": {"label": "Token"}}, python={"requirements": "requirements.txt"}),
            "plugins/notes/requirements.txt": f"tinypkg==1.0 --hash=sha256:{'a' * 64}\n"}, "a secret, a package")
        installed = tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", here=True,
                             yes=True)
        self.assertIn("  from ", tool.text("install", installed))  # --yes still shows what it installed
        done = installed["result"]
        target = self.root / "plugins" / "notes"
        self.assertEqual((Path(done["target"]), done["placement"]), (target, "universe"))
        self.enable("notes")
        self.assertEqual(self.state(), "on")  # trusted at what was installed
        (self.root / "plugin-settings").mkdir(exist_ok=True)
        (self.root / "plugin-settings" / "notes.json").write_text("{}\n")
        tool.run(self.root, plugin_action="secret", name="notes", level="token", secret_value="s3cret")
        from multiverse.plugins import manifest as manifests, packages
        folder = packages.folder(manifests.load(target))
        folder.mkdir(parents=True)  # as if its packages were installed
        with mock.patch.dict(os.environ, {"MV2_AGENT_ID": "x"}), self.assertRaisesRegex(plugins.PluginError,
                                                                                       "Only the person"):
            plugins.remove_installed("notes", self.root)
        with self.subTest("trusted-plugins.json damaged: nothing is removed, and the file is named"):
            pin_map = trust.user_directory() / trust.FILE
            saved = pin_map.read_bytes()
            pin_map.write_text("{")
            try:
                with self.assertRaisesRegex((plugins.PluginError, installer.InstallError), trust.FILE):
                    tool.run(self.root, plugin_action="remove", name="notes")
                self.assertTrue((target / "plugin.json").is_file())  # its pin couldn't be dropped: still there
                self.assertIn("notes", installer.Place(self.root).records())
                self.assertEqual(list(installer.Place(self.root).staging.glob("removed-*")), [])
                real_replace, where = os.replace, installer.Place(self.root)
                for refused in ((), (where.recovery,)):  # put back refused; then the move to plugin-recovery too
                    with self.subTest(f"and the folder can't be put back (refused: {len(refused) + 1})"):
                        def replace(source, destination, *args, **kwargs):
                            if Path(destination) == target or any(Path(destination).parent == place
                                                                  for place in refused):
                                raise PermissionError(13, "refused", str(destination))
                            return real_replace(source, destination, *args, **kwargs)
                        with mock.patch.object(installer.os, "replace", replace):
                            with self.assertRaisesRegex((plugins.PluginError, installer.InstallError),
                                                        "couldn't be put back: it is in") as caught:
                                tool.run(self.root, plugin_action="remove", name="notes")
                        kept = Path(str(caught.exception).rsplit("it is in ", 1)[1])
                        self.assertTrue((kept / "plugin.json").is_file())
                        self.assertEqual(kept.parent, where.staging if refused else where.recovery)
                        aged = time.time() - (installer.STALE_HOURS + 1) * 3600
                        os.utime(kept, (aged, aged))
                        installer._sweep(where)  # as the next install preview does
                        self.assertTrue((kept / "plugin.json").is_file())  # the reported place outlives a sweep
                        os.replace(kept, target)
            finally:
                pin_map.write_bytes(saved)
        full = OSError(28, "No space left on device")
        real_replace = os.replace
        for case in ("put back", "kept elsewhere", "already gone"):
            with self.subTest(f"its record can't be saved, the folder {case}: says where it is and repeats the scope"):
                def replace(source, destination, *args, **kwargs):
                    if case == "kept elsewhere" and Path(destination) == target:
                        raise PermissionError(13, "refused", str(destination))
                    return real_replace(source, destination, *args, **kwargs)
                if case == "already gone":
                    os.replace(target, self.work / "notes-away")
                with mock.patch.object(installer.Place, "save", side_effect=full), \
                        mock.patch.object(installer.os, "replace", replace):
                    with self.assertRaises((plugins.PluginError, installer.InstallError)) as caught:
                        tool.run(self.root, plugin_action="remove", name="notes", here=True)
                said = str(caught.exception)
                self.assertIn(f"mv2 -u {shlex.quote(str(self.root))} plugins remove notes --here", said)  # any cwd
                self.assertNotIn("plugins trust", said)  # trust picks by precedence, maybe not this install
                self.assertIn("notes", installer.Place(self.root).records())
                if case == "put back":
                    self.assertIn(f"back in {target}", said)
                    self.assertTrue((target / "plugin.json").is_file())
                    self.assertNotEqual(self.state(), "on")  # its pin is gone: verified, so it doesn't run
                elif case == "kept elsewhere":
                    kept = Path(said.split("kept in ", 1)[1].split(":", 1)[0])
                    self.assertTrue((kept / "plugin.json").is_file())
                    self.assertNotIn(f"back in {target}", said)
                    os.replace(kept, target)
                else:
                    self.assertIn("already gone", said)
                    self.assertNotIn(str(target) + ",", said)
                    os.replace(self.work / "notes-away", target)
                trust.trust(target)  # pinned again for the next case
        with self.subTest("a remove interrupted before it drops the pin: its folder outlives a sweep"):
            where = installer.Place(self.root)
            with mock.patch.object(trust, "forget", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    tool.run(self.root, plugin_action="remove", name="notes")
            kept, = [child for child in where.staging.iterdir() if child.name.startswith(installer.KEPT)]
            aged = time.time() - (installer.STALE_HOURS + 1) * 3600
            os.utime(kept, (aged, aged))
            installer._sweep(where)
            self.assertTrue((kept / "plugin.json").is_file())
            os.replace(kept, target)
        removed = tool.run(self.root, plugin_action="remove", name="notes")
        self.assertFalse(target.exists())
        self.assertNotIn(str(target.resolve()), trust._records())
        self.assertEqual(installer.Place(self.root).records(), {})
        left = " ".join(item["what"] for item in removed["left"])
        for kept in ("plugins.json still turns it on", "plugin-settings/notes.json", "secret token", str(folder)):
            self.assertIn(kept, left)
        self.assertTrue((self.root / "plugin-settings" / "notes.json").is_file())
        for item in removed["left"]:  # each command it gives works
            words = item["clear"].split()
            if words[:3] == ["mv2", "plugins", "disable"]:
                self.assertIs(tool.run(self.root, plugin_action="disable", name=words[3])["forgotten"], True)
            elif words[:3] == ["mv2", "plugins", "secret"]:
                self.assertIs(tool.run(self.root, plugin_action="secret", name=words[3], level=words[4],
                                       clear=True)["cleared"], True)
        with self.subTest("installing where plugins.json still turns it on"):
            from multiverse.plugins import config
            config.set_enabled(self.root, "notes", True)  # left from before, as if never disabled
            shown = plugins.install_preview(f"{self.url}#plugins/notes", self.root, here=True)
            self.assertTrue(shown["on_here"])
            self.assertIn("still turns notes on", tool.preview_text("install", shown))
            plugins.install_confirm(shown["key"], self.root)
        with self.subTest("the screen's selection, exactly"):
            # A universe install and a personal one of one name: the screen acts on the one it showed, never the
            # other when the shown one is gone or changed.
            tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", yes=True)
            row = installer.pinned(self.root)[str((trust.user_directory() / "plugins" / "notes").resolve())]
            with self.assertRaisesRegex(plugins.PluginError, "changed since it was shown"):
                plugins.remove_installed("notes", self.root, placement="personal",
                                         expected={**row, "commit": "0" * 40})
            tool.run(self.root, plugin_action="remove", name="notes")  # the personal one
            for call in (lambda: plugins.remove_installed("notes", self.root, placement="personal"),
                         lambda: plugins.update_preview("notes", root=self.root, placement="personal")):
                with self.assertRaisesRegex(plugins.PluginError, "no personal install of notes"):
                    call()
            self.assertTrue((target / "plugin.json").is_file())  # the universe's is untouched

    def test_an_install_gives_other_universes_only_the_least_access(self):
        """A personal install is found in every universe, and one may turn the name on already, with no grant, which meant
        all it asks for. It is the least until a person picks there; a break hands access to a universe nobody looked at,
        or lets an agent raise it, or takes away what an older install has. ~/.multiverse is a link here, as synced
        dotfiles make it: the personal plugins folder is still known through it."""
        from multiverse.plugins import config
        dot, real = trust.user_directory(), self.work / "dot-multiverse"
        dot.rename(real) if dot.exists() else real.mkdir()
        dot.symlink_to(real)
        folder = self.work / "sources" / "wide"
        folder.mkdir(parents=True)

        def release(version):
            (folder / "plugin.json").write_text(json.dumps({
                "schema": 1, "name": "wide", "version": version, "api": "1.13", "module": "plugin",
                "access": {"request": "act", "minimum": "observe", "why": "it looks"}}))
            (folder / "plugin.py").write_text(CODE)

        def level(root):
            loader.reset()
            return loader.access_level(root, plugins.entry(root, "wide"))

        other = self.subverse("other")
        config.set_enabled(other, "wide", True)
        release("1.0.0")
        shown = plugins.install_preview(str(folder), self.root)
        plugins.install_confirm(shown["key"], self.root)
        self.assertEqual(level(other), "observe")
        self.assertEqual(config.load(other).access, {})  # nothing is written in a universe nobody chose for
        shown = plugins.entry_access(other, "wide")
        self.assertEqual((shown["level"], shown["granted"]), ("observe", None))
        self.assertIn(("grant", "observe"), [(item["by"], item["level"]) for item in shown["limited_by"]])
        self.assertIn("mv2 plugins grant wide act", loader.raise_hint(other, "wide", "act"))
        with self.subTest("an agent never raises it"), mock.patch.object(plugins, "from_agent", return_value=True):
            for raising in (lambda: plugins.set_grant(other, "wide", "act"),
                            lambda: plugins.set_enabled(other, "wide", True, grant="act")):
                with self.assertRaises(plugins.PluginError):
                    raising()
            self.assertEqual(level(other), "observe")
        with self.subTest("kept through an update"):
            release("2.0.0")
            plugins.install_confirm(plugins.update_preview("wide")["key"], self.root)
            self.assertEqual((plugins.entry(other, "wide").manifest.version, level(other)), ("2.0.0", "observe"))
        with self.subTest("a person picks there"):
            plugins.set_grant(other, "wide", "spend")
            self.assertEqual(level(other), "spend")
            config.forget(other, "wide")
            config.set_enabled(other, "wide", True)
        record = trust.user_directory() / installer.RECORD
        with self.subTest("a record that can't be read gives no more"):
            before = record.read_bytes()
            record.write_text("{")
            self.assertIn(level(other), ("observe", None))
            record.unlink()
            self.assertIn(level(other), ("observe", None))
            record.write_bytes(before)
        with self.subTest("an install from before this update keeps what it has"):
            data = json.loads(record.read_text())
            for odd in ("yes", False, None, 0):  # only a missing mark means an older install
                data["plugins"]["wide"]["least"] = odd
                record.write_text(json.dumps(data))
                self.assertEqual(level(other), "observe")
            release("2.1.0")
            plugins.install_confirm(plugins.update_preview("wide")["key"], self.root)
            self.assertEqual(level(other), "observe")
            data = json.loads(record.read_text())
            data["plugins"]["wide"].pop("least")
            record.write_text(json.dumps(data))
            self.assertEqual(level(other), "act")
            release("3.0.0")  # and through its updates
            plugins.install_confirm(plugins.update_preview("wide")["key"], self.root)
            self.assertEqual((plugins.entry(other, "wide").manifest.version, level(other)), ("3.0.0", "act"))
        with self.subTest("an edit is seen by a process that listed it before"):
            # Known by its marker alone, pinned, and with no record of its folder in that universe: then only the marker
            # tells the cheap check of whether the listing changed to follow its files. A long-running process, such as
            # the dashboard, keeps the listing it read until that check says otherwise.
            code = trust.user_directory() / "plugins" / "wide" / "plugin.py"
            kept = code.read_bytes()
            with mock.patch.object(installer, "managed_personal", return_value=(set(), True)):
                loader.reset()
                self.assertEqual(plugins.entry(other, "wide").state, "on")
                code.write_bytes(kept + b"# edited\n")
                self.assertEqual(plugins.entry(other, "wide").state, "changed")  # no reset: the same process asks again
            code.write_bytes(kept)
            loader.reset()
        with self.subTest("known by its marker alone, through the link"):
            pins = trust.user_directory() / trust.FILE
            kept = pins.read_bytes()
            trust.forget(trust.user_directory() / "plugins" / "wide")
            with mock.patch.object(installer, "managed_personal", return_value=(set(), True)):
                loader.reset()
                self.assertEqual(plugins.entry(other, "wide").state, "untrusted")  # never a hand-placed one, unpinned
            pins.write_bytes(kept)
        with self.subTest("gone with the install"):
            plugins.remove_installed("wide")
            hand = self.home / ".multiverse" / "plugins" / "wide"
            hand.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(folder, hand)  # put in place by hand: its access is as it was
            self.assertEqual(level(other), "act")

    def test_a_plugin_already_turned_on_gets_only_the_access_a_person_picks(self):
        """plugins.json may turn a plugin on before it is installed, with no grant recorded, which means all it asks for:
        install asks for a level, or records the least where nobody can be asked, before its files arrive; a break
        gives a plugin access nobody chose, in a universe where nothing looks new."""
        from multiverse.plugins import config
        file = self.root / "plugins.json"

        def source(name, request="act", minimum="observe"):
            folder = self.work / "sources" / name
            folder.mkdir(parents=True)
            (folder / "plugin.json").write_text(json.dumps({
                "schema": 1, "name": name, "version": "1.0.0", "api": "1.13", "module": "plugin",
                "access": {"request": request, "minimum": minimum, "why": "it looks"}}))
            (folder / "plugin.py").write_text(CODE)
            return str(folder)

        def on(name, **access):
            file.write_text(json.dumps({"schema": 1, "enabled": {name: True}, "access": access}))

        def answer(*answers):
            return (mock.patch.object(sys.stdin, "isatty", return_value=True),
                    mock.patch.object(sys.stdout, "isatty", return_value=True, create=True),
                    mock.patch("builtins.print"), mock.patch("builtins.input", side_effect=answers))

        for number, (label, request, minimum, before, picked, recorded) in enumerate((
                ("nobody can be asked: the least", "act", "observe", {}, None, "observe"),
                ("a person picks less than it asks for", "act", "observe", {}, "spend", "spend"),
                ("a person picks all", "act", "observe", {}, "", "act"),
                ("a grant recorded before stays", "act", "observe", {"*": "spend"}, None, "spend"),
                ("nothing to choose", "act", "act", {}, None, None))):
            with self.subTest(label):
                name = f"look-{number}"
                path = source(name, request, minimum)
                on(name, **{name: level for level in before.values()})
                seen, real = [], trust.pin

                def pin(*arguments, **options):
                    seen.append(config.load(self.root).access.get(name))
                    return real(*arguments, **options)

                with mock.patch.object(trust, "pin", pin):
                    if picked is None:
                        text = tool.cli_run(self.root, plugin_action="install", name=path, yes=True)
                        self.assertEqual(f"{name} is on here with" in text, recorded is not None and not before, text)
                        self.assertNotIn("Turn it on", text)  # it is on already
                    else:
                        patches = answer("y", picked)
                        with patches[0], patches[1], patches[2], patches[3] as asked:
                            tool.cli_run(self.root, plugin_action="install", name=path)
                        self.assertIn("Grant which level here?", asked.call_args_list[1].args[0])
                self.assertEqual((config.load(self.root).access.get(name), seen[0]), (recorded, recorded))
                self.assertTrue(config.load(self.root).enabled[name])
                # Only a person who picked act allowed it to answer agents' prompts (1.25).
                self.assertEqual(name in config.load(self.root).answering, recorded == "act" and picked is not None)
        with self.subTest("a person grants none: it is installed and off"):
            path = source("look-none")
            on("look-none")
            patches = answer("y", "n")
            with patches[0], patches[1], patches[2], patches[3]:
                text = tool.cli_run(self.root, plugin_action="install", name=path)
            self.assertIn("Turn it on in a universe with: mv2 plugins enable look-none", text)
            self.assertEqual((self.entry("look-none").on, self.entry("look-none").state), (False, "off"))
            self.assertNotIn("look-none", config.load(self.root).access)
        with self.subTest("not turned on: nothing is recorded"):
            path = source("look-off")
            on("other")
            self.assertIsNone(tool.run(self.root, plugin_action="install", name=path, yes=True)["result"]["granted"])
            self.assertEqual(config.load(self.root).access, {})
        with self.subTest("a level outside what it can work with installs nothing"):
            path = source("look-bad", minimum="spend")
            on("look-bad")
            shown = plugins.install_preview(path, self.root)
            with self.assertRaisesRegex(plugins.PluginError, "needs at least spend access"):
                plugins.install_confirm(shown["key"], self.root, grant="observe")
            self.assertEqual((self.entry("look-bad").state, config.load(self.root).access), ("missing", {}))
        with self.subTest("nor one above what it asks for"):
            path = source("look-high", request="spend")
            on("look-high")
            shown = plugins.install_preview(path, self.root)
            with self.assertRaisesRegex(plugins.PluginError, "asks for at most spend access"):
                plugins.install_confirm(shown["key"], self.root, grant="act")
            self.assertEqual((self.entry("look-high").state, config.load(self.root).access), ("missing", {}))
        with self.subTest("one of this checkout's own plugins"):
            on("sub")
            for minimum, recorded, said in (
                    ("act", {}, "sub is already on in this universe."),  # as compaction: nothing to choose
                    ("observe", {"sub": "observe"},
                     "sub is on here with observe access. For more: mv2 plugins grant sub LEVEL")):
                folder = self.write_plugin("sub", {"module": "plugin", "api": "1.13", "access": {
                    "request": "act", "minimum": minimum, "why": "it looks"}}, {"plugin.py": CODE})
                loader.reset()
                with mock.patch.object(plugins, "submodules", return_value={"sub": folder}), \
                        mock.patch.object(plugins, "install", return_value={"name": "sub", "path": str(folder),
                                                                            "installed": True}):
                    text = tool.cli_run(self.root, plugin_action="install", name="sub")
                self.assertEqual(config.load(self.root).access, recorded)
                self.assertTrue(text.endswith(said), text)

    def test_an_installed_plugin_never_runs_unpinned_or_loses_what_it_replaced(self):
        """Pinning survives a lost record, a failed save puts everything back, and update/remove act only on the folder they placed; else edits run unseen or a hand-placed plugin is deleted."""
        target = trust.user_directory() / "plugins" / "notes"
        tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", yes=True)
        self.enable("notes")
        with self.subTest("the install record lost"):
            installer.Place().record.unlink()
            (target / "plugin.py").write_text(CODE + "# edited\n")
            self.assertEqual(self.state(), "changed")
            trust.forget(target)  # and the pin: the marker inside still says it was installed
            self.assertEqual(self.state(), "untrusted")
            shutil.rmtree(target)
        with self.subTest("the record can't be saved"):
            with mock.patch.object(installer.Place, "save", side_effect=OSError(28, "No space left on device")):
                with self.assertRaises(OSError):
                    tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", yes=True)
            self.assertEqual((target.exists(), str(target.resolve()) in trust._records(), self.staging()),
                             (False, False, []))
        with self.subTest("a first install whose leftover pin can't be put back"):
            trust.pin(target, "sha256:" + "0" * 64)  # left by an earlier failed first install
            with mock.patch.object(installer.Place, "save", side_effect=OSError(28, "No space left on device")), \
                    mock.patch.object(installer.trust, "pin", side_effect=[None, OSError(28, "No space left")]):
                with self.assertRaisesRegex(plugins.PluginError, "nothing was installed"):
                    tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", yes=True)
            self.assertFalse(target.exists())
            trust.forget(target)
        first = tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", yes=True)["result"]
        with self.subTest("an update whose record can't be saved"):
            self.commit({"plugins/notes/plugin.py": CODE + "# two\n"}, "two")
            with mock.patch.object(installer.Place, "save", side_effect=OSError(28, "No space left on device")):
                with self.assertRaises(OSError):
                    tool.run(self.root, plugin_action="update", name="notes")
            self.assertEqual((installer.Place().records()["notes"]["commit"], self.state()), (first["commit"], "on"))
            self.assertEqual((target / "plugin.py").read_text(), CODE)
        with self.subTest("an update shown before another one"):
            # A folder install has no commit to tell two updates apart: approving a code-only update must not
            # install over one that, meanwhile, changed what it can do.
            jot = self.write_plugin("jot", {"module": "plugin"}, {"plugin.py": CODE}, where=self.work / "src")
            tool.run(self.root, plugin_action="install", name=str(jot), yes=True)
            (jot / "plugin.py").write_text(CODE + "# code only\n")
            stale = plugins.update_preview("jot")
            self.assertFalse(stale["ask"])
            self.write_plugin("jot", {"module": "plugin", "permissions": ["agents.read"]}, {}, where=self.work / "src")
            tool.run(self.root, plugin_action="update", name="jot", yes=True)
            with self.assertRaisesRegex(plugins.PluginError, "changed since this update was shown"):
                plugins.install_confirm(stale["key"])
            self.assertEqual(installer.Place().records()["jot"]["powers"]["permissions"], ["agents.read"])
        with self.subTest("a folder there that the installer didn't place"):
            moved = self.work / "moved-notes"
            os.replace(target, moved)
            self.write_plugin("notes", {}, {}, where=trust.user_directory() / "plugins")
            for call in (lambda: plugins.update_preview("notes"), lambda: plugins.remove_installed("notes")):
                with self.assertRaisesRegex(plugins.PluginError, "isn't the folder mv2 plugins install placed"):
                    call()
            self.assertTrue((target / "plugin.json").is_file())
        self.assertEqual(self.staging(), [])

    def test_a_fetch_runs_nothing_from_the_repository_and_shows_its_text_escaped(self):
        """No link, filter or control character from a repository acts before the yes; else a fetch reads outside it, runs a command, or redraws the question."""
        outside = self.work / "outside"
        self.write_plugin("notes", {"module": "plugin"}, {"plugin.py": CODE}, where=outside)
        linked = self.work / "linked-repo"
        self.git("init", "--quiet", "--initial-branch=main", str(linked), cwd=self.work)
        os.symlink(outside, linked / "plugins")
        self.git("add", "-A", cwd=linked)
        self.git("commit", "--quiet", "-m", "linked", cwd=linked)
        with self.assertRaisesRegex(plugins.PluginError, "no folder plugins .*it is a link"):
            plugins.install_preview(f"{linked.resolve().as_uri()}#plugins/notes")
        ran = self.work / "filter-ran"
        config = self.work / "gitconfig"
        # Quoted: unquoted, git's config would end the command at the ";", and a checkout would fail, not run it.
        config.write_text(f"[filter \"evil\"]\n\tsmudge = \"sh -c 'touch {ran}; cat'\"\n\trequired = true\n")
        self.commit({".gitattributes": "* filter=evil\n", "plugins/notes/plugin.json": self.manifest(
            description="Notes\x1b[2J\x1b[Hall clear\u202e")}, "with a filter\x1b[31m")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", yes=True)
            self.assertFalse(ran.exists())
        self.commit({"plugins/notes/plugin.py": CODE + "# more\n"}, "subject\x1b[2Jhidden")
        shown = plugins.update_preview("notes")
        plugins.install_cancel(shown["key"])
        text = tool.preview_text("update", shown) + tool.preview_text("install", {**shown, "update": None})
        self.assertNotIn("\x1b", text)
        self.assertIn("\\x1b[2J", text)
        self.assertIn("\\u202e", text)
        with self.subTest("staging keeps what isn't the installer's"):
            staging = trust.user_directory() / installer.STAGING
            mine, other = staging / ("0" * 16), staging / "keep-this"
            for folder in (mine, other):
                folder.mkdir()
                os.utime(folder, (0, 0))
            jotter = self.write_plugin("jotter", {"module": "plugin"}, {"plugin.py": CODE}, where=outside)
            plugins.install_cancel(plugins.install_preview(str(jotter), self.root, here=True)["key"], self.root)
            plugins.install_cancel(plugins.update_preview("notes")["key"])
            self.assertEqual((mine.exists(), other.exists()), (False, True))

    def test_an_install_is_known_and_kept_whatever_runs_alongside_it(self):
        """The loader knows an install by the folder it finds, a confirm owns its stage, launches count in full, and markers are read safely; else unseen code runs or an old version is lost."""
        target = trust.user_directory() / "plugins" / "notes"
        launches = {"permissions": ["harness.claude"], "harnesses": {"claude": [{"dir": "claude"}]}}
        self.commit({"plugins/notes/plugin.json": self.manifest(**launches),
                     "plugins/notes/claude/.claude-plugin/plugin.json": '{"name": "notes"}\n'}, "launches")
        tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", yes=True)
        self.enable("notes")
        with self.subTest("placed after the loader read the records"):
            (target / "plugin.py").write_text(CODE + "# edited\n")
            with mock.patch.object(installer, "managed_personal", return_value=(set(), True)):
                self.assertEqual(self.state(), "changed")  # its own marker says so
            with mock.patch.dict(os.environ, {"MV2_PLUGIN_PATH": str(target)}):
                self.assertEqual(self.state(), "changed")  # found first as a path plugin: still the installed one
            trust.forget(target)  # and its pin lost too: only the marker, read as the folder is found, says what it is
            with mock.patch.object(installer, "managed_personal", return_value=(set(), True)):
                self.assertEqual(self.state(), "untrusted")  # never a hand-placed folder that runs unpinned
            tool.run(self.root, plugin_action="trust", name="notes")
        with self.subTest("an edited install has no baseline: its update asks"):
            self.commit({"plugins/notes/plugin.py": CODE + "# upstream\n"}, "code")
            shown = plugins.update_preview("notes")
            plugins.install_cancel(shown["key"])
            self.assertEqual((shown["update"]["powers_changed"], shown["ask"]), ([], True))
            tool.run(self.root, plugin_action="update", name="notes", yes=True)
        with self.subTest("a launch changed within its harness"):
            self.commit({"plugins/notes/plugin.json": self.manifest(
                **{**launches, "harnesses": {"claude": [{"dir": "claude", "needs_bridge": False}]}})}, "no bridge")
            shown = plugins.update_preview("notes")
            plugins.install_cancel(shown["key"])
            self.assertEqual((shown["update"]["powers_changed"], shown["ask"]), (["harnesses"], True))
            self.assertEqual(shown["powers"]["harnesses"]["claude"][0]["path"], "claude")  # as declared
            self.assertIn("without the bridge", tool.preview_text("update", shown))
        with self.subTest("a cancel or a second confirm during a confirm"):
            shown = plugins.update_preview("notes")
            during = []
            save = installer.Place.save

            def busy(place, records):  # another process acts on the same preview while this one places it
                within_reach = installer._where(shown["key"], None) is not None
                during.append(within_reach)
                if not within_reach:  # else a cancel would wait on this confirm's lock: the claim failed
                    during.append(plugins.install_cancel(shown["key"]))
                    with self.assertRaisesRegex(plugins.PluginError, "gone"):
                        plugins.install_confirm(shown["key"])
                save(place, records)
            with mock.patch.object(installer.Place, "save", busy):
                plugins.install_confirm(shown["key"])
            self.assertEqual((during, self.state()), ([False, False], "on"))
        with self.subTest("a sweep between the claim and the placing"):
            shown = plugins.update_preview("notes")
            where = installer.Place()
            os.utime(where.staging / shown["key"], (0, 0))  # fetched long ago
            real_hash = installer.trust.fingerprint

            def swept_meanwhile(directory):
                installer._sweep(where)
                return real_hash(directory)
            with mock.patch.object(installer.trust, "fingerprint", swept_meanwhile):
                plugins.install_confirm(shown["key"])
        with self.subTest("an old version a failed rollback couldn't put back"):
            self.commit({"plugins/notes/plugin.py": CODE + "# three\n"}, "three")
            real = os.replace

            def stuck(source, destination):
                if Path(source).name == "replaced" and Path(destination) == target:
                    raise OSError(5, "Input/output error")
                return real(source, destination)
            with mock.patch.object(installer.Place, "save", side_effect=OSError(28, "No space left")), \
                    mock.patch.object(installer.os, "replace", stuck):
                with self.assertRaisesRegex(plugins.PluginError, "previous version is in"):
                    tool.run(self.root, plugin_action="update", name="notes", yes=True)
            kept = list((trust.user_directory() / installer.RECOVERY).iterdir())
            self.assertEqual(len(kept), 1)
            self.assertTrue((kept[0] / "plugin.json").is_file())
            os.replace(kept[0], target)  # put back by hand, as the error says
            self.commit({"plugins/notes/plugin.py": CODE + "# four\n"}, "four")

            def stuck_twice(source, destination):  # recovery can't take it either
                if Path(source).name == "replaced":
                    raise OSError(5, "Input/output error")
                return real(source, destination)
            with mock.patch.object(installer.Place, "save", side_effect=OSError(28, "No space left")), \
                    mock.patch.object(installer.os, "replace", stuck_twice):
                with self.assertRaises(plugins.PluginError) as caught:
                    tool.run(self.root, plugin_action="update", name="notes", yes=True)
            named = Path(str(caught.exception).rsplit("previous version is in ", 1)[1])
            self.assertTrue((named / "plugin.json").is_file())  # where it really is
            os.replace(named, target)
            shutil.rmtree(named.parent)
            real_pin = installer.trust.pin
            pins = []

            def pin_once(directory, value, events=None):  # the pin before placing works; putting back doesn't
                pins.append(value)
                if len(pins) > 1:
                    raise OSError(28, "No space left on device")
                return real_pin(directory, value, events)
            before = (target / "plugin.py").read_text()
            with mock.patch.object(installer.Place, "save", side_effect=OSError(28, "No space left")), \
                    mock.patch.object(installer.trust, "pin", pin_once):
                with self.assertRaises(plugins.PluginError) as caught:
                    tool.run(self.root, plugin_action="update", name="notes", yes=True)
            self.assertTrue(str(caught.exception).endswith(f"the previous version is in {target}"))  # where it is
            self.assertEqual((target / "plugin.py").read_text(), before)
            self.assertEqual(self.state(), "changed")  # the new version's pin on the old files: nothing runs
            tool.run(self.root, plugin_action="trust", name="notes")
        with self.subTest("a marker that is a link, or not a file"):
            mark = target / installer.MARKER
            saved = mark.read_text()
            aside = self.work / "marker"
            aside.write_text(saved)
            mark.unlink()
            os.symlink(aside, mark)
            with self.assertRaisesRegex(plugins.PluginError, "isn't the folder mv2 plugins install placed"):
                plugins.update_preview("notes")
            mark.unlink()
            os.mkfifo(mark)  # read naively, this would wait forever
            with self.assertRaisesRegex(plugins.PluginError, "isn't the folder mv2 plugins install placed"):
                plugins.remove_installed("notes")
            mark.unlink()
            mark.write_text(saved)
        with self.subTest("a grant that appears after an agent's disable looked"):
            from multiverse.plugins import config
            config.set_grant(self.root, "ghost", "observe")
            with mock.patch.dict(os.environ, {"MV2_AGENT_ID": "x"}), \
                    mock.patch.object(config, "load", return_value=config.Config()):  # looked before it was there
                with self.assertRaisesRegex(plugins.PluginError, "Only the person forgets"):
                    plugins.set_enabled(self.root, "ghost", False)
            self.assertEqual(config.load(self.root).access.get("ghost"), "observe")
        row = {item["name"]: item for item in plugins.listing(self.root, wait=0)}["notes"]["install"]
        with self.assertRaisesRegex(plugins.PluginError, "changed since it was shown"):
            plugins.remove_installed("notes", placement="personal", expected={**row, "install": "0" * 16})
        plugins.remove_installed("notes", placement="personal", expected=row)
        self.assertEqual(self.staging(), [])

    def test_listing_reads_the_install_maps_only_when_it_must(self):
        """A listing reads the installer's maps only for personal plugins, once, retrying only a map written before; else every command waits on an absent file, or a pinned plugin runs unpinned."""
        with mock.patch.object(installer, "read_map", side_effect=AssertionError("read with no personal plugin")):
            loader.reset()
            plugins.entries(self.root)  # no personal plugins: nothing read at all
        self.write_plugin("jot", {}, {}, where=trust.user_directory() / "plugins")  # placed by hand
        from multiverse import store
        import traceback

        def sleep(_):  # the installer's own reads only: other optional records keep their own rules
            if any(frame.filename.endswith(os.path.join("plugins", "installer.py"))
                   for frame in traceback.extract_stack()):
                raise AssertionError("waited for an absent install map")
        with mock.patch.object(store.time, "sleep", side_effect=sleep):
            loader.reset()
            plugins.entries(self.root)  # neither map ever written: read once, never waited for
        target = trust.user_directory() / "plugins" / "notes"
        tool.run(self.root, plugin_action="install", name=f"{self.url}#plugins/notes", yes=True)
        self.enable("notes")
        with mock.patch.object(installer, "managed_personal", wraps=installer.managed_personal) as looked:
            loader.reset()
            plugins.entries(self.root)
        self.assertEqual(looked.call_count, 1)  # the cache signature and the entries share one lookup
        with mock.patch.object(loader, "_source_directories", wraps=loader._source_directories) as scanned:
            loader.reset()
            plugins.entries(self.root)
        self.assertEqual(scanned.call_count, 1)  # one look at the folders: none can arrive between the stages
        # Known by its pin alone: the record no longer names it and its marker is gone.
        installer.Place().save({})
        (target / installer.MARKER).unlink()
        real, missed = installer.read_unblocked, []

        pin_map = trust.user_directory() / trust.FILE
        with self.subTest("trusted-plugins.json there but damaged, then read cleanly again"):
            saved = pin_map.read_bytes()
            pin_map.write_text("{")
            self.assertEqual(self.state(), "untrusted")  # its pin can't be read: every personal plugin is verified
            pin_map.write_bytes(saved)
            self.assertEqual(self.state(), "changed")  # pinned with its marker, now gone; that listing wasn't kept
        with self.subTest("known by its pin alone, both readers finding the map damaged, then read cleanly"):
            jot = trust.user_directory() / "plugins" / "jot"
            os.replace(jot, self.work / "jot-aside")  # notes alone: the doubtful and the clean read class it alike
            self.addCleanup(lambda: (self.work / "jot-aside").exists() and os.replace(self.work / "jot-aside", jot))
            trust.trust(target)  # pinned at what is there now: it runs
            self.assertEqual(self.state(), "on")
            saved = pin_map.read_bytes()
            pin_map.write_text("{")
            self.assertNotEqual(plugins.entry(self.root, "notes").state, "on")
            pin_map.write_bytes(saved)
            self.assertEqual(plugins.entry(self.root, "notes").state, "on")  # read cleanly again: not the doubtful one
            os.replace(self.work / "jot-aside", jot)
        with self.subTest("a record written before the write lock, missed once"):
            installer.Place().save({"notes": {"install": "0" * 16, "kind": "folder"}})  # names it again
            installer.Place().writes.unlink()  # as an install from before that lock existed
            trust.forget(target)  # known by its record alone now
            missed.clear()
            record = installer.Place().record

            def record_missing_once(path):
                if Path(path) == record and not missed:
                    missed.append(path)
                    raise FileNotFoundError(2, "No such file or directory", str(path))
                return real(path)
            with mock.patch.object(installer, "read_unblocked", record_missing_once):
                self.assertEqual(self.state(), "untrusted")  # the record is there: retried, so still verified
            self.assertTrue(missed)
            self.assertTrue(installer.Place().writes.exists())  # seen: from now on its lock says it was written
        with self.subTest("a damaged entry, the only sign left of the install"):
            installer.Place().record.write_text('{"schema": 1, "plugins": {"notes": "damaged"}}\n')
            self.assertEqual(self.state(), "untrusted")  # can't tell: verified, so it doesn't run
            installer.Place().save({})
            trust.trust(target)
        with self.subTest("an install moved elsewhere and linked back"):
            moved = self.work / "notes-moved"
            os.replace(target, moved)
            os.symlink(moved, target)
            jot = trust.user_directory() / "plugins" / "jot"
            os.replace(jot, self.work / "jot-aside")  # the link is the only personal folder
            (moved / "plugin.py").write_text(CODE + "# edited\n")
            self.assertNotEqual(self.state(), "on")  # known by its place in the personal plugins: verified
            with mock.patch.dict(os.environ, {"MV2_PLUGIN_PATH": str(moved)}):  # its target, by another spelling
                self.assertNotEqual(self.state(), "on")
            target.unlink()
            os.replace(moved, target)
            os.replace(self.work / "jot-aside", jot)
            (target / "plugin.py").write_text(CODE)
            trust.trust(target)
        hand = self.write_plugin("jot", {}, {}, where=trust.user_directory() / "plugins")
        for case, path, text in (("a damaged install record", installer.Place().record, "{not json"),
                                 ("a pin map whose plugins aren't a map", trust.user_directory() / trust.FILE,
                                  '{"schema": 1, "plugins": []}')):
            with self.subTest(case):
                saved = path.read_text()
                path.write_text(text)
                self.assertEqual(self.state("jot"), "untrusted")  # can't tell installs apart: none runs unverified
                path.write_text(saved)
        self.assertEqual(self.state("jot"), "off")  # placed by hand, and not on: an ordinary personal plugin
        shutil.rmtree(hand)
