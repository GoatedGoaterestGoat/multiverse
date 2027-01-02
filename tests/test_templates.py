"""The bundled template installs cleanly and keeps prompt bodies out of the bootstrap."""
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse import plugins, universe
from multiverse.plugins import loader
from multiverse.plugins.testing import plugin_module
from multiverse.runtime import model_choices
from multiverse.tools import init, refresh, subverse
from multiverse.ui.backend import LocalBackend
from multiverse.universe import catalog
from multiverse.universe import templates
from multiverse.store import read, write
from isolation import isolate


class BaseTemplateTest(unittest.TestCase):
    def setUp(self):
        isolate(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()

    def test_install_has_fresh_identity_empty_state_and_declarative_adapter(self):
        """Installing or cloning a universe or subverse never copies state/ and gives each a fresh id; a break goes
        unnoticed because the clone works while carrying another universe's sessions, and duplicate ids break pane-tag
        ownership."""
        work = self.work
        root = templates.create(work / "base", "base", "base", work)
        with self.subTest("a clone of an installed universe"):
            write(root / "state" / "private-session.json", {"secret": "never clone"})
            clone = templates.create(work / "base-clone", "base", str(root), work)
            self.assertNotEqual(read(root / "universe.json")["id"], read(clone / "universe.json")["id"])
            self.assertEqual(list((clone / "state" / "agents").iterdir()), [])
            self.assertFalse((clone / "state" / "private-session.json").exists())
            self.assertEqual(universe.workspace(clone), work)
            for harness in ("claude", "codex", "pi", "agy"):
                self.assertEqual(read(clone / "harnesses" / harness / "harness.json"),
                                 read(templates.TEMPLATES / "base" / "harnesses" / harness / "harness.json"))
            s23 = templates.create(work / "s23", "s23", "Silicon23", work)
            self.assertEqual(read(s23 / "harnesses" / "agy" / "harness.json"),
                             read(templates.TEMPLATES / "Silicon23" / "harnesses" / "agy" / "harness.json"))
            self.assertIn("--dangerously-skip-permissions",
                          read(s23 / "harnesses" / "agy" / "harness.json")["settings"]["args"])
            self.assertFalse(any(path.is_symlink() for path in clone.rglob("*")))
        with self.subTest("a recursive clone, its subverses included"):
            child = templates.create(root / "subverses" / "review", "review", workdir=work)
            templates.create(child / "subverses" / "verify", "verify", workdir=work)
            (child / "state" / "secret").write_text("never clone live state")
            clone = templates.create(work / "copy", "copy", str(root), work)
            old = list(universe.tree(root))
            new = list(universe.tree(clone))
            self.assertEqual(len(new), 3)
            self.assertFalse((new[1] / "state" / "secret").exists())
            for a, b in zip(old, new):
                self.assertNotEqual(read(a / "universe.json")["id"], read(b / "universe.json")["id"])
                self.assertEqual(universe.workspace(b), work)
            self.assertEqual(universe.resolve(child), child)
            self.assertEqual(universe.parent(child), root)
            with self.assertRaises(ValueError):
                templates.create(root, "overwrite")
        with self.subTest("init and the dashboard's new subverse"):
            installed = init.run(directory=str(work / "fresh"), name="fresh")
            self.assertEqual(installed["name"], "fresh")
            subverse = LocalBackend().subverse(root, {"name": "child"})
            self.assertEqual(subverse, root / "subverses/child")
            for made in (Path(installed["universe"]), subverse):
                self.assertNotEqual(read(made / "universe.json")["id"], read(root / "universe.json")["id"])
                self.assertEqual(list((made / "state/agents").iterdir()), [])

    def test_bootstrap_is_short_and_workflows_load_only_on_request(self):
        """The bootstrap stays within its word budget and skill and workflow bodies load only on request; a break goes
        unnoticed because a longer bootstrap still works and only costs every agent context on every launch."""
        for template in ("base", "Silicon23"):
            with self.subTest(template):
                root = templates.create(self.work / template, template, template, self.work)
                (root / "workflows" / "review" / "prompt.md").write_text("REVIEW_BODY_SENTINEL\n" * 1000)
                (root / "skills" / "coordination" / "SKILL.md").write_text("SENTINEL_LONG_CAPABILITY\n" * 1000)
                prompt = catalog.bootstrap(root, {"id": "test", "name": "test", "universe_id": "test"})
                self.assertLess(len(prompt.split()), 260)
                self.assertNotIn("REVIEW_BODY_SENTINEL", prompt)
                self.assertNotIn("SENTINEL_LONG_CAPABILITY", prompt)
                self.assertIn("REVIEW_BODY_SENTINEL", catalog.command(root, "review"))
                self.assertIn("SENTINEL_LONG_CAPABILITY", catalog.command(root, "coordination"))
                self.assertIn("review", [entry["name"] for entry in catalog.catalog(root)])
                self.assertTrue(catalog.command(root, "skills/handoff").strip())

    def test_silicon23_display_names_name_models_mv2_knows(self):
        """Silicon23 names its models briefly; a key that's misspelled or no longer in mv2's tables silently stops
        applying, and the Model column shows the long name again with nothing to say why."""
        root = templates.create(self.work / "team", "Silicon23", "Silicon23", self.work)
        for harness in ("claude", "codex", "agy"):
            with self.subTest(harness):
                names, overrides = model_choices.display_names(root, harness)
                self.assertTrue(overrides)
                self.assertEqual([key for key in overrides if key not in names], [])
                self.assertEqual([key for key in overrides if overrides[key] == names[key]], [])
                if harness == "claude":  # the user's choice: Opus and Sonnet are 5.6, and 5.5 keeps the table's names
                    for model, expected in (("claude-opus-5-6", "Opus"), ("claude-sonnet-5-6", "Sonnet"),
                                            ("opus", "Opus"), ("sonnet", "Sonnet"),
                                            ("claude-opus-5-5", "Opus 5.5"), ("claude-sonnet-5-5", "Sonnet 5.5")):
                        self.assertEqual(model_choices.model_name(root, {"harness": harness}, model, {}), expected)
                elif harness == "codex":
                    for model, expected in (("gpt-6.2-sol", "Sol"), ("gpt-6.3-astra", "Astra"),
                                            ("gpt-6.1-sol", "GPT 6.1 Sol"), ("gpt-6-astra", "GPT 6 Astra")):
                        self.assertEqual(model_choices.model_name(root, {"harness": harness}, model, {}), expected)
                elif harness == "agy":
                    for model, expected in (("gemini-4-neon", "Neon"), ("gemini-4-carbon", "Carbon"), ("gemini-4-argon", "Argon"),
                                            ("gemini-4-hydrogen", "Hydrogen"), ("gemini-3.8-flash", "Flash"),
                                            ("gemini-4-neon-xhigh", "Gemini Neon (xhigh)")):
                        self.assertEqual(model_choices.model_name(root, {"harness": harness}, model, {}), expected)

    def test_claude_readmes_name_the_checked_claude_code(self):
        """mv2 refresh copies these READMEs into every universe and nothing reads them, so a version check that misses
        one of their two stamps goes unnoticed (it happened once)."""
        root = Path(__file__).resolve().parents[1]
        checked = json.loads((root / "src/multiverse/harnesses/claude/defaults.json").read_text())["checked_cli_version"]
        for template in ("base", "Silicon23"):
            with self.subTest(template):
                page = (root / "src/multiverse/templates" / template / "harnesses/claude/README.md").read_text()
                self.assertIn(f"checked against Claude Code {checked}", page)
                self.assertIn(f"(Claude Code {checked};", page)

    def test_bundled_default_models_are_ones_their_subsets_allow(self):
        """A bundled template's default model outside its subset would get every launch from that template refused."""
        import os
        from multiverse import harnesses
        environment = dict(os.environ)
        allowed = {"claude": ({"claude-fable-5-2", "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5",
                                "claude-sonnet-5-6", "claude-sonnet-4-6", "claude-haiku-5-5"},
                              ("fable", "opus", "sonnet", "haiku"), "claude-opus-4-7"),
                   "codex": ({"gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna"}, (), "gpt-6-sol"),
                   "agy": ({"gemini-4-neon", "gemini-4-carbon", "gemini-4-argon", "gemini-4-hydrogen", "gemini-3.8-flash"}, (), "gpt-oss-120b")}
        for template in ("base", "Silicon23"):
            root = templates.create(self.work / template, template, template, self.work)
            claude = "claude-opus-5-6" if template == "Silicon23" else "opus"  # base: always the latest Opus (the user, 2027-01-01)
            for harness, default in (("claude", claude), ("codex", "gpt-6.2-sol"), ("agy", "gemini-4-neon")):
                with self.subTest(f"{template} {harness}"):
                    adapter = harnesses.load(root, harness)
                    self.assertEqual(adapter.default_model, default)
                    model_choices.validate_settings(root, adapter, environment=environment)
                    checked = model_choices.check(root, adapter, default, environment=environment)
                    self.assertTrue(checked.ok)
                    # an alias, as base's `opus`, is offered as the model it resolves to here
                    self.assertEqual(model_choices.for_launch(root, harness)["default_model"], checked.model)
                    if harness == "codex":
                        astra = "gpt-6.3-astra"
                        for operator in (False, True):
                            persistent = model_choices.check(root, adapter, astra, effort="persistent",
                                                             environment=environment, allow_effort=operator)
                            self.assertEqual(persistent.ok, operator or template == "base", persistent.reason)
                        if template == "Silicon23":
                            omitted = model_choices.check(root, adapter, astra, environment=environment,
                                                          use_default=True)
                            self.assertTrue(omitted.ok, omitted.reason)
                            self.assertEqual(omitted.effort, "high")
                    if template == "base":
                        self.assertFalse(model_choices.restricted(adapter))
                        continue
                    ids, aliases, outside = allowed[harness]
                    found = model_choices.catalog(root, adapter, environment=environment)
                    self.assertEqual({item.id for item in found.models}, ids)
                    for name in aliases:
                        self.assertTrue(model_choices.check(root, adapter, name, environment=environment).ok, name)
                    self.assertFalse(model_choices.check(root, adapter, outside, environment=environment).ok)


COMPACTION = Path(__file__).resolve().parents[1] / "plugins" / "compaction"
SETTINGS = "plugin-settings/compaction.json"


class Silicon23CompactionTest(unittest.TestCase):
    def setUp(self):
        isolate(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        loader.reset()
        self.addCleanup(loader.reset)

    def made(self, name, template):
        return templates.create(self.work / name / ".multiverse", name, str(template), self.work / name)

    def test_clean_silicon23_uses_its_own_switch_even_without_the_plugin(self):
        """An explicit-template subverse must enable compaction independently of the parent, even in a plain clone."""
        with mock.patch.object(loader, "CHECKOUT", None), mock.patch.object(loader, "_installed", []):
            parent = self.made("base", "base")
            self.assertFalse((parent / "plugins.json").exists())
            plugins.config.set_enabled(parent, "compaction", False)
            roots = (
                Path(init.run(directory=self.work / "team", template="Silicon23")["universe"]),
                Path(subverse.run(parent, name="team", template="Silicon23")["universe"]),
            )
            for root in roots:
                with self.subTest(root=root):
                    before = (root / SETTINGS).read_bytes()
                    self.assertEqual(plugins.migrate_on_first_use(root), [])
                    self.assertEqual(plugins.entry(root, "compaction").state, "missing")
                    self.assertTrue(any("mv2 plugins install compaction" in line for line in plugins.problems(root)))
                    plugins.set_enabled(root, "compaction", False)
                    self.assertEqual(plugins.problems(root), [])
                    self.assertEqual((root / SETTINGS).read_bytes(), before)

    def test_refresh_adds_the_switch_without_replacing_local_choices(self):
        """A new template switch must reach existing installs without silently enabling compaction against local choices."""
        template = self.work / "Silicon23"
        shutil.copytree(templates.TEMPLATES / "Silicon23", template)
        switch = template / "plugins.json"
        enabled = switch.read_bytes()
        switch.unlink()
        choices = (("no-switch", None), ("own-switches", {"remote": False}), ("explicit-off", {"compaction": False}))
        roots = {name: self.made(name, template) for name, _ in choices}
        switch.write_bytes(enabled)
        with mock.patch.object(loader, "CHECKOUT", None):
            for name, local in choices:
                with self.subTest(name):
                    root = roots[name]
                    path = root / "plugins.json"
                    if local is not None:
                        write(path, {"schema": 1, "enabled": local})
                    expected = enabled if local is None else path.read_bytes()
                    changes = refresh.run(root, apply=True)["universes"][0]["changes"]
                    self.assertEqual(next(item["action"] for item in changes if item["path"] == path.name),
                                     "add" if local is None else "local")
                    self.assertEqual(path.read_bytes(), expected)

    @unittest.skipUnless((COMPACTION / "plugin.json").is_file(), "the compaction submodule is not initialized")
    def test_claude_gets_the_templates_budget_and_everything_else_the_plugins_defaults(self):
        """The plugin ignores a key it doesn't know, so a misspelled key takes effect as nothing, with only a settings
        note to say why. Sonnet 4.6, the fallback both templates named, is the plugin's own default since 2026-12-06.
        Silicon23 builds on Sonnet 5.6 by its ID, the model its `Sonnet` names (the user, 2026-12-31), and shares the
        budget by recency (recency_boosted, ratio 7.5, half-life 6 turns; the user, 2027-01-02)."""
        support = plugin_module(COMPACTION, "support")
        used = {}
        for template, source in (("base", "base"), ("Silicon23", "Silicon23")):
            root = self.made(template, source)
            if template == "base":
                plugins.set_enabled(root, "compaction", True, grant="act")
            _, problem, _, notes = plugins.settings_of(root, "compaction")
            self.assertEqual((problem, notes), (None, ()), template)
            claude, problem = support.state(root, "claude", "claude")
            self.assertIsNone(problem)
            used[template] = claude, [support.config.load(root).for_harness(name) for name in ("codex", "pi", "agy")]
        (defaults, others), (claude, same) = used["base"], used["Silicon23"]
        self.assertFalse((templates.TEMPLATES / "base" / SETTINGS).exists())  # base: the plugin's own defaults
        self.assertEqual((defaults.default.budget, defaults.builder.fallback_model), (0, "claude-sonnet-4-6"))
        schedule = replace(defaults.default, budget=150000, scheduler="recency_boosted", recency_ratio=7.5,
                           recency_half_life=6.0)
        self.assertEqual(claude, replace(defaults, default=schedule,
                                         builder=replace(defaults.builder, model="claude-sonnet-5-6")))
        self.assertEqual(same, others)

    @unittest.skipUnless((COMPACTION / "plugin.json").is_file(), "the compaction submodule is not initialized")
    def test_refresh_gives_the_budget_only_to_a_universe_with_no_settings_of_its_own(self):
        """A universe made before the template had the file: refresh must never replace its own budget, nor put the
        template's file in front of an old compaction.json, whose conversion would then be lost without a word."""
        template = self.work / "Silicon23"
        shutil.copytree(templates.TEMPLATES / "Silicon23", template)
        shutil.rmtree(template / "plugin-settings")
        roots = {name: self.made(name, template) for name in ("none", "own", "old")}
        own = {"schema": 2, "harnesses": {"claude": {"default": {"budget": 70000}}}}
        write(roots["own"] / SETTINGS, own)
        write(roots["old"] / "compaction.json",
              {"schema": 1, "enabled": True, "harnesses": {"claude": {"default": {"budget": 90000}}}})
        shutil.copytree(templates.TEMPLATES / "Silicon23" / "plugin-settings", template / "plugin-settings")

        def action(name):
            changes = refresh.run(roots[name], apply=True)["universes"][0]["changes"]
            return {change["path"]: change["action"] for change in changes}.get(SETTINGS)
        budget = lambda name: read(roots[name] / SETTINGS)["harnesses"]["claude"]["default"]["budget"]
        self.assertEqual((action("none"), budget("none")), ("add", 150000))
        self.assertEqual((action("own"), read(roots["own"] / SETTINGS)), ("local", own))
        self.assertEqual(action("old"), "deferred")
        self.assertFalse((roots["old"] / SETTINGS).exists())
        [line] = plugins.migrate_on_first_use(roots["old"])
        self.assertIn("converted compaction.json to " + SETTINGS, line)
        self.assertEqual((action("old"), budget("old")), ("local", 90000))


if __name__ == "__main__":
    unittest.main()
