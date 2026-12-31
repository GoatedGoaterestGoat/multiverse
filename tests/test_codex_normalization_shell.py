"""The shell result boundary is the native header, even when stdout looks like one."""
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex.normalization import cells, media, shell
from multiverse.harnesses.codex.normalization.context import Context


class ShellOutputTest(unittest.TestCase):
    def test_exec_output(self):
        """Retain sub-millisecond precision, background identity and literal output across replay."""
        for status, exit_code, session in (
            ('Process exited with code 0\n', 0, None),
            ('Process exited with code 124\n', 124, None),
            ('Process running with session ID 731\n', None, '731'),
            ('Process running with session ID external-task\n', None, 'external-task'),
        ):
            with self.subTest(status=status):
                output = 'Output:\ncommand timed out after 12 milliseconds\nrejected by user\r\n'
                text = ('Chunk ID: def761\nWall time: 3.9934 seconds\n' + status
                        + 'Original token count: 7\nOutput:\n' + output)
                parsed = shell.parse(text)
                self.assertEqual(parsed, shell.ExecOutput(output, Decimal('3.9934'), exit_code, session, 'def761', 7))
                self.assertFalse(parsed.truncated)
                self.assertIsNone(parsed.timed_out_ms)
                self.assertEqual(shell.render(parsed), text)

    def test_imported_poll_without_a_duration(self):
        """A poll can report new output and process status without measuring the wait."""
        for status in ('Process running with session ID task-2', 'Process exited with code 0',
                       'Process exited with code 7'):
            text = status + '\nOutput:\nnew output only'
            parsed = shell.parse(text)
            self.assertIsNone(parsed.wall_time_seconds)
            self.assertEqual(parsed.output, 'new output only')
            self.assertEqual(shell.render(parsed), text)
        self.assertIsNone(shell.parse('Output:\ntext'))
        self.assertEqual(shell.render(shell.ExecOutput('text', None)), 'text')

    def test_omissions(self):
        """Token counts also occur on empty responses, while output collection can drop bytes before token limits."""
        header = 'Wall time: 0.0000 seconds\nOriginal token count: 0\nOutput:\n'
        for body, truncated in (
            ('', False),
            ('Warning: truncated output (original token count: 110)\nTotal output lines: 50\n\nabc', True),
            ('left…12 tokens truncated…right', True),
            ('left\n... 19 bytes omitted ...\nright', True),
            ('... 19 bytes omitted ...\nright', True),
            ('some text mentioning ... 19 bytes omitted ... inline', False),
            ('left\n... command output truncated for persistence ...\nright', True),
        ):
            with self.subTest(body=body):
                parsed = shell.parse(header + body)
                self.assertEqual(parsed.truncated, truncated)
                self.assertEqual(shell.render(parsed), header + body)

    def test_legacy_timeout(self):
        """Only the legacy timeout sentence supplies a measured timeout and it can coexist with partial output."""
        text = ('Exit code: 124\nWall time: 1.1 seconds\nTotal output lines: 24\nOutput:\n'
                'command timed out after 1107 milliseconds\npartial')
        parsed = shell.parse(text)
        self.assertEqual(parsed.timed_out_ms, 1107)
        self.assertEqual(parsed.output, 'partial')
        self.assertTrue(parsed.truncated)
        self.assertEqual(shell.render(parsed), text)
        ordinary = shell.parse(text.replace('Exit code: 124', 'Exit code: 0'))
        self.assertIsNone(ordinary.timed_out_ms)
        self.assertEqual(ordinary.output, 'command timed out after 1107 milliseconds\npartial')
        self.assertIsNone(shell.parse('Wall time: 0.1 seconds\naborted by user'))
        self.assertIsNone(shell.parse('Exit code: 0\nWall time: 0 seconds\nOutput:'))


class ShellNormalizationTest(unittest.TestCase):
    def _ctx(self, cwd='/work'):
        return Context(cwd=cwd, model='gpt-6.1-terra', provider='openai', account='acct-1')

    def test_exec_command_round_trip_and_code_mode_nested_result(self):
        """exec_command arguments, sub-ms timing, PTY nested JSON and display item must survive round trips."""
        ctx = self._ctx()
        call = {
            'type': 'function_call',
            'name': 'exec_command',
            'call_id': 'c1',
            'arguments': json.dumps({
                'cmd': 'printf hi',
                'workdir': 'sub',
                'shell': '/bin/zsh',
                'login': True,
                'tty': True,
                'yield_time_ms': 2500,
                'timeout_ms': 9000,
                'max_output_tokens': 500,
                'environment_id': 'env-1',
                'sandbox_permissions': 'require_escalated',
                'justification': 'need host tool',
                'prefix_rule': ['printf'],
                'additional_permissions': {'network': {'enabled': True}},
            }),
        }
        out_text = (
            'Chunk ID: abc123\nWall time: 1.2345 seconds\nProcess exited with code 0\n'
            'Original token count: 4\nOutput:\nhi'
        )
        output = {'type': 'function_call_output', 'call_id': 'c1', 'output': out_text}
        display_item = {
            'type': 'CommandExecution',
            'id': 'c1',
            'command': ['/bin/zsh', '-lc', 'printf hi'],
            'cwd': 'file:///work/sub',
            'parsed_cmd': [{'type': 'unknown', 'cmd': 'printf hi'}],
            'source': 'unified_exec_startup',
            'status': 'completed',
            'aggregated_output': 'hi',
            'exit_code': 0,
        }

        action = shell.read(call, output, display_item, ctx=ctx)
        self.assertIsNotNone(action)
        self.assertEqual(action.call.tool, 'shell')
        self.assertEqual(action.call.arguments.command, 'printf hi')
        self.assertEqual(action.call.arguments.cwd, 'sub')
        self.assertEqual(action.call.arguments.shell, '/bin/zsh')
        self.assertTrue(action.call.arguments.login)
        self.assertTrue(action.call.arguments.tty)
        self.assertEqual(action.call.arguments.wait_ms_before_async, 2500)
        self.assertEqual(action.call.arguments.timeout_ms, 9000)
        self.assertEqual(action.call.arguments.max_output_tokens, 500)
        self.assertEqual(action.call.arguments.environment_id, 'env-1')
        self.assertEqual(action.call.arguments.sandbox_mode, 'require_escalated')
        self.assertEqual(action.call.arguments.justification, 'need host tool')
        self.assertEqual(action.call.arguments.prefix_rule, ('printf',))
        self.assertEqual(action.call.arguments.additional_permissions, {'network': {'enabled': True}})
        self.assertEqual(action.result.detail, n.ShellDetail(
            state='completed', exit_code=0, original_token_count=4, wall_time_ms=1234.5, chunk_id='abc123',
        ))
        self.assertEqual(action.result.content, (n.TextPart(text='hi'),))

        written = shell.write(action.call, action.result, ctx=self._ctx())
        self.assertEqual(len(written), 1)
        native = written[0]
        self.assertEqual(native.output, out_text)
        self.assertEqual(native.nested, {
            'chunk_id': 'abc123',
            'wall_time_seconds': 1.2345,
            'exit_code': 0,
            'original_token_count': 4,
            'output': 'hi',
        })
        self.assertEqual(native.item['command'], ['/bin/zsh', '-lc', 'printf hi'])
        self.assertEqual(native.item['cwd'], 'file:///work/sub')
        self.assertEqual(native.item['status'], 'completed')
        # Verify Code Mode wrapper consumes native.call and native.nested cleanly.
        exec_call, exec_out = cells.one_call(native.call, native.nested, wall_time_ms=native.wall_time_ms)
        self.assertIn('await tools.exec_command(', exec_call['input'])
        self.assertIn('"wall_time_seconds":1.2345', exec_out['output'][1]['text'])

    def test_legacy_shell_and_local_shell_call_reading(self):
        """Legacy local_shell_call, errors, unanswered calls and interruptions must not misclassify."""
        ctx = self._ctx()
        local_call = {
            'type': 'local_shell_call',
            'id': 'lsh_1',
            'call_id': 'c_local',
            'status': 'completed',
            'action': {
                'type': 'exec',
                'command': ['/bin/bash', '-lc', 'echo ok'],
                'timeout_ms': 4000,
                'working_directory': '/repo',
                'env': {'FOO': '1'},
                'user': 'dev',
            },
        }
        legacy_json_out = {
            'type': 'local_shell_call_output',
            'call_id': 'c_local',
            'output': json.dumps({'output': 'ok\n', 'metadata': {'exit_code': 0, 'duration_seconds': 0.5}}),
        }
        action = shell.read(local_call, legacy_json_out, None, ctx=ctx)
        self.assertEqual(action.call.call_id, 'c_local')
        self.assertEqual(action.call.arguments.command, 'echo ok')
        self.assertEqual(action.call.arguments.cwd, '/repo')
        self.assertEqual(action.call.arguments.shell, '/bin/bash')
        self.assertTrue(action.call.arguments.login)
        self.assertEqual(action.result.detail, n.ShellDetail(state='completed', exit_code=0, wall_time_ms=500))
        self.assertEqual(action.result.content, (n.TextPart(text='ok\n'),))
        self.assertIn('local_shell_call env', ctx.lost)
        self.assertIn('local_shell_call user', ctx.lost)

        # Unanswered call keeps result=None.
        unanswered = shell.read(
            {'type': 'function_call', 'name': 'exec_command', 'call_id': 'c2', 'arguments': '{"cmd":"pwd"}'},
            None, None, ctx=self._ctx(),
        )
        self.assertIsNone(unanswered.result)

        # Interruption notice stays raw (not error), while exec_command failure is error.
        interrupted = shell.read(
            {'type': 'function_call', 'name': 'exec_command', 'call_id': 'c3', 'arguments': '{"cmd":"pwd"}'},
            {'type': 'function_call_output', 'call_id': 'c3', 'output': 'Wall time: 0.2 seconds\naborted by user'},
            None, ctx=self._ctx(),
        )
        self.assertEqual(interrupted.result.detail.state, 'raw')
        failed = shell.read(
            {'type': 'function_call', 'name': 'exec_command', 'call_id': 'c4', 'arguments': '{"cmd":"pwd"}'},
            {'type': 'function_call_output', 'call_id': 'c4', 'output': 'exec_command failed: CreateProcess { message: "boom" }'},
            None, ctx=self._ctx(),
        )
        self.assertEqual(failed.result.detail.state, 'error')

        # Non-default namespace must be ignored.
        self.assertIsNone(shell.read(
            {'type': 'function_call', 'namespace': 'mcp__x', 'name': 'exec_command', 'call_id': 'c5', 'arguments': '{"cmd":"pwd"}'},
            None, None, ctx=self._ctx(),
        ))

    def test_standalone_command_execution_display_item(self):
        """Standalone CommandExecution items decode default cwd as unset, non-zero exit as completed, and declined as rejection."""
        ctx = self._ctx(cwd='/work/app')
        same_cwd_item = {
            'type': 'CommandExecution',
            'id': 'disp-1',
            'command': ['/bin/zsh', '-lc', 'pytest'],
            'cwd': 'file:///work/app',
            'parsed_cmd': [],
            'source': 'agent',
            'status': 'failed',
            'aggregated_output': '1 failed\n',
            'exit_code': 1,
            'duration': {'secs': 2, 'nanos': 500_000_000},
        }
        action = shell.read(None, None, same_cwd_item, ctx=ctx)
        self.assertEqual(action.call.call_id, 'disp-1')
        self.assertEqual(action.call.arguments.command, 'pytest')
        self.assertIsNone(action.call.arguments.cwd)
        self.assertEqual(action.result.detail, n.ShellDetail(state='completed', exit_code=1, wall_time_ms=2500))
        self.assertEqual(action.result.content, (n.TextPart(text='1 failed\n'),))

        other_cwd_running = {
            'type': 'CommandExecution',
            'id': 'disp-2',
            'command': ['sleep', '30'],
            'cwd': 'file:///tmp/dir%201',
            'parsed_cmd': [],
            'source': 'unified_exec_startup',
            'status': 'in_progress',
            'process_id': '77',
        }
        running = shell.read(None, None, other_cwd_running, ctx=ctx)
        self.assertEqual(running.call.arguments.cwd, '/tmp/dir 1')
        self.assertEqual(running.result.detail.state, 'running')
        self.assertEqual(running.result.detail.task_id, '77')

        declined = shell.read(None, None, {**same_cwd_item, 'id': 'disp-3', 'status': 'declined'}, ctx=ctx)
        self.assertIsNone(declined.result.detail)
        self.assertEqual(declined.result.interruption, n.Interruption(kind='rejected', by='user'))

        # User shell escape is not a tool call.
        self.assertIsNone(shell.read(None, None, {**same_cwd_item, 'source': 'user_shell'}, ctx=ctx))

    def test_write_stdin_and_string_task_ids(self):
        """write_stdin must keep incremental poll output, support string task IDs, map Ctrl-C kill and not_running."""
        ctx = self._ctx()
        # String task ID poll without duration.
        poll_call = n.ToolCall(call_id='p1', arguments=n.TaskControlArgs(action='poll', task_id='task-2', wait_ms=500))
        poll_res = n.ToolResult(
            call_id='p1',
            detail=n.TaskControlDetail(outcome='ok', state='running'),
            content=(n.TextPart(text='new output only'),),
        )
        written = shell.write(poll_call, poll_res, ctx=ctx)[0]
        self.assertEqual(json.loads(written.call['arguments']), {'session_id': 'task-2', 'yield_time_ms': 500})
        self.assertEqual(written.output, 'Process running with session ID task-2\nOutput:\nnew output only')
        self.assertEqual(written.nested, {'session_id': 'task-2', 'output': 'new output only'})

        reread = shell.read(
            written.call,
            {'type': 'function_call_output', 'call_id': 'p1', 'output': written.output},
            None, ctx=self._ctx(),
        )
        self.assertEqual(reread.call.arguments, poll_call.arguments)
        self.assertEqual(reread.result.detail, poll_res.detail)
        self.assertEqual(reread.result.content, poll_res.content)

        # Numeric session ID send_input + kill with not_running requires affirmative shell evidence.
        kill_call = n.ToolCall(call_id='k1', arguments=n.TaskControlArgs(action='kill', task_id='731'))
        kill_res = n.ToolResult(call_id='k1', detail=n.TaskControlDetail(outcome='not_running'))
        self.assertIsNone(shell.write(kill_call, kill_res, ctx=ctx))
        shell_ctx = Context(cwd='/work', model='gpt-6.1-terra', provider='openai', account='acct-1',
                            shell_task_ids=frozenset({'731'}))
        written_kill = shell.write(kill_call, kill_res, ctx=shell_ctx)[0]
        self.assertEqual(json.loads(written_kill.call['arguments']), {'session_id': 731, 'chars': '\x03'})
        self.assertEqual(written_kill.output, 'write_stdin failed: Unknown process id 731')
        reread_kill = shell.read(
            written_kill.call,
            {'type': 'function_call_output', 'call_id': 'k1', 'output': written_kill.output},
            None, ctx=self._ctx(),
        )
        self.assertEqual(reread_kill.call.arguments, kill_call.arguments)
        self.assertEqual(reread_kill.result.detail.outcome, 'not_running')
        # Codex-read write_stdin kill retains shell provenance even without an earlier exec_command in context.
        round_tripped_kill = shell.write(reread_kill.call, reread_kill.result, ctx=self._ctx())[0]
        self.assertEqual(json.loads(round_tripped_kill.call['arguments']), {'session_id': 731, 'chars': '\x03'})

        # List action is foreign on Codex.
        list_call = n.ToolCall(call_id='l1', arguments=n.TaskControlArgs(action='list'))
        self.assertIsNone(shell.write(list_call, None, ctx=ctx))

    def test_running_polls_and_bare_acknowledgements(self):
        """An imported poll must keep its running status even with no duration or output."""
        def write(action='poll', script=False, state=None):
            call = n.ToolCall(call_id='c', arguments=n.TaskControlArgs(
                action=action, task_id='712', script=script))
            result = n.ToolResult(call_id='c', detail=n.TaskControlDetail(outcome='ok', state=state))
            ctx = Context(cwd='/work', model='gpt-6.1-terra', provider='openai', account='acct-1',
                          shell_task_ids=frozenset({'712'}) if action == 'kill' and not script else frozenset())
            return shell.write(call, result, ctx=ctx)[0]

        poll = write(state='RUNNING')
        self.assertIn('Process running with session ID 712', poll.output)
        self.assertEqual(poll.nested['session_id'], 712)
        wait = write(script=True, state='RUNNING')
        self.assertEqual(wait.output, cells.cell_output(
            'c', wait=True, outcome='running', cell_id='712')['output'])
        for action in ('kill', 'send_input', 'poll'):
            ack = write(action)
            self.assertEqual(json.loads(ack.output), {'outcome': 'ok'})
            self.assertEqual(ack.nested, {'output': ack.output})

    def test_wait_script_task_control_round_trip(self):
        """Code Mode wait uses cells.cell_output(..., wait=True)['output'] and preserves media blocks."""
        img_part = n.ImagePart(mime_type='image/png', data=b'\x89PNG', detail='high')
        img_block = {'type': 'input_image', 'image_url': 'data:image/png;base64,iVBORw==', 'detail': 'high'}

        def fake_read_parts(content, *, ctx):
            out = []
            for block in content:
                if block['type'] == 'input_text':
                    out.append(n.TextPart(text=block['text']))
                elif block['type'] == 'input_image':
                    out.append(img_part)
            return tuple(out)

        def fake_write_parts(parts, *, ctx):
            out = []
            for part in parts:
                if isinstance(part, n.TextPart):
                    out.append({'type': 'input_text', 'text': part.text})
                elif isinstance(part, n.ImagePart):
                    out.append(img_block)
            return out

        native_wait = cells.wait_call('w1', 'cell-9', yield_time_ms=5000, max_tokens=2000)
        native_out = cells.cell_output(
            'w1', [{'type': 'input_text', 'text': 'hello'}, img_block],
            wait=True, outcome='completed', wall_time_ms=1200,
        )
        with patch.object(media, 'read_parts', fake_read_parts, create=True), \
             patch.object(media, 'write_parts', fake_write_parts, create=True):
            action = shell.read(native_wait, native_out, None, ctx=self._ctx())
            self.assertEqual(action.call.arguments, n.TaskControlArgs(
                action='poll', task_id='cell-9', wait_ms=5000, max_output_tokens=2000, script=True,
            ))
            self.assertEqual(action.result.detail, n.TaskControlDetail(outcome='ok', state='completed'))
            self.assertEqual(action.result.content, (n.TextPart(text='hello'), img_part))

            written = shell.write(action.call, action.result, ctx=self._ctx())[0]
            self.assertEqual(written.call, native_wait)
            self.assertEqual(written.output, native_out['output'])

        # Script kill emits wait(terminate=True) with Script terminated output.
        term_call = n.ToolCall(call_id='w2', arguments=n.TaskControlArgs(action='kill', task_id='cell-9', script=True))
        term_res = n.ToolResult(call_id='w2', detail=n.TaskControlDetail(outcome='terminated', state='terminated'))
        written_term = shell.write(term_call, term_res, ctx=self._ctx())[0]
        self.assertEqual(json.loads(written_term.call['arguments']), {'cell_id': 'cell-9', 'terminate': True})
        self.assertEqual(written_term.output, cells.cell_output('w2', wait=True, outcome='terminated')['output'])

    def test_shell_write_losses_and_interruption_only_result(self):
        """Unrepresentable foreign shell fields must be listed in ctx.lost and interruption results keep output=None."""
        ctx = self._ctx()
        call = n.ToolCall(
            call_id='s1',
            arguments=n.ShellArgs(
                command='make', description='build', background=True, daemon=True, notification_timeout_s=30,
            ),
        )
        res = n.ToolResult(
            call_id='s1',
            detail=n.ShellDetail(
                state='killed', exit_code=137, signal='SIGKILL', output_file_path='/tmp/out.log',
                original_size_bytes=1024, cwd_reset_to='/work',
            ),
            content=(n.TextPart(text='killed\n'),),
        )
        native = shell.write(call, res, ctx=ctx)[0]
        self.assertEqual(native.item['status'], 'failed')
        for expected in (
            'shell description', 'shell background flag', 'shell daemon flag', 'shell notification_timeout_s',
            'shell signal', 'shell output_file_path', 'shell original_size_bytes', 'shell cwd_reset_to',
            'shell killed state',
        ):
            self.assertIn(expected, ctx.lost)

        # Both killed and timed_out report state loss even when exit_code is present (and without signal).
        simple_call = n.ToolCall(call_id='s2', arguments=n.ShellArgs(command='sleep 10'))
        for state, exit_code, expected_loss in (
            ('timed_out', 124, 'shell timed_out state'),
            ('timed_out', None, 'shell timed_out state'),
            ('killed', 137, 'shell killed state'),
            ('killed', None, 'shell killed state'),
        ):
            with self.subTest(state=state, exit_code=exit_code):
                case_ctx = self._ctx()
                case_res = n.ToolResult(
                    call_id='s2',
                    detail=n.ShellDetail(state=state, exit_code=exit_code, wall_time_ms=500),
                    content=(n.TextPart(text='partial'),),
                )
                case_native = shell.write(simple_call, case_res, ctx=case_ctx)[0]
                self.assertEqual(case_native.item['status'], 'failed')
                self.assertIn(expected_loss, case_ctx.lost)

        # Direct legacy timeout with recorded timed_out_ms preserves timed_out without reporting loss,
        # while Code Mode (which drops legacy timeout text) and legacy killed still report loss.
        from multiverse.harnesses.codex.normalization import target
        legacy_ctx = self._ctx()
        legacy_res = n.ToolResult(
            call_id='s2',
            detail=n.ShellDetail(state='timed_out', exit_code=124, wall_time_ms=1100),
            content=(n.TextPart(text='partial'),),
            native=legacy_ctx.opaque('codex.shell_output', {'legacy': True, 'timed_out_ms': 1107}),
        )
        legacy_native = shell.write(simple_call, legacy_res, ctx=legacy_ctx)[0]
        self.assertIn('command timed out after 1107 milliseconds', legacy_native.output)
        self.assertNotIn('shell timed_out state', legacy_ctx.lost)

        cm_ctx = Context(cwd='/work', model='gpt-6.1-terra', provider='openai', account='acct-1',
                         target=target.resolve(model='gpt-6.1-terra', settings={}))
        shell.write(simple_call, legacy_res, ctx=cm_ctx)
        self.assertIn('shell timed_out state', cm_ctx.lost)

        legacy_kill_ctx = self._ctx()
        legacy_kill_res = n.ToolResult(
            call_id='s2',
            detail=n.ShellDetail(state='killed', exit_code=137, wall_time_ms=500),
            content=(n.TextPart(text='partial'),),
            native=legacy_kill_ctx.opaque('codex.shell_output', {'legacy': True}),
        )
        shell.write(simple_call, legacy_kill_res, ctx=legacy_kill_ctx)
        self.assertIn('shell killed state', legacy_kill_ctx.lost)

        interrupted_res = n.ToolResult(
            call_id='s1', tool='shell', detail=None,
            interruption=n.Interruption(kind='rejected', by='user'),
        )
        native_rej = shell.write(call, interrupted_res, ctx=self._ctx())[0]
        self.assertIsNone(native_rej.output)
        self.assertIsNone(native_rej.nested)
        self.assertEqual(native_rej.item['status'], 'declined')

    def test_nonzero_exit_is_completed_error_is_never_ran_and_sandbox_mode_vocabulary(self):
        """Non-zero exits stay completed with exit_code, error means never ran, and foreign sandbox_mode drops with lost."""
        # Non-zero exit on read -> completed with exit_code; never-ran display failure -> error without exit_code.
        nz_call = {'type': 'function_call', 'name': 'exec_command', 'call_id': 'nz1',
                   'arguments': json.dumps({'cmd': 'false', 'sandbox_permissions': 'with_additional_permissions'})}
        nz_out = {'type': 'function_call_output', 'call_id': 'nz1',
                  'output': 'Wall time: 0.1000 seconds\nProcess exited with code 2\nOutput:\nfailed\n'}
        nz_action = shell.read(nz_call, nz_out, None, ctx=self._ctx())
        self.assertEqual(nz_action.call.arguments.sandbox_mode, 'with_additional_permissions')
        self.assertEqual(nz_action.result.detail, n.ShellDetail(state='completed', exit_code=2, wall_time_ms=100))

        never_ran_item = {
            'type': 'CommandExecution', 'id': 'nr1', 'command': ['missing-bin'], 'cwd': 'file:///work',
            'parsed_cmd': [], 'source': 'agent', 'status': 'failed', 'aggregated_output': 'spawn failed',
        }
        nr_action = shell.read(None, None, never_ran_item, ctx=self._ctx())
        self.assertEqual(nr_action.result.detail, n.ShellDetail(state='error', exit_code=None))

        # Write non-zero completed vs never-ran error.
        nz_native = shell.write(nz_action.call, nz_action.result, ctx=self._ctx())[0]
        self.assertEqual(json.loads(nz_native.call['arguments'])['sandbox_permissions'], 'with_additional_permissions')
        self.assertEqual(nz_native.nested['exit_code'], 2)
        self.assertEqual((nz_native.item['status'], nz_native.item['exit_code']), ('failed', 2))

        nr_native = shell.write(nr_action.call, nr_action.result, ctx=self._ctx())[0]
        self.assertEqual(nr_native.output, 'spawn failed')
        self.assertNotIn('exit_code', nr_native.item)

        # Escalated call from any harness writes require_escalated; unknown source sandbox_mode is dropped with lost.
        esc_call = n.ToolCall(call_id='sb1', arguments=n.ShellArgs(command='ls', sandbox_mode='require_escalated'))
        esc_ctx = self._ctx()
        esc_native = shell.write(esc_call, None, ctx=esc_ctx)[0]
        self.assertEqual(json.loads(esc_native.call['arguments'])['sandbox_permissions'], 'require_escalated')
        self.assertEqual(esc_ctx.lost, [])

        foreign_sb = n.ToolCall(call_id='sb2', arguments=n.ShellArgs(command='ls', sandbox_mode='sandboxed'))
        foreign_ctx = self._ctx()
        foreign_native = shell.write(foreign_sb, None, ctx=foreign_ctx)[0]
        self.assertNotIn('sandbox_permissions', json.loads(foreign_native.call['arguments']))
        self.assertEqual(foreign_ctx.lost, ['shell sandbox_mode (sandboxed)'])
