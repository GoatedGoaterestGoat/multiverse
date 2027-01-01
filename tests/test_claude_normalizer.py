"""Core reads a Claude transcript as normalized turns and writes one as a session, through the adapter."""
from dataclasses import replace
import json
import os
from unittest.mock import patch
from uuid import uuid4

from multiverse import harnesses, normalized_transcript as nt
from multiverse.harnesses.claude import run, transcripts as t
from multiverse.harnesses.claude.normalize import entries, reader, writer
from multiverse.harnesses.types import NormalizeReadRequest, RunMessage, RunText, SessionHandle, TranscriptRowsChanged
from multiverse.runtime import normalization, transcripts as core
from multiverse.store import write
from test_claude_normalize_session import HUMAN, Stored, call, kinds, sent, session, text
from test_multiverse import BaseTest


def counted(turns):
    """Every turn a comparison counts, those without entries too: a stray empty turn is a difference. The one place left out is
    named: the declared empty opening turn (the rows before the first prompt, TN-2), which the store lists and the raw reader.read
    leaves out."""
    turns = list(turns)
    return turns[1:] if turns and turns[0].kind == 'preamble' and not turns[0].entries else turns

class ClaudeNormalizerTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.storage = self.work / 'claude-config'
        self.renew()
        self.addCleanup(t._transcripts.clear)

    def renew(self):
        """Another agent, with a session of its own."""
        self.native, t._transcripts = str(uuid4()), type(t._transcripts)()
        project = self.storage / 'projects' / t.project_key(os.path.realpath(self.work))
        project.mkdir(parents=True, exist_ok=True)
        self.path, self.agent = project / f'{self.native}.jsonl', self.root / 'state' / 'agents' / str(uuid4())

    def stored(self, source, begins=0, end=None):
        self.path.write_bytes(b''.join(source.lines()[begins:end]))
        write(self.agent / 'properties.json', {
            'id': self.agent.name, 'name': 'worker', 'harness': 'claude', 'workspace': str(self.work),
            'native_session_id': self.native, 'native_session_home': str(self.storage)})

    def test_pages_give_the_turns_of_a_whole_read_and_load_only_their_rows(self):
        """Each page of a long transcript would otherwise parse all of it. But a turn also needs rows from outside it: a
        result stored under a later prompt, and what a compaction kept."""
        source = session()
        parent = source.say('m6', call('late', x=1))
        meanwhile = source.prompt('Meanwhile', **HUMAN)
        source.result('late', 'Late', parent)
        source.prompt('Last', **HUMAN)
        source.rows[-1]['parentUuid'] = meanwhile
        source.say('m7', text('Bye'))
        self.stored(source)
        whole = normalization.read_normalized(self.root, self.agent).transcript
        # Nothing answered 'Meanwhile' before 'Last' hung on it: Claude took both in one request, so one turn.
        self.assertEqual((whole.partial, kinds(whole)[-2:]), (
            False, [['prompt', 'text', 'harness_note', 'tool_call', 'tool_result'], ['prompt', 'prompt', 'text']]))
        turns, at, loaded = [], None, []
        with patch('multiverse.harnesses.claude._stored_line', wraps=harnesses.claude._stored_line) as load:
            while not turns or not page.at_end:
                load.reset_mock()
                page = normalization.read_normalized(self.root, self.agent, after=at, limit=1)
                turns, at, loaded = [*turns, *page.transcript.turns], page.next, [*loaded, load.call_count]
        def placeless(turns):  # a late result's row is in another turn's page, and only core can name its place
            return [replace(turn, entries=tuple(replace(entry, cursor=None) for entry in turn.entries)) for turn in turns]
        self.assertEqual(placeless(turns), placeless(whole.turns))
        self.assertLess(max(loaded), len(source.rows) / 2)
        self.assertEqual([entry.cursor for entry in whole.turns[1].entries][0], core.rows(
            self.root, self.agent, history=True).rows[2].cursor)
        part, _ = writer.write(nt.NormalizedTranscript(turns=(turns[1], turns[3])), cwd='/new')
        said = json.dumps(part)  # the command between the two, after which "Done" was said, isn't in this part
        self.assertLess(said.index('"Done"'), said.index('Next'))
        tail = normalization.read_normalized(self.root, self.agent, before=whole.turns[-1].id, max_bytes=1024)
        self.assertEqual([turn.id for turn in tail.transcript.turns], [whole.turns[-2].id])
        bare = normalization.read_normalized(self.root, self.agent, include_media=False).transcript.turns[1]
        self.assertEqual([getattr(part, 'data', None) for part in bare.entries[0].body.parts], [None] * 3)

    def test_a_page_has_the_compaction_of_its_turn(self):
        """Core counts a compaction that kept rows to another turn than the reader: in the history they follow its
        boundary, in the file they come before it. A page with one of the two turns would lose the compaction."""
        def bare(entry):
            entry = replace(entry, cursor=None)
            return entry if entry.kind != 'compaction' else replace(
                entry, body=replace(entry.body, kept=tuple(map(bare, entry.body.kept))))
        for case, first, kept, goes_on in [
                ('up to here', False, ['u2', 'u3', 'u4', 'u5'], 'u5'), ('a rewind to one of those', False, ['u2', 'u3', 'u4', 'u5'], 'u3'),
                ('from here', True, ['u0', 'u1', 'u2', 'u3'], 'u7'), ('a rewind to one of these', True, ['u0', 'u1', 'u2', 'u3'], 'u1')]:
            with self.subTest(case):
                source = Stored()
                for number in range(3):
                    source.prompt(f'Task {number}', **HUMAN)
                    source.say(f'm{number}', text(f'Done {number}'))
                source.compact()
                source.rows[-1] |= {'logicalParentUuid': 'u3' if first else 'u1', 'compactMetadata': {
                    'trigger': 'manual', 'preservedMessages': {'uuids': kept, 'anchorUuid': 'u6' if first else 'u7'}}}
                source.hidden('What happened', isCompactSummary=True)
                source.prompt('Go on', **HUMAN)
                source.rows[-1]['parentUuid'] = goes_on
                source.say('m3', text('Yes'))
                self.renew()
                self.stored(source)
                whole, turns, page = reader.read(source.lines()).turns, [], None
                while page is None or not page.at_end:
                    page = normalization.read_normalized(self.root, self.agent, after=page and page.next, limit=1)
                    turns += page.transcript.turns
                turns = counted(turns)
                self.assertEqual([tuple(map(bare, turn.entries)) for turn in turns],
                                 [tuple(map(bare, turn.entries)) for turn in whole])
                # A kept message counts where the compaction holds it, and not in the turn it was said in as well.
                self.assertEqual([turn.in_context for turn in turns],
                                 [any(entry.in_context for entry in turn.entries) for turn in whole])
                self.assertIn('compaction', [entry.kind for turn in turns for entry in turn.entries])

    def test_a_transcript_that_changed_since_its_view_is_not_read(self):
        """Core picked the turns from the view. Read from another file, they would be other rows under the same names."""
        source = session()
        self.stored(source)
        adapter = harnesses.load(self.root, 'claude')
        handle = SessionHandle(self.agent.name, 'claude', str(self.work), native_id=self.native, home=str(self.storage))
        request = NormalizeReadRequest(session=handle, view=adapter.transcript_view(handle))
        self.assertEqual(adapter.to_normalized(request).turns, ())
        self.path.write_bytes(self.path.read_bytes().replace(b'Faster', b'Slower'))
        with self.assertRaises(TranscriptRowsChanged):
            adapter.to_normalized(request)

    def test_a_written_session_is_one_file_that_depends_on_nothing_else(self):
        """Core puts the file where the result says. A path that isn't Claude's own for the folder is a session that
        Claude never finds."""
        self.stored(session())
        adapter = harnesses.load(self.root, 'claude')
        read = normalization.read_normalized(self.root, self.agent).transcript
        fresh = str(uuid4())
        made = [normalization.write_normalized(self.root, adapter, read, cwd=str(self.work), native_id=fresh,
                                               model='haiku', home=str(self.storage)) for _ in range(2)]
        self.assertEqual(made[0], made[1])
        file, = made[0].files
        self.assertEqual((self.storage / file.path, made[0].native_id), (self.path.with_name(f'{fresh}.jsonl'), fresh))
        rows = [json.loads(line) for line in file.content.splitlines()]
        self.assertEqual(sent(rows), sent(session().rows))
        with self.assertRaises(ValueError):
            normalization.write_normalized(self.root, adapter, read, native_id='not-a-uuid')

    def test_a_run_takes_normalized_turns_as_history(self):
        """Claude refuses a run whose calls don't pair or whose history ends with a prompt, and it would start at the
        compaction. A run is also no place for the source session's own context."""
        self.stored(session())
        read, lost = normalization.read_normalized(self.root, self.agent).transcript, []
        rows = run.session([RunMessage(role='user', blocks=(RunText(text='First'),)), *read.turns,
                            RunMessage(role='user', blocks=(RunText(text='More'),)),
                            RunMessage(role='assistant', blocks=(RunText(text='Last'),))],
                           session_id=self.native, cwd='/run', model='claude-haiku-5-5', at='2026-12-12T00:00:00Z', lost=lost)
        said = [block.get('text') or block.get('content') or block['name'] for row in rows
                for block in ([text(row['message']['content'])] if isinstance(row['message']['content'], str) else
                              row['message']['content'])]
        self.assertEqual((said, lost), (['First', 'What happened before', 'view_thing', 'A', 'Go on', 'Yes', 'More', 'Last'], []))
        self.assertEqual({json.dumps(row['message']['usage']) for row in rows if row['type'] == 'assistant'}, {'{}'})
        self.assertEqual([row['parentUuid'] for row in rows], [None, *(row['uuid'] for row in rows[:-1])])
        foreign = replace(read.turns[-1], source_harness='codex', entries=(
            nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='Hi'),))), nt.Entry(body=nt.Thinking(
                opaque=nt.OpaquePayload(format='x', data=b'x', harness='codex'))), nt.Entry(body=nt.Text(parts=(nt.TextPart(text='Yo'),)))))
        self.assertEqual(len(run.session([foreign], session_id=self.native, cwd='/run', model='claude-haiku-5-5',
                                         at='2026-12-12T00:00:00Z', lost=lost)), 2)
        self.assertEqual(lost, ['reasoning that only its own harness can read'])

    def test_a_run_goes_on_from_a_turn_that_ended_without_a_reply(self):
        """An interruption is a fact of the turn, so a plugin can't leave it out, and Claude goes on from one. After a
        prompt nobody answered, the run's own prompt would be answered along with it."""
        def made(*bodies, **facts):
            turn = nt.Turn(source_harness='codex', entries=tuple(nt.Entry(body=body) for body in bodies), **facts)
            return [row['type'] for row in run.session([turn], session_id=self.native, cwd='/run', model='claude-haiku-5-5',
                                                       at='2026-12-12T00:00:00Z')]
        prompt = nt.Prompt(parts=(nt.TextPart(text='Hi'),), source='person', started_turn=True)
        call = nt.ToolCall(call_id='c', arguments=nt.ShellArgs(command='ls'), unanswered=True)
        self.assertEqual(made(prompt, nt.Text(parts=(nt.TextPart(text='Yo'),)), end_state='interrupted'),
                         ['user', 'assistant', 'user'])
        self.assertEqual(made(prompt, call, end_state='interrupted'), ['user', 'assistant', 'user', 'user'])
        with self.assertRaises(run.Unusable):
            made(prompt)

    def test_a_run_knows_the_commands_the_conversation_had(self):
        """Claude sends the model what its own commands said, so a run without that answers from another conversation, and
        nothing in its reply says so."""
        s = Stored()
        s.prompt('Hi')
        s.add('system', subtype='local_command', content=entries.render_command(entries.Command('cost')))
        s.add('system', subtype='local_command', content=entries.render_command_output(entries.CommandOutput('Total: 1')))
        s.say('m1', text('Yes'))
        rows = run.session(reader.read(s.lines()).turns, session_id=self.native, cwd='/run', model='claude-haiku-5-5',
                           at='2026-12-12T00:00:00Z')
        self.assertEqual([row.get('subtype') for row in rows], [None, 'local_command', 'local_command', None])
        self.assertIn('Total: 1', rows[2]['content'])
