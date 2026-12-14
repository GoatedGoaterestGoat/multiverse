"""Checked interactive Codex argument and tool-policy inputs."""
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
import re
import tomllib

from ..types import LaunchRefused
from ...plugins.harness import ANSWER_DEPTH
from .plugins import config_tree, toml_value, _leaves

# Split the checked native grammar before rendering any task or session operand.
ALIASES = {'-a': '--ask-for-approval', '-c': '--config', '-C': '--cd', '-i': '--image',
           '-m': '--model', '-p': '--profile', '-s': '--sandbox',
           '--yolo': '--dangerously-bypass-approvals-and-sandbox', '--not-so-yolo': '--approve-for-me'}
VALUES = frozenset((*ALIASES.values(), '--enable', '--disable', '--remote', '--remote-auth-token-env',
                    '--local-provider', '--add-dir', '--code-mode-host')) - {
                        '--dangerously-bypass-approvals-and-sandbox', '--approve-for-me'}
SWITCHES = frozenset(('--all', '--include-non-interactive', '--oss', '--approve-for-me',
                      '--dangerously-bypass-approvals-and-sandbox', '--dangerously-bypass-hook-trust',
                      '--search', '--no-alt-screen', '--no-daemon', '--strict-config'))
SELECTORS = frozenset(('--last', '--worktree', '--print-startup-config', '--startup-sign-out',
                       '--help', '-h', '--version', '-V'))
NATIVE_CONFIG_FLAGS_SINCE = (0, 175, 0)
SANDBOXES = ('read-only', 'workspace-write', 'danger-full-access')
APPROVALS = ('on-request', 'never')
CONFIG_APPROVALS = (*APPROVALS, 'untrusted', 'on-failure')
GRANULAR_REQUIRED = frozenset(('sandbox_approval', 'rules', 'mcp_elicitations'))
GRANULAR_OPTIONAL = frozenset(('skill_approval', 'request_permissions'))
AUTH_ENV = frozenset(('OPENAI_API_KEY', 'CODEX_API_KEY', 'OPENAI_BASE_URL', 'CHATGPT_BASE_URL',
                      'OPENAI_FEDERATION_RULE_ID', 'OPENAI_IDENTITY_TOKEN_FILE', 'OPENAI_IDENTITY_TOKEN_SOURCE',
                      'OPENAI_SPIFFE_AUDIENCE', 'OPENAI_SPIFFE_ID', 'SPIFFE_ENDPOINT_SOCKET',
                      'OPENAI_WORKLOAD_IDENTITY_CONTEXT'))
WORKLOAD_ENV = frozenset(('OPENAI_FEDERATION_RULE_ID', 'OPENAI_IDENTITY_TOKEN_FILE',
                          'OPENAI_IDENTITY_TOKEN_SOURCE', 'OPENAI_SPIFFE_AUDIENCE', 'OPENAI_SPIFFE_ID'))


def _error(source, option, guidance):
    return LaunchRefused(f'Codex {source} {option}. {guidance}')


def _operand(token):
    key, equal, value = token.partition('=')
    if len(key) > 2 and key[:2] in ALIASES and not key.startswith('--'):
        return ALIASES[key[:2]], token[2:].removeprefix('=')
    return ALIASES.get(key, key), value if equal else None


def _config_value(source, option, literal):
    name, sep, value = literal.partition('=')
    name = name.strip()
    if not sep or not name or any(not part.strip() for part in name.split('.')):
        raise _error(source, option, 'Use a native dotted key followed by = and its value.')
    if name.count('.') >= ANSWER_DEPTH:
        raise _error(source, option, 'The config path is too deeply nested.')
    try:
        value = tomllib.loads('value=' + value)['value']
        toml_value(value)  # The relay can carry only the JSON-compatible configuration vocabulary.
    except (tomllib.TOMLDecodeError, KeyError):
        pass  # Codex treats a value that does not parse as TOML as a literal string.
    except RecursionError:
        raise _error(source, option, 'The config value is too deeply nested.') from None
    except ValueError:
        raise _error(source, name, 'Use a string, number, boolean, array or table.') from None
    return name, value


def _resolved_path(workspace, value, source, option):
    try:
        return str((Path(workspace) / value).resolve())
    except (OSError, RuntimeError, ValueError):
        raise _error(source, option, 'Supply a usable local path.') from None


@dataclass
class LaunchFlags:
    options: list[str] = field(default_factory=list)
    explicit: dict = field(default_factory=dict)
    selections: dict = field(default_factory=dict)
    source: dict = field(default_factory=dict)

    def select(self, name, value, source):
        if name in self.selections and self.selections[name] != value:
            raise _error(source, name, f'It conflicts with {self.source[name]}. Supply one value.')
        self.selections[name] = value
        self.source.setdefault(name, source)

    def apply_selection(self, model, effort):
        result = {}
        for key, value in (('model', model), ('effort', effort)):
            raw = self.selections.get(key)
            if raw is not None and value is not None and raw != value:
                raise _error(self.source[key], key, 'It conflicts with the requested or saved selection. '
                             'Remove the raw override or use the same value.')
            result[key] = raw if raw is not None else value
        return result['model'], result['effort']

    @property
    def shell(self):
        return config_tree(self.explicit.items()).get('shell_environment_policy', {})

    def effective_config(self):
        """Normalize tables whose fields Codex plugins can also supply."""
        config = config_tree(self.explicit.items())
        pairs = {}
        for key, value in config.items():
            if key in ('tui', 'mcp_servers', 'sandbox_workspace_write') and isinstance(value, dict):
                pairs.update(_leaves(key, value))
            else:
                pairs[key] = value
        return pairs

    def config_argv(self, *, version=None, omit=()):
        native_flags = version is not None and version >= NATIVE_CONFIG_FLAGS_SINCE
        argv = []
        for key, value in self.effective_config().items():
            if key in omit:
                continue
            if native_flags and key == 'features' and _native_feature_table(value):
                for feature, setting in value.items():
                    if type(setting) is bool:
                        argv.extend(('--enable' if setting else '--disable', feature))
                    else:
                        # A child CLI override on resume can replace a whole table
                        # after Codex expands the feature flags. Keep residual leaves.
                        argv.extend(('-c', f'features.{feature}={toml_value(setting)}'))
            elif native_flags and key == 'tui.alternate_screen' and value == 'never':
                if '--no-alt-screen' not in self.options:
                    argv.append('--no-alt-screen')
            else:
                argv.extend(('-c', f'{key}={toml_value(value)}'))
        return argv


def _native_feature_table(value):
    return (isinstance(value, dict) and any(type(setting) is bool for setting in value.values())
            and all(re.fullmatch(r'[a-z0-9_]+', feature) for feature in value))


def launch_flags(sources, mode, workspace, *, values=None, definition=None):
    result = LaunchFlags()
    for field_name, tokens in (('args', sources.args), (mode + '_args', sources.mode_args)):
        source = (f'{definition} settings.' if definition else 'settings.') + field_name
        tokens = deque(tokens)
        while tokens:
            token = tokens.popleft()
            flag, operand = _operand(token)
            if flag in SELECTORS:
                raise _error(source, flag, f'Remove {flag} so mv2 can select the exact session.')
            if not flag.startswith('-'):
                raise _error(source, 'contains a positional argument',
                             'Use the exact mv2 launch and supply startup text with mv2 spawn --task.')
            if flag == '--':
                raise _error(source, flag, 'Remove the separator to keep mv2’s session and prompt arguments.')
            if flag in VALUES and operand is None:
                operand = tokens.popleft() if tokens else None
                if operand is None or operand.startswith('-'):
                    raise _error(source, flag, 'Supply its value in this argument array, using = for a value starting with -.')
            if flag not in VALUES and (flag not in SWITCHES or operand is not None):
                raise _error(source, flag, 'Use a checked interactive Codex option.')
            if values is not None and operand is not None:
                operand = operand.format_map(values)
            _add(result, source, flag, operand, workspace)
            if flag == '--image':
                while tokens and not tokens[0].startswith('-'):
                    image = tokens.popleft()
                    _add(result, source, flag, image.format_map(values) if values is not None else image, workspace)
    _validate(result)
    return result


def _add(result, source, flag, operand, workspace):
    if flag == '--cd':
        if _resolved_path(workspace, operand, source, flag) != str(Path(workspace).resolve()):
            raise _error(source, flag, 'Remove it or use this agent’s workspace.')
    elif flag == '--add-dir':
        root = _resolved_path(workspace, operand, source, flag)
        if root not in result.selections.setdefault('roots', []):
            result.selections['roots'].append(root)
    elif flag in ('--model', '--sandbox', '--ask-for-approval'):
        if flag == '--ask-for-approval' and operand not in APPROVALS:
            raise _error(source, flag, 'Use on-request or never, or set a native approval_policy in -c.')
        result.select({'--model': 'model', '--sandbox': 'sandbox', '--ask-for-approval': 'approval'}[flag],
                      operand, source)
    elif flag in ('--config', '--enable', '--disable'):
        key, value = (_config_value(source, flag, operand) if flag == '--config'
                      else ('features.' + operand, flag == '--enable'))
        if key in ('model', 'model_reasoning_effort', 'sandbox_mode', 'approval_policy'):
            result.select({'model': 'model', 'model_reasoning_effort': 'effort',
                           'sandbox_mode': 'sandbox', 'approval_policy': 'approval'}[key], value, source)
        else:
            result.explicit.pop(key, None)
            result.explicit[key] = value
            if key.startswith('approval_policy.'):
                result.source[key] = source
    else:
        if flag in ('--remote', '--remote-auth-token-env'):
            raise _error(source, flag, 'Remove the custom endpoint or credential selector. mv2 must own the conversation connection.')
        if flag in ('--profile', '--local-provider', '--code-mode-host', '--image'):
            if flag == '--image':
                result.options.append(flag + '=' + operand)
                return
            result.select(flag, operand, source)
        elif flag not in result.options:
            result.options.append(flag)


def _validate(result):
    if 'sandbox' in result.selections and result.selections['sandbox'] not in SANDBOXES:
        raise _error(result.source['sandbox'], 'sandbox', 'Use a checked Codex permission value.')
    approval_paths = [key for key in result.explicit if key.startswith('approval_policy.')]
    if approval_paths:
        nested = config_tree((key, result.explicit.pop(key)) for key in approval_paths)
        result.select('approval', nested['approval_policy'], result.source[approval_paths[0]])
    if 'approval' in result.selections:
        approval = result.selections['approval']
        granular = approval.get('granular') if isinstance(approval, dict) and set(approval) == {'granular'} else None
        if approval not in CONFIG_APPROVALS and not (
                isinstance(granular, dict) and GRANULAR_REQUIRED <= granular.keys()
                and granular.keys() <= GRANULAR_REQUIRED | GRANULAR_OPTIONAL
                and all(type(value) is bool for value in granular.values())):
            raise _error(result.source['approval'], 'approval', 'Use a checked Codex approval_policy.')
    for key in ('model', 'effort'):
        if key in result.selections:
            value = result.selections[key]
            if not isinstance(value, str) or not value.strip() or '\0' in value:
                raise _error(result.source[key], key, 'Supply a nonempty text value.')
    for flag in ('--profile', '--local-provider', '--code-mode-host'):
        if flag in result.selections:
            result.options.extend((flag, result.selections[flag]))
    if '--dangerously-bypass-approvals-and-sandbox' in result.options and (
            result.selections.get('sandbox') not in (None, 'danger-full-access')
            or result.selections.get('approval') not in (None, 'never')
            or any(key.split('.')[0] in ('permissions', 'default_permissions') for key in result.explicit)):
        raise LaunchRefused('Codex bypass conflicts with an explicit permission restriction. Remove the bypass flag.')
    explicit = config_tree(result.explicit.items())
    if explicit.get('ephemeral') not in (None, False):
        raise LaunchRefused('Codex config ephemeral would discard the conversation. Remove the override.')
    if 'developer_instructions' in explicit and not isinstance(explicit['developer_instructions'], str):
        raise LaunchRefused('Codex config developer_instructions must be text.')
    if 'check_for_update_on_startup' in explicit and type(explicit['check_for_update_on_startup']) is not bool:
        raise LaunchRefused('Codex check_for_update_on_startup must be true or false.')
    if ('tui' in explicit and (not isinstance(explicit['tui'], dict) or
            'animations' in explicit['tui'] and type(explicit['tui']['animations']) is not bool)):
        raise LaunchRefused('Codex tui must be a table and tui.animations must be true or false.')
    for key in ('sandbox_mode', 'model', 'model_reasoning_effort',
                'developer_instructions', 'check_for_update_on_startup'):
        if any(path.startswith(key + '.') for path in result.explicit):
            raise LaunchRefused(f'Codex config {key} is a scalar. Remove its nested override.')


def policy_lists(policy):
    """Validate the checked native representations and return exclude and include patterns."""
    if not isinstance(policy, dict):
        raise LaunchRefused('Codex shell_environment_policy must be a table.')
    if set(policy) - {'inherit', 'ignore_default_excludes', 'exclude', 'set', 'include_only',
                      'filters', 'experimental_use_profile'}:
        raise LaunchRefused('Codex shell_environment_policy has an unsupported field.')
    if 'inherit' in policy and policy['inherit'] not in ('all', 'core', 'none'):
        raise LaunchRefused('Codex shell_environment_policy.inherit must be all, core or none.')
    for key in ('ignore_default_excludes', 'experimental_use_profile'):
        if key in policy and type(policy[key]) is not bool:
            raise LaunchRefused(f'Codex shell_environment_policy.{key} must be a boolean.')
    variables = policy.get('set', {})
    if not isinstance(variables, dict) or any(
            not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) or not isinstance(value, str) or '\0' in value
            for key, value in variables.items()):
        raise LaunchRefused('Codex shell_environment_policy.set must be a table of environment strings.')
    if 'filters' in policy:
        filters = policy['filters']
        if 'exclude' in policy or 'include_only' in policy:
            raise LaunchRefused('Codex shell_environment_policy cannot mix filters and legacy include or exclude lists.')
        if (not isinstance(filters, dict) or len({key.lower() for key in filters}) != len(filters)
                or any(value not in ('include', 'exclude') for value in filters.values())):
            raise LaunchRefused('Codex shell_environment_policy.filters must map distinct patterns to include or exclude.')
        return ([key for key, value in filters.items() if value == 'exclude'],
                [key for key, value in filters.items() if value == 'include'])
    lists = tuple(policy.get(key, []) for key in ('exclude', 'include_only'))
    if any(not isinstance(items, list) or any(not isinstance(item, str) for item in items) for items in lists):
        raise LaunchRefused('Codex shell_environment_policy include and exclude patterns must be arrays of strings.')
    return lists


def _matches(key, pattern):
    # Native wildmatch recognizes only * and ?, ignoring case.
    expression = re.escape(pattern).replace(r'\*', '.*').replace(r'\?', '.')
    return re.fullmatch(expression, key, re.IGNORECASE) is not None


def prove_tool_identity(policy, required, *, restored=False):
    excludes, includes = policy_lists(policy)
    for key in required:
        if (includes and not any(_matches(key, pattern) for pattern in includes)
                or not restored and any(_matches(key, pattern) for pattern in excludes)):
            raise LaunchRefused(f'Codex shell_environment_policy removes required tool identity {key}. '
                                'Keep it in the effective native filter.')
