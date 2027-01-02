"""Antigravity CLI's stored wordings, read and written by `harnesses/agy/norm_formats.py`."""
from dataclasses import fields, is_dataclass, replace
import json
from pathlib import Path
import re
import shlex
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from multiverse.harnesses.agy import norm_formats as agy
from multiverse.harnesses.agy.norm_formats import (
    Answer, Background, CANCELED, Cut, DONE, ERROR, Hunk, INTERRUPTED, INVALID, Interruption, McpItem, McpText,
    Shell, StepReading, StepText, TaskRow)


CONVERSATION = '0f8fad5b-d9cb-469f-a165-70867728950e'
TASK = f'{CONVERSATION}/task-12'
LOG = f'file:///Users/me/.gemini/antigravity-cli/brain/{CONVERSATION}/.system_generated/tasks/task-12.log'
DENIED = ('Do not attempt to circumvent this denial by rephrasing the command, using alternative tools/scripts (e.g. python, '
          'sh, curl), or accessing the same target resource. Proceed without performing this action.')
FEEDBACK = ('\nNote: You requested user feedback on this artifact. Stop calling tools to end your turn so the user can review '
            'it.')
BACKGROUND = (f'Tool is running as a background task with task id: {TASK}\nTask logs are available at: {LOG}\n'
              'Log output:\nstarting\n<truncated 4 lines>\nready')
SPAWNED = f'{{"conversationId":"{CONVERSATION}","logAbsoluteUri":"file:///log.jsonl","workspaceUris":["file:///repo"]}}'

# Every text Antigravity stores that a parser and a builder share, as `(parse, build, texts)`. A builder that needs more
# than the parsed value is wrapped. The texts are what 1.5.30 produces.
ROUND_TRIPS = {
    'background': (agy.parse_background, agy.build_background, [
        BACKGROUND, f'Tool is running as a background task with task id: {TASK}']),
    'cut': (agy.parse_cut, agy.build_cut, [
        "The tool's output was truncated due to being too long. You can find the full output in a file at "
        '/b/out.v2.txt.\n\nHere is a preview with the middle of the output truncated:\nhead\n<truncated 90 of 100 bytes from '
        'the middle of the output>\ntail\nend',
        "The tool's output was truncated due to being too long.\n\nHere is a preview with the middle of the output "
        'truncated:\nall that is left',
        "The tool's output was truncated (900 bytes, 40 lines). You can find the full output in a file at "
        'file:///b/output.txt.\n\nHead (lines 1-2):\na\nb\n<truncated 700 of 900 bytes (lines 3-38 of 40)>\n'
        'Tail (lines 39-40):\ny\nz']),
    'shell': (agy.parse_shell, agy.build_shell, [
        BACKGROUND,
        'Command exited with code 0.\n\nNo output from the command.',
        'Command exited with code 2.\n\nCommand output:\nline one\n\nCommand output:\nits own words\n',
        'Duration: 1m5s\nCommand exited with code 0.\n\nCommand output:\nbuilt',
        'Command exited with code 1.\n\nThere were sandbox errors that may or may not be related to the failure. If you think '
        'the failure is because of running in the sandbox, you can run the command again with `BypassSandbox` set to true to '
        'request explicit user permission.\n\nCommand output:\nOperation not permitted',
        'Command was terminated by signal or canceled.\n\nCommand output:\nhalf of it',
        'Command timed out: Command timed out after 2.5s.\n\nNo output from the command.',
        'Command timed out: Command timed out, needed to complete in 120s. This timeout applies to all commands. Before '
        'retrying, consider whether the command makes incremental or cached progress across runs (such as a build or '
        'compilation); if not, do not retry the exact same command - narrow its scope or consider changing your approach..'
        '\n\nCommand output:\nstill going',
        'Command failed to run: fork/exec /bin/zsh: no such file. Try again.\n\nNo output from the command.',
        "The tool's output was truncated due to being too long.\n\nHere is a preview with the middle of the output "
        'truncated:\nCommand exited with code 0.\n\nCommand output:\nfirst\n<truncated 80 of 99 bytes from the middle of the '
        'output>\nlast']),
    'task status': (agy.parse_task_status, agy.build_task_status, [
        f'Task: {TASK}\nStatus: RUNNING\nLog: {LOG}\nLog output:\none\ntwo\nLast progress: 3s ago\n',
        f'Task: {TASK}\nStatus: DONE\n', f'Task: {TASK}\nStatus: DONE\nLog output:\nended\n', f'Task: {TASK}\nStatus: DONE\nLog: {LOG}\n']),
    'task kill': (agy.parse_task_kill, agy.build_task_kill, [
        f'Task "{TASK}" cancelled.', f'Task "{TASK}" is not running (status: DONE); nothing to kill.']),
    'task input': (agy.parse_task_input, agy.build_task_input, [f'Input sent to task "{TASK}".']),
    'task list': (agy.parse_task_list, agy.build_task_list, [
        'No background tasks are currently running.',
        'You have 2 background task(s) currently running:\n'
        f'[{{"taskId":"{TASK}","toolName":"run_command","toolSummary":"Dev server","description":"npm run dev",'
        f'"startTime":"2026-12-12T09:00:00Z","logUri":"{LOG}","isDaemon":true}},'
        '{"taskId":"t/task-3","toolName":"schedule","toolSummary":"cron (every 5 minutes)",'
        '"description":"Cron: */5 * * * *, Prompt: check, then report"}]']),
    'read': (agy.parse_file, agy.build_file, [
        'File is empty',
        'Showing lines 1-3 of 3\n1: a\n2: \n3: 4: not a number',
        'Showing lines 9-11 of 40\n9: nine\n10: ten\n11: eleven',
        'Showing lines 1-1 of 1\n1: x\n(no newline at end of file)',
        'Partial read (lines 1-90 of 90). Showing bytes 0-14 of 800 in this line range, truncated at the 14-byte limit. To '
        'read the rest of this line range, call this tool again with the same StartLine and EndLine and ByteOffset=14.\n'
        '1: one\n2: two\n',
        'Partial read (lines 5-12 of 90). Showing bytes 30-58 of 90 in this line range, truncated at the 28-byte limit. To '
        'read the rest of this line range, call this tool again with the same StartLine and EndLine and ByteOffset=58.\n'
        'of line eight\n9: nine\n10: te',
        'Partial read (lines 5-12 of 90). Showing bytes 30-47 of 90 in this line range, truncated at the 17-byte limit. To '
        'read the rest of this line range, call this tool again with the same StartLine and EndLine and ByteOffset=47.\n'
        'of line eight\n9: ',
        'Partial read (lines 1-90 of 90). Showing bytes 0-1 of 800 in this line range, truncated at the 1-byte limit. To '
        'read the rest of this line range, call this tool again with the same StartLine and EndLine and ByteOffset=1.\n1',
        'Partial read (lines 5-12 of 90). Showing bytes 50-66 of 90 in this line range, truncated at the 16-byte limit. To '
        'read the rest of this line range, call this tool again with the same StartLine and EndLine and ByteOffset=66.\n'
        '0: ten\n11: eleve',
        'Partial read (lines 5-12 of 90). Showing bytes 50-55 of 90 in this line range, truncated at the 5-byte limit. To '
        'read the rest of this line range, call this tool again with the same StartLine and EndLine and ByteOffset=55.\n'
        'of li',
        'Partial read (lines 5-12 of 12). Showing bytes 70-86 of 86 in this line range.\nleven\n12: twelve\n(no newline at '
        'end of file)']),
    'read media': (agy.parse_file, agy.build_media, [
        'Showing binary file of type image/png',
        'Showing binary file of type application/pdf (StartPage=2, EndPage=4)\nPage text']),
    'write': (agy.parse_write, agy.build_write, ['Created file.', 'Created file.' + FEEDBACK]),
    'edit': (agy.parse_edit, agy.build_edit, [
        'Applied 1 edit (1 replacement) in /repo/a (copy).py (+2/-1 lines).',
        'Applied 3 edits (5 replacements) in /repo/a.py (+0/-9 lines).' + FEEDBACK,
        'Made 1 replacement in /repo/a.py starting at line 7 (+1/-1 lines).',
        'Applied 2 edits. Made 4 replacements in /repo/a.py starting at line 7 (+1/-1 lines).']),
    'search': (agy.parse_search, agy.build_search, [
        'The search for "say "hi" in Go" returned the following summary:\nUse fmt [1].\n\nMore.\n\nSources:\n'
        '[1] [fmt \\[std\\]](https://go.dev/fmt_(pkg))\n[2] [Untitled](https://x.test)\n\nNote: Source URLs are HTTP '
        'redirects; check where they resolve if you need the direct link.',
        'The search for "x" returned the following summary:\nNothing.']),
    'asked': (lambda text: agy.parse_asked(text, [['Red', 'Blue'], ['S']]), agy.build_asked, [
        'A1: Red\nA2: User Skipped', agy.ASK_TIMEOUT, f'A1: Red, or pink\nA2 has no answer yet.\n\n{agy.ASK_TIMEOUT}',
        f'The result also said:\nA1: half\n\n{agy.ASK_TIMEOUT}',
        'The user asked for more questions before you proceed.',
        'The user asked for more questions before you proceed.\nThey also wrote: why these?\n\nAnd why now?',
        'A1 has no answer yet.\nA2: S\n\nThe result also said:\nx\n\nThe user asked for more questions before you proceed.'
        '\nThey also wrote: why?']),
    'plan result': (agy.parse_plan_result, agy.build_plan_result, ['Plan mode is on.', 'Plan mode is off.']),
    'image': (agy.parse_image, lambda paths: agy.build_image(*paths), [
        'Generated the image.', 'Generated image is saved at /b/cat v1.2.png.']),
    'plan handoff': (agy.parse_plan_handoff, agy.build_plan_handoff, [agy.build_plan_handoff('1. Do it.\n</plan>\n2. Stop.')]),
    'spawn': (agy.parse_spawned, agy.build_spawned, [
        f'Created the following subagent:\n{SPAWNED}\nThe subagent will send you a message when it has completed its task or '
        'requires guidance. There is no need to poll for its response.',
        f'Created the following 2 subagents:\n{SPAWNED}\n{SPAWNED}\nThe subagents will send you a message when they have '
        'completed their tasks or require guidance. There is no need to poll for their responses.']),
    'send': (agy.parse_delivery, agy.build_delivery, [
        f'Message sent to "{CONVERSATION}".', 'Message sent to 2 subagents: Tester, Reviewer.',
        'Message sent to 1 of 3 subagents: Tester. Failed to deliver to "a": gone. Really.  Failed to deliver to "b": no.'
        .replace('  ', ' ')]),
    'subagent list': (agy.parse_subagents, agy.build_subagents, [
        'You have 0 active subagent(s):\n[]', 'You have no parent conversation, so you have no peer subagents:\n[]',
        f'You have 1 active peer subagent(s) (parent {CONVERSATION}):\n[{{"role":"Tester","type":"self","conversationId":"c",'
        '"transcript":"file:///t","state":"running","stateDetail":"thinking","lastStepTime":"2026-12-12T09:00:00Z"}]']),
    'subagent kill': (agy.parse_subagents_killed, agy.build_subagents_killed, [
        'No active subagents to kill.',
        'Successfully killed 2 subagent(s) and their descendants.\nKilled roles: Tester, Reviewer']),
    'define': (agy.parse_defined, agy.build_defined, [
        'Subagent "api-tester" defined successfully. It can now be invoked via invoke_subagent.']),
    'resources': (agy.parse_resources, lambda items: agy.build_resources('docs', items), [
        'MCP server docs does not have any resources',
        '[{"uri":"a://1","name":"One","description":"First","mimeType":"text/plain"},\n{"uri":"a://2"}]']),
    'resource': (agy.parse_resource, lambda pieces: agy.build_resource('docs', 'docs://index', pieces), [
        'No content returned for resource URI docs://index from MCP server docs',
        '[{"uri":"a://1","text":{"text":"{\\"k\\": 1}","mimeType":"application/json"}},\n'
        '{"uri":"a://2","text":{"text":"[Resource offloaded to file:///r.png]","mimeType":"text/plain"}}]']),
    'schedule': (agy.parse_scheduled, agy.build_scheduled, [
        BACKGROUND, f'Scheduled timer of 1h 5m (task "{TASK}") has expired.', 'Wait cancelled.',
        f'Wait cancelled (task {TASK} has already finished).',
        'Timer cancelled early: its early-termination condition (any) was met by a message from Tester.',
        'Timer cancelled early: its early-termination condition (CI (main)\nis green) was met by a message from Tester.',
        'Cron schedule triggered (iteration 3).', 'Cron schedule cancelled after 4 iterations.',
        'Cron schedule completed after reaching its maximum of 5 iterations.']),
    'memory read': (agy.parse_memory_read, agy.build_memory_read, [
        '{"scope":"project","path":"topics/a.md","etag":"e1","pinned":false,"type":"gotcha","description":"How a works",'
        '"updated":"2026-12-12","size_bytes":4,"line_count":1,"content":"é\\n"}']),
    'memory write': (agy.parse_memory_write, agy.build_memory_write, [
        '{"scope":"global","path":"preferences.md","op":"update","etag":"e2","size_bytes":9,"line_count":2,"max_bytes":3072,'
        '"max_lines":60,"added_lines":1,"removed_lines":0,"index_hint":"Consider adding a link."}']),
    'memory delete': (agy.parse_memory_delete, agy.build_memory_delete, [
        '{"scope":"project","path":"topics/a.md","deleted":true}']),
    'memory search': (agy.parse_memory_search, agy.build_memory_search, [
        '{"results":[]}',
        '{"results":[{"scope":"project","path":"topics/a.md","type":"gotcha","description":"How a works","snippet":"a…",'
        '"score":1.5}]}']),
    'workflow': (agy.parse_workflow, agy.build_workflow, [
        'Workflow completed.', 'Workflow "fan out" completed.\nOutput:\nLogs:\nprinted',
        'Workflow completed.\nThe workflow made 3 tool calls (read_file ×3): 0 failed, 1 denied.\nLogs:\n- [phase] Review\n'
        '- two\nlines\nOutput:\nok']),
    'goal reminder': (agy.parse_goal_reminder, agy.build_goal_reminder, [
        agy.build_goal_reminder(agy.GoalReminder('Port it.\n\nOriginal request: keep tests', '1h 5m', 3))]),
    'envelope': (agy.parse_envelope, agy.build_envelope, [
        f'[Message] timestamp=2026-12-12T09:00:00Z sender={TASK} priority=MESSAGE_PRIORITY_HIGH content=a priority=b content=c',
        '[Message] sender=Parent Agent priority=MESSAGE_PRIORITY_NORMAL content=two\nlines',
        '[Message] sender=system content=a priority=b content=c']),
}


class NativeTexts(unittest.TestCase):
    def test_every_native_text_round_trips(self):
        """A conversation read and written back keeps each tool's text; one lost character would only show to the model."""
        for name, (parse, build, texts) in ROUND_TRIPS.items():
            for text in texts:
                with self.subTest(name, text=text[:60]):
                    parsed = parse(text)
                    self.assertIsNotNone(parsed)
                    self.assertEqual(build(parsed), text)

    def test_unknown_text_is_not_parsed(self):
        """A reader keeps text it doesn't know as it is; a parser that guessed would drop part of it unseen."""
        for name, (parse, _, texts) in ROUND_TRIPS.items():
            for text in ('', 'Something else happened.', 'note: ' + texts[0]):
                with self.subTest(name, text=text[:60]):
                    self.assertIsNone(parse(text))

    def test_malformed_text_never_raises(self):
        """One damaged result must not stop a whole conversation from being read; it is kept as it is instead."""
        readers = [parse for parse, _, _ in ROUND_TRIPS.values()] + [
            agy.parse_mcp, agy.parse_system_message, agy.parse_article, agy.parse_expansion, agy.parse_settings_change,
            agy.parse_sleep, agy.parse_units, agy.cron_in_words, agy.parse_memory_error, agy.split_result_prefix,
            lambda text: agy.parse_answers(text, [['A']]),
            lambda text: agy.read_step('run_command', StepText(ERROR, text, text))]
        damage = (
            lambda text: re.sub(r'\d+', '9' * 4_400, text), lambda text: re.sub(r'\d+', '9' * 309, text),
            lambda text: re.sub(r'\d', '1..0', text), lambda text: text.replace('"', '"\\U00110000', 1),
            lambda text: text.replace('"', '"\\ud800', 1), lambda text: text.replace(':"', ':"\\ud800', 1),
            lambda text: re.sub(r':"[^"]*"', ':42', text), lambda text: re.sub(r':"[^"]*"', ':null', text),
            lambda text: re.sub(r':"[^"]*"', ':[{}]', text), lambda text: re.sub(r':(\d|true|false|\[|\{)', ':"x"', text),
            lambda text: re.sub(r'\{"', '[{"', text), lambda text: text.replace('[', '[' * 100_000, 1),
            lambda text: text[:len(text) // 2], lambda text: text[len(text) // 2:])
        native = [text for _, _, texts in ROUND_TRIPS.values() for text in texts] + [
            'sleep 5', '5 9 * * *', '1h 5m', 'A1: A', agy.build_settings_change([('a', 'b', 'c')])]
        for number, change in enumerate(damage):
            for text in native:
                broken = change(text)
                for read in readers:
                    with self.subTest(damage=number, text=text[:50]):
                        self.store(read(broken))
        for parse, build, texts in ROUND_TRIPS.values():
            for text in texts:
                # Python reads digits of other scripts as numbers, and would write them back as different text.
                wide = re.sub('[0-9]', '５', text)
                if (parsed := parse(wide)) is not None:
                    self.assertEqual(build(parsed), wide)
                for change in damage:
                    if (parsed := parse(change(text))) is not None:
                        build(parsed)

    def store(self, found):
        """Encode what a parser found, as the transcript does. `repr` would hide half a surrogate pair, which can't be."""
        def plain(value):
            if is_dataclass(value):
                return {each.name: plain(getattr(value, each.name)) for each in fields(value)}
            return [plain(each) for each in value] if isinstance(value, (list, tuple)) else value
        json.dumps(plain(found), ensure_ascii=False).encode()

    def test_go_spellings(self):
        """IDs and durations are in Go's `%q` and `Duration` forms, which Python's repr and timedelta nearly match."""
        for text, quoted in (('a"b\\c', r'"a\"b\\c"'), ('tab\tnul\0é\u2028', r'"tab\tnul\x00é\u2028"')):
            self.assertEqual(agy.go_quote(text), quoted)
            self.assertEqual(agy.go_unquote(quoted), text)
        for ms, text in ((180_000, '3m0s'), (3_600_000, '1h0m0s'), (2_500, '2.5s'), (100, '100ms'), (0, '0s')):
            self.assertEqual(agy.go_duration(ms), text)
            self.assertEqual(agy.parse_go_duration(text), ms)
        self.assertIsNone(agy.parse_go_duration('soon'))
        for quoted in (r'"\U00110000"', r'"\ud800"', r'"\xff"', r'"\q"'):
            self.assertIsNone(agy.parse_task_input(f'Input sent to task {quoted}.'))

    def test_lines_added_before_a_result_are_split_off(self):
        """Any tool's result can start with a hook notice and a duration, which would hide its own form from the parser."""
        notice = agy.HOOK_CHANGED_ARGS + ' Changed: CommandLine.'
        text = f'{notice}\n\nDuration: 12s\nCommand exited with code 0.\n\nCommand output:\nDuration: 3s\nmine'
        shell = agy.parse_shell(text)
        self.assertEqual((shell.output, shell.prefix.duration_ms, shell.prefix.hook_notices),
                         ('Duration: 3s\nmine', 12_000, (notice,)))
        self.assertEqual(agy.build_shell(shell), text)


class Interruptions(unittest.TestCase):
    def test_every_interruption_wording_is_recognised(self):
        """A cancel, refusal or timeout read as an ordinary failure tells the next model the tool is broken."""
        hook = 'tool call denied by pre-tool hook: '
        plan = 'Plan mode is on, and edit_file changes the workspace. Plan mode is read-only: finish the plan.'
        reserved = 'It is reserved for plugin "vault". Only the following commands may access it, via run_command: vault.'
        policy = "CRITICAL: The command 'x' violates the current security policy. You MUST NOT attempt to bypass it."
        cases = (
            (CANCELED, '', Interruption('cancelled', 'user')),
            (CANCELED, 'Step was canceled: battle mode ended', Interruption('cancelled', reason='battle mode ended')),
            (INTERRUPTED, '', Interruption('cancelled', 'harness', 'Step was interrupted due to server shutdown')),
            (ERROR, 'tool execution aborted', Interruption('cancelled')),
            (ERROR, 'user cancelled ask_question', Interruption('cancelled', 'user', started=True)),
            (ERROR, f'user denied permission to run command:\nrm a\nrm b\n{DENIED}', Interruption('rejected', 'user', started=False)),
            (ERROR, 'User denied permission for read_file.', Interruption('rejected', 'user', started=False)),
            (ERROR, f'user denied permission for read_file(/etc/hosts)\n{DENIED}', Interruption('rejected', 'user', started=False)),
            (ERROR, f'user denied permission for running this workflow script:\nrm a\n{DENIED}',
             Interruption('rejected', 'user', started=False)),
            (ERROR, 'user denied permission to run command:\nrm a\nThe following instruction was provided by the user as an '
                    'alternative: use git rm\nand commit', Interruption('rejected', 'user', feedback='use git rm\nand commit', started=False)),
            (ERROR, 'user denied permission for mcp(docs/find). The following instruction was provided by the user as an '
                    'alternative: later', Interruption('rejected', 'user', feedback='later', started=False)),
            (ERROR, 'user reviewed the command and decided not to run it, check with the user to continue',
             Interruption('rejected', 'user', started=False)),
            (ERROR, 'User rejected this step for execution.', Interruption('rejected', 'user', started=False)),
            (ERROR, hook + 'no pushes', Interruption('blocked', 'hook', 'no pushes', started=False)),
            (ERROR, 'T' + hook[1:] + 'no pushes', Interruption('blocked', 'hook', 'no pushes', started=False)),
            (ERROR, hook, Interruption('blocked', 'hook', None, started=False)),
            (ERROR, hook + 'no reason provided', Interruption('blocked', 'hook', None, started=False)),
            (ERROR, hook + 'no reason provided by hook "guard"',
             Interruption('blocked', 'hook', 'no reason provided by hook "guard"', started=False)),
            (ERROR, hook + plan, Interruption('blocked', 'harness', plan, started=False)),
            (ERROR, hook + 'Blocked by Proctor: no', Interruption('blocked', 'safety', 'Blocked by Proctor: no', started=False)),
            (ERROR, f'Permission denied for read_file(/a. b). {reserved}', Interruption('blocked', 'plugin', reserved, started=False)),
            (ERROR, 'Permission denied for command(git push)', Interruption('blocked', 'rule', started=False)),
            (ERROR, 'Permission denied for read_url(https://x.test). Your organization blocks it.',
             Interruption('blocked', 'rule', 'Your organization blocks it.', started=False)),
            (ERROR, policy, Interruption('blocked', 'rule', policy, started=False)),
            (ERROR, 'permission prompt for "command" of "git push" timed out', Interruption('timed_out', 'harness', started=False)),
            (ERROR, "Permission prompt for action 'command' on target 'git push' timed out waiting for user response after 600s; "
                    'the user did not respond, which is not an explicit denial.',
             Interruption('timed_out', 'harness', started=False, timeout_ms=600_000)),
            (ERROR, 'MCP tool call to server "docs" timed out after 3m0s: context deadline exceeded',
             Interruption('timed_out', 'harness', started=True, timeout_ms=180_000)),
            (ERROR, 'Failure in MCP tool execution: MCP tool call to server "docs" timed out after 1.5s',
             Interruption('timed_out', 'harness', started=True, timeout_ms=1_500)),
            (ERROR, 'accessing file timed out', Interruption('timed_out', 'harness', started=True, timeout_ms=10_000)),
            (ERROR, 'image search failed: context deadline exceeded',
             Interruption('timed_out', 'harness', started=True, timeout_ms=20_000)),
        )
        for status, error, expected in cases:
            with self.subTest(error=error[:70], status=status):
                self.assertEqual(agy.parse_interruption(status, error), expected)
                self.assertEqual(agy.parse_interruption(status, f'Encountered error in tool execution: {error}' if error else ''),
                                 expected)

    def test_an_ordinary_failure_is_not_an_interruption(self):
        """A tool's own error can mention a timeout or a denial; calling it an interruption would drop its text."""
        for status, error in ((DONE, ''), (INVALID, 'unknown tool: "x" — check spelling'), (ERROR, 'file does not exist'),
                              (ERROR, 'request to api.test timed out after 30 seconds'), (ERROR, 'open /x: permission denied')):
            with self.subTest(error=error):
                self.assertEqual(agy.read_step('read_file', StepText(status, '', error)), StepReading(None, '', error))

    def test_a_written_interruption_reads_back(self):
        """The writer's stored form must be one Antigravity words itself, or a resumed model sees an empty result."""
        cases = (
            ('run_command', Interruption('cancelled', started=True), {'output': 'half\n'}),
            ('run_command', Interruption('cancelled', reason='budget exhausted', started=True), {'output': 'half\nmore'}),
            # A reason can be worded like another kind of interruption.
            ('run_command', Interruption('cancelled', reason='Permission denied for command(make)', started=True),
             {'output': 'half'}),
            ('run_command', Interruption('cancelled', reason='Permission denied for command(make)'), {}),
            ('read_file', Interruption('cancelled', 'user'), {}),
            ('read_file', Interruption('cancelled', reason='the model was switched'), {}),
            ('read_file', Interruption('cancelled', 'harness', 'Step was interrupted due to server shutdown'), {}),
            ('run_command', Interruption('cancelled', 'harness', 'Step was interrupted due to server shutdown'), {}),
            ('run_command', Interruption('cancelled', 'harness', 'Step was interrupted due to server shutdown'),
             {'output': 'Command output:\nhalf'}),
            ('ask_question', Interruption('cancelled', 'user', started=True), {}),
            ('run_command', Interruption('rejected', 'user', started=False), {'target': 'git push'}),
            ('run_command', Interruption('rejected', 'user', started=False), {}),
            ('run_command', Interruption('rejected', 'user', feedback='wait', started=False), {}),
            ('edit_file', Interruption('rejected', 'user', feedback='not here', started=False), {'target': '/a.py'}),
            ('schedule', Interruption('rejected', 'user', feedback='later', started=False), {}),
            ('run_command', Interruption('blocked', 'hook', 'no pushes', started=False), {'target': 'git push'}),
            ('run_command', Interruption('blocked', 'hook', None, started=False), {'target': 'git push'}),
            ('run_command', Interruption('blocked', 'hook', 'no reason provided by hook "guard"', started=False), {}),
            ('read_file', Interruption('blocked', 'rule', 'Not allowed.', started=False), {'target': '/a.b c. d'}),
            ('mcp_docs_find', Interruption('blocked', 'rule', 'Not allowed.', started=False), {}),
            ('mcp_docs_find', Interruption('timed_out', 'harness', started=True, timeout_ms=180_000), {'server': 'docs'}),
            ('mcp_docs_find', Interruption('timed_out', 'harness', started=True, timeout_ms=180_000),
             {'server': 'docs', 'output': 'partial'}),
            ('call_mcp_tool', Interruption('timed_out', 'harness', started=True, timeout_ms=90_500), {'server': 'docs'}),
            ('search_web', Interruption('timed_out', 'harness', started=True, timeout_ms=30_000), {'output': 'partial'}),
            ('edit_file', Interruption('blocked', 'hook', 'undo that', started=False), {'output': 'partial'}),
            ('read_file', Interruption('rejected', 'user', started=False), {'output': 'partial'}),
            ('ask_question', Interruption('cancelled', 'user', started=True), {'output': 'A1: Yes'}),
            ('read_file', Interruption('timed_out', 'harness', started=True, timeout_ms=10_000), {}),
            ('read_file', Interruption('timed_out', 'harness', started=True, timeout_ms=60_000), {}),
            ('search_web', Interruption('timed_out', 'harness', started=True, timeout_ms=1_500), {}),
            ('edit_file', Interruption('timed_out', 'harness', started=True), {}),
            ('run_command', Interruption('timed_out', 'harness', started=False), {'target': 'git push'}),
            ('run_command', Interruption('timed_out', 'harness', started=False, timeout_ms=600_000),
             {'target': "echo ' timed out waiting for user response after 5s; '"}),
        )
        for tool, record, given in cases:
            with self.subTest(tool=tool, kind=record.kind):
                step = agy.build_interruption(record, tool, **given)
                self.assertEqual(agy.read_step(tool, step), StepReading(record, given.get('output', '')))
                if tool == 'run_command':  # a command's result is what says it was cut short
                    self.assertTrue(step.result or step.error)
        empty_hook = agy.build_interruption(Interruption('blocked', 'hook', None, started=False), 'run_command')
        self.assertEqual(empty_hook.error, 'tool call denied by pre-tool hook: no reason provided')

    def test_a_command_past_its_limit_keeps_its_output(self):
        """Antigravity counts this as a normal result; written as an error, the command's partial output would be lost."""
        step = agy.build_interruption(Interruption('timed_out', 'harness', started=True, timeout_ms=2_500), 'run_command',
                                      target='make', output='half\n')
        shell = agy.parse_shell(step.result)
        self.assertEqual((step.status, step.error, shell.state, shell.output, shell.timeout_ms),
                         (DONE, '', 'timed_out', 'half\n', 2_500))

    def test_a_cancelled_commands_envelope_is_not_output(self):
        """A background command can finish or time out as it is cancelled, leaving a whole result under a cancelled step."""
        for text in ROUND_TRIPS['shell'][2]:
            with self.subTest(text=text[:60]):
                reading = agy.read_step('run_command', StepText(CANCELED, text))
                self.assertEqual(reading, StepReading(Interruption('cancelled', 'user'), agy.parse_shell(text).output))
        self.assertEqual(agy.read_step('run_command', StepText(CANCELED, 'bare words')).output, 'bare words')

    def test_a_rejection_is_worded_for_the_model(self):
        """Antigravity words a rejection twice; only the form that starts in lower case reaches the model, with its advice."""
        refused = Interruption('rejected', 'user')
        told = Interruption('rejected', 'user', feedback='use git rm')
        advice = 'The following instruction was provided by the user as an alternative: use git rm'
        for record, tool, target, error in (
                (refused, 'run_command', 'rm a', f'user denied permission to run command:\nrm a\n{DENIED}'),
                (told, 'run_command', 'rm a', f'user denied permission to run command:\nrm a\n{advice}'),
                (refused, 'run_command', '', f'user denied permission to run command:\n\n{DENIED}'),
                (refused, 'mcp_docs_find', 'docs/find', f'user denied permission for mcp(docs/find)\n{DENIED}'),
                (told, 'edit_file', '/a.py', f'user denied permission for write_file(/a.py). {advice}'),
                (refused, 'schedule', '', f'user denied permission for schedule\n{DENIED}'),
                (told, 'schedule', '', f'user denied permission for schedule. {advice}')):
            with self.subTest(tool=tool, feedback=record.feedback):
                self.assertEqual(agy.build_interruption(record, tool, target=target), StepText(ERROR, error=error))


class Shells(unittest.TestCase):
    def test_a_commands_state_is_read_apart_from_its_output(self):
        """The output is what another harness shows as the command's own words; a status line in it would be a lie."""
        shells = [agy.parse_shell(text) for text in ROUND_TRIPS['shell'][2]]
        self.assertEqual(
            [(shell.state, shell.exit_code, shell.timeout_ms, shell.output) for shell in shells],
            [('running', None, None, 'starting\n<truncated 4 lines>\nready'), ('completed', 0, None, ''),
             ('completed', 2, None, 'line one\n\nCommand output:\nits own words\n'), ('completed', 0, None, 'built'),
             ('completed', 1, None, 'Operation not permitted'), ('killed', None, None, 'half of it'),
             ('timed_out', None, 2_500, ''), ('timed_out', None, 120_000, 'still going'), ('failed', None, None, ''),
             ('completed', 0, None, 'first\n<truncated 80 of 99 bytes from the middle of the output>\nlast')])
        self.assertEqual(shells[8].error, 'fork/exec /bin/zsh: no such file. Try again')
        self.assertEqual(shells[0].background, Background(TASK, LOG, shells[0].output))

    def test_output_over_a_limit_is_cut_in_antigravitys_form(self):
        """Cutting by bytes can split a character, and wrong counts would send the model to read the wrong part."""
        self.assertEqual(agy.cut_output('é' * 5, 10), 'é' * 5)
        self.assertEqual(agy.parse_cut(agy.cut_output('é' * 50, 10, '/out.txt')), Cut('éé', 'éé', 92, 100, '/out.txt'))

    def test_only_an_exact_sleep_or_clock_command_is_special(self):
        """A compound command read as a pause would lose everything else it did."""
        self.assertEqual([agy.parse_sleep(command) for command in (
            'sleep 5', 'sleep 0.5', 'sleep 5m', 'sleep 5 && make', ' sleep 5', 'sleep 5\n', 'sleep ５', 'sleep 0.0001')],
            [5_000, 500, *[None] * 6])
        self.assertEqual([agy.build_sleep(ms) for ms in (5_000, 500)], ['sleep 5', 'sleep 0.5'])
        clock = agy.CURRENT_TIME_COMMAND
        self.assertEqual(agy.parse_current_time(clock, agy.build_current_time('2026-12-12 09:00:00 UTC')),
                         '2026-12-12 09:00:00 UTC')
        self.assertEqual(agy.build_current_time('2026-12-12 09:00:00'), '2026-12-12 09:00:00 UTC\n')
        for output in ('date: illegal option', '9999-92-89 88:88:90 UTC', '2026-02-29 09:00:00 UTC', '2026-12-12 09:00:0５ UTC'):
            self.assertIsNone(agy.parse_current_time(clock, output))
        self.assertIsNone(agy.parse_current_time(clock + ' && ls', '2026-12-12 09:00:00 UTC'))

    def test_built_commands_quote_their_arguments(self):
        """These commands stand for calls that had no shell, so a space or quote in a path must not split it."""
        path = "/my repo/it's"
        self.assertEqual(agy.command_in(None, 'ls'), 'ls')
        for command, words in (
                (agy.command_in(path, 'ls'), ['cd', path, '&&', 'ls']),
                (agy.worktree_add(path, 'b'), ['git', 'worktree', 'add', path, '-b', 'b']),
                (agy.worktree_remove(path, 'b', force=True),
                 ['git', 'worktree', 'remove', '--force', path, '&&', 'git', 'branch', '-D', 'b']),
                (agy.delete_command(path), ['rm', '--', path]), (agy.move_command(path, 'b'), ['mv', '--', path, 'b']),
                (agy.legacy_command('grep_search', {'SearchPath': path, 'Query': '-x', 'MatchPerLine': True,
                                                    'CaseInsensitive': True, 'Includes': ['*.go', '!**/vendor/*']}),
                 ['rg', '-n', '-i', '-F', '-g', '*.go', '-g', '!**/vendor/*', '--', '-x', path]),
                (agy.legacy_command('find_by_name', {'SearchDirectory': path, 'Pattern': '*a*', 'Type': 'file', 'MaxDepth': 2,
                                                     'Extensions': ['py', 'ts'], 'Excludes': ['build']}),
                 ['find', path, '-maxdepth', '2', '-type', 'f', '-name', '*a*', '(', '-name', '*.py', '-o', '-name', '*.ts', ')',
                  '-not', '-name', 'build']),
                (agy.legacy_command('list_dir', {'DirectoryPath': path}), ['ls', '-la', '--', path]),
                (agy.legacy_command('sed_file', {'target_file': path, 'expressions': ['s/a b/c/', '2d']}),
                 ['sed', '-i', '-e', 's/a b/c/', '-e', '2d', '--', path])):
            with self.subTest(command=command):
                self.assertEqual(shlex.split(command), words)
        self.assertEqual(agy.legacy_command('sed_file', {'target_file': '/a', 'expressions': ['10r new'],
                                                         'file_content': {'new': "it's"}}),
                         "sed -i -e '10r '<(printf %s 'it'\"'\"'s') -- /a")
        self.assertIsNone(agy.legacy_command('run_command', {}))
        for tool, args in (('grep_search', {'Query': 'x'}), ('grep_search', {'Query': 'x', 'SearchPath': '/', 'Includes': '*.go'}),
                           ('find_by_name', {'SearchDirectory': '/', 'MaxDepth': '2; rm'}), ('list_dir', {'DirectoryPath': 1}),
                           ('sed_file', {'target_file': '/a', 'expressions': ['1r x'], 'file_content': {'x': 1}})):
            self.assertIsNone(agy.legacy_command(tool, args))


class Tasks(unittest.TestCase):
    def test_killing_a_finished_task_is_not_a_kill(self):
        """1.5.29 made this a normal result where older versions failed; both must say the task had already ended."""
        for text, killed, status in (
                (f'Task "{TASK}" cancelled.', True, None),
                (f'Task "{TASK}" is not running (status: DONE); nothing to kill.', False, 'DONE'),
                (f'cannot kill task "{TASK}": task is not running (status: CANCELED)', False, 'CANCELED')):
            with self.subTest(text=text):
                kill = agy.parse_task_kill(text)
                self.assertEqual((kill.task_id, kill.killed, kill.status), (TASK, killed, status))
        self.assertIsNone(agy.parse_task_kill(f'cannot send_input task "{TASK}": task is not running (status: DONE)'))

    def test_schedules_are_listed_as_antigravity_lists_them(self):
        """A converted schedule list must look like the tool's own rows, and read back as schedules, not as tasks."""
        rows = (agy.cron_row(TASK, '*/5 * * * *', 'check, Prompt: twice'), agy.timer_row('t/task-2', 3_900, 'wake up'))
        listed = agy.parse_task_list(agy.build_task_list((*rows, TaskRow('t/task-3', 'run_command', description='Cron: x, Prompt: y'))))
        self.assertEqual([agy.parse_schedule_row(row) for row in listed],
                         [('cron', '*/5 * * * *', 'check, Prompt: twice'), ('timer', '1h 5m', 'wake up'), None])
        self.assertTrue(agy.lists_schedules({'Action': 'list', **agy.SCHEDULES_ONLY}))
        self.assertFalse(agy.lists_schedules({'Action': 'list'}))

    def test_a_failed_spawn_names_the_agents_it_started(self):
        """Those subagents are running; an error that hid them would leave their later messages unexplained."""
        error = 'unknown type (try "self") (already started subagents: Tester, Reviewer)'
        self.assertEqual(agy.parse_partly_done(error), ('unknown type (try "self")', ('Tester', 'Reviewer')))
        self.assertIsNone(agy.parse_partly_done('unknown type'))

    def test_times_in_antigravitys_words(self):
        """A schedule's delay and cron words are rebuilt from numbers, so a wrong one names a time nobody set."""
        for seconds, text in ((90_061, '1d 1h 1m 1s'), (3_600, '1h'), (0, '0s')):
            self.assertEqual(agy.duration_in_units(seconds), text)
            self.assertEqual(agy.parse_units(text), seconds)
        for cron, words in (
                ('* * * * *', 'every minute'), ('*/5 * * * *', 'every 5 minutes'), ('0 * * * *', 'every hour'),
                ('7 * * * *', 'every hour at minute 7'), ('0 */2 * * *', 'every 2 hours'), ('5 9 * * *', 'daily at 09:05'),
                ('0 9 * * 1', '0 9 * * 1'), ('1,2 9 * * *', '1,2 9 * * *')):
            self.assertEqual(agy.cron_in_words(cron), words)


class Files(unittest.TestCase):
    def test_a_files_text_loses_only_its_line_numbers(self):
        """A read cut by size can start inside a line and end inside a line number, where stripping is easy to get wrong."""
        reads = [agy.parse_file(text) for text in ROUND_TRIPS['read'][2]]
        self.assertEqual(
            [(read.content, read.first_line, read.final_newline) for read in reads],
            [('', None, True), ('a\n\n4: not a number', None, True), ('nine\nten\neleven', None, True), ('x', None, False),
             ('one\ntwo', 1, True), ('of line eight\nnine\nte', 8, True), ('of line eight\n', 8, True),
             ('', 1, True), ('ten\neleve', 10, True), ('of li', None, True), ('leven\ntwelve', 11, False)])
        self.assertTrue(reads[0].empty)
        for body in ('b', '2', ''):
            self.assertIsNone(agy.parse_file(f'Showing lines 1-2 of 2\n1: a\n{body}'))

    def test_a_cut_read_is_rebuilt_from_its_byte_counts(self):
        """Without `resumed`, the counts have to say whether a read starts inside a line, which they do for most reads."""
        for text in ROUND_TRIPS['read'][2][4:]:
            read = agy.parse_file(text)
            if '\n0: ten' in text:
                continue  # it starts inside a line's number, which the counts can't tell from inside the line
            with self.subTest(text=text[:70]):
                self.assertEqual(agy.build_file(replace(read, resumed=None)), text)

    def test_a_byte_read_is_rebuilt_exactly_or_left_raw(self):
        """A read can start and end anywhere in a line's number; rebuilt from a guess, a replay would show other bytes."""
        numbered = '9: foo\n10: 1\n11: \n12: foo'
        size, raw = len(numbered), 0
        for start in range(size):
            for end in range(start + 1, size + 1):
                cut = '' if end == size else (
                    f', truncated at the {end - start}-byte limit. To read the rest of this line range, call this tool again '
                    f'with the same StartLine and EndLine and ByteOffset={end}')
                text = (f'Partial read (lines 9-12 of 40). Showing bytes {start}-{end} of {size} in this line range{cut}.\n'
                        f'{numbered[start:end]}')
                read = agy.parse_file(text)
                raw += read is None
                with self.subTest(shown=numbered[start:end]):
                    if read:
                        self.assertEqual(agy.build_file(read), text)
                    else:
                        self.assertTrue(start and cut)
        self.assertLess(raw, size * size // 10)

    def test_a_writes_outcome_comes_from_its_payload(self):
        """Antigravity says `Created file.` for every write, so the text alone would call each one a new file."""
        self.assertEqual([agy.write_outcome(kind, append=append, overwrite=overwrite) for kind, append, overwrite in (
            (agy.EDIT_CREATE, False, True), (agy.EDIT_CREATE, True, False), (agy.EDIT_OVERWRITE, False, True),
            (agy.EDIT_OVERWRITE, True, False), (None, False, False), (None, True, False))],
            ['created', 'created', 'updated', 'appended', 'created', 'appended'])

    def test_hunks_are_cut_from_a_whole_file_diff(self):
        """The payload's diff holds every line of the file; another harness patches by these numbers."""
        same = [(3, str(number)) for number in range(1, 21)]
        lines = [*same[:4], (2, 'old'), (1, 'new'), (1, 'more'), *same[5:15], *same[16:]]
        lines.insert(4 + 3 + 10, (2, '16'))
        self.assertEqual(agy.diff_hunks(lines), (
            Hunk(2, 7, 2, 8, (' 2', ' 3', ' 4', '-old', '+new', '+more', ' 6', ' 7', ' 8')),
            Hunk(13, 7, 14, 6, (' 13', ' 14', ' 15', '-16', ' 17', ' 18', ' 19'))))
        self.assertEqual(agy.diff_hunks([(1, 'a'), (1, 'b')]), (Hunk(0, 0, 1, 2, ('+a', '+b')),))
        self.assertEqual(agy.diff_hunks(same), ())


class Questions(unittest.TestCase):
    def test_answers_are_told_from_typed_words(self):
        """The text joins picks and typed words with commas, and an option can hold a comma too."""
        options = (['Yes', 'Yes, but later', 'No'], ['A', 'B'], ['A', 'B'], ['A', 'B'])
        text = 'A1: Yes, but later\nA2: A, B\nA3: User Skipped\nA4: B, then maybe\nA5: no'
        answers = agy.parse_answers(text, options)
        self.assertEqual(answers, (Answer(('Yes, but later',)), Answer(('A', 'B')), Answer(skipped=True),
                                   Answer(('B',), 'then maybe\nA5: no')))
        self.assertEqual(agy.build_answers(answers), text)
        self.assertIsNone(agy.parse_answers('A1: Yes', options))
        self.assertIsNone(agy.parse_answers(agy.ASK_TIMEOUT, options))

    def test_typed_words_that_quote_an_ending_stay_an_answer(self):
        """The words for a timeout and a follow-up stand behind the answers, where a typed answer can hold them too."""
        more = 'The user asked for more questions before you proceed.'
        for typed in (f'see\n\n{agy.ASK_TIMEOUT} I was away', f'see\n\n{more} Why?', f'see {more}', 'A1 has no answer yet.'):
            for asked in (agy.Asked('answered', (Answer((), typed),)), agy.Asked('timeout', (Answer((), typed),)),
                          agy.Asked('follow_up', (Answer((), typed),), 'so, why?')):
                with self.subTest(typed=typed, outcome=asked.outcome):
                    self.assertEqual(agy.parse_asked(agy.build_asked(asked), [['Yes']]), asked)
        # Only what stands behind the last answer ends the result, and only a question that was left is open.
        quoted = agy.Asked('timeout', (Answer((), f'see\n\n{more}\nThey also wrote: so'), Answer(('S',))))
        self.assertEqual(agy.parse_asked(agy.build_asked(quoted), [['Yes'], ['S']]), quoted)
        self.assertIsNone(agy.parse_asked('A1: Yes\nA2 has no answer yet.', [['Yes'], ['S']]))

    def test_no_reading_of_a_question_s_result_leaves_text_out(self):
        """Typed words can hold a line that stands for an open question. What followed it was dropped, and nothing said so."""
        options, line = [['Yes'], ['S']], 'A2 has no answer yet.'
        for typed in (f'First\n{line}\nimportant tail', f'First\n{line}\n\nimportant tail', 'Yes, '):
            for outcome in ('timeout', 'follow_up'):
                with self.subTest(typed=typed, outcome=outcome):
                    asked = agy.Asked(outcome, (Answer((), typed), None))
                    self.assertEqual(agy.parse_asked(agy.build_asked(asked), options), asked)
        answered = agy.Asked('answered', (Answer((), f'x\n{line}\nA3: y'), Answer(('S',)), Answer((), 'z')))
        self.assertEqual(agy.parse_asked(agy.build_asked(answered), [*options, []]), answered)
        # These can be read in two ways. Every word is in either.
        for typed in (f'First\n{line}\n\n{agy.ASK_TIMEOUT}\ntail', f'First\nA2: S\n{line}',
                      f'First\n{line}\n\nThe result also said:\ntail'):
            with self.subTest(typed=typed):
                text = agy.build_asked(agy.Asked('timeout', (Answer((), typed), None)))
                found = agy.parse_asked(text, options)
                self.assertEqual(agy.build_asked(found) if found else text, text)


class Services(unittest.TestCase):
    def test_mcp_names_split_at_a_known_server(self):
        """A server or tool can hold `_`, so splitting at the first one would call the wrong server."""
        servers = ('docs', 'docs_internal', 'my.server')
        self.assertEqual([agy.parse_mcp_name(name, servers) for name in (
            'mcp_docs_internal_find_page', 'mcp_docs_find', 'mcp_my_server_run', 'mcp_other_do_it', 'read_file')],
            [('docs_internal', 'find_page'), ('docs', 'find'), ('my.server', 'run'), ('other', 'do_it'), None])
        self.assertEqual(agy.mcp_tool_name('my.server', 'run it'), 'mcp_my_server_run_it')
        self.assertEqual(agy.mcp_tool_name('docs', 'find', skip_prefix=True), 'find')
        self.assertEqual(len(agy.mcp_tool_name('docs', 'x' * 90)), 64)

    def test_mcp_results_keep_text_and_files_in_order(self):
        """Antigravity joins a server's items into one text, where its notes about saved files mark each media item."""
        image = McpItem(uri='file:///media_0.png')
        result = McpText(items=(McpItem('before\n\nit'), image, McpItem('after')))
        step = agy.build_mcp(result)
        self.assertEqual(step, StepText(DONE, 'before\n\nit\n[Resource offloaded to file:///media_0.png]\nafter'))
        self.assertEqual(agy.parse_mcp(step.result), result)
        self.assertEqual(agy.parse_mcp('The output was large and was saved to: file:///out.txt'), McpText(saved_uri='file:///out.txt'))
        self.assertEqual(agy.parse_mcp(BACKGROUND).outcome, 'backgrounded')
        self.assertEqual(agy.parse_mcp(''), McpText())

    def test_mcp_errors_say_who_failed(self):
        """Antigravity stores a server's error and a failed call alike, and its on-screen words are not the server's."""
        error = McpText('tool_error', (McpItem('no such page'),))
        self.assertEqual(agy.build_mcp(error), StepText(ERROR, error='no such page'))
        for text, expected in (
                ('no such page', error), ('Error in MCP tool execution: no such page', error),
                ('Failure in MCP tool execution: no such page', McpText('error', (McpItem('no such page'),))),
                ('calling "tools/call": EOF', McpText('error', (McpItem('calling "tools/call": EOF'),)))):
            with self.subTest(text=text):
                self.assertEqual(agy.parse_mcp('', text), expected)

    def test_a_searchs_sites_fit_one_argument(self):
        """Antigravity's `domain` takes one site; the rest go into the query, or the search would ignore them."""
        self.assertEqual(agy.search_query('x', ['a.com']), ('x', 'a.com'))
        self.assertEqual(agy.search_query('x', ['a.com', 'b.com'], ['c.com']), ('x (site:a.com OR site:b.com) -site:c.com', None))

    def test_spawned_accepts_pretty_printed_and_compact_json(self):
        """Antigravity 1.5.30 pretty-prints invoke_subagent JSON across multiple lines, while older paths emit one line per row."""
        pretty_one = (
            'Created the following subagent:\n'
            '{\n'
            '  "conversationId":  "sub-1",\n'
            '  "logAbsoluteUri":  "file:///logs/sub-1.jsonl",\n'
            '  "workspaceUris":  [\n'
            '    "file:///work/a",\n'
            '    "file:///work/b"\n'
            '  ]\n'
            '}\n'
            'The subagent will send you a message when it has completed its task or requires guidance. '
            'There is no need to poll for its response.'
        )
        self.assertEqual(
            agy.parse_spawned(pretty_one),
            (agy.Spawned('sub-1', 'file:///logs/sub-1.jsonl', ('file:///work/a', 'file:///work/b')),),
        )
        pretty_two = (
            'Created the following 2 subagents:\n'
            '{\n  "conversationId": "sub-1"\n}\n'
            '{\n  "conversationId": "sub-2",\n  "workspaceUris": ["file:///w"]\n}\n'
            'The subagents will send you a message when they have completed their tasks or require guidance.'
        )
        self.assertEqual(
            agy.parse_spawned(pretty_two),
            (agy.Spawned('sub-1'), agy.Spawned('sub-2', None, ('file:///w',))),
        )
        # Escaped characters are read, and an ID that nothing can store leaves the whole result as it was.
        self.assertEqual(agy.parse_spawned(pretty_one.replace('sub-1', r'\ud83d\ude00'))[0].conversation_id, '😀')
        for broken in (r'\ud800', r'\uDE00\uD83D', r'a\ud83d'):
            self.assertIsNone(agy.parse_spawned(pretty_one.replace('sub-1', broken)))
        compact = agy.build_spawned((agy.Spawned('sub-1', 'file:///l'),))
        self.assertEqual(agy.parse_spawned(compact), (agy.Spawned('sub-1', 'file:///l'),))
        self.assertIsNone(agy.parse_spawned('Created the following subagent:\n[]\nThe subagent will send you a message when done.'))
        self.assertIsNone(agy.parse_spawned('Created the following subagent:\n{"conversationId":"sub-1"} extra\nThe subagent will send you a message when done.'))

    def test_scheduled_accepts_bare_duration_for_fired_timer(self):
        """Antigravity 1.5.30 stores a fired timer result as only 'Duration: <dur>'."""
        for text in ('Duration: 30s', 'Duration: 1m0s', 'Duration: 1m31s'):
            with self.subTest(text=text):
                self.assertEqual(agy.parse_scheduled(text), agy.Scheduled('timer', 'fired'))
        self.assertIsNone(agy.parse_scheduled('Duration: not-a-duration'))
        self.assertIsNone(agy.parse_scheduled(''))

    def test_memory_failures_say_what_to_do(self):
        """A conflict carries the current version another harness needs to retry; a refusal must not look like one."""
        for error, outcome, etag in (
                ('ERR_NOT_FOUND: topics/a.md does not exist; use mode="create" first', 'not_found', None),
                ('ERR_CONFLICT: etag mismatch on a.md (expected e1, current e2); re-read the file before patching', 'conflict', 'e2'),
                ('ERR_ALREADY_EXISTS: a.md already exists (etag=e3); use mode="patch"', 'conflict', 'e3'),
                ('ERR_READ_ONLY_SESSION: memory is read-only in this session', 'refused', None)):
            with self.subTest(error=error):
                failure = agy.parse_memory_error(error)
                self.assertEqual((failure.outcome, failure.current_etag), (outcome, etag))
        self.assertIsNone(agy.parse_memory_error('disk full'))

    def test_legacy_pages_lose_their_framing(self):
        """Old conversations word a fetched page three ways; the page's own text has to come out of each."""
        saved = 'The full content of the article at https://a.test has been saved to: /c.md\nYou can use the view_file tool.'
        for text, body, title, path in (
                ('Title: A\n\nOG Description: About A\n\nHere is the content of the article at https://a.test:\n\nText', 'Text', 'A', None),
                ('Title: A\n\nDescription: About A\n\nSource: https://a.test\n\n---\n\nText', 'Text', 'A', None),
                (saved, '', None, '/c.md')):
            with self.subTest(text=text[:40]):
                page = agy.parse_article(text)
                self.assertEqual((page.url, page.text, page.title, page.saved_path), ('https://a.test', body, title, path))


class Messages(unittest.TestCase):
    def test_system_messages_are_sorted_by_what_sent_them(self):
        """Tasks, schedules, agents and hooks all arrive in one step type, and each becomes a different kind of entry."""
        def from_task(content):
            return agy.build_envelope(agy.Envelope(TASK, content))

        done = agy.TaskNotice(TASK, 'completed', 'Command exited with code 0.', LOG)
        cancelled = agy.TaskNotice(TASK, 'cancelled')
        for message, event, title, kind, text in (
                (agy.build_task_notice(done, '2026-12-12T09:00:00Z'), 'task_notification', '', 'task_notice', done.result),
                (agy.build_task_notice(cancelled), '', '', 'task_notice', ''),
                (from_task('Background command is still running after 60s: make'), '', '', 'still_running',
                 'Background command is still running after 60s: make'),
                (from_task('check CI'), 'task_notification', agy.schedule_title('cron', 4), 'scheduled_prompt', 'check CI'),
                (from_task('wake up'), 'task_notification', agy.schedule_title('timer'), 'scheduled_prompt', 'wake up'),
                (f'[Message] sender={CONVERSATION} priority=MESSAGE_PRIORITY_HIGH content=All done.', 'agent_message', '',
                 'agent_message', 'All done.'),
                (agy.build_goal_reminder(agy.GoalReminder('Port it', '5m', 1)), 'goal_stop', '', 'goal', None),
                (agy.build_hook_message('SessionStart', 'Use uv.'), '', '', 'hook', 'Use uv.'),
                ('Stop hook blocked termination: run the tests', '', '', 'hook', 'run the tests'),
                (agy.build_plan_handoff('1. Do it'), 'plan_mode_handoff', '', 'plan', '1. Do it'),
                ('[Message] sender=system priority=MESSAGE_PRIORITY_LOW content=[Notice] All your background tasks have been '
                 'stopped due to server restart. Please resume.', '', '', 'restart', None),
                (f'[Message] sender=system priority=MESSAGE_PRIORITY_HIGH content={agy.WAKE_PING}', '', '', 'wake_ping', None),
                ('Something new', '', '', 'note', 'Something new')):
            with self.subTest(message=message[:70], kind=kind):
                note = agy.parse_system_message(message, event, title)
                self.assertEqual(note.kind, kind)
                if text is not None:
                    self.assertEqual(note.text, text)
        self.assertEqual(agy.parse_system_message(agy.build_task_notice(done)).notice, done)
        self.assertEqual(agy.parse_system_message(agy.build_task_notice(cancelled)).envelope.priority, agy.PRIORITY_LOW)
        quoting = agy.build_task_notice(done).partition('content=')[2]
        fired = agy.parse_system_message(from_task(quoting), 'task_notification', 'Timer has expired')
        self.assertEqual((fired.kind, fired.text), ('scheduled_prompt', quoting))
        cron = agy.parse_system_message(from_task('check CI'), 'task_notification', 'Cron trigger #4')
        self.assertEqual((cron.schedule, cron.iteration), ('cron', 4))

    def test_a_goal_reminder_is_not_taken_for_a_persons_hook(self):
        """Antigravity 1.5.30 keeps a goal going through a stop hook of its own, and then often gives no event type. Read as
        a person's hook, the reminder would not show that the goal was still running."""
        goal = agy.GoalReminder('Port it', '5m', 2)
        reminder = agy.build_goal_reminder(goal)
        for prefix, event in (('Stop hook blocked termination: ', ''), ('Stop hook blocked termination: ', 'goal_stop'), ('', '')):
            with self.subTest(prefix=prefix, event=event):
                self.assertEqual(agy.parse_system_message(prefix + reminder, event), agy.SystemNote('goal', reminder, goal=goal))
        self.assertEqual(agy.parse_system_message('Stop hook blocked termination: run the tests').hook_event, 'Stop')

    def test_an_agent_can_quote_any_system_message(self):
        """An agent's message taken for the notice it quotes would vanish, or end a task that is still running."""
        for text in (agy.WAKE_PING, agy.build_task_notice(agy.TaskNotice(TASK, 'completed', 'ok')).partition('content=')[2],
                     agy.build_goal_reminder(agy.GoalReminder('Port it', '5m', 1)), agy.build_hook_message('Stop', 'x'),
                     agy.build_plan_handoff('1. Do it'), 'Stop hook blocked termination: x',
                     '[Notice] All your background tasks have been stopped due to a restart.',
                     'Background command is still running after 60s: make'):
            # A task of another conversation is another agent's, which only the event type says.
            for sender, event in ((CONVERSATION, 'agent_message'), (CONVERSATION, ''), (TASK, 'agent_message')):
                with self.subTest(text=text[:50], sender=sender, event=event):
                    message = agy.build_envelope(agy.Envelope(sender, text))
                    self.assertEqual(agy.parse_system_message(message, event, 'Timer has expired'),
                                     agy.SystemNote('agent_message', text, agy.Envelope(sender, text)))

    def test_goals_end_only_on_a_marker(self):
        """A goal read as still active runs on in Antigravity with nobody asking for it."""
        self.assertEqual([agy.goal_end(reply) for reply in (
            'Done. <!-- GOAL_COMPLETE -->', 'Stopped. <!-- GOAL_CANCELLED -->', 'The goal is complete.')],
            ['completed', 'cancelled', None])
        self.assertIn(agy.GOAL_CANCELLED, agy.GOAL_EXPANSION)
        self.assertEqual([agy.goal_text(prompt) for prompt in ('/goal  port it', 'port it', '/goal', '/goalkeeper keep it')],
                         ['port it', 'port it', '', '/goalkeeper keep it'])

    def test_command_expansions_name_what_was_invoked(self):
        """Five kinds of command expand into a tagged prompt, each naming its target in its own way."""
        both = agy.build_skill_expansion('lint', '/s/SKILL.md', 'Run it.')
        for text, kind, name, path, contents in (
                (both, 'skill', 'lint', '/s/SKILL.md', 'Run it.'),
                (agy.build_skill_expansion('lint', contents='Run it.'), 'skill', 'lint', None, 'Run it.'),
                ('<SKILL>The user requested you read and use the "lint" skill. The path to the skill file is:\n/s/SKILL.md</SKILL>',
                 'skill', 'lint', '/s/SKILL.md', None),
                ('<WORKFLOW>The user requested you run the "fan" workflow. Call the run_workflow tool with ScriptPath="/w.py".'
                 '</WORKFLOW>', 'workflow', 'fan', '/w.py', None),
                ('<SUBAGENT>The user has explicitly added the `browser` subagent. You must use this subagent.</SUBAGENT>',
                 'subagent', 'browser', None, None),
                ('<LEARN>\nThe user invoked /learn.\n</LEARN>', 'learn', None, None, None)):
            with self.subTest(text=text[:60]):
                found = agy.parse_expansion(text)
                self.assertEqual((found.kind, found.name, found.path, found.contents), (kind, name, path, contents))
        self.assertIsNone(agy.parse_expansion('Fix the <SKILL> tag'))
        change = (('Model Selection', 'Gemini 3.5 Pro', 'Opus 5.5'), ('Mode', 'a', 'b'))
        self.assertEqual(agy.parse_settings_change(agy.build_settings_change(change)), change)

    def test_images_leave_the_typed_text_alone(self):
        """Antigravity has no mark for an image's place; another harness's `[Image #1]` is just words the person typed."""
        self.assertEqual(agy.prompt_text(('see ', None, ' and ', None)), 'see  and ')
        self.assertEqual(agy.prompt_parts('see [Image #1] here', 1), ('see [Image #1] here', None))
        self.assertEqual(agy.prompt_parts('', 2), (None, None))

    def test_a_persons_shell_command_survives_its_fence(self):
        """Output with a code fence in it would otherwise end the block early and read as the person's own words."""
        prompt = agy.shell_prompt('cat a.md', '```\ncode\n```\n', 0)
        self.assertIn('````\n```\ncode\n```\n````', prompt)
        self.assertIn('Exit code: 0', prompt)


class Names(unittest.TestCase):
    def test_split_call_ids_never_repeat(self):
        """Two calls with one ID make Antigravity drop a result, and a cut-off ID can repeat an earlier one."""
        self.assertEqual(agy.split_call_ids('toolu_1', 2, ()), ('toolu_1_0', 'toolu_1_1'))
        long = 'call|' + 'x' * 80
        used = {*agy.split_call_ids(long, 3, ()), 'call_1'}
        for base, count in ((long, 12), ('call', 3), ('é', 1), ('', 2)):
            with self.subTest(base=base[:10]):
                ids = agy.split_call_ids(base, count, used)
                self.assertEqual(len(set(ids)), count)
                self.assertTrue(used.isdisjoint(ids) and base not in ids)
                for call_id in ids:
                    self.assertRegex(call_id, r'\A[a-zA-Z0-9_-]{1,64}\Z')
                self.assertEqual([call_id.rpartition('_')[2] for call_id in ids], [str(index) for index in range(count)])

    def test_budget_note_reads_both_wordings_and_writes_current(self):
        """Antigravity 1.6.6 reworded BUDGET_NOTE; readers must still match 1.5.x transcripts while writers emit 1.6.6."""
        v15 = '[Attached images and documents from this turn were omitted to fit the context budget; read them again if needed.]'
        v166 = ('[Attached images and documents from this turn were omitted to fit the context budget; request fewer media '
                'files in parallel if needed.]')
        self.assertEqual(agy.BUDGET_NOTE, v166)
        self.assertTrue(agy.is_budget_note(v166))
        self.assertTrue(agy.is_budget_note(v15))
        self.assertFalse(agy.is_budget_note('omitted'))

    def test_a_foreign_tool_never_takes_a_native_name(self):
        """A foreign call under a real tool's name would be drawn and imitated as that tool."""
        taken = {'codex_schedule'}
        self.assertEqual([agy.foreign_tool_name(name, 'codex', taken) for name in (
            'ReportFindings', 'run_workflow', 'schedule', 'mcp_docs_find', 'notes.add')],
            ['ReportFindings', 'codex_run_workflow', 'codex_schedule_2', 'codex_mcp_docs_find', 'notes_add'])
        for tool in ('answer_bot_decision', 'ask_fg_permission', 'generate_music', 'generate_speech',
                     'list_bots', 'read_bot_status', 'send_bot_message'):
            self.assertEqual(agy.foreign_tool_name(tool, 'claude'), f'claude_{tool}')
        long = agy.foreign_tool_name('x' * 90, 'claude', {'x' * 64})
        self.assertTrue(len(long) <= 64 and re.fullmatch(r'claude_x+', long))
        crowded = set()
        for _ in range(1_001):
            crowded.add(agy.foreign_tool_name('schedule' + 'x' * 90, 'claude', {*crowded, 'schedule' + 'x' * 56}))
        self.assertEqual((len(crowded), max(map(len, crowded))), (1_001, 64))

    def test_steps_other_harnesses_cannot_mark(self):
        """`skipped` and `failed` exist only here; the title has to carry them or the step changes meaning."""
        self.assertEqual([agy.prefix_step('Test', status) for status in ('skipped', 'failed', 'pending')],
                         [('[skipped] Test', 'completed'), ('[failed] Test', 'pending'), ('Test', 'pending')])
        self.assertEqual([agy.split_step(title) for title in ('[failed] Test', '[x] Test')], [('Test', 'failed'), ('[x] Test', None)])
        self.assertEqual([agy.step_status(status, native=native) for status, native in (
            ('completed', True), ('done', False), ('failed', True))], ['done', 'completed', 'failed'])


if __name__ == '__main__':
    unittest.main()
