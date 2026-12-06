"""Claude's part of `mv2 answer`: the prompts the mod publishes, answer checks and outcomes from Claude's own stored
rows, with no Claude session."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from multiverse import harnesses
from multiverse.harnesses.claude import BRIDGE, checked_version
from multiverse.harnesses.types import NativeEndpoint, NativeResult, PromptAnswer, PromptOutcomeQuery, SessionHandle
from multiverse.store import read, write
from test_multiverse import BaseTest

TOKEN = '0123456789abcdef0123456789abcdef'
CALL = 'toolu_01Abc'
QUESTIONS = [
    {'id': 'Which colour?', 'header': 'Colour', 'question': 'Which colour?', 'options': [['Blue', ''], ['Red', '']], 'multiple': False, 'free_text': True},
    {'id': 'Which fruits?', 'header': 'Fruit', 'question': 'Which fruits?', 'options': [['Apple', ''], ['Plum', '']], 'multiple': True, 'free_text': True}]


def iso(seconds_ago=0):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat().replace('+00:00', 'Z')


class ClaudePromptsTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.socket = str(self.work / 'inbox.sock')
        self.config = self.work / 'claude-config'
        self.agent_dir = self.work / 'agent'
        (self.agent_dir / 'claude-prompts').mkdir(parents=True)
        (self.agent_dir / 'properties.json').write_text(json.dumps({'name': 'a1'}))
        self.enterContext(patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.config)}))
        self.enterContext(patch('multiverse.harnesses.claude.claude_version', return_value=(2, 1, 319)))
        path = self.root / 'harnesses/claude/harness.json'
        config = read(path)
        config['settings']['inbox_bridge'] = True
        write(path, config)
        self.adapter = harnesses.load(self.root, 'claude')
        digest = hashlib.sha256(os.path.abspath(self.socket).encode()).hexdigest()
        (self.config / 'sessions').mkdir(parents=True)
        (self.config / 'sessions' / f'4242.{digest}.key').write_text(json.dumps({'peerToken': TOKEN}))
        self.native = str(uuid4())
        self.transcript = self.config / 'projects' / 'p' / f'{self.native}.jsonl'
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text('')

    def session(self, bridge=BRIDGE, status='waiting', launch='launch-1'):
        return SessionHandle('agent', 'claude', str(self.work), launch_id=launch, native_id=self.native, state='running',
                             endpoint=NativeEndpoint('unix-lines', self.socket), bridge=bridge, status=status,
                             session_file=str(self.agent_dir / 'session.jsonl'), home=str(self.config))

    def publish(self, **fields):
        """A prompt as the mod publishes it (hooks/prompts.ts)."""
        id = fields.pop('id', str(uuid4()))
        record = {'schema': 1, 'id': id, 'instance': 'i', 'launch': 'launch-1', 'session': self.native, 'claude': checked_version(),
                  'tool_use_id': CALL, 'kind': 'permission', 'tool': 'Bash', 'asked_at': iso(), 'summary': 'touch /tmp/x/a',
                  'detail': {'input': {'command': 'touch /tmp/x/a'}, 'reason': 'needs approval'},
                  'choices': [{'id': 'allow', 'label': 'Allow once', 'saves_rule': False, 'takes_message': False},
                              {'id': 'allow_always', 'label': 'Allow, and also allow Bash(touch:*), saved', 'saves_rule': True, 'takes_message': False},
                              {'id': 'deny', 'label': 'Deny; the agent carries on', 'saves_rule': False, 'takes_message': True}],
                  'questions': [], 'answerable': True, 'reason': None, 'subagent': None,
                  'transcript': {'path': str(self.transcript), 'offset': 0}, **fields}
        (self.agent_dir / 'claude-prompts' / f'{id}.json').write_text(json.dumps(record))
        return id

    def end(self, id, **fields):
        record = {'schema': 1, 'id': id, 'kind': 'permission', 'tool_use_id': CALL,
                  'transcript': {'path': str(self.transcript), 'offset': 0}, 'at': iso(), **fields}
        (self.agent_dir / 'claude-prompts' / f'{id}.end.json').write_text(json.dumps(record))

    def rows(self, *rows):
        self.transcript.write_text(''.join(json.dumps(r) + '\n' for r in rows))

    def test_only_the_open_prompts_of_this_launch_and_conversation_are_listed(self):
        """A prompt from an earlier launch, another conversation (after /clear) or one that ended must never be
        answerable: an answer to it would wait for a hook that no longer holds it. An unchecked Claude Code version
        is listed for the person but not answerable, since its answer path hasn't been checked live."""
        current = self.publish()
        older = self.publish(launch='launch-0')
        cleared = self.publish(session=str(uuid4()))
        ended = self.publish()
        self.end(ended, how='closed', cause='person')
        newer = self.publish(claude='2.1.999', asked_at=iso(-1))
        listed = self.adapter.waiting_prompts(self.session())
        self.assertEqual(listed.state, 'ok')
        prompts = {p['id']: p for p in listed.value['prompts']}
        self.assertEqual(set(prompts), {current, newer})
        self.assertNotIn(older, prompts)
        self.assertNotIn(cleared, prompts)
        self.assertTrue(prompts[current]['answerable'])
        # An older mod publishes no meanings: none is guessed.
        self.assertEqual(prompts[current]['choices'][1], {'id': 'allow_always', 'label': 'Allow, and also allow Bash(touch:*), saved',
                                                         'saves_rule': True, 'takes_message': False, 'meaning': None, 'short': None})
        self.assertFalse(prompts[newer]['answerable'])
        self.assertIn("aren't checked on Claude Code 2.1.999", prompts[newer]['reason'])
        self.assertEqual(listed.value['coverage'], 'complete')

    def test_coverage_and_which_launches_publish_prompts(self):
        """A waiting agent with nothing published must read as unknown, not as 'no prompt': the person would look
        elsewhere while it waits. A mod older than v4 publishes nothing, and says how to get the current one."""
        empty = self.adapter.waiting_prompts(self.session())
        self.assertEqual((empty.value['coverage'], empty.value['prompts']), ('unknown', []))
        self.assertIn('published no prompt', empty.value['reason'])
        self.assertEqual(self.adapter.waiting_prompts(self.session(status='working')).value['coverage'], 'complete')
        older = self.adapter.waiting_prompts(self.session(bridge='claude-mod-v3'))
        self.assertEqual(older.state, 'unavailable')
        self.assertIn('mv2 kill a1, then mv2 resume a1', older.reason)
        self.assertEqual(self.adapter.capabilities(self.session(bridge='claude-mod-v3'))['answer'].state, 'unavailable')
        self.assertEqual(self.adapter.capabilities(self.session())['answer'].state, 'supported')
        # A v3 mod still runs mv2 slash: the new bridge name must not take it away.
        self.assertEqual(self.adapter.capabilities(self.session(bridge='claude-mod-v3'))['slash'].state, 'supported')

    def test_listed_only_terminal_choice_uses_the_closed_receipt_after_stop(self):
        """A terminal pick can be lost after the agent stops, even though Claude still proves it in the receipt."""
        from multiverse.runtime import native, prompts
        session = self.session()
        executor = native.NativeExecutor(session.workspace, properties={'name': 'a1'})
        executor.check_session = Mock()
        with patch.object(prompts.agents, 'directory', return_value=self.agent_dir), \
                patch.object(native, 'context', return_value=(self.agent_dir, self.adapter, session, executor)), \
                patch.object(native, 'observe', return_value={'live': 'alive'}) as observe:
            for choice, label, short, decision, content, extra, answer_fields in (
                    ('allow', 'Allow this call', 'Allow once',
                     {'decision': 'accept', 'source': 'user_temporary', 'grantScope': 'once'},
                     'ok', {}, {}),
                    ('deny', 'Deny and keep going', 'Deny', {'decision': 'reject', 'source': 'user_reject'},
                     "The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a "
                     "file edit, the new_string was NOT written to the file). To tell you how to proceed, the user "
                     "said:\nuse another name", {'toolDenialKind': 'user-rejected'}, {'message': 'use another name'})):
                with self.subTest(choice=choice):
                    observe.return_value = {'live': 'alive'}
                    choices = [{'id': choice, 'label': label, 'meaning': choice, 'saves_rule': False,
                                'takes_message': choice == 'deny'}]
                    id = self.publish(choices=choices)
                    listed = self.adapter.waiting_prompts(session)
                    self.assertEqual([prompt['id'] for prompt in listed.value['prompts']], [id])
                    (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()
                    self.end(id, launch=session.launch_id, session=self.native, how='closed', cause='resolved',
                             choices=choices, questions=[])
                    self.rows({'type': 'user', 'sessionId': self.native, 'permissionDecision': decision, **extra,
                               'message': {'role': 'user', 'content': [
                                   {'type': 'tool_result', 'tool_use_id': CALL, 'content': content}]}})
                    expected = {'choice': {'id': choice, 'label': label, 'short': short, 'meaning': choice},
                                **answer_fields}
                    for live in ('alive', 'stopped'):
                        with self.subTest(live=live):
                            observe.return_value = {'live': live}
                            outcome = prompts.result(self.root, 'agent', id)
                            self.assertEqual((outcome.state, outcome.by), ('person', {'kind': 'person'}))
                            self.assertEqual(outcome.answer, expected)
                            self.assertEqual(outcome.person_answer, expected)
                    for scope in ({'launch': 'older-launch', 'session': self.native},
                                  {'launch': session.launch_id, 'session': str(uuid4())}):
                        with self.subTest(unproved_scope=scope):
                            self.end(id, **scope, how='closed', cause='resolved', choices=choices, questions=[])
                            outcome = prompts.result(self.root, 'agent', id)
                            self.assertEqual((outcome.state, outcome.cause, outcome.answer), ('gone', 'stopped', None))
                    refused = prompts.answer(self.root, 'agent', id, choice=choice, wait=False)
                    self.assertEqual((refused.state, refused.cause), ('gone', 'stopped'))
                    self.assertFalse((self.agent_dir / 'prompts').exists())  # mv2 never reserved an answer

    def test_a_persons_own_terminal_choice_keeps_its_meaning(self):
        """Claude's dialogs have choices mv2 can't offer (auto mode, a plan approved into a mode, a question's "Chat
        about this", a form's buttons) and store several of them alike, so the modes the mod recorded and Claude's
        fixed words tell them apart. Each is reported with its meaning, which core keeps, or with no choice where
        nothing tells. A wrong one goes unnoticed: the outcome still says the person answered."""
        from multiverse.runtime import prompts as core
        from multiverse.harnesses.claude import AUTO_MODE, CHAT, FORM_ANSWERS
        result = lambda content='ok', **extra: {'type': 'user', 'message': {'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': CALL, 'content': content}]}, **extra}
        # As Claude 2.1.332 stored each answer in the scratch runs (request 6).
        allowed = lambda **scope: result(permissionDecision={'decision': 'accept', 'source': 'user_temporary', **scope})
        session, permanent = allowed(grantScope='session'), result(permissionDecision={'decision': 'accept', 'source': 'user_permanent'})
        chat = ("The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file edit, "
                "the new_string was NOT written to the file). To tell you how to proceed, the user said:\nThe user wants to "
                "clarify these questions.\n    This means they may have additional information, context or questions for you.")
        stop = ("The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file edit, "
                "the new_string was NOT written to the file). STOP what you are doing and wait for the user to tell you how to proceed.")
        offer = lambda *ids: [{'id': i, 'label': i, 'saves_rule': i.startswith('allow_always'), 'takes_message': i == 'deny'} for i in ids]
        bash, write = offer('allow', 'allow_always', 'deny'), offer('allow', 'allow_session', 'deny')
        both = offer('allow', 'allow_session', 'allow_session_2', 'deny')
        plan = {'kind': 'plan', 'choices': offer('allow', 'deny'), 'mode_before': 'plan'}
        approve_auto = {'choice': 'approve_auto', 'label': 'Yes, and use auto mode', 'meaning': 'approve_plan'}
        form = {'kind': 'form', 'tool_use_id': None, 'transcript': None, 'how': 'closed', 'cause': 'person'}
        modes = lambda before, after, **switches: {'modes': switches, 'mode_before': before, 'mode_after': after}
        # A call that drew its progress (the mod ends its prompt with cause person then) ran long enough for the person
        # to change the mode themselves, as can a tool that may run silently: a changed mode pins nothing there.
        slow = {'tool': 'Bash', 'how': 'closed', 'cause': 'person'}
        changed = 'mv2 can\'t tell which of its choices, since the permission mode changed while the call ran'
        for label, end, rows, expected in (
                ('a quick command switched to auto mode, which Claude never offers plugins',
                 {'tool': 'Bash', 'choices': bash, **modes('default', 'auto')}, [session], AUTO_MODE),
                ('the accept-edits suggestion on a write', {'tool': 'Write', 'choices': write, **modes('default', 'acceptEdits', allow_session='acceptEdits')},
                 [session], {'choice': 'allow_session'}),
                ('a session rule beside a mode switch: the rule', {'tool': 'Bash', 'choices': both, **modes('default', 'default', allow_session_2='acceptEdits')},
                 [session], {'choice': 'allow_session'}),
                ('a session rule beside a mode switch: the switch', {'tool': 'Bash', 'choices': both, **modes('default', 'acceptEdits', allow_session_2='acceptEdits')},
                 [session], {'choice': 'allow_session_2'}),
                ('a slow command: a rule, then the person switched to accept edits while it ran',
                 {**slow, 'choices': both, **modes('default', 'acceptEdits', allow_session_2='acceptEdits')}, [session], {}),
                ('a slow command switched to auto mode, or a rule and then auto mode while it ran',
                 {**slow, 'choices': bash, **modes('default', 'auto')}, [session], {}),
                ('a slow command whose mode stayed: the rule', {**slow, 'choices': both, **modes('default', 'default', allow_session_2='acceptEdits')},
                 [session], {'choice': 'allow_session'}),
                ('an MCP tool, which may run silently, with a mode change',
                 {'tool': 'mcp__docs__fetch', 'choices': both, **modes('default', 'acceptEdits', allow_session_2='acceptEdits')}, [session], {}),
                ('two session rules', {'choices': both, **modes('default', 'default')}, [session], {}),
                ('a session allow with no mode after (the mod could not add it)', {'choices': write, 'modes': {}, 'mode_before': 'default'},
                 [session], {}),
                ("don't ask again, one saved rule offered", {'choices': bash}, [permanent], {'choice': 'allow_always'}),
                ('a plan approved, edits then asked for (mv2\'s own approval)', {**plan, 'mode_after': 'default'}, [session], {'choice': 'allow'}),
                ('a plan approved into auto mode, or with feedback by Shift+Tab', {**plan, 'mode_after': 'auto'}, [session], approve_auto),
                ('a plan approved, no mode after', plan, [session], {}),
                # Claude stores its stop alike everywhere; the label says what the person did on that prompt.
                ('a question cancelled with Esc', {'kind': 'question', 'questions': QUESTIONS},
                 [result(stop, toolDenialKind='user-rejected')],
                 {'choice': 'stop', 'label': 'Cancelled with Esc (the turn stopped)', 'meaning': 'stop'}),
                ('a plan stopped with Esc', plan, [result(stop, toolDenialKind='user-rejected')],
                 {'choice': 'stop', 'label': 'Esc, or no change given (the turn stopped)', 'meaning': 'stop'}),
                ('a question: Chat about this', {'kind': 'question', 'questions': QUESTIONS},
                 [result(chat, permissionDecision={'decision': 'reject', 'source': 'user_reject'}, toolDenialKind='user-rejected')], CHAT),
                ('a form submitted', {**form, 'action': 'accept'}, [], FORM_ANSWERS['accept']),
                ('a form declined', {**form, 'action': 'decline'}, [], FORM_ANSWERS['decline']),
                ('a form cancelled with Esc', {**form, 'action': 'cancel'}, [], FORM_ANSWERS['cancel']),
                ('a form whose action is unknown', form, [], None)):
            with self.subTest(label):
                id = self.publish()
                (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()
                self.end(id, **{'how': 'closed', 'cause': 'resolved', **end})
                self.rows(*rows)
                reply = self.adapter.prompt_outcome(self.session(), PromptAnswer(id=id))
                self.assertEqual((reply.value['state'], reply.value['person_answer']), ('person', expected))
                if expected == {}:
                    self.assertEqual(changed in reply.value['reason'], end.get('mode_after') not in (None, end.get('mode_before'))
                                     and end.get('kind') != 'plan', reply.value['reason'])
                if expected and 'meaning' in expected:  # Claude's own choice: core keeps it with its meaning
                    listed = [c['id'] for c in end.get('choices', [])]
                    kept = core._safe_person(expected, {'choices': listed, 'choice_labels': {}, 'message_choices': []})
                    short = expected.get('short') or core.PROMPT_CHOICE_LABELS[expected['meaning']]
                    self.assertEqual(kept.get('choice'), {'id': expected['choice'], 'label': expected['label'],
                                                          'short': short, 'meaning': expected['meaning']})

    def test_a_persons_pick_is_read_only_where_claude_stored_it_and_waited_for_until_then(self):
        """A person's pick on a prompt mv2 only listed is proved by the stored result of the prompt's own call: for a
        subagent's prompt that is in the subagent's own transcript, beside the conversation's, and a long call the
        person allowed has none until it finishes. Read from the wrong file, or settled before the row exists, the
        pick is lost for good, since core keeps a settled outcome: unnoticed, since it still says the person answered."""
        result = lambda **extra: {'type': 'user', 'message': {'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': CALL, 'content': 'ok'}]}, **extra}
        allowed = result(permissionDecision={'decision': 'accept', 'source': 'user_temporary', 'grantScope': 'once'})
        called = {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': CALL, 'name': 'Bash'}]}}
        agent = 'a141ed18c874ac4b0'
        own = self.transcript.parent / self.native / 'subagents' / f'agent-{agent}.jsonl'
        offered = [{'id': 'allow', 'label': 'Allow once', 'saves_rule': False, 'takes_message': False}]

        def outcome(end, session=None):
            id = self.publish()
            (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()
            self.end(id, **{'how': 'closed', 'launch': 'launch-1', 'session': self.native, 'choices': offered, **end})
            return self.adapter.prompt_outcome(session or self.session(), PromptAnswer(id=id)).value

        with self.subTest("a subagent's pick, from its own transcript"):
            own.parent.mkdir(parents=True, exist_ok=True)
            own.write_text(json.dumps({**allowed, 'sessionId': self.native, 'agentId': agent, 'isSidechain': True}) + '\n')
            self.rows()
            value = outcome({'cause': 'resolved', 'subagent': agent, 'subagent_offset': 0})
            self.assertEqual((value['state'], value['person_answer']), ('person', {'choice': 'allow'}))
        with self.subTest("a subagent's pick in the conversation's own file proves nothing"):
            own.write_text('')
            self.rows(allowed)
            value = outcome({'cause': 'resolved', 'subagent': agent, 'subagent_offset': 0})
            self.assertEqual((value['state'], value.get('person_answer')), ('gone', None))
        with self.subTest("another agent's row in a subagent's file"):
            own.write_text(json.dumps({**allowed, 'sessionId': self.native, 'agentId': 'someone-else'}) + '\n')
            self.rows()
            value = outcome({'cause': 'resolved', 'subagent': agent, 'subagent_offset': 0})
            self.assertEqual((value['state'], value.get('cause')), ('unknown', 'contradicted'))
        with self.subTest('a long call the person allowed: its pick is to come, then read'):
            self.rows(called)
            value = outcome({'cause': 'person'})
            self.assertEqual((value['state'], value.get('cause'), value['person_answer']), ('person', 'choice_pending', None))
            self.assertIn("read once Claude stores the call's result", value['reason'])
            self.rows(called, allowed)
            value = outcome({'cause': 'person'})
            self.assertEqual((value['state'], value.get('cause'), value['person_answer']), ('person', 'person', {'choice': 'allow'}))
        with self.subTest('through core: the pick to come is read again, then kept with its meaning'):
            from multiverse.runtime import prompts as core
            id = self.publish()
            (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()
            self.end(id, how='closed', cause='person', launch='launch-1', session=self.native,
                     choices=[{**offered[0], 'meaning': 'allow'}])
            read = lambda: self.adapter.prompt_outcome(self.session(), PromptAnswer(id=id))
            self.rows(called)
            reply = read()
            pending = core._outcome(id, reply, core._closed_schema(id, reply))
            self.assertEqual((pending.state, pending.cause, pending.person_answer, core._final(pending)),
                             ('person', 'choice_pending', None, False))
            self.rows(called, allowed)
            reply = read()
            settled = core._outcome(id, reply, core._closed_schema(id, reply))
            self.assertEqual((settled.state, settled.cause, core._final(settled)), ('person', 'person', True))
            self.assertEqual(settled.person_answer['choice'], {'id': 'allow', 'label': 'Allow once', 'short': 'Allow once', 'meaning': 'allow'})
        with self.subTest("its launch ended before the result was stored: the pick can't be read"):
            self.rows(called)
            value = outcome({'cause': 'person'}, session=replace(self.session(), launch_id='launch-2'))
            self.assertEqual((value['state'], value.get('cause'), value['person_answer']), ('person', 'person', None))
            self.assertIn("couldn't be read", value['reason'])

    def test_an_answer_is_checked_before_core_writes_it(self):
        """An answer the mod would refuse must be refused before it is written: core writes one answer per prompt,
        so a bad one would use up the prompt's only answer. A rule saved to the person's settings is the person's."""
        permission = self.publish()
        question = self.publish(kind='question', tool='AskUserQuestion', choices=[], questions=QUESTIONS)
        both = {'Which colour?': ('Blue',), 'Which fruits?': ('Apple', 'Plum')}
        cases = [
            ('an unoffered choice', PromptAnswer(id=permission, choice='allow_session'), 'not offered'),
            ("a plugin's saved rule", PromptAnswer(id=permission, choice='allow_always'), 'only the person'),
            ('a message where none is taken', PromptAnswer(id=permission, choice='allow', message='hi'), 'takes no message'),
            ('a question left out', PromptAnswer(id=question, answers={'Which colour?': ('Blue',)}), 'every question'),
            ('two answers for one', PromptAnswer(id=question, answers={**both, 'Which colour?': ('Blue', 'Red')}), 'one answer'),
            ('a choice for questions', PromptAnswer(id=question, choice='allow', answers=both), 'per question'),
            ('a closed prompt', PromptAnswer(id=str(uuid4()), choice='allow'), 'no longer open'),
        ]
        executor = Mock()
        for label, answer, reason in cases:
            with self.subTest(label):
                reply = self.adapter.answer_prompt(self.session(), answer, executor)
                self.assertNotEqual(reply.state, 'ok')
                self.assertIn(reason, reply.reason)
        executor.write_prompt_answer.assert_not_called()
        executor.write_prompt_answer.return_value = NativeResult('pending', value={'state': 'submitted'})
        for answer in (PromptAnswer(id=permission, choice='allow_always', allow_rule=True), PromptAnswer(id=question, answers=both)):
            self.assertEqual(self.adapter.answer_prompt(self.session(), answer, executor).state, 'pending')
        self.assertEqual(executor.write_prompt_answer.call_count, 2)

    def test_the_outcome_comes_from_what_claude_stored(self):
        """Claude runs the hook beside its dialog and the first answer wins, so only its stored rows say which took:
        its decision row when mv2's answer did, the person's accept or rejection on the call's result when they
        answered first. Reporting 'answered' on the mod's word alone would be wrong whenever the person was quicker, and
        a decision row proves only which call: rows that disagree with the answer mv2 sent, or with each other, stay
        unknown."""
        result = lambda content='ok', **extra: {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': CALL, 'content': content}]}, **extra}
        # Claude 2.1.330's words for a refusal in the call's result, and the note a flag of its may add.
        rejected = ("The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file edit, "
                    "the new_string was NOT written to the file). ")
        note = ("\n\nNote: The user's next message may contain a correction or preference. Pay close attention \u2014 if they "
                "explain what went wrong or how they'd prefer you to work, consider saving that to memory for future sessions.")
        plain_no = rejected + 'STOP what you are doing and wait for the user to tell you how to proceed.' + note
        typed = rejected + 'To tell you how to proceed, the user said:\nuse a different file name\nand say why'
        stopped = {'choice': 'stop', 'label': 'No, or Esc (the turn stopped)', 'meaning': 'stop'}
        decision = lambda verdict, **extra: {'type': 'attachment', 'attachment': {'type': 'hook_permission_decision', 'decision': verdict,
                                                                                  'toolUseID': CALL}, **extra}
        decided = decision('allow')
        cases = [
            ('mv2 answered', {'how': 'sent', 'choice': 'allow_always', 'saved_rule': True},
             [decided, result(permissionDecision={'decision': 'accept', 'source': 'hook'})], {'state': 'answered', 'saved_rule': True}),
            ("mv2's refusal took", {'how': 'sent', 'choice': 'deny'}, [decision('deny')], {'state': 'answered'}),
            ("mv2's answers to questions took", {'how': 'sent', 'choice': None, 'kind': 'question'}, [decided], {'state': 'answered'}),
            ('a decision other than the one sent', {'how': 'sent', 'choice': 'deny', 'at': iso(60)}, [decided],
             {'state': 'unknown', 'cause': 'contradicted'}),
            ('two decisions for one call', {'how': 'sent', 'choice': 'allow'},
             [decided, result(permissionDecision={'decision': 'reject', 'source': 'hook'})], {'state': 'unknown', 'cause': 'contradicted'}),
            ("a decision outside Claude's words", {'how': 'sent', 'choice': 'allow'}, [decision('maybe')],
             {'state': 'unknown', 'cause': 'contradicted'}),
            ("another conversation's row in the file", {'how': 'sent', 'choice': 'allow'}, [decision('allow', sessionId=str(uuid4()))],
             {'state': 'unknown', 'cause': 'contradicted'}),
            # An explicit null names no conversation; only a row without the field is taken as this one's.
            ('a row naming no conversation', {'how': 'sent', 'choice': 'allow'}, [decision('allow', sessionId=None)],
             {'state': 'unknown', 'cause': 'contradicted'}),
            ("a row naming this conversation", {'how': 'sent', 'choice': 'allow'}, [decision('allow', sessionId=self.native)],
             {'state': 'answered'}),
            ('the person allowed it first', {'how': 'sent'}, [result(permissionDecision={'decision': 'accept', 'source': 'user_temporary', 'grantScope': 'once'})],
             {'state': 'person', 'person_answer': {'choice': 'allow'}}),
            # Claude stores only the scope: with no modes recorded, which session-scoped choice it was can't be told.
            ('the person allowed it for the session', {'how': 'closed', 'cause': 'resolved'},
             [result(permissionDecision={'decision': 'accept', 'source': 'user_temporary', 'grantScope': 'session'})],
             {'state': 'person', 'person_answer': {}}),
            # A plain No stops the turn, which mv2's deny doesn't: the answer is Claude's own stop, not mv2's deny.
            ('the person refused it with a plain No', {'how': 'closed', 'cause': 'resolved'},
             [result(plain_no, toolDenialKind='user-rejected')], {'state': 'person', 'person_answer': stopped}),
            # Esc on Claude's dialog, as 2.1.319 stores it: no permission decision, only the rejection.
            ('Esc on the dialog', {'how': 'closed', 'cause': 'resolved'}, [result(plain_no, toolDenialKind='user-rejected')],
             {'state': 'person', 'person_answer': stopped}),
            # A No with text typed after Tab: the agent carries on with that text, so it is mv2's deny and its message,
            # with or without the note.
            ('the person refused it and typed how to proceed', {'how': 'closed', 'cause': 'resolved'},
             [result(typed + note, permissionDecision={'decision': 'reject', 'source': 'user_reject'}, toolDenialKind='user-rejected')],
             {'state': 'person', 'person_answer': {'choice': 'deny', 'message': 'use a different file name\nand say why'}}),
            ('typed how to proceed, no note', {'how': 'closed', 'cause': 'resolved'},
             [result([{'type': 'text', 'text': typed}], permissionDecision={'decision': 'reject', 'source': 'user_reject'},
                     toolDenialKind='user-rejected')],
             {'state': 'person', 'person_answer': {'choice': 'deny', 'message': 'use a different file name\nand say why'}}),
            ("a refusal in words mv2 doesn't know", {'how': 'closed', 'cause': 'resolved'},
             [result(permissionDecision={'decision': 'reject', 'source': 'user_reject'}, toolDenialKind='user-rejected')],
             {'state': 'person', 'person_answer': {'choice': 'deny'}}),
            # Claude joins a multi-select's labels with ", "; typed text with a comma in it must stay one answer.
            ("the person's answers to questions", {'how': 'closed', 'cause': 'resolved', 'kind': 'question', 'questions': QUESTIONS},
             [result(permissionDecision={'decision': 'accept', 'source': 'user_temporary'},
                     toolUseResult={'answers': {'Which fruits?': 'Apple, Plum', 'Which colour?': 'Green, please'}})],
             {'state': 'person', 'person_answer': {'answers': {'Which fruits?': ['Apple', 'Plum'], 'Which colour?': ['Green, please']}},
              'questions': [{**q, 'secret': False, 'required': True} for q in QUESTIONS]}),
            ('Esc', {'how': 'closed', 'cause': 'interrupted'}, [], {'state': 'gone', 'cause': 'interrupted'}),
            # Stopping an agent ends its calls as it goes: the old mod's last cause isn't the reason, the stop is.
            ('closed by a stop', {'how': 'closed', 'cause': 'resolved', 'launch': 'launch-0'}, [], {'state': 'gone', 'cause': 'stopped'}),
            ('closed in its own launch, nobody known', {'how': 'closed', 'cause': 'resolved', 'launch': 'launch-1'}, [],
             {'state': 'gone', 'cause': 'closed'}),
            # A restart since never hides what Claude stored: a --result after it still reads the evidence first.
            ("mv2's answer, settled after a restart", {'how': 'sent', 'choice': 'allow', 'launch': 'launch-0'}, [decided],
             {'state': 'answered'}),
            ("the person's answer, then a restart", {'how': 'closed', 'cause': 'resolved', 'launch': 'launch-0'},
             [result(permissionDecision={'decision': 'accept', 'source': 'user_temporary', 'grantScope': 'once'})],
             {'state': 'person', 'person_answer': {'choice': 'allow'}}),
            ('the turn ended', {'how': 'closed', 'cause': 'turn_ended'}, [], {'state': 'gone', 'cause': 'turn_ended'}),
            # Long option descriptions make an end record larger than a receipt; it must still read.
            ('a large question prompt ended', {'how': 'closed', 'cause': 'turn_ended', 'kind': 'question', 'questions': [
                {**QUESTIONS[0], 'options': [['Blue', 'x' * 40000], ['Red', 'y' * 40000]]}]}, [],
             {'state': 'gone', 'cause': 'turn_ended'}),
            ('the mod refused it', {'how': 'refused', 'reason': 'x'}, [], {'state': 'refused'}),
            ('just sent', {'how': 'sent'}, [], {'state': 'submitted'}),
            ('sent, never taken', {'how': 'sent', 'at': iso(60)}, [], {'state': 'unknown', 'cause': 'not_taken'}),
        ]
        for label, end, rows, expected in cases:
            with self.subTest(label):
                id = self.publish()
                (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()
                self.end(id, **end)
                self.rows(*rows)
                reply = self.adapter.prompt_outcome(self.session(), PromptAnswer(id=id))
                self.assertEqual(reply.state, 'ok')
                self.assertEqual({k: reply.value.get(k) for k in expected}, expected)
        # The agent stopped and wasn't resumed: its launch is still the recorded one, so only the missing result row
        # tells the stop (the call never finished) from a person who answered (their answer always leaves one).
        stopped = replace(self.session(), state='dormant')
        for label, rows, expected in (
                ('closed by the stop, before a resume', [], {'state': 'gone', 'cause': 'stopped'}),
                ("the person's answer, then the stop",
                 [result(permissionDecision={'decision': 'accept', 'source': 'user_temporary', 'grantScope': 'once'})],
                 {'state': 'person', 'person_answer': {'choice': 'allow'}}),
                # Claude stored a result that isn't the person's (a rule allowed the call): it finished, so the stop
                # didn't close the prompt, and nothing better than closed is known.
                ('a result from a rule, then the stop', [result(permissionDecision={'decision': 'accept', 'source': 'config'})],
                 {'state': 'gone', 'cause': 'closed'})):
            with self.subTest(label):
                id = self.publish()
                (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()
                self.end(id, how='closed', cause='resolved', launch='launch-1')
                self.rows(*rows)
                reply = self.adapter.prompt_outcome(stopped, PromptAnswer(id=id))
                self.assertEqual({k: reply.value.get(k) for k in expected}, expected)
        # An open prompt is submitted only once core's answer for it exists (waiting, or already taken by the mod):
        # one mv2 sent nothing to is just open, never claimed as sent.
        open_one = self.publish()
        reply = self.adapter.prompt_outcome(self.session(), PromptAnswer(id=open_one)).value
        self.assertEqual((reply['state'], reply.get('cause')), ('unknown', 'open'))
        answers = self.agent_dir / 'prompts'
        answers.mkdir(exist_ok=True)
        for suffix in ('.answer.json', '.answer.taken.json'):
            with self.subTest(suffix):
                (answers / f'{open_one}{suffix}').write_text('{}')
                self.assertEqual(self.adapter.prompt_outcome(self.session(), PromptAnswer(id=open_one)).value['state'], 'submitted')
                (answers / f'{open_one}{suffix}').unlink()
        self.assertEqual(self.adapter.prompt_outcome(self.session(), PromptAnswer(id=str(uuid4()))).value['state'], 'unknown')

    def test_a_choices_meaning_is_listed_only_when_it_is_one_core_takes(self):
        """Core refuses a whole listing whose meaning is outside its set or, for a named meaning, disagrees with saves_rule,
        so a choice from a newer or broken mod must lose its meaning, not hide the prompt; an 'other' must carry its own
        short label, and may save a rule or not."""
        choice = lambda **fields: {'id': 'allow_session', 'label': 'Allow', 'saves_rule': False, 'takes_message': False, **fields}
        for label, item, expected in (
                ('a meaning in the set', choice(meaning='allow_session'), ('allow_session', None)),
                ('a saving meaning that saves', choice(meaning='allow_always', saves_rule=True), ('allow_always', None)),
                ("a saving meaning that doesn't save", choice(meaning='allow_always'), (None, None)),
                ('a meaning that saves without saying so', choice(meaning='allow', saves_rule=True), (None, None)),
                ('other with its short label', choice(meaning='other', short='Allow, accept edits'), ('other', 'Allow, accept edits')),
                ('other that saves a rule', choice(meaning='other', short='Allow, accept edits', saves_rule=True), ('other', 'Allow, accept edits')),
                ('other without one', choice(meaning='other'), (None, None)),
                ('other, too long', choice(meaning='other', short='x' * 25), (None, None)),
                ('other, not plain', choice(meaning='other', short='Allow\nall'), (None, None)),
                ('other with a bidi control', choice(meaning='other', short='Allow\u202eall'), (None, None)),
                ('other with a zero-width space', choice(meaning='other', short='Allow\u200b'), (None, None)),
                ('an unknown meaning', choice(meaning='allow_forever'), (None, None)),
                ("a named meaning's short label is core's", choice(meaning='deny', short='Nope'), ('deny', None)),
                ('no meaning', choice(), (None, None))):
            with self.subTest(label):
                id = self.publish(choices=[item])
                listed = self.adapter.waiting_prompts(self.session()).value['prompts']
                got = next(p for p in listed if p['id'] == id)['choices'][0]
                self.assertEqual((got['meaning'], got['short']), expected)
                (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()

    def test_a_prompts_display_says_what_is_asked_within_cores_bounds(self):
        """The display is what a plugin and the dashboard show without knowing Claude's tools; core refuses a listing past
        its bounds, so a long command or a many-line plan must be cut, never break the listing; and it is public, so a
        fetched URL shows its host only, never a secret in it."""
        long = 'echo ' + 'x' * 600
        for label, fields, expected in (
                ('a command', {'tool': 'Bash', 'detail': {'input': {'command': 'npm test\nnpm run lint', 'description': 'Run the tests'}}},
                 {'title': 'Run a command', 'subject': 'npm test', 'lines': ['Run the tests', 'npm run lint']}),
                ('a long command is cut', {'tool': 'Bash', 'detail': {'input': {'command': long}}},
                 {'title': 'Run a command', 'subject': long[:499] + '\u2026', 'lines': []}),
                ('a file edit', {'tool': 'Edit', 'detail': {'input': {'file_path': '/w/a.py', 'old_string': 'x'}}},
                 {'title': 'Edit a file', 'subject': '/w/a.py', 'lines': []}),
                ('a fetched page: its host only, never a password, path, query or fragment',
                 {'tool': 'WebFetch', 'detail': {'input': {'url': 'https://me:s3cret@Docs.example.com:8443/x/y?token=abc#top', 'prompt': 'Summarise it'}}},
                 {'title': 'Fetch a web page', 'subject': 'docs.example.com:8443', 'lines': ['Summarise it']}),
                ('a fetched page at an IPv6 address', {'tool': 'WebFetch', 'detail': {'input': {'url': 'http://[::1]:8080/a'}}},
                 {'title': 'Fetch a web page', 'subject': '[::1]:8080', 'lines': []}),
                ('a fetched page with no readable host', {'tool': 'WebFetch', 'detail': {'input': {'url': 'not a url'}}},
                 {'title': 'Fetch a web page', 'subject': None, 'lines': []}),
                ('an MCP tool', {'tool': 'mcp__github__create_issue', 'detail': {'input': {'title': 't'}}},
                 {'title': 'Use an MCP tool', 'subject': 'github: create_issue', 'lines': []}),
                ('a tool mv2 has no words for', {'tool': 'Frobnicate', 'detail': {'input': {}}},
                 {'title': 'Use Frobnicate', 'subject': None, 'lines': []}),
                ('a plan, first lines only', {'kind': 'plan', 'tool': 'ExitPlanMode', 'detail': {'input': {'plan': '\n'.join(f'{n}. step' for n in range(12))}}},
                 {'title': 'Approve the plan', 'subject': None, 'lines': [f'{n}. step' for n in range(8)]}),
                ('one question', {'kind': 'question', 'tool': 'AskUserQuestion', 'choices': [], 'questions': QUESTIONS[:1]},
                 {'title': 'Answer a question', 'subject': 'Colour', 'lines': []}),
                ('two questions', {'kind': 'question', 'tool': 'AskUserQuestion', 'choices': [], 'questions': QUESTIONS},
                 {'title': 'Answer 2 questions', 'subject': None, 'lines': []}),
                ('a form', {'kind': 'form', 'tool': None, 'choices': [], 'answerable': False, 'reason': 'terminal',
                            'detail': {'server': 'docs', 'message': 'Pick a page\x07', 'mode': None, 'schema': None}},
                 {'title': 'Fill in a form', 'subject': 'docs', 'lines': ['Pick a page']})):
            with self.subTest(label):
                id = self.publish(**fields)
                listed = self.adapter.waiting_prompts(self.session()).value['prompts']
                self.assertEqual(next(p for p in listed if p['id'] == id)['display'], expected)
                (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()

    def test_a_permissions_request_says_what_it_would_allow_within_cores_bounds(self):
        """A plugin that answers for the person, or shows them what to approve, reads the request: a Write's whole text, an
        edit's old and new, a command's whole line. Core refuses a listing whose request breaks its bounds or names a
        cut it doesn't hold, so one wrong path would hide every prompt of the agent."""
        from multiverse.runtime import prompts as core
        url = 'https://me:s3cret@docs.example.com/x?token=abc'
        wide = 'é' * 40000  # under 64K characters, over 64 KiB of UTF-8
        many = [{'old_string': 'y' * 60000, 'new_string': 'z'} for _ in range(6)]
        permission = lambda tool, data, cut=None, **more: {'tool': tool, 'detail': {'input': data, 'cut': cut or {}, **more}}
        WHOLE = {'cut': {'$': None}}  # core's mark for a request that can't be given whole
        for label, fields, expected in (
                ('a command and where it runs', permission('Bash', {'command': 'npm test', 'description': 'Run it'}, cwd='/w'),
                 {'command': 'npm test', 'cwd': '/w'}),
                ('a new file', permission('Write', {'file_path': '/w/a.txt', 'content': 'hi'}),
                 {'changes': [{'path': '/w/a.txt', 'action': 'write', 'content': 'hi'}]}),
                ('an edit of every match', permission('Edit', {'file_path': '/w/a', 'old_string': 'x', 'new_string': 'y', 'replace_all': True}),
                 {'changes': [{'path': '/w/a', 'action': 'edit', 'old': 'x', 'new': 'y', 'all': True}]}),
                ('one change per edit, in order', permission('MultiEdit', {'file_path': '/w/a', 'edits': [
                    {'old_string': 'a', 'new_string': 'b'}, {'old_string': 'c', 'new_string': 'd', 'replace_all': False}]}),
                 {'changes': [{'path': '/w/a', 'action': 'edit', 'old': 'a', 'new': 'b'}, {'path': '/w/a', 'action': 'edit', 'old': 'c', 'new': 'd'}]}),
                ('a fetched address, whole', permission('WebFetch', {'url': url, 'prompt': 'Summarise'}), {'url': url}),
                ('an MCP tool', permission('mcp__github__create_issue', {'title': 't', 'labels': ['a']}),
                 {'server': 'github', 'tool': 'create_issue', 'input': {'title': 't', 'labels': ['a']}}),
                ('a notebook edit', permission('NotebookEdit', {'notebook_path': '/w/n.ipynb', 'new_source': 's', 'edit_mode': 'insert'}),
                 {'input': {'notebook_path': '/w/n.ipynb', 'new_source': 's', 'edit_mode': 'insert'}}),
                ('a text the mod cut keeps its whole length', permission('Write', {'file_path': '/w/a', 'content': 'x' * 65536}, {'content': 100000}),
                 {'changes': [{'path': '/w/a', 'action': 'write', 'content': 'x' * 65536}], 'cut': {'changes[0].content': 100000}}),
                ("an edit's text the mod cut", permission('MultiEdit', {'file_path': '/w/a', 'edits': [{'old_string': 'a', 'new_string': 'b'},
                    {'old_string': 'x' * 65536, 'new_string': 'y'}]}, {'edits[1].old_string': 70000}),
                 {'changes': [{'path': '/w/a', 'action': 'edit', 'old': 'a', 'new': 'b'}, {'path': '/w/a', 'action': 'edit', 'old': 'x' * 65536, 'new': 'y'}],
                  'cut': {'changes[1].old': 70000}}),
                ('a text the mod cut deep in an input', permission('Grep', {'patterns': [{'body': 'x' * 65536}]}, {'patterns[0].body': 70000}),
                 {'input': {'patterns': [{'body': 'x' * 65536}]}, 'cut': {'input.patterns[0].body': 70000}}),
                ('cut to 64 KiB of UTF-8', permission('Bash', {'command': wide}), {'command': 'é' * 32768, 'cut': {'command': 40000}}),
                ('a key no path could name: marked whole', permission('mcp__x__y', {'a.b': 'c'}), WHOLE),
                ('an older mod kept only a preview: marked whole', {'tool': 'Write', 'detail': {'input': {'truncated': True, 'preview': '{'}}}, WHOLE),
                ("an older mod's whole input", {'tool': 'Bash', 'detail': {'input': {'command': 'ls'}}}, {'command': 'ls'}),
                ('the mod kept only a preview, with no cut: marked whole', {'tool': 'mcp__x__y', 'detail': {'input': {'truncated': True, 'preview': '{'}, 'cut': None}},
                 WHOLE),
                ('many short texts past 256 KiB: marked whole', permission('mcp__x__y', {'items': ['x'] * 70000}), WHOLE),
                ('a key longer than core takes: marked whole', permission('mcp__x__y', {'k' * 70000: 'v'}), WHOLE),
                ("a cut's path longer than core takes: marked whole", permission('Grep', {'k' * 40000: {'j' * 30000: 'x' * 65536}},
                                                                              {f"{'k' * 40000}.{'j' * 30000}": 70000}), WHOLE),
                ('an input that is not an object: marked whole', {'tool': 'Bash', 'detail': {'input': 'ls', 'cut': {}}}, WHOLE),
                ('a detail that is not an object: still listed, marked whole', {'tool': 'Bash', 'detail': 'lost'}, WHOLE),
                ('a question has none', {'kind': 'question', 'tool': 'AskUserQuestion', 'choices': [], 'questions': QUESTIONS}, None),
                ('over 256 KiB in all: the longest are cut again', permission('MultiEdit', {'file_path': '/w/a', 'edits': many}), 'bounded')):
            with self.subTest(label):
                id = self.publish(**fields)
                listed = next(p for p in self.adapter.waiting_prompts(self.session()).value['prompts'] if p['id'] == id)
                (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()
                found = listed['request']
                if expected == 'bounded':
                    self.assertLessEqual(len(json.dumps(found, ensure_ascii=False, separators=(',', ':')).encode()), core.REQUEST_LIMIT)
                    self.assertEqual(len(found['changes']), 6)
                    self.assertTrue(all(found['cut'][f'changes[{n}].old'] == 60000 for n in range(6) if f'changes[{n}].old' in found['cut']))
                else:
                    self.assertEqual(found, expected)
                if found is not None:
                    self.assertEqual(core._prompt_request(found, 'permission'), found)  # core takes it as it is

    def test_a_prompts_end_event_gives_the_outcome_its_end_record_alone_gives(self):
        """The mod's prompt.closed event carries a state and cause it maps from its end record (hooks/prompts.ts
        closedOutcome, the same table in mod/tests/prompts.test.ts), with nothing Claude stored yet: they must be what
        prompt_result gives then, or a plugin sees one outcome in the event and another from prompt_result."""
        for record, expected in (
                ({'how': 'sent', 'choice': 'allow'}, ('submitted', None)),
                ({'how': 'refused', 'reason': 'x'}, ('refused', 'invalid_answer')),
                ({'how': 'closed', 'cause': 'person'}, ('person', 'choice_pending')),
                ({'how': 'closed', 'cause': 'person', 'kind': 'form', 'action': 'accept', 'tool_use_id': None, 'transcript': None},
                 ('person', 'person')),
                ({'how': 'closed', 'cause': 'interrupted'}, ('gone', 'interrupted')),
                ({'how': 'closed', 'cause': 'turn_ended'}, ('gone', 'turn_ended')),
                ({'how': 'closed', 'cause': 'stopped'}, ('gone', 'stopped')),
                ({'how': 'closed', 'cause': 'resolved'}, ('gone', 'closed')),
                ({'how': 'closed', 'cause': 'denied'}, ('gone', 'closed'))):
            with self.subTest(record):
                id = self.publish()
                (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()
                self.end(id, launch='launch-1', session=self.native, **record)
                reply = self.adapter.prompt_outcome(self.session(), PromptAnswer(id=id)).value
                self.assertEqual((reply['state'], reply.get('cause')), expected)
                # Core's metadata-only read, before the agent leaves waiting, gives the same from the record.
                reply = self.adapter.prompt_outcome(self.session(), PromptOutcomeQuery(id=id)).value
                self.assertEqual((reply.get('closed'), reply['state'], reply.get('cause')), (True, *expected))

    def test_a_metadata_only_outcome_proves_a_close_only_from_this_launchs_and_conversations_end_record(self):
        """Core closes a prompt before the agent leaves waiting on this read alone: a close claimed from another launch's or
        conversation's record, a damaged one, or a prompt still open would end a prompt a plugin still sees waiting, and
        reading Claude's transcript here could hold up the status change."""
        def outcome(**record):
            id = self.publish()
            if record:
                (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()
                self.end(id, **record)
            return self.adapter.prompt_outcome(self.session(), PromptOutcomeQuery(id=id)).value
        ours = {'how': 'closed', 'cause': 'person', 'launch': 'launch-1', 'session': self.native}
        self.assertEqual(outcome(**ours).get('closed'), True)
        for label, record in (
                ('still open', {}),
                ('another launch', {**ours, 'launch': 'launch-0'}),
                ('another conversation', {**ours, 'session': str(uuid4())}),
                ('an older mod: no conversation named', {k: v for k, v in ours.items() if k != 'session'}),
                ('a schema marker of true', {**ours, 'schema': True}),
                ('an unknown ending', {**ours, 'how': 'later'})):
            with self.subTest(label):
                self.assertNotIn('closed', outcome(**record))
        # Claude's own rows are never read: what they say would change the full outcome, not this one.
        self.rows({'type': 'attachment', 'attachment': {'type': 'hook_permission_decision', 'decision': 'allow', 'toolUseID': CALL}})
        with patch('multiverse.harnesses.claude.prompt_call_evidence', side_effect=AssertionError('read the transcript')):
            reply = outcome(how='sent', choice='allow', launch='launch-1', session=self.native)
        self.assertEqual((reply.get('closed'), reply['state']), (True, 'submitted'))

    def test_an_outcome_reads_only_this_conversations_transcript(self):
        """The end record names the transcript; another conversation's file, or a file of the same name in another
        Claude storage (a session ID can exist in two homes), must not be read as this call's evidence, and with no
        recorded storage nothing is read at all, never this process's default storage."""
        row = json.dumps({'type': 'attachment', 'attachment': {'type': 'hook_permission_decision', 'decision': 'allow',
                                                               'toolUseID': CALL}}) + '\n'
        another = self.config / 'projects' / 'p' / f'{uuid4()}.jsonl'
        foreign = self.work / 'other-claude-home' / 'projects' / 'p' / f'{self.native}.jsonl'
        foreign.parent.mkdir(parents=True)
        for path in (another, foreign):
            path.write_text(row)
        self.transcript.write_text(row)
        for label, path, session in (('another conversation', another, self.session()), ('another storage', foreign, self.session()),
                                     ('no recorded storage', self.transcript, replace(self.session(), home=None))):
            with self.subTest(label):
                id = self.publish()
                (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()
                self.end(id, how='sent', choice='allow', transcript={'path': str(path), 'offset': 0}, at=iso(60))
                self.assertEqual(self.adapter.prompt_outcome(session, PromptAnswer(id=id)).value['state'], 'unknown')
        # Its own transcript in its recorded storage does prove it.
        id = self.publish()
        (self.agent_dir / 'claude-prompts' / f'{id}.json').unlink()
        self.end(id, how='sent', choice='allow', at=iso(60))
        self.assertEqual(self.adapter.prompt_outcome(self.session(), PromptAnswer(id=id)).value['state'], 'answered')


if __name__ == '__main__':
    unittest.main()
