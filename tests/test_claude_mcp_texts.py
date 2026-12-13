"""Claude's texts around MCP results must be told from the server's own words, and build back unchanged."""
import unittest

from claude_texts import check
from multiverse.harnesses.claude.normalize.results import Failure, Interruption, Native, read
from multiverse.harnesses.claude.normalize.tools import mcp
from multiverse.harnesses.claude.normalize.tools.mcp import CallResult, Resources, Said, ServerStates

NAME = 'mcp__notes__find_page'


class McpTextTest(unittest.TestCase):
    def answer(self, native):
        return read(native, NAME, {}, lambda call_input, each: mcp.parse_call(call_input, each, NAME))

    def test_what_claude_wrote_is_told_from_what_the_server_wrote(self):
        """Both reach the model as the result's text. A server's error taken for a failed call, or a notice taken for data,
        would be wrong in every other harness, where the two are stored apart."""
        blocks = [{'type': 'text', 'text': 'a'}, {'type': 'image', 'source': {}}]
        for record in (
            CallResult('ok', blocks, {'rows': [1]}, {'x': 1}, ({'uri': 'n://1', 'name': 'one'},), {'opensMcpApp': True}),
            CallResult('tool_error', 'no such page'),
            CallResult('ok', saved_path='/p/mcp-notes.txt', original_size=1234567, lines=1, format='Plain text',
                       advice='Read it.\n'),
            CallResult('backgrounded', task_id='k1', advice='. Wait.', form='still_running',
                       values={'label': 'notes - find_page', 'seconds': 120}),
            CallResult('backgrounded', task_id='k1', server_task_id='t-9', server_note='Two\nlines', advice='Wait.',
                       form='server_task_with_note', values={'label': 'notes - find_page', 'server': 'notes'}),
        ):
            with self.subTest(record):
                self.assertEqual(self.answer(mcp.render_call({}, record, NAME)), record)
        own = 'MCP server "notes" tool "find_page": unexpected response format'
        self.assertEqual(self.answer(Native(own, True)), Failure(own))

    def test_a_timeout_is_an_interruption_with_its_limit(self):
        for form, unknown in (('limit', True), ('limit', False), ('idle', True)):
            record = Interruption('timed_out', 'harness', started=True, timeout_ms=300_000, form=form,
                                  values={'server': 'notes', 'tool': 'find_page', **({'unknown': True} if unknown else {})})
            self.assertEqual(self.answer(mcp.render_call({}, record, NAME)), record)

    def test_a_backgrounded_call_from_another_harness_names_its_task(self):
        """Antigravity backgrounds calls too. Claude's model needs the task's ID in the notice to stop it."""
        for more in ({}, {'server_task_id': 't-9'}, {'server_task_id': 't-9', 'server_note': 'Slow.'}):
            made = mcp.render_call({}, CallResult('backgrounded', task_id='k1', **more), NAME)
            self.assertEqual(self.answer(made).task_id, 'k1')
            self.assertIn('with task_id "k1"', made.text)

    def test_an_item_line_counts_only_from_the_server_that_was_called(self):
        """A server's text can look like Claude's line for a resource. One that names another server is only text."""
        for kind, fields in (
            ('resource', {'server': 'My notes', 'uri': 'n://1', 'text': 'Body (1)\n\nmore'}),
            ('resource_file', {'server': 'My notes', 'uri': 'n://1', 'mime_type': 'application/zip', 'size': '1.5KB',
                               'path': '/p/a b.zip'}),
            ('audio', {'server': 'My notes', 'mime_type': 'audio/wav', 'size': '9KB', 'path': '/p/a.wav'}),
            ('resource_link', {'name': 'One', 'uri': 'n://1', 'description': 'The first (old)'}),
            ('resource_link', {'name': 'One', 'uri': 'n://1', 'description': None}),
        ):
            text = mcp.render_item(kind, fields)
            self.assertEqual(mcp.parse_item(text, 'My_notes'), (kind, fields))
            self.assertEqual(mcp.parse_item(text, 'other') is None, 'server' in fields)
        self.assertIsNone(mcp.parse_item('[Resource center] open', 'My_notes'))

    def test_names_split_back_into_server_and_tool(self):
        for name, parts in ((NAME, ('notes', 'find_page')), ('mcp__a-b__c__d', ('a-b', 'c__d')), ('mcp__a', None),
                            ('enable__mcp__x', None)):
            self.assertEqual(mcp.split_name(name), parts)
        self.assertEqual(mcp.join_name('claude.ai My  Docs', 'get.page'), 'mcp__claude_ai_My_Docs__get_page')
        long = {mcp.join_name('s' * 60, 't' * 60 + end) for end in 'ab'}
        self.assertEqual([len(name) for name in long], [64, 64])
        self.assertTrue(mcp.is_authentication('mcp__notes__authenticate'))
        self.assertFalse(mcp.is_authentication(NAME))

    def test_the_other_mcp_tools_go_both_ways(self):
        item = {'uri': 'n://1', 'name': 'One é', 'server': 'notes'}
        for name, record in (
            ('ListMcpResourcesTool', Resources((item,))), ('ListMcpResourcesTool', Resources(())),
            ('ReadMcpResourceTool', Resources(({'uri': 'n://1', 'mimeType': 'text/plain', 'text': 'a\n"b"'},))),
            ('ReadMcpResourceDirTool', Resources((item, {'uri': 'n://d', 'name': 'd', 'mimeType': 'inode/directory'}), 2)),
            ('ReadMcpResourceDirTool', Resources(())),
            ('WaitForMcpServers', ServerStates(False, {'connected': ('a', 'b'), 'needsAuth': ('c',)})),
            ('McpTaskCheck', Said('Still running.')),
        ):
            parse, render = mcp.RESULTS[name]
            with self.subTest(name):
                check(self, parse, render, {}, record)


if __name__ == '__main__':
    unittest.main()
