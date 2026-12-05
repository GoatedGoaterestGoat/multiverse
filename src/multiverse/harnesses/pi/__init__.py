"""Pi interactive lifecycle with an opt-in, source-owned extension."""
from pathlib import Path
import json
import os
from dataclasses import replace
from functools import cache

from ...errors import WakeNeedsInbox
from ...plugins import harness
from ..base import ConfiguredAdapter
from ..types import SessionHandle, Message, Executor, Capability, NativeResult, NativeEndpoint
from ..types import LaunchRefused, normalize_session_id
from . import launch


# The bridge is opt-in for Pi and never falls back, so a plain Pi stays launch-only until its harness changes:
# a final refusal, so core advises no restart and may close its messages, as for a plain Claude or Codex.
LAUNCH_ONLY = "This agent is launch-only: its harness doesn't turn inbox_bridge on"


class PiAdapter(ConfiguredAdapter):
    package = Path(__file__).parent
    supports_bridge = True
    plans_bootstrap = True
    family = 'pi'
    resume_prompt_args = ('--', '{task}')
    # Pi's agent directory (settings, auth, extensions). Core records it at spawn, value or absence, and
    # replays it on resume, so a Pi child never takes the tmux server's. mv2 finds Pi's session by its file,
    # never through this directory, so settings.env may set it: spawn then records that value.
    storage_env = ('PI_CODING_AGENT_DIR',)
    settings_storage = True

    def _arguments(self, mode, values, environment, *, definition=None, model=None):
        definition = definition or Path(values.get('harness_dir', self.name)) / 'harness.json'
        return launch.arguments(self.launch_arguments(mode), mode, definition, values.get('workspace') or os.getcwd(),
                                values=values, expected_model=model, home=environment.get('HOME'))

    def select_launch_options(self, check, *, explicit_model, explicit_effort):
        if explicit_model:
            values = {**check.values, 'model': explicit_model}
        else:
            values = check.values
        options = self._arguments(check.mode, values, check.environment, definition=check.definition, model=explicit_model)
        return options.model or check.model, check.effort

    def validate_launch(self, check):
        # A generic doctor check has a harness default, not a model already selected for an agent.
        model = check.values.get('model', check.model) if 'name' in check.values else None
        values = {**check.values, 'model': model} if model else check.values
        self._arguments(check.mode, values, check.environment, definition=check.definition, model=model)
        self._validate_benchmark(check.definition)

    def _validate_benchmark(self, definition):
        if not launch.interactive_environment(self.environment):
            raise LaunchRefused(f'{definition}: settings.env: Remove PI_STARTUP_BENCHMARK to keep the Pi terminal running')

    def _launch_command(self, context):
        if context.mode == 'resume' and (context.resume_prompt or '').startswith('@'):
            reason = 'Pi reads a wake prompt beginning with @ as a file'
            if self.settings.get('inbox_bridge'):
                raise LaunchRefused(f'{reason}. Resume the agent, then retry delivery')
            raise WakeNeedsInbox(f'{reason}. Resume the agent and have it run mv2 inbox to read the saved message')
        if context.check is None:
            self._validate_benchmark(Path(context.values.get('harness_dir', self.name)) / 'harness.json')
        options = self._arguments(context.mode, context.values, context.environment, model=context.model)
        model = context.model or options.model
        values = {**context.values, 'model': model or ''}
        # Render the managed recipe separately. A native option can consume a literal "--" as its value.
        command = super()._launch_command(replace(context, model=model, values=values),
                                          recipe=self.launch_arguments(context.mode).recipe)
        return replace(command, argv=(command.argv[0], *(arg.format_map(values) for arg in options.extra),
                                      *command.argv[1:]))

    @staticmethod
    def _bootstrap_file(context):
        if context.bootstrap_for is None:
            return context
        directory = Path(context.values['bootstrap_file']).parent
        return replace(context, values={**context.values, 'bootstrap_file': str(directory / launch.BOOTSTRAP_FILE)})

    def spawn(self, context):
        context = self._bootstrap_file(context)
        return self._with_extension(super().spawn(context), replace(context, mode='spawn'))

    def resume(self, session, context):
        context = self._bootstrap_file(context)
        command = super().resume(session, context)
        where = f'Pi session file {json.dumps(str(session.session_file))}'
        try:
            with Path(session.session_file).open() as handle:
                line = handle.readline(65536)
        except OSError as error:
            raise ValueError(f'Cannot read the {where}: {error.strerror or error}; restore read access before resuming') from None
        except ValueError:
            line = ''  # not text
        try:
            header = json.loads(line)
        except ValueError:
            header = None
        if not isinstance(header, dict) or header.get('type') != 'session':
            raise ValueError(f'The {where} does not start with a Pi session header; restore the file before resuming')
        try:
            native = normalize_session_id(header.get('id'))
        except ValueError:
            raise ValueError(f'The {where} has no valid session id in its header; restore the file before resuming') from None
        if session.native_id is not None and normalize_session_id(session.native_id) != native:
            raise ValueError(f"The {where} belongs to a different native session; restore this agent's own session file")
        if cwd := header.get('cwd'):
            if not isinstance(cwd, str):
                raise LaunchRefused(f'The {where} has an invalid workspace in its header. Restore the original session file')
            if Path(cwd).resolve() != Path(session.workspace).resolve():
                raise LaunchRefused(f'The {where} names workspace {json.dumps(cwd)}, but the agent uses '
                                    f'{json.dumps(session.workspace)}. If the workspace moved, restore its old path '
                                    'or link it to the new one. For a different workspace, spawn a new agent')
        values = {**context.values, 'workspace': session.workspace, 'session_file': session.session_file,
                  'session_id': native}
        return self._with_extension(command, replace(context, mode='resume', values=values))

    def resume_notice(self, session, caller_environment, effective_environment):
        """A shell PI_CODING_AGENT_DIR the resume replaced with the recorded value, named as Claude and Codex name
        theirs; None when the shell sets none or the same directory."""
        key = self.storage_env[0]
        requested = (caller_environment or {}).get(key)
        if not isinstance(requested, str) or not requested:
            return None
        recorded = (effective_environment or {}).get(key)
        if isinstance(recorded, str) and (requested == recorded or recorded and os.path.isabs(requested)
                                          and os.path.isabs(recorded)
                                          and os.path.realpath(requested) == os.path.realpath(recorded)):
            return None
        kept = json.dumps(recorded) if isinstance(recorded, str) else 'unset'
        return f'Kept its recorded {key} {kept}; ignored {key}={json.dumps(requested)}.'

    def _with_extension(self, command, context):
        bridge = bool(self.settings.get('inbox_bridge'))
        bridge_path = str((self.package / 'extension.ts').resolve())
        environment = context.environment
        options = self._arguments(context.mode, context.values, environment, model=context.model)
        workspace = context.values.get('workspace') or os.getcwd()
        protected = {launch.local_path(path, workspace, environment.get('HOME')) for path in options.extensions}
        if bridge:
            protected.add(bridge_path)
        unsets = self.settings.get('unset_env', ())
        checked_offers = {}

        # The plugin planner can import harness types before it has defined LaunchChecks.
        class Checks(harness.LaunchChecks):
            reserved = frozenset((*unsets, 'PI_STARTUP_BENCHMARK'))
            connection_usual = False
            connection_off = 'settings.inbox_bridge = false' if self.settings.get('inbox_bridge') is False else None

            def check(self, offer):
                extensions = tuple(path for path in offer.pi_extensions if path not in protected)
                offered = replace(offer, pi_extensions=extensions)
                checked_offers[offered.name] = offered
                return offered

        @cache
        def version():
            return harness.version_of(command.argv[0])

        base_environment = command.environment
        plan = harness.plan_for(context, 'pi', self.name, version=version, bridge=bridge,
                                base_environment=base_environment, checks=Checks())
        paths = tuple(dict.fromkeys(plan.pi_extensions))
        prefix = ('--extension', bridge_path) if bridge else ()
        additions = tuple(word for path in paths for word in ('--extension', path))
        files = ({launch.BOOTSTRAP_FILE: context.bootstrap_parts().render(plan.omitted)}
                 if context.bootstrap_parts is not None else {})
        if context.bootstrap_for is not None and context.bootstrap_parts is None:
            files[launch.BOOTSTRAP_FILE] = context.with_bootstrap(plan.omitted).values['bootstrap']
        offers = {name: offer for name, offer in checked_offers.items()
                  if plan.plugins.get(name, {}).get('state') == 'loaded'}
        failure = (launch.failure_data(context, version(), paths, offers, protected, bridge=bridge)
                   if paths and offers else None)
        return replace(command,
            argv=(command.argv[0], *prefix, *additions, *command.argv[1:]),
            unset_env=tuple(dict.fromkeys((*command.unset_env, 'PI_STARTUP_BENCHMARK'))),
            control_endpoint=NativeEndpoint('unix-json', context.values['control_socket']) if bridge else None,
            environment=plan.environment, plugins=plan.record(), launch_files=files,
            startup_failure=failure)

    def startup_failure(self, snapshot, data):
        return launch.startup_failure(snapshot, data)

    def capabilities(self, session: SessionHandle, executor: Executor | None = None) -> dict[str, Capability]:
        result = super().capabilities(session, executor)
        result['session_name'] = Capability('supported', mechanism='--name')
        connected = (session.state == 'running' and session.bridge == 'pi-socket-v1'
                     and session.native_id and session.endpoint and session.endpoint.transport == 'unix-json')
        if connected:
            support = Capability('supported', mechanism='pi-socket-v1', required=True)
        elif not self.settings.get('inbox_bridge'):
            support = Capability('unavailable', LAUNCH_ONLY, mechanism='launch-only', required=True)
        else:
            support = Capability('unavailable', 'Pi extension socket has not registered for this launch', required=True)
        result['send_steer'] = result['send_follow_up'] = support
        result['get_delivery'] = replace(support, required=False, mechanism=None if not connected else support.mechanism)
        return result

    def get_delivery(self, session, message_id, executor):
        return executor.request(session, {'operation': 'get_delivery', 'message_id': message_id})

    def send(self, session: SessionHandle, message: Message, executor: Executor) -> NativeResult:
        mode = message.delivery
        if mode not in ('steer', 'follow-up'):
            return NativeResult('unavailable', f'Unknown delivery mode: {mode}')
        support = self.capabilities(session)['send_steer']
        if support.state != 'supported':
            if support.mechanism == 'launch-only':
                return NativeResult('unavailable', support.reason, {'launch_only': True, 'final': True})
            return NativeResult('unavailable', 'Pi extension socket is not registered')
        return executor.request(session, {'operation': 'send', 'message_id': message.id,
                                         'text': message.framed or message.text, 'mode': mode})
