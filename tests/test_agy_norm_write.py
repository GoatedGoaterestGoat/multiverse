"""Writing a normalized transcript as an Antigravity conversation, read back from the database bytes it returns."""
from collections import Counter
from dataclasses import fields, replace
import io
from itertools import product
import json
import random
import re
import struct
import unittest
from unittest.mock import patch
from uuid import UUID
import zlib

from isolation import isolate

from multiverse import normalized_transcript as nt
from multiverse.normalized_transcript.codec import transcript_from_data, transcript_to_data
from multiverse.harnesses.agy import db, norm_formats as fmt, norm_media, norm_read, norm_write, proto, storage

try:
    from PIL import Image
except ImportError:
    Image = None


HOME = '/agy-home'
AT = '2026-12-12T10:00:00.123456789Z'
DONE, CANCELED, ERROR, INTERRUPTED = fmt.DONE, fmt.CANCELED, fmt.ERROR, fmt.INTERRUPTED
USER, PLANNER, CHECKPOINT, SYSTEM, TOOL = 14, 15, 23, 101, 132
SILENT = 'Command exited with code 0.\n\nNo output from the command.'
MOVED = 'the place of a message between a tool call and its result, which it now follows'


def text(*texts):
    return tuple(nt.TextPart(text=each) for each in texts)


def said(words, role='assistant', **facts):
    return nt.Entry(body=nt.Text(parts=text(words)), role=role, at=AT, **facts)


def prompt(words, source='person', parts=None, **facts):
    return nt.Entry(body=nt.Prompt(parts=parts or text(words), source=source), role='user', at=AT, **facts)


def pair(args, detail=None, content=(), call_id='call', *, interruption=None, native=None, result_native=None, **facts):
    """A call and its result as entries."""
    return [
        nt.Entry(body=nt.ToolCall(call_id=call_id, arguments=args, native=native), role='assistant', at=AT, **facts),
        nt.Entry(body=nt.ToolResult(call_id=call_id, tool=args.tool_name, detail=detail, content=content, native=result_native,
                                    interruption=interruption), role='harness', at=AT)]


SCRIPT_OUTPUT = 'line "one"\nline two'


def script_launch(outer=(), detail=nt.ShellDetail(state='completed', exit_code=0), content=text(SCRIPT_OUTPUT), cell='7', **result):
    """A Codex script that still ran when Codex answered, with the one command it had started."""
    inner = nt.ScriptAction(call=nt.ToolCall(call_id='inner', arguments=nt.ShellArgs(command='make')), result=nt.ToolResult(
        call_id='inner', detail=detail, content=content, **result))
    return pair(nt.RunScriptArgs(source='js'), nt.RunScriptDetail(outcome='running', cell_id=cell, actions=(inner,)), outer)


def script_poll(words=SCRIPT_OUTPUT, task='7', call_id='poll', *, script=True, outcome='ok', action='poll', **result):
    return pair(nt.TaskControlArgs(action=action, task_id=task, script=script), nt.TaskControlDetail(outcome=outcome),
                words if isinstance(words, tuple) else text(words), call_id=call_id, **result)


def sample_args(spec):
    """The least a call of a catalog tool can say."""
    sample = {'str': 'x', 'int': 1, 'bool': True, 'tuple': ()}
    needed = {each.name: sample.get(str(each.type).partition('[')[0].partition(' ')[0], 'x')
              for each in fields(spec.args_type) if each.default is each.default_factory}
    if spec.name in ('task_control', 'plan_mode', 'task_board', 'update_goal'):
        needed = {next(iter(needed)): {'task_control': 'poll', 'plan_mode': 'enter', 'task_board': 'list',
                                       'update_goal': 'paused'}[spec.name]}
    return spec.args_type(**needed)


NO_PILLOW = {'PIL': None, 'PIL.Image': None, 'PIL.ImageOps': None}
LS = {'id': 'call', 'name': 'run_command', 'arguments_json': '{"CommandLine": "ls", "WaitMsBeforeAsync": 10000}'}


def payload(message, format, **provenance):
    return nt.OpaquePayload(format=format, data=message.to_bytes(), harness='agy', **provenance)


class Written:
    """A written session, with its steps decoded."""

    def __init__(self, *turns, harness='claude', **options):
        turns = tuple(each if isinstance(each, nt.Turn) else nt.Turn(entries=tuple(each), source_harness=harness)
                      for each in turns)
        self.session = norm_write.write_normalized_session(nt.NormalizedTranscript(turns=turns), home=HOME, **options)
        self.id, self.files, self.lost = self.session.native_id, self.session.files, self.session.lost
        with db.open_bytes(self.files[f'conversations/{self.id}.db']) as opened:
            self.meta = opened.trajectory_meta()
            self.rows = list(opened.steps())
            self.generated = [*opened.gen_metadata(), *opened.executor_metadata()]
        self.steps = [row.decode_payload() for row in self.rows]

    def kinds(self):
        return [step.get('type') for step in self.steps]

    def links(self):
        """For each step in order, its type and the (turn, entry, kept) indexes of what it was made of."""
        found = [(row.step_type, []) for row in self.rows]
        for link in self.session.written.rows:
            index = int(link.native_row.removeprefix(f'{self.meta.trajectory_id}:step-'))
            found[index][1].append((link.turn_index, link.entry_index, link.kept_index))
        return found

    def of(self, kind):
        return [step for step in self.steps if step.get('type') == kind]

    def calls(self):
        return [(call.get('name'), json.loads(call.get('arguments_json'))) for step in self.of(PLANNER)
                for call in step.get('planner_response').get('tool_calls')]

    def call_ids(self):
        return [call.get('id') for step in self.of(PLANNER) for call in step.get('planner_response').get('tool_calls')]

    def results(self):
        """Each result as the status, its text, and the error the model is shown for a failed one."""
        return [fmt.StepText(step.get('status'), step.get('generic').get('result').get('result', ''),
                             step.get('error').get('short_error') if step.get('error') else '') for step in self.of(TOOL)]

    def messages(self):
        return [step.get('system_message').get('message') for step in self.of(SYSTEM)]

    def prompts(self):
        return [(step.get('user_input').get('user_response'), step.get('metadata').get('source')) for step in self.of(USER)]


def run(command, wait=10_000, **more):
    return 'run_command', {'CommandLine': command, 'WaitMsBeforeAsync': wait, **more}


def ran(output='', code=0):
    return fmt.build_shell(fmt.Shell('completed', output, code))


def png(width, height, *, extra=b''):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    rows = b''.join(b'\0' + b'\x40\x80\xc0' * width for _ in range(height))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + (chunk(b'tEXt', extra) if extra else b'') + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


class SessionTests(unittest.TestCase):
    def setUp(self):
        isolate(self)

    def test_unknown_versions_are_refused(self):
        """A newer schema read as version 1 would resume a conversation that silently says something else."""
        for field in ('schema_version', 'catalog_version'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                norm_write.write_normalized_session(nt.NormalizedTranscript(**{field: 2}), home=HOME)

    def test_a_session_is_new_and_linked_to_itself(self):
        """Steps that name another conversation or lack fresh IDs load, and then mix up the two conversations."""
        entries = [prompt('hello'), said('hi'), *pair(nt.ShellArgs(command='ls'), nt.ShellDetail(state='completed'))]
        written = Written(entries, entries[:1], cwd='/work here')
        self.assertEqual(str(UUID(written.id)), written.id)
        self.assertNotEqual(written.id, Written(entries).id)
        self.assertEqual((written.meta.cascade_id, written.meta.trajectory_type), (written.id, 4))
        self.assertEqual(written.generated, [])
        metadata = [step.get('metadata') for step in written.steps]
        for index, meta in enumerate(metadata):
            info = meta.get('source_trajectory_step_info')
            self.assertEqual((info.get('trajectory_id'), info.get('cascade_id'), info.get('step_index', 0)),
                             (written.meta.trajectory_id, written.id, index))
            self.assertEqual((meta.get('created_at').get('seconds'), meta.get('created_at').get('nanos')),
                             (1797069600, 123456789))
        self.assertEqual(len({meta.get('model_api_content_id') for meta in metadata}), len(metadata))
        self.assertEqual(len({meta.get('execution_id') for meta in metadata}), 2)
        self.assertEqual(written.files.keys(), {f'conversations/{written.id}.db'})

    def test_a_session_can_be_given_its_id(self):
        """The caller has stored the ID by then; a conversation written under another one could never be resumed by it."""
        wanted = 'A1B2C3D4-0000-4000-8000-000000000001'
        picture = nt.Entry(body=nt.Prompt(parts=(nt.ImagePart(data=png(2, 2)),), source='person'), role='user')
        written = Written([picture], native_id=wanted)
        self.assertEqual((written.id, written.meta.cascade_id), (wanted.lower(),) * 2)
        self.assertEqual({path.split('/')[1].partition('.')[0] for path in written.files}, {wanted.lower()})
        step = written.steps[0]
        self.assertEqual(step.get('metadata').get('source_trajectory_step_info').get('cascade_id'), wanted.lower())
        self.assertNotEqual(written.meta.trajectory_id, wanted.lower())
        for wrong in ('', 'latest', '../' + wanted):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                Written([picture], native_id=wrong)

    def test_now_stands_in_only_for_times_that_are_missing(self):
        """Used where a time is known, it would move the conversation to the day it was converted."""
        def times(*turns, **options):
            written = Written(*turns, **options)
            return [step.get('metadata').get('created_at').get('seconds') for step in written.steps]
        bare = replace(prompt('a'), at=None)
        now, known = '2026-12-13T09:30:00+01:00', 1797069600
        self.assertEqual(times([bare], now=now), [1797150600])
        self.assertEqual(times([bare, prompt('b'), bare], now=now), [known] * 3)
        self.assertEqual(times(nt.Turn(entries=(bare,), source_harness='claude', started_at=AT), now=now), [known])
        self.assertEqual(times([bare], now='2026-12-13 08:30'), [1797150600])  # no zone is UTC, wherever this runs
        self.assertEqual(times([replace(bare, at='2026-12-13')], now=now), [1797150600])
        for wrong in ('', 'today', '2026-13-01T00:00:00Z', '2026-12-13', '2026-12-13+05:00', '20261213'):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                times([bare], now=wrong)

    def test_another_harness_s_model_usage_and_reasoning_stay_out(self):
        """Zero counts, stub generation rows and unsigned reasoning each break or distort the next real request."""
        opaque = nt.OpaquePayload(format='claude-thinking-v1', data=b'signed', harness='claude')
        written = Written([
            prompt('go'),
            nt.Entry(body=nt.Thinking(text='secret plan', opaque=opaque), role='assistant', at=AT),
            said('done', model='claude-opus', usage=nt.TokenUsage(input_tokens=0, output_tokens=5)),
            nt.Entry(body=nt.SessionContext(kind='environment', text='cwd: /secret'), role='harness')])
        self.assertEqual(written.kinds(), [USER, PLANNER])
        self.assertEqual(written.generated, [])
        for step in written.steps:
            for name in ('generator_model', 'model_usage', 'model_cost'):
                self.assertIsNone(step.get('metadata').get(name))
            self.assertNotIn(b'secret', step.to_bytes())
        self.assertIn('reasoning from claude', written.lost)

    def test_a_reply_is_one_step_followed_by_its_results(self):
        """Antigravity pairs a call with its result by position and ID; a split reply leaves calls that look unanswered."""
        first, second = (pair(nt.ShellArgs(command=name), nt.ShellDetail(state='completed'), text(name), name)
                         for name in ('one', 'two'))
        asked = nt.Entry(body=nt.ToolCall(call_id='open', arguments=nt.ShellArgs(command='x'), unanswered=True), role='assistant')
        for grouped in (False, True):
            reply = [said('looking'), first[0], second[0], asked]
            if grouped:  # Claude stores a result between two calls of one reply
                reply = [replace(entry, group_id='g') for entry in reply]
                reply.insert(2, first[1])
            else:
                reply.append(first[1])
            with self.subTest(grouped=grouped):
                written = Written([prompt('go'), *reply, second[1], said('end')])
                self.assertEqual(written.kinds(), [USER, PLANNER, TOOL, TOOL, PLANNER])
                self.assertEqual(written.call_ids(), ['one', 'two', 'open'])
                self.assertEqual([step.get('metadata').get('tool_call').get('id') for step in written.of(TOOL)], ['one', 'two'])
                self.assertEqual(written.results(), [fmt.StepText(DONE, ran('one')), fmt.StepText(DONE, ran('two'))])

    def test_a_result_answers_its_own_call(self):
        """Call IDs come back in later turns, and a call that took another's result would report what never happened."""
        def call(args, **facts):
            return nt.Entry(body=nt.ToolCall(call_id='x', arguments=args, unanswered=facts.pop('unanswered', False)),
                            role='assistant', **facts)

        def result(words):
            return nt.Entry(body=nt.ToolResult(call_id='x', detail=nt.ShellDetail(state='completed'), content=text(words)),
                            role='harness')
        read, shell = nt.ReadFileArgs(path='/f'), nt.ShellArgs(command='ls')
        rows = (
            ('marked unanswered', [[call(shell, unanswered=True)], [call(shell), result('b')]], [None, 'b']),
            ('marked, and the newest', [[call(shell)], [call(shell, unanswered=True), result('a')]], ['a', None]),
            ('another tool', [[call(read)], [call(shell), result('b')]], [None, 'b']),
            ('not marked', [[call(shell)], [call(shell), result('b')]], [None, 'b']),
            ('one reply', [[call(shell), call(shell), result('a'), result('b')]], ['a', 'b']),
            ('two replies', [[call(shell), result('a'), call(shell), result('b')]], ['a', 'b']),
            ('a late result', [[call(shell)], [prompt('and?'), result('a')]], ['a']),
        )
        for name, turns, answers in rows:
            with self.subTest(name):
                written = Written(*turns)
                found = {step.get('metadata').get('tool_call').get('id'): step.get('generic').get('result').get('result')
                         for step in written.of(TOOL)}
                self.assertEqual([found.get(each) for each in written.call_ids()],
                                 [each and ran(each) for each in answers])
                self.assertEqual(written.lost, (MOVED,) if name in ('marked, and the newest', 'a late result') else ())
        self.assertIn('a tool result whose call is not in the transcript', Written([call(read), result('b')]).lost)

    def test_a_turn_that_was_cut_short_stays_so(self):
        """Read back as finished, an interrupted turn looks like an answer. The partial text must not pay for the mark:
        Antigravity sends its model nothing of a reply that is itself cancelled."""
        def turn(state, reason, *entries):
            return nt.Turn(entries=(prompt('go'), *entries), source_harness='claude', end_state=state, end_reason=reason)
        killed = pair(nt.McpCallArgs(server='s', tool='t'), interruption=nt.Interruption(kind='cancelled', by='user'))
        for name, entries, state, marks in (
                ('finished', [said('partial')], 'finished', []),
                ('interrupted', [said('partial')], 'interrupted', [(CANCELED, 'user stopped')]),
                ('interrupted before a reply', [], 'interrupted', [(CANCELED, 'user stopped')]),
                ('interrupted in a call', killed, 'interrupted', []),
                ('failed', [said('partial')], 'error', [(ERROR, 'user stopped')])):
            with self.subTest(name):
                written = Written(turn(state, 'user stopped', *entries))
                replies = written.of(PLANNER)
                marked = [step for step in replies if step.get('status') != DONE]
                self.assertEqual([(step.get('status'), step.get('error').get('short_error')) for step in marked], marks)
                self.assertFalse(any(step.get('planner_response').get('response') for step in marked))
                if entries and entries is not killed:
                    self.assertEqual((replies[0].get('status'), replies[0].get('planner_response').get('response')),
                                     (DONE, 'partial'))

    def test_text_json_can_hold_but_protobuf_cannot(self):
        """A transcript cut inside an emoji holds half a surrogate pair, which would stop the whole conversion."""
        written = Written([prompt('cut \ud83d'), *pair(nt.OtherToolArgs(name='x', arguments={'\udc00': ['😀']}),
                                                      nt.OtherToolDetail(outcome='ok'), text('ok'))])
        self.assertEqual(written.prompts()[0][0], 'cut �')
        self.assertEqual(written.calls(), [('x', {'�': ['\U0001f600']})])


class BoundaryTests(unittest.TestCase):
    """What the store is told about a written conversation, which it never reads back."""

    def setUp(self):
        isolate(self)

    def test_where_the_written_part_ends(self):
        """Its trajectory ID is not the conversation's. Told the wrong one, the next sync would take the whole conversation
        for a rewind."""
        for turns, last in (([], -1), ([[prompt('go'), said('ok')], [prompt('more')]], 2)):
            with self.subTest(last=last):
                written = Written(*turns)
                boundary, trajectory = written.session.written, written.meta.trajectory_id
                self.assertNotEqual(trajectory, written.id)
                rows = [f'{trajectory}:step-{index}' for index in range(last + 1)]
                self.assertEqual([link.native_row for link in boundary.rows], rows)
                self.assertEqual(boundary.through, rows[-1] if rows else None)
                self.assertEqual(json.loads(json.dumps(boundary.state)), {
                    'version': 1, 'trajectory_id': trajectory, 'last_step_idx': last,
                    'ranges': [[trajectory, last]] if rows else []})

    def test_each_step_is_linked_to_every_entry_in_it(self):
        """A rewind into the written part drops the entries of the steps it cuts, so a wrong or missing link loses another
        entry or brings one back."""
        patch_call = pair(nt.PatchFilesArgs(operations=(nt.PatchDelete(path='a'), nt.PatchDelete(path='b'))),
                          nt.PatchFilesDetail(outcome='applied'), call_id='patch')
        spawn = pair(nt.SpawnAgentArgs(prompt='look'), nt.SpawnAgentDetail(outcome='completed', agents=(
            nt.SpawnedAgent(agent_id='a1'),)), text('found it'), call_id='spawn', group_id='both')
        late = pair(nt.ShellArgs(command='ls'), nt.ShellDetail(state='completed'), call_id='late', group_id='both')
        screen_only = nt.Entry(body=nt.UserCommand(name='/model', args='opus', model_saw=False), role='user')
        first = nt.Turn(id='first', source_harness='claude', entries=(
            replace(prompt('dropped'), abandoned=True), screen_only, prompt('go'),
            nt.Entry(body=nt.Thinking(text='hm'), role='assistant'), said('looking'), *patch_call, *spawn, late[0]))
        second = nt.Turn(id='second', source_harness='claude', end_state='interrupted', entries=(late[1], prompt('wait'), said('yes')))
        written = Written(first, second)
        self.assertEqual(written.links(), [
            (USER, [(0, 2, None)]),
            (PLANNER, [(0, 3, None), (0, 4, None), (0, 5, None)]),
            (TOOL, [(0, 6, None)]), (TOOL, [(0, 6, None)]),  # two commands for one patch
            (PLANNER, [(0, 7, None), (0, 9, None)]),
            (TOOL, [(0, 8, None)]), (TOOL, [(1, 0, None)]),  # the second result came a turn later
            (SYSTEM, [(0, 8, None)]),  # the subagent's answer
            (USER, [(1, 1, None)]), (PLANNER, [(1, 2, None)]),
            (PLANNER, [(1, None, None)])])  # the mark of an interrupted turn is no entry's
        self.assertEqual({link.turn_id for link in written.session.written.rows if link.turn_index == 1}, {'second'})

    def test_a_command_and_its_prompt_share_a_step(self):
        """Linked to the command alone, the prompt would be taken for one the new conversation doesn't hold."""
        command = nt.Entry(body=nt.UserCommand(name='review', args='main', expansion='Review it.'), role='user', ref='s')
        for expansion in ('Review it.', 'Changed.'):  # put back as it was, then written anew
            item = {'item': {'slash_command': {'info': {'name': 'review', 'model_facing_text': expansion, 'type': 2}}}}
            stored = proto.CortexStep.build(type=USER, status=DONE, metadata={'source': 4}, user_input={
                'user_response': '/review main', 'items': [item, {'text': 'main'}]})
            with self.subTest(expansion=expansion):
                written = Written([replace(command, native=payload(stored, 'agy-step-v1')), prompt('main', ref='s')], harness='agy')
                self.assertEqual(written.links(), [(USER, [(0, 0, None), (0, 1, None)])])

    def test_what_a_compaction_kept_is_linked_through_it(self):
        """What was kept can be the very entry of an earlier turn, keeps its order, and drops rewound entries."""
        asked, rewound = prompt('build it'), replace(prompt('never mind'), abandoned=True)
        body = nt.Compaction(summary='Built.', kept=(rewound, said('kept reply'), asked))
        written = Written([asked, nt.Entry(body=body, role='harness')], [asked])
        self.assertEqual(written.links(), [
            (USER, [(0, 0, None)]), (CHECKPOINT, [(0, 1, None)]), (PLANNER, [(0, 1, 1)]),
            (USER, [(0, 1, 2)]), (USER, [(1, 0, None)])])
        self.assertEqual(written.of(CHECKPOINT)[0].get('checkpoint').get('user_requests'), ())


class EntryTests(unittest.TestCase):
    def setUp(self):
        isolate(self)

    def test_who_a_prompt_is_from(self):
        """An mv2 message marked as typed would count as the person's; a copied wake-up ping would tell the agent to look
        for a message that isn't there."""
        reply = nt.Entry(body=nt.Prompt(source='person', reply_to='q', question='Which?', answer='Blue'), role='user')
        shell = nt.Entry(body=nt.UserShell(command='make', output='broken', exit_code=2), role='user')
        written = Written([prompt('typed'), prompt('Message from lead:\nhi', 'mv2'), reply, shell])
        self.assertEqual(written.prompts(), [
            ('typed', 4), ('Message from lead:\nhi', 6), (fmt.question_reply_prompt('Which?', 'Blue'), 4),
            (fmt.shell_prompt('make', 'broken', 2), 4)])
        self.assertFalse(any(storage.WAKE_PING.encode() in step.to_bytes() for step in written.steps))

    def test_commands_that_became_prompts(self):
        """A settings command shown to the model is noise it never had; an expansion left out is an instruction lost."""
        written = Written([
            nt.Entry(body=nt.UserCommand(name='/model', args='opus', output='set', model_saw=False), role='user'),
            nt.Entry(body=nt.UserCommand(name='/review', args='main', expansion='Review it.', model_saw=True), role='user')])
        step, = written.of(USER)
        command, trailing = step.get('user_input').get('items')
        info = command.get('item').get('slash_command').get('info')
        self.assertEqual((info.get('name'), info.get('model_facing_text'), trailing.get('text')), ('review', 'Review it.', 'main'))

    def test_only_a_goal_still_running_is_armed(self):
        """Antigravity works on any `/goal` command it finds open, so a finished one would set an agent off for hours."""
        def goal(args='ship it', expansion=None):
            return nt.Entry(body=nt.UserCommand(name='goal', args=args, expansion=expansion, model_saw=True), role='user', at=AT)

        def note(event):
            return nt.Entry(body=nt.HarnessNote(content=text('Goal met: no, not yet'), topic='goal', event=event), role='harness')

        def update(status):
            return pair(nt.UpdateGoalArgs(status=status), nt.UpdateGoalDetail(outcome='ok'))

        cases = (
            ('running', [goal()], True),
            ('set, checked and continued', [goal(), note('goal_set'), note('goal_not_met'), note('goal_continue')], True),
            ('marker', [goal(), said(f'Done. {fmt.GOAL_COMPLETE}')], False),
            ('cancelled', [goal(), said(fmt.GOAL_CANCELLED)], False),
            ('completed by the model', [goal(), *update('complete')], False),
            ('paused by the model', [goal(), *update('paused')], False),
            ('met', [goal(), note('goal_met')], False),
            ('paused', [goal(), note('goal_paused')], False),
            ('cleared', [goal(), note('goal_cleared')], False),
            ('paused, then gone on', [goal(), *update('paused'), prompt('here'), note('goal_not_met')], True),
            ('met, then checked again', [goal(), note('goal_met'), note('goal_not_met')], False),
            ('paused, then another set', [goal(), note('goal_paused'), note('goal_set'), note('goal_continue')], False),
            ('cleared by command', [goal(), goal('clear', 'Goal cleared')], False),
            ('cleared, then set', [goal('old one'), goal('clear'), goal()], True),
            ('replaced', [goal('old one'), goal()], True),
            ('running in compaction kept', [nt.Entry(body=nt.Compaction(kept=(goal(),)), role='harness')], True),
            ('paused in compaction kept',
             [nt.Entry(body=nt.Compaction(kept=(goal(), note('goal_paused'))), role='harness')], False),
            ('paused by kept note after pre-compaction goal',
             [goal(), nt.Entry(body=nt.Compaction(kept=(note('goal_paused'),)), role='harness')], False),
        )
        for name, entries, armed in cases:
            with self.subTest(name):
                written = Written([*entries, said('more')])
                commands = [(step.get('user_input').get('user_response'), item.get('item').get('slash_command').get('info'))
                            for step in written.of(USER) for item in step.get('user_input').get('items') if item.get('item')]
                self.assertEqual([(words, info.get('model_facing_text'), info.get('type')) for words, info in commands],
                                 [('/goal ship it', fmt.GOAL_EXPANSION, 1)] if armed else [])
                self.assertIn(('/goal ship it', 4), written.prompts())
                self.assertNotIn(('/goal clear', 4), written.prompts())

    def test_what_a_compaction_kept_is_no_news_of_a_goal(self):
        """A compaction carries old messages along. Taken for new ones, a finished `/goal` would set an agent off again, and an
        old `goal met` would end the goal it works on."""
        def goal(ref, args='ship it'):
            return nt.Entry(body=nt.UserCommand(name='goal', args=args, model_saw=True), role='user', ref=ref)

        def note(ref, event):
            return nt.Entry(body=nt.HarnessNote(content=text(event), topic='goal', event=event), role='harness', ref=ref)
        done = nt.Entry(body=nt.Text(parts=text(fmt.GOAL_COMPLETE)), role='assistant', ref='done')
        first, met, second = goal('g1'), note('n1', 'goal_met'), goal('g2', 'tidy up')
        paused, on = note('n2', 'goal_paused'), note('n3', 'goal_continue')
        cancelled = tuple(replace(each, ref=ref) for each, ref in zip(
            pair(nt.UpdateGoalArgs(status='complete'), nt.UpdateGoalDetail(outcome='ok')), ('u1', 'u2')))
        # What came before, what was kept, what came after, and which of the goals are armed, in their order.
        cases = (
            ('met', (first, met), (first,), (), (0, 0)),
            ('ended by a reply', (first, done), (first,), (), (0, 0)),
            ('ended by a call', (first, *cancelled), (first,), (), (0, 0)),
            ('paused', (first, paused), (first,), (), (0, 0)),
            ('paused, then gone on', (first, paused), (first,), (on,), (0, 1)),
            ('running', (first,), (first,), (), (0, 1)),
            ('running, then met', (first,), (first,), (met,), (0, 0)),
            ('an old one, while another runs', (first, met, second), (first,), (), (0, 1, 0)),
            ('an old one with its end, and the one that runs', (first, met, second), (first, met, second), (), (0, 0, 0, 1)),
            ('an old one and its reply', (first, done, second), (first, done, second), (), (0, 0, 0, 1)),
            ('an old one and its call', (first, *cancelled, second), (first, *cancelled, second), (), (0, 0, 0, 1)),
            ('typed again', (first, met, goal('g3')), (goal('g3'),), (), (0, 0, 1)),
            ('first seen here', (), (first,), (), (1,)),
            ('first seen here, with its end', (), (first, met), (), (0,)),
            ('another one first seen here', (first, met), (second,), (), (0, 1)),
        )

        def copied(entries, how):  # the entry itself, as Claude keeps it, or a copy from another row or from none
            return entries if how == 'itself' else tuple(
                replace(each, ref=None if how == 'no row' else f'new-{each.ref}') for each in entries)
        for (name, before, kept, after, armed), how, stored in product(cases, ('itself', 'other row', 'no row'), (False, True)):
            with self.subTest(name, how=how, stored=stored):
                if how == 'no row':
                    before = copied(before, how)
                compaction = nt.Entry(body=nt.Compaction(trigger='plugin', kept=copied(kept, how)), role='harness')
                turn = nt.Turn(entries=(*before, compaction, *after), source_harness='claude')
                if stored:
                    turn, = transcript_from_data(transcript_to_data(nt.NormalizedTranscript(turns=(turn,)))).turns
                written = Written(turn)
                self.assertEqual(self.armed(written), armed)

        def keeping(*kept):
            return nt.Entry(body=nt.Compaction(trigger='plugin', kept=kept), role='harness')
        again = goal('g3')
        for name, entries, armed in (
                ('kept twice', (first, keeping(replace(first, ref='a')), keeping(replace(first, ref='b'))), (0, 0, 1)),
                ('in a compaction that was kept', (first, met, keeping(keeping(first))), (0, 0)),
                ('its row says which of two it is', (first, met, again, keeping(first)), (0, 1, 0)),
                ('the same row in other words', (first, met, keeping(goal('g1', 'ship'))), (0, 0))):
            with self.subTest(name):
                self.assertEqual(self.armed(Written(entries)), armed)

    def test_a_new_end_of_a_goal_is_told_from_an_old_one(self):
        """The ends of two goals read alike. Taken for the old one, a new end would let an agent go on with a finished goal. Taken
        for a new one, the old end would stop the goal that runs. A later time alone can't tell them apart: Claude gives what a
        compaction kept the time of the compaction."""
        def entry(body, ref, second, role='harness'):
            return nt.Entry(body=body, role=role, ref=ref, at=None if second is None else f'2026-12-14T12:00:{second:02d}Z')

        def goal(args, ref, second):
            return entry(nt.UserCommand(name='goal', args=args, model_saw=True), ref, second, 'user')
        first, second = goal('ship it', 'g1', 0), goal('tidy up', 'g2', 2)
        for kind, body in (('note', nt.HarnessNote(topic='goal', event='goal_met', content=text('Goal complete'))),
                           ('pause', nt.HarnessNote(topic='goal', event='goal_paused', content=text('Goal paused'))),
                           ('reply', nt.Text(parts=text(fmt.GOAL_COMPLETE))),
                           ('clear', nt.UserCommand(name='/goal', args='clear', model_saw=True)),
                           ('typed pause', nt.UserCommand(name='goal', args=' Pause ', model_saw=True))):
            def end(ref, at):
                return entry(body, ref, at, {'user_command': 'user', 'text': 'assistant'}.get(body.entry_kind, 'harness'))
            again = replace(second, ref='g2b', at='2026-12-14T12:00:09Z')
            for name, kept, armed in (
                    ('the old end itself', (end('e1', 1),), (0, 1)),
                    ('its row, with the time of the compaction', (end('e1', 9),), (0, 1)),
                    ('its time, in another row', (end('e2', 1),), (0, 1)),
                    ('a new end', (end('e2', 3),), (0, 0)),
                    ('an end without a time', (end('e2', None),), (0, 0)),
                    ('an end before the goal that runs', (end('e2', 9), said('on it'), again), (0, 0, 1)),
                    ('a new end, kept by a compaction that was kept', (
                        nt.Entry(body=nt.Compaction(kept=(end('e2', 9),)), role='harness'),), (0, 0)),
                    ('the same without rows and times', (end(None, None), goal('tidy up', None, None)), (0, 0, 1)),
                    ('the same, kept by a compaction that was kept', (
                        nt.Entry(body=nt.Compaction(kept=(end('e2', 9),)), role='harness'), again), (0, 0, 1)),
                    ('an end after it', (again, end('e2', 9)), (0, 0, 0)),
                    ('both ends', (end('e2', 9), again, end('e3', 9)), (0, 0, 0))):
                for stored in (False, True):
                    with self.subTest(kind, name=name, stored=stored):
                        turn = nt.Turn(source_harness='claude', entries=(
                            first, end('e1', 1), second, nt.Entry(body=nt.Compaction(trigger='plugin', kept=kept), role='harness')))
                        if stored:
                            turn, = transcript_from_data(transcript_to_data(nt.NormalizedTranscript(turns=(turn,)))).turns
                        self.assertEqual(self.armed(Written(turn)), armed)

        # Antigravity has no command that ends a goal, so there `/goal clear` is a goal with that text.
        clear = entry(nt.UserCommand(name='goal', args='clear', model_saw=True), 'g1', 0, 'user')
        self.assertEqual([self.armed(Written([clear], harness=harness)) for harness in ('agy', 'claude')], [(1,), ()])

    def test_goals_come_out_of_a_compaction_as_they_went_in(self):
        """Copies of what was said about a goal look like news about it. Read one by one, they switched off goals that ran and
        started ones that were over, in orders nobody had thought of. So this compares with histories whose end is known."""
        def entry(kind, ref, at):
            if kind in ('one', 'two', 'clear', 'pause'):
                body, role = nt.UserCommand(name='goal', args=kind, model_saw=True), 'user'
            elif kind == 'reply':
                body, role = nt.Text(parts=text(fmt.GOAL_COMPLETE)), 'assistant'
            else:
                body, role = nt.HarnessNote(topic='goal', event=f'goal_{kind}', content=text(kind)), 'harness'
            return nt.Entry(body=body, role=role, ref=ref, at=f'2026-12-14T12:{at // 60:02d}:{at % 60:02d}Z')

        def running(kinds):
            goal, paused = None, False
            for kind in kinds:
                if kind in ('one', 'two'):
                    goal, paused = kind, False
                elif kind in ('clear', 'met', 'cleared', 'reply') or kind == 'set' and paused:
                    goal = None
                elif kind in ('pause', 'paused'):
                    paused = True
                elif kind in ('continue', 'not_met'):
                    paused = False
            return None if paused else goal

        def flat(entries):
            return [each for entry in entries for each in (entry, *flat(getattr(entry.body, 'kept', ())))]

        def armed(entries):
            goals = norm_write._goal_commands([nt.Turn(entries=tuple(entries), source_harness='claude')])
            found = [each for each in flat(entries) if id(each) in goals]
            for goal in found:  # the model sees only the newest copy, unless other goals had the same words
                same, typed = ([each for each in group if getattr(each.body, 'args', None) == goal.body.args]
                               for group in (flat(entries), entries))
                self.assertTrue(goal is same[-1] or len(typed) > 1)
            return {goal.body.args for goal in found}
        # `=` is a copy with its row, `~` one with another row and the compaction's time, and `+` something said only there.
        for said_before, kept, after in (
                ('one clear two paused', 'clear+', 'continue'), ('one clear two paused', 'clear=', 'continue'),
                ('one clear two', 'clear+', ''), ('two paused continue', 'two~ paused~ continue~', ''),
                ('two paused continue paused', 'paused~ continue~', ''), ('two paused', 'two~ paused~', 'continue'),
                ('one set paused', 'one~ set~ paused~', 'continue'), ('one set two paused', 'two~ paused~ set+', 'continue'),
                ('cleared', 'two+ cleared+', ''), ('one reply pause one', 'one= reply= pause~ one~', ''),
                ('one paused', 'reply+', 'continue'), ('one paused continue', 'paused~ continue=', ''),
                ('one set paused', 'set+', 'continue'), ('one set continue paused', 'continue~ set+ not_met+', ''),
                ('one continue set paused', 'continue~ set+', 'continue')):
            with self.subTest(before=said_before, kept=kept, after=after):
                before, after = said_before.split(), after.split()
                items = [(each[:-1], each[-1]) for each in kept.split()]
                entries = [
                    *(entry(kind, f'r{number}', number) for number, kind in enumerate(before)),
                    nt.Entry(body=nt.Compaction(kept=tuple(entry(
                        kind, f'r{before.index(kind)}' if how == '=' else f'k{number}', before.index(kind) if how == '=' else 60)
                        for number, (kind, how) in enumerate(items))), role='harness'),
                    *(entry(kind, f's{number}', 70 + number) for number, kind in enumerate(after))]
                goal = running([*before, *(kind for kind, how in items if how == '+'), *after])
                self.assertEqual(armed(entries), {goal} if goal else set())

        def compaction(*kept):
            return nt.Entry(body=nt.Compaction(kept=kept), role='harness')

        # Neither a row that is new in this compaction nor what an inner one kept tells the age of the entries before it.
        said_before = [entry(kind, kind, number) for number, kind in enumerate(('one', 'clear', 'paused', 'continue', 'two'))]
        clear, pause = entry('clear', 'k0', 60), entry('paused', 'k0', 60)
        goal, going, again = entry('two', 'k1', 60), entry('continue', 'k2', 60), entry('continue', 'k2', 60)
        known_row, known_goal = entry('continue', 'continue', 3), entry('two', 'two', 4)
        for name, kept, runs in (
                ('a new row twice', (clear, going, again), False), ('again in an inner one', (clear, going, compaction(again)), False),
                ('a known row in an inner one', (clear, compaction(known_row)), False),
                ('the goal in an inner one', (clear, compaction(known_goal)), False),
                ('an older start of it in an inner one', (pause, compaction(goal, going)), False),
                ('a known row after it', (clear, known_row), True), ('the goal after an inner one', (compaction(clear), goal), True),
                ('rewound', (replace(clear, abandoned=True),), True)):
            with self.subTest(name):
                self.assertEqual(armed([*said_before, compaction(*kept)]), {'two'} if runs else set())
        # A goal goes on from its newest copy, also where a new pause was read before that copy.
        self.assertEqual(armed([*said_before, compaction(pause, compaction(goal)), entry('continue', 'later', 90)]), {'two'})

        ends = ('clear', 'pause', 'met', 'paused', 'cleared', 'continue', 'not_met', 'set', 'reply')
        every = ('one', 'two', 'one', *ends)
        def copies(kinds, first, part):
            how = choose.randrange(3)
            return [entry(kinds[at], (f'r{at}', f'k{part}-{at}', None)[how], 60 * part + 59)
                    for at in range(first, len(kinds)) if choose.random() > 0.08]

        choose = random.Random(7)
        seen = Counter()
        for number in range(4_000):
            kinds, entries, whole = [], [], True
            for part in range(choose.randrange(1, 4)):
                for _ in range(choose.randrange(5)):
                    entries.append(entry(choice := choose.choice(every), f'r{len(kinds)}', 60 * part + len(kinds)))
                    kinds.append(choice)
                if not kinds or choose.random() < 0.25:
                    continue
                goals = [at for at, kind in enumerate(kinds) if kind in ('one', 'two')]
                first = goals[-1] if goals and choose.random() < 0.6 else choose.randrange(len(kinds))
                whole = whole and not (goals and first > goals[-1])
                kept = copies(kinds, first, part)
                whole = whole and len(kept) == len(kinds) - first
                for unseen in range(choose.choice((0, 0, 0, 1, 2, 3))):  # said only there. A goal in old words would pass for a copy
                    whole = False
                    if unseen and choose.random() < 0.5:
                        kept.append(compaction(*copies(kinds, choose.randrange(len(kinds)), part)))
                    else:
                        kept.append(entry(kind := choose.choice(ends), f'r{len(kinds)}', 60 * part + 59))
                        kinds.append(kind)
                entries.append(compaction(*kept))
            found, goal = armed(entries), running(kinds)
            self.assertLessEqual(found, {goal}, (number, kinds))
            if goal and whole:
                self.assertEqual(found, {goal}, (number, kinds))
            seen[goal is not None, whole] += 1
        self.assertTrue(len(seen) == 4 and min(seen.values()) > 100, seen)

    def test_a_long_compaction_is_searched_once_for_goals(self):
        """Each copy once searched all that was kept after it, so a long conversation took minutes though the result was right."""
        def note(ref):
            return nt.Entry(body=nt.HarnessNote(topic='goal', event='goal_continue', content=text('on')), role='harness', ref=ref)
        goal = nt.Entry(body=nt.UserCommand(name='goal', args='one', model_saw=True), role='user', ref='goal')
        kept = tuple(note(f'k{number}') for number in range(300))
        turn = nt.Turn(entries=(goal, note('n'), nt.Entry(body=nt.Compaction(kept=kept), role='harness')), source_harness='claude')
        with patch.object(norm_write, '_goal_news', side_effect=norm_write._goal_news) as looked:
            self.assertEqual(norm_write._goal_commands([turn]), {id(goal)})
        self.assertLess(looked.call_count, 10 * len(kept))

    def armed(self, written):
        """For each prompt in order, 1 if it is a command and 0 if it is plain text."""
        return tuple(int(any(item.get('item') for item in step.get('user_input').get('items'))) for step in written.of(USER))

    def test_notices_read_back_as_what_they_were(self):
        """Antigravity tells its system messages apart by sender, event type and title alone."""
        entries = (
            nt.HarnessNote(content=text('file changed'), topic='file'),
            nt.TaskNotice(task_id='b1', status='completed', content=text('built'), output_path='/log'),
            nt.TaskNotice(task_id='b1', status='stopped'),
            nt.AgentMessage(sender='scout', content=text('found it'), priority='high'),
            nt.ScheduledPrompt(prompt='check CI', schedule_id='job', kind='cron', iteration=3, fired_at=AT),
        )
        written = Written([nt.Entry(body=body, role='harness', at=AT) for body in entries])
        notes = []
        for step in written.of(SYSTEM):
            stored = step.get('system_message')
            title = stored.get('render_info').get('title', '') if stored.get('render_info') else ''
            notes.append(fmt.parse_system_message(stored.get('message'), stored.get('event_type', ''), title))
        self.assertEqual([note.kind for note in notes],
                         ['note', 'task_notice', 'task_notice', 'agent_message', 'scheduled_prompt'])
        self.assertEqual(notes[1].notice, fmt.TaskNotice('b1', 'completed', 'built', '/log'))
        self.assertEqual(notes[2].notice.status, 'cancelled')
        self.assertEqual((notes[3].envelope.sender, notes[3].text), ('scout', 'found it'))
        self.assertEqual((notes[4].schedule, notes[4].iteration, notes[4].text), ('cron', 3, 'check CI'))

    def test_prompt_sources_round_trip_without_conflating_harness_and_mv2(self):
        """A harness-injected prompt must write as USER_IMPLICIT so reading it back yields 'harness', not 'mv2'."""
        entries = [
            nt.Entry(body=nt.Prompt(parts=text('from person'), source='person'), role='user', at=AT),
            said('ok 1'),
            nt.Entry(body=nt.Prompt(parts=text('from harness'), source='harness'), role='user', at=AT),
            said('ok 2'),
            nt.Entry(body=nt.Prompt(parts=text('from mv2'), source='mv2'), role='user', at=AT),
            said('ok 3'),
        ]
        written = Written(entries)
        self.assertEqual(written.prompts(), [('from person', 4), ('from harness', 3), ('from mv2', 6)])
        back = norm_read.read_normalized_bytes(
            written.files[f'conversations/{written.id}.db'], native_id=written.id).transcript
        sources = [entry.body.source for turn in back.turns for entry in turn.entries if isinstance(entry.body, nt.Prompt)]
        self.assertEqual(sources, ['person', 'harness', 'mv2'])
        self.assertEqual([turn.source for turn in back.turns], ['person', 'harness', 'mv2'])

    def test_a_compaction_keeps_its_place(self):
        """The model sees only what follows the newest checkpoint, so a misplaced one hides or repeats history."""
        compact = nt.Compaction(trigger='person', summary='We built it.', kept=(prompt('build it'), said('kept reply')))
        lost = nt.Compaction(opaque=nt.OpaquePayload(format='codex-compaction', data=b'sealed', harness='codex'))
        written = Written([prompt('build it'), said('built'), nt.Entry(body=compact), prompt('next'), nt.Entry(body=lost)])
        self.assertEqual(written.kinds(), [USER, PLANNER, CHECKPOINT, USER, PLANNER, USER, CHECKPOINT])
        first, second = (step.get('checkpoint') for step in written.of(CHECKPOINT))
        self.assertEqual((first.get('session_summary'), first.get('user_requests')), ('We built it.', ()))
        self.assertEqual((first.get('included_step_index_start'), first.get('included_step_index_end')), (None, 2))
        self.assertEqual((second.get('included_step_index_start'), second.get('included_step_index_end')), (2, 6))
        self.assertIn('unavailable', second.get('session_summary'))
        self.assertTrue(first.get('render_latest_checkpoint') and second.get('render_latest_checkpoint'))
        self.assertIn('a compaction summary that could not be read', written.lost)

    def test_a_result_stays_with_its_call(self):
        """Antigravity's serializer pairs a call only with results right behind it. With a note in between, as a writer that
        kept the exact order would leave it, the model sees neither the call nor the result."""
        def note(words):
            return nt.Entry(body=nt.HarnessNote(topic='context', content=text(words)), role='harness', at=AT)
        call, result = pair(nt.ShellArgs(command='ls'), nt.ShellDetail(state='completed'))
        entries = (prompt('go'), call, note('meanwhile'), result, note('later'))
        steps = [(USER, 0), (PLANNER, 1), (TOOL, 3), (SYSTEM, 2), (SYSTEM, 4)]
        turn, kept = Written(entries), Written([nt.Entry(body=nt.Compaction(kept=entries), role='harness')])
        self.assertEqual(turn.links(), [(kind, [(0, at, None)]) for kind, at in steps])
        self.assertEqual(kept.links(), [(CHECKPOINT, [(0, 0, None)]), *((kind, [(0, 0, at)]) for kind, at in steps)])
        self.assertEqual((turn.lost, kept.lost), ((MOVED,), (MOVED,)))
        self.assertEqual(Written((prompt('go'), call, result, note('later'))).lost, ())
        asked, other = replace(call, group_id='first'), said('and?', group_id='second')
        for entries in ((prompt('go'), asked, other, result), (prompt('go'), call, other, result)):  # another reply
            between = Written([nt.Entry(body=nt.Compaction(kept=entries), role='harness')])
            self.assertEqual([places[0][2] for _, places in between.links()], [None, 0, 1, 3, 2])
            self.assertEqual(between.lost, (MOVED,))
        self.assertEqual(Written((asked, replace(other, group_id='first'), result, said('done'))).lost, ())
        self.assertEqual(Written((prompt('go'), call), (prompt('next'), result, note('later'))).lost, (MOVED,))

    def test_parallel_results_take_the_order_of_their_calls(self):
        """Antigravity's serializer goes through the calls once. With the results in the order they came in, the model would
        not see the calls that finished late, nor their results."""
        (first, one), (second, two), (third, three) = (
            pair(nt.ShellArgs(command=name), nt.ShellDetail(state='completed'), call_id=name) for name in ('a', 'b', 'c'))
        swapped = 'the order of parallel tool results, which is now that of their calls'
        for entries, order, lost in (((first, second, third, one, two, three), (3, 4, 5), ()),
                                     ((first, second, third, two, three, one), (5, 3, 4), (swapped,))):
            kept = Written([nt.Entry(body=nt.Compaction(kept=entries), role='harness')])
            for written, at in ((Written(entries), 1), (kept, 2)):
                with self.subTest(order=order, kept=written is kept):
                    self.assertEqual([places[0][at] for kind, places in written.links() if kind == TOOL], list(order))
                    self.assertEqual((written.call_ids(), written.lost), (['a', 'b', 'c'], lost))

    def test_plugin_and_summarize_from_here_compactions_preserve_order_without_false_loss(self):
        """Compactions without a summary of their own emit kept entries in order with no lost note or placeholder."""
        plugin_compaction = nt.Compaction(
            trigger='plugin', summary=None,
            kept=(prompt('kept question'), said('kept answer'), prompt('second question')),
        )
        written_plugin = Written([prompt('old'), said('old reply'), nt.Entry(body=plugin_compaction, role='harness')])
        self.assertEqual(written_plugin.lost, ())
        self.assertEqual(written_plugin.kinds(), [USER, PLANNER, CHECKPOINT, USER, PLANNER, USER])
        cp_plugin = written_plugin.of(CHECKPOINT)[0].get('checkpoint')
        self.assertIsNone(cp_plugin.get('session_summary'))
        self.assertEqual(cp_plugin.get('user_requests'), ())
        self.assertEqual(
            [step.get('user_input').get('user_response') for step in written_plugin.of(USER)[1:]],
            ['kept question', 'second question'],
        )

        summary_note = nt.Entry(body=nt.HarnessNote(content=text('Summary of later turns.'), topic='summary'),
                                role='harness')
        from_here = nt.Compaction(
            trigger='person', summary=None,
            kept=(prompt('kept prompt'), said('kept reply'), summary_note),
        )
        written_from_here = Written([prompt('earlier'), nt.Entry(body=from_here, role='harness')])
        self.assertEqual(written_from_here.lost, ())
        self.assertEqual(written_from_here.kinds(), [USER, CHECKPOINT, USER, PLANNER, SYSTEM])
        cp_from_here = written_from_here.of(CHECKPOINT)[0].get('checkpoint')
        self.assertIsNone(cp_from_here.get('session_summary'))
        self.assertEqual(cp_from_here.get('user_requests'), ())
        self.assertEqual(written_from_here.of(SYSTEM)[0].get('system_message').get('message'),
                         'Summary of later turns.')

        # Empty compaction with neither summary nor kept still records the loss and unavailable summary.
        empty = nt.Compaction(trigger='harness', summary=None, kept=())
        written_empty = Written([prompt('old'), nt.Entry(body=empty, role='harness')])
        self.assertIn('a compaction summary that could not be read', written_empty.lost)
        self.assertIn('unavailable', written_empty.of(CHECKPOINT)[0].get('checkpoint').get('session_summary'))


class ToolTests(unittest.TestCase):
    def setUp(self):
        isolate(self)

    def check(self, written, calls, results):
        self.assertEqual(written.calls(), calls)
        self.assertEqual([step.result or step.error for step in written.results()], results)

    def test_calls_become_native_ones(self):
        """Each row is a call the resuming model would otherwise see under a name, argument or result it doesn't know."""
        background = fmt.build_background
        question = nt.QuestionItem(question='Colour?', id='c', header='Col', options=(
            nt.QuestionOption(label='Red', description='warm'), nt.QuestionOption(label='Blue')))
        rows = (
            (nt.ShellArgs(command='ls', cwd='/a b'), nt.ShellDetail(state='completed', exit_code=2), text('no'),
             [run("cd '/a b' && ls")], [ran('no', 2)]),
            (nt.ShellArgs(command='serve', background=True), nt.ShellDetail(state='running', task_id='b1'), (),
             [run('serve', 500)], [background(fmt.Background('b1'))]),
            (nt.TaskControlArgs(action='kill', task_id='b1'), nt.TaskControlDetail(outcome='not_running'), (),
             [('manage_task', {'Action': 'kill', 'TaskId': 'b1'})],
             ['Task "b1" is not running (status: DONE); nothing to kill.']),
            (nt.TaskControlArgs(action='poll', task_id='b1'), nt.TaskControlDetail(outcome='ok', state='running'), text('hm'),
             [('manage_task', {'Action': 'status', 'TaskId': 'b1'})], ['Task: b1\nStatus: RUNNING\nLog output:\nhm\n']),
            (nt.ReadFileArgs(path='/f', start_line=3), nt.ReadFileDetail(start_line=3, end_line=4, total_lines=9),
             text('a\nb'), [('read_file', {'Path': '/f', 'StartLine': 3})], ['Showing lines 3-4 of 9\n3: a\n4: b']),
            (nt.ReadFileArgs(path='/f'), nt.ReadFileDetail(outcome='unchanged'), (), [('read_file', {'Path': '/f'})],
             ['The file has not changed since it was last read. Its contents are in the earlier read_file result.']),
            (nt.ShellArgs(command='id', sandbox_mode='require_escalated'), nt.ShellDetail(state='error'), text('refused'),
             [run('id', BypassSandbox=True)], ['refused']),
            (nt.WriteFileArgs(path='/f', content='x'), nt.WriteFileDetail(outcome='updated'), (),
             [('write_file', {'Path': '/f', 'Content': 'x', 'Overwrite': True})], ['Created file.']),
            (nt.EditFileArgs(path='/f', edits=(nt.TextEdit(old_string='a', new_string='b'),)),
             nt.EditFileDetail(outcome='updated'), (),
             [('edit_file', {'Path': '/f', 'Target': 'a', 'Replacement': 'b'})],
             ['Applied 1 edit (1 replacement) in /f (+1/-1 lines).']),
            (nt.EnterWorktreeArgs(name='t'), nt.EnterWorktreeDetail(outcome='entered', created=True, worktree_path='/w',
                                                                   branch='t'), (),
             [run('git worktree add /w -b t')], [SILENT]),
            (nt.ExitWorktreeArgs(action='remove', discard_changes=True),
             nt.ExitWorktreeDetail(outcome='exited', worktree_path='/w', branch='t'), (),
             [run('git worktree remove --force /w && git branch -D t')], [SILENT]),
            (nt.WebSearchArgs(query='q', allowed_domains=('a.com',)), nt.WebSearchDetail(outcome='missing'), (),
             [('search_web', {'query': 'q', 'domain': 'a.com'})], [fmt.SEARCH_LOST]),
            (nt.AskQuestionArgs(questions=(question,)), nt.AskQuestionDetail(
                outcome='answered', answers=(nt.QuestionAnswer(question_id='c', selected=('Red',)),)), (),
             [('ask_question', {'questions': [{'question': 'Colour?', 'options': ['Red — warm', 'Blue'],
                                               'is_multi_select': False}]})], ['A1: Red — warm']),
            (nt.UpdateChecklistArgs(items=(nt.ChecklistItem(title='t', status='completed'),)),
             nt.UpdateChecklistDetail(outcome='ok'), (), [('update_steps', {'steps': [{'title': 't', 'status': 'done'}]})], ['OK']),
            (nt.PlanModeArgs(action='exit', plan='p'), nt.PlanModeDetail(outcome='approved'), text('Go ahead.'),
             [('exit_plan_mode', {'plan': 'p'})], ['Go ahead.']),
            (nt.SendAgentMessageArgs(broadcast='children', message='m'),
             nt.SendAgentMessageDetail(outcome='sent', delivered_to=('a', 'b')), (),
             [('send_message', {'Recipient': '@children', 'Message': 'm'})], ['Message sent to 2 subagents: a, b.']),
            (nt.McpReadResourceArgs(server='s', uri='u:1'), nt.McpReadResourceDetail(outcome='ok'),
             (nt.ResourcePart(uri='u:1', text='T'),), [('read_resource', {'ServerName': 's', 'Uri': 'u:1'})],
             ['[{"uri":"u:1","text":{"text":"T"}}]']),
            (nt.MemoryListArgs(), nt.MemoryListDetail(outcome='ok'), (), [('memory_search', {'query': '*', 'list': True})],
             ['{"results":[]}']),
            (nt.LoadSkillArgs(name='s'), nt.LoadSkillDetail(outcome='loaded', skill_dir='/s'), text('Do it.\n'),
             [('read_file', {'Path': '/s/SKILL.md'})], ['Showing lines 1-1 of 1\n1: Do it.']),
            (nt.CurrentTimeArgs(), nt.CurrentTimeDetail(outcome='ok', time='2026-12-12T10:00:00Z'), (),
             [run(fmt.CURRENT_TIME_COMMAND)], [ran(fmt.build_current_time('2026-12-12 10:00:00 UTC'))]),
            (nt.CurrentTimeArgs(), nt.CurrentTimeDetail(outcome='ok', time='2026-12-12 10:00:00 UTC'), (),
             [run(fmt.CURRENT_TIME_COMMAND)], [ran('2026-12-12 10:00:00 UTC\n')]),
            (nt.StructuredOutputArgs(output={'n': 1}), nt.StructuredOutputDetail(outcome='ok'), (), [('finish', {'n': 1})],
             [fmt.FINISHED]),
        )
        for args, detail, content, calls, results in rows:
            with self.subTest(tool=args.tool_name):
                self.check(Written(pair(args, detail, content)), calls, results)

    def test_calls_with_no_native_match_stay_foreign(self):
        """Written as a native tool, each of these would claim something that did not happen."""
        rows = (
            ('web_fetch', nt.WebFetchArgs(url='u', prompt='p'), nt.WebFetchDetail(outcome='ok'),
             {'url': 'u', 'prompt': 'p'}, 'said'),
            ('claude_read_file', nt.ReadFileArgs(path='/d.pdf', pages='1-2'), nt.ReadFileDetail(),
             {'path': '/d.pdf', 'pages': '1-2'}, 'said'),
            ('enter_worktree', nt.EnterWorktreeArgs(path='/w'), nt.EnterWorktreeDetail(
                outcome='entered', created=False, worktree_path='/w', branch='b'), {'path': '/w'},
             '{"outcome":"entered","created":false,"worktree_path":"/w","branch":"b","content":"said"}'),
            ('exit_worktree', nt.ExitWorktreeArgs(action='keep'), nt.ExitWorktreeDetail(outcome='exited', worktree_path='/w'),
             {'action': 'keep'}, '{"outcome":"exited","worktree_path":"/w","content":"said"}'),
            ('load_skill', nt.LoadSkillArgs(name='s'), nt.LoadSkillDetail(outcome='forked', skill_dir='/s'),
             {'name': 's'}, '{"outcome":"forked","skill_dir":"/s","content":"said"}'),
            ('claude_mcp_list_resources', nt.McpListResourcesArgs(), nt.McpListResourcesDetail(outcome='ok'), {},
             '{"outcome":"ok","resources":[],"content":"said"}'),
            ('claude_run_workflow', nt.RunWorkflowArgs(script='js'), nt.RunWorkflowDetail(outcome='started'),
             {'script': 'js'}, '{"outcome":"started","content":"said"}'),
            ('patch_files', nt.PatchFilesArgs(operations=(nt.PatchUpdate(path='/f', hunks=()),)),
             nt.PatchFilesDetail(outcome='applied'),
             {'operations': [{'op': 'update', 'path': '/f', 'hunks': []}]}, '{"outcome":"applied","content":"said"}'),
            ('patch_files', nt.PatchFilesArgs(operations=(nt.PatchUpdate(path='/f', hunks=(nt.PatchHunk(lines=(' same',)),)),)),
             nt.PatchFilesDetail(outcome='applied'),
             {'operations': [{'op': 'update', 'path': '/f', 'hunks': [{'lines': [' same']}]}]},
             '{"outcome":"applied","content":"said"}'),
            ('run_script', nt.RunScriptArgs(source='js'), nt.RunScriptDetail(outcome='completed'),
             {'source': 'js'}, '{"outcome":"completed","actions":[],"content":"said"}'),
            ('claude_read_file', nt.OtherToolArgs(name='read_file', arguments={'a': 1}), nt.OtherToolDetail(outcome='ok'),
             {'a': 1}, 'said'),
        )
        for name, args, detail, given, result_text in rows:
            with self.subTest(name=name, tool=args.tool_name):
                self.check(Written(pair(args, detail, text('said'))), [(name, given)], [result_text])

    def test_foreign_results_keep_detail_alongside_content_and_prefix_mcp_names(self):
        """Foreign results preserve detail fields alongside content and never collide with mcp_<server>_<tool>."""
        redirect = nt.WebFetchDetail(outcome='redirect', status_code=301, resolved_url='https://b')
        written = Written(pair(nt.WebFetchArgs(url='https://a', prompt='read'), redirect, text('moved')))
        parsed = json.loads(written.results()[0].result)
        self.assertEqual(parsed, {'outcome': 'redirect', 'status_code': 301, 'resolved_url': 'https://b', 'content': 'moved'})

        # A failed, unreadable or cut-short result says as much, with the status that shows it.
        half = nt.Interruption(kind='cancelled', by='user', started=True)
        for outcome, stopped, status in (('error', None, ERROR), ('raw', None, DONE), ('ok', half, CANCELED)):
            for facts in ({'status_code': 404, 'resolved_url': 'https://b'}, {}):
                with self.subTest(outcome=outcome, **facts):
                    step, = Written(pair(nt.WebFetchArgs(url='https://a', prompt='read'), nt.WebFetchDetail(
                        outcome=outcome, **facts), text('not found'), interruption=stopped)).results()
                    said = step.error if status == ERROR else step.result
                    self.assertEqual(step.status, status)
                    self.assertEqual(json.loads(said) if facts else said, {
                        'outcome': outcome, **facts, 'content': 'not found'} if facts else 'not found')

        mcp_ctrl = Written(pair(nt.McpTaskControlArgs(action='list'), nt.McpTaskControlDetail(outcome='ok'), text('[]')))
        called = mcp_ctrl.calls()[0][0]
        self.assertEqual(called, 'claude_mcp_task_control')
        self.assertIsNone(fmt.parse_mcp_name(called, ()))

    def test_a_question_the_user_left_open_keeps_what_was_answered(self):
        """Antigravity's model would take the answers given so far for the whole reply and go on, or never see them."""
        def option(label, about=None):
            return nt.QuestionOption(label=label, description=about)
        args = nt.AskQuestionArgs(questions=(
            nt.QuestionItem(id='c', question='Colour?', options=(option('Red', 'warm'), option('Blue'))),
            nt.QuestionItem(id='s', question='Size?', options=(option('S'), option('L')))))
        red, large = ((nt.QuestionAnswer(question_id=name, selected=(label,)),) for name, label in (('c', 'Red'), ('s', 'L')))
        typed = (*red, nt.QuestionAnswer(question_id='s', free_text='No answer yet'))
        so_far, more = 'A1: Red — warm\nA2 has no answer yet.', 'The user asked for more questions before you proceed.'
        timed_out = nt.Interruption(kind='timed_out', started=True, timeout_ms=1000)

        def detail(outcome, answers=(), **more):
            return nt.AskQuestionDetail(outcome=outcome, answers=answers, **more)
        for given, content, stopped, result, outcome, answered, reply in (
                (detail('timeout', red), '', None, f'{so_far}\n\n{fmt.ASK_TIMEOUT}', 'timeout', {0: 'Red — warm'}, None),
                (detail('timeout', red), '', timed_out, f'{so_far}\n\n{fmt.ASK_TIMEOUT}', 'timeout', {0: 'Red — warm'}, None),
                (detail('timeout', large), '', None, f'A1 has no answer yet.\nA2: L\n\n{fmt.ASK_TIMEOUT}', 'timeout', {1: 'L'}, None),
                (detail('timeout', typed), '', None, f'A1: Red — warm\nA2: No answer yet\n\n{fmt.ASK_TIMEOUT}', 'timeout',
                 {0: 'Red — warm', 1: 'typed: No answer yet'}, None),
                (detail('timeout', red), 'more', timed_out, f'{so_far}\n\nThe result also said:\nmore\n\n{fmt.ASK_TIMEOUT}',
                 'timeout', {0: 'Red — warm'}, None),
                (None, 'A1: half', timed_out, f'The result also said:\nA1: half\n\n{fmt.ASK_TIMEOUT}', 'timeout', {}, None),
                (None, '', timed_out, fmt.ASK_TIMEOUT, 'timeout', {}, None),
                (detail('follow_up', red), '', None, f'{so_far}\n\n{more}', 'follow_up', {0: 'Red — warm'}, None),
                (detail('follow_up', red, free_response='why?'), 'more', None, f'{so_far}\n\nThe result also said:\nmore\n\n{more}'
                 '\nThey also wrote: why?', 'follow_up', {0: 'Red — warm'}, 'why?'),
                (detail('follow_up'), '', None, more, 'follow_up', {}, None),
                (detail('answered'), '', None, 'A1: User Skipped\nA2: User Skipped', 'answered', {0: None, 1: None}, None)):
            with self.subTest(result=result, stopped=stopped):
                written = Written(pair(args, given, text(content) if content else (), interruption=stopped))
                self.assertEqual(written.results(), [fmt.StepText(DONE, result, '')])
                self.assertEqual('ask_question: afk_timeout_ms' in written.lost, stopped is not None)
                back = norm_read.read_normalized_bytes(
                    written.files[f'conversations/{written.id}.db'], native_id=written.id).transcript.turns[0].entries[-1].body
                self.assertEqual((back.detail.outcome, back.detail.free_response, back.interruption), (outcome, reply, None))
                self.assertEqual(back.content, text(content) if content else ())
                self.assertEqual({each.question_index: f'typed: {each.free_text}' if each.free_text else next(iter(each.selected), None)
                                  for each in back.detail.answers}, answered)
        cancelled = Written(pair(args, detail('answered', red), interruption=nt.Interruption(kind='cancelled', by='user')))
        self.assertEqual(cancelled.results(), [fmt.StepText(ERROR, so_far, 'user cancelled ask_question')])
        never_asked = Written(pair(args, interruption=replace(timed_out, started=False))).results()[0]
        self.assertEqual((never_asked.status, never_asked.result), (ERROR, ''))
        self.assertIn('Permission prompt', never_asked.error)

    def test_exit_worktree_kept_on_remove_stays_foreign_and_restart_clears_schedules(self):
        """A non-removed exit_worktree must not claim git removal, and restarts clear pending schedules."""
        kept_exit = Written(pair(
            nt.ExitWorktreeArgs(action='remove'),
            nt.ExitWorktreeDetail(outcome='exited', worktree_path='/w', branch='t'),
            text('Kept worktree because it has uncommitted changes.'),
        ))
        self.assertEqual(kept_exit.calls()[0][0], 'exit_worktree')
        self.assertIn('uncommitted changes', kept_exit.results()[0].result)

        for restart_entry in (
            nt.Entry(body=nt.HarnessNote(content=text('Session restarted.'), topic='restart'), role='harness', at=AT),
            nt.Entry(body=nt.TaskNotice(task_id='bg-1', status='unfinished_at_restart', content=text('stopped')),
                     role='harness', at=AT),
        ):
            with self.subTest(restart=type(restart_entry.body).__name__):
                sched = pair(nt.SchedulePromptArgs(delay_seconds=30, prompt='ping'),
                             nt.SchedulePromptDetail(outcome='scheduled', schedule_id='t-1'))
                cancel = pair(nt.CancelScheduleArgs(all_pending=True),
                              nt.CancelScheduleDetail(outcome='cancelled', cancelled_count=0))
                written = Written([prompt('go'), *sched, restart_entry, *cancel])
                self.assertEqual([name for name, _ in written.calls()], ['schedule', 'cancel_schedule'])

    def test_every_catalog_tool_is_written(self):
        """A tool the writer trips over, with any outcome or with no details at all, would stop a whole conversion."""
        for spec in nt.TOOL_SPECS.values():
            args = sample_args(spec)
            hints = nt.codec._hints(spec.detail_type)
            name = 'state' if 'state' in hints and spec.name == 'shell' else 'outcome'
            for outcome in hints[name].__args__:
                with self.subTest(tool=spec.name, outcome=outcome):
                    written = Written(pair(args, spec.detail_type(**{name: outcome}), text('said')))
                    self.assertTrue(written.results())
            for kind in ('cancelled', 'rejected', 'blocked', 'timed_out'):
                with self.subTest(tool=spec.name, interruption=kind):
                    self.assertTrue(Written(pair(args, interruption=nt.Interruption(kind=kind))).results())

    def test_a_failed_result_drops_nothing_unsaid(self):
        """Only the words of a result that failed, couldn't be read or was interrupted are written. A detail that is neither
        among them nor in `lost` is gone, and nobody is told."""
        values = {str: 'marker', int: 7654321, float: 7654321.5, bool: True}
        stopped = nt.Interruption(kind='cancelled', by='user', started=True)
        checked = 0
        for spec in nt.TOOL_SPECS.values():
            args = sample_args(spec)
            hints = nt.codec._hints(spec.detail_type)
            state = 'state' if spec.name == 'shell' else 'outcome'
            for each in fields(spec.detail_type):
                kinds = getattr(hints[each.name], '__args__', (hints[each.name],))
                value = next((value for kind, value in values.items() if kind in kinds), None)
                if each.name in (state, 'native', 'wall_time_ms', 'duration_ms') or value is None:
                    continue
                for outcome, interruption in (('error', None), ('raw', None), ('raw', stopped)):
                    if outcome not in hints[state].__args__:
                        continue
                    with self.subTest(tool=spec.name, field=each.name, outcome=outcome, interrupted=bool(interruption)):
                        written = Written(pair(args, spec.detail_type(**{state: outcome, each.name: value}), text('said'),
                                               interruption=interruption))
                        said = any(str(value).encode() in step.to_bytes() for step in written.of(TOOL)) or value is True and any(
                            f'"{each.name}":true'.encode() in step.to_bytes() for step in written.of(TOOL))
                        self.assertTrue(said or any(line.endswith(f': {each.name}') for line in written.lost), written.lost)
                        checked += 1
        self.assertGreater(checked, 300)
        timed = Written(pair(nt.ShellArgs(command='ls'), nt.ShellDetail(state='error', wall_time_ms=5, truncated=False), text('no')))
        self.assertEqual(timed.lost, ())

    def test_a_running_script_s_command_keeps_its_output(self):
        """Codex shows the model a command's output only once the script prints it. Told at the launch as well, the model would
        read it twice. Told nowhere, it would never learn what the command did."""
        output = SCRIPT_OUTPUT
        poll, launch = script_poll, script_launch

        def script(polls=(), outer=(), **more):
            asked = [poll(words, task, f'poll-{number}') for number, (task, words) in enumerate(polls)]
            return Written([*launch(outer, **more), *(each for entries in asked for each in entries)], harness='codex')
        for name, polls, outer, shown in (
                ('never asked about', (), (), output),
                ('not printed', (('7', 'still going'),), (), output),
                ('printed later', (('7', 'still going'), ('7', f'Done:\n{output}\n')), (), ''),
                ('printed later as JSON', (('7', json.dumps({'output': output, 'exit_code': 0})),), (), ''),
                ('printed by another script', (('8', output),), (), output),
                ('beside what the script printed', (), text('so far'), f'so far\n{output}'),
                ('in what the script printed', (), text(f'so far: {output}'), f'so far: {output}')):
            with self.subTest(name):
                written = script(polls, outer)
                self.assertEqual(written.results()[0].result, fmt.build_background(fmt.Background('7', output=shown)))
                self.assertEqual(written.lost, ('run_script: source',))
        for polls in ((), (('7', output),)):
            failed = script(polls, detail=nt.ShellDetail(state='completed', exit_code=2), interruption=nt.Interruption(kind='cancelled'))
            self.assertEqual(failed.lost, ('run_script: source', 'shell: exit_code', 'run_script: interruption of its command'))

        # An image has no words to look for, so it is looked for itself.
        image = nt.ImagePart(data=png(1, 1), mime_type='image/png')
        missing = nt.ImagePart(mime_type='image/png', path='/gone.png', missing=True)
        for name, content, entries, media, shown, lost in (
                ('alone', (image,), [], 1, '', False), ('with words', (*text(output), image), [], 1, output, False),
                ('with words printed later', (*text(output), image), poll(output), 1, '', False),
                ('shown later', (image,), poll((image,)), 0, '', False),
                ('gone', (missing,), [], 0, None, True)):
            with self.subTest(image=name):
                written = Written([*launch(content=content), *entries], harness='codex')
                result = written.of(TOOL)[0].get('generic').get('result')
                self.assertEqual(len(result.get('media')), media)
                if shown is not None:
                    self.assertEqual(result.get('result'), fmt.build_background(fmt.Background('7', output=shown)))
                self.assertEqual((sum('/brain/' in f'/{path}' for path in written.files), len(written.lost)),
                                 (1 if image in content else 0, 2 if lost else 1))
        both, = Written(launch(outer=(image,), content=(image,)), harness='codex').of(TOOL)
        self.assertEqual(len(both.get('generic').get('result').get('media')), 1)

    def test_only_an_answer_the_model_is_shown_replaces_a_script_s_output(self):
        """The output of a running script's command is left out where a later answer has it. An answer that comes earlier, is
        about something else or is hidden from the model would leave it out for good."""
        image = nt.ImagePart(data=png(1, 1), mime_type='image/png')
        stopped = nt.Interruption(kind='cancelled', by='user')

        def keeping(*entries):
            return nt.Entry(body=nt.Compaction(kept=tuple(entries)), role='harness')
        launch, poll = script_launch, script_poll
        picture = launch(content=(*text(SCRIPT_OUTPUT), image))
        for name, turns, words, images in (  # whether the launch holds the words, and the image
                ('later', [launch(), poll()], False, 0),
                ('before the launch', [[*poll(), prompt('go'), *launch()]], True, 0),
                ('in an earlier turn', [poll(), launch()], True, 0),
                ('about a command with that ID', [[*launch(), *poll(script=None)]], True, 0),
                ('about all tasks', [[*launch(), *poll(action='list')]], True, 0),
                ('about a script without an ID', [[*launch(cell=None), *poll(task=None)]], True, 0),
                ('cut short', [[*launch(), *poll(interruption=stopped)]], True, 0),
                ('with the image', [[*picture, *poll((*text(SCRIPT_OUTPUT), image))]], False, 0),
                ('with the image, but cut short', [[*picture, *poll((*text(SCRIPT_OUTPUT), image), interruption=stopped)]], True, 1),
                ('with the image, but failed', [[*picture, *poll((*text(SCRIPT_OUTPUT), image), outcome='error')]], False, 1),
                ('kept with the launch', [[keeping(*launch(), *poll())]], False, 0),
                ('kept before the launch', [[keeping(*poll(), prompt('go'), *launch())]], True, 0),
                ('kept in a compaction that was kept', [[keeping(prompt('go'), keeping(*launch(), *poll()))]], False, 0),
                ('after a compaction that kept the launch', [[keeping(*launch()), *poll()]], False, 0),
                ('before a compaction that kept the launch', [[prompt('go'), *poll(), keeping(*launch())]], True, 0)):
            with self.subTest(name):
                written = Written(*turns, harness='codex')
                at, = (index for index, (call, _) in enumerate(written.calls()) if call == 'run_command')
                result = written.of(TOOL)[at].get('generic').get('result')
                self.assertEqual((fmt.parse_background(result.get('result')).output, len(result.get('media'))),
                                 (SCRIPT_OUTPUT if words else '', images))

    def test_an_answer_about_a_task_says_how_it_stands(self):
        """Told that a script still runs, the model waits for it again, and without a word it can't know that it failed. What
        was printed last is shown beside the state."""
        image = nt.ImagePart(data=png(1, 1), mime_type='image/png')
        for outcome, state, words, shown in (
                ('ok', 'running', '', 'RUNNING'), ('ok', None, '', 'RUNNING'), ('ok', 'completed', 'printed', 'DONE'),
                ('failed', 'failed', 'printed', 'ERROR'), ('failed', None, '', 'ERROR'), ('terminated', 'terminated', '', 'CANCELED'),
                ('terminated', None, 'printed', 'CANCELED'), ('not_running', None, '', 'DONE')):
            with self.subTest(outcome=outcome, state=state, words=words):
                written = Written(pair(nt.TaskControlArgs(action='poll', task_id='7', script=True), nt.TaskControlDetail(
                    outcome=outcome, state=state), (*text(*([words] if words else [])), image)))
                self.assertEqual(written.results(), [fmt.StepText(DONE, fmt.build_task_status(
                    fmt.TaskStatus('7', shown, output=words)), '')])
                self.assertEqual((len(written.of(TOOL)[0].get('generic').get('result').get('media')), written.lost), (1, ()))

    def test_only_what_was_done_to_a_task_is_said_to_be_done(self):
        """A stop that failed without a word once read as "cancelled", so the model would go on as if the task were gone."""
        stands = {'failed': 'ERROR', 'terminated': 'CANCELED', 'not_running': 'DONE'}
        for action, outcome, words, shown in (
                *(('send_input', outcome, '', fmt.build_task_status(fmt.TaskStatus('7', state))) for outcome, state in stands.items()),
                ('kill', 'failed', '', fmt.build_task_status(fmt.TaskStatus('7', 'ERROR'))),
                ('kill', 'failed', 'No such task', 'No such task'), ('send_input', 'failed', 'No such task', 'No such task'),
                ('list', 'failed', '', 'the call failed; no error text was recorded'), ('list', 'failed', 'Refused', 'Refused'),
                ('list', 'ok', 'One task runs', 'One task runs'), ('list', 'ok', '', fmt.NO_TASKS),
                ('kill', 'ok', '', fmt.build_task_kill(fmt.TaskKill('7'))), ('send_input', 'ok', '', fmt.build_task_input('7'))):
            with self.subTest(action=action, outcome=outcome, words=words):
                written = Written(pair(nt.TaskControlArgs(action=action, task_id='7'), nt.TaskControlDetail(outcome=outcome),
                                       text(*([words] if words else []))))
                self.assertEqual(written.results(), [fmt.StepText(DONE, shown, '')])

    def test_a_schedule_is_over_only_if_it_was_cancelled(self):
        """One that a failed cancel took off the list is left out when all are cancelled later, and goes on in Antigravity."""
        timer = pair(nt.SchedulePromptArgs(prompt='look', delay_seconds=90),
                     nt.SchedulePromptDetail(outcome='scheduled', schedule_id='w'), call_id='timer')
        stop_all = pair(nt.CancelScheduleArgs(all_pending=True), nt.CancelScheduleDetail(outcome='cancelled'), call_id='all')
        cancel, kill = nt.CancelScheduleArgs(schedule_id='w'), nt.TaskControlArgs(action='kill', task_id='w')
        refused = nt.Interruption(kind='rejected', by='user', started=False)
        for name, over, attempt in (
                *((outcome, outcome in ('cancelled', 'not_running', 'not_found'),
                   pair(cancel, nt.CancelScheduleDetail(outcome=outcome), call_id='try'))
                  for outcome in ('cancelled', 'not_running', 'not_found', 'error', 'raw')),
                ('refused', False, pair(cancel, interruption=refused, call_id='try')),
                ('unanswered', False, pair(cancel, nt.CancelScheduleDetail(outcome='raw'), call_id='try')[:1]),
                ('killed', True, pair(kill, nt.TaskControlDetail(outcome='ok'), call_id='try')),
                ('kill failed', False, pair(kill, nt.TaskControlDetail(outcome='failed'), call_id='try'))):
            with self.subTest(name):
                self.assertEqual(Written([*timer, *attempt, *stop_all]).calls()[-1],
                                 ('cancel_schedule', {'all_pending': True}) if over else (
                                     'manage_task', {'Action': 'kill', 'TaskId': 'w'}))

    def test_interruptions_keep_native_status(self):
        """The status decides what the model is told, so a refusal stored as done reads as a success."""
        shell, mcp = nt.ShellArgs(command='make'), nt.McpCallArgs(server='s', tool='t')
        rows = (
            (shell, nt.Interruption(kind='cancelled', by='harness'), INTERRUPTED),
            (mcp, nt.Interruption(kind='cancelled', by='user'), CANCELED),
            (shell, nt.Interruption(kind='rejected', by='user', feedback='use ninja'), ERROR),
            (mcp, nt.Interruption(kind='blocked', by='hook', reason='no'), ERROR),
            (mcp, nt.Interruption(kind='timed_out', timeout_ms=3000), ERROR),
        )
        for args, interruption, status in rows:
            with self.subTest(interruption=interruption):
                step, = Written(pair(args, interruption=interruption, content=text('partial'))).results()
                self.assertEqual(step.status, status)
                name = 'run_command' if args is shell else 'mcp_s_t'
                read = fmt.read_step(name, step)
                self.assertEqual((read.interruption.kind, read.output), (interruption.kind, 'partial'))

    def test_only_antigravity_s_own_background_calls_have_task_details(self):
        """With them, the model is told a call is still running, whatever its status and result. Without them, a later
        notice names a task the model never heard of."""
        moved = {'id': 'old/task-1', 'log_uri': 'file:///log', 'moved_to_background_at': {'seconds': 9}}
        rows = (
            ('moved to the background', moved, DONE, 'x', DONE, 'old/task-1'),
            ('cancelled there', moved, CANCELED, 'x', CANCELED, 'old/task-1'),
            ('finished in the foreground', {'id': 'old/task-1'}, DONE, 'x', DONE, None),
            ('edited since', moved, DONE, 'other', DONE, None),
            ('never finished', moved, proto.CortexStepStatus.RUNNING, 'x', DONE, None),
        )
        for name, details, status, output, wanted, task in rows:
            with self.subTest(name):
                killed = status == CANCELED
                native = proto.CortexStep.build(type=TOOL, status=status, task_details=details, metadata={
                    'tool_call': LS}, generic={'result': {
                        'result': fmt.build_shell(fmt.Shell('killed' if killed else 'completed', output))}})
                written = Written(pair(
                    nt.ShellArgs(command='ls'), None if killed else nt.ShellDetail(state='completed', exit_code=0), text('x'),
                    interruption=nt.Interruption(kind='cancelled', by='user') if killed else None,
                    result_native=payload(native, 'agy-step-v1')), harness='agy')
                row, = (row for row in written.rows if row.step_type == TOOL)
                stored = row.decode_task_details()
                self.assertEqual((row.status, stored and stored.get('id')), (wanted, task))
                self.assertEqual(stored, row.decode_payload().get('task_details'))

    def test_only_a_cut_output_is_called_cut(self):
        """Antigravity names a file with the whole output for every command, so the file alone doesn't mean it was cut."""
        for cut in (None, True):
            with self.subTest(cut=cut):
                written = Written(pair(nt.ShellArgs(command='ls'), nt.ShellDetail(
                    state='completed', exit_code=0, truncated=cut, output_file_path='/o'),
                    text('a\n<truncated 5 of 9 bytes from the middle of the output>\nb')))
                result = written.results()[0].result
                self.assertEqual(fmt.parse_cut(result) is not None, bool(cut))
                self.assertEqual(result.count('<truncated'), 1)
                self.assertEqual(written.of(TOOL)[0].get('generic').get('result').get('full_output_uri'), 'file:///o')

    def test_a_patch_is_split_in_order(self):
        """A move must come before the edit of the moved file, and split calls need IDs no other call has."""
        operations = (
            nt.PatchAdd(path='new', content='n\n'), nt.PatchDelete(path='-old'),
            nt.PatchUpdate(path='a', move_to='b', hunks=(nt.PatchHunk(lines=(' x', '-y', '+z')),)),
            nt.PatchUpdate(path='log', hunks=(nt.PatchHunk(lines=('+end',)),)))
        clash = pair(nt.ShellArgs(command='x'), nt.ShellDetail(state='completed'), call_id='call_1')
        written = Written([*pair(nt.PatchFilesArgs(operations=operations), nt.PatchFilesDetail(outcome='applied')), *clash])
        self.assertEqual(written.calls()[:-1], [
            ('write_file', {'Path': 'new', 'Content': 'n\n'}), run('rm -- -old'), run('mv -- a b'),
            ('edit_file', {'Path': 'b', 'Target': 'x\ny', 'Replacement': 'x\nz'}),
            ('write_file', {'Path': 'log', 'Content': 'end\n', 'Append': True})])
        ids = written.call_ids()
        self.assertEqual(len(set(ids)), 6)
        self.assertNotIn('call', ids)
        self.assertEqual(ids[-1], 'call_1')
        self.assertTrue(all(re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', each) for each in ids))
        failed = nt.PatchFilesDetail(outcome='error')
        for count, name in ((1, 'run_command'), (2, 'patch_files')):
            with self.subTest(failed=count):
                written = Written(pair(nt.PatchFilesArgs(operations=operations[1:][:count]), failed, text('no file')))
                self.assertEqual([call[0] for call in written.calls()], [name])
                self.assertEqual(written.results(), [fmt.StepText(ERROR, error='no file')])

    def test_mcp_names_follow_the_target(self):
        """The model must find the tool under the name this session declares, not the one the old session used."""
        def name(settings=None, **args):
            return Written(pair(nt.McpCallArgs(**{'server': 's', 'tool': 't', 'arguments': {}, **args}),
                                nt.McpCallDetail(outcome='ok')), settings=settings).calls()[0][0]
        self.assertEqual(name(), 'mcp_s_t')
        self.assertEqual(name(server='codex_apps', connector_name='linear'), 'mcp_linear_t')
        self.assertEqual(name({'skip_tool_name_prefix': ['s']}), 't')
        self.assertEqual(name(indirect=True), 'call_mcp_tool')
        self.assertEqual(name({'call_mcp_tool': False}, indirect=True), 'mcp_s_t')

    def test_mcp_results_keep_what_antigravity_can_hold(self):
        """What it can't hold must be reported, and a result that is only structured must not come out empty."""
        listed = nt.McpListResourcesDetail(outcome='ok', resources=tuple(
            nt.McpResourceInfo(uri=uri, server=server) for uri, server in (('a', 's1'), ('b', 's2'), ('c', 's1'))))
        self.check(Written(pair(nt.McpListResourcesArgs(), listed)),
                   [('list_resources', {'ServerName': 's1'}), ('list_resources', {'ServerName': 's2'})],
                   [fmt.build_resources('s1', [fmt.Resource('a'), fmt.Resource('c')]),
                    fmt.build_resources('s2', [fmt.Resource('b')])])
        args = nt.McpCallArgs(server='s', tool='t')
        parts = (*text('1', '2'), nt.ResourceLinkPart(uri='u:1'), nt.AudioPart(data=b'a', mime_type='audio/wav'))
        written = Written(pair(args, nt.McpCallDetail(outcome='ok'), parts))
        self.assertEqual(written.results()[0].result, '1\n2')
        self.assertEqual(set(written.lost), {'mcp_call: audio', 'a link to an MCP resource: u:1'})
        structured = nt.McpCallDetail(outcome='ok', structured_content={'n': 1})
        self.assertEqual(Written(pair(args, structured)).results()[0].result, '{"n":1}')

    def test_a_long_pause_runs_in_the_background(self):
        """A foreground command can hold the turn for ten seconds, so a longer one there never happened natively."""
        done = nt.PauseDetail(outcome='completed')
        self.check(Written(pair(nt.PauseArgs(duration_ms=10_000), done)), [run('sleep 10')], [SILENT])
        written = Written([*pair(nt.PauseArgs(duration_ms=60_000), done), prompt('next')])
        task = f'{written.id}/task-1'
        self.check(written, [run('sleep 60', 500)], [fmt.build_background(fmt.Background(task))])
        self.assertEqual(written.kinds(), [PLANNER, TOOL, SYSTEM, USER])
        notice = fmt.parse_system_message(written.messages()[0], 'task_notification').notice
        self.assertEqual((notice.task_id, notice.status), (task, 'completed'))

    def test_schedules_are_tracked_through_the_transcript(self):
        """Antigravity keeps every timer, so one that Claude replaced or stopped must be cancelled by its own ID."""
        def wake(call_id, **args):
            return pair(nt.SchedulePromptArgs(prompt='look', delay_seconds=90, **args),
                        nt.SchedulePromptDetail(outcome='scheduled', schedule_id=call_id), call_id=call_id)
        job = pair(nt.SchedulePromptArgs(prompt='daily', cron='0 9 * * *', recurring=False),
                   nt.SchedulePromptDetail(outcome='scheduled', schedule_id='job'), call_id='cron')
        stop = pair(nt.CancelScheduleArgs(all_pending=True), nt.CancelScheduleDetail(outcome='cancelled'), call_id='stop')
        listing = pair(nt.ListSchedulesArgs(), nt.ListSchedulesDetail(outcome='ok', schedules=(
            nt.ScheduleInfo(schedule_id='job', cron='0 9 * * *', prompt='daily'),)), call_id='list')
        written = Written([*wake('w1'), *wake('w2', replaces='w1'), *job, *listing, *stop])
        self.assertEqual(written.calls(), [
            ('schedule', {'Prompt': 'look', 'DurationSeconds': 90}), ('manage_task', {'Action': 'kill', 'TaskId': 'w1'}),
            ('schedule', {'Prompt': 'look', 'DurationSeconds': 90}),
            ('schedule', {'Prompt': 'daily', 'CronExpression': '0 9 * * *', 'MaxIterations': 1}),
            ('manage_task', {'Action': 'list', 'Kind': 'schedules'}), ('manage_task', {'Action': 'kill', 'TaskId': 'w2'})])
        self.assertEqual(written.results()[1].result, 'Task "w1" cancelled.')
        self.assertEqual(fmt.parse_task_list(written.results()[4].result), (fmt.cron_row('job', '0 9 * * *', 'daily'),))
        fired = nt.Entry(body=nt.ScheduledPrompt(prompt='look', schedule_id='w1', kind='timer'), role='harness')
        self.assertEqual(Written([*wake('w1'), fired, *stop]).calls()[-1][0], 'cancel_schedule')

    def test_a_foreground_subagent_answers_in_a_message(self):
        """Antigravity's subagents always answer later; an answer put in the launch result would be dropped or repeated."""
        args = nt.SpawnAgentArgs(prompt='look', label='Scout', agent_type='Explore', model='haiku')
        detail = nt.SpawnAgentDetail(outcome='completed', agents=(nt.SpawnedAgent(agent_id='a1'),))
        written = Written(pair(args, detail, text('found it')))
        self.check(written, [('invoke_subagent', {'TypeName': 'Explore', 'Role': 'Scout', 'Prompt': 'look'})],
                   [fmt.build_spawned([fmt.Spawned('a1')])])
        notice = fmt.parse_system_message(written.messages()[0], 'task_notification').notice
        self.assertEqual((notice.task_id, notice.result), ('a1', 'found it'))
        self.assertIn('spawn_agent: model', written.lost)
        sealed = nt.SpawnAgentArgs(prompt_opaque=nt.OpaquePayload(format='codex', data=b'sealed', harness='codex'))
        written = Written(pair(sealed, replace(detail, outcome='launched')))
        self.assertIn('Task text lost in transcript', written.calls()[0][1]['Prompt'])
        self.assertIn('spawn_agent: a prompt only its own harness can read', written.lost)

    def test_a_codex_script_becomes_the_calls_it_made(self):
        """The resuming model has no script tool; without the calls, it would not know what had been run."""
        def action(args, detail, content=()):
            return nt.ScriptAction(call=nt.ToolCall(call_id='inner', arguments=args),
                                   result=nt.ToolResult(call_id='inner', detail=detail, content=content))
        make = action(nt.ShellArgs(command='make'), nt.ShellDetail(state='completed', exit_code=0), text('full output'))
        wait = action(nt.PauseArgs(duration_ms=20_000), nt.PauseDetail(outcome='completed'))
        script = nt.RunScriptArgs(source='js')
        written = Written(pair(script, nt.RunScriptDetail(outcome='completed', actions=(make, wait)), text('short')), harness='codex')
        self.check(written, [run('make'), run('sleep 20', 500)],
                   [ran('full output'), fmt.build_background(fmt.Background(f'{written.id}/task-2'))])
        self.assertEqual(written.call_ids(), ['call_0', 'call_1'])
        self.assertEqual(written.kinds(), [PLANNER, TOOL, TOOL, SYSTEM])
        running = nt.RunScriptDetail(outcome='running', cell_id='7', actions=(make,))
        self.check(Written(pair(script, running), harness='codex'), [run('make', 500)],
                   [fmt.build_background(fmt.Background('7', output='full output'))])
        self.check(Written(pair(script, replace(running, actions=(make, wait)), text('so far')), harness='codex'),
                   [('run_script', {'source': 'js'})], ['Script running with cell ID 7\nso far'])

    def test_unrepresented_fields_are_reported_in_lost(self):
        """Fields Antigravity cannot represent must be recorded in lost rather than dropped silently."""
        def action(args, detail, content=()):
            return nt.ScriptAction(call=nt.ToolCall(call_id='inner', arguments=args),
                                   result=nt.ToolResult(call_id='inner', detail=detail, content=content))
        make = action(nt.ShellArgs(command='make'), nt.ShellDetail(state='completed', exit_code=0), text('ok'))
        wait = action(nt.PauseArgs(duration_ms=1000), nt.PauseDetail(outcome='completed'))
        script = nt.RunScriptArgs(source='js', yield_time_ms=500, max_output_tokens=100)
        expanded = Written(pair(script, nt.RunScriptDetail(outcome='completed', actions=(make,)), text('summary')),
                           harness='codex')
        self.assertLessEqual(
            {'run_script: source', 'run_script: yield_time_ms', 'run_script: max_output_tokens', 'run_script: output'},
            set(expanded.lost),
        )
        cut_short = Written(pair(script, nt.RunScriptDetail(outcome='failed', actions=(make,)),
                                 interruption=nt.Interruption(kind='cancelled', by='user')), harness='codex')
        self.assertLessEqual({'run_script: outcome', 'run_script: interruption'}, set(cut_short.lost))
        self.assertFalse({'run_script: outcome', 'run_script: interruption'} & set(expanded.lost))
        running_multi = Written(pair(script, nt.RunScriptDetail(outcome='running', cell_id='7', actions=(make, wait)),
                                     text('so far')), harness='codex')
        self.assertIn('run_script: actions', running_multi.lost)
        linked = Written(pair(script, nt.RunScriptDetail(outcome='running', cell_id='7', actions=(make, wait)),
                              (nt.ResourceLinkPart(uri='x://y'),)), harness='codex')
        self.assertIn('a link to an MCP resource: x://y', linked.lost)  # once
        running_single = Written(pair(script, nt.RunScriptDetail(outcome='running', cell_id='7', actions=(make,))),
                                 harness='codex')
        self.assertLessEqual({'run_script: source', 'run_script: yield_time_ms', 'run_script: max_output_tokens'},
                             set(running_single.lost))

        question = nt.QuestionItem(id='q1', question='Secret?', kind='text', description='desc', is_secret=True,
                                   options=(nt.QuestionOption(label='A'),))
        answer = nt.QuestionAnswer(question_id='q1', selected=('A',), selected_preview='preview')
        tx = nt.NormalizedTranscript(
            schema_version=1, catalog_version=1, title='Session Title',
            turns=(nt.Turn(id='t0', kind='prompt', source='person', source_harness='claude', entries=(
                nt.Entry(role='user', body=nt.Prompt(parts=text('hi'), question='Why?')),
                nt.Entry(role='harness', body=nt.TaskNotice(task_id='b1', status='completed', workspace='/w',
                                                            content=text('done'))),
                *pair(nt.WriteFileArgs(path='/a', content='x'),
                      nt.WriteFileDetail(outcome='created', user_modified=True)),
                *pair(nt.EditFileArgs(path='/a', edits=(nt.TextEdit(old_string='x', new_string='y'),)),
                      nt.EditFileDetail(outcome='updated', user_modified=True, stale_recovered=True,
                                        content_not_in_context=True)),
                *pair(nt.AskQuestionArgs(questions=(question,)),
                      nt.AskQuestionDetail(outcome='answered', answers=(answer,))),
                *pair(nt.PlanModeArgs(action='exit', plan='p'),
                      nt.PlanModeDetail(outcome='approved', plan_was_edited=True, is_agent=True,
                                        awaiting_leader_approval=True, request_id='req-1')),
                *pair(nt.MemoryListArgs(),
                      nt.MemoryListDetail(outcome='ok', stores=('project',), next_cursor='c2', truncated=True)),
            )),),
        )
        written = norm_write.write_normalized_session(tx, home=HOME)
        self.assertEqual(set(written.lost), {
            'conversation title',
            'prompt: question without answer',
            'task_notice: workspace',
            'write_file: user_modified',
            'edit_file: user_modified',
            'edit_file: stale_recovered',
            'edit_file: content_not_in_context',
            'ask_question: is_secret',
            'ask_question: kind',
            'ask_question: description',
            'ask_question: selected_preview',
            'plan_mode: plan_was_edited',
            'plan_mode: is_agent',
            'plan_mode: awaiting_leader_approval',
            'plan_mode: request_id',
            'memory_list: stores',
            'memory_list: next_cursor',
            'memory_list: truncated',
        })


class SameHarnessTests(unittest.TestCase):
    """Antigravity back into Antigravity, with the payloads its reader stores."""

    def setUp(self):
        isolate(self)

    def reply(self, *, signer='gemini', account=None, provider=None, harness='agy', **options):
        call = proto.ChatToolCall.build(id='call', name='run_command', thought_signature='call-signature', arguments_json=(
            '{"CommandLine": "ls", "WaitMsBeforeAsync": 500, "toolSummary": "Listing"}'))
        step = proto.CortexStep.build(type=PLANNER, status=DONE, metadata={
            'created_at': {'seconds': 5}, 'generator_model': 321, 'execution_id': 'old',
            'model_usage': {'input_tokens': 10, 'output_tokens': 2}}, planner_response={
                'response': 'on it', 'thinking': 'hm', 'thinking_signature': b'signature', 'tool_calls': [call],
                'message_id': 'old', 'stop_reason': 2, 'steps': [{'description': 'a second copy'}]})
        signature = proto.CortexStepPlannerResponse.build(thinking_signature=b'signature')
        facts = dict(group_id='step-1', ref='step-1', at=AT)
        entries = [
            nt.Entry(body=nt.Thinking(text='hm', opaque=payload(
                signature, 'agy-thinking-v1', model=signer, account=account, provider=provider)), role='assistant',
                     native=payload(step, 'agy-step-v1'), **facts),
            said('on it', group_id='step-1', ref='step-1'),
            *pair(nt.ShellArgs(command='ls', wait_ms_before_async=500, description='Listing'),
                  nt.ShellDetail(state='completed', exit_code=0), native=payload(call, 'agy-tool-call-v1'), group_id='step-1')]
        return step, Written(entries, harness=harness, **options)

    def test_a_reply_is_restored(self):
        """Signatures, usage and exact arguments exist only in the payload; losing them loses the model's own reasoning."""
        step, written = self.reply(target_provenance={'model': 'gemini'})
        stored, = written.of(PLANNER)
        planner = stored.get('planner_response')
        self.assertEqual(planner.get('tool_calls'), step.get('planner_response').get('tool_calls'))
        for name in ('response', 'thinking', 'thinking_signature', 'steps', 'stop_reason'):
            self.assertEqual(planner.get(name), step.get('planner_response').get(name))
        metadata = stored.get('metadata')
        self.assertEqual((metadata.get('generator_model'), metadata.get('model_usage').get('input_tokens')), (321, 10))
        self.assertNotEqual((metadata.get('execution_id'), planner.get('message_id')), ('old', 'old'))
        self.assertEqual(written.generated, [])

    def test_signatures_follow_antigravity_model_switch_rules(self):
        """Antigravity keeps thinking across model/provider switches in the DB, while account mismatches and cross-harness writes drop it."""
        for signer, payload_prov, options, kept in (
                ('gemini', {}, {}, True),
                ('gemini', {}, {'model': 'other'}, True),
                ('1535', {'provider': 'google'}, {'model': '1532', 'target_provenance': {'model': '1532', 'provider': 'anthropic'}}, True),
                ('1535', {'provider': 'google', 'account': 'a1'},
                 {'model': '1532', 'target_provenance': {'model': '1532', 'provider': 'anthropic', 'account': 'a1'}}, True),
                ('1532', {}, {'model': 'gemini-4-neon'}, True),
                ('gemini', {'account': 'a1'}, {'model': 'gemini'}, False),  # unverified target account fails closed
                ('gemini', {'account': 'a1'}, {'model': 'gemini', 'target_provenance': {'account': 'a2'}}, False),
                ('gemini', {}, {'model': 'gemini', 'target_provenance': {'model': 'gemini', 'account': 'someone'}}, False),
                ('gemini', {}, {'harness': 'claude', 'model': 'gemini'}, False),  # cross-harness never writes opaque thinking
        ):
            with self.subTest(signer=signer, **payload_prov, **options):
                _, written = self.reply(signer=signer, **payload_prov, **options)
                self.assertEqual(any(b'signature' in step.to_bytes() for step in written.steps), kept)
                self.assertEqual(written.of(PLANNER)[0].get('planner_response').get('thinking'), 'hm' if kept else None)
                self.assertEqual(bool(written.of(PLANNER)[0].get('planner_response').get('steps')), kept)
                expected_loss = f"reasoning from {options.get('harness', 'agy')}"
                self.assertEqual(expected_loss in written.lost, not kept)
                self.assertEqual(written.calls()[0][1]['toolSummary'], 'Listing')

        # Without a native step payload, the source model's number populates generator_model for send-time filtering,
        # wherever it is. An entry can have the model's name, and a number no model has must not stop the conversion.
        signature = proto.CortexStepPlannerResponse.build(thinking_signature=b'signature')
        for named, signer, number in ((None, '1535', 1535), ('gemini-display-name', '1535', 1535), ('1532', '1535', 1535),
                                      ('1532', 'gemini-display-name', 1532), ('gemini-display-name', 'gemini-display-name', None),
                                      ('name', '9' * 5_000, None)):
            with self.subTest(named=named, signer=signer[:30]):
                without_base = Written([
                    nt.Entry(body=nt.Thinking(text='hm', opaque=payload(signature, 'agy-thinking-v1', model=signer)),
                             role='assistant', group_id='step-1', ref='step-1', at=AT, model=named),
                    said('on it', group_id='step-1', ref='step-1'),
                ], harness='agy', model='1532')
                stored, = without_base.of(PLANNER)
                self.assertEqual(stored.get('metadata').get('generator_model'), number)
                self.assertEqual(stored.get('planner_response').get('thinking_signature'), b'signature')

    def test_no_copy_of_a_signature_leaks_when_refused(self):
        """Antigravity keeps several copies of a signed reply (including steps, passback_context, side_channels and tool results); when signatures are refused, every copy is stripped, even with no Thinking entry."""
        def sealed(place):
            return proto.encode_field(1, proto.WireType.LENGTH_DELIMITED, f'<signed {place}>'.encode())

        def stored(tool, thinking, account=None):
            def call(place):
                return proto.ChatToolCall.build(**{**LS, 'name': tool}, thought_signature=f'<signed {place}>',
                                                thinking_signature=b'<signed bytes>')

            def copy(place):
                return {'id': 'call', 'signature': f'<signed {place}>'.encode()}

            def extra(place):
                return [proto.Any.build(type_url='x/y', value=sealed(place))]
            steps = (
                dict(type=USER, metadata={'source': 4}, user_input={'user_response': 'go', 'items': [{'text': 'go'}]}),
                dict(type=PLANNER, metadata={'source': 2, 'model_info': {'model_name': 'gemini', 'api_provider': 24},
                                             'tool_call_choices': [call('choice')]},
                     planner_response=dict(
                         response='on it', tool_calls=[call('reply')], stop_reason=2, passback_context=extra('passback'),
                         side_channels=extra('channel'), steps=[{'thought': sealed('thought')}, {'tool_call': copy('step')}],
                         **({'thinking': 'hm', 'thinking_signature': b'<signed thinking>'} if thinking else {}))),
                dict(type=TOOL, metadata={'source': 2, 'tool_call': call('answered'), 'modified_tool_call': call('modified')},
                     generic={'tool_call_step': copy('generic'), 'result': {
                         'result': ran('hi'), 'tool_call_step': copy('result call'),
                         'tool_result_step': {'call_id': 'call', 'signature': b'<signed result>'}}}))
            rows = [db.StepRow.from_step(index, proto.CortexStep.build(status=DONE, **step))
                    for index, step in enumerate(steps)]
            native = str(UUID(int=1))
            return rows, norm_read.read_normalized_bytes(
                db.write_database(db.TrajectoryMeta('t', native, 4), rows), native_id=native, account=account).transcript.turns

        mine = {'model': 'gemini', 'provider': 'google_gemini'}
        for tool, thinking, (options, kept) in product(('run_command', 'only_in_antigravity'), (False, True), (
                ({}, True),
                ({'model': 'other'}, True),
                ({'model': 'other', 'target_provenance': {'model': 'other', 'provider': 'anthropic_vertex'}}, True),
                ({'model': 'gemini', 'target_provenance': {**mine, 'account': 'someone'}}, False),
        )):
            with self.subTest(tool=tool, thinking=thinking, **options):
                rows, turns = stored(tool, thinking)
                self.assertEqual(any(isinstance(entry.body, nt.Thinking) for entry in turns[0].entries), thinking)
                written = Written(*turns, **options)
                found = [set(re.findall(rb'<signed [a-z ]+>', step.to_bytes())) for step in written.steps]
                planner, answer = written.of(PLANNER)[0], written.of(TOOL)[0]
                if kept:
                    self.assertEqual(found[1], set(re.findall(rb'<signed [a-z ]+>', rows[1].step_payload)))
                    self.assertLessEqual({b'<signed modified>', b'<signed result>'}, found[2])
                else:
                    self.assertEqual(found, [set(), set(), set()])
                # What the model reads, and the IDs that pair the result with its call, don't depend on signatures.
                self.assertEqual((planner.get('planner_response').get('response'), written.call_ids(), written.results()),
                                 ('on it', ['call'], [fmt.StepText(DONE, ran('hi'), '')]))
                self.assertEqual((answer.get('metadata').get('modified_tool_call').get('arguments_json'),
                                  answer.get('generic').get('result').get('tool_result_step').get('call_id')),
                                 (LS['arguments_json'], 'call'))

    def test_same_harness_round_trip_adds_no_lost_entries(self):
        """A same-harness Antigravity round trip (including native title checkpoint, prompts, tools, notices) adds no lost."""
        def tc(cid, name, args):
            return proto.ChatToolCall.build(id=cid, name=name, arguments_json=json.dumps(args))
        c_write = tc('c1', 'write_file', {'Path': '/a', 'Content': 'x\n'})
        c_edit = tc('c2', 'edit_file', {'Path': '/a', 'Target': 'x', 'Replacement': 'y'})
        c_ask = tc('c3', 'ask_question', {'questions': [{'question': 'Q?', 'options': ['A'], 'is_multi_select': False}]})
        c_plan = tc('c4', 'exit_plan_mode', {'plan': 'do it'})
        c_mem = tc('c5', 'memory_search', {'query': '*', 'list': True})
        notice_msg = fmt.build_task_notice(fmt.TaskNotice('t1', 'completed', 'done', '/log'))
        steps = (
            dict(type=USER, metadata={'source': 4}, user_input={'user_response': 'go', 'items': [{'text': 'go'}]}),
            dict(type=PLANNER, metadata={'source': 2, 'generator_model': 1535}, planner_response={
                'response': 'doing it', 'thinking': 'hm', 'thinking_signature': b'sig',
                'tool_calls': [c_write, c_edit, c_ask, c_plan, c_mem], 'stop_reason': 2}),
            dict(type=TOOL, metadata={'source': 2, 'tool_call': c_write},
                 generic={'result': {'result': fmt.build_write()}}),
            dict(type=TOOL, metadata={'source': 2, 'tool_call': c_edit},
                 generic={'result': {'result': fmt.build_edit(fmt.Edited('/a', 1, 1, 1, 1))}}),
            dict(type=TOOL, metadata={'source': 2, 'tool_call': c_ask},
                 generic={'result': {'result': 'A1: A'}}),
            dict(type=TOOL, metadata={'source': 2, 'tool_call': c_plan},
                 generic={'result': {'result': fmt.build_plan_result('approved', 'Go ahead.')}}),
            dict(type=TOOL, metadata={'source': 2, 'tool_call': c_mem},
                 generic={'result': {'result': fmt.build_memory_search([fmt.MemoryMatch('m.md', 'project')])}}),
            dict(type=SYSTEM, metadata={'source': 1}, system_message={
                'message': notice_msg, 'event_type': 'task_notification', 'agent_message': {'sender': 't1'}}),
            dict(type=USER, metadata={'source': 4}, user_input={
                'user_response': fmt.question_reply_prompt('Proceed?', 'yes'),
                'items': [{'text': fmt.question_reply_prompt('Proceed?', 'yes')}]}),
            dict(type=CHECKPOINT, metadata={'source': 1}, checkpoint={
                'session_summary': 'Summary.', 'conversation_title': 'My Antigravity Title',
                'included_step_index_end': 9, 'render_latest_checkpoint': True}),
        )
        rows = [db.StepRow.from_step(index, proto.CortexStep.build(status=DONE, **step))
                for index, step in enumerate(steps)]
        native = str(UUID(int=2))
        read = norm_read.read_normalized_bytes(
            db.write_database(db.TrajectoryMeta('t', native, 4), rows), native_id=native).transcript
        self.assertEqual(read.title, 'My Antigravity Title')
        written = norm_write.write_normalized_session(read, home=HOME)
        self.assertEqual(written.lost, ())

    def test_usage_without_a_payload_is_written_as_antigravity_counts_it(self):
        """Antigravity counts cached input apart, so the normalized total would count it twice."""
        usage = nt.TokenUsage(input_tokens=100, cached_input_tokens=60, output_tokens=7, cost_usd=0.5)
        metadata = Written([said('hi', model='321', usage=usage)], harness='agy').of(PLANNER)[0].get('metadata')
        counts = metadata.get('model_usage')
        self.assertEqual([counts.get(name) for name in ('input_tokens', 'cache_read_tokens', 'output_tokens',
                                                        'cache_write_tokens')], [40, 60, 7, None])
        self.assertEqual((metadata.get('generator_model'), metadata.get('model_cost')), (321, 0.5))

    def test_a_reply_antigravity_dropped_stays_dropped(self):
        """Antigravity's model never saw a reply that failed or was cancelled, which is often sent again after it."""
        for status in (CANCELED, ERROR, INTERRUPTED):
            with self.subTest(status=status):
                step = proto.CortexStep.build(type=PLANNER, status=status, error={'short_error': 'cut', 'full_error': 'cut: x'},
                                              planner_response={'response': 'partial', 'stop_reason': 18})
                turn = nt.Turn(entries=(prompt('go'), said('partial', native=payload(step, 'agy-step-v1'))),
                               source_harness='agy', end_state='error' if status == ERROR else 'interrupted', end_reason='cut')
                stored, = Written(turn).of(PLANNER)
                self.assertEqual(stored.get('status'), status)
                self.assertEqual(stored.get('error'), step.get('error'))
                self.assertEqual([stored.get('planner_response').get(name) for name in ('response', 'stop_reason')],
                                 ['partial', 18])

    def test_an_edited_call_drops_what_it_no_longer_says(self):
        """An argument taken back from the stored call would undo the edit: here, a command would leave the sandbox."""
        def native(name, **args):
            return proto.ChatToolCall.build(id='call', name=name, arguments_json=json.dumps(args))
        stored = native('run_command', CommandLine='old', BypassSandbox=True, WaitMsBeforeAsync=500, toolSummary='S', toolAction='A')
        result = proto.CortexStep.build(type=TOOL, status=DONE, metadata={'tool_call': stored},
                                        task_details={'id': 'old/task-1', 'moved_to_background_at': {'seconds': 9}},
                                        generic={'result': {'result': ran('x')}})
        for command, sandbox, args, kept in (
                ('old', 'require_escalated', json.loads(stored.get('arguments_json')), True),
                ('new', None, {'CommandLine': 'new', 'WaitMsBeforeAsync': 500, 'toolSummary': 'S', 'toolAction': 'A'}, False)):
            with self.subTest(command=command):
                written = Written(pair(
                    nt.ShellArgs(command=command, sandbox_mode=sandbox, wait_ms_before_async=500, description='S'),
                    nt.ShellDetail(state='completed', exit_code=0), text('x'), native=payload(stored, 'agy-tool-call-v1'),
                    result_native=payload(result, 'agy-step-v1')), harness='agy')
                self.assertEqual(written.calls(), [('run_command', args)])
                self.assertEqual(written.of(TOOL)[0].get('task_details') is not None, kept)
        edit = nt.EditFileArgs(path='/f', edits=(nt.TextEdit(old_string='a', new_string='b'),))
        rows = (
            (nt.McpCallArgs(server='s', tool='t', arguments={'a': 1}), native('mcp_s_t', a=1, b=2), {'a': 1}),
            (nt.ReadFileArgs(path='/f'), native('read_file', AbsolutePath='/f', StartLine=3), {'AbsolutePath': '/f'}),
            (nt.ReadFileArgs(path='/g'), native('read_file', AbsolutePath='/f'), {'Path': '/g'}),
            (edit, native('edit_file', Path='/f', Edits=[{'Target': 'a', 'Replacement': 'b'}]),
             {'Path': '/f', 'Edits': [{'Target': 'a', 'Replacement': 'b'}]}),
            (edit, native('edit_file', Path='/f', Target='a', Replacement='c', ReplaceAll=True),
             {'Path': '/f', 'Target': 'a', 'Replacement': 'b'}),
        )
        for args, before, after in rows:
            with self.subTest(after=after):
                call = nt.Entry(body=nt.ToolCall(call_id='call', arguments=args, native=payload(before, 'agy-tool-call-v1')),
                                role='assistant')
                self.assertEqual(Written([call], harness='agy').calls()[0][1], after)

    def test_an_edited_result_is_not_overridden(self):
        """The typed entry is the record; a payload that still held the old text would undo an edit to it."""
        native = proto.CortexStep.build(type=TOOL, status=DONE, metadata={
            'tool_call': LS}, generic={'result': {
                'result': ran('kept'), 'step_render_info': {'title': 'Listed'}}})
        for output, title in (('kept', 'Listed'), ('edited', None)):
            with self.subTest(output=output):
                written = Written(pair(nt.ShellArgs(command='ls'), nt.ShellDetail(state='completed', exit_code=0), text(output),
                                       result_native=payload(native, 'agy-step-v1')), harness='agy')
                result = written.of(TOOL)[0].get('generic').get('result')
                self.assertEqual(result.get('result'), ran(output))
                shown = result.get('step_render_info')
                self.assertEqual(shown.get('title') if shown else None, title)
        # A command that never ran is a normal result to Antigravity, and an error in the typed form.
        failed = fmt.build_shell(fmt.Shell('failed', error='no such shell'))
        native = native.replace(generic={'result': {'result': failed}})
        written = Written(pair(nt.ShellArgs(command='ls'), nt.ShellDetail(state='error'), text('no such shell'),
                               result_native=payload(native, 'agy-step-v1')), harness='agy')
        self.assertEqual(written.results(), [fmt.StepText(DONE, failed)])

    def test_payloads_only_antigravity_can_read_come_back(self):
        """Later spawns need a type's compiled configuration, and an unknown tool has no other record of its form."""
        config = proto.Any.build(type_url='type.googleapis.com/exa.cortex.core.tools.DefineSubagent', value=b'\x0a\x01n')
        call = proto.ChatToolCall.build(id='call', name='swarm', arguments_json='{"n":  1}')
        result = proto.CortexStep.build(type=TOOL, status=ERROR, error={'short_error': 'full'}, metadata={'tool_call': call},
                                        generic={'result': {'result': 'odd', 'payload': config}})
        rules = proto.CortexStep.build(type=139, status=DONE, directory_rules={'content': 'Be kind.'})
        prompt_step = proto.CortexStep.build(type=USER, status=DONE, metadata={'source': 4}, user_input={
            'user_response': 'hi', 'items': [{'text': 'hi'}], 'active_user_state': b''})
        defined = pair(nt.DefineAgentTypeArgs(name='n'), nt.DefineAgentTypeDetail(
            outcome='defined', compiled_config=payload(config, 'agy-any-v1')), call_id='define')
        other = pair(nt.OtherToolArgs(name='swarm', native=payload(call, 'agy-tool-call-v1')),
                     nt.OtherToolDetail(outcome='error', native=payload(result, 'agy-step-v1')), text('full'))
        context = nt.Entry(body=nt.SessionContext(kind='rules', opaque=payload(rules, 'agy-step-v1')), role='harness', ref='step-0')
        typed = prompt('hi', native=payload(prompt_step, 'agy-step-v1'), ref='step-1')
        written = Written([context, typed, *defined, *other], harness='agy')
        self.assertEqual(written.steps[0].get('directory_rules').get('content'), 'Be kind.')
        self.assertEqual(written.steps[1].get('user_input').get('active_user_state'), b'')
        define, swarm = written.of(TOOL)
        self.assertEqual(define.get('generic').get('result').get('payload'), config)
        self.assertEqual(swarm.get('generic'), result.get('generic'))
        self.assertEqual((swarm.get('status'), swarm.get('error').get('short_error')), (ERROR, 'full'))
        self.assertEqual(written.of(PLANNER)[1].get('planner_response').get('tool_calls')[0].get('arguments_json'), '{"n":  1}')

    def test_a_checkpoint_is_restored_with_new_positions(self):
        """Its step range names places in the old conversation, which other entries may have moved."""
        stored = proto.CortexStep.build(type=CHECKPOINT, status=DONE, checkpoint={
            'checkpoint_index': 4, 'session_summary': 'Built.', 'included_step_index_start': 90, 'included_step_index_end': 99,
            'conversation_title': 'Build'})
        body = nt.Compaction(summary='Built.', opaque=payload(stored, 'agy-step-v1'), covers=('step-90',), kept=(prompt('old'),))
        written = Written([prompt('go', ref='step-90'), nt.Entry(body=body, ref='step-99')], harness='agy')
        self.assertEqual(written.kinds(), [USER, CHECKPOINT])
        checkpoint = written.of(CHECKPOINT)[0].get('checkpoint')
        self.assertEqual([checkpoint.get(name) for name in (
            'conversation_title', 'checkpoint_index', 'included_step_index_start', 'included_step_index_end')],
            ['Build', None, None, 1])

    def test_a_command_keeps_what_was_attached_to_it(self):
        """The command and its attachments are one Antigravity step but two entries, and only the command names the goal."""
        item = {'item': {'slash_command': {'info': {'name': 'goal', 'model_facing_text': 'Go.', 'type': 1}}}}
        step = proto.CortexStep.build(type=USER, status=DONE, metadata={'source': 4}, user_input={
            'user_response': '/goal ship', 'items': [item, {'text': 'ship'}]})
        image, gone = nt.ImagePart(data=png(2, 2)), nt.ImagePart(path='/gone.png', missing=True)
        for event in (None, 'goal_paused'):
            with self.subTest(event=event):
                facts = dict(role='user', ref='step-0')
                written = Written([
                    nt.Entry(body=nt.UserCommand(name='goal', args='ship', expansion='Go.'), native=payload(step, 'agy-step-v1'),
                             **facts),
                    nt.Entry(body=nt.Prompt(parts=(*text('ship'), image, gone), source='person'), **facts),
                    *([nt.Entry(body=nt.HarnessNote(topic='goal', event=event), role='harness')] if event else [])],
                    harness='agy')
                stored = [each.get('user_input') for each in written.of(USER)]
                self.assertEqual([len(each.get('media')) for each in stored], [1])
                self.assertEqual(len(written.files), 2)
                self.assertEqual(bool(stored[0].get('items')[0].get('item')), event is None)
                self.assertIn(fmt.missing_media_note('/gone.png'), ''.join(each.get('text', '') for each in stored[0].get('items')))
                self.assertEqual(written.lost, ('media that could not be loaded: /gone.png',))

    def test_a_restored_checkpoint_brings_its_images(self):
        """It quotes the person's last prompts with their images, which are files of the old conversation."""
        picture, wire = png(2, 2), proto.WireType.LENGTH_DELIMITED
        old = proto.Media.build(mime_type='image/png', uri=f'file://{HOME}/brain/old/a.png').to_bytes()
        asked = proto.encode_field(1, wire, b'look') + proto.encode_field(2, wire, old)
        told = proto.encode_field(1, wire, b'go on')
        stored = proto.CortexStep.build(type=CHECKPOINT, status=DONE, checkpoint={
            'session_summary': 'Built.', 'captured_user_requests': [asked], 'captured_parent_messages': [told]})
        body = nt.Compaction(summary='Built.', opaque=payload(stored, 'agy-step-v1'), kept=(
            prompt('look', parts=(*text('look'), nt.ImagePart(data=picture))),
            nt.Entry(body=nt.AgentMessage(content=text('go on')), role='harness')))
        written = Written([nt.Entry(body=body, ref='step-9')], harness='agy')
        path, = (path for path in written.files if path.startswith('brain/'))
        self.assertEqual(written.files[path], picture)
        data = written.of(CHECKPOINT)[0].to_bytes()
        self.assertIn(f'file://{HOME}/{path}'.encode(), data)
        self.assertNotIn(b'brain/old', data)
        self.assertIn(told, data)

    def test_a_rewound_request_leaves_every_list_of_a_checkpoint(self):
        """Antigravity can hold what people asked twice, and the second list is read when the first is empty. So a request
        taken out of one only comes back as a live instruction."""
        def captured(*words):
            return [{'text': each} for each in words]
        rows = (  # the stored lists, the requests still live, and the lists to write
            ((), ('old', 'new'), ('new',), ((), ('new',))),
            ((), ('old',), (), ((), ())),
            (('old',), ('old',), (), ((), ())),
            (('old', 'new'), ('old', 'new'), ('new',), (('new',), ('new',))),
            (('one', 'two'), ('a shorter list',), ('one', 'two'), (('one', 'two'), ('a shorter list',))),  # none rewound
        )
        for first, second, live, expected in rows:
            with self.subTest(first=first, second=second, live=live):
                stored = proto.CortexStep.build(type=CHECKPOINT, status=DONE, checkpoint={
                    'session_summary': 'Built.', 'captured_user_requests': captured(*first), 'user_requests': second,
                    'captured_parent_messages': captured('rewound message')})
                message = nt.Entry(body=nt.AgentMessage(content=text('rewound message')), role='harness', abandoned=True)
                kept = (message, *(replace(prompt(each), abandoned=each not in live) for each in first or second))
                body = nt.Compaction(summary='Built.', opaque=payload(stored, 'agy-step-v1'), kept=kept)
                checkpoint = Written([nt.Entry(body=body)], harness='agy').of(CHECKPOINT)[0].get('checkpoint')
                self.assertEqual((tuple(item.get('text') for item in checkpoint.get('captured_user_requests')),
                                  checkpoint.get('user_requests')), expected)
                self.assertFalse(checkpoint.get('captured_parent_messages'))

    def test_an_edited_prompt_source_is_written(self):
        """The stored prompt is put back whole, with who sent it. An edited source that is ignored would let a message from
        mv2 or a harness pass for one a person typed, or the other way round."""
        names = {None: 'person', 0: 'person', 4: 'person', 6: 'mv2', 3: 'harness', 5: 'harness'}  # a stored source, as it reads
        new = {'person': 4, 'mv2': 6, 'harness': 3}
        native = str(UUID(int=1))
        for stored, edit, command in product(names, ('unchanged', None, 'person', 'mv2', 'harness'), (False, True)):
            with self.subTest(stored=stored, edit=edit, command=command):
                items = [{'item': {'slash_command': {'info': {'name': 'review', 'model_facing_text': 'Review it.', 'type': 2}}}},
                         {'text': 'main'}] if command else [{'text': 'hi'}]
                step = proto.CortexStep.build(
                    type=USER, status=DONE, metadata=None if stored is None else {'created_at': {'seconds': 5}, 'source': stored},
                    user_input={'user_response': '/review main' if command else 'hi', 'items': items, 'client_message_id': 'kept'})
                turn, = norm_read.read_normalized_bytes(db.write_database(
                    db.TrajectoryMeta('t', native, 4), [db.StepRow.from_step(0, step)]), native_id=native).transcript.turns
                read, = (entry.body.source for entry in turn.entries if isinstance(entry.body, nt.Prompt))
                self.assertEqual(read, names[stored])
                if edit != 'unchanged':
                    turn = replace(turn, entries=tuple(
                        replace(entry, body=replace(entry.body, source=edit)) if isinstance(entry.body, nt.Prompt) else entry
                        for entry in turn.entries))
                same = edit in ('unchanged', None, names[stored])
                for changed in (False, True):  # the words too, so that the prompt is written anew
                    if changed:
                        turn = replace(turn, entries=tuple(replace(entry, body=replace(entry.body, expansion='Other.')) if isinstance(
                            entry.body, nt.UserCommand) else entry if command else replace(
                                entry, body=replace(entry.body, parts=text('new'))) for entry in turn.entries))
                    written, = Written(turn).of(USER)
                    source = written.get('metadata').get('source')
                    self.assertEqual(written.get('user_input').get('client_message_id', ''), '' if changed else 'kept')
                    if changed:
                        self.assertEqual(source, new[names[stored] if edit == 'unchanged' else edit or 'person'])
                    else:
                        self.assertEqual(source, new[edit] if not same else 4 if stored is None else stored)
        # A goal that is over is written as plain text, from the same sender.
        over = Written([
            nt.Entry(body=nt.UserCommand(name='goal', args='ship', expansion='Go.', model_saw=True), role='user', ref='s'),
            prompt('ship', 'mv2', ref='s'), nt.Entry(body=nt.HarnessNote(topic='goal', event='goal_met'), role='harness')], harness='agy')
        self.assertEqual(over.prompts(), [('/goal ship', 6)])

    def test_goals_antigravity_ended_itself_stay_commands(self):
        """Turned into plain text, a finished goal would lose its command though nothing can start it again."""
        def goal(args):
            item = {'item': {'slash_command': {'info': {'name': 'goal', 'model_facing_text': 'Go.', 'type': 1}}}}
            step = proto.CortexStep.build(type=USER, status=DONE, metadata={'source': 4}, user_input={
                'user_response': f'/goal {args}', 'items': [item, {'text': args}]})
            facts = dict(role='user', ref=args)
            return [nt.Entry(body=nt.UserCommand(name='goal', args=args, expansion='Go.'), native=payload(step, 'agy-step-v1'),
                             **facts), nt.Entry(body=nt.Prompt(parts=text(args), source='person'), **facts)]
        own = nt.Turn(entries=(*goal('one'), *goal('two'), said(fmt.GOAL_COMPLETE)), source_harness='agy')
        open_goal = nt.Turn(entries=tuple(goal('three')), source_harness='agy')
        ended = nt.Turn(entries=tuple(pair(nt.UpdateGoalArgs(status='complete'), nt.UpdateGoalDetail(outcome='ok'))),
                        source_harness='codex')
        written = Written(own, open_goal, ended)
        commands = [bool(step.get('user_input').get('items')[0].get('item')) for step in written.of(USER)]
        self.assertEqual(commands, [True, True, False])
        self.assertEqual([words for words, _ in written.prompts()], ['/goal one', '/goal two', '/goal three'])


class MediaTests(unittest.TestCase):
    def setUp(self):
        isolate(self)

    def prompt(self, *parts, **options):
        written = Written([nt.Entry(body=nt.Prompt(parts=(*text('see'), *parts), source='person'), role='user')], **options)
        step = written.of(USER)[0].get('user_input')
        return written, step.get('user_response'), step.get('media')

    def test_media_within_limits_is_kept_byte_for_byte(self):
        """Antigravity reads media again from the stored path, so the file and the URI must name the same bytes."""
        picture, pdf = png(4, 3), b'%PDF-1.7 data'
        film = nt.FilePart(data=b'0' * (norm_media.MAX_BYTES + 1), mime_type='video/mp4')
        self.assertEqual(len(self.prompt(film)[2]), 1)  # a video may be larger than anything else
        with patch.dict('sys.modules', NO_PILLOW):  # nothing here needs it
            written, words, media = self.prompt(
                nt.ImagePart(data=picture, mime_type='image/jpeg', path='/shots/a b.png'),
                nt.FilePart(data=pdf, name='spec'), nt.ImagePart(data=picture))
        self.assertEqual((words, written.lost), ('see', ()))
        self.assertEqual([item.get('mime_type') for item in media], ['image/png', 'application/pdf', 'image/png'])
        self.assertEqual([item.get('display_name') for item in media], ['a b.png', 'spec', None])
        paths = [item.get('uri').removeprefix(f'file://{HOME}/') for item in media]
        self.assertTrue(all(path.startswith(f'brain/{written.id}/') for path in paths))
        self.assertEqual([written.files[path] for path in paths], [picture, pdf, picture])
        self.assertEqual(len(written.files), 3)  # a repeated image is one file

    def test_media_antigravity_cannot_show_leaves_a_note(self):
        """Left out without a word, the model would answer about an attachment it can't see."""
        big = nt.FilePart(data=b'%PDF' + b'0' * norm_media.MAX_BYTES, mime_type='application/pdf', path='/big.pdf')
        rows = (
            (nt.ImagePart(mime_type='image/png', path='/gone.png', missing=True), fmt.missing_media_note('/gone.png'), 'loaded'),
            (nt.ImagePart(file_id='file-1'), fmt.missing_media_note(None, 'file-1'), 'loaded'),
            (nt.FilePart(data=b'\0\1', mime_type='application/zip', path='/a.zip'),
             fmt.unsupported_media_note('application/zip', '/a.zip'), 'does not take'),
            (big, '"/big.pdf"', 'size limit'),
        )
        for part, note, reason in rows:
            with self.subTest(reason=reason, part=part.path):
                written, words, media = self.prompt(part)
                self.assertIn(note, words)
                self.assertFalse(media)
                self.assertIn(reason, ' '.join(written.lost))

    def fitted(self, data, mime_type=None, **limits):
        """The stored image, its type and size, and what was said about it. None and the report when it was left out."""
        written, _, media = self.prompt(nt.ImagePart(data=data, mime_type=mime_type), settings={'media': limits})
        stored = [value for path, value in written.files.items() if path.startswith('brain/')]
        self.assertEqual(len(stored), len(media))
        return (stored[0], nt.probe_image(stored[0]), written.lost) if stored else (None, None, written.lost)

    @unittest.skipUnless(Image, 'needs Pillow')
    def test_an_image_over_the_limits_is_made_smaller(self):
        """Antigravity refuses one over its limits, so it would be gone, or make the whole request fail."""
        noise = Image.effect_noise((200, 100), 80)
        see_through = noise.convert('RGBA')
        see_through.putalpha(128)
        for name, picture, kind, limits, mime_type in (
                ('too long', noise.convert('RGB'), 'PNG', {'max_side': 50}, 'image/png'),
                ('too many bytes', noise.convert('RGB'), 'PNG', {'max_bytes': 9_000}, 'image/jpeg'),
                ('see-through', see_through, 'PNG', {'max_bytes': 9_000}, 'image/png'),
                ('too many bytes of BMP', noise.convert('RGB'), 'BMP', {'max_bytes': 9_000}, 'image/jpeg')):
            with self.subTest(name):
                out = io.BytesIO()
                picture.save(out, kind)
                data = out.getvalue()
                stored, image, lost = self.fitted(data, f'image/{kind.lower()}', **limits)
                self.assertEqual(image.mime_type, mime_type)
                self.assertLessEqual(max(image.width, image.height), limits.get('max_side', 200))
                self.assertLessEqual(len(stored), limits.get('max_bytes', len(data)))
                self.assertEqual(bool(image.has_alpha), name == 'see-through')
                self.assertEqual(lost, (
                    f'an image was made smaller, from 200 x 100 and {len(data):,} bytes to {image.width} x {image.height} '
                    f'and {len(stored):,} bytes: an attachment',))
                with patch.dict('sys.modules', NO_PILLOW):
                    self.assertEqual(self.fitted(data, f'image/{kind.lower()}', **limits)[::2], (None, (
                        f"media over Antigravity's size limit ({len(data):,} bytes): an attachment",)))

    @unittest.skipUnless(Image, 'needs Pillow')
    def test_a_very_low_byte_limit_is_still_met(self):
        """The shared helper gives up early, and an image it gives up on would be left out though a smaller one fits."""
        for mode, size, kind, limit in (('RGBA', (12, 12), 'PNG', 80), ('RGBA', (40, 40), 'PNG', 150), ('RGB', (9, 60), 'PNG', 90),
                                        ('RGBA', (40, 30), 'WEBP', 80), ('RGB', (40, 30), 'JPEG', 80),
                                        ('RGBA', (500, 300), 'PNG', 1000)):
            with self.subTest(mode=mode, size=size, kind=kind, limit=limit):
                picture = Image.merge(mode, [Image.effect_noise(size, 90) for _ in mode])
                out = io.BytesIO()
                picture.save(out, kind)
                stored, image, _ = self.fitted(out.getvalue(), max_bytes=limit)
                self.assertLessEqual(len(stored), limit)
                self.assertEqual(bool(image.has_alpha), mode == 'RGBA')

    @unittest.skipUnless(Image, 'needs Pillow')
    def test_a_gif_becomes_a_still_png(self):
        """Antigravity turns one that is attached into a PNG, as its models take no GIF. Its own files stay as they are."""
        out = io.BytesIO()
        frames = [Image.new('RGB', (4, 4), color) for color in ('red', 'blue')]
        frames[0].save(out, 'GIF', save_all=True, append_images=frames[1:])
        stored, image, lost = self.fitted(out.getvalue())
        self.assertEqual((image.mime_type, image.width, lost), (
            'image/png', 4, ('a GIF was written as a PNG of its first frame: an attachment',)))
        with Image.open(io.BytesIO(stored)) as still:
            self.assertEqual(still.convert('RGB').getpixel((0, 0)), (255, 0, 0))
        own, _, media = self.prompt(nt.ImagePart(data=out.getvalue()), harness='agy')
        self.assertEqual((media[0].get('mime_type'), own.lost), ('image/gif', ()))

    @unittest.skipUnless(Image, 'needs Pillow')
    def test_a_smaller_photo_is_upright_and_off_the_disk(self):
        """A phone's photo is stored sideways with a note to turn it, and the smaller copy no longer has that note."""
        photo = Image.new('RGB', (40, 20), 'red')
        photo.paste('blue', (20, 0, 40, 20))
        turned = Image.Exif()
        turned[0x0112] = 6  # to be shown turned a quarter clockwise
        for kind in ('JPEG', 'PNG'):
            with self.subTest(kind=kind):
                out = io.BytesIO()
                photo.save(out, kind, exif=turned)
                wrote = AssertionError('wrote to disk')
                with patch('tempfile.mkdtemp', side_effect=wrote), patch('tempfile.mkstemp', side_effect=wrote):
                    stored, image, _ = self.fitted(out.getvalue(), max_side=10)
                self.assertEqual((image.mime_type, image.width, image.height), (f'image/{kind.lower()}', 5, 10))
                with Image.open(io.BytesIO(stored)) as small:
                    red, _, blue = small.convert('RGB').getpixel((2, 1))
                self.assertGreater(red, blue)
                # One within the limits keeps its bytes, and with them its note.
                self.assertEqual(self.fitted(out.getvalue())[::2], (out.getvalue(), ()))

    def test_a_damaged_image_leaves_a_note(self):
        """One image that can't be decoded makes every later request of the conversation fail."""
        damaged = (('image/png', b'not a png'), ('image/jpg', b'\xff\xd8junk'), ('image/gif', b'GIF89a'),
                   ('image/webp', b'RIFF\0\0\0\0WEBP'), ('image/bmp', b'no'), ('image/tiff', b'II'), ('image/x-icon', b'\0'))
        for (mime_type, data), modules in product(damaged, ({}, NO_PILLOW)):  # with Pillow, and without it
            with self.subTest(mime_type=mime_type, pillow=not modules), patch.dict('sys.modules', modules):
                written, words, media = self.prompt(nt.ImagePart(data=data, mime_type=mime_type, path='/x'))
                self.assertFalse(media)
                self.assertIn(fmt.missing_media_note('/x'), words)
                self.assertIn('a damaged image', written.lost[0])
        for mime_type, data in (('image/jpg', png(2, 2)), ('image/bmp', b'BM..'), ('image/heic', b'....ftypheic')):
            with self.subTest(kept=mime_type):
                written, _, media = self.prompt(nt.ImagePart(data=data, mime_type=mime_type))
                self.assertEqual((len(media), written.lost), (1, ()))

    def test_antigravity_s_own_results_point_to_the_new_files(self):
        """A path into the old conversation stops working when that one is deleted, and takes the image with it."""
        picture, old = png(2, 2), f'{HOME}/brain/old/cat.png'
        for name, args, detail, said_text in (
                ('swarm', nt.OtherToolArgs, nt.OtherToolDetail, 'odd'),
                ('generate_image', nt.GenerateImageArgs, nt.GenerateImageDetail, f'Generated image is saved at {old}.')):
            call = proto.ChatToolCall.build(id='call', name=name, arguments_json='{"Prompt":"cat"}')
            config = proto.Any.build(type_url='type.googleapis.com/x', value=b'kept')
            result = proto.CortexStep.build(type=TOOL, status=DONE, metadata={'tool_call': call}, generic={'result': {
                'result': said_text, 'media': [{'mime_type': 'image/png', 'uri': f'file://{old}'}], 'payload': config}})
            if name == 'swarm':
                args, detail = args(name=name, native=payload(call, 'agy-tool-call-v1')), detail(
                    outcome='ok', native=payload(result, 'agy-step-v1'))
                natives, content = {}, text('odd')
            else:
                args, detail = args(prompt='cat'), detail(outcome='ok', saved_paths=(old,))
                natives = dict(native=payload(call, 'agy-tool-call-v1'), result_native=payload(result, 'agy-step-v1'))
                content = ()
            for part in (nt.ImagePart(data=picture, path=old), nt.ImagePart(path=old, missing=True)):
                with self.subTest(tool=name, missing=part.missing):
                    written = Written(pair(args, detail, (*content, part), **natives), harness='agy')
                    stored = written.of(TOOL)[0].get('generic').get('result')
                    paths = [path for path in written.files if path.startswith('brain/')]
                    self.assertEqual([media.get('uri') for media in stored.get('media')], [f'file://{HOME}/{path}' for path in paths])
                    self.assertEqual(len(paths), 0 if part.missing else 1)
                    if part.missing:
                        self.assertIn(fmt.missing_media_note(old), stored.get('result'))
                        self.assertEqual(written.lost, (f'media that could not be loaded: {old}',))
                    else:
                        self.assertEqual(stored.get('result'), said_text.replace(old, f'{HOME}/{paths[0]}'))
                        self.assertEqual((stored.get('payload'), written.lost), (config, ()))

    @unittest.skipUnless(Image, 'needs Pillow')
    def test_an_image_cut_short_leaves_a_note(self):
        """Its header is fine, so only decoding it shows the damage, and then every later request fails on it."""
        picture = Image.effect_noise((60, 40), 60).convert('RGB')

        def stored(data, mime_type):
            written, _, media = self.prompt(nt.ImagePart(data=data, mime_type=mime_type))
            self.assertEqual(not media, any('a damaged image' in lost for lost in written.lost))
            return [data] == [value for path, value in written.files.items() if path.startswith('brain/')]
        for kind, seen_without_pillow in (('PNG', True), ('JPEG', True), ('WEBP', True), ('TIFF', False)):
            out = io.BytesIO()
            picture.save(out, kind)
            whole, mime_type = out.getvalue(), f'image/{kind.lower()}'
            half = whole[:len(whole) // 2]
            if kind != 'TIFF':  # whose size isn't read
                self.assertIsNotNone(nt.probe_image(half))
            with self.subTest(kind=kind):
                self.assertTrue(stored(whole, mime_type))
                self.assertFalse(stored(half, mime_type))
                self.assertFalse(stored(whole[:-1], mime_type))
            with self.subTest(kind=kind, pillow=False), patch.dict('sys.modules', NO_PILLOW):
                self.assertTrue(stored(whole, mime_type))
                self.assertEqual(stored(whole[:-1], mime_type), not seen_without_pillow)

    def test_a_generated_image_is_stored_with_its_path(self):
        """The result names the file, so a path in the old harness's folder would point at nothing."""
        picture = png(2, 2)
        written = Written(pair(nt.GenerateImageArgs(prompt='cat'), nt.GenerateImageDetail(outcome='ok'),
                               (nt.ImagePart(data=picture, mime_type='image/png'),)), harness='codex')
        path, = (path for path in written.files if path.startswith('brain/'))
        self.assertEqual(written.results()[0].result, f'Generated image is saved at {HOME}/{path}.')
        self.assertEqual(written.of(TOOL)[0].get('generic').get('result').get('media')[0].get('uri'), f'file://{HOME}/{path}')

    def test_written_boundary_names_preamble_and_split_turns_with_turn_ref(self):
        """Each written link must record the target Antigravity turn ID, including preambles and split source turns."""
        preamble = nt.Turn(id='src-pre', kind='preamble', source='harness', source_harness='codex', entries=(
            nt.Entry(body=nt.HarnessNote(content=text('before first turn'), topic='system'), role='harness',
                     at='2026-12-13T10:00:00Z'),
        ))
        split = nt.Turn(id='src-split', kind='prompt', source='person', source_harness='codex', entries=(
            nt.Entry(body=nt.Prompt(parts=text('part one'), source='person'), role='user', at='2026-12-13T10:00:01Z'),
            nt.Entry(body=nt.Text(parts=text('reply one')), role='assistant', at='2026-12-13T10:00:02Z'),
            nt.Entry(body=nt.Prompt(parts=text('part two'), source='person'), role='user', at='2026-12-13T10:00:03Z'),
            nt.Entry(body=nt.Text(parts=text('reply two')), role='assistant', at='2026-12-13T10:00:04Z'),
        ))
        written = Written(preamble, split)
        self.assertEqual(
            [(link.native_row.split(':', 1)[1], link.turn_ref, link.turn_kind) for link in written.session.written.rows],
            [('step-0', 'preamble', 'preamble'), ('step-1', 'step-1', 'prompt'), ('step-2', 'step-1', 'prompt'),
             ('step-3', 'step-3', 'prompt'), ('step-4', 'step-3', 'prompt')],
        )
        self.assertEqual(written.session.written.preamble_started_at, '2026-12-13T10:00:00Z')


if __name__ == '__main__':
    unittest.main()
