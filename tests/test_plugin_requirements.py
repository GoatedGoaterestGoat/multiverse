"""Plugins a person requires: which ones apply to a launch here, read from plugins.json and its copy in ~/.multiverse."""
import json
import os
import re
import shlex
import shutil
from unittest import mock
from uuid import uuid4

from multiverse import plugins
from multiverse.errors import LaunchRefused
from multiverse.plugins import config, loader, requirements, trust
from multiverse.plugins.testing import PluginTestCase
from multiverse.store import read, write
from multiverse.tools import doctor, plugins as tool


class RequirementsTest(PluginTestCase):
    def setUp(self):
        super().setUp()
        for name in ("wall", "other"):
            self.write_plugin(name, {"module": "plugin", "extends": ["launch"], "permissions": ["harness.claude"]},
                              {"plugin.py": "def register(mv): pass\n"})
            self.enable(name)

    @property
    def copy(self):
        identity = read(self.root / "universe.json")["id"]
        return trust.user_directory() / requirements.FOLDER / requirements._file(self.root.resolve(), identity)

    def require(self, name="wall", off=False, root=None, agent=False):
        with mock.patch.object(plugins, "from_agent", return_value=agent):
            return tool.run(root or self.root, plugin_action="require", name=name, off=off)

    def refused(self, *said, root=None):
        with self.assertRaises(LaunchRefused) as caught:
            requirements.required_for(root or self.root)
        for text in said:
            self.assertIn(text, str(caught.exception))
        return str(caught.exception)

    def change(self, path, edit):
        data = read(path)
        edit(data)
        write(path, data)

    def test_a_requirement_holds_until_the_person_takes_it_back(self):
        """What a person requires applies to this universe and every subverse, with plugins off and with the plugin
        turned off, and only a person changes it; a break starts an agent without the plugin its sandbox comes from."""
        self.assertEqual(requirements.required_for(self.root), ())
        self.assertFalse(self.copy.exists())
        sub = self.subverse("side")
        self.require()
        self.assertEqual((requirements.required_for(self.root), requirements.required_for(sub)), (("wall",), ("wall",)))
        with self.subTest("plugins off, and the plugin itself turned off"):
            with mock.patch.dict(os.environ, {loader.SAFE_MODE: "off"}):
                self.assertEqual(requirements.required_for(self.root), ("wall",))
            config.set_enabled(self.root, "wall", False)
            self.assertEqual(requirements.required_for(self.root), ("wall",))
            config.set_enabled(self.root, "wall", True)
        with self.subTest("a subverse adds to it, and can't take it away"):
            self.require("other", root=sub)
            self.assertEqual((requirements.required_for(sub), requirements.required_for(self.root)),
                             (("other", "wall"), ("wall",)))
            self.require("wall", off=True, root=sub)
            self.assertEqual(requirements.required_for(sub), ("other", "wall"))
            self.require("other", off=True, root=sub)
        with self.subTest("a subverse made from this universe copies the list, which stays the parent's"):
            from multiverse.universe import inheritance
            child = inheritance.create(self.root, self.root / "subverses" / "copied", "copied", self.work / "project")
            self.assertIn("required", read(child / "plugins.json"))
            self.assertEqual(requirements.required_for(child), ("wall",))
        with self.subTest("an agent can't"):
            for off in (False, True):
                with self.assertRaisesRegex(ValueError, "person"):
                    self.require("other" if not off else "wall", off=off, agent=True)
            self.assertEqual(requirements.required_for(self.root), ("wall",))
        with self.subTest("a plugin that adds nothing to a Claude launch could never be proved"):
            codex = {"api": "1.23", "extends": ["launch"], "permissions": ["harness.codex"]}
            for name, manifest in (("panel", {}), ("codexer", codex)):
                self.write_plugin(name, {"module": "plugin", **manifest}, {"plugin.py": "def register(mv): pass\n"})
                self.enable(name)
                loader.reset()
                with self.assertRaisesRegex(ValueError, f"{name} adds nothing to a Claude launch"):
                    self.require(name)
            self.assertEqual(requirements.required_for(self.root), ("wall",))
        with self.subTest("a name mv2 doesn't find here is not required by mistake, but can be taken back"):
            with self.assertRaisesRegex(ValueError, "No plugin named wal "):
                self.require("wal")
        with self.subTest("taken back"):
            self.require(off=True)
            for root in (self.root, sub, child):
                self.assertEqual(requirements.required_for(root), ())
            self.assertNotIn("required", read(self.root / "plugins.json"))
            self.assertEqual(os.listdir(self.copy.parent), [])

    def test_a_list_that_cannot_be_trusted_refuses(self):
        """When the two lists differ, or one can't be read, or the universe's identity is gone, launches are refused
        with the file named, or the requirement still applies; a break takes a lost or edited file for no requirement.
        A universe with no requirement is refused only over a plugins.json that can't be used."""
        here, copy = self.root / "plugins.json", self.copy

        def lose_list():
            self.change(here, lambda data: data.pop("required"))

        def add_to(path, edit):
            return lambda: self.change(path, edit)

        rows = {
            "the list is gone": lose_list,
            "the whole of plugins.json is gone": here.unlink,
            "the list names less": add_to(here, lambda data: data["required"].update(plugins=["other"])),
            "the list names more": add_to(here, lambda data: data["required"]["plugins"].append("other")),
            "the list is another universe's": add_to(here, lambda data: data["required"].update(universe=str(uuid4()))),
            "the list is damaged": add_to(here, lambda data: data.update(required=["wall"])),
            "plugins.json is damaged": lambda: here.write_text("{"),
            "the copy is gone": lambda: copy.unlink(),
            "the copy is gone, and the list is another universe's": lambda: (copy.unlink(), self.change(
                here, lambda data: data["required"].update(universe=str(uuid4())))),
            "the copy names less": add_to(copy, lambda data: data.update(required=["other"])),
            "the copy names none of it": add_to(copy, lambda data: data.update(required=[])),
            "the copy's names aren't a list": add_to(copy, lambda data: data.update(required="wall")),
            "the copy is damaged": lambda: copy.write_text("{"),
            "the copy is another universe's inside": add_to(copy, lambda data: data.update(universe=str(uuid4()))),
            "the copy is a link": lambda: (copy.rename(self.work / "kept"), copy.symlink_to(self.work / "kept")),
            "the copy is a newer format": add_to(copy, lambda data: data.update(schema=2)),
        }
        for label, damage in rows.items():
            with self.subTest(label):
                before = here.read_bytes()
                self.require()
                damage()
                # A damaged plugins.json is fixed or moved away: no command rewrites it.
                said = self.refused("Fix the file" if label == "plugins.json is damaged" else "plugins require")
                self.assertTrue(str(here) in said or str(copy) in said, said)
                if label == "the copy is damaged":  # the reason is the damage, not only that the lists differ
                    self.assertIn(f"{copy} says which plugins agents in {self.root.resolve()} must start with, and it "
                                  f"can't be read", said)
                plugins.problems(self.root)  # doctor still runs
                if label != "plugins.json is damaged":
                    self.require()  # and the command still works: it settles both lists
                    self.assertEqual([name for name in requirements.required_for(self.root) if name == "wall"], ["wall"])
                for file in copy.parent.iterdir():
                    file.unlink()
                here.write_bytes(before)
        with self.subTest("a FIFO where the copy is never blocks"):
            self.require()
            copy.unlink()
            os.mkfifo(copy)
            self.refused(str(copy))
            copy.unlink()
            here.write_bytes(before)
        with self.subTest("a damaged copy of another universe, or a file that names none, refuses nothing here"):
            self.require()
            for name in (f"{uuid4()}.{'0' * 16}.json", "notes.txt"):
                (copy.parent / name).write_text("{")
            self.assertEqual(requirements.required_for(self.root), ("wall",))
            self.assertEqual([line.split()[0] for line in plugins.problems(self.root) if "names no universe" in line],
                             [str(copy.parent / "notes.txt")])
            self.require(off=True)
            self.assertEqual(requirements.required_for(self.root), ())
            shutil.rmtree(copy.parent)
        for label, put in (("a file", lambda: copy.parent.write_text("x")),
                           ("a link", lambda: copy.parent.symlink_to(self.work))):
            with self.subTest("the copies' folder can't be read: nothing starts, and doctor runs", what=label):
                put()
                self.refused(str(copy.parent))
                self.assertTrue(any(str(copy.parent) in line for line in plugins.problems(self.root)))
                copy.parent.unlink()
        identity = self.root / "universe.json"
        saved = identity.read_bytes()
        for label, damage in (("gone", identity.unlink), ("damaged", lambda: identity.write_text("{")),
                              ("another's", lambda: self.change(identity, lambda data: data.update(id=str(uuid4()))))):
            with self.subTest("the universe's identity is", what=label):
                self.require()
                sub = self.root / "subverses" / "kid"
                damage()
                self.assertEqual(requirements.required_for(self.root), ("wall",))  # found by its folder
                self.assertEqual(requirements.required_for(sub), ("wall",))
                identity.write_bytes(saved)
                self.require(off=True)
        with self.subTest("a moved universe is found by its identity"):
            self.require()
            copy.rename(copy.with_name(requirements._file("/somewhere/else", read(identity)["id"])))
            self.assertEqual(requirements.required_for(self.root), ("wall",))
            self.require("other")  # written under its folder now, which wins
            self.assertIn(copy.name, os.listdir(copy.parent))
            for name in ("wall", "other"):
                self.require(name, off=True)
            self.assertEqual(requirements.required_for(self.root), ())
            shutil.rmtree(copy.parent)
        with self.subTest("no requirement: this universe's own damaged plugins.json refuses, here and below"):
            kept = here.read_bytes()
            here.write_text("{")
            self.assertEqual(requirements.required_by(self.root), {})
            # A list of plugins says what is required, never that an agent was not started.
            self.assertEqual(plugins.required_here(self.root), {"effective": [], "problem": None})
            for root in (self.root, sub):
                with self.assertRaisesRegex(LaunchRefused, re.escape(str(here)) + " can't be used .*not started"):
                    requirements.required_for(root)
                with mock.patch.dict(os.environ, {loader.SAFE_MODE: "off"}):
                    self.assertEqual(requirements.required_for(root), ())
            here.write_bytes(kept)
        with self.subTest("the copies gone and plugins.json damaged, which still names a list: refused"):
            self.require()
            shutil.rmtree(copy.parent)
            here.write_text(here.read_text().rstrip()[:-1])
            self.refused(str(here))
            here.write_bytes(kept)
        with self.subTest("the copies gone and the list garbled: refused"):
            self.require()
            shutil.rmtree(copy.parent)
            self.change(here, lambda data: data.update(required="wall"))
            self.refused(str(here))
            here.write_bytes(kept)
        with self.subTest("another universe's requirement is not this one's"):
            other = self.universe_elsewhere()
            self.require(root=other)
            self.assertEqual(requirements.required_for(self.root), ())

    def universe_elsewhere(self):
        from multiverse.universe import templates
        folder = self.work / "far"
        folder.mkdir()
        root = folder / ".multiverse"
        shutil.copytree(self.root, root, ignore=shutil.ignore_patterns("subverses", "state"))
        self.change(root / "universe.json", lambda data: data.update(id=str(uuid4())))
        return root

    def test_another_home_never_hides_a_requirement(self):
        """The copies in the account's own home count under any HOME, and a home with none changes nothing; a break
        lets an agent that edits plugins.json start mv2 with another HOME and lose the requirement, or refuses
        launches where nothing is required."""
        here, kept = self.root / "plugins.json", (self.root / "plugins.json").read_bytes()
        other = self.work / "other-home"
        other.mkdir()

        def elsewhere():
            return mock.patch.dict(os.environ, {"HOME": str(other)})

        def account(home):
            return mock.patch.object(requirements, "_account_home", return_value=home)
        with self.subTest("required in the account's home, read under another HOME"):
            self.require()
            with elsewhere(), account(self.home):
                self.assertEqual(requirements.required_for(self.root), ("wall",))
                self.change(here, lambda data: data.pop("required"))
                self.refused(str(self.home / ".multiverse"))
                (other / ".multiverse" / requirements.FOLDER).mkdir(parents=True)  # an empty folder hides nothing
                self.refused(str(self.home / ".multiverse"))
                own = other / ".multiverse" / requirements.FOLDER / self.copy.name  # nor a file that requires nothing
                write(own, {"schema": 1, "universe": self.copy.name[:36], "path": str(self.root), "required": []})
                self.refused(str(self.home / ".multiverse"))
                moved = self.copy.with_name(requirements._file("/somewhere/else", self.copy.name[:36]))
                real = self.home / ".multiverse" / requirements.FOLDER
                (real / self.copy.name).rename(real / moved.name)  # found by its ID only: hidden by none elsewhere
                self.refused(str(real / moved.name))
                (real / moved.name).rename(real / self.copy.name)
                shutil.rmtree(other / ".multiverse")
            here.write_bytes(kept)
        with self.subTest("taking it back under another HOME writes there only, and says which copy still requires it"):
            self.require()
            before = self.copy.read_bytes()
            advice = f"HOME={shlex.quote(str(self.home))} mv2 -u {shlex.quote(str(self.root.resolve()))} plugins require"
            with elsewhere(), account(self.home):
                self.require(off=True)
                self.refused(str(self.home / ".multiverse"), advice)  # rerunning it here would change nothing
                kept_there = self.copy.read_bytes() if self.copy.exists() else None
                self.assertIsNone(kept_there)
                real = self.home / ".multiverse" / requirements.FOLDER / self.copy.name
                real.write_text("{")
                self.refused(str(real), advice)  # nor would it mend a damaged one
                real.write_bytes(before)
            self.assertEqual(self.copy.read_bytes(), before)
            with self.subTest("a copy in this HOME: no other is named"):
                self.change(here, lambda data: data.pop("required", None))
                self.assertNotIn("HOME=", self.refused())
                self.assertIn("chmod u+rx '/a b'", requirements._closed(type(self.work)("/a b")))
                self.assertEqual(requirements._settle(type(self.work)("/a b"), requirements._folder() / "x"),
                                 "mv2 -u '/a b' plugins require NAME")
            shutil.rmtree(other / ".multiverse")
            self.require()
            self.require(off=True)
            with elsewhere(), account(self.home):
                self.assertEqual(requirements.required_for(self.root), ())
        with self.subTest("the account's copies can't be read: refused under another HOME too, and doctor runs"):
            folder = self.home / ".multiverse" / requirements.FOLDER
            shutil.rmtree(folder, ignore_errors=True)
            folder.write_text("x")
            with elsewhere(), account(self.home):
                self.refused(str(folder))
                self.assertTrue(any(str(folder) in line for line in plugins.problems(self.root)))
            folder.unlink()
        shut = self.work / "shut"
        shut.mkdir()
        self.addCleanup(shut.chmod, 0o700)
        shut.chmod(0)
        for label, home in (("with no copies", self.work), ("that isn't there", self.work / "none"),
                            ("that isn't a folder", self.root / "universe.json"), ("under a file", os.devnull),
                            ("that is unknown", None)):
            for changed in (False, True):
                with self.subTest("nothing required: an account home", what=label, other_home=changed), account(
                        home and type(self.work)(home)), elsewhere() if changed else mock.patch.dict(os.environ):
                    self.assertEqual(requirements.required_for(self.root), ())
        above = self.work / "above" / "further" / "home"
        half = self.work / "half"
        for label, folder, closed in (("home", shut, shut), ("~/.multiverse", half, half / ".multiverse"),
                                      ("a folder above home", above, self.work / "above"),
                                      ("a folder above a linked home", self.work / "home-link", self.work / "far"),
                                      ("the one ~/.multiverse links to", self.work / "plain", self.work / "kept")):
            if label == "a folder above a linked home":
                (closed / "home" / ".multiverse").mkdir(parents=True)
                folder.symlink_to(closed / "home")
            elif label == "the one ~/.multiverse links to":
                folder.mkdir()
                (closed / "mv2").mkdir(parents=True)
                (folder / ".multiverse").symlink_to(closed / "mv2")
            elif folder != shut:
                (folder / ".multiverse").mkdir(parents=True)
            self.addCleanup(closed.chmod, 0o700)
            closed.chmod(0)
            with self.subTest("an account's own folder it shut: refused, as that hides what is in it", what=label), \
                    elsewhere(), account(folder):
                said = self.refused(f"mv2 can't look inside {closed}, your own folder")  # it, and not one inside it
                self.assertTrue(said.endswith(f"run chmod u+rx {shlex.quote(str(closed))}"), said)
                self.assertTrue(any(said == line for line in plugins.problems(self.root)))  # doctor says the same
            with self.subTest("someone else's folder this account can't search holds none of its copies", what=label), \
                    elsewhere(), account(folder), mock.patch.object(requirements.os, "getuid", return_value=-5):
                self.assertEqual(requirements.required_for(self.root), ())
        with self.subTest("refused by the system, as in a sandbox: no proof that there are none"), elsewhere(), account(
                self.home):
            blocked = self.home / ".multiverse" / requirements.FOLDER
            really = {name: getattr(os, name) for name in ("open", "lstat")}

            def denied(name):
                def call(path, *args, **kwargs):
                    if str(path) == str(blocked):
                        raise PermissionError(1, "Operation not permitted", str(path))  # EPERM
                    return really[name](path, *args, **kwargs)
                return mock.patch.object(requirements.os, name, side_effect=call)
            with denied("open"), denied("lstat"):
                self.refused(str(blocked))
        with self.subTest("a copy in the account's home asks for none in this HOME"), elsewhere(), account(self.home):
            moved = requirements._file("/somewhere/else", self.copy.name[:36])
            real = self.home / ".multiverse" / requirements.FOLDER
            real.mkdir(parents=True, exist_ok=True)
            write(real / moved, {"schema": 1, "universe": self.copy.name[:36], "path": "/somewhere/else",
                                 "required": []})
            self.require()
            self.require(off=True)
            self.assertEqual(os.listdir(other / ".multiverse" / requirements.FOLDER), [])
            shutil.rmtree(other / ".multiverse")
            shutil.rmtree(real)
        with self.subTest("an account with no entry in the password database"), mock.patch.object(
                requirements.pwd, "getpwuid", side_effect=KeyError("uid not found")):
            self.assertIsNone(requirements._password_home())
        with self.subTest("an account with an entry"), mock.patch.object(
                requirements.pwd, "getpwuid", return_value=mock.Mock(pw_dir=str(other))):
            self.assertEqual(requirements._password_home(), other)
        self.require()
        link = self.work / "linked-home"
        link.symlink_to(self.home)
        for label, home in (("itself", self.home), ("by a link", link)):
            with self.subTest("HOME is the account's home: its folder is read once", home=label), account(home), \
                    mock.patch.object(requirements.os, "listdir", side_effect=os.listdir) as listed:
                self.assertEqual(requirements.required_for(self.root), ("wall",))
                self.assertEqual(listed.call_count, 1)
        with self.subTest("a test never reads the real one"):
            self.assertEqual(requirements._account_home(), self.home)

    def test_one_universe_never_changes_anothers_copy(self):
        """A universe that was moved, copied, or put where another was shares an ID or a folder with it: what a person
        changes in one never touches the other's copy; a break follows mv2's own advice in one and stops the other."""
        def files():
            folder = trust.user_directory() / requirements.FOLDER
            return {name: (folder / name).read_bytes() for name in sorted(os.listdir(folder))} if folder.is_dir() else {}

        def clear():
            shutil.rmtree(trust.user_directory() / requirements.FOLDER, ignore_errors=True)
            self.change(self.root / "plugins.json", lambda data: data.pop("required", None))

        old = self.subverse("old")
        with self.subTest("moved, with a new universe where it was"):
            self.require(root=old)
            new = old.with_name("new")
            old.rename(new)
            self.assertEqual(requirements.required_for(new), ("wall",))  # found by its ID
            again = self.subverse("old")
            kept = files()
            said = self.refused("may be from a universe that was in this folder before", root=again)
            self.assertIn("--off", said)
            self.require(off=True, root=again)  # what the refusal says to do
            self.assertEqual({name: files().get(name) for name in kept}, kept)
            self.assertEqual((requirements.required_for(again), requirements.required_for(new)), ((), ("wall",)))
            self.require("other", root=again)
            self.require("other", off=True, root=again)
            self.assertEqual((requirements.required_for(again), requirements.required_for(new)), ((), ("wall",)))
            self.require(off=True, root=new)
            self.assertEqual((requirements.required_for(again), requirements.required_for(new)), ((), ()))
        clear()
        with self.subTest("copied, with the same ID"):
            self.require(root=again)
            copied = again.with_name("copied")
            shutil.copytree(again, copied)
            self.assertEqual(requirements.required_for(copied), ("wall",))
            kept = files()
            self.require(off=True, root=copied)
            self.assertEqual({name: files().get(name) for name in kept}, kept)
            self.assertEqual((requirements.required_for(copied), requirements.required_for(again)), ((), ("wall",)))
            self.require("other", root=again)
            self.assertEqual((requirements.required_for(copied), requirements.required_for(again)),
                             ((), ("other", "wall")))
            for name in ("wall", "other"):
                self.require(name, off=True, root=again)
            self.assertEqual((requirements.required_for(copied), requirements.required_for(again)), ((), ()))
        clear()
        with self.subTest("its identity changed where it is: the requirement holds, until the person settles it"):
            self.require(root=again)
            self.change(again / "universe.json", lambda data: data.update(id=str(uuid4())))
            self.assertEqual(requirements.required_for(again), ("wall",))
            self.change(again / "plugins.json", lambda data: data.pop("required"))
            self.refused(root=again)
            self.require("other", root=again)  # never forgets one by itself
            self.assertEqual(requirements.required_for(again), ("other", "wall"))
        clear()

    def test_a_change_cut_short_refuses_and_the_same_command_repairs_it(self):
        """Adding writes the copy first and taking back writes it last, so a crash between the two refuses and never
        forgets; a break loses the requirement to a crash. Running either command again settles both lists."""
        for off in (False, True):
            with self.subTest(off=off):
                if off:
                    self.require()
                calls, real = [], requirements.write

                def cut(path, value):
                    if calls:
                        raise OSError("no space")
                    calls.append(path)
                    real(path, value)
                with mock.patch.object(requirements, "write", side_effect=cut), \
                        mock.patch.object(requirements.Path, "unlink", side_effect=OSError("no space")):
                    with self.assertRaisesRegex(ValueError, "same command is run again"):
                        self.require(off=off)
                self.assertEqual(calls, [self.root / "plugins.json" if off else self.copy])
                self.refused("wall")
                self.require(off=off)
                self.assertEqual(requirements.required_for(self.root), () if off else ("wall",))
        with self.subTest("lists that differ: the command keeps every name but the one taken back"):
            self.require("wall")
            self.require("other")
            self.change(self.root / "plugins.json", lambda data: data["required"].update(plugins=["wall"]))
            self.require("wall", off=True)
            self.assertEqual(requirements.required_for(self.root), ("other",))

    def test_only_a_plugin_that_may_add_to_a_claude_launch_can_be_required(self):
        """Told from the manifest alone, and permissions are optional there: a break refuses to require a plugin whose
        code sets the sandbox, or accepts one mv2 can never prove, and then no agent starts."""
        named = {"api": "1.23"}
        rows = (("ships a folder", {"harnesses": {"claude": [{"dir": "x"}]}, "permissions": ["harness.claude"]}, True),
                ("code that names Claude", {"extends": ["launch"], "permissions": ["harness.claude"]}, True),
                ("code that names no harness", {"extends": ["launch"]}, True),
                ("code that names another", {**named, "extends": ["launch"], "permissions": ["harness.codex"]}, False),
                ("code, and files for another", {**named, "extends": ["launch"], "permissions": ["harness.pi"],
                                                 "harnesses": {"pi": [{"extension": "x/f"}]}}, False),
                ("older code that names another may add to any",
                 {"api": "1.22", "extends": ["launch"], "permissions": ["harness.codex"]}, True),
                ("no launch code", {"extends": ["dashboard.action"]}, False),
                ("no launch code, whatever it may touch", {"permissions": ["harness.claude"]}, False))
        for number, (label, manifest, accepted) in enumerate(rows):
            with self.subTest(label):
                name = f"may-{number}"
                self.write_plugin(name, {"module": "plugin", **manifest},
                                  {"plugin.py": "def register(mv): pass\n", "x/f": ""})
                self.enable(name)
                if accepted:
                    self.assertIn(name, plugins.set_required(self.root, name, True))
                    plugins.set_required(self.root, name, False)
                else:
                    with self.assertRaisesRegex(plugins.PluginError, "adds nothing to a Claude launch"):
                        plugins.set_required(self.root, name, True)

    def test_people_are_told(self):
        """doctor and the listing say what is required and why no agent can start; a break leaves a person with
        refused launches and nothing that says which file or plugin to fix."""
        self.require()
        items = {item["name"]: item for item in plugins.listing(self.root)}
        self.assertEqual((items["wall"]["required"], items["other"]["required"]), (True, False))
        self.assertEqual([line for line in plugins.problems(self.root) if "required" in line], [])
        config.set_enabled(self.root, "wall", False)
        loader.reset()
        [line] = [line for line in plugins.problems(self.root) if "required" in line]
        at = shlex.quote(str(self.root))
        enable = f"it is off; run mv2 -u {at} plugins enable wall"
        self.assertIn(f"wall is required in {self.root}, so no agent can start there: {enable}", line)
        for label, change, why in (("off", lambda: None, enable),
                                   ("on", lambda: config.set_enabled(self.root, "wall", True), None),
                                   ("held below act", lambda: config.set_grant(self.root, "wall", "observe"),
                                    "it has observe access here"),
                                   ("not found", lambda: None, "it isn't found here")):
            with self.subTest("why a plugin can't be in a launch here: " + label):
                change()
                loader.reset()
                said = plugins.why_unavailable(self.root, "nowhere" if label == "not found" else "wall")
                self.assertTrue(said == why if why is None else said.startswith(why), said)
        with self.subTest("a refusal gets the reasons it can be told, and only those"):
            config.set_grant(self.root, "wall", "act")
            config.set_enabled(self.root, "other", False)
            loader.reset()
            at_other = f"it is off; run mv2 -u {at} plugins enable other"
            self.assertEqual(plugins.required_plugin_problems(self.root, ["wall", "other", "nowhere"]),
                             {"other": at_other, "nowhere": "it isn't found here"})
            config.set_enabled(self.root, "other", True)
        config.set_enabled(self.root, "wall", False)
        loader.reset()
        below = self.subverse("below")
        (below / "plugins.json").write_text(json.dumps({"schema": 1}))
        with self.subTest("a universe below is named, with the one that requires it"):
            [line] = [line for line in plugins.problems(below) if "required" in line]
            start = f"wall is required in {below} (by {self.root}), so no agent can start there: "
            self.assertEqual(line[:len(start)], start)
        self.copy.unlink()
        with self.subTest("what holds for the whole tree is said once"):
            said = [line for line in doctor.run(self.root)["problems"] if str(self.copy) in line]
            self.assertEqual(len(said), 1, said)
        [line] = [line for line in plugins.problems(self.root) if str(self.copy) in line]
        said = tool.text("require", self.require())
        self.assertIn("wall", said)
