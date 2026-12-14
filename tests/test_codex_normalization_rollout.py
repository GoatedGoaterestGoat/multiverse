"""Codex normalization's on-disk contract, using only synthetic, isolated data."""
from datetime import datetime
import json
from uuid import uuid4

from multiverse.harnesses.codex import transcripts
from multiverse.harnesses.codex.normalization.calls import CallIndex, tool_call, tool_output
from multiverse.harnesses.codex.normalization.rollout import Rollout
from multiverse.harnesses.codex.normalization.target import resolve
from multiverse.harnesses.types import SessionHandle
from test_multiverse import BaseTest


class CodexRolloutTests(BaseTest):
    def test_root_and_physical_positions_survive_native_discovery(self):
        """A plausible JSONL file with a stale root or wrong ordinals cannot serve paginated resume."""
        created = datetime.fromisoformat('2026-12-12T23:59:58.101-08:00')
        home = self.work / 'disposable'
        target = resolve(model='gpt-6-luna')
        thread = Rollout(cwd=self.work, target=target, created=created)
        other = Rollout(cwd=self.work, target=target, created=created)
        self.assertNotEqual(thread.native_id, other.native_id)
        self.assertEqual(thread.path, f'sessions/2026/12/12/rollout-2026-12-12T23-59-58-{thread.native_id}.jsonl')
        turn = thread.start(at='2026-12-13T07:59:58.101Z')
        thread.context(effort='low', approval_policy='on-request',
                       sandbox_policy={'type': 'read-only'})
        text = 'first line\nsecond line ✨'
        thread.append('response_item', {'type': 'message', 'role': 'user', 'id': 'msg_input_test',
                                        'content': [{'type': 'input_text', 'text': text}],
                                        'internal_chat_message_metadata_passthrough': {
                                            'content_item_metadata': [{'provenance': {'type': 'user'}}]}})
        thread.display({'type': 'UserMessage', 'id': 'user-1', 'content': [{'type': 'text', 'text': text}]},
                       at='2026-12-13T07:59:58.101Z')
        thread.finish('finished', at='2026-12-13T07:59:59.002Z')
        content = thread.content()
        self.assertEqual(thread.content(), content)
        self.assertFalse(home.exists())
        self.assertTrue(content.endswith(b'\n'))
        rows = list(map(json.loads, content.splitlines()))
        self.assertEqual([row['ordinal'] for row in rows], list(range(6)))
        header = rows[0]['payload']
        self.assertEqual(header['id'], header['session_id'])
        self.assertEqual(header['history_mode'], 'paginated')
        self.assertEqual(header['multi_agent_version'], 'v2')
        self.assertEqual(rows[2]['payload']['model'], 'gpt-6-luna')
        self.assertEqual(header['timestamp'], '2026-12-13T07:59:58.101Z')
        self.assertNotIn('base_instructions', header)
        self.assertNotIn('history_base', header)
        self.assertEqual(rows[4]['payload']['thread_id'], thread.native_id)
        self.assertEqual(rows[4]['payload']['completed_at_ms'] % 1000, 101)
        self.assertEqual(rows[-1]['payload']['duration_ms'], 901)
        self.assertEqual([rows[i]['payload']['turn_id'] for i in (1, 2, 4, 5)], [turn] * 4)

        # Only the fixture installs the bytes. Exercise the ordinary Codex provider.
        path = home / thread.path
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        session = SessionHandle(str(uuid4()), 'codex', str(self.work), native_id=thread.native_id,
                                home=str(home), session_file=str(self.work / 'agent/session.jsonl'))
        view = transcripts.view(session)
        self.assertEqual(view.source.state, 'supported', view.source.reason)
        self.assertEqual(view.history, tuple(range(6)))
        self.assertEqual([row.label for row in view.rows].count('prompt'), 1)
        self.assertTrue(view.rows[-1].ends_turn)
        self.assertEqual(transcripts.bodies(session, view, view.history, max_bytes=len(content)), rows)

    def test_lifecycle_ends_without_making_up_usage_or_timing(self):
        """An error completion and an interrupted turn have different projections on resume."""
        thread = Rollout(cwd=self.work, target=resolve(), system='rules')
        first = thread.start()
        with self.assertRaisesRegex(ValueError, 'still open'):
            thread.start()
        thread.finish('error', reason='provider failure')
        with self.assertRaisesRegex(ValueError, 'No open'):
            thread.display({'type': 'UserMessage'})
        second = thread.start()
        thread.finish('interrupted', reason='budget_limited')
        self.assertNotEqual(first, second)
        rows = [json.loads(line)['payload'] for line in thread.content().splitlines()]
        self.assertEqual(rows[0]['base_instructions'], {'text': 'rules'})
        self.assertEqual(rows[2]['type'], 'task_complete')
        self.assertEqual(rows[2]['error'], {'message': 'provider failure'})
        self.assertEqual((rows[4]['type'], rows[4]['reason']), ('turn_aborted', 'budget_limited'))
        for payload in rows[1:]:
            self.assertFalse({'client_turn_id', 'started_at', 'completed_at', 'usage'} & payload.keys())

    def test_parallel_pairing_uses_family_and_call_id_and_preserves_notifications(self):
        """Adjacent outputs can belong to different parallel calls, and a script can emit several."""
        patch = tool_call('apply_patch', '*** Begin Patch\n*** End Patch', 'patch', freeform=True)
        command = tool_call('exec_command', {'cmd': 'echo "🌌"\n'}, 'command')
        script = tool_call('exec', 'notify(1)', 'cell', freeform=True)
        search = {'type': 'tool_search_call', 'execution': 'client', 'call_id': 'search', 'arguments': {}}
        image = [{'type': 'input_image', 'image_url': 'data:image/png;base64,YQ=='}]
        items = [patch, command, script, tool_output(script, '1'), tool_output(command, image),
                 tool_output(script, 'finished'), tool_output(patch, 'ok'), search, tool_output(search, []),
                 {'type': 'function_call_output', 'call_id': 'patch', 'output': 'wrong kind'},
                 {'type': 'local_shell_call', 'call_id': 'legacy'},
                 {'type': 'function_call_output', 'call_id': 'legacy', 'output': 'done'},
                 {'type': 'web_search_call', 'action': {'type': 'search', 'query': 'q'}},
                 tool_call('future', {}, 'pending', namespace='extension')]
        index = CallIndex.build([{'type': 'response_item', 'payload': item} for item in items])
        self.assertEqual(index.outputs, {0: [6], 1: [4], 2: [3, 5], 7: [8], 10: [11], 12: [], 13: []})
        self.assertEqual(index.unpaired, [9])
        self.assertEqual(index.owners, {6: 0, 4: 1, 3: 2, 5: 2, 8: 7, 11: 10})
        self.assertEqual(items[4]['output'], image)
        self.assertEqual(items[8]['tools'], [])
        self.assertEqual(json.loads(command['arguments']), {'cmd': 'echo "🌌"\n'})
        self.assertEqual(patch['input'], '*** Begin Patch\n*** End Patch')
        self.assertEqual(items[-1]['namespace'], 'extension')
