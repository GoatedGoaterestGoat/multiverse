"""A plugin reading and answering the prompts an agent waits on through the plugin API (1.17), with only the
harness's side scripted (PluginTestCase.fake_prompts): the API's checks and core's caller rule, status gate,
validation, exclusive answer, record and wait are real."""
import json
import os
import re
import shlex
from pathlib import Path
import sys
from unittest import mock
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse import plugins
from multiverse.plugins import api, config, loader
from multiverse.plugins.testing import PluginTestCase
from multiverse.store import read, write

ANSWERER = {"module": "plugin", "api": "1.17", "permissions": ["agents.read", "prompts.answer"],
            "access": {"request": "act", "minimum": "observe"}}
BASH = api.WaitingPrompt(id="perm-1", kind="permission", tool="Bash", summary="rm -rf build", detail={"command": "x"},
                         choices=(api.PromptChoice(id="allow", label="Allow once"),
                                  api.PromptChoice(id="allow_always", label="Allow always", saves_rule=True),
                                  api.PromptChoice(id="deny", label="Deny", takes_message=True)))
ASK = api.WaitingPrompt(id="ask-1", kind="question", tool="AskUserQuestion", summary="Which colour?",
                        questions=(api.PromptQuestion(id="colour", question="Which colour?", free_text=False,
                                                      options=(("red", ""), ("blue", "")), takes_note=True),
                                   api.PromptQuestion(id="token", question="Your token?", secret=True),
                                   api.PromptQuestion(id="vault", question="Open the vault?", secret=True,
                                                      free_text=False, options=(("open", ""), ("shut", "")),
                                                      takes_note=True)))


LATER = api.WaitingPrompt(id="later-1", kind="question", tool="request_user_input_async", summary="Which branch?",
                          requires_waiting=False, questions=(api.PromptQuestion(id="0", question="Which branch?",
                                                                                options=(("main", ""), ("next", "")),
                                                                                free_text=False),))
NOW = api.WaitingPrompt(id="now-1", kind="question", tool="requestUserInput", summary="Proceed?",
                        questions=(api.PromptQuestion(id="0", question="Proceed?", options=(("yes", ""), ("no", "")),
                                                      free_text=False),))


class PromptApiTest(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.write_plugin("answerer", ANSWERER, {"plugin.py": "def register(mv): pass\n"})
        self.enable("answerer")
        # A bound generation: core answers only a prompt of the agent's recorded conversation and launch.
        self.directory = self.agent("worker", harness="claude", native_id=str(uuid4()), runtime={"status": "waiting"})
        self.worker = self.loaded_plugin("answerer").universe(self.root).agent("worker")

    def test_a_result_says_who_answered_and_what_only_to_a_plugin_that_reads_conversations(self):
        """prompt_result says who answered, and what only with transcripts.read, never a secret; else answers leak."""
        from dataclasses import replace
        fake = self.fake_prompts([BASH, ASK, replace(BASH, id="perm-2")], {}, {}, {})
        self.write_plugin("listener", {"extends": ["events"], "events": ["agent.prompt", "prompt.*"]})
        self.enable("listener")  # so the journal records the answers' events
        reader = {**ANSWERER, "permissions": [*ANSWERER["permissions"], "transcripts.read"]}
        self.write_plugin("reader", reader, {"plugin.py": "def register(mv): pass\n"})
        self.enable("reader")
        reading = self.loaded_plugin("reader").universe(self.root).agent("worker")
        done = reading.answer_prompt("ask-1", answers={"colour": "blue", "token": "s3cret", "vault": "open"},
                                     notes={"colour": "a calm one", "vault": "n0te-secret"})
        self.assertEqual((done.state, done.by), ("answered", {"kind": "plugin", "name": "reader"}))
        expected = {"answers": {"colour": ["blue"], "token": {"secret": True}, "vault": {"secret": True}},
                    "notes": {"colour": "a calm one", "vault": {"secret": True}}}
        self.assertEqual(done.answer, expected)
        self.assertEqual(reading.prompt_result("ask-1").answer, expected)  # kept, after it settled
        found = self.worker.prompt_result("ask-1")  # a plugin without transcripts.read
        self.assertEqual((found.by, found.answer, found.person_answer),
                         ({"kind": "plugin", "name": "reader"}, None, None))
        from multiverse.runtime import prompts
        mine = prompts.answer(self.root, "worker", "perm-1", choice="deny", message="not now", wait=False)
        self.assertEqual((mine.by, mine.answer), ({"kind": "mv2"}, {  # the person through mv2 answer
            "choice": {"id": "deny", "label": "Deny", "short": None, "meaning": None},
            "message": "not now"}))
        long = prompts.answer(self.root, "worker", "perm-2", choice="deny", message="m" * 40_000, wait=False).answer
        self.assertEqual((len(long["message"]), "truncated" in long), (40_000, False))  # fits its record: kept whole
        record = read(self.directory / "prompts" / "perm-2.json")
        self.assertLessEqual(len(json.dumps(record, ensure_ascii=False).encode()), prompts.LIMIT)  # the record fits
        from multiverse.plugins import events
        journal = json.dumps(events.read(self.root, 0)[0])
        self.assertIn('"agent.prompt"', journal)
        for kept_out in ("s3cret", "n0te-secret"):
            self.assertNotIn(kept_out, (self.directory / "prompts" / "ask-1.json").read_text())
        for text in ("a calm one", "not now", "blue"):
            self.assertNotIn(text, journal)  # the journal stays text-free
        self.assertEqual(len(fake.answers), 3)
        self.write_plugin("sender", {**ANSWERER, "permissions": ["prompts.answer"]},
                          {"plugin.py": "def register(mv): pass\n"})
        self.enable("sender")
        self.fake_prompts([replace(BASH, id="perm-3")], {})
        blind = api.Agent(self.worker.record, self.loaded_plugin("sender"))  # prompts.answer only
        done = blind.answer_prompt("perm-3", choice="deny")
        self.assertEqual((done.state, done.by), ("answered", None))  # no agents.read: no 'by'

    def loaded_plugin(self, name):
        loader.reset()
        return api.Plugin(loader.load(self.entry(name)))

    def test_a_plugin_answers_an_open_prompt_once_and_never_as_the_person(self):
        """A plugin lists a waiting agent's prompts without the choices that save the person's rules, answers one
        once, reads a submitted answer later without resending, and every refusal (a rule-saving choice, a second
        answer, an answer from an agent's shell, an agent not waiting, observe access, a missing or access-only
        prompts.answer) sends nothing; fragile because answering approves commands with the person's authority,
        so a lost caller or permission check lets a plugin or an agent grant itself standing rules, unseen."""
        fake = self.fake_prompts([BASH, ASK], {}, "pending")
        listed = self.worker.waiting_prompts()
        self.assertEqual((listed.state, listed.coverage), ("ok", "complete"))
        self.assertIsInstance(listed.prompts[0], api.WaitingPrompt)
        self.assertIsInstance(listed.prompts[0].choices[0], api.PromptChoice)
        self.assertEqual([choice.id for choice in listed.prompts[0].choices], ["allow", "deny"])  # no rule-saving one
        self.assertEqual(listed.prompts[1].questions[0].options, (("red", ""), ("blue", "")))
        refusals = (  # (what, call, cause): each comes back refused and sends nothing
            ("a choice that saves the person's rule", lambda: self.worker.answer_prompt("perm-1", choice="allow_always"),
             "person_only"),
            ("a choice it doesn't offer", lambda: self.worker.answer_prompt("perm-1", choice="maybe"), "not_offered"),
            ("an answer missing a required question", lambda: self.worker.answer_prompt("ask-1",
                                                                                        answers={"colour": "red"}),
             "missing_answer"),
            ("an answer from an agent's shell", lambda: self.from_agent(lambda: self.worker.answer_prompt(
                "perm-1", choice="allow")), "agent_caller"),
        )
        for what, call, cause in refusals:
            with self.subTest(what):
                refused = call()
                self.assertIsInstance(refused, api.PromptResult)
                self.assertEqual((refused.state, refused.cause), ("refused", cause))
                self.assertTrue(refused.reason)
        self.assertEqual(fake.answers, [])
        answered = self.worker.answer_prompt("perm-1", choice="allow")
        self.assertEqual((answered.state, answered.saved_rule), ("answered", False))
        record = read(self.directory / "prompts" / "perm-1.json")
        self.assertEqual((record["caller"], record["choice"]), ({"kind": "plugin", "name": "answerer"}, "allow"))
        again = self.worker.answer_prompt("perm-1", choice="allow")
        self.assertEqual((again.state, again.cause), ("refused", "already_answered"))
        with self.subTest("a secret answer, submitted and read later"):
            with self.assertRaisesRegex(api.Error, "notes"):
                self.worker.answer_prompt("ask-1", answers={"colour": "blue", "token": "s3cret"}, notes=["why"])
            pending = self.worker.answer_prompt("ask-1", answers={"colour": "blue", "token": "s3cret", "vault": "open"},
                                                notes={"colour": "a calm one", "vault": "n0te-secret"}, wait=False)
            self.assertEqual(pending.state, "submitted")
            self.assertEqual(self.worker.prompt_result("ask-1").state, "submitted")
            fake.settle("ask-1")
            self.assertEqual(self.worker.prompt_result("ask-1").state, "answered")
            self.assertEqual(fake.answers[-1]["answers"], {"colour": ("blue",), "token": ("***",), "vault": ("***",)})
            self.assertEqual(fake.answers[-1]["notes"], {"colour": "a calm one", "vault": "***"})
            stored = (self.directory / "prompts" / "ask-1.json").read_text()
            for kept_out in ("s3cret", "n0te-secret"):  # no secret answer or note is kept
                self.assertNotIn(kept_out, stored)
        self.assertEqual([item["id"] for item in fake.answers], ["perm-1", "ask-1"])  # once each, never resent
        with self.subTest("an agent that isn't waiting"):
            runtime = read(self.directory / "runtime.json")
            write(self.directory / "runtime.json", {**runtime, "status": "idle"})
            listed = self.worker.waiting_prompts()  # only prompts that don't need it waiting: none here
            self.assertEqual((listed.state, listed.prompts), ("ok", ()))
            self.assertNotEqual(self.worker.answer_prompt("perm-2", choice="allow").state, "answered")
            self.assertEqual(len(fake.answers), 2)
        with self.subTest("observe access reads but never answers"):
            config.set_grant(self.root, "answerer", "observe")
            watcher = self.loaded_plugin("answerer").universe(self.root).agent("worker")
            self.assertEqual(watcher.prompt_result("perm-1").state, "answered")
            with self.assertRaises(api.AccessDenied):
                watcher.answer_prompt("perm-1", choice="allow")
        for name, manifest, refusal in (
                ("reader", {**ANSWERER, "permissions": ["agents.read"]}, "prompts.answer"),
                ("granted", {k: v for k, v in ANSWERER.items() if k != "permissions"}, "plugins grant granted act")):
            with self.subTest("without prompts.answer, or act a person allowed it", plugin=name):
                self.write_plugin(name, manifest, {"plugin.py": "def register(mv): pass\n"})
                self.enable(name)
                other = self.loaded_plugin(name).universe(self.root).agent("worker")
                with self.assertRaisesRegex(api.Error, refusal):
                    other.answer_prompt("perm-1", choice="allow")
        self.assertEqual(len(fake.answers), 2)

    def test_what_a_permission_would_allow_reaches_only_a_plugin_that_reads_conversations(self):
        """A permission's request (1.25: a file's whole new text, an edit's old and new, a command's whole line) and the
        harness's own detail reach a plugin only with transcripts.read; fragile because a lost gate hands conversation
        content to a plugin allowed to see only the agent's state, and nothing shows it."""
        write_file = api.PromptRequest(changes=(api.PromptChange(path="/w/a.txt", action="write", content="x" * 70),),
                                       cut={"changes[0].content": 90})
        edit_file = api.PromptRequest(cwd="/w", changes=(
            api.PromptChange(path="/w/b.py", action="edit", old="one", new="two", all=True),
            api.PromptChange(path="/w/c.py", action="edit", diff="@@ -1 +1 @@"),))
        command = api.PromptRequest(command="rm -rf build", cwd="/w", input={"timeout": 5})
        too_big = api.PromptRequest(cut={"$": None})  # the harness couldn't give it whole, nor say how long it was
        from dataclasses import replace
        self.fake_prompts([replace(BASH, request=command),
                           replace(BASH, id="perm-2", tool="Write", request=write_file, detail={"file_path": "/w/a.txt"}),
                           replace(BASH, id="perm-3", tool="Edit", request=edit_file),
                           replace(BASH, id="perm-4", request=too_big), ASK])
        reader = {**ANSWERER, "permissions": [*ANSWERER["permissions"], "transcripts.read"]}
        observer = {"module": "plugin", "api": "1.25", "access": {"request": "observe", "minimum": "observe"}}
        for name, manifest in (("reader", reader), ("observer", observer)):
            self.write_plugin(name, manifest, {"plugin.py": "def register(mv): pass\n"})
            self.enable(name)
        for name, reads in (("reader", True), ("observer", True), ("answerer", False)):
            with self.subTest(name, reads=reads):
                seen = self.loaded_plugin(name).universe(self.root).agent("worker").waiting_prompts().prompts
                self.assertEqual([item.id for item in seen], ["perm-1", "perm-2", "perm-3", "perm-4", "ask-1"])
                self.assertEqual([item.request for item in seen], [command, write_file, edit_file, too_big, None]
                                 if reads else [None] * 5)
                self.assertEqual(seen[0].detail, {"command": "x"} if reads else {})
                self.assertEqual((seen[0].summary, seen[0].tool, [choice.id for choice in seen[0].choices]),
                                 ("rm -rf build", "Bash", ["allow", "deny"]))  # what a plugin sees with agents.read
                if reads:
                    self.assertIsInstance(seen[2].request.changes[0], api.PromptChange)
                    seen[0].request.input["timeout"] = 99  # a copy: the next read is as the harness gave it
                    again = self.loaded_plugin(name).universe(self.root).agent("worker").waiting_prompts()
                    self.assertEqual(again.prompts[0].request.input, {"timeout": 5})

    def test_act_covers_answering_only_where_a_person_allowed_it(self):
        """act carries prompts.answer (1.25), but only a person's own choice of act covers it; fragile because no
        grant, one made before 1.25 or an agent's would let a plugin approve commands with the person's authority,
        and nobody would see it happen."""
        from dataclasses import replace
        fake = self.fake_prompts([BASH, replace(BASH, id="perm-2")], {}, {})
        granted = {k: v for k, v in ANSWERER.items() if k != "permissions"}
        self.write_plugin("granted", granted, {"plugin.py": "def register(mv): pass\n"})
        self.enable("granted")  # on with no grant recorded: it has act, as before 1.25
        worker = self.loaded_plugin("granted").universe(self.root).agent("worker")
        command = f"mv2 -u {shlex.quote(str(self.root))} plugins grant granted act"

        def refused():
            with self.assertRaisesRegex(api.AccessDenied, re.escape(command)):
                worker.answer_prompt("perm-1", choice="allow")

        def answering():
            row = next(item for item in plugins.listing(self.root) if item["name"] == "granted")
            return row["access"]["answering"]

        with self.subTest("no grant recorded"):
            refused()
            self.assertIn(command, " ".join(plugins.answering_unconfirmed(self.root)))
            self.assertIn(command, " ".join(plugins.notes(self.root)))  # what doctor says
            self.assertIs(answering(), False)
            from multiverse.tools import plugins as tool
            self.assertIn("doesn't cover answering agents' prompts yet: mv2 plugins grant granted act",
                          tool.text("list", tool.run(self.root)))
            info = tool.text("info", tool.run(self.root, plugin_action="info", name="granted"))
            self.assertIn("Its act doesn't cover answering agents' prompts yet (mv2 plugins grant granted act):\n- "
                          "answer agents'", info)
            self.assertEqual(info.count("- answer agents' permission prompts"), 1)
        with self.subTest("an act grant recorded before 1.25, or by an agent"):
            config.set_grant(self.root, "granted", "act")
            refused()
            raised = self.from_agent(lambda: tool.run(self.root, plugin_action="grant", name="granted", level="act"))
            self.assertIn("only a person allows that, with mv2 plugins grant granted act", tool.text("grant", raised))
            refused()
        with self.subTest("a person's act grant"):
            plugins.set_grant(self.root, "granted", "act")
            self.assertEqual(worker.answer_prompt("perm-1", choice="allow").state, "answered")
            self.assertEqual((plugins.answering_unconfirmed(self.root), answering()), ([], True))
        with self.subTest("a lower grant takes it away; act again comes from the person"):
            plugins.set_grant(self.root, "granted", "spend")
            self.assertNotIn("granted", config.load(self.root).answering)
            plugins.set_grant(self.root, "granted", "act")
            self.assertEqual(worker.answer_prompt("perm-2", choice="allow").state, "answered")
        with self.subTest("turned on with act chosen by a person, with nothing chosen, or by an agent"):
            needs_act = {**granted, "access": {"request": "act", "minimum": "act"}}  # an agent may grant it act
            for name, manifest, grant, agent in (("chosen", granted, "act", False), ("unchosen", granted, None, False),
                                                 ("agents", needs_act, "act", True)):
                self.write_plugin(name, manifest, {"plugin.py": "def register(mv): pass\n"})
                turn_on = lambda: plugins.set_enabled(self.root, name, True, grant=grant)
                self.from_agent(turn_on) if agent else turn_on()
                self.assertEqual(config.load(self.root).access.get(name), grant, name)
                self.assertEqual(name in config.load(self.root).answering, name == "chosen", name)
        with self.subTest("a new subverse doesn't inherit it: a person allows it once in each universe"):
            from multiverse.universe import inheritance
            child = self.work / "two words" / "child"  # a folder the command must quote
            inheritance.create(self.root, child, "child", self.work / "project")
            self.assertEqual(config.load(child).access.get("granted"), "act")  # grants are inherited, as before
            self.assertNotEqual(config.load(child).answering_universe, config.identity(child))  # the parent's list
            self.assertIn(f"mv2 -u {shlex.quote(str(child))} plugins grant granted act",
                          " ".join(plugins.answering_unconfirmed(child)))
        with self.subTest("plugins.json keeps the list with other changes, and forgets it with the plugin"):
            plugins.set_enabled(self.root, "chosen", False)  # off: kept, like its grant
            self.assertIn("chosen", config.load(self.root).answering)
            config.forget(self.root, "chosen")
            self.assertEqual(config.load(self.root).answering, frozenset({"granted"}))
            data = read(config.path(self.root))
            for damaged in ("granted", ["granted"], {"universe": 3, "plugins": ["granted"]}):
                write(config.path(self.root), {**data, "answering": damaged})
                self.assertIn("answering", config.load(self.root).problem)
            write(config.path(self.root), data)
        with self.subTest("a list copied from another universe, such as a template made from it, allows nobody"):
            write(config.path(self.root), {**data, "answering": {"universe": "another", "plugins": ["granted", "chosen"]}})
            refused()
            plugins.set_grant(self.root, "granted", "act")  # the person here: the copied list is replaced, not added to
            self.assertEqual(read(config.path(self.root))["answering"],
                             {"universe": read(self.root / "universe.json")["id"], "plugins": ["granted"]})
        with self.subTest("where universe.json can't be read, a person's act adds nobody, then or once it is fixed"):
            identity = (self.root / "universe.json").read_text()
            (self.root / "universe.json").write_text("{")
            try:
                plugins.set_grant(self.root, "granted", "act")
                self.assertEqual(read(config.path(self.root))["answering"]["plugins"], [])
            finally:
                (self.root / "universe.json").write_text(identity)
            refused()
        self.assertEqual(len(fake.answers), 2)

    def from_agent(self, call):
        with mock.patch.dict(os.environ, {"MV2_AGENT_ID": "someone"}):
            return call()


    def test_a_plugin_follows_prompts_by_their_events_in_order(self):
        """Prompts open and close in the journal for a subscribed plugin, by id, in order and without text (1.21); else a plugin polls every agent or misses a prompt that came and went."""
        from multiverse.plugins import events
        self.write_plugin("follower", {"module": "plugin", "extends": ["events"],
                                       "events": ["prompt.*", "agent.prompt"]}, {"plugin.py": "def register(mv): pass\n"})
        self.enable("follower")
        fake = self.fake_prompts([], {})
        fake.show(BASH, self.directory)
        fake.show(LATER, self.directory)
        fake.end("later-1", self.directory, state="person")  # the person answered it in the terminal
        answered = self.worker.answer_prompt("perm-1", choice="allow")
        self.assertEqual(answered.state, "answered")
        found, _ = events.read(self.root, 0)
        seen = [(event["type"], event["data"]["id"], event["data"].get("state")) for event in found]
        self.assertEqual([row for row in seen if row[0].startswith("prompt.")],
                         [("prompt.opened", "perm-1", None), ("prompt.opened", "later-1", None),
                          ("prompt.closed", "later-1", "person"), ("prompt.closed", "perm-1", "submitted")])
        self.assertEqual(found[1]["data"], {"id": "later-1", "kind": "question", "requires_waiting": False})
        # mv2's own answer closes the prompt as it stood then; how it settled comes as agent.prompt.
        outcome = [event["data"] for event in found if event["type"] == "agent.prompt"]
        self.assertEqual((outcome[-1]["id"], outcome[-1]["state"], outcome[-1]["outcome"]),
                         ("perm-1", "answered", "answered"))
        text = json.dumps(found)
        for private in (BASH.summary, "rm -rf", events.REPLAY):
            self.assertNotIn(private, text)  # no prompt text, and never core's replay key

    def test_a_prompts_choices_and_display_read_the_same_for_every_harness(self):
        """A choice's meaning gets core's short label and a prompt's display passes through intact (1.21); else plugins parse each harness's labels and details again."""
        shown = api.WaitingPrompt(
            id="perm-2", kind="permission", tool="Bash", summary="npm test",
            display=api.PromptDisplay(title="Run a command", subject="npm test", lines=("Runs the test suite",)),
            choices=(api.PromptChoice(id="allow", label="Allow once", meaning="allow"),
                     api.PromptChoice(id="session", label="Allow, and also allow Bash(npm test), for this session",
                                      meaning="allow_session"),
                     api.PromptChoice(id="strict", label="Allow with strict review", meaning="other",
                                      short="Allow, strict review"),
                     api.PromptChoice(id="old", label="Deny")))  # a harness that doesn't map it yet
        self.fake_prompts([shown])
        [listed] = self.worker.waiting_prompts().prompts
        self.assertEqual([(choice.meaning, choice.short) for choice in listed.choices],
                         [("allow", "Allow once"), ("allow_session", "Allow for session"),
                          ("other", "Allow, strict review"), (None, None)])
        self.assertEqual(listed.display, api.PromptDisplay(title="Run a command", subject="npm test",
                                                           lines=("Runs the test suite",)))

    def test_a_question_that_does_not_stop_the_agent_is_answered_once_as_its_input(self):
        """Async questions are answered while the agent runs, sent once, text kept nowhere; a lost gate is unseen."""
        write(self.directory / "runtime.json", {**read(self.directory / "runtime.json"), "status": "running"})
        later2 = api.WaitingPrompt(**{**LATER.__dict__, "id": "later-2"})
        later3 = api.WaitingPrompt(**{**LATER.__dict__, "id": "later-3"})
        later4 = api.WaitingPrompt(**{**LATER.__dict__, "id": "later-4"})
        fake = self.fake_prompts([LATER, NOW, later2, later3, later4], {"state": "answered"}, "pending",
                                 {"state": "unknown"}, {"state": "refused"})
        listed = self.worker.waiting_prompts()
        self.assertEqual((listed.state, [prompt.id for prompt in listed.prompts]),
                         ("ok", ["later-1", "later-2", "later-3", "later-4"]))  # not now-1: it needs waiting
        self.assertIs(listed.prompts[0].requires_waiting, False)
        refused = self.worker.answer_prompt("now-1", answers={"0": "yes"})
        self.assertEqual((refused.state, refused.cause, len(fake.answers)), ("refused", "not_waiting", 0))
        cases = (("later-1", "answered", "answered"), ("later-2", "submitted", "answered"),
                 ("later-3", "unknown", "unknown"), ("later-4", "refused", "refused"))
        for prompt, first, settled in cases:
            with self.subTest(prompt):
                result = self.worker.answer_prompt(prompt, answers={"0": "next"}, timeout=0)
                self.assertEqual(result.state, first, result)
                self.assertEqual(result.cause, "not_delivered" if first == "refused" else result.cause)
                self.assertEqual(fake.answers[-1]["input"], "0: next")
                if first == "submitted":
                    self.assertEqual(self.worker.prompt_result(prompt).state, "submitted")
                    fake.settle(prompt, {"state": "answered"})
                self.assertEqual(self.worker.prompt_result(prompt).state, settled)
                self.assertNotIn(fake.answers[-1]["input"], (self.directory / "prompts" / f"{prompt}.json").read_text())
                again = self.worker.answer_prompt(prompt, answers={"0": "main"})
                self.assertEqual(again.state, "refused")
        self.assertEqual(len(fake.answers), 4)  # one delivery each, never a second
        with self.subTest("a secret answer is delivered, never shown back or kept"):
            token = api.WaitingPrompt(id="later-5", kind="question", tool="request_user_input_async",
                                      summary="Token?", requires_waiting=False,
                                      questions=(api.PromptQuestion(id="0", question="Token?", secret=True),))
            fake = self.fake_prompts([token], {"state": "answered"})
            self.assertEqual(self.worker.answer_prompt("later-5", answers={"0": "s3cret"}).state, "answered")
            self.assertEqual(fake.answers[-1]["input"], "0: ***")
            self.assertNotIn("s3cret", (self.directory / "prompts" / "later-5.json").read_text())


if __name__ == "__main__":
    import unittest
    unittest.main()
