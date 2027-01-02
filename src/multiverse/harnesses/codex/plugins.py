"""Declarative Codex launch additions; never install native plugins or change config files.

The remote TUI drops MCP overrides, so approved spawn config and the user's
overlapping overrides also travel in the adapter's thread/start transform.
Records contain names and hashes, never config values or instruction content.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
from string import Formatter
import subprocess
import tomllib
from urllib.parse import parse_qsl, urlsplit

from ...plugins import harness, manifest, trust


CHECKED_VERSION = (0, 177, 4)  # Evidence pin for test fixtures only.
CONFIG_VERSION = (0, 159, 3)  # checked versioned config schema
MCP_VERSION = (0, 162, 1)     # isolated native spawn verified on this release
_versions = {}
_name = re.compile(r'[a-z0-9]+(?:[-_][a-z0-9]+)*\Z')
_secret = re.compile(r'token|secret|password|credential|authorization|cookie|api.?key', re.I)
_enum = {
    'model_reasoning_summary': {'auto', 'concise', 'detailed', 'none'},
    'model_verbosity': {'low', 'medium', 'high'},
    'tui.alternate_screen': {'auto', 'always', 'never'},
    'tui.notification_method': {'auto', 'osc9', 'bel'},
}
CONFIG_KEYS = frozenset((*_enum, 'model_reasoning_effort', 'tui.animations',
                         'tui.notifications', 'tui.status_line'))
# codex-rs/tui/src/bottom_pane/status_line_setup.rs, rust-v0.159.3
STATUS_ITEMS = frozenset('model model-name model-with-reasoning reasoning current-dir project-name '
    'project project-root hostname git-branch pull-request-number branch-changes run-state status '
    'permissions approval-mode approval context-remaining context-used context-usage five-hour-limit '
    'weekly-limit codex-version context-window-size used-tokens total-input-tokens total-output-tokens '
    'thread-credits estimated-thread-cost thread-id session-id fast-mode raw-output thread-name '
    'thread-title workspace-headline task-progress'.split())


def _plugin_fingerprint(directory):
    """Provenance of the selected snapshot, before cache markers/runtime writes.

    A marker in an ordinary plugin is just another source file. Only the
    canonical content-addressed cache may supply its original trusted hash.
    """
    value = 'sha256:' + directory.name
    if re.fullmatch(r'[0-9a-f]{64}', directory.name) and directory == trust.cache_directory(value).resolve():
        try:
            if (directory / trust.COMPLETE).read_text().strip() == value:
                return value
        except (OSError, UnicodeError):
            pass
    return trust.fingerprint(directory)


def version_text(version):
    return '.'.join(map(str, version)) if version is not None else None


def recorded_version(versions, *, matching=True):
    """Read a dotted CLI release from launch metadata, and check its daemon pair when needed."""
    cli = versions.get('cli') if isinstance(versions, Mapping) else None
    match = re.fullmatch(r'([0-9]+)\.([0-9]+)\.([0-9]+)', cli) if isinstance(cli, str) else None
    if match is None or matching and versions.get('daemon') != cli:
        return None
    try:
        return tuple(map(int, match.groups()))
    except ValueError:
        return None


def server_version(user_agent):
    """Only a release version in initialize's native NAME/VERSION prefix is evidence."""
    match = re.match(r'^[^\s/]+/(\d+)\.(\d+)\.(\d+)(?:\s|$)', user_agent) if isinstance(user_agent, str) else None
    return tuple(map(int, match.groups())) if match else None


def codex_version(executable, workspace):
    """Read the selected binary's release version, without loading config or a daemon."""
    candidate = str(Path(workspace, executable)) if '/' in executable and not Path(executable).is_absolute() else executable
    path = shutil.which(candidate)
    if path is None:
        return None
    try:
        resolved = Path(path).resolve()
        stat = resolved.stat()
        key = (str(resolved), stat.st_mtime_ns, stat.st_size)
        if key not in _versions:
            output = subprocess.run([str(resolved), '--version'], capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, cwd=workspace, timeout=5, check=False)
            match = re.fullmatch(r'(?:codex-cli\s+)?(\d+)\.(\d+)\.(\d+)\s*', output.stdout)
            _versions[key] = tuple(map(int, match.groups())) if output.returncode == 0 and match else None
        return _versions[key]
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def overrides(argv):
    """Ordered native CLI config paths, stopping before literal prompt/session arguments."""
    index = 0
    while index < len(argv) and argv[index] != '--':
        arg, literal = argv[index], None
        if arg in ('-c', '--config', '--enable', '--disable'):
            index += 1
            if index < len(argv) and argv[index] != '--':
                literal = argv[index]
                if arg in ('--enable', '--disable'):
                    literal = 'features.' + literal + '=' + ('true' if arg == '--enable' else 'false')
        elif arg.startswith('--config='):
            literal = arg[len('--config='):]
        elif arg.startswith('-c') and not arg.startswith('--'):
            literal = arg[2:].removeprefix('=')
        elif arg.startswith(('--enable=', '--disable=')):
            flag, _, name = arg.partition('=')
            literal = 'features.' + name + '=' + ('true' if flag == '--enable' else 'false')
        if literal is not None and '=' in literal:
            key, _, value = literal.partition('=')
            try:
                value = tomllib.loads('value=' + value)['value']
            except (tomllib.TOMLDecodeError, KeyError):
                pass  # Codex's own raw string fallback.
            yield key.strip(), value
        index += 1


def overlaps(left, right):
    return left == right or left.startswith(right + '.') or right.startswith(left + '.')


def toml_value(value):
    """Encode typed values as TOML; JSON objects are not TOML inline tables."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace('\x7f', r'\u007f')
    if type(value) is bool:
        return 'true' if value else 'false'
    if type(value) in (int, float) and math.isfinite(value):
        return repr(value)
    if isinstance(value, list):
        return '[' + ','.join(toml_value(item) for item in value) + ']'
    if isinstance(value, dict):
        return '{' + ','.join(json.dumps(key) + '=' + toml_value(item) for key, item in value.items()) + '}'
    raise ValueError('not a TOML config value')


def config_tree(pairs):
    """Apply native literal-dot paths in order to a private object."""
    result = {}
    for path, value in pairs:
        target = result
        parts = path.split('.')
        for part in parts[:-1]:
            if not isinstance(target.get(part), dict):
                target[part] = {}
            target = target[part]
        target[parts[-1]] = deepcopy(value)
    return result


def merge_config(base, extra):
    """Native request fields override defaults; objects compose without shared mutation."""
    result = dict(base)
    for key, value in extra.items():
        result[key] = (merge_config(result[key], value)
                       if isinstance(result.get(key), dict) and isinstance(value, dict) else value)
    return result


def _strings(value):
    return isinstance(value, list) and all(isinstance(item, str) and item and '\0' not in item for item in value)


def _text(value, label):
    if not isinstance(value, str) or not value or '\0' in value:
        raise ValueError(label + ' must be nonempty text without NUL characters')
    return value


def _config(key, value):
    if key not in CONFIG_KEYS:
        raise ValueError(f'config {key!r} is not allowed for a Codex plugin')
    if key in _enum:
        valid = isinstance(value, str) and value in _enum[key]
    elif key == 'model_reasoning_effort':
        valid = isinstance(value, str) and bool(value.strip()) and '\0' not in value
    elif key == 'tui.animations':
        valid = type(value) is bool
    elif key == 'tui.notifications':
        valid = type(value) is bool or _strings(value)
    else:
        valid = isinstance(value, list) and all(isinstance(v, str) and v in STATUS_ITEMS for v in value)
    if not valid:
        raise ValueError(f'config {key!r} has an unsupported type or value')


def _expand(value, directory):
    if not isinstance(value, str) or '\0' in value:
        raise ValueError('MCP argument must be text without NUL characters')
    for _, name, fmt, conversion in Formatter().parse(value):
        if name is not None and (name != 'plugin_dir' or fmt or conversion):
            raise ValueError('MCP arguments only support the {plugin_dir} placeholder')
    return value.format_map({'plugin_dir': str(directory)})


def _inside(directory, relative, label):
    _text(relative, label)
    if Path(relative).is_absolute():
        raise ValueError(label + ' must be a relative path inside the plugin')
    path = (directory / relative).resolve()
    if not path.is_relative_to(directory):
        raise ValueError(label + ' must stay inside the plugin')
    return path


def _server(value, directory, permissions):
    if not isinstance(value, dict):
        raise ValueError('MCP server must be an object')
    stdio = 'command' in value
    allowed = {'command', 'args', 'cwd', 'env', 'env_vars'} if stdio else {'url', 'bearer_token_env_var', 'env_http_headers', 'auth'}
    allowed |= {'enabled', 'required', 'enabled_tools', 'disabled_tools', 'startup_timeout_sec', 'tool_timeout_sec'}
    unknown = set(value) - allowed
    if unknown:
        raise ValueError('unsupported MCP fields: ' + ', '.join(sorted(unknown)))
    server = dict(value)
    if stdio:
        if 'process.spawn' not in permissions:
            raise ValueError('local MCP server needs process.spawn permission')
        command = _expand(_text(server['command'], 'MCP command'), directory)
        if '/' in command and not Path(command).is_absolute():
            command = str(_inside(directory, command, 'MCP command'))
        server['command'] = command
        args = server.get('args', [])
        if not isinstance(args, list):
            raise ValueError('MCP args must be an array of strings')
        server['args'] = [_expand(arg, directory) for arg in args]
        if 'cwd' in server:
            cwd = _expand(server['cwd'], directory)
            server['cwd'] = str(Path(cwd).resolve()) if Path(cwd).is_absolute() else str(_inside(directory, cwd, 'MCP cwd'))
        env = server.get('env', {})
        if not isinstance(env, dict):
            raise ValueError('MCP env must be an object')
        for key, item in env.items():
            if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
                raise ValueError('MCP env contains an invalid variable name')
            if key.startswith('MV2_') or key in ('CODEX_HOME', 'CODEX_SQLITE_HOME', 'CODEX_THREAD_ID', 'PATH'):
                raise ValueError('MCP env cannot replace native storage or launch identity')
            if _secret.search(key):
                raise ValueError('MCP credentials must reference environment variables, not inline values')
            if not isinstance(item, str) or '\0' in item:
                raise ValueError('MCP env values must be text without NUL characters')
        if 'env_vars' in server and (not _strings(server['env_vars']) or
                any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', v) for v in server['env_vars'])):
            raise ValueError('MCP env_vars must name environment variables')
        if any(key in ('CODEX_HOME', 'CODEX_SQLITE_HOME', 'CODEX_THREAD_ID')
               for key in server.get('env_vars', [])):
            raise ValueError('MCP env_vars cannot substitute native storage or session markers')
        # env_vars are references, including opt-in launch identity. Values stay
        # out of argv; the bridge carries only declared references over RPC.
        server['env'] = dict(env)
    else:
        url = urlsplit(_text(server.get('url'), 'MCP url'))
        if (url.scheme not in ('http', 'https') or not url.hostname or url.username is not None
                or url.password is not None or url.fragment or any(_secret.search(k) for k, _ in parse_qsl(url.query))):
            raise ValueError('MCP url must be HTTP(S) without embedded credentials')
        if 'auth' in server and server['auth'] != 'oauth':
            raise ValueError('MCP authentication must stay user-owned (oauth)')
        if 'bearer_token_env_var' in server:
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', _text(server['bearer_token_env_var'], 'MCP bearer_token_env_var')):
                raise ValueError('MCP bearer_token_env_var must name an environment variable')
        headers = server.get('env_http_headers', {})
        if not isinstance(headers, dict) or any(not isinstance(k, str) or not re.fullmatch(r'[A-Za-z0-9!#$%&\'*+^_`|~-]+', k) or
                not isinstance(v, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', v) for k, v in headers.items()):
            raise ValueError('MCP env_http_headers must map header names to environment variables')
    for key in ('enabled', 'required'):
        if key in server and type(server[key]) is not bool:
            raise ValueError(f'MCP {key} must be a boolean')
    if server.get('required', False):
        raise ValueError('plugin MCP startup must be optional (required=false)')
    server.setdefault('required', False)
    for key in ('enabled_tools', 'disabled_tools'):
        if key in server and not _strings(server[key]):
            raise ValueError(f'MCP {key} must be an array of tool names')
    for key in ('startup_timeout_sec', 'tool_timeout_sec'):
        if key in server and (type(server[key]) not in (int, float) or not 0 < server[key] < 2**64
                              or float(server[key]) >= 2**64):
            raise ValueError(f'MCP {key} must be a positive finite number')
    return server


@dataclass
class CodexAddition:
    name: str
    defaults: dict
    detail: dict
    text: str | None
    fingerprint: str
    manifest_entry: object = None


def _leaves(path, value):
    if isinstance(value, dict) and value:
        for key, item in value.items():
            yield from _leaves(path + '.' + key, item)
    else:
        yield path, value


def _entry(name, directory, entry, *, bridge, cli, mode, user):
    fields = entry.fields
    mcp_reason = None
    if 'mcp_servers' in fields:
        if mode != 'spawn':
            mcp_reason = 'plugin MCP activation is supported on spawn only'
        elif cli is not None and cli < MCP_VERSION:
            mcp_reason = 'plugin MCP needs Codex ' + version_text(MCP_VERSION) + ' or newer'
    if cli is None and not (mcp_reason and fields.keys() == {'mcp_servers'}):
        raise harness.Unread('the Codex CLI version could not be read')
    if cli is not None and cli < CONFIG_VERSION:
        raise harness.Omit('the Codex CLI does not have verified plugin configuration support', failure=False)
    unknown = set(fields) - {'config', 'instructions', 'mcp_servers'}
    if unknown:
        raise ValueError('unsupported Codex entry fields: ' + ', '.join(sorted(unknown)))
    loaded = manifest.load(directory)
    detail = {'entry': loaded.harnesses['codex'].index(entry), 'cli_version': version_text(cli),
              'daemon_version': None, 'mode': 'bridge' if bridge else 'plain',
              'state': 'prepared', 'config_keys': [], 'mcp_servers': [], 'suppressed': [], 'skipped': []}
    config = fields.get('config', {})
    definitions = {} if mcp_reason else fields.get('mcp_servers', {})
    if mcp_reason:
        detail['skipped'].append({'field': 'mcp_servers', 'reason': mcp_reason})
    if not isinstance(config, dict) or not isinstance(definitions, dict):
        raise ValueError('Codex config and mcp_servers must be objects')
    defaults = {}

    def add(key, value, reason):
        if reason:
            detail['skipped'].append({'field': key, 'reason': reason})
        elif any(overlaps(key, path) for path in user):
            detail['suppressed'].append(key)
        else:
            defaults[key] = value
            return True
        return False

    for key, value in config.items():
        _config(key, value)
        if add(key, value, None):
            detail['config_keys'].append(key)
    from .identity import VOLATILE
    for local, definition in definitions.items():
        if not isinstance(local, str) or not _name.fullmatch(local):
            raise ValueError('MCP server names must contain lowercase letters, digits, hyphens or underscores')
        native_name = 'mv2_' + name.replace('-', '_') + '_' + local.replace('-', '_')
        prefix = 'mcp_servers.' + native_name
        if any(key == prefix or key.startswith(prefix + '.') for key in defaults):
            raise ValueError('MCP namespace collision')
        server = _server(definition, directory, loaded.permissions)
        if bridge and VOLATILE.intersection(server.get('env_vars', [])):
            raise ValueError('Shared Codex MCP servers cannot reference launch identity or attachment sockets')
        kept = [add(key, value, None) for key, value in _leaves(prefix, server)]
        if any(kept):
            detail['mcp_servers'].append(native_name)
            detail['mcp_state'] = 'prepared'
    text = None
    if 'instructions' in fields:
        path = _inside(directory, fields['instructions'], 'instructions')
        with path.open('rb') as stream:
            data = stream.read(harness.ANSWER_BYTES + 1)
        if len(data) > harness.ANSWER_BYTES:
            raise ValueError('instructions exceeds 32 KiB')
        text = data.decode('utf-8')
        if '\0' in text:
            raise ValueError('instructions must not contain NUL characters')
        detail['instructions'] = {'path': fields['instructions'], 'sha256': hashlib.sha256(data).hexdigest(),
                                  'state': 'prepared'}
    if not defaults and text is None:
        if detail['skipped']:
            detail.update(state='skipped', reason='; '.join(item['reason'] for item in detail['skipped']))
        elif detail['suppressed']:
            detail['state'] = 'suppressed'
    return CodexAddition(name, defaults, detail, text, _plugin_fingerprint(directory), entry)


def _uses_daemon(item):
    return item.text is not None or any(not key.startswith('tui.') for key in item.defaults)


def _daemon_entry(item, daemon, *, final):
    """Qualify a retained entry for the daemon without reconsidering other offers."""
    detail = {**item.detail, 'daemon_version': version_text(daemon)}
    if not final:
        return replace(item, detail={**detail, 'awaiting_daemon_version': True})
    if item.manifest_entry is None or not _uses_daemon(item):
        return replace(item, detail=detail)
    reason = ('the Codex daemon version could not be read' if daemon is None else
              item.manifest_entry.fits(daemon) or
              ('Codex daemon config is unsupported' if daemon < CONFIG_VERSION else None))
    if reason is None and detail['mcp_servers'] and daemon < MCP_VERSION:
        reason = 'plugin MCP needs Codex ' + version_text(MCP_VERSION) + ' or newer'
    if reason is None:
        detail['state'] = 'requested'
        if detail['mcp_servers']:
            detail['mcp_state'] = 'requested'
        return replace(item, detail=detail)
    skipped = [*detail['config_keys'], *('mcp_servers.' + name for name in detail['mcp_servers'])]
    if 'instructions' in detail:
        skipped.append('instructions')
        detail['instructions'] = {**detail['instructions'], 'state': 'skipped'}
    detail['skipped'] = [*detail['skipped'], *({'field': key, 'reason': reason} for key in skipped)]
    detail.pop('mcp_state', None)
    detail.update(state='skipped', reason=reason, config_keys=[], mcp_servers=[])
    return replace(item, defaults={}, detail=detail, text=None)


def _defaults(additions):
    return {key: value for entry in additions for key, value in entry.defaults.items()}


def _conflicts(one, other):
    return sorted({left if left == right else left + ' / ' + right
                   for left, a in one.items() for right, b in other.items()
                   if overlaps(left, right) and (left != right or type(a) is not type(b) or a != b)})


def _size(additions):
    defaults = _defaults(additions)
    return sum(len(key.encode()) + len(toml_value(value).encode()) + 4 for key, value in defaults.items()) + sum(
        len(item.text.encode()) + len(item.name.encode()) + 52 for item in additions if item.text is not None)


class CodexChecks(harness.LaunchChecks):
    """Validate each complete Codex offer before comparing it with other plugins."""

    def __init__(self, context, flags, *, bridge, cli, connection_lost, connection_off):
        from .launch_flags import AUTH_ENV
        self.context, self.bridge, self.cli = context, bridge, cli
        self.connection_lost = connection_lost
        self.connection_off = connection_off
        self.reserved = AUTH_ENV | frozenset(flags['unset'])
        self.user = flags['config']
        self.tool_set = flags['shell'].get('set', {}) if bridge else {}
        self.details = {}
        self.offers = {}

    def check(self, offer):
        for key, value in offer.environment.items():
            if self.tool_set.get(key, value) != value:
                raise harness.Omit(f'the harness already sets {key} for Codex tools')
        entries = []
        self.details[offer.name] = entries
        for name, plugin_dir, entry in offer.codex:
            try:
                candidate = _entry(name, Path(plugin_dir).resolve(), entry, bridge=self.bridge,
                                   cli=self.cli, mode=self.context.mode, user=self.user)
            except harness.Unread as error:
                if harness._person_chose(harness.universe_of(self.context.values.get('agent_dir')), name):
                    raise
                raise harness.Omit(str(error), failure=False) from None
            except (OSError, ValueError, TypeError, UnicodeError, OverflowError) as error:
                entries.append(CodexAddition(name, {}, {'state': 'skipped', 'reason': str(error)}, None, ''))
                raise harness.Omit(str(error)) from None
            if conflict := _conflicts(_defaults(entries), candidate.defaults):
                raise harness.Omit('its Codex entries set ' + ', '.join(conflict) + ' differently')
            entries.append(candidate)
        if _size(entries) > harness.ANSWER_BYTES:
            raise harness.Omit('its Codex settings must be at most 32 KiB')
        overrides = tuple({'key': key, 'by': 'the launch settings'}
                          for entry in entries for key in entry.detail['suppressed'])
        applied = tuple(entry for entry in entries if entry.defaults or entry.text is not None)
        if entries and not applied and all(entry.detail['state'] == 'skipped' for entry in entries):
            # A spawn-only MCP omit can coexist with an independent runtime contribution.
            if not offer.environment and not offer.problems and not offer.modes:
                raise harness.Omit('; '.join(entry.detail['reason'] for entry in entries), failure=False)
        checked = replace(offer, codex=applied, overridden=(*offer.overridden, *overrides))
        self.offers[offer.name] = checked
        return checked

    def compare(self, one, other):
        left, right = _defaults(one.codex), _defaults(other.codex)
        conflicts = _conflicts(left, right)
        # Normalized plugin names must never share a native MCP server.
        a = {key.split('.')[1] for key in left if key.startswith('mcp_servers.')}
        b = {key.split('.')[1] for key in right if key.startswith('mcp_servers.')}
        return [*conflicts, *('mcp_servers.' + name for name in sorted(a & b))]


def _instruction_argument(bootstrap):
    return 'developer_instructions=' + toml_value(bootstrap)


def _omit_daemon_mismatch(plan, name, offer, reason):
    """Drop guard variables and mode claims when no declared entry can run."""
    record = plan.plugins[name]
    for key in ('added', 'overridden', 'problem', 'mode'):
        record.pop(key, None)
    for problem in offer.problems:
        plan.problems.remove(problem)
    plan.modes = [item for item in plan.modes if item['plugin'] != name]
    plan.skip(name, reason, failure=False)


@dataclass
class Prepared:
    plan: harness.LaunchPlan
    bootstrap: str
    defaults: dict = field(default_factory=dict)
    session_config: dict = field(default_factory=dict)
    user_config: dict = field(default_factory=dict)
    mcp_environment: dict = field(default_factory=dict)
    instructions: str = ''

    def apply(self, command):
        argv = list(command.argv)
        # The recipe owns the one developer-instructions operand.
        for index, item in enumerate(argv[:argv.index('--')] if '--' in argv else argv):
            if item.startswith('developer_instructions=') and argv[index - 1] == '-c':
                argv[index] = _instruction_argument(self.bootstrap)
                break
        additions = [piece for key, value in sorted(self.defaults.items())
                     for piece in ('-c', key + '=' + toml_value(value))]
        argv[1:1] = additions
        return replace(command, argv=tuple(argv), environment=self.plan.environment, plugins=self.plan.record())


def prepare(context, command, *, flags, cli, bridge=False, daemon=None, final=False, harness_name='codex',
            connection_lost=None, connection_off=None):
    """Plan the selected mode early, then apply daemon-specific checks to the saved answers."""
    daemon = tuple(daemon) if (isinstance(daemon, (tuple, list)) and len(daemon) == 3
                              and all(type(v) is int and v >= 0 for v in daemon)) else None
    cache = context.check.cache if context.check else {}
    # Budget before starting the daemon. A contribution whose version range
    # will exclude it at the actual greeting still counts in this first pass.
    # The connected pass can remove effects but never admits another offer.
    key = ('codex-plugin-plan', context.mode, bridge, cli, harness_name, connection_lost, connection_off,
           json.dumps(flags['config'], sort_keys=True), tuple(sorted(command.environment.items())))
    if key not in cache:
        checks = CodexChecks(context, flags, bridge=bridge, cli=cli, connection_lost=connection_lost,
                             connection_off=connection_off)
        if harness.universe_of(context.values.get('agent_dir')) is None:
            plan = harness.LaunchPlan(environment=dict(command.environment))
        else:
            plan = harness.plan_for(context, 'codex', harness_name, version=cli, bridge=bridge,
                                    base_environment=command.environment, checks=checks)
        # A combined size refusal belongs to the launch, not native settings
        # validation, which can turn an exception into per-plugin omissions.
        size = _size(plan.codex)
        if size > harness.TOTAL_BYTES:
            names = ', '.join(dict.fromkeys(entry.name for entry in plan.codex))
            raise harness.TooMuch(f'The plugins here add {(size + 1023) // 1024} KiB of Codex settings, more than '
                                  f'{harness.TOTAL_BYTES // 1024} KiB. Turn one off with mv2 plugins disable NAME. '
                                  f'Contributors are {names}.')
        cache[key] = plan, checks.details, checks.offers
    plan, details, offers = deepcopy(cache[key])
    if bridge and final and daemon is None:
        root = harness.universe_of(context.values.get('agent_dir'))
        for name in {entry.name for entry in plan.codex if _uses_daemon(entry)}:
            if harness._person_chose(root, name):
                plan.skip(name, 'the Codex daemon version could not be read')
                plan.unread[name] = 'Codex daemon'
        harness.refuse_broken(plan, root)
    accepted = {id(entry) for entry in plan.codex}
    contributions = []
    daemon_omitted = False
    for name, record in plan.plugins.items():
        record['codex_launch'] = {'cli_version': version_text(cli), 'daemon_version': version_text(daemon),
                                  'mode': 'bridge' if bridge else 'plain'}
        entries = details.get(name, ())
        if bridge:
            projected = [_daemon_entry(entry, daemon, final=final) for entry in entries]
        else:
            projected = entries
        offer = offers.get(name)
        if entries:
            if record.get('state') == 'skipped':
                for entry in projected:
                    if entry.detail['state'] != 'skipped':
                        entry.detail.update(state='skipped', reason=record['reason'])
            elif final and bridge and 'codex' in record.get('added', ()) and all(
                    entry.detail['state'] == 'skipped' for entry in projected):
                reason = '; '.join(dict.fromkeys(entry.detail['reason'] for entry in projected))
                _omit_daemon_mismatch(plan, name, offer, reason)
                daemon_omitted = True
            contributions.extend(after for before, after in zip(entries, projected) if id(before) in accepted)
            record['codex'] = [entry.detail for entry in projected]
            if entries[0].fingerprint:
                record['fingerprint'] = entries[0].fingerprint
    if daemon_omitted:
        plan.environment = dict(command.environment)
        for name, offer in offers.items():
            if plan.plugins[name].get('state') != 'skipped':
                plan.environment.update(offer.environment)
    plan.status_items = [item for item in plan.status_items
                         if plan.plugins.get(item.get('plugin'), {}).get('state') != 'skipped']
    context = context.with_bootstrap(plan.omitted)
    bootstrap = json.loads(context.values['bootstrap_json'])
    if bridge and flags.get('binding_bootstrap'):
        # The relay binds the conversation. Strip only the recipe's own
        # trailing binder before adding user or plugin instructions.
        bootstrap = bootstrap.rstrip().removesuffix(flags['binding_bootstrap'].strip()).rstrip()
    instructions = '\n\n'.join(part for part in (flags.get('instructions'),
        *(f'<plugin_instructions name="{item.name}">\n{item.text}\n</plugin_instructions>'
          for item in contributions if item.text is not None)) if part)
    bootstrap = '\n\n'.join(part for part in (bootstrap, instructions) if part)
    if not bridge:
        size = len(_instruction_argument(bootstrap).encode())
        if size > harness.ARGUMENT_BYTES:
            raise harness.TooMuch(f'The Codex developer instructions argument is {size} bytes. This system allows '
                                  f'{harness.ARGUMENT_BYTES} bytes per argument. Shorten the bootstrap or native '
                                  'developer instructions, or disable an instruction plugin.')
    defaults = _defaults(contributions)
    prepared = Prepared(plan, bootstrap, defaults, instructions=instructions)
    if bridge:
        prepared.session_config = config_tree((key, value) for key, value in defaults.items()
                                              if not key.startswith('tui.'))
        launch_env = {**context.environment, **plan.environment}
        for name, server in prepared.session_config.get('mcp_servers', {}).items():
            prepared.mcp_environment[name] = {key: launch_env[key] for key in server.get('env_vars', []) if key in launch_env}
        prepared.user_config = config_tree((key, value) for key, value in flags['config'].items()
                                           if not key.startswith('tui.')
                                           and (context.mode == 'spawn' or not key.startswith('mcp_servers')))
    return prepared
