"""Resume synthetic Codex history in a disposable stdio server with a local provider."""
import http.server
import json
import os
from dataclasses import replace
import select
import subprocess
import threading
import time
from unittest.mock import patch as mock_patch
from uuid import uuid4

import native_safety
from live import live
from multiverse import harnesses, normalized_transcript as n
from multiverse.harnesses.codex import run
from multiverse.harnesses.types import NormalizedTurnSlice, NormalizeReadRequest, NormalizeWriteRequest, SessionHandle
from multiverse.harnesses.codex.normalization import cells, display, messages, target, writer
from multiverse.harnesses.codex.normalization.calls import tool_call, tool_output
from native_processes import PrivateProcessGroup
from test_multiverse import BaseTest

native_safety.install()
MODEL = 'gpt-6.1-terra'


class Provider(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if not self.path.endswith('/responses'):
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(request)
        item = {'id': 'msg_test', 'type': 'message', 'role': 'assistant',
                'content': [{'type': 'output_text', 'text': 'complete'}]}
        events = [{'type': 'response.created', 'response': {'id': 'resp_test'}},
                  {'type': 'response.output_item.done', 'item': item},
                  {'type': 'response.completed', 'response': {'id': 'resp_test', 'output': [item]}}]
        data = ''.join(f'data: {json.dumps(event)}\n\n' for event in events).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Stdio:
    def __init__(self, process):
        self.process = process
        self.deadline = time.monotonic() + 30
        self.buffer = bytearray()

    def send(self, value):
        self.process.stdin.write(json.dumps(value).encode() + b'\n')
        self.process.stdin.flush()

    def receive(self):
        while b'\n' not in self.buffer:
            if not select.select([self.process.stdout], [], [], max(0, self.deadline - time.monotonic()))[0]:
                raise TimeoutError('Codex resume timed out')
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise EOFError('Codex exited before finishing the replay')
            self.buffer.extend(chunk)
        line, _, self.buffer = self.buffer.partition(b'\n')
        return json.loads(line)


@live('codex')
class CodexNormalizationNativeTest(BaseTest):
    def test_paginated_history_and_next_request(self):
        """A valid-looking rollout can lose either the display events or the model's history on cold resume."""
        native_safety.require_checked_codex(self)
        for version, namespace in [('v2', 'collaboration'), ('v3', 'collaboration'), ('v3', 'agents')]:
            with self.subTest(version=version, namespace=namespace):
                self.check_resume(version, namespace)

    def check_resume(self, version, namespace):
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Provider)
        server.requests = []
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        private = self.work / f'{version}-{namespace}'
        for folder in ('home', 'tmp', 'work'):
            (private / folder).mkdir(parents=True)
        cwd = private / 'work'
        override = ''
        if namespace != 'collaboration':
            override = f'[features.multi_agent_v2]\nenabled = true\ntool_namespace = "{namespace}"'
        home = native_safety.isolated_home(private / 'codex', config=f'''
model = "{MODEL}"
model_provider = "fixture"
[model_providers.fixture]
name = "Synthetic provider"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
[features]
enable_request_compression = false
apps = false
plugins = false
hooks = false
{override}
''')
        resolved = target.resolve(environment={'CODEX_HOME': str(home)})
        self.assertEqual(resolved.agent_namespace, namespace)
        # Force the second supported runtime even on releases whose bundled
        # catalog has no picker model defaulting to it.
        destination = replace(resolved, multi_agent_version=version)
        prefix = n.Turn(kind='preamble', entries=(
            n.Entry(body=n.ToolCall(call_id='old', arguments=n.OtherToolArgs(name='earlier_tool'))),
            n.Entry(body=n.ToolResult(call_id='old', detail=n.OtherToolDetail(outcome='ok'),
                                      content=(n.TextPart(text='pre-checkpoint-output'),))),
            n.Entry(body=n.Compaction(summary='retained checkpoint summary')),
        ))
        history, lost = writer.build(n.NormalizedTranscript(turns=(prefix,)), cwd=cwd, destination=destination,
                                     conversation=None, handlers=())
        self.assertEqual(lost, ())
        self.assertIn(b'pre-checkpoint-output', history.content())
        turn_id = history.start(at=history.at)
        history.context(effort='low', approval_policy='never', sandbox_policy={'type': 'read-only'})
        prompt = messages.message('user', [{'type': 'input_text', 'text': 'stored input'}],
                                  item_id='msg_input_test', turn_id=turn_id)
        history.append('response_item', prompt)
        history.display(messages.message_item(prompt, item_id='user-test'), at=history.at)
        child = '11111111-1111-4111-8111-111111111111'
        for name, args, result in [
                ('spawn_agent', {'message': 'synthetic task'}, {'agent_id': child}),
                ('send_input', {'id': child, 'message': 'synthetic follow-up'}, {'submission_id': 'sent'}),
                ('close_agent', {'id': child}, {'previous_status': 'running'})]:
            call = tool_call(name, args, 'call_' + name, namespace='multi_agent_v1')
            history.append('response_item', call)
            history.append('response_item', tool_output(call, json.dumps(result)))
        scripts = []
        search = {'search_query': [{'q': 'example'}]}
        mcp = {'content': [{'type': 'text', 'text': 'synthetic result'}]}
        patch = '*** Begin Patch\n*** Add File: example\n+body\n*** End Patch'
        for call, result, item in [
                (tool_call('exec_command', {'cmd': 'printf example'}, 'call_exec'),
                 {'output': 'example', 'exit_code': 0, 'wall_time_seconds': 0.1},
                 display.command('exec-test', ['printf', 'example'], cwd=str(cwd), output='example', exit_code=0)),
                (tool_call('apply_patch', patch, 'call_patch', freeform=True), 'A example',
                 display.file_change('patch-test', {'example': {'type': 'add', 'content': 'body\n'}},
                                     status='completed')),
                (tool_call('fetch', {}, 'call_mcp', namespace='mcp__fixture'), mcp,
                 display.mcp('mcp-test', 'fixture', 'fetch', {}, result=mcp)),
                (tool_call('run', search, 'call_web', namespace='web'), 'synthetic search',
                 display.web_run('web-test', search))]:
            script, output = cells.one_call(call, result, wall_time_ms=100)
            scripts.append(script['input'])
            history.append('response_item', script)
            history.display(item, at=history.at)
            history.append('response_item', output)
        history.finish('finished', at=history.at)
        # Exercise the full import/export path, including display-only inner tools.
        adapter = harnesses.load(self.root, 'codex')
        source = private / 'source'
        original = source / history.path
        original.parent.mkdir(parents=True)
        original.write_bytes(history.content())
        session = SessionHandle(str(uuid4()), 'codex', str(cwd), native_id=history.native_id, home=str(source))
        view = adapter.transcript_view(session)
        boundary = next(i for i in view.history if view.rows[i].label == 'prompt')
        groups = (NormalizedTurnSlice(id='preamble', kind='preamble', row_indexes=view.history[:boundary]),
                  NormalizedTurnSlice(id='test-turn', kind='prompt', row_indexes=view.history[boundary:]))
        page = adapter.to_normalized(NormalizeReadRequest(session=session, view=view, turns=groups))
        self.assertEqual(page.lost, ())
        transcript = n.from_data(n.to_data(n.NormalizedTranscript(turns=page.turns, cwd=page.cwd)))
        request = NormalizeWriteRequest(transcript=transcript, environment={'CODEX_HOME': str(home)})
        with mock_patch.object(target, 'resolve', return_value=destination):
            converted = adapter.from_normalized(request)
        self.assertNotEqual(converted.native_id, history.native_id)
        self.assertEqual(converted.lost, ())
        file, = converted.files
        turn_id, = [row['payload']['turn_id'] for row in map(json.loads, file.content.splitlines())
                    if row['payload'].get('type') == 'task_started']
        path = home / file.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(file.content)
        process = subprocess.Popen(run.command('codex', {}), env=run.environment(os.environ, private), cwd=cwd,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   start_new_session=True)
        owned = PrivateProcessGroup(process.pid)
        try:
            dialogue = run.Dialogue(Stdio(process))
            dialogue.request('initialize', {'clientInfo': {'name': 'mv2-test', 'version': '1'},
                                            'capabilities': {'experimentalApi': True}})
            dialogue.notify('initialized')
            resumed = dialogue.request('thread/resume', {'threadId': converted.native_id, 'path': str(path),
                                                          'model': MODEL, 'cwd': str(cwd), 'excludeTurns': True})
            self.assertEqual(resumed['thread']['id'], converted.native_id)
            self.assertEqual(resumed['model'], MODEL)
            page = dialogue.request('thread/turns/list', {'threadId': converted.native_id, 'itemsView': 'full'})
            self.assertEqual([turn['id'] for turn in page['data']], [turn_id])
            self.assertEqual([item['type'] for item in page['data'][0]['items']],
                             ['userMessage'] + ['collabAgentToolCall'] * 3 +
                             ['commandExecution', 'fileChange', 'mcpToolCall', 'webSearch'])
            started = dialogue.request('turn/start', {'threadId': converted.native_id, 'model': MODEL,
                                                       'input': [{'type': 'text', 'text': 'next input'}]})
            while True:
                event = dialogue.receive()
                if event.get('method') == 'turn/completed':
                    self.assertEqual(event['params']['turn']['id'], started['turn']['id'])
                    self.assertEqual(event['params']['turn']['status'], 'completed')
                    break
        finally:
            process.stdin.close()
            owned.close(reap=process.poll)
            process.wait(timeout=5)
            process.stdout.close()

        self.assertTrue(server.requests)
        request = server.requests[0]
        declarations = [*request.get('tools', ())]
        for item in request['input']:
            if item.get('type') == 'additional_tools':
                declarations.extend(item['tools'])
        tools = [tool.get('name') for tool in declarations]
        tools.extend(member['name'] for tool in declarations for member in tool.get('tools', ()))
        self.assertIn('exec', tools)
        self.assertIn(namespace, tools)
        self.assertIn('interrupt_agent' if version == 'v2' else 'stop_agent', tools)
        self.assertNotIn('multi_agent_v1', tools)
        items = server.requests[0]['input']
        self.assertTrue('retained checkpoint summary' in json.dumps(items))
        self.assertFalse('pre-checkpoint-output' in json.dumps(items))
        calls = [item for item in items if item.get('call_id')]
        self.assertEqual([item['type'] for item in calls], ['function_call', 'function_call_output'] * 3 +
                         ['custom_tool_call', 'custom_tool_call_output'] * len(scripts))
        self.assertEqual([item['name'] for item in calls if item.get('namespace') == 'multi_agent_v1'],
                         ['spawn_agent', 'send_input', 'close_agent'])
        self.assertEqual([item['input'] for item in calls if item['type'] == 'custom_tool_call'], scripts)
        self.assertFalse((cwd / 'example').exists())
