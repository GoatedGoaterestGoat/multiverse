"""Shared launch preparation with a fake adapter and no native sessions."""
from contextlib import chdir
from dataclasses import replace
import os
import sys
from types import MappingProxyType
from unittest.mock import Mock, patch

from multiverse import harnesses, plugins
from multiverse.harnesses.base import ConfiguredAdapter
from multiverse.harnesses.launch_config import merge_native_settings
from multiverse.harnesses.types import (BridgeUnavailable, CommandSpec, LaunchRefused, ModelCheck, NativeEndpoint,
                                        SharedServiceSpec, StartupRetrySpec)
from multiverse.plugins import requirements
from multiverse.runtime import lifecycle, native, required_plugins
from multiverse.store import read, write
from multiverse.tools import doctor, inspect
from multiverse.universe import agents, mailbox
from test_multiverse import BaseTest


class PlanAdapter(ConfiguredAdapter):
    package = harnesses.PACKAGES / 'claude'
    supports_native_settings = supports_bridge = plans_bootstrap = True
    resume_prompt_args = ('--', '{task}')
    delivery_attempt_ids = True
    storage_env = ('CLAUDE_CONFIG_DIR',)
    managed_launch_environment = ('PLAN_MODE',)

    def validate_launch(self, check):
        options = self.launch_arguments(check.mode)
        if '--untracked-mode' in options.mode_args:
            raise LaunchRefused(f'{check.definition}: Remove --untracked-mode from settings.{check.mode}_args')
        if check.has_task and '--prompt' in options.args:
            raise LaunchRefused(f'{check.definition}: Remove --prompt from settings.args and use the tracked task')
        if '--other-session' in options.mode_args and check.session and check.session.native_id:
            raise LaunchRefused(f'{check.definition}: Remove --other-session from settings.resume_args to keep the saved conversation')

    def _launch_command(self, context):
        assert context.plugin_answers is not None
        # Mode-specific preparation before rendering the startup prompt.
        context.plugin_answers.setdefault(True, ('omitted',))
        context.plugin_answers.setdefault(False, ())
        bridge_text = context.with_bootstrap(context.plugin_answers[True]).values['bootstrap']
        plain_text = context.with_bootstrap(context.plugin_answers[False]).values['bootstrap']
        plain = CommandSpec((sys.executable, '-c', 'pass', plain_text),
                            environment={'MODE': 'plain', 'PLAIN_ONLY': 'yes'},
                            unset_env=('PLAIN_UNSET',), native_mode={'policy': 'auto', 'mode': 'plain'})
        bridge = replace(plain, argv=(sys.executable, '-c', 'pass', bridge_text),
                         environment={'MODE': 'bridge', 'BRIDGE_ONLY': 'yes'},
                         unset_env=('BRIDGE_UNSET',), fallback=plain,
                         native_mode={'policy': 'auto', 'mode': 'bridge'},
                         shared_service=SharedServiceSpec((sys.executable,), 'address', ('cli', 'service'),
                                                          environment={'BRIDGE_SERVICE_ONLY': 'yes'}))
        return bridge


class SelectionAdapter(ConfiguredAdapter):
    package = PlanAdapter.package
    supports_launch_effort = True
    resume_prompt_args = ('--', '{task}')

    def select_launch_options(self, check, *, explicit_model, explicit_effort):
        sources = self.launch_arguments(check.mode)
        arguments = (*sources.args, *sources.mode_args)
        raw = dict(zip(arguments[::2], arguments[1::2]))
        model, effort = raw.get('--test-model'), raw.get('--test-effort')
        model = 'chosen' if model == 'alias' else model
        effort = 'high' if effort == 'deep' else effort
        if model is not None and explicit_model not in (None, model):
            raise LaunchRefused('The test model conflicts with the explicit model')
        if effort is not None and explicit_effort not in (None, effort):
            raise LaunchRefused('The test effort conflicts with the explicit effort')
        return model or check.model, effort or check.effort

    def check_model(self, model, *, effort=None, environment):
        ok = effort in (None, 'high') and (model != 'plain-model' or effort is None)
        return ModelCheck(ok=ok, model=model, effort=effort, verified=True,
                          reason=None if ok else 'The model does not take that effort')

    def _launch_command(self, context):
        assert (context.check.model, context.check.effort) == (context.model, context.effort)
        assert context.check.values['model'] == (context.model or '')
        command = super()._launch_command(context, recipe=self.launch_arguments(context.mode).recipe)
        if context.effort:
            command = replace(command, argv=(command.argv[0], '--effort', context.effort, *command.argv[1:]))
        return command


class LaunchConfigTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.name = 'plan-test'
        self.definition = self.root / 'harnesses' / self.name / 'harness.json'
        self.socket = str(self.work / 'tmux.sock')
        self.configure()
        self.backend = Mock()
        self.backend.create.return_value = {'socket': self.socket, 'session': '$1', 'pane': '%1'}
        self.enterContext(patch.dict(harnesses.BUILTINS, {self.name: PlanAdapter}))
        self.enterContext(patch.object(lifecycle, 'Tmux', return_value=self.backend))
        self.enterContext(patch.object(lifecycle, 'observe', return_value={'live': 'dormant'}))
        self.enterContext(patch('multiverse.terminal.recovery.observe', return_value=('', None)))
        self.enterContext(patch.object(native, 'start_shared_service', side_effect=BridgeUnavailable('Fake service unavailable')))

    def configure(self, **settings):
        write(self.definition, {'schema': 2, 'adapter': self.name,
                                'settings': {'executable': sys.executable, **settings}})

    def start(self, **options):
        return lifecycle.start(self.root, harness=self.name, socket_path=self.socket, **options)

    def test_required_plugins_need_proof_and_refused_wakes_keep_their_input(self):
        """A loaded plugin record could let a wake start without its required contribution."""
        existing = self.start(name='worker')
        directory = agents.directory(self.root, existing['id'])
        before = agents.runtime(directory)
        plan = PlanAdapter._launch_command

        def displayed(adapter, context):
            command = plan(adapter, context)
            return replace(command, plugins={'plugins': {'sandbox': {'state': 'loaded', 'added': ['environment']}},
                                             'status_items': []})

        requirements.change(self.root, 'sandbox', True)
        with patch.object(PlanAdapter, '_launch_command', displayed):
            with self.assertRaisesRegex(ValueError, 'required launch plugins sandbox'):
                self.start(name='new', task='keep this task')
            files = list((self.root / 'state').glob('startup-task-*'))
            self.assertEqual([file.read_text() for file in files], ['keep this task'])
            for queue in (False, True):
                with self.subTest(queue=queue):
                    message = mailbox.append_message(directory, 'keep this wake', {'kind': 'person'},
                                                     delivery='follow-up' if queue else 'steer')
                    mailbox.update_message(directory, message['id'], submission_state='pending')
                    with self.assertRaisesRegex(ValueError, 'required launch plugins sandbox'):
                        self.start(resume=existing['id'], resume_message_id=message['id'], _queue_wake=queue)
                    saved, tracking = mailbox.message_record(directory, message['id'])
                    self.assertEqual(saved['text'], 'keep this wake')
                    self.assertEqual(tracking.get('submission_state'), 'pending')
            self.assertEqual(agents.runtime(directory)['launch_id'], before['launch_id'])
            refusal = agents.runtime(directory)['required_plugin_refusal']
            self.assertIn('required launch plugins sandbox', refusal['reason'])
            requirements.change(self.root, 'sandbox', False)
            inspected = inspect.cli_run(self.root, agent=existing['id'], json=True)
            self.assertIn(f"Launch refused at {refusal['at']}: {refusal['reason']}", inspected['notices'])

    def test_required_plugins_are_checked_on_the_selected_command_and_its_fallback(self):
        """The connected plan's proof does not transfer to a plain fallback or a newly prepared command."""
        plan = PlanAdapter._launch_command

        def proved(adapter, context):
            command = plan(adapter, context)
            return replace(command, proved_plugins=('sandbox',))

        requirements.change(self.root, 'sandbox', True)
        with patch.object(PlanAdapter, '_launch_command', proved):
            with patch.dict(os.environ, {'MV2_PLUGINS': 'off'}):
                self.backend.create.reset_mock()
                with self.assertRaisesRegex(ValueError, 'disabled by MV2_PLUGINS'):
                    self.start(name='disabled')
                self.backend.create.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, 'required launch plugins sandbox'):
                self.start(name='unproved-fallback')
            with patch.object(native, 'start_shared_service', return_value=NativeEndpoint('unix-websocket', '/native')):
                chosen = self.start(name='connected')
                directory = agents.directory(self.root, chosen['id'])
                request = read(directory / 'launches' / chosen['runtime']['launch_id'] / 'request.json')
                self.assertEqual(request['proved_plugins'], ['sandbox'])
                self.assertIsNone(request['fallback'])
                self.assertIn('required launch plugins sandbox', request['fallback_refusal'])

                def second_unproved(adapter, context):
                    return plan(adapter, context) if context.executor else proved(adapter, context)

                with patch.object(PlanAdapter, '_launch_command', second_unproved), \
                        patch.object(PlanAdapter, 'finalize_launch_argv', create=True) as finalize:
                    with self.assertRaisesRegex(RuntimeError, 'required launch plugins sandbox'):
                        self.start(name='lost-proof')
                    finalize.assert_not_called()

    def test_requirements_are_checked_again_after_the_argument_finalizer(self):
        """A policy change during argv finalization could release a request whose proof is no longer sufficient."""
        def finalize(command, *, tmux_socket):
            requirements.change(self.root, 'sandbox', True)
            return command.argv

        with patch.object(PlanAdapter, 'finalize_launch_argv', side_effect=finalize, create=True):
            with self.assertRaisesRegex(RuntimeError, r'Use connected Claude\. Failed record preserved') as refused:
                self.start(name='late-policy', task='keep the task')
        self.assertIn('required launch plugins sandbox', str(refused.exception))
        directory = agents.directory(self.root, 'late-policy')
        facts = agents.runtime(directory)
        launch = directory / 'launches' / facts['launch_id']
        self.assertEqual(facts['state'], 'failed')
        self.assertEqual((launch / 'task.md').read_text(), 'keep the task')
        self.assertFalse((launch / 'request.json').exists())
        self.assertFalse((launch / 'ready').exists())

    def test_required_plugin_diagnostics_follow_the_selected_candidate(self):
        """A fallback or a request recheck could report the primary candidate's reason."""
        requirements.change(self.root, 'guard', True)
        plain = CommandSpec((sys.executable,), native_mode={'mode': 'plain'},
                            plugin_proof_problems=MappingProxyType({'guard': 'Hooks are off in the fallback'}))
        bridge = CommandSpec((sys.executable,), fallback=plain, proved_plugins=('guard',),
                             plugin_proof_problems={'guard': 'Primary-only reason'})
        serialized = lifecycle._request(bridge.argv, {}, bridge, None, None, family='claude')
        self.assertEqual(serialized['fallback']['plugin_proof_problems'], dict(plain.plugin_proof_problems))
        with patch.object(plugins, 'required_plugin_problems', return_value={}, create=True) as catalog:
            chosen = required_plugins.select(self.root, bridge, family='claude')
            self.assertIsNone(chosen.fallback)
            self.assertIn('This plain launch cannot verify required plugins.', chosen.fallback_refusal)
            self.assertIn('Hooks are off in the fallback', chosen.fallback_refusal)
            self.assertNotIn('Primary-only reason', chosen.fallback_refusal)
            catalog.assert_called_once_with(self.root, ['guard'])
            request = lifecycle._request(plain.argv, {}, plain, None, None, family='claude')
            with self.assertRaisesRegex(required_plugins.Refused, 'Hooks are off in the fallback'):
                required_plugins.check_request(self.root, request)
            with self.assertRaisesRegex(required_plugins.Refused, 'This harness cannot verify required plugins'):
                required_plugins.select(self.root, CommandSpec((sys.executable,)), family='codex')
            codex = CommandSpec((sys.executable,))
            request_codex = lifecycle._request(codex.argv, {}, codex, None, None, family='codex')
            with self.assertRaisesRegex(required_plugins.Refused, 'This harness cannot verify required plugins'):
                required_plugins.check_request(self.root, request_codex)
            catalog.return_value = {'guard': 'Off here. Run mv2 plugins enable guard'}
            with self.assertRaisesRegex(required_plugins.Refused, 'Run mv2 plugins enable guard') as refused:
                required_plugins.check_request(self.root, request)
            self.assertNotIn('Hooks are off', str(refused.exception))
            catalog.return_value = ['unusable']
            with self.assertRaisesRegex(required_plugins.Refused, 'Hooks are off in the fallback'):
                required_plugins.check_request(self.root, request)
            for error in (OSError('Catalog changed'), TypeError('Bad diagnostic')):
                catalog.side_effect = error
                with self.assertRaisesRegex(required_plugins.Refused, 'Hooks are off in the fallback'):
                    required_plugins.check_request(self.root, request)

    def test_doctor_checks_required_plugins_in_the_saved_workspace(self):
        """An agent's project settings can prevent required proof even when the default workspace allows it."""
        saved = self.work / 'saved-workspace'
        saved.mkdir()
        worker = self.start(name='worker')
        properties = agents.directory(self.root, worker['id']) / 'properties.json'
        write(properties, {**read(properties), 'workspace': str(saved)})
        self.backend.create.reset_mock()

        def check(adapter, launch):
            if launch.workspace == saved:
                return 'Claude hooks are off in the saved workspace'

        with patch.object(PlanAdapter, 'required_plugin_problem', check, create=True):
            without_requirements = doctor.run(self.root)
            self.assertFalse(any('Claude hooks are off' in problem for problem in without_requirements['problems']))
            self.assertFalse(any('Proof is checked at launch' in note for note in without_requirements.get('notes', ())))
            requirements.change(self.root, 'guard', True)
            report = doctor.run(self.root)
        problems = report['problems']
        self.assertTrue(any('Proof is checked at launch' in note for note in report['notes']))
        self.assertEqual(sum('Claude hooks are off' in problem for problem in problems), 1)
        self.assertTrue(any('Claude hooks are off' in problem and 'resume worker' in problem for problem in problems))
        problems = doctor.run(self.root)['problems']
        self.assertTrue(any(str(self.definition) in problem and 'cannot verify required launch plugins guard' in problem
                            for problem in problems))
        with patch.object(PlanAdapter, 'required_plugin_problem', side_effect=RuntimeError('Broken hook'), create=True):
            problems = doctor.run(self.root)['problems']
        self.assertTrue(any('Could not check required plugins (RuntimeError)' in problem for problem in problems))
        self.backend.create.assert_not_called()

    def test_bad_native_selections_are_refused_before_command_preparation(self):
        """A malformed selection could reach argv rendering or be refused later for an unrelated reason."""
        self.enterContext(patch.dict(harnesses.BUILTINS, {self.name: SelectionAdapter}))
        bad_pair = 'adapter must select a model and an effort'
        bad_model = 'adapter selected an invalid model name'
        bad_effort = 'adapter selected an invalid effort level'
        cases = (
            (['chosen', None], True, bad_pair),
            (('chosen',), True, bad_pair),
            ((7, None), True, bad_model),
            ((' ', None), True, bad_model),
            (('bad\0model', None), True, bad_model),
            (('chosen', 7), True, bad_effort),
            (('chosen', ''), True, bad_effort),
            (('chosen', 'default'), True, bad_effort),
            (('chosen', 'two words'), True, bad_effort),
            (('chosen', 'high\x01'), True, bad_effort),
            (('chosen', 'high'), False, 'adapter does not support --effort'),
        )
        for selection, supports_effort, reason in cases:
            with self.subTest(selection=selection), \
                    patch.object(SelectionAdapter, 'select_launch_options', return_value=selection), \
                    patch.object(SelectionAdapter, 'supports_launch_effort', supports_effort), \
                    patch.object(SelectionAdapter, '_launch_command',
                                 side_effect=AssertionError('Bad selection reached command preparation')) as prepare:
                with self.assertRaisesRegex(ValueError, reason) as error:
                    self.start(name='bad-selection')
                self.assertIn(str(self.definition), str(error.exception))
                prepare.assert_not_called()
        self.backend.create.assert_not_called()

    def test_legacy_adapter_effort_requires_a_model_before_command_preparation(self):
        """An adapter without a selection hook still needs core to refuse effort without a model."""
        with patch.object(PlanAdapter, 'supports_launch_effort', True, create=True), \
                patch.object(PlanAdapter, '_launch_command',
                             side_effect=AssertionError('Effort without a model reached command preparation')) as prepare:
            with self.assertRaisesRegex(ValueError, '^Give --model with --effort'):
                self.start(name='no-model', effort='high')
            prepare.assert_not_called()
        self.backend.create.assert_not_called()

    def test_native_options_are_rendered_checked_and_recorded(self):
        """A raw choice can replace an adapter default but must reach the same model and effort checks as CLI choices."""
        self.enterContext(patch.dict(harnesses.BUILTINS, {self.name: SelectionAdapter}))
        self.configure(model='factory', args=['--test-model', 'alias', '--test-effort', 'deep'])
        selected = []
        choose = SelectionAdapter.select_launch_options

        def observe(adapter, check, **explicit):
            selected.append((check, explicit))
            return choose(adapter, check, **explicit)

        with patch.object(SelectionAdapter, 'select_launch_options', observe):
            result = self.start(name='worker', task='tracked task')
            directory = agents.directory(self.root, result['id'])
            properties = read(directory / 'properties.json')
            facts = read(directory / 'runtime.json')
            request = read(directory / 'launches' / facts['launch_id'] / 'request.json')
            self.assertEqual((properties['model'], properties['effort']), ('chosen', 'high'))
            self.assertEqual(request['argv'][1:3], ['--effort', 'high'])
            self.assertEqual(request['argv'][-4:], ['--model', 'chosen', '--', 'tracked task'])
            self.assertNotIn('--test-model', request['argv'])
            self.assertNotIn('--test-effort', request['argv'])
            check, explicit = selected[0]
            self.assertEqual((check.model, check.effort), ('factory', None))
            self.assertEqual(explicit, {'explicit_model': None, 'explicit_effort': None})
            self.assertEqual(check.values['session_id'], properties['native_session_id'])
            with self.assertRaisesRegex(ValueError, 'test effort conflicts'):
                self.start(resume=result['id'], effort='default')
            check, explicit = selected[-1]
            self.assertIsNone(check.effort)
            self.assertEqual(explicit, {'explicit_model': 'chosen', 'explicit_effort': 'default'})
            with self.assertRaisesRegex(ValueError, 'test model conflicts'):
                self.start(name='explicit', model='elsewhere')

            checked = len(selected)
            self.assertFalse(any(str(self.definition) in problem for _, problem in doctor.check(self.root)))
            saved = [(check, explicit) for check, explicit in selected[checked:] if check.values.get('name') == 'worker']
            self.assertTrue(saved)
            self.assertEqual(saved[0][0].values['session_id'], properties['native_session_id'])
            self.assertEqual(saved[0][0].values['session_file'], str(directory / 'session.jsonl'))
            self.assertEqual(saved[0][1], {'explicit_model': 'chosen', 'explicit_effort': 'high'})

        self.configure(args=['--test-model', 'alias'])
        raw_model = self.start(name='model-for-effort', effort='high')
        self.assertEqual((raw_model['model'], raw_model['effort']), ('chosen', 'high'))
        with self.assertRaisesRegex(ValueError, 'does not take that effort'):
            self.start(name='bad-effort', effort='low')
        self.configure(args=['--test-effort', 'deep'])
        with self.assertRaisesRegex(ValueError, 'Give --model with --effort'):
            self.start(name='no-model')

    def test_a_definition_effort_cannot_be_dropped_as_inherited(self):
        """Changing model may clear a saved effort but cannot silently erase an equal harness option."""
        self.enterContext(patch.dict(harnesses.BUILTINS, {self.name: SelectionAdapter}))
        result = self.start(name='worker', model='chosen', effort='high')
        directory = agents.directory(self.root, result['id'])
        before = (directory / 'properties.json').read_bytes()
        self.configure(args=['--test-effort', 'deep'])
        self.backend.create.reset_mock()
        with self.assertRaisesRegex(ValueError, 'does not take that effort') as error:
            self.start(resume=result['id'], model='plain-model')
        self.assertIn(str(self.definition), str(error.exception))
        self.assertNotIn('--effort default', str(error.exception))
        self.backend.create.assert_not_called()
        self.assertEqual((directory / 'properties.json').read_bytes(), before)
        self.configure()
        resumed = self.start(resume=result['id'], model='plain-model')
        self.assertEqual((resumed['model'], resumed['effort']), ('plain-model', None))

    def test_native_settings_and_explicit_argument_sources(self):
        """Keep source labels and literal settings when arguments contain placeholders or look like managed options."""
        self.configure(args=['--something', '{name}'], spawn_args=['--more', '--name'],
                       native_settings={'path': '{name}', 'nested': {'rules': ['one']}})
        adapter = harnesses.load(self.root, self.name)
        spawn = adapter.launch_arguments('spawn')
        self.assertEqual(spawn.args, ('--something', '{name}'))
        self.assertEqual(spawn.mode_args, ('--more', '--name'))
        self.assertNotIn('--something', spawn.recipe)
        self.assertEqual(adapter.launch_arguments('resume').mode_args, ())
        self.assertEqual(adapter.native_settings['path'], '{name}')
        added = {'nested': {'rules': ['two']}}
        self.assertEqual(merge_native_settings(adapter.native_settings, added, additive={('nested', 'rules')}),
                         {'path': '{name}', 'nested': {'rules': ['one', 'two']}})
        self.assertEqual(adapter.native_settings['nested']['rules'], ['one'])
        for value in (['two'], [True], 'secret value'):
            with self.subTest(value=value), self.assertRaisesRegex(LaunchRefused, r'^Conflicting native settings at nested\.rules\.'):
                merge_native_settings(adapter.native_settings, {'nested': {'rules': value}})
        with self.assertRaises(LaunchRefused):
            merge_native_settings({'flag': [True]}, {'flag': [1]})

    def test_the_same_preflight_protects_tasks_and_existing_wake_receipts(self):
        """A doctor-only or late launch check would miss a conflicting saved target or consume its queued input."""
        launched = self.start(name='saved')
        directory = agents.directory(self.root, launched['id'])
        runtime_before = (directory / 'runtime.json').read_bytes()
        message = mailbox.append_message(directory, 'wake body', {'kind': 'person'}, delivery='steer')
        self.backend.reset_mock()
        self.configure(args=['--prompt'], resume_args=['--other-session'])
        with self.assertRaisesRegex(ValueError, 'settings.args.*Saved input'):
            self.start(name='task', task='original body')
        saved = list((self.root / 'state').glob('startup-task-*'))
        self.assertEqual([path.read_text() for path in saved], ['original body'])
        self.assertNotIn('task', [row['name'] for row in lifecycle.listing(self.root)])

        for queued in (False, True):
            with self.subTest(queued=queued), self.assertRaisesRegex(ValueError, 'Remove --prompt'):
                self.start(resume=launched['id'], resume_message_id=message['id'], _queue_wake=queued)
        prompt_problem, = [problem for problem in doctor.run(self.root)['problems'] if 'Remove --prompt' in problem]
        self.assertIn('spawn with task', prompt_problem)
        self.assertNotIn('(spawn,', prompt_problem)
        self.configure(resume_args=['--other-session'])
        with self.assertRaisesRegex(ValueError, 'settings.resume_args'):
            self.start(resume=launched['id'], resume_message_id=message['id'])
        self.backend.create.assert_not_called()
        self.assertEqual((directory / 'runtime.json').read_bytes(), runtime_before)
        _, tracking = mailbox.message_record(directory, message['id'])
        self.assertEqual(tracking.get('submission_state', 'pending'), 'pending')
        self.assertFalse(tracking.get('attempts'))

        problems = doctor.run(self.root)['problems']
        diagnostics = [problem for problem in problems if 'settings.resume_args' in problem]
        self.assertEqual(len(diagnostics), 1, diagnostics)
        self.assertIn(str(self.definition), diagnostics[0])
        self.assertIn('resume saved, wake saved, queued wake saved', diagnostics[0])

    def test_wake_into_pending_fresh_conversation_checks_spawn_args(self):
        """A wake can launch a new conversation after retirement, so its resume args are irrelevant."""
        existing = self.start(name='fresh')
        directory = agents.directory(self.root, existing['id'])
        message = mailbox.append_message(directory, 'wake body', {'kind': 'person'}, delivery='steer')
        with patch.object(agents.sessions, 'pending_fresh', return_value=True):
            self.configure(spawn_args=['--untracked-mode'])
            self.backend.reset_mock()
            with self.assertRaisesRegex(ValueError, 'settings.spawn_args'):
                self.start(resume=existing['id'], resume_message_id=message['id'])
            self.backend.create.assert_not_called()
            self.configure(resume_args=['--untracked-mode'])
            self.start(resume=existing['id'], resume_message_id=message['id'])
            self.backend.create.assert_called_once()

    def test_adapter_refusal_keeps_its_own_source(self):
        """The offending settings may be in a native file, and doctor should show that same file."""
        native_file = self.work / 'personal-settings.json'
        reason = f'{native_file}: change the unsupported permission mode'
        with patch.object(PlanAdapter, '_launch_command', side_effect=LaunchRefused(reason)):
            with self.assertRaises(ValueError) as failure:
                self.start(name='bad-personal-settings')
        self.assertEqual(str(failure.exception), reason)
        with patch.object(PlanAdapter, 'validate_launch', side_effect=LaunchRefused(reason)):
            problems = [problem for problem in doctor.run(self.root)['problems'] if reason in problem]
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith(reason), problems[0])
        self.assertNotIn('harness.json', problems[0])

    def test_checks_distinguish_saved_storage_from_ambient_values(self):
        """A legacy target's inherited variable must not look like a recorded storage selection."""
        checks, contexts = [], []
        validate = PlanAdapter.validate_launch
        prepare = PlanAdapter._launch_command

        def record_check(adapter, check):
            checks.append(check)
            return validate(adapter, check)

        def record_context(adapter, context):
            contexts.append(context)
            return prepare(adapter, context)

        with (patch.dict(os.environ, {'CODEX_SQLITE_HOME': '/caller-codex'}),
              patch.object(PlanAdapter, 'validate_launch', record_check),
              patch.object(PlanAdapter, '_launch_command', record_context)):
            initial = self.start(name='storage')
            fresh_keys = contexts[-1].storage_keys
            self.assertIn('CODEX_SQLITE_HOME', fresh_keys)
            self.assertEqual(checks[-1].storage_keys, fresh_keys)
            self.assertEqual(contexts[-1].check.storage_keys, fresh_keys)

            directory = agents.directory(self.root, initial['id'])
            properties = read(directory / 'properties.json')
            write(directory / 'properties.json',
                  {**properties, 'native_storage_environment': {'CLAUDE_CONFIG_DIR': None}})
            facts = read(directory / 'runtime.json')
            path = directory / 'launches' / facts['launch_id'] / 'request.json'
            request = read(path)
            request['env'] = {key: value for key, value in request['env'].items() if key not in fresh_keys}
            request['env']['PI_CODING_AGENT_DIR'] = '/recorded-pi'
            request['unset_env'] = [key for key in request['unset_env'] if key not in fresh_keys]
            write(path, request)

            checks.clear()
            doctor.check(self.root)
            self.assertTrue(any(check.mode == 'spawn' and check.storage_keys is None for check in checks))
            self.assertTrue(any(check.mode == 'resume' and check.session is None and check.storage_keys == ()
                                for check in checks))
            saved = [check for check in checks if check.session and check.session.agent_id == initial['id']]
            self.assertTrue(saved)
            self.start(resume=initial['id'])
            resumed = contexts[-1]
            selected = {'CLAUDE_CONFIG_DIR', 'PI_CODING_AGENT_DIR'}
            self.assertEqual(set(resumed.storage_keys), selected)
            for check in (*saved, resumed.check):
                self.assertEqual(set(check.storage_keys), selected)
                self.assertIsNone(check.environment['CLAUDE_CONFIG_DIR'])
                self.assertEqual(check.environment['PI_CODING_AGENT_DIR'], '/recorded-pi')
                self.assertEqual(check.environment['CODEX_SQLITE_HOME'], '/caller-codex')

    def test_unreadable_agents_do_not_hide_invalid_harnesses(self):
        """A damaged agents directory can make doctor skip the separate harness-definition checks."""
        path = self.root / 'harnesses' / 'bad-model' / 'harness.json'
        write(path, {'schema': 2, 'adapter': 'claude', 'settings': {
            'models': {'no-such-model': []},
        }})
        with patch.object(lifecycle, 'listing_records', side_effect=PermissionError('agents folder unreadable')):
            problems = doctor.run(self.root)['problems']
        self.assertTrue(any('agents folder unreadable' in problem for problem in problems), problems)
        self.assertTrue(any(str(path) in problem and 'settings.models' in problem for problem in problems), problems)

    def test_load_refusals_save_the_original_task(self):
        """An unsupported native settings object can stop loading before any task is handed to the adapter."""
        self.configure(native_settings={'path': '{literal}'})
        with patch.object(PlanAdapter, 'supports_native_settings', False):
            with self.assertRaisesRegex(ValueError, r'harness.json.*does not use settings.native_settings.*Saved input'):
                self.start(name='load-refuses', task='keep exact body')
        saved = list((self.root / 'state').glob('startup-task-*'))
        self.assertEqual([path.read_text() for path in saved], ['keep exact body'])
        self.backend.create.assert_not_called()

    def test_environment_cannot_reintroduce_parent_markers_or_unset_core_values(self):
        """The runner adds env after scrubbing, so an env conflict can silently undo identity removal."""
        for settings, named in (
            ({'env': {'CLAUDE_CODE_CHILD_SESSION': 'receipt-secret-7d'}}, 'settings.env cannot set CLAUDE_CODE_CHILD_SESSION'),
            ({'unset_env': ['PATH']}, 'settings.unset_env cannot remove PATH'),
            ({'unset_env': ['HOME']}, 'settings.unset_env cannot remove HOME'),
            ({'unset_env': ['MV2_AGENT_ID']}, 'settings.unset_env cannot remove MV2_AGENT_ID'),
            ({'unset_env': ['CLAUDE_CONFIG_DIR']}, 'settings.unset_env cannot remove CLAUDE_CONFIG_DIR'),
            ({'env': {'PLAN_MODE': 'receipt-secret-7d'}}, 'settings.env cannot set PLAN_MODE'),
            ({'unset_env': ['PLAN_MODE']}, 'settings.unset_env cannot remove PLAN_MODE'),
        ):
            with self.subTest(settings=settings):
                self.configure(**settings)
                with self.assertRaisesRegex(ValueError, named):
                    self.start(name='never-started')
                diagnostics = [line for line in doctor.run(self.root)['problems'] if named in line]
                self.assertEqual(len(diagnostics), 1)
                self.assertNotIn('receipt-secret-7d', diagnostics[0])
        self.configure(env={'NO_COLOR': '1'}, unset_env=['CLAUDECODE'])
        self.assertFalse(any(str(self.definition) in problem for problem in doctor.run(self.root)['problems']))

    def test_early_fallback_uses_its_bootstrap_and_environment(self):
        """A service error must select plain startup text and variables before the runner can take input."""
        with patch('multiverse.plugins.bootstrap_lines',
                   side_effect=lambda root, omit: [] if 'omitted' in omit else ['plain plugin bootstrap']):
            launched = self.start(name='fallback', task='starting text')
        directory = agents.directory(self.root, launched['id'])
        request = read(directory / 'launches' / launched['runtime']['launch_id'] / 'request.json')
        self.assertIn('plain plugin bootstrap', request['argv'][-1])
        self.assertEqual(request['env']['MODE'], 'plain')
        self.assertEqual(request['env']['PLAIN_ONLY'], 'yes')
        self.assertEqual(request['unset_env'][0], 'PLAIN_UNSET')
        for key in ('BRIDGE_ONLY', 'BRIDGE_SERVICE_ONLY'):
            self.assertNotIn(key, request['env'])
        self.assertEqual(request['env']['MV2_AGENT_ID'], launched['id'])
        self.assertEqual(request['native_mode']['mode'], 'plain')
        self.assertIn('Fake service unavailable', launched['notices'][0])

    def test_final_launch_arguments_use_the_owned_socket(self):
        """The socket tmux reports can differ from the planned path, including for fallback or retry."""
        actual = str(self.work / 'actual.sock')
        self.backend.create.return_value['socket'] = actual
        plain = CommandSpec((sys.executable, 'plain'), native_mode={'policy': 'auto', 'mode': 'plain'},
                            startup_retry=StartupRetrySpec((sys.executable, 'retry')))
        bridge = replace(plain, argv=(sys.executable, 'bridge'), fallback=plain, startup_retry=None,
                         native_mode={'policy': 'auto', 'mode': 'bridge'})

        def finalize(command, *, tmux_socket):
            self.backend.tag.assert_called_once()
            self.assertEqual(tmux_socket, actual)
            return (*command.argv, tmux_socket)

        with patch.object(PlanAdapter, '_launch_command', return_value=bridge) as prepare, \
                patch.object(PlanAdapter, 'finalize_launch_argv', side_effect=finalize, create=True):
            launched = self.start(name='owned-socket')
        prepare.assert_called_once()
        directory = agents.directory(self.root, launched['id'])
        request = read(directory / 'launches' / launched['runtime']['launch_id'] / 'request.json')
        self.assertEqual(request['env']['MV2_TMUX_SOCKET'], actual)
        self.assertEqual(request['argv'], [sys.executable, 'bridge', actual])
        self.assertEqual(request['fallback']['argv'], [sys.executable, 'plain', actual])
        self.assertEqual(request['fallback']['startup_retry']['argv'], [sys.executable, 'retry', actual])

    def test_final_launch_arguments_must_keep_the_program_and_use_text(self):
        """The last argv change must keep the checked executable and be safe to hand to the runner."""
        for name, argv in (('other-program', ('other', 'argument')),
                           ('non-text', (sys.executable, 1)),
                           ('nul', (sys.executable, 'bad\0argument'))):
            with self.subTest(name=name), \
                    patch.object(PlanAdapter, 'finalize_launch_argv', return_value=argv, create=True):
                with self.assertRaisesRegex(RuntimeError, 'launch arguments for the prepared executable'):
                    self.start(name=name)
                directory = agents.directory(self.root, name)
                facts = read(directory / 'runtime.json')
                launch = directory / 'launches' / facts['launch_id']
                self.assertEqual(facts['state'], 'failed')
                self.assertFalse((launch / 'request.json').exists())
                self.assertFalse((launch / 'ready').exists())

    def test_executable_check_uses_the_panes_workspace_and_path(self):
        """The caller and pane can find different executables under the same relative command or PATH entry."""
        caller = self.work / 'caller'
        mv2_bin = self.work / 'mv2-bin'
        for folder, name in ((self.work / 'native-bin', 'pane-tool'),
                             (caller / 'native-bin', 'caller-tool'),
                             (mv2_bin, 'prefixed-tool')):
            folder.mkdir(parents=True)
            executable = folder / name
            executable.write_text('#!/bin/sh\nexit 0\n')
            executable.chmod(0o700)

        path = os.pathsep.join((os.environ['PATH'], 'native-bin'))
        with chdir(caller), patch.dict(os.environ, {'PATH': path}), \
                patch.object(lifecycle, '_cli_path', return_value=str(mv2_bin / 'mv2')):
            for index, (executable, available) in enumerate((
                    ('./native-bin/pane-tool', True), ('pane-tool', True), ('prefixed-tool', True),
                    ('./native-bin/caller-tool', False), ('caller-tool', False))):
                command = CommandSpec((executable,), native_mode={'mode': 'plain'})
                with self.subTest(executable=executable), patch.object(PlanAdapter, '_launch_command', return_value=command):
                    self.backend.create.reset_mock()
                    if available:
                        result = self.start(name=f'path-{index}')
                        directory = agents.directory(self.root, result['id'])
                        request = read(directory / 'launches' / result['runtime']['launch_id'] / 'request.json')
                        self.assertEqual(request['argv'][0], executable)
                        self.assertEqual(request['env']['PATH'].split(os.pathsep)[0], str(mv2_bin))
                    else:
                        with self.assertRaisesRegex(ValueError, 'Harness executable not found'):
                            self.start(name=f'path-{index}')
                        self.backend.create.assert_not_called()

    def test_queued_wake_cannot_prepare_a_plain_fallback(self):
        """A queue wake has no interactive prompt, so a plain fallback would leave its message unsubmitted."""
        stopped = self.start(name='queued')
        directory = agents.directory(self.root, stopped['id'])
        message = mailbox.append_message(directory, 'queued body', {'kind': 'person'}, delivery='steer')
        self.backend.reset_mock()
        with self.assertRaisesRegex(RuntimeError, 'Fake service unavailable'):
            self.start(resume=stopped['id'], resume_message_id=message['id'], _queue_wake=True)
        self.backend.create.assert_not_called()
        saved, tracking = mailbox.message_record(directory, message['id'])
        self.assertEqual(saved['text'], 'queued body')
        self.assertNotIn(tracking.get('submission_state'), ('submitting', 'accepted'))

    def test_explicit_plain_policy_cannot_start_a_bridge(self):
        """Do not launch an unwanted connection when an adapter returns the wrong mode."""
        self.configure(inbox_bridge=False)
        with self.assertRaisesRegex(ValueError, 'settings.inbox_bridge disables the native bridge'):
            self.start(name='plain-only')
        self.backend.create.assert_not_called()

    def test_required_bridge_cannot_take_an_automatic_plain_fallback(self):
        """Run a provider that offers an auto fallback even when config requires bridge and fence it in core."""
        self.configure(inbox_bridge=True)
        with self.assertRaisesRegex(RuntimeError, 'Fake service unavailable'):
            self.start(name='required')
        self.backend.create.assert_not_called()
