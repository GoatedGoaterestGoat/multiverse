"""Interruption marks compete with ordinary unstructured text in Codex history."""
import unittest

from multiverse.harnesses.codex.normalization.interruptions import Notice, parse, render


class InterruptionTest(unittest.TestCase):
    def test_native_notices(self):
        """Keep dispatch, running and review outcomes distinct even when wrapped by another handler."""
        for text, notice in (
            ('aborted before dispatch', Notice('before_dispatch')),
            ('aborted before handler start: rollout budget exhausted',
             Notice('before_handler', 'rollout budget exhausted')),
            ('aborted by user after 0.1s', Notice('aborted', duration='0.1s')),
            ('Wall time: 3.4 seconds\naborted by user', Notice('exec_aborted', duration='3.4s')),
            ('patch rejected by user', Notice('patch_declined')),
            ('write_stdin rejected: rejected by user', Notice('user_declined', wrapper='write_stdin')),
            (r'exec_command failed: CreateProcess { message: "Rejected(\"rejected by user\")" }',
             Notice('user_declined', wrapper='exec_command')),
            ('Tool call blocked by PreToolUse hook: first. Tool: nested. Tool: Edit',
             Notice('tool_hook', 'first. Tool: nested', 'Edit')),
            ('tool call error: tool call failed for `srv/run`\n\nCaused by:\n'
             '    timed out awaiting tools/call after 300s',
             Notice('mcp_timeout', tool='srv/run', duration='300s')),
            ('tool call error: timed out awaiting tools/call after 125ms', Notice('mcp_timeout', duration='125ms')),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse(text), notice)
                self.assertEqual(render(notice), text)
        for notice in (Notice('review_rationale', 'quoted "path"\nnew line', wrapper='exec_command'),
                       Notice('review_timeout', wrapper='write_stdin')):
            self.assertEqual(parse(render(notice)), notice)

    def test_unrelated_failures(self):
        """An arbitrary failed command or tool can print the same words as an interruption."""
        for text in ('aborted', 'aborted by user after 1.2s\nextra', 'Output:\npatch rejected by user',
                     'exec_command failed: CreateProcess { message: "spawn failed" }',
                     'write_stdin failed: Unknown process id 3', 'command timed out after 10 milliseconds',
                     '{"timed_out":true}', 'tool call error: server timed out'):
            with self.subTest(text=text):
                self.assertIsNone(parse(text))
