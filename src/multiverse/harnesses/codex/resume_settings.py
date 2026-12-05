"""Compare requested Codex launch settings before input on a shared resume."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from ..launch_config import REQUIRED_ENV, SCRUBBED_ENV
from ..types import LaunchRefused
from .identity import _storage_keys
from .launch_flags import _resolved_path, policy_lists
from .plugins import config_tree, merge_config, overrides


VISIBLE = {
    'model': 'model', 'model_provider': 'modelProvider',
    'model_reasoning_effort': 'reasoningEffort', 'service_tier': 'serviceTier',
}
FRONTEND = {'tui', 'check_for_update_on_startup'}
GRANTS = {'approval_policy', 'sandbox_mode', 'approvals_reviewer', 'sandbox_workspace_write'}
VERIFIED_GRANTS = {'approval_policy': 'approvalPolicy', 'sandbox_mode': 'sandbox'}
BASELINE = 'codex_settings_from'
WRITABLE_ROOTS = 'sandbox_workspace_write.writable_roots'
SHELL_DEFAULTS = {'inherit': 'all', 'ignore_default_excludes': True, 'experimental_use_profile': False,
                  'exclude': [], 'include_only': []}


def _model(argv):
    model = None
    operands = iter(argv[1:])
    for flag in operands:
        if flag == '--':
            break
        if flag in ('--model', '-m'):
            model = next(operands, None)
        elif flag.startswith('--model='):
            model = flag.partition('=')[2]
        elif flag.startswith('-m') and not flag.startswith('--'):
            model = flag[2:].removeprefix('=')
    return model


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    return sha256(encoded.encode()).hexdigest()


def _shell_settings(policy):
    excludes, includes = policy_lists(policy)
    settings = {key: policy[key] for key in SHELL_DEFAULTS if key in policy}
    for key, patterns in (('exclude', excludes), ('include_only', includes)):
        if key in policy or 'filters' in policy:
            settings[key] = sorted({pattern.lower() for pattern in patterns})
    return settings


def requested(argv, user, defaults, shell, environment, grants, *, instructions='',
              extra_flags=(), writable_roots=None, unset_env=(), native_shell=None):
    """Fingerprint settings without storing instruction text or environment values."""
    config = merge_config({key: value for key, value in defaults.items() if key != 'mcp_servers'}, user)
    config.pop('shell_environment_policy', None)
    config.pop('developer_instructions', None)
    if (model := _model(argv)) is not None:
        config['model'] = model
    visible = {key: config.pop(key) for key in VISIBLE if isinstance(config.get(key), str)}
    visible.update({key: grants[field] for key, field in VERIFIED_GRANTS.items() if field in grants})
    opaque = {key: _digest(value) for key, value in config.items() if key not in FRONTEND | GRANTS}
    opaque.update({f'env.{key}': _digest(value) for key, value in {**environment, **shell.get('set', {})}.items()})
    policy = {key: _digest(value) for key, value in _shell_settings(shell).items()}
    native = {key: _digest(value) for key, value in _shell_settings(native_shell or {}).items()}
    # Core always scrubs parent identity and restores the saved storage scope.
    # The remaining exclusions are this harness's effective removal choices.
    unsets = set(unset_env) - SCRUBBED_ENV - {'HOME', *_storage_keys()}
    # NO_COLOR is removed by the built-in recipe unless the user overrides it.
    opaque.update({f'unset_env.{key}': _digest(True) for key in unsets - {'NO_COLOR'}})
    if 'NO_COLOR' not in unsets:
        opaque['unset_env.NO_COLOR'] = _digest(False)
    if extra_flags:
        opaque['native launch flags'] = _digest(extra_flags)
    if writable_roots is not None:
        opaque[WRITABLE_ROOTS] = _digest(writable_roots)
    if instructions.strip():
        opaque['developer_instructions'] = _digest(instructions.strip())
    return {'schema': 2, 'opaque': opaque, 'visible': visible, 'shell': policy, 'native_shell': native}


def writable_roots(flags, workspace, agent_dir):
    roots = flags.explicit.get(WRITABLE_ROOTS, [])
    if not isinstance(roots, list) or not all(isinstance(root, str) for root in roots):
        raise LaunchRefused('Codex writable roots must be an array of paths.')
    paths = {*flags.selections.get('roots', ()), *(_resolved_path(workspace, root, 'config', WRITABLE_ROOTS)
                                                   for root in roots)}
    resolved = sorted(paths - {str(Path(agent_dir).resolve())})
    return resolved if resolved or WRITABLE_ROOTS in flags.explicit else None


def retains_roots(before, roots):
    return bool(before and before['opaque'].get(WRITABLE_ROOTS) == _digest(roots))


def _saved_bootstrap(directory, launch):
    """Read only the exact launch's generated text when decoding an old request."""
    from ...runtime.launch_files import _open_launch_root
    root = _open_launch_root(directory / 'launches' / launch, agent_dir=directory)
    try:
        fd = os.open('bootstrap.md', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            limit = 1024 * 1024
            data = stream.read(limit + 1)
            return data.decode() if len(data) <= limit else None
    finally:
        os.close(root)


def _legacy(request, relay, binder, generated, workspace):
    """Reuse the pre-existing launch record when the explicit snapshot is absent."""
    argv = request.get('argv')
    if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
        return None
    pairs = list(overrides(argv[1:]))
    native_shell = {}
    if relay:
        # Old bridges appended a synthesized exclusion after the original
        # explicit options, even when those included a separate exclude list.
        key = 'shell_environment_policy.exclude'
        for index in range(len(pairs) - 1, -1, -1):
            path, value = pairs[index]
            if path == key:
                if isinstance(value, list) and 'MV2_*' in value:
                    pairs.pop(index)
                    explicit = config_tree(pairs).get('shell_environment_policy', {}).get('exclude') or ()
                    unsets = request.get('unset_env', ('NO_COLOR',))
                    generated_excludes = {*explicit, 'MV2_*', *SCRUBBED_ENV, *unsets}
                    native_shell['exclude'] = [pattern for pattern in value if pattern not in generated_excludes]
                break
    cli = config_tree(pairs)
    defaults = relay.get('plugin_config') or {}
    if isinstance(cli.get('mcp_servers'), dict) and isinstance(defaults.get('mcp_servers'), dict):
        # Plugin MCP activation is spawn-only. The old frontend argv also
        # carried these defaults, even when they belonged to the app server.
        servers = {key: value for key, value in cli.pop('mcp_servers').items()
                   if key not in defaults['mcp_servers']}
        if servers:
            cli['mcp_servers'] = servers
    user = merge_config(cli, relay.get('plugin_user_config') or {})
    bootstrap = relay.get('bootstrap', cli.get('developer_instructions'))
    instructions = ''
    if isinstance(generated, str) and isinstance(bootstrap, str):
        generated, bootstrap = generated.strip(), bootstrap.strip()
        without_binder = generated.removesuffix(binder.strip()).rstrip() if binder else generated
        if bootstrap not in (generated, without_binder):
            instructions = bootstrap
            for prefix in (generated, without_binder):
                if prefix and bootstrap.startswith(prefix + '\n\n'):
                    instructions = bootstrap.removeprefix(prefix).strip()
                    break
    default_shell = defaults.get('shell_environment_policy') or {}
    # Core adds launch identity and picked storage on top of command.env.
    # Neither captures a setting supplied by the person or the plugin.
    managed = REQUIRED_ENV | SCRUBBED_ENV | set(_storage_keys())
    environment = {key: value for key, value in {**(request.get('env') or {}),
        **(default_shell.get('set') or {})}.items() if key not in managed}
    shell = user.get('shell_environment_policy') or {}
    if shell.get('set'):
        shell = {**shell, 'set': {key: value for key, value in shell['set'].items() if key not in managed}}
    end = argv.index('--') if '--' in argv else len(argv)
    if relay:
        roots = set(relay.get('roots') or ()) - set((relay.get('workspace_policy') or {}).get('writable_roots') or ())
    else:
        # In plain mode mv2 passed both its own directory and the user's
        # roots as native argv. Retain only the person's declared roots.
        configured = list((cli.get('sandbox_workspace_write') or {}).get('writable_roots') or ())
        for index, token in enumerate(argv[1:end], start=1):
            if token == '--add-dir' and index + 1 < end:
                configured.append(argv[index + 1])
            elif token.startswith('--add-dir='):
                configured.append(token.partition('=')[2])
        roots = {_resolved_path(workspace, root, 'saved settings', WRITABLE_ROOTS) for root in configured}
    roots.discard((request.get('env') or {}).get('MV2_AGENT_DIR'))
    flags = tuple(flag for flag in ('--search', '--dangerously-bypass-hook-trust') if flag in argv[:end])
    snapshot = requested(argv, user, defaults, shell, environment, relay.get('resume_permissions') or {},
                         extra_flags=flags, writable_roots=sorted(roots) if roots else None,
                         unset_env=request.get('unset_env', ('NO_COLOR',)), instructions=instructions,
                         native_shell=native_shell)
    if generated is None and isinstance(bootstrap, str):
        # The old request alone cannot attribute developer text to mv2, its
        # plugins, or a user override. Use the first attributable snapshot.
        snapshot['unknown'] = ('developer_instructions',)
    return snapshot


def previous(context, binder):
    """Read only the last launch request for this agent or its carried comparison point."""
    from ...runtime.launch_files import read_request
    session = context.check.session if context.check else None
    if session is None or not session.launch_id:
        return None, None
    key = ('codex-resume-settings', session.launch_id)
    cache = context.check.cache
    if key not in cache:
        recorded = session.native_mode or {}
        relay = session.native_relay or {}
        # A failed preparatory launch may have replaced runtime.json without
        # ever accepting input. Keep the prior comparison point in that case.
        bound = relay.get('state') == 'ready' or relay.get('bound') is True
        launch = session.launch_id if bound else recorded.get(BASELINE) or session.launch_id
        directory = Path(context.values['agent_dir'])
        try:
            request = read_request(directory, launch)
            env = request.get('env') or {}
            if (env.get('MV2_AGENT_ID') != session.agent_id
                    or env.get('MV2_LAUNCH_ID') != launch
                    or ('MV2_UNIVERSE' in context.environment
                        and env.get('MV2_UNIVERSE') != context.environment['MV2_UNIVERSE'])):
                raise ValueError('Foreign launch settings')
            settings = (request.get('rpc_proxy') or {}).get('settings') or {}
            if settings and settings.get('workspace') != session.workspace:
                raise ValueError('Foreign launch workspace')
            home = settings.get('navigation_home') or env.get('CODEX_HOME')
            if home is None and isinstance(env.get('HOME'), str) and Path(env['HOME']).is_absolute():
                home = str(Path(env['HOME']) / '.codex')
            if session.home and home != session.home:
                raise ValueError('Foreign launch home')
            snapshot = settings.get('requested_settings')
            if (isinstance(snapshot, dict) and settings.get('native_id')
                    and launch == session.launch_id and not bound):
                raise ValueError('Launch did not establish its settings')
            if not isinstance(snapshot, dict) or snapshot.get('schema') != 2:
                try:
                    generated = _saved_bootstrap(directory, launch)
                except (OSError, UnicodeError):
                    generated = None
                snapshot = _legacy(request, settings, binder, generated, session.workspace)
            if (not isinstance(snapshot, dict) or snapshot.get('schema') != 2
                    or not isinstance(snapshot.get('opaque'), dict)
                    or not all(isinstance(snapshot.get(key), dict) for key in ('visible', 'shell', 'native_shell'))
                    or snapshot['shell'].keys() - SHELL_DEFAULTS.keys()):
                raise ValueError('Missing launch settings')
            cache[key] = launch, snapshot
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            cache[key] = None, None
    return cache[key]


def _changed(old, new):
    return sorted(key for key in old.keys() | new.keys() if old.get(key) != new.get(key))


def refusal(settings):
    names = ', '.join(key if re.fullmatch(r'[A-Za-z0-9_. -]{1,80}', key) else 'native config'
                      for key in settings)
    return (f'Codex cannot confirm changed launch settings: {names}. Restore the previous settings '
            'or start a new Codex conversation with the new settings.')


def checks(before, after, *, explicitly_requested=()):
    """Unobservable changes refuse before input. Validate observable changes on the bound reply."""
    opaque = ([key for key in _changed(before['opaque'], after['opaque']) if key not in before.get('unknown', ())]
              if before else [])
    if before:
        # Compare the effects of authored fields against each launch's
        # inherited policy. A change in a native-only field is not an mv2
        # launch setting change.
        old, new = before['shell'], after['shell']
        for field in sorted(old.keys() | new.keys()):
            default = _digest(SHELL_DEFAULTS[field])
            if old.get(field, before['native_shell'].get(field, default)) != new.get(
                    field, after['native_shell'].get(field, default)):
                opaque.append('shell_environment_policy.' + field)
    if WRITABLE_ROOTS in opaque and WRITABLE_ROOTS not in after['opaque']:
        opaque.remove(WRITABLE_ROOTS)  # With no override, Codex retains the saved grant.
    visible = (_changed(before['visible'], after['visible']) if before
               else sorted(set(explicitly_requested) & after['visible'].keys()))
    opaque.extend(key for key in visible if key not in after['visible'] and key not in VERIFIED_GRANTS)
    if opaque:
        raise LaunchRefused(refusal(opaque))
    return {key: after['visible'][key] for key in visible if key in VISIBLE and key in after['visible']}
