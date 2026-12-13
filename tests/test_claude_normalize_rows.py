import json
import unittest

from multiverse.harnesses.claude import transcripts
from multiverse.harnesses.claude.normalize import rows

T = '2026-12-12T01:{:02d}:00.000Z'


def session(**options):
    return rows.Session(cwd='/work', at=T.format(0), model='claude-haiku-5-5', **options)


def said(row):
    """A row in one word each: its type, and the text, call or result it holds."""
    content = row.get('message', {}).get('content', row.get('attachment', {}).get('type', row.get('subtype')))
    if isinstance(content, str):
        return f"{row['type']} {content}"
    block = content[0]
    return f"{row['type']} {block.get('text') or block.get('name') or block.get('content') or block['type']}"


def index(built):
    """The rows as the adapter's own reader takes them from the file."""
    entries, at, chain = [], 0, ''
    for line in rows.encode(built).splitlines(keepends=True):
        entries.append(transcripts.entry(at, line, chain))
        at, chain = at + entries[-1].size, entries[-1].chain
    return entries


class ClaudeRowsTest(unittest.TestCase):
    def test_a_reply_is_stored_in_the_order_claude_sends_it(self):
        """Claude rebuilds a conversation from parent links, message IDs and stored order; a break loses a call, a
        result or a message without any error, or makes the API refuse the session."""
        s = session()
        s.prompt('Hi', at=T.format(1))
        s.text('Looking', group='g1', at=T.format(2))
        first = s.call('Bash', {'command': 'ls'}, group='g1')
        s.result(first, 'a.txt', record={'stdout': 'a.txt'}, at=T.format(4))
        s.attach({'type': 'hook_additional_context', 'toolUseID': first})
        s.join('Wait', marks=rows.MV2)
        second = s.call('Read', {'file_path': 'a'}, group='g1', at=T.format(3))  # the same reply, stored as it streamed
        s.result(second, 'No such file', error=True)
        s.text('Done', group='g2')
        built = s.rows()
        self.assertEqual([said(row) for row in built], [
            'user Hi', 'assistant Looking', 'assistant Bash', 'assistant Read', 'user a.txt', 'user No such file',
            'attachment hook_additional_context', 'attachment queued_command', 'assistant Done'])
        prompt, text, ls, read, listed, failed, hook, queued, done = built
        self.assertEqual(len({row['message']['id'] for row in (text, ls, read)} - {done['message']['id']}), 1)
        self.assertEqual([row['message']['stop_reason'] for row in (text, ls, read, done)], ['tool_use'] * 3 + ['end_turn'])
        self.assertEqual([row['parentUuid'] for row in built],
                         [None] + [row['uuid'] for row in (prompt, text, ls, ls, read, failed, hook, queued)])
        self.assertEqual([listed['sourceToolAssistantUUID'], failed['sourceToolAssistantUUID']], [ls['uuid'], read['uuid']])
        self.assertEqual([row['timestamp'] for row in (read, listed)], [T.format(3), T.format(4)])
        self.assertEqual(queued['attachment']['sentAs'], 'system')  # or Claude puts the text in the tool's result
        self.assertEqual({json.dumps(row['message']['usage']) for row in (text, done)}, {'{}'})

    def test_mv2s_own_reader_takes_a_built_session_as_claudes(self):
        """An agent resumed on a written session is read by the transcript protocols like any other; a label or a
        parent link they read differently would show as missing or extra turns only in its transcript."""
        s = session()
        s.prompt('Old')
        s.abandon(s.call('Bash', {'command': 'sleep 9'}))
        s.text('Stopped')
        s.boundary({'trigger': 'manual'})
        s.note('Summary', marks={'isCompactSummary': True, 'isVisibleInTranscriptOnly': True})
        s.prompt('Message from lead:\nNew', marks=rows.MV2)
        calls = [s.call('Bash', {'command': c}) for c in 'ab']
        for call in reversed(calls):
            s.result(call, call, record={})
        s.join('And this')
        s.aside('Thinking in words')
        s.text('Answer')
        entries = index(s.rows())
        labelled = transcripts.labels(entries)
        self.assertEqual([label for label in labelled if label[0] in ('prompt', 'mid_turn')],
                         [('prompt', 'human'), ('prompt', 'plugin'), ('mid_turn', 'human')])
        self.assertEqual([label for label, _ in labelled].count('compaction'), 2)
        history = transcripts.walk(entries, labelled=labelled)
        self.assertEqual((set(history.rows), history.gap), (set(range(len(entries))), None))
        boundary = entries[min(transcripts.in_context(entries, history))]
        before = entries[entries.index(boundary) - 1]
        self.assertEqual((boundary.kind, boundary.parent, boundary.logical), ('system/compact_boundary', None, before.ref))

    def test_a_message_joins_a_turn_only_after_a_tool_result(self):
        """Claude takes in a message mid-turn only after a tool's result; anywhere else it must start a turn, or the
        model is sent it in a wrapper that says it arrived while a tool ran."""
        for calls, kinds in ((1, ['user', 'assistant', 'user', 'attachment', 'assistant']),
                             (0, ['user', 'assistant', 'user', 'assistant'])):
            with self.subTest(calls=calls):
                s = session()
                s.prompt('Hi')
                s.text('Yes', group=1)
                for _ in range(calls):
                    s.result(s.call('Bash', {}, group=1), 'x')
                s.join('More', marks=rows.MV2)
                s.text('Done', group=2)
                built = s.rows()
                joined = built[-2]
                self.assertEqual([row['type'] for row in built][-len(kinds) + 1:], kinds[1:])
                self.assertEqual((joined.get('attachment') or joined)['origin'], rows.MV2['origin'])
                if not calls:
                    self.assertNotEqual(joined['promptId'], built[0]['promptId'])  # a turn of its own

    def test_what_the_api_refuses_is_never_written(self):
        """One bad row makes the API refuse the whole conversation, on every later request too."""
        s = session()
        s.prompt(' \n')
        long = 'call|' + 'x' * 80
        calls = [s.call('Bash', {}, id=wanted) for wanted in ('a', 'a', 'a', long, long, '', 'b.c')]
        for call in calls:
            s.result(call, '', error=True)
        s.text('\n\n')  # blank: not a reply of its own
        built = s.rows()
        self.assertEqual(built[0]['message']['content'], '(no content)')
        self.assertEqual(calls[:3] + calls[6:], ['a', 'a_2', 'a_3', 'b_c'])
        self.assertEqual((len(set(calls)), all(rows.NAME.fullmatch(call) for call in calls)), (7, True))
        self.assertTrue(all(row['message']['content'][0]['content'] for row in built[8:]))
        self.assertEqual(len(built), 15)

        def unanswered(s): s.call('Bash', {}); s.text('Next')
        def left_open(s): s.call('Bash', {})
        def answered_twice(s): call = s.call('Bash', {}); s.result(call, 'x'); s.result(call, 'y')
        def late(s): call = s.call('Bash', {}); s.result(call, 'x'); s.text('Next'); s.result(call, 'y')
        def called(*call): return lambda s: s.result(s.call(*call), 'x')  # answered, so only the call itself is wrong
        for name, wrong in {
                'no result before the next reply': unanswered, 'no result at the end': left_open,
                'two results': answered_twice, 'a result after its reply': late,
                'a tool name with a dot': called('web.run', {}),
                'a tool name too long': called('x' * 65, {}),
                'arguments that are text': called('Bash', 'ls'),
                'thinking with no signature': lambda s: s.thinking('Hm', ''),
                'content that is no block': lambda s: s.prompt(['words'])}.items():
            with self.subTest(name), self.assertRaises(rows.Unusable):
                s = session()
                s.prompt('Hi')
                wrong(s)
                s.rows()

    def test_every_line_is_strict_json(self):
        """Python writes a NaN another harness's call can hold as a bare word. Claude can't parse that line, and resumes
        without it and most of what came before it, with no message."""
        s = session()
        s.prompt('Hi')
        call = s.call('Bash', {'timeout': float('nan'), 'more': [float('inf'), 1.5, {'x': float('-inf')}]})
        s.result(call, 'x', record={'ms': float('nan')})
        read = [json.loads(line, parse_constant=self.fail) for line in rows.encode(s.rows()).splitlines()]
        self.assertEqual(read[1]['message']['content'][0]['input'], {'timeout': None, 'more': [None, 1.5, {'x': None}]})
        self.assertEqual(read[2]['toolUseResult'], {'ms': None})

    def test_nothing_of_the_source_session_comes_along(self):
        """Rows restored from a Claude transcript carry its session, process and deliveries; copied, some are silent
        (two sessions with one request ID) and one is not: Claude resumes with a stored prompt_snapshot's system
        prompt instead of the agent's own."""
        s = session(session_id='new')
        mark = {'kind': 'plugin', 'name': 'multiverse', 'asUser': True}
        old = {'uuid': 'u', 'parentUuid': 'p', 'sessionId': 'old', 'session_id': 'old', 'cwd': '/old', 'requestId': 'r',
               'promptId': 'q', 'turnPromptId': 'q', 'sentAtMs': 1, 'permissionMode': 'bypassPermissions',
               'timestamp': T.format(9), 'isSidechain': True, 'agentId': 'a', 'message': {}, 'rowSource': 'recorded'}
        s.prompt('Hi', marks={**old, 'origin': {**mark, 'runId': 'run', 'msg_id': 'm'}})
        s.attach({'type': 'prompt_snapshot', 'systemPrompt': ['Old']}, marks=old, restored=True)
        s.text('Yes', marks=old, message={'id': 'msg_old', 'content': [], 'model': 'claude-opus-5-5', 'usage': {'input_tokens': 9}})
        s.attach({'type': 'queued_command', 'prompt': 'x', 'origin': {**mark, 'runId': 'run'}, 'delivery_id': 'd', 'source_uuid': 'u'}, marks=old)
        built = s.rows()
        self.assertEqual([row['type'] for row in built], ['user', 'assistant', 'attachment'])
        self.assertEqual({(row['sessionId'], row['cwd'], row['isSidechain'], row['rowSource']) for row in built},
                         {('new', '/work', False, 'recorded')})
        self.assertFalse({key for row in built for key in row} & {'session_id', 'requestId', 'turnPromptId', 'sentAtMs',
                                                                   'permissionMode', 'agentId'})
        self.assertEqual((built[0]['origin'], built[2]['attachment']), (mark, {'type': 'queued_command', 'prompt': 'x', 'origin': mark}))
        self.assertNotEqual((built[0]['uuid'], built[0]['promptId'], built[1]['message']['id']), ('u', 'q', 'msg_old'))
        self.assertEqual((built[1]['message']['model'], built[1]['message']['usage']), ('claude-opus-5-5', {'input_tokens': 9}))
        goal = {'type': 'goal_status', 'condition': 'x', 'met': False}
        with self.assertRaises(rows.Unusable):  # it alone would start the goal on resume
            session().attach(goal)
        session().attach(goal, restored=True)


if __name__ == '__main__':
    unittest.main()
