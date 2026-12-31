"""Claude resume: a session that was never used has no transcript, so it restarts under its own ID."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from multiverse.universe import agents, mailbox
from multiverse.runtime import lifecycle, paths, private_files
from multiverse import harnesses
from multiverse.harnesses.claude import CONVERSATION_MISSING, FRESH_NOTES, NEVER_USED, native_settings
from multiverse.harnesses.types import LaunchContext, SessionHandle
from multiverse.store import read, write
from multiverse.tools import deliver
from test_multiverse import BaseTest, TerminalBase, until


class ClaudeResumeTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.storage = self.work / 'claude-config'
        self.environment = {'CLAUDE_CONFIG_DIR': str(self.storage)}
        # The oldest Claude the mod runs on, not this machine's claude: with the bridge required, this launch would be
        # refused wherever the installed claude is older (Shao's review of #56).
        self.claude = self.work / 'claude-2.1.333'
        self.claude.write_text(f'#!{sys.executable}\nprint("2.1.333 (Claude Code)")\n')
        self.claude.chmod(0o755)

    def adapter(self, bridge):
        path = self.root / 'harnesses/claude/harness.json'
        config = read(path)
        config['settings'].update(inbox_bridge=bridge, executable=str(self.claude))
        write(path, config)
        return harnesses.load(self.root, 'claude')

    def values(self):
        return dict(name='worker', agent_id=str(uuid4()), session_id=str(uuid4()), bootstrap='Hello',
                    bootstrap_json='"Hello"', task='--original task', agent_dir=str(self.work / 'agent'),
                    harness_dir='/local/harness', session_file='', bootstrap_file='', task_file='',
                    workspace=str(self.work), model='', control_socket=str(self.work / 'inbox.sock'))

    def save(self, session_id, storage=None):
        path = (storage or self.storage) / 'projects' / '-some-workspace' / f'{session_id}.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"type": "user"}\n')

    def resume(self, adapter, values, environment=None, **context):
        session = SessionHandle(values['agent_id'], 'claude', values['workspace'], native_id=values['session_id'])
        return adapter.resume(session, LaunchContext('resume', values, model='chosen',
                                                     environment=environment or self.environment, **context))

    def test_resume_or_session_id_is_chosen_from_the_launch_storage(self):
        """--resume is used only when the transcript exists in the launch's own storage, else --session-id with every
        other flag unchanged; fragile because Claude refuses --resume without a transcript and --session-id with one,
        so a wrong choice makes the agent impossible to resume."""
        with self.subTest('a saved conversation'):
            for bridge in (False, True):
                with self.subTest(bridge=bridge):
                    values = self.values()
                    self.save(values['session_id'])
                    command = self.resume(self.adapter(bridge), values)
                    self.assertEqual(command.argv[command.argv.index('--resume') + 1], values['session_id'])
                    self.assertNotIn('--session-id', command.argv)
                    self.assertFalse((command.native_mode or {}).get('fallback_reason'))
                    self.assertFalse(any(note in str(command.native_mode) for note in FRESH_NOTES))
        with self.subTest('a session that was never used'):
            for bridge in (False, True):
                with self.subTest(bridge=bridge):
                    adapter, values = self.adapter(bridge), self.values()
                    fresh = self.resume(adapter, values)
                    self.save(values['session_id'])
                    saved = self.resume(adapter, values)
                    self.assertEqual(fresh.argv[fresh.argv.index('--session-id') + 1], values['session_id'])
                    self.assertNotIn('--resume', fresh.argv)
                    # Name, bootstrap, add-dir, model and the bridge flags are all unchanged.
                    self.assertEqual(['--session-id' if arg == '--resume' else arg for arg in saved.argv],
                                     list(fresh.argv))
                    self.assertIn('--name', fresh.argv)
                    self.assertIn('--append-system-prompt', fresh.argv)
                    self.assertEqual(fresh.argv[fresh.argv.index('--model') + 1], 'chosen')
                    self.assertEqual(('--plugin-dir' in fresh.argv), bridge)
                    self.assertNotIn('--original task', fresh.argv)  # the first task is never replayed
                    # The note is the resume's notice, never a fallback reason (inspect would print it twice).
                    self.assertFalse(fresh.native_mode['fallback_reason'])
                    self.assertEqual(fresh.environment, saved.environment)
                    self.assertEqual(fresh.control_endpoint, saved.control_endpoint)
        with self.subTest("the launch's storage, not the caller's"):
            values = self.values()
            elsewhere = self.work / 'elsewhere'
            self.save(values['session_id'], elsewhere)
            adapter = self.adapter(False)
            # Saved in a different storage than the launch uses: this launch has none.
            self.assertIn('--session-id', self.resume(adapter, values).argv)
            home = self.work / 'home'
            self.save(values['session_id'], home / '.claude')
            # Without CLAUDE_CONFIG_DIR, storage is under the launch's HOME.
            self.assertIn('--resume', self.resume(adapter, values, environment={'HOME': str(home)}).argv)
            empty = {'HOME': str(self.work / 'empty')}
            self.assertNotIn('--resume', self.resume(adapter, values, environment=empty).argv)


FAKE_CLAUDE = '''#!{python}
import json, os, re, sys, time
from pathlib import Path

args = sys.argv[1:]
options = args[:args.index('--')] if '--' in args else args
flag = '--resume' if '--resume' in options else '--session-id'
session = options[options.index(flag) + 1]
transcript = Path({storage!r}) / 'projects' / re.sub(r'[^a-zA-Z0-9]', '-', os.getcwd()) / (session + '.jsonl')
if flag == '--resume' and not transcript.is_file():
    print('No conversation found with session ID: ' + session, flush=True)
    sys.exit(1)
if flag == '--session-id' and transcript.is_file():
    print('Error: Session ID ' + session + ' is already in use.', flush=True)
    sys.exit(1)
if '--' in args and args[args.index('--') + 1:]:
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(json.dumps({{'type': 'user', 'sessionId': session}}) + '\\n')
seen = Path(os.environ['MV2_AGENT_DIR'], 'seen.json')
pending = seen.with_suffix('.tmp')
pending.write_text(json.dumps({{'argv': args}}))
pending.replace(seen)
print('HARNESS READY', flush=True)
while True:
    time.sleep(1)
'''


def running(directory):
    """Waits until the stand-in Claude has started and its runner has recorded its pid. The stand-in writes seen.json at
    once, but the runner records the pid only after reading the child's start time, so a test that stops or kills the
    agent on seen.json alone can find no pid yet."""
    until(lambda: (directory / 'seen.json').exists())
    return until(lambda: (facts := read(directory / 'runtime.json')).get('pid') and facts)


class ClaudeResumeLaunchTest(TerminalBase):
    """A stand-in `claude` that, like the real one, refuses --resume without a saved conversation."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch('multiverse.runtime.native.start_shared_service',
            side_effect=AssertionError('A fake Claude must never prepare a native daemon')))
        self.storage = self.work / 'claude-config'
        self.enterContext(patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.storage)}))
        directory = self.root / 'harnesses/claude'
        executable = directory / 'fake-cli'
        executable.write_text(FAKE_CLAUDE.format(python=sys.executable, storage=str(self.storage)))
        executable.chmod(0o755)
        spec = read(directory / 'harness.json')
        spec['settings'].update(executable=str(executable), inbox_bridge=False)
        write(directory / 'harness.json', spec)

    def stop_agent(self, agent):
        lifecycle.terminal_action(self.root, agent['id'], 'stop')
        time.sleep(0.1)

    def launch(self, name, task):
        agent = lifecycle.start(self.root, name, task, 'claude', socket_path=self.socket)
        directory = agents.directory(self.root, agent['id'])
        running(directory)
        return agent, directory

    def restart(self, agent, directory):
        self.stop_agent(agent)
        (directory / 'seen.json').unlink()
        lifecycle.start(self.root, resume=agent['id'], socket_path=self.socket)
        facts = running(directory)
        return read(directory / 'seen.json')['argv'], facts

    def test_a_token_in_the_persons_settings_is_on_no_command_line_and_in_no_record(self):
        """Other users of the computer can read a command line, and a record of it would keep the token for ever."""
        token = f'sk-{uuid4().hex}'
        file = self.work / 'theirs.json'
        file.write_text(json.dumps({'env': {'ANTHROPIC_AUTH_TOKEN': token}, 'apiKeyHelper': f'echo {token}'}))
        definition = self.root / 'harnesses/claude/harness.json'
        spec = read(definition)
        spec['settings'].update(args=['--settings', str(file)])
        write(definition, spec)
        self.enterContext(patch.object(native_settings, 'verdict', return_value=(None, None)))
        home = private_files.folder(paths.run_directory(), 'claude')
        files = lambda: sorted(home.iterdir()) if home.exists() else []

        def started(directory):
            facts = read(directory / 'runtime.json')
            [path] = [path for path in files() if path.stem == facts['launch_id']]
            argv = read(directory / 'seen.json')['argv']
            self.assertEqual(argv[argv.index('--settings') + 1], str(path))
            self.assertEqual(json.loads(path.read_text())['env']['ANTHROPIC_AUTH_TOKEN'], token)
            self.assertEqual((path.stat().st_mode & 0o777, home.stat().st_mode & 0o777), (0o600, 0o700))
            shown = subprocess.run(['ps', '-axww', '-o', 'args='], capture_output=True, text=True, check=True).stdout
            self.assertIn(str(path), shown)
            self.assertNotIn(token, shown)
            for record in directory.rglob('*'):
                if record.is_file():
                    self.assertNotIn(token.encode(), record.read_bytes(), record)
            self.assertNotIn(token, json.dumps(lifecycle.launch_result(self.root, directory), default=str))
            return path

        def ended():
            """Its runner is gone. A refused launch is recorded failed while its runner still cleans up, and until
            the runner exits a new start is refused as a duplicate."""
            live = lambda: lifecycle.observe(read(directory / 'properties.json'), read(directory / 'runtime.json'))['live']
            until(lambda: live() in ('stopped', 'dormant'))

        with self.subTest('spawn, and two launches at once'):
            agent, directory = self.launch('first', 'do the work')
            other, beside = self.launch('second', '')
            path, second = started(directory), started(beside)
            self.assertNotEqual(path, second)
        with self.subTest('stop'):
            self.stop_agent(agent)
            until(lambda: not path.exists())
            self.assertTrue(second.exists())  # a running agent's stays, for its /restart
        for label in ('resume', 'wake'):
            with self.subTest(label):
                options = {'resume_message_id': mailbox.append_message(directory, 'hello', {}, delivery='steer')['id']} if label == 'wake' else {}
                (directory / 'seen.json').unlink()
                lifecycle.start(self.root, resume=agent['id'], socket_path=self.socket, **options)
                running(directory)
                path = started(directory)
                self.stop_agent(agent)
                until(lambda: not path.exists())
        with self.subTest('a runner that was killed'):
            (directory / 'seen.json').unlink()
            lifecycle.start(self.root, resume=agent['id'], socket_path=self.socket)
            facts = running(directory)
            path = started(directory)
            os.kill(facts['runner_pid'], 9)
            try:
                os.kill(facts['pid'], 9)
            except ProcessLookupError:
                pass  # with its runner gone, its pane closes, and Claude can exit on its own first
            self.assertTrue(path.exists())
            until(lambda: subprocess.run(['ps', '-o', 'stat=', '-p', str(facts['pid'])], capture_output=True, text=True).stdout.strip()[:1] in ('', 'Z'))
            ended()
            (directory / 'seen.json').unlink()
            lifecycle.start(self.root, resume=agent['id'], socket_path=self.socket)
            running(directory)
            self.assertFalse(path.exists())
            started(directory)
            self.stop_agent(agent)
        with self.subTest('changed between mv2 and its runner'):
            keep = private_files.keep
            def changed(*args):
                argv, held = keep(*args)
                Path(argv[argv.index('--settings') + 1]).write_text('{}')
                return argv, held
            (directory / 'seen.json').unlink(missing_ok=True)
            message = mailbox.append_message(directory, 'hello again', {}, delivery='steer')
            with patch.object(private_files, 'keep', changed):
                try:
                    lifecycle.start(self.root, resume=agent['id'], resume_message_id=message['id'], socket_path=self.socket)
                except RuntimeError:
                    pass
            facts = until(lambda: (found := read(directory / 'runtime.json')).get('state') == 'failed' and found)
            self.assertIn('was changed after mv2 wrote it, so the agent was not started', facts['error'])
            with self.subTest('the terminal copy does not repeat the refusal'):
                self.assertEqual(facts['reason'].count("This launch's private file"), 1)
            self.assertFalse((directory / 'seen.json').exists())
            waiting = until(lambda: (found := mailbox.message_record(directory, message['id'])[1]).get('submission_state') == 'failed' and found)
            self.assertIn('was changed after mv2 wrote it', waiting['attempts'][-1]['reason'])  # kept, and safe to send again
            lines = []
            deliver.run(self.root, agent=agent['id'], check=True, _present=lines.append)
            with self.subTest('delivery checks name the exact launch file'):
                self.assertIn(str(home / f"{facts['launch_id']}.json"), '\n'.join(lines))
            until(lambda: not (home / f"{facts['launch_id']}.json").exists())
            ended()
        with self.subTest('a later --settings on the command line'):
            def later(*args):
                argv, held = keep(*args)
                return (*argv[:2], *argv[2:], '--settings', str(second)), held
            with patch.object(private_files, 'keep', later):
                try:
                    lifecycle.start(self.root, resume=agent['id'], socket_path=self.socket)
                except RuntimeError:
                    pass
            facts = until(lambda: (found := read(directory / 'runtime.json')).get('state') == 'failed' and found)
            self.assertIn('is not the one on its command line', facts['error'])
            self.assertTrue(second.exists())
            ended()
        with self.subTest("another launch's file on the command line"):
            def swapped(*args):
                argv, held = keep(*args)
                return tuple(str(second) if word.endswith('.json') else word for word in argv), held
            with patch.object(private_files, 'keep', swapped):
                try:
                    lifecycle.start(self.root, resume=agent['id'], socket_path=self.socket)
                except RuntimeError:
                    pass
            facts = until(lambda: (found := read(directory / 'runtime.json')).get('state') == 'failed' and found)
            self.assertIn('is not the one on its command line', facts['error'])
            until(lambda: not (home / f"{facts['launch_id']}.json").exists())
            self.assertTrue(second.exists())
            self.assertFalse((directory / 'seen.json').exists())
            ended()
        with self.subTest('a launch that fails after the file is written'):
            before = files()
            with patch.object(lifecycle.launch_files, 'write_request', side_effect=OSError('full')), self.assertRaises(RuntimeError):
                lifecycle.start(self.root, resume=agent['id'], socket_path=self.socket)
            self.assertEqual(files(), before)
        self.stop_agent(other)

    def test_stop_and_restart_of_used_and_unused_agents(self):
        """A real launch, stop and restart, with a stand-in claude that refuses like the real one, picks the right flag
        for a used and an unused agent; fragile because the unit table cannot catch lifecycle passing the wrong
        environment or storage to the adapter."""
        with self.subTest('an unused agent'):
            agent, directory = self.launch('unused', '')
            self.assertIn('--session-id', read(directory / 'seen.json')['argv'])
            self.assertFalse(list((self.storage / 'projects').glob('*/*.jsonl')))  # Claude has saved nothing
            argv, runtime = self.restart(agent, directory)
            self.assertEqual(argv[argv.index('--session-id') + 1], agent['native_session_id'])
            self.assertNotIn('--resume', argv)
            self.assertFalse(runtime['native_mode'] and runtime['native_mode'].get('fallback_reason'))
            self.assertEqual(runtime['launch_notices'], [NEVER_USED])
            self.assertNotEqual(runtime['state'], 'failed')
            self.stop_agent(agent)
        with self.subTest('an agent that only got /exit, with the records a real launch keeps'):
            def typed(session, text, at):
                with (self.storage / 'history.jsonl').open('a') as stream:
                    stream.write(json.dumps({'display': text, 'timestamp': at * 1000, 'sessionId': session}, separators=(',', ':')) + '\n')
            self.storage.mkdir(parents=True, exist_ok=True)
            typed('another', 'older', time.time() - 60)
            agent, directory = self.launch('exited', '')
            typed(agent['id'], '/exit', time.time() + 1)
            for path in (directory / 'launches').glob('*/request.json'):
                self.assertEqual((read(path)['task_launch'], read(path)['resume_message_id']), (False, None))
            for text, note in (('/model', NEVER_USED), ('fix it', CONVERSATION_MISSING)):
                typed(agent['id'], text, time.time() + 2)
                argv, runtime = self.restart(agent, directory)
                self.assertEqual(argv[argv.index('--session-id') + 1], agent['id'])
                self.assertEqual(runtime['launch_notices'], [note])
            self.stop_agent(agent)
        with self.subTest("a task at launch that Claude's history doesn't list, then /exit, and the conversation is gone"):
            agent, directory = self.launch('tasked', 'do the work')
            typed(agent['id'], '/exit', time.time() + 1)
            self.stop_agent(agent)
            shutil.rmtree(self.storage / 'projects')
            (directory / 'seen.json').unlink()
            lifecycle.start(self.root, resume=agent['id'], socket_path=self.socket)
            self.assertEqual(running(directory)['launch_notices'], [CONVERSATION_MISSING])
            self.stop_agent(agent)
        with self.subTest('a used agent'):
            agent, directory = self.launch('used', 'do the work')
            self.assertTrue(list((self.storage / 'projects').glob('*/*.jsonl')))
            argv, runtime = self.restart(agent, directory)
            self.assertEqual(argv[argv.index('--resume') + 1], agent['native_session_id'])
            self.assertNotIn('--session-id', argv)
            self.assertFalse((runtime.get('native_mode') or {}).get('fallback_reason'))
            self.stop_agent(agent)
