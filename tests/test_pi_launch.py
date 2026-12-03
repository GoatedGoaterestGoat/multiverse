"""Pi launch composition through the adapter and runner, without native sessions."""
from dataclasses import asdict, replace
import json
import os
import socket
import sys
from unittest.mock import Mock, patch
from uuid import uuid4

from multiverse import harnesses
from multiverse.harnesses.pi import PiAdapter, launch as pi_launch
from multiverse.harnesses.types import LaunchBootstrap, LaunchContext, LaunchRefused, SessionHandle
from multiverse.plugins import harness, requirements
from multiverse.plugins.testing import PluginTestCase
from multiverse.runtime import lifecycle, runner
from multiverse.store import read, write
from multiverse.tools import doctor, inspect, send
from multiverse.universe import agents, mailbox


class PiLaunchTest(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.directory = self.root / 'state' / 'agents' / str(uuid4())
        self.launch = self.directory / 'launches' / str(uuid4())
        self.launch.mkdir(parents=True)
        self.workspace = self.work / 'project'
        self.session = self.directory / 'session.jsonl'
        self.native = str(uuid4())
        self.definition = self.root / 'harnesses' / 'pi' / 'harness.json'
        self.bootstrap = LaunchBootstrap('mv2 startup\n', (('broken', 'bad startup'), ('good', 'good startup')),
                                         '\nPi startup\n')

    def adapter(self, **settings):
        write(self.definition, {'schema': 2, 'adapter': 'pi',
                                'settings': {'executable': sys.executable, **settings}})
        return harnesses.load(self.root, 'pi')

    def context(self, **changes):
        values = {'name': 'worker', 'workspace': str(self.workspace), 'session_file': str(self.session),
                  'agent_id': self.directory.name, 'agent_dir': str(self.directory), 'model': '',
                  'harness_dir': str(self.definition.parent), 'control_socket': str(self.work / 'pi.sock'),
                  'bootstrap_file': str(self.launch / 'bootstrap.md'), 'task_file': str(self.launch / 'task.md'),
                  'task': ''}
        fields = dict(mode='spawn', values=values, environment={'HOME': str(self.home)},
                      bootstrap_for=self.bootstrap.render, bootstrap_parts=lambda: self.bootstrap)
        return LaunchContext(**{**fields, **changes})

    def session_handle(self, workspace=None):
        row = {'type': 'session', 'id': self.native, 'cwd': str(workspace or self.workspace)}
        self.session.write_text(json.dumps(row) + '\n')
        return SessionHandle(self.directory.name, 'pi', str(self.workspace), native_id=self.native,
                             session_file=str(self.session))

    def test_managed_args_keep_one_target_and_all_additive_options(self):
        """A native operand resembling a separator could move mv2's flags into the prompt without an error."""
        extra = ['--append-system-prompt', '--', '--append-system-prompt', 'extra.md',
                 '-e', 'my-extension', '--plugin-option=value', '--mode', 'text']
        common = ['-n', '{name}', '--session', '{session_file}', '--model', 'provider/test', *extra]
        for bridge in (False, True):
            with self.subTest(bridge=bridge):
                adapter = self.adapter(args=common, inbox_bridge=bridge, model='default',
                                       spawn_args=['--offline'], resume_args=['-ne'])
                context = self.context()
                values = {**context.values, 'task': 'first input'}
                spawn = adapter.spawn(replace(context, values=values))
                core = ('--name', 'worker', '--session', str(self.session), '--append-system-prompt',
                        str(self.launch / pi_launch.BOOTSTRAP_FILE))
                bridged = ('--extension', str(PiAdapter.package / 'extension.ts')) if bridge else ()
                self.assertEqual(spawn.argv, (sys.executable, *bridged, *extra, '--offline', *core,
                                              '@' + values['task_file'], '--model', 'provider/test'))
                self.assertEqual(spawn.control_endpoint is not None, bridge)
                fresh = adapter.spawn(replace(context, values={**values, 'task': '@input'}, resume_prompt='@input'))
                self.assertEqual(fresh.argv, spawn.argv)
                wake = adapter.resume(self.session_handle(), replace(context, resume_prompt='--literal input'))
                self.assertEqual(wake.argv, (sys.executable, *bridged, *extra, '-ne', *core,
                                             '--model', 'provider/test', '--', '--literal input'))
                self.assertEqual(wake.launch_files[pi_launch.BOOTSTRAP_FILE], self.bootstrap.render())
                advice = 'then retry delivery' if bridge else 'have it run mv2 inbox'
                with self.assertRaisesRegex(LaunchRefused, f'beginning with @.*{advice}'):
                    adapter.resume(self.session_handle(), replace(context, resume_prompt='@literal input'))

    def test_wake_with_at_sign_only_suggests_retry_when_pi_is_bridged(self):
        """Send and inspect must show the right recovery when Pi cannot take a wake prompt as text."""
        self.session_handle()
        write(self.directory / 'properties.json', {
            'id': self.directory.name, 'universe_id': read(self.root / 'universe.json')['id'], 'name': 'worker',
            'harness': 'pi', 'workspace': str(self.workspace), 'native_session_id': self.native, 'task': ''})
        write(self.directory / 'runtime.json', {'state': 'stopped', 'launch_id': str(uuid4())})
        for bridge in (False, True):
            with self.subTest(bridge=bridge):
                self.adapter(inbox_bridge=bridge)
                lines = []
                result = send.run(self.root, agent='worker', delivery='follow-up', text='@literal input',
                                  _present_error=lines.append)
                self.assertFalse(result['ok'])
                line, = lines
                self.assertIn('Pi reads a wake prompt beginning with @ as a file', line)
                self.assertEqual('mv2 deliver worker --retry' in line, bridge)
                self.assertEqual('A retry submits it' in line, bridge)
                self.assertEqual('run mv2 inbox' in line, not bridge)
                self.assertIn('It is waiting in worker\'s inbox', line)
                problem = inspect.cli_run(self.root, agent='worker', json=True)['delivery_problem']
                self.assertIn('run mv2 inbox to read 1 saved message', problem)
                self.assertEqual('For the other 1, run mv2 deliver worker --retry' in problem, bridge)
                if not bridge:
                    self.assertNotIn('--retry', problem)

    def test_invalid_operation_or_session_is_refused_before_start(self):
        """Pi accepts several alternative selectors silently, so a successful launch can lose the saved target."""
        context = self.context(model='selected')
        for mode, options, reason in (
            ('spawn', ['--session-id', self.native], 'persistent Pi conversation'),
            ('spawn', ['--', 'loose'], 'positional argument or separator'),
            ('spawn', ['@file'], 'positional argument or separator'),
            ('spawn', ['--mode', 'rpc'], 'interactive Pi terminal'),
            ('spawn', ['--print'], 'persistent Pi conversation'),
            ('spawn', ['--name=elsewhere'], 'Pass --name'),
            ('spawn', ['--name', 'elsewhere'], 'agent name'),
            ('spawn', ['--model', 'elsewhere'], 'selected model'),
            ('resume', ['--fork', 'another'], 'persistent Pi conversation'),
            ('resume', ['--session', 'another.jsonl'], 'exact conversation'),
            ('resume', ['--continue'], 'persistent Pi conversation'),
        ):
            with self.subTest(mode=mode, options=options):
                adapter = self.adapter(**{mode + '_args': options})
                with self.assertRaisesRegex(LaunchRefused, f'settings.{mode}_args: .*{reason}'):
                    if mode == 'resume':
                        adapter.resume(self.session_handle(), context)
                    else:
                        adapter.spawn(context)
        previous_workspace = self.work / 'before-move'
        adapter = self.adapter()
        session = self.session_handle(workspace=previous_workspace)
        with self.assertRaisesRegex(LaunchRefused, 'restore its old path or link it to the new one') as error:
            adapter.resume(session, context)
        self.assertIn(str(previous_workspace), str(error.exception))
        self.assertIn(str(self.workspace), str(error.exception))
        previous_workspace.symlink_to(self.workspace, target_is_directory=True)
        self.assertIn(str(self.session), adapter.resume(session, context).argv)

    def test_preparation_bootstrap_is_not_evidence_of_a_launched_agent(self):
        """A later name conflict otherwise leaves the unpublished Pi reservation behind."""
        self.adapter()
        saved = set(self.directory.parent.iterdir())
        check_name = lifecycle.check_available_name
        backend = Mock()

        def check(root, name, **options):
            if directory := options.get('exclude'):
                path, = directory.glob('launches/*/' + pi_launch.BOOTSTRAP_FILE)
                self.assertTrue(path.is_file())
                raise ValueError('Agent name taken during preparation')
            return check_name(root, name, **options)

        with patch.object(lifecycle, 'Tmux', return_value=backend), \
                patch.object(lifecycle, 'check_available_name', side_effect=check):
            with self.assertRaisesRegex(ValueError, 'taken during preparation'):
                lifecycle.start(self.root, name='half', harness='pi', socket_path=str(self.work / 'tmux.sock'))
        self.assertEqual(set(self.directory.parent.iterdir()), saved)
        backend.create.assert_not_called()

        # A process killed before it can run cleanup can leave the same staged files.
        (self.launch / 'bootstrap.md').write_text('base')
        (self.launch / 'task.md').write_text('task')
        (self.launch / pi_launch.BOOTSTRAP_FILE).write_text('selected')
        self.assertTrue(agents.orphaned(self.directory))
        (self.launch / 'ready').touch()
        self.assertFalse(agents.orphaned(self.directory))

    def test_pi_keeps_native_default_and_ignores_inherited_benchmark(self):
        """An old model placeholder and a shell-only benchmark setting can both reach a launch without a model."""
        adapter = self.adapter(args=['--model', '{model}'])
        ambient = {'PI_STARTUP_BENCHMARK': '1'}
        context = replace(self.context(), environment=ambient)
        command = adapter.spawn(context)
        self.assertNotIn('--model', command.argv)
        self.assertIn('PI_STARTUP_BENCHMARK', command.unset_env)
        with patch.dict(os.environ, ambient):
            self.assertNotIn('PI_STARTUP_BENCHMARK', runner.launch_environment({
                'env': {'MV2_CLI': '/bin/mv2', **command.environment}, 'unset_env': command.unset_env,
            }))
            self.assertFalse(any('PI_STARTUP_BENCHMARK' in problem for _, problem in doctor.check(self.root)))
            backend = Mock()
            local_socket = str(self.work / 'tmux.sock')
            backend.create.return_value = {'socket': local_socket, 'session': '$1', 'pane': '%1'}
            with patch.object(lifecycle, 'Tmux', return_value=backend):
                launched = lifecycle.start(self.root, name='worker', harness='pi', socket_path=local_socket)
        self.assertIsNone(launched['model'])
        self.adapter(env={'PI_STARTUP_BENCHMARK': 'true'})
        problems = [problem for _, problem in doctor.check(self.root) if 'PI_STARTUP_BENCHMARK' in problem]
        self.assertTrue(problems, problems)
        self.assertTrue(all(f'{self.definition}: settings.env:' in problem for problem in problems))
        with self.assertRaisesRegex(LaunchRefused, 'Remove PI_STARTUP_BENCHMARK'):
            harnesses.load(self.root, 'pi').spawn(self.context())

    def test_argument_model_is_recorded_and_doctor_checks_unsafe_flags(self):
        """A raw Pi model must survive resume and its conflict with a named target must stop the launch."""
        # The empty runner fixture is not a saved agent.
        self.launch.rmdir()
        self.launch.parent.rmdir()
        self.directory.rmdir()
        self.adapter(args=['--model', 'provider/test'], model='default')
        backend = Mock()
        socket = str(self.work / 'tmux.sock')
        backend.create.return_value = {'socket': socket, 'session': '$1', 'pane': '%1'}
        with patch.object(lifecycle, 'Tmux', return_value=backend):
            agent = lifecycle.start(self.root, name='worker', harness='pi', socket_path=socket)
            directory = agents.directory(self.root, agent['id'])
            saved = read(directory / 'properties.json')
            self.assertEqual(saved['model'], 'provider/test')
            with self.assertRaisesRegex(ValueError, 'selected model'):
                lifecycle.start(self.root, name='other', harness='pi', model='elsewhere', socket_path=socket)
            before = (directory / 'runtime.json').read_bytes()
            message = mailbox.append_message(directory, '@literal', {'kind': 'person'}, delivery='steer')
            session = {'type': 'session', 'id': self.native, 'cwd': str(self.workspace)}
            (directory / 'session.jsonl').write_text(json.dumps(session) + '\n')
            with patch.object(lifecycle, 'observe', return_value={'live': 'dormant'}), \
                    patch.object(lifecycle, '_wake_socket', return_value=socket), \
                    patch.object(lifecycle.native, 'framed_text', return_value='@literal'):
                with self.assertRaisesRegex(ValueError, 'beginning with @'):
                    lifecycle.start(self.root, resume=agent['id'], resume_message_id=message['id'], socket_path=socket)
            self.assertEqual((directory / 'runtime.json').read_bytes(), before)
            _, tracking = mailbox.message_record(directory, message['id'])
            self.assertFalse(tracking.get('attempts'))
        self.assertFalse(any('selected model' in problem for _, problem in doctor.check(self.root)))
        self.adapter(args=['--name', 'worker'])
        self.assertFalse(any('keep the agent name' in problem for _, problem in doctor.check(self.root)))
        self.adapter(args=['--name', 'someone-else'])
        names = [problem for _, problem in doctor.check(self.root) if 'keep the agent name' in problem]
        self.assertEqual(len(names), 1, names)
        self.assertIn('(resume worker, wake worker)', names[0])
        self.adapter(resume_args=['--print'])
        problems = doctor.check(self.root)
        self.assertTrue(any('settings.resume_args:' in problem and 'persistent Pi conversation' in problem
                            for _, problem in problems), problems)

    def extension_plugin(self, name, environment):
        code = f"""from multiverse.plugins import api
def register(mv):
    @mv.launch.contribute('pi')
    def contribute(info):
        return api.Contribution(environment={environment!r})
"""
        directory = self.write_plugin(name, {
            'module': 'plugin', 'extends': ['launch', 'statusline'], 'permissions': ['harness.pi'],
            'harnesses': {'pi': [{'extension': 'extension.ts'}]}, 'statusline': {name: {}},
        }, {'plugin.py': code, 'extension.ts': '// fixture'})
        self.enable(name)
        return str(directory / 'extension.ts')

    def candidate(self, *, bridge=True):
        broken = self.extension_plugin('broken', {'BROKEN_ENV': '1', 'SHARED_ENV': 'same', 'BASE_ENV': 'keep'})
        good = self.extension_plugin('good', {'GOOD_ENV': '1', 'SHARED_ENV': 'same'})
        person = self.workspace / 'person.ts'
        person.write_text('// fixture')
        adapter = self.adapter(args=['--extension', 'person.ts'], env={'BASE_ENV': 'keep'}, inbox_bridge=bridge)
        with patch.object(harness, 'version_of', return_value=(0, 84, 3)) as version:
            command = adapter.spawn(self.context())
        version.assert_called_once_with(sys.executable)
        return adapter, command, broken, good, str(person)

    @staticmethod
    def diagnostic(path, problem='extension factory failed'):
        return f'Error: Failed to load extension "{path}": {problem}\n\n{pi_launch._HINT}\n'

    def test_only_complete_owned_pre_input_failures_prove_a_retry(self):
        """A generic startup exit or an already used session must never submit the initial input again."""
        adapter, command, broken, good, person = self.candidate(bridge=False)
        data = command.startup_retry.data
        evidence = {'argv': list(command.argv), 'exit_code': 1, 'plugins': command.plugins}
        for error, exit_code in (
            ('unrelated exception\n' + pi_launch._HINT, 1),
            (self.diagnostic(broken).splitlines()[0], 1),
            (self.diagnostic(person), 1),
            (self.diagnostic(broken, 'Tool "collision" conflicts with /some/other/extension.ts'), 1),
            (self.diagnostic(broken), 2),
        ):
            with self.subTest(error=error, exit_code=exit_code):
                self.assertIsNone(adapter.startup_replacement({**evidence, 'text': error, 'exit_code': exit_code}, data))
        self.assertIsNone(adapter.startup_replacement({**evidence, 'text': self.diagnostic(broken)},
                                                       {**data, 'version': [0, 84, 4]}))
        conflict = self.diagnostic(broken, f'Tool "collision" conflicts with {good}')
        replacement = adapter.startup_replacement({**evidence, 'text': conflict}, data)
        self.assertEqual({name for name, row in replacement.plugins['plugins'].items() if row['state'] == 'skipped'},
                         {'broken', 'good'})
        self.assertIn('person.ts', replacement.argv)
        self.session.write_text('{"type":"session"}\n{"type":"message"}\n')
        self.assertIsNone(adapter.startup_replacement({**evidence, 'text': conflict}, data))

    def test_runner_retries_the_selected_pi_plan_once(self):
        """Omitting just an extension would leak the omitted plugin's environment, instructions and status items."""
        adapter, command, broken, good, person = self.candidate()
        # Simulate an earlier candidate's proof. It must not transfer if a
        # requirement has been removed and permits a replacement to start.
        command = replace(command, proved_plugins=('broken',))
        request = lifecycle._request(list(command.argv), {'MV2_LAUNCH_ID': self.launch.name}, command,
                                     asdict(command.control_endpoint), None)
        properties = {'id': self.directory.name, 'native_session_id': None}
        facts = {'launch_id': self.launch.name, 'state': 'running', 'pid': 101, 'startup_delivery': 'waiting',
                 'plugins': command.plugins}
        write(self.directory / 'properties.json', properties)
        write(self.launch / 'request.json', request)
        request = read(self.launch / 'request.json')
        write(self.directory / 'runtime.json', facts)
        items = self.directory / 'status-items'
        items.mkdir()
        (items / 'good.txt').write_text('kept')
        (items / 'broken.txt').write_text('left out')
        backend = Mock()
        diagnostic = self.diagnostic(broken, f'Flag "--collision" conflicts with {person}')
        backend.run.return_value = diagnostic
        child = Mock(pid=101)
        child.poll.return_value = 1

        def start(selected):
            self.assertEqual(read(self.launch / 'request.json'), selected)
            self.assertNotIn('proved_plugins', selected)
            self.assertNotIn(broken, selected['argv'])
            self.assertIn(good, selected['argv'])
            self.assertIn('person.ts', selected['argv'])
            self.assertIn(str(PiAdapter.package / 'extension.ts'), selected['argv'])
            self.assertEqual(selected['control_endpoint'], request['control_endpoint'])
            self.assertEqual(selected['env'], {'MV2_LAUNCH_ID': self.launch.name, 'GOOD_ENV': '1',
                                               'SHARED_ENV': 'same', 'BASE_ENV': 'keep'})
            self.assertEqual((self.launch / pi_launch.BOOTSTRAP_FILE).read_text(), self.bootstrap.render({'broken'}))
            record = agents.runtime(self.directory)
            self.assertEqual(record['plugins']['plugins']['broken']['state'], 'skipped')
            self.assertEqual(record['plugins']['plugins']['good']['state'], 'loaded')
            self.assertEqual([item['plugin'] for item in record['plugins']['status_items']], ['good'])
            self.assertEqual([path.name for path in items.iterdir()], ['good.txt'])
            self.assertIn(broken, record['startup_retry']['output'])
            row = {'name': 'worker', 'harness': 'pi', 'live': 'dormant', 'runtime': record}
            with patch.object(inspect, 'facts', return_value=row), patch.object(inspect, 'run', return_value=''):
                summary = inspect.cli_run(self.root, agent=self.directory.name, json=True)
            self.assertEqual([note for note in summary['notices'] if 'plugin broken' in note],
                             ['Restarting Pi without plugin broken. Pi refused its extension before starting the conversation.'])
            return Mock(pid=102)

        with patch('multiverse.terminal.tmux.owned', return_value=(backend, '%1')):
            for extra in ({'native_bridge': 'pi-socket-v1'}, {'startup_delivery': 'ready'}):
                write(self.directory / 'runtime.json', {**facts, **extra})
                blocked = Mock()
                self.assertIsNone(runner.retry_startup(self.launch, request, adapter, child, .1, blocked, native_id=None))
                blocked.assert_not_called()
            write(self.directory / 'runtime.json', facts)
            # A hidden earlier error might belong to the base launch rather than the named plugin.
            for prefix in ('Warning: earlier\n' * runner.OUTPUT_LINES, 'x' * runner.OUTPUT_BYTES + '\n'):
                backend.run.return_value = prefix + diagnostic
                blocked = Mock()
                self.assertIsNone(runner.retry_startup(self.launch, request, adapter, child, .1, blocked, native_id=None))
                blocked.assert_not_called()
            backend.run.return_value = diagnostic
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as bound:
                bound.bind(request['control_endpoint']['address'])
                blocked = Mock()
                self.assertIsNone(runner.retry_startup(self.launch, request, adapter, child, .1, blocked, native_id=None))
                blocked.assert_not_called()
            (self.work / 'pi.sock').unlink()
            requirements.change(self.root, 'broken', True)
            before = (self.directory / 'runtime.json').read_bytes()
            blocked = Mock()
            with self.assertRaisesRegex(ValueError, 'required launch plugins broken'):
                runner.retry_startup(self.launch, request, adapter, child, .1, blocked, native_id=None)
            blocked.assert_not_called()
            self.assertEqual((self.directory / 'runtime.json').read_bytes(), before)
            self.assertEqual(read(self.launch / 'request.json'), request)
            requirements.change(self.root, 'broken', False)
            selected, _ = runner.retry_startup(self.launch, request, adapter, child, .1, start, native_id=None)
            self.assertIsNone(runner.retry_startup(self.launch, selected, adapter, child, .1, start, native_id=None))
        write(self.directory / 'runtime.json', {**facts, 'native_bridge': 'pi-socket-v1'})
        child.poll.return_value = None
        self.assertTrue(runner.wait_startup_candidate(self.directory, self.launch.name, child,
                                                      runner.time.monotonic(), bridge_ready=True))
        child.wait.assert_not_called()

    def test_replacement_child_gets_the_selected_environment(self):
        """The runner can publish a correct replacement record and still pass the discarded environment to Pi."""
        from multiverse.runtime import registration

        self.session_handle()
        _, command, broken, _, _ = self.candidate(bridge=False)
        request = lifecycle._request(list(command.argv),
            {'MV2_UNIVERSE': str(self.root), 'MV2_CLI': '/bin/mv2', 'MV2_LAUNCH_ID': self.launch.name},
            command, None, None)
        write(self.directory / 'properties.json', {'harness': 'pi', 'id': self.directory.name,
                                                   'native_session_id': self.native})
        write(self.launch / 'request.json', request)
        write(self.directory / 'runtime.json', {'launch_id': self.launch.name, 'state': 'running',
                                                'plugins': command.plugins})
        backend = Mock()
        backend.run.return_value = self.diagnostic(broken)
        first, second = Mock(pid=101), Mock(pid=102)
        for child in (first, second):
            child.poll.return_value = child.wait.return_value = 1
        with patch.object(runner.sys, 'argv', ['runner', str(self.launch)]), \
                patch.object(registration, 'wait_for_release'), \
                patch.object(runner, 'process_started', return_value=None), \
                patch.object(runner, 'launch_diagnostic', return_value={}), \
                patch.object(lifecycle, '_event'), \
                patch('multiverse.terminal.tmux.owned', return_value=(backend, '%1')), \
                patch.object(runner.subprocess, 'Popen', side_effect=(first, second)) as popen:
            self.assertEqual(runner.main(), 1)
        before, after = (call.kwargs['env'] for call in popen.call_args_list)
        self.assertEqual(before['BROKEN_ENV'], '1')
        self.assertNotIn('BROKEN_ENV', after)
        self.assertEqual(after['GOOD_ENV'], '1')
