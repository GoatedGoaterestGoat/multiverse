"""The conversation's stable tool identity, separate from its terminal launch."""
from pathlib import Path
import json

from ..types import AgentIdentitySpec


POLICY = AgentIdentitySpec('codex-agent-v1', 'CODEX_THREAD_ID', ('CODEX_HOME', 'CODEX_SQLITE_HOME'))
# These are core's generation-specific keys. Do not treat every MV2_ name as
# launch identity: validated plugins own settings under their MV2_<NAME> prefix.
# Child launches find their tmux server in the verified agent runtime. Keeping
# a socket here would freeze one launch's server choice in shared tools.
VOLATILE = frozenset({'MV2_LAUNCH_ID', 'MV2_CONTROL_SOCKET', 'MV2_TMUX_SOCKET'})
STABLE = frozenset({'MV2_IDENTITY_MODE', 'MV2_UNIVERSE', 'MV2_AGENT_ID', 'MV2_AGENT_DIR',
                    'MV2_CLI', 'MV2_PYTHON', 'MV2_SOURCE', 'PATH'})


def resume_notice(caller_environment, effective_environment):
    """Explain a caller override discarded by the saved native environment."""
    notices = []
    for key, label in (('CODEX_HOME', 'Codex home'), ('CODEX_SQLITE_HOME', 'Codex database home')):
        requested, saved = caller_environment.get(key), effective_environment.get(key)
        if not isinstance(requested, str) or not requested:
            continue
        if key == 'CODEX_SQLITE_HOME' and saved is None:
            notices.append(f'Kept its saved Codex database home unset; ignored {key}={json.dumps(requested)}.')
            continue
        if not isinstance(saved, str) or not saved:
            continue
        try:
            kept = Path(saved).expanduser().resolve()
            if Path(requested).expanduser().resolve() == kept:
                continue
        except (OSError, ValueError, RuntimeError):
            continue  # A diagnostic cannot claim an unverified storage choice.
        notices.append(f'Kept its saved {label} {json.dumps(str(kept))}; ignored {key}={json.dumps(requested)}.')
    return ' '.join(notices) or None


def storage_environment(context):
    from .storage import session_home
    # Core supplies HOME. Keep rendering partial contexts and relative explicit
    # paths compatible; candidate proof never falls back to this process's HOME.
    home = session_home(context.environment)
    if home is None:
        home = str(Path(context.environment.get('CODEX_HOME') or '~/.codex').expanduser().resolve())
    storage = {'CODEX_HOME': home}
    if context.environment.get('CODEX_SQLITE_HOME'):
        storage['CODEX_SQLITE_HOME'] = str(Path(context.environment['CODEX_SQLITE_HOME']).expanduser().resolve())
    return storage


def _storage_keys():
    # Resolve after adapter imports finish; keep the same source-owned union as
    # core's launch snapshot without treating foreign storage as Codex authority.
    from .. import BUILTINS
    return tuple(dict.fromkeys(key for adapter in BUILTINS.values()
                               for key in getattr(adapter, 'storage_env', ())))


def _session_storage_keys(selected):
    declared = _storage_keys()
    if selected is None:
        return declared  # Existing callers describe a complete selection.
    if not isinstance(selected, (tuple, list)) or any(key not in declared for key in selected):
        raise ValueError('Native storage keys must name declared harness storage variables')
    # Foreign-key uncertainty never weakens this conversation's own identity.
    return tuple(dict.fromkeys([*POLICY.storage_env, *selected]))


def _foreign_storage(environment, selected):
    return {key: environment[key] for key in _session_storage_keys(selected)
            if key not in POLICY.storage_env and environment.get(key) is not None}


def bridge_tool_keys(environment, selected=None):
    """Required keys for read-only checks given core's effective storage values."""
    own = {'CODEX_HOME', 'CODEX_SQLITE_HOME'} if environment.get('CODEX_SQLITE_HOME') else {'CODEX_HOME'}
    return STABLE | own | _foreign_storage(environment, selected).keys()


def tool_environment(context):
    # Core resolves these paths once for the agent; never derive them from a
    # parent's ambient identity or duplicate core's CLI/interpreter discovery.
    env = {key: value for key, value in context.agent_environment.items() if key in STABLE}
    # Even an incomplete caller-supplied context must not look like an operator.
    env['MV2_IDENTITY_MODE'] = POLICY.mode
    env.update(_foreign_storage(context.environment, context.storage_keys))
    env.update(storage_environment(context))
    return env


def exclude_tool_environment(policy, extra):
    """Keep the person's filter representation while scrubbing inherited markers."""
    from ..types import LaunchRefused
    from .launch_flags import policy_lists
    policy_lists(policy)
    if 'filters' not in policy:
        return {**policy, 'exclude': list(dict.fromkeys([*policy.get('exclude', []), *extra]))}
    filters = dict(policy['filters'])
    folded = {key.lower(): value for key, value in filters.items()}
    for key in extra:
        if folded.get(key.lower()) == 'include':
            if key in policy.get('set', {}):
                continue  # The exact generated set replaces this inherited value.
            if not key.endswith('*'):
                raise LaunchRefused(f'Codex shell_environment_policy.filters includes reserved inherited variable {key}.')
            # Consecutive stars match the same names and leave the user's
            # independent post-set include pattern intact.
            while key.lower() in folded and folded[key.lower()] == 'include':
                key += '*'
        if key.lower() not in folded:
            filters[key] = 'exclude'
            folded[key.lower()] = 'exclude'
    return {**policy, 'filters': filters}


def session_environment(config, stable, storage_keys=None):
    """Native defaults cannot put launch identity back into shared tools."""
    from ..types import LaunchRefused
    from .launch_flags import prove_tool_identity
    policy = config.get('shell_environment_policy', {})
    try:
        prove_tool_identity(policy, stable, restored=True)
    except LaunchRefused as error:
        raise ValueError(str(error)) from None
    values = dict(policy.get('set', {}))
    storage = _session_storage_keys(storage_keys)
    for key in (*VOLATILE, *STABLE, *storage, 'CODEX_THREAD_ID'):
        values.pop(key, None)
    values.update(stable)
    config['shell_environment_policy'] = exclude_tool_environment({**policy, 'set': values},
                                                                  ('MV2_*', *storage))
    return config
