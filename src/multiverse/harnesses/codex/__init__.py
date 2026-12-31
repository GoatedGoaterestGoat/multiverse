"""Codex interactive CLI lifecycle and exact-thread native queue specifications."""
from pathlib import Path
import json
import shlex
from ..base import ConfiguredAdapter
from functools import partial
from dataclasses import replace
from collections.abc import Mapping

from ..types import (SessionHandle, Message, Executor, Capability, CommandSpec, NativeResult,
                     StartupRetrySpec, RpcSpec, SharedServiceSpec, RpcProxySpec, NativeEndpoint, ServiceIdentity, AttachmentSpec)
from .launch import launch_settings, tui_arguments, plain_arguments, name_session
from .protocol import (check_connection, send_message, get_delivery, stop_session, recovery_check,
                       RECOVERY_MAX_REQUESTS, continue_queued, CONTINUATION_MAX_REQUESTS)
from ..types import BridgeUnavailable, FollowUpSteerOutcome, LaunchRefused


class CodexAdapter(ConfiguredAdapter):
    package = Path(__file__).parent
    supports_bridge = True
    supports_launch_effort = True
    family = 'codex'
    resume_prompt_args = ('{task}',)
    storage_env = ('CODEX_HOME', 'CODEX_SQLITE_HOME')
    ask_snapshot_only = True
    plans_bootstrap = True

    def transcript_view(self, session, *, tip=None, reader=None):
        from .transcripts import view
        return view(session, tip=tip, reader=reader)

    def project_turn_event(self, session, view, transition, *, reader=None):
        from .transcripts import project_turn_event
        return project_turn_event(session, view, transition, reader=reader)

    def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
        from .transcripts import bodies
        return bodies(session, view, indexes, max_bytes=max_bytes, reader=reader)

    def transcript_readable(self, session, *, reader=None):
        from .transcripts import readable
        return readable(session, reader=reader)

    def normalization_options(self, *, environment):
        from .normalization.provider import options
        return options()

    def to_normalized(self, request, *, reader=None):
        from .normalization.provider import to_normalized
        return to_normalized(request, reader=reader)

    def normalize_incremental(self, request, *, reader=None):
        from .normalization.incremental import normalize
        return normalize(request, reader=reader)

    def from_normalized(self, request):
        from .normalization.provider import from_normalized
        return from_normalized(request)

    def models(self, *, environment):
        from .models import catalog
        return catalog(environment)

    def model_names(self, *, environment):
        from .models import names
        return names(environment)

    def check_model(self, model, *, effort=None, environment):
        from .models import check
        return check(model, effort, environment)

    def run_options(self, *, environment):
        from .run import options
        return options(self.spec, environment)

    def run_plan(self, request, *, environment, run):
        from .run import plan
        return plan(self.spec, request, source=environment, directory=run)

    def ask(self, session, question, executor):
        from .ask import AskRequest, AskUnavailable, snapshot
        from .run import catalogue, model_info
        from ..types import RunFailure

        def prepare():
            captured = snapshot(self, session)
            instructions = captured.base_instructions
            if instructions is None:
                info, _ = model_info(captured.model, captured.effort)
                instructions = (info.get('model_messages') or {}).get('instructions_template')
                if instructions is None:
                    instructions = catalogue()['default_instructions']
            return AskRequest(messages=captured.messages, prompt=question, system=instructions,
                              model=captured.model, effort=captured.effort)
        try:
            reply = executor.run_once(self, session, prepare)
            return NativeResult('ok', 'Answered from a private copy; nothing was added to the agent conversation',
                                {'answer': reply.text, 'usage': dict(reply.usage), 'model': reply.model,
                                 'lost': list(reply.lost)})
        except AskUnavailable as error:
            return NativeResult('unavailable', str(error), code=error.code)
        except RunFailure as error:
            code = error.code or ('timeout' if error.kind == 'timeout' else 'failed')
            return NativeResult('unavailable' if error.kind in ('unavailable', 'invalid_request') else 'error',
                                error.reason, code=code)

    def session_home(self, environment):
        from .storage import session_home
        return session_home(environment)

    def session_storage_evidence(self, session, home):
        from .storage import session_storage_evidence
        return session_storage_evidence(session, home)

    def navigation_target(self, session, target):
        """Require the same exact recorded-home proof as earlier-generation transcript reads."""
        from .transcripts import view
        from ..types import normalize_session_id
        import time
        if not isinstance(session.home, str) or not Path(session.home).is_absolute():
            return NativeResult('unavailable', 'Conversation navigation requires an explicit recorded Codex home')
        deadline = time.monotonic() + 30
        class ReadBudget:
            def check(self):
                if time.monotonic() >= deadline:
                    raise TimeoutError('Saved conversation metadata could not be checked within 30 seconds')
        try:
            observed = view(replace(session, native_id=normalize_session_id(target)), reader=ReadBudget()).source
        except (OSError, ValueError) as error:
            return NativeResult('unavailable', f'Saved conversation cannot be verified: {error}')
        if observed.state != 'supported':
            return NativeResult('unavailable', observed.reason or 'The saved conversation rollout is missing, unreadable or unsupported in its recorded Codex home')
        return NativeResult('ok')

    def agent_identity_policy(self):
        from .identity import POLICY
        return POLICY

    def allow_recorded_launch(self, session):
        return isinstance(session.native_mode, Mapping) and session.native_mode.get('mode') == 'bridge'

    def resume_notice(self, session, caller_environment, effective_environment):
        from .identity import resume_notice
        return resume_notice(caller_environment, effective_environment)

    def agent_identity_problem(self, session, environment):
        if (environment.get('MV2_IDENTITY_MODE') is None and environment.get('MV2_LAUNCH_ID')
                and environment.get('CODEX_THREAD_ID') and environment.get('MV2_AGENT_ID') == session.agent_id
                and (session.native_mode or {}).get('mode') == 'bridge'):
            return ('This Codex conversation has an unverified cached tool identity. Use the current mv2 '
                    "installation and inspect this agent's saved launch records. Codex can retain an idle "
                    'conversation after its last client leaves; restarting the frontend does not guarantee fresh tool settings.')
        return None

    def supports_launch_refusal(self, cli_version):
        from .refusal import supports_plain_refusal
        return supports_plain_refusal(cli_version)

    def startup_retryable(self, snapshot):
        from .launch import startup_retryable
        return startup_retryable(snapshot)

    def launch_refusal(self, evidence):
        from .refusal import plain_refusal
        return plain_refusal(evidence)

    def launch_started(self, evidence):
        from .refusal import plain_started
        return plain_started(evidence)

    def display_pane(self, text):
        """The live pane without Codex's composer and what is under it (pane.py)."""
        from .pane import display
        return display(text)

    def _flags(self, context):
        from .launch_flags import launch_flags
        return launch_flags(self.launch_arguments(context.mode), context.mode, context.values['workspace'],
                            values={**context.values, 'model': context.model or ''},
                            definition=context.check.definition if context.check else None)

    def _checked_flags(self, check):
        from .launch_flags import launch_flags
        workspace = str(check.workspace)
        # Doctor cannot render an agent path or socket for an unbound check.
        # Retain known placeholder spelling where no launch value exists yet.
        class Values(dict):
            def __missing__(self, key):
                return '{' + key + '}'
        values = Values(workspace=workspace, model=check.model or '')
        values.update(check.values)
        return launch_flags(self.launch_arguments(check.mode), check.mode, workspace,
                            values=values, definition=check.definition)

    def select_launch_options(self, check, *, explicit_model, explicit_effort):
        flags = self._checked_flags(check)
        if explicit_effort == 'default' and 'effort' in flags.selections:
            raise LaunchRefused('Codex --effort default conflicts with a configured model_reasoning_effort. '
                                'Remove the raw override to use Codex’s default.')
        model, effort = flags.apply_selection(explicit_model, None if explicit_effort == 'default' else explicit_effort)
        return model or check.model, effort or check.effort

    def validate_launch(self, check):
        from .launch_flags import prove_tool_identity
        from .identity import STABLE, VOLATILE, bridge_tool_keys
        flags = self._checked_flags(check)
        policy = flags.shell
        self._validate_tool_settings(policy)
        setting = getattr(self, 'settings', {}).get('inbox_bridge')
        if setting is False and check.operation == 'queue-wake':
            raise LaunchRefused('Queued wake delivery requires its native bridge')
        requires_bridge = setting is True or check.operation == 'queue-wake'
        plain_error = None
        if not requires_bridge:
            plain_keys = (STABLE - {'MV2_IDENTITY_MODE'}) | VOLATILE | {'MV2_RUN_DIR'}
            if check.environment.get('HOME') is not None:
                plain_keys |= {'HOME'}
            try:
                prove_tool_identity(policy, plain_keys, restored=True)
                return
            except LaunchRefused as error:
                if setting is False:
                    raise
                plain_error = error
        try:
            self._bridge_preflight(flags, check.environment)
            prove_tool_identity(policy, bridge_tool_keys(check.environment, getattr(check, 'storage_keys', None)), restored=True)
        except (BridgeUnavailable, LaunchRefused) as error:
            raise LaunchRefused(str(plain_error or error)) from None

    def _validate_tool_settings(self, policy):
        from .launch_flags import policy_lists
        from ..launch_config import managed_environment
        policy_lists(policy)
        for key in policy.get('set', {}):
            if managed_environment(key, storage=self.storage_env):
                raise LaunchRefused(f'Codex shell_environment_policy.set cannot replace {key}.')

    def _base_command(self, context, flags):
        from .launch_flags import APPROVALS
        from .plugins import codex_version, toml_value
        model, effort = flags.apply_selection(context.model, context.effort)
        recipe = self.launch_arguments(context.mode).recipe
        options = [*flags.options]
        if 'sandbox' in flags.selections:
            options.extend(('--sandbox', flags.selections['sandbox']))
        if 'approval' in flags.selections:
            approval = flags.selections['approval']
            if approval in APPROVALS:
                options.extend(('--ask-for-approval', approval))
            else:
                options.extend(('-c', 'approval_policy=' + toml_value(approval)))
        own_root = str(Path(context.values['agent_dir']).resolve())
        options += [item for root in flags.selections.get('roots', []) if root != own_root
                    for item in ('--add-dir', root)]
        # Config operands retain native literal-dot precedence. Format the
        # recipe exactly once, then add the already rendered user options.
        command = super()._launch_command(replace(context, model=model), recipe=recipe)
        argv = list(command.argv)
        self._validate_tool_settings(flags.shell)
        version = codex_version(argv[0], context.values['workspace'])
        position = argv.index('--') if '--' in argv else len(argv)
        if effort is not None:
            options.extend(('-c', 'model_reasoning_effort=' + json.dumps(effort)))
        options += flags.config_argv(version=version, omit=('developer_instructions',))
        argv[position:position] = options
        command = replace(command, argv=tuple(tui_arguments(argv)), attachment=AttachmentSpec(mouse=True))
        overrides = flags.effective_config()
        if effort is not None:
            overrides['model_reasoning_effort'] = effort
        if '--no-alt-screen' in options:
            overrides['tui.alternate_screen'] = 'never'
        inputs = {'config': overrides, 'instructions': flags.explicit.get('developer_instructions'),
                  'unset': getattr(self, 'settings', {}).get('unset_env', ()), 'shell': flags.shell}
        return command, inputs, version

    def _launch_command(self, context):
        flags = self._flags(context)
        command, inputs, version = self._base_command(context, flags)
        from .plugins import prepare, CHECKED_VERSION, version_text
        from .refusal import SCREEN_VERSIONS
        if version is not None and version not in SCREEN_VERSIONS:  # their screen checks and /btw stay on
            relation = 'older' if version < CHECKED_VERSION else 'newer'
            note = (f'Codex {version_text(version)} is {relation} than the checked release {version_text(CHECKED_VERSION)}; '
                    'mv2 startup screen checks are disabled. Native /btw requires a supported client and a supported daemon release.')
            command = replace(command, notices=(*command.notices, note))
        setting = getattr(self, 'settings', {}).get('inbox_bridge')
        policy = 'auto' if setting is None else 'required' if setting else 'plain'
        plain = None
        from . import resume_settings
        before = (resume_settings.previous(context, self.bootstrap)
                  if context.mode == 'resume' and setting is not False else (None, None))
        resume_guard = ('codex-shared-resume-refusal', self.name)
        if context.check and context.executor is None:
            context.check.cache.pop(resume_guard, None)
        queue_wake = context.check is not None and context.check.operation == 'queue-wake'
        additions = plain_error = None
        if setting is not True and not queue_wake:
            plain_context = replace(context, environment=context.plain_environment or context.environment)
            opt_out = []
            if setting is False:
                opt_out.append('settings.inbox_bridge=false')
            if '--no-daemon' in flags.options:
                opt_out.append('--no-daemon')
            connection_off = ' and '.join(opt_out) or None
            connection_lost = None if connection_off else 'an automatic fallback has no live connection'
            try:
                plain_base = self._plain_tool_policy(command, plain_context, inputs['shell'])
                additions = prepare(plain_context, plain_base, flags=inputs, cli=version, harness_name=self.name,
                                    connection_lost=connection_lost, connection_off=connection_off)
            except LaunchRefused as error:
                if setting is False:
                    raise
                plain_error = error
        if additions is not None:
            from .identity import storage_environment
            argv, removable = plain_arguments(plain_base.argv, self.launch_arguments(context.mode).recipe,
                                             context.values)
            sandbox = flags.selections.get('sandbox')
            full_access = (sandbox == 'danger-full-access'
                           or '--dangerously-bypass-approvals-and-sandbox' in flags.options)
            # 0.180.0 can refuse --add-dir before it applies resume permission overrides.
            # Full access already covers the generated root. Keep any root explicitly requested.
            if (removable and version == (0, 180, 0) and context.mode == 'resume' and full_access
                    and str(Path(context.values['agent_dir']).resolve()) not in flags.selections.get('roots', ())):
                plain_base = replace(plain_base, argv=tuple(argv))
                removable = False
            if sandbox == 'read-only' and removable:
                command_plain = replace(plain_base, argv=tuple(argv), notices=(*plain_base.notices,
                    self._read_only_notice(context)))
                removable = False
            else:
                command_plain = plain_base
            plain_command = additions.apply(command_plain)
            retry = None
            if removable:
                retry_argv = additions.apply(replace(plain_base, argv=tuple(argv))).argv
                retry = StartupRetrySpec(retry_argv, (*plain_command.notices, self._read_only_notice(context)))
            plain = replace(plain_command, startup_retry=retry,
                            environment={**plain_command.environment, **storage_environment(plain_context)},
                            native_mode={'policy': policy, 'mode': 'plain', 'fallback_reason': None})
        if setting is False:
            if queue_wake:
                raise LaunchRefused('Queued wake delivery requires its native bridge')
            return plain
        try:
            bridge = self._bridge_command(command, context, flags, inputs, cli_version=version, before=before[1])
        except BridgeUnavailable as error:
            pending = context.check.cache.get(resume_guard) if context.check else None
            if pending:
                raise LaunchRefused(pending) from None
            if plain is None:
                reason = f'{error}. Plain launch is also unavailable. {plain_error}' if plain_error else str(error)
                raise LaunchRefused(reason) from None
            return replace(plain, native_mode={**plain.native_mode, 'fallback_reason': str(error)})
        selection = {'policy': policy, 'mode': 'bridge', 'fallback_reason': None}
        if before[0]:
            selection[resume_settings.BASELINE] = before[0]
        settings = bridge.rpc_proxy.settings
        guard = settings.get('unconfirmed_resume') or (
            resume_settings.refusal(settings['resume_checks']) if settings.get('resume_checks') else None)
        if guard:
            if context.check and context.executor is None:
                context.check.cache[resume_guard] = guard
            plain = None
        return replace(bridge, native_mode=selection, fallback=plain if setting is None else None,
                       fallback_refusal=str(plain_error) if plain_error is not None else None)

    def _plain_tool_policy(self, command, context, policy):
        from .launch_flags import prove_tool_identity
        from .plugins import toml_value
        from ..launch_config import REQUIRED_ENV
        if not policy:
            return command
        # An explicit native policy can filter inherited input before set.
        # Put back only identity known to this launch, never arbitrary env.
        values = {key: value for key, value in context.environment.items() if key in REQUIRED_ENV}
        prove_tool_identity(policy, values, restored=True)
        if not values:
            return command
        argv = list(command.argv)
        index = argv.index('--') if '--' in argv else len(argv)
        argv[index:index] = [item for key, value in values.items() for item in (
            '-c', f'shell_environment_policy.set.{key}={toml_value(value)}')]
        return replace(command, argv=tuple(argv))

    def _read_only_notice(self, context):
        name = json.dumps(context.values['name'])
        directory = json.dumps(context.values['agent_dir'])
        return (f"Codex runs this folder read-only, so {name}'s agent folder ({directory}) is not writable. "
                "session-bind, report and inbox need approval to write there. They fail with approval policy never. "
                "To allow these commands, give the harness --sandbox workspace-write.")

    def _bridge_preflight(self, flags, environment):
        from .launch_flags import APPROVALS, WORKLOAD_ENV
        if '--no-daemon' in flags.options:
            raise BridgeUnavailable('Codex --no-daemon requests a plain launch')
        if any(environment.get(key) is not None for key in WORKLOAD_ENV):
            raise BridgeUnavailable('Codex workload identity cannot use the bridge’s remote endpoint')
        if 'approval' in flags.selections and flags.selections['approval'] not in APPROVALS:
            raise BridgeUnavailable('Codex bridge cannot map this native approval_policy. Use plain mode to keep it.')
        if {'--approve-for-me', '--profile', '--oss', '--local-provider', '--code-mode-host'} & set(flags.options):
            raise BridgeUnavailable('Codex bridge cannot map this native profile or provider override '
                                    'without changing the launch. Use compatible flags or select plain mode.')
        permission_keys = {'approvals_reviewer', 'default_permissions', 'permissions', 'network', 'sandbox_workspace_write'}
        for key in flags.explicit:
            if key.split('.')[0] in permission_keys and key != 'sandbox_workspace_write.writable_roots':
                raise BridgeUnavailable(f'Codex bridge cannot map explicit permission config {key!r} without changing grants; '
                                        'use plain mode or select an explicit sandbox and approval policy')

    def _bridge_command(self, command, context, flags, inputs, *, cli_version=None, before=None):
        from . import resume_settings
        environment = {**context.environment, **command.environment, **dict.fromkeys(command.unset_env)}
        try:
            self._bridge_preflight(flags, environment)
        except BridgeUnavailable as error:
            session = context.check.session if context.check else None
            if (context.mode == 'resume' and session and (session.native_mode or {}).get('mode') == 'bridge'
                    and '--no-daemon' not in flags.options):
                raise LaunchRefused(f'{error} Restore the previous shared settings or start a new conversation.') from None
            raise
        configured_roots = resume_settings.writable_roots(flags, context.values['workspace'], context.values['agent_dir'])
        retain_roots = False
        if context.mode == 'resume' and configured_roots is not None:
            retain_roots = resume_settings.retains_roots(before, configured_roots)
            if not retain_roots:
                reason = resume_settings.refusal([resume_settings.WRITABLE_ROOTS])
                if context.check and context.check.session:
                    raise LaunchRefused(reason)
                raise BridgeUnavailable(reason)
        from .launch import remote_arguments
        # Validate explicit grants before contacting the native service.
        remote_arguments(command.argv, context, retain_roots=retain_roots)
        native_settings = {}
        if context.executor:
            try:
                observed = context.executor.rpc(RpcSpec(context.endpoint.address,
                    partial(launch_settings, context.values['workspace'])))
            except (OSError, RuntimeError, ValueError) as error:
                raise BridgeUnavailable(f'Cannot prepare shared native session environment: {error}') from error
            if observed.state != 'ok':
                reason = f'Cannot isolate shared native session environment: {observed.reason}'
                if ('failed to resolve feature override precedence' in observed.reason
                        and 'No such file or directory' in observed.reason):
                    from .identity import storage_environment
                    home = storage_environment(context)['CODEX_HOME']
                    executable = self.spec['spawn'][0]
                    if '/' in executable and not Path(executable).is_absolute():
                        executable = str((Path(context.values['workspace']) / executable).resolve())
                    restart = (f'cd {shlex.quote(str(Path.home().resolve()))} && '
                               f'CODEX_HOME={shlex.quote(home)} {shlex.quote(executable)} app-server daemon restart')
                    reason += ('; the shared daemon may have a deleted working directory. '
                               f'Only when other Codex work is idle, explicitly run `{restart}`, then retry resume. '
                               'mv2 does not restart shared daemons.')
                raise BridgeUnavailable(reason)
            native_settings = observed.value
        from .identity import tool_environment, storage_environment
        stable = tool_environment(context)
        storage = storage_environment(context)
        tool_context = replace(context, environment={
            **{key: value for key, value in context.environment.items() if not key.startswith('MV2_')}, **stable})
        from .plugins import prepare, merge_config, config_tree, toml_value
        from .launch_flags import prove_tool_identity
        bridge_inputs = {**inputs, 'binding_bootstrap': self.bootstrap}
        daemon_version = native_settings.get('daemon_version')
        additions = prepare(tool_context, command, flags=bridge_inputs, cli=cli_version, bridge=True,
                            daemon=daemon_version, final=context.executor is not None, harness_name=self.name)
        command = additions.apply(command)
        rpc_mcp = set()
        if context.mode == 'spawn' and cli_version == daemon_version and cli_version in ((0, 177, 4), (0, 180, 0)):
            # This TUI's LaunchOverrides omits mcp_servers. The final plan
            # supplies these exact operands through the initial thread/start.
            rpc_mcp = {f'{key}={toml_value(value)}'
                       for config in (additions.defaults, inputs['config']) for key, value in config.items()
                       if key.split('.', 1)[0] == 'mcp_servers'}
        argv, bootstrap, roots, permissions = remote_arguments(
            command.argv, context, retain_roots=retain_roots, rpc_mcp=rpc_mcp)
        # Bridge registration is the generation-owned relay's job. Cached old
        # bootstrap instructions are handled by core's already-bound verifier.
        position = argv.index('--') if '--' in argv else len(argv)
        workspace_policy = native_settings.get('workspace_policy', {})
        options = ['--remote', 'unix://' + context.values['control_socket'] if context.endpoint else 'unix://']
        roots = list(dict.fromkeys([*native_settings.get('writable_roots', []), *roots]))
        from .turn_events import task_digest
        user_config = additions.user_config
        user_config.pop('shell_environment_policy', None)
        user_config.pop('developer_instructions', None)
        if retain_roots:
            user_config.pop('sandbox_workspace_write', None)
        argv[position:position] = options
        native_policy = native_settings.get('shell_policy', {'exclude': native_settings['exclude']}
                                             if native_settings.get('exclude') else {})
        snapshot = resume_settings.requested(argv,
            config_tree(inputs['config'].items()), additions.session_config,
            inputs['shell'], command.environment, permissions, instructions=additions.instructions,
            extra_flags=tuple(flag for flag in ('--search', '--dangerously-bypass-hook-trust') if flag in flags.options),
            writable_roots=configured_roots, unset_env=command.unset_env, native_shell=native_policy)
        resume_checks = {}
        unconfirmed = None
        if context.mode == 'resume' and context.check and context.check.session:
            visible = {'model'} if context.model or 'model' in flags.selections else set()
            visible.update(inputs['config'])
            try:
                resume_checks = resume_settings.checks(before, snapshot, explicitly_requested=visible)
            except LaunchRefused as error:
                # Early plugin eligibility knows the executable only. The
                # connected pass has the daemon's exact projected settings.
                if context.executor is not None:
                    raise
                unconfirmed = str(error)
        policy = merge_config(native_policy, inputs['shell'])
        try:
            prove_tool_identity(policy, stable, restored=True)
        except LaunchRefused as error:
            # An incapable bridge does not authorize a plain wake with the
            # unconfirmed settings. Check this before offering a fallback.
            if unconfirmed or resume_checks:
                raise LaunchRefused(unconfirmed or resume_settings.refusal(resume_checks)) from None
            raise BridgeUnavailable(str(error)) from None
        from .identity import exclude_tool_environment
        policy = exclude_tool_environment(policy, command.unset_env)
        tool_set = {**command.environment, **policy.get('set', {})}
        policy = {**policy, 'set': tool_set}
        session_config = merge_config(additions.session_config, {'shell_environment_policy': policy})
        notices = command.notices
        if context.mode == 'resume':
            notices = (*notices, 'Codex does not confirm that it reapplied mv2 startup text or unchanged launch settings '
                       'on shared resume.')
            if before is None and context.check and context.check.session and context.check.session.launch_id:
                notices = (*notices, 'Prior Codex launch settings are unavailable for comparison.')
        return CommandSpec(tuple(argv), command.unset_env, notices=notices,
                           environment=command.environment, plugins=command.plugins,
                           agent_identity=self.agent_identity_policy(),
                           attachment=AttachmentSpec('service', 'binding', 'idle-existing-service', True, True),
                           control_endpoint=NativeEndpoint('unix-websocket', context.values['control_socket']),
                           rpc_proxy=RpcProxySpec(context.values['control_socket'],
                               context.endpoint.address if context.endpoint else '',
                               {'bootstrap': bootstrap, 'roots': roots, 'workspace_policy': workspace_policy,
                                'workspace': context.values['workspace'],
                                'name': context.values['name'],
                                'resume_permissions': permissions,
                                'plugin_config': session_config,
                                'agent_environment': stable,
                                'storage_keys': context.storage_keys,
                                'plugin_mcp_environment': additions.mcp_environment,
                                'plugin_user_config': user_config,
                                'requested_settings': snapshot,
                                **({'resume_checks': resume_checks} if resume_checks else {}),
                                **({'unconfirmed_resume': unconfirmed} if unconfirmed else {}),
                                'navigation_cli': cli_version,
                                'turn_task_digest': task_digest(context.values.get('task')),
                                'navigation_home': storage['CODEX_HOME'],
                                'native_id': context.values.get('session_id') if context.mode == 'resume' else None},
                               binds_session=True, post_bind_notice=True),
                           shared_service=SharedServiceSpec(
                               (self.spec['spawn'][0], 'app-server', 'daemon', 'start'), 'socketPath', ('cliVersion', 'appServerVersion'),
                               storage,
                               required_cli_flags=('--remote',), cwd=str(Path.home().resolve()),
                               require_matching_versions=False,
                               identity=ServiceIdentity('codex', storage)))

    def launch_proxy(self, settings):
        from .launch import LaunchProtocol
        return LaunchProtocol(settings)

    def attachment_recovery(self, session):
        if (not session.attachment or session.attachment.recovery != 'idle-existing-service'
                or not session.service or session.service.identity.provider != 'codex'
                or session.endpoint != session.service.endpoint
                or session.endpoint.transport != 'unix-websocket' or not session.native_id):
            return None
        return RpcSpec(session.endpoint.address, partial(recovery_check, session), max_requests=RECOVERY_MAX_REQUESTS)

    def retained_usage(self, session, runtime):
        from .usage import last_measurement
        return last_measurement(runtime, session.native_id)

    def spawn(self, context):
        return super().spawn(context)

    def status_watch(self, session):
        """Optional passive stream: core runs the plan and owns its lifetime."""
        if (not self._uses_bridge(session) or not session.native_id
                or not session.endpoint or session.endpoint.transport != 'unix-websocket'):
            return None
        from .status import snapshot, notification
        return (RpcSpec(session.endpoint.address, partial(snapshot, session), max_requests=2),
                partial(notification, session))

    def stop(self, session, executor):
        if not session.endpoint:
            return super().stop(session, executor)
        if not session.native_id:
            return NativeResult('unavailable', 'Bind the exact native session ID before stopping shared-server work')
        return executor.rpc(RpcSpec(session.endpoint.address, partial(stop_session, session), max_requests=140))

    def _rename_capability(self, session):
        relay = session.native_relay or {}
        if (not self._uses_bridge(session) or session.state != 'running' or not session.launch_id
                or not session.native_id or not session.endpoint or session.endpoint.transport != 'unix-websocket'
                or relay.get('state') != 'ready'):
            return Capability('unavailable', 'Live Codex renaming requires a running, bound bridge.')
        if relay.get('post_bind_done') is not True:
            return Capability('unavailable', 'The Codex launch has no confirmed initial naming result.')
        return Capability('supported', mechanism='thread/name/set')

    def rename_session(self, session: SessionHandle, name: str, executor: Executor) -> NativeResult:
        support = self._rename_capability(session)
        if support.state != 'supported':
            return NativeResult('unavailable', support.reason)
        try:
            return executor.rpc(RpcSpec(session.endpoint.address, partial(name_session, session.native_id, name),
                                        max_requests=2), timeout=3)
        except (OSError, RuntimeError, ValueError) as error:
            return NativeResult('error', str(error))

    def capabilities(self, session: SessionHandle, executor: Executor | None = None) -> dict[str, Capability]:
        result = super().capabilities(session, executor)
        from .prompts import supported
        result['answer'] = (Capability('supported', mechanism='codex-terminal-relay') if supported(session) else
                            Capability('unavailable', 'Waiting prompts need a live prompt relay on matching checked Codex CLI and daemon releases; resume with it'))
        from .queued import available
        result['queued'] = (Capability('supported', mechanism='codex-after-turn-queue') if available(session) else
                            Capability('unavailable', 'No verified Codex queue on matching checked CLI and daemon releases'))
        result['ask'] = (Capability('supported', mechanism='private-codex-copy')
                         if session.native_id and session.home and session.session_file else
                         Capability('unavailable', 'No recorded Codex conversation and home'))
        selection = session.native_mode
        if selection:
            reason = f'Native mode: {selection["mode"]} ({selection["policy"]})'
            if selection.get('fallback_reason'):
                reason += '; fallback: ' + selection['fallback_reason']
        else:
            setting = self.settings.get('inbox_bridge')
            reason = ('Native mode: auto; selected at each spawn/resume' if setting is None else
                      'Native mode: bridge required' if setting else 'Native mode: plain (explicit opt-out)')
        if session.native_versions:
            versions = session.native_versions
            reason += f'; CLI {versions["cli"]}, daemon {versions["daemon"]}'
            if versions['cli'] != versions['daemon']:
                reason += ' (versions differ; launch requires native protocol validation)'
        for operation in ('spawn', 'resume'):
            result[operation] = replace(result[operation], reason=reason)
        result['session_name'] = (Capability('supported', mechanism='thread/name/set')
            if self._uses_bridge(session) else Capability(
                'unavailable', 'Codex CLI has no name flag. ' + reason))
        result['rename'] = self._rename_capability(session)
        available = (session.state == 'running' and session.native_id and session.endpoint
                     and session.endpoint.transport == 'unix-websocket')
        support = Capability('unavailable', 'No running Codex app-server session. ' + reason, required=True)
        if available:
            support = Capability('unavailable', 'Native API has not been checked', required=True)
            if executor:
                try:
                    observed = executor.rpc(RpcSpec(session.endpoint.address, partial(check_connection, session)), timeout=5)
                    support = Capability('supported' if observed.state == 'ok' else 'error' if observed.state == 'unknown' else observed.state,
                                         observed.reason, 'codex-app-server', required=True)
                except Exception as error:
                    support = Capability('error', str(error), required=True)
        result['send_steer'] = result['send_follow_up'] = support
        result['get_delivery'] = replace(support, required=False)
        if session.endpoint:
            result['stop'] = replace(support, required=False)
        if session.native_relay and session.native_relay.get('state') == 'lost':
            result['send_steer'] = result['send_follow_up'] = Capability(
                'unavailable', session.native_relay['reason'], required=True)
        if self._plain_delivery(session) and self.settings.get('inbox_bridge') is False:
            result['send_steer'] = result['send_follow_up'] = replace(result['send_steer'], mechanism='launch-only')
        if self._uses_bridge(session) and session.native_id and session.session_file:
            result['get_usage'] = Capability('supported', mechanism='codex-app-server-context')
        elif self.get_usage(session).state == 'ok':
            result['get_usage'] = Capability('supported', 'Last known context from an earlier bridge reading',
                                             mechanism='codex-app-server-context')
        return result

    def waiting_prompts(self, session, executor):
        from .prompts import catalog
        executor.check_session()
        return catalog(session)

    def queued_prompts(self, session, executor):
        from .queued import report
        return report(session, executor)

    def answer_prompt(self, session, answer, executor):
        from .prompts import submit
        return submit(session, answer, executor)

    def prompt_outcome(self, session, answer, executor):
        from .prompts import outcome
        return outcome(session, answer)

    def get_usage(self, session, executor=None):
        from .usage import measured
        bridge = self._uses_bridge(session)
        result = measured(session, bridge=bridge)
        if result.state != 'ok' and not bridge:
            return NativeResult('unavailable', 'Codex context reporting requires inbox_bridge; no saved reading')
        return result

    def _uses_bridge(self, session):
        if session.native_mode:
            return session.native_mode.get('mode') == 'bridge'
        # Existing launches have no selection metadata. Their endpoint remains
        # authoritative; a configured-only strict profile still declares support.
        return bool((session.endpoint and session.endpoint.transport == 'unix-websocket') or
                    (not session.launch_id and self.settings.get('inbox_bridge') is True))

    def _plain_delivery(self, session):
        if session.native_mode:
            return session.native_mode.get('mode') == 'plain'
        return not session.endpoint and self.settings.get('inbox_bridge') is False

    def get_delivery(self, session, message_id, executor):
        if not session.native_id or not session.endpoint or session.endpoint.transport != 'unix-websocket':
            return NativeResult('unavailable', 'No Codex app-server endpoint')
        # Full turn items and pending inputs can exceed the small control default.
        return executor.rpc(RpcSpec(session.endpoint.address, partial(get_delivery, session, message_id),
                                    max_response_bytes=64 * 1024 * 1024))

    def continue_queued(self, session, accepted_receipts, executor):
        if (not isinstance(accepted_receipts, Mapping) or any(
                not isinstance(key, str) or not key or not isinstance(value, str) or not value
                for key, value in accepted_receipts.items())
                or len(set(accepted_receipts.values())) != len(accepted_receipts)):
            return NativeResult('error', 'Accepted native queue receipts must have unique nonempty IDs')
        from .queue_events import restart_claimed
        if not restart_claimed(session):
            return NativeResult('ok', 'No newly claimed message permits queue continuation', {'continued': False})
        if (not self._uses_bridge(session) or session.state != 'running' or not session.native_id
                or not session.endpoint or session.endpoint.transport != 'unix-websocket'
                or (session.native_relay and session.native_relay.get('state') == 'lost')):
            return NativeResult('unavailable', 'No running bound Codex bridge for queue continuation')
        return executor.rpc(RpcSpec(session.endpoint.address,
            partial(continue_queued, session, dict(accepted_receipts)), max_requests=CONTINUATION_MAX_REQUESTS), timeout=5)

    def follow_up_steer(self, session: SessionHandle, executor: Executor) -> str | FollowUpSteerOutcome | None:
        from .plugins import version_text
        from .protocol import FOLLOW_UP_STEER_VERSION, follow_up_steer_turn
        versions = session.native_versions or {}
        checked = version_text(FOLLOW_UP_STEER_VERSION)
        if (session.state != 'running' or session.status != 'working' or not session.native_id
                or not self._uses_bridge(session) or not session.endpoint or session.endpoint.transport != 'unix-websocket'
                or (session.native_relay or {}).get('state') != 'ready' or not session.home
                or not isinstance(versions, Mapping) or versions.get('cli') != checked or versions.get('daemon') != checked):
            return None
        try:
            result = executor.rpc(RpcSpec(session.endpoint.address, partial(follow_up_steer_turn, session),
                                          max_requests=3), timeout=2)
        except TimeoutError:
            return FollowUpSteerOutcome.TIMED_OUT
        return result.value if result.state == 'ok' or result.value is FollowUpSteerOutcome.TIMED_OUT else None

    def send(self, session: SessionHandle, message: Message, executor: Executor) -> NativeResult:
        if session.native_relay and session.native_relay.get('state') == 'lost':
            return NativeResult('unavailable', session.native_relay['reason'])
        mode = message.delivery
        if mode not in ('steer', 'follow-up'):
            return NativeResult('unavailable', f'Unknown delivery mode: {mode}')
        if not session.native_id or not session.endpoint or session.endpoint.transport != 'unix-websocket':
            # A legacy auto launch with no app-server metadata has no delivery path in this launch.
            # A recorded or required bridge with a missing endpoint is a connection failure instead.
            legacy_plain = (session.launch_id and session.state == 'running' and not session.native_mode and not session.endpoint
                            and not session.native_relay and not session.service
                            and self.settings.get('inbox_bridge') is None)
            value = ({'launch_only': True, 'final': self.settings.get('inbox_bridge') is False}
                     if self._plain_delivery(session) or legacy_plain else None)
            return NativeResult('unavailable', 'Native delivery requires a Codex app-server launch and bound session ID', value)
        if session.state != 'running':
            return NativeResult('unavailable', 'Native launch is still binding; retry after validation completes, or inspect runtime.json for a launch error')
        return executor.rpc(RpcSpec(session.endpoint.address, partial(send_message, session, message, mode)))
