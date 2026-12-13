"""Codex Code Mode translation over synthetic rollout rows, with no JS evaluator."""
import json
import unittest

from isolation import isolate
from multiverse.harnesses.codex.normalization import cells


def response(payload):
    return {'type': 'response_item', 'payload': payload}


def event(kind, **fields):
    return {'type': 'event_msg', 'payload': {'type': kind, **fields}}


def display(identifier, item_type='CommandExecution', *, turn='t', **fields):
    return event('item_completed', turn_id=turn, item={'type': item_type, 'id': identifier, **fields})


def function(name, arguments, *, namespace=None):
    return {'type': 'function_call', 'name': name, 'namespace': namespace, 'call_id': 'call',
            'arguments': json.dumps(arguments)}


class CodexCellsTest(unittest.TestCase):
    def setUp(self):
        isolate(self)

    def test_directive_and_wait_presence(self):
        """Rewriting JS whitespace or filling absent wait defaults loses the original script and its yield policy."""
        for pragma in ('', ' // @exec: { "max_output_tokens": 0, "yield_time_ms": 123 }\r\n',
                       '// @exec: {"unknown":1}\n', '// @exec: {"yield_time_ms":9007199254740992}\n',
                       '// @exec: {"max_output_tokens":true}\n', '// @exec: not JSON\n'):
            code = '\ntext("Ω")\r\n'
            parsed = cells.parse_exec_source(pragma + code)
            if '123' in pragma:
                self.assertEqual((parsed['source'], parsed['yield_time_ms'], parsed['max_output_tokens']),
                                 (code, 123, 0))
            else:
                self.assertEqual(parsed, {'source': pragma + code})
            self.assertEqual(cells.exec_call('c', **parsed)['input'], pragma + code)
        for options in ({}, {'yield_time_ms': 0, 'max_tokens': 20, 'terminate': False}, {'terminate': True}):
            args = cells.parse_wait(cells.wait_call('w', 'x', **options))
            self.assertEqual(args, {'cell_id': 'x', **options})
        for arguments in ({'cell_id': 1}, {'cell_id': 'x', 'yield_time_ms': -1}, {'cell_id': 'x', 'terminate': 1}):
            self.assertIsNone(cells.parse_wait(function('wait', arguments)))
        self.assertIsNone(cells.parse_wait(function('wait', {'cell_id': 'x'}, namespace='mcp__example')))

    def test_output_preserves_status_media_and_timing(self):
        """Header-only replies are strings, but splitting on every Output: in mixed results can corrupt user data."""
        bodies = [
            'Script completed\nWall time 0.0 seconds\nOutput:\n',
            'Script running with cell ID c2\nWall time 30.2 seconds\nOutput:\n',
            'Script terminated\nOutput:\n',
            [{'type': 'input_text', 'text': 'Script failed\nWall time 1.250 seconds '
               '(code-mode 1.251 seconds; overhead -0.001 seconds)\nOutput:\n'},
             {'type': 'input_image', 'image_url': 'data:image/png;base64,YQ=='},
             {'type': 'input_text', 'text': 'Script error:\nOutput:\nfailed'}],
        ]
        for body, outcome, duration in zip(bodies, ('completed', 'running', 'terminated', 'failed'),
                                          (0, 30200, None, 1250), strict=True):
            parsed = cells.parse_output(body)
            self.assertEqual((parsed['outcome'], parsed.get('wall_time_ms')), (outcome, duration))
            self.assertEqual(cells.cell_output('id', **parsed)['output'], body)
        self.assertEqual(cells.parse_output(bodies[1])['cell_id'], 'c2')
        self.assertIsNone(cells.parse_output('aborted by user after 1.2s'))

    def test_one_call_escapes_arguments_and_forwards_typed_results(self):
        """Unquoted multiline input could become executable JS and a shell exit must stay distinct from script failure."""
        argument = 'printf \'%s\' "${name}"\n`x`\\'
        result = {'output': 'bad', 'exit_code': 7, 'wall_time_seconds': 0.09}
        call, output = cells.one_call(function('exec_command', {'cmd': argument}), result, wall_time_ms=90)
        self.assertEqual(call['type'], 'custom_tool_call')
        self.assertEqual(call['input'], 'text(await tools.exec_command({"cmd":' + json.dumps(argument) + '}))')
        self.assertEqual((output['type'], output['call_id']), ('custom_tool_call_output', call['call_id']))
        parsed = cells.parse_output(output['output'])
        self.assertEqual(parsed['outcome'], 'completed')
        self.assertEqual(json.loads(parsed['content'][0]['text']), result)
        patch = {'type': 'custom_tool_call', 'name': 'apply_patch', 'input': argument, 'call_id': 'patch'}
        call, output = cells.one_call(patch, {})
        self.assertEqual(call['input'], f'text(await tools.apply_patch({json.dumps(argument)}))')
        self.assertNotIn('wall_time_ms', cells.parse_output(output['output']))
        for namespace, name, expected in (('functions', 'clock', 'clock'), ('clock', 'curr_time', 'clock__curr_time'),
                                          ('mcp__a-', 'x.y', 'mcp__a___x_y'), ('9svc_', '_x', '_svc__x')):
            call, _ = cells.one_call(function(name, {'__proto__': 'field'}, namespace=namespace), 'ok')
            self.assertTrue(call['input'].startswith('text(await tools.' + expected + '(JSON.parse('))
        with self.assertRaises(ValueError):
            cells.one_call(cells.wait_call('w', 'id'), {})

    def test_media_prints_as_native_blocks(self):
        """An ordinary text() call would expose image bytes as JSON and lose inline media."""
        image_url = 'data:image/png;base64,AAAA'
        image = {'type': 'input_image', 'image_url': image_url, 'detail': 'high'}
        hint = {'type': 'input_text', 'text': 'saved'}
        call, output = cells.one_call(function('imagegen', {'prompt': 'cat'}, namespace='image_gen'),
                                      {'image_url': image_url, 'output_hint': 'saved'})
        self.assertIn('generatedImage(await tools.image_gen__imagegen(', call['input'])
        self.assertEqual(cells.parse_output(output['output'])['content'], [image, hint])
        result = {'_meta': {'private': 'client only'}, 'content': [
            {'type': 'text', 'text': 'saved'}, {'type': 'image', 'data': 'AAAA', 'mimeType': 'image/png'},
            {'type': 'audio', 'data': 'data:audio/ogg;base64,AA=='}], 'structuredContent': {'n': 1}}
        call, output = cells.one_call(function('look', {}, namespace='mcp__example'), result)
        self.assertEqual(call['input'].count('await tools.'), 1)
        self.assertEqual(cells.parse_output(output['output'])['content'], [
            hint, image, {'type': 'input_audio', 'audio_url': 'data:audio/ogg;base64,AA=='},
            {'type': 'input_text', 'text': '{"n":1}'}])
        encrypted = {'type': 'text', 'text': 'opaque', '_meta': {'codex/encryptedContent': True}}
        with self.assertRaises(ValueError):
            cells.one_call(function('look', {}, namespace='mcp__example'), {'content': [encrypted]})

    def test_notifications_and_repeated_waits_keep_a_single_span(self):
        """A notify or a yielded wait shares a cell without ending it, even when its text resembles the final output."""
        notice = {'type': 'custom_tool_call_output', 'name': 'exec', 'call_id': 'e',
                  'output': 'Script completed\nWall time 0.0 seconds\nOutput:\n'}
        rows = [response(cells.exec_call('e', 'notify("a")')), response(notice), display('before'),
                response(cells.cell_output('e', outcome='running', cell_id='7')), response(notice),
                response(cells.wait_call('poll', '7')), display('middle', 'McpToolCall'),
                response(cells.cell_output('poll', outcome='running', cell_id='7', wait=True)),
                display('patch', 'FileChange'), response(cells.wait_call('stop', '7', terminate=True)),
                display('search', 'Extension', kind='web.search'),
                response(cells.cell_output('stop', outcome='terminated', wait=True)), display('late')]
        actions = cells.project_actions(iter(rows))
        self.assertEqual([(a.index, a.exec_index) for a in actions],
                         [(2, 0), (6, 0), (8, 0), (10, 0), (12, None)])
        self.assertTrue(cells.is_notification(notice))
        # An item ID is not a call ID, even if the strings happen to match.
        unpaired = response({'type': 'function_call_output', 'id': 'stop', 'output': rows[11]['payload']['output']})
        actions = cells.project_actions([*rows[:11], unpaired, display('still open')])
        self.assertEqual(actions[-1].exec_index, 0)

    def test_overlap_and_direct_echo_deduplication(self):
        """An unmatched direct echo or ambiguous completion must never be replayed as another script's command."""
        rows = [event('task_started', turn_id='t'), response(function('exec_command', {'cmd': 'whoami'})),
                response(cells.exec_call('one', 'text(1)')), response(cells.exec_call('two', 'text(2)')),
                display('shared'), display('call'), response(cells.cell_output('two')), display('inner'),
                display('ignore', source='user_shell'), display('ignore2', 'Extension', kind='clock.sleep'),
                response(cells.cell_output('one')), display('inner', aggregated_output='updated'),
                event('task_started', turn_id='next'), response(cells.exec_call('three', 'text(3)')),
                display('late', turn='t'), display('inner', turn='next'), display('call', turn='t', exit_code=0)]
        shared, direct, inner, late, next_turn = cells.project_actions(rows)
        self.assertEqual((shared.ambiguous, shared.exec_index, shared.direct_index), (True, None, None))
        self.assertEqual((direct.index, direct.direct_index, direct.exec_index, direct.item['exit_code']),
                         (5, 1, None, 0))
        self.assertEqual((inner.index, inner.exec_index, inner.item['aggregated_output']), (7, 2, 'updated'))
        self.assertIsNone(late.exec_index)
        self.assertEqual(next_turn.exec_index, 13)

    def test_legacy_projection_and_scripts_without_records(self):
        """A legacy MCP transport failure differs from a returned tool error, and absent actions cannot be inferred."""
        invocation = {'server': 'example', 'tool': 'lookup', 'arguments': None}
        rows = [{'type': 'session_meta', 'payload': {}},
                response(cells.exec_call('outer', 'text(await tools.exec_command({cmd:"pwd"}))')),
                event('mcp_tool_call_end', call_id='m', invocation=invocation, result={'Ok': {'isError': True}},
                      app_name='App'), event('mcp_tool_call_end', call_id='n', invocation=invocation,
                                            result={'Err': 'failed to connect'}),
                event('patch_apply_end', call_id='patch', success=True, changes={}),
                response(cells.cell_output('outer'))]
        tool, failure, patch = cells.project_actions(rows)
        self.assertEqual((tool.item['appName'], tool.item['status'], tool.exec_index), ('App', 'failed', 1))
        self.assertEqual(failure.item['error'], {'message': 'failed to connect'})
        self.assertEqual((patch.item['type'], patch.item['status']), ('FileChange', 'completed'))
        self.assertEqual(cells.project_actions(rows, history_mode='paginated'), ())

    def test_nestable_media_and_agent_display_items_attach_to_scripts(self):
        """ImageView, image_gen.generation, CollabAgentToolCall and SubAgentActivity are nestable and also join direct calls."""
        direct_img = {'type': 'function_call', 'name': 'view_image', 'call_id': 'direct-iv', 'arguments': '{"path":"/a.png"}'}
        rows = [
            event('task_started', turn_id='t1'),
            response(direct_img),
            display('direct-iv', 'ImageView', turn='t1', path='file:///a.png'),
            response(cells.exec_call('e1', 'text(1)')),
            display('iv', 'ImageView', turn='t1', path='file:///b.png'),
            display('ig', 'Extension', turn='t1', kind='image_gen.generation', status='completed', fileId='f1'),
            display('collab', 'CollabAgentToolCall', turn='t1', tool='spawn_agent', status='completed',
                    sender_thread_id='s', receiver_thread_ids=[], receiver_agents=[], agents_states={}),
            display('sub', 'SubAgentActivity', turn='t1', kind='spawn', agent_thread_id='a', agent_path='/root/a'),
            response(cells.cell_output('e1')),
        ]
        actions = cells.project_actions(rows)
        self.assertEqual(
            [(a.item['id'], a.direct_index, a.exec_index) for a in actions],
            [('direct-iv', 1, None), ('iv', None, 3), ('ig', None, 3), ('collab', None, 3), ('sub', None, 3)],
        )

    def test_direct_only_items_join_echoes_without_attaching_to_scripts(self):
        """Hosted WebSearch, ImageGeneration and clock.sleep join their direct calls and never attach to an open script."""
        rows = [
            event('task_started', turn_id='t1'),
            response(cells.exec_call('e1', 'text(1)')),
            display('ws1', 'WebSearch', turn='t1', query='q', action={'type': 'search', 'query': 'q'}),
            response({'type': 'web_search_call', 'id': 'ws1', 'status': 'completed', 'action': {'type': 'search', 'query': 'q'}}),
            response({'type': 'image_generation_call', 'id': 'ig1', 'status': 'completed', 'result': 'AAAA'}),
            display('ig1', 'ImageGeneration', turn='t1', status='completed', result='AAAA'),
            response({'type': 'function_call', 'namespace': 'clock', 'name': 'sleep', 'call_id': 'sl1',
                      'arguments': '{"duration_ms":1000}'}),
            display('sl1', 'Extension', turn='t1', kind='clock.sleep', durationMs=1000),
            # Unmatched direct-only items must never attach to the open script.
            display('ws-orphan', 'WebSearch', turn='t1', query='x', action={'type': 'other'}),
            display('ig-orphan', 'ImageGeneration', turn='t1', status='completed', result='BBBB'),
            display('sl-orphan', 'Extension', turn='t1', kind='clock.sleep', durationMs=500),
            response(cells.cell_output('e1')),
        ]
        actions = cells.project_actions(rows)
        self.assertEqual(
            [(a.item['id'], a.direct_index, a.exec_index, a.ambiguous) for a in actions],
            [('ws1', 3, None, False), ('ig1', 4, None, False), ('sl1', 6, None, False)],
        )

    def test_legacy_exec_command_end_projection_and_filtering(self):
        """Legacy command completions include stdin interactions but user shell escapes are separate messages."""
        rows = [
            {'type': 'session_meta', 'payload': {}},
            response(cells.exec_call('e1', 'text(1)')),
            event('exec_command_end', call_id='cmd1', command=['/bin/zsh', '-lc', 'ls'], cwd='file:///w',
                  parsed_cmd=[], source='agent', aggregated_output='a\n', exit_code=0, duration={'secs': 0, 'nanos': 5}),
            event('exec_command_end', call_id='cmd2', command=['false'], cwd='file:///w',
                  parsed_cmd=[], aggregated_output='', exit_code=2),
            event('exec_command_end', call_id='usr1', command=['pwd'], cwd='file:///w',
                  parsed_cmd=[], source='user_shell', aggregated_output='/w\n', exit_code=0),
            event('exec_command_end', call_id='stdin1', command=['cat'], cwd='file:///w',
                  parsed_cmd=[], source='unified_exec_interaction', process_id='41', aggregated_output='', exit_code=0),
            response(cells.cell_output('e1')),
        ]
        cmd1, cmd2, stdin = cells.project_actions(rows)
        self.assertEqual((stdin.item['id'], stdin.item['process_id'], stdin.exec_index), ('stdin1', '41', 1))
        self.assertEqual((cmd1.item['type'], cmd1.item['id'], cmd1.item['status'], cmd1.exec_index),
                         ('CommandExecution', 'cmd1', 'completed', 1))
        self.assertEqual((cmd2.item['id'], cmd2.item['status'], cmd2.item['exit_code'], cmd2.exec_index),
                         ('cmd2', 'failed', 2, 1))
        self.assertEqual(cells.project_actions(rows, history_mode='paginated'), ())

    def test_background_direct_command_joins_across_turns_respecting_reuse(self):
        """A background direct call finishing with the next turn's ID joins by unique call ID without misjoining reused IDs."""
        def exec_fn(call_id):
            return response({'type': 'function_call', 'name': 'exec_command', 'call_id': call_id, 'arguments': '{"cmd":"x"}'})

        rows = [
            event('task_started', turn_id='t1'),
            exec_fn('bg1'),
            exec_fn('bg2'),
            display('bg2', turn='t1', status='in_progress'),
            exec_fn('dup'),
            display('dup', turn='t1', exit_code=0),
            event('task_started', turn_id='t2'),
            response(cells.exec_call('e2', 'text(1)')),
            # bg1 and bg2 finish carrying turn_id='t2' while an exec script is open in t2.
            display('bg1', turn='t2', exit_code=0),
            display('bg2', turn='t2', status='completed', exit_code=0),
            # dup is reused as a direct call in t2.
            exec_fn('dup'),
            display('dup', turn='t2', exit_code=1),
            response(cells.cell_output('e2')),
            event('task_started', turn_id='t3'),
            # Reused ID in a third turn must not guess between t1 and t2 direct calls.
            display('dup', turn='t3', exit_code=2),
        ]
        actions = cells.project_actions(rows)
        self.assertEqual(
            [(a.item['id'], a.index, a.direct_index, a.exec_index, a.item.get('exit_code')) for a in actions],
            [
                ('bg2', 3, 2, None, 0),
                ('dup', 5, 4, None, 0),
                ('bg1', 8, 1, None, 0),
                ('dup', 11, 10, None, 1),
                ('dup', 14, None, None, 2),
            ],
        )
