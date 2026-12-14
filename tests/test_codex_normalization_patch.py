"""Native apply_patch parsing and replay using synthetic patch text only."""
from decimal import Decimal
import json
import unittest

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex.normalization import cells, patch
from multiverse.harnesses.codex.normalization.context import Context


class PatchTest(unittest.TestCase):
    def test_update(self):
        """A context line may look like a marker, and dropping its leading space would create another operation."""
        text = ('*** Begin Patch\n*** Environment ID: local\n*** Update File: p\n'
                '@@ def f():\n *** Delete File: p\n-one\n+two \n\n'
                '@@\n+after\n+\n*** End of File\n*** End Patch\n')
        parsed = patch.parse(text)
        self.assertEqual(parsed.environment_id, 'local')
        change, append = parsed.files[0].chunks
        self.assertEqual(change.header, '@@ def f():')
        self.assertEqual(change.old_text(), '*** Delete File: p\none\n\n')
        self.assertEqual(change.new_text(), '*** Delete File: p\ntwo \n\n')
        self.assertFalse(change.additions_only)
        self.assertTrue(append.additions_only)
        self.assertTrue(append.at_eof)
        self.assertEqual(append.new_text(), 'after\n\n')
        self.assertEqual(patch.render(parsed), text)

    def test_move_and_summary(self):
        """The success record regroups operations and names destinations, but the patch must keep causal order."""
        text = ('*** Begin Patch\n*** Delete File: d\n*** Update File: from\n*** Move to: to\n-x\n+y\n'
                '*** Add File: z\n+hello\u2028world\n+\n*** Add File: a\n*** End Patch')
        parsed = patch.parse(text)
        self.assertEqual(parsed.files[2].contents, 'hello\u2028world\n\n')
        self.assertEqual(patch.render(parsed), text)
        expected = ('Exit code: 0\nWall time: 1 seconds\nOutput:\n'
                    'Success. Updated the following files:\nA z\nA a\nM to\nD d\n')
        self.assertEqual(patch.success(parsed, Decimal('0.95')), expected)
        self.assertEqual(patch.parse_success(expected, parsed), Decimal('1'))
        self.assertIsNone(patch.parse_success(expected.replace('M to', 'M from'), parsed))
        for error in ('apply_patch verification failed: missing path',
                      expected.replace('Exit code: 0', 'Exit code: 1')):
            self.assertIsNone(patch.parse_success(error, parsed))
            self.assertTrue(patch.is_error(error))

    def test_raw_fallback(self):
        """Malformed patches must stay raw so a valid prefix cannot be mistaken for a successful write."""
        for body in (
            '*** Environment ID: a\n*** Environment ID: b\n*** Add File: x',
            '*** Environment ID:   \n*** Delete File: x',
            '*** Update File: x\n*** Move to: y',
            '*** Update File: x\n@@\n@@\n+x',
            '*** Update File: x\n+x\n*** End of File\n+y',
            '*** Add File: x\n+ok\n*** Delete File: y\n+oops',
        ):
            with self.subTest(body=body):
                self.assertIsNone(patch.parse('*** Begin Patch\n' + body + '\n*** End Patch'))
        for file in (patch.FileHunk('Add', 'x', 'missing newline'),
                     patch.FileHunk('Delete', 'x\n*** Delete File: y')):
            with self.assertRaises(ValueError):
                patch.render(patch.Patch((file,)))


class PatchNormalizationTest(unittest.TestCase):
    def _ctx(self, cwd='/work'):
        return Context(cwd=cwd, model='gpt-6.1-terra', provider='openai', account='acct-1')

    def test_apply_patch_classification_read_and_round_trip(self):
        """apply_patch must classify single add/append as write_file, single update as edit_file, and larger/malformed forms as patch_files."""
        ctx = self._ctx()
        # 1. Single Add -> write_file
        add_text = '*** Begin Patch\n*** Add File: a.txt\n+hello\n*** End Patch'
        add_out = patch.success(patch.parse(add_text), Decimal('0.2'))
        action = patch.read(
            {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'p1', 'input': add_text},
            {'type': 'custom_tool_call_output', 'call_id': 'p1', 'output': add_out},
            None, ctx=ctx,
        )
        self.assertEqual(action.call.tool, 'write_file')
        self.assertEqual(action.call.arguments, n.WriteFileArgs(path='a.txt', content='hello\n'))
        self.assertEqual(action.result.detail, n.WriteFileDetail(outcome='created', wall_time_ms=200))
        self.assertEqual(action.result.content, ())

        # 2. Single pure append -> write_file(append=True)
        append_text = '*** Begin Patch\n*** Update File: a.txt\n@@\n+more\n*** End of File\n*** End Patch'
        append_out = patch.success(patch.parse(append_text), Decimal('0.1'))
        action = patch.read(
            {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'p2', 'input': append_text},
            {'type': 'custom_tool_call_output', 'call_id': 'p2', 'output': append_out},
            None, ctx=ctx,
        )
        self.assertEqual(action.call.tool, 'write_file')
        self.assertEqual(action.call.arguments, n.WriteFileArgs(path='a.txt', content='more\n', append=True))
        self.assertEqual(action.result.detail, n.WriteFileDetail(outcome='appended', wall_time_ms=100))

        # 3. Single Update without move -> edit_file (extracts diff_hunks from FileChange item)
        edit_text = '*** Begin Patch\n*** Update File: a.txt\n@@ def f():\n-old\n+new\n*** End Patch'
        edit_out = patch.success(patch.parse(edit_text), Decimal('0.3'))
        fc_item = {
            'type': 'FileChange', 'id': 'p3', 'status': 'completed',
            'changes': {'a.txt': {'type': 'update', 'unified_diff': '@@ -2,1 +2,1 @@\n-old\n+new\n', 'move_path': None}},
        }
        action = patch.read(
            {'type': 'function_call', 'name': 'apply_patch', 'call_id': 'p3', 'arguments': json.dumps({'input': edit_text})},
            {'type': 'function_call_output', 'call_id': 'p3', 'output': edit_out},
            fc_item, ctx=ctx,
        )
        self.assertEqual(action.call.tool, 'edit_file')
        self.assertEqual(action.call.arguments, n.EditFileArgs(
            path='a.txt',
            edits=(n.TextEdit(old_string='old\n', new_string='new\n', context_hint='def f():'),),
        ))
        self.assertEqual(action.result.detail.outcome, 'updated')
        self.assertEqual(action.result.detail.diff_hunks, (
            n.DiffHunk(old_start=2, old_lines=1, new_start=2, new_lines=1, lines=('-old', '+new')),
        ))
        self.assertEqual(action.result.detail.additions, 1)
        self.assertEqual(action.result.detail.deletions, 1)

        # 4. Multi-file / move / delete -> patch_files, plus unanswered, error and interruption
        multi_text = (
            '*** Begin Patch\n*** Delete File: old.txt\n'
            '*** Update File: a.txt\n*** Move to: b.txt\n@@\n-x\n+y\n*** End Patch'
        )
        unanswered = patch.read(
            {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'p4', 'input': multi_text},
            None, None, ctx=ctx,
        )
        self.assertEqual(unanswered.call.tool, 'patch_files')
        self.assertIsNone(unanswered.result)

        interrupted = patch.read(
            {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'p5', 'input': multi_text},
            {'type': 'custom_tool_call_output', 'call_id': 'p5', 'output': 'patch rejected by user'},
            None, ctx=ctx,
        )
        self.assertEqual(interrupted.result.detail.outcome, 'raw')

        # 5. Unparseable patch -> patch_files(raw_patch=...) with error outcome
        bad = '*** Begin Patch\n*** Update File: a.txt\n*** End Patch'
        bad_action = patch.read(
            {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'p6', 'input': bad},
            {'type': 'custom_tool_call_output', 'call_id': 'p6', 'output': 'failed to parse apply_patch: empty'},
            None, ctx=ctx,
        )
        self.assertEqual(bad_action.call.tool, 'patch_files')
        self.assertEqual(bad_action.call.arguments, n.PatchFilesArgs(operations=(), raw_patch=bad))
        self.assertEqual(bad_action.result.detail.outcome, 'error')

    def test_patch_files_write_nested_and_display(self):
        """patch_files write emits JS {} nested result, FileChange display item, and exact Codex round trip."""
        ctx = self._ctx()
        raw = (
            '*** Begin Patch\n*** Environment ID: local\n*** Delete File: d.txt\n'
            '*** Update File: src.py\n*** Move to: dst.py\n@@\n-a\n+b\n*** End Patch\n'
        )
        out = patch.success(patch.parse(raw), Decimal('0.4'))
        fc_item = {
            'type': 'FileChange', 'id': 'pf1', 'status': 'completed',
            'changes': {
                'd.txt': {'type': 'delete', 'content': 'gone\n'},
                'src.py': {'type': 'update', 'unified_diff': '@@ -1 +1 @@\n-a\n+b\n', 'move_path': 'dst.py'},
            },
        }
        action = patch.read(
            {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'pf1', 'input': raw},
            {'type': 'custom_tool_call_output', 'call_id': 'pf1', 'output': out},
            fc_item, ctx=ctx,
        )
        written = patch.write(action.call, action.result, ctx=self._ctx())[0]
        self.assertEqual(written.call, {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'pf1', 'input': raw})
        self.assertEqual(written.output, out)
        self.assertEqual(written.nested, {})
        self.assertEqual(written.item['type'], 'FileChange')
        self.assertEqual(written.item['changes']['d.txt'], {'type': 'delete', 'content': 'gone\n'})
        self.assertEqual(written.item['changes']['src.py']['move_path'], 'dst.py')
        # Code Mode wrapper emits {} for apply_patch.
        exec_call, exec_out = cells.one_call(written.call, written.nested, wall_time_ms=written.wall_time_ms)
        self.assertIn('await tools.apply_patch(', exec_call['input'])
        self.assertEqual(exec_out['output'][1]['text'], '{}')

        # Unrepresentable PatchAdd without trailing LF returns None for foreign fallback.
        bad_call = n.ToolCall(call_id='pf2', arguments=n.PatchFilesArgs(
            operations=(n.PatchAdd(path='x', content='no-newline'),),
        ))
        self.assertIsNone(patch.write(bad_call, None, ctx=self._ctx()))

        # Interruption-only result emits declined FileChange and output=None.
        rej = n.ToolResult(call_id='pf1', tool='patch_files', detail=None,
                           interruption=n.Interruption(kind='rejected', by='user'))
        written_rej = patch.write(action.call, rej, ctx=self._ctx())[0]
        self.assertIsNone(written_rej.output)
        self.assertEqual(written_rej.item['status'], 'declined')

    def test_standalone_file_change_display_item(self):
        """Standalone FileChange items map to patch_files without leaking unified diff line ranges into context_hint."""
        item = {
            'type': 'FileChange',
            'id': 'fc-1',
            'status': 'completed',
            'changes': {
                'new.txt': {'type': 'add', 'content': 'hi\n'},
                'old.txt': {'type': 'delete', 'content': 'bye\n'},
                'a.py': {'type': 'update', 'unified_diff': '@@ -10,2 +10,2 @@\n keep\n-old\n+new\n', 'move_path': 'b.py'},
            },
        }
        action = patch.read(None, None, item, ctx=self._ctx())
        self.assertEqual(action.call.tool, 'patch_files')
        self.assertEqual(action.call.call_id, 'fc-1')
        self.assertEqual(action.call.arguments.operations, (
            n.PatchAdd(path='new.txt', content='hi\n'),
            n.PatchDelete(path='old.txt'),
            n.PatchUpdate(path='a.py', move_to='b.py', hunks=(
                n.PatchHunk(lines=(' keep', '-old', '+new'), context_hint=None),
            )),
        ))
        self.assertEqual(action.result.detail, n.PatchFilesDetail(outcome='applied'))

        declined = patch.read(None, None, {**item, 'id': 'fc-2', 'status': 'declined'}, ctx=self._ctx())
        self.assertIsNone(declined.result.detail)
        self.assertEqual(declined.result.interruption, n.Interruption(kind='rejected', by='user'))

        failed = patch.read(None, None, {**item, 'id': 'fc-3', 'status': 'failed', 'stderr': 'conflict'}, ctx=self._ctx())
        self.assertEqual(failed.result.detail, n.PatchFilesDetail(outcome='error'))
        self.assertEqual(failed.result.content, (n.TextPart(text='conflict'),))

    def test_relative_patch_paths_match_absolute_and_uri_file_change_keys(self):
        """Relative apply_patch paths must resolve against ctx.cwd to match absolute and file:// FileChange.changes keys."""
        edit_text = '*** Begin Patch\n*** Update File: src/a.py\n@@\n-old\n+new\n*** End Patch'
        edit_out = patch.success(patch.parse(edit_text), Decimal('0.1'))
        for key in ('/work/src/a.py', 'file:///work/src/a.py'):
            with self.subTest(key=key):
                fc_item = {
                    'type': 'FileChange', 'id': 'rel-1', 'status': 'completed',
                    'changes': {key: {'type': 'update', 'unified_diff': '@@ -4,1 +4,1 @@\n-old\n+new\n', 'move_path': None}},
                }
                action = patch.read(
                    {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'rel-1', 'input': edit_text},
                    {'type': 'custom_tool_call_output', 'call_id': 'rel-1', 'output': edit_out},
                    fc_item, ctx=self._ctx(cwd='/work'),
                )
                self.assertEqual(action.result.detail.diff_hunks, (
                    n.DiffHunk(old_start=4, old_lines=1, new_start=4, new_lines=1, lines=('-old', '+new')),
                ))
                self.assertEqual((action.result.detail.additions, action.result.detail.deletions), (1, 1))

        del_text = '*** Begin Patch\n*** Delete File: sub/old.txt\n*** End Patch'
        del_out = patch.success(patch.parse(del_text), Decimal('0.1'))
        del_item = {
            'type': 'FileChange', 'id': 'rel-2', 'status': 'completed',
            'changes': {'/work/sub/old.txt': {'type': 'delete', 'content': 'removed\n'}},
        }
        del_action = patch.read(
            {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'rel-2', 'input': del_text},
            {'type': 'custom_tool_call_output', 'call_id': 'rel-2', 'output': del_out},
            del_item, ctx=self._ctx(cwd='/work'),
        )
        written = patch.write(del_action.call, del_action.result, ctx=self._ctx(cwd='/work'))[0]
        self.assertEqual(written.item['changes']['sub/old.txt'], {'type': 'delete', 'content': 'removed\n'})

    def test_build_patch_native_never_claims_success_for_staged_outcome(self):
        """Staged file writes/edits must never emit apply_patch success text or a completed FileChange item."""
        raw = '*** Begin Patch\n*** Add File: a.txt\n+hello\n*** End Patch'
        parsed = patch.parse(raw)
        explanation = 'Staged change for review; file was not written to disk.'
        res = n.ToolResult(
            call_id='st-1',
            detail=n.WriteFileDetail(outcome='staged', staged_wording='review', wall_time_ms=100),
            content=(n.TextPart(text=explanation),),
        )
        native = patch.build_patch_native('st-1', raw, parsed, res, ctx=self._ctx(), tool='write_file')
        self.assertEqual(native.output, explanation)
        self.assertEqual(native.nested, explanation)
        self.assertIsNone(native.item)
        self.assertNotIn('Success.', native.output)
