"""Pi 0.84.3 interactive argument grammar and launch ownership."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from string import Formatter
from urllib.parse import unquote, urlsplit

from ..types import LaunchBootstrap, LaunchRefused, StartupReplacement

BOOTSTRAP_FILE = 'pi-bootstrap.md'

# These flags change the persistent interactive operation mv2 is starting.
_OTHER_OPERATIONS = frozenset((
    '--continue', '-c', '--resume', '-r', '--no-session', '--session-id', '--fork',
    '--print', '-p', '--export', '--list-models', '--help', '-h', '--version', '-v',
))
_SWITCHES = frozenset((
    '--no-tools', '-nt', '--no-builtin-tools', '-nbt', '--no-extensions', '-ne',
    '--no-skills', '-ns', '--no-prompt-templates', '-np', '--no-themes',
    '--no-context-files', '-nc', '--verbose', '--approve', '-a', '--no-approve', '-na', '--offline',
))
_OPERANDS = frozenset((
    '--mode', '--provider', '--model', '--api-key', '--system-prompt', '--append-system-prompt',
    '--name', '-n', '--session', '--session-dir', '--models', '--tools', '-t', '--exclude-tools', '-xt',
    '--thinking', '--extension', '-e', '--skill', '--prompt-template', '--theme', '--use-theme', '--tui-mode',
))
_LEVELS = ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')


@dataclass(frozen=True)
class Arguments:
    extra: tuple[str, ...]  # unexpanded, for the built-in renderer
    model: str | None
    extensions: tuple[str, ...]  # expanded path operands, where known


def _value(raw, values):
    fields = tuple(field for _, field, _, _ in Formatter().parse(raw) if field is not None)
    if any(field not in values for field in fields):
        return None
    return raw.format_map(values)


def _path(value, workspace, home):
    if value == '~' or value.startswith('~/'):
        value = str(Path(home or Path.home()) / value[2:])
    return (Path(workspace) / value).resolve()


def arguments(sources, mode, definition, workspace, *, values=None, expected_model=None, home=None):
    """Parse only configuration fragments. A user value is never inspected as a core option."""
    values = values or {}
    tokens = [(value, 'settings.args') for value in sources.args]
    tokens.extend((value, f'settings.{mode}_args') for value in sources.mode_args)
    extra, extensions = [], []
    model = None
    cursor = 0

    def refuse(reason):
        raise LaunchRefused(f'{definition}: {source}: {reason}')

    def format_value(raw):
        try:
            result = _value(raw, values)
        except (AttributeError, IndexError, KeyError, ValueError):
            refuse(f'Use a valid launch placeholder in the value of {key}')
        if result is None and 'control_socket' in values:
            refuse(f'Use a known launch placeholder in the value of {key}')
        return result

    while cursor < len(tokens):
        flag, source = tokens[cursor]
        cursor += 1
        key, equals, _ = flag.partition('=')
        if key in _OTHER_OPERATIONS:
            refuse(f'Remove {key} to keep the persistent Pi conversation')
        if flag == '--' or not flag.startswith('-'):
            refuse('Remove the positional argument or separator. Use mv2 spawn --task or send the agent a message')
        if '{' in key or '}' in key:
            refuse('Use a literal option name. A placeholder may be used in its value')
        if equals and key in (_SWITCHES | _OPERANDS):
            refuse(f'Pi does not read {key}=VALUE as that option. Pass {key} and its value separately'
                   if key in _OPERANDS else f'Use {key} without a value')
        if flag in _SWITCHES:
            extra.append(flag)
            continue

        following = tokens[cursor][0] if cursor < len(tokens) else None
        if flag not in _OPERANDS:
            if not flag.startswith('--'):
                refuse(f'Remove unsupported Pi option {flag}')
            # Pi's extension flag grammar consumes an optional non-flag, non-file argument.
            extra.append(flag)
            if not equals and following is not None and not following.startswith(('-', '@')):
                value = format_value(following)
                if value is None or value.startswith(('-', '@')):
                    refuse(f'Use {key}=VALUE for a dynamic extension flag value')
                extra.append(following)
                cursor += 1
            continue

        if following is None:
            refuse(f'{flag} requires a value')
        value = format_value(following)
        cursor += 1
        if flag == '--mode':
            if value != 'text':
                refuse('Remove --mode to keep the interactive Pi terminal')
        elif flag in ('--name', '-n'):
            expected = values.get('name')
            if value is not None and (not value.strip() or expected is not None and value.strip() != expected):
                refuse(f'Remove {flag} or use {{name}} to keep the agent name')
            continue
        elif flag == '--session':
            expected = values.get('session_file')
            if value is not None and (not value or expected is not None
                                      and local_path(value, workspace, home) != str(Path(expected).resolve())):
                refuse('Remove --session or use {session_file} to keep the exact conversation')
            if expected is None and value is not None:
                refuse('--session needs to match the agent session file. Use {session_file}')
            continue
        elif flag == '--model':
            if following == '{model}' and value == '':
                continue
            if value is not None:
                if not value or value.startswith(('-', '@')):
                    refuse('--model requires a model name')
                if (model or expected_model) not in (None, value):
                    refuse('Remove --model or match the selected model')
                model = value
            continue
        elif flag in ('--extension', '-e'):
            if value is not None:
                if not value or value.startswith('-'):
                    refuse(f'{flag} requires an extension path')
                extensions.append(value)
        elif flag == '--thinking' and value is not None and value not in _LEVELS:
            refuse('--thinking requires a supported Pi thinking level')
        elif flag == '--use-theme' and (value is not None and value.startswith('-')):
            refuse('--use-theme requires a theme name')
        elif flag == '--tui-mode' and value is not None and value not in ('regular', 'fullscreen'):
            refuse('--tui-mode requires regular or fullscreen')
        extra.extend((flag, following))
    return Arguments(tuple(extra), model, tuple(extensions))


def interactive_environment(environment):
    return str(environment.get('PI_STARTUP_BENCHMARK', '')).lower() not in ('1', 'true', 'yes')


# Pi prints these diagnostics, then exits with 1 before entering the interactive UI.
_CHECKED = (0, 84, 3)
_HINT = 'Hint: Start without extensions using "pi -ne".'
_EXTENSION_ERROR = re.compile(r'^Error: Failed to load extension "([^"\n]+)": (\S.*)$')
_CONFLICT = re.compile(r'^(?:Tool "[^"\n]+"|Flag "--[^"\n]+") conflicts with (\S.*)$')
_STARTUP_ROWS = frozenset(('session_info', 'model_change', 'thinking_level_change'))


def local_path(value, workspace, home):
    """Compare explicit local resources without guessing which package they might install."""
    if value.strip().startswith(('npm:', 'git:', 'github:', 'http:', 'https:', 'ssh:')):
        return value
    if value.startswith('file://'):
        parsed = urlsplit(value)
        if parsed.netloc not in ('', 'localhost') or re.search('%2f', parsed.path, re.IGNORECASE):
            return value
        value = unquote(parsed.path)
    return str(_path(value, workspace, home))


def session_before(path):
    """A bounded read-back can later prove no input was stored in this file."""
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            facts = os.fstat(stream.fileno())
            if not stat.S_ISREG(facts.st_mode):
                return None
            tail = _session_boundary(stream, facts.st_size)
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    return {'device': facts.st_dev, 'inode': facts.st_ino, 'size': facts.st_size, 'tail': sha256(tail).hexdigest()}


def _session_boundary(stream, offset):
    width = min(offset, 512)
    stream.seek(offset - width)
    return stream.read(width)


def _session_has_no_input(path, before):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            facts = os.fstat(stream.fileno())
            offset = before.get('size', 0)
            if not stat.S_ISREG(facts.st_mode):
                return False
            if before and (facts.st_dev, facts.st_ino) != (before['device'], before['inode']):
                return False
            if facts.st_size < offset or facts.st_size - offset > 16384:
                return False
            if before:
                boundary = _session_boundary(stream, offset)
                if sha256(boundary).hexdigest() != before['tail'] or offset and not boundary.endswith(b'\n'):
                    return False
            tail = stream.read(16385)
            if len(tail) != facts.st_size - offset or tail and not tail.endswith(b'\n'):
                return False
        rows = [json.loads(line) for line in tail.splitlines()]
        if not before and rows:
            if not isinstance(rows[0], dict) or rows[0].get('type') != 'session':
                return False
            rows.pop(0)
        return all(isinstance(row, dict) and row.get('type') in _STARTUP_ROWS for row in rows)
    except FileNotFoundError:
        return not before
    except (OSError, ValueError, KeyError):
        return False


def retry_data(context, version, extensions, offers, protected, base_environment, omitted, *, bridge):
    """Save the parts of the selected plan that may be removed together after a proved error."""
    if (version != _CHECKED or context.bootstrap_parts is None or not extensions
            or (before := session_before(context.values['session_file'])) is None):
        return None
    return {
        'version': list(version), 'paths': list(extensions), 'protected': list(protected),
        'session': context.values['session_file'], 'before': before,
        'base_environment': list(base_environment),
        'offers': {name: {'extensions': list(offer.pi_extensions), 'environment': list(offer.environment),
                           'problems': list(offer.problems)} for name, offer in offers.items()},
        'bootstrap': asdict(context.bootstrap_parts()), 'omitted': sorted(omitted),
        'bridge': bridge,
    }


def _failed_plugins(text, paths, protected, owners):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith('Error: ')]
    if not errors or not lines or lines[-1] != _HINT:
        return set()
    omitted = set()
    for error in errors:
        match = _EXTENSION_ERROR.fullmatch(error)
        if match is None:
            return set()
        path, reason = match.groups()
        other = _CONFLICT.fullmatch(reason)
        if other:
            pair = (path, other[1])
            if any(name not in paths and name not in protected for name in pair):
                return set()
            candidates = set(pair) - protected
        else:
            if path not in paths or path in protected:
                return set()
            candidates = {path}
        if not candidates or any(path not in owners for path in candidates):
            return set()
        for name in candidates:
            omitted.update(owners[name])
    return omitted


def startup_replacement(snapshot, data):
    """Select one retry only from exact recorded plugin paths and Pi's pre-interactive diagnostics."""
    if (snapshot['exit_code'] != 1 or data.get('version') != list(_CHECKED)
            or not _session_has_no_input(data['session'], data['before'])):
        return None
    paths = data['paths']
    protected = set(data['protected'])
    offers = data['offers']
    owners = {}
    for name, offer in offers.items():
        for path in offer['extensions']:
            owners.setdefault(path, set()).add(name)
    omitted = _failed_plugins(snapshot['text'], set(paths), protected, owners)
    if not omitted:
        return None
    offset = 3 if data['bridge'] else 1
    first = snapshot['argv']
    original = [word for path in paths for word in ('--extension', path)]
    if first[offset:offset + len(original)] != original:
        return None
    kept = [path for path in paths if path in protected or owners[path] - omitted]
    added = [word for path in kept for word in ('--extension', path)]
    argv = (*first[:offset], *added, *first[offset + len(original):])
    remaining = {key for name, offer in offers.items() if name not in omitted for key in offer['environment']}
    lost = {key for name in omitted for key in offers[name]['environment']} - remaining - set(data['base_environment'])

    record = dict(snapshot['plugins'])
    plugin_rows = dict(record['plugins'])
    dropped_problems = {problem for name in omitted for problem in offers[name]['problems']}
    other_problems = {problem for name, offer in offers.items() if name not in omitted for problem in offer['problems']}
    problems = [problem for problem in record.get('problems', ()) if problem not in dropped_problems - other_problems]
    notices = []
    for name in sorted(omitted):
        reason = 'Pi refused its extension before starting the conversation'
        plugin_rows[name] = {'version': plugin_rows[name]['version'], 'state': 'skipped', 'reason': reason}
        notices.append(f'Restarting Pi without plugin {name}. {reason}.')
    record.update(plugins=plugin_rows, problems=[*problems, *notices],
                  modes=[item for item in record.get('modes', ()) if item['plugin'] not in omitted],
                  status_items=[item for item in record['status_items'] if item['plugin'] not in omitted])
    bootstrap = LaunchBootstrap(**data['bootstrap']).render(omitted | set(data['omitted']))
    return StartupReplacement(argv, tuple(sorted(lost)), record, {BOOTSTRAP_FILE: bootstrap}, tuple(notices))
