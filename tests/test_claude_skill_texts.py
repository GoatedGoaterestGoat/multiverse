"""Claude's results for skills, tool search, workflows and account memory must read into their parts and build back
unchanged."""
import unittest

from claude_texts import check
from multiverse.harnesses.claude.normalize.results import Native
from multiverse.harnesses.claude.normalize.tools import misc, skills
from multiverse.harnesses.claude.normalize.tools.misc import MemoryResult, OutputTaken, WorkflowStarted
from multiverse.harnesses.claude.normalize.tools.skills import SkillLaunch, SkillText, ToolsFound


class SkillTextTest(unittest.TestCase):
    def test_every_result_goes_both_ways(self):
        """Few of these are in any stored transcript, so nothing else would show a text that reads into the wrong part."""
        entries = ({'path': '/a "b".md', 'size_bytes': 12, 'updated_at': '2026-01-02'}, {'path': '/c.md', 'size_bytes': None,
                                                                                          'updated_at': '2026-01-02'},
                   {'path': '/d.md', 'size_bytes': None, 'updated_at': None})
        for module, name, record in (
            (skills, 'Skill', SkillLaunch('loaded', 'notes:find', allowed_tools=('Read',))),
            (skills, 'Skill', SkillLaunch('loaded', 'find', 'from_server')),
            (skills, 'Skill', SkillLaunch('forked', 'find', 'forked_in_background', agent_id='a1', background=True,
                                          result='Running in the background as @find')),
            (skills, 'Skill', SkillLaunch('forked', 'find', 'forked', agent_id='a1', background=False,
                                          result='Found.\n\nTwo.', tools_used='<tools>Read</tools>')),
            (skills, 'ToolSearch', ToolsFound(('CronCreate', 'mcp__a__b'), 30, ('c',))),
            (skills, 'ToolSearch', ToolsFound((), 30)),
            (skills, 'ToolSearch', ToolsFound((), 30, ('c', 'd'), ({'name': 'e', 'error': 'no'},), ' Note: e failed.')),
            (misc, 'Workflow', WorkflowStarted('w1', 'r1', 'Two steps', '/p/a b.js', '/p/t')),
            (misc, 'Workflow', WorkflowStarted('w1', 'r1', 'Two steps', '/p/a.js', '/p/t', edition='2.1.159')),
            (misc, 'Workflow', WorkflowStarted('w1')),
            (misc, 'Workflow', WorkflowStarted('w1', session_url='https://example.com/s', summary='Two steps', warning='Slow.')),
            (misc, 'StructuredOutput', OutputTaken()),
            (misc, 'memory_read', MemoryResult('ok', 'personal', 'a\n\nb', 'v1', '2026-01-02', path='/a.md')),
            (misc, 'memory_read', MemoryResult('not_found', path='/a.md')),
            (misc, 'memory_write', MemoryResult('created', version='v1', size_bytes=3, path='/a.md')),
            (misc, 'memory_write', MemoryResult('missing', path='/a.md')),
            (misc, 'memory_write', MemoryResult('conflict', 'project', 'now\nthis', 'v2', path='/a.md', message='Changed.')),
            (misc, 'memory_list', MemoryResult('ok', 'personal', entries=entries, remaining=4, next_cursor='/d.md')),
            (misc, 'memory_list', MemoryResult('ok', entries=())),
            (misc, 'memory_list', MemoryResult('ok', stores=({'id': 's1', 'description': 'Mine, all', 'writable': True,
                                                              'index': '/MEMORY.md'},))),
            (misc, 'memory_list', MemoryResult('ok', stores=())),
        ):
            parse, render = module.RESULTS[name]
            with self.subTest(name, record=record):
                check(self, parse, render, {'path': '/a.md'}, record)

    def test_a_skills_text_keeps_a_line_that_looks_like_its_arguments(self):
        """The text is the skill's, and only the call says which arguments Claude added at its end."""
        own = 'Do this.\n\nARGUMENTS: are explained here'
        for text, args in ((own, 'x\ny'), (own, None), ('Use x\ny.', None)):
            record = SkillText(text, '/s/find it', args)
            self.assertEqual(skills.parse_companion(skills.render_companion(record), {'args': 'x\ny'}), record)
        self.assertIsNone(skills.parse_companion('# A built-in skill', {}).skill_dir)
        again = skills.LOADED_AGAIN.render(name='find', text_before=True)
        self.assertEqual(skills.parse_companion(again, {}), 'find')

    def test_a_list_whose_path_would_be_written_otherwise_stays_raw(self):
        """The listing is how a later call finds a document, so its path must come back letter for letter."""
        listed = misc.render_memory_list({}, MemoryResult('ok', 'personal', entries=({'path': '/é.md'},)))
        self.assertEqual(misc.parse_memory_list({}, listed).entries[0]['path'], '/é.md')
        self.assertIsNone(misc.parse_memory_list({}, Native(listed.content.replace('é', '\\u00e9'))))

    def test_a_search_that_found_no_text_stays_raw(self):
        """A compaction stores a search again with its references gone. That isn't a search that found nothing."""
        self.assertIsNone(skills.parse_found({}, Native('')))
        self.assertEqual(skills.parse_found({}, Native('No matching deferred tools found')).tools, ())


if __name__ == '__main__':
    unittest.main()
