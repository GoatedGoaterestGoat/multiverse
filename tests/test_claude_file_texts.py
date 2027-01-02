"""Claude's file, notebook and worktree results must read into their parts and build back unchanged."""
from dataclasses import replace
import unittest

from multiverse.harnesses.claude.normalize.results import Native, render_tool_error
from multiverse.harnesses.claude.normalize.tools import files, worktree

CURRENT = ' (file state is current in your context — no need to Read it back)'
AGED = ('<system-reminder>This memory is 12 days old. Memories are point-in-time observations, not live state — claims about '
        'code behavior or file:line citations may be outdated. Verify against current code before asserting as fact.'
        '</system-reminder>\n')
CUT = ('<system-reminder>[Truncated: PARTIAL view — showing lines 1-2 of 9 total (4407 tokens, cap 700). Call Read with offset=3 '
       'limit=2 for the next page, or Grep to find a specific section. Do NOT answer from this page alone if the answer may be '
       'further in the file.]</system-reminder>\n\n')
NOT_UTF8 = ('\n\n[This file is not valid UTF-8. Edit and Write will refuse it: change it with a shell command that keeps its '
            'encoding, or ask the user whether to convert it to UTF-8.]')  # up to 2.1.346
WHY = ('is not valid UTF-8: it uses a legacy encoding such as Windows-1252, Shift-JIS or GBK, it is UTF-8 with damaged or cut-off '
       'characters, or it is binary. Its undecodable bytes show above as U+FFFD')
NOT_UTF8_347 = (f'\n\n[This file {WHY}. Edit and Write will refuse it: to change it, use a shell command that keeps its encoding '
                'and other bytes, or ask the user whether to convert it to UTF-8 or repair it.]')
IMAGE = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'AAAA'}}
PDF = {'type': 'document', 'source': {'type': 'base64', 'media_type': 'application/pdf', 'data': 'AAAA'}}


def sent(native):
    """What the model is sent of a result."""
    return native.content, bool(native.is_error)


class FileTextTest(unittest.TestCase):
    def check(self, parse, render, native, call=None, **expected):
        result = parse(call or {}, native)
        self.assertIsNotNone(result, native.content)
        self.assertEqual({name: getattr(result, name) for name in expected}, expected)
        self.assertEqual(sent(render(call or {}, result)), sent(native))

    def test_a_read_gives_the_files_own_lines(self):
        """Other harnesses number lines their own way, so a number, or a note Claude put around the page, left in the text
        would be shown as part of the file."""
        for text, expected in (
                ('1\talpha\n2\t\tbeta\n3\t\n4\tgamma', {'content': 'alpha\n\tbeta\n\ngamma', 'start_line': 1, 'end_line': 4}),
                ('9\t10\tx\n10\t', {'content': '10\tx\n', 'start_line': 9, 'end_line': 10}),
                ('1:\tone\n2:two', {'content': '\tone\ntwo', 'separator': ':'}),
                (AGED + '1\ta', {'content': 'a', 'memory_days': 12}),
                (CUT + '1\ta\n2\tb', {'content': 'a\nb', 'end_line': 2}),
                ('1\ta\n2\t' + NOT_UTF8, {'content': 'a\n', 'note': (
                    'not text', {'why': 'is not valid UTF-8', 'if_image': None, 'edition': '2.1.346'})}),
                ('1\ta\n2\t' + NOT_UTF8_347, {'content': 'a\n', 'note': (
                    'not text', {'why': WHY, 'if_image': None, 'edition': None})}),
                ('<system-reminder>Warning: the file exists but the contents are empty.</system-reminder>', {'kind': 'empty'}),
                ('<system-reminder>Warning: the file exists but is shorter than the provided offset (50). The file has 4 lines.'
                 '</system-reminder>', {'kind': 'past_end', 'start_line': 50, 'total_lines': 4, 'end_line': None})):
            with self.subTest(text):
                self.check(files.parse_read, files.render_read, Native(text), **expected)
        for text in ('alpha\nbeta', '', '1\ta\n2\tb\n4\td', '1\ta\n\n[Something new.]', '<system-reminder>open\n1\ta',
                     '<system-reminder>Something new.</system-reminder>\n1\ta'):
            with self.subTest(text):
                self.assertIsNone(files.parse_read({}, Native(text)))

    def test_a_record_of_another_shape_is_passed_over(self):
        """Claude's record comes from many versions and plugins. One odd field must not stop the whole conversation from being
        read."""
        for record in ('Error', ['x'], {'file': 'x', 'structuredPatch': 3, 'filePath': ['/a.py']}):
            read = files.parse_read({}, Native('1\ta', structured=record))
            edited = files.parse_edit({'file_path': '/a.py'}, Native('The file /a.py has been updated successfully.', structured=record))
            self.assertEqual((read.content, read.total_lines, edited.hunks), ('a', None, ()))
        call = {'file_path': '/a.py', 'old_string': None, 'new_string': 3}
        self.assertEqual(files.render_edit(call, edited).structured['filePath'], '/a.py')

    def test_a_note_claude_reworded_is_read_in_both_forms_and_written_in_todays(self):
        """Stored sessions hold the old words. Read in only one form, the other would stay raw; written in the old one, a new
        session would tell the model what Claude no longer says."""
        old, new = files.parse_read({}, Native('1\ta' + NOT_UTF8)), files.parse_read({}, Native('1\ta' + NOT_UTF8_347))
        self.assertEqual(files.render_read({}, old).content, '1\ta' + NOT_UTF8)
        self.assertEqual(files.render_read({}, new).content, '1\ta' + NOT_UTF8_347)
        fields = {'why': WHY, 'if_image': None}  # what a note without its form, such as one built anew, comes back as
        built = files.ReadResult('text', 'a', 1, note=('not text', fields))
        self.assertEqual(files.render_read({}, built).content, '1\ta' + NOT_UTF8_347)

    def test_media_and_notebooks_keep_their_blocks(self):
        """A PDF's size and page count stand in a text beside its pages, and only the pages are content."""
        cell = {'type': 'text', 'text': '<cell id="c1">print(1)</cell id="c1">'}
        pages = {'type': 'text', 'text': 'PDF pages extracted: 2 page(s) from /a b.pdf (3.5KB). This PDF has 12 pages. These are '
                                         'pages 1-2. Use the pages parameter to read other pages (e.g., pages: "3-4").'}
        for blocks, expected in (
                ([IMAGE], {'kind': 'media', 'parts': (IMAGE,)}),
                ([{'type': 'text', 'text': 'PDF file read: /a b.pdf (3.5KB)'}, PDF],
                 {'kind': 'pdf', 'path': '/a b.pdf', 'size': '3.5KB', 'parts': (PDF,)}),
                ([pages, IMAGE, IMAGE], {'kind': 'pdf_pages', 'page_count': 2, 'total_pages': 12, 'parts': (IMAGE, IMAGE)}),
                ([cell, IMAGE], {'kind': 'notebook', 'parts': (cell, IMAGE)})):
            with self.subTest(expected['kind']):
                self.check(files.parse_read, files.render_read, Native(blocks), **expected)

    def test_a_change_says_whether_claude_was_told_the_file_is_current(self):
        """The model rereads a file, or not, by these notes. Adding one that Claude left out, or dropping one, changes what
        it does next."""
        stale = (' (note: the file had been modified on disk since you last read it — the edit applied cleanly, but the file '
                 'contains other changes not in your context. Read it before edits that depend on surrounding content.)')
        for parse, render, text, expected in (
                (files.parse_write, files.render_write, 'File created successfully at: /a b.py' + CURRENT,
                 {'outcome': 'created', 'path': '/a b.py', 'current': True}),
                (files.parse_write, files.render_write, 'File created successfully at: /a.py', {'current': False}),
                (files.parse_write, files.render_write, 'The file /a.py has been updated successfully. The user modified your '
                 'proposed content before accepting it.', {'outcome': 'updated', 'user_modified': True, 'current': False}),
                (files.parse_edit, files.render_edit, 'The file /a.py has been updated successfully.' + CURRENT,
                 {'outcome': 'updated', 'replaced_all': False, 'current': True}),
                (files.parse_edit, files.render_edit, 'The file /a.py has been updated. All occurrences were successfully replaced.'
                 + CURRENT, {'path': '/a.py', 'replaced_all': True}),
                (files.parse_edit, files.render_edit, 'The file /a.py has been updated successfully.' + stale,
                 {'stale_recovered': True, 'current': False}),
                (files.parse_edit, files.render_edit, 'The file /a.py has been updated successfully.  The user modified your '
                 'proposed changes before accepting them. .', {'path': '/a.py', 'user_modified': True}),
                (files.parse_edit, files.render_edit, 'Not applied: /s.json was NOT modified. The user approved this edit on its '
                 'permission card, but this path reaches a Claude Code settings file through a symbolic link, so the approval '
                 'does not apply it. Tell the user what you meant to change. Do not retry the edit or try to make the same '
                 'change another way.', {'outcome': 'staged', 'staged_wording': 'linked', 'path': '/s.json'})):
            with self.subTest(text):
                path = expected.get('path', '/a.py')
                self.check(parse, render, Native(text), {'file_path': path}, **expected)

    def test_a_note_in_new_words_is_not_read_as_part_of_the_path(self):
        """The path comes first and any note after it, so the next Claude's new note would turn every file into one that
        doesn't exist, with no raw result to show it."""
        for parse, text in ((files.parse_write, 'File created successfully at: /a.py (saved elsewhere)'),
                            (files.parse_write, 'The file /a.py has been updated successfully. Something new.'),
                            (files.parse_edit, 'The file /a.py, and one more, has been updated successfully.')):
            with self.subTest(text):
                self.assertIsNone(parse({'file_path': '/a.py'}, Native(text)))
        moved = Native('File created successfully at: /r/a.py', structured={'filePath': '/r/a.py'})
        for call in ({'file_path': 'a.py'}, {'file_path': './a.py'}, {'file_path': '/link/a.py'}):  # only the record knows
            self.assertEqual(files.parse_write(call, moved).path, '/r/a.py')

    def test_the_note_on_a_synced_copy_is_read_in_both_forms_and_written_in_todays(self):
        """Claude 2.1.358 added plugins to it. Read in one form only, the other stays raw; written in the old one, a new
        session tells the model less than Claude does."""
        note = ("Note: this file is inside the folder that holds synced copies of the user's account %s. A change or new "
                'file here is not saved to their account, so do not report it as saved, and the next sync from their account '
                'can overwrite or remove it. To save it, propose it.')
        for parse, render, start in (
                (files.parse_write, files.render_write, 'File created successfully at: /s/SKILL.md'),
                (files.parse_write, files.render_write, 'The file /s/SKILL.md has been updated successfully.'),
                (files.parse_edit, files.render_edit, 'The file /s/SKILL.md has been updated successfully.'),
                (files.parse_edit, files.render_edit, 'The file /s/SKILL.md has been updated. All occurrences were successfully '
                 'replaced.')):
            for edition, named in ((None, 'skills or plugins'), ('2.1.347', 'skills')):
                text = f'{start} {note % named}'
                with self.subTest(text):
                    result = parse({'file_path': '/s/SKILL.md'}, Native(text))
                    self.assertEqual((result.edition, result.synced_skill), (edition, ' To save it, propose it.'))
                    self.assertEqual(render({}, result).content, text)
                    self.assertEqual(render({}, replace(result, edition=None)).content, f"{start} {note % 'skills or plugins'}")

    def test_a_notebook_edit_takes_its_source_from_the_call(self):
        """The result repeats the whole new source. Kept in both places, the two could come to differ."""
        call = {'new_source': 'print("with")'}
        for text, expected in (('Updated cell c1 with print("with")', {'edit_mode': 'replace', 'cell_id': 'c1'}),
                               ('Inserted cell c2 with print("with")', {'edit_mode': 'insert', 'cell_id': 'c2'}),
                               ('Inserted a new cell with print("with")', {'edit_mode': 'insert', 'cell_id': None}),
                               ('Deleted cell c1', {'edit_mode': 'delete', 'cell_id': 'c1'})):
            with self.subTest(text):
                self.check(files.parse_notebook, files.render_notebook, Native(text), call, **expected)
        for text in ('Updated cell c1 with other', 'Deleted cell c1 (and its output)'):
            self.assertIsNone(files.parse_notebook(call, Native(text)))

    def test_the_record_claude_draws_from_holds_the_file_and_the_change(self):
        """Claude's screen shows a result only from this record. The change itself is in no text: it comes from the call, or
        from the hunks another harness stored."""
        page = {'type': 'text', 'file': {'filePath': '/a.py', 'content': 'x\ny', 'numLines': 2, 'startLine': 3, 'totalLines': 9}}
        read = files.parse_read({}, Native('3\tx\n4\ty', structured=page))
        self.assertEqual(files.render_read({'file_path': '/a.py'}, read).structured, page)
        call = {'file_path': '/a.py', 'old_string': 'x\ny', 'new_string': 'z'}
        hunk = {'oldStart': 7, 'oldLines': 2, 'newStart': 7, 'newLines': 1, 'lines': ['-x', '-y', '+z']}
        for hunks, expected in (((hunk,), [hunk]), ((), [{**hunk, 'oldStart': 1, 'newStart': 1}])):
            edited = files.ChangeResult('updated', '/a.py', current=True, hunks=hunks)
            self.assertEqual(files.render_edit(call, edited).structured, {
                'filePath': '/a.py', 'oldString': 'x\ny', 'newString': 'z', 'originalFile': None, 'structuredPatch': expected,
                'userModified': False, 'replaceAll': False})
        unread = {'filePath': '/a.py', 'contentNotInModelContext': True}
        for record, known in ((unread, True), ({'filePath': '/a.py'}, False)):
            edited = files.parse_edit(call, Native('The file /a.py has been updated successfully.', structured=record))
            self.assertIs(edited.content_not_in_context, known)
            self.assertEqual('contentNotInModelContext' in files.render_edit(call, edited).structured, known)
        written = files.render_write({'content': 'x'}, files.ChangeResult('created', '/a.py', current=True)).structured
        self.assertEqual(written, {'type': 'create', 'filePath': '/a.py', 'content': 'x', 'structuredPatch': [],
                                   'originalFile': None, 'userModified': False})


class WorktreeTextTest(unittest.TestCase):
    def test_a_worktree_result_names_the_folders_and_branch_to_recreate(self):
        """Other harnesses get `git worktree` commands built from these names, and a refusal as that command failing."""
        stay = ' The session is now working in the worktree. Use ExitWorktree to leave mid-session, or exit the session to be prompted.'
        back = ' Session is now back in “/r”.'
        refused = ('Worktree has 1 uncommitted file. Removing will discard this work permanently. Confirm with the user, then '
                   're-invoke with discard_changes: true — or use action: "keep" to preserve the worktree.')
        for parse, render, native, expected in (
                (worktree.parse_enter, worktree.render_enter, Native('Created worktree at “/r/w” on branch “worktree-w”.' + stay),
                 {'how': 'Created', 'worktree_path': '/r/w', 'branch': 'worktree-w', 'about': None}),
                (worktree.parse_enter, worktree.render_enter, Native('Resumed worktree at “/r/w” on branch “b”. It was there.' + stay),
                 {'how': 'Resumed', 'about': 'It was there.'}),
                (worktree.parse_exit, worktree.render_exit,
                 Native('Exited worktree. Your work is preserved at “/r/w” on branch “b”.' + back),
                 {'outcome': 'keep', 'worktree_path': '/r/w', 'branch': 'b', 'original_dir': '/r'}),
                (worktree.parse_exit, worktree.render_exit,
                 Native('Exited and removed worktree at “/r/w”. Discarded 2 commits and 1 uncommitted file.' + back),
                 {'outcome': 'remove', 'discarded': '2 commits and 1 uncommitted file', 'original_dir': '/r'}),
                (worktree.parse_exit, worktree.render_exit, Native(render_tool_error(refused), True, f'Error: {refused}'),
                 {'outcome': 'refused', 'discarded': '1 uncommitted file'})):
            with self.subTest(native.content):
                result = parse({}, native)
                self.assertEqual({name: getattr(result, name) for name in expected}, expected)
                self.assertEqual(sent(render({}, result)), sent(native))
        self.assertIsNone(worktree.parse_enter({}, Native('Created worktree at “/r/w” using branch “b”.' + stay)))


if __name__ == '__main__':
    unittest.main()
