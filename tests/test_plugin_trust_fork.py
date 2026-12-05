"""mv2 plugins trust NAME trusts this universe's copy even when another source has a plugin of that name
(PR #20 review 3, item 2)."""
import json
import os
from pathlib import Path
import shutil
import sys
import threading
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse import plugins
from multiverse.harnesses.types import LaunchRefused
from multiverse.plugins import config, harness, leftovers, loader, trust
from multiverse.plugins.testing import PluginTestCase
from multiverse.tools import move, plugins as tool
from multiverse.universe import templates


class TrustForkTest(PluginTestCase):
    def test_trust_and_untrust_target_the_universe_copy(self):
        """mv2 plugins trust NAME and untrust act on the universe copy that would run, not another copy of the same
        name, and say which copy they trusted; fragile because several copies share one name, and trusting the
        wrong one runs code the user never reviewed (PR #20 review 3, item 2)."""
        self.write_plugin("fork", where=self.home / ".multiverse" / "plugins")  # e.g. the bundled compaction
        directory = self.write_plugin("fork", {"description": "my fork"}, where=self.root / "plugins")
        self.enable("fork")
        self.assertEqual(plugins.entry(self.root, "fork").source, "personal")  # the untrusted copy hides nothing
        result = tool.run(self.root, plugin_action="trust", name="fork")
        self.assertEqual(Path(result["directory"]), directory.resolve())
        self.assertEqual(trust.state(directory), "trusted")
        self.assertEqual(result["overrides"], ["personal"])
        self.assertIn(str(directory.resolve()), tool.text("trust", result))
        self.assertEqual(plugins.entry(self.root, "fork").source, "universe")
        forgotten = tool.run(self.root, plugin_action="untrust", name="fork")
        self.assertTrue(forgotten["forgotten"])
        self.assertEqual(plugins.entry(self.root, "fork").source, "personal")

    def test_no_other_copy_stands_in_for_one_a_person_trusted(self):
        """A copy a person trusted that is edited, broken, gone, moved or relinked must be put back, trusted again or
        given up (mv2 plugins prune or remove), or the plugin turned off, before an agent starts (the user's decision of
        2026-12-02). Another copy of that name is there to find, so a break runs code the person replaced, such as a
        guard without their change, and nothing on the screen says so."""
        elsewhere, forks, checkout = self.work / "paths", self.work / "forks", self.work / "checkout"
        patcher = mock.patch.object(loader, "CHECKOUT", checkout)
        patcher.start()
        self.addCleanup(patcher.stop)
        pins = self.home / ".multiverse" / trust.FILE

        def write(name, where, label="own"):
            return self.write_plugin(name, {"module": "plugin", "api": "1.23", "extends": ["launch"],
                                            "permissions": ["harness.claude"],
                                            "version": "9.9.9" if label == "stand-in" else "1.0.0"},
                                     {"plugin.py": f"LABEL = {label!r}\ndef register(mv): pass\n"}, where=where)

        def approve(name):
            return tool.run(self.root, plugin_action="trust", name=name)

        def in_the_universe(name):
            folder = write(name, self.root / "plugins")
            approve(name)
            self.enable(name)
            return folder

        def linked(name):
            place = self.root / "plugins" / name
            place.parent.mkdir(exist_ok=True)
            place.symlink_to(write(name, forks))
            approve(name)
            self.enable(name)
            return place

        def installed(name):
            shown = plugins.install_preview(str(write(name, self.work / "source")), self.root)
            plugins.install_confirm(shown["key"], self.root)
            self.enable(name)
            return self.home / ".multiverse" / "plugins" / name

        def recorded(name):
            folder = write(name, elsewhere)
            plugins.set_enabled(self.root, name, True)
            return folder

        def edit_manifest(folder, **fields):
            data = json.loads((folder / "plugin.json").read_text())
            (folder / "plugin.json").write_text(json.dumps({**data, **fields}))

        def code(folder):
            (folder / "plugin.py").write_text("LABEL = 'edited'\ndef register(mv): pass\n")

        def gone_file(folder):
            (folder / "plugin.py").unlink()

        def other_harness(folder):
            edit_manifest(folder, permissions=["harness.codex"])

        def broken(folder):
            (folder / "plugin.json").write_text("{")

        def renamed(folder):
            edit_manifest(folder, name="another")

        def no_manifest(folder):
            (folder / "plugin.json").unlink()

        def deleted(folder):
            folder.unlink() if folder.is_symlink() else shutil.rmtree(folder)

        def moved(folder):
            folder.rename(folder.with_name(folder.name + "-old"))

        def relinked(folder):
            other = write(folder.name, self.work / "another", "relinked")
            deleted(folder)
            folder.symlink_to(other)

        def target_gone(folder):
            shutil.rmtree(folder.resolve())

        def unreadable_list(folder):
            pins.write_text("{")

        def launch(mode="spawn", family="claude"):
            loader.reset()
            return harness.launch_plan(
                harness.LaunchInfo(self.root, "a", "w", mode, family, family, (2, 1, 334), True))

        def label(name):
            loader.reset()
            found = plugins.entry(self.root, name)
            return loader.load(found).module.LABEL if found.usable else found.state

        again = (code, gone_file, other_harness)  # what a person can review and trust as it is now
        for place in (in_the_universe, linked, installed, recorded):
            for change in (*again, broken, renamed, no_manifest, deleted, moved, relinked, target_gone, unreadable_list):
                if change is target_gone and place is not linked or change is moved and place is linked:
                    continue
                name = f"{place.__name__}-{change.__name__}".replace("_", "-")
                with self.subTest(place=place.__name__, change=change.__name__), \
                        mock.patch.dict(os.environ, {"MV2_PLUGIN_PATH": str(elsewhere) if place is recorded else ""}):
                    folder = place(name)
                    real = folder.resolve()
                    write(name, checkout, "stand-in")
                    self.assertEqual(label(name), "own")
                    before = pins.read_bytes()
                    kept = {path: path.read_bytes() for path in real.iterdir() if path.is_file()}
                    link = os.readlink(folder) if folder.is_symlink() else None
                    change(folder)
                    try:
                        for mode in ("spawn", "resume"):
                            with self.assertRaises(LaunchRefused) as refused:
                                launch(mode)
                        said = str(refused.exception)
                        for part in (f"Plugin {name} can't be in this launch", str(folder), f"plugins disable {name}"):
                            self.assertIn(part, said)
                        self.assertFalse(plugins.entry(self.root, name).usable)  # it runs nowhere else either
                        [told] = [line for line in plugins.problems(self.root) if line.startswith(name)]
                        if change is unreadable_list:
                            self.assertIn(str(pins), said)
                            config.set_enabled(self.root, name, False)
                            continue
                        self.assertIn(told.rstrip("."), said)  # doctor says the same as the refusal
                        self.assertEqual(plugins.entry(self.root, name).manifest.version, "1.0.0")
                        self.assertEqual(f"plugins trust {name}" in said, change in again, said)
                        self.assertEqual("which also takes" in said, place is linked, said)
                        if place is not recorded or change not in again:  # whose own message says what to do
                            self.assertIn(f"plugins remove {name}" if place is installed else "plugins prune", said)
                        self.assertEqual(launch(family="codex").broken, {})  # as trusted, it is Claude's alone
                        if change in (broken, renamed, no_manifest, deleted):
                            with self.assertRaises((ValueError, OSError)):  # trusting it would run another copy
                                approve(name)
                            self.assertNotEqual(label(name), "stand-in")
                        config.set_enabled(self.root, name, False)
                        launch()  # turned off: the agent starts
                        config.set_enabled(self.root, name, True)
                    finally:
                        pins.write_bytes(before)
                        if folder.is_symlink():
                            folder.unlink()
                        real.mkdir(parents=True, exist_ok=True)
                        for path, text in kept.items():
                            path.write_bytes(text)
                        if link is not None:
                            folder.symlink_to(link)
                        shutil.rmtree(folder.with_name(folder.name + "-old"), ignore_errors=True)
                        loader.reset()
                    self.assertEqual(label(name), "own")  # put back
                    if change in again:
                        change(folder)
                        approve(name)  # or trusted again
                        loader.reset()
                        self.assertIn(plugins.entry(self.root, name).state, ("on", "loaded"))
                    (deleted if change in again else change)(folder)
                    if place is installed and folder.is_symlink():
                        folder.unlink()
                    if place is installed:
                        plugins.remove_installed(name)
                    else:
                        leftovers.remove(leftovers.find([real]))  # as mv2 plugins prune does
                    self.assertEqual(label(name), "stand-in")  # given up: the next copy runs
                    launch()
                    config.set_enabled(self.root, name, False)
                    shutil.rmtree(checkout / name)
        with self.subTest("renamed, in a folder of another name"):
            folder = in_the_universe("guard-real")
            other = folder.rename(folder.with_name("some-folder"))
            approve("guard-real")  # trusted where it is now: its old place asks for nothing
            self.assertEqual(label("guard-real"), "own")
            launch()
            write("guard-real", checkout, "stand-in")
            renamed(other)
            with self.assertRaisesRegex(LaunchRefused, f"Plugin guard-real can't be .*{other}"):
                launch()
            self.enable("guard-real", False)
        with self.subTest("a copy that comes first still runs"), \
                mock.patch.dict(os.environ, {"MV2_PLUGIN_PATH": str(elsewhere)}):
            for change in (code, broken, renamed, no_manifest, deleted):
                folder = in_the_universe("first")
                write("first", elsewhere, "comes first")
                change(folder)
                self.assertEqual(label("first"), "comes first")
                launch()
                shutil.rmtree(folder, ignore_errors=True)
            self.enable("first", False)
        def removed(place):
            place.unlink()

        def leads_elsewhere(place):
            place.unlink()
            place.symlink_to(write("lent", self.work / "another", "untrusted"))

        def a_folder_instead(place):
            place.unlink()
            write("lent", place.parent, "untrusted")

        def folder_gone(place):
            shutil.rmtree(place.resolve())

        def plugins_replaced(place):
            place.parent.unlink()
            place.parent.mkdir()

        def gone_through_plugins(place):  # plugins/ itself is the link, and stays
            shutil.rmtree(place)

        for change in (removed, leads_elsewhere, a_folder_instead, folder_gone, plugins_replaced, gone_through_plugins):
            with self.subTest("a link to a folder that another universe trusted too", change=change.__name__):
                lender = self.subverse(f"lender-{change.__name__}".replace("_", "-"))
                lent = write("lent", lender / "plugins")
                config.set_enabled(lender, "lent", True)
                tool.run(lender, plugin_action="trust", name="lent")
                ours, kept = self.root / "plugins", self.root / "plugins-kept"
                if change in (plugins_replaced, gone_through_plugins):  # plugins/ itself is the link
                    ours.rename(kept)
                    ours.symlink_to(lender / "plugins")
                else:
                    (ours / "lent").symlink_to(lent)
                self.enable("lent")
                write("lent", checkout, "stand-in")
                approve("lent")  # trusted from here too
                self.assertEqual((label("lent"), launch().broken), ("own", {}))
                change(ours / "lent")
                try:
                    with self.assertRaises(LaunchRefused) as refused:
                        launch()
                    said = str(refused.exception)
                    self.assertEqual("Put the link back" in said, change not in (folder_gone, gone_through_plugins), said)
                    for part in (f"mv2 plugins prune {lent.resolve()}", "plugins disable lent",
                                 f"which also takes back the trust of universe {lender.resolve()}, so it "
                                 "has to be trusted there again"):
                        self.assertIn(part, said)
                    self.assertNotIn("remove the link", said)
                    loader.reset()
                    own = plugins.entry(lender, "lent")  # trusted from here, it is still the lender's own
                    gone = change in (folder_gone, gone_through_plugins)
                    self.assertEqual((own.source, own.usable, own.state == "changed"), ("universe", not gone, gone))
                    leftovers.remove(leftovers.find([lent]))
                    self.assertEqual(label("lent"), "stand-in")  # given up, for both
                    launch()
                finally:
                    if change in (plugins_replaced, gone_through_plugins):
                        ours.rmdir() if not ours.is_symlink() else ours.unlink()
                        kept.rename(ours)
                    elif (ours / "lent").is_symlink():
                        (ours / "lent").unlink()
                    else:
                        shutil.rmtree(ours / "lent", ignore_errors=True)
                    self.enable("lent", False)
                    shutil.rmtree(checkout / "lent")
        with self.subTest("one folder, trusted through links in two universes and by its own"):
            lender, second = self.subverse("owner"), self.subverse("second")
            owned = write("many", lender / "plugins")
            for root in (lender, second, self.root):
                (root / "plugins").mkdir(exist_ok=True)
                if root is not lender:
                    (root / "plugins" / "many").symlink_to(owned)
                tool.run(root, plugin_action="trust", name="many")
                config.set_enabled(root, "many", True)
            code(owned)  # the owner edits it and trusts it again: it forgets no link
            tool.run(lender, plugin_action="trust", name="many")
            self.assertEqual(set(json.loads(pins.read_text())["plugins"][str(owned.resolve())]["places"]), {
                str(root.resolve() / "plugins" / "many") for root in (lender, second, self.root)})
            write("many", checkout, "stand-in")
            for root in (second, self.root):
                (root / "plugins" / "many").unlink()
                loader.reset()
                self.assertEqual(plugins.entry(root, "many").state, "changed")
            with self.assertRaisesRegex(LaunchRefused, "takes back the trust of 2 other universes"):
                launch()
            self.assertTrue(plugins.entry(lender, "many").usable)
            self.enable("many", False)
        with self.subTest("trusted through a link here, the folder nobody's: prune, and whom that concerns"):
            folder = linked("shared")
            target_gone(folder)
            also = "which also takes it from any other universe that uses that folder"
            with self.assertRaisesRegex(LaunchRefused, f"plugins prune .* {also}"):
                launch()
            folder.unlink()
            self.enable("shared", False)
        with self.subTest("a trusted copy that a link here also leads to is named as itself"):
            folder = in_the_universe("three")
            (self.root / "plugins" / "alias").symlink_to(folder)
            deleted(folder)
            with self.assertRaisesRegex(LaunchRefused, f"three's trusted copy, {folder}, is gone"):
                launch()
            (self.root / "plugins" / "alias").unlink()
            self.enable("three", False)
        with self.subTest("a link by another name to the same trusted files is that copy"):
            folder = linked("same")
            write("same", checkout, "stand-in")
            moved(folder)
            self.assertEqual(label("same"), "own")
            launch()
            self.enable("same", False)
        with self.subTest("a recorded folder that went while the plugin was off: the person may turn on another copy"), \
                mock.patch.dict(os.environ, {"MV2_PLUGIN_PATH": str(elsewhere)}):
            folder = recorded("moves")
            write("moves", checkout, "stand-in")
            deleted(folder)
            self.assertEqual(label("moves"), "changed")  # on: held, whoever asks
            plugins.set_enabled(self.root, "moves", False)
            plugins.set_enabled(self.root, "moves", True)
            self.assertEqual(label("moves"), "stand-in")
            launch()
            self.enable("moves", False)
        for place, change in ((place, change) for place in (in_the_universe, installed) for change in (
                "swapped", "relinked", "case")):
            if place is installed and change == "relinked":
                continue  # nothing is installed into a folder that is a link
            name = f"folder-{place.__name__}-{change}".replace("_", "-")
            with self.subTest("the plugins folder itself, or the case of a name", place=place.__name__, change=change):
                real = (self.root if place is in_the_universe else self.home / ".multiverse") / "plugins"
                real.mkdir(exist_ok=True)
                aside, empty = real.with_name("plugins-old"), self.work / f"empty-{name}"
                empty.mkdir()
                if change == "relinked":  # a link when the copy was trusted, and led elsewhere since
                    real.rename(aside)
                    real.symlink_to(aside)
                folder = place(name)
                write(name, checkout, "stand-in")
                self.assertEqual(label(name), "own")
                try:
                    if change == "case":
                        folder.rename(folder.with_name(name.capitalize()))
                    else:
                        real.unlink() if change == "relinked" else real.rename(aside)
                        real.symlink_to(empty)
                    with self.assertRaises(LaunchRefused) as refused:
                        launch()
                    self.assertIn(f"Plugin {name} can't be", str(refused.exception))
                    self.assertNotIn("plugins trust", str(refused.exception))
                finally:
                    if change == "case":
                        folder.with_name(name.capitalize()).rename(folder)
                    else:
                        real.unlink()
                        aside.rename(real)
                loader.reset()
                self.assertEqual(label(name) if change != "relinked" else "own", "own")
                self.enable(name, False)
        with self.subTest("a plugins folder that was a link when a copy was trusted, before links were recorded"):
            real = self.root / "plugins"
            real.rename(real.with_name("plugins-old"))
            real.symlink_to(real.with_name("plugins-old"))
            folder = in_the_universe("through")
            data = json.loads(pins.read_text())
            for record in data["plugins"].values():
                record.pop("places", None)
            pins.write_text(json.dumps(data))
            write("through", checkout, "stand-in")
            self.assertEqual(label("through"), "own")
            deleted(folder)
            with self.assertRaisesRegex(LaunchRefused, "Plugin through can't be"):
                launch()
            self.enable("through", False)
            real.unlink()
            real.with_name("plugins-old").rename(real)
        with self.subTest("a universe reached through a link is the same universe"):
            folder = in_the_universe("same-universe")
            write("same-universe", checkout, "stand-in")
            (self.work / "link").symlink_to(self.root)
            loader.reset()
            self.assertEqual(plugins.entry(self.work / "link", "same-universe").source, "universe")
            self.assertTrue(plugins.entry(self.work / "link", "same-universe").usable)
            self.enable("same-universe", False)
        with self.subTest("a recorded folder the person spells in another case, where the file system takes either"):
            folder = write("oddly", elsewhere)
            other = folder.with_name("ODDLY")
            write("oddly", checkout, "stand-in")
            with mock.patch.dict(os.environ, {"MV2_PLUGIN_PATH": str(other if other.exists() else folder)}):
                plugins.set_enabled(self.root, "oddly", True)
                self.assertEqual(label("oddly"), "own")
                launch()
            self.assertEqual(label("oddly"), "own")  # found by its record alone
            self.enable("oddly", False)
        with self.subTest("one that takes another's name hides neither it nor what it was"):
            for name in ("a-thief", "z-thief"):  # found before the one whose name it takes, and after
                thief, victim = in_the_universe(name), in_the_universe("victim")
                edit_manifest(thief, name="victim")
                with self.assertRaises(LaunchRefused) as refused:
                    launch()
                self.assertIn(f"Plugin {name} can't be", str(refused.exception))
                self.assertNotIn("victim can't", str(refused.exception))
                self.assertEqual(label("victim"), "own")
                for folder in (thief, victim):
                    shutil.rmtree(folder)
                    leftovers.remove(leftovers.find([folder]))
                self.enable(name, False)
                self.enable("victim", False)
        with self.subTest("a copy nobody trusted hides nothing"):
            write("plain", self.root / "plugins")
            write("plain", checkout, "stand-in")
            self.enable("plain")
            self.assertEqual(label("plain"), "stand-in")
            launch()
        with self.subTest("nor does it hide the one that was trusted"):
            folder = installed("both")
            write("both", self.root / "plugins", "never trusted")
            write("both", checkout, "stand-in")
            for change in (code, deleted):
                change(folder)
                with self.assertRaises(LaunchRefused) as refused:
                    launch()
                self.assertIn(str(folder), str(refused.exception))
            self.enable("both", False)
        with self.subTest("what another universe trusted asks nothing here, nor does one that is gone"):
            other = self.subverse("other")
            folder = write("theirs", other / "plugins")
            trust.trust(folder)
            write("theirs", checkout, "stand-in")
            self.enable("theirs")
            shutil.rmtree(folder)
            self.assertEqual(label("theirs"), "stand-in")
            shutil.rmtree(other)
            launch()
        def as_main_wrote_it():  # a trust record keeps no link there
            data = json.loads(pins.read_text())
            for record in data["plugins"].values():
                record.pop("places", None)
            pins.write_text(json.dumps(data))

        for change in (target_gone, broken, no_manifest, code):
            with self.subTest("trusted before this update, through a link that is still there", change=change.__name__):
                name = f"main-{change.__name__}".replace("_", "-")
                folder = linked(name)
                as_main_wrote_it()
                loop = folder.with_name("a-loop")
                loop.symlink_to(loop)  # a link that leads nowhere hides no other
                write(name, checkout, "stand-in")
                self.assertEqual(label(name), "own")
                launch()
                change(folder)
                try:
                    with self.assertRaisesRegex(LaunchRefused, f"Plugin {name} can't be .*{folder}"):
                        launch()
                    self.assertTrue([line for line in plugins.problems(self.root) if line.startswith(name)])
                finally:
                    for link in (loop, folder):
                        link.unlink()
                    self.enable(name, False)
        with self.subTest("a record with one link, as it was written at first, means that one"):
            folder = linked("single")
            data = json.loads(pins.read_text())
            record = data["plugins"][str(folder.resolve())]
            [record["place"]] = record.pop("places")
            pins.write_text(json.dumps(data))
            write("single", checkout, "stand-in")
            self.assertEqual(label("single"), "own")
            folder.unlink()
            with self.assertRaisesRegex(LaunchRefused, f"single's trusted copy, {folder}, is gone"):
                launch()
            folder.symlink_to(forks / "single")
            approve("single")  # and is kept as the list is written
            places = json.loads(pins.read_text())["plugins"][str(folder.resolve())]["places"]
            self.assertEqual(set(places), {str(folder)})
            folder.unlink()
            self.enable("single", False)
        with self.subTest("a link to nothing, or in the personal folder, was never a trusted copy"):
            (self.root / "plugins" / "nothing").symlink_to(self.work / "not-there")
            write("nothing", checkout, "stand-in")
            self.enable("nothing")
            other = write("mine", elsewhere)
            trust.trust(other)  # as turning it on by its path in another universe does
            (self.home / ".multiverse" / "plugins" / "mine").symlink_to(other)
            self.enable("mine")
            code(other)  # a personal plugin runs as it is
            self.assertEqual((label("nothing"), label("mine")), ("stand-in", "edited"))
            launch()
            for name in ("nothing", "mine"):
                self.enable(name, False)
            (self.root / "plugins" / "nothing").unlink()
            (self.home / ".multiverse" / "plugins" / "mine").unlink()
        with self.subTest("trusted before this update: the link's place isn't known, so nothing is refused for it"):
            folder = linked("older")
            data = json.loads(pins.read_text())
            for record in data["plugins"].values():
                record.pop("places", None)
            pins.write_text(json.dumps(data))
            write("older", checkout, "stand-in")
            deleted(folder)
            self.assertEqual(label("older"), "stand-in")
            launch()
            self.enable("older", False)
        with self.subTest("doctor names the universe whose settings can't be used"), \
                mock.patch.dict(os.environ, {"MV2_PLUGIN_PATH": str(elsewhere)}):
            self.write_plugin("sets", {"module": "plugin", "settings": {"version": 1}},
                              {"plugin.py": "def register(mv): pass\n"}, where=elsewhere)
            self.enable("sets")
            path = self.root / "plugin-settings" / "sets.json"
            path.parent.mkdir(exist_ok=True)
            path.write_text("[]")
            loader.reset()
            [line] = [line for line in plugins.problems(self.root) if line.startswith("sets")]
            self.assertTrue(line.endswith(f"(in {self.root})"), line)

    def test_a_universe_that_moved_asks_for_its_plugins_to_be_trusted_again(self):
        """Trust goes by a folder's path, so in a moved universe nothing is trusted and another copy of a plugin is there
        to run. A break runs it without a word, and mv2 move itself is one way to get there."""
        checkout = self.work / "checkout"
        patcher = mock.patch.object(loader, "CHECKOUT", checkout)
        patcher.start()
        self.addCleanup(patcher.stop)
        pins = self.home / ".multiverse" / trust.FILE

        def write(where, label="own"):
            return self.write_plugin("guard", {"module": "plugin", "api": "1.23", "extends": ["launch"],
                                               "permissions": ["harness.claude"]},
                                     {"plugin.py": f"LABEL = {label!r}\ndef register(mv): pass\n"}, where=where)

        def universe(name):
            root = self.subverse(name)
            write(root / "plugins")
            tool.run(root, plugin_action="trust", name="guard")
            config.set_enabled(root, "guard", True)
            return root

        def label(root):
            loader.reset()
            found = plugins.entry(root, "guard")
            return loader.load(found).module.LABEL if found.usable else found.state

        def launch(root, family="claude"):
            loader.reset()
            return harness.launch_plan(harness.LaunchInfo(root, "a", "w", "spawn", family, family, (2, 1, 334), True))

        def by_mv2(root, new):
            said = move.cli_run(self.root, target=root.name, destination=str(new.parent.parent), subverse=True)
            again = f"mv2 -u {new} plugins trust guard"
            self.assertIn(f"Review the plugins you trusted there, then trust them again: {again}", said)

        def by_hand(root, new):
            root.rename(new)

        def leaving_a_link(root, new):
            root.rename(new)
            root.symlink_to(new)

        def replaced(root, new):  # another universe is in its old place now
            root.rename(new)
            (root / "plugins").mkdir(parents=True)
            (root / "universe.json").write_text(json.dumps({"id": "00000000-0000-4000-8000-000000000000", "name": "x"}))

        write(checkout, "stand-in")
        there = self.subverse("there")
        (there / "subverses").mkdir(exist_ok=True)
        for how in (by_mv2, by_hand, leaving_a_link, replaced):
            with self.subTest(how.__name__):
                root = universe(how.__name__.replace("_", "-"))
                new = there / "subverses" / root.name
                self.assertEqual(label(root), "own")
                how(root, new)
                self.assertEqual(label(new), "changed")
                with self.assertRaises(LaunchRefused) as refused:
                    launch(new)
                said, old, here = str(refused.exception), root / "plugins" / "guard", new / "plugins" / "guard"
                for part in (f"{here}, was trusted at {old}, before this universe moved", "mv2 plugins trust guard",
                             f"mv2 plugins prune {old}"):
                    self.assertIn(part, said)
                [told] = [line for line in plugins.problems(new) if line.startswith("guard")]
                self.assertIn(told.rstrip("."), said)
                self.assertEqual(launch(new, "codex").broken, {})  # as trusted, it is Claude's alone
                tool.run(new, plugin_action="trust", name="guard")
                self.assertEqual(label(new), "own")
                launch(new)
                (here / "plugin.py").write_text("LABEL = 'edited'\n")  # its own record counts from now on
                data = json.loads(pins.read_text())
                data["plugins"][str(old)] = data["plugins"].pop(str(old))  # whichever the list names last
                pins.write_text(json.dumps(data))
                with self.assertRaisesRegex(LaunchRefused, "changed since it was trusted"):
                    launch(new)
                config.set_enabled(new, "guard", False)
        with self.subTest("given up where it was"):
            root = universe("given-up")
            new = there / "subverses" / "given-up"
            root.rename(new)
            leftovers.remove(leftovers.find([root / "plugins" / "guard"]))
            self.assertEqual(label(new), "stand-in")
            launch(new)
        with self.subTest("a copy of a universe that is still there was never trusted"):
            root = universe("copied")
            copy = there / "subverses" / "copied"
            shutil.copytree(root, copy)
            self.assertEqual((label(root), label(copy)), ("own", "stand-in"))
            launch(copy)
        with self.subTest("a record from before, with no universe in it, is no refusal by itself"):
            root = universe("before")
            data = json.loads(pins.read_text())
            data["plugins"][str((root / "plugins" / "guard").resolve())].pop("places")
            pins.write_text(json.dumps(data))
            new = there / "subverses" / "before"
            root.rename(new)
            self.assertEqual(label(new), "stand-in")
            launch(new)
        with self.subTest("nor is one whose universe cannot be told any more"):
            root = universe("no-id")
            new = there / "subverses" / "no-id"
            root.rename(new)
            (new / "universe.json").write_text("{")
            self.assertEqual(label(new), "stand-in")
            data = json.loads(pins.read_text())
            data["plugins"][str((root / "plugins" / "guard"))]["places"] = {str(root / "plugins" / "guard"): None}
            pins.write_text(json.dumps(data))  # nor then, when neither is known
            root.symlink_to(new)
            self.assertEqual(label(new), "stand-in")
            root.unlink()
        for left in ("nothing", "no plugin.json", "a broken one", "another plugin", "a link to nothing"):
            with self.subTest("moved with a copy nobody can trust again", left=left):
                root = universe(f"left-{left}".replace(" ", "-").replace(".", "-"))
                copy = root / "plugins" / "guard"
                if left == "no plugin.json":
                    (copy / "plugin.json").unlink()
                elif left == "a broken one":
                    (copy / "plugin.json").write_text("{")
                elif left == "another plugin":
                    data = json.loads((copy / "plugin.json").read_text())
                    (copy / "plugin.json").write_text(json.dumps({**data, "name": "another"}))
                else:
                    shutil.rmtree(copy)
                    if left == "a link to nothing":
                        copy.symlink_to(self.work / "not-there")
                new = there / "subverses" / root.name
                said = move.cli_run(self.root, target=root.name, destination=str(there), subverse=True)
                self.assertEqual(said, f"Moved subverse {root.name} to {new}.")
                with self.assertRaises(LaunchRefused) as refused:
                    launch(new)
                self.assertNotIn("plugins trust guard", str(refused.exception))
                config.set_enabled(new, "guard", False)
        with self.subTest("a subverse that moved along is named too"):
            outer = self.subverse("outer")
            inner = templates.create(outer / "subverses" / "inner", "inner", workdir=self.work / "project")
            write(inner / "plugins")
            tool.run(inner, plugin_action="trust", name="guard")
            config.set_enabled(inner, "guard", True)
            new = there / "subverses" / "outer"
            said = move.cli_run(self.root, target="outer", destination=str(there), subverse=True)
            self.assertIn(f"mv2 -u {new / 'subverses' / 'inner'} plugins trust guard", said)
        for where in ("there", "moved"):
            with self.subTest("a pipe at plugin.json is never waited on", where=where):
                root = universe(f"pipe-{where}")
                (root / "plugins" / "guard" / "plugin.json").unlink()
                os.mkfifo(root / "plugins" / "guard" / "plugin.json")
                new = there / "subverses" / root.name if where == "moved" else root
                said = []

                def use():
                    if where == "moved":
                        said.append(move.cli_run(self.root, target=root.name, destination=str(there), subverse=True))
                    try:
                        launch(new)
                    except LaunchRefused as refused:
                        said.append(str(refused))
                thread = threading.Thread(target=use, daemon=True)
                thread.start()
                thread.join(20)
                waiting = thread.is_alive()
                if waiting:  # let it go, so that nothing is left behind
                    os.close(os.open(new / "plugins" / "guard" / "plugin.json", os.O_RDWR | os.O_NONBLOCK))
                self.assertFalse(waiting)
                self.assertIn("Plugin guard can't be in this launch", said[-1])
                self.assertNotIn("plugins trust guard", " ".join(said))
                config.set_enabled(new, "guard", False)
        for what in ("unreadable", "a pipe", "a folder", "a device"):
            with self.subTest("mv2's own copy of a trusted plugin is never waited on", plugin_json=what):
                root = universe(f"saved-{what}".replace(" ", "-"))
                folder = root / "plugins" / "guard"
                (folder / "plugin.py").write_text(f"LABEL = {what!r}\ndef register(mv): pass\n")  # a copy of its own
                tool.run(root, plugin_action="trust", name="guard")
                record = json.loads(pins.read_text())["plugins"][str(folder.resolve())]
                file = trust.cache_directory(record["fingerprint"]) / "plugin.json"
                file.parent.chmod(0o700)
                if what == "unreadable":
                    file.chmod(0)
                else:
                    file.unlink()
                    {"a pipe": os.mkfifo, "a folder": os.mkdir,
                     "a device": lambda path: path.symlink_to("/dev/null")}[what](file)
                said = []
                thread = threading.Thread(target=lambda: said.append(trust.when_trusted(folder.resolve())), daemon=True)
                thread.start()
                thread.join(20)
                waiting = thread.is_alive()
                if waiting:  # let it go, and keep later rows from waiting on it
                    os.close(os.open(file, os.O_RDWR | os.O_NONBLOCK))
                    file.unlink()
                self.assertFalse(waiting)
                self.assertEqual(said, [None])
                with self.assertRaisesRegex(LaunchRefused, "Plugin guard can't be in this launch"):
                    launch(root)
                config.set_enabled(root, "guard", False)
        with self.subTest("a move that is done is said, whatever the listing after it meets"):
            root = universe("listed")
            with mock.patch.object(loader, "entries", side_effect=OSError("no disk")):
                said = move.cli_run(self.root, target="listed", destination=str(there), subverse=True)
            self.assertEqual(said, f"Moved subverse listed to {there / 'subverses' / 'listed'}.")
        with self.subTest("moved without its copy"):
            root = universe("without")
            new = there / "subverses" / "without"
            root.rename(new)
            shutil.rmtree(new / "plugins" / "guard")
            with self.assertRaises(LaunchRefused) as refused:
                launch(new)
            self.assertNotIn("plugins trust guard", str(refused.exception))
            self.assertIn("before this universe moved", str(refused.exception))

    def test_a_persons_listing_completes_older_trust_records(self):
        """A record from before this update names neither its universe nor the link that leads to the copy, so a move of
        either goes unnoticed. The person's own mv2 fills both in while the files are exactly those trusted. A break
        leaves updated universes unguarded, or lets an agent's mv2, or files nobody trusted, change the trust list."""
        pins, forks = self.home / ".multiverse" / trust.FILE, self.work / "forks"
        plugins_folder = self.root / "plugins"
        plugins_folder.mkdir()

        def record(folder):
            return json.loads(pins.read_text())["plugins"][str(folder.resolve())]

        def older(folder):
            data = json.loads(pins.read_text())
            data["plugins"][str(folder.resolve())].pop("places", None)
            pins.write_text(json.dumps(data))
            loader.reset()

        def listing(agent=False):
            loader.reset()
            with mock.patch.object(plugins, "from_agent", return_value=agent):
                plugins.listing(self.root)

        identity = trust.universe_of(plugins_folder / "any")
        self.assertTrue(identity)
        own = self.write_plugin("own", where=plugins_folder)
        target = self.write_plugin("linked", where=forks)
        (plugins_folder / "linked").symlink_to(target)
        for name, folder in (("own", own), ("linked", target)):
            tool.run(self.root, plugin_action="trust", name=name)
            self.enable(name)
            complete = record(folder)
            self.assertEqual(complete["places"], {str(plugins_folder.resolve() / name): identity})
            older(folder)
            before = pins.read_bytes()
            listing(agent=True)
            self.assertEqual(pins.read_bytes(), before)  # an agent's mv2 never writes it
            listing()
            self.assertEqual(record(folder), complete)  # the same fingerprint and date, and what was missing
            before = pins.read_bytes()
            listing()
            self.assertEqual(pins.read_bytes(), before)  # once
        with self.subTest("nor over a record changed meanwhile"):
            older(own)
            real = trust.verify

            def meanwhile(directory):
                found = real(directory)
                if Path(directory) == own.resolve():
                    data = json.loads(pins.read_text())
                    data["plugins"].pop(str(own.resolve()))  # a person untrusts it
                    pins.write_text(json.dumps(data))
                return found
            place = plugins_folder.resolve() / "own"
            kept = pins.read_bytes()
            with mock.patch.object(trust, "verify", meanwhile):
                self.assertFalse(trust.keep_place(place))
            self.assertNotIn(str(own.resolve()), json.loads(pins.read_text())["plugins"])
            pins.write_bytes(kept)
        with self.subTest("nor over one that now trusts other files"):
            older(own)

            def trusted_otherwise(directory):
                found = real(directory)
                data = json.loads(pins.read_text())
                data["plugins"][str(own.resolve())]["fingerprint"] = "sha256:" + "0" * 64
                pins.write_text(json.dumps(data))
                return found
            kept = pins.read_bytes()
            with mock.patch.object(trust, "verify", trusted_otherwise):
                self.assertFalse(trust.keep_place(place))
            self.assertNotIn("places", record(own))
            pins.write_bytes(kept)
        with self.subTest("event types are added once, and only to the files they are of"):
            value = record(own)["fingerprint"]
            data = json.loads(pins.read_text())
            data["plugins"][str(own.resolve())].pop("events")
            pins.write_text(json.dumps(data))
            self.assertFalse(trust.keep_events(own, "sha256:" + "0" * 64, ["agent.status"]))
            self.assertNotIn("events", record(own))
            self.assertTrue(trust.keep_events(own, value, ["agent.status"]))
            self.assertFalse(trust.keep_events(own, value, ["agent.exit"]))
            self.assertEqual(record(own)["events"], ["agent.status"])
        with self.subTest("not while its files differ"):
            older(own)
            self.write_plugin("own", {"description": "edited"}, where=plugins_folder)
            before = pins.read_bytes()
            listing()
            self.assertEqual(pins.read_bytes(), before)
        with self.subTest("nor for a link that leads to what nobody trusted, and the listing says so"):
            older(target)
            other = self.write_plugin("linked", {"description": "other"}, where=self.work / "other")
            (plugins_folder / "linked").unlink()
            (plugins_folder / "linked").symlink_to(other)
            self.write_plugin("linked", where=self.home / ".multiverse" / "plugins")  # what runs instead
            before = pins.read_bytes()
            listing()
            self.assertEqual(pins.read_bytes(), before)
            said = tool.text("list", tool.run(self.root, plugin_action="list"))
            self.assertIn(f"{plugins_folder / 'linked'} is a link to {other.resolve()}, which nobody trusted", said)
        with self.subTest("a trust list that is damaged or read only is left alone"):
            pins.write_text("{")
            listing()
            self.assertEqual(pins.read_text(), "{")
