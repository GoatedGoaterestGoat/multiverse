"""Claude's shell results must read into their parts and build back unchanged: one wrong part changes the history."""
import json
import unittest

from multiverse.harnesses.claude.normalize.results import Interruption, Native, Raw, read, render_interruption
from multiverse.harnesses.claude.normalize.tools import shell, task_control

STARTED = ('Command running in background with ID: b1a2. Output is being written to: /tmp/x.y/tasks/b1a2.output. You will be '
           "notified when it completes — do not poll that file or sleep while waiting. Read the file only if the user asks for "
           "progress, or if you need a line it prints before you can go on, such as a server's ready line or port.")
MOVED = ('Command did not complete within its 2s timeout and was moved to the background (ID: b1a2). Output is being written '
         'to: /tmp/b1a2.output. You will be notified when it completes. It is running now: do not start a second copy while it '
         'runs. To check interim output, use Read on that file path.')
ASIDE = ('Command was moved to the background (ID: b1a2) so that a message that arrived while it was running can reach you; it was '
         'not interrupted. Output is being written to: /tmp/b1a2.output. You will be notified when it completes. Until then it '
         'has not finished, whatever its output shows, so do not start a step that needs its result. It is running now: do not '
         'start a second copy while it runs. To check interim output, use Read on that file path.')
LONGEST = ('Command was moved to the background (ID: b1a2) after running for 600s, the maximum for a foreground command. Output '
           'is being written to: /tmp/b1a2.output. You will be notified when it completes.')
STAYS = ('Session cwd remains /repo; directory changes made by the backgrounded command do not apply to subsequent commands.')
CHANGED = ("[This command modified 2 files you've previously read: a.py, src/b.py and 3 more. Call Read before editing.]")
SAVED = ('<persisted-output>\nOutput too large (106.3KB). Full output saved to: /p/tool-results/b1.txt\n\nPreview (first 2KB):\n'
         '1\n2\n...\n</persisted-output>')


def sent(native):
    """What the model is sent of a result."""
    return native.content, bool(native.is_error)


class ShellTextTest(unittest.TestCase):
    def check(self, text, error=False, **expected):
        result = shell.parse({}, Native(text, error))
        self.assertIsNotNone(result, text)
        self.assertEqual({name: getattr(result, name) for name in expected}, expected)
        self.assertEqual(sent(shell.render({}, result)), (text, error))
        return result

    def test_each_part_of_a_result_is_told_from_the_output_and_put_back(self):
        """Claude adds its own lines to a command's output. One left in the output would be shown in another harness as
        something the command printed, and one lost on the way back changes what the model was told."""
        for text, expected in (
                ('a\n\n  b', {'output': 'a\n\n  b'}),
                ('(Bash completed with no output)', {'output': ''}),
                ('a\nShell cwd was reset to /re po', {'output': 'a', 'cwd_reset_to': '/re po'}),
                ('Shell cwd was reset to /repo', {'output': '', 'cwd_reset_to': '/repo'}),
                ('Shell cwd was reset to /x\nb', {'output': 'Shell cwd was reset to /x\nb', 'cwd_reset_to': None}),
                (f'a\nShell cwd was reset to /repo\n{CHANGED}', {'output': 'a', 'cwd_reset_to': '/repo'}),
                (SAVED, {'output': ''}),
                (f'{SAVED}\nwarning\nShell cwd was reset to /repo', {'output': 'warning', 'cwd_reset_to': '/repo'}),
                (f'a\n{shell.RATE_LIMITED}', {'output': 'a', 'rate_limited': True})):
            with self.subTest(text):
                self.check(text, **expected)
        line = 'a\nShell cwd was reset to /x'  # printed by the command, which only Claude's record shows
        printed = shell.parse({}, Native(line, structured={'stdout': line + '\n', 'stderr': ''}))
        self.assertEqual((printed.output, printed.cwd_reset_to), (line, None))
        self.assertEqual(self.check(f'a\n{CHANGED}').changed_files[1]['names'], 'a.py, src/b.py')
        self.assertEqual(self.check(SAVED).persisted.path, '/p/tool-results/b1.txt')

    def test_a_failed_a_timed_out_and_an_interrupted_command_are_told_apart(self):
        """All three are error results with the output so far, and only Claude's own lines say which it was."""
        for text, expected in (
                ('Exit code 3', {'exit_code': 3, 'output': '', 'timed_out_after': None}),
                ('Exit code 1\n\n  at line 2', {'exit_code': 1, 'output': '\n  at line 2'}),
                ('Exit code 143\nCommand timed out after 2m 0s\na\nb',
                 {'exit_code': 143, 'timed_out_after': '2m 0s', 'output': 'a\nb', 'interrupted': False}),
                ('Exit code 137\n[Request interrupted by user for tool use]\na', {'interrupted': True, 'output': 'a'}),
                ('a\n<error>Command was aborted before completion</error>',
                 {'exit_code': None, 'interrupted': True, 'output': 'a'})):
            with self.subTest(text):
                self.check(text, error=True, **expected)
        self.check('Exit code 1\nb', output='Exit code 1\nb', exit_code=None)  # what a command printed
        for text in ('Exit code 1\nCommand timed out after 3s', 'Exit code 143\nCommand timed out after several tries',
                     'Exit code 1\n[Request interrupted by user for tool use]\nx'):  # and here too
            self.check(text, error=True, timed_out_after=None, interrupted=False, output=text.partition('\n')[2])
        for text, output in (('Exit code 137\na\n\n[killed]', 'a'), ('Exit code 137\n[killed]', '')):
            self.check(text, error=True, killed=False, exit_code=137)  # printed, for all the text says
            stopped = Native(text, True, f'Error: {text}', {'toolCallEnded': 'task_stopped'})
            result = shell.parse({}, stopped)
            self.assertEqual((result.killed, result.output), (True, output))
            self.assertEqual(shell.render({}, result), stopped)
        self.assertIsNone(shell.parse({}, Native('a', True)))  # some other error: results.Failure has it

    def test_a_stopped_command_from_another_harness_is_an_error_without_an_exit_code_too(self):
        """Other harnesses can record a timeout or a kill with no code, and a success with 0. Written as a success, the model
        would be told that the command finished; a 0 written as a failure says the opposite of what happened."""
        for result, text in ((shell.ShellResult('a', timed_out_after='2m 0s'), 'Exit code 143\nCommand timed out after 2m 0s\na'),
                             (shell.ShellResult('a', killed=True), 'Exit code 137\na\n\n[killed]')):
            written = shell.render({}, result)
            self.assertEqual((sent(written), written.structured), ((text, True), f'Error: {text}'))
        self.assertEqual(shell.render({}, shell.ShellResult('a', exit_code=0)), shell.render({}, shell.ShellResult('a')))

    def test_a_command_in_the_background_keeps_its_task_and_the_output_before_it(self):
        """A later notice and a later `TaskStop` name the task, so a converted session needs its ID and file."""
        background = self.check(STARTED, output='').background
        self.assertEqual((background.how, background.task_id, background.output_file_path),
                         ('requested', 'b1a2', '/tmp/x.y/tasks/b1a2.output'))
        background = self.check(f'a\nb\n{MOVED}\n{STAYS}', output='a\nb').background
        self.assertEqual((background.how, background.seconds, background.cwd_note['folder']), ('timeout', 2, '/repo'))
        self.assertTrue(self.check(LONGEST).background.longest)
        record = json.dumps({'resultType': 'task', 'taskId': 'b1a2', 'status': 'working', 'statusMessage': (
            f'a\n{MOVED} Its result is delivered to you automatically when it finishes; carry on without waiting for it.')},
            ensure_ascii=False, separators=(',', ':'))
        self.assertEqual(self.check(record, output='a').background.delivery[0], 'user')
        self.assertIsNone(shell.parse({}, Native('{"resultType":"task","statusMessage":3}')))

    def test_a_new_background_takes_the_advice_claude_gives_today(self):
        """A command from another harness has no such advice, and without it the model polls the file or starts the
        command again."""
        for how, output, text in (('requested', '', STARTED), ('timeout', 'a', f'a\n{MOVED}'), ('message', '', ASIDE)):
            path = '/tmp/x.y/tasks/b1a2.output' if how == 'requested' else '/tmp/b1a2.output'
            background = shell.Background(how, 'b1a2', path, 2 if how == 'timeout' else None,
                                          advice=shell.default_advice(how, bool(output)))
            self.assertEqual(shell.render({}, shell.ShellResult(output, background=background)).content, text)

    def test_a_background_sentence_in_new_words_is_not_read_as_output(self):
        """The next Claude may word it anew. Read as output, the command would look finished and its task would be lost."""
        for text in ('a\nCommand was sent to the background by a timer (ID: b9). Output is being written to: /tmp/b9.',
                     STARTED.replace('is being written to', 'goes to')):
            self.assertEqual(read(Native(text), 'Bash', {}, shell.parse), Raw(text))

    def test_an_image_comes_with_what_was_printed_beside_it(self):
        """The result is a list of blocks then, which no text rule sees."""
        image = {'type': 'base64', 'media_type': 'image/png', 'data': 'AAAA'}
        for blocks, output in (([{'type': 'image', 'source': image}], ''),
                               ([{'type': 'image', 'source': image}, {'type': 'text', 'text': 'note'}], 'note')):
            result = shell.parse({}, Native(blocks, False))
            self.assertEqual((result.image, result.output), (image, output))
            self.assertEqual(shell.render({}, result).content, blocks)

    def test_the_record_claude_draws_from_holds_the_same_facts(self):
        """Claude's screen shows a result only from this record, never from the text, and the model can't tell when it is
        wrong or missing."""
        plain = {'stdout': 'a', 'stderr': '', 'interrupted': False, 'isImage': False, 'noOutputExpected': False}
        for text, record in (
                ('a', plain),
                ('a\nShell cwd was reset to /repo', {**plain, 'stderr': '\nShell cwd was reset to /repo'}),
                (f'a\n{MOVED}\n{STAYS}', {**plain, 'backgroundTaskId': 'b1a2', 'backgroundOutputPath': '/tmp/b1a2.output',
                                          'timedOutAfterMs': 2000, 'backgroundCwdHint': STAYS}),
                (f'a\n{CHANGED}', {**plain, 'staleReadFileStateHint': CHANGED})):
            with self.subTest(text):
                self.assertEqual(shell.render({}, shell.parse({}, Native(text))).structured, record)
        failed = shell.render({}, shell.parse({}, Native('Exit code 3\na', True)))
        self.assertEqual(failed.structured, 'Error: Exit code 3\na')
        saved = shell.render({}, shell.parse({}, Native(SAVED, structured={'persistedOutputSize': 108894}))).structured
        self.assertEqual((saved['persistedOutputPath'], saved['persistedOutputSize']), ('/p/tool-results/b1.txt', 108894))


class TaskControlTest(unittest.TestCase):
    def refuse_near_misses(self, parse, native):
        """The same facts in another form, or as an error, would be written back changed."""
        record = json.loads(native.content)
        for text, error in ((json.dumps(record, ensure_ascii=False), False), (native.content, True),
                            (json.dumps({**record, 'message': {}, 'statusMessage': 3, 'status': []}), False)):
            self.assertIsNone(parse({}, Native(text, error)))

    def test_a_stopped_task_is_told_from_one_that_may_still_run(self):
        """Claude answers both as a success; only the message says that the stop was not confirmed."""
        done = 'Successfully stopped task: b1 (sleep 9 && echo "é"\nls)'
        for message, command, outcome in (
                (done, 'sleep 9 && echo "é"\nls', 'stopped'),
                (done + '. Also stopping 2 processes left running by its earlier commands or those of agents it started.',
                 'sleep 9 && echo "é"\nls', 'stopped'),
                ('Successfully stopped task: b1 (a\n\n... [9 characters truncated] ...\n\nb)', 'a ... b', 'stopped'),
                ('Task b1 may still be running: the machine that runs it did not confirm the stop. Another TaskStop cannot '
                 'reach it, and no notice will come when it ends.', None, 'unconfirmed')):
            record = {'message': message, 'task_id': 'b1', 'task_type': 'local_bash'} | ({'command': command} if command else {})
            native = Native(json.dumps(record, ensure_ascii=False, separators=(',', ':')))
            with self.subTest(message):
                self.refuse_near_misses(task_control.parse_stop, native)
                result = task_control.parse_stop({}, native)
                self.assertEqual((result.outcome, result.command, result.task_type), (outcome, command, 'local_bash'))
                self.assertEqual(sent(task_control.render_stop({}, result)), sent(native))

    def test_a_status_gives_the_exit_code_and_only_the_commands_own_output(self):
        """`GetTask` puts the code in a sentence and a notice above output it cut, where a reader would take it as output."""
        times = {'createdAt': '2026-12-12T08:00:00.000Z', 'lastUpdatedAt': '2026-12-12T08:01:00.000Z'}
        cut = '[… earlier output omitted; full output: /tmp/b1.output]\nlast line'
        for record, expected in (
                ({'taskId': 'b1', 'status': 'completed', 'statusMessage': 'Exited with code 2. Full output: /tmp/b1.output',
                  **times, 'result': {'content': [{'type': 'text', 'text': cut}], 'isError': True}},
                 {'outcome': 'exited', 'exit_code': 2, 'output': 'last line', 'cut': True, 'failed': True}),
                ({'taskId': 'b1', 'status': 'working', 'statusMessage': 'Still running. Output is being written to /tmp/b1.output; '
                  'use Read on that path for interim output. Wait for it.', **times},
                 {'outcome': 'running', 'output_file_path': '/tmp/b1.output', 'note': 'Wait for it.'}),
                ({'taskId': 'b1', 'status': 'cancelled', 'statusMessage': 'The command was stopped before it completed.', **times},
                 {'outcome': 'stopped', 'note': 'stopped before it completed.', 'output_file_path': None})):
            native = Native(json.dumps(record, ensure_ascii=False, separators=(',', ':')))
            with self.subTest(record['status']):
                self.refuse_near_misses(task_control.parse_status, native)
                result = task_control.parse_status({}, native)
                self.assertEqual({name: getattr(result, name) for name in expected}, expected)
                self.assertEqual(sent(task_control.render_status({}, result)), sent(native))


if __name__ == '__main__':
    unittest.main()
