"""Waiting prompts through the real terminal, relay and Codex app-server."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import threading
from unittest.mock import patch

from live import live
from multiverse.harnesses.codex.run import catalogue
from multiverse.runtime import lifecycle
from multiverse.store import read, write
from multiverse.terminal.tmux import owned
from multiverse.tools import answer, send
from multiverse.universe import agents
from native_processes import PrivateDaemonGroups
from native_safety import isolated_home
from test_multiverse import TerminalBase, until


def declared_tool(tools, name):
    if name is None:
        return None
    for tool in tools:
        if tool.get('type') == 'namespace':
            for child in tool.get('tools', ()):
                if child.get('name') == name:
                    return {'name': name, 'namespace': tool['name']}
        elif tool.get('name') == name:
            return {'name': name}
    return None


def async_answers(inputs):
    start = '<send_user_message_question_reply>\n'
    end = '\n</send_user_message_question_reply>'
    for item in inputs:
        for block in item.get('content', ()):
            text = block.get('text', '') if isinstance(block, dict) else ''
            if text.startswith(start) and text.endswith(end):
                yield from json.loads(text[len(start):-len(end)])


@live('codex', 'tmux')
class CodexWaitingNativeTest(TerminalBase):
    def test_real_waiting_prompt_replies_reach_the_exact_native_request(self):
        """A scoped answer can look sent without Codex consuming it or running the approved tool."""
        version = subprocess.check_output(['codex', '--version'], text=True).strip()
        if version not in ('codex-cli 0.177.4', 'codex-cli 0.180.0'):
            self.skipTest('Native waiting prompt probe requires Codex 0.177.4 or 0.180.0')
        workspace = self.work / 'project'
        workspace.mkdir()
        write(self.root / 'universe.json', {**read(self.root / 'universe.json'), 'workspace': str(workspace)})
        subprocess.run(['git', 'init', '-q', str(workspace)], check=True, timeout=10)
        requests, state = [], {}
        outside = self.work / 'outside'
        outside.mkdir()
        cases = {'allow': 'exec_command', 'deny': 'exec_command', 'retry': 'exec_command',
                 'question': 'request_user_input', 'async': 'request_user_input_async'}
        questions = [{'id': 'fixture-choice', 'header': 'Color', 'question': 'Which color?',
                      'options': [{'label': 'Blue', 'description': 'Blue fixture choice'},
                                  {'label': 'Red', 'description': 'Red fixture choice'}]}]

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"data":[]}')

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if not self.path.endswith('/responses'):
                    self.send_error(404)
                    return
                title = 'title' in body.get('text', {}).get('format', {}).get('schema', {}).get('properties', {})
                case = state.get('case', 'initial')
                call_id = 'call_' + case
                inputs = body.get('input', [])
                result = next((item for item in inputs if item.get('call_id') == call_id
                               and item.get('type') in ('function_call_output', 'custom_tool_call_output')), None)
                seq = len(requests) + 1
                item = {'type': 'message', 'role': 'assistant', 'id': f'answer-{seq}',
                        'content': [{'type': 'output_text', 'text': '{"title":"Private prompt fixture"}'
                                     if title else 'DONE_' + case}]}
                if not title:
                    name = cases.get(case)
                    tool = declared_tool(body.get('tools', ()), name)
                    requests.append({'case': case, 'result': result, 'tool': tool,
                                     'async_answers': tuple(async_answers(inputs))})
                    if tool and result is None and case != 'initial':
                        if case == 'question':
                            args = {'questions': questions}
                        elif case == 'async':
                            args = {'questions': [{'title': 'Choose an async color?', 'options': ['Blue', 'Red']}]}
                        else:
                            marker = (outside if case == 'retry' else workspace) / ('executed-' + case)
                            args = {'cmd': 'touch ' + shlex.quote(str(marker)),
                                    'sandbox_permissions': 'use_default' if case == 'retry' else 'require_escalated',
                                    'justification': 'Create a marker for the isolated approval fixture.'}
                        item = {'type': 'function_call', 'call_id': call_id, **tool,
                                'arguments': json.dumps(args)}
                events = [{'type': 'response.created', 'response': {'id': f'response-{seq}'}},
                          {'type': 'response.output_item.done', 'output_index': 0, 'item': item},
                          {'type': 'response.completed', 'response': {'id': f'response-{seq}',
                           'usage': {'input_tokens': 31, 'output_tokens': 3, 'total_tokens': 34}}}]
                payload = ''.join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                                  for event in events).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except BrokenPipeError:
                    pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        model = next(item for item in catalogue()['models'] if item['slug'] == 'gpt-6.1-terra')
        models = self.work / 'test-model-catalog.json'
        write(models, {'models': [dict(model, shell_type='shell_command', use_responses_lite=False,
                                       experimental_supported_tools=['send_user_message_async'])]})
        home = isolated_home(self.work / 'codex-home', config=
            'model="gpt-6.1-terra"\nmodel_provider="fixture"\napprovals_reviewer="user"\n'
            f'model_catalog_json={json.dumps(str(models))}\n'
            '[approval_policy.granular]\nsandbox_approval=true\nrules=true\n'
            'skill_approval=false\nrequest_permissions=false\nmcp_elicitations=false\n'
            '[sandbox_workspace_write]\nexclude_tmpdir_env_var=true\nexclude_slash_tmp=true\n'
            '[features]\ncode_mode=false\nstatsig_gates=false\ndefault_mode_request_user_input=true\n'
            '[model_providers.fixture]\nname="Private waiting fixture"\n'
            f'base_url="http://127.0.0.1:{server.server_port}/v1"\n'
            'wire_api="responses"\nrequires_openai_auth=false\n'
            f'[projects.{json.dumps(str(workspace))}]\ntrust_level="trusted"\n')
        rules = home / 'rules'
        rules.mkdir()
        (rules / 'default.rules').write_text('prefix_rule(pattern=["touch"], decision="prompt")\n')
        managed = home / 'packages/standalone/current/codex'
        managed.parent.mkdir(parents=True)
        managed.symlink_to(Path(shutil.which('codex')).resolve())
        write(self.root / 'harnesses/codex/harness.json', {'schema': 2, 'adapter': 'codex', 'settings': {
            'inbox_bridge': True, 'args': ['--sandbox', 'workspace-write']}})
        agent_env = {'CODEX_HOME': str(home), 'OPENAI_API_KEY': '', 'CODEX_API_KEY': '',
                     'NO_PROXY': '127.0.0.1,localhost'}
        groups = PrivateDaemonGroups()
        self.enterContext(groups.observe_starts())

        def stop_daemon():
            try:
                subprocess.run(['codex', 'app-server', 'daemon', 'stop'], env={**os.environ, **agent_env},
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=True)
            finally:
                groups.close()

        self.addCleanup(stop_daemon)
        with patch.dict(os.environ, agent_env):
            launch = lifecycle.start(self.root, 'native-prompt', '', 'codex', socket_path=self.socket,
                                     wait=True, wait_timeout=30)
        self.addCleanup(lifecycle.kill, self.root, launch['id'])
        self.assertTrue(launch['ready'], launch)
        directory = agents.directory(self.root, launch['id'])
        runtime = agents.runtime(directory)
        release = version.removeprefix('codex-cli ')
        self.assertEqual(runtime['native_versions'], {'cli': release, 'daemon': release})
        backend, pane = owned(read(directory / 'properties.json'), runtime)
        agent = launch['id']

        def capture():
            return backend.run('capture-pane', '-p', '-t', pane)

        def prompts():
            return answer.run(self.root, agent=agent)['prompts']

        def submit(case):
            state['case'] = case
            sent = send.run(self.root, agent=agent, text='FIXTURE_' + case, delivery='follow-up')
            self.assertEqual(sent['state'], 'native_queued', sent)
            return until(prompts, seconds=15)[0]

        def native_prompt(prompt):
            return read(directory / 'codex-prompts' / runtime['launch_id'] / (prompt['id'] + '.open.json'))

        try:
            for case, choice in (('allow', 'allow'), ('deny', 'stop'), ('question', None)):
                prompt = submit(case)
                offered = {value['id'] for value in prompt['choices']}
                if choice is not None:
                    self.assertIn(choice, offered)
                if choice is None:
                    result = answer.run(self.root, agent=agent, id=prompt['id'], answer=('1=Blue',), timeout=0)
                    self.assertEqual(result['state'], 'submitted', result)
                elif choice == 'stop':
                    result = answer.run(self.root, agent=agent, id=prompt['id'], choice=choice, timeout=0)
                    self.assertEqual(result['state'], 'submitted', result)
                else:
                    result = answer.run(self.root, agent=agent, id=prompt['id'], choice=choice, timeout=12)
                    self.assertIn(result['state'], ('answered', 'sent_first'), result)
                if choice == 'stop':
                    until(lambda: not prompts() and agents.runtime(directory).get('status') == 'idle', seconds=15)
                    self.assertFalse((workspace / 'executed-deny').exists())
                    continue
                returned = until(lambda: next((value['result'] for value in requests
                                               if value['case'] == case and value['result'] is not None), None),
                                 seconds=20)
                until(lambda: 'DONE_' + case in capture(), seconds=15)
                until(lambda: not prompts() and agents.runtime(directory).get('status') == 'idle', seconds=15)
                if choice is None:
                    self.assertIn('Blue', json.dumps(returned))
                else:
                    self.assertEqual((workspace / ('executed-' + case)).exists(), choice == 'allow')
            if release == '0.180.0':
                # The older native fixture can finish the sandboxed attempt
                # without a second callback. Exercise the retry on the release
                # whose wire notes explicitly promise its separate approval ID.
                first = submit('retry')
                original = native_prompt(first)
                first_choices = {value['id'] for value in first['choices']}
                first_choice = 'allow_session' if 'allow_session' in first_choices else 'allow'
                accepted = answer.run(self.root, agent=agent, id=first['id'], choice=first_choice, timeout=12)
                self.assertIn(accepted['state'], ('answered', 'sent_first'), accepted)
                retry = until(lambda: next((p for p in prompts() if p['id'] != first['id']), None), seconds=15)
                escalated = native_prompt(retry)
                self.assertEqual(original['params']['itemId'], escalated['params']['itemId'])
                self.assertNotEqual(original['request_id'], escalated['request_id'])
                self.assertNotEqual(original['params'].get('approvalId'), escalated['params'].get('approvalId'))
                self.assertIsInstance(escalated['params'].get('approvalId'), str)
                self.assertFalse((outside / 'executed-retry').exists())
                stale = answer.run(self.root, agent=agent, id=first['id'], choice='allow', timeout=0)
                self.assertNotIn(stale['state'], ('answered', 'submitted'), stale)
                retry_choices = {value['id'] for value in retry['choices']}
                retry_choice = 'deny' if 'deny' in retry_choices else 'stop'
                self.assertIn(retry_choice, retry_choices)
                refused = answer.run(self.root, agent=agent, id=retry['id'], choice=retry_choice, timeout=0)
                self.assertEqual(refused['state'], 'submitted', refused)
                until(lambda: not prompts() and agents.runtime(directory).get('status') == 'idle', seconds=18)
                self.assertFalse((outside / 'executed-retry').exists())

            question = submit('async')
            native = native_prompt(question)['params']
            expected = {'answer': 'ASYNC_BLUE_FIXTURE', 'question': 'Choose an async color?',
                        'questionItemId': json.dumps(['request_user_input_async', native['itemId'],
                                                      native['questionIndex']], separators=(',', ':'))}
            self.assertFalse(question['requires_waiting'])
            until(lambda: 'DONE_async' in capture() and agents.runtime(directory).get('status') == 'idle', seconds=15)
            self.assertIn(question['id'], {value['id'] for value in prompts()})
            state['case'] = 'async_reply'
            reply = answer.run(self.root, agent=agent, id=question['id'], answer=('1=ASYNC_BLUE_FIXTURE',), timeout=15)
            self.assertIn(reply['state'], ('answered', 'submitted'), reply)
            until(lambda: any(row['case'] == 'async_reply' and expected in row['async_answers'] for row in requests), seconds=20)
            until(lambda: not prompts(), seconds=15)

        except Exception:
            print('Private waiting prompt probe:', json.dumps({
                'requests': [(row['case'], row['tool'], row['result'] is not None) for row in requests],
                'screen': capture()[-4500:],
                'status': {key: agents.runtime(directory).get(key) for key in
                           ('status', 'native_prompt_relay', 'native_versions')},
            }))
            raise
