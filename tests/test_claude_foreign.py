"""A call Claude has no tool for must not pass for a call of one of Claude's tools."""
import unittest

from multiverse.harnesses.claude.normalize import foreign, names
from multiverse.harnesses.claude.normalize.rows import NAME


class ForeignNameTest(unittest.TestCase):
    def test_a_foreign_call_never_takes_the_name_of_a_claude_tool(self):
        """The next model learns from its history what a tool does, so a foreign `wait` among Claude's own would teach it to
        call the wrong one. A name the API refuses would fail the whole conversation."""
        for name, namespace, written in (
            ('run_script', None, 'run_script'), ('append', 'notes', 'notes_append'), ('a.b/c', None, 'a_b_c'),
            ('wait', None, 'codex_wait'), ('bash', None, 'codex_bash'), ('task', None, 'codex_task'),
            ('CodeHost', None, 'codex_CodeHost'),  # new in 2.1.347; the loop below takes only the names on the list
            *((name, None, f'codex_{name}') for name in (  # new in 2.1.358
                'SwitchModel', 'ThreadsSendMessage', 'ThreadsReadMessages', 'NoReplyNeeded', 'OtherAgentsCheck', 'SavePlugin')),
            ('mcp__notes__find', None, 'codex_mcp__notes__find'), ('é', None, '_'),
        ):
            self.assertEqual(foreign.tool_name(name, 'codex', namespace), written)
        for name in (*names.NORMALIZED, *names.FALLBACK, *names.ALIASES, 'x' * 90):
            made = foreign.tool_name(name, 'codex')
            self.assertTrue(NAME.fullmatch(made), made)
            self.assertFalse(foreign.is_claudes(made), made)

    def test_arguments_are_always_an_object(self):
        for arguments, written in (({'a': 1}, {'a': 1}), ({}, {}), (None, {}), ('*** Begin Patch', {'input': '*** Begin Patch'}),
                                   ([1], {'input': [1]}), ('', {'input': ''})):
            self.assertEqual(foreign.tool_input(arguments), written)


if __name__ == '__main__':
    unittest.main()
