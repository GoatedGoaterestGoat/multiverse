"""Every Claude tool name must lead to its normalized tool, or to the fallback by decision rather than by oversight."""
import unittest

from multiverse.harnesses.claude.normalize import names, registry
from multiverse.harnesses.claude.normalize.results import Interruption, Native, read


class RegistryTest(unittest.TestCase):
    def test_each_tool_has_one_place_and_a_way_to_read_its_results(self):
        """An unknown tool never fails a conversion, so a tool left out of a table, or in two, would show only as results that
        other harnesses get as raw text."""
        self.assertEqual(names.NORMALIZED.keys() & names.FALLBACK, set())
        self.assertEqual(names.NORMALIZED.keys(), registry.RESULTS.keys())
        for old, new in names.ALIASES.items():
            self.assertNotIn(old, names.NORMALIZED)
            self.assertIn(new, names.NORMALIZED)

    def test_a_stored_name_finds_todays_tool(self):
        for name, tools in (('Task', ('spawn_agent',)), ('KillShell', ('task_control', 'stop_agent')),
                            ('mcp__notes__find', ('mcp_call',)), ('mcp__notes__authenticate', ('mcp_authenticate',)),
                            ('enable__mcp__claude-in-chrome', ('mcp_enable',)), ('Yield', ()), ('NewTool', ())):
            self.assertEqual(names.normalized(name), tools, name)
        self.assertTrue(names.is_known('Yield'))
        self.assertFalse(names.is_known('NewTool'))
        self.assertIsNone(registry.result_form('NewTool'))

    def test_a_row_of_another_shape_never_stops_a_conversion(self):
        """A plugin can rewrite a row, and a new Claude version can change one. A single such row among thousands would
        otherwise end the reading of the whole transcript."""
        shapes = (None, 'x', 3, [], [None], {'jobs': 3, 'sections': [3], 'tasks': [None], 'statusChange': 1, 'allowedTools': 3,
                                             'failed_mcp_servers': 3, 'task': 'x', 'status': 'completed', 'agentId': 1})
        for name in registry.RESULTS:
            stored = name.replace('*', 'notes') if '*' in name else 'mcp__notes__find' if name == names.MCP else name
            parse, _ = registry.result_form(stored)
            for content in ('text', '', [], [{'type': 'text'}], [3], '{"success":true,"message":"m","task_id":1}', 'No tasks found'):
                for shape in shapes:
                    for call_input in ({}, {'questions': 3}, {'questions': [3]}):
                        native = Native(content, structured=shape, row={'permissionDecision': shape, 'mcpMeta': shape})
                        with self.subTest(name, content=content, shape=shape, call_input=call_input):
                            self.assertIsNotNone(read(native, stored, call_input, parse))

    def test_an_mcp_form_knows_which_tool_was_called(self):
        """Claude's timeout text names the server and the tool, and the record from another harness has neither."""
        parse, render = registry.result_form('mcp__notes__find')
        made = render({}, Interruption('timed_out', timeout_ms=5000))
        self.assertEqual(made.text, 'MCP server "notes" tool "find" timed out after 5s')
        self.assertEqual(read(made, 'mcp__notes__find', {}, parse).timeout_ms, 5000)
        self.assertEqual(read(Native('rows'), 'mcp__notes__find', {}, parse).outcome, 'ok')


if __name__ == '__main__':
    unittest.main()
