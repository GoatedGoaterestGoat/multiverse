"""An unmanaged native side conversation never replaces the mv2 primary."""
import asyncio
from copy import deepcopy
import unittest
from unittest.mock import patch
from uuid import uuid4

from multiverse.harnesses.codex.launch import LaunchProtocol, requires_local_environment
from multiverse.harnesses.codex.status import notification as status_notification
from multiverse.harnesses.codex.turn_events import task_digest
from multiverse.harnesses.types import LocalProtocolError, SessionHandle, TurnEnded, TurnJoined, TurnStarted


# Pinned 0.167 request inventory; production instead permits only known reads.
MUTATIONS = (
    'thread/sample', 'thread/sample/cancel', 'thread/archive',
    'thread/delete', 'thread/increment_elicitation', 'thread/decrement_elicitation',
    'thread/name/set', 'thread/prediction/request', 'thread/goal/set',
    'thread/goal/clear', 'thread/queue/add', 'thread/queue/update',
    'thread/queue/delete', 'thread/queue/reorder', 'thread/queue/start',
    'thread/metadata/update', 'thread/attachment/add', 'thread/attachment/remove',
    'thread/section/move', 'thread/settings/update', 'thread/memoryMode/set',
    'thread/unarchive', 'thread/compact/start', 'thread/guardianReview', 'thread/shellCommand',
    'thread/approveGuardianDeniedAction', 'thread/backgroundTerminals/clean', 'thread/backgroundTerminals/terminate',
    'thread/revert', 'thread/readState/update', 'thread/inject_items',
    'turn/start', 'turn/settings/update', 'turn/steer',
    'turn/interrupt', 'thread/realtime/start', 'thread/realtime/appendAudio',
    'thread/realtime/appendText', 'thread/realtime/appendSpeech', 'thread/realtime/stop',
    'thread/futureMutation', 'thread/futureMutation/read', 'other/mutation',
)

class CodexSideTest(unittest.TestCase):
    def setUp(self):
        self.main, self.side = str(uuid4()), str(uuid4())
        self.settings = {'native_id': self.main, 'workspace': '/fixture/workspace',
                         'bootstrap': 'primary bootstrap', 'roots': [],
                         'resume_permissions': {'sandbox': 'danger-full-access', 'approvalPolicy': 'never'}}
        self.protocol = LaunchProtocol(self.settings)
        self.protocol.bound = True
        self.owner = True
        self.view = self.connection('tui', lambda: self.owner)
        self.initialize(self.view)

    def connection(self, name, owner):
        factory = getattr(self.protocol, 'for_connection', None)
        return factory(name, owner) if factory else self.protocol

    def initialize(self, view, version='codex/0.166.0'):
        view.outgoing({'id': 1, 'method': 'initialize', 'params': {}})
        view.incoming({'id': 1, 'result': {'userAgent': version}})

    def fork(self, identifier=10, **changes):
        return {'id': identifier, 'method': 'thread/fork', 'params': {
            'threadId': self.main, 'ephemeral': True, 'excludeTurns': True, **changes}}

    def forked(self, identifier=10, **changes):
        return {'id': identifier, 'result': {'thread': {
            'id': self.side, 'forkedFromId': self.main, 'ephemeral': True,
            'cwd': '/fixture/workspace', 'path': None, **changes}}}

    def open_side(self):
        request = self.fork()
        self.assertEqual(self.view.outgoing(request), request)
        self.assertIsNone(self.view.incoming(self.forked()))

    def primary_state(self):
        return deepcopy({key: getattr(self.protocol, key) for key in (
            'native_id', 'bound', 'pending', 'pending_method', 'launch_refusal',
            'prompt_request', 'prompt_submitted', 'prompt_error', 'grant_ceiling', 'current_grants',
            'grants_native_id')})

    def navigation_bound(self, policy=None, **settings):
        policy = deepcopy(policy or {'approvalPolicy': 'never', 'approvalsReviewer': 'user',
            'sandbox': {'type': 'dangerFullAccess'}, 'activePermissionProfile': None, 'runtimeWorkspaceRoots': []})
        root = LaunchProtocol({**self.protocol.settings, 'navigation_cli': [0, 166, 0],
                              'navigation_home': '/private/codex', **settings})
        owner = [False]
        view = root.for_connection('owner', lambda: owner[0])
        self.initialize(view)
        view.outgoing({'id': 2, 'method': 'thread/resume', 'params': {'threadId': self.main}})
        view.incoming({'id': 2, 'result': {'thread': {'id': self.main, 'cwd': '/fixture/workspace',
            **({'environments': [{'environmentId': 'local', 'cwd': '/fixture/workspace',
                'runtimeWorkspaceRoots': policy['runtimeWorkspaceRoots']}], 'ephemeral': False,
                'parentThreadId': None, 'attachedToThreadId': None, 'forkedFromId': None, 'threadSource': 'user'}
               if requires_local_environment(root.settings['navigation_cli']) else {})}, **policy}})
        owner[0] = True  # Core accepted the exact initial binding before calling after_bind.
        view.after_bind('/fixture/native.sock')
        return root, view

    def test_navigation_environment_evidence_and_attached_identity_never_publish_unproven_grants(self):
        """Legacy grant equality cannot hide new environment roots or promote an attached side into the primary."""
        absent = object()
        full = {'cwd': '/fixture/workspace', 'config': {}, 'model': None, 'modelProvider': None,
                'developerInstructions': None, 'approvalPolicy': None, 'sandbox': None, 'permissions': None}
        policy = {'approvalPolicy': 'never', 'approvalsReviewer': 'user',
                  'sandbox': {'type': 'dangerFullAccess'}, 'activePermissionProfile': None, 'runtimeWorkspaceRoots': []}
        canonical = [{'environmentId': 'local', 'cwd': '/fixture/workspace', 'runtimeWorkspaceRoots': []}]
        cases = [('local exact', canonical), ('missing', absent), ('null', None), ('empty', []), ('object', {}), ('false', False),
                 ('string', ''), ('local roots', [{'environmentId': 'local', 'cwd': '/fixture/workspace',
                    'runtimeWorkspaceRoots': ['/different/root']}]),
                 ('remote', [{'environmentId': 'remote', 'cwd': '/remote', 'runtimeWorkspaceRoots': ['/remote']}])]
        def thread(value):
            return {'id': self.main, 'cwd': '/fixture/workspace', 'ephemeral': False,
                    'parentThreadId': None, 'attachedToThreadId': None, 'forkedFromId': None, 'threadSource': 'user',
                    **({} if value is absent else {'environments': deepcopy(value)})}
        def bound(version, value, *, attached=False):
            root = LaunchProtocol({**self.settings, 'navigation_cli': list(map(int, version.split('.'))),
                                   'navigation_home': '/private/codex'})
            owner = [False]
            view = root.for_connection('environment', lambda: owner[0])
            self.initialize(view, 'codex/' + version)
            view.outgoing({'id': 2, 'method': 'thread/resume', 'params': {'threadId': self.main}})
            view.incoming({'id': 2, 'result': {'thread': {**thread(value),
                **({'attachedToThreadId': self.main} if attached else {})}, **deepcopy(policy)}})
            owner[0] = True
            view.after_bind('/fixture/native.sock')
            return root, view
        for version in ('0.166.0', '0.167.0', '0.167.1', '0.167.2', '0.169.0', '0.170.0', '0.171.0', '0.172.0', '0.173.0', '0.174.0', '0.177.4'):
            with self.subTest(initial_attached=version):
                root, view = bound(version, [], attached=True)
                self.assertTrue(root.bound)
                self.assertIsNone(root.current_grants)
            seed = canonical if version in ('0.169.0', '0.170.0', '0.171.0', '0.172.0', '0.173.0', '0.174.0', '0.177.4') else []
            for name, value in cases:
                expected = name == 'local exact' if version in ('0.169.0', '0.170.0', '0.171.0', '0.172.0', '0.173.0', '0.174.0', '0.177.4') else name in ('empty', 'missing', 'null')
                with self.subTest(initial=(version, name)):
                    root, view = bound(version, value)
                    self.assertTrue(root.bound, 'Unmapped navigation evidence must leave ordinary binding usable')
                    self.assertEqual(root.current_grants, policy if expected else None)
                with self.subTest(notification=(version, name)):
                    root, view = bound(version, seed)
                    before, ceiling = root.current_grants, deepcopy(root.grant_ceiling)
                    projection = {**deepcopy(policy), 'cwd': '/fixture/workspace',
                                  'sandboxPolicy': policy['sandbox']}
                    projection.pop('sandbox')
                    projection.pop('runtimeWorkspaceRoots')
                    if value is not absent:
                        projection['environments'] = deepcopy(value)
                    for target in ('foreign', self.main):
                        view.incoming({'method': 'thread/settings/updated', 'params': {
                            'threadId': target, 'threadSettings': projection}})
                        if target == 'foreign':
                            self.assertIs(root.current_grants, before)
                    self.assertEqual(root.grant_ceiling, ceiling)
                    self.assertEqual(root.current_grants, policy if expected else None)
                    if not expected:
                        # An unchanged later empty snapshot cannot revive authority.
                        view.incoming({'method': 'thread/settings/updated', 'params': {
                            'threadId': self.main, 'threadSettings': {**projection, 'environments': seed}}})
                        self.assertIsNone(root.current_grants)
            for name, value in [*cases, ('attached', [])]:
                with self.subTest(reselection=(version, name)):
                    root, view = bound(version, seed)
                    before, ceiling, epoch = root.current_grants, deepcopy(root.grant_ceiling), root.grants_epoch
                    view.outgoing({'id': 20, 'method': 'thread/resume', 'params': {'threadId': self.main}})
                    selected = thread(value)
                    if name == 'attached':
                        selected['attachedToThreadId'] = self.main
                    view.incoming({'id': 20, 'result': {'thread': selected, **deepcopy(policy)}})
                    expected = name == 'local exact' if version in ('0.169.0', '0.170.0', '0.171.0', '0.172.0', '0.173.0', '0.174.0', '0.177.4') else name in ('empty', 'missing', 'null')
                    self.assertEqual(root.native_id, self.main)
                    self.assertEqual(root.grant_ceiling, ceiling)
                    self.assertEqual(root.current_grants, policy if expected else None)
                    if expected:
                        self.assertIs(root.current_grants, before)
                        self.assertEqual(root.grants_epoch, epoch)
                    else:
                        self.assertGreater(root.grants_epoch, epoch)
                        view.outgoing({'id': 21, 'method': 'thread/resume', 'params': {'threadId': self.main}})
                        view.incoming({'id': 21, 'result': {'thread': thread(seed), **deepcopy(policy)}})
                        self.assertIsNone(root.current_grants, 'Same-primary reselection cannot revive invalid grants')
                with self.subTest(selection=(version, name)):
                    root, view = bound(version, seed)
                    target = str(uuid4())
                    request = {'id': 20, 'method': 'thread/resume', 'params': {**full, 'threadId': target}}
                    view.outgoing(request)
                    event = view.navigation('outgoing', request)
                    view.navigation_done(event, {'token': 'admitted'})
                    selected = {**thread(value), 'id': target, 'ephemeral': False, 'parentThreadId': None,
                                'canAcceptDirectInput': True, 'status': {'type': 'idle'},
                                'path': '/private/codex/sessions/rollout.jsonl'}
                    if name == 'attached':
                        selected['attachedToThreadId'] = self.main
                    reply = {'id': 20, 'result': {'thread': selected, 'cwd': '/fixture/workspace', **deepcopy(policy)}}
                    expected = name == 'local exact' if version in ('0.169.0', '0.170.0', '0.171.0', '0.172.0', '0.173.0', '0.174.0', '0.177.4') else name in ('empty', 'missing', 'null')
                    if expected:
                        view.incoming(reply)
                        self.assertEqual(view.navigation('incoming', reply)['action'], 'commit')
                    else:
                        with self.assertRaises(LocalProtocolError):
                            view.incoming(reply)
                        self.assertEqual(root.native_id, self.main)
                        self.assertEqual(root.grant_ceiling, policy)
                        self.assertIsNotNone(root._selection)

    def test_canonical_local_navigation_keeps_effective_grants_and_pins_only_new_input(self):
        """A resolved built-in local selection needs exact grant roots, not a default or label inference."""
        policy = {'approvalPolicy': 'never', 'approvalsReviewer': 'user', 'sandbox': {'type': 'dangerFullAccess'},
                  'activePermissionProfile': None, 'runtimeWorkspaceRoots': ['/agent/root', '/fixture/workspace']}
        local = [{'environmentId': 'local', 'cwd': '/fixture/workspace',
                  'runtimeWorkspaceRoots': ['/agent/root', '/fixture/workspace']}]
        def selected(identifier, value=None, **changes):
            return {'id': identifier, 'cwd': '/fixture/workspace', 'ephemeral': False,
                    'parentThreadId': None, 'attachedToThreadId': None, 'forkedFromId': None,
                    'threadSource': 'user', 'environments': deepcopy(local if value is None else value), **changes}
        def bound(**changes):
            root = LaunchProtocol({**self.settings, 'navigation_cli': [0, 169, 0], 'navigation_home': '/private/codex',
                                   'resume_checks': {'model_reasoning_effort': 'high'}})
            owner = [False]
            view = root.for_connection('canonical', lambda: owner[0])
            self.initialize(view, 'codex/0.169.0')
            view.outgoing({'id': 2, 'method': 'thread/resume', 'params': {'threadId': self.main}})
            view.incoming({'id': 2, 'result': {'thread': selected(self.main, **changes),
                                              'reasoningEffort': 'high', **deepcopy(policy)}})
            owner[0] = True
            view.after_bind('/fixture/native.sock')
            return root, view
        for field, value in (('parentThreadId', self.side), ('attachedToThreadId', self.main),
                ('forkedFromId', self.side), ('threadSource', 'tui_side_chat'), ('ephemeral', True)):
            with self.subTest(root_provenance=field):
                root, view = bound(**{field: value})
                self.assertTrue(root.bound)
                self.assertIsNone(root.current_grants)
        root, view = bound()
        self.assertEqual(root.current_grants, policy)
        full = {'cwd': '/fixture/workspace', 'config': {}, 'model': None, 'modelProvider': None,
                'developerInstructions': None, 'approvalPolicy': None, 'sandbox': None, 'permissions': None}
        for reason in ('new', 'clear', 'resume'):
            with self.subTest(reason=reason):
                root, view = bound()
                target = str(uuid4())
                params = {**full, **({'threadId': target} if reason == 'resume' else {
                    'threadSource': 'user', 'ephemeral': False, 'historyMode': 'paginated',
                    'sessionStartSource': 'clear' if reason == 'clear' else None})}
                request = {'id': 20, 'method': 'thread/resume' if reason == 'resume' else 'thread/start', 'params': params}
                forwarded = view.outgoing(request)
                if reason == 'resume':
                    self.assertNotIn('environments', forwarded['params'])
                else:
                    self.assertEqual(forwarded['params'].get('environments'), [{**local[0],
                        'runtimeWorkspaceRoots': policy['runtimeWorkspaceRoots']}])
                    self.assertEqual(forwarded['params']['runtimeWorkspaceRoots'], policy['runtimeWorkspaceRoots'])
                event = view.navigation('outgoing', forwarded)
                view.navigation_done(event, {'token': 'admitted'})
                response = {'id': 20, 'result': {'thread': selected(target, path='/private/codex/sessions/rollout.jsonl',
                    status={'type': 'idle'}, canAcceptDirectInput=True), 'cwd': '/fixture/workspace',
                    'reasoningEffort': 'medium', **deepcopy(policy)}}
                view.incoming(response)
                self.assertEqual(view.navigation('incoming', response)['action'], 'commit')
                self.assertEqual(root.settings['resume_checks'], {'model_reasoning_effort': 'high'})
        root, view = bound()
        view.outgoing({'id': 20, 'method': 'thread/resume', 'params': {'threadId': self.main,
            'environments': deepcopy(local)}})
        self.assertEqual(root.current_grants, policy, 'A matching explicit local selection preserves known grants')
        view.incoming({'id': 20, 'result': {'thread': selected(self.main), **deepcopy(policy)}})
        self.assertEqual(root.current_grants, policy)
        # An observation after the native reply but before core commit cannot revive a stale grant snapshot.
        target = str(uuid4())
        request = {'id': 21, 'method': 'thread/start', 'params': {**full, 'threadSource': 'user',
            'ephemeral': False, 'historyMode': 'paginated'}}
        forwarded = view.outgoing(request)
        view.navigation_done(view.navigation('outgoing', forwarded), {'token': 'admitted'})
        response = {'id': 21, 'result': {'thread': selected(target, path='/private/codex/sessions/rollout.jsonl',
            status={'type': 'idle'}, canAcceptDirectInput=True), 'cwd': '/fixture/workspace', **deepcopy(policy)}}
        view.incoming(response)
        commit = view.navigation('incoming', response)
        view.incoming({'method': 'thread/settings/updated', 'params': {'threadId': self.main,
            'threadSettings': {**deepcopy(policy), 'cwd': '/fixture/workspace',
                'sandboxPolicy': policy['sandbox'], 'environments': []}}})
        self.assertIsNone(root.current_grants)
        view.navigation_done(commit, {'native_id': target})
        self.assertIsNone(root.current_grants)
        self.assertEqual(root.grant_ceiling, policy)
        for name, value in [('disabled', []), ('remote', [{**local[0], 'environmentId': 'remote'}]),
                ('multiple', local * 2), ('narrow roots', [{**local[0], 'runtimeWorkspaceRoots': []}]),
                ('other cwd', [{**local[0], 'cwd': '/other'}]), ('extra', [{**local[0], 'extra': True}])]:
            with self.subTest(notification=name):
                root, view = bound()
                before = deepcopy(root.grant_ceiling)
                settings = {**deepcopy(policy), 'cwd': '/fixture/workspace', 'sandboxPolicy': policy['sandbox'],
                            'environments': value}
                settings.pop('sandbox')
                view.incoming({'method': 'thread/settings/updated', 'params': {'threadId': self.main,
                    'threadSettings': settings}})
                self.assertIsNone(root.current_grants)
                settings['environments'] = deepcopy(local)
                view.incoming({'method': 'thread/settings/updated', 'params': {'threadId': self.main,
                    'threadSettings': settings}})
                self.assertIsNone(root.current_grants)
                self.assertEqual(root.grant_ceiling, before)
        for supplied in ([], [{**local[0], 'runtimeWorkspaceRoots': ['/conflict']}], local * 2):
            with self.subTest(new_override=supplied):
                root, view = bound()
                with self.assertRaises(LocalProtocolError):
                    view.outgoing({'id': 20, 'method': 'thread/start', 'params': {**full,
                        'threadSource': 'user', 'ephemeral': False, 'historyMode': 'paginated', 'environments': supplied}})

    def test_primary_environment_override_invalidates_navigation_before_native_notification(self):
        """An outgoing request can reselect the environment before its settings notification arrives."""
        cwd = '/fixture/workspace'
        local = [{'environmentId': 'local', 'cwd': cwd, 'runtimeWorkspaceRoots': []}]
        for method in ('thread/settings/update', 'turn/start'):
            cases = [
                ('omitted selectors', self.main, {}, True),
                ('null cwd', self.main, {'cwd': None}, True),
                ('foreign thread', self.side, {'cwd': '/another/workspace'}, True),
                ('explicit same local', self.main, {'cwd': cwd, 'environments': local}, True),
                ('same cwd with defaults', self.main, {'cwd': cwd}, False),
                ('same cwd with null environments', self.main, {'cwd': cwd, 'environments': None}, False),
                ('new cwd', self.main, {'cwd': '/another/workspace'}, False),
                ('new cwd with explicit local', self.main, {'cwd': '/another/workspace', 'environments': local}, False),
                ('relative cwd', self.main, {'cwd': 'relative'}, False),
                ('empty cwd', self.main, {'cwd': ''}, False),
                ('invalid cwd', self.main, {'cwd': []}, False),
            ]
            if method == 'turn/start':
                cases.extend((
                    ('null roots', self.main, {'runtimeWorkspaceRoots': None}, True),
                    ('same roots with defaults', self.main, {'runtimeWorkspaceRoots': []}, False),
                    ('same roots with explicit local', self.main,
                     {'runtimeWorkspaceRoots': [], 'environments': local}, True),
                    ('other roots with explicit local', self.main,
                     {'runtimeWorkspaceRoots': ['/another/workspace'], 'environments': local}, False),
                ))
            for name, target, selectors, preserves in cases:
                with self.subTest(method=method, case=name):
                    root, view = self.navigation_bound(navigation_cli=[0, 171, 0])
                    self.initialize(view, 'codex/0.171.0')
                    policy, epoch = deepcopy(root.grant_ceiling), root.grants_epoch
                    self.assertIsNotNone(root.current_grants)
                    request = {'id': 20, 'method': method, 'params': {'threadId': target, **selectors}}
                    self.assertEqual(view.outgoing(request), request)
                    self.assertEqual(root.current_grants, policy if preserves else None)
                    self.assertEqual(root.grant_ceiling, policy)
                    self.assertEqual(root.grants_epoch, epoch if preserves else epoch + 1)
                    self.assertEqual(root.native_id, self.main)
                    if not preserves:
                        view.incoming({'id': 20, 'result': {}})
                        with self.assertRaisesRegex(LocalProtocolError, 'permissions changed'):
                            view.outgoing({'id': 21, 'method': 'thread/start', 'params': {
                                'cwd': cwd, 'threadSource': 'user', 'ephemeral': False,
                                'historyMode': 'paginated'}})
                        self.assertIsNone(getattr(root, '_selection', None))

    def test_owner_turn_start_pins_the_verified_local_environment(self):
        """Stock terminal input should keep navigation usable without trusting daemon defaults."""
        cwd = '/fixture/workspace'
        roots = ['/agent/root', cwd]
        for name, owner, cli, daemon, changes, outcome in (
                ('0.177.4 inherits the bound selection', True, [0, 177, 4], '0.177.4',
                 {'cwd': None, 'runtimeWorkspaceRoots': None, 'environments': None}, 'preserved'),
                ('0.177.4 explicit cwd with null roots', True, [0, 177, 4], '0.177.4',
                 {'runtimeWorkspaceRoots': None, 'environments': None}, 'invalidated'),
                ('matching', True, [0, 171, 0], '0.171.0', {}, 'pinned'),
                ('matching latest', True, [0, 174, 0], '0.174.0', {}, 'pinned'),
                ('latest terminal null roots', True, [0, 174, 0], '0.174.0',
                 {'runtimeWorkspaceRoots': None, 'environments': None}, 'pinned'),
                ('0.173 terminal null roots', True, [0, 173, 0], '0.173.0',
                 {'runtimeWorkspaceRoots': None, 'environments': None}, 'pinned'),
                ('0.172 terminal null roots', True, [0, 172, 0], '0.172.0',
                 {'runtimeWorkspaceRoots': None, 'environments': None}, 'pinned'),
                ('latest roots omitted', True, [0, 174, 0], '0.174.0', None, 'invalidated'),
                ('latest null roots nonowner', False, [0, 174, 0], '0.174.0',
                 {'runtimeWorkspaceRoots': None}, 'invalidated'),
                ('latest null roots mixed', True, [0, 173, 0], '0.174.0',
                 {'runtimeWorkspaceRoots': None}, 'invalidated'),
                ('0.172 null roots nonowner', False, [0, 172, 0], '0.172.0',
                 {'runtimeWorkspaceRoots': None}, 'invalidated'),
                ('latest null roots wrong cwd', True, [0, 172, 0], '0.172.0',
                 {'runtimeWorkspaceRoots': None, 'cwd': '/another/workspace'}, 'invalidated'),
                ('latest null roots changed approval', True, [0, 172, 0], '0.172.0',
                 {'runtimeWorkspaceRoots': None, 'approvalPolicy': 'on-request'}, 'invalidated'),
                ('0.172 null roots mixed', True, [0, 171, 0], '0.172.0',
                 {'runtimeWorkspaceRoots': None}, 'invalidated'),
                ('retained null roots', True, [0, 171, 0], '0.171.0',
                 {'runtimeWorkspaceRoots': None}, 'invalidated'),
                ('null environments', True, [0, 171, 0], '0.171.0', {'environments': None}, 'pinned'),
                ('retained release', True, [0, 170, 0], '0.170.0', {}, 'pinned'),
                ('permission override', True, [0, 171, 0], '0.171.0',
                 {'approvalPolicy': 'on-request'}, 'invalidated'),
                ('changed roots', True, [0, 171, 0], '0.171.0',
                 {'runtimeWorkspaceRoots': ['/other']}, 'invalidated'),
                ('nonowner', False, [0, 171, 0], '0.171.0', {}, 'invalidated'),
                ('mixed', True, [0, 170, 0], '0.171.0', {}, 'invalidated'),
                ('unchecked CLI', True, [0, 166, 0], '0.171.0', {}, 'invalidated')):
            with self.subTest(name=name):
                root, view = self.navigation_bound(navigation_cli=cli, policy={
                    'approvalPolicy': 'never', 'approvalsReviewer': 'user',
                    'sandbox': {'type': 'dangerFullAccess'}, 'activePermissionProfile': None,
                    'runtimeWorkspaceRoots': roots})
                self.initialize(view, 'codex/' + daemon)
                view.owns_primary = lambda: owner
                grants, epoch = deepcopy(root.current_grants), root.grants_epoch
                self.assertIsNotNone(grants)
                request = {'id': 20, 'method': 'turn/start', 'params': {
                    'threadId': self.main, 'cwd': cwd,
                    'clientUserMessageId': 'message', 'input': [{'type': 'text', 'text': 'input'}]}}
                if changes is not None:
                    request['params'].update({'runtimeWorkspaceRoots': roots, **changes})
                original = deepcopy(request)
                forwarded = view.outgoing(request)
                self.assertEqual(request, original)
                if outcome == 'pinned':
                    self.assertEqual(forwarded, {**request, 'params': {**request['params'],
                        'environments': [{'environmentId': 'local', 'cwd': cwd, 'runtimeWorkspaceRoots': roots}]}})
                else:
                    self.assertEqual(forwarded, request)
                if outcome == 'invalidated':
                    self.assertIsNone(root.current_grants)
                else:
                    self.assertEqual(root.current_grants, grants)
                    self.assertEqual(root.grants_epoch, epoch)
                self.assertEqual(root.grant_ceiling, grants)
                self.assertEqual(root.native_id, self.main)

    def test_future_release_does_not_pin_null_roots(self):
        """An unknown release requires local environment proof without inheriting the old null-roots wire exception."""
        version = (0, 999, 0)
        self.assertTrue(requires_local_environment(version))
        for check_local in (False, True):
            with self.subTest(check_local=check_local):
                root, view = self.navigation_bound(navigation_cli=list(version))
                self.initialize(view, 'codex/0.999.0')
                grants = root.current_grants
                self.assertIsNotNone(grants)
                frame = {'id': 20, 'method': 'turn/start', 'params': {
                    'threadId': self.main, 'cwd': '/fixture/workspace',
                    'runtimeWorkspaceRoots': None, 'environments': None}}
                # Test the null-roots exception separately from the environment gate.
                with patch('multiverse.harnesses.codex.side.requires_local_environment',
                           return_value=check_local):
                    self.assertEqual(view.outgoing(frame), frame)
                self.assertEqual(root.current_grants, None if check_local else grants)
                self.assertEqual(root.grant_ceiling, grants)

    def test_side_thread_lifecycle_leaves_the_primary_untouched(self):
        """A /btw side thread's whole lifecycle, down to closing one saturated with requests, leaves the primary
        binding, refusal, usage and status untouched and allows the next /btw; a break goes unnoticed because messages,
        status or context quietly come from the side thread, launch identity leaks into its tools, or a full side cannot close."""
        before = self.primary_state()
        error = {'error': {'code': -32603, 'message': 'Native side error'}}
        self.view.outgoing(self.fork())
        self.assertIsNone(self.view.incoming({'id': 10, **error}), 'A native fork error is local and allows a retry')
        with self.subTest('fork tools keep the same identity and exclusions as the primary'):
            self.protocol.settings['agent_environment'] = {'MV2_IDENTITY_MODE': 'codex-agent-v1',
                'MV2_AGENT_ID': 'primary', 'MV2_UNIVERSE': '/fixture/universe', 'MV2_AGENT_DIR': '/fixture/agent'}
            request = self.fork(config={'shell_environment_policy': {
                'set': {'MV2_LAUNCH_ID': 'old', 'MV2_CONTROL_SOCKET': '/old', 'MV2_AGENT_ID': 'wrong',
                        'CLAUDE_CONFIG_DIR': '/daemon/claude-home',
                        'PI_CODING_AGENT_DIR': '/daemon/pi-home', 'USER_SETTING': 'keep'}, 'exclude': ['AWS_*']}})
            original = deepcopy(request)
            forwarded = self.view.outgoing(request)
            policy = forwarded['params']['config']['shell_environment_policy']
            self.assertEqual(policy['set'], {**self.protocol.settings['agent_environment'], 'USER_SETTING': 'keep'})
            self.assertEqual(set(policy['exclude']),
                {'AWS_*', 'MV2_*', 'CODEX_HOME', 'CODEX_SQLITE_HOME', 'CLAUDE_CONFIG_DIR', 'PI_CODING_AGENT_DIR'})
            self.assertEqual(request, original, 'The caller frame is not mutated')
            self.view.incoming(self.forked())
        for identifier, method in enumerate(('thread/inject_items', 'turn/start', 'turn/interrupt'), 20):
            request = {'id': identifier, 'method': method, 'params': {'threadId': self.side}}
            self.assertEqual(self.view.outgoing(request), request)
            self.assertIsNone(self.view.incoming({'id': identifier, 'result': {}}))
        session = SessionHandle('agent', 'codex', '/fixture/workspace', native_id=self.main)
        for status in ('idle', 'active'):
            frame = {'method': 'thread/status/changed', 'params': {'threadId': self.side, 'status': {'type': status}}}
            self.assertIsNone(self.view.incoming(frame))
            self.assertIsNone(status_notification(session, frame))
        def usage(native):
            return {'method': 'thread/tokenUsage/updated', 'params': {
                'threadId': native, 'tokenUsage': {'last': {'totalTokens': 12345}, 'modelContextWindow': 100000}}}
        self.assertIsNone(self.view.incoming(usage(self.side)))
        self.assertIsNone(self.view.usage(usage(self.side)))
        self.view.incoming(usage(self.main))
        observed = self.view.usage(usage(self.main))
        self.assertEqual(observed['native_session_id'], self.main)
        self.assertEqual(observed['context']['tokens'], 12345)
        self.assertEqual(self.primary_state(), before)
        # Returning to the primary is a UI selection, not a new launch: no bootstrap or grants are reapplied.
        request = {'id': 30, 'method': 'thread/resume', 'params': {
            'threadId': self.main, 'approvalPolicy': None, 'sandbox': None, 'excludeTurns': True}}
        self.assertEqual(self.view.outgoing(request), request)
        self.assertIsNone(self.view.incoming({'id': 30, 'result': {'thread': {
            'id': self.main, 'cwd': '/fixture/workspace'}}}))
        self.assertEqual(self.primary_state(), before)
        with self.assertRaises(LocalProtocolError):
            self.view.outgoing({'id': 31, 'method': 'thread/resume', 'params': {'threadId': self.side}})
        request = {'id': 40, 'method': 'thread/unsubscribe', 'params': {'threadId': self.side}}
        self.view.outgoing(request)
        self.assertIsNone(self.view.incoming({'id': 40, **error}))
        with self.assertRaises(LocalProtocolError, msg='An unconfirmed close keeps the side open'):
            self.view.outgoing(self.fork(41))
        # A saturated side still has bounded room for the native interrupt, its retry and the close.
        for identifier in range(100, 164):
            self.view.outgoing({'id': identifier, 'method': 'thread/read', 'params': {'threadId': self.side}})
        for identifier, method in ((200, 'turn/interrupt'), (201, 'turn/interrupt'), (202, 'thread/unsubscribe')):
            self.view.outgoing({'id': identifier, 'method': method, 'params': {'threadId': self.side}})
        with self.assertRaises(LocalProtocolError):
            self.view.outgoing({'id': 203, 'method': 'turn/interrupt', 'params': {'threadId': self.side}})
        self.assertEqual(len(self.view.side_requests), 67)
        self.assertIsNone(self.view.incoming({'id': 202, 'result': {'status': 'unsubscribed'}}))
        self.assertIsNone(self.view.side_id)
        self.assertEqual(self.view.side_requests, {})
        self.assertEqual(self.primary_state(), before)
        reopened = self.view.outgoing(self.fork(43))
        self.assertEqual({key: value for key, value in reopened['params'].items() if key != 'config'},
                         self.fork(43)['params'], 'A closed side must not prevent the next /btw')
        self.assertIsNone(self.view.incoming(self.forked(43)))
        self.protocol.launch_refusal = {'message': 'primary refusal'}
        idle = {'type': 'idle'}
        for frame in ({'method': 'thread/status/changed', 'params': {'threadId': self.side, 'status': idle}},
                      {'method': 'thread/tokenUsage/updated', 'params': {'threadId': self.side}},
                      {'method': 'item/tool/call', 'id': 'tool', 'params': {'threadId': self.side}}):
            self.assertIsNone(self.view.incoming(frame))
            self.assertIsNone(self.view.launch_refusal)
            self.assertIsNone(self.view.usage(frame))

    def test_navigation_commits_only_an_admitted_correlated_primary(self):
        """Primary switches require exact request/response evidence and core commit, or messages and callbacks silently follow the wrong thread."""
        self.protocol.settings.update(navigation_cli=[0, 166, 0], navigation_home='/private/codex')
        full = {'cwd': '/fixture/workspace', 'config': {}, 'model': None, 'modelProvider': None,
                'developerInstructions': None, 'approvalPolicy': None, 'sandbox': None, 'permissions': None}
        for reason in ('new', 'clear', 'resume'):
            with self.subTest(reason=reason):
                root, view = self.navigation_bound()
                target = str(uuid4())
                params = {**full, **({'threadId': target} if reason == 'resume' else
                    {'threadSource': 'user', 'ephemeral': False, 'historyMode': 'paginated',
                     'sessionStartSource': 'clear' if reason == 'clear' else None})}
                request = {'id': 20, 'method': 'thread/resume' if reason == 'resume' else 'thread/start', 'params': params}
                transformed = view.outgoing(request)
                event = view.navigation('outgoing', transformed)
                self.assertEqual((event['action'], event['previous'], event['reason']), ('begin', self.main, reason))
                self.assertEqual(event['target'], target if reason == 'resume' else None)
                self.assertEqual(root.native_id, self.main)
                self.assertEqual(transformed['params']['sandbox'], 'danger-full-access')
                self.assertEqual(transformed['params']['approvalPolicy'], 'never')
                view.navigation_done(event, {'token': 'admitted'})
                for method in (*MUTATIONS, 'thread/fork', 'thread/resume'):
                    with self.subTest(phase='pending', method=method):
                        with self.assertRaises(LocalProtocolError):
                            params = {'threadId': self.main}
                            if method == 'thread/fork':
                                params.update(ephemeral=True, excludeTurns=True)
                            view.outgoing({'id': 21, 'method': method, 'params': params})
                for method in ('thread/read', 'thread/turns/list', 'thread/queue/list', 'thread/goal/get',
                               'thread/items/list', 'thread/items/read', 'thread/unsubscribe'):
                    frame = {'id': 22, 'method': method, 'params': {'threadId': self.main}}
                    self.assertEqual(view.outgoing(frame), frame, 'Pending selection preserves reads and subscription cleanup')
                reply = {'id': 20, 'result': {'thread': {'id': target, 'cwd': '/fixture/workspace',
                    'ephemeral': False, 'parentThreadId': None, 'canAcceptDirectInput': True, 'status': {'type': 'idle'},
                    'path': '/private/codex/sessions/rollout.jsonl'}, 'cwd': '/fixture/workspace',
                    'sandbox': {'type': 'dangerFullAccess'}, 'approvalPolicy': 'never',
                    'approvalsReviewer': 'user', 'activePermissionProfile': None, 'runtimeWorkspaceRoots': []}}
                self.assertIsNone(view.incoming(reply), 'A switch never invokes initial binding')
                event = view.navigation('incoming', reply)
                self.assertEqual((event['action'], event['token'], event['target']), ('commit', 'admitted', target))
                self.assertEqual(root.native_id, self.main, 'No root publication before core commits')
                view.navigation_done(event, {'native_id': target})
                self.assertEqual(root.native_id, target)
                self.assertTrue(root.prompt_submitted, 'The initial spawn prompt cannot replay')
                self.assertIsNone(view.incoming(reply), 'A duplicate success cannot cause a second transition')
                self.assertIsNone(view.navigation('incoming', reply))
                for method in MUTATIONS:
                    with self.subTest(phase='committed', method=method):
                        for other in (self.main, str(uuid4()), None):
                            with self.assertRaises(LocalProtocolError):
                                view.outgoing({'id': 23, 'method': method, 'params': {'threadId': other}})
                for method in ('thread/read', 'thread/turns/list', 'thread/queue/list', 'thread/goal/get',
                               'thread/items/list', 'thread/items/read', 'thread/unsubscribe'):
                    frame = {'id': 23, 'method': method, 'params': {'threadId': self.main}}
                    self.assertEqual(view.outgoing(frame), frame, 'Historical reads and native detach stay available')
                for params in ({'conversationId': self.main}, {'threadId': target, 'conversationId': self.main}):
                    with self.assertRaises(LocalProtocolError):
                        view.outgoing({'id': 23, 'method': 'other/mutation', 'params': params})
                self.assertEqual(view.outgoing({'id': 23, 'method': 'thread/read', 'params': {'threadId': self.main}})['id'], 23)
                self.assertEqual(view.outgoing({'id': 24, 'method': 'turn/start', 'params': {'threadId': target}})['id'], 24)
                self.assertIsNone(view.primary.prompt_request, 'Navigation cannot arm startup prompt tracking again')
                for method in MUTATIONS:
                    frame = {'id': 25, 'method': method, 'params': {'threadId': target}}
                    self.assertEqual(view.outgoing(frame), frame, 'Current-primary mutations keep their native handling')
                view.outgoing({'id': 30, 'method': 'thread/fork', 'params': {
                    'threadId': target, 'ephemeral': True, 'excludeTurns': True}})
                view.incoming({'id': 30, 'result': {'thread': {'id': self.side, 'forkedFromId': target,
                    'ephemeral': True, 'cwd': '/fixture/workspace', 'path': None}}})
                self.assertEqual(view.outgoing({'id': 31, 'method': 'turn/start',
                    'params': {'threadId': self.side}})['id'], 31, 'A validated /btw side retains its own input route')

        # Refusals are local; they cannot poison the launch or publish another primary.
        for label, changes in (
                ('background minimal', {'method': 'thread/resume', 'params': {'threadId': str(uuid4())}}),
                ('incomplete full resume', {'method': 'thread/resume', 'params': {'threadId': str(uuid4())}}),
                ('0.180.0 remote resume', {'method': 'thread/resume', 'params': {'threadId': str(uuid4()),
                    'cwd': None, 'runtimeWorkspaceRoots': None, 'approvalsReviewer': None, 'config': None}}),
                ('0.180.0 auto_review', {}),
                ('dynamic namespace', {'id': 'tui-dynamic-2'}),
                ('ephemeral', {'params': {'ephemeral': True}}),
                ('feature source', {'params': {'threadSource': 'recap'}}),
                ('startup source', {'params': {'sessionStartSource': 'startup'}}),
                ('other workspace', {'params': {'cwd': '/another/worktree'}}),
                ('history override', {'params': {'history': []}}),
                ('named permissions', {'params': {'permissions': 'custom'}}),
                ('unknown history', {'params': {'historyMode': 'legacy'}}),
                ('bool request', {'id': True}), ('reused request', {'id': 1})):
            with self.subTest(refusal=label):
                if label.startswith('0.180.0'):
                    policy = ({'approvalsReviewer': 'auto_review', 'approvalPolicy': 'on-request',
                        'sandbox': {'type': 'dangerFullAccess'}, 'activePermissionProfile': None,
                        'runtimeWorkspaceRoots': []} if label.endswith('auto_review') else None)
                    root, view = self.navigation_bound(policy, navigation_cli=[0, 180, 0],
                        **({'resume_permissions': {}} if policy is not None else {}))
                    self.initialize(view, 'codex/0.180.0')
                    self.assertEqual(root.current_grants is None, policy is not None)
                else:
                    root, view = self.navigation_bound()
                request = {'id': 20, 'method': 'thread/start', 'params': {**full, 'threadSource': 'user',
                    'ephemeral': False, 'historyMode': 'paginated'}}
                request.update({key: value for key, value in changes.items() if key != 'params'})
                if label == 'background minimal':
                    request['params'] = changes['params']
                else:
                    request['params'].update(changes.get('params', {}))
                if label == 'incomplete full resume':
                    del request['params']['config']
                with self.assertRaises(LocalProtocolError) as refused:
                    view.outgoing(request)
                if label == '0.180.0 remote resume':
                    self.assertIn('must keep this agent workspace', str(refused.exception))
                if label == '0.180.0 auto_review':
                    self.assertIn(root.grants_error, str(refused.exception))
                self.assertEqual(root.native_id, self.main)
                self.assertIsNone(root.launch_refusal)

        for failure in ('admission', 'native-error', 'commit', 'malformed-success'):
            with self.subTest(failure=failure):
                root, view = self.navigation_bound()
                request = {'id': 20, 'method': 'thread/start', 'params': {**full, 'threadSource': 'user',
                    'ephemeral': False, 'historyMode': 'paginated'}}
                forwarded = view.outgoing(request)
                event = view.navigation('outgoing', forwarded)
                if failure == 'admission':
                    view.navigation_failed(event, 'queue is not empty')
                else:
                    view.navigation_done(event, {'token': 'token'})
                    target = str(uuid4())
                    reply = ({'id': 20, 'error': {'code': -32000, 'message': 'native refusal'}}
                             if failure == 'native-error' else {'id': 20, 'result': {'thread': {
                                'id': target, 'cwd': '/fixture/workspace', 'ephemeral': False,
                                'status': {'type': 'idle'}, 'canAcceptDirectInput': True,
                                'path': '/private/codex/sessions/rollout.jsonl'}, 'cwd': '/fixture/workspace',
                                'sandbox': {'type': 'dangerFullAccess'}, 'approvalPolicy': 'never',
                    'approvalsReviewer': 'user', 'activePermissionProfile': None, 'runtimeWorkspaceRoots': []}})
                    if failure == 'malformed-success':
                        reply['result']['thread']['ephemeral'] = True
                        with self.assertRaises(LocalProtocolError):
                            view.incoming(reply)
                    else:
                        self.assertIsNone(view.incoming(reply))
                        event = view.navigation('incoming', reply)
                        if failure == 'native-error':
                            self.assertEqual(event['action'], 'abort')
                            view.navigation_done(event, None)
                        else:
                            view.navigation_failed(event, 'claim conflict')
                self.assertEqual(root.native_id, self.main)
                self.assertIsNone(root.launch_refusal)
                self.assertEqual(root.grants_native_id, self.main)
                self.assertEqual(root.current_grants, root.grant_ceiling)
                input = {'id': 21, 'method': 'turn/start', 'params': {'threadId': self.main}}
                if failure in ('admission', 'native-error'):
                    self.assertEqual(view.outgoing(input), input)
                else:
                    with self.assertRaises(LocalProtocolError):
                        view.outgoing(input)

        for version, reason in (('0.180.0', 'new'), ('0.180.0', 'clear'), ('0.999.0', 'new')):
            with self.subTest(navigation_version=version, reason=reason):
                root, view = self.navigation_bound(navigation_cli=list(map(int, version.split('.'))))
                self.initialize(view, 'codex/' + version)
                request = {'id': 20, 'method': 'thread/start', 'params': {**full,
                    'threadSource': 'user', 'ephemeral': False, 'historyMode': 'paginated',
                    'sessionStartSource': 'clear' if reason == 'clear' else None}}
                forwarded = view.outgoing(request)
                self.assertEqual(view.navigation('outgoing', forwarded)['reason'], reason)
                self.assertEqual(forwarded['params']['approvalsReviewer'], 'user')
                self.assertEqual(root.native_id, self.main)

        for owner, cli, daemon, side in ((False, [0, 166, 0], '0.166.0', False),
                (True, [0, 164, 0], '0.166.0', False), (True, [0, 166, 0], '0.164.0', False),
                (True, [0, 166, 0], '0.167.0', False), (True, [0, 167, 0], '0.166.0', False),
                (True, [0, 167, 0], '0.167.1', False), (True, [0, 167, 1], '0.167.0', False),
                (True, [0, 167, 1], '0.167.2', False), (True, [0, 167, 2], '0.167.1', False),
                (True, [0, 169, 0], '0.167.2', False), (True, [0, 167, 2], '0.169.0', False),
                (True, [0, 170, 0], '0.169.0', False), (True, [0, 169, 0], '0.170.0', False),
                (True, [0, 172, 0], '0.171.0', False), (True, [0, 171, 0], '0.172.0', False),
                (True, [0, 174, 0], '0.173.0', False), (True, [0, 173, 0], '0.174.0', False),
                (True, [0, 173, 0], '0.172.0', False), (True, [0, 172, 0], '0.173.0', False),
                (True, [0, 171, 0], '0.170.0', False), (True, [0, 170, 0], '0.171.0', False),
                (True, [0, 166, 0], '0.166.0', True)):
            with self.subTest(owner=owner, cli=cli, daemon=daemon, side=side):
                root, view = self.navigation_bound(navigation_cli=cli)
                view.owns_primary = lambda: owner
                self.initialize(view, 'codex/' + daemon)
                if side:
                    view.outgoing(self.fork(2))
                    view.incoming(self.forked(2))
                with self.assertRaises(LocalProtocolError):
                    view.outgoing({'id': 20, 'method': 'thread/start', 'params': {**full,
                        'threadSource': 'user', 'ephemeral': False, 'historyMode': 'paginated'}})
                self.assertEqual(root.native_id, self.main)

        for bad in ('thread', 'nested cwd', 'runtime cwd', 'storage', 'parent', 'status', 'input authority', 'grants'):
            with self.subTest(native_success=bad):
                root, view = self.navigation_bound()
                target = str(uuid4())
                request = {'id': 20, 'method': 'thread/resume', 'params': {**full, 'threadId': target}}
                view.outgoing(request)
                event = view.navigation('outgoing', request)
                view.navigation_done(event, {'token': 'token'})
                reply = {'id': 20, 'result': {'thread': {'id': target, 'cwd': '/fixture/workspace',
                    'ephemeral': False, 'parentThreadId': None, 'status': {'type': 'idle'},
                    'canAcceptDirectInput': True, 'path': '/private/codex/sessions/rollout.jsonl'},
                    'cwd': '/fixture/workspace', 'sandbox': {'type': 'dangerFullAccess'}, 'approvalPolicy': 'never',
                    'approvalsReviewer': 'user', 'activePermissionProfile': None, 'runtimeWorkspaceRoots': []}}
                thread = reply['result']['thread']
                if bad == 'thread': thread['id'] = str(uuid4())
                elif bad == 'nested cwd': thread['cwd'] = '/other'
                elif bad == 'runtime cwd': reply['result']['cwd'] = '/other'
                elif bad == 'storage': thread['path'] = '/another/home/sessions/rollout.jsonl'
                elif bad == 'parent': thread['parentThreadId'] = str(uuid4())
                elif bad == 'status': thread['status'] = {'type': 'active'}
                elif bad == 'input authority': thread['canAcceptDirectInput'] = False
                else: reply['result']['sandbox'] = {'type': 'readOnly'}
                with self.assertRaises(LocalProtocolError):
                    view.incoming(reply)
                self.assertEqual(root.native_id, self.main)
                self.assertIsNone(root.launch_refusal)
                with self.assertRaises(LocalProtocolError):
                    view.outgoing({'id': 21, 'method': 'turn/start', 'params': {'threadId': self.main}})

        # Ordinary reattach keeps native grants even though its static --add-dir roots are empty.
        policy = {'approvalPolicy': 'never', 'approvalsReviewer': 'user', 'activePermissionProfile': None,
                  'runtimeWorkspaceRoots': [], 'sandbox': {'type': 'workspaceWrite',
                  'writableRoots': ['/outside/agent'], 'networkAccess': False,
                  'excludeTmpdirEnvVar': True, 'excludeSlashTmp': True}}
        for reason in ('new', 'clear'):
            for wider in (False, True):
                with self.subTest(retained_grants=reason, wider_client=wider):
                    root, view = self.navigation_bound(policy, roots=[],
                        resume_permissions={'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
                    if wider:
                        root.settings.update(workspace_policy={'writable_roots': ['/default-wider']},
                            plugin_config={'sandbox_workspace_write': {'writable_roots': ['/plugin-wider']},
                                           'check_for_update_on_startup': False})
                    target = str(uuid4())
                    request = {'id': 20, 'method': 'thread/start', 'params': {**full,
                        'threadSource': 'user', 'ephemeral': False, 'historyMode': 'paginated',
                        'sessionStartSource': 'clear' if reason == 'clear' else None,
                        'runtimeWorkspaceRoots': ['/wider'] if wider else [],
                        'config': {'sandbox_workspace_write': {'writable_roots': ['/wider'],
                                   'network_access': True}} if wider else {}}}
                    forwarded = view.outgoing(request)
                    sandbox = forwarded['params']['config']['sandbox_workspace_write']
                    self.assertEqual(sandbox, {'writable_roots': ['/outside/agent'], 'network_access': False,
                                              'exclude_tmpdir_env_var': True, 'exclude_slash_tmp': True})
                    self.assertEqual(forwarded['params']['runtimeWorkspaceRoots'], [])
                    self.assertEqual(forwarded['params']['approvalsReviewer'], 'user')
                    if wider:
                        self.assertIs(forwarded['params']['config']['check_for_update_on_startup'], False)
                    event = view.navigation('outgoing', forwarded)
                    view.navigation_done(event, {'token': 'token'})
                    reply = {'id': 20, 'result': {**deepcopy(policy), 'cwd': '/fixture/workspace',
                        'thread': {'id': target, 'cwd': '/fixture/workspace', 'ephemeral': False,
                                   'parentThreadId': None, 'status': {'type': 'idle'},
                                   'canAcceptDirectInput': True, 'path': '/private/codex/sessions/rollout.jsonl'}}}
                    self.assertIsNone(view.incoming(reply))
                    self.assertEqual(root.native_id, self.main)
                    self.assertEqual(getattr(root, 'grants_native_id', None), self.main)
                    event = view.navigation('incoming', reply)
                    view.navigation_done(event, {'native_id': target})
                    self.assertEqual(root.grants_native_id, target)
                    self.assertEqual(root.grant_ceiling, policy)

        for owner in (self.main, self.side):
            with self.subTest(settings_owner=owner):
                root, view = self.navigation_bound(policy,
                    resume_permissions={'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
                reduced = {**deepcopy(policy), 'cwd': '/fixture/workspace',
                           'sandboxPolicy': {**policy['sandbox'], 'writableRoots': []}}
                reduced.pop('sandbox')
                view.incoming({'method': 'thread/settings/updated', 'params': {'threadId': owner,
                               'threadSettings': reduced}})
                request = {'id': 20, 'method': 'thread/start', 'params': {**full, 'threadSource': 'user',
                           'ephemeral': False, 'historyMode': 'paginated'}}
                if owner == self.main:
                    with self.assertRaises(LocalProtocolError):
                        view.outgoing(request)
                else:
                    self.assertEqual(root.current_grants, policy)
                    forwarded = view.outgoing(request)
                    self.assertEqual(forwarded['params']['config']['sandbox_workspace_write']['writable_roots'],
                                     ['/outside/agent'])

        # Native settings omit runtime roots even when a model/effort change leaves permissions alone.
        notification_policy = {**deepcopy(policy), 'runtimeWorkspaceRoots': ['/workspace/z', '/agent/a'],
            'sandbox': {**policy['sandbox'], 'writableRoots': ['/writable/z', '/writable/a']}}
        projection = {key: deepcopy(value) for key, value in notification_policy.items()
                      if key not in ('sandbox', 'runtimeWorkspaceRoots')}
        projection.update(cwd='/fixture/workspace', sandboxPolicy=deepcopy(notification_policy['sandbox']),
                          model='different-model', effort='high')
        notifications = [('native projection', {}, True),
            ('explicit same roots', {'runtimeWorkspaceRoots': ['/agent/a', '/workspace/z']}, True),
            ('sandbox permutation', {'sandboxPolicy': {**projection['sandboxPolicy'],
                'writableRoots': ['/writable/a', '/writable/z', '/writable/a']}}, True),
            ('different cwd', {'cwd': '/different/workspace'}, False),
            ('relative cwd', {'cwd': 'fixture/workspace'}, False),
            ('null cwd', {'cwd': None}, False),
            ('approval change', {'approvalPolicy': 'on-request'}, False),
            ('reviewer change', {'approvalsReviewer': 'guardian_subagent'}, False),
            ('profile change', {'activePermissionProfile': {'id': 'other'}}, False),
            ('sandbox partial', {'sandboxPolicy': {'type': 'workspaceWrite'}}, False),
            ('sandbox reduced', {'sandboxPolicy': {**projection['sandboxPolicy'], 'writableRoots': []}}, False),
            ('sandbox wider', {'sandboxPolicy': {**projection['sandboxPolicy'], 'writableRoots': ['/wider']}}, False),
            ('sandbox malformed', {'sandboxPolicy': {**projection['sandboxPolicy'], 'networkAccess': 0}}, False),
            ('network change', {'sandboxPolicy': {**projection['sandboxPolicy'], 'networkAccess': True}}, False),
            ('tmp change', {'sandboxPolicy': {**projection['sandboxPolicy'], 'excludeSlashTmp': False}}, False),
            ('runtime reduction', {'runtimeWorkspaceRoots': ['/agent/a']}, False),
            ('runtime widening', {'runtimeWorkspaceRoots': ['/agent/a', '/workspace/z', '/wider']}, False),
            ('runtime malformed', {'runtimeWorkspaceRoots': ['relative']}, False),
            ('runtime null', {'runtimeWorkspaceRoots': None}, False)]
        for missing in (*projection,):
            if missing not in ('model', 'effort'):
                notifications.append(('missing ' + missing, {missing: None}, False))
        for name, changes, retained in notifications:
            with self.subTest(native_settings=name):
                root, view = self.navigation_bound(notification_policy,
                    resume_permissions={'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
                before, ceiling, epoch = root.current_grants, deepcopy(root.grant_ceiling), root.grants_epoch
                settings = {**deepcopy(projection), **deepcopy(changes)}
                if name.startswith('missing '):
                    settings.pop(name.removeprefix('missing '))
                view.incoming({'method': 'thread/settings/updated', 'params': {
                    'threadId': self.main, 'threadSettings': settings}})
                self.assertEqual(root.grant_ceiling, ceiling)
                if retained:
                    self.assertIs(root.current_grants, before, 'A projection preserves but never publishes grant authority')
                    self.assertEqual(root.grants_epoch, epoch)
                    forwarded = view.outgoing({'id': 20, 'method': 'thread/start', 'params': {**full,
                        'threadSource': 'user', 'ephemeral': False, 'historyMode': 'paginated'}})
                    self.assertEqual(forwarded['params'].get('runtimeWorkspaceRoots'), ceiling['runtimeWorkspaceRoots'])
                else:
                    self.assertIsNone(root.current_grants)
                    with self.assertRaises(LocalProtocolError):
                        view.outgoing({'id': 20, 'method': 'thread/start', 'params': {**full,
                            'threadSource': 'user', 'ephemeral': False, 'historyMode': 'paginated'}})

        # An unchanged projection cannot recreate missing authority, including after an observed root reduction.
        for invalidate in ('outgoing reduction', 'unbound policy'):
            with self.subTest(sticky_native_settings=invalidate):
                root, view = self.navigation_bound(notification_policy,
                    resume_permissions={'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
                if invalidate == 'outgoing reduction':
                    view.outgoing({'id': 10, 'method': 'thread/settings/update', 'params': {
                        'threadId': self.main, 'runtimeWorkspaceRoots': ['/agent/a']}})
                else:
                    root.current_grants = None
                epoch = root.grants_epoch
                view.incoming({'method': 'thread/settings/updated', 'params': {
                    'threadId': self.main, 'threadSettings': deepcopy(projection)}})
                self.assertIsNone(root.current_grants)
                self.assertEqual(root.grants_epoch, epoch)

        for method in ('thread/settings/update', 'turn/settings/update', 'thread/resume'):
            with self.subTest(requested_permission_change=method):
                root, view = self.navigation_bound(policy,
                    resume_permissions={'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
                frame = {'id': 10, 'method': method, 'params': {'threadId': self.main,
                         'sandboxPolicy': {**policy['sandbox'], 'writableRoots': []}}}
                self.assertEqual(view.outgoing(frame), frame)
                with self.assertRaises(LocalProtocolError):
                    view.outgoing({'id': 20, 'method': 'thread/start', 'params': {**full, 'threadSource': 'user',
                        'ephemeral': False, 'historyMode': 'paginated'}})

        root, view = self.navigation_bound(policy,
            resume_permissions={'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
        view.outgoing({'id': 10, 'method': 'thread/resume', 'params': {'threadId': self.main}})
        changed = deepcopy(policy)
        changed['sandbox']['writableRoots'] = []
        view.incoming({'id': 10, 'result': {**changed, 'thread': {'id': self.main, 'cwd': '/fixture/workspace'}}})
        self.assertIsNone(root.current_grants, 'A UI reselect cannot hide changed effective grants')

        for mode in ('workspaceWrite', 'readOnly', 'dangerFullAccess'):
            with self.subTest(effective_policy=mode):
                exact = {**deepcopy(policy), 'runtimeWorkspaceRoots': ['/runtime/workspace'], 'sandbox':
                    ({**policy['sandbox'], 'networkAccess': True, 'excludeTmpdirEnvVar': False,
                      'excludeSlashTmp': False} if mode == 'workspaceWrite' else
                     {'type': 'readOnly', 'networkAccess': False} if mode == 'readOnly' else {'type': mode})}
                root, view = self.navigation_bound(exact, resume_permissions={})
                forwarded = view.outgoing({'id': 20, 'method': 'thread/start', 'params': {**full,
                    'threadSource': 'user', 'ephemeral': False, 'historyMode': 'paginated'}})
                self.assertEqual(forwarded['params']['sandbox'], {
                    'workspaceWrite': 'workspace-write', 'readOnly': 'read-only',
                    'dangerFullAccess': 'danger-full-access'}[mode])
                self.assertEqual(forwarded['params']['runtimeWorkspaceRoots'], ['/runtime/workspace'])
                if mode == 'workspaceWrite':
                    self.assertEqual(forwarded['params']['config']['sandbox_workspace_write'], {
                        'writable_roots': ['/outside/agent'], 'network_access': True,
                        'exclude_tmpdir_env_var': False, 'exclude_slash_tmp': False})
                else:
                    self.assertNotIn('sandbox_workspace_write', forwarded['params']['config'])

        for key in ('permissions', 'permission_profile', 'active_permission_profile', 'profiles', 'profile'):
            with self.subTest(configured_profile=key):
                root, view = self.navigation_bound(policy,
                    resume_permissions={'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
                with self.assertRaises(LocalProtocolError):
                    view.outgoing({'id': 20, 'method': 'thread/start', 'params': {**full,
                        'threadSource': 'user', 'ephemeral': False, 'historyMode': 'paginated',
                        'config': {key: {'custom': 'unmapped'}}}})

        # Native lists preserve their original order, whereas the verified envelope uses path sets.
        ordered = {**deepcopy(policy), 'runtimeWorkspaceRoots': ['/workspace/z', '/agent/a'],
                   'sandbox': {**policy['sandbox'], 'writableRoots': ['/writable/z', '/writable/a']}}
        sandbox = ordered['sandbox']
        overrides = [
            ('runtime permutation', {'runtimeWorkspaceRoots': ordered['runtimeWorkspaceRoots']}, True),
            ('sandbox permutation', {'sandboxPolicy': sandbox}, True),
            ('both permutations', {'runtimeWorkspaceRoots': ordered['runtimeWorkspaceRoots'],
                                   'sandboxPolicy': sandbox}, True),
            ('duplicate paths', {'runtimeWorkspaceRoots': [*ordered['runtimeWorkspaceRoots'], '/workspace/z'],
                'sandboxPolicy': {**sandbox, 'writableRoots': [*sandbox['writableRoots'], '/writable/z']}}, True),
            ('null overrides', {'runtimeWorkspaceRoots': None, 'sandboxPolicy': None}, True),
            ('absent overrides', {}, True),
            ('runtime added', {'runtimeWorkspaceRoots': [*ordered['runtimeWorkspaceRoots'], '/wider']}, False),
            ('runtime removed', {'runtimeWorkspaceRoots': ordered['runtimeWorkspaceRoots'][:1]}, False),
            ('runtime malformed', {'runtimeWorkspaceRoots': ['/relative', 1]}, False),
            ('runtime relative', {'runtimeWorkspaceRoots': ['relative']}, False),
            ('runtime wrong type', {'runtimeWorkspaceRoots': 'wrong'}, False),
            ('sandbox added', {'sandboxPolicy': {**sandbox, 'writableRoots': [*sandbox['writableRoots'], '/wider']}}, False),
            ('sandbox removed', {'sandboxPolicy': {**sandbox, 'writableRoots': sandbox['writableRoots'][:1]}}, False),
            ('sandbox partial', {'sandboxPolicy': {'type': 'workspaceWrite'}}, False),
            ('sandbox malformed', {'sandboxPolicy': {**sandbox, 'networkAccess': 1}}, False),
            ('sandbox network', {'sandboxPolicy': {**sandbox, 'networkAccess': True}}, False),
            ('sandbox tmp', {'sandboxPolicy': {**sandbox, 'excludeSlashTmp': False}}, False),
        ]
        for name, fields, retained in overrides:
            with self.subTest(typed_override=name):
                root, view = self.navigation_bound(ordered,
                    resume_permissions={'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
                ceiling = deepcopy(root.grant_ceiling)
                frame = {'id': 10, 'method': 'turn/start', 'params': {'threadId': self.main, **deepcopy(fields)}}
                self.assertEqual(view.outgoing(frame), frame)
                self.assertEqual(root.current_grants is not None, retained)
                self.assertEqual(root.grant_ceiling, ceiling)
                view.incoming({'id': 10, 'result': {'turn': {'id': 'ordinary-turn'}}})
                request = {'id': 20, 'method': 'thread/start', 'params': {**full, 'threadSource': 'user',
                           'ephemeral': False, 'historyMode': 'paginated'}}
                if retained:
                    forwarded = view.outgoing(request)
                    self.assertEqual(forwarded['params'].get('runtimeWorkspaceRoots'), ceiling['runtimeWorkspaceRoots'])
                    self.assertEqual(forwarded['params']['config']['sandbox_workspace_write']['writable_roots'],
                                     ceiling['sandbox']['writableRoots'])
                else:
                    with self.assertRaises(LocalProtocolError):
                        view.outgoing(request)

        # Missing or unsupported response metadata disables navigation, never an otherwise valid bind or /btw.
        bad_policies = []
        for key in policy:
            bad = deepcopy(policy)
            bad.pop(key)
            bad_policies.append((f'missing {key}', bad))
        for key, value in (('approvalPolicy', 'untrusted'), ('approvalsReviewer', 'guardian_subagent'),
                           ('activePermissionProfile', {'type': 'named', 'name': 'custom'}),
                           ('runtimeWorkspaceRoots', ['relative']), ('runtimeWorkspaceRoots', None)):
            bad_policies.append((key, {**deepcopy(policy), key: value}))
        for key, value in (('writableRoots', ['relative']), ('networkAccess', 1),
                           ('excludeSlashTmp', None), ('readOnlyAccess', {'type': 'restricted'})):
            bad = deepcopy(policy)
            bad['sandbox'][key] = value
            bad_policies.append((key, bad))
        for name, bad in bad_policies:
            with self.subTest(unmappable_initial_grants=name):
                root, view = self.navigation_bound(bad, resume_permissions={})
                self.assertTrue(root.bound)
                self.assertIsNone(root.launch_refusal)
                with self.assertRaises(LocalProtocolError):
                    view.outgoing({'id': 20, 'method': 'thread/start', 'params': {**full, 'threadSource': 'user',
                        'ephemeral': False, 'historyMode': 'paginated'}})
                fork = {'id': 21, 'method': 'thread/fork', 'params': {'threadId': self.main,
                        'ephemeral': True, 'excludeTurns': True}}
                self.assertEqual(view.outgoing(fork), fork)

        for key, value in (('writableRoots', []), ('writableRoots', ['/wider']), ('networkAccess', True),
                           ('excludeTmpdirEnvVar', False), ('excludeSlashTmp', False)):
            with self.subTest(changed_returned_policy=key, value=value):
                root, view = self.navigation_bound(policy,
                    resume_permissions={'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
                target = str(uuid4())
                request = {'id': 20, 'method': 'thread/resume', 'params': {**full, 'threadId': target}}
                forwarded = view.outgoing(request)
                self.assertNotIn('sandbox_workspace_write', forwarded['params']['config'])
                view.navigation_done(view.navigation('outgoing', forwarded), {'token': 'token'})
                changed = deepcopy(policy)
                changed['sandbox'][key] = value
                reply = {'id': 20, 'result': {**changed, 'cwd': '/fixture/workspace', 'thread': {
                    'id': target, 'cwd': '/fixture/workspace', 'ephemeral': False,
                    'status': {'type': 'idle'}, 'canAcceptDirectInput': True,
                    'path': '/private/codex/sessions/rollout.jsonl'}}}
                with self.assertRaises(LocalProtocolError):
                    view.incoming(reply)
                self.assertEqual(root.native_id, self.main)
                self.assertEqual(root.grants_native_id, self.main)
                self.assertEqual(root.current_grants, policy)

        # A settings update can race the core commit after its native response; it must not revive old grants.
        root, view = self.navigation_bound(policy,
            resume_permissions={'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
        target = str(uuid4())
        request = {'id': 20, 'method': 'thread/start', 'params': {**full, 'threadSource': 'user',
            'ephemeral': False, 'historyMode': 'paginated'}}
        forwarded = view.outgoing(request)
        view.navigation_done(view.navigation('outgoing', forwarded), {'token': 'token'})
        reply = {'id': 20, 'result': {**deepcopy(policy), 'cwd': '/fixture/workspace', 'thread': {
            'id': target, 'cwd': '/fixture/workspace', 'ephemeral': False, 'status': {'type': 'idle'},
            'canAcceptDirectInput': True, 'path': '/private/codex/sessions/rollout.jsonl'}}}
        view.incoming(reply)
        event = view.navigation('incoming', reply)
        view.incoming({'method': 'thread/settings/updated', 'params': {'threadId': target, 'threadSettings': {}}})
        # A later matching projection cannot undo invalidation staged before the durable commit.
        view.incoming({'method': 'thread/settings/updated', 'params': {
            'threadId': target, 'threadSettings': {**deepcopy(projection),
                'sandboxPolicy': deepcopy(policy['sandbox'])}}})
        view.navigation_done(event, {'native_id': target})
        self.assertEqual(root.native_id, target)
        self.assertIsNone(root.current_grants)
        with self.assertRaises(LocalProtocolError):
            view.outgoing({**request, 'id': 21})

        # Native metadata is staged, and cannot become navigation authority until core accepts the owning bind.
        root = LaunchProtocol({**self.settings, 'navigation_cli': [0, 166, 0], 'navigation_home': '/private/codex'})
        accepted = [False]
        view = root.for_connection('owner', lambda: accepted[0])
        self.initialize(view)
        view.outgoing({'id': 2, 'method': 'thread/resume', 'params': {'threadId': self.main}})
        initial = {'id': 2, 'result': {'thread': {'id': self.main, 'cwd': '/fixture/workspace'},
                   'approvalPolicy': 'never', 'approvalsReviewer': 'user', 'sandbox': {'type': 'dangerFullAccess'},
                   'activePermissionProfile': None, 'runtimeWorkspaceRoots': []}}
        view.incoming(initial)
        view.after_bind('/fixture/native.sock')
        self.assertIsNone(root.grant_ceiling)
        accepted[0] = True
        view.after_bind('/fixture/native.sock')
        self.assertIsNotNone(root.grant_ceiling)
        initial['result']['sandbox']['type'] = 'workspaceWrite'
        self.assertEqual(root.grant_ceiling['sandbox'], {'type': 'dangerFullAccess'})

    def test_only_the_exact_fork_from_the_current_owner_is_allowed(self):
        """A version upgrade must preserve the owned ephemeral fork without allowing a different binding."""
        before = self.primary_state()
        for version in ('codex/0.177.4', 'codex/0.180.0', 'codex/9.0.0', 'unparseable', None):
            with self.subTest(version=version):
                view = self.connection('fork-' + str(version), lambda: True)
                self.initialize(view, version)
                self.assertEqual(view.outgoing(self.fork()), self.fork())
                view.incoming(self.forked())
                self.assertEqual(view.side_id, self.side)
        self.initialize(self.view, 'codex/9.0.0')
        for change in ({'ephemeral': None}, {'ephemeral': 1}, {'threadId': self.side},
                       {'path': '/other/rollout'}, {'lastTurnId': 'turn'}, {'beforeTurnId': 'turn'},
                       {'excludeTurns': False}, {'experimentalPredictionMode': True}, {'cwd': '/other/workspace'}):
            with self.subTest(fork=change), self.assertRaises(LocalProtocolError):
                self.view.outgoing(self.fork(**change))
        for identifier in (None, True, [], {}):
            with self.subTest(identifier=identifier):
                with self.assertRaises(LocalProtocolError) as caught:
                    self.view.outgoing(self.fork(identifier))
                self.assertIsNone(caught.exception.request_id)
        for params in (None, [], 'bad'):
            with self.subTest(params=params), self.assertRaises(LocalProtocolError):
                self.view.outgoing({**self.fork(), 'params': params})
        for change in ({'path': '/other/rollout'}, {'history': []}, {'cwd': '/other'}):
            with self.subTest(reselection=change), self.assertRaises(LocalProtocolError):
                self.view.outgoing({'id': 20, 'method': 'thread/resume', 'params': {'threadId': self.main, **change}})
        other = self.connection('control', lambda: False)
        self.initialize(other)
        with self.subTest('another connection'), self.assertRaises(LocalProtocolError):
            other.outgoing(self.fork())
        self.owner = False
        with self.subTest('a former owner'), self.assertRaises(LocalProtocolError):
            self.view.outgoing(self.fork())
        self.owner = True
        for change in ({'id': self.main}, {'id': 'not-a-uuid'}, {'ephemeral': False},
                       {'forkedFromId': str(uuid4())}, {'cwd': '/other'}, {'path': '/stored/side'}):
            with self.subTest(reply=change):
                self.assertEqual(self.view.outgoing(self.fork()), self.fork())
                with self.assertRaises(LocalProtocolError):
                    self.view.incoming(self.forked(**change))
        self.open_side()
        with self.assertRaises(LocalProtocolError) as caught:
            self.view.outgoing({'id': False, 'method': 'turn/start', 'params': {'threadId': self.side}})
        self.assertIsNone(caught.exception.request_id)
        self.assertTrue(self.protocol.bound)
        self.assertEqual(self.primary_state(), before)

    def test_turn_events_require_exact_current_input_and_keep_recovered_ends(self):
        """Replay or unrelated native traffic must not turn a join into a task or end a different turn."""
        self.protocol.settings.update(navigation_cli=(0, 999, 0), turn_task_digest=task_digest('PRIVATE TASK'))
        self.initialize(self.view, 'codex/0.999.0')
        self.view.relay_context({'notify_turn_transitions': lambda: None, 'task_launch': True})

        def turn(method, identity, **fields):
            return {'method': 'turn/' + method, 'params': {'threadId': self.main,
                    'turn': {'id': identity, **fields}}}

        def consumed(item, client=None, *, identity='main-turn', thread=None, phase='completed'):
            return {'method': 'item/' + phase, 'params': {'threadId': thread or self.main, 'turnId': identity,
                    'item': {'type': 'userMessage', 'id': item, 'clientId': client,
                             'content': [{'type': 'text', 'text': 'PRIVATE INPUT'}]}}}

        def read():
            observed = self.view.relay_turn_transitions()
            if observed is None:
                return ()
            native, edges = observed
            self.assertEqual(native, self.main)
            self.assertNotIn('PRIVATE', repr(edges))
            return edges

        async def send(identifier, method, client, **params):
            frame = {'id': identifier, 'method': 'turn/' + method,
                     'params': {'threadId': self.main, 'clientUserMessageId': client, **params}}
            await self.view.relay_before_send(self.view.outgoing(frame))

        async def check():
            await send(2, 'start', 'startup', input=[{'type': 'text', 'text': 'PRIVATE TASK'}])
            self.view.incoming(turn('started', 'main-turn'))
            self.view.incoming(consumed('item1', 'startup', phase='started'))
            self.assertEqual(read(), ())
            self.view.incoming(consumed('side', 'startup', thread=self.side))
            self.assertEqual(read(), ())
            self.view.incoming(consumed('item1', 'startup'))
            self.view.incoming(consumed('item1', 'startup'))
            self.assertEqual(read(), (TurnStarted(turn='main-turn', kind='prompt', ref='item1', source='person',
                                                  attempt='startup', first_task=True),))

            await send(3, 'steer', 'manual', expectedTurnId='main-turn')
            self.view.incoming(consumed('item2', 'manual'))
            self.view.incoming(consumed('item3', 'external'))
            self.assertEqual(read(), (
                TurnJoined(turn='main-turn', ref='item2', source='person', attempt='manual'),
                TurnJoined(turn='main-turn', ref='item3', source='harness', attempt='external'),
            ))

            first_end = turn('completed', 'main-turn', status='interrupted', completedAt=100, durationMs=30)
            self.view.incoming(first_end)
            self.view.incoming(first_end)
            self.assertEqual(read(), (TurnEnded(turn='main-turn', kind='prompt', ref='end_100_30',
                                                state='interrupted'),))
            self.view.incoming(turn('started', 'main-turn'))
            self.view.incoming(first_end)  # Recovery must not replay the previous interruption.
            self.assertEqual(read(), ())
            self.view.incoming(turn('completed', 'main-turn', status='failed', completedAt=110, durationMs=25))
            self.assertEqual(read(), (TurnEnded(turn='main-turn', kind='prompt', ref='end_110_25', state='error'),))

            self.view.incoming(consumed('unknown', None, identity='not-observed'))
            self.assertEqual(read(), ())
            self.view.incoming(turn('started', 'housekeeping'))
            await send(4, 'steer', 'typed-mid-turn', expectedTurnId='housekeeping')
            self.view.incoming(consumed('late-first-seen', 'typed-mid-turn', identity='housekeeping'))
            self.assertEqual(read(), (TurnJoined(turn='housekeeping', ref='late-first-seen',
                                                 source='person', attempt='typed-mid-turn'),))
            self.view.incoming(turn('started', 'model-already-running'))
            self.view.incoming({'method': 'item/started', 'params': {'threadId': self.main,
                'turnId': 'model-already-running', 'item': {'type': 'agentMessage'}}})
            self.view.incoming(consumed('after-model', 'foreign', identity='model-already-running'))
            self.assertEqual(read(), (TurnJoined(turn='model-already-running', ref='after-model',
                                                 source='harness', attempt='foreign'),))
            self.owner = False
            self.view.incoming(turn('completed', 'unowned', status='completed'))
            self.owner = True
            self.view.version = (0, 167, 0)
            self.view.incoming(turn('completed', 'mixed', status='completed'))
            self.view.version = (0, 166, 0)
            self.assertEqual(read(), ())

        asyncio.run(check())

    def test_wake_marks_only_the_matching_cli_input(self):
        """A Codex wake has no mv2 attempt ID on its native item, so the CLI-input digest must mark it."""
        self.protocol.settings.update(navigation_cli=(0, 166, 0), turn_task_digest=task_digest('saved input'))

        async def observe(text):
            self.view.relay_context({'notify_turn_transitions': lambda: None, 'wake_prompt': True,
                                     'task_launch': False})
            frame = {'id': 71, 'method': 'turn/start', 'params': {'threadId': self.main,
                     'clientUserMessageId': 'startup', 'input': [{'type': 'text', 'text': text}]}}
            await self.view.relay_before_send(self.view.outgoing(frame))
            self.view.incoming({'method': 'turn/started', 'params': {'threadId': self.main, 'turn': {'id': 'turn'}}})
            self.view.incoming({'method': 'item/completed', 'params': {'threadId': self.main, 'turnId': 'turn',
                                'item': {'type': 'userMessage', 'id': 'row', 'clientId': 'startup'}}})
            native, (edge,) = self.view.relay_turn_transitions()
            self.assertEqual(native, self.main)
            return edge

        for text, expected in (('saved input', True), ('another prompt', False)):
            with self.subTest(expected=expected):
                self.assertEqual(asyncio.run(observe(text)), TurnStarted(
                    turn='turn', kind='prompt', ref='row', source='person', attempt='startup', first_task=expected))

    def test_primary_queue_events_preserve_interrupt_order_and_ignore_the_side(self):
        """Primary interrupt ordering controls durable queue pause; a side or late old turn must not silently pause a newer primary turn."""
        observe = getattr(self.view, 'primary_event', lambda direction, frame: None)
        def incoming(kind, turn, status=None, native=None):
            return {'method': 'turn/' + kind, 'params': {'threadId': native or self.main,
                    'turn': {'id': turn, **({'status': status} if status else {})}}}
        def event(kind, turn, **fields):
            return {'kind': kind, 'native_session_id': self.main, 'turn_id': turn, **fields}
        rows = [
            ('incoming', incoming('started', 'one'), event('started', 'one')),
            ('outgoing', {'id': 30, 'method': 'turn/interrupt',
                'params': {'threadId': self.main, 'turnId': 'one'}}, event('interrupt', 'one')),
            ('incoming', {'id': 30, 'result': {}}, None),
            ('incoming', incoming('completed', 'one', 'interrupted'), event('completed', 'one', status='interrupted')),
            ('incoming', incoming('started', 'two'), event('started', 'two')),
            ('incoming', incoming('completed', 'one', 'interrupted'), None),
            ('incoming', incoming('completed', 'two', 'completed'), event('completed', 'two', status='finished')),
            ('incoming', incoming('started', 'side', native=self.side), None),
            ('incoming', incoming('completed', 'side', 'interrupted', self.side), None),
            ('outgoing', {'id': 31, 'method': 'turn/interrupt',
                'params': {'threadId': self.main, 'turnId': ''}}, None),
        ]
        for direction, frame, expected in rows:
            with self.subTest(direction=direction, frame=frame):
                self.assertEqual(observe(direction, frame), expected)
        self.owner = False
        self.assertIsNone(observe('incoming', incoming('started', 'other-client')))
        self.owner = True
        self.view.closed()
        self.assertIsNone(observe('incoming', incoming('started', 'late')))
