"""Cross-row tool behavior using synthetic, offline rollouts."""
import json
import unittest
from dataclasses import replace

from multiverse import normalized_transcript as n
from multiverse.harnesses.codex.normalization import (
    agent_tools, calls, cells, display, file_tools, mcp, network_tools, shell, target, tool_reader, tool_writer,
)
from multiverse.harnesses.codex.normalization.context import Context, Native


def response(item):
    return {'type': 'response_item', 'payload': item}


def command(item_id):
    return display.command(item_id, ['printf', 'inner'], cwd='/work', output='inner', exit_code=0)


class ToolStreamTest(unittest.TestCase):
    def setUp(self):
        self.ctx = Context(cwd='/work', target=target.resolve(model='gpt-6.1-terra', settings={}),
                           source_harness='codex')

    def test_parallel_and_unanswered(self):
        """A result belongs to its own call even after unrelated input, and missing results stay missing."""
        a, b = [calls.tool_call('go', {'n': i}, str(i), namespace='plugin') for i in (1, 2)]
        rows = [response(a), response(b), response(calls.tool_output(a, 'done'))]
        by_row = tool_reader.project(rows, [self.ctx]*3, ())
        entries = [n.Entry(body=by_row[i][0]) for i in range(3)]
        self.assertTrue(entries[1].body.unanswered)
        self.assertFalse(entries[1].abandoned)
        result = tool_writer.project(entries, self.ctx, ())
        first, second, reply = [result[i][0][1] for i in range(3)]
        self.assertEqual(first['namespace'], 'plugin')
        self.assertNotEqual(first['call_id'], '1')
        self.assertNotEqual(first['call_id'], second['call_id'])
        self.assertEqual(first['call_id'], reply['call_id'])
        self.assertEqual(reply['output'], 'done')
        self.assertEqual(len(result[1]), 1)

    def test_opaque_foreign_pair(self):
        """Even nested parts and result-only compiled configuration must stay out of public JSON."""
        secret = self.ctx.opaque('private', {'payload': 'secret'})
        args = n.SpawnAgentArgs(prompt_parts=(n.TextPart(text='keep'), secret))
        call = n.ToolCall(call_id='c', arguments=args)
        define = n.ToolCall(call_id='d', arguments=n.DefineAgentTypeArgs(name='test'))
        detail = n.DefineAgentTypeDetail(outcome='defined', compiled_config=secret)
        result = n.ToolResult(call_id='d', detail=detail)
        rows = tool_writer.project([n.Entry(body=v) for v in (call, define, result)], self.ctx, ())
        parts = json.loads(rows[0][0][1]['arguments'])['prompt_parts']
        self.assertEqual([part['text'] for part in parts], ['keep'])
        self.assertEqual(json.loads(rows[2][0][1]['output']), {'outcome': 'defined'})
        self.assertEqual(len(self.ctx.lost), 2)

    def test_foreign_results_keep_summary_media_and_public_detail(self):
        """A plan, a fetched page or an image must not displace its outcome or citations."""
        self.ctx.target = replace(self.ctx.target, standalone_web=False)
        self.ctx.model = self.ctx.target.model
        for args, detail in (
            (n.PlanModeArgs(action='exit'), n.PlanModeDetail(outcome='approved')),
            (n.WebFetchArgs(url='https://test.example/'),
             n.WebFetchDetail(outcome='ok', status_code=200, resolved_url='https://test.example/page')),
            (n.WebSearchArgs(query='test'), n.WebSearchDetail(outcome='ok', sources=(
                n.WebSource(url='https://test.example/source', title='Citation'),))),
        ):
            for with_media in (False, True):
                with self.subTest(tool=args.tool_name, media=with_media):
                    parts = (n.TextPart(text='summary'),)
                    if with_media:
                        parts += (n.ImagePart(file_id='img'),)
                    call = n.ToolCall(call_id='x', arguments=args)
                    result = n.ToolResult(call_id='x', content=parts, detail=detail)
                    plan = tool_writer.project([n.Entry(body=b) for b in (call, result)], self.ctx, [network_tools])
                    output = plan[1][0][1]['output']
                    if with_media:
                        self.assertEqual(output[0]['text'], 'summary')
                        self.assertEqual(output[1]['file_id'], 'img')
                        record = output[2]['text']
                    else:
                        summary, record = output.split('\n')
                        self.assertEqual(summary, 'summary')
                    self.assertEqual(json.loads(record), n.to_data(detail))
        self.assertEqual(self.ctx.lost, [])

    def test_notes_history_mixed_result(self):
        """Unknown tools need exact native output on the same login and no ciphertext on another."""
        self.ctx.model = self.ctx.target.model
        self.ctx.account, self.ctx.provider = 'A', 'openai'
        blocks = [{'type': 'input_text', 'text': 'public'}, {'type': 'input_image', 'file_id': 'img'},
                  {'type': 'encrypted_content', 'encrypted_content': 'sealed'}]
        for ns in ('notes', 'history'):
            call = calls.tool_call('read_file', {'limit': 1}, 'read', namespace=ns)
            rows = [response(call), response(calls.tool_output(call, blocks))]
            indexed = tool_reader.project(rows, [self.ctx]*2, ())
            self.assertEqual(indexed[0][0].tool, 'other_tool')
            self.assertEqual([p.kind for p in indexed[1][0].content], ['text', 'image', 'opaque'])
            entries = [n.Entry(body=indexed[i][0]) for i in (0, 1)]
            for account in ('A', 'B', None):
                ctx = replace(self.ctx, account=account, lost=[])
                written = tool_writer.project(entries, ctx, ())
                self.assertEqual(written[0][0][1]['namespace'], ns)
                output = written[1][0][1]['output']
                self.assertEqual(output[:2], blocks[:2])
                self.assertEqual('sealed' in json.dumps(output), account == 'A')
                self.assertEqual(bool(ctx.lost), account != 'A')

    def test_notifications_and_printed_content_are_distinct_from_inner_stdout(self):
        """An exec notification is not the terminal result, and inner stdout stays with the display action."""
        call = cells.exec_call('cell', 'notify("progress"); text("filtered")')
        notify = dict(calls.tool_output(call, 'progress'), name='exec')
        inner = {'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': command('nested')}}
        result = cells.cell_output('cell', [{'type': 'input_text', 'text': 'filtered'}], wall_time_ms=100)
        rows = [response(call), response(notify), inner, response(result)]
        by_row = tool_reader.project(rows, [self.ctx]*4, [shell])
        self.assertEqual(sorted(by_row), [0, 1, 3])
        self.assertEqual(by_row[1][0].detail.actions, ())
        final = by_row[3][0]
        self.assertEqual(final.content[0].text, 'filtered')
        self.assertEqual(final.detail.actions[0].result.content[0].text, 'inner')
        entries = [n.Entry(body=by_row[i][0]) for i in sorted(by_row)]
        rendered = tool_writer.project(entries, self.ctx, [shell])
        self.assertEqual(rendered[0][0][1]['input'], call['input'])
        self.assertEqual(rendered[1][0][1]['name'], 'exec')
        self.assertEqual(rendered[2][0][0], 'display')
        self.assertEqual(rendered[2][1][1]['output'], result['output'])
        self.assertEqual(rendered[2][1][1]['call_id'], rendered[1][0][1]['call_id'])

    def test_single_call_nested_display_identity(self):
        """A JS wrapper needs a separate display record without a second API tool pair."""
        call = n.ToolCall(call_id='cmd', arguments=n.ShellArgs(command='printf inner'))
        result = n.ToolResult(call_id='cmd', content=(n.TextPart(text='inner'),),
                              detail=n.ShellDetail(state='completed', exit_code=0))
        rows = tool_writer.project([n.Entry(body=call), n.Entry(body=result)], self.ctx, [shell])
        outer = rows[0][0][1]
        self.assertEqual(outer['name'], 'exec')
        self.assertEqual(rows[1][0][0], 'display')
        self.assertNotEqual(rows[1][0][1]['id'], outer['call_id'])
        self.assertEqual(rows[1][1][1]['call_id'], outer['call_id'])
        body = cells.parse_output(rows[1][1][1]['output'])
        self.assertEqual(json.loads(body['content'][0]['text']), {'output': 'inner', 'exit_code': 0})
        # The schema also allows fractional milliseconds.
        script = cells.cell_output('call', wall_time_ms=56.3)
        self.assertEqual(cells.parse_output(script['output'])['wall_time_ms'], 100)

    def test_completed_spawn_uses_launch_identity(self):
        """A foreground answer must reference the generated child even after wrapping the launch in JS."""
        class Launch:
            @staticmethod
            def write(call, result, *, ctx):
                payload = calls.tool_call('spawn_agent', {'message': 'work'}, call.call_id, namespace='multi_agent_v1')
                return (Native(call=payload, output='{"agent_id":"child"}'),)

        call = n.ToolCall(call_id='old', arguments=n.SpawnAgentArgs(prompt='work'))
        result = n.ToolResult(call_id='old', detail=n.SpawnAgentDetail(outcome='completed'),
                              content=(n.TextPart(text='answer'),))
        for mode, expected in [('direct', 'spawn_agent'), ('code_mode', 'exec')]:
            self.ctx.target = replace(self.ctx.target, multi_agent_version='v1', tool_mode=mode)
            rows = tool_writer.project([n.Entry(body=call), n.Entry(body=result)], self.ctx, [Launch])
            outer = rows[0][0][1]
            self.assertEqual(outer['name'], expected)
            self.assertEqual([kind for kind, _ in rows[1]], ['response_item', 'notice'])
            notice = rows[1][1][1].body
            self.assertEqual(notice.task_id, 'child')
            self.assertEqual(notice.started_by, outer['call_id'])
            self.assertEqual(notice.content, result.content)

    def test_rejection_never_becomes_stdout(self):
        """The rejection template must stay out of canonical content and return only on native write."""
        call = calls.tool_call('example', {}, 'c')
        output = calls.tool_output(call, 'aborted before dispatch')
        by_row = tool_reader.project([response(call), response(output)], [self.ctx]*2, ())
        stopped = by_row[1][0]
        self.assertEqual(stopped.content, ())
        self.assertFalse(stopped.interruption.started)
        self.assertEqual(stopped.interruption.kind, 'cancelled')
        rendered = tool_writer.project([n.Entry(body=by_row[i][0]) for i in (0, 1)], self.ctx, ())
        self.assertEqual(rendered[1][0][1]['output'], output['output'])

    def test_interrupted_scripts_keep_completed_work(self):
        """An interrupted script still has real nested actions that must survive replay."""
        call = cells.exec_call('cell', 'text(1)')
        inner = {'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': command('done')}}
        rows = [response(call), inner, response(calls.tool_output(call, 'aborted by user after 1.5s'))]
        indexed = tool_reader.project(rows, [self.ctx]*3, [shell])
        result = indexed[2][0]
        self.assertEqual(result.interruption.kind, 'cancelled')
        self.assertEqual(result.detail.actions[0].result.content[0].text, 'inner')
        rendered = tool_writer.project([n.Entry(body=indexed[i][0]) for i in (0, 2)], self.ctx, [shell])
        self.assertEqual(rendered[1][0][1]['type'], 'CommandExecution')
        self.assertEqual(rendered[1][1][1]['output'], 'aborted by user after 1.5s')

    def test_display_only_actions_reach_typed_handlers(self):
        """Filtering display items too early silently loses async messages, stdin and legacy generated images."""
        stdin = dict(command('stdin'), source='unified_exec_interaction', process_id='41',
                     interaction_input='answer', aggregated_output='ok')
        message = {'type': 'AgentMessage', 'id': 'notice', 'delivery': 'async',
                   'content': [{'type': 'Text', 'text': 'ready'}]}
        inner = [{'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': item}}
                 for item in (stdin, message)]
        rows = [response(cells.exec_call('cell', 'text(1)')), *inner, response(cells.cell_output('cell'))]
        indexed = tool_reader.project(rows, [self.ctx]*4, [shell, agent_tools], history_mode='paginated')
        self.assertEqual(sorted(indexed), [0, 3])
        interaction, notice = indexed[3][0].detail.actions
        self.assertEqual(interaction.call.arguments, n.TaskControlArgs(action='send_input', task_id='41', input='answer'))
        self.assertEqual(interaction.result.content, (n.TextPart(text='ok'),))
        self.assertEqual(notice.call.arguments, n.MessageUserArgs(message='ready'))
        image = {'type': 'image_generation_end', 'call_id': 'image', 'status': 'completed',
                 'file_id': 'file_99', 'revised_prompt': 'blue cube'}
        legacy = [rows[0], {'type': 'event_msg', 'payload': image}, rows[-1]]
        indexed = tool_reader.project(legacy, [self.ctx]*3, [network_tools], history_mode='legacy')
        generated, = indexed[2][0].detail.actions
        self.assertEqual(generated.call.tool, 'generate_image')
        self.assertEqual(generated.result.content[0].file_id, 'file_99')

    def test_interruption_reports_only_unrepresented_fields(self):
        """An interruption can retain a reason but omit who blocked it, feedback or a time limit."""
        def losses(interruption, args=n.ShellArgs(command='pwd')):
            call = n.ToolCall(call_id='x', arguments=args)
            result = n.ToolResult(call_id='x', tool=call.tool, interruption=interruption)
            ctx = replace(self.ctx, lost=[])
            tool_writer.project([n.Entry(body=call), n.Entry(body=result)], ctx, [shell, mcp])
            return ' '.join(ctx.lost)

        blocked = n.Interruption(kind='blocked', by='hook', reason='private reason', started=False)
        self.assertFalse(losses(blocked))
        self.assertIn('by', losses(replace(blocked, by='plugin')))
        missing = losses(replace(blocked, feedback='private feedback'))
        self.assertIn('feedback', missing)
        self.assertNotIn('reason', missing)
        self.assertNotIn('private', missing)
        self.assertIn('reason', losses(n.Interruption(kind='cancelled', reason='private')))
        timeout = n.Interruption(kind='timed_out', timeout_ms=123, by='harness')
        self.assertIn('timeout_ms', losses(timeout))
        self.assertFalse(losses(timeout, n.McpCallArgs(server='example', tool='read')))

    def test_interrupted_calls_keep_direct_shape(self):
        """An interruption cannot replace a JS cell header or turn a tool-search array into prose."""
        for args, expected in ((n.ToolSearchArgs(query='x'), 'tool_search_call'),
                               (n.ShellArgs(command='pwd'), 'function_call'),
                               (n.McpCallArgs(server='example', tool='read'), 'function_call')):
            call = n.ToolCall(call_id='old', arguments=args)
            result = n.ToolResult(call_id='old', tool=call.tool, interruption=n.Interruption(kind='rejected', by='user'))
            plan = tool_writer.project([n.Entry(body=call), n.Entry(body=result)], self.ctx, [shell, mcp, network_tools])
            self.assertEqual(plan[0][0][1]['type'], expected)
            output = plan[1][-1][1]
            if expected == 'tool_search_call':
                self.assertEqual(output['tools'], [])
                self.assertEqual(output['status'], 'completed')
            else:
                self.assertIn('rejected', output['output'])

    def test_direct_script_poll_is_a_foreign_pair(self):
        """A direct model cannot use wait to resume a Code Mode cell."""
        self.ctx.target = replace(self.ctx.target, tool_mode='direct')
        for action in ('poll', 'kill'):
            call = n.ToolCall(call_id='c', arguments=n.TaskControlArgs(action=action, task_id='cell', script=True))
            result = n.ToolResult(call_id='c', detail=n.TaskControlDetail(outcome='ok', state='RUNNING'))
            plan = tool_writer.project([n.Entry(body=b) for b in (call, result)], self.ctx, [shell])
            self.assertEqual(plan[0][0][1]['name'], 'task_control')
            self.assertEqual(json.loads(plan[0][0][1]['arguments']), n.to_data(call.arguments))
            self.assertEqual(json.loads(plan[1][0][1]['output']), n.to_data(result.detail))

    def test_direct_mode_projects_script_actions(self):
        """Direct-only destinations must see the recorded command and its output without executing any JS."""
        self.ctx.target = replace(self.ctx.target, tool_mode='direct')
        inner = n.ToolCall(call_id='cmd', arguments=n.ShellArgs(command='printf inside'))
        output = n.ToolResult(call_id='cmd', content=(n.TextPart(text='inside'),),
                              detail=n.ShellDetail(state='completed', exit_code=0))
        detail = n.RunScriptDetail(outcome='completed', actions=(n.ScriptAction(call=inner, result=output),))
        call = n.ToolCall(call_id='js', arguments=n.RunScriptArgs(source='text("filtered")'))
        result = n.ToolResult(call_id='js', detail=detail, content=(n.TextPart(text='filtered'),))
        plan = tool_writer.project([n.Entry(body=call), n.Entry(body=result)], self.ctx, [shell])
        self.assertEqual(plan[0][0][1]['name'], 'exec_command')
        self.assertEqual(plan[0][0][1]['call_id'], plan[1][-1][1]['call_id'])
        self.assertIn('inside', plan[1][-1][1]['output'])
        self.assertNotIn('filtered', json.dumps(plan))
        self.assertTrue(self.ctx.lost)
        running = replace(result, detail=n.RunScriptDetail(outcome='running', cell_id='cell-7'))
        plan = tool_writer.project([n.Entry(body=call), n.Entry(body=running)], self.ctx, [shell])
        self.assertEqual(plan[0][0][1]['name'], 'run_script')
        self.assertEqual(cells.parse_output(plan[1][0][1]['output'])['cell_id'], 'cell-7')

    def test_raw_pdf_has_no_nested_tool(self):
        """Code Mode cannot invoke the foreign read_file name used for an unsupported PDF."""
        call = n.ToolCall(call_id='pdf', arguments=n.ReadFileArgs(path='spec.pdf'))
        result = n.ToolResult(call_id='pdf', detail=n.ReadFileDetail(outcome='ok'),
                              content=(n.FilePart(mime_type='application/pdf', data=b'%PDF-1.7'),))
        for batch in ((call,), (call, result)):
            plan = tool_writer.project([n.Entry(body=body) for body in batch], self.ctx, [file_tools])
            self.assertEqual(plan[0][0][1]['type'], 'function_call')
            self.assertEqual(plan[0][0][1]['name'], 'read_file')
            self.assertNotIn('tools.read_file', json.dumps(plan))

    def test_referenced_media_stays_direct(self):
        """Code Mode helpers require inline bytes and cannot dereference an external file ID."""
        call = n.ToolCall(call_id='img', arguments=n.ReadFileArgs(path='shot.png'))
        result = n.ToolResult(call_id='img', detail=n.ReadFileDetail(outcome='ok'),
                              content=(n.ImagePart(file_id='file_1'),))
        self.ctx.model = self.ctx.target.model
        plan = tool_writer.project([n.Entry(body=call), n.Entry(body=result)], self.ctx, [file_tools])
        self.assertEqual(plan[0][0][1]['name'], 'view_image')
        self.assertEqual(plan[1][-1][1]['output'][0]['file_id'], 'file_1')
        for body in ([{'type': 'input_image', 'file_id': 'file_1'}], {'file_id': 'file_1'}):
            with self.assertRaises(ValueError):
                cells.one_call(plan[0][0][1], body)

    def test_foreign_calls_preserve_namespace_and_avoid_codex_dispatch(self):
        """A foreign tool named like a built-in must stay foreign even on a later Codex import."""
        self.ctx.target = replace(self.ctx.target, multi_agent_version='v1')
        for args, expected, namespace, value in (
            (n.OtherToolArgs(name='spawn_agent', namespace='acme', arguments='raw'),
             'foreign_spawn_agent', 'acme', {'input': 'raw'}),
            (n.OtherToolArgs(name='acme'), 'acme', None, {}),
            (n.OtherToolArgs(name='lookup', namespace='acme', arguments={'query': 0}),
             'lookup', 'acme', {'query': 0}),
            (n.OtherToolArgs(name='mcp__demo__lookup', arguments=[1, 2]),
             'foreign_mcp__demo__lookup', None, {'input': [1, 2]}),
            (n.OtherToolArgs(name='lookup', namespace='mcp__demo'),
             'foreign_lookup', 'foreign_mcp__demo', {}),
            (n.StopAgentArgs(all=True), 'foreign_stop_agent', None, {'targets': [], 'all': True}),
            (n.WaitAgentArgs(), 'foreign_wait_agent', None, {}),
            (n.ListAgentsArgs(), 'foreign_list_agents', None, {}),
        ):
            with self.subTest(name=expected, namespace=namespace):
                handlers = [mcp, agent_tools]
                plan = tool_writer.project([n.Entry(body=n.ToolCall(call_id='x', arguments=args))],
                                           self.ctx, handlers)
                payload = plan[0][0][1]
                self.assertEqual((payload['name'], payload.get('namespace')), (expected, namespace))
                self.assertEqual(json.loads(payload['arguments']), value)
                decoded = tool_reader.project([response(payload)], [self.ctx], handlers)
                self.assertEqual(decoded[0][0].tool, 'other_tool')

    def test_foreign_encrypted_top_level(self):
        """Unrecognized tools can carry encrypted content independently of argument markers."""
        ctx = replace(self.ctx, account='A', provider='openai')
        call = dict(calls.tool_call('example', {}, 'x'), encrypted_content='sealed')
        indexed = tool_reader.project([response(call)], [ctx], ())
        for provider, allowed in (('openai', True), ('other', False)):
            plan = tool_writer.project([n.Entry(body=indexed[0][0])], replace(ctx, provider=provider), ())
            self.assertEqual('sealed' in json.dumps(plan), allowed)

    def test_subagent_without_an_approver_did_not_run_the_app_action(self):
        """A policy refusal before dispatch must not imply an app action had effects."""
        message = (
            'This action requires human approval, which is unavailable in this subagent. '
            'The action was not executed. Report the proposed action and target account to the '
            'user-facing root agent so it can request approval and perform the action if permitted. '
            'Do not retry this action yourself.'
        )
        call = calls.tool_call('send', {}, 'a', namespace='mcp__codex_apps__mail')
        item = display.mcp('a', 'codex_apps', 'send', {}, error=message, duration_ms=0)
        event = {'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': item}}
        header = {'type': 'input_text', 'text': 'Wall time: 0.0000 seconds\nOutput:'}

        def answer(text):
            return response(calls.tool_output(call, [header, {'type': 'input_text', 'text': text}]))

        for middle in ([], [event]):
            rows = [response(call), *middle, answer(message)]
            entries = tool_reader.project(rows, [self.ctx]*len(rows), [mcp], history_mode='paginated')
            result, = entries[len(rows)-1]
            self.assertEqual(result.interruption, n.Interruption(kind='blocked', by='rule', started=False))
            self.assertEqual(result.content, ())

        for rows in ([response(call), answer(message + ' More details.')],
                     [response(dict(call, namespace='mcp__other')), answer(message)]):
            self.assertIsNone(tool_reader.project(rows, [self.ctx]*2, [mcp])[1][0].interruption)
        rows = [response(cells.exec_call('cell', 'text(1)')), event, response(cells.cell_output('cell'))]
        entries = tool_reader.project(rows, [self.ctx]*3, [mcp], history_mode='paginated')
        action, = entries[2][0].detail.actions
        self.assertEqual(action.result.interruption, result.interruption)
        native, = mcp.write(action.call, action.result, ctx=self.ctx)
        self.assertEqual(native.item['error']['message'], message)

    def test_mcp_non_prefixed_servers(self):
        """The MCP JS content helper is required even for servers with no mcp__ prefix."""
        for setting, name in ((True, 'docs'), (False, 'mcp__docs'),
                              ({'enabled': True, 'server_names': ['docs']}, 'docs'),
                              ({'enabled': True, 'server_names': ['elsewhere']}, 'mcp__docs')):
            settings = {'features': {'non_prefixed_mcp_tool_names': setting}}
            self.ctx.target = target.resolve(model='gpt-6.1-terra', settings=settings)
            call = n.ToolCall(call_id='m', arguments=n.McpCallArgs(server='docs', tool='read', arguments={}))
            result = n.ToolResult(call_id='m', detail=n.McpCallDetail(outcome='ok'), content=(n.TextPart(text='text'),))
            plan = tool_writer.project([n.Entry(body=call), n.Entry(body=result)], self.ctx, [mcp])
            script = plan[0][0][1]['input']
            self.assertIn('tools.' + name + '__read(', script)
            self.assertIn('content(block)', script)

    def test_mcp_routing_without_display_item(self):
        """An unanswered call cannot rely on a display row to recover a connector ID or unsanitized server."""
        self.ctx.target = replace(self.ctx.target, direct_servers=frozenset({'my server'}),
                                  direct_connectors=frozenset({'drive-id'}), strict_third_party=False)
        for args, expected in [
            (n.McpCallArgs(server='codex_apps', tool='Drive_search', connector_name='Drive',
                           connector_id='drive-id'), 'function_call'),
            (n.McpCallArgs(server='my server', tool='lookup'), 'function_call'),
            (n.McpCallArgs(server='other', tool='lookup'), 'custom_tool_call'),
        ]:
            entry = n.Entry(body=n.ToolCall(call_id='m', arguments=args, unanswered=True))
            rows = tool_writer.project([entry], self.ctx, [mcp])
            (kind, payload), = rows[0]
            self.assertEqual((kind, payload['type']), ('response_item', expected))
        self.assertEqual(self.ctx.lost, [])

    def test_mcp_ciphertext_stays_out_of_scripts(self):
        """A public call with an encrypted answer must stay direct only when the answer can be restored."""
        ctx = replace(self.ctx, model=self.ctx.target.model, provider='openai', account='same')
        secret = ctx.opaque(mcp.CONTENT_FORMAT, {'encrypted_content': 'ciphertext'})
        args = n.McpCallArgs(server='example', tool='read', arguments={})
        call = n.ToolCall(call_id='m', arguments=args)
        result = n.ToolResult(call_id='m', detail=n.McpCallDetail(outcome='ok'), content=(secret,))
        for account, provider in [('same', 'openai'), (None, 'openai'), ('other', 'openai'), ('same', 'other')]:
            dest = replace(ctx, account=account, provider=provider, lost=[])
            rows = tool_writer.project([n.Entry(body=call), n.Entry(body=result)], dest, [mcp])
            allowed = account == 'same' and provider == 'openai'
            self.assertEqual(rows[0][0][1]['type'], 'function_call' if allowed else 'custom_tool_call')
            self.assertEqual('ciphertext' in json.dumps(rows), allowed)
            self.assertEqual(bool(dest.lost), not allowed)
            if allowed:
                self.assertIn({'type': 'encrypted_content', 'encrypted_content': 'ciphertext'},
                              rows[1][-1][1]['output'])
            else:
                self.assertIn('Result lost in transcript', json.dumps(rows))

    def test_mcp_timeout_round_trip(self):
        """A timeout behind an MCP header must be classified and must not become a second payload."""
        call = calls.tool_call('read', {}, 'x', namespace='mcp__server')
        message = 'tool call error: timed out awaiting tools/call after 300s'
        header = 'Wall time: 300.0000 seconds\nOutput:'
        self.ctx.target = replace(self.ctx.target, tool_mode='direct')
        for body in (header + '\n' + message, [{'type': 'input_text', 'text': t} for t in (header, message)]):
            output = calls.tool_output(call, body)
            indexed = tool_reader.project([response(call), response(output)], [self.ctx]*2, [mcp])
            result = indexed[1][0]
            self.assertEqual(result.tool, 'mcp_call')
            self.assertEqual(result.content, ())
            self.assertEqual(result.interruption.timeout_ms, 300000)
            rendered = tool_writer.project([n.Entry(body=indexed[i][0]) for i in (0, 1)], self.ctx, [mcp])
            self.assertEqual(rendered[1][-1][1]['output'], body)
            self.assertFalse(self.ctx.lost)

    def test_non_prefixed_mcp_rejection(self):
        """A rejected call may have no MCP display row to identify its output header."""
        call = calls.tool_call('read', {}, 'x', namespace='docs')
        output = calls.tool_output(call, 'Wall time: 0.1000 seconds\nOutput:\nrejected by user')
        ctx = replace(self.ctx, non_prefixed_servers=('docs',))
        indexed = tool_reader.project([response(call), response(output)], [ctx]*2, [mcp])
        self.assertEqual(indexed[1][0].tool, 'mcp_call')
        self.assertEqual(indexed[1][0].interruption.kind, 'rejected')

    def test_resume_agent_does_not_hide_an_unrelated_plugin_call(self):
        """Only the V1 operation is unrepresentable; its namesake on an arbitrary server survives."""
        rows = []
        for namespace in ('multi_agent_v1', 'mcp__server'):
            call = calls.tool_call('resume_agent', {}, namespace, namespace=namespace)
            rows.extend([response(call), response(calls.tool_output(call, 'result'))])
        indexed = tool_reader.project(rows, [self.ctx]*4, ())
        self.assertEqual(sorted(indexed), [2, 3])
        self.assertEqual(len(self.ctx.lost), 1)

    def test_task_control_kill_requires_prior_shell_identity_without_lookahead(self):
        """Non-script kill emits write_stdin Ctrl-C only for tasks affirmatively proven as shells before that position."""
        def shell_pair(cid, tid, *, abandoned=False):
            return (
                n.Entry(body=n.ToolCall(call_id=cid, arguments=n.ShellArgs(command='sleep 60')), abandoned=abandoned),
                n.Entry(body=n.ToolResult(call_id=cid, detail=n.ShellDetail(state='running', task_id=tid)),
                        abandoned=abandoned),
            )

        def kill_pair(cid, tid):
            return (
                n.Entry(body=n.ToolCall(call_id=cid, arguments=n.TaskControlArgs(action='kill', task_id=tid))),
                n.Entry(body=n.ToolResult(call_id=cid, detail=n.TaskControlDetail(outcome='ok', state='killed'))),
            )

        def call_name(row_list):
            for kind, payload in row_list:
                if kind == 'response_item':
                    return payload['name']
            return None

        direct = replace(self.ctx, target=replace(self.ctx.target, tool_mode='direct'))

        # Unknown task, non-shell tasks (monitor, workflow, mcp, agent, TaskNotice(monitor)), abandoned shell,
        # and future shell (parallel or later) must all stay foreign pairs.
        non_shell_entries = [
            *kill_pair('k-unknown', 'u1'),
            n.Entry(body=n.ToolCall(call_id='m1', arguments=n.MonitorArgs(command='watch'))),
            n.Entry(body=n.ToolResult(call_id='m1', detail=n.MonitorDetail(outcome='started', task_id='mon-1'))),
            *kill_pair('k-mon', 'mon-1'),
            n.Entry(body=n.ToolCall(call_id='w1', arguments=n.RunWorkflowArgs(description='wf'))),
            n.Entry(body=n.ToolResult(call_id='w1', detail=n.RunWorkflowDetail(outcome='started', task_id='wf-1'))),
            *kill_pair('k-wf', 'wf-1'),
            n.Entry(body=n.TaskNotice(task_id='not-1', task_kind='agent', status='running')),
            *kill_pair('k-agent-notice', 'not-1'),
            *shell_pair('ab1', 'ab-1', abandoned=True),
            *kill_pair('k-abandoned', 'ab-1'),
            # Parallel call: kill issued before shell result arrives (no future lookahead).
            n.Entry(body=n.ToolCall(call_id='sh-lat', arguments=n.ShellArgs(command='sleep 60'))),
            n.Entry(body=n.ToolCall(call_id='k-lat', arguments=n.TaskControlArgs(action='kill', task_id='lat-1'))),
            n.Entry(body=n.ToolResult(call_id='sh-lat', detail=n.ShellDetail(state='running', task_id='lat-1'))),
            n.Entry(body=n.ToolResult(call_id='k-lat', detail=n.TaskControlDetail(outcome='ok', state='killed'))),
            # Task ID reuse: shell first, then non-shell monitor reuses the same ID before kill.
            *shell_pair('sh-re', 'reuse-1'),
            n.Entry(body=n.ToolCall(call_id='m-re', arguments=n.MonitorArgs(command='watch'))),
            n.Entry(body=n.ToolResult(call_id='m-re', detail=n.MonitorDetail(outcome='started', task_id='reuse-1'))),
            *kill_pair('k-reuse', 'reuse-1'),
        ]
        plan = tool_writer.project(non_shell_entries, direct, [shell])
        for idx, entry in enumerate(non_shell_entries):
            if isinstance(entry.body, n.ToolCall) and entry.body.tool == 'task_control':
                self.assertEqual(call_name(plan[idx]), 'task_control', msg=f'expected foreign pair for {entry.body.call_id}')

        # Positive cases: prior shell, TaskNotice(shell), nested RunScriptDetail.actions, and Compaction.kept.
        nested_shell = n.ScriptAction(
            call=n.ToolCall(call_id='ns1', arguments=n.ShellArgs(command='sleep 60')),
            result=n.ToolResult(call_id='ns1', detail=n.ShellDetail(state='running', task_id='nested-1')),
        )
        pos_entries = [
            *shell_pair('sh1', 'sh-1'),
            *kill_pair('k-sh1', 'sh-1'),
            n.Entry(body=n.TaskNotice(task_id='notice-sh', task_kind='shell', status='running')),
            *kill_pair('k-notice-sh', 'notice-sh'),
            n.Entry(body=n.ToolCall(call_id='rs1', arguments=n.RunScriptArgs(source='await tools.exec_command({})'))),
            n.Entry(body=n.ToolResult(call_id='rs1', detail=n.RunScriptDetail(
                outcome='completed', actions=(nested_shell,),
            ))),
            *kill_pair('k-nested', 'nested-1'),
            n.Entry(body=n.Compaction(summary='cp', kept=shell_pair('cp-sh', 'kept-1'))),
            *kill_pair('k-kept', 'kept-1'),
        ]
        pos_plan = tool_writer.project(pos_entries, direct, [shell])
        for idx, entry in enumerate(pos_entries):
            if isinstance(entry.body, n.ToolCall) and entry.body.tool == 'task_control':
                self.assertEqual(call_name(pos_plan[idx]), 'write_stdin', msg=f'expected write_stdin for {entry.body.call_id}')
                payload = next(p for k, p in pos_plan[idx] if k == 'response_item')
                self.assertEqual(json.loads(payload['arguments'])['chars'], '\x03')

        # Direct-mode run_script expansion advances shell identity sequentially across actions without lookahead.
        ordered_script = n.ToolResult(
            call_id='rs-dir',
            detail=n.RunScriptDetail(outcome='completed', actions=(
                n.ScriptAction(
                    call=n.ToolCall(call_id='k-early', arguments=n.TaskControlArgs(action='kill', task_id='in-1')),
                    result=n.ToolResult(call_id='k-early', detail=n.TaskControlDetail(outcome='ok')),
                ),
                n.ScriptAction(
                    call=n.ToolCall(call_id='s-in', arguments=n.ShellArgs(command='sleep 60')),
                    result=n.ToolResult(call_id='s-in', detail=n.ShellDetail(state='running', task_id='in-1')),
                ),
                n.ScriptAction(
                    call=n.ToolCall(call_id='k-after', arguments=n.TaskControlArgs(action='kill', task_id='in-1')),
                    result=n.ToolResult(call_id='k-after', detail=n.TaskControlDetail(outcome='ok')),
                ),
            )),
        )
        dir_plan = tool_writer.project(
            [n.Entry(body=n.ToolCall(call_id='rs-dir', arguments=n.RunScriptArgs(source=''))),
             n.Entry(body=ordered_script)],
            replace(direct, lost=[]), [shell],
        )
        direct_calls = [p['name'] for k, p in dir_plan[0] if k == 'response_item']
        self.assertEqual(direct_calls, ['task_control', 'exec_command', 'write_stdin'])

        # Full writer.build across turns and inside Compaction.kept (sees pre-compaction shell, never future turn).
        from multiverse.harnesses.codex.normalization import conversation, writer
        t1 = n.Turn(entries=shell_pair('t1-sh', 'pre-cp'))
        t2 = n.Turn(entries=(
            n.Entry(body=n.Compaction(
                summary='mid',
                kept=(*kill_pair('cp-k-pre', 'pre-cp'), *kill_pair('cp-k-fut', 'post-cp')),
            )),
        ))
        t3 = n.Turn(entries=(*shell_pair('t3-sh', 'post-cp'), *kill_pair('t3-k-pre', 'pre-cp')))
        history, _ = writer.build(
            n.NormalizedTranscript(turns=(t1, t2, t3)), cwd='/work', destination=direct.target,
            conversation=conversation, handlers=(shell,),
        )
        compacted = next(r['payload'] for r in history.rows if r['type'] == 'compacted')
        kept_calls = [item['name'] for item in compacted['replacement_history'] if item.get('type') == 'function_call']
        self.assertEqual(kept_calls, ['write_stdin', 'task_control'])
        t3_calls = [r['payload']['name'] for r in history.rows
                    if r['type'] == 'response_item' and r['payload'].get('type') == 'function_call']
        self.assertEqual(t3_calls[-2:], ['exec_command', 'write_stdin'])
