"""A non-Codex service uses the same launch, observation and recovery boundary."""
from contextlib import redirect_stdout
from dataclasses import asdict, replace
import asyncio
import io
import json
from itertools import product
from pathlib import Path
import shutil
import sys
import threading
from unittest.mock import Mock, patch

from websockets.sync.server import unix_serve
from websockets.sync.client import unix_connect
from websockets.exceptions import ConnectionClosed

from multiverse.universe import agents
from multiverse.runtime import lifecycle
from multiverse import harnesses
from multiverse.runtime import native, recovery, rpc, runner
from multiverse.harnesses.base import ConfiguredAdapter
from multiverse.harnesses.types import (AttachmentSpec, CommandSpec, NativeActivity, NativeEndpoint,
    NativeResult, RpcNotification, RpcProxySpec, RpcRequest, RpcSpec, ServiceIdentity, SharedServiceSpec,
    SessionHandle)
from multiverse.store import now, read, write
from test_multiverse import BaseTest
from test_operations import FourthAdapter


class ServiceAdapter(FourthAdapter):
    """Independent provider: no Codex/base inheritance or native method names."""
    name = 'service-test'

    def __init__(self, address, home):
        super().__init__()
        self.address, self.home = address, home
        self.policy = AttachmentSpec('service', 'binding', 'idle-existing-service')
        self.observation = None

    def command(self, context):
        info = {'address': self.address, 'client': '1', 'service': '1'}
        return CommandSpec((sys.executable, '-c', 'pass'),
            shared_service=SharedServiceSpec((sys.executable, '-c', f'print({json.dumps(info)!r})'),
                'address', ('client', 'service'), {'TEST_NATIVE_HOME': str(self.home)},
                identity=ServiceIdentity('service-test', {'storage': str(self.home)})),
            control_endpoint=NativeEndpoint('unix-websocket', context.values['control_socket']),
            rpc_proxy=RpcProxySpec(context.values['control_socket'],
                context.endpoint.address if context.endpoint else '',
                {'native_id': context.values['session_id'], 'workspace': context.values['workspace'],
                 'grant': 'local-only'}, binds_session=True), attachment=self.policy)

    def spawn(self, context):
        self.calls.append(('spawn', context))
        return self.command(context)

    def resume(self, session, context):
        self.calls.append(('resume', session, context))
        if session.native_id != context.values['session_id'] or session.workspace != context.values['workspace']:
            raise ValueError('Wrong native binding')
        return self.command(context)

    def launch_proxy(self, settings):
        return BindingProtocol(settings)

    def attachment_recovery(self, session):
        def plan():
            yield RpcRequest('hello-service', {}, (RpcNotification('client-ready', {'observer': True}),))
            response = yield RpcRequest('conversation-inventory', {'id': session.native_id})
            value = response['result']
            observed = NativeActivity(value['id'], value['workspace'], session.service,
                value['status'], value['active'], value['waiting'], value['queued'], value['background'])
            return NativeResult('ok', value=self.observation or observed)
        return RpcSpec(session.service.endpoint.address, plan, max_requests=2)


class BindingProtocol:
    def __init__(self, settings):
        self.settings, self.bound = settings, False

    def outgoing(self, value):
        return value

    def incoming(self, value):
        bound = value.get('result')
        if bound != self.settings:
            raise ValueError('Native identity, workspace or effective grant differs')
        self.bound = True
        return bound['native_id']


class NativeBackendTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.address = str(self.work / 'service.sock')
        self.adapter = ServiceAdapter(self.address, self.work / 'storage')
        self.requests = []
        self.inventory = {'status': 'idle', 'active': False, 'waiting': False, 'queued': False, 'background': False}
        def serve(connection):
            for data in connection:
                request = json.loads(data)
                self.requests.append(request)
                if 'id' not in request:
                    continue
                value = {} if request['method'] != 'conversation-inventory' else {
                    **self.inventory, 'id': request['params']['id'], 'workspace': str(self.work)}
                if request['method'] == 'attach-conversation':
                    value = request['params']
                connection.send(json.dumps({'id': request['id'], 'result': value}))
        server = unix_serve(serve, path=self.address, close_timeout=.1)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.enterContext(patch.object(harnesses, 'load', return_value=self.adapter))
        self.enterContext(patch.object(lifecycle, 'observe', return_value={'live': 'dormant'}))
        self.backend = Mock()
        self.terminal = {'socket': '/fake', 'session': '$1', 'pane': '%1'}
        self.backend.create.return_value = self.backend.respawn.return_value = self.terminal
        self.enterContext(patch.object(lifecycle, 'Tmux', return_value=self.backend))
        # This fake terminal has an answering server, including during a wake's
        # recorded-socket check; it never invokes a real tmux client.
        self.enterContext(patch('multiverse.terminal.recovery.observe', return_value=('', None)))
        self.result = lifecycle.start(self.root, name='service-worker', harness='service-test')
        self.directory = agents.directory(self.root, self.result['id'])
        self.addCleanup(self.clean_sockets)
        self.properties = read(self.directory / 'properties.json')
        self.facts = agents.runtime(self.directory)
        self.launch = self.facts['launch_id']
        self.facts.update(state='running', status='idle', pid=123, startup_checked=True, startup_delivery='ready',
            native_relay={'state': 'ready'}, recovery_snapshot={'safe': True, 'at': now(),
                'native_id': self.properties['native_session_id'], 'status_version': 0,
                'workspace': self.properties['workspace'], 'service': self.facts['native_service']})
        write(self.directory / 'runtime.json', self.facts)

    def clean_sockets(self):
        for path in (self.directory / 'launches').glob('*'):
            shutil.rmtree(Path('/tmp') / ('mv2-native-' + path.name), ignore_errors=True)

    def session(self):
        return SessionHandle.from_records(self.properties, self.facts, self.directory)

    def test_recovery_qualifies_only_an_exact_idle_service_session(self):
        """Core's recovery check qualifies only a proven-idle observation of this exact session, workspace and service,
        speaking only the provider's own methods; any truthy, None or 'false' field that qualifies restarts a working
        agent mid-turn, unattended."""
        session = self.session()
        self.assertEqual(session.service.identity.provider, 'service-test')
        self.assertEqual(session.service.endpoint.address, self.address)
        request = read(self.directory / 'launches' / self.launch / 'request.json')
        self.assertNotEqual(request['rpc_proxy']['socket_path'], self.address)
        self.assertEqual(session.service.lifetime, 'external')
        self.assertEqual(self.properties['native_environment'], {'TEST_NATIVE_HOME': str(self.adapter.home)})
        result = recovery.check(self.properties, self.facts, self.directory)
        self.assertEqual(result.state, 'ok')
        self.assertIsInstance(result.value, NativeActivity)
        self.assertEqual([r['method'] for r in self.requests],
                         ['hello-service', 'client-ready', 'conversation-inventory'])
        self.assertNotIn('id', self.requests[1])
        self.assertEqual(self.requests[-1]['params']['id'], session.native_id)
        self.requests.clear()
        published = []
        async def observe():
            task = asyncio.create_task(rpc.watch(self.adapter.attachment_recovery(session), lambda value: None,
                                                 published.append))
            for _ in range(100):
                if published:
                    break
                await asyncio.sleep(.01)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        asyncio.run(observe())
        self.assertIsInstance(published[0], NativeActivity)
        self.assertEqual([r['method'] for r in self.requests],
                         ['hello-service', 'client-ready', 'conversation-inventory'])
        self.requests.clear()
        def plan():
            yield RpcRequest('initialize', {})
            return NativeResult('ok')
        self.assertEqual(rpc.execute(RpcSpec(self.address, plan)).state, 'ok')
        self.assertEqual([r['method'] for r in self.requests], ['initialize'])
        for key, value in product(('active', 'waiting', 'queued', 'background'), (True, None, 0, 'false')):
            with self.subTest(key=key, value=value):
                self.inventory[key] = value
                self.assertEqual(recovery.check(self.properties, self.facts, self.directory).state, 'unavailable')
            self.inventory[key] = False
        for status in ('unknown', 'working', 'waiting', None):
            with self.subTest(status=status):
                self.inventory['status'] = status
                self.assertEqual(recovery.check(self.properties, self.facts, self.directory).state, 'unavailable')
        self.inventory['status'] = 'idle'
        good = NativeActivity(session.native_id, str(self.work), session.service, 'idle', False, False, False, False)
        for observation in ({'safe': True}, replace(good, native_id='other'),
                            replace(good, workspace='/elsewhere'), replace(good, service=None)):
            with self.subTest(observation=observation):
                self.adapter.observation = observation
                self.assertEqual(recovery.check(self.properties, self.facts, self.directory).state, 'unavailable')
        self.adapter.observation = None
        elsewhere = replace(self.adapter.attachment_recovery(session), socket_path='/other')
        with patch.object(self.adapter, 'attachment_recovery', return_value=elsewhere), \
             patch.object(rpc, 'execute') as execute:
            self.assertEqual(recovery.check(self.properties, self.facts, self.directory).state, 'unavailable')
        execute.assert_not_called()
        service = self.facts['native_service']
        for changed in (None, {**service, 'lifetime': 'owned'},
                        {**service, 'identity': {'provider': 'other', 'scope': {'storage': '/other'}}},
                        {**service, 'endpoint': {'transport': 'unix-websocket', 'address': '/other.sock'}}):
            with self.subTest(service=changed):
                self.assertIsNotNone(recovery.eligibility(self.properties, {**self.facts, 'native_service': changed}))
        self.assertIsNotNone(recovery.eligibility({**self.properties, 'workspace': '/other'}, self.facts))

    def test_launches_without_a_service_policy_never_schedule_recovery(self):
        """Launches without a service-owned recovery policy (Claude, Pi, plain, a changed policy) never schedule
        recovery or monitors; the decision sits in the runner's relay-loss callback, and recovering a terminal-owned
        agent kills its work."""
        plain = ConfiguredAdapter('plain', {'spawn': ['native'], 'resume': ['native', '{session_id}']})
        for name, adapter in (('plain', plain), *((name, harnesses.BUILTINS[name].configured(name, {}))
                                                  for name in ('claude', 'pi'))):
            with self.subTest(adapter=name):
                self.assertIsNone(adapter.attachment_recovery(self.session()))
                self.assertIsNone(adapter.retained_usage(self.session(), self.facts))
        for policy in (None, asdict(AttachmentSpec()), {**self.facts['attachment'], 'work_owner': 'terminal'}):
            with self.subTest(policy=policy):
                write(self.directory / 'runtime.json', {**self.facts, 'attachment': policy})
                with patch.object(recovery.subprocess, 'Popen') as worker:
                    runner.RelayPublisher(self.directory, self.launch)('lost')
                worker.assert_not_called()
                self.assertEqual(agents.runtime(self.directory)['auto_recovery']['state'], 'skipped')
        with patch.object(self.adapter, 'attachment_recovery', return_value=None):
            self.assertEqual(recovery.check(self.properties, self.facts, self.directory).state, 'unavailable')
        write(self.directory / 'runtime.json', self.facts)
        launch = self.directory / 'launches' / self.launch
        request = read(launch / 'request.json')
        request['attachment'] = None
        write(launch / 'request.json', request)
        process = Mock(pid=123)
        process.poll.return_value = process.wait.return_value = 0
        with patch.object(runner.sys, 'argv', ['runner', str(launch)]), \
             patch.object(runner, 'process_started', return_value=None), \
             patch.object(runner.subprocess, 'Popen', return_value=process), \
             patch.object(rpc, 'LaunchProxy'), patch.object(runner, 'StatusWatcher') as status, \
             patch.object(recovery, 'RecoveryMonitor') as monitor, patch.object(runner, 'StartupDelivery'), \
             patch.object(runner, 'launch_diagnostic', return_value={}):
            self.assertEqual(runner.main(), 0)
        status.assert_not_called()
        monitor.assert_not_called()

    def test_recovery_respawns_attachment_and_never_runs_service_start(self):
        """Recovery respawns the pane on the same native session with no resume prompt and never starts a service; a
        break replays a message or creates a second daemon, and neither is visible."""
        with patch.object(recovery.subprocess, 'Popen'):
            runner.RelayPublisher(self.directory, self.launch)('service unavailable')
        pane = {'pane_id': '%1', 'pane_dead': '1', '@mv2_agent_id': self.properties['id'],
                '@mv2_universe_id': self.properties['universe_id'], '@mv2_launch_id': self.launch}
        self.backend.snapshot.return_value = ({'%1': pane}, None)
        with patch.object(recovery, 'owned', return_value=(self.backend, '%1')), \
             patch.object(recovery, 'frontend_children', return_value=False), \
             patch.object(native, 'start_shared_service', side_effect=AssertionError('Recovery started a service')), \
             patch.object(lifecycle, 'wait_ready', return_value={'ready': True}):
            recovery.run(self.directory, self.launch)
        facts = agents.runtime(self.directory)
        self.assertNotEqual(facts['launch_id'], self.launch)
        self.assertEqual(facts['auto_recovery']['state'], 'resuming')
        self.assertEqual(facts['native_service'], self.facts['native_service'])
        self.assertEqual(read(self.directory / 'properties.json')['native_session_id'], self.session().native_id)
        self.backend.respawn.assert_called_once()
        self.assertEqual(self.backend.configure_status.call_count, 2)
        request = read(self.directory / 'launches' / facts['launch_id'] / 'request.json')
        self.assertIsNone(request['fallback'])
        self.assertIsNone(request['resume_message_id'])
        self.assertEqual(request['rpc_proxy']['upstream_path'], self.address)
        self.assertTrue(all(call[-1].resume_prompt is None for call in self.adapter.calls))

    def test_adapter_supplied_scope_and_endpoint_are_revalidated(self):
        """A mismatched account scope, endpoint, binding or lifetime from the adapter refuses before any service or
        terminal starts; a lax check attaches an agent to another account's daemon or lets core kill a shared
        daemon."""
        command = self.adapter.command(self.adapter.calls[-1][-1])
        native.validate_recovery_command(command, self.session())
        for changed in (replace(command, shared_service=None), replace(command, attachment=None),
                        replace(command, rpc_proxy=replace(command.rpc_proxy, binds_session=False)),
                        replace(command, rpc_proxy=replace(command.rpc_proxy, upstream_path='/other.sock')),
                        replace(command, shared_service=replace(command.shared_service, lifetime='owned'))):
            with self.subTest(command=changed), self.assertRaises(ValueError):
                native.validate_recovery_command(changed, self.session())
        with patch.object(native.subprocess, 'run') as run, self.assertRaisesRegex(ValueError, 'externally owned'):
            native.start_shared_service(replace(command.shared_service, lifetime='owned'), self.work,
                                        self.work / 'log', ())
        run.assert_not_called()
        home, self.adapter.home = self.adapter.home, self.work / 'different-account'
        with patch.object(native, 'start_shared_service') as start, self.assertRaisesRegex(ValueError, 'scope'):
            lifecycle.start(self.root, resume=self.properties['id'])
        start.assert_not_called()
        self.assertEqual(agents.runtime(self.directory), self.facts)
        self.backend.respawn.assert_not_called()
        self.adapter.home = home
        original = self.adapter.command
        def other_endpoint(context):
            command = original(context)
            return replace(command, rpc_proxy=replace(command.rpc_proxy, upstream_path='/other.sock'))
        with patch.object(self.adapter, 'command', side_effect=other_endpoint), \
             self.assertRaisesRegex(RuntimeError, 'different service endpoint'):
            lifecycle.start(self.root, name='other-endpoint', harness='service-test')

    def fallback_fixture(self, initial, selected):
        launch = self.directory / 'launches' / self.launch
        request = read(launch / 'request.json')
        request['attachment']['mouse'] = initial
        request['fallback'] = asdict(CommandSpec(('plain',), attachment=AttachmentSpec(mouse=selected)))
        write(launch / 'request.json', request)
        proxy = Mock()
        proxy.protocol.bound = False
        proxy.start.side_effect = RuntimeError('relay unavailable')
        return launch, proxy

    def test_stale_generation_or_foreign_pane_cannot_change_fallback_options_or_start_child(self):
        """A runner of an outdated generation, or in a foreign pane, starts no child and changes no tmux option; a late
        runner races a resume, and a break starts a duplicate native process."""
        original_request = read(self.directory / 'launches' / self.launch / 'request.json')
        for stale, initial, selected in product((True, False), repeat=3):
            with self.subTest(stale=stale, initial=initial, selected=selected):
                write(self.directory / 'runtime.json', self.facts)
                write(self.directory / 'launches' / self.launch / 'request.json', original_request)
                launch, proxy = self.fallback_fixture(initial, selected)
                if stale:
                    def replaced():
                        write(self.directory / 'runtime.json', {**self.facts, 'launch_id': 'replacement'})
                        raise RuntimeError('relay unavailable')
                    proxy.start.side_effect = replaced
                self.backend.run.reset_mock()
                with patch.object(runner.sys, 'argv', ['runner', str(launch)]), \
                     patch.object(rpc, 'LaunchProxy', return_value=proxy), \
                     patch.object(runner, 'process_started', return_value=None), \
                     patch.object(runner.subprocess, 'Popen') as child, \
                     patch('multiverse.terminal.tmux.owned', side_effect=ValueError('Foreign pane')) as owned, \
                     patch.object(runner, 'launch_diagnostic', return_value={}), patch.object(native, 'flush_startup'):
                    if stale:
                        with self.assertRaisesRegex(ValueError, 'Outdated launch'):
                            runner.main()
                    else:
                        self.assertEqual(runner.main(), 1)
                child.assert_not_called()
                self.backend.run.assert_not_called()
                if stale:
                    owned.assert_not_called()
                else:
                    owned.assert_called_once()

    def test_real_relay_binds_only_after_provider_identity_workspace_and_grant_validation(self):
        """The real websocket relay binds only when native id, workspace and grant match, also for a protocol without
        for_connection, whose shared state no connection's cleanup may touch; a break goes unnoticed because a
        widened grant or a wrong conversation just works."""
        request = read(self.directory / 'launches' / self.launch / 'request.json')
        settings = request['rpc_proxy']['settings']
        for index, change in enumerate(({}, {'native_id': 'wrong'}, {'workspace': '/wrong'}, {'grant': 'wrong'})):
            with self.subTest(change=change):
                spec = {**request['rpc_proxy'], 'socket_path': str(self.work / f'relay-{index}.sock')}
                bound, errors = [], []
                protocol = self.adapter.launch_proxy(settings)
                protocol.closed = Mock()
                proxy = rpc.LaunchProxy(spec, protocol, bound.append, errors.append)
                proxy.start()
                try:
                    with unix_connect(spec['socket_path'], close_timeout=.1) as client:
                        client.send(json.dumps({'id': 1, 'method': 'attach-conversation',
                                                'params': {**settings, **change}}))
                        if change:
                            with self.assertRaises(ConnectionClosed):
                                client.recv(timeout=2)
                            self.assertEqual(bound, [])
                            self.assertIn('effective grant', errors[0])
                        else:
                            self.assertEqual(json.loads(client.recv(timeout=2))['result'], settings)
                            self.assertEqual(bound, [self.session().native_id])
                finally:
                    proxy.close()
                protocol.closed.assert_not_called()

    def test_old_providers_and_saved_requests_keep_legacy_binding(self):
        """Agents launched by an older mv2 keep their binding and startup-input gates after an update and get no
        recovery; a break shows only on upgrade, on agents already running."""
        session = self.session()
        self.assertTrue(native.attachment_ready(self.adapter, session))
        self.assertFalse(native.attachment_ready(self.adapter, replace(session, native_relay=None)))
        self.assertFalse(native.attachment_ready(self.adapter, replace(session, native_id=None)))
        with patch.object(lifecycle, 'observe', return_value={'live': 'alive'}):
            write(self.directory / 'runtime.json', {**self.facts, 'startup_delivery': 'waiting'})
            self.assertFalse(lifecycle.wait_ready(self.root, self.directory, self.launch, self.adapter, .01)['ready'])
            write(self.directory / 'runtime.json', self.facts)
            self.assertTrue(lifecycle.wait_ready(self.root, self.directory, self.launch, self.adapter, .01)['ready'])
        original = self.adapter.command
        def legacy(context):
            command = original(context)
            return replace(command, attachment=None, rpc_proxy=replace(command.rpc_proxy, binds_session=False))
        with patch.object(self.adapter, 'command', side_effect=legacy):
            result = lifecycle.start(self.root, name='old-provider', harness='service-test')
        self.addCleanup(shutil.rmtree, Path('/tmp') / ('mv2-native-' + result['runtime']['launch_id']), True)
        policy = result['runtime']['attachment']
        self.assertEqual((policy['readiness'], policy['work_owner'], policy['recovery']),
                         ('legacy-binding', 'unknown', 'unavailable'))
        self.assertIsNotNone(native.recovery_unavailable(
            SessionHandle.from_records(result, result['runtime'], self.directory)))
        launch = self.directory / 'launches' / self.launch
        request = read(launch / 'request.json')
        request.pop('attachment')
        request['rpc_proxy'].pop('binds_session')
        # A runner started before the move keeps its exact /tmp endpoint.
        request['env'].pop('MV2_RUN_DIR')
        old_socket = '/tmp/mv2-native-' + self.launch + '/rpc.sock'
        request['env']['MV2_CONTROL_SOCKET'] = old_socket
        request['rpc_proxy']['socket_path'] = old_socket
        write(launch / 'request.json', request)
        facts = {k: v for k, v in self.facts.items() if k not in ('attachment', 'native_service', 'native_relay')}
        write(self.directory / 'runtime.json', facts)
        with patch.object(lifecycle, 'observe', return_value={'live': 'alive'}):
            self.assertTrue(lifecycle.wait_ready(self.root, self.directory, self.launch, self.adapter, .01)['ready'])
        self.assertIsNotNone(recovery.eligibility(self.properties, facts))
        write(self.directory / 'runtime.json', {k: v for k, v in self.facts.items()
                                               if k not in ('attachment', 'native_service')})
        process = Mock(pid=123)
        process.poll.return_value = 0
        def waited(timeout=None):
            self.assertEqual(agents.runtime(self.directory)['state'], 'starting')
            factory.call_args.args[2](self.session().native_id)
            facts = agents.runtime(self.directory)
            self.assertEqual(facts['state'], 'running')
            self.assertEqual(facts['attachment']['readiness'], 'legacy-binding')
            self.assertIsNotNone(recovery.eligibility(self.properties, facts))
            agents.update_runtime(self.directory, self.launch, startup_checked=True, startup_delivery='waiting')
            with patch.object(lifecycle, 'observe', return_value={'live': 'alive'}):
                self.assertFalse(lifecycle.wait_ready(self.root, self.directory, self.launch, self.adapter,
                                                      .01)['ready'])
                agents.update_runtime(self.directory, self.launch, startup_delivery='ready')
                self.assertTrue(lifecycle.wait_ready(self.root, self.directory, self.launch, self.adapter,
                                                     .01)['ready'])
            return 0
        process.wait.side_effect = waited
        with patch.object(runner.sys, 'argv', ['runner', str(launch)]), \
             patch.object(rpc, 'LaunchProxy') as factory, \
             patch.object(runner, 'process_started', return_value=None), \
             patch.object(runner.subprocess, 'Popen', return_value=process), \
             patch.object(runner, 'launch_diagnostic', return_value={}), \
             patch.object(runner, 'StartupDelivery'), patch.object(runner, 'StatusWatcher'), \
             patch.object(recovery, 'RecoveryMonitor') as monitor:
            self.assertEqual(runner.main(), 0)
        monitor.assert_not_called()

    def test_command_mouse_enables_session_option_without_changing_readiness_and_fallback_restores(self):
        """CommandSpec.mouse enables session-scoped tmux mouse mode without declaring an AttachmentSpec (preserving
        adapter.attachment_ready), honours AttachmentSpec.mouse for Codex/legacy requests, and toggles or restores
        (-u) on fallback; fragile because setting AttachmentSpec(mouse=True) silently switches readiness to process."""
        # 1. Codex (AttachmentSpec.mouse=True) still sets session mouse on and records mouse=True.
        codex_spec = CommandSpec((sys.executable,), attachment=AttachmentSpec(mouse=True))
        codex_adapter = ConfiguredAdapter('codex', {'spawn': [sys.executable], 'resume': [sys.executable, '{session_id}']})
        self.backend.run.reset_mock()
        with patch.object(lifecycle.harnesses, 'load', return_value=codex_adapter), \
             patch.object(codex_adapter, 'spawn', return_value=codex_spec):
            codex_started = lifecycle.start(self.root, name='codex-mouse', harness='codex')
        self.backend.run.assert_any_call('set-option', '-t', '$1', 'mouse', 'on')
        codex_req = read(self.root / 'state' / 'agents' / codex_started['id'] / 'launches'
                         / codex_started['runtime']['launch_id'] / 'request.json')
        self.assertTrue(codex_req['mouse'])

        # 2. CommandSpec(mouse=True, attachment=None) enables session mouse while holding readiness until
        # adapter.attachment_ready(session) returns True.
        ready_flag = {'ready': False}
        class MouseHookAdapter(ConfiguredAdapter):
            def attachment_ready(self, session):
                return bool(ready_flag['ready'])
        hook_adapter = MouseHookAdapter('hooked', {'spawn': [sys.executable], 'resume': [sys.executable, '{session_id}']})
        hook_spec = CommandSpec(
            (sys.executable,),
            control_endpoint=NativeEndpoint('unix-json', str(self.work / 'hooked.sock')),
            mouse=True,
        )
        self.backend.run.reset_mock()
        with patch.object(lifecycle.harnesses, 'load', return_value=hook_adapter), \
             patch.object(hook_adapter, 'spawn', return_value=hook_spec):
            hook_started = lifecycle.start(self.root, name='hooked-mouse', harness='hooked')
        self.backend.run.assert_any_call('set-option', '-t', '$1', 'mouse', 'on')
        hook_dir = self.root / 'state' / 'agents' / hook_started['id']
        hook_launch = hook_started['runtime']['launch_id']
        hook_req = read(hook_dir / 'launches' / hook_launch / 'request.json')
        self.assertTrue(hook_req['mouse'])
        self.assertIsNone(hook_req['attachment'])
        write(hook_dir / 'runtime.json', {
            **read(hook_dir / 'runtime.json'),
            'state': 'running', 'pid': 999, 'startup_checked': True, 'startup_delivery': 'ready',
        })
        with patch.object(lifecycle, 'observe', return_value={'live': 'alive'}):
            self.assertFalse(lifecycle.wait_ready(self.root, hook_dir, hook_launch, hook_adapter, .01)['ready'])
            ready_flag['ready'] = True
            self.assertTrue(lifecycle.wait_ready(self.root, hook_dir, hook_launch, hook_adapter, .01)['ready'])

        # 3. Late plain fallback in runner toggles mouse on, restores inherited mouse with -u, and honours legacy requests.
        original_request = read(self.directory / 'launches' / self.launch / 'request.json')
        cases = (
            # (req_mouse, attach_mouse, fb_mouse, fb_attach_mouse, expected_tmux_args, expected_saved)
            (True, False, False, False, ('set-option', '-u', '-t', '%1', 'mouse'), False),
            (False, False, True, False, ('set-option', '-t', '%1', 'mouse', 'on'), True),
            (True, False, True, False, None, True),
            (None, True, False, False, ('set-option', '-u', '-t', '%1', 'mouse'), False),  # legacy request without 'mouse'
        )
        for req_mouse, attach_mouse, fb_mouse, fb_attach_mouse, expected_call, expected_saved in cases:
            with self.subTest(req_mouse=req_mouse, attach_mouse=attach_mouse, fb_mouse=fb_mouse):
                write(self.directory / 'runtime.json', self.facts)
                launch = self.directory / 'launches' / self.launch
                req = {**original_request, 'attachment': {**original_request['attachment'], 'mouse': attach_mouse}}
                if req_mouse is None:
                    req.pop('mouse', None)
                else:
                    req['mouse'] = req_mouse
                fb_spec = CommandSpec(
                    ('plain',),
                    attachment=AttachmentSpec(mouse=fb_attach_mouse) if fb_attach_mouse else None,
                    mouse=fb_mouse,
                )
                if req_mouse is None:
                    req['fallback'] = asdict(fb_spec)  # Compatibility with an already released runner request.
                else:
                    fb_spec = replace(fb_spec, environment={'MODE_LOCAL': 'plain', 'PLAIN_ONLY': 'yes'},
                                      unset_env=('REMOVE_ON_PLAIN',))
                    primary = CommandSpec(('bridge',), fallback=fb_spec,
                                          environment={'MODE_LOCAL': 'bridge', 'BRIDGE_ONLY': 'yes'})
                    common = {**req['env'], 'REMOVE_ON_BRIDGE': 'keep'}
                    prepared = lifecycle._request(['bridge'], common, primary, None, None)
                    req.update(env=prepared['env'], fallback=prepared['fallback'])
                write(launch / 'request.json', req)
                proxy = Mock()
                proxy.protocol.bound = False
                proxy.start.side_effect = RuntimeError('relay unavailable')
                process = Mock(pid=321)
                process.poll.return_value = process.wait.return_value = 0
                self.backend.run.reset_mock()
                output = io.StringIO()
                with redirect_stdout(output), patch.object(runner.sys, 'argv', ['runner', str(launch)]), \
                     patch.object(rpc, 'LaunchProxy', return_value=proxy), \
                     patch.object(runner, 'process_started', return_value=None), \
                     patch.object(runner.subprocess, 'Popen', return_value=process), \
                     patch('multiverse.terminal.tmux.owned', return_value=(self.backend, '%1')), \
                     patch.object(runner, 'launch_diagnostic', return_value={}), \
                     patch.object(native, 'flush_startup'):
                    self.assertEqual(runner.main(), 0)
                if expected_call is None:
                    self.backend.run.assert_not_called()
                else:
                    self.backend.run.assert_called_once_with(*expected_call)
                self.assertEqual(read(launch / 'request.json')['mouse'], expected_saved)
                self.assertIn('Starting without the live connection. Native launch relay unavailable: relay unavailable.',
                              output.getvalue().splitlines())
                if req_mouse is not None:
                    selected = read(launch / 'request.json')
                    env = selected['env']
                    self.assertNotIn('BRIDGE_ONLY', env)
                    self.assertEqual(env['MODE_LOCAL'], 'plain')
                    self.assertEqual(env['PLAIN_ONLY'], 'yes')
                    self.assertEqual(env['MV2_AGENT_ID'], common['MV2_AGENT_ID'])
                    self.assertEqual(selected['unset_env'], ['REMOVE_ON_PLAIN'])
                    self.assertIn('relay unavailable', selected['native_mode']['fallback_reason'])
