"""Claude's shell, file and web calls as normalized ones, and those of other harnesses as Claude's own."""
import base64
from dataclasses import replace
import json
import unittest

from multiverse import normalized_transcript as nt
from multiverse.harnesses.claude.normalize import registry
from multiverse.harnesses.claude.normalize.context import Context, Task
from multiverse.harnesses.claude.normalize.results import MISSING, Native
from multiverse.harnesses.claude.normalize.tools import clock, files, shell, task_control
from test_claude_tool_conversion import read, text, write

EMPTY = Native('(Bash completed with no output)', False)
CURRENT = ' (file state is current in your context — no need to Read it back)'
IMAGE = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'iVBORw0K'}}
# A real picture: one that can't be opened is left out, where Pillow is there to try.
PIXEL = ('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==')
PDF = {'type': 'document', 'source': {'type': 'base64', 'media_type': 'application/pdf', 'data': 'JVBERi0x'}}
MOVED = ('Command did not complete within its 5s timeout and was moved to the background (ID: b1a2c3d4e). Output is being written '
         'to: /tmp/b1a2c3d4e.output. You will be notified when it completes. It is running now: do not start a second copy while it '
         'runs. To check interim output, use Read on that file path.')


def facts(detail):
    """What a detail says, without its empty fields."""
    return {name: value for name, value in nt.to_data(detail).items() if value is not None and name != 'tool_name'}


class ReadingTest(unittest.TestCase):
    def check(self, name, given, native, ctx=None, rows=(), **expected):
        """Reads a call, compares its detail with `expected`, and wants back exactly what Claude stored."""
        call, result = read(name, given, native, rows, ctx=ctx)
        self.assertEqual(facts(result.detail), expected)
        step, = registry.write(call, result, ctx or Context())
        self.assertEqual((step.name, json.dumps(step.input)), (name, json.dumps(given)))
        self.assertEqual((step.result.content, step.result.is_error, step.result.structured),
                         (native.content, native.is_error, native.structured))
        return call, result, step

    def check_plain(self, *args, **expected):
        """The same, for a text that the normalized fields alone must give back: nothing of it may hide in Claude's payload."""
        call, result, step = self.check(*args, **expected)
        bare, = registry.write(replace(call, native=None), replace(result, native=None), Context())
        self.assertEqual(bare.result.content, step.result.content)
        return call, result, step

    def test_a_commands_fate_is_in_fields_and_its_output_alone_in_the_content(self):
        """Another harness words a timeout, a kill or a move to the background its own way. Left in the output, Claude's words
        would look like something the command printed."""
        note = ("[This command modified 1 file you've previously read: a.py. Call Read before editing.]")
        saved = ('<persisted-output>\nOutput too large (106.3KB). Full output saved to: /p/b1.txt\n\nPreview (first 2KB):\n1\n2\n...\n'
                 '</persisted-output>')
        for content, error, output, expected in (
                (f'a\nShell cwd was reset to /repo\n{note}', False, ('a',), {'state': 'completed', 'cwd_reset_to': '/repo'}),
                ('Exit code 3\nno', True, ('no',), {'state': 'completed', 'exit_code': 3}),
                ('Exit code 143\nCommand timed out after 2m 0s\na', True, ('a',),
                 {'state': 'timed_out', 'exit_code': 143, 'wall_time_ms': 120000}),
                ('Exit code 137\n[Request interrupted by user for tool use]\na', True, ('a',), {'state': 'killed', 'exit_code': 137}),
                (f'a\n{MOVED}', False, ('a',), {'state': 'running', 'task_id': 'b1a2c3d4e', 'wall_time_ms': 5000,
                                                'output_file_path': '/tmp/b1a2c3d4e.output'}),
                (saved + '\nwarning', False, ('1\n2', 'warning'),
                 {'state': 'completed', 'output_file_path': '/p/b1.txt', 'truncated': True, 'original_size_bytes': 108851})):
            with self.subTest(content):
                _, result, _ = self.check('Bash', {'command': 'x'}, Native(content, error), **expected)
                self.assertEqual(result.content, text(*output))
        self.assertEqual(read('PowerShell', {'command': 'x', 'dangerouslyDisableSandbox': True}, Native('a', False))[0].arguments,
                         nt.ShellArgs(command='x', shell='powershell', sandbox_mode='require_escalated'))

    def test_a_command_is_known_to_have_worked_only_from_claudes_record(self):
        """Claude shows the model no code for a `grep` that found nothing. Read as 0, another harness would be told it was."""
        record = shell.render({}, shell.ShellResult()).structured
        for extra, expected in (({}, {'state': 'completed', 'exit_code': 0}),
                                ({'returnCodeInterpretation': 'No matches found'}, {'state': 'completed'})):
            self.check('Bash', {'command': 'grep x y'}, Native(EMPTY.content, False, {**record, **extra}), **expected)

    def test_the_old_search_tools_become_the_command_they_stood_for(self):
        """No harness has them any more, so the command is all that tells the next model what was searched."""
        for name, given, command in (
                ('Grep', {'pattern': "it's"}, """rg -l -e 'it'"'"'s'"""),
                ('Grep', {'pattern': 'a', 'path': '/r s', 'output_mode': 'content', '-i': True, '-C': 2, 'glob': '*.py', 'head_limit': 5},
                 "rg -n -i -C 2 -g '*.py' -e a '/r s' | head -n 5"),
                ('Grep', {'pattern': 'a', 'output_mode': 'count', 'offset': 3}, 'rg -c -e a | tail -n +4'),
                ('Grep', {'pattern': 'a', 'output_mode': 'content', '-n': False}, 'rg -e a'),
                ('Glob', {'pattern': '**/*.py'}, "rg --files -g '**/*.py'"),
                ('Glob', {'pattern': '*.py', 'path': '/r'}, "rg --files -g '*.py' /r")):
            with self.subTest(given):
                call, result, _ = self.check(name, given, Native('a.py\nb.py'), state='completed')
                self.assertEqual((call.arguments.command, result.content), (command, text('a.py\nb.py')))

    def test_only_the_bare_command_is_a_wait_or_a_look_at_the_clock(self):
        """Read too widely, another harness would be shown a wait where the model ran a command that did more."""
        stopped = registry.results.render_interruption(shell.STOPPED, 'Bash')
        before = registry.results.render_interruption(registry.results.Interruption('rejected', 'user', started=False), 'Bash')
        clock_shown = Native('2026-12-12 08:30:00 UTC', False)
        for given, native, args in (
                ({'command': 'sleep 20', 'description': 'Wait'}, EMPTY, nt.PauseArgs(duration_ms=20000)),
                ({'command': 'sleep 1.5'}, EMPTY, nt.PauseArgs(duration_ms=1500)),
                ({'command': 'sleep 20'}, Native('Shell cwd was reset to /r', False), nt.PauseArgs(duration_ms=20000)),
                ({'command': 'sleep 20'}, stopped, nt.PauseArgs(duration_ms=20000)),
                ({'command': 'sleep 20'}, Native(shell.ABORTED, True), nt.PauseArgs(duration_ms=20000)),
                ({'command': clock.TIME_COMMAND}, clock_shown, nt.CurrentTimeArgs()),
                ({'command': 'sleep 20; ls'}, EMPTY, None), ({'command': 'sleep 1m'}, EMPTY, None),
                ({'command': 'sleep 020'}, EMPTY, None), ({'command': 'sleep 20'}, before, None),
                ({'command': 'sleep 20'}, Native(MOVED, False), None), ({'command': 'sleep 20'}, Native('Exit code 1\nno', True), None),
                ({'command': 'sleep 20'}, Native('Exit code 143\nCommand timed out after 2s', True), None),
                ({'command': clock.TIME_COMMAND}, Native('date: no such format', False), None),
                ({'command': "date -u '+%Y'"}, Native('2026', False), None)):
            with self.subTest(given, text=native.content):
                call, result = read('Bash', given, native)
                self.assertEqual(call.arguments, args or nt.ShellArgs(command=given['command']))
                step, = registry.write(call, result, Context())
                self.assertEqual((step.input, step.result.content, step.result.is_error), (given, native.content, native.is_error))
        for native, expected in ((stopped, {'outcome': 'interrupted'}), (Native(shell.ABORTED, True), {'outcome': 'interrupted'}),
                                 (EMPTY, {'outcome': 'completed', 'duration_ms': 20000})):
            self.assertEqual(facts(read('Bash', {'command': 'sleep 20'}, native)[1].detail), expected)
        self.assertEqual(facts(read('Bash', {'command': clock.TIME_COMMAND}, clock_shown)[1].detail),
                         {'outcome': 'ok', 'time': '2026-12-12 08:30:00 UTC'})

    def test_a_stopped_task_is_an_agent_or_a_command(self):
        """One tool of Claude's stops both. Other harnesses have one tool for each, and the wrong one names nothing they know."""
        def stopped(task_id, kind):
            return Native(json.dumps({'message': f'Successfully stopped task: {task_id} (ls)', 'task_id': task_id, 'task_type': kind,
                                      'command': 'ls'}, separators=(',', ':')))
        for task_id, kind, known, tool in (
                ('b1a2c3d4e', 'local_bash', None, 'task_control'), ('a1a2c3d4e', 'local_agent', None, 'stop_agent'),
                ('b1a2c3d4e', 'local_agent', None, 'stop_agent'), ('a1a2c3d4e', 'local_bash', None, 'task_control'),
                ('m1', None, 'agent', 'stop_agent'), ('a1a2c3d4e', None, 'shell', 'task_control')):
            with self.subTest(task_id, kind=kind, known=known):
                given, ctx = {'task_id': task_id}, Context(tasks={} if known is None else {task_id: Task('c0', known, 'ls')})
                args = registry.ARGS['TaskStop'](given, ctx)
                if kind is not None:
                    record = task_control.parse_stop(given, stopped(task_id, kind))
                    args = registry.SETTLE['TaskStop'](given, record, ctx) or args
                self.assertEqual(args.tool_name, tool)
        self.check('TaskStop', {'task_id': 'b1a2c3d4e'}, stopped('b1a2c3d4e', 'local_bash'), outcome='ok', state='killed')
        error = '<tool_use_error>Task b1 is not running (status: completed)</tool_use_error>'
        self.check('TaskStop', {'task_id': 'b1'}, Native(error, True, 'Error: Task b1 is not running (status: completed)'),
                   outcome='not_running', state='completed')

    def test_a_file_comes_without_claudes_numbers_and_with_its_place(self):
        """Another harness numbers lines its own way, and goes on reading from the last line it was shown."""
        for given, content, parts, expected in (
                ({'file_path': '/a', 'offset': 3, 'limit': 2}, '3\ta\n4\t', ('a\n',), {'outcome': 'ok', 'start_line': 3, 'end_line': 4}),
                ({'file_path': '/a'}, '<system-reminder>Warning: the file exists but the contents are empty.</system-reminder>', (),
                 {'outcome': 'ok', 'empty': True}),
                ({'file_path': '/a', 'offset': 4}, '<system-reminder>Warning: the file exists but is shorter than the provided offset '
                 '(4). The file has 4 lines.</system-reminder>', (), {'outcome': 'ok', 'start_line': 4, 'total_lines': 4}),
                ({'file_path': '/a'}, 'File unchanged since last read. The content from the earlier Read tool_result in this conversation '
                 'is still current — refer to that instead of re-reading.', (), {'outcome': 'unchanged'}),
                ({'file_path': '/a.ipynb'}, [{'type': 'text', 'text': '<cell id="c1">x</cell id="c1">'}],
                 ('<cell id="c1">x</cell id="c1">',), {'outcome': 'ok'})):
            with self.subTest(content):
                call, result, _ = self.check('Read', given, Native(content), **expected)
                self.assertEqual(result.content, text(*parts))
                self.assertIsNone(call.native)
                self.assertFalse({'fields'} & (result.native.to_json() if result.native else {}).keys())
        self.check('Read', {'file_path': '/a'}, Native('Wasted call — file unchanged since your last Read. Refer to that earlier '
                                                       'tool_result instead.'), outcome='unchanged')
        self.assertEqual(call.arguments, nt.ReadFileArgs(path='/a.ipynb'))
        self.assertEqual(read('Read', {'file_path': '/a', 'limit': 5}, Native('1\ta'))[0].arguments.end_line, 5)

    def test_a_page_that_claude_cut_is_known_from_the_notice_after_it(self):
        """The result itself doesn't say so on 2.1.346, and another harness would take the page for the whole file."""
        banner = ('[Truncated: PARTIAL view — /a: showing lines 1-1 of 9 total (4407 tokens, cap 700). Call Read with offset=2 limit=1 for '
                  'the next page, or Grep to find a specific section. Do NOT answer from this page alone if the answer may be further in '
                  'the file.]')
        row = {'attachment': {'type': 'read_truncation_notice', 'banner': banner}}
        self.check('Read', {'file_path': '/a'}, Native('1\ta'), rows=(row,), outcome='ok', start_line=1, end_line=1, total_lines=9,
                   truncated=True)

    def test_the_pages_of_an_old_pdf_are_joined_from_the_row_after_it(self):
        """The row has nothing that names the call, so a read without it looks whole and has lost the pages."""
        said = ('PDF pages extracted: 2 page(s) from /a.pdf (3.5KB)')
        row = {'isMeta': True, 'message': {'content': [IMAGE, IMAGE]}}
        ctx, native = Context(), Native(said)
        call = registry.read_call({'type': 'tool_use', 'id': 't', 'name': 'Read', 'input': {'file_path': '/a.pdf'}}, {}, ctx)
        self.assertEqual(registry.read_result(call, native, (), ctx)[1].content, text(said))
        for _ in range(2):  # the reader asks again for each row that arrives
            call, result = registry.read_result(call, native, (row,), ctx)
        self.assertEqual([part.kind for part in result.content], ['text', 'image', 'image'])
        step, = registry.write(call, result, ctx)
        self.assertEqual((step.result.content, step.rows), (said, (([IMAGE, IMAGE], {'isMeta': True}),)))
        self.check('Read', {'file_path': '/a.pdf'}, Native([{'type': 'text', 'text': 'PDF file read: /a.pdf (6 bytes)'}, PDF]),
                   outcome='ok', total_bytes=6)

    def test_an_edit_that_replaced_nothing_wrote_a_file(self):
        """Another harness refuses an edit with nothing to find."""
        given = {'replace_all': False, 'file_path': '/a', 'old_string': '', 'new_string': 'x'}
        call, *_ = self.check('Edit', given, Native('The file /a has been updated successfully.' + CURRENT), outcome='created')
        self.assertEqual(call.arguments, nt.WriteFileArgs(path='/a', content='x'))
        self.assertEqual(read('Edit', given, Native('No.', True))[0].tool, 'edit_file')

    def test_a_whole_file_is_not_kept_a_second_time(self):
        """Claude's record of a change holds the file before it, and of a read the file again. Kept, they would double a
        transcript, and nothing would look wrong."""
        big = 'x' * 5000
        hunk = {'oldStart': 2, 'oldLines': 1, 'newStart': 2, 'newLines': 1, 'lines': ['-a', '+b']}
        for name, given, record_of, rendered in (
                ('Edit', {'replace_all': False, 'file_path': '/a', 'old_string': 'a', 'new_string': 'b'}, {'originalFile': big},
                 files.render_edit({'old_string': 'a', 'new_string': 'b'}, files.ChangeResult(
                     'updated', '/a', current=True, content_not_in_context=False, hunks=(hunk,)))),
                ('Write', {'file_path': '/a', 'content': 'b'}, {'originalFile': big}, files.render_write(
                    {'content': 'b'}, files.ChangeResult('updated', '/a', current=True))),
                ('Read', {'file_path': '/a'}, {}, files.render_read({'file_path': '/a'}, files.ReadResult('text', big, 1, 1)))):
            with self.subTest(name):
                stored = Native(rendered.content, None, {**rendered.structured, **record_of})
                _, result = read(name, given, stored)
                self.assertIsNone(result.native)
        other_order = {'type': 'image', 'source': dict(reversed(IMAGE['source'].items()))}
        for name, given in (('Read', {'file_path': '/a.png'}), ('Bash', {'command': 'x'})):
            kept = read(name, given, Native([other_order]))[1].native
            self.assertNotIn(IMAGE['source']['data'], json.dumps(kept and kept.to_json()))
        edited = files.render_edit({}, files.ChangeResult('updated', '/a', current=True, hunks=(hunk,)))
        _, result = read('Edit', {'replace_all': False, 'file_path': '/a', 'old_string': 'a', 'new_string': 'b'}, edited)
        self.assertEqual(result.detail.diff_hunks, (
            nt.DiffHunk(old_start=2, old_lines=1, new_start=2, new_lines=1, lines=('-a', '+b')),))

    def test_web_results_give_their_facts_and_keep_claudes_notes_in_the_text(self):
        """Where a page goes on is in such a note alone, so a fetch without it looks like the whole page."""
        hits = 'Links: [{"title":"A","url":"https://a.example"}]'
        cite = '\nREMINDER: You MUST include the sources above in your response to the user using markdown hyperlinks.'
        found = Native(f'Web search results for query: "x"\n\nFirst.\n\n{hits}\n\nDone.\n\n{cite}')
        _, result, _ = self.check('WebSearch', {'query': 'x'}, found, outcome='ok', sources=[{'url': 'https://a.example', 'title': 'A'}])
        self.assertEqual(result.content, text('First.', 'Done.'))
        page = ("Fetched https://a.example/ (HTTP 200 OK, text/html, 9 characters).\n<fetched-web-content>\npage\n</fetched-web-content>"
                "\n\n[WebFetch note: the answer above covers characters 0 to 4 of this page's 9 characters. Next offset: 4.]")
        _, result, _ = self.check('WebFetch', {'url': 'https://a.example', 'prompt': 'All'}, Native(page), outcome='ok',
                                  status_code=200, status_text='OK', content_mode='raw')
        self.assertEqual(result.content, text(page))
        over = "Nothing left to read from offset 9: this page's text is 9 characters long."
        self.check_plain('WebFetch', {'url': 'https://a.example', 'prompt': ''}, Native(over), outcome='ok')

    def test_a_worktree_says_whether_it_was_made(self):
        """Another harness makes one with `git worktree add`, which fails for one that was there."""
        stay = ' The session is now working in the worktree. Use ExitWorktree to leave mid-session, or exit the session to be prompted.'
        for how, created in (('Created', True), ('Resumed', False)):
            native = Native(f'{how} worktree at “/r/w” on branch “b”.{stay}')
            check = self.check_plain if created else self.check  # why it is there is only for Claude
            check('EnterWorktree', {'name': 'w'}, native, outcome='entered', created=created, worktree_path='/r/w', branch='b')
        refused = ('Worktree has 1 uncommitted file. Removing will discard this work permanently. Confirm with the user, then '
                   're-invoke with discard_changes: true — or use action: "keep" to preserve the worktree.')
        back, where = ' Session is now back in “/r”.', {'original_dir': '/r', 'worktree_path': '/r/w'}
        for action, native, expected in (
                ('remove', Native(f'Exited and removed worktree at “/r/w”. Discarded 1 commit and 2 uncommitted files.{back}'),
                 {'outcome': 'exited', 'discarded_files': 2, 'discarded_commits': 1, **where}),
                ('remove', Native(f'Exited and removed worktree at “/r/w”.{back}'),
                 {'outcome': 'exited', 'discarded_files': 0, 'discarded_commits': 0, **where}),
                ('remove', Native('Exited worktree but did not remove it, since the directory to go back to has changed. It is kept at '
                                  f'“/r/w” on branch “b”.{back}'),
                 {'outcome': 'refused', 'branch': 'b', 'discarded_files': 0, 'discarded_commits': 0, **where}),
                ('keep', Native(f'Exited worktree. Your work is preserved at “/r/w” on branch “b”.{back}'),
                 {'outcome': 'exited', 'branch': 'b', **where}),
                ('remove', Native(f'<tool_use_error>{refused}</tool_use_error>', True, f'Error: {refused}'),
                 {'outcome': 'refused'})):  # nothing was discarded: a count would make it a forced removal elsewhere
            with self.subTest(native.content):
                self.check_plain('ExitWorktree', {'action': action}, native, **expected)

        text = f'Exited and removed worktree at “/r/w”. Discarded 1 uncommitted file.{back}'
        record = {'action': 'remove', 'originalCwd': '/r', 'worktreePath': '/r/w', 'worktreeBranch': 'b', 'removed': True,
                  'discardedFiles': 1, 'discardedCommits': 0, 'restoredCwd': '/r', 'originalCwdMissing': False, 'message': text}
        removal = {'outcome': 'exited', 'discarded_files': 1, 'discarded_commits': 0, **where}
        kept = text.replace(' Session', ' Branch “b” was not deleted: git failed, or Claude Code refused the delete as unsafe. Its '
                            'commits remain. Tell the user rather than deleting it yourself: after a refusal, deleting it with git '
                            'could write outside the repository. Session')
        hooked = {name: value for name, value in record.items() if name != 'worktreeBranch'}
        older = {name: value for name, value in record.items() if name != 'removed'}
        for label, native, branch in (  # only a 2.1.358 record that says nothing of a kept branch names it
                ('deleted', Native(text, None, record), 'b'),
                ('kept, said in the text', Native(kept, None, {**record, 'message': kept}), None),
                ('a note', Native(text, None, {**record, 'removalNote': 'why'}), None),
                ('made by a hook', Native(text, None, hooked), None),
                ('no branch name', Native(text, None, {**record, 'worktreeBranch': ''}), None),
                ('before 2.1.358', Native(text, None, older), None),
                # Claude doesn't say that a branch went. Read an unknown sentence as one, and a kept branch would be deleted.
                ('an unknown sentence at the end', Native(f'{text} Its branch stays.', None, record), None),
                ('an unknown sentence after the discarded',
                 Native(text.replace('file.', 'file. Its branch stays.'), None, record), None)):
            with self.subTest(label):
                named = {'branch': branch} if branch else {}
                self.check('ExitWorktree', {'action': 'remove'}, native, **named, **removal)
        step, _ = WritingTest.one(None, nt.ExitWorktreeArgs(action='remove'), nt.ExitWorktreeDetail(
            outcome='exited', worktree_path='/r/w', original_dir='/r', branch='b', discarded_files=1, discarded_commits=0))
        self.assertEqual((step.result.content, step.result.structured), (text, record))

        ctx, gone = Context(), Native(f'Exited and removed worktree at “/r/w”.{back}')
        for path, branch in (('/r/old', 'old'), ('/r/w', 'b')):
            read('EnterWorktree', {'name': 'w'}, Native(f'Created worktree at “{path}” on branch “{branch}”.{stay}'), ctx=ctx,
                 id=f'enter {branch}')
        ctx.tasks['b1'] = Task('c0', 'shell', 'make')  # started since
        for native, expected in (  # Claude names neither when it refuses. It may keep a branch, so it isn't named as removed
                (Native(f'<tool_use_error>{refused}</tool_use_error>', True, f'Error: {refused}'),
                 {'outcome': 'refused', 'worktree_path': '/r/w', 'branch': 'b'}),
                (gone, {'outcome': 'exited', 'discarded_files': 0, 'discarded_commits': 0, **where})):
            with self.subTest('after entering', text=native.content):
                self.check('ExitWorktree', {'action': 'remove'}, native, ctx=ctx, **expected)


class WritingTest(unittest.TestCase):
    def one(self, *args, **fields):
        (step,), lost = write(*args, **fields)
        return step, lost

    def test_a_command_from_another_harness_reads_like_claudes_own(self):
        """The next model acts on these words: it waits for a task, tries again, or reads a saved file."""
        for args, detail, output, given, content, error in (
                ({'cwd': '/a b'}, {'state': 'completed', 'exit_code': 0}, ('ok',), "cd '/a b' && x", 'ok', False),
                ({}, {'state': 'completed', 'exit_code': 2}, (), 'x', 'Exit code 2', True),
                ({}, {'state': 'error', 'exit_code': 2}, ('no',), 'x', 'Exit code 2\nno', True),
                ({}, {'state': 'timed_out', 'exit_code': 124, 'wall_time_ms': 10001.5}, ('a',), 'x',
                 'Exit code 143\nCommand timed out after 10s\na', True),
                ({'timeout_ms': 90000}, {'state': 'timed_out'}, (), 'x', 'Exit code 143\nCommand timed out after 1m 30s', True),
                ({}, {'state': 'timed_out'}, (), 'x', 'Exit code 143\nCommand timed out', True),
                ({}, {'state': 'killed'}, ('a',), 'x', 'Exit code 137\na\n\n[killed]', True),
                ({'wait_ms_before_async': 10000}, {'state': 'running', 'task_id': '7', 'wall_time_ms': 10001.2}, ('a',), 'x',
                 'a\nCommand was moved to the background (ID: 7) after running for 10s.', False),
                ({'background': True}, {'state': 'running', 'task_id': '7'}, (), 'x', 'Command running in background with ID: 7.', False),
                ({'timeout_ms': 5000}, {'state': 'running', 'task_id': 'b1a2c3d4e', 'wall_time_ms': 5000,
                                        'output_file_path': '/tmp/b1a2c3d4e.output'}, ('a',), 'x', f'a\n{MOVED}', False),
                ({}, {'state': 'completed', 'truncated': True, 'output_file_path': '/o', 'original_size_bytes': 9000}, ('12345',), 'x',
                 '<persisted-output>\nOutput too large (8.8KB). Full output saved to: /o\n\nPreview (first 5 bytes):\n12345\n...\n'
                 '</persisted-output>', False)):
            with self.subTest(content):
                step, _ = self.one(nt.ShellArgs(command='x', **args), nt.ShellDetail(**detail), content=text(*output))
                self.assertEqual((step.name, step.input['command'], step.result.content, step.result.is_error),
                                 ('Bash', given, content, error))

    def test_a_failed_command_keeps_all_the_output_it_has(self):
        """Claude has a block for saved output, but none inside a failure. The path is lost, and the output must not be."""
        step, lost = self.one(nt.ShellArgs(command='x'), nt.ShellDetail(
            state='completed', exit_code=1, truncated=True, output_file_path='/o', original_size_bytes=9000), content=text('most of it'))
        self.assertEqual((step.result.content, lost), ('Exit code 1\nmost of it', ('shell: output_file_path is left out',)))
        picture = nt.ImagePart(mime_type='image/png', data=base64.b64decode(PIXEL))
        step, lost = self.one(nt.ShellArgs(command='x'), nt.ShellDetail(state='completed'), content=(*text('a'), picture, picture))
        self.assertEqual(([block['type'] for block in step.result.content], len(lost)), (['image', 'text'], 1))

    def test_a_time_limit_is_in_claudes_words(self):
        """Read back, a limit in other words is no timeout, and the command looks as if it had failed by itself."""
        for limit, words in ((500, '500ms'), (59999, '59s'), (60000, '1m 0s'), (3_600_000, '1h 0m 0s'), (7_325_400, '2h 2m 5s'),
                             (90_000_000, '1d 1h 0m')):
            step, _ = self.one(nt.ShellArgs(command='x', timeout_ms=limit), nt.ShellDetail(state='timed_out'))
            self.assertEqual(step.result.content, f'Exit code 143\nCommand timed out after {words}')
            self.assertEqual(read('Bash', {'command': 'x'}, step.result)[1].detail.state, 'timed_out')

    def test_a_task_is_known_from_the_command_that_started_it(self):
        """The call that stops it names only an ID, and Claude's result names the command."""
        ctx = Context(harness='codex', at=0)
        step, _ = self.one(nt.ShellArgs(command='make', shell='pwsh', daemon=True), nt.ShellDetail(state='running', task_id='7'), ctx=ctx)
        self.assertEqual((step.name, step.input), ('PowerShell', {'command': 'make', 'run_in_background': True}))
        step, _ = self.one(nt.TaskControlArgs(action='kill', task_id='7'), nt.TaskControlDetail(outcome='ok'), ctx=ctx)
        self.assertEqual(json.loads(step.result.content)['command'], 'make')

    def test_what_claude_has_no_place_for_is_named(self):
        """Nothing else tells the person that the new session differs from the old one."""
        ok, hunk = nt.TextEdit(old_string='a', new_string='b', context_hint='f()'), nt.PatchHunk(lines=('-a',), at_eof=True)
        for args, detail, given, lost in (
                (nt.ShellArgs(command='x', tty=True, login=False, sandbox_mode='require_escalated', prefix_rule=('git',)),
                 nt.ShellDetail(state='completed', chunk_id='c', wall_time_ms=3), {'command': 'x', 'dangerouslyDisableSandbox': True},
                 {'shell: tty', 'shell: login', 'shell: prefix_rule', 'shell: chunk_id', 'shell: wall_time_ms'}),
                (nt.ShellArgs(command='x', tty=False, daemon=False, sandbox_mode='use_default'), nt.ShellDetail(state='completed'),
                 {'command': 'x'}, set()),
                (nt.ShellArgs(command='x', daemon=True), nt.ShellDetail(state='running', task_id='7'),
                 {'command': 'x', 'run_in_background': True}, {'shell: daemon'}),
                (nt.ShellArgs(command='x', shell='/bin/fish', sandbox_mode='other'), nt.ShellDetail(state='completed'), {'command': 'x'},
                 {'shell: shell', 'shell: sandbox_mode'}),
                (nt.PauseArgs(duration_ms=9000), nt.PauseDetail(outcome='interrupted', duration_ms=7), {'command': 'sleep 9'},
                 {'pause: duration_ms'}),
                (nt.TaskControlArgs(action='kill', task_id='b1', wait_ms=3), nt.TaskControlDetail(outcome='not_running'), {'task_id': 'b1'},
                 {'task_control: wait_ms'}),
                (nt.ReadFileArgs(path='/a', image_detail='high'), nt.ReadFileDetail(empty=True), {'file_path': '/a'},
                 {'read_file: image_detail'}),
                (nt.ReadFileArgs(path='/a'), nt.ReadFileDetail(start_line=1, end_line=1, truncated=True), {'file_path': '/a'},
                 {'read_file: truncated'}),
                (nt.WriteFileArgs(path='/a', content='x', overwrite=False), nt.WriteFileDetail(outcome='created'),
                 {'file_path': '/a', 'content': 'x'}, {'write_file: overwrite'}),
                (nt.WriteFileArgs(path='/a', content='x', overwrite=True), nt.WriteFileDetail(outcome='updated'),
                 {'file_path': '/a', 'content': 'x'}, set()),
                (nt.WriteFileArgs(path='/a', content='x', overwrite=False, append=True, environment_id='e'),
                 nt.WriteFileDetail(outcome='appended', wall_time_ms=1), {'command': "printf '%s' x >> /a"},
                 {'write_file: environment_id', 'write_file: wall_time_ms'}),
                (nt.EditFileArgs(path='/a', edits=(ok,)), nt.EditFileDetail(outcome='updated', replacement_count=1),
                 {'replace_all': False, 'file_path': '/a', 'old_string': 'a', 'new_string': 'b'},
                 {'edit_file: context_hint', 'edit_file: replacement_count'}),
                (nt.PatchFilesArgs(operations=(nt.PatchUpdate(path='/a', hunks=(hunk,)),)), nt.PatchFilesDetail(outcome='applied'),
                 {'replace_all': False, 'file_path': '/a', 'old_string': 'a', 'new_string': ''}, {'patch_files: at_eof'}),
                (nt.WebSearchArgs(query='x', queries=('x', 'y'), recency=3), nt.WebSearchDetail(outcome='ok', has_redirect_urls=True),
                 {'query': 'x', 'mode': 'standard'}, {'web_search: queries', 'web_search: recency', 'web_search: has_redirect_urls'}),
                (nt.WebSearchArgs(query='x', queries=('x',)), nt.WebSearchDetail(outcome='ok'), {'query': 'x', 'mode': 'standard'}, set()),
                (nt.WebFetchArgs(url='u'), nt.WebFetchDetail(outcome='ok', title='A', saved_path='/s', resolved_url='v'),
                 {'url': 'u', 'prompt': ''}, {'web_fetch: title', 'web_fetch: saved_path', 'web_fetch: resolved_url'})):
            with self.subTest(args):
                step, named = self.one(args, detail)
                self.assertEqual((step.input, set(named)), (given, {f'{name} is left out' for name in lost}))

    def test_a_text_beside_a_change_that_worked_is_named_when_it_is_left_out(self):
        """Claude words such a result itself. What the other harness said more may have been the one thing to know."""
        edit, patch = nt.TextEdit(old_string='a', new_string='b'), (nt.PatchDelete(path='/a'),)
        for args, detail in (
                (nt.WriteFileArgs(path='/a', content='x'), nt.WriteFileDetail(outcome='created')),
                (nt.WriteFileArgs(path='/a', content='x', append=True), nt.WriteFileDetail(outcome='appended')),
                (nt.EditFileArgs(path='/a', edits=(edit,)), nt.EditFileDetail(outcome='updated')),
                (nt.EditFileArgs(path='/a', edits=(edit, edit)), nt.EditFileDetail(outcome='updated')),
                (nt.PatchFilesArgs(operations=patch), nt.PatchFilesDetail(outcome='applied'))):
            with self.subTest(args):
                self.assertEqual(write(args, detail)[1], ())
                self.assertEqual(write(args, detail, content=text('But look out.'))[1],
                                 (f'{args.tool_name}: the text of its result is left out',))

    def test_waits_clocks_and_tasks_take_claudes_form(self):
        """Claude has no tool for the first two. An invented name would be a tool the model can't call again."""
        self.assertEqual(self.one(nt.PauseArgs(duration_ms=2500), nt.PauseDetail(outcome='completed'))[0].input, {'command': 'sleep 2.5'})
        step, _ = self.one(nt.PauseArgs(duration_ms=2000), nt.PauseDetail(outcome='interrupted', duration_ms=700))
        self.assertIn('this call was stopped while running', step.result.content)
        shown = '2026-12-12 08:30:00 UTC'
        for time, content in ((shown, ()), (shown.removesuffix(' UTC'), ()), (None, text(shown))):
            with self.subTest(time):  # as Codex gives it, without the zone, and only as a text
                step, _ = self.one(nt.CurrentTimeArgs(), nt.CurrentTimeDetail(outcome='ok', time=time), content=content)
                self.assertEqual((step.input['command'], step.result.content), (clock.TIME_COMMAND, shown))
                self.assertEqual(read('Bash', step.input, step.result)[1].detail, nt.CurrentTimeDetail(outcome='ok', time=shown))
        ctx = Context(harness='codex', at=1000, tasks={'7': Task('c0', 'shell', 'make', 500)})
        step, _ = self.one(nt.TaskControlArgs(action='kill', task_id='7'), nt.TaskControlDetail(outcome='ok'), ctx=ctx)
        self.assertEqual((step.name, json.loads(step.result.content)['message']), ('TaskStop', 'Successfully stopped task: 7 (make)'))
        step, _ = self.one(nt.TaskControlArgs(action='poll', task_id='7'), nt.TaskControlDetail(outcome='ok', state='completed', exit_code=1),
                           ctx=ctx, content=text('no'))
        answer = json.loads(step.result.content)
        self.assertEqual((step.name, step.input, answer['statusMessage'], answer['lastUpdatedAt'], answer['result']), (
            'GetTask', {'taskId': '7'}, 'Exited with code 1.', '1970-01-01T00:00:01.000Z',
            {'content': [{'type': 'text', 'text': 'no'}], 'isError': True}))
        for state, said, status, at in (('running', 'Still running.', 'working', '1970-01-01T00:00:00.500Z'),
                                        ('killed', 'The command was stopped before it completed.', 'cancelled', '1970-01-01T00:00:01.000Z')):
            step, _ = self.one(nt.TaskControlArgs(action='poll', task_id='7'), nt.TaskControlDetail(outcome='ok', state=state), ctx=ctx)
            answer = json.loads(step.result.content)
            self.assertEqual((answer['statusMessage'], answer['status'], answer['lastUpdatedAt']), (said, status, at))
        step, _ = self.one(nt.TaskControlArgs(action='poll', task_id='7'), nt.TaskControlDetail(outcome='ok', state='running'),
                           ctx=ctx, content=text('50%'))  # Claude's `GetTask` can't show it
        self.assertEqual(step.name, 'task_control')
        self.assertIn('50%', json.dumps(step.result.content))

    def test_a_task_that_ended_is_never_shown_as_running(self):
        """Each harness names the ends its own way. Told that a task still runs, the model waits for a notice that never comes."""
        for harness, state, code, status in (
                ('agy', 'DONE', None, 'completed'), ('agy', 'ERROR', None, 'completed'), ('agy', 'CANCELED', None, 'cancelled'),
                ('agy', 'RUNNING', None, 'working'), ('codex', 'terminated', None, 'cancelled'), ('codex', None, 0, 'completed')):
            with self.subTest(state):
                step, _ = self.one(nt.TaskControlArgs(action='poll', task_id='7'), nt.TaskControlDetail(
                    outcome='ok', state=state, exit_code=code), harness=harness)
                self.assertEqual(json.loads(step.result.content)['status'], status)
        for outcome, said, status, name in (  # the outcome alone can tell it
                ('failed', (), 'completed', 'GetTask'), ('failed', ('TypeError',), 'completed', 'GetTask'),
                ('terminated', ('half',), 'cancelled', 'GetTask'), ('not_running', (), 'completed', 'GetTask'),
                ('ok', (), None, 'task_control'), ('ok', ('half',), None, 'task_control')):  # no one knows
            with self.subTest(outcome, said=said):
                step, lost = self.one(nt.TaskControlArgs(action='poll', task_id='7'), nt.TaskControlDetail(outcome=outcome), content=text(*said))
                self.assertEqual(step.name, name)
                if status is not None:
                    self.assertEqual(json.loads(step.result.content)['status'], status)
                self.assertTrue(lost or not said or said[0] in json.dumps(step.result.content))
        for outcome, state, status in (('not_running', 'DONE', 'completed'), ('not_running', None, 'completed'), ('failed', None, 'failed')):
            step, _ = self.one(nt.TaskControlArgs(action='kill', task_id='7'), nt.TaskControlDetail(outcome=outcome, state=state))
            self.assertEqual(step.result.content, f'<tool_use_error>Task 7 is not running (status: {status})</tool_use_error>')
        step, lost = self.one(nt.TaskControlArgs(action='kill', task_id='7'), nt.TaskControlDetail(outcome='ok', state='running'),
                              content=text('^C'))  # it caught the interrupt
        self.assertEqual(json.loads(step.result.content)['message'], 'Task 7 is still running.')
        self.assertEqual(lost, ('the output of a command up to where it was stopped is left out',))

    def test_a_script_that_still_runs_one_command_is_that_command_in_the_background(self):
        """A later `wait` names the script by an ID, which the session must have introduced, in the same form."""
        def action(output='', **args):
            return nt.ScriptAction(call=nt.ToolCall(call_id='e1', arguments=nt.ShellArgs(command='make', **args)), result=nt.ToolResult(
                call_id='e1', tool='shell', detail=nt.ShellDetail(state='completed', exit_code=2), content=text(*[output] if output else [])))
        def script(ctx, *actions, outcome='running', content=()):
            return write(nt.RunScriptArgs(source='await tools.exec_command()'), nt.RunScriptDetail(
                outcome=outcome, cell_id='7', wall_time_ms=10000, actions=actions), ctx=ctx, content=content)
        def wait(ctx, action='poll', **detail):
            return self.one(nt.TaskControlArgs(action=action, task_id='7', script=True), nt.TaskControlDetail(**detail), ctx=ctx,
                            content=text('printed') if detail.get('state') == 'completed' else ())[0]
        ctx = Context(harness='codex', at=1000, tasks={'7': Task('c0', 'shell', 'another', 0)})  # a command's own ID, not the script's
        (step,), lost = script(ctx, action('all of it', cwd='/r'), content=text('so far'))
        self.assertEqual((step.name, step.input, step.result.content), ('Bash', {'command': 'cd /r && make'}, (
            'so far\nCommand was moved to the background (ID: 7) after running for 10s.')))
        self.assertEqual(lost, ('run_script: source is left out',))
        self.assertEqual(json.loads(wait(ctx, outcome='ok', state='running').result.content)['status'], 'working')
        step = wait(ctx, outcome='ok', state='completed')
        answer = json.loads(step.result.content)
        self.assertEqual((step.name, answer['statusMessage'], answer['result']['content'][0]['text']),
                         ('GetTask', 'Exited with code 2.', 'all of it'))
        step = wait(ctx, 'kill', outcome='terminated', state='terminated')
        self.assertEqual((step.name, json.loads(step.result.content)['message']), ('TaskStop', 'Successfully stopped task: 7 (make)'))
        self.assertIn('is not running (status: completed)', wait(ctx, 'kill', outcome='ok', state='completed').result.content)
        self.assertIn('is still running', wait(ctx, 'kill', outcome='ok', state='running').result.content)
        step, _ = self.one(nt.TaskControlArgs(action='poll', task_id='7', script=True), nt.TaskControlDetail(outcome='failed', state='failed'),
                           ctx=ctx, content=text('TypeError'))
        answer = json.loads(step.result.content)
        self.assertEqual((step.name, answer['result']), ('GetTask', {'content': [{'type': 'text', 'text': 'all of it\nTypeError'}],
                                                                     'isError': True}))

        other = nt.ScriptAction(call=nt.ToolCall(call_id='e2', arguments=nt.WebSearchArgs(query='x')))
        for actions in ((), (action(), action()), (other,)):
            ctx = Context(harness='codex')
            (step,), _ = script(ctx, *actions)
            self.assertEqual((step.name, wait(ctx, outcome='ok', state='completed').name), ('run_script', 'task_control'))
            self.assertEqual(ctx.tasks, {})
        (step,), _ = script(Context(harness='codex'), action(), outcome='completed')
        self.assertEqual(step.name, 'run_script')

    def test_what_a_running_script_printed_is_shown_or_named(self):
        """It is all that the Codex model saw of the command. Dropped without a word, the next model has an empty result there."""
        picture = (nt.ImagePart(mime_type='image/png', data=base64.b64decode(PIXEL)),)
        output, words = 'run_script: output is left out', text('3 failed')
        stopped = 'the output of a command up to where it was stopped is left out'
        for recorded, state, content, shown, lost in (
                ('1 ok\n3 failed\nbye', 'completed', words, '1 ok\n3 failed\nbye', ()),
                ('1 ok', 'completed', words, '1 ok', (output,)), ('1 ok', 'completed', (), '1 ok', ()),
                ('', 'completed', words, '3 failed', ()), ('', 'terminated', words, None, (stopped,)),
                ('1 ok', 'failed', words, '1 ok\n3 failed', ()), ('', 'failed', words, '3 failed', ())):
            with self.subTest(recorded, state=state):
                ctx = Context(harness='codex')
                command = nt.ScriptAction(call=nt.ToolCall(call_id='e1', arguments=nt.ShellArgs(command='make')), result=nt.ToolResult(
                    call_id='e1', tool='shell', detail=nt.ShellDetail(state='completed', exit_code=0), content=text(recorded)))
                write(nt.RunScriptArgs(source=''), nt.RunScriptDetail(outcome='running', cell_id='7', actions=(command,)), ctx=ctx)
                ctx.take()
                step, named = self.one(nt.TaskControlArgs(action='poll', task_id='7', script=True), nt.TaskControlDetail(
                    outcome='ok', state=state), ctx=ctx, content=content)
                said = json.loads(step.result.content).get('result', {}).get('content', [{}])[0].get('text')
                self.assertEqual((said, named), (shown, lost))
                self.assertEqual('Exited with code 0.' in step.result.content, state == 'completed')  # the script failed, not `make`
        for args, detail, kept in (
                (nt.ShellArgs(command='make'), nt.ShellDetail(state='running', task_id='7'), 'running in background with ID: 7'),
                (nt.TaskControlArgs(action='poll', task_id='7'), nt.TaskControlDetail(outcome='ok', state='completed'), 'Exited')):
            step, named = self.one(args, detail, content=picture)  # a result that Claude has only as a text
            self.assertIn(kept, step.result.content)
            self.assertIn('[Image left out', step.result.content)
            self.assertTrue(any('image' in line.casefold() for line in named), named)

    def test_a_call_claude_has_no_single_tool_for_becomes_several(self):
        """Each part needs its own result, in order, or the API refuses the session."""
        done = f'The file /a has been updated successfully.{CURRENT}'
        empty = EMPTY.content
        edit = nt.TextEdit
        for args, detail, expected in (
                (nt.EditFileArgs(path='/a', edits=(edit(old_string='a', new_string='b'), edit(old_string='', new_string="it's\n"))),
                 nt.EditFileDetail(outcome='updated'), [('Edit', done), ('Bash', empty)]),
                (nt.WriteFileArgs(path='/a', content='x', append=True), nt.WriteFileDetail(outcome='appended'), [('Bash', empty)]),
                (nt.WriteFileArgs(path='/a', content='x'), nt.WriteFileDetail(outcome='updated'), [('Write', done)]),
                (nt.EditFileArgs(path='/a', edits=(edit(old_string='a', new_string='b'),)), nt.EditFileDetail(outcome='updated'), [('Edit', done)]),
                (nt.PatchFilesArgs(operations=(nt.PatchUpdate(path='/a', hunks=(nt.PatchHunk(lines=('+x', '+y')),)),)),
                 nt.PatchFilesDetail(outcome='applied'), [('Bash', empty)]),
                (nt.PatchFilesArgs(operations=(
                    nt.PatchAdd(path='/n', content='x'), nt.PatchDelete(path='-d'),
                    nt.PatchUpdate(path='/o', move_to='/a', hunks=(nt.PatchHunk(lines=(' k', '-a', '+b')), nt.PatchHunk(lines=(' k',)))))),
                 nt.PatchFilesDetail(outcome='applied'),
                 [('Write', f'File created successfully at: /n{CURRENT}'), ('Bash', empty), ('Bash', empty), ('Edit', done)])):
            with self.subTest(args.tool_name):
                steps, _ = write(args, detail)
                self.assertEqual([(step.name, step.result.content) for step in steps], expected)
                if args.tool_name == 'patch_files' and len(steps) == 1:
                    self.assertEqual(steps[0].input, {'command': "printf '%s' 'x\ny\n' >> /a"})
        self.assertEqual([step.input.get('command') for step in steps], [None, 'rm -- -d', 'mv -- /o /a', None])
        self.assertEqual((steps[3].input['old_string'], steps[3].input['new_string']), ('k\na', 'k\nb'))
        steps, _ = write(args)  # a call with no result has none in any part
        self.assertEqual([step.result for step in steps], [None] * 4)

    def test_a_path_from_the_agents_folder_is_made_whole(self):
        """Claude's file tools take whole paths only, and the next model copies the calls it sees. The new session's folder would
        name files that were never touched."""
        patch = nt.PatchFilesArgs(operations=(nt.PatchAdd(path='a b', content='x'), nt.PatchDelete(path='/d'), nt.PatchUpdate(
            path='./o', move_to='../n', hunks=(nt.PatchHunk(lines=('-a', '+b')), nt.PatchHunk(lines=('+c',))))))
        applied, edit = nt.PatchFilesDetail(outcome='applied'), nt.TextEdit(old_string='a', new_string='b')
        for folder, names in (('/r/s', ['/r/s/a b', 'rm -- /d', 'mv -- /r/s/o /r/n', '/r/n', "printf '%s' 'c\n' >> /r/n"]),
                              (None, ['a b', 'rm -- /d', 'mv -- ./o ../n', '../n', "printf '%s' 'c\n' >> ../n"])):
            steps, _ = write(patch, applied, ctx=Context(harness='codex', cwd='/new', folder=folder))
            self.assertEqual([step.input.get('file_path') or step.input['command'] for step in steps], names)
            self.assertIn(names[0], steps[0].result.content)
        ctx = Context(harness='codex', cwd='/new', folder='/r')
        for args, detail in ((nt.WriteFileArgs(path='a', content='x'), nt.WriteFileDetail(outcome='created')),
                             (nt.EditFileArgs(path='a', edits=(edit,)), nt.EditFileDetail(outcome='updated')),
                             (nt.EditFileArgs(path='a', edits=(edit, edit)), nt.EditFileDetail(outcome='updated'))):
            for step in write(args, detail, ctx=ctx)[0]:
                self.assertEqual(step.input['file_path'], '/r/a')
                self.assertIn(' /r/a ', step.result.content)
                self.assertEqual(step.result.structured['filePath'], '/r/a')
        for args, command in ((nt.WriteFileArgs(path='a', content='x', append=True), "printf '%s' x >> /r/a"),
                              (nt.ReadFileArgs(path='a', byte_offset=1), 'tail -c +2 /r/a')):
            self.assertEqual(self.one(args, ctx=ctx)[0].input, {'command': command})
        for path in ('/a', '~/a', 'C:\\a', 'file:///a'):
            self.assertEqual(self.one(nt.ReadFileArgs(path=path), ctx=ctx)[0].input, {'file_path': path})
        given = {'file_path': 'a', 'content': 'x'}  # Claude's own calls go back as they were
        call, _ = read('Write', given, Native('File created successfully at: a'))
        self.assertEqual(registry.write(call, None, Context(folder='/r'))[0].input, given)

    def test_a_patch_that_failed_is_not_split(self):
        """None of it was applied. Split, the session would show changes that were never made."""
        failed = {'result': nt.PatchFilesDetail(outcome='error'), 'content': text('No such file')}
        step, _ = self.one(nt.PatchFilesArgs(operations=(nt.PatchDelete(path='/d'),)), **failed)
        self.assertEqual((step.name, step.input, step.result.content), ('Bash', {'command': 'rm -- /d'}, 'Exit code 1\nNo such file'))
        for args in (nt.PatchFilesArgs(operations=(nt.PatchDelete(path='/d'), nt.PatchDelete(path='/e'))),
                     nt.PatchFilesArgs(raw_patch='*** nonsense'),
                     nt.PatchFilesArgs(operations=(nt.PatchUpdate(path='/o', move_to='/a', hunks=(nt.PatchHunk(lines=('-a',)),)),))):
            step, _ = self.one(args, **failed)
            self.assertEqual((step.name, step.result.is_error), ('patch_files', True))
        edits = (nt.TextEdit(old_string='a', new_string='b'),) * 2
        self.assertEqual(self.one(nt.EditFileArgs(path='/a', edits=edits), nt.EditFileDetail(outcome='error'), content=text('No'))[0].name,
                         'edit_file')

    def test_files_read_elsewhere_get_claudes_numbers(self):
        """The model names lines by them in its next edit."""
        step, _ = self.one(nt.ReadFileArgs(path='/a', start_line=9, end_line=10), nt.ReadFileDetail(start_line=9), content=text('x\ny'))
        self.assertEqual((step.input, step.result.content), ({'file_path': '/a', 'offset': 9, 'limit': 2}, '9\tx\n10\ty'))
        for last, total, content, shown, lines in (  # the others don't count an empty line after the last line's own ending
                (2, 2, 'x\ny\n', '1\tx\n2\ty', 2), (2, 5, 'x\ny\n', '1\tx\n2\ty', 2), (None, 2, 'x\ny\n', '1\tx\n2\ty', 2),
                (2, 2, 'x\n\n', '1\tx\n2\t', 2), (3, 3, 'x\ny\n', '1\tx\n2\ty\n3\t', 3), (None, None, 'x\n', '1\tx\n2\t', 2)):
            with self.subTest(content, last=last, total=total):
                step, _ = self.one(nt.ReadFileArgs(path='/a'), nt.ReadFileDetail(start_line=1, end_line=last, total_lines=total),
                                   harness='agy', content=text(content))
                file = step.result.structured['file']
                self.assertEqual((step.result.content, file['numLines'], file['totalLines']), (shown, lines, total or lines))
        step, _ = self.one(nt.ReadFileArgs(path='/a', byte_offset=10), nt.ReadFileDetail(byte_end=14), content=text('abcd'))
        self.assertEqual((step.name, step.input['command'], step.result.content), ('Bash', 'tail -c +11 /a | head -c 4', 'abcd'))
        pdf = nt.FilePart(mime_type='application/pdf', data=b'%PDF-1')
        step, _ = self.one(nt.ReadFileArgs(path='/a.pdf'), nt.ReadFileDetail(), content=(pdf,))
        self.assertEqual(step.result.content[0]['text'], 'PDF file read: /a.pdf (6 bytes)')
        step, lost = self.one(nt.ReadFileArgs(path='/a.wav'), nt.ReadFileDetail(), content=(nt.AudioPart(mime_type='audio/wav', data=b'x'),))
        self.assertTrue(step.result.content.startswith('[Audio left out') and lost)  # and not as line 1 of the file
        step, lost = self.one(nt.ReadFileArgs(path='/a.png'), nt.ReadFileDetail())  # Codex keeps no picture in its display record
        self.assertEqual((step.result.content, len(lost)), ('Result lost in transcript; call Read again if you need it.', 1))
        self.assertEqual(self.one(nt.ReadFileArgs(path='/a'), nt.ReadFileDetail(empty=True))[0].result.content,
                         '<system-reminder>Warning: the file exists but the contents are empty.</system-reminder>')
        self.assertIsNone(self.one(nt.ReadFileArgs(path='/a', start_line=2, end_line=4, byte_offset=0))[0].result)
        step, _ = self.one(nt.ReadFileArgs(path='/a', start_line=2, end_line=4, byte_offset=0), nt.ReadFileDetail(), content=text('x'))
        self.assertEqual(step.input['command'], "sed -n '2,4p' /a | tail -c +1")

    def test_memory_goes_to_claudes_own_folder(self):
        """Claude has no memory tool, and it reads these files at the start of each session."""
        ctx = Context(harness='agy', cwd='/r', memory_dir='/m')
        one = lambda args, detail, **fields: self.one(args, detail, ctx=ctx, harness='agy', **fields)[0]
        step = one(nt.MemoryReadArgs(path='topics/a.md', store='global'), nt.MemoryReadDetail(outcome='ok'), content=text('x'))
        self.assertEqual((step.name, step.input, step.result.content), ('Read', {'file_path': '/m/global/topics/a.md'}, '1\tx'))
        step = one(nt.MemoryReadArgs(path='a.md'), nt.MemoryReadDetail(outcome='not_found'))
        self.assertEqual((step.result.content, step.result.is_error),
                         ('File does not exist. Note: your current working directory is /r.', True))
        step = one(nt.MemoryWriteArgs(path='a.md', mode='patch', old_text='a', new_text='b'), nt.MemoryWriteDetail(outcome='updated'))
        self.assertEqual((step.name, step.input['file_path'], step.result.content),
                         ('Edit', '/m/a.md', f'The file /m/a.md has been updated successfully.{CURRENT}'))
        self.assertIsInstance(step.result.structured['structuredPatch'], list)  # else Claude's screen can't draw it
        self.assertEqual(step.result.structured['newString'], 'b')
        step = one(nt.MemoryReadArgs(path='a.md'), nt.MemoryReadDetail(outcome='refused'), content=text('Not yours.'))
        self.assertEqual((step.result.content, step.result.is_error), ('Not yours.', True))
        for said, told in (((), 'modified since read'), (("note 'a' already exists",), "note 'a' already exists")):
            step = one(nt.MemoryWriteArgs(path='a.md', mode='create', content='b'), nt.MemoryWriteDetail(outcome='conflict'), content=text(*said))
            self.assertTrue(step.name == 'Write' and step.result.is_error)
            self.assertIn(told, step.result.content)
        self.assertEqual(one(nt.MemoryDeleteArgs(path='a.md'), nt.MemoryDeleteDetail(outcome='deleted')).input, {'command': 'rm -- /m/a.md'})
        step = one(nt.MemorySearchArgs(queries=("it's",)), nt.MemorySearchDetail(outcome='ok', matches=(
            nt.MemoryMatch(path='a.md', line_number=3, text="it's"), nt.MemoryMatch(path='b.md', store='global', text='y'))))
        self.assertEqual(step.result.content, "/m/a.md:3:it's\n/m/global/b.md:y")
        self.assertEqual(step.input['command'], """grep -rniF -e 'it'"'"'s' /m""")
        step = one(nt.MemorySearchArgs(queries=('a', 'b'), case_sensitive=True, context_lines=2, store='team'),
                   nt.MemorySearchDetail(outcome='ok', matches=(nt.MemoryMatch(path='c.md', line_number=2, text='one\na\n'),
                                                                nt.MemoryMatch(path='c.md', line_number=9, text='7\n8\nb\n10'))))
        self.assertEqual(step.result.content, '/m/c.md-1-one\n/m/c.md:2:a\n--\n/m/c.md-7-7\n/m/c.md-8-8\n/m/c.md:9:b\n/m/c.md-10-10')
        self.assertEqual((step.input['command'], ctx.losses()), ('grep -rnF -C 2 -e a -e b /m', ('memory_search: store is left out',)))
        step = one(nt.MemoryListArgs(), nt.MemoryListDetail(outcome='ok', entries=(
            nt.MemoryListEntry(path='MEMORY.md', kind='file'), nt.MemoryListEntry(path='topics', kind='directory'))))
        self.assertEqual((step.input['command'], step.result.content), ('ls -p /m', 'MEMORY.md\ntopics/'))
        ctx.memory_dir = None
        self.assertEqual(one(nt.MemoryDeleteArgs(path='a.md'), nt.MemoryDeleteDetail(outcome='deleted')).name, 'memory_delete')

    def test_web_calls_whose_result_was_never_stored_say_so(self):
        """Codex keeps none for its hosted search. An empty answer would read as a search that found nothing."""
        step, lost = self.one(nt.WebSearchArgs(query='x'), nt.WebSearchDetail(outcome='missing'))
        self.assertEqual((step.input, step.result.is_error), ({'query': 'x', 'mode': 'standard'}, None))
        self.assertTrue('call WebSearch again' in step.result.content and lost)
        step, lost = self.one(nt.WebFetchArgs(url='https://a.example', find_pattern='y'), nt.WebFetchDetail(outcome='missing'))
        self.assertEqual(step.input['prompt'], 'Find "y" on this page')
        self.assertTrue('call WebFetch again' in step.result.content and lost)
        step, _ = self.one(nt.WebFetchArgs(url='https://a.example'), nt.WebFetchDetail(outcome='ok', status_code=200, bytes_size=9),
                           content=text('REDIRECT DETECTED: in words that are not Claude\'s'))
        self.assertTrue(step.result.content.startswith('REDIRECT DETECTED'))
        step, _ = self.one(nt.WebFetchArgs(url='https://a.example'), nt.WebFetchDetail(outcome='ok', status_code=203, bytes_size=9),
                           content=text('x'))
        self.assertEqual((step.result.structured['code'], step.result.structured['bytes']), (203, 9))
        step, _ = self.one(nt.WebSearchArgs(query='x'), nt.WebSearchDetail(outcome='ok'), content=text('Found.'))
        self.assertNotIn('No links found', step.result.content)  # nobody said so
        step, _ = self.one(nt.WebFetchArgs(url='https://a.example'), nt.WebFetchDetail(outcome='ok', content_mode='raw'),
                           content=text('# A'))
        self.assertEqual((step.input['prompt'], step.result.content), ('', '<fetched-web-content>\n# A\n</fetched-web-content>'))
        step, _ = self.one(nt.WebFetchArgs(url='https://a.example'), nt.WebFetchDetail(outcome='http_error', status_code=404))
        self.assertTrue(step.result.content.startswith('The server returned HTTP 404 Not Found.'))
        step, _ = self.one(nt.WebSearchArgs(query='x'), nt.WebSearchDetail(outcome='ok', sources=(nt.WebSource(url='https://a.example'),)),
                           content=text('Found.'))
        self.assertIn('Links: [{"title":"https://a.example","url":"https://a.example"}]\n\nFound.', step.result.content)


if __name__ == '__main__':
    unittest.main()
