"""Codex remote launch relay with a scripted offline app-server."""
import asyncio
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from websockets.asyncio.client import unix_connect
from websockets.asyncio.server import unix_serve

from isolation import isolate

from multiverse import display
from multiverse.universe import agents
from multiverse.runtime import agent_policy, lifecycle, native, queue_continuation, rpc
from multiverse.runtime.runner import RelayPublisher
from multiverse.tools import inspect, rename
from multiverse.harnesses.codex import CodexAdapter
from multiverse.harnesses.codex.launch import LaunchProtocol, launch_settings
from multiverse.harnesses.codex.plugins import config_tree, overrides
from multiverse.harnesses.types import LaunchCheck, LaunchContext, LaunchRefused, NativeEndpoint, NativeResult, SessionHandle
from multiverse.store import read, write


class CodexLaunchTest(unittest.TestCase):
    def setUp(self):
        self.native_id = str(uuid4())
        self.values = {'name': 'worker', 'workspace': '/workspace', 'agent_dir': '/outside/state/agent',
                       'bootstrap_json': json.dumps('bootstrap'), 'task': '--literal prompt',
                       'session_id': self.native_id, 'control_socket': '/tmp/owned/rpc.sock'}
        self.context = LaunchContext('spawn', self.values, endpoint=NativeEndpoint('unix-websocket', '/tmp/native.sock'))

    def test_live_rename_uses_only_the_ready_bound_thread(self):
        """A saved ID alone cannot authorize renaming through a starting, lost or plain launch."""
        adapter = CodexAdapter.configured('codex', {'inbox_bridge': True})
        session = SessionHandle('agent', 'codex', '/workspace', launch_id='launch', native_id=self.native_id,
            state='running', endpoint=self.context.endpoint, native_mode={'mode': 'bridge', 'policy': 'required'},
            native_relay={'state': 'ready', 'post_bind_done': True})
        executor = Mock()
        for changed in (dict(state='stopped'), dict(state='starting'), dict(launch_id=None), dict(native_id=None),
                        dict(endpoint=None), dict(endpoint=NativeEndpoint('unix-json', '/tmp/native.sock')),
                        dict(native_relay=None), dict(native_relay={'state': 'lost', 'reason': 'Relay closed'}),
                        dict(native_relay={'state': 'ready'}), dict(native_relay={'state': 'ready', 'post_bind_done': 1}),
                        dict(native_mode={'mode': 'plain', 'policy': 'auto'})):
            with self.subTest(changed=changed):
                other = replace(session, **changed)
                self.assertEqual(adapter.capabilities(other)['rename'].state, 'unavailable')
                self.assertEqual(adapter.rename_session(other, 'new-name', executor).state, 'unavailable')
        executor.rpc.assert_not_called()

        def rename(spec, timeout):
            self.assertEqual((spec.socket_path, spec.max_requests, timeout), (session.endpoint.address, 2, 3))
            plan = spec.plan()
            self.assertEqual(next(plan).method, 'initialize')
            request = plan.send({'result': {}})
            self.assertEqual(request.method, 'thread/name/set')
            self.assertEqual(request.params, {'threadId': self.native_id, 'name': 'new-name'})
            with self.assertRaises(StopIteration) as result:
                plan.send(reply)
            return result.exception.value

        executor.rpc.side_effect = rename
        self.assertEqual(adapter.capabilities(session)['rename'].mechanism, 'thread/name/set')
        for reply, expected in (({'result': {}}, 'ok'),
                                ({'error': {'code': -32601, 'message': 'Method not found'}}, 'unavailable')):
            with self.subTest(reply=reply):
                self.assertEqual(adapter.rename_session(session, 'new-name', executor).state, expected)
        executor.rpc.side_effect = TimeoutError('Rename timed out')
        self.assertEqual(adapter.rename_session(session, 'new-name', executor), NativeResult('error', 'Rename timed out'))

    def test_restricted_cli_uses_native_flags_for_effective_feature_and_screen_settings(self):
        """Rendering legacy overrides on newer Codex can refuse an otherwise valid launch."""
        settings = {'args': ['--enable', 'config_tools', '-c', 'features.shell_snapshot=true',
                             '-c', 'features.code_mode={{enabled=false}}', '-c', 'tui.alternate_screen="never"'],
                    'resume_args': ['--disable', 'config_tools', '--no-alt-screen']}
        adapter = CodexAdapter.configured('codex', settings)
        session = SessionHandle('agent', 'codex', '/workspace', native_id=self.native_id)
        prior_settings = {}
        for version, native in (((0, 174, 0), False), ((0, 177, 4), True), (None, False)):
            with patch('multiverse.harnesses.codex.plugins.codex_version', return_value=version):
                for mode in ('spawn', 'resume', 'wake'):
                    with self.subTest(version=version, mode=mode):
                        context = self.context
                        if mode == 'wake':
                            context = replace(context, resume_prompt='--enable literal task')
                        command = (adapter.spawn(context) if mode == 'spawn' else adapter.resume(session, context))
                        enabled = mode == 'spawn'
                        expected = {'config_tools': enabled, 'shell_snapshot': True, 'code_mode': {'enabled': False}}
                        self.assertEqual(command.rpc_proxy.settings['plugin_user_config']['features'], expected)
                        fingerprint = command.rpc_proxy.settings['requested_settings']
                        self.assertEqual(fingerprint, prior_settings.setdefault(mode, fingerprint))
                        for candidate in (command, command.fallback):
                            self.assertIsNotNone(candidate)
                            end = candidate.argv.index('--')
                            argv = candidate.argv[:end]
                            self.assertEqual(config_tree(overrides(argv))['features'], expected)
                            feature_flag = '--enable' if enabled else '--disable'
                            if native:
                                self.assertEqual(argv[argv.index('config_tools') - 1], feature_flag)
                                self.assertIn('features.code_mode={"enabled"=false}', argv)
                                self.assertFalse(any(arg.startswith('features=') for arg in argv))
                                self.assertEqual(argv.count('--no-alt-screen'), 1)
                                self.assertNotIn('tui.alternate_screen="never"', argv)
                            else:
                                self.assertNotIn('--enable', argv)
                                self.assertNotIn('--disable', argv)
                                self.assertIn('tui.alternate_screen="never"', argv)
                            if mode == 'wake':
                                self.assertEqual(candidate.argv[end:], ('--', self.native_id, '--enable literal task'))

        with patch('multiverse.harnesses.codex.plugins.codex_version', return_value=(0, 177, 4)):
            always = CodexAdapter.configured('codex', {'args': ['-c', 'tui.alternate_screen="always"']})
            command = always.spawn(self.context)
            for candidate in (command, command.fallback):
                argv = candidate.argv[:candidate.argv.index('--')]
                self.assertNotIn('--no-alt-screen', argv)
                self.assertIn('tui.alternate_screen="always"', argv)

            # A literal dot in a table key would be reinterpreted as a path by --enable.
            features = 'features={{shell_snapshot=true,"legacy.option"=false}}'
            literal = CodexAdapter.configured('codex', {'args': ['-c', features]})
            command = literal.spawn(self.context)
            for candidate in (command, command.fallback):
                argv = candidate.argv[:candidate.argv.index('--')]
                self.assertNotIn('--enable', argv)
                self.assertNotIn('--disable', argv)
                self.assertEqual(config_tree(overrides(argv))['features'],
                                 {'shell_snapshot': True, 'legacy.option': False})

    def test_update_check_is_off_on_every_launch_path_unless_set(self):
        """Every launch path passes check_for_update_on_startup=false exactly once unless the user set it; fragile
        because Codex accepts five -c spellings across three argument sources, and a miss leaves a wake prompt stuck
        behind the update dialog (2fd65b2); unchecked releases must disclose disabled startup checks or that guarantee silently disappears."""
        session = SessionHandle('agent', 'codex', '/workspace', native_id=self.native_id)
        unrelated = ['-c', 'developer_instructions="check_for_update_on_startup=true"']
        for settings in ({}, {'inbox_bridge': True}, {'inbox_bridge': False},
                         {'inbox_bridge': True, 'args': unrelated}):
            adapter = CodexAdapter.configured('codex', settings)
            for mode in ('spawn', 'empty', 'resume', 'wake'):
                with self.subTest(settings=settings, mode=mode):
                    context = self.context
                    if mode == 'empty':
                        context = replace(context, values={**self.values, 'task': ''})
                    if mode == 'wake':
                        context = replace(context, resume_prompt='--config check_for_update_on_startup=true')
                    command = adapter.spawn(context) if mode in ('spawn', 'empty') else adapter.resume(session, context)
                    for candidate in (command, command.fallback):
                        if candidate is None:
                            continue
                        end = candidate.argv.index('--') if '--' in candidate.argv else len(candidate.argv)
                        self.assertEqual(candidate.argv[:end].count('check_for_update_on_startup=false'), 1)
                        position = candidate.argv.index('check_for_update_on_startup=false')
                        self.assertEqual(candidate.argv[position - 1], '-c')
        for value in ('true', 'false'):
            for flags in (['-c', f'check_for_update_on_startup={value}'],
                          ['--config', f'check_for_update_on_startup = {value}'],
                          [f'--config=check_for_update_on_startup={value}'],
                          [f'-ccheck_for_update_on_startup={value}'],
                          [f'-c=check_for_update_on_startup={value}']):
                for source in ('args', 'spawn_args', 'resume_args'):
                    for bridge in (False, True):
                        settings = {'inbox_bridge': bridge, source: flags}
                        adapter = CodexAdapter.configured('codex', settings)
                        for mode in ('spawn', 'resume'):
                            with self.subTest(value=value, flags=flags, source=source, bridge=bridge, mode=mode):
                                command = (adapter.spawn(self.context) if mode == 'spawn'
                                           else adapter.resume(session, self.context))
                                before_prompt = command.argv[:command.argv.index('--')]
                                observed = [arg for arg in before_prompt if 'check_for_update_on_startup' in arg]
                                expected = value if source in ('args', mode + '_args') else 'false'
                                self.assertEqual(len(observed), 1, before_prompt)
                                self.assertEqual(observed[0].rsplit('=', 1)[1].strip(), expected)
                        self.assertEqual(settings[source], flags)

        with self.subTest('unchecked CLI reports disabled startup screen checks'):
            # 0.163.0's screens are checked too, so it gets no notice: its checks stay on.
            for version, relation in (((0, 154, 0), 'older'), ((0, 162, 1), 'older'), ((0, 163, 0), None),
                                      ((0, 164, 0), None), ((0, 165, 0), 'older'), ((0, 166, 0), None),
                                      ((0, 167, 0), None), ((0, 167, 1), None), ((0, 167, 2), None), ((0, 169, 0), None), ((0, 170, 0), None),
                                      ((0, 171, 0), None), ((0, 172, 0), None), ((0, 173, 0), None), ((0, 174, 0), None),
                                      ((0, 169, 1), 'older'), ((0, 170, 1), 'older'),
                                      ((0, 171, 1), 'older'), ((0, 172, 1), 'older'), ((0, 173, 1), 'older'), ((0, 174, 1), 'older'), ((0, 177, 3), 'older'), ((0, 177, 4), None), ((0, 177, 5), 'newer'), ((0, 180, 0), None), ((0, 180, 1), 'newer'), (None, None)):
                with patch('multiverse.harnesses.codex.plugins.codex_version', return_value=version):
                    for mode in ('spawn', 'resume'):
                        adapter = CodexAdapter.configured('codex', {})
                        command = adapter.spawn(self.context) if mode == 'spawn' else adapter.resume(session, self.context)
                        for candidate in (command, command.fallback):
                            if candidate is not None:
                                notices = [note for note in candidate.notices if 'startup screen checks are disabled' in note]
                                self.assertEqual(len(notices), int(relation is not None))
                                if relation is not None:
                                    self.assertIn(relation + ' than the checked release', notices[0])
                                    self.assertNotIn('/btw', notices[0])

    def test_resume_permission_flags_become_grants(self):
        """Explicit spawn/resume permission flags become native grants without blocking in-terminal navigation
        and malformed ones fail before any native call; fragile because of the many spellings, and a miss silently
        or silently resuming a full-access agent read-only; native exclusions must survive too (e6a11a4)."""
        session = SessionHandle('agent', 'codex', '/workspace', native_id=self.native_id)
        cases = [
            (['--dangerously-bypass-approvals-and-sandbox'],
             {'sandbox': 'danger-full-access', 'approvalPolicy': 'never'}),
            (['--yolo'], {'sandbox': 'danger-full-access', 'approvalPolicy': 'never'}),
            (['--sandbox', 'read-only', '--ask-for-approval', 'on-request'],
             {'sandbox': 'read-only', 'approvalPolicy': 'on-request'}),
            (['--sandbox=workspace-write', '--ask-for-approval=never'],
             {'sandbox': 'workspace-write', 'approvalPolicy': 'never'}),
            (['-s', 'danger-full-access', '-a', 'never'], {'sandbox': 'danger-full-access', 'approvalPolicy': 'never'}),
            (['-sread-only', '-a=on-request'], {'sandbox': 'read-only', 'approvalPolicy': 'on-request'}),
            (['-sworkspace-write'], {'sandbox': 'workspace-write'}),
            (['-anever'], {'approvalPolicy': 'never'}),
            (['-c', 'approval_policy="never"'], {'approvalPolicy': 'never'}),
            (['--sandbox=read-only', '-sread-only'], {'sandbox': 'read-only'}),
            ([], {}),
        ]
        for mode in ('spawn', 'resume'):
            for preference in ('args', mode + '_args'):
                for flags, expected in cases:
                    with self.subTest(mode=mode, preference=preference, flags=flags):
                        settings = {'inbox_bridge': True, preference: flags}
                        adapter = CodexAdapter.configured('codex', settings)
                        command = (adapter.spawn(self.context) if mode == 'spawn'
                                   else adapter.resume(session, self.context))
                        self.assertEqual(command.rpc_proxy.settings['resume_permissions'], expected)
                        if mode == 'resume':
                            self.assertEqual(command.argv[-1], self.native_id)
                        for flag in flags:
                            if flag != '-c':
                                self.assertNotIn(flag, command.argv)
                        self.assertEqual(settings[preference], flags)
                        protocol = LaunchProtocol(command.rpc_proxy.settings)
                        request = protocol.outgoing({'id': 1, 'method': 'thread/' + ('start' if mode == 'spawn' else 'resume'),
                            'params': {'threadId': self.native_id, 'config': {}}})
                        self.assertEqual({key: request['params'].get(key) for key in expected}, expected)
                        policy = {'sandbox': {'type': {'read-only': 'readOnly', 'workspace-write': 'workspaceWrite',
                            'danger-full-access': 'dangerFullAccess'}.get(expected.get('sandbox'), 'readOnly')},
                            'approvalPolicy': expected.get('approvalPolicy', 'on-request')}
                        self.assertEqual(protocol.incoming({'id': 1, 'result': {
                            'thread': {'id': self.native_id, 'cwd': '/workspace'}, **policy}}), self.native_id)
        for flags in (['--profile', 'custom'], ['-pcustom'], ['--approve-for-me'], ['--not-so-yolo'],
                      ['-c', 'network.enabled=false'], ['--config=permissions.custom={{}}']):
            for mode in ('spawn', 'resume'):
                with self.subTest(unmappable=flags, mode=mode):
                    adapter = CodexAdapter.configured('codex', {'inbox_bridge': True, mode + '_args': flags})
                    executor = Mock()
                    with self.assertRaisesRegex(LaunchRefused, 'cannot map'):
                        context = replace(self.context, executor=executor)
                        adapter.spawn(context) if mode == 'spawn' else adapter.resume(session, context)
                    executor.rpc.assert_not_called()
        with self.subTest('native environment exclusions and writable roots'):
            executor = Mock()
            executor.rpc.return_value = NativeResult('ok', value={
                'exclude': ['AWS_*'], 'writable_roots': ['/native-root'], 'workspace_policy': {}})
            command = CodexAdapter.configured('codex', {'inbox_bridge': True}).spawn(
                replace(self.context, executor=executor))
            policy = command.rpc_proxy.settings['plugin_config']['shell_environment_policy']
            self.assertIn('AWS_*', policy['exclude'])
            self.assertIn('/native-root', command.rpc_proxy.settings['roots'])
            executor.rpc.assert_called_once()
        # No resume grant is inferred from a spawn-only preference.
        adapter = CodexAdapter.configured('codex', {'inbox_bridge': True,
                                          'spawn_args': ['--dangerously-bypass-approvals-and-sandbox']})
        self.assertEqual(adapter.resume(session, self.context).rpc_proxy.settings['resume_permissions'], {})
        for flags in (['--sandbox'], ['--sandbox=wrong'], ['-s'], ['-sread-only', '--sandbox=workspace-write'],
                      ['-a'], ['--ask-for-approval=wrong'], ['-anever', '-aon-request'],
                      ['--dangerously-bypass-approvals-and-sandbox=true'], ['--yolo=true'],
                      ['--yolo', '-aon-request'], ['--yolo', '-sread-only']):
            for mode in ('spawn', 'resume'):
                with self.subTest(mode=mode, malformed=flags):
                    adapter = CodexAdapter.configured('codex', {'inbox_bridge': True, mode + '_args': flags})
                    executor = Mock()
                    with self.assertRaises(ValueError):
                        context = replace(self.context, executor=executor)
                        adapter.spawn(context) if mode == 'spawn' else adapter.resume(session, context)
                    executor.rpc.assert_not_called()
                executor.rpc.assert_not_called()

    def test_managed_options_are_checked_before_rendering_the_literal_input(self):
        """An alias or positional argument can move the exact workspace, session or task."""
        session = SessionHandle('agent', 'codex', '/workspace', native_id=self.native_id)
        with patch('multiverse.harnesses.codex.plugins.codex_version', return_value=(0, 173, 0)):
            adapter = CodexAdapter.configured('codex', {'inbox_bridge': False,
                'args': ['-C/workspace', '-mgpt-6.2-sol', '-cmodel="gpt-6.2-sol"'],
                'resume_args': ['--cd=/workspace']})
            context = replace(self.context, resume_prompt='--last')
            command = adapter.resume(session, context)
            self.assertEqual(command.argv.count('--cd'), 1)
            self.assertEqual(command.argv.count('--model'), 1)
            self.assertEqual(command.argv[-3:], ('--', self.native_id, '--last'))
            self.assertNotIn('--no-daemon', command.argv)
            selector = CodexAdapter.configured('codex', {'resume_args': ['--last']})
            with self.assertRaisesRegex(LaunchRefused, r'Remove --last'):
                selector.resume(session, context)
            for raw in (['--', '--search'], ['exec'], ['--cd=/elsewhere'],
                        ['-mother'], ['--remote=unix:///unowned.sock'], ['--cloud'], ['--env', 'cloud-id']):
                with self.subTest(args=raw):
                    adapter = CodexAdapter.configured('codex', {'args': raw})
                    with self.assertRaises(LaunchRefused):
                        adapter.resume(session, replace(context, model='gpt-6.2-sol'))

    def test_native_config_approval_policy_survives_plain_selection(self):
        """Codex's TOML approval types exceed what the bridge's grant codec can carry."""
        from multiverse.harnesses.codex.plugins import config_tree, overrides

        granular = {'sandbox_approval': False, 'rules': True, 'mcp_elicitations': False}
        policies = (
            (['-c', 'approval_policy="untrusted"'], 'untrusted'),
            (['-c', 'approval_policy="on-failure"'], 'on-failure'),
            (['-c', 'approval_policy={{granular={{sandbox_approval=false,rules=true,mcp_elicitations=false}}}}'],
             {'granular': granular}),
            (['-c', 'approval_policy.granular.sandbox_approval=false', '-c', 'approval_policy.granular.rules=true',
              '-c', 'approval_policy.granular.mcp_elicitations=false'], {'granular': granular}),
        )
        session = SessionHandle('agent', 'codex', '/workspace', native_id=self.native_id)
        executor = Mock()
        context = replace(self.context, executor=executor)
        for args, expected in policies:
            for bridge in (False, None, True):
                settings = {} if bridge is None else {'inbox_bridge': bridge}
                adapter = CodexAdapter.configured('codex', {**settings, 'args': args})
                for render in (lambda: adapter.spawn(context), lambda: adapter.resume(session, context)):
                    with self.subTest(policy=expected, bridge=bridge):
                        if bridge is True:
                            with self.assertRaisesRegex(LaunchRefused, 'bridge cannot map this native approval_policy'):
                                render()
                            continue
                        command = render()
                        self.assertEqual(config_tree(overrides(command.argv[1:]))['approval_policy'], expected)
                        self.assertEqual(command.native_mode['mode'], 'plain')
                        if bridge is None:
                            self.assertIn('cannot map this native approval_policy', command.native_mode['fallback_reason'])
        executor.rpc.assert_not_called()

    def test_image_list_and_deep_native_config_keep_the_startup_boundary(self):
        """A multi-file image flag must end before the literal task, and a malformed nesting must refuse cleanly."""
        adapter = CodexAdapter.configured('codex', {'inbox_bridge': False, 'args': ['-i', 'a.png', 'b.png', '--search']})
        command = adapter.spawn(self.context)
        self.assertIn('--image=a.png', command.argv)
        self.assertIn('--image=b.png', command.argv)
        self.assertEqual(command.argv[-2:], ('--', '--literal prompt'))
        for argument in ('fixture=' + '[' * 3000 + ']' * 3000, 'fixture.' * 3000 + 'value=1'):
            adapter = CodexAdapter.configured('codex', {'args': ['-c', argument]})
            with self.assertRaisesRegex(LaunchRefused, 'too deeply nested'):
                adapter.spawn(self.context)

    def test_doctor_and_launch_share_native_model_effort_selection(self):
        """Raw aliases must reach the canonical model check instead of overriding argv later."""
        adapter = CodexAdapter.configured('codex', {'args': ['-mgpt-6.2-sol'],
            'resume_args': ['--config=model_reasoning_effort="medium"']})
        for operation in ('resume', 'wake', 'queue-wake'):
            check = LaunchCheck(operation, 'resume', Path('/fixture/harness.json'), Path('/workspace'), {},
                                model='harness-default')
            self.assertEqual(adapter.select_launch_options(check, explicit_model=None, explicit_effort=None),
                             ('gpt-6.2-sol', 'medium'))
            self.assertEqual(adapter.select_launch_options(check, explicit_model='gpt-6.2-sol',
                                                            explicit_effort='medium'), ('gpt-6.2-sol', 'medium'))
            for model, effort in (('another', None), (None, 'high'), (None, 'default')):
                with self.assertRaises(LaunchRefused):
                    adapter.select_launch_options(check, explicit_model=model, explicit_effort=effort)

    def test_native_config_read_null_options_keep_the_bridge(self):
        """Serialized optional fields cross both config/read and bridge preparation."""
        # Codex 0.173 config_manager_service serializes ConfigToml, including
        # all seven unset Option fields in ShellEnvironmentPolicyToml.
        unset = dict.fromkeys(('inherit', 'ignore_default_excludes', 'exclude', 'set',
                               'include_only', 'filters', 'experimental_use_profile'))
        workspace = {'writable_roots': ['/native-root'], 'network_access': False,
                     'exclude_tmpdir_env_var': True, 'exclude_slash_tmp': False}
        for shell, workspace_policy, expected in (
                (unset, None, {}),
                ({**unset, 'inherit': 'core', 'ignore_default_excludes': False,
                  'set': {'FIXTURE_TOOL': 'kept'}, 'filters': {'FIXTURE_*': 'exclude'},
                  'experimental_use_profile': False},
                 workspace, {'inherit': 'core', 'ignore_default_excludes': False,
                             'set': {'FIXTURE_TOOL': 'kept'}, 'filters': {'FIXTURE_*': 'exclude'},
                             'experimental_use_profile': False}),
                ({**unset, 'exclude': ['FIXTURE_*'], 'include_only': ['*'], 'set': {}},
                 workspace, {'exclude': ['FIXTURE_*'], 'include_only': ['*'], 'set': {}})):
            with self.subTest(policy=expected):
                reply = {'result': {'config': {'shell_environment_policy': shell,
                    'sandbox_workspace_write': workspace_policy}, 'origins': {}}}

                def native_rpc(spec):
                    plan = spec.plan()
                    self.assertEqual(next(plan).method, 'initialize')
                    request = plan.send({'result': {'userAgent': 'codex_cli_rs/0.173.0 (Mac OS; arm64)'}})
                    self.assertEqual(request.method, 'config/read')
                    with self.assertRaises(StopIteration) as outcome:
                        plan.send(reply)
                    result = outcome.exception.value
                    self.assertEqual(result.value['shell_policy'], expected)
                    self.assertEqual(result.value['workspace_policy'], workspace_policy or {})
                    return result

                context = replace(self.context, executor=Mock(rpc=native_rpc),
                                  environment={'CODEX_HOME': '/fixture-home'})
                with patch('multiverse.harnesses.codex.plugins.codex_version', return_value=(0, 173, 0)):
                    command = CodexAdapter.configured('codex', {'inbox_bridge': True}).spawn(context)
                self.assertEqual(command.native_mode['mode'], 'bridge')
                settings = command.rpc_proxy.settings
                policy = LaunchProtocol(settings).outgoing(
                    {'id': 1, 'method': 'thread/start', 'params': {}})['params']['config']
                self.assertNotIn(None, policy['shell_environment_policy'].values())
                self.assertEqual(policy['shell_environment_policy']['set']['CODEX_HOME'], '/fixture-home')
                if workspace_policy is not None:
                    self.assertIn('/native-root', policy['sandbox_workspace_write']['writable_roots'])
                    self.assertFalse(policy['sandbox_workspace_write']['network_access'])
                    self.assertTrue(policy['sandbox_workspace_write']['exclude_tmpdir_env_var'])

    def test_native_config_read_rejects_malformed_policy_values(self):
        """Unset wire options are allowed, but a malformed daemon reply cannot grant tool access."""
        for config, error in (
                ({'shell_environment_policy': []}, 'shell_environment_policy must be an object'),
                ({'shell_environment_policy': {'inherit': 'wrong'}}, 'inherit must be all'),
                ({'shell_environment_policy': {'set': {'FIXTURE': None}}}, 'set must be a table'),
                ({'shell_environment_policy': {'filters': {'*': None}}}, 'filters must map'),
                ({'sandbox_workspace_write': False}, 'sandbox_workspace_write must be an object'),
                ({'sandbox_workspace_write': {'writable_roots': None}}, 'writable roots must be an array'),
                ({'sandbox_workspace_write': {'network_access': None}}, 'network_access must be a boolean')):
            with self.subTest(error=error):
                plan = launch_settings('/workspace')
                next(plan)
                plan.send({'result': {}})
                with self.assertRaisesRegex(ValueError, error):
                    plan.send({'result': {'config': config}})

    def test_native_tool_filters_are_checked_after_planned_sets(self):
        """A frontend can retain its variables while native tools lose the agent identity."""
        environment = {'PATH': '/bin', 'MV2_AGENT_ID': 'agent', 'MV2_AGENT_DIR': '/agent',
                       'MV2_UNIVERSE': '/universe', 'MV2_CLI': '/bin/mv2'}
        context = replace(self.context, environment=environment, agent_environment=environment)
        for bridge in (False, True, None):
            for path, literal in (('include_only', '["PATH"]'), ('filters', '{{PATH="include"}}')):
                with self.subTest(bridge=bridge, path=path):
                    settings = {} if bridge is None else {'inbox_bridge': bridge}
                    adapter = CodexAdapter.configured('codex', {**settings,
                        'args': ['-c', f'shell_environment_policy.{path}={literal}']})
                    with self.assertRaisesRegex(LaunchRefused, 'required tool identity'):
                        adapter.spawn(context)
            settings = {} if bridge is None else {'inbox_bridge': bridge}
            adapter = CodexAdapter.configured('codex', {**settings,
                'args': ['-c', 'shell_environment_policy.filters={{"MV2_*"="include",'
                               '"CODEX_*"="include", PATH="include"}}']})
            command = adapter.spawn(context)
            if bridge is not False:
                frame = LaunchProtocol(command.rpc_proxy.settings).outgoing({'id': 1,
                    'method': 'thread/start', 'params': {}})
                policy = frame['params']['config']['shell_environment_policy']
                self.assertEqual(policy['filters']['MV2_*'], 'include')
                self.assertNotIn('exclude', policy)
                self.assertEqual(policy['set']['MV2_AGENT_ID'], 'agent')

    def test_doctor_and_launch_use_mode_specific_tool_identity(self):
        """A filter can be valid only on the bridge, while managed overrides are invalid in either mode."""
        from multiverse.harnesses.codex.identity import STABLE, VOLATILE

        stable = dict.fromkeys(STABLE, 'fixture')
        storage = {'CODEX_HOME': '/codex-home', 'HOME': '/home'}
        environment = {**stable, **dict.fromkeys(VOLATILE, 'launch'), 'MV2_RUN_DIR': '/run', **storage}
        check = LaunchCheck('spawn', 'spawn', Path('/fixture/harness.json'), Path('/workspace'), environment)
        context = replace(self.context, environment=environment, agent_environment=stable)
        allowlist = 'shell_environment_policy.include_only=' + json.dumps(sorted(STABLE | {'CODEX_HOME'}))
        for bridge in (False, True, None):
            settings = {} if bridge is None else {'inbox_bridge': bridge}
            for invalid in ('MV2_AGENT_ID', 'CODEX_HOME', 'PATH'):
                adapter = CodexAdapter.configured('codex', {**settings,
                    'args': ['-c', f'shell_environment_policy.set.{invalid}="foreign"']})
                with self.assertRaisesRegex(LaunchRefused, f'cannot replace {invalid}'):
                    adapter.validate_launch(check)
                with self.assertRaisesRegex(LaunchRefused, f'cannot replace {invalid}'):
                    adapter.spawn(context)
            adapter = CodexAdapter.configured('codex', {**settings, 'args': ['-c', allowlist]})
            if bridge is False:
                for inspect in (lambda: adapter.validate_launch(check), lambda: adapter.spawn(context)):
                    with self.assertRaisesRegex(LaunchRefused, 'required tool identity'):
                        inspect()
                continue
            adapter.validate_launch(check)
            command = adapter.spawn(context)
            self.assertEqual(command.native_mode['mode'], 'bridge')
            self.assertIsNone(command.fallback)
            policy = command.rpc_proxy.settings['plugin_config']['shell_environment_policy']
            self.assertEqual(set(policy['include_only']), STABLE | {'CODEX_HOME'})
            self.assertNotIn('MV2_LAUNCH_ID', policy.get('set', {}))
        unsupported = CodexAdapter.configured('codex', {'args': ['-c', allowlist, '--no-daemon']})
        with self.assertRaisesRegex(LaunchRefused, 'required tool identity'):
            unsupported.validate_launch(check)
        with self.assertRaisesRegex(LaunchRefused, 'Plain launch is also unavailable'):
            unsupported.spawn(context)

        session = SessionHandle('agent', 'codex', '/workspace', native_id=self.native_id)
        for launch_mode in ('spawn', 'resume'):
            for foreign in ('/fixture/native', None):
                with self.subTest(mode=launch_mode, storage_value=foreign):
                    adapter = CodexAdapter.configured('codex', {'inbox_bridge': True, 'args': ['-c', allowlist]})
                    storage_check = replace(check, mode=launch_mode, operation=launch_mode,
                                            environment={**environment, 'CLAUDE_CONFIG_DIR': foreign},
                                            session=session if launch_mode == 'resume' else None)
                    selected = {'CLAUDE_CONFIG_DIR': foreign} if foreign is not None else {}
                    keys = None if launch_mode == 'spawn' else ('CLAUDE_CONFIG_DIR',)
                    storage_context = replace(context, check=replace(storage_check, session=None), storage_keys=keys,
                                              environment={**environment, **selected})
                    render = (lambda: adapter.spawn(storage_context)) if launch_mode == 'spawn' else (
                        lambda: adapter.resume(session, storage_context))
                    if foreign is not None:
                        with self.assertRaisesRegex(LaunchRefused, 'required tool identity CLAUDE_CONFIG_DIR'):
                            adapter.validate_launch(storage_check)
                        with self.assertRaisesRegex(LaunchRefused, 'required tool identity CLAUDE_CONFIG_DIR'):
                            render()
                    else:
                        adapter.validate_launch(storage_check)
                        self.assertEqual(render().native_mode['mode'], 'bridge')

        # An older conversation can inherit a foreign variable without its
        # launch selecting that storage. Match the read-only mask to preparation.
        unselected = replace(storage_check, environment={**environment, 'CLAUDE_CONFIG_DIR': '/fixture/ambient'})
        adapter.validate_launch(SimpleNamespace(**{**vars(unselected), 'storage_keys': ()}))
        ambient = replace(storage_context, environment=unselected.environment, storage_keys=())
        self.assertEqual(adapter.resume(session, ambient).native_mode['mode'], 'bridge')

    def test_default_resume_and_wakes_keep_the_existing_connection_policy(self):
        """A shared-settings notice must not disable the live connection or let a queued wake go plain."""
        session = SessionHandle('agent', 'codex', '/workspace', native_id=self.native_id)
        for operation in ('resume', 'wake', 'queue-wake'):
            for bridge in (False, True, None):
                with self.subTest(operation=operation, bridge=bridge):
                    settings = {} if bridge is None else {'inbox_bridge': bridge}
                    adapter = CodexAdapter.configured('codex', settings)
                    check = LaunchCheck(operation, 'resume', Path('/fixture/harness.json'),
                                        Path('/workspace'), {}, session=session)
                    prompt = 'saved wake' if operation == 'wake' else None
                    executor = Mock()
                    executor.rpc.return_value = NativeResult('ok', value={'exclude': [], 'writable_roots': []})
                    context = replace(self.context, check=check, executor=executor, resume_prompt=prompt,
                                      model='gpt-6.2-sol', effort='medium')
                    with patch('multiverse.harnesses.codex.plugins.codex_version', return_value=(0, 174, 0)):
                        if bridge is False and operation == 'queue-wake':
                            with self.assertRaisesRegex(LaunchRefused, 'Queued wake delivery requires its native bridge'):
                                adapter.resume(session, context)
                            executor.rpc.assert_not_called()
                            continue
                        command = adapter.resume(session, context)
                    self.assertEqual(command.native_mode['mode'], 'plain' if bridge is False else 'bridge')
                    self.assertEqual(command.rpc_proxy is None, bridge is False)
                    if command.rpc_proxy is not None:
                        self.assertIs(command.rpc_proxy.post_bind_notice, True)
                    self.assertNotIn('--no-daemon', command.argv)
                    self.assertEqual(executor.rpc.call_count, int(bridge is not False))
                    suffix = command.argv[command.argv.index('--') + 1:]
                    self.assertEqual(suffix, (self.native_id, prompt) if prompt else (self.native_id,))
                    self.assertEqual(command.argv[command.argv.index('--model') + 1], 'gpt-6.2-sol')
                    self.assertIn('model_reasoning_effort="medium"', command.argv)
                    self.assertEqual(any('reapplied' in note for note in command.notices),
                                     bridge is not False)
                    if operation == 'queue-wake':
                        self.assertIsNone(command.fallback)
                        executor.rpc.return_value = NativeResult('unavailable', 'fixture service down')
                        with self.assertRaisesRegex(LaunchRefused, 'fixture service down'):
                            adapter.resume(session, context)

    def test_unchecked_release_keeps_explicit_plain_resume(self):
        """Qualifying an embedded resume must not remove the existing plain path on a newer CLI."""
        session = SessionHandle('agent', 'codex', '/workspace', native_id=self.native_id)
        adapter = CodexAdapter.configured('codex', {'inbox_bridge': False})
        check = LaunchCheck('resume', 'resume', Path('/fixture/harness.json'), Path('/workspace'), {}, session=session)
        context = replace(self.context, check=check)
        for version in ((0, 171, 0), (0, 175, 0), None):
            with self.subTest(version=version), patch(
                    'multiverse.harnesses.codex.plugins.codex_version', return_value=version):
                command = adapter.resume(session, context)
                self.assertEqual(command.native_mode['mode'], 'plain')
                self.assertIsNone(command.rpc_proxy)
                self.assertNotIn('--no-daemon', command.argv)
                self.assertEqual(command.argv[-2:], ('--', self.native_id))

    def test_changed_shared_settings_require_proof_before_resume_input(self):
        """A refusal must leave the last settings available for an exact retry."""
        from multiverse.harnesses.launch_config import REQUIRED_ENV
        from multiverse.runtime.launch_files import ensure_launch_dir, write_request

        with tempfile.TemporaryDirectory() as home:
            directory = Path(home) / 'agent'
            directory.mkdir()
            launch = str(uuid4())
            session = SessionHandle('agent', 'codex', '/workspace', launch_id=launch, native_id=self.native_id,
                                    native_mode={'mode': 'bridge'}, native_relay={'state': 'ready'})
            check = LaunchCheck('queue-wake', 'resume', Path('/fixture/harness.json'), Path('/workspace'), {},
                                session=session)
            context = replace(self.context, values={**self.values, 'agent_dir': str(directory)}, model='gpt-6.2-sol',
                              effort='medium')
            base = CodexAdapter.configured('codex', {})
            original = base.spawn(context)
            request = {'argv': list(original.argv), 'rpc_proxy': asdict(original.rpc_proxy),
                       'unset_env': list(original.unset_env),
                       'env': {'MV2_AGENT_ID': 'agent', 'MV2_AGENT_DIR': str(directory), 'MV2_LAUNCH_ID': launch}}
            ensure_launch_dir(directory, launch)
            write_request(directory, launch, request)
            executor = Mock()
            executor.rpc.return_value = NativeResult('ok', value={'exclude': [], 'writable_roots': []})
            pending = replace(context, check=check)
            connected = replace(pending, executor=executor)
            self.assertEqual(base.resume(session, connected).native_mode['mode'], 'bridge')

            for config, setting in (
                    ('developer_instructions="private replacement"', 'developer_instructions'),
                    ('shell_environment_policy.set.FIXTURE="private change"', 'env.FIXTURE'),
                    ('model_verbosity="high"', 'model_verbosity')):
                with self.subTest(setting=setting):
                    adapter = CodexAdapter.configured('codex', {'args': ['-c', config]})
                    provisional = adapter.resume(session, pending)
                    self.assertIsNone(provisional.fallback)
                    self.assertIn(setting, provisional.rpc_proxy.settings['unconfirmed_resume'])
                    with self.assertRaisesRegex(LaunchRefused, setting) as refused:
                        adapter.resume(session, connected)
                    self.assertNotIn('private', str(refused.exception))

            automatic = replace(pending, check=replace(check, operation='resume', cache={}))
            changed_instructions = CodexAdapter.configured('codex', {'args': ['-c', 'developer_instructions="new"']})
            self.assertIsNone(changed_instructions.resume(session, automatic).fallback)
            offline = Mock()
            offline.rpc.return_value = NativeResult('unavailable', 'fixture service down')
            with self.assertRaisesRegex(LaunchRefused, 'developer_instructions'):
                changed_instructions.resume(session, replace(automatic, executor=offline))

            wake = replace(pending, resume_prompt='saved ordinary wake', check=replace(check, operation='wake', cache={}))
            allowed = sorted(REQUIRED_ENV - {'MV2_IDENTITY_MODE'})
            policy = 'shell_environment_policy.include_only=' + json.dumps(allowed)
            filtered = CodexAdapter.configured('codex', {'args': ['-c', policy]})
            with self.assertRaisesRegex(LaunchRefused, 'shell_environment_policy'):
                filtered.resume(session, wake)
            executor.rpc.return_value = NativeResult('ok', value={'shell_policy': {'include_only': allowed}})
            fallback = base.resume(session, replace(wake, executor=executor))
            self.assertEqual(fallback.native_mode['mode'], 'plain')
            self.assertEqual(fallback.argv[-1], 'saved ordinary wake')
            executor.rpc.return_value = NativeResult('ok', value={'exclude': [], 'writable_roots': []})

            unset = CodexAdapter.configured('codex', {'unset_env': ['NO_COLOR', 'FIXTURE_REMOVE']})
            with self.assertRaisesRegex(LaunchRefused, r'unset_env\.FIXTURE_REMOVE'):
                unset.resume(session, connected)
            legacy = unset.spawn(context)
            legacy_request = {**request, 'unset_env': list(legacy.unset_env), 'rpc_proxy': asdict(legacy.rpc_proxy)}
            legacy_request['rpc_proxy']['settings'].pop('requested_settings')
            write_request(directory, launch, legacy_request)
            legacy_context = replace(connected, check=replace(check, cache={}))
            self.assertEqual(unset.resume(session, legacy_context).native_mode['mode'], 'bridge')
            with self.assertRaisesRegex(LaunchRefused, r'unset_env\.FIXTURE_REMOVE'):
                base.resume(session, legacy_context)
            write_request(directory, launch, request)

            changed = replace(connected, effort='high')
            command = base.resume(session, changed)
            self.assertEqual(command.rpc_proxy.settings['resume_checks'], {'model_reasoning_effort': 'high'})
            self.assertIsNone(command.fallback)
            resume = {'id': 1, 'method': 'thread/resume', 'params': {'threadId': self.native_id}}
            reply = {'thread': {'id': self.native_id, 'cwd': '/workspace'}, 'reasoningEffort': 'high'}
            for actual in ({}, {'reasoningEffort': 'medium'}, {'reasoningEffort': 'high'}):
                protocol = LaunchProtocol(command.rpc_proxy.settings)
                protocol.outgoing(resume)
                result = {**reply, **actual} if actual else {'thread': reply['thread']}
                if actual.get('reasoningEffort') == 'high':
                    self.assertEqual(protocol.incoming({'id': 1, 'result': result}), self.native_id)
                else:
                    with self.assertRaisesRegex(ValueError, 'model_reasoning_effort'):
                        protocol.incoming({'id': 1, 'result': result})
                    with self.assertRaisesRegex(ValueError, 'binding is not confirmed'):
                        protocol.outgoing({'method': 'turn/start', 'params': {'threadId': self.native_id}})

            attempt = str(uuid4())
            ensure_launch_dir(directory, attempt)
            write_request(directory, attempt, {**request, 'rpc_proxy': asdict(command.rpc_proxy),
                'env': {**request['env'], 'MV2_LAUNCH_ID': attempt}})
            failed = replace(session, launch_id=attempt, native_mode=command.native_mode, native_relay={'state': 'lost'})
            retry = replace(changed, check=replace(check, session=failed, cache={}))
            self.assertEqual(base.resume(failed, retry).rpc_proxy.settings['resume_checks'],
                             {'model_reasoning_effort': 'high'})
            restored = replace(retry, effort='medium')
            self.assertNotIn('resume_checks', base.resume(failed, restored).rpc_proxy.settings)
            lost = replace(failed, native_relay={'state': 'lost', 'bound': True})
            after_loss = replace(restored, check=replace(check, session=lost, cache={}))
            self.assertEqual(base.resume(lost, after_loss).rpc_proxy.settings['resume_checks'],
                             {'model_reasoning_effort': 'medium'})

            rooted = CodexAdapter.configured('codex', {'args': ['--add-dir=/allowed']})
            request['rpc_proxy'] = asdict(rooted.spawn(context).rpc_proxy)
            write_request(directory, launch, request)
            connected = replace(connected, check=replace(check, cache={}))
            self.assertEqual(rooted.resume(session, connected).native_mode['mode'], 'bridge')
            self.assertEqual(base.resume(session, connected).native_mode['mode'], 'bridge')
            alias = CodexAdapter.configured('codex', {
                'args': ['-c', 'sandbox_workspace_write.writable_roots=["/allowed"]']})
            kept = alias.resume(session, connected)
            self.assertNotIn('sandbox_workspace_write', kept.rpc_proxy.settings['plugin_user_config'])
            self.assertNotIn('/allowed', kept.rpc_proxy.settings['roots'])
            other = CodexAdapter.configured('codex', {'args': ['--add-dir=/different']})
            with self.assertRaisesRegex(LaunchRefused, 'sandbox_workspace_write.writable_roots'):
                other.resume(session, connected)

    def test_user_settings_survive_legacy_resume_and_renamed_bootstrap(self):
        """An mv2 update, a moved record or an older plain launch must not mimic an authored change."""
        from multiverse.runtime.launch_files import ensure_launch_dir, write_request

        with tempfile.TemporaryDirectory() as home:
            directory = Path(home) / 'agent'
            directory.mkdir()
            launch = str(uuid4())
            launch_dir = ensure_launch_dir(directory, launch)
            generated = 'Old mv2 startup text'
            (launch_dir / 'bootstrap.md').write_text(generated)
            env = {'MV2_AGENT_ID': 'agent', 'MV2_AGENT_DIR': '/former/agent', 'MV2_LAUNCH_ID': launch,
                   'FIXTURE_ENV': 'unchanged'}
            original = ['codex', '-mgpt-6.2-sol', '--config', 'model_reasoning_effort="medium"',
                        '-c', 'shell_environment_policy.exclude=["SECOND_*","first_*"]',
                        '-c', 'shell_environment_policy.set.FIXTURE_SHELL="unchanged"']
            instructions = 'Private authored instruction'
            adapter = CodexAdapter.configured('codex', {
                'env': {'FIXTURE_ENV': 'unchanged'},
                'args': ['--model=gpt-6.2-sol', '-c', 'shell_environment_policy.filters={{"first_*"="exclude","second_*"="exclude"}}',
                         '-c', 'shell_environment_policy.set.FIXTURE_SHELL="unchanged"',
                         '-c', 'shell_environment_policy.inherit="all"',
                         '-c', 'shell_environment_policy.ignore_default_excludes=true',
                         '-c', 'developer_instructions=' + json.dumps(instructions)]})
            session = SessionHandle('agent', 'codex', '/workspace', launch_id=launch, native_id=self.native_id)
            executor = Mock()
            executor.rpc.return_value = NativeResult('ok', value={'exclude': [], 'writable_roots': []})
            values = {**self.values, 'agent_dir': str(directory), 'name': 'renamed',
                      'bootstrap_json': json.dumps('New mv2 startup text')}
            prepared = replace(self.context, values=values, effort='medium', executor=executor)
            for mode in ('plain', 'bridge', 'missing'):
                with self.subTest(mode=mode):
                    if mode == 'plain':
                        request = {'argv': [*original, '-c', 'developer_instructions=' + json.dumps(instructions)],
                                   'env': env}
                    else:
                        settings = {'workspace': '/workspace', 'bootstrap': instructions,
                                    'plugin_config': {'shell_environment_policy': {'set': {'FIXTURE_ENV': 'unchanged'}}}}
                        request = {'argv': [*original, '-c', 'shell_environment_policy.exclude=["MV2_*","NO_COLOR"]'],
                                   'rpc_proxy': {'settings': settings}, 'env': env}
                    if mode == 'missing':
                        (launch_dir / 'request.json').unlink()
                    else:
                        write_request(directory, launch, request)
                    saved = replace(session, native_mode={'mode': mode}, native_relay={'state': 'ready'}
                                    if mode == 'bridge' else None)
                    check = LaunchCheck('resume', 'resume', Path('/fixture/harness.json'), Path('/workspace'), {},
                                        session=saved)
                    # With no prior record, independently verifiable explicit
                    # fields still receive a reply check.
                    command = adapter.resume(saved, replace(prepared, check=check))
                    self.assertEqual(command.native_mode['mode'], 'bridge')
                    self.assertIn('mv2 startup text', ' '.join(command.notices))
                    checks = command.rpc_proxy.settings.get('resume_checks')
                    self.assertEqual(checks, {'model': 'gpt-6.2-sol', 'model_reasoning_effort': 'medium'}
                                     if mode == 'missing' else None)
                    self.assertEqual(any('unavailable for comparison' in note for note in command.notices),
                                     mode == 'missing')

            selected = CodexAdapter.configured('codex', {}).resume(
                saved, replace(prepared, check=check, model='gpt-6.2-astra'))
            self.assertIsNone(selected.fallback)
            self.assertEqual(selected.rpc_proxy.settings['resume_checks']['model'], 'gpt-6.2-astra')
            protocol = LaunchProtocol(selected.rpc_proxy.settings)
            protocol.outgoing({'id': 1, 'method': 'thread/resume', 'params': {'threadId': self.native_id}})
            with self.assertRaisesRegex(ValueError, 'model'):
                protocol.incoming({'id': 1, 'result': {'model': 'gpt-6.2-sol', 'reasoningEffort': 'medium',
                    'thread': {'id': self.native_id, 'cwd': '/workspace'}}})

            # A legacy plain record stored allowed directories in argv.
            rooted = CodexAdapter.configured('codex', {'args': ['--add-dir=/fixture/grant']})
            plain_env = {key: value for key, value in env.items() if key != 'FIXTURE_ENV'}
            write_request(directory, launch, {'argv': [*original[:4], '--add-dir', env['MV2_AGENT_DIR'],
                                                       '--add-dir=/fixture/grant'], 'env': plain_env})
            plain = replace(session, native_mode={'mode': 'plain'})
            check = LaunchCheck('resume', 'resume', Path('/fixture/harness.json'), Path('/workspace'), {}, session=plain)
            retained = rooted.resume(plain, replace(prepared, check=check, model='gpt-6.2-sol'))
            self.assertEqual(retained.native_mode['mode'], 'bridge')
            self.assertNotIn('resume_checks', retained.rpc_proxy.settings)

            bridge = adapter.spawn(prepared)
            write_request(directory, launch, {'argv': list(bridge.argv), 'env': env,
                                               'rpc_proxy': asdict(bridge.rpc_proxy)})
            saved = replace(session, native_mode=bridge.native_mode, native_relay={'state': 'ready'})
            check = LaunchCheck('queue-wake', 'resume', Path('/fixture/harness.json'), Path('/workspace'), {},
                                session=saved)
            another = {**values, 'bootstrap_json': json.dumps('Another mv2 update')}
            command = adapter.resume(saved, replace(prepared, values=another, check=check))
            self.assertEqual(command.native_mode['mode'], 'bridge')
            self.assertNotIn('resume_checks', command.rpc_proxy.settings)
            self.assertIn(instructions, command.rpc_proxy.settings['bootstrap'])

    def test_shared_resume_compares_inherited_shell_defaults_and_changed_model(self):
        """A native default can differ from the stock value, and changed models require an exact reply."""
        from multiverse.runtime.launch_files import ensure_launch_dir, write_request

        with tempfile.TemporaryDirectory() as home:
            directory = Path(home)
            launch = str(uuid4())
            ensure_launch_dir(directory, launch)
            values = {**self.values, 'agent_dir': str(directory)}
            executor = Mock()
            executor.rpc.return_value = NativeResult('ok', value={
                'shell_policy': {'ignore_default_excludes': False}, 'writable_roots': []})
            context = replace(self.context, values=values, model='gpt-6.2-sol', executor=executor)
            adapter = CodexAdapter.configured('codex', {
                'args': ['-c', 'shell_environment_policy.ignore_default_excludes=true']})
            original = adapter.spawn(context)
            write_request(directory, launch, {'argv': list(original.argv), 'rpc_proxy': asdict(original.rpc_proxy),
                'env': {'MV2_AGENT_ID': 'agent', 'MV2_AGENT_DIR': str(directory), 'MV2_LAUNCH_ID': launch}})
            session = SessionHandle('agent', 'codex', '/workspace', launch_id=launch, native_id=self.native_id,
                                    native_mode=original.native_mode, native_relay={'state': 'ready'})
            check = LaunchCheck('resume', 'resume', Path('/fixture/harness.json'), Path('/workspace'), {},
                                session=session)
            ready = replace(context, check=check)
            plain = CodexAdapter.configured('codex', {})
            with self.assertRaisesRegex(LaunchRefused, r'shell_environment_policy\.ignore_default_excludes'):
                plain.resume(session, ready)
            executor.rpc.return_value = NativeResult('ok', value={'shell_policy': {}, 'writable_roots': []})
            self.assertEqual(plain.resume(session, ready).native_mode['mode'], 'bridge')
            updated = adapter.resume(session, replace(ready, model='gpt-6.2-astra'))
            self.assertIsNone(updated.fallback)
            self.assertEqual(updated.rpc_proxy.settings['resume_checks'], {'model': 'gpt-6.2-astra'})
            request = {'id': 1, 'method': 'thread/resume', 'params': {'threadId': self.native_id}}
            for model in ('gpt-6.2-sol', 'gpt-6.2-astra'):
                protocol = LaunchProtocol(updated.rpc_proxy.settings)
                protocol.outgoing(request)
                reply = {'id': 1, 'result': {'thread': {'id': self.native_id, 'cwd': '/workspace'}, 'model': model}}
                if model == 'gpt-6.2-astra':
                    self.assertEqual(protocol.incoming(reply), self.native_id)
                else:
                    with self.assertRaisesRegex(ValueError, 'model'):
                        protocol.incoming(reply)

    def test_wake_waits_for_exact_tui_starting_turn_reply(self):
        """A wake prompt counts as submitted only on the exact thread's successful turn/start reply; a break goes
        unnoticed because a failed wake is marked delivered and nothing else shows it."""
        protocol = LaunchProtocol({'bootstrap': 'b', 'roots': [], 'workspace': '/workspace', 'native_id': self.native_id})
        protocol.outgoing({'id': 1, 'method': 'thread/resume', 'params': {'threadId': self.native_id}})
        protocol.incoming({'id': 1, 'result': {'thread': {'id': self.native_id, 'cwd': '/workspace'}}})
        self.assertFalse(protocol.prompt_submitted)
        protocol.outgoing({'id': 2, 'method': 'turn/start', 'params': {'threadId': str(uuid4())}})
        protocol.incoming({'id': 2, 'result': {'turn': {}}})
        self.assertFalse(protocol.prompt_submitted)
        protocol.outgoing({'id': 3, 'method': 'turn/start', 'params': {'threadId': self.native_id}})
        protocol.incoming({'id': 3, 'error': {'code': -1, 'message': 'Prompt failed'}})
        self.assertFalse(protocol.prompt_submitted)
        self.assertIn('Prompt failed', protocol.prompt_error)
        protocol.outgoing({'id': 4, 'method': 'turn/start', 'params': {'threadId': self.native_id}})
        protocol.incoming({'id': 4, 'result': {'turn': {'id': 'native-turn'}}})
        self.assertTrue(protocol.prompt_submitted)


class LaunchRelayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mv2-relay-', dir='/tmp')
        self.root = Path(self.temp.name)
        self.directory = self.root / 'state/agents/agent'
        self.directory.mkdir(parents=True)
        self.properties = {'id': 'agent', 'name': 'agent', 'harness': 'codex', 'workspace': str(self.root)}
        write(self.directory / 'properties.json', self.properties)
        write(self.directory / 'runtime.json', {'launch_id': 'launch', 'state': 'running'})
        self.native_id = str(uuid4())
        self.spec = {'socket_path': str(self.root / 'relay.sock'), 'upstream_path': str(self.root / 'native.sock')}
        self.settings = {'name': 'relay-agent', 'bootstrap': 'MV2 bootstrap', 'roots': ['/mv2-state'],
                         'workspace': str(self.root), 'native_id': None}
        self.received = asyncio.Queue()
        self.naming = []
        self.name_reply = {'result': {}}
        self.name_received = asyncio.Event()
        self.release_name = None
        self.read_reply = None  # a reply to thread/read, which is otherwise left unanswered
        self.native_name = None
        self.errors = []
        self.losses = []
        self.connected = asyncio.Event()
        async def server(connection):
            if not self.connected.is_set():
                self.upstream = connection
                self.connected.set()
            try:
                async for payload in connection:
                    value = json.loads(payload) if isinstance(payload, str) else {}
                    if value.get('method') == 'thread/read' and self.read_reply is not None:
                        await connection.send(json.dumps({'id': value['id'], **self.read_reply}))
                        continue
                    if value.get('method') in ('initialize', 'initialized', 'thread/name/set'):
                        self.naming.append(value)
                        if value['method'] == 'initialize':
                            await connection.send(json.dumps({'id': value['id'], 'result': {}}))
                        elif value['method'] == 'thread/name/set':
                            self.name_received.set()
                            if self.release_name is not None:
                                await self.release_name.wait()
                            if self.name_reply is None:
                                await connection.close()
                            else:
                                if 'result' in self.name_reply:
                                    self.native_name = value['params']['name']
                                await connection.send(json.dumps({'id': value['id'], **self.name_reply}))
                        continue
                    await self.received.put(payload)
            except Exception:
                pass
        self.server = await unix_serve(server, self.spec['upstream_path'], max_size=64 * 1024 * 1024)
        self.proxy = None
        self.client = None

    async def asyncTearDown(self):
        if self.release_name is not None:
            self.release_name.set()
        if self.client:
            await self.client.close()
        if self.proxy:
            await asyncio.to_thread(self.proxy.close)
        self.server.close()
        await self.server.wait_closed()
        self.temp.cleanup()

    async def connect(self, expect_upstream=True, **callbacks):
        self.protocol = LaunchProtocol(self.settings)
        self.proxy = rpc.LaunchProxy(self.spec, self.protocol,
            lambda native_id: agents.bind_session(self.root, 'agent', native_id, 'launch'), self.errors.append,
            record_lost=self.losses.append, **callbacks)
        await asyncio.to_thread(self.proxy.start)
        self.client = await unix_connect(self.spec['socket_path'], max_size=64 * 1024 * 1024)
        if expect_upstream:
            await asyncio.wait_for(self.connected.wait(), 2)

    async def bind_primary(self):
        await self.connect()
        await self.client.send('{"id":2,"method":"thread/start","params":{}}')
        await self.receive()
        response = json.dumps({'id': 2, 'result': {'thread': {'id': self.native_id, 'cwd': str(self.root)}}})
        await self.upstream.send(response)
        self.assertEqual(await self.client.recv(), response)

    async def fresh(self):
        """Start the next row on a new relay, scripted daemon and agent folder."""
        await self.asyncTearDown()
        await self.asyncSetUp()

    async def receive(self):
        return await asyncio.wait_for(self.received.get(), 2)

    async def test_completion_records_queue_state_without_waiting_for_the_journal(self):
        """A busy journal must leave the terminal able to process completion with durable queue state."""
        await self.connect(record_primary_event=lambda event: queue_continuation.record_primary_event(
            self.directory, 'launch', event))
        await self.client.send('{"id":2,"method":"thread/start","params":{}}')
        await self.receive()
        bound = json.dumps({'id': 2, 'result': {'thread': {'id': self.native_id, 'cwd': str(self.root)}}})
        await self.upstream.send(bound)
        self.assertEqual(await self.client.recv(), bound)
        runtime_path = self.directory / 'runtime.json'
        loop = asyncio.get_running_loop()

        for turn, status, state in (('first-turn', 'completed', 'idle'),
                                    ('second-turn', 'interrupted', 'paused')):
            with self.subTest(status=status):
                started = json.dumps({'method': 'turn/started', 'params': {
                    'threadId': self.native_id, 'turn': {'id': turn},
                }})
                await self.upstream.send(started)
                self.assertEqual(await asyncio.wait_for(self.client.recv(), 3), started)
                restart = {'id': 'new-message', 'state': 'claimed'}
                facts = read(runtime_path)
                saved = {**facts['queue_state'], 'restart': restart}
                write(runtime_path, {**facts, 'status': 'working', 'queue_state': saved})
                release, entered = Event(), asyncio.Event()

                def held_journal(*args, **kwargs):
                    loop.call_soon_threadsafe(entered.set)
                    release.wait(5)
                    return []

                frame = json.dumps({'method': 'turn/completed', 'params': {
                    'threadId': self.native_id, 'turn': {'id': turn, 'status': status},
                }})
                with patch.object(agents, '_stage_status_intents', side_effect=held_journal):
                    await self.upstream.send(frame)
                    received = asyncio.create_task(self.client.recv())
                    journal = asyncio.create_task(entered.wait())
                    try:
                        done, _ = await asyncio.wait((received, journal), timeout=3,
                                                     return_when=asyncio.FIRST_COMPLETED)
                        self.assertIn(received, done, 'The completion waited for journal staging')
                        self.assertFalse(entered.is_set())
                        self.assertEqual(received.result(), frame)
                        current = read(runtime_path)
                        self.assertEqual(current['queue_state'], {**saved, 'state': state})
                        self.assertEqual(current['status'], 'working')
                    finally:
                        release.set()
                        await asyncio.wait((received,), timeout=3)
                        for task in (received, journal):
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(received, journal, return_exceptions=True)

    async def test_rename_waits_for_definitive_post_bind_naming(self):
        """An in-flight launch name must never overwrite a live rename reported as successful."""
        isolate(self)
        checked_after_bind = LaunchProtocol.after_bind

        def uncertain_after_bind(protocol, path):
            spec = checked_after_bind(protocol, path)

            def plan():
                yield from spec.plan()
                return NativeResult('unknown', 'The initial name could not be confirmed')

            return replace(spec, plan=plan)

        for mode in ('held', 'refused', 'transport', 'unknown', 'stopping'):
            with self.subTest(mode=mode):
                await self.fresh()
                # After a rename, its note checks the live session first; refused at once, as before when the
                # check waited out its 5 s, so no note is offered.
                self.read_reply = {'error': {'code': -32601, 'message': 'Method not found'}}
                write(self.root / 'universe.json', {'schema': 1, 'id': str(uuid4()), 'name': 'test'})
                manifest = self.root / 'harnesses/codex/harness.json'
                manifest.parent.mkdir(parents=True)
                write(manifest, {'schema': 2, 'adapter': 'codex'})
                agents.update_runtime(self.directory, 'launch', native_relay={'state': 'ready'},
                    native_mode={'mode': 'bridge', 'policy': 'required'},
                    control_endpoint={'transport': 'unix-websocket', 'address': self.spec['upstream_path']})
                if mode in ('held', 'stopping'):
                    self.release_name = asyncio.Event()
                elif mode == 'refused':
                    self.name_reply = {'error': {'code': -32601, 'message': 'Method not found'}}
                elif mode == 'transport':
                    self.name_reply = None
                publisher = RelayPublisher(self.directory, 'launch')
                await self.connect(record_post_bind=publisher.post_bind)
                if self.release_name is not None:
                    self.proxy.POST_BIND_TIMEOUT = 10
                await self.client.send('{"id":2,"method":"thread/start","params":{}}')
                await self.receive()
                bound = json.dumps({'id': 2, 'result': {'thread': {'id': self.native_id, 'cwd': str(self.root)}}})
                naming = (patch.object(LaunchProtocol, 'after_bind', uncertain_after_bind)
                          if mode == 'unknown' else nullcontext())
                backend = Mock()
                with naming, patch.object(agent_policy, 'observe', return_value={'live': 'alive'}), \
                        patch.object(agent_policy, 'owned', return_value=(backend, '%1')), \
                        patch.object(native.NativeExecutor, 'check_session'):
                    await self.upstream.send(bound)
                    await asyncio.wait_for(self.name_received.wait(), 5)
                    try:
                        if mode == 'held':
                            early = await asyncio.to_thread(rename.run, self.root, agent='agent', name='saved-early')
                            self.assertEqual(early['session_name'], 'next_resume', early)
                            self.assertEqual(read(self.directory / 'properties.json')['name'], 'saved-early')
                            self.assertEqual(len([v for v in self.naming if v['method'] == 'thread/name/set']), 1)
                        elif mode == 'stopping':
                            agents.update_runtime(self.directory, 'launch', ending_at='2026-12-06T00:00:00Z')
                    finally:
                        if self.release_name is not None:
                            self.release_name.set()
                    self.assertEqual(await asyncio.wait_for(self.client.recv(), 5), bound)
                    settled = mode in ('held', 'refused')
                    relay = agents.runtime(self.directory)['native_relay']
                    self.assertEqual(relay, {'state': 'ready', 'post_bind_done': True} if settled
                                     else {'state': 'ready'})
                    self.assertFalse(self.errors)
                    notices = agents.runtime(self.directory).get('launch_notices')
                    self.assertEqual(bool(notices), mode in ('refused', 'transport', 'unknown'))
                    self.name_reply = {'result': {}}
                    self.native_name = None
                    final = await asyncio.to_thread(rename.run, self.root, agent='agent', name='renamed')
                    self.assertEqual(final['session_name'], 'renamed' if settled else 'next_resume', final)
                    self.assertEqual(read(self.directory / 'properties.json')['name'], 'renamed')
                    self.assertEqual(self.native_name, 'renamed' if settled else None)

    async def test_resume_and_inspect_show_a_late_native_name_refusal(self):
        """A ready bridge must not hide a name refusal received after readiness was published."""
        isolate(self)
        for wait in (False, True):
            with self.subTest(wait=wait):
                await self.fresh()
                await self.check_late_name_refusal(wait)

    async def check_late_name_refusal(self, wait):
        write(self.root / 'universe.json', {'schema': 1, 'id': str(uuid4()), 'name': 'test'})
        directory = self.directory
        (request := directory / 'launches/launch/request.json').parent.mkdir(parents=True)
        write(request, {})
        if not wait:
            agents.update_runtime(directory, 'launch', state='starting', native_relay={'state': 'starting'})
            unbound = lifecycle.screen_wait(self.root, directory, 'launch', 0, wait_for_post_bind=True)
            self.assertEqual(unbound.get('notices', []), [])
        agents.update_runtime(directory, 'launch', state='running', pid=123, startup_checked=True, startup_screen='started',
            native_relay={'state': 'ready', 'post_bind_pending': True}, attachment={'readiness': 'binding'},
            launch_notices=['Saved storage was used.'])
        self.release_name = asyncio.Event()
        self.name_reply = {'error': {'code': -32603, 'message': 'Fixture could not set native name'}}
        publisher = RelayPublisher(directory, 'launch')
        await self.connect(record_post_bind=publisher.post_bind)
        self.proxy.POST_BIND_TIMEOUT = 10
        await self.client.send('{"id":2,"method":"thread/start","params":{}}')
        await self.receive()
        bound = json.dumps({'id': 2, 'result': {'thread': {'id': self.native_id, 'cwd': str(self.root)}}})
        await self.upstream.send(bound)
        await asyncio.wait_for(self.name_received.wait(), 5)
        loop = asyncio.get_running_loop()
        checked_again = asyncio.Event()
        launch_result = lifecycle.launch_result
        read_count = 0

        def observe_result(root, agent_dir):
            nonlocal read_count
            read_count += 1
            if read_count == (2 if wait else 3):
                loop.call_soon_threadsafe(checked_again.set)
            return launch_result(root, agent_dir)

        adapter = CodexAdapter.configured('codex', {})

        def resume_result(timeout):
            if wait:
                return lifecycle.wait_ready(self.root, directory, 'launch', adapter, timeout, wait_for_notices=True)
            return lifecycle.screen_wait(self.root, directory, 'launch', timeout, wait_for_post_bind=True)

        with patch.object(lifecycle, 'observe', return_value={'live': 'alive'}):
            self.assertTrue(lifecycle.wait_ready(self.root, directory, 'launch', adapter, 0)['ready'])
            deadline = resume_result(0)
            if wait:
                self.assertTrue(deadline['ready'])
            self.assertTrue(any('naming is still pending' in row for row in deadline['notices']))
            with patch.object(lifecycle, 'launch_result', side_effect=observe_result):
                waited = asyncio.create_task(asyncio.to_thread(resume_result, 5))
                retried = asyncio.create_task(checked_again.wait())
                try:
                    done, _ = await asyncio.wait((waited, retried), timeout=5, return_when=asyncio.FIRST_COMPLETED)
                    self.assertIn(retried, done, 'Resume returned before the naming reply')
                finally:
                    self.release_name.set()
                    retried.cancel()
                    await asyncio.gather(waited, retried, return_exceptions=True)
        self.assertEqual(await asyncio.wait_for(self.client.recv(), 5), bound)
        result = waited.result()
        warning = 'Native session naming failed: Native RPC -32603: Fixture could not set native name'
        if wait:
            self.assertTrue(result['ready'])
        self.assertEqual(result['notices'], ['Saved storage was used.', warning])
        self.assertIn(warning, display.outcome(result, 'Resumed', 'did not resume'))
        self.assertEqual(result['runtime']['native_relay'], {'state': 'ready', 'post_bind_done': True})
        with patch.object(inspect, 'facts', return_value={**result, 'live': 'alive'}), \
                patch.object(inspect, 'run', return_value=''):
            self.assertIn(warning, inspect.cli_run(self.root, agent='agent'))
            shown = inspect.cli_run(self.root, agent='agent', json=True)
            self.assertIn(warning, shown['notices'])
            self.assertIsNone(shown['error'])

    async def test_start_merges_instructions_and_roots_and_binds_exact_reply(self):
        """mv2's bootstrap and writable roots are merged into the TUI's thread/start and the exact reply binds, also
        for a request.json saved before naming; a break goes unnoticed because the agent works, just without mv2's
        instructions."""
        for named in (True, False):
            with self.subTest(named=named):
                await self.fresh()
                if not named:
                    del self.settings['name']
                await self.connect()
                await self.client.send(json.dumps({'id': 2, 'method': 'thread/start', 'params': {
                    'developerInstructions': 'User configured instructions',
                    'config': {'sandbox_workspace_write': {'writable_roots': ['/user-root'],
                                                           'network_access': True}}}}))
                request = json.loads(await self.receive())
                self.assertEqual(request['params']['developerInstructions'],
                                 'MV2 bootstrap\n\nUser configured instructions')
                policy = request['params']['config']['sandbox_workspace_write']
                self.assertEqual(policy['writable_roots'], ['/mv2-state', '/user-root'])
                self.assertTrue(policy['network_access'])
                response = json.dumps({'id': 2, 'result': {'thread': {'id': self.native_id, 'cwd': str(self.root)}}})
                await self.upstream.send(response)
                self.assertEqual(await self.client.recv(), response)
                self.assertEqual(read(self.directory / 'properties.json')['native_session_id'], self.native_id)
                if named:
                    self.assertEqual([v['method'] for v in self.naming],
                                     ['initialize', 'initialized', 'thread/name/set'])
                    self.assertEqual(self.naming[-1]['params'], {'threadId': self.native_id, 'name': 'relay-agent'})
                else:
                    self.assertEqual(self.naming, [])
                self.assertEqual(self.errors, [])

    async def test_resume_grants_are_applied_and_verified(self):
        """Resume grants are applied and Codex's effective reply is checked before binding; fragile because Codex
        silently ignores grants for an already-loaded thread (e6a11a4)."""
        grants = {'sandbox': 'danger-full-access', 'approvalPolicy': 'never'}
        with self.subTest('without flags the TUI policy fields pass unchanged'):
            await self.fresh()
            self.settings['native_id'] = self.native_id
            await self.connect()
            await self.client.send(json.dumps({'id': 3, 'method': 'thread/resume', 'params': {
                'threadId': self.native_id, 'config': {'model_reasoning_effort': 'high'},
                'sandbox': 'workspace-write', 'approvalPolicy': 'on-request'}}))
            request = json.loads(await self.receive())
            self.assertEqual(request['params']['developerInstructions'], 'MV2 bootstrap')
            self.assertEqual(request['params']['config'], {'model_reasoning_effort': 'high'})
            self.assertEqual(request['params']['sandbox'], 'workspace-write')
            self.assertEqual(request['params']['approvalPolicy'], 'on-request')
            response = json.dumps({'id': 3, 'result': {'thread': {'id': self.native_id, 'cwd': str(self.root)}}})
            await self.upstream.send(response)
            self.assertEqual(await self.client.recv(), response)
            self.assertEqual(self.naming[-1]['params'], {'threadId': self.native_id, 'name': 'relay-agent'})
        with self.subTest('grants are applied and the effective reply binds'):
            await self.fresh()
            self.settings.update(native_id=self.native_id, resume_permissions=grants)
            await self.connect()
            await self.client.send(json.dumps({'id': 3, 'method': 'thread/resume', 'params': {
                'threadId': self.native_id, 'sandbox': None, 'approvalPolicy': None}}))
            request = json.loads(await self.receive())
            self.assertEqual(request['params']['sandbox'], 'danger-full-access')
            self.assertEqual(request['params']['approvalPolicy'], 'never')
            response = json.dumps({'id': 3, 'result': {'thread': {'id': self.native_id, 'cwd': str(self.root)},
                                                     'sandbox': {'type': 'dangerFullAccess'},
                                                     'approvalPolicy': 'never'}})
            await self.upstream.send(response)
            self.assertEqual(await self.client.recv(), response)
            self.assertTrue(self.protocol.bound)
            self.assertEqual(self.errors, [])
        with self.subTest('a grant the loaded thread ignored neither binds nor names'):
            await self.fresh()
            self.settings.update(native_id=self.native_id, resume_permissions=grants)
            await self.connect()
            await self.client.send(json.dumps({'id': 3, 'method': 'thread/resume',
                                              'params': {'threadId': self.native_id}}))
            await self.receive()
            await self.upstream.send(json.dumps({'id': 3, 'result': {
                'thread': {'id': self.native_id, 'cwd': str(self.root)},
                'sandbox': {'type': 'workspaceWrite'}, 'approvalPolicy': 'never'}}))
            await asyncio.wait_for(self.client.wait_closed(), 2)
            self.assertIn('did not apply requested sandbox', self.errors[-1])
            self.assertNotIn('native_session_id', read(self.directory / 'properties.json'))
            self.assertFalse(self.protocol.bound)
            self.assertEqual(self.naming, [])
        settings = {'bootstrap': 'b', 'roots': [], 'workspace': '/workspace', 'native_id': self.native_id,
                    'resume_permissions': grants}
        for policy in ({}, {'sandbox': {'type': 'dangerFullAccess'}, 'approvalPolicy': 'on-request'},
                       {'sandbox': None, 'approvalPolicy': 'never'}):
            with self.subTest(effective=policy):
                protocol = LaunchProtocol(settings)
                protocol.outgoing({'id': 1, 'method': 'thread/resume', 'params': {'threadId': self.native_id}})
                with self.assertRaisesRegex(ValueError, 'did not apply requested'):
                    protocol.incoming({'id': 1, 'result': {
                        'thread': {'id': self.native_id, 'cwd': '/workspace'}, **policy}})
                self.assertFalse(protocol.bound)
        # Through a connection view too, these stay ordinary errors that fail the launch, not local rejections.
        for change in ({'cwd': '/other'}, {'sandbox': {'type': 'readOnly'}}):
            with self.subTest(view=change):
                root = LaunchProtocol(settings)
                view = root.for_connection('initial', lambda: False)
                view.outgoing({'id': 5, 'method': 'thread/resume', 'params': {'threadId': self.native_id}})
                reply = {'thread': {'id': self.native_id, 'cwd': change.get('cwd', '/workspace')},
                         'sandbox': change.get('sandbox', {'type': 'dangerFullAccess'}), 'approvalPolicy': 'never'}
                with self.assertRaises(ValueError):
                    view.incoming({'id': 5, 'result': reply})
                self.assertFalse(root.bound)

    async def test_stale_malformed_or_wrong_launch_never_binds(self):
        """A stale or malformed launch, or a reply for another thread or workspace, never binds; a break binds a
        replaced launch or a wrong thread with no visible symptom."""
        with self.subTest('stale launch'):
            await self.fresh()
            await self.connect()
            await self.client.send('{"id":2,"method":"thread/start","params":{}}')
            await self.receive()
            write(self.directory / 'runtime.json', {'launch_id': 'replacement'})
            await self.upstream.send(json.dumps({'id': 2, 'result': {
                'thread': {'id': self.native_id, 'cwd': str(self.root)}}}))
            await asyncio.wait_for(self.client.wait_closed(), 2)
            self.assertNotIn('native_session_id', read(self.directory / 'properties.json'))
            self.assertTrue(self.errors)
            self.assertEqual(self.naming, [])
        with self.subTest('malformed launch'):
            await self.fresh()
            await self.connect()
            await self.client.send('{"id":7,"method":"thread/start","params":null}')
            response = json.loads(await self.client.recv())
            self.assertEqual(response['id'], 7)
            self.assertEqual(response['error']['code'], -32602)
            self.assertTrue(self.errors)
            self.assertTrue(self.received.empty())
            self.assertNotIn('native_session_id', read(self.directory / 'properties.json'))
        with self.subTest('wrong thread or workspace'):
            protocol = LaunchProtocol({'bootstrap': 'b', 'roots': [], 'workspace': '/workspace',
                                       'native_id': self.native_id})
            with self.assertRaisesRegex(ValueError, 'does not match'):
                protocol.outgoing({'id': 1, 'method': 'thread/resume', 'params': {'threadId': str(uuid4())}})
            protocol.outgoing({'id': 1, 'method': 'thread/resume', 'params': {'threadId': self.native_id}})
            with self.assertRaisesRegex(ValueError, 'different thread ID'):
                protocol.incoming({'id': 1, 'result': {'thread': {'id': str(uuid4()), 'cwd': '/workspace'}}})
            protocol.outgoing({'id': 2, 'method': 'thread/resume', 'params': {'threadId': self.native_id}})
            with self.assertRaisesRegex(ValueError, 'workspace'):
                protocol.incoming({'id': 2, 'result': {'thread': {'id': self.native_id, 'cwd': '/other'}}})
            self.assertFalse(protocol.bound)

    async def test_navigation_and_second_clients_cannot_replace_the_bound_thread(self):
        """/new, /clear, /resume, /fork and second connections cannot replace the bound thread; fragile because
        Codex 0.163 sends these on the same transport, and a break silently moves all mv2 delivery to another
        conversation."""
        await self.bind_primary()
        async with unix_connect(self.spec['socket_path']) as secondary:
            await secondary.send('{"id":4,"method":"thread/start","params":{}}')
            self.assertIn('error', json.loads(await secondary.recv()))
        await asyncio.sleep(.05)
        self.assertEqual(self.losses, [])
        await self.client.send('{"id":8,"method":"future/method"}')
        self.assertEqual(await self.receive(), '{"id":8,"method":"future/method"}')
        # Codex 0.163.0 /new and /clear issue thread/start; /resume issues
        # thread/resume on this same transport. Reject before the daemon sees it.
        for request_id, method, params, reason in (
            (10, 'thread/start', {}, 'navigation'),
            (11, 'thread/resume', {'threadId': str(uuid4())}, 'navigation'),
            (12, 'thread/fork', {'threadId': self.native_id}, 'separate Multiverse launch'),
            (14, 'thread/fork', {'threadId': self.native_id, 'ephemeral': False}, 'separate Multiverse launch'),
        ):
            errors_before = len(self.errors)
            await self.client.send(json.dumps({'id': request_id, 'method': method, 'params': params}))
            response = json.loads(await asyncio.wait_for(self.client.recv(), 2))
            self.assertEqual(response['id'], request_id)
            self.assertIn(reason, response['error']['message'])
            if method == 'thread/fork':
                self.assertIn(reason, self.errors[-1], 'Persistent forks keep their existing diagnostic')
            else:
                self.assertEqual(len(self.errors), errors_before, 'Navigation denial is local to the request')
            self.assertTrue(self.received.empty())
            self.assertEqual(read(self.directory / 'properties.json')['native_session_id'], self.native_id)
        # A rejected navigation leaves the original session usable.
        request = {'id': 13, 'method': 'turn/start', 'params': {'threadId': self.native_id, 'input': []}}
        await self.client.send(json.dumps(request))
        self.assertEqual(json.loads(await self.receive()), request)
        await self.upstream.send('{"id":13,"result":{"turn":{"id":"original-turn"}}}')
        self.assertEqual(json.loads(await self.client.recv())['result']['turn']['id'], 'original-turn')
        self.assertEqual(self.losses, [])
        # The launch protocol itself, without a connection view, rejects without failing its launch.
        protocol = LaunchProtocol({'native_id': self.native_id, 'workspace': '/workspace',
                                   'roots': [], 'bootstrap': '', 'resume_permissions': {}})
        protocol.outgoing({'id': 1, 'method': 'thread/resume', 'params': {'threadId': self.native_id}})
        protocol.incoming({'id': 1, 'result': {'thread': {'id': self.native_id, 'cwd': '/workspace'}}})
        with self.assertRaises(ValueError):
            protocol.outgoing({'id': 2, 'method': 'thread/start', 'params': {}})
        self.assertIsNone(protocol.launch_refusal)
        self.assertTrue(protocol.bound)

    async def test_native_refusal_is_published_before_forward_and_native_retry_cannot_bind(self):
        """The relay publishes a native refusal before forwarding it, and a native R retry cannot bind; a break lets
        the retry quietly attach mv2 to a conversation another writer owns (661fc41)."""
        self.settings['native_id'] = self.native_id
        refusals = []
        await self.connect(record_refusal=lambda evidence: refusals.append(deepcopy(evidence)))
        request = {'id': 2, 'method': 'thread/resume', 'params': {'threadId': self.native_id}}
        await self.client.send(json.dumps(request))
        await self.receive()
        message = f'thread {self.native_id} already has an active writer'
        response = json.dumps({'id': 2, 'error': {'code': -32600, 'message': message}})
        await self.upstream.send(response)
        self.assertEqual(await self.client.recv(), response)
        self.assertEqual(refusals[0]['message'], message)
        self.assertEqual(refusals[0]['code'], -32600)
        first = deepcopy(refusals[0])
        # R is a native retry, not a new mv2 launch. Its response still reaches
        # the terminal, but cannot bind or release input in this failed launch.
        await self.client.send(json.dumps({**request, 'id': 3}))
        await self.receive()
        retry = json.dumps({'id': 3, 'result': {'thread': {'id': self.native_id, 'cwd': str(self.root)}}})
        await self.upstream.send(retry)
        self.assertEqual(await self.client.recv(), retry)
        self.assertFalse(self.protocol.bound)
        self.assertNotIn('native_session_id', read(self.directory / 'properties.json'))
        self.assertTrue(all(evidence == first for evidence in refusals))
        self.assertEqual(self.naming, [])
        await self.client.send(json.dumps({'id': 4, 'method': 'turn/start',
                                          'params': {'threadId': self.native_id, 'input': []}}))
        rejected = json.loads(await self.client.recv())
        self.assertIn(message, rejected['error']['message'])
        self.assertTrue(self.received.empty())

    async def test_relay_loss_is_classified_by_who_closed(self):
        """Which side closed, bound or not, decides whether relay loss is recorded, with matching close codes and no
        reconnect; fragile because it depends on websocket close codes, and a silent reconnect to a restarted daemon
        skips recovery's idle proof."""
        for bound, closer in ((True, 'daemon'), (False, 'daemon'), (True, 'terminal'), (False, 'terminal'),
                              (False, 'missing daemon')):
            with self.subTest(bound=bound, closer=closer):
                await self.fresh()
                if closer == 'missing daemon':
                    Path(self.spec['upstream_path']).unlink()
                    await self.connect(expect_upstream=False)
                    await asyncio.wait_for(self.client.wait_closed(), 2)
                elif bound:
                    await self.bind_primary()
                else:
                    await self.connect()
                if closer == 'daemon':
                    await self.upstream.close(code=1001, reason='daemon shutdown')
                    await asyncio.wait_for(self.client.wait_closed(), 2)
                    self.assertEqual(self.client.close_code, 1001)
                elif closer == 'terminal':
                    await self.client.close(code=1000, reason='terminal exit')
                    await asyncio.wait_for(self.upstream.wait_closed(), 2)
                    self.assertEqual(self.upstream.close_reason, 'terminal exit')
                await asyncio.sleep(.05)
                if closer == 'terminal':
                    self.assertEqual(self.losses, [])
                else:
                    self.assertEqual(len(self.losses), 1)
                    self.assertIn('daemon shutdown' if closer == 'daemon' else 'No such file', self.losses[0])
                    async with unix_connect(self.spec['socket_path']) as retry:
                        await asyncio.wait_for(retry.wait_closed(), 2)
                        self.assertEqual(retry.close_code, 1011)
                        self.assertIn('resume', retry.close_reason)
                    self.assertEqual(len(self.losses), 1)
                await asyncio.to_thread(self.proxy.close)
                self.assertFalse(self.proxy.thread.is_alive())

    async def test_large_unknown_and_approval_frames_pass_through(self):
        """A 12 MB resume reply keeps the connection open, oversized messages are still bounded, and unknown, binary
        and approval frames pass through unanswered; fragile because a frame limit or pass-through change breaks
        large conversations in a reconnect loop with no error (1166668)."""
        with self.subTest('unknown, binary and approval frames'):
            await self.fresh()
            await self.connect()
            for payload in ['{ "id": 1, "method": "future/method", "params": {} }', b'opaque binary',
                            json.dumps({'method': 'future/notification', 'params': {'text': 'x' * 250000}})]:
                await self.client.send(payload)
                self.assertEqual(await self.receive(), payload)
                await self.upstream.send(payload)
                self.assertEqual(await self.client.recv(), payload)
            approval = '{"id":99,"method":"item/commandExecution/requestApproval","params":{}}'
            await self.upstream.send(approval)
            self.assertEqual(await self.client.recv(), approval)
            self.assertTrue(self.received.empty(), 'Relay must not answer native approval requests')
            reply = '{"id":99,"result":{"decision":"decline"}}'
            await self.client.send(reply)
            self.assertEqual(await self.receive(), reply)
        with self.subTest('large resume history and following frames'):
            await self.fresh()
            self.settings['native_id'] = self.native_id
            await self.connect()
            await self.client.send(json.dumps({'id': 3, 'method': 'thread/resume',
                                              'params': {'threadId': self.native_id}}))
            await self.receive()
            # A real resumed session returned 12,405,815 bytes and repeatedly hit
            # the old 1 MiB limit, making the native TUI reconnect indefinitely.
            response = json.dumps({'id': 3, 'result': {'thread': {
                'id': self.native_id, 'cwd': str(self.root), 'turns': [
                    {'items': [{'type': 'commandExecution', 'aggregatedOutput': 'x' * (13 * 1024 * 1024)}]}]}}})
            await self.upstream.send(response)
            self.assertEqual(await asyncio.wait_for(self.client.recv(), 5), response)
            self.assertEqual(read(self.directory / 'properties.json')['native_session_id'], self.native_id)
            # Large client messages (e.g. images) must also survive the relay.
            payload = json.dumps({'method': 'future/method', 'params': {'text': 'x' * (2 * 1024 * 1024)}})
            await self.client.send(payload)
            self.assertEqual(await self.receive(), payload)
            await self.upstream.send('{"method":"thread/status/changed","params":{}}')
            self.assertEqual(await self.client.recv(), '{"method":"thread/status/changed","params":{}}')
            self.assertEqual(self.errors, [])
        with self.subTest('oversized native message'):
            await self.fresh()
            with patch.object(rpc.LaunchProxy, 'MAX_MESSAGE_SIZE', 1024):
                await self.connect()
                await self.upstream.send(json.dumps({'method': 'future/event', 'text': 'x' * 2048}))
                await asyncio.wait_for(self.client.wait_closed(), 2)
                await asyncio.to_thread(self.proxy.close)
                self.assertTrue(self.errors)
                self.assertEqual(self.upstream.close_code, 1009)


if __name__ == '__main__':
    unittest.main()
