"""Bidirectional Codex normalization for view_image, file tools and load_skill."""
from decimal import Decimal
import json
import unittest
from unittest.mock import patch as mock_patch

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex.normalization import cells, file_tools, media, patch, shell
from multiverse.harnesses.codex.normalization.context import Context


def _fake_read_parts(content, *, ctx):
    parts = []
    for block in content:
        kind = block.get('type')
        if kind == 'input_text':
            parts.append(n.TextPart(text=block['text']))
        elif kind == 'input_image':
            if 'file_id' in block and 'image_url' not in block:
                parts.append(n.ImagePart(file_id=block['file_id'], detail=block.get('detail')))
            else:
                mime, data = media.inline_data(block)
                parts.append(n.ImagePart(mime_type=mime, data=data, detail=block.get('detail')))
    return tuple(parts)


def _fake_write_parts(parts, *, ctx):
    blocks = []
    for part in parts:
        if isinstance(part, n.TextPart):
            blocks.append({'type': 'input_text', 'text': part.text})
        elif isinstance(part, n.ImagePart):
            if part.missing:
                blocks.append({'type': 'input_text', 'text': media.omission_text('image/png', path=part.path, missing=True)})
            elif part.data is not None and part.mime_type:
                blocks.append(media.inline_part(part.mime_type, part.data, detail=part.detail))
            elif part.file_id:
                blocks.append({'type': 'input_image', 'file_id': part.file_id})
    return blocks


class FileToolsNormalizationTest(unittest.TestCase):
    def _ctx(self, cwd='/work'):
        return Context(cwd=cwd, model='gpt-6.1-terra', provider='openai', account='acct-1')

    def test_multi_image_and_pdf_image_reads_without_pages_stay_foreign(self):
        """Multi-image reads and PDF reads with rendered images (even when pages is omitted) must stay foreign pairs."""
        img1 = n.ImagePart(mime_type='image/png', data=b'\x89PNG\x01')
        img2 = n.ImagePart(mime_type='image/png', data=b'\x89PNG\x02')
        cases = (
            (n.ReadFileArgs(path='scan.tiff'), (img1, img2)),
            (n.ReadFileArgs(path='spec.pdf'), (img1,)),
            (n.ReadFileArgs(path='spec.pdf'), (img1, img2)),
            (n.ReadFileArgs(path='shots/annotated.png'), (n.TextPart(text='Page 1'), img1)),
            (n.ReadFileArgs(path='clip.mp3'), (n.AudioPart(mime_type='audio/mpeg', data=b'ID3'),)),
        )
        for args, parts in cases:
            with self.subTest(path=args.path, count=len(parts)):
                ctx = self._ctx()
                call = n.ToolCall(call_id='mi-1', arguments=args)
                res = n.ToolResult(call_id='mi-1', detail=n.ReadFileDetail(outcome='ok'), content=parts)
                self.assertIsNone(file_tools.write(call, res, ctx=ctx))
                self.assertEqual(ctx.lost, [])

        from multiverse.harnesses.codex.normalization import target, tool_writer
        ctx = self._ctx()
        ctx.target = target.resolve(model=ctx.model, settings={})
        call = n.ToolCall(call_id='pdf', arguments=n.ReadFileArgs(path='book.pdf'))
        result = n.ToolResult(call_id='pdf', detail=n.ReadFileDetail(),
                              content=(n.TextPart(text='Two pages'), img1, img2))
        with mock_patch.object(media, 'write_parts', _fake_write_parts):
            plan = tool_writer.project([n.Entry(body=b) for b in (call, result)], ctx, [file_tools])
        self.assertEqual(plan[0][0][1]['name'], 'read_file')
        blocks = plan[1][0][1]['output']
        self.assertEqual(blocks[0]['text'], 'Two pages')
        self.assertEqual([b['image_url'] for b in blocks if b['type'] == 'input_image'],
                         [media.inline_part('image/png', i.data)['image_url'] for i in (img1, img2)])

    def test_view_image_round_trip_and_code_mode_nested(self):
        """view_image must round-trip inline images, attach path, emit JS image_url nested dict and ImageView display."""
        png = b'\x89PNG\r\n\x1a\n'
        img_block = media.inline_part('image/png', png, detail='original')
        native_call = {
            'type': 'function_call',
            'name': 'view_image',
            'call_id': 'img-1',
            'arguments': json.dumps({'path': 'shots/ui.png', 'detail': 'original', 'environment_id': 'env-1'}),
        }
        native_out = {'type': 'function_call_output', 'call_id': 'img-1', 'output': [img_block]}

        with mock_patch.object(media, 'read_parts', _fake_read_parts, create=True), \
             mock_patch.object(media, 'write_parts', _fake_write_parts, create=True):
            action = file_tools.read(native_call, native_out, None, ctx=self._ctx())
            self.assertEqual(action.call.tool, 'read_file')
            self.assertEqual(action.call.arguments, n.ReadFileArgs(
                path='shots/ui.png', image_detail='original', environment_id='env-1',
            ))
            self.assertEqual(action.result.detail, n.ReadFileDetail(outcome='ok'))
            self.assertEqual(action.result.content, (
                n.ImagePart(mime_type='image/png', data=png, path='shots/ui.png', detail='original'),
            ))

            written = file_tools.write(action.call, action.result, ctx=self._ctx())[0]
            self.assertEqual(written.call['name'], 'view_image')
            self.assertEqual(written.output, [img_block])
            self.assertEqual(written.nested, {'image_url': img_block['image_url'], 'detail': 'original'})
            self.assertEqual(written.item, {'type': 'ImageView', 'id': 'img-1', 'path': 'file:///work/shots/ui.png'})

            # Verify cells.one_call wraps view_image using image(...) helper from nested dict.
            exec_call, exec_out = cells.one_call(written.call, written.nested)
            self.assertTrue(exec_call['input'].startswith('image(await tools.view_image('))
            self.assertEqual(exec_out['output'][1], img_block)

        # Standalone ImageView display item decodes path URI.
        disp = file_tools.read(None, None, {'type': 'ImageView', 'id': 'iv-1', 'path': 'file:///work/a%20b.png'},
                               ctx=self._ctx())
        self.assertEqual(disp.call.arguments, n.ReadFileArgs(path='/work/a b.png'))
        self.assertEqual(disp.result.detail, n.ReadFileDetail(outcome='ok'))

        # Error vs interruption on view_image.
        err = file_tools.read(
            native_call,
            {'type': 'function_call_output', 'call_id': 'img-1', 'output': 'unable to locate image at `shots/ui.png`: not found'},
            None, ctx=self._ctx(),
        )
        self.assertEqual(err.result.detail.outcome, 'error')
        rej = file_tools.read(
            native_call,
            {'type': 'function_call_output', 'call_id': 'img-1', 'output': 'rejected by user'},
            None, ctx=self._ctx(),
        )
        self.assertEqual(rej.result.detail.outcome, 'raw')

    def test_read_file_text_byte_offset_and_foreign_pdf_pages(self):
        """Text reads use nl -ba, byte_offset uses tail -c, and raw PDFs or page ranges fall back to foreign pairs."""
        # Whole and ranged text reads.
        call = n.ToolCall(call_id='r1', arguments=n.ReadFileArgs(path='src/a b.py', start_line=10, end_line=11))
        res = n.ToolResult(
            call_id='r1',
            detail=n.ReadFileDetail(outcome='ok', start_line=10, end_line=11),
            content=(n.TextPart(text='first\nsecond\n'),),
        )
        written = file_tools.write(call, res, ctx=self._ctx())[0]
        self.assertEqual(json.loads(written.call['arguments'])['cmd'], "nl -ba 'src/a b.py' | sed -n 10,11p")
        parsed = shell.parse(written.output)
        self.assertEqual(parsed.exit_code, 0)
        self.assertEqual(parsed.output, '    10\tfirst\n    11\tsecond\n')
        self.assertEqual(written.nested, {'exit_code': 0, 'output': '    10\tfirst\n    11\tsecond\n'})

        # byte_offset read uses shell tail -c without line numbering.
        byte_call = n.ToolCall(call_id='r2', arguments=n.ReadFileArgs(path='big.log', byte_offset=100))
        byte_res = n.ToolResult(
            call_id='r2',
            detail=n.ReadFileDetail(outcome='ok', byte_offset=100, byte_end=105),
            content=(n.TextPart(text='chunk'),),
        )
        written_byte = file_tools.write(byte_call, byte_res, ctx=self._ctx())[0]
        self.assertEqual(json.loads(written_byte.call['arguments'])['cmd'], 'tail -c +101 big.log')
        self.assertEqual(shell.parse(written_byte.output).output, 'chunk')

        # Raw PDF emits a foreign read_file pair carrying path, size and a lost notice (with or without FilePart).
        ctx_pdf = self._ctx()
        pdf_call = n.ToolCall(call_id='r3', arguments=n.ReadFileArgs(path='spec.pdf'))
        pdf_res = n.ToolResult(
            call_id='r3',
            detail=n.ReadFileDetail(outcome='ok'),
            content=(n.FilePart(mime_type='application/pdf', data=b'%PDF', path='spec.pdf', size_bytes=4096),),
        )
        pdf_native = file_tools.write(pdf_call, pdf_res, ctx=ctx_pdf)[0]
        self.assertEqual(pdf_native.call['name'], 'read_file')
        self.assertTrue(pdf_native.direct)
        self.assertIn('spec.pdf', pdf_native.output)
        self.assertIn('4096 bytes', pdf_native.output)
        self.assertEqual(pdf_native.nested, pdf_native.output)
        self.assertEqual(ctx_pdf.lost, ['read_file raw PDF (spec.pdf)'])

        ctx_pdf_bare = self._ctx()
        pdf_bare_res = n.ToolResult(call_id='r3', detail=n.ReadFileDetail(outcome='ok', total_bytes=2048), content=())
        pdf_bare_native = file_tools.write(pdf_call, pdf_bare_res, ctx=ctx_pdf_bare)[0]
        self.assertEqual(pdf_bare_native.call['name'], 'read_file')
        self.assertTrue(pdf_bare_native.direct)
        self.assertIn('spec.pdf', pdf_bare_native.output)
        self.assertIn('2048 bytes', pdf_bare_native.output)
        self.assertEqual(ctx_pdf_bare.lost, ['read_file raw PDF (spec.pdf)'])

        # Unanswered, interrupted, and error raw PDFs also keep direct=True.
        self.assertTrue(file_tools.write(pdf_call, None, ctx=self._ctx())[0].direct)
        pdf_rej = n.ToolResult(call_id='r3', tool='read_file', detail=None,
                               interruption=n.Interruption(kind='rejected', by='user'))
        self.assertTrue(file_tools.write(pdf_call, pdf_rej, ctx=self._ctx())[0].direct)
        pdf_err = n.ToolResult(call_id='r3', detail=n.ReadFileDetail(outcome='error'),
                               content=(n.TextPart(text='missing'),))
        self.assertTrue(file_tools.write(pdf_call, pdf_err, ctx=self._ctx())[0].direct)

        # Claude page images stay foreign (return None) without mutating ctx.lost.
        ctx_pages = self._ctx()
        pages_call = n.ToolCall(call_id='r4', arguments=n.ReadFileArgs(path='spec.pdf', pages='1-2'))
        pages_res = n.ToolResult(
            call_id='r4',
            detail=n.ReadFileDetail(outcome='ok'),
            content=(n.ImagePart(mime_type='image/png', data=b'\x89PNG'),),
        )
        self.assertIsNone(file_tools.write(pages_call, pages_res, ctx=ctx_pages))
        self.assertEqual(ctx_pages.lost, [])

    def test_view_image_file_id_leaves_nested_none(self):
        """file_id-backed view_image outputs must keep native.nested=None so Code Mode keeps them direct."""
        call = n.ToolCall(call_id='fid-1', arguments=n.ReadFileArgs(path='shots/ref.png'))
        res = n.ToolResult(
            call_id='fid-1',
            detail=n.ReadFileDetail(outcome='ok'),
            content=(n.ImagePart(file_id='file_abc'),),
        )
        with mock_patch.object(media, 'write_parts', _fake_write_parts, create=True):
            native = file_tools.write(call, res, ctx=self._ctx())[0]
        self.assertEqual(native.call['name'], 'view_image')
        self.assertEqual(native.output, [{'type': 'input_image', 'file_id': 'file_abc'}])
        self.assertIsNone(native.nested)
        self.assertEqual(native.item, {'type': 'ImageView', 'id': 'fid-1', 'path': 'file:///work/shots/ref.png'})

    def test_staged_writes_and_edits_stay_foreign_without_claiming_disk_change(self):
        """Staged writes and edits never changed disk and must return None so foreign pairs keep their explanation."""
        staged_note = (n.TextPart(text='File edit was staged for review and not written to disk.'),)
        write_res = n.ToolResult(
            call_id='st-w',
            detail=n.WriteFileDetail(outcome='staged', staged_wording='review', wall_time_ms=50),
            content=staged_note,
        )
        for write_args in (
            n.WriteFileArgs(path='note.txt', content='hello\n'),
            n.WriteFileArgs(path='raw.txt', content='no-lf'),
            n.WriteFileArgs(path='log.txt', content='more\n', append=True),
        ):
            ctx = self._ctx()
            call = n.ToolCall(call_id='st-w', arguments=write_args)
            self.assertIsNone(file_tools.write(call, write_res, ctx=ctx))
            self.assertEqual(ctx.lost, [])

        raw_patch = '*** Begin Patch\n*** Update File: app.py\n@@\n-old\n+new\n*** End Patch\n'
        edit_res = n.ToolResult(
            call_id='st-e',
            detail=n.EditFileDetail(
                outcome='staged',
                staged_wording='review',
                diff_hunks=(n.DiffHunk(old_start=1, old_lines=1, new_start=1, new_lines=1, lines=('-old', '+new')),),
            ),
            content=staged_note,
        )
        for edit_call in (
            n.ToolCall(call_id='st-e', arguments=n.EditFileArgs(
                path='app.py', edits=(n.TextEdit(old_string='old\n', new_string='new\n'),),
            )),
            n.ToolCall(
                call_id='st-e',
                arguments=n.EditFileArgs(path='app.py', edits=(n.TextEdit(old_string='old\n', new_string='new\n'),)),
                native=n.OpaquePayload.from_json({'text': raw_patch}, format='codex.patch', harness='codex'),
            ),
        ):
            ctx = self._ctx()
            self.assertIsNone(file_tools.write(edit_call, edit_res, ctx=ctx))
            self.assertEqual(ctx.lost, [])

    def test_write_file_patch_vs_shell_printf_and_losses(self):
        """write_file uses apply_patch when trailing newline fits the grammar and shell printf for exact bytes otherwise."""
        # New file with trailing LF -> apply_patch Add
        ctx = self._ctx()
        w1 = n.ToolCall(
            call_id='w1',
            arguments=n.WriteFileArgs(
                path='note.txt', content='hello\n', overwrite=False,
                artifact_metadata=n.ArtifactMetadata(summary='s'),
            ),
        )
        r1 = n.ToolResult(call_id='w1', detail=n.WriteFileDetail(outcome='created', wall_time_ms=100, user_modified=True))
        n1 = file_tools.write(w1, r1, ctx=ctx)[0]
        self.assertEqual(n1.call['name'], 'apply_patch')
        self.assertEqual(n1.call['type'], 'custom_tool_call')
        self.assertEqual(n1.nested, {})
        self.assertEqual(n1.item['changes'], {'note.txt': {'type': 'add', 'content': 'hello\n'}})
        self.assertIn('write_file overwrite=False', ctx.lost)
        self.assertIn('write_file artifact_metadata', ctx.lost)
        self.assertIn('write_file user_modified', ctx.lost)

        # New file without trailing LF -> shell printf >
        w2 = n.ToolCall(call_id='w2', arguments=n.WriteFileArgs(path='raw.txt', content='no-lf'))
        r2 = n.ToolResult(call_id='w2', detail=n.WriteFileDetail(outcome='created'))
        n2 = file_tools.write(w2, r2, ctx=self._ctx())[0]
        self.assertEqual(n2.call['name'], 'exec_command')
        self.assertEqual(json.loads(n2.call['arguments'])['cmd'], "printf '%s' no-lf > raw.txt")
        self.assertEqual(n2.nested['exit_code'], 0)

        # Append with trailing LF -> apply_patch Update EOF; without trailing LF -> shell printf >>
        ctx = self._ctx()
        w3 = n.ToolCall(call_id='w3', arguments=n.WriteFileArgs(path='log.txt', content='line\n', append=True, overwrite=False))
        r3 = n.ToolResult(call_id='w3', detail=n.WriteFileDetail(outcome='appended', wall_time_ms=100))
        n3 = file_tools.write(w3, r3, ctx=ctx)[0]
        self.assertEqual(n3.call['name'], 'apply_patch')
        self.assertIn('*** End of File', n3.call['input'])
        self.assertEqual(n3.nested, {})

        w4 = n.ToolCall(call_id='w4', arguments=n.WriteFileArgs(path='log.txt', content='part', append=True, overwrite=False))
        r4 = n.ToolResult(call_id='w4', detail=n.WriteFileDetail(outcome='appended'))
        n4 = file_tools.write(w4, r4, ctx=ctx)[0]
        self.assertFalse(ctx.lost)
        self.assertEqual(n4.call['name'], 'exec_command')
        self.assertEqual(json.loads(n4.call['arguments'])['cmd'], "printf '%s' part >> log.txt")

        # CRLF content falls back to shell printf so line endings are preserved byte-for-byte.
        w5 = n.ToolCall(call_id='w5', arguments=n.WriteFileArgs(path='crlf.txt', content='a\r\nb\r\n'))
        r5 = n.ToolResult(call_id='w5', detail=n.WriteFileDetail(outcome='created'))
        n5 = file_tools.write(w5, r5, ctx=self._ctx())[0]
        self.assertEqual(n5.call['name'], 'exec_command')
        self.assertEqual(json.loads(n5.call['arguments'])['cmd'], "printf '%s' 'a\r\nb\r\n' > crlf.txt")

    def test_edit_file_diff_hunks_aligned_and_foreign_cases(self):
        """edit_file prefers diff_hunks, diffs aligned multi-line edits without them, and leaves mid-line or replace_all foreign."""
        # 1. With diff_hunks, even a mid-line or replace_all edit maps natively to apply_patch.
        e1 = n.ToolCall(
            call_id='e1',
            arguments=n.EditFileArgs(
                path='app.py',
                edits=(n.TextEdit(old_string='foo', new_string='bar'),),
                replace_all=True,
            ),
        )
        r1 = n.ToolResult(
            call_id='e1',
            detail=n.EditFileDetail(
                outcome='updated',
                diff_hunks=(n.DiffHunk(old_start=3, old_lines=1, new_start=3, new_lines=1, lines=('-x = foo', '+x = bar')),),
                wall_time_ms=200,
            ),
        )
        n1 = file_tools.write(e1, r1, ctx=self._ctx())[0]
        self.assertEqual(n1.call['name'], 'apply_patch')
        self.assertIn('-x = foo\n+x = bar', n1.call['input'])
        self.assertEqual(n1.nested, {})
        self.assertEqual(n1.item['changes']['app.py']['unified_diff'], '@@ -3 +3 @@\n-x = foo\n+x = bar\n')

        # 2. Without diff_hunks, aligned multi-line edits are diffed into apply_patch.
        e2 = n.ToolCall(
            call_id='e2',
            arguments=n.EditFileArgs(
                path='app.py',
                edits=(n.TextEdit(old_string='def f():\n    return 1', new_string='def f():\n    return 2'),),
            ),
        )
        r2 = n.ToolResult(call_id='e2', detail=n.EditFileDetail(outcome='updated'))
        n2 = file_tools.write(e2, r2, ctx=self._ctx())[0]
        self.assertEqual(n2.call['name'], 'apply_patch')
        self.assertIn(' def f():\n-    return 1\n+    return 2', n2.call['input'])

        # 3. Without diff_hunks, mid-line, unaligned newline, and replace_all return None without mutating ctx.lost.
        for bad_call in (
            n.ToolCall(call_id='e3', arguments=n.EditFileArgs(
                path='app.py', edits=(n.TextEdit(old_string='foo', new_string='bar'),),
                artifact_metadata=n.ArtifactMetadata(summary='s'),
            )),
            n.ToolCall(call_id='e4', arguments=n.EditFileArgs(
                path='app.py', edits=(n.TextEdit(old_string='a\n', new_string='a'),),
            )),
            n.ToolCall(call_id='e5', arguments=n.EditFileArgs(
                path='app.py', edits=(n.TextEdit(old_string='a\nb\n', new_string='a\nc\n'),), replace_all=True,
            )),
        ):
            ctx = self._ctx()
            self.assertIsNone(file_tools.write(bad_call, None, ctx=ctx))
            self.assertEqual(ctx.lost, [])

        # 4. Exact Codex round-trip preserves original patch formatting from call.native.
        raw = '*** Begin Patch\n*** Update File: p.py\n@@ def f():\n *** Delete File: p.py\n-one\n+two\n*** End Patch\n'
        out = patch.success(patch.parse(raw), Decimal('0.1'))
        action = patch.read(
            {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'e6', 'input': raw},
            {'type': 'custom_tool_call_output', 'call_id': 'e6', 'output': out},
            None, ctx=self._ctx(),
        )
        n6 = file_tools.write(action.call, action.result, ctx=self._ctx())[0]
        self.assertEqual(n6.call['input'], raw)
        self.assertEqual(n6.output, out)

    def test_load_skill_native_cat_and_foreign_cases(self):
        """load_skill maps to shell cat of SKILL.md only when loaded with a folder and text; other cases stay foreign."""
        ctx = self._ctx()
        call = n.ToolCall(call_id='sk1', arguments=n.LoadSkillArgs(name='deploy', args='--prod'))
        res = n.ToolResult(
            call_id='sk1',
            detail=n.LoadSkillDetail(outcome='loaded', skill_dir='/skills/deploy', allowed_tools=('Bash',), reinvoked=True),
            content=(n.TextPart(text='# Deploy skill\nRun tests first.\n'),),
        )
        written = file_tools.write(call, res, ctx=ctx)[0]
        self.assertEqual(written.call['name'], 'exec_command')
        self.assertEqual(json.loads(written.call['arguments'])['cmd'], 'cat /skills/deploy/SKILL.md')
        self.assertEqual(shell.parse(written.output).output, '# Deploy skill\nRun tests first.\n')
        self.assertEqual(written.nested, {'exit_code': 0, 'output': '# Deploy skill\nRun tests first.\n'})
        self.assertEqual(ctx.lost, ['load_skill args', 'load_skill allowed_tools', 'load_skill reinvoked'])

        # Forked, refused, missing skill_dir, missing text, and unanswered all return None without mutating ctx.lost.
        for bad_res in (
            None,
            n.ToolResult(call_id='sk1', detail=n.LoadSkillDetail(outcome='forked', skill_dir='/skills/deploy'),
                         content=(n.TextPart(text='hi'),)),
            n.ToolResult(call_id='sk1', detail=n.LoadSkillDetail(outcome='refused', skill_dir='/skills/deploy'),
                         content=(n.TextPart(text='no'),)),
            n.ToolResult(call_id='sk1', detail=n.LoadSkillDetail(outcome='loaded', skill_dir=None),
                         content=(n.TextPart(text='hi'),)),
            n.ToolResult(call_id='sk1', detail=n.LoadSkillDetail(outcome='loaded', skill_dir='/skills/deploy'),
                         content=()),
        ):
            clean_ctx = self._ctx()
            self.assertIsNone(file_tools.write(call, bad_res, ctx=clean_ctx))
            self.assertEqual(clean_ctx.lost, [])

    def test_exit_worktree_remove_with_retained_explanation_stays_foreign(self):
        """ExitWorktree(remove) with outcome=exited and a retained-worktree explanation must never claim deletion."""
        ctx = self._ctx()
        call = n.ToolCall(call_id='wt-keep', arguments=n.ExitWorktreeArgs(action='remove'))
        res = n.ToolResult(
            call_id='wt-keep',
            detail=n.ExitWorktreeDetail(
                outcome='exited', original_dir='/repo', worktree_path='/wt/feat', branch='wt/feat',
            ),
            content=(n.TextPart(text='Worktree was kept because it was created outside this session.'),),
        )
        self.assertIsNone(file_tools.write(call, res, ctx=ctx))
        self.assertEqual(ctx.lost, [])

    def test_enter_and_exit_worktree_mappings(self):
        """Creating or removing a worktree maps to git worktree shell commands; existing worktrees and keep stay foreign."""
        # Created worktree -> git worktree add <path> -b <branch>
        enter_call = n.ToolCall(call_id='wt1', arguments=n.EnterWorktreeArgs(name='feat'))
        enter_created = n.ToolResult(
            call_id='wt1',
            detail=n.EnterWorktreeDetail(outcome='entered', created=True, worktree_path='/wt/my feat', branch='wt/feat'),
        )
        n_enter = file_tools.write(enter_call, enter_created, ctx=self._ctx())[0]
        self.assertEqual(n_enter.call['name'], 'exec_command')
        self.assertEqual(json.loads(n_enter.call['arguments'])['cmd'], "git worktree add '/wt/my feat' -b wt/feat")
        self.assertEqual(n_enter.nested['exit_code'], 0)

        # Entering an existing worktree stays a foreign pair.
        enter_existing = n.ToolResult(
            call_id='wt1',
            detail=n.EnterWorktreeDetail(outcome='entered', created=False, worktree_path='/wt/old', branch='wt/old'),
        )
        self.assertIsNone(file_tools.write(enter_call, enter_existing, ctx=self._ctx()))

        # Removing without discarding -> git worktree remove + git branch -D.
        exit_rm = n.ToolCall(call_id='wt2', arguments=n.ExitWorktreeArgs(action='remove'))
        exit_ok = n.ToolResult(
            call_id='wt2',
            detail=n.ExitWorktreeDetail(outcome='exited', worktree_path='/wt/feat', branch='wt/feat'),
        )
        n_rm = file_tools.write(exit_rm, exit_ok, ctx=self._ctx())[0]
        self.assertEqual(json.loads(n_rm.call['arguments'])['cmd'],
                         'git worktree remove /wt/feat && git branch -D wt/feat')
        self.assertEqual(n_rm.nested['exit_code'], 0)

        # Removing with discarded changes adds --force and records dropped metadata in ctx.lost.
        ctx_force = self._ctx()
        exit_force_call = n.ToolCall(call_id='wt3', arguments=n.ExitWorktreeArgs(action='remove', discard_changes=True))
        exit_force_res = n.ToolResult(
            call_id='wt3',
            detail=n.ExitWorktreeDetail(
                outcome='exited', original_dir='/repo', worktree_path='/wt/feat', branch='wt/feat',
                discarded_files=2, discarded_commits=1,
            ),
        )
        n_force = file_tools.write(exit_force_call, exit_force_res, ctx=ctx_force)[0]
        self.assertEqual(json.loads(n_force.call['arguments'])['cmd'],
                         'git worktree remove --force /wt/feat && git branch -D wt/feat')
        self.assertIn('exit_worktree original_dir', ctx_force.lost)
        self.assertIn('exit_worktree discarded_files', ctx_force.lost)
        self.assertIn('exit_worktree discarded_commits', ctx_force.lost)

        # Refused removal is the same command failing with exit code 1.
        exit_refused = n.ToolResult(
            call_id='wt2',
            detail=n.ExitWorktreeDetail(outcome='refused', worktree_path='/wt/feat', branch='wt/feat'),
            content=(n.TextPart(text='dirty worktree'),),
        )
        n_refused = file_tools.write(exit_rm, exit_refused, ctx=self._ctx())[0]
        self.assertEqual(json.loads(n_refused.call['arguments'])['cmd'],
                         'git worktree remove /wt/feat && git branch -D wt/feat')
        self.assertEqual(n_refused.nested, {'exit_code': 1, 'output': 'dirty worktree'})

        # Leaving with keep stays a foreign pair without mutating ctx.lost.
        ctx_keep = self._ctx()
        exit_keep = n.ToolCall(call_id='wt4', arguments=n.ExitWorktreeArgs(action='keep'))
        self.assertIsNone(file_tools.write(exit_keep, exit_ok, ctx=ctx_keep))
        self.assertEqual(ctx_keep.lost, [])

    def test_read_file_unchanged_outcome_wording(self):
        """ReadFileDetail(outcome='unchanged') with empty content must be worded natively without line numbering."""
        # Text read -> nl -ba shell call with unnumbered unchanged notice.
        text_call = n.ToolCall(call_id='u1', arguments=n.ReadFileArgs(path='src/app.py'))
        unchanged_res = n.ToolResult(call_id='u1', detail=n.ReadFileDetail(outcome='unchanged'), content=())
        n_text = file_tools.write(text_call, unchanged_res, ctx=self._ctx())[0]
        self.assertEqual(json.loads(n_text.call['arguments'])['cmd'], 'nl -ba src/app.py')
        parsed = shell.parse(n_text.output)
        self.assertEqual(parsed.exit_code, 0)
        self.assertEqual(parsed.output, 'File src/app.py is unchanged since it was last read.')
        self.assertEqual(n_text.nested, {'exit_code': 0, 'output': 'File src/app.py is unchanged since it was last read.'})

        # Image read -> view_image with unchanged notice and ImageView display item.
        img_call = n.ToolCall(call_id='u2', arguments=n.ReadFileArgs(path='shots/ui.png'))
        img_res = n.ToolResult(call_id='u2', detail=n.ReadFileDetail(outcome='unchanged'), content=())
        n_img = file_tools.write(img_call, img_res, ctx=self._ctx())[0]
        self.assertEqual(n_img.call['name'], 'view_image')
        self.assertEqual(n_img.output, 'File shots/ui.png is unchanged since it was last read.')
        self.assertEqual(n_img.nested, n_img.output)
        self.assertEqual(n_img.item, {'type': 'ImageView', 'id': 'u2', 'path': 'file:///work/shots/ui.png'})

        # Raw PDF -> foreign read_file pair with unchanged notice, direct=True and lost entry.
        ctx_pdf = self._ctx()
        pdf_call = n.ToolCall(call_id='u3', arguments=n.ReadFileArgs(path='docs/spec.pdf'))
        pdf_res = n.ToolResult(call_id='u3', detail=n.ReadFileDetail(outcome='unchanged'), content=())
        n_pdf = file_tools.write(pdf_call, pdf_res, ctx=ctx_pdf)[0]
        self.assertEqual(n_pdf.call['name'], 'read_file')
        self.assertTrue(n_pdf.direct)
        self.assertEqual(n_pdf.output, 'File docs/spec.pdf is unchanged since it was last read.')
        self.assertEqual(ctx_pdf.lost, ['read_file raw PDF (docs/spec.pdf)'])
