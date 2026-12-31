"""Focused Plugin API tests for normalized transcript reads, writes and run_once turns."""
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multiverse.harnesses import types
from multiverse.plugins import api, loader
from multiverse.plugins.testing import ClaudeRows, PluginTestCase
from multiverse.runtime import runs
from test_normalization_core import FakeNormalizerAdapter, PlainAdapter

READER = {"module": "plugin", "api": "1.27", "permissions": ["agents.read", "transcripts.read", "models.claude"]}
OBSERVE = {"module": "plugin", "api": "1.27", "access": {"request": "observe", "why": "normalize transcripts"}}
NO_READ = {"module": "plugin", "api": "1.27", "permissions": ["agents.read"]}


class PluginNormalizationTests(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.write_plugin("norm", READER, {"plugin.py": "def register(mv): pass\n"})
        self.enable("norm")
        self.write_plugin("obs", OBSERVE, {"plugin.py": "def register(mv): pass\n"})
        self.enable("obs")
        self.write_plugin("noread", NO_READ, {"plugin.py": "def register(mv): pass\n"})
        self.enable("noread")
        self.worker = self.agent("worker")
        rows = ClaudeRows()
        rows.prompt("Hello")
        rows.response("Hi")
        rows.turn_end()
        self.transcript(self.worker, rows.rows)
        self.mv = api.Plugin(loader.load(self.entry("norm")))
        self.mv_obs = api.Plugin(loader.load(self.entry("obs")))
        self.mv_no = api.Plugin(loader.load(self.entry("noread")))
        self.agent_ = self.mv.universe(self.root).agent("worker")
        self.claude = self.mv.universe(self.root).harness("claude")

    def test_normalized_transcript_and_from_normalized_enforce_permissions_and_stay_in_memory(self):
        """Normalized API calls require transcripts.read, work at observe access, forward provenance,
        reject malformed transcripts, preserve TranscriptChanged/retry and write no files."""
        store = self.work / "store"
        store.mkdir(exist_ok=True)
        # Update agent's recorded home to match the fake adapter.
        from multiverse.runtime import transcripts as runtime_transcripts
        from multiverse.store import read as read_json, write as write_json
        props_path = self.worker / "properties.json"
        props = read_json(props_path)
        props["native_session_home"] = str(store)
        write_json(props_path, props)

        self.assertGreaterEqual(api.VERSION, (1, 27))
        self.assertFalse(hasattr(api, "NORMALIZATION_API_VERSION"))
        self.assertEqual(self.mv_obs.access(self.root), "observe")
        adapter = FakeNormalizerAdapter(store)
        before_files = set(store.rglob("*"))
        with mock.patch("multiverse.harnesses.load", return_value=adapter):
            page = self.agent_.normalized_transcript(limit=10)
            self.assertIsInstance(page, api.NormalizedTranscriptPage)
            self.assertIsInstance(page.transcript, api.normalized.NormalizedTranscript)
            self.assertEqual(len(page.turns), 3)
            self.assertEqual(page.schema_version, 1)
            self.assertEqual(page.catalog_version, 1)
            self.assertEqual(page.lost, ("dropped demo meta",))

            opts = self.claude.normalization_options()
            self.assertIsInstance(opts, api.NormalizationOptions)
            self.assertEqual(opts.read_schema_versions, (1,))
            self.assertEqual(opts.write_schema_versions, (1,))

            built = self.claude.from_normalized(
                page.transcript,
                provenance=api.TargetProvenance(account="acct-1", provider="openai"),
                native_id="fresh-1",
            )
            self.assertIsInstance(built, api.NormalizedSession)
            self.assertEqual(built.native_id, "fresh-1")
            self.assertIsInstance(built.files[0], api.NormalizedFile)
            self.assertEqual(built.files[0].path, "sessions/fresh-1.jsonl")
            self.assertEqual(built.lost, ("dropped audio",))
            self.assertEqual(
                adapter.seen_writes[-1].provenance,
                types.TargetProvenance(account="acct-1", provider="openai"),
            )
            self.assertEqual(set(store.rglob("*")), before_files)

            # Observe-only plugin can make all three calls.
            obs_u = self.mv_obs.universe(self.root)
            self.assertEqual(len(obs_u.agent("worker").normalized_transcript(limit=10).turns), 3)
            self.assertEqual(obs_u.harness("claude").normalization_options().write_schema_versions, (1,))
            obs_built = obs_u.harness("claude").from_normalized(page.transcript, native_id="obs-1")
            self.assertEqual(obs_built.native_id, "obs-1")

            # Missing transcripts.read permission must be refused before calling the adapter.
            no_u = self.mv_no.universe(self.root)
            with self.assertRaisesRegex(api.Error, "transcripts.read"):
                no_u.agent("worker").normalized_transcript()
            with self.assertRaisesRegex(api.Error, "transcripts.read"):
                no_u.harness("claude").normalization_options()
            with self.assertRaisesRegex(api.Error, "transcripts.read"):
                no_u.harness("claude").from_normalized(page.transcript)

            # Malformed transcript is refused as api.Error before calling the adapter.
            writes_before = len(adapter.seen_writes)
            with self.assertRaisesRegex(api.Error, r"turns\[0\]"):
                self.claude.from_normalized(api.normalized.NormalizedTranscript(turns=("x",)))
            bad_body = api.normalized.Turn(id="t-bad", entries=(api.normalized.Entry(body="hello"),))
            with self.assertRaisesRegex(api.Error, r"body"):
                self.claude.from_normalized(api.normalized.NormalizedTranscript(turns=(bad_body,)))
            none_part = api.normalized.Prompt(parts=(api.normalized.TextPart(text=None),))
            bad_none = api.normalized.Turn(id="t-none", entries=(api.normalized.Entry(body=none_part),))
            with self.assertRaisesRegex(api.Error, r"text"):
                self.claude.from_normalized(api.normalized.NormalizedTranscript(turns=(bad_none,)))
            self.assertEqual(len(adapter.seen_writes), writes_before)

        # Harness without a normalizer: options reports empty versions with a reason; read/write raise Unavailable.
        plain = PlainAdapter(store)
        with mock.patch("multiverse.harnesses.load", return_value=plain):
            plain_opts = self.claude.normalization_options()
            self.assertEqual(plain_opts.read_schema_versions, ())
            self.assertEqual(plain_opts.write_schema_versions, ())
            self.assertTrue(plain_opts.reason)
            with self.assertRaises(api.TranscriptUnavailable):
                self.agent_.normalized_transcript()
            with self.assertRaises(api.TranscriptUnavailable):
                self.claude.from_normalized(page.transcript)

        # Shared Agent._transcript translation preserves TranscriptChanged and retry=True on Unavailable.
        with mock.patch(
            "multiverse.runtime.normalization.read_normalized",
            side_effect=runtime_transcripts.Changed("replaced", "mv2-row-v1:next", "g2"),
        ):
            with self.assertRaises(api.TranscriptChanged) as changed:
                self.agent_.normalized_transcript()
            self.assertEqual((changed.exception.reason, changed.exception.resume, changed.exception.generation),
                             ("replaced", "mv2-row-v1:next", "g2"))
        with mock.patch(
            "multiverse.runtime.normalization.read_normalized",
            side_effect=runtime_transcripts.Unavailable("switching", retry=True),
        ):
            with self.assertRaises(api.TranscriptUnavailable) as retryable:
                self.agent_.normalized_transcript()
            self.assertTrue(retryable.exception.retry)

    def test_run_once_accepts_or_refuses_normalized_turns_by_run_options(self):
        """harness.run_once validates normalized Turns, enforces run_options and works end-to-end
        with PluginTestCase.fake_runs."""
        prompt_entry = api.normalized.Entry(
            body=api.normalized.Prompt(parts=(api.normalized.TextPart(text="hi"),)),
            role="user",
        )
        turn = api.normalized.Turn(id="t1", entries=(prompt_entry,))
        seen = []

        def fake_run(adapter, request, **kwargs):
            seen.append(request)
            return types.RunReply(text="ok", model="haiku", lost=("dropped thinking",))

        opts_yes = types.RunOptions(supported=True, normalized_schemas=(1,), normalized_media=True)
        with mock.patch.multiple(runs, run_once=fake_run, options=lambda adapter, *, environment, **where: opts_yes):
            got_opts = self.claude.run_options()
            self.assertEqual(got_opts.normalized_schemas, (1,))
            self.assertTrue(got_opts.normalized_media)
            reply = self.claude.run_once([turn], prompt="go", system="sys", model="haiku")
            self.assertEqual(reply.text, "ok")
            self.assertEqual(reply.lost, ("dropped thinking",))
            self.assertEqual(len(seen), 1)
            self.assertIsInstance(seen[0].messages[0], api.normalized.Turn)

            # Malformed Turn is refused as api.Error before spending.
            seen.clear()
            bad_turn = api.normalized.Turn(id="bad", entries=("x",))
            with self.assertRaisesRegex(api.Error, r"entries\[0\]"):
                self.claude.run_once([bad_turn], prompt="go", system="sys", model="haiku")
            with self.assertRaisesRegex(api.Error, r"body"):
                self.claude.run_once(
                    [api.normalized.Turn(id="bad2", entries=(api.normalized.Entry(body="hello"),))],
                    prompt="go", system="sys", model="haiku",
                )
            self.assertEqual(seen, [])

        seen.clear()
        opts_no = types.RunOptions(supported=True, normalized_schemas=())
        with mock.patch.multiple(runs, run_once=fake_run, options=lambda adapter, *, environment, **where: opts_no):
            with self.assertRaises(api.Error):
                self.claude.run_once([turn], prompt="go", system="sys", model="haiku")
            self.assertEqual(seen, [])

        # PluginTestCase.fake_runs passes normalized Turns through into fake.requests without error.
        from multiverse import harnesses
        fake = self.fake_runs(api.Reply(text="via-fake", model="haiku"))
        real_claude = harnesses.load(self.root, "claude")

        class _TurnRunAdapter(type(real_claude)):
            def run_options(self, environment):
                return types.RunOptions(supported=True, normalized_schemas=(1,), normalized_media=True)

            def run_plan(self, request, *, environment, run):
                return types.RunPlan(
                    command=types.CommandSpec(argv=("true",)),
                    interpret=lambda result: types.RunReply(text="unused", model=request.model),
                )

        wrapped = object.__new__(_TurnRunAdapter)
        wrapped.__dict__.update(real_claude.__dict__)
        with mock.patch("multiverse.harnesses.load", return_value=wrapped):
            reply = self.claude.run_once([turn], prompt="go", system="sys", model="haiku")
        self.assertEqual(reply.text, "via-fake")
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(fake.requests[0]["messages"], [turn])

    def test_in_turn_flag_and_pinned_tip_pagination_across_turn_start(self):
        """An unpinned read in a turn raises TranscriptUnavailable(retry=True, in_turn=True); pinned tip finishes."""
        from multiverse.store import read as read_json, write as write_json

        store = self.root / "norm-store-tip"
        store.mkdir()
        props = read_json(self.agent_.directory / "properties.json")
        write_json(self.agent_.directory / "properties.json", {**props, "native_session_home": str(store)})
        adapter = FakeNormalizerAdapter(store)

        with mock.patch("multiverse.harnesses.load", return_value=adapter):
            # Start paging while idle, pinning tip from page 1.
            page1 = self.agent_.normalized_transcript(limit=1)
            self.assertEqual([t.id for t in page1.turns], ["r0"])
            self.assertFalse(page1.at_end)
            tip = page1.transcript.tip
            self.assertEqual(tip, "r5")

            # A new turn starts before page 2: unpinned read is refused with retry=True and in_turn=True.
            rt = read_json(self.agent_.directory / "runtime.json")
            write_json(self.agent_.directory / "runtime.json", {**rt, "status": "working", "in_turn": True})
            with self.assertRaises(api.TranscriptUnavailable) as caught:
                self.agent_.normalized_transcript(after=page1.next, limit=1)
            self.assertTrue(caught.exception.retry)
            self.assertTrue(caught.exception.in_turn)

            # Pinned tip read succeeds through the remaining pages.
            page2 = self.agent_.normalized_transcript(after=page1.next, tip=tip, limit=1)
            self.assertEqual([t.id for t in page2.turns], ["r2"])
            page3 = self.agent_.normalized_transcript(after=page2.next, tip=tip, limit=1)
            self.assertEqual([t.id for t in page3.turns], ["r4"])
            self.assertTrue(page3.at_end)

    def test_a_session_written_through_the_api_is_for_the_installed_claude(self):
        """A fork or a conversion is written through this path and names no Claude version: the session must carry the
        turn numbers of the Claude the agent runs, or Claude resumes it numbering nothing and splits joined prompts."""
        page = self.agent_.normalized_transcript(limit=10)
        nt = api.normalized
        later = nt.Turn(id="t-later", kind="prompt", source="person", source_harness="claude", entries=(
            nt.Entry(body=nt.Compaction(trigger="plugin", summary="Earlier work"), role="harness"),
            nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text="Next"),), source="person", started_turn=True), role="user"),
            nt.Entry(body=nt.Text(parts=(nt.TextPart(text="Done"),)), role="assistant")))
        transcript = nt.NormalizedTranscript(turns=(*page.transcript.turns, later))
        from multiverse.harnesses.claude import ClaudeAdapter
        for installed, numbered in (((2, 1, 358), True), (None, False)):
            with self.subTest(installed=installed), mock.patch(
                    "multiverse.harnesses.claude.claude_version", return_value=installed) as asked, mock.patch.object(
                    ClaudeAdapter, "_run_executable", return_value="/agent/bin/claude") as found:
                built = self.claude.from_normalized(transcript, cwd=str(self.work), native_id="0b0c5e5e-1d4e-4f5a-8a1b-2c3d4e5f6a7b")
                rows = [json.loads(line) for line in built.files[0].content.splitlines()]
                self.assertEqual(any("turnPosition" in row for row in rows), numbered)
                self.assertIn("PATH", found.call_args.args[0])  # the agent's launch environment, which names its Claude
                self.assertEqual(asked.call_args.args[0], "/agent/bin/claude")

    def test_importing_api_and_runs_does_not_load_normalized_transcript(self):
        """Plain CLI commands, plugins and non-normalized runs must not pay the normalized_transcript import cost."""
        import subprocess
        code = (
            'import sys, multiverse.plugins.api, multiverse.runtime.runs\n'
            'assert "multiverse.normalized_transcript" not in sys.modules\n'
            'assert multiverse.plugins.api.normalized.SCHEMA_VERSION == 1\n'
            'assert "multiverse.normalized_transcript" in sys.modules\n'
        )
        completed = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)


if __name__ == "__main__":
    unittest.main()
