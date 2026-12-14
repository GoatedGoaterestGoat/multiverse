"""Native paginated display records, independent of the model-facing tool result."""
import json
import unittest

from isolation import isolate
from multiverse.harnesses.codex.normalization import cells, display


class CodexDisplayTest(unittest.TestCase):
    def setUp(self):
        isolate(self)

    def test_path_uri_and_command_facts(self):
        """A bare cwd drops an entire command on native replay, and an unknown duration must not look instantaneous."""
        argv = ['/bin/zsh', '-lc', 'printf ok']
        item = display.command('id', argv, cwd='/dir #1/β', output='', exit_code=0, process_id=27)
        self.assertEqual(item, {'type': 'CommandExecution', 'id': 'id', 'command': argv,
                               'cwd': 'file:///dir%20%231/%CE%B2', 'parsed_cmd': [],
                               'source': 'unified_exec_startup', 'status': 'completed',
                               'aggregated_output': '', 'exit_code': 0, 'process_id': '27'})
        for path, uri in (('/dir/p %.png', 'file:///dir/p%20%25.png'),
                          ('file:///dir/p%20%25.png', 'file:///dir/p%20%25.png'),
                          (r'C:\dir\p %.png', 'file:///C:/dir/p%20%25.png')):
            self.assertEqual(display.image_view('v', path)['path'], uri)
        with self.assertRaises(ValueError):
            display.image_view('v', 'relative.png')
        failed = display.command('id', 'false', cwd='file:///dir', exit_code=3, duration_ms=1025)
        self.assertEqual(failed['status'], 'failed')
        self.assertEqual(failed['duration'], {'secs': 1, 'nanos': 25_000_000})
        self.assertEqual(failed['parsed_cmd'], [{'type': 'unknown', 'cmd': 'false'}])

    def test_ui_truncation_is_byte_bounded_without_altering_the_return_value(self):
        """Oversized multibyte output and escaped JSON need different budgets from the model's output."""
        output = 'λ' * 40000
        command = display.command('id', ['run'], cwd='/dir', output=output, exit_code=0)
        self.assertLessEqual(len(command['aggregated_output'].encode()), 65536)
        self.assertIn('command output truncated for persistence', command['aggregated_output'])
        self.assertNotIn('\ufffd', command['aggregated_output'])
        for rich in (False, True):
            result = {'content': [{'type': 'text', 'text': output + '"\n' * 40000}]}
            if rich:
                result.update(isError=True, structuredContent={'key': 1})
            original = json.dumps(result)
            item = display.mcp('m', 'example', 'tool', {}, result=result)
            preview = item['result']['content'][0]['text']
            self.assertIn('chars truncated', preview)
            self.assertEqual(preview.startswith('Truncated tool output:\n'), not rich)
            self.assertEqual(item['result'].get('isError'), result.get('isError'))
            self.assertLessEqual(len(json.dumps(item['result'], ensure_ascii=False, separators=(',', ':')).encode()),
                                 65536)
            self.assertEqual(json.dumps(result), original)

    def test_mcp_failure_and_oversized_widget_arguments(self):
        """A rejected call must not restore a mismatched account widget or erase the server's own failure signal."""
        view = {'appName': 'Files', 'linkId': 'actual', 'mcpAppResourceUri': 'ui://app',
                'mcpAppUi': {'resourceUri': 'ui://app', 'preferredModelDisplayMode': 'inline'}, 'id': 'old'}
        result = {'content': [], 'isError': True, '_meta': {'hint': 'retry'}}
        for requested in ('actual', 'other'):
            args = {'link_id': requested, 'param': 'a' * (256 << 10)}
            item = display.mcp('m', 'codex_apps', 'lookup', args, result=result, app_view=view,
                               environment_id='env', duration_ms=0)
            self.assertEqual(item['id'], 'm')
            self.assertEqual(item['environmentId'], 'env')
            self.assertEqual(item['duration'], {'secs': 0, 'nanos': 0})
            self.assertEqual(item['status'], 'failed')
            self.assertEqual(item['result'], result)
            self.assertIsNone(item['arguments'])
            self.assertNotIn('error', item)
            for key in ('mcpAppUi', 'mcpAppResourceUri'):
                self.assertEqual(key in item, requested == 'actual')
        item = display.mcp('m', 'server', 'get', {}, error='e' * 70000)
        self.assertNotIn('result', item)
        self.assertIn('MCP error truncated for persistence', item['error']['message'])
        self.assertEqual(len(item['error']['message'].encode()), 65536)

    def test_file_and_web_items_survive_cell_projection(self):
        """Hosted and standalone web actions use different enums, and only the latter joins a nested cell."""
        changes = {'x': {'type': 'add', 'content': 'hello\n'},
                   'y': {'type': 'update', 'unified_diff': '@@ -1 +1 @@\n-old\n+new\n', 'move_path': 'z'}}
        patch = display.file_change('p', changes, status='completed', stdout='A x\nM z\n')
        self.assertEqual(patch['changes'], changes)
        with self.assertRaises(ValueError):
            display.file_change('d', {'x': {'type': 'delete'}}, status='completed')
        search = display.web_run('search', {'search_query': [{'q': 'one'}, {'q': 'two'}],
                                             'open': [{'ref_id': 'https://example.org'}]})
        self.assertEqual(search['query'], 'one ...')
        self.assertEqual(search['action'], {'type': 'search', 'query': None, 'queries': ['one', 'two']})
        find = display.web_run('find', {'find': [{'ref_id': 'turn3search2', 'pattern': 'term'}]})
        self.assertEqual(find['action'], {'type': 'findInPage', 'url': None, 'pattern': 'term'})
        self.assertEqual(find['query'], "'term'")
        hosted = display.web_search('h', {'type': 'find_in_page', 'url': 'https://example.org',
                                          'pattern': 'term'}, hosted=True)
        self.assertEqual(hosted['type'], 'WebSearch')
        self.assertEqual(hosted['action']['type'], 'find_in_page')
        self.assertEqual(hosted['query'], "'term' in https://example.org")
        rows = [{'type': 'response_item', 'payload': cells.exec_call('e', 'text("ok")')}]
        rows.extend({'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': item}}
                    for item in (patch, search, find, hosted))
        rows.append({'type': 'response_item', 'payload': cells.cell_output('e')})
        self.assertEqual([(a.exec_index, a.item['id']) for a in cells.project_actions(rows)],
                         [(0, 'p'), (0, 'search'), (0, 'find')])

    def test_generation_extension_preserves_file_reference_over_legacy_empty_result(self):
        """Reading the old empty field over fileId discards the only generated image reference."""
        item = display.image_generation('im', status='completed', file_id='f', result='', revised_prompt='mountains')
        self.assertEqual(item['kind'], 'image_gen.generation')
        self.assertEqual(item['fileId'], 'f')
        self.assertNotIn('result', item)
        self.assertNotIn('savedPath', item)
        self.assertEqual(display.image_generation('im', status='completed', result='AAAA', hosted=True,
                                                  revised_prompt='mountains'),
                         {'type': 'ImageGeneration', 'id': 'im', 'status': 'completed',
                          'revised_prompt': 'mountains', 'result': 'AAAA'})
