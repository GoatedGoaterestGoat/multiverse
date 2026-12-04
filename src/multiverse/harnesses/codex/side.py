"""Connection-local native /btw routing; the launch root owns only its primary.

Side conversations inherit native tools and permissions. This is identity and
request correlation, never an execution sandbox or an mv2 agent registration.
"""
from pathlib import Path
from copy import deepcopy

from ..types import NativeResult, normalize_session_id
from .launch import (LaunchProtocol, grant_policy, local_environment, navigation_environments, navigation_root,
                     navigation_workspace, requires_local_environment)
from . import receipt_events
from .plugins import server_version
from .protocol import object_field, result
from .refusal import SCREEN_VERSIONS


MAX_PENDING = 64
CLEANUP_METHODS = ('turn/interrupt', 'thread/unsubscribe')
MAX_CLEANUP = 3  # Native interrupt, one turn-ID-race retry, then unsubscribe.


def request_id(value):
    return isinstance(value, str) or type(value) is int


def local_error(reason, identifier=None):
    from ..types import LocalProtocolError
    return LocalProtocolError(reason, request_id=identifier if request_id(identifier) else None)


class LaunchConnection:
    def __init__(self, root, connection_id, owns_primary):
        self.root, self.connection_id, self.owns_primary = root, connection_id, owns_primary
        # Native response IDs are meaningful only on their originating connection.
        self.primary = LaunchProtocol(root.settings)
        self.initializing = None
        self.version = None
        self.fork_request = None
        self.side_id = None
        self.side_requests = {}
        self.reselections = set()
        self.primary_frame = False
        self.ended = False
        self.prompts = None
        self.turn_observations = None
        from .navigation import Selection
        self.selection = Selection(self)

    @property
    def bound(self):
        return self.root.bound

    @property
    def launch_refusal(self):
        return self.root.launch_refusal if self.primary_frame else None

    def _sync(self):
        self.primary.native_id = self.root.native_id
        self.primary.bound = self.root.bound
        self.primary.launch_refusal = self.root.launch_refusal

    def _pending(self, identifier):
        return (identifier is not None and
                (identifier in self.side_requests or identifier in self.reselections
                 or identifier == self.fork_request or identifier == self.initializing
                 or identifier == self.primary.pending or identifier == self.primary.prompt_request))

    def _grant_update(self, value, *, outgoing=False):
        root, params = self.root, value.get('params')
        if not root.grants_bound or root.current_grants is None or not isinstance(params, dict):
            return
        selection = getattr(root, '_selection', None) or {}
        targets = (root.native_id, selection.get('policy_native_id'))
        if params.get('threadId') not in targets or params.get('threadId') is None:
            return
        method = value.get('method')
        if outgoing:
            if method not in ('thread/settings/update', 'turn/settings/update', 'turn/start', 'thread/resume'):
                return
            cwd = params.get('cwd')
            if cwd is not None and not navigation_workspace(cwd, root.settings['workspace']):
                root.invalidate_grants()
                return
            local = requires_local_environment(self.version)
            policy = root.current_grants
            mode = {'workspaceWrite': 'workspace-write', 'readOnly': 'read-only',
                    'dangerFullAccess': 'danger-full-access'}[policy['sandbox']['type']]
            expected = {**policy, 'sandbox': mode, 'sandboxPolicy': policy['sandbox'], 'permissions': None,
                        'environments': []}
            config = params.get('config')
            configured = (isinstance(config, dict) and any(key.partition('.')[0] in (
                'sandbox_mode', 'sandbox_workspace_write', 'approval_policy', 'approvals_reviewer',
                'permissions', 'permission_profile', 'active_permission_profile', 'profiles', 'profile')
                for key in config))
            supplied = {key: params[key] for key in expected if key in params and params[key] is not None}
            try:
                normalized = grant_policy({**policy,
                    **({'runtimeWorkspaceRoots': supplied['runtimeWorkspaceRoots']}
                       if 'runtimeWorkspaceRoots' in supplied else {}),
                    **({'sandbox': supplied['sandboxPolicy']} if 'sandboxPolicy' in supplied else {})})
            except ValueError:
                root.invalidate_grants()
                return
            if 'runtimeWorkspaceRoots' in supplied:
                supplied['runtimeWorkspaceRoots'] = normalized['runtimeWorkspaceRoots']
            if 'sandboxPolicy' in supplied:
                supplied['sandboxPolicy'] = normalized['sandbox']
            if local and 'environments' in supplied:
                try:
                    navigation_environments({'environments': supplied.pop('environments')}, required=True,
                                            policy=policy, cwd=root.settings['workspace'])
                except ValueError:
                    root.invalidate_grants()
                    return
            if configured or any(value != expected[key] for key, value in supplied.items()):
                root.invalidate_grants()
                return
            # Even equal cwd/roots can select daemon defaults. Carry the verified
            # local selection for ordinary input from the owning terminal.
            resets_environment = (method == 'thread/settings/update' and cwd is not None
                                  or method == 'turn/start' and (cwd is not None
                                      or 'runtimeWorkspaceRoots' in supplied))
            if local and resets_environment and params.get('environments') is None:
                cli = root.settings.get('navigation_cli')
                # The 0.172 through 0.174 remote TUIs leave workspace roots to the server.
                roots_match = ('runtimeWorkspaceRoots' in supplied
                               or self.version in ((0, 172, 0), (0, 173, 0), (0, 174, 0))
                               and 'runtimeWorkspaceRoots' in params and params['runtimeWorkspaceRoots'] is None)
                if (method == 'turn/start' and cwd is not None and roots_match
                        and self.owns_primary() and params['threadId'] == root.grants_native_id == root.native_id
                        and requires_local_environment(cli) and tuple(cli) == self.version):
                    return {**value, 'params': {**params, 'environments':
                        local_environment(policy, root.settings['workspace'])}}
                root.invalidate_grants()
        elif method == 'thread/settings/updated' and 'id' not in value:
            settings = params.get('threadSettings')
            try:
                cwd = settings.get('cwd') if isinstance(settings, dict) else None
                if not navigation_workspace(cwd, root.settings['workspace']):
                    raise ValueError('Unverified native settings workspace')
                navigation_environments(settings, required=requires_local_environment(self.version),
                                        policy=root.current_grants, cwd=root.settings['workspace'])
                # ThreadSettings omits runtime roots. Equal observed permissions
                # only preserve this snapshot; they never establish or revive it.
                policy = grant_policy({'runtimeWorkspaceRoots': root.current_grants['runtimeWorkspaceRoots'],
                                       **settings, 'sandbox': settings.get('sandboxPolicy')})
                if policy != root.current_grants:
                    raise ValueError('Native grants changed')
            except (OSError, RuntimeError, ValueError):
                root.invalidate_grants()

    def _fork(self, value):
        identifier = value.get('id')
        if (not request_id(identifier) or not self.owns_primary() or not self.root.bound
                or self.root.launch_refusal or self.version not in SCREEN_VERSIONS):
            raise local_error('Native /btw requires the owning, bound terminal and a supported Codex daemon release; '
                              'otherwise use a separate Multiverse launch', identifier)
        params = object_field(value, 'params')
        if (self.fork_request is not None or self.side_id is not None or self._pending(identifier)
                or params.get('threadId') != self.root.native_id
                or params.get('ephemeral') is not True or params.get('excludeTurns') is not True
                or params.get('experimentalPredictionMode', False) is not False
                or params.get('deferGoalContinuation', False) is not False
                or any(params.get(key) is not None for key in ('path', 'lastTurnId', 'beforeTurnId'))
                or (params.get('cwd') is not None
                    and (not isinstance(params['cwd'], str)
                         or Path(params['cwd']).resolve() != Path(self.root.settings['workspace']).resolve()))):
            raise local_error('Only one native ephemeral /btw fork of this launch primary is allowed', identifier)
        params = deepcopy(params)
        if 'agent_environment' in self.root.settings:
            from .identity import session_environment
            from .plugins import config_tree
            native = config_tree(object_field(params, 'config').items()) if params.get('config') is not None else {}
            params['config'] = session_environment(native, self.root.settings['agent_environment'],
                                                   self.root.settings.get('storage_keys'))
        self.fork_request = identifier
        return {**value, 'params': params}

    def outgoing(self, value):
        if self.ended:
            raise local_error('This native connection is closed', value.get('id'))
        self._sync()
        if self.prompts is not None and not self.prompts.terminal(value):
            return None
        selected = self.selection.outgoing(value)
        if selected is not None:
            return selected
        method, identifier = value.get('method'), value.get('id')
        if self.prompts is not None:
            self.prompts.observe('outgoing', value)
        if method is None:
            return value  # Replies to native host requests have a separate ID namespace.
        params = value.get('params')
        native_id = params.get('threadId') if isinstance(params, dict) else None
        if method == 'thread/fork':
            if isinstance(params, dict) and ('ephemeral' not in params or params['ephemeral'] is False):
                # Persistent navigation is a primary policy error, not a /btw
                # failure. Preserve the ordinary recorded navigation diagnostic.
                raise ValueError('Fork into a separate Multiverse launch to preserve session identity')
            try:
                return self._fork(value)
            except (TypeError, KeyError, ValueError) as error:
                raise local_error(str(error), identifier) from error
        if self.side_id is not None and native_id == self.side_id:
            if method in ('thread/start', 'thread/resume'):
                raise local_error('A /btw side conversation cannot replace this launch binding', identifier)
            if 'id' in value and not request_id(identifier):
                raise local_error('Native side request ID must be text or an integer')
            if request_id(identifier):
                cleanup = method in CLEANUP_METHODS
                count = sum((pending in CLEANUP_METHODS) == cleanup for pending in self.side_requests.values())
                if self._pending(identifier) or count >= (MAX_CLEANUP if cleanup else MAX_PENDING):
                    raise local_error('Native side request correlation is full or already in use', identifier)
                self.side_requests[identifier] = method
            return value  # Native tools, permissions and host requests are intentionally unchanged.
        if identifier is not None and (identifier in self.side_requests or identifier == self.fork_request):
            raise local_error('Native request ID is already in use by the side conversation', identifier)
        if method == 'initialize' and request_id(identifier):
            self.initializing = identifier
        if method in ('thread/start', 'thread/resume') and 'id' in value:
            if self.root.bound:
                if method != 'thread/resume' or native_id != self.root.native_id:
                    return self.primary.outgoing(value)  # Preserve the primary navigation rejection.
                if not self.owns_primary():
                    raise local_error('Only the owning terminal may select this launch primary', identifier)
                if (any(params.get(key) is not None for key in ('path', 'history'))
                        or (params.get('cwd') is not None
                            and (not isinstance(params['cwd'], str)
                                 or Path(params['cwd']).resolve() != Path(self.root.settings['workspace']).resolve()))):
                    raise local_error('Native primary selection cannot replace its saved history or workspace', identifier)
                if not request_id(identifier) or self._pending(identifier) or len(self.reselections) >= MAX_PENDING:
                    raise local_error('Native primary selection ID is full or already in use', identifier)
                self.reselections.add(identifier)
                self._grant_update(value, outgoing=True)
                return value  # A UI return is not a new launch/grant/bootstrap handshake.
            claimed = getattr(self.root, '_binding_connection', None)
            if claimed is not None and claimed != self.connection_id:
                raise ValueError('Another native connection is preparing this launch binding')
            self.root._binding_connection = self.connection_id
        checked = self._grant_update(value, outgoing=True)
        return self.primary.outgoing(checked if checked is not None else value)

    def _forked(self, value):
        identifier, self.fork_request = self.fork_request, None
        try:
            observed = result(value)
            if isinstance(observed, NativeResult):
                return  # Native error is forwarded as-is and permits retry.
            thread = object_field(observed, 'thread')
            native_id = normalize_session_id(thread.get('id'))
            if (native_id == self.root.native_id or thread.get('forkedFromId') != self.root.native_id
                    or thread.get('ephemeral') is not True or thread.get('path') is not None
                    or not isinstance(thread.get('cwd'), str)
                    or Path(thread['cwd']).resolve() != Path(self.root.settings['workspace']).resolve()):
                raise ValueError('Native /btw response is not the requested ephemeral side conversation')
            self.side_id = native_id
        except (TypeError, KeyError, ValueError) as error:
            raise local_error(str(error), identifier) from error

    def incoming(self, value):
        self.primary_frame = False
        if self.ended:
            return None
        self._sync()
        if self.prompts is not None:
            self.prompts.observe('incoming', value)
        self._grant_update(value)
        if (self.turn_observations is not None and self.observes_primary(receipt_events.VERSIONS)
                and getattr(self.root, '_selection', None) is None):
            self.turn_observations.synchronize(self.root.native_id)
            self.turn_observations.incoming(value)
        if self.selection.incoming(value):
            return None
        response = 'method' not in value
        identifier = value.get('id')
        if response and 'id' in value and not request_id(identifier):
            raise ValueError('Native response ID must be text or an integer')
        if response and identifier is not None and identifier == self.initializing:
            self.initializing = None
            observed = value.get('result')
            self.version = server_version(observed.get('userAgent')) if isinstance(observed, dict) else None
            return None
        if response and identifier is not None and identifier == self.fork_request:
            self._forked(value)
            return None
        if response and request_id(identifier) and identifier in self.side_requests:
            method = self.side_requests.pop(identifier)
            if method == 'thread/unsubscribe' and isinstance(value.get('result'), dict):
                if value['result'].get('status') in ('unsubscribed', 'notSubscribed', 'notLoaded'):
                    self.side_id = None
                    self.side_requests.clear()
            return None
        params = value.get('params')
        native_id = (params.get('threadId') or params.get('conversationId')) if isinstance(params, dict) else None
        if self.side_id is not None and native_id == self.side_id:
            return None
        if response and request_id(identifier) and identifier in self.reselections:
            self.reselections.remove(identifier)
            observed = result(value)
            if not isinstance(observed, NativeResult):
                thread = object_field(observed, 'thread')
                if (thread.get('id') != self.root.native_id or not isinstance(thread.get('cwd'), str)
                        or Path(thread['cwd']).resolve() != Path(self.root.settings['workspace']).resolve()):
                    raise ValueError('Native primary selection differs from this launch binding')
                if self.root.current_grants is not None:
                    try:
                        if thread.get('attachedToThreadId') is not None:
                            raise ValueError('An attached side conversation cannot preserve primary navigation grants')
                        policy = grant_policy(observed)
                        if requires_local_environment(self.version):
                            navigation_root(thread)
                        navigation_environments(thread, required=requires_local_environment(self.version),
                                                policy=policy, cwd=self.root.settings['workspace'])
                        if policy != self.root.grant_ceiling:
                            raise ValueError('Native primary permissions changed')
                    except ValueError:
                        self.root.invalidate_grants()
            return None
        correlated = response and identifier is not None and identifier in (self.primary.pending, self.primary.prompt_request)
        self.primary_frame = correlated or (native_id is not None and native_id == self.root.native_id)
        native_id = self.primary.incoming(value)
        if native_id is not None:
            if getattr(self.root, '_binding_connection', None) != self.connection_id:
                raise ValueError('Native binding response belongs to another connection')
            self.root.native_id, self.root.bound = self.primary.native_id, self.primary.bound
        if self.primary_frame:
            if self.primary.launch_refusal is not None:
                self.root.launch_refusal = self.primary.launch_refusal
            if self.owns_primary() or getattr(self.root, '_binding_connection', None) == self.connection_id:
                for key in ('prompt_request', 'prompt_submitted', 'prompt_error'):
                    setattr(self.root, key, getattr(self.primary, key))
        return native_id

    def primary_event(self, direction, value):
        if self.ended or not self.root.bound or self.owns_primary() is not True:
            return None
        from .queue_events import PrimaryEvents
        if not hasattr(self.root, '_queue_events'):
            self.root._queue_events = PrimaryEvents()
        return self.root._queue_events.observe(direction, value, self.root.native_id)

    def navigation(self, direction, value):
        return self.selection.event

    def navigation_done(self, event, result):
        self.selection.done(event, result)
        if self.turn_observations is not None:
            self.turn_observations.synchronize(self.root.native_id)
        if self.prompts is not None:
            self.prompts.synchronize()

    def relay_context(self, context):
        if callable(context.get('notify_turn_transitions')):
            from .turn_events import Observations
            startup = (self.root.settings.get('turn_task_digest')
                       if context.get('task_launch') is True or context.get('wake_prompt') is True else None)
            self.turn_observations = Observations(startup)
        from .prompts import Relay
        try:
            self.prompts = Relay(self, context)
        except (OSError, ValueError, TypeError):
            self.prompts = None  # Old runners keep their existing TUI without answer support.

    async def relay_run(self, send):
        if self.prompts is not None:
            await self.prompts.run(send)

    def relay_prompt_transitions(self):
        return self.prompts.take_transitions() if self.prompts is not None else None

    def relay_turn_transitions(self):
        if (self.turn_observations is not None and self.observes_primary(receipt_events.VERSIONS)
                and getattr(self.root, '_selection', None) is None):
            self.turn_observations.synchronize(self.root.native_id)
            return self.turn_observations.take()
        return None

    async def relay_before_send(self, value):
        if self.prompts is not None:
            await self.prompts.before_send(value)
        if (self.turn_observations is not None and self.observes_primary(receipt_events.VERSIONS)
                and getattr(self.root, '_selection', None) is None):
            self.turn_observations.synchronize(self.root.native_id)
            self.turn_observations.outgoing(value)

    def relay_claim(self, candidate):
        return self.prompts.claim(candidate) if self.prompts is not None else None

    def relay_sent(self, candidate, sent):
        if self.prompts is not None:
            self.prompts.sent(candidate, sent)

    async def relay_close(self):
        if self.prompts is not None:
            await self.prompts.close()

    def navigation_failed(self, event, reason=''):
        self.selection.failed(event)

    def after_bind(self, upstream_path):
        if (self.owns_primary() is True and self.root.bound
                and getattr(self.root, '_binding_connection', None) == self.connection_id):
            self.root.bind_grants(self.primary)
        return self.primary.after_bind(upstream_path)

    def usage(self, value):
        return self.root.usage(value) if self.primary_frame else None

    def observes_primary(self, releases):
        cli = self.root.settings.get('navigation_cli')
        return (not self.ended and self.root.bound is True and self.owns_primary() is True
                and self.root.launch_refusal is None and isinstance(cli, (list, tuple))
                and all(type(part) is int for part in cli) and tuple(cli) in releases
                and self.version == tuple(cli))

    def delivery_observation(self, value):
        if not self.observes_primary(receipt_events.VERSIONS):
            return None
        observed = receipt_events.observation(value, self.root.native_id)
        return {'kind': 'user_message', **observed} if observed is not None else None

    def closed(self):
        self.ended = True
        self.fork_request = self.side_id = self.initializing = None
        self.side_requests.clear()
        self.reselections.clear()
        self.primary.pending = self.primary.pending_method = self.primary.prompt_request = None
        if not self.root.bound and getattr(self.root, '_binding_connection', None) == self.connection_id:
            self.root._binding_connection = None
