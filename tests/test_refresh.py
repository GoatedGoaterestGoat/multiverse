"""Refresh updates unedited definition files from the template and never overwrites local edits."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse.plugins import loader
from multiverse.universe import shipped_harnesses, templates
from multiverse.store import read, write
from multiverse.tools import refresh
from isolation import isolate


class RefreshTest(unittest.TestCase):
    def setUp(self):
        isolate(self)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name).resolve()
        self.template = self.work / "template"
        write(self.template / "universe.json", {"schema": 1, "name": "template", "workspace": ".."})
        self.put("bootstrap.md", "Bootstrap v1\n")
        self.put("skills/coordination/SKILL.md", "Coordinate v1\n")
        self.put("harnesses/codex/harness.json", '{"schema": 2, "adapter": "codex", "settings": {}}\n')
        write(self.template / "subverses" / "child" / "universe.json", {"schema": 1, "name": "child", "workspace": ".."})
        self.put("subverses/child/bootstrap.md", "Child v1\n")
        self.root = templates.create(self.work / "project" / ".multiverse", "project", str(self.template), self.work / "project")

    def put(self, path, text, base=None):
        target = (base or self.template) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def plan(self, **options):
        return refresh.run(self.root, **options)["universes"][0]

    def actions(self, **options):
        return {change["path"]: change["action"] for change in self.plan(**options)["changes"]}

    def test_harness_readers_refuse_special_files(self):
        """A FIFO in a harness definition must neither wait for a writer nor look like a local deletion."""
        path = self.root / "harnesses/codex/harness.json"
        path.unlink()
        pipe = self.work / "pipe"
        os.mkfifo(pipe)
        probe = """
import sys
from pathlib import Path
from multiverse import harnesses
from multiverse.tools import doctor, refresh

root = Path(sys.argv[1])
if sys.argv[2] == "load":
    harnesses.load(root, "codex")
elif sys.argv[2] == "refresh":
    refresh.run(root)
else:
    doctor.cli_run(root)
"""
        for kind, make in (("pipe", lambda: os.mkfifo(path)),
                           ("link to pipe", lambda: path.symlink_to(pipe)),
                           ("directory", path.mkdir)):
            make()
            try:
                for reader in ("load", "refresh", "doctor"):
                    with self.subTest(kind=kind, reader=reader):
                        result = subprocess.run([sys.executable, "-c", probe, str(self.root), reader],
                                                capture_output=True, text=True, timeout=5)
                        output = result.stdout + result.stderr
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(str(path), output)
                        self.assertIn("cannot be read: not a regular file. Replace it with a regular file", output)
                        self.assertNotIn("[Errno 22]", output)
            finally:
                if kind == "directory":
                    path.rmdir()
                else:
                    path.unlink()

    def test_refresh_never_blocks_on_a_special_definition(self):
        """A FIFO can arrive before planning or while apply or diff reopens the same definition."""
        pipe = self.work / "pipe"
        os.mkfifo(pipe)
        self.put("bootstrap.md", "Bootstrap v2\n")
        probe = """
import os
import sys
from pathlib import Path
from multiverse.tools import refresh

root, path, phase, operation = sys.argv[1:]
path = Path(path)
if phase == "after plan":
    plan = refresh.templates.refresh_plan
    def swapped(*args, **kwargs):
        answer = plan(*args, **kwargs)
        path.unlink()
        os.mkfifo(path)
        return answer
    refresh.templates.refresh_plan = swapped
elif phase == "after backup":
    copystat = refresh.templates.shutil.copystat
    def swapped(source, target, **options):
        copystat(source, target, **options)
        if Path(source) == path:
            path.unlink()
            os.mkfifo(path)
    refresh.templates.shutil.copystat = swapped
refresh.run(Path(root), diff=operation == "diff", apply=operation == "apply")
"""
        for location, phase, kind, operation in (
            ("template", "before plan", "pipe", "plan"),
            ("universe", "before plan", "link", "plan"),
            ("universe", "before plan", "directory", "plan"),
            ("template", "after plan", "pipe", "diff"),
            ("template", "after plan", "pipe", "apply"),
            ("universe", "after plan", "pipe", "apply"),
            ("universe", "after backup", "pipe", "apply"),
        ):
            with self.subTest(location=location, phase=phase, kind=kind, operation=operation):
                path = (self.template if location == "template" else self.root) / "bootstrap.md"
                original = path.read_bytes()
                if phase == "before plan":
                    path.unlink()
                    if kind == "link":
                        path.symlink_to(pipe)
                    elif kind == "directory":
                        path.mkdir()
                    else:
                        os.mkfifo(path)
                try:
                    result = subprocess.run([sys.executable, "-c", probe, str(self.root), str(path), phase, operation],
                                            capture_output=True, text=True, timeout=5)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"{path}: cannot be read: not a regular file", result.stderr)
                    if kind == "directory":
                        self.assertTrue(path.is_dir())
                    elif kind == "link":
                        self.assertTrue(path.is_symlink())
                    else:
                        self.assertTrue(path.is_fifo())
                    if location == "template":
                        self.assertEqual((self.root / "bootstrap.md").read_text(), "Bootstrap v1\n")
                finally:
                    if path.is_dir():
                        path.rmdir()
                    else:
                        path.unlink()
                    path.write_bytes(original)

    def test_refresh_never_overwrites_or_resurrects_local_state(self):
        """refresh decides each file from manifest, template and local hashes: unedited files update with a backup,
        edits and deletions are kept, a missing manifest means unknown, a file new to the template is added, take
        refuses paths outside it, and a template that is gone is refused naming the universe and how to compare;
        fragile because a missing manifest flips the default, and a break silently overwrites a user's edited bootstrap
        or harness.json, including copying a parent's template over a subverse's own source (LC-7, LC-13, LC-14)."""
        manifest = (self.root / templates.MANIFEST).read_text()
        with self.subTest('a dry run writes nothing'):
            self.put("bootstrap.md", "Bootstrap v2\n")
            self.put("skills/review/SKILL.md", "Review v1\n")
            self.assertEqual(self.actions(), {"bootstrap.md": "update", "skills/review/SKILL.md": "add"})
            self.assertEqual((self.root / "bootstrap.md").read_text(), "Bootstrap v1\n")
            self.assertFalse((self.root / "skills/review/SKILL.md").exists())
            self.assertEqual((self.root / templates.MANIFEST).read_text(), manifest)
            self.assertFalse((self.root / "trash").exists())
        with self.subTest('apply updates unedited files, adds new ones and saves the replaced copy'):
            result = self.plan(apply=True)
            self.assertEqual(sorted(result["applied"]["written"]), ["bootstrap.md", "skills/review/SKILL.md"])
            self.assertEqual((self.root / "bootstrap.md").read_text(), "Bootstrap v2\n")
            self.assertEqual((self.root / "skills/review/SKILL.md").read_text(), "Review v1\n")
            backup = Path(result["applied"]["trash"])
            self.assertEqual((backup / "bootstrap.md").read_text(), "Bootstrap v1\n")
            self.assertEqual(read(backup / ".removed.json")["files"], ["bootstrap.md"])
            self.assertEqual(self.plan()["changes"], [])
        with self.subTest('local edits are kept, and conflicts need take'):
            self.put("bootstrap.md", "My bootstrap\n", self.root)
            self.assertEqual(self.actions(), {"bootstrap.md": "local"})
            self.put("bootstrap.md", "Bootstrap v3\n")
            self.assertEqual(self.actions(apply=True), {"bootstrap.md": "conflict"})
            self.assertEqual((self.root / "bootstrap.md").read_text(), "My bootstrap\n")
            self.assertEqual(self.actions(), {"bootstrap.md": "conflict"})
            self.assertEqual(self.actions(take=["bootstrap.md"], apply=True), {"bootstrap.md": "update"})
            self.assertEqual((self.root / "bootstrap.md").read_text(), "Bootstrap v3\n")
            self.assertEqual(self.plan()["changes"], [])
        with self.subTest('local deletions stay deleted, and template removals are only reported'):
            (self.root / "skills/coordination/SKILL.md").unlink()
            (self.template / "harnesses/codex/harness.json").unlink()
            self.assertEqual(self.actions(apply=True), {"skills/coordination/SKILL.md": "deleted",
                                                        "harnesses/codex/harness.json": "removed"})
            self.assertFalse((self.root / "skills/coordination/SKILL.md").exists())
            self.assertTrue((self.root / "harnesses/codex/harness.json").exists())
            # Back as they were installed, so that only the next case's changes differ.
            self.put("skills/coordination/SKILL.md", "Coordinate v1\n", self.root)
            self.put("harnesses/codex/harness.json", '{"schema": 2, "adapter": "codex", "settings": {}}\n')
        with self.subTest('without a manifest, differences are unknown until taken'):
            (self.root / templates.MANIFEST).unlink()
            self.put("harnesses/codex/harness.json",
                     '{"schema": 2, "adapter": "codex", "settings": {"inbox_bridge": true}}\n', self.root)
            self.put("bootstrap.md", "Bootstrap v4\n")
            self.assertEqual(self.actions(apply=True),
                             {"bootstrap.md": "unknown", "harnesses/codex/harness.json": "unknown"})
            self.assertEqual((self.root / "bootstrap.md").read_text(), "Bootstrap v3\n")
            # Kept files now count as local edits of the current template; a harness file, which could otherwise
            # merge from a base it never had, stays a whole-file conflict.
            self.assertEqual(self.actions(), {"bootstrap.md": "local", "harnesses/codex/harness.json": "conflict"})
            self.put("harnesses/codex/harness.json", '{"schema": 2, "adapter": "codex", "settings": {"model": "x"}}\n')
            self.assertEqual(self.actions()["harnesses/codex/harness.json"], "conflict")
            self.assertEqual(self.actions(take=["bootstrap.md"], apply=True)["bootstrap.md"], "update")
            self.assertEqual((self.root / "bootstrap.md").read_text(), "Bootstrap v4\n")
        with self.subTest('take refuses paths outside the template'), self.assertRaises(ValueError):
            self.plan(take=["universe.json"])
        with self.subTest("recursive apply uses each nested universe's recorded source"):
            child = self.root / 'subverses/child'
            self.put('subverses/child/bootstrap.md', 'Child v2\n')
            other = self.work / 'other-template'
            write(other / 'universe.json', {'schema': 1, 'name': 'other', 'workspace': '..'})
            self.put('bootstrap.md', 'Other v1\n', other)
            independent = templates.create(self.root / 'subverses/independent', 'independent', str(other), self.work)
            self.put('bootstrap.md', 'Other v2\n', other)
            self.put('bootstrap.md', 'Bootstrap v5\n')
            result = refresh.run(self.root, recursive=True, apply=True)
            plans = {plan['universe']: plan for plan in result['universes']}
            for scope, source, text in ((self.root, self.template, 'Bootstrap v5\n'),
                                        (child, self.template / 'subverses/child', 'Child v2\n'),
                                        (independent, other, 'Other v2\n')):
                self.assertEqual(plans[str(scope)]['source'], str(source))
                self.assertEqual((scope / 'bootstrap.md').read_text(), text)
        with self.subTest('a template that is gone names the universe, the template and how to compare'):
            shutil.rmtree(self.template)
            with self.assertRaises(ValueError) as caught:
                self.plan()
            self.assertIn(str(self.root), str(caught.exception))
            self.assertIn(str(self.template), str(caught.exception))
            self.assertIn(f"mv2 -u {self.root} refresh --template", str(caught.exception))
            with self.assertRaisesRegex(ValueError, "elsewhere"):
                self.plan(template="elsewhere")

    def test_compaction_notice_distinguishes_planned_and_written_switches(self):
        """A skipped switch must not announce activation, and a dry run must flag it before Claude launches change."""
        self.enterContext(mock.patch.object(loader, "CHECKOUT", None))
        self.enterContext(mock.patch.object(loader, "_installed", []))
        self.put("plugins.json", '{"schema": 1, "enabled": {"compaction": true}}')
        preview = refresh.run(self.root, json=True)
        notice, = preview["universes"][0]["notices"]
        self.assertIn("will turn on compaction", notice)
        self.assertIn("Claude launches will be refused", notice)
        self.assertIn("mv2 plugins install compaction", notice)
        self.assertFalse((self.root / "plugins.json").exists())

        with mock.patch.object(templates, "refresh_apply",
                               return_value={"written": [], "trash": None, "skipped": ["plugins.json"]}):
            self.assertNotIn("notices", self.plan(apply=True))

        output = refresh.format_output(refresh.run(self.root, apply=True))
        self.assertIn("turned on compaction", output)
        self.assertNotIn("notices", self.plan())

    def test_replacing_switches_announces_only_plugins_that_turn_on(self):
        """A replacement can enable a plugin and block launches even though the switch file already exists."""
        self.enterContext(mock.patch.object(loader, "CHECKOUT", None))
        self.enterContext(mock.patch.object(loader, "_installed", []))
        path = "plugins.json"
        cases = (
            ("take", {"compaction": False}, {"compaction": True}, ["on compaction"], [path]),
            ("template-update", {"compaction": False}, {"compaction": True}, ["on compaction"], []),
            ("already-on", {"compaction": True}, {"compaction": True, "remote": True}, ["on remote"], []),
            ("bundled-default", {"typeahead": False}, {}, ["on typeahead"], []),
        )
        for name, before, after, enabled, take in cases:
            with self.subTest(name):
                if take:
                    (self.template / path).unlink(missing_ok=True)
                else:
                    write(self.template / path, {"schema": 1, "enabled": before})
                root = templates.create(self.work / name, name, str(self.template), self.work)
                if take:
                    write(root / path, {"schema": 1, "enabled": before})
                write(self.template / path, {"schema": 1, "enabled": after})

                for apply, verb in ((False, "will turn"), (True, "turned")):
                    plan = refresh.run(root, take=take, apply=apply)["universes"][0]
                    notices = plan.get("notices", [])
                    self.assertEqual(len(notices), len(enabled))
                    for notice, plugin in zip(notices, enabled):
                        self.assertIn(f"{verb} {plugin}", notice)
                    if name == "already-on":
                        self.assertIn("All agent launches will be refused", notices[0])
                        self.assertIn("mv2 plugins disable remote", notices[0])
                    elif name == "bundled-default":
                        self.assertNotIn("isn't installed", notices[0])

    def test_harness_settings_merge_key_by_key(self):
        """A harness.json edited in the universe takes the template's new keys from refresh, from the saved base."""
        path, policy = "harnesses/claude/harness.json", "harnesses/policy/harness.json"

        def template(target=path, description="v1", **settings):
            write(self.template / target, {"schema": 2, "adapter": "claude", "description": description,
                                           "settings": settings})

        def install(name, bases=True):
            root = templates.create(self.work / name / ".multiverse", name, str(self.template), self.work / name)
            if not bases:  # as mv2 before refresh merged wrote the manifest
                manifest = read(root / templates.MANIFEST)
                manifest["bases"].clear()
                write(root / templates.MANIFEST, manifest)
            return root

        def change(root, target=path, **options):
            plan = refresh.run(root, **options)["universes"][0]
            return next((c for c in plan["changes"] if c["path"] == target), {"action": "current"}), plan

        def edit(root, update, target=path):
            data = read(root / target)
            update(data["settings"])
            write(root / target, data)

        v1 = {"args": ["--a"], "model": "m1", "env": {"OLD": "1"}}
        template(**v1)
        root = install("merge")
        with self.subTest("the template's changes merge into the universe's own settings"):
            edit(root, lambda s: (s.update(inbox_bridge=True, args=["--a", "--effort", "x"]), s.pop("model")))
            template(description="v2", args=["--a"], model="m1", env={}, model_names={"m1": "M"})
            before = (root / path).read_text()
            found, plan = change(root, diff=True)
            self.assertEqual(found["action"], "merge")
            for words in ("adds settings.model_names", "changes description, settings.env"):
                self.assertIn(words, found["reason"])
            self.assertIn('+    "model_names": {', found["diff"])
            self.assertFalse([key for key in found if key.startswith("_")])
            self.assertEqual((root / path).read_text(), before)
            found, plan = change(root, apply=True)
            self.assertEqual(read(root / path), {"schema": 2, "adapter": "claude", "description": "v2", "settings": {
                "args": ["--a", "--effort", "x"], "env": {}, "inbox_bridge": True, "model_names": {"m1": "M"}}})
            self.assertEqual((Path(plan["applied"]["trash"]) / path).read_text(), before)
            self.assertEqual(change(root)[0]["action"], "local")
        with self.subTest("a key both changed keeps the universe's value, and stays a conflict until taken"):
            template(description="v2", args=["--b"], model="m1", env={"EXTRA": "1"}, model_names={"m1": "M"})
            found, _ = change(root, apply=True)
            self.assertEqual(found["action"], "merge")
            self.assertIn("changes settings.env", found["reason"])
            self.assertIn("conflict on settings.args, yours kept", found["reason"])
            self.assertEqual(read(root / path)["settings"]["args"], ["--a", "--effort", "x"])
            self.assertEqual(read(root / path)["settings"]["env"], {"EXTRA": "1"})
            found, plan = change(root, apply=True)
            self.assertEqual((found["action"], plan["applied"]["written"]), ("conflict", []))
            self.assertIn("conflict on settings.args, yours kept", found["reason"])
            change(root, take=[path], apply=True)
            self.assertEqual(read(root / path), read(self.template / path))
        for case, later in (("deleting a merged key", lambda s: s["env"].pop("NEW")),
                            ("resetting a merged key", lambda s: s.update(model="m1"))):
            with self.subTest(f"after a merge with a conflict, {case} stays the universe's choice"):
                template(**v1)
                partial = install(f"partial-{len(case)}")
                edit(partial, lambda s: s.update(args=["--mine"]))
                template(args=["--theirs"], model="m2", env={"OLD": "1", "NEW": "1"})
                self.assertEqual(change(partial, apply=True)[0]["action"], "merge")
                edit(partial, later)
                found, _ = change(partial, apply=True)
                self.assertEqual(found["action"], "conflict")
                self.assertIn("conflict on settings.args, yours kept", found["reason"])
                settings = read(partial / path)["settings"]
                self.assertEqual((settings["args"], settings["model"], "NEW" in settings["env"]),
                                 (["--mine"], "m1" if "resetting" in case else "m2", "resetting" in case))
        for case, damage in (("no saved base", None),
                             ("a saved base that isn't the recorded version",
                              lambda bases: bases.update({path: '{"settings": {"args": ["--mine"]}}'}))):
            with self.subTest(f"{case}, from a text mv2 never shipped: nothing merges, a whole-file conflict"):
                template(**v1)
                legacy = install(f"legacy-{len(case)}", bases=damage is not None)
                if damage:
                    manifest = read(legacy / templates.MANIFEST)
                    damage(manifest["bases"])
                    write(legacy / templates.MANIFEST, manifest)
                edit(legacy, lambda s: s.pop("args"))
                before = (legacy / path).read_text()
                template(args=["--a"], model="m1", env={"OLD": "1", "EXTRA": "2"}, model_names={"m2": "N"})
                found, _ = change(legacy, apply=True)
                self.assertEqual(found["action"], "conflict")
                self.assertEqual((legacy / path).read_text(), before)

        def shipped(settings):
            return next(text for text in shipped_harnesses.TEXTS.values()
                        if json.loads(text).get("settings") == settings and json.loads(text)["description"].startswith(
                            "Codex" if "--dangerously-bypass-approvals-and-sandbox" in str(settings) else "Claude"))

        bundled = templates.TEMPLATES / "Silicon23" / "harnesses"
        for name, flag, mine in (("claude", "--dangerously-skip-permissions", "sonnet"),
                                 ("codex", "--dangerously-bypass-approvals-and-sandbox", "gpt-6.1-terra")):
            with self.subTest(f"no saved base, from main's Silicon23 {name}: a deleted {flag} stays deleted"):
                target, kept = f"harnesses/{name}/harness.json", (self.template / path).read_text()
                try:
                    (self.template / target).write_text(shipped({"args": [flag]}))
                    upgraded = install(f"upgraded-{name}", bases=False)
                    edit(upgraded, lambda s: (s.pop("args"), s.update(model=mine)), target)
                    (self.template / target).write_text((bundled / name / "harness.json").read_text())
                    found, _ = change(upgraded, target, apply=True)
                    self.assertEqual(found["action"], "merge")
                    settings = read(upgraded / target)["settings"]
                    self.assertNotIn("args", settings)
                    self.assertEqual(settings["model"], mine)
                    self.assertIn("conflict on settings.model, yours kept", found["reason"])
                    expected = read(bundled / name / "harness.json")["settings"]
                    self.assertEqual((settings["models"], settings["model_names"]),
                                     (expected["models"], expected["model_names"]))
                    edit(upgraded, lambda s: s.pop("model_names"), target)
                    change(upgraded, target, apply=True)
                    self.assertNotIn("model_names", read(upgraded / target)["settings"])
                finally:
                    if name != "claude":
                        (self.template / target).unlink()
                    (self.template / path).write_text(kept)
        with self.subTest("every shipped text is filed under its own fingerprint, or it would never be found"):
            self.assertEqual([key for key, text in shipped_harnesses.TEXTS.items()
                              if templates._text_fingerprint(text) != key], [])
        with self.subTest("no saved base, from a shipped text, no new key: the first apply still saves the base"):
            (self.template / path).write_text(shipped({}))
            plain = install("plain", bases=False)
            edit(plain, lambda s: s.update(model="claude-sonnet-5-5", inbox_bridge=True))
            data = json.loads(shipped({}))
            data["settings"]["model"] = "claude-sonnet-5-5"
            write(self.template / path, data)
            self.assertEqual(change(plain, apply=True)[0]["action"], "local")
            edit(plain, lambda s: s.pop("model"))
            self.assertEqual(change(plain, apply=True)[0]["action"], "local")
            self.assertNotIn("model", read(plain / path)["settings"])
        with self.subTest("a template changed between plan and apply stays pending"):
            template(**v1)
            racing = install("racing")
            edit(racing, lambda s: s.update(inbox_bridge=True))
            template(args=["--a"], model="m1", env={"OLD": "1", "FIRST": "1"})
            plan = templates.refresh_plan(racing)
            template(args=["--a"], model="m1", env={"OLD": "1", "FIRST": "1", "SECOND": "2"})
            templates.refresh_apply(racing, plan)
            self.assertNotIn("SECOND", read(racing / path)["settings"]["env"])
            found, _ = change(racing)
            self.assertEqual(found["action"], "merge")
            self.assertIn("changes settings.env", found["reason"])
            self.assertEqual(read(racing / path)["settings"]["env"]["FIRST"], "1")
        with self.subTest("a harness file the template drops between plan and apply is reported as removed"):
            template(**v1)
            dropped = install("dropped")
            edit(dropped, lambda s: s.update(inbox_bridge=True))
            template(args=["--a"], model="m1", env={"OLD": "1", "THIRD": "3"})
            plan = templates.refresh_plan(dropped)
            kept = (self.template / path).read_text()
            (self.template / path).unlink()
            templates.refresh_apply(dropped, plan)
            self.assertIn(path, read(dropped / templates.MANIFEST)["files"])
            self.assertEqual(change(dropped)[0]["action"], "removed")
            (self.template / path).write_text(kept)
        with self.subTest("a harness file edited while refresh runs is left as saved, and reported"):
            template(**v1)
            busy = install("busy")
            edit(busy, lambda s: s.update(args=["--mine"]))
            template(args=["--a"], model="m1", env={"OLD": "1", "NEW": "1"})
            plan = templates.refresh_plan(busy)
            edit(busy, lambda s: s.update(args=["--newer"]))
            applied = templates.refresh_apply(busy, plan)
            self.assertEqual((applied["written"], applied["skipped"]), ([], [path]))
            self.assertEqual(read(busy / path)["settings"]["args"], ["--newer"])
            self.assertEqual(change(busy)[0]["action"], "merge")
        with self.subTest("a file edited while an earlier one is written is left as saved, and not counted"):
            first, second = "harnesses/aa/harness.json", "harnesses/zz/harness.json"
            for target in (first, second):
                template(target, **v1)
            pair = install("pair")
            for target in (first, second):
                edit(pair, lambda s: s.update(args=["--mine"]), target)
                template(target, args=["--a"], model="m1", env={"OLD": "1", "NEW": "1"})
            real_replace, edited = templates.os.replace, []

            def replace(source, target):  # the person edits zz just after aa is written
                real_replace(source, target)
                if Path(target) == pair / first and not edited:
                    edited.append(True)
                    edit(pair, lambda s: s.update(args=["--newer"]), second)
            try:
                with mock.patch.object(templates.os, "replace", side_effect=replace):
                    result = refresh.run(pair, apply=True)
                self.assertEqual(edited, [True])
                applied = result["universes"][0]["applied"]
                self.assertEqual((applied["written"], applied["skipped"]), ([first], [second]))
                self.assertEqual(read(pair / second)["settings"]["args"], ["--newer"])
                trash = Path(applied["trash"])  # the written file's old copy only, and only it on record
                self.assertEqual(((trash / first).exists(), (trash / second).exists(),
                                  read(trash / ".removed.json")["files"]), (True, False, [first]))
                self.assertEqual(change(pair, second)[0]["action"], "merge")
            finally:
                for target in (first, second):
                    (self.template / target).unlink()
        with self.subTest("a file edited while its backup is made is left as saved, with no backup kept"):
            template(**v1)
            copying = install("copying")
            edit(copying, lambda s: s.update(args=["--mine"]))
            template(args=["--a"], model="m1", env={"OLD": "1", "NEW": "1"})
            real_stat = templates.shutil.copystat

            def copystat(source, target, **options):  # the person saves while refresh backs up the file
                real_stat(source, target, **options)
                if Path(source) == copying / path:
                    edit(copying, lambda s: s.update(args=["--newer"]))
            with mock.patch.object(templates.shutil, "copystat", side_effect=copystat):
                applied = refresh.run(copying, apply=True)["universes"][0]["applied"]
            self.assertEqual((applied["written"], applied["skipped"], applied["trash"]), ([], [path], None))
            self.assertEqual(read(copying / path)["settings"]["args"], ["--newer"])
            self.assertFalse((copying / "trash").exists() and any((copying / "trash").rglob("harness.json")))
        with self.subTest("a skipped file whose template file is then removed stays on record, and reads removed"):
            template(**v1)
            gone = install("gone")
            edit(gone, lambda s: s.update(args=["--mine"]))
            template(args=["--a"], model="m1", env={"OLD": "1", "NEW": "1"})
            plan = templates.refresh_plan(gone)
            edit(gone, lambda s: s.update(args=["--newer"]))
            kept = (self.template / path).read_text()
            (self.template / path).unlink()
            try:
                self.assertEqual(templates.refresh_apply(gone, plan)["skipped"], [path])
                self.assertEqual(change(gone)[0]["action"], "removed")
            finally:
                (self.template / path).write_text(kept)
        with self.subTest("with no install record, an edited harness file stays unknown until taken"):
            template(**v1)
            bare = install("bare")
            (bare / templates.MANIFEST).unlink()
            edit(bare, lambda s: s.pop("args"))
            before = (bare / path).read_text()
            template(args=["--a"], model="m1", env={"OLD": "1"}, model_names={"m2": "N"})
            result = refresh.run(bare, apply=True)
            self.assertEqual(next(c for c in result["universes"][0]["changes"] if c["path"] == path)["action"],
                             "unknown")
            self.assertEqual((bare / path).read_text(), before)
            self.assertIn("change only with --take PATH.", refresh.format_output(result))
        with self.subTest("a harness file left unknown gets no record, so a later template change merges nothing"):
            self.assertNotIn(path, read(bare / templates.MANIFEST)["files"])
            for round, model in enumerate(("m2", "m3")):  # each apply, and each template change, keeps it so
                template(args=["--a"], model=model, env={"OLD": "1"}, model_names={model: "N"})
                found, _ = change(bare, apply=True)
                self.assertEqual(found["action"], "conflict", round)
                self.assertEqual((bare / path).read_text(), before)
                self.assertNotIn(path, read(bare / templates.MANIFEST)["files"])
            found, _ = change(bare, take=[path], apply=True)  # until the person takes the template's file
            self.assertEqual(found["action"], "update")
            self.assertEqual(read(bare / path)["settings"]["model"], "m3")
            self.assertEqual(change(bare)[0]["action"], "current")
        for damaged in ([], {}):
            with self.subTest(f"a recorded fingerprint damaged to {damaged!r} matches nothing, and refresh goes on"):
                template(**v1)
                broken = install(f"broken-{type(damaged).__name__}")
                manifest = read(broken / templates.MANIFEST)
                manifest["files"][path] = damaged
                write(broken / templates.MANIFEST, manifest)
                edit(broken, lambda s: s.pop("args"))
                before = (broken / path).read_text()
                template(args=["--a"], model="m1", env={"OLD": "1", "EXTRA": "2"})
                self.assertEqual(change(broken, apply=True)[0]["action"], "conflict")
                self.assertEqual((broken / path).read_text(), before)
        flag = "--dangerously-bypass-approvals-and-sandbox"
        for damaged in ([], {}, None, ""):
            with self.subTest(f"a recorded fingerprint damaged to {damaged!r} never becomes a base, over two applies"):
                target = "harnesses/codex/harness.json"
                write(self.template / target, {"schema": 2, "adapter": "codex", "settings": {"args": [flag]}})
                try:
                    kept = install(f"kept-{damaged!r}")
                    edit(kept, lambda s: (s.pop("args"), s.update(inbox_bridge=True)), target)
                    manifest = read(kept / templates.MANIFEST)
                    manifest["files"][target] = damaged
                    write(kept / templates.MANIFEST, manifest)
                    for description, settings in (("v2", {}), ("v3", {"args": [flag]})):
                        write(self.template / target, {"schema": 2, "adapter": "codex", "description": description,
                                                       "settings": settings})
                        self.assertEqual(change(kept, target, apply=True)[0]["action"], "conflict")
                        self.assertEqual(read(kept / target)["settings"], {"inbox_bridge": True})
                        self.assertNotIn(target, read(kept / templates.MANIFEST)["files"])
                finally:
                    (self.template / target).unlink()
        with self.subTest("a harness file that isn't a JSON object stays a whole-file conflict"):
            (root / path).write_text("not json\n")
            template(args=["--a"], model="m1", env={"OLD": "3"})
            self.assertEqual(change(root, apply=True)[0]["action"], "conflict")
            self.assertEqual((root / path).read_text(), "not json\n")
        canonical = {key: {} for key in ("claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5",
                                         "claude-haiku-5-5")}
        with self.subTest("a model subset merges as one value, so an alias subset is never doubled"):
            template(policy)
            aliased = install("aliased")
            edit(aliased, lambda s: s.update(model="haiku", models={"haiku": {}}), policy)
            template(policy, model="claude-opus-5-5", models=canonical, model_names={"claude-opus-5-5": "Opus"})
            found, _ = change(aliased, policy, apply=True)
            self.assertEqual(found["action"], "merge")
            self.assertIn("adds settings.model_names", found["reason"])
            self.assertEqual(read(aliased / policy)["settings"]["models"], {"haiku": {}})
        with self.subTest("a merge whose model settings would refuse launches is kept as a conflict"):
            template(policy)
            outside = install("outside")
            edit(outside, lambda s: s.update(model="claude-opus-4-7"), policy)
            template(policy, model="claude-opus-5-5", models=canonical)
            before = (outside / policy).read_text()
            found, _ = change(outside, policy, apply=True)
            self.assertEqual(found["action"], "conflict")
            self.assertIn("can't use", found["reason"])
            self.assertIn("claude-opus-4-7", found["reason"])
            self.assertEqual((outside / policy).read_text(), before)

    def test_doctor_and_refresh_fixes_hint_refresh_only_for_files_refresh_would_write(self):
        """Doctor and templates.refresh_fixes must name mv2 refresh --apply only when refresh would really update a
        named file (including relative plugin notes and subverses), skipping kept/conflicting/unusable merges and doing
        zero refresh work on a healthy universe."""
        import shlex
        from multiverse.tools import doctor

        self.put("harnesses/claude/harness.json",
                 json.dumps({"schema": 2, "adapter": "claude", "settings": {"model": "claude-opus-5-5"}}) + "\n")
        self.put("plugin-settings/compaction.json",
                 json.dumps({"schema": 2, "harnesses": {"claude": {"default": {"budget": 150000}}}}) + "\n")
        self.put("subverses/child/harnesses/claude/harness.json",
                 json.dumps({"schema": 2, "adapter": "claude", "settings": {"model": "claude-opus-5-5"}}) + "\n")
        scope = templates.create(self.work / "hint-proj" / ".multiverse", "hint-proj", str(self.template),
                                 self.work / "hint-proj")
        child = scope / "subverses" / "child"

        # Healthy universe never plans a refresh during doctor.
        with mock.patch.object(templates, "refresh_plan", wraps=templates.refresh_plan) as planned, \
             mock.patch.object(doctor, "_harness_problems", return_value=[]), \
             mock.patch.object(doctor, "_plugins", return_value=[]), \
             mock.patch.object(doctor, "_plugin_host", return_value=[]):
            self.assertEqual(doctor.check(scope), [])
            self.assertEqual(planned.call_count, 0)

        # Update template files in both root and child subverse.
        self.put("harnesses/claude/harness.json",
                 json.dumps({"schema": 2, "adapter": "claude", "settings": {"model": "claude-sonnet-5-5"}}) + "\n")
        self.put("plugin-settings/compaction.json",
                 json.dumps({"schema": 2, "harnesses": {"claude": {
                     "builder": {"model": "claude-sonnet-5-5"}, "default": {"budget": 150000}}}}) + "\n")
        self.put("subverses/child/harnesses/claude/harness.json",
                 json.dumps({"schema": 2, "adapter": "claude", "settings": {"model": "claude-sonnet-5-5"}}) + "\n")

        # Root doctor problem naming absolute compaction.json and relative harnesses/claude/harness.json (GOAT note shape).
        root_note = (f"Plugin compaction: {scope / 'plugin-settings/compaction.json'}: harnesses.claude.builder: "
                     "model 'sonnet': Model 'sonnet' is not allowed by harnesses/claude/harness.json")
        child_note = f"Plugin compaction: disallowed by {child / 'harnesses/claude/harness.json'}"
        with mock.patch.object(doctor, "_harness_problems", return_value=[]), \
             mock.patch.object(doctor, "_plugin_host", return_value=[]), \
             mock.patch.object(doctor, "_plugins", side_effect=lambda s: [root_note] if s == scope else [child_note]):
            found = [recorded for recorded, _ in doctor.check(scope)]
        self.assertEqual(len(found), 2)
        self.assertTrue(found[0].endswith(
            "; mv2 refresh --apply updates plugin-settings/compaction.json and harnesses/claude/harness.json from the template"
        ), found[0])
        self.assertTrue(found[1].endswith(
            f"; mv2 -u {shlex.quote(str(child))} refresh --apply updates harnesses/claude/harness.json from the template"
        ), found[1])

        # Boundary checks: another universe's path and suffix-extended paths never match.
        self.assertEqual(templates.refresh_fixes(scope, f"not allowed by {self.work / 'other/harnesses/claude/harness.json'}"), [])
        self.assertEqual(templates.refresh_fixes(scope, "plugin-settings/compaction.json.bak is invalid"), [])
        self.assertEqual(templates.refresh_fixes(None, root_note), [])
        self.assertEqual(templates.refresh_fixes(self.work / "no-such-universe", root_note), [])

        # Usable harness.json merge is hinted; locally edited conflicting key and unusable merge are never hinted.
        write(scope / "harnesses" / "claude" / "harness.json",
              {"schema": 2, "adapter": "claude", "settings": {"args": ["--custom"], "model": "claude-opus-5-5"}})
        self.assertEqual(templates.refresh_fixes(scope, f"bad {scope / 'harnesses/claude/harness.json'}"),
                         ["harnesses/claude/harness.json"])
        write(scope / "plugin-settings" / "compaction.json",
              {"schema": 2, "harnesses": {"claude": {"builder": {"model": "claude-opus-5-5"}, "default": {"budget": 1}}}})
        self.assertEqual(templates.refresh_fixes(scope, f"{scope / 'plugin-settings/compaction.json'}: bad"), [])
        write(scope / "harnesses" / "claude" / "harness.json",
              {"schema": 2, "adapter": "claude", "settings": {"model": "claude-opus-4-7"}})
        canonical = {k: {} for k in ("claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")}
        self.put("harnesses/claude/harness.json",
                 json.dumps({"schema": 2, "adapter": "claude",
                             "settings": {"model": "claude-opus-5-5", "models": canonical}}) + "\n")
        self.assertEqual(templates.refresh_fixes(scope, f"bad {scope / 'harnesses/claude/harness.json'}"), [])

    def test_plugin_settings_merge_key_by_key_with_plugin_defaults(self):
        """A plugin settings file whose old template left a key unset merges the template's new value when the local
        file holds the plugin's own default, keeping every other key and leaving user-changed values as conflicts,
        saving the replaced file to trash and validating against the plugin's schema."""
        self.assertEqual([key for key, text in shipped_harnesses.PLUGIN_SETTINGS_TEXTS.items()
                          if templates._text_fingerprint(text) != key], [])

        path = "plugin-settings/compaction.json"
        budget_only = shipped_harnesses.PLUGIN_SETTINGS_TEXTS[
            "sha256:5eee727bac61b8f108f786444923db6e7d14936fcfa3460c036c8cd5b9a16b0c"]
        full_old = shipped_harnesses.PLUGIN_SETTINGS_TEXTS[
            "sha256:98c3dcd7c7b93301fe8db3741f33541280d4d5284cb0a17874d7e7a4e19df5a7"]
        new_tpl = json.dumps({
            "schema": 2,
            "harnesses": {"claude": {"builder": {"model": "claude-sonnet-5-5"}, "default": {"budget": 150000}}},
        }, indent=2) + "\n"
        plugin_defaults = {
            "schema": 2,
            "default": {"scheduler": "last_k_raw", "k": 2, "budget": 0, "image_mode": "budget_fit"},
            "harnesses": {"claude": {"builder": {"model": "sonnet", "fallback_model": None, "effort": "medium"}}},
        }
        schema = {
            "type": "object",
            "properties": {
                "default": {"type": "object"},
                "harnesses": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "object",
                        "properties": {
                            "builder": {"type": "object", "properties": {"model": {"type": "string"}}},
                            "default": {"type": "object", "properties": {"budget": {"type": "integer"}}},
                        },
                    },
                },
            },
        }
        tpl = self.work / "ps-tpl"
        write(tpl / "universe.json", {"schema": 1, "name": "ps-tpl", "workspace": ".."})
        (tpl / "plugin-settings").mkdir(parents=True)
        (tpl / path).write_text(budget_only)

        def make_scope(name, *, drop_bases=False):
            s = templates.create(self.work / name / ".multiverse", name, str(tpl), self.work / name)
            if drop_bases:
                m = read(s / templates.MANIFEST)
                m["bases"] = {}
                write(s / templates.MANIFEST, m)
            return s

        # Case 1: old budget-only base (no saved base, found in PLUGIN_SETTINGS_TEXTS) + converted file with default
        # model="sonnet" and custom effort="high" -> merges builder.model, keeps effort & all other keys, backs up.
        s1 = make_scope("ps-default", drop_bases=True)
        converted = json.loads(full_old)
        converted["harnesses"]["claude"]["default"] = {"budget": 150000}
        converted["harnesses"]["claude"]["builder"]["effort"] = "high"
        write(s1 / path, converted)
        (tpl / path).write_text(new_tpl)
        with mock.patch.object(templates, "_plugin_defaults", return_value=plugin_defaults):
            dry = refresh.run(s1)["universes"][0]
            [change] = [c for c in dry["changes"] if c["path"] == path]
            self.assertEqual(change["action"], "merge")
            self.assertIn('changes harnesses.claude.builder.model ("sonnet" -> "claude-sonnet-5-5")', change["reason"])
            self.assertEqual(templates.refresh_fixes(s1, f"bad {s1 / path}"), [path])
            applied = refresh.run(s1, apply=True)["universes"][0]
        self.assertEqual(applied["applied"]["written"], [path])
        self.assertTrue(Path(applied["applied"]["trash"], path).is_file())
        merged = read(s1 / path)
        self.assertEqual(merged["harnesses"]["claude"]["builder"]["model"], "claude-sonnet-5-5")
        self.assertEqual(merged["harnesses"]["claude"]["builder"]["effort"], "high")
        self.assertEqual(merged["harnesses"]["claude"]["default"]["budget"], 150000)
        self.assertEqual(merged["default"]["scheduler"], "last_k_raw")
        self.assertEqual(read(s1 / templates.MANIFEST)["bases"][path], new_tpl)
        with mock.patch.object(templates, "_plugin_defaults", return_value=plugin_defaults):
            again = [c for c in refresh.run(s1)["universes"][0]["changes"] if c["path"] == path]
            self.assertEqual(again[0]["action"], "local")

        # Case 2: user explicitly changed builder.model (!= plugin default) -> kept conflict, file untouched.
        (tpl / path).write_text(budget_only)
        s2 = make_scope("ps-custom")
        custom = json.loads(full_old)
        custom["harnesses"]["claude"]["builder"]["model"] = "claude-opus-5-5"
        write(s2 / path, custom)
        before = (s2 / path).read_text()
        (tpl / path).write_text(new_tpl)
        with mock.patch.object(templates, "_plugin_defaults", return_value=plugin_defaults):
            res2 = refresh.run(s2, apply=True)["universes"][0]
            [c2] = [c for c in res2["changes"] if c["path"] == path]
            self.assertEqual(c2["action"], "conflict")
            self.assertIn("conflict on harnesses.claude.builder.model, yours kept", c2["reason"])
            self.assertEqual(templates.refresh_fixes(s2, f"bad {s2 / path}"), [])
        self.assertEqual((s2 / path).read_text(), before)

        # Case 3: real universe-local plugin copy — untrusted and edited-since-trust ("changed") plugins must never
        # supply defaults to turn a local setting into a merge; once trusted, its real defaults enable the merge.
        from multiverse.plugins import trust
        (tpl / path).write_text(budget_only)
        s3 = make_scope("ps-trust", drop_bases=True)
        write(s3 / path, converted)
        (tpl / path).write_text(new_tpl)
        pdir = s3 / "plugins" / "compaction"
        write(pdir / "plugin.json", {
            "schema": 1, "name": "compaction", "version": "1.0.0", "api": "1.13", "module": "plugin",
            "settings": {"version": 2, "defaults": "defaults/settings.json"},
        })
        (pdir / "plugin.py").write_text("def register(mv): pass\n")
        write(pdir / "defaults" / "settings.json", plugin_defaults)
        with mock.patch.object(loader, "CHECKOUT", None):
            loader.reset()
            try:
                [c_untrusted] = [c for c in refresh.run(s3)["universes"][0]["changes"] if c["path"] == path]
                self.assertEqual(c_untrusted["action"], "conflict")
                trust.trust(pdir)
                loader.reset()
                [c_trusted] = [c for c in refresh.run(s3)["universes"][0]["changes"] if c["path"] == path]
                self.assertEqual(c_trusted["action"], "merge")
                self.assertIn('changes harnesses.claude.builder.model ("sonnet" -> "claude-sonnet-5-5")', c_trusted["reason"])
                # Editing the trusted plugin folder flips state to "changed" and must refuse its defaults again.
                (pdir / "plugin.py").write_text("def register(mv): print('edited')\n")
                loader.reset()
                [c_changed] = [c for c in refresh.run(s3)["universes"][0]["changes"] if c["path"] == path]
                self.assertEqual(c_changed["action"], "conflict")
            finally:
                loader.reset()

        # Case 4: historical full-defaults base (sha256:98c3dcd7..., redteam/version-checks shape) merges cleanly
        # while keeping any locally edited key (e.g. effort="high").
        (tpl / path).write_text(full_old)
        s4 = make_scope("ps-legacy-full", drop_bases=True)
        write(s4 / path, converted)
        (tpl / path).write_text(new_tpl)
        with mock.patch.object(templates, "_plugin_defaults", return_value=plugin_defaults):
            res4 = refresh.run(s4, apply=True)["universes"][0]
        self.assertEqual(res4["applied"]["written"], [path])
        merged4 = read(s4 / path)
        self.assertEqual(merged4["harnesses"]["claude"]["builder"]["model"], "claude-sonnet-5-5")
        self.assertEqual(merged4["harnesses"]["claude"]["builder"]["effort"], "high")
        self.assertEqual(merged4["harnesses"]["claude"]["default"]["budget"], 150000)

        # Case 5: schema-invalid merged plugin settings file (bad field type or wrong schema version) is rejected by
        # unusable_merge and kept as conflict.
        (tpl / path).write_text(budget_only)
        s5 = make_scope("ps-bad-schema")
        write(s5 / path, converted)
        fake_manifest = mock.Mock(settings=mock.Mock(version=2))
        for bad_label, bad_doc in (
            ("type", {"schema": 2, "harnesses": {"claude": {"builder": {"model": 123}}}}),
            ("version", {"schema": 3, "harnesses": {"claude": {"builder": {"model": "claude-sonnet-5-5"}}}}),
        ):
            with self.subTest(unusable=bad_label):
                (tpl / path).write_text(json.dumps(bad_doc, indent=2) + "\n")
                with mock.patch.object(templates, "_plugin_defaults", return_value=plugin_defaults), \
                     mock.patch.object(templates, "_trusted_plugin_manifest", return_value=fake_manifest), \
                     mock.patch("multiverse.plugins.settings.schema_of", return_value=schema):
                    res5 = refresh.run(s5, apply=True)["universes"][0]
                    [c5] = [c for c in res5["changes"] if c["path"] == path]
                    self.assertEqual(c5["action"], "conflict")
                    self.assertIn("can't use", c5["reason"])
                    self.assertEqual(templates.refresh_fixes(s5, f"bad {s5 / path}"), [])

        # Case 6: when the old template DID set a key and the user changed it to the plugin's default, b is not
        # MISSING so refresh must keep the user's choice as a conflict; and plugin defaults of another schema version
        # must never match.
        base_with_model = json.dumps({
            "schema": 2,
            "harnesses": {"claude": {"builder": {"model": "claude-sonnet-4-6"}, "default": {"budget": 150000}}},
        }, indent=2) + "\n"
        (tpl / path).write_text(base_with_model)
        s6 = make_scope("ps-explicit-base")
        picked_default = json.loads(base_with_model)
        picked_default["harnesses"]["claude"]["builder"]["model"] = "sonnet"
        write(s6 / path, picked_default)
        (tpl / path).write_text(new_tpl)
        with mock.patch.object(templates, "_plugin_defaults", return_value=plugin_defaults):
            [c6] = [c for c in refresh.run(s6, apply=True)["universes"][0]["changes"] if c["path"] == path]
            self.assertEqual(c6["action"], "conflict")
            self.assertIn("conflict on harnesses.claude.builder.model, yours kept", c6["reason"])
        self.assertEqual(read(s6 / path)["harnesses"]["claude"]["builder"]["model"], "sonnet")

        (tpl / path).write_text(budget_only)
        s7 = make_scope("ps-other-schema-defaults")
        write(s7 / path, converted)
        (tpl / path).write_text(new_tpl)
        with mock.patch.object(templates, "_plugin_defaults", return_value={**plugin_defaults, "schema": 3}):
            [c7] = [c for c in refresh.run(s7)["universes"][0]["changes"] if c["path"] == path]
            self.assertEqual(c7["action"], "conflict")

        # Case 7: secret safety — plain dry run prints (old -> new) ONLY when replacing a shipped plugin default
        # with the template value; local values, conflicting values, and base-matched values are never printed.
        base_secret = json.dumps({
            "schema": 2,
            "harnesses": {"claude": {"default": {"budget": 150000}, "base_only": "base-secret-val"}},
        }, indent=2) + "\n"
        (tpl / path).write_text(base_secret)
        s8 = make_scope("ps-secret-safety")
        mine_secret = json.loads(full_old)
        mine_secret["secret_local"] = "local-secret-111"
        mine_secret["harnesses"]["claude"]["default"] = {"budget": 150000}
        mine_secret["harnesses"]["claude"]["base_only"] = "base-secret-val"
        mine_secret["harnesses"]["claude"]["conflict_key"] = "conflict-secret-222"
        write(s8 / path, mine_secret)
        tpl_secret = json.dumps({
            "schema": 2,
            "harnesses": {"claude": {
                "builder": {"model": "claude-sonnet-5-5"},
                "default": {"budget": 150000},
                "base_only": "base-new-val",
                "conflict_key": "tpl-conflict-val",
            }},
        }, indent=2) + "\n"
        (tpl / path).write_text(tpl_secret)
        with mock.patch.object(templates, "_plugin_defaults", return_value=plugin_defaults):
            dry8 = refresh.run(s8)
        rendered = refresh.format_output(dry8)
        self.assertIn('harnesses.claude.builder.model ("sonnet" -> "claude-sonnet-5-5")', rendered)
        for forbidden in ("local-secret-111", "conflict-secret-222", "base-secret-val", "base-new-val", "tpl-conflict-val"):
            self.assertNotIn(forbidden, rendered)

if __name__ == "__main__":
    unittest.main()
