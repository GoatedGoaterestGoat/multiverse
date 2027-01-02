"""A stored Claude session goes into the normalized form and comes back, and a conversation of another harness goes in."""
import base64
from dataclasses import replace
import json
import os
import re
import tempfile
import unittest
from unittest.mock import patch

from multiverse import normalized_transcript as nt
from multiverse.harnesses.claude import transcripts
from multiverse.harnesses.types import NormalizeWriteRequest
from multiverse.harnesses.claude.normalize import entries, provider, reader, rows, writer
from multiverse.harnesses.claude.normalize.context import Context, keep
from multiverse.harnesses.claude.normalize.tools import schedule

HUMAN = {'origin': {'kind': 'human'}, 'promptSource': 'typed'}
MV2 = {'origin': {'kind': 'plugin', 'name': 'multiverse', 'asUser': True}, 'promptSource': 'system'}
PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='


def at(minute):
    return f'2026-12-12T01:{minute:02d}:00.000Z'


def reminder(text):
    return [{'content': f'<system-reminder>\n{text}\n</system-reminder>'}]


class Stored:
    """Rows as Claude stores them: each under the one before it, unless a `parent` is named."""

    def __init__(self):
        self.rows, self.prompts = [], 0

    def add(self, kind, parent=None, **fields):
        number = len(self.rows)
        self.rows.append({'type': kind, 'uuid': f'u{number}', 'parentUuid': parent or (f'u{number - 1}' if number else None),
                          'isSidechain': False, 'timestamp': at(number), 'sessionId': 'old', 'cwd': '/work', **fields})
        return f'u{number}'

    def prompt(self, content, **marks):
        self.prompts += 1
        return self.add('user', message={'role': 'user', 'content': content}, promptId=f'p{self.prompts}', **marks)

    def hidden(self, content, **marks):
        return self.add('user', message={'role': 'user', 'content': content}, promptId=f'p{self.prompts}', **marks)

    def say(self, reply, *blocks, parent=None, **marks):
        usage = {} if marks.pop('copied', False) else {'input_tokens': 2, 'cache_read_input_tokens': 5, 'output_tokens': 3}
        return self.add('assistant', parent, effort='high', perTurnEffort='high', **marks, message={
            'id': reply, 'role': 'assistant', 'model': 'claude-haiku-5-5', 'content': list(blocks), 'usage': usage,
            'stop_reason': 'tool_use' if blocks[-1]['type'] == 'tool_use' else 'end_turn'})

    def result(self, call, content, parent, record='same', **marks):
        block = {'type': 'tool_result', 'tool_use_id': call, 'content': content}
        record = {} if record is None else {'toolUseResult': content if record == 'same' else record}
        return self.add('user', parent, message={'role': 'user', 'content': [block]}, **record, **marks)

    def attach(self, kind, text=None, **fields):
        marks = {'renderedRole': 'system', 'rendered': reminder(text)} if text is not None else {}
        return self.add('attachment', attachment={'type': kind, **fields}, **marks)

    def compact(self):
        return self.add('system', subtype='compact_boundary', compactMetadata={'trigger': 'auto', 'preTokens': 9},
                        logicalParentUuid=f'u{len(self.rows) - 1}', parentUuid=None)

    def lines(self):
        return [json.dumps(row).encode() + b'\n' for row in self.rows]


def text(said):
    return {'type': 'text', 'text': said}


def call(id, name='view_thing', /, **given):
    return {'type': 'tool_use', 'id': id, 'name': name, 'input': given, 'caller': {'type': 'direct'}}


def session():
    """Every kind of row, in the order Claude stores them while it works."""
    s = Stored()
    s.attach('environment', 'You are in /work', snapshot={'workingDirectory': '/work'})
    s.attach('prompt_snapshot', systemPrompt=['Old instructions'])
    image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': PNG}}
    s.prompt([text('See [Image #3] here'), image], imagePasteIds=[3], **HUMAN)
    s.say('m1', {'type': 'thinking', 'thinking': '', 'signature': 'c2ln'})
    first = s.say('m1', call('a', x=1), wireToolInputs={'a': {'x': 1, 'y': 2}})
    s.result('a', 'A', first, permissionDecision='asked')  # the reply still streams
    s.attach('hook_additional_context', 'Mind the gap', content=['Mind the gap'], hookEvent='PostToolUse', toolUseID='a')
    second = s.say('m1', call('b', 'Skill', skill='tidy'))
    s.result('b', 'Launching skill: tidy', second, {'success': True, 'commandName': 'tidy'})
    s.hidden([text('Tidy up like this')], isMeta=True, sourceToolUseID='b', turnCompanion=True)
    s.add('attachment', attachment={'type': 'queued_command', 'prompt': 'Message from lead:\nFaster', 'commandMode': 'prompt',
                                    'origin': MV2['origin'], 'sentAs': 'system', 'delivery_id': 'd'})
    s.prompt(entries.CAVEAT.render(), isMeta=True)  # the person runs a command while the turn goes on
    s.hidden(entries.render_command(entries.Command('cost')))
    s.hidden(entries.render_command_output(entries.CommandOutput('Total: 1')))
    s.say('m2', text('Done'))
    s.add('system', subtype='turn_duration', durationMs=5, messageCount=4)
    s.prompt('Message from lead:\nNext', **MV2)
    s.say('m3', text('On it'))
    s.hidden('[Request interrupted by user]')
    s.prompt('<bash-input>ls</bash-input>')
    s.hidden('<bash-stdout>a &lt; b</bash-stdout><bash-stderr></bash-stderr>')
    s.add('system', subtype='turn_duration', durationMs=5)  # Claude ends a ! command's turn, as for a reply
    s.prompt(entries.render_notice(entries.TaskNotice('t1', 'completed', 'shell', 'make', exit_code=0)),
             origin={'kind': 'task-notification'})
    s.say('m4', text('It broke'), isApiErrorMessage=True)
    s.compact()
    s.add('user', message={'role': 'user', 'content': 'What happened before'})
    again = s.say('k1', call('a', x=1), copied=True)  # a compaction keeps the calls' IDs
    s.result('a', 'A', again, None)
    s.prompt('Go on', **HUMAN)
    s.say('m5', text('Yes'))
    s.attach('goal_status', condition='Ship it', met=True, reason='Shipped')
    return s


def sent(built):
    """What the model is given of the rows in each stretch between compactions: its messages, a reply with its results
    as one, and the attachments."""
    stretches, calls, replies = [([], [])], {}, {}
    for row in built:
        said, attached = stretches[-1]
        if row.get('subtype') == 'compact_boundary':
            stretches.append(([], []))
        elif row['type'] == 'attachment' and row['attachment']['type'] != 'prompt_snapshot':
            fields = {key: value for key, value in row['attachment'].items() if key != 'delivery_id'}
            attached.append((fields, row.get('rendered'), row.get('renderedRole')))
        elif row['type'] == 'assistant' and not row.get('isApiErrorMessage'):
            if row['message']['id'] not in replies:
                effort = row.get('effort'), row.get('perTurnEffort')
                replies[row['message']['id']] = {'blocks': [], 'results': [], 'effort': effort}
                said.append(replies[row['message']['id']])
            for block in row['message']['content']:
                replies[row['message']['id']]['blocks'].append((block, row.get('wireToolInputs')))
                calls[block.get('id')] = replies[row['message']['id']]
        elif row['type'] == 'user':
            content = row['message']['content']
            for block in [text(content)] if isinstance(content, str) else content:
                if block['type'] == 'tool_result':
                    calls[block['tool_use_id']]['results'].append(block)
                else:
                    said.append(block)
    return stretches


def kinds(transcript):
    return [[entry.kind for entry in turn.entries] for turn in transcript.turns]


class ClaudeSessionTest(unittest.TestCase):
    maxDiff = None

    def test_a_stored_session_comes_back_as_it_was(self):
        """The model resumes on these rows. A message that is lost, changed or moved gives it another past, and nothing
        reports it."""
        source = session()
        read = reader.read(source.lines())
        read = nt.transcript_from_data(json.loads(json.dumps(nt.transcript_to_data(read))))  # as mv2 stores it
        built, lost = writer.write(read, cwd='/new', model='claude-sonnet-5-5')
        self.assertEqual((sent(built), lost, read.lost), (sent(source.rows), (), ()))
        self.assertEqual(kinds(read), [
            ['session_context'],
            ['prompt', 'thinking', 'tool_call', 'tool_result', 'harness_note', 'tool_call', 'tool_result', 'prompt', 'text'],
            ['user_command'], ['prompt', 'text'], ['user_shell'], ['task_notice', 'compaction'], ['prompt', 'text', 'harness_note']])
        goal = read.turns[6].entries[2].body
        self.assertEqual((goal.topic, goal.event, goal.content[0].text), ('goal', 'goal_met', 'Goal met: Ship it\nShipped'))
        self.assertEqual([(turn.source, turn.end_state) for turn in read.turns[1:]], [
            ('person', 'finished'), ('person', 'finished'), ('mv2', 'interrupted'), ('person', 'finished'),
            ('task_notice', 'error'), ('person', None)])
        work, command = read.turns[1:3]
        self.assertEqual([part.kind for part in work.entries[0].body.parts], ['text', 'image', 'text'])
        self.assertIn('Tidy up like this', repr(work.entries[6].body.content))  # the skill's text is its result
        self.assertEqual((command.entries[0].body.name, command.entries[0].body.output), ('cost', 'Total: 1'))
        self.assertEqual((work.usage.input_tokens, work.usage.cached_input_tokens, work.effort), (14, 10, 'high'))
        self.assertEqual([turn.in_context for turn in read.turns], [False] * 5 + [True] * 2)
        self.assertEqual([entry.kind for entry in read.turns[5].entries[1].body.kept], ['prompt', 'tool_call', 'tool_result'])
        self.assertEqual((read.system, {row['cwd'] for row in built}), ('Old instructions', {'/new'}))
        self.assertNotIn('Old instructions', json.dumps(built))
        self.assertEqual([row['permissionDecision'] for row in built if 'permissionDecision' in row], ['asked'])
        models = {row['message']['model'] for row in built if row['type'] == 'assistant'}
        self.assertEqual(models, {'claude-haiku-5-5', '<synthetic>'})  # its own, and Claude's for an error

    def test_a_turn_that_got_no_reply_ends_as_claude_ends_it(self):
        """Written back, a prompt that got no reply was followed at once by the next turn's prompt, and prompts that hang on
        each other with nothing between are one request to Claude, so the two turns read back as one. Claude 2.1.358 writes
        an API error under such a prompt, or "No response requested." once the session goes on after it (recorded live);
        another harness's failed turn was written as a note, which ends nothing. The last turn gets no such reply."""
        def synthetic(source, words, **marks):
            source.add('assistant', message={'id': 'mz', 'role': 'assistant', 'model': '<synthetic>', 'usage': {},
                                             'content': [{'type': 'text', 'text': words}], 'stop_reason': 'stop_sequence'}, **marks)
        ends = {'an API error': lambda source: synthetic(source, 'API Error: 500', isApiErrorMessage=True),
                'no reply, and the session went on': lambda source: synthetic(source, entries.NO_RESPONSE)}
        for name, end in ends.items():
            source = Stored()
            source.prompt('A', **HUMAN)
            end(source)
            source.prompt('B', **HUMAN)
            source.say('m2', text('Ok'))
            read = reader.read(source.lines())
            other = replace(read, turns=tuple(replace(turn, source_harness='codex', entries=tuple(
                replace(entry, native=None) for entry in turn.entries)) for turn in read.turns))
            for harness, transcript in (('claude', read), ('codex', other)):
                with self.subTest(name, harness=harness):
                    built = writer.write(transcript, cwd='/new')[0]
                    replies = [row for row in built if row['type'] == 'assistant']
                    self.assertEqual([(row['message']['model'], bool(row.get('isApiErrorMessage')),
                                       row['message']['content'][0]['text']) for row in replies[:1]],
                                     [('<synthetic>', name == 'an API error', transcript.turns[0].end_reason or entries.NO_RESPONSE)])
                    again = reader.read(rows.encode(built).splitlines(keepends=True))
                    self.assertEqual([[entry.kind for entry in turn.entries] for turn in again.turns], [['prompt'], ['prompt', 'text']])
                    # the model is sent what Claude's own file sends: an API error reply never, "No response requested." once
                    # (from another harness, one assistant message more than before, when its turn had no end of its own)
                    words = lambda made: [[{**each, 'effort': None} if isinstance(each, dict) else each for each in said]
                                          for said, _ in sent(made)]  # another harness's turn has no effort to give
                    self.assertEqual(words(built), words(source.rows))
        source = Stored()
        source.prompt('A', **HUMAN)
        read = reader.read(source.lines())
        other = replace(read, turns=tuple(replace(turn, source_harness='codex') for turn in read.turns))
        self.assertEqual([row['type'] for row in writer.write(other, cwd='/new')[0]], ['user'])
        # another harness's turn whose reply was only a call is answered: no "No response requested." after its call
        source = Stored()
        source.prompt('A', **HUMAN)
        asked = source.say('m1', call('c1', 'Bash', command='ls'))
        source.result('c1', 'a', asked, {'stdout': 'a', 'stderr': '', 'interrupted': False})
        source.prompt('B', **HUMAN)
        source.say('m2', text('Ok'))
        read = reader.read(source.lines())
        other = replace(read, turns=tuple(replace(turn, source_harness='codex', entries=tuple(
            replace(entry, native=None) for entry in turn.entries)) for turn in read.turns))
        built = writer.write(other, cwd='/new')[0]
        self.assertNotIn(entries.NO_RESPONSE, json.dumps(sent(built)))  # what the model is sent
        self.assertEqual([row['message']['model'] for row in built if row['type'] == 'assistant' and
                          row['message'].get('model') == '<synthetic>'], [])

    def test_no_response_after_a_command_goes_back_where_claude_wrote_it(self):
        """Claude writes "No response requested." under a command's output when the session goes on, and sends it. Taken for
        the turn before the command, it was written back before the command, so the model got it in another place."""
        s = Stored()
        s.prompt('One', **HUMAN)
        s.say('m1', text('Done one'))
        s.add('system', subtype='turn_duration', durationMs=5)
        s.hidden(entries.CAVEAT.render(), isMeta=True)
        s.hidden(entries.render_command(entries.Command('model')))
        s.hidden(entries.render_command_output(entries.CommandOutput('Set model')))
        s.say('mx', text(entries.NO_RESPONSE))
        s.rows[-1]['message']['model'] = '<synthetic>'
        s.prompt('Two', **HUMAN)
        s.say('m2', text('Done two'))
        built = writer.write(reader.read(s.lines()), cwd='/new')[0]
        self.assertEqual(sent(built), sent(s.rows))  # what the model is sent, and where
        order = lambda made: ['no response' if row['message'].get('model') == '<synthetic>' else row['type']
                              for row in made if row['type'] in ('user', 'assistant')]
        self.assertEqual(order(built), order(s.rows))

    def test_claudes_own_words_are_told_from_what_was_said(self):
        """Read as a prompt or a note, they go into every other harness: as something the person said, or as an order
        not to answer messages that aren't there."""
        def framed(name, *values):
            return entries.FRAMES[name].render(**dict(zip(('text', 'plugin'), values)))
        condition = 'Stop hook feedback:\n[tests pass]: one fails'
        cases = (  # a hidden or marked user row, and (kind, source, topic or kind of context, event, text) of its entry
            (framed('plugin', 'Message from lead:\nGo', 'multiverse'), {}, ('prompt', 'mv2', None, None, 'Message from lead:\nGo')),
            (framed('plugin', 'Go', 'other'), {'origin': {'kind': 'plugin'}}, ('prompt', 'harness', None, None, 'Go')),
            (framed('person', 'Wait'), {'isMeta': True, 'origin': {'kind': 'human'}}, ('prompt', 'person', None, None, 'Wait')),
            (entries.CAVEAT.render(), {'isMeta': True}, ('session_context', None, 'command', None, entries.CAVEAT.render())),
            ([text(condition)], {}, ('harness_note', None, 'goal', 'goal_not_met', condition)),
            ([text('Stop hook feedback:\nno')], {}, ('harness_note', None, 'hook', 'Stop', 'Stop hook feedback:\nno')),
            ('Go on', {'isMeta': True, 'origin': {'kind': 'auto-continuation'}}, ('harness_note', None, 'usage_limit', None, 'Go on')),
            ('<fork-boilerplate>Do this', {}, ('agent_message', 'coordinator', None, None, '<fork-boilerplate>Do this')),
        )
        for content, marks, wanted in cases:
            s = Stored()
            s.prompt('Hi', **HUMAN)
            s.say('m1', text('Yes'))
            s.hidden(content, **marks)
            s.say('m2', text('Well'))
            read = reader.read(s.lines())
            body = next(entry.body for turn in read.turns for entry in turn.entries if entry.ref == 'u2')
            said = getattr(body, 'parts', None) or getattr(body, 'content', None)
            found = (body.entry_kind, getattr(body, 'source', None) or getattr(body, 'relation', None), getattr(body, 'topic', None) or getattr(body, 'kind', None),
                     getattr(body, 'event', None), said[0].text if said else body.text)
            with self.subTest(wanted=wanted):
                self.assertEqual(found, wanted)
                self.assertEqual(sent(writer.write(read, cwd='/new')[0]), sent([
                    {**row, 'message': {**row['message'], 'content': content if isinstance(content, str) else content[0]['text']}}
                    if row['uuid'] == 'u2' else row for row in s.rows]))

    def test_every_entry_has_a_name_of_its_own(self):
        """The stored transcript finds an entry by its row and its place in it. Two with one name would be marked or replaced
        together."""
        s = session()
        parent = s.say('m9', call('z'))
        s.result('z', 'Z', parent)
        s.rows[-1]['message']['content'] += [text('<fork-boilerplate>Do this')]
        names = [(entry.ref, entry.part_index) for turn in reader.read(s.lines()).turns for entry in turn.entries]
        self.assertEqual([name for name in names if names.count(name) > 1], [])
        self.assertEqual(names[-2:], [(s.rows[-1]['uuid'], 0), (s.rows[-1]['uuid'], 1)])

    def test_what_started_no_turn_starts_none_afterwards(self):
        """mv2 tells what Claude says of a typed /compact by the prompt ID of the typed row, from before the boundary. With
        another one it would count a second command that nobody ran. The same goes for a shell escape inside a turn."""
        s = Stored()
        s.prompt('Hi', **HUMAN)
        s.say('m1', text('Yes'))
        s.prompt('/compact')
        s.compact()
        s.hidden('Earlier work', isCompactSummary=True)
        s.hidden(entries.CAVEAT.render(), isMeta=True)
        s.hidden(entries.render_command(entries.Command('compact')))
        s.hidden(entries.render_command_output(entries.CommandOutput('Compacted')))
        s.prompt('On', **HUMAN)
        read = reader.read(s.lines())
        again = reader.read(rows.encode(writer.write(read, cwd='/new')[0]).splitlines(keepends=True))
        self.assertEqual(kinds(read), kinds(again))
        self.assertEqual([turn.kind for turn in again.turns], ['prompt', 'command', 'prompt'])
        s.hidden('<bash-input>ls</bash-input>')  # run while the turn goes on: it starts none
        read = reader.read(s.lines())
        again = reader.read(rows.encode(writer.write(read, cwd='/new')[0]).splitlines(keepends=True))
        self.assertEqual((kinds(read), len(read.turns)), (kinds(again), 3))

    def test_a_written_session_numbers_its_turns_as_claude_does(self):
        """Claude reads two prompts as one turn only where they share a turnPosition, and goes on counting after a resume
        only from a file whose turns have one: a written session without them splits such a turn, in the direct read and
        in the stored one, and stops Claude numbering what comes after."""
        s, queued = Stored(), {**HUMAN, 'promptSource': 'queued'}
        notice = {'origin': {'kind': 'task-notification'}, 'promptSource': 'system', 'turnOrigin': 'task_notification'}
        at = lambda person, turn: {'turnPosition': {'promptIndex': person, 'turnIndex': turn}}
        s.prompt('Say ALPHA.', **at(1, 1), **queued)
        s.attach('total_tokens_reminder')
        s.prompt('Then say BETA.', **at(1, 1), **queued)  # typed during /compact: Claude answers both in one turn
        s.say('m1', text('ALPHA BETA'))
        s.add('system', subtype='turn_duration', durationMs=5)
        for task in ('t1', 't2', 't3'):  # background tasks' notices, delivered together
            s.prompt(entries.render_notice(entries.TaskNotice(task, 'completed', 'shell', 'make', exit_code=0)),
                     **at(1, 2), **notice)
        s.say('m2', text('All done'))
        s.prompt('<bash-input>ls</bash-input>', turnOrigin='human')
        s.hidden('<bash-stdout>a</bash-stdout><bash-stderr></bash-stderr>', **at(2, 3))
        s.compact()
        s.hidden('Earlier work', isCompactSummary=True, **at(2, 3))
        s.hidden(entries.CAVEAT.render(), isMeta=True)
        s.hidden(entries.render_command(entries.Command('compact')))
        gamma = s.prompt('And GAMMA?', **at(3, 4), **HUMAN)
        said = s.say('m3', text('GAMMA'))
        s.compact()  # it keeps the last prompt and its reply, written again after it: no turns of their own
        s.rows[-1]['compactMetadata']['preservedMessages'] = {'anchorUuid': gamma, 'uuids': [gamma, said],
                                                             'allUuids': [gamma, said]}
        s.hidden('Up to GAMMA', isCompactSummary=True, **at(3, 4))
        s.prompt('And DELTA?', **at(4, 5), **HUMAN)
        s.say('m4', text('DELTA'))
        read = reader.read(s.lines())
        turns = lambda transcript: [[getattr(entry.body, 'started_turn', 'shell') for entry in turn.entries
                                     if entry.body.entry_kind in ('prompt', 'task_notice', 'user_shell')]
                                    for turn in transcript.turns]
        self.assertEqual(turns(read)[:3], [[True, False], [True, False, False], ['shell']])
        numbered = lambda made: [(str(row['message']['content'])[:12], row['turnPosition']) for row in made
                                 if 'turnPosition' in row]
        for version in ('2.1.285', '2.1.358'):
            made = writer.write(read, cwd='/new', version=version)[0]
            self.assertEqual(numbered(made), numbered(s.rows))  # the values Claude gave, counted in the new file
            again = reader.read(rows.encode(made).splitlines(keepends=True))
            self.assertEqual((turns(again), kinds(again)), (turns(read), kinds(read)))
            stored = {each['turn_ref'] for each in provider._turns(rows.encode(made)).values()}
            self.assertEqual(len(stored), len(read.turns))  # the stored read names the written rows' turns by them
        # From another harness, a message that joined the turn is written as a prompt row of its own: it joins by its number.
        other = lambda number, body, role: nt.Entry(body=body, role=role, ref=f'x:{number}', at=f'2026-12-30T10:00:0{number}.000Z')
        notice = lambda number, task, started: other(number, nt.TaskNotice(
            task_id=task, status='completed', task_kind='shell', summary='make', started_turn=started), 'harness')
        for harness in ('codex', 'agy'):
            with self.subTest(harness=harness):
                pair = nt.Turn(id='x:1', kind='prompt', source='person', source_harness=harness, entries=(
                    other(1, nt.Prompt(parts=(nt.TextPart(text='Say ALPHA.'),), source='person', started_turn=True), 'user'),
                    other(2, nt.Prompt(parts=(nt.TextPart(text='Then BETA.'),), source='person', started_turn=False), 'user'),
                    other(3, nt.Text(parts=(nt.TextPart(text='ALPHA BETA'),)), 'assistant')))
                batch = nt.Turn(id='x:4', kind='prompt', source='harness', source_harness=harness, entries=(
                    notice(4, 't1', True), notice(5, 't2', False), notice(6, 't3', False),
                    other(7, nt.Text(parts=(nt.TextPart(text='All three'),)), 'assistant')))
                again = reader.read(rows.encode(writer.write(nt.NormalizedTranscript(turns=(pair, batch)), cwd='/new',
                                                             version='2.1.358')[0]).splitlines(keepends=True))
                self.assertEqual(turns(again), [[True, False], [True, False, False]])
        for version in (None, '2.1.284'):  # a Claude that stores none, or one not named: written as before
            made = writer.write(read, cwd='/new', version=version)[0]
            self.assertFalse(any('turnPosition' in row for row in made))

    def test_a_session_is_written_for_the_installed_claude_unless_one_is_named(self):
        """With no version named, the written session follows the Claude the agent runs: its turn numbers, and the version
        on its rows, which our reader takes for a restart where a later Claude goes on."""
        s = Stored()
        s.prompt('Go', **HUMAN)
        s.say('m1', text('Gone'))
        request = NormalizeWriteRequest(transcript=reader.read(s.lines()), cwd='/new', native_id='0b0c5e5e-1d4e-4f5a-8a1b-2c3d4e5f6a7b')

        def written(installed, **settings):
            with patch('multiverse.harnesses.claude.claude_version', return_value=installed) as asked:
                made = provider.write(replace(request, settings=settings or None), executable='/bin/claude')
            rows_ = [json.loads(line) for line in made.files[0].content.splitlines()]
            return ({row.get('version') for row in rows_ if row.get('type') == 'user'},
                    any('turnPosition' in row for row in rows_), asked.call_args)
        self.assertEqual(written((2, 1, 358))[:2], ({'2.1.358'}, True))
        self.assertEqual(written((2, 1, 358))[2].kwargs, {'timeout': provider.VERSION_WAIT})
        self.assertEqual(written((2, 1, 284))[:2], ({'2.1.284'}, False))
        self.assertEqual(written(None)[:2], ({None}, False))  # unread or too slow: as before
        self.assertEqual(written((2, 1, 358), version='2.1.300')[:2], ({'2.1.300'}, True))  # a named one wins
        self.assertEqual(written((2, 1, 358), version='2.1.250')[:2], ({'2.1.250'}, False))
        with patch('multiverse.harnesses.claude.claude_version') as asked:  # no Claude on the agent's PATH: none is asked
            made = provider.write(request, executable=None)
        asked.assert_not_called()
        self.assertFalse(any('turnPosition' in row or row.get('version') for row in map(json.loads, made.files[0].content.splitlines())))

    def test_a_version_too_slow_to_read_is_none_and_asked_again(self):
        """A write waits at most a moment for the installed Claude's version. If a slow answer were kept as none, every
        later launch would lose its version check for that binary until the process ends."""
        from multiverse.harnesses import claude as adapter
        with tempfile.TemporaryDirectory() as folder:
            binary = os.path.join(folder, 'claude')
            with open(binary, 'w') as file:
                file.write('#!/bin/sh\nsleep "${SLOW:-0}"\necho "2.1.358 (Claude Code)"\n')
            os.chmod(binary, 0o755)
            adapter._versions.pop(os.path.realpath(binary), None)
            with patch.dict(os.environ, {'SLOW': '2'}):
                self.assertIsNone(adapter.claude_version(binary, timeout=0.1))
            self.assertEqual(adapter.claude_version(binary), (2, 1, 358))
            adapter._versions.pop(os.path.realpath(binary), None)

    def test_a_written_session_resumed_by_a_later_claude_is_restarted(self):
        """The rows of a written session name the Claude it is written for, so a later Claude going on from it is a restart,
        as in a file of Claude's own, which ends the pending wake-up; the same Claude keeps it."""
        s = Stored()
        s.prompt('Go', **HUMAN)
        s.say('m1', call('w', 'ScheduleWakeup', delaySeconds=60, prompt='Look', reason='to see'))
        said = schedule.RESULTS['ScheduleWakeup'][1]({}, schedule.Wakeup('01:03:00', 60, 1797037380000))
        s.result('w', said.content, 'u1', said.structured)
        read = reader.read(s.lines())
        for named, resumed, replaces in (('2.1.358', '2.1.358', 'w'), ('2.1.358', '2.1.360', None), (None, '2.1.360', 'w')):
            with self.subTest(named=named, resumed=resumed):
                more = Stored()
                more.rows = list(writer.write(read, cwd='/new', version=named)[0])
                last = more.rows[-1]['uuid']
                more.prompt('On', **HUMAN)
                more.rows[-1]['parentUuid'] = last
                more.say('m2', call('w2', 'ScheduleWakeup', delaySeconds=60, prompt='Look', reason='again'))
                for row in more.rows[-2:]:
                    row['version'] = resumed
                calls = [entry.body for turn in reader.read(more.lines()).turns for entry in turn.entries
                         if entry.kind == 'tool_call']
                self.assertEqual(calls[-1].arguments.replaces, replaces)

    def test_a_timer_that_a_restart_ended_does_not_start_again(self):
        """Claude starts a transcript's jobs again when it resumes. So a timer that Antigravity lost in a restart would fire in the
        written session, long after, with nobody expecting it."""
        def said(minute, body):
            return nt.Entry(body=body, at=at(minute))

        def timer(minute, name):
            return (said(minute, nt.ToolCall(call_id=name, arguments=nt.SchedulePromptArgs(prompt='Look', delay_seconds=7200))),
                    said(minute, nt.ToolResult(call_id=name, detail=nt.SchedulePromptDetail(outcome='scheduled', schedule_id=name))))
        stopped = said(3, nt.HarnessNote(topic='restart', content=(nt.TextPart(text='All stopped'),)))
        unfinished = said(3, nt.TaskNotice(task_id='t', task_kind='shell', status='unfinished_at_restart'))
        for notes, ended in (((), 0), ((stopped,), 2), ((unfinished,), 2)):
            with self.subTest(notes=[each.kind for each in notes]):
                turn = nt.Turn(id='x:0', source_harness='agy', kind='prompt', entries=(
                    said(0, nt.Prompt(parts=(nt.TextPart(text='Go'),), source='person', started_turn=True)),
                    *timer(1, 'one'), *timer(2, 'two'), *notes))
                built, _ = writer.write(nt.NormalizedTranscript(turns=(turn,)), cwd='/new')
                self.assertEqual(sum(len(row['attachment'].get('ended', ())) for row in built if row['type'] == 'attachment'), ended)

    def test_a_schedule_that_fired_is_the_one_claude_has(self):
        """The writer gives another harness's schedule an ID of Claude's, and can turn a timer into a one-time job. With the old ID
        or kind on its firing, nothing in the session says what fired, and the next read takes it for another schedule."""
        def said(minute, body):
            return nt.Entry(body=body, at=at(minute))

        def made(minute, name, **when):
            return (said(minute, nt.ToolCall(call_id=name, arguments=nt.SchedulePromptArgs(prompt=f'Look {name}', **when))),
                    said(minute, nt.ToolResult(call_id=name, detail=nt.SchedulePromptDetail(outcome='scheduled', schedule_id=f'task-{name}'))))

        def fired(minute, name, kind):
            return said(minute, nt.ScheduledPrompt(prompt=f'Look {name}', schedule_id=f'task-{name}', kind=kind, started_turn=True,
                                                   fired_at=at(minute)))
        again = fired(6, 'c', 'cron')
        start = said(0, nt.Prompt(parts=(nt.TextPart(text='Go'),), source='person', started_turn=True))
        turn = nt.Turn(id='x:0', source_harness='agy', kind='prompt', entries=(
            start, *made(1, 'a', delay_seconds=120), *made(2, 'b', delay_seconds=120),
            *made(3, 'c', cron='* * * * *', recurring=True, max_iterations=2), fired(4, 'a', 'timer'), fired(5, 'b', 'timer'), again,
            said(7, nt.Compaction(trigger='harness', summary='So far', kept=(again,)))))
        built, _ = writer.write(nt.NormalizedTranscript(turns=(turn,)), cwd='/new')
        jobs = [row['toolUseResult']['id'] for row in built if 'id' in (row.get('toolUseResult') or {})]
        fires = [row for row in built if row.get('subtype') == 'scheduled_task_fire'][:3]
        self.assertEqual([(row.get('taskKind'), row.get('cronKind'), row['content'].split(' (')[0]) for row in fires], [
            ('loop', 'loop', 'Claude resuming /loop wakeup'), *[(None, None, 'Running scheduled task')] * 2])
        self.assertEqual([row['taskId'] for row in fires[1:]], jobs)
        self.assertEqual([row['scheduledTaskId'] for row in built if row.get('scheduledTaskId')][1:3], jobs)
        read = [entry.body for each in reader.read(rows.encode(built).splitlines(keepends=True)).turns for entry in each.entries]
        self.assertEqual([body.schedule_id for body in read if body.entry_kind == 'scheduled_prompt'],
                         [body.detail.schedule_id for body in read if body.entry_kind == 'tool_result'])
        # The job has one more firing. What the compaction kept of the first is none.
        carried = [row['attachment'] for row in built if row.get('attachment', {}).get('type') == 'session_cron_carry']
        self.assertEqual([task['id'] for task in carried[-1]['tasks']], jobs[1:])

    def test_a_wakeup_whose_prompt_is_the_loop_command_is_written_as_claude_stores_it(self):
        """Claude stores such a wake-up as the row that says it fired, the /loop command, and the command's hidden prompt.
        Written with the command first, the firing and its prompt read as part of the turn before, and the turn is lost."""
        s = Stored()
        s.prompt('<command-message>loop</command-message>\n<command-name>/loop</command-name>\n'
                 '<command-args>Look</command-args>', origin={'kind': 'human'}, promptSource='typed')
        s.hidden([{'type': 'text', 'text': '# /loop: Look'}], isMeta=True, turnCompanion=True)
        s.say('m1', text('Waiting'))
        s.add('system', subtype='turn_duration', durationMs=5)
        fire = s.add('system', subtype='scheduled_task_fire', content='Claude resuming /loop wakeup (Dec 30 5:23pm)',
                     isMeta=False, taskId='t9', taskKind='loop', cronKind='loop', prompt='/loop Look')
        s.prompts += 1
        s.add('user', fire, promptId=f'p{s.prompts}', scheduledTaskId='t9', wakeupSource='loop_wakeup',
              turnOrigin='scheduled', message={'role': 'user', 'content': '<command-message>loop</command-message>\n'
                                               '<command-name>/loop</command-name>\n<command-args>Look</command-args>'})
        s.hidden([{'type': 'text', 'text': '# /loop: Look'}], isMeta=True, turnCompanion=True, wakeupSource='loop_wakeup')
        s.say('m2', text('Looked'))
        read = reader.read(s.lines())
        built = writer.write(read, cwd='/new')[0]
        again = reader.read(rows.encode(built).splitlines(keepends=True))
        self.assertEqual(kinds(again), kinds(read))
        self.assertEqual(len(again.turns), 2)
        self.assertEqual(sent(built), sent(s.rows))
        order = lambda made: [row.get('subtype') or ('hidden' if row.get('isMeta') else 'command') for row in made
                              if row['type'] in ('system', 'user')][-3:]
        self.assertEqual(order(built), order(s.rows[:-1]))  # the firing, the command, its prompt
        command, prompt = [row for row in built if row['type'] == 'user'][-2:]
        self.assertEqual(prompt['promptId'], command['promptId'])  # one prompt, as Claude has it
        for harness in ('codex', 'agy'):  # such a wake-up in another harness's turn: the same rows, from the entries alone
            other = replace(read, turns=tuple(replace(turn, source_harness=harness, entries=tuple(
                replace(entry, native=None) for entry in turn.entries)) for turn in read.turns))
            with self.subTest(harness):
                built = writer.write(other, cwd='/new')[0]
                again = reader.read(rows.encode(built).splitlines(keepends=True))
                self.assertEqual([[entry.kind for entry in turn.entries][:2] for turn in again.turns],
                                 [['user_command', 'text'], ['user_command', 'scheduled_prompt']])
                self.assertEqual(order(built), ['scheduled_task_fire', 'command', 'hidden'])
                command, prompt = [row for row in built if row['type'] == 'user'][-2:]
                self.assertEqual((prompt['promptId'], command['turnOrigin']), (command['promptId'], 'scheduled'))

    def test_a_written_compaction_names_the_rows_it_kept_as_written(self):
        """A compaction of Claude's own names the rows it kept (preservedMessages, preservedSegment). The writer writes
        them under new IDs, and copied as they were the names were the source's: none was in the written file, so the
        boundary kept nothing for labels, mv2's walk or Claude's resume. Claude's own recordings of the four compactions
        that keep rows, and their forks, on 2.1.347 and on 2.1.358 (whose rows have no text, so a stand-in is given)."""
        fixtures = __file__.rpartition('/')[0] + '/fixtures/claude'
        def filled(row):
            row = {'sessionId': 's', 'timestamp': '2026-12-14T00:00:00Z', **row}
            if row['type'] == 'user' and 'message' not in row:
                row['message'] = {'role': 'user', 'content': 'Earlier' if row.get('isCompactSummary') else 'x'}
            if row['type'] == 'assistant' and 'message' not in row:
                row['message'] = {'id': f'm{row["uuid"]}', 'role': 'assistant', 'content': [{'type': 'text', 'text': 'y'}]}
            return row
        sessions = [(f'2.1.347 {case}', side, recording[side])
                    for case, recording in json.loads(open(f'{fixtures}/forks-2.1.347.json').read())['forks'].items()
                    for side in ('original', 'fork')]
        sessions += [(f'2.1.358 {case} {how}', side, made[side])
                     for case, ways in json.loads(open(f'{fixtures}/forks-2.1.358.json').read())['forks'].items()
                     for how, made in ways.items() for side in ('original', 'fork')]
        segment = anchored = 0
        for case, side, recorded in sessions:
            source = [filled(row) for row in recorded]
            boundary = [row for row in source if row.get('subtype') == 'compact_boundary'][-1]
            kept = boundary['compactMetadata']['preservedMessages']['uuids']
            if side == 'original' and 'preservedSegment' not in boundary['compactMetadata']:  # as Claude 2.1.316 on writes it
                boundary['compactMetadata']['preservedSegment'] = {
                    'headUuid': kept[0], 'anchorUuid': boundary['compactMetadata']['preservedMessages']['anchorUuid'],
                    'tailUuid': kept[-1]}
            read = reader.read([json.dumps(row).encode() + b'\n' for row in source])
            built = writer.write(read, cwd='/new', version='2.1.358')[0]
            names = {row['uuid'] for row in built}
            with self.subTest(case=case, side=side):
                for written in (row for row in built if row.get('subtype') == 'compact_boundary'):
                    metadata = written['compactMetadata']
                    messages, kept_segment = metadata.get('preservedMessages', {}), metadata.get('preservedSegment', {})
                    named = [*messages.get('uuids', ()), *messages.get('allUuids', ()), messages.get('anchorUuid'),
                             *kept_segment.values()]
                    self.assertLessEqual({name for name in named if name}, names)
                    segment += bool(kept_segment)
                # "Summarize from here" anchors its kept rows on its own boundary: written, on the written boundary
                if side == 'original' and boundary['compactMetadata']['preservedMessages']['anchorUuid'] == boundary['uuid']:
                    written = [row for row in built if row.get('subtype') == 'compact_boundary'][-1]
                    self.assertEqual(written['compactMetadata']['preservedMessages']['anchorUuid'], written['uuid'])
                    anchored += 1
                # The session context a 2.1.358 "from here" or automatic compaction kept reads back placed otherwise, as it
                # did before names were mapped: an older fault of its own.
                if side == 'original' and not (case.startswith('2.1.358') and ('from here' in case or 'automatic' in case)):
                    again = reader.read(rows.encode(built).splitlines(keepends=True))
                    keeps = lambda transcript: [[each.kind for each in entry.body.kept] for turn in transcript.turns
                                                for entry in turn.entries if entry.kind == 'compaction']
                    self.assertEqual(keeps(again), keeps(read))
                    self.assertTrue(any(keeps(again)))
        self.assertTrue(segment)
        self.assertEqual(anchored, 3)  # 2.1.347's, and 2.1.358's by --fork-session and by /branch

    def test_a_wakeup_a_compaction_kept_stays_in_the_order_it_was_kept(self):
        """What a compaction kept is written as it reads there: inside the kept rows the command form's firing is not moved
        in front of its command. Moved, those rows would no longer be the ones the compaction names."""
        s = Stored()
        s.prompt('<command-message>loop</command-message>\n<command-name>/loop</command-name>\n'
                 '<command-args>Look</command-args>', origin={'kind': 'human'}, promptSource='typed')
        s.hidden([{'type': 'text', 'text': '# /loop: Look'}], isMeta=True, turnCompanion=True)
        s.say('m1', text('Waiting'))
        s.add('system', subtype='turn_duration', durationMs=5)
        fire = s.add('system', subtype='scheduled_task_fire', content='Claude resuming /loop wakeup (Dec 30 5:23pm)',
                     isMeta=False, taskId='t9', taskKind='loop', cronKind='loop', prompt='/loop Look')
        s.prompts += 1
        command = s.add('user', fire, promptId=f'p{s.prompts}', scheduledTaskId='t9', wakeupSource='loop_wakeup',
                        turnOrigin='scheduled', message={'role': 'user', 'content': '<command-message>loop</command-message>\n'
                                                         '<command-name>/loop</command-name>\n<command-args>Look</command-args>'})
        hidden = s.hidden([{'type': 'text', 'text': '# /loop: Look'}], isMeta=True, turnCompanion=True, wakeupSource='loop_wakeup')
        said = s.say('m2', text('Looked'))
        s.compact()  # it keeps the wake-up's command, its prompt and the reply
        s.rows[-1]['compactMetadata']['preservedMessages'] = {'anchorUuid': command, 'uuids': [command, hidden, said],
                                                             'allUuids': [command, hidden, said]}
        s.hidden('Earlier work', isCompactSummary=True)
        s.prompt('On', origin={'kind': 'human'}, promptSource='typed')
        s.say('m3', text('Ok'))
        read = reader.read(s.lines())
        built = writer.write(read, cwd='/new')[0]
        again = reader.read(rows.encode(built).splitlines(keepends=True))
        self.assertEqual((len(again.turns), kinds(again)), (len(read.turns), kinds(read)))
        kept = lambda transcript: [[entry.kind for entry in each.body.kept] for turn in transcript.turns
                                   for each in turn.entries if each.kind == 'compaction']
        self.assertEqual(kept(again), kept(read))
        boundary = next(index for index, row in enumerate(built) if row.get('subtype') == 'compact_boundary')
        written = [row.get('subtype') or ('hidden' if row.get('isMeta') else 'command') for row in built[boundary + 1:]
                   if row['type'] in ('system', 'user') and not row.get('isCompactSummary')][:3]
        self.assertEqual(written, ['command', 'scheduled_task_fire', 'hidden'])

    def test_only_its_own_firing_ends_a_wakeup(self):
        """Claude's rows name no wake-up, so its firing is taken for that of the one pending. A job's firing without a name, and one
        that a compaction stored again, ended it as well, and the next wake-up then replaced nothing."""
        def wake(source, name):
            parent = source.say(name, call(name, 'ScheduleWakeup', delaySeconds=600, prompt='Look', reason='to see'))
            stored = schedule.RESULTS['ScheduleWakeup'][1]({}, schedule.Wakeup('01:30:00', 600, 1797037380000))
            source.result(name, stored.content, parent, stored.structured)

        def fire(source, **marks):
            source.add('system', subtype='scheduled_task_fire', prompt='Look', **marks)
            source.hidden('Look', isMeta=True)

        def a_job_without_a_name(source):
            fire(source)

        def stored_again(source):
            source.compact()
            source.hidden(entries.render_compaction(entries.Summary('So far', True)), isCompactSummary=True)
            source.hidden('Look', isMeta=True, scheduledTaskId='timer-1', wakeupSource='loop_wakeup')

        def its_own(source):
            fire(source, taskKind='loop', cronKind='loop')
        for happens, replaced in ((a_job_without_a_name, 'second'), (stored_again, 'second'), (its_own, None)):
            with self.subTest(happens=happens.__name__):
                s = Stored()
                s.prompt('Go', **HUMAN)
                wake(s, 'first')
                fire(s, taskKind='loop', cronKind='loop')
                wake(s, 'second')
                happens(s)
                s.prompt('On', **HUMAN)
                wake(s, 'third')
                calls = [entry.body for turn in reader.read(s.lines()).turns for entry in turn.entries if entry.kind == 'tool_call']
                self.assertEqual([each.arguments.replaces for each in calls], [None, None, replaced])

    def test_a_firing_is_a_turn_of_the_schedule(self):
        """A scheduled task's prompt hangs on the row that says it fired: hidden for a cron job, or the /loop command
        itself for a wake-up. The person started neither turn, though a typed /loop is read as a person's row."""
        s = Stored()
        s.prompt('<command-message>loop</command-message>\n<command-name>/loop</command-name>\n'
                 '<command-args>Look</command-args>', origin={'kind': 'human'}, promptSource='typed')
        s.hidden([{'type': 'text', 'text': '# /loop: Look'}], isMeta=True, turnCompanion=True)
        s.say('m1', text('Waiting'))
        s.add('system', subtype='turn_duration', durationMs=5)
        fire = s.add('system', subtype='scheduled_task_fire', content='Claude resuming /loop wakeup (Dec 30 5:23pm)',
                     isMeta=False, taskId='t9', taskKind='loop', cronKind='loop', prompt='/loop Look')
        s.prompts += 1
        s.add('user', fire, promptId=f'p{s.prompts}', scheduledTaskId='t9', wakeupSource='loop_wakeup',
              turnOrigin='scheduled', message={'role': 'user', 'content': '<command-message>loop</command-message>\n'
                                               '<command-name>/loop</command-name>\n<command-args>Look</command-args>'})
        s.hidden([{'type': 'text', 'text': '# /loop: Look'}], isMeta=True, turnCompanion=True, wakeupSource='loop_wakeup')
        s.say('m2', text('Looked'))
        s.add('system', subtype='turn_duration', durationMs=5)
        cron = s.add('system', subtype='scheduled_task_fire', content='Running scheduled task (Dec 30 5:25pm)',
                     isMeta=False, taskId='c1', prompt='Check the build')
        s.prompts += 1
        s.add('user', cron, promptId=f'p{s.prompts}', isMeta=True, scheduledTaskId='c1',
              message={'role': 'user', 'content': 'Check the build'})
        s.say('m3', text('Built'))
        read = reader.read(s.lines())
        self.assertEqual([(turn.kind, turn.source) for turn in read.turns],
                         [('prompt', 'person'), ('prompt', 'schedule'), ('prompt', 'schedule')])

    def test_a_firing_takes_the_fire_row_it_hangs_on_wherever_claude_wrote_it(self):
        """Claude can store a firing's fire row while another turn still replies, under that turn's end written after it.
        Without it a wake-up read as a cron job's firing at its prompt's time, and written back it joined that turn (22cf6a98)."""
        loop = {'taskKind': 'loop', 'cronKind': 'loop'}
        command = '<command-message>loop</command-message>\n<command-name>/loop</command-name>\n<command-args>Look</command-args>'
        for form, marks, prompt, kind in (('a hidden wake-up', loop, 'Look', 'timer'), ('a /loop wake-up', loop, command, 'timer'),
                                          ('a cron job', {}, 'Look', 'cron')):
            with self.subTest(form=form):
                s = Stored()
                s.prompt('Go', **HUMAN)
                s.say('m1', text('Working'))
                fire = s.add('system', subtype='scheduled_task_fire', content='Claude resuming /loop wakeup (Dec 30 5:23pm)',
                             isMeta=False, taskId='t9', prompt='Look', timestamp='2026-12-30T17:23:00Z', **marks)
                s.say('m1', text('Still working'), parent='u1')
                end = s.add('system', subtype='turn_duration', durationMs=5)
                s.rows[int(fire[1:])]['parentUuid'] = end
                s.prompts += 1
                s.add('user', fire, promptId=f'p{s.prompts}', scheduledTaskId='t9', timestamp='2026-12-30T17:24:00Z',
                      message={'role': 'user', 'content': prompt},
                      **({'isMeta': True} if prompt == 'Look' else {'wakeupSource': 'loop_wakeup', 'turnOrigin': 'scheduled'}))
                if prompt != 'Look':  # the command form: the /loop command hangs on the fire row, its hidden prompt on it
                    s.hidden([{'type': 'text', 'text': '# /loop: Look'}], isMeta=True, turnCompanion=True, wakeupSource='loop_wakeup')
                s.say('m2', text('Looked'))
                read = reader.read(s.lines())
                self.assertEqual([(turn.kind, turn.source) for turn in read.turns], [('prompt', 'person'), ('prompt', 'schedule')])
                firing = next(entry.body for entry in read.turns[1].entries if entry.kind == 'scheduled_prompt')
                self.assertEqual((firing.kind, firing.fired_at), (kind, '2026-12-30T17:23:00Z'))
                built = writer.write(read, cwd='/new')[0]
                again = reader.read(rows.encode(built).splitlines(keepends=True))
                self.assertEqual(([(turn.kind, turn.source) for turn in again.turns], kinds(again)),
                                 ([(turn.kind, turn.source) for turn in read.turns], kinds(read)))

    def test_a_reply_goes_back_with_what_only_claude_reads(self):
        """Claude sends a redacted block back as it is, and takes a null `perTurnEffort` as no effort at all. An entry
        that a rewind left behind was never sent again."""
        s = Stored()
        s.prompt('Hi', **HUMAN)
        s.say('m1', {'type': 'redacted_thinking', 'data': 'c2VjcmV0'})
        s.say('m1', text('Yes'))
        for row in s.rows[1:]:
            row['perTurnEffort'] = None
        read = reader.read(s.lines())
        thinking = read.turns[0].entries[1]
        self.assertEqual((thinking.body.redacted, thinking.body.opaque.data, thinking.effort), (True, b'c2VjcmV0', None))
        built, _ = writer.write(read, cwd='/new')
        self.assertEqual(sent(built), sent(s.rows))
        self.assertEqual([row.get('perTurnEffort', 'absent') for row in built if row['type'] == 'assistant'], [None, None])
        turn = read.turns[0]
        gone = replace(read, turns=(replace(turn, entries=(*turn.entries[:2], replace(turn.entries[2], abandoned=True))),))
        self.assertNotIn('"Yes"', json.dumps(writer.write(gone, cwd='/new')[0]))

    def test_an_interruption_a_compaction_kept_is_written_back(self):
        """Claude's compaction only names the rows it kept. An interruption has no entry of its own in its turn, so the
        model would read a reply that breaks off as a whole one."""
        s = Stored()
        s.prompt('Go', **HUMAN)
        s.say('m1', text('It beg'))
        stop = s.hidden([text('[Request interrupted by user]')])
        s.compact()
        s.rows[-1]['compactMetadata']['preservedMessages'] = {
            'anchorUuid': 'u4', 'uuids': ['u0', 'u1', stop], 'allUuids': ['u0', 'u1', stop]}
        s.hidden('Earlier work', isCompactSummary=True)
        s.prompt('On', **HUMAN)
        read = reader.read(s.lines())
        self.assertEqual([entry.kind for entry in read.turns[0].entries[-1].body.kept], ['prompt', 'text', 'harness_note'])
        built, _ = writer.write(read, cwd='/new')
        stops = [text('[Request interrupted by user]')]
        self.assertEqual([row['message']['content'] == stops for row in built if row['type'] == 'user'],
                         [False, True, False, False, True, False])

    def test_a_summary_after_what_was_kept_stays_after_it(self):
        """After "Summarize from here" the summary is of what came after the kept messages. In front of them, the model
        would take the older messages for the newer ones. A rewind can leave the summary behind, but not what was kept."""
        s = Stored()
        for word in ('One', 'Two'):
            s.prompt(word, **HUMAN)
            s.say(f'm-{word}', text(f'Said {word}'))
        s.compact()
        s.rows[-1]['compactMetadata']['preservedMessages'] = {'anchorUuid': 'u4', 'uuids': ['u0', 'u1'], 'allUuids': ['u0', 'u1']}
        stored = entries.render_compaction(entries.Summary('Two was said', False, {'transcript': '/old/session.jsonl'}))
        s.hidden(stored, isCompactSummary=True)
        s.attach('environment', 'You are in /work')  # said anew of the session: not one of the kept entries
        s.prompt('Three', **HUMAN)

        def words(transcript):
            built, lost = writer.write(transcript, cwd='/new')
            self.assertEqual(lost, ())
            start = max(place for place, row in enumerate(built) if row.get('subtype') == 'compact_boundary')
            return built, [re.search('One|Two was said|Two|Three|Four', json.dumps(row['message']['content']))[0]
                           for row in built[start + 1:] if 'message' in row]
        read = reader.read(s.lines())
        compaction = next(entry.body for turn in read.turns for entry in turn.entries if entry.kind == 'compaction')
        self.assertIsNone(compaction.summary)
        self.assertEqual([(entry.kind, getattr(entry.body, 'topic', None)) for entry in compaction.kept],
                         [('prompt', None), ('text', None), ('harness_note', 'summary')])
        for each in (read, reader.read(rows.encode(words(read)[0]).splitlines(keepends=True))):  # and once more
            built, said = words(each)
            self.assertEqual(said, ['One', 'One', 'Two was said', 'Three'])
            self.assertEqual([row['message']['content'] for row in built if row.get('isCompactSummary')], [stored])
        foreign = replace(read, turns=tuple(replace(turn, source_harness='codex', entries=tuple(
            replace(entry, native=None, **({'body': replace(compaction, kept=tuple(replace(
                each, native=None) for each in compaction.kept))} if entry.kind == 'compaction' else {}))
            for entry in turn.entries)) for turn in read.turns))
        self.assertEqual(words(foreign)[1], ['One', 'One', 'Two was said', 'Three'])
        note = nt.Entry(body=nt.HarnessNote(content=(nt.TextPart(text='Two was said'),), topic='summary'), at=at(9))
        noted = replace(foreign.turns[-1], entries=(*foreign.turns[-1].entries, note))  # no compaction's: a note like others
        self.assertEqual([row.get('isCompactSummary') for row in writer.write(replace(foreign, turns=(noted,)), cwd='/new')[0]],
                         [None, None])
        s.prompt('Four', **HUMAN)
        s.rows[-1]['parentUuid'] = 'u1'  # a rewind to a prompt that was kept
        self.assertEqual(words(reader.read(s.lines()))[1], ['One', 'One', 'Four'])

    def test_an_earlier_compaction_that_was_kept_is_its_summary_alone(self):
        """"Summarize from here" after another compaction names that one's boundary, its summary and what is left of its
        messages, one by one. With the earlier compaction as a whole, the model would read those messages twice."""
        def keep(*uuids):
            s.compact()
            s.rows[-1]['compactMetadata']['preservedMessages'] = {'uuids': list(uuids), 'allUuids': list(uuids), 'anchorUuid': None}
            return s.rows[-1]
        s, summary = Stored(), lambda said: entries.render_compaction(entries.Summary(said, False))
        for word in ('One', 'Two', 'Three'):
            s.prompt(word, **HUMAN)
            s.say(f'm-{word}', text(f'Said {word}'))
        keep('u2', 'u3', 'u4', 'u5')
        s.hidden(summary('One was said'), isCompactSummary=True)
        second = keep('u6', 'u7', 'u2', 'u3')
        second['compactMetadata']['preservedMessages']['anchorUuid'] = second['uuid']
        s.hidden(summary('Three was said'), isCompactSummary=True)
        s.prompt('Four', **HUMAN)
        read = reader.read(s.lines())
        last = [entry.body for turn in read.turns for entry in turn.entries if entry.kind == 'compaction'][-1]
        self.assertEqual([(entry.kind, getattr(entry.body, 'topic', None)) for entry in last.kept], [
            ('harness_note', 'summary'), ('prompt', None), ('text', None), ('harness_note', 'summary')])
        built, _ = writer.write(read, cwd='/new')
        self.assertEqual([row.get('subtype') for row in built].count('compact_boundary'), 2)
        start = max(place for place, row in enumerate(built) if row.get('subtype') == 'compact_boundary')
        self.assertEqual([re.search('(One|Two|Three|Four)( was said)?', json.dumps(row['message']['content']))[0]
                          for row in built[start + 1:]], ['One was said', 'Two', 'Two', 'Three was said', 'Four'])

    def test_rows_one_at_a_time_give_the_same_transcript(self):
        """The stored transcript grows row by row and takes over only the places a row is said to have changed. One that is
        left out stays stale for good."""
        source, whole, grown, place = session(), reader.Reader(), [], 0

        def take(places):
            for turn, entry in places:
                now = whole.turn(turn)
                if entry is not None:
                    old = grown[turn].entries
                    grown[turn] = replace(grown[turn], entries=(*old[:entry], now.entries[entry], *old[entry + 1:]))
                elif turn == len(grown):
                    grown.append(replace(now, entries=()))
                else:
                    grown[turn] = replace(now, entries=tuple(
                        replace(each, in_context=mine.in_context) for each, mine in zip(grown[turn].entries, now.entries)))
        for line in source.lines():
            item = transcripts.entry(place, line)
            place += item.size
            take(whole.feed(item, json.loads(line)))
        take(whole.end())
        self.assertEqual(tuple(grown), reader.read(source.lines()).turns)

    def test_a_job_that_ended_stays_ended_through_a_compaction(self):
        """A compaction stores old calls again. Read as new ones they would bring a deleted job back, and it would run in
        the resumed session."""
        made, s = {'cron': '0 9 * * *', 'prompt': 'Check', 'recurring': True}, Stored()

        def create(id, **marks):
            parent = s.say(f'm{len(s.rows)}', call(id, 'CronCreate', **made), **marks)
            said = schedule.RESULTS['CronCreate'][1](made, schedule.Job(id, 'Every day at 9am', True, expires_after_ms=30 * 86_400_000))
            s.result(id, said.content, parent, None if marks else said.structured)
        s.prompt('Go', **HUMAN)
        create('keep')
        create('gone')
        parent = s.say('m9', call('c3', 'CronDelete', id='gone'))
        s.result('c3', 'Cancelled job gone.', parent, {'id': 'gone'})
        s.compact()
        create('gone', copied=True)
        create('old', copied=True)  # from before an earlier compaction: Claude doesn't find it either
        s.prompt('On', **HUMAN)
        s.say('mx', text('Yes'))
        ctx = Context()
        read, place = reader.Reader(ctx=ctx), 0
        for line in s.lines():
            item = transcripts.entry(place, line)
            place += item.size
            read.feed(item, json.loads(line))
        self.assertEqual([job.schedule_id for job in ctx.schedules.pending(ctx.at)], ['keep'])
        built, _ = writer.write(read.transcript(), cwd='/new')
        carried = [row['attachment'] for row in built if row['type'] == 'attachment']
        self.assertEqual([[task['id'] for task in row['tasks']] for row in carried], [['keep']] * 2)

    def test_a_job_claude_stopped_at_exit_stays_stopped_when_written(self):
        """Claude writes a job the person stopped on leaving into its carry's `ended`, and doesn't start it again on resume.
        A written session that dropped that would have Claude start it again from its call, live in 2.1.358."""
        made = {'cron': '*/1 * * * *', 'prompt': 'Check', 'recurring': True}

        def create(s, id, reply):
            parent = s.say(reply, call(f'c{id}', 'CronCreate', **made))
            said = schedule.RESULTS['CronCreate'][1](made, schedule.Job(id, 'Every minute', True, expires_after_ms=7 * 86_400_000))
            s.result(f'c{id}', said.content, parent, said.structured)

        def session(after_compaction, again=None):
            s = Stored()
            s.prompt('Go', **HUMAN)
            create(s, 'j1', 'm1')
            s.say('m2', text('Done'))
            task = {'id': 'j1', 'cron': made['cron'], 'prompt': 'Check', 'createdAt': 1, 'recurring': True}
            if after_compaction == 'plugin':  # a plugin's install keeps no named rows; Claude's carry comes after it
                s.add('system', subtype='compact_boundary', compactMetadata={'trigger': 'manual', 'preTokens': 9},
                      logicalParentUuid=f'u{len(s.rows) - 1}', parentUuid=None)
                s.prompt('A summary of what came before.')
                s.say('m3', text('Understood.'), copied=True)
            elif after_compaction:
                s.compact()
            if after_compaction:  # Claude got the job back from a carry: it names it in both
                s.attach('session_cron_carry', tasks=[task])
                s.attach('session_cron_carry', tasks=[task], ended=['j1'])
            else:
                s.attach('session_cron_carry', tasks=[], ended=['j1'])
            if again is not None:  # made again after it was stopped: the later call wins
                s.prompt('Again', **HUMAN)
                create(s, again, 'm4')
            return s

        def pending(lines):
            ctx = Context()
            read, place = reader.Reader(ctx=ctx), 0
            for line in lines:
                item = transcripts.entry(place, line)
                place += item.size
                read.feed(item, json.loads(line))
            return read, [job.schedule_id for job in ctx.schedules.pending(ctx.at)]

        for after_compaction in (False, True, 'plugin'):
            with self.subTest(after_compaction=after_compaction):
                read, jobs = pending(session(after_compaction).lines())
                self.assertEqual(jobs, [])
                built, _ = writer.write(read.transcript(), cwd='/new', version='2.1.358')
                carried = [row['attachment'] for row in built if row.get('attachment', {}).get('type') == 'session_cron_carry']
                self.assertEqual({key: value for key, value in carried[-1].items() if key != 'type'}, {'tasks': [], 'ended': ['j1']})
                self.assertEqual(pending(json.dumps(row).encode() + b'\n' for row in built)[1], [])
            for again in ('j2',):  # Claude's job IDs are random, so one made again has a new one
                with self.subTest(after_compaction=after_compaction, again=again):
                    read, jobs = pending(session(after_compaction, again).lines())
                    self.assertEqual(jobs, [again])
                    built, _ = writer.write(read.transcript(), cwd='/new', version='2.1.358')
                    self.assertEqual(pending(json.dumps(row).encode() + b'\n' for row in built)[1], [again])

    def test_a_message_names_its_sender_also_without_a_relation(self):
        """Antigravity doesn't say how the sender of an agent's message is related. Claude names a sender only in an envelope, so
        without one the model can't tell who wrote it, or that another agent did."""
        sent = nt.AgentMessage(sender='worker', content=(nt.TextPart(text='done'),), started_turn=True)
        for body, sender in ((sent, 'worker'), (replace(sent, sender=None), 'agent'), (replace(sent, started_turn=False), 'worker')):
            turn = nt.Turn(id='x:0', source_harness='agy', kind='prompt', entries=(
                nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='Go'),), source='person', started_turn=True), at=at(0)),
                nt.Entry(body=nt.ToolCall(call_id='c', arguments=nt.OtherToolArgs(name='view', arguments={})), at=at(1)),
                nt.Entry(body=nt.ToolResult(call_id='c', detail=nt.OtherToolDetail(outcome='ok'), content=sent.content), at=at(2)),
                nt.Entry(body=body, at=at(3))))
            built, _ = writer.write(nt.NormalizedTranscript(turns=(turn,)), cwd='/new')
            self.assertIn(f'<agent-message from="{sender}">\ndone\n</agent-message>',
                          built[-1]['message']['content'] if body.started_turn else built[-1]['attachment']['prompt'])

    def test_sealed_thinking_goes_back_only_into_its_own_harness(self):
        """Claude keeps its thinking when the person switches the model, and the API leaves out what doesn't fit. So it goes back
        whatever the model. Another harness's payload would go to Anthropic as a signature it never gave."""
        def sealed(harness, **more):
            return nt.Entry(at=at(1), body=nt.Thinking(
                **more, opaque=nt.OpaquePayload(format='x', data=b'c2ln', harness=harness, model='some-other-model')))
        for harness, entry, kept, lost in (
                ('claude', sealed('claude', text='Hm'), [{'type': 'thinking', 'thinking': 'Hm', 'signature': 'c2ln'}], 0),
                ('claude', sealed('claude', redacted=True), [{'type': 'redacted_thinking', 'data': 'c2ln'}], 0),
                ('codex', sealed('codex', redacted=True), [], 1), ('codex', sealed('codex', text='Hm'), [], 1)):
            turn = nt.Turn(id='x:0', source_harness=harness, kind='prompt', entries=(
                nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='Go'),), source='person', started_turn=True), at=at(0)), entry,
                nt.Entry(body=nt.Text(parts=(nt.TextPart(text='Done'),)), at=at(2))))
            built, missing = writer.write(nt.NormalizedTranscript(turns=(turn,)), cwd='/new', model='claude-haiku-5-5')
            blocks = [block for row in built if row['type'] == 'assistant' for block in row['message']['content']]
            self.assertEqual((blocks, len(missing)), ([*kept, text('Done')], lost))
            self.assertEqual('c2ln' in json.dumps(built), bool(kept))

    def test_a_marker_is_one_only_where_its_image_is(self):
        """A person can type "[Image #9]", or attach a PDF beside a picture. The real markers must still place their pictures,
        or another harness's model reads them as words, and Claude's own prompt must come back as it was."""
        def block(kind, mime):
            return {'type': kind, 'source': {'type': 'base64', 'media_type': mime, 'data': PNG}}
        first, second, file = block('image', 'image/png'), block('image', 'image/gif'), block('document', 'application/pdf')
        for said, files, ids, expected in (
                ('As in [Image #9], see [Image #1] here', [first], [1], ['As in [Image #9], see ', 'image/png', ' here']),
                ('See [Image #1] and the file', [first, file], [1], ['See ', 'image/png', ' and the file', 'application/pdf']),
                ('[Image #2] before [Image #1]', [file, first, second], [1, 2], ['image/gif', ' before ', 'image/png', 'application/pdf']),
                ('Only [Image #1]', [first, second], [1, 2], ['Only ', 'image/png', 'image/gif']),
                ('Which? [Image #1]', [first, second], None, ['Which? [Image #1]', 'image/png', 'image/gif'])):
            with self.subTest(said):
                s = Stored()
                s.prompt([text(said), *files], **HUMAN, **({'imagePasteIds': ids} if ids else {}))
                found = reader.read(s.lines())
                self.assertEqual([getattr(part, 'mime_type', None) or part.text for part in found.turns[0].entries[0].body.parts], expected)
                row = writer.write(found, cwd='/work')[0][0]
                self.assertEqual((row['message']['content'], row.get('imagePasteIds')), ([text(said), *files], ids))

    def test_a_turn_that_names_no_harness_is_not_claudes(self):
        """Taken for Claude's own, another harness's instructions are stored as what the person said, and the model follows
        them as such."""
        note = nt.HarnessNote(content=(nt.TextPart(text='Use the other tool'),), topic='instructions')
        call = nt.ToolCall(call_id='c', arguments=nt.OtherToolArgs(name='Read', arguments={'path': 'a'}))
        result = nt.ToolResult(call_id='c', detail=nt.OtherToolDetail(outcome='ok'), content=(nt.TextPart(text='A'),))
        turn = nt.Turn(kind='preamble', source='harness', end_state='interrupted', native=keep('claude-turn', {'ended': {'marks': {}}}),
                       entries=tuple(nt.Entry(body=body, at=at(1)) for body in (
                           note, call, result, nt.Compaction(trigger='harness', summary='Read a', kept=(nt.Entry(body=note, at=at(2)),)))))
        for name in (None, 'codex'):
            built, _ = writer.write(nt.NormalizedTranscript(turns=(replace(turn, source_harness=name),)), cwd='/new')
            with self.subTest(source_harness=name):
                self.assertEqual([row['type'] for row in built if 'Use the other tool' in json.dumps(row)], ['attachment'] * 2)
                tool = next(row['message']['content'][0]['name'] for row in built if row['type'] == 'assistant')
                self.assertEqual(tool, f"{name or 'other'}_Read")  # not Claude's tool of that name
                self.assertIn('[Request interrupted by user]', json.dumps(built))

    def test_another_harness_is_told_in_claudes_words(self):
        """What describes the other session misleads the model here, and a foreign thinking block or token count makes
        Claude refuse or compact the conversation."""
        def said(minute, body, **more):
            return nt.Entry(body=body, at=at(minute), model='gpt-6', effort='high',
                            usage=nt.TokenUsage(input_tokens=900_000), **more)

        def part(words):
            return (nt.TextPart(text=words),)
        picture = nt.ImagePart(mime_type='image/png', data=base64.b64decode(PNG))
        turns = (nt.Turn(source_harness='codex', kind='prompt', end_state='interrupted', ended_at=at(9), entries=(
            said(0, nt.SessionContext(kind='environment', text='Other folder')),
            said(0, nt.Prompt(parts=(*part('Look '), picture, *part(' here')), source='person', started_turn=True)),
            said(1, nt.Thinking(text='Hm, reasoning')),
            said(1, nt.Text(parts=part('Looking'))),
            said(2, nt.ToolCall(call_id='x|1', arguments=nt.OtherToolArgs(name='view', arguments={'n': float('inf')}))),
            said(2, nt.ToolCall(call_id='x|2', arguments=nt.OtherToolArgs(name='Read', arguments='plain'))),
            said(3, nt.ToolResult(call_id='x|1', detail=nt.OtherToolDetail(outcome='ok'), content=part('Seen'))),
            said(4, nt.Prompt(parts=part('Message from lead:\nFaster'), source='mv2', started_turn=False)),
            said(5, nt.TaskNotice(task_id='t', task_kind='shell', status='failed', summary='make', started_turn=False)),
            said(6, nt.HarnessNote(content=part('a.txt changed'), topic='file_changed')))),
            nt.Turn(source_harness='agy', kind='prompt', entries=(
                said(10, nt.AgentMessage(sender='helper', relation='subagent', content=part('Report'), started_turn=True)),
                said(11, nt.Text(parts=part('Good'))),
                said(12, nt.Compaction(trigger='harness', opaque=nt.OpaquePayload(format='x', data=b'x', harness='agy'),
                                       kept=(said(12, nt.Prompt(parts=part('Kept'), source='person')),)))))
        )
        built, lost = writer.write(nt.NormalizedTranscript(turns=turns), cwd='/new', model='claude-haiku-5-5')
        self.assertEqual([row['type'] for row in built], [
            'user', 'system', 'assistant', 'assistant', 'assistant', 'user', 'user', 'attachment', 'attachment', 'attachment',
            'user', 'user', 'assistant', 'system', 'user', 'user'])
        prompt, aside, reply, viewed, readed, seen, missing, steer, notice, note, stopped, report, _, _, summary, kept = built
        self.assertEqual(prompt['message']['content'][0]['text'], 'Look [Image #1] here')
        self.assertEqual((aside['subtype'], aside['content']), ('informational', 'Hm, reasoning'))  # the model never sees it
        self.assertEqual({row['message']['id'] for row in (viewed, readed)}, {reply['message']['id']})
        self.assertEqual((viewed['message']['content'][0]['name'], readed['message']['content'][0]['name']), ('view', 'codex_Read'))
        self.assertTrue(missing['message']['content'][0]['is_error'])
        self.assertEqual((seen['parentUuid'], missing['parentUuid']), (viewed['uuid'], readed['uuid']))
        self.assertEqual((steer['attachment']['origin'], steer['attachment']['sentAs']), (rows.MV2['origin'], 'system'))
        self.assertIn('Background command "make" failed', notice['attachment']['prompt'])
        self.assertEqual(note['rendered'], reminder('a.txt changed'))
        self.assertEqual(stopped['message']['content'], [text('[Request interrupted by user for tool use]')])
        self.assertIn('<agent-message from="helper">\nReport\n</agent-message>', report['message']['content'])
        self.assertTrue(summary['isCompactSummary'] and writer.NO_SUMMARY in summary['message']['content'])
        self.assertEqual((kept['message']['content'], 'origin' in kept), ('Kept', False))
        whole = json.dumps(built)
        self.assertFalse([word for word in ('gpt-6', '900000', 'Other folder', 'Infinity') if word in rows.encode(built).decode()])
        self.assertEqual({row['message']['model'] for row in built if row['type'] == 'assistant'}, {'claude-haiku-5-5'})
        self.assertEqual(len(lost), 2, whole)

    def test_the_instructions_of_a_command_are_written_also_when_nobody_says_the_model_saw_them(self):
        """`model_saw` can be left open. Taken for "no", the command became a line on the screen, and what it told the model
        was gone, with nothing in `lost`."""
        for saw, kinds in ((None, ['user', 'user']), (True, ['user', 'user']), (False, ['system'])):
            turn = nt.Turn(id='x:0', source_harness='agy', kind='prompt', entries=(nt.Entry(at=at(0), body=nt.UserCommand(
                name='review', args='1', expansion='Review PR 1', model_saw=saw)),))
            built, _ = writer.write(nt.NormalizedTranscript(turns=(turn,)), cwd='/new')
            self.assertEqual([row['type'] for row in built], kinds)
            if saw is not False:
                self.assertIn('<command-name>/review</command-name>', built[0]['message']['content'])
                self.assertEqual((built[1]['message']['content'], built[1]['isMeta']), ('Review PR 1', True))

    def test_a_shell_escape_that_printed_nothing_keeps_its_exit_code(self):
        """A command such as `test` says all it has to say with its exit code. Left out, the model isn't told that it failed."""
        for code, said in ((1, '<bash-stdout></bash-stdout><bash-stderr></bash-stderr><bash-exit-code>1</bash-exit-code>'),
                           (None, None)):
            with self.subTest(code=code):
                turn = nt.Turn(id='x:0', source_harness='codex', kind='prompt', entries=(
                    nt.Entry(at=at(0), body=nt.UserShell(command='test -e a', exit_code=code)),))
                built, lost = writer.write(nt.NormalizedTranscript(turns=(turn,)), cwd='/new')
                self.assertEqual(([row['message']['content'] for row in built], lost), (
                    ['<bash-input>test -e a</bash-input>', *([said] if said else [])], ()))

    def test_a_command_the_model_never_saw_stays_on_the_screen(self):
        """Claude sends the `local_command` rows of its own commands. One for another harness's `/fast` would tell the
        model of something it was never told."""
        turn = nt.Turn(source_harness='agy', kind='prompt', entries=(
            nt.Entry(body=nt.Prompt(parts=(nt.TextPart(text='Hi'),), source='person'), at=at(1)),
            nt.Entry(body=nt.UserCommand(name='fast', args='on', output='Fast mode on', model_saw=False), at=at(2)),
            nt.Entry(body=nt.TaskNotice(task_id='t', task_kind='shell', status='unfinished_at_restart', summary='watch'), at=at(3)),
            nt.Entry(body=nt.Compaction(trigger='person', instructions='Keep the names', summary='Short'), at=at(4)),
            nt.Entry(body=nt.Compaction(trigger='harness'), at=at(5))))
        built, lost = writer.write(nt.NormalizedTranscript(turns=(turn,)), cwd='/new')
        shown = built[1]
        self.assertEqual((shown['subtype'], shown['content']), ('informational', '/fast on\nFast mode on'))
        self.assertNotIn('local_command', [row.get('subtype') for row in built])
        self.assertEqual(lost, ('task_notice: summary is left out', 'compaction: instructions is left out',
                                'what came before a compaction that left neither a summary nor messages'))
        self.assertIn(writer.NOTHING_LEFT, built[-1]['message']['content'])
        s = Stored()
        s.prompt('Hi', **HUMAN)
        s.add('system', subtype='local_command', content=entries.render_command(entries.Command('cost')))
        self.assertTrue(reader.read(s.lines()).turns[1].entries[0].body.model_saw)
        s.rows[1]['version'] = '2.1.280'  # this Claude didn't send them yet
        old = reader.read(s.lines())
        self.assertFalse(old.turns[1].entries[0].body.model_saw)
        built, _ = writer.write(old, cwd='/new')  # today's Claude would send it
        self.assertEqual([row.get('subtype') for row in built], [None, 'informational'])
        s = Stored()  # a command that it was told of, and whose output it wasn't
        s.prompt(entries.render_command(entries.Command('cost')))
        s.add('system', subtype='local_command', version='2.1.280',
              content=entries.render_command_output(entries.CommandOutput('Total: 1')))
        old = reader.read(s.lines())
        body = old.turns[0].entries[0].body
        self.assertEqual((body.model_saw, body.output), (True, None))
        self.assertEqual((old.turns[0].end_state, old.turns[0].ended_at), ('finished', at(1)))
        built, _ = writer.write(old, cwd='/new')
        self.assertEqual([(row.get('subtype'), row.get('content')) for row in built], [(None, None), ('informational', 'Total: 1')])

    def test_a_reply_to_a_command_before_any_prompt_stays_behind_it(self):
        """The reply belongs to the turn before the first prompt, which core puts first. Written in that order, the model
        would have answered a command that nobody had given yet."""
        s = Stored()
        s.prompt(entries.render_command(entries.Command('tidy')))
        s.say('m1', text('Tidied'))
        s.say('m2', text('All of it'))
        s.prompt('Next', **HUMAN)
        read = reader.read(s.lines())
        command, preamble, after = read.turns
        self.assertEqual((command.kind, preamble.kind), ('command', 'preamble'))
        built, _ = writer.write(replace(read, turns=(preamble, command, after)), cwd='/new')
        self.assertEqual(sent(built), sent(s.rows))

    def test_a_plugins_compaction_holds_its_messages_alone(self):
        """GOAT's summaries are messages. The context that Claude announces again after them is this session's, and the note
        that a summary can't be read would be wrong in another harness's copy."""
        s = Stored()
        s.prompt('Go', **HUMAN)
        s.compact()
        s.hidden('Summary of turns 1–1 of this conversation:\n\nWent.', rowSource='hook')
        s.say('k1', text('I went.'), copied=True)
        s.attach('environment', 'You are in /work')
        s.say('m1', text('And on'))
        read = reader.read(s.lines())
        self.assertEqual(kinds(read), [['prompt', 'compaction', 'session_context', 'text']])
        compaction = read.turns[0].entries[1].body
        self.assertEqual((compaction.trigger, compaction.summary), ('harness', None))
        self.assertEqual([(entry.kind, 'hook' in repr(entry.native)) for entry in compaction.kept],
                         [('prompt', True), ('text', False)])  # GOAT's mark stays with the copy
        s.rows[1]['compactMetadata']['trigger'] = 'manual'  # the person typed /compact, and GOAT did it
        self.assertEqual(reader.read(s.lines()).turns[0].entries[1].body.trigger, 'person')
        foreign = nt.Turn(source_harness='codex', entries=(replace(read.turns[0].entries[1], native=None),))
        built, lost = writer.write(nt.NormalizedTranscript(turns=(foreign,)), cwd='/new')
        self.assertEqual(([row['type'] for row in built], lost), (['system', 'user', 'assistant'], ()))

    def test_a_script_is_written_as_the_calls_it_made(self):
        """Most Codex models do all their work in scripts. Written as they are, the next model would see a tool it doesn't
        have, and little of what the commands said."""
        def ran(id, command, output):
            return nt.ScriptAction(
                call=nt.ToolCall(call_id=id, arguments=nt.ShellArgs(command=command)),
                result=nt.ToolResult(call_id=id, detail=nt.ShellDetail(state='completed', exit_code=0),
                                     content=(nt.TextPart(text=output),)))

        def scripts(*scripts):
            said = []
            for number, (outcome, actions) in enumerate(scripts):
                said += [nt.Entry(body=nt.ToolCall(call_id=f's{number}', arguments=nt.RunScriptArgs(source='go()')), at=at(1)),
                         nt.Entry(body=nt.ToolResult(call_id=f's{number}', content=(nt.TextPart(text='short'),), detail=(
                             nt.RunScriptDetail(outcome=outcome, actions=actions))), at=at(2))]
            turn = nt.Turn(source_harness='codex', entries=tuple(said))
            return writer.write(nt.NormalizedTranscript(turns=(turn,)), cwd='/new')
        built, lost = scripts(('completed', (ran('e1', 'ls', 'all of it'), ran('e2', 'pwd', '/work'))), ('completed', ()))
        blocks = [row['message']['content'][0] for row in built]
        self.assertEqual([block.get('name') or block['content'] for block in blocks],
                         ['Bash', 'Bash', 'all of it', '/work', 'run_script', 'Script completed\nOutput:\nshort'])
        self.assertEqual([block['tool_use_id'] for block in blocks if 'tool_use_id' in block], ['e1', 'e2', 's1'])
        self.assertEqual(lost, ('run_script: source is left out', 'run_script: output is left out'))

    def test_a_command_that_was_seen_to_end_is_over(self):
        """Codex has no notices: its model asks a command in the background. Claude goes by notices alone, so without one
        it would tell the next model on resume that the command didn't finish."""
        def asked(state, code, *more, action='poll'):
            said = (nt.Prompt(parts=(nt.TextPart(text='Go'),), source='person'),
                    nt.ToolCall(call_id='r', arguments=nt.ShellArgs(command='make\npart')),
                    nt.ToolResult(call_id='r', detail=nt.ShellDetail(state='running', task_id='7', wall_time_ms=9)),
                    *(each for n, (s, c) in enumerate((('running', None), (state, code), (state, code))) for each in (
                        nt.ToolCall(call_id=f'p{n}', arguments=nt.TaskControlArgs(action=action, task_id='7')),
                        nt.ToolResult(call_id=f'p{n}', detail=nt.TaskControlDetail(outcome='ok', state=s, exit_code=c)))), *more)
            turn = nt.Turn(source_harness='codex', entries=tuple(nt.Entry(body=body, at=at(1)) for body in said))
            built, _ = writer.write(nt.NormalizedTranscript(turns=(turn,)), cwd='/new')
            return [(number, entries.parse_notice(row['attachment']['prompt'])) for number, row in enumerate(built)
                    if row['type'] == 'attachment']
        (place, notice), = asked('completed', 2)
        self.assertEqual((place, notice.task_id, notice.status, notice.exit_code), (7, '7', 'failed', 2))
        self.assertEqual([each.status for _, each in asked('completed', 0)], ['completed'])
        self.assertEqual([each.status for _, each in asked('killed', None)], ['stopped'])
        self.assertEqual(asked('running', None), [])
        self.assertEqual(asked('killed', None, action='kill'), [])  # its TaskStop says it
        self.assertEqual([each.status for _, each in asked('completed', None, action='kill')], ['completed'])  # it came too late
        own = nt.TaskNotice(task_id='7', task_kind='shell', status='completed', summary='make', started_turn=False)
        self.assertEqual(len(asked('completed', 0, own)), 1)

    def test_a_row_nobody_knows_never_stops_a_read(self):
        """Claude adds row and attachment types in most versions. The rest of a conversation must still be read, and the
        loss named."""
        s = session()
        s.attach('brand_new', 'You have a new thing', field=1)
        s.attach('brand_new_too')
        s.hidden([text('a'), {'type': 'brand_new_block', 'field': 2}])
        s.add('user', message={'role': 'user', 'content': 7}, promptId='px')
        s.add('assistant', message={'id': 'mx', 'content': [{'type': 'tool_use', 'id': 'q'}, 'words']})
        s.add('user', message='words', cwd=7, sessionId=['x'])
        s.add('attachment', attachment={'field': 1})
        s.add('attachment', attachment={'type': 'hook_additional_context', 'toolUseID': ['x']})
        s.say('my', {'type': 'text', 'text': 7})
        s.add('system', subtype='informational', content='For the screen')
        s.add('brand_new_row')
        s.say('m9', text('Still here'))
        s.result('nobody', 'A result without its call', None)
        read = reader.read([*s.lines(), b'{"type": "user", "mess'])
        self.assertEqual(kinds(read)[-2:], [
            ['prompt', 'text', 'harness_note', 'session_context', 'prompt'], ['harness_note', 'text']])
        new = read.turns[-2].entries[3].body
        self.assertEqual((new.kind, new.text), ('unknown', 'You have a new thing'))
        self.assertEqual(len(read.lost), 10, read.lost)
        odd = keep('claude-row', {'attachment': {'type': 7}})
        odd = nt.Entry(body=nt.HarnessNote(content=(nt.TextPart(text='x'),)), native=odd, at=at(1))
        read = replace(read, turns=(*read.turns, replace(read.turns[-1], entries=(odd,))))
        built, lost = writer.write(read, cwd='/new')
        self.assertEqual(lost, ('an entry of the kind harness_note whose shape is unknown',))
        self.assertIn(reminder('You have a new thing'), [row.get('rendered') for row in built])
        self.assertIn('brand_new_block', json.dumps(built))


if __name__ == '__main__':
    unittest.main()
